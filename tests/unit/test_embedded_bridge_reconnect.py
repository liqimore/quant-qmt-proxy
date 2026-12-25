import threading
import time
from typing import Any

from app.config import Settings, XTQuantBackend, XTQuantMode
from app.services.contracts import QuoteSubscriptionSpec
from app.services.embedded_trader_gateway import EmbeddedTraderGateway
from app.services.qmt_bridge_server import QmtBridgeHub
from app.services.xtdata_gateway import XtDataGateway
from app.services.xtdata_subscription_hub import XtDataSubscriptionHub


class _FakeReconnectBridgeHub(QmtBridgeHub):
    def __init__(self) -> None:
        super().__init__(backend_name="embedded_pipe")
        self._connected = True
        self._next_sub_id = 100
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def start(self) -> None:
        self._started = True

    def shutdown(self) -> None:
        self._stopped.set()

    def is_connected(self) -> bool:
        return self._connected

    def request(self, op: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        self.requests.append((op, dict(params or {})))
        if op == "subscribe_quote":
            self._next_sub_id += 1
            return {"sub_id": self._next_sub_id}
        if op == "bind_account":
            return {"ok": True}
        return {"ok": True}

    def simulate_qmt_restart(self) -> None:
        self._connected = False
        self._notify_disconnected()
        self._connected = True
        self._notify_connected_async()


def test_bridge_reconnect_resubscribes_quotes_and_rebinds_account() -> None:
    settings = Settings()
    settings.xtquant.mode = XTQuantMode.DEV
    settings.xtquant.backend = XTQuantBackend.EMBEDDED_PIPE

    bridge = _FakeReconnectBridgeHub()
    data_gw = XtDataGateway(settings, bridge_hub=bridge)
    sub_hub = XtDataSubscriptionHub(settings, data_gw, bridge_hub=bridge)
    trader_gw = EmbeddedTraderGateway(bridge_hub=bridge, account_id="99012774", account_type="STOCK")

    try:
        trader_gw.connect()
        sub_id = sub_hub.create_persistent_quote_subscription(
            QuoteSubscriptionSpec(symbols=["002312.SZ", "159740.SZ"], period="tick")
        )
        info_before = sub_hub.get_subscription_info(sub_id)
        assert info_before is not None
        old_subids = list(info_before["native_subids"])
        assert old_subids == [101, 102]

        received: list[dict[str, Any]] = []
        stop = threading.Event()

        def consume() -> None:
            for item in sub_hub.stream_blocking(sub_id, stop_checker=lambda: not stop.is_set()):
                received.append(item)

        t = threading.Thread(target=consume, daemon=True)
        t.start()
        time.sleep(0.05)

        # Simulate 08:51 QMT restart -> disconnect -> reconnect new instance!
        bridge.simulate_qmt_restart()
        deadline = time.time() + 3.0
        new_subids: list[int] = []
        while time.time() < deadline:
            info_after = sub_hub.get_subscription_info(sub_id)
            if info_after and info_after["native_subids"] and info_after["native_subids"] != old_subids:
                new_subids = list(info_after["native_subids"])
                break
            time.sleep(0.05)

        assert new_subids == [103, 104], f"expected re-subscribed subids [103, 104], got {new_subids}"

        # Verify bind_account was called twice (initial connect + reconnect)
        bind_calls = [r for r in bridge.requests if r[0] == "bind_account"]
        assert len(bind_calls) == 2, f"expected 2 bind_account calls, got {bind_calls}"

        # Verify ticks pushed under the NEW sub_id flow seamlessly to the SAME open consumer!
        bridge._dispatch_event(
            {
                "type": "event",
                "event_type": "quote",
                "sub_id": 103,
                "data": {"002312.SZ": {"lastPrice": 6.55, "volume": 12345}},
            }
        )
        deadline = time.time() + 2.0
        while time.time() < deadline and not received:
            time.sleep(0.02)
        stop.set()
        t.join(timeout=2.0)

        assert len(received) == 1
        assert received[0]["symbol"] == "002312.SZ"
        assert received[0]["data"]["last_price"] == 6.55
    finally:
        trader_gw.disconnect()
        sub_hub.shutdown()
