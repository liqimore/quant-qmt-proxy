"""Unit & end-to-end tests for QMT normal-mode embedded bridge (socket & file transports)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import queue
import socket
import struct
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from app.config import (
    AccountKind,
    Settings,
    XTQuantBackend,
    XTQuantMode,
    XTQuantTradingAccountConfig,
    load_config,
)
from app.services.contracts import (
    CancelStockOrderCommand,
    KlineHistoryQuery,
    L2Query,
    OpenSessionCommand,
    QuoteSubscriptionSpec,
    SubmitStockOrderCommand,
    TradingCalendarQuery,
    WholeQuoteSubscriptionSpec,
)
from app.services.qmt_bridge_server import (
    FileQmtBridgeHub,
    NamedPipeQmtBridgeHub,
    QmtBridgeDisconnectedError,
    QmtBridgeTimeoutError,
    SocketQmtBridgeHub,
)
from app.services.trading_event_hub import TradingEventHub
from app.services.trading_session_manager import TradingSessionManager
from app.services.xtdata_gateway import XtDataGateway
from app.services.xtdata_subscription_hub import XtDataSubscriptionHub
from app.utils.exceptions import DataServiceException, TradingServiceException


def _load_qmt_bridge_module():
    path = Path(__file__).resolve().parents[2] / "qmt_bridge" / "qmt_bridge.py"
    spec = importlib.util.spec_from_file_location("qmt_bridge_under_test", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeQmtContextInfo:
    """In-memory stand-in for QMT's ContextInfo running a real 20ms scheduler thread."""

    def __init__(self, *, reject_orders: bool = False):
        self.accountid = "sim_account_001"
        self.reject_orders = reject_orders
        self.bound_accounts: list[str] = []
        self.register_callback_calls: list[int] = []
        self.passed_orders: list[dict[str, Any]] = []
        self.cancelled_sysids: list[str] = []
        self.subscriptions: dict[int, tuple[str, Any]] = {}
        self._next_sub_id = 700
        self._stop = threading.Event()
        self._sched_threads: list[threading.Thread] = []
        self._bridge_mod: Any = None
        self.orders: list[SimpleNamespace] = []
        self.trades: list[SimpleNamespace] = []
        self.positions: list[SimpleNamespace] = [
            SimpleNamespace(
                m_strAccountID="sim_account_001",
                m_strInstrumentID="000001",
                m_strExchangeID="SZ",
                m_strInstrumentName="示例股票",
                m_nVolume=1000,
                m_nCanUseVolume=1000,
                m_nFrozenVolume=0,
                m_nOnRoadVolume=0,
                m_nYesterdayVolume=1000,
                m_dOpenPrice=10.0,
                m_dAvgPrice=10.0,
                m_dLastPrice=10.5,
                m_dMarketValue=10500.0,
                m_dProfitRate=0.05,
                m_nDirection=48,
            )
        ]

    def set_account(self, account_id: str, account_type: str = "") -> None:
        self.bound_accounts.append(account_id)

    def register_callback(self, mode: int = 0) -> None:
        self.register_callback_calls.append(int(mode))

    def schedule_run(self, func, time_point, repeat_times=0, interval=None, name=""):
        iv = interval.total_seconds() if interval is not None else 0.02

        def _loop():
            count = 0
            while not self._stop.is_set():
                func(self)
                count += 1
                if repeat_times >= 0 and count >= max(1, repeat_times):
                    break
                self._stop.wait(iv)

        t = threading.Thread(target=_loop, daemon=True)
        t.start()
        self._sched_threads.append(t)
        return len(self._sched_threads)

    def run_time(self, funcname, intervalday, start_time, exchange="SH"):
        return None

    def cancel_schedule_run(self, key):
        self._stop.set()

    def get_full_tick(self, symbols):
        return {
            sym: {
                "time": 1798010850000,
                "lastPrice": 10.5 if sym == "000001.SZ" else 3.85,
                "open": 10.4,
                "high": 10.7,
                "low": 10.3,
                "lastClose": 10.45,
                "amount": 105000000.0,
                "volume": 100000,
                "pvolume": 10000,
                "askPrice": [10.51, 10.52, 0.0, 0.0, 0.0],
                "bidPrice": [10.50, 10.49, 0.0, 0.0, 0.0],
                "askVol": [120, 200, 0, 0, 0],
                "bidVol": [580, 300, 0, 0, 0],
            }
            for sym in symbols
        }

    def get_market_data_ex_ori(
        self,
        fields,
        symbols,
        period="1d",
        start_time="",
        end_time="",
        count=-1,
        dividend_type="none",
        fill_data=True,
        subscribe=False,
    ):
        return {
            sym: {
                "time": [1797955200000, 1798041600000],
                "open": [10.4, 10.5],
                "high": [10.7, 10.8],
                "low": [10.3, 10.4],
                "close": [10.5, 10.6],
                "volume": [100000, 120000],
                "amount": [105000000.0, 126000000.0],
                "settelementPrice": [0.0, 0.0],
                "openInterest": [0, 0],
                "preClose": [10.45, 10.5],
                "suspendFlag": [0, 0],
            }
            for sym in symbols
        }

    def get_instrument_detail(self, symbol):
        return {
            "ExchangeID": "SZ",
            "InstrumentID": symbol.split(".")[0],
            "InstrumentName": "示例股票",
            "UpStopPrice": 11.5,
            "DownStopPrice": 9.4,
            "PriceTick": 0.01,
            "LongMarginRatio": float("inf"),
        }

    def get_trading_dates(self, bench, start_date, end_date, count, period="1d"):
        return ["20261222", "20261223", "20261224"]

    def get_stock_list_in_sector(self, sector):
        return ["000001.SZ", "510300.SH"]

    def get_weight_in_index(self, index_code, stock_code):
        return 0.25

    def subscribe_quote(self, stock_code, period="tick", dividend_type="none", result_type="dict", callback=None):
        self._next_sub_id += 1
        sid = self._next_sub_id
        self.subscriptions[sid] = (stock_code, callback)
        return sid

    def subscribe_whole_quote(self, code_list, callback=None):
        self._next_sub_id += 1
        sid = self._next_sub_id
        self.subscriptions[sid] = (",".join(code_list), callback)
        return sid

    def unsubscribe_quote(self, sub_id):
        self.subscriptions.pop(sub_id, None)
        return True

    def push_quote(self, sub_id: int, payload: dict[str, Any]) -> None:
        _, cb = self.subscriptions[sub_id]
        cb(payload)

    def make_globals(self, bridge_mod) -> dict[str, Any]:
        self._bridge_mod = bridge_mod

        def get_trade_detail_data(account_id, account_type, datatype):
            # Enforce the real QMT invariant: ContextInfo must exist on caller stack!
            import sys

            frame = sys._getframe(1)
            has_ctx = False
            while frame is not None:
                if "ContextInfo" in frame.f_locals and frame.f_locals["ContextInfo"] is not None:
                    has_ctx = True
                    break
                frame = frame.f_back
            if not has_ctx:
                raise AttributeError("'NoneType' object has no attribute 'request_id'")

            if datatype == "ACCOUNT":
                return [
                    SimpleNamespace(
                        m_strAccountID=account_id,
                        m_dAvailable=10000000.0,
                        m_dFrozenCash=0.0,
                        m_dInstrumentValue=10500.0,
                        m_dBalance=10010500.0,
                        m_dFetchBalance=10000000.0,
                    )
                ]
            if datatype == "POSITION":
                return list(self.positions)
            if datatype == "ORDER":
                return list(self.orders)
            if datatype == "DEAL":
                return list(self.trades)
            return []

        def passorder(op_type, order_type, account_id, stock_code, price_type, price, volume, strategy_name, quick_trade, user_order_id, ContextInfo):
            assert ContextInfo is self
            self.passed_orders.append(
                {
                    "op_type": op_type,
                    "order_type": order_type,
                    "account_id": account_id,
                    "stock_code": stock_code,
                    "price_type": price_type,
                    "price": price,
                    "volume": volume,
                    "strategy_name": strategy_name,
                    "quick_trade": quick_trade,
                    "user_order_id": user_order_id,
                }
            )
            if self.reject_orders:
                bridge_mod.orderError_callback(
                    self,
                    (op_type, order_type, account_id, stock_code, price_type, price, volume, strategy_name, quick_trade, user_order_id),
                    "insufficient funds",
                )
                return
            sysid = f"SYS{len(self.orders) + 1001}"
            inst, exch = stock_code.split(".")
            order_obj = SimpleNamespace(
                m_strAccountID=account_id,
                m_strInstrumentID=inst,
                m_strExchangeID=exch,
                m_strInstrumentName="示例股票",
                m_nOrderID=0,
                m_strOrderSysID=sysid,
                m_strInsertDate="20261224",
                m_strInsertTime="093105",
                m_nOffsetFlag=48 if op_type == 23 else 49,
                m_nVolumeTotalOriginal=volume,
                m_nPriceType=price_type,
                m_dLimitPrice=price,
                m_nVolumeTraded=0,
                m_dTradedPrice=0.0,
                m_nOrderStatus=50,
                m_strCancelInfo="reported",
                m_strOptName=strategy_name,
                m_strRemark=user_order_id,
            )
            self.orders.append(order_obj)
            bridge_mod.order_callback(self, order_obj)

        def cancel(order_sysid, account_id, account_type, ContextInfo):
            assert ContextInfo is self
            self.cancelled_sysids.append(order_sysid)
            for o in self.orders:
                if o.m_strOrderSysID == order_sysid:
                    o.m_nOrderStatus = 54
                    o.m_strCancelInfo = "cancelled"
                    bridge_mod.order_callback(self, o)
            return True

        return {
            "get_trade_detail_data": get_trade_detail_data,
            "passorder": passorder,
            "cancel": cancel,
            "get_sector_list": lambda: ["沪深A股"],
        }

    def close(self):
        self._stop.set()
        for t in self._sched_threads:
            t.join(timeout=1.0)


