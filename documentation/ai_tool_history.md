# AI 작업 이력 (AI Tool History)

본 문서는 Rule B(Documentation & Memory) 및 Rule F(한국어 작성 의무)에 따라 `Floating_UI` 프로젝트의 주요 설계·구현·검증·감사 이력을 기록합니다.

---

## 2026-12-18 22:41 ~ 23:00 (KST) — Floating_UI 초기 구축, 실환경 E2E 검증 및 토큰 최적화 감사 완료

### 1. 수행 활동 (Activity)
1. **1단계: 실환경 프로브 및 전문가 회의 합의**
   - 대상 PC(Ubuntu 26.04.1 LTS, GNOME Shell 50.1 Mutter Wayland + XWayland, `HDMI-1 1920x1080@60Hz`, Python 3.14.4, `mcp 2.0.0`)의 실제 디스플레이·입력·캡처·오버레이 가능 경로를 실측 검증.
   - 2-Process 분리 아키텍처(`floating-ui-daemon` + `floating-ui-mcp`), `GDK_BACKEND=x11` GTK3 `POPUP` + `libXext` `XShapeCombineRectangles` 듀얼 윈도우 하이브리드 렌더링, `ScreenCast` v5 + `PipeWire`, `/dev/uinput` 직접 입력, 10개 MCP 도구, 3중 Kill Switch 및 토큰 최적화 전략에 전원 합의.
2. **2단계: 전체 시스템 구현**
   - 중앙 YAML 설정(`config/system_config.yaml`) 및 Pydantic 로더, `SafetyGuard`, Unix Domain Socket(`0600`, `SO_PEERCRED`) NDJSON IPC, 상주 데몬, MCP `stdio` 서버(10개 도구), `floating-ui-stop` CLI 구현.
   - 시스템 핵심 모듈(`display.py`, `input_uinput.py`, `capture_pipewire.py`) 및 투명 오버레이 서브시스템(`overlay/xshape.py`, `cursor_window.py`, `annotation_window.py`, `manager.py`) 구현.
   - 아키텍처 설계서 및 `README.md` 작성.
3. **3단계: 실환경 E2E 검증 및 결함 4건 수정·재검증 (PASS)**
   - 실제 GTK3 타겟 앱(`tests/e2e_target_app.py`)과 `tests/run_e2e_verification.py`로 MCP 경유 `/dev/uinput` 입력, 투명 오버레이 위 Click-Through 100% 수신(좌표 오차 `0.0px`), 안전장치·3중 Kill Switch·클린업 실환경 검증 완료.
   - 발견된 결함 4건 전원 수정 및 재검증 완료:
     1. `daemon.py` `capture_screen` 메인루프 블로킹 제거(논블로킹 `CAPTURE_NOT_READY` 0.3ms 반환) + `fcntl.flock` 단일 인스턴스 락 + `mcp_server.py` PID 생존 확인 + 비대화형 로그 2중 기록 제거.
     2. `input_uinput.py` X11/GTK 표준 키심볼(`Control_L`, `Alt_L`, `Super_L` 등) 별칭 매핑 추가.
     3. 한글 IME 활성 환경 `type_text` 오변환 해결(`xclip` 백업→붙여넣기→원복).
     4. `AnnotationWindow` `Gtk.Fixed` 콜아웃 `Gtk.Label` 1글자 세로 줄바꿈 결함 수정 및 스크린샷 시각 재검증.
4. **3단계: 토큰 효율성 실측 감사 및 개선 반영 (PASS)**
   - `tools/list` 4,821 B (~1,205 토큰), `stdout` 오염 0건, 기본 WebP 다운스케일 -89.6%, ROI 크롭 -97.2%, `skip_if_unchanged` -99.87% 절감 실측.
   - 개선 권고 3건(`daemon.py` ROI `max_width=None` 전달, `diff_mad_threshold` YAML 설정 주입, `_diff_cache` LRU 32 상한) 반영 및 재검증 완료.

