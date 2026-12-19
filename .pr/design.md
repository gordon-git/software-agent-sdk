# Design: Docker Sandboxes conversation runtime (`sbx`)

## Goal

Give every OpenHands conversation its own fresh Docker Sandboxes micro-VM, so
each agent runs in a true VM-level sandbox instead of sharing one runtime.
Local daemon only (`sandboxd` on the host); no Docker Cloud.

## Architecture

The runtime slots into the existing conversation-runtime layer as a third
value of `Config.conversation_runtime`:

```
OH_CONVERSATION_RUNTIME=local | docker | sbx
```

- `openhands/agent_server/sbx_runtime/registry.py`
  - `SbxConversationRegistry(DockerConversationRegistry)` — subclassing keeps
    the `isinstance` contract the docker routers rely on (they are typed to
    `DockerConversationRegistry` / `ConversationContainer`).
  - `SbxConversationContainer(ConversationContainer)` — `container_id` holds
    the sandbox **name**; `stop()` deletes the sandbox; `is_running()` reads
    the sandbox state.
- `openhands/agent_server/sbx_runtime/client.py` — synchronous wrapper that
  shells out to the **`sbx` CLI** (the supported interface for the local
  daemon). Every operation is a short-lived `execute_command` subprocess, so a
  single client is safe to share across conversations and threads. The local
  daemon is auto-discovered by the CLI, so no endpoint configuration is needed.
- `config.py` — `"sbx"` added to the runtime literal; `sbx_kit_ref` field
  (`OH_SBX_KIT_REF`, an OCI reference or a local kit directory).
- `conversation_registry.py` — factory returns `SbxConversationRegistry` for
  `"sbx"`.

Everything runtime-agnostic is reused unchanged: the provisioning store
(`RuntimeIdentity`, per-conversation encryption keys and session API keys),
leases, idle eviction, and the reclaimer. Only lifecycle primitives differ:

| Primitive | docker | sbx |
|---|---|---|
| `_build_container` | `docker run` | `sbx run -d` (kit + mounts + `--env-file` + resources) |
| inner server start | image entrypoint runs it | kit entrypoint does **not** run detached → `sbx exec` nohup-starts it |
| `_wait_until_ready` | `docker inspect` polling | `GET {host}/health` polling + `sbx inspect` state check |
| container `stop()` | `docker stop` | `sbx rm --force <name>` |
| container `is_running()` | `docker inspect` | `sbx inspect <name>` state == `running` |
| `cleanup_stale_containers` | owner label filter | `sbx ls` filtered by name-convention prefix |

The shared `_build_runtime_env` helper in the docker registry was parameterized
over the state paths (docker mounts them at fixed container paths; sbx shares
host directories), so both runtimes hand the inner server identical
credentials and tracing configuration.

## CLI interaction (verified live against sandboxd v0.57.0)

The client drives the `sbx` binary (resolved from `PATH`; the binary must be
installed and the daemon reachable — both are the deployment's responsibility,
mirroring how the docker runtime requires `docker` on `PATH`).

- **Create**: `sbx run -d --name <name> --env-file <0600 file> [--cpus N]
  [-m MEM] <kit_ref> <mounts...>`. `run -d` blocks until the sandbox is running
  **and the kit setup has completed** (verified: a 20s setup delayed the return
  and the setup artifact was present when it returned), so the inner server can
  be exec-started immediately after create.
- **Inspect**: `sbx inspect <name> --format json` → `{id, name, state,
  detached, workspace, additional_workspaces, host_mounts, ports, ...}`.
- **List**: `sbx ls --format json` → array of `{name, id, status, ports, ...}`.
- **Delete**: `sbx rm --force <name>` (a running sandbox is refused without
  `--force`). Deleting leaves every host-mounted file intact (verified).
- **Ports**: `sbx port ls <name> --format json` → `[{host_ip, host_port,
  sandbox_port, protocol}]`; the kit-declared port 8000 is auto-published at
  create to an ephemeral loopback port.
- **Exec**: `sbx exec <name> -- <command>` runs as the sandbox user (uid 1000)
  and sees the env baked at create via `--env-file` (verified).

Secrets are never passed on a command line: the inner-server environment goes
to a 0600 temp file read by `--env-file`, and `execute_command` strips sensitive
host env and redacts logs.

