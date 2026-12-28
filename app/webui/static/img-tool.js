/* 工具三: 图片批量处理 —— 压缩 / 转格式 / 改尺寸(最长边)。 */
"use strict";

(function () {
  var $ = function (id) { return document.getElementById(id); };
  var files = [];
  var fmt = "keep";
  var busy = false;
  var IMG_RE = /\.(jpe?g|png|webp|bmp|tiff?)$/i;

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

  function setStatus(t) { $("img-status").textContent = t; }
  function setBanner(text, tone) {
    var b = $("img-banner");
    if (!text) { b.hidden = true; return; }
    b.hidden = false;
    b.textContent = text;
    b.className = "banner" + (tone ? " tone-" + tone : "");
  }

  // 输出格式分段
  Array.prototype.forEach.call(
      document.querySelectorAll("[data-ifmt]"), function (btn) {
    btn.addEventListener("click", function () {
      fmt = btn.dataset.ifmt;
      Array.prototype.forEach.call(
          document.querySelectorAll("[data-ifmt]"), function (b) {
        var on = b === btn;
        b.classList.toggle("is-on", on);
        b.setAttribute("aria-checked", on ? "true" : "false");
      });
    });
  });

  // 拖放 / 选择
  function addFiles(list) {
    var n0 = files.length;
    for (var i = 0; i < list.length; i++) {
      var f = list[i];
      if (!f.name || !IMG_RE.test(f.name)) continue;
      if (f.name.indexOf("~$") === 0) continue;
      var dup = false;
      for (var k = 0; k < files.length; k++) {
        if (files[k].name === f.name && files[k].size === f.size) {
          dup = true; break;
        }
      }
      if (!dup) files.push(f);
    }
    if (files.length === n0) { setStatus("没有新的图片可添加。"); return; }
    render();
    setStatus("已添加 " + (files.length - n0) + " 张，共 " + files.length +
              " 张。点「开始处理」。");
  }

  var drop = $("img-drop");
  var pick = $("img-pick");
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
  $("img-pick-btn").addEventListener("click", function (ev) {
    ev.stopPropagation();
    pick.click();
  });
  pick.addEventListener("change", function () {
    addFiles(pick.files);
    pick.value = "";
  });

  var OK_ICON = '<svg class="f-icon ok" viewBox="0 0 24 24" aria-hidden="' +
    'true"><path fill="currentColor" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 ' +
    '0-20zm-1.2 14.6-4-4 1.7-1.7 2.3 2.3 5-5 1.7 1.7-6.7 6.7z"/></svg>';

  function render() {
    var ul = $("img-list");
    ul.textContent = "";
    $("img-empty").hidden = files.length > 0;
    $("img-title").textContent = "图片清单（" + files.length + "）";
    files.forEach(function (f, i) {
      var li = document.createElement("li");
      li.className = "file-row";
      var main = document.createElement("div");
      main.className = "file-main";
      main.insertAdjacentHTML("afterbegin",
          '<svg class="f-icon" viewBox="0 0 24 24" aria-hidden="true"><path ' +
          'fill="currentColor" d="M4 5h16a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H4a1 ' +
          '1 0 0 1-1-1V6a1 1 0 0 1 1-1zm1 12.5 4.5-5 3 3.5L15 13l4 4.5H5z"/></svg>');
      var body = document.createElement("div");
      body.className = "f-body";
      var nm = document.createElement("span");
      nm.className = "f-name";
      nm.textContent = f.name;
      var meta = document.createElement("div");
      meta.className = "f-meta";
      meta.textContent = fmtSize(f.size);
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
    $("btn-img").disabled = busy || files.length < 1;
  }

  function addResult(name, token, extra) {
    var card = $("img-result-card");
    card.hidden = false;
    var ul = $("img-results");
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

  $("btn-img").addEventListener("click", function () {
    if (files.length < 1 || busy) return;
    busy = true;
    $("btn-img").disabled = true;
    setBanner("");
    var fd = new FormData();
    files.forEach(function (f) { fd.append("files", f, f.name); });
    fd.append("format", fmt);
    fd.append("quality", $("img-quality").value || "80");
    fd.append("max_side", $("img-maxside").value || "0");
    setStatus("正在处理 " + files.length + " 张…");
    api("/api/img/process", { method: "POST", body: fd }).then(
      function (res) {
        (res.files || []).forEach(function (f0, i) {
          addResult(f0.name, f0.token,
                    fmtSize(res.in_bytes / res.n) + " → " +
                    fmtSize(res.out_bytes / res.n) + "（平均）");
        });
        if (res.zip_token)
          addResult("全部打包（" + res.n + " 张）.zip", res.zip_token,
                    "一键下载全部");
        var msg = "处理完成：" + res.n + " 张，体积 " +
                  fmtSize(res.in_bytes) + " → " + fmtSize(res.out_bytes) +
                  "（省 " + res.saved_pct + "%）。" +
                  (res.fails && res.fails.length ?
                   "另有 " + res.fails.length + " 张失败。" : "");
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

  $("btn-img-clear").addEventListener("click", function () {
    if (busy) return;
    files = [];
    render();
    setStatus("已清空。");
  });

  render();
})();