### 2. 변경 사유 및 맥락 (Reason/Context)
- AI가 개발 중인 GUI 프로그램 화면을 직접 관찰하고, 평상시에는 초미니멀 AI 커서만 표시하다가 필요 시 최상위 투명 클릭 투과 오버레이로 시각적 안내를 제공하면서 실제 마우스·키보드 입력으로 디버깅할 수 있는 실환경 MCP 도구 구축.

### 3. 영향 파일 목록 (Affected Files)
- **패키지 / 설정 / 문서**:
  - `pyproject.toml`
  - `config/system_config.yaml`
  - `README.md`
  - `documentation/ai_tool_history.md`
  - `documentation/agent_reports/architecture_plan_2026-12-18.md`
  - `documentation/agent_reports/test_report_2026-12-18.md`
  - `documentation/agent_reports/token_report_2026-12-18.md`
- **코어 데몬 / MCP / 안전 / IPC / CLI**:
  - `src/floating_ui/__init__.py`
  - `src/floating_ui/config.py`
  - `src/floating_ui/safety.py`
  - `src/floating_ui/ipc.py`
  - `src/floating_ui/daemon.py`
  - `src/floating_ui/mcp_server.py`
  - `src/floating_ui/cli_stop.py`
- **시스템 / 입력 / 캡처**:
  - `src/floating_ui/display.py`
  - `src/floating_ui/input_uinput.py`
  - `src/floating_ui/capture_pipewire.py`
- **투명 오버레이 UI**:
  - `src/floating_ui/overlay/__init__.py`
  - `src/floating_ui/overlay/xshape.py`
  - `src/floating_ui/overlay/cursor_window.py`
  - `src/floating_ui/overlay/annotation_window.py`
  - `src/floating_ui/overlay/manager.py`
- **실환경 E2E 테스트**:
  - `tests/e2e_target_app.py`
  - `tests/run_e2e_verification.py`

## 2026-12-18 23:06:00 (KST) — MCP 패키지 설치 및 글로벌 Antigravity MCP 등록
- **수행 내역**: `floating-ui` 패키지를 편집 가능 모드(`pip3 install --user --break-system-packages --no-build-isolation --no-deps -e .`)로 설치해 `/home/rnd6/.local/bin/floating-ui-{mcp,daemon,stop}` 실행 진입점을 생성하고, Antigravity 글로벌 MCP 설정(`/home/rnd6/.gemini/config/mcp_config.json`)에 `floating_ui` 서버를 등록 및 `initialize`/`tools/list`(10개 도구) 실기동 검증 완료.
- **사유/맥락**: 사용자가 Antigravity에서 즉시 Floating_UI MCP 도구를 사용할 수 있도록 설치 및 연동 구성.
- **영향 파일**: `/home/rnd6/.gemini/config/mcp_config.json`, `/home/rnd6/.local/bin/floating-ui-mcp`, `/home/rnd6/.local/bin/floating-ui-daemon`, `/home/rnd6/.local/bin/floating-ui-stop`

---

## 2026-12-18 23:08 ~ 23:12 (KST) — 긴급 중단 ESC 2회 연속 입력(Double-ESC) 전환

### 1. 수행 활동 (Activity)
- 사용자 요청("긴급중단은 ESC키 두번연속 입력으로 수정")에 따라 하이브리드 Passive `DoubleEscMonitor`(`evdev` 우선 + `XInput2` `XI_RawKeyPress` 즉시 폴백)를 도입하고 데몬·설정·오버레이·문서를 연동.
- 단일 `ESC` 키 입력을 가로채지(삼키지) 않으면서, `double_esc_window_ms`(기본 `450ms`) 이내 `ESC` 2회 연속 입력 시 즉시 긴급 중단(`double_esc`) 발동 + 눌린 키 강제 해제 + 상단 적색 배너(`⛔ AI 입력 중단됨 (ESC×2 긴급중단)`) 표시.
- `get_screen_info()` 및 `emergency_stop(status)` 응답에 `kill_switch_backend` (`evdev` | `xinput2` | `none`)와 `double_esc_window_ms`, `double_esc` 상태 노출.

