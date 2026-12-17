# -*- coding: utf-8 -*-
"""PrintMesh 协议层：常量、JSON 线格式编解码、本机身份初始化。

线协议全部使用 UTF-8 JSON；未知字段一律忽略，允许不同版本混跑。
本模块只做纯数据处理，不做任何 socket / 文件 IO。
"""
from __future__ import annotations

import ipaddress
import json
import logging
import socket
import uuid
from typing import Any

log = logging.getLogger("slimel.script.lan_printer_fabric.protocol")

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
PROTO_VERSION = 1

# 脚本版本（三处同步：pyproject [tool.slimel]、[project]、__init__.VERSION）
VERSION = "1.12"

# UDP 报文类型
ANNOUNCE = "ANNOUNCE"

# 有限广播地址，无需知道子网掩码
BROADCAST_ADDR = "255.255.255.255"

# 默认服务端口（UDP 发现 + TCP HTTP 共用，协议空间独立可共存）
DEFAULT_PORT = 58723


# ---------------------------------------------------------------------------
# 编解码
# ---------------------------------------------------------------------------
def encode_message(obj: Any) -> bytes:
    """把 dict 等可 JSON 化对象编码为 UTF-8 字节。"""
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def parse_json(data: bytes | bytearray | str):
    """解析 JSON，返回任意 JSON 类型；解析失败返回 None，绝不抛异常。"""
    try:
        if isinstance(data, (bytes, bytearray)):
            return json.loads(data.decode("utf-8"))
        return json.loads(data)
    except (ValueError, UnicodeDecodeError, TypeError):
        return None


def decode_message(data: bytes | bytearray | str) -> dict | None:
    """解析线报文；解析失败或结果不是 dict 时返回 None，绝不抛异常。"""
    parsed = parse_json(data)
    if not isinstance(parsed, dict):
        return None
    return parsed


# ---------------------------------------------------------------------------
# 身份
# ---------------------------------------------------------------------------
def ensure_identity(cfg_view: Any) -> None:
    """确保配置中存在非空 node_id / node_name，仅在字段为空时写入。

    写失败只记录日志、不阻断启动。
    """
    try:
        if not cfg_view.get("node_id", ""):
            cfg_view.set("node_id", str(uuid.uuid4()))
    except Exception:  # noqa: BLE001 - 身份落盘失败不应阻断
        log.exception("写入 node_id 失败")
    try:
        if not cfg_view.get("node_name", ""):
            cfg_view.set("node_name", socket.gethostname())
    except Exception:  # noqa: BLE001
        log.exception("写入 node_name 失败")


# ---------------------------------------------------------------------------
# 广播报文
# ---------------------------------------------------------------------------
def _compact_printers(printers: list | None) -> list[dict]:
    out: list[dict] = []
    for printer in printers or []:
        out.append(
            {
                "name": printer.get("name"),
                "is_default": bool(printer.get("is_default", False)),
                "relay_port": printer.get("relay_port"),
            }
        )
    return out


def build_announce(
    node_id: str,
    name: str,
    ip: str,
    port: int,
    seq: int,
    printers: list | None,
) -> dict:
    """构造 UDP ANNOUNCE 报文；打印机精简为 name/is_default/relay_port。"""
    return {
        "v": PROTO_VERSION,
        "type": ANNOUNCE,
        "node_id": node_id,
        "name": name,
        "ip": ip,
        "port": port,
        "seq": seq,
        "printers": _compact_printers(printers),
    }


def validate_announce(obj: Any) -> bool:
    """校验 ANNOUNCE 报文结构与必填字段类型，合法返回 True。"""
    if not isinstance(obj, dict) or obj.get("type") != ANNOUNCE:
        return False
    if not isinstance(obj.get("node_id"), str) or not obj["node_id"]:
        return False
    if not isinstance(obj.get("name"), str):
        return False
    port = obj.get("port")
    seq = obj.get("seq")
    # bool 是 int 子类，需显式排除
    if not isinstance(port, int) or isinstance(port, bool):
        return False
    if not isinstance(seq, int) or isinstance(seq, bool):
        return False
    if not isinstance(obj.get("printers", []), list):
        return False
    return True


def get_local_ip(preferred: str | None = None) -> str:
    """取主出口 IP；preferred 为合法 IP 时优先使用（多网卡绑定）。

    用 UDP connect 技巧自动探测（不真正发包）；失败回退 127.0.0.1。
    """
    if preferred:
        candidate = str(preferred).strip()
        try:
            ipaddress.ip_address(candidate)
            return candidate
        except ValueError:
            log.warning("bind_iface 非法 IP，忽略并自动探测：%s", candidate)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except Exception:  # noqa: BLE001
        return "127.0.0.1"
    finally:
        sock.close()
