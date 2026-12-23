# QMT Normal-Mode Embedded Bridge (`qmt_bridge`)

Used when MiniQMT (`独立交易` / `m_nLoginMiniQmt=1`) is unavailable and QMT runs in normal mode (`XtItClient.exe`).

## Setup (One-Time)

1. **Download QMT's official Python 3.6 library pack** inside QMT:
   `系统设置 -> 模型设置 -> Python库版本: py36 -> Python库下载`
   (required once on fresh QMT installs so `_socket.pyd` is present).
2. **Create thin entry strategy inside QMT**:
   - Click `+新建策略 -> Python策略` (leave `原生python` unchecked).
   - Name it `QmtProxyBridge`, paste the contents of `qmt_entry_stub.py`, adjust `account_id`, click `保存` + `编译`.
3. **Register in `模型交易` for persistent auto-run**:
   - Go to `模型交易 -> 新建策略交易`.
   - Select `QmtProxyBridge`, `股票账号`, your `资金账号`.
   - Optionally check `终端启动后自动运行` (delay `5` seconds).
   - Switch mode to `模拟` (or `实盘` when ready) and click `▶`.
4. **Configure `quant-qmt-proxy`** (`config.local.yml`):
   ```yaml
   xtquant:
     backend: "embedded_socket"   # or "embedded_file", or "xtquant" for MiniQMT
     bridge:
       host: "127.0.0.1"
       port: 18600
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
5. Start `quant-qmt-proxy` with `APP_MODE=dev` (or `prod`). When MiniQMT becomes available later, switch `xtquant.backend` back to `"xtquant"` with zero strategy-side changes.

## Prerequisites & Broker Permissions

- `embedded_socket` requires the broker account to permit Python loopback TCP networking inside QMT (if QMT enforces network restriction, its background monitor may stop strategies holding open sockets).
- `embedded_file` requires the broker account to permit Python file I/O (`open()` read/write) inside QMT.
- L2 tick-by-tick order/transaction RPCs (`GetL2Quote`, `GetL2Order`, `GetL2Transaction`) are not exposed by QMT normal mode's `ContextInfo` and return `FEATURE_NOT_SUPPORTED` in embedded modes.
