# 토큰 및 컨텍스트 효율성 실측 감사 리포트 (Floating_UI)

- **작성일시**: 2026-12-18
- **작성자**: Token Optimizer (`token-optimizer`)
- **감사 대상**:
  - `config/system_config.yaml`
  - `src/floating_ui/mcp_server.py`
  - `src/floating_ui/daemon.py`
  - `src/floating_ui/capture_pipewire.py`
  - `src/floating_ui/overlay/manager.py`
- **종합 판정**: **우수 (PASS — 권고 3건 전원 반영 및 재검증 완료)**

---

## 1. 감사 요약

1단계 전문가 회의(#10)에서 제시한 토큰 최적화 권고안(도구 통합, 스키마 압축, 기본 1280px WebP q=80 다운스케일링, ROI 크롭, MAD 기반 프레임 diff 중복 차단, `stdout` 무오염)이 2단계 구현물에 핵심적으로 반영되었음을 실측 확인했습니다.

| 감사 영역 | 실측 결과 | 목표 기준 | 판정 |
| :--- | :--- | :--- | :---: |
| `tools/list` 와이어 크기 (10개 도구) | **4,821 B** (~1,205 토큰) | ≤ 1,500 토큰 | **PASS** |
| 액션 도구 응답 JSON 크기 | **11 ~ 53 B** (~3 ~ 13 토큰) | ≤ 100 B | **PASS** |
| `capture_screen` 기본 크기 (1280px WebP q80) | **73.7 KB** (PNG 대비 **89.6% 절감**) | ≤ 100 KB, ≥ 70% 절감 | **PASS** |
| ROI 크롭 크기 (400×300 WebP q80) | **19.8 KB** (PNG 대비 **97.2% 절감**) | ≥ 80% 절감 | **PASS** |
| `skip_if_unchanged=True` 중복 차단 | 100,776 B → **129 B** (**99.87% 절감**) | 이미지 토큰 0 | **PASS** |
| MCP `stdout` 무오염 | JSON-RPC 외 출력 **0건** | 0건 | **PASS** |

---

## 2. MCP 도구 스키마 (`tools/list`) 실측 감사

`python3 -m floating_ui.mcp_server`를 실제 `stdio` JSON-RPC 2.0 파이프로 기동하여 `initialize` 및 `tools/list` 응답 와이어 바이트를 측정했습니다.

- `initialize` 응답: **185 B** (~46 토큰)
- `tools/list` 응답 (총 10개 도구): **4,821 B** (~1,205 토큰, 도구당 평균 ~120 토큰)
- `stderr` 로그 분리: `logs/floating_ui_mcp.log` 및 `stderr`(1줄)로 격리되어 `stdout` 오염 0건.

### 도구별 스키마 크기 분포

| 도구명 | 문자 수 (chars) | 추정 토큰 (~chars/4) | 통합·경량화 평가 |
| :--- | :---: | :---: | :--- |
| `capture_screen` | 1,081 | ~270 | ROI·포맷·품질·diff·그리드 옵션 포함, 1줄 설명 유지 |
| `annotate` | 802 | ~200 | `text`/`highlight`/`point`/`spotlight`/`clear` 5개 기능 단일 통합 |
| `move_cursor` | 543 | ~136 | 커서 이동 + 상태/라벨 갱신 통합 |
| `drag` | 456 | ~114 | 필수 좌표 4개 + 최소 옵션 |
| `click` | 420 | ~105 | 단일/더블/트리플/좌·우·중 클릭 통합 |
| `type_text` | 352 | ~88 | ASCII/한글 타이핑 + `submit` 옵션 |
| `press_key` | 347 | ~87 | 단일 키/조합 키 `oneOf` 지원 |
| `scroll` | 294 | ~74 | 수직/수평 + 선택 좌표 |
| `emergency_stop` | 264 | ~66 | `status`/`stop`/`resume` 단일 통합 |
| `get_screen_info` | 207 | ~52 | 인자 없는 경량 조회 |
| **합계 (10개)** | **4,787** (와이어 4,821 B) | **~1,205** | **우수** |

---

## 3. 액션 도구 응답 JSON 페이로드 감사

`mcp_server.py`의 `_compact_json()`이 `separators=(",", ":")`를 적용하여 공백을 제거하며, `daemon.py`의 각 RPC 핸들러도 최소 필수 키만 반환합니다.

| 도구명 | 대표 응답 JSON | 바이트 | 추정 토큰 | 비고 |
| :--- | :--- | :---: | :---: | :--- |
| `press_key` | `{"ok":true}` | 11 B | ~3 | 최적 |
| `type_text` | `{"ok":true,"len":12}` | 20 B | ~5 | 입력 원문 미반복 (우수) |
| `move_cursor` / `click` / `drag` / `scroll` | `{"ok":true,"pos":[960,540]}` | 27 B | ~7 | 최적 |
| `annotate` | `{"ok":true,"id":"ann-1","op":"text","active_count":1}` | 53 B | ~13 | 최적 |
| `capture_screen` (unchanged) | `{"ok":true,"unchanged":true,"hash":"...","orig_size":[1920,1080],"sent_size":[1280,720],"scale_x":1.5,"scale_y":1.5}` | 129 B | ~32 | 이미지 생략 |
| `capture_screen` (메타데이터) | `image_b64` 분리 후 메타 JSON | 169~173 B | ~43 | 좌표 매핑 정보 포함 |
| 에러 응답 (`OUT_OF_BOUNDS` 등) | `{"ok":false,"err":"OUT_OF_BOUNDS","msg":"..."}` | ~65 B | ~16 | 스택트레이스 미노출 |

---

## 4. `capture_screen` 이미지 인코딩·ROI·Diff 실측 벤치마크

1920×1080 해상도의 복합 데스크톱 UI(그라데이션 배경 + 코드 에디터 + 42행 텍스트 + 위젯 라벨)를 대상으로 `ScreenCaptureManager.capture_from_image()`를 실측했습니다.

| 시나리오 | 출력 해상도 | 원본 크기 (KB) | Base64 크기 (B) | PNG 대비 절감률 | 인코딩 시간 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| 원본 1920×1080 PNG (기준) | 1920×1080 | 707.9 KB | 966,528 B | 0.0% | 511.6 ms |
| 원본 1920×1080 WebP q=80 | 1920×1080 | 143.5 KB | 195,968 B | **79.7%** | 166.8 ms |
| **기본 1280px WebP q=80** | **1280×720** | **73.7 KB** | **100,592 B** | **89.6%** | **99.6 ms** |
| 경량 1024px WebP q=75 | 1024×576 | 41.3 KB | 56,340 B | **94.2%** | 73.0 ms |
| 폴백 1280px JPEG q=80 | 1280×720 | 111.1 KB | 151,672 B | **84.3%** | 37.1 ms |
| **ROI 400×300 WebP q=80** | **400×300** | **19.8 KB** | **27,020 B** | **97.2%** | **15.4 ms** |

### 프레임 Diff/해시 중복 차단 (`skip_if_unchanged=True`) 실측
- 1차 호출 페이로드: **100,776 B** (이미지 포함)
- 2차 동일 화면 호출 페이로드: **129 B** (`unchanged: true`, `image_b64` 생략) → **99.87% 절감** (비전 토큰 0 소비).
- 캐시 키에 `(include_overlay, parsed_region, max_width, fmt, show_grid)`가 포함되어 오버레이 표시/숨김 전환 시 오탐 없이 정상 재전송됩니다.

---

## 5. 발견된 개선 권고 항목 (3건)

치명적 토큰 누수는 없으나, 코드 정밀 감사 과정에서 아래 3건의 개선 지점을 발견하여 소유 워커에 전달합니다.

1. **[중간 / `@mcp-arch-expert`] `daemon.py:369` ROI 기본 다운스케일 생략 로직 우회**
   - **현상**: `daemon.py:369`에서 `max_width = int(params.get("max_width", self.config.capture.default_max_width))`로 항상 `1280`을 전달하므로, 사용자가 `region`만 지정하고 `max_width`를 생략했을 때 `capture_pipewire.py:603`의 ROI 무축소 조건(`if max_width is not None ...`)이 항상 참이 되어 너비 1280px 초과 ROI가 의도치 않게 다운스케일됩니다.
   - **권고**: `raw_mw = params.get("max_width"); max_width = int(raw_mw) if raw_mw is not None else None`으로 전달하여 전체 화면일 때만 `default_max_width`를 적용하도록 수정.

2. **[낮음 / `@env-sys-expert` · `@mcp-arch-expert`] `capture_pipewire.py:635` `diff_mad_threshold` 하드코딩 (Rule A 위반)**
   - **현상**: `config/system_config.yaml:18`에 `diff_mad_threshold: 0.005`가 정의되어 있으나, `ScreenCaptureManager.__init__`가 이를 받지 않고 `capture_pipewire.py:635`에 `0.005`를 하드코딩했습니다.
   - **권고**: `ScreenCaptureManager.__init__`에 `diff_mad_threshold: float = 0.005` 파라미터를 추가하고 `daemon.py:122`에서 `config.capture.diff_mad_threshold`를 주입.

3. **[낮음 / `@env-sys-expert`] `capture_pipewire.py:60` `_diff_cache` 크기 상한 미지정**
   - **현상**: 다양한 `region` 좌표로 반복 캡처하는 장기 디버깅 세션에서 `_diff_cache` 딕셔너리가 무한 증가할 수 있습니다.
   - **권고**: 최대 32개 엔트리(FIFO/LRU) 상한 적용.

---

## 6. 개선 권고 반영 재검증 결과 (#31, #32)

- **권고 1 (`daemon.py`)**: `max_width=None` 전달 시 광폭 ROI(1600×400)가 무축소(`[1600, 400]`)로 유지되고, 전체 화면 캡처 시에는 기본 `1280×720`으로 정상 다운스케일됨을 재검증 (**PASS**).
- **권고 2 (`capture_pipewire.py` · `daemon.py`)**: `config.capture.diff_mad_threshold`가 `ScreenCaptureManager.__init__`으로 정상 주입됨을 확인 (**PASS**).
- **권고 3 (`capture_pipewire.py`)**: `_diff_cache` `OrderedDict` LRU 상한(`diff_cache_max_size`, 기본 32) 적용 및 10회 연속 신규 ROI 캡처 시 상한(테스트 `max_size=4` → `len=4`) 준수 확인 (**PASS**).
