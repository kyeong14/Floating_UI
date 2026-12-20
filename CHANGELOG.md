# Changelog / 업데이트 이력

All notable changes to **Floating_UI** are documented in this file.  
**Floating_UI** 프로젝트의 주요 기능 추가, 성능 최적화 및 버그 수정 이력을 기록합니다.

---

## [0.3.2] — 2026-12-21

### 한국어 (Korean)
- **`show_grid` 원본 논리/로컬 좌표 표기** (`capture_pipewire.py`, `portal_window_session.py`): 다운스케일된 이미지(예: 1280×720)에서도 눈금 숫자를 실제 `click(x, y)` 좌표(`coord_space` 기준 200~1800 / 200~1000)로 표시해 AI 클릭 정확도 향상.
- **빈 오버레이 시 캡처 숨김/대기 생략** (`overlay/manager.py`, `daemon.py`): 커서·주석·영역 테두리·비상 배너가 모두 숨겨진 뒤 80ms 이상 경과한 유휴 상태에서는 `include_overlay=False` 캡처 시 불필요한 숨김·프레임 대기 생략(잔상 방어 포함, 평균 `54.1 ms` / 최소 `46.2 ms`).
- **읽기 전용 환경 진단 스크립트 추가** (`scripts/setup_linux.sh`): 디스플레이·Python/GTK3/GStreamer/PipeWire/xclip·`/dev/uinput`·`evdev`·CLI 설치 상태를 시스템 변경 없이 1회 점검.

### English
- **Logical/Local Coordinate `show_grid` Labels** (`capture_pipewire.py`, `portal_window_session.py`): Grid labels now match actual `click(x, y)` coordinates in the active `coord_space` even on downscaled images.
- **Fast-Path Capture When Overlay Is Empty** (`overlay/manager.py`, `daemon.py`): Skips unnecessary overlay hide/wait cycles during `include_overlay=False` captures when all overlay elements have been hidden for ≥ 80ms (`54.1 ms` avg / `46.2 ms` min).
- **Read-Only Environment Check Script** (`scripts/setup_linux.sh`): Non-destructive diagnostic script checking Wayland/XWayland, GTK3/PipeWire/xclip, `/dev/uinput`, `evdev`, and CLI entrypoints.

---

## [0.3.1] — 2026-12-21

### 한국어 (Korean)
- **유휴(`idle`) 시 AI 마우스 포인터 자동 숨김 (`overlay.auto_hide_cursor_ms: 2000`)**: 데몬 기동 직후 및 마지막 AI 액션 후 2초 동안 무동작 시 `CursorWindow`가 자동으로 사라지고 애니메이션을 정지합니다(`0` 설정 시 비활성화). 새 AI 액션이 시작되면 즉시 표시됩니다.

### English
- **Auto-Hide AI Cursor When Idle (`overlay.auto_hide_cursor_ms: 2000`)**: Starts hidden on daemon boot and automatically hides `CursorWindow` (stopping animations, 0% CPU) after 2 seconds of inactivity (`0` to disable), waking immediately on the next AI action.

---

## [0.3.0] — 2026-12-19

### 한국어 (Korean)
#### 신규 기능 (Added)
- **3중 화면 공유 스코프 (`monitor` / `window` / `region`)**:
  - **`window` 모드 (OS 컴포지터 레벨 창 격리)**: `org.freedesktop.portal.RemoteDesktop` v2 + `ScreenCast` v5 (`types=2: WINDOW`) 결합 세션([portal_window_session.py](src/floating_ui/portal_window_session.py)) 및 `PortalRemoteDesktopInput` 구현. GNOME 네이티브 창 선택 UI 다이얼로그를 통해 사용자가 공유할 창을 직접 선택하며, 창 이동·리사이즈 시 Mutter 내부 좌표 변환 및 GStreamer `pad caps` 감지로 자동 동기화됩니다.
  - **`region` 모드 (영역 화이트리스트 격리 + 풀 오버레이)**: 기존 `MONITOR` 스트림에서 `allowed_region` 강제 크롭 + `SafetyGuard` 영역 외 클릭 즉시 차단(`OUT_OF_ALLOWED_REGION`) + 점선 시안 경계 프레임(`🔒 공유 영역`) 및 영역 내부 주석 클리핑.
- **신규 MCP 도구 `set_share_scope` (총 12개 도구)**: `set_share_scope(mode="monitor"|"window"|"region", region?, reselect=false)` 및 `get_screen_info()`/`capture_screen()` 응답에 `share_mode`, `coord_space`, `window_size`, `bounds_version`, `session_state` 추가.
- **공유 스코프 전환 CLI (`floating-ui-scope`)**: [cli_scope.py](src/floating_ui/cli_scope.py) 추가 (`--window`, `--reselect`, `--region X,Y,W,H`, `--monitor`, `--status`).
- **`InputBackend` 공통 프로토콜 추상화**: [input_base.py](src/floating_ui/input_base.py) 분리 (`UInputController`와 `PortalRemoteDesktopInput` 통합).
- **3모드 투명 오버레이 UI**: `window` 모드 상단 미니 상태 필(`🔒 창 공유`) + 토스트 콜아웃 폴백, `region` 모드 점선 경계·클리핑, 모든 모드에서 `ESC×2` 비상 배너 최우선 유지.

