"""Linux /dev/uinput 기반 가상 절대좌표 포인터 및 키보드 입력 주입 모듈.

Wayland(GNOME Mutter) 및 XWayland 전역에서 권한 팝업 없이 동작하도록
커널 /dev/uinput 인터페이스를 Python 표준 fcntl/struct로 직접 제어합니다.
"""

from __future__ import annotations

import atexit
import fcntl
import logging
import os
import shutil
import struct
import subprocess
import threading
import time
import weakref

from .display import ScreenBounds, get_screen_bounds

logger = logging.getLogger(__name__)

# --- Linux uinput / input-event-codes 상수 (x86_64) ---
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x405C5503       # _IOW('U', 3, struct uinput_setup [92B])
UI_ABS_SETUP = 0x401C5504       # _IOW('U', 4, struct uinput_abs_setup [28B])
UI_SET_EVBIT = 0x40045564       # _IOW('U', 100, int)
UI_SET_KEYBIT = 0x40045565      # _IOW('U', 101, int)
UI_SET_RELBIT = 0x40045566      # _IOW('U', 102, int)
UI_SET_ABSBIT = 0x40045567      # _IOW('U', 103, int)
UI_SET_PROPBIT = 0x4004556E     # _IOW('U', 110, int)

BUS_VIRTUAL = 0x06

EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03

SYN_REPORT = 0x00

ABS_X = 0x00
ABS_Y = 0x01

REL_HWHEEL = 0x06
REL_WHEEL = 0x08

INPUT_PROP_DIRECT = 0x01

# 마우스 버튼 코드 (BTN_TOUCH는 의도적으로 제외 — 터치스크린 오인식 방지)
BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112
BTN_SIDE = 0x113
BTN_EXTRA = 0x114

MOUSE_BUTTONS: dict[str, int] = {
    "left": BTN_LEFT,
    "right": BTN_RIGHT,
    "middle": BTN_MIDDLE,
    "side": BTN_SIDE,
    "back": BTN_SIDE,
    "extra": BTN_EXTRA,
    "forward": BTN_EXTRA,
}

# 표준 Linux 키보드 키코드 (linux/input-event-codes.h)
KEY_ESC = 1
KEY_1 = 2
KEY_2 = 3
KEY_3 = 4
KEY_4 = 5
KEY_5 = 6
KEY_6 = 7
KEY_7 = 8
KEY_8 = 9
KEY_9 = 10
KEY_0 = 11
KEY_MINUS = 12
KEY_EQUAL = 13
KEY_BACKSPACE = 14
KEY_TAB = 15
KEY_Q = 16
KEY_W = 17
KEY_E = 18
KEY_R = 19
KEY_T = 20
KEY_Y = 21
KEY_U = 22
KEY_I = 23
KEY_O = 24
KEY_P = 25
KEY_LEFTBRACE = 26
KEY_RIGHTBRACE = 27
KEY_ENTER = 28
KEY_LEFTCTRL = 29
KEY_A = 30
KEY_S = 31
KEY_D = 32
KEY_F = 33
KEY_G = 34
KEY_H = 35
KEY_J = 36
KEY_K = 37
KEY_L = 38
KEY_SEMICOLON = 39
KEY_APOSTROPHE = 40
KEY_GRAVE = 41
KEY_LEFTSHIFT = 42
KEY_BACKSLASH = 43
KEY_Z = 44
KEY_X = 45
KEY_C = 46
KEY_V = 47
KEY_B = 48
KEY_N = 49
KEY_M = 50
KEY_COMMA = 51
KEY_DOT = 52
KEY_SLASH = 53
KEY_RIGHTSHIFT = 54
KEY_KPASTERISK = 55
KEY_LEFTALT = 56
KEY_SPACE = 57
KEY_CAPSLOCK = 58
KEY_F1 = 59
KEY_F2 = 60
KEY_F3 = 61
KEY_F4 = 62
KEY_F5 = 63
KEY_F6 = 64
KEY_F7 = 65
KEY_F8 = 66
KEY_F9 = 67
KEY_F10 = 68
KEY_NUMLOCK = 69
KEY_SCROLLLOCK = 70
KEY_F11 = 87
KEY_F12 = 88
KEY_RIGHTCTRL = 97
KEY_SYSRQ = 99
KEY_RIGHTALT = 100
KEY_HOME = 102
KEY_UP = 103
KEY_PAGEUP = 104
KEY_LEFT = 105
KEY_RIGHT = 106
KEY_END = 107
KEY_DOWN = 108
KEY_PAGEDOWN = 109
KEY_INSERT = 110
KEY_DELETE = 111
KEY_PAUSE = 119
KEY_LEFTMETA = 125
KEY_RIGHTMETA = 126
KEY_COMPOSE = 127

