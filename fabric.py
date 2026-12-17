# -*- coding: utf-8 -*-
"""PrintMesh 对等核心（门面 + 双容器 + 后台线程）。

M1 仅冻结骨架与契约：
- ``LiveTable`` / ``KnownAddresses`` 双容器空壳；
- 四个后台组件（UDP 发现 / HTTP API / 维护循环 / RAW 中继）以占位等待循环验证启停；
- ``PrintFabric`` 门面负责配置、身份、线程生命周期与单调 ``record_seq`` 持久化。

后续里程碑只替换实现，不改变这里冻结的类名与方法签名。
"""
from __future__ import annotations

import copy
import ipaddress
import json
import logging
import random
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from . import document_render, printer_install, printer_win, protocol

log = logging.getLogger("slimel.script.lan_printer_fabric.fabric")


# ===========================================================================
# 双容器
# ===========================================================================
class LiveTable:
    """在线表：只有拿到直接证据的节点才能进入。

    条目：``{ip,name,port,seq,printers,last_seen,source}``，last_seen 仅由
    直接证据刷新，使用 monotonic 时钟，只用于本地存活判定。
    """

    DUP_WINDOW = 60.0
    DUP_THRESHOLD = 2

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._nodes: dict[str, dict] = {}
        # node_id -> [(monotonic 时间, 新 ip)]，用于重复身份检测
        self._ip_history: dict[str, list] = {}
        self._duplicate_ids: set[str] = set()

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            return copy.deepcopy(self._nodes)

    def count(self) -> int:
        with self._lock:
            return len(self._nodes)

    def contains(self, node_id: str) -> bool:
        with self._lock:
            return node_id in self._nodes

    def get(self, node_id: str) -> dict | None:
        with self._lock:
            if node_id not in self._nodes:
                return None
            return copy.deepcopy(self._nodes[node_id])

    def upsert(
        self,
        node_id: str,
        ip: str,
        name: str,
        port: int,
        seq: int,
        printers: list,
        source: str = "udp",
    ) -> bool:
        """直接证据（广播）入口：插入/更新并刷新 last_seen，返回是否新节点。"""
        return self._apply(node_id, ip, name, port, seq, printers, source)

    def upsert_direct(
        self,
        node_id: str,
        ip: str,
        name: str,
        port: int,
        seq: int,
        printers: list,
        source: str = "direct",
    ) -> bool:
        """直接证据（手动 IP/直接 HTTP/known 探测成功）入口。"""
        return self._apply(node_id, ip, name, port, seq, printers, source)

    def _apply(
        self,
        node_id: str,
        ip: str,
        name: str,
        port: int,
        seq: int,
        printers: list,
        source: str,
    ) -> bool:
        with self._lock:
            now = time.monotonic()
            existing = self._nodes.get(node_id)
            if existing is None:
                self._nodes[node_id] = {
                    "ip": ip,
                    "name": name,
                    "port": port,
                    "seq": seq,
                    "printers": copy.deepcopy(printers or []),
                    "last_seen": now,
                    "source": source,
                }
                return True
            # 重复身份检测：同一 node_id 的源 IP 在窗口内多次变化
            self._record_ip_change(node_id, existing["ip"], ip, now)
            # 存活证据必刷新；记录字段仅在 seq 不旧时更新，防止乱序旧包回滚
            existing["last_seen"] = now
            existing["source"] = source
            if int(seq) >= int(existing["seq"]):
                existing["ip"] = ip
                existing["name"] = name
                existing["port"] = port
                existing["seq"] = seq
                existing["printers"] = copy.deepcopy(printers or [])
            return False

    def _record_ip_change(
        self, node_id: str, old_ip: str, new_ip: str, now: float
    ) -> None:
        if old_ip == new_ip:
            return
        history = self._ip_history.setdefault(node_id, [])
        history.append((now, new_ip))
        cutoff = now - self.DUP_WINDOW
        history[:] = [entry for entry in history if entry[0] >= cutoff]
        if len(history) >= self.DUP_THRESHOLD:
            self._duplicate_ids.add(node_id)
            log.warning(
                "疑似重复 node_id：%s 在 %.0fs 内源 IP 变化 %d 次：%s",
                node_id,
                self.DUP_WINDOW,
                len(history),
                [entry[1] for entry in history],
            )

    def duplicate_node_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._duplicate_ids)

    def is_duplicate(self, node_id: str) -> bool:
        with self._lock:
            return node_id in self._duplicate_ids

    def all_nodes(self) -> list[dict]:
        """对外视图：去掉内部 last_seen 字段。"""
        with self._lock:
            view = []
            for node in self._nodes.values():
                item = copy.deepcopy(node)
                item.pop("last_seen", None)
                view.append(item)
            return view

    def evict_expired(self, timeout: float) -> list[str]:
        """剔除 last_seen 超过 timeout 的节点，返回被移除的 node_id 列表。"""
        with self._lock:
            now = time.monotonic()
            expired = [
                node_id
                for node_id, node in self._nodes.items()
                if now - node["last_seen"] > float(timeout)
            ]
            for node_id in expired:
                del self._nodes[node_id]
                self._ip_history.pop(node_id, None)
                self._duplicate_ids.discard(node_id)
            return expired

    def update_fields(
        self,
        node_id: str,
        ip: str,
        name: str,
        port: int,
        seq: int,
        printers: list,
    ) -> bool:
        """Gossip 间接路径：仅当远端 seq 更高时更新记录字段，绝不碰 last_seen。"""
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None or int(seq) <= int(node["seq"]):
                return False
            node["ip"] = ip
            node["name"] = name
            node["port"] = port
            node["seq"] = seq
            node["printers"] = copy.deepcopy(printers or [])
            return True


class KnownAddresses:
    """已知地址簿：间接证据存放处，不显示在线、不参与 last_seen 剔除。

    条目在外部 compact 字段之外，额外维护退避调度：
    ``fails``（连续失败次数）、``last_attempt``、``last_result``、``next_due``。
    """

    # 失败退避：2,4,8,16,32,60 封顶
    _BACKOFF_BASE = 2
    _BACKOFF_CAP = 60

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: dict[str, dict] = {}

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            return copy.deepcopy(self._items)

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def contains(self, node_id: str) -> bool:
        with self._lock:
            return node_id in self._items

    def upsert(self, entry: dict) -> None:
        """按高 seq 胜合并外部条目；同 seq 允许幂等写入，低 seq 忽略。"""
        node_id = entry.get("node_id")
        if node_id is None:
            return
        with self._lock:
            old = self._items.get(node_id)
            if old is not None and int(entry.get("seq", 0)) < int(old["seq"]):
                return
            item = {
                "node_id": node_id,
                "ip": entry.get("ip"),
                "port": entry.get("port"),
                "name": entry.get("name"),
                "seq": entry.get("seq"),
                "printers": copy.deepcopy(entry.get("printers", [])),
                "last_attempt": old["last_attempt"] if old else 0.0,
                "last_result": old["last_result"] if old else "",
                "fails": old["fails"] if old else 0,
                "next_due": old["next_due"] if old else 0.0,
            }
            self._items[node_id] = item

    def all(self) -> list[dict]:
        """导出 compact（含 last_attempt/last_result 供调试）。"""
        with self._lock:
            return [copy.deepcopy(item) for item in self._items.values()]

    def mark_result(self, node_id: str, ok: bool) -> None:
        with self._lock:
            item = self._items.get(node_id)
            if item is None:
                return
            item["last_attempt"] = time.monotonic()
            if ok:
                item["fails"] = 0
                item["last_result"] = "ok"
                item["next_due"] = item["last_attempt"]
            else:
                item["fails"] = item.get("fails", 0) + 1
                item["last_result"] = "fail"
                delay = min(
                    self._BACKOFF_BASE * (2 ** (item["fails"] - 1)),
                    self._BACKOFF_CAP,
                )
                item["next_due"] = item["last_attempt"] + delay

    def pick_probe_targets(self, limit: int) -> list[dict]:
        """选出到期可探测地址，最久未尝试者优先。"""
        now = time.monotonic()
        with self._lock:
            due = [
                copy.deepcopy(item)
                for item in self._items.values()
                if item["next_due"] <= now
            ]
        due.sort(key=lambda x: x["last_attempt"])
        return due[: int(limit)]

    def remove(self, node_id: str) -> None:
        with self._lock:
            self._items.pop(node_id, None)


# ===========================================================================
# 后台组件（M1 占位）
# ===========================================================================
class _IdleComponent(threading.Thread):
    """占位组件：仅响应 stop_event 等待，不做任何真实 IO。"""

    def __init__(self, stop_event: threading.Event, component_name: str) -> None:
        super().__init__(name=component_name, daemon=True)
        self._stop_event = stop_event

    def run(self) -> None:
        while not self._stop_event.is_set():
            self._stop_event.wait(0.2)

    def close(self) -> None:
        """释放组件持有的资源（占位实现无资源）。"""


