# -*- coding: utf-8 -*-
"""Windows 本地打印：打印机枚举与 RAW 字节提交。

系统依赖 ``pywin32``（导入名 ``win32print``）。在非 Windows 环境或缺少
依赖时，模块仍可正常导入，:func:`is_supported` 返回 False，所有公开函数
安全降级，绝不抛到调用方。

并发控制：
- 模块级 :class:`~threading.BoundedSemaphore` 限制全局在途 RAW 作业句柄数；
- 每台打印机一把锁，保证同一打印机的字节不会交错。
"""
from __future__ import annotations

import logging
import threading

log = logging.getLogger("slimel.script.lan_printer_fabric.printer_win")

try:  # 仅 Windows + pywin32 可用
    import win32print  # type: ignore
except Exception:  # noqa: BLE001 - 任何导入失败都降级
    win32print = None  # type: ignore

try:  # GDI 文本后端（主机基/GDI 打印机），部分精简安装可能缺失
    import win32ui  # type: ignore
    import win32con  # type: ignore
except Exception:  # noqa: BLE001
    win32ui = None  # type: ignore
    win32con = None  # type: ignore

try:  # winreg 为 Windows 标准库，用于读取驱动声明的打印语言
    import winreg
except Exception:  # noqa: BLE001 - 非 Windows 降级
    winreg = None  # type: ignore

# 单块写入大小 64KB
_CHUNK_SIZE = 64 * 1024

# 默认全局在途作业上限
_DEFAULT_CONCURRENCY = 4

# ---------------------------------------------------------------------------
# 并发原语
# ---------------------------------------------------------------------------
_slots = threading.BoundedSemaphore(_DEFAULT_CONCURRENCY)
_concurrency = _DEFAULT_CONCURRENCY
_printer_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def configure_print_slots(max_concurrency: int) -> None:
    """重建全局打印信号量（启动时按配置调用）。"""
    global _slots, _concurrency
    n = max(1, int(max_concurrency))
    _slots = threading.BoundedSemaphore(n)
    _concurrency = n
    log.info("打印并发上限设置为 %d", n)


def _printer_lock(printer_name: str) -> threading.Lock:
    with _locks_guard:
        lock = _printer_locks.get(printer_name)
        if lock is None:
            lock = threading.Lock()
            _printer_locks[printer_name] = lock
        return lock


# ---------------------------------------------------------------------------
# 能力探测与枚举
# ---------------------------------------------------------------------------
def is_supported() -> bool:
    """当前环境是否支持 win32print，永不抛异常。"""
    return win32print is not None


def get_default_printer() -> str | None:
    if not is_supported():
        return None
    try:
        return win32print.GetDefaultPrinter()
    except Exception:  # noqa: BLE001
        log.exception("获取默认打印机失败")
        return None


def _enum_printers() -> list:
    if not is_supported():
        return []
    try:
        flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
        return win32print.EnumPrinters(flags, None, 2) or []
    except Exception:  # noqa: BLE001
        log.exception("枚举打印机失败")
        return []


def list_local_printers() -> list[dict]:
    """枚举本机本地/已连接打印机，归一化、去重、默认优先排序。"""
    if not is_supported():
        return []
    default = get_default_printer()
    result: list[dict] = []
    seen: set[str] = set()
    for item in _enum_printers():
        try:
            name = item.get("pPrinterName")
            if not name or name in seen:
                continue
            seen.add(name)
            result.append(
                {
                    "name": name,
                    "driver": item.get("pDriverName", "") or "",
                    "port": item.get("pPortName", "") or "",
                    "is_default": bool(name == default),
                }
            )
        except Exception:  # noqa: BLE001
            log.exception("解析打印机条目失败：%r", item)
    result.sort(key=lambda p: (not p["is_default"], p["name"].lower()))
    return result


def printer_exists(printer_name: str) -> bool:
    if not is_supported() or not printer_name:
        return False
    return any(p["name"] == printer_name for p in list_local_printers())


