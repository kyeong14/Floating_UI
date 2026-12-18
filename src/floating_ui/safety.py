"""SafetyGuard: bounds checking, rate limiting, shortcut blacklist, and 3-way kill switch."""

from __future__ import annotations

import os
import time
from collections import deque
from pathlib import Path
from typing import Any

from floating_ui.config import SafetyConfig

_KEY_ALIASES: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "control_l": "ctrl",
    "control_r": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "alt": "alt",
    "alt_l": "alt",
    "alt_r": "alt",
    "lalt": "alt",
    "ralt": "alt",
    "shift": "shift",
    "shift_l": "shift",
    "shift_r": "shift",
    "lshift": "shift",
    "rshift": "shift",
    "super": "super",
    "super_l": "super",
    "super_r": "super",
    "meta": "super",
    "meta_l": "super",
    "meta_r": "super",
    "win": "super",
    "del": "delete",
    "delete": "delete",
    "esc": "escape",
    "escape": "escape",
    "ret": "return",
    "return": "return",
    "enter": "return",
}


def normalize_key_token(key: str) -> str:
    """Normalize a key name to a canonical lowercase token for blacklist matching."""
    cleaned = key.strip().lower()
    return _KEY_ALIASES.get(cleaned, cleaned)


def normalize_key_combo(keys: list[str] | str) -> frozenset[str]:
    """Normalize a key combination string or list into a canonical frozenset."""
    if isinstance(keys, str):
        parts = [p for p in keys.replace("+", " ").split() if p]
    else:
        parts = []
        for item in keys:
            parts.extend(p for p in str(item).replace("+", " ").split() if p)
    return frozenset(normalize_key_token(p) for p in parts if p)