def _make_dev_bridge_settings(backend: XTQuantBackend, *, port: int = 0, io_dir: str = "", auth_token: str = "") -> Settings:
    settings = load_config("config.yml", app_mode="dev", local_config_file=None)
    settings.xtquant.backend = backend
    settings.xtquant.bridge.host = "127.0.0.1"
    settings.xtquant.bridge.port = port
    settings.xtquant.bridge.auth_token = auth_token
    settings.xtquant.bridge.io_dir = io_dir or settings.xtquant.bridge.io_dir
    settings.xtquant.bridge.order_ack_timeout_seconds = 3.0
    settings.xtquant.trading.accounts = [
        XTQuantTradingAccountConfig(
            name="sim_default",
            account_id="sim_account_001",
            account_type="STOCK",
            account_kind=AccountKind.SIMULATED,
            allowed_modes=[XTQuantMode.DEV],
            enabled=True,
        )
    ]
    return settings


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_config_backend_env_override(monkeypatch):
    monkeypatch.setenv("XTQUANT_BACKEND", "embedded_socket")
    monkeypatch.setenv("QMT_BRIDGE_PORT", "18777")
    monkeypatch.setenv("QMT_BRIDGE_TOKEN", "secret-token")
    settings = load_config("config.yml", app_mode="dev", local_config_file=None)
    assert settings.xtquant.backend == XTQuantBackend.EMBEDDED_SOCKET
    assert settings.xtquant.bridge.port == 18777
    assert settings.xtquant.bridge.auth_token == "secret-token"


