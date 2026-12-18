let jobOffset = 0, queuePaused = false, jobGeneration = 0;
let jobController = null;
const jobPageSize = 50;
function transferStats(job) {
  const percent = `${Math.round(job.status === "done" ? 100 : job.percent || 0)}%`;
  const progress = job.status === "uploading"
    ? "Copying " + bytes(job.upload_bytes) + " / " + bytes(job.upload_total_bytes)
    : bytes(job.downloaded_bytes) + (job.total_bytes ? " / " + bytes(job.total_bytes) : "");
  return percent + " · " + progress + " " + (job.speed || "") + (job.eta && job.status === "running" ? " · " + job.eta + " left" : "")
    + " · attempt " + job.attempts
    + (job.status === "retry_wait" ? " · retry " + new Date(job.next_attempt_at * 1000).toLocaleTimeString() : "");
}
function cardStructure(job) {
  return JSON.stringify([job.status, job.title, job.show, job.url, job.error, job.attempts,
    job.download_complete, job.next_attempt_at, Boolean(job.has_log || job.log?.length), Boolean(job.held)]);
}
function row(job) {
  const active = ["queued", "running", "uploading", "paused", "retry_wait"].includes(job.status);
  const retry = ["error", "cancelled"].includes(job.status);
  const button = (operation, text, title = "") => `<button class="job-btn" data-action="${operation}" data-job-id="${job.id}" title="${title}">${text}</button>`;
  const hasLog = job.has_log || job.log?.length;
  return `<div class="job ${job.status}" data-job-id="${job.id}">
    <div class="job-top">
      <div style="min-width:0;flex:1">
        <div class="job-title">${escapeHtml(job.title || job.show || "Resolving…")}</div>
        <div class="job-url">${escapeHtml(job.url)}</div>
      </div>
      <div class="job-right">
        ${job.queue_position ? queueControls(job) : ""}
        ${job.status === "paused" ? button("resume", "Resume", "Resume this download only") : active ? button("pause", "Pause", "Pause this download only. The rest of the queue keeps going.") : ""}
        ${active ? button("cancel", "Cancel") : ""}
        ${retry ? button("retry", job.download_complete ? "Retry upload" : "Retry") : ""}
        ${!active ? button("remove", "Remove", "Remove this job and its staged files. Completed history is retained.") : ""}
        <span class="job-state ${job.status}">${escapeHtml(job.status === "paused" && job.held ? "paused by you" : job.status.replace("_", " "))}</span>
      </div>
    </div>
    <div class="bar"><span style="width:${Math.max(0, Math.min(100, job.percent || 0))}%"></span></div>
    <div class="stats">${escapeHtml(transferStats(job))}</div>
    ${job.error ? `<div class="err">${escapeHtml(job.error)}</div>` : ""}
    ${hasLog ? `<details data-log="${job.id}"><summary>Log</summary><pre>${escapeHtml(job.log?.join("\n") || "Open to load log output.")}</pre></details>` : ""}
  </div>`;
}
// Queue position box and "Move to top" for waiting downloads. Lower numbers go first.
function queueControls(job) {
  return `<label class="queue-pos" title="Queue position: 1 downloads next. Type a number and press Enter.">#<input type="number" min="1" value="${job.queue_position}" data-move="${job.id}" aria-label="Queue position for ${escapeHtml(job.title || job.url)}"></label>
    <button class="job-btn" data-action="top" data-job-id="${job.id}" ${job.queue_position === 1 ? "hidden" : ""}>Move to top</button>`;
}
function updateQueueControls(card, job) {
  const input = card.querySelector("input[data-move]");
  if (!input || !job.queue_position) return;
  if (document.activeElement !== input && input.value !== String(job.queue_position)) input.value = job.queue_position;
  card.querySelector('[data-action="top"]').hidden = job.queue_position === 1;
}
async function moveJob(jobId, position) {
  const result = await api(`/api/jobs/${encodeURIComponent(jobId)}/move`, {position});
  toast(result.position === 1 ? "Moved to the top of the queue." : `Moved to position ${result.position.toLocaleString()}.`);
  await refresh();
}
$("jobs").addEventListener("change", async event => {
  const input = event.target.closest("input[data-move]");
  if (!input) return;
  const position = Math.floor(Number(input.value));
  if (!Number.isFinite(position) || position < 1) { toast("Enter a queue position of 1 or more."); return; }
  input.disabled = true;
  try { await moveJob(input.dataset.move, position); }
  catch (error) { toast(error.message); }
  finally { input.disabled = false; input.blur(); }
});
$("jobs").addEventListener("keydown", event => {
  if (event.key === "Enter" && event.target.matches("input[data-move]")) event.target.blur();
});
function renderJobs(jobs) {
  const container = $("jobs");
  if (!jobs.length) {
    const empty = container.querySelector(".empty");
    if (empty) empty.textContent = "No matching transfers.";
    else container.innerHTML = '<div class="empty">No matching transfers.</div>';
    return;
  }
  const oldCards = [...container.querySelectorAll(".job[data-job-id]")];
  const byId = new Map(oldCards.map(card => [card.dataset.jobId, card]));
  const sameOrder = oldCards.length === jobs.length && jobs.every((job, i) => job.id === oldCards[i].dataset.jobId);
  const cards = jobs.map(job => {
    const previous = byId.get(job.id);
    const structure = cardStructure(job);
    if (previous && previous.dataset.structure === structure) {
      const width = `${Math.max(0, Math.min(100, job.percent || 0))}%`;
      const bar = previous.querySelector(".bar > span");
      if (bar.style.width !== width) bar.style.width = width;
      const stats = previous.querySelector(".stats");
      const text = transferStats(job);
      if (stats.textContent !== text) stats.textContent = text;
      updateQueueControls(previous, job);
      return previous;
    }
    const template = document.createElement("template");
    template.innerHTML = row(job);
    const card = template.content.firstElementChild;
    card.dataset.structure = structure;
    const oldLog = previous?.querySelector("details[data-log]");
    const newLog = card.querySelector("details[data-log]");
    if (oldLog?.open && newLog) {
      newLog.open = true;
      newLog.querySelector("pre").textContent = oldLog.querySelector("pre").textContent;
    }
    if (sameOrder && previous) previous.replaceWith(card);
    return card;
  });
  if (!sameOrder) container.replaceChildren(...cards);
}
async function loadJobLog(details) {
  if (details.logRequest) return details.logRequest;
  details.logRequest = api(`/api/jobs/${encodeURIComponent(details.dataset.log)}/logs`)
    .then(result => {
      if (!details.isConnected || !details.open) return;
      const pre = details.querySelector("pre");
      const text = result.log.join("\n") || "No log output yet.";
      if (pre.textContent !== text) pre.textContent = text;
    })
    .catch(error => {
      if (details.isConnected && details.open) details.querySelector("pre").textContent = error.message;
    })
    .finally(() => { details.logRequest = null; });
  return details.logRequest;
}
$("jobs").addEventListener("toggle", event => {
  if (event.target.matches("details[data-log][open]")) loadJobLog(event.target);
}, true);

