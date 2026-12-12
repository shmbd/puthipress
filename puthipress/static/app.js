(() => {
  "use strict";

  const DEFAULT_MODEL = "gemini-3.5-flash-lite";
  const CUSTOM_MODEL_VALUE = "__custom__";
  const CUSTOM_FOLDER_VALUE = "__custom_folder__";
  const DEFAULT_OUTPUT_VALUE = "__default_output__";

  const $ = (id) => document.getElementById(id);
  const state = {
    lang: localStorage.getItem("puthipress_lang") || "bn",
    health: null,
    storage: null,
    liveGeminiModels: null,
    jobs: [],
    currentJob: null,
    eventSource: null,
    navItems: [],
    currentNavIdx: 0,
    readerTheme: localStorage.getItem("puthipress_reader_theme") || "paper",
    readerScale: Number(localStorage.getItem("puthipress_reader_scale") || 105),
    pagesList: [],
    activeEditPage: null,
    dirtyEditor: false,
    coverBust: 1,
  };

  const READER_THEMES = {
    paper: { bg: "#fdfcf9", fg: "#1f1c18", link: "#8f341e" },
    sepia: { bg: "#f3ead8", fg: "#2f261b", link: "#84361d" },
    night: { bg: "#1a1917", fg: "#e2ded5", link: "#df856a" },
  };

  function t(key) {
    const dict = window.PUTHIPRESS_I18N[state.lang] || window.PUTHIPRESS_I18N.en;
    return dict[key] ?? window.PUTHIPRESS_I18N.en[key] ?? key;
  }

  function applyI18n() {
    document.documentElement.lang = state.lang;
    $("lang-bn").classList.toggle("active", state.lang === "bn");
    $("lang-en").classList.toggle("active", state.lang === "en");
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const k = el.getAttribute("data-i18n");
      el.textContent = t(k);
    });
    const curSel = $("opt-gemini-model").value;
    renderModelsSelect(curSel === CUSTOM_MODEL_VALUE ? CUSTOM_MODEL_VALUE : (curSel || DEFAULT_MODEL));
    updateModeUI();
    renderDriveTopbar();
    if (state.storage && !$("storage-modal").classList.contains("hidden")) {
      renderStorageModal(state.storage);
    }
    if (state.currentJob) {
      renderDiagnostics(state.currentJob);
      if (state.currentJob.result) renderResultMetrics(state.currentJob);
    }
    renderRecentLists();
  }

  let toastTimer = null;
  function showToast(msg, ms = 3600) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), ms);
  }

  function fmtBytes(bytes) {
    if (bytes === undefined || bytes === null || Number.isNaN(bytes)) return "—";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
    return `${(bytes / (1024 * 1024 * 1024)).toFixed(1)} GB`;
  }

  function fmtDuration(sec) {
    if (sec === undefined || sec === null || Number.isNaN(sec)) return "—";
    const s = Math.max(0, Math.round(sec));
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return `${m}m ${rem}s`;
  }

  function fmtBatchLabel(val) {
    const n = Math.max(1, Math.min(10, Number(val) || 5));
    return n > 1 ? `${n} (≈${n}×)` : "1";
  }

  function fmtTokens(n) {
    const num = Number(n || 0);
    if (num >= 1000000) return `${(num / 1000000).toFixed(2)}M`;
    if (num >= 1000) return `${(num / 1000).toFixed(1)}K`;
    return String(num);
  }

  function showStage(name) {
    ["upload", "workbench", "progress", "result"].forEach((s) => {
      $(`stage-${s}`).classList.toggle("hidden", s !== name);
    });
    if (name !== "progress") closeEventStream();
  }

  function closeEventStream() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
  }

  async function apiJson(url, opts = {}) {
    const res = await fetch(url, opts);
    if (!res.ok) {
      let detail = `Request failed (${res.status})`;
      try {
        const body = await res.json();
        if (body.detail) detail = body.detail;
      } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  }

  /* ---------- Health, Models & Storage ---------- */
  async function loadHealth() {
    try {
      state.health = await apiJson("/api/health");
      const tess = state.health.tesseract || {};
      const dot = $("status-dot");
      dot.classList.remove("ok", "warn");
      dot.classList.add(tess.available && tess.has_ben && tess.has_eng ? "ok" : "warn");

      const currentVal = $("opt-gemini-model").value;
      renderModelsSelect(currentVal || DEFAULT_MODEL);
      renderSystemModal();
      renderDriveTopbar();
      updateModeUI();
      if ($("opt-book-output-dir") && state.health.output_dir) {
        $("opt-book-output-dir").placeholder = state.health.output_dir;
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  function renderDriveTopbar() {
    const st = state.health && state.health.storage;
    if (!st) return;
    const lbl = $("nav-drive-label");
    const dot = $("drive-dot");
    const root = st.drive_root || "";
    const freeStr = fmtBytes(st.free_bytes);
    lbl.textContent = root ? `${root} · ${freeStr}` : t("nav_storage");

    const warnC = Boolean(st.is_system_drive && (st.suggested_alt_drive || st.free_bytes < 15 * 1024 * 1024 * 1024));
    dot.classList.toggle("warn", warnC);

    const tip = $("drive-tip-bar");
    if (st.is_system_drive && st.suggested_alt_drive) {
      const alt = st.suggested_alt_drive;
      $("drive-tip-text").textContent = state.lang === "bn"
        ? `কাজের ফাইল এখন সিস্টেম ড্রাইভ (${root})-এ জমা হচ্ছে (${freeStr} ফাঁকা)। ফাঁকা ড্রাইভ ${alt.label} (${fmtBytes(alt.free_bytes)} ফাঁকা) সিলেক্ট করতে পারেন।`
        : `Working files are currently on system drive ${root} (${freeStr} free). Switch to ${alt.label} (${fmtBytes(alt.free_bytes)} free) to keep C: drive clear.`;
      tip.classList.remove("hidden");
    } else {
      tip.classList.add("hidden");
    }
  }

  async function openStorageModal() {
    $("drawer-backdrop").classList.remove("hidden");
    $("storage-modal").classList.remove("hidden");
    try {
      state.storage = await apiJson("/api/storage");
      renderStorageModal(state.storage);
    } catch (err) {
      showToast(err.message);
    }
  }

  function renderStorageModal(st) {
    const drives = st.drives || [];
    const dataSel = $("opt-storage-drive");
    const dataInp = $("opt-storage-data-path");
    const outSel = $("opt-output-drive");
    const outInp = $("opt-storage-output-path");

    // Populate working data drive selector
    dataSel.innerHTML = "";
    let matchedData = false;
    drives.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.suggested_data_path;
      const sysNote = d.is_system
        ? (state.lang === "bn" ? " — সিস্টেম ড্রাইভ" : " — system drive")
        : "";
      const freeTxt = state.lang === "bn" ? `${fmtBytes(d.free_bytes)} ফাঁকা` : `${fmtBytes(d.free_bytes)} free`;
      opt.textContent = `${d.label} → ${d.suggested_data_path} (${freeTxt}${sysNote})`;
      if (d.suggested_data_path.toLowerCase() === (st.data_dir || "").toLowerCase()) {
        opt.selected = true;
        matchedData = true;
      }
      dataSel.appendChild(opt);
    });
    const customDataOpt = document.createElement("option");
    customDataOpt.value = CUSTOM_FOLDER_VALUE;
    customDataOpt.textContent = t("opt_custom_folder");
    if (!matchedData) customDataOpt.selected = true;
    dataSel.appendChild(customDataOpt);
    dataInp.value = st.data_dir || "";

    // Populate output EPUB folder selector
    outSel.innerHTML = "";
    const defOutOpt = document.createElement("option");
    defOutOpt.value = DEFAULT_OUTPUT_VALUE;
    defOutOpt.textContent = t("opt_default_output");
    outSel.appendChild(defOutOpt);

    const norm = (p) => String(p || "").replace(/[\\/]+$/, "").toLowerCase();
    const isDefaultOut = norm(st.output_dir) === norm(`${st.data_dir}/output`) || norm(st.output_dir) === norm(`${st.data_dir}\\output`);
    let matchedOut = isDefaultOut;
    if (isDefaultOut) defOutOpt.selected = true;

    drives.forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.suggested_output_path;
      const freeTxt = state.lang === "bn" ? `${fmtBytes(d.free_bytes)} ফাঁকা` : `${fmtBytes(d.free_bytes)} free`;
      opt.textContent = `${d.label} → ${d.suggested_output_path} (${freeTxt})`;
      if (!isDefaultOut && norm(d.suggested_output_path) === norm(st.output_dir)) {
        opt.selected = true;
        matchedOut = true;
      }
      outSel.appendChild(opt);
    });
    const customOutOpt = document.createElement("option");
    customOutOpt.value = CUSTOM_FOLDER_VALUE;
    customOutOpt.textContent = t("opt_custom_folder");
    if (!matchedOut) customOutOpt.selected = true;
    outSel.appendChild(customOutOpt);
    outInp.value = isDefaultOut ? "" : (st.output_dir || "");
    outInp.placeholder = st.output_dir || "";

    // Usage breakdown
    const isBn = state.lang === "bn";
    const rows = [
      [isBn ? "ক্যাশ ও অস্থায়ী ফাইল (renders / tmp)" : "Cache & temp files (renders / tmp)", fmtBytes(st.cache_bytes)],
      [isBn ? "সংরক্ষিত PDF কপি" : "Saved source PDF copies", fmtBytes(st.source_pdfs_bytes)],
      [isBn ? "তৈরি হওয়া EPUB ফাইল" : "Built EPUB files", fmtBytes(st.epubs_bytes)],
      [isBn ? "মোট PuthiPress ব্যবহার" : "Total PuthiPress disk usage", fmtBytes(st.total_used_bytes)],
      [isBn ? `ড্রাইভে ফাঁকা জায়গা (${st.drive_root})` : `Free space on ${st.drive_root}`, fmtBytes(st.free_bytes)],
    ];
    const dl = $("storage-usage-list");
    dl.innerHTML = "";
    rows.forEach(([k, v]) => {
      const div = document.createElement("div");
      div.className = "diag-row";
      const dt = document.createElement("dt");
      dt.textContent = k;
      const dd = document.createElement("dd");
      dd.textContent = v;
      div.append(dt, dd);
      dl.appendChild(div);
    });

    $("btn-apply-storage").disabled = Boolean(st.has_active_jobs);
    $("btn-clean-cache").disabled = Boolean(st.has_active_jobs);
    $("btn-clean-sources").disabled = Boolean(st.has_active_jobs || st.completed_source_pdfs_bytes === 0);
  }

  async function browseNativeFolder(initialDir, title) {
    const res = await apiJson("/api/storage/browse", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ initial_dir: initialDir || "", title: title || "Select Folder" }),
    });
    if (!res.supported) {
      showToast(t("toast_browse_unsupported"), 4500);
      return null;
    }
    if (res.cancelled || !res.path) return null;
    return res.path;
  }

  async function applyStorageSettings() {
    const dataPath = $("opt-storage-data-path").value.trim();
    const outSelVal = $("opt-output-drive").value;
    const outPath = outSelVal === DEFAULT_OUTPUT_VALUE ? "" : $("opt-storage-output-path").value.trim();
    const migrate = $("opt-migrate-data").checked;
    const btn = $("btn-apply-storage");
    btn.disabled = true;
    try {
      const res = await apiJson("/api/storage/location", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          data_dir: dataPath || null,
          output_dir: outPath,
          migrate_existing: migrate,
        }),
      });
      state.storage = res.stats;
      renderStorageModal(res.stats);
      await loadHealth();
      await loadJobs();
      const mv = res.migrated || {};
      const extra = (mv.moved_jobs || mv.moved_epubs)
        ? ` (${mv.moved_jobs || 0} job, ${mv.moved_epubs || 0} EPUB)`
        : "";
      showToast(`${t("toast_storage_updated")}${extra}`, 4500);
    } catch (err) {
      showToast(err.message, 5000);
    } finally {
      btn.disabled = false;
    }
  }

  async function runStorageCleanup(scope) {
    const btn = scope === "completed_sources" ? $("btn-clean-sources") : $("btn-clean-cache");
    btn.disabled = true;
    try {
      const res = await apiJson("/api/storage/cleanup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope }),
      });
      state.storage = res.stats;
      renderStorageModal(res.stats);
      await loadHealth();
      await loadJobs();
      const msg = state.lang === "bn"
        ? `সফলভাবে ${fmtBytes(res.freed_bytes)} ডিস্ক স্পেস খালি হয়েছে।`
        : `Freed ${fmtBytes(res.freed_bytes)} of disk space.`;
      showToast(msg, 4000);
    } catch (err) {
      showToast(err.message, 4500);
    } finally {
      btn.disabled = false;
    }
  }

  function getAvailableModels() {
    if (state.liveGeminiModels && state.liveGeminiModels.length > 0) {
      return state.liveGeminiModels;
    }
    if (state.health && state.health.gemini_models && state.health.gemini_models.length > 0) {
      return state.health.gemini_models;
    }
    return [
      { id: DEFAULT_MODEL, label: "Gemini 3.5 Flash-Lite", note_en: "Fast, low-cost & accurate", note_bn: "দ্রুত, কম খরচ ও নির্ভুল" },
    ];
  }

  function resolveSelectedModel() {
    const sel = $("opt-gemini-model").value;
    if (sel === CUSTOM_MODEL_VALUE) {
      return $("opt-gemini-custom-model").value.trim() || DEFAULT_MODEL;
    }
    return sel || DEFAULT_MODEL;
  }

  function renderModelsSelect(selectedId) {
    const sel = $("opt-gemini-model");
    const customInput = $("opt-gemini-custom-model");
    const models = getAvailableModels();
    sel.innerHTML = "";
    models.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent = m.label || m.id;
      sel.appendChild(opt);
    });
    const customOpt = document.createElement("option");
    customOpt.value = CUSTOM_MODEL_VALUE;
    customOpt.textContent = t("opt_custom_model");
    sel.appendChild(customOpt);

    const hasPreset = models.some((m) => m.id === selectedId);
    if (selectedId === CUSTOM_MODEL_VALUE) {
      sel.value = CUSTOM_MODEL_VALUE;
      customInput.classList.remove("hidden");
    } else if (hasPreset) {
      sel.value = selectedId;
      customInput.classList.add("hidden");
    } else if (selectedId) {
      sel.value = CUSTOM_MODEL_VALUE;
      customInput.value = selectedId;
      customInput.classList.remove("hidden");
    } else {
      sel.value = models[0].id;
      customInput.classList.add("hidden");
    }
    updateModelNote();
  }

  function updateModelNote() {
    const id = $("opt-gemini-model").value;
    const customInput = $("opt-gemini-custom-model");
    const isCustom = id === CUSTOM_MODEL_VALUE;
    customInput.classList.toggle("hidden", !isCustom);
    const activeId = isCustom ? (customInput.value.trim() || "") : id;
    const isG4 = /gemini-4/i.test(activeId);
    const fbRow = $("row-auto-fallback");
    if (fbRow) {
      fbRow.classList.toggle("hidden", activeId.toLowerCase() === DEFAULT_MODEL);
    }
    if (isCustom) {
      $("model-note").textContent = state.lang === "bn"
        ? "Google AI Studio-র যেকোনো সক্রিয় generateContent মডেল ID দিন (Live/TTS নয়)।"
        : "Enter any active Google AI Studio generateContent model ID (not Live/TTS).";
      return;
    }
    const found = getAvailableModels().find((m) => m.id === id);
    let note = found ? (state.lang === "bn" ? (found.note_bn || found.id) : (found.note_en || found.id)) : "";
    if (isG4 && $("opt-thinking-level").value === "minimal") {
      note += state.lang === "bn"
        ? " · Gemini 4-এ স্বয়ংক্রিয়ভাবে Low থিংকিং চলবে।"
        : " · Uses Low thinking automatically on Gemini 4.";
    }
    $("model-note").textContent = note;
  }

  async function fetchLiveGeminiModels() {
    const key = $("opt-gemini-key").value.trim();
    if (!key) {
      showToast(t("toast_enter_key_first"), 3600);
      $("opt-gemini-key").focus();
      return;
    }
    const btn = $("btn-fetch-models");
    const prevModel = resolveSelectedModel();
    btn.disabled = true;
    btn.textContent = t("btn_fetching");
    try {
      const data = await apiJson("/api/gemini/models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: key }),
      });
      const list = data.models || [];
      if (list.length === 0) {
        showToast("No compatible Gemini models returned for this API key.", 4000);
        return;
      }
      state.liveGeminiModels = list;
      const keep = list.some((m) => m.id === prevModel) ? prevModel : list[0].id;
      renderModelsSelect(keep);
      showToast(`${list.length}${t("toast_models_loaded")}`);
    } catch (err) {
      showToast(err.message, 4500);
    } finally {
      btn.disabled = false;
      btn.textContent = t("btn_fetch_models");
    }
  }

  function renderSystemModal() {
    const h = state.health;
    if (!h) return;
    const tess = h.tesseract || {};
    let tessText = "Not installed";
    if (tess.available) {
      tessText = tess.bundled
        ? `${t("tess_bundled_label")}${tess.version ? ` · ${tess.version}` : ""}`
        : (tess.version || "Installed (system)");
    }
    const rows = [
      ["PuthiPress", `v${h.version}`],
      ["Bundled Noto Fonts", `${h.bundled_fonts} / 6 TTF`],
      ["Offline Tesseract", tessText],
      ["Bengali pack (ben)", tess.has_ben ? (tess.bundled ? "Bundled (tessdata_best)" : "Available") : "Missing"],
      ["English pack (eng)", tess.has_eng ? (tess.bundled ? "Bundled" : "Available") : "Missing"],
      ["EPUBCheck CLI", h.epubcheck_available ? "Available (strict EPUB 3.2)" : "Optional (built-in XML validator active)"],
      ["Data folder", h.data_dir || "data"],
      ["Output folder", h.output_dir || "data/output"],
    ];
    const dl = $("sys-diag-list");
    dl.innerHTML = "";
    rows.forEach(([k, v]) => {
      const div = document.createElement("div");
      div.className = "diag-row";
      const dt = document.createElement("dt");
      dt.textContent = k;
      const dd = document.createElement("dd");
      dd.textContent = v;
      dd.className = "truncate";
      dd.title = v;
      div.append(dt, dd);
      dl.appendChild(div);
    });
  }

  /* ---------- Recent Jobs ---------- */
  async function loadJobs() {
    try {
      const data = await apiJson("/api/jobs");
      state.jobs = data.jobs || [];
      renderRecentLists();
    } catch (_) {}
  }

  function buildRecentRow(job) {
    const row = document.createElement("div");
    row.className = "recent-item";

    const main = document.createElement("button");
    main.type = "button";
    main.className = "recent-main";
    const title = document.createElement("span");
    title.className = "recent-title truncate";
    title.textContent = job.title || job.filename;
    const meta = document.createElement("span");
    meta.className = "recent-meta";
    const parts = [`${job.total_pdf_pages || 0} p`];
    if (job.result) {
      parts.push(fmtBytes(job.result.file_size_bytes));
      parts.push(`${job.result.word_count.toLocaleString()} ${t("metric_words")}`);
    } else if (job.completed_pages > 0) {
      parts.push(`${job.completed_pages}/${job.total_selected_pages}`);
    }
    meta.textContent = parts.join(" · ");
    main.append(title, meta);
    main.addEventListener("click", () => {
      closeOverlays();
      openExistingJob(job.job_id);
    });

    const pill = document.createElement("span");
    pill.className = `state-pill ${job.status}`;
    pill.textContent = t(`status_${job.status}`) || job.status;

    const del = document.createElement("button");
    del.type = "button";
    del.className = "icon-btn";
    del.textContent = "×";
    del.title = "Delete";
    del.addEventListener("click", async (e) => {
      e.stopPropagation();
      try {
        await apiJson(`/api/jobs/${job.job_id}`, { method: "DELETE" });
        if (state.currentJob && state.currentJob.job_id === job.job_id) {
          state.currentJob = null;
          showStage("upload");
        }
        await loadJobs();
        await loadHealth();
        showToast(t("toast_deleted"));
      } catch (err) {
        showToast(err.message);
      }
    });

    row.append(main, pill, del);
    return row;
  }

  function renderRecentLists() {
    const has = state.jobs.length > 0;
    $("btn-history-drawer").classList.toggle("hidden", !has);
    $("history-count").textContent = String(state.jobs.length);
    $("recent-inline").classList.toggle("hidden", !has);

    const inline = $("recent-inline-list");
    inline.innerHTML = "";
    state.jobs.slice(0, 4).forEach((j) => inline.appendChild(buildRecentRow(j)));

    const drawer = $("drawer-list");
    drawer.innerHTML = "";
    state.jobs.forEach((j) => drawer.appendChild(buildRecentRow(j)));
  }

  async function openExistingJob(jobId) {
    try {
      const job = await apiJson(`/api/jobs/${jobId}`);
      state.currentJob = job;
      populateWorkbench(job);
      if (job.status === "completed" && job.result) {
        openResultStage(job, "chapters");
      } else if (job.status === "running" || job.status === "building") {
        openProgressStage(job);
        attachEventStream(job.job_id);
      } else if (job.status === "cancelled" || job.status === "error") {
        openProgressStage(job);
      } else {
        showStage("workbench");
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  /* ---------- Upload ---------- */
  async function handlePdfFile(file) {
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".pdf")) {
      showToast("Please select a valid .pdf file.");
      return;
    }
    $("dropzone").classList.add("hidden");
    $("upload-busy").classList.remove("hidden");
    try {
      const fd = new FormData();
      fd.append("file", file);
      const job = await apiJson("/api/upload", { method: "POST", body: fd });
      state.currentJob = job;
      state.coverBust = Date.now();
      populateWorkbench(job);
      showStage("workbench");
      loadJobs();
      loadHealth();
    } catch (err) {
      showToast(err.message, 4500);
    } finally {
      $("dropzone").classList.remove("hidden");
      $("upload-busy").classList.add("hidden");
      $("pdf-input").value = "";
    }
  }

  /* ---------- Workbench ---------- */
  function selectedMode() {
    const el = document.querySelector('input[name="mode"]:checked');
    return el ? el.value : "auto";
  }

  function updateModeUI() {
    const mode = selectedMode();
    const descMap = { auto: "desc_auto", text: "desc_text", gemini: "desc_gemini", tesseract: "desc_tess" };
    $("mode-description").textContent = t(descMap[mode] || "desc_auto");

    const showGemini = mode === "auto" || mode === "gemini";
    $("gemini-panel").classList.toggle("hidden", !showGemini);

    const hasTess = Boolean(state.health && state.health.tesseract && state.health.tesseract.available);
    $("row-crosscheck").classList.toggle("hidden", !hasTess);
    $("tess-warning").classList.toggle("hidden", !(mode === "tesseract" && !hasTess));
  }

  function refreshCoverPreview() {
    const job = state.currentJob;
    if (!job) return;
    const include = $("opt-include-cover").checked;
    const crop = $("opt-auto-crop").checked;
    $("cover-disabled-overlay").classList.toggle("hidden", include);
    $("row-auto-crop").classList.toggle("hidden", !include || job.has_custom_cover);
    $("cover-img").src = `/api/jobs/${job.job_id}/cover?crop=${crop ? 1 : 0}&custom=1&v=${state.coverBust}`;

    const an = job.analysis || {};
    const dim = crop ? an.cover_crop_size : an.cover_raw_size;
    $("diag-cover-dim").textContent = dim ? `${dim[0]} × ${dim[1]} px` : "—";
  }

  function renderDiagnostics(job) {
    const an = job.analysis || {};
    $("diag-filename").textContent = job.filename || "—";
    $("diag-filename").title = job.filename || "";
    $("diag-pages").textContent = String(an.total_pages ?? "—");
    $("diag-size").textContent = fmtBytes(an.file_size_bytes);
    $("diag-type").textContent = t(`type_${an.doc_type}`) || an.doc_type || "—";
    const langKey = { bn: "lang_bn", en: "lang_en", "bn+en": "lang_mixed", auto: "lang_auto" }[an.detected_language] || "lang_auto";
    $("diag-lang").textContent = t(langKey);

    const banner = $("doc-type-banner");
    banner.classList.remove("hidden", "callout-ok", "callout-warn");
    const hasTess = Boolean(state.health && state.health.tesseract && state.health.tesseract.available);
    if (an.doc_type === "digital_text") {
      banner.textContent = t("banner_digital");
      banner.classList.add("callout-ok");
    } else if (an.doc_type === "legacy_encoding") {
      banner.textContent = t("banner_legacy");
      banner.classList.add("callout-warn");
    } else {
      banner.textContent = hasTess ? t("banner_scanned_both") : t("banner_scanned_no_tess");
      banner.classList.add("callout-warn");
    }
  }

  function populateWorkbench(job) {
    const o = job.options || {};
    $("opt-title").value = o.title || "";
    $("opt-author").value = o.author || "";
    $("opt-publisher").value = o.publisher || "";
    $("opt-date").value = o.date || "";
    $("opt-isbn").value = o.isbn || "";
    $("opt-language").value = o.language || "auto";

    const modeVal = o.mode || "auto";
    const modeRadio = document.querySelector(`input[name="mode"][value="${modeVal}"]`);
    if (modeRadio) modeRadio.checked = true;

    const savedKey = localStorage.getItem("puthipress_gemini_key") || "";
    if (savedKey && !$("opt-gemini-key").value) {
      $("opt-gemini-key").value = savedKey;
      $("opt-remember-key").checked = true;
    }
    renderModelsSelect(o.gemini_model || DEFAULT_MODEL);
    const bs = Math.max(1, Math.min(10, Number(o.batch_size || 5)));
    $("opt-batch-size").value = String(bs);
    $("val-batch-size").textContent = fmtBatchLabel(bs);
    $("opt-thinking-level").value = ["minimal", "low", "medium"].includes(o.thinking_level) ? o.thinking_level : "minimal";
    $("opt-media-res").value = ["low", "medium", "high"].includes(o.media_resolution) ? o.media_resolution : "medium";
    $("opt-concurrency").value = String(o.concurrency || 3);
    $("val-concurrency").textContent = String(o.concurrency || 3);
    const rpmVal = String(o.max_rpm || 0);
    const rpmSel = $("opt-max-rpm");
    rpmSel.value = Array.from(rpmSel.options).some((opt) => opt.value === rpmVal) ? rpmVal : "0";
    $("opt-auto-fallback").checked = o.fallback_model === undefined ? true : Boolean(o.fallback_model);
    $("opt-crosscheck").checked = Boolean(o.crosscheck_tesseract);
    updateModelNote();

    $("opt-page-range").value = o.page_range || "";
    const lh = Number(o.line_height || 1.72);
    $("opt-line-height").value = String(lh);
    $("val-line-height").textContent = lh.toFixed(2);
    const alignRadio = document.querySelector(`input[name="text_align"][value="${o.text_align || "justify"}"]`);
    if (alignRadio) alignRadio.checked = true;

    $("opt-book-output-dir").value = o.output_dir || "";
    if (state.health && state.health.output_dir) {
      $("opt-book-output-dir").placeholder = state.health.output_dir;
    }

    $("opt-include-cover").checked = o.include_cover !== false;
    $("opt-auto-crop").checked = o.auto_crop_cover !== false;
    $("opt-embed-fonts").checked = o.embed_fonts !== false;
    $("opt-auto-chapters").checked = o.auto_chapters !== false;
    $("opt-strip-hf").checked = o.strip_headers_footers !== false;
    $("opt-extract-figures").checked = o.extract_figures !== false;
    $("opt-footnotes").checked = o.link_footnotes !== false;
    $("opt-page-anchors").checked = o.include_page_anchors !== false;
    $("opt-title-page").checked = o.include_title_page !== false;
    $("opt-verbatim").checked = o.verbatim !== false;
    $("opt-auto-cleanup-source").checked = Boolean(o.auto_cleanup_source);

    const hasCached = job.completed_pages > 0;
    $("btn-start-convert").textContent = hasCached && job.status === "cancelled" ? t("btn_resume_short") : t("btn_convert");
    $("btn-force-reconvert").classList.toggle("hidden", !hasCached);
    $("btn-back-to-result").classList.toggle("hidden", !job.result);

    refreshCoverPreview();
    renderDiagnostics(job);
    updateModeUI();
  }

  function gatherOptions() {
    const key = $("opt-gemini-key").value.trim();
    if ($("opt-remember-key").checked && key) {
      localStorage.setItem("puthipress_gemini_key", key);
    } else if (!$("opt-remember-key").checked) {
      localStorage.removeItem("puthipress_gemini_key");
    }
    const alignEl = document.querySelector('input[name="text_align"]:checked');
    const title = $("opt-title").value.trim() || (state.currentJob?.analysis?.suggested_title) || "Untitled Book";
    const selModel = resolveSelectedModel();
    const autoFb = $("opt-auto-fallback").checked && selModel.toLowerCase() !== DEFAULT_MODEL;
    return {
      title,
      author: $("opt-author").value.trim(),
      publisher: $("opt-publisher").value.trim(),
      date: $("opt-date").value.trim(),
      isbn: $("opt-isbn").value.trim(),
      description: "",
      language: $("opt-language").value,
      mode: selectedMode(),
      gemini_api_key: key,
      gemini_model: selModel,
      thinking_level: $("opt-thinking-level").value || "minimal",
      media_resolution: $("opt-media-res").value || "medium",
      batch_size: Math.max(1, Math.min(10, Number($("opt-batch-size").value || 5))),
      max_rpm: Math.max(0, Math.min(60, Number($("opt-max-rpm").value || 0))),
      fallback_model: autoFb ? DEFAULT_MODEL : "",
      concurrency: Number($("opt-concurrency").value || 3),
      render_dpi: 200,
      verbatim: $("opt-verbatim").checked,
      crosscheck_tesseract: $("opt-crosscheck").checked,
      page_range: $("opt-page-range").value.trim(),
      include_cover: $("opt-include-cover").checked,
      auto_crop_cover: $("opt-auto-crop").checked,
      include_title_page: $("opt-title-page").checked,
      include_inline_toc: true,
      embed_fonts: $("opt-embed-fonts").checked,
      strip_headers_footers: $("opt-strip-hf").checked,
      auto_chapters: $("opt-auto-chapters").checked,
      extract_figures: $("opt-extract-figures").checked,
      link_footnotes: $("opt-footnotes").checked,
      include_page_anchors: $("opt-page-anchors").checked,
      link_index_pages: $("opt-page-anchors").checked,
      line_height: Number($("opt-line-height").value || 1.72),
      text_align: alignEl ? alignEl.value : "justify",
      output_dir: $("opt-book-output-dir").value.trim(),
      auto_cleanup_source: $("opt-auto-cleanup-source").checked,
    };
  }

  async function launchConversion(force = false) {
    if (!state.currentJob) return;
    const opts = gatherOptions();
    $("btn-start-convert").disabled = true;
    try {
      const job = await apiJson(`/api/jobs/${state.currentJob.job_id}/start?force=${force ? "true" : "false"}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(opts),
      });
      state.currentJob = job;
      openProgressStage(job);
      attachEventStream(job.job_id);
      loadJobs();
    } catch (err) {
      showToast(err.message, 5000);
    } finally {
      $("btn-start-convert").disabled = false;
    }
  }

  /* ---------- Progress & SSE ---------- */
  function appendLogLine(text, level = "info") {
    const box = $("prog-log");
    const div = document.createElement("div");
    div.className = `log-line ${level}`;
    div.textContent = text;
    box.appendChild(div);
    box.scrollTop = box.scrollHeight;
  }

  function updateProgressView(done, total, elapsedSec, etaSec, method) {
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
    $("prog-bar").style.width = `${pct}%`;
    $("prog-fraction").textContent = `${done} / ${total}`;
    $("prog-percent").textContent = `${pct}%`;
    if (elapsedSec !== undefined) {
      $("prog-time").textContent = etaSec > 0 ? `${fmtDuration(elapsedSec)} · ETA ~${fmtDuration(etaSec)}` : fmtDuration(elapsedSec);
    }
    if (method) {
      const b = $("prog-method-badge");
      b.textContent = method.toUpperCase();
      b.classList.remove("hidden");
    }
  }

  function updateTokenView(usage) {
    const el = $("prog-tokens");
    if (!el) return;
    if (!usage || !usage.requests) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    const thinkPart = usage.thinking ? ` (${fmtTokens(usage.thinking)} think)` : "";
    const cachePart = usage.cached ? ` · ${fmtTokens(usage.cached)} cached` : "";
    el.textContent = `${usage.requests} req · ${fmtTokens(usage.total)} tok${thinkPart}${cachePart}`;
    el.classList.remove("hidden");
  }

  function openProgressStage(job) {
    showStage("progress");
    $("prog-thumb").src = `/api/jobs/${job.job_id}/cover?crop=1&custom=1&v=${state.coverBust}`;
    $("prog-title").textContent = job.options?.title || job.filename;
    $("prog-status-label").textContent = t(`status_${job.status}`) || job.status;
    $("prog-subtitle").textContent = job.message || "";
    updateProgressView(job.completed_pages || 0, job.total_selected_pages || 1);
    updateTokenView(job.token_usage);

    const errBox = $("prog-error-box");
    if (job.status === "error" && job.error) {
      errBox.textContent = job.error;
      errBox.classList.remove("hidden");
    } else {
      errBox.classList.add("hidden");
    }

    const active = job.status === "running" || job.status === "building";
    $("btn-cancel-job").classList.toggle("hidden", !active);
    $("btn-cancel-job").disabled = job.status === "building";
    $("btn-manual-recover").classList.toggle("hidden", active);
    $("btn-resume-job").classList.toggle("hidden", active);
    $("btn-edit-settings").classList.toggle("hidden", active);
    $("btn-prog-new").classList.toggle("hidden", active);

    const logBox = $("prog-log");
    logBox.innerHTML = "";
    (job.logs || []).forEach((l) => appendLogLine(l.text, l.level));
  }

  function attachEventStream(jobId) {
    closeEventStream();
    const es = new EventSource(`/api/jobs/${jobId}/events`);
    state.eventSource = es;

    es.addEventListener("status", (e) => {
      const d = JSON.parse(e.data);
      $("prog-status-label").textContent = t(`status_${d.status}`) || d.status;
      $("prog-subtitle").textContent = d.message || "";
      if (d.status === "building") {
        $("btn-cancel-job").disabled = true;
      }
    });

    es.addEventListener("progress", (e) => {
      const d = JSON.parse(e.data);
      updateProgressView(d.completed_pages, d.total_selected_pages, d.elapsed_sec, d.eta_sec, d.method);
      const extra = [];
      if (d.book_page && d.book_page !== "NONE") extra.push(`bk ${d.book_page}`);
      if (d.word_count) extra.push(`${d.word_count}w`);
      if (d.figure_count) extra.push(`${d.figure_count} fig`);
      if (d.similarity !== null && d.similarity !== undefined) extra.push(`sim ${Math.round(d.similarity * 100)}%`);
      const line = `p.${String(d.page).padStart(3, "0")} [${d.method.toUpperCase()}]${extra.length ? " — " + extra.join(" · ") : ""}`;
      appendLogLine(line, d.flagged ? "warn" : "info");
      $("prog-subtitle").textContent = line;
    });

    es.addEventListener("usage", (e) => {
      const d = JSON.parse(e.data);
      updateTokenView(d);
    });

    es.addEventListener("log", (e) => {
      const d = JSON.parse(e.data);
      appendLogLine(d.text, d.level || "info");
    });

    es.addEventListener("done", (e) => {
      const job = JSON.parse(e.data);
      closeEventStream();
      state.currentJob = job;
      loadJobs();
      loadHealth();
      if (job.status === "completed" && job.result) {
        openResultStage(job, "chapters");
      } else {
        openProgressStage(job);
      }
    });

    es.onerror = async () => {
      try {
        const job = await apiJson(`/api/jobs/${jobId}`);
        if (["completed", "error", "cancelled"].includes(job.status)) {
          closeEventStream();
          state.currentJob = job;
          loadJobs();
          loadHealth();
          if (job.status === "completed" && job.result) openResultStage(job, "chapters");
          else openProgressStage(job);
        }
      } catch (_) {}
    };
  }

  /* ---------- Result Preview & Side-by-Side Manual Proofreader ---------- */
  function renderResultMetrics(job) {
    const r = job.result;
    $("res-title").textContent = job.options?.title || job.filename;
    const savedEl = $("res-saved-path");
    const badge = $("res-valid-badge");
    const warnBar = $("res-warnings-bar");
    const manualBanner = $("res-manual-banner");

    const hasEpub = Boolean(r);
    $("btn-download-epub").classList.toggle("hidden", !hasEpub);
    $("btn-save-as").classList.toggle("hidden", !hasEpub);
    $("btn-open-folder").classList.toggle("hidden", !hasEpub);
    $("tab-chapters").disabled = !hasEpub;
    manualBanner.classList.toggle("hidden", hasEpub);

    if (!r) {
      $("res-metrics").textContent = state.lang === "bn"
        ? `ম্যানুয়াল সম্পাদনা মোড · মোট ${job.total_selected_pages || job.analysis?.total_pages || 0} পৃষ্ঠা`
        : `Manual Edit Mode · ${job.total_selected_pages || job.analysis?.total_pages || 0} pages`;
      savedEl.classList.add("hidden");
      badge.textContent = "";
      warnBar.classList.add("hidden");
      return;
    }

    const items = [
      fmtBytes(r.file_size_bytes),
      `${r.chapter_count} ${t("metric_chapters")}`,
      `${(r.word_count || 0).toLocaleString()} ${t("metric_words")}`,
    ];
    if (r.footnote_count) items.push(`${r.footnote_count} ${t("metric_notes")}`);
    if (r.figure_count) items.push(`${r.figure_count} ${t("metric_figs")}`);
    if (r.embedded_fonts) items.push("Noto Serif");
    $("res-metrics").textContent = items.join(" · ");

    if (job.output_copy) {
      savedEl.textContent = `${state.lang === "bn" ? "সেভ করা হয়েছে:" : "Saved at:"} ${job.output_copy}`;
      savedEl.classList.remove("hidden");
    } else {
      savedEl.classList.add("hidden");
    }

    badge.classList.remove("warn");
    const ec = r.epubcheck || {};
    if (ec.ran && ec.valid) {
      badge.textContent = t("valid_epubcheck_ok");
    } else if (ec.ran) {
      badge.textContent = `${t("valid_epubcheck_warn")} (${ec.errors}E / ${ec.warnings}W)`;
      badge.classList.add("warn");
      badge.title = (ec.messages || []).join("\n");
    } else if (r.xml_valid) {
      badge.textContent = t("valid_xml_ok");
    } else {
      badge.textContent = t("valid_xml_err");
      badge.classList.add("warn");
    }

    const flaggedCount = Object.values(job.page_info || {}).filter((p) => p.flagged).length;
    if (flaggedCount > 0 || (r.warnings && r.warnings.length > 0)) {
      const msgs = [];
      if (flaggedCount > 0) {
        msgs.push(
          state.lang === "bn"
            ? `ক্রস-চেক অডিটে ${flaggedCount}টি পৃষ্ঠা রিভিউয়ের জন্য চিহ্নিত হয়েছে — ‘পৃষ্ঠা সম্পাদনা’ ট্যাবে ⚑ চিহ্নযুক্ত পাতাগুলো দেখে নিতে পারেন।`
            : `${flaggedCount} page(s) flagged during Tesseract cross-check — inspect pages marked ⚑ under “Edit Pages”.`
        );
      }
      if (r.warnings && r.warnings.length) msgs.push(r.warnings.slice(0, 2).join(" | "));
      warnBar.textContent = msgs.join(" ");
      warnBar.classList.remove("hidden");
    } else {
      warnBar.classList.add("hidden");
    }
  }

  async function openResultStage(job, initialTab = "chapters") {
    showStage("result");
    renderResultMetrics(job);

    const chList = $("panel-chapters");
    chList.innerHTML = "";
    if (job.result) {
      $("btn-download-epub").href = `/api/jobs/${job.job_id}/download?v=${Date.now()}`;
      $("btn-download-epub").setAttribute("download", job.epub_filename || "book.epub");

      state.navItems = job.result.nav_items || [];
      state.navItems.forEach((item, idx) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "rail-item";
        const lbl = document.createElement("span");
        lbl.textContent = item.title;
        btn.appendChild(lbl);
        btn.addEventListener("click", () => loadReaderChapter(idx));
        chList.appendChild(btn);
      });
    } else {
      state.navItems = [];
    }

    state.activeEditPage = null;
    await loadPagesList(job.job_id);

    if (initialTab === "pages" || !job.result) {
      switchRailTab("pages");
    } else {
      const startIdx = state.navItems.findIndex((n) => n.file.startsWith("sec_"));
      switchRailTab("chapters");
      loadReaderChapter(startIdx >= 0 ? startIdx : 0);
    }
  }

  function switchRailTab(tab) {
    if (tab === "chapters" && (!state.currentJob || !state.currentJob.result)) {
      tab = "pages";
    }
    const isCh = tab === "chapters";
    $("tab-chapters").classList.toggle("active", isCh);
    $("tab-chapters").setAttribute("aria-selected", String(isCh));
    $("tab-pages").classList.toggle("active", !isCh);
    $("tab-pages").setAttribute("aria-selected", String(!isCh));
    $("panel-chapters").classList.toggle("hidden", !isCh);
    $("panel-pages").classList.toggle("hidden", isCh);
    $("pane-reader").classList.toggle("hidden", !isCh);
    $("pane-editor").classList.toggle("hidden", isCh);
    if (!isCh && state.activeEditPage === null && state.pagesList.length > 0) {
      const firstEditable =
        state.pagesList.find((p) => p.status === "empty" || p.status === "pending") ||
        state.pagesList.find((p) => p.method !== "cover_skip") ||
        state.pagesList[0];
      openPageEditor(firstEditable.page);
    }
  }

  function loadReaderChapter(idx) {
    if (!state.currentJob || !state.navItems[idx]) return;
    state.currentNavIdx = idx;
    const item = state.navItems[idx];
    $("reader-ch-name").textContent = item.title;
    $("btn-prev-ch").disabled = idx <= 0;
    $("btn-next-ch").disabled = idx >= state.navItems.length - 1;
    $("panel-chapters").querySelectorAll(".rail-item").forEach((el, i) => {
      el.classList.toggle("active", i === idx);
    });
    $("reader-iframe").src = `/api/jobs/${state.currentJob.job_id}/preview/text/${item.file}?v=${Date.now()}`;
  }

  function styleReaderIframe() {
    const iframe = $("reader-iframe");
    const theme = READER_THEMES[state.readerTheme] || READER_THEMES.paper;
    iframe.style.background = theme.bg;
    try {
      const doc = iframe.contentDocument;
      if (!doc || !doc.body) return;
      let style = doc.getElementById("puthipress-preview-override");
      if (!style) {
        style = doc.createElement("style");
        style.id = "puthipress-preview-override";
        doc.head.appendChild(style);
      }
      const isCover = doc.body.classList.contains("cover-body");
      style.textContent = isCover
        ? `html,body{background:${theme.bg};margin:0;padding:18px;box-sizing:border-box;height:100%;} div.cover-wrap{height:calc(100vh - 36px);}`
        : `html{background:${theme.bg};font-size:${state.readerScale}%;}
           body{background:${theme.bg};color:${theme.fg};max-width:650px;margin:0 auto;padding:34px 30px 72px;}
           a{color:${theme.link};}`;
    } catch (_) {}
    document.querySelectorAll(".swatch").forEach((sw) => {
      sw.classList.toggle("active", sw.dataset.theme === state.readerTheme);
    });
  }

  async function loadPagesList(jobId) {
    try {
      const data = await apiJson(`/api/jobs/${jobId}/pages`);
      state.pagesList = data.pages || [];
      const box = $("panel-pages");
      box.innerHTML = "";
      state.pagesList.forEach((p) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "rail-item";
        btn.dataset.page = String(p.page);
        if (state.activeEditPage === p.page) btn.classList.add("active");

        const left = document.createElement("span");
        const bk = p.book_page && p.book_page !== "NONE" ? ` (${p.book_page})` : "";
        left.textContent = `Page ${p.page}${bk}`;

        const right = document.createElement("span");
        right.className = "rail-sub";
        if (p.status === "flagged" || p.flagged) {
          right.classList.add("flagged");
          right.textContent = `⚑ ${p.word_count || 0}w`;
        } else if (p.status === "edited" || p.edited) {
          right.classList.add("edited");
          right.textContent = p.figure_count ? `● ${p.word_count || 0}w+${p.figure_count}img` : `● ${p.word_count || 0}w`;
        } else if (p.status === "cover_skip" || p.method === "cover_skip") {
          right.textContent = "cover";
        } else if (p.status === "pending") {
          right.classList.add("pending");
          right.textContent = t("page_status_pending");
        } else if (p.status === "empty") {
          right.classList.add("empty");
          right.textContent = t("page_status_empty");
        } else {
          right.textContent = `${p.word_count || 0}w`;
        }
        btn.append(left, right);
        btn.addEventListener("click", () => openPageEditor(p.page));
        box.appendChild(btn);
      });
      updateEditorNavButtons();
    } catch (_) {}
  }

  function updateEditorNavButtons() {
    const idx = state.pagesList.findIndex((p) => p.page === state.activeEditPage);
    $("btn-prev-page").disabled = idx <= 0;
    $("btn-next-page").disabled = idx < 0 || idx >= state.pagesList.length - 1;
  }

  async function openPageEditor(pageNum) {
    if (!state.currentJob) return;
    if (state.dirtyEditor && state.activeEditPage !== null && state.activeEditPage !== pageNum) {
      await saveActivePage(true);
    }
    try {
      const data = await apiJson(`/api/jobs/${state.currentJob.job_id}/pages/${pageNum}`);
      state.activeEditPage = pageNum;
      state.dirtyEditor = false;
      const info = data.info || {};
      const simTxt = info.similarity !== null && info.similarity !== undefined ? ` · OCR sim ${Math.round(info.similarity * 100)}%` : "";
      $("editor-page-label").textContent = `PDF Page ${pageNum} [${(info.method || "manual").toUpperCase()}]${simTxt}`;

      const hasSource = data.has_source !== false;
      const img = $("editor-scan-img");
      const missingNote = $("scan-missing-note");
      img.classList.toggle("hidden", !hasSource);
      missingNote.classList.toggle("hidden", hasSource);
      $("btn-attach-page-img").disabled = !hasSource;
      if (hasSource) {
        img.src = `/api/jobs/${state.currentJob.job_id}/pages/${pageNum}/image`;
      } else {
        img.removeAttribute("src");
      }

      $("editor-textarea").value = data.markdown || "";
      $("panel-pages").querySelectorAll(".rail-item").forEach((el) => {
        el.classList.toggle("active", Number(el.dataset.page) === pageNum);
      });
      updateEditorNavButtons();
    } catch (err) {
      showToast(err.message);
    }
  }

  async function saveActivePage(silent = false) {
    if (!state.currentJob || state.activeEditPage === null) return;
    const md = $("editor-textarea").value;
    await apiJson(`/api/jobs/${state.currentJob.job_id}/pages/${state.activeEditPage}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ markdown: md }),
    });
    state.dirtyEditor = false;
    await loadPagesList(state.currentJob.job_id);
    if (!silent) showToast(t("toast_page_saved"));
  }

  function insertAtCursor(prefix, wrap = null) {
    const ta = $("editor-textarea");
    const start = ta.selectionStart ?? ta.value.length;
    const end = ta.selectionEnd ?? ta.value.length;
    const sel = ta.value.slice(start, end);
    let rep = "";
    if (wrap) {
      rep = `${wrap}${sel || (state.lang === "bn" ? "টেক্সট" : "text")}${wrap}`;
    } else {
      const needNl = start > 0 && ta.value[start - 1] !== "\n" ? "\n\n" : "";
      rep = `${needNl}${prefix}${sel}`;
    }
    ta.setRangeText(rep, start, end, "end");
    ta.focus();
    state.dirtyEditor = true;
  }

  async function attachCurrentPageAsImage() {
    if (!state.currentJob || state.activeEditPage === null) return;
    const btn = $("btn-attach-page-img");
    btn.disabled = true;
    try {
      const res = await apiJson(`/api/jobs/${state.currentJob.job_id}/pages/${state.activeEditPage}/attach-image`, {
        method: "POST",
      });
      insertAtCursor(`${res.tag}\n`);
      await saveActivePage(true);
      showToast(t("toast_page_img_added"));
    } catch (err) {
      showToast(err.message, 4500);
    } finally {
      btn.disabled = false;
    }
  }

  async function rebuildCurrentEpub() {
    if (!state.currentJob) return;
    const btn = $("btn-rebuild-epub");
    btn.disabled = true;
    try {
      if (state.activeEditPage !== null && (state.dirtyEditor || !state.currentJob.result)) {
        const curText = $("editor-textarea").value.trim();
        if (curText && curText !== `<!-- PDF_PAGE: ${String(state.activeEditPage).padStart(3, "0")} | BOOK_PAGE: NONE -->`) {
          await saveActivePage(true);
        }
      }
      const hadResult = Boolean(state.currentJob.result);
      const updated = await apiJson(`/api/jobs/${state.currentJob.job_id}/rebuild`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      state.currentJob = updated;
      renderResultMetrics(updated);
      $("btn-download-epub").href = `/api/jobs/${updated.job_id}/download?v=${Date.now()}`;
      $("btn-download-epub").setAttribute("download", updated.epub_filename || "book.epub");
      state.navItems = updated.result.nav_items || [];
      const chList = $("panel-chapters");
      chList.innerHTML = "";
      state.navItems.forEach((item, idx) => {
        const cb = document.createElement("button");
        cb.type = "button";
        cb.className = "rail-item";
        const lbl = document.createElement("span");
        lbl.textContent = item.title;
        cb.appendChild(lbl);
        cb.addEventListener("click", () => loadReaderChapter(idx));
        chList.appendChild(cb);
      });
      if (!hadResult) {
        const startIdx = state.navItems.findIndex((n) => n.file.startsWith("sec_"));
        switchRailTab("chapters");
        loadReaderChapter(startIdx >= 0 ? startIdx : 0);
      } else {
        loadReaderChapter(Math.min(state.currentNavIdx, Math.max(0, state.navItems.length - 1)));
      }
      loadJobs();
      loadHealth();
      showToast(t("toast_rebuilt"));
    } catch (err) {
      showToast(err.message, 5000);
    } finally {
      btn.disabled = false;
    }
  }

  async function saveCurrentEpubAs() {
    if (!state.currentJob || !state.currentJob.result) return;
    const btn = $("btn-save-as");
    btn.disabled = true;
    try {
      const res = await apiJson(`/api/jobs/${state.currentJob.job_id}/save-as`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!res.supported) {
        // Fallback to browser download if native dialog is unavailable (headless Linux)
        $("btn-download-epub").click();
        return;
      }
      if (res.cancelled || !res.saved_path) return;
      state.currentJob.output_copy = res.saved_path;
      renderResultMetrics(state.currentJob);
      showToast(`${t("toast_saved_to")} ${res.saved_path}`, 4800);
    } catch (err) {
      showToast(err.message, 4500);
    } finally {
      btn.disabled = false;
    }
  }

  async function openCurrentOutputFolder() {
    if (!state.currentJob) return;
    try {
      const res = await apiJson(`/api/jobs/${state.currentJob.job_id}/open-output-folder`, { method: "POST" });
      if (!res.opened && res.path) {
        showToast(res.path, 4500);
      }
    } catch (err) {
      showToast(err.message);
    }
  }

  /* ---------- Overlays ---------- */
  function openDrawer() {
    $("drawer-backdrop").classList.remove("hidden");
    $("history-drawer").classList.remove("hidden");
  }
  function openStatusModal() {
    renderSystemModal();
    $("drawer-backdrop").classList.remove("hidden");
    $("status-modal").classList.remove("hidden");
  }
  function closeOverlays() {
    $("drawer-backdrop").classList.add("hidden");
    $("history-drawer").classList.add("hidden");
    $("status-modal").classList.add("hidden");
    $("storage-modal").classList.add("hidden");
  }

  /* ---------- Event Wiring ---------- */
  function bindEvents() {
    $("btn-home").addEventListener("click", () => {
      closeEventStream();
      state.activeEditPage = null;
      showStage("upload");
      loadJobs();
      loadHealth();
    });
    $("lang-bn").addEventListener("click", () => {
      state.lang = "bn";
      localStorage.setItem("puthipress_lang", "bn");
      applyI18n();
    });
    $("lang-en").addEventListener("click", () => {
      state.lang = "en";
      localStorage.setItem("puthipress_lang", "en");
      applyI18n();
    });

    $("btn-history-drawer").addEventListener("click", openDrawer);
    $("btn-close-drawer").addEventListener("click", closeOverlays);
    $("btn-status-modal").addEventListener("click", openStatusModal);
    $("btn-open-install").addEventListener("click", openStatusModal);
    $("btn-close-modal").addEventListener("click", closeOverlays);
    $("btn-storage-modal").addEventListener("click", openStorageModal);
    $("btn-drive-tip-open").addEventListener("click", openStorageModal);
    $("btn-open-storage-inline").addEventListener("click", openStorageModal);
    $("btn-close-storage").addEventListener("click", closeOverlays);
    $("drawer-backdrop").addEventListener("click", closeOverlays);

    // Storage modal controls
    $("opt-storage-drive").addEventListener("change", (e) => {
      if (e.target.value !== CUSTOM_FOLDER_VALUE) {
        $("opt-storage-data-path").value = e.target.value;
      } else {
        $("opt-storage-data-path").focus();
      }
    });
    $("opt-storage-data-path").addEventListener("input", () => {
      $("opt-storage-drive").value = CUSTOM_FOLDER_VALUE;
    });
    $("opt-output-drive").addEventListener("change", (e) => {
      if (e.target.value === DEFAULT_OUTPUT_VALUE) {
        $("opt-storage-output-path").value = "";
      } else if (e.target.value !== CUSTOM_FOLDER_VALUE) {
        $("opt-storage-output-path").value = e.target.value;
      } else {
        $("opt-storage-output-path").focus();
      }
    });
    $("opt-storage-output-path").addEventListener("input", (e) => {
      $("opt-output-drive").value = e.target.value.trim() ? CUSTOM_FOLDER_VALUE : DEFAULT_OUTPUT_VALUE;
    });
    $("btn-browse-data").addEventListener("click", async () => {
      const picked = await browseNativeFolder($("opt-storage-data-path").value, "Select Working Data Folder");
      if (picked) {
        $("opt-storage-data-path").value = picked;
        $("opt-storage-drive").value = CUSTOM_FOLDER_VALUE;
      }
    });
    $("btn-browse-output").addEventListener("click", async () => {
      const picked = await browseNativeFolder($("opt-storage-output-path").value || $("opt-storage-data-path").value, "Select Output EPUB Folder");
      if (picked) {
        $("opt-storage-output-path").value = picked;
        $("opt-output-drive").value = CUSTOM_FOLDER_VALUE;
      }
    });
    $("btn-browse-book-output").addEventListener("click", async () => {
      const picked = await browseNativeFolder(
        $("opt-book-output-dir").value || state.health?.output_dir || "",
        "Select Output EPUB Folder for This Book"
      );
      if (picked) $("opt-book-output-dir").value = picked;
    });
    $("btn-apply-storage").addEventListener("click", applyStorageSettings);
    $("btn-clean-cache").addEventListener("click", () => runStorageCleanup("cache"));
    $("btn-clean-sources").addEventListener("click", () => runStorageCleanup("completed_sources"));

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeOverlays();
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s" && !$("pane-editor").classList.contains("hidden")) {
        e.preventDefault();
        saveActivePage(false).catch((err) => showToast(err.message));
      }
    });

    // Dropzone
    const dz = $("dropzone");
    const inp = $("pdf-input");
    dz.addEventListener("click", () => inp.click());
    dz.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        inp.click();
      }
    });
    inp.addEventListener("change", () => handlePdfFile(inp.files[0]));
    ["dragenter", "dragover"].forEach((ev) => {
      dz.addEventListener(ev, (e) => {
        e.preventDefault();
        dz.classList.add("drag-over");
      });
    });
    ["dragleave", "drop"].forEach((ev) => {
      dz.addEventListener(ev, (e) => {
        e.preventDefault();
        dz.classList.remove("drag-over");
      });
    });
    dz.addEventListener("drop", (e) => {
      const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) handlePdfFile(f);
    });

    // Workbench
    $("opt-include-cover").addEventListener("change", refreshCoverPreview);
    $("opt-auto-crop").addEventListener("change", refreshCoverPreview);
    $("custom-cover-input").addEventListener("change", async (e) => {
      const file = e.target.files[0];
      if (!file || !state.currentJob) return;
      try {
        const fd = new FormData();
        fd.append("file", file);
        await apiJson(`/api/jobs/${state.currentJob.job_id}/cover`, { method: "POST", body: fd });
        state.currentJob.has_custom_cover = true;
        state.coverBust = Date.now();
        $("opt-include-cover").checked = true;
        refreshCoverPreview();
        showToast(t("toast_cover_updated"));
      } catch (err) {
        showToast(err.message);
      } finally {
        e.target.value = "";
      }
    });

    document.querySelectorAll('input[name="mode"]').forEach((r) => r.addEventListener("change", updateModeUI));
    $("opt-gemini-model").addEventListener("change", updateModelNote);
    $("opt-gemini-custom-model").addEventListener("input", updateModelNote);
    $("opt-thinking-level").addEventListener("change", updateModelNote);
    $("btn-fetch-models").addEventListener("click", fetchLiveGeminiModels);
    $("btn-free-tier-preset").addEventListener("click", () => {
      $("opt-batch-size").value = "6";
      $("val-batch-size").textContent = fmtBatchLabel(6);
      $("opt-concurrency").value = "1";
      $("val-concurrency").textContent = "1";
      $("opt-max-rpm").value = "5";
      $("opt-media-res").value = "low";
      $("opt-thinking-level").value = "minimal";
      $("opt-auto-fallback").checked = true;
      updateModelNote();
      showToast(t("toast_free_preset_applied"), 4200);
    });
    $("btn-toggle-key").addEventListener("click", () => {
      const k = $("opt-gemini-key");
      const show = k.type === "password";
      k.type = show ? "text" : "password";
      $("btn-toggle-key").textContent = show ? "Hide" : "Show";
    });
    $("opt-batch-size").addEventListener("input", (e) => {
      $("val-batch-size").textContent = fmtBatchLabel(e.target.value);
    });
    $("opt-concurrency").addEventListener("input", (e) => {
      $("val-concurrency").textContent = e.target.value;
    });
    $("opt-line-height").addEventListener("input", (e) => {
      $("val-line-height").textContent = Number(e.target.value).toFixed(2);
    });

    $("btn-pick-another").addEventListener("click", () => {
      state.activeEditPage = null;
      showStage("upload");
    });
    $("btn-back-to-result").addEventListener("click", () => {
      if (state.currentJob && state.currentJob.result) openResultStage(state.currentJob, "chapters");
    });
    $("btn-open-manual-editor").addEventListener("click", () => {
      if (state.currentJob) openResultStage(state.currentJob, "pages");
    });
    $("convert-form").addEventListener("submit", (e) => {
      e.preventDefault();
      launchConversion(false);
    });
    $("btn-force-reconvert").addEventListener("click", () => launchConversion(true));

    // Progress buttons
    $("btn-cancel-job").addEventListener("click", async () => {
      if (!state.currentJob) return;
      $("btn-cancel-job").disabled = true;
      try {
        await apiJson(`/api/jobs/${state.currentJob.job_id}/cancel`, { method: "POST" });
      } catch (err) {
        showToast(err.message);
      }
    });
    $("btn-manual-recover").addEventListener("click", () => {
      if (state.currentJob) openResultStage(state.currentJob, "pages");
    });
    $("btn-resume-job").addEventListener("click", () => launchConversion(false));
    $("btn-edit-settings").addEventListener("click", () => {
      if (state.currentJob) populateWorkbench(state.currentJob);
      showStage("workbench");
    });
    $("btn-prog-new").addEventListener("click", () => showStage("upload"));

    // Result & reader
    $("btn-res-settings").addEventListener("click", () => {
      if (state.currentJob) populateWorkbench(state.currentJob);
      showStage("workbench");
    });
    $("btn-res-new").addEventListener("click", () => {
      state.activeEditPage = null;
      showStage("upload");
    });
    $("btn-save-as").addEventListener("click", saveCurrentEpubAs);
    $("btn-open-folder").addEventListener("click", openCurrentOutputFolder);
    $("tab-chapters").addEventListener("click", () => switchRailTab("chapters"));
    $("tab-pages").addEventListener("click", () => switchRailTab("pages"));
    $("btn-prev-ch").addEventListener("click", () => loadReaderChapter(state.currentNavIdx - 1));
    $("btn-next-ch").addEventListener("click", () => loadReaderChapter(state.currentNavIdx + 1));
    $("reader-iframe").addEventListener("load", styleReaderIframe);
    document.querySelectorAll(".swatch").forEach((sw) => {
      sw.addEventListener("click", () => {
        state.readerTheme = sw.dataset.theme;
        localStorage.setItem("puthipress_reader_theme", state.readerTheme);
        styleReaderIframe();
      });
    });
    $("btn-font-dec").addEventListener("click", () => {
      state.readerScale = Math.max(80, state.readerScale - 10);
      localStorage.setItem("puthipress_reader_scale", String(state.readerScale));
      styleReaderIframe();
    });
    $("btn-font-inc").addEventListener("click", () => {
      state.readerScale = Math.min(150, state.readerScale + 10);
      localStorage.setItem("puthipress_reader_scale", String(state.readerScale));
      styleReaderIframe();
    });

    // Editor
    $("editor-textarea").addEventListener("input", () => {
      state.dirtyEditor = true;
    });
    $("btn-prev-page").addEventListener("click", () => {
      const idx = state.pagesList.findIndex((p) => p.page === state.activeEditPage);
      if (idx > 0) openPageEditor(state.pagesList[idx - 1].page);
    });
    $("btn-next-page").addEventListener("click", () => {
      const idx = state.pagesList.findIndex((p) => p.page === state.activeEditPage);
      if (idx >= 0 && idx < state.pagesList.length - 1) openPageEditor(state.pagesList[idx + 1].page);
    });
    document.querySelectorAll(".md-chip[data-md-insert]").forEach((btn) => {
      btn.addEventListener("click", () => insertAtCursor(btn.dataset.mdInsert));
    });
    document.querySelectorAll(".md-chip[data-md-wrap]").forEach((btn) => {
      btn.addEventListener("click", () => insertAtCursor("", btn.dataset.mdWrap));
    });
    $("btn-attach-page-img").addEventListener("click", attachCurrentPageAsImage);
    $("btn-scan-zoom").addEventListener("click", () => {
      const sv = $("scan-viewer");
      const zoomed = sv.classList.toggle("zoomed");
      $("btn-scan-zoom").textContent = zoomed ? t("btn_zoom_fit") : t("btn_zoom_scan");
    });
    $("btn-save-page").addEventListener("click", () => {
      saveActivePage(false).catch((err) => showToast(err.message));
    });
    $("btn-rebuild-epub").addEventListener("click", rebuildCurrentEpub);
  }

  bindEvents();
  applyI18n();
  loadHealth();
  loadJobs();
})();
