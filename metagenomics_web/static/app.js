const root = document.querySelector("#page-root");
const page = document.querySelector(".layout").dataset.page;
const role = document.querySelector(".layout").dataset.role;

// Track which job row is selected per pipeline — so the step panel auto-refreshes
let _srSelectedJob  = null;
let _ontSelectedJob = null;

function fmtEta(seconds) {
  if (seconds === null || seconds === undefined) return "Estimating";
  if (seconds <= 0) return "Complete";
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m ${s}s`;
  return `${s}s`;
}

// Parse "YYYY-MM-DD HH:MM:SS" (server local time) → Date object
function _parseLocalDt(str) {
  if (!str) return null;
  const p = str.split(/[\s:\-]/);
  return new Date(+p[0], +p[1]-1, +p[2], +p[3]||0, +p[4]||0, +p[5]||0);
}

function _fmtDuration(seconds) {
  if (seconds <= 0) return "0s";
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return h ? `${h}h ${m}m` : m ? `${m}m ${s}s` : `${s}s`;
}

// Shows live elapsed time (always counting up from started_at) when job is running.
// Switches to "X remaining" only after enough steps complete to give a reliable estimate.
function fmtEtaOrElapsed(job) {
  if (job.status === "completed") return "Complete";
  if (job.status !== "running") return job.eta_seconds ? _fmtDuration(job.eta_seconds) : "—";

  // Always compute live elapsed from started_at so it keeps counting up
  const started = _parseLocalDt(job.started_at);
  const liveElapsed = started
    ? Math.max(0, Math.floor((Date.now() - started.getTime()) / 1000))
    : 0;

  const eta = job.eta_seconds;
  // Only show ETA when we have completed at least 1 step AND eta is plausible
  if (eta !== null && eta !== undefined && eta > 0 && job.completed_steps > 0) {
    return `${_fmtDuration(eta)} remaining`;
  }

  // Otherwise show live elapsed
  return liveElapsed > 0 ? `${_fmtDuration(liveElapsed)} elapsed` : "Starting…";
}

function badge(status) {
  const text = String(status || "queued");
  return `<span class="badge ${text}">${text}</span>`;
}

async function api(path, options = {}) {
  const res = await fetch(path, options);
  const type = res.headers.get("content-type") || "";
  const body = type.includes("application/json") ? await res.json() : await res.text();
  if (!res.ok) throw new Error(body.error || body || "Request failed");
  return body;
}

// ─────────────────────────────────────────────────────────────────────────────
// DASHBOARD — two completely separate pipeline tabs
// ─────────────────────────────────────────────────────────────────────────────

function dashboard() {
  root.innerHTML = `
    <div class="pipeline-select-banner">
      <p class="pipeline-select-hint">Select a pipeline to open its dashboard</p>
      <div class="mode-tabs">
        <button class="mode-tab" data-mode="short_read">
          <span class="mode-label">16S Short Read</span>
          <small class="mode-sub">Illumina Paired-End · fastp · BWA · EMU</small>
        </button>
        <button class="mode-tab" data-mode="long_read">
          <span class="mode-label">16S Long Read (ONT)</span>
          <small class="mode-sub">Oxford Nanopore · Nextflow wf-16s · EMU</small>
        </button>
      </div>
    </div>

    <div id="mode-short_read" hidden>${shortReadHTML()}</div>
    <div id="mode-long_read" hidden>${longReadHTML()}</div>
  `;

  // Mode switching — content is hidden until a card is clicked
  document.querySelectorAll(".mode-tab").forEach(btn => {
    btn.addEventListener("click", () => {
      const alreadyActive = btn.classList.contains("active");
      document.querySelectorAll(".mode-tab").forEach(t => { t.classList.remove("active"); t.classList.remove("ont-active"); });
      document.querySelector("#mode-short_read").hidden = true;
      document.querySelector("#mode-long_read").hidden  = true;

      if (!alreadyActive) {
        btn.classList.add("active");
        if (btn.dataset.mode === "long_read") btn.classList.add("ont-active");
        document.querySelector(`#mode-${btn.dataset.mode}`).hidden = false;
      }
    });
  });

  setupShortReadTab();
  setupLongReadTab();

  // Polling — refresh jobs table AND step panel for the selected job
  setInterval(async () => {
    const activeBtn = document.querySelector(".mode-tab.active");
    if (!activeBtn) return;
    if (activeBtn.dataset.mode === "short_read") {
      await loadSRJobs();
      if (_srSelectedJob) loadJobDetail(_srSelectedJob, "sr");
    } else {
      await loadONTJobs();
      if (_ontSelectedJob) loadJobDetail(_ontSelectedJob, "ont");
    }
  }, 5000);
}

// ─────────────────────────────────────────────────────────────────────────────
// SHORT READ TAB
// ─────────────────────────────────────────────────────────────────────────────

