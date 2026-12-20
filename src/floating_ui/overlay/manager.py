"""Unified OverlayManager coordinating CursorWindow and AnnotationWindow.

Provides a clean synchronous API intended to be called from the GTK3/GLib main
loop of `floating-ui-daemon`.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from .annotation_window import AnnotationWindow
from .cursor_window import CursorWindow
from .xshape import xsync

logger = logging.getLogger(__name__)

VALID_ANNOTATE_OPS = ("text", "highlight", "point", "spotlight", "clear")
VALID_SHARE_MODES = ("monitor", "window", "region")


def _parse_region(
    region: Optional[Any],
) -> Optional[tuple[int, int, int, int]]:
    """Parse region dict ({x,y,width,height} or {x,y,w,h}) or 4-sequence."""
    if region is None:
        return None
    if isinstance(region, dict):
        x = int(region.get("x", 0))
        y = int(region.get("y", 0))
        w = int(region.get("width", region.get("w", 0)))
        h = int(region.get("height", region.get("h", 0)))
        return (x, y, w, h)
    if isinstance(region, (list, tuple)) and len(region) == 4:
        return (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
    return None


class OverlayManager:
    """Coordinates the dual-window transparent overlay (Cursor + Annotations)."""

    def __init__(
        self,
        screen_x: int = 0,
        screen_y: int = 0,
        width: int = 1920,
        height: int = 1080,
        default_ttl_ms: int = 5000,
        cursor_size: int = 144,
        fps: int = 60,
        auto_hide_cursor_ms: int = 2000,
    ) -> None:
        self._screen_x = int(screen_x)
        self._screen_y = int(screen_y)
        self._width = max(1, int(width))
        self._height = max(1, int(height))
        self._default_ttl_ms = max(0, int(default_ttl_ms))
        self._auto_hide_cursor_ms = max(0, int(auto_hide_cursor_ms))

        self._visible: bool = True
        self._emergency_banner: bool = False
        self._started: bool = False
        self._share_mode: str = "monitor"
        self._region: Optional[tuple[int, int, int, int]] = None
        self._show_region_border: bool = True
        self._window_title: Optional[str] = None
        self._cursor_idle_hidden: bool = self._auto_hide_cursor_ms > 0
        self._idle_hide_timer_id: Optional[int] = None
        self._last_overlay_hidden_ts: float = 0.0

        self._cursor_window = CursorWindow(size=cursor_size, fps=fps)
        self._annotation_window = AnnotationWindow(
            screen_x=self._screen_x,
            screen_y=self._screen_y,
            width=self._width,
            height=self._height,
        )

        # Default initial cursor position: center of logical screen
        init_x = self._screen_x + self._width // 2
        init_y = self._screen_y + self._height // 2
        self._cursor_window.set_position(init_x, init_y)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def _should_show_cursor(self) -> bool:
        return bool(
            self._started
            and self._visible
            and self._share_mode != "window"
            and not self._cursor_idle_hidden
        )

    def _cancel_idle_hide_timer(self) -> None:
        if self._idle_hide_timer_id is not None:
            try:
                GLib.source_remove(self._idle_hide_timer_id)
            except Exception:
                pass
            self._idle_hide_timer_id = None

    def _schedule_idle_hide(self) -> None:
        self._cancel_idle_hide_timer()
        if (
            self._auto_hide_cursor_ms > 0
            and self._started
            and self._share_mode != "window"
            and not self._cursor_idle_hidden
        ):
            self._idle_hide_timer_id = GLib.timeout_add(
                self._auto_hide_cursor_ms, self._on_idle_hide_timeout
            )

    def _on_idle_hide_timeout(self) -> bool:
        self._idle_hide_timer_id = None
        self._cursor_idle_hidden = True
        self._last_overlay_hidden_ts = time.monotonic()
        self._cursor_window.set_state("idle", label=None)
        self._cursor_window.stop_animations()
        self._cursor_window.set_visible_overlay(False)
        Gdk.flush()
        return False

    def has_visible_overlay(self, grace_ms: int = 80) -> bool:
        """Return True if any overlay element is currently visible OR was hidden within grace_ms."""
        if not self._started or not self._visible:
            return False
        if self._should_show_cursor():
            return True
        if self._emergency_banner:
            return True
        if self._share_mode == "region" and self._show_region_border and self._region is not None:
            return True
        if self._share_mode == "window":
            return True
        if self._annotation_window.get_active_ids():
            return True
        if grace_ms > 0 and self._last_overlay_hidden_ts > 0.0:
            if (time.monotonic() - self._last_overlay_hidden_ts) * 1000.0 < grace_ms:
                return True
        return False

    def _wake_cursor(self, *, schedule_hide: bool = True) -> None:
        self._cancel_idle_hide_timer()
        self._cursor_idle_hidden = False
        if self._should_show_cursor():
            self._cursor_window.set_visible_overlay(True)
        if schedule_hide:
            self._schedule_idle_hide()

    def start(self) -> None:
        """Start the overlay; keep cursor hidden when idle auto-hide is enabled."""
        if self._started:
            return
        self._started = True
        self._cursor_window.set_visible_overlay(self._should_show_cursor())
        # Annotation window stays hidden until annotations, banner, or mode chrome exist
        self._annotation_window.set_visible_overlay(self._visible)
        xsync(self._cursor_window)
        logger.info(
            "OverlayManager started (%dx%d at %d,%d, mode=%s, auto_hide_ms=%d)",
            self._width,
            self._height,
            self._screen_x,
            self._screen_y,
            self._share_mode,
            self._auto_hide_cursor_ms,
        )

    def stop(self) -> None:
        """Stop all timers and destroy overlay windows cleanly."""
        if not self._started:
            return
        self._started = False
        self._cancel_idle_hide_timer()
        try:
            self._cursor_window.stop_animations()
            self._annotation_window.stop_timers()
            self._cursor_window.hide()
            self._annotation_window.hide()
            xsync(self._cursor_window)
            self._cursor_window.destroy()
            self._annotation_window.destroy()
        except Exception as exc:
            logger.debug("Error during OverlayManager.stop(): %s", exc)

    # ------------------------------------------------------------------
    # Share Scope Mode Switching
    # ------------------------------------------------------------------

    def set_share_mode(
        self,
        mode: str,
        region: Optional[dict[str, Any]] = None,
        window_title: Optional[str] = None,
        show_region_border: bool = True,
    ) -> dict[str, Any]:
        """Switch overlay mode atomically between `monitor`, `window`, and `region`.

        Clears stale coordinate annotations on transition while preserving any
        active emergency stop banner.
        """
        normalized = (mode or "").lower().strip()
        if normalized not in VALID_SHARE_MODES:
            return {
                "ok": False,
                "err": "INVALID_SHARE_MODE",
                "msg": f"Unsupported share mode: {mode!r}. Expected one of {VALID_SHARE_MODES}",
            }

        parsed_region: Optional[tuple[int, int, int, int]] = None
        if normalized == "region":
            parsed_region = _parse_region(region)
            if parsed_region is None or parsed_region[2] <= 0 or parsed_region[3] <= 0:
                return {
                    "ok": False,
                    "err": "INVALID_REGION",
                    "msg": "region mode requires valid {x, y, width, height} with width>0, height>0",
                }

        # Always clear coordinate-dependent annotations on mode change
        self._annotation_window.clear()

        self._share_mode = normalized
        self._region = parsed_region
        self._show_region_border = bool(show_region_border)
        self._window_title = window_title

        if normalized == "monitor":
            self._annotation_window.set_share_mode("monitor")
            if self._started:
                self._cursor_window.set_visible_overlay(self._should_show_cursor())
        elif normalized == "window":
            self._cancel_idle_hide_timer()
            self._cursor_window.stop_animations()
            self._cursor_window.set_visible_overlay(False)
            self._annotation_window.set_share_mode(
                "window", window_title=window_title
            )
            self._annotation_window.set_window_status(
                self._cursor_window.state, label=self._cursor_window.label
            )
        elif normalized == "region":
            assert parsed_region is not None
            rx, ry, rw, rh = parsed_region
            self._annotation_window.set_share_mode(
                "region",
                allowed_region=parsed_region,
                show_region_border=self._show_region_border,
            )
            # Center AI cursor inside allowed region
            self._cursor_window.set_position(rx + rw // 2, ry + rh // 2)
            if self._started:
                self._cursor_window.set_visible_overlay(self._should_show_cursor())

        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        Gdk.flush()
        xsync(self._annotation_window)

        return {
            "ok": True,
            "share_mode": self._share_mode,
            "region": (
                {
                    "x": self._region[0],
                    "y": self._region[1],
                    "width": self._region[2],
                    "height": self._region[3],
                }
                if self._region is not None
                else None
            ),
            "cursor_visible": self._should_show_cursor(),
        }

    # ------------------------------------------------------------------
    # Cursor Control
    # ------------------------------------------------------------------

    def move_cursor(
        self,
        x: int,
        y: int,
        *,
        trail: bool = False,
        coord_space: Optional[str] = None,
        wake: bool = True,
    ) -> None:
        """Move AI virtual cursor to logical screen coordinates (x, y).

        In `window` mode the cursor window remains hidden. In `region` mode,
        pass `coord_space="region_local"` to automatically add the region offset.
        """
        gx, gy = int(x), int(y)
        if (
            self._share_mode == "region"
            and self._region is not None
            and coord_space == "region_local"
        ):
            gx += self._region[0]
            gy += self._region[1]

        self._cursor_window.set_position(gx, gy)
        if wake and self._share_mode != "window":
            self._wake_cursor(schedule_hide=True)
        if trail and self._visible and self._share_mode != "window":
            self._annotation_window.add_trail_point(gx, gy)

    def set_cursor_state(self, state: str, label: Optional[str] = None) -> None:
        """Update cursor visual state (`idle|observing|clicking|typing`)."""
        self._cursor_window.set_state(state, label=label)
        if self._share_mode == "window":
            # Keep cursor animations stopped while hidden in window mode
            self._cancel_idle_hide_timer()
            self._cursor_window.stop_animations()
            self._annotation_window.set_window_status(state, label=label)
            return

        if state == "idle" and label is None:
            if not self._cursor_idle_hidden:
                self._schedule_idle_hide()
        else:
            self._wake_cursor(schedule_hide=True)

    def trigger_click_ripple(self) -> None:
        """Play click ripple feedback at the current cursor hotspot."""
        if self._share_mode == "window":
            self._annotation_window.set_window_status("clicking")
            return
        self._wake_cursor(schedule_hide=True)
        self._cursor_window.trigger_click_ripple()

    # ------------------------------------------------------------------
    # Annotation Control
    # ------------------------------------------------------------------

    def annotate(self, op: str, **kwargs: Any) -> dict[str, Any]:
        """Create/update/clear transparent annotations on the guidance layer."""
        normalized_op = (op or "").lower().strip()
        if normalized_op not in VALID_ANNOTATE_OPS:
            return {
                "ok": False,
                "err": "INVALID_OP",
                "msg": f"Unsupported annotate op: {op!r}. Expected one of {VALID_ANNOTATE_OPS}",
            }

        if normalized_op == "clear":
            return self.clear_annotations(ids=kwargs.get("ids"))

        ttl_ms = kwargs.get("ttl_ms")
        if ttl_ms is None:
            ttl_ms = self._default_ttl_ms

        ax = int(kwargs.get("x", 0) or 0)
        ay = int(kwargs.get("y", 0) or 0)
        # In region mode, automatically offset region-local coordinates to screen-logical
        if (
            self._share_mode == "region"
            and self._region is not None
            and kwargs.get("coord_space") != "screen_logical"
        ):
            ax += self._region[0]
            ay += self._region[1]

        ann_id = self._annotation_window.upsert(
            normalized_op,
            ann_id=kwargs.get("id"),
            x=ax,
            y=ay,
            width=int(kwargs.get("width", 0) or 0),
            height=int(kwargs.get("height", 0) or 0),
            text=kwargs.get("text"),
            label=kwargs.get("label"),
            style=str(kwargs.get("style") or "info"),
            shape=str(kwargs.get("shape") or "rect"),
            color=kwargs.get("color"),
            direction=str(kwargs.get("direction") or "auto"),
            anchor=str(kwargs.get("anchor") or "top-left"),
            ttl_ms=int(ttl_ms),
        )
        res: dict[str, Any] = {
            "ok": True,
            "id": ann_id,
            "op": normalized_op,
            "active_count": len(self._annotation_window.get_active_ids()),
        }
        if self._share_mode == "window":
            res["degraded"] = True
            res["mode"] = "window"
        return res

    def clear_annotations(
        self, ids: Optional[list[str]] = None
    ) -> dict[str, Any]:
        """Clear specified annotation IDs or all active annotations."""
        cleared = self._annotation_window.clear(ids=ids)
        if cleared:
            self._last_overlay_hidden_ts = time.monotonic()
        return {
            "ok": True,
            "cleared": cleared,
            "active_count": len(self._annotation_window.get_active_ids()),
        }

    # ------------------------------------------------------------------
    # Visibility & Emergency Banner
    # ------------------------------------------------------------------

    def set_visibility(self, visible: bool) -> None:
        """Toggle visibility of both overlay windows with synchronous XSync.

        Used by `capture_screen(include_overlay=False)` to guarantee unmap
        completes in XWayland before waiting for a fresh PipeWire frame.
        """
        self._visible = bool(visible)
        self._cursor_window.set_visible_overlay(self._should_show_cursor())
        self._annotation_window.set_visible_overlay(self._visible)
        # Process pending GTK draw/unmap events and flush+sync X11
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)
        Gdk.flush()
        xsync(self._cursor_window)

    def set_emergency_banner(
        self, active: bool, reason: Optional[str] = None
    ) -> None:
        """Display or clear the fixed top red Kill Switch warning banner."""
        self._emergency_banner = bool(active)
        self._annotation_window.set_emergency_banner(
            self._emergency_banner, reason=reason
        )
        Gdk.flush()

    def get_state(self) -> dict[str, Any]:
        """Return compact JSON-serializable state of the overlay subsystem."""
        cx, cy = self._cursor_window.position
        return {
            "share_mode": self._share_mode,
            "region": (
                {
                    "x": self._region[0],
                    "y": self._region[1],
                    "width": self._region[2],
                    "height": self._region[3],
                }
                if self._region is not None
                else None
            ),
            "cursor_visible": self._should_show_cursor(),
            "cursor_idle_hidden": self._cursor_idle_hidden,
            "cursor_pos": [cx, cy],
            "cursor_state": self._cursor_window.state,
            "active_annotations": self._annotation_window.get_active_ids(),
            "visible": self._visible,
            "emergency_banner": self._emergency_banner,
        }
