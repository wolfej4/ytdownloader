const settingFields = {
  output_dir: "outputDir", staging_dir: "stagingDir", min_free_gb: "minFree", max_retries: "maxRetries",
  retry_delay_seconds: "retryDelay", bandwidth_limit: "bandwidth", ntfy_url: "ntfyUrl",
  pool_status_file: "poolFile", pool_max_percent: "poolThreshold"
};
async function loadConfig() {
  const config = await api("/api/config");
  for (const [key, id] of Object.entries(settingFields)) $(id).value = config[key] ?? "";
  $("workerCount").value = config.max_workers;
  $("ntfyToken").placeholder = config.ntfy_token_set ? "Saved token — leave blank to keep" : "Optional access token";
  $("discordWebhook").placeholder = config.discord_webhook_set ? "Saved webhook — leave blank to keep" : "https://discord.com/api/webhooks/…";
  $("clearDiscord").disabled = !config.discord_webhook_set;
  $("pills").innerHTML = ["yt_dlp", "ffmpeg", "deno"].map(key => `<span class="pill ${config[key + "_ok"] ? "good" : "bad"}" ${key === "deno" ? 'title="JavaScript runtime yt-dlp needs for YouTube downloads"' : ""}>${key.replace("_", "-")} ${config[key + "_ok"] ? "ready" : "missing"}</span>`).join(" ");
  const smb = config.smb || {};
  $("smbStatus").textContent = config.smb_connected ? "SMB connected" : smb.host ? "SMB disconnected" : "Local folder";
  $("smbStatus").className = `pill ${config.smb_connected ? "good" : smb.host ? "bad" : ""}`;
  $("destinationPath").textContent = smb.host ? `//${[smb.host, smb.share, smb.subdir].filter(Boolean).join("/")}` : config.output_dir;
  $("stagingPath").textContent = config.staging_dir;
  for (const [key, id] of Object.entries({host: "smbHost", share: "smbShare", username: "smbUser", subdir: "smbSubdir"})) $(id).value = smb[key] || "";
}
action("saveSettings", async () => {
  const settings = {};
  for (const [key, id] of Object.entries(settingFields)) settings[key] = $(id).type === "number" ? Number($(id).value) : $(id).value.trim();
  if ($("ntfyToken").value) settings.ntfy_token = $("ntfyToken").value;
  if ($("discordWebhook").value.trim()) settings.discord_webhook_url = $("discordWebhook").value.trim();
  await api("/api/config", settings);
  $("ntfyToken").value = "";
  $("discordWebhook").value = "";
  await loadConfig(); await loadLibrary();
  toast("Settings saved. Existing jobs keep their destination and staging location.");
});
action("clearNtfyToken", async () => { await api("/api/config", {ntfy_token: ""}); await loadConfig(); toast("Saved token cleared."); });
action("clearDiscord", async () => { await api("/api/config", {discord_webhook_url: ""}); await loadConfig(); toast("Discord webhook removed."); }, () => loadConfig().catch(() => {}));
action("testNtfy", async () => { await api("/api/notifications/test", {}); toast("Test notification sent."); });
action("checkStorage", async () => {
  const result = await api("/api/storage");
  $("storageStatus").textContent = result.error || result.locations.map(location => `${location.path} — ${bytes(location.free_bytes)} free, writable`).join("\n");
});
action("saveWorkers", async () => {
  const requested = Number($("workerCount").value);
  const {max_workers: saved} = await api("/api/workers", {max_workers: requested});
  $("workerCount").value = saved;
  toast(saved === requested ? `Workers set to ${saved}.` : `Workers set to ${saved} (allowed range is 1–50).`);
});
action("smbConnect", async () => {
  await api("/api/smb/connect", {host: $("smbHost").value, share: $("smbShare").value, username: $("smbUser").value, password: $("smbPass").value, subdir: $("smbSubdir").value});
  $("smbPass").value = "";
  await loadConfig(); await loadLibrary(); toast("SMB destination saved.");
});
action("smbDisconnect", async () => { await api("/api/smb/disconnect", {}); await loadConfig(); await loadLibrary(); toast("New jobs will use local storage."); });
action("useLocal", async () => {
  const folder = $("outputDir").value.trim();
  if (!folder) throw new Error("Enter a local folder.");
  await api("/api/config", {output_dir: folder});
  if ($("smbStatus").textContent !== "Local folder") await api("/api/smb/disconnect", {});
  await loadConfig(); await loadLibrary(); toast("New jobs will save to the local folder.");
});
$("toggleDestination").onclick = () => {
  const form = $("destinationForm");
  form.hidden = !form.hidden;
  $("toggleDestination").setAttribute("aria-expanded", String(!form.hidden));
  $("toggleDestination").textContent = form.hidden ? "Change destination" : "Hide";
};

