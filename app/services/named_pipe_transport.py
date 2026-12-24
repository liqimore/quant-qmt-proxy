"""Pure-stdlib Windows Named Pipe framing transport (ctypes -> kernel32).

Uses 8-byte big-endian unsigned length prefix (``!Q``) + UTF-8 JSON frames.
On Windows, relies strictly on ``ctypes.WinDLL("kernel32", use_last_error=True)``
with zero third-party dependencies (no pywin32 required).

Because synchronous Win32 Named Pipe handles serialize ReadFile/WriteFile on the
same HANDLE, the bridge protocol uses dedicated unidirectional handles per role
after the initial client->server ``hello`` frame:
  - ``qmt_rx``: proxy writes requests -> QMT reads requests
  - ``qmt_tx``: QMT writes responses/trade events/heartbeats -> proxy reads
  - ``qmt_quote``: QMT writes real-time quote push events -> proxy reads
"""

from __future__ import annotations

import ctypes
import os
import struct
import threading
import time
from typing import Protocol

DEFAULT_PIPE_NAME = r"\\.\pipe\quant_qmt_proxy"
DEFAULT_BUFFER_SIZE = 65536
DEFAULT_MAX_FRAME_BYTES = 128 * 1024 * 1024

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_TYPE_BYTE = 0x00000000
PIPE_READMODE_BYTE = 0x00000000
PIPE_WAIT = 0x00000000
PIPE_UNLIMITED_INSTANCES = 255

ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5
ERROR_BROKEN_PIPE = 109
ERROR_PIPE_BUSY = 231
ERROR_NO_DATA = 232
ERROR_PIPE_NOT_CONNECTED = 233
ERROR_PIPE_CONNECTED = 535
ERROR_OPERATION_ABORTED = 995


def is_windows() -> bool:
    return os.name == "nt"


def normalize_pipe_name(pipe_name: str | None = None) -> str:
    raw = str(pipe_name or DEFAULT_PIPE_NAME).strip()
    if not raw:
        return DEFAULT_PIPE_NAME
    if raw.lower().startswith("\\\\.\\pipe\\"):
        return raw
    return r"\\.\pipe\%s" % raw.strip("\\/")


class FrameConnection(Protocol):
    """Minimal frame-oriented connection contract shared by Win32 pipes and test doubles."""

    def read_frame(self) -> str | None: ...

    def write_frame(self, payload: str | bytes) -> None: ...

    def close(self) -> None: ...


class _Kernel32:
    def __init__(self) -> None:
        if not is_windows():
            raise OSError("Windows Named Pipe transport requires Windows (os.name == 'nt')")
        from ctypes import wintypes

        self.dll = ctypes.WinDLL("kernel32", use_last_error=True)
        self.INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        self.dll.CreateNamedPipeW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
        ]
        self.dll.CreateNamedPipeW.restype = wintypes.HANDLE

        self.dll.ConnectNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        self.dll.ConnectNamedPipe.restype = wintypes.BOOL

        self.dll.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        self.dll.DisconnectNamedPipe.restype = wintypes.BOOL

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

        self.dll.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        self.dll.FlushFileBuffers.restype = wintypes.BOOL

        self.dll.CloseHandle.argtypes = [wintypes.HANDLE]
        self.dll.CloseHandle.restype = wintypes.BOOL

        self.cancel_io_ex = getattr(self.dll, "CancelIoEx", None)
        if self.cancel_io_ex is not None:
            self.cancel_io_ex.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
            self.cancel_io_ex.restype = wintypes.BOOL

    def last_error(self) -> int:
        return int(ctypes.get_last_error())

    def invalid_handle(self, handle: object) -> bool:
        return handle in (None, 0, self.INVALID_HANDLE_VALUE)

    def raise_last_error(self, message: str) -> None:
        err = self.last_error()
        raise OSError(err, f"{message} failed with winerror={err}")


_kernel32_instance: _Kernel32 | None = None
_kernel32_lock = threading.Lock()


def get_kernel32() -> _Kernel32:
    global _kernel32_instance
    with _kernel32_lock:
        if _kernel32_instance is None:
            _kernel32_instance = _Kernel32()
        return _kernel32_instance


