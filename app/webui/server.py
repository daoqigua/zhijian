# -*- coding: utf-8 -*-
"""PDF 转 Word —— 本地网页界面(试用版 v0.2)。

纯标准库零依赖, 跑在受管 venv 上(不再依赖 Anaconda 的 tkinter)。
浏览器只是壳: 文件经 localhost 上传到本机临时目录, 转换走 pdf2word.py
一键入口(--json 机读结果), 输出写入 用户\\Downloads\\PDF转Word输出\\。

跑法:
  <venv>python server.py             # 起服务并自动打开浏览器
  <venv>python server.py --no-open   # 只起服务不开浏览器
  <venv>python server.py --smoke     # 冒烟自检(路由+界面可达, 自动退出)
"""
import json
import hashlib
import os
import queue
import secrets
import re
import signal
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
import zipfile
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote as urllib_quote, unquote

import fitz   # 合并/拆分用(宿主环境自带)
import io

_PROJECT_ROOT = str(Path(__file__).resolve().parents[2])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from semantic import blind_queue, workbench

from PIL import Image, ImageDraw, ImageFont, ImageOps   # 图片/水印用

APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
CSRF_TOKEN = secrets.token_urlsafe(32)
VENV_PY = sys.executable  # 转换子进程与服务器同一解释器


def _find_p2w():
    """scripts/pdf2word.py 的位置在 dev(../../scripts)与打包(../scripts)
    布局下层级不同, 按存在性探测。"""
    for cand in (os.path.join(APP_DIR, "..", "scripts", "pdf2word.py"),
                 os.path.join(APP_DIR, "..", "..", "scripts",
                              "pdf2word.py")):
        p = os.path.normpath(cand)
        if os.path.isfile(p):
            return p
    return os.path.normpath(os.path.join(APP_DIR, "..", "..", "scripts",
                                         "pdf2word.py"))


P2W = _find_p2w()
SEMANTIC_CLI = os.path.join(os.path.dirname(P2W), 'semantic_convert.py')
OUT_DIR = os.path.join(os.path.expanduser("~"), "Downloads",
                       "PDF转Word输出")
UPLOAD_ROOT = os.path.join(tempfile.gettempdir(), "pdf2word_webui")
TIMEOUT = 900        # 单文件上限(秒), 百页标书实测 5 分钟级
MAX_UPLOAD = 300 * 1024 * 1024
PORTS = list(range(8377, 8387))

STATE_WAIT, STATE_RUN, STATE_OK, STATE_WARN, STATE_BAD = (
    "待转换", "转换中", "完成", "有警告", "已拒绝")

_lock = threading.Lock()
_jobs = {}            # id -> dict(name/pdf/out/state/route/sim/secs/report)
_order = []           # 上传顺序(仅用于稳定遍历)
_q = queue.Queue()    # 待转换 id
_worker_started = False
_blind_store = None
_blind_store_lock = threading.Lock()
_blind_draft_store = None


def _get_blind_store():
    global _blind_store
    if _blind_store is None:
        with _blind_store_lock:
            if _blind_store is None:
                _blind_store = blind_queue.Store.from_env()
    return _blind_store


def _get_blind_draft_store():
    global _blind_draft_store
    strict_store = _get_blind_store()
    if _blind_draft_store is None:
        with _blind_store_lock:
            if _blind_draft_store is None:
                _blind_draft_store = blind_queue.DraftStore(strict_store)
    return _blind_draft_store


def _stop_semantic_process_tree(process):
    """Terminate only the process tree/session created for this CLI invocation."""
    try:
        if os.name == 'nt':
            result = subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode:
                raise OSError((result.stderr or result.stdout or b'taskkill failed').decode('utf-8', 'replace')[-400:])
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        # Keep the failure explicit: killing just the parent cannot certify
        # descendant cleanup, but still reap the exact parent we created.
        try:
            if process.poll() is None:
                process.kill()
        except OSError as fallback:
            return str(exc) + '; parent cleanup failed: ' + str(fallback)
        return str(exc)


def run_semantic_command(arguments, timeout=TIMEOUT):
    """Own the CLI subtree until completion, deadline or explicit cleanup."""
    cmd = [os.environ.get('SEMANTIC_PYTHON') or VENV_PY, SEMANTIC_CLI] + list(arguments)
    if '--json' not in cmd:
        cmd.append('--json')
    process = None
    deadline = time.monotonic() + timeout
    try:
        options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
        process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=dict(os.environ, PYTHONIOENCODING='utf-8'), **options)
        stdout, stderr = process.communicate(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        warning = _stop_semantic_process_tree(process)
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            # A broken descendant cleanup must not turn one deadline into an
            # unbounded wait on an inherited pipe handle.
            warning = warning or '清理后子进程输出管道仍未关闭'
            # Do not close pipes from under Windows communicate reader threads:
            # buffered close can block behind their read lock. Abandon this
            # bounded drain and report unconfirmed cleanup to the caller.
        message = '高质量重建超时，请减少页数后重试'
        if warning:
            message += '；进程树清理未确认: ' + warning
        return {'ok': False, 'refuse': message}
    except Exception as exc:
        if process is not None:
            _stop_semantic_process_tree(process)
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        return {'ok': False, 'refuse': '无法启动高质量重建解释器: %s' % exc}
    raw = (stdout or b'').decode('utf-8', 'replace')
    # The CLI writes indented JSON and inference libraries may prefix log lines.
    for match in reversed(list(re.finditer(r'^\s*\{', raw, re.M))):
        try:
            data, _ = json.JSONDecoder().raw_decode(raw[match.start():].lstrip())
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict) and isinstance(data.get('ok'), bool):
            return data
    err = (stderr or b'').decode('utf-8', 'replace')[-1000:]
    return {'ok': False, 'refuse': '高质量重建无有效 JSON 输出。%s' % (err or raw[-1000:])}


def _owned_path(path, root):
    try:
        candidate, parent = Path(path).resolve(), Path(root).resolve()
        return candidate != parent and candidate.is_relative_to(parent)
    except (OSError, ValueError, TypeError):
        return False


def _semantic_document(job):
    out = job.get('out') or job.get('pending_out')
    path = job.get('semantic_path')
    if not out or not _owned_path(out, OUT_DIR):
        raise ValueError('任务输出路径不合法')
    if not path or Path(path).resolve() != Path(out).with_suffix('.semantic.json').resolve():
        raise ValueError('任务语义文件路径不合法')
    with open(path, encoding='utf-8') as stream:
        document = json.load(stream)
    if document.get('schema_version') != 1 or not isinstance(document.get('formulas'), list):
        raise ValueError('语义文件格式不支持')
    return document


def _semantic_source_pdf(job):
    """Resolve only the source retained inside this task's owned assets."""
    out = job.get('out') or job.get('pending_out')
    if not out or not _owned_path(out, OUT_DIR):
        raise ValueError('任务输出路径不合法')
    source = Path(out).with_suffix('.assets') / 'source.pdf'
    if not _owned_path(source, Path(out).with_suffix('.assets')) or not source.is_file():
        raise ValueError('任务原始 PDF 不存在')
    return source


def _formula_crop(job, formula):
    out = job.get('out') or job.get('pending_out')
    root = Path(out).with_suffix('.assets')
    crop = formula.get('crop')
    if not isinstance(crop, str) or '://' in crop:
        return None
    path = Path(crop)
    if not path.is_absolute():
        path = Path(job['semantic_path']).parent / path
    if _owned_path(path, root) and path.is_file() and path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.webp'):
        return path
    return None


def _semantic_progress(job):
    if not job.get('pending_out') or job.get('pipeline') != 'semantic':
        return job.get('progress')
    path = str(Path(job['pending_out']).with_suffix('.progress.json'))
    try:
        if not _owned_path(path, OUT_DIR):
            return None
        with open(path, encoding='utf-8') as stream:
            value = json.load(stream)
        return {k: value[k] for k in ('stage', 'done', 'total') if k in value}
    except (OSError, ValueError, TypeError):
        return job.get('progress')


def _discover_semantic_jobs():
    """Re-register completed sidecars so the workbench survives a restart."""
    root = Path(OUT_DIR)
    try:
        candidates = sorted(root.glob('*.semantic.json'))
    except OSError:
        return
    with _lock:
        known = set()
        for job in _jobs.values():
            for key in ('out', 'pending_out', 'semantic_path'):
                if job.get(key):
                    try:
                        known.add(Path(job[key]).resolve())
                    except (OSError, ValueError):
                        pass
        for semantic in candidates:
            try:
                semantic = semantic.resolve()
                if semantic in known:
                    continue
                suffix = '.semantic.json'
                if not semantic.name.endswith(suffix):
                    continue
                stem = semantic.name[:-len(suffix)]
                out = semantic.with_name(stem + '.docx').resolve()
                assets = semantic.with_name(stem + '.assets').resolve()
                source = assets / 'source.pdf'
                if not (_owned_path(semantic, root) and _owned_path(out, root) and
                        _owned_path(source, assets)):
                    continue
                if (not out.is_file() or out.stat().st_size <= 0 or
                        not source.is_file() or not source.stat().st_size):
                    continue
                digest = hashlib.sha256(str(semantic).encode('utf-8')).hexdigest()
                jid = digest[:12]
                while jid in _jobs:
                    digest = hashlib.sha256((str(semantic) + ':' + digest).encode('utf-8')).hexdigest()
                    jid = digest[:12]
                quality = {}
                try:
                    with open(semantic, encoding='utf-8') as stream:
                        document = json.load(stream)
                    if document.get('schema_version') != 1 or not isinstance(document.get('formulas'), list):
                        continue
                    quality = document.get('quality') or {}
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    continue
                _jobs[jid] = {
                    'name': out.name, 'size': out.stat().st_size, 'pdf': str(source),
                    'out': str(out), 'semantic_path': str(semantic),
                    'pipeline': 'semantic', 'state': STATE_OK, 'route': 'semantic',
                    'quality': quality, 'report': [
                        '✓ 已从输出目录恢复完成的高质量重建任务',
                        '· 原始 PDF、语义 IR 和 Word 输出均已通过路径完整性检查',
                    ], 'progress': {'stage': '完成'},
                }
                _order.append(jid)
                known.update((semantic, out))
            except (OSError, ValueError, TypeError):
                continue