// Settings open in a dialog from the header.
$("openSettings").onclick = () => $("settingsDialog").showModal();
$("closeSettings").onclick = () => $("settingsDialog").close();
$("settingsDialog").addEventListener("click", event => { if (event.target === $("settingsDialog")) $("settingsDialog").close(); });

// Tabs for the main area; the open tab is kept in the address (#browse, #urls, #library).
const tabNames = ["browse", "urls", "library"];
function showTab(name, focus = false) {
  if (!tabNames.includes(name)) name = "browse";
  for (const tab of tabNames) {
    const active = tab === name;
    $("tab-" + tab).classList.toggle("active", active);
    $("tab-" + tab).setAttribute("aria-selected", String(active));
    $("tab-" + tab).tabIndex = active ? 0 : -1;
    $("pane-" + tab).hidden = !active;
  }
  if (focus) $("tab-" + name).focus();
  if (location.hash.slice(1) !== name) history.replaceState(null, "", "#" + name);
}
document.querySelector(".tabs").addEventListener("click", event => {
  const tab = event.target.closest("[data-tab]");
  if (tab) showTab(tab.dataset.tab);
});
document.querySelector(".tabs").addEventListener("keydown", event => {
  const step = {ArrowRight: 1, ArrowLeft: -1}[event.key];
  if (!step) return;
  const current = tabNames.indexOf(location.hash.slice(1));
  showTab(tabNames[(current + step + tabNames.length) % tabNames.length], true);
});
window.addEventListener("hashchange", () => showTab(location.hash.slice(1)));
showTab(location.hash.slice(1));
action("start", async () => {
  const urls = pastedUrls();
  if (!urls.length) throw new Error("Add at least one URL.");
  const skip = $("skipDownloaded").checked;
  const result = await api("/api/download", {urls, redownload: !skip});
  $("urls").value = "";
  checkUrls();
  queuedToast(result, skip ? "already downloaded or queued" : undefined);
  await refresh();
});
function queuedToast(result, skippedReason = "already queued or awaiting retry") {
  toast(`Queued ${result.created.length.toLocaleString()} items; ${result.skipped.toLocaleString()} ${skippedReason}.`);
}

// "Have I already got this?" — checks pasted URLs against history and the library.
const statusLabels = {downloaded: "✓ downloaded", queued: "queued", new: "not downloaded", missing: "not downloaded", invalid: "invalid URL"};
const statusChip = status => `<span class="status-chip ${escapeHtml(status)}">${escapeHtml(statusLabels[status] || status)}</span>`;
const episodeCode = item => item.season != null && item.episode != null
  ? `S${String(item.season).padStart(2, "0")}E${String(item.episode).padStart(2, "0")}`
  : item.season != null ? `S${String(item.season).padStart(2, "0")}` : "";
const pastedUrls = () => $("urls").value.split("\n").map(url => url.trim()).filter(Boolean);
let urlCheckTimer, urlCheckGeneration = 0;
$("urls").addEventListener("input", () => { clearTimeout(urlCheckTimer); urlCheckTimer = setTimeout(checkUrls, 400); });
async function checkUrls() {
  const generation = ++urlCheckGeneration;
  const urls = pastedUrls().slice(0, 1000);
  if (!urls.length) { $("urlCheck").innerHTML = ""; return; }
  try {
    const {results} = await api("/api/library/check", {urls});
    if (generation !== urlCheckGeneration) return;
    const counts = {};
    results.forEach(result => counts[result.status] = (counts[result.status] || 0) + 1);
    const summary = ["downloaded", "queued", "new", "invalid"].filter(status => counts[status])
      .map(status => `${counts[status].toLocaleString()} ${statusLabels[status].replace("✓ ", "")}`).join(" · ");
    const shown = results.slice(0, 50).map(result => {
      let what;
      if (result.on_disk) {
        const code = episodeCode(result);
        what = `<b>${escapeHtml(result.show)}</b> › ${escapeHtml((code ? code + " · " : "") + result.title)}`;
      } else if (result.status === "downloaded") {
        what = `Downloaded before — not seen in the last folder scan · ${escapeHtml(result.url)}`;
      } else if (result.status === "queued") {
        what = `Already in the transfer queue · ${escapeHtml(result.url)}`;
      } else what = escapeHtml(result.url);
      return `<div class="url-check-row">${statusChip(result.status)}<span class="what" title="${escapeHtml(result.path || result.url)}">${what}</span></div>`;
    }).join("");
    const more = results.length > 50 ? `<div class="browse-meta">…and ${(results.length - 50).toLocaleString()} more</div>` : "";
    $("urlCheck").innerHTML = `<div class="url-check-summary">${results.length.toLocaleString()} URL${results.length === 1 ? "" : "s"} · ${summary}</div>${shown}${more}`;
  } catch (error) {
    if (generation === urlCheckGeneration) $("urlCheck").textContent = error.message;
  }
}

