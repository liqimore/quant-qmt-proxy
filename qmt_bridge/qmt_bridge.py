# -*- coding: utf-8 -*-
"""Thin, strategy-free relay running inside QMT normal-mode embedded Python (3.6.8+).

STRICT STDLIB ONLY (NO importlib, NO inspect, NO third-party packages).
Supports three interchangeable local transports:
  - ``pipe`` (recommended on Windows): pure-stdlib ``ctypes``/``kernel32`` Windows
    Named Pipe with 8-byte length-prefixed framing and dedicated unidirectional
    handles (``qmt_rx``, ``qmt_tx``, ``qmt_quote``) so real-time quote pushes
    never block order/cancel responses or trade callbacks. Zero file I/O, zero
    TCP ports, zero pywin32 dependency.
  - ``socket``: reverse-connects over loopback TCP (127.0.0.1:18600) to
    ``quant-qmt-proxy`` with auto-reconnect and NDJSON framing.
  - ``file``: exchanges atomic JSON request/response files and JSONL event logs
    under ``io_dir`` (for environments where local file I/O is permitted).

All QMT API calls (``ContextInfo.*``, ``get_trade_detail_data``, ``passorder``, ``cancel``)
are strictly executed on QMT's main callback thread via ``ContextInfo.schedule_run`` (20ms,
``repeat_times=-1``) with ``ContextInfo.run_time`` (500ms) and ``handlebar`` fallbacks,
preserving the required ``ContextInfo`` frame variable on the call stack.
"""

from collections import deque
import ctypes
import datetime as dt
import json
import os
import queue
import struct
import sys
import threading
import time
import traceback
import uuid

# Avoid writing __pycache__/*.pyc inside restricted QMT environments.
sys.dont_write_bytecode = True

# Ensure newly downloaded bin.x64\DLLs and bin.x64\Lib are visible without QMT restart.
try:
    sys.path_importer_cache.clear()
except Exception:
    pass


DEFAULT_PIPE_NAME = r"\\.\pipe\quant_qmt_proxy"
PIPE_BUFFER_SIZE = 65536
PIPE_DEFAULT_MAX_FRAME_BYTES = 128 * 1024 * 1024

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_ERROR_BROKEN_PIPE = 109
_ERROR_PIPE_BUSY = 231
_ERROR_NO_DATA = 232
_ERROR_PIPE_NOT_CONNECTED = 233
_ERROR_OPERATION_ABORTED = 995

_WORKER_THREAD_NAMES = (
    "QmtBridgeSocketWorker",
    "QmtBridgePipeControlWorker",
    "QmtBridgePipeTxWorker",
    "QmtBridgePipeQuoteWorker",
)


def _normalize_pipe_name(pipe_name=None):
    raw = str(pipe_name or DEFAULT_PIPE_NAME).strip()
    if not raw:
        return DEFAULT_PIPE_NAME
    if raw.lower().startswith("\\\\.\\pipe\\"):
        return raw
    return r"\\.\pipe\%s" % raw.strip("\\/")


class _WinPipeKernel32(object):
    def __init__(self):
        if os.name != "nt":
            raise OSError("Windows Named Pipe transport requires Windows")
        from ctypes import wintypes

        self.dll = ctypes.WinDLL("kernel32", use_last_error=True)
        self.INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        self.dll.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        self.dll.CreateFileW.restype = wintypes.HANDLE

        self.dll.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
        self.dll.WaitNamedPipeW.restype = wintypes.BOOL

        self.dll.ReadFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self.dll.ReadFile.restype = wintypes.BOOL

        self.dll.WriteFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self.dll.WriteFile.restype = wintypes.BOOL

        self.dll.CloseHandle.argtypes = [wintypes.HANDLE]
        self.dll.CloseHandle.restype = wintypes.BOOL

        self.cancel_io_ex = getattr(self.dll, "CancelIoEx", None)
        if self.cancel_io_ex is not None:
            self.cancel_io_ex.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
            self.cancel_io_ex.restype = wintypes.BOOL

    def last_error(self):
        return int(ctypes.get_last_error())

    def invalid_handle(self, handle):
        return handle in (None, 0, self.INVALID_HANDLE_VALUE)


_PIPE_K32 = None
_PIPE_K32_LOCK = threading.Lock()


def _get_pipe_kernel32():
    global _PIPE_K32
    with _PIPE_K32_LOCK:
        if _PIPE_K32 is None:
            _PIPE_K32 = _WinPipeKernel32()
        return _PIPE_K32


class _WinNamedPipeClientConn(object):
    def __init__(self, handle, pipe_name, max_frame_bytes=PIPE_DEFAULT_MAX_FRAME_BYTES):
        self.handle = handle
        self.pipe_name = pipe_name
        self.max_frame_bytes = max(1024, int(max_frame_bytes))
        self._write_lock = threading.RLock()
        self._close_lock = threading.Lock()
        self.closed = False

    def read_frame(self):
        header = self._read_exact(8)
        if header is None:
            return None
        size = struct.unpack("!Q", header)[0]
        if size > self.max_frame_bytes:
            raise ValueError("named pipe frame too large: %s > %s" % (size, self.max_frame_bytes))
        if size == 0:
            return ""
        data = self._read_exact(size)
        if data is None:
            return None
        return data.decode("utf-8", errors="replace")

    def write_frame(self, payload):
        if isinstance(payload, str):
            data = payload.encode("utf-8")
        else:
            data = bytes(payload)
        if len(data) > self.max_frame_bytes:
            raise ValueError("named pipe outbound frame too large: %s > %s" % (len(data), self.max_frame_bytes))
        frame = struct.pack("!Q", len(data)) + data
        self._write_all(frame)

    def close(self):
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
            handle = self.handle
        k32 = _get_pipe_kernel32()
        try:
            if k32.cancel_io_ex is not None:
                try:
                    k32.cancel_io_ex(handle, None)
                except Exception:
                    pass
        finally:
            try:
                k32.dll.CloseHandle(handle)
            except Exception:
                pass

    def _read_exact(self, size):
        from ctypes import wintypes

        chunks = []
        remaining = int(size)
        k32 = _get_pipe_kernel32()
        while remaining > 0:
            if self.closed:
                return None
            chunk_size = min(remaining, PIPE_BUFFER_SIZE)
            buf = ctypes.create_string_buffer(chunk_size)
            read = wintypes.DWORD(0)
            ok = k32.dll.ReadFile(self.handle, buf, chunk_size, ctypes.byref(read), None)
            if not ok:
                err = k32.last_error()
                if err in (
                    _ERROR_BROKEN_PIPE,
                    _ERROR_NO_DATA,
                    _ERROR_PIPE_NOT_CONNECTED,
                    _ERROR_OPERATION_ABORTED,
                ):
                    return None
                raise OSError(err, "ReadFile failed with winerror=%s" % err)
            if read.value == 0:
                return None
            chunks.append(buf.raw[: read.value])
            remaining -= read.value
        return b"".join(chunks)

    def _write_all(self, data):
        from ctypes import wintypes

        offset = 0
        total = len(data)
        k32 = _get_pipe_kernel32()
        with self._write_lock:
            while offset < total:
                if self.closed:
                    raise OSError(_ERROR_PIPE_NOT_CONNECTED, "named pipe is closed")
                chunk = data[offset : offset + PIPE_BUFFER_SIZE]
                buf = ctypes.create_string_buffer(chunk)
                written = wintypes.DWORD(0)
                ok = k32.dll.WriteFile(self.handle, buf, len(chunk), ctypes.byref(written), None)
                if not ok:
                    err = k32.last_error()
                    raise OSError(err, "WriteFile failed with winerror=%s" % err)
                if written.value <= 0:
                    raise OSError("WriteFile wrote zero bytes")
                offset += written.value


