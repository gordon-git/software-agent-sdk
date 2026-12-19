# OpenHands Agent Server sbx kit

A Docker Sandboxes kit that runs the headless OpenHands agent-server inside a
micro-VM. The agent-server's **sbx conversation runtime**
(`OH_CONVERSATION_RUNTIME=sbx`) creates one sandbox per conversation from this
kit, mounts the conversation's host state directories, publishes port 8000, and
proxies the REST API to the inner server.

## How it fits together

- The kit installs `openhands-agent-server==<pinned version>` with `uv tool
  install` and writes a launcher (`/usr/local/bin/openhands-agent-server-launch`)
  that execs `agent-server --host 0.0.0.0 --port 8000`.
- The kit declares no entrypoint: in detached mode the template keep-alive is
  PID 1, so the sbx conversation runtime starts the launcher itself with
  `sbx exec` (backgrounded) right after creating the sandbox, then health-probes
  the published port 8000.
- Per-conversation state (conversation events, persistence, workspace, git
  worktrees) lives in host directories that the runtime mounts into the
  sandbox at their host paths, so a sandbox can be deleted on stop without
  losing conversation state; a resumed conversation builds a fresh sandbox from
  disk.
- LLM configuration is not baked into the kit. The outer server forwards the
  conversation request — including the encrypted LLM config — to the inner
  server, which decrypts it with the per-conversation `OH_SECRET_KEY`. The
  kit only allows the LLM endpoints through its egress policy.

## Publishing

Requires the `sbx` CLI, logged in to Docker (`docker login` / `sbx` sign-in),
and push rights on the target Docker Hub repository.

```bash
DOCKERHUB_NAMESPACE=<your-namespace> TAG=latest ./push.sh
```

Then point the runtime at the published kit:

```bash
export OH_CONVERSATION_RUNTIME=sbx
export OH_SBX_KIT_REF=docker.io/<your-namespace>/sbx-openhands-agent-server:latest
```

`push.sh` stages `spec.yaml` + this README + the repository LICENSE, runs
`sbx kit validate`, and pushes one tag. Kit refs default to Docker Hub; a
`ghcr.io` ref is only accepted when the deployment allows it.

## Bumping the pinned version

The install step pins `openhands-agent-server` to a published PyPI release.
Bump the pin in `spec.yaml` whenever the runtime needs a newer server release,
and keep it at least the current repository version.

## Known limitations

- The kit install runs at sandbox apply time, so each conversation's first
  start pays the `uv tool install` latency. A pre-baked image (kit with the
  server baked into the base layer) is the follow-up optimization.
- The browser tool needs Chromium, which the `shell-docker` base image does
  not ship; keep `OH_ENABLE_BROWSER` off or extend the kit with a Chromium
  install.
- Egress is deny-all: conversations that call an LLM endpoint or package
  registry not listed in `permissions.network.allow` need a kit edit.