# 키 이름 → Linux 키코드 매핑 (소문자 기준)
KEY_NAME_MAP: dict[str, int] = {
    "esc": KEY_ESC,
    "escape": KEY_ESC,
    "1": KEY_1,
    "2": KEY_2,
    "3": KEY_3,
    "4": KEY_4,
    "5": KEY_5,
    "6": KEY_6,
    "7": KEY_7,
    "8": KEY_8,
    "9": KEY_9,
    "0": KEY_0,
    "minus": KEY_MINUS,
    "-": KEY_MINUS,
    "equal": KEY_EQUAL,
    "=": KEY_EQUAL,
    "backspace": KEY_BACKSPACE,
    "bs": KEY_BACKSPACE,
    "tab": KEY_TAB,
    "q": KEY_Q,
    "w": KEY_W,
    "e": KEY_E,
    "r": KEY_R,
    "t": KEY_T,
    "y": KEY_Y,
    "u": KEY_U,
    "i": KEY_I,
    "o": KEY_O,
    "p": KEY_P,
    "leftbrace": KEY_LEFTBRACE,
    "[": KEY_LEFTBRACE,
    "rightbrace": KEY_RIGHTBRACE,
    "]": KEY_RIGHTBRACE,
    "enter": KEY_ENTER,
    "return": KEY_ENTER,
    "kp_enter": KEY_ENTER,
    "ctrl": KEY_LEFTCTRL,
    "control": KEY_LEFTCTRL,
    "lctrl": KEY_LEFTCTRL,
    "leftctrl": KEY_LEFTCTRL,
    "control_l": KEY_LEFTCTRL,
    "ctrl_l": KEY_LEFTCTRL,
    "rctrl": KEY_RIGHTCTRL,
    "rightctrl": KEY_RIGHTCTRL,
    "control_r": KEY_RIGHTCTRL,
    "ctrl_r": KEY_RIGHTCTRL,
    "a": KEY_A,
    "s": KEY_S,
    "d": KEY_D,
    "f": KEY_F,
    "g": KEY_G,
    "h": KEY_H,
    "j": KEY_J,
    "k": KEY_K,
    "l": KEY_L,
    "semicolon": KEY_SEMICOLON,
    ";": KEY_SEMICOLON,
    "apostrophe": KEY_APOSTROPHE,
    "'": KEY_APOSTROPHE,
    "grave": KEY_GRAVE,
    "`": KEY_GRAVE,
    "shift": KEY_LEFTSHIFT,
    "lshift": KEY_LEFTSHIFT,
    "leftshift": KEY_LEFTSHIFT,
    "shift_l": KEY_LEFTSHIFT,
    "rshift": KEY_RIGHTSHIFT,
    "rightshift": KEY_RIGHTSHIFT,
    "shift_r": KEY_RIGHTSHIFT,
    "backslash": KEY_BACKSLASH,
    "\\": KEY_BACKSLASH,
    "z": KEY_Z,
    "x": KEY_X,
    "c": KEY_C,
    "v": KEY_V,
    "b": KEY_B,
    "n": KEY_N,
    "m": KEY_M,
    "comma": KEY_COMMA,
    ",": KEY_COMMA,
    "dot": KEY_DOT,
    "period": KEY_DOT,
    ".": KEY_DOT,
    "slash": KEY_SLASH,
    "/": KEY_SLASH,
    "alt": KEY_LEFTALT,
    "lalt": KEY_LEFTALT,
    "leftalt": KEY_LEFTALT,
    "alt_l": KEY_LEFTALT,
    "ralt": KEY_RIGHTALT,
    "rightalt": KEY_RIGHTALT,
    "alt_r": KEY_RIGHTALT,
    "altgr": KEY_RIGHTALT,
    "iso_level3_shift": KEY_RIGHTALT,
    "space": KEY_SPACE,
    "kp_space": KEY_SPACE,
    " ": KEY_SPACE,
    "capslock": KEY_CAPSLOCK,
    "caps_lock": KEY_CAPSLOCK,
    "caps": KEY_CAPSLOCK,
    "f1": KEY_F1,
    "f2": KEY_F2,
    "f3": KEY_F3,
    "f4": KEY_F4,
    "f5": KEY_F5,
    "f6": KEY_F6,
    "f7": KEY_F7,
    "f8": KEY_F8,
    "f9": KEY_F9,
    "f10": KEY_F10,
    "f11": KEY_F11,
    "f12": KEY_F12,
    "numlock": KEY_NUMLOCK,
    "num_lock": KEY_NUMLOCK,
    "scrolllock": KEY_SCROLLLOCK,
    "scroll_lock": KEY_SCROLLLOCK,
    "print": KEY_SYSRQ,
    "printscreen": KEY_SYSRQ,
    "sys_req": KEY_SYSRQ,
    "sysrq": KEY_SYSRQ,
    "home": KEY_HOME,
    "up": KEY_UP,
    "pageup": KEY_PAGEUP,
    "page_up": KEY_PAGEUP,
    "pgup": KEY_PAGEUP,
    "prior": KEY_PAGEUP,
    "left": KEY_LEFT,
    "right": KEY_RIGHT,
    "end": KEY_END,
    "down": KEY_DOWN,
    "pagedown": KEY_PAGEDOWN,
    "page_down": KEY_PAGEDOWN,
    "pgdn": KEY_PAGEDOWN,
    "next": KEY_PAGEDOWN,
    "insert": KEY_INSERT,
    "ins": KEY_INSERT,
    "delete": KEY_DELETE,
    "del": KEY_DELETE,
    "pause": KEY_PAUSE,
    "super": KEY_LEFTMETA,
    "super_l": KEY_LEFTMETA,
    "meta": KEY_LEFTMETA,
    "meta_l": KEY_LEFTMETA,
    "win": KEY_LEFTMETA,
    "cmd": KEY_LEFTMETA,
    "lsuper": KEY_LEFTMETA,
    "rsuper": KEY_RIGHTMETA,
    "super_r": KEY_RIGHTMETA,
    "meta_r": KEY_RIGHTMETA,
    "menu": KEY_COMPOSE,
    "compose": KEY_COMPOSE,
    "iso_left_tab": KEY_TAB,
    "kp_tab": KEY_TAB,
    "bracketleft": KEY_LEFTBRACE,
    "bracketright": KEY_RIGHTBRACE,
}

