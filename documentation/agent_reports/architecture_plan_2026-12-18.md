# Floating_UI 아키텍처 설계서 (전문가 회의 최종 합의안)

- **작성일**: 2026-12-18
- **작성자**: MCP & AI 디버깅 아키텍트 (`mcp-arch-expert`)
- **참여 전문가**: `env-sys-expert`, `overlay-ui-expert`, `mcp-arch-expert`, `verifier`, `token-optimizer`
- **대상 환경**: Ubuntu 26.04.1 LTS / GNOME Shell 50.1 (Mutter Wayland + Xwayland) / HDMI-1 `1920x1080@60Hz (scale=1.0)` / Python 3.14.4

---

## 1. 프로젝트 목표
AI가 개발 중인 GUI 프로그램의 화면을 실시간으로 관찰하고, 실제 마우스 이동·클릭·드래그·스크롤 및 키보드 입력을 수행하며 디버깅할 수 있도록 **MCP(Model Context Protocol) 서버**와 **플로팅 AI 커서·최상위 투명 클릭 투과(Click-Through) 오버레이 UI**를 결합한다.
- **평상시 UI**: 화면에 보이는 UI는 초미니멀 **AI 가상 커서** 뿐이다.
- **온디맨드 주석 UI**: 필요 시 최상위 투명 레이어에 고대비 텍스트 콜아웃, 영역 하이라이트, 화살표, 스포트라이트를 표시하고 TTL 만료 또는 명령으로 자동 소거한다.

---

## 2. 기술 스택 선정 근거 (실측 검증 기반)

| 계층 | 채택 기술 | 선정 근거 (실측 결과) |
|---|---|---|
| **프로세스 분리** | `floating-ui-daemon` + `floating-ui-mcp` (2-Process) | MCP 클라이언트 재연결 시 PipeWire 승인 세션, `/dev/uinput` 장치, 오버레이 윈도우 유지 및 `stdout` 무오염 보장 |
| **IPC** | Unix Domain Socket (`/run/user/<uid>/floating_ui.sock`, NDJSON) | `umask 0o077` + `chmod 0600` + `SO_PEERCRED` 동일 UID 검증, `GLib.io_add_watch`로 60 FPS 메인루프 논블로킹 연동 |
| **투명 오버레이** | `GDK_BACKEND=x11` + GTK3 `POPUP` + `libXext` `XShapeCombineRectangles(ShapeInput=2, n_rects=0)` | Mutter는 `wlr-layer-shell` 미지원; XWayland override-redirect `POPUP` + XShape 조합만 절대좌표·최상위·완전 Click-Through 실증 |
| **렌더링** | 하이브리드 (`pycairo`→`PIL`→`GdkPixbuf`/`Gtk.Image` + `Gtk.Fixed`/`Gtk.Label`/`CssProvider`) | `python3-gi-cairo` 미설치로 `draw(widget, cr)` 불가; 외부 설치 없이 안티앨리어싱 벡터 + `Noto Sans CJK` 한글 렌더링 확보 |
| **화면 캡처** | `xdg-desktop-portal` `ScreenCast` v5 (`persist_mode=2`) + `GStreamer pipewiresrc` → `appsink` | `grim`/`scrot`/X11 루트 캡처 불가 환경에서 `restore_token` 저장으로 최초 1회 승인 후 무팝업 고성능 캡처 |
| **입력 주입** | `/dev/uinput` 직접 제어 (`EV_ABS`+`INPUT_PROP_DIRECT`, `BTN_TOUCH` 제외, `EV_KEY`, `REL_WHEEL`) | `user:rnd6:rw-` ACL 확인, 포털 팝업 0회. 데몬 기동 시 1회 생성(udev 안정화 250ms). 비-ASCII는 IBus `Ctrl+Shift+U` + hex + `Enter` |
| **MCP 서버** | Python `mcp 2.0.0` (`mcp.server.lowlevel.Server`, `stdio_server`) | JSON-RPC 2.0 `stdio` 표준 준수, 모든 로그는 `stderr` 및 `logs/floating_ui_mcp.log`로 완전 격리 |

---

## 3. 시스템 아키텍처

```mermaid
flowchart LR
    AI["AI 클라이언트 (IDE / Claude / Antigravity)"] <-->|"stdio JSON-RPC 2.0"| MCP["floating-ui-mcp"]
    MCP <-->|"UDS NDJSON (0600, SO_PEERCRED)"| DAEMON["floating-ui-daemon (GDK_BACKEND=x11)"]
    DAEMON --> SAFETY["SafetyGuard (경계/속도/블랙리스트/3중 Kill Switch)"]
    DAEMON --> UINPUT["UInputController (/dev/uinput EV_ABS+EV_KEY)"]
    DAEMON --> CAPTURE["ScreenCaptureManager (ScreenCast v5 + PipeWire appsink)"]
    DAEMON --> OVERLAY["OverlayManager (CursorWindow 144x144 + AnnotationWindow)"]
    STOP["floating-ui-stop CLI / SIGUSR1 / .stop 파일"] -.->|"즉시 중단 + 키 해제"| DAEMON
```

