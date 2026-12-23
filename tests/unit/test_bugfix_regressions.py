from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pandas as pd
import pytest

import app.services.trading_session_manager as manager_module
import app.services.xtdata_gateway as xtdata_gateway_module
import app.services.xtdata_subscription_hub as subscription_hub_module
from app.config import Settings, XTQuantMode
from app.grpc_services.health_grpc_service import HealthGrpcService
from app.grpc_services.trading_grpc_service import TradingGrpcService
from app.services.contracts import (
    CancelStockOrderCommand,
    KlineHistoryQuery,
    OpenSessionCommand,
    QuoteSubscriptionSpec,
    SubmitStockOrderCommand,
    TradingCalendarQuery,
)
from app.services.trading_event_hub import TradingEventHub
from app.services.trading_session_manager import TradingSessionManager
from app.services.xtdata_gateway import XtDataGateway, to_epoch_ms
from app.services.xtdata_subscription_hub import XtDataSubscriptionHub
from app.services.xttrader_gateway import TraderCallbackBridge
from app.utils import logger as logger_module
from app.utils.exceptions import DataServiceException, TradingServiceException
from generated import health_pb2


def _sim_account() -> dict:
    return {
        "name": "sim-dev",
        "account_id": "SIM-001",
        "account_type": "STOCK",
        "account_kind": "simulated",
        "allowed_modes": ["dev"],
        "enabled": True,
    }


def _dev_settings(*, max_sessions: int = 20) -> Settings:
    return Settings(
        xtquant={
            "mode": "dev",
            "data": {"qmt_userdata_path": "C:/fake-qmt", "max_queue_size": 4},
            "trading": {"accounts": [_sim_account()], "max_sessions": max_sessions},
        }
    )


def _mock_settings(*, max_sessions: int = 20) -> Settings:
    return Settings(
        xtquant={
            "mode": "mock",
            "data": {"max_queue_size": 4, "max_subscriptions": 10},
            "trading": {"max_sessions": max_sessions},
        }
    )


class _StubGateway:
    def __init__(self, qmt_userdata_path: str, account_id: str, account_type: str = "STOCK", event_handler=None):
        self.account_id = account_id
        self.event_handler = event_handler
        self.connected = False
        self.order_return_value = 9001
        self.cancel_return_value = 0
        self.asset_value = SimpleNamespace(
            account_id=account_id,
            cash=100000.0,
            frozen_cash=0.0,
            market_value=50000.0,
            total_asset=150000.0,
            fetch_balance=100000.0,
        )
        self.orders_return: list[object] = []

    def connect(self):
        self.connected = True

    def disconnect(self):
        self.connected = False

    def query_stock_asset(self):
        return self.asset_value

    def query_stock_positions(self):
        return []

    def query_stock_orders(self, cancelable_only: bool = False):
        return list(self.orders_return)

    def query_stock_trades(self):
        return []

    def order_stock(self, **kwargs) -> int:
        return self.order_return_value

    def cancel_order_stock(self, order_id: int) -> int:
        return self.cancel_return_value

    def cancel_order_stock_sysid(self, market: int, order_sysid: str) -> int:
        return self.cancel_return_value


# ---------------------------------------------------------------------------
# P0: Trading safety fixes
# ---------------------------------------------------------------------------

def test_p0_submit_order_fails_when_xttrader_returns_non_positive_order_id(monkeypatch):
    class FailingOrderGateway(_StubGateway):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.order_return_value = -1

    monkeypatch.setattr(manager_module, "XTTraderGateway", FailingOrderGateway)
    monkeypatch.setattr(manager_module, "XTQUANT_TRADER_AVAILABLE", True)

    mgr = TradingSessionManager(_dev_settings(), TradingEventHub())
    sid = mgr.open_session(OpenSessionCommand(account_id="SIM-001"))["session_id"]

    with pytest.raises(TradingServiceException) as exc:
        mgr.submit_stock_order(
            SubmitStockOrderCommand(
                session_id=sid,
                stock_code="000001.SZ",
                side=23,
                price_type=11,
                volume=100,
                price=10.5,
            )
        )
    assert exc.value.error_code == "ORDER_SUBMIT_FAILED"
    assert "-1" not in mgr._sessions[sid].orders


