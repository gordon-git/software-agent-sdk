"""Own one Docker Sandboxes micro-VM per conversation.

Each conversation gets its own fresh sandbox, giving agents fine-grained
isolation instead of one shared runtime. The lifecycle primitives that differ
from the docker runtime are overridden: container creation shells out to the
``sbx`` CLI, the inner agent-server is exec-started (the kit entrypoint does not
run in detached mode), and stop removes the sandbox (conversation state lives in
the host-mounted directories, so a resumed conversation is rebuilt from disk).

State directories keep their host paths inside the sandbox, so the inner server
is pointed at host paths (unlike docker, which mounts them at container paths).
"""

from __future__ import annotations

import math
import os
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.error import URLError
from urllib.request import urlopen
from uuid import UUID

from openhands.agent_server.config import Config
from openhands.agent_server.docker_runtime.provisioning import RuntimeIdentity
from openhands.agent_server.docker_runtime.registry import (
    ConversationContainer,
    DockerConversationRegistry,
)
from openhands.agent_server.persistence import ServerStores
from openhands.agent_server.sbx_runtime.client import (
    SANDBOX_STATE_RUNNING,
    SandboxNotFound,
    SbxClient,
)
from openhands.sdk.conversation.request import ConversationContainerOptions
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

# The inner agent-server listens here; the kit declares and publishes it.
INNER_SERVER_PORT: Final[int] = 8000

# Ownership is a name convention (sbx has no labels): sandboxes this server
# instance created are named ``ohs-<owner>-<conversation hex>`` so a restart can
# sweep them. The name stays within sbx's 2-63 character limit.
_NAME_PREFIX: Final[str] = "ohs"

# The kit setup installs this launcher, which execs the inner agent-server on
# 0.0.0.0:8000. The registry exec-starts it because the kit entrypoint does not
# run in detached mode.
INNER_LAUNCHER: Final[str] = "/usr/local/bin/openhands-agent-server-launch"
INNER_SERVER_LOG: Final[str] = "/tmp/openhands-agent-server.log"

# Background the launcher so ``sbx exec`` returns while the server keeps running.
_START_COMMAND: Final[str] = (
    f"nohup {INNER_LAUNCHER} > {INNER_SERVER_LOG} 2>&1 & echo started"
)


def cpus_to_int(value: float) -> int:
    """Convert a fractional docker ``--cpus`` value to whole sbx CPUs."""
    return max(1, math.ceil(value))


@dataclass
class SbxConversationContainer(ConversationContainer):
    """A conversation runtime hosted by a Docker Sandboxes micro-VM.

    ``container_id`` holds the sandbox name, the stable identifier every sbx
    operation uses. The runtime is ephemeral: stopping deletes the sandbox
    because conversation state lives in the host-mounted directories, and a
    resumed conversation builds a fresh sandbox from disk.
    """

    client: SbxClient

    def stop(self) -> None:
        self.client.delete(self.container_id)

    def sandbox_status(self) -> str | None:
        """The sandbox lifecycle state, or ``None`` once it is gone."""
        try:
            sandbox = self.client.inspect(self.container_id)
        except SandboxNotFound:
            return None
        state = sandbox.get("state")
        return state if isinstance(state, str) else None

    def is_running(self) -> bool:
        return self.sandbox_status() == SANDBOX_STATE_RUNNING


