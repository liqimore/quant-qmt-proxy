from __future__ import annotations

import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator

from app.config import AccountKind, Settings, XTQuantBackend, XTQuantMode, XTQuantTradingAccountConfig
from app.services.contracts import CancelStockOrderCommand, OpenSessionCommand, SubmitStockOrderCommand
from app.services.embedded_trader_gateway import EmbeddedTraderGateway
from app.services.qmt_bridge_server import QmtBridgeHub
from app.services.trading_event_hub import TradingEventHub
from app.services.xttrader_gateway import XTQUANT_TRADER_AVAILABLE, XTTraderGateway
from app.utils.exceptions import TradingServiceException
from app.utils.helpers import validate_stock_code
from app.utils.logger import logger


@dataclass
class TradingSession:
    session_id: str
    account_id: str
    account_type: str
    mode: str
    environment: str
    is_real: bool
    account_profile: str | None
    account_kind: str
    orders_enabled: bool
    opened_at_ms: int
    gateway: XTTraderGateway | EmbeddedTraderGateway | None = None
    orders: dict[str, dict[str, Any]] = field(default_factory=dict)
    trades: list[dict[str, Any]] = field(default_factory=list)
    asset: dict[str, Any] | None = None
    accept_events: bool = True


class TradingSessionManager:
    VALID_ORDER_SIDES = {23, 24}
    VALID_PRICE_TYPES = {5, 11, 42, 43, 44, 45, 46, 47, 48}
    TERMINAL_ORDER_STATUS_CODES = {53, 54, 56, 57}
    CANCEL_MARKET_MAP = {
        "SH": 0,
        "SHA": 0,
        "SHANGHAI": 0,
        "0": 0,
        "SZ": 1,
        "SZA": 1,
        "SHENZHEN": 1,
        "1": 1,
    }

    def __init__(
        self,
        settings: Settings,
        event_hub: TradingEventHub | None = None,
        bridge_hub: QmtBridgeHub | None = None,
    ):
        self.settings = settings
        self.event_hub = event_hub or TradingEventHub()
        self._bridge_hub = bridge_hub
        self._lock = threading.RLock()
        self._sessions: dict[str, TradingSession] = {}
        self._mock_order_counter = 1000

    def open_session(self, command: OpenSessionCommand) -> dict[str, Any]:
        session_id = f"session_{command.account_id}_{uuid.uuid4().hex[:10]}"
        mode = self.settings.xtquant.mode
        is_real = mode in {XTQuantMode.DEV, XTQuantMode.PROD}

        account_profile_name: str | None = None
        account_kind = AccountKind.MOCK.value

        if is_real:
            profile = self._resolve_account_profile(command.account_id, command.account_type)
            account_profile_name = profile.name
            account_kind = profile.account_kind.value

        session = TradingSession(
            session_id=session_id,
            account_id=command.account_id,
            account_type=self._normalize_account_type(command.account_type),
            mode=mode.value,
            environment=mode.value,
            is_real=is_real,
            account_profile=account_profile_name,
            account_kind=account_kind,
            orders_enabled=self._orders_enabled(mode, account_kind),
            opened_at_ms=int(time.time() * 1000),
        )
        with self._lock:
            max_sessions = self.settings.xtquant.trading.max_sessions
            if max_sessions > 0 and len(self._sessions) >= max_sessions:
                raise TradingServiceException(
                    f"active trading session limit reached: max_sessions={max_sessions}",
                    "MAX_SESSIONS_EXCEEDED",
                )
            self._sessions[session_id] = session
        try:
            if is_real:
                gateway = self._connect_gateway(command.account_id, command.account_type, session_id)
                with self._lock:
                    session.gateway = gateway
            session.asset = self._query_asset(session)
        except Exception:
            with self._lock:
                existing = self._sessions.pop(session_id, None)
                if existing:
                    existing.accept_events = False
                    gateway = existing.gateway
                else:
                    gateway = None
            if gateway:
                try:
                    gateway.disconnect()
                except Exception as exc:
                    logger.warning(
                        f"failed to cleanup gateway after session open error: session_id={session_id}, error={exc}"
                    )
            raise
        logger.info(
            f"opened trading session: session_id={session_id}, account_id={session.account_id}, account_type={session.account_type}, mode={session.mode}, account_kind={session.account_kind}, orders_enabled={session.orders_enabled}"
        )
        return self._serialize_session(session)

    def close_session(self, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.get(session_id)
        if not session:
            return False
        session.accept_events = False
        self.event_hub.close_session_streams(session_id)
        with self._lock:
            self._sessions.pop(session_id, None)

        disconnect_error: Exception | None = None
        disconnect_timed_out = False
        if session.gateway:
            def disconnect_worker() -> None:
                nonlocal disconnect_error
                try:
                    session.gateway.disconnect()
                except Exception as exc:
                    disconnect_error = exc
                    logger.warning(
                        f"gateway disconnect failed during session close: session_id={session_id}, account_id={session.account_id}, error={exc}"
                    )

            disconnect_thread = threading.Thread(
                target=disconnect_worker,
                daemon=True,
                name=f"xttrader-disconnect-{session_id[:8]}",
            )
            disconnect_thread.start()
            disconnect_thread.join(timeout=self.settings.xtquant.trading.disconnect_timeout_seconds)
            disconnect_timed_out = disconnect_thread.is_alive()
            if disconnect_timed_out:
                logger.warning(
                    f"gateway disconnect timed out during session close: session_id={session_id}, account_id={session.account_id}, timeout_seconds={self.settings.xtquant.trading.disconnect_timeout_seconds}"
                )
        logger.info(f"closed trading session: session_id={session_id}, account_id={session.account_id}")
        if disconnect_error:
            logger.info(
                f"session cleanup completed after disconnect error: session_id={session_id}, account_id={session.account_id}"
            )
        if disconnect_timed_out:
            logger.info(
                f"session cleanup completed with background disconnect still running: session_id={session_id}, account_id={session.account_id}"
            )
        return True

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._serialize_session(self._get_session(session_id))

    def get_stock_asset(self, session_id: str) -> dict[str, Any]:
        session = self._get_session(session_id)
        asset = self._query_asset(session)
        with self._lock:
            session.asset = asset
        return asset

    def get_stock_positions(self, session_id: str) -> list[dict[str, Any]]:
        session = self._get_session(session_id)
        if session.gateway:
            positions = self._call_gateway(session, "query_stock_positions", session.gateway.query_stock_positions) or []
            return [self._convert_position(item) for item in positions]
        return [self._mock_position(session.account_id)]

    def get_stock_orders(self, session_id: str, cancelable_only: bool = False) -> list[dict[str, Any]]:
        session = self._get_session(session_id)
        if session.gateway:
            raw_orders = self._call_gateway(
                session,
                "query_stock_orders",
                session.gateway.query_stock_orders,
                cancelable_only,
            ) or []
            orders = [self._convert_order(item) for item in raw_orders]
            with self._lock:
                if cancelable_only:
                    for order in orders:
                        session.orders[order["order_id"]] = order
                else:
                    session.orders = {order["order_id"]: order for order in orders}
            return orders
        with self._lock:
            orders = list(session.orders.values())
        if cancelable_only:
            return [
                order
                for order in orders
                if int(order.get("order_status_code", 0) or 0) not in self.TERMINAL_ORDER_STATUS_CODES
            ]
        return orders

    def get_stock_trades(self, session_id: str) -> list[dict[str, Any]]:
        session = self._get_session(session_id)
        if session.gateway:
            raw_trades = self._call_gateway(session, "query_stock_trades", session.gateway.query_stock_trades) or []
            trades = [self._convert_trade(item) for item in raw_trades]
            with self._lock:
                session.trades = trades
            return trades
        with self._lock:
            return list(session.trades)

    def submit_stock_order(self, command: SubmitStockOrderCommand) -> dict[str, Any]:
        session = self._get_session(command.session_id)
        if session.mode != XTQuantMode.MOCK.value and not session.orders_enabled:
            logger.warning(
                f"order rejected by session policy: session_id={command.session_id}, account_id={session.account_id}, mode={session.mode}, account_kind={session.account_kind}"
            )
            raise TradingServiceException(
                "order placement is disabled for this session",
                "ORDERS_DISABLED",
            )

        stock_code = (command.stock_code or "").strip().upper()
        if not validate_stock_code(stock_code, require_market=True):
            raise TradingServiceException(f"invalid stock code: {command.stock_code}", "INVALID_STOCK_CODE")
        self._validate_order_command(command)

        normalized_command = SubmitStockOrderCommand(
            session_id=command.session_id,
            stock_code=stock_code,
            side=command.side,
            price_type=command.price_type,
            volume=command.volume,
            price=float(command.price or 0.0),
            strategy_name=command.strategy_name,
            order_remark=command.order_remark,
        )

        if session.mode == XTQuantMode.MOCK.value:
            order = self._build_mock_order(session, normalized_command)
            self._publish_event(command.session_id, "order_update", order)
            logger.info(
                f"submitted mock order: session_id={command.session_id}, account_id={session.account_id}, stock_code={stock_code}, volume={normalized_command.volume}, price_type={normalized_command.price_type}"
            )
            return order

        if not session.gateway:
            raise TradingServiceException("session is not connected to xttrader", "TRADER_NOT_CONNECTED")

        order_id = self._call_gateway(
            session,
            "order_stock",
            session.gateway.order_stock,
            stock_code=normalized_command.stock_code,
            order_type=normalized_command.side,
            order_volume=normalized_command.volume,
            price_type=normalized_command.price_type,
            price=normalized_command.price,
            strategy_name=normalized_command.strategy_name,
            order_remark=normalized_command.order_remark,
        )
        if not isinstance(order_id, int) or order_id <= 0:
            logger.error(
                f"xttrader order_stock failed: session_id={command.session_id}, account_id={session.account_id}, stock_code={stock_code}, returned_order_id={order_id}"
            )
            raise TradingServiceException(
                f"order submission failed at xttrader: order_id={order_id}",
                "ORDER_SUBMIT_FAILED",
            )

        order = {
            "account_id": session.account_id,
            "stock_code": normalized_command.stock_code,
            "instrument_name": "",
            "order_id": str(order_id),
            "order_sysid": "",
            "order_time_ms": int(time.time() * 1000),
            "order_type": normalized_command.side,
            "order_volume": normalized_command.volume,
            "price_type": normalized_command.price_type,
            "price": normalized_command.price,
            "traded_volume": 0,
            "traded_price": 0.0,
            "order_status_code": 50,
            "status_msg": "submitted",
            "strategy_name": normalized_command.strategy_name,
            "order_remark": normalized_command.order_remark,
            "direction": "",
            "offset_flag": "",
            "secu_account": session.account_id,
        }
        with self._lock:
            existing_order = session.orders.get(order["order_id"])
            if existing_order is not None:
                order = existing_order
            else:
                session.orders[order["order_id"]] = order
        if existing_order is None:
            self._publish_event(command.session_id, "order_update", order)
        logger.info(
            f"submitted real order: session_id={command.session_id}, account_id={session.account_id}, order_id={order['order_id']}, stock_code={normalized_command.stock_code}, volume={normalized_command.volume}, price_type={normalized_command.price_type}"
        )
        return order

    def cancel_stock_order(self, command: CancelStockOrderCommand) -> bool:
        session = self._get_session(command.session_id)

        if session.mode == XTQuantMode.MOCK.value:
            if command.order_id:
                with self._lock:
                    order = session.orders.get(command.order_id)
                    if order:
                        order["order_status_code"] = 54
                        order["status_msg"] = "cancelled"
                        self._publish_event(command.session_id, "order_update", order)
            logger.info(
                f"cancelled mock order: session_id={command.session_id}, account_id={session.account_id}, order_id={command.order_id or ''}, order_sysid={command.order_sysid or ''}"
            )
            return True

        if not session.orders_enabled:
            logger.warning(
                f"cancel rejected by session policy: session_id={command.session_id}, account_id={session.account_id}, mode={session.mode}, account_kind={session.account_kind}"
            )
            raise TradingServiceException(
                "order cancellation is disabled for this session",
                "ORDERS_DISABLED",
            )

        if not session.gateway:
            raise TradingServiceException("session is not connected to xttrader", "TRADER_NOT_CONNECTED")

        if command.order_id:
            try:
                parsed_order_id = int(str(command.order_id).strip())
            except (TypeError, ValueError) as exc:
                raise TradingServiceException(
                    f"invalid order_id: {command.order_id}",
                    "INVALID_ORDER_ID",
                ) from exc
            if parsed_order_id <= 0:
                raise TradingServiceException(
                    f"order_id must be a positive integer: {command.order_id}",
                    "INVALID_ORDER_ID",
                )
            result = self._call_gateway(
                session,
                "cancel_order_stock",
                session.gateway.cancel_order_stock,
                parsed_order_id,
            )
        else:
            if not command.market or not command.order_sysid:
                raise TradingServiceException(
                    "market and order_sysid are required when cancelling by sysid",
                    "CANCEL_TARGET_REQUIRED",
                )
            normalized_market = self._normalize_cancel_market(command.market)
            result = self._call_gateway(
                session,
                "cancel_order_stock_sysid",
                session.gateway.cancel_order_stock_sysid,
                normalized_market,
                command.order_sysid,
            )

        success = result == 0
        logger.info(
            f"cancel order request result: session_id={command.session_id}, account_id={session.account_id}, accepted={success}, raw_result={result}, order_id={command.order_id or ''}, order_sysid={command.order_sysid or ''}"
        )
        return success

    def stream_events(
        self,
        session_id: str,
        stop_checker: Callable[[], bool] | None = None,
    ) -> Iterator[dict[str, Any]]:
        self._get_session(session_id)
        stream = self.event_hub.stream(session_id, stop_checker=stop_checker)
        if not self._get_session_if_active(session_id):
            stream.close()
        return stream

    def shutdown(self) -> None:
        with self._lock:
            session_ids = list(self._sessions.keys())
        for session_id in session_ids:
            self.close_session(session_id)

    def _connect_gateway(
        self, account_id: str, account_type: str, session_id: str
    ) -> XTTraderGateway | EmbeddedTraderGateway:
        if self.settings.xtquant.backend in {XTQuantBackend.EMBEDDED_SOCKET, XTQuantBackend.EMBEDDED_FILE}:
            if self._bridge_hub is None:
                raise TradingServiceException(
                    f"QMT embedded bridge ({self.settings.xtquant.backend.value}) is not initialized",
                    "XTTRADER_UNAVAILABLE",
                )
            gateway: XTTraderGateway | EmbeddedTraderGateway = EmbeddedTraderGateway(
                bridge_hub=self._bridge_hub,
                account_id=account_id,
                account_type=account_type,
                event_handler=lambda event_type, payload: self._handle_gateway_event(session_id, event_type, payload),
                order_ack_timeout_seconds=self.settings.xtquant.bridge.order_ack_timeout_seconds,
            )
            try:
                gateway.connect()
            except RuntimeError as exc:
                raise TradingServiceException(str(exc), "XTTRADER_UNAVAILABLE") from exc
            return gateway

        if not XTQUANT_TRADER_AVAILABLE or not self.settings.xtquant.data.qmt_userdata_path:
            raise TradingServiceException(
                "xttrader is unavailable; check xtquant installation and qmt_userdata_path",
                "XTTRADER_UNAVAILABLE",
            )
        gateway = XTTraderGateway(
            qmt_userdata_path=self.settings.xtquant.data.qmt_userdata_path,
            account_id=account_id,
            account_type=account_type,
            event_handler=lambda event_type, payload: self._handle_gateway_event(session_id, event_type, payload),
        )
        try:
            gateway.connect()
        except RuntimeError as exc:
            raise TradingServiceException(str(exc), "XTTRADER_UNAVAILABLE") from exc
        return gateway

    def _resolve_account_profile(self, account_id: str, account_type: str) -> XTQuantTradingAccountConfig:
        normalized_account_type = self._normalize_account_type(account_type)
        mode = self.settings.xtquant.mode

        for profile in self.settings.xtquant.trading.accounts:
            if not profile.enabled:
                continue
            if profile.account_id != account_id:
                continue
            if self._normalize_account_type(profile.account_type) != normalized_account_type:
                continue
            if mode not in profile.allowed_modes:
                continue
            if mode == XTQuantMode.DEV and profile.account_kind != AccountKind.SIMULATED:
                continue
            if mode == XTQuantMode.PROD and profile.account_kind != AccountKind.REAL:
                continue
            return profile

        raise TradingServiceException(
            f"account {account_id} is not registered for {mode.value}",
            "ACCOUNT_PROFILE_NOT_ALLOWED",
        )

    def _orders_enabled(self, mode: XTQuantMode, account_kind: str) -> bool:
        if mode == XTQuantMode.MOCK:
            return True
        if mode == XTQuantMode.DEV:
            return account_kind == AccountKind.SIMULATED.value
        if mode == XTQuantMode.PROD:
            # pytest 中的 prod 自动化始终只读；真实 prod 放单能力仍由运行时配置控制。
            return account_kind == AccountKind.REAL.value and self.settings.xtquant.trading.enable_prod_orders
        return False

    def _normalize_account_type(self, value: str | None) -> str:
        return (value or "STOCK").strip().upper()

    def _normalize_cancel_market(self, value: str | int) -> int:
        if isinstance(value, int):
            if value in {0, 1}:
                return value
            raise TradingServiceException("market must be 0/1 or SH/SZ", "INVALID_MARKET")

        normalized = str(value).strip().upper()
        if normalized in self.CANCEL_MARKET_MAP:
            return self.CANCEL_MARKET_MAP[normalized]
        raise TradingServiceException("market must be 0/1 or SH/SZ", "INVALID_MARKET")

    def _get_session(self, session_id: str) -> TradingSession:
        with self._lock:
            session = self._sessions.get(session_id)
        if not session or not session.accept_events:
            raise TradingServiceException("trading session does not exist", "SESSION_NOT_FOUND")
        return session

    def _query_asset(self, session: TradingSession) -> dict[str, Any]:
        if session.gateway:
            asset = self._call_gateway(session, "query_stock_asset", session.gateway.query_stock_asset)
            if asset is None:
                raise TradingServiceException(
                    f"xttrader returned empty asset for account {session.account_id}",
                    "ASSET_UNAVAILABLE",
                )
            return self._convert_asset(asset, session.account_id)
        return {
            "account_id": session.account_id,
            "cash": 950000.0,
            "frozen_cash": 50000.0,
            "market_value": 800000.0,
            "total_asset": 1800000.0,
            "fetch_balance": 900000.0,
        }

    def _validate_order_command(self, command: SubmitStockOrderCommand) -> None:
        if command.side not in self.VALID_ORDER_SIDES:
            raise TradingServiceException(
                f"invalid order side: {command.side} (expected 23=BUY or 24=SELL)",
                "INVALID_ORDER_SIDE",
            )
        if not isinstance(command.volume, int) or command.volume <= 0:
            raise TradingServiceException(
                f"order volume must be a positive integer: {command.volume}",
                "INVALID_ORDER_VOLUME",
            )
        if command.price_type not in self.VALID_PRICE_TYPES:
            raise TradingServiceException(
                f"invalid price_type: {command.price_type}",
                "INVALID_PRICE_TYPE",
            )
        price = float(command.price or 0.0)
        if not math.isfinite(price) or price < 0.0:
            raise TradingServiceException(
                f"order price must be a finite non-negative number: {command.price}",
                "INVALID_ORDER_PRICE",
            )
        if command.price_type == 11 and price <= 0.0:
            raise TradingServiceException(
                f"fixed-price order requires price > 0: {command.price}",
                "INVALID_ORDER_PRICE",
            )

    def _call_gateway(self, session: TradingSession, operation: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if not session.gateway or not getattr(session.gateway, "connected", True):
            raise TradingServiceException(
                f"xttrader session is disconnected during {operation}",
                "TRADER_NOT_CONNECTED",
            )
        try:
            return fn(*args, **kwargs)
        except TradingServiceException:
            raise
        except RuntimeError as exc:
            message = str(exc)
            code = "TRADER_NOT_CONNECTED" if ("尚未连接" in message or "not connected" in message.lower()) else "XTTRADER_ERROR"
            raise TradingServiceException(f"xttrader {operation} failed: {message}", code) from exc
        except Exception as exc:
            raise TradingServiceException(f"xttrader {operation} error: {exc}", "XTTRADER_ERROR") from exc

    def health_summary(self) -> dict[str, Any]:
        with self._lock:
            sessions = list(self._sessions.values())
        real_sessions = [s for s in sessions if s.is_real]
        disconnected_real = [s.session_id for s in real_sessions if not s.gateway or not getattr(s.gateway, "connected", False)]
        return {
            "active_sessions": len(sessions),
            "real_sessions": len(real_sessions),
            "disconnected_real_sessions": len(disconnected_real),
        }

    def _serialize_session(self, session: TradingSession) -> dict[str, Any]:
        return {
            "session_id": session.session_id,
            "account_id": session.account_id,
            "account_type": session.account_type,
            "is_real": session.is_real,
            "mode": session.mode,
            "environment": session.environment,
            "account_profile": session.account_profile,
            "account_kind": session.account_kind,
            "orders_enabled": session.orders_enabled,
            "opened_at_ms": session.opened_at_ms,
        }

    def _build_mock_order(self, session: TradingSession, command: SubmitStockOrderCommand) -> dict[str, Any]:
        with self._lock:
            order_id = f"mock_{self._mock_order_counter}"
            self._mock_order_counter += 1
        order = {
            "account_id": session.account_id,
            "stock_code": command.stock_code,
            "instrument_name": f"Mock {command.stock_code}",
            "order_id": order_id,
            "order_sysid": "",
            "order_time_ms": int(time.time() * 1000),
            "order_type": command.side,
            "order_volume": command.volume,
            "price_type": command.price_type,
            "price": float(command.price or 0.0),
            "traded_volume": 0,
            "traded_price": 0.0,
            "order_status_code": 50,
            "status_msg": "submitted",
            "strategy_name": command.strategy_name,
            "order_remark": command.order_remark,
            "direction": "",
            "offset_flag": "",
            "secu_account": session.account_id,
        }
        with self._lock:
            session.orders[order_id] = order
        return order

    def _mock_position(self, account_id: str) -> dict[str, Any]:
        return {
            "account_id": account_id,
            "stock_code": "000001.SZ",
            "instrument_name": "Mock Position",
            "volume": 10000,
            "can_use_volume": 10000,
            "frozen_volume": 0,
            "on_road_volume": 0,
            "yesterday_volume": 10000,
            "open_price": 12.5,
            "avg_price": 12.5,
            "last_price": 13.2,
            "market_value": 132000.0,
            "profit_rate": 0.056,
            "direction": "LONG",
            "secu_account": account_id,
        }

    def _convert_order(self, order: Any) -> dict[str, Any]:
        return {
            "account_id": str(getattr(order, "account_id", "")),
            "stock_code": str(getattr(order, "stock_code", "")),
            "instrument_name": str(getattr(order, "instrument_name", "")),
            "order_id": str(getattr(order, "order_id", "")),
            "order_sysid": str(getattr(order, "order_sysid", "")),
            "order_time_ms": self._to_epoch_ms(getattr(order, "order_time", None)),
            "order_type": int(getattr(order, "order_type", 0) or 0),
            "order_volume": int(getattr(order, "order_volume", 0) or 0),
            "price_type": int(getattr(order, "price_type", 0) or 0),
            "price": float(getattr(order, "price", 0.0) or 0.0),
            "traded_volume": int(getattr(order, "traded_volume", 0) or 0),
            "traded_price": float(getattr(order, "traded_price", 0.0) or 0.0),
            "order_status_code": int(getattr(order, "order_status", 0) or 0),
            "status_msg": str(getattr(order, "status_msg", "")),
            "strategy_name": str(getattr(order, "strategy_name", "")),
            "order_remark": str(getattr(order, "order_remark", "")),
            "direction": str(getattr(order, "direction", "")),
            "offset_flag": str(getattr(order, "offset_flag", "")),
            "secu_account": str(getattr(order, "secu_account", "")),
        }

    def _convert_trade(self, trade: Any) -> dict[str, Any]:
        return {
            "account_id": str(getattr(trade, "account_id", "")),
            "stock_code": str(getattr(trade, "stock_code", "")),
            "instrument_name": str(getattr(trade, "instrument_name", "")),
            "order_type": int(getattr(trade, "order_type", 0) or 0),
            "traded_id": str(getattr(trade, "traded_id", "")),
            "traded_time_ms": self._to_epoch_ms(getattr(trade, "traded_time", None)),
            "traded_price": float(getattr(trade, "traded_price", 0.0) or 0.0),
            "traded_volume": int(getattr(trade, "traded_volume", 0) or 0),
            "traded_amount": float(getattr(trade, "traded_amount", 0.0) or 0.0),
            "order_id": str(getattr(trade, "order_id", "")),
            "order_sysid": str(getattr(trade, "order_sysid", "")),
            "strategy_name": str(getattr(trade, "strategy_name", "")),
            "order_remark": str(getattr(trade, "order_remark", "")),
            "direction": str(getattr(trade, "direction", "")),
            "offset_flag": str(getattr(trade, "offset_flag", "")),
            "commission": float(getattr(trade, "commission", 0.0) or 0.0),
            "secu_account": str(getattr(trade, "secu_account", "")),
        }

    def _convert_position(self, position: Any) -> dict[str, Any]:
        return {
            "account_id": str(getattr(position, "account_id", "")),
            "stock_code": str(getattr(position, "stock_code", "")),
            "instrument_name": str(getattr(position, "instrument_name", "")),
            "volume": int(getattr(position, "volume", 0) or 0),
            "can_use_volume": int(getattr(position, "can_use_volume", 0) or 0),
            "frozen_volume": int(getattr(position, "frozen_volume", 0) or 0),
            "on_road_volume": int(getattr(position, "on_road_volume", 0) or 0),
            "yesterday_volume": int(getattr(position, "yesterday_volume", 0) or 0),
            "open_price": float(getattr(position, "open_price", 0.0) or 0.0),
            "avg_price": float(getattr(position, "avg_price", 0.0) or 0.0),
            "last_price": float(getattr(position, "last_price", 0.0) or 0.0),
            "market_value": float(getattr(position, "market_value", 0.0) or 0.0),
            "profit_rate": float(getattr(position, "profit_rate", 0.0) or 0.0),
            "direction": str(getattr(position, "direction", "")),
            "secu_account": str(getattr(position, "secu_account", "")),
        }

    def _convert_asset(self, asset: Any, account_id: str) -> dict[str, Any]:
        return {
            "account_id": str(getattr(asset, "account_id", "") or account_id),
            "cash": float(getattr(asset, "cash", 0.0) or 0.0),
            "frozen_cash": float(getattr(asset, "frozen_cash", 0.0) or 0.0),
            "market_value": float(getattr(asset, "market_value", 0.0) or 0.0),
            "total_asset": float(getattr(asset, "total_asset", 0.0) or 0.0),
            "fetch_balance": float(getattr(asset, "fetch_balance", 0.0) or 0.0),
        }

    def _get_session_if_active(self, session_id: str) -> TradingSession | None:
        with self._lock:
            session = self._sessions.get(session_id)
            if not session or not session.accept_events:
                return None
            return session

    def _handle_gateway_event(self, session_id: str, event_type: str, payload: Any) -> None:
        session = self._get_session_if_active(session_id)
        if not session:
            logger.info(f"ignored gateway event for inactive session: session_id={session_id}, event_type={event_type}")
            return

        if event_type == "disconnected":
            self._publish_event(
                session_id,
                "account_status",
                {
                    "account_id": session.account_id,
                    "account_type": 0,
                    "status_code": -1,
                },
            )
            return
        if event_type == "account_status":
            event_payload = {
                "account_id": str(getattr(payload, "account_id", "")),
                "account_type": int(getattr(payload, "account_type", 0) or 0),
                "status_code": int(getattr(payload, "status", 0) or 0),
            }
            self._publish_event(session_id, "account_status", event_payload)
            return
        if event_type == "stock_asset":
            if payload is None:
                logger.warning(f"ignored empty stock_asset callback payload: session_id={session_id}")
                return
            asset = self._convert_asset(payload, session.account_id)
            with self._lock:
                if session.accept_events:
                    session.asset = asset
            self._publish_event(session_id, "asset_update", asset)
            return
        if event_type == "stock_order":
            order = self._convert_order(payload)
            with self._lock:
                if not session.accept_events:
                    return
                session.orders[order["order_id"]] = order
            self._publish_event(session_id, "order_update", order)
            return
        if event_type == "stock_trade":
            trade = self._convert_trade(payload)
            with self._lock:
                if not session.accept_events:
                    return
                session.trades.append(trade)
            self._publish_event(session_id, "trade_update", trade)
            return
        if event_type == "stock_position":
            self._publish_event(session_id, "position_update", self._convert_position(payload))
            return
        if event_type == "order_error":
            self._publish_event(
                session_id,
                "order_error",
                {
                    "account_id": str(getattr(payload, "account_id", "")),
                    "order_id": str(getattr(payload, "order_id", "")),
                    "error_id": int(getattr(payload, "error_id", 0) or 0),
                    "error_msg": str(getattr(payload, "error_msg", "")),
                    "strategy_name": str(getattr(payload, "strategy_name", "")),
                    "order_remark": str(getattr(payload, "order_remark", "")),
                },
            )
            return
        if event_type == "cancel_error":
            self._publish_event(
                session_id,
                "cancel_error",
                {
                    "account_id": str(getattr(payload, "account_id", "")),
                    "order_id": str(getattr(payload, "order_id", "")),
                    "order_sysid": str(getattr(payload, "order_sysid", "")),
                    "error_id": int(getattr(payload, "error_id", 0) or 0),
                    "error_msg": str(getattr(payload, "error_msg", "")),
                },
            )

    def _publish_event(self, session_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self.event_hub.publish(
            session_id,
            {
                "event_time_ms": int(time.time() * 1000),
                "event_type": event_type,
                "payload": payload,
            },
        )

    def _to_epoch_ms(self, value: Any) -> int:
        if isinstance(value, datetime):
            return int(value.timestamp() * 1000)
        if value in (None, ""):
            return 0
        value_str = str(value)
        looks_like_calendar_value = len(value_str) in {8, 14} and value_str.isdigit()
        for fmt, expected_length in (("%Y%m%d%H%M%S", 14), ("%Y%m%d", 8)):
            if len(value_str) != expected_length or not value_str.isdigit():
                continue
            year = int(value_str[:4])
            if year < 2000 or year > 2100:
                continue
            try:
                return int(datetime.strptime(value_str, fmt).timestamp() * 1000)
            except (OSError, OverflowError, ValueError):
                continue
        if not looks_like_calendar_value:
            try:
                numeric = float(value)
                if numeric > 1_000_000_000_000:
                    return int(numeric)
                if numeric > 1_000_000_000:
                    return int(numeric * 1000)
            except (TypeError, ValueError):
                pass
        logger.warning(f"unable to normalize xttrader time value: raw={value!r}")
        return 0
