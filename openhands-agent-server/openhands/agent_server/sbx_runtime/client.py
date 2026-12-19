"""Synchronous client that drives the local ``sbx`` CLI.

The registry lifecycle hooks are synchronous and run via ``asyncio.to_thread``,
so this client is blocking. Rather than speak the sandboxd HTTP API directly it
shells out to the ``sbx`` CLI — the supported interface for the local daemon —
and each operation is a short-lived subprocess, so one client is safe to share
across conversations and threads. The daemon is auto-discovered by the CLI, so
no endpoint configuration is needed.

Secrets never ride on a command line: the inner-server environment is handed to
``sbx run`` through a 0600 ``--env-file``, and ``execute_command`` strips
sensitive host env and redacts logged commands.
"""

from __future__ import annotations

import json
import shutil
from typing import Any

from openhands.sdk.logger import get_logger
from openhands.sdk.utils.command import execute_command


logger = get_logger(__name__)

# Only ``running`` counts as usable; the rest are transient or terminal.
SANDBOX_STATE_RUNNING = "running"

# ``sbx`` reports a missing sandbox the same way for every verb.
_NOT_FOUND_MARKER = "not found"


class SbxError(RuntimeError):
    """The ``sbx`` CLI exited non-zero.

    ``stderr`` keeps the CLI's message so callers can log or re-raise it.
    """

    def __init__(self, returncode: int, stderr: str) -> None:
        message = stderr.strip() or f"sbx exited with code {returncode}"
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class SandboxNotFound(SbxError):
    """The named sandbox does not exist."""


class SbxClient:
    """Blocking wrapper around the ``sbx`` CLI.

    ``sbx_bin`` overrides the binary path; the default resolves ``sbx`` on
    ``PATH``. ``default_timeout`` bounds the quick verbs (inspect, list, ports);
    creation and exec pass their own, longer timeouts.
    """

    def __init__(
        self, *, sbx_bin: str | None = None, default_timeout: float = 60.0
    ) -> None:
        self.sbx_bin = sbx_bin or shutil.which("sbx") or "sbx"
        self.default_timeout = default_timeout

    # ------------------------------------------------------------------
    # Subprocess helper
    # ------------------------------------------------------------------

    def _run(self, args: list[str], *, timeout: float | None = None) -> str:
        command = [self.sbx_bin, *args]
        try:
            result = execute_command(
                command,
                print_output=False,
                timeout=timeout if timeout is not None else self.default_timeout,
            )
        except FileNotFoundError as exc:
            raise SbxError(
                127, f"sbx CLI not found at {self.sbx_bin!r}; install it on PATH"
            ) from exc
        if result.returncode != 0:
            if _NOT_FOUND_MARKER in result.stderr:
                raise SandboxNotFound(result.returncode, result.stderr)
            raise SbxError(result.returncode, result.stderr)
        return result.stdout

    def _run_json(self, args: list[str], *, timeout: float | None = None) -> Any:
        output = self._run([*args, "--format", "json"], timeout=timeout)
        try:
            return json.loads(output)
        except json.JSONDecodeError as exc:
            raise SbxError(0, f"sbx returned non-JSON output: {output[:300]}") from exc

    # ------------------------------------------------------------------
    # Sandbox lifecycle
    # ------------------------------------------------------------------

    def create(
        self,
        *,
        name: str,
        kit_ref: str,
        mounts: list[str],
        env_file: str,
        cpus: int | None = None,
        memory: str | None = None,
        timeout: float = 300.0,
    ) -> None:
        """Create a detached sandbox from ``kit_ref`` and wait until it runs.

        ``mounts`` are positional workspace arguments: the first is the primary
        workspace, the rest are ``HOST[:TARGET][:ro]``. ``run -d`` blocks until
        the sandbox is running and the kit setup has completed.
        """
        args = ["run", "-d", "--name", name, "--no-progress", "--env-file", env_file]
        if cpus is not None:
            args += ["--cpus", str(cpus)]
        if memory:
            args += ["-m", memory]
        args.append(kit_ref)
        args.extend(mounts)
        self._run(args, timeout=timeout)

    def inspect(self, name: str) -> dict[str, Any]:
        sandbox = self._run_json(["inspect", name])
        if not isinstance(sandbox, dict):
            raise SbxError(0, f"sbx inspect returned unexpected shape: {sandbox!r}")
        return sandbox

    def list_sandboxes(self) -> list[dict[str, Any]]:
        sandboxes = self._run_json(["ls"])
        if not isinstance(sandboxes, list):
            raise SbxError(0, f"sbx ls returned unexpected shape: {sandboxes!r}")
        return [item for item in sandboxes if isinstance(item, dict)]

    def delete(self, name: str, *, force: bool = True) -> None:
        args = ["rm", "--force"] if force else ["rm"]
        args.append(name)
        self._run(args)

    def published_url(self, name: str, sandbox_port: int) -> str:
        """The host URL a kit-declared ``sandbox_port`` is published at."""
        ports = self._run_json(["port", "ls", name])
        if not isinstance(ports, list):
            raise SbxError(0, f"sbx port ls returned unexpected shape: {ports!r}")
        for port in ports:
            if (
                isinstance(port, dict)
                and port.get("sandbox_port") == sandbox_port
                and port.get("host_port")
            ):
                host_ip = port.get("host_ip") or "127.0.0.1"
                return f"http://{host_ip}:{port['host_port']}"
        raise SbxError(500, f"sandbox {name} publishes no port {sandbox_port}")

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def exec(self, name: str, command: list[str], *, timeout: float = 120.0) -> str:
        """Run ``command`` in the sandbox as its default user; return stdout."""
        args = ["exec", "--no-progress", name, "--", *command]
        return self._run(args, timeout=timeout)