def list_ports() -> list[str]:
    """枚举本机打印端口名，非 Windows/缺依赖安全返回空，绝不抛异常。"""
    if not is_supported():
        return []
    try:
        items = win32print.EnumPorts(None, 2) or []
    except Exception:  # noqa: BLE001
        log.exception("枚举打印端口失败")
        return []
    names = []
    for item in items:
        # pywin32 EnumPorts 端口名键为 'Name'（部分版本为 'pPortName'），兼容读取
        name = None
        if isinstance(item, dict):
            name = item.get("Name") or item.get("pPortName")
        if name:
            names.append(str(name))
    return names


def port_exists(port_name: str) -> bool:
    if not is_supported() or not port_name:
        return False
    return port_name in list_ports()


# ---------------------------------------------------------------------------
# 驱动版本与 RAW 直通能力
# ---------------------------------------------------------------------------
# 驱动可能所在的打印环境（按机器架构枚举，失败则跳过）
_DRIVER_ENVS = ("Windows x64", "Windows NT x86", "Windows ARM64")


def get_driver_versions() -> dict[str, int]:
    """枚举已安装打印驱动，返回 ``{驱动名: 主版本号(3/4)}``。

    任何环境枚举失败都跳过，绝不抛异常；非 Windows/缺依赖时返回空映射。
    """
    if not is_supported():
        return {}
    versions: dict[str, int] = {}
    for env in _DRIVER_ENVS:
        try:
            items = win32print.EnumPrinterDrivers(None, env, 2) or []
        except Exception:  # noqa: BLE001 - 该环境不存在或不可读，跳过
            log.debug("枚举驱动环境 %s 失败", env, exc_info=True)
            continue
        for item in items:
            name = item.get("Name")
            ver = item.get("Version")
            if name and ver is not None and name not in versions:
                versions[name] = int(ver)
    return versions


def get_printer_languages(printer_name: str) -> list[str]:
    """读取驱动声明的打印语言（注册表 DsDriver\\printLanguage）。

    返回如 ``["EPL"]``、``["PCL", "PS"]``；GDI/主机基打印机没有可用的
    直通语言，返回空列表。任何失败都安全降级为空，不抛异常。
    """
    if winreg is None or not printer_name:
        return []
    sub = r"SYSTEM\CurrentControlSet\Control\Print\Printers"
    try:
        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            f"{sub}\\{printer_name}\\DsDriver",
        )
    except OSError:
        return []
    try:
        value, _vtype = winreg.QueryValueEx(key, "printLanguage")
    except OSError:
        return []
    finally:
        winreg.CloseKey(key)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def list_printers_raw_capability() -> list[dict]:
    """返回本机打印机的驱动 RAW 直通能力。

    每项含 ``name/driver/port/driver_version/raw_capable/languages``：
    v3 驱动支持 RAW 数据直通；``languages`` 为该设备可识别的页面语言
    （如 EPL/ZPL/PCL），GDI 主机基打印机为空，此时即便 v3 也无法直接
    消费 RAW 文本，需走系统打印机挂载路径。
    """
    if not is_supported():
        return []
    versions = get_driver_versions()
    result: list[dict] = []
    for printer in list_local_printers():
        driver = printer.get("driver", "") or ""
        name = printer["name"]
        ver = versions.get(driver)
        languages = get_printer_languages(name)
        result.append(
            {
                "name": name,
                "driver": driver,
                "port": printer.get("port", "") or "",
                "driver_version": ver,
                "raw_capable": ver == 3,
                "languages": languages,
            }
        )
    return result


# ---------------------------------------------------------------------------
# RAW 提交
# ---------------------------------------------------------------------------
def _as_bytes(data) -> bytes | None:
    if isinstance(data, bytes):
        return data
    if isinstance(data, bytearray):
        return bytes(data)
    try:
        return str(data).encode("utf-8")
    except Exception:  # noqa: BLE001
        return None


