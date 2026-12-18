"""전역 Passive Double-ESC 긴급중단 감시 모듈 (evdev + XInput2 하이브리드).

단일 ESC 키는 절대 가로채지(삼키지) 않고 하위 앱에 그대로 전달하며,
지정된 시간 창(window_ms, 기본 450ms) 내에 ESC 키가 2회 연속 입력되면
긴급중단 콜백(on_trigger)을 GLib 메인 스레드에서 안전하게 호출합니다.

백엔드 우선순위:
1. evdev (/dev/input/event*): 읽기 권한(input 그룹/ACL)이 있으면 Wayland/XWayland 전역 감지.
   데몬 자체 가상 장치("FloatingUI Virtual Input")는 제외하여 자가 오발동 방지.
2. XInput2 (XI_RawKeyPress/Release on XWayland root): 추가 권한 없이 즉시 동작.
"""

from __future__ import annotations

import ctypes
import fcntl
import glob
import logging
import os
import select
import struct
import threading
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

# Linux evdev 상수
EV_KEY = 0x01
KEY_ESC = 1
_INPUT_EVENT_FMT = "qqHHi"
_INPUT_EVENT_SIZE = struct.calcsize(_INPUT_EVENT_FMT)

# ioctl 계산 헬퍼 (_IOC)
_IOC_READ = 2


def _ior(ev_type: int, nr: int, size: int) -> int:
    return (_IOC_READ << 30) | (size << 16) | (ev_type << 8) | nr


def _eviocgname(length: int) -> int:
    return _ior(ord("E"), 0x06, length)


def _eviocgbit(ev: int, length: int) -> int:
    return _ior(ord("E"), 0x20 + ev, length)


# X11 / XInput2 상수 및 구조체
_GENERIC_EVENT = 35
_XI_ALL_MASTER_DEVICES = 1
_XI_RAW_KEY_PRESS = 13
_XI_RAW_KEY_RELEASE = 14
_XK_ESCAPE = 0xFF1B


class _XIEventMask(ctypes.Structure):
    _fields_ = [
        ("deviceid", ctypes.c_int),
        ("mask_len", ctypes.c_int),
        ("mask", ctypes.POINTER(ctypes.c_ubyte)),
    ]


class _XGenericEventCookie(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("extension", ctypes.c_int),
        ("evtype", ctypes.c_int),
        ("cookie", ctypes.c_uint),
        ("data", ctypes.c_void_p),
    ]


class _XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xcookie", _XGenericEventCookie),
        ("pad", ctypes.c_long * 24),
    ]


class _XIRawEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("extension", ctypes.c_int),
        ("evtype", ctypes.c_int),
        ("time", ctypes.c_ulong),
        ("deviceid", ctypes.c_int),
        ("sourceid", ctypes.c_int),
        ("detail", ctypes.c_int),
        ("flags", ctypes.c_int),
    ]


