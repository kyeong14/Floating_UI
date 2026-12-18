"""Ultra-minimal floating AI virtual cursor overlay window.

In normal operation this is the only visible UI on screen: a crisp neon-accented
virtual AI cursor synchronized 1:1 with /dev/uinput pointer coordinates, with
four visual states (idle, observing, clicking, typing) and click ripple effects.
Animation timers are completely stopped in `idle` state (0% CPU).
"""

from __future__ import annotations

import logging
import math
import time
from typing import Optional

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

from .xshape import (
    apply_click_through,
    cairo_surface_to_pixbuf,
    configure_transparent_window,
)

logger = logging.getLogger(__name__)

VALID_STATES = ("idle", "observing", "clicking", "typing")

_CURSOR_CSS = b"""
window.floating-overlay-root {
    background-color: rgba(0, 0, 0, 0);
    background-image: none;
    border: none;
    box-shadow: none;
}

label.cursor-status-pill {
    background-color: rgba(15, 23, 42, 0.90);
    color: #F8FAFC;
    border: 1.5px solid rgba(56, 189, 248, 0.90);
    border-radius: 10px;
    padding: 2px 8px;
    font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
    font-size: 11px;
    font-weight: 700;
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.85);
}

label.cursor-status-pill.state-observing {
    border-color: rgba(129, 140, 248, 0.95);
}

label.cursor-status-pill.state-clicking {
    border-color: rgba(250, 204, 21, 0.95);
}

label.cursor-status-pill.state-typing {
    border-color: rgba(52, 211, 153, 0.95);
}
"""


