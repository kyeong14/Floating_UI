"""Unix Domain Socket NDJSON IPC server (GLib non-blocking) and client."""

from __future__ import annotations

import json
import logging
import os
import socket
import struct
import threading
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# Linux SO_PEERCRED = 17
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_MAX_LINE_BYTES = 16 * 1024 * 1024  # 16 MiB safety cap for base64 image payloads


def _verify_peer_uid(conn: socket.socket) -> tuple[bool, int]:
    """Verify the connecting peer shares our effective UID via SO_PEERCRED."""
    creds = conn.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid == os.geteuid(), uid


class IPCError(Exception):
    """Raised on IPC transport or protocol failure."""


class IPCServer:
    """Non-blocking Unix Domain Socket NDJSON server integrated with GLib.MainLoop."""

    def __init__(
        self,
        socket_path: str,
        handler: Callable[[str, dict[str, Any]], dict[str, Any]],
        on_client_disconnect: Callable[[], None] | None = None,
    ) -> None:
        self.socket_path = socket_path
        self.handler = handler
        self.on_client_disconnect = on_client_disconnect
        self._sock: socket.socket | None = None
        self._listen_watch_id: int | None = None
        self._clients: dict[int, tuple[socket.socket, bytearray, int]] = {}

    def start(self) -> None:
        from gi.repository import GLib

        sock_path = Path(self.socket_path)
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        if sock_path.exists():
            try:
                sock_path.unlink()
            except OSError as exc:
                logger.warning("Failed to remove stale socket %s: %s", sock_path, exc)

        old_umask = os.umask(0o077)
        try:
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(str(sock_path))
            os.chmod(sock_path, 0o600)
            srv.listen(16)
            srv.setblocking(False)
        finally:
            os.umask(old_umask)

        self._sock = srv
        self._listen_watch_id = GLib.io_add_watch(
            srv.fileno(),
            GLib.IO_IN | GLib.IO_ERR | GLib.IO_HUP,
            self._on_accept,
        )
        logger.info("IPCServer listening on %s (mode 0600, SO_PEERCRED enabled)", sock_path)

    def _on_accept(self, _fd: int, _cond: int) -> bool:
        from gi.repository import GLib

        if self._sock is None:
            return False
        while True:
            try:
                conn, _ = self._sock.accept()
            except BlockingIOError:
                break
            except OSError as exc:
                logger.error("IPC accept error: %s", exc)
                break

            try:
                ok, peer_uid = _verify_peer_uid(conn)
            except OSError as exc:
                logger.warning("SO_PEERCRED check failed: %s", exc)
                conn.close()
                continue

            if not ok:
                logger.warning("Rejected IPC connection from unauthorized UID=%d", peer_uid)
                conn.close()
                continue

            conn.setblocking(False)
            fd = conn.fileno()
            watch_id = GLib.io_add_watch(
                fd,
                GLib.IO_IN | GLib.IO_ERR | GLib.IO_HUP,
                self._on_client_data,
            )
            self._clients[fd] = (conn, bytearray(), watch_id)
        return True

    def _on_client_data(self, fd: int, cond: int) -> bool:
        from gi.repository import GLib

        entry = self._clients.get(fd)
        if entry is None:
            return False
        conn, buf, _watch_id = entry

        if cond & (GLib.IO_ERR | GLib.IO_HUP) and not (cond & GLib.IO_IN):
            self._drop_client(fd)
            return False

        try:
            chunk = conn.recv(65536)
        except BlockingIOError:
            return True
        except OSError:
            self._drop_client(fd)
            return False

        if not chunk:
            self._drop_client(fd)
            return False

        buf.extend(chunk)
        if len(buf) > _MAX_LINE_BYTES:
            logger.warning("IPC client exceeded max buffer size; dropping.")
            self._drop_client(fd)
            return False

        while True:
            nl = buf.find(b"\n")
            if nl == -1:
                break
            raw_line = bytes(buf[:nl])
            del buf[: nl + 1]
            if not raw_line.strip():
                continue
            response = self._dispatch(raw_line)
            if not self._send_json(conn, response):
                self._drop_client(fd)
                return False

        return True

    def _dispatch(self, raw_line: bytes) -> dict[str, Any]:
        try:
            req = json.loads(raw_line.decode("utf-8"))
        except Exception as exc:
            return {"ok": False, "err": "INVALID_JSON", "msg": str(exc)}

        if not isinstance(req, dict) or not isinstance(req.get("method"), str):
            return {"ok": False, "err": "INVALID_REQUEST", "msg": "Missing string 'method'."}

        method = req["method"]
        params = req.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {"ok": False, "err": "INVALID_PARAMS", "msg": "'params' must be an object."}

        try:
            result = self.handler(method, params)
            if not isinstance(result, dict):
                return {"ok": True, "result": result}
            return result
        except Exception as exc:
            logger.exception("Unhandled error in IPC method '%s'", method)
            return {"ok": False, "err": "INTERNAL_ERROR", "msg": str(exc)}

    @staticmethod
    def _send_json(conn: socket.socket, payload: dict[str, Any]) -> bool:
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        view = memoryview(data)
        total = 0
        # Temporarily switch to blocking with short timeout for reliable large frame writes
        conn.setblocking(True)
        conn.settimeout(5.0)
        try:
            while total < len(data):
                sent = conn.send(view[total:])
                if sent <= 0:
                    return False
                total += sent
            return True
        except OSError as exc:
            logger.warning("IPC send error: %s", exc)
            return False
        finally:
            try:
                conn.setblocking(False)
            except OSError:
                pass

    def _drop_client(self, fd: int) -> None:
        from gi.repository import GLib

        entry = self._clients.pop(fd, None)
        if entry is None:
            return
        conn, _buf, watch_id = entry
        try:
            GLib.source_remove(watch_id)
        except Exception:
            pass
        try:
            conn.close()
        except OSError:
            pass
        if self.on_client_disconnect is not None:
            try:
                self.on_client_disconnect()
            except Exception as exc:
                logger.warning("on_client_disconnect callback error: %s", exc)

    def stop(self) -> None:
        from gi.repository import GLib

        for fd in list(self._clients.keys()):
            self._drop_client(fd)

        if self._listen_watch_id is not None:
            try:
                GLib.source_remove(self._listen_watch_id)
            except Exception:
                pass
            self._listen_watch_id = None

        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

        sock_path = Path(self.socket_path)
        if sock_path.exists():
            try:
                sock_path.unlink()
            except OSError:
                pass