def test_socket_bridge_end_to_end_data_trading_and_streams():
    hub = SocketQmtBridgeHub(host="127.0.0.1", port=0, auth_token="tok123", request_timeout_seconds=5.0)
    hub.start()
    qmt_mod = _load_qmt_bridge_module()
    fake_ctx = _FakeQmtContextInfo()
    try:
        settings = _make_dev_bridge_settings(XTQuantBackend.EMBEDDED_SOCKET, port=hub.bound_port, auth_token="tok123")
        data_gw = XtDataGateway(settings, bridge_hub=hub)
        sub_hub = XtDataSubscriptionHub(settings, data_gw, bridge_hub=hub)
        event_hub = TradingEventHub()
        trader_mgr = TradingSessionManager(settings, event_hub, bridge_hub=hub)

        assert data_gw.is_ready() is False

        # Start QMT-side thin relay connecting outbound to hub
        qmt_mod.init(
            fake_ctx,
            fake_ctx.make_globals(qmt_mod),
            {
                "transport": "socket",
                "host": "127.0.0.1",
                "port": hub.bound_port,
                "auth_token": "tok123",
                "account_id": "sim_account_001",
                "poll_ms": 10,
            },
        )
        assert _wait_until(hub.is_connected, timeout=3.0)
        assert data_gw.is_ready() is True

        # 1. Market data RPCs
        ticks = data_gw.get_full_tick_snapshot(["000001.SZ", "510300.SH"])
        assert len(ticks) == 2
        assert ticks[0]["tick"]["last_price"] == pytest.approx(10.5)

        klines = data_gw.get_kline_history(KlineHistoryQuery(symbols=["000001.SZ"], period="1d"))
        assert len(klines) == 1
        assert len(klines[0]["bars"]) == 2
        assert klines[0]["bars"][0]["close"] == pytest.approx(10.5)

        detail = data_gw.get_instrument_detail("000001.SZ")
        assert detail["fields"]["InstrumentName"] == "示例股票"
        assert detail["fields"]["UpStopPrice"] == "11.5"

        cal = data_gw.get_trading_calendar(TradingCalendarQuery(market="SH", start_time="20261222", end_time="20261224"))
        assert cal["dates"] == ["20261222", "20261223", "20261224"]

        with pytest.raises(DataServiceException) as l2_exc:
            data_gw.get_l2_quote(L2Query(symbols=["000001.SZ"]))
        assert l2_exc.value.error_code == "FEATURE_NOT_SUPPORTED"

        # 2. Quote subscription + real-time push
        sub_id = sub_hub.create_persistent_quote_subscription(QuoteSubscriptionSpec(symbols=["000001.SZ"], period="tick"))
        rec = sub_hub.get_subscription_info(sub_id)
        assert rec is not None and len(rec["native_subids"]) == 1
        native_sid = rec["native_subids"][0]

        received_quotes: list[dict[str, Any]] = []
        stream = sub_hub.stream_blocking(sub_id, stop_checker=lambda: len(received_quotes) < 1)

        def _consume():
            for item in stream:
                received_quotes.append(item)
                break

        t_reader = threading.Thread(target=_consume, daemon=True)
        t_reader.start()
        time.sleep(0.05)
        fake_ctx.push_quote(native_sid, {"000001.SZ": {"time": 1798010850000, "lastPrice": 10.6}})
        t_reader.join(timeout=2.0)
        assert len(received_quotes) == 1
        assert received_quotes[0]["data"]["last_price"] == pytest.approx(10.6)
        assert sub_hub.delete_subscription(sub_id) is True

        # 3. Trading session open, asset, positions, order submit (with real callback), cancel
        sess = trader_mgr.open_session(OpenSessionCommand(account_id="sim_account_001", account_type="STOCK"))
        sid = sess["session_id"]
        asset = trader_mgr.get_stock_asset(sid)
        assert asset["cash"] == pytest.approx(10000000.0)
        assert asset["total_asset"] == pytest.approx(10010500.0)

        positions = trader_mgr.get_stock_positions(sid)
        assert len(positions) == 1
        assert positions[0]["stock_code"] == "000001.SZ"
        assert positions[0]["volume"] == 1000

        order = trader_mgr.submit_stock_order(
            SubmitStockOrderCommand(
                session_id=sid,
                stock_code="000001.SZ",
                side=23,
                price_type=11,
                volume=100,
                price=10.2,
                strategy_name="unit_test",
                order_remark="cid_001",
            )
        )
        assert order["order_sysid"] == "SYS1001"
        assert order["order_remark"] == "cid_001"
        assert int(order["order_id"]) > 0

        cancelled = trader_mgr.cancel_stock_order(CancelStockOrderCommand(session_id=sid, order_id=order["order_id"]))
        assert cancelled is True
        assert "SYS1001" in fake_ctx.cancelled_sysids

        # Cancelable filter reflects updated status 54
        assert trader_mgr.get_stock_orders(sid, cancelable_only=True) == []
        assert len(trader_mgr.get_stock_orders(sid, cancelable_only=False)) == 1

        # 4. Rejected order via orderError_callback raises error (never returns fake submitted order)
        fake_ctx.reject_orders = True
        with pytest.raises(TradingServiceException) as rej:
            trader_mgr.submit_stock_order(
                SubmitStockOrderCommand(
                    session_id=sid,
                    stock_code="000001.SZ",
                    side=23,
                    price_type=11,
                    volume=100,
                    price=10.2,
                    order_remark="cid_reject",
                )
            )
        assert "insufficient funds" in str(rej.value)

        trader_mgr.shutdown()
        sub_hub.shutdown()
    finally:
        qmt_mod.stop()
        fake_ctx.close()
        hub.shutdown()


def test_file_bridge_end_to_end_atomic_queue_and_events(tmp_path):
    io_dir = tmp_path / "qmt_bridge_io"
    hub = FileQmtBridgeHub(io_dir=io_dir, request_timeout_seconds=4.0, heartbeat_timeout_seconds=10.0, poll_interval_ms=20)
    hub.start()
    qmt_mod = _load_qmt_bridge_module()
    fake_ctx = _FakeQmtContextInfo()
    try:
        settings = _make_dev_bridge_settings(XTQuantBackend.EMBEDDED_FILE, io_dir=str(io_dir))
        data_gw = XtDataGateway(settings, bridge_hub=hub)
        trader_mgr = TradingSessionManager(settings, TradingEventHub(), bridge_hub=hub)

        assert data_gw.is_ready() is False

        qmt_mod.init(
            fake_ctx,
            fake_ctx.make_globals(qmt_mod),
            {
                "transport": "file",
                "account_id": "sim_account_001",
                "io_dir": str(io_dir),
                "poll_ms": 15,
            },
        )
        assert _wait_until(hub.is_connected, timeout=3.0)
        assert data_gw.is_ready() is True

        ticks = data_gw.get_full_tick_snapshot(["000001.SZ"])
        assert ticks[0]["tick"]["last_price"] == pytest.approx(10.5)

        sess = trader_mgr.open_session(OpenSessionCommand(account_id="sim_account_001", account_type="STOCK"))
        order = trader_mgr.submit_stock_order(
            SubmitStockOrderCommand(
                session_id=sess["session_id"],
                stock_code="000001.SZ",
                side=23,
                price_type=11,
                volume=100,
                price=10.2,
                order_remark="file_cid_001",
            )
        )
        assert order["order_sysid"] == "SYS1001"
        trader_mgr.shutdown()
    finally:
        qmt_mod.stop()
        fake_ctx.close()
        hub.shutdown()