function shortReadHTML() {
  return `
    <div class="tabs" id="sr-tabs">
      <button class="tab active" data-tab="sr-run">Run Pipeline</button>
      <button class="tab" data-tab="sr-results">Results</button>
      <button class="tab" data-tab="sr-workflow">Workflow</button>
    </div>

    <div id="sr-run-tab">
      <section>
        <form id="sr-upload-form" class="panel upload-panel">
          <div class="panel-head">
            <div>
              <h2>New Short Read Analysis</h2>
              <p>Upload paired-end Illumina reads. Name files as <code>Sample_R1.fq.gz</code> and <code>Sample_R2.fq.gz</code>.</p>
            </div>
          </div>
          <div class="grid form-grid-2">
            <label>Run Number <input name="run_number" placeholder="Run-76B" required></label>
            <label>Batch / Library <input name="library_used" placeholder="IDT" required></label>
          </div>
          <label class="drop-zone" id="sr-drop-zone">
            <input id="sr-files" type="file" name="files" multiple accept=".gz,.fastq.gz,.fq.gz">
            <span>Drop paired .fq.gz files here or click to select</span>
            <small>Name files as Sample_R1.fq.gz / Sample_R2.fq.gz — up to 10 sample pairs per job.</small>
          </label>
          <div id="sr-file-summary" class="file-summary">No files selected</div>
          <div id="sr-sample-meta-table"></div>
          <button type="submit">Start Short Read Pipeline</button>
          <div id="sr-upload-message" class="form-message"></div>
        </form>
      </section>
      <section class="panel">
        <div class="panel-head">
          <div>
            <h2>Short Read Jobs</h2>
            <p>Live status for Illumina 16S analysis runs.</p>
          </div>
        </div>
        <div class="table-wrap"><table>
          <thead><tr><th>Job</th><th>User</th><th>Status</th><th>Files</th><th>Samples</th><th>Progress</th><th>ETA / Elapsed</th><th>Current Step</th><th></th></tr></thead>
          <tbody id="sr-jobs-body"></tbody>
        </table></div>
        <div id="sr-step-panel" class="step-panel">Select a job row to view pipeline steps.</div>
        <pre id="sr-job-log" class="job-log">Select a job row to view the latest log.</pre>
      </section>
    </div>

    <div id="sr-results-tab" hidden>
      <section class="panel">
        <div class="panel-head"><div><h2>Short Read Results</h2><p>FastQC, fastp, MultiQC, EMU abundance outputs.</p></div></div>
        <div id="sr-results-list" class="results-list"></div>
      </section>
    </div>

    <div id="sr-workflow-tab" hidden>
      ${srWorkflowMarkup()}
    </div>
  `;
}

function setupShortReadTab() {
  // Inner tab switching
  document.querySelectorAll("#sr-tabs .tab").forEach(btn => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#sr-tabs .tab").forEach(t => t.classList.remove("active"));
      btn.classList.add("active");
      document.querySelector("#sr-run-tab").hidden      = btn.dataset.tab !== "sr-run";
      document.querySelector("#sr-results-tab").hidden  = btn.dataset.tab !== "sr-results";
      document.querySelector("#sr-workflow-tab").hidden = btn.dataset.tab !== "sr-workflow";
      if (btn.dataset.tab === "sr-results") loadSROutputs();
    });
  });

  // File accumulator
  const input = document.querySelector("#sr-files");
  const dropZone = document.querySelector("#sr-drop-zone");
  const accum = new Map();

  const refreshSummary = () => {
    const files = [...accum.values()];
    const el = document.querySelector("#sr-file-summary");
    const tableEl = document.querySelector("#sr-sample-meta-table");
    if (!files.length) { el.textContent = "No files selected"; if (tableEl) tableEl.innerHTML = ""; return; }
    el.textContent = `${files.length} file${files.length !== 1 ? "s" : ""}: ${files.map(f => f.name).join(", ")}`;
    if (tableEl) updateSRSampleTable(files, tableEl);
  };

  const addFiles = fl => { [...fl].forEach(f => { if (!accum.has(f.name)) accum.set(f.name, f); }); refreshSummary(); };
  input.addEventListener("change", () => addFiles(input.files));
  ["dragenter", "dragover"].forEach(n => dropZone.addEventListener(n, e => { e.preventDefault(); dropZone.classList.add("dragging"); }));
  ["dragleave", "drop"].forEach(n => dropZone.addEventListener(n, e => { e.preventDefault(); dropZone.classList.remove("dragging"); }));
  dropZone.addEventListener("drop", e => addFiles(e.dataTransfer.files));

  document.querySelector("#sr-upload-form").addEventListener("submit", async e => {
    e.preventDefault();
    const msg = document.querySelector("#sr-upload-message");
    const files = [...accum.values()];
    if (!files.length) { msg.textContent = "No files selected."; return; }
    const pairs = detectPairs(files);
    if (Object.keys(pairs).length > 10) { msg.textContent = `Too many samples (${Object.keys(pairs).length}). Maximum is 10 pairs.`; return; }
    if (!Object.keys(pairs).length) { msg.textContent = "No valid R1/R2 pairs detected. Check filenames (Sample_R1.fq.gz / Sample_R2.fq.gz)."; return; }
    msg.textContent = "Uploading files and queueing analysis…";
    const metadata = collectSRMetadata();
    const form = new FormData();
    form.append("run_number", e.target.run_number.value);
    form.append("library_used", e.target.library_used.value);
    form.append("sample_metadata", JSON.stringify(metadata));
    files.forEach(f => form.append("files", f));
    try {
      const res = await api("/api/upload", { method: "POST", body: form });
      msg.textContent = `Job ${res.job_id} started.`;
      input.value = ""; accum.clear();
      document.querySelector("#sr-file-summary").textContent = "No files selected";
      const tableEl = document.querySelector("#sr-sample-meta-table");
      if (tableEl) tableEl.innerHTML = "";
      await loadSRJobs();
    } catch (err) { msg.textContent = err.message; }
  });

  loadSRJobs();
}

