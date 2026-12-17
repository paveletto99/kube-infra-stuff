# Phase 1 — Local Environment Record & Resume Boundary

Recorded on 2026-12-11 after verifying all Phase 1 checkpoints on the `opencode-lab` Kind + Cilium cluster.

## 1. Host & Runtime Inventory

| Property | Recorded Value |
|---|---|
| Host OS | Debian GNU/Linux 13 (`trixie`, 13.7) on WSL2 |
| WSL version | `2.5.10.0` (Windows `10.0.26300.9974`, WSLg `1.0.66`) |
| Linux kernel | `6.6.87.2-microsoft-standard-WSL2` |
| CPU architecture / vCPUs | `x86_64` (`amd64`), 22 vCPUs exposed to Docker |
| Available RAM / Swap | 31 GiB total RAM (~24 GiB available before lab deploy), 8.0 GiB swap |
| Disk (`/`) | 1007 GiB total, 753 GiB available (22% used on `/dev/sdd`) |
| Docker daemon | Context `default`, Docker Engine `29.9.2` |
| `/dev/kvm` | Present and passed into the Kind node (`crw-rw-rw-`); default actors use `gvisor` |
| Host neighbor table (`net.ipv4.neigh.default.gc_thresh3`) | `1024` (sufficient for the 10-coder lab; raise only above ~1,000 sandboxes) |

## 2. Pinned Versions Exercised Together

Source of truth: [`../versions.env`](../versions.env)

| Component | Pinned Version / Image |
|---|---|
| `kind` | `v0.33.0` |
| Kubernetes (`kindest/node`) | `v1.36.4` (`kindest/node:v1.36.4@sha256:099e049362a1526b2db71494e1947aae99bd16290d7c895f2b7ea312e3cbfaed`) |
| CNI (Cilium) | `1.20.5` (`kubeProxyReplacement: true`, Gateway API `v1.6.1`, `kube-proxy` removed) |
| Local registry | `kind-registry` (`registry:2` on `127.0.0.1:5000`, attached to Docker `kind` network) |
| Agent Substrate | `v1.0.1` (`ghcr.io/agent-substrate/substrate/*:v1.0.1`, `kubectl-ate v1.0.1`, `gvisor` sandbox class, Envoy dataplane, `k8s.io` credential provider) |
| Gitea | `28.4.0` (`docker.gitea.com/gitea:28.4.0-rootless`) |
| OpenCode | `v2.4.4` (`ghcr.io/anomalyco/opencode:2.4.4`, wrapped as `localhost:5000/opencode-actor:v2.4.4`) |
| Host CLI tools | `kubectl v1.36.1`, `helm v4.0.0`, `go 1.27.2`, `python 3.13.5`, `rustc/cargo 1.99.0` |

## 3. Substrate Counter Checkpoint

- **Actor:** `my-counter-1` in atespace `ate-demo-counter` (template `ate-demo-counter/counter`, `SNAPSHOT_FIDELITY_MEMORY`)
- **Request 1 (cold activation):** `preserved memory count: 1 | preserved file counter: 1 | preserved rootfs counter: 1` on `ate-demo-counter/counter-844d96c4b9-6kk7b`
- **Suspend (`--mode=sync`):** transitioned to `ACTOR_STATE_SUSPENDED` (worker `<none>`, snapshot uploaded to in-cluster `rustfs` bucket `gs://ate-snapshots/`)
- **Request 2 (on-demand resume):** `preserved memory count: 2 | preserved file counter: 2 | preserved rootfs counter: 2` on `ate-demo-counter/counter-844d96c4b9-7qp2t` (resumed onto a different worker pod with memory, durable volume, and rootfs counters preserved)

## 4. Core Cluster Workloads & Access

Namespace: `opencode-lab` (labeled `ate.dev/api-access=true` for Substrate API NetworkPolicy access).