@pytest.mark.parametrize(
    "kwargs, expected_code",
    [
        ({"stock_code": "1234", "side": 23, "price_type": 11, "volume": 100, "price": 10.5}, "INVALID_STOCK_CODE"),
        ({"stock_code": "000001.SZ", "side": 0, "price_type": 11, "volume": 100, "price": 10.5}, "INVALID_ORDER_SIDE"),
        ({"stock_code": "000001.SZ", "side": 23, "price_type": 11, "volume": 0, "price": 10.5}, "INVALID_ORDER_VOLUME"),
        ({"stock_code": "000001.SZ", "side": 23, "price_type": 11, "volume": -100, "price": 10.5}, "INVALID_ORDER_VOLUME"),
        ({"stock_code": "000001.SZ", "side": 23, "price_type": 0, "volume": 100, "price": 10.5}, "INVALID_PRICE_TYPE"),
        ({"stock_code": "000001.SZ", "side": 23, "price_type": 11, "volume": 100, "price": 0.0}, "INVALID_ORDER_PRICE"),
        ({"stock_code": "000001.SZ", "side": 23, "price_type": 11, "volume": 100, "price": -5.0}, "INVALID_ORDER_PRICE"),
        ({"stock_code": "000001.SZ", "side": 23, "price_type": 11, "volume": 100, "price": float("nan")}, "INVALID_ORDER_PRICE"),
    ],
)
def test_p0_submit_order_validates_all_parameters(kwargs, expected_code):
    mgr = TradingSessionManager(_mock_settings(), TradingEventHub())
    sid = mgr.open_session(OpenSessionCommand(account_id="mock-acc"))["session_id"]

    with pytest.raises(TradingServiceException) as exc:
        mgr.submit_stock_order(SubmitStockOrderCommand(session_id=sid, **kwargs))
    assert exc.value.error_code == expected_code


def test_p0_query_stock_asset_none_raises_instead_of_returning_zeros(monkeypatch):
    monkeypatch.setattr(manager_module, "XTTraderGateway", _StubGateway)
    monkeypatch.setattr(manager_module, "XTQUANT_TRADER_AVAILABLE", True)

    mgr = TradingSessionManager(_dev_settings(), TradingEventHub())
    sid = mgr.open_session(OpenSessionCommand(account_id="SIM-001"))["session_id"]
    mgr._sessions[sid].gateway.asset_value = None

    with pytest.raises(TradingServiceException) as exc:
        mgr.get_stock_asset(sid)
    assert exc.value.error_code == "ASSET_UNAVAILABLE"


def test_p0_real_cancel_does_not_fabricate_terminal_cancelled_status(monkeypatch):
    monkeypatch.setattr(manager_module, "XTTraderGateway", _StubGateway)
    monkeypatch.setattr(manager_module, "XTQUANT_TRADER_AVAILABLE", True)

    mgr = TradingSessionManager(_dev_settings(), TradingEventHub())
    sid = mgr.open_session(OpenSessionCommand(account_id="SIM-001"))["session_id"]
    order = mgr.submit_stock_order(
        SubmitStockOrderCommand(
            session_id=sid,
            stock_code="000001.SZ",
            side=23,
            price_type=11,
            volume=100,
            price=10.5,
        )
    )
    assert mgr.cancel_stock_order(CancelStockOrderCommand(session_id=sid, order_id=order["order_id"])) is True
    # Must remain submitted until broker async callback confirms terminal cancellation
    assert mgr._sessions[sid].orders[order["order_id"]]["order_status_code"] == 50


def test_p0_non_numeric_order_id_cancel_raises_structured_exception(monkeypatch):
    monkeypatch.setattr(manager_module, "XTTraderGateway", _StubGateway)
    monkeypatch.setattr(manager_module, "XTQUANT_TRADER_AVAILABLE", True)

    mgr = TradingSessionManager(_dev_settings(), TradingEventHub())
    sid = mgr.open_session(OpenSessionCommand(account_id="SIM-001"))["session_id"]

    with pytest.raises(TradingServiceException) as exc:
        mgr.cancel_stock_order(CancelStockOrderCommand(session_id=sid, order_id="not-a-number"))
    assert exc.value.error_code == "INVALID_ORDER_ID"


