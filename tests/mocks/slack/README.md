# Mock Slack server

A lightweight Slack Web API and Socket Mode emulator with an embedded browser UI for exercising `a2a/gateway`'s Slack integration without a real Slack workspace. Both automated tests and the browser UI drive and read state through the same Slack Web API JSON endpoints.

## What it implements

- **Slack Web API (`/api/*`):** `auth.test`, `apps.connections.open`, `chat.postMessage`, `chat.update`, `chat.postEphemeral`, `conversations.{create,history,info,list,members,open,replies,setTopic}`, `users.{info,list}`, `reactions.{add,remove}`, `agents.sessions.{setStatus,rename}`, and a passthrough returning `{"ok": true}` for other methods.
  - Requests carrying a user token (`Authorization: Bearer xoxp-<userID>`, e.g. `xoxp-UJUSTIN`) post as that workspace member and deliver the resulting `events_api` message event over Socket Mode.
  - Requests carrying a bot token (`Authorization: Bearer xoxb-...`) post as the bot (`UBOT001`) without looping back into Socket Mode.
- **Socket Mode (`/socket`):** WebSocket endpoint delivering `hello`, `events_api` (`message`, `thread_broadcast`, `agent_session_stopped`), and `interactive` (`block_actions` for Block Kit buttons and `feedback_buttons`).
- **Mock-only client hooks (`/api/mock.*`):** `mock.status` (gateway connection & session status metadata), `mock.events` (SSE change ticks), `mock.blockAction` (interactive button/feedback clicks), `mock.stopSession` (`agent_session_stopped`), and `mock.createUser`.
- **Browser UI (`/`):** Two-pane Slack-style workspace with a collapsible third thread pane, date-grouped message timeline, and bottom-left user switcher, rendered directly from `/api/users.list`, `/api/conversations.list`, `/api/conversations.history`, and `/api/conversations.replies`.

## Run locally

```bash
go -C tests/mocks/slack run . -listen :8081 -db /tmp/mock-slack.db
```

Omit `-db` (or `MOCK_SLACK_DB_PATH`) to run purely in memory.

Point a local `a2a/cmd/gateway` at it:

```bash
SLACK_BOT_TOKEN=xoxb-mock-dev-bot-token \
SLACK_APP_TOKEN=xapp-mock-dev-app-token \
A2A_SLACK_API_URL=http://127.0.0.1:8081/api/ \
go -C a2a run ./cmd/gateway
```

Drive a turn via Slack Web API JSON:

```bash
# Post as Justin in #ops (C01OPS001)
curl -s -X POST http://127.0.0.1:8081/api/chat.postMessage \
  -H "Authorization: Bearer xoxp-UJUSTIN" \
  -H "Content-Type: application/json" \
  -d '{"channel":"C01OPS001","text":"<@UBOT001> list namespaces"}'

# Read the thread back
curl -s "http://127.0.0.1:8081/api/conversations.replies?channel=C01OPS001&ts=<ts>"
```

## Deploy to a dev cluster

1. Build and push the image:

   ```bash
   export MOCK_SLACK_IMAGE="us-central1-docker.pkg.dev/${PROJECT_ID}/dev/mock-slack:latest"
   docker build --platform linux/amd64 -t "${MOCK_SLACK_IMAGE}" tests/mocks/slack
   docker push "${MOCK_SLACK_IMAGE}"
   ```

2. Create the mock token Secret and apply the manifests (`PersistentVolumeClaim/mock-slack-data`, `Deployment/mock-slack`, `Service/mock-slack`, and `NetworkPolicy`s):

   ```bash
   kubectl create secret generic mock-slack-tokens \
     -n kubeagents-system \
     --from-literal=bot-token=xoxb-mock-dev \
     --from-literal=app-token=xapp-mock-dev \
     --dry-run=client -o yaml | kubectl apply -f -
   envsubst < tests/mocks/slack/manifests/k8s.yaml.template | kubectl apply -f -
   kubectl rollout status deployment/mock-slack -n kubeagents-system
   ```

3. Forward `A2A_SLACK_API_URL` from the operator to `platform-agent-a2a-gateway` and enable Slack on `PlatformAgent/platform-agent`:

   ```bash
   kubectl set env deployment/kube-agents-controller-manager -n kubeagents-system \
     A2A_SLACK_API_URL=http://mock-slack.kubeagents-system.svc.cluster.local:8080/api/
   kubectl patch platformagent platform-agent -n kubeagents-system --type=merge -p '{
     "spec": {
       "integration": {
         "slack": {
           "enabled": true,
           "botTokenSecretRef": {"name": "mock-slack-tokens", "key": "bot-token"},
           "appTokenSecretRef": {"name": "mock-slack-tokens", "key": "app-token"},
           "homeChannel": "C01OPS001",
           "homeChannelName": "#ops"
         }
       }
     }
   }'
   ```

4. Port-forward the UI and open `http://localhost:8081`:

   ```bash
   kubectl port-forward svc/mock-slack -n kubeagents-system 8081:8080
   ```
