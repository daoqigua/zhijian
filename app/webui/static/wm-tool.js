/* 工具四: PDF 水印 / 加密 / 解密。 */
"use strict";

(function () {
  var $ = function (id) { return document.getElementById(id); };
  var files = [];
  var mode = "watermark";       // watermark | encrypt | decrypt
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

  function setStatus(t) { $("wm-status").textContent = t; }
  function setBanner(text, tone) {
    var b = $("wm-banner");
    if (!text) { b.hidden = true; return; }
    b.hidden = false;
    b.textContent = text;
    b.className = "banner" + (tone ? " tone-" + tone : "");
  }

  var SUB = {
    watermark: { api: "/api/pdf/watermark", btn: "开始盖水印",
                 hint: "每页都会盖上同款斜角水印" },
    encrypt: { api: "/api/pdf/encrypt", btn: "开始加密",
               hint: "AES-256 加密， Word/WPS/手机都能打开" },
    decrypt: { api: "/api/pdf/decrypt", btn: "开始解密",
               hint: "明文重存一份，以后不用再输密码" }
  };

  // 三段切换
  Array.prototype.forEach.call(
      document.querySelectorAll("[data-wm]"), function (btn) {
    btn.addEventListener("click", function () {
      mode = btn.dataset.wm;
      Array.prototype.forEach.call(
          document.querySelectorAll("[data-wm]"), function (b) {
        var on = b === btn;
        b.classList.toggle("is-on", on);
        b.setAttribute("aria-checked", on ? "true" : "false");
      });
      $("wm-fields").hidden = mode !== "watermark";
      $("enc-fields").hidden = mode !== "encrypt";
      $("dec-fields").hidden = mode !== "decrypt";
      $("btn-wm").textContent = SUB[mode].btn;
      setStatus(SUB[mode].hint + "。");
    });
  });

  // 文件添加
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
              " 份。点「" + SUB[mode].btn + "」。");
  }

  var drop = $("wm-drop");
  var pick = $("wm-pick");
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
  $("wm-pick-btn").addEventListener("click", function (ev) {
    ev.stopPropagation();
    pick.click();
  });
  pick.addEventListener("change", function () {
    addFiles(pick.files);
    pick.value = "";
  });

  function render() {
    var ul = $("wm-list");
    ul.textContent = "";
    $("wm-empty").hidden = files.length > 0;
    $("wm-title").textContent = "文件清单（" + files.length + "）";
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
    $("btn-wm").disabled = busy || files.length < 1;
  }

  var OK_ICON = '<svg class="f-icon ok" viewBox="0 0 24 24" aria-hidden="' +
    'true"><path fill="currentColor" d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 ' +
    '0-20zm-1.2 14.6-4-4 1.7-1.7 2.3 2.3 5-5 1.7 1.7-6.7 6.7z"/></svg>';

  function addResult(name, token) {
    var card = $("wm-result-card");
    card.hidden = false;
    var ul = $("wm-results");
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

  $("btn-wm").addEventListener("click", function () {
    if (files.length < 1 || busy) return;
    var fd = new FormData();
    files.forEach(function (f) { fd.append("files", f, f.name); });
    if (mode === "watermark") {
      fd.append("text", $("wm-text").value.trim());
      fd.append("opacity", $("wm-opacity").value || "15");
      fd.append("angle", $("wm-angle").value || "45");
      fd.append("size", $("wm-size").value || "36");
    } else if (mode === "encrypt") {
      var pw = $("enc-pw").value;
      if (pw.length < 1) { setStatus("请填写打开密码。"); return; }
      if (pw !== $("enc-pw2").value) {
        setStatus("两次输入的密码不一致，请重填。");
        setBanner("两次输入的密码不一致。", "bad");
        return;
      }
      fd.append("user_pw", pw);
      fd.append("owner_pw", $("enc-owner").value);
    } else {
      fd.append("pw", $("dec-pw").value);
    }
    busy = true;
    $("btn-wm").disabled = true;
    setBanner("");
    setStatus("正在处理 " + files.length + " 份…");
    api(SUB[mode].api, { method: "POST", body: fd }).then(
      function (res) {
        (res.files || []).forEach(function (f0) {
          addResult(f0.name, f0.token);
        });
        var msg = "处理完成：" + res.n + " 份。" +
                  (res.fails && res.fails.length ?
                   "另有 " + res.fails.length + " 份失败（见下方状态）。" : "");
        setStatus(msg + (res.fails && res.fails.length ?
                         " 失败原因: " + res.fails.join("；") : ""));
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

  $("btn-wm-clear").addEventListener("click", function () {
    if (busy) return;
    files = [];
    render();
    setStatus("已清空。");
  });

  $("btn-wm").textContent = SUB[mode].btn;   // 初始按钮文案与默认模式对齐
  render();
})();