# ASCII 문자 → (키코드, shift 필요 여부) 매핑 (US QWERTY 기준)
ASCII_CHAR_MAP: dict[str, tuple[int, bool]] = {
    "a": (KEY_A, False), "b": (KEY_B, False), "c": (KEY_C, False),
    "d": (KEY_D, False), "e": (KEY_E, False), "f": (KEY_F, False),
    "g": (KEY_G, False), "h": (KEY_H, False), "i": (KEY_I, False),
    "j": (KEY_J, False), "k": (KEY_K, False), "l": (KEY_L, False),
    "m": (KEY_M, False), "n": (KEY_N, False), "o": (KEY_O, False),
    "p": (KEY_P, False), "q": (KEY_Q, False), "r": (KEY_R, False),
    "s": (KEY_S, False), "t": (KEY_T, False), "u": (KEY_U, False),
    "v": (KEY_V, False), "w": (KEY_W, False), "x": (KEY_X, False),
    "y": (KEY_Y, False), "z": (KEY_Z, False),
    "A": (KEY_A, True),  "B": (KEY_B, True),  "C": (KEY_C, True),
    "D": (KEY_D, True),  "E": (KEY_E, True),  "F": (KEY_F, True),
    "G": (KEY_G, True),  "H": (KEY_H, True),  "I": (KEY_I, True),
    "J": (KEY_J, True),  "K": (KEY_K, True),  "L": (KEY_L, True),
    "M": (KEY_M, True),  "N": (KEY_N, True),  "O": (KEY_O, True),
    "P": (KEY_P, True),  "Q": (KEY_Q, True),  "R": (KEY_R, True),
    "S": (KEY_S, True),  "T": (KEY_T, True),  "U": (KEY_U, True),
    "V": (KEY_V, True),  "W": (KEY_W, True),  "X": (KEY_X, True),
    "Y": (KEY_Y, True),  "Z": (KEY_Z, True),
    "1": (KEY_1, False), "2": (KEY_2, False), "3": (KEY_3, False),
    "4": (KEY_4, False), "5": (KEY_5, False), "6": (KEY_6, False),
    "7": (KEY_7, False), "8": (KEY_8, False), "9": (KEY_9, False),
    "0": (KEY_0, False),
    "!": (KEY_1, True),  "@": (KEY_2, True),  "#": (KEY_3, True),
    "$": (KEY_4, True),  "%": (KEY_5, True),  "^": (KEY_6, True),
    "&": (KEY_7, True),  "*": (KEY_8, True),  "(": (KEY_9, True),
    ")": (KEY_0, True),
    "-": (KEY_MINUS, False),      "_": (KEY_MINUS, True),
    "=": (KEY_EQUAL, False),      "+": (KEY_EQUAL, True),
    "[": (KEY_LEFTBRACE, False),  "{": (KEY_LEFTBRACE, True),
    "]": (KEY_RIGHTBRACE, False), "}": (KEY_RIGHTBRACE, True),
    "\\": (KEY_BACKSLASH, False), "|": (KEY_BACKSLASH, True),
    ";": (KEY_SEMICOLON, False),  ":": (KEY_SEMICOLON, True),
    "'": (KEY_APOSTROPHE, False), '"': (KEY_APOSTROPHE, True),
    "`": (KEY_GRAVE, False),      "~": (KEY_GRAVE, True),
    ",": (KEY_COMMA, False),      "<": (KEY_COMMA, True),
    ".": (KEY_DOT, False),        ">": (KEY_DOT, True),
    "/": (KEY_SLASH, False),      "?": (KEY_SLASH, True),
    " ": (KEY_SPACE, False),
    "\t": (KEY_TAB, False),
    "\n": (KEY_ENTER, False),
}

