"""Live end-to-end probe for the sbx conversation runtime (dev-only, not shipped).

Drives the real ``SbxConversationRegistry`` against the local sandboxd daemon:
provisions one conversation, starts its sandbox from the in-repo kit (kit setup
installs the inner agent-server), health-probes the inner server, verifies the
baked environment and host mounts, then deletes the sandbox and confirms the
host-mounted state survives. Requires the ``sbx`` CLI on PATH and a reachable
daemon; it consumes one account sandbox slot and removes it again.

    uv run python .pr/sbx_live_probe.py
"""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import sys
import tempfile
import time
import traceback
import urllib.request
from pathlib import Path
from uuid import uuid4

from pydantic import SecretStr

from openhands.agent_server.config import Config
from openhands.agent_server.persistence import ServerStores
from openhands.agent_server.sbx_runtime.client import SandboxNotFound
from openhands.agent_server.sbx_runtime.registry import SbxConversationRegistry

REPO_ROOT = Path(__file__).resolve().parent.parent
KIT_REF = str(
    REPO_ROOT / "openhands-agent-server" / "openhands" / "agent_server" / "sbx_kit"
)


def main() -> int:
    if shutil.which("sbx") is None:
        print("sbx CLI not found on PATH", file=sys.stderr)
        return 1
    if not Path(KIT_REF).is_dir():
        print(f"kit directory not found: {KIT_REF}", file=sys.stderr)
        return 1

    root = Path(tempfile.mkdtemp(prefix="sbx-live-probe-"))
    os.environ["OH_PERSISTENCE_DIR"] = str(root / "persistence")
    config = Config(
        conversations_path=root / "conversations",
        workspace_path=root / "workspaces",
        secret_key=SecretStr("sbx-live-probe-secret-key-0123456789"),
        conversation_runtime="sbx",
        sbx_kit_ref=KIT_REF,
        conversation_container_startup_timeout=900,
        conversation_idle_ttl_seconds=None,
    )
    registry = SbxConversationRegistry(config, ServerStores.from_config(config))

    conversation_id = uuid4()
    sandbox_name = f"ohs-{registry.owner}-{conversation_id.hex}"
    ok = True
    try:
        print(f"[1/6] provisioning conversation {conversation_id}")
        registry.provisioning.create(conversation_id)

        print("[2/6] starting sandbox from kit (setup installs the inner server)")
        started = time.monotonic()
        container = asyncio.run(registry.get_or_create(conversation_id))
        print(f"      {sandbox_name} ready in {time.monotonic() - started:.0f}s")

        print("[3/6] health-probing the inner agent-server")
        with urllib.request.urlopen(f"{container.host}/health", timeout=10) as response:
            if response.status != 200:
                raise AssertionError(f"/health -> {response.status}")
        print(f"      inner server healthy at {container.host}")

        print("[4/6] checking sandbox state and baked environment")
        sandbox = registry.client.inspect(sandbox_name)
        if sandbox.get("state") != "running":
            raise AssertionError(f"sandbox state {sandbox.get('state')!r}")
        runtime = registry.client.exec(
            sandbox_name, ["printenv", "OH_CONVERSATION_RUNTIME"]
        ).strip()
        if runtime != "local":
            raise AssertionError(f"OH_CONVERSATION_RUNTIME={runtime!r}")
        print("      state=running, inner OH_CONVERSATION_RUNTIME=local")

        print("[5/6] verifying host mounts and state directories")
        workspace = registry.workspace_dir(conversation_id)
        marker = workspace / "mount-marker.txt"
        registry.client.exec(
            sandbox_name,
            ["bash", "-c", f"echo sbx-probe > {shlex.quote(str(marker))}"],
        )
        if not marker.is_file():
            raise AssertionError("workspace marker did not land on the host")
        runtime_dir = registry.provisioning.runtime_dir(conversation_id)
        for directory in (
            registry.conversation_dir(conversation_id),
            runtime_dir / "persistence",
            runtime_dir / "worktrees",
            workspace,
        ):
            if not directory.is_dir():
                raise AssertionError(f"missing host state dir: {directory}")
        print("      workspace mount + host state dirs OK")

        print("[6/6] stop deletes the sandbox; host state must survive")
        container.stop()
        try:
            registry.client.inspect(sandbox_name)
            raise AssertionError("sandbox still exists after stop")
        except SandboxNotFound:
            print("      sandbox deleted")
        if not marker.is_file():
            raise AssertionError("host state was lost when the sandbox was deleted")
        print("      host marker survived deletion")
    except AssertionError as exc:
        ok = False
        print(f"FAIL: {exc}", file=sys.stderr)
    except Exception:
        ok = False
        traceback.print_exc()
    finally:
        try:
            registry.client.delete(sandbox_name)
        except Exception:
            pass
        shutil.rmtree(root, ignore_errors=True)

    print("PASS" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())