# ---------------------------------------------------------------------------
# P0/P1: Market data NaN / None / timestamps / lowercase / reconnect fixes
# ---------------------------------------------------------------------------

def test_p0_normalize_tick_none_never_fabricates_mock_price():
    gw = XtDataGateway(_mock_settings())
    tick = gw._normalize_tick_payload(None)
    assert tick["last_price"] == 0.0
    assert tick["time_ms"] == 0
    assert tick["bid_price"] == []
    assert tick["ask_price"] == []


def test_p0_full_tick_snapshot_skips_none_entries_in_real_mode(monkeypatch):
    monkeypatch.setattr(XtDataGateway, "_try_initialize", lambda self: setattr(self, "_initialized", True))
    gw = XtDataGateway(_dev_settings())

    class DummyXtData:
        @staticmethod
        def get_full_tick(symbols):
            return {"000001.SZ": {"lastPrice": 10.5, "time": 1734931200000}, "999999.SZ": None}

    monkeypatch.setattr(xtdata_gateway_module, "xtdata", DummyXtData())
    snaps = gw.get_full_tick_snapshot(["000001.sz", "999999.sz"])
    assert len(snaps) == 1
    assert snaps[0]["symbol"] == "000001.SZ"
    assert snaps[0]["tick"]["last_price"] == 10.5


def test_p1_kline_history_handles_nan_and_lowercase_symbols_without_crashing():
    gw = XtDataGateway(_mock_settings())
    df_vol = pd.DataFrame({"20261222": [float("nan")]}, index=["000001.SZ"])
    df_close = pd.DataFrame({"20261222": [float("nan")]}, index=["000001.SZ"])

    items = gw._format_kline_history({"volume": df_vol, "close": df_close}, ["000001.sz"], ["volume", "close"])
    assert len(items) == 1
    assert items[0]["symbol"] == "000001.SZ"
    assert items[0]["bars"][0]["volume"] == 0
    assert items[0]["bars"][0]["close"] == 0.0
    # Must serialize strictly as valid JSON (no NaN)
    json.dumps(items, allow_nan=False)


def test_p2_to_epoch_ms_returns_zero_on_missing_and_mock_handles_14char_start_time():
    assert to_epoch_ms(0) == 0
    assert to_epoch_ms(None) == 0
    assert to_epoch_ms(float("nan")) == 0
    assert to_epoch_ms("invalid") == 0
    assert to_epoch_ms("20261222093000") > 0

    gw = XtDataGateway(_mock_settings())
    res = gw.get_kline_history(KlineHistoryQuery(symbols=["000001.sz"], period="1m", start_time="20261222093000"))
    assert res[0]["symbol"] == "000001.SZ"
    assert len(res[0]["bars"]) == 5


def test_p1_xtdata_ensure_ready_detects_disconnected_client(monkeypatch):
    monkeypatch.setattr(XtDataGateway, "_try_initialize", lambda self: setattr(self, "_initialized", True))
    gw = XtDataGateway(_dev_settings())

    class DeadClient:
        def is_connected(self):
            return False

    class DummyXtData:
        @staticmethod
        def get_client():
            return DeadClient()

    monkeypatch.setattr(xtdata_gateway_module, "xtdata", DummyXtData())
    monkeypatch.setattr(xtdata_gateway_module, "XTQUANT_DATA_AVAILABLE", True)
    assert gw.is_ready() is False


def test_p2_feature_not_supported_does_not_swallow_generic_errorid(monkeypatch):
    monkeypatch.setattr(XtDataGateway, "_try_initialize", lambda self: setattr(self, "_initialized", True))
    gw = XtDataGateway(_dev_settings())

    class DummyXtData:
        @staticmethod
        def get_trading_calendar(*args, **kwargs):
            raise RuntimeError("ErrorID: 200003 timeout")

    monkeypatch.setattr(xtdata_gateway_module, "xtdata", DummyXtData())
    with pytest.raises(DataServiceException) as exc:
        gw.get_trading_calendar(TradingCalendarQuery(market="SH", start_time="20250101", end_time="20250131"))
    assert exc.value.error_code == "XTDATA_UNAVAILABLE"