def submit_raw_print_job(
    printer_name: str,
    data,
    job_name: str = "printmesh-raw-job",
    acquire_timeout: float = 2.0,
) -> dict:
    """把 RAW 字节提交给指定打印机。

    返回统一结构 ``{"ok": bool, "error": str}``，任何失败都不抛异常、
    不残留句柄；信号量获取超时返回明确的"并发上限"错误。
    """
    if not is_supported():
        return {"ok": False, "error": "win32print 不可用（非 Windows 或缺少 pywin32）"}

    payload = _as_bytes(data)
    if payload is None:
        return {"ok": False, "error": "数据无法编码为字节"}
    if not payload:
        return {"ok": False, "error": "空数据"}
    if not printer_name:
        return {"ok": False, "error": "缺少打印机名称"}

    if not _slots.acquire(timeout=acquire_timeout):
        return {"ok": False, "error": "打印并发上限，请求被拒绝"}

    try:
        lock = _printer_lock(printer_name)
        with lock:
            try:
                handle = win32print.OpenPrinter(printer_name)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"OpenPrinter 失败: {exc}"}
            try:
                # DOC_INFO_1=(pDocName,pOutputFile,pDataType)，level 1 是 pywin32
                # 兼容性最好的写法；level 2 在部分驱动上抛 "information level not supported"
                win32print.StartDocPrinter(handle, 1, (job_name, None, "RAW"))
                try:
                    win32print.StartPagePrinter(handle)
                    try:
                        for offset in range(0, len(payload), _CHUNK_SIZE):
                            win32print.WritePrinter(
                                handle, payload[offset : offset + _CHUNK_SIZE]
                            )
                    finally:
                        win32print.EndPagePrinter(handle)
                finally:
                    win32print.EndDocPrinter(handle)
            finally:
                win32print.ClosePrinter(handle)
        log.info("RAW 提交成功：打印机=%s 作业=%s 字节=%d",
                 printer_name, job_name, len(payload))
        return {"ok": True, "error": ""}
    except Exception as exc:  # noqa: BLE001
        log.exception("RAW 打印失败：%s", printer_name)
        return {"ok": False, "error": str(exc)}
    finally:
        _slots.release()


# ---------------------------------------------------------------------------
# GDI 文本后端（主机基/GDI 打印机）
# ---------------------------------------------------------------------------
# 文本解码候选编码（UTF-8 优先，兼容 GBK 中文，latin-1 兜底）
_TEXT_ENCODINGS = ("utf-8", "gbk", "latin-1")

# 页面边距（逻辑像素）与正文字号（磅）
_GDI_MARGIN = 60
_GDI_FONT_PT = 12


def gdi_backend_supported() -> bool:
    """GDI 文本后端是否可用（需要 win32ui/win32con）。"""
    return win32ui is not None and win32con is not None and win32print is not None


def _decode_text(data) -> str | None:
    """把字节/字符串解码为文本，多编码回退；无法解码返回 None。"""
    if isinstance(data, str):
        return data
    if isinstance(data, (bytes, bytearray)):
        raw = bytes(data)
        for enc in _TEXT_ENCODINGS:
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
    return None