let currentPref = "roosterteeth";
let currentEpisodes = [];
let episodesByKey = new Map();
let catalog = {showId: "", title: "", query: "", cursor: null};
let catalogGeneration = 0;
let episodePage = 0;
let catalogLoading = false;
const episodePageSize = 100;
function defaultPlatform(episode) {
  if (currentPref === "youtube" && episode.youtube_url) return "youtube";
  return episode.rt_url ? "roosterteeth" : episode.youtube_url ? "youtube" : null;
}
function setPref(preference) {
  currentPref = preference;
  $("prefRt").classList.toggle("active", preference === "roosterteeth");
  $("prefYt").classList.toggle("active", preference === "youtube");
  currentEpisodes.forEach(episode => episode.selected = defaultPlatform(episode));
  renderEpisodes();
}
$("prefRt").onclick = () => setPref("roosterteeth");
$("prefYt").onclick = () => setPref("youtube");

let showTimer, episodeTimer;
$("showSearch").addEventListener("input", () => { clearTimeout(showTimer); showTimer = setTimeout(searchShows, 300); });
async function searchShows() {
  const query = $("showSearch").value.trim();
  const results = $("showResults");
  results.innerHTML = '<div class="pick-note">Searching…</div>';
  try {
    const {shows} = await api(`/api/browse/shows?q=${encodeURIComponent(query)}`);
    if ($("showSearch").value.trim() !== query) return;
    results.innerHTML = shows.map(show => `<div class="browse-item ${show.id === catalog.showId ? "active" : ""}" data-show-id="${escapeHtml(show.id)}" data-show-title="${escapeHtml(show.title)}" role="button" tabindex="0">
      ${show.thumbnail ? `<img src="${escapeHtml(show.thumbnail)}" alt="" loading="lazy" onerror="this.style.visibility='hidden'">` : ""}<div>${escapeHtml(show.title)}<div class="browse-meta">${show.episode_count.toLocaleString()} catalog episodes</div></div></div>`).join("") || '<div class="pick-note">No shows found.</div>';
  } catch (error) { results.innerHTML = `<div class="pick-note">${escapeHtml(error.message)}</div>`; }
}
function pickShow(event) {
  const show = event.target.closest("[data-show-id]");
  if (!show || (event.type === "keydown" && event.key !== "Enter" && event.key !== " ")) return;
  event.preventDefault();
  $("showResults").querySelectorAll(".browse-item.active").forEach(item => item.classList.remove("active"));
  show.classList.add("active");
  loadEpisodes(show.dataset.showId, show.dataset.showTitle).catch(error => toast(error.message));
}
$("showResults").addEventListener("click", pickShow);
$("showResults").addEventListener("keydown", pickShow);
$("episodeSearch").addEventListener("input", () => {
  clearTimeout(episodeTimer);
  episodeTimer = setTimeout(() => {
    const query = $("episodeSearch").value.trim();
    if (query) beginCatalog({query, title: `Titles starting with “${query}”`}).catch(error => toast(error.message));
  }, 350);
});
async function loadEpisodes(showId, title) { await beginCatalog({showId, title}); }
async function beginCatalog({showId = "", title, query = ""}) {
  catalogGeneration++;
  catalogLoading = false;
  catalog = {showId, title, query, cursor: null};
  if (!showId) $("showResults").querySelectorAll(".browse-item.active").forEach(item => item.classList.remove("active"));
  currentEpisodes = [];
  episodesByKey = new Map();
  episodePage = 0;
  for (const id of ["episodeFilter", "seasonFilter", "yearFilter", "sourceFilter", "downloadFilter"]) $(id).value = "";
  $("episodePanel").style.display = "";
  $("episodeEmpty").hidden = true;
  $("episodeShowTitle").textContent = title;
  await loadCatalogPage();
}
async function loadCatalogPage(loadAll = false) {
  if (catalogLoading) return;
  const generation = catalogGeneration;
  catalogLoading = true;
  $("episodeCount").textContent = "Loading…";
  try {
    do {
      const params = new URLSearchParams({limit: catalog.showId ? "500" : "100"});
      if (catalog.cursor) params.set("cursor", catalog.cursor);
      if (catalog.query) params.set("q", catalog.query);
      const path = catalog.showId ? `/api/browse/shows/${encodeURIComponent(catalog.showId)}/episodes` : "/api/browse/episodes";
      const result = await api(path + "?" + params);
      if (generation !== catalogGeneration) return;
      for (const episode of result.episodes) {
        const existing = episode.keys.map(key => episodesByKey.get(key)).find(Boolean);
        if (existing) {
          existing.rt_url ||= episode.rt_url;
          existing.youtube_url ||= episode.youtube_url;
          existing.keys = [...new Set([...existing.keys, ...episode.keys])];
          existing.keys.forEach(key => episodesByKey.set(key, existing));
        } else {
          episode.selected = defaultPlatform(episode);
          episode.checked = false;
          currentEpisodes.push(episode);
          episode.keys.forEach(key => episodesByKey.set(key, episode));
        }
      }
      if (!loadAll || !result.next_cursor) {
        currentEpisodes.sort((a, b) => catalog.showId ? a.date - b.date : a.title.localeCompare(b.title));
      }
      catalog.cursor = result.next_cursor;
      updateFilterOptions();
      renderEpisodes();
    } while (loadAll && catalog.cursor);
  } finally {
    if (generation === catalogGeneration) { catalogLoading = false; renderEpisodes(); }
  }
}
function updateFilterOptions() {
  for (const [id, values, label] of [
    ["seasonFilter", currentEpisodes.map(e => e.season).filter(v => v != null), "All seasons"],
    ["yearFilter", currentEpisodes.map(e => (e.release_date || "").slice(0, 4)).filter(Boolean), "All years"]
  ]) {
    const selected = $(id).value;
    $(id).innerHTML = `<option value="">${label}</option>` + [...new Set(values)].sort((a, b) => Number(a) - Number(b)).map(value => `<option value="${escapeHtml(value)}">${escapeHtml(value)}</option>`).join("");
    $(id).value = selected;
  }
}
function filteredEpisodes() {
  return currentEpisodes.filter(episode => episode.title.toLowerCase().includes($("episodeFilter").value.toLowerCase())
    && (!$("seasonFilter").value || String(episode.season) === $("seasonFilter").value)
    && (!$("yearFilter").value || (episode.release_date || "").startsWith($("yearFilter").value))
    && (!$("sourceFilter").value || ($("sourceFilter").value === "youtube" ? episode.youtube_url : episode.rt_url))
    && (!$("downloadFilter").value || episode.download_status === $("downloadFilter").value));
}
function renderEpisodes() {
  if (!$("episodeList")) return;
  const filtered = filteredEpisodes();
  const pages = Math.max(1, Math.ceil(filtered.length / episodePageSize));
  episodePage = Math.min(episodePage, pages - 1);
  const page = filtered.slice(episodePage * episodePageSize, (episodePage + 1) * episodePageSize);
  const indexes = new Map(currentEpisodes.map((episode, index) => [episode, index]));
  $("episodeList").innerHTML = page.map(episode => {
    const index = indexes.get(episode);
    const season = episode.season != null && episode.episode_number != null ? `S${episode.season}E${episode.episode_number} · ` : "";
    const badges = [["roosterteeth", episode.rt_url, "RT"], ["youtube", episode.youtube_url, "YT"]].map(([platform, url, text]) => `<button type="button" class="ep-badge ${url ? "avail" : ""} ${episode.selected === platform ? "selected" : ""}" data-idx="${index}" data-platform="${platform}" ${url ? "" : "disabled"}>${text}</button>`).join("");
    return `<div class="ep-row"><input type="checkbox" class="ep-check" data-idx="${index}" aria-label="Select ${escapeHtml(episode.title)}" ${episode.checked ? "checked" : ""} ${episode.selected ? "" : "disabled"}><span style="min-width:0;flex:1">${escapeHtml(episode.title)}<small>${escapeHtml(season + (episode.release_date || ""))}${catalog.query && episode.show ? " · " + escapeHtml(episode.show) : ""}</small></span><span class="ep-badges">${statusChip(episode.download_status)}${badges}</span></div>`;
  }).join("") || '<div class="empty">No matching episodes in the loaded catalog.</div>';
  const selected = currentEpisodes.filter(episode => episode.checked).length;
  $("episodeCount").textContent = `${currentEpisodes.length.toLocaleString()} loaded · ${filtered.length.toLocaleString()} matching · ${selected.toLocaleString()} selected${catalogLoading ? " · loading…" : ""}`;
  $("episodePage").textContent = `${episodePage + 1} / ${pages}`;
  $("previousEpisodes").disabled = episodePage === 0;
  $("nextEpisodes").disabled = episodePage + 1 >= pages;
  $("loadMoreEpisodes").disabled = catalogLoading || !catalog.cursor;
  $("loadAllEpisodes").disabled = catalogLoading || !catalog.cursor;
  $("followShow").disabled = !catalog.showId;
  $("queueSelected").disabled = selected === 0;
  const available = filtered.filter(episode => episode.selected);
  $("selectAllEpisodes").checked = available.length > 0 && available.every(episode => episode.checked);
  $("selectAllEpisodes").indeterminate = available.some(episode => episode.checked) && !$("selectAllEpisodes").checked;
}
for (const id of ["episodeFilter", "seasonFilter", "yearFilter", "sourceFilter", "downloadFilter"]) $(id).addEventListener(id === "episodeFilter" ? "input" : "change", () => { episodePage = 0; renderEpisodes(); });
$("selectAllEpisodes").onchange = event => { filteredEpisodes().forEach(episode => episode.checked = Boolean(event.target.checked && episode.selected)); renderEpisodes(); };
$("selectMissing").onclick = () => { filteredEpisodes().forEach(episode => episode.checked = episode.download_status === "missing" && Boolean(episode.selected)); renderEpisodes(); };
$("previousEpisodes").onclick = () => { episodePage--; renderEpisodes(); };
$("nextEpisodes").onclick = () => { episodePage++; renderEpisodes(); };
action("loadMoreEpisodes", () => loadCatalogPage(), renderEpisodes);
action("loadAllEpisodes", () => loadCatalogPage(true), renderEpisodes);
$("episodeList").addEventListener("change", event => {
  if (event.target.matches(".ep-check")) { currentEpisodes[Number(event.target.dataset.idx)].checked = event.target.checked; renderEpisodes(); }
});
$("episodeList").addEventListener("click", event => {
  const badge = event.target.closest(".ep-badge");
  if (badge && !badge.disabled) { currentEpisodes[Number(badge.dataset.idx)].selected = badge.dataset.platform; renderEpisodes(); }
});
async function queueSelected() {
  const selected = currentEpisodes.filter(episode => episode.checked);
  const items = selected.map(episode => ({url: episode.selected === "youtube" ? episode.youtube_url : episode.rt_url, keys: episode.keys,
    show: episode.show, season: episode.season, episode: episode.episode_number, title: episode.title, description: episode.description, release_date: episode.release_date}));
  const result = await api("/api/download", {items});
  queuedToast(result);
  selected.forEach(episode => {
    episode.checked = false;
    episode.download_status = "queued";
  });
  renderEpisodes(); await refresh();
}
action("queueSelected", () => queueSelected(), renderEpisodes);