# ---------------------------------------------------------------------------
# P1: Order cache, session limits, disconnect propagation, stream lifecycle
# ---------------------------------------------------------------------------

def test_p1_get_stock_orders_cancelable_only_preserves_cache_and_filters_mock(monkeypatch):
    # Mock mode filtering
    mock_mgr = TradingSessionManager(_mock_settings(), TradingEventHub())
    msid = mock_mgr.open_session(OpenSessionCommand(account_id="mock-acc"))["session_id"]
    o1 = mock_mgr.submit_stock_order(
        SubmitStockOrderCommand(session_id=msid, stock_code="000001.SZ", side=23, price_type=11, volume=100, price=10.5)
    )
    o2 = mock_mgr.submit_stock_order(
        SubmitStockOrderCommand(session_id=msid, stock_code="510300.SH", side=23, price_type=11, volume=100, price=3.85)
    )
    mock_mgr.cancel_stock_order(CancelStockOrderCommand(session_id=msid, order_id=o1["order_id"]))
    cancelable = mock_mgr.get_stock_orders(msid, cancelable_only=True)
    assert [o["order_id"] for o in cancelable] == [o2["order_id"]]

    # Real mode cache preservation
    monkeypatch.setattr(manager_module, "XTTraderGateway", _StubGateway)
    monkeypatch.setattr(manager_module, "XTQUANT_TRADER_AVAILABLE", True)
    dev_mgr = TradingSessionManager(_dev_settings(), TradingEventHub())
    dsid = dev_mgr.open_session(OpenSessionCommand(account_id="SIM-001"))["session_id"]
    submitted = dev_mgr.submit_stock_order(
        SubmitStockOrderCommand(session_id=dsid, stock_code="000001.SZ", side=23, price_type=11, volume=100, price=10.5)
    )
    dev_mgr._sessions[dsid].gateway.orders_return = []
    assert dev_mgr.get_stock_orders(dsid, cancelable_only=True) == []
    assert submitted["order_id"] in dev_mgr._sessions[dsid].orders


def test_p1_disconnect_callback_marks_disconnected_and_notifies_stream(monkeypatch):
    monkeypatch.setattr(manager_module, "XTTraderGateway", _StubGateway)
    monkeypatch.setattr(manager_module, "XTQUANT_TRADER_AVAILABLE", True)

    hub = TradingEventHub()
    mgr = TradingSessionManager(_dev_settings(), hub)
    sid = mgr.open_session(OpenSessionCommand(account_id="SIM-001"))["session_id"]
    stream = mgr.stream_events(sid, stop_checker=lambda: True)

    disconnected_flag = {"val": False}
    bridge = TraderCallbackBridge(
        event_handler=lambda et, payload: mgr._handle_gateway_event(sid, et, payload),
        on_disconnected_cb=lambda: disconnected_flag.__setitem__("val", True),
    )
    bridge.on_disconnected()
    assert disconnected_flag["val"] is True

    ev = next(stream)
    stream.close()
    assert ev["event_type"] == "account_status"
    assert ev["payload"]["status_code"] == -1

    # Disconnected gateway fails fast with TRADER_NOT_CONNECTED
    mgr._sessions[sid].gateway.connected = False
    with pytest.raises(TradingServiceException) as exc:
        mgr.get_stock_positions(sid)
    assert exc.value.error_code == "TRADER_NOT_CONNECTED"

    health = HealthGrpcService(trading_manager=mgr)
    resp = health.Check(health_pb2.HealthCheckRequest(service="trading"), context=None)
    assert resp.status == health_pb2.HealthCheckResponse.NOT_SERVING


