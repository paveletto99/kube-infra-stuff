"""Shared HTTP command interface and web dashboard for the OpenCode lab orchestrator."""

from __future__ import annotations

import hmac
import json
import os
import pathlib
import re
import sqlite3
import threading
import urllib.parse
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from orchestrator.exercises import EXERCISES
from orchestrator.pr_review import PullRequestInbox
from orchestrator.review_a2a import MAX_CORRECTIONS, review_agent_card
from orchestrator.store import OrchestratorStore
from orchestrator.substrate_client import GiteaClient, SubstrateActorClient
from orchestrator.telegram import telegram_request
from orchestrator.worker import TaskCoordinator

STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"


class OrchestratorApp:
    def __init__(
        self,
        store: OrchestratorStore,
        coordinator: TaskCoordinator,
        gitea: GiteaClient,
        pod_name: str = "orchestrator",
        gitea_browser_url: str = "http://localhost:13000",
        gitea_org: str = "opencode-lab",
        a2a_url: str = "http://localhost:18080/a2a",
        webhook_secret: str = "",
        operators: set[int] | None = None,
        telegram_credential: str = "",
    ) -> None:
        self.store = store
        self.coordinator = coordinator
        self.gitea = gitea
        self.pod_name = pod_name
        self.gitea_browser_url = gitea_browser_url.rstrip("/")
        self.gitea_org = gitea_org
        self.a2a_url = a2a_url.rstrip("/")
        self.telegram_credential = telegram_credential
        self.inbox = PullRequestInbox(
            store, gitea, coordinator.notify_task, browser_url=self.gitea_browser_url,
            webhook_secret=webhook_secret.encode(), operators=operators, wake=coordinator.pr_wake,
        )
        self.boot_count, self.recent_boots = self.store.record_boot(pod_name)

    def _enrich_task(self, task: dict) -> dict:
        out = dict(task)
        if out.get("target_repo") and out.get("branch"):
            out["branch_url"] = (
                f"{self.gitea_browser_url}/{self.gitea_org}/{out['target_repo']}/src/branch/{out['branch']}"
            )
        else:
            out["branch_url"] = None
        return out

    def handle_get_healthz(self) -> tuple[int, dict]:
        return 200, {
            "status": "ok",
            "pod": self.pod_name,
            "db_path": str(self.store.db_path),
            "boot_count": self.boot_count,
            "recent_boots": self.recent_boots,
            "gitea_reachable": self.gitea.is_healthy(),
            "active_workers": self.coordinator.active_worker_count(),
            "gitea_hook_registered": self.inbox.hook_registered,
            **self.store.queue_health(),
        }

    def handle_list_bots(self) -> tuple[int, dict]:
        bots = self.store.list_bots()
        for b in bots:
            if b.get("target_repo") and b.get("branch"):
                b["branch_url"] = (
                    f"{self.gitea_browser_url}/{self.gitea_org}/{b['target_repo']}/src/branch/{b['branch']}"
                )
            else:
                b["branch_url"] = None
        return 200, {"bots": bots, "gitea_browser_url": self.gitea_browser_url}

    def handle_list_tasks(self) -> tuple[int, dict]:
        tasks = [self._enrich_task(t) for t in self.store.list_tasks()]
        return 200, {"tasks": tasks, "exercises": EXERCISES, "auto_publish": self.coordinator.auto_publish is True}

    def handle_get_task(self, task_id: str, sync: bool = True) -> tuple[int, dict]:
        task = self.store.get_task(task_id)
        commands = self.store.list_commands(task_id)
        # The worker mirrors the final response before completing a PR review. Polling
        # a suspended actor for that response would reclaim a worker slot.
        if commands and commands[-1]["kind"] == "pr_review" and commands[-1]["completion_state"] == "completed":
            sync = False
        messages = (
            self.coordinator.sync_task_history(task_id) if sync else self.store.list_messages(task_id)
        )
        return 200, {
            "task": self._enrich_task(task),
            "commands": commands,
            "messages": messages,
            "reviews": self.store.correction_history(task_id),
            "pr_reviews": self.store.pr_history(task_id),
            "max_corrections": MAX_CORRECTIONS,
        }

    def handle_publish(self, task_id: str, body: dict) -> tuple[int, dict]:
        if not isinstance(body, dict) or set(body) != {"head_sha", "exercise_id"}:
            raise ValueError("Publication requires head_sha and exercise_id")
        try:
            task = self.inbox.publish(task_id, body["head_sha"], body["exercise_id"])
        except OSError:
            return 503, {"error": "Could not confirm Gitea publication. Check the task before retrying."}
        return 200, {"task": self._enrich_task(task)}

    def handle_checks(self, task_id: str, body: dict) -> tuple[int, dict]:
        if not isinstance(body, dict) or set(body) != {"head_sha", "status", "summary"}:
            raise ValueError("Independent checks require head_sha, status and summary")
        self.inbox.record_checks(task_id, body["head_sha"], body["status"], body["summary"])
        return 202, {"task_id": task_id, "head_sha": body["head_sha"]}

    def handle_review(self, task_id: str, body: dict) -> tuple[int, dict]:
        if not isinstance(body, dict) or "head_sha" not in body or set(body) - {"head_sha", "allow_delegation"}:
            raise ValueError("Specify the coder head_sha and optional allow_delegation")
        return 202, self.coordinator.reviews.start_review(
            task_id, body["head_sha"], allow_delegation=body.get("allow_delegation", False)
        )

    def handle_create_task(self, body: dict) -> tuple[int, dict]:
        bot_id = str(body.get("bot_id") or "").strip()
        prompt = str(body.get("prompt") or "").strip()
        title = body.get("title")
        target_repo = body.get("target_repo")
        if isinstance(target_repo, str):
            target_repo = target_repo.strip() or None
        idempotency_key = body.get("idempotency_key")

        profile_commit = body.get("profile_commit") or self.gitea.get_branch_sha("bot-profiles", "main")
        base_commit = body.get("base_commit")
        if target_repo and not base_commit:
            base_commit = self.gitea.get_branch_sha(target_repo, "main")

        task, cmd = self.store.create_task(
            bot_id=bot_id,
            profile_commit=str(profile_commit),
            prompt=prompt,
            title=str(title) if title else None,
            target_repo=target_repo,
            base_commit=str(base_commit) if base_commit else None,
            promoted_from_task_id=body.get("promoted_from_task_id"),
            idempotency_key=str(idempotency_key) if idempotency_key else None,
            exercise_id=body.get("exercise_id"),
        )
        self.coordinator.notify_task(task["task_id"])
        return 202, {"task": self._enrich_task(task), "command": cmd}

    def handle_send_command(self, task_id: str, body: dict) -> tuple[int, dict]:
        prompt = str(body.get("prompt") or "").strip()
        mode = str(body.get("mode") or "queue").strip()
        idempotency_key = body.get("idempotency_key")
        kind = "interrupt_and_send" if mode == "interrupt_and_send" else "followup"

        cmd = self.store.enqueue_command(
            task_id=task_id,
            kind=kind,
            prompt=prompt,
            idempotency_key=str(idempotency_key) if idempotency_key else None,
            interrupt_target_id=body.get("interrupt_target_id"),
        )
        self.coordinator.notify_task(task_id)
        return 202, {"command": cmd}

    def handle_interrupt(self, task_id: str, body: dict) -> tuple[int, dict]:
        idempotency_key = body.get("idempotency_key")
        cmd = self.store.enqueue_command(
            task_id=task_id,
            kind="interrupt",
            prompt="interrupt active turn",
            idempotency_key=str(idempotency_key) if idempotency_key else None,
            interrupt_target_id=body.get("interrupt_target_id"),
        )
        self.coordinator.notify_task(task_id)
        return 202, {"command": cmd}

    def handle_reconcile(self, task_id: str) -> tuple[int, dict]:
        count = self.store.mark_unresolved_for_reconcile(task_id)
        if count > 0:
            self.coordinator.notify_task(task_id)
        return 202, {"task_id": task_id, "requeued_for_reconcile": count}

    def handle_promote(self, advisor_task_id: str, body: dict) -> tuple[int, dict]:
        adv = self.store.get_task(advisor_task_id)
        if adv["profile"] != "advisor" or adv["target_repo"] is not None:
            raise ValueError(f"{advisor_task_id} is not a repo-less advisor task")
        new_body = {
            "bot_id": body.get("bot_id"),
            "target_repo": body.get("target_repo", "orders-api"),
            "prompt": body.get("prompt"),
            "title": body.get("title"),
            "promoted_from_task_id": advisor_task_id,
            "idempotency_key": body.get("idempotency_key"),
        }
        return self.handle_create_task(new_body)


