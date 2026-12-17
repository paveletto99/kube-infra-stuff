---
name: opencode-lab-kind
description: >-
  Operates the `agents-substrate/` OpenCode lab on Kind. Use to bootstrap or
  deploy `opencode-lab`, start or stop its existing node, diagnose why the
  cluster, dashboard, or agents are down, open dashboard and Gitea port
  forwards, or recover crashed Substrate actors.
---

# OpenCode Lab on Kind

## Pin the target and check health

Run from the repository root. Read [versions.env](../../../agents-substrate/versions.env) for the lab's cluster identity, kubeconfig, namespace, and pinned versions. Use that kubeconfig and context for every Kubernetes and Substrate command. Never switch the user's current context or use the root Makefile's other cluster targets.

```bash
source agents-substrate/versions.env
export KUBECONFIG="$KIND_KUBECONFIG_FILE"
export PATH="$PWD/agents-substrate/bin:$PATH"
context="kind-$KIND_CLUSTER_NAME"
kubectl --context "$context" --request-timeout=5s get --raw=/readyz
```

Repeat the setup in each new shell. Treat "check," "status," and "why" as read-only requests. Choose the next probe based on what failed:

| Signal | Next probe |
|---|---|
| API unreachable | Check `docker context show`, then `docker ps -a --filter "label=io.x-k8s.kind.cluster=$KIND_CLUSTER_NAME"`. Inspect the existing node container's state and error; correlate with Docker/systemd startup logs if it exited. A stopped node is not a missing cluster. |
| API ready, workload unhealthy | Get pods and Warning events in `$LAB_NAMESPACE` and `ate-system` with the pinned context. Read logs for the failing container; use `--previous` when it restarted. Compare rollout readiness with service endpoints. |
| API ready, browser unreachable | Check the local listeners and probe the port forwards. Use [port-forward.sh](../../../agents-substrate/scripts/port-forward.sh) when asked to open access; verify the dashboard `/healthz` and Gitea `/api/healthz` on the reported loopback ports. |
| Dashboard ready, agent errors | Run `kubectl ate --context "$context" get actors -a "$LAB_NAMESPACE"`. Read the affected actor's JSON status for `status.crash` and snapshots. Compare the actor error with the orchestrator's command delivery and completion states; a failed task alone does not prove the actor is down. |

Stop probing a layer once evidence identifies the first failing boundary. Summarize that evidence without printing Secret values, tokens, or prompt content.

## Change only the requested layer

- **Start or restart the cluster:** Identify the existing lab node by its Docker label. Start that stopped container in place; do not bootstrap over it. For a requested restart, first follow the shutdown procedure below. If a normal start fails, report the exact runtime error rather than restarting the host Docker daemon or WSL. Verify API readiness, then the lab and Substrate workloads.
- **Stop the cluster:** Let active turns finish. For each running lab actor, use `kubectl ate --context "$context" suspend actor <actor-name> -a "$LAB_NAMESPACE" --mode=sync`. Verify `SUSPENDED` and a completed durable snapshot before stopping the identified lab node. Stop if checkpointing fails. Leave the host daemon, registry, and other clusters alone.
- **Recover a crashed actor:** Follow [the recovery notes](../../../agents-substrate/docs/environment.md#recover-crashed-opencode-actors). Preview [recover-opencode-actors.py](../../../agents-substrate/scripts/recover-opencode-actors.py) with the exact actor names. Explain possible loss of local work since the snapshot and obtain approval before `--apply`. Check that the actor is running and the original OpenCode session and Gitea branch are reachable. Preserve command history; do not resend failed prompts automatically.
- **Bootstrap or deploy:** Read [provisioning.md](references/provisioning.md) for a new lab, a deploy, or a requested component rollout. For an existing lab, target only the component the user named.

Keep the node, PVCs, snapshots, and repositories by default. Cluster deletion or recreation requires a separate explicit request and a backup/restore decision; it is not a troubleshooting step.

## Report the result

Give the target, the first failure or healthy state, any authorized action, and the verification result. Say what is still broken or unverified. For example:

- "Why is the OpenCode lab down?" → Diagnose Docker, the API, or the affected service without changing it.
- "Get coder-04 working again" → Identify its task actor, preview recovery, and explain the snapshot rollback before asking for approval.
- "Bootstrap a new `opencode-lab`" → Confirm the target is absent and follow the provisioning order.
- "Restyle the dashboard" → Not a cluster-operations request; leave the cluster unchanged.
