"""floating-ui-mcp: MCP stdio JSON-RPC 2.0 server (mcp 2.0.0, zero stdout pollution)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from floating_ui import __version__
from floating_ui.config import SystemConfig, find_project_root, load_config
from floating_ui.ipc import IPCClient, IPCError

logger = logging.getLogger(__name__)


def _setup_mcp_logging(config: SystemConfig) -> None:
    """Strictly route all MCP server logs to file + stderr (NEVER stdout)."""
    root_dir = find_project_root()
    log_file = Path(config.logging.mcp_log_file)
    if not log_file.is_absolute():
        log_file = root_dir / log_file
    log_file.parent.mkdir(parents=True, exist_ok=True)

    level = getattr(logging, config.logging.level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stderr),
        ],
        force=True,
    )


def _compact_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _build_tools() -> list[types.Tool]:
    """Return the 10 agreed token-optimized MCP tool definitions."""
    return [
        types.Tool(
            name="get_screen_info",
            description="Get screen dimensions, monitors, cursor position, capture readiness, and safety status.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="capture_screen",
            description="Capture screen or ROI as WebP/JPEG image with logical coordinate metadata.",
            input_schema={
                "type": "object",
                "properties": {
                    "region": {
                        "type": "object",
                        "description": "Optional ROI crop in logical pixels.",
                        "properties": {
                            "x": {"type": "integer"},
                            "y": {"type": "integer"},
                            "width": {"type": "integer", "minimum": 1},
                            "height": {"type": "integer", "minimum": 1},
                        },
                        "required": ["x", "y", "width", "height"],
                    },
                    "include_overlay": {"type": "boolean", "default": False, "description": "Include AI cursor/annotations."},
                    "max_width": {"type": "integer", "default": 1280, "minimum": 160, "description": "Max output width for full screen."},
                    "format": {"type": "string", "enum": ["webp", "jpeg", "png"], "default": "webp"},
                    "quality": {"type": "integer", "default": 80, "minimum": 10, "maximum": 100},
                    "skip_if_unchanged": {"type": "boolean", "default": True, "description": "Skip image if frame unchanged."},
                    "show_grid": {"type": "boolean", "default": False, "description": "Draw coordinate grid on image."},
                    "save_path": {"type": "string", "description": "Optional path to save captured image."},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="move_cursor",
            description="Move AI+system cursor to logical (x,y) and/or update cursor visual state.",
            input_schema={
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "Logical X coordinate."},
                    "y": {"type": "integer", "description": "Logical Y coordinate."},
                    "duration_ms": {"type": "integer", "default": 180, "minimum": 0},
                    "state": {
                        "type": "string",
                        "enum": ["idle", "observing", "clicking", "typing"],
                        "default": "observing",
                    },
                    "label": {"type": "string", "description": "Optional short cursor status label."},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="click",
            description="Click mouse button (single/double/right/middle) at optional (x,y).",
            input_schema={
                "type": "object",
                "properties": {
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                    "count": {"type": "integer", "enum": [1, 2, 3], "default": 1},
                    "modifiers": {"type": "array", "items": {"type": "string"}, "default": []},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="drag",
            description="Drag mouse from (start_x,start_y) to (end_x,end_y).",
            input_schema={
                "type": "object",
                "properties": {
                    "start_x": {"type": "integer"},
                    "start_y": {"type": "integer"},
                    "end_x": {"type": "integer"},
                    "end_y": {"type": "integer"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                    "duration_ms": {"type": "integer", "default": 300, "minimum": 0},
                },
                "required": ["start_x", "start_y", "end_x", "end_y"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="scroll",
            description="Scroll vertically (dy) and/or horizontally (dx) at optional (x,y).",
            input_schema={
                "type": "object",
                "properties": {
                    "dx": {"type": "integer", "default": 0},
                    "dy": {"type": "integer", "default": 0},
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="type_text",
            description="Type ASCII or Unicode/Korean text via uinput/IBus.",
            input_schema={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "interval_ms": {"type": "integer", "default": 15, "minimum": 0},
                    "submit": {"type": "boolean", "default": False, "description": "Press Enter after typing."},
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="press_key",
            description="Press a key or shortcut combo (e.g. 'Return' or ['Control_L','c']).",
            input_schema={
                "type": "object",
                "properties": {
                    "keys": {
                        "oneOf": [
                            {"type": "string"},
                            {"type": "array", "items": {"type": "string"}, "minItems": 1},
                        ]
                    },
                    "hold_ms": {"type": "integer", "default": 50, "minimum": 0},
                },
                "required": ["keys"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="annotate",
            description="Show/update/clear transparent click-through overlay annotations (text/highlight/point/spotlight/clear).",
            input_schema={
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": ["text", "highlight", "point", "spotlight", "clear"]},
                    "id": {"type": "string"},
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "width": {"type": "integer"},
                    "height": {"type": "integer"},
                    "text": {"type": "string"},
                    "style": {"type": "string", "enum": ["info", "warn", "error", "success"], "default": "info"},
                    "shape": {"type": "string", "enum": ["rect", "circle", "spotlight"], "default": "rect"},
                    "color": {"type": "string"},
                    "direction": {"type": "string", "default": "auto"},
                    "ttl_ms": {"type": "integer", "default": 5000, "minimum": 0},
                    "ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["op"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="run_actions",
            description="Run multiple UI actions (click/type_text/press_key/move_cursor/drag/scroll/annotate/wait) in one call, with optional post-action capture.",
            input_schema={
                "type": "object",
                "properties": {
                    "actions": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 25,
                        "items": {
                            "type": "object",
                            "properties": {
                                "tool": {
                                    "type": "string",
                                    "enum": ["move_cursor", "click", "drag", "scroll", "type_text", "press_key", "annotate", "wait"],
                                },
                            },
                            "required": ["tool"],
                            "additionalProperties": True,
                        },
                    },
                    "capture_after": {
                        "type": "object",
                        "description": "Optional capture_screen params (plus optional delay_ms) to capture after batch completes.",
                        "additionalProperties": True,
                    },
                },
                "required": ["actions"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="set_share_scope",
            description="Switch share scope between 'monitor' (full screen), 'window' (OS-isolated window via GNOME picker), and 'region' (allowed_region crop+whitelist).",
            input_schema={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["monitor", "window", "region"]},
                    "region": {
                        "type": "object",
                        "description": "Required when mode='region': {x, y, width, height} in logical screen pixels.",
                        "properties": {
                            "x": {"type": "integer"},
                            "y": {"type": "integer"},
                            "width": {"type": "integer", "minimum": 1},
                            "height": {"type": "integer", "minimum": 1},
                        },
                        "required": ["x", "y", "width", "height"],
                    },
                    "reselect": {
                        "type": "boolean",
                        "default": False,
                        "description": "When mode='window', force opening GNOME window picker dialog.",
                    },
                },
                "required": ["mode"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="emergency_stop",
            description="Check status, activate, or resume the emergency input kill switch.",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["status", "stop", "resume"], "default": "status"},
                },
                "additionalProperties": False,
            },
        ),
    ]


class FloatingUIMCPBridge:
    """Bridges MCP tool calls to floating-ui-daemon over Unix Domain Socket."""

    def __init__(self, config: SystemConfig) -> None:
        self.config = config
        self.client = IPCClient(
            socket_path=config.ipc.resolved_socket_path(),
            timeout_ms=config.ipc.timeout_ms,
        )
        self._start_lock = threading.Lock()

    def _get_live_daemon_pid(self) -> int | None:
        pid_path = Path(self.config.ipc.resolved_pid_path())
        if not pid_path.exists():
            return None
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
            os.kill(pid, 0)
            return pid
        except (ValueError, OSError):
            return None

    def ensure_daemon(self) -> None:
        with self._start_lock:
            self._ensure_daemon_locked()

    def _ensure_daemon_locked(self) -> None:
        if self.client.is_daemon_running():
            return

        # If a daemon process is already alive, wait briefly instead of spawning a duplicate.
        live_pid = self._get_live_daemon_pid()
        if live_pid is not None:
            wait_deadline = time.monotonic() + 2.5
            while time.monotonic() < wait_deadline:
                if self.client.is_daemon_running():
                    return
                time.sleep(0.15)
            raise IPCError(
                f"floating-ui-daemon (PID={live_pid}) is already running but IPC did not respond."
            )

        if not self.config.ipc.auto_start_daemon:
            raise IPCError("floating-ui-daemon is not running and auto_start_daemon is disabled.")

        root_dir = find_project_root()
        daemon_log = Path(self.config.logging.daemon_log_file)
        if not daemon_log.is_absolute():
            daemon_log = root_dir / daemon_log
        daemon_log.parent.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env["GDK_BACKEND"] = "x11"
        env.setdefault("DISPLAY", ":0")
        env.setdefault("WAYLAND_DISPLAY", "wayland-0")
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        src_path = str(root_dir / "src")
        existing_pp = env.get("PYTHONPATH", "")
        if src_path not in existing_pp.split(":"):
            env["PYTHONPATH"] = f"{src_path}:{existing_pp}" if existing_pp else src_path

        logger.info("Auto-starting floating-ui-daemon...")
        with daemon_log.open("ab") as log_fh:
            subprocess.Popen(
                [sys.executable, "-m", "floating_ui.daemon"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                start_new_session=True,
                close_fds=True,
            )

        deadline = time.monotonic() + (self.config.ipc.daemon_start_timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            if self.client.is_daemon_running():
                logger.info("floating-ui-daemon is ready.")
                return
            time.sleep(0.15)

        raise IPCError("Timed out waiting for floating-ui-daemon to start.")

    def call_daemon(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.ensure_daemon()
        return self.client.call(method, params)


def create_server(config: SystemConfig, bridge: FloatingUIMCPBridge | None = None) -> Server:
    bridge = bridge or FloatingUIMCPBridge(config)
    tools = _build_tools()
    valid_names = {t.name for t in tools}

    async def on_list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def on_call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        name = params.name
        arguments = dict(params.arguments or {})
        if name not in valid_names:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=_compact_json({"ok": False, "err": "UNKNOWN_TOOL", "msg": name}))],
                is_error=True,
            )

        try:
            resp = await asyncio.to_thread(bridge.call_daemon, name, arguments)
        except IPCError as exc:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=_compact_json({"ok": False, "err": "IPC_ERROR", "msg": str(exc)}))],
                is_error=True,
            )
        except Exception as exc:
            logger.exception("Tool '%s' raised unexpected exception", name)
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=_compact_json({"ok": False, "err": "INTERNAL_ERROR", "msg": str(exc)}))],
                is_error=True,
            )

        if not resp.get("ok", False):
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=_compact_json(resp))],
                is_error=True,
            )

        if name == "run_actions" and isinstance(resp.get("capture"), dict):
            cap = resp["capture"]
            image_b64 = cap.get("image_b64")
            mime_type = cap.get("mime_type", "image/webp")
            meta_cap = {k: v for k, v in cap.items() if k != "image_b64"}
            meta = {k: v for k, v in resp.items() if k != "capture"}
            meta["capture"] = meta_cap
            content_batch: list[types.TextContent | types.ImageContent] = []
            if image_b64 and not cap.get("unchanged"):
                content_batch.append(types.ImageContent(type="image", data=image_b64, mime_type=mime_type))
            content_batch.append(types.TextContent(type="text", text=_compact_json(meta)))
            return types.CallToolResult(content=content_batch, is_error=False)

        if name == "capture_screen":
            if resp.get("unchanged"):
                meta = {k: v for k, v in resp.items() if k != "image_b64"}
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=_compact_json(meta))],
                    is_error=False,
                )
            image_b64 = resp.get("image_b64")
            mime_type = resp.get("mime_type", "image/webp")
            meta = {k: v for k, v in resp.items() if k != "image_b64"}
            content: list[types.TextContent | types.ImageContent] = []
            if image_b64:
                content.append(types.ImageContent(type="image", data=image_b64, mime_type=mime_type))
            content.append(types.TextContent(type="text", text=_compact_json(meta)))
            return types.CallToolResult(content=content, is_error=False)

        return types.CallToolResult(
            content=[types.TextContent(type="text", text=_compact_json(resp))],
            is_error=False,
        )

    return Server(
        name="floating-ui",
        version=__version__,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


async def _eager_start_daemon(bridge: FloatingUIMCPBridge) -> None:
    """Non-blocking background daemon startup on MCP server boot."""
    try:
        await asyncio.to_thread(bridge.ensure_daemon)
    except Exception as exc:
        logger.warning("Background daemon auto-start did not complete yet (will retry on tool call): %s", exc)


async def _run_stdio(config: SystemConfig) -> None:
    bridge = FloatingUIMCPBridge(config)
    server = create_server(config, bridge=bridge)
    startup_task: asyncio.Task[None] | None = None
    if config.ipc.auto_start_daemon:
        startup_task = asyncio.create_task(_eager_start_daemon(bridge))
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream,
                write_stream,
                server.create_initialization_options(),
            )
    finally:
        if startup_task is not None and not startup_task.done():
            startup_task.cancel()
            try:
                await startup_task
            except asyncio.CancelledError:
                pass


def main() -> int:
    config = load_config()
    _setup_mcp_logging(config)
    logger.info("Starting floating-ui-mcp stdio server v%s", __version__)
    asyncio.run(_run_stdio(config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