action("followShow", async () => {
  await api("/api/follows", {show_id: catalog.showId, title: catalog.title, preference: currentPref, interval_hours: Number($("followHours").value), auto_queue: $("followAuto").checked});
  await refreshFollows(); toast("Show followed. The first check records its existing catalog.");
});
action("checkFollows", async () => { await api("/api/follows/check", {}); toast("Checking followed shows."); });
async function refreshFollows() {
  const {follows} = await api("/api/follows");
  $("follows").innerHTML = follows.map(follow => `<div class="follow"><div class="row spread"><span>${escapeHtml(follow.title || follow.id)}</span><button data-unfollow="${escapeHtml(follow.id)}" class="job-btn">Unfollow</button></div><small>${follow.auto_queue ? "Queue new episodes" : "Notify about new episodes"} · every ${follow.interval_hours} hours · ${follow.last_check ? new Date(follow.last_check * 1000).toLocaleString() : "Awaiting first check"}</small>${follow.error ? `<div class="notice">${escapeHtml(follow.error)}</div>` : ""}</div>`).join("") || '<p class="browse-meta">Follow a show from the archive browser.</p>';
}
$("follows").addEventListener("click", async event => {
  const button = event.target.closest("[data-unfollow]");
  if (!button) return;
  try { await api(`/api/follows/${encodeURIComponent(button.dataset.unfollow)}`, {}, "DELETE"); await refreshFollows(); }
  catch (error) { toast(error.message); }
});

