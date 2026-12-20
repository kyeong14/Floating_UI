"""xdg-desktop-portal RemoteDesktop v2 + ScreenCast v5 창(Window) 단위 결합 세션 모듈.

단일 session_handle에 RemoteDesktop(KEYBOARD|POINTER) + ScreenCast(WINDOW)를 결합하여:
- OS 컴포지터 레벨에서 선택된 단일 창만 격리 캡처 (PipeWire Zero-Copy Gst.Sample)
- 창 이동/리사이즈 시 Mutter 내부 변환을 통해 창-로컬 좌표(window_local)로 1:1 입력 주입
- 창 리사이즈(pad caps 변경) 실시간 감지 및 창 닫힘(EOS/Session.Closed) 시 무팝업 안전 정지
을 제공합니다.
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
from typing import Any, Callable

from PIL import Image, ImageDraw

from .input_uinput import (
    ASCII_CHAR_MAP,
    KEY_LEFTSHIFT,
    KEY_NAME_MAP,
    MOUSE_BUTTONS,
    UInputController,
)

logger = logging.getLogger(__name__)

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
REMOTEDESKTOP_IFACE = "org.freedesktop.portal.RemoteDesktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"
SESSION_IFACE = "org.freedesktop.portal.Session"


def _dispatch_glib(cb: Callable[..., Any] | None, *args: Any) -> None:
    if cb is None:
        return
    try:
        import sys
        from gi.repository import GLib  # type: ignore[import-untyped]

        gtk_running = False
        if "gi.repository.Gtk" in sys.modules:
            gtk_mod = sys.modules["gi.repository.Gtk"]
            gtk_running = bool(gtk_mod.main_level() > 0)

        if gtk_running or GLib.main_depth() > 0:
            def _run() -> bool:
                try:
                    cb(*args)
                except Exception as exc:
                    logger.error("PortalWindowSession 콜백 오류: %s", exc)
                return False

            GLib.idle_add(_run)
            return
    except Exception:
        pass
    try:
        cb(*args)
    except Exception as exc:
        logger.error("PortalWindowSession 콜백 오류: %s", exc)


class PortalWindowSession:
    """RemoteDesktop v2 + ScreenCast v5 (WINDOW) 결합 상주 세션."""

    def __init__(
        self,
        restore_token_path: str | Path,
        default_max_width: int = 1280,
        default_format: str = "webp",
        default_quality: int = 80,
        diff_mad_threshold: float = 0.005,
        diff_cache_max_size: int = 32,
        cursor_mode: int = 2,
        on_bounds_changed: Callable[[int, int], None] | None = None,
        on_session_closed: Callable[[str], None] | None = None,
    ) -> None:
        self._token_path = Path(restore_token_path).expanduser()
        self._default_max_width = int(default_max_width)
        self._default_format = str(default_format).lower()
        self._default_quality = int(default_quality)
        self._diff_mad_threshold = float(diff_mad_threshold)
        self._diff_cache_max_size = max(1, int(diff_cache_max_size))
        self._cursor_mode = int(cursor_mode)
        self._on_bounds_changed = on_bounds_changed
        self._on_session_closed = on_session_closed

        self._lock = threading.RLock()
        self._frame_cond = threading.Condition(self._lock)

        self._ready = False
        self._status = "idle"  # idle | starting | ready | window_closed | reapproval_required | error | stopped
        self._last_error: str | None = None

        # Zero-Copy: 최신 Gst.Sample 참조만 보관하고 capture() 시점에만 버퍼 map
        self._latest_sample: Any = None
        self._window_size: tuple[int, int] = (0, 0)
        self._frame_seq: int = 0
        self._latest_ts: float = 0.0

        self._diff_cache: OrderedDict[
            tuple[Any, ...],
            tuple[bytes, str, tuple[int, int], tuple[int, int]],
        ] = OrderedDict()

        self._bus: Any = None
        self._session_handle: str | None = None
        self._session_closed_sub_id: int | None = None
        self._stream_node_id: int | None = None
        self._mapping_id: str | None = None
        self._pw_fd: int | None = None
        self._pipeline: Any = None
        self._gst_initialized = False

    def is_ready(self) -> bool:
        with self._lock:
            return (
                self._ready
                and self._pipeline is not None
                and self._session_handle is not None
                and self._stream_node_id is not None
            )

    def get_window_size(self) -> tuple[int, int]:
        with self._lock:
            return self._window_size

    def get_frame_seq(self) -> int:
        with self._lock:
            return self._frame_seq

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ready": self.is_ready(),
                "status": self._status,
                "error": self._last_error,
                "frame_seq": self._frame_seq,
                "frame_size": list(self._window_size),
                "window_size": list(self._window_size),
                "stream_node_id": self._stream_node_id,
                "mapping_id": self._mapping_id,
                "coord_space": "window_local",
            }

    def get_portal_handle(self) -> tuple[Any, str, int]:
        """PortalRemoteDesktopInput용 (bus, session_handle, stream_node_id) 반환."""
        with self._lock:
            if (
                not self._ready
                or self._bus is None
                or self._session_handle is None
                or self._stream_node_id is None
            ):
                raise RuntimeError(
                    f"창 공유 세션이 준비되지 않았습니다 (status={self._status})"
                )
            return self._bus, self._session_handle, self._stream_node_id

    def wait_new_frame(self, prev_seq: int, timeout_ms: int = 120) -> bool:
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
            logger.debug("window restore_token 읽기 실패: %s", exc)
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
            logger.warning("window restore_token 저장 실패: %s", exc)

    def _clear_restore_token(self) -> None:
        try:
            if self._token_path.exists():
                self._token_path.unlink()
        except OSError:
            pass

    def _portal_request(
        self,
        bus: Any,
        iface_name: str,
        method_name: str,
        params_variant: Any,
        expected_request_path: str,
        timeout_sec: float,
    ) -> tuple[int, dict[str, Any]]:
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
                iface_name,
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

            ctx = GLib.MainContext.default()
            deadline = time.monotonic() + timeout_sec
            while not done_event.is_set():
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Portal {iface_name}.{method_name} 응답 타임아웃 ({timeout_sec}s)"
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

    def _handle_unexpected_close(self, reason: str) -> None:
        """창 닫힘 / PipeWire EOS / Session.Closed 처리 (자동 재팝업 절대 금지)."""
        with self._lock:
            was_ready = self._ready
            self._ready = False
            self._status = "window_closed"
            self._last_error = f"공유된 창 세션이 종료되었습니다 ({reason})"
            self._latest_sample = None
            self._diff_cache.clear()
        logger.warning("창 공유 세션 종료 감지 (reason=%s, 자동 재팝업 차단)", reason)
        self._teardown_resources(keep_status=True)
        if was_ready:
            _dispatch_glib(self._on_session_closed, reason)

    def _start_combined_portal(
        self,
        timeout_sec: float,
        use_restore_token: bool,
    ) -> tuple[Any, str, int, tuple[int, int], str | None, int, int | None]:
        """RemoteDesktop v2 + ScreenCast v5(WINDOW) 결합 세션 생성 및 PipeWire FD 반환."""
        import gi  # type: ignore[import-untyped]

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib  # type: ignore[import-untyped]

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        unique_name = bus.get_unique_name().lstrip(":").replace(".", "_")

        def req_path(token: str) -> str:
            return f"/org/freedesktop/portal/desktop/request/{unique_name}/{token}"

        # 1. RemoteDesktop.CreateSession
        t1 = f"fui_rd_create_{uuid.uuid4().hex[:8]}"
        s_tok = f"fui_rd_sess_{uuid.uuid4().hex[:8]}"
        code, res = self._portal_request(
            bus,
            REMOTEDESKTOP_IFACE,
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
            raise RuntimeError(f"RemoteDesktop.CreateSession 실패 (code={code})")
        session_handle = str(res["session_handle"])

        # Session.Closed 시그널 구독
        def on_session_closed_sig(
            _conn: Any,
            _sender: str,
            _obj_path: str,
            _iface: str,
            _sig: str,
            _params: Any,
        ) -> None:
            self._handle_unexpected_close("portal_session_closed")

        closed_sub_id = bus.signal_subscribe(
            PORTAL_BUS_NAME,
            SESSION_IFACE,
            "Closed",
            session_handle,
            None,
            Gio.DBusSignalFlags.NONE,
            on_session_closed_sig,
        )

        # 2. RemoteDesktop.SelectDevices (KEYBOARD=1 | POINTER=2 -> 3, persist_mode=2)
        t2 = f"fui_rd_dev_{uuid.uuid4().hex[:8]}"
        dev_opts: dict[str, Any] = {
            "handle_token": GLib.Variant("s", t2),
            "types": GLib.Variant("u", 3),
            "persist_mode": GLib.Variant("u", 2),
        }
        saved_token = self._load_restore_token() if use_restore_token else None
        if saved_token:
            dev_opts["restore_token"] = GLib.Variant("s", saved_token)

        code, _res = self._portal_request(
            bus,
            REMOTEDESKTOP_IFACE,
            "SelectDevices",
            GLib.Variant("(oa{sv})", (session_handle, dev_opts)),
            req_path(t2),
            timeout_sec=min(timeout_sec, 10.0),
        )
        if code != 0:
            bus.signal_unsubscribe(closed_sub_id)
            raise RuntimeError(f"RemoteDesktop.SelectDevices 실패 (code={code})")

        # 3. ScreenCast.SelectSources (WINDOW=2, multiple=False, cursor_mode=EMBEDDED=2)
        # 주의: xdg-desktop-portal 1.21+에서 RemoteDesktop 결합 세션의 ScreenCast.SelectSources에
        # persist_mode를 넘기면 InvalidArgument("Remote desktop sessions cannot persist")가 발생하므로 생략.
        t3 = f"fui_sc_src_{uuid.uuid4().hex[:8]}"
        src_opts: dict[str, Any] = {
            "handle_token": GLib.Variant("s", t3),
            "types": GLib.Variant("u", 2),
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", self._cursor_mode),
        }
        code, _res = self._portal_request(
            bus,
            SCREENCAST_IFACE,
            "SelectSources",
            GLib.Variant("(oa{sv})", (session_handle, src_opts)),
            req_path(t3),
            timeout_sec=min(timeout_sec, 10.0),
        )
        if code != 0:
            bus.signal_unsubscribe(closed_sub_id)
            raise RuntimeError(f"ScreenCast.SelectSources(WINDOW) 실패 (code={code})")

        # 4. RemoteDesktop.Start (GNOME 창 선택 UI 다이얼로그 표시 가능)
        t4 = f"fui_rd_start_{uuid.uuid4().hex[:8]}"
        try:
            code, res = self._portal_request(
                bus,
                REMOTEDESKTOP_IFACE,
                "Start",
                GLib.Variant(
                    "(osa{sv})",
                    (session_handle, "", {"handle_token": GLib.Variant("s", t4)}),
                ),
                req_path(t4),
                timeout_sec=timeout_sec,
            )
        except Exception:
            try:
                bus.signal_unsubscribe(closed_sub_id)
            except Exception:
                pass
            try:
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
            raise
        if code != 0:
            bus.signal_unsubscribe(closed_sub_id)
            try:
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
            raise RuntimeError(f"RemoteDesktop.Start 거부 또는 실패 (code={code})")

        new_token = res.get("restore_token")
        if isinstance(new_token, str) and new_token:
            self._save_restore_token(new_token)

        streams = res.get("streams") or []
        if not streams:
            bus.signal_unsubscribe(closed_sub_id)
            raise RuntimeError("RemoteDesktop.Start 응답에 창 스트림이 없습니다.")

        node_id = int(streams[0][0])
        s_props = dict(streams[0][1]) if len(streams[0]) > 1 else {}
        mapping_id = str(s_props["mapping_id"]) if "mapping_id" in s_props else None
        raw_size = s_props.get("size")
        init_size = (
            (int(raw_size[0]), int(raw_size[1]))
            if isinstance(raw_size, (tuple, list)) and len(raw_size) == 2
            else (0, 0)
        )

        # 5. ScreenCast.OpenPipeWireRemote -> Unix FD 수신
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

        return bus, session_handle, node_id, init_size, mapping_id, pw_fd, closed_sub_id

    def _start_gstreamer(self, pw_fd: int, node_id: int) -> None:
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

        # pad caps 변경 감지로 창 리사이즈 실시간 추적
        sink_pad = sink.get_static_pad("sink")
        if sink_pad is not None:
            sink_pad.connect("notify::caps", self._on_pad_caps_changed)

        # GStreamer Bus EOS / ERROR 감시 (창 닫힘 감지)
        gst_bus = pipeline.get_bus()
        if gst_bus is not None:
            gst_bus.add_signal_watch()
            gst_bus.connect("message::eos", self._on_gst_eos)
            gst_bus.connect("message::error", self._on_gst_error)

        ret = pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            pipeline.set_state(Gst.State.NULL)
            raise RuntimeError("GStreamer 파이프라인 PLAYING 전환 실패")

        self._pipeline = pipeline

    def _update_window_size(self, width: int, height: int) -> None:
        if width <= 0 or height <= 0:
            return
        changed = False
        with self._lock:
            if self._window_size != (width, height):
                self._window_size = (width, height)
                self._diff_cache.clear()
                changed = True
        if changed:
            logger.info("공유 창 크기 갱신: %dx%d", width, height)
            _dispatch_glib(self._on_bounds_changed, width, height)

    def _on_pad_caps_changed(self, pad: Any, _pspec: Any) -> None:
        caps = pad.get_current_caps()
        if caps is None or caps.get_size() == 0:
            return
        s = caps.get_structure(0)
        w = s.get_value("width")
        h = s.get_value("height")
        if w and h:
            self._update_window_size(int(w), int(h))

    def _on_gst_eos(self, _bus: Any, _msg: Any) -> None:
        self._handle_unexpected_close("pipewire_eos")

    def _on_gst_error(self, _bus: Any, msg: Any) -> None:
        err, _dbg = msg.parse_error()
        self._handle_unexpected_close(f"pipewire_error:{err}")

    def _on_new_sample(self, sink: Any) -> Any:
        from gi.repository import Gst  # type: ignore[import-untyped]

        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK

        caps = sample.get_caps()
        if caps is None or caps.get_size() == 0:
            return Gst.FlowReturn.OK

        s = caps.get_structure(0)
        width = int(s.get_value("width"))
        height = int(s.get_value("height"))

        size_changed = False
        with self._frame_cond:
            self._latest_sample = sample  # Zero-Copy 보관
            if width > 0 and height > 0 and self._window_size != (width, height):
                self._window_size = (width, height)
                self._diff_cache.clear()
                size_changed = True
            self._frame_seq += 1
            self._latest_ts = time.monotonic()
            self._frame_cond.notify_all()

        if size_changed:
            logger.info("공유 창 프레임 크기 변경: %dx%d", width, height)
            _dispatch_glib(self._on_bounds_changed, width, height)
        return Gst.FlowReturn.OK

    def start(self, timeout_sec: float = 30.0, force_reselect: bool = False) -> bool:
        """창 단위 결합 세션을 시작합니다.

        - force_reselect=False이고 기존 restore_token이 있으면 무팝업 복원 시도.
          복원 실패(창 닫힘/만료) 시 자동 재팝업 스팸 없이 status='reapproval_required'로 정지.
        - force_reselect=True이거나 토큰이 없으면 GNOME 네이티브 창 선택 다이얼로그 1회 표시.
        """
        with self._lock:
            if not force_reselect and self.is_ready():
                return True
            self._status = "starting"
            self._last_error = None

        if force_reselect:
            self._teardown_resources(keep_status=True)

        has_token = self._load_restore_token() is not None
        use_token = (not force_reselect) and has_token

        try:
            (
                bus,
                session_handle,
                node_id,
                init_size,
                mapping_id,
                pw_fd,
                closed_sub_id,
            ) = self._start_combined_portal(
                timeout_sec=timeout_sec,
                use_restore_token=use_token,
            )
            with self._lock:
                self._bus = bus
                self._session_handle = session_handle
                self._session_closed_sub_id = closed_sub_id
                self._stream_node_id = node_id
                self._mapping_id = mapping_id
                self._pw_fd = pw_fd
                if init_size[0] > 0 and init_size[1] > 0:
                    self._window_size = init_size

            self._start_gstreamer(pw_fd=pw_fd, node_id=node_id)
            self.wait_new_frame(0, timeout_ms=2000)

            with self._lock:
                self._ready = True
                self._status = "ready"
                self._last_error = None
                final_size = self._window_size

            if final_size[0] > 0 and final_size[1] > 0:
                _dispatch_glib(self._on_bounds_changed, final_size[0], final_size[1])

            logger.info(
                "창 단위 결합 세션 시작 완료 (node_id=%d, size=%s, mapping_id=%s)",
                node_id,
                final_size,
                mapping_id,
            )
            return True
        except Exception as exc:
            logger.warning(
                "창 단위 결합 세션 시작 실패 (use_token=%s, force_reselect=%s): %s",
                use_token,
                force_reselect,
                exc,
            )
            self._teardown_resources(keep_status=True)
            if use_token:
                # 만료된 토큰 삭제 후 자동 재팝업 금지 -> reapproval_required 상태 고정
                self._clear_restore_token()
                with self._lock:
                    self._ready = False
                    self._status = "reapproval_required"
                    self._last_error = f"창 공유 토큰 만료 (재선택 필요): {exc}"
            else:
                with self._lock:
                    self._ready = False
                    self._status = "error"
                    self._last_error = str(exc)
            return False

    def _teardown_resources(self, keep_status: bool = False) -> None:
        with self._lock:
            pipeline = self._pipeline
            self._pipeline = None
            pw_fd = self._pw_fd
            self._pw_fd = None
            bus = self._bus
            session_handle = self._session_handle
            sub_id = self._session_closed_sub_id
            self._bus = None
            self._session_handle = None
            self._session_closed_sub_id = None
            self._stream_node_id = None
            self._mapping_id = None
            self._latest_sample = None
            self._ready = False
            if not keep_status:
                self._status = "stopped"

        if pipeline is not None:
            try:
                from gi.repository import Gst  # type: ignore[import-untyped]

                gst_bus = pipeline.get_bus()
                if gst_bus is not None:
                    gst_bus.remove_signal_watch()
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
        self._teardown_resources(keep_status=False)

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

    @staticmethod
    def _encode_image(img: Image.Image, fmt: str, quality: int) -> tuple[bytes, str]:
        buf = io.BytesIO()
        req_fmt = fmt.lower()
        if req_fmt == "webp":
            try:
                img.save(buf, format="WEBP", quality=quality, method=1)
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
    ) -> dict[str, Any]:
        """PIL Image로부터 창-로컬 캡처·인코딩 수행 (단위 테스트 및 내부 공용)."""
        eff_fmt = (fmt or self._default_format).lower()
        eff_quality = int(quality if quality is not None else self._default_quality)
        eff_max_width = (
            int(max_width) if max_width is not None else self._default_max_width
        )

        orig_w, orig_h = img.size
        parsed_region = self._parse_region(region, orig_w, orig_h)

        work = img.convert("RGB")
        if parsed_region is not None:
            rx, ry, rw, rh = parsed_region
            work = work.crop((rx, ry, rx + rw, ry + rh))
            if max_width is not None and eff_max_width > 0 and work.width > eff_max_width:
                new_h = max(1, round(work.height * (eff_max_width / work.width)))
                work = work.resize((eff_max_width, new_h), Image.Resampling.BILINEAR)
        else:
            if eff_max_width > 0 and work.width > eff_max_width:
                new_h = max(1, round(work.height * (eff_max_width / work.width)))
                work = work.resize((eff_max_width, new_h), Image.Resampling.BILINEAR)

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
                    "coord_space": "window_local",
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
            "coord_space": "window_local",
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
    ) -> dict[str, Any]:
        """Zero-Copy 보관된 최신 Gst.Sample에서 창 스크린샷을 추출합니다."""
        with self._lock:
            if not self._ready or self._latest_sample is None:
                err_code = (
                    "WINDOW_CLOSED"
                    if self._status == "window_closed"
                    else (
                        "REAPPROVAL_REQUIRED"
                        if self._status == "reapproval_required"
                        else "CAPTURE_NOT_READY"
                    )
                )
                return {
                    "ok": False,
                    "err": err_code,
                    "status": self._status,
                    "error": self._last_error or "창 공유 스트림이 준비되지 않았습니다.",
                    "coord_space": "window_local",
                }
            sample = self._latest_sample

        from gi.repository import Gst  # type: ignore[import-untyped]

        buf = sample.get_buffer()
        caps = sample.get_caps()
        if buf is None or caps is None or caps.get_size() == 0:
            return {
                "ok": False,
                "err": "CAPTURE_NOT_READY",
                "status": self._status,
                "error": "유효한 프레임 버퍼가 없습니다.",
                "coord_space": "window_local",
            }

        s = caps.get_structure(0)
        width = int(s.get_value("width"))
        height = int(s.get_value("height"))

        ok, map_info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return {
                "ok": False,
                "err": "CAPTURE_NOT_READY",
                "status": self._status,
                "error": "프레임 버퍼 매핑 실패",
                "coord_space": "window_local",
            }
        try:
            expected = width * height * 3
            raw = bytes(map_info.data[:expected])
        finally:
            buf.unmap(map_info)

        img = Image.frombytes("RGB", (width, height), raw)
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
        )


class PortalRemoteDesktopInput:
    """PortalWindowSession의 RemoteDesktop v2 세션을 통한 창-로컬 입력 백엔드.

    InputBackend 프로토콜을 구현하며, 모든 마우스 좌표는 공유된 창의 로컬 좌표계
    [0..W_win-1, 0..H_win-1]로 NotifyPointerMotionAbsolute에 직접 전달됩니다.
    """

    coord_space: str = "window_local"

    def __init__(self, session: PortalWindowSession) -> None:
        self._session = session
        self._lock = threading.RLock()
        self._cursor_pos: tuple[int, int] = (0, 0)
        self._pressed_buttons: set[int] = set()
        self._pressed_keys: set[int] = set()

    @property
    def cursor_pos(self) -> tuple[int, int]:
        return self._cursor_pos

    def _call_rd(self, method: str, params: Any) -> None:
        from gi.repository import Gio  # type: ignore[import-untyped]

        bus, _session_handle, _node_id = self._session.get_portal_handle()
        bus.call_sync(
            PORTAL_BUS_NAME,
            PORTAL_OBJECT_PATH,
            REMOTEDESKTOP_IFACE,
            method,
            params,
            None,
            Gio.DBusCallFlags.NONE,
            2000,
            None,
        )

    @staticmethod
    def _resolve_button(button: str) -> int:
        key = button.strip().lower()
        if key not in MOUSE_BUTTONS:
            raise ValueError(f"지원하지 않는 마우스 버튼입니다: {button!r}")
        return MOUSE_BUTTONS[key]

    @staticmethod
    def _resolve_key(key_name: str) -> int:
        norm = key_name.strip().lower()
        if norm in KEY_NAME_MAP:
            return KEY_NAME_MAP[norm]
        raise ValueError(f"지원하지 않는 키 이름입니다: {key_name!r}")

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

    def _emit_button(self, btn_code: int, pressed: bool) -> None:
        from gi.repository import GLib  # type: ignore[import-untyped]

        _bus, session_handle, _node_id = self._session.get_portal_handle()
        self._call_rd(
            "NotifyPointerButton",
            GLib.Variant(
                "(oa{sv}iu)",
                (session_handle, {}, int(btn_code), 1 if pressed else 0),
            ),
        )
        if pressed:
            self._pressed_buttons.add(btn_code)
        else:
            self._pressed_buttons.discard(btn_code)

    def _emit_keycode(self, keycode: int, pressed: bool) -> None:
        from gi.repository import GLib  # type: ignore[import-untyped]

        _bus, session_handle, _node_id = self._session.get_portal_handle()
        self._call_rd(
            "NotifyKeyboardKeycode",
            GLib.Variant(
                "(oa{sv}iu)",
                (session_handle, {}, int(keycode), 1 if pressed else 0),
            ),
        )
        if pressed:
            self._pressed_keys.add(keycode)
        else:
            self._pressed_keys.discard(keycode)

    def move_abs(self, x: int, y: int) -> tuple[int, int]:
        from gi.repository import GLib  # type: ignore[import-untyped]

        with self._lock:
            _bus, session_handle, node_id = self._session.get_portal_handle()
            self._call_rd(
                "NotifyPointerMotionAbsolute",
                GLib.Variant(
                    "(oa{sv}udd)",
                    (session_handle, {}, int(node_id), float(x), float(y)),
                ),
            )
            self._cursor_pos = (int(x), int(y))
            return self._cursor_pos

    def mouse_down(self, button: str = "left") -> None:
        with self._lock:
            self._emit_button(self._resolve_button(button), True)

    def mouse_up(self, button: str = "left") -> None:
        with self._lock:
            self._emit_button(self._resolve_button(button), False)

    def click(
        self,
        button: str = "left",
        count: int = 1,
        modifiers: list[str] | None = None,
        hold_ms: int = 25,
        interval_ms: int = 55,
    ) -> None:
        if count < 1:
            raise ValueError("count는 1 이상이어야 합니다.")
        btn = self._resolve_button(button)
        mod_codes = [self._resolve_key(m) for m in (modifiers or [])]

        with self._lock:
            pressed_mods: list[int] = []
            try:
                for mc in mod_codes:
                    self._emit_keycode(mc, True)
                    pressed_mods.append(mc)
                if pressed_mods:
                    time.sleep(0.015)
                for i in range(count):
                    self._emit_button(btn, True)
                    time.sleep(max(0.005, hold_ms / 1000.0))
                    self._emit_button(btn, False)
                    if i + 1 < count:
                        time.sleep(max(0.01, interval_ms / 1000.0))
            finally:
                if btn in self._pressed_buttons:
                    try:
                        self._emit_button(btn, False)
                    except Exception:
                        self._pressed_buttons.discard(btn)
                for mc in reversed(pressed_mods):
                    try:
                        self._emit_keycode(mc, False)
                    except Exception:
                        self._pressed_keys.discard(mc)

    def scroll(self, dx: int = 0, dy: int = 0) -> None:
        from gi.repository import GLib  # type: ignore[import-untyped]

        with self._lock:
            _bus, session_handle, _node_id = self._session.get_portal_handle()
            # Portal NotifyPointerAxisDiscrete: axis=0(수직, 양수=아래), axis=1(수평)
            # 기존 UInputController(dy>0=위로)와 방향 일치시키기 위해 -dy 전달
            if dy:
                self._call_rd(
                    "NotifyPointerAxisDiscrete",
                    GLib.Variant("(oa{sv}ui)", (session_handle, {}, 0, -int(dy))),
                )
            if dx:
                self._call_rd(
                    "NotifyPointerAxisDiscrete",
                    GLib.Variant("(oa{sv}ui)", (session_handle, {}, 1, int(dx))),
                )

    def press_key(self, keys: list[str] | str, hold_ms: int = 50) -> None:
        codes = self._parse_keys(keys)
        with self._lock:
            pressed: list[int] = []
            try:
                for c in codes:
                    self._emit_keycode(c, True)
                    pressed.append(c)
                    if len(codes) > 1:
                        time.sleep(0.008)
                time.sleep(max(0.005, hold_ms / 1000.0))
            finally:
                for c in reversed(pressed):
                    try:
                        self._emit_keycode(c, False)
                    except Exception:
                        self._pressed_keys.discard(c)

    def _type_ascii_char(self, ch: str, hold_sec: float) -> None:
        code, need_shift = ASCII_CHAR_MAP[ch]
        try:
            if need_shift:
                self._emit_keycode(KEY_LEFTSHIFT, True)
                time.sleep(0.004)
            self._emit_keycode(code, True)
            time.sleep(hold_sec)
            self._emit_keycode(code, False)
        finally:
            if need_shift and KEY_LEFTSHIFT in self._pressed_keys:
                try:
                    self._emit_keycode(KEY_LEFTSHIFT, False)
                except Exception:
                    self._pressed_keys.discard(KEY_LEFTSHIFT)

    def _type_via_clipboard(self, text: str) -> bool:
        backup = UInputController._clipboard_get()
        buf: list[str] = []

        def flush_buf() -> bool:
            if not buf:
                return True
            seg = "".join(buf)
            buf.clear()
            if not UInputController._clipboard_set(seg.encode("utf-8")):
                return False
            time.sleep(0.025)
            self.press_key(["ctrl", "v"], hold_ms=30)
            time.sleep(0.075)
            return True

        try:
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
                UInputController._clipboard_set(backup)

    def type_text(
        self,
        text: str,
        interval_ms: int = 15,
        submit: bool = False,
    ) -> None:
        delay = max(0.002, interval_ms / 1000.0)
        hold_sec = min(0.012, delay * 0.5)
        with self._lock:
            has_non_ascii = any(ord(ch) > 127 for ch in text)
            has_alpha = any(ch.isalpha() for ch in text)
            use_clipboard = has_non_ascii or (
                has_alpha and UInputController._is_non_latin_ime_active()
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
                    time.sleep(delay)

            if submit:
                self.press_key("enter", hold_ms=30)

    def release_all(self) -> None:
        """Stuck Key/Button 방지: 눌려 있는 모든 버튼과 키를 state=0으로 즉시 해제."""
        with self._lock:
            for btn in list(self._pressed_buttons):
                try:
                    self._emit_button(btn, False)
                except Exception:
                    self._pressed_buttons.discard(btn)
            for key in list(self._pressed_keys):
                try:
                    self._emit_keycode(key, False)
                except Exception:
                    self._pressed_keys.discard(key)
            self._pressed_buttons.clear()
            self._pressed_keys.clear()

    def close(self) -> None:
        self.release_all()
