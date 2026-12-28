# -*- coding: utf-8 -*-
"""
_mupdf_quiet.py — 把 MuPDF 的告警从 stdout 赶进「可主动取回」的通道。

为什么需要（这是踩过的坑，不是洁癖）
------------------------------------
MuPDF 遇到损坏/非标准 PDF 时会打印，例如：

    MuPDF error: format error: object is not a stream
    MuPDF error: format error: cannot find startxref

关键在于它走的是 **stdout，不是 stderr**。后果：

  1. `--json` 输出被污染 —— 机读解析直接失败（GUI 与批测消费方必崩）；
  2. 批测汇总里混入噪声行，掩盖真实结论；
  3. 最坏的情况是**静默的**：调用方以为 JSON 解析失败是"没有输出"，
     而不是"输出里多了一行"。

本模块在 import 时即关闭 MuPDF 的自动打印。**告警不会丢失** —— 仍可用
`drain_warnings()` 取回，由调用方决定写进报告还是日志。也就是说：
不是把信息扔掉，而是把「什么时候给用户看」的决定权收回自己手里。

用法
----
    import _mupdf_quiet          # import 即生效，无需其它调用
    ...
    w = _mupdf_quiet.drain_warnings()   # 需要时取回（取回即清空）
"""

import sys

__all__ = ["quiet", "drain_warnings", "available"]


def _load():
    """优先 pymupdf；1.24 之前的老包名是 fitz。"""
    for name in ("pymupdf", "fitz"):
        try:
            return __import__(name)
        except ImportError:
            continue
    return None


_M = _load()


def available() -> bool:
    return _M is not None


def quiet() -> bool:
    """关闭 MuPDF 向 stdout/stderr 的自动打印。幂等，可重复调用。"""
    if _M is None:
        return False
    ok = True
    for fn in ("mupdf_display_errors", "mupdf_display_warnings"):
        try:
            getattr(_M.TOOLS, fn)(False)
        except Exception:
            ok = False
    return ok


def drain_warnings() -> str:
    """取回并清空累积的 MuPDF 告警。已关闭自动打印，信息不会丢。"""
    if _M is None:
        return ""
    try:
        return _M.TOOLS.mupdf_warnings() or ""
    except Exception:
        return ""


# import 即生效：所有导入本模块的脚本自动获得干净的 stdout
quiet()