class SafetyError(Exception):
    """Raised when an action violates a configured safety rule."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "err": self.code, "msg": self.message}


class SafetyGuard:
    """Enforces bounds, rate limits, forbidden shortcuts, exclusion zones, and kill switch."""

    def __init__(self, config: SafetyConfig, screen_bounds: Any = None) -> None:
        self.config = config
        self.screen_bounds = screen_bounds
        self._stop_file = Path(config.resolved_stop_file_path())
        self._stopped = False
        self._stop_reason = ""
        self._action_timestamps: deque[float] = deque()
        self._last_click_ts: float = 0.0
        self._last_action_ts: float = 0.0
        self._consecutive_actions: int = 0
        self._forbidden_combos: list[frozenset[str]] = [
            normalize_key_combo(combo) for combo in config.forbidden_shortcuts
        ]
        self.coord_space: str = "screen_logical"
        self.bounds_version: int = 1
        self.window_bounds: tuple[int, int] | None = None
        self.allowed_region: dict[str, int] | None = None

    def update_screen_bounds(self, screen_bounds: Any) -> None:
        self.screen_bounds = screen_bounds

    def set_share_mode(
        self,
        mode: str,
        allowed_region: dict[str, int] | None = None,
        window_size: tuple[int, int] | None = None,
    ) -> int:
        if mode == "window":
            self.coord_space = "window_local"
            self.allowed_region = None
            self.window_bounds = window_size
        elif mode == "region":
            if allowed_region is None:
                raise SafetyError("INVALID_REGION", "allowed_region is required for region mode.")
            self.set_allowed_region(allowed_region)
            self.coord_space = "region_local"
            self.window_bounds = None
            return self.bounds_version
        else:
            self.coord_space = "screen_logical"
            self.allowed_region = None
            self.window_bounds = None
        self.bounds_version += 1
        return self.bounds_version

    def update_window_bounds(self, width: int, height: int) -> int:
        w, h = int(width), int(height)
        if w <= 0 or h <= 0:
            return self.bounds_version
        new_size = (w, h)
        if self.window_bounds != new_size:
            self.window_bounds = new_size
            self.bounds_version += 1
        return self.bounds_version

    def set_allowed_region(self, region: dict[str, int] | None) -> int:
        if region is None:
            self.allowed_region = None
            if self.coord_space == "region_local":
                self.coord_space = "screen_logical"
            self.bounds_version += 1
            return self.bounds_version

        x = int(region["x"])
        y = int(region["y"])
        w = int(region["width"])
        h = int(region["height"])
        if w <= 0 or h <= 0:
            raise SafetyError("INVALID_REGION", f"allowed_region dimensions must be positive: {w}x{h}.")
        min_x, min_y, sw, sh = self._bounds_tuple()
        if x < min_x or y < min_y or x + w > min_x + sw or y + h > min_y + sh:
            raise SafetyError(
                "OUT_OF_BOUNDS",
                f"allowed_region ({x}, {y}, {w}, {h}) exceeds screen bounds ({min_x}, {min_y}, {sw}, {sh}).",
            )
        self.allowed_region = {"x": x, "y": y, "width": w, "height": h}
        self.coord_space = "region_local"
        self.bounds_version += 1
        return self.bounds_version

    def check_bounds_version(self, expected_bounds_version: int | None) -> None:
        if expected_bounds_version is not None and int(expected_bounds_version) != self.bounds_version:
            raise SafetyError(
                "WINDOW_RESIZED",
                f"Expected bounds_version={expected_bounds_version}, current={self.bounds_version}. Re-capture before acting.",
            )

    def _bounds_tuple(self) -> tuple[int, int, int, int]:
        if self.screen_bounds is None:
            return (0, 0, 1920, 1080)
        return (
            int(getattr(self.screen_bounds, "min_x", 0)),
            int(getattr(self.screen_bounds, "min_y", 0)),
            int(getattr(self.screen_bounds, "width", 1920)),
            int(getattr(self.screen_bounds, "height", 1080)),
        )

    def is_stopped(self) -> bool:
        """Check both in-memory flag and external stop-file."""
        if self._stop_file.exists():
            if not self._stopped:
                self._stopped = True
                self._stop_reason = f"stop_file:{self._stop_file}"
            return True
        return self._stopped

    def trigger_emergency_stop(self, reason: str = "manual", write_stop_file: bool = True) -> dict[str, Any]:
        self._stopped = True
        self._stop_reason = reason
        if write_stop_file:
            try:
                self._stop_file.parent.mkdir(parents=True, exist_ok=True)
                self._stop_file.write_text(f"{reason}\n", encoding="utf-8")
                os.chmod(self._stop_file, 0o600)
            except OSError:
                pass
        return self.get_status()

    def resume_emergency_stop(self) -> dict[str, Any]:
        self._stopped = False
        self._stop_reason = ""
        self._consecutive_actions = 0
        self._action_timestamps.clear()
        try:
            if self._stop_file.exists():
                self._stop_file.unlink()
        except OSError:
            pass
        return self.get_status()

    def reset_consecutive_counter(self) -> None:
        """Reset consecutive action counter (e.g. after screen observation)."""
        self._consecutive_actions = 0

    def get_status(self) -> dict[str, Any]:
        stopped = self.is_stopped()
        return {
            "stopped": stopped,
            "reason": self._stop_reason if stopped else "",
            "stop_file": str(self._stop_file),
            "consecutive_actions": self._consecutive_actions,
            "max_actions_per_sec": self.config.max_actions_per_sec,
            "max_consecutive_actions": self.config.max_consecutive_actions,
            "double_esc_enabled": self.config.double_esc_enabled,
            "double_esc_window_ms": self.config.double_esc_window_ms,
            "coord_space": self.coord_space,
            "bounds_version": self.bounds_version,
            "allowed_region": self.allowed_region,
            "window_size": list(self.window_bounds) if self.window_bounds else None,
        }

    def check_not_stopped(self) -> None:
        if self.is_stopped():
            raise SafetyError(
                "EMERGENCY_STOPPED",
                f"Emergency stop is active ({self._stop_reason or 'stop_file'}). Resume before sending input.",
            )

    def check_coords(self, x: int, y: int, expected_bounds_version: int | None = None) -> None:
        self.check_bounds_version(expected_bounds_version)

        if self.coord_space == "window_local":
            if not self.window_bounds or self.window_bounds[0] <= 0 or self.window_bounds[1] <= 0:
                raise SafetyError("WINDOW_UNAVAILABLE", "Shared window bounds are not ready.")
            w, h = self.window_bounds
            if x < 0 or x >= w or y < 0 or y >= h:
                raise SafetyError(
                    "OUT_OF_BOUNDS",
                    f"Window-local coordinates ({x}, {y}) out of window bounds [0..{w - 1}, 0..{h - 1}].",
                )
            return

        if self.coord_space == "region_local" and self.allowed_region is not None:
            rx = self.allowed_region["x"]
            ry = self.allowed_region["y"]
            rw = self.allowed_region["width"]
            rh = self.allowed_region["height"]
            if x < 0 or x >= rw or y < 0 or y >= rh:
                raise SafetyError(
                    "OUT_OF_ALLOWED_REGION",
                    f"Region-local coordinates ({x}, {y}) outside allowed_region [0..{rw - 1}, 0..{rh - 1}].",
                )
            gx, gy = rx + x, ry + y
            for reg in self.config.blocked_regions:
                if reg.x <= gx < reg.x + reg.width and reg.y <= gy < reg.y + reg.height:
                    raise SafetyError(
                        "BLOCKED_REGION",
                        f"Coordinates ({gx}, {gy}) fall inside blocked region '{reg.label}'.",
                    )
            return

        min_x, min_y, width, height = self._bounds_tuple()
        max_x = min_x + width - 1
        max_y = min_y + height - 1
        if x < min_x or x > max_x or y < min_y or y > max_y:
            raise SafetyError(
                "OUT_OF_BOUNDS",
                f"Coordinates ({x}, {y}) out of screen bounds [{min_x}..{max_x}, {min_y}..{max_y}].",
            )
        for reg in self.config.blocked_regions:
            if reg.x <= x < reg.x + reg.width and reg.y <= y < reg.y + reg.height:
                raise SafetyError(
                    "BLOCKED_REGION",
                    f"Coordinates ({x}, {y}) fall inside blocked region '{reg.label}'.",
                )

    def check_region(self, region: dict[str, int]) -> None:
        x = int(region["x"])
        y = int(region["y"])
        w = int(region["width"])
        h = int(region["height"])
        if w <= 0 or h <= 0:
            raise SafetyError("INVALID_REGION", f"Region dimensions must be positive: {w}x{h}.")
        if self.coord_space == "window_local":
            if not self.window_bounds or self.window_bounds[0] <= 0 or self.window_bounds[1] <= 0:
                raise SafetyError("WINDOW_UNAVAILABLE", "Shared window bounds are not ready.")
            ww, wh = self.window_bounds
            if x < 0 or y < 0 or x + w > ww or y + h > wh:
                raise SafetyError(
                    "OUT_OF_BOUNDS",
                    f"Region ({x}, {y}, {w}, {h}) exceeds window bounds (0, 0, {ww}, {wh}).",
                )
            return
        if self.coord_space == "region_local" and self.allowed_region is not None:
            rw = self.allowed_region["width"]
            rh = self.allowed_region["height"]
            if x < 0 or y < 0 or x + w > rw or y + h > rh:
                raise SafetyError(
                    "OUT_OF_ALLOWED_REGION",
                    f"Region ({x}, {y}, {w}, {h}) exceeds allowed_region (0, 0, {rw}, {rh}).",
                )
            return
        min_x, min_y, width, height = self._bounds_tuple()
        if x < min_x or y < min_y or x + w > min_x + width or y + h > min_y + height:
            raise SafetyError(
                "OUT_OF_BOUNDS",
                f"Region ({x}, {y}, {w}, {h}) exceeds screen bounds ({min_x}, {min_y}, {width}, {height}).",
            )

    def check_text(self, text: str) -> None:
        if len(text) > self.config.max_type_text_len:
            raise SafetyError(
                "TEXT_TOO_LONG",
                f"Text length {len(text)} exceeds max_type_text_len={self.config.max_type_text_len}.",
            )

    def check_keys(self, keys: list[str] | str) -> None:
        combo = normalize_key_combo(keys)
        if not combo:
            raise SafetyError("INVALID_KEYS", "Key list must not be empty.")
        for forbidden in self._forbidden_combos:
            if forbidden and forbidden.issubset(combo):
                raise SafetyError(
                    "FORBIDDEN_SHORTCUT",
                    f"Key combination {sorted(combo)} is blocked by safety policy.",
                )

    def check_and_record_action(self, is_click: bool = False) -> None:
        """Verify kill switch, rate limits, cooldown, and consecutive limit."""
        self.check_not_stopped()
        now = time.monotonic()

        # Reset consecutive counter if idle for > 5 seconds
        if self._last_action_ts > 0 and (now - self._last_action_ts) > 5.0:
            self._consecutive_actions = 0

        # Click cooldown check
        if is_click and self.config.click_cooldown_ms > 0 and self._last_click_ts > 0:
            elapsed_ms = (now - self._last_click_ts) * 1000.0
            if elapsed_ms < self.config.click_cooldown_ms:
                raise SafetyError(
                    "CLICK_COOLDOWN",
                    f"Click cooldown active ({elapsed_ms:.1f}ms < {self.config.click_cooldown_ms}ms).",
                )

        # Sliding 1-second rate window
        cutoff = now - 1.0
        while self._action_timestamps and self._action_timestamps[0] < cutoff:
            self._action_timestamps.popleft()

        if len(self._action_timestamps) >= self.config.max_actions_per_sec:
            raise SafetyError(
                "RATE_LIMITED",
                f"Rate limit exceeded ({self.config.max_actions_per_sec} actions/sec).",
            )

        if self._consecutive_actions >= self.config.max_consecutive_actions:
            raise SafetyError(
                "CONSECUTIVE_LIMIT",
                f"Max consecutive actions ({self.config.max_consecutive_actions}) reached without observation.",
            )

        self._action_timestamps.append(now)
        self._last_action_ts = now
        self._consecutive_actions += 1
        if is_click:
            self._last_click_ts = now