class CursorWindow(Gtk.Window):
    """Lightweight 144x144 click-through AI cursor window."""

    def __init__(self, size: int = 144, fps: int = 60) -> None:
        super().__init__(type=Gtk.WindowType.POPUP)
        self._size = max(96, int(size))
        self._hotspot = self._size // 2
        self._fps = max(15, min(60, int(fps)))

        self._pos_x: int = 0
        self._pos_y: int = 0
        self._state: str = "idle"
        self._label_text: Optional[str] = None
        self._visible_requested: bool = True

        # Animation state
        self._anim_timer_id: Optional[int] = None
        self._anim_start_time: float = time.monotonic()
        self._ripple_start_time: Optional[float] = None
        self._ripple_duration_sec: float = 0.28

        # Pre-allocate reusable Cairo surface
        self._surface = cairo.ImageSurface(
            cairo.FORMAT_ARGB32, self._size, self._size
        )

        # Configure window flags & transparency
        configure_transparent_window(self)
        self.set_default_size(self._size, self._size)
        self.set_size_request(self._size, self._size)
        self.set_resizable(False)

        # Apply CSS provider
        self._css_provider = Gtk.CssProvider()
        self._css_provider.load_from_data(_CURSOR_CSS)
        screen = self.get_screen()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen,
                self._css_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

        # Layout: Gtk.Overlay with cairo Gtk.Image + optional compact label pill
        self._overlay = Gtk.Overlay()
        self._image = Gtk.Image()
        self._image.set_size_request(self._size, self._size)
        self._overlay.add(self._image)

        self._pill_label = Gtk.Label()
        self._pill_label.set_halign(Gtk.Align.CENTER)
        self._pill_label.set_valign(Gtk.Align.START)
        self._pill_label.set_margin_top(self._hotspot + 28)
        self._pill_label.set_max_width_chars(14)
        self._pill_label.set_ellipsize(Pango.EllipsizeMode.END)
        self._pill_label.set_no_show_all(True)
        self._pill_label.get_style_context().add_class("cursor-status-pill")
        self._overlay.add_overlay(self._pill_label)

        self.add(self._overlay)

        # Ensure click-through is applied on realize and every map-event
        self.connect("realize", self._on_realize)
        self.connect("map-event", self._on_map_event)

        # Initial render
        self._render_frame()

    def _on_realize(self, _widget: Gtk.Widget) -> None:
        apply_click_through(self)

    def _on_map_event(self, _widget: Gtk.Widget, _event: Gdk.Event) -> bool:
        apply_click_through(self)
        return False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def position(self) -> tuple[int, int]:
        return (self._pos_x, self._pos_y)

    @property
    def state(self) -> str:
        return self._state

    @property
    def label(self) -> Optional[str]:
        return self._label_text

    def set_position(self, x: int, y: int) -> None:
        """Move cursor hotspot to absolute logical screen coordinates (x, y)."""
        self._pos_x = int(x)
        self._pos_y = int(y)
        self.move(self._pos_x - self._hotspot, self._pos_y - self._hotspot)

    def set_state(self, state: str, label: Optional[str] = None) -> None:
        """Switch visual cursor state and optional compact status label."""
        normalized = state.lower().strip() if state else "idle"
        if normalized not in VALID_STATES:
            normalized = "idle"

        state_changed = normalized != self._state
        self._state = normalized
        self._label_text = label.strip() if label else None

        # Update compact status pill
        style_ctx = self._pill_label.get_style_context()
        for cls in ("state-observing", "state-clicking", "state-typing"):
            style_ctx.remove_class(cls)
        if self._state != "idle":
            style_ctx.add_class(f"state-{self._state}")

        if self._label_text:
            self._pill_label.set_text(self._label_text)
            self._pill_label.show()
        else:
            self._pill_label.hide()

        if state_changed:
            self._anim_start_time = time.monotonic()

        if self._state == "clicking":
            self._ripple_start_time = time.monotonic()

        self._render_frame()
        self._sync_animation_timer()

    def trigger_click_ripple(self) -> None:
        """Trigger a 280ms dual-ring click ripple animation at the cursor tip."""
        self._ripple_start_time = time.monotonic()
        self._render_frame()
        self._sync_animation_timer()

    def set_visible_overlay(self, visible: bool) -> None:
        """Show or temporarily hide the cursor overlay (e.g. during capture)."""
        self._visible_requested = bool(visible)
        if self._visible_requested:
            self.show_all()
            if not self._label_text:
                self._pill_label.hide()
            self.move(self._pos_x - self._hotspot, self._pos_y - self._hotspot)
            apply_click_through(self)
        else:
            self.hide()

    def stop_animations(self) -> None:
        """Stop any running GLib animation timer cleanly."""
        if self._anim_timer_id is not None:
            GLib.source_remove(self._anim_timer_id)
            self._anim_timer_id = None

    # ------------------------------------------------------------------
    # Animation & Rendering
    # ------------------------------------------------------------------

    def _needs_animation(self) -> bool:
        if self._ripple_start_time is not None:
            return True
        return self._state in ("observing", "typing")

    def _sync_animation_timer(self) -> None:
        if self._needs_animation():
            if self._anim_timer_id is None:
                interval_ms = max(16, int(1000 / self._fps))
                self._anim_timer_id = GLib.timeout_add(
                    interval_ms, self._on_anim_tick
                )
        else:
            self.stop_animations()

    def _on_anim_tick(self) -> bool:
        now = time.monotonic()
        if self._ripple_start_time is not None:
            if (now - self._ripple_start_time) >= self._ripple_duration_sec:
                self._ripple_start_time = None

        self._render_frame(now)

        if not self._needs_animation():
            self._anim_timer_id = None
            return False
        return True

    def _render_frame(self, now: Optional[float] = None) -> None:
        if now is None:
            now = time.monotonic()

        ctx = cairo.Context(self._surface)
        # Clear to full transparency
        ctx.set_operator(cairo.OPERATOR_CLEAR)
        ctx.paint()
        ctx.set_operator(cairo.OPERATOR_OVER)

        cx = float(self._hotspot)
        cy = float(self._hotspot)

        # 1. State-specific ambient ring / ripple underneath the cursor
        if self._state == "observing":
            elapsed = now - self._anim_start_time
            pulse = 0.5 + 0.5 * math.sin(elapsed * 4.0)
            radius = 12.0 + 7.0 * pulse
            alpha = 0.25 + 0.45 * (1.0 - pulse)
            ctx.arc(cx, cy, radius, 0, math.tau)
            ctx.set_source_rgba(0.506, 0.549, 0.973, alpha)  # #818CF8
            ctx.set_line_width(2.2)
            ctx.stroke()

        # Click ripple (dual expanding rings)
        if self._ripple_start_time is not None:
            t = min(1.0, (now - self._ripple_start_time) / self._ripple_duration_sec)
            ease = 1.0 - (1.0 - t) ** 3

            # Outer yellow ripple (#FACC15)
            r1 = 6.0 + 34.0 * ease
            a1 = (1.0 - t) * 0.85
            ctx.arc(cx, cy, r1, 0, math.tau)
            ctx.set_source_rgba(0.980, 0.800, 0.082, a1)
            ctx.set_line_width(2.6 * (1.0 - 0.5 * t))
            ctx.stroke()

            # Inner cyan ripple (#38BDF8)
            r2 = 3.0 + 20.0 * ease
            a2 = (1.0 - t) * 0.70
            ctx.arc(cx, cy, r2, 0, math.tau)
            ctx.set_source_rgba(0.220, 0.741, 0.973, a2)
            ctx.set_line_width(1.8)
            ctx.stroke()

            # Click flash dot
            ctx.arc(cx, cy, 3.2 * (1.0 - 0.5 * t), 0, math.tau)
            ctx.set_source_rgba(0.980, 0.800, 0.082, 1.0 - t)
            ctx.fill()

        # 2. Accent color by state
        accent_map = {
            "idle": (0.220, 0.741, 0.973),       # Neon Cyan #38BDF8
            "observing": (0.506, 0.549, 0.973),  # Indigo #818CF8
            "clicking": (0.980, 0.800, 0.082),   # Yellow #FACC15
            "typing": (0.204, 0.827, 0.600),     # Mint #34D399
        }
        ar, ag, ab = accent_map.get(self._state, accent_map["idle"])

        # 3. Crisp AI pointer arrow (tip anchored exactly at (cx, cy))
        arrow_pts = [
            (0.0, 0.0),
            (0.0, 22.0),
            (5.5, 17.2),
            (9.8, 25.5),
            (13.2, 23.8),
            (8.9, 15.6),
            (16.0, 15.2),
        ]

        def _trace_arrow() -> None:
            ctx.new_path()
            ctx.move_to(cx + arrow_pts[0][0], cy + arrow_pts[0][1])
            for dx, dy in arrow_pts[1:]:
                ctx.line_to(cx + dx, cy + dy)
            ctx.close_path()

        # Soft neon outer halo
        _trace_arrow()
        ctx.set_source_rgba(ar, ag, ab, 0.42)
        ctx.set_line_width(5.2)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.stroke()

        # Dark high-contrast outline for visibility on bright white backgrounds
        _trace_arrow()
        ctx.set_source_rgba(0.059, 0.090, 0.165, 0.96)  # #0F172A
        ctx.set_line_width(2.6)
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.stroke()

        # Crisp white fill
        _trace_arrow()
        ctx.set_source_rgba(0.973, 0.980, 0.988, 0.98)  # #F8FAFC
        ctx.fill()

        # Subtle AI indicator dot on the cursor tail
        dot_x, dot_y = cx + 17.5, cy + 7.0
        ctx.arc(dot_x, dot_y, 3.6, 0, math.tau)
        ctx.set_source_rgba(0.059, 0.090, 0.165, 0.90)
        ctx.fill()
        ctx.arc(dot_x, dot_y, 2.3, 0, math.tau)
        ctx.set_source_rgba(ar, ag, ab, 1.0)
        ctx.fill()

        # 4. Typing state: blinking mini I-beam caret next to cursor
        if self._state == "typing":
            elapsed = now - self._anim_start_time
            if int(elapsed * 2.2) % 2 == 0:
                tx, ty = cx + 22.0, cy + 12.0
                ctx.set_line_cap(cairo.LINE_CAP_ROUND)
                # Dark backing
                ctx.set_source_rgba(0.059, 0.090, 0.165, 0.90)
                ctx.set_line_width(4.0)
                ctx.move_to(tx, ty - 7.0)
                ctx.line_to(tx, ty + 7.0)
                ctx.stroke()
                # Mint caret (#34D399)
                ctx.set_source_rgba(0.204, 0.827, 0.600, 1.0)
                ctx.set_line_width(2.0)
                ctx.move_to(tx, ty - 7.0)
                ctx.line_to(tx, ty + 7.0)
                ctx.move_to(tx - 3.0, ty - 7.0)
                ctx.line_to(tx + 3.0, ty - 7.0)
                ctx.move_to(tx - 3.0, ty + 7.0)
                ctx.line_to(tx + 3.0, ty + 7.0)
                ctx.stroke()

        pixbuf = cairo_surface_to_pixbuf(self._surface)
        self._image.set_from_pixbuf(pixbuf)