class IPCClient:
    """Persistent keep-alive Unix Domain Socket NDJSON client with auto-reconnect."""

    def __init__(self, socket_path: str, timeout_ms: int = 15000) -> None:
        self.socket_path = socket_path
        self.timeout_sec = max(0.5, timeout_ms / 1000.0)
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._recv_buf = bytearray()

    def _close_locked(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._recv_buf.clear()

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _ensure_connected_locked(self, timeout: float) -> socket.socket:
        if self._sock is None:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(self.socket_path)
            self._sock = sock
            self._recv_buf.clear()
        else:
            self._sock.settimeout(timeout)
        return self._sock

    def _roundtrip_locked(self, raw: bytes, timeout: float) -> dict[str, Any]:
        sock = self._ensure_connected_locked(timeout)
        sock.sendall(raw)
        while True:
            nl = self._recv_buf.find(b"\n")
            if nl != -1:
                line = bytes(self._recv_buf[:nl])
                del self._recv_buf[: nl + 1]
                return json.loads(line.decode("utf-8"))
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionResetError("Daemon closed IPC connection unexpectedly.")
            self._recv_buf.extend(chunk)
            if len(self._recv_buf) > _MAX_LINE_BYTES:
                raise IPCError("IPC response exceeded maximum buffer size.")

    def call(self, method: str, params: dict[str, Any] | None = None, timeout_sec: float | None = None) -> dict[str, Any]:
        payload = {"method": method, "params": params or {}}
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        timeout = timeout_sec if timeout_sec is not None else self.timeout_sec

        with self._lock:
            had_existing = self._sock is not None
            try:
                return self._roundtrip_locked(raw, timeout)
            except (OSError, ConnectionResetError) as first_exc:
                self._close_locked()
                if had_existing:
                    # Transparent 1-shot reconnect on stale keep-alive socket
                    try:
                        return self._roundtrip_locked(raw, timeout)
                    except OSError as retry_exc:
                        self._close_locked()
                        raise IPCError(f"IPC connection to {self.socket_path} failed: {retry_exc}") from retry_exc
                    except json.JSONDecodeError as exc:
                        self._close_locked()
                        raise IPCError(f"Invalid JSON response from daemon: {exc}") from exc
                raise IPCError(f"IPC connection to {self.socket_path} failed: {first_exc}") from first_exc
            except json.JSONDecodeError as exc:
                self._close_locked()
                raise IPCError(f"Invalid JSON response from daemon: {exc}") from exc

    def is_daemon_running(self) -> bool:
        try:
            resp = self.call("ping", {}, timeout_sec=1.5)
            return bool(resp.get("ok"))
        except IPCError:
            return False
