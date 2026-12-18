"""In-cluster Agent Substrate (ate-api + atenet-router mTLS CONNECT) and Gitea clients."""

from __future__ import annotations

import base64
import http.client
import json
import os
import pathlib
import socket
import ssl
import subprocess
import urllib.error
import urllib.parse
import urllib.request


class TransportUncertainError(RuntimeError):
    """Raised when sending a command encounters a transport timeout or disconnect."""


class RouterTunnelHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that tunnels to <actor>:<port> through atenet-router over mTLS CONNECT."""

    def __init__(
        self,
        router_host: str,
        router_port: int,
        router_sni: str,
        atespace: str,
        actor_name: str,
        actor_port: int,
        ca_file: str,
        cert_bundle_file: str,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(actor_name, actor_port, timeout=timeout)
        self._router_host = router_host
        self._router_port = router_port
        self._router_sni = router_sni
        self._atespace = atespace
        self._actor_name = actor_name
        self._actor_port = actor_port
        self._ca_file = ca_file
        self._cert_bundle_file = cert_bundle_file

    def connect(self) -> None:
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=self._ca_file)
        ctx.load_cert_chain(certfile=self._cert_bundle_file, keyfile=self._cert_bundle_file)

        raw = socket.create_connection((self._router_host, self._router_port), timeout=self.timeout)
        tls_sock = ctx.wrap_socket(raw, server_hostname=self._router_sni)

        dest = f"{self._actor_name}:{self._actor_port}"
        target_actor = f"{self._atespace}/{self._actor_name}"
        connect_req = (
            f"CONNECT {dest} HTTP/1.1\r\n"
            f"Host: {dest}\r\n"
            f"ate-target-actor: {target_actor}\r\n"
            f"\r\n"
        ).encode("ascii")
        tls_sock.sendall(connect_req)

        # Read CONNECT response headers up to \r\n\r\n
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = tls_sock.recv(4096)
            if not chunk:
                tls_sock.close()
                raise TransportUncertainError(f"atenet-router closed CONNECT tunnel to {target_actor}:{self._actor_port}")
            buf.extend(chunk)
            if len(buf) > 16384:
                tls_sock.close()
                raise RuntimeError("oversized CONNECT response from atenet-router")

        header_end = buf.index(b"\r\n\r\n")
        status_line = bytes(buf[: buf.index(b"\r\n")]).decode("latin-1", errors="replace")
        parts = status_line.split(" ", 2)
        if len(parts) < 2 or not parts[1].startswith("2"):
            body_preview = bytes(buf[header_end + 4 :]).decode("utf-8", errors="replace")
            tls_sock.close()
            raise RuntimeError(f"atenet-router rejected CONNECT to {target_actor}:{self._actor_port}: {status_line} {body_preview}")

        self.sock = tls_sock


class SubstrateActorClient:
    """Manages actor lifecycle via kubectl-ate and calls OpenCode via atenet-router mTLS."""

    def __init__(
        self,
        atespace: str = "opencode-lab",
        template_name: str = "opencode-coder",
        ate_api_endpoint: str = "api.ate-system.svc:443",
        ate_token_file: str = "/var/run/secrets/ate-api/token",
        router_host: str = "atenet-router.ate-system.svc.cluster.local",
        router_port: int = 8444,
        router_sni: str = "atenet-router.ate-system.svc",
        servicedns_ca_file: str = "/var/run/ate/servicedns/trust-bundle.pem",
        podidentity_cert_file: str = "/var/run/ate/podidentity/credential-bundle.pem",
        opencode_password: str = "lab-local",
        egress_dir: pathlib.Path | None = None,
    ) -> None:
        self.atespace = atespace
        self.template_name = template_name
        self.ate_api_endpoint = ate_api_endpoint
        self.ate_token_file = ate_token_file
        self.router_host = router_host
        self.router_port = router_port
        self.router_sni = router_sni
        self.servicedns_ca_file = servicedns_ca_file
        self.podidentity_cert_file = podidentity_cert_file
        self.opencode_password = opencode_password
        self.egress_dir = egress_dir or pathlib.Path("/app/egress")

    def _auth_header(self) -> str:
        tok = base64.b64encode(f"opencode:{self.opencode_password}".encode("utf-8")).decode("ascii")
        return f"Basic {tok}"

    def _run_ate(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [
            "kubectl-ate",
            "--endpoint",
            self.ate_api_endpoint,
            "--token-file",
            self.ate_token_file,
            *args,
        ]
        return subprocess.run(cmd, check=check, capture_output=True, text=True)

    def ensure_actor(self, actor_name: str, profile: str) -> None:
        res = self._run_ate(
            "create", "actor", actor_name, "-a", self.atespace, "--template", self.template_name, check=False
        )
        if res.returncode != 0 and "already exists" not in (res.stderr + res.stdout).lower():
            raise RuntimeError(f"create actor {actor_name} failed: {res.stderr.strip() or res.stdout.strip()}")

        policy_file = self.egress_dir / (
            "egress-policy-advisor.yaml" if profile == "advisor" else "egress-policy.yaml"
        )
        self._run_ate("delete", "egress-policy", actor_name, "-a", self.atespace, check=False)
        self._run_ate(
            "create", "egress-policy", actor_name, "-a", self.atespace, "-f", str(policy_file), check=True
        )

    def suspend_actor(self, actor_name: str) -> None:
        self._run_ate("suspend", "actor", actor_name, "-a", self.atespace, "--mode=sync", check=False)

    def _actor_http(
        self,
        actor_name: str,
        port: int,
        method: str,
        path: str,
        body: dict | None = None,
        timeout: float = 30.0,
    ) -> dict:
        conn = RouterTunnelHTTPConnection(
            router_host=self.router_host,
            router_port=self.router_port,
            router_sni=self.router_sni,
            atespace=self.atespace,
            actor_name=actor_name,
            actor_port=port,
            ca_file=self.servicedns_ca_file,
            cert_bundle_file=self.podidentity_cert_file,
            timeout=timeout,
        )
        headers = {"Authorization": self._auth_header()}
        raw: bytes | None = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        try:
            conn.request(method, path, body=raw, headers=headers)
            resp = conn.getresponse()
            data = resp.read().decode("utf-8", errors="replace")
            if resp.status >= 400:
                raise RuntimeError(f"{method} {actor_name}:{port}{path} -> HTTP {resp.status}: {data}")
            return json.loads(data) if data.strip() else {}
        except (TimeoutError, socket.timeout, http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError) as exc:
            raise TransportUncertainError(f"transport timeout/disconnect to {actor_name}:{port}{path}: {exc}") from exc
        finally:
            conn.close()

    def bootstrap_actor(self, actor_name: str, payload: dict) -> dict:
        return self._actor_http(actor_name, 4097, "POST", "/bootstrap", body=payload, timeout=120.0)

    def create_session(self, actor_name: str, title: str) -> str:
        res = self._actor_http(actor_name, 4096, "POST", "/api/session", body={"title": title}, timeout=30.0)
        return str(res["data"]["id"])

    def send_prompt(
        self,
        actor_name: str,
        session_id: str,
        text: str,
        command_id: str,
        timeout: float = 25.0,
    ) -> str:
        res = self._actor_http(
            actor_name,
            4096,
            "POST",
            f"/api/session/{session_id}/prompt",
            body={"text": text, "metadata": {"command_id": command_id}},
            timeout=timeout,
        )
        return str(res.get("data", {}).get("id", ""))

    def interrupt_session(self, actor_name: str, session_id: str) -> None:
        self._actor_http(actor_name, 4096, "POST", f"/api/session/{session_id}/interrupt", body={}, timeout=15.0)

    def list_session_messages(self, actor_name: str, session_id: str, timeout: float = 20.0) -> list[dict]:
        res = self._actor_http(
            actor_name, 4096, "GET", f"/api/session/{session_id}/message", timeout=timeout
        )
        return list(res.get("data", []))


class GiteaClient:
    """Minimal internal ClusterIP Gitea API client."""

    def __init__(
        self,
        base_url: str = "http://gitea.opencode-lab.svc.cluster.local:3000",
        org: str = "opencode-lab",
        token: str = "",
        publisher_token: str = "",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.org = org
        self.token = token
        self.publisher_token = publisher_token

    def is_healthy(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self.base_url}/api/healthz", timeout=2.0) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _request_json(self, path: str, method: str = "GET", body: dict | None = None):
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=json.dumps(body).encode() if body is not None else None, method=method
        )
        if body is not None:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"token {self.token}")
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return json.loads(resp.read() or b"null")

    def _repo_path(self, repo: str) -> str:
        return f"/api/v1/repos/{self.org}/{urllib.parse.quote(repo, safe='')}"

    def _pages(self, path: str) -> list[dict]:
        rows = []
        separator = "&" if "?" in path else "?"
        for page in range(1, 101):
            items = self._request_json(f"{path}{separator}limit=30&page={page}")
            if not isinstance(items, list):
                raise TypeError("Unexpected Gitea list response")
            if not items:
                return rows
            rows.extend(items)
        raise ValueError("Gitea pagination limit reached; check repository size")

    def get_branch_sha(self, repo: str, branch: str = "main") -> str:
        data = self._request_json(f"{self._repo_path(repo)}/branches/{urllib.parse.quote(branch)}")
        return str(data["commit"]["id"])

    @staticmethod
    def pull_head_branch(pr: dict) -> str:
        """Gitea retains the deleted branch name in head.label on archived PRs."""
        head = pr["head"]
        if pr["state"] == "closed" and head["ref"] == f"refs/pull/{pr['number']}/head":
            return head.get("label") or ""
        return head["ref"]

    def matching_pulls(self, repo: str, branch: str) -> list[dict]:
        """Include closed PRs to avoid silently reopening a finished assignment."""
        rows = self._pages(f"{self._repo_path(repo)}/pulls?state=all&base_branch=main")
        return [
            pr for pr in rows
            if pr["base"]["ref"] == "main" and self.pull_head_branch(pr) == branch
            and (pr["head"].get("repo") or {}).get("full_name") == f"{self.org}/{repo}"
        ]

    def create_pull(self, repo: str, branch: str, title: str, body: str) -> dict:
        # Use the existing coder identity so the human operator can approve the PR.
        if not self.publisher_token:
            raise ValueError("Missing Gitea PR publisher configuration")
        publisher = GiteaClient(self.base_url, self.org, self.publisher_token)
        return publisher._request_json(
            f"{self._repo_path(repo)}/pulls", "POST", {"head": branch, "base": "main", "title": title, "body": body}
        )

    def get_pull(self, repo: str, number: int) -> dict:
        return self._request_json(f"{self._repo_path(repo)}/pulls/{number}")

    def list_pull_reviews(self, repo: str, number: int) -> list[dict]:
        return self._pages(f"{self._repo_path(repo)}/pulls/{number}/reviews")

    def post_pull_review(self, repo: str, number: int, body: dict) -> dict:
        """This integration can submit comment reviews only."""
        if body.get("event") != "COMMENT":
            raise ValueError("Only COMMENT reviews are allowed")
        return self._request_json(f"{self._repo_path(repo)}/pulls/{number}/reviews", "POST", body)

    def set_ready_label(self, repo: str, number: int, ready: bool) -> None:
        """Modify only the lab readiness label; preserve operator labels."""
        path = self._repo_path(repo)
        name = "ready-for-human"
        label = next((row for row in self._pages(f"{path}/labels") if row["name"] == name), None)
        if ready:
            if not label:
                label = self._request_json(f"{path}/labels", "POST", {"name": name, "color": "#00875a"})
            self._request_json(f"{path}/issues/{number}/labels", "POST", {"labels": [label["id"]]})
        elif label:
            self._request_json(f"{path}/issues/{number}/labels/{label['id']}", "DELETE")

    def ensure_review_hook(self, repo: str, url: str, secret: str) -> None:
        """Register one signed hook for the configured internal receiver."""
        path = f"{self._repo_path(repo)}/hooks"
        events = ["pull_request", "pull_request_sync", "pull_request_comment", "issue_comment", "push"]
        for hook in self._pages(path):
            if hook["config"].get("url") == url:
                if not hook["active"] or not set(events).issubset(hook["events"]):
                    raise ValueError("Existing Gitea review hook requires operator attention")
                return
        self._request_json(
            path, "POST", {
                "type": "gitea", "active": True, "events": events,
                "config": {"url": url, "content_type": "json", "secret": secret},
            },
        )

    def get_branch_sha_or_none(self, repo: str, branch: str) -> str | None:
        try:
            return self.get_branch_sha(repo, branch)
        except Exception:
            return None

    def get_review_diff(self, repo: str, base: str, head: str) -> str:
        """Read the lab's public Gitea comparison at two immutable commit IDs."""
        path = f"{self.org}/{urllib.parse.quote(repo, safe='')}/compare/{base}..{head}.diff"
        limit = 64 * 1024
        with urllib.request.urlopen(f"{self.base_url}/{path}", timeout=8.0) as resp:
            diff = resp.read(limit + 1)
        if len(diff) > limit or not diff.startswith(b"diff --git "):
            raise ValueError("Review requires a non-empty Gitea diff of at most 64 KiB")
        return diff.decode("utf-8")
