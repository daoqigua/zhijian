# -*- coding: utf-8 -*-
"""PDF 转 Word —— 本地离线桌面应用(试用版)。

简洁白卡片风格(tkinter, 无第三方依赖)。GUI 只是壳:
转换走受管 venv 的 pdf2word.py 一键入口(--json 机读结果), 结果逐份出卡片。

跑法:
  Anaconda python pdf2word_app.py                 # 图形界面
  Anaconda python pdf2word_app.py --nogui a.pdf   # 无界面冒烟(自动化测试用)
  set PDF2WORD_SHOT=x.png + 图形界面               # 启动 1.8s 后自动截自己的窗口(验收用)
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time
import glob as _glob

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except Exception:
    HAS_DND = False

# ---------- 常量 ----------
APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENV_PY = os.environ.get("PDF2WORD_PYTHON", sys.executable)
P2W = os.environ.get(
    "PDF2WORD_SCRIPT", os.path.join(APP_ROOT, "scripts", "pdf2word.py"))
TIMEOUT = 900  # 单文件上限(秒), 大文档(百页标书)实测 5 分钟级

BG = "#F5F6F8"
CARD = "#FFFFFF"
BORDER = "#E7EAF0"
ACCENT = "#2F6BFF"
ACCENT_DARK = "#2456D6"
TEXT = "#1F2430"
MUT = "#7A8399"
GREEN = "#16A34A"
RED = "#DC2626"
AMBER = "#B45309"
SEG_OFF = "#EEF1F6"
DROP_EDGE = "#B9C6E4"

FONT = "Microsoft YaHei UI"


def convert_pdf(pdf, out_path, layout="auto", timeout=TIMEOUT):
    """调一键入口转一份, 返回结果 dict(与 pdf2word --json 一致, 永不抛)。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        r = subprocess.run(
            [VENV_PY, P2W, pdf, "--out", out_path, "--json",
             "--layout", layout],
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


def unique_out(pdf):
    """输出放原目录同名 .docx; 已存在则加时间戳, 不覆盖(后悔药原则)。"""
    stem = os.path.splitext(pdf)[0]
    cand = stem + ".docx"
    if not os.path.exists(cand):
        return cand
    return "%s_%s.docx" % (stem, time.strftime("%H%M%S"))


def collect_pdfs(paths):
    """展开文件/文件夹为 PDF 清单(去 ~$ 锁文件, 排已存在同名 docx 不处理)。"""
    out = []
    for p in paths:
        if os.path.isdir(p):
            for f in sorted(_glob.glob(os.path.join(p, "**", "*.pdf"),
                                       recursive=True)):
                if not os.path.basename(f).startswith("~$"):
                    out.append(f)
        elif p.lower().endswith(".pdf") and not os.path.basename(p).startswith("~$"):
            out.append(p)
    seen, uniq = set(), []
    for f in out:
        k = os.path.normcase(os.path.abspath(f))
        if k not in seen:
            seen.add(k)
            uniq.append(os.path.abspath(f))
    return uniq


# ---------- 界面 ----------
class App(object):
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.rows = []          # dict: pdf/out/state/route/sim/secs/report
        self.running = False
        self.stop_flag = False
        self.layout = tk.StringVar(value="auto")
        self.last_outdir = os.path.expanduser("~")
        self._build()
        if HAS_DND:
            self._dnd_all(self.root)  # 每个可见部件都要注册: 光标下的部件才是投掷目标
        self.root.after(120, self._poll)

    # ---- 构建界面 ----
    def _build(self):
        self.root.title("PDF 转 Word —— 本地离线")
        self.root.geometry("860x640")
        self.root.configure(bg=BG)
        self.root.minsize(760, 560)

        # 顶栏
        head = tk.Frame(self.root, bg=CARD)
        head.pack(fill="x")
        tk.Label(head, text="转", bg=ACCENT, fg="white",
                 font=(FONT, 15, "bold")).place(x=18, y=16, width=38, height=38)
        tk.Label(head, text="PDF 转 Word", bg=CARD, fg=TEXT,
                 font=(FONT, 17, "bold")).pack(anchor="w", padx=(70, 0),
                                               pady=(14, 0))
        tk.Label(head, text="本地离线 · 免费无上传 · 转完出质量报告",
                 bg=CARD, fg=MUT, font=(FONT, 10)).pack(anchor="w", padx=(70, 0),
                                                        pady=(0, 12))

        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=18, pady=14)

        # 模式卡
        mode_card = self._card(body)
        mode_card.pack(fill="x")
        inner = tk.Frame(mode_card, bg=CARD)
        inner.pack(fill="x", padx=16, pady=10)
        tk.Label(inner, text="转换模式", bg=CARD, fg=TEXT,
                 font=(FONT, 10, "bold")).pack(side="left")
        tk.Label(inner, text="  识别到版面/内容自动选路线, 不确定就用自动",
                 bg=CARD, fg=MUT, font=(FONT, 9)).pack(side="left")
        seg = tk.Frame(inner, bg=CARD)
        seg.pack(side="right")
        self._segs = {}
        for key, label in (("auto", "自动"), ("layout", "保版式"),
                           ("content", "内容重建")):
            b = tk.Button(seg, text=label, bd=0, relief="flat", cursor="hand2",
                          font=(FONT, 10), padx=16, pady=5,
                          command=lambda k=key: self._set_mode(k))
            b.pack(side="left", padx=(6, 0))
            self._segs[key] = b
        self._set_mode("auto")

        # 拖放/点击区
        drop_card = self._card(body)
        drop_card.pack(fill="x", pady=10)
        self.drop = tk.Canvas(drop_card, height=120, bg=CARD,
                              highlightthickness=0, cursor="hand2")
        self.drop.pack(fill="x", padx=12, pady=(10, 12))
        self.drop.bind("<Button-1>", lambda e: self._pick_files())
        self.drop.bind("<Button-3>", lambda e: self._pick_folder())
        self.drop.bind("<Configure>", lambda e: self._draw_drop())

        # 操作条: 紧跟拖放区, 小屏/长清单时也始终可见
        bar = tk.Frame(body, bg=BG)
        bar.pack(fill="x", pady=(0, 10))
        self.btn_run = tk.Button(bar, text="▶  开始转换", bd=0, relief="flat",
                                 cursor="hand2", bg=ACCENT, fg="white",
                                 activebackground=ACCENT_DARK,
                                 activeforeground="white",
                                 font=(FONT, 12, "bold"), padx=26, pady=9,
                                 command=self._start)
        self.btn_run.pack(side="left")
        tk.Button(bar, text="清空列表", bd=0, relief="flat", cursor="hand2",
                  bg=SEG_OFF, fg=TEXT, font=(FONT, 10), padx=16, pady=8,
                  command=self._clear).pack(side="left", padx=10)
        tk.Button(bar, text="打开输出文件夹", bd=0, relief="flat", cursor="hand2",
                  bg=SEG_OFF, fg=TEXT, font=(FONT, 10), padx=16, pady=8,
                  command=self._open_outdir).pack(side="left")
        self.status = tk.Label(bar, text="就绪。选好文件点「开始转换」。",
                               bg=BG, fg=MUT, font=(FONT, 10))
        self.status.pack(side="right")

        # 结果列表卡
        list_card = self._card(body)
        list_card.pack(fill="both", expand=True)
        top = tk.Frame(list_card, bg=CARD)
        top.pack(fill="x", padx=16, pady=(10, 4))
        self.count_var = tk.StringVar(value="文件清单（0）")
        tk.Label(top, textvariable=self.count_var, bg=CARD, fg=TEXT,
                 font=(FONT, 10, "bold")).pack(side="left")
        tk.Label(top, text="双击某行看详细报告", bg=CARD, fg=MUT,
                 font=(FONT, 9)).pack(side="right")

        cols = ("file", "state", "route", "sim", "secs")
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except Exception:
            pass
        style.configure("Treeview", rowheight=28, font=(FONT, 10),
                        background="white", fieldbackground="white")
        style.configure("Treeview.Heading", font=(FONT, 10, "bold"))
        self.tree = ttk.Treeview(list_card, columns=cols, show="headings",
                                 height=9, selectmode="browse")
        for cid, txt, w, anchor in (
                ("file", "文件", 340, "w"), ("state", "状态", 90, "center"),
                ("route", "路线", 80, "center"), ("sim", "相似度", 70, "center"),
                ("secs", "耗时", 70, "center")):
            self.tree.heading(cid, text=txt)
            self.tree.column(cid, width=w, anchor=anchor)
        self.tree.tag_configure("ok", foreground=GREEN)
        self.tree.tag_configure("warn", foreground=AMBER)
        self.tree.tag_configure("bad", foreground=RED)
        self.tree.tag_configure("busy", foreground=ACCENT)
        vsb = ttk.Scrollbar(list_card, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True, padx=(16, 0),
                       pady=(0, 12))
        vsb.pack(side="right", fill="y", padx=(0, 12), pady=(0, 12))
        self.tree.bind("<Double-1>", self._show_detail)


    def _card(self, parent):
        c = tk.Frame(parent, bg=CARD, highlightbackground=BORDER,
                     highlightthickness=1)
        return c

    def _draw_drop(self):
        c = self.drop
        c.delete("all")
        w = c.winfo_width() or 780
        h = 120
        c.create_rectangle(6, 6, w - 6, h - 6, dash=(5, 3),
                           outline=DROP_EDGE, width=2)
        c.create_text(w / 2, h / 2 - 14, text="把 PDF 拖到这里，或点击选择文件",
                      font=(FONT, 13, "bold"), fill=TEXT)
        c.create_text(w / 2, h / 2 + 12,
                      text="可多选 · 右键选整个文件夹 · 文件只在本机处理，不会上传",
                      font=(FONT, 9), fill=MUT)

    def _set_mode(self, key):
        self.layout.set(key)
        for k, b in self._segs.items():
            if k == key:
                b.configure(bg=ACCENT, fg="white",
                            activebackground=ACCENT_DARK,
                            activeforeground="white")
            else:
                b.configure(bg=SEG_OFF, fg=TEXT, activebackground=SEG_OFF,
                            activeforeground=TEXT)

    # ---- 选文件 ----
    def _pick_files(self):
        if self.running:
            return
        paths = filedialog.askopenfilenames(
            title="选择 PDF 文件", filetypes=[("PDF 文件", "*.pdf")])
        self._add(paths)

    def _pick_folder(self):
        if self.running:
            return
        d = filedialog.askdirectory(title="选择文件夹（含子文件夹）")
        if d:
            n0 = len(self.rows)
            self._add([d])
            if len(self.rows) == n0:
                messagebox.showinfo(
                    "没有找到 PDF",
                    "在所选文件夹（含子文件夹）里没有找到任何 .pdf 文件。\n\n"
                    "刚才的弹窗只显示子文件夹、不显示 PDF 文件，这是 Windows 的正常"
                    "行为，不代表看不见文件。\n也可以直接把 PDF 拖进本窗口，或左键点"
                    "虚线框选择文件。")

    def _add(self, paths):
        pdfs = collect_pdfs(paths)
        added = 0
        for p in pdfs:
            if any(r["pdf"] == p for r in self.rows):
                continue
            self.rows.append({"pdf": p, "out": "", "state": "待转换",
                              "route": "", "sim": "", "secs": "", "report": ""})
            added += 1
        self._refresh()
        if added:
            self.status.configure(text="已添加 %d 份。点「开始转换」。" % added)

    def _refresh(self):
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(self.rows):
            tag = {"完成": "ok", "有警告": "warn", "已拒绝": "bad",
                   "转换中": "busy", "待转换": ""}.get(r["state"], "")
            self.tree.insert("", "end", iid=str(i), values=(
                os.path.basename(r["pdf"]), r["state"], r["route"],
                r["sim"], r["secs"]), tags=(tag,))
        self.count_var.set("文件清单（%d）" % len(self.rows))

    # ---- 转换 ----
    def _start(self):
        if self.running:
            return
        pending = [i for i, r in enumerate(self.rows)
                   if r["state"] in ("待转换",)]
        if not pending:
            messagebox.showinfo("提示", "清单里没有待转换的文件。")
            return
        self.running = True
        self.stop_flag = False
        layout_now = self.layout.get()  # 主线程读, 工作线程不碰 tk
        self.btn_run.configure(state="disabled", bg="#9DB8F5")
        threading.Thread(target=self._work, args=(pending, layout_now),
                         daemon=True).start()

    def _work(self, pending, layout):
        try:
            self._work_inner(pending, layout)
        except Exception as e:
            self.q.put(("workerror", repr(e)))

    def _work_inner(self, pending, layout):
        n = len(pending)
        for k, idx in enumerate(pending, 1):
            if self.stop_flag:
                self.q.put(("stop", None))
                return
            r = self.rows[idx]
            self.q.put(("status", "正在转换 %d/%d：%s" %
                        (k, n, os.path.basename(r["pdf"]))))
            self.q.put(("row", (idx, "转换中", "", "", "")))
            out = unique_out(r["pdf"])
            res = convert_pdf(r["pdf"], out, layout=layout)
            r["out"] = out
            r["report"] = self._report(res)
            r["route"] = str(res.get("route") or ("扫描件" if res.get("warns")
                            else ""))
            sim = res.get("similarity")
            r["sim"] = ("%.3f" % sim) if isinstance(sim, float) else ""
            r["secs"] = "%.0fs" % res.get("secs", 0) if res.get("secs") else ""
            if res.get("ok"):
                warns = res.get("warns") or []
                polish = (res.get("polish") or {}).get("errors") or []
                if warns or polish:
                    r["state"] = "有警告"
                else:
                    r["state"] = "完成"
                self.last_outdir = os.path.dirname(out)
            else:
                r["state"] = "已拒绝"
            self.q.put(("rowdone", idx))
        self.q.put(("done", None))

    def _report(self, res):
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
        return "\n".join(lines)

    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "status":
                    self.status.configure(text=payload)
                elif kind == "row":
                    idx, state, route, sim, secs = payload
                    r = self.rows[idx]
                    r["state"] = state
                    self._refresh()
                elif kind == "rowdone":
                    self._refresh()
                elif kind == "stop":
                    self.status.configure(text="已停止（正在转换的那个文件会转完）。")
                elif kind == "done":
                    ok = sum(1 for r in self.rows if r["state"] == "完成")
                    warn = sum(1 for r in self.rows if r["state"] == "有警告")
                    bad = sum(1 for r in self.rows if r["state"] == "已拒绝")
                    self.status.configure(text="全部完成：%d 成功 / %d 带警告 / "
                                               "%d 未能转换。" % (ok, warn, bad))
                elif kind == "workerror":
                    for r in self.rows:
                        if r["state"] == "转换中":
                            r["state"] = "已拒绝"
                            r["report"] = "转换线程异常(请截图反馈): " + payload
                    self._refresh()
                if kind in ("done", "stop", "workerror"):
                    self.running = False
                    self.btn_run.configure(state="normal", bg=ACCENT)
        except queue.Empty:
            pass
        except tk.TclError:
            return  # 窗口已销毁, 不再重排
        try:
            self.root.after(120, self._poll)
        except tk.TclError:
            pass

    # ---- 其他动作 ----
    def _clear(self):
        if self.running:
            return
        self.rows = []
        self._refresh()
        self.status.configure(text="就绪。")

    def _open_outdir(self):
        import subprocess as sp
        d = self.last_outdir
        outs = [r["out"] for r in self.rows if r["out"] and
                os.path.exists(r["out"])]
        if outs:
            d = os.path.dirname(outs[-1])
        if d and os.path.isdir(d):
            sp.Popen(["explorer", os.path.normpath(d)])

    def _show_detail(self, _e):
        sel = self.tree.selection()
        if not sel:
            return
        r = self.rows[int(sel[0])]
        txt = r["report"] or "（无报告）"
        messagebox.showinfo(os.path.basename(r["pdf"]), txt)

    def _dnd_all(self, w):
        # tkdnd 只认"光标下那个部件"——只注册 root 的话, 拖到卡片/列表上永远无反应
        try:
            w.drop_target_register(DND_FILES)
            w.bind("<<Drop>>", self._on_drop)
        except Exception:
            pass
        for c in w.winfo_children():
            self._dnd_all(c)

    def _on_drop(self, event):
        if self.running:
            return
        try:
            paths = list(self.root.tk.splitlist(event.data))
        except Exception:
            paths = [event.data]
        self._add(paths)

    def _self_shot(self):
        try:
            from PIL import ImageGrab
            import ctypes
            self.root.attributes("-topmost", True)
            self.root.lift()
            self.root.focus_force()
            self.root.update()
            time.sleep(0.4)
            try:
                s = ctypes.windll.shcore.GetScaleFactorForDevice(0) / 100.0
            except Exception:
                s = 1.0
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
            w, h = self.root.winfo_width(), self.root.winfo_height()
            print("scale=%s geo=%sx%s@( %s,%s)" % (s, w, h, x, y))
            bbox = (int((x - 8) * s), int((y - 8) * s),
                    int((x + w + 8) * s), int((y + h + 8) * s))
            ImageGrab.grab(bbox=bbox).save(os.environ["PDF2WORD_SHOT"])
            print("shot saved")
        except Exception as e:
            print("shot failed:", e)