async function loadSRJobs() {
  const data = await api("/api/jobs?type=short_read");
  const body = document.querySelector("#sr-jobs-body");
  if (!body) return;
  body.innerHTML = data.jobs.map(job => `
    <tr data-job="${job.id}">
      <td>#${job.id}</td>
      <td>${escapeHtml(job.username)}</td>
      <td>${badge(job.status)}</td>
      <td>${job.input_file_count}</td>
      <td>${job.sample_count}</td>
      <td><div class="meter"><span style="width:${job.progress}%"></span></div><small>${job.progress}%</small></td>
      <td>${fmtEtaOrElapsed(job)}</td>
      <td>${escapeHtml(job.current_step || "")}</td>
      <td class="action-cell">
        ${job.status === "completed" ? `<a class="small report-btn" href="/api/jobs/${job.id}/report" target="_blank">&#128196; Report</a>` : ""}
        ${job.status === "completed" ? `<button class="small" data-archive="${job.id}">Move to History</button>` : ""}
        ${job.status === "running"   ? `<button class="small danger" data-cancel="${job.id}">Stop</button>` : ""}
        ${job.status !== "running"   ? `<button class="small danger" data-delete="${job.id}">Delete</button>` : ""}
      </td>
    </tr>`).join("") || `<tr><td colspan="9">No active short read jobs.</td></tr>`;

  body.querySelectorAll("tr[data-job]").forEach(row => {
    row.addEventListener("click", () => { _srSelectedJob = row.dataset.job; loadJobDetail(row.dataset.job, "sr"); });
  });
  attachJobActions(body, loadSRJobs);
}

async function loadSROutputs() {
  const data = await api("/api/jobs?all=1&type=short_read");
  const wrap = document.querySelector("#sr-results-list");
  if (!wrap) return;
  if (!data.jobs.length) { wrap.innerHTML = `<div class="empty">No short read results yet.</div>`; return; }
  const details = await Promise.all(data.jobs.map(async s => ({ summary: s, detail: await api(`/api/jobs/${s.id}/detail`) })));
  wrap.innerHTML = details.map(({ summary, detail }) => renderJobOutputCard(summary, detail)).join("");
  wrap.querySelectorAll("button[data-delete]").forEach(btn => {
    btn.addEventListener("click", async () => {
      if (!confirm(`Delete Job #${btn.dataset.delete}?`)) return;
      try { await api(`/api/jobs/${btn.dataset.delete}/delete`, { method: "POST" }); loadSROutputs(); } catch (err) { alert(err.message); }
    });
  });
}

function srWorkflowMarkup() {
  const steps = [
    ["Upload", "Paired FASTQ.GZ files (R1 + R2)"],
    ["Raw QC", "FastQC and MultiQC on raw reads"],
    ["Filtering", "fastp quality trimming and adapter removal"],
    ["Host Removal", "BWA-MEM alignment + samtools unmapped extraction"],
    ["Clean QC", "FastQC and MultiQC on host-removed reads"],
    ["Abundance", "EMU short-read classification (--type sr)"],
    ["Report", "fastp comparison Excel + clinical HTML report + Krona"]
  ];
  return `
    <section class="panel">
      <div class="panel-head"><div><h2>Short Read Workflow</h2><p>Illumina 16S rRNA paired-end analysis pipeline.</p></div></div>
      <div class="workflow">
        ${steps.map((s, i) => `<div class="workflow-step"><div class="workflow-index">${i + 1}</div><strong>${s[0]}</strong><span>${s[1]}</span></div>`).join("")}
      </div>
    </section>`;
}

// Short read sample pair detection and metadata
function detectPairs(files) {
  const SUFFIXES = ["_R1.fastq.gz", "_R2.fastq.gz", "_R1.fq.gz", "_R2.fq.gz"];
  const samples = {};
  files.forEach(f => {
    for (const suffix of SUFFIXES) {
      if (f.name.endsWith(suffix)) {
        const key = f.name.slice(0, -suffix.length);
        const slot = f.name.includes("_R1.") ? "R1" : "R2";
        samples[key] = samples[key] || {};
        samples[key][slot] = true;
        break;
      }
    }
  });
  return Object.fromEntries(Object.entries(samples).filter(([, v]) => v.R1 && v.R2));
}

function updateSRSampleTable(files, container) {
  const pairs = detectPairs(files);
  const keys = Object.keys(pairs).sort();
  if (!keys.length) { container.innerHTML = ""; return; }
  if (keys.length > 10) {
    container.innerHTML = `<div class="form-message">Too many samples (${keys.length}). Maximum is 10 pairs.</div>`;
    return;
  }
  const prev = {};
  container.querySelectorAll(".sname-input, .stype-input").forEach(inp => {
    prev[inp.dataset.key + "_" + inp.className.split(" ")[0]] = inp.value;
  });
  container.innerHTML = `
    <div class="sample-meta-wrap">
      <strong>${keys.length} sample pair${keys.length !== 1 ? "s" : ""} detected</strong>
      <table class="sample-meta-table">
        <thead><tr><th>File Sample ID</th><th>Sample Name / Label</th><th>Sample Type</th></tr></thead>
        <tbody>
          ${keys.map(key => `
            <tr>
              <td class="file-id-cell">${escapeHtml(key)}</td>
              <td><input class="sname-input" data-key="${escapeHtml(key)}" placeholder="e.g. Patient-001" value="${escapeHtml(prev[`sname-input_${key}`] || "")}"></td>
              <td><input class="stype-input" data-key="${escapeHtml(key)}" value="${escapeHtml(prev[`stype-input_${key}`] || "Endo tissue")}"></td>
            </tr>`).join("")}
        </tbody>
      </table>
    </div>`;
}

function collectSRMetadata() {
  const m = {};
  document.querySelectorAll("#sr-sample-meta-table .sname-input").forEach(inp => {
    m[inp.dataset.key] = m[inp.dataset.key] || {};
    m[inp.dataset.key].name = inp.value.trim();
  });
  document.querySelectorAll("#sr-sample-meta-table .stype-input").forEach(inp => {
    m[inp.dataset.key] = m[inp.dataset.key] || {};
    m[inp.dataset.key].type = inp.value.trim() || "Endo tissue";
  });
  return m;
}

// ─────────────────────────────────────────────────────────────────────────────
// LONG READ (ONT) TAB
// ─────────────────────────────────────────────────────────────────────────────