action("scanThumbs", async () => { await api("/api/thumbnails/scan", {}); await pollScans(); });
action("scanLibrary", async () => { await api("/api/library/scan", {}); await pollScans(); });
let libraryScanRunning = false, libraryPoll;
async function pollScans() {
  const [thumbnails, library] = await Promise.all([api("/api/thumbnails/scan"), api("/api/library/scan")]);
  $("scanThumbs").disabled = thumbnails.running;
  $("scanStatus").textContent = thumbnails.total ? `${thumbnails.checked}/${thumbnails.total} checked · ${thumbnails.added} added · ${thumbnails.errors} failed` : "";
  $("scanLibrary").disabled = library.running;
  $("libraryStatus").textContent = library.error || (library.running
    ? `Scanning… ${library.checked.toLocaleString()} videos found`
    : library.checked ? `${library.checked.toLocaleString()} videos found · ${library.recorded.toLocaleString()} recognised and marked as downloaded` : "");
  const finished = libraryScanRunning && !library.running;
  libraryScanRunning = library.running;
  clearTimeout(libraryPoll);
  if (library.running) libraryPoll = setTimeout(() => pollScans().catch(() => {}), 1500);
  if (finished) {
    await loadLibrary();
    checkUrls();
    if (catalog.showId || catalog.query) toast("Library scanned. Reload the show to refresh its download status.");
  }
}

