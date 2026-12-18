"""On-demand full-screen transparent annotation & guidance overlay window.

Remains completely hidden (`hide()`) whenever there are no active annotations,
cursor trails, or emergency banners, ensuring zero visual clutter and zero
compositor overhead during normal operation.

Uses hybrid rendering to avoid gi._gi_cairo:
- Vector layer: pycairo ImageSurface -> Pillow BGRa -> GdkPixbuf -> Gtk.Image
  (highlight rect/circle, spotlight dim mask, dual-stroke arrows, motion trails)
- Text layer: Gtk.Fixed + native Gtk.Label + Gtk.CssProvider (Noto Sans CJK)
  with high-contrast dark translucent pills, borders, shadows, and edge clamping.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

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

_ANNOTATION_CSS = b"""
window.floating-overlay-root {
    background-color: rgba(0, 0, 0, 0);
    background-image: none;
    border: none;
    box-shadow: none;
}

label.annotation-callout {
    background-color: rgba(15, 23, 42, 0.90);
    color: #F8FAFC;
    border: 1.5px solid rgba(56, 189, 248, 0.95);
    border-radius: 10px;
    padding: 7px 13px;
    font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
    font-size: 13.5px;
    font-weight: 700;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.55);
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.85);
}

label.annotation-callout.style-info {
    border-color: rgba(56, 189, 248, 0.95);
}

label.annotation-callout.style-success {
    border-color: rgba(34, 197, 94, 0.95);
}

label.annotation-callout.style-warning {
    border-color: rgba(245, 158, 11, 0.95);
}

label.annotation-callout.style-error {
    border-color: rgba(239, 68, 68, 0.95);
}

label.emergency-banner {
    background-color: rgba(185, 28, 28, 0.95);
    color: #FFFFFF;
    border: 2px solid #FCA5A5;
    border-radius: 12px;
    padding: 10px 22px;
    font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
    font-size: 15px;
    font-weight: 800;
    box-shadow: 0 6px 20px rgba(0, 0, 0, 0.65);
    text-shadow: 0 1px 3px rgba(0, 0, 0, 0.90);
}

label.window-status-pill {
    background-color: rgba(15, 23, 42, 0.82);
    color: #F8FAFC;
    border: 1.5px solid rgba(56, 189, 248, 0.88);
    border-radius: 14px;
    padding: 4px 14px;
    font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
    font-size: 12px;
    font-weight: 700;
    box-shadow: 0 3px 12px rgba(0, 0, 0, 0.45);
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.80);
}

label.window-status-pill.state-observing {
    border-color: rgba(129, 140, 248, 0.95);
}

label.window-status-pill.state-clicking {
    border-color: rgba(250, 204, 21, 0.95);
}

label.window-status-pill.state-typing {
    border-color: rgba(52, 211, 153, 0.95);
}

label.region-tag-pill {
    background-color: rgba(15, 23, 42, 0.82);
    color: #BAE6FD;
    border: 1px solid rgba(56, 189, 248, 0.72);
    border-radius: 6px;
    padding: 2px 8px;
    font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
    font-size: 11px;
    font-weight: 700;
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.85);
}
"""

_WINDOW_STATE_LABELS: dict[str, str] = {
    "idle": "대기 중",
    "observing": "분석 중",
    "clicking": "클릭 중",
    "typing": "입력 중",
}

_STYLE_COLORS: dict[str, tuple[float, float, float]] = {
    "info": (0.220, 0.741, 0.973),     # #38BDF8
    "success": (0.133, 0.773, 0.369),  # #22C55E
    "warning": (0.961, 0.620, 0.043),  # #F59E0B
    "error": (0.937, 0.267, 0.267),    # #EF4444
}


def _parse_color(
    color: Optional[str], style: str = "info"
) -> tuple[float, float, float]:
    """Parse #RRGGBB hex string or named color into (r, g, b) floats in 0..1."""
    if color:
        c = color.strip().lower()
        named = {
            "cyan": "#38bdf8",
            "blue": "#3b82f6",
            "green": "#22c55e",
            "yellow": "#facc15",
            "amber": "#f59e0b",
            "orange": "#f97316",
            "red": "#ef4444",
            "purple": "#a855f7",
            "pink": "#ec4899",
            "white": "#f8fafc",
        }
        c = named.get(c, c)
        if c.startswith("#") and len(c) == 7:
            try:
                r = int(c[1:3], 16) / 255.0
                g = int(c[3:5], 16) / 255.0
                b = int(c[5:7], 16) / 255.0
                return (r, g, b)
            except ValueError:
                pass
    return _STYLE_COLORS.get(style, _STYLE_COLORS["info"])