def test_p1_stream_trading_events_closes_consumer_on_generator_close():
    mgr = TradingSessionManager(_mock_settings(), TradingEventHub())
    sid = mgr.open_session(OpenSessionCommand(account_id="mock-acc"))["session_id"]
    svc = TradingGrpcService(mgr)
    ctx = SimpleNamespace(is_active=lambda: True)

    gen = svc.StreamTradingEvents(SimpleNamespace(session_id=sid), ctx)
    t = threading.Thread(
        target=lambda: (
            time.sleep(0.05),
            mgr.submit_stock_order(
                SubmitStockOrderCommand(
                    session_id=sid, stock_code="000001.SZ", side=23, price_type=11, volume=100, price=10.5
                )
            ),
        ),
        daemon=True,
    )
    t.start()
    next(gen)
    t.join(timeout=1.0)
    assert len(mgr.event_hub._consumers.get(sid, {})) == 1
    gen.close()
    assert len(mgr.event_hub._consumers.get(sid, {})) == 0


def test_p1_max_sessions_enforced():
    mgr = TradingSessionManager(_mock_settings(max_sessions=2), TradingEventHub())
    mgr.open_session(OpenSessionCommand(account_id="a1"))
    mgr.open_session(OpenSessionCommand(account_id="a2"))
    with pytest.raises(TradingServiceException) as exc:
        mgr.open_session(OpenSessionCommand(account_id="a3"))
    assert exc.value.error_code == "MAX_SESSIONS_EXCEEDED"


def test_p1_subscription_partial_rollback_and_replay_and_delete_unblocks(monkeypatch):
    unsubscribed: list[int] = []
    replayed_callbacks = []

    class FakeXtData:
        @staticmethod
        def subscribe_quote2(stock_code, callback=None, count=0, **kwargs):
            if stock_code == "BAD.SZ":
                return -1
            if count > 0 and callback is not None:
                # Immediately replay synchronously before subscribe_quote2 even returns!
                callback({stock_code: [{"time": "20261222093100", "open": 6.6, "close": 6.7, "volume": 100}]})
                replayed_callbacks.append(stock_code)
            return 101

        @staticmethod
        def unsubscribe_quote(subid):
            unsubscribed.append(subid)

    monkeypatch.setattr(XtDataGateway, "_try_initialize", lambda self: setattr(self, "_initialized", True))
    monkeypatch.setattr(subscription_hub_module, "xtdata", FakeXtData)
    monkeypatch.setattr(subscription_hub_module, "XTQUANT_DATA_AVAILABLE", True)

    settings = _dev_settings()
    gw = XtDataGateway(settings)
    hub = XtDataSubscriptionHub(settings, gw)
    monkeypatch.setattr(hub, "_start_runtime_if_needed", lambda: None)

    # 1) Partial rollback must unsubscribe already-registered subid 101
    with pytest.raises(DataServiceException):
        hub.create_persistent_quote_subscription(QuoteSubscriptionSpec(symbols=["000001.SZ", "BAD.SZ"], period="tick"))
    assert unsubscribed == [101]

    # 2) Ephemeral quote stream with count > 0 must NOT lose immediate synchronous replay bars
    ephemeral = hub.stream_ephemeral_quote(QuoteSubscriptionSpec(symbols=["000001.SZ"], period="1m", count=1))
    first = next(ephemeral)
    ephemeral.close()
    assert first["symbol"] == "000001.SZ"
    assert first["data"]["close"] == 6.7

    # 3) delete_subscription must immediately unblock stream_blocking
    sub_id = hub.create_persistent_quote_subscription(QuoteSubscriptionSpec(symbols=["000001.SZ"], period="tick"))
    exited = threading.Event()

    def consume():
        for _ in hub.stream_blocking(sub_id, stop_checker=lambda: True):
            pass
        exited.set()

    worker = threading.Thread(target=consume, daemon=True)
    worker.start()
    time.sleep(0.1)
    hub.delete_subscription(sub_id)
    assert exited.wait(timeout=1.5) is True


def test_p2_configure_logging_removes_default_loguru_stderr_handler(tmp_path):
    logger_module._configured_signature = None
    logger_module._configured_sink_ids.clear()
    logger_module.configure_logging(
        log_file=str(tmp_path / "app.log"),
        error_log_file=str(tmp_path / "err.log"),
        console_output=False,
    )
    # Only the 2 file sinks should exist (default handler 0 removed)
    assert len(logger_module.logger._core.handlers) == 2
