"""Multi-transport bridge hub for QMT normal-mode embedded Python.

Supports three interchangeable local transports behind one unified JSON protocol:
- ``NamedPipeQmtBridgeHub`` (``embedded_pipe``): Windows Named Pipe via pure-stdlib
  ``ctypes``/``kernel32`` with 8-byte length-prefixed framing and dedicated
  unidirectional channels (``qmt_rx``, ``qmt_tx``, ``qmt_quote``) so real-time
  quote traffic never blocks trading RPCs or order callbacks.
- ``SocketQmtBridgeHub`` (``embedded_socket``): listens on ``127.0.0.1:18600`` and accepts
  reverse TCP NDJSON connections from the thin relay running inside QMT.
- ``FileQmtBridgeHub`` (``embedded_file``): exchanges atomic JSON request/response files
  and appends JSONL events under a shared local directory (no network required).
"""

from __future__ import annotations

import abc
from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any, Callable
import uuid

from app.config import Settings, XTQuantBackend, XTQuantMode
from app.services.named_pipe_transport import (
    DEFAULT_MAX_FRAME_BYTES,
    DEFAULT_PIPE_NAME,
    FrameConnection,
    WinNamedPipeAcceptor,
    normalize_pipe_name,
)
from app.utils.logger import logger


class QmtBridgeError(RuntimeError):
    def __init__(self, message: str, error_code: str = "QMT_BRIDGE_ERROR"):
        super().__init__(message)
        self.error_code = error_code


class QmtBridgeDisconnectedError(QmtBridgeError):
    def __init__(self, message: str = "QMT embedded bridge is not connected"):
        super().__init__(message, error_code="QMT_BRIDGE_DISCONNECTED")


class QmtBridgeTimeoutError(QmtBridgeError):
    def __init__(self, message: str = "QMT embedded bridge request timed out"):
        super().__init__(message, error_code="QMT_BRIDGE_TIMEOUT")


TradeListener = Callable[[str, Any], None]
QuoteListener = Callable[[dict[str, Any]], None]