def test_socket_bridge_disconnect_and_timeout():
    hub = SocketQmtBridgeHub(host="127.0.0.1", port=0, request_timeout_seconds=0.3)
    hub.start()
    try:
        with pytest.raises(QmtBridgeDisconnectedError):
            hub.request("ping")

        # Connect a silent peer that sends hello but never replies -> timeout
        import json
        import socket

        s = socket.create_connection(("127.0.0.1", hub.bound_port), timeout=2.0)
        s.sendall((json.dumps({"type": "hello", "account_id": "sim_account_001", "pid": 1}) + "\n").encode("utf-8"))
        assert _wait_until(hub.is_connected, timeout=2.0)
        with pytest.raises(QmtBridgeTimeoutError):
            hub.request("ping", timeout=0.2)

        # Closing peer wakes up in-flight request immediately with QmtBridgeDisconnectedError
        err_holder: list[Exception] = []

        def _req():
            try:
                hub.request("ping", timeout=5.0)
            except Exception as exc:
                err_holder.append(exc)

        t = threading.Thread(target=_req, daemon=True)
        t.start()
        time.sleep(0.05)
        s.close()
        t.join(timeout=1.5)
        assert len(err_holder) == 1
        assert isinstance(err_holder[0], QmtBridgeDisconnectedError)
    finally:
        hub.shutdown()


def test_socket_bridge_replaces_old_worker_on_reload_and_rejects_stale_peer():
    hub = SocketQmtBridgeHub(host="127.0.0.1", port=0, request_timeout_seconds=3.0)
    hub.start()
    mod1 = _load_qmt_bridge_module()
    mod2 = _load_qmt_bridge_module()
    ctx1 = _FakeQmtContextInfo()
    ctx2 = _FakeQmtContextInfo()
    try:
        mod1.init(
            ctx1,
            ctx1.make_globals(mod1),
            {"transport": "socket", "host": "127.0.0.1", "port": hub.bound_port, "account_id": "sim_account_001", "poll_ms": 10},
        )
        assert _wait_until(hub.is_connected, timeout=2.0)
        assert hub.request("ping")["pong"] is True

        # Simulate QMT strategy reload without stop() -> mod2 stops mod1 cleanly
        time.sleep(0.02)
        mod2.init(
            ctx2,
            ctx2.make_globals(mod2),
            {"transport": "socket", "host": "127.0.0.1", "port": hub.bound_port, "account_id": "sim_account_001", "poll_ms": 10},
        )
        assert _wait_until(lambda: mod1.BRIDGE._stop_evt.is_set() and hub.is_connected(), timeout=2.0)

        # A stale peer with an older started_at must be rejected without disrupting mod2
        import json
        import socket

        stale = socket.create_connection(("127.0.0.1", hub.bound_port), timeout=2.0)
        stale.sendall((json.dumps({"type": "hello", "account_id": "sim_account_001", "started_at": 1.0}) + "\n").encode("utf-8"))
        time.sleep(0.1)
        stale.close()

        assert hub.request("ping")["pong"] is True
    finally:
        mod1.stop()
        mod2.stop()
        ctx1.close()
        ctx2.close()
        hub.shutdown()


def test_embedded_duplicate_order_remark_gets_distinct_ids_and_cancels_independently():
    hub = SocketQmtBridgeHub(host="127.0.0.1", port=0, request_timeout_seconds=5.0)
    hub.start()
    qmt_mod = _load_qmt_bridge_module()
    fake_ctx = _FakeQmtContextInfo()
    try:
        settings = _make_dev_bridge_settings(XTQuantBackend.EMBEDDED_SOCKET, port=hub.bound_port)
        trader_mgr = TradingSessionManager(settings, TradingEventHub(), bridge_hub=hub)
        qmt_mod.init(
            fake_ctx,
            fake_ctx.make_globals(qmt_mod),
            {"transport": "socket", "host": "127.0.0.1", "port": hub.bound_port, "account_id": "sim_account_001", "poll_ms": 10},
        )
        assert _wait_until(hub.is_connected, timeout=3.0)

        sess = trader_mgr.open_session(OpenSessionCommand(account_id="sim_account_001", account_type="STOCK"))
        sid = sess["session_id"]

        order1 = trader_mgr.submit_stock_order(
            SubmitStockOrderCommand(
                session_id=sid,
                stock_code="000001.SZ",
                side=23,
                price_type=11,
                volume=100,
                price=10.2,
                strategy_name="grid_strat",
                order_remark="shared_remark",
            )
        )
        order2 = trader_mgr.submit_stock_order(
            SubmitStockOrderCommand(
                session_id=sid,
                stock_code="000001.SZ",
                side=23,
                price_type=11,
                volume=200,
                price=10.1,
                strategy_name="grid_strat",
                order_remark="shared_remark",
            )
        )

        # Distinct internal correlation IDs and local order IDs, while preserving caller remark
        assert len(fake_ctx.passed_orders) == 2
        assert fake_ctx.passed_orders[0]["user_order_id"] != fake_ctx.passed_orders[1]["user_order_id"]
        assert order1["order_id"] != order2["order_id"]
        assert order1["order_sysid"] == "SYS1001"
        assert order2["order_sysid"] == "SYS1002"
        assert order1["order_remark"] == "shared_remark"
        assert order2["order_remark"] == "shared_remark"

        # Cancelling order1 must target SYS1001 only, leaving order2 (SYS1002) active
        assert trader_mgr.cancel_stock_order(CancelStockOrderCommand(session_id=sid, order_id=order1["order_id"])) is True
        assert fake_ctx.cancelled_sysids == ["SYS1001"]

        cancelable = trader_mgr.get_stock_orders(sid, cancelable_only=True)
        assert len(cancelable) == 1
        assert cancelable[0]["order_id"] == order2["order_id"]
        assert cancelable[0]["order_sysid"] == "SYS1002"
        assert cancelable[0]["order_remark"] == "shared_remark"

        all_orders = trader_mgr.get_stock_orders(sid, cancelable_only=False)
        assert len(all_orders) == 2
        assert {o["order_id"] for o in all_orders} == {order1["order_id"], order2["order_id"]}
        assert all(o["order_remark"] == "shared_remark" for o in all_orders)

        trader_mgr.shutdown()
    finally:
        qmt_mod.stop()
        fake_ctx.close()
        hub.shutdown()