// Library view: download folder contents grouped by show.
let libraryData = {shows: []}, libraryShown = [], selectedLibraryShow = null;
async function loadLibrary() {
  libraryData = await api("/api/library");
  const scanned = libraryData.scanned_at ? `scanned ${new Date(libraryData.scanned_at * 1000).toLocaleString()}` : "not scanned yet";
  const gapShows = libraryData.shows.filter(show => show.gaps.length).length;
  const gaps = gapShows ? ` · ${gapShows.toLocaleString()} show${gapShows === 1 ? "" : "s"} with numbering gaps` : "";
  $("librarySummary").textContent = `${libraryData.total_videos.toLocaleString()} videos · ${libraryData.shows.length.toLocaleString()} shows · ${bytes(libraryData.total_size)}${gaps} · ${scanned}`;
  const shows = libraryData.shows.filter(show => show.show !== "Other videos").length;
  $("libraryTabNote").textContent = libraryData.total_videos ? `${shows.toLocaleString()} show${shows === 1 ? "" : "s"} · ${libraryData.total_videos.toLocaleString()} videos` : "";
  renderLibrary();
}
function renderLibrary() {
  const needle = $("libraryFilter").value.trim().toLowerCase();
  const sort = $("librarySort").value;
  libraryShown = libraryData.shows.map(show => {
    if (!needle || show.show.toLowerCase().includes(needle)) return {...show, matched: show.episodes, filtered: false};
    const matched = show.episodes.filter(episode => episode.title.toLowerCase().includes(needle));
    return matched.length ? {...show, matched, filtered: true} : null;
  }).filter(Boolean);
  const order = {count: (a, b) => b.count - a.count, size: (a, b) => b.size - a.size, latest: (a, b) => b.latest - a.latest};
  if (order[sort]) libraryShown.sort((a, b) => order[sort](a, b) || a.show.localeCompare(b.show));
  if (!libraryShown.some(show => show.show === selectedLibraryShow)) selectedLibraryShow = libraryShown[0]?.show ?? null;
  if (!libraryShown.length) {
    $("libraryList").innerHTML = `<div class="pick-note">${libraryData.shows.length ? "No shows or episodes match that filter."
      : libraryData.scanned_at ? "No videos found in the download folder." : "Not scanned yet."}</div>`;
    $("libraryDetail").innerHTML = libraryData.shows.length ? "" : '<div class="empty">Scan your download folder to see what you already have, grouped by show. Scanning also records recognised videos as downloaded, so the archive browser and the URL box can tell you what you already have.</div>';
    return;
  }
  $("libraryList").innerHTML = libraryShown.map((show, index) => {
    const count = show.filtered ? `${show.matched.length} of ${show.count} episodes` : `${show.count.toLocaleString()} ${show.show === "Other videos" ? "video" : "episode"}${show.count === 1 ? "" : "s"}`;
    const gapCount = show.gaps.reduce((sum, gap) => sum + gap.count, 0);
    const gapNote = gapCount ? `<span class="lib-gap-note" title="Episode numbers missing between the ones on disk">${gapCount.toLocaleString()} gap${gapCount === 1 ? "" : "s"}</span>` : "";
    const active = show.show === selectedLibraryShow;
    return `<div class="browse-item ${active ? "active" : ""}" data-index="${index}" role="button" tabindex="0" aria-pressed="${active}"><div class="grow">${escapeHtml(show.show)}<div class="browse-meta">${count}${show.size ? " · " + bytes(show.size) : ""}</div></div>${gapNote}</div>`;
  }).join("");
  renderLibraryDetail();
}
function renderLibraryDetail() {
  const show = libraryShown.find(item => item.show === selectedLibraryShow);
  if (!show) { $("libraryDetail").innerHTML = ""; return; }
  const count = `${show.count.toLocaleString()} ${show.show === "Other videos" ? "video" : "episode"}${show.count === 1 ? "" : "s"}`;
  $("libraryDetail").innerHTML = `<div class="detail-head"><h2>${escapeHtml(show.show)}</h2><span class="browse-meta">${count}${show.size ? " · " + bytes(show.size) : ""}</span></div>${libraryEpisodes(show)}`;
}
function pickLibraryShow(event) {
  const item = event.target.closest("[data-index]");
  if (!item || (event.type === "keydown" && event.key !== "Enter" && event.key !== " ")) return;
  event.preventDefault();
  selectedLibraryShow = libraryShown[Number(item.dataset.index)]?.show ?? null;
  $("libraryList").querySelectorAll(".browse-item").forEach(row => {
    row.classList.toggle("active", row === item);
    row.setAttribute("aria-pressed", String(row === item));
  });
  renderLibraryDetail();
}
$("libraryList").addEventListener("click", pickLibraryShow);
$("libraryList").addEventListener("keydown", pickLibraryShow);
// Missing episodes: numbering gaps on disk, and a comparison with the RT Archive catalog.
const libraryMissing = new Map();
let libraryHideQueued = localStorage.getItem("libraryHideQueued") === "1";
const missingLabels = {missing: "not downloaded", queued: "queued", unavailable: "no archived copy"};
const codeRange = (season, [first, last]) => {
  const code = number => episodeCode({season, episode: number});
  return first === last ? code(first) : `${code(first)}–${code(last)}`;
};
function libraryGapsHtml(show) {
  if (!show.gaps.length || show.show === "Other videos") return "";
  const lines = show.gaps.map(gap => `<div><b>Season ${gap.season}:</b> ${gap.ranges.map(range => escapeHtml(codeRange(gap.season, range))).join(", ")}</div>`).join("");
  return `<div class="lib-gaps"><div class="lib-gaps-head">Missing from the numbering on disk</div>${lines}</div>`;
}
function libraryMissingHtml(show) {
  const state = libraryMissing.get(show.show);
  const button = `<button class="job-btn" data-lib-missing="${escapeHtml(show.show)}" ${state?.loading ? "disabled" : ""}>${state?.loading ? "Checking RT Archive…" : state ? "Check again" : "Compare with RT Archive"}</button>`;
  if (!state || state.loading) return `<div class="lib-missing">${button}</div>`;
  if (state.error) return `<div class="lib-missing">${button}<div class="notice">${escapeHtml(state.error)}</div></div>`;
  if (!state.matched) {
    const choices = state.candidates.map(candidate => `<button class="job-btn" data-lib-missing="${escapeHtml(show.show)}" data-show-id="${escapeHtml(candidate.id)}">${escapeHtml(candidate.title)} <span class="browse-meta">${candidate.episode_count.toLocaleString()}</span></button>`).join("");
    return `<div class="lib-missing">${button}<div class="browse-meta">No RT Archive show is named exactly “${escapeHtml(show.show)}”.${choices ? " Pick the one to compare with:" : " Only the numbering gaps below can be checked."}</div>${choices ? `<div class="lib-choices">${choices}</div>` : ""}</div>`;
  }
  const {counts} = state;
  const parts = [`${counts.present.toLocaleString()} of ${state.catalog_total.toLocaleString()} catalog episodes in this folder`];
  if (counts.missing) parts.push(`${counts.missing.toLocaleString()} missing`);
  if (counts.queued) parts.push(`${counts.queued.toLocaleString()} queued`);
  if (counts.unavailable) parts.push(`${counts.unavailable.toLocaleString()} with no archived copy`);
  const heading = `<div class="browse-meta">Compared with “${escapeHtml(state.catalog_title)}” · ${parts.join(" · ")}</div>`;
  if (!state.episodes.length) return `<div class="lib-missing">${button}${heading}<div class="lib-complete">✓ Nothing missing — you have every archived episode.</div></div>`;
  const queue = counts.missing ? `<button class="primary job-btn" data-lib-queue="${escapeHtml(show.show)}">Queue ${counts.missing.toLocaleString()} missing</button>` : "";
  const shown = libraryHideQueued ? state.episodes.filter(episode => episode.status !== "queued") : state.episodes;
  const toggle = counts.queued ? `<label class="lib-toggle"><input type="checkbox" data-lib-hide-queued ${libraryHideQueued ? "checked" : ""}> Only show episodes not downloaded or queued</label>` : "";
  const rows = shown.map(episode => {
    const code = episodeCode({season: episode.season, episode: episode.episode_number});
    const note = [episode.release_date, episode.downloaded_before ? "downloaded before, not in folder now" : ""].filter(Boolean).join(" · ");
    return `<div class="lib-ep"><span class="code">${escapeHtml(code)}</span><span class="title">${escapeHtml(episode.title)}</span><span class="meta">${escapeHtml(note)}</span><span class="status-chip ${escapeHtml(episode.status)}">${escapeHtml(missingLabels[episode.status])}</span></div>`;
  }).join("");
  const list = rows ? `<div class="lib-missing-list">${rows}</div>` : '<div class="browse-meta">Every missing episode is already queued.</div>';
  return `<div class="lib-missing"><div class="row">${button}${queue}</div>${heading}${toggle}${list}</div>`;
}
function rerenderLibraryShow(name) {
  if (name === selectedLibraryShow) renderLibraryDetail();
}
async function checkLibraryMissing(name, showId = "") {
  showId ||= libraryMissing.get(name)?.show_id || "";
  libraryMissing.set(name, {loading: true});
  rerenderLibraryShow(name);
  try { libraryMissing.set(name, await api("/api/library/missing?" + new URLSearchParams({show: name, show_id: showId}))); }
  catch (error) { libraryMissing.set(name, {error: error.message}); }
  rerenderLibraryShow(name);
}
async function queueLibraryMissing(name) {
  const state = libraryMissing.get(name);
  const wanted = state.episodes.filter(episode => episode.status === "missing");
  const items = wanted.map(episode => ({
    url: currentPref === "youtube" && episode.youtube_url ? episode.youtube_url : episode.rt_url || episode.youtube_url,
    keys: episode.keys, show: name, season: episode.season, episode: episode.episode_number,
    title: episode.title, description: episode.description, release_date: episode.release_date}));
  const result = await api("/api/download", {items});
  queuedToast(result);
  wanted.forEach(episode => episode.status = "queued");
  state.counts.queued += wanted.length;
  state.counts.missing = 0;
  rerenderLibraryShow(name);
  await refresh();
}
$("libraryDetail").addEventListener("change", event => {
  if (!event.target.matches("[data-lib-hide-queued]")) return;
  libraryHideQueued = event.target.checked;
  localStorage.setItem("libraryHideQueued", libraryHideQueued ? "1" : "0");
  for (const name of libraryMissing.keys()) rerenderLibraryShow(name);
});
$("libraryDetail").addEventListener("click", event => {
  const check = event.target.closest("[data-lib-missing]");
  const queue = event.target.closest("[data-lib-queue]");
  if (check) checkLibraryMissing(check.dataset.libMissing, check.dataset.showId);
  if (queue) {
    queue.disabled = true;
    queueLibraryMissing(queue.dataset.libQueue).catch(error => { toast(error.message); queue.disabled = false; });
  }
});
function libraryEpisodes(show) {
  const seasons = new Set(show.matched.map(episode => episode.season));
  let lastSeason, html = show.show === "Other videos" ? "" : libraryMissingHtml(show) + libraryGapsHtml(show);
  for (const episode of show.matched) {
    if (seasons.size > 1 && episode.season !== lastSeason) {
      html += `<div class="lib-season">${episode.season == null ? "No season" : "Season " + episode.season}</div>`;
      lastSeason = episode.season;
    }
    const meta = episode.recent ? "just downloaded" : [episode.size ? bytes(episode.size) : "", episode.modified ? new Date(episode.modified * 1000).toLocaleDateString() : ""].filter(Boolean).join(" · ");
    html += `<div class="lib-ep" title="${escapeHtml(episode.path)}"><span class="code">${escapeHtml(episodeCode(episode))}</span><span class="title">${escapeHtml(episode.title)}</span><span class="meta">${escapeHtml(meta)}</span></div>`;
  }
  return `<div class="lib-body">${html}</div>`;
}
let libraryFilterTimer;
$("libraryFilter").addEventListener("input", () => { clearTimeout(libraryFilterTimer); libraryFilterTimer = setTimeout(renderLibrary, 200); });
$("librarySort").onchange = renderLibrary;