class QmtBridgeHub(abc.ABC):
    """Base interface shared by SocketQmtBridgeHub and FileQmtBridgeHub."""

    def __init__(
        self,
        *,
        backend_name: str,
        request_timeout_seconds: float = 10.0,
        heartbeat_timeout_seconds: float = 15.0,
    ):
        self.backend_name = backend_name
        self.request_timeout_seconds = max(0.5, float(request_timeout_seconds))
        self.heartbeat_timeout_seconds = max(1.0, float(heartbeat_timeout_seconds))
        self._listener_lock = threading.RLock()
        self._trade_listeners: dict[str, tuple[str, TradeListener]] = {}
        self._lifecycle_listeners: dict[str, tuple[Callable[[], None] | None, Callable[[], None] | None]] = {}
        self._quote_listeners: dict[int, QuoteListener] = {}
        self._quote_dispatch_locks: dict[int, threading.Lock] = {}
        self._early_quote_events: dict[int, deque[tuple[float, dict[str, Any]]]] = {}
        self._early_quote_max_per_sub = 64
        self._early_quote_max_subs = 64
        self._early_quote_ttl_seconds = 5.0
        self._started = False
        self._stopped = threading.Event()
        self._last_seen_monotonic: float = 0.0
        self._hello_info: dict[str, Any] = {}

    @abc.abstractmethod
    def start(self) -> None:
        raise NotImplementedError

    @abc.abstractmethod
    def shutdown(self) -> None:
        raise NotImplementedError

    @abc.abstractmethod
    def is_connected(self) -> bool:
        raise NotImplementedError

    @abc.abstractmethod
    def request(
        self,
        op: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        raise NotImplementedError

    def status_info(self) -> dict[str, Any]:
        last_seen_age = (
            round(max(0.0, time.monotonic() - self._last_seen_monotonic), 3)
            if self._last_seen_monotonic > 0
            else None
        )
        return {
            "backend": self.backend_name,
            "connected": self.is_connected(),
            "account_id": self._hello_info.get("account_id", ""),
            "py_version": self._hello_info.get("py_version", ""),
            "pid": self._hello_info.get("pid"),
            "last_seen_age_seconds": last_seen_age,
        }

    def register_trade_listener(self, account_id: str, listener: TradeListener) -> Callable[[], None]:
        listener_id = uuid.uuid4().hex
        normalized_account = (account_id or "").strip()
        with self._listener_lock:
            self._trade_listeners[listener_id] = (normalized_account, listener)

        def unregister() -> None:
            with self._listener_lock:
                self._trade_listeners.pop(listener_id, None)

        return unregister

    def _get_quote_dispatch_lock(self, sub_id: int) -> threading.Lock:
        with self._listener_lock:
            lock = self._quote_dispatch_locks.get(sub_id)
            if lock is None:
                lock = threading.Lock()
                self._quote_dispatch_locks[sub_id] = lock
            return lock

    def _prune_early_quotes_locked(self, now: float) -> None:
        ttl = self._early_quote_ttl_seconds
        expired_keys: list[int] = []
        for sub_id, buf in self._early_quote_events.items():
            while buf and (now - buf[0][0]) > ttl:
                buf.popleft()
            if not buf:
                expired_keys.append(sub_id)
        for sub_id in expired_keys:
            self._early_quote_events.pop(sub_id, None)
            if sub_id not in self._quote_listeners:
                self._quote_dispatch_locks.pop(sub_id, None)
        while len(self._early_quote_events) > self._early_quote_max_subs:
            oldest_key = next(iter(self._early_quote_events))
            self._early_quote_events.pop(oldest_key, None)
            if oldest_key not in self._quote_listeners:
                self._quote_dispatch_locks.pop(oldest_key, None)

    def register_quote_listener(self, native_subid: int, listener: QuoteListener) -> Callable[[], None]:
        sub_id = int(native_subid)
        dispatch_lock = self._get_quote_dispatch_lock(sub_id)
        with dispatch_lock:
            now = time.monotonic()
            with self._listener_lock:
                self._quote_listeners[sub_id] = listener
                early_buf = self._early_quote_events.pop(sub_id, None)
            if early_buf:
                ttl = self._early_quote_ttl_seconds
                for ts, payload in early_buf:
                    if (now - ts) <= ttl:
                        try:
                            listener(payload)
                        except Exception as exc:
                            logger.warning(f"bridge quote early replay failed for sub_id={sub_id}: {exc}")

        def unregister() -> None:
            with self._listener_lock:
                if self._quote_listeners.get(sub_id) is listener:
                    self._quote_listeners.pop(sub_id, None)
                    self._early_quote_events.pop(sub_id, None)
                    self._quote_dispatch_locks.pop(sub_id, None)

        return unregister

    def _dispatch_event(self, message: dict[str, Any]) -> None:
        event_type = str(message.get("event_type") or "").strip()
        if not event_type:
            return
        if event_type == "quote":
            sub_id = message.get("sub_id")
            if sub_id is None:
                return
            try:
                key = int(sub_id)
            except (TypeError, ValueError):
                return
            if key <= 0:
                return
            payload = message.get("data")
            if not isinstance(payload, dict):
                return
            dispatch_lock = self._get_quote_dispatch_lock(key)
            with dispatch_lock:
                with self._listener_lock:
                    listener = self._quote_listeners.get(key)
                    if listener is None:
                        now = time.monotonic()
                        self._prune_early_quotes_locked(now)
                        buf = self._early_quote_events.get(key)
                        if buf is None:
                            buf = deque(maxlen=self._early_quote_max_per_sub)
                            self._early_quote_events[key] = buf
                        buf.append((now, payload))
                        return
                try:
                    listener(payload)
                except Exception as exc:
                    logger.warning(f"bridge quote listener failed for sub_id={key}: {exc}")
            return

        event_account = str(message.get("account_id") or "").strip()
        payload = message.get("data")
        with self._listener_lock:
            targets = list(self._trade_listeners.values())
        for registered_account, listener in targets:
            if registered_account and event_account and registered_account != event_account:
                continue
            try:
                listener(event_type, payload)
            except Exception as exc:
                logger.warning(f"bridge trade listener failed for event={event_type}: {exc}")

    def register_lifecycle_listener(
        self,
        *,
        on_connect: Callable[[], None] | None = None,
        on_disconnect: Callable[[], None] | None = None,
    ) -> Callable[[], None]:
        listener_id = uuid.uuid4().hex
        with self._listener_lock:
            self._lifecycle_listeners[listener_id] = (on_connect, on_disconnect)

        def unregister() -> None:
            with self._listener_lock:
                self._lifecycle_listeners.pop(listener_id, None)

        return unregister

    def _notify_connected_async(self) -> None:
        with self._listener_lock:
            callbacks = [cb for cb, _ in self._lifecycle_listeners.values() if cb is not None]
        if not callbacks:
            return

        def worker() -> None:
            for cb in callbacks:
                try:
                    cb()
                except Exception as exc:
                    logger.warning(f"bridge on_connect listener error: {exc}")

        threading.Thread(target=worker, daemon=True, name="qmt-bridge-on-connect").start()

    def _notify_disconnected(self) -> None:
        with self._listener_lock:
            self._early_quote_events.clear()
            targets = list(self._trade_listeners.values())
            disconnect_cbs = [cb for _, cb in self._lifecycle_listeners.values() if cb is not None]
        for cb in disconnect_cbs:
            try:
                cb()
            except Exception as exc:
                logger.warning(f"bridge on_disconnect listener error: {exc}")
        for _account, listener in targets:
            try:
                listener("disconnected", None)
            except Exception as exc:
                logger.warning(f"bridge disconnect listener error: {exc}")


class _PendingRequest:
    __slots__ = ("event", "response", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: dict[str, Any] | None = None
        self.error: Exception | None = None


class SocketQmtBridgeHub(QmtBridgeHub):
    """Reverse-connect NDJSON TCP bridge hub listening on loopback (default 127.0.0.1:18600)."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18600,
        *,
        auth_token: str = "",
        request_timeout_seconds: float = 10.0,
        heartbeat_timeout_seconds: float = 15.0,
    ):
        super().__init__(
            backend_name=XTQuantBackend.EMBEDDED_SOCKET.value,
            request_timeout_seconds=request_timeout_seconds,
            heartbeat_timeout_seconds=heartbeat_timeout_seconds,
        )
        self.host = host
        self.port = int(port)
        self.auth_token = auth_token or ""
        self._bound_port: int = self.port
        self._server_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None

        self._conn_lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._client_sock: socket.socket | None = None
        self._client_peer: tuple[str, int] | None = None
        self._client_authenticated = False
        self._conn_generation = 0

        self._pending_lock = threading.Lock()
        self._pending: dict[str, _PendingRequest] = {}

    @property
    def bound_port(self) -> int:
        return self._bound_port

    def start(self) -> None:
        with self._conn_lock:
            if self._started:
                return
            self._stopped.clear()
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.host, self.port))
            srv.listen(8)
            srv.settimeout(0.5)
            self._bound_port = int(srv.getsockname()[1])
            self._server_sock = srv
            self._started = True
            self._accept_thread = threading.Thread(
                target=self._accept_loop,
                name=f"qmt-bridge-accept-{self._bound_port}",
                daemon=True,
            )
            self._accept_thread.start()
            logger.info(f"QMT embedded socket bridge listening on {self.host}:{self._bound_port}")

    def shutdown(self) -> None:
        self._stopped.set()
        with self._conn_lock:
            self._started = False
            srv = self._server_sock
            self._server_sock = None
            client = self._client_sock
            self._client_sock = None
            self._client_authenticated = False
            self._client_peer = None
        if srv is not None:
            try:
                srv.close()
            except Exception:
                pass
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        self._fail_all_pending(QmtBridgeDisconnectedError("QMT embedded socket bridge shut down"))
        if self._accept_thread is not None and self._accept_thread.is_alive():
            self._accept_thread.join(timeout=2.0)
        logger.info("QMT embedded socket bridge stopped")

    def is_connected(self) -> bool:
        with self._conn_lock:
            if self._client_sock is None or not self._client_authenticated:
                return False
            last_seen = self._last_seen_monotonic
        if last_seen <= 0:
            return False
        return (time.monotonic() - last_seen) <= self.heartbeat_timeout_seconds

    def status_info(self) -> dict[str, Any]:
        info = super().status_info()
        with self._conn_lock:
            peer = f"{self._client_peer[0]}:{self._client_peer[1]}" if self._client_peer else None
        with self._pending_lock:
            pending_count = len(self._pending)
        info.update(
            {
                "listen_address": f"{self.host}:{self._bound_port}",
                "peer": peer,
                "pending_requests": pending_count,
            }
        )
        return info

    def request(
        self,
        op: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        if not self._started:
            self.start()
        with self._conn_lock:
            sock = self._client_sock if self._client_authenticated else None
        if sock is None or not self.is_connected():
            raise QmtBridgeDisconnectedError(
                f"QMT embedded socket bridge is not connected (listening on {self.host}:{self._bound_port})"
            )

        req_id = uuid.uuid4().hex
        waiter = _PendingRequest()
        with self._pending_lock:
            self._pending[req_id] = waiter

        frame = (
            json.dumps(
                {"type": "req", "id": req_id, "op": op, "params": params or {}},
                ensure_ascii=False,
                default=str,
            )
            + "\n"
        ).encode("utf-8")

        try:
            with self._send_lock:
                sock.sendall(frame)
        except Exception as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            self._close_client_if_current(sock, notify=True)
            raise QmtBridgeDisconnectedError(f"failed to send bridge request {op}: {exc}") from exc

        effective_timeout = self.request_timeout_seconds if timeout is None else max(0.1, float(timeout))
        completed = waiter.event.wait(timeout=effective_timeout)
        with self._pending_lock:
            self._pending.pop(req_id, None)

        if not completed:
            raise QmtBridgeTimeoutError(f"QMT embedded bridge request '{op}' timed out after {effective_timeout:.1f}s")
        if waiter.error is not None:
            raise waiter.error
        resp = waiter.response or {}
        if not resp.get("ok"):
            err_msg = str(resp.get("error") or f"QMT bridge op '{op}' failed")
            err_code = str(resp.get("error_code") or "QMT_BRIDGE_OP_FAILED")
            raise QmtBridgeError(err_msg, error_code=err_code)
        return resp.get("data")

    def _accept_loop(self) -> None:
        while not self._stopped.is_set():
            srv = self._server_sock
            if srv is None:
                break
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            reader = threading.Thread(
                target=self._handle_client,
                args=(conn, addr),
                name=f"qmt-bridge-client-{addr[1]}",
                daemon=True,
            )
            reader.start()

    def _handle_client(self, conn: socket.socket, addr: tuple[str, int]) -> None:
        logger.info(f"QMT embedded bridge peer connected: {addr[0]}:{addr[1]}")
        buf = b""
        authenticated = False
        my_generation = 0
        try:
            conn.settimeout(5.0)
            # First line MUST be hello handshake
            while b"\n" not in buf:
                if self._stopped.is_set():
                    return
                chunk = conn.recv(65536)
                if not chunk:
                    return
                buf += chunk
            first_line, buf = buf.split(b"\n", 1)
            hello = json.loads(first_line.decode("utf-8"))
            if hello.get("type") != "hello":
                logger.warning(f"QMT bridge rejected peer {addr}: expected hello frame")
                return
            if self.auth_token and str(hello.get("auth_token") or "") != self.auth_token:
                logger.warning(f"QMT bridge rejected peer {addr}: invalid auth_token")
                return

            with self._conn_lock:
                incoming_started_at = float(hello.get("started_at") or 0.0)
                current_started_at = float(self._hello_info.get("started_at") or 0.0)
                if (
                    self._client_sock is not None
                    and self._client_authenticated
                    and current_started_at > 0
                    and incoming_started_at < current_started_at
                ):
                    logger.warning(
                        f"QMT bridge rejected stale peer {addr}: started_at={incoming_started_at} < active={current_started_at}"
                    )
                    return
                old_sock = self._client_sock
                self._conn_generation += 1
                my_generation = self._conn_generation
                self._client_sock = conn
                self._client_peer = addr
                self._client_authenticated = True
                self._hello_info = dict(hello)
                self._last_seen_monotonic = time.monotonic()
            authenticated = True
            if old_sock is not None and old_sock is not conn:
                logger.info("QMT bridge replacing previous peer connection with newer connection")
                try:
                    old_sock.close()
                except Exception:
                    pass
                self._fail_all_pending(QmtBridgeDisconnectedError("QMT bridge connection replaced"))
                self._notify_disconnected()

            logger.info(
                f"QMT embedded bridge handshake OK: peer={addr[0]}:{addr[1]}, account_id={hello.get('account_id', '')}, pid={hello.get('pid')}"
            )
            self._notify_connected_async()

            conn.settimeout(1.0)
            while not self._stopped.is_set():
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue
                    self._last_seen_monotonic = time.monotonic()
                    try:
                        msg = json.loads(raw_line.decode("utf-8"))
                    except Exception as exc:
                        logger.warning(f"QMT bridge malformed JSON frame: {exc}")
                        continue
                    self._handle_message(msg)
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
        except Exception as exc:
            if not self._stopped.is_set():
                logger.warning(f"QMT embedded bridge reader error ({addr[0]}:{addr[1]}): {exc}")
        finally:
            try:
                conn.close()
            except Exception:
                pass
            if authenticated:
                is_current = False
                with self._conn_lock:
                    if self._client_sock is conn and self._conn_generation == my_generation:
                        self._client_sock = None
                        self._client_peer = None
                        self._client_authenticated = False
                        is_current = True
                if is_current:
                    logger.warning(f"QMT embedded bridge disconnected: {addr[0]}:{addr[1]}")
                    self._fail_all_pending(QmtBridgeDisconnectedError("QMT embedded bridge disconnected"))
                    self._notify_disconnected()

    def _close_client_if_current(self, sock: socket.socket, *, notify: bool) -> None:
        was_current = False
        with self._conn_lock:
            if self._client_sock is sock:
                self._client_sock = None
                self._client_peer = None
                self._client_authenticated = False
                was_current = True
        try:
            sock.close()
        except Exception:
            pass
        if was_current and notify:
            self._fail_all_pending(QmtBridgeDisconnectedError("QMT embedded bridge disconnected"))
            self._notify_disconnected()

    def _handle_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type")
        if msg_type == "resp":
            req_id = str(msg.get("id") or "")
            with self._pending_lock:
                waiter = self._pending.get(req_id)
            if waiter is not None:
                waiter.response = msg
                waiter.event.set()
            return
        if msg_type == "event":
            self._dispatch_event(msg)
            return
        if msg_type == "heartbeat":
            if msg.get("account_id"):
                self._hello_info["account_id"] = msg["account_id"]
            return

    def _fail_all_pending(self, error: Exception) -> None:
        with self._pending_lock:
            waiters = list(self._pending.values())
            self._pending.clear()
        for waiter in waiters:
            waiter.error = error
            waiter.event.set()


class FileQmtBridgeHub(QmtBridgeHub):
    """Atomic file-queue bridge hub sharing the exact same JSON protocol (no network required)."""

    def __init__(
        self,
        io_dir: str | os.PathLike[str],
        *,
        request_timeout_seconds: float = 10.0,
        heartbeat_timeout_seconds: float = 15.0,
        poll_interval_ms: int = 50,
    ):
        super().__init__(
            backend_name=XTQuantBackend.EMBEDDED_FILE.value,
            request_timeout_seconds=request_timeout_seconds,
            heartbeat_timeout_seconds=heartbeat_timeout_seconds,
        )
        self.io_dir = Path(io_dir)
        self.req_dir = self.io_dir / "req"
        self.resp_dir = self.io_dir / "resp"
        self.events_dir = self.io_dir / "events"
        self.heartbeat_file = self.io_dir / "heartbeat.json"
        self.poll_interval_seconds = max(0.01, float(poll_interval_ms) / 1000.0)
        self._poll_thread: threading.Thread | None = None
        self._event_date: str = ""
        self._event_offset: int = 0
        self._was_connected = False

    def start(self) -> None:
        if self._started:
            return
        self.req_dir.mkdir(parents=True, exist_ok=True)
        self.resp_dir.mkdir(parents=True, exist_ok=True)
        self.events_dir.mkdir(parents=True, exist_ok=True)
        self._stopped.clear()
        self._event_date = datetime.now().strftime("%Y%m%d")
        ev_file = self._current_events_file(self._event_date)
        self._event_offset = ev_file.stat().st_size if ev_file.exists() else 0
        self._started = True
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            name="qmt-bridge-file-poller",
            daemon=True,
        )
        self._poll_thread.start()
        logger.info(f"QMT embedded file bridge watching {self.io_dir}")

    def shutdown(self) -> None:
        self._stopped.set()
        self._started = False
        if self._poll_thread is not None and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=2.0)
        logger.info("QMT embedded file bridge stopped")

    def is_connected(self) -> bool:
        if not self.heartbeat_file.exists():
            return False
        try:
            raw = self.heartbeat_file.read_text(encoding="utf-8")
            hb = json.loads(raw)
            hb_ts = float(hb.get("ts") or 0.0)
            age = abs(time.time() - hb_ts) if hb_ts > 0 else (time.time() - self.heartbeat_file.stat().st_mtime)
            if age <= self.heartbeat_timeout_seconds:
                self._hello_info.update({k: v for k, v in hb.items() if k in {"account_id", "py_version", "pid"}})
                self._last_seen_monotonic = time.monotonic()
                return True
        except Exception:
            pass
        return False

    def status_info(self) -> dict[str, Any]:
        info = super().status_info()
        info["io_dir"] = str(self.io_dir)
        return info

    def request(
        self,
        op: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        if not self._started:
            self.start()
        if not self.is_connected():
            raise QmtBridgeDisconnectedError(
                f"QMT embedded file bridge heartbeat stale or missing in {self.io_dir}"
            )
        req_id = uuid.uuid4().hex
        req_tmp = self.req_dir / f"{req_id}.json.tmp"
        req_final = self.req_dir / f"{req_id}.json"
        resp_file = self.resp_dir / f"{req_id}.json"

        payload = json.dumps(
            {"type": "req", "id": req_id, "op": op, "params": params or {}, "ts": time.time()},
            ensure_ascii=False,
            default=str,
        )
        req_tmp.write_text(payload, encoding="utf-8")
        os.replace(req_tmp, req_final)

        effective_timeout = self.request_timeout_seconds if timeout is None else max(0.1, float(timeout))
        deadline = time.monotonic() + effective_timeout
        while time.monotonic() < deadline:
            if self._stopped.is_set():
                raise QmtBridgeDisconnectedError("QMT embedded file bridge shut down")
            if resp_file.exists():
                try:
                    raw = resp_file.read_text(encoding="utf-8")
                    resp = json.loads(raw)
                except Exception:
                    time.sleep(0.01)
                    continue
                try:
                    resp_file.unlink()
                except OSError:
                    pass
                if not resp.get("ok"):
                    raise QmtBridgeError(
                        str(resp.get("error") or f"QMT file bridge op '{op}' failed"),
                        error_code=str(resp.get("error_code") or "QMT_BRIDGE_OP_FAILED"),
                    )
                return resp.get("data")
            time.sleep(self.poll_interval_seconds)

        try:
            if req_final.exists():
                req_final.unlink()
        except OSError:
            pass
        raise QmtBridgeTimeoutError(f"QMT embedded file bridge request '{op}' timed out after {effective_timeout:.1f}s")

    def _current_events_file(self, ymd: str) -> Path:
        return self.events_dir / f"events_{ymd}.jsonl"

    def _poll_loop(self) -> None:
        while not self._stopped.is_set():
            try:
                now_connected = self.is_connected()
                if self._was_connected and not now_connected:
                    self._notify_disconnected()
                elif not self._was_connected and now_connected:
                    self._notify_connected_async()
                self._was_connected = now_connected

                today = datetime.now().strftime("%Y%m%d")
                if today != self._event_date:
                    self._event_date = today
                    self._event_offset = 0
                ev_file = self._current_events_file(today)
                if ev_file.exists():
                    size = ev_file.stat().st_size
                    if size < self._event_offset:
                        self._event_offset = 0
                    if size > self._event_offset:
                        with ev_file.open("rb") as handle:
                            handle.seek(self._event_offset)
                            chunk = handle.read()
                        if b"\n" in chunk:
                            last_nl = chunk.rfind(b"\n")
                            complete = chunk[: last_nl + 1]
                            self._event_offset += len(complete)
                            for line in complete.decode("utf-8", errors="replace").splitlines():
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    msg = json.loads(line)
                                except Exception:
                                    continue
                                if msg.get("type") == "event":
                                    self._dispatch_event(msg)
            except Exception as exc:
                logger.warning(f"QMT file bridge poll error: {exc}")
            time.sleep(self.poll_interval_seconds)


class NamedPipeQmtBridgeHub(QmtBridgeHub):
    """Windows Named Pipe bridge hub with dedicated rx/tx/quote unidirectional channels.

    Inspired by CFQuant's ctypes Named Pipe architecture while staying pure-stdlib
    and strictly free of process injection or third-party native dependencies.
    """

    def __init__(
        self,
        pipe_name: str = DEFAULT_PIPE_NAME,
        *,
        auth_token: str = "",
        quote_pipe_enabled: bool = True,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
        request_timeout_seconds: float = 10.0,
        heartbeat_timeout_seconds: float = 15.0,
        acceptor_factory: Callable[[str, int], Any] | None = None,
    ):
        super().__init__(
            backend_name=XTQuantBackend.EMBEDDED_PIPE.value,
            request_timeout_seconds=request_timeout_seconds,
            heartbeat_timeout_seconds=heartbeat_timeout_seconds,
        )
        self.pipe_name = normalize_pipe_name(pipe_name)
        self.auth_token = auth_token or ""
        self.quote_pipe_enabled = bool(quote_pipe_enabled)
        self.max_frame_bytes = max(1024, int(max_frame_bytes))
        self._acceptor_factory = acceptor_factory

        self._acceptor: Any = None
        self._accept_thread: threading.Thread | None = None
        self._conn_lock = threading.RLock()
        self._send_lock = threading.Lock()

        self._rx_conn: FrameConnection | None = None
        self._tx_conn: FrameConnection | None = None
        self._quote_conn: FrameConnection | None = None
        self._active_instance_id: str = ""
        self._active_started_at: float = 0.0
        self._conn_generation: int = 0
        self._staging: dict[str, dict[str, Any]] = {}

        self._pending_lock = threading.Lock()
        self._pending: dict[str, _PendingRequest] = {}
        self._control_frames_received: int = 0
        self._quote_frames_received: int = 0

    def start(self) -> None:
        with self._conn_lock:
            if self._started:
                return
            self._stopped.clear()
            if self._acceptor_factory is not None:
                self._acceptor = self._acceptor_factory(self.pipe_name, self.max_frame_bytes)
            else:
                self._acceptor = WinNamedPipeAcceptor(
                    self.pipe_name,
                    max_frame_bytes=self.max_frame_bytes,
                )
            self._started = True
            self._accept_thread = threading.Thread(
                target=self._accept_loop,
                name="qmt-bridge-pipe-accept",
                daemon=True,
            )
            self._accept_thread.start()
            logger.info(
                f"QMT embedded named-pipe bridge listening on {self.pipe_name} "
                f"(quote_pipe_enabled={self.quote_pipe_enabled})"
            )

    def shutdown(self) -> None:
        self._stopped.set()
        conns_to_close: list[FrameConnection] = []
        with self._conn_lock:
            self._started = False
            acceptor = self._acceptor
            self._acceptor = None
            for conn in (self._rx_conn, self._tx_conn, self._quote_conn):
                if conn is not None:
                    conns_to_close.append(conn)
            self._rx_conn = None
            self._tx_conn = None
            self._quote_conn = None
            self._active_instance_id = ""
            for staged in self._staging.values():
                for key in ("qmt_rx", "qmt_tx", "qmt_quote"):
                    c = staged.get(key)
                    if c is not None:
                        conns_to_close.append(c)
            self._staging.clear()
        if acceptor is not None:
            try:
                acceptor.close()
            except Exception:
                pass
        for conn in conns_to_close:
            self._safe_close(conn)
        self._fail_all_pending(QmtBridgeDisconnectedError("QMT embedded named-pipe bridge shut down"))
        if self._accept_thread is not None and self._accept_thread.is_alive():
            self._accept_thread.join(timeout=2.0)
        logger.info("QMT embedded named-pipe bridge stopped")

    def is_connected(self) -> bool:
        with self._conn_lock:
            if self._rx_conn is None or self._tx_conn is None:
                return False
            last_seen = self._last_seen_monotonic
        if last_seen <= 0:
            return False
        return (time.monotonic() - last_seen) <= self.heartbeat_timeout_seconds

    def is_quote_pipe_connected(self) -> bool:
        with self._conn_lock:
            return self._quote_conn is not None and self.is_connected()

    def status_info(self) -> dict[str, Any]:
        info = super().status_info()
        quote_connected = self.is_quote_pipe_connected()
        with self._conn_lock:
            instance_id = self._active_instance_id
            control_frames = self._control_frames_received
            quote_frames = self._quote_frames_received
        with self._pending_lock:
            pending_count = len(self._pending)
        info.update(
            {
                "pipe_name": self.pipe_name,
                "quote_pipe_enabled": self.quote_pipe_enabled,
                "quote_pipe_connected": quote_connected,
                "instance_id": instance_id,
                "pending_requests": pending_count,
                "control_frames_received": control_frames,
                "quote_frames_received": quote_frames,
            }
        )
        return info

    def request(
        self,
        op: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        if not self._started:
            self.start()
        with self._conn_lock:
            rx_conn = self._rx_conn if (self._rx_conn is not None and self._tx_conn is not None) else None
            generation = self._conn_generation
        if rx_conn is None or not self.is_connected():
            raise QmtBridgeDisconnectedError(
                f"QMT embedded named-pipe bridge is not connected (pipe={self.pipe_name})"
            )

        req_id = uuid.uuid4().hex
        waiter = _PendingRequest()
        with self._pending_lock:
            self._pending[req_id] = waiter

        frame = json.dumps(
            {"type": "req", "id": req_id, "op": op, "params": params or {}},
            ensure_ascii=False,
            default=str,
        )

        try:
            with self._send_lock:
                rx_conn.write_frame(frame)
        except Exception as exc:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            self._drop_active_pair(generation, reason=f"failed to write pipe request {op}: {exc}", notify=True)
            raise QmtBridgeDisconnectedError(f"failed to send pipe bridge request {op}: {exc}") from exc

        effective_timeout = self.request_timeout_seconds if timeout is None else max(0.1, float(timeout))
        completed = waiter.event.wait(timeout=effective_timeout)
        with self._pending_lock:
            self._pending.pop(req_id, None)

        if not completed:
            raise QmtBridgeTimeoutError(
                f"QMT embedded named-pipe request '{op}' timed out after {effective_timeout:.1f}s"
            )
        if waiter.error is not None:
            raise waiter.error
        resp = waiter.response or {}
        if not resp.get("ok"):
            err_msg = str(resp.get("error") or f"QMT pipe bridge op '{op}' failed")
            err_code = str(resp.get("error_code") or "QMT_BRIDGE_OP_FAILED")
            raise QmtBridgeError(err_msg, error_code=err_code)
        return resp.get("data")

    @staticmethod
    def _safe_close(conn: FrameConnection | None) -> None:
        if conn is None:
            return
        try:
            conn.close()
        except Exception:
            pass

    def _accept_loop(self) -> None:
        while not self._stopped.is_set():
            acceptor = self._acceptor
            if acceptor is None:
                break
            try:
                conn = acceptor.accept()
            except OSError as exc:
                if self._stopped.is_set():
                    break
                logger.warning(f"QMT pipe bridge accept error ({self.pipe_name}): {exc}")
                time.sleep(0.1)
                continue
            if conn is None:
                if self._stopped.is_set():
                    break
                continue
            worker = threading.Thread(
                target=self._handle_pipe_client,
                args=(conn,),
                name="qmt-bridge-pipe-client",
                daemon=True,
            )
            worker.start()

    def _prune_stale_staging_locked(self, now: float) -> None:
        expired = [iid for iid, entry in self._staging.items() if (now - entry.get("created_at", now)) > 15.0]
        for iid in expired:
            entry = self._staging.pop(iid, None)
            if entry:
                for key in ("qmt_rx", "qmt_tx", "qmt_quote"):
                    self._safe_close(entry.get(key))

    def _handle_pipe_client(self, conn: FrameConnection) -> None:
        role = ""
        instance_id = ""
        my_generation = 0
        keep_open = False
        try:
            first_frame = conn.read_frame()
            if not first_frame:
                return
            hello = json.loads(first_frame)
            if not isinstance(hello, dict) or hello.get("type") != "hello":
                logger.warning("QMT pipe bridge rejected client: expected hello frame")
                return
            if self.auth_token and str(hello.get("auth_token") or "") != self.auth_token:
                logger.warning("QMT pipe bridge rejected client: invalid auth_token")
                return

            role = str(hello.get("role") or "").strip().lower()
            if role not in {"qmt_rx", "qmt_tx", "qmt_quote"}:
                logger.warning(f"QMT pipe bridge rejected client: unknown role={role!r}")
                return
            if role == "qmt_quote" and not self.quote_pipe_enabled:
                logger.info("QMT pipe bridge ignoring qmt_quote connection (quote_pipe_enabled=false)")
                return

            instance_id = str(hello.get("instance_id") or "").strip() or uuid.uuid4().hex
            incoming_started_at = float(hello.get("started_at") or 0.0)

            old_conns_to_close: list[FrameConnection] = []
            replaced_active = False

            with self._conn_lock:
                self._prune_stale_staging_locked(time.monotonic())
                if (
                    self._rx_conn is not None
                    and self._tx_conn is not None
                    and self._active_started_at > 0
                    and incoming_started_at > 0
                    and incoming_started_at < self._active_started_at
                    and instance_id != self._active_instance_id
                ):
                    logger.warning(
                        f"QMT pipe bridge rejected stale peer ({role}): started_at={incoming_started_at} < active={self._active_started_at}"
                    )
                    return

                if role == "qmt_quote":
                    if instance_id == self._active_instance_id and self._rx_conn is not None and self._tx_conn is not None:
                        if self._quote_conn is not None and self._quote_conn is not conn:
                            old_conns_to_close.append(self._quote_conn)
                        self._quote_conn = conn
                        my_generation = self._conn_generation
                    else:
                        entry = self._staging.setdefault(
                            instance_id,
                            {"created_at": time.monotonic(), "started_at": incoming_started_at, "hello": dict(hello)},
                        )
                        if entry.get("qmt_quote") is not None:
                            old_conns_to_close.append(entry["qmt_quote"])
                        entry["qmt_quote"] = conn
                    keep_open = True
                else:
                    entry = self._staging.setdefault(
                        instance_id,
                        {"created_at": time.monotonic(), "started_at": incoming_started_at, "hello": dict(hello)},
                    )
                    if entry.get(role) is not None and entry[role] is not conn:
                        old_conns_to_close.append(entry[role])
                    entry[role] = conn
                    entry["hello"] = dict(hello)
                    if incoming_started_at > 0:
                        entry["started_at"] = incoming_started_at
                    keep_open = True

                    if entry.get("qmt_rx") is not None and entry.get("qmt_tx") is not None:
                        self._staging.pop(instance_id, None)
                        if self._rx_conn is not None or self._tx_conn is not None:
                            replaced_active = True
                        for prev in (self._rx_conn, self._tx_conn, self._quote_conn):
                            if prev is not None and prev not in (
                                entry.get("qmt_rx"),
                                entry.get("qmt_tx"),
                                entry.get("qmt_quote"),
                            ):
                                old_conns_to_close.append(prev)
                        self._conn_generation += 1
                        my_generation = self._conn_generation
                        self._rx_conn = entry["qmt_rx"]
                        self._tx_conn = entry["qmt_tx"]
                        self._quote_conn = entry.get("qmt_quote")
                        self._active_instance_id = instance_id
                        self._active_started_at = float(entry.get("started_at") or 0.0)
                        self._hello_info = dict(entry["hello"])
                        self._last_seen_monotonic = time.monotonic()

            for old_c in old_conns_to_close:
                self._safe_close(old_c)
            if replaced_active:
                logger.info("QMT pipe bridge replaced previous peer connection with newer instance")
                self._fail_all_pending(QmtBridgeDisconnectedError("QMT pipe bridge connection replaced"))
                self._notify_disconnected()

            if role == "qmt_rx":
                # Proxy only writes requests to qmt_rx; keep handle open and exit handshake thread.
                logger.debug(f"QMT pipe bridge qmt_rx registered: instance_id={instance_id}")
                return

            if role == "qmt_tx":
                # Wait briefly for qmt_rx to finish pairing if qmt_tx won the race
                if my_generation == 0:
                    deadline = time.monotonic() + 3.0
                    while not self._stopped.is_set() and time.monotonic() < deadline:
                        with self._conn_lock:
                            if self._tx_conn is conn:
                                my_generation = self._conn_generation
                                break
                        time.sleep(0.01)
                logger.info(
                    f"QMT pipe bridge control channel ready: pipe={self.pipe_name}, instance_id={instance_id}, "
                    f"account_id={hello.get('account_id', '')}, pid={hello.get('pid')}"
                )
                if my_generation > 0:
                    self._notify_connected_async()
                self._read_tx_loop(conn, my_generation)
                return

            if role == "qmt_quote":
                logger.info(
                    f"QMT pipe bridge dedicated quote channel ready: pipe={self.pipe_name}, instance_id={instance_id}"
                )
                self._read_quote_loop(conn, instance_id)
                return
        except Exception as exc:
            if not self._stopped.is_set():
                logger.warning(f"QMT pipe bridge client error (role={role or 'unknown'}): {exc}")
        finally:
            if not keep_open:
                self._safe_close(conn)

    def _read_tx_loop(self, conn: FrameConnection, expected_generation: int) -> None:
        try:
            while not self._stopped.is_set():
                raw = conn.read_frame()
                if raw is None:
                    break
                raw = raw.strip()
                if not raw:
                    continue
                self._last_seen_monotonic = time.monotonic()
                with self._conn_lock:
                    self._control_frames_received += 1
                try:
                    msg = json.loads(raw)
                except Exception as exc:
                    logger.warning(f"QMT pipe bridge malformed control JSON frame: {exc}")
                    continue
                if isinstance(msg, dict):
                    self._handle_message(msg)
        except Exception as exc:
            if not self._stopped.is_set():
                logger.warning(f"QMT pipe bridge control reader error: {exc}")
        finally:
            self._safe_close(conn)
            gen = expected_generation
            should_drop = False
            with self._conn_lock:
                if self._tx_conn is conn:
                    gen = self._conn_generation
                    should_drop = True
                else:
                    # Remove from staging if never promoted
                    for iid, entry in list(self._staging.items()):
                        if entry.get("qmt_tx") is conn:
                            entry.pop("qmt_tx", None)
                            if not any(entry.get(k) for k in ("qmt_rx", "qmt_tx", "qmt_quote")):
                                self._staging.pop(iid, None)
            if should_drop:
                self._drop_active_pair(gen, reason="QMT pipe bridge control channel closed", notify=True)

    def _read_quote_loop(self, conn: FrameConnection, instance_id: str) -> None:
        try:
            while not self._stopped.is_set():
                raw = conn.read_frame()
                if raw is None:
                    break
                raw = raw.strip()
                if not raw:
                    continue
                self._last_seen_monotonic = time.monotonic()
                with self._conn_lock:
                    self._quote_frames_received += 1
                try:
                    msg = json.loads(raw)
                except Exception as exc:
                    logger.warning(f"QMT pipe bridge malformed quote JSON frame: {exc}")
                    continue
                if isinstance(msg, dict) and msg.get("type") == "event":
                    self._dispatch_event(msg)
        except Exception as exc:
            if not self._stopped.is_set():
                logger.warning(f"QMT pipe bridge quote reader error: {exc}")
        finally:
            self._safe_close(conn)
            with self._conn_lock:
                if self._quote_conn is conn:
                    self._quote_conn = None
                    logger.info(f"QMT pipe bridge dedicated quote channel disconnected: instance_id={instance_id}")
                else:
                    entry = self._staging.get(instance_id)
                    if entry and entry.get("qmt_quote") is conn:
                        entry.pop("qmt_quote", None)

    def _drop_active_pair(self, generation: int, *, reason: str, notify: bool) -> None:
        conns_to_close: list[FrameConnection] = []
        dropped = False
        with self._conn_lock:
            if generation > 0 and self._conn_generation != generation:
                return
            if self._rx_conn is not None or self._tx_conn is not None:
                dropped = True
            for c in (self._rx_conn, self._tx_conn, self._quote_conn):
                if c is not None:
                    conns_to_close.append(c)
            self._rx_conn = None
            self._tx_conn = None
            self._quote_conn = None
            self._active_instance_id = ""
        for c in conns_to_close:
            self._safe_close(c)
        if dropped and notify:
            logger.warning(f"QMT embedded named-pipe bridge disconnected: {reason}")
            self._fail_all_pending(QmtBridgeDisconnectedError(reason))
            self._notify_disconnected()

    def _handle_message(self, msg: dict[str, Any]) -> None:
        msg_type = msg.get("type")
        if msg_type == "resp":
            req_id = str(msg.get("id") or "")
            with self._pending_lock:
                waiter = self._pending.get(req_id)
            if waiter is not None:
                waiter.response = msg
                waiter.event.set()
            return
        if msg_type == "event":
            self._dispatch_event(msg)
            return
        if msg_type == "heartbeat":
            if msg.get("account_id"):
                self._hello_info["account_id"] = msg["account_id"]
            return

    def _fail_all_pending(self, error: Exception) -> None:
        with self._pending_lock:
            waiters = list(self._pending.values())
            self._pending.clear()
        for waiter in waiters:
            waiter.error = error
            waiter.event.set()


def create_qmt_bridge_hub(settings: Settings) -> QmtBridgeHub | None:
    if settings.xtquant.mode == XTQuantMode.MOCK:
        return None
    backend = settings.xtquant.backend
    bridge_cfg = settings.xtquant.bridge
    if backend == XTQuantBackend.EMBEDDED_PIPE:
        hub = NamedPipeQmtBridgeHub(
            pipe_name=bridge_cfg.pipe_name,
            auth_token=bridge_cfg.auth_token,
            quote_pipe_enabled=bridge_cfg.quote_pipe_enabled,
            max_frame_bytes=bridge_cfg.max_frame_bytes,
            request_timeout_seconds=bridge_cfg.request_timeout_seconds,
            heartbeat_timeout_seconds=bridge_cfg.heartbeat_timeout_seconds,
        )
        hub.start()
        return hub
    if backend == XTQuantBackend.EMBEDDED_SOCKET:
        hub = SocketQmtBridgeHub(
            host=bridge_cfg.host,
            port=bridge_cfg.port,
            auth_token=bridge_cfg.auth_token,
            request_timeout_seconds=bridge_cfg.request_timeout_seconds,
            heartbeat_timeout_seconds=bridge_cfg.heartbeat_timeout_seconds,
        )
        hub.start()
        return hub
    if backend == XTQuantBackend.EMBEDDED_FILE:
        hub = FileQmtBridgeHub(
            io_dir=bridge_cfg.io_dir,
            request_timeout_seconds=bridge_cfg.request_timeout_seconds,
            heartbeat_timeout_seconds=bridge_cfg.heartbeat_timeout_seconds,
            poll_interval_ms=bridge_cfg.poll_interval_ms,
        )
        hub.start()
        return hub
    return None