class DoubleEscMonitor:
    """Passive Double-ESC(ESC 2회 연속 입력) 긴급중단 감시기."""

    def __init__(
        self,
        window_ms: int = 450,
        on_trigger: Callable[[str], None] | None = None,
        ignore_device_names: tuple[str, ...] = ("FloatingUI Virtual Input",),
        enable_evdev: bool = True,
        enable_xinput2: bool = True,
        dispatch_on_glib: bool = True,
    ) -> None:
        self._window_sec = max(0.1, int(window_ms) / 1000.0)
        self._window_ms = int(window_ms)
        self._on_trigger = on_trigger
        self._ignore_names = {n.strip().lower() for n in ignore_device_names if n}
        self._enable_evdev = bool(enable_evdev)
        self._enable_xinput2 = bool(enable_xinput2)
        self._dispatch_on_glib = bool(dispatch_on_glib)

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._started = False
        self._backends: list[str] = []
        self._triggers = 0

        # 백엔드별 직전 ESC 누름 시각 및 중복 트리거 디바운스
        self._last_esc_ts: dict[str, float] = {}
        self._last_trigger_ts: float = 0.0
        self._min_gap_sec = 0.025
        self._trigger_cooldown_sec = 0.35

        self._evdev_fds: list[int] = []
        self._evdev_thread: threading.Thread | None = None
        self._xi_thread: threading.Thread | None = None
        self._xi_dpy: Any = None
        self._libX11: Any = None
        self._libXi: Any = None

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._started and bool(self._backends),
                "backends": list(self._backends),
                "window_ms": self._window_ms,
                "triggers": self._triggers,
            }

    def _fire_trigger(self, backend_name: str) -> None:
        cb = self._on_trigger
        if cb is None:
            return
        if self._dispatch_on_glib:
            try:
                from gi.repository import GLib  # type: ignore[import-untyped]

                def _invoke() -> bool:
                    try:
                        cb(backend_name)
                    except Exception as exc:
                        logger.error("DoubleEscMonitor 콜백 오류: %s", exc)
                    return False

                GLib.idle_add(_invoke)
                return
            except Exception as exc:
                logger.debug("GLib.idle_add 실패, 직접 호출 폴백: %s", exc)
        try:
            cb(backend_name)
        except Exception as exc:
            logger.error("DoubleEscMonitor 콜백 오류: %s", exc)

    def _handle_esc_press(self, backend: str) -> None:
        now = time.monotonic()
        should_fire = False
        with self._lock:
            prev = self._last_esc_ts.get(backend, 0.0)
            dt = now - prev
            if prev > 0.0 and self._min_gap_sec <= dt <= self._window_sec:
                # Double-ESC 성립: 모든 백엔드 상태 초기화 후 쿨다운 체크
                self._last_esc_ts.clear()
                if now - self._last_trigger_ts >= self._trigger_cooldown_sec:
                    self._last_trigger_ts = now
                    self._triggers += 1
                    should_fire = True
            else:
                self._last_esc_ts[backend] = now

        if should_fire:
            logger.warning(
                "Double-ESC 감지 (backend=%s, window_ms=%d) — 긴급중단 트리거",
                backend,
                self._window_ms,
            )
            self._fire_trigger(backend)

    def _handle_other_key(self, backend: str) -> None:
        with self._lock:
            self._last_esc_ts[backend] = 0.0

    # --- Backend 1: evdev (/dev/input/event*) ---
    def _open_evdev_keyboards(self) -> list[int]:
        fds: list[int] = []
        for path in sorted(glob.glob("/dev/input/event*")):
            if not os.access(path, os.R_OK):
                continue
            fd: int | None = None
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                name_buf = bytearray(256)
                fcntl.ioctl(fd, _eviocgname(256), name_buf)
                dev_name = name_buf.split(b"\x00", 1)[0].decode("utf-8", errors="ignore").strip()
                if dev_name.lower() in self._ignore_names:
                    os.close(fd)
                    continue

                # EV_KEY 지원 여부 확인
                ev_bits = bytearray(8)
                fcntl.ioctl(fd, _eviocgbit(0, 8), ev_bits)
                if not (ev_bits[0] & (1 << EV_KEY)):
                    os.close(fd)
                    continue

                # KEY_ESC(1) 지원 여부 확인
                key_bits = bytearray(96)
                fcntl.ioctl(fd, _eviocgbit(EV_KEY, 96), key_bits)
                if not (key_bits[KEY_ESC // 8] & (1 << (KEY_ESC % 8))):
                    os.close(fd)
                    continue

                fds.append(fd)
                logger.debug("evdev 키보드 등록: %s (%s)", path, dev_name)
            except OSError:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        return fds

    def _evdev_loop(self) -> None:
        while not self._stop_event.is_set():
            fds = list(self._evdev_fds)
            if not fds:
                break
            try:
                readable, _, _ = select.select(fds, [], [], 0.2)
            except (OSError, ValueError):
                break
            for fd in readable:
                try:
                    data = os.read(fd, _INPUT_EVENT_SIZE * 16)
                except BlockingIOError:
                    continue
                except OSError:
                    continue
                n_events = len(data) // _INPUT_EVENT_SIZE
                for idx in range(n_events):
                    offset = idx * _INPUT_EVENT_SIZE
                    _sec, _usec, ev_type, code, value = struct.unpack_from(
                        _INPUT_EVENT_FMT, data, offset
                    )
                    # value == 1: 새 누름(value == 2 키 반복 및 value == 0 뗌 무시)
                    if ev_type == EV_KEY and value == 1:
                        if code == KEY_ESC:
                            self._handle_esc_press("evdev")
                        else:
                            self._handle_other_key("evdev")

    # --- Backend 2: XInput2 (XI_RawKeyPress / XI_RawKeyRelease) ---
    def _init_xinput2(self) -> tuple[Any, int, int] | None:
        try:
            libX11 = ctypes.CDLL("libX11.so.6")
            libXi = ctypes.CDLL("libXi.so.6")
        except OSError as exc:
            logger.debug("libX11/libXi 로드 실패: %s", exc)
            return None

        libX11.XOpenDisplay.restype = ctypes.c_void_p
        libX11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        libX11.XDefaultRootWindow.restype = ctypes.c_ulong
        libX11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        libX11.XConnectionNumber.restype = ctypes.c_int
        libX11.XConnectionNumber.argtypes = [ctypes.c_void_p]
        libX11.XPending.restype = ctypes.c_int
        libX11.XPending.argtypes = [ctypes.c_void_p]
        libX11.XNextEvent.argtypes = [ctypes.c_void_p, ctypes.POINTER(_XEvent)]
        libX11.XGetEventData.restype = ctypes.c_int
        libX11.XGetEventData.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_XGenericEventCookie),
        ]
        libX11.XFreeEventData.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_XGenericEventCookie),
        ]
        libX11.XQueryExtension.restype = ctypes.c_int
        libX11.XQueryExtension.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
        ]
        libX11.XKeysymToKeycode.restype = ctypes.c_ubyte
        libX11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        libX11.XFlush.argtypes = [ctypes.c_void_p]
        libX11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        libXi.XISelectEvents.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(_XIEventMask),
            ctypes.c_int,
        ]

        dpy = libX11.XOpenDisplay(None)
        if not dpy:
            return None

        opcode, ev_base, err_base = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        ok = libX11.XQueryExtension(
            dpy,
            b"XInputExtension",
            ctypes.byref(opcode),
            ctypes.byref(ev_base),
            ctypes.byref(err_base),
        )
        if not ok:
            libX11.XCloseDisplay(dpy)
            return None

        root = libX11.XDefaultRootWindow(dpy)
        mask_buf = (ctypes.c_ubyte * 4)(0, 0, 0, 0)
        mask_buf[_XI_RAW_KEY_PRESS >> 3] |= 1 << (_XI_RAW_KEY_PRESS & 7)
        mask_buf[_XI_RAW_KEY_RELEASE >> 3] |= 1 << (_XI_RAW_KEY_RELEASE & 7)
        ev_mask = _XIEventMask(
            deviceid=_XI_ALL_MASTER_DEVICES,
            mask_len=4,
            mask=mask_buf,
        )
        libXi.XISelectEvents(dpy, root, ctypes.byref(ev_mask), 1)
        libX11.XFlush(dpy)

        esc_keycode = int(libX11.XKeysymToKeycode(dpy, _XK_ESCAPE)) or 9
        self._libX11 = libX11
        self._libXi = libXi
        self._xi_dpy = dpy
        return dpy, opcode.value, esc_keycode

    def _xinput2_loop(self, dpy: Any, xi_opcode: int, esc_keycode: int) -> None:
        libX11 = self._libX11
        x_fd = int(libX11.XConnectionNumber(dpy))
        last_esc_release_time: int = -1

        while not self._stop_event.is_set():
            try:
                if libX11.XPending(dpy) == 0:
                    readable, _, _ = select.select([x_fd], [], [], 0.2)
                    if not readable:
                        continue
                while not self._stop_event.is_set() and libX11.XPending(dpy) > 0:
                    xev = _XEvent()
                    libX11.XNextEvent(dpy, ctypes.byref(xev))
                    if (
                        xev.type == _GENERIC_EVENT
                        and xev.xcookie.extension == xi_opcode
                        and xev.xcookie.evtype in (_XI_RAW_KEY_PRESS, _XI_RAW_KEY_RELEASE)
                    ):
                        if libX11.XGetEventData(dpy, ctypes.byref(xev.xcookie)):
                            try:
                                raw = ctypes.cast(
                                    xev.xcookie.data, ctypes.POINTER(_XIRawEvent)
                                ).contents
                                if xev.xcookie.evtype == _XI_RAW_KEY_RELEASE:
                                    if raw.detail == esc_keycode:
                                        last_esc_release_time = int(raw.time)
                                elif xev.xcookie.evtype == _XI_RAW_KEY_PRESS:
                                    if raw.detail == esc_keycode:
                                        # X11 키 자동 반복(release와 동일 timestamp) 무시
                                        if int(raw.time) != last_esc_release_time:
                                            self._handle_esc_press("xinput2")
                                    else:
                                        self._handle_other_key("xinput2")
                            finally:
                                libX11.XFreeEventData(dpy, ctypes.byref(xev.xcookie))
            except Exception as exc:
                logger.debug("XInput2 감시 루프 종료: %s", exc)
                break

    def start(self) -> list[str]:
        """사용 가능한 백엔드(evdev, xinput2)를 시작하고 활성 목록을 반환."""
        with self._lock:
            if self._started:
                return list(self._backends)
            self._stop_event.clear()
            self._backends = []
            self._last_esc_ts.clear()

        active: list[str] = []

        if self._enable_evdev:
            fds = self._open_evdev_keyboards()
            if fds:
                self._evdev_fds = fds
                self._evdev_thread = threading.Thread(
                    target=self._evdev_loop,
                    name="double-esc-evdev",
                    daemon=True,
                )
                self._evdev_thread.start()
                active.append("evdev")

        if self._enable_xinput2:
            xi_info = self._init_xinput2()
            if xi_info is not None:
                dpy, xi_opcode, esc_keycode = xi_info
                self._xi_thread = threading.Thread(
                    target=self._xinput2_loop,
                    args=(dpy, xi_opcode, esc_keycode),
                    name="double-esc-xinput2",
                    daemon=True,
                )
                self._xi_thread.start()
                active.append("xinput2")

        with self._lock:
            self._backends = active
            self._started = True

        logger.info(
            "DoubleEscMonitor 시작 완료 (backends=%s, window_ms=%d)",
            active,
            self._window_ms,
        )
        return list(active)

    def stop(self) -> None:
        """모든 감시 스레드와 파일 디스크립터/X11 연결을 안전하게 정리."""
        self._stop_event.set()

        ev_t = self._evdev_thread
        xi_t = self._xi_thread
        self._evdev_thread = None
        self._xi_thread = None

        if ev_t is not None and ev_t.is_alive():
            ev_t.join(timeout=0.5)
        if xi_t is not None and xi_t.is_alive():
            xi_t.join(timeout=0.5)

        for fd in self._evdev_fds:
            try:
                os.close(fd)
            except OSError:
                pass
        self._evdev_fds.clear()

        if self._xi_dpy is not None and self._libX11 is not None:
            try:
                self._libX11.XCloseDisplay(self._xi_dpy)
            except Exception:
                pass
            self._xi_dpy = None

        with self._lock:
            self._started = False
            self._backends = []
            self._last_esc_ts.clear()
