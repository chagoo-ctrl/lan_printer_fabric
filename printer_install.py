# -*- coding: utf-8 -*-
"""客户端：把远程中继挂载为 Windows "标准 TCP/IP 打印机"。

仅在需要挂载远程打印机的机器上调用，全部通过系统 PowerShell / printui 完成，
不依赖 SMB。命令生成与执行分离，便于在无 Windows 环境下做逻辑测试。

需要管理员权限（Add-PrinterPort / Add-Printer 创建系统对象）。
"""
from __future__ import annotations

import logging
import re
import subprocess

log = logging.getLogger("slimel.script.lan_printer_fabric.printer_install")

_PORT_PREFIX = "PrintMesh"
_INVALID_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")


# ---------------------------------------------------------------------------
# 提权
# ---------------------------------------------------------------------------
def is_admin() -> bool:
    """当前进程是否具有管理员权限；非 Windows 安全返回 False。"""
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 命名与转义
# ---------------------------------------------------------------------------
def _sanitize(text) -> str:
    cleaned = _INVALID_CHARS.sub("_", str(text or "").strip())
    return cleaned.strip("_-.") or "node"


def port_name_for(node_name: str, printer_name: str) -> str:
    return f"{_PORT_PREFIX}_{_sanitize(node_name)}_{_sanitize(printer_name)}"


def _ps_quote(value: str) -> str:
    """PowerShell 单引号字符串转义。"""
    return "'" + str(value).replace("'", "''") + "'"


def display_name_for(selection: dict) -> str:
    return (
        f"{selection['printer_name']} "
        f"(PrintMesh {selection['node_name']})"
    )


# ---------------------------------------------------------------------------
# 命令生成
# ---------------------------------------------------------------------------
def build_install_commands(
    selection: dict, driver_name: str, display_name: str | None = None
) -> list[str]:
    """返回 Add-PrinterPort + Add-Printer 两条 PowerShell 命令。"""
    port_name = port_name_for(selection["node_name"], selection["printer_name"])
    display = display_name or display_name_for(selection)
    add_port = (
        f"Add-PrinterPort -Name {_ps_quote(port_name)} "
        f"-PrinterHostAddress {_ps_quote(selection['ip'])} "
        f"-PrinterPortNumber {int(selection['relay_port'])}"
    )
    add_printer = (
        f"Add-Printer -Name {_ps_quote(display)} "
        f"-PortName {_ps_quote(port_name)} "
        f"-DriverName {_ps_quote(driver_name)}"
    )
    return [add_port, add_printer]


def build_printui_command(
    selection: dict, driver_name: str, display_name: str | None = None
) -> list[str]:
    """旧系统/无 PrintManagement 模块时的 printui 回退命令参数。"""
    port_name = port_name_for(selection["node_name"], selection["printer_name"])
    display = display_name or display_name_for(selection)
    return [
        "rundll32",
        "printui.dll,PrintUIEntry",
        "/if",
        "/b",
        display,
        "/r",
        port_name,
        "/m",
        driver_name,
    ]


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------
def _run_ps(command: str, timeout: float = 20.0):
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", command],
            capture_output=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return False, "", "系统找不到 powershell"
    except subprocess.TimeoutExpired:
        return False, "", "PowerShell 执行超时"
    stdout = (proc.stdout or b"").decode("utf-8", "ignore")
    stderr = (proc.stderr or b"").decode("utf-8", "ignore")
    return proc.returncode == 0, stdout, stderr


def _run_printui(argv: list[str], timeout: float = 20.0):
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return False, "找不到 rundll32"
    except subprocess.TimeoutExpired:
        return False, "printui 执行超时"
    stderr = (proc.stderr or b"").decode("utf-8", "ignore")
    return proc.returncode == 0, stderr


def install_remote_printer(
    selection: dict,
    driver_name: str,
    display_name: str | None = None,
    executor=_run_ps,
) -> dict:
    """安装远程打印机；非管理员直接拒绝，不执行任何系统命令。"""
    if not selection.get("relay_port"):
        return {"ok": False, "error": "该打印机未提供中继端口"}
    if not is_admin():
        return {"ok": False, "error": "需要管理员权限，请以管理员身份运行后再安装"}

    port_name = port_name_for(selection["node_name"], selection["printer_name"])
    for command in build_install_commands(
        selection, driver_name, display_name
    ):
        ok, _, err = executor(command)
        if not ok:
            log.warning("PowerShell 安装失败，尝试 printui 回退：%s", err)
            p_ok, p_err = _run_printui(
                build_printui_command(selection, driver_name, display_name)
            )
            if not p_ok:
                return {
                    "ok": False,
                    "error": f"安装失败：{err or p_err}",
                    "port_name": port_name,
                }
    return {
        "ok": True,
        "error": "",
        "port_name": port_name,
        "display_name": display_name or display_name_for(selection),
    }


