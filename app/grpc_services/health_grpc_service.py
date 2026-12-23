"""
gRPC 健康检查服务实现
"""

from __future__ import annotations

from typing import Any

import grpc

# 导入生成的 protobuf 代码
from generated import health_pb2, health_pb2_grpc


class HealthGrpcService(health_pb2_grpc.HealthServicer):
    """gRPC 健康检查服务实现"""

    def __init__(self, xtdata_gateway: Any | None = None, trading_manager: Any | None = None):
        self._xtdata_gateway = xtdata_gateway
        self._trading_manager = trading_manager

    def Check(
        self, request: health_pb2.HealthCheckRequest, context: grpc.ServicerContext
    ) -> health_pb2.HealthCheckResponse:
        """健康检查。

        - service == ""：进程存活检查（SERVING）
        - service == "xtdata"：检查 xtdata 连接状态
        - service == "trading"：检查实盘/模拟交易会话是否有断线
        """
        service = (request.service or "").strip().lower()
        if service == "xtdata" and self._xtdata_gateway is not None:
            is_ready = getattr(self._xtdata_gateway, "is_ready", None)
            if callable(is_ready) and not is_ready():
                return health_pb2.HealthCheckResponse(status=health_pb2.HealthCheckResponse.NOT_SERVING)
        elif service == "trading" and self._trading_manager is not None:
            summary_fn = getattr(self._trading_manager, "health_summary", None)
            if callable(summary_fn):
                summary = summary_fn()
                if summary.get("disconnected_real_sessions", 0) > 0:
                    return health_pb2.HealthCheckResponse(status=health_pb2.HealthCheckResponse.NOT_SERVING)

        return health_pb2.HealthCheckResponse(status=health_pb2.HealthCheckResponse.SERVING)
