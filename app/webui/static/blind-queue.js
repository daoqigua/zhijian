/* 纸间 · 300 条严格第一轮盲审。前端不读取模型字段。 */
"use strict";

(function () {
  var $ = function (id) { return document.getElementById(id); };
  var BASIS_PREFIX = "已对照整页与匿名裁图";
  var data = null;
  var rows = [];
  var current = 0;
  var zoom = 1;
  var saving = false;

  function csrf() {
    var meta = document.querySelector("meta[name=csrf-token]");
    return meta ? meta.content : "";
  }

  function api(path, opts) {
    opts = opts || {};
    if (opts.method && opts.method.toUpperCase() === "POST") {
      opts.headers = Object.assign({}, opts.headers || {}, {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf()
      });
    }
    return fetch(path, opts).then(function (response) {
      return response.json().then(function (payload) {
        if (!response.ok) {
          var error = new Error(payload.error || ("HTTP " + response.status));
          error.status = response.status;
          throw error;
        }
        return payload;
      }, function () {
        throw new Error("HTTP " + response.status);
      });
    });
  }

  function setText(id, text) {
    $(id).textContent = text;
  }

  function setLoadState(text, tone) {
    var node = $("blind-load-state");
    node.textContent = text || "";
    node.className = "blind-load-state" + (tone ? " is-" + tone : "");
  }

  function setSaveState(text, tone) {
    var node = $("blind-save-status");
    node.textContent = text;
    node.className = "blind-save-status" + (tone ? " is-" + tone : "");
  }

  function shortRevision(value) {
    return value ? "队列修订 " + value.slice(0, 12) : "队列未加载";
  }

  function reviewerValue() {
    return $("blind-reviewer").value.trim();
  }

  function rememberReviewer() {
    try {
      localStorage.setItem("zhijian-blind-reviewer", reviewerValue());
    } catch (e) {}
  }

  function restoredReviewer() {
    try {
      return localStorage.getItem("zhijian-blind-reviewer") ||
        localStorage.getItem("zhijian-reviewer") || "";
    } catch (e) {
      return "";
    }
  }

  function localTime(value) {
    if (!value) return "";
    var parsed = new Date(value);
    if (isNaN(parsed.getTime())) return value;
    try {
      return parsed.toLocaleString("zh-CN", {hour12: false});
    } catch (e) {
      return value;
    }
  }

  function basisNote(row) {
    var basis = (row.review_basis || "").trim();
    if (!basis) return "";
    if (basis.indexOf(BASIS_PREFIX) === 0) {
      return basis.slice(BASIS_PREFIX.length).replace(/^[；;]\s*/, "")
        .replace(/^补充：/, "");
    }
    return basis;
  }

  function rowState(row) {
    if (!row.reviewed) return "待审核";
    if (!row.first_pass_ready) return "已记录 · 待补录";
    return "已保存 · 第一轮";
  }

  function rowStateClass(row) {
    if (!row.reviewed) return "";
    if (row.boundary_decision === "unresolved") return "is-unresolved";
    return "is-done";
  }

  function trialReviewed() {
    return rows.slice(0, data.trial_total).filter(function (row) {
      return row.first_pass_ready;
    }).length;
  }

  function allTrialReviewed() {
    return data && data.trial_total > 0 && trialReviewed() === data.trial_total;
  }

  function renderStats() {
    var summary = data.summary;
    var pct = summary.total ? Math.floor(summary.first_pass_ready / summary.total * 100) : 0;
    $("blind-progress-bar").style.width = pct + "%";
    setText("blind-progress-text",
      "第一轮符合解盲条件 " + summary.first_pass_ready + " / " + summary.total + "（" + pct + "%）");
    setText("blind-progress-sub",
      "已记录 " + summary.reviewed + " · 待补录 " + summary.needs_follow_up +
      " · 试审达标 " + summary.trial_ready + " / " + summary.trial_total +
      " · 待审核 " + summary.pending + " · 第二轮保持锁定");
    setText("blind-reviewed", summary.reviewed);
    setText("blind-total", summary.total);
    setText("blind-pending", summary.pending);
    setText("blind-trial", summary.trial_reviewed);
    setText("blind-trial-total", summary.trial_total);
    setText("blind-complete", summary.complete);
    setText("blind-unresolved", summary.unresolved);
    setText("blind-revision", shortRevision(data.revision));
  }

  function populateJump() {
    var select = $("blind-jump");
    select.innerHTML = "";
    rows.forEach(function (row, index) {
      var option = document.createElement("option");
      option.value = String(index);
      option.textContent = row.review_id + " · 第 " + row.page + " 页 · " +
        (row.reviewed ? "已保存" : "待审核");
      select.appendChild(option);
    });
    select.disabled = false;
  }

  function refreshJumpLabel(index) {
    var option = $("blind-jump").options[index];
    if (!option) return;
    var row = rows[index];
    option.textContent = row.review_id + " · 第 " + row.page + " 页 · " +
      (row.reviewed ? "已保存" : "待审核");
  }

  function setImage(prefix, url, emptyText, altText) {
    var image = $(prefix + "-image");
    var empty = $(prefix + "-empty");
    image.hidden = true;
    image.removeAttribute("src");
    empty.hidden = false;
    empty.textContent = "正在加载" + altText + "…";
    image.onload = function () {
      image.hidden = false;
      empty.hidden = true;
    };
    image.onerror = function () {
      image.hidden = true;
      empty.hidden = false;
      empty.textContent = altText + "加载失败，请刷新或查看服务日志。";
    };
    image.alt = altText;
    image.src = url;
  }

  function applyZoom() {
    $("blind-page-image").style.width = Math.round(zoom * 100) + "%";
    setText("blind-zoom-label", Math.round(zoom * 100) + "%");
  }

  function renderFields(row) {
    $("blind-reviewer").value = reviewerValue() || restoredReviewer();
    $("blind-reading").value = row.source_reading || "";
    $("blind-formula-type").value = row.formula_type || "";
    $("blind-boundary").value = row.boundary_decision || "";
    $("blind-attest").checked = false;
    $("blind-basis-note").value = basisNote(row);
    $("blind-modify").disabled = !row.reviewed || saving;
  }

  function render(index) {
    if (!data || !rows.length) return;
    current = Math.max(0, Math.min(index, rows.length - 1));
    var row = rows[current];
    $("blind-jump").value = String(current);
    setText("blind-anon-id", row.review_id);
    setText("blind-meta-id", row.review_id);
    setText("blind-meta-page", "第 " + row.page + " 页");
    setText("blind-meta-reviewer",
      row.reviewed && row.reviewer ? "审核者 " + row.reviewer : "审核者 —");
    setText("blind-page-title", "第 " + row.page + " 页");
    setText("blind-meta-saved",
      row.reviewed ? "保存于 " + localTime(row.locked_at) : "尚未保存");

    var state = $("blind-record-state");
    state.textContent = rowState(row);
    state.className = "blind-record-state " + rowStateClass(row);

    var trial = $("blind-trial-badge");
    trial.hidden = current >= data.trial_total;
    if (!trial.hidden) {
      trial.textContent = "试审 " + (current + 1) + " / " + data.trial_total;
    }

    var pageUrl = "/api/blind-queue/page/" + encodeURIComponent(row.review_id);
    var cropUrl = "/api/blind-queue/crop/" + encodeURIComponent(row.review_id);
    var contextUrl = "/api/blind-queue/context/" + encodeURIComponent(row.review_id);
    setImage("blind-page", pageUrl, "来源页", "来源 PDF 页面");
    setImage("blind-crop", cropUrl, "匿名裁图", "匿名公式裁图");
    setImage("blind-context", contextUrl, "上下文块", "匿名上下文裁片");
    $("blind-page-open").href = pageUrl;
    applyZoom();
    renderFields(row);

    $("blind-prev").disabled = current <= 0 || saving;
    $("blind-next").disabled = current >= rows.length - 1 || saving;
    $("blind-next-pending").disabled = saving;
    $("blind-confirm").disabled = saving;
    $("blind-unable").disabled = saving;
    $("blind-reviewer").disabled = saving;
    $("blind-reading").disabled = saving;
    $("blind-formula-type").disabled = saving;
    $("blind-boundary").disabled = saving;
    $("blind-attest").disabled = saving;
    $("blind-basis-note").disabled = saving;
  }

  function firstPending() {
    for (var i = 0; i < rows.length; i++) {
      if (!rows[i].first_pass_ready) return i;
    }
    return 0;
  }

  function nextPending(from) {
    for (var step = 1; step <= rows.length; step++) {
      var index = (from + step) % rows.length;
      if (!rows[index].first_pass_ready) return index;
    }
    return -1;
  }

  function validate(action) {
    if (!reviewerValue()) {
      setSaveState("请先填写审核者。", "bad");
      $("blind-reviewer").focus();
      return null;
    }
    if (!$( "blind-attest").checked) {
      setSaveState("请先勾选“已对照整页与匿名裁图”。", "bad");
      $("blind-attest").focus();
      return null;
    }
    var reading = $("blind-reading").value.trim();
    var formulaType = $("blind-formula-type").value;
    var boundary = $("blind-boundary").value;
    var note = $("blind-basis-note").value.trim();
    if (action !== "unable") {
      if (!reading) {
        setSaveState("请按裁图填写来源读数；确认不是判定模型正确。", "bad");
        $("blind-reading").focus();
        return null;
      }
      if (formulaType !== "inline" && formulaType !== "display" &&
          formulaType !== "ambiguous") {
        setSaveState("请选择行内、独立或含混公式类型。", "bad");
        $("blind-formula-type").focus();
        return null;
      }
      if (boundary !== "complete" && boundary !== "partial" &&
          boundary !== "multiple_formulas") {
        setSaveState("请选择边界完整、局部裁片或包含多个公式。", "bad");
        $("blind-boundary").focus();
        return null;
      }
    }
    var basis = BASIS_PREFIX + (note ? "；补充：" + note : "");
    return {
      action: action,
      reviewer: reviewerValue(),
      source_reading: action === "unable" ? "" : reading,
      formula_type: action === "unable" ? "unreadable" : formulaType,
      boundary_decision: action === "unable" ? "unresolved" : boundary,
      review_basis: basis,
      expected_revision: data.revision
    };
  }

  function save(action) {
    if (!data || saving) return;
    var payload = validate(action);
    if (!payload) return;
    var row = rows[current];
    saving = true;
    setSaveState("正在保存 " + row.review_id + "…", "");
    render(current);
    api("/api/blind-queue/" + encodeURIComponent(row.review_id) + "/review", {
      method: "POST",
      body: JSON.stringify(payload)
    }).then(function (result) {
      saving = false;
      data.revision = result.revision;
      data.summary = result.summary;
      rows[current] = result.row;
      renderStats();
      refreshJumpLabel(current);
      render(current);
      setSaveState(
        "已保存 " + result.row.review_id + " · 第 " + result.row.page +
        " 页 · " + localTime(result.saved_at) +
        (action === "unable" ? "；无法判断不会解锁第二轮。" : "。"),
        action === "unable" ? "warn" : "ok");
      if (action !== "unable" && current === data.trial_total - 1 &&
          allTrialReviewed()) {
        setLoadState(
          "20 条试审样本已全部保存。可点“下一条待审核”继续全量队列。", "ok");
        return;
      }
      var next = nextPending(current);
      if (next === -1) {
        setLoadState("300 条记录都已有审核状态；请复核“无法判断”项。", "ok");
        return;
      }
      window.setTimeout(function () {
        if (!saving) render(next);
      }, 450);
    }).catch(function (error) {
      saving = false;
      render(current);
      if (error.status === 409) {
        setSaveState("队列已被另一窗口更新，正在刷新后回到本条…", "warn");
        var target = row.review_id;
        load(target);
        return;
      }
      setSaveState("保存失败：" + error.message, "bad");
    });
  }

  function load(focusReviewId) {
    setLoadState("正在加载第一轮队列…", "");
    ["blind-confirm", "blind-modify", "blind-unable", "blind-prev",
     "blind-next", "blind-next-pending"].forEach(function (id) {
      $(id).disabled = true;
    });
    api("/api/blind-queue").then(function (payload) {
      data = payload;
      rows = payload.rows || [];
      if (!rows.length) throw new Error("队列没有记录");
      populateJump();
      $("blind-reviewer").value = restoredReviewer();
      renderStats();
      var index = firstPending();
      if (focusReviewId) {
        for (var i = 0; i < rows.length; i++) {
          if (rows[i].review_id === focusReviewId) { index = i; break; }
        }
      }
      render(index);
      setLoadState(
        allTrialReviewed()
          ? "20 条试审样本已全部保存。"
          : "队列已加载；建议先完成前 20 条试审。",
        "ok");
    }).catch(function (error) {
      setLoadState("加载失败：" + error.message + "。请刷新页面或检查队列文件。", "bad");
      $("blind-page-empty").textContent = "队列加载失败";
      $("blind-crop-empty").textContent = "队列加载失败";
    });
  }

  $("blind-reviewer").addEventListener("input", rememberReviewer);
  $("blind-prev").addEventListener("click", function () { render(current - 1); });
  $("blind-next").addEventListener("click", function () { render(current + 1); });
  $("blind-next-pending").addEventListener("click", function () {
    var next = nextPending(current);
    if (next === -1) {
      setLoadState("没有待审核记录；请复核已标记为无法判断的项。", "ok");
      return;
    }
    render(next);
  });
  $("blind-jump").addEventListener("change", function () {
    render(Number(this.value));
  });
  $("blind-zoom-in").addEventListener("click", function () {
    zoom = Math.min(2.4, Math.round((zoom + 0.15) * 100) / 100);
    applyZoom();
  });
  $("blind-zoom-out").addEventListener("click", function () {
    zoom = Math.max(0.6, Math.round((zoom - 0.15) * 100) / 100);
    applyZoom();
  });
  $("blind-confirm").addEventListener("click", function () { save("confirm"); });
  $("blind-modify").addEventListener("click", function () { save("modify"); });
  $("blind-unable").addEventListener("click", function () {
    $("blind-formula-type").value = "unreadable";
    $("blind-boundary").value = "unresolved";
    save("unable");
  });
  document.addEventListener("keydown", function (event) {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
      event.preventDefault();
      save("confirm");
    }
  });

  load();
})();