function longReadHTML() {
  return `
    <div class="tabs" id="ont-tabs">
      <button class="tab active" data-tab="ont-run">Run ONT Pipeline</button>
      <button class="tab" data-tab="ont-results">Results</button>
      <button class="tab" data-tab="ont-workflow">Workflow</button>
    </div>

    <div id="ont-run-tab">
      <section>
        <form id="ont-upload-form" class="panel upload-panel ont-panel">
          <div class="panel-head">
            <div>
              <h2>New ONT Analysis</h2>
              <p>Select a <strong>barcode folder</strong> (or the run output folder containing barcode subfolders). Each subfolder = one sample. All <code>.fastq.gz</code> files inside are processed together.</p>
            </div>
            <div class="ont-badge-wrap"><span class="ont-badge">ONT Nanopore</span></div>
          </div>
          <div class="grid form-grid-2">
            <label>Run Number <input name="run_number" placeholder="Run-ONT01" required></label>
            <label>Batch / Library <input name="library_used" placeholder="ONT-16S" required></label>
          </div>
          <label>Sample Name <small style="font-weight:400;color:var(--muted)">(used when uploading individual files without a folder — e.g. barcode16)</small>
            <input id="ont-sample-name" name="sample_name" placeholder="e.g. barcode16">
          </label>
          <div class="ont-file-inputs">
            <label class="drop-zone ont-drop" id="ont-drop-zone">
              <input id="ont-folder-input" type="file" webkitdirectory>
              <span>Click to select a folder</span>
              <small>Select your barcode folder (e.g. barcode01/) or the run folder containing multiple barcode subfolders. The folder name = sample name.</small>
            </label>
            <div class="ont-or-divider">— or select individual .fastq.gz files —</div>
            <label class="ont-file-alt">
              <input id="ont-files" type="file" multiple accept=".gz,.fastq.gz,.fq.gz">
              Select individual .fastq.gz files
            </label>
          </div>
          <div id="ont-file-summary" class="file-summary">No files selected</div>
          <div id="ont-sample-meta-table"></div>
          <button type="submit" class="ont-submit">Start ONT Pipeline</button>
          <div id="ont-upload-message" class="form-message"></div>
        </form>
      </section>
      <section class="panel">
        <div class="panel-head">
          <div>
            <h2>ONT Analysis Jobs</h2>
            <p>Live status for Nanopore 16S long-read analysis runs.</p>
          </div>
        </div>
        <div class="table-wrap"><table>
          <thead><tr><th>Job</th><th>User</th><th>Status</th><th>Files</th><th>Samples</th><th>Progress</th><th>ETA / Elapsed</th><th>Current Step</th><th></th></tr></thead>
          <tbody id="ont-jobs-body"></tbody>
        </table></div>
        <div id="ont-step-panel" class="step-panel">Select a job row to view pipeline steps.</div>
        <pre id="ont-job-log" class="job-log">Select a job row to view the latest log.</pre>
      </section>
    </div>

    <div id="ont-results-tab" hidden>
      <section class="panel">
        <div class="panel-head"><div><h2>ONT Results</h2><p>Nextflow 16S, EMU long-read abundance, Krona charts and clinical report.</p></div></div>
        <div id="ont-results-list" class="results-list"></div>
      </section>
    </div>

    <div id="ont-workflow-tab" hidden>
      ${ontWorkflowMarkup()}
    </div>
  `;
}

function setupLongReadTab() {
  // Inner tab switching
  document.querySelectorAll("#ont-tabs .tab").forEach(btn => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#ont-tabs .tab").forEach(t => t.classList.remove("active"));
      btn.classList.add("active");
      document.querySelector("#ont-run-tab").hidden      = btn.dataset.tab !== "ont-run";
      document.querySelector("#ont-results-tab").hidden  = btn.dataset.tab !== "ont-results";
      document.querySelector("#ont-workflow-tab").hidden = btn.dataset.tab !== "ont-workflow";
      if (btn.dataset.tab === "ont-results") loadONTOutputs();
    });
  });

  // Accumulator keyed by webkitRelativePath (or filename for plain files)
  const accum = new Map();   // key → File object

  const refreshSummary = () => {
    const files = [...accum.values()];
    const el = document.querySelector("#ont-file-summary");
    const tableEl = document.querySelector("#ont-sample-meta-table");
    // Only count valid FASTQ files
    const fastqFiles = files.filter(f => /\.(fastq|fq)(\.gz)?$/i.test(f.name));
    if (!fastqFiles.length) {
      el.textContent = "No files selected";
      if (tableEl) tableEl.innerHTML = "";
      return;
    }
    const groups = groupONTSamples(files);
    const sampleCount = Object.keys(groups).length;
    const totalFiles = Object.values(groups).flat().length;
    el.textContent = `${sampleCount} sample${sampleCount !== 1 ? "s" : ""} detected · ${totalFiles} file${totalFiles !== 1 ? "s" : ""} total`;
    if (tableEl) updateONTSampleTable(groups, tableEl);
  };

  // Add files — use webkitRelativePath as key when available to avoid duplicates
  const addFiles = fl => {
    [...fl].forEach(f => {
      const key = f.webkitRelativePath || f.name;
      if (!accum.has(key)) accum.set(key, f);
    });
    refreshSummary();
  };

  // Folder picker (webkitdirectory)
  const folderInput = document.querySelector("#ont-folder-input");
  const dropZone = document.querySelector("#ont-drop-zone");
  folderInput.addEventListener("change", () => addFiles(folderInput.files));
  ["dragenter", "dragover"].forEach(n => dropZone.addEventListener(n, e => { e.preventDefault(); dropZone.classList.add("dragging"); }));
  ["dragleave", "drop"].forEach(n => dropZone.addEventListener(n, e => { e.preventDefault(); dropZone.classList.remove("dragging"); }));
  dropZone.addEventListener("drop", e => addFiles(e.dataTransfer.files));

  // Individual file picker (fallback)
  const fileInput = document.querySelector("#ont-files");
  fileInput.addEventListener("change", () => addFiles(fileInput.files));

  document.querySelector("#ont-upload-form").addEventListener("submit", async e => {
    e.preventDefault();
    const msg = document.querySelector("#ont-upload-message");
    const files = [...accum.values()];
    const groups = groupONTSamples(files);
    const sampleNames = Object.keys(groups);
    if (!sampleNames.length) { msg.textContent = "No valid .fastq.gz / .fq.gz files detected."; return; }
    if (sampleNames.length > 10) { msg.textContent = `Too many samples (${sampleNames.length}). Maximum is 10.`; return; }
    msg.textContent = "Uploading Nanopore files and queueing analysis…";
    const metadata = collectONTMetadata();
    const form = new FormData();
    form.append("run_number", e.target.run_number.value);
    form.append("library_used", e.target.library_used.value);
    form.append("sample_name", (document.querySelector("#ont-sample-name")?.value || "").trim());
    form.append("sample_metadata", JSON.stringify(metadata));
    // Send each file with its relative path embedded as the filename
    files.forEach(f => {
      const relPath = f.webkitRelativePath || f.name;
      const fileWithPath = new File([f], relPath, { type: f.type });
      form.append("files", fileWithPath);
    });
    try {
      const res = await api("/api/upload_ont", { method: "POST", body: form });
      msg.textContent = `ONT Job ${res.job_id} started.`;
      accum.clear();
      folderInput.value = ""; fileInput.value = "";
      document.querySelector("#ont-file-summary").textContent = "No files selected";
      const tableEl = document.querySelector("#ont-sample-meta-table");
      if (tableEl) tableEl.innerHTML = "";
      await loadONTJobs();
    } catch (err) { msg.textContent = err.message; }
  });

  loadONTJobs();
}

