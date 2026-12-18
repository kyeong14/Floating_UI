#!/usr/bin/env python3
"""Floating_UI 실시간 반응 속도 시연용 타겟 클릭 게임 (GTK3)."""

from __future__ import annotations

import os
import random
import time

os.environ.setdefault("GDK_BACKEND", "x11")

import gi  # type: ignore[import-untyped]

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # type: ignore[import-untyped]

CSS = b"""
window {
    background-color: #0b1120;
}
.title {
    color: #38bdf8;
    font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
    font-size: 22px;
    font-weight: 800;
}
.stats {
    color: #e2e8f0;
    font-family: "Noto Sans CJK KR", "Noto Sans", monospace;
    font-size: 16px;
    font-weight: 700;
    background-color: #1e293b;
    border-radius: 10px;
    padding: 8px 16px;
}
.tile-idle {
    background-color: #1e293b;
    background-image: none;
    color: #64748b;
    border: 2px solid #334155;
    border-radius: 14px;
    font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
    font-size: 20px;
    font-weight: 700;
}
.tile-active {
    background-color: #22c55e;
    background-image: none;
    color: #052e16;
    border: 3px solid #bbf7d0;
    border-radius: 14px;
    font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
    font-size: 22px;
    font-weight: 900;
}
.tile-hit {
    background-color: #facc15;
    background-image: none;
    color: #422006;
    border: 3px solid #fef08a;
    border-radius: 14px;
    font-family: "Noto Sans CJK KR", "Noto Sans", sans-serif;
    font-size: 22px;
    font-weight: 900;
}
"""


class ReactionGameWindow(Gtk.Window):
    def __init__(self, target_rounds: int = 5) -> None:
        super().__init__(title="Floating_UI 반응 속도 타겟 게임")
        self.set_default_size(760, 580)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_keep_above(False)

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        self.target_rounds = target_rounds
        self.hits = 0
        self.misses = 0
        self.active_idx = -1
        self.spawn_ts = 0.0
        self.latencies_ms: list[float] = []

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        root.set_border_width(20)
        self.add(root)

        title = Gtk.Label(label="Floating_UI 실시간 반응 속도 타겟 게임")
        title.get_style_context().add_class("title")
        root.pack_start(title, False, False, 0)

        self.stats_label = Gtk.Label()
        self.stats_label.get_style_context().add_class("stats")
        root.pack_start(self.stats_label, False, False, 0)

        grid = Gtk.Grid()
        grid.set_row_spacing(14)
        grid.set_column_spacing(14)
        grid.set_row_homogeneous(True)
        grid.set_column_homogeneous(True)
        root.pack_start(grid, True, True, 0)

        self.buttons: list[Gtk.Button] = []
        for idx in range(9):
            btn = Gtk.Button(label=f"#{idx + 1}")
            btn.get_style_context().add_class("tile-idle")
            btn.connect("clicked", self._on_tile_clicked, idx)
            grid.attach(btn, idx % 3, idx // 3, 1, 1)
            self.buttons.append(btn)

        self.connect("destroy", Gtk.main_quit)
        self._spawn_next()
        self._update_stats()

    def _set_tile_class(self, idx: int, cls: str) -> None:
        ctx = self.buttons[idx].get_style_context()
        for c in ("tile-idle", "tile-active", "tile-hit"):
            ctx.remove_class(c)
        ctx.add_class(cls)

    def _spawn_next(self) -> None:
        choices = [i for i in range(9) if i != self.active_idx]
        if self.active_idx >= 0:
            self._set_tile_class(self.active_idx, "tile-idle")
            self.buttons[self.active_idx].set_label(f"#{self.active_idx + 1}")
        self.active_idx = random.choice(choices)
        self._set_tile_class(self.active_idx, "tile-active")
        self.buttons[self.active_idx].set_label(f"TARGET #{self.active_idx + 1}\nCLICK!")
        self.spawn_ts = time.monotonic()

    def _update_stats(self) -> None:
        last_ms = f"{self.latencies_ms[-1]:.0f} ms" if self.latencies_ms else "-"
        avg_ms = (
            f"{sum(self.latencies_ms) / len(self.latencies_ms):.0f} ms"
            if self.latencies_ms
            else "-"
        )
        done_tag = "  |  완료!" if self.hits >= self.target_rounds else ""
        self.stats_label.set_text(
            f"명중: {self.hits}/{self.target_rounds}  |  빗나감: {self.misses}"
            f"  |  최근 반응: {last_ms}  |  평균: {avg_ms}{done_tag}"
        )

    def _on_tile_clicked(self, _btn: Gtk.Button, idx: int) -> None:
        if idx == self.active_idx:
            elapsed_ms = (time.monotonic() - self.spawn_ts) * 1000.0
            self.hits += 1
            self.latencies_ms.append(elapsed_ms)
            hit_idx = idx
            self._set_tile_class(hit_idx, "tile-hit")
            self.buttons[hit_idx].set_label(f"HIT!\n{elapsed_ms:.0f} ms")
            self._update_stats()
            if self.hits < self.target_rounds:
                GLib.timeout_add(120, self._advance_after_hit, hit_idx)
        else:
            self.misses += 1
            self._update_stats()

    def _advance_after_hit(self, prev_idx: int) -> bool:
        self._set_tile_class(prev_idx, "tile-idle")
        self.buttons[prev_idx].set_label(f"#{prev_idx + 1}")
        self._spawn_next()
        return False


def main() -> None:
    win = ReactionGameWindow(target_rounds=5)
    win.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