def submit_gdi_text_print_job(
    printer_name: str,
    data,
    job_name: str = "printmesh-gdi-job",
    acquire_timeout: float = 2.0,
) -> dict:
    """用 GDI 在本地渲染文本并提交给主机基/GDI 打印机。

    与 :func:`submit_raw_print_job` 不同，这里通过打印机 DC 真正绘制文本，
    适用于不声明任何直通页面语言的 GDI 主机基打印机（如 Deli）。返回统一
    结构 ``{"ok": bool, "error": str}``，复用全局信号量与每打印机锁。
    """
    if not gdi_backend_supported():
        return {"ok": False, "error": "GDI 后端不可用（缺少 win32ui/win32con）"}
    text = _decode_text(data)
    if text is None:
        return {"ok": False, "error": "数据无法解码为文本"}
    if not text.strip():
        return {"ok": False, "error": "空文本"}
    if not printer_name:
        return {"ok": False, "error": "缺少打印机名称"}

    if not _slots.acquire(timeout=acquire_timeout):
        return {"ok": False, "error": "打印并发上限，请求被拒绝"}

    dc = None
    font = None
    try:
        lock = _printer_lock(printer_name)
        with lock:
            dc = win32ui.CreateDC()
            dc.CreatePrinterDC(printer_name)

            printable_w = dc.GetDeviceCaps(win32con.HORZRES)
            printable_h = dc.GetDeviceCaps(win32con.VERTRES)
            logy = dc.GetDeviceCaps(win32con.LOGPIXELSY)
            # 负高度表示以字符高度（em）为准，更贴近 Word 字号语义
            font_height = -int(_GDI_FONT_PT * logy / 72)
            font = win32ui.CreateFont(
                {"name": "SimSun", "height": font_height, "weight": win32con.FW_NORMAL}
            )
            dc.SelectObject(font)
            # 实际行高（含外部行距）
            metrics = dc.GetTextMetrics()
            line_h = int(metrics["tmHeight"]) + int(metrics["tmExternalLeading"])
            if line_h <= 0:
                line_h = font_height and -font_height

            right = printable_w - _GDI_MARGIN
            bottom = printable_h - _GDI_MARGIN

            dc.StartDoc(job_name)
            try:
                dc.StartPage()
                y = _GDI_MARGIN
                lines = text.splitlines() or [""]
                for line in lines:
                    if y + line_h > bottom:
                        # 超出可打印区域：换页
                        dc.EndPage()
                        dc.StartPage()
                        y = _GDI_MARGIN
                    dc.TextOut(_GDI_MARGIN, y, line)
                    y += line_h
                dc.EndPage()
                dc.EndDoc()
            except Exception:
                try:
                    dc.AbortDoc()
                except Exception:  # noqa: BLE001
                    pass
                raise
            dc.DeleteDC()
            dc = None
        log.info("GDI 文本提交成功：打印机=%s 作业=%s 行数=%d",
                 printer_name, job_name, len(lines))
        return {"ok": True, "error": ""}
    except Exception as exc:  # noqa: BLE001
        log.exception("GDI 文本打印失败：%s", printer_name)
        return {"ok": False, "error": str(exc)}
    finally:
        if dc is not None:
            try:
                dc.DeleteDC()
            except Exception:  # noqa: BLE001
                pass
        _slots.release()


# ---------------------------------------------------------------------------
# 测试页
# ---------------------------------------------------------------------------
def make_test_page(kind: str = "text") -> bytes:
    """生成 RAW 测试页：纯文本（末尾换页符）、ZPL 或 EPL 指令。

    具体选哪种应与目标打印机声明的打印语言一致（见
    :func:`get_printer_languages`）：EPL 机型（如 POSTEK G-3106）用
    ``epl``，ZPL 机型用 ``zpl``，普通 PCL/文本打印机用 ``text``。
    """
    kind = (kind or "text").lower()
    if kind == "zpl":
        return (
            b"^XA\n"
            b"^FO50,50^A0N,40,40^FDPrintMesh Test^FS\n"
            b"^FO50,110^A0N,28,28^FDZPL RAW RELAY OK^FS\n"
            b"^XZ\n"
        )
    if kind == "epl":
        return (
            b"N\r\n"
            b"q600\r\n"
            b"Q400,24\r\n"
            b'A20,20,0,5,1,1,N,"PrintMesh EPL Test"\r\n'
            b'A20,80,0,4,1,1,N,"EPL RAW RELAY OK"\r\n'
            b"P1\r\n"
        )
    header = b"PrintMesh RAW test page\r\n" + b"=" * 40 + b"\r\n"
    return header + b"RAW transport OK. If this page prints, the spooler works.\r\n\f"
