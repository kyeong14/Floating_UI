#!/usr/bin/env python3
"""Real-environment E2E verification runner for Floating_UI (no mocks)."""

from __future__ import annotations

import base64
import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ARTIFACT_DIR = Path(os.environ.get("FLOATING_UI_E2E_OUT", str(PROJECT_ROOT / "logs" / "e2e_artifacts")))
ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = ARTIFACT_DIR / "scratch" / "e2e_target_state.json"
RESULT_FILE = ARTIFACT_DIR / "scratch" / "e2e_results.json"


class MCPStdioClient:
    """Minimal strict JSON-RPC 2.0 client over stdio that verifies zero stdout pollution."""

    def __init__(self, env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "floating_ui.mcp_server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=str(PROJECT_ROOT),
            env=env,
        )
        self._req_id = 0
        self.stdout_pollution: list[str] = []

    def send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        self._req_id += 1
        req_id = self._req_id
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)

        assert self.proc.stdout is not None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                stderr_out = self.proc.stderr.read() if self.proc.stderr else ""
                raise RuntimeError(f"MCP server closed stdout unexpectedly. stderr={stderr_out[-500:]}")
            line = line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                self.stdout_pollution.append(line)
                continue
            if not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0":
                self.stdout_pollution.append(line)
                continue
            if parsed.get("id") == req_id:
                return parsed
        raise TimeoutError(f"Timeout waiting for MCP response to {method}")

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        resp = self.request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout=timeout,
        )
        if "error" in resp:
            return {"rpc_error": resp["error"], "isError": True, "text": json.dumps(resp["error"]), "data": None}
        result = resp.get("result", {})
        content = result.get("content", [])
        text_parts = [c.get("text", "") for c in content if c.get("type") == "text"]
        images = [c for c in content if c.get("type") == "image"]
        parsed_data = None
        for t in text_parts:
            try:
                parsed_data = json.loads(t)
                break
            except json.JSONDecodeError:
                pass
        return {
            "isError": bool(result.get("isError", False)),
            "text": "\n".join(text_parts),
            "data": parsed_data,
            "images": images,
            "raw": result,
        }

    def close(self) -> str:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        stderr_out = ""
        try:
            if self.proc.stderr:
                stderr_out = self.proc.stderr.read()
        except Exception:
            pass
        return stderr_out


def read_target_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {}
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))