# ---------- 无界面冒烟模式 ----------
def run_nogui(paths):
    pdfs = collect_pdfs(paths)
    if not pdfs:
        print("no pdf found")
        return 2
    bad = 0
    for pdf in pdfs:
        out = unique_out(pdf)
        t0 = time.time()
        res = convert_pdf(pdf, out)
        if res.get("ok"):
            print("OK   %-40s route=%-8s sim=%-6s %5.1fs -> %s" %
                  (os.path.basename(pdf), res.get("route"),
                   res.get("similarity"), time.time() - t0, out))
        else:
            bad += 1
            print("FAIL %-40s %s" % (os.path.basename(pdf),
                                     res.get("refuse")))
    return 1 if bad else 0


def main():
    argv = sys.argv[1:]
    if argv and argv[0] == "--nogui":
        sys.exit(run_nogui(argv[1:]))
    root = TkinterDnD.Tk() if HAS_DND else tk.Tk()
    try:
        tk.Frame(root).tk_setPalette(background=BG)
    except Exception:
        pass
    app = App(root)
    if os.environ.get("PDF2WORD_AUTOTEST"):
        auto_pdf = os.environ["PDF2WORD_AUTOTEST"]

        def _auto():
            app._add([auto_pdf])
            app._start()
        root.after(1500, _auto)
        root.after(15000, root.destroy)
    if os.environ.get("PDF2WORD_SHOT"):
        delay = 13500 if os.environ.get("PDF2WORD_AUTOTEST") else 1800
        root.after(delay, app._self_shot)
        root.after((16000 if os.environ.get("PDF2WORD_AUTOTEST") else 6000),
                   root.destroy)  # 截图自检模式: 拍完自动关
    root.mainloop()


if __name__ == "__main__":
    main()