class WinNamedPipeConnection:
    """Length-prefixed (8-byte big-endian ``!Q``) framing over a Win32 Named Pipe handle."""

    def __init__(
        self,
        handle: int,
        name: str = "",
        *,
        owner_server_side: bool = False,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ) -> None:
        self.handle = handle
        self.name = name
        self.owner_server_side = bool(owner_server_side)
        self.max_frame_bytes = max(1024, int(max_frame_bytes))
        self._write_lock = threading.RLock()
        self._close_lock = threading.Lock()
        self.closed = False

    def read_frame(self) -> str | None:
        header = self._read_exact(8)
        if header is None:
            return None
        size = struct.unpack("!Q", header)[0]
        if size > self.max_frame_bytes:
            raise ValueError(f"named pipe frame too large: {size} > {self.max_frame_bytes}")
        if size == 0:
            return ""
        data = self._read_exact(size)
        if data is None:
            return None
        return data.decode("utf-8", errors="replace")

    def write_frame(self, payload: str | bytes) -> None:
        data = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        if len(data) > self.max_frame_bytes:
            raise ValueError(f"named pipe outbound frame too large: {len(data)} > {self.max_frame_bytes}")
        frame = struct.pack("!Q", len(data)) + data
        self._write_all(frame)

    def close(self) -> None:
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
            handle = self.handle
        k32 = get_kernel32()
        try:
            if k32.cancel_io_ex is not None:
                try:
                    k32.cancel_io_ex(handle, None)
                except Exception:
                    pass
            if self.owner_server_side:
                try:
                    k32.dll.DisconnectNamedPipe(handle)
                except Exception:
                    pass
        finally:
            try:
                k32.dll.CloseHandle(handle)
            except Exception:
                pass

    def _read_exact(self, size: int) -> bytes | None:
        from ctypes import wintypes

        chunks: list[bytes] = []
        remaining = int(size)
        k32 = get_kernel32()
        while remaining > 0:
            if self.closed:
                return None
            chunk_size = min(remaining, DEFAULT_BUFFER_SIZE)
            buf = ctypes.create_string_buffer(chunk_size)
            read = wintypes.DWORD(0)
            ok = k32.dll.ReadFile(self.handle, buf, chunk_size, ctypes.byref(read), None)
            if not ok:
                err = k32.last_error()
                if err in (
                    ERROR_BROKEN_PIPE,
                    ERROR_NO_DATA,
                    ERROR_PIPE_NOT_CONNECTED,
                    ERROR_OPERATION_ABORTED,
                ):
                    return None
                raise OSError(err, f"ReadFile failed with winerror={err}")
            if read.value == 0:
                return None
            chunks.append(buf.raw[: read.value])
            remaining -= read.value
        return b"".join(chunks)

    def _write_all(self, data: bytes) -> None:
        from ctypes import wintypes

        offset = 0
        total = len(data)
        k32 = get_kernel32()
        with self._write_lock:
            while offset < total:
                if self.closed:
                    raise OSError(ERROR_PIPE_NOT_CONNECTED, "named pipe is closed")
                chunk = data[offset : offset + DEFAULT_BUFFER_SIZE]
                buf = ctypes.create_string_buffer(chunk)
                written = wintypes.DWORD(0)
                ok = k32.dll.WriteFile(self.handle, buf, len(chunk), ctypes.byref(written), None)
                if not ok:
                    err = k32.last_error()
                    raise OSError(err, f"WriteFile failed with winerror={err}")
                if written.value <= 0:
                    raise OSError("WriteFile wrote zero bytes")
                offset += written.value