def wait_target_ready(timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = read_target_state()
        if st.get("ready") and len(st.get("widgets", {})) == 4:
            return st
        time.sleep(0.1)
    raise TimeoutError("e2e_target_app did not become ready")


def main() -> int:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if STATE_FILE.exists():
        STATE_FILE.unlink()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    env.setdefault("DISPLAY", ":0")
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")

    results: dict[str, Any] = {"checks": {}, "screenshots": [], "errors": []}

    # 1. Start real GTK3 target app
    target_proc = subprocess.Popen(
        [sys.executable, str(PROJECT_ROOT / "tests" / "e2e_target_app.py"), "--state-file", str(STATE_FILE)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    mcp: MCPStdioClient | None = None
    daemon_pid: int | None = None

    try:
        target_state = wait_target_ready()
        widgets = target_state["widgets"]
        results["target_widgets"] = widgets
        print("[E2E] Target app ready:", json.dumps(widgets))

        # 2. Start MCP stdio server (auto-starts floating-ui-daemon)
        mcp = MCPStdioClient(env=env)
        init_resp = mcp.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "e2e-verifier", "version": "1.0.0"},
            },
        )
        mcp.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools_resp = mcp.request("tools/list")
        tool_names = [t["name"] for t in tools_resp.get("result", {}).get("tools", [])]
        results["checks"]["mcp_handshake"] = {
            "pass": "result" in init_resp and len(tool_names) == 10,
            "tool_count": len(tool_names),
            "tools": tool_names,
        }
        print(f"[E2E] MCP initialized, {len(tool_names)} tools: {tool_names}")

        # 3. get_screen_info + socket permissions check
        info = mcp.call_tool("get_screen_info")
        info_data = info.get("data") or {}
        sock_path = Path(f"/run/user/{os.getuid()}/floating_ui.sock")
        pid_path = Path(f"/run/user/{os.getuid()}/floating_ui.pid")
        sock_mode = oct(stat.S_IMODE(sock_path.stat().st_mode)) if sock_path.exists() else None
        if pid_path.exists():
            try:
                daemon_pid = int(pid_path.read_text().strip())
            except Exception:
                pass
        results["checks"]["screen_info_and_socket"] = {
            "pass": (not info["isError"]) and sock_mode == "0o600",
            "info": info_data,
            "socket_mode": sock_mode,
            "daemon_pid": daemon_pid,
        }
        print("[E2E] Screen info:", info_data, "sock_mode:", sock_mode, "daemon_pid:", daemon_pid)

        # 4. Overlay annotations directly OVER the click_box + Click-Through verification
        cb = widgets["click_box"]
        cx, cy = cb["cx"], cb["cy"]

        a1 = mcp.call_tool(
            "annotate",
            {
                "op": "highlight",
                "id": "e2e_hl",
                "x": cb["x"],
                "y": cb["y"],
                "width": cb["width"],
                "height": cb["height"],
                "shape": "rect",
                "color": "#38BDF8",
                "ttl_ms": 15000,
            },
        )
        a2 = mcp.call_tool(
            "annotate",
            {
                "op": "text",
                "id": "e2e_txt",
                "x": cx - 80,
                "y": cy - 20,
                "text": "클릭 투과(Click-Through) 실증 중",
                "style": "info",
                "ttl_ms": 15000,
            },
        )
        a3 = mcp.call_tool(
            "annotate",
            {
                "op": "point",
                "id": "e2e_pt",
                "x": cx,
                "y": cy,
                "direction": "auto",
                "text": "타겟 버튼",
                "ttl_ms": 15000,
            },
        )
        a4 = mcp.call_tool(
            "annotate",
            {
                "op": "spotlight",
                "id": "e2e_spot",
                "x": cb["x"] - 10,
                "y": cb["y"] - 10,
                "width": cb["width"] + 20,
                "height": cb["height"] + 20,
                "ttl_ms": 15000,
            },
        )
        time.sleep(0.25)

        # Move cursor & single click right through the overlay!
        mv = mcp.call_tool("move_cursor", {"x": cx, "y": cy, "duration_ms": 120, "state": "clicking", "label": "클릭 검증"})
        time.sleep(0.1)
        clk1 = mcp.call_tool("click", {"x": cx, "y": cy, "button": "left", "count": 1})
        time.sleep(0.25)
        st_after_clk1 = read_target_state()

        coord_err = None
        if st_after_clk1.get("clicks"):
            c0 = st_after_clk1["clicks"][-1]
            coord_err = [round(abs(c0["x_root"] - cx), 2), round(abs(c0["y_root"] - cy), 2)]

        results["checks"]["click_through_and_accuracy"] = {
            "pass": (
                not a1["isError"]
                and not a2["isError"]
                and not a3["isError"]
                and not a4["isError"]
                and not mv["isError"]
                and not clk1["isError"]
                and st_after_clk1.get("single_clicks", 0) >= 1
                and coord_err is not None
                and coord_err[0] <= 1.0
                and coord_err[1] <= 1.0
            ),
            "target_xy": [cx, cy],
            "received_click": st_after_clk1.get("clicks", [])[-1] if st_after_clk1.get("clicks") else None,
            "coord_error_px": coord_err,
            "single_clicks": st_after_clk1.get("single_clicks", 0),
        }
        print("[E2E] Click-Through & Accuracy:", results["checks"]["click_through_and_accuracy"])

        # 5. Capture screen (with overlay ON and OFF) while annotations are still visible!
        cap_on_path = ARTIFACT_DIR / "e2e_capture_overlay_on.png"
        cap_off_path = ARTIFACT_DIR / "e2e_capture_overlay_off.png"
        # Wait up to 3s for PipeWire capture readiness if still initializing
        for _ in range(6):
            si = mcp.call_tool("get_screen_info").get("data") or {}
            cap_status = si.get("capture", {})
            if cap_status.get("ready"):
                break
            time.sleep(0.5)

        cap_on = mcp.call_tool(
            "capture_screen",
            {
                "include_overlay": True,
                "skip_if_unchanged": False,
                "format": "png",
                "max_width": 1920,
                "save_path": str(cap_on_path),
            },
            timeout=20.0,
        )
        cap_off = mcp.call_tool(
            "capture_screen",
            {
                "include_overlay": False,
                "skip_if_unchanged": False,
                "format": "png",
                "max_width": 1920,
                "save_path": str(cap_off_path),
            },
            timeout=20.0,
        )
        results["checks"]["capture_screen"] = {
            "overlay_on_ok": not cap_on["isError"] and cap_on_path.exists(),
            "overlay_off_ok": not cap_off["isError"] and cap_off_path.exists(),
            "overlay_on_resp": cap_on.get("data") or cap_on.get("text"),
            "overlay_off_resp": cap_off.get("data") or cap_off.get("text"),
            "overlay_on_images": len(cap_on.get("images", [])),
            "overlay_off_images": len(cap_off.get("images", [])),
        }
        if cap_on_path.exists():
            results["screenshots"].append(str(cap_on_path))
        if cap_off_path.exists():
            results["screenshots"].append(str(cap_off_path))
        print("[E2E] Capture screen:", results["checks"]["capture_screen"])

        # Clear annotations for remaining input tests
        clr = mcp.call_tool("annotate", {"op": "clear"})
        time.sleep(0.15)

        # 6. Double click & Right click
        time.sleep(0.15)
        dbl = mcp.call_tool("click", {"x": cx, "y": cy, "button": "left", "count": 2})
        time.sleep(0.2)
        rclk = mcp.call_tool("click", {"x": cx, "y": cy, "button": "right", "count": 1})
        time.sleep(0.2)
        st_clk2 = read_target_state()
        results["checks"]["double_and_right_click"] = {
            "pass": (
                not dbl["isError"]
                and not rclk["isError"]
                and st_clk2.get("double_clicks", 0) >= 1
                and st_clk2.get("right_clicks", 0) >= 1
            ),
            "double_clicks": st_clk2.get("double_clicks", 0),
            "right_clicks": st_clk2.get("right_clicks", 0),
        }
        print("[E2E] Double/Right click:", results["checks"]["double_and_right_click"])

        # 7. Drag test
        db = widgets["drag_box"]
        dx1, dy1 = db["x"] + 60, db["cy"]
        dx2, dy2 = db["x"] + db["width"] - 60, db["cy"]
        time.sleep(0.15)
        drg = mcp.call_tool("drag", {"start_x": dx1, "start_y": dy1, "end_x": dx2, "end_y": dy2, "duration_ms": 250})
        time.sleep(0.2)
        st_drg = read_target_state()
        drags = st_drg.get("drags", [])
        results["checks"]["drag"] = {
            "pass": (not drg["isError"]) and len(drags) >= 1 and drags[-1]["motions"] >= 2,
            "requested": [[dx1, dy1], [dx2, dy2]],
            "received": drags[-1] if drags else None,
        }
        print("[E2E] Drag:", results["checks"]["drag"])

        # 8. Scroll test
        sb = widgets["scroll_box"]
        time.sleep(0.15)
        scr1 = mcp.call_tool("scroll", {"dy": -3, "x": sb["cx"], "y": sb["cy"]})
        time.sleep(0.15)
        scr2 = mcp.call_tool("scroll", {"dy": 2, "x": sb["cx"], "y": sb["cy"]})
        time.sleep(0.2)
        st_scr = read_target_state()
        results["checks"]["scroll"] = {
            "pass": (not scr1["isError"]) and (not scr2["isError"]) and st_scr.get("scroll_count", 0) >= 2,
            "scroll_count": st_scr.get("scroll_count", 0),
            "scrolls": st_scr.get("scrolls", []),
        }
        print("[E2E] Scroll:", results["checks"]["scroll"])

        # 9. Type text (ASCII + Korean) & press_key
        tb = widgets["text_entry"]
        time.sleep(0.15)
        mcp.call_tool("click", {"x": tb["cx"], "y": tb["cy"], "button": "left", "count": 1})
        time.sleep(0.2)
        tp_ascii = mcp.call_tool("type_text", {"text": "Hello_E2E_123 ", "interval_ms": 15, "submit": False})
        time.sleep(0.25)
        st_ascii = read_target_state()
        tp_kor = mcp.call_tool("type_text", {"text": "한글", "interval_ms": 20, "submit": False})
        time.sleep(0.4)
        st_kor = read_target_state()
        pk_ret = mcp.call_tool("press_key", {"keys": "Return", "hold_ms": 40})
        time.sleep(0.15)
        pk_combo = mcp.call_tool("press_key", {"keys": ["Control_L", "a"], "hold_ms": 40})
        time.sleep(0.15)
        st_key = read_target_state()
        results["checks"]["type_text_and_press_key"] = {
            "ascii_pass": (not tp_ascii["isError"]) and "Hello_E2E_123" in st_ascii.get("text_value", ""),
            "korean_pass": (not tp_kor["isError"]) and "한글" in st_kor.get("text_value", ""),
            "press_key_pass": (not pk_ret["isError"]) and (not pk_combo["isError"]) and st_key.get("text_activated", 0) >= 1,
            "text_after_ascii": st_ascii.get("text_value", ""),
            "text_after_korean": st_kor.get("text_value", ""),
            "text_activated": st_key.get("text_activated", 0),
            "last_keys": st_key.get("key_presses", [])[-6:],
        }
        print("[E2E] Type & PressKey:", results["checks"]["type_text_and_press_key"])

        # 10. Safety & Security tests
        oob1 = mcp.call_tool("move_cursor", {"x": 9999, "y": 9999})
        oob2 = mcp.call_tool("move_cursor", {"x": -10, "y": 50})
        forb1 = mcp.call_tool("press_key", {"keys": ["Control_L", "Alt_L", "Delete"]})
        forb2 = mcp.call_tool("press_key", {"keys": ["Super_L", "l"]})
        long_txt = mcp.call_tool("type_text", {"text": "A" * 600})

        # Click cooldown / rate limit burst
        burst_errors = []
        for _ in range(12):
            r = mcp.call_tool("click", {"x": cx, "y": cy, "button": "left", "count": 1})
            if r["isError"]:
                burst_errors.append(r.get("data") or r.get("text"))
                break

        results["checks"]["safety_guards"] = {
            "oob_blocked": oob1["isError"] and oob2["isError"],
            "forbidden_shortcuts_blocked": forb1["isError"] and forb2["isError"],
            "long_text_blocked": long_txt["isError"],
            "rate_or_cooldown_blocked": len(burst_errors) >= 1,
            "oob_resp": oob1.get("data") or oob1.get("text"),
            "forb1_resp": forb1.get("data") or forb1.get("text"),
            "forb2_resp": forb2.get("data") or forb2.get("text"),
            "long_txt_resp": long_txt.get("data") or long_txt.get("text"),
            "burst_resp": burst_errors[0] if burst_errors else None,
        }
        print("[E2E] Safety guards:", results["checks"]["safety_guards"])

        # 11. Kill Switch tests (MCP emergency_stop + CLI floating-ui-stop + SIGUSR1)
        time.sleep(1.1)  # let rate-limit window clear
        ks_stop = mcp.call_tool("emergency_stop", {"action": "stop"})
        ks_blocked = mcp.call_tool("move_cursor", {"x": cx, "y": cy})
        ks_status = mcp.call_tool("emergency_stop", {"action": "status"})
        ks_resume = mcp.call_tool("emergency_stop", {"action": "resume"})
        time.sleep(0.15)
        ks_after_resume = mcp.call_tool("move_cursor", {"x": cx, "y": cy, "duration_ms": 50, "state": "idle"})

        # CLI floating-ui-stop (stop file + SIGUSR1)
        cli_stop = subprocess.run(
            [sys.executable, "-m", "floating_ui.cli_stop"],
            env=env,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
        )
        time.sleep(0.35)
        cli_blocked = mcp.call_tool("move_cursor", {"x": cx, "y": cy})
        cli_resume = subprocess.run(
            [sys.executable, "-m", "floating_ui.cli_stop", "--resume"],
            env=env,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
        )
        time.sleep(0.35)
        cli_after_resume = mcp.call_tool("move_cursor", {"x": cx, "y": cy, "duration_ms": 50, "state": "idle"})

        results["checks"]["kill_switch"] = {
            "mcp_stop_blocks": (not ks_stop["isError"]) and ks_blocked["isError"] and (not ks_after_resume["isError"]),
            "cli_stop_blocks": cli_stop.returncode == 0 and cli_blocked["isError"] and cli_resume.returncode == 0 and (not cli_after_resume["isError"]),
            "ks_blocked_resp": ks_blocked.get("data") or ks_blocked.get("text"),
            "cli_blocked_resp": cli_blocked.get("data") or cli_blocked.get("text"),
            "cli_stop_out": cli_stop.stdout.strip(),
            "cli_resume_out": cli_resume.stdout.strip(),
        }
        print("[E2E] Kill switch:", results["checks"]["kill_switch"])

        results["checks"]["mcp_stdout_purity"] = {
            "pass": len(mcp.stdout_pollution) == 0,
            "pollution_lines": mcp.stdout_pollution,
        }
        print("[E2E] MCP stdout purity:", results["checks"]["mcp_stdout_purity"])

    except Exception as exc:
        import traceback
        results["errors"].append(traceback.format_exc())
        print("[E2E] EXCEPTION:", exc)
    finally:
        if mcp is not None:
            mcp_stderr = mcp.close()
            results["mcp_stderr_tail"] = mcp_stderr[-1000:]
        if daemon_pid:
            try:
                os.kill(daemon_pid, signal.SIGTERM)
                time.sleep(0.6)
            except ProcessLookupError:
                pass
        target_proc.terminate()
        try:
            target_proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            target_proc.kill()

        # Check cleanup (no zombie/leftover daemon, socket/pid removed)
        sock_exists = Path(f"/run/user/{os.getuid()}/floating_ui.sock").exists()
        pid_exists = Path(f"/run/user/{os.getuid()}/floating_ui.pid").exists()
        stop_file = Path(f"/run/user/{os.getuid()}/floating_ui.stop")
        if stop_file.exists():
            stop_file.unlink()
        ps_out = subprocess.run(
            ["bash", "-c", "ps aux | grep -E 'floating_ui\\.(daemon|mcp_server)|e2e_target_app' | grep -v grep || true"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        results["checks"]["cleanup"] = {
            "pass": (not sock_exists) and (not pid_exists) and (ps_out == ""),
            "sock_exists": sock_exists,
            "pid_exists": pid_exists,
            "leftover_procs": ps_out,
        }
        print("[E2E] Cleanup:", results["checks"]["cleanup"])

        RESULT_FILE.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[E2E] Saved results to {RESULT_FILE}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
