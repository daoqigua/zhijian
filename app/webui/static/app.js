/* 纸间 · PDF 转 Word 前端 —— 零依赖 vanilla JS。
   UX 规则(ui-ux-pro-max): 拖拽只是入口之一(点击/键盘均可)、长任务用
   步骤进度+aria-busy、汇总用横幅反馈、全部控件有焦点环、主题可切换。 */
"use strict";

(function () {
  var $ = function (id) { return document.getElementById(id); };

  var order = [];                 // 服务器文件 id 顺序
  var known = {};                 // id -> {name, size}
  var latest = {};                // id -> 最新远端状态(来自 /api/status)
  var mode = "auto";
  var polling = null;
  var busy = false;
  var reviewJob = null;
  var reviewBusy = false;
  var reviewNextIndex = 0;

  var dropzone = $("dropzone");
  var filePick = $("file-pick");
  var dirPick = $("dir-pick");
  var listEl = $("filelist");
  var emptyEl = $("empty");
  var titleEl = $("list-title");
  var statusEl = $("statusline");
  var bannerEl = $("banner");
  var runBtn = $("btn-run");
  var clearBtn = $("btn-clear");
  var progressEl = $("progress");
  var progressLabel = $("progress-label");
  var progressBar = $("progress-bar");
  var progressTrack = $("progress-track");

  // ---------- 主题 ----------
  var savedTheme = null;
  try { savedTheme = localStorage.getItem("p2w-theme"); } catch (e) {}
  var prefersDark = window.matchMedia &&
      window.matchMedia("(prefers-color-scheme: dark)").matches;
  if (savedTheme === "dark" || (!savedTheme && prefersDark))
    document.body.classList.add("dark");
  $("btn-theme").addEventListener("click", function () {
    var dark = document.body.classList.toggle("dark");
    try { localStorage.setItem("p2w-theme", dark ? "dark" : "light"); }
    catch (e) {}
  });

  // ---------- 嵌入模式(集成进外部软件: ?embed=1) ----------
  if (new URLSearchParams(location.search).get("embed") === "1")
    document.body.classList.add("embed");

  var ICONS = {
    doc: '<svg class="f-icon" viewBox="0 0 24 24" aria-hidden="true">' +
      '<path fill="currentColor" d="M6 2h9l5 5v13a2 2 0 0 1-2 2H6a2 2 0 0 1-' +
      '2-2V4a2 2 0 0 1 2-2z"/><path fill="#fff" opacity=".85" d="M14.5 ' +
      '7.5V3l4.5 4.5h-4.5z"/></svg>',
    spin: '<svg class="f-icon run spin" viewBox="0 0 24 24" aria-hidden="' +
      'true"><circle cx="12" cy="12" r="9" fill="none" stroke="currentCol' +
      'or" stroke-width="3" stroke-dasharray="42 14"/></svg>',
    check: '<svg class="f-icon ok" viewBox="0 0 24 24" aria-hidden="true">' +
      '<path fill="currentColor" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-' +
      '20zm-1.2 14.6-4-4 1.7-1.7 2.3 2.3 5-5 1.7 1.7-6.7 6.7z"/></svg>',
    warn: '<svg class="f-icon warn" viewBox="0 0 24 24" aria-hidden="true">' +
      '<path fill="currentColor" d="M12 2 1 21h22L12 2zm-1 7h2v6h-2V9zm0 ' +
      '7h2v2h-2v-2z"/></svg>',
    bad: '<svg class="f-icon bad" viewBox="0 0 24 24" aria-hidden="true">' +
      '<path fill="currentColor" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-' +
      '20zm-7 10a7 7 0 0 1 7-7c1.6 0 3 .5 4.2 1.4L6.4 16.2A7 7 0 0 1 5 ' +
      '12zm7 7c-1.6 0-3-.5-4.2-1.4l9.8-9.8A7 7 0 0 1 12 19z"/></svg>',
    dl: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentCol' +
      'or" d="M11 3h2v9l3.2-3.2L17.7 10 12 15.7 6.3 10l1.5-1.2L11 12V3zM4' +
      ' 18h16v3H4v-3z"/></svg>',
    folder: '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="curre' +
      'ntColor" d="M3 5h6l2 2h10a1 1 0 0 1 1 1v10a2 2 0 0 1-2 2H4a2 2 0 0 ' +
      '1-2-2V6a1 1 0 0 1 1-1z"/></svg>'
  };

  // ---------- 工具 ----------
  function fmtSize(n) {
    if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
    return n + " B";
  }

  function setStatus(text) { statusEl.textContent = text; }

  function setBanner(text, tone) {
    if (!text) { bannerEl.hidden = true; return; }
    bannerEl.hidden = false;
    bannerEl.textContent = text;
    bannerEl.className = "banner" + (tone ? " tone-" + tone : "");
  }

  function api(path, opts) {
    if (opts && opts.method && opts.method.toUpperCase() === 'POST') {
      opts.headers = Object.assign({}, opts.headers || {}, {'X-CSRF-Token': document.querySelector('meta[name=csrf-token]').content});
    }
    return fetch(path, opts).then(function (r) {
      if (!r.ok && r.status !== 202) {
        return r.json().then(function (e) {
          throw new Error(e.error || ("HTTP " + r.status));
        }, function () { throw new Error("HTTP " + r.status); });
      }
      return r.json();
    });
  }

  // ---------- 文件添加 ----------
  function addFiles(list) {
    var fresh = [];
    var seen = {};
    for (var i = 0; i < list.length; i++) {
      var f = list[i];
      var name = f.name;
      if (!name || !/\.pdf$/i.test(name)) continue;
      if (name.indexOf("~$") === 0) continue;
      var key = name + "::" + f.size;
      if (seen[key]) continue;
      seen[key] = true;
      var dup = false;
      for (var k in known) {
        if (known[k].name === name && known[k].size === f.size) {
          dup = true; break;
        }
      }
      if (dup) continue;
      fresh.push(f);
    }
    if (!fresh.length) {
      setStatus("没有新的 PDF 文件可添加。");
      return;
    }
    var fd = new FormData();
    fresh.forEach(function (f) { fd.append("files", f, f.name); });
    setStatus("正在添加 " + fresh.length + " 个文件…");
    api("/api/upload", { method: "POST", body: fd }).then(
      function (res) {
        var added = res.files || [];
        added.forEach(function (meta) {
          order.push(meta.id);
          known[meta.id] = { name: meta.name, size: meta.size };
          latest[meta.id] = { state: "待转换" };
        });
        render();
        setStatus("已添加 " + added.length + " 份。点「开始转换」。");
      },
      function (e) { setStatus("添加失败：" + e.message); });
  }

  // ---------- 渲染 ----------
  var expanded = {};   // id -> 报告是否展开

  function rowState(id) {
    var st = (latest[id] || {}).state || "待转换";
    return { "待转换": "wait", "转换中": "run", "完成": "ok",
             "有警告": "warn", "已拒绝": "bad" }[st] || "wait";
  }

  function iconFor(rs) {
    if (rs === "run") return ICONS.spin;
    if (rs === "ok") return ICONS.check;
    if (rs === "warn") return ICONS.warn;
    if (rs === "bad") return ICONS.bad;
    return ICONS.doc;
  }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  function chip(parent, text, hi, bad) {
    var c = el("span",
        "chip" + (hi ? " hi" : "") + (bad ? " bad" : ""), text);
    parent.appendChild(c);
  }

  function render() {
    listEl.textContent = "";
    emptyEl.hidden = order.length > 0;
    titleEl.textContent = "文件清单（" + order.length + "）";
    runBtn.disabled = busy || !order.some(function (id) {
      return rowState(id) === "wait";
    });

    order.forEach(function (id) {
      var meta = known[id] || { name: "?", size: 0 };
      var st = latest[id] || {};
      var rs = rowState(id);

      var li = el("li", "file-row");
      li.dataset.state = rs;

      var main = el("div", "file-main");
      main.insertAdjacentHTML("afterbegin", iconFor(rs));

      var body = el("div", "f-body");
      var nameBtn = el("button", "f-name", meta.name);
      nameBtn.type = "button";
      nameBtn.title = "展开/收起详细报告";
      nameBtn.addEventListener("click", function () {
        expanded[id] = !expanded[id];
        render();
      });
      body.appendChild(nameBtn);

      var chips = el("div", "f-chips");
      chip(chips, fmtSize(meta.size));
      if (st.route)
        chip(chips, { convert: "保版式", build: "内容重建",
                      ocr: "OCR 扫描", semantic: "高质量重建（试验）" }[st.route] || st.route);
      if (st.pipeline === "semantic") {
        var counts = (st.quality || {}).counts;
        if (counts) {
          chip(chips, "公式 " + counts.total + "（行内 " + counts.inline + " / 独立 " + counts.display + "）");
          chip(chips, "待复核 " + counts.review, false, counts.review > 0);
          chip(chips, "保留原图 " + counts.image);
        }
        var nativeCount = ((st.quality || {}).export || {}).native_formulas;
        if (typeof nativeCount === "number") chip(chips, "Word 原生公式 " + nativeCount);
        if (st.progress && rs === "run") {
          chip(chips, progressText(st.progress));
        }
        if (st.needs_reexport) chip(chips, "复核已保存，待重新导出", false, true);
      }
      if (typeof st.sim === "number")
        chip(chips, "相似度 " + st.sim.toFixed(3), st.sim >= 0.9);
      if (st.gate === "ok")
        chip(chips, "Word 可开", true);
      else if (st.gate === "fail")
        chip(chips, "Word 打不开", false, true);
      if (typeof st.secs === "number" && st.secs)
        chip(chips, Math.round(st.secs) + "s");
      body.appendChild(chips);
      main.appendChild(body);

      main.appendChild(el("span", "f-state", st.state || "待转换"));

      var acts = el("div", "f-acts");
      if (rs === "ok" || rs === "warn") {
        var dl = document.createElement("a");
        dl.className = "f-act";
        dl.href = "/api/download/" + id;
        dl.insertAdjacentHTML("afterbegin", ICONS.dl);
        dl.appendChild(document.createTextNode("下载"));
        acts.appendChild(dl);

        var rv = el("button", "f-act", "文件夹");
        rv.type = "button";
        rv.insertAdjacentHTML("afterbegin", ICONS.folder);
        rv.addEventListener("click", function () {
          api("/api/reveal", { method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ id: id }) }).catch(function (e) {
            setStatus("打开文件夹失败：" + e.message);
          });
        });
        acts.appendChild(rv);
      }
      if (st.semantic_available && rs !== "run") {
        var reviewBtn = el("button", "f-act", "公式复核");
        reviewBtn.type = "button";
        reviewBtn.disabled = !!st.semantic_busy;
        reviewBtn.addEventListener("click", function () { openReview(id); });
        acts.appendChild(reviewBtn);
      }
      main.appendChild(acts);
      li.appendChild(main);

      if (expanded[id] && (st.report || []).length) {
        var rep = el("div", "f-report", st.report.join("\n"));
        li.appendChild(rep);
      }
      listEl.appendChild(li);
    });
  }

  function progressText(progress) {
    var text = String(progress.stage || "处理中");
    if (typeof progress.done === "number" && typeof progress.total === "number" && progress.total > 0)
      text += " " + progress.done + "/" + progress.total;
    return text;
  }

  function qualityText(quality) {
    var c = (quality || {}).counts || {};
    var text = "公式总数 " + (c.total || 0) + "，已确认可编辑候选 " + (c.accepted || 0) +
      "，待复核 " + (c.review || 0) + "，保留原图 " + (c.image || 0) + "。";
    var exported = (quality || {}).export || {};
    if (typeof exported.native_formulas === "number") text += " 当前 Word 原生公式 " + exported.native_formulas + " 个。";
    return text;
  }

  function previewFormula(latex, target, inline) {
    target.textContent = "";
    if (!window.katex) {
      target.textContent = "本地预览组件不可用，请对照原图核对 LaTeX。";
      return;
    }
    try {
      window.katex.render(latex, target, {displayMode: !inline, throwOnError: true,
        trust: false, strict: "error", maxExpand: 1000, maxSize: 20});
    } catch (e) {
      target.textContent = "预览失败（命令不受支持或语法有误）：" + e.message;
    }
  }

  function openReview(id) {
    if (reviewBusy) return;
    reviewJob = id;
    reviewNextIndex = 0;
    $("formula-review").hidden = false;
    $("formula-review-title").textContent = "公式复核 · " + ((known[id] || {}).name || "");
    $("review-status").textContent = "正在读取公式…";
    $("review-formulas").textContent = "";
    api("/api/formulas/" + id).then(function (result) {
      if (reviewJob !== id) return;
      $("review-summary").textContent = qualityText(result.quality) +
        (result.needs_reexport ? " 复核已保存，请重新导出以更新 Word。" : "");
      $("review-status").textContent = result.formulas.length ? "请对照原图核对。" : "本次没有记录公式。";
      result.formulas.forEach(function (formula, index) {
        var card = el("article", "formula-card");
        var statuses = {accepted: "已确认的可编辑候选", review: "待复核", image: "保留原图"};
        card.appendChild(el("h4", "", "公式 " + (index + 1) + " · 第 " + (Number(formula.page) + 1) + " 页 · " +
          (formula.inline ? "行内" : "独立") + " · " + (statuses[formula.status] || formula.status)));
        var source = el("div", "formula-source");
        if (formula.crop_url) {
          var img = document.createElement("img");
          img.src = formula.crop_url;
          img.alt = "公式 " + (index + 1) + " 的 PDF 原图";
          img.loading = "lazy";
          source.appendChild(img);
        } else source.textContent = "原图不可用，请回到原 PDF 核对。";
        card.appendChild(source);
        (formula.candidates || []).forEach(function (candidate) {
          card.appendChild(el("pre", "formula-candidate", String(candidate.engine) + "：" + String(candidate.latex)));
        });
        var label = el("label", "", "编辑 LaTeX");
        var textarea = document.createElement("textarea");
        textarea.value = formula.latex || "";
        textarea.maxLength = 20000;
        textarea.rows = 3;
        textarea.spellcheck = false;
        label.appendChild(textarea);
        card.appendChild(label);
        card.appendChild(el("p", "field-help", "排版预览（不代表正确性）"));
        var preview = el("div", "formula-preview");
        card.appendChild(preview);
        previewFormula(textarea.value, preview, formula.inline);
        var timer;
        textarea.addEventListener("input", function () {
          clearTimeout(timer);
          timer = setTimeout(function () { previewFormula(textarea.value, preview, formula.inline); }, 250);
        });
        var actions = el("div", "formula-actions");
        var confirm = el("button", "btn-ghost", "确认并保存 LaTeX");
        var keep = el("button", "btn-ghost", "保留原图");
        confirm.type = keep.type = "button";
        function save(keepImage) {
          if (reviewBusy) return;
          reviewBusy = true;
          setReviewDisabled(true);
          $("review-status").textContent = "正在保存复核…";
          api("/api/formulas/" + id, {method: "POST", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({formula_id: formula.id, latex: textarea.value, keep_image: keepImage})})
            .then(function () {
              reviewBusy = false;
              setReviewDisabled(false);
              openReview(id);
              refreshStatus();
            }, function (error) {
              reviewBusy = false;
              setReviewDisabled(false);
              $("review-status").textContent = "保存失败：" + error.message;
            });
        }
        confirm.addEventListener("click", function () { save(false); });
        keep.addEventListener("click", function () { save(true); });
        actions.appendChild(confirm);
        actions.appendChild(keep);
        card.appendChild(actions);
        $("review-formulas").appendChild(card);
      });
    }, function (error) { $("review-status").textContent = "读取失败：" + error.message; });
  }

  function setReviewDisabled(value) {
    Array.prototype.forEach.call($("formula-review").querySelectorAll("button,textarea"), function (control) {
      control.disabled = value;
    });
  }

  $("review-close").addEventListener("click", function () {
    if (reviewBusy) return;
    reviewJob = null;
    $("formula-review").hidden = true;
  });
  $("review-next").addEventListener("click", function () {
    if (reviewBusy) return;
    var cards = Array.prototype.slice.call($('review-formulas').querySelectorAll('.formula-card'));
    if (!cards.length) {
      $("review-status").textContent = "当前没有公式可复核。";
      return;
    }
    for (var offset = 0; offset < cards.length; offset++) {
      var index = (reviewNextIndex + offset) % cards.length;
      var title = cards[index].querySelector('h4');
      if (title && title.textContent.indexOf('待复核') >= 0) {
        reviewNextIndex = (index + 1) % cards.length;
        cards[index].scrollIntoView({behavior: 'smooth', block: 'center'});
        var editor = cards[index].querySelector('textarea');
        if (editor) editor.focus();
        $("review-status").textContent = "已定位到下一条待复核公式。";
        return;
      }
    }
    $("review-status").textContent = "没有未处理的待复核公式。";
  });
  $("review-reexport").addEventListener("click", function () {
    if (!reviewJob || reviewBusy) return;
    var id = reviewJob;
    reviewBusy = true;
    setReviewDisabled(true);
    $("review-status").textContent = "正在重新导出，请稍候…";
    api("/api/reexport/" + id, {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"})
      .then(function () {
        reviewBusy = false;
        setReviewDisabled(false);
        openReview(id);
        refreshStatus();
        setStatus("已按保存的复核结果重新导出 Word。");
      }, function (error) {
        reviewBusy = false;
        setReviewDisabled(false);
        $("review-status").textContent = "导出失败：" + error.message;
      });
  });

  // ---------- 轮询 ----------
  function refreshStatus() {
    return api("/api/status").then(function (snap) {
      // 收养服务器上已有(如刷新页面后)的任务
      Object.keys(snap.items || {}).forEach(function (id) {
        if (!known[id]) {
          known[id] = { name: snap.items[id].name,
                        size: snap.items[id].size || 0 };
          order.push(id);
        }
        latest[id] = snap.items[id];
      });
      render();
      return snap;
    });
  }

  function tick(runIds) {
    refreshStatus().then(function () {
      var done = 0;
      var current = null;
      runIds.forEach(function (id) {
        var rs = rowState(id);
        if (rs === "run") {
          current = (known[id] || {}).name || "";
          if ((latest[id] || {}).progress) current += " · " + progressText(latest[id].progress);
        }
        if (rs !== "wait" && rs !== "run") done++;
      });
      var pct = Math.round(done * 100 / runIds.length);
      progressBar.style.width = pct + "%";
      progressTrack.setAttribute("aria-valuenow", String(pct));
      progressLabel.textContent = current ?
        ("正在转换 " + (done + 1) + "/" + runIds.length + "：" + current) :
        ("已完成 " + done + "/" + runIds.length);
      if (done === runIds.length) {
        stopPoll(runIds);
        var ok = 0, warn = 0, bad = 0;
        runIds.forEach(function (id) {
          var rs = rowState(id);
          if (rs === "ok") ok++;
          else if (rs === "warn") warn++;
          else if (rs === "bad") bad++;
        });
        var msg = "全部完成：" + ok + " 成功 / " + warn + " 带警告 / " +
                  bad + " 未能转换。";
        setStatus(msg);
        setBanner(msg, bad ? "bad" : (warn ? "warn" : "ok"));
      }
    }, function () { /* 网络抖动忽略, 下个 tick 再试 */ });
  }

  function startPoll(runIds) {
    busy = true;
    listEl.setAttribute("aria-busy", "true");
    progressEl.hidden = false;
    progressBar.style.width = "0%";
    runBtn.disabled = true;
    setBanner("");
    polling = setInterval(function () { tick(runIds); }, 1000);
    tick(runIds);
  }

  function stopPoll(runIds) {
    clearInterval(polling);
    polling = null;
    busy = false;
    listEl.removeAttribute("aria-busy");
    progressEl.hidden = true;
    runBtn.disabled = !order.some(function (id) {
      return rowState(id) === "wait";
    });
  }

  // ---------- 事件 ----------
  runBtn.addEventListener("click", function () {
    var ids = order.filter(function (id) { return rowState(id) === "wait"; });
    if (!ids.length || busy) return;
    var boost = document.getElementById("math-boost");
    api("/api/convert", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids: ids, layout: mode,
                             pipeline: mode === "semantic" ? "semantic" : "legacy",
                             engine: $("semantic-engine").value,
                             device: $("semantic-device").value,
                             math: boost && boost.checked ? "p2t" : "native" })
    }).then(function (res) {
      setStatus("已开始，共 " + res.queued + " 份。大文件可能要几分钟。");
      startPoll(ids);
    }, function (e) { setStatus("启动失败：" + e.message); });
  });

  clearBtn.addEventListener("click", function () {
    if (busy) { setStatus("正在转换中，先等这一批完成。"); return; }
    var ids = order.slice();
    api("/api/clear", { method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids: ids }) }).then(function () {
      order = []; known = {}; latest = {}; expanded = {};
      reviewJob = null;
      $("formula-review").hidden = true;
      render();
      setBanner("");
      setStatus("已清空。");
    });
  });

  // 模式切换
  Array.prototype.forEach.call(
      document.querySelectorAll(".seg-btn"), function (btn) {
    btn.addEventListener("click", function () {
      mode = btn.dataset.mode;
      $("semantic-options").hidden = mode !== "semantic";
      $("math-boost").disabled = mode === "semantic";
      Array.prototype.forEach.call(
          document.querySelectorAll(".seg-btn"), function (b) {
        var on = b === btn;
        b.classList.toggle("is-on", on);
        b.setAttribute("aria-checked", on ? "true" : "false");
      });
    });
  });

  // 拖放区(点击/键盘/拖拽三个入口, 拖拽不是唯一方式)
  dropzone.addEventListener("click", function (ev) {
    if (ev.target.closest(".drop-alt")) return;   // 内部按钮自己管
    filePick.click();
  });
  dropzone.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter" || ev.key === " ") {
      ev.preventDefault();
      filePick.click();
    }
  });
  ["dragenter", "dragover"].forEach(function (n) {
    dropzone.addEventListener(n, function (ev) {
      ev.preventDefault();
      dropzone.classList.add("dragover");
    });
  });
  ["dragleave", "drop"].forEach(function (n) {
    dropzone.addEventListener(n, function (ev) {
      ev.preventDefault();
      dropzone.classList.remove("dragover");
      if (n === "drop" && ev.dataTransfer && ev.dataTransfer.files.length)
        addFiles(ev.dataTransfer.files);
    });
  });
  $("btn-pick").addEventListener("click", function (ev) {
    ev.stopPropagation();
    filePick.click();
  });
  $("btn-pick-dir").addEventListener("click", function (ev) {
    ev.stopPropagation();
    dirPick.click();
  });
  filePick.addEventListener("change", function () {
    addFiles(filePick.files);
    filePick.value = "";
  });
  dirPick.addEventListener("change", function () {
    var pdfs = Array.prototype.filter.call(dirPick.files, function (f) {
      return /\.pdf$/i.test(f.name);
    });
    addFiles(pdfs);
    dirPick.value = "";
  });

  // 页面加载: 恢复已有任务 + 显示输出目录
  refreshStatus();
  api("/api/config").then(function (c) {
    $("outdir").textContent = c.out_dir || "";
  }, function () { /* config 接口缺席不致命 */ });
})();