def create_named_pipe_instance(
    pipe_name: str | None = None,
    *,
    in_buffer_size: int = DEFAULT_BUFFER_SIZE,
    out_buffer_size: int = DEFAULT_BUFFER_SIZE,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> WinNamedPipeConnection:
    normalized = normalize_pipe_name(pipe_name)
    k32 = get_kernel32()
    handle = k32.dll.CreateNamedPipeW(
        normalized,
        PIPE_ACCESS_DUPLEX,
        PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
        PIPE_UNLIMITED_INSTANCES,
        int(out_buffer_size),
        int(in_buffer_size),
        0,
        None,
    )
    if k32.invalid_handle(handle):
        k32.raise_last_error(f"CreateNamedPipeW({normalized})")
    return WinNamedPipeConnection(
        handle,
        normalized,
        owner_server_side=True,
        max_frame_bytes=max_frame_bytes,
    )


def wait_for_named_pipe_client(connection: WinNamedPipeConnection) -> bool:
    k32 = get_kernel32()
    ok = k32.dll.ConnectNamedPipe(connection.handle, None)
    if ok:
        return True
    err = k32.last_error()
    if err == ERROR_PIPE_CONNECTED:
        return True
    if err in (ERROR_OPERATION_ABORTED, ERROR_NO_DATA, ERROR_PIPE_NOT_CONNECTED, ERROR_BROKEN_PIPE):
        return False
    raise OSError(err, f"ConnectNamedPipe failed with winerror={err}")


def connect_named_pipe(
    pipe_name: str | None = None,
    *,
    timeout_ms: int = 3000,
    stop_event: threading.Event | None = None,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> WinNamedPipeConnection:
    normalized = normalize_pipe_name(pipe_name)
    k32 = get_kernel32()
    deadline = time.monotonic() + max(float(timeout_ms), 1.0) / 1000.0
    last_error = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            raise ConnectionAbortedError("named pipe connection cancelled")
        handle = k32.dll.CreateFileW(
            normalized,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if not k32.invalid_handle(handle):
            conn = WinNamedPipeConnection(
                handle,
                normalized,
                owner_server_side=False,
                max_frame_bytes=max_frame_bytes,
            )
            if stop_event is not None and stop_event.is_set():
                conn.close()
                raise ConnectionAbortedError("named pipe connection cancelled")
            return conn
        last_error = k32.last_error()
        if last_error == ERROR_PIPE_BUSY:
            wait_ms = min(50 if stop_event is not None else 250, max(1, int((deadline - time.monotonic()) * 1000)))
            k32.dll.WaitNamedPipeW(normalized, wait_ms)
        elif stop_event is not None:
            stop_event.wait(0.05)
        else:
            time.sleep(0.05)
        if stop_event is not None and stop_event.is_set():
            raise ConnectionAbortedError("named pipe connection cancelled")
        if time.monotonic() >= deadline:
            raise OSError(last_error, f"connect named pipe timeout pipe={normalized} winerror={last_error}")


class WinNamedPipeAcceptor:
    """Server-side Win32 Named Pipe listener producing connected WinNamedPipeConnection instances."""

    def __init__(
        self,
        pipe_name: str,
        *,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ) -> None:
        self.pipe_name = normalize_pipe_name(pipe_name)
        self.max_frame_bytes = max_frame_bytes
        self._lock = threading.Lock()
        self._closed = False
        self._pending_conn: WinNamedPipeConnection | None = None

    def accept(self) -> FrameConnection | None:
        with self._lock:
            if self._closed:
                return None
        conn = create_named_pipe_instance(self.pipe_name, max_frame_bytes=self.max_frame_bytes)
        with self._lock:
            if self._closed:
                conn.close()
                return None
            self._pending_conn = conn
        try:
            connected = wait_for_named_pipe_client(conn)
        except OSError:
            conn.close()
            with self._lock:
                if self._pending_conn is conn:
                    self._pending_conn = None
                if self._closed:
                    return None
            raise
        with self._lock:
            if self._pending_conn is conn:
                self._pending_conn = None
            if self._closed or not connected:
                conn.close()
                return None
        return conn

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pending = self._pending_conn
            self._pending_conn = None
        if pending is not None:
            pending.close()
            # Best-effort wake up blocking ConnectNamedPipe in case CancelIoEx is not supported
            try:
                k32 = get_kernel32()
                wake_handle = k32.dll.CreateFileW(
                    self.pipe_name,
                    GENERIC_READ | GENERIC_WRITE,
                    0,
                    None,
                    OPEN_EXISTING,
                    0,
                    None,
                )
                if not k32.invalid_handle(wake_handle):
                    k32.dll.CloseHandle(wake_handle)
            except Exception:
                pass
