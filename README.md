# Floating_UI

> **Floating AI Cursor, Transparent Click-Through Overlay & MCP Server for Linux Desktop Visual Debugging**
>
> **[🇰🇷 한국어 (Korean)](#한국어-korean)** · **[🇺🇸 English](#english)**

---

## 한국어 (Korean)

**Floating_UI**는 Linux(Ubuntu / GNOME Wayland + XWayland) 환경에서 **AI가 개발 중인 프로그램의 실제 PC 화면을 직접 보고, 마우스·키보드 입력으로 동작을 검증·디버깅**할 수 있도록 **MCP(Model Context Protocol) 서버**와 **최상위 투명 클릭 투과(Click-Through) 오버레이 UI**를 결합한 오픈소스 도구입니다.

### 핵심 특징
- **초미니멀 AI 가상 커서 (유휴 자동 숨김)**: 동작할 때만 네온 시안 AI 커서(`144×144`)와 상태별 피드백(`observing`, `clicking` 리플, `typing` 캐럿)이 나타나며, **동작하지 않을 때는 자동으로 화면에서 사라집니다**(`overlay.auto_hide_cursor_ms: 2000`, `idle` 시 CPU 0%).
- **온디맨드 최상위 투명 오버레이**: 필요할 때만 화면 최상단에 고대비 한글/영문 텍스트 콜아웃, 하이라이트(사각형/원), 지시 화살표(`point`), 스포트라이트(`spotlight`)를 표시하고 TTL 만료 시 자동 소멸합니다.
- **100% 클릭 투과 (Click-Through)**: `GDK_BACKEND=x11` + GTK3 `POPUP` + `libXext` `XShapeCombineRectangles(ShapeInput=2, n_rects=0)`을 적용하여 오버레이가 마우스/키보드 이벤트를 절대 가로채지 않습니다.
- **무팝업 커널 입력 주입 (`/dev/uinput`)**: 절대좌표 마우스(`EV_ABS` + `INPUT_PROP_DIRECT`), 스크롤, 키보드 단축키 및 한글 IME 활성 환경에서도 원문을 보존하는 `type_text`를 지원합니다.
- **저지연·토큰 최적화 화면 캡처 (`PipeWire ScreenCast`)**: `xdg-desktop-portal` `ScreenCast` v5(`persist_mode=2`, `restore_token` 저장) + GStreamer `pipewiresrc`로 최초 1회 승인 후 팝업 없이 캡처하며, **세션 종료(`EOS`/`ERROR`/`Session.Closed`) 감지 시 자동 재연결**을 지원합니다.
  - 기본 WebP 다운스케일(`max_width=1280`, `q=80`)로 원본 PNG 대비 **-89.6%**, ROI 크롭 **-97.2%**, 동일 프레임 중복 차단(`skip_if_unchanged`) **-99.87%** 데이터 절감.
- **안전장치 및 `ESC×2` 긴급 중단 (Kill Switch)**: 논리 좌표 경계 검사, 금지 단축키 차단, Rate Limit, 종료 시 Stuck Key 자동 해제, **단일 `ESC`를 가로채지 않는 `ESC` 2회 연속 입력(`ESC×2`, 450ms 이내) 긴급 중단**을 지원합니다.

### 아키텍처 (2-Process 분리)
```text
MCP Client (AI / Antigravity / Claude 등)
   │  stdio JSON-RPC 2.0 (stdout 무오염)
   ▼
floating-ui-mcp  ──(Unix Domain Socket, 0600, SO_PEERCRED)──▶  floating-ui-daemon (GDK_BACKEND=x11)
                                                                 ├─ OverlayManager (CursorWindow + AnnotationWindow)
                                                                 ├─ UInputController (/dev/uinput)
                                                                 ├─ ScreenCaptureManager (PipeWire + Auto-Reconnect)
                                                                 ├─ DoubleEscMonitor (evdev + XInput2)
                                                                 └─ SafetyGuard (Bounds / RateLimit / Kill Switch)
```

### 요구 사항 및 설치
- **OS / 런타임**: Ubuntu / GNOME Wayland (XWayland 활성), Python 3.11+
- **시스템 패키지**: `python3-gi`, `gir1.2-gtk-3.0`, `gir1.2-gst-plugins-base-1.0`, `gstreamer1.0-pipewire`, `libXext.so.6`, `libX11.so.6`, `libXi.so.6`, `xclip` (한글 IME 환경 권장)
- **권한**: `/dev/uinput` 읽기/쓰기 권한 (ACL 또는 `uinput` 그룹)

```bash
git clone https://github.com/kyeong14/Floating_UI.git
cd Floating_UI
./scripts/setup_linux.sh                 # 읽기 전용 환경·권한 진단 (시스템 변경 없음)
pip install --no-build-isolation --no-deps -e .
```
> 설치 없이 실행할 때는 `PYTHONPATH=src`를 지정해 모듈로 직접 실행할 수 있습니다.

### 설정 (`config/system_config.yaml`)
IPC 소켓 경로, 캡처 해상도/포맷/품질/자동 재연결(`auto_reconnect`, `reconnect_delay_sec`, `max_reconnect_attempts`), 입력 속도, 오버레이 TTL, 안전장치 및 `ESC×2` 설정은 [`config/system_config.yaml`](config/system_config.yaml)에서 중앙 관리합니다.

### 실행 및 MCP 클라이언트 연동

#### 1) 상주 데몬 수동 실행 (선택 — MCP 서버 시작 시 자동 기동 가능)
```bash
GDK_BACKEND=x11 PYTHONPATH=src python3 -m floating_ui.daemon
# 또는 설치 후:
floating-ui-daemon
```
> 최초 캡처 시 GNOME `ScreenCast` 화면 공유 승인 팝업이 1회 표시됩니다. 승인 후 `restore_token`이 `~/.local/state/floating_ui/restore_token.json`에 저장되어 이후 팝업 없이 즉시 캡처 및 자동 재연결됩니다.

#### 2) MCP 클라이언트 설정 예시 (`mcp_config.json`)
```json
{
  "mcpServers": {
    "floating_ui": {
      "command": "python3",
      "args": ["-m", "floating_ui.mcp_server"],
      "env": {
        "PYTHONPATH": "/path/to/Floating_UI/src",
        "FLOATING_UI_CONFIG": "/path/to/Floating_UI/config/system_config.yaml"
      }
    }
  }
}
```
> `ipc.auto_start_daemon: true`(기본값) 설정 시 MCP 서버가 시작되면 백그라운드에서 데몬이 논블로킹으로 자동 기동됩니다.

### 제공 MCP 도구 (12개)
| 도구 | 설명 |
|---|---|
| `get_screen_info` | 모니터 논리 해상도, 공유 모드(`share_mode`/`coord_space`/`bounds_version`), 커서 좌표, 캡처·안전장치·`ESC×2` 상태 조회 |
| `capture_screen` | 전체 화면·창 또는 ROI 캡처 (WebP/JPEG, `include_overlay`, `skip_if_unchanged`, 원본 논리/로컬 좌표 `show_grid`, 빈 오버레이 시 대기 생략) |
| `move_cursor` | AI+시스템 커서 부드러운 이동 및 상태(`idle`, `observing`, `clicking`, `typing`) 전환 |
| `click` | 단일/더블(`count=2`)/우·중클릭 + 클릭 리플 표시 |
| `drag` | 드래그 앤 드롭 |
| `scroll` | 수직/수평 스크롤 |
| `type_text` | ASCII(`uinput`) 및 한글/유니코드(`xclip` 백업·복원 / IBus) 텍스트 입력 |
| `press_key` | 단일 키 및 단축키 조합 입력 (`Control_L`, `Return` 등 X11 키심볼 지원) |
| `annotate` | 최상위 투명 오버레이 제어 (`text`, `highlight`, `point`, `spotlight`, `clear`) |
| `run_actions` | 여러 UI 액션(`click`/`type_text`/`press_key`/`annotate`/`wait` 등)을 1회 호출로 연속 실행 + 선택적 `capture_after` 자동 캡처 |
| `set_share_scope` | 화면 공유 스코프 전환: `monitor`(전체 화면), `window`(GNOME 창 선택 UI로 OS 격리 창 공유), `region`(허용 영역 크롭+화이트리스트) |
| `emergency_stop` | 긴급 중단 상태 조회(`status`), 즉시 중단(`stop`), 재개(`resume`) |

### 화면 공유 스코프 제한 (`window` / `region` / `monitor`)
민감한 다른 창을 숨기고 특정 창이나 영역만 AI에게 공유할 수 있습니다.
- **창 단위 공유 (`window`)**: `RemoteDesktop v2 + ScreenCast v5 (WINDOW)` 결합 세션을 사용해 **OS 컴포지터 레벨에서 선택한 1개 창만 격리 캡처·조작**합니다. 창을 이동·리사이즈해도 창-로컬 좌표가 자동 추적됩니다.
- **영역 단위 공유 (`region`)**: 기존 풀 오버레이(플로팅 AI 커서·하이라이트·화살표)를 100% 유지하면서 지정 영역 외곽에 점선 프레임(`🔒 공유 영역`)을 표시하고, 캡처 크롭 및 클릭 허용 범위를 해당 영역으로만 제한합니다.
- **CLI 제어 (`floating-ui-scope`)**:
  ```bash
  floating-ui-scope --window --reselect       # GNOME 창 선택 UI 열어 특정 창만 공유
  floating-ui-scope --region 100,100,800,600  # 지정 영역(X,Y,W,H)으로 공유·입력 제한
  floating-ui-scope --monitor                 # 전체 화면 공유 모드로 복귀
  floating-ui-scope --status                  # 현재 공유 스코프·좌표계·세션 상태 확인
  ```

### 긴급 중단 (Kill Switch — `ESC×2`)
- **발동**: 키보드 **`ESC` 키를 450ms 이내에 2회 연속 입력**하면 모든 AI 입력이 즉시 차단되고 눌린 키/버튼이 해제되며 화면 상단에 적색 배너(`⛔ AI 입력 중단됨 (ESC×2 긴급중단)`)가 표시됩니다.
- **단일 `ESC` 비간섭**: 일반 앱의 단일 `ESC` 입력은 가로채지 않습니다.
- **완전 전역 감지 (`evdev`) 활성화 (권장)**: 기본 `XInput2` 백엔드는 XWayland 창 포커스 시에만 `ESC`를 수신합니다. Chrome·Antigravity 등 **모든 네이티브 Wayland 창에서 100% 전역 `ESC×2` 감지**를 켜려면:
  ```bash
  # 1) 재로그인 없이 현재 세션 즉시 적용
  sudo setfacl -m u:$USER:r /dev/input/event* && pkill -TERM -f floating_ui.daemon

  # 2) 재부팅 후에도 영구 적용 (다음 로그인부터 자동 반영)
  sudo usermod -aG input "$USER"
  ```
- **지원 MCP 클라이언트 안내**: 로컬 `stdio` MCP를 지원하는 클라이언트(Antigravity, Gemini CLI, Claude Desktop, Cursor, VS Code 등)에서 사용 가능합니다. 웹 브라우저 서비스(`gemini.google.com` 등)는 로컬 `stdio` MCP 등록을 지원하지 않습니다.
- **보조 제어 CLI**:
  ```bash
  floating-ui-stop          # 수동 긴급 중단 (플래그 파일 + SIGUSR1 + IPC)
  floating-ui-stop --status # 상태 확인
  floating-ui-stop --resume # 안전 확인 후 재개
  ```

### 실측 반응속도 벤치마크 (Ubuntu 26.04 / GNOME 50.1 Wayland, 1920×1080)
| 항목 | 평균 | 최소 |
|---|---:|---:|
| IPC `ping` (keep-alive UDS) | **0.077 ms** | 0.048 ms |
| 전체 화면 캡처 (`include_overlay=False`, WebP) | **60.0 ms** | 39.3 ms |
| ROI 영역 캡처 (`760×570`, WebP) | **42.7 ms** | 27.0 ms |
| 커서 이동 (`300px`) | **44.3 ms** | 25.0 ms |
| 타겟 게임 1사이클 (캡처+감지+오버레이+클릭) | **159.2 ms** | 141.5 ms |

---

## English

**Floating_UI** is an open-source **MCP (Model Context Protocol) server** paired with a **floating AI cursor and transparent click-through overlay UI** for Linux (Ubuntu / GNOME Wayland + XWayland). It enables AI agents to **see the live PC screen, interact via real mouse/keyboard input, and visually highlight or annotate elements** while debugging desktop applications.

### Key Features
- **Minimal Floating AI Cursor (Auto-Hide on Idle)**: Shows a sleek neon-cyan AI cursor (`144×144`) with state feedback (`observing`, `clicking` ripple, `typing` caret) while active, and **automatically hides when idle** (`overlay.auto_hide_cursor_ms: 2000`, 0% idle CPU usage).
- **On-Demand Top-Level Transparent Overlay**: Dynamically renders high-contrast text callouts, highlight boxes/circles, double-stroked pointer arrows (`point`), and dimming spotlights (`spotlight`) on the top layer with automatic TTL expiration.
- **100% Click-Through**: Built on `GDK_BACKEND=x11` + GTK3 `POPUP` + `libXext` `XShapeCombineRectangles(ShapeInput=2, n_rects=0)` so the overlay never intercepts mouse or keyboard events.
- **Zero-Popup Kernel Input (`/dev/uinput`)**: Direct virtual absolute pointer (`EV_ABS` + `INPUT_PROP_DIRECT`), scroll, shortcuts, and IME-safe Unicode/Korean `type_text`.
- **Low-Latency, Token-Optimized Screen Capture (`PipeWire ScreenCast`)**: Uses `xdg-desktop-portal` `ScreenCast` v5 (`persist_mode=2` with `restore_token`) + GStreamer `pipewiresrc` for popup-free capture after one-time approval, with **automatic reconnection on `EOS` / `ERROR` / `Session.Closed`**.
  - Default WebP downscaling (`max_width=1280`, `q=80`) reduces payload by **-89.6%** vs. raw PNG, ROI crop by **-97.2%**, and frame-diff deduplication (`skip_if_unchanged`) by **-99.87%**.
- **Safety Guard & Double-ESC (`ESC×2`) Kill Switch**: Logical bounds checking, forbidden shortcut blacklist, rate limiting, automatic stuck-key release on exit, and a passive **Double-ESC (`ESC×2` within 450ms)** kill switch that never swallows single `ESC` presses.

### Architecture (2-Process Design)
```text
MCP Client (AI / Antigravity / Claude, etc.)
   │  stdio JSON-RPC 2.0 (clean stdout)
   ▼
floating-ui-mcp  ──(Unix Domain Socket, 0600, SO_PEERCRED)──▶  floating-ui-daemon (GDK_BACKEND=x11)
                                                                 ├─ OverlayManager (CursorWindow + AnnotationWindow)
                                                                 ├─ UInputController (/dev/uinput)
                                                                 ├─ ScreenCaptureManager (PipeWire + Auto-Reconnect)
                                                                 ├─ DoubleEscMonitor (evdev + XInput2)
                                                                 └─ SafetyGuard (Bounds / RateLimit / Kill Switch)
```

### Requirements & Installation
- **OS / Runtime**: Ubuntu / GNOME Wayland (with XWayland), Python 3.11+
- **System Packages**: `python3-gi`, `gir1.2-gtk-3.0`, `gir1.2-gst-plugins-base-1.0`, `gstreamer1.0-pipewire`, `libXext.so.6`, `libX11.so.6`, `libXi.so.6`, `xclip` (recommended when non-Latin IMEs are active)
- **Permissions**: Read/write access to `/dev/uinput` (via ACL or `uinput` group)

```bash
git clone https://github.com/kyeong14/Floating_UI.git
cd Floating_UI
./scripts/setup_linux.sh                 # Read-only environment & permission check
pip install --no-build-isolation --no-deps -e .
```
> You can also run directly without installation by setting `PYTHONPATH=src`.

### Configuration (`config/system_config.yaml`)
All runtime parameters — IPC socket path, capture resolution/format/quality/auto-reconnect (`auto_reconnect`, `reconnect_delay_sec`, `max_reconnect_attempts`), input timing, overlay TTL, safety limits, and Double-ESC window — are centralized in [`config/system_config.yaml`](config/system_config.yaml).

### Usage & MCP Client Setup

#### 1) Start Daemon Manually (Optional — auto-started by MCP server)
```bash
GDK_BACKEND=x11 PYTHONPATH=src python3 -m floating_ui.daemon
# Or after installation:
floating-ui-daemon
```
> On the very first capture, GNOME displays a one-time `ScreenCast` approval dialog. Once approved, `restore_token` is saved to `~/.local/state/floating_ui/restore_token.json` for silent capture and automatic reconnection thereafter.

#### 2) MCP Client Configuration (`mcp_config.json`)
```json
{
  "mcpServers": {
    "floating_ui": {
      "command": "python3",
      "args": ["-m", "floating_ui.mcp_server"],
      "env": {
        "PYTHONPATH": "/path/to/Floating_UI/src",
        "FLOATING_UI_CONFIG": "/path/to/Floating_UI/config/system_config.yaml"
      }
    }
  }
}
```
> With `ipc.auto_start_daemon: true` (default), launching the MCP server automatically starts the daemon in the background without blocking MCP `initialize`.

### MCP Tools (12)
| Tool | Description |
|---|---|
| `get_screen_info` | Query screen dimensions, share scope (`share_mode`/`coord_space`/`bounds_version`), cursor position, capture/safety/Double-ESC status |
| `capture_screen` | Capture full screen, isolated window, or ROI (WebP/JPEG, `include_overlay`, `skip_if_unchanged`, logical/local-coordinate `show_grid`, fast-path when overlay is empty) |
| `move_cursor` | Smoothly move AI + system cursor and set state (`idle`, `observing`, `clicking`, `typing`) |
| `click` | Single/double (`count=2`)/right/middle click with click-ripple feedback |
| `drag` | Drag and drop between logical/local coordinates |
| `scroll` | Vertical/horizontal scrolling |
| `type_text` | ASCII (`uinput`) and Unicode/CJK (`xclip` backup-restore / IBus) text input |
| `press_key` | Single key or shortcut combo (supports X11 keysyms like `Control_L`, `Return`) |
| `annotate` | Control top-level transparent overlay (`text`, `highlight`, `point`, `spotlight`, `clear`) |
| `run_actions` | Execute multiple UI actions (`click`/`type_text`/`press_key`/`annotate`/`wait`, etc.) in one round-trip with optional `capture_after` |
| `set_share_scope` | Switch share scope: `monitor` (full screen), `window` (OS-isolated window via GNOME picker), or `region` (cropped allowed region + input whitelist) |
| `emergency_stop` | Check status (`status`), activate kill switch (`stop`), or resume (`resume`) |

### Share Scope Isolation (`window` / `region` / `monitor`)
Restrict what the AI can see and click to a single window or a bounded region:
- **Window Mode (`window`)**: Uses a combined `RemoteDesktop v2 + ScreenCast v5 (WINDOW)` portal session so only the selected window's framebuffer is exposed and window-local input automatically tracks window moves/resizes.
- **Region Mode (`region`)**: Preserves the full floating AI cursor and transparent annotations while drawing a subtle dashed boundary (`🔒 공유 영역`), cropping captures, and rejecting out-of-region clicks (`OUT_OF_ALLOWED_REGION`).
- **CLI Control (`floating-ui-scope`)**:
  ```bash
  floating-ui-scope --window --reselect       # Open GNOME window picker to share one window
  floating-ui-scope --region 100,100,800,600  # Restrict capture & input to X,Y,W,H
  floating-ui-scope --monitor                 # Return to full-monitor mode
  floating-ui-scope --status                  # Inspect current share scope and session state
  ```

### Emergency Stop (Kill Switch — `ESC×2`)
- **Trigger**: Press **`ESC` twice within 450ms** to immediately block all AI input, release any held keys/buttons, and show a red top banner (`⛔ AI 입력 중단됨 (ESC×2 긴급중단)`).
- **Zero Swallow on Single `ESC`**: Normal single `ESC` presses pass through untouched to active applications.
- **Full Global Detection (`evdev`, Recommended)**: The default `XInput2` backend only receives `ESC` when an XWayland window is focused. To detect Double-ESC across **all native Wayland windows** (Chrome, Antigravity, GNOME apps, etc.):
  ```bash
  # 1) Apply immediately without re-login
  sudo setfacl -m u:$USER:r /dev/input/event* && pkill -TERM -f floating_ui.daemon

  # 2) Persist across reboots (effective on next login)
  sudo usermod -aG input "$USER"
  ```
- **Supported MCP Clients**: Works with any local `stdio` MCP client (Antigravity, Gemini CLI, Claude Desktop, Cursor, VS Code, etc.). Browser-only web apps such as `gemini.google.com` do not support registering local `stdio` MCP servers.
- **Fallback CLI Controls**:
  ```bash
  floating-ui-stop          # Trigger emergency stop (flag file + SIGUSR1 + IPC)
  floating-ui-stop --status # Check kill switch status
  floating-ui-stop --resume # Resume after verifying safety
  ```

### Measured Latency Benchmarks (Ubuntu 26.04 / GNOME 50.1 Wayland, 1920×1080)
| Metric | Average | Min |
|---|---:|---:|
| IPC `ping` (keep-alive UDS) | **0.077 ms** | 0.048 ms |
| Full-screen capture (`include_overlay=False`, WebP) | **60.0 ms** | 39.3 ms |
| ROI capture (`760×570`, WebP) | **42.7 ms** | 27.0 ms |
| Cursor move (`300px`) | **44.3 ms** | 25.0 ms |
| Target game full loop (capture + detect + overlay + click) | **159.2 ms** | 141.5 ms |

---

### Project Structure
```text
Floating_UI/
├── config/
│   └── system_config.yaml       # Centralized runtime & safety configuration
├── documentation/
│   ├── ai_tool_history.md       # Activity history log
│   └── agent_reports/           # Architecture, E2E test, and token audit reports
├── src/floating_ui/
│   ├── capture_pipewire.py      # PipeWire ScreenCast v5 + auto-reconnect
│   ├── cli_stop.py              # Emergency stop CLI
│   ├── config.py                # Pydantic YAML config loader
│   ├── daemon.py                # Persistent X11/GTK3/uinput/PipeWire daemon
│   ├── display.py               # Mutter DisplayConfig / GDK bounds detector
│   ├── hotkey_esc.py            # Hybrid evdev + XInput2 Double-ESC monitor
│   ├── input_uinput.py          # /dev/uinput absolute pointer & keyboard driver
│   ├── ipc.py                   # Unix Domain Socket (0600, SO_PEERCRED) NDJSON IPC
│   ├── mcp_server.py            # MCP stdio JSON-RPC 2.0 server (10 tools)
│   ├── safety.py                # Bounds, rate-limit, shortcut blacklist, kill switch
│   └── overlay/
│       ├── annotation_window.py # On-demand transparent annotation & banner layer
│       ├── cursor_window.py     # Minimal floating AI cursor window
│       ├── manager.py           # Unified OverlayManager facade
│       └── xshape.py            # libXext XShape click-through & XSync utilities
├── tests/
│   ├── e2e_target_app.py        # Live GTK3 E2E verification target app
│   └── run_e2e_verification.py  # Live E2E test suite
├── pyproject.toml
├── .gitignore
└── README.md
```