async function loadONTJobs() {
  const data = await api("/api/jobs?type=long_read");
  const body = document.querySelector("#ont-jobs-body");
  if (!body) return;
  body.innerHTML = data.jobs.map(job => `
    <tr data-job="${job.id}">
      <td>#${job.id}</td>
      <td>${escapeHtml(job.username)}</td>
      <td>${badge(job.status)}</td>
      <td>${job.input_file_count}</td>
      <td>${job.sample_count}</td>
      <td><div class="meter"><span style="width:${job.progress}%"></span></div><small>${job.progress}%</small></td>
      <td>${fmtEtaOrElapsed(job)}</td>
      <td>${escapeHtml(job.current_step || "")}</td>
      <td class="action-cell">
        ${job.status === "completed" ? `<a class="small report-btn" href="/api/jobs/${job.id}/report" target="_blank">&#128196; Report</a>` : ""}
        ${job.status === "completed" ? `<button class="small" data-archive="${job.id}">Move to History</button>` : ""}
        ${job.status === "running"   ? `<button class="small danger" data-cancel="${job.id}">Stop</button>` : ""}
        ${job.status !== "running"   ? `<button class="small danger" data-delete="${job.id}">Delete</button>` : ""}
      </td>
    </tr>`).join("") || `<tr><td colspan="9">No ONT jobs yet.</td></tr>`;

  body.querySelectorAll("tr[data-job]").forEach(row => {
    row.addEventListener("click", () => { _ontSelectedJob = row.dataset.job; loadJobDetail(row.dataset.job, "ont"); });
  });
  attachJobActions(body, loadONTJobs);
}

async function loadONTOutputs() {
  const data = await api("/api/jobs?all=1&type=long_read");
  const wrap = document.querySelector("#ont-results-list");
  if (!wrap) return;
  if (!data.jobs.length) { wrap.innerHTML = `<div class="empty">No ONT results yet.</div>`; return; }
  const details = await Promise.all(data.jobs.map(async s => ({ summary: s, detail: await api(`/api/jobs/${s.id}/detail`) })));
  wrap.innerHTML = details.map(({ summary, detail }) => renderJobOutputCard(summary, detail)).join("");
  wrap.querySelectorAll("button[data-delete]").forEach(btn => {
    btn.addEventListener("click", async () => {
      if (!confirm(`Delete Job #${btn.dataset.delete}?`)) return;
      try { await api(`/api/jobs/${btn.dataset.delete}/delete`, { method: "POST" }); loadONTOutputs(); } catch (err) { alert(err.message); }
    });
  });
}

function ontWorkflowMarkup() {
  const steps = [
    ["Upload", "Single-end Nanopore FASTQ.GZ (one file per sample)"],
    ["Nextflow wf-16s", "EPI2ME epi2me-labs/wf-16s — host removal + alignment (minimap2)"],
    ["BAM to FASTQ", "samtools fastq — extract clean host-removed reads"],
    ["EMU abundance", "EMU long-read classification (--type map-ont, -K 200000000)"],
    ["Krona plot", "ktImportText interactive taxonomy chart"],
    ["Clinical Report", "Clinical HTML report matching Anderson PDF template"]
  ];
  return `
    <section class="panel ont-panel">
      <div class="panel-head"><div><h2>ONT Long Read Workflow</h2><p>Oxford Nanopore 16S rRNA single-read analysis pipeline.</p></div></div>
      <div class="workflow ont-workflow">
        ${steps.map((s, i) => `<div class="workflow-step ont-step"><div class="workflow-index ont-index">${i + 1}</div><strong>${s[0]}</strong><span>${s[1]}</span></div>`).join("")}
      </div>
    </section>`;
}