class UdpDiscovery(threading.Thread):
    """UDP 广播发现：周期 ANNOUNCE、接收入表、新节点单播回礼。"""

    def __init__(
        self,
        stop_event: threading.Event,
        live: LiveTable,
        local_info_provider,
        port: int,
        announce_interval: float,
    ) -> None:
        super().__init__(name="PrintMesh-UdpDiscovery", daemon=True)
        self._stop_event = stop_event
        self._live = live
        self._info = local_info_provider
        self._port = int(port)
        self._interval = float(announce_interval)
        self._sock: socket.socket | None = None

    def _make_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Linux 单机多实例共享同一发现端口时需要；平台不支持则忽略
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", self._port))
        sock.settimeout(0.5)
        return sock

    def run(self) -> None:
        try:
            self._sock = self._make_socket()
        except OSError:
            log.exception("UDP socket 绑定端口 %d 失败", self._port)
            return  # M7 增加退避重建
        try:
            self._startup_burst()
            next_announce = 0.0
            while not self._stop_event.is_set():
                now = time.monotonic()
                if now >= next_announce:
                    self._send_announce(protocol.BROADCAST_ADDR)
                    next_announce = now + self._interval
                try:
                    data, addr = self._sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    if self._stop_event.is_set():
                        break
                    log.exception("recvfrom 错误")
                    continue
                self._handle_datagram(data, addr)
        finally:
            self._close_socket()

    def _startup_burst(self) -> None:
        for _ in range(3):
            if self._stop_event.is_set():
                break
            self._send_announce(protocol.BROADCAST_ADDR)
            self._stop_event.wait(0.3)

    def _send_announce(self, target: str) -> None:
        if self._sock is None:
            return
        try:
            info = self._info()
            message = protocol.build_announce(
                info["node_id"],
                info["name"],
                info["ip"],
                info["port"],
                info["seq"],
                info["printers"],
            )
            self._sock.sendto(
                protocol.encode_message(message), (target, self._port)
            )
        except Exception:  # noqa: BLE001
            log.exception("发送 announce 到 %s 失败", target)

    def _handle_datagram(self, data: bytes, addr) -> None:
        message = protocol.decode_message(data)
        if not message or not protocol.validate_announce(message):
            return
        own = self._info()
        if message.get("node_id") == own["node_id"]:
            return  # 丢弃自己的广播
        is_new = self._live.upsert(
            message["node_id"],
            message.get("ip") or addr[0],
            message["name"],
            message["port"],
            message["seq"],
            message.get("printers", []),
            source="udp",
        )
        if is_new:
            self._send_announce(addr[0])  # 单播回礼加速收敛

    def close(self) -> None:
        self._close_socket()

    def _close_socket(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:  # noqa: BLE001
                log.exception("关闭 UDP socket 失败")
            self._sock = None


def _make_handler_class(fabric: "PrintFabric", slots: threading.BoundedSemaphore):
    """构造绑定了 fabric 与并发信号量的 HTTP 请求处理器类。"""

    class _MeshHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        # -- GET ----------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/info":
                self._send_json(200, fabric.local_info())
            elif path == "/printers":
                self._send_json(200, fabric.local_printers())
            elif path == "/peers":
                self._with_slot(lambda: self._send_json(200, fabric.compact_peers()))
            else:
                self._error(404, "not found")

        # -- POST ---------------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/peers":
                self._with_slot(self._handle_peers_post)
            elif path == "/job":
                self._with_slot(self._handle_job)
            elif path == "/document":
                self._with_slot(self._handle_document)
            else:
                self._error(404, "not found")

        def _handle_peers_post(self) -> None:
            body = self._read_body()
            remote = protocol.parse_json(body)
            if not isinstance(remote, list):
                self._error(400, "expected compact list")
                return
            fabric.merge_peers(remote, direct_ip=self.client_address[0])
            self._send_json(200, fabric.compact_peers())

        def _handle_job(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                length = 0
            if length > fabric.max_job_size:
                # 分块丢弃 body（不保留、不占大内存），再回 413 并关闭连接
                self._discard_body(length)
                self._error(413, "payload too large", close=True)
                return
            body = self._read_body()
            printer_name = self.headers.get("X-Printer-Name")
            job_name = self.headers.get("X-Job-Name", "remote-job")
            if not body:
                self._error(400, "empty body")
                return
            if not printer_name:
                self._error(400, "missing X-Printer-Name header")
                return
            if not printer_win.printer_exists(printer_name):
                self._error(404, "printer not found")
                return
            job_id = fabric.jobs.new_job_id()
            fabric.jobs.record(
                {
                    "job_id": job_id,
                    "direction": "in",
                    "target_node": fabric.cfg_get("node_name", ""),
                    "printer": printer_name,
                    "size": len(body),
                    "state": "printing",
                    "error": "",
                }
            )
            log.info("入站 /job：来自 %s，打印机 %s，%d 字节，job %s",
                     self.client_address[0], printer_name, len(body), job_id)
            result = fabric.submit_print(
                printer_name, body, job_name or job_id
            )
            state = "done" if result["ok"] else "error"
            fabric.jobs.update(job_id, state, result["error"])
            if result["ok"]:
                log.info("入站 /job 完成：job %s，打印机 %s，状态 done",
                         job_id, printer_name)
            else:
                log.error("入站 /job 失败：job %s，原因 %s",
                          job_id, result["error"])
            self._send_json(
                200,
                {
                    "ok": result["ok"],
                    "job_id": job_id,
                    "error": result["error"],
                },
            )

        def _handle_document(self) -> None:
            """接收中性 PDF 文档并渲染到本机指定打印机（跨节点入口）。"""
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                length = 0
            if length > fabric.max_job_size:
                self._discard_body(length)
                self._error(413, "payload too large", close=True)
                return
            body = self._read_body()
            printer_name = self.headers.get("X-Printer-Name")
            job_name = self.headers.get("X-Job-Name", "document-job")
            if not body:
                self._error(400, "empty body")
                return
            if not printer_name:
                self._error(400, "missing X-Printer-Name header")
                return
            if not printer_win.printer_exists(printer_name):
                self._error(404, "printer not found")
                return
            job_id = fabric.jobs.new_job_id()
            fabric.jobs.record(
                {
                    "job_id": job_id,
                    "direction": "in",
                    "target_node": fabric.cfg_get("node_name", ""),
                    "printer": printer_name,
                    "size": len(body),
                    "state": "printing",
                    "error": "",
                }
            )
            log.info("入站 /document：来自 %s，打印机 %s，%d 字节，job %s",
                     self.client_address[0], printer_name, len(body), job_id)
            result = document_render.render_pdf_to_printer(
                fabric.cfg, printer_name, body
            )
            state = "done" if result["ok"] else "error"
            fabric.jobs.update(job_id, state, result["error"])
            if result["ok"]:
                log.info("入站 /document 完成：job %s，打印机 %s，done",
                         job_id, printer_name)
            else:
                log.error("入站 /document 失败：job %s，原因 %s",
                          job_id, result["error"])
            self._send_json(
                200,
                {
                    "ok": result["ok"],
                    "job_id": job_id,
                    "error": result["error"],
                },
            )

        # -- 工具 ---------------------------------------------------------
        def _with_slot(self, action) -> None:
            if not slots.acquire(blocking=False):
                self._error(503, "busy")
                return
            try:
                action()
            except Exception:  # noqa: BLE001
                log.exception("HTTP 请求处理异常")
                self._error(500, "internal error")
            finally:
                slots.release()

        def _read_body(self) -> bytes:
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                return b""
            if length <= 0:
                return b""
            return self.rfile.read(length)

        def _discard_body(self, length: int) -> None:
            remaining = int(length)
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)

        def _send_json(self, code: int, obj, close: bool = False) -> None:
            body = protocol.encode_message(obj)
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)

        def _error(self, code: int, message: str, close: bool = False) -> None:
            self._send_json(code, {"error": message}, close=close)

        def log_message(self, fmt: str, *args) -> None:  # noqa: A003
            log.debug("HTTP %s - %s", self.address_string(), fmt % args)

    return _MeshHandler