#### 버그 수정 (Fixed)
- GNOME 50 / `xdg-desktop-portal` 1.21.1에서 `RemoteDesktop` 결합 세션의 `ScreenCast.SelectSources`에 `persist_mode` 전달 시 `InvalidArgument` 오류가 발생하던 문제 해결(`persist_mode`는 `RemoteDesktop.SelectDevices`에만 유지).
- `region` 모드 전환 직후 중심 좌표 클릭 시 물리 `uinput` 커서 이동이 생략되던 동기화 누락 수정.

#### 실환경 검증 (Verified)
- 실제 `floating-ui-mcp` (`stdio` JSON-RPC 2.0, `stdout` 오염 0건) 직접 구동으로 GNOME 창 선택 UI(`xdg-desktop-portal-gnome`) 표시 확인, `region` 모드 단일 창 격리(타겟 초록 창 97.93% / 비공개 마젠타 창 0.0% 0px, 클릭 오차 `0.0px`, 영역 외 +1px `OUT_OF_ALLOWED_REGION` 차단) 실증 완료.

### English
#### Added
- **3-Mode Share Scope (`monitor` / `window` / `region`)**:
  - **`window` mode (OS compositor-level window isolation)**: Combined `RemoteDesktop v2` + `ScreenCast v5 (WINDOW)` session (`portal_window_session.py`) with `PortalRemoteDesktopInput` (`NotifyPointerMotionAbsolute` window-local coordinates), GNOME native window picker dialog, live `pad caps` resize tracking, and non-spamming `window_closed` handling.
  - **`region` mode (region whitelist + full overlay)**: Forced `allowed_region` capture cropping, `SafetyGuard` `OUT_OF_ALLOWED_REGION` enforcement, dashed cyan border (`🔒 공유 영역`), and overlay clipping.
- **New MCP Tool `set_share_scope` (12 tools total)** & **`floating-ui-scope` CLI** (`cli_scope.py`).
- **`InputBackend` Abstraction** (`input_base.py`) unifying `UInputController` and `PortalRemoteDesktopInput`.

#### Fixed
- Removed unsupported `persist_mode` from `ScreenCast.SelectSources` inside combined `RemoteDesktop` sessions on GNOME 50 (`xdg-desktop-portal 1.21.1`).
- Synchronized physical `uinput` cursor immediately on `region`/`monitor` scope switches and guaranteed coordinate alignment on center clicks.

---

## [0.2.0] — 2026-12-18

### 한국어 / English
- **반응 속도 최적화 (Latency Optimization)**:
  - `capture_pipewire.py`: `_on_new_sample` Zero-Copy(`Gst.Sample` 온디맨드 매핑), `bilinear` 리사이즈, WebP `method=1`, `prev_seq` 숨김 전 측정 순서 교정 → 전체 캡처 **114.8 ms → 60.0 ms (min 39.3 ms)**, ROI 캡처 **~27–42 ms**.
  - `ipc.py`: `IPCClient` 영구 keep-alive UDS 소켓 재사용 → `ping` **0.140 ms → 0.077 ms (min 0.048 ms)**.
  - `daemon.py`: 거리 비례 커서 이동 → 300px 이동 **169.9 ms → 44.3 ms (min 25.0 ms, 3.8×)**.
  - `mcp_server.py`: 배치 실행 도구 **`run_actions`** 추가(연속 액션 + 선택적 `capture_after` 1회 호출).
  - `GLibUnix.signal_add` 전환으로 데몬 기동 경고 0건 달성 및 E2E 테스트 경로 환경변수화.
- **PipeWire 세션 종료 자동 재연결**: `appsink eos` / `Gst.Bus EOS·ERROR` / Portal `Session.Closed` 3중 감지 및 `restore_token` 기반 무팝업 지수 백오프 자동 재연결 추가.

---

## [0.1.0] — 2026-12-18

### 한국어 / English
- 초기 릴리스: 2-Process 아키텍처(`floating-ui-daemon` + `floating-ui-mcp`), GTK3/Cairo/XShape 완전 Click-Through 듀얼 윈도우 오버레이(AI 커서 + 온디맨드 한글/영문 주석·하이라이트·화살표·스포트라이트), `/dev/uinput` 절대좌표 입력(한글 IME `xclip` 지원), PipeWire `ScreenCast` v5 토큰 최적화 캡처(-89.6% WebP / -97.2% ROI / -99.87% diff), 하이브리드 `ESC×2` 긴급 중단(`evdev` + `XInput2`).