@dataclass
class AnnotationItem:
    """In-memory representation of an active overlay annotation."""

    id: str
    op: str  # "text" | "highlight" | "point" | "spotlight"
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    text: str = ""
    style: str = "info"
    shape: str = "rect"
    color: Optional[str] = None
    direction: str = "auto"
    anchor: str = "top-left"
    ttl_ms: int = 5000
    created_at: float = field(default_factory=time.monotonic)
    timer_id: Optional[int] = None


class AnnotationWindow(Gtk.Window):
    """Full-screen click-through on-demand annotation window."""

    def __init__(
        self,
        screen_x: int = 0,
        screen_y: int = 0,
        width: int = 1920,
        height: int = 1080,
    ) -> None:
        super().__init__(type=Gtk.WindowType.POPUP)
        self._screen_x = int(screen_x)
        self._screen_y = int(screen_y)
        self._width = max(1, int(width))
        self._height = max(1, int(height))

        self._annotations: dict[str, AnnotationItem] = {}
        self._label_widgets: dict[str, Gtk.Label] = {}
        self._trail_points: list[tuple[int, int, float]] = []
        self._trail_timer_id: Optional[int] = None
        self._emergency_active: bool = False
        self._visible_requested: bool = True
        self._is_shown: bool = False

        # Share scope state ("monitor" | "window" | "region")
        self._share_mode: str = "monitor"
        self._allowed_region: Optional[tuple[int, int, int, int]] = None
        self._show_region_border: bool = True
        self._window_title: Optional[str] = None
        self._window_status_state: str = "idle"
        self._window_status_label: Optional[str] = None

        # Configure window flags & transparency
        configure_transparent_window(self)
        self.set_default_size(self._width, self._height)
        self.set_size_request(self._width, self._height)
        self.set_resizable(False)

        # Apply CSS
        self._css_provider = Gtk.CssProvider()
        self._css_provider.load_from_data(_ANNOTATION_CSS)
        screen = self.get_screen()
        if screen is not None:
            Gtk.StyleContext.add_provider_for_screen(
                screen,
                self._css_provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

        # Hybrid container: Gtk.Overlay -> Gtk.Image (vectors) + Gtk.Fixed (text)
        self._overlay = Gtk.Overlay()
        self._vector_image = Gtk.Image()
        self._vector_image.set_size_request(self._width, self._height)
        self._overlay.add(self._vector_image)

        self._text_fixed = Gtk.Fixed()
        self._text_fixed.set_size_request(self._width, self._height)
        self._overlay.add_overlay(self._text_fixed)

        # Emergency banner widget (hidden by default)
        self._emergency_label = Gtk.Label(label="⛔ AI 입력 중단됨 (ESC×2 긴급중단)")
        self._emergency_label.get_style_context().add_class("emergency-banner")
        self._emergency_label.set_no_show_all(True)
        self._text_fixed.put(self._emergency_label, max(20, self._width // 2 - 170), 20)

        # Window-mode top-center compact status pill (hidden by default)
        self._window_pill = Gtk.Label(label="🔒 창 공유 · 대기 중 · ESC×2 중단")
        self._window_pill.get_style_context().add_class("window-status-pill")
        self._window_pill.set_no_show_all(True)
        self._text_fixed.put(self._window_pill, max(20, self._width // 2 - 140), 10)

        # Region-mode top-left tag pill (hidden by default)
        self._region_tag = Gtk.Label(label="🔒 공유 영역")
        self._region_tag.get_style_context().add_class("region-tag-pill")
        self._region_tag.set_no_show_all(True)
        self._text_fixed.put(self._region_tag, 12, 12)

        self.add(self._overlay)

        self.connect("realize", self._on_realize)
        self.connect("map-event", self._on_map_event)

    def _on_realize(self, _widget: Gtk.Widget) -> None:
        apply_click_through(self)

    def _on_map_event(self, _widget: Gtk.Widget, _event: Gdk.Event) -> bool:
        apply_click_through(self)
        return False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def upsert(
        self,
        op: str,
        *,
        ann_id: Optional[str] = None,
        x: int = 0,
        y: int = 0,
        width: int = 0,
        height: int = 0,
        text: Optional[str] = None,
        label: Optional[str] = None,
        style: str = "info",
        shape: str = "rect",
        color: Optional[str] = None,
        direction: str = "auto",
        anchor: str = "top-left",
        ttl_ms: int = 5000,
    ) -> str:
        """Create or update an annotation by ID and schedule TTL expiration."""
        item_id = ann_id or f"ann-{uuid.uuid4().hex[:8]}"

        # Cancel prior TTL timer if replacing
        old = self._annotations.get(item_id)
        if old is not None and old.timer_id is not None:
            GLib.source_remove(old.timer_id)
            old.timer_id = None

        resolved_text = (text if text is not None else label) or ""
        normalized_op = op.lower().strip()
        if normalized_op == "highlight" and shape == "spotlight":
            normalized_op = "spotlight"

        item = AnnotationItem(
            id=item_id,
            op=normalized_op,
            x=int(x),
            y=int(y),
            width=max(0, int(width)),
            height=max(0, int(height)),
            text=str(resolved_text),
            style=style if style in _STYLE_COLORS else "info",
            shape=shape or "rect",
            color=color,
            direction=direction or "auto",
            anchor=anchor or "top-left",
            ttl_ms=max(0, int(ttl_ms)),
        )

        if item.ttl_ms > 0:
            item.timer_id = GLib.timeout_add(
                item.ttl_ms, self._on_ttl_expired, item_id
            )

        self._annotations[item_id] = item
        self._rebuild_and_sync()
        return item_id

    def clear(self, ids: Optional[list[str]] = None) -> list[str]:
        """Clear specific annotation IDs, or all annotations when ids is None."""
        if ids is None:
            target_ids = list(self._annotations.keys())
        else:
            target_ids = [i for i in ids if i in self._annotations]

        for item_id in target_ids:
            item = self._annotations.pop(item_id, None)
            if item is not None and item.timer_id is not None:
                GLib.source_remove(item.timer_id)
            lbl = self._label_widgets.pop(item_id, None)
            if lbl is not None:
                self._text_fixed.remove(lbl)
                lbl.destroy()

        self._rebuild_and_sync()
        return target_ids

    def add_trail_point(self, x: int, y: int) -> None:
        """Append a short-lived (300ms) cursor motion trail point."""
        now = time.monotonic()
        self._trail_points.append((int(x), int(y), now))
        # Keep only recent points (max 16)
        if len(self._trail_points) > 16:
            self._trail_points = self._trail_points[-16:]

        if self._trail_timer_id is None:
            self._trail_timer_id = GLib.timeout_add(50, self._on_trail_tick)
        self._rebuild_and_sync()

    def set_emergency_banner(
        self, active: bool, reason: Optional[str] = None
    ) -> None:
        """Show or hide the fixed red Kill Switch warning banner."""
        self._emergency_active = bool(active)
        if self._emergency_active:
            if reason and "double_esc" in reason.lower():
                banner_text = "⛔ AI 입력 중단됨 (ESC×2 긴급중단)"
            elif reason:
                banner_text = f"⛔ AI 입력 중단됨 ({reason})"
            else:
                banner_text = "⛔ AI 입력 중단됨 (ESC×2 긴급중단)"
            self._emergency_label.set_text(banner_text)
            self._emergency_label.set_size_request(-1, -1)
            _, nat_w = self._emergency_label.get_preferred_width()
            target_w = max(nat_w, 300)
            self._emergency_label.set_size_request(target_w, -1)
            bx = max(16, (self._width - target_w) // 2)
            self._text_fixed.move(self._emergency_label, bx, 18)
            self._emergency_label.show()
        else:
            self._emergency_label.hide()
        self._sync_mode_chrome()
        self._sync_window_visibility()

    def set_share_mode(
        self,
        mode: str,
        *,
        allowed_region: Optional[tuple[int, int, int, int]] = None,
        window_title: Optional[str] = None,
        show_region_border: bool = True,
    ) -> None:
        """Configure share scope visual mode (`monitor` | `window` | `region`)."""
        self._share_mode = mode
        self._allowed_region = allowed_region if mode == "region" else None
        self._show_region_border = bool(show_region_border)
        self._window_title = window_title.strip() if window_title else None

        # Clear any cursor trails on mode change
        self._trail_points.clear()
        if self._trail_timer_id is not None:
            GLib.source_remove(self._trail_timer_id)
            self._trail_timer_id = None

        self._sync_mode_chrome()
        self._rebuild_and_sync()

    def set_window_status(
        self, state: str, label: Optional[str] = None
    ) -> None:
        """Update the compact status pill shown in `window` share mode."""
        normalized = (state or "idle").lower().strip()
        if normalized not in _WINDOW_STATE_LABELS:
            normalized = "idle"
        self._window_status_state = normalized
        self._window_status_label = label.strip() if label else None
        if self._share_mode == "window":
            self._sync_mode_chrome()

    def _sync_mode_chrome(self) -> None:
        """Update visibility and layout of window status pill and region tag."""
        # 1. Window-mode top-center compact status pill (yields to emergency banner)
        if self._share_mode == "window" and not self._emergency_active:
            state_txt = _WINDOW_STATE_LABELS.get(
                self._window_status_state, "대기 중"
            )
            if self._window_status_label:
                state_txt = f"{state_txt} ({self._window_status_label[:18]})"
            if self._window_title:
                title = (
                    self._window_title[:20] + "…"
                    if len(self._window_title) > 21
                    else self._window_title
                )
                pill_text = f"🔒 창 공유 [{title}] · {state_txt} · ESC×2 중단"
            else:
                pill_text = f"🔒 창 공유 · {state_txt} · ESC×2 중단"

            style_ctx = self._window_pill.get_style_context()
            for cls in ("state-observing", "state-clicking", "state-typing"):
                style_ctx.remove_class(cls)
            if self._window_status_state != "idle":
                style_ctx.add_class(f"state-{self._window_status_state}")

            self._window_pill.set_text(pill_text)
            self._window_pill.set_size_request(-1, -1)
            _, nat_w = self._window_pill.get_preferred_width()
            target_w = max(nat_w, 220)
            self._window_pill.set_size_request(target_w, -1)
            px = max(12, (self._width - target_w) // 2)
            self._text_fixed.move(self._window_pill, px, 10)
            self._window_pill.show()
        else:
            self._window_pill.hide()

        # 2. Region-mode mini tag
        if (
            self._share_mode == "region"
            and self._allowed_region is not None
            and self._show_region_border
        ):
            rx, ry, _rw, _rh = self._allowed_region
            lx, ly = self._local_xy(rx, ry)
            self._region_tag.set_size_request(-1, -1)
            _, tag_w = self._region_tag.get_preferred_width()
            _, tag_h = self._region_tag.get_preferred_height()
            tag_w = max(tag_w, 84)
            tag_h = max(tag_h, 22)
            self._region_tag.set_size_request(tag_w, -1)
            tx = int(max(6, min(self._width - tag_w - 6, lx + 4)))
            ty = int(ly - tag_h - 4) if ly >= tag_h + 8 else int(ly + 6)
            ty = max(4, min(self._height - tag_h - 4, ty))
            self._text_fixed.move(self._region_tag, tx, ty)
            self._region_tag.show()
        else:
            self._region_tag.hide()

    def set_visible_overlay(self, visible: bool) -> None:
        """Temporarily hide or restore the annotation window (e.g. for capture)."""
        self._visible_requested = bool(visible)
        self._sync_window_visibility()

    def get_active_ids(self) -> list[str]:
        return list(self._annotations.keys())

    def stop_timers(self) -> None:
        """Cancel all active TTL and trail timers on shutdown."""
        for item in self._annotations.values():
            if item.timer_id is not None:
                GLib.source_remove(item.timer_id)
                item.timer_id = None
        if self._trail_timer_id is not None:
            GLib.source_remove(self._trail_timer_id)
            self._trail_timer_id = None

    # ------------------------------------------------------------------
    # Internal Lifecycle & Timers
    # ------------------------------------------------------------------

    def _on_ttl_expired(self, item_id: str) -> bool:
        item = self._annotations.get(item_id)
        if item is not None:
            item.timer_id = None
            self.clear([item_id])
        return False

    def _on_trail_tick(self) -> bool:
        now = time.monotonic()
        cutoff = now - 0.30
        self._trail_points = [pt for pt in self._trail_points if pt[2] >= cutoff]
        if not self._trail_points:
            self._trail_timer_id = None
            self._rebuild_and_sync()
            return False
        self._render_vectors()
        return True

    def _has_visible_content(self) -> bool:
        return bool(
            self._annotations
            or self._trail_points
            or self._emergency_active
            or self._share_mode == "window"
            or (
                self._share_mode == "region"
                and self._allowed_region is not None
                and self._show_region_border
            )
        )

    def _sync_window_visibility(self) -> None:
        should_show = self._visible_requested and self._has_visible_content()
        if should_show:
            self.move(self._screen_x, self._screen_y)
            if not self._is_shown:
                self.show_all()
                if not self._emergency_active:
                    self._emergency_label.hide()
                self._sync_mode_chrome()
                self._is_shown = True
            apply_click_through(self)
        else:
            if self._is_shown:
                self.hide()
                self._is_shown = False

    def _rebuild_and_sync(self) -> None:
        if not self._has_visible_content():
            self._vector_image.clear()
            self._sync_window_visibility()
            return
        self._render_vectors()
        self._sync_text_labels()
        self._sync_window_visibility()

    # ------------------------------------------------------------------
    # Hybrid Vector + Native Text Rendering
    # ------------------------------------------------------------------

    def _local_xy(self, x: int, y: int) -> tuple[float, float]:
        return (float(x - self._screen_x), float(y - self._screen_y))

    def _render_vectors(self) -> None:
        # In window mode, global coordinates of the window are unavailable,
        # so do not draw screen-space vectors (text falls back to top toasts).
        if self._share_mode == "window":
            self._vector_image.clear()
            return

        surface = cairo.ImageSurface(
            cairo.FORMAT_ARGB32, self._width, self._height
        )
        ctx = cairo.Context(surface)
        ctx.set_operator(cairo.OPERATOR_CLEAR)
        ctx.paint()
        ctx.set_operator(cairo.OPERATOR_OVER)

        # Region mode: draw subtle dashed cyan border at bottom of vector layer
        # and clip all annotations strictly inside the allowed region.
        region_clip = False
        if self._share_mode == "region" and self._allowed_region is not None:
            rx, ry, rw, rh = self._allowed_region
            rlx, rly = self._local_xy(rx, ry)
            if self._show_region_border:
                # Subtle dark backing for visibility on light backgrounds
                ctx.save()
                ctx.set_dash([6.0, 4.0], 0.0)
                ctx.rectangle(rlx + 0.75, rly + 0.75, max(1.0, rw - 1.5), max(1.0, rh - 1.5))
                ctx.set_source_rgba(0.059, 0.090, 0.165, 0.45)
                ctx.set_line_width(3.0)
                ctx.stroke()
                # Crisp dashed cyan frame
                ctx.rectangle(rlx + 0.75, rly + 0.75, max(1.0, rw - 1.5), max(1.0, rh - 1.5))
                ctx.set_source_rgba(0.220, 0.741, 0.973, 0.65)
                ctx.set_line_width(1.5)
                ctx.stroke()
                ctx.restore()

            ctx.save()
            ctx.rectangle(rlx, rly, float(rw), float(rh))
            ctx.clip()
            region_clip = True

        # 1. Spotlight dim layers first (so other shapes render above dim)
        for item in self._annotations.values():
            if item.op == "spotlight":
                self._draw_spotlight(ctx, item)

        # 2. Motion trail
        if len(self._trail_points) >= 2:
            now = time.monotonic()
            ctx.set_line_cap(cairo.LINE_CAP_ROUND)
            for idx in range(1, len(self._trail_points)):
                x0, y0, t0 = self._trail_points[idx - 1]
                x1, y1, t1 = self._trail_points[idx]
                age = max(0.0, now - t1)
                alpha = max(0.0, (1.0 - age / 0.30) * 0.55)
                lx0, ly0 = self._local_xy(x0, y0)
                lx1, ly1 = self._local_xy(x1, y1)
                ctx.move_to(lx0, ly0)
                ctx.line_to(lx1, ly1)
                ctx.set_source_rgba(0.220, 0.741, 0.973, alpha)
                ctx.set_line_width(3.0 * (1.0 - age / 0.30))
                ctx.stroke()

        # 3. Highlights & Pointers
        for item in self._annotations.values():
            if item.op == "highlight":
                self._draw_highlight(ctx, item)
            elif item.op == "point":
                self._draw_pointer(ctx, item)

        if region_clip:
            ctx.restore()

        pixbuf = cairo_surface_to_pixbuf(surface)
        self._vector_image.set_from_pixbuf(pixbuf)

    def _rounded_rect(
        self,
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        r: float = 10.0,
    ) -> None:
        r = min(r, w / 2.0, h / 2.0)
        ctx.new_sub_path()
        ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        ctx.close_path()

    def _draw_spotlight(self, ctx: cairo.Context, item: AnnotationItem) -> None:
        lx, ly = self._local_xy(item.x, item.y)
        w = float(max(item.width, 40))
        h = float(max(item.height, 40))
        r, g, b = _parse_color(item.color, item.style)

        # Dim entire screen except the spotlight cutout using EVEN_ODD fill rule
        ctx.save()
        ctx.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
        ctx.rectangle(0, 0, self._width, self._height)
        if item.shape == "circle":
            cx, cy = lx + w / 2.0, ly + h / 2.0
            rad = max(w, h) / 2.0
            ctx.new_sub_path()
            ctx.arc(cx, cy, rad, 0, math.tau)
        else:
            self._rounded_rect(ctx, lx, ly, w, h, r=12.0)
        ctx.set_source_rgba(0.02, 0.04, 0.09, 0.48)
        ctx.fill()
        ctx.restore()

        # Glowing border around spotlight cutout
        if item.shape == "circle":
            cx, cy = lx + w / 2.0, ly + h / 2.0
            rad = max(w, h) / 2.0
            ctx.arc(cx, cy, rad, 0, math.tau)
        else:
            self._rounded_rect(ctx, lx, ly, w, h, r=12.0)
        ctx.set_source_rgba(r, g, b, 0.95)
        ctx.set_line_width(3.0)
        ctx.stroke()

    def _draw_highlight(self, ctx: cairo.Context, item: AnnotationItem) -> None:
        lx, ly = self._local_xy(item.x, item.y)
        w = float(max(item.width, 20))
        h = float(max(item.height, 20))
        r, g, b = _parse_color(item.color, item.style)

        def _trace() -> None:
            ctx.new_path()
            if item.shape == "circle":
                cx, cy = lx + w / 2.0, ly + h / 2.0
                ctx.save()
                ctx.translate(cx, cy)
                ctx.scale(w / 2.0, h / 2.0)
                ctx.arc(0, 0, 1.0, 0, math.tau)
                ctx.restore()
            else:
                self._rounded_rect(ctx, lx, ly, w, h, r=8.0)

        # Subtle translucent fill (12%)
        _trace()
        ctx.set_source_rgba(r, g, b, 0.12)
        ctx.fill()

        # Outer dark stroke for contrast on white UIs
        _trace()
        ctx.set_source_rgba(0.059, 0.090, 0.165, 0.85)
        ctx.set_line_width(5.0)
        ctx.stroke()

        # Crisp colored border
        _trace()
        ctx.set_source_rgba(r, g, b, 0.96)
        ctx.set_line_width(2.6)
        ctx.stroke()

    def _compute_arrow_origin(
        self, tx: float, ty: float, direction: str
    ) -> tuple[float, float]:
        dist = 92.0
        d = (direction or "auto").lower().strip()
        if d == "auto":
            # Point away from screen edges toward center
            dx = -dist if tx > self._width * 0.65 else dist
            dy = -dist if ty > self._height * 0.65 else dist
            return (tx + dx * 0.72, ty + dy * 0.72)

        offsets = {
            "top": (0.0, -dist),
            "bottom": (0.0, dist),
            "left": (-dist, 0.0),
            "right": (dist, 0.0),
            "top-left": (-dist * 0.72, -dist * 0.72),
            "top-right": (dist * 0.72, -dist * 0.72),
            "bottom-left": (-dist * 0.72, dist * 0.72),
            "bottom-right": (dist * 0.72, dist * 0.72),
        }
        ox, oy = offsets.get(d, (-dist * 0.72, -dist * 0.72))
        sx = max(24.0, min(self._width - 24.0, tx + ox))
        sy = max(24.0, min(self._height - 24.0, ty + oy))
        return (sx, sy)

    def _draw_pointer(self, ctx: cairo.Context, item: AnnotationItem) -> None:
        tx, ty = self._local_xy(item.x, item.y)
        sx, sy = self._compute_arrow_origin(tx, ty, item.direction)
        r, g, b = _parse_color(item.color, item.style)

        angle = math.atan2(ty - sy, tx - sx)
        # Stop shaft slightly before target tip so arrowhead sits cleanly at (tx, ty)
        head_len = 16.0
        shaft_end_x = tx - math.cos(angle) * (head_len * 0.75)
        shaft_end_y = ty - math.sin(angle) * (head_len * 0.75)

        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        # Dark outer shaft
        ctx.move_to(sx, sy)
        ctx.line_to(shaft_end_x, shaft_end_y)
        ctx.set_source_rgba(0.059, 0.090, 0.165, 0.90)
        ctx.set_line_width(6.8)
        ctx.stroke()

        # Bright inner shaft
        ctx.move_to(sx, sy)
        ctx.line_to(shaft_end_x, shaft_end_y)
        ctx.set_source_rgba(r, g, b, 0.98)
        ctx.set_line_width(3.4)
        ctx.stroke()

        # Arrowhead triangle
        spread = 0.45
        p1x = tx - head_len * math.cos(angle - spread)
        p1y = ty - head_len * math.sin(angle - spread)
        p2x = tx - head_len * math.cos(angle + spread)
        p2y = ty - head_len * math.sin(angle + spread)

        ctx.new_path()
        ctx.move_to(tx, ty)
        ctx.line_to(p1x, p1y)
        ctx.line_to(p2x, p2y)
        ctx.close_path()
        ctx.set_source_rgba(0.059, 0.090, 0.165, 0.92)
        ctx.set_line_width(3.0)
        ctx.stroke_preserve()
        ctx.set_source_rgba(r, g, b, 1.0)
        ctx.fill()

        # Target ring around (tx, ty)
        ctx.arc(tx, ty, 7.0, 0, math.tau)
        ctx.set_source_rgba(0.059, 0.090, 0.165, 0.85)
        ctx.set_line_width(3.5)
        ctx.stroke()
        ctx.arc(tx, ty, 7.0, 0, math.tau)
        ctx.set_source_rgba(r, g, b, 0.95)
        ctx.set_line_width(1.8)
        ctx.stroke()

    def _sync_text_labels(self) -> None:
        # In window mode, render up to 3 most recent annotations as top-center toasts
        if self._share_mode == "window":
            self._sync_window_toast_labels()
            return

        # Remove stale label widgets
        for existing_id in list(self._label_widgets.keys()):
            item = self._annotations.get(existing_id)
            if item is None or not item.text:
                lbl = self._label_widgets.pop(existing_id)
                self._text_fixed.remove(lbl)
                lbl.destroy()

        # Compute clamping bounds (allowed_region in region mode, else full screen)
        margin = 12
        if self._share_mode == "region" and self._allowed_region is not None:
            rx, ry, rw, rh = self._allowed_region
            rlx, rly = self._local_xy(rx, ry)
            bound_min_x = rlx + margin
            bound_min_y = rly + margin
            bound_max_x = rlx + rw - margin
            bound_max_y = rly + rh - margin
            avail_w = max(160, int(rw - margin * 2))
        else:
            bound_min_x = float(margin)
            bound_min_y = float(margin)
            bound_max_x = float(self._width - margin)
            bound_max_y = float(self._height - margin)
            avail_w = max(200, self._width - margin * 2)

        max_callout_px = min(440, avail_w)

        # Create/update labels for items with text
        for item_id, item in self._annotations.items():
            if not item.text:
                continue

            lbl = self._label_widgets.get(item_id)
            if lbl is None:
                lbl = Gtk.Label()
                lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
                lbl.set_xalign(0.0)
                lbl.get_style_context().add_class("annotation-callout")
                self._text_fixed.put(lbl, margin, margin)
                self._label_widgets[item_id] = lbl

            style_ctx = lbl.get_style_context()
            for cls in ("style-info", "style-success", "style-warning", "style-error"):
                style_ctx.remove_class(cls)
            style_ctx.add_class(f"style-{item.style}")
            lbl.set_text(item.text)
            lbl.show()

            # Gtk.Fixed allocates minimum width (1 char) to wrapped Gtk.Labels
            # unless an explicit width request is set. Measure unwrapped width
            # first, then cap at max_callout_px and enable wrapping only if needed.
            lbl.set_size_request(-1, -1)
            lbl.set_line_wrap(False)
            _, unwrapped_w = lbl.get_preferred_width()
            if unwrapped_w <= max_callout_px:
                target_w = max(unwrapped_w, 40)
                lbl.set_size_request(target_w, -1)
                _, nat_h = lbl.get_preferred_height()
            else:
                target_w = max_callout_px
                lbl.set_line_wrap(True)
                lbl.set_size_request(target_w, -1)
                _, nat_h = lbl.get_preferred_height_for_width(target_w)

            lw = max(target_w, 40)
            lh = max(nat_h, 28)

            lx, ly = self._local_xy(item.x, item.y)
            if item.op in ("highlight", "spotlight"):
                # Place label just above the highlighted box (or below if near top)
                px = lx
                py = ly - lh - 8
                if py < bound_min_y:
                    py = ly + item.height + 8
            elif item.op == "point":
                sx, sy = self._compute_arrow_origin(lx, ly, item.direction)
                px = sx - lw / 2.0
                py = sy - lh - 6 if sy <= ly else sy + 6
            else:
                # "text" annotation with anchor
                px, py = lx, ly
                if item.anchor == "center":
                    px -= lw / 2.0
                    py -= lh / 2.0
                elif item.anchor == "top-right":
                    px -= lw
                elif item.anchor == "bottom-left":
                    py -= lh
                elif item.anchor == "bottom-right":
                    px -= lw
                    py -= lh

            # Clamp strictly inside active bounds (monitor or allowed_region)
            max_x = max(bound_min_x, bound_max_x - lw)
            max_y = max(bound_min_y, bound_max_y - lh)
            clamped_x = int(max(bound_min_x, min(max_x, px)))
            clamped_y = int(max(bound_min_y, min(max_y, py)))
            self._text_fixed.move(lbl, clamped_x, clamped_y)

    def _sync_window_toast_labels(self) -> None:
        """Render up to 3 most recent annotations as stacked top-center toasts."""
        ordered = sorted(
            self._annotations.values(), key=lambda it: it.created_at
        )[-3:]
        visible_ids = {it.id for it in ordered}

        for existing_id in list(self._label_widgets.keys()):
            if existing_id not in visible_ids:
                lbl = self._label_widgets.pop(existing_id)
                self._text_fixed.remove(lbl)
                lbl.destroy()

        max_toast_px = min(460, max(220, self._width - 40))
        cur_y = 74 if self._emergency_active else 48

        for item in ordered:
            display_text = item.text or f"[{item.op}]"
            lbl = self._label_widgets.get(item.id)
            if lbl is None:
                lbl = Gtk.Label()
                lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
                lbl.set_xalign(0.0)
                lbl.get_style_context().add_class("annotation-callout")
                self._text_fixed.put(lbl, 16, cur_y)
                self._label_widgets[item.id] = lbl

            style_ctx = lbl.get_style_context()
            for cls in ("style-info", "style-success", "style-warning", "style-error"):
                style_ctx.remove_class(cls)
            style_ctx.add_class(f"style-{item.style}")
            lbl.set_text(display_text)
            lbl.show()

            lbl.set_size_request(-1, -1)
            lbl.set_line_wrap(False)
            _, unwrapped_w = lbl.get_preferred_width()
            if unwrapped_w <= max_toast_px:
                target_w = max(unwrapped_w, 80)
                lbl.set_size_request(target_w, -1)
                _, nat_h = lbl.get_preferred_height()
            else:
                target_w = max_toast_px
                lbl.set_line_wrap(True)
                lbl.set_size_request(target_w, -1)
                _, nat_h = lbl.get_preferred_height_for_width(target_w)

            tx = max(16, (self._width - target_w) // 2)
            self._text_fixed.move(lbl, tx, cur_y)
            cur_y += max(nat_h, 30) + 8