// ONT: group files by their parent folder (barcode folder = sample name).
// CRITICAL: flat files (no folder) ALL go into ONE sample — they are chunks of the same run.
//
// webkitRelativePath examples (when using folder picker):
//   run001/barcode01/FAT_0001.fastq.gz  →  parent = barcode01
//   barcode01/FAT_0001.fastq.gz         →  parent = barcode01
//   FAT_0001.fastq.gz                   →  flat → ONE sample (name from #ont-sample-name or "ONT_Sample")
function groupONTSamples(files) {
  const groups = {};
  const flatFiles = [];

  [...files].forEach(f => {
    if (!/\.(fastq|fq)(\.gz)?$/i.test(f.name)) return;
    const relPath = f.webkitRelativePath || "";
    const parts   = relPath.split("/").filter(Boolean);
    if (parts.length >= 2) {
      // Has folder structure — immediate parent = sample name
      const sample = parts[parts.length - 2];
      groups[sample] = groups[sample] || [];
      groups[sample].push(f);
    } else {
      // No folder — collect for one merged sample
      flatFiles.push(f);
    }
  });

  if (flatFiles.length > 0) {
    const nameEl   = document.querySelector("#ont-sample-name");
    const flatName = (nameEl && nameEl.value.trim()) || "ONT_Sample";
    groups[flatName] = (groups[flatName] || []).concat(flatFiles);
  }

  return groups;
}

function updateONTSampleTable(groups, container) {
  const keys = Object.keys(groups).sort();
  if (!keys.length) { container.innerHTML = ""; return; }
  if (keys.length > 10) {
    container.innerHTML = `<div class="form-message">Too many samples (${keys.length}). Maximum is 10.</div>`;
    return;
  }
  const prev = {};
  container.querySelectorAll(".ont-sname-input, .ont-stype-input").forEach(inp => {
    prev[inp.dataset.key + "_" + inp.className.split(" ")[0]] = inp.value;
  });
  container.innerHTML = `
    <div class="sample-meta-wrap ont-sample-wrap">
      <strong>${keys.length} ONT sample${keys.length !== 1 ? "s" : ""} detected — assign labels below (optional)</strong>
      <table class="sample-meta-table">
        <thead><tr><th>Folder / Sample ID</th><th>File Count</th><th>Sample Name / Label</th><th>Sample Type</th></tr></thead>
        <tbody>
          ${keys.map(key => `
            <tr>
              <td class="file-id-cell">${escapeHtml(key)}</td>
              <td><small>${groups[key].length} file${groups[key].length !== 1 ? "s" : ""}</small></td>
              <td><input class="ont-sname-input" data-key="${escapeHtml(key)}" placeholder="e.g. Patient-001" value="${escapeHtml(prev[`ont-sname-input_${key}`] || "")}"></td>
              <td><input class="ont-stype-input" data-key="${escapeHtml(key)}" value="${escapeHtml(prev[`ont-stype-input_${key}`] || "Nanopore")}"></td>
            </tr>`).join("")}
        </tbody>
      </table>
    </div>`;
}

function collectONTMetadata() {
  const m = {};
  document.querySelectorAll("#ont-sample-meta-table .ont-sname-input").forEach(inp => {
    m[inp.dataset.key] = m[inp.dataset.key] || {};
    m[inp.dataset.key].name = inp.value.trim();
  });
  document.querySelectorAll("#ont-sample-meta-table .ont-stype-input").forEach(inp => {
    m[inp.dataset.key] = m[inp.dataset.key] || {};
    m[inp.dataset.key].type = inp.value.trim() || "Nanopore";
  });
  return m;
}

// ─────────────────────────────────────────────────────────────────────────────
// SHARED JOB UTILITIES
// ─────────────────────────────────────────────────────────────────────────────

async function loadJobDetail(id, prefix) {
  const panelId = prefix === "ont" ? "#ont-step-panel" : "#sr-step-panel";
  const logId   = prefix === "ont" ? "#ont-job-log"    : "#sr-job-log";
  const [detail, log] = await Promise.all([api(`/api/jobs/${id}/detail`), api(`/api/jobs/${id}/log`)]);
  const panel = document.querySelector(panelId);
  const logEl = document.querySelector(logId);
  if (panel) panel.innerHTML = `
    <h3>Job #${id} Step Progress</h3>
    <div class="steps">
      ${detail.steps.map(s => `<div class="step ${s.status}"><span>${escapeHtml(s.label)}</span><strong>${escapeHtml(s.status)}</strong></div>`).join("") || "No steps available."}
    </div>`;
  if (logEl) logEl.textContent = log || "No log output yet.";
}

function attachJobActions(body, reloadFn) {
  body.querySelectorAll("button[data-archive]").forEach(btn => {
    btn.addEventListener("click", async e => {
      e.stopPropagation();
      await api(`/api/jobs/${btn.dataset.archive}/archive`, { method: "POST" });
      await reloadFn();
    });
  });
  body.querySelectorAll("button[data-cancel]").forEach(btn => {
    btn.addEventListener("click", async e => {
      e.stopPropagation();
      if (!confirm(`Stop Job #${btn.dataset.cancel}? This cannot be undone.`)) return;
      try { await api(`/api/jobs/${btn.dataset.cancel}/cancel`, { method: "POST" }); await reloadFn(); } catch (err) { alert(err.message); }
    });
  });
  body.querySelectorAll("button[data-delete]").forEach(btn => {
    btn.addEventListener("click", async e => {
      e.stopPropagation();
      if (!confirm(`Delete Job #${btn.dataset.delete} and all files? This cannot be undone.`)) return;
      try { await api(`/api/jobs/${btn.dataset.delete}/delete`, { method: "POST" }); await reloadFn(); } catch (err) { alert(err.message); }
    });
  });
}

