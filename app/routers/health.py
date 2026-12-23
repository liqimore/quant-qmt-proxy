"""健康检查路由。"""

from datetime import datetime

from fastapi import APIRouter, Depends

from app.config import Settings, get_settings
from app.dependencies import get_qmt_bridge_hub, get_trading_session_manager, get_xtdata_gateway
from app.services.qmt_bridge_server import QmtBridgeHub
from app.services.trading_session_manager import TradingSessionManager
from app.services.xtdata_gateway import XtDataGateway
from app.utils.helpers import format_response

router = APIRouter(prefix="/health", tags=["健康检查"])


@router.get("/")
def health_check(
    settings: Settings = Depends(get_settings),
    xtdata_gateway: XtDataGateway = Depends(get_xtdata_gateway),
    trading_manager: TradingSessionManager = Depends(get_trading_session_manager),
    bridge_hub: QmtBridgeHub | None = Depends(get_qmt_bridge_hub),
):
    """健康检查接口。"""
    xtdata_connected = xtdata_gateway.is_ready()
    trading_health = trading_manager.health_summary()
    degraded = (not xtdata_connected) or trading_health["disconnected_real_sessions"] > 0

    data = {
        "status": "degraded" if degraded else "healthy",
        "degraded": degraded,
        "app_name": settings.app.name,
        "app_version": settings.app.version,
        "xtquant_mode": settings.xtquant.mode.value,
        "xtquant_backend": settings.xtquant.backend.value,
        "xtdata_connected": xtdata_connected,
        "active_sessions": trading_health["active_sessions"],
        "disconnected_real_sessions": trading_health["disconnected_real_sessions"],
        "timestamp": datetime.now().isoformat(),
    }
    if bridge_hub is not None:
        data["bridge"] = bridge_hub.status_info()

    return format_response(
        data=data,
        message="服务降级" if degraded else "服务运行正常",
    )


@router.get("/ready")
def readiness_check(
    settings: Settings = Depends(get_settings),
    xtdata_gateway: XtDataGateway = Depends(get_xtdata_gateway),
    trading_manager: TradingSessionManager = Depends(get_trading_session_manager),
    bridge_hub: QmtBridgeHub | None = Depends(get_qmt_bridge_hub),
):
    """就绪检查接口。"""
    xtdata_connected = xtdata_gateway.is_ready()
    trading_health = trading_manager.health_summary()
    degraded = (not xtdata_connected) or trading_health["disconnected_real_sessions"] > 0

    data = {
        "status": "degraded" if degraded else "ready",
        "xtquant_backend": settings.xtquant.backend.value,
        "xtdata_connected": xtdata_connected,
        "active_sessions": trading_health["active_sessions"],
        "disconnected_real_sessions": trading_health["disconnected_real_sessions"],
    }
    if bridge_hub is not None:
        data["bridge"] = bridge_hub.status_info()

    return format_response(
        data=data,
        message="服务已就绪" if not degraded else "服务部分降级",
    )


@router.get("/live")
def liveness_check():
    """存活检查接口。"""

    return format_response(
        data={"status": "alive"},
        message="服务存活",
    )