def test_embedded_early_quote_events_buffered_for_quote_and_whole_quote():
    hub = SocketQmtBridgeHub(host="127.0.0.1", port=0, request_timeout_seconds=5.0)
    hub.start()
    qmt_mod = _load_qmt_bridge_module()

    class _EarlyPushQmtContextInfo(_FakeQmtContextInfo):
        def subscribe_quote(self, stock_code, period="tick", dividend_type="none", result_type="dict", callback=None):
            # Simulate QMT firing an initial callback synchronously BEFORE subscribe_quote returns sub_id
            if callback is not None:
                callback({stock_code: {"time": 1798010850001, "lastPrice": 10.51}})
            sid = super().subscribe_quote(stock_code, period=period, dividend_type=dividend_type, result_type=result_type, callback=callback)
            return sid

        def subscribe_whole_quote(self, code_list, callback=None):
            if callback is not None:
                callback({"000001.SZ": {"time": 1798010850002, "lastPrice": 10.52}})
            return super().subscribe_whole_quote(code_list, callback=callback)

    fake_ctx = _EarlyPushQmtContextInfo()
    try:
        settings = _make_dev_bridge_settings(XTQuantBackend.EMBEDDED_SOCKET, port=hub.bound_port)
        settings.xtquant.data.whole_quote_enabled = True
        data_gw = XtDataGateway(settings, bridge_hub=hub)
        sub_hub = XtDataSubscriptionHub(settings, data_gw, bridge_hub=hub)
        qmt_mod.init(
            fake_ctx,
            fake_ctx.make_globals(qmt_mod),
            {"transport": "socket", "host": "127.0.0.1", "port": hub.bound_port, "account_id": "sim_account_001", "poll_ms": 10},
        )
        assert _wait_until(hub.is_connected, timeout=3.0)

        # 1. Direct hub-level test: quote arrives before listener is registered -> replayed in FIFO order
        hub._dispatch_event({"event_type": "quote", "sub_id": 9991, "data": {"000001.SZ": {"lastPrice": 10.1}}})
        hub._dispatch_event({"event_type": "quote", "sub_id": 9991, "data": {"000001.SZ": {"lastPrice": 10.2}}})
        replayed: list[float] = []
        unreg = hub.register_quote_listener(9991, lambda p: replayed.append(p["000001.SZ"]["lastPrice"]))
        hub._dispatch_event({"event_type": "quote", "sub_id": 9991, "data": {"000001.SZ": {"lastPrice": 10.3}}})
        unreg()
        assert replayed == [10.1, 10.2, 10.3]

        # 2. End-to-end ephemeral quote stream must not lose initial sync quote pushed before register
        got_quote: list[dict[str, Any]] = []
        for item in sub_hub.stream_ephemeral_quote(
            QuoteSubscriptionSpec(symbols=["000001.SZ"], period="tick"),
            stop_checker=lambda: len(got_quote) < 1,
        ):
            got_quote.append(item)
            break
        assert len(got_quote) == 1
        assert got_quote[0]["data"]["last_price"] == pytest.approx(10.51)

        # 3. End-to-end ephemeral whole-quote stream must not lose initial sync quote pushed before register
        got_whole: list[dict[str, Any]] = []
        for item in sub_hub.stream_ephemeral_whole_quote(
            WholeQuoteSubscriptionSpec(markets=["SH", "SZ"]),
            stop_checker=lambda: len(got_whole) < 1,
        ):
            got_whole.append(item)
            break
        assert len(got_whole) == 1
        assert got_whole[0]["data"]["last_price"] == pytest.approx(10.52)

        sub_hub.shutdown()
    finally:
        qmt_mod.stop()
        fake_ctx.close()
        hub.shutdown()


class _SocketPairFrameConn:
    """Cross-platform 8-byte !Q framed connection backed by socket.socketpair()."""

    def __init__(self, sock: socket.socket, max_frame_bytes: int = 128 * 1024 * 1024):
        self._sock = sock
        self._max_frame_bytes = max_frame_bytes
        self._write_lock = threading.RLock()
        self._closed = False

    def _read_exact(self, n: int) -> bytes | None:
        chunks: list[bytes] = []
        rem = n
        while rem > 0:
            try:
                data = self._sock.recv(min(rem, 65536))
            except OSError:
                return None
            if not data:
                return None
            chunks.append(data)
            rem -= len(data)
        return b"".join(chunks)

    def read_frame(self) -> str | None:
        header = self._read_exact(8)
        if header is None:
            return None
        size = struct.unpack("!Q", header)[0]
        if size > self._max_frame_bytes:
            raise ValueError(f"frame too large: {size} > {self._max_frame_bytes}")
        if size == 0:
            return ""
        data = self._read_exact(size)
        if data is None:
            return None
        return data.decode("utf-8", errors="replace")

    def write_frame(self, payload: str | bytes) -> None:
        raw = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        if len(raw) > self._max_frame_bytes:
            raise ValueError(f"outbound frame too large: {len(raw)} > {self._max_frame_bytes}")
        with self._write_lock:
            self._sock.sendall(struct.pack("!Q", len(raw)) + raw)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


class _InMemoryPipeBroker:
    """Cross-platform stand-in for Windows Named Pipe server/client pairing."""

    def __init__(self):
        self._incoming: queue.Queue[_SocketPairFrameConn | None] = queue.Queue()
        self._closed = False

    def acceptor_factory(self, pipe_name: str, max_frame_bytes: int):
        broker = self

        class _Acceptor:
            def accept(self):
                if broker._closed:
                    return None
                return broker._incoming.get()

            def close(self):
                broker._closed = True
                broker._incoming.put(None)

        return _Acceptor()

    def connect(
        self,
        pipe_name: str,
        timeout_ms: int = 3000,
        stop_event: threading.Event | None = None,
        max_frame_bytes: int = 128 * 1024 * 1024,
    ) -> _SocketPairFrameConn:
        if self._closed or (stop_event is not None and stop_event.is_set()):
            raise RuntimeError("pipe broker closed")
        s_server, s_client = socket.socketpair()
        srv_conn = _SocketPairFrameConn(s_server, max_frame_bytes=max_frame_bytes)
        cli_conn = _SocketPairFrameConn(s_client, max_frame_bytes=max_frame_bytes)
        self._incoming.put(srv_conn)
        return cli_conn


def test_config_embedded_pipe_env_override(monkeypatch):
    monkeypatch.setenv("XTQUANT_BACKEND", "embedded_pipe")
    monkeypatch.setenv("QMT_BRIDGE_PIPE_NAME", r"\\.\pipe\custom_qmt_pipe")
    monkeypatch.setenv("QMT_BRIDGE_QUOTE_PIPE_ENABLED", "false")
    settings = load_config("config.yml", app_mode="dev", local_config_file=None)
    assert settings.xtquant.backend == XTQuantBackend.EMBEDDED_PIPE
    assert settings.xtquant.backend.is_embedded is True
    assert settings.xtquant.bridge.pipe_name == r"\\.\pipe\custom_qmt_pipe"
    assert settings.xtquant.bridge.quote_pipe_enabled is False