def make_handler(app: OrchestratorApp) -> type[BaseHTTPRequestHandler]:
    task_re = re.compile(r"^/api/tasks/(T-\d+)$")
    cmd_re = re.compile(r"^/api/tasks/(T-\d+)/commands$")
    int_re = re.compile(r"^/api/tasks/(T-\d+)/interrupt$")
    rec_re = re.compile(r"^/api/tasks/(T-\d+)/reconcile$")
    review_re = re.compile(r"^/api/tasks/(T-\d+)/review$")
    publish_re = re.compile(r"^/api/tasks/(T-\d+)/publish$")
    checks_re = re.compile(r"^/api/tasks/(T-\d+)/checks$")
    pro_re = re.compile(r"^/api/tasks/(T-\d+)/promote$")
    cmd_get_re = re.compile(r"^/api/commands/(CMD-\d+)$")

    class Handler(BaseHTTPRequestHandler):
        def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, payload: Any) -> None:
            self._send_bytes(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            return json.loads(raw) if raw.strip() else {}

        def _telegram(self) -> None:
            credential = app.telegram_credential
            if not credential or not hmac.compare_digest(
                self.headers.get("Authorization", "").encode(), f"Bearer {credential}".encode()
            ):
                self._send_json(403, {"error": "Telegram adapter access denied"})
                return
            try:
                if self.headers.get_content_type() != "application/json" or not (
                    0 < int(self.headers.get("Content-Length", "0")) <= 32768
                ):
                    raise ValueError("Invalid Telegram payload")
                cursor = telegram_request(app.store, app.coordinator.notify_task, self._read_json(), app.gitea)
            except (ValueError, RecursionError):
                self._send_json(400, {"error": "Invalid Telegram operation"})
                return
            except PermissionError:
                self._send_json(403, {"error": "Telegram operator chat mismatch"})
                return
            except (sqlite3.Error, OSError, HTTPException, RuntimeError, KeyError):
                self._send_json(503, {"error": "Telegram operation temporarily unavailable"})
                return
            self._send_json(200, cursor)

        def _operator_allowed(self) -> bool:
            # The optional poller uses only /api/telegram. Keep the dashboard on the local port forward.
            if app.telegram_credential and (
                self.client_address[0] != "127.0.0.1" or self.headers.get("Authorization")
            ):
                self._send_json(403, {"error": "Use the local operator port forward"})
                return False
            return True

        def _a2a(self, command_id: str | None = None) -> None:
            def problem(status: int, title: str, kind: str) -> None:
                data = json.dumps({"type": f"https://a2a-protocol.org/errors/{kind}", "status": status, "title": title}).encode()
                self._send_bytes(status, "application/problem+json", data)

            if self.headers.get("A2A-Version", "1.0") != "1.0":
                return problem(400, "Unsupported A2A version", "version-not-supported")
            try:
                if command_id is None:
                    if self.headers.get_content_type() not in ("application/a2a+json", "application/json"):
                        return problem(415, "Expected application/a2a+json", "content-type-not-supported")
                    if not 0 < int(self.headers.get("Content-Length", "0")) <= 65536:
                        return problem(400, "Invalid message length", "invalid-request")
                    result = app.coordinator.reviews.send_message(self._read_json())
                else:
                    result = app.coordinator.reviews.get_task(command_id)
            except KeyError:
                return problem(404, "Review action not found", "task-not-found")
            except ValueError:
                return problem(400, "Invalid or ineligible review action", "invalid-request")
            except (sqlite3.Error, OSError, RuntimeError):
                return problem(500, "Review action failed", "internal-error")
            self._send_bytes(200, "application/a2a+json", json.dumps(result).encode())

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            if path != "/healthz" and not self._operator_allowed():
                return
            try:
                if path in ("/", "/index.html"):
                    html_bytes = (STATIC_DIR / "index.html").read_bytes()
                    self._send_bytes(200, "text/html; charset=utf-8", html_bytes)
                    return
                if path == "/healthz":
                    self._send_json(*app.handle_get_healthz())
                    return
                if path == "/.well-known/agent-card.json":
                    self._send_json(200, review_agent_card(app.a2a_url))
                    return
                if path.startswith("/a2a/tasks/"):
                    self._a2a(path.removeprefix("/a2a/tasks/"))
                    return
                if path == "/api/bots":
                    self._send_json(*app.handle_list_bots())
                    return
                if path == "/api/tasks":
                    self._send_json(*app.handle_list_tasks())
                    return
                m = task_re.match(path)
                if m:
                    sync = qs.get("sync", ["1"])[0] != "0"
                    self._send_json(*app.handle_get_task(m.group(1), sync=sync))
                    return
                m = cmd_get_re.match(path)
                if m:
                    self._send_json(200, {"command": app.store.get_command(m.group(1))})
                    return
                self._send_json(404, {"error": "not found"})
            except KeyError as exc:
                self._send_json(404, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                if path == "/hooks/gitea":
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 2 * 1024 * 1024:
                        self._send_json(413, {"error": "Invalid webhook size"})
                        return
                    try:
                        app.inbox.receive(
                            self.headers.get("X-Gitea-Delivery", ""),
                            self.headers.get("X-Gitea-Event-Type") or self.headers.get("X-Gitea-Event", ""),
                            self.headers.get("X-Gitea-Signature", ""),
                            self.rfile.read(length),
                        )
                    except PermissionError:
                        self._send_json(403, {"error": "Gitea delivery rejected"})
                        return
                    except (ValueError, TypeError, AttributeError, KeyError):
                        self._send_json(400, {"error": "Invalid Gitea delivery"})
                        return
                    self._send_json(202, {"accepted": True})
                    return
                if path == "/api/telegram":
                    self._telegram()
                    return
                if not self._operator_allowed():
                    return
                if path == "/a2a/message:send":
                    self._a2a()
                    return
                if checks_re.match(path) and (self.client_address[0] != "127.0.0.1" or self.headers.get("Origin")):
                    self._send_json(403, {"error": "Use the local check runner via loopback port forwarding"})
                    return
                if (checks_re.match(path) or publish_re.match(path)) and (
                    self.headers.get_content_type() != "application/json"
                    or not 0 < int(self.headers.get("Content-Length", "0")) <= 8192
                ):
                    self._send_json(400, {"error": "Expected a bounded JSON report or publication request"})
                    return
                body = self._read_json()
                if path == "/api/tasks":
                    self._send_json(*app.handle_create_task(body))
                    return
                m = publish_re.match(path)
                if m:
                    self._send_json(*app.handle_publish(m.group(1), body))
                    return
                m = checks_re.match(path)
                if m:
                    self._send_json(*app.handle_checks(m.group(1), body))
                    return
                m = cmd_re.match(path)
                if m:
                    self._send_json(*app.handle_send_command(m.group(1), body))
                    return
                m = int_re.match(path)
                if m:
                    self._send_json(*app.handle_interrupt(m.group(1), body))
                    return
                m = rec_re.match(path)
                if m:
                    self._send_json(*app.handle_reconcile(m.group(1)))
                    return
                m = review_re.match(path)
                if m:
                    self._send_json(*app.handle_review(m.group(1), body))
                    return
                m = pro_re.match(path)
                if m:
                    self._send_json(*app.handle_promote(m.group(1), body))
                    return
                self._send_json(404, {"error": "not found"})
            except KeyError as exc:
                self._send_json(404, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

        def log_message(self, format: str, *args) -> None:
            print(f"[orchestrator] {self.address_string()} - {format % args}", flush=True)

    return Handler


def main() -> None:
    db_path = pathlib.Path(os.environ.get("ORCHESTRATOR_DB_PATH", "/data/orchestrator.db"))
    registry_path = pathlib.Path(os.environ.get("BOT_REGISTRY_PATH", "/app/registry/bots.yaml"))
    port = int(os.environ.get("PORT", "8080"))
    pod_name = os.environ.get("POD_NAME", "orchestrator")
    gitea_internal = os.environ.get("GITEA_INTERNAL_URL", "http://gitea.opencode-lab.svc.cluster.local:3000")
    gitea_browser = os.environ.get("GITEA_BROWSER_URL", "http://localhost:13000")
    gitea_token = os.environ.get("GITEA_ADMIN_TOKEN", "")

    store = OrchestratorStore(db_path, registry_path)
    actor_client = SubstrateActorClient(
        atespace=os.environ.get("ATESPACE", "opencode-lab"),
        template_name=os.environ.get("OPENCODE_TEMPLATE", "opencode-coder"),
        ate_api_endpoint=os.environ.get("ATE_API_ENDPOINT", "api.ate-system.svc:443"),
        ate_token_file=os.environ.get("ATE_TOKEN_FILE", "/var/run/secrets/ate-api/token"),
        router_host=os.environ.get("ATENET_ROUTER_HOST", "atenet-router.ate-system.svc.cluster.local"),
        router_port=int(os.environ.get("ATENET_ROUTER_PORT", "8444")),
        router_sni=os.environ.get("ATENET_ROUTER_SNI", "atenet-router.ate-system.svc"),
        opencode_password=os.environ.get("OPENCODE_SERVER_PASSWORD", "lab-local"),
        egress_dir=pathlib.Path(os.environ.get("EGRESS_POLICY_DIR", "/app/egress")),
    )
    gitea_client = GiteaClient(
        base_url=gitea_internal, org="opencode-lab", token=gitea_token,
        publisher_token=os.environ.get("GITEA_PUBLISHER_TOKEN", ""),
    )
    coordinator = TaskCoordinator(store=store, actor_client=actor_client, gitea_client=gitea_client)
    coordinator.auto_publish = os.environ.get("PR_AUTO_PUBLISH") == "1"
    hook_secret = os.environ.get("GITEA_WEBHOOK_SECRET", "")
    app = OrchestratorApp(
        store=store,
        coordinator=coordinator,
        gitea=gitea_client,
        pod_name=pod_name,
        gitea_browser_url=gitea_browser,
        a2a_url=os.environ.get("A2A_URL", "http://localhost:18080/a2a"),
        webhook_secret=hook_secret,
        operators={int(value) for value in os.environ.get("GITEA_OPERATOR_IDS", "").split(",") if value.strip()},
        telegram_credential=os.environ.get("TELEGRAM_ADAPTER_CREDENTIAL", ""),
    )

    recovered = coordinator.recover_on_startup()
    print(
        f"[orchestrator] listening on :{port} (pod={pod_name}, boot_count={app.boot_count}, recovered_tasks={recovered})",
        flush=True,
    )
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(app))
    threading.Thread(target=app.inbox.run, daemon=True, name="pr-inbox").start()
    server.serve_forever()


if __name__ == "__main__":
    main()