# struct input_event (64-bit Linux): tv_sec(q), tv_usec(q), type(H), code(H), value(i)
_INPUT_EVENT_FMT = "qqHHi"


def _cleanup_ref(ref: weakref.ReferenceType[UInputController]) -> None:
    ctrl = ref()
    if ctrl is not None:
        ctrl.close()


class UInputController:
    """커널 /dev/uinput 가상 절대좌표 포인터 + 키보드 컨트롤러.

    데몬 기동 시 1회 장치를 생성해 상주하며, 모든 눌린 키/버튼을 추적하여
    예외·종료 시 stuck key/button을 원천 차단합니다.
    """

    coord_space: str = "screen_logical"

    def __init__(
        self,
        uinput_path: str = "/dev/uinput",
        abs_max: int = 65535,
        screen_bounds: ScreenBounds | None = None,
        init_delay_sec: float = 0.25,
    ) -> None:
        self._uinput_path = uinput_path
        self._abs_max = int(abs_max)
        self._bounds = screen_bounds or get_screen_bounds()
        self._lock = threading.RLock()
        self._fd: int | None = None
        self._pressed_keys: set[int] = set()
        self._closed = False
        self._cursor_pos: tuple[int, int] = (
            self._bounds.min_x + self._bounds.width // 2,
            self._bounds.min_y + self._bounds.height // 2,
        )

        self._create_device(init_delay_sec=init_delay_sec)
        atexit.register(_cleanup_ref, weakref.ref(self))

    @property
    def cursor_pos(self) -> tuple[int, int]:
        return self._cursor_pos

    @property
    def screen_bounds(self) -> ScreenBounds:
        return self._bounds

    def update_screen_bounds(self, screen_bounds: ScreenBounds) -> None:
        with self._lock:
            self._bounds = screen_bounds

    def _create_device(self, init_delay_sec: float = 0.25) -> None:
        fd = os.open(self._uinput_path, os.O_WRONLY | os.O_NONBLOCK)
        try:
            # 이벤트 타입 활성화
            for ev_type in (EV_SYN, EV_KEY, EV_REL, EV_ABS):
                fcntl.ioctl(fd, UI_SET_EVBIT, ev_type)

            # 절대좌표 직접 포인터 속성 (INPUT_PROP_DIRECT, BTN_TOUCH 제외)
            fcntl.ioctl(fd, UI_SET_PROPBIT, INPUT_PROP_DIRECT)

            # 마우스 버튼 활성화
            for btn in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE, BTN_SIDE, BTN_EXTRA):
                fcntl.ioctl(fd, UI_SET_KEYBIT, btn)

            # 표준 키보드 키코드(1..248) 전체 활성화
            for keycode in range(1, 249):
                fcntl.ioctl(fd, UI_SET_KEYBIT, keycode)

            # 휠 이벤트 활성화
            fcntl.ioctl(fd, UI_SET_RELBIT, REL_WHEEL)
            fcntl.ioctl(fd, UI_SET_RELBIT, REL_HWHEEL)

            # 절대좌표 축(ABS_X, ABS_Y) 설정 (0..abs_max)
            for axis in (ABS_X, ABS_Y):
                fcntl.ioctl(fd, UI_SET_ABSBIT, axis)
                abs_setup = struct.pack(
                    "Hxxiiiiii",
                    axis,
                    0,              # value
                    0,              # minimum
                    self._abs_max,  # maximum
                    0,              # fuzz
                    0,              # flat
                    0,              # resolution
                )
                fcntl.ioctl(fd, UI_ABS_SETUP, abs_setup)

            # 장치 메타데이터 설정 (UI_DEV_SETUP)
            dev_name = b"FloatingUI Virtual Input"
            uinput_setup = struct.pack(
                "HHHH80sI",
                BUS_VIRTUAL,  # bustype
                0x1234,       # vendor
                0x5678,       # product
                1,            # version
                dev_name,     # name[80]
                0,            # ff_effects_max
            )
            fcntl.ioctl(fd, UI_DEV_SETUP, uinput_setup)
            fcntl.ioctl(fd, UI_DEV_CREATE)
        except Exception:
            os.close(fd)
            raise

        self._fd = fd
        if init_delay_sec > 0:
            time.sleep(init_delay_sec)
        logger.info(
            "uinput 가상 입력 장치 생성 완료 (path=%s, abs_max=%d)",
            self._uinput_path,
            self._abs_max,
        )

    def _ensure_open(self) -> int:
        if self._closed or self._fd is None:
            raise RuntimeError("UInputController가 이미 종료되었습니다.")
        return self._fd

    def _emit_raw(self, ev_type: int, code: int, value: int) -> None:
        fd = self._ensure_open()
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        buf = struct.pack(_INPUT_EVENT_FMT, sec, usec, ev_type, code, int(value))
        os.write(fd, buf)

    def _syn(self) -> None:
        self._emit_raw(EV_SYN, SYN_REPORT, 0)

    def _key_event(self, code: int, pressed: bool, sync: bool = True) -> None:
        self._emit_raw(EV_KEY, code, 1 if pressed else 0)
        if pressed:
            self._pressed_keys.add(code)
        else:
            self._pressed_keys.discard(code)
        if sync:
            self._syn()

    def map_to_abs(self, x: int, y: int) -> tuple[int, int]:
        """논리 화면 좌표를 uinput 절대좌표 [0, abs_max]로 변환."""
        b = self._bounds
        w_denom = max(1, b.width - 1)
        h_denom = max(1, b.height - 1)
        nx = max(0, min(self._abs_max, round((x - b.min_x) * self._abs_max / w_denom)))
        ny = max(0, min(self._abs_max, round((y - b.min_y) * self._abs_max / h_denom)))
        return nx, ny

    def move_abs(self, x: int, y: int) -> tuple[int, int]:
        """마우스 커서를 논리 좌표 (x, y)로 즉시 이동."""
        with self._lock:
            ax, ay = self.map_to_abs(int(x), int(y))
            self._emit_raw(EV_ABS, ABS_X, ax)
            self._emit_raw(EV_ABS, ABS_Y, ay)
            self._syn()
            self._cursor_pos = (int(x), int(y))
            return self._cursor_pos

    def _resolve_button(self, button: str) -> int:
        key = button.strip().lower()
        if key not in MOUSE_BUTTONS:
            raise ValueError(f"지원하지 않는 마우스 버튼입니다: {button!r}")
        return MOUSE_BUTTONS[key]

    def _resolve_key(self, key_name: str) -> int:
        norm = key_name.strip().lower()
        if norm in KEY_NAME_MAP:
            return KEY_NAME_MAP[norm]
        raise ValueError(f"지원하지 않는 키 이름입니다: {key_name!r}")

    def mouse_down(self, button: str = "left") -> None:
        with self._lock:
            btn = self._resolve_button(button)
            self._key_event(btn, True, sync=True)

    def mouse_up(self, button: str = "left") -> None:
        with self._lock:
            btn = self._resolve_button(button)
            self._key_event(btn, False, sync=True)

    def click(
        self,
        button: str = "left",
        count: int = 1,
        modifiers: list[str] | None = None,
        hold_ms: int = 25,
        interval_ms: int = 55,
    ) -> None:
        """현재 위치에서 마우스 클릭(단일/더블/다중, 선택적 modifier 포함)을 수행."""
        if count < 1:
            raise ValueError("count는 1 이상이어야 합니다.")

        btn = self._resolve_button(button)
        mod_codes = [self._resolve_key(m) for m in (modifiers or [])]

        with self._lock:
            pressed_mods: list[int] = []
            try:
                for mc in mod_codes:
                    self._key_event(mc, True, sync=True)
                    pressed_mods.append(mc)
                if pressed_mods:
                    time.sleep(0.015)

                for i in range(count):
                    self._key_event(btn, True, sync=True)
                    time.sleep(max(0.005, hold_ms / 1000.0))
                    self._key_event(btn, False, sync=True)
                    if i + 1 < count:
                        time.sleep(max(0.01, interval_ms / 1000.0))
            finally:
                if btn in self._pressed_keys:
                    self._key_event(btn, False, sync=True)
                for mc in reversed(pressed_mods):
                    self._key_event(mc, False, sync=True)

    def scroll(self, dx: int = 0, dy: int = 0) -> None:
        """마우스 휠 스크롤 수행 (dy > 0: 위로, dy < 0: 아래로, dx > 0: 오른쪽)."""
        with self._lock:
            emitted = False
            if dy:
                self._emit_raw(EV_REL, REL_WHEEL, int(dy))
                emitted = True
            if dx:
                self._emit_raw(EV_REL, REL_HWHEEL, int(dx))
                emitted = True
            if emitted:
                self._syn()

    def _parse_keys(self, keys: list[str] | str) -> list[int]:
        if isinstance(keys, str):
            parts = [p.strip() for p in keys.split("+") if p.strip()]
            if not parts and keys == "+":
                parts = ["+"]
        else:
            parts = []
            for item in keys:
                if "+" in item and len(item) > 1:
                    parts.extend(p.strip() for p in item.split("+") if p.strip())
                else:
                    parts.append(item.strip())
        if not parts:
            raise ValueError("keys가 비어 있습니다.")
        return [self._resolve_key(p) for p in parts]

    def press_key(self, keys: list[str] | str, hold_ms: int = 50) -> None:
        """단일 키 또는 조합 단축키(예: 'ctrl+c' 또는 ['ctrl', 'shift', 'p']) 입력."""
        codes = self._parse_keys(keys)
        with self._lock:
            pressed: list[int] = []
            try:
                for c in codes:
                    self._key_event(c, True, sync=True)
                    pressed.append(c)
                    if len(codes) > 1:
                        time.sleep(0.008)
                time.sleep(max(0.005, hold_ms / 1000.0))
            finally:
                for c in reversed(pressed):
                    self._key_event(c, False, sync=True)

    def _type_ascii_char(self, ch: str, hold_sec: float) -> None:
        code, need_shift = ASCII_CHAR_MAP[ch]
        try:
            if need_shift:
                self._key_event(KEY_LEFTSHIFT, True, sync=True)
                time.sleep(0.004)
            self._key_event(code, True, sync=True)
            time.sleep(hold_sec)
            self._key_event(code, False, sync=True)
        finally:
            if need_shift and KEY_LEFTSHIFT in self._pressed_keys:
                self._key_event(KEY_LEFTSHIFT, False, sync=True)

    def _type_unicode_ibus(self, ch: str) -> None:
        """비-ASCII 문자(한글/이모지 등)를 IBus Ctrl+Shift+U + hex + Enter로 입력."""
        hex_str = format(ord(ch), "x")
        # Ctrl+Shift+U 시작
        self.press_key(["ctrl", "shift", "u"], hold_ms=25)
        time.sleep(0.025)
        # 16진수 코드포인트 입력
        for hch in hex_str:
            self._type_ascii_char(hch, hold_sec=0.008)
            time.sleep(0.008)
        # Enter로 확정
        self.press_key("enter", hold_ms=20)
        time.sleep(0.025)

    @staticmethod
    def _is_non_latin_ime_active() -> bool:
        """현재 IBus 입력기가 한글/CJK 등 비라틴 조합형 IME인지 판별."""
        if not shutil.which("ibus"):
            return False
        try:
            res = subprocess.run(
                ["ibus", "engine"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=0.4,
            )
            if res.returncode != 0:
                return False
            engine = res.stdout.decode("utf-8", errors="ignore").strip().lower()
            if not engine:
                return False
            # 순수 영문/라틴 xkb 레이아웃이 아닌 경우(예: hangul, mozc, libpinyin 등)
            return not engine.startswith("xkb:")
        except Exception:
            return False

    @staticmethod
    def _clipboard_get() -> bytes | None:
        if not shutil.which("xclip"):
            return None
        try:
            res = subprocess.run(
                ["xclip", "-selection", "clipboard", "-o"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            )
            return res.stdout if res.returncode == 0 else None
        except Exception:
            return None

    @staticmethod
    def _clipboard_set(data: bytes) -> bool:
        if not shutil.which("xclip"):
            return False
        try:
            # xclip -i는 백그라운드 데몬을 포크하므로 stdout/stderr를 반드시 DEVNULL로 격리
            subprocess.run(
                ["xclip", "-selection", "clipboard", "-i"],
                input=data,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
                check=True,
            )
            return True
        except Exception:
            return False

    def _type_via_clipboard(self, text: str) -> bool:
        """클립보드 백업 → UTF-8 복사 → Ctrl+V 붙여넣기 → 원복 (IME 간섭 완전 우회)."""
        if not shutil.which("xclip"):
            return False
        backup = self._clipboard_get()
        try:
            # 개행/탭은 실제 키로 전달하고 일반 텍스트 세그먼트만 붙여넣기
            buf: list[str] = []

            def flush_buf() -> bool:
                if not buf:
                    return True
                seg = "".join(buf)
                buf.clear()
                if not self._clipboard_set(seg.encode("utf-8")):
                    return False
                time.sleep(0.025)
                self.press_key(["ctrl", "v"], hold_ms=30)
                time.sleep(0.075)
                return True

            for ch in text:
                if ch == "\r":
                    continue
                if ch == "\n":
                    if not flush_buf():
                        return False
                    self.press_key("enter", hold_ms=25)
                    time.sleep(0.02)
                elif ch == "\t":
                    if not flush_buf():
                        return False
                    self.press_key("tab", hold_ms=25)
                    time.sleep(0.02)
                else:
                    buf.append(ch)
            return flush_buf()
        finally:
            if backup is not None:
                self._clipboard_set(backup)

    def type_text(
        self,
        text: str,
        interval_ms: int = 15,
        submit: bool = False,
    ) -> None:
        """텍스트 입력.

        비-ASCII(한글 등) 문자 포함 또는 한글/CJK IME 활성 중 영문 포함 시
        클립보드 백업/원복 기반 Ctrl+V 붙여넣기로 IME 오변환을 원천 우회하며,
        xclip 미사용 환경에서는 직접 키코드 + IBus 유니코드 입력으로 폴백합니다.
        """
        delay = max(0.002, interval_ms / 1000.0)
        hold_sec = min(0.012, delay * 0.5)
        with self._lock:
            has_non_ascii = any(ord(ch) > 127 for ch in text)
            has_alpha = any(ch.isalpha() for ch in text)
            use_clipboard = has_non_ascii or (
                has_alpha and self._is_non_latin_ime_active()
            )

            pasted = False
            if use_clipboard and text:
                pasted = self._type_via_clipboard(text)

            if not pasted:
                for ch in text:
                    if ch == "\r":
                        continue
                    if ch in ASCII_CHAR_MAP:
                        self._type_ascii_char(ch, hold_sec=hold_sec)
                    else:
                        self._type_unicode_ibus(ch)
                    time.sleep(delay)

            if submit:
                self.press_key("enter", hold_ms=30)

    def release_all(self) -> None:
        """현재 눌려 있는 모든 키와 마우스 버튼을 강제 해제(Stuck Key/Button 방지)."""
        with self._lock:
            if self._closed or self._fd is None:
                self._pressed_keys.clear()
                return
            if not self._pressed_keys:
                return
            for code in list(self._pressed_keys):
                try:
                    self._emit_raw(EV_KEY, code, 0)
                except OSError:
                    pass
            try:
                self._syn()
            except OSError:
                pass
            self._pressed_keys.clear()

    def close(self) -> None:
        """모든 입력 해제 후 커널 가상 장치를 파괴하고 파일 디스크립터를 닫습니다."""
        with self._lock:
            if self._closed:
                return
            try:
                self.release_all()
            except Exception:
                pass
            fd = self._fd
            self._fd = None
            self._closed = True
            if fd is not None:
                try:
                    fcntl.ioctl(fd, UI_DEV_DESTROY)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
            logger.info("uinput 가상 입력 장치 종료 완료")

    def __enter__(self) -> UInputController:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
