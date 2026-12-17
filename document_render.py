# -*- coding: utf-8 -*-
"""中性格式（PDF）文档的本地渲染。

Slime 固定入口只产出 PDF，不绑定具体设备；由本模块在目标打印机所在节点调用
SumatraPDF 无界面把 PDF 打印到该节点已安装的打印机，从而支持任意机型。
"""
from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import uuid
from pathlib import Path

log = logging.getLogger("slimel.script.lan_printer_fabric")

# 单作业渲染超时（秒），大文档兜底
RENDER_TIMEOUT = 120


def default_renderer_path() -> str:
    """默认渲染器路径：<package>/bin/SumatraPDF.exe。

    SumatraPDF 不随仓库分发，需用户自行从官网下载后放到该路径，
    或在配置项 slime_renderer_path 指定完整路径。
    """
    return str(Path(__file__).resolve().parent / "bin" / "SumatraPDF.exe")


def renderer_path(cfg=None) -> str:
    """配置可覆盖渲染器路径；否则用默认路径（<包>/bin/SumatraPDF.exe）。

    ``cfg is None`` 只用于只读状态探测，不触碰任何配置对象。
    """
    if cfg is None:
        return default_renderer_path()
    return str(cfg.get("slime_renderer_path", "") or default_renderer_path())


def renderer_available(cfg=None) -> bool:
    """渲染器文件是否可读；不执行、不创建临时文件。"""
    path = renderer_path(cfg)
    return bool(path and os.path.isfile(path) and os.access(path, os.R_OK))


def render_pdf_to_printer(cfg, printer_name: str, pdf_data: bytes) -> dict:
    """把 PDF 字节渲染到指定的本地打印机，返回统一结果 dict。"""
    exe = renderer_path(cfg)
    if not renderer_available(cfg):
        return {"ok": False, "error": "renderer_missing: " + exe}
    if not pdf_data:
        return {"ok": False, "error": "PDF 内容为空"}
    work = Path(tempfile.gettempdir()) / "PrintMesh"
    work.mkdir(parents=True, exist_ok=True)
    pdf_path = work / f"{uuid.uuid4().hex}.pdf"
    try:
        pdf_path.write_bytes(pdf_data)
        args = [exe, "-print-to", printer_name, "-silent", str(pdf_path)]
        proc = subprocess.run(args, capture_output=True, timeout=RENDER_TIMEOUT)
        if proc.returncode != 0:
            detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
            return {
                "ok": False,
                "error": f"SumatraPDF 退出码 {proc.returncode} {detail}".strip(),
            }
        log.info("PDF 渲染提交成功：打印机=%s 字节=%d", printer_name, len(pdf_data))
        return {"ok": True, "error": ""}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "PDF 渲染超时"}
    except Exception as exc:  # noqa: BLE001
        log.exception("PDF 渲染异常")
        return {"ok": False, "error": str(exc)}
    finally:
        try:
            pdf_path.unlink()
        except OSError:
            pass
