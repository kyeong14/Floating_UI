#!/usr/bin/env python3
"""Real GTK3 target application for Floating_UI E2E verification (no mocks)."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

# Use XWayland so global screen coordinates via get_origin() are exact on Mutter.
os.environ["GDK_BACKEND"] = "x11"

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk


class E2ETargetApp(Gtk.Window):
    def __init__(self, state_file: Path, win_x: int = 240, win_y: int = 140) -> None:
        super().__init__(title="Floating_UI E2E Target App")
        self.state_file = state_file
        self.win_x = win_x
        self.win_y = win_y

        self.set_default_size(900, 660)
        self.set_resizable(False)
        self.move(win_x, win_y)

        self.events: dict[str, Any] = {
            "ready": False,
            "pid": os.getpid(),
            "window_origin": [win_x, win_y],
            "widgets": {},
            "clicks": [],
            "single_clicks": 0,
            "double_clicks": 0,
            "right_clicks": 0,
            "drags": [],
            "scrolls": [],
            "scroll_count": 0,
            "text_value": "",
            "text_activated": 0,
            "key_presses": [],
            "updated_at": time.time(),
        }
        self._active_drag: dict[str, Any] | None = None

        self._apply_css()
        self._build_ui()

        self.connect("destroy", Gtk.main_quit)
        self.connect("configure-event", self._on_configure)
        self.connect("map-event", self._on_map)

    def _apply_css(self) -> None:
        css = b"""
        window {
            background-color: #111827;
            color: #F9FAFB;
            font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
        }
        .header-label {
            font-size: 20px;
            font-weight: bold;
            color: #38BDF8;
        }
        .click-zone {
            background-color: #DC2626;
            border: 3px solid #FCA5A5;
            border-radius: 10px;
            color: #FFFFFF;
            font-size: 16px;
            font-weight: bold;
        }
        .drag-zone {
            background-color: #2563EB;
            border: 3px solid #93C5FD;
            border-radius: 10px;
            color: #FFFFFF;
            font-size: 15px;
            font-weight: bold;
        }
        .scroll-zone {
            background-color: #059669;
            border: 3px solid #6EE7B7;
            border-radius: 10px;
            color: #FFFFFF;
            font-size: 15px;
            font-weight: bold;
        }
        entry.e2e-entry {
            background-color: #1F2937;
            color: #F9FAFB;
            border: 2px solid #F59E0B;
            border-radius: 6px;
            font-size: 16px;
            padding: 8px 12px;
        }
        .status-label {
            font-size: 13px;
            color: #D1D5DB;
        }
        """
        provider = Gtk.CssProvider()
        provider.load_from_data(css)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        root.set_border_width(20)
        self.add(root)

        header = Gtk.Label(label="Floating_UI E2E 실환경 검증 타겟 앱")
        header.get_style_context().add_class("header-label")
        root.pack_start(header, False, False, 0)

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        root.pack_start(top_row, True, True, 0)

        # 1. Click zone
        self.click_box = Gtk.EventBox()
        self.click_box.set_size_request(400, 220)
        self.click_box.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
        self.click_box.get_style_context().add_class("click-zone")
        self.click_label = Gtk.Label(label="CLICK TARGET\n클릭: 0 | 더블: 0 | 우클릭: 0")
        self.click_label.set_justify(Gtk.Justification.CENTER)
        self.click_box.add(self.click_label)
        self.click_box.connect("button-press-event", self._on_click_zone_press)
        top_row.pack_start(self.click_box, True, True, 0)

        # 2. Drag zone
        self.drag_box = Gtk.EventBox()
        self.drag_box.set_size_request(400, 220)
        self.drag_box.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        self.drag_box.get_style_context().add_class("drag-zone")
        self.drag_label = Gtk.Label(label="DRAG TARGET\n드래그: 0")
        self.drag_label.set_justify(Gtk.Justification.CENTER)
        self.drag_box.add(self.drag_label)
        self.drag_box.connect("button-press-event", self._on_drag_press)
        self.drag_box.connect("motion-notify-event", self._on_drag_motion)
        self.drag_box.connect("button-release-event", self._on_drag_release)
        top_row.pack_start(self.drag_box, True, True, 0)

        # 3. Scroll zone
        self.scroll_box = Gtk.EventBox()
        self.scroll_box.set_size_request(820, 140)
        self.scroll_box.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK)
        self.scroll_box.get_style_context().add_class("scroll-zone")
        self.scroll_label = Gtk.Label(label="SCROLL TARGET\n스크롤 이벤트: 0")
        self.scroll_label.set_justify(Gtk.Justification.CENTER)
        self.scroll_box.add(self.scroll_label)
        self.scroll_box.connect("scroll-event", self._on_scroll)
        root.pack_start(self.scroll_box, False, False, 0)

        # 4. Text entry
        entry_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        root.pack_start(entry_row, False, False, 0)
        entry_lbl = Gtk.Label(label="TEXT INPUT:")
        entry_row.pack_start(entry_lbl, False, False, 0)

        self.text_entry = Gtk.Entry()
        self.text_entry.get_style_context().add_class("e2e-entry")
        self.text_entry.set_placeholder_text("여기에 ASCII/한글 입력 검증...")
        self.text_entry.connect("changed", self._on_text_changed)
        self.text_entry.connect("activate", self._on_text_activate)
        self.text_entry.connect("key-press-event", self._on_key_press)
        entry_row.pack_start(self.text_entry, True, True, 0)

        self.status_label = Gtk.Label(label="대기 중...")
        self.status_label.get_style_context().add_class("status-label")
        root.pack_start(self.status_label, False, False, 0)

    def _widget_screen_rect(self, widget: Gtk.Widget) -> dict[str, int] | None:
        win = self.get_window()
        if win is None:
            return None
        ok, ox, oy = win.get_origin()
        if not ok:
            return None
        coords = widget.translate_coordinates(self, 0, 0)
        if coords is None:
            return None
        rx, ry = coords
        alloc = widget.get_allocation()
        x = int(ox + rx)
        y = int(oy + ry)
        w = int(alloc.width)
        h = int(alloc.height)
        return {
            "x": x,
            "y": y,
            "width": w,
            "height": h,
            "cx": x + w // 2,
            "cy": y + h // 2,
        }

    def _update_geometry_and_dump(self) -> bool:
        win = self.get_window()
        if win is not None:
            ok, ox, oy = win.get_origin()
            if ok:
                self.events["window_origin"] = [int(ox), int(oy)]
        widgets = {}
        for name, w in (
            ("click_box", self.click_box),
            ("drag_box", self.drag_box),
            ("scroll_box", self.scroll_box),
            ("text_entry", self.text_entry),
        ):
            rect = self._widget_screen_rect(w)
            if rect:
                widgets[name] = rect
        if len(widgets) == 4 and all(r["width"] > 10 and r["height"] > 10 for r in widgets.values()):
            self.events["widgets"] = widgets
            self.events["ready"] = True
        self._dump_state()
        return False

    def _dump_state(self) -> None:
        self.events["updated_at"] = time.time()
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.events, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_file)

    def _on_configure(self, *_args: Any) -> bool:
        GLib.idle_add(self._update_geometry_and_dump)
        return False

    def _on_map(self, *_args: Any) -> bool:
        self.move(self.win_x, self.win_y)
        GLib.timeout_add(120, self._update_geometry_and_dump)
        return False

    def _on_click_zone_press(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        x_root = round(float(event.x_root), 2)
        y_root = round(float(event.y_root), 2)
        btn = int(event.button)
        etype = (
            "double"
            if event.type == Gdk.EventType._2BUTTON_PRESS
            else ("triple" if event.type == Gdk.EventType._3BUTTON_PRESS else "single")
        )
        if etype == "double":
            self.events["double_clicks"] += 1
        elif btn == 3 and etype == "single":
            self.events["right_clicks"] += 1
        elif etype == "single":
            self.events["single_clicks"] += 1

        self.events["clicks"].append(
            {"x_root": x_root, "y_root": y_root, "button": btn, "type": etype, "ts": time.time()}
        )
        self.click_label.set_text(
            f"CLICK TARGET\n클릭: {self.events['single_clicks']} | 더블: {self.events['double_clicks']} | 우클릭: {self.events['right_clicks']}\n최근 좌표: ({x_root:.0f}, {y_root:.0f})"
        )
        self.status_label.set_text(f"마지막 클릭: ({x_root:.1f}, {y_root:.1f}) btn={btn} type={etype}")
        self._dump_state()
        return True

    def _on_drag_press(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            self._active_drag = {
                "start": [round(float(event.x_root), 2), round(float(event.y_root), 2)],
                "end": [round(float(event.x_root), 2), round(float(event.y_root), 2)],
                "motions": 0,
            }
        return True

    def _on_drag_motion(self, _widget: Gtk.Widget, event: Gdk.EventMotion) -> bool:
        if self._active_drag is not None:
            self._active_drag["motions"] += 1
            self._active_drag["end"] = [round(float(event.x_root), 2), round(float(event.y_root), 2)]
        return True

    def _on_drag_release(self, _widget: Gtk.Widget, event: Gdk.EventButton) -> bool:
        if self._active_drag is not None and event.button == 1:
            self._active_drag["end"] = [round(float(event.x_root), 2), round(float(event.y_root), 2)]
            self.events["drags"].append(self._active_drag)
            self._active_drag = None
            last = self.events["drags"][-1]
            self.drag_label.set_text(
                f"DRAG TARGET\n드래그: {len(self.events['drags'])}\n{last['start']} -> {last['end']} (m={last['motions']})"
            )
            self._dump_state()
        return True

    def _on_scroll(self, _widget: Gtk.Widget, event: Gdk.EventScroll) -> bool:
        dx, dy = 0.0, 0.0
        if event.direction == Gdk.ScrollDirection.UP:
            dy = 1.0
        elif event.direction == Gdk.ScrollDirection.DOWN:
            dy = -1.0
        elif event.direction == Gdk.ScrollDirection.LEFT:
            dx = -1.0
        elif event.direction == Gdk.ScrollDirection.RIGHT:
            dx = 1.0
        elif event.direction == Gdk.ScrollDirection.SMOOTH:
            ok, sdx, sdy = event.get_scroll_deltas()
            if ok:
                dx, dy = float(sdx), float(sdy)
        self.events["scroll_count"] += 1
        self.events["scrolls"].append(
            {
                "direction": str(event.direction.value_nick),
                "dx": round(dx, 2),
                "dy": round(dy, 2),
                "x_root": round(float(event.x_root), 2),
                "y_root": round(float(event.y_root), 2),
            }
        )
        self.scroll_label.set_text(
            f"SCROLL TARGET\n스크롤 이벤트: {self.events['scroll_count']} (최근: {event.direction.value_nick})"
        )
        self._dump_state()
        return True

    def _on_text_changed(self, entry: Gtk.Entry) -> None:
        self.events["text_value"] = entry.get_text()
        self.status_label.set_text(f"텍스트 입력: {self.events['text_value']}")
        self._dump_state()

    def _on_text_activate(self, _entry: Gtk.Entry) -> None:
        self.events["text_activated"] += 1
        self._dump_state()

    def _on_key_press(self, _widget: Gtk.Widget, event: Gdk.EventKey) -> bool:
        name = Gdk.keyval_name(event.keyval) or str(event.keyval)
        self.events["key_presses"].append({"key": name, "state": int(event.state)})
        self._dump_state()
        return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-file", required=True)
    parser.add_argument("--x", type=int, default=240)
    parser.add_argument("--y", type=int, default=140)
    args = parser.parse_args()

    state_file = Path(args.state_file)
    state_file.parent.mkdir(parents=True, exist_ok=True)

    app = E2ETargetApp(state_file=state_file, win_x=args.x, win_y=args.y)
    signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(Gtk.main_quit))
    signal.signal(signal.SIGINT, lambda *_: GLib.idle_add(Gtk.main_quit))

    app.show_all()
    app.present()
    Gtk.main()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
