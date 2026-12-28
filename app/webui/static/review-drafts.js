"use strict";

(function () {
  var $ = function (id) { return document.getElementById(id); };
  var rows = [];
  var currentId = "";
  var revision = "";
  var saving = false;

  function csrf() {
    var meta = document.querySelector("meta[name=csrf-token]");
    return meta ? meta.content : "";
  }

  function request(path, body) {
    var options = body === undefined ? {} : {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-CSRF-Token": csrf()},
      body: JSON.stringify(body)
    };
    return fetch(path, options).then(function (response) {
      return response.json().then(function (payload) {
        if (!response.ok) {
          var error = new Error(payload.error || ("HTTP " + response.status));
          error.status = response.status;
          throw error;
        }
        return payload;
      });
    });
  }

  function setStatus(text, tone) {
    $("draft-status").textContent = text || "";
    $("draft-status").className = "draft-status" + (tone ? " is-" + tone : "");
  }

  function eligible(row) {
    var filter = $("draft-filter").value;
    var status = row.aux_status || "empty";
    if (filter === "all") return true;
    if (filter === "empty") return status === "empty";
    if (filter === "confirmed") return status === "confirmed" || status === "unable";
    if (filter === "rereview") return status === "needs_rereview";
    return status === "draft";
  }

  function buildList() {
    var list = $("draft-list-items");
    list.textContent = "";
    rows.filter(eligible).forEach(function (row) {
      var button = document.createElement("button");
      button.type = "button";
      button.className = "draft-list-item" + (row.review_id === currentId ? " is-current" : "");
      var title = document.createElement("strong");
      title.textContent = row.review_id + " · p." + row.page;
      var label = document.createElement("span");
      label.textContent = row.strict_reviewed ? "严格盲审已完成" : {
        draft: "AI 草稿待核对",
        needs_rereview: "已暂停 · 必须重审",
        confirmed: "辅助复核已确认",
        unable: "人工确认无法判断",
        empty: "尚无草稿"
      }[row.aux_status || "empty"];
      if (row.strict_reviewed) label.textContent = "严格盲审已完成";
      button.appendChild(title);
      button.appendChild(label);
      button.disabled = row.strict_reviewed;
      button.addEventListener("click", function () { selectRow(row.review_id); });
      list.appendChild(button);
    });
    if (!list.children.length) {
      var empty = document.createElement("p");
      empty.className = "draft-list-empty";
      empty.textContent = "此筛选下没有记录。";
      list.appendChild(empty);
    }
  }

  function selectRow(reviewId) {
    var row = rows.find(function (item) { return item.review_id === reviewId; });
    if (!row) return;
    currentId = reviewId;
    $("draft-review-id").textContent = reviewId + " · 第 " + row.page + " 页" +
      (row.strict_reviewed ? " · 已有严格盲审记录（只读）" : "");
    $("draft-editor").hidden = false;
    $("draft-reading").value = row.source_reading || "";
    $("draft-type").value = row.formula_type || "display";
    $("draft-boundary").value = row.boundary_decision || "partial";
    $("draft-note").value = row.note || "";
    $("draft-reviewer").value = "";
    $("draft-page-image").src = "/api/blind-queue/page/" + encodeURIComponent(reviewId);
    $("draft-crop-image").src = "/api/blind-queue/crop/" + encodeURIComponent(reviewId);
    var readOnly = row.strict_reviewed || row.status === "confirmed" || row.status === "unable";
    $("draft-reading").disabled = readOnly;
    $("draft-type").disabled = readOnly;
    $("draft-boundary").disabled = readOnly;
    $("draft-note").disabled = readOnly;
    $("draft-reviewer").disabled = readOnly;
    ["draft-save", "draft-confirm", "draft-unable"].forEach(function (id) {
      $(id).disabled = readOnly;
    });
    $("draft-rereview-attest").hidden = !row.needs_rereview || readOnly;
    $("draft-rereview-attest-check").checked = row.rereview_checked === true;
    setStatus(row.strict_reviewed ? "此条只读：不修改严格盲审记录。" : row.needs_rereview ? "警告：旧草稿待复核。可编辑并暂存；确认前必须重新对照原页与目标裁图。" : (row.status === "confirmed" || row.status === "unable") ? "此条辅助复核已确认，只读保留。" : "草稿尚未写入；点击“暂存草稿”后才会保存。", row.strict_reviewed || row.status === "confirmed" || row.status === "unable" || row.needs_rereview ? "warn" : "");
    buildList();
  }

  function payload(status) {
    return {
      review_id: currentId,
      expected_revision: revision,
      source_reading: $("draft-reading").value.trim(),
      formula_type: $("draft-type").value,
      boundary_decision: $("draft-boundary").value,
      note: $("draft-note").value.trim(),
      status: status || "draft",
      rereview_checked: $("draft-rereview-attest-check").checked
    };
  }

  function save(action) {
    if (!currentId || saving) return;
    var body = payload(action === "save" ? "draft" : action);
    var selected = rows.find(function (row) { return row.review_id === currentId; });
    if (selected && (selected.strict_reviewed || selected.status === "confirmed" || selected.status === "unable")) {
      setStatus("该记录已完成复核，不能再次覆盖。", "warn");
      return;
    }
    if (selected && selected.needs_rereview && action !== "save" && !$("draft-rereview-attest-check").checked) {
      setStatus("这是隔离旧草稿。请先逐项对照原页与目标裁图并勾选下方声明，再确认。", "bad");
      $("draft-rereview-attest-check").focus();
      return;
    }
    if (!body.source_reading) {
      setStatus("先填写可读到的公式；无法辨认可使用“无法判断”。", "bad");
      return;
    }
    if (action === "confirm" || action === "unable") {
      body.reviewer = $("draft-reviewer").value.trim();
      if (!body.reviewer) {
        setStatus("请由实际核对者填写姓名；AI 草稿不会代填。", "bad");
        $("draft-reviewer").focus();
        return;
      }
      if (action === "confirm" && (body.formula_type === "unreadable" || body.boundary_decision === "unresolved")) {
        setStatus("无法辨认或边界未决不能作为明确读数确认，请选择“无法判断”。", "bad");
        return;
      }
      if (action === "unable") {
        body.source_reading = "无法判断";
        body.formula_type = "unreadable";
        body.boundary_decision = "unresolved";
      }
    }
    saving = true;
    setStatus(action === "save" ? "正在暂存草稿…" : "正在写入独立辅助复核记录…", "");
    request("/api/ai-review-drafts/" + action, body).then(function () {
      return request("/api/ai-review-drafts");
    }).then(function (data) {
      revision = data.revision;
      rows = data.rows;
      $("draft-count").textContent = data.draft_count;
      $("draft-confirmed-count").textContent = data.confirmed_count;
      $("draft-count-inline").textContent = data.draft_count;
      $("draft-confirmed-inline").textContent = data.confirmed_count;
      $("draft-rereview-count").textContent = data.rereview_count;
      saving = false;
      buildList();
      selectRow(currentId);
      setStatus(action === "save" ? "草稿已暂存。刷新后可恢复，尚未计入审核。" : "人工辅助复核已记录在独立文件，未改动严格盲审统计。", "ok");
    }).catch(function (error) {
      saving = false;
      setStatus("操作失败：" + error.message + "。请刷新草稿箱后重试。", error.status === 409 ? "warn" : "bad");
    });
  }

  function quarantineUnconfirmed() {
    if (!window.confirm("将213条尚未由你确认的 AI 草稿统一暂停并标为需重审？3条已确认记录和严格盲审队列不会更改。")) return;
    if (saving) return;
    saving = true;
    request("/api/ai-review-drafts/quarantine", {
      expected_revision: revision,
      reason: "用户指出 CONTENT-0088 目标裁图仅为截断片段，批量 AI 草稿存在相邻公式错配风险；全部未确认草稿暂停并需人工重审。"
    }).then(function () { return request("/api/ai-review-drafts"); }).then(function (data) {
      saving = false;
      rows = data.rows;
      revision = data.revision;
      $("draft-count").textContent = data.draft_count;
      $("draft-confirmed-count").textContent = data.confirmed_count;
      $("draft-count-inline").textContent = data.draft_count;
      $("draft-confirmed-inline").textContent = data.confirmed_count;
      $("draft-rereview-count").textContent = data.rereview_count;
      $("draft-filter").value = "rereview";
      buildList();
      var first = rows.find(function (row) { return row.needs_rereview; });
      if (first) selectRow(first.review_id);
      setStatus("未确认草稿已暂停；请按原页与目标裁图逐条重做。已确认记录未改动。", "warn");
    }).catch(function (error) {
      saving = false;
      setStatus("隔离失败：" + error.message, "bad");
    });
  }

  function load() {
    request("/api/ai-review-drafts").then(function (data) {
      rows = data.rows;
      revision = data.revision;
      var pending = data.total - data.strict_reviewed;
      $("blind-reviewed").textContent = data.strict_reviewed;
      $("blind-total").textContent = data.total;
      $("blind-pending").textContent = pending;
      $("blind-progress-text").textContent = "严格盲审已完成 " + data.strict_reviewed + " / " + data.total;
      $("blind-progress-sub").textContent = "AI 草稿与人工辅助复核单独存储，不计入独立盲审统计。";
      $("blind-progress-bar").style.width = (data.total ? Math.round(data.strict_reviewed / data.total * 100) : 0) + "%";
      $("draft-current-summary").textContent = "剩余 " + pending + " 条待核对";
      $("blind-revision").textContent = "独立盲审数据只读";
      $("draft-count").textContent = data.draft_count;
      $("draft-confirmed-count").textContent = data.confirmed_count;
      $("draft-count-inline").textContent = data.draft_count;
      $("draft-confirmed-inline").textContent = data.confirmed_count;
      $("draft-rereview-count").textContent = data.rereview_count;
      if (data.rereview_count > 0) $("draft-filter").value = "rereview";
      buildList();
      var firstDraft = rows.find(function (row) { return row.needs_rereview; }) ||
        rows.find(function (row) { return row.status === "draft"; });
      var firstPending = rows.find(function (row) { return !row.strict_reviewed; });
      if (firstDraft || firstPending) selectRow((firstDraft || firstPending).review_id);
    }).catch(function (error) {
      setStatus("草稿箱加载失败：" + error.message, "bad");
    });
  }

  $("draft-filter").addEventListener("change", buildList);
  $("draft-save").addEventListener("click", function () { save("save"); });
  $("draft-confirm").addEventListener("click", function () { save("confirm"); });
  $("draft-unable").addEventListener("click", function () { save("unable"); });
  $("draft-quarantine").addEventListener("click", quarantineUnconfirmed);
  load();
})();