// Compact download status; the full monitor lives at /downloads.
let queuePaused = false, lastDoneCount = null, summaryBusy = false;
async function refresh() {
  if (summaryBusy) return;
  summaryBusy = true;
  try {
    const result = await api("/api/jobs?" + new URLSearchParams({limit: 5, sort: "status", include_logs: "false"}));
    queuePaused = result.paused;
    const done = result.counts.done || 0;
    if (lastDoneCount !== null && done > lastDoneCount) {
      loadLibrary().catch(() => {});
      if (pastedUrls().length) checkUrls();
    }
    lastDoneCount = done;
    updateQueueButtons(result);
    $("pauseReason").textContent = result.pause_reason || result.notification_error || "";
    $("queueSummary").innerHTML = queueSummary(result);
    const count = (...states) => states.reduce((sum, state) => sum + (result.counts[state] || 0), 0);
    const speed = result.transfer_rate ? rate(result.transfer_rate).split(" ") : ["—", ""];
    $("queueStats").innerHTML = [[count("running", "uploading").toLocaleString(), "", "Active"],
      [count("queued", "retry_wait").toLocaleString(), "", "Waiting"], [speed[0], speed.slice(1).join(" "), "Speed"]]
      .map(([value, unit, name]) => `<div class="stat"><b>${escapeHtml(value)}${unit ? `<small> ${escapeHtml(unit)}</small>` : ""}</b><span>${name}</span></div>`).join("");
    const working = ["queued", "running", "uploading", "retry_wait"].reduce((sum, state) => sum + (result.counts[state] || 0), 0);
    $("navActive").textContent = working ? working.toLocaleString() : "";
    const active = result.jobs.filter(job => ["running", "uploading", "retry_wait"].includes(job.status))
      .sort((a, b) => (b.percent || 0) - (a.percent || 0));
    $("activeJobs").innerHTML = active.map(job => `<div class="mini-job"><span class="title">${escapeHtml(job.title || job.show || job.url)}</span><span class="meta">${escapeHtml(jobProgressText(job))}</span><div class="bar"><span style="width:${Math.max(0, Math.min(100, job.percent || 0))}%"></span></div></div>`).join("")
      || '<p class="browse-meta">Nothing downloading right now.</p>';
  } catch (error) {
    $("pauseReason").textContent = error.message;
  } finally { summaryBusy = false; }
}
queueButtons(() => refresh());

setPref("roosterteeth");
Promise.all([loadConfig(), refresh(), refreshFollows(), pollScans(), loadLibrary(), searchShows()]).catch(error => toast(error.message));
setInterval(() => { if (!document.hidden) refresh(); }, 3000);
let auxiliaryBusy = false;
async function refreshAuxiliary() {
  if (document.hidden || auxiliaryBusy) return;
  auxiliaryBusy = true;
  try { await Promise.all([refreshFollows(), pollScans()]); }
  catch { /* Keep the last successful auxiliary state. */ }
  finally { auxiliaryBusy = false; }
}
setInterval(refreshAuxiliary, 10000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) { refresh(); refreshAuxiliary(); }
});