def uninstall_remote_printer(
    display: str, port_name: str, executor=_run_ps
) -> dict:
    commands = [
        f"Remove-Printer -Name {_ps_quote(display)} -ErrorAction SilentlyContinue",
        f"Remove-PrinterPort -Name {_ps_quote(port_name)} -ErrorAction SilentlyContinue",
    ]
    for command in commands:
        ok, _, err = executor(command)
        if not ok:
            return {"ok": False, "error": err}
    return {"ok": True, "error": ""}


def uninstall_by_port(port_name: str, executor=_run_ps) -> dict:
    """按端口名反查并移除挂载的打印机，再删除端口。"""
    quoted = _ps_quote(port_name)
    commands = [
        f"Get-Printer | Where-Object {{ $_.PortName -eq {quoted} }} "
        f"| Remove-Printer -ErrorAction SilentlyContinue",
        f"Remove-PrinterPort -Name {quoted} -ErrorAction SilentlyContinue",
    ]
    for command in commands:
        ok, _, err = executor(command)
        if not ok:
            return {"ok": False, "error": err}
    return {"ok": True, "error": ""}


# ---------------------------------------------------------------------------
# Slime 虚拟队列：幂等自动安装（启动时调用）
# ---------------------------------------------------------------------------
def _printer_exists(name: str) -> bool:
    from . import printer_win

    return printer_win.printer_exists(name)


def _port_exists(name: str) -> bool:
    from . import printer_win

    return printer_win.port_exists(name)


def build_ensure_slime_commands(
    queue_name: str,
    port_name: str,
    ingress_port: int,
    driver_name: str,
    host: str = "127.0.0.1",
) -> list[str]:
    """生成带存在性守卫的 Add-PrinterPort / Add-Printer 命令（幂等，可重复执行）。"""
    q = _ps_quote
    add_port = (
        f"if (-not (Get-PrinterPort -Name {q(port_name)} -ErrorAction SilentlyContinue)) {{ "
        f"Add-PrinterPort -Name {q(port_name)} -PrinterHostAddress {q(host)} "
        f"-PortNumber {int(ingress_port)} }}"
    )
    add_printer = (
        f"if (-not (Get-Printer -Name {q(queue_name)} -ErrorAction SilentlyContinue)) {{ "
        f"Add-Printer -Name {q(queue_name)} -DriverName {q(driver_name)} "
        f"-PortName {q(port_name)} }}"
    )
    return [add_port, add_printer]


def ensure_slime_queue(
    queue_name: str,
    port_name: str,
    ingress_port: int,
    driver_name: str = "Microsoft Print To PDF",
    executor=_run_ps,
    printer_exists_fn=_printer_exists,
    port_exists_fn=_port_exists,
    admin_check=None,
) -> dict:
    """幂等确保 Slime 虚拟队列存在并经端口映射到入口程序。

    - 队列与端口都已存在：直接返回，不执行任何系统命令；
    - 任一缺失且当前为管理员：执行带守卫的安装命令自动创建；
    - 非管理员：不执行，返回需管理员的提示（不阻断服务启动）。
    """
    check = admin_check if admin_check is not None else is_admin
    have_printer = printer_exists_fn(queue_name)
    have_port = port_exists_fn(port_name)
    if have_printer and have_port:
        return {
            "ok": True,
            "already": True,
            "queue_name": queue_name,
            "port_name": port_name,
        }
    if not check():
        return {
            "ok": False,
            "admin": False,
            "error": "缺少 Slime 队列且当前非管理员，无法自动创建（请以管理员身份运行一次）",
        }
    last_error = ""
    for command in build_ensure_slime_commands(
        queue_name, port_name, ingress_port, driver_name
    ):
        ok, _, err = executor(command)
        if not ok:
            last_error = err
            log.warning("自动创建 Slime 命令失败：%s", err)
    if last_error:
        return {"ok": False, "error": f"自动创建 Slime 失败：{last_error}"}
    return {
        "ok": True,
        "created": True,
        "queue_name": queue_name,
        "port_name": port_name,
    }


# ---------------------------------------------------------------------------
# Slime 主动安装：非管理员时自动弹 UAC 提权
# ---------------------------------------------------------------------------
def default_installer_path() -> str:
    """提权辅助脚本位置：%LOCALAPPDATA%/PrintMesh/install_slime.ps1（用户可写）。"""
    import os
    import tempfile

    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return os.path.join(base, "PrintMesh", "install_slime.ps1")