function renderJobOutputCard(summary, detail) {
  const meta = [
    summary.run_number  ? `Run: ${escapeHtml(summary.run_number)}`   : null,
    summary.library_used ? `Batch: ${escapeHtml(summary.library_used)}` : null,
  ].filter(Boolean).join(" &nbsp;|&nbsp; ");
  let sampleMeta = {};
  try { sampleMeta = JSON.parse(detail.job.sample_metadata || "{}"); } catch { sampleMeta = {}; }
  return `
    <article class="output-job">
      <header>
        <div>
          <h3>Job #${summary.id} &nbsp;<span class="job-status">${badge(summary.status)}</span></h3>
          <p class="job-meta-line">${escapeHtml(summary.username || "")} &nbsp;·&nbsp; ${escapeHtml(summary.created_at)}</p>
          ${meta ? `<p class="job-meta-tags">${meta}</p>` : ""}
        </div>
        <div class="job-actions">
          ${summary.status === "completed" ? `<a class="small report-btn" href="/api/jobs/${summary.id}/report" target="_blank">&#128196; Report</a>` : ""}
          <a class="download-all" href="/download/jobs/${summary.id}/all.zip">Download All</a>
          ${summary.status !== "running" ? `<button class="small danger" data-delete="${summary.id}">Delete Job</button>` : ""}
        </div>
      </header>
      <div class="output-files">
        ${renderOutputFolders(summary.id, detail.outputs, sampleMeta)}
      </div>
    </article>`;
}

function renderOutputFolders(jobId, outputs, sampleMeta = {}) {
  if (!outputs.length) return `<div class="empty">No output files yet.</div>`;

  const SAMPLE_SUFFIXES = {
    "_raw_fastqc":   "Raw FastQC",
    "_clean_fastqc": "Clean FastQC",
    "_fastp":        "fastp QC",
    "_emuresults":   "EMU Abundance",
    "_host_removed": "Host-Removed FASTQ",
    "_host_bam":     "Host BAM",
    "_nextflow":     "Nextflow Output",
  };
  const SHARED_LABELS = {
    "multiqc":            "MultiQC Reports",
    "reports":            "Summary Reports",
    "host_contamination": "Host Contamination",
    "pipeline_log":       "Pipeline Log",
  };

  const samples = {};
  const shared = {};

  outputs.forEach(file => {
    const parts = file.path.split("/");
    const folder = parts.length > 2 && parts[0] === "results" ? parts[1] : parts[0];
    if (SHARED_LABELS[folder]) { const lbl = SHARED_LABELS[folder]; shared[lbl] = shared[lbl] || []; shared[lbl].push(file); return; }
    let matched = false;
    for (const [suffix, label] of Object.entries(SAMPLE_SUFFIXES)) {
      if (folder.endsWith(suffix)) {
        const sname = folder.slice(0, -suffix.length);
        samples[sname] = samples[sname] || {};
        samples[sname][label] = samples[sname][label] || [];
        samples[sname][label].push(file);
        matched = true; break;
      }
    }
    if (!matched) { shared[folder] = shared[folder] || []; shared[folder].push(file); }
  });

  const fileLink = f => `
    <a class="output-file" href="/download/jobs/${jobId}/file?path=${encodeURIComponent(f.path)}" download>
      <span>${escapeHtml(f.name)}</span>
      <small>${escapeHtml(f.kind)} &nbsp;·&nbsp; ${formatSize(f.size)}</small>
    </a>`;

  let html = "";
  for (const [sname, cats] of Object.entries(samples).sort()) {
    const total = Object.values(cats).flat().length;
    const meta = sampleMeta[sname] || {};
    const display = meta.name ? `${escapeHtml(meta.name)} <span class="sample-id">(${escapeHtml(sname)})</span>` : escapeHtml(sname);
    const typeTag = meta.type ? `<span class="sample-type-tag">${escapeHtml(meta.type)}</span>` : "";
    html += `
      <details class="sample-folder" open>
        <summary class="sample-summary">
          <span class="sample-badge">SAMPLE</span>
          <strong>${display}</strong>
          ${typeTag}
          <small>${total} file${total !== 1 ? "s" : ""}</small>
        </summary>
        <div class="sample-categories">
          ${Object.entries(cats).map(([cat, files]) => `
            <details class="output-folder nested" open>
              <summary>${escapeHtml(cat)} <small>${files.length} file${files.length !== 1 ? "s" : ""}</small></summary>
              ${files.map(fileLink).join("")}
            </details>`).join("")}
        </div>
      </details>`;
  }
  for (const [label, files] of Object.entries(shared).sort()) {
    html += `
      <details class="output-folder" open>
        <summary>${escapeHtml(label)} <small>${files.length} file${files.length !== 1 ? "s" : ""}</small></summary>
        ${files.map(fileLink).join("")}
      </details>`;
  }
  return html;
}

// ─────────────────────────────────────────────────────────────────────────────
// ADMIN PAGE
// ─────────────────────────────────────────────────────────────────────────────

function admin() {
  root.innerHTML = `
    <section class="grid two">
      <form id="user-form" class="panel">
        <div class="panel-head"><div><h2>Add User</h2><p>Only admins can create accounts.</p></div></div>
        <label>Username <input name="username" required pattern="[A-Za-z0-9_.-]{3,40}"></label>
        <label>Password <input name="password" type="password" required minlength="8"></label>
        <label>Role <select name="role"><option value="user">User</option><option value="admin">Admin</option></select></label>
        <button type="submit">Create Account</button>
        <div id="user-message" class="form-message"></div>
      </form>
      <section class="panel">
        <div class="panel-head"><div><h2>Active Access</h2><p>Remove users when access is no longer required.</p></div></div>
        <div class="table-wrap"><table>
          <thead><tr><th>User</th><th>Role</th><th>Created</th><th>Status</th><th></th></tr></thead>
          <tbody id="users-body"></tbody>
        </table></div>
      </section>
    </section>
  `;
  document.querySelector("#user-form").addEventListener("submit", async e => {
    e.preventDefault();
    const msg = document.querySelector("#user-message");
    try {
      await api("/api/users", { method: "POST", body: new URLSearchParams(new FormData(e.target)) });
      msg.textContent = "User created.";
      e.target.reset();
      loadUsers();
    } catch (err) { msg.textContent = err.message; }
  });
  loadUsers();
}

async function loadUsers() {
  const data = await api("/api/users");
  document.querySelector("#users-body").innerHTML = data.users.map(u => `
    <tr>
      <td>${escapeHtml(u.username)}</td>
      <td>${escapeHtml(u.role)}</td>
      <td>${escapeHtml(u.created_at)}</td>
      <td>${u.active ? "Active" : "Removed"}</td>
      <td>${u.active ? `<button class="small danger" data-user="${u.id}">Remove</button>` : ""}</td>
    </tr>`).join("");
  document.querySelectorAll("button[data-user]").forEach(btn => {
    btn.addEventListener("click", async () => {
      if (!confirm("Remove this user account?")) return;
      await api(`/api/users/${btn.dataset.user}/delete`, { method: "POST" });
      loadUsers();
    });
  });
}

// ─────────────────────────────────────────────────────────────────────────────
// HISTORY PAGE
// ─────────────────────────────────────────────────────────────────────────────

async function history() {
  root.innerHTML = `
    <section class="panel">
      <div class="panel-head"><div><h2>Completed Analysis History</h2><p>Jobs moved from the dashboard after completion.</p></div></div>
      <div class="table-wrap"><table>
        <thead><tr><th>Job</th><th>Type</th><th>User</th><th>Completed</th><th>Run</th><th>Library</th><th>Samples</th><th>Outputs</th><th>Report</th><th></th></tr></thead>
        <tbody id="history-body"></tbody>
      </table></div>
    </section>`;
  await loadHistory();
}

async function loadHistory() {
  const data = await api("/api/jobs?history=1");
  const tbody = document.querySelector("#history-body");
  if (!tbody) return;
  tbody.innerHTML = data.jobs.map(job => {
    const typeTag = job.pipeline_type === "long_read"
      ? `<span class="badge ont-type">ONT</span>`
      : `<span class="badge sr-type">Short Read</span>`;
    return `
      <tr>
        <td>#${job.id}</td>
        <td>${typeTag}</td>
        <td>${escapeHtml(job.username || "")}</td>
        <td>${escapeHtml(job.completed_at || "")}</td>
        <td>${escapeHtml(job.run_number || "")}</td>
        <td>${escapeHtml(job.library_used || "")}</td>
        <td>${job.sample_count}</td>
        <td><a href="/download/jobs/${job.id}/all.zip">Download All</a></td>
        <td><a class="small report-btn" href="/api/jobs/${job.id}/report" target="_blank">&#128196; Report</a></td>
        <td><button class="small danger" data-delete="${job.id}">Delete</button></td>
      </tr>`;
  }).join("") || `<tr><td colspan="10">No jobs in history yet.</td></tr>`;
  tbody.querySelectorAll("button[data-delete]").forEach(btn => {
    btn.addEventListener("click", async () => {
      if (!confirm(`Delete Job #${btn.dataset.delete}?`)) return;
      try { await api(`/api/jobs/${btn.dataset.delete}/delete`, { method: "POST" }); await loadHistory(); } catch (err) { alert(err.message); }
    });
  });
}