def test_named_pipe_bridge_end_to_end_dual_channel_data_trading_and_quotes():
    broker = _InMemoryPipeBroker()
    hub = NamedPipeQmtBridgeHub(
        pipe_name=r"\\.\pipe\unit_test_qmt",
        auth_token="pipe-tok",
        quote_pipe_enabled=True,
        request_timeout_seconds=5.0,
        acceptor_factory=broker.acceptor_factory,
    )
    hub.start()
    qmt_mod = _load_qmt_bridge_module()
    fake_ctx = _FakeQmtContextInfo()
    try:
        settings = _make_dev_bridge_settings(XTQuantBackend.EMBEDDED_PIPE, auth_token="pipe-tok")
        data_gw = XtDataGateway(settings, bridge_hub=hub)
        sub_hub = XtDataSubscriptionHub(settings, data_gw, bridge_hub=hub)
        trader_mgr = TradingSessionManager(settings, TradingEventHub(), bridge_hub=hub)

        assert data_gw.is_ready() is False

        qmt_mod.init(
            fake_ctx,
            fake_ctx.make_globals(qmt_mod),
            {
                "transport": "pipe",
                "pipe_name": r"\\.\pipe\unit_test_qmt",
                "quote_pipe_enabled": True,
                "auth_token": "pipe-tok",
                "account_id": "sim_account_001",
                "poll_ms": 10,
                "pipe_connector": broker.connect,
            },
        )
        qmt_mod.after_init(fake_ctx)
        assert fake_ctx.register_callback_calls == [0]

        assert _wait_until(lambda: hub.is_connected() and hub.is_quote_pipe_connected(), timeout=3.0)
        assert data_gw.is_ready() is True
        info = hub.status_info()
        assert info["backend"] == "embedded_pipe"
        assert info["quote_pipe_connected"] is True

        # 1. Market data RPCs over control pipe
        ping_res = hub.request("ping")
        assert ping_res["pong"] is True
        assert ping_res["transport"] == "pipe"

        ticks = data_gw.get_full_tick_snapshot(["000001.SZ", "510300.SH"])
        assert len(ticks) == 2
        assert ticks[0]["tick"]["last_price"] == pytest.approx(10.5)

        klines = data_gw.get_kline_history(KlineHistoryQuery(symbols=["000001.SZ"], period="1d"))
        assert len(klines[0]["bars"]) == 2

        with pytest.raises(DataServiceException) as l2_exc:
            data_gw.get_l2_quote(L2Query(symbols=["000001.SZ"]))
        assert l2_exc.value.error_code == "FEATURE_NOT_SUPPORTED"

        # 2. Quote push must travel over dedicated qmt_quote channel
        sub_id = sub_hub.create_persistent_quote_subscription(
            QuoteSubscriptionSpec(symbols=["000001.SZ"], period="tick")
        )
        native_sid = sub_hub.get_subscription_info(sub_id)["native_subids"][0]
        received_quotes: list[dict[str, Any]] = []
        stream = sub_hub.stream_blocking(sub_id, stop_checker=lambda: len(received_quotes) < 1)

        def _consume():
            for item in stream:
                received_quotes.append(item)
                break

        t_reader = threading.Thread(target=_consume, daemon=True)
        t_reader.start()
        time.sleep(0.05)
        fake_ctx.push_quote(native_sid, {"000001.SZ": {"time": 1798010850000, "lastPrice": 10.88}})
        t_reader.join(timeout=2.0)
        assert len(received_quotes) == 1
        assert received_quotes[0]["data"]["last_price"] == pytest.approx(10.88)
        assert hub.status_info()["quote_frames_received"] >= 1
        assert sub_hub.delete_subscription(sub_id) is True

        # 3. Trading lifecycle over control pipe
        sess = trader_mgr.open_session(OpenSessionCommand(account_id="sim_account_001", account_type="STOCK"))
        sid = sess["session_id"]
        assert trader_mgr.get_stock_asset(sid)["cash"] == pytest.approx(10000000.0)
        assert len(trader_mgr.get_stock_positions(sid)) == 1

        order = trader_mgr.submit_stock_order(
            SubmitStockOrderCommand(
                session_id=sid,
                stock_code="000001.SZ",
                side=23,
                price_type=11,
                volume=100,
                price=10.2,
                order_remark="pipe_cid_001",
            )
        )
        assert order["order_sysid"] == "SYS1001"
        assert order["order_remark"] == "pipe_cid_001"
        assert trader_mgr.cancel_stock_order(CancelStockOrderCommand(session_id=sid, order_id=order["order_id"])) is True
        assert "SYS1001" in fake_ctx.cancelled_sysids

        fake_ctx.reject_orders = True
        with pytest.raises(TradingServiceException) as rej:
            trader_mgr.submit_stock_order(
                SubmitStockOrderCommand(
                    session_id=sid,
                    stock_code="000001.SZ",
                    side=23,
                    price_type=11,
                    volume=100,
                    price=10.2,
                )
            )
        assert "insufficient funds" in str(rej.value)

        trader_mgr.shutdown()
        sub_hub.shutdown()
    finally:
        qmt_mod.stop(fake_ctx)
        fake_ctx.close()
        hub.shutdown()


def test_named_pipe_bridge_quote_fallback_when_quote_pipe_disabled():
    broker = _InMemoryPipeBroker()
    hub = NamedPipeQmtBridgeHub(
        pipe_name=r"\\.\pipe\unit_test_no_qpipe",
        quote_pipe_enabled=False,
        request_timeout_seconds=4.0,
        acceptor_factory=broker.acceptor_factory,
    )
    hub.start()
    qmt_mod = _load_qmt_bridge_module()
    fake_ctx = _FakeQmtContextInfo()
    try:
        settings = _make_dev_bridge_settings(XTQuantBackend.EMBEDDED_PIPE)
        settings.xtquant.bridge.quote_pipe_enabled = False
        data_gw = XtDataGateway(settings, bridge_hub=hub)
        sub_hub = XtDataSubscriptionHub(settings, data_gw, bridge_hub=hub)
        qmt_mod.init(
            fake_ctx,
            fake_ctx.make_globals(qmt_mod),
            {
                "transport": "pipe",
                "pipe_name": r"\\.\pipe\unit_test_no_qpipe",
                "quote_pipe_enabled": False,
                "account_id": "sim_account_001",
                "poll_ms": 10,
                "pipe_connector": broker.connect,
            },
        )
        assert _wait_until(hub.is_connected, timeout=3.0)
        assert hub.is_quote_pipe_connected() is False

        sub_id = sub_hub.create_persistent_quote_subscription(
            QuoteSubscriptionSpec(symbols=["000001.SZ"], period="tick")
        )
        native_sid = sub_hub.get_subscription_info(sub_id)["native_subids"][0]
        got: list[dict[str, Any]] = []
        stream = sub_hub.stream_blocking(sub_id, stop_checker=lambda: len(got) < 1)

        def _consume():
            for item in stream:
                got.append(item)
                break

        t = threading.Thread(target=_consume, daemon=True)
        t.start()
        time.sleep(0.05)
        fake_ctx.push_quote(native_sid, {"000001.SZ": {"time": 1798010850000, "lastPrice": 11.11}})
        t.join(timeout=2.0)
        assert len(got) == 1
        assert got[0]["data"]["last_price"] == pytest.approx(11.11)
        assert hub.status_info()["quote_frames_received"] == 0
        sub_hub.shutdown()
    finally:
        qmt_mod.stop(fake_ctx)
        fake_ctx.close()
        hub.shutdown()