## Mount strategy (verified live)

Positional workspace args (no `--mount`/host-mount@1):

- primary `workspace_dir` → mounted at its host absolute path;
- `workspace_dir:/workspace` → the routers hardcode `/workspace`;
- `persistence_dir`, `conversation_dir`, `worktrees_dir` (and any linked repo /
  git common dir) → bare args, mounted at their host paths.

Because the state directories keep their host paths inside the sandbox, the env
vars point at host paths (unlike docker, which uses container paths):
`OH_CONVERSATIONS_PATH` is the conversations **parent** (the inner
`ConversationService` appends `<conversation_id.hex>`, matching the mounted
per-conversation dir), `OH_PERSISTENCE_DIR`/`HOME` the persistence dir, and
`OH_CONVERSATION_WORKTREE_ROOT` the worktrees dir. Git worktrees and linked
repositories keep host paths so host and sandbox agree. Host dirs are uid 1000
mode 0700 and the sandbox user is uid 1000, so writes succeed both ways.

## Headless inner server (verified live)

The kit entrypoint does **not** run in detached mode (PID 1 is the template
keep-alive), so the registry starts the inner agent-server with
`sbx exec <name> -- bash -c 'nohup <launcher> >log 2>&1 &'`. The kit's setup
installs `openhands-agent-server` and writes the launcher
`/usr/local/bin/openhands-agent-server-launch` (which execs
`agent-server --host 0.0.0.0 --port 8000`); setup runs at create even when
detached. The backgrounded process survives after `sbx exec` returns and serves
on the published port (verified HTTP 200).

## Stop deletes the sandbox

`stop()` runs `sbx rm --force`, deleting the sandbox rather than stopping it:

- conversation state lives in the host-mounted directories, so a resumed
  conversation rebuilds a fresh sandbox from disk (matching docker `--rm`);
- deleting frees account sandbox slots (default limit: 10 concurrent).

Verified live: `rm --force` removes the sandbox and **every host-mounted file
survives**, including markers written from inside the sandbox.

## Ownership marking

sbx has no `--label`, so ownership is a name convention: sandboxes are named
`ohs-<owner>-<conversation_id.hex>` (`<owner>` is the docker registry's
path-hash). `cleanup_stale_containers` lists sandboxes and deletes those whose
name starts with `ohs-<owner>-`. The name fits the 2–63 char limit (61).

## LLM credentials

No LLM keys are baked into the kit or forwarded from the host environment.
The outer server forwards the conversation request — including the encrypted
LLM config — to the inner server, which decrypts it with the per-conversation
`OH_SECRET_KEY`. The kit only allows LLM endpoints through its egress policy.

## Configuration

| Env | Field | Meaning |
|---|---|---|
| `OH_CONVERSATION_RUNTIME=sbx` | `conversation_runtime` | select the runtime |
| `OH_SBX_KIT_REF` | `sbx_kit_ref` | kit ref (OCI or local dir); required for `sbx` |
| `OH_CONVERSATION_CONTAINER_MEMORY` / `_CPUS` | existing fields | passed as `-m` / `--cpus` |
| `OH_CONVERSATION_CONTAINER_STARTUP_TIMEOUT` | existing field | create + health-poll timeout |

The daemon is auto-discovered by the `sbx` CLI, so there is no endpoint
configuration; the binary must simply be on `PATH`.

## Testing

- `tests/agent_server/sbx_runtime/` — mocked-client unit tests mirroring
  `tests/agent_server/docker_runtime/test_registry.py` conventions: fresh
  sandbox per conversation, kit/mounts/env-file request shape, resource
  conversion, no host-env leakage, startup-failure cleanup, stop-deletes,
  stale sweep ownership filter, factory wiring, CLI error handling.
- `.pr/sbx_live_probe.py` — dev-only live end-to-end probe against the local
  daemon. It provisions a conversation, builds its sandbox from the in-repo
  kit, health-probes the exec-started inner server, checks the baked env and
  host mounts, then deletes the sandbox and confirms host state survives.
  Passed against sandboxd v0.57.0: sandbox ready in ~59s, inner server healthy
  on the published port, a marker written from inside the sandbox landed on the
  host and survived `rm --force`.