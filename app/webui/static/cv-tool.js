/* 工具五: PDF 压缩 / 转图片。 */
"use strict";

(function () {
  var $ = function (id) { return document.getElementById(id); };
  var files = [];
  var mode = "compress";        // compress | toimg
  var level = "medium";
  var imgFmt = "png";
  var dpi = "150";
  var busy = false;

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

  function setStatus(t) { $("cv-status").textContent = t; }
  function setBanner(text, tone) {
    var b = $("cv-banner");
    if (!text) { b.hidden = true; return; }
    b.hidden = false;
    b.textContent = text;
    b.className = "banner" + (tone ? " tone-" + tone : "");
  }

  function segGroup(attr, onPick) {
    Array.prototype.forEach.call(
        document.querySelectorAll("[" + attr + "]"), function (btn) {
      btn.addEventListener("click", function () {
        Array.prototype.forEach.call(
            document.querySelectorAll("[" + attr + "]"), function (b) {
          var on = b === btn;
          b.classList.toggle("is-on", on);
          b.setAttribute("aria-checked", on ? "true" : "false");
        });
        onPick(btn.getAttribute(attr));
      });
    });
  }

  segGroup("data-cv", function (v) {
    mode = v;
    $("cv-compress-fields").hidden = mode !== "compress";
    $("cv-toimg-fields").hidden = mode !== "toimg";
    $("btn-cv").textContent = mode === "compress" ? "开始压缩" : "开始转图";
    render();
  });
  segGroup("data-level", function (v) { level = v; });
  segGroup("data-ifmt2", function (v) { imgFmt = v; });
  segGroup("data-dpi", function (v) { dpi = v; });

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
    setStatus("已添加 " + (files.length - n0) + " 份，共 " + files.length +
              " 份。点「" + $("btn-cv").textContent + "」。");
  }

  var drop = $("cv-drop");
  var pick = $("cv-pick");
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
  $("cv-pick-btn").addEventListener("click", function (ev) {
    ev.stopPropagation();
    pick.click();
  });
  pick.addEventListener("change", function () {
    addFiles(pick.files);
    pick.value = "";
  });

  function render() {
    var ul = $("cv-list");
    ul.textContent = "";
    $("cv-empty").hidden = files.length > 0;
    $("cv-title").textContent = "文件清单（" + files.length + "）";
    files.forEach(function (f, i) {
      var li = document.createElement("li");
      li.className = "file-row";
      var main = document.createElement("div");
      main.className = "file-main";
      main.insertAdjacentHTML("afterbegin",
          '<svg class="f-icon" viewBox="0 0 24 24" aria-hidden="true"><path ' +
          'fill="currentColor" d="M6 2h8l4 4v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-' +
          '2V4a2 2 0 0 1 2-2z"/></svg>');
      var body = document.createElement("div");
      body.className = "f-body";
      var nm = document.createElement("span");
      nm.className = "f-name";
      nm.textContent = f.name;
      var meta = document.createElement("div");
      meta.className = "f-meta";
      meta.textContent = fmtSize(f.size) +
          (mode === "toimg" && files.length > 1 && i > 0 ?
           "" : "");
      body.appendChild(nm);
      body.appendChild(meta);
      main.appendChild(body);
      var rm = document.createElement("button");
      rm.type = "button";
      rm.className = "mini-btn";
      rm.textContent = "✕";
      rm.title = "移除";
      rm.addEventListener("click", function () {
        files.splice(i, 1); render();
      });
      var acts = document.createElement("div");
      acts.className = "f-acts";
      acts.appendChild(rm);
      main.appendChild(acts);
      li.appendChild(main);
      ul.appendChild(li);
    });
    if (mode === "toimg" && files.length > 1) {
      var hint = document.createElement("li");
      hint.className = "file-row";
      var p = document.createElement("p");
      p.className = "f-meta";
      p.textContent = "转图片一次只处理第一份（" +
          (files[0] ? files[0].name : "") + "）";
      hint.appendChild(p);
      ul.appendChild(hint);
    }
    $("btn-cv").disabled = busy || files.length < 1;
  }

  var OK_ICON = '<svg class="f-icon ok" viewBox="0 0 24 24" aria-hidden="' +
    'true"><path fill="currentColor" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 ' +
    '0-20zm-1.2 14.6-4-4 1.7-1.7 2.3 2.3 5-5 1.7 1.7-6.7 6.7z"/></svg>';

  function addResult(name, token) {
    var card = $("cv-result-card");
    card.hidden = false;
    var ul = $("cv-results");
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
    body.appendChild(nm);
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

  $("btn-cv").addEventListener("click", function () {
    if (files.length < 1 || busy) return;
    var fd = new FormData();
    var path, n;
    if (mode === "compress") {
      path = "/api/pdf/compress";
      n = files.length;
      files.forEach(function (f) { fd.append("files", f, f.name); });
      fd.append("level", level);
    } else {
      path = "/api/pdf/toimg";
      n = 1;
      fd.append("files", files[0], files[0].name);
      fd.append("fmt", imgFmt);
      fd.append("dpi", dpi);
    }
    busy = true;
    $("btn-cv").disabled = true;
    setBanner("");
    setStatus("正在处理…");
    api(path, { method: "POST", body: fd }).then(
      function (res) {
        (res.files || []).forEach(function (f0) { addResult(f0.name, f0.token); });
        if (res.zip_token)
          addResult("全部打包.zip", res.zip_token);
        var msg;
        if (mode === "compress") {
          msg = "压缩完成：" + res.n + " 份，体积 " +
                fmtSize(res.in_bytes) + " → " + fmtSize(res.out_bytes) +
                "（省 " + res.saved_pct + "%）。" +
                (res.fails && res.fails.length ?
                 "另有 " + res.fails.length + " 份失败。" : "");
        } else {
          msg = "转图完成：" + res.n + " 页。";
        }
        setStatus(msg);
        setBanner(msg, "ok");
        busy = false;
        render();
      }, function (e) {
        setStatus("处理失败：" + e.message);
        setBanner("处理失败：" + e.message, "bad");
        busy = false;
        render();
      });
  });

  $("btn-cv-clear").addEventListener("click", function () {
    if (busy) return;
    files = [];
    render();
    setStatus("已清空。");
  });

  render();
})();
