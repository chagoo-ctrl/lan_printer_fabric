# -*- coding: utf-8 -*-
"""PrintMesh（lan_printer_fabric）Slimel 入口。

仅负责菜单渲染与动作分发，所有业务逻辑都在 :class:`~.fabric.PrintFabric`
门面之后；本模块不做任何网络 IO，也不直接操作 Qt 控件。
"""
from __future__ import annotations

import logging
import os
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import document_render, printer_win, protocol
from .fabric import PrintFabric

# 三处版本必须同步：pyproject [tool.slimel]、[project]、本常量。
VERSION = "1.12"

log = logging.getLogger("slimel.script.lan_printer_fabric")

_FABRIC: PrintFabric | None = None
_LOG_CONFIGURED = False


def log_file_path() -> Path:
    """排错日志文件位置：%LOCALAPPDATA%/PrintMesh/printmesh.log，回退临时目录。"""
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / "PrintMesh" / "printmesh.log"


def setup_logging(level: int = logging.INFO) -> Path:
    """为整个脚本包挂载文件日志（幂等），子 logger 均通过命名前缀传播到此。"""
    global _LOG_CONFIGURED
    path = log_file_path()
    if _LOG_CONFIGURED:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    root = logging.getLogger("slimel.script.lan_printer_fabric")
    root.setLevel(level)
    root.addHandler(handler)
    _LOG_CONFIGURED = True
    log.info("日志系统就绪，日志文件：%s", path)
    return path


# 模块加载即启用文件日志，保证启动阶段异常也能落盘
setup_logging()


# ---------------------------------------------------------------------------
# 菜单
# ---------------------------------------------------------------------------
def status(ctx=None):
    """只读状态：服务未初始化时也不创建 PrintFabric、不读写配置。"""
    fabric = _FABRIC
    if fabric is None:
        return {
            "running": False,
            "version": VERSION,
            "node_id": "",
            "node_name": "",
            "http_port": 0,
            "ingress_port": 0,
            "relay_ports": [],
            "active_jobs": 0,
            "print_busy": None,
            "renderer_ok": document_render.renderer_available(None),
            "last_error": "",
        }
    return fabric.status()


def get_menu(ctx):
    """返回任务子页面动作项；按运行态切换启动/停止标签。"""
    # 菜单渲染只读，绝不因为多画一次菜单就创建服务或写配置。
    running = bool(_FABRIC is not None and status(ctx).get("running"))
    first = (
        {"id": "stop", "label": "■ 停止服务"}
        if running
        else {"id": "start", "label": "▶ 启动服务"}
    )
    return [
        first,
        ("refresh_printers", "刷新本机打印机"),
        ("show_nodes", "查看在线节点"),
        ("show_printers", "查看全网打印机"),
        ("install_slime", "安装/修复 Slime 虚拟打印机"),
        ("bind_slime", "绑定 Slime 目标打印机"),
        ("show_binding", "查看 Slime 当前绑定"),
        ("test_print", "发送测试打印"),
        ("show_log", "查看作业日志"),
    ]


def on_action(ctx, action_id: str):
    """动作在 Slimel 动作线程中执行：分发并把完整异常写入日志文件。"""
    try:
        _dispatch(ctx, action_id)
    except Exception:
        log.exception("动作 %s 执行异常", action_id)
        raise


# ---------------------------------------------------------------------------
# 自启动子页（可选能力）：pyproject 的 autostart 表负责“启动什么”，
# 1.12 只保留状态（只读）和重启，不实现也不影响默认勾选开关。
# ---------------------------------------------------------------------------
def get_autostart_menu(ctx):
    """「设置 → 开机自启动 → 本脚本 · 自启菜单」里的脚本自有条目。"""
    # 只读查询，不在菜单渲染时创建 PrintFabric；服务未初始化就显示已停止。
    running = bool(_FABRIC is not None and status(ctx).get("running"))
    return [
        {"id": "status", "label": "服务状态：" + ("运行中" if running else "已停止"),
         "enabled": False},
        {"id": "restart", "label": "重启服务"},
    ]


def on_autostart_action(ctx, action_id: str):
    """自启动子页动作（动作线程执行）；只处理本脚本自有条目。"""
    if action_id == "restart":
        fabric = _get_fabric(ctx)
        if fabric.is_running:
            fabric.stop()
        fabric.start()
        _safe_refresh(ctx)
    else:
        log.warning("未知自启动菜单动作：%s", action_id)


def _dispatch(ctx, action_id: str) -> None:
    if action_id == "start":
        _action_start(ctx)
    elif action_id == "stop":
        _action_stop(ctx)
    elif action_id == "refresh_printers":
        _action_refresh_printers(ctx)
    elif action_id == "show_nodes":
        _action_show_nodes(ctx)
    elif action_id == "show_printers":
        _action_show_printers(ctx)
    elif action_id == "install_slime":
        _action_install_slime(ctx)
    elif action_id == "bind_slime":
        _action_bind_slime(ctx)
    elif action_id == "show_binding":
        _action_show_binding(ctx)
    elif action_id == "test_print":
        _action_test_print(ctx)
    elif action_id == "show_log":
        _action_show_log(ctx)
    else:
        log.warning("未知动作：%s", action_id)