def _connect_win_pipe(pipe_name, timeout_ms=3000, stop_event=None, max_frame_bytes=PIPE_DEFAULT_MAX_FRAME_BYTES):
    normalized = _normalize_pipe_name(pipe_name)
    k32 = _get_pipe_kernel32()
    deadline = time.monotonic() + max(float(timeout_ms), 1.0) / 1000.0
    last_error = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            raise RuntimeError("named pipe connect cancelled")
        handle = k32.dll.CreateFileW(
            normalized,
            _GENERIC_READ | _GENERIC_WRITE,
            0,
            None,
            _OPEN_EXISTING,
            0,
            None,
        )
        if not k32.invalid_handle(handle):
            conn = _WinNamedPipeClientConn(handle, normalized, max_frame_bytes=max_frame_bytes)
            if stop_event is not None and stop_event.is_set():
                conn.close()
                raise RuntimeError("named pipe connect cancelled")
            return conn
        last_error = k32.last_error()
        if last_error == _ERROR_PIPE_BUSY:
            wait_ms = min(50 if stop_event is not None else 250, max(1, int((deadline - time.monotonic()) * 1000)))
            k32.dll.WaitNamedPipeW(normalized, wait_ms)
        elif stop_event is not None:
            stop_event.wait(0.05)
        else:
            time.sleep(0.05)
        if stop_event is not None and stop_event.is_set():
            raise RuntimeError("named pipe connect cancelled")
        if time.monotonic() >= deadline:
            raise OSError(last_error, "connect named pipe timeout pipe=%s winerror=%s" % (normalized, last_error))


class _BoundedFrameQueue(object):
    """Thread-safe FIFO queue enforcing both frame count and byte size budgets."""

    def __init__(self, max_frames=4096, max_bytes=64 * 1024 * 1024):
        self.max_frames = max(1, int(max_frames))
        self.max_bytes = max(4096, int(max_bytes))
        self._cond = threading.Condition()
        self._items = deque()
        self._total_bytes = 0
        self.dropped_frames = 0
        self.peak_frames = 0
        self.peak_bytes = 0

    def put_nowait(self, item, size_bytes=None):
        if size_bytes is None:
            if isinstance(item, (str, bytes, bytearray)):
                size_bytes = len(item)
            else:
                size_bytes = 256
        size_bytes = max(1, int(size_bytes))
        with self._cond:
            while self._items and (
                len(self._items) >= self.max_frames
                or (self._total_bytes + size_bytes) > self.max_bytes
            ):
                _old_item, old_size = self._items.popleft()
                self._total_bytes = max(0, self._total_bytes - old_size)
                self.dropped_frames += 1
            self._items.append((item, size_bytes))
            self._total_bytes += size_bytes
            if len(self._items) > self.peak_frames:
                self.peak_frames = len(self._items)
            if self._total_bytes > self.peak_bytes:
                self.peak_bytes = self._total_bytes
            self._cond.notify()

    def get(self, timeout=0.1):
        with self._cond:
            if not self._items:
                self._cond.wait(timeout=timeout)
            if not self._items:
                return None
            item, size_bytes = self._items.popleft()
            self._total_bytes = max(0, self._total_bytes - size_bytes)
            return item

    def get_nowait(self):
        with self._cond:
            if not self._items:
                return None
            item, size_bytes = self._items.popleft()
            self._total_bytes = max(0, self._total_bytes - size_bytes)
            return item

    def wake_all(self):
        with self._cond:
            self._cond.notify_all()

    def clear(self):
        with self._cond:
            self._items.clear()
            self._total_bytes = 0
            self._cond.notify_all()

    def stats(self):
        with self._cond:
            return {
                "queued_frames": len(self._items),
                "queued_bytes": self._total_bytes,
                "max_frames": self.max_frames,
                "max_bytes": self.max_bytes,
                "dropped_frames": self.dropped_frames,
                "peak_frames": self.peak_frames,
                "peak_bytes": self.peak_bytes,
            }


