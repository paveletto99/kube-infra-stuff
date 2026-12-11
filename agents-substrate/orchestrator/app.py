"""Shared HTTP command interface and web dashboard for the OpenCode lab orchestrator."""

from __future__ import annotations

import json
import os
import pathlib
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from orchestrator.store import OrchestratorStore
from orchestrator.substrate_client import GiteaClient, SubstrateActorClient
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
    ) -> None:
        self.store = store
        self.coordinator = coordinator
        self.gitea = gitea
        self.pod_name = pod_name
        self.gitea_browser_url = gitea_browser_url.rstrip("/")
        self.gitea_org = gitea_org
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
        return 200, {"tasks": tasks}

    def handle_get_task(self, task_id: str, sync: bool = True) -> tuple[int, dict]:
        task = self.store.get_task(task_id)
        messages = (
            self.coordinator.sync_task_history(task_id) if sync else self.store.list_messages(task_id)
        )
        commands = self.store.list_commands(task_id)
        return 200, {
            "task": self._enrich_task(task),
            "commands": commands,
            "messages": messages,
        }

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
        )
        if kind == "interrupt_and_send":
            self.coordinator.trigger_interrupt(task_id)
        self.coordinator.notify_task(task_id)
        return 202, {"command": cmd}

    def handle_interrupt(self, task_id: str, body: dict) -> tuple[int, dict]:
        idempotency_key = body.get("idempotency_key")
        cmd = self.store.enqueue_command(
            task_id=task_id,
            kind="interrupt",
            prompt="interrupt active turn",
            idempotency_key=str(idempotency_key) if idempotency_key else None,
        )
        self.coordinator.trigger_interrupt(task_id, reason_command_id=cmd["command_id"])
        return 202, {"command": self.store.get_command(cmd["command_id"])}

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

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                if path in ("/", "/index.html"):
                    html_bytes = (STATIC_DIR / "index.html").read_bytes()
                    self._send_bytes(200, "text/html; charset=utf-8", html_bytes)
                    return
                if path == "/healthz":
                    self._send_json(*app.handle_get_healthz())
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
                body = self._read_json()
                if path == "/api/tasks":
                    self._send_json(*app.handle_create_task(body))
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

        def log_message(self, fmt: str, *args) -> None:
            print(f"[orchestrator] {self.address_string()} - {fmt % args}", flush=True)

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
    gitea_client = GiteaClient(base_url=gitea_internal, org="opencode-lab", token=gitea_token)
    coordinator = TaskCoordinator(store=store, actor_client=actor_client, gitea_client=gitea_client)
    app = OrchestratorApp(
        store=store,
        coordinator=coordinator,
        gitea=gitea_client,
        pod_name=pod_name,
        gitea_browser_url=gitea_browser,
    )

    recovered = coordinator.recover_on_startup()
    print(
        f"[orchestrator] listening on :{port} (pod={pod_name}, boot_count={app.boot_count}, recovered_tasks={recovered})",
        flush=True,
    )
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(app))
    server.serve_forever()


if __name__ == "__main__":
    main()
