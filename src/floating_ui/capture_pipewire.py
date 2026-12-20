"""xdg-desktop-portal ScreenCast v5 + PipeWire + GStreamer 상주 화면 캡처 모듈.

GNOME Shell(Mutter Wayland) 환경에서 persist_mode=2(restore_token)를 통해
최초 1회 승인 이후 팝업 없이 최신 프레임을 저지연으로 추출합니다.
"""

from __future__ import annotations

import base64
from collections import OrderedDict
import hashlib
import io
import logging
import os
from pathlib import Path
import threading
import time
import uuid
from typing import Any

from PIL import Image, ImageDraw

logger = logging.getLogger(__name__)

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"


class ScreenCaptureManager:
    """PipeWire ScreenCast 상주 스트림 기반 화면 캡처 매니저."""

    def __init__(
        self,
        restore_token_path: str | Path,
        default_max_width: int = 1280,
        default_format: str = "webp",
        default_quality: int = 80,
        diff_mad_threshold: float = 0.005,
        diff_cache_max_size: int = 32,
        auto_reconnect: bool = True,
        reconnect_delay_sec: float = 1.0,
        max_reconnect_attempts: int = 5,
        portal_timeout_sec: float = 15.0,
        webp_method: int = 1,
        resize_filter: str = "bilinear",
    ) -> None:
        self._token_path = Path(restore_token_path).expanduser()
        self._default_max_width = int(default_max_width)
        self._default_format = str(default_format).lower()
        self._default_quality = int(default_quality)
        self._diff_mad_threshold = float(diff_mad_threshold)
        self._diff_cache_max_size = max(1, int(diff_cache_max_size))
        self._auto_reconnect = bool(auto_reconnect)
        self._reconnect_delay_sec = max(0.2, float(reconnect_delay_sec))
        self._max_reconnect_attempts = max(1, int(max_reconnect_attempts))
        self._portal_timeout_sec = max(2.0, float(portal_timeout_sec))
        self._webp_method = max(0, min(6, int(webp_method)))
        self._resize_filter = self._resolve_resampling(resize_filter)

        self._lock = threading.RLock()
        self._frame_cond = threading.Condition(self._lock)

        self._ready = False
        self._status = "idle"
        self._last_error: str | None = None

        self._latest_sample: Any = None
        self._latest_rgb: bytes | None = None
        self._latest_size: tuple[int, int] = (0, 0)
        self._frame_seq: int = 0
        self._latest_ts: float = 0.0

        # 캐시 키: (include_overlay, region_tuple, max_width, fmt, show_grid)
        # 값: (64x36 grayscale bytes, sha256_prefix, orig_size, sent_size)
        self._diff_cache: OrderedDict[
            tuple[Any, ...],
            tuple[bytes, str, tuple[int, int], tuple[int, int]],
        ] = OrderedDict()

        self._bus: Any = None
        self._session_handle: str | None = None
        self._session_closed_sub_id: int | None = None
        self._pw_fd: int | None = None
        self._pipeline: Any = None
        self._gst_bus: Any = None
        self._gst_bus_handler_id: int | None = None
        self._gst_initialized = False

        # 자동 재연결 및 세션 세대 관리
        self._stopping = False
        self._stop_event = threading.Event()
        self._session_generation: int = 0
        self._reconnecting = False
        self._reconnect_count: int = 0
        self._reconnect_thread: threading.Thread | None = None

    def is_ready(self) -> bool:
        with self._lock:
            return self._ready and self._pipeline is not None

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ready": self._ready,
                "status": self._status,
                "error": self._last_error,
                "frame_seq": self._frame_seq,
                "frame_size": list(self._latest_size),
                "auto_reconnect": self._auto_reconnect,
                "reconnecting": self._reconnecting,
                "reconnect_count": self._reconnect_count,
            }

    def get_frame_seq(self) -> int:
        with self._lock:
            return self._frame_seq

    def wait_new_frame(self, prev_seq: int, timeout_ms: int = 120) -> bool:
        """prev_seq 이후 새로운 PipeWire 프레임이 도착할 때까지 대기."""
        deadline = time.monotonic() + max(0.005, timeout_ms / 1000.0)
        with self._frame_cond:
            while self._frame_seq <= prev_seq:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._frame_cond.wait(timeout=remaining)
            return True

    def _load_restore_token(self) -> str | None:
        try:
            if self._token_path.is_file():
                token = self._token_path.read_text(encoding="utf-8").strip()
                return token or None
        except OSError as exc:
            logger.debug("restore_token 읽기 실패: %s", exc)
        return None

    def _save_restore_token(self, token: str) -> None:
        if not token:
            return
        try:
            self._token_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                str(self._token_path),
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                0o600,
            )
            try:
                os.write(fd, (token + "\n").encode("utf-8"))
            finally:
                os.close(fd)
        except OSError as exc:
            logger.warning("restore_token 저장 실패: %s", exc)

    def _clear_restore_token(self) -> None:
        try:
            if self._token_path.exists():
                self._token_path.unlink()
        except OSError:
            pass

    def _portal_request(
        self,
        bus: Any,
        method_name: str,
        params_variant: Any,
        expected_request_path: str,
        timeout_sec: float,
    ) -> tuple[int, dict[str, Any]]:
        """xdg-desktop-portal 비동기 Request::Response 패턴을 동기적으로 대기."""
        from gi.repository import Gio, GLib  # type: ignore[import-untyped]

        result_box: dict[str, Any] = {}
        done_event = threading.Event()
        sub_id_holder: list[int] = []

        def on_response(
            _conn: Any,
            _sender: str,
            _obj_path: str,
            _iface: str,
            _sig: str,
            parameters: Any,
        ) -> None:
            response_code, results = parameters.unpack()
            result_box["code"] = int(response_code)
            result_box["results"] = dict(results)
            done_event.set()

        sub_id = bus.signal_subscribe(
            PORTAL_BUS_NAME,
            REQUEST_IFACE,
            "Response",
            expected_request_path,
            None,
            Gio.DBusSignalFlags.NO_MATCH_RULE,
            on_response,
        )
        sub_id_holder.append(sub_id)

        try:
            ret = bus.call_sync(
                PORTAL_BUS_NAME,
                PORTAL_OBJECT_PATH,
                SCREENCAST_IFACE,
                method_name,
                params_variant,
                None,
                Gio.DBusCallFlags.NONE,
                int(timeout_sec * 1000),
                None,
            )
            actual_path = ret.unpack()[0]
            if actual_path != expected_request_path:
                bus.signal_unsubscribe(sub_id_holder[0])
                sub_id_holder[0] = bus.signal_subscribe(
                    PORTAL_BUS_NAME,
                    REQUEST_IFACE,
                    "Response",
                    actual_path,
                    None,
                    Gio.DBusSignalFlags.NO_MATCH_RULE,
                    on_response,
                )

            # 메인루프가 돌지 않는 스레드/컨텍스트에서도 시그널을 수신하도록 GLib 컨텍스트 펌핑
            ctx = GLib.MainContext.default()
            deadline = time.monotonic() + timeout_sec
            while not done_event.is_set():
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"ScreenCast 포털 {method_name} 응답 타임아웃 ({timeout_sec}s)"
                    )
                if ctx.pending():
                    ctx.iteration(False)
                else:
                    done_event.wait(timeout=0.02)
            return result_box["code"], result_box["results"]
        finally:
            if sub_id_holder:
                try:
                    bus.signal_unsubscribe(sub_id_holder[0])
                except Exception:
                    pass

    def _start_portal_session(
        self,
        timeout_sec: float,
        use_restore_token: bool,
    ) -> tuple[Any, str, int, int]:
        """ScreenCast v5 포털 세션을 열고 (bus, session_handle, node_id, pw_fd) 반환."""
        import gi  # type: ignore[import-untyped]

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib  # type: ignore[import-untyped]

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        unique_name = bus.get_unique_name().lstrip(":").replace(".", "_")

        def req_path(token: str) -> str:
            return f"/org/freedesktop/portal/desktop/request/{unique_name}/{token}"

        # 1. CreateSession
        t1 = f"fui_create_{uuid.uuid4().hex[:8]}"
        s_tok = f"fui_sess_{uuid.uuid4().hex[:8]}"
        code, res = self._portal_request(
            bus,
            "CreateSession",
            GLib.Variant(
                "(a{sv})",
                (
                    {
                        "handle_token": GLib.Variant("s", t1),
                        "session_handle_token": GLib.Variant("s", s_tok),
                    },
                ),
            ),
            req_path(t1),
            timeout_sec=min(timeout_sec, 10.0),
        )
        if code != 0 or "session_handle" not in res:
            raise RuntimeError(f"CreateSession 실패 (code={code})")
        session_handle = str(res["session_handle"])

        # 2. SelectSources (MONITOR=1, cursor_mode=EMBEDDED=2, persist_mode=2)
        t2 = f"fui_select_{uuid.uuid4().hex[:8]}"
        select_opts: dict[str, Any] = {
            "handle_token": GLib.Variant("s", t2),
            "types": GLib.Variant("u", 1),
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", 2),
            "persist_mode": GLib.Variant("u", 2),
        }
        if use_restore_token:
            saved_token = self._load_restore_token()
            if saved_token:
                select_opts["restore_token"] = GLib.Variant("s", saved_token)

        code, _res = self._portal_request(
            bus,
            "SelectSources",
            GLib.Variant("(oa{sv})", (session_handle, select_opts)),
            req_path(t2),
            timeout_sec=min(timeout_sec, 10.0),
        )
        if code != 0:
            raise RuntimeError(f"SelectSources 실패 (code={code})")

        # 3. Start (최초 1회 사용자 승인 팝업 발생 가능)
        t3 = f"fui_start_{uuid.uuid4().hex[:8]}"
        code, res = self._portal_request(
            bus,
            "Start",
            GLib.Variant(
                "(osa{sv})",
                (session_handle, "", {"handle_token": GLib.Variant("s", t3)}),
            ),
            req_path(t3),
            timeout_sec=timeout_sec,
        )
        if code != 0:
            raise RuntimeError(f"ScreenCast Start 거부 또는 실패 (code={code})")

        new_token = res.get("restore_token")
        if isinstance(new_token, str) and new_token:
            self._save_restore_token(new_token)

        streams = res.get("streams") or []
        if not streams:
            raise RuntimeError("ScreenCast Start 응답에 스트림이 없습니다.")
        node_id = int(streams[0][0])

        # 4. OpenPipeWireRemote -> Unix FD 수신
        ret, fd_list = bus.call_with_unix_fd_list_sync(
            PORTAL_BUS_NAME,
            PORTAL_OBJECT_PATH,
            SCREENCAST_IFACE,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (session_handle, {})),
            None,
            Gio.DBusCallFlags.NONE,
            10000,
            None,
            None,
        )
        fd_idx = int(ret.unpack()[0])
        pw_fd = int(fd_list.steal_fds()[fd_idx])

        return bus, session_handle, node_id, pw_fd

    def _start_gstreamer(self, pw_fd: int, node_id: int, generation: int) -> None:
        import gi  # type: ignore[import-untyped]

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst  # type: ignore[import-untyped]

        if not self._gst_initialized:
            Gst.init(None)
            self._gst_initialized = True

        pipeline_desc = (
            f"pipewiresrc fd={pw_fd} path={node_id} do-timestamp=true "
            "keepalive-time=1000 ! videoconvert ! "
            "video/x-raw,format=RGB ! "
            "appsink name=sink emit-signals=true max-buffers=2 drop=true sync=false"
        )
        pipeline = Gst.parse_launch(pipeline_desc)
        sink = pipeline.get_by_name("sink")
        if sink is None:
            raise RuntimeError("GStreamer appsink 생성 실패")

        sink.connect("new-sample", self._on_new_sample)
        sink.connect("eos", lambda _s: self._on_stream_lost("appsink_eos", generation))

        gst_bus = pipeline.get_bus()
        gst_bus_handler_id: int | None = None
        if gst_bus is not None:
            gst_bus.add_signal_watch()
            gst_bus_handler_id = gst_bus.connect(
                "message",
                self._on_gst_bus_message,
                generation,
            )

        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            if gst_bus is not None:
                try:
                    if gst_bus_handler_id is not None:
                        gst_bus.disconnect(gst_bus_handler_id)
                    gst_bus.remove_signal_watch()
                except Exception:
                    pass
            pipeline.set_state(Gst.State.NULL)
            raise RuntimeError("GStreamer 파이프라인 PLAYING 전환 실패")

        with self._lock:
            self._pipeline = pipeline
            self._gst_bus = gst_bus
            self._gst_bus_handler_id = gst_bus_handler_id

    def _on_gst_bus_message(self, _bus: Any, message: Any, generation: int) -> None:
        from gi.repository import Gst  # type: ignore[import-untyped]

        mtype = message.type
        if mtype == Gst.MessageType.EOS:
            self._on_stream_lost("gstreamer_eos", generation)
        elif mtype == Gst.MessageType.ERROR:
            err, _dbg = message.parse_error()
            self._on_stream_lost(f"gstreamer_error:{err}", generation)

    def _on_portal_session_closed(
        self,
        _conn: Any,
        _sender: str,
        _obj_path: str,
        _iface: str,
        _sig: str,
        _parameters: Any,
        generation: int,
    ) -> None:
        self._on_stream_lost("portal_session_closed", generation)

    def _on_stream_lost(self, reason: str, expected_generation: int) -> None:
        """PipeWire EOS/ERROR 또는 포털 Session.Closed 감지 시 즉시 무효화 후 자동 재연결."""
        should_spawn = False
        with self._lock:
            if self._stopping or expected_generation != self._session_generation:
                return
            self._ready = False
            self._latest_sample = None
            self._latest_rgb = None
            self._diff_cache.clear()
            self._last_error = reason
            if self._auto_reconnect and not self._reconnecting:
                self._status = "reconnecting"
                self._reconnecting = True
                should_spawn = True
            elif not self._auto_reconnect:
                self._status = "disconnected"

        logger.warning(
            "PipeWire ScreenCast 스트림 종료 감지 (reason=%s, auto_reconnect=%s)",
            reason,
            self._auto_reconnect,
        )
        if should_spawn:
            self._reconnect_thread = threading.Thread(
                target=self._reconnect_loop,
                args=(reason,),
                name="capture-reconnect",
                daemon=True,
            )
            self._reconnect_thread.start()

    def _reconnect_loop(self, reason: str) -> None:
        """restore_token 기반 비차단 지수 백오프 자동 재연결 루프 (무단 팝업 방지)."""
        try:
            self._cleanup_stream(reset_status=False)
            delay = self._reconnect_delay_sec
            for attempt in range(1, self._max_reconnect_attempts + 1):
                if self._stop_event.wait(timeout=delay):
                    return
                with self._lock:
                    if self._stopping:
                        return
                if self._load_restore_token() is None:
                    logger.warning(
                        "restore_token이 없어 자동 재연결을 중단합니다 (reason=%s).",
                        reason,
                    )
                    with self._lock:
                        self._status = "disconnected"
                        self._last_error = f"{reason} (no restore_token)"
                    return

                logger.info(
                    "PipeWire ScreenCast 자동 재연결 시도 %d/%d (reason=%s)...",
                    attempt,
                    self._max_reconnect_attempts,
                    reason,
                )
                ok = self.start(
                    timeout_sec=self._portal_timeout_sec,
                    restore_token_only=True,
                )
                if ok:
                    with self._lock:
                        self._reconnect_count += 1
                    logger.info(
                        "PipeWire ScreenCast 자동 재연결 성공 (누적 %d회).",
                        self._reconnect_count,
                    )
                    return
                delay = min(delay * 2.0, 10.0)

            logger.error(
                "PipeWire ScreenCast 자동 재연결 %d회 모두 실패 (reason=%s).",
                self._max_reconnect_attempts,
                reason,
            )
            with self._lock:
                if not self._stopping:
                    self._status = "disconnected"
        finally:
            with self._lock:
                self._reconnecting = False

    @staticmethod
    def _resolve_resampling(name: str) -> Any:
        key = str(name or "bilinear").strip().lower()
        mapping = {
            "nearest": Image.Resampling.NEAREST,
            "bilinear": Image.Resampling.BILINEAR,
            "bicubic": Image.Resampling.BICUBIC,
            "lanczos": Image.Resampling.LANCZOS,
        }
        return mapping.get(key, Image.Resampling.BILINEAR)

    def _on_new_sample(self, sink: Any) -> Any:
        """Zero-copy 샘플 참조 갱신 (실제 RGB 버퍼 매핑은 capture() 호출 시 온디맨드 수행)."""
        from gi.repository import Gst  # type: ignore[import-untyped]

        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK

        caps = sample.get_caps()
        if caps is None or caps.get_size() == 0:
            return Gst.FlowReturn.OK

        struct_caps = caps.get_structure(0)
        width = int(struct_caps.get_value("width"))
        height = int(struct_caps.get_value("height"))

        with self._frame_cond:
            self._latest_sample = sample
            self._latest_rgb = None
            self._latest_size = (width, height)
            self._frame_seq += 1
            self._latest_ts = time.monotonic()
            self._frame_cond.notify_all()
        return Gst.FlowReturn.OK

    @staticmethod
    def _extract_rgb_from_sample(sample: Any) -> tuple[bytes, int, int] | None:
        from gi.repository import Gst  # type: ignore[import-untyped]

        buf = sample.get_buffer()
        caps = sample.get_caps()
        if buf is None or caps is None or caps.get_size() == 0:
            return None
        struct_caps = caps.get_structure(0)
        width = int(struct_caps.get_value("width"))
        height = int(struct_caps.get_value("height"))
        ok, map_info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return None
        try:
            raw = bytes(map_info.data)
        finally:
            buf.unmap(map_info)
        expected = width * height * 3
        if len(raw) < expected:
            return None
        return raw[:expected], width, height

    def start(
        self,
        timeout_sec: float | None = None,
        restore_token_only: bool = False,
    ) -> bool:
        """ScreenCast 포털 세션 및 GStreamer 파이프라인을 시작합니다.

        restore_token 만료 등으로 실패 시 토큰을 초기화하고 1회 재시도하며,
        restore_token_only=True(자동 재연결)일 때는 팝업 스팸 방지를 위해 토큰 기반만 시도합니다.
        """
        eff_timeout = (
            float(timeout_sec) if timeout_sec is not None else self._portal_timeout_sec
        )
        with self._lock:
            if self._ready and self._pipeline is not None:
                return True
            self._stopping = False
            self._stop_event.clear()
            self._status = "starting"
            self._last_error = None

        has_token = self._load_restore_token() is not None
        if restore_token_only:
            if not has_token:
                with self._lock:
                    self._ready = False
                    self._status = "disconnected"
                    self._last_error = "restore_token 없음"
                return False
            attempts = [True]
        else:
            attempts = [True, False] if has_token else [False]

        last_exc: Exception | None = None
        for use_tok in attempts:
            try:
                bus, session_handle, node_id, pw_fd = self._start_portal_session(
                    timeout_sec=eff_timeout,
                    use_restore_token=use_tok,
                )
                with self._lock:
                    self._session_generation += 1
                    gen = self._session_generation
                    self._bus = bus
                    self._session_handle = session_handle
                    self._pw_fd = pw_fd

                # 포털 Session.Closed 시그널 구독 (상단 바 공유 중지 등 즉시 감지)
                try:
                    from gi.repository import Gio  # type: ignore[import-untyped]

                    sub_id = bus.signal_subscribe(
                        PORTAL_BUS_NAME,
                        SESSION_IFACE,
                        "Closed",
                        session_handle,
                        None,
                        Gio.DBusSignalFlags.NONE,
                        lambda c, s, o, i, sig, p, g=gen: self._on_portal_session_closed(
                            c, s, o, i, sig, p, g
                        ),
                    )
                    with self._lock:
                        self._session_closed_sub_id = sub_id
                except Exception as sub_exc:
                    logger.debug("Session.Closed 시그널 구독 생략: %s", sub_exc)

                prev_seq = self.get_frame_seq()
                self._start_gstreamer(pw_fd=pw_fd, node_id=node_id, generation=gen)

                # 첫 프레임 수신 최대 2초 대기
                self.wait_new_frame(prev_seq, timeout_ms=2000)

                with self._lock:
                    self._ready = True
                    self._status = "ready"
                    self._last_error = None
                logger.info(
                    "PipeWire ScreenCast 캡처 시작 완료 (node_id=%d, size=%s, gen=%d)",
                    node_id,
                    self._latest_size,
                    gen,
                )
                return True
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "ScreenCast 시작 실패 (use_restore_token=%s): %s", use_tok, exc
                )
                self._cleanup_stream(reset_status=False)
                # 명시적 포털 거부 시에만 restore_token 삭제 (일시적 타임아웃/PipeWire 재시작은 보존)
                if use_tok and not restore_token_only and "거부" in str(exc):
                    self._clear_restore_token()

        with self._lock:
            self._ready = False
            self._status = "error"
            self._last_error = str(last_exc) if last_exc else "unknown error"
        return False

    def _cleanup_stream(self, reset_status: bool = True) -> None:
        """현재 GStreamer 파이프라인·FD·DBus 세션만 정리 (재연결 루프와 공용)."""
        with self._lock:
            self._session_generation += 1
            pipeline = self._pipeline
            self._pipeline = None
            gst_bus = self._gst_bus
            gst_bus_handler_id = self._gst_bus_handler_id
            self._gst_bus = None
            self._gst_bus_handler_id = None
            pw_fd = self._pw_fd
            self._pw_fd = None
            bus = self._bus
            session_handle = self._session_handle
            sub_id = self._session_closed_sub_id
            self._bus = None
            self._session_handle = None
            self._session_closed_sub_id = None
            self._ready = False
            self._latest_sample = None
            self._latest_rgb = None
            self._diff_cache.clear()
            if reset_status and self._status != "error":
                self._status = "stopped"

        if gst_bus is not None:
            try:
                if gst_bus_handler_id is not None:
                    gst_bus.disconnect(gst_bus_handler_id)
                gst_bus.remove_signal_watch()
            except Exception:
                pass

        if pipeline is not None:
            try:
                from gi.repository import Gst  # type: ignore[import-untyped]

                pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass

        if pw_fd is not None:
            try:
                os.close(pw_fd)
            except OSError:
                pass

        if bus is not None and sub_id is not None:
            try:
                bus.signal_unsubscribe(sub_id)
            except Exception:
                pass

        if bus is not None and session_handle is not None:
            try:
                from gi.repository import Gio  # type: ignore[import-untyped]

                bus.call_sync(
                    PORTAL_BUS_NAME,
                    session_handle,
                    SESSION_IFACE,
                    "Close",
                    None,
                    None,
                    Gio.DBusCallFlags.NONE,
                    2000,
                    None,
                )
            except Exception:
                pass

    def stop(self) -> None:
        """GStreamer 파이프라인, PipeWire FD, 포털 세션 및 자동 재연결을 안전하게 종료."""
        with self._lock:
            self._stopping = True
            self._stop_event.set()
        self._cleanup_stream(reset_status=True)

    @staticmethod
    def _parse_region(
        region: dict[str, int] | list[int] | tuple[int, int, int, int] | None,
        orig_w: int,
        orig_h: int,
    ) -> tuple[int, int, int, int] | None:
        if region is None:
            return None
        if isinstance(region, dict):
            x = int(region.get("x", 0))
            y = int(region.get("y", 0))
            w = int(region.get("width", region.get("w", 0)))
            h = int(region.get("height", region.get("h", 0)))
        else:
            x, y, w, h = (int(v) for v in region)

        if w <= 0 or h <= 0:
            raise ValueError("region의 width/height는 1 이상이어야 합니다.")
        x1 = max(0, min(orig_w - 1, x))
        y1 = max(0, min(orig_h - 1, y))
        x2 = max(x1 + 1, min(orig_w, x + w))
        y2 = max(y1 + 1, min(orig_h, y + h))
        return (x1, y1, x2 - x1, y2 - y1)

    @staticmethod
    def _draw_coord_grid(
        img: Image.Image,
        step: int = 200,
        origin_x: int = 0,
        origin_y: int = 0,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
    ) -> Image.Image:
        """디버깅용 반투명 좌표 그리드 및 원본 논리/로컬 좌표 눈금 라벨을 오버레이."""
        base = img.convert("RGBA")
        overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        w, h = base.size
        sx = scale_x if scale_x > 0 else 1.0
        sy = scale_y if scale_y > 0 else 1.0
        span_x = max(1, int(round(w * sx)))
        span_y = max(1, int(round(h * sy)))

        line_color = (56, 189, 248, 110)
        bg_color = (15, 23, 42, 185)
        text_color = (248, 250, 252, 235)

        first_x = ((origin_x // step) + 1) * step
        for lx in range(first_x, origin_x + span_x, step):
            px = int(round((lx - origin_x) / sx))
            if 0 < px < w:
                draw.line([(px, 0), (px, h)], fill=line_color, width=1)
                label = str(lx)
                box_w = max(28, len(label) * 7 + 8)
                draw.rectangle([(px + 2, 2), (min(w - 1, px + 2 + box_w), 16)], fill=bg_color)
                draw.text((px + 4, 3), label, fill=text_color)

        first_y = ((origin_y // step) + 1) * step
        for ly in range(first_y, origin_y + span_y, step):
            py = int(round((ly - origin_y) / sy))
            if 0 < py < h:
                draw.line([(0, py), (w, py)], fill=line_color, width=1)
                label = str(ly)
                box_w = max(28, len(label) * 7 + 8)
                draw.rectangle([(2, py + 2), (min(w - 1, 2 + box_w), py + 16)], fill=bg_color)
                draw.text((4, py + 3), label, fill=text_color)

        return Image.alpha_composite(base, overlay).convert("RGB")

    @staticmethod
    def _compute_fingerprint(img: Image.Image) -> tuple[bytes, str]:
        thumb = img.convert("L").resize((64, 36), Image.Resampling.BILINEAR)
        raw = thumb.tobytes()
        digest = hashlib.sha256(raw).hexdigest()[:16]
        return raw, digest

    @staticmethod
    def _mad_ratio(prev_bytes: bytes, curr_bytes: bytes) -> float:
        if len(prev_bytes) != len(curr_bytes) or not curr_bytes:
            return 1.0
        total_diff = sum(abs(a - b) for a, b in zip(prev_bytes, curr_bytes))
        return total_diff / (len(curr_bytes) * 255.0)

    def _encode_image(
        self,
        img: Image.Image,
        fmt: str,
        quality: int,
    ) -> tuple[bytes, str]:
        buf = io.BytesIO()
        req_fmt = fmt.lower()
        if req_fmt == "webp":
            try:
                img.save(buf, format="WEBP", quality=quality, method=self._webp_method)
                return buf.getvalue(), "image/webp"
            except Exception:
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=quality, optimize=True)
                return buf.getvalue(), "image/jpeg"
        if req_fmt in ("jpg", "jpeg"):
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue(), "image/jpeg"
        if req_fmt == "png":
            img.save(buf, format="PNG", optimize=True)
            return buf.getvalue(), "image/png"
        raise ValueError(f"지원하지 않는 이미지 포맷입니다: {fmt!r}")

    def capture_from_image(
        self,
        img: Image.Image,
        region: dict[str, int] | list[int] | tuple[int, int, int, int] | None = None,
        include_overlay: bool = False,
        max_width: int | None = None,
        fmt: str | None = None,
        quality: int | None = None,
        skip_if_unchanged: bool = True,
        show_grid: bool = False,
        save_path: str | None = None,
        allowed_region: dict[str, int] | list[int] | tuple[int, int, int, int] | None = None,
        coord_space: str | None = None,
    ) -> dict[str, Any]:
        """PIL Image로부터 허용 영역 격리·크롭·리사이즈·diff·인코딩을 수행 (단위 테스트 및 내부 공용)."""
        eff_fmt = (fmt or self._default_format).lower()
        eff_quality = int(quality if quality is not None else self._default_quality)
        eff_max_width = (
            int(max_width) if max_width is not None else self._default_max_width
        )

        full_w, full_h = img.size
        work = img.convert("RGB")

        parsed_allowed = self._parse_region(allowed_region, full_w, full_h)
        if parsed_allowed is not None:
            ax, ay, aw, ah = parsed_allowed
            work = work.crop((ax, ay, ax + aw, ay + ah))
            orig_w, orig_h = work.size
            eff_coord_space = coord_space or "region_local"
        else:
            orig_w, orig_h = full_w, full_h
            eff_coord_space = coord_space or "screen_logical"

        parsed_region = self._parse_region(region, orig_w, orig_h)

        if parsed_region is not None:
            rx, ry, rw, rh = parsed_region
            work = work.crop((rx, ry, rx + rw, ry + rh))
            # ROI 크롭은 기본 다운스케일 생략 (명시적 max_width 지정 시에만 축소)
            if max_width is not None and eff_max_width > 0 and work.width > eff_max_width:
                new_h = max(1, round(work.height * (eff_max_width / work.width)))
                work = work.resize((eff_max_width, new_h), self._resize_filter)
        else:
            if eff_max_width > 0 and work.width > eff_max_width:
                new_h = max(1, round(work.height * (eff_max_width / work.width)))
                work = work.resize((eff_max_width, new_h), self._resize_filter)

        sent_w, sent_h = work.size
        base_w = parsed_region[2] if parsed_region else orig_w
        base_h = parsed_region[3] if parsed_region else orig_h
        scale_x = round(base_w / max(1, sent_w), 4)
        scale_y = round(base_h / max(1, sent_h), 4)

        if show_grid:
            grid_ox = parsed_region[0] if parsed_region else 0
            grid_oy = parsed_region[1] if parsed_region else 0
            work = self._draw_coord_grid(
                work,
                origin_x=grid_ox,
                origin_y=grid_oy,
                scale_x=base_w / max(1, sent_w),
                scale_y=base_h / max(1, sent_h),
            )

        thumb_bytes, img_hash = self._compute_fingerprint(work)
        cache_key = (
            bool(include_overlay),
            parsed_allowed,
            parsed_region,
            eff_max_width if parsed_region is None else max_width,
            eff_fmt,
            bool(show_grid),
        )

        with self._lock:
            prev = self._diff_cache.get(cache_key)
            if (
                skip_if_unchanged
                and save_path is None
                and prev is not None
                and self._mad_ratio(prev[0], thumb_bytes) < self._diff_mad_threshold
            ):
                self._diff_cache.move_to_end(cache_key)
                return {
                    "ok": True,
                    "unchanged": True,
                    "hash": img_hash,
                    "orig_size": [orig_w, orig_h],
                    "sent_size": [sent_w, sent_h],
                    "scale_x": scale_x,
                    "scale_y": scale_y,
                    "coord_space": eff_coord_space,
                }
            self._diff_cache[cache_key] = (
                thumb_bytes,
                img_hash,
                (orig_w, orig_h),
                (sent_w, sent_h),
            )
            self._diff_cache.move_to_end(cache_key)
            while len(self._diff_cache) > self._diff_cache_max_size:
                self._diff_cache.popitem(last=False)

        raw_bytes, mime_type = self._encode_image(work, eff_fmt, eff_quality)
        if save_path:
            out_path = Path(save_path).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(raw_bytes)

        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return {
            "ok": True,
            "unchanged": False,
            "image_b64": b64,
            "mime_type": mime_type,
            "orig_size": [orig_w, orig_h],
            "sent_size": [sent_w, sent_h],
            "scale_x": scale_x,
            "scale_y": scale_y,
            "hash": img_hash,
            "bytes": len(raw_bytes),
            "coord_space": eff_coord_space,
        }

    def capture(
        self,
        region: dict[str, int] | list[int] | tuple[int, int, int, int] | None = None,
        include_overlay: bool = False,
        max_width: int | None = None,
        fmt: str | None = None,
        quality: int | None = None,
        skip_if_unchanged: bool = True,
        show_grid: bool = False,
        save_path: str | None = None,
        allowed_region: dict[str, int] | list[int] | tuple[int, int, int, int] | None = None,
        coord_space: str | None = None,
    ) -> dict[str, Any]:
        """PipeWire 상주 스트림의 최신 프레임에서 스크린샷을 추출합니다."""
        with self._lock:
            if not self._ready or (self._latest_sample is None and self._latest_rgb is None):
                return {
                    "ok": False,
                    "err": "CAPTURE_NOT_READY",
                    "status": self._status,
                    "error": self._last_error or "ScreenCast 스트림이 준비되지 않았습니다.",
                }
            sample = self._latest_sample
            rgb = self._latest_rgb
            width, height = self._latest_size

        if rgb is None and sample is not None:
            extracted = self._extract_rgb_from_sample(sample)
            if extracted is None:
                return {
                    "ok": False,
                    "err": "CAPTURE_NOT_READY",
                    "status": self._status,
                    "error": "PipeWire 샘플 버퍼 매핑에 실패했습니다.",
                }
            rgb, width, height = extracted

        assert rgb is not None
        img = Image.frombytes("RGB", (width, height), rgb)
        return self.capture_from_image(
            img=img,
            region=region,
            include_overlay=include_overlay,
            max_width=max_width,
            fmt=fmt,
            quality=quality,
            skip_if_unchanged=skip_if_unchanged,
            show_grid=show_grid,
            save_path=save_path,
            allowed_region=allowed_region,
            coord_space=coord_space,
        )
