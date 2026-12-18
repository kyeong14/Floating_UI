"""Unified OverlayManager coordinating CursorWindow and AnnotationWindow.

Provides a clean synchronous API intended to be called from the GTK3/GLib main
loop of `floating-ui-daemon`.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk  # noqa: E402

from .annotation_window import AnnotationWindow
from .cursor_window import CursorWindow
from .xshape import xsync

logger = logging.getLogger(__name__)

VALID_ANNOTATE_OPS = ("text", "highlight", "point", "spotlight", "clear")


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
    ) -> None:
        self._screen_x = int(screen_x)
        self._screen_y = int(screen_y)
        self._width = max(1, int(width))
        self._height = max(1, int(height))
        self._default_ttl_ms = max(0, int(default_ttl_ms))

        self._visible: bool = True
        self._emergency_banner: bool = False
        self._started: bool = False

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

    def start(self) -> None:
        """Start the overlay: show cursor window only; keep annotations hidden."""
        if self._started:
            return
        self._started = True
        self._cursor_window.set_visible_overlay(self._visible)
        # Annotation window stays hidden until annotations or banner exist
        self._annotation_window.set_visible_overlay(self._visible)
        xsync(self._cursor_window)
        logger.info(
            "OverlayManager started (%dx%d at %d,%d)",
            self._width,
            self._height,
            self._screen_x,
            self._screen_y,
        )

    def stop(self) -> None:
        """Stop all timers and destroy overlay windows cleanly."""
        if not self._started:
            return
        self._started = False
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
    # Cursor Control
    # ------------------------------------------------------------------

    def move_cursor(self, x: int, y: int, *, trail: bool = False) -> None:
        """Move AI virtual cursor to logical screen coordinates (x, y)."""
        self._cursor_window.set_position(x, y)
        if trail and self._visible:
            self._annotation_window.add_trail_point(x, y)

    def set_cursor_state(self, state: str, label: Optional[str] = None) -> None:
        """Update cursor visual state (`idle|observing|clicking|typing`)."""
        self._cursor_window.set_state(state, label=label)

    def trigger_click_ripple(self) -> None:
        """Play click ripple feedback at the current cursor hotspot."""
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

        ann_id = self._annotation_window.upsert(
            normalized_op,
            ann_id=kwargs.get("id"),
            x=int(kwargs.get("x", 0) or 0),
            y=int(kwargs.get("y", 0) or 0),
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
        return {
            "ok": True,
            "id": ann_id,
            "op": normalized_op,
            "active_count": len(self._annotation_window.get_active_ids()),
        }

    def clear_annotations(
        self, ids: Optional[list[str]] = None
    ) -> dict[str, Any]:
        """Clear specified annotation IDs or all active annotations."""
        cleared = self._annotation_window.clear(ids=ids)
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
        self._cursor_window.set_visible_overlay(self._visible)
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
            "cursor_pos": [cx, cy],
            "cursor_state": self._cursor_window.state,
            "active_annotations": self._annotation_window.get_active_ids(),
            "visible": self._visible,
            "emergency_banner": self._emergency_banner,
        }
