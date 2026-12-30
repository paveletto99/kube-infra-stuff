# Run the OpenCode lab and Telegram on another machine

Use this runbook to set up a fresh lab on a second machine or enable Telegram
on an existing lab host. If you only want to operate an existing lab from
another computer, skip to [Remote access](#remote-access). The Telegram
adapter runs on the lab host; the operator's phone needs only Telegram.

A fresh Kind cluster starts with empty storage. It does not copy tasks,
Gitea repositories, actor snapshots, or the Telegram cursor from another
host. A stateful migration needs a separate backup and restore. Use a
dedicated bot for each lab. If intentionally reusing a bot, stop the old
poller first; a fresh SQLite database will not remember commands accepted by
the old lab.

## 1. Identify the lab host

Use a trusted Linux amd64 host or Debian on WSL2 with a working local Docker
daemon. For a fresh install, also install Bash, Git, curl, Python 3.13, Kind,
kubectl, Helm, and Go. See [pinned versions](../versions.env) and the
[verified environment and provider limits](environment.md). The current
Substrate install script downloads the Linux amd64 plugin.

Check out this repository on the **lab host**. Run the commands below from
`agents-substrate/`. Repeat this shell setup for each new lab-host terminal:

```bash
source ./versions.env
export KUBECONFIG="$KIND_KUBECONFIG_FILE"
export PATH="$PWD/bin:$PATH"
context="kind-$KIND_CLUSTER_NAME"
lab() { kubectl --context "$context" -n "$LAB_NAMESPACE" "$@"; }

docker context show
docker ps -a --filter "label=io.x-k8s.kind.cluster=$KIND_CLUSTER_NAME"
```

Confirm Docker points at the intended host. With an existing node, verify
`lab --request-timeout=5s get --raw=/readyz` and check that
`kubectl config current-context` prints `kind-opencode-lab`. The setup
scripts use the current context in the dedicated lab kubeconfig. If the
node is stopped, resume that node and skip fresh provisioning.

### Fresh lab only

Run each stage after the previous one succeeds. Provision the model-router
settings in a local file outside the repository. The setup script reads
`providers.model-router.settings.apiKey`; the actor configuration and egress
rules also need to match the provider as described in the
[environment notes](environment.md#5-opencode-model-provider--egress-verification).

```bash
./scripts/bootstrap-cluster.sh
lab --request-timeout=5s get --raw=/readyz
./scripts/install-substrate.sh

lab apply -f manifests/00-namespace.yaml -f manifests/10-gitea.yaml
lab rollout status deployment/gitea --timeout=3m
./scripts/setup-gitea.sh --credentials-only

OPENCODE_CONFIG_SRC="$HOME/.config/opencode-lab/model.jsonc" \
  ./scripts/setup-opencode-actor.sh
./scripts/deploy-orchestrator.sh

./scripts/setup-gitea.sh
./scripts/seed-gitea-repos.sh
lab get deploy,pvc
```

The first Gitea setup pass creates the credential Secrets needed to start
the orchestrator. The second uses the running orchestrator to create the
organization and repositories. Only seed a fresh lab: seeding an existing
repository can write to `main`. Before enabling Telegram, verify the
[dashboard and Gitea](#remote-access) and run a small dashboard task to confirm
that the model and actor are reachable.

## 2. Provision Telegram Secrets

Create a dedicated bot in [BotFather](https://t.me/BotFather). Start a private
conversation with that bot and send `/start`. If you don't already know the
numeric `from.id` and `chat.id`, run this lookup before enabling the adapter.
Use it only on a bot with no other poller. It prompts for the token and looks
up the `/start` update [without acknowledging it](https://core.telegram.org/bots/api#getupdates).

```bash
python3 - <<'PY'
import getpass, json, re, urllib.request

token = getpass.getpass("BotFather token: ")
if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
    raise SystemExit("Invalid BotFather token format.")

def telegram(method):
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", timeout=10) as response:
            data = json.load(response)
        if data.get("ok") is True:
            return data["result"]
    except (OSError, ValueError, KeyError):
        pass
    raise SystemExit(f"{method} failed. Check the token, HTTPS access, and other pollers.")

if telegram("getWebhookInfo")["url"]:
    raise SystemExit("This bot has a webhook. Use a dedicated bot.")

matches = set()
for update in telegram("getUpdates?timeout=0&limit=100"):
    message = update.get("message", {})
    chat = message.get("chat", {})
    sender = message.get("from", {})
    if message.get("text") == "/start" and chat.get("type") == "private" and sender.get("is_bot") is False:
        matches.add((sender["id"], chat["id"]))
if len(matches) != 1:
    raise SystemExit("Expected one private /start sender. Check the bot and try again.")
user_id, chat_id = matches.pop()
print(f"Telegram user ID: {user_id}\nPrivate chat ID: {chat_id}")
PY
```

On the lab host, gather the three values interactively. Run this in Bash with
shell tracing off. The subshell removes its private temporary files on exit.
These commands create missing Secrets only; an `AlreadyExists` error indicates
that you should verify the existing configuration or rotate deliberately.

```bash
(
  set -euo pipefail
  set +x
  umask 077
  secret_dir=$(mktemp -d)
  trap 'rm -rf -- "$secret_dir"' EXIT

  read -rs -p 'BotFather token: ' bot_token
  printf '\n'
  test -n "$bot_token"
  printf '%s' "$bot_token" > "$secret_dir/token"
  unset bot_token

  read -r -p 'Telegram user ID: ' user_id
  read -r -p 'Private chat ID: ' chat_id
  if [[ ! "$user_id" =~ ^[1-9][0-9]{0,15}$ || ! "$chat_id" =~ ^[1-9][0-9]{0,15}$ ]] ||
     (( user_id >= 2**52 || chat_id >= 2**52 )); then
    printf 'Use positive Telegram IDs smaller than 2^52.\n' >&2
    exit 1
  fi
  printf '%s' "$user_id" > "$secret_dir/user-id"
  printf '%s' "$chat_id" > "$secret_dir/chat-id"

  lab create secret generic telegram-bot \
    --from-file=token="$secret_dir/token" \
    --from-file=user-id="$secret_dir/user-id" \
    --from-file=chat-id="$secret_dir/chat-id"

  python3 -c 'import secrets, sys; sys.stdout.write(secrets.token_hex(32))' |
    lab create secret generic telegram-adapter-auth --from-file=credential=/dev/stdin
)
```

The bot token and IDs are mounted as environment variables only in the
adapter. The separate `telegram-adapter-auth` credential is shared with the
orchestrator. The adapter needs DNS, outbound HTTPS to `api.telegram.org`,
and HTTP to `orchestrator.opencode-lab.svc.cluster.local:8080` inside the
trusted lab. It has no inbound listener.

## 3. Deploy and enable one poller

Check that the local Kind registry responds and that the Gitea and
orchestrator PVCs are bound. If upgrading an existing orchestrator with
custom Substrate access grants, inspect its access policy before running the
deploy script: the script can replace bindings when the orchestrator grant
is absent. Wait for active turns to settle before restarting it.

```bash
curl -fsS "http://127.0.0.1:${KIND_REGISTRY_PORT}/v2/"
lab get pvc
kubectl ate --context "$context" get access-policy -a "$LAB_NAMESPACE"

./scripts/deploy-orchestrator.sh

adapter_image="localhost:${KIND_REGISTRY_PORT}/telegram-adapter:v0.2.0"
docker build -t "$adapter_image" telegram-adapter
docker push "$adapter_image"
lab apply -f manifests/30-telegram-adapter.yaml
```

The manifest sets `replicas: 0`; applying it also disables an existing
poller. When the operator is ready and no other process consumes that bot
token, enable exactly one replica:

```bash
lab scale deployment/telegram-adapter --replicas=1
lab rollout status deployment/telegram-adapter --timeout=2m
lab logs deployment/telegram-adapter --tail=30
```

A successful rollout means the container started, not that Telegram works.
Send `/bots` from the allowlisted private chat and look for a bot list. Then
send `/status T-001`, replacing `T-001` with a task shown by `/bots`. To verify
delivery, use `/tell <task-id> <instruction>` on an operator-approved task.
The receipt should show a command ID; find the same ID under **Commands ·
FIFO** in the dashboard. For a PR correction, run the
[independent checks](gitea-pr-review.md) on the lab host and compare the
ready notification's SHA with the current Gitea PR head.

## Remote access

Keep port forwards bound to `127.0.0.1`. On the lab host, from
`agents-substrate/`, leave `./scripts/port-forward.sh` running. On the operator
computer, open an SSH tunnel to that host:

```bash
ssh -N -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:18080:127.0.0.1:18080 \
  -L 127.0.0.1:13000:127.0.0.1:13000 \
  operator@lab-host
```

Open the [dashboard](http://127.0.0.1:18080) and
[Gitea](http://127.0.0.1:13000) on the operator computer. Check
`curl -fsS http://127.0.0.1:18080/healthz` and
`curl -fsS http://127.0.0.1:13000/api/healthz` from that computer. No
Kubernetes credentials or Telegram Secrets are needed on the operator
computer. The dashboard trusts requests from the loopback forward; keep the
SSH account restricted to trusted operators.

## Troubleshooting and shutdown

| Symptom | Check first |
|---|---|
| `CreateContainerConfigError` | `lab describe deployment/telegram-adapter` and `lab get events --types=Warning`. Check the Secret names and key names without dumping values. |
| `ImagePullBackOff` | Confirm the tag in the Deployment was pushed to the local registry and Kind is using that registry. |
| Adapter reports a registered webhook or Telegram requests fail | Check the dedicated bot's webhook, confirm there is only one poller, and check HTTPS/DNS from the lab network. The adapter does not delete webhooks. |
| Orchestrator requests fail | Verify orchestrator health and that both deployments loaded the same `telegram-adapter-auth` credential. Restart both after changing it. |
| `/bots` returns no reply | Verify the bot username, private chat, and both numeric IDs. The adapter binds a bot ID to one chat in SQLite when it first opens its inbox. Use a different bot for a different chat. |
| Receipt missing after `/tell` | Check the task's command list before resending. A lost Telegram reply can leave a queued command. |
| Browser can't connect | Verify both loopback forwards on the lab host, then restart the SSH tunnel with both port mappings. |

To disable Telegram without touching the dashboard, PR inbox, or SQLite
state:

```bash
lab scale deployment/telegram-adapter --replicas=0
lab get pods -l app.kubernetes.io/name=telegram-adapter
```

Wait until no adapter pods remain before using that bot token elsewhere.
Close the operator's SSH tunnel and lab-host port forwards when finished.
See [delivery and recovery](telegram-adapter.md#delivery-and-recovery) for
replays and pending replies.