def test_named_pipe_bridge_disconnect_reload_and_backpressure():
    broker = _InMemoryPipeBroker()
    hub = NamedPipeQmtBridgeHub(
        pipe_name=r"\\.\pipe\unit_test_reload",
        request_timeout_seconds=3.0,
        acceptor_factory=broker.acceptor_factory,
    )
    hub.start()
    mod1 = _load_qmt_bridge_module()
    mod2 = _load_qmt_bridge_module()
    ctx1 = _FakeQmtContextInfo()
    ctx2 = _FakeQmtContextInfo()
    try:
        # Bounded queue drops oldest frames cleanly under both frame and byte pressure
        bq = mod1._BoundedFrameQueue(max_frames=3, max_bytes=4096)
        for i in range(5):
            bq.put_nowait(f"frame-{i}", 10)
        assert bq.dropped_frames == 2
        assert [bq.get_nowait() for _ in range(3)] == ["frame-2", "frame-3", "frame-4"]

        mod1.init(
            ctx1,
            ctx1.make_globals(mod1),
            {
                "transport": "pipe",
                "pipe_name": r"\\.\pipe\unit_test_reload",
                "account_id": "sim_account_001",
                "poll_ms": 10,
                "pipe_connector": broker.connect,
            },
        )
        assert _wait_until(hub.is_connected, timeout=3.0)
        assert hub.request("ping")["pong"] is True

        # Strategy hot-reload without stop() replaces old instance cleanly
        time.sleep(0.02)
        mod2.init(
            ctx2,
            ctx2.make_globals(mod2),
            {
                "transport": "pipe",
                "pipe_name": r"\\.\pipe\unit_test_reload",
                "account_id": "sim_account_001",
                "poll_ms": 10,
                "pipe_connector": broker.connect,
            },
        )
        assert _wait_until(lambda: mod1.BRIDGE._stop_evt.is_set() and hub.is_connected(), timeout=3.0)

        # Stale peer with older started_at must be rejected without disrupting mod2
        stale_rx = broker.connect(r"\\.\pipe\unit_test_reload")
        stale_tx = broker.connect(r"\\.\pipe\unit_test_reload")
        stale_rx.write_frame(json.dumps({"type": "hello", "role": "qmt_rx", "instance_id": "stale", "started_at": 1.0}))
        stale_tx.write_frame(json.dumps({"type": "hello", "role": "qmt_tx", "instance_id": "stale", "started_at": 1.0}))
        time.sleep(0.05)
        stale_rx.close()
        stale_tx.close()
        assert hub.request("ping")["pong"] is True

        # Stopping active bridge wakes in-flight requests / marks hub disconnected
        mod2.stop(ctx2)
        assert _wait_until(lambda: not hub.is_connected(), timeout=3.0)
        with pytest.raises(QmtBridgeDisconnectedError):
            hub.request("ping")
    finally:
        mod1.stop(ctx1)
        mod2.stop(ctx2)
        ctx1.close()
        ctx2.close()
        hub.shutdown()


def test_qmt_bridge_lite_builder_and_end_to_end():
    builder_path = Path(__file__).resolve().parents[2] / "scripts" / "build_qmt_bridge_lite.py"
    spec = importlib.util.spec_from_file_location("build_qmt_bridge_lite", builder_path)
    assert spec and spec.loader
    builder_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder_mod)

    src = builder_mod.build_lite_source(
        transport="pipe",
        pipe_name=r"\\.\pipe\unit_test_lite",
        account_id="sim_account_001",
        poll_ms=10,
    )
    # Must be pure ASCII (valid in both GBK and UTF-8) and free of restricted imports
    src.encode("ascii")
    src.encode("gbk")
    assert "from __future__" not in src
    assert "import importlib" not in src
    assert "import inspect" not in src
    assert "def after_init(ContextInfo):" in src
    assert "def stop(ContextInfo=None):" in src

    broker = _InMemoryPipeBroker()
    hub = NamedPipeQmtBridgeHub(
        pipe_name=r"\\.\pipe\unit_test_lite",
        request_timeout_seconds=4.0,
        acceptor_factory=broker.acceptor_factory,
    )
    hub.start()
    fake_ctx = _FakeQmtContextInfo()
    ns: dict[str, Any] = {}
    try:
        exec(compile(src, "qmt_bridge_lite.py", "exec"), ns)
        ns["BRIDGE_CONFIG"]["pipe_connector"] = broker.connect
        ns.update(fake_ctx.make_globals(SimpleNamespace(**ns)))
        ns["init"](fake_ctx)
        ns["after_init"](fake_ctx)
        assert _wait_until(lambda: hub.is_connected() and hub.is_quote_pipe_connected(), timeout=3.0)

        settings = _make_dev_bridge_settings(XTQuantBackend.EMBEDDED_PIPE)
        data_gw = XtDataGateway(settings, bridge_hub=hub)
        ticks = data_gw.get_full_tick_snapshot(["000001.SZ"])
        assert ticks[0]["tick"]["last_price"] == pytest.approx(10.5)
    finally:
        if "stop" in ns:
            ns["stop"](fake_ctx)
        fake_ctx.close()
        hub.shutdown()


