"""Centralized YAML configuration loader for Floating_UI."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field


def _expand_path(raw: str) -> str:
    """Expand ${UID}, environment variables, and ~ in path strings."""
    expanded = raw.replace("${UID}", str(os.getuid()))
    expanded = os.path.expandvars(expanded)
    return str(Path(expanded).expanduser())


class IPCConfig(BaseModel):
    socket_path: str = "/run/user/${UID}/floating_ui.sock"
    pid_path: str = "/run/user/${UID}/floating_ui.pid"
    timeout_ms: int = 15000
    auto_start_daemon: bool = True
    daemon_start_timeout_ms: int = 8000

    def resolved_socket_path(self) -> str:
        return _expand_path(self.socket_path)

    def resolved_pid_path(self) -> str:
        return _expand_path(self.pid_path)


class AllowedRegion(BaseModel):
    x: int
    y: int
    width: int
    height: int

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


class CaptureConfig(BaseModel):
    mode: Literal["monitor", "window", "region"] = "monitor"
    backend: str = "screencast_pipewire"
    restore_token_path: str = "~/.local/state/floating_ui/restore_token.json"
    window_restore_token_path: str = "~/.local/state/floating_ui/window_restore_token.json"
    portal_timeout_sec: float = 15.0
    reselect_cooldown_sec: float = 5.0
    allowed_region: AllowedRegion | None = None
    default_max_width: int = 1280
    default_format: str = "webp"
    default_quality: int = 80
    skip_if_unchanged: bool = True
    diff_mad_threshold: float = 0.005
    hide_overlay_timeout_ms: int = 50
    hide_overlay_fallback_delay_ms: int = 15
    webp_method: int = 1
    resize_filter: str = "bilinear"
    auto_reconnect: bool = True
    reconnect_delay_sec: float = 1.0
    max_reconnect_attempts: int = 5

    def resolved_restore_token_path(self) -> str:
        return _expand_path(self.restore_token_path)

    def resolved_window_restore_token_path(self) -> str:
        return _expand_path(self.window_restore_token_path)


class InputConfig(BaseModel):
    uinput_path: str = "/dev/uinput"
    abs_max: int = 65535
    udev_settle_sec: float = 0.25
    move_duration_ms: int = 70
    move_step_ms: int = 12
    action_delay_ms: int = 10
    type_interval_ms: int = 5
    key_hold_ms: int = 20
    unicode_strategy: str = "ibus_hex"


class OverlayConfig(BaseModel):
    cursor_size: int = 144
    fps: int = 60
    default_ttl_ms: int = 5000
    high_contrast: bool = True
    show_region_border: bool = True
    auto_hide_cursor_ms: int = 2000


class BlockedRegion(BaseModel):
    x: int
    y: int
    width: int
    height: int
    label: str = "blocked"


class SafetyConfig(BaseModel):
    max_actions_per_sec: int = 25
    max_consecutive_actions: int = 50
    click_cooldown_ms: int = 20
    max_type_text_len: int = 500
    tool_timeout_ms: int = 15000
    double_esc_enabled: bool = True
    double_esc_window_ms: int = 450
    stop_file_path: str = "/run/user/${UID}/floating_ui.stop"
    forbidden_shortcuts: list[list[str]] = Field(
        default_factory=lambda: [
            ["Control_L", "Alt_L", "F1"],
            ["Control_L", "Alt_L", "F2"],
            ["Control_L", "Alt_L", "F3"],
            ["Control_L", "Alt_L", "F4"],
            ["Control_L", "Alt_L", "F5"],
            ["Control_L", "Alt_L", "F6"],
            ["Control_L", "Alt_L", "Delete"],
            ["Super_L", "l"],
        ]
    )
    blocked_regions: list[BlockedRegion] = Field(default_factory=list)

    def resolved_stop_file_path(self) -> str:
        return _expand_path(self.stop_file_path)


class LoggingConfig(BaseModel):
    level: str = "INFO"
    log_dir: str = "logs"
    daemon_log_file: str = "logs/floating_ui_daemon.log"
    mcp_log_file: str = "logs/floating_ui_mcp.log"


class SystemConfig(BaseModel):
    ipc: IPCConfig = Field(default_factory=IPCConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    input: InputConfig = Field(default_factory=InputConfig)
    overlay: OverlayConfig = Field(default_factory=OverlayConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)


def find_project_root() -> Path:
    """Locate the Floating_UI project root directory."""
    env_root = os.environ.get("FLOATING_UI_ROOT")
    if env_root:
        return Path(env_root).expanduser().resolve()
    # src/floating_ui/config.py -> ../../..
    candidate = Path(__file__).resolve().parent.parent.parent
    if (candidate / "config" / "system_config.yaml").exists():
        return candidate
    cwd = Path.cwd()
    if (cwd / "config" / "system_config.yaml").exists():
        return cwd
    return candidate


def load_config(config_path: str | Path | None = None) -> SystemConfig:
    """Load and validate SystemConfig from YAML."""
    if config_path is None:
        env_cfg = os.environ.get("FLOATING_UI_CONFIG")
        if env_cfg:
            path = Path(env_cfg).expanduser().resolve()
        else:
            path = find_project_root() / "config" / "system_config.yaml"
    else:
        path = Path(config_path).expanduser().resolve()

    data: dict[str, Any] = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh)
            if isinstance(loaded, dict):
                data = loaded

    return SystemConfig.model_validate(data)
