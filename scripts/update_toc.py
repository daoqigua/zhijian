#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""目录域自动更新(update_toc)—— 2026-10-05, 办公化方案快赢项。

痛点: 转换产物里的目录域是"死"的, 用户打开 Word 看到页码不对,
得自己 Ctrl+A 全选按 F9 —— 普通人不知道 F9 是什么。

方案: 转完用 Word COM 把域全部刷新再保存, 用户打开即是好的。
通道照抄 word_gate: 拷到纯 ASCII 路径(Word COM 对中文路径会乱码),
PowerShell 起 Word 打开 -> Fields.Update() + 各目录 Update() ->
保存 -> 写回原位 -> 清理。

零成本路径: 先解包看 document.xml 有没有 TOC 域指令, 没有(大多数
转换产物)就完全不碰 Word —— 批量转换不为无目录的文档付 Word 启动。

降级: 没装 Word / COM 被拒 -> ok=False + 人话原因, 绝不抛异常,
调用方回落为"打开后按 F9"提示。

跑法:
  <venv>/python.exe update_toc.py 某文件.docx     # 单个(无 TOC 秒回)
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

ASCII_DIR = os.path.join(tempfile.gettempdir(), "pdf2docx_toc")
os.makedirs(ASCII_DIR, exist_ok=True)

PS_PATH = os.path.join(ASCII_DIR, "_update_toc.ps1")
with open(PS_PATH, "w") as _f:
    _f.write('''param([string]$p)
$ErrorActionPreference = "Stop"
try {
    $word = New-Object -ComObject Word.Application
} catch {
    Write-Output ("NOWORD " + $_.Exception.Message)
    exit
}
$word.Visible = $false
$word.DisplayAlerts = 0
try {
    $d = $word.Documents.Open($p)
    $nFields = $d.Fields.Update()
    $nTocs = $d.TablesOfContents.Count
    for ($i = 1; $i -le $nTocs; $i++) {
        $d.TablesOfContents.Item($i).Update() | Out-Null
    }
    $d.Save()
    $d.Close($false)
    Write-Output ("OK fields=" + $nFields + " tocs=" + $nTocs)
} catch {
    Write-Output ("FAIL " + $_.Exception.Message)
} finally {
    $word.Quit()
}
''')


def has_toc_field(docx_path):
    """零成本预检: document.xml 里有没有 TOC 域指令。"""
    try:
        with zipfile.ZipFile(docx_path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
    except Exception:
        return False
    # 域指令两种形态: <w:instrText> TOC \o ... 与 fldSimple w:instr=" TOC ..."
    if re.search(r"<w:instrText[^>]*>[^<]*TOC", xml):
        return True
    if re.search(r'w:instr="[^"]*TOC', xml):
        return True
    return False


def _cleanup(path):
    try:
        os.remove(path)
    except OSError:
        pass


def update_toc(docx_path, timeout=180):
    """更新 docx 里的目录/域。返回 dict, 绝不抛异常。

    {ok, fields, tocs, error, skipped}
      skipped: 无 TOC 域时的说明(没碰 Word, 零成本路径)
    """
    r = {"ok": False, "fields": 0, "tocs": 0, "error": None, "skipped": None}
    if not os.path.isfile(docx_path):
        r["error"] = "文件不存在"
        return r
    if not docx_path.lower().endswith(".docx"):
        r["error"] = "不是 .docx 文件"
        return r
    if not has_toc_field(docx_path):
        r["ok"] = True
        r["skipped"] = "无目录域, 无需更新"
        return r

    stamp = "%d_%d" % (os.getpid(), int(time.time()))
    tmp = os.path.join(ASCII_DIR, "toc_%s.docx" % stamp)
    try:
        shutil.copy(docx_path, tmp)
    except OSError as e:
        r["error"] = "拷贝失败: %s" % e
        return r

    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", PS_PATH, "-p", tmp],
            capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        _cleanup(tmp)
        r["error"] = "Word 更新超时(%ds)" % timeout
        return r

    out = (proc.stdout or b"").decode("gbk", "ignore").strip()
    err = (proc.stderr or b"").decode("gbk", "ignore").strip()

    if out.startswith("NOWORD"):
        _cleanup(tmp)
        r["error"] = "本机没有可用的 Word: " + out[6:].strip()[:80]
        return r

    if out.startswith("OK"):
        m_f = re.search(r"fields=(\d+)", out)
        m_t = re.search(r"tocs=(\d+)", out)
        r["fields"] = int(m_f.group(1)) if m_f else 0
        r["tocs"] = int(m_t.group(1)) if m_t else 0
        try:
            shutil.copy(tmp, docx_path)   # 先写回原位, 再清理临时文件
            r["ok"] = True
        except OSError as e:
            r["error"] = "Word 已更新但写回失败: %s" % e
        _cleanup(tmp)
        return r

    _cleanup(tmp)
    r["error"] = (out[4:].strip() if out.startswith("FAIL") else
                  err.strip() or "Word 更新失败")[:120]
    return r


def main():
    bad = 0
    for p in sys.argv[1:]:
        name = os.path.basename(p)
        r = update_toc(p)
        if r.get("skipped"):
            print("- %s: %s" % (name, r["skipped"]))
        elif r["ok"]:
            print("+ %s: 已更新 %d 个目录 / %d 个域" % (name, r["tocs"],
                                                       r["fields"]))
        else:
            print("x %s: %s" % (name, r["error"]))
            bad += 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
