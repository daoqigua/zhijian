// 纸间 · PDF 转 Word —— 薄 Electron 宿主(DSH Desktop / anywhere-labs 模式)
//
// 宿主只做四件事: 单实例锁、拉起 Python Host(本地 HTTP 服务)、
// 等 PORT= 就绪行、开窗口加载 Web UI; 退出时回收 Host 子进程。
// 界面与转换逻辑全在 Web UI + Python Host 里, 宿主保持"薄"。
"use strict";

const { app, BrowserWindow, Menu, shell, dialog } = require("electron");
const { spawn } = require("node:child_process");
const path = require("node:path");

// 资源解析: 打包后 Host 全部住在 resources/ 下(自带便携 Python+依赖包);
// 开发态优先使用 PDF2WORD_PYTHON，其次 SEMANTIC_PYTHON，最后回落到 PATH 中的 python。
const IS_PKG = app.isPackaged;
const DEV_PY = process.env.PDF2WORD_PYTHON || process.env.SEMANTIC_PYTHON || "python";
const PY = IS_PKG ? path.join(process.resourcesPath, "python", "python.exe")
                  : DEV_PY;
const SERVER = IS_PKG
    ? path.join(process.resourcesPath, "webui", "server.py")
    : path.join(__dirname, "..", "server.py");
const PORT = 8390;              // 宿主固定端口(避开 .bat 的 8377-8386 段)

let win = null;
let host = null;

// 打包版可能从无控制台环境启动(资源管理器双击/被管道拉起后管道关闭),
// 此时 process.stdout 是死管道, 写它抛 EPIPE 会弹"main process 崩溃"窗。
// 日志一律走安全壳: 写不进就丢弃, 流错误静默吞掉。
function safeLog(line) {
  try {
    if (process.stdout && process.stdout.writable)
      process.stdout.write(line + "\n");
  } catch (_) { /* 死管道: 忽略 */ }
}
[process.stdout, process.stderr].forEach(function (s) {
  if (s && typeof s.on === "function")
    s.on("error", function () { /* EPIPE 等: 忽略 */ });
});

function startHost() {
  return new Promise((resolve, reject) => {
    let settled = false;
    const done = (fn, arg) => {
      if (settled) return;
      settled = true;
      fn(arg);
    };
    const hostEnv = { ...process.env, PYTHONIOENCODING: "utf-8" };
    if (IS_PKG) {
      hostEnv.PYTHONPATH = path.join(process.resourcesPath, "packages");
    }
    host = spawn(PY, ["-u", SERVER, "--port", String(PORT), "--no-open"], {
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
      env: hostEnv,
    });
    let buf = "";
    const onChunk = (chunk) => {
      buf += chunk.toString("utf-8");
      let i;
      while ((i = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, i).trim();
        buf = buf.slice(i + 1);
        if (line) safeLog("[host] " + line);
        const m = line.match(/^PORT=(\d+)/);
        if (m) done(resolve, parseInt(m[1], 10));   // ALREADY 也走这里=复用
      }
    };
    host.stdout.on("data", onChunk);
    host.stderr.on("data", onChunk);
    host.on("exit", (code) => {
      host = null;
      done(reject, new Error("host exited, code=" + code));
    });
    host.on("error", (e) => done(reject, e));
    setTimeout(() => done(reject, new Error("host start timeout(15s)")), 15000)
        .unref();
  });
}

async function createWindow(port) {
  win = new BrowserWindow({
    width: 1200,
    height: 840,
    minWidth: 720,
    minHeight: 560,
    backgroundColor: "#F0FDFA",
    autoHideMenuBar: true,
    show: false,
    title: "纸间",
  });
  win.once("ready-to-show", () => win.show());
  // 外链(如未来的帮助页)交系统浏览器, 不在工具窗口里开新窗
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//.test(url)) shell.openExternal(url);
    return { action: "deny" };
  });
  await win.loadURL("http://127.0.0.1:" + port + "/");
  win.on("closed", () => { win = null; });
}

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (win) {
      if (win.isMinimized()) win.restore();
      win.focus();
    }
  });

  app.whenReady().then(async () => {
    Menu.setApplicationMenu(null);       // 工具软件: 去掉默认菜单栏
    let port = PORT;
    try {
      port = await startHost();
    } catch (e) {
      dialog.showErrorBox(
        "本机服务启动失败",
        "转换引擎(本地 Python 服务)没能启动:\n" + e.message +
        "\n\n请截图反馈。也可以先用「PDF转Word-网页版.bat」。");
    }
    try {
      await createWindow(port);
    } catch (e) {
      dialog.showErrorBox("窗口创建失败", String(e));
      app.quit();
    }
  });

  app.on("window-all-closed", () => app.quit());
  app.on("before-quit", () => {
    if (host) {
      host.kill();
      host = null;
    }
  });
}