# ---------------------------------------------------------------------------
# 门面获取
# ---------------------------------------------------------------------------
def _get_fabric(ctx) -> PrintFabric:
    global _FABRIC
    if _FABRIC is None:
        cfg = ctx.script_cfg.view("lan_printer_fabric")
        _FABRIC = PrintFabric(cfg)
    return _FABRIC


# ---------------------------------------------------------------------------
# 启停
# ---------------------------------------------------------------------------
def _action_start(ctx) -> None:
    fabric = _get_fabric(ctx)
    fabric.start()
    _safe_refresh(ctx)


def _action_stop(ctx) -> None:
    # 卸载/刷新会在服务从未启动时也调用 stop_action；不要为了停一个不存在的
    # 服务去创建 PrintFabric、读配置。
    fabric = _FABRIC
    if fabric is None:
        return
    fabric.stop()
    _safe_refresh(ctx)


# ---------------------------------------------------------------------------
# 占位动作（后续里程碑填充）
# ---------------------------------------------------------------------------
def _action_refresh_printers(ctx) -> None:
    fabric = _get_fabric(ctx)
    changed = fabric.refresh_local_printers()
    lines = [
        f"win32print 支持：{'是' if fabric.print_supported else '否'}",
        f"本机打印机数量：{len(fabric.local_printers())}",
        f"清单是否变化：{'是（seq 已递增）' if changed else '否'}",
    ]
    for p in fabric.local_printers():
        tag = "（默认）" if p["is_default"] else ""
        lines.append(f"- {p['name']}{tag} | 端口 {p['port']} | 驱动 {p['driver']}")
    _show_text(ctx, "本机打印机", lines)


def _action_show_nodes(ctx) -> None:
    fabric = _get_fabric(ctx)
    if not fabric.is_running:
        _show_text(ctx, "在线节点", ["服务未启动，请先启动"])
        return
    nodes = fabric.online_nodes()
    lines = [f"在线节点：{len(nodes)} 个"]
    for node in nodes:
        lines.append(
            f"- {node['name']} | {node['ip']}:{node['port']} | "
            f"seq {node['seq']} | 打印机 {len(node['printers'])} 台 | 来源 {node['source']}"
        )
    _show_text(ctx, "在线节点", lines)


def _action_show_printers(ctx) -> None:
    fabric = _get_fabric(ctx)
    printers = fabric.all_network_printers()
    lines = [f"全网可用打印机：{len(printers)} 台（仅在线节点）"]
    for index, p in enumerate(printers, start=1):
        tag = "（默认）" if p["is_default"] else ""
        relay = f" | 中继 {p['relay_port']}" if p.get("relay_port") else ""
        src = "本机" if p["source"] == "local" else p["node_name"]
        lines.append(
            f"{index}. [{src}] {p['printer_name']}{tag} | {p['ip']}{relay}"
        )
    _show_text(ctx, "全网打印机", lines)


def _action_install_slime(ctx) -> None:
    fabric = _get_fabric(ctx)
    result = fabric.install_slime_printer()
    if result.get("already"):
        lines = ["Slime 虚拟打印机已存在，无需安装：", f"- 队列 {result['queue_name']} / 端口 {result['port_name']}"]
    elif result.get("ok"):
        via = "管理员提权(UAC)" if result.get("elevated") else "当前管理员身份"
        lines = [f"Slime 已安装并映射到入口（{via}）：", f"- 队列 {result['queue_name']} / 端口 {result['port_name']}"]
    else:
        lines = [f"安装未完成：{result.get('error')}"]
    _show_text(ctx, "安装/修复 Slime", lines)


