const $ = id => document.getElementById(id);
const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c]));
const bytes = value => {
  if (!value) return "0 B";
  const unit = Math.min(3, Math.floor(Math.log(value) / Math.log(1024)));
  return `${(value / 1024 ** unit).toFixed(unit ? 1 : 0)} ${["B", "KiB", "MiB", "GiB"][unit]}`;
};
function toast(message) {
  $("toast").textContent = message;
  $("toast").classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => $("toast").classList.remove("show"), 4000);
}
async function api(path, body, method = "POST", signal) {
  const options = body === undefined ? {method: "GET"} : {method, headers: {"Content-Type":"application/json"}, body: JSON.stringify(body)};
  if (signal) options.signal = signal;
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "The request failed. Check your settings.");
  return data;
}
// Run a button's async handler with the button disabled; `after` runs once it is re-enabled.
function action(id, handler, after) {
  $(id).onclick = async () => {
    const button = $(id);
    button.disabled = true;
    try { await handler(); }
    catch (error) { toast(error.message); }
    finally {
      button.disabled = false;
      after?.();
    }
  };
}
$("toTop").onclick = () => window.scrollTo({top: 0, behavior: "smooth"});
window.addEventListener("scroll", () => $("toTop").classList.toggle("show", window.scrollY > 400), {passive: true});
const rate = value => value ? bytes(value) + "/s" : "";
// Display names for job statuses; the API keeps the original values.
const statusNames = {running: "downloading", retry_wait: "retry wait"};
const statusName = state => statusNames[state] || state;
// Each count links to the Downloads page filtered to that status.
function queueSummary(result) {
  return Object.entries(result.counts).filter(([, count]) => count)
    .map(([state, count]) => `<a class="summary-link" href="/downloads?status=${encodeURIComponent(state)}" data-status="${escapeHtml(state)}" title="Show only ${escapeHtml(statusName(state))} downloads">${count.toLocaleString()} ${escapeHtml(statusName(state))}</a>`).join("")
    + (result.transfer_rate ? `<span>↓ ${rate(result.transfer_rate)}</span>` : "")
    + `<span>${bytes(result.completed_bytes)} delivered</span>`;
}
function jobProgressText(job) {
  const percent = `${Math.round(job.status === "done" ? 100 : job.percent || 0)}%`;
  if (job.status === "uploading") return `${percent} copying`;
  if (job.status === "retry_wait") return `retry ${new Date(job.next_attempt_at * 1000).toLocaleTimeString()}`;
  return [percent, job.eta ? job.eta + " left" : "", job.speed].filter(Boolean).join(" · ");
}

// "Pause all" stops every download; "Resume all" restarts everything, including
// downloads paused one at a time. `after` refreshes the page that owns the buttons.
function queueButtons(after) {
  action("pauseAll", async () => { await api("/api/queue/pause", {}); toast("Paused all downloads."); await after(); });
  action("resumeAll", async () => {
    const result = await api("/api/queue/resume", {include_held: true});
    toast(result.resumed ? `Resumed all downloads (${result.resumed.toLocaleString()} were paused).` : "Resumed all downloads.");
    await after();
  });
}
function updateQueueButtons(result) {
  $("pauseAll").disabled = Boolean(result.paused);
  $("resumeAll").disabled = !result.paused && !result.counts.paused;
}