@pytest.mark.skipif(
    __import__("os").name != "nt",
    reason="Real kernel32 Named Pipe end-to-end test runs on Windows",
)
def test_real_windows_named_pipe_end_to_end():
    import uuid as _uuid

    pipe_name = rf"\\.\pipe\quant_qmt_proxy_test_{_uuid.uuid4().hex[:8]}"
    hub = NamedPipeQmtBridgeHub(
        pipe_name=pipe_name,
        auth_token="win-pipe-tok",
        quote_pipe_enabled=True,
        request_timeout_seconds=5.0,
    )
    hub.start()
    qmt_mod = _load_qmt_bridge_module()
    fake_ctx = _FakeQmtContextInfo()
    try:
        settings = _make_dev_bridge_settings(XTQuantBackend.EMBEDDED_PIPE, auth_token="win-pipe-tok")
        data_gw = XtDataGateway(settings, bridge_hub=hub)
        sub_hub = XtDataSubscriptionHub(settings, data_gw, bridge_hub=hub)
        trader_mgr = TradingSessionManager(settings, TradingEventHub(), bridge_hub=hub)

        qmt_mod.init(
            fake_ctx,
            fake_ctx.make_globals(qmt_mod),
            {
                "transport": "pipe",
                "pipe_name": pipe_name,
                "quote_pipe_enabled": True,
                "auth_token": "win-pipe-tok",
                "account_id": "sim_account_001",
                "poll_ms": 10,
            },
        )
        qmt_mod.after_init(fake_ctx)
        assert _wait_until(lambda: hub.is_connected() and hub.is_quote_pipe_connected(), timeout=5.0)

        ping_res = hub.request("ping")
        assert ping_res["pong"] is True
        assert ping_res["transport"] == "pipe"

        ticks = data_gw.get_full_tick_snapshot(["000001.SZ"])
        assert ticks[0]["tick"]["last_price"] == pytest.approx(10.5)

        sub_id = sub_hub.create_persistent_quote_subscription(
            QuoteSubscriptionSpec(symbols=["000001.SZ"], period="tick")
        )
        native_sid = sub_hub.get_subscription_info(sub_id)["native_subids"][0]
        got: list[dict[str, Any]] = []
        stream = sub_hub.stream_blocking(sub_id, stop_checker=lambda: len(got) < 1)

        def _consume():
            for item in stream:
                got.append(item)
                break

        t = threading.Thread(target=_consume, daemon=True)
        t.start()
        time.sleep(0.05)
        fake_ctx.push_quote(native_sid, {"000001.SZ": {"time": 1798010850000, "lastPrice": 12.34}})
        t.join(timeout=3.0)
        assert len(got) == 1
        assert got[0]["data"]["last_price"] == pytest.approx(12.34)
        assert hub.status_info()["quote_frames_received"] >= 1

        sess = trader_mgr.open_session(OpenSessionCommand(account_id="sim_account_001", account_type="STOCK"))
        order = trader_mgr.submit_stock_order(
            SubmitStockOrderCommand(
                session_id=sess["session_id"],
                stock_code="000001.SZ",
                side=23,
                price_type=11,
                volume=100,
                price=10.2,
                order_remark="win_pipe_order",
            )
        )
        assert order["order_sysid"] == "SYS1001"
        assert trader_mgr.cancel_stock_order(CancelStockOrderCommand(session_id=sess["session_id"], order_id=order["order_id"])) is True

        trader_mgr.shutdown()
        sub_hub.shutdown()
    finally:
        qmt_mod.stop(fake_ctx)
        fake_ctx.close()
        hub.shutdown()


def test_embedded_two_stage_order_callback_waits_for_real_sysid():
    broker = _InMemoryPipeBroker()
    hub = NamedPipeQmtBridgeHub(
        pipe_name=r"\\.\pipe\unit_test_two_stage",
        request_timeout_seconds=4.0,
        acceptor_factory=broker.acceptor_factory,
    )
    hub.start()
    qmt_mod = _load_qmt_bridge_module()
    fake_ctx = _FakeQmtContextInfo()

    def _two_stage_globals():
        g = fake_ctx.make_globals(qmt_mod)

        def passorder(op_type, order_type, account_id, stock_code, price_type, price, volume, strategy_name, quick_trade, user_order_id, ContextInfo):
            inst, exch = stock_code.split(".")
            # Stage 1: pre-report callback with empty m_strOrderSysID
            pending_obj = SimpleNamespace(
                m_strAccountID=account_id,
                m_strInstrumentID=inst,
                m_strExchangeID=exch,
                m_strInstrumentName="示例股票",
                m_nOrderID=0,
                m_strOrderSysID="",
                m_strInsertDate="20261224",
                m_strInsertTime="112136",
                m_nOffsetFlag=48,
                m_nVolumeTotalOriginal=volume,
                m_nPriceType=price_type,
                m_dLimitPrice=price,
                m_nVolumeTraded=0,
                m_dTradedPrice=0.0,
                m_nOrderStatus=48,
                m_strCancelInfo="pending",
                m_strOptName=strategy_name,
                m_strRemark=user_order_id,
            )
            qmt_mod.order_callback(ContextInfo, pending_obj)

            # Stage 2: counter-accepted callback arriving ~30ms later with real m_strOrderSysID
            def _emit_stage2():
                time.sleep(0.03)
                accepted_obj = SimpleNamespace(**vars(pending_obj))
                accepted_obj.m_strOrderSysID = "12066"
                accepted_obj.m_nOrderStatus = 50
                accepted_obj.m_strCancelInfo = "reported"
                fake_ctx.orders.append(accepted_obj)
                qmt_mod.order_callback(ContextInfo, accepted_obj)

            threading.Thread(target=_emit_stage2, daemon=True).start()

        g["passorder"] = passorder
        return g

    try:
        settings = _make_dev_bridge_settings(XTQuantBackend.EMBEDDED_PIPE)
        trader_mgr = TradingSessionManager(settings, TradingEventHub(), bridge_hub=hub)
        qmt_mod.init(
            fake_ctx,
            _two_stage_globals(),
            {
                "transport": "pipe",
                "pipe_name": r"\\.\pipe\unit_test_two_stage",
                "account_id": "sim_account_001",
                "poll_ms": 10,
                "pipe_connector": broker.connect,
            },
        )
        assert _wait_until(hub.is_connected, timeout=3.0)

        sess = trader_mgr.open_session(OpenSessionCommand(account_id="sim_account_001", account_type="STOCK"))
        sid = sess["session_id"]
        order = trader_mgr.submit_stock_order(
            SubmitStockOrderCommand(
                session_id=sid,
                stock_code="000001.SZ",
                side=23,
                price_type=11,
                volume=100,
                price=10.89,
                order_remark="two_stage_cid",
            )
        )
        assert order["order_sysid"] == "12066"
        assert order["order_status_code"] == 50
        assert order["order_remark"] == "two_stage_cid"
        assert trader_mgr.cancel_stock_order(CancelStockOrderCommand(session_id=sid, order_id=order["order_id"])) is True
        assert fake_ctx.cancelled_sysids == ["12066"]
        trader_mgr.shutdown()
    finally:
        qmt_mod.stop(fake_ctx)
        fake_ctx.close()
        hub.shutdown()