### 2. 변경 사유 및 맥락 (Reason/Context)
- 사용자가 AI 입력 폭주 시 터미널/CLI 없이 키보드 `ESC` 2연타만으로 즉각 중단할 수 있도록 직관적 긴급 중단 경로 제공.

### 3. 영향 파일 목록 (Affected Files)
- `src/floating_ui/hotkey_esc.py` (신규)
- `config/system_config.yaml`
- `src/floating_ui/config.py`
- `src/floating_ui/safety.py`
- `src/floating_ui/daemon.py`
- `src/floating_ui/overlay/annotation_window.py`
- `src/floating_ui/overlay/manager.py`
- `README.md`
- `documentation/ai_tool_history.md`

## 2026-12-18 23:17:00 (KST) — Antigravity 실행 시 자동 기동 연동 및 CLI MCP 등록
- **수행 내역**:
  1. `src/floating_ui/mcp_server.py`: MCP 서버 기동 시 `auto_start_daemon=True`이면 논블로킹 백그라운드로 `floating-ui-daemon`을 즉시 자동 기동하도록 보강(초기화 핸드셰이크 671ms, 툴 호출 없이 데몬 자동 기동 검증 통과). `DISPLAY`/`WAYLAND_DISPLAY`/`XDG_RUNTIME_DIR` 기본값 보완.
  2. `/home/rnd6/.gemini/config/mcp_config.json` 및 `/home/rnd6/.gemini/antigravity-cli/mcp/floating_ui_mcp.json` 양쪽에 `floating_ui` MCP 등록 및 디스플레이 환경변수 추가.
- **사유/맥락**: Antigravity 실행 시 `floating_ui` MCP와 데몬(플로팅 AI 커서·`ESC×2` 긴급중단)이 자동으로 함께 기동되도록 구성.
- **영향 파일**: `src/floating_ui/mcp_server.py`, `/home/rnd6/.gemini/config/mcp_config.json`, `/home/rnd6/.gemini/antigravity-cli/mcp/floating_ui_mcp.json`

---

## 2026-12-18 23:25 (KST) — PipeWire ScreenCast 세션 종료(EOS/ERROR/Session.Closed) 자동 재연결 기능 추가

### 1. 수행 활동 (Activity)
- `src/floating_ui/capture_pipewire.py`:
  - GStreamer `appsink` `eos` 시그널, `Gst.Bus` `EOS`/`ERROR` 메시지, `xdg-desktop-portal` DBus `Session.Closed` 시그널 3중 감지 구현.
  - 스트림 종료 감지 시 즉시 `ready=False` 및 잔여 프레임/diff 캐시 무효화(멈춘 stale 프레임 반환 원천 차단).
  - `restore_token_only=True` 기반 백그라운드 지수 백오프 자동 재연결(`_reconnect_loop`) 구현(무단 승인 팝업 스팸 방지, 세대 번호 `_session_generation` 및 명시적 `stop()` 취소 가드 포함).
  - `get_status()`에 `auto_reconnect`, `reconnecting`, `reconnect_count` 노출.
- `config/system_config.yaml`, `src/floating_ui/config.py`, `src/floating_ui/daemon.py`:
  - `capture.auto_reconnect` (`true`), `capture.reconnect_delay_sec` (`1.0`), `capture.max_reconnect_attempts` (`5`) 중앙 설정 연동 (Rule A 준수).
- 실환경 검증: `restore_token.json` 기반 실제 PipeWire 세션 기동 → EOS 발생 시 즉시 `status=reconnecting` 전환 및 stale 프레임 무효화 → 무팝업 자동 재연결(`reconnect_count=1`, `ready=True`) → 신규 라이브 프레임 캡처(81,148 B) 통과.

### 2. 변경 사유 및 맥락 (Reason/Context)
- GNOME 상단 바 공유 중지 또는 PipeWire 스트림 EOS 발생 시 이전 프레임이 멈춘 채 반환되던 현상을 근본적으로 해결하고, `restore_token`으로 팝업 없이 자동 복구되도록 안정성 강화.

