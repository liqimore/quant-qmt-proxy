#encoding:gbk
"""Thin entry stub pasted ONCE into QMT's strategy editor (模型交易 -> 新建策略交易).

Keep all relay logic in <repo>\qmt_bridge\qmt_bridge.py so it stays
version-controlled in git and easy to upgrade without editing inside QMT GUI.
"""
import sys

BRIDGE_DIR = r"C:\path\to\quant-qmt-proxy\qmt_bridge"
if BRIDGE_DIR not in sys.path:
    sys.path.insert(0, BRIDGE_DIR)

# Reload latest qmt_bridge module cleanly on every QMT strategy restart
sys.modules.pop("qmt_bridge", None)
import qmt_bridge

BRIDGE_CONFIG = {
    "transport": "socket",          # "socket" or "file"
    "host": "127.0.0.1",
    "port": 18600,
    "auth_token": "",               # Must match xtquant.bridge.auth_token if set
    "account_id": "YOUR_ACCOUNT_ID", # Change to your active QMT account ID
    "account_type": "STOCK",
    "io_dir": r"C:\qmt_bridge_io",
    "poll_ms": 20,
}


def init(ContextInfo):
    qmt_bridge.init(ContextInfo, globals(), BRIDGE_CONFIG)


def handlebar(ContextInfo):
    qmt_bridge.handlebar(ContextInfo)


def on_bridge_timer(ContextInfo):
    qmt_bridge.on_bridge_timer(ContextInfo)


def account_callback(ContextInfo, accountInfo):
    qmt_bridge.account_callback(ContextInfo, accountInfo)


def order_callback(ContextInfo, orderInfo):
    qmt_bridge.order_callback(ContextInfo, orderInfo)


def deal_callback(ContextInfo, dealInfo):
    qmt_bridge.deal_callback(ContextInfo, dealInfo)


def position_callback(ContextInfo, positionInfo):
    qmt_bridge.position_callback(ContextInfo, positionInfo)


def orderError_callback(ContextInfo, orderArgs, errMsg):
    qmt_bridge.orderError_callback(ContextInfo, orderArgs, errMsg)


def cancelError_callback(ContextInfo, cancelArgs, errMsg):
    qmt_bridge.cancelError_callback(ContextInfo, cancelArgs, errMsg)
