# xtquant-proxy

> **致谢与思路来源**：本项目完整版 QMT 的 **`embedded_pipe`（纯标准库 `ctypes` Windows Named Pipe 命名管道通信、控制/行情多通道分离与单文件自包含 Lite 桥接入口）** 架构思路借鉴自开源项目 **[CFQuant](https://cfquant.org/)**（GitHub 仓库：[https://github.com/95ge/cfquant](https://github.com/95ge/cfquant)），特此致谢！本仓库在此思路基础上实现了轻量、纯标准库、零进程注入的跨平台 gRPC / REST / WebSocket 量化代理层。

> **开发状态**: `v0.1.0` 迭代中 | 已同时兼容 **MiniQMT（极简模式）** 与 **完整版 QMT（普通模式）** —— 即使券商未开通 MiniQMT 权限，也可通过 `embedded_pipe` / `embedded_socket` / `embedded_file` 内置桥接完成行情查询、实时订阅与真实下单/撤单；对外统一提供 gRPC / REST / WebSocket 及 `mock / dev / prod` 三环境能力

> **推荐使用 AI 助手部署本项目**：建议直接使用 Claude Code / Codex / Cursor / Antigravity 等 AI 编程工具拉取并部署，只需发送下面这一句话即可：
>
> ```text
> 请阅读本仓库的 README.md 和 qmt_bridge/README.md，帮我在当前 Windows 环境配置并启动 quant-qmt-proxy（无 MiniQMT 权限时优先用 embedded_pipe + qmt_bridge_lite.py），并验证 /health/ 与只读行情、资金查询连通。
> ```

<div align="center">

基于 FastAPI、gRPC 和 WebSocket 的 QMT / xtquant 跨平台量化代理服务  
**支持 MiniQMT 与完整版 QMT 多后端无缝切换，策略端（Linux / macOS / Go / Python / AI Agent）零改动接入**

[![Python](https://img.shields.io/badge/Python-3.10--3.13-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-green.svg)](https://fastapi.tiangolo.com/)
[![gRPC](https://img.shields.io/badge/gRPC-1.76+-orange.svg)](https://grpc.io/)
[![QMT](https://img.shields.io/badge/QMT-MiniQMT%20%26%20%E5%AE%8C%E6%95%B4%E7%89%88%20QMT-blueviolet.svg)](#完整版-qmt-接入无需-miniqmt-权限)
[![Tests](https://img.shields.io/badge/Tests-145%20passed-brightgreen.svg)](#测试)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[核心特性](#核心特性) | [架构与后端对比](#架构与后端对比) | [近期测试与展示](#近期测试与展示) | [快速开始](#快速开始) | [完整版 QMT 接入](#完整版-qmt-接入无需-miniqmt-权限) | [环境配置](#环境配置) | [接口概览](#接口概览) | [测试](#测试)

</div>

## 核心特性

- **多后端无缝切换（无 MiniQMT 权限也能用）**：同时支持原生 **MiniQMT（`xtquant`）** 与 **完整版 QMT（`embedded_pipe` / `embedded_socket` / `embedded_file`）**；未开通 MiniQMT 白名单时，推荐直接使用 **`embedded_pipe`**（纯标准库 `ctypes`/`kernel32` Windows Named Pipe，零 `pywin32`、零 TCP 端口、零文件 I/O、零进程注入），后续开通 MiniQMT 后只需修改一行配置切回 `xtquant`，**策略端零改动**
- **控制与行情通道分离**：`embedded_pipe` 采用三根单向命名管道（`qmt_rx` 请求下行、`qmt_tx` 响应与交易回报上行、`qmt_quote` 独立行情推送上行）+ 有界背压队列，避免实时行情高峰阻塞下单与撤单回执；支持 Proxy 重启后 QMT 端秒级自动重连
- **单文件自包含 Lite 部署**：提供 [scripts/build_qmt_bridge_lite.py](scripts/build_qmt_bridge_lite.py) 一键生成单文件自包含脚本 [qmt_bridge/qmt_bridge_lite.py](qmt_bridge/qmt_bridge_lite.py)（纯 Python 3.6.8+ 标准库、纯 ASCII 兼容 GBK/UTF-8），不依赖外部 `sys.path` 导入即可直接粘贴进 QMT 策略编辑器
- **跨平台解耦部署**：代理运行在 Windows（贴近 QMT 客户端），策略服务可部署在任意 Linux / macOS / Docker 环境，不限语言（Python / Go / Rust / Node.js / 大模型 Agent），统一通过 **gRPC、REST、WebSocket** 接入
- **三环境安全隔离**：内置 `mock / dev / prod` 三环境与账号白名单校验，`prod` 模式默认禁止真实下单（需显式开启 `enable_prod_orders: true`）
- **完整交易与行情能力**：覆盖账户会话、资金、持仓、委托、成交、下单、撤单、两阶段实时交易事件流，以及历史 K 线、历史 tick、五档全推快照、财务数据、合约详情、交易日历、指数权重、板块列表与实时行情订阅
- **完备的自动化测试基座**：内置 **145** 项单元测试与协议回归测试（覆盖 100% REST / gRPC / WebSocket 路由、真实 Win32 `kernel32` 命名管道及三传输内置桥接端到端链路），未接入真实 QMT 前即可完成绝大多数验证

## 架构与后端对比

```mermaid
flowchart LR
    Client["外部策略端 (Linux / macOS / Go / Python / LLM)"]
    Proxy["xtquant-proxy (Windows: gRPC :50051 / REST & WS :8000)"]
    Mini["原生 MiniQMT (backend: xtquant)"]
    FullPipe["完整版 QMT + qmt_bridge (backend: embedded_pipe)"]
    FullSock["完整版 QMT + qmt_bridge (backend: embedded_socket)"]
    FullFile["完整版 QMT + qmt_bridge (backend: embedded_file)"]
    Broker["券商柜台与行情源"]

    Client -->|"gRPC / REST / WebSocket"| Proxy
    Proxy -->|"RPC 直连"| Mini
    Proxy -->|"Windows Named Pipe (qmt_rx / qmt_tx / qmt_quote)"| FullPipe
    Proxy -->|"本机回环 TCP (127.0.0.1)"| FullSock
    Proxy -->|"本机原子文件队列 (零网络)"| FullFile
    Mini --> Broker
    FullPipe --> Broker
    FullSock --> Broker
    FullFile --> Broker
```

| 后端 (`xtquant.backend`) | 对应客户端 | 是否需要 MiniQMT 权限 | 通信方式 | 能力范围 | 适用场景 |
| --- | --- | :---: | --- | --- | --- |
| `xtquant`（默认） | MiniQMT 极简模式 | 需要 | 原生 `xtquant` RPC | 全量交易 + 全量行情（含 L2，需券商开通） | 已开通 MiniQMT 权限的账号 |
| `embedded_pipe`（无 MiniQMT 首选） | 完整版 QMT 普通模式 | **不需要** | 纯标准库 `ctypes`/`kernel32` Windows Named Pipe（`qmt_rx`/`qmt_tx`/`qmt_quote` 三通道隔离，8 字节定长帧，零 TCP 端口、零文件 I/O） | 全量交易下单/撤单/回调 + L1 五档/K线/实时订阅（不含 L2 逐笔） | 无 MiniQMT 权限时的默认推荐方案；支持单文件自包含 `qmt_bridge_lite.py` |
| `embedded_socket` | 完整版 QMT 普通模式 | **不需要** | QMT 内置脚本反连本机 `127.0.0.1`（NDJSON） | 同 `embedded_pipe` | 允许内置 Python 回环 TCP 的环境 |
| `embedded_file` | 完整版 QMT 普通模式 | **不需要** | 本机原子文件队列（`.tmp` + `replace`） | 同 `embedded_pipe` | 允许本地文件读写的无网环境 |

> **说明**：`embedded_pipe` 借鉴自 [CFQuant](https://github.com/95ge/cfquant) 的命名管道桥接思路，仅使用 Windows 标准 `kernel32` 本地 IPC，**不包含任何进程注入、Hook 或自动登录改造**；L2 逐笔接口仅原生 MiniQMT 支持，在内置桥接模式下统一返回 `FEATURE_NOT_SUPPORTED`。

## 近期测试与展示

- **完整版 QMT 模拟端（`embedded_pipe`，国金模拟 QMT `2.1.36.0` 实测）**：
  - 全链路 gRPC `:50051` + REST `:8000` 联调通过：`GetFullTickSnapshot` ~`55ms`、`GetKlineHistory` ~`42ms`、`GetInstrumentDetail` ~`42ms`、`GetTradingCalendar` ~`55ms`、`GetStockAsset` ~`40ms`
  - 实时行情流 `StreamQuote` 经独立 `qmt_quote` 管道推送（首包 ~`77ms`），与交易通道完全隔离
  - 实盘模拟下单（`000001.SZ` / `002312.SZ` / `159740.SZ` 共 3 笔）全部即时成交（~`120–168ms` 返回真实柜台合同号），撤单 ~`40ms`，`StreamTradingEvents` 完整收到委托/成交/资金变动主推，且 Proxy 重启后 QMT 端 < 1 秒自动重连
- **MiniQMT 模拟端（`xtquant`）**：已通过全量接口用例验证
- **自动化回归测试**：Windows 实机 **145 项单元测试全部通过**（含真实 Win32 `kernel32` Named Pipe 端到端测试、16 项代理层 Bug 修复回归及三传输桥接下单/撤单/两阶段回调/拒单链路）

### 界面与实测截图

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/qmt-pipe-positions.png" alt="完整版 QMT embedded_pipe 实测持仓与策略运行状态" />
      <br />
      <sub><b>图 1：完整版 QMT（<code>embedded_pipe</code>）实测持仓与 <code>QmtProxyBridge</code> 运行状态</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/qmt-pipe-trades.png" alt="完整版 QMT embedded_pipe 实测成交记录" />
      <br />
      <sub><b>图 2：完整版 QMT（<code>embedded_pipe</code>）实测 3 笔成交记录（账号已脱敏）</b></sub>
    </td>
  </tr>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/swagger-ui.png" alt="Swagger UI 接口文档" />
      <br />
      <sub><b>图 3：Swagger UI 接口总览（REST / Data / Trading / Health）</b></sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/qmt-py36-setup.png" alt="QMT 下载 py36 Python 库" />
      <br />
      <sub><b>图 4：完整版 QMT 官方 py36 扩展库配置参考</b></sub>
    </td>
  </tr>
</table>

## 快速开始

### 1. 环境要求

- Windows
- Python `3.10 - 3.13`
- `mock` 模式不需要 QMT
- `dev / prod` 模式支持以下任一客户端：
  - 本机已登录的 **MiniQMT**（极简模式，使用 `backend: "xtquant"`）
  - 本机已登录的 **完整版 QMT**（普通模式，无需 MiniQMT 权限，推荐 `backend: "embedded_pipe"`，也支持 `"embedded_socket"` / `"embedded_file"`）

### 2. 安装依赖

```cmd
python -m venv .venv
.venv\Scripts\activate.bat
pip install -r requirements.txt
pip install pytest pytest-asyncio
```

如果 `python` 命令不可用，可以改用：

```cmd
py -3.13 -m venv .venv
.venv\Scripts\activate.bat
pip install -r requirements.txt
pip install pytest pytest-asyncio
```

### 3. 启动本地 mock

```cmd
set APP_MODE=mock
set APP_SERVERS=all
python run.py
```

也可以使用启动脚本：

```cmd
python start.py --mode mock --servers all
```

### 4. 访问接口

- REST API: `http://localhost:8000`
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`
- 健康与桥接状态: `http://localhost:8000/health/`
- gRPC: `localhost:50051`

### 5. 运行本地 mock 测试

```cmd
python -m pytest tests\unit -q --xt-mode=mock
```

## 完整版 QMT 接入（无需 MiniQMT 权限）

如果你的券商账号尚未开通 MiniQMT（独立交易）权限，推荐按以下 3 步使用 **`embedded_pipe`** 模式接入仓库内置的 [qmt_bridge](qmt_bridge/README.md)（思路借鉴自 [CFQuant](https://github.com/95ge/cfquant)）：

1. **在 QMT「模型研究」中新建桥接策略**（两种方式二选一）：
   - **方式 A（推荐，单文件自包含 Lite 模式，零外部导入）**：  
     点击 `+新建策略 -> Python策略`（不要勾选 `原生python`），命名为 `QmtProxyBridge`，直接粘贴 [qmt_bridge/qmt_bridge_lite.py](qmt_bridge/qmt_bridge_lite.py) 的内容，将 `BRIDGE_CONFIG["account_id"]` 改为你的资金账号，点击 `保存` 并 `编译`。  
     （如需按自定义参数重新打包单文件，可运行：`python scripts/build_qmt_bridge_lite.py --account-id 你的账号`）
   - **方式 B（薄壳入口，便于随仓库升级）**：  
     粘贴 [qmt_bridge/qmt_entry_stub.py](qmt_bridge/qmt_entry_stub.py)，修改其中的仓库 `BRIDGE_DIR` 路径与 `account_id`，保存并编译；后续只需更新仓库中的 `qmt_bridge/qmt_bridge.py`（或通过 `qmt_bridge/qmt_bridge_local_config.py` 覆盖传输参数），无需反复修改 QMT 界面内的代码。
   - *(注：仅在使用 `embedded_socket` 且全新安装 QMT 时，需在 `系统设置 -> 模型设置 -> Python库版本: py36 -> Python库下载` 补齐 `_socket.pyd`；`embedded_pipe` 仅用内置 `ctypes`，开箱即用。)*
2. **在 QMT「模型交易」中绑定并启动策略**（见上方图 1）：  
   进入 `模型交易 -> 新建策略交易`，绑定 `QmtProxyBridge` 与你的资金账号，建议勾选 `终端启动后自动运行`，点击 `▶` 启动即可看到绿色 `运行中`。
3. **在 `config.local.yml` 中启用 `embedded_pipe` 后端并启动代理**：

```yaml
xtquant:
  backend: "embedded_pipe"     # 推荐；也可切为 "embedded_socket" / "embedded_file"，开通 MiniQMT 后改回 "xtquant"
  bridge:
    pipe_name: "\\\\.\\pipe\\quant_qmt_proxy"
    quote_pipe_enabled: true   # 启用独立行情上行管道，避免行情阻塞下单与撤单
    auth_token: ""             # 可选，与 QMT 侧 BRIDGE_CONFIG 保持一致
  trading:
    enable_prod_orders: false
    accounts:
      - name: "sim-dev"
        account_id: "你的模拟账号"
        account_type: "STOCK"
        account_kind: "simulated"
        allowed_modes: ["dev"]
        enabled: true
```

启动后访问 `GET http://localhost:8000/health/`，看到 `bridge.connected: true` 且 `bridge.quote_pipe_connected: true` 即表示完整版 QMT 命名管道桥接已就绪；更完整的参数与排错说明见 [qmt_bridge/README.md](qmt_bridge/README.md)。

## 环境配置

配置文件按用途分为三类：

- `config.yml`：仓库默认配置
- `config.local.yml`：本机运行时覆盖配置（已被 `.gitignore` 忽略）
- `config.test.local.yml`：本机真实环境测试覆盖配置（已被 `.gitignore` 忽略）

通常建议：

- `mock`：直接通过环境变量启动
- `dev / prod` 运行：使用 `config.local.yml`
- `dev / prod` pytest：使用 `config.test.local.yml`
- 仓库默认 `config.yml` 不预置本机 QMT 路径与账号，请在本地覆盖配置中填写

### mock 配置

本地 mock 不需要额外配置文件：

```cmd
set APP_MODE=mock
set APP_SERVERS=all
python run.py
```

只启动 REST / WebSocket：

```cmd
set APP_MODE=mock
set APP_SERVERS=rest
python run.py
```

只启动 gRPC：

```cmd
set APP_MODE=mock
set APP_SERVERS=grpc
python run.py
```

### dev / prod 运行配置

先复制运行时本地配置：

```cmd
copy config.local.example.yml config.local.yml
```

MiniQMT 模式示例（使用完整版 QMT 时只需将 `backend` 改为 `embedded_pipe`、`embedded_socket` 或 `embedded_file`）：

```yaml
xtquant:
  backend: "xtquant"
  qmt_userdata_path: "C:\\path\\to\\your\\QMT\\userdata_mini"
  trading:
    enable_prod_orders: false
    accounts:
      - name: "sim-dev"
        account_id: "你的模拟账号"
        account_type: "STOCK"
        account_kind: "simulated"
        allowed_modes: ["dev"]
        enabled: true

      - name: "prod-main"
        account_id: "你的真实账号"
        account_type: "STOCK"
        account_kind: "real"
        allowed_modes: ["prod"]
        enabled: true
```

说明：

- `qmt_userdata_path` 仅在 `backend: "xtquant"` 时需要，填写用户数据目录而非安装根目录（MiniQMT 通常为 `userdata_mini`）
- `dev` 只能使用 `simulated` 账号；`prod` 只能使用 `real` 账号；未登记账号会在建会话时被拒绝
- 如果要让外部模块在 `prod` 下真实下单，需要显式开启 `xtquant.trading.enable_prod_orders: true`

启动示例：

```cmd
set APP_MODE=dev
set APP_SERVERS=all
python run.py
```

```cmd
set APP_MODE=prod
set APP_SERVERS=all
python run.py
```

### dev / prod 测试配置

如果要跑真实 xtquant 测试，再复制测试专用配置：

```cmd
copy config.test.local.example.yml config.test.local.yml
```

这个文件主要用于配置 `testing.default_account_profile`、`testing.enable_prod_readonly_tests`、`testing.prod_unlock_token`、`testing.qmt_userdata_path` 与 `xtquant.trading.accounts`。

## 运行模式

| 模式 | 后端连接 | 账号要求 | 自动化下单 |
| --- | --- | --- | --- |
| `mock` | 不连接 QMT | 无 | 本地假实现 |
| `dev` | MiniQMT 或完整版 QMT | 显式登记的 `simulated` 账号 | 允许 |
| `prod` | MiniQMT 或完整版 QMT | 显式登记的 `real` 账号 | 测试用例中只读 |

说明：

- `mock` 适合本地开发和默认测试
- `dev` 适合模拟账号联调，支持 `xtquant` 与 `embedded_pipe / embedded_socket / embedded_file`
- `prod` 自动化测试默认只读，用于验证真实账号查询、订阅和拒单行为；真实部署后是否放开下单由 `xtquant.trading.enable_prod_orders` 控制

同时支持三种服务装配方式：

- `APP_SERVERS=all`：同时启动 REST 和 gRPC
- `APP_SERVERS=rest`：只启动 REST / WebSocket
- `APP_SERVERS=grpc`：只启动 gRPC

## 接口概览

所有 REST / gRPC / WebSocket 接口在 **MiniQMT** 与 **完整版 QMT 内置桥接** 下保持完全一致的协议定义（仅标注 `L2` 的 3 个逐笔接口需要原生 MiniQMT + 券商 L2 权限，内置桥接模式下返回 `FEATURE_NOT_SUPPORTED`）。

<details open>
<summary><b>REST 接口（28 个端点）</b></summary>

数据接口：

- `POST /api/v1/data/kline-history`
- `POST /api/v1/data/tick-history`
- `POST /api/v1/data/full-tick`
- `POST /api/v1/data/financial`
- `GET /api/v1/data/instrument/{symbol}`
- `POST /api/v1/data/trading-calendar`
- `POST /api/v1/data/index-weight`
- `GET /api/v1/data/sectors`
- `POST /api/v1/data/l2/quote`（仅原生 MiniQMT）
- `POST /api/v1/data/l2/order`（仅原生 MiniQMT）
- `POST /api/v1/data/l2/transaction`（仅原生 MiniQMT）
- `POST /api/v1/data/subscriptions/quote`
- `POST /api/v1/data/subscriptions/whole-quote`
- `GET /api/v1/data/subscriptions`
- `GET /api/v1/data/subscriptions/{subscription_id}`
- `DELETE /api/v1/data/subscriptions/{subscription_id}`

交易接口：

- `POST /api/v1/trading/sessions`
- `GET /api/v1/trading/sessions/{session_id}`
- `DELETE /api/v1/trading/sessions/{session_id}`
- `GET /api/v1/trading/sessions/{session_id}/asset`
- `GET /api/v1/trading/sessions/{session_id}/positions`
- `GET /api/v1/trading/sessions/{session_id}/orders`
- `GET /api/v1/trading/sessions/{session_id}/trades`
- `POST /api/v1/trading/sessions/{session_id}/orders`
- `POST /api/v1/trading/sessions/{session_id}/cancel`

健康接口：

- `GET /`
- `GET /health/`
- `GET /health/ready`
- `GET /health/live`

</details>

<details>
<summary><b>gRPC 接口（24 个 RPC）与 WebSocket（1 个端点）</b></summary>

数据服务（`DataService`）：

- `GetKlineHistory` / `GetTickHistory` / `GetFullTickSnapshot`
- `GetFinancialData` / `GetInstrumentDetail` / `GetTradingCalendar` / `GetIndexWeight` / `GetSectorList`
- `GetL2Quote` / `GetL2Order` / `GetL2Transaction`（仅原生 MiniQMT）
- `StreamQuote` / `StreamWholeQuote`

交易服务（`TradingService`）：

- `OpenSession` / `CloseSession` / `GetSession`
- `GetStockAsset` / `GetStockPositions` / `GetStockOrders` / `GetStockTrades`
- `SubmitStockOrder` / `CancelStockOrder` / `StreamTradingEvents`

健康服务（`Health`）：

- `Check`

WebSocket：

- `GET /ws/quote/{subscription_id}`

</details>

## 测试

默认测试只跑本地 `mock`（Windows 全量 **145** 项，含真实 Win32 Named Pipe 与三传输内置桥接回归测试）：

```cmd
python -m pytest tests\unit -q --xt-mode=mock
```

按模块运行：

```cmd
python -m pytest tests\unit\test_embedded_bridge.py -q --xt-mode=mock
python -m pytest tests\unit\test_bugfix_regressions.py -q --xt-mode=mock
python -m pytest tests\unit\test_rest_api_interfaces.py -q --xt-mode=mock
python -m pytest tests\unit\test_rest_websocket.py -q --xt-mode=mock
python -m pytest tests\unit\test_grpc_api_interfaces.py -q --xt-mode=mock
python -m pytest tests\unit\test_health_and_auth.py -q --xt-mode=mock
python -m pytest tests\unit\test_trading_service.py -q --xt-mode=mock
```

### dev 测试

```cmd
python -m pytest tests\unit -q --xt-mode=dev --xt-account-profile=sim-dev --xt-enable-live-streams
```

### prod 测试

```cmd
set QMT_TEST_PROD_UNLOCK_TOKEN=your-token
python -m pytest tests\unit -q --xt-mode=prod --xt-account-profile=prod-main --xt-enable-prod-tests
```

说明：

- `prod` pytest 只验证查询、订阅、鉴权和拒单，不会真实下单 / 撤单
- 真实 `prod` 放单请通过外部策略模块或手工联调验证

## 项目结构

```text
quant-qmt-proxy/
├── app/                # FastAPI / gRPC / 网关与多后端桥接服务（含 Win32 Named Pipe）
├── qmt_bridge/         # 完整版 QMT 内置桥接脚本（qmt_bridge.py / qmt_bridge_lite.py / 接入说明）
├── proto/              # protobuf 定义
├── generated/          # protobuf 生成代码
├── tests/              # 单元测试、桥接端到端测试与回归测试
├── docs/images/        # README 演示与实测截图
├── scripts/            # 辅助脚本（proto 生成、单文件 Lite 桥接打包）
├── config.yml          # 默认配置
├── config.local.example.yml
├── config.test.local.example.yml
├── run.py              # 启动入口
└── start.py            # 启动脚本
```

## 文档约定

涉及 xtquant / QMT 的接口签名、生命周期、返回结构和调用方式时，以两类来源为准：

- 官方文档：[start_now](https://dict.thinktrader.net/nativeApi/start_now.html)、[xttrader](https://dict.thinktrader.net/nativeApi/xttrader.html)、[xtdata](https://dict.thinktrader.net/nativeApi/xtdata.html)
- 完整版 QMT 内置策略引擎 API 与 [qmt_bridge/README.md](qmt_bridge/README.md)

## 致谢

- **[CFQuant](https://cfquant.org/)**（[https://github.com/95ge/cfquant](https://github.com/95ge/cfquant)）：本项目完整版 QMT 的 `embedded_pipe`（Windows Named Pipe 命名管道、多通道分离与单文件 Lite 桥接入口）实现思路借鉴自 CFQuant，感谢作者的开源贡献。

## 贡献

欢迎提交 Issue 和 Pull Request。

如果修改了 `proto/*.proto`，请同步执行：

```cmd
python scripts\generate_proto.py --mode generate
```

如果修改了 `qmt_bridge/qmt_bridge.py`，请同步重新生成单文件自包含脚本：

```cmd
python scripts\build_qmt_bridge_lite.py
```

## 许可证

MIT License，详见 [LICENSE](LICENSE)。
