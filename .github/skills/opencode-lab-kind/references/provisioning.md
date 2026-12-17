# Provision or deploy the OpenCode lab

Run from the repository root using the lab kubeconfig and context from the skill. Verify the Docker context is the intended local runtime and check for **stopped as well as running** lab node containers before provisioning. If the node exists, resume it or deploy the requested component; do not take the fresh-install path. Check required tools against the scripts and use the pinned versions in [versions.env](../../../../agents-substrate/versions.env).

## Fresh lab

Run each stage only after its prerequisites are ready. Stop at the first failing stage and preserve the partially provisioned cluster for diagnosis.

1. Run [bootstrap-cluster.sh](../../../../agents-substrate/scripts/bootstrap-cluster.sh) to create the Kind cluster, Cilium and the local registry. Check API readiness, the node's `Ready` status and CoreDNS.
2. Run [install-substrate.sh](../../../../agents-substrate/scripts/install-substrate.sh) to install the pinned plugin and control plane. Check `ate-system` health before setting up the actor, and add `agents-substrate/bin` to `PATH` when using the plugin.
3. Apply only [00-namespace.yaml](../../../../agents-substrate/manifests/00-namespace.yaml) and [10-gitea.yaml](../../../../agents-substrate/manifests/10-gitea.yaml) with the pinned context. Wait for the Gitea rollout, then run [setup-gitea.sh](../../../../agents-substrate/scripts/setup-gitea.sh) and [seed-gitea-repos.sh](../../../../agents-substrate/scripts/seed-gitea-repos.sh). Check Gitea health and that the seeded repositories have `main`.
4. Run [setup-opencode-actor.sh](../../../../agents-substrate/scripts/setup-opencode-actor.sh) to configure the worker pool, atespace, and actor template. It reads a gitignored local model config; ask the user to provision it if missing, without printing or requesting the credential in chat. Check worker readiness and the smoke actor's presence.
5. Run [deploy-orchestrator.sh](../../../../agents-substrate/scripts/deploy-orchestrator.sh) to build the image, grant Substrate access and deploy the orchestrator. Apply [30-telegram-adapter.yaml](../../../../agents-substrate/manifests/30-telegram-adapter.yaml) if the default inactive adapter is wanted. Verify rollout, `/healthz`, and bound PVCs; use the port-forward script to verify browser access if requested.

Do not start a fresh deployment with [deploy-workloads.sh](../../../../agents-substrate/scripts/deploy-workloads.sh): it waits for the orchestrator, which needs the image and Gitea credential Secret produced by the setup steps.

## Existing lab

- For a restart of a named deployment, use `kubectl --context "$context" -n "$LAB_NAMESPACE" rollout restart deployment/<name>`, then wait for `rollout status` and check its actual health endpoint. Check whether it hosts active actors before restarting a worker or Substrate component. Suspend affected actors with durable snapshots first.
- For an orchestrator image deploy, read the current `opencode-lab` Substrate access bindings before running `deploy-orchestrator.sh`. The script can replace existing bindings if it does not find the orchestrator identity. If the grant is missing and other bindings exist, preserve those bindings and agree on how to add the grant before proceeding.
- Keep operator tasks, repos, and PVCs intact. Run the live Phase 2 or Phase 3 checkpoint scripts only when requested: they create real task state and the Phase 3 script restarts the orchestrator.