def _action_bind_slime(ctx) -> None:
    fabric = _get_fabric(ctx)
    printers = fabric.all_bindable_printers()
    if not printers:
        _show_text(ctx, "绑定 Slime 目标", ["当前没有任何可绑定打印机（本机/在线/离线均无）"])
        return
    columns = [
        ("idx", "序号", "str"),
        ("status", "状态", "str"),
        ("source", "来源", "str"),
        ("node", "节点", "str"),
        ("printer", "打印机", "str"),
        ("ip", "地址", "str"),
    ]
    rows = [
        {
            "idx": str(i),
            "status": "在线" if p["online"] else "离线",
            "source": "本机" if p["source"] == "local" else "节点",
            "node": p["node_name"],
            "printer": p["printer_name"],
            "ip": p["ip"],
        }
        for i, p in enumerate(printers, start=1)
    ]
    try:
        ctx.request_table("选择要绑定的打印机（含离线节点）", columns, rows)
        data = ctx.request_input(
            "绑定 Slime 目标", [("idx", "打印机序号", "int", 1)]
        )
    except AttributeError:
        _show_text(ctx, "绑定 Slime 目标", ["当前宿主不支持输入框，请升级 Slimel"])
        return
    if not data:
        return
    idx = data.get("idx")
    if not isinstance(idx, int) or idx < 1 or idx > len(printers):
        _show_text(ctx, "绑定 Slime 目标", [f"序号越界（1~{len(printers)}），已中止"])
        return
    selection = printers[idx - 1]
    result = fabric.bind_slime_printer(selection)
    if not result["ok"]:
        _show_text(ctx, "绑定 Slime 目标", [f"绑定失败：{result['error']}"])
        return
    state = "在线" if selection["online"] else "离线（节点上线后即可直接打印，无需重新绑定）"
    _show_text(
        ctx,
        "绑定 Slime 目标",
        [
            f"已绑定：{result['target']}",
            f"目标状态：{state}",
            f"现在打印到 Slime 即调用：{selection['node_name']} / {selection['printer_name']}",
        ],
    )


def _action_show_binding(ctx) -> None:
    fabric = _get_fabric(ctx)
    status = fabric.slime_binding_status()
    lines = [f"配置原值：{status.get('raw') or '（空，跟随默认）'}"]
    if not status.get("ok"):
        lines.append(status.get("error", "当前绑定无法解析，请重新绑定"))
    elif status["kind"] == "local":
        lines.append(f"本地打印机：{status['printer']}（在线）")
    else:
        state = "在线，可直接打印" if status["online"] else "离线，节点上线后自动可用（无需重新绑定）"
        lines.append(f"节点 {status['node_id']} 上的打印机：{status['printer']}")
        lines.append(f"目标状态：{state}")
    _show_text(ctx, "Slime 当前绑定", lines)


def _action_test_print(ctx) -> None:
    fabric = _get_fabric(ctx)
    printers = fabric.all_network_printers()
    if not printers:
        _show_text(ctx, "测试打印", ["当前没有任何可用打印机（本机与在线节点均无）"])
        return
    columns = [
        ("idx", "序号", "str"),
        ("target", "节点", "str"),
        ("printer", "打印机", "str"),
        ("ip", "地址", "str"),
    ]
    rows = [
        {
            "idx": str(i),
            "target": p["node_name"],
            "printer": p["printer_name"],
            "ip": p["ip"],
        }
        for i, p in enumerate(printers, start=1)
    ]
    try:
        ctx.request_table("选择打印机（请记住序号）", columns, rows)
        data = ctx.request_input(
            "测试打印",
            [
                ("idx", "打印机序号", "int", 1),
                ("kind", "类型 text 或 zpl", "text", "text"),
            ],
        )
    except AttributeError:
        _show_text(ctx, "测试打印", ["当前宿主不支持输入框，请升级 Slimel"])
        return
    if not data:
        return
    idx = data.get("idx")
    kind = str(data.get("kind", "text"))
    # 提交前再校验序号边界（列表可能已变化）
    if not isinstance(idx, int) or idx < 1 or idx > len(printers):
        _show_text(ctx, "测试打印", [f"序号越界（有效范围 1~{len(printers)}），已中止"])
        return
    selection = printers[idx - 1]
    page = printer_win.make_test_page(kind)
    result = fabric.send_job(
        selection["node_id"], selection["printer_name"], page, "printmesh-test"
    )
    if result["ok"]:
        _show_text(
            ctx,
            "测试打印",
            [f"测试页已提交：{selection['node_name']} / {selection['printer_name']}"],
        )
    else:
        _show_text(ctx, "测试打印", [f"打印失败：{result['error']}"])


def _action_show_log(ctx) -> None:
    fabric = _get_fabric(ctx)
    jobs = fabric.jobs.list_jobs()
    lines = [f"作业记录（最新 {len(jobs)} 条，最多保留 200 条）"]
    for job in jobs:
        line = (
            f"- {job['direction']}/{job['state']} | {job['printer']} @ "
            f"{job['target_node']} | {job['size']}B"
        )
        if job.get("error"):
            line += f" | {job['error']}"
        lines.append(line)
    if not jobs:
        lines.append("（暂无作业）")
    _show_text(ctx, "作业日志", lines)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _safe_refresh(ctx) -> None:
    try:
        ctx.request_script_menu_refresh()
    except Exception:  # noqa: BLE001
        log.exception("刷新菜单失败")


def _show_text(ctx, title: str, lines: list[str]) -> None:
    """用只读表格展示文本；宿主无该接口时退回日志。"""
    columns = [("line", "内容", "str")]
    rows = [{"line": line} for line in lines]
    try:
        ctx.request_table(title, columns, rows)
    except AttributeError:
        for line in lines:
            log.info("%s | %s", title, line)
    except Exception:  # noqa: BLE001
        log.exception("展示 %s 失败", title)
