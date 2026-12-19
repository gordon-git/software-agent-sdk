import subprocess
from collections.abc import Callable

import pytest

import openhands.agent_server.sbx_runtime.client as client_module
from openhands.agent_server.sbx_runtime.client import (
    SandboxNotFound,
    SbxClient,
    SbxError,
)


Responder = Callable[[list[str]], tuple[int, str, str]]


class FakeSbx:
    """Patches ``execute_command``, records invocations, serves canned results."""

    def __init__(self, monkeypatch, responder: Responder) -> None:
        self.calls: list[list[str]] = []
        self._responder = responder
        monkeypatch.setattr(client_module, "execute_command", self._execute)

    def _execute(
        self,
        cmd: list[str],
        env=None,
        cwd=None,
        timeout=None,
        print_output: bool = True,
    ) -> subprocess.CompletedProcess:
        self.calls.append(list(cmd))
        returncode, stdout, stderr = self._responder(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)


def make_client(monkeypatch, responder: Responder) -> tuple[SbxClient, FakeSbx]:
    fake = FakeSbx(monkeypatch, responder)
    return SbxClient(sbx_bin="sbx"), fake


def ok(payload: str) -> Responder:
    return lambda cmd: (0, payload, "")


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


def test_nonzero_exit_raises_sbx_error(monkeypatch):
    client, _ = make_client(monkeypatch, lambda cmd: (1, "", "daemon refused"))
    with pytest.raises(SbxError, match="daemon refused"):
        client.inspect("sbx-1")


def test_missing_sandbox_raises_sandbox_not_found(monkeypatch):
    client, _ = make_client(
        monkeypatch, lambda cmd: (1, "", "error: sandbox 'sbx-1' not found")
    )
    with pytest.raises(SandboxNotFound):
        client.inspect("sbx-1")


def test_missing_binary_raises_a_clear_error(monkeypatch):
    def responder(cmd):
        raise FileNotFoundError(cmd[0])

    client, _ = make_client(monkeypatch, responder)
    with pytest.raises(SbxError, match="not found"):
        client.inspect("sbx-1")


def test_non_json_output_raises_sbx_error(monkeypatch):
    client, _ = make_client(monkeypatch, ok("progress noise, not json"))
    with pytest.raises(SbxError, match="non-JSON"):
        client.inspect("sbx-1")


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


def test_create_builds_the_detached_run_command(monkeypatch):
    client, fake = make_client(monkeypatch, ok(""))
    client.create(
        name="ohs-abc-123",
        kit_ref="docker.io/test/kit:latest",
        mounts=["/host/ws", "/host/ws:/workspace"],
        env_file="/tmp/env.txt",
        cpus=2,
        memory="4g",
    )
    assert fake.calls == [
        [
            "sbx",
            "run",
            "-d",
            "--name",
            "ohs-abc-123",
            "--no-progress",
            "--env-file",
            "/tmp/env.txt",
            "--cpus",
            "2",
            "-m",
            "4g",
            "docker.io/test/kit:latest",
            "/host/ws",
            "/host/ws:/workspace",
        ]
    ]


def test_create_omits_resources_when_unset(monkeypatch):
    client, fake = make_client(monkeypatch, ok(""))
    client.create(
        name="ohs-abc-123",
        kit_ref="kit",
        mounts=["/host/ws"],
        env_file="/tmp/env.txt",
    )
    cmd = fake.calls[0]
    assert "--cpus" not in cmd
    assert "-m" not in cmd


# ---------------------------------------------------------------------------
# Read verbs
# ---------------------------------------------------------------------------


def test_inspect_parses_json(monkeypatch):
    client, fake = make_client(monkeypatch, ok('{"name": "sbx-1", "state": "running"}'))
    sandbox = client.inspect("sbx-1")
    assert sandbox == {"name": "sbx-1", "state": "running"}
    assert fake.calls == [["sbx", "inspect", "sbx-1", "--format", "json"]]


def test_list_sandboxes_parses_json(monkeypatch):
    client, fake = make_client(monkeypatch, ok('[{"name": "a"}, {"name": "b"}]'))
    assert [s["name"] for s in client.list_sandboxes()] == ["a", "b"]
    assert fake.calls == [["sbx", "ls", "--format", "json"]]


def test_list_sandboxes_filters_non_dict_entries(monkeypatch):
    client, _ = make_client(monkeypatch, ok('[{"name": "a"}, "junk", 3]'))
    assert client.list_sandboxes() == [{"name": "a"}]


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


def test_delete_forces_by_default(monkeypatch):
    client, fake = make_client(monkeypatch, ok(""))
    client.delete("sbx-1")
    assert fake.calls == [["sbx", "rm", "--force", "sbx-1"]]


def test_delete_can_skip_force(monkeypatch):
    client, fake = make_client(monkeypatch, ok(""))
    client.delete("sbx-1", force=False)
    assert fake.calls == [["sbx", "rm", "sbx-1"]]


# ---------------------------------------------------------------------------
# Ports
# ---------------------------------------------------------------------------


def test_published_url_builds_the_loopback_url(monkeypatch):
    payload = '[{"host_ip": "127.0.0.1", "host_port": 32768, "sandbox_port": 8000}]'
    client, fake = make_client(monkeypatch, ok(payload))
    assert client.published_url("sbx-1", 8000) == "http://127.0.0.1:32768"
    assert fake.calls == [["sbx", "port", "ls", "sbx-1", "--format", "json"]]


def test_published_url_defaults_an_empty_host_ip_to_loopback(monkeypatch):
    payload = '[{"host_ip": "", "host_port": 32768, "sandbox_port": 8000}]'
    client, _ = make_client(monkeypatch, ok(payload))
    assert client.published_url("sbx-1", 8000) == "http://127.0.0.1:32768"


def test_published_url_raises_when_the_port_is_not_published(monkeypatch):
    client, _ = make_client(monkeypatch, ok("[]"))
    with pytest.raises(SbxError, match="publishes no port"):
        client.published_url("sbx-1", 8000)


# ---------------------------------------------------------------------------
# Exec
# ---------------------------------------------------------------------------


def test_exec_passes_the_command_after_the_separator(monkeypatch):
    client, fake = make_client(monkeypatch, ok("started"))
    out = client.exec("sbx-1", ["bash", "-c", "echo hi"])
    assert out == "started"
    assert fake.calls == [
        ["sbx", "exec", "--no-progress", "sbx-1", "--", "bash", "-c", "echo hi"]
    ]