def build_slime_install_ps1(
    queue_name: str,
    port_name: str,
    ingress_port: int,
    driver_name: str,
    host: str = "127.0.0.1",
) -> str:
    """生成带存在性守卫的提权安装脚本文本（CRLF，$ErrorActionPreference=Stop）。"""
    q = _ps_quote
    lines = [
        "$ErrorActionPreference = 'Stop'",
        (
            f"if (-not (Get-PrinterPort -Name {q(port_name)} -ErrorAction SilentlyContinue)) {{ "
            f"Add-PrinterPort -Name {q(port_name)} -PrinterHostAddress {q(host)} "
            f"-PortNumber {int(ingress_port)} }}"
        ),
        (
            f"if (-not (Get-Printer -Name {q(queue_name)} -ErrorAction SilentlyContinue)) {{ "
            f"Add-Printer -Name {q(queue_name)} -DriverName {q(driver_name)} "
            f"-PortName {q(port_name)} }}"
        ),
    ]
    return "\r\n".join(lines) + "\r\n"


def _write_text(path: str, content: str) -> None:
    import os

    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)


def _build_elevation_command(installer_path: str) -> str:
    arg_array = ",".join(
        _ps_quote(part)
        for part in ("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", installer_path)
    )
    return f"Start-Process powershell -Verb RunAs -Wait -ArgumentList {arg_array}"


def ensure_slime_with_elevation(
    queue_name: str,
    port_name: str,
    ingress_port: int,
    driver_name: str = "Microsoft Print To PDF",
    installer_path: str | None = None,
    executor=_run_ps,
    printer_exists_fn=_printer_exists,
    port_exists_fn=_port_exists,
    file_writer=_write_text,
    admin_check=None,
) -> dict:
    """主动安装 Slime，供菜单「安装/修复 Slime 虚拟打印机」调用。

    - 已存在：幂等返回 already，不做任何事；
    - 管理员：直接执行带守卫的安装命令；
    - 非管理员：写提权 ps1 并经 UAC 拉起管理员 PowerShell（-Wait），随后复检；
      用户取消 UAC 或安装失败均如实返回，不抛异常。
    """
    check = admin_check if admin_check is not None else is_admin
    if printer_exists_fn(queue_name) and port_exists_fn(port_name):
        return {
            "ok": True,
            "already": True,
            "queue_name": queue_name,
            "port_name": port_name,
        }
    if check():
        return ensure_slime_queue(
            queue_name,
            port_name,
            ingress_port,
            driver_name,
            executor=executor,
            printer_exists_fn=printer_exists_fn,
            port_exists_fn=port_exists_fn,
            admin_check=check,
        )
    script_path = installer_path or default_installer_path()
    file_writer(
        script_path,
        build_slime_install_ps1(
            queue_name, port_name, ingress_port, driver_name
        ),
    )
    ok, _, err = executor(_build_elevation_command(script_path))
    if not ok:
        if "cancel" in (err or "").lower() or "取消" in (err or ""):
            return {"ok": False, "error": "已取消管理员授权，未安装 Slime"}
        return {"ok": False, "error": f"提权安装失败：{err}"}
    # 提权进程结束后复检，确认对象确已创建
    if printer_exists_fn(queue_name) and port_exists_fn(port_name):
        return {
            "ok": True,
            "created": True,
            "elevated": True,
            "queue_name": queue_name,
            "port_name": port_name,
        }
    return {"ok": False, "error": "提权流程结束但未检测到 Slime，请查看日志"}


def build_firewall_ps(
    port: int = 58723, relay_base: int = 38400, relay_count: int = 21
) -> list[str]:
    """生成放行主端口与中继段的 New-NetFirewallRule 命令。"""
    relay_end = int(relay_base) + int(relay_count) - 1
    relay_range = f"{int(relay_base)}-{relay_end}"
    return [
        f"New-NetFirewallRule -DisplayName 'PrintMesh Discovery UDP' "
        f"-Direction Inbound -Action Allow -Protocol UDP -LocalPort {int(port)}",
        f"New-NetFirewallRule -DisplayName 'PrintMesh HTTP TCP' "
        f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {int(port)}",
        f"New-NetFirewallRule -DisplayName 'PrintMesh Relay TCP' "
        f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {relay_range}",
    ]


def build_firewall_netsh(
    port: int = 58723, relay_base: int = 38400, relay_count: int = 21
) -> list[str]:
    """旧机 netsh advfirewall 回退命令。"""
    relay_end = int(relay_base) + int(relay_count) - 1
    relay_range = f"{int(relay_base)}-{relay_end}"
    return [
        f'netsh advfirewall firewall add rule name="PrintMesh Discovery UDP" '
        f"dir=in action=allow protocol=UDP localport={int(port)}",
        f'netsh advfirewall firewall add rule name="PrintMesh HTTP TCP" '
        f"dir=in action=allow protocol=TCP localport={int(port)}",
        f'netsh advfirewall firewall add rule name="PrintMesh Relay TCP" '
        f"dir=in action=allow protocol=TCP localport={relay_range}",
    ]


def list_installed(executor=_run_ps) -> list[str]:
    command = (
        "Get-PrinterPort | Where-Object { $_.Name -like '"
        + _PORT_PREFIX
        + "_*' } | Select-Object -ExpandProperty Name"
    )
    ok, out, _ = executor(command)
    if not ok:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]
