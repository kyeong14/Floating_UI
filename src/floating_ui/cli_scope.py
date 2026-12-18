"""floating-ui-scope: CLI to switch Floating_UI share scope (window / region / monitor)."""

from __future__ import annotations

import argparse
import json
import sys

from floating_ui.config import load_config
from floating_ui.ipc import IPCClient, IPCError


def _parse_region(raw: str) -> dict[str, int]:
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 4:
        raise ValueError("Region must be 'X,Y,W,H' (four comma-separated integers).")
    x, y, w, h = (int(p) for p in parts)
    if w <= 0 or h <= 0:
        raise ValueError("Region width and height must be positive integers.")
    return {"x": x, "y": y, "width": w, "height": h}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Switch Floating_UI screen share scope (monitor / window / region)"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--window", action="store_true", help="Switch to OS-isolated window share mode")
    group.add_argument("--region", type=str, metavar="X,Y,W,H", help="Switch to allowed_region mode (e.g. 100,100,800,600)")
    group.add_argument("--monitor", action="store_true", help="Switch back to full monitor share mode")
    group.add_argument("--status", action="store_true", help="Show current share scope and session status")
    parser.add_argument(
        "--reselect",
        action="store_true",
        help="With --window, force opening GNOME window picker dialog",
    )
    parser.add_argument("--config", type=str, default=None, help="Path to system_config.yaml")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    client = IPCClient(
        socket_path=config.ipc.resolved_socket_path(),
        timeout_ms=config.ipc.timeout_ms,
    )

    try:
        if args.status:
            resp = client.call("get_screen_info", {})
            summary = {
                "ok": resp.get("ok", False),
                "share_mode": resp.get("share_mode"),
                "coord_space": resp.get("coord_space"),
                "session_state": resp.get("session_state"),
                "capture_ready": resp.get("capture_ready"),
                "window_size": resp.get("window_size"),
                "allowed_region": resp.get("allowed_region"),
                "bounds_version": resp.get("bounds_version"),
            }
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0 if resp.get("ok") else 1

        if args.window:
            resp = client.call("set_share_scope", {"mode": "window", "reselect": bool(args.reselect)})
        elif args.region:
            try:
                region = _parse_region(args.region)
            except ValueError as exc:
                print(json.dumps({"ok": False, "err": "INVALID_REGION", "msg": str(exc)}, ensure_ascii=False))
                return 2
            resp = client.call("set_share_scope", {"mode": "region", "region": region})
        else:
            resp = client.call("set_share_scope", {"mode": "monitor"})

        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0 if resp.get("ok") else 1
    except IPCError as exc:
        print(json.dumps({"ok": False, "err": "IPC_ERROR", "msg": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
