/* 工具二: PDF 合并拆分 —— 独立文件, 与 app.js(工具一)平行。 */
"use strict";

(function () {
  var $ = function (id) { return document.getElementById(id); };
  var files = [];          // File 对象, 顺序即合并顺序
  var pf = "merge";        // merge | split
  var busy = false;

  var TOOLS = {
    p2w: { btn: "nav-p2w", pane: "pane-p2w",
           title: "PDF 转 Word", sub: "拖进来就转 · 转完出质量报告" },
    workbench: { btn: "nav-workbench", pane: "pane-workbench",
           title: "公式质量审核", sub: "对照原始 PDF · 确认或修正公式 · 独立全页盲审" },
    pdf: { btn: "nav-pdf", pane: "pane-pdf",
           title: "PDF 合并拆分", sub: "多份合一 · 按页码范围拆开" },
    img: { btn: "nav-img", pane: "pane-img",
           title: "图片批量处理", sub: "压缩 · 转格式 · 改尺寸" },
    wm: { btn: "nav-wm", pane: "pane-wm",
          title: "PDF 水印加密", sub: "加文字水印 · 设打开密码 · 去掉加密" },
    cv: { btn: "nav-cv", pane: "pane-cv",
          title: "PDF 压缩转图片", sub: "压小体积 · 整份转成图片" }
  };

  // ---- 工具切换(左侧图标栏 + 顶部胶囊导航, 双通道同步) ----
  function switchPane(key) {
    Object.keys(TOOLS).forEach(function (k) {
      var t = TOOLS[k];
      var on = k === key;
      document.getElementById(t.pane).hidden = !on;
      var btn = document.getElementById(t.btn);
      btn.classList.toggle("is-active", on);
      if (on) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
    Array.prototype.forEach.call(
        document.querySelectorAll("[data-nav]"), function (p) {
      var on = p.getAttribute("data-nav") === key;
      p.classList.toggle("is-active", on);
      if (on) p.setAttribute("aria-current", "page");
      else p.removeAttribute("aria-current");
    });
    $("tb-h").textContent = TOOLS[key].title;
    $("tb-p").textContent = TOOLS[key].sub;
    document.title = "纸间 · " + TOOLS[key].title;
  }
  Object.keys(TOOLS).forEach(function (k) {
    document.getElementById(TOOLS[k].btn).addEventListener(
      "click", function () { switchPane(k); });
  });
  Array.prototype.forEach.call(
      document.querySelectorAll("[data-nav]"), function (p) {
    p.addEventListener("click", function () {
      switchPane(p.getAttribute("data-nav"));
      if (p.getAttribute("data-nav") === "workbench") {
        window.dispatchEvent(new Event("zhijian:workbench-open"));
      }
    });
  });
  document.getElementById("nav-workbench").addEventListener(
    "click", function () {
      window.dispatchEvent(new Event("zhijian:workbench-open"));
    });

  function api(path, opts) {
    if (opts && opts.method && opts.method.toUpperCase() === 'POST') {
      opts.headers = Object.assign({}, opts.headers || {}, {'X-CSRF-Token': document.querySelector('meta[name=csrf-token]').content});
    }
    return fetch(path, opts).then(function (r) {
      return r.json().then(function (d) {
        if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
        return d;
      }, function () { throw new Error("HTTP " + r.status); });
    });
  }

  function fmtSize(n) {
    if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
    return n + " B";
  }

  function setStatus(t) { $("pdf-status").textContent = t; }
  function setBanner(text, tone) {
    var b = $("pdf-banner");
    if (!text) { b.hidden = true; return; }
    b.hidden = false;
    b.textContent = text;
    b.className = "banner" + (tone ? " tone-" + tone : "");
  }

  // ---- 合并/拆分子模式 ----
  Array.prototype.forEach.call(
      document.querySelectorAll("[data-pf]"), function (btn) {
    btn.addEventListener("click", function () {
      pf = btn.dataset.pf;
      Array.prototype.forEach.call(
          document.querySelectorAll("[data-pf]"), function (b) {
        var on = b === btn;
        b.classList.toggle("is-on", on);
        b.setAttribute("aria-checked", on ? "true" : "false");
      });
      $("pdf-merge-view").hidden = pf !== "merge";
      $("pdf-split-view").hidden = pf !== "split";
      render();
    });
  });

  // ---- 文件添加 ----
  function addFiles(list) {
    var n0 = files.length;
    for (var i = 0; i < list.length; i++) {
      var f = list[i];
      if (!f.name || !/\.pdf$/i.test(f.name)) continue;
      if (f.name.indexOf("~$") === 0) continue;
      var dup = false;
      for (var k = 0; k < files.length; k++) {
        if (files[k].name === f.name && files[k].size === f.size) {
          dup = true; break;
        }
      }
      if (!dup) files.push(f);
    }
    if (files.length === n0) { setStatus("没有新的 PDF 可添加。"); return; }
    render();
    setStatus("已添加 " + (files.length - n0) + " 个。" +
              (pf === "merge" ? "调好顺序点「合并成一份」。"
                              : "填好范围点「按范围拆分」。"));
  }

  var drop = $("pdf-drop");
  var pick = $("pdf-pick");
  drop.addEventListener("click", function (ev) {
    if (ev.target.closest(".drop-alt")) return;
    pick.click();
  });
  drop.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter" || ev.key === " ") {
      ev.preventDefault();
      pick.click();
    }
  });
  ["dragenter", "dragover"].forEach(function (n) {
    drop.addEventListener(n, function (ev) {
      ev.preventDefault();
      drop.classList.add("dragover");
    });
  });
  ["dragleave", "drop"].forEach(function (n) {
    drop.addEventListener(n, function (ev) {
      ev.preventDefault();
      drop.classList.remove("dragover");
      if (n === "drop" && ev.dataTransfer && ev.dataTransfer.files.length)
        addFiles(ev.dataTransfer.files);
    });
  });
  $("pdf-pick-btn").addEventListener("click", function (ev) {
    ev.stopPropagation();
    pick.click();
  });
  pick.addEventListener("change", function () {
    addFiles(pick.files);
    pick.value = "";
  });

  function miniBtn(label, title) {
    var b = document.createElement("button");
    b.type = "button";
    b.className = "mini-btn";
    b.textContent = label;
    b.title = title;
    return b;
  }

  function render() {
    // 合并列表
    var ml = $("merge-list");
    ml.textContent = "";
    $("merge-empty").hidden = files.length > 0;
    $("merge-title").textContent = "合并顺序（" + files.length + "）";
    files.forEach(function (f, i) {
      var li = document.createElement("li");
      li.className = "file-row";
      var main = document.createElement("div");
      main.className = "file-main";
      var body = document.createElement("div");
      body.className = "f-body";
      var nm = document.createElement("span");
      nm.className = "f-name";
      nm.textContent = f.name;
      var meta = document.createElement("div");
      meta.className = "f-meta";
      meta.textContent = (i + 1) + ". " + fmtSize(f.size);
      body.appendChild(nm);
      body.appendChild(meta);
      main.appendChild(body);
      var up = miniBtn("↑", "上移");
      up.disabled = i === 0;
      up.addEventListener("click", function () {
        files.splice(i - 1, 0, files.splice(i, 1)[0]); render();
      });
      var dn = miniBtn("↓", "下移");
      dn.disabled = i === files.length - 1;
      dn.addEventListener("click", function () {
        files.splice(i + 1, 0, files.splice(i, 1)[0]); render();
      });
      var rm = miniBtn("✕", "移除");
      rm.addEventListener("click", function () {
        files.splice(i, 1); render();
      });
      var acts = document.createElement("div");
      acts.className = "f-acts";
      acts.appendChild(up);
      acts.appendChild(dn);
      acts.appendChild(rm);
      main.appendChild(acts);
      li.appendChild(main);
      ml.appendChild(li);
    });
    // 拆分文件
    var sl = $("split-list");
    sl.textContent = "";
    $("split-empty").hidden = files.length > 0;
    if (files.length) {
      var li2 = document.createElement("li");
      li2.className = "file-row";
      var m2 = document.createElement("div");
      m2.className = "file-main";
      var b2 = document.createElement("div");
      b2.className = "f-body";
      var n2 = document.createElement("span");
      n2.className = "f-name";
      n2.textContent = files[0].name;
      var mt2 = document.createElement("div");
      mt2.className = "f-meta";
      mt2.textContent = fmtSize(files[0].size) +
        (files.length > 1 ? "（共 " + files.length + " 个，只用第一个）" : "");
      b2.appendChild(n2);
      b2.appendChild(mt2);
      m2.appendChild(b2);
      li2.appendChild(m2);
      sl.appendChild(li2);
    }
    $("btn-merge").disabled = busy || files.length < 2;
    $("btn-split").disabled = busy || files.length < 1;
  }

  var OK_ICON = '<svg class="f-icon ok" viewBox="0 0 24 24" aria-hidden="' +
    'true"><path fill="currentColor" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 ' +
    '0-20zm-1.2 14.6-4-4 1.7-1.7 2.3 2.3 5-5 1.7 1.7-6.7 6.7z"/></svg>';

  function addResult(name, token, extra) {
    var card = $("pdf-result-card");
    card.hidden = false;
    var ul = $("pdf-results");
    var li = document.createElement("li");
    li.className = "file-row";
    li.dataset.state = "ok";
    var main = document.createElement("div");
    main.className = "file-main";
    main.insertAdjacentHTML("afterbegin", OK_ICON);
    var body = document.createElement("div");
    body.className = "f-body";
    var nm = document.createElement("span");
    nm.className = "f-name";
    nm.textContent = name;
    var meta = document.createElement("div");
    meta.className = "f-meta";
    meta.textContent = extra || "";
    body.appendChild(nm);
    body.appendChild(meta);
    main.appendChild(body);
    var acts = document.createElement("div");
    acts.className = "f-acts";
    var dl = document.createElement("a");
    dl.className = "f-act";
    dl.href = "/api/file/" + token;
    dl.textContent = "下载";
    acts.appendChild(dl);
    var rv = document.createElement("button");
    rv.type = "button";
    rv.className = "f-act";
    rv.textContent = "文件夹";
    rv.addEventListener("click", function () {
      api("/api/reveal", { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: token }) }).catch(function () {});
    });
    acts.appendChild(rv);
    main.appendChild(acts);
    li.appendChild(main);
    ul.insertBefore(li, ul.firstChild);
  }

  function guard() {
    if (busy) return false;
    busy = true;
    $("btn-merge").disabled = true;
    $("btn-split").disabled = true;
    setBanner("");
    return true;
  }
  function unguard() {
    busy = false;
    render();
  }

  $("btn-merge").addEventListener("click", function () {
    if (files.length < 2 || !guard()) return;
    var n = files.length;
    var fd = new FormData();
    files.forEach(function (f) { fd.append("files", f, f.name); });
    setStatus("正在合并 " + n + " 份…");
    api("/api/pdf/merge", { method: "POST", body: fd }).then(
      function (res) {
        addResult(res.files[0].name, res.files[0].token,
                  "共 " + res.pages + " 页 · " + n + " 份合并");
        setStatus("合并完成，共 " + res.pages + " 页。");
        setBanner("合并完成，共 " + res.pages + " 页。", "ok");
        unguard();
      }, function (e) {
        setStatus("合并失败：" + e.message);
        setBanner("合并失败：" + e.message, "bad");
        unguard();
      });
  });

  $("btn-split").addEventListener("click", function () {
    if (files.length < 1 || !guard()) return;
    var fd = new FormData();
    fd.append("file", files[0], files[0].name);
    fd.append("ranges", $("split-ranges").value.trim());
    setStatus("正在拆分…");
    api("/api/pdf/split", { method: "POST", body: fd }).then(
      function (res) {
        var f0 = res.files[0];
        addResult(f0.name, f0.token,
                  f0.name.indexOf(".zip") > 0 ? "多个范围，已打包 zip" : "");
        setStatus("拆分完成：" + f0.name);
        setBanner("拆分完成。", "ok");
        unguard();
      }, function (e) {
        setStatus("拆分失败：" + e.message);
        setBanner("拆分失败：" + e.message, "bad");
        unguard();
      });
  });

  function clearAll() {
    if (busy) return;
    files = [];
    $("split-ranges").value = "";
    render();
    setStatus("已清空。");
  }
  $("btn-pdf-clear").addEventListener("click", clearAll);
  $("btn-pdf-clear2").addEventListener("click", clearAll);

  render();
})();
