from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from openhands.agent_server.config import Config
from openhands.agent_server.conversation_registry import create_conversation_registry
from openhands.agent_server.persistence import ServerStores
from openhands.agent_server.sbx_runtime.client import SandboxNotFound
from openhands.agent_server.sbx_runtime.registry import (
    INNER_LAUNCHER,
    SbxConversationContainer,
    SbxConversationRegistry,
    cpus_to_int,
)
from openhands.sdk.conversation.request import ConversationContainerOptions


def read_env_file(path: str) -> dict[str, str]:
    env: dict[str, str] = {}
    with open(path) as stream:
        for line in stream:
            line = line.rstrip("\n")
            if "=" in line:
                key, value = line.split("=", 1)
                env[key] = value
    return env


class FakeSbxClient:
    """Records sbx client calls and serves canned sandbox data."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.created: list[dict[str, Any]] = []
        self.executed: list[tuple[str, list[str]]] = []
        self.deleted: list[str] = []
        self.sandboxes: dict[str, str] = {}
        self.list_result: list[dict[str, Any]] = []
        self._counter = 0

    def create(
        self,
        *,
        name: str,
        kit_ref: str,
        mounts: list[str],
        env_file: str,
        cpus: int | None = None,
        memory: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self.created.append(
            {
                "name": name,
                "kit_ref": kit_ref,
                "mounts": mounts,
                "env": read_env_file(env_file),
                "cpus": cpus,
                "memory": memory,
            }
        )
        self.sandboxes[name] = "running"

    def exec(
        self, name: str, command: list[str], *, timeout: float | None = None
    ) -> str:
        self.executed.append((name, command))
        return "started"

    def published_url(self, name: str, sandbox_port: int) -> str:
        self._counter += 1
        return f"http://127.0.0.1:3{self._counter:04d}"

    def inspect(self, name: str) -> dict[str, Any]:
        if name not in self.sandboxes:
            raise SandboxNotFound(1, "sandbox not found")
        return {"name": name, "state": self.sandboxes[name]}

    def delete(self, name: str, *, force: bool = True) -> None:
        if name not in self.sandboxes:
            raise SandboxNotFound(1, "sandbox not found")
        self.deleted.append(name)
        self.sandboxes.pop(name, None)

    def list_sandboxes(self) -> list[dict[str, Any]]:
        return self.list_result


def client_of(runtime: SbxConversationRegistry) -> FakeSbxClient:
    client = runtime.client
    assert isinstance(client, FakeSbxClient)
    return client


def registry(
    tmp_path, monkeypatch, idle_ttl: float | None = 1200, **config
) -> SbxConversationRegistry:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    monkeypatch.setattr(
        "openhands.agent_server.sbx_runtime.registry.SbxClient", FakeSbxClient
    )
    base: dict[str, Any] = {
        "conversations_path": tmp_path / "conversations",
        "workspace_path": tmp_path / "workspaces",
        "secret_key": SecretStr("outer-key"),
        "conversation_idle_ttl_seconds": idle_ttl,
        "conversation_runtime": "sbx",
        "sbx_kit_ref": "docker.io/test/agent-server-kit:latest",
    }
    base.update(config)
    server_config = Config(**base)
    return SbxConversationRegistry(
        server_config, ServerStores.from_config(server_config)
    )


def provision(runtime: SbxConversationRegistry, conversation_id: UUID) -> None:
    runtime.provisioning.create(conversation_id)


# ---------------------------------------------------------------------------
# Resource conversion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "expected"), [(2.0, 2), (1.5, 2), (0.5, 1), (3, 3)])
def test_cpus_to_int(value: float, expected: int):
    assert cpus_to_int(value) == expected


# ---------------------------------------------------------------------------
# _build_container
# ---------------------------------------------------------------------------


def build(
    runtime: SbxConversationRegistry, monkeypatch, conversation_id: UUID
) -> tuple[SbxConversationContainer, dict[str, Any]]:
    provision(runtime, conversation_id)
    monkeypatch.setattr(runtime, "_wait_until_ready", lambda container: None)
    before = len(client_of(runtime).created)
    container = runtime._build_container(conversation_id)
    assert len(client_of(runtime).created) == before + 1
    return container, client_of(runtime).created[-1]


def test_build_container_creates_a_fresh_sandbox_per_conversation(
    tmp_path, monkeypatch
):
    runtime = registry(tmp_path, monkeypatch)
    first_id, second_id = uuid4(), uuid4()
    first, first_request = build(runtime, monkeypatch, first_id)
    second, second_request = build(runtime, monkeypatch, second_id)

    assert isinstance(first, SbxConversationContainer)
    assert first_request is not second_request
    assert first.host.startswith("http://")
    assert first.container_id != second.container_id
    # Each conversation gets its own sandbox; none is shared or reused.
    assert client_of(runtime).deleted == []


def test_build_container_requests_the_configured_kit(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    _, request = build(runtime, monkeypatch, uuid4())
    assert request["kit_ref"] == "docker.io/test/agent-server-kit:latest"


def test_build_container_names_the_sandbox_with_the_owner_prefix(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    conversation_id = uuid4()
    container, request = build(runtime, monkeypatch, conversation_id)
    expected_name = f"ohs-{runtime.owner}-{conversation_id.hex}"
    assert request["name"] == expected_name
    # The container identity is the sandbox name every sbx operation uses.
    assert container.container_id == expected_name


def test_build_container_points_state_env_at_host_paths(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    conversation_id = uuid4()
    provision(runtime, conversation_id)
    monkeypatch.setattr(runtime, "_wait_until_ready", lambda container: None)
    runtime._build_container(conversation_id)

    env = client_of(runtime).created[0]["env"]
    runtime_dir = runtime.provisioning.runtime_dir(conversation_id)
    conversation_dir = runtime.conversation_dir(conversation_id)
    # The inner ConversationService appends <conversation hex>, so the env must
    # point at the conversations parent, not the per-conversation directory.
    assert env["OH_CONVERSATIONS_PATH"] == str(conversation_dir.parent)
    assert env["OH_PERSISTENCE_DIR"] == str(runtime_dir / "persistence")
    assert env["HOME"] == str(runtime_dir / "persistence")
    assert env["OH_CONVERSATION_WORKTREE_ROOT"] == str(runtime_dir / "worktrees")
    # The inner server still runs as a local runtime.
    assert env["OH_CONVERSATION_RUNTIME"] == "local"


def test_build_container_does_not_leak_the_host_environment(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    monkeypatch.setenv("SOME_HOST_ONLY_VAR", "secret-value")
    _, request = build(runtime, monkeypatch, uuid4())
    assert "SOME_HOST_ONLY_VAR" not in request["env"]


def test_build_container_mounts_workspace_and_state_directories(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    conversation_id = uuid4()
    _, request = build(runtime, monkeypatch, conversation_id)
    mounts = request["mounts"]
    workspace = str(runtime.workspace_dir(conversation_id))
    runtime_dir = runtime.provisioning.runtime_dir(conversation_id)
    # The workspace is the primary argument and is also bound at /workspace.
    assert workspace in mounts
    assert f"{workspace}:/workspace" in mounts
    # State directories keep their host paths.
    assert str(runtime_dir / "persistence") in mounts
    assert str(runtime.conversation_dir(conversation_id)) in mounts
    assert str(runtime_dir / "worktrees") in mounts


def test_build_container_exec_starts_the_inner_server(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    conversation_id = uuid4()
    container, _ = build(runtime, monkeypatch, conversation_id)
    executed = client_of(runtime).executed
    assert len(executed) == 1
    name, command = executed[0]
    assert name == container.container_id
    # The kit entrypoint does not run detached, so the launcher is exec-started.
    assert command[:2] == ["bash", "-c"]
    assert INNER_LAUNCHER in command[2]


def test_build_container_converts_docker_resources_to_sbx(tmp_path, monkeypatch):
    runtime = registry(
        tmp_path,
        monkeypatch,
        conversation_container_memory="2g",
        conversation_container_cpus=1.5,
    )
    conversation_id = uuid4()
    _, request = build(runtime, monkeypatch, conversation_id)
    assert request["cpus"] == 2
    assert request["memory"] == "2g"


def test_build_container_applies_container_option_overrides(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    conversation_id = uuid4()
    provision(runtime, conversation_id)
    identity = runtime.provisioning.load(conversation_id)
    runtime.provisioning.save(
        identity.model_copy(
            update={
                "container": ConversationContainerOptions(
                    memory="1g", cpus=1, browser=False
                )
            }
        )
    )
    monkeypatch.setattr(runtime, "_wait_until_ready", lambda container: None)
    runtime._build_container(conversation_id)

    request = client_of(runtime).created[0]
    assert request["cpus"] == 1
    assert request["memory"] == "1g"
    assert request["env"]["OH_ENABLE_BROWSER"] == "0"


def test_build_container_requires_a_kit_ref(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch, sbx_kit_ref="")
    conversation_id = uuid4()
    provision(runtime, conversation_id)
    with pytest.raises(RuntimeError, match="OH_SBX_KIT_REF"):
        runtime._build_container(conversation_id)


def test_build_container_removes_the_sandbox_when_startup_fails(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    conversation_id = uuid4()
    provision(runtime, conversation_id)

    def fail_ready(container):
        raise RuntimeError("health check never passed")

    monkeypatch.setattr(runtime, "_wait_until_ready", fail_ready)
    with pytest.raises(RuntimeError, match="health check"):
        runtime._build_container(conversation_id)

    # The half-started sandbox is cleaned up, not left running.
    deleted = client_of(runtime).deleted
    assert len(deleted) == 1
    assert deleted[0].startswith(f"ohs-{runtime.owner}-")


# ---------------------------------------------------------------------------
# Container lifecycle
# ---------------------------------------------------------------------------


def test_container_stop_deletes_the_sandbox(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    conversation_id = uuid4()
    container, _ = build(runtime, monkeypatch, conversation_id)
    container.stop()
    assert client_of(runtime).deleted == [container.container_id]


def test_container_is_running_reflects_sandbox_state(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    conversation_id = uuid4()
    container, _ = build(runtime, monkeypatch, conversation_id)
    assert container.is_running() is True
    client_of(runtime).sandboxes[container.container_id] = "stopped"
    assert container.is_running() is False


def test_container_is_running_is_false_once_deleted(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    conversation_id = uuid4()
    container, _ = build(runtime, monkeypatch, conversation_id)
    container.stop()
    assert container.is_running() is False
    assert container.sandbox_status() is None


# ---------------------------------------------------------------------------
# cleanup_stale_containers
# ---------------------------------------------------------------------------


def test_cleanup_deletes_only_sandboxes_owned_by_this_server(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    mine = f"ohs-{runtime.owner}-{uuid4().hex}"
    other = f"ohs-someone-else-{uuid4().hex}"
    client_of(runtime).list_result = [{"name": mine}, {"name": other}]
    client_of(runtime).sandboxes[mine] = "stopped"
    client_of(runtime).sandboxes[other] = "running"

    runtime.cleanup_stale_containers()

    assert client_of(runtime).deleted == [mine]


def test_cleanup_ignores_a_sandbox_that_vanished_mid_sweep(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    gone = f"ohs-{runtime.owner}-{uuid4().hex}"
    client_of(runtime).list_result = [{"name": gone}]
    # Not in the sandbox store, so delete reports it gone; the sweep continues.
    runtime.cleanup_stale_containers()
    assert client_of(runtime).deleted == []


# ---------------------------------------------------------------------------
# Runtime identity and factory wiring
# ---------------------------------------------------------------------------


def test_registry_serves_the_sbx_runtime_name(tmp_path, monkeypatch):
    runtime = registry(tmp_path, monkeypatch)
    assert runtime.conversation_runtime_name == "sbx"


def test_factory_selects_the_sbx_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    monkeypatch.setattr(
        "openhands.agent_server.sbx_runtime.registry.SbxClient", FakeSbxClient
    )
    config = Config(
        conversations_path=tmp_path / "conversations",
        workspace_path=tmp_path / "workspaces",
        secret_key=SecretStr("outer-key"),
        conversation_runtime="sbx",
        sbx_kit_ref="docker.io/test/agent-server-kit:latest",
    )
    runtime = create_conversation_registry(config, ServerStores.from_config(config))
    assert isinstance(runtime, SbxConversationRegistry)


def test_sbx_registry_is_a_docker_registry_subclass(tmp_path, monkeypatch):
    # Route checks and proxies rely on the docker-registry isinstance contract.
    from openhands.agent_server.docker_runtime.registry import (
        DockerConversationRegistry,
    )

    runtime = registry(tmp_path, monkeypatch)
    assert isinstance(runtime, DockerConversationRegistry)
