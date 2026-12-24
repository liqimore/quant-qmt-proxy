# QMT Normal-Mode Embedded Bridge (`qmt_bridge`)

Used when MiniQMT (`独立交易` / `m_nLoginMiniQmt=1`) is unavailable and QMT runs in normal mode (`XtItClient.exe`).

## Transports

- **`pipe` (`backend: "embedded_pipe"`, recommended on Windows)**: Pure-stdlib `ctypes`/`kernel32` Windows Named Pipe (`\\.\pipe\quant_qmt_proxy`) with 8-byte length-prefixed framing and dedicated unidirectional channels (`qmt_rx`, `qmt_tx`, `qmt_quote`) so real-time quote pushes never block order/cancel responses or trade callbacks. Zero TCP ports, zero file I/O, zero `pywin32` dependency.
- **`socket` (`backend: "embedded_socket"`)**: Reverse TCP NDJSON connection over `127.0.0.1:18600`.
- **`file` (`backend: "embedded_file"`)**: Local atomic JSON file queue under `C:\qmt_bridge_io`.

## Setup (One-Time)

1. **Choose either single-file Lite mode (recommended) or thin stub mode**:
   - **Single-file Lite mode (`qmt_bridge_lite.py`, zero external imports)**:
     - Generate or use the bundled `qmt_bridge/qmt_bridge_lite.py` (optionally regenerate with `python scripts/build_qmt_bridge_lite.py --account-id YOUR_ACCOUNT_ID`).
     - Inside QMT, click `+新建策略 -> Python策略` (leave `原生python` unchecked), name it `QmtProxyBridge`, paste `qmt_bridge_lite.py`, set `BRIDGE_CONFIG["account_id"]`, click `保存` + `编译`.
   - **Thin stub mode (`qmt_entry_stub.py`)**:
     - Paste `qmt_entry_stub.py`, point `BRIDGE_DIR` to `<repo>\qmt_bridge`, set `account_id`, click `保存` + `编译`.
   - *(Note: For `socket` transport on fresh QMT installs, download QMT's official `py36` library pack via `系统设置 -> 模型设置 -> Python库下载` so `_socket.pyd` is present; `pipe` transport uses only built-in `ctypes` + `kernel32`.)*
2. **Register in `模型交易` for persistent auto-run**:
   - Go to `模型交易 -> 新建策略交易`.
   - Select `QmtProxyBridge`, `股票账号`, your `资金账号`.
   - Check `终端启动后自动运行` (delay `5` seconds).
   - Switch mode to `模拟` (or `实盘` when ready) and click `▶`.
3. **Configure `quant-qmt-proxy`** (`config.local.yml`):
   ```yaml
   xtquant:
     backend: "embedded_pipe"   # or "embedded_socket", "embedded_file", or "xtquant" for MiniQMT
     bridge:
       pipe_name: "\\\\.\\pipe\\quant_qmt_proxy"
       quote_pipe_enabled: true
       auth_token: ""
     trading:
       accounts:
         - name: "sim_default"
           account_id: "YOUR_ACCOUNT_ID"
           account_type: "STOCK"
           account_kind: "simulated"
           allowed_modes: ["dev"]
           enabled: true
   ```
4. Start `quant-qmt-proxy` with `APP_MODE=dev` (or `prod`). When MiniQMT becomes available later, switch `xtquant.backend` back to `"xtquant"` with zero strategy-side changes.

## Notes

- L2 tick-by-tick order/transaction RPCs (`GetL2Quote`, `GetL2Order`, `GetL2Transaction`) are not exposed by QMT normal mode's `ContextInfo` and return `FEATURE_NOT_SUPPORTED` in embedded modes.
- Keep `qmt_bridge_lite.py` strictly stdlib-only and free of process injection or hooks.