### 3. 영향 파일 (Affected Files)
- `src/floating_ui/capture_pipewire.py`
- `src/floating_ui/config.py`
- `src/floating_ui/daemon.py`
- `config/system_config.yaml`
- `documentation/ai_tool_history.md`

---

## 2026-12-18 23:56 (KST) — 반응 속도 최적화, 버그·경고 수정, `run_actions` 배치 도구 추가 및 실환경 벤치마크

### 1. 수행 활동 (Activity)
- **캡처 파이프라인 최적화** (`src/floating_ui/capture_pipewire.py`, `src/floating_ui/daemon.py`):
  - `_on_new_sample` Zero-Copy화: 매 프레임 6.2 MB 복사 제거, `Gst.Sample` 참조만 유지하고 `capture()` 호출 시 온디맨드 버퍼 매핑.
  - `_rpc_capture_screen`에서 `prev_seq`를 `overlay.set_visibility(False)` **이전**에 캡처하도록 순서 교정(불필요한 숨김 대기 제거).
  - 리사이즈 필터 `bilinear` 및 WebP `method=1` (`config/system_config.yaml` 관리) 적용.
- **입력·IPC·배치 최적화** (`src/floating_ui/ipc.py`, `src/floating_ui/daemon.py`, `src/floating_ui/mcp_server.py`):
  - `IPCClient` 영구 keep-alive UDS 소켓 재사용(+ 끊김 시 자동 재연결).
  - `_smooth_move_to` 거리 비례 이동 시간 단축 및 기본 타이밍 파라미터 최적화(`move_duration_ms=70`, `click_cooldown_ms=20`, `type_interval_ms=5`, `key_hold_ms=20`).
  - `run_actions` 배치 MCP 도구 추가(최대 25개 연속 액션 + 선택적 `capture_after`를 1회 MCP 턴으로 통합 실행, 총 11개 도구).
- **경고·경로 정리** (`src/floating_ui/daemon.py`, `tests/run_e2e_verification.py`):
  - `GLibUnix.signal_add` 우선 호출로 `PyGIDeprecationWarning` 0건 달성.
  - `tests/run_e2e_verification.py` 하드코딩 로컬 경로 제거(상대 경로 및 `FLOATING_UI_E2E_OUT` 환경변수화).
- **실환경 Before/After 벤치마크 (PASS)**:
  - `ping`: `0.140 ms` → **`0.096 ms`** (`min 0.047 ms`)
  - `capture_screen(전체, include_overlay=False)`: `114.8 ms` → **`70.6 ms`** (`min 54.3 ms`, -38.5%)
  - `capture_screen(ROI 760×570)`: **`26.6 ms`** (`min 18.1 ms`)
  - `move_cursor(300px)`: `169.9 ms` → **`39.4 ms`** (`min 25.0 ms`, **4.3배 단축**)
  - `run_actions(3단계 + capture_after)`: **`101.7 ms`** (단일 호출 완료)

### 2. 변경 사유 및 맥락 (Reason/Context)
- 실시간 타겟 게임 시연 및 코드 프로파일링에서 확인된 캡처 숨김 동기화 지연, 60FPS 메모리 복사 부하, 커서 이동 지연 및 LLM 다중 턴 왕복 병목을 해소하기 위함.

### 3. 영향 파일 (Affected Files)
- `config/system_config.yaml`
- `src/floating_ui/config.py`
- `src/floating_ui/capture_pipewire.py`
- `src/floating_ui/ipc.py`
- `src/floating_ui/daemon.py`
- `src/floating_ui/mcp_server.py`
- `tests/run_e2e_verification.py`
- `tests/reaction_game_demo.py`
- `README.md`
- `documentation/ai_tool_history.md`

---

## 2026-12-19 00:16 (KST) — 실환경 반응속도 최종 재측정 및 타겟 게임 5라운드 검증 완료