| Workload | Kind / Replicas | Persistent Storage | Internal Service (ClusterIP) | Local Browser Port-Forward |
|---|---|---|---|---|
| `gitea` | Deployment (`1`, `Recreate`) | `pvc/gitea-data` (`5Gi`, `standard`) | `gitea.opencode-lab.svc.cluster.local:3000` | `http://localhost:13000` |
| `orchestrator` | Deployment (`1`, `Recreate`) | `pvc/orchestrator-data` (`1Gi`, `standard`, SQLite `/data/orchestrator.db`) | `orchestrator.opencode-lab.svc.cluster.local:8080` | `http://localhost:18080` |
| `telegram-adapter` | Deployment (`0` by default, optional) | None (Phase 5 will add cursor persistence / orchestrator API) | `telegram-adapter.opencode-lab.svc.cluster.local:8081` | N/A (outbound polling in Phase 5) |

Run [`../scripts/port-forward.sh`](../scripts/port-forward.sh) from Debian/WSL2 to expose Gitea (`http://localhost:13000`) and the Orchestrator dashboard (`http://localhost:18080`) to a Windows browser. Port `13000` is used instead of `3000` because `cloud-provider-kind` currently binds `0.0.0.0:3000` on this host.

## 5. OpenCode Model Provider & Egress Verification

- **Provider / Model:** `model-router` / `model-router` (`@opencode/ai/providers/openai-compatible` against `https://opanai-dev.openai.azure.com/openai/v1/`)
- **Credential handling (zero-trust):**
  - Inside the actor container ([`../opencode-actor/opencode.actor.jsonc`](../opencode-actor/opencode.actor.jsonc)), `apiKey` is only the placeholder `substrate-egress-injected`.
  - The real API key is synced from the gitignored local `agents-substrate/opencode.jsonc` into Kubernetes Secret `opencode-lab/model-router-credentials` (`api-key`).
  - `ate-system/k8s-credential-provider-namespace-policy` grants atespace `opencode-lab` read access solely to namespace `opencode-lab`.
  - The actor's `EgressPolicy` ([`../opencode-actor/egress-policy.yaml`](../opencode-actor/egress-policy.yaml)) allows HTTPS (port 443) to `opanai-dev.openai.azure.com` with `replaceHeaders` (`Authorization: Bearer <secret>`) and internal HTTP (port 3000) to `gitea.opencode-lab.svc.cluster.local`; all other outbound traffic is denied by default.
  - The actor mounts Substrate's projected `systemInfo` trust bundle (`egress-mitm.ate.dev` + `system-roots.ate.dev`) so `opencode` validates `atenet-egress`'s MITM certificates.
- **Recorded limits:**
  - **Provider concurrency limit:** `2` concurrent coders (initial milestone) / `10` concurrent coders (target rehearsal cap; record actual observed peak in Phase 6).
  - **Demo spending limit:** `$10 USD`.
- **Verified actor prompt:**
  - Actor `opencode-smoke` (template `opencode-lab/opencode-coder`, golden tag `2e78677f-c375-4cc6-8b74-aa9b5ed94fca`) ran session `ses_d99cab011fferX6vCnV2h8901b` via `POST /api/session` and `POST /api/session/{id}/prompt`.
  - `atenet-egress` logged `leg="mitm"`, `authority="opanai-dev.openai.azure.com"`, `path="/openai/v1/chat/completions"`, `status=200`.
  - Model replied with exact token `OPENCODE_SUBSTRATE_OK`.
  - After `kubectl ate suspend actor opencode-smoke -a opencode-lab --mode=sync`, resuming the actor preserved session `ses_d99cab011fferX6vCnV2h8901b` and its message history intact.

## 6. Resume Boundary