### 좌표계 & 캡처 동기화
- **단일 논리 좌표계**: 모든 MCP 도구는 `Mutter.DisplayConfig` 기반 논리 픽셀 `[min_x..min_x+W-1, min_y..min_y+H-1]`을 사용한다. `uinput`은 `round((x - min_x) * 65535 / (W - 1))`로 선형 매핑한다.
- **`include_overlay=false` Stale 프레임 차단**: 오버레이 숨김(`set_visibility(False)` + `Gdk.flush()` + `XSync`) → `prev_seq = capture.get_frame_seq()` → `wait_new_frame(prev_seq, timeout_ms=120)`로 신규 damage-driven 프레임 확인 → 캡처 → `finally`에서 즉시 복원.

---

## 4. MCP Tool 스키마 (총 10개, 토큰 최적화)

| # | 도구명 | 핵심 파라미터 | 기능 요약 |
|---|---|---|---|
| 1 | `get_screen_info` | 없음 | 논리 해상도, 모니터 목록, 커서 위치, 캡처 준비 상태, 안전장치 상태 |
| 2 | `capture_screen` | `region?`, `include_overlay=false`, `max_width=1280`, `format="webp"`, `quality=80`, `skip_if_unchanged=true`, `show_grid=false`, `save_path?` | 화면/ROI 캡처 (`ImageContent` + 최소 메타데이터 JSON) |
| 3 | `move_cursor` | `x?`, `y?`, `duration_ms=180`, `state="observing"`, `label?` | AI+시스템 커서 부드러운 1:1 보간 이동 및 커서 상태 전환 |
| 4 | `click` | `x?`, `y?`, `button="left"`, `count=1`, `modifiers=[]` | 단일/더블(`count=2`)/우·중클릭 + 클릭 리플 표시 |
| 5 | `drag` | `start_x`, `start_y`, `end_x`, `end_y`, `button="left"`, `duration_ms=300` | 드래그 앤 드롭 (예외 시 버튼 자동 해제) |
| 6 | `scroll` | `dx=0`, `dy=0`, `x?`, `y?` | 수직/수평 스크롤 |
| 7 | `type_text` | `text`, `interval_ms=15`, `submit=false` | ASCII(`uinput`) 및 한글/유니코드(IBus `Ctrl+Shift+U`) 입력 |
| 8 | `press_key` | `keys`, `hold_ms=50` | 단일 키 또는 단축키 조합 입력 (금지 단축키 검사) |
| 9 | `annotate` | `op="text"|"highlight"|"point"|"spotlight"|"clear"`, `id?`, `x?`, `y?`, `width?`, `height?`, `text?`, `style`, `shape`, `color?`, `direction`, `ttl_ms=5000`, `ids?` | 투명 오버레이 주석 표시/갱신/선택·전체 소거 |
| 10 | `emergency_stop` | `action="status"|"stop"|"resume"` | 긴급 중단 상태 조회, 즉시 중단 및 재개 |

---

## 5. 안전장치 및 토큰 최적화 전략
- **안전장치 (`src/floating_ui/safety.py`, `config/system_config.yaml`)**:
  - 화면 경계 초과 시 암묵적 클램핑 금지 → 명시적 `OUT_OF_BOUNDS` 에러 반환.
  - `blocked_regions` 민감 영역 클릭 차단, 금지 단축키 블랙리스트(`Ctrl+Alt+F1~F6`, `Ctrl+Alt+Del`, `Super+L`) 차단.
  - 초당 액션 수(`max_actions_per_sec=10`), 클릭 쿨다운(`50ms`), 연속 액션 상한(`50`), `type_text` 최대 길이(`500자`).
  - Stuck Key/Button 방지: `try/finally` + `atexit` + `SIGTERM`/`SIGINT` + MCP 클라이언트 연결 끊김 시 `uinput.release_all()` + `UI_DEV_DESTROY`.
  - **3중 Kill Switch**: IPC `emergency_stop`, `SIGUSR1`/`SIGUSR2`, 플래그 파일(`/run/user/<uid>/floating_ui.stop`), CLI `floating-ui-stop` + 중단 시 상단 적색 경고 배너 자동 표시.
- **토큰 최적화**:
  - 기본 `max_width=1280` + `WebP(q=80)`(fallback `JPEG`), ROI `region` 크롭 지원, `skip_if_unchanged=true`(캐시 키에 `include_overlay`, `region`, `max_width`, `format` 포함, MAD < 0.5% 시 이미지 생략).
  - 도구 10개 통합 및 최소 JSON 응답(`{"ok":true,"pos":[x,y]}`).

---

## 6. 모듈 구조
- `config/system_config.yaml`: 중앙 설정 파일 (Rule A)
- `src/floating_ui/`: `config.py`, `display.py`, `input_uinput.py`, `capture_pipewire.py`, `safety.py`, `ipc.py`, `daemon.py`, `mcp_server.py`, `cli_stop.py`, `overlay/{xshape.py, cursor_window.py, annotation_window.py, manager.py}`