### 1. 수행 활동 (Activity)
- 타겟 클릭 게임(`tests/reaction_game_demo.py`) 5라운드 연속 실전 테스트 및 테스트 창 자동 종료 검증 완료 (`5/5 명중`, `#9 → #1 → #8 → #7 → #5`).
- 최종 실측 수치:
  - IPC `ping` (keep-alive): 평균 **0.077 ms** (최소 **0.048 ms**, 최적화 전 0.140 ms 대비 -45.0%)
  - 전체 화면 캡처 (`include_overlay=False`): 평균 **60.0 ms** (최소 **39.3 ms**, 최적화 전 114.8 ms 대비 -47.7%)
  - ROI 캡처 (`760×570`): 평균 **42.7 ms** (최소 **27.0 ms**)
  - 커서 이동 (`300px`): 평균 **44.3 ms** (최소 **25.0 ms**, 최적화 전 169.9 ms 대비 -73.9%)
  - 게임 1라운드 전체 루프 (ROI 캡처 → 감지 → 오버레이 주석 → 이동 → 클릭): 평균 **159.2 ms** (최소 **141.5 ms**)

### 2. 영향 파일 (Affected Files)
- `README.md`
- `documentation/ai_tool_history.md`

---

## 2026-12-19 00:21 ~ 00:35 (KST) — 3중 화면 공유 스코프 (`window` / `region` / `monitor`) 아키텍처 구현

### 1. 수행 활동 (Activity)
- 창 단위 화면 공유 제한을 위한 기술 실측 조사 및 아키텍처·UI/UX·보안 기획 수립 후 3중 스코프(`monitor` | `window` | `region`) 구현 완료.
- `config/system_config.yaml`·`config.py`: `capture.mode`, `window_restore_token_path`, `reselect_cooldown_sec`, `allowed_region`, `overlay.show_region_border` 추가.
- `safety.py`: `allowed_region` 화이트리스트(`OUT_OF_ALLOWED_REGION`), `coord_space`(`screen_logical`|`window_local`|`region_local`), 단조 증가 `bounds_version` 및 `WINDOW_RESIZED` 검증 추가.
- `daemon.py`: `monitor` / `window`(`PortalWindowSession` + `PortalRemoteDesktopInput`, `pad caps` 리사이즈 자동 동기화, `window_closed` 시 무팝업 스팸 차단, 캡처 시 0ms 오버레이 숨김 생략) / `region`(`allowed_region` 크롭 + 영역-로컬 좌표 변환) 3모드 통합 오케스트레이션 및 `_rpc_set_share_scope` 구현.
- `mcp_server.py`: 신규 MCP 도구 `set_share_scope` 추가(총 12개 도구).
- `cli_scope.py` & `pyproject.toml`: `floating-ui-scope` CLI (`--window`, `--reselect`, `--region X,Y,W,H`, `--monitor`, `--status`) 추가.
- `README.md` 한국어/영어 사용법 갱신.

### 2. 변경 사유 및 맥락 (Reason/Context)
- 사용자가 전체 화면 대신 특정 창(`window`) 또는 지정 영역(`region`)으로만 AI의 화면 관찰 및 입력 범위를 안전하게 격리할 수 있도록 기능 확장.

### 3. 영향 파일 목록 (Affected Files)
- `config/system_config.yaml`
- `pyproject.toml`
- `src/floating_ui/config.py`
- `src/floating_ui/safety.py`
- `src/floating_ui/daemon.py`
- `src/floating_ui/mcp_server.py`
- `src/floating_ui/cli_scope.py` (신규)
- `README.md`
- `documentation/ai_tool_history.md`

---

## 2026-12-20 12:11 (KST) — `evdev` 전역 `ESC×2` 즉시 활성화 가이드 및 MCP 클라이언트 안내 문서 보강

### 1. 수행 활동 (Activity)
- `floating-ui` 패키지 편집 설치 최신화 완료 (`~/.local/bin/floating-ui-scope` 포함 4종 CLI 엔트리포인트 반영 및 `floating-ui-scope --status` 검증).
- 실사용 환경에서 네이티브 Wayland 창(Chrome·Antigravity) 포커스 시 `evdev` 백엔드 활성화를 위한 즉시 적용 명령(`sudo setfacl -m u:$USER:r /dev/input/event*`) 적용 및 `kill_switch_backend: "evdev"` (`backends: ["evdev", "xinput2"]`) 동작 확인.
- `README.md`(한국어·영어)에 `evdev` 즉시 활성화(`setfacl`) 방법과 지원 MCP 클라이언트 안내 추가.