// ─────────────────────────────────────────────────────────────────────────────
// SECURITY PAGE
// ─────────────────────────────────────────────────────────────────────────────

function security() {
  root.innerHTML = `
    <section class="grid two">
      <form id="password-form" class="panel">
        <div class="panel-head"><div><h2>Change Password</h2><p>Update the password for the signed-in account.</p></div></div>
        <label>Current Password <input name="current_password" type="password" required autocomplete="current-password"></label>
        <label>New Password <input name="new_password" type="password" required minlength="8" autocomplete="new-password"></label>
        <label>Confirm New Password <input name="confirm_password" type="password" required minlength="8" autocomplete="new-password"></label>
        <button type="submit">Update Password</button>
        <div id="password-message" class="form-message"></div>
      </form>
      <section class="panel">
        <div class="panel-head"><div><h2>Access Control</h2><p>Admin user creation and removal remains in the Users page.</p></div></div>
        <div class="assurance">
          <div><strong>Authentication</strong><span>Each user signs in with their own username and password.</span></div>
          <div><strong>Admin Rights</strong><span>Admins can add users, remove users, and change passwords.</span></div>
          <div><strong>LAN Usage</strong><span>Other systems use the browser; all tools run on the mother system.</span></div>
        </div>
      </section>
    </section>`;
  document.querySelector("#password-form").addEventListener("submit", async e => {
    e.preventDefault();
    const msg = document.querySelector("#password-message");
    try {
      await api("/api/password", { method: "POST", body: new URLSearchParams(new FormData(e.target)) });
      msg.textContent = "Password updated.";
      e.target.reset();
    } catch (err) { msg.textContent = err.message; }
  });
}

// ─────────────────────────────────────────────────────────────────────────────
// UTILITIES
// ─────────────────────────────────────────────────────────────────────────────

function formatSize(bytes) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = Number(bytes || 0), u = 0;
  while (v >= 1024 && u < units.length - 1) { v /= 1024; u++; }
  return `${v.toFixed(u ? 1 : 0)} ${units[u]}`;
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#039;"}[ch]));
}

// ─────────────────────────────────────────────────────────────────────────────
// ROUTER
// ─────────────────────────────────────────────────────────────────────────────

if (page === "dashboard") dashboard();
if (page === "admin")     admin();
if (page === "history")   history();
if (page === "security")  security();
