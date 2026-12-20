#!/usr/bin/env bash
# Floating_UI Linux 환경 진단 스크립트 (100% 읽기 전용 / Check-only — 시스템 변경 없음)

set -u

PASS=0
WARN=0
FAIL=0

ok()   { echo "  [OK]   $1"; PASS=$((PASS + 1)); }
warn() { echo "  [WARN] $1"; WARN=$((WARN + 1)); }
fail() { echo "  [FAIL] $1"; FAIL=$((FAIL + 1)); }

echo "=== Floating_UI Linux Environment Check (Read-Only) ==="
echo ""

echo "1. 세션 & 디스플레이"
if [ -n "${WAYLAND_DISPLAY:-}" ]; then
  ok "WAYLAND_DISPLAY=${WAYLAND_DISPLAY} (XDG_SESSION_TYPE=${XDG_SESSION_TYPE:-unknown})"
else
  warn "WAYLAND_DISPLAY 미설정 (Wayland 세션이 아닐 수 있음)"
fi
if [ -n "${DISPLAY:-}" ]; then
  ok "DISPLAY=${DISPLAY} (XWayland/X11 활성)"
else
  fail "DISPLAY 미설정 — 투명 오버레이(GDK_BACKEND=x11) 실행에 XWayland가 필요합니다"
fi

echo ""
echo "2. Python & 핵심 라이브러리"
if command -v python3 >/dev/null 2>&1; then
  PY_VER=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')
  ok "python3 ${PY_VER}"
else
  fail "python3 미설치"
fi

check_py() {
  local label="$1"
  local expr="$2"
  local fix="$3"
  if python3 -c "$expr" >/dev/null 2>&1; then
    ok "$label"
  else
    fail "$label 누락 → $fix"
  fi
}

check_py "PyGObject GTK 3.0" "import gi; gi.require_version('Gtk','3.0'); from gi.repository import Gtk" "sudo apt install python3-gi gir1.2-gtk-3.0"
check_py "GStreamer 1.0 + pipewiresrc" "import gi; gi.require_version('Gst','1.0'); from gi.repository import Gst; Gst.init(None); assert Gst.ElementFactory.find('pipewiresrc')" "sudo apt install gir1.2-gst-plugins-base-1.0 gstreamer1.0-pipewire"
check_py "pycairo + Pillow + PyYAML + Pydantic" "import cairo, PIL, yaml, pydantic" "sudo apt install python3-cairo python3-pil python3-yaml python3-pydantic"
check_py "mcp SDK" "import mcp" "pip install mcp"

if command -v xclip >/dev/null 2>&1; then
  ok "xclip 설치됨 (한글 IME 환경 type_text 안전 지원)"
else
  warn "xclip 미설치 (한글 IME 활성 환경 권장) → sudo apt install xclip"
fi

echo ""
echo "3. 입력 권한 (/dev/uinput & ESC×2 evdev)"
if [ -r /dev/uinput ] && [ -w /dev/uinput ]; then
  ok "/dev/uinput 읽기/쓰기 권한 정상"
else
  fail "/dev/uinput 권한 부족 → sudo usermod -aG input \"\$USER\" 또는 udev 규칙 설정 필요"
fi

EVDEV_OK=0
for dev in /dev/input/event*; do
  if [ -r "$dev" ]; then
    EVDEV_OK=1
    break
  fi
done
if [ "$EVDEV_OK" -eq 1 ]; then
  ok "/dev/input/event* 읽기 가능 (Wayland/XWayland 100% 전역 ESC×2 evdev 활성)"
else
  warn "/dev/input/event* 읽기 불가 (XWayland 전용 xinput2로 폴백)"
  echo "         즉시 적용: sudo setfacl -m u:\$USER:r /dev/input/event* && pkill -TERM -f floating_ui.daemon"
  echo "         영구 적용: sudo usermod -aG input \"\$USER\" (재로그인 후 반영)"
fi

echo ""
echo "4. Floating_UI 패키지 & CLI 엔트리포인트"
for bin in floating-ui-daemon floating-ui-mcp floating-ui-scope floating-ui-stop; do
  if command -v "$bin" >/dev/null 2>&1 || [ -x "$HOME/.local/bin/$bin" ]; then
    ok "$bin 설치됨"
  else
    warn "$bin 미설치 → pip install --no-build-isolation --no-deps -e ."
  fi
done

echo ""
echo "=== 요약: PASS=${PASS}, WARN=${WARN}, FAIL=${FAIL} ==="
[ "$FAIL" -eq 0 ] && exit 0 || exit 1