def _safe_serialize(obj, depth=0):
    if depth > 6:
        return str(obj)
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if obj != obj or obj == float("inf") or obj == float("-inf"):
            return None
        return obj
    if isinstance(obj, (list, tuple)):
        return [_safe_serialize(item, depth + 1) for item in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            out[str(k)] = _safe_serialize(v, depth + 1)
        return out
    if hasattr(obj, "tolist") and not isinstance(obj, (bytes, bytearray)):
        try:
            return _safe_serialize(obj.tolist(), depth + 1)
        except Exception:
            pass
    result = {}
    for name in dir(obj):
        if name.startswith("__"):
            continue
        try:
            val = getattr(obj, name)
            if callable(val):
                continue
            if val is None or isinstance(val, (bool, int, str)):
                result[name] = val
            elif isinstance(val, float):
                result[name] = None if (val != val or val == float("inf") or val == float("-inf")) else val
            elif isinstance(val, (list, tuple)):
                cleaned = []
                for x in val:
                    if isinstance(x, float) and (x != x or x == float("inf") or x == float("-inf")):
                        cleaned.append(None)
                    elif x is None or isinstance(x, (bool, int, float, str)):
                        cleaned.append(x)
                    else:
                        cleaned.append(str(x))
                result[name] = cleaned
            else:
                result[name] = str(val)
        except Exception:
            continue
    return result


def _atomic_write_json(path, data):
    tmp_path = path + ".tmp"
    payload = json.dumps(data, ensure_ascii=False, default=str)
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
    os.replace(tmp_path, path)


def _extract_order_error_fields(order_args, err_msg, default_account_id):
    info = {
        "account_id": default_account_id,
        "order_id": "",
        "error_id": -1,
        "error_msg": str(err_msg or ""),
        "strategy_name": "",
        "order_remark": "",
    }
    if isinstance(order_args, dict):
        info["account_id"] = str(order_args.get("account_id") or order_args.get("accountID") or default_account_id)
        info["order_id"] = str(order_args.get("order_id") or order_args.get("orderID") or "")
        info["strategy_name"] = str(order_args.get("strategy_name") or order_args.get("strategyName") or "")
        info["order_remark"] = str(order_args.get("order_remark") or order_args.get("userOrderId") or "")
        return info
    if isinstance(order_args, (list, tuple)):
        # Standard passorder arg tuple: (opType, orderType, accountid, orderCode, prType, price, volume, strategyName, quickTrade, userOrderId)
        if len(order_args) >= 3 and order_args[2]:
            info["account_id"] = str(order_args[2])
        if len(order_args) >= 8 and order_args[7]:
            info["strategy_name"] = str(order_args[7])
        if len(order_args) >= 10 and order_args[9]:
            info["order_remark"] = str(order_args[9])
        return info
    if order_args is not None:
        ser = _safe_serialize(order_args)
        if isinstance(ser, dict):
            info["account_id"] = str(
                ser.get("m_strAccountID") or ser.get("account_id") or ser.get("accountID") or default_account_id
            )
            info["order_id"] = str(ser.get("m_nOrderID") or ser.get("order_id") or "")
            info["strategy_name"] = str(ser.get("m_strOptName") or ser.get("strategyName") or "")
            info["order_remark"] = str(ser.get("m_strRemark") or ser.get("userOrderId") or ser.get("order_remark") or "")
    return info


class QmtEmbeddedBridge(object):
    def __init__(self):
        self._lock = threading.RLock()
        self._drain_lock = threading.RLock()
        self._started = False
        self._stop_evt = threading.Event()
        self._ctx = None
        self._g = {}

        self.transport = "pipe"
        self.host = "127.0.0.1"
        self.port = 18600
        self.auth_token = ""
        self.pipe_name = DEFAULT_PIPE_NAME
        self.quote_pipe_enabled = True
        self.pipe_connect_timeout_ms = 3000
        self.max_frame_bytes = PIPE_DEFAULT_MAX_FRAME_BYTES
        self.send_max_frames = 4096
        self.send_max_bytes = 64 * 1024 * 1024
        self.account_id = ""
        self.account_type = "STOCK"
        self.io_dir = r"C:\qmt_bridge_io"
        self.poll_ms = 20
        self._pipe_connector = None

        self._req_q = queue.Queue(maxsize=512)
        self._out_q = queue.Queue(maxsize=2048)
        self._pipe_control_out = _BoundedFrameQueue(max_frames=self.send_max_frames, max_bytes=self.send_max_bytes)
        self._pipe_quote_out = _BoundedFrameQueue(max_frames=self.send_max_frames, max_bytes=self.send_max_bytes)

        self._sock_thread = None
        self._active_sock = None
        self._pipe_ctrl_thread = None
        self._pipe_quote_thread = None
        self._pipe_conn_lock = threading.RLock()
        self._pipe_rx_conn = None
        self._pipe_tx_conn = None
        self._pipe_quote_conn = None
        self._pipe_generation = 0
        self._pipe_active_instance_id = ""
        self._pipe_base_instance_id = ""

        self._started_at = 0.0
        self._last_drain_ts = 0.0
        self._drain_seen = False
        self._active_sub_ids = set()
        self._file_seen = set()
        self._last_hb_ts = 0.0
        self._sched_key = None
        self._callback_registered = False

    def _log(self, msg):
        try:
            print("[QmtBridge] %s" % msg)
        except Exception:
            pass

    def _get_global(self, name):
        fn = self._g.get(name)
        if fn is None:
            try:
                import builtins
                fn = getattr(builtins, name, None)
            except Exception:
                fn = None
        return fn

    def _enqueue_out(self, msg):
        if self.transport == "pipe":
            raw = json.dumps(msg, ensure_ascii=False, default=str)
            is_quote = msg.get("type") == "event" and msg.get("event_type") == "quote"
            if is_quote and self.quote_pipe_enabled:
                self._pipe_quote_out.put_nowait(raw, len(raw))
            else:
                self._pipe_control_out.put_nowait(raw, len(raw))
            return

        try:
            self._out_q.put_nowait(msg)
        except queue.Full:
            try:
                self._out_q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._out_q.put_nowait(msg)
            except queue.Full:
                pass

    def _stop_previous_instances(self):
        prev = getattr(sys, "_qmt_embedded_bridge_active", None)
        if prev is not None and prev is not self and hasattr(prev, "stop"):
            try:
                prev.stop()
            except Exception:
                pass
        for t in list(threading.enumerate()):
            if t.name in _WORKER_THREAD_NAMES and t is not threading.current_thread():
                owner = getattr(getattr(t, "_target", None), "__self__", None)
                if owner is not None and owner is not self and hasattr(owner, "stop"):
                    try:
                        owner.stop()
                    except Exception:
                        pass
        sys._qmt_embedded_bridge_active = self

    def _register_qmt_callbacks(self, ContextInfo, stage):
        if ContextInfo is None:
            return
        if not self._callback_registered:
            reg_fn = getattr(ContextInfo, "register_callback", None)
            if callable(reg_fn):
                try:
                    reg_fn(0)
                    self._callback_registered = True
                except Exception as exc:
                    self._log("register_callback(0) warning (%s): %s" % (stage, exc))
        if self.account_id:
            try:
                ContextInfo.set_account(self.account_id)
            except Exception as exc:
                self._log("set_account(%s) warning (%s): %s" % (self.account_id, stage, exc))

    def start(self, ContextInfo, strategy_globals, config=None):
        with self._lock:
            if self._started:
                return
            self._stop_previous_instances()
            self._started = True
            self._started_at = time.time()
            self._last_drain_ts = self._started_at
            self._drain_seen = False
            self._callback_registered = False
            self._stop_evt.clear()
            self._ctx = ContextInfo
            self._g = strategy_globals or {}

            cfg = dict(config or {})
            try:
                sys.modules.pop("qmt_bridge_local_config", None)
                import qmt_bridge_local_config
                override = getattr(qmt_bridge_local_config, "BRIDGE_CONFIG_OVERRIDE", None)
                if isinstance(override, dict):
                    cfg.update(override)
            except Exception:
                pass
            self.transport = str(cfg.get("transport") or "pipe").strip().lower()
            self.host = str(cfg.get("host") or "127.0.0.1").strip()
            self.port = int(cfg.get("port") or 18600)
            self.auth_token = str(cfg.get("auth_token") or "")
            self.pipe_name = _normalize_pipe_name(cfg.get("pipe_name") or DEFAULT_PIPE_NAME)
            self.quote_pipe_enabled = bool(cfg.get("quote_pipe_enabled", True))
            self.pipe_connect_timeout_ms = max(200, int(cfg.get("pipe_connect_timeout_ms") or 3000))
            self.max_frame_bytes = max(1024, int(cfg.get("max_frame_bytes") or PIPE_DEFAULT_MAX_FRAME_BYTES))
            self.send_max_frames = max(16, int(cfg.get("send_max_frames") or 4096))
            self.send_max_bytes = max(65536, int(cfg.get("send_max_bytes") or (64 * 1024 * 1024)))
            self.account_id = str(cfg.get("account_id") or getattr(ContextInfo, "accountid", "") or "").strip()
            self.account_type = str(cfg.get("account_type") or "STOCK").strip().upper()
            self.io_dir = str(cfg.get("io_dir") or r"C:\qmt_bridge_io")
            self.poll_ms = max(10, int(cfg.get("poll_ms") or 20))
            self._pipe_connector = cfg.get("pipe_connector")

            self._pipe_control_out = _BoundedFrameQueue(
                max_frames=self.send_max_frames,
                max_bytes=self.send_max_bytes,
            )
            self._pipe_quote_out = _BoundedFrameQueue(
                max_frames=self.send_max_frames,
                max_bytes=self.send_max_bytes,
            )
            self._pipe_base_instance_id = "%s.%s.%s" % (
                os.getpid(),
                int(self._started_at * 1000),
                uuid.uuid4().hex[:8],
            )
            self._pipe_generation = 0
            self._pipe_active_instance_id = ""

            self._register_qmt_callbacks(ContextInfo, "init")

            # Schedule high-frequency 20ms main-thread drain (repeat_times=-1 = infinite!)
            if hasattr(ContextInfo, "schedule_run"):
                try:
                    self._sched_key = ContextInfo.schedule_run(
                        self._on_sched_tick,
                        dt.datetime.now() + dt.timedelta(milliseconds=50),
                        repeat_times=-1,
                        interval=dt.timedelta(milliseconds=self.poll_ms),
                        name="qmt_bridge_drain",
                    )
                except Exception as exc:
                    self._log("schedule_run failed, falling back to run_time: %s" % exc)

            # Always also register 500ms run_time safety fallback
            try:
                ContextInfo.run_time("on_bridge_timer", "500nMilliSecond", "2020-01-01 00:00:00", "SH")
            except Exception as exc:
                self._log("run_time fallback registration warning: %s" % exc)

            if self.transport == "pipe":
                self._pipe_ctrl_thread = threading.Thread(
                    target=self._pipe_control_worker,
                    name="QmtBridgePipeControlWorker",
                    daemon=True,
                )
                self._pipe_ctrl_thread.start()
                if self.quote_pipe_enabled:
                    self._pipe_quote_thread = threading.Thread(
                        target=self._pipe_quote_worker,
                        name="QmtBridgePipeQuoteWorker",
                        daemon=True,
                    )
                    self._pipe_quote_thread.start()
                self._log(
                    "started pipe bridge -> %s (quote_pipe=%s, account_id=%s, poll_ms=%d)"
                    % (self.pipe_name, self.quote_pipe_enabled, self.account_id, self.poll_ms)
                )
            elif self.transport == "socket":
                self._sock_thread = threading.Thread(
                    target=self._socket_worker,
                    name="QmtBridgeSocketWorker",
                    daemon=True,
                )
                self._sock_thread.start()
                self._log(
                    "started socket bridge -> %s:%d (account_id=%s, poll_ms=%d)"
                    % (self.host, self.port, self.account_id, self.poll_ms)
                )
            elif self.transport == "file":
                for sub in ("req", "resp", "events"):
                    d = os.path.join(self.io_dir, sub)
                    if not os.path.isdir(d):
                        os.makedirs(d)
                self._write_file_heartbeat(force=True)
                self._log("started file bridge -> %s (account_id=%s)" % (self.io_dir, self.account_id))
            else:
                self._log("unknown transport: %s" % self.transport)

    def after_init(self, ContextInfo):
        if ContextInfo is not None:
            self._ctx = ContextInfo
        self._register_qmt_callbacks(ContextInfo, "after_init")

    def stop(self, ContextInfo=None):
        with self._lock:
            self._stop_evt.set()
            self._started = False
            ctx = ContextInfo or self._ctx
            sock = self._active_sock
            self._active_sock = None
            sub_ids = list(self._active_sub_ids)
            self._active_sub_ids.clear()
            sched_key = self._sched_key
            self._sched_key = None

        pipe_conns = []
        with self._pipe_conn_lock:
            for c in (self._pipe_rx_conn, self._pipe_tx_conn, self._pipe_quote_conn):
                if c is not None:
                    pipe_conns.append(c)
            self._pipe_rx_conn = None
            self._pipe_tx_conn = None
            self._pipe_quote_conn = None
            self._pipe_active_instance_id = ""

        self._pipe_control_out.wake_all()
        self._pipe_quote_out.wake_all()

        for c in pipe_conns:
            try:
                c.close()
            except Exception:
                pass
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        if ctx is not None:
            for sid in sub_ids:
                try:
                    ctx.unsubscribe_quote(sid)
                except Exception:
                    pass
            if sched_key is not None and hasattr(ctx, "cancel_schedule_run"):
                try:
                    ctx.cancel_schedule_run(sched_key)
                except Exception:
                    pass

    def _on_sched_tick(self, ContextInfo):
        self.drain(ContextInfo)

    def drain(self, ContextInfo):
        if self._stop_evt.is_set():
            return
        self._last_drain_ts = time.time()
        self._drain_seen = True
        if not self._drain_lock.acquire(blocking=False):
            return
        try:
            # 1. Drain pipe/socket request queue on QMT main thread
            for _ in range(64):
                try:
                    req = self._req_q.get_nowait()
                except queue.Empty:
                    break
                resp = self._dispatch_one(req, ContextInfo)
                self._enqueue_out(resp)

            # 2. If running in file transport mode, process atomic file queue & flush events
            if self.transport == "file":
                self._drain_file_transport(ContextInfo)
        finally:
            self._drain_lock.release()

    def _dispatch_one(self, req, ContextInfo):
        # IMPORTANT: parameter MUST remain named ``ContextInfo`` on the call stack!
        req_id = str(req.get("id") or "")
        op = str(req.get("op") or "")
        params = req.get("params") or {}
        try:
            data = self._execute_op(op, params, ContextInfo)
            return {"type": "resp", "id": req_id, "op": op, "ok": True, "data": data}
        except Exception as exc:
            return {
                "type": "resp",
                "id": req_id,
                "op": op,
                "ok": False,
                "error": "%s: %s" % (type(exc).__name__, exc),
                "error_code": "QMT_OP_ERROR",
                "traceback": traceback.format_exc()[-800:],
            }

    def _execute_op(self, op, params, ContextInfo):
        if op == "ping":
            info = {
                "pong": True,
                "ts": time.time(),
                "account_id": self.account_id,
                "pid": os.getpid(),
                "transport": self.transport,
            }
            if self.transport == "pipe":
                info["control_queue"] = self._pipe_control_out.stats()
                info["quote_queue"] = self._pipe_quote_out.stats()
            return info

        if op == "bind_account":
            acct = str(params.get("account_id") or self.account_id).strip()
            acct_type = str(params.get("account_type") or self.account_type).strip().upper()
            if not acct:
                raise ValueError("account_id is required")
            self.account_id = acct
            self.account_type = acct_type
            ContextInfo.set_account(acct)
            return {"bound": True, "account_id": acct, "account_type": acct_type}

        if op == "query_trade_detail":
            gtd = self._get_global("get_trade_detail_data")
            if gtd is None:
                raise RuntimeError("get_trade_detail_data is unavailable in QMT globals")
            acct = str(params.get("account_id") or self.account_id).strip()
            acct_type = str(params.get("account_type") or self.account_type).strip().upper()
            datatype = str(params.get("datatype") or "ACCOUNT").strip().upper()
            objs = gtd(acct, acct_type, datatype) or []
            return {"count": len(objs), "items": [_safe_serialize(item) for item in objs]}

        if op == "passorder":
            po = self._get_global("passorder")
            if po is None:
                raise RuntimeError("passorder is unavailable in QMT globals")
            op_type = int(params["op_type"])
            order_type = int(params.get("order_type", 1101))
            acct = str(params.get("account_id") or self.account_id).strip()
            stock_code = str(params["stock_code"]).strip().upper()
            price_type = int(params["price_type"])
            price = float(params.get("price", 0.0))
            volume = int(params["volume"])
            strategy_name = str(params.get("strategy_name") or "qmt_proxy")
            quick_trade = int(params.get("quick_trade", 2))
            user_order_id = str(params.get("user_order_id") or "")
            po(
                op_type,
                order_type,
                acct,
                stock_code,
                price_type,
                price,
                volume,
                strategy_name,
                quick_trade,
                user_order_id,
                ContextInfo,
            )
            return {"submitted": True, "user_order_id": user_order_id}

        if op == "cancel":
            cancel_fn = self._get_global("cancel")
            if cancel_fn is None:
                raise RuntimeError("cancel is unavailable in QMT globals")
            order_sysid = str(params["order_sysid"]).strip()
            acct = str(params.get("account_id") or self.account_id).strip()
            acct_type = str(params.get("account_type") or self.account_type).strip().upper()
            ret = cancel_fn(order_sysid, acct, acct_type, ContextInfo)
            accepted = True if ret is None else bool(ret)
            return {"accepted": accepted, "raw_ret": _safe_serialize(ret), "order_sysid": order_sysid}

        if op == "get_full_tick":
            symbols = list(params.get("symbols") or [])
            raw = ContextInfo.get_full_tick(symbols)
            return _safe_serialize(raw or {})

        if op == "get_market_data_ex_ori":
            raw_fields = list(params.get("fields") or [])
            # Normalize xtdata field aliases for ContextInfo.get_market_data_ex_ori
            fields = [
                ("settelementPrice" if f == "settle" else f)
                for f in raw_fields
                if f != "time"
            ]
            symbols = list(params.get("symbols") or [])
            period = str(params.get("period") or "1d")
            start_time = str(params.get("start_time") or "")
            end_time = str(params.get("end_time") or "")
            count = int(params.get("count", -1))
            dividend_type = str(params.get("dividend_type") or "none")
            fill_data = bool(params.get("fill_data", True))
            if hasattr(ContextInfo, "get_market_data_ex_ori"):
                raw = ContextInfo.get_market_data_ex_ori(
                    fields,
                    symbols,
                    period=period,
                    start_time=start_time,
                    end_time=end_time,
                    count=count,
                    dividend_type=dividend_type,
                    fill_data=fill_data,
                    subscribe=False,
                )
            else:
                raw = ContextInfo.get_market_data_ex(
                    fields,
                    symbols,
                    period=period,
                    start_time=start_time,
                    end_time=end_time,
                    count=count,
                    dividend_type=dividend_type,
                    fill_data=fill_data,
                    subscribe=False,
                )
            return _safe_serialize(raw or {})

        if op == "get_instrument_detail":
            sym = str(params["symbol"]).strip().upper()
            raw = ContextInfo.get_instrument_detail(sym)
            return _safe_serialize(raw or {})

        if op == "get_trading_dates":
            market = str(params.get("market") or "SH").strip().upper()
            bench = "000001.SH" if market in ("SH", "SHA", "SSE") else "399001.SZ"
            start_date = str(params.get("start_time") or "")
            end_date = str(params.get("end_time") or "")
            raw_count = params.get("count")
            count = int(raw_count) if raw_count not in (None, "", 0) else -1
            raw = ContextInfo.get_trading_dates(bench, start_date, end_date, count, period="1d")
            if not raw and count == -1 and (start_date or end_date):
                raw = ContextInfo.get_trading_dates(bench, start_date, end_date, 10000, period="1d")
            return [str(x) for x in (raw or [])]

        if op == "get_weight_in_index":
            index_code = str(params["index_code"]).strip().upper()
            stocks = []
            try:
                stocks = ContextInfo.get_stock_list_in_sector(index_code) or []
            except Exception:
                stocks = []
            weights = {}
            for code in stocks:
                try:
                    w = ContextInfo.get_weight_in_index(index_code, code)
                    if w is not None:
                        weights[str(code)] = float(w)
                except Exception:
                    continue
            return weights

        if op == "get_sector_list":
            get_sectors = self._get_global("get_sector_list")
            sectors = []
            if callable(get_sectors):
                try:
                    sectors = get_sectors() or []
                except TypeError:
                    try:
                        sectors = get_sectors("") or []
                    except Exception:
                        sectors = []
            if not sectors and hasattr(ContextInfo, "get_sector_list"):
                try:
                    sectors = ContextInfo.get_sector_list() or []
                except Exception:
                    sectors = []
            out = []
            for sec in sectors:
                try:
                    syms = ContextInfo.get_stock_list_in_sector(sec) or []
                except Exception:
                    syms = []
                out.append({"sector_name": str(sec), "symbols": [str(s) for s in syms]})
            return out

        if op == "get_raw_financial_data":
            symbols = list(params.get("symbols") or [])
            table_names = list(params.get("table_names") or [])
            start_time = str(params.get("start_time") or "")
            end_time = str(params.get("end_time") or "")
            raw = ContextInfo.get_raw_financial_data(table_names, symbols, start_time, end_time)
            return _safe_serialize(raw or [])

        if op == "subscribe_quote":
            stock_code = str(params["stock_code"]).strip().upper()
            period = str(params.get("period") or "tick")
            dividend_type = str(params.get("dividend_type") or "none")
            holder = {"sub_id": -1, "early": []}

            def _on_quote(datas):
                ser = _safe_serialize(datas)
                if holder["sub_id"] <= 0:
                    if len(holder["early"]) < 64:
                        holder["early"].append((ser, time.time()))
                    return
                self._enqueue_out(
                    {
                        "type": "event",
                        "event_type": "quote",
                        "sub_id": holder["sub_id"],
                        "data": ser,
                        "ts": time.time(),
                    }
                )

            sub_id = ContextInfo.subscribe_quote(
                stock_code,
                period=period,
                dividend_type=dividend_type,
                result_type="dict",
                callback=_on_quote,
            )
            holder["sub_id"] = int(sub_id) if sub_id is not None else -1
            if holder["sub_id"] > 0:
                self._active_sub_ids.add(holder["sub_id"])
                for ser, ts in holder["early"]:
                    self._enqueue_out(
                        {
                            "type": "event",
                            "event_type": "quote",
                            "sub_id": holder["sub_id"],
                            "data": ser,
                            "ts": ts,
                        }
                    )
            holder["early"] = []
            return {"sub_id": holder["sub_id"]}

        if op == "subscribe_whole_quote":
            code_list = list(params.get("code_list") or ["SH", "SZ"])
            holder = {"sub_id": -1, "early": []}

            def _on_whole(datas):
                ser = _safe_serialize(datas)
                if holder["sub_id"] <= 0:
                    if len(holder["early"]) < 64:
                        holder["early"].append((ser, time.time()))
                    return
                self._enqueue_out(
                    {
                        "type": "event",
                        "event_type": "quote",
                        "sub_id": holder["sub_id"],
                        "data": ser,
                        "ts": time.time(),
                    }
                )

            sub_id = ContextInfo.subscribe_whole_quote(code_list, callback=_on_whole)
            holder["sub_id"] = int(sub_id) if sub_id is not None else -1
            if holder["sub_id"] > 0:
                self._active_sub_ids.add(holder["sub_id"])
                for ser, ts in holder["early"]:
                    self._enqueue_out(
                        {
                            "type": "event",
                            "event_type": "quote",
                            "sub_id": holder["sub_id"],
                            "data": ser,
                            "ts": ts,
                        }
                    )
            holder["early"] = []
            return {"sub_id": holder["sub_id"]}

        if op == "unsubscribe_quote":
            sub_id = int(params["sub_id"])
            self._active_sub_ids.discard(sub_id)
            ret = ContextInfo.unsubscribe_quote(sub_id)
            return {"unsubscribed": bool(ret) if ret is not None else True, "sub_id": sub_id}

        raise ValueError("unsupported bridge op: %s" % op)

    # --- QMT Native Trade Callback Hooks ---

    def on_account_callback(self, account_info):
        data = _safe_serialize(account_info)
        acct = str(data.get("m_strAccountID") or self.account_id) if isinstance(data, dict) else self.account_id
        self._enqueue_out(
            {"type": "event", "event_type": "stock_asset", "account_id": acct, "data": data, "ts": time.time()}
        )

    def on_order_callback(self, order_info):
        data = _safe_serialize(order_info)
        acct = str(data.get("m_strAccountID") or self.account_id) if isinstance(data, dict) else self.account_id
        self._enqueue_out(
            {"type": "event", "event_type": "stock_order", "account_id": acct, "data": data, "ts": time.time()}
        )

    def on_deal_callback(self, deal_info):
        data = _safe_serialize(deal_info)
        acct = str(data.get("m_strAccountID") or self.account_id) if isinstance(data, dict) else self.account_id
        self._enqueue_out(
            {"type": "event", "event_type": "stock_trade", "account_id": acct, "data": data, "ts": time.time()}
        )

    def on_position_callback(self, position_info):
        data = _safe_serialize(position_info)
        acct = str(data.get("m_strAccountID") or self.account_id) if isinstance(data, dict) else self.account_id
        self._enqueue_out(
            {"type": "event", "event_type": "stock_position", "account_id": acct, "data": data, "ts": time.time()}
        )

    def on_order_error_callback(self, order_args, err_msg):
        data = _extract_order_error_fields(order_args, err_msg, self.account_id)
        self._enqueue_out(
            {
                "type": "event",
                "event_type": "order_error",
                "account_id": data["account_id"],
                "data": data,
                "ts": time.time(),
            }
        )

    def on_cancel_error_callback(self, cancel_args, err_msg):
        ser = _safe_serialize(cancel_args) if cancel_args is not None else {}
        data = {
            "account_id": str(ser.get("m_strAccountID") or self.account_id) if isinstance(ser, dict) else self.account_id,
            "order_id": str(ser.get("m_nOrderID") or "") if isinstance(ser, dict) else "",
            "order_sysid": str(ser.get("m_strOrderSysID") or cancel_args or ""),
            "error_id": -1,
            "error_msg": str(err_msg or ""),
        }
        self._enqueue_out(
            {
                "type": "event",
                "event_type": "cancel_error",
                "account_id": data["account_id"],
                "data": data,
                "ts": time.time(),
            }
        )

    # --- Named Pipe Transport Workers (Dedicated qmt_rx / qmt_tx / qmt_quote) ---

    def _open_pipe_role(self, role, instance_id):
        connector = self._pipe_connector or _connect_win_pipe
        conn = connector(
            self.pipe_name,
            timeout_ms=self.pipe_connect_timeout_ms,
            stop_event=self._stop_evt,
            max_frame_bytes=self.max_frame_bytes,
        )
        try:
            hello = {
                "type": "hello",
                "role": role,
                "instance_id": instance_id,
                "account_id": self.account_id,
                "py_version": sys.version.split()[0],
                "pid": os.getpid(),
                "auth_token": self.auth_token,
                "started_at": self._started_at,
                "ts": time.time(),
            }
            conn.write_frame(json.dumps(hello, ensure_ascii=False, default=str))
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise

    def _pipe_control_worker(self):
        backoff = 0.3
        while not self._stop_evt.is_set():
            rx_conn = None
            tx_conn = None
            tx_stop = threading.Event()
            tx_thread = None
            conn_instance_id = ""
            try:
                with self._pipe_conn_lock:
                    self._pipe_generation += 1
                    gen = self._pipe_generation
                    conn_instance_id = "%s.%d" % (self._pipe_base_instance_id, gen)

                rx_conn = self._open_pipe_role("qmt_rx", conn_instance_id)
                tx_conn = self._open_pipe_role("qmt_tx", conn_instance_id)
                with self._pipe_conn_lock:
                    self._pipe_rx_conn = rx_conn
                    self._pipe_tx_conn = tx_conn
                    self._pipe_active_instance_id = conn_instance_id
                backoff = 0.3
                self._log("connected control pipes to %s (instance=%s)" % (self.pipe_name, conn_instance_id))

                tx_thread = threading.Thread(
                    target=self._pipe_tx_writer,
                    args=(tx_conn, rx_conn, tx_stop),
                    name="QmtBridgePipeTxWorker",
                    daemon=True,
                )
                tx_thread.start()

                # Strictly unidirectional read loop on qmt_rx (never writes after hello)
                while not self._stop_evt.is_set() and not tx_stop.is_set():
                    raw = rx_conn.read_frame()
                    if raw is None:
                        self._log("proxy closed control pipe; reconnecting")
                        break
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    if isinstance(msg, dict) and msg.get("type") == "req":
                        try:
                            self._req_q.put(msg, timeout=1.0)
                        except queue.Full:
                            self._enqueue_out(
                                {
                                    "type": "resp",
                                    "id": str(msg.get("id") or ""),
                                    "ok": False,
                                    "error": "QMT bridge request queue full",
                                    "error_code": "QUEUE_FULL",
                                }
                            )
            except Exception as exc:
                if not self._stop_evt.is_set():
                    self._log("pipe control error (%s), retry in %.1fs" % (exc, backoff))
                    self._stop_evt.wait(backoff)
                    backoff = min(3.0, backoff * 1.5)
            finally:
                tx_stop.set()
                self._pipe_control_out.wake_all()
                quote_to_close = None
                with self._pipe_conn_lock:
                    if self._pipe_rx_conn is rx_conn:
                        self._pipe_rx_conn = None
                    if self._pipe_tx_conn is tx_conn:
                        self._pipe_tx_conn = None
                    if self._pipe_active_instance_id == conn_instance_id:
                        self._pipe_active_instance_id = ""
                        quote_to_close = self._pipe_quote_conn
                        self._pipe_quote_conn = None
                for c in (rx_conn, tx_conn, quote_to_close):
                    if c is not None:
                        try:
                            c.close()
                        except Exception:
                            pass
                if tx_thread is not None and tx_thread.is_alive():
                    tx_thread.join(timeout=1.0)

    def _pipe_tx_writer(self, tx_conn, rx_conn, tx_stop):
        last_hb = time.time()
        try:
            while not self._stop_evt.is_set() and not tx_stop.is_set():
                # Detect QMT stopping the strategy without calling stop() (main-thread drain stalled)
                now = time.time()
                if self._drain_seen and (now - self._last_drain_ts) > 5.0:
                    self._log("main-thread drain stalled (>5s); stopping pipe bridge cleanly")
                    self._stop_evt.set()
                    break

                frame = self._pipe_control_out.get(timeout=0.2)
                if frame is not None:
                    tx_conn.write_frame(frame)
                    # Burst-drain any additional queued frames immediately
                    for _ in range(63):
                        nxt = self._pipe_control_out.get_nowait()
                        if nxt is None:
                            break
                        tx_conn.write_frame(nxt)

                now = time.time()
                if (now - last_hb) >= 2.0:
                    last_hb = now
                    hb = json.dumps(
                        {"type": "heartbeat", "ts": now, "account_id": self.account_id},
                        ensure_ascii=False,
                    )
                    tx_conn.write_frame(hb)
        except Exception as exc:
            if not self._stop_evt.is_set() and not tx_stop.is_set():
                self._log("pipe tx write error: %s" % exc)
        finally:
            tx_stop.set()
            quote_conn = None
            with self._pipe_conn_lock:
                if self._pipe_tx_conn is tx_conn:
                    quote_conn = self._pipe_quote_conn
                    self._pipe_quote_conn = None
            for c in (rx_conn, tx_conn, quote_conn):
                if c is not None:
                    try:
                        c.close()
                    except Exception:
                        pass

    def _pipe_quote_worker(self):
        backoff = 0.3
        while not self._stop_evt.is_set():
            with self._pipe_conn_lock:
                instance_id = self._pipe_active_instance_id
            if not instance_id:
                self._stop_evt.wait(0.05)
                continue

            quote_conn = None
            try:
                quote_conn = self._open_pipe_role("qmt_quote", instance_id)
                with self._pipe_conn_lock:
                    if self._pipe_active_instance_id != instance_id:
                        raise RuntimeError("control pipe instance changed before quote bind")
                    self._pipe_quote_conn = quote_conn
                backoff = 0.3
                self._log("connected dedicated quote pipe to %s (instance=%s)" % (self.pipe_name, instance_id))

                while not self._stop_evt.is_set():
                    with self._pipe_conn_lock:
                        if self._pipe_active_instance_id != instance_id or self._pipe_quote_conn is not quote_conn:
                            break
                    frame = self._pipe_quote_out.get(timeout=0.2)
                    if frame is None:
                        continue
                    quote_conn.write_frame(frame)
                    for _ in range(127):
                        nxt = self._pipe_quote_out.get_nowait()
                        if nxt is None:
                            break
                        quote_conn.write_frame(nxt)
            except Exception as exc:
                if not self._stop_evt.is_set():
                    self._log("pipe quote error (%s), retry in %.1fs" % (exc, backoff))
                    self._stop_evt.wait(backoff)
                    backoff = min(3.0, backoff * 1.5)
            finally:
                with self._pipe_conn_lock:
                    if self._pipe_quote_conn is quote_conn:
                        self._pipe_quote_conn = None
                if quote_conn is not None:
                    try:
                        quote_conn.close()
                    except Exception:
                        pass

    # --- Socket Transport Worker ---

    def _socket_worker(self):
        import socket

        backoff = 0.3
        while not self._stop_evt.is_set():
            sock = None
            try:
                sock = socket.create_connection((self.host, self.port), timeout=3.0)
                self._active_sock = sock
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(0.01)
                backoff = 0.3
                hello = {
                    "type": "hello",
                    "account_id": self.account_id,
                    "py_version": sys.version.split()[0],
                    "pid": os.getpid(),
                    "auth_token": self.auth_token,
                    "started_at": self._started_at,
                    "ts": time.time(),
                }
                sock.sendall((json.dumps(hello, ensure_ascii=False, default=str) + "\n").encode("utf-8"))
                self._log("connected to proxy %s:%d" % (self.host, self.port))

                recv_buf = b""
                last_hb = time.time()
                while not self._stop_evt.is_set():
                    # Flush outgoing responses and real-time events
                    while True:
                        try:
                            out_msg = self._out_q.get_nowait()
                        except queue.Empty:
                            break
                        raw = (json.dumps(out_msg, ensure_ascii=False, default=str) + "\n").encode("utf-8")
                        sock.sendall(raw)

                    # Detect QMT stopping the strategy without calling stop() (main-thread drain stalled)
                    now = time.time()
                    last_drain = getattr(self, "_last_drain_ts", now)
                    if self._drain_seen and now - last_drain > 3.0:
                        self._log("main-thread drain stalled (>3s); stopping bridge worker cleanly")
                        self._stop_evt.set()
                        break

                    # Send periodic heartbeat every 2 seconds
                    if now - last_hb >= 2.0:
                        last_hb = now
                        hb = {"type": "heartbeat", "ts": now, "account_id": self.account_id}
                        sock.sendall((json.dumps(hb) + "\n").encode("utf-8"))

                    try:
                        chunk = sock.recv(65536)
                    except socket.timeout:
                        continue
                    if not chunk:
                        self._log("proxy closed socket; reconnecting")
                        break
                    recv_buf += chunk
                    while b"\n" in recv_buf:
                        line, recv_buf = recv_buf.split(b"\n", 1)
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            msg = json.loads(line.decode("utf-8"))
                        except Exception:
                            continue
                        if msg.get("type") == "req":
                            try:
                                self._req_q.put(msg, timeout=1.0)
                            except queue.Full:
                                self._enqueue_out(
                                    {
                                        "type": "resp",
                                        "id": str(msg.get("id") or ""),
                                        "ok": False,
                                        "error": "QMT bridge request queue full",
                                        "error_code": "QUEUE_FULL",
                                    }
                                )
            except Exception as exc:
                if not self._stop_evt.is_set():
                    self._log("socket error (%s), retry in %.1fs" % (exc, backoff))
                    self._stop_evt.wait(backoff)
                    backoff = min(3.0, backoff * 1.5)
            finally:
                if self._active_sock is sock:
                    self._active_sock = None
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass

    # --- File Transport Helpers ---

    def _write_file_heartbeat(self, force=False):
        now = time.time()
        if not force and (now - self._last_hb_ts) < 1.0:
            return
        self._last_hb_ts = now
        try:
            _atomic_write_json(
                os.path.join(self.io_dir, "heartbeat.json"),
                {
                    "ts": now,
                    "pid": os.getpid(),
                    "account_id": self.account_id,
                    "py_version": sys.version.split()[0],
                },
            )
        except Exception as exc:
            self._log("file heartbeat error: %s" % exc)

    def _drain_file_transport(self, ContextInfo):
        req_dir = os.path.join(self.io_dir, "req")
        resp_dir = os.path.join(self.io_dir, "resp")
        events_dir = os.path.join(self.io_dir, "events")
        try:
            if os.path.isdir(req_dir):
                for fname in sorted(os.listdir(req_dir)):
                    if not fname.endswith(".json") or fname in self._file_seen:
                        continue
                    fpath = os.path.join(req_dir, fname)
                    try:
                        with open(fpath, "r", encoding="utf-8") as handle:
                            req = json.load(handle)
                    except Exception:
                        continue
                    self._file_seen.add(fname)
                    if len(self._file_seen) > 4096:
                        self._file_seen.clear()
                    resp = self._dispatch_one(req, ContextInfo)
                    req_id = str(req.get("id") or fname[:-5])
                    _atomic_write_json(os.path.join(resp_dir, "%s.json" % req_id), resp)
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
        except Exception as exc:
            self._log("file req drain error: %s" % exc)

        # Flush pending events to daily JSONL
        pending_events = []
        while True:
            try:
                item = self._out_q.get_nowait()
                if item.get("type") == "event":
                    pending_events.append(item)
            except queue.Empty:
                break
        if pending_events:
            ev_path = os.path.join(events_dir, "events_%s.jsonl" % time.strftime("%Y%m%d"))
            try:
                with open(ev_path, "a", encoding="utf-8") as handle:
                    for ev in pending_events:
                        handle.write(json.dumps(ev, ensure_ascii=False, default=str) + "\n")
                    handle.flush()
            except Exception as exc:
                self._log("file events write error: %s" % exc)

        self._write_file_heartbeat(force=False)


# --- MODULE_ENTRYPOINT_MARKER ---
BRIDGE = QmtEmbeddedBridge()


def init(ContextInfo, strategy_globals, config=None):
    BRIDGE.start(ContextInfo, strategy_globals, config=config)


def after_init(ContextInfo):
    BRIDGE.after_init(ContextInfo)


def stop(ContextInfo=None):
    BRIDGE.stop(ContextInfo)


def on_bridge_timer(ContextInfo):
    BRIDGE.drain(ContextInfo)


def handlebar(ContextInfo):
    BRIDGE.drain(ContextInfo)


def account_callback(ContextInfo, accountInfo):
    BRIDGE.on_account_callback(accountInfo)


def order_callback(ContextInfo, orderInfo):
    BRIDGE.on_order_callback(orderInfo)


def deal_callback(ContextInfo, dealInfo):
    BRIDGE.on_deal_callback(dealInfo)


def position_callback(ContextInfo, positionInfo):
    BRIDGE.on_position_callback(positionInfo)


def orderError_callback(ContextInfo, orderArgs, errMsg):
    BRIDGE.on_order_error_callback(orderArgs, errMsg)


def cancelError_callback(ContextInfo, cancelArgs, errMsg):
    BRIDGE.on_cancel_error_callback(cancelArgs, errMsg)