### 2. 영향 파일 (Affected Files)
- `README.md`
- `documentation/ai_tool_history.md`

---

## 2026-12-21 00:52 (KST) — AI 유휴(`idle`) 시 마우스 포인터 자동 숨김 기능 추가

### 1. 수행 활동 (Activity)
- `config/system_config.yaml`, `src/floating_ui/config.py`: `overlay.auto_hide_cursor_ms: 2000` 중앙 설정 추가 (`0` 설정 시 비활성화).
- `src/floating_ui/overlay/manager.py`, `src/floating_ui/daemon.py`:
  - 데몬 기동 직후(유휴 상태)에는 AI 커서를 숨김 상태로 시작(`wake=False`).
  - `move_cursor`, `click`, `trigger_click_ripple`, `set_cursor_state` 등 AI 액션이 시작되면 즉시 커서를 표시하고, 마지막 동작 후 `auto_hide_cursor_ms`(기본 2초) 경과 시 자동으로 `idle` 복귀 및 `CursorWindow` 숨김 + 애니메이션 정지(CPU 0%).
  - `set_visibility(True)`(캡처 복원) 시 유휴 숨김 상태가 의도치 않게 풀리지 않도록 `_should_show_cursor()` 단일 조건으로 통합.
- 실환경 검증: 데몬 재기동 후 부팅 숨김 → `move_cursor` 즉시 표시(`observing`) → 2.3초 무동작 후 자동 숨김(`idle`) 전환 확인 (`LIVE_AUTO_HIDE_VERIFIED_OK`).

### 2. 영향 파일 (Affected Files)
- `config/system_config.yaml`
- `src/floating_ui/config.py`
- `src/floating_ui/overlay/manager.py`
- `src/floating_ui/daemon.py`
- `documentation/ai_tool_history.md`

---

## 2026-12-21 01:09 (KST) — `show_grid` 논리좌표 표기, 빈 오버레이 고속 캡처, 읽기 전용 진단 스크립트 추가 (`v0.3.2`)

### 1. 수행 활동 (Activity)
- `src/floating_ui/capture_pipewire.py`, `src/floating_ui/portal_window_session.py`: `_draw_coord_grid`가 `origin_x/y`, `scale_x/y`를 반영해 전송 해상도와 무관하게 실제 `click(x, y)` `coord_space` 기준 눈금(`200..1800` / `200..1000`)을 그리도록 개선.
- `src/floating_ui/overlay/manager.py`, `src/floating_ui/daemon.py`: `has_visible_overlay(grace_ms=80)` 도입 — 커서·주석·영역 테두리·비상 배너가 모두 비어 있고 마지막 숨김 후 80ms 이상 경과한 경우에만 `include_overlay=False` 숨김/대기를 생략(잔상 0%).
- `scripts/setup_linux.sh`: 100% 읽기 전용 Linux 환경·권한 진단 스크립트 신규 작성 (`PASS=14, WARN=0, FAIL=0` 확인).
- 실환경 검증: `IDLE_FAST_CAPTURE` 평균 `54.1 ms` (최소 `46.2 ms`), `ACTIVE_HIDE_CAPTURE` `67.6 ms`, `show_grid=True` 1280×720 WebP 이미지에 원본 `1920×1080` 논리좌표 눈금 정상 렌더링 시각 확인.
- `README.md`(한국어·영어) 및 `CHANGELOG.md`(`v0.3.2`) 동시 갱신 완료.

### 2. 영향 파일 (Affected Files)
- `src/floating_ui/capture_pipewire.py`
- `src/floating_ui/portal_window_session.py`
- `src/floating_ui/overlay/manager.py`
- `src/floating_ui/daemon.py`
- `scripts/setup_linux.sh`
- `README.md`
- `CHANGELOG.md`
- `documentation/ai_tool_history.md`
