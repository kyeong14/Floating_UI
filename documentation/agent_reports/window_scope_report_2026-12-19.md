# 창(Window) 및 영역(Region) 단위 화면 공유 업데이트 보고서

- **작성 일시**: 2026-12-19 00:40 (KST)
- **대상 버전**: `v0.3.0`
- **대상 환경**: Ubuntu 26.04.1 LTS / GNOME Shell 50.1 (Mutter Wayland + XWayland) / `xdg-desktop-portal` 1.21.1

---

## 1. 추진 배경 및 기술 실측 요약
- 기존 `monitor` 모드는 전체 화면을 공유하므로 민감한 창이 같은 모니터에 열려 있을 때 격리가 필요했습니다.
- GNOME 50.1 Wayland 실측 결과, `ScreenCast` v5 `WINDOW` 스트림은 보안 격리 정책으로 창의 전역 `(win_x, win_y)` 좌표를 노출하지 않으나, **`RemoteDesktop` v2 + `ScreenCast` v5 (`types=2: WINDOW`) 결합 세션**의 `NotifyPointerMotionAbsolute(stream_node_id, x, y)`를 사용하면 창 내부 로컬 좌표로 직접 입력하고 창 이동·리사이즈를 Mutter가 1:1 자동 추적할 수 있음을 확인했습니다.
- 이에 **OS 컴포지터 원천 격리(`window`)**, **풀 오버레이 유지 + 영역 화이트리스트 격리(`region`)**, **전체 화면(`monitor`)**의 3중 스코프 아키텍처를 설계·구현했습니다.

## 2. 주요 구현 내용
1. **백엔드 추상화 및 결합 세션**
   - `src/floating_ui/input_base.py`: `InputBackend` 프로토콜 정의 (`coord_space` 포함).
   - `src/floating_ui/portal_window_session.py`: `PortalWindowSession` + `PortalRemoteDesktopInput` 구현 (GNOME 네이티브 창 선택 UI 호출, `pad caps` 리사이즈 감지, `EOS`/`Session.Closed` 시 무단 재팝업 금지 및 `window_closed` 전이, `release_all()` Stuck Key 방지).
   - `src/floating_ui/capture_pipewire.py`: `allowed_region` 강제 크롭 및 `coord_space` 메타데이터 추가.
2. **3모드 투명 오버레이 UI**
   - `src/floating_ui/overlay/annotation_window.py`, `src/floating_ui/overlay/manager.py`:
     - `window` 모드: `CursorWindow` 숨김(CPU 0%) + 상단 중앙 초슬림 상태 필(`🔒 창 공유`) + `annotate()` 토스트 폴백.
     - `region` 모드: 허용 영역 점선 시안 프레임(`🔒 공유 영역`) + Cairo `clip()` 및 텍스트 클램핑.
3. **데몬·안전장치·MCP·CLI**
   - `src/floating_ui/safety.py`: `allowed_region` 화이트리스트(`OUT_OF_ALLOWED_REGION`), `bounds_version` 리사이즈 검증(`WINDOW_RESIZED`).
   - `src/floating_ui/daemon.py`, `src/floating_ui/mcp_server.py`: 신규 MCP 도구 **`set_share_scope`**(총 12개) 및 논블로킹 포털 승인(`APPROVAL_IN_PROGRESS`, `RESELECT_COOLDOWN`).
   - `src/floating_ui/cli_scope.py`, `pyproject.toml`: `floating-ui-scope` CLI 추가.

## 3. 실환경 MCP 직접 구동 검증 결과 (`PASS`)
실제 `floating-ui-mcp` (`stdio` JSON-RPC 2.0, `stdout` 오염 0건)를 구동하고 좌측 초록 타겟 창(`FloatingUI_SHARE_TARGET`)과 우측 마젠타 비공개 창(`PRIVATE_DO_NOT_SHARE`)을 나란히 띄워 검증했습니다.

| 검증 항목 | 실측 결과 | 판정 |
|---|---|---|
| **모니터 모드 비교 기준 (`1920×1080`)** | 초록 타겟 창 `8.165%` + 마젠타 비공개 창 `8.172%` 동시 캡처 | PASS |
| **`region` 모드 단일 창 격리 캡처** | 출력 `480×360`, 초록 타겟 창 **`97.932%`**, 마젠타 비공개 창 **`0.0% (0px)`** | PASS |
| **`region` 모드 클릭 정밀도 & 영역 외 차단** | 내부 클릭 `클릭: 1` (오차 **`0.0 px`**), 영역 외 +1px **`OUT_OF_ALLOWED_REGION`** 차단 | PASS |
| **`window` 모드 창 선택 UI 존재 실측** | `set_share_scope("window", reselect=True)` **71.5 ms** 논블로킹 반환, `AT-SPI2`로 `xdg-desktop-portal-gnome` 네이티브 창 선택 다이얼로그(`"원격 데스크톱"`, `"공유하려는 항목을 선택하십시오."`) 실존 확인 | PASS |
| **중복 승인 차단 & 안전 복귀** | 대기 중 재호출 **`APPROVAL_IN_PROGRESS`** 차단, `monitor` 복귀 시 대기 다이얼로그 자동 종료 | PASS |

### 검증 중 발견 및 수정 완료 결함 (2건)
1. `portal_window_session.py`: `RemoteDesktop` 결합 세션에서 `ScreenCast.SelectSources`에 `persist_mode` 전달 시 `InvalidArgument` 발생 → `persist_mode`를 `RemoteDesktop.SelectDevices`에만 유지하도록 수정 후 GNOME 창 선택 UI 정상 표시 확인.
2. `daemon.py`: `region` 모드 전환 직후 중심 좌표 클릭 시 물리 `uinput` 이동 누락 → 모드 전환 시 즉시 `move_abs` 동기화 및 `_rpc_click` 명시 좌표 강제 이동으로 수정 후 `0.0 px` 명중 확인.
