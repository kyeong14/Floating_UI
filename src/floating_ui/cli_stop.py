"""floating-ui-stop: 3-way emergency kill switch CLI (stop file + SIGUSR1/SIGUSR2 + IPC)."""

from __future__ import annotations

import argparse
import json
import os
import signal
from pathlib import Path

from floating_ui.config import load_config
from floating_ui.ipc import IPCClient, IPCError


def _read_daemon_pid(pid_path: Path) -> int | None:
    if not pid_path.exists():
        return None
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        os.kill(pid, 0)
        return pid
    except (ValueError, OSError):
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Emergency kill switch for Floating_UI")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--resume", action="store_true", help="Resume AI input and remove stop flag")
    group.add_argument("--status", action="store_true", help="Show current emergency stop status")
    parser.add_argument("--config", type=str, default=None, help="Path to system_config.yaml")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    stop_file = Path(config.safety.resolved_stop_file_path())
    pid_path = Path(config.ipc.resolved_pid_path())
    client = IPCClient(socket_path=config.ipc.resolved_socket_path(), timeout_ms=2000)
    daemon_pid = _read_daemon_pid(pid_path)

    if args.status:
        info = {
            "stop_file_exists": stop_file.exists(),
            "stop_file": str(stop_file),
            "daemon_pid": daemon_pid,
            "ipc_status": None,
        }
        try:
            info["ipc_status"] = client.call("emergency_stop", {"action": "status"})
        except IPCError:
            pass
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if args.resume:
        if stop_file.exists():
            try:
                stop_file.unlink()
            except OSError:
                pass
        if daemon_pid is not None:
            try:
                os.kill(daemon_pid, signal.SIGUSR2)
            except OSError:
                pass
        try:
            resp = client.call("emergency_stop", {"action": "resume"})
            print(json.dumps(resp, ensure_ascii=False))
        except IPCError:
            print(json.dumps({"ok": True, "stopped": False, "note": "stop_file removed; daemon not reachable"}, ensure_ascii=False))
        return 0

    # Default: STOP immediately (3-way: flag file + SIGUSR1 + IPC)
    stop_file.parent.mkdir(parents=True, exist_ok=True)
    stop_file.write_text("cli_stop\n", encoding="utf-8")
    os.chmod(stop_file, 0o600)

    if daemon_pid is not None:
        try:
            os.kill(daemon_pid, signal.SIGUSR1)
        except OSError:
            pass

    try:
        resp = client.call("emergency_stop", {"action": "stop"})
        print(json.dumps(resp, ensure_ascii=False))
    except IPCError:
        print(json.dumps({"ok": True, "stopped": True, "stop_file": str(stop_file)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
