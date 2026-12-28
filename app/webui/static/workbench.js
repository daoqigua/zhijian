/* 纸间公式人工审核工作台。状态保存在本机任务资产目录，前端只负责交互。 */
"use strict";

(function () {
  var $ = function (id) { return document.getElementById(id); };
  var state = null;
  var jobId = "";
  var currentIndex = 0;
  var filtered = [];
  var busy = false;
  var blindMode = false;
  var blindBoxes = [];
  var pageIndex = 0;
  var zoom = 1;
  var dragStart = null;
  var falseDetectionIds = [];
  var acceptedUnmatchedModelIds = [];
  var pageState = null;
  var pendingPreview = null;

  var STATUS_LABELS = {
    pending: "待审核",
    human_approved: "人工确认正确",
    human_rejected: "人工确认错误",
    human_corrected: "人工修改",
    unresolved: "无法判断",
    skipped: "已跳过"
  };

  function api(path, opts) {
    opts = opts || {};
    if (opts.method && opts.method.toUpperCase() === "POST") {
      opts.headers = Object.assign({}, opts.headers || {},
        {"X-CSRF-Token": document.querySelector("meta[name=csrf-token]").content});
    }
    return fetch(path, opts).then(function (response) {
      return response.json().then(function (data) {
        if (!response.ok) {
          var error = new Error(data.error || ("HTTP " + response.status));
          error.status = response.status;
          throw error;
        }
        return data;
      }, function () { throw new Error("HTTP " + response.status); });
    });
  }

  function setStatus(text, tone) {
    $("wb-status").textContent = text;
    $("wb-status").className = "wb-status" + (tone ? " tone-" + tone : "");
  }

  function setPageImage(url) {
    var image = $("wb-page-image");
    var empty = $("wb-page-empty");
    if (!url) {
      image.hidden = true;
      image.removeAttribute("src");
      empty.hidden = false;
      empty.textContent = "请选择已完成的高质量重建任务";
      return;
    }
    image.hidden = true;
    empty.hidden = false;
    empty.textContent = "正在加载 PDF 页面…";
    image.onload = function () {
      image.hidden = false;
      empty.hidden = true;
    };
    image.onerror = function () {
      image.hidden = true;
      empty.hidden = false;
      empty.textContent = "PDF 页面加载失败，请检查任务文件或服务日志。";
      setStatus("PDF 页面加载失败。", "bad");
    };
    image.src = url;
  }

  function setFormulaImage(url) {
    var image = $("wb-formula-image");
    if (!url) {
      image.hidden = true;
      image.removeAttribute("src");
      return;
    }
    image.hidden = false;
    image.onerror = function () {
      image.hidden = true;
      setStatus("当前公式裁图加载失败。", "warn");
    };
    image.src = url;
  }

  function setRecordActionsEnabled(enabled) {
    ["wb-approve", "wb-reject", "wb-correct", "wb-unresolved", "wb-skip",
     "wb-undo", "wb-record-prev", "wb-record-next"].forEach(function (id) {
      $(id).disabled = !enabled;
    });
  }

  function clearWorkbenchView(message) {
    state = null;
    pageState = null;
    document.querySelector("#pane-workbench").classList.remove("is-blind-first-pass");
    filtered = [];
    currentIndex = 0;
    $("wb-progress").textContent = "选择任务后显示审核进度";
    $("wb-progress-bar").style.width = "0%";
    $("wb-source-hash").textContent = "—";
    $("wb-formula-title").textContent = "未选择公式";
    $("wb-formula-id").textContent = "—";
    $("wb-formula-page").textContent = "—";
    $("wb-confidence").textContent = "—";
    $("wb-review-state").textContent = "待审核";
    $("wb-latex").value = "";
    $("wb-candidates").textContent = "";
    $("wb-history").textContent = "尚无审核历史";
    $("wb-page-label").textContent = "未选择任务";
    $("wb-page-overlay").textContent = "";
    $("wb-download-word").hidden = true;
    setRecordActionsEnabled(false);
    ["wb-prev-page", "wb-next-page", "wb-zoom-in", "wb-zoom-out",
     "wb-blind-mode", "wb-blind-save", "wb-comparison-save",
     "wb-blind-reveal", "wb-export-word"].forEach(function (id) {
      $(id).disabled = true;
    });
    setPageImage("");
    setFormulaImage("");
    renderPreview("");
    setStatus(message || "请选择待审核文件。");
  }

  function reviewer() {
    var value = $("wb-reviewer").value.trim();
    if (!value) {
      setStatus("请先填写审核者。", "bad");
      $("wb-reviewer").focus();
      return null;
    }
    try { localStorage.setItem("zhijian-reviewer", value); } catch (e) {}
    return value;
  }

  function populateJobs() {
    api("/api/status").then(function (snapshot) {
      var select = $("wb-job");
      var selected = select.value;
      select.textContent = "";
      var placeholder = document.createElement("option");
      placeholder.value = "";
      placeholder.textContent = "请选择已完成的高质量重建任务";
      select.appendChild(placeholder);
      Object.keys(snapshot.items || {}).forEach(function (id) {
        var item = snapshot.items[id];
        if (item.pipeline !== "semantic" || !item.semantic_available ||
            item.state === "转换中" || item.semantic_busy) return;
        var option = document.createElement("option");
        option.value = id;
        option.textContent = item.name;
        select.appendChild(option);
      });
      if (selected) select.value = selected;
      if (select.options.length <= 1 && !jobId) {
        clearWorkbenchView("暂无可审核的高质量重建任务。请先在“高质量重建（试验）”中完成一份文件。");
      }
    }).catch(function (error) { setStatus("读取任务失败：" + error.message, "bad"); });
  }

  function filterQuery() {
    var value = $("wb-filter").value;
    if (!value) return "";
    if (value === "kind:inline") return "?kind=inline";
    if (value === "kind:display") return "?kind=display";
    if (value === "kind:complex") return "?kind=complex";
    if (value === "mismatch") return "?mismatch=1";
    if (value === "low") return "?low_confidence=1";
    return "?status=" + encodeURIComponent(value);
  }

  function load() {
    if (!jobId) return Promise.resolve();
    return api("/api/workbench/" + jobId + filterQuery()).then(function (data) {
      state = data;
      setStatus("审核任务已加载；审核记录只保存在本机。");
      filtered = data.records || [];
      if (currentIndex >= filtered.length) currentIndex = Math.max(0, filtered.length - 1);
      renderProgress();
      renderRecords();
      ["wb-prev-page", "wb-next-page", "wb-zoom-in", "wb-zoom-out",
       "wb-blind-mode", "wb-blind-save", "wb-comparison-save",
       "wb-blind-reveal"].forEach(function (id) {
        $(id).disabled = false;
      });
      var resume = data.page_reviews || {};
      for (var index = 0; index < data.pages; index++) {
        if (!resume[String(index)] || !resume[String(index)].first_pass_locked) {
          pageIndex = index;
          break;
        }
      }
      renderPage();
      return data;
    }).catch(function (error) {
      setStatus(error.status === 409 ? "另一个窗口已更新审核数据，正在刷新。" :
        "读取审核工作台失败：" + error.message, "bad");
    });
  }

  function renderProgress() {
    if (!state) return;
    var p = state.progress || {};
    $("wb-progress").textContent =
      "总数：" + (p.total || 0) + "　已审核：" + (p.reviewed || 0) +
      "　正确：" + (p.approved || 0) + "　错误：" + (p.rejected || 0) +
      "　修改：" + (p.corrected || 0) + "　无法判断：" + (p.unresolved || 0) +
      "　待审核：" + (p.pending || 0) + "　完成率：" + (p.completion_rate || 0) + "%";
    $("wb-progress-bar").style.width = (p.completion_rate || 0) + "%";
    $("wb-source-hash").textContent = state.source_sha256 || "—";
    if (state.exports && state.exports.stale) {
      setStatus("审核数据已保存；Word 使用旧版本，请重新生成并核验。", "warn");
    }
    var download = $("wb-download-word");
    download.href = "/api/download/" + jobId;
    download.hidden = !(state.exports && !state.exports.stale);
  }

  function renderRecords() {
    setRecordActionsEnabled(filtered.length > 0);
    $("wb-record-position").textContent =
      filtered.length ? (currentIndex + 1) + " / " + filtered.length : "0 / 0";
    $("wb-record-prev").disabled = busy || !filtered.length;
    $("wb-record-next").disabled = busy || !filtered.length;
    if (!filtered.length) {
      $("wb-formula-title").textContent = "当前筛选没有公式";
      $("wb-formula-id").textContent = "—";
      $("wb-formula-page").textContent = "—";
      $("wb-review-state").textContent = "—";
      $("wb-latex").value = "";
      $("wb-candidates").textContent = "";
      setFormulaImage("");
      renderPreview("");
      renderOverlay();
      return;
    }
    var record = filtered[currentIndex];
    $("wb-formula-title").textContent = (record.inline ? "行内公式" : "独立公式") +
      " · " + (record.formula_id || "未命名");
    $("wb-formula-id").textContent = record.formula_id || "—";
    $("wb-formula-page").textContent = "第 " + (Number(record.page) + 1) + " 页";
    $("wb-confidence").textContent =
      typeof record.confidence === "number" ? record.confidence.toFixed(3) : "未提供";
    $("wb-review-state").textContent = STATUS_LABELS[record.review_status] || record.review_status;
    $("wb-review-state").dataset.status = record.review_status || "pending";
    $("wb-latex").value = record.final_latex || "";
    $("wb-error-type").value = record.error_type || "";
    setFormulaImage(record.crop_url || "");
    var candidates = $("wb-candidates");
    candidates.textContent = "";
    var primary = document.createElement("div");
    primary.className = "wb-candidate";
    primary.textContent = "主模型：" + (record.primary_latex || record.original_latex || "未提供");
    candidates.appendChild(primary);
    if (record.secondary_latex) {
      var secondary = document.createElement("div");
      secondary.className = "wb-candidate";
      secondary.textContent = "第二模型：" + record.secondary_latex;
      candidates.appendChild(secondary);
    }
    if (record.candidate_mismatch) {
      var diff = document.createElement("p");
      diff.className = "wb-diff";
      diff.textContent = "两个模型结果不一致，请优先对照原页。";
      candidates.appendChild(diff);
    }
    var history = record.revision_history || [];
    $("wb-history").textContent = history.length ?
      "审核历史：" + history.map(function (event) {
        return (event.action === "undo" ? "撤销" : STATUS_LABELS[event.new_status] || event.new_status) +
          " · " + (event.reviewer || "") + " · " + (event.at || "");
      }).join("；") : "尚无审核历史";
    pageIndex = Number(record.page) || 0;
    renderPage();
    renderOverlay();
    renderPreview($("wb-latex").value);
  }

  function renderPreview(latex) {
    var target = $("wb-preview");
    target.textContent = "";
    target.classList.remove("is-error");
    if (!String(latex || "").trim()) return;
    if (!window.katex) {
      target.textContent = "本地 KaTeX 未加载，无法预览。";
      return;
    }
    try {
      window.katex.render(String(latex || ""), target, {
        displayMode: true, throwOnError: true, strict: "error",
        trust: false, maxExpand: 1000, maxSize: 20
      });
    } catch (error) {
      target.textContent = "LaTeX 无法预览：" + error.message;
      target.classList.add("is-error");
    }
  }

  function renderPage() {
    if (!jobId || !state) {
      setPageImage("");
      return;
    }
    var pages = state ? Number(state.pages || 1) : 1;
    pageIndex = Math.max(0, Math.min(pages - 1, pageIndex));
    $("wb-page-label").textContent = "第 " + (pageIndex + 1) + " / " + pages + " 页";
    $("wb-prev-page").disabled = busy || pageIndex <= 0;
    $("wb-next-page").disabled = busy || pageIndex >= pages - 1;
    setPageImage("/api/workbench-page/" + jobId + "/" + pageIndex + "?v=" + state.revision);
    $("wb-page-stage").style.transform = "scale(" + zoom + ")";
    api("/api/workbench/" + jobId + "/page/" + pageIndex).then(function (page) {
      renderOverlay(page);
    }).catch(function (error) { setStatus("整页审核状态读取失败：" + error.message, "bad"); });
  }

  function renderOverlay(page) {
    if (!state) return;
    page = page || {
      first_pass_locked: Boolean(((state.page_reviews || {})[String(pageIndex)] || {}).first_pass_locked)
    };
    pageState = page;
    if (page.page_width && page.page_height) {
      $("wb-page-image").dataset.pdfWidth = page.page_width;
      $("wb-page-image").dataset.pdfHeight = page.page_height;
    }
    var overlay = $("wb-page-overlay");
    overlay.textContent = "";
    blindBoxes = page.blind_boxes || [];
    blindBoxes.forEach(function (box) { addBox(box.bbox, "wb-blind-box", box.token); });
    if (page.first_pass_locked) {
      falseDetectionIds = (page.false_detection_ids || []).slice();
      acceptedUnmatchedModelIds = (page.accepted_unmatched_model_ids || []).slice();
      (page.model_formulas || []).forEach(function (model) {
        if (model.bbox) {
          var className = "wb-model-box";
          if (current() && model.formula_id === current().formula_id) {
            className += " is-current";
          }
          if (falseDetectionIds.indexOf(model.formula_id) >= 0) {
            className += " is-false";
          }
          if (acceptedUnmatchedModelIds.indexOf(model.formula_id) >= 0) {
            className += " is-accepted";
          }
          addBox(model.bbox, className, model.formula_id);
        }
      });
      (page.unreviewed_model_ids || []).forEach(function (id) {
        var waiting = document.createElement("p");
        waiting.className = "wb-unreviewed";
        waiting.textContent = "待判定模型框：" + id;
        overlay.appendChild(waiting);
      });
      (page.missed_detection_tokens || []).forEach(function (token) {
        var missed = document.createElement("p");
        missed.className = "wb-missed";
        missed.textContent = "漏检候选：" + token;
        overlay.appendChild(missed);
      });
    }
    renderPageReviewControls();
  }

  function addBox(bbox, className, label) {
    if (!bbox || bbox.length !== 4) return;
    var image = $("wb-page-image");
    if (!image.naturalWidth || !image.naturalHeight) {
      image.addEventListener("load", function () { addBox(bbox, className, label); }, {once: true});
      return;
    }
    var pageWidth = Number(image.dataset.pdfWidth) || image.naturalWidth / 1.6;
    var pageHeight = Number(image.dataset.pdfHeight) || image.naturalHeight / 1.6;
    var box = document.createElement("div");
    box.className = className;
    box.title = label || "";
    box.dataset.formulaId = label || "";
    if (className.indexOf("wb-model-box") >= 0) {
      box.style.pointerEvents = "auto";
      box.addEventListener("click", function (event) {
        event.stopPropagation();
        if ($("wb-comparison-controls").hidden) return;
        var id = box.dataset.formulaId;
        if (!pageState ||
            (pageState.unmatched_model_ids || []).indexOf(id) < 0) {
          setStatus("该模型框已与首轮公式框匹配，不能标为误检。", "warn");
          return;
        }
        var falseIndex = falseDetectionIds.indexOf(id);
        var acceptedIndex = acceptedUnmatchedModelIds.indexOf(id);
        if ($("wb-comparison-action").value === "accepted") {
          if (acceptedIndex >= 0) acceptedUnmatchedModelIds.splice(acceptedIndex, 1);
          else {
            acceptedUnmatchedModelIds.push(id);
            if (falseIndex >= 0) falseDetectionIds.splice(falseIndex, 1);
          }
        } else {
          if (falseIndex >= 0) falseDetectionIds.splice(falseIndex, 1);
          else {
            falseDetectionIds.push(id);
            if (acceptedIndex >= 0) acceptedUnmatchedModelIds.splice(acceptedIndex, 1);
          }
        }
        box.classList.toggle("is-false", falseDetectionIds.indexOf(id) >= 0);
        box.classList.toggle("is-accepted", acceptedUnmatchedModelIds.indexOf(id) >= 0);
        renderComparisonSelection();
      });
    }
    box.style.left = (Number(bbox[0]) / pageWidth * 100) + "%";
    box.style.top = (Number(bbox[1]) / pageHeight * 100) + "%";
    box.style.width = (Math.max(0, Number(bbox[2]) - Number(bbox[0])) / pageWidth * 100) + "%";
    box.style.height = (Math.max(0, Number(bbox[3]) - Number(bbox[1])) / pageHeight * 100) + "%";
    $("wb-page-overlay").appendChild(box);
  }

  function renderPageReviewControls() {
    var locked = Boolean(pageState && pageState.first_pass_locked);
    document.querySelector("#pane-workbench").classList.toggle(
      "is-blind-first-pass", Boolean(blindMode && pageState && !locked));
    $("wb-blind-controls").hidden = !blindMode || locked;
    $("wb-comparison-controls").hidden = !blindMode || !locked;
    if (pageState && pageState.comparison_reviewed) {
      $("wb-blind-reveal").textContent = "已显示模型检测框";
    } else $("wb-blind-reveal").textContent = "显示模型检测框";
    renderComparisonSelection();
  }

  function renderComparisonSelection() {
    var unreviewedIds = (pageState && pageState.unreviewed_model_ids) || [];
    var waiting = unreviewedIds.filter(function (id) {
      return falseDetectionIds.indexOf(id) < 0 &&
        acceptedUnmatchedModelIds.indexOf(id) < 0;
    }).length;
    $("wb-comparison-selection").textContent =
      "真实公式：" + acceptedUnmatchedModelIds.length +
      "　误检：" + falseDetectionIds.length +
      "　待裁决：" + waiting;
  }

  function current() {
    return filtered[currentIndex] || null;
  }

  function saveStatus(status, latex, errorType) {
    if (!current() || busy) return;
    var who = reviewer();
    if (!who) return;
    busy = true;
    setStatus("正在保存审核记录…");
    api("/api/workbench/" + jobId + "/review", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        formula_id: current().formula_id, status: status,
        latex: latex || current().final_latex || current().original_latex,
        error_type: errorType || "", reviewer: who,
        expected_revision: state.revision
      })
    }).then(function (data) {
      state = data;
      filtered = data.records || filtered;
      busy = false;
      renderProgress();
      renderRecords();
      setStatus("审核已保存。", "ok");
    }).catch(function (error) {
      busy = false;
      setStatus(error.status === 409 ? "数据已在其他窗口更新，请重新载入后再保存。" :
        "保存失败：" + error.message, "bad");
    });
  }

  function undo() {
    if (!current() || busy) return;
    var who = reviewer();
    if (!who) return;
    busy = true;
    api("/api/workbench/" + jobId + "/undo", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        formula_id: current().formula_id, reviewer: who,
        expected_revision: state.revision
      })
    }).then(function (data) {
      state = data; filtered = data.records || filtered; busy = false;
      renderProgress(); renderRecords(); setStatus("已撤销上一项操作，历史仍保留。", "ok");
    }).catch(function (error) {
      busy = false; setStatus("撤销失败：" + error.message, "bad");
    });
  }

  function nextRecord() {
    if (!filtered.length) return;
    currentIndex = (currentIndex + 1) % filtered.length;
    renderRecords();
  }

  function isEditable(target) {
    return Boolean(target && target.closest &&
      target.closest("textarea, input, select, [contenteditable=true]"));
  }

  function wbHandleShortcut(event) {
    if (!jobId || busy || isEditable(event.target) ||
        $("pane-workbench").hidden) return false;
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "z") {
      event.preventDefault(); undo(); return true;
    }
    if (event.key === "Enter") {
      event.preventDefault(); saveStatus("human_approved"); return true;
    }
    if (event.key === "e" || event.key === "E") {
      event.preventDefault(); saveStatus("human_rejected", null, $("wb-error-type").value); return true;
    }
    if (event.key === "m" || event.key === "M") {
      event.preventDefault(); $("wb-latex").focus(); return true;
    }
    if (event.key === "u" || event.key === "U") {
      event.preventDefault(); saveStatus("unresolved"); return true;
    }
    if (event.key === " ") {
      event.preventDefault(); nextRecord(); return true;
    }
    return false;
  }

  function saveBlind() {
    if (!state || busy) return;
    var who = reviewer();
    if (!who) return;
    busy = true;
    api("/api/workbench/" + jobId + "/page/" + pageIndex + "/review", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        phase: "blind", reviewer: who, expected_revision: state.revision,
        boxes: blindBoxes, page_fully_swept: true
      })
    }).then(function () {
      busy = false;
      setStatus("第一轮盲审已锁定；现在可以显示模型检测框进行对照。", "ok");
      return load();
    }).catch(function (error) {
      busy = false; setStatus("盲审保存失败：" + error.message, "bad");
    });
  }

  function saveComparison() {
    if (!state || busy || !pageState || !pageState.first_pass_locked) return;
    var who = reviewer();
    if (!who) return;
    busy = true;
    api("/api/workbench/" + jobId + "/page/" + pageIndex + "/review", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        phase: "comparison", reviewer: who, expected_revision: state.revision,
        false_detection_ids: falseDetectionIds,
        accepted_unmatched_model_ids: acceptedUnmatchedModelIds
      })
    }).then(function (result) {
      busy = false;
      setStatus("全页对照结果已保存；误检与漏检分别记录。", "ok");
      return load().then(function () {
        renderOverlay(result.page);
      });
    }).catch(function (error) {
      busy = false;
      setStatus(error.status === 409 ? "数据已在其他窗口更新，请重新载入。" :
        "全页对照保存失败：" + error.message, "bad");
    });
  }

  function beginBox(event) {
    if (!blindMode || busy || !pageState || !pageState.page_width) return;
    var rect = $("wb-page-image").getBoundingClientRect();
    dragStart = {x: event.clientX - rect.left, y: event.clientY - rect.top};
    event.preventDefault();
  }

  function finishBox(event) {
    if (!dragStart || !blindMode || !pageState || !pageState.page_width) return;
    var rect = $("wb-page-image").getBoundingClientRect();
    var x2 = event.clientX - rect.left, y2 = event.clientY - rect.top;
    if (Math.abs(x2 - dragStart.x) < 5 || Math.abs(y2 - dragStart.y) < 5) {
      dragStart = null; return;
    }
    var image = $("wb-page-image");
    var x1 = dragStart.x / rect.width * Number(image.dataset.pdfWidth);
    var y1 = dragStart.y / rect.height * Number(image.dataset.pdfHeight);
    var x2pt = x2 / rect.width * Number(image.dataset.pdfWidth);
    var y2pt = y2 / rect.height * Number(image.dataset.pdfHeight);
    var bbox = [Math.min(x1, x2pt), Math.min(y1, y2pt),
                Math.max(x1, x2pt), Math.max(y1, y2pt)];
    blindBoxes.push({token: "BLIND-" + Date.now(), bbox: bbox, formula_type: "unknown"});
    dragStart = null;
    renderOverlay({blind_boxes: blindBoxes, first_pass_locked: false});
    $("wb-status").textContent = "已标记一个候选公式；继续检查整页后锁定。";
  }

  $("wb-job").addEventListener("change", function () {
    jobId = this.value;
    currentIndex = 0;
    state = null;
    pageState = null;
    try { localStorage.setItem("zhijian-workbench-job", jobId); } catch (e) {}
    setRecordActionsEnabled(false);
    if (jobId) {
      setStatus("正在读取审核任务…");
      load();
    } else {
      clearWorkbenchView("请选择待审核文件。");
    }
  });
  $("wb-filter").addEventListener("change", function () {
    currentIndex = 0;
    load();
  });
  $("wb-record-prev").addEventListener("click", function () {
    if (!filtered.length) return;
    currentIndex = (currentIndex - 1 + filtered.length) % filtered.length;
    renderRecords();
  });
  $("wb-record-next").addEventListener("click", function () {
    if (!filtered.length) return;
    currentIndex = (currentIndex + 1) % filtered.length;
    renderRecords();
  });
  $("wb-prev-page").addEventListener("click", function () { pageIndex -= 1; renderPage(); });
  $("wb-next-page").addEventListener("click", function () { pageIndex += 1; renderPage(); });
  $("wb-zoom-in").addEventListener("click", function () {
    zoom = Math.min(2.5, zoom + .15);
    $("wb-page-stage").style.transform = "scale(" + zoom + ")";
  });
  $("wb-zoom-out").addEventListener("click", function () {
    zoom = Math.max(.5, zoom - .15);
    $("wb-page-stage").style.transform = "scale(" + zoom + ")";
  });
  $("wb-latex").addEventListener("input", function () {
    clearTimeout(pendingPreview);
    var value = this.value;
    pendingPreview = setTimeout(function () { renderPreview(value); }, 180);
  });
  $("wb-approve").addEventListener("click", function () { saveStatus("human_approved"); });
  $("wb-reject").addEventListener("click", function () {
    saveStatus("human_rejected", null, $("wb-error-type").value);
  });
  $("wb-correct").addEventListener("click", function () {
    saveStatus("human_corrected", $("wb-latex").value);
  });
  $("wb-unresolved").addEventListener("click", function () { saveStatus("unresolved"); });
  $("wb-skip").addEventListener("click", function () {
    saveStatus("skipped");
  });
  $("wb-undo").addEventListener("click", undo);
  $("wb-blind-mode").addEventListener("click", function () {
    blindMode = !blindMode;
    $("wb-blind-mode").classList.toggle("is-on", blindMode);
    $("wb-blind-hint").hidden = !blindMode;
    falseDetectionIds = pageState && pageState.false_detection_ids ?
      pageState.false_detection_ids.slice() : [];
    acceptedUnmatchedModelIds = pageState && pageState.accepted_unmatched_model_ids ?
      pageState.accepted_unmatched_model_ids.slice() : [];
    renderOverlay(pageState);
  });
  $("wb-blind-save").addEventListener("click", saveBlind);
  $("wb-comparison-save").addEventListener("click", saveComparison);
  $("wb-blind-reveal").addEventListener("click", function () {
    api("/api/workbench/" + jobId + "/page/" + pageIndex).then(function (page) {
      renderOverlay(page);
    }).catch(function (error) {
      setStatus("模型检测框读取失败：" + error.message, "bad");
    });
  });
  $("wb-page-image").addEventListener("mousedown", beginBox);
  window.addEventListener("mouseup", finishBox);
  $("wb-export-word").addEventListener("click", function () {
    if (!jobId || busy) return;
    busy = true;
    setStatus("正在重新生成 Word 并核验实际 OMML…");
    api("/api/workbench/" + jobId + "/export-word", {
      method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"
    }).then(function (result) {
      busy = false;
      state.exports.stale = false;
      state.exports.last_omath = result.omath;
      state.exports.last_out_name = result.out_name;
      state.revision = result.revision || state.revision;
      setStatus("Word 已重新生成，实际 OMML " + result.omath + " 个，已核验。", "ok");
      $("wb-download-word").href = result.download_url;
      $("wb-download-word").hidden = false;
    }).catch(function (error) {
      busy = false; setStatus("Word 导出失败：" + error.message, "bad");
    });
  });
  Array.prototype.forEach.call(document.querySelectorAll("[data-wb-export]"), function (link) {
    link.addEventListener("click", function (event) {
      event.preventDefault();
      if (!jobId) { setStatus("请先选择待审核文件。", "bad"); return; }
      location.href = "/api/workbench/" + jobId + "/export/" + link.dataset.wbExport;
    });
  });
  document.addEventListener("keydown", wbHandleShortcut);
  window.addEventListener("zhijian:workbench-open", function () {
    populateJobs();
    try {
      var savedReviewer = localStorage.getItem("zhijian-reviewer");
      if (savedReviewer && !$("wb-reviewer").value) $("wb-reviewer").value = savedReviewer;
      var savedJob = localStorage.getItem("zhijian-workbench-job");
      if (savedJob && !jobId) {
        var option = Array.prototype.find.call($("wb-job").options, function (item) {
          return item.value === savedJob;
        });
        if (option) { $("wb-job").value = savedJob; jobId = savedJob; load(); }
      }
    } catch (e) {}
  });
  window.zhijianWorkbench = {
    shortcut: wbHandleShortcut, isEditable: isEditable, current: current
  };
  clearWorkbenchView("请选择待审核文件。");
  populateJobs();
})();