class SbxConversationRegistry(DockerConversationRegistry):
    """One fresh Docker Sandboxes micro-VM per conversation."""

    conversation_runtime_name: str = "sbx"

    def __init__(self, config: Config, stores: ServerStores) -> None:
        super().__init__(config, stores)
        self.client = SbxClient()

    def _sandbox_name(self, conversation_id: UUID) -> str:
        return f"{_NAME_PREFIX}-{self.owner}-{conversation_id.hex}"

    def _write_env_file(self, env: dict[str, str]) -> str:
        """Write *env* to a 0600 temp file for ``sbx run --env-file``.

        Secrets never ride on a command line; the file is removed once the
        sandbox has baked the environment in.
        """
        fd, path = tempfile.mkstemp(prefix="oh-sbx-env-", suffix=".txt")
        try:
            with os.fdopen(fd, "w") as stream:
                for key, value in env.items():
                    stream.write(f"{key}={value}\n")
        except BaseException:
            os.unlink(path)
            raise
        return path

    def _sandbox_mounts(
        self,
        identity: RuntimeIdentity,
        workspace_dir: Path,
        persistence_dir: Path,
        conversation_dir: Path,
        worktrees_dir: Path,
    ) -> list[str]:
        """Positional ``sbx run`` workspace arguments.

        The workspace is the primary argument (mounted at its host path) and is
        also bound at ``/workspace``, the path the routers hardcode. The state
        directories are bare arguments mounted at their host paths, so the env
        vars that point at them resolve identically inside the sandbox. Git
        worktrees and linked repositories keep host paths so host and sandbox
        agree.
        """
        mounts = [
            str(workspace_dir),
            f"{workspace_dir}:/workspace",
            str(persistence_dir),
            str(conversation_dir),
            str(worktrees_dir),
        ]
        repo_mount = identity.worktree_repository_path
        if repo_mount is not None and str(repo_mount) != str(workspace_dir):
            mounts.append(str(repo_mount))
        git_common_dir = identity.worktree_git_common_dir_path
        if git_common_dir is not None and (
            repo_mount is None or not git_common_dir.is_relative_to(repo_mount)
        ):
            mounts.append(str(git_common_dir))
        return mounts

    def _resources(
        self, options: ConversationContainerOptions
    ) -> tuple[int | None, str | None]:
        cpus = (
            options.cpus
            if options.cpus is not None
            else self.config.conversation_container_cpus
        )
        memory = options.memory or self.config.conversation_container_memory
        return (cpus_to_int(cpus) if cpus is not None else None, memory or None)

    def _build_container(self, conversation_id: UUID) -> SbxConversationContainer:
        identity = self.provisioning.load(conversation_id)
        options = identity.container or ConversationContainerOptions()
        runtime_dir = self.provisioning.runtime_dir(conversation_id)
        persistence_dir = self.provisioning.direct_child(runtime_dir, "persistence")
        worktrees_dir = self.provisioning.direct_child(runtime_dir, "worktrees")
        conversation_dir = self.conversation_dir(conversation_id)
        workspace_dir = self.workspace_dir(conversation_id)
        for directory in (
            persistence_dir,
            worktrees_dir,
            conversation_dir,
            workspace_dir,
        ):
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)

        if not self.config.sbx_kit_ref:
            raise RuntimeError(
                "The sbx conversation runtime requires OH_SBX_KIT_REF to point at "
                "the inner agent-server kit"
            )

        env = self._build_runtime_env(
            identity,
            options,
            conversations_path=str(conversation_dir.parent),
            persistence_dir=str(persistence_dir),
            worktree_root=str(worktrees_dir),
        )
        name = self._sandbox_name(conversation_id)
        cpus, memory = self._resources(options)
        env_file = self._write_env_file(env)
        try:
            self.client.create(
                name=name,
                kit_ref=self.config.sbx_kit_ref,
                mounts=self._sandbox_mounts(
                    identity,
                    workspace_dir,
                    persistence_dir,
                    conversation_dir,
                    worktrees_dir,
                ),
                env_file=env_file,
                cpus=cpus,
                memory=memory,
                timeout=self.config.conversation_container_startup_timeout,
            )
            self.client.exec(name, ["bash", "-c", _START_COMMAND])
            container = SbxConversationContainer(
                host=self.client.published_url(name, INNER_SERVER_PORT),
                api_key=identity.api_key.get_secret_value(),
                container_id=name,
                client=self.client,
            )
            self._wait_until_ready(container)
            return container
        except BaseException:
            with suppress(SandboxNotFound):
                self.client.delete(name)
            raise
        finally:
            with suppress(OSError):
                os.unlink(env_file)

    def _wait_until_ready(self, container: ConversationContainer) -> None:
        assert isinstance(container, SbxConversationContainer)
        deadline = time.monotonic() + self.config.conversation_container_startup_timeout
        while time.monotonic() < deadline:
            try:
                with urlopen(container.host + "/health", timeout=1) as response:
                    if 200 <= response.status < 300:
                        return
            except (URLError, TimeoutError, ConnectionError):
                pass
            status = container.sandbox_status()
            if status != SANDBOX_STATE_RUNNING:
                raise RuntimeError(
                    f"Conversation sandbox stopped during startup (state {status!r})"
                )
            time.sleep(1)
        raise RuntimeError("Conversation sandbox failed to become healthy in time")

    def cleanup_stale_containers(self) -> None:
        """Delete sandboxes this server instance created in an earlier run."""
        prefix = f"{_NAME_PREFIX}-{self.owner}-"
        try:
            sandboxes = self.client.list_sandboxes()
        except Exception:
            logger.warning("Failed to list stale sandboxes", exc_info=True)
            return
        for sandbox in sandboxes:
            name = sandbox.get("name")
            if not isinstance(name, str) or not name.startswith(prefix):
                continue
            try:
                self.client.delete(name)
            except SandboxNotFound:
                pass
            except Exception:
                logger.warning("Failed to clean stale sandbox %s", name, exc_info=True)