class HttpApiServer(threading.Thread):
    """TCP/HTTP API：ThreadingHTTPServer 封装，受 stop_event 控制。"""

    def __init__(
        self,
        stop_event: threading.Event,
        fabric: "PrintFabric",
        max_concurrency: int,
    ) -> None:
        super().__init__(name="PrintMesh-HttpApiServer", daemon=True)
        self._stop_event = stop_event
        self._fabric = fabric
        self._slots = threading.BoundedSemaphore(max(1, int(max_concurrency)))
        self._httpd: ThreadingHTTPServer | None = None
        self.bind_error: str | None = None

    def run(self) -> None:
        port = int(self._fabric.cfg_get("port", protocol.DEFAULT_PORT))
        try:
            httpd = ThreadingHTTPServer(
                ("", port),
                _make_handler_class(self._fabric, self._slots),
            )
        except OSError as exc:
            self.bind_error = str(exc)
            log.exception("HTTP 绑定端口 %d 失败", port)
            return
        httpd.daemon_threads = True
        httpd.timeout = 0.5
        self._httpd = httpd
        try:
            while not self._stop_event.is_set():
                httpd.handle_request()
        finally:
            httpd.server_close()
            self._httpd = None

    def close(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.server_close()
            except Exception:  # noqa: BLE001
                log.exception("关闭 HTTP 服务失败")


# ---------------------------------------------------------------------------
# HTTP 客户端（标准库 urllib，不引 requests）
# ---------------------------------------------------------------------------
def http_get_json(url: str, timeout: float = 2.0):
    """GET 并解析 JSON；任何异常返回 None。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return protocol.decode_message(response.read())
    except Exception:  # noqa: BLE001
        return None


def http_post_json(url: str, obj, timeout: float = 2.0):
    """POST JSON 并解析响应；任何异常返回 None。"""
    try:
        request = urllib.request.Request(
            url,
            data=protocol.encode_message(obj),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return protocol.decode_message(response.read())
    except Exception:  # noqa: BLE001
        return None


def http_post_raw(url: str, data: bytes, headers: dict | None = None,
                  timeout: float = 5.0) -> dict:
    """POST 原始字节，返回解析后的 JSON；任何异常都转为统一错误 dict，不抛。"""
    try:
        request = urllib.request.Request(
            url, data=data, headers=headers or {}, method="POST"
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            parsed = protocol.parse_json(response.read())
            return parsed if isinstance(parsed, dict) else {
                "ok": False, "error": "响应格式错误"
            }
    except urllib.error.HTTPError as exc:
        try:
            parsed = protocol.parse_json(exc.read())
        except Exception:  # noqa: BLE001
            parsed = None
        if isinstance(parsed, dict):
            parsed.setdefault("ok", False)
            return parsed
        return {"ok": False, "error": f"HTTP {exc.code}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


class JobTracker:
    """内存作业记录，线程安全，保留最新 maxlen 条。"""

    def __init__(self, maxlen: int = 200) -> None:
        self._lock = threading.RLock()
        self._jobs: deque = deque(maxlen=maxlen)

    @staticmethod
    def new_job_id() -> str:
        return uuid.uuid4().hex[:12]

    def record(self, job: dict) -> None:
        with self._lock:
            job.setdefault("ts", time.time())
            self._jobs.append(job)

    def update(self, job_id: str, state: str, error: str = "") -> None:
        with self._lock:
            for job in self._jobs:
                if job["job_id"] == job_id:
                    job["state"] = state
                    if error:
                        job["error"] = error
                    return

    def list_jobs(self) -> list[dict]:
        with self._lock:
            return [dict(job) for job in reversed(self._jobs)]

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            for job in self._jobs:
                if job["job_id"] == job_id:
                    return dict(job)
        return None


class MaintenanceLoop(threading.Thread):
    """维护循环：剔除 / live 健康探测 / known 探测 / gossip 轮询 / 快照。"""

    def __init__(
        self,
        stop_event: threading.Event,
        fabric: "PrintFabric",
        node_timeout: float,
        gossip_interval: float,
        probe_limit: int = 3,
        snapshot_interval: float = 5.0,
    ) -> None:
        super().__init__(name="PrintMesh-Maintenance", daemon=True)
        self._stop_event = stop_event
        self._fabric = fabric
        self._timeout = float(node_timeout)
        self._gossip_interval = float(gossip_interval)
        self._probe_limit = int(probe_limit)
        self._snapshot_interval = float(snapshot_interval)
        self._gossip_cursor = 0
        self._last_gossip = 0.0
        self._last_known = 0.0
        self._last_snapshot = 0.0

    def run(self) -> None:
        while not self._stop_event.is_set():
            if self._stop_event.wait(1.0):
                break
            try:
                self._tick(time.monotonic())
            except Exception:  # noqa: BLE001
                log.exception("维护循环异常")

    def _tick(self, now: float) -> None:
        # 先快照，剔除后把下线节点转入 known，保留其打印机清单（离线仍可绑定）
        prior = self._fabric.live.snapshot()
        for node_id in self._fabric.live.evict_expired(self._timeout):
            node = prior.get(node_id)
            if node:
                self._fabric.known.upsert(
                    {
                        "node_id": node_id,
                        "ip": node["ip"],
                        "port": node["port"],
                        "name": node["name"],
                        "seq": node["seq"],
                        "printers": node["printers"],
                    }
                )
            log.info("节点超时剔除：%s", node_id)

        self._probe_live(now)

        if now - self._last_known >= 2.0:
            self._last_known = now
            self._probe_known()

        if now - self._last_gossip >= self._gossip_interval:
            self._last_gossip = now
            self._gossip()

        if now - self._last_snapshot >= self._snapshot_interval:
            self._last_snapshot = now
            self._fabric.save_snapshot()

    def _probe_live(self, now: float) -> None:
        for node_id, node in self._fabric.live.snapshot().items():
            if now - node["last_seen"] < 0.5 * self._timeout:
                continue
            info = http_get_json(
                self._fabric.base_url(node["ip"], node["port"]) + "/info"
            )
            if info and info.get("node_id") == node_id:
                self._fabric.live.upsert_direct(
                    node_id,
                    info["ip"],
                    info["name"],
                    info["port"],
                    info["seq"],
                    info["printers"],
                    source="probe",
                )
            # 失败不续命，到点由 evict 剔除

    def _probe_known(self) -> None:
        for item in self._fabric.known.pick_probe_targets(self._probe_limit):
            node_id = item["node_id"]
            info = http_get_json(
                self._fabric.base_url(item["ip"], item["port"]) + "/info"
            )
            if info and info.get("node_id") == node_id:
                self._fabric.live.upsert_direct(
                    node_id,
                    info["ip"],
                    info["name"],
                    info["port"],
                    info["seq"],
                    info["printers"],
                    source="probe",
                )
                self._fabric.known.remove(node_id)
                self._fabric.pull_full_table(item["ip"], item["port"])
            else:
                self._fabric.known.mark_result(node_id, ok=False)

    def _gossip(self) -> None:
        nodes = self._fabric.live.all_nodes()
        if not nodes:
            return
        target = nodes[self._gossip_cursor % len(nodes)]
        self._gossip_cursor += 1
        remote = http_post_json(
            self._fabric.base_url(target["ip"], target["port"]) + "/peers",
            self._fabric.compact_peers(),
        )
        if isinstance(remote, list):
            self._fabric.merge_peers(remote, direct_ip=target["ip"])

    def close(self) -> None:
        pass


class RelayListener(threading.Thread):
    """单台打印机的 9100 语义 RAW 监听：连接→收字节→EOF 即一个作业。"""

    def __init__(
        self,
        stop_event: threading.Event,
        printer_name: str,
        port: int,
        submit,
        max_conn: int = 4,
        max_size: int = 16 * 1024 * 1024,
        idle_timeout: float = 60.0,
    ) -> None:
        super().__init__(name=f"PrintMesh-Relay-{port}", daemon=True)
        self._stop_event = stop_event
        self._printer = printer_name
        self._port = int(port)
        self._submit = submit
        self._max_conn = int(max_conn)
        self._max_size = int(max_size)
        self._idle = float(idle_timeout)
        self._srv: socket.socket | None = None
        self._active = 0
        self._guard = threading.Lock()

    def _make_socket(self) -> socket.socket:
        # 不设置 SO_REUSEADDR：Windows 上该选项会允许两个 socket 绑定同一端口，
        # 导致连接被先绑定者静默抢走。保持独占绑定，端口冲突时直接硬报错，
        # 由 RawRelayManager 的端口预留/自愈逻辑负责避让。
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("0.0.0.0", self._port))
        sock.listen(8)
        sock.settimeout(0.5)
        return sock

    def prepare(self) -> bool:
        """先实际绑定（不启动线程），供管理器原子地决定端口。"""
        try:
            self._srv = self._make_socket()
            return True
        except OSError:
            log.exception("中继端口 %d 绑定失败，将尝试其他端口", self._port)
            return False

    def run(self) -> None:
        if self._srv is None:
            if not self.prepare():
                return
        try:
            while not self._stop_event.is_set() and self._srv is not None:
                try:
                    conn, addr = self._srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if self._stop_event.is_set() or self._srv is None:
                        break
                    log.exception("accept 错误")
                    break
                with self._guard:
                    if self._active >= self._max_conn:
                        conn.close()
                        log.warning("中继 %s 连接数超限，拒绝新连接", self._port)
                        continue
                    self._active += 1
                threading.Thread(
                    target=self._handle_conn,
                    args=(conn, addr),
                    name=f"PrintMesh-RelayConn-{self._port}",
                    daemon=True,
                ).start()
        finally:
            self._close_server()

    def _handle_conn(self, conn: socket.socket, addr) -> None:
        log.info("中继端口 %d 收到连接：%s", self._port, addr)
        try:
            conn.settimeout(self._idle)
            buffer = bytearray()
            while True:
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    log.warning("中继连接空闲超时，关闭：%s", addr)
                    conn.close()
                    return
                if not chunk:
                    break  # 对端 EOF：作业边界
                buffer.extend(chunk)
                if len(buffer) > self._max_size:
                    log.warning("中继 %d 数据超过 %d 字节，中止且不提交：%s",
                                self._port, self._max_size, addr)
                    conn.close()
                    return
            if buffer:
                # EOF 触发恰好一次提交
                log.info("中继 %d 收到完整作业 %d 字节，提交打印机 %s：%s",
                         self._port, len(buffer), self._printer, addr)
                result = self._submit(
                    self._printer, bytes(buffer), f"relay-{self._port}"
                )
                if result.get("ok"):
                    log.info("中继作业提交成功：打印机=%s 端口=%d 字节=%d",
                             self._printer, self._port, len(buffer))
                else:
                    log.error("中继作业提交失败：端口=%d 原因=%s",
                              self._port, result.get("error"))
            else:
                log.info("中继 %d 连接关闭但无数据，未提交：%s", self._port, addr)
        except Exception:  # noqa: BLE001
            log.exception("中继连接处理异常：%s", addr)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            with self._guard:
                self._active -= 1

    @property
    def active_connections(self) -> int:
        return self._active

    def close(self) -> None:
        self._close_server()

    def _close_server(self) -> None:
        if self._srv is not None:
            try:
                self._srv.close()
            except Exception:  # noqa: BLE001
                log.exception("关闭中继监听 %s 失败", self._port)
            self._srv = None


class RawRelayManager(threading.Thread):
    """管理全部 RelayListener：稳定端口分配、reconcile、relay_map 持久化。"""

    def __init__(
        self,
        stop_event: threading.Event,
        fabric: "PrintFabric",
    ) -> None:
        super().__init__(name="PrintMesh-RawRelay", daemon=True)
        self._stop_event = stop_event
        self._fabric = fabric
        self._cfg = fabric.cfg
        self._listeners: dict[str, RelayListener] = {}
        self._relay_map: dict[str, int] = self._load_map()

    # -- 持久化 ----------------------------------------------------------
    def _load_map(self) -> dict[str, int]:
        raw = self._cfg.get("relay_map", "")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return {str(k): int(v) for k, v in data.items()}
        except (ValueError, TypeError):
            log.warning("relay_map 解析失败，重新建立")
            return {}

    def _save_map(self) -> None:
        self._cfg.set(
            "relay_map", json.dumps(self._relay_map, ensure_ascii=False)
        )

    # -- 线程主体 --------------------------------------------------------
    def run(self) -> None:
        while not self._stop_event.is_set():
            if self._stop_event.wait(2.0):
                break
            try:
                self.reconcile()
            except Exception:  # noqa: BLE001
                log.exception("中继 reconcile 异常")

    def _ingress_port(self) -> int:
        """Slime 入口保留端口：任何中继都不允许占用。"""
        return int(self._cfg.get("slime_ingress_port", 38410) or 38410)

    # -- reconcile -------------------------------------------------------
    def reconcile(self) -> list:
        # 排除 Slime 代理队列自身：它只做入口，绝不能再建中继（否则回环）
        current = {p["name"]: p for p in self._fabric.shared_local_printers()}
        changes: list = []

        # 自愈：把粘在 Slime 入口保留端口上的中继迁走（含历史遗留的 sticky 映射）
        changes.extend(self._evict_ingress_collision())

        # 清理已不存在（含 Slime）的持久化映射
        for stale in [k for k in self._relay_map if k not in current]:
            del self._relay_map[stale]
            changes.append(("prune-map", stale))

        for name in current:
            if name in self._listeners:
                continue
            port = self._start_on_free_port(name)
            changes.append(("add", name, port))

        for name in list(self._listeners):
            if name not in current:
                self._stop_listener(name)
                changes.append(("remove", name))

        if changes:
            self._save_map()
            self._fabric.bump_seq()
            log.info("中继 reconcile 变更：%s", changes)
        return changes

    def _evict_ingress_collision(self) -> list:
        """停掉并清除占用入口保留端口的中继，使其随后在空闲端口重建。"""
        reserved = self._ingress_port()
        changes: list = []
        for name in [k for k, v in self._relay_map.items() if v == reserved]:
            if name in self._listeners:
                self._stop_listener(name)
            del self._relay_map[name]
            changes.append(("evict-ingress", name))
            log.warning(
                "中继 %s 占用 Slime 入口端口 %d，已迁出并将重新分配空闲端口",
                name,
                reserved,
            )
        return changes

    def _start_on_free_port(self, name: str) -> int:
        reserved = self._ingress_port()
        # 优先使用持久化端口；保留端口禁用，被占用则顺延
        if name in self._relay_map:
            candidate = self._relay_map[name]
            if candidate != reserved and self._try_start(name, candidate):
                return candidate

        base = int(self._cfg.get("relay_base", 38400))
        used = set(self._relay_map.values())
        offset = 0
        while True:
            candidate = base + offset
            if (
                candidate not in used
                and candidate != reserved
                and self._try_start(name, candidate)
            ):
                self._relay_map[name] = candidate
                return candidate
            offset += 1

    def _try_start(self, name: str, port: int) -> bool:
        listener = RelayListener(
            self._stop_event,
            name,
            port,
            self._fabric.submit_for_relay,
            max_conn=int(self._cfg.get("max_relay_conn", 4)),
            max_size=self._fabric.max_job_size,
            idle_timeout=float(self._cfg.get("relay_idle_timeout", 60)),
        )
        if not listener.prepare():
            return False
        listener.start()
        self._listeners[name] = listener
        return True

    def _stop_listener(self, name: str) -> None:
        listener = self._listeners.pop(name, None)
        if listener is not None:
            listener.close()
            listener.join(1.0)

    def relay_port_of(self, name: str) -> int | None:
        return self._relay_map.get(name)

    def close(self) -> None:
        for name in list(self._listeners):
            self._stop_listener(name)
        self._save_map()


class SlimeIngressListener(RelayListener):
    """Slime 代理打印机的统一入口（区别于每台打印机一个的中继）。

    复用 RelayListener 的连接/收包/EOF 作业边界逻辑，仅把"提交固定打印机"
    替换为路由回调：收到的是客户端已用目标机驱动渲染好的 RAW，由
    PrintFabric.route_ingress 决定目标并直投。
    """

    def __init__(
        self,
        stop_event: threading.Event,
        port: int,
        router,
        max_conn: int = 4,
        max_size: int = 16 * 1024 * 1024,
        idle_timeout: float = 60.0,
    ) -> None:
        super().__init__(
            stop_event,
            "Slime",
            int(port),
            submit=None,
            max_conn=int(max_conn),
            max_size=int(max_size),
            idle_timeout=float(idle_timeout),
        )
        self._router = router
        # 用路由 shim 替换父类的固定提交回调，复用全部收包逻辑
        self._submit = self._route

    def _route(self, _printer, data: bytes, job_name: str) -> dict:
        return self._router(data, job_name)


# ===========================================================================
# 线程监督（M7 自愈）
# ===========================================================================
class SupervisedThread(threading.Thread):
    """包装组件工厂：worker 意外死亡时按指数退避（0.5→8s）+ 抖动重启。"""

    BASE_BACKOFF = 0.5
    MAX_BACKOFF = 8.0

    def __init__(
        self,
        name: str,
        factory,
        stop_event: threading.Event,
        initial_worker=None,
    ) -> None:
        super().__init__(name=name, daemon=True)
        self._factory = factory
        self._stop_event = stop_event
        self._initial_worker = initial_worker
        self.restarts = 0
        self.last_error = ""

    def close(self) -> None:
        """停止信号已由外部设置，这里仅占位以匹配组件 close 协议。"""

    def run(self) -> None:
        delay = self.BASE_BACKOFF
        worker = self._initial_worker
        self._initial_worker = None
        while not self._stop_event.is_set():
            if worker is None:
                try:
                    worker = self._factory()
                except Exception:  # noqa: BLE001
                    log.exception("组件 %s 重建失败", self.name)
                    if self._stop_event.wait(self._jittered(delay)):
                        return
                    delay = min(delay * 2, self.MAX_BACKOFF)
                    continue

            if not worker.is_alive():
                worker.start()
            while worker.is_alive() and not self._stop_event.is_set():
                worker.join(0.5)

            if self._stop_event.is_set():
                close = getattr(worker, "close", None)
                if callable(close):
                    close()
                return

            # 未收到停止信号 worker 却结束 = 异常死亡
            worker = None
            self.restarts += 1
            self.last_error = "worker exited unexpectedly"
            log.warning(
                "组件 %s 异常退出，%.1fs 后重启（第 %d 次）",
                self.name,
                delay,
                self.restarts,
            )
            if self._stop_event.wait(self._jittered(delay)):
                return
            delay = min(delay * 2, self.MAX_BACKOFF)

    @staticmethod
    def _jittered(delay: float) -> float:
        return float(delay) + random.uniform(0.0, 0.25 * float(delay))


# ===========================================================================
# dry_run 演练落盘（M7）
# ===========================================================================
class DryRunSink:
    """演练模式：把 RAW 数据写入固定临时目录，启动清理、数量封顶。"""

    MAX_FILES = 50
    SUFFIX = ".raw"

    def __init__(self, directory: str | Path | None = None) -> None:
        self._dir = Path(
            directory or Path(tempfile.gettempdir()) / "printmesh_dry_run"
        )

    @property
    def directory(self) -> Path:
        return self._dir

    def cleanup(self) -> None:
        if not self._dir.exists():
            return
        for file in self._dir.glob(f"*{self.SUFFIX}"):
            try:
                file.unlink()
            except OSError:
                log.exception("清理 dry_run 旧文件失败：%s", file)

    def write(self, printer_name: str, data: bytes, job_name: str) -> str:
        self._dir.mkdir(parents=True, exist_ok=True)
        existing = sorted(
            self._dir.glob(f"*{self.SUFFIX}"), key=lambda p: p.stat().st_mtime
        )
        while len(existing) >= self.MAX_FILES:
            oldest = existing.pop(0)
            try:
                oldest.unlink()
            except OSError:
                break
        stamp = time.strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(printer_name))
        name = f"{stamp}_{safe}_{uuid.uuid4().hex[:6]}{self.SUFFIX}"
        target = self._dir / name
        target.write_bytes(bytes(data))
        return str(target)


# ===========================================================================
# 门面
# ===========================================================================
class PrintFabric:
    """入口唯一接触对象：对外暴露全部能力，内部装配后台组件。"""

    def __init__(self, cfg_view: Any) -> None:
        self._cfg = cfg_view
        protocol.ensure_identity(cfg_view)

        self._stop_event = threading.Event()
        self.live = LiveTable()
        self.known = KnownAddresses()
        self.jobs = JobTracker()

        # 单调记录版本：从持久化配置恢复，重启不回退
        self._seq = int(cfg_view.get("record_seq", 0) or 0)

        self._running = False
        # start/stop 生命周期锁：自启动宿主可能在启动动作尚未结束时请求停止
        # （刷新脚本列表/退出），没有锁时 stop 会看到 _running=False 直接返回，
        # 留下仍在监听的线程。RLock 允许 start 内部复用。
        self._lifecycle_lock = threading.RLock()
        self._components: list[_IdleComponent] = []
        self._local_printers: list[dict] = []
        self._relay_manager: RawRelayManager | None = None
        # 停止后中继管理器会被清空；保留最后一次端口快照供 ports_released() 探测
        self._last_relay_ports: list[int] = []
        self._dry_sink = DryRunSink()
        # 最近一次启动/停止/渲染失败的摘要，供 status() 只读暴露
        self._last_error = ""
        self._deprecated_logged = False

    @property
    def cfg(self):
        return self._cfg

    @property
    def is_dry_run(self) -> bool:
        return bool(self._cfg.get("dry_run", False))

    def local_ip(self) -> str:
        return protocol.get_local_ip(self._cfg.get("bind_iface", ""))

    def submit_print(self, printer_name: str, data: bytes, job_name: str) -> dict:
        """统一打印提交入口：dry_run 落盘；否则按设备能力分流。

        - 主机基/GDI 打印机（注册表不声明任何直通语言，如 Deli）：走本地
          GDI 文本后端渲染，客户端无需安装对应驱动；
        - 声明 EPL/ZPL/PCL 等语言的设备：走 RAW 字节透传。
        """
        if self.is_dry_run:
            path = self._dry_sink.write(printer_name, data, job_name)
            log.info("dry_run 落盘不打印：%s", path)
            return {"ok": True, "error": "", "dry_run": True, "path": path}
        languages = printer_win.get_printer_languages(printer_name)
        if not languages and printer_win.gdi_backend_supported():
            return printer_win.submit_gdi_text_print_job(
                printer_name, data, job_name
            )
        return printer_win.submit_raw_print_job(printer_name, data, job_name)

    def submit_for_relay(self, printer_name: str, data: bytes, job_name: str) -> dict:
        """中继提交入口，复用统一入口以支持 dry_run。"""
        return self.submit_print(printer_name, data, job_name)

    # ------------------------------------------------------------------
    # Slime 代理入口路由
    # ------------------------------------------------------------------
    def route_ingress(self, data: bytes, job_name: str) -> dict:
        """Slime 入口作业：固定 PDF 渲染，不再支持 RAW 透传。

        Slime 固定队列（Microsoft Print to PDF）产出 PDF：
        - 本地目标：始终用 SumatraPDF 渲染到目标打印机；
        - 跨节点目标：始终 POST 到对端 ``/document``，由对端本地渲染。
        渲染器缺失时明确失败，禁止静默回退 RAW。
        """
        spec = str(self._cfg.get("slime_target", "") or "").strip()
        target = self._parse_target(spec)
        if not target:
            return {"ok": False, "error": f"无法解析 Slime 目标：{spec or 'default'}"}
        qn = self.slime_queue_name()
        if target["kind"] == "local":
            # 回环护栏：本地目标绝不能是代理队列自身
            if target["printer"] == qn:
                log.error("检测到 Slime 回环目标，已阻止：目标=%s", qn)
                return {"ok": False, "error": f"Slime 路由目标不能是代理队列自身（{qn}）"}
            if not document_render.renderer_available(self._cfg):
                self._last_error = "renderer_missing"
                return {
                    "ok": False,
                    "error": "renderer_missing: " + document_render.renderer_path(self._cfg),
                }
            if self.is_dry_run:
                path = self._dry_sink.write(target["printer"], data, job_name)
                return {"ok": True, "error": "", "dry_run": True, "path": path}
            log.info("Slime 本地渲染：打印机=%s 字节=%d 作业=%s",
                     target["printer"], len(data), job_name)
            result = document_render.render_pdf_to_printer(
                self._cfg, target["printer"], data
            )
            if not result.get("ok"):
                self._last_error = str(result.get("error", "") or "render_failed")
            return result
        # 节点目标：不允许指向自身节点（否则无意义回环）
        if target["node_id"] == self._cfg.get("node_id"):
            return {"ok": False, "error": "节点目标不能是本机，请改用 local: 目标"}
        log.info("Slime 跨节点转发：节点=%s 打印机=%s 字节=%d",
                 target["node_id"], target["printer"], len(data))
        return self._submit_remote_document(
            target["node_id"], target["printer"], data, job_name
        )

    def _parse_target(self, spec: str) -> dict | None:
        """把配置解析为 {kind, node_id, printer}；无法解析返回 None。"""
        s = (spec or "").strip()
        if s.lower().startswith("node:"):
            rest = s.split(":", 1)[1]
            node_id, sep, printer = rest.partition("/")
            node_id = node_id.strip()
            printer = printer.strip()
            if not node_id or not sep or not printer:
                return None
            return {"kind": "node", "node_id": node_id, "printer": printer}
        printer = self._resolve_local_printer(s)
        if not printer:
            return None
        return {
            "kind": "local",
            "node_id": self._cfg.get("node_id"),
            "printer": printer,
        }

    def _resolve_local_printer(self, spec: str) -> str | None:
        qn = self.slime_queue_name()
        if not spec or spec.lower() in ("default", "local:default"):
            current = printer_win.get_default_printer()
            if current and current != qn:
                return current
            # 默认机是 Slime 自身或缺失：回退到第一台物理非 Slime 打印机
            return self._fallback_printer(qn)
        if spec.lower().startswith("local:"):
            name = spec.split(":", 1)[1].strip()
            return name if (name != qn and printer_win.printer_exists(name)) else None
        # 裸打印机名
        return spec if (spec != qn and printer_win.printer_exists(spec)) else None

    def _fallback_printer(self, qn: str) -> str | None:
        candidates = self.shared_local_printers()
        # 优先物理端口（USB/LPT/IP/PrintMesh），再退回任意非 Slime 队列
        physical = [p for p in candidates if self._is_physical_port(p.get("port", ""))]
        chosen = (physical or candidates)
        return chosen[0]["name"] if chosen else None

    def _submit_remote_document(
        self, node_id: str, printer_name: str, pdf_data: bytes, job_name: str
    ) -> dict:
        node = self.live.get(node_id)
        job_id = self.jobs.new_job_id()
        if node is None:
            self.jobs.record(
                self._out_job(job_id, node_id, printer_name, len(pdf_data), "error")
            )
            self.jobs.update(job_id, "error", "目标节点不在线")
            return {"ok": False, "error": "目标节点不在线"}
        self.jobs.record(
            self._out_job(
                job_id, node["name"], printer_name, len(pdf_data), "printing"
            )
        )
        result = http_post_raw(
            self.base_url(node["ip"], node["port"]) + "/document",
            pdf_data,
            {
                "Content-Type": "application/pdf",
                "X-Printer-Name": printer_name,
                "X-Job-Name": job_name or job_id,
            },
        )
        self.jobs.update(
            job_id,
            "done" if result.get("ok") else "error",
            result.get("error", ""),
        )
        return result

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> None:
        with self._lifecycle_lock:
            self._start_locked()

    def _start_locked(self) -> None:
        if self._running:
            return
        try:
            self._start_components()
        except Exception as exc:
            # 部分组件已创建/已启动时不能留下孤儿线程：先停事件，再统一收尾。
            log.exception("PrintFabric 启动失败，清理已创建的组件")
            self._last_error = "start_failed: " + str(exc)
            self._stop_event.set()
            self._cleanup_components(1.0)
            raise

    def _start_components(self) -> None:
        self._stop_event.clear()
        self._last_error = ""
        self._last_relay_ports = []
        self._warn_deprecated_config()
        # 演练模式：启动时清理上次残留，避免临时文件堆积
        self._dry_sink.cleanup()
        printer_win.configure_print_slots(
            int(self._cfg.get("max_print_concurrency", 4) or 4)
        )
        # 自动确保 Slime 虚拟队列存在（幂等；非管理员仅提示，不阻断启动）。
        # 必须在枚举/reconcile 之前完成，使新队列被正确识别并排除中继。
        ensure = printer_install.ensure_slime_queue(
            self.slime_queue_name(),
            self.slime_port_name(),
            int(self._cfg.get("slime_ingress_port", 38410) or 38410),
        )
        if ensure.get("ok"):
            if ensure.get("created"):
                log.info("已自动创建 Slime 虚拟队列并映射到入口：%s", ensure)
        else:
            log.warning("Slime 虚拟队列未就绪：%s", ensure.get("error"))
        # 拉起线程前先刷新打印机，保证首条广播带最新清单
        self.refresh_local_printers()
        # 快照恢复：compact 全部灌入 known，manual 地址后台立即探测
        self._load_snapshot()
        self._probe_manual_ips_async()

        # 先建中继管理器并首次 reconcile，保证首条 announce 就带 relay_port
        relay_manager = RawRelayManager(self._stop_event, self)
        relay_manager.reconcile()
        self._relay_manager = relay_manager

        port = int(self._cfg.get("port", protocol.DEFAULT_PORT))

        def make_http():
            return HttpApiServer(
                self._stop_event,
                self,
                int(self._cfg.get("max_http_concurrency", 16) or 16),
            )

        def make_udp():
            return UdpDiscovery(
                self._stop_event,
                self.live,
                self.local_info,
                port,
                float(self._cfg.get("announce_interval", 5.0)),
            )

        def make_maintenance():
            return MaintenanceLoop(
                self._stop_event,
                self,
                float(self._cfg.get("node_timeout", 30)),
                float(self._cfg.get("gossip_interval", 15.0)),
            )

        def make_relay():
            manager = RawRelayManager(self._stop_event, self)
            manager.reconcile()
            self._relay_manager = manager
            return manager

        def make_ingress():
            return SlimeIngressListener(
                self._stop_event,
                int(self._cfg.get("slime_ingress_port", 38410)),
                self.route_ingress,
                max_conn=int(self._cfg.get("max_relay_conn", 4)),
                max_size=self.max_job_size,
                idle_timeout=float(self._cfg.get("relay_idle_timeout", 60)),
            )

        self._components = [
            SupervisedThread("PrintMesh-Sup-Http", make_http, self._stop_event),
            SupervisedThread("PrintMesh-Sup-Udp", make_udp, self._stop_event),
            SupervisedThread(
                "PrintMesh-Sup-Maintenance", make_maintenance, self._stop_event
            ),
            SupervisedThread(
                "PrintMesh-Sup-Relay",
                make_relay,
                self._stop_event,
                initial_worker=relay_manager,
            ),
            SupervisedThread("PrintMesh-Sup-Ingress", make_ingress, self._stop_event),
        ]
        for component in self._components:
            self._spawn(component)
        self._running = True
        log.info("PrintFabric 已启动，共 %d 个监督组件", len(self._components))

    def stop(self, timeout: float = 2.0) -> None:
        with self._lifecycle_lock:
            self._stop_locked(timeout)

    def _stop_locked(self, timeout: float) -> None:
        # 可重复调用：第一次 stop 后组件已清空，后续直接返回且不触碰配置。
        if not self._running and not self._components:
            return
        self._stop_event.set()
        # _cleanup_components() 会清空 _relay_manager，先保留中继端口供释放探测
        self._last_relay_ports = self._relay_ports_snapshot()
        remaining = self._cleanup_components(timeout)
        self._running = False
        if remaining:
            self._last_error = "stop_timeout: " + ",".join(remaining)
            log.warning("停止时组件未退出：%s", remaining)
        blocked = self.ports_released()
        if blocked:
            self._last_error = "ports_not_released: " + ",".join(str(p) for p in blocked)
            log.warning("停止后端口仍未释放：%s", blocked)
        log.info("PrintFabric 已停止")

    def _warn_deprecated_config(self) -> None:
        """只读兼容旧配置，提示一次；不恢复已删除的 UI/行为。"""
        if self._deprecated_logged:
            return
        self._deprecated_logged = True
        try:
            if self._cfg.get("slime_passthrough", None) is not None:
                log.warning("配置 slime_passthrough 已废弃，1.12 固定使用 PDF 渲染，忽略该值")
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._manual_ip_list():
                log.warning("配置 manual_ips 已废弃，1.12 仅只读兼容探测，1.13 移除")
        except Exception:  # noqa: BLE001
            pass

    def _relay_ports_snapshot(self) -> list[int]:
        """读取当前中继端口；不改变中继状态。"""
        manager = self._relay_manager
        if manager is None:
            return []
        try:
            return sorted({int(v) for v in manager._relay_map.values()})
        except Exception:  # noqa: BLE001
            return []

    def ports_released(self) -> list[int]:
        """返回仍被占用的本服务端口（只读探测，不修改运行态）。"""
        ports: set[int] = set()
        try:
            http_port = int(self._cfg.get("port", protocol.DEFAULT_PORT) or 0)
            ingress_port = int(self._cfg.get("slime_ingress_port", 38410) or 0)
            if http_port > 0:
                ports.add(http_port)
            if ingress_port > 0:
                ports.add(ingress_port)
        except (TypeError, ValueError):
            pass
        # 运行中读当前中继；停止后使用 stop() 保留的最后快照
        ports.update(self._relay_ports_snapshot())
        if not self._running:
            ports.update(self._last_relay_ports)
        blocked: list[int] = []
        for port in sorted(ports):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("", port))
            except OSError:
                blocked.append(port)
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
        return blocked

    def _cleanup_components(self, timeout: float) -> list[str]:
        """关闭并等待组件；所有 join 共用一个总 deadline，返回未退出的组件名。"""
        # 显式关闭中继，确保所有 listener 端口立即释放
        if self._relay_manager is not None:
            try:
                self._relay_manager.close()
            except Exception:  # noqa: BLE001
                log.exception("显式关闭中继管理器失败")
        for component in self._components:
            try:
                component.close()
            except Exception:  # noqa: BLE001
                log.exception("关闭组件 %s 失败", component.name)
        deadline = time.monotonic() + max(0.0, float(timeout))
        still_alive: list[str] = []
        for component in self._components:
            if not component.is_alive():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                still_alive.append(component.name)
                log.warning("PrintFabric 组件 %s 未在总时限内退出", component.name)
                continue
            component.join(remaining)
            if component.is_alive():
                still_alive.append(component.name)
                log.warning("PrintFabric 组件 %s join 后仍存活", component.name)
        self._components = []
        self._relay_manager = None
        return still_alive

    @staticmethod
    def _spawn(component: threading.Thread) -> None:
        component.start()

    @property
    def is_running(self) -> bool:
        return self._running

    def status(self) -> dict:
        """只读状态快照：不启动/停止/刷新/写配置，供 Slime 更新前安全检查。"""
        running = bool(self._running)
        if running and self._components:
            running = any(c.is_alive() for c in self._components)
        relay_ports: list[int] = []
        manager = self._relay_manager
        if manager is not None:
            try:
                relay_ports = sorted({int(v) for v in manager._relay_map.values()})
            except Exception:  # noqa: BLE001
                relay_ports = []
        jobs = self.jobs.list_jobs()
        active_jobs = sum(1 for job in jobs if job.get("state") == "printing")
        renderer_ok = document_render.renderer_available(self._cfg)
        last_error = self._last_error
        if not renderer_ok:
            last_error = "renderer_missing"
        return {
            "running": running,
            "version": protocol.VERSION,
            "node_id": str(self._cfg.get("node_id", "") or ""),
            "node_name": str(self._cfg.get("node_name", "") or ""),
            "http_port": int(self._cfg.get("port", protocol.DEFAULT_PORT) or 0),
            "ingress_port": int(self._cfg.get("slime_ingress_port", 38410) or 0),
            "relay_ports": relay_ports,
            "active_jobs": active_jobs,
            "print_busy": (active_jobs > 0) if running else None,
            "renderer_ok": renderer_ok,
            "last_error": last_error,
        }

    # ------------------------------------------------------------------
    # 版本
    # ------------------------------------------------------------------
    def bump_seq(self) -> int:
        """本机记录任何变化时调用：递增并持久化 record_seq。"""
        self._seq += 1
        self._cfg.set("record_seq", self._seq)
        return self._seq

    @property
    def current_seq(self) -> int:
        return self._seq

    # ------------------------------------------------------------------
    # 信息
    # ------------------------------------------------------------------
    def local_info(self) -> dict:
        return {
            "node_id": self._cfg.get("node_id", ""),
            "name": self._cfg.get("node_name", ""),
            "ip": self.local_ip(),
            "port": int(self._cfg.get("port", protocol.DEFAULT_PORT)),
            "seq": self._seq,
            "printers": self._local_printer_views(),
            "relay": [],
        }

    def _local_printer_views(self) -> list[dict]:
        manager = self._relay_manager
        views = []
        # 不对外发布 Slime 代理队列，只发布真实可打印目标
        for printer in self.shared_local_printers():
            relay_port = (
                manager.relay_port_of(printer["name"]) if manager is not None else None
            )
            views.append(
                {
                    "name": printer["name"],
                    "is_default": printer["is_default"],
                    "relay_port": relay_port,
                }
            )
        return views

    # ------------------------------------------------------------------
    # 本地打印（M2）
    # ------------------------------------------------------------------
    @staticmethod
    def _printer_signature(printers: list[dict]) -> tuple:
        return tuple(
            (p["name"], p["driver"], p["port"], p["is_default"]) for p in printers
        )

    def refresh_local_printers(self) -> bool:
        """重新枚举本机打印机；仅在清单变化时递增 seq，返回是否变化。"""
        new_list = printer_win.list_local_printers()
        changed = self._printer_signature(new_list) != self._printer_signature(
            self._local_printers
        )
        self._local_printers = new_list
        if changed:
            self.bump_seq()
            log.info("本机打印机清单变化，seq=%d", self._seq)
        return changed

    def local_printers(self) -> list[dict]:
        return [dict(p) for p in self._local_printers]

    def slime_queue_name(self) -> str:
        """代理入口队列自身的名字（不是可打印目标）。"""
        return str(self._cfg.get("slime_queue_name", "Slime") or "Slime").strip()

    def slime_port_name(self) -> str:
        """Slime 环回 TCP/IP 端口对象名，默认 SlimePort。"""
        return str(self._cfg.get("slime_port_name", "SlimePort") or "SlimePort").strip()

    def set_slime_target(self, target_str: str) -> None:
        """持久化 Slime 绑定目标（菜单动作调用，立即落盘）。"""
        self._cfg.set("slime_target", str(target_str).strip())

    def current_slime_target(self) -> str:
        """当前绑定的原始配置字符串。"""
        return str(self._cfg.get("slime_target", "") or "")

    def bind_slime_printer(self, entry: dict) -> dict:
        """根据可绑定条目生成并持久化目标，返回 {ok,target}；非法条目返回错误。"""
        if entry.get("source") == "local":
            target = f"local:{entry['printer_name']}"
        else:
            node_id = str(entry.get("node_id", "")).strip()
            printer = str(entry.get("printer_name", "")).strip()
            if not node_id or not printer:
                return {"ok": False, "error": "节点打印机信息不完整"}
            target = f"node:{node_id}/{printer}"
        if not self._parse_target(target):
            return {"ok": False, "error": f"目标无法解析：{target}"}
        self.set_slime_target(target)
        return {"ok": True, "target": target}

    def slime_binding_status(self) -> dict:
        """解析当前绑定并附带在线状态，供菜单展示（离线节点也能正确呈现）。"""
        raw = self.current_slime_target()
        parsed = self._parse_target(raw)
        if not parsed:
            return {"ok": False, "raw": raw, "error": "绑定无法解析，请重新绑定"}
        if parsed["kind"] == "local":
            return {
                "ok": True,
                "kind": "local",
                "raw": raw,
                "printer": parsed["printer"],
                "online": True,
            }
        return {
            "ok": True,
            "kind": "node",
            "raw": raw,
            "node_id": parsed["node_id"],
            "printer": parsed["printer"],
            "online": self.live.get(parsed["node_id"]) is not None,
        }

    def install_slime_printer(self) -> dict:
        """主动安装/修复 Slime 虚拟打印机（非管理员自动弹 UAC 提权）。"""
        return printer_install.ensure_slime_with_elevation(
            self.slime_queue_name(),
            self.slime_port_name(),
            int(self._cfg.get("slime_ingress_port", 38410) or 38410),
        )

    def shared_local_printers(self) -> list[dict]:
        """可对外共享/建中继的本地打印机，排除 Slime 代理队列自身。"""
        qn = self.slime_queue_name()
        return [dict(p) for p in self._local_printers if p["name"] != qn]

    def online_nodes(self) -> list[dict]:
        """在线表对外视图（仅含拿到直接证据的节点）。"""
        return self.live.all_nodes()

    @property
    def print_supported(self) -> bool:
        return printer_win.is_supported()

    def test_local_print(self, kind: str = "text") -> dict:
        if not self._local_printers:
            return {"ok": False, "error": "本机没有可用打印机"}
        target = next(
            (p for p in self._local_printers if p["is_default"]),
            self._local_printers[0],
        )
        return printer_win.submit_raw_print_job(
            target["name"],
            printer_win.make_test_page(kind),
            "printmesh-test",
        )

    # ------------------------------------------------------------------
    # 全网打印机聚合与远程作业（M5）
    # ------------------------------------------------------------------
    @property
    def max_job_size(self) -> int:
        return int(self._cfg.get("max_job_size", 16 * 1024 * 1024))

    def all_network_printers(self) -> list[dict]:
        """本机(local) + 全部 live 节点(remote) 聚合；known 不参与。"""
        result: list[dict] = []
        self_id = self._cfg.get("node_id")
        self_ip = self.local_ip()
        # 本机只聚合真实目标，排除 Slime 代理队列
        for printer in self.shared_local_printers():
            result.append(
                {
                    "node_id": self_id,
                    "node_name": self._cfg.get("node_name", ""),
                    "ip": self_ip,
                    "printer_name": printer["name"],
                    "is_default": printer["is_default"],
                    "relay_port": printer.get("relay_port"),
                    "source": "local",
                }
            )
        for node_id, node in self.live.snapshot().items():
            for printer in node["printers"]:
                result.append(
                    {
                        "node_id": node_id,
                        "node_name": node["name"],
                        "ip": node["ip"],
                        "printer_name": printer["name"],
                        "is_default": printer.get("is_default", False),
                        "relay_port": printer.get("relay_port"),
                        "source": "remote",
                    }
                )
        return result

    def all_bindable_printers(self) -> list[dict]:
        """本机 + 在线(live) + 离线(known) 全部可绑定打印机，带 online 标记。

        同一 node_id 同时存在 live 与 known 时以 live 为准（在线优先）；离线
        节点的打印机仍可选择并持久化，节点上线后即可直接打印，无需重新绑定。
        """
        result: list[dict] = []
        self_id = self._cfg.get("node_id")
        self_ip = self.local_ip()
        for printer in self.shared_local_printers():
            result.append(
                {
                    "node_id": self_id,
                    "node_name": self._cfg.get("node_name", ""),
                    "ip": self_ip,
                    "printer_name": printer["name"],
                    "is_default": printer["is_default"],
                    "relay_port": printer.get("relay_port"),
                    "source": "local",
                    "online": True,
                }
            )
        live_ids = set(self.live.snapshot().keys())
        for node_id, node in self.live.snapshot().items():
            for printer in node["printers"]:
                result.append(
                    {
                        "node_id": node_id,
                        "node_name": node["name"],
                        "ip": node["ip"],
                        "printer_name": printer["name"],
                        "is_default": printer.get("is_default", False),
                        "relay_port": printer.get("relay_port"),
                        "source": "remote",
                        "online": True,
                    }
                )
        for node_id, node in self.known.snapshot().items():
            if node_id in live_ids:
                continue  # 该节点在线，已由 live 输出，避免重复
            for printer in node.get("printers", []):
                result.append(
                    {
                        "node_id": node_id,
                        "node_name": node.get("name", ""),
                        "ip": node.get("ip", ""),
                        "printer_name": printer["name"],
                        "is_default": printer.get("is_default", False),
                        "relay_port": printer.get("relay_port"),
                        "source": "remote",
                        "online": False,
                    }
                )
        return result

    def submit_remote_job(
        self,
        node_id: str,
        printer_name: str,
        data: bytes,
        job_name: str = "printmesh-remote",
    ) -> dict:
        node = self.live.get(node_id)
        job_id = self.jobs.new_job_id()
        if node is None:
            self.jobs.record(
                self._out_job(job_id, node_id, printer_name, len(data), "error")
            )
            self.jobs.update(job_id, "error", "目标节点不在线")
            return {"ok": False, "error": "目标节点不在线"}
        self.jobs.record(
            self._out_job(job_id, node["name"], printer_name, len(data), "printing")
        )
        result = http_post_raw(
            self.base_url(node["ip"], node["port"]) + "/job",
            data,
            {
                "Content-Type": "application/octet-stream",
                "X-Printer-Name": printer_name,
                "X-Job-Name": job_name or job_id,
            },
        )
        self.jobs.update(
            job_id,
            "done" if result.get("ok") else "error",
            result.get("error", ""),
        )
        return result

    def send_job(
        self,
        node_id: str,
        printer_name: str,
        data: bytes,
        job_name: str = "printmesh-job",
    ) -> dict:
        """统一入口：本机走本地 spooler，远端走 HTTP。"""
        if node_id == self._cfg.get("node_id"):
            job_id = self.jobs.new_job_id()
            self.jobs.record(
                self._out_job(
                    job_id,
                    self._cfg.get("node_name", ""),
                    printer_name,
                    len(data),
                    "printing",
                )
            )
            result = printer_win.submit_raw_print_job(
                printer_name, data, job_name or job_id
            )
            self.jobs.update(
                job_id,
                "done" if result["ok"] else "error",
                result["error"],
            )
            return result
        return self.submit_remote_job(node_id, printer_name, data, job_name)

    @staticmethod
    def _out_job(job_id, target, printer, size, state) -> dict:
        return {
            "job_id": job_id,
            "direction": "out",
            "target_node": target,
            "printer": printer,
            "size": size,
            "state": state,
            "error": "",
        }

    # ------------------------------------------------------------------
    # 配置与 URL 辅助
    # ------------------------------------------------------------------
    def cfg_get(self, key: str, default=None):
        return self._cfg.get(key, default)

    # ------------------------------------------------------------------
    # 自检与诊断（M7）
    # ------------------------------------------------------------------
    # 物理打印端口前缀（用于区分 v4 虚拟打印机与被错误绑定 v4 的物理打印机）
    _PHYSICAL_PORT_PREFIXES = ("USB", "IP_", "LPT", "COM", "WSD", "PrintMesh_")

    @classmethod
    def _is_physical_port(cls, port: str) -> bool:
        port = (port or "").strip()
        return any(port.startswith(p) for p in cls._PHYSICAL_PORT_PREFIXES)

    def self_check_report(self) -> tuple[list[str], list[str]]:
        """返回 (展示行, 问题清单)。

        会在 win32print 可用时查询真实驱动版本与 RAW 能力；非 Windows
        或缺依赖时该段自动跳过，其余检查不依赖真实系统。
        """
        problems: list[str] = []
        lines: list[str] = []

        lines.append(f"运行状态：{'运行中' if self._running else '已停止'}")
        py = "{}.{}.{}".format(*sys.version_info[:3])
        lines.append(f"Python：{py}（要求 >=3.13）")
        if sys.version_info < (3, 13):
            problems.append("Python 版本低于 3.13")

        supported = printer_win.is_supported()
        lines.append(
            "win32print：" + ("可用" if supported else "不可用（非 Windows 或缺 pywin32）")
        )
        lines.append(
            f"实际生效 port={self.cfg_get('port')} "
            f"relay_base={self.cfg_get('relay_base')} dry_run={self.is_dry_run}"
        )

        manager = self._relay_manager
        if manager is not None:
            lines.append(f"relay_map：{dict(manager._relay_map)}")
            lines.append(f"活动监听器：{sorted(manager._listeners)}")
        else:
            lines.append("中继管理器：未启动")

        for supervisor in self._components:
            restarts = getattr(supervisor, "restarts", 0)
            if restarts:
                lines.append(f"监督器 {supervisor.name} 已重启 {restarts} 次")

        duplicates = self.live.duplicate_node_ids()
        if duplicates:
            problems.append("疑似重复 node_id：" + ", ".join(duplicates))
            lines.append("⚠ 疑似重复 node_id：" + ", ".join(duplicates))
        else:
            lines.append("重复 node_id：无")

        failing = [
            item for item in self.known.all() if item.get("last_result") == "fail"
        ]
        if failing:
            lines.append(
                "known 失败地址："
                + ", ".join(f"{i['ip']}(fails={i['fails']})" for i in failing)
            )

        # 本机打印机驱动 RAW 能力与打印语言（区分 v4 驱动与 GDI 主机基）
        capability = printer_win.list_printers_raw_capability()
        if capability:
            lines.append("--- 本机打印机驱动 RAW 能力 ---")
            for item in capability:
                ver = item["driver_version"]
                port = item.get("port", "")
                physical = self._is_physical_port(port)
                languages = item.get("languages", [])
                lang_text = "/".join(languages) if languages else "无"
                if not item["raw_capable"]:
                    label = f"v{ver} 不支持 RAW 直通" if ver else "驱动版本未知"
                    if physical and ver and ver >= 4:
                        problems.append(
                            f"打印机 {item['name']} 绑定 v4 驱动"
                            f"（{item['driver']}），不支持 RAW 直通，需在"
                            "打印机属性切换为 v3 厂商驱动"
                        )
                elif physical and not languages:
                    # v3 但无任何直通语言：GDI/主机基打印机，自动走 GDI 文本后端
                    if printer_win.gdi_backend_supported():
                        label = f"v{ver} GDI 主机基，自动走 GDI 文本后端"
                    else:
                        label = f"v{ver} 无直通语言，GDI 后端不可用"
                        problems.append(
                            f"打印机 {item['name']} 是 GDI 主机基打印机且"
                            "win32ui 不可用，无法本地渲染文本"
                        )
                elif physical:
                    label = f"v{ver} 支持 RAW（语言 {lang_text}）"
                else:
                    # 非物理端口（Fax/PDF 等虚拟设备），不参与物理直通判断
                    label = f"v{ver} 虚拟端口"
                lines.append(
                    f"- {item['name']} | {port} | {label} | 语言：{lang_text}"
                )

        lines.append("--- 防火墙命令（管理员执行，New-NetFirewallRule）---")
        lines.extend(
            printer_install.build_firewall_ps(
                port=int(self.cfg_get("port", protocol.DEFAULT_PORT)),
                relay_base=int(self.cfg_get("relay_base", 38400)),
            )
        )
        lines.append("--- 旧机 netsh 回退 ---")
        lines.extend(
            printer_install.build_firewall_netsh(
                port=int(self.cfg_get("port", protocol.DEFAULT_PORT)),
                relay_base=int(self.cfg_get("relay_base", 38400)),
            )
        )
        return lines, problems

    @staticmethod
    def base_url(ip: str, port: int) -> str:
        return f"http://{ip}:{int(port)}"

    # ------------------------------------------------------------------
    # compact 与合并
    # ------------------------------------------------------------------
    @staticmethod
    def _compact_printer_view(printers: list) -> list[dict]:
        return [
            {
                "name": p.get("name"),
                "is_default": bool(p.get("is_default", False)),
                "relay_port": p.get("relay_port"),
            }
            for p in printers or []
        ]

    def _live_compact(self) -> list[dict]:
        result = []
        for node_id, node in self.live.snapshot().items():
            result.append(
                {
                    "node_id": node_id,
                    "ip": node["ip"],
                    "name": node["name"],
                    "port": node["port"],
                    "seq": node["seq"],
                    "printers": self._compact_printer_view(node["printers"]),
                }
            )
        return result

    def compact_peers(self) -> list[dict]:
        """本机 + live + known 的外部 compact 视图。

        首项为本机自己的条目，对端据此识别直接连接方；merge 时本机条目会被
        自己的 node_id 过滤，不会入表。
        """
        info = self.local_info()
        result = [
            {
                "node_id": info["node_id"],
                "ip": info["ip"],
                "name": info["name"],
                "port": info["port"],
                "seq": info["seq"],
                "printers": self._compact_printer_view(info["printers"]),
            }
        ]
        result.extend(self._live_compact())
        for item in self.known.all():
            result.append(
                {
                    "node_id": item["node_id"],
                    "ip": item["ip"],
                    "name": item["name"],
                    "port": item["port"],
                    "seq": item["seq"],
                    "printers": self._compact_printer_view(item.get("printers", [])),
                }
            )
        return result

    def merge_peers(self, remote: list, direct_ip: str | None = None) -> None:
        """按 record_seq 版本化合并对端 compact（I2/I3）。"""
        if not isinstance(remote, list):
            return
        for entry in remote:
            if not isinstance(entry, dict):
                continue
            node_id = entry.get("node_id")
            if not node_id or node_id == self._cfg.get("node_id"):
                continue  # GT-30：跳过自己
            printers = entry.get("printers", [])
            if self.live.contains(node_id):
                # 已在 live：仅高 seq 更新字段，绝不碰 last_seen（GT-33）
                self.live.update_fields(
                    node_id,
                    entry.get("ip"),
                    entry.get("name"),
                    entry.get("port"),
                    entry.get("seq", 0),
                    printers,
                )
                continue
            if (
                direct_ip
                and entry.get("ip") == direct_ip
            ):
                # 直接连接方：直接证据，刷新 last_seen（GT-31）
                self.live.upsert_direct(
                    node_id,
                    entry["ip"],
                    entry["name"],
                    entry["port"],
                    entry["seq"],
                    printers,
                    source="direct",
                )
                self.known.remove(node_id)
            else:
                # 间接且不在线：进 known（GT-32）
                self.known.upsert(entry)

    def pull_full_table(self, ip: str, port: int) -> None:
        """探测成功后一次握手拉全表并合并。"""
        remote = http_post_json(
            self.base_url(ip, port) + "/peers", self.compact_peers()
        )
        if isinstance(remote, list):
            self.merge_peers(remote, direct_ip=ip)

    # ------------------------------------------------------------------
    # 快照
    # ------------------------------------------------------------------
    def save_snapshot(self) -> None:
        snapshot = {
            "live": self._live_compact(),
            "known": [
                {
                    "node_id": item["node_id"],
                    "ip": item["ip"],
                    "name": item["name"],
                    "port": item["port"],
                    "seq": item["seq"],
                    "printers": self._compact_printer_view(item.get("printers", [])),
                }
                for item in self.known.all()
            ],
            "manual_ips": self._manual_ip_list(),
        }
        try:
            self._cfg.set(
                "routing_snapshot",
                json.dumps(snapshot, ensure_ascii=False),
            )
        except Exception:  # noqa: BLE001
            log.exception("保存路由快照失败")

    def _load_snapshot(self) -> None:
        raw = self._cfg.get("routing_snapshot", "")
        if not raw:
            return
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            log.warning("路由快照解析失败，忽略")
            return
        entries = list(data.get("live", [])) + list(data.get("known", []))
        for entry in entries:
            # 快照 compact 全部灌入 known，不直接当在线（GT-50，无幽灵）
            self.known.upsert(entry)
        # manual_ips 在 1.12 只读兼容：快照里的旧值不回写配置。

    # ------------------------------------------------------------------
    # 手动 IP
    # ------------------------------------------------------------------
    def _manual_ip_list(self) -> list[str]:
        raw = self._cfg.get("manual_ips", "") or ""
        return [part.strip() for part in str(raw).split(",") if part.strip()]

    def _probe_manual_ips_async(self) -> None:
        ips = self._manual_ip_list()
        if not ips:
            return

        def _probe():
            for ip in ips:
                result = self.add_manual_node(ip)
                log.info("启动探测手动 IP %s：%s", ip, result)

        threading.Thread(
            target=_probe, name="PrintMesh-ManualProbe", daemon=True
        ).start()

    def add_manual_node(self, ip: str, port: int | None = None) -> dict:
        """验证目标是本服务后入 live，并拉全表（不再持久化 manual_ips）。

        ``port`` 仅用于单机多端口测试；真实部署不传，取全网统一配置端口。
        """
        ip = (ip or "").strip()
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            return {"ok": False, "error": "IP 地址格式错误"}
        if port is None:
            port = int(self._cfg.get("port", protocol.DEFAULT_PORT))
        port = int(port)
        info = http_get_json(self.base_url(ip, port) + "/info")
        if not info or not info.get("node_id"):
            return {"ok": False, "error": "目标无响应或不是 PrintMesh 服务"}
        self.live.upsert_direct(
            info["node_id"],
            ip,
            info["name"],
            info["port"],
            info["seq"],
            info["printers"],
            source="manual",
        )
        self.known.remove(info["node_id"])
        self.pull_full_table(ip, port)
        # 1.12 已移除手动添加入口；这里只做探测，不再持久化 manual_ips。
        return {"ok": True, "error": ""}
