"""floating-ui-daemon: persistent GTK3 XWayland overlay, uinput, PipeWire capture, and UDS IPC."""

from __future__ import annotations

import os

# Must be set before importing GTK/Gdk so XWayland POPUP + XShape works under Mutter Wayland.
os.environ["GDK_BACKEND"] = "x11"

import argparse
import atexit
import fcntl
import logging
import math
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import GLib, Gtk

from floating_ui.capture_pipewire import ScreenCaptureManager
from floating_ui.config import SystemConfig, find_project_root, load_config
from floating_ui.display import ScreenBounds, get_screen_bounds
from floating_ui.input_uinput import UInputController
from floating_ui.ipc import IPCServer
from floating_ui.overlay.manager import OverlayManager
from floating_ui.safety import SafetyError, SafetyGuard

logger = logging.getLogger(__name__)


def _setup_logging(config: SystemConfig) -> None:
    root_dir = find_project_root()
    log_file = Path(config.logging.daemon_log_file)
    if not log_file.is_absolute():
        log_file = root_dir / log_file
    log_file.parent.mkdir(parents=True, exist_ok=True)

    level = getattr(logging, config.logging.level.upper(), logging.INFO)
    handlers: list[logging.Handler] = [
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    if sys.stderr.isatty():
        handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


class FloatingUIDaemon:
    """Coordinates overlay, uinput, PipeWire screen capture, safety guard, and IPC."""

    def __init__(self, config: SystemConfig, enable_capture: bool = True) -> None:
        self.config = config
        self.enable_capture = enable_capture
        self.screen_bounds: ScreenBounds = get_screen_bounds()
        self.safety = SafetyGuard(config.safety, self.screen_bounds)

        self.cursor_x: int = self.screen_bounds.min_x + self.screen_bounds.width // 2
        self.cursor_y: int = self.screen_bounds.min_y + self.screen_bounds.height // 2

        self.uinput: UInputController | None = None
        self.overlay: OverlayManager | None = None
        self.capture: ScreenCaptureManager | None = None
        self.ipc: IPCServer | None = None
        self.esc_monitor: Any = None

        # 3-mode share scope state ("monitor" | "window" | "region")
        self.share_mode: str = str(config.capture.mode)
        self.allowed_region: dict[str, int] | None = (
            config.capture.allowed_region.to_dict() if config.capture.allowed_region is not None else None
        )
        self.window_session: Any = None
        self.window_input: Any = None
        self._window_lock = threading.Lock()
        self._window_init_thread: threading.Thread | None = None
        self._last_reselect_ts: float = 0.0
        self._session_state: str = "initializing" if enable_capture else "disabled"

        self._loop: GLib.MainLoop | None = None
        self._capture_lock = threading.Lock()
        self._capture_init_thread: threading.Thread | None = None
        self._last_banner_stopped = False
        self._shutting_down = False
        self._pid_path = Path(config.ipc.resolved_pid_path())
        self._lock_path = self._pid_path.with_suffix(".lock")
        self._lock_fh: Any = None

    def _acquire_single_instance_lock(self) -> bool:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self._lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return False
        try:
            os.chmod(self._lock_path, 0o600)
        except OSError:
            pass
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        self._lock_fh = fh
        return True

    def start(self) -> None:
        """Initialize subsystems and run the GLib main loop."""
        if not self._acquire_single_instance_lock():
            logger.warning("Another floating-ui-daemon instance is already running; exiting.")
            return

        logger.info(
            "Starting floating-ui-daemon (screen=%dx%d offset=%d,%d)",
            self.screen_bounds.width,
            self.screen_bounds.height,
            self.screen_bounds.min_x,
            self.screen_bounds.min_y,
        )

        self._write_pid_file()
        atexit.register(self._cleanup)

        # 1. Virtual input device (/dev/uinput)
        self.uinput = UInputController(
            uinput_path=self.config.input.uinput_path,
            abs_max=self.config.input.abs_max,
            screen_bounds=self.screen_bounds,
            init_delay_sec=self.config.input.udev_settle_sec,
        )

        # 2. Transparent overlay (CursorWindow + AnnotationWindow)
        self.overlay = OverlayManager(
            screen_x=self.screen_bounds.min_x,
            screen_y=self.screen_bounds.min_y,
            width=self.screen_bounds.width,
            height=self.screen_bounds.height,
            default_ttl_ms=self.config.overlay.default_ttl_ms,
            cursor_size=self.config.overlay.cursor_size,
            fps=self.config.overlay.fps,
            auto_hide_cursor_ms=self.config.overlay.auto_hide_cursor_ms,
        )
        self.overlay.start()
        self.overlay.move_cursor(self.cursor_x, self.cursor_y, wake=False)
        self.overlay.set_cursor_state("idle")
        if self.safety.is_stopped():
            self._last_banner_stopped = True
            self.overlay.set_emergency_banner(True)

        # 3. Share scope initialization (monitor / region / window)
        if self.share_mode == "region" and self.allowed_region is not None:
            self.safety.set_share_mode("region", allowed_region=self.allowed_region)
            self.cursor_x = self.allowed_region["width"] // 2
            self.cursor_y = self.allowed_region["height"] // 2
            if self.uinput is not None:
                gx, gy = self._to_global_coords(self.cursor_x, self.cursor_y)
                self.uinput.move_abs(gx, gy)
            self._apply_overlay_share_mode("region", region=self.allowed_region)
        elif self.share_mode == "window":
            self.safety.set_share_mode("window", window_size=None)
            self._apply_overlay_share_mode("window")
        else:
            self.share_mode = "monitor"
            self.safety.set_share_mode("monitor")

        if self.enable_capture:
            if self.share_mode == "window":
                self._start_window_session_async(force_reselect=False)
            else:
                self._start_monitor_capture_async()

        # 4. Unix Domain Socket IPC server
        self.ipc = IPCServer(
            socket_path=self.config.ipc.resolved_socket_path(),
            handler=self.handle_request,
            on_client_disconnect=self._on_client_disconnect,
        )
        self.ipc.start()

        # 5. Double-ESC passive emergency stop monitor
        if self.config.safety.double_esc_enabled:
            try:
                from floating_ui.hotkey_esc import DoubleEscMonitor

                self.esc_monitor = DoubleEscMonitor(
                    window_ms=self.config.safety.double_esc_window_ms,
                    on_trigger=self._on_double_esc_trigger,
                )
                backends = self.esc_monitor.start()
                logger.info(
                    "DoubleEscMonitor started (window=%dms, backends=%s)",
                    self.config.safety.double_esc_window_ms,
                    backends,
                )
            except Exception as exc:
                logger.warning("Failed to start DoubleEscMonitor: %s", exc)

        # 6. UNIX signals and stop-file watcher (avoid PyGIDeprecationWarning)
        self._loop = GLib.MainLoop()
        try:
            from gi.repository import GLibUnix  # type: ignore[import-untyped]

            _add_unix_signal = GLibUnix.signal_add
        except Exception:
            _add_unix_signal = GLib.unix_signal_add
        _add_unix_signal(GLib.PRIORITY_HIGH, signal.SIGTERM, self._on_terminate_signal)
        _add_unix_signal(GLib.PRIORITY_HIGH, signal.SIGINT, self._on_terminate_signal)
        _add_unix_signal(GLib.PRIORITY_HIGH, signal.SIGUSR1, self._on_sigusr1)
        _add_unix_signal(GLib.PRIORITY_HIGH, signal.SIGUSR2, self._on_sigusr2)
        GLib.timeout_add(500, self._sync_stop_file_state)

        try:
            self._loop.run()
        finally:
            self._cleanup()

    def _apply_overlay_share_mode(self, mode: str, region: dict[str, int] | None = None) -> None:
        if self.overlay is None:
            return
        if hasattr(self.overlay, "set_share_mode"):
            try:
                self.overlay.set_share_mode(
                    mode=mode,
                    region=region,
                    show_region_border=self.config.overlay.show_region_border,
                )
            except TypeError:
                self.overlay.set_share_mode(mode, region=region)
            self._pump_gtk_events()

    def _start_monitor_capture_async(self) -> None:
        if not self.enable_capture:
            return
        if self.capture is None:
            import inspect

            cap_kwargs: dict[str, Any] = {
                "restore_token_path": self.config.capture.resolved_restore_token_path(),
                "default_max_width": self.config.capture.default_max_width,
                "default_format": self.config.capture.default_format,
                "default_quality": self.config.capture.default_quality,
                "diff_mad_threshold": self.config.capture.diff_mad_threshold,
                "auto_reconnect": self.config.capture.auto_reconnect,
                "reconnect_delay_sec": self.config.capture.reconnect_delay_sec,
                "max_reconnect_attempts": self.config.capture.max_reconnect_attempts,
                "portal_timeout_sec": self.config.capture.portal_timeout_sec,
                "webp_method": self.config.capture.webp_method,
                "resize_filter": self.config.capture.resize_filter,
            }
            valid_params = inspect.signature(ScreenCaptureManager.__init__).parameters
            cap_kwargs = {k: v for k, v in cap_kwargs.items() if k in valid_params}
            self.capture = ScreenCaptureManager(**cap_kwargs)
        if self.capture.is_ready():
            self._session_state = "ready"
            return
        if self._capture_init_thread is None or not self._capture_init_thread.is_alive():
            self._session_state = "initializing"
            self._capture_init_thread = threading.Thread(
                target=self._init_capture_background,
                name="capture-init",
                daemon=True,
            )
            self._capture_init_thread.start()

    def _init_capture_background(self) -> None:
        if self.capture is None:
            return
        with self._capture_lock:
            if self.capture.is_ready():
                self._session_state = "ready"
                return
            try:
                ok = self.capture.start(timeout_sec=self.config.capture.portal_timeout_sec)
                if self.share_mode != "window":
                    self._session_state = "ready" if ok else "reapproval_required"
                logger.info("Background ScreenCast capture init finished: ready=%s", ok)
            except Exception as exc:
                if self.share_mode != "window":
                    self._session_state = "reapproval_required"
                logger.warning("Background ScreenCast capture init failed: %s", exc)

    def _check_capture_ready_nonblocking(self) -> bool:
        """Non-blocking readiness check; never blocks GLib main loop."""
        if self.capture is None:
            return False
        if self.capture.is_ready():
            self._session_state = "ready"
            return True
        if self._capture_init_thread is None or not self._capture_init_thread.is_alive():
            self._capture_init_thread = threading.Thread(
                target=self._init_capture_background,
                name="capture-init",
                daemon=True,
            )
            self._capture_init_thread.start()
        return False

    def _on_window_bounds_changed(self, width: int, height: int) -> None:
        def _apply() -> bool:
            if self.share_mode == "window":
                self.safety.update_window_bounds(width, height)
                self.cursor_x = max(0, min(self.cursor_x, max(0, width - 1)))
                self.cursor_y = max(0, min(self.cursor_y, max(0, height - 1)))
            return False

        GLib.idle_add(_apply)

    def _on_window_session_closed(self, reason: str = "closed") -> None:
        def _apply() -> bool:
            logger.warning("Window share session closed (%s); disabling auto-repopup.", reason)
            self._release_all_inputs()
            if self.share_mode == "window":
                self._session_state = "window_closed"
                self.safety.window_bounds = None
                self.safety.bounds_version += 1
            return False

        GLib.idle_add(_apply)

    def _stop_window_session(self) -> None:
        if self.window_input is not None:
            try:
                self.window_input.release_all()
                self.window_input.close()
            except Exception:
                pass
            self.window_input = None
        if self.window_session is not None:
            try:
                self.window_session.stop()
            except Exception:
                pass
            self.window_session = None

    def _start_window_session_async(self, force_reselect: bool = False) -> None:
        import inspect

        from floating_ui.portal_window_session import PortalRemoteDesktopInput, PortalWindowSession

        self._session_state = "awaiting_selection" if force_reselect else "initializing"
        if force_reselect:
            self._last_reselect_ts = time.monotonic()

        def _worker() -> None:
            with self._window_lock:
                try:
                    if force_reselect or self.window_session is None:
                        self._stop_window_session()
                        ws_kwargs: dict[str, Any] = {
                            "restore_token_path": self.config.capture.resolved_window_restore_token_path(),
                            "default_max_width": self.config.capture.default_max_width,
                            "default_format": self.config.capture.default_format,
                            "default_quality": self.config.capture.default_quality,
                            "diff_mad_threshold": self.config.capture.diff_mad_threshold,
                            "webp_method": self.config.capture.webp_method,
                            "resize_filter": self.config.capture.resize_filter,
                            "on_bounds_changed": self._on_window_bounds_changed,
                            "on_session_closed": self._on_window_session_closed,
                        }
                        valid = inspect.signature(PortalWindowSession.__init__).parameters
                        ws_kwargs = {k: v for k, v in ws_kwargs.items() if k in valid}
                        self.window_session = PortalWindowSession(**ws_kwargs)

                    ok = self.window_session.start(
                        timeout_sec=max(30.0, self.config.capture.portal_timeout_sec),
                        force_reselect=force_reselect,
                    )
                    if ok and self.share_mode == "window":
                        w, h = self.window_session.get_window_size()
                        self.window_input = PortalRemoteDesktopInput(self.window_session)

                        def _on_ready() -> bool:
                            if self.share_mode == "window":
                                self.safety.update_window_bounds(w, h)
                                self.cursor_x = w // 2
                                self.cursor_y = h // 2
                                self._session_state = "ready"
                            return False

                        GLib.idle_add(_on_ready)
                        logger.info("PortalWindowSession ready: %dx%d", w, h)
                    else:
                        if self.share_mode == "window":
                            self._session_state = "reapproval_required"
                        logger.warning("PortalWindowSession did not become ready (ok=%s)", ok)
                except Exception as exc:
                    if self.share_mode == "window":
                        self._session_state = "reapproval_required"
                    logger.warning("PortalWindowSession init failed: %s", exc)

        self._window_init_thread = threading.Thread(
            target=_worker,
            name="window-session-init",
            daemon=True,
        )
        self._window_init_thread.start()

    def _release_all_inputs(self) -> None:
        if self.uinput is not None:
            try:
                self.uinput.release_all()
            except Exception:
                pass
        if self.window_input is not None:
            try:
                self.window_input.release_all()
            except Exception:
                pass

    def _require_active_input(self) -> Any:
        if self.share_mode == "window":
            if self._session_state == "window_closed":
                raise SafetyError(
                    "WINDOW_CLOSED",
                    "Shared window was closed. Call set_share_scope(mode='window', reselect=True) to pick a new window.",
                )
            if self.window_input is None or self.window_session is None or not self.window_session.is_ready():
                raise SafetyError(
                    "WINDOW_UNAVAILABLE",
                    f"Window share session is not ready (state={self._session_state}).",
                )
            return self.window_input
        assert self.uinput is not None
        return self.uinput

    def _to_global_coords(self, x: int, y: int) -> tuple[int, int]:
        if self.share_mode == "region" and self.allowed_region is not None:
            return (self.allowed_region["x"] + x, self.allowed_region["y"] + y)
        return (x, y)

    def _write_pid_file(self) -> None:
        try:
            self._pid_path.parent.mkdir(parents=True, exist_ok=True)
            self._pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
            os.chmod(self._pid_path, 0o600)
        except OSError as exc:
            logger.warning("Failed to write PID file %s: %s", self._pid_path, exc)

    def _on_terminate_signal(self) -> bool:
        logger.info("Received termination signal; shutting down daemon.")
        if self._loop is not None and self._loop.is_running():
            self._loop.quit()
        return False

    def _on_double_esc_trigger(self, backend: str = "unknown") -> None:
        logger.warning("Double-ESC detected (%s): activating emergency stop.", backend)
        self.safety.trigger_emergency_stop(f"double_esc:{backend}", write_stop_file=True)
        self._release_all_inputs()
        if self.overlay is not None:
            self.overlay.set_emergency_banner(True, reason="double_esc")
            self._last_banner_stopped = True
            self._pump_gtk_events()

    def _on_sigusr1(self) -> bool:
        logger.warning("Received SIGUSR1: activating emergency stop.")
        self.safety.trigger_emergency_stop("SIGUSR1", write_stop_file=True)
        self._release_all_inputs()
        if self.overlay is not None:
            self.overlay.set_emergency_banner(True, reason="SIGUSR1")
            self._last_banner_stopped = True
        return True

    def _on_sigusr2(self) -> bool:
        logger.info("Received SIGUSR2: resuming from emergency stop.")
        self.safety.resume_emergency_stop()
        if self.overlay is not None:
            self.overlay.set_emergency_banner(False)
            self._last_banner_stopped = False
        return True

    def _sync_stop_file_state(self) -> bool:
        stopped = self.safety.is_stopped()
        if stopped != self._last_banner_stopped:
            self._last_banner_stopped = stopped
            if stopped:
                self._release_all_inputs()
            if self.overlay is not None:
                self.overlay.set_emergency_banner(stopped)
        return True

    def _on_client_disconnect(self) -> None:
        self._release_all_inputs()

    def _cleanup(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        logger.info("Cleaning up floating-ui-daemon resources...")
        if self.esc_monitor is not None:
            try:
                self.esc_monitor.stop()
            except Exception:
                pass
        if self.ipc is not None:
            try:
                self.ipc.stop()
            except Exception:
                pass
        self._stop_window_session()
        if self.uinput is not None:
            try:
                self.uinput.release_all()
                self.uinput.close()
            except Exception:
                pass
        if self.capture is not None:
            try:
                self.capture.stop()
            except Exception:
                pass
        if self.overlay is not None:
            try:
                self.overlay.stop()
            except Exception:
                pass
        try:
            if self._pid_path.exists():
                self._pid_path.unlink()
        except OSError:
            pass
        if self._lock_fh is not None:
            try:
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
                self._lock_fh.close()
            except OSError:
                pass
            self._lock_fh = None

    @staticmethod
    def _pump_gtk_events() -> None:
        while Gtk.events_pending():
            Gtk.main_iteration_do(False)

    def _smooth_move_to(self, target_x: int, target_y: int, duration_ms: int) -> None:
        """Interpolate cursor smoothly (distance-proportional) while syncing active input and overlay 1:1."""
        backend = self._require_active_input()
        start_x, start_y = self.cursor_x, self.cursor_y

        def _emit_pos(lx: int, ly: int) -> None:
            if self.share_mode == "window":
                backend.move_abs(lx, ly)
                self.cursor_x, self.cursor_y = lx, ly
            else:
                gx, gy = self._to_global_coords(lx, ly)
                backend.move_abs(gx, gy)
                self.cursor_x, self.cursor_y = lx, ly
                if self.overlay is not None:
                    self.overlay.move_cursor(gx, gy)
                    self._pump_gtk_events()

        dist = math.hypot(target_x - start_x, target_y - start_y)
        eff_duration = min(duration_ms, int(round(dist * 0.18))) if duration_ms > 0 else 0
        if eff_duration <= 10 or dist < 12.0 or (start_x == target_x and start_y == target_y):
            _emit_pos(target_x, target_y)
            return

        step_ms = max(8, self.config.input.move_step_ms)
        steps = max(1, int(math.ceil(eff_duration / step_ms)))
        step_sec = (eff_duration / 1000.0) / steps

        for i in range(1, steps + 1):
            if self.safety.is_stopped():
                raise SafetyError("EMERGENCY_STOPPED", "Emergency stop triggered during cursor movement.")
            t = i / steps
            # Ease-out cubic for natural pointer motion
            eased = 1.0 - (1.0 - t) ** 3
            ix = round(start_x + (target_x - start_x) * eased)
            iy = round(start_y + (target_y - start_y) * eased)
            _emit_pos(ix, iy)
            if i < steps:
                time.sleep(step_sec)

    # ------------------------------------------------------------------
    # IPC Request Dispatch
    # ------------------------------------------------------------------

    def handle_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            handler = getattr(self, f"_rpc_{method}", None)
            if handler is None:
                return {"ok": False, "err": "UNKNOWN_METHOD", "msg": f"Unknown IPC method: {method}"}
            return handler(params)
        except SafetyError as exc:
            return exc.to_dict()
        except Exception as exc:
            logger.exception("RPC '%s' failed", method)
            return {"ok": False, "err": "EXECUTION_ERROR", "msg": str(exc)}

    def _rpc_ping(self, _params: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "pid": os.getpid()}

    def _build_safety_status(self) -> dict[str, Any]:
        status = self.safety.get_status()
        if self.esc_monitor is not None:
            esc_status = self.esc_monitor.get_status()
            backends = esc_status.get("backends") or []
            if "evdev" in backends:
                primary_backend = "evdev"
            elif "xinput2" in backends:
                primary_backend = "xinput2"
            else:
                primary_backend = "none"
            status["kill_switch_backend"] = primary_backend
            status["double_esc"] = esc_status
        else:
            status["kill_switch_backend"] = "none"
        return status

    def _rpc_get_screen_info(self, _params: dict[str, Any]) -> dict[str, Any]:
        self.screen_bounds = get_screen_bounds()
        self.safety.update_screen_bounds(self.screen_bounds)
        overlay_state = self.overlay.get_state() if self.overlay else {}
        monitors = [
            {
                "name": m.name,
                "x": m.x,
                "y": m.y,
                "w": m.width,
                "h": m.height,
                "scale": m.scale,
                "primary": m.primary,
            }
            for m in self.screen_bounds.monitors
        ]
        if self.share_mode == "window":
            cap_ready = bool(self.window_session and self.window_session.is_ready())
            win_size = list(self.safety.window_bounds) if self.safety.window_bounds else None
        else:
            cap_ready = bool(self.capture and self.capture.is_ready())
            win_size = None

        return {
            "ok": True,
            "share_mode": self.share_mode,
            "coord_space": self.safety.coord_space,
            "window_size": win_size,
            "allowed_region": self.allowed_region,
            "bounds_version": self.safety.bounds_version,
            "session_state": "ready" if cap_ready else self._session_state,
            "screen": {
                "min_x": self.screen_bounds.min_x,
                "min_y": self.screen_bounds.min_y,
                "width": self.screen_bounds.width,
                "height": self.screen_bounds.height,
                "monitors": monitors,
            },
            "cursor": [self.cursor_x, self.cursor_y],
            "cursor_state": overlay_state.get("cursor_state", "idle"),
            "active_annotations": overlay_state.get("active_annotations", []),
            "capture_ready": cap_ready,
            "safety": self._build_safety_status(),
        }

    def _rpc_set_share_scope(self, params: dict[str, Any]) -> dict[str, Any]:
        mode = str(params.get("mode", "")).lower()
        if mode not in ("monitor", "window", "region"):
            return {
                "ok": False,
                "err": "INVALID_PARAMS",
                "msg": "mode must be one of 'monitor', 'window', 'region'.",
            }
        reselect = bool(params.get("reselect", False))
        self._release_all_inputs()

        if mode == "region":
            region = params.get("region")
            if not isinstance(region, dict):
                return {
                    "ok": False,
                    "err": "INVALID_REGION",
                    "msg": "region {x, y, width, height} is required when mode='region'.",
                }
            self._stop_window_session()
            self.safety.set_share_mode("region", allowed_region=region)
            assert self.safety.allowed_region is not None
            self.share_mode = "region"
            self.allowed_region = dict(self.safety.allowed_region)
            self.cursor_x = self.allowed_region["width"] // 2
            self.cursor_y = self.allowed_region["height"] // 2
            if self.uinput is not None:
                gx, gy = self._to_global_coords(self.cursor_x, self.cursor_y)
                self.uinput.move_abs(gx, gy)
            self._apply_overlay_share_mode("region", region=self.allowed_region)
            self._start_monitor_capture_async()
            return {
                "ok": True,
                "mode": "region",
                "coord_space": self.safety.coord_space,
                "allowed_region": self.allowed_region,
                "bounds_version": self.safety.bounds_version,
            }

        if mode == "monitor":
            self._stop_window_session()
            self.share_mode = "monitor"
            self.allowed_region = None
            self.safety.set_share_mode("monitor")
            self.cursor_x = self.screen_bounds.min_x + self.screen_bounds.width // 2
            self.cursor_y = self.screen_bounds.min_y + self.screen_bounds.height // 2
            if self.uinput is not None:
                self.uinput.move_abs(self.cursor_x, self.cursor_y)
            self._apply_overlay_share_mode("monitor")
            self._start_monitor_capture_async()
            return {
                "ok": True,
                "mode": "monitor",
                "coord_space": self.safety.coord_space,
                "bounds_version": self.safety.bounds_version,
            }

        # mode == "window"
        if self._window_init_thread is not None and self._window_init_thread.is_alive():
            return {
                "ok": False,
                "err": "APPROVAL_IN_PROGRESS",
                "msg": "Window selection approval is already in progress.",
            }
        if (
            self.share_mode == "window"
            and not reselect
            and self.window_session is not None
            and self.window_session.is_ready()
        ):
            w, h = self.window_session.get_window_size()
            return {
                "ok": True,
                "mode": "window",
                "status": "ready",
                "coord_space": self.safety.coord_space,
                "window_size": [w, h],
                "bounds_version": self.safety.bounds_version,
            }

        if (
            reselect
            and self._session_state not in ("window_closed", "reapproval_required")
            and self._last_reselect_ts > 0
            and (time.monotonic() - self._last_reselect_ts) < self.config.capture.reselect_cooldown_sec
        ):
            return {
                "ok": False,
                "err": "RESELECT_COOLDOWN",
                "msg": f"Wait {self.config.capture.reselect_cooldown_sec}s between window reselection requests.",
            }

        # Pause monitor capture stream while switching to OS-isolated window share
        if self.capture is not None:
            try:
                self.capture.stop()
            except Exception:
                pass
        self.share_mode = "window"
        self.allowed_region = None
        self.safety.set_share_mode("window", window_size=None)
        self._apply_overlay_share_mode("window")
        if self.enable_capture:
            self._start_window_session_async(force_reselect=reselect)
        return {
            "ok": True,
            "mode": "window",
            "status": "awaiting_selection",
            "coord_space": self.safety.coord_space,
            "bounds_version": self.safety.bounds_version,
        }

    def _rpc_capture_screen(self, params: dict[str, Any]) -> dict[str, Any]:
        self.safety.reset_consecutive_counter()
        if not self.enable_capture:
            return {"ok": False, "err": "CAPTURE_DISABLED", "msg": "Screen capture is disabled."}

        region = params.get("region")
        if region is not None:
            self.safety.check_region(region)

        include_overlay = bool(params.get("include_overlay", False))
        raw_max_width = params.get("max_width")
        max_width = int(raw_max_width) if raw_max_width is not None else None
        fmt = str(params.get("format", self.config.capture.default_format)).lower()
        quality = int(params.get("quality", self.config.capture.default_quality))
        skip_if_unchanged = bool(params.get("skip_if_unchanged", self.config.capture.skip_if_unchanged))
        show_grid = bool(params.get("show_grid", False))
        save_path = params.get("save_path")

        # --- WINDOW MODE: OS-isolated window stream, 0ms overlay hide skip ---
        if self.share_mode == "window":
            if self._session_state == "window_closed":
                return {
                    "ok": False,
                    "err": "WINDOW_CLOSED",
                    "msg": "Shared window was closed. Call set_share_scope(mode='window', reselect=True).",
                    "session_state": self._session_state,
                }
            if self.window_session is None or not self.window_session.is_ready():
                ws_status = self.window_session.get_status() if self.window_session and hasattr(self.window_session, "get_status") else {}
                return {
                    "ok": False,
                    "err": "CAPTURE_NOT_READY",
                    "msg": f"Window share session is not ready (state={self._session_state}).",
                    "session_state": self._session_state,
                    "capture_status": ws_status,
                }
            result = self.window_session.capture(
                region=region,
                include_overlay=include_overlay,
                max_width=max_width,
                fmt=fmt,
                quality=quality,
                skip_if_unchanged=skip_if_unchanged,
                show_grid=show_grid,
                save_path=save_path,
            )
            if result.get("ok"):
                result["cursor"] = [self.cursor_x, self.cursor_y]
                result["coord_space"] = self.safety.coord_space
                result["bounds_version"] = self.safety.bounds_version
            return result

        # --- MONITOR / REGION MODE ---
        if self.capture is None:
            return {"ok": False, "err": "CAPTURE_DISABLED", "msg": "Screen capture is disabled."}

        if not self._check_capture_ready_nonblocking():
            cap_status = self.capture.get_status() if hasattr(self.capture, "get_status") else {}
            return {
                "ok": False,
                "err": "CAPTURE_NOT_READY",
                "msg": "ScreenCast portal session is not ready (initializing or awaiting user approval).",
                "capture_status": cap_status,
            }

        import inspect

        cap_extra: dict[str, Any] = {}
        eff_region = region
        if self.share_mode == "region" and self.allowed_region is not None:
            if "allowed_region" in inspect.signature(self.capture.capture).parameters:
                cap_extra["allowed_region"] = self.allowed_region
            else:
                if eff_region is None:
                    eff_region = dict(self.allowed_region)
                else:
                    eff_region = {
                        "x": self.allowed_region["x"] + int(eff_region["x"]),
                        "y": self.allowed_region["y"] + int(eff_region["y"]),
                        "width": int(eff_region["width"]),
                        "height": int(eff_region["height"]),
                    }

        need_overlay_hide = (
            self.overlay is not None
            and not include_overlay
            and (
                not hasattr(self.overlay, "has_visible_overlay")
                or self.overlay.has_visible_overlay(grace_ms=80)
            )
        )
        if need_overlay_hide:
            assert self.overlay is not None
            prev_seq = self.capture.get_frame_seq()
            self.overlay.set_visibility(False)
            self._pump_gtk_events()
            try:
                got_new = self.capture.wait_new_frame(
                    prev_seq,
                    timeout_ms=self.config.capture.hide_overlay_timeout_ms,
                )
                if not got_new and self.config.capture.hide_overlay_fallback_delay_ms > 0:
                    time.sleep(self.config.capture.hide_overlay_fallback_delay_ms / 1000.0)
                result = self.capture.capture(
                    region=eff_region,
                    include_overlay=False,
                    max_width=max_width,
                    fmt=fmt,
                    quality=quality,
                    skip_if_unchanged=skip_if_unchanged,
                    show_grid=show_grid,
                    save_path=save_path,
                    **cap_extra,
                )
            finally:
                self.overlay.set_visibility(True)
                self._pump_gtk_events()
        else:
            result = self.capture.capture(
                region=eff_region,
                include_overlay=include_overlay,
                max_width=max_width,
                fmt=fmt,
                quality=quality,
                skip_if_unchanged=skip_if_unchanged,
                show_grid=show_grid,
                save_path=save_path,
                **cap_extra,
            )

        if result.get("ok"):
            result["cursor"] = [self.cursor_x, self.cursor_y]
            result["coord_space"] = self.safety.coord_space
            result["bounds_version"] = self.safety.bounds_version
        return result

    def _rpc_move_cursor(self, params: dict[str, Any]) -> dict[str, Any]:
        x = params.get("x")
        y = params.get("y")
        state = params.get("state")
        label = params.get("label")
        duration_ms = int(params.get("duration_ms", self.config.input.move_duration_ms))
        expected_bv = params.get("expected_bounds_version")

        if x is not None or y is not None:
            if x is None or y is None:
                return {"ok": False, "err": "INVALID_PARAMS", "msg": "Both x and y must be provided together."}
            ix, iy = int(x), int(y)
            self.safety.check_coords(ix, iy, expected_bounds_version=expected_bv)
            self.safety.check_and_record_action(is_click=False)
            if self.overlay is not None and state:
                self.overlay.set_cursor_state(str(state), label=label)
            self._smooth_move_to(ix, iy, duration_ms)
        elif state is not None or label is not None:
            if self.overlay is not None:
                self.overlay.set_cursor_state(str(state or "idle"), label=label)
                self._pump_gtk_events()

        return {"ok": True, "pos": [self.cursor_x, self.cursor_y]}

    def _rpc_click(self, params: dict[str, Any]) -> dict[str, Any]:
        backend = self._require_active_input()
        x = params.get("x")
        y = params.get("y")
        button = str(params.get("button", "left"))
        count = int(params.get("count", 1))
        modifiers = params.get("modifiers") or []
        expected_bv = params.get("expected_bounds_version")

        if count < 1 or count > 3:
            return {"ok": False, "err": "INVALID_PARAMS", "msg": "count must be 1, 2, or 3."}

        if modifiers:
            self.safety.check_keys(modifiers)

        if x is not None or y is not None:
            if x is None or y is None:
                return {"ok": False, "err": "INVALID_PARAMS", "msg": "Both x and y must be provided together."}
            ix, iy = int(x), int(y)
            self.safety.check_coords(ix, iy, expected_bounds_version=expected_bv)
        else:
            ix, iy = self.cursor_x, self.cursor_y
            self.safety.check_coords(ix, iy, expected_bounds_version=expected_bv)

        self.safety.check_and_record_action(is_click=True)

        if ix != self.cursor_x or iy != self.cursor_y or self.share_mode == "window":
            self._smooth_move_to(ix, iy, self.config.input.move_duration_ms)
        else:
            gx, gy = self._to_global_coords(ix, iy)
            backend.move_abs(gx, gy)
            if self.overlay is not None:
                self.overlay.move_cursor(gx, gy)
                self._pump_gtk_events()

        if self.overlay is not None:
            self.overlay.set_cursor_state("clicking")
            self.overlay.trigger_click_ripple()
            self._pump_gtk_events()

        try:
            backend.click(button=button, count=count, modifiers=modifiers or None)
        finally:
            if self.overlay is not None:
                self.overlay.set_cursor_state("idle")
                self._pump_gtk_events()

        return {"ok": True, "pos": [self.cursor_x, self.cursor_y]}

    def _rpc_drag(self, params: dict[str, Any]) -> dict[str, Any]:
        backend = self._require_active_input()
        sx, sy = int(params["start_x"]), int(params["start_y"])
        ex, ey = int(params["end_x"]), int(params["end_y"])
        button = str(params.get("button", "left"))
        duration_ms = int(params.get("duration_ms", 300))
        expected_bv = params.get("expected_bounds_version")

        self.safety.check_coords(sx, sy, expected_bounds_version=expected_bv)
        self.safety.check_coords(ex, ey, expected_bounds_version=expected_bv)
        self.safety.check_and_record_action(is_click=True)

        self._smooth_move_to(sx, sy, min(120, self.config.input.move_duration_ms))
        if self.overlay is not None:
            self.overlay.set_cursor_state("clicking")
            self._pump_gtk_events()

        backend.mouse_down(button=button)
        try:
            time.sleep(self.config.input.action_delay_ms / 1000.0)
            self._smooth_move_to(ex, ey, duration_ms)
            time.sleep(self.config.input.action_delay_ms / 1000.0)
        finally:
            backend.mouse_up(button=button)
            if self.overlay is not None:
                self.overlay.set_cursor_state("idle")
                self._pump_gtk_events()

        return {"ok": True, "pos": [self.cursor_x, self.cursor_y]}

    def _rpc_scroll(self, params: dict[str, Any]) -> dict[str, Any]:
        backend = self._require_active_input()
        dx = int(params.get("dx", 0))
        dy = int(params.get("dy", 0))
        x = params.get("x")
        y = params.get("y")
        expected_bv = params.get("expected_bounds_version")

        if x is not None or y is not None:
            if x is None or y is None:
                return {"ok": False, "err": "INVALID_PARAMS", "msg": "Both x and y must be provided together."}
            ix, iy = int(x), int(y)
            self.safety.check_coords(ix, iy, expected_bounds_version=expected_bv)
        else:
            ix, iy = self.cursor_x, self.cursor_y

        self.safety.check_and_record_action(is_click=False)
        if ix != self.cursor_x or iy != self.cursor_y:
            self._smooth_move_to(ix, iy, min(120, self.config.input.move_duration_ms))

        backend.scroll(dx=dx, dy=dy)
        return {"ok": True, "pos": [self.cursor_x, self.cursor_y]}

    def _rpc_type_text(self, params: dict[str, Any]) -> dict[str, Any]:
        backend = self._require_active_input()
        text = str(params["text"])
        interval_ms = int(params.get("interval_ms", self.config.input.type_interval_ms))
        submit = bool(params.get("submit", False))

        self.safety.check_text(text)
        self.safety.check_and_record_action(is_click=False)

        if self.overlay is not None:
            self.overlay.set_cursor_state("typing")
            self._pump_gtk_events()
        try:
            backend.type_text(text=text, interval_ms=interval_ms, submit=submit)
        finally:
            if self.overlay is not None:
                self.overlay.set_cursor_state("idle")
                self._pump_gtk_events()

        return {"ok": True, "len": len(text)}

    def _rpc_press_key(self, params: dict[str, Any]) -> dict[str, Any]:
        backend = self._require_active_input()
        keys = params["keys"]
        hold_ms = int(params.get("hold_ms", self.config.input.key_hold_ms))

        self.safety.check_keys(keys)
        self.safety.check_and_record_action(is_click=False)

        if self.overlay is not None:
            self.overlay.set_cursor_state("typing")
            self._pump_gtk_events()
        try:
            backend.press_key(keys=keys, hold_ms=hold_ms)
        finally:
            if self.overlay is not None:
                self.overlay.set_cursor_state("idle")
                self._pump_gtk_events()

        return {"ok": True}

    def _rpc_annotate(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.overlay is None:
            return {"ok": False, "err": "OVERLAY_UNAVAILABLE", "msg": "Overlay manager is not running."}
        op = str(params.get("op", "text"))
        if op == "clear":
            res = self.overlay.clear_annotations(ids=params.get("ids"))
        else:
            kwargs = {k: v for k, v in params.items() if k != "op" and v is not None}
            res = self.overlay.annotate(op, **kwargs)
        self._pump_gtk_events()
        return res if isinstance(res, dict) else {"ok": True}

    def _rpc_run_actions(self, params: dict[str, Any]) -> dict[str, Any]:
        """Execute a batch of actions in one IPC round-trip with optional post-action capture."""
        actions = params.get("actions")
        if not isinstance(actions, list) or not actions:
            return {"ok": False, "err": "INVALID_PARAMS", "msg": "'actions' must be a non-empty list."}
        if len(actions) > 25:
            return {"ok": False, "err": "TOO_MANY_ACTIONS", "msg": "Maximum 25 actions per batch."}

        allowed = {
            "move_cursor",
            "click",
            "drag",
            "scroll",
            "type_text",
            "press_key",
            "annotate",
            "wait",
        }
        results: list[dict[str, Any]] = []
        for idx, step in enumerate(actions):
            if self.safety.is_stopped():
                raise SafetyError("EMERGENCY_STOPPED", "Emergency stop triggered during batch execution.")
            if not isinstance(step, dict) or not isinstance(step.get("tool"), str):
                return {"ok": False, "err": "INVALID_PARAMS", "msg": f"Step {idx} missing 'tool'."}
            tool_name = step["tool"]
            if tool_name not in allowed:
                return {"ok": False, "err": "INVALID_TOOL", "msg": f"Unsupported batch tool '{tool_name}'."}
            step_args = {k: v for k, v in step.items() if k != "tool"}
            if tool_name == "wait":
                ms = max(0, min(5000, int(step_args.get("ms", 50))))
                if ms > 0:
                    time.sleep(ms / 1000.0)
                results.append({"tool": "wait", "ok": True, "ms": ms})
                continue
            handler = getattr(self, f"_rpc_{tool_name}")
            res = handler(step_args)
            results.append({"tool": tool_name, **res})
            if not res.get("ok", False):
                return {"ok": False, "err": res.get("err", "STEP_FAILED"), "failed_step": idx, "steps": results}

        out: dict[str, Any] = {"ok": True, "steps": results, "pos": [self.cursor_x, self.cursor_y]}
        capture_after = params.get("capture_after")
        if capture_after:
            cap_params = dict(capture_after) if isinstance(capture_after, dict) else {}
            delay_ms = max(0, min(2000, int(cap_params.pop("delay_ms", 0))))
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            cap_res = self._rpc_capture_screen(cap_params)
            if cap_res.get("ok"):
                out["capture"] = cap_res
            else:
                out["capture_error"] = cap_res
        return out

    def _rpc_emergency_stop(self, params: dict[str, Any]) -> dict[str, Any]:
        action = str(params.get("action", "status")).lower()
        if action == "stop":
            status = self.safety.trigger_emergency_stop("ipc", write_stop_file=True)
            self._release_all_inputs()
            if self.overlay is not None:
                self.overlay.set_emergency_banner(True, reason="ipc")
                self._last_banner_stopped = True
                self._pump_gtk_events()
            return {"ok": True, **status}
        if action == "resume":
            status = self.safety.resume_emergency_stop()
            if self.overlay is not None:
                self.overlay.set_emergency_banner(False)
                self._last_banner_stopped = False
                self._pump_gtk_events()
            return {"ok": True, **status}
        if action == "status":
            return {"ok": True, **self._build_safety_status()}
        return {"ok": False, "err": "INVALID_ACTION", "msg": f"Unsupported action '{action}'."}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Floating_UI persistent overlay & input daemon")
    parser.add_argument("--config", type=str, default=None, help="Path to system_config.yaml")
    parser.add_argument("--no-capture", action="store_true", help="Disable PipeWire ScreenCast capture")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    _setup_logging(config)

    daemon = FloatingUIDaemon(config=config, enable_capture=not args.no_capture)
    daemon.start()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