async function refresh() {
  const generation = ++jobGeneration;
  jobController?.abort();
  const controller = new AbortController();
  jobController = controller;
  try {
    const params = new URLSearchParams({limit: jobPageSize, offset: jobOffset,
      q: $("jobSearch").value, status: $("jobStatus").value, sort: $("jobSort").value, include_logs: "false"});
    const result = await api("/api/jobs?" + params, undefined, "GET", controller.signal);
    if (generation !== jobGeneration) return;
    queuePaused = result.paused;
    updateQueueButtons(result);
    $("pauseReason").textContent = result.pause_reason || result.notification_error || "";
    $("queueSummary").innerHTML = queueSummary(result);
    renderJobs(result.jobs);
    for (const details of $("jobs").querySelectorAll("details[data-log][open]")) loadJobLog(details);
    $("previousJobs").disabled = jobOffset === 0;
    $("nextJobs").disabled = jobOffset + jobPageSize >= result.total;
    $("jobPage").textContent = result.total ? `${jobOffset + 1}–${Math.min(jobOffset + jobPageSize, result.total)} of ${result.total.toLocaleString()}` : "0 transfers";
    if (jobOffset >= result.total && jobOffset) { jobOffset = 0; await refresh(); }
  } catch (error) {
    if (error.name !== "AbortError") $("pauseReason").textContent = error.message;
  } finally {
    if (jobController === controller) jobController = null;
  }
}
queueButtons(() => refresh());
let jobTimer;
$("jobSearch").addEventListener("input", () => { clearTimeout(jobTimer); jobTimer = setTimeout(() => { jobOffset = 0; refresh(); }, 250); });
$("jobStatus").onchange = () => { jobOffset = 0; showStatusInUrl(); refresh(); };
// Clicking a count in the summary filters the list without leaving the page.
$("queueSummary").addEventListener("click", event => {
  const link = event.target.closest("[data-status]");
  if (!link) return;
  event.preventDefault();
  $("jobStatus").value = $("jobStatus").value === link.dataset.status ? "" : link.dataset.status;
  jobOffset = 0; showStatusInUrl(); refresh();
});
function showStatusInUrl() {
  const url = new URL(location.href);
  if ($("jobStatus").value) url.searchParams.set("status", $("jobStatus").value); else url.searchParams.delete("status");
  history.replaceState(null, "", url);
}
{
  const status = new URLSearchParams(location.search).get("status");
  if (status && [...$("jobStatus").options].some(option => option.value === status)) $("jobStatus").value = status;
}
$("jobSort").onchange = () => { jobOffset = 0; localStorage.setItem("rtg.jobSort", $("jobSort").value); refresh(); };
$("jobSort").value = localStorage.getItem("rtg.jobSort") || "queue";
if (!$("jobSort").value) $("jobSort").value = "queue";
$("previousJobs").onclick = () => { jobOffset = Math.max(0, jobOffset - jobPageSize); refresh(); };
$("nextJobs").onclick = () => { jobOffset += jobPageSize; refresh(); };
$("jobs").addEventListener("click", async event => {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  button.disabled = true;
  try {
    const {action: operation, jobId} = button.dataset;
    if (operation === "top") { await moveJob(jobId, 1); return; }
    const result = await api(operation === "remove" ? `/api/jobs/${jobId}` : `/api/jobs/${jobId}/${operation}`, {}, operation === "remove" ? "DELETE" : "POST");
    if (operation === "resume") toast(result.queue_paused ? "Resumed. It will start when the queue is resumed." : "Resumed. It keeps its place in the queue.");
    if (operation === "pause") toast("Paused. It stays paused until you resume it, even if the queue is resumed.");
    await refresh();
  } catch (error) { toast(error.message); }
  finally { button.disabled = false; }
});
for (const [id, path] of [["clear", "/api/jobs/clear"], ["clearDone", "/api/jobs/clear/done"], ["retryFailed", "/api/jobs/retry/failed"]]) action(id, async () => { await api(path, {}); await refresh(); });
async function refreshBatches() {
  const {batches} = await api("/api/batches?limit=30");
  $("batches").innerHTML = batches.slice(0, 30).map(batch => `<div class="batch">${new Date(batch.queued_at * 1000).toLocaleString()} · ${batch.done.toLocaleString()} / ${batch.total.toLocaleString()} completed · ${batch.error} failed · ${batch.active} pending · ${bytes(batch.bytes)}</div>`).join("") || "No batches yet.";
}

// Auto-refresh. Faster while the tab is visible; nothing while it is hidden.
Promise.all([refresh(), refreshBatches()]).catch(error => toast(error.message));
setInterval(() => { if (!document.hidden && !jobController) refresh(); }, 2000);
setInterval(() => { if (!document.hidden) refreshBatches().catch(() => {}); }, 10000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) { refresh(); refreshBatches().catch(() => {}); }
});
