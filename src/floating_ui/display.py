"""Linux 디스플레이 / 모니터 논리 좌표 및 바운딩 박스 조회 모듈.

GNOME Mutter DisplayConfig DBus를 우선 사용하고,
사용 불가 시 GDK3 또는 기본 1920x1080 폴백을 제공합니다.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import logging
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MonitorInfo:
    """단일 모니터의 논리 좌표 및 스케일 정보."""

    name: str
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    primary: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ScreenBounds:
    """전체 모니터의 통합 논리 좌표 바운딩 박스."""

    min_x: int
    min_y: int
    width: int
    height: int
    monitors: list[MonitorInfo] = field(default_factory=list)

    @property
    def max_x(self) -> int:
        return self.min_x + self.width - 1

    @property
    def max_y(self) -> int:
        return self.min_y + self.height - 1

    @property
    def primary_monitor(self) -> MonitorInfo:
        for mon in self.monitors:
            if mon.primary:
                return mon
        if self.monitors:
            return self.monitors[0]
        return MonitorInfo(
            name="DEFAULT",
            x=self.min_x,
            y=self.min_y,
            width=self.width,
            height=self.height,
            scale=1.0,
            primary=True,
        )

    def contains(self, x: int, y: int) -> bool:
        """주어진 논리 좌표가 전체 바운딩 박스 내에 있는지 검사."""
        return (
            self.min_x <= x < self.min_x + self.width
            and self.min_y <= y < self.min_y + self.height
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_x": self.min_x,
            "min_y": self.min_y,
            "width": self.width,
            "height": self.height,
            "monitors": [m.to_dict() for m in self.monitors],
        }


def _bounds_from_monitors(monitors: list[MonitorInfo]) -> ScreenBounds:
    if not monitors:
        return _default_screen_bounds()
    min_x = min(m.x for m in monitors)
    min_y = min(m.y for m in monitors)
    max_x_edge = max(m.x + m.width for m in monitors)
    max_y_edge = max(m.y + m.height for m in monitors)
    return ScreenBounds(
        min_x=min_x,
        min_y=min_y,
        width=max(1, max_x_edge - min_x),
        height=max(1, max_y_edge - min_y),
        monitors=monitors,
    )


def _default_screen_bounds() -> ScreenBounds:
    default_mon = MonitorInfo(
        name="HDMI-1",
        x=0,
        y=0,
        width=1920,
        height=1080,
        scale=1.0,
        primary=True,
    )
    return ScreenBounds(
        min_x=0,
        min_y=0,
        width=1920,
        height=1080,
        monitors=[default_mon],
    )


def _query_mutter_display_config() -> ScreenBounds | None:
    """org.gnome.Mutter.DisplayConfig DBus를 통해 정확한 논리 모니터 정보를 조회."""
    try:
        import dbus  # type: ignore[import-untyped]
    except Exception:
        return None

    try:
        bus = dbus.SessionBus()
        obj = bus.get_object(
            "org.gnome.Mutter.DisplayConfig",
            "/org/gnome/Mutter/DisplayConfig",
        )
        iface = dbus.Interface(obj, "org.gnome.Mutter.DisplayConfig")
        _serial, raw_monitors, raw_logical, raw_props = iface.GetCurrentState()

        # layout-mode: 1 = logical, 2 = physical
        layout_mode = int(raw_props.get("layout-mode", 1))

        # 커넥터별 현재 물리 해상도 맵 구성
        phys_modes: dict[str, tuple[int, int]] = {}
        for mon in raw_monitors:
            spec, modes, _mprops = mon
            connector = str(spec[0])
            chosen: tuple[int, int] | None = None
            for mode in modes:
                _mode_id, w, h, _refresh, _pref_scale, _sup_scales, mode_props = mode
                if bool(mode_props.get("is-current", False)):
                    chosen = (int(w), int(h))
                    break
            if chosen is None and modes:
                chosen = (int(modes[0][1]), int(modes[0][2]))
            if chosen is not None:
                phys_modes[connector] = chosen

        monitors: list[MonitorInfo] = []
        for lm in raw_logical:
            lx, ly, scale, transform, primary, lm_mons, _lprops = lm
            scale_f = float(scale) if float(scale) > 0 else 1.0
            transform_i = int(transform)
            is_primary = bool(primary)

            connector = str(lm_mons[0][0]) if lm_mons else "UNKNOWN"
            phys_w, phys_h = phys_modes.get(connector, (1920, 1080))

            # 90도 / 270도 회전(transform 홀수) 시 가로/세로 스왑
            if transform_i % 2 == 1:
                phys_w, phys_h = phys_h, phys_w

            if layout_mode == 1:
                logical_w = max(1, round(phys_w / scale_f))
                logical_h = max(1, round(phys_h / scale_f))
            else:
                logical_w = max(1, phys_w)
                logical_h = max(1, phys_h)

            monitors.append(
                MonitorInfo(
                    name=connector,
                    x=int(lx),
                    y=int(ly),
                    width=logical_w,
                    height=logical_h,
                    scale=scale_f,
                    primary=is_primary,
                )
            )

        if monitors:
            return _bounds_from_monitors(monitors)
    except Exception as exc:
        logger.debug("Mutter DisplayConfig 조회 실패: %s", exc)
    return None


def _query_gdk_display() -> ScreenBounds | None:
    """GDK3 Display API를 통한 폴백 모니터 조회."""
    try:
        import gi  # type: ignore[import-untyped]

        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk  # type: ignore[import-untyped]

        display = Gdk.Display.get_default()
        if display is None:
            return None

        n_monitors = display.get_n_monitors()
        monitors: list[MonitorInfo] = []
        for idx in range(n_monitors):
            mon = display.get_monitor(idx)
            if mon is None:
                continue
            geom = mon.get_geometry()
            scale = float(mon.get_scale_factor() or 1)
            name = mon.get_model() or f"MONITOR-{idx}"
            monitors.append(
                MonitorInfo(
                    name=str(name),
                    x=int(geom.x),
                    y=int(geom.y),
                    width=int(geom.width),
                    height=int(geom.height),
                    scale=scale,
                    primary=bool(mon.is_primary()),
                )
            )

        if monitors:
            return _bounds_from_monitors(monitors)
    except Exception as exc:
        logger.debug("GDK 모니터 조회 실패: %s", exc)
    return None


def get_screen_bounds() -> ScreenBounds:
    """현재 활성 디스플레이의 논리 해상도 및 멀티모니터 바운딩 박스를 반환합니다.

    조회 순서:
    1. GNOME Mutter DisplayConfig DBus
    2. GDK3 Display
    3. 단일 1920x1080 기본 폴백
    """
    bounds = _query_mutter_display_config()
    if bounds is not None:
        return bounds

    bounds = _query_gdk_display()
    if bounds is not None:
        return bounds

    logger.warning("디스플레이 정보를 조회할 수 없어 기본 1920x1080 폴백을 사용합니다.")
    return _default_screen_bounds()