| Event | Preserved State | Verification |
|---|---|---|
| **Closing the browser / disconnecting port-forward** | All cluster state (Gitea repos/PRs, orchestrator SQLite DB, Substrate actors & snapshots) remains unaffected. Re-run `scripts/port-forward.sh` to reconnect. | Verified by stopping and restarting port-forwards. |
| **Pod restart (`gitea`, `orchestrator`)** | `gitea-data` (5Gi RWO PVC) preserves SQLite DB, config, and Git repositories; `orchestrator-data` (1Gi RWO PVC) preserves `/data/orchestrator.db`. Both Deployments use `strategy: Recreate` to avoid RWO attach conflicts. | Verified via `kubectl -n opencode-lab rollout restart deploy/gitea deploy/orchestrator`: orchestrator persisted `boot_count` incremented `1 -> 2` and Gitea `/api/healthz` remained `pass`. |
| **Actor suspension (`my-counter-1`, `opencode-smoke`)** | Substrate captures memory, rootfs, and `/workspace` `durableDir` into in-cluster `rustfs` (`gs://ate-snapshots/`) and releases the worker pod; next routed request resumes the actor transparently. | Verified on `my-counter-1` (`1 -> 2` across worker pods) and `opencode-smoke` (session `ses_d99cab011fferX6vCnV2h8901b` intact after sync suspend/resume). |
| **Rebuilding / deleting the Kind cluster** | **Outside the default resume boundary.** `local-path` PVs (`gitea-data`, `orchestrator-data`, Substrate `postgres-0`, `rustfs`) live inside the Kind node container and are deleted when `kind delete cluster` runs. Supporting cluster rebuild survival requires an explicit backup/restore test (dumping Gitea data, orchestrator SQLite DB, Substrate Postgres, and RustFS snapshots). | Documented boundary; scripts under `scripts/` allow fast clean reprovisioning. |

### Recover crashed OpenCode actors

If WSL or a Substrate worker restarts with a live actor, Substrate may mark it `ACTOR_STATE_CRASHED`. Unlike suspended actors, crashed actors do not wake on a dashboard request. Suspend idle actors with `kubectl ate suspend actor <actor> -a opencode-lab --mode=sync` before a planned shutdown so they have a durable snapshot.

With the cluster running, use [recover-opencode-actors.py](../scripts/recover-opencode-actors.py) from the repository root. Pass the exact actor names shown by `kubectl ate get actors -a opencode-lab`:

```bash
python3 agents-substrate/scripts/recover-opencode-actors.py task-t-001-coder-04 task-t-002-coder-05
python3 agents-substrate/scripts/recover-opencode-actors.py --apply task-t-001-coder-04 task-t-002-coder-05
```

The first command only previews; the second reverts crashed actors with a completed durable snapshot and verifies they resume. Run only one recovery at a time and pause dashboard commands for those actors until it completes. Local work since the snapshot may be lost, but recovery does not reset Gitea branches or the orchestrator database. Check the original session and branch before resending failed commands. If a revert succeeded but the actor is still suspended, resume it normally instead of reverting again.

## 7. Scripts Reference

1. [`../scripts/bootstrap-cluster.sh`](../scripts/bootstrap-cluster.sh) — creates the `opencode-lab` Kind + Cilium cluster using [`../kind-cilium/`](../kind-cilium).
2. [`../scripts/install-substrate.sh`](../scripts/install-substrate.sh) — installs `kubectl-ate v1.0.1`, Agent Substrate `v1.0.1`, and the Counter demo.
3. [`../scripts/deploy-workloads.sh`](../scripts/deploy-workloads.sh) — deploys Gitea, the orchestrator, and the optional Telegram adapter into `opencode-lab`.
4. [`../scripts/setup-opencode-actor.sh`](../scripts/setup-opencode-actor.sh) — syncs the `model-router` Secret, builds/pushes the OpenCode actor image, deploys the `opencode-coders` WorkerPool, creates the `opencode-coder` template, and applies the egress policy to `opencode-smoke`.
5. [`../scripts/port-forward.sh`](../scripts/port-forward.sh) — forwards Gitea (`localhost:13000`) and the Orchestrator dashboard (`localhost:18080`) for the Windows browser.
