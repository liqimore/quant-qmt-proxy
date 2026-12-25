"""Trading gateway backed by QMT normal-mode embedded Python bridge.

Implements the exact interface of ``XTTraderGateway`` so ``TradingSessionManager``
works seamlessly without MiniQMT (``xtquant.xttrader``) while keeping 100% parity
on gRPC/REST APIs, callbacks, and error semantics.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any, Callable
import uuid

from app.services.qmt_bridge_server import QmtBridgeHub
from app.services.xttrader_gateway import ACCOUNT_TYPE_MAP
from app.utils.logger import logger


TERMINAL_STATUS_CODES = {53, 54, 56, 57}


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value in (None, ""):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    if value in (None, ""):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _compose_stock_code(raw: dict[str, Any]) -> str:
    direct = str(raw.get("stock_code") or "").strip().upper()
    if direct and "." in direct:
        return direct
    inst = str(raw.get("m_strInstrumentID") or direct).strip().upper()
    exch = str(raw.get("m_strExchangeID") or "").strip().upper()
    if inst and exch and "." not in inst:
        return f"{inst}.{exch}"
    return inst


def _compose_datetime_str(date_val: Any, time_val: Any) -> str:
    d = str(date_val or "").strip()
    t = str(time_val or "").strip().replace(":", "")
    if d and t:
        t = t.zfill(6)
        return f"{d}{t}"
    return t or d


def _infer_order_side(raw: dict[str, Any]) -> int:
    if raw.get("order_type") in (23, 24):
        return int(raw["order_type"])
    # QMT COrderDetail / CDealDetail: m_nOffsetFlag == 48 (BUY/OPEN) or 49 (SELL/CLOSE);
    # m_nDirection == 48 (BUY/LONG) or 49 (SELL/SHORT). Also m_nOpType may be 23/24.
    op_type = _safe_int(raw.get("m_nOpType"), 0)
    if op_type in (23, 24):
        return op_type
    offset_flag = _safe_int(raw.get("m_nOffsetFlag"), 0)
    if offset_flag == 48:
        return 23
    if offset_flag == 49:
        return 24
    direction = _safe_int(raw.get("m_nDirection"), 0)
    if direction == 48:
        return 23
    if direction == 49:
        return 24
    return 0


def _to_asset_obj(raw: dict[str, Any], account_id: str) -> SimpleNamespace:
    market_value = _safe_float(
        raw.get("m_dInstrumentValue", raw.get("m_dStockValue", raw.get("market_value", 0.0)))
    )
    total_asset = _safe_float(
        raw.get("m_dBalance", raw.get("m_dAssetBalance", raw.get("total_asset", 0.0)))
    )
    return SimpleNamespace(
        account_id=str(raw.get("m_strAccountID") or raw.get("account_id") or account_id),
        cash=_safe_float(raw.get("m_dAvailable", raw.get("cash", 0.0))),
        frozen_cash=_safe_float(raw.get("m_dFrozenCash", raw.get("frozen_cash", 0.0))),
        market_value=market_value,
        total_asset=total_asset,
        fetch_balance=_safe_float(raw.get("m_dFetchBalance", raw.get("fetch_balance", 0.0))),
    )


def _to_position_obj(raw: dict[str, Any], account_id: str) -> SimpleNamespace:
    volume = _safe_int(raw.get("m_nVolume", raw.get("volume", 0)))
    open_price = _safe_float(raw.get("m_dOpenPrice", raw.get("open_price", 0.0)))
    avg_price = _safe_float(raw.get("m_dAvgPrice", raw.get("avg_price", open_price)))
    last_price = _safe_float(raw.get("m_dLastPrice", raw.get("m_dSettlementPrice", raw.get("last_price", 0.0))))
    market_value = _safe_float(raw.get("m_dMarketValue", raw.get("market_value", 0.0)))
    profit_rate = _safe_float(raw.get("m_dProfitRate", raw.get("profit_rate", 0.0)))
    if profit_rate == 0.0 and open_price > 0 and last_price > 0:
        profit_rate = (last_price - open_price) / open_price
    return SimpleNamespace(
        account_id=str(raw.get("m_strAccountID") or raw.get("account_id") or account_id),
        stock_code=_compose_stock_code(raw),
        instrument_name=str(raw.get("m_strInstrumentName") or raw.get("instrument_name") or ""),
        volume=volume,
        can_use_volume=_safe_int(raw.get("m_nCanUseVolume", raw.get("can_use_volume", 0))),
        frozen_volume=_safe_int(raw.get("m_nFrozenVolume", raw.get("frozen_volume", 0))),
        on_road_volume=_safe_int(raw.get("m_nOnRoadVolume", raw.get("on_road_volume", 0))),
        yesterday_volume=_safe_int(raw.get("m_nYesterdayVolume", raw.get("yesterday_volume", 0))),
        open_price=open_price,
        avg_price=avg_price,
        last_price=last_price,
        market_value=market_value,
        profit_rate=profit_rate,
        direction=str(raw.get("m_nDirection", raw.get("direction", "LONG"))),
        secu_account=str(raw.get("m_strAccountID") or raw.get("secu_account") or account_id),
    )


def _to_trade_obj(
    raw: dict[str, Any],
    account_id: str,
    order_id: int | str = "",
    order_remark: str | None = None,
) -> SimpleNamespace:
    sysid = str(raw.get("m_strOrderSysID") or raw.get("order_sysid") or "")
    resolved_remark = (
        order_remark
        if order_remark is not None
        else str(raw.get("m_strRemark") or raw.get("order_remark") or "")
    )
    return SimpleNamespace(
        account_id=str(raw.get("m_strAccountID") or raw.get("account_id") or account_id),
        stock_code=_compose_stock_code(raw),
        instrument_name=str(raw.get("m_strInstrumentName") or raw.get("instrument_name") or ""),
        order_type=_infer_order_side(raw),
        traded_id=str(raw.get("m_strTradeID") or raw.get("traded_id") or ""),
        traded_time=_compose_datetime_str(
            raw.get("m_strTradeDate"),
            raw.get("m_strTradeTime", raw.get("traded_time")),
        ),
        traded_price=_safe_float(raw.get("m_dPrice", raw.get("traded_price", 0.0))),
        traded_volume=_safe_int(raw.get("m_nVolume", raw.get("traded_volume", 0))),
        traded_amount=_safe_float(raw.get("m_dTradeAmount", raw.get("traded_amount", 0.0))),
        order_id=str(order_id or raw.get("m_nOrderID") or sysid),
        order_sysid=sysid,
        strategy_name=str(raw.get("m_strOptName") or raw.get("strategy_name") or ""),
        order_remark=resolved_remark,
        direction=str(raw.get("m_nDirection", raw.get("direction", ""))),
        offset_flag=str(raw.get("m_nOffsetFlag", raw.get("offset_flag", ""))),
        commission=_safe_float(raw.get("m_dComssion", raw.get("m_dCommission", raw.get("commission", 0.0)))),
        secu_account=str(raw.get("m_strAccountID") or raw.get("secu_account") or account_id),
    )


class _OrderAckWaiter:
    __slots__ = ("event", "order_id", "order_sysid", "fallback_order_id", "error_msg")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.order_id: int | None = None
        self.order_sysid: str = ""
        self.fallback_order_id: int | None = None
        self.error_msg: str | None = None


class EmbeddedTraderGateway:
    """Drop-in replacement for XTTraderGateway backed by QmtBridgeHub."""

    def __init__(
        self,
        bridge_hub: QmtBridgeHub,
        account_id: str,
        account_type: str = "STOCK",
        event_handler: Callable[[str, Any], None] | None = None,
        order_ack_timeout_seconds: float = 5.0,
    ):
        normalized_account_type = ACCOUNT_TYPE_MAP.get(account_type.upper())
        if not normalized_account_type:
            raise RuntimeError(f"不支持的账户类型: {account_type}")
        self._hub = bridge_hub
        self.account_id = account_id
        self.account_type = normalized_account_type
        self._event_handler = event_handler
        self._order_ack_timeout_seconds = max(0.5, float(order_ack_timeout_seconds))
        self._connected_flag = False
        self._unregister_listener: Callable[[], None] | None = None
        self._unregister_lifecycle: Callable[[], None] | None = None

        self._map_lock = threading.RLock()
        self._next_local_order_id = 100_000
        self._allocated_local_ids: set[int] = set()
        self._local_to_sysid: dict[int, str] = {}
        self._sysid_to_local: dict[str, int] = {}
        self._cid_to_local: dict[str, int] = {}
        self._cid_to_user_remark: dict[str, str] = {}
        self._pending_acks: dict[str, _OrderAckWaiter] = {}

    @property
    def connected(self) -> bool:
        return self._connected_flag and self._hub.is_connected()

    def connect(self) -> None:
        if not self._hub.is_connected():
            raise RuntimeError("QMT embedded bridge 尚未连接，请确认 QMT 模型交易中的桥接脚本已启动")
        self._hub.request(
            "bind_account",
            {"account_id": self.account_id, "account_type": self.account_type},
        )
        self._unregister_listener = self._hub.register_trade_listener(
            self.account_id,
            self._on_bridge_event,
        )
        self._unregister_lifecycle = self._hub.register_lifecycle_listener(
            on_connect=self._on_bridge_reconnected,
        )
        self._connected_flag = True
        logger.info(
            f"embedded trader gateway ready: backend={self._hub.backend_name}, account_id={self.account_id}, account_type={self.account_type}"
        )

    def _on_bridge_reconnected(self) -> None:
        if not self._connected_flag or not self._hub.is_connected():
            return
        try:
            self._hub.request(
                "bind_account",
                {"account_id": self.account_id, "account_type": self.account_type},
                timeout=5.0,
            )
            logger.info(
                f"re-bound account on QMT bridge reconnect: account_id={self.account_id}, account_type={self.account_type}"
            )
        except Exception as exc:
            logger.warning(
                f"failed to re-bind account on QMT bridge reconnect: account_id={self.account_id}, err={exc}"
            )

    def disconnect(self) -> None:
        self._connected_flag = False
        if self._unregister_lifecycle is not None:
            try:
                self._unregister_lifecycle()
            except Exception:
                pass
            self._unregister_lifecycle = None
        if self._unregister_listener is not None:
            try:
                self._unregister_listener()
            except Exception:
                pass
            self._unregister_listener = None
        with self._map_lock:
            waiters = list(self._pending_acks.values())
            self._pending_acks.clear()
        for waiter in waiters:
            waiter.error_msg = "gateway disconnected"
            waiter.event.set()
        logger.info(
            f"embedded trader gateway disconnected: account_id={self.account_id}, account_type={self.account_type}"
        )

    def ensure_connected(self) -> None:
        if not self.connected:
            raise RuntimeError("xttrader 尚未连接 (QMT embedded bridge disconnected)")

    def _resolve_display_remark(self, raw_remark: str) -> str:
        if not raw_remark:
            return ""
        with self._map_lock:
            if raw_remark in self._cid_to_user_remark:
                return self._cid_to_user_remark[raw_remark]
        return raw_remark

    def _allocate_local_order_id(self, order_sysid: str, raw_order_id: Any = None, raw_remark: str = "") -> int:
        with self._map_lock:
            if order_sysid and order_sysid in self._sysid_to_local:
                return self._sysid_to_local[order_sysid]
            is_tracked_cid = bool(raw_remark and raw_remark in self._cid_to_user_remark)
            if is_tracked_cid and raw_remark in self._cid_to_local:
                existing = self._cid_to_local[raw_remark]
                bound_sysid = self._local_to_sysid.get(existing, "")
                if not order_sysid or bound_sysid in ("", order_sysid):
                    if order_sysid and not bound_sysid:
                        self._local_to_sysid[existing] = order_sysid
                        self._sysid_to_local[order_sysid] = existing
                    return existing
            parsed_native = _safe_int(raw_order_id, 0)
            if parsed_native > 0 and parsed_native not in self._allocated_local_ids:
                local_id = parsed_native
            elif order_sysid.isdigit() and int(order_sysid) > 0 and int(order_sysid) not in self._allocated_local_ids:
                local_id = int(order_sysid)
            else:
                self._next_local_order_id += 1
                while self._next_local_order_id in self._allocated_local_ids:
                    self._next_local_order_id += 1
                local_id = self._next_local_order_id
            self._allocated_local_ids.add(local_id)
            if order_sysid:
                self._local_to_sysid[local_id] = order_sysid
                self._sysid_to_local[order_sysid] = local_id
            if is_tracked_cid and raw_remark not in self._cid_to_local:
                self._cid_to_local[raw_remark] = local_id
            return local_id

    def _to_order_obj(self, raw: dict[str, Any]) -> SimpleNamespace:
        sysid = str(raw.get("m_strOrderSysID") or raw.get("order_sysid") or "")
        raw_remark = str(raw.get("m_strRemark") or raw.get("order_remark") or "")
        local_id = self._allocate_local_order_id(sysid, raw.get("m_nOrderID", raw.get("order_id")), raw_remark)
        return SimpleNamespace(
            account_id=str(raw.get("m_strAccountID") or raw.get("account_id") or self.account_id),
            stock_code=_compose_stock_code(raw),
            instrument_name=str(raw.get("m_strInstrumentName") or raw.get("instrument_name") or ""),
            order_id=local_id,
            order_sysid=sysid,
            order_time=_compose_datetime_str(
                raw.get("m_strInsertDate"),
                raw.get("m_strInsertTime", raw.get("order_time")),
            ),
            order_type=_infer_order_side(raw),
            order_volume=_safe_int(raw.get("m_nVolumeTotalOriginal", raw.get("order_volume", 0))),
            price_type=_safe_int(raw.get("m_nPriceType", raw.get("price_type", 0))),
            price=_safe_float(raw.get("m_dLimitPrice", raw.get("price", 0.0))),
            traded_volume=_safe_int(raw.get("m_nVolumeTraded", raw.get("traded_volume", 0))),
            traded_price=_safe_float(raw.get("m_dTradedPrice", raw.get("traded_price", 0.0))),
            order_status=_safe_int(raw.get("m_nOrderStatus", raw.get("order_status", 0))),
            status_msg=str(raw.get("m_strCancelInfo") or raw.get("m_strOrderStatusMsg") or raw.get("status_msg") or ""),
            strategy_name=str(raw.get("m_strOptName") or raw.get("strategy_name") or ""),
            order_remark=self._resolve_display_remark(raw_remark),
            direction=str(raw.get("m_nDirection", raw.get("direction", ""))),
            offset_flag=str(raw.get("m_nOffsetFlag", raw.get("offset_flag", ""))),
            secu_account=str(raw.get("m_strAccountID") or raw.get("secu_account") or self.account_id),
        )

    def _on_bridge_event(self, event_type: str, payload: Any) -> None:
        if event_type == "disconnected":
            if self._event_handler is not None:
                self._event_handler("disconnected", None)
            with self._map_lock:
                waiters = list(self._pending_acks.values())
                self._pending_acks.clear()
            for waiter in waiters:
                waiter.error_msg = "QMT embedded bridge disconnected"
                waiter.event.set()
            return

        raw = payload if isinstance(payload, dict) else {}
        if event_type == "stock_asset":
            obj = _to_asset_obj(raw, self.account_id)
            if self._event_handler is not None:
                self._event_handler("stock_asset", obj)
            return

        if event_type == "stock_position":
            obj = _to_position_obj(raw, self.account_id)
            if self._event_handler is not None:
                self._event_handler("stock_position", obj)
            return

        if event_type == "stock_order":
            raw_remark = str(raw.get("m_strRemark") or raw.get("order_remark") or "")
            obj = self._to_order_obj(raw)
            # Deliver event to TradingSessionManager BEFORE waking waiter so
            # session.orders[order_id] already contains the real order_sysid.
            if self._event_handler is not None:
                self._event_handler("stock_order", obj)
            if raw_remark:
                with self._map_lock:
                    waiter = self._pending_acks.get(raw_remark)
                if waiter is not None:
                    if obj.order_sysid or int(obj.order_status) in TERMINAL_STATUS_CODES:
                        waiter.order_id = int(obj.order_id)
                        waiter.order_sysid = obj.order_sysid
                        waiter.event.set()
                    else:
                        waiter.fallback_order_id = int(obj.order_id)
            return

        if event_type == "stock_trade":
            sysid = str(raw.get("m_strOrderSysID") or raw.get("order_sysid") or "")
            raw_remark = str(raw.get("m_strRemark") or raw.get("order_remark") or "")
            mapped_order_id = (
                self._allocate_local_order_id(sysid, raw.get("m_nOrderID"), raw_remark)
                if (sysid or raw_remark)
                else ""
            )
            obj = _to_trade_obj(
                raw,
                self.account_id,
                order_id=mapped_order_id,
                order_remark=self._resolve_display_remark(raw_remark),
            )
            if self._event_handler is not None:
                self._event_handler("stock_trade", obj)
            return

        if event_type == "order_error":
            err_msg = str(raw.get("error_msg") or raw.get("err") or "QMT order error")
            raw_remark = str(raw.get("order_remark") or raw.get("userOrderId") or "")
            if raw_remark:
                with self._map_lock:
                    waiter = self._pending_acks.get(raw_remark)
                if waiter is not None:
                    waiter.error_msg = err_msg
                    waiter.event.set()
            obj = SimpleNamespace(
                account_id=str(raw.get("account_id") or self.account_id),
                order_id=str(raw.get("order_id") or ""),
                error_id=_safe_int(raw.get("error_id"), -1),
                error_msg=err_msg,
                strategy_name=str(raw.get("strategy_name") or ""),
                order_remark=self._resolve_display_remark(raw_remark),
            )
            if self._event_handler is not None:
                self._event_handler("order_error", obj)
            return

        if event_type == "cancel_error":
            obj = SimpleNamespace(
                account_id=str(raw.get("account_id") or self.account_id),
                order_id=str(raw.get("order_id") or ""),
                order_sysid=str(raw.get("order_sysid") or ""),
                error_id=_safe_int(raw.get("error_id"), -1),
                error_msg=str(raw.get("error_msg") or raw.get("err") or "QMT cancel error"),
            )
            if self._event_handler is not None:
                self._event_handler("cancel_error", obj)
            return

        if event_type == "account_status":
            obj = SimpleNamespace(
                account_id=str(raw.get("account_id") or self.account_id),
                account_type=_safe_int(raw.get("account_type"), 0),
                status=_safe_int(raw.get("status"), 0),
            )
            if self._event_handler is not None:
                self._event_handler("account_status", obj)

    def order_stock(
        self,
        stock_code: str,
        order_type: int,
        order_volume: int,
        price_type: int,
        price: float,
        strategy_name: str = "",
        order_remark: str = "",
    ) -> int:
        self.ensure_connected()
        # Always generate a unique per-submission correlation ID independent of the caller's
        # order_remark so repeated/concurrent submissions with the same remark never collide.
        user_remark = (order_remark or "").strip()
        correlation_id = f"qmtb_{uuid.uuid4().hex[:12]}"
        waiter = _OrderAckWaiter()
        with self._map_lock:
            self._pending_acks[correlation_id] = waiter
            self._cid_to_user_remark[correlation_id] = user_remark
            if len(self._cid_to_user_remark) > 10_000:
                oldest_cid = next(iter(self._cid_to_user_remark))
                if oldest_cid != correlation_id:
                    self._cid_to_user_remark.pop(oldest_cid, None)
                    self._cid_to_local.pop(oldest_cid, None)

        try:
            self._hub.request(
                "passorder",
                {
                    "op_type": int(order_type),
                    "order_type": 1101,
                    "account_id": self.account_id,
                    "stock_code": stock_code,
                    "price_type": int(price_type),
                    "price": float(price),
                    "volume": int(order_volume),
                    "strategy_name": strategy_name or "qmt_proxy",
                    "quick_trade": 2,
                    "user_order_id": correlation_id,
                },
            )
            ack_received = waiter.event.wait(timeout=self._order_ack_timeout_seconds)
        finally:
            with self._map_lock:
                self._pending_acks.pop(correlation_id, None)

        if waiter.error_msg is not None:
            raise RuntimeError(f"QMT passorder rejected: {waiter.error_msg}")
        if ack_received and waiter.order_id and waiter.order_id > 0:
            return waiter.order_id

        # Fallback: query ORDER list once to catch callbacks missed or delayed
        try:
            self.query_stock_orders(cancelable_only=False)
            with self._map_lock:
                matched_local_id = self._cid_to_local.get(correlation_id)
            if matched_local_id and matched_local_id > 0:
                return int(matched_local_id)
        except Exception as exc:
            logger.warning(f"fallback ORDER query after passorder timeout failed: {exc}")

        if waiter.fallback_order_id and waiter.fallback_order_id > 0:
            return int(waiter.fallback_order_id)

        raise RuntimeError(
            f"QMT passorder ack timed out after {self._order_ack_timeout_seconds:.1f}s (user_order_id={correlation_id})"
        )

    def cancel_order_stock(self, order_id: int) -> int:
        self.ensure_connected()
        with self._map_lock:
            order_sysid = self._local_to_sysid.get(int(order_id), "")
        if not order_sysid:
            # Refresh order table from QMT once in case proxy restarted
            for item in self.query_stock_orders(cancelable_only=False):
                if int(item.order_id) == int(order_id) and item.order_sysid:
                    order_sysid = item.order_sysid
                    break
        if not order_sysid:
            raise RuntimeError(f"无法找到 order_id={order_id} 对应的柜台合同号 m_strOrderSysID")
        return self.cancel_order_stock_sysid("", order_sysid)

    def cancel_order_stock_sysid(self, market: str | int, order_sysid: str) -> int:
        self.ensure_connected()
        result = self._hub.request(
            "cancel",
            {
                "order_sysid": str(order_sysid),
                "account_id": self.account_id,
                "account_type": self.account_type,
            },
        )
        if isinstance(result, dict):
            accepted = result.get("accepted", True)
            return 0 if accepted else -1
        return 0

    def query_stock_asset(self) -> Any:
        self.ensure_connected()
        data = self._hub.request(
            "query_trade_detail",
            {
                "account_id": self.account_id,
                "account_type": self.account_type,
                "datatype": "ACCOUNT",
            },
        )
        items = (data or {}).get("items") or []
        if not items:
            return None
        return _to_asset_obj(items[0], self.account_id)

    def query_stock_positions(self) -> Any:
        self.ensure_connected()
        data = self._hub.request(
            "query_trade_detail",
            {
                "account_id": self.account_id,
                "account_type": self.account_type,
                "datatype": "POSITION",
            },
        )
        items = (data or {}).get("items") or []
        return [_to_position_obj(item, self.account_id) for item in items]

    def query_stock_orders(self, cancelable_only: bool = False) -> Any:
        self.ensure_connected()
        data = self._hub.request(
            "query_trade_detail",
            {
                "account_id": self.account_id,
                "account_type": self.account_type,
                "datatype": "ORDER",
            },
        )
        items = (data or {}).get("items") or []
        orders = [self._to_order_obj(item) for item in items]
        if cancelable_only:
            return [o for o in orders if int(o.order_status) not in TERMINAL_STATUS_CODES]
        return orders

    def query_stock_trades(self) -> Any:
        self.ensure_connected()
        data = self._hub.request(
            "query_trade_detail",
            {
                "account_id": self.account_id,
                "account_type": self.account_type,
                "datatype": "DEAL",
            },
        )
        items = (data or {}).get("items") or []
        trades = []
        for raw in items:
            sysid = str(raw.get("m_strOrderSysID") or raw.get("order_sysid") or "")
            raw_remark = str(raw.get("m_strRemark") or raw.get("order_remark") or "")
            local_id = (
                self._allocate_local_order_id(sysid, raw.get("m_nOrderID"), raw_remark)
                if (sysid or raw_remark)
                else ""
            )
            trades.append(
                _to_trade_obj(
                    raw,
                    self.account_id,
                    order_id=local_id,
                    order_remark=self._resolve_display_remark(raw_remark),
                )
            )
        return trades