# ---------- 转换(与 tkinter 版同款调用模式) ----------
def convert_pdf(pdf, out_path, layout="auto", timeout=TIMEOUT,
                math="native"):
    """调一键入口转一份, 返回结果 dict(与 pdf2word --json 一致, 永不抛)。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    cmd = [VENV_PY, P2W, pdf, "--out", out_path, "--json",
           "--layout", layout, "--math", math]
    try:
        r = subprocess.run(
            cmd,
            capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": False, "refuse": "超时(>%d 秒)。文件页数太多或内容太复杂,"
                "可改用批处理方式分批转。" % timeout}
    except Exception as e:
        return {"ok": False, "refuse": "无法启动转换引擎: %s" % e}
    raw = (r.stdout or b"").decode("utf-8", "ignore")
    data = None
    i = raw.find("{")
    if i >= 0:
        try:
            data, _ = json.JSONDecoder().raw_decode(raw[i:])
        except Exception:
            data = None
    if isinstance(data, list):
        data = data[0] if data else None
    elif isinstance(data, dict) and "results" in data:
        data = data["results"][0] if data.get("results") else None
    if data is None:
        err = (r.stderr or b"").decode("utf-8", "ignore")[-200:]
        return {"ok": False, "refuse": "转换器无有效输出。%s" % (err or "")}
    return data


def build_report(res):
    """人话报告行(tkinter 版同款)。"""
    lines = []
    if res.get("ok"):
        lines.append("✔ 转换完成，输出：%s" % res.get("out"))
        lines.append("路线：%s    用时：%s 秒    相似度：%s" %
                     (res.get("route"), res.get("secs"),
                      res.get("similarity")))
    else:
        lines.append("✘ 未能转换：%s" % (res.get("refuse") or "未知原因"))
    for w in (res.get("warns") or []):
        lines.append("⚠ " + w)
    pol = res.get("polish") or {}
    for e in (pol.get("errors") or []):
        lines.append("⚠ 版面体检：" + e)
    for h in (res.get("hint") or []):
        lines.append("· " + h)
    return lines


def unique_out(path):
    """已存在则加时间戳, 不覆盖(后悔药原则)。"""
    if not os.path.exists(path):
        return path
    return "%s_%s%s" % (os.path.splitext(path)[0],
                        time.strftime("%H%M%S"),
                        os.path.splitext(path)[1])


def reserve_semantic_output(jid, job):
    """Reserve one whole sidecar namespace. Caller holds _lock.

    The assets directory is both a persistent reservation and the CLI's asset
    destination. Atomic mkdir prevents two host processes reserving one stem;
    keeping it after failures or DOCX moves prevents later jobs reusing the IR.
    """
    root = Path(OUT_DIR)
    root.mkdir(parents=True, exist_ok=True)
    stem = os.path.splitext(os.path.basename(job['name']))[0] or '输出'
    registered = set()
    for other in _jobs.values():
        for key in ('out', 'pending_out', 'semantic_path'):
            value = other.get(key)
            if not value:
                continue
            path = Path(value).resolve()
            registered.add(path)
            if key != 'semantic_path':
                registered.update(path.with_suffix(s) for s in ('.semantic.json', '.assets', '.progress.json'))
    index = 1
    while True:
        extra = '' if index == 1 else '_' + str(index)
        output = root / (stem + '_' + jid + extra + '.docx')
        artifacts = [output] + [output.with_suffix(s) for s in ('.semantic.json', '.assets', '.progress.json')]
        if any(os.path.lexists(path) or path.resolve() in registered for path in artifacts):
            index += 1
            continue
        try:
            output.with_suffix('.assets').mkdir()
        except FileExistsError:
            index += 1
            continue
        job['pending_out'] = str(output)
        job['semantic_path'] = str(output.with_suffix('.semantic.json'))
        return str(output)


def _worker():
    while True:
        jid = _q.get()
        if jid is None:
            return
        with _lock:
            job = _jobs.get(jid)
            if not job or job["state"] not in (STATE_WAIT,):
                continue
            job["state"] = STATE_RUN
            if job.get('pipeline') == 'semantic':
                try:
                    out = reserve_semantic_output(jid, job)
                except OSError as exc:
                    job['state'] = STATE_BAD
                    job['report'] = ['✘ 无法预留任务输出目录: ' + str(exc)]
                    continue
            else:
                stem = os.path.splitext(job["name"])[0] or "输出"
                out = unique_out(os.path.join(OUT_DIR, stem + ".docx"))
                job['pending_out'] = out
        if job.get('pipeline') == 'semantic':
            res = run_semantic_command([job['pdf'], '--out', out,
                '--engine', job.get('engine', 'paddle'), '--device', job.get('device', 'auto')])
        else:
            res = convert_pdf(job["pdf"], out, layout=job["layout"],
                              math=job.get("math") or "native")
        with _lock:
            job["out"] = out if res.get("ok") else ""
            job["route"] = str(res.get("route") or
                               ("扫描件" if res.get("warns") else ""))
            job["sim"] = res.get("similarity")
            job["secs"] = res.get("secs")
            job["report"] = build_report(res)
            if job.get('pipeline') == 'semantic':
                job['semantic_path'] = str(Path(out).with_suffix('.semantic.json'))
                job['quality'] = res.get('quality') or {}
                job['progress'] = {'stage': '完成' if res.get('ok') else '失败'}
            if res.get("ok"):
                warns = res.get("warns") or []
                polish = (res.get("polish") or {}).get("errors") or []
                job["state"] = STATE_WARN if (warns or polish) else STATE_OK
                gstate, gdetail = word_gate_check(out)   # Word 可开性徽章
                job["gate"] = gstate
                mark = {"ok": "✓ ", "fail": "⚠ ", "skip": "· "}.get(gstate, "· ")
                job["report"].append(mark + "Word 可开性：" + gdetail)
                if gstate == "fail":
                    job["state"] = STATE_WARN
            else:
                job["state"] = STATE_BAD
            try:  # 转完清上传副本(保留产物 docx)
                if job.get('pipeline') != 'semantic' and os.path.exists(job["pdf"]):
                    os.remove(job["pdf"])
            except OSError:
                pass


def ensure_worker():
    global _worker_started
    with _lock:
        if _worker_started:
            return
        _worker_started = True
    threading.Thread(target=_worker, daemon=True).start()


# ---------- 工具 ----------
_gate_dir = os.path.join(tempfile.gettempdir(), "pdf2docx_gate")


def word_gate_check(docx_path, timeout=60):
    """Word COM 只读开一次。返回 (state, detail), state∈ok/fail/skip。
    临时文件每次唯一名(固定名会被孤儿 WINWORD 锁死——旧事故)。"""
    if os.name != "nt":
        return "skip", "非 Windows 无 Word COM"
    os.makedirs(_gate_dir, exist_ok=True)
    ps = os.path.join(_gate_dir, "open.ps1")
    if not os.path.exists(ps):
        with open(ps, "w") as f:
            f.write('param([string]$p)\n'
                    '$ErrorActionPreference = "Stop"\n'
                    '$word = New-Object -ComObject Word.Application\n'
                    '$word.Visible = $false\n'
                    '$word.DisplayAlerts = 0\n'
                    'try {\n'
                    '  $d = $word.Documents.Open($p, $false, $true)\n'
                    '  Write-Output ("OK " + $d.ComputeStatistics(2))\n'
                    '  $d.Close($false)\n'
                    '} catch { Write-Output ("FAIL " + '
                    '$_.Exception.Message) }\n'
                    ' finally { $word.Quit() }\n')
    ap = os.path.join(_gate_dir, "gate_%d_%d.docx" %
                      (os.getpid(), int(time.time() * 1000) % 10 ** 9))
    try:
        shutil.copy(docx_path, ap)
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy",
                            "Bypass", "-File", ps, "-p", ap],
                           capture_output=True, timeout=timeout)
        out = (r.stdout or b"").decode("gbk", "ignore").strip()
    except Exception as e:
        return "skip", "Word 检测未能运行: %s" % e
    finally:
        try:
            os.remove(ap)
        except OSError:
            pass
    if out.startswith("OK"):
        parts = out.split()
        return "ok", "Word 打开正常(%s 页)" % (parts[1] if len(parts) > 1
                                              else "?")
    if "CLSID" in out or "COM" in out.upper():
        return "skip", "本机未检测到 Word, 已跳过"
    return "fail", "Word 报告无法打开该文件, 请反馈"


def _snapshot():
    _discover_semantic_jobs()
    with _lock:
        pend = [jid for jid, j in _jobs.items()
                if j["state"] in (STATE_WAIT, STATE_RUN)]
        return {
            "busy": bool(pend),
            "items": {jid: {"name": j["name"], "size": j["size"],
                            "state": j["state"], "route": j.get("route", ""),
                            "sim": j.get("sim"), "secs": j.get("secs"),
                            "gate": j.get("gate", ""),
                            "pipeline": j.get('pipeline', 'legacy'),
                            "quality": j.get('quality'),
                            "semantic_available": bool(j.get('semantic_path')),
                            "semantic_busy": bool(j.get('semantic_busy')),
                            "needs_reexport": bool(j.get('needs_reexport')),
                            "progress": _semantic_progress(j),
                            "out_name": (os.path.basename(j["out"])
                                         if j.get("out") else ""),
                            "report": j.get("report", [])}
                      for jid, j in _jobs.items()}}


def _parse_multipart(body, content_type):
    """(files, fields)。files=[(filename, bytes)], fields={name: str}。
    手写解析: email 模块对浏览器原生 UTF-8 文件名会拆成替换符(U+FFFD);
    这里按字节切分, 文件名 UTF-8 优先/GBK 兜底, 支持 RFC 5987 的 filename*="""
    m = re.search(r'boundary="?([^";,]+)"?', content_type)
    if not m:
        raise ValueError("missing boundary")
    delim = b"--" + m.group(1).encode("latin-1")
    files, fields = [], {}
    for chunk in body.split(delim):
        if chunk in (b"", b"--", b"--\r\n"):
            continue
        chunk = chunk.lstrip(b"\r\n")
        if not chunk:
            continue
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        cd = head.decode("latin-1", "ignore")
        fname = None
        m2 = re.search(r"filename\*=(?:utf-8|UTF-8)''([^;\r\n]+)", cd)
        if m2:                      # RFC 5987: 明确 UTF-8 百分号编码
            fname = unquote(m2.group(1))
        else:
            m3 = (re.search(r'filename="([^"]*)"', cd) or
                  re.search(r'filename=([^;\r\n]+)', cd))
            if m3:
                raw = m3.group(1).strip().strip('"')
                b = raw.encode("latin-1", "ignore")
                try:
                    fname = b.decode("utf-8")
                except UnicodeDecodeError:
                    fname = b.decode("gbk", "replace")
        if fname:
            fname = os.path.basename(
                fname.replace("\\", "/").replace('"', "")).strip()
            if fname:
                files.append((fname, data))
        else:
            nm = re.search(r'name="([^"]*)"', cd)
            if nm:
                fields[nm.group(1)] = data.decode("utf-8", "replace").strip()
    return files, fields


_STATIC_TYPES = {".html": "text/html; charset=utf-8",
                 ".css": "text/css; charset=utf-8",
                 ".js": "application/javascript; charset=utf-8",
                 ".woff2": "font/woff2"}


class _StrictHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = 0      # Windows 下防假绑到已占用端口


# ---------- PDF 合并/拆分 ----------
_downloads = {}                  # token -> 产物路径(合并/拆分结果)

_DL_TYPES = {".pdf": "application/pdf", ".zip": "application/zip",
             ".docx": "application/vnd.openxmlformats-officedocument"
                      ".wordprocessingml.document"}


def _reg_download(path):
    tok = uuid.uuid4().hex[:12]
    _downloads[tok] = path
    return tok


_RANGE_RE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+))?\s*$")


# ---------- 图片批量处理 ----------
_IMG_EXT_FMT = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG",
                ".webp": "WEBP", ".bmp": "BMP", ".tif": "TIFF",
                ".tiff": "TIFF"}
_FMT_EXT = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp",
            "BMP": ".bmp", "TIFF": ".tif"}
_LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS")


# ---------- PDF 水印 / 加密 ----------
_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",      # 微软雅黑(所有 Win10+ 都有)
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\simsun.ttc",
]


def _wm_font(size):
    for p in _FONT_CANDIDATES:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _watermark_png(text, angle, opacity, font_size, ratio, dpi2=2):
    """生成整页平铺水印透明图(W×H 按页面比例, dpi2 倍分辨率)。
    ratio = 页高/页宽。文字灰色 + 指定不透明度, 网格平铺, 整体旋转。"""
    W = 600 * dpi2
    H = int(W * ratio)
    tile = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(tile)
    font = _wm_font(font_size * dpi2)
    tw = d.textlength(text, font=font)
    th = font_size * dpi2
    step_x = max(int(tw + font_size * dpi2 * 4.0), 1)   # 间距放宽(视觉评估建议)
    step_y = max(int(th * 5.5), 1)
    # 交错平铺(奇数行右移半格), 视觉上更像 WPS 的水印
    for row, y in enumerate(range(-th, H + step_y, step_y)):
        off = step_x // 2 if row % 2 else 0
        for x in range(-int(tw) - off, W + step_x, step_x):
            d.text((x + off, y), text, font=font,
                   fill=(110, 110, 110, int(255 * opacity)))
    tile = tile.rotate(angle, expand=False,
                       resample=Image.Resampling.BICUBIC
                       if hasattr(Image, "Resampling") else 3)
    buf = io.BytesIO()
    tile.save(buf, "PNG")
    return buf.getvalue()


def _img_process_one(data, out_fmt, quality, max_side):
    """单张: EXIF 转正 → 可选缩到最长边 → 按格式保存。
    返回 (pil_format, bytes)；失败抛异常。"""
    im = Image.open(io.BytesIO(data))
    im.load()
    im = ImageOps.exif_transpose(im)      # 手机照片的旋转信息落到像素
    w, h = im.size
    if max_side and max(w, h) > max_side:
        s = max_side / float(max(w, h))
        im = im.resize((max(1, round(w * s)), max(1, round(h * s))),
                       _LANCZOS)
    kwargs = {}
    if out_fmt in ("JPEG", "WEBP"):
        kwargs["quality"] = quality
    if out_fmt == "JPEG":
        kwargs["optimize"] = True
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")        # RGBA/CMYK 存 JPG 必须先转
    if out_fmt in ("PNG", "WEBP"):
        kwargs["optimize"] = True
        if im.mode == "P":
            im = im.convert("RGBA")
    buf = io.BytesIO()
    im.save(buf, out_fmt, **kwargs)
    return buf.getvalue()


def _parse_ranges(text, max_page):
    """'1-3,5,8-10' -> [(s,e)] 1-based 闭区间; 校验用人话报错。"""
    if not text:
        raise ValueError("请填写页码范围，例如 1-3,5,8-10")
    out = []
    for part in text.replace("，", ",").split(","):
        m = _RANGE_RE.match(part)
        if not m:
            raise ValueError("看不懂「%s」这一段（示例: 1-3,5,8-10）"
                             % part.strip())
        s = int(m.group(1))
        e = int(m.group(2) or m.group(1))
        if s < 1 or e < s:
            raise ValueError("范围 %d-%d 不合法（起页 ≥1 且 ≤ 止页）" % (s, e))
        if e > max_page:
            raise ValueError("范围 %d-%d 超出页数（这份 PDF 共 %d 页）"
                             % (s, e, max_page))
        out.append((s, e))
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "pdf2word-webui/0.2"
    protocol_version = "HTTP/1.1"

    # ---- 基础 ----
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (
            time.strftime("%H:%M:%S"), fmt % args))

    def _check_host(self):
        if len(self.headers.get_all('Host', [])) != 1:
            self.close_connection = True
            self.send_error(403, 'Invalid Host')
            return False
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            self.send_error(403, "本服务仅限本机访问")
            return False
        return True

    def _send(self, code, body, ctype="application/json; charset=utf-8",
              headers=()):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    # ---- GET ----
    def do_GET(self):
        if not self._check_host():
            return
        raw_path, _, raw_query = self.path.partition("?")
        path = unquote(raw_path)
        query = parse_qs(raw_query, keep_blank_values=True)
        if path == "/api/status":
            ensure_worker()
            return self._json(_snapshot())
        if path == "/api/blind-queue":
            return self._api_blind_queue_list()
        if path == "/api/ai-review-drafts":
            return self._api_ai_review_drafts()
        if path.startswith("/api/blind-queue/page/"):
            review_id = path[len("/api/blind-queue/page/"):].strip("/")
            return self._api_blind_queue_asset(review_id, "page")
        if path.startswith("/api/blind-queue/crop/"):
            review_id = path[len("/api/blind-queue/crop/"):].strip("/")
            return self._api_blind_queue_asset(review_id, "crop")
        if path.startswith("/api/blind-queue/context/"):
            review_id = path[len("/api/blind-queue/context/"):].strip("/")
            return self._api_blind_queue_asset(review_id, "context")
        if path.startswith('/api/workbench-page/'):
            parts = path[len('/api/workbench-page/'):].split('/')
            if len(parts) != 2:
                return self._json({'error': '路径不合法'}, 400)
            return self._api_workbench_page(*parts)
        if path.startswith('/api/workbench/'):
            parts = path[len('/api/workbench/'):].split('/')
            if len(parts) == 1:
                return self._api_workbench(parts[0], query)
            if len(parts) == 3 and parts[1] == 'page':
                return self._api_workbench_page_review(parts[0], parts[2])
            if len(parts) == 3 and parts[1] == 'export':
                return self._api_workbench_export(parts[0], parts[2])
            return self._json({'error': '路径不合法'}, 400)
        if path.startswith('/api/formulas/'):
            return self._api_formulas(path[len('/api/formulas/'):])
        if path.startswith('/api/formula-crop/'):
            parts = path[len('/api/formula-crop/'):].split('/')
            if len(parts) != 2:
                return self._json({'error': '路径不合法'}, 400)
            return self._api_formula_crop(*parts)
        if path == "/api/config":
            return self._json({"out_dir": OUT_DIR})
        if path.startswith("/api/download/"):
            jid = path.split("/api/download/", 1)[1].strip("/")
            with _lock:
                job = _jobs.get(jid)
                out = job.get("out") if job else None
            if not out or not os.path.exists(out):
                return self.send_error(404, "产物不存在或已被移动")
            data = open(out, "rb").read()
            fname = os.path.basename(out)
            return self._send(
                200, data, "application/vnd.openxmlformats-officedocument"
                ".wordprocessingml.document",
                [("Content-Disposition",
                  "attachment; filename*=UTF-8''%s" %
                  urllib_quote(fname))])
        if path.startswith("/api/file/"):
            tok = path.split("/api/file/", 1)[1].strip("/")
            fp = _downloads.get(tok)
            if not fp or not os.path.exists(fp):
                return self.send_error(404, "产物不存在或已被移动")
            ext = os.path.splitext(fp)[1].lower()
            with open(fp, "rb") as f:
                data = f.read()
            return self._send(
                200, data, _DL_TYPES.get(ext, "application/octet-stream"),
                [("Content-Disposition",
                  "attachment; filename*=UTF-8''%s" %
                  urllib_quote(os.path.basename(fp)))])
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        # 静态文件
        name = "index.html" if path == "/" else path.lstrip("/")
        fp = os.path.normpath(os.path.join(STATIC_DIR, name))
        if (not _owned_path(fp, STATIC_DIR) or
                os.path.splitext(fp)[1] not in _STATIC_TYPES or
                not os.path.isfile(fp)):
            return self.send_error(404)
        with open(fp, "rb") as f:
            data = f.read()
        if name.endswith('.html') and b'name="csrf-token"' not in data:
            data = data.replace(b'<head>', b'<head><meta name="csrf-token" content="' + CSRF_TOKEN.encode('ascii') + b'">', 1)
        self._send(200, data, _STATIC_TYPES[os.path.splitext(fp)[1]])

    # ---- POST ----
    def do_POST(self):
        if not self._check_host():
            return
        token_headers = self.headers.get_all('X-CSRF-Token', [])
        if (len(token_headers) != 1 or not token_headers[0].isascii()
                or not secrets.compare_digest(token_headers[0], CSRF_TOKEN)):
            self.close_connection = True
            return self.send_error(403, 'Invalid CSRF token')
        origin = self.headers.get('Origin')
        fetch_site = self.headers.get('Sec-Fetch-Site')
        host = self.headers.get('Host') or ''
        if any(len(self.headers.get_all(name, [])) > 1 for name in ('Origin', 'Sec-Fetch-Site')) or (
                origin is not None and origin.lower() != ('http://' + host).lower()) or (
                fetch_site is not None and fetch_site.lower() not in ('same-origin', 'none')):
            self.close_connection = True
            return self.send_error(403, 'Cross-origin request rejected')
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n > MAX_UPLOAD:
            return self._json({"error": "文件太大(上限 300MB)"}, 413)
        body = self.rfile.read(n) if n else b""
        path = unquote(self.path.split("?", 1)[0])
        if path == "/api/upload":
            return self._api_upload(body)
        if path == "/api/pdf/merge":
            return self._api_pdf_merge(body)
        if path == "/api/pdf/split":
            return self._api_pdf_split(body)
        if path == "/api/img/process":
            return self._api_img_process(body)
        if path == "/api/pdf/watermark":
            return self._api_pdf_watermark(body)
        if path == "/api/pdf/encrypt":
            return self._api_pdf_encrypt(body)
        if path == "/api/pdf/decrypt":
            return self._api_pdf_decrypt(body)
        if path == "/api/pdf/compress":
            return self._api_pdf_compress(body)
        if path == "/api/pdf/toimg":
            return self._api_pdf_toimg(body)
        if path == "/api/convert":
            return self._api_convert(body)
        if path.startswith("/api/blind-queue/"):
            parts = path[len("/api/blind-queue/"):].split("/")
            if len(parts) == 2 and parts[1] == "review":
                return self._api_blind_queue_review(parts[0], body)
            return self._json({"error": "路径不合法"}, 400)
        if path == "/api/ai-review-drafts/save":
            return self._api_ai_review_draft_write(body, "save")
        if path == "/api/ai-review-drafts/confirm":
            return self._api_ai_review_draft_write(body, "confirm")
        if path == "/api/ai-review-drafts/unable":
            return self._api_ai_review_draft_write(body, "unable")
        if path == "/api/ai-review-drafts/quarantine":
            return self._api_ai_review_draft_write(body, "quarantine")
        if path.startswith('/api/workbench/'):
            parts = path[len('/api/workbench/'):].split('/')
            if len(parts) == 2 and parts[1] == 'review':
                return self._api_workbench_review(parts[0], body)
            if len(parts) == 2 and parts[1] == 'undo':
                return self._api_workbench_undo(parts[0], body)
            if len(parts) == 4 and parts[1] == 'page' and parts[3] == 'review':
                return self._api_workbench_page_submit(parts[0], body, parts[2])
            if len(parts) == 2 and parts[1] == 'export-word':
                return self._api_workbench_export_word(parts[0], body)
            return self._json({'error': '路径不合法'}, 400)
        if path.startswith('/api/formulas/'):
            return self._api_semantic_update(path[len('/api/formulas/'):], body, False)
        if path.startswith('/api/reexport/'):
            return self._api_semantic_update(path[len('/api/reexport/'):], body, True)
        if path == "/api/reveal":
            return self._api_reveal(body)
        if path == "/api/clear":
            return self._api_clear(body)
        self.send_error(404)

    def _blind_queue_error(self, exc):
        if isinstance(exc, blind_queue.QueueNotFoundError):
            code = 404
        elif isinstance(exc, blind_queue.QueueConflictError):
            code = 409
        elif isinstance(exc, (ValueError, TypeError)):
            code = 400
        else:
            sys.stderr.write("[blind-queue] %r\n" % (exc,))
            return self._json({"error": "读取或保存盲审材料失败"}, 500)
        return self._json({"error": str(exc)}, code)

    def _api_blind_queue_list(self):
        try:
            return self._json(_get_blind_store().list())
        except Exception as exc:
            return self._blind_queue_error(exc)

    def _api_blind_queue_asset(self, review_id, kind):
        if not blind_queue.REVIEW_ID.fullmatch(review_id or ""):
            return self._json({"error": "匿名编号不合法"}, 400)
        try:
            store = _get_blind_store()
            if kind == "page":
                data = store.page_png(review_id)
            elif kind == "context":
                data = store.context_png(review_id)
            else:
                data = store.crop_png(review_id)
        except Exception as exc:
            return self._blind_queue_error(exc)
        return self._send(200, data, "image/png")

    def _api_blind_queue_review(self, review_id, body):
        if not blind_queue.REVIEW_ID.fullmatch(review_id or ""):
            return self._json({"error": "匿名编号不合法"}, 400)
        try:
            request = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, ValueError):
            return self._json({"error": "审核请求不是合法 JSON"}, 400)
        try:
            return self._json(_get_blind_store().save(review_id, request))
        except Exception as exc:
            return self._blind_queue_error(exc)

    def _api_ai_review_drafts(self):
        try:
            return self._json(_get_blind_draft_store().list())
        except Exception as exc:
            return self._blind_queue_error(exc)

    def _api_ai_review_draft_write(self, body, action):
        try:
            request = json.loads(body.decode("utf-8") or "{}")
            if not isinstance(request, dict):
                raise ValueError("请求格式不正确")
            store = _get_blind_draft_store()
            if action == "quarantine":
                result = store.quarantine_unconfirmed(request.get("reason", ""), request.get("expected_revision"))
                return self._json(result)
            review_id = request.get("review_id")
            if not blind_queue.REVIEW_ID.fullmatch(review_id or ""):
                raise ValueError("匿名编号不合法")
            if action == "save":
                result = store.save_draft(review_id, request, request.get("expected_revision"))
            elif action == "confirm":
                result = store.confirm(review_id, request, request.get("expected_revision"))
            else:
                result = store.unable(review_id, request, request.get("expected_revision"))
            return self._json(result)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._json({"error": "辅助复核请求不是合法 JSON"}, 400)
        except Exception as exc:
            return self._blind_queue_error(exc)

    def _api_upload(self, body):
        ctype = self.headers.get("Content-Type") or ""
        if "multipart/form-data" not in ctype:
            return self._json({"error": "表单格式不对"}, 400)
        try:
            parts, _fields = _parse_multipart(body, ctype)
        except Exception as e:
            return self._json({"error": "解析上传失败: %s" % e}, 400)
        os.makedirs(UPLOAD_ROOT, exist_ok=True)
        os.makedirs(OUT_DIR, exist_ok=True)
        files = []
        for fn, data in parts:
            if not fn.lower().endswith(".pdf") or fn.startswith("~$"):
                continue
            jid = uuid.uuid4().hex[:12]
            fp = os.path.join(UPLOAD_ROOT, jid + ".pdf")
            with open(fp, "wb") as f:
                f.write(data)
            with _lock:
                _jobs[jid] = {"name": fn, "size": len(data), "pdf": fp,
                              "out": "", "state": STATE_WAIT, "layout":
                              "auto", "route": "", "sim": None, "secs":
                              None, "report": []}
                _order.append(jid)
            files.append({"id": jid, "name": fn, "size": len(data)})
        self._json({"files": files})

    def _read_json(self, body):
        try:
            data = json.loads(body.decode("utf-8") or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _semantic_job(self, jid):
        if not re.fullmatch(r'[a-f0-9]{12}', jid):
            raise ValueError('任务 ID 不合法')
        job = _jobs.get(jid)
        if not job or job.get('pipeline') != 'semantic':
            raise FileNotFoundError('没有此高质量重建任务')
        return job

    def _api_formulas(self, jid):
        try:
            with _lock:
                job = self._semantic_job(jid)
                if job.get('state') == STATE_RUN or job.get('semantic_busy'):
                    return self._json({'error': '任务正在处理，请稍后'}, 409)
                document = _semantic_document(job)
                formulas = []
                for f in document['formulas']:
                    # Deliberate projection: never expose source/crop filesystem paths.
                    item = {k: f.get(k) for k in ('id', 'page', 'bbox', 'inline', 'latex', 'status', 'reviewed')}
                    item['candidates'] = [{'engine': c.get('engine', ''), 'latex': c.get('latex', '')}
                        for c in f.get('candidates', []) if isinstance(c, dict)]
                    item['crop_url'] = ('/api/formula-crop/%s/%s' % (jid, urllib_quote(str(f.get('id')), safe=''))
                        if _formula_crop(job, f) else None)
                    formulas.append(item)
                return self._json({'formulas': formulas, 'quality': job.get('quality') or document.get('quality', {}),
                    'needs_reexport': bool(job.get('needs_reexport'))})
        except FileNotFoundError:
            return self._json({'error': '任务或语义文件不存在'}, 404)
        except (ValueError, TypeError, OSError):
            return self._json({'error': '任务语义文件路径或格式不合法'}, 400)

    def _api_formula_crop(self, jid, formula_id):
        try:
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', formula_id):
                raise ValueError('公式 ID 不合法')
            with _lock:
                job = self._semantic_job(jid)
                document = _semantic_document(job)
                formula = next((f for f in document['formulas'] if f.get('id') == formula_id), {})
                path = _formula_crop(job, formula)
            if not path:
                raise FileNotFoundError()
            return self._send(200, path.read_bytes(), 'image/' + {'.jpg': 'jpeg', '.jpeg': 'jpeg'}.get(path.suffix.lower(), path.suffix[1:]))
        except FileNotFoundError:
            return self._json({'error': '原图不存在或不属于该任务'}, 404)
        except (ValueError, TypeError, OSError):
            return self._json({'error': '任务或公式 ID 不合法'}, 400)

    def _workbench_job(self, jid):
        job = self._semantic_job(jid)
        if job.get('state') in (STATE_WAIT, STATE_RUN) or job.get('semantic_busy'):
            raise RuntimeError('任务正在处理，请稍后')
        return job

    def _workbench_state(self, job):
        return workbench.load(job['semantic_path'])

    def _workbench_projection(self, state, jid, query=None):
        query = query or {}
        status = (query.get('status') or [''])[0]
        kind = (query.get('kind') or [''])[0]
        mismatch = (query.get('mismatch') or [''])[0] == '1'
        low = (query.get('low_confidence') or [''])[0] == '1'
        records = []
        for record in state['records']:
            record = dict(record)
            candidates = [c for c in state['datasets']['model_candidates']['records']
                          if c.get('formula_id') == record['formula_id']]
            record['primary_latex'] = candidates[0].get('primary_latex', '') if candidates else ''
            record['candidate_mismatch'] = bool(
                record.get('secondary_latex') and
                record['primary_latex'] != record.get('secondary_latex'))
            record['low_confidence'] = (
                isinstance(record.get('confidence'), (int, float)) and
                record['confidence'] < .8)
            record['crop_url'] = '/api/formula-crop/%s/%s' % (
                jid, urllib_quote(str(record['formula_id']), safe=''))
            if status and record.get('review_status') != status:
                continue
            if kind == 'inline' and not record.get('inline'):
                continue
            if kind == 'display' and record.get('inline'):
                continue
            if kind == 'complex' and not (
                    'frac' in record.get('original_latex', '') or
                    'sqrt' in record.get('original_latex', '') or
                    'begin' in record.get('original_latex', '') or
                    'int' in record.get('original_latex', '')):
                continue
            if mismatch and not record['candidate_mismatch']:
                continue
            if low and not record['low_confidence']:
                continue
            records.append(record)
        pages = state['pages']
        page_reviews = state['page_reviews']
        result = {
            'schema_version': 1,
            'revision': state['revision'],
            'document_id': state['document_id'],
            'source_sha256': state['source_sha256'],
            'pages': pages,
            'records': records,
            'progress': workbench.progress(state),
            'exports': state['exports'],
            'page_reviews': page_reviews,
            'data_classes': {
                'official_truth': state['datasets']['official_truth']['data_class'],
                'model_candidates': state['datasets']['model_candidates']['data_class'],
                'current_converter_human_validation':
                    state['datasets']['current_converter_human_validation']['data_class'],
            },
        }
        return result

    def _api_workbench(self, jid, query=None):
        try:
            with _lock:
                job = self._workbench_job(jid)
                state = self._workbench_state(job)
            return self._json(self._workbench_projection(state, jid, query))
        except FileNotFoundError:
            return self._json({'error': '任务或语义文件不存在'}, 404)
        except RuntimeError as exc:
            return self._json({'error': str(exc)}, 409)
        except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
            return self._json({'error': str(exc)}, 400)

    def _api_workbench_page(self, jid, page):
        try:
            page = int(page)
            with _lock:
                job = self._workbench_job(jid)
                source = _semantic_source_pdf(job)
                with fitz.open(source) as pdf:
                    if page < 0 or page >= len(pdf):
                        raise ValueError('页码超出 PDF 范围')
                    pix = pdf[page].get_pixmap(matrix=fitz.Matrix(1.6, 1.6), alpha=False)
                    image = pix.tobytes('png')
            return self._send(200, image, 'image/png')
        except FileNotFoundError:
            return self._json({'error': '任务或原始 PDF 不存在'}, 404)
        except RuntimeError as exc:
            return self._json({'error': str(exc)}, 409)
        except (ValueError, TypeError, OSError, fitz.FileDataError) as exc:
            return self._json({'error': str(exc)}, 400)

    def _api_workbench_page_review(self, jid, page):
        try:
            with _lock:
                job = self._workbench_job(jid)
                state = self._workbench_state(job)
            if page is None:
                return self._json({'revision': state['revision']})
            value = workbench.page_review(job['semantic_path'], int(page))
            with _lock:
                source = _semantic_source_pdf(job)
                with fitz.open(source) as pdf:
                    rect = pdf[int(page)].rect
            value['page_width'] = rect.width
            value['page_height'] = rect.height
            return self._json(value)
        except FileNotFoundError:
            return self._json({'error': '任务或语义文件不存在'}, 404)
        except RuntimeError as exc:
            return self._json({'error': str(exc)}, 409)
        except (ValueError, TypeError, OSError) as exc:
            return self._json({'error': str(exc)}, 400)

    def _api_workbench_review(self, jid, body):
        if len(body) > 100000:
            return self._json({'error': '请求过长'}, 413)
        req = self._read_json(body)
        try:
            with _lock:
                job = self._workbench_job(jid)
            state = workbench.review_formula(job['semantic_path'], req)
            with _lock:
                job['quality'] = json.loads(Path(job['semantic_path']).read_text(encoding='utf-8')).get('quality')
                job['needs_reexport'] = state['exports']['stale']
            return self._json(self._workbench_projection(state, jid))
        except FileNotFoundError:
            return self._json({'error': '任务或语义文件不存在'}, 404)
        except RuntimeError as exc:
            return self._json({'error': str(exc)}, 409)
        except workbench.ConflictError as exc:
            return self._json({'error': str(exc), 'code': 'revision_conflict'}, 409)
        except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
            return self._json({'error': str(exc)}, 400)

    def _api_workbench_undo(self, jid, body):
        req = self._read_json(body)
        try:
            with _lock:
                job = self._workbench_job(jid)
            state = workbench.undo_formula(
                job['semantic_path'], req.get('formula_id'), req.get('reviewer'),
                req.get('expected_revision'))
            with _lock:
                job['needs_reexport'] = state['exports']['stale']
            return self._json(self._workbench_projection(state, jid))
        except FileNotFoundError:
            return self._json({'error': '任务或语义文件不存在'}, 404)
        except RuntimeError as exc:
            return self._json({'error': str(exc)}, 409)
        except workbench.ConflictError as exc:
            return self._json({'error': str(exc), 'code': 'revision_conflict'}, 409)
        except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
            return self._json({'error': str(exc)}, 400)

    def _api_workbench_page_submit(self, jid, body, page):
        req = self._read_json(body)
        try:
            with _lock:
                job = self._workbench_job(jid)
            page = int(page)
            if isinstance(page, bool) or not isinstance(page, int):
                raise ValueError('页码不合法')
            state = workbench.review_page(job['semantic_path'], page, req)
            return self._json({
                'revision': state['revision'],
                'page': workbench.page_review(job['semantic_path'], page),
            })
        except FileNotFoundError:
            return self._json({'error': '任务或语义文件不存在'}, 404)
        except RuntimeError as exc:
            return self._json({'error': str(exc)}, 409)
        except workbench.ConflictError as exc:
            return self._json({'error': str(exc), 'code': 'revision_conflict'}, 409)
        except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
            return self._json({'error': str(exc)}, 400)

    def _api_workbench_export(self, jid, kind):
        exporters = {
            'json': workbench.export_json,
            'csv': workbench.export_csv,
            'progress': workbench.export_progress,
            'errors': workbench.export_errors,
            'corrections': workbench.export_corrections,
        }
        if kind not in exporters:
            return self._json({'error': '导出类型不合法'}, 400)
        try:
            with _lock:
                job = self._workbench_job(jid)
                state = self._workbench_state(job)
            value = exporters[kind](state)
            if kind == 'csv':
                body = value.encode('utf-8')
                return self._send(200, body, 'text/csv; charset=utf-8',
                    [('Content-Disposition', "attachment; filename*=UTF-8''review-%s.csv" % jid)])
            body = json.dumps(value, ensure_ascii=False, indent=2).encode('utf-8')
            return self._send(200, body, 'application/json; charset=utf-8',
                [('Content-Disposition', "attachment; filename*=UTF-8''review-%s-%s.json" % (jid, kind))])
        except FileNotFoundError:
            return self._json({'error': '任务或语义文件不存在'}, 404)
        except RuntimeError as exc:
            return self._json({'error': str(exc)}, 409)
        except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
            return self._json({'error': str(exc)}, 400)

    def _api_workbench_export_word(self, jid, body):
        actual = 0
        try:
            with _lock:
                job = self._workbench_job(jid)
                state = self._workbench_state(job)
                args = ['--review', job['semantic_path'], '--reexport']
                job['semantic_busy'] = True
            try:
                result = run_semantic_command(args)
                with _lock:
                    if result.get('ok'):
                        document = _semantic_document(job)
                        actual = int((result.get('audit') or {}).get('omath') or 0)
                        if result.get('out') and os.path.isfile(result['out']) and zipfile.is_zipfile(result['out']):
                            job['out'] = result['out']
                            with zipfile.ZipFile(job['out']) as archive:
                                xml = archive.read('word/document.xml')
                                actual = xml.count(b'<m:oMath')
                        expected = int(((document.get('export') or {}).get('emitted_omml') or 0))
                        if actual != expected:
                            result = {
                                'ok': False,
                                'refuse': '重新导出的实际 OMML 数量与 IR 记录不一致',
                            }
                        else:
                            state = workbench.mark_exported(
                                job['semantic_path'],
                                expected_revision=state['revision'],
                                omath=actual,
                                out_name=os.path.basename(job['out']),
                            )
                            job['quality'] = document.get('quality') or {}
                            job['needs_reexport'] = False
                            job['report'] = build_report(result)
                            job['state'] = STATE_WARN if result.get('warns') else STATE_OK
                            job['workbench_export'] = {
                                'out_name': os.path.basename(job['out']),
                                'omath': actual,
                                'verified': True,
                            }
                    else:
                        job['report'].append('⚠ ' + str(result.get('refuse') or '重新导出失败'))
                payload = {
                    'ok': bool(result.get('ok')),
                    'error': result.get('refuse') if not result.get('ok') else None,
                    'out_name': os.path.basename(job.get('out') or ''),
                    'omath': actual,
                    'verified': bool(result.get('ok')),
                    'download_url': '/api/download/%s' % jid if result.get('ok') else None,
                }
                if result.get('ok'):
                    payload['revision'] = state['revision']
                    payload['exports'] = state['exports']
                return self._json(payload, 200 if result.get('ok') else 422)
            finally:
                with _lock:
                    job['semantic_busy'] = False
        except FileNotFoundError:
            return self._json({'error': '任务或语义文件不存在'}, 404)
        except RuntimeError as exc:
            return self._json({'error': str(exc)}, 409)
        except (ValueError, TypeError, OSError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
            return self._json({'error': str(exc)}, 400)

    def _api_semantic_update(self, jid, body, reexport):
        if len(body) > 100000:
            return self._json({'error': '请求过长'}, 413)
        req = self._read_json(body)
        try:
            with _lock:
                job = self._semantic_job(jid)
                if job.get('state') in (STATE_WAIT, STATE_RUN) or job.get('semantic_busy'):
                    return self._json({'error': '任务正在处理，请稍后'}, 409)
                document = _semantic_document(job)
                args = ['--review', job['semantic_path']]
                if reexport:
                    args.append('--reexport')
                else:
                    fid, latex, keep = req.get('formula_id'), req.get('latex'), req.get('keep_image', False)
                    if not isinstance(keep, bool) or not isinstance(fid, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', fid):
                        raise ValueError('公式 ID 或 keep_image 不合法')
                    if len([f for f in document['formulas'] if f.get('id') == fid]) != 1:
                        raise ValueError('公式 ID 不存在')
                    if not keep and (not isinstance(latex, str) or not latex.strip() or len(latex) > 20000):
                        raise ValueError('LaTeX 不能为空且最多 20000 字符')
                    args += ['--formula-id', fid]
                    args += ['--keep-image'] if keep else ['--latex=' + latex]
                job['semantic_busy'] = True
            try:
                result = run_semantic_command(args)
                with _lock:
                    if result.get('ok'):
                        job['quality'] = result.get('quality') or job.get('quality', {})
                        job['needs_reexport'] = not reexport
                        if reexport:
                            job['report'] = build_report(result)
                            job['state'] = STATE_WARN if result.get('warns') else STATE_OK
                    else:
                        job['report'].append('⚠ ' + str(result.get('refuse') or '复核操作失败'))
                return self._json({'ok': bool(result.get('ok')), 'quality': job.get('quality'),
                    'needs_reexport': bool(job.get('needs_reexport')),
                    'error': result.get('refuse') if not result.get('ok') else None}, 200 if result.get('ok') else 422)
            finally:
                with _lock:
                    job['semantic_busy'] = False
        except FileNotFoundError:
            return self._json({'error': '任务或语义文件不存在'}, 404)
        except (ValueError, TypeError, OSError) as exc:
            return self._json({'error': str(exc)}, 400)

    # ---- PDF 合并 / 拆分 ----
    def _pdf_parts(self, body):
        ctype = self.headers.get("Content-Type") or ""
        if "multipart/form-data" not in ctype:
            raise ValueError("表单格式不对")
        files, fields = _parse_multipart(body, ctype)
        pdfs = [(fn, data) for fn, data in files
                if fn.lower().endswith(".pdf") and not fn.startswith("~$")]
        return pdfs, fields

    def _api_pdf_merge(self, body):
        try:
            pdfs, _fields = self._pdf_parts(body)
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        except Exception as e:
            return self._json({"error": "解析上传失败: %s" % e}, 400)
        if len(pdfs) < 2:
            return self._json({"error": "合并至少需要 2 个 PDF"}, 400)
        try:
            doc = fitz.open()
            total = 0
            for fn, data in pdfs:
                with fitz.open(stream=data, filetype="pdf") as src:
                    total += src.page_count
                    doc.insert_pdf(src)
            out = unique_out(os.path.join(
                OUT_DIR, "合并_%s.pdf" % time.strftime("%m%d_%H%M%S")))
            doc.save(out)
            doc.close()
        except Exception as e:
            return self._json({"error": "合并失败: %s" % e}, 500)
        self._json({"ok": True, "name": os.path.basename(out),
                    "pages": total, "files": [{"name": os.path.basename(out),
                                               "token": _reg_download(out)}]})

    def _api_pdf_split(self, body):
        try:
            pdfs, fields = self._pdf_parts(body)
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        except Exception as e:
            return self._json({"error": "解析上传失败: %s" % e}, 400)
        if not pdfs:
            return self._json({"error": "请上传一个 PDF"}, 400)
        fn, data = pdfs[0]
        try:
            src = fitz.open(stream=data, filetype="pdf")
        except Exception as e:
            return self._json({"error": "打不开这个 PDF: %s" % e}, 400)
        try:
            ranges = _parse_ranges((fields.get("ranges") or ""),
                                   src.page_count)
        except ValueError as e:
            src.close()
            return self._json({"error": str(e)}, 400)
        stem = os.path.splitext(fn)[0] or "拆分"
        outs = []
        try:
            for s, e in ranges:
                d = fitz.open()
                d.insert_pdf(src, from_page=s - 1, to_page=e - 1)
                p = unique_out(os.path.join(OUT_DIR, "%s_%d-%d.pdf"
                                            % (stem, s, e)))
                d.save(p)
                d.close()
                outs.append(p)
        except Exception as e:
            src.close()
            return self._json({"error": "拆分失败: %s" % e}, 500)
        src.close()
        if len(outs) == 1:
            self._json({"ok": True, "files": [
                {"name": os.path.basename(outs[0]),
                 "token": _reg_download(outs[0])}]})
            return
        zpath = unique_out(os.path.join(
            OUT_DIR, "%s_拆分_%s.zip" % (stem, time.strftime("%H%M%S"))))
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for p in outs:
                z.write(p, os.path.basename(p))
        for p in outs:
            try:
                os.remove(p)
            except OSError:
                pass
        self._json({"ok": True, "files": [
            {"name": os.path.basename(zpath),
             "token": _reg_download(zpath)}]})

    def _api_img_process(self, body):
        ctype = self.headers.get("Content-Type") or ""
        try:
            files, fields = _parse_multipart(body, ctype)
        except Exception as e:
            return self._json({"error": "解析上传失败: %s" % e}, 400)
        fmt = (fields.get("format") or "keep").lower()
        if fmt not in ("keep", "jpeg", "jpg", "png", "webp"):
            return self._json({"error": "输出格式不认识: %s" % fmt}, 400)
        if fmt == "jpg":
            fmt = "jpeg"
        try:
            quality = int(fields.get("quality") or 80)
            max_side = int(fields.get("max_side") or 0)
        except ValueError:
            return self._json({"error": "质量/最长边要填数字"}, 400)
        quality = min(95, max(1, quality))
        max_side = min(20000, max(0, max_side))
        imgs = [(fn, data) for fn, data in files
                if os.path.splitext(fn)[1].lower() in _IMG_EXT_FMT]
        if not imgs:
            return self._json(
                {"error": "请添加图片（支持 JPG/PNG/WebP/BMP/TIFF）"}, 400)
        outs, fails = [], []
        in_bytes = out_bytes = 0
        for fn, data in imgs:
            ext = os.path.splitext(fn)[1].lower()
            out_fmt = (_IMG_EXT_FMT[ext].upper() if fmt == "keep"
                       else fmt.upper())
            try:
                blob = _img_process_one(data, out_fmt, quality, max_side)
            except Exception as e:
                fails.append("%s: %s" % (fn, e))
                continue
            stem = os.path.splitext(fn)[0] or "图片"
            p = unique_out(os.path.join(OUT_DIR, stem +
                                        _FMT_EXT[out_fmt]))
            with open(p, "wb") as f:
                f.write(blob)
            outs.append(p)
            in_bytes += len(data)
            out_bytes += len(blob)
        if not outs:
            return self._json({"error": "一张都没处理成功。" +
                               ("；".join(fails[:3]))}, 500)
        files_out = [{"name": os.path.basename(p),
                      "token": _reg_download(p)} for p in outs]
        saved = max(0, round((1 - out_bytes / float(in_bytes or 1)) * 100))
        zip_token = ""
        if len(outs) > 1:
            zpath = unique_out(os.path.join(
                OUT_DIR, "图片_%d张_%s.zip" %
                (len(outs), time.strftime("%H%M%S"))))
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
                for p in outs:
                    z.write(p, os.path.basename(p))
            zip_token = _reg_download(zpath)
        self._json({"ok": True, "files": files_out, "n": len(outs),
                    "in_bytes": in_bytes, "out_bytes": out_bytes,
                    "saved_pct": saved, "zip_token": zip_token,
                    "fails": fails})

    # ---- PDF 水印 / 加密 / 解密 ----
    def _wm_params(self, fields):
        text = (fields.get("text") or "").strip()
        if not text:
            raise ValueError("请填写水印文字")
        if len(text) > 40:
            raise ValueError("水印文字太长(最多 40 字)")
        try:
            opacity = int(float(fields.get("opacity") or 15))
            angle = int(float(fields.get("angle") or 45))
            font_size = int(float(fields.get("size") or 36))
        except ValueError:
            raise ValueError("透明度/角度/字号要填数字")
        opacity = min(50, max(3, opacity))
        angle = min(89, max(-89, angle))
        font_size = min(120, max(10, font_size))
        return text, opacity, angle, font_size

    def _api_pdf_watermark(self, body):
        try:
            files, fields = _parse_multipart(
                body, self.headers.get("Content-Type") or "")
        except Exception as e:
            return self._json({"error": "解析上传失败: %s" % e}, 400)
        try:
            text, opacity, angle, font_size = self._wm_params(fields)
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        pdfs = [(fn, data) for fn, data in files
                if fn.lower().endswith(".pdf")]
        if not pdfs:
            return self._json({"error": "请添加 PDF"}, 400)
        outs, fails = [], []
        for fn, data in pdfs:
            try:
                doc = fitz.open(stream=data, filetype="pdf")
                if doc.needs_pass:
                    raise ValueError("这份 PDF 加密了，先去「解密」")
                stamps = {}
                for page in doc:
                    r = page.rect
                    ratio = r.height / float(r.width or 1)
                    key = round(ratio, 2)
                    if key not in stamps:
                        stamps[key] = _watermark_png(
                            text, angle, opacity / 100.0, font_size, key)
                    page.insert_image(r, stream=stamps[key], overlay=True)
                stem = os.path.splitext(fn)[0] or "水印"
                p = unique_out(os.path.join(OUT_DIR, stem + "_水印.pdf"))
                doc.save(p)
                doc.close()
                outs.append(p)
            except ValueError as e:
                fails.append("%s: %s" % (fn, e))
            except Exception as e:
                fails.append("%s: %s" % (fn, e))
        if not outs:
            return self._json({"error": "都没盖上。" +
                               ("；".join(fails[:3]))}, 500)
        self._json({"ok": True, "n": len(outs),
                    "files": [{"name": os.path.basename(p),
                               "token": _reg_download(p)} for p in outs],
                    "fails": fails})

    def _api_pdf_encrypt(self, body):
        try:
            files, fields = _parse_multipart(
                body, self.headers.get("Content-Type") or "")
        except Exception as e:
            return self._json({"error": "解析上传失败: %s" % e}, 400)
        user_pw = (fields.get("user_pw") or "").strip()
        owner_pw = (fields.get("owner_pw") or "").strip()
        if not user_pw:
            return self._json({"error": "请填写打开密码"}, 400)
        pdfs = [(fn, data) for fn, data in files
                if fn.lower().endswith(".pdf")]
        if not pdfs:
            return self._json({"error": "请添加 PDF"}, 400)
        outs, fails = [], []
        for fn, data in pdfs:
            try:
                doc = fitz.open(stream=data, filetype="pdf")
                if doc.needs_pass:
                    raise ValueError("这份 PDF 已加密")
                stem = os.path.splitext(fn)[0] or "加密"
                p = unique_out(os.path.join(OUT_DIR, stem + "_加密.pdf"))
                doc.save(p, encryption=fitz.PDF_ENCRYPT_AES_256,
                         user_pw=user_pw,
                         owner_pw=owner_pw or user_pw)
                doc.close()
                outs.append(p)
            except Exception as e:
                fails.append("%s: %s" % (fn, e))
        if not outs:
            return self._json({"error": "都没加密成功。" +
                               ("；".join(fails[:3]))}, 500)
        self._json({"ok": True, "n": len(outs),
                    "files": [{"name": os.path.basename(p),
                               "token": _reg_download(p)} for p in outs],
                    "fails": fails})

    def _api_pdf_decrypt(self, body):
        try:
            files, fields = _parse_multipart(
                body, self.headers.get("Content-Type") or "")
        except Exception as e:
            return self._json({"error": "解析上传失败: %s" % e}, 400)
        pw = (fields.get("pw") or "").strip()
        pdfs = [(fn, data) for fn, data in files
                if fn.lower().endswith(".pdf")]
        if not pdfs:
            return self._json({"error": "请添加 PDF"}, 400)
        outs, skips, fails = [], [], []
        for fn, data in pdfs:
            try:
                doc = fitz.open(stream=data, filetype="pdf")
                if doc.needs_pass:
                    if not pw:
                        raise ValueError("需要密码(这份 PDF 有打开密码)")
                    if not doc.authenticate(pw):
                        raise ValueError("密码不对")
                stem = os.path.splitext(fn)[0] or "解密"
                p = unique_out(os.path.join(OUT_DIR, stem + "_解密.pdf"))
                doc.save(p)          # 不带 encryption 参数=明文重存
                doc.close()
                outs.append(p)
            except ValueError as e:
                fails.append("%s: %s" % (fn, e))
            except Exception as e:
                fails.append("%s: %s" % (fn, e))
        if not outs:
            return self._json({"error": "都没有解密成功。" +
                               ("；".join(fails[:3]))}, 500)
        self._json({"ok": True, "n": len(outs),
                    "files": [{"name": os.path.basename(p),
                               "token": _reg_download(p)} for p in outs],
                    "fails": fails})


    def _api_pdf_compress(self, body):
        try:
            files, fields = _parse_multipart(
                body, self.headers.get("Content-Type") or "")
        except Exception as e:
            return self._json({"error": "解析上传失败: %s" % e}, 400)
        level = (fields.get("level") or "medium").lower()
        if level not in _CV_LEVELS:
            return self._json({"error": "压缩档位不认识: %s" % level}, 400)
        pdfs = [(fn, data) for fn, data in files
                if fn.lower().endswith(".pdf")]
        if not pdfs:
            return self._json({"error": "请添加 PDF"}, 400)
        outs, fails = [], []
        in_bytes = out_bytes = 0
        pages = 0
        for fn, data in pdfs:
            try:
                blob, n = _compress_one(data, level)
            except Exception as e:
                fails.append("%s: %s" % (fn, e))
                continue
            stem = os.path.splitext(fn)[0] or "压缩"
            p = unique_out(os.path.join(OUT_DIR, stem + "_压缩.pdf"))
            with open(p, "wb") as f:
                f.write(blob)
            outs.append(p)
            pages += n
            in_bytes += len(data)
            out_bytes += len(blob)
        if not outs:
            return self._json({"error": "都没有压成功。" +
                               ("；".join(fails[:3]))}, 500)
        saved = max(0, round((1 - out_bytes / float(in_bytes or 1)) * 100))
        self._json({"ok": True, "n": len(outs), "pages": pages,
                    "in_bytes": in_bytes, "out_bytes": out_bytes,
                    "saved_pct": saved,
                    "files": [{"name": os.path.basename(p),
                               "token": _reg_download(p)} for p in outs],
                    "fails": fails})


    def _api_pdf_toimg(self, body):
        try:
            files, fields = _parse_multipart(
                body, self.headers.get("Content-Type") or "")
        except Exception as e:
            return self._json({"error": "解析上传失败: %s" % e}, 400)
        fmt = (fields.get("fmt") or "png").lower()
        if fmt not in ("png", "jpeg", "jpg"):
            return self._json({"error": "图片格式只支持 PNG/JPG"}, 400)
        if fmt == "jpg":
            fmt = "jpeg"
        try:
            dpi = int(fields.get("dpi") or 150)
        except ValueError:
            return self._json({"error": "清晰度要填数字"}, 400)
        dpi = min(300, max(72, dpi))
        pdfs = [(fn, data) for fn, data in files
                if fn.lower().endswith(".pdf")]
        if not pdfs:
            return self._json({"error": "请添加 PDF"}, 400)
        fn, data = pdfs[0]
        if len(pdfs) > 1:
            pass                     # 多选时只用第一份, 前端有提示
        try:
            doc = fitz.open(stream=data, filetype="pdf")
        except Exception as e:
            return self._json({"error": "打不开这个 PDF: %s" % e}, 400)
        if doc.needs_pass:
            doc.close()
            return self._json({"error": "这份 PDF 加密了，先去「解密」"}, 400)
        if doc.page_count > 200:
            doc.close()
            return self._json({"error": "超过 200 页，一次转不了这么多"}, 400)
        stem = os.path.splitext(fn)[0] or "转图"
        ext = ".png" if fmt == "png" else ".jpg"
        outs = []
        try:
            zoom = dpi / 72.0
            mat = fitz.Matrix(zoom, zoom)
            for i, page in enumerate(doc, 1):
                pix = page.get_pixmap(matrix=mat, alpha=False)
                p = unique_out(os.path.join(OUT_DIR,
                                            "%s_%03d%s" % (stem, i, ext)))
                pix.save(p)
                outs.append(p)
        except Exception as e:
            doc.close()
            return self._json({"error": "转换失败: %s" % e}, 500)
        doc.close()
        files_out = [{"name": os.path.basename(p),
                      "token": _reg_download(p)} for p in outs]
        zip_token = ""
        if len(outs) > 1:
            zpath = unique_out(os.path.join(OUT_DIR, "%s_图片_%s.zip"
                                            % (stem, time.strftime("%H%M%S"))))
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
                for p in outs:
                    z.write(p, os.path.basename(p))
            zip_token = _reg_download(zpath)
        self._json({"ok": True, "n": len(outs), "zip_token": zip_token,
                    "files": files_out})



    def _api_convert(self, body):
        req = self._read_json(body)
        pipeline = req.get('pipeline', 'legacy')
        engine, device = req.get('engine', 'paddle'), req.get('device', 'auto')
        if pipeline not in ('legacy', 'semantic') or engine not in ('paddle', 'docling') or device not in ('auto', 'cuda', 'cpu'):
            return self._json({'error': '转换路线、引擎或设备参数不合法'}, 400)
        layout = req.get("layout") or "auto"
        if layout not in ("auto", "layout", "content"):
            layout = "auto"
        math = req.get("math") or "native"
        if math not in ("native", "p2t"):
            math = "native"
        ids = req.get("ids") or []
        if not isinstance(ids, list) or any(not isinstance(jid, str) or not re.fullmatch(r'[a-f0-9]{12}', jid) for jid in ids):
            return self._json({'error': '任务 ID 不合法'}, 400)
        to_queue = []
        with _lock:
            for jid in ids:
                job = _jobs.get(jid)
                if job and job["state"] == STATE_WAIT:
                    job["layout"] = layout
                    job["math"] = math
                    job['pipeline'], job['engine'], job['device'] = pipeline, engine, device
                    to_queue.append(jid)
        if not to_queue:
            return self._json({"error": "没有待转换的文件"}, 400)
        ensure_worker()
        for jid in to_queue:
            _q.put(jid)
        self._json({"queued": len(to_queue)}, 202)

    def _api_reveal(self, body):
        req = self._read_json(body)
        with _lock:
            job = _jobs.get(req.get("id") or "")
            out = job.get("out") if job else None
        if not out:
            out = _downloads.get(req.get("token") or "")   # 合并/拆分产物
        if not out or not os.path.exists(out):
            return self._json({"error": "产物不存在"}, 404)
        if os.path.commonpath([out, OUT_DIR]) != OUT_DIR:
            return self._json({"error": "路径不合法"}, 400)
        subprocess.Popen(["explorer", "/select,", os.path.normpath(out)])
        self._json({"ok": True})

    def _api_clear(self, body):
        req = self._read_json(body)
        for jid in req.get("ids") or []:
            with _lock:
                job = _jobs.pop(jid, None)
            if not job or job["state"] in (STATE_RUN,) or job.get('semantic_busy'):
                with _lock:
                    if job:
                        _jobs[jid] = job
                continue
            try:
                if job.get("pdf") and os.path.exists(job["pdf"]):
                    os.remove(job["pdf"])
            except OSError:
                pass
        self._json({"ok": True})


# ---------- PDF 压缩 / 转图片 ----------
_CV_LEVELS = {          # 档位 -> (jpeg质量, 图片最长边像素, 0=不动图片)
    "light": (0, 0),
    "medium": (75, 1600),
    "strong": (55, 1200),
}


def _compress_one(data, level):
    """返回 (bytes, 页数)。轻=无损优化; 中/强=大图重采样重编码。
    带透明通道(SMask)的图跳过重采样, 保真优先。"""
    quality, max_side = _CV_LEVELS[level]
    doc = fitz.open(stream=data, filetype="pdf")
    if quality and max_side:
        n_img = 0
        for xref in range(1, doc.xref_length()):
            try:
                if doc.xref_get_key(xref, "Subtype")[1] != "/Image":
                    continue
                if doc.xref_get_key(xref, "SMask")[0] != "null":
                    continue          # 透明图不动
                info = doc.extract_image(xref)
            except Exception:
                continue
            if not info or info.get("ext") not in ("jpeg", "png"):
                continue
            w, h = info.get("width", 0), info.get("height", 0)
            raw = info.get("image") or b""
            if max(w, h) <= max_side and len(raw) < 200 * 1024:
                continue              # 本来就不大
            try:
                im = Image.open(io.BytesIO(raw))
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                if max(im.size) > max_side:
                    s = max_side / float(max(im.size))
                    im = im.resize((max(1, round(im.size[0] * s)),
                                    max(1, round(im.size[1] * s))), _LANCZOS)
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=quality, optimize=True)
                if buf.tell() >= len(raw):
                    continue          # 压不小就不动
                doc.update_stream(xref, buf.getvalue())
                doc.xref_set_key(xref, "Filter", "/DCTDecode")
                doc.xref_set_key(xref, "Width", str(im.size[0]))
                doc.xref_set_key(xref, "Height", str(im.size[1]))
                doc.xref_set_key(xref, "ColorSpace",
                                 "/DeviceRGB" if im.mode == "RGB"
                                 else "/DeviceGray")
                doc.xref_set_key(xref, "BitsPerComponent", "8")
                doc.xref_set_key(xref, "DecodeParms", "null")
                n_img += 1
            except Exception:
                continue
    buf = io.BytesIO()
    doc.save(buf, garbage=4, deflate=True, deflate_images=True,
             deflate_fonts=True, clean=True)
    pages = doc.page_count
    doc.close()
    return buf.getvalue(), pages


def _port_alive(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return True
    except OSError:
        return False


def main():
    smoke = "--smoke" in sys.argv
    no_open = "--no-open" in sys.argv or smoke
    want_port = None
    if "--port" in sys.argv:
        try:
            want_port = int(sys.argv[sys.argv.index("--port") + 1])
        except (ValueError, IndexError):
            print("--port needs a number")
            return 2

    if want_port:
        # 宿主模式(Electron 等): 指定端口, 不开浏览器; 被占且活着则复用。
        # 注意 Windows 上 SO_REUSEADDR 能绑到别人正在监听的端口,
        # 必须先探活 + 禁用地址重用, 否则第二个实例会假绑成功。
        if _port_alive(want_port):
            print("PORT=%d ALREADY" % want_port, flush=True)
            return 0
        try:
            srv = _StrictHTTPServer(("127.0.0.1", want_port), Handler)
            srv.daemon_threads = True
        except OSError:
            print("port %d unavailable" % want_port, flush=True)
            return 1
        port = want_port
    else:
        # 单实例: 已在跑就直接开浏览器走人
        if not smoke:
            for p in PORTS:
                if _port_alive(p):
                    webbrowser.open("http://127.0.0.1:%d/" % p)
                    print("already running on %d, opened browser" % p)
                    return 0
        srv = None
        port = None
        for p in PORTS:
            try:
                srv = ThreadingHTTPServer(("127.0.0.1", p), Handler)
                srv.daemon_threads = True
                port = p
                break
            except OSError:
                continue
        if srv is None:
            print("no free port in %s" % PORTS)
            return 1
    os.makedirs(OUT_DIR, exist_ok=True)
    print("PORT=%d" % port, flush=True)   # 宿主机读: 绑定成功的端口(管道下必须立即冲刷)

    if smoke:
        import urllib.request
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        time.sleep(0.3)
        ok = True
        try:
            html = urllib.request.urlopen(
                "http://127.0.0.1:%d/" % port, timeout=5).read().decode(
                "utf-8", "ignore")
            assert "PDF 转 Word" in html, "index.html 内容不对"
            blind_html = urllib.request.urlopen(
                "http://127.0.0.1:%d/blind-queue.html" % port,
                timeout=5).read().decode("utf-8", "ignore")
            assert "严格盲审" in blind_html, "blind-queue.html 内容不对"
            st = json.loads(urllib.request.urlopen(
                "http://127.0.0.1:%d/api/status" % port, timeout=5).read())
            assert "items" in st, "status 结构不对"
        except Exception as e:
            ok = False
            print("SMOKE-FAIL: %r" % e)
        srv.shutdown()
        if ok:
            print("SMOKE-OK port=%d out_dir=%s" % (port, OUT_DIR))
        return 0 if ok else 1

    url = "http://127.0.0.1:%d/" % port
    print("serving on %s (Ctrl+C 退出)" % url)
    if not no_open:
        threading.Timer(0.6, webbrowser.open, [url]).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(UPLOAD_ROOT, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
