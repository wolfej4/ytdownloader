# RT Grabber

RT Grabber downloads videos from RT Archive’s Internet Archive links, archive.org pages, and YouTube URLs. It provides a local web interface, a persistent queue, completed-download history, and delivery to a local folder or SMB share.

## Docker setup

Install Docker Engine with the Compose plugin. Clone the repository and edit the host paths in `docker-compose.yml`.

```bash
git clone https://github.com/wolfej4/ytdownloader.git
cd ytdownloader
docker compose up -d --build
```

Open `http://YOUR-DOCKER-HOST:8765`. The Docker image includes Python, yt-dlp, ffmpeg, and Deno. yt-dlp uses Deno, a JavaScript runtime, to solve YouTube's download challenges; without it, YouTube downloads warn that no JavaScript runtime was found and some formats may be missing. It uses three persistent mounts.

| Container path | Contents |
| --- | --- |
| `/config` | Settings, SQLite queue, completed history, and followed shows |
| `/staging` | Partial downloads, completed files awaiting delivery, and per-job yt-dlp archives |
| `/downloads` | Final videos when using local storage |

The supplied Compose file uses example Unraid host paths. Replace the left side of each mount for your server. Pre-create those host directories and give the container’s operating-system user read/write access. The image runs as root by default. To use Unraid’s nobody account, add `user: "99:100"` under the service and give that account access to all three mounts.

Put `/staging` on a disk-backed mount with sufficient capacity for the active workers. A job can contain a whole playlist, so its staging requirement can exceed the size of one episode. Staging on an Unraid share accessed through an existing mount is also possible. Completed staging data is removed only after successful delivery and history recording. Retained failed jobs continue to consume space until retried or removed.

In Portainer or Dockhand, deploy this folder as a Compose project with its repository/build context available. Rebuild the image when updating code or yt-dlp. A Compose web editor needs an image you have already built or a repository deployment with build context.

## Native setup

Install Python 3.10 or later and ffmpeg, including `ffprobe` if you use it independently to inspect your library. The requirements install yt-dlp with its YouTube challenge scripts and Deno, the JavaScript runtime they need, into the virtual environment. Run these commands in the repository folder.

```bash
python -m venv .venv
```

Activate `.venv` with `source .venv/bin/activate` on Linux/macOS, or `.venv\Scripts\activate` in Windows Command Prompt. Then install and launch the app.

```bash
python -m pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:8765`. On Windows, `winget install Gyan.FFmpeg` is one way to install ffmpeg. Reopen the terminal after installation. Native configuration defaults to this repository folder, staging to its `staging` subdirectory, and final videos to your Videos/RoosterTeeth folder. You can change the paths in the UI.

## Downloading an archive

The main page has three tabs: **Browse RT Archive**, **Paste URLs**, and **Your library**. The open tab is kept in the address (`#browse`, `#urls`, `#library`), so a refresh or bookmark returns to it. A sidebar always shows what is downloading now, where files are being saved, followed shows, and the thumbnail scan. **Settings** in the top right opens the remaining options. On narrower windows the sidebar moves below the tabs.

1. Under **Saving to** in the sidebar, click **Change destination**, then either enter a local folder and click **Use this local folder**, or connect an SMB share. The SMB host, share, credentials, and optional subdirectory are saved in `/config/config.json`.
2. Set the staging folder, free-space reserve, retries, and optional bandwidth limit in **Settings**, and the worker count under **Downloading now** in the sidebar. Workers accept 1 to 50 (each one is a separate connection to the source). Defaults are three workers, a 5 GiB reserve per checked filesystem, three automatic job retries, and an initial retry delay of ten seconds.
3. Paste one URL per line in **Paste URLs**, or pick a show from the list in **Browse RT Archive** to see its episodes beside it. A show loads in pages of 500 catalog records. Use **Load next page** or **Load all remaining** to browse beyond 5,000 records.
4. Filter the loaded records by title, season, year, available source, or download status. Title search against the remote catalog is a case-sensitive prefix search with common capitalization variants. Local title filtering matches anywhere in loaded titles.
5. Choose Website or YouTube globally, with per-episode overrides. The other available source is selected when the preferred source is absent. **Select all** selects matching loaded episodes across display pages. **Select missing** selects matching loaded episodes with neither completed history nor an existing job. Use **Queue selected** to submit them.
6. Follow progress on the **Downloads** page (`/downloads`, linked at the top of every page). Sort transfers by newest or oldest, most or least complete, time left, speed, size, status, or title, and search titles, shows, URLs, and errors. The page also shows the combined download speed and batch progress. Logs, retry times, byte progress, and per-job controls remain available after restart. The main page's sidebar keeps a short summary of what is downloading now, with **Pause all** and **Resume all** buttons. Waiting downloads show their queue position: 1 downloads next. Type a lower number and press Enter to move a video up, or click **Move to top**. The default **Queue order** sort starts at #1 and lists the waiting line in order, followed by what is downloading now and then finished jobs. Click a count in the summary line (for example "20 downloading") to show only that status; click it again to show everything. The counts on the main page open the Downloads page with that filter. New downloads join the back of the queue, and a retried download goes to the back as well. Moving a download that is waiting to retry changes its place but not the retry time. Downloads interrupted by a pause, a retry, or a restart go back to the front of the queue, so they finish before anything new starts. Each download also has its own **Pause** and **Resume** buttons. A download you pause on its own stays paused, keeps its place in line, and is skipped until you resume it, while the rest of the queue keeps going. **Pause all** and **Resume all** at the top of the Downloads page (and on the main page) stop or restart everything. **Resume all** also resumes downloads you paused one at a time.
7. To deal with many downloads at once, narrow the Downloads list with the **show** and **season** menus (each show lists how many of its downloads are still waiting), the **Already downloaded** menu, and the status menu (**Waiting** covers queued, paused, and retry-waiting jobs). **Already downloaded** finds unfinished downloads of episodes that history or the last library scan says you already have, which happens when a show is queued again with re-downloading on. Those rows are marked **✓ already downloaded**. Tick rows one by one, or tick **Select all N matching** to select everything the filters match across every page. With a show chosen, the **Quick select** links pick its already-downloaded episodes, everything still waiting, or its failed downloads in one click. The bar that appears acts on the whole selection: **Cancel**, **Pause**, **Resume**, **Move to top** (keeps their order and puts them ahead of the rest of the line), **Retry**, or **Remove**. Cancel and Remove ask first. Downloads an action does not apply to, such as cancelling one that already finished, are skipped and counted in the result message. The API is `POST /api/jobs/bulk` with `{"action": "cancel", "ids": [...]}`, `GET /api/jobs/ids` for the ids matching a filter, and `GET /api/jobs/facets` for the show and season counts. `GET /api/jobs` accepts the same `show`, `season`, and `have` filters.

Filters operate on loaded catalog records. Load all pages before selecting an entire show. The displayed loaded, matching, and selected counts make the selection scope visible. Some catalog episodes have no archived source and cannot be queued. Website and YouTube mirrors are merged when their catalog links identify the same episode.

The transfer list requests 50 jobs at a time and sorts on the server, so ordering covers every page, not just the visible one. Search, status totals, and batch summaries use indexed database fields. Logs load when their Log panel is opened. Live progress updates reuse existing transfer cards, preserving open logs and focused controls. Automatic polling pauses while the browser tab is hidden and refreshes when it becomes visible. Workers continue downloading in the background.

## Recovery, duplicate handling, and delivery

SQLite at `/config/state.sqlite3` is the queue and history authority. Jobs, source aliases, destination snapshots, retry state, and followed shows survive app and container restarts. Interrupted downloads are requeued and yt-dlp resumes compatible partial files from their staging directory. Interrupted uploads reuse the completed local files.

**Pause all** interrupts active downloads and cooperatively stops file copies. Partial files remain available for **Resume all**. A pause persists across restarts. Resume checks storage before releasing jobs. Transient failures retry with increasing delays capped at five minutes. Permanently unavailable/private videos and unsupported URLs require intervention. The per-job Retry button resets its retry budget.

A job keeps the destination, SMB credentials, and staging location captured when it was queued. Changes to settings apply to newly queued jobs. Retrying a job continues delivery to its original destination. Keep its original mount available while recovering work.

Local and SMB deliveries write each file to a temporary destination name, compare its size with the staged original, and then replace the final filename. Failed copies retain the staged originals. A job enters completed history only after delivery succeeds. Video, JSON metadata, NFO, and artwork files can be copied again after an interrupted upload. Verification checks file size; a full media-decoding integrity scan is a separate operation.

Submitting pasted URLs or using **Queue selected** creates fresh downloads, including episodes already listed in completed history. Completed downloads replace matching destination filenames after copying and size verification. Pasting a playlist fetches its videos again. This also applies to episodes whose previous files were deleted. Choose the source and current destination before queuing.

Duplicate queue checks use source identifiers, known Website/YouTube aliases, and the destination. Existing queued, running, paused, retrying, or failed jobs use their existing rows and Retry/Resume controls. Completed history powers the browser filters and **Select missing**. Followed-show checks queue newly archived episodes and consult completed history. API callers can explicitly send `"redownload": false` with `POST /api/download` to skip completed episodes. Clearing or removing completed transfer rows preserves completed history. Removing a failed or cancelled job also discards its staged files.

Each job uses yt-dlp’s `--download-archive` with a private archive file. Manual submissions start with an empty private archive so they fetch a fresh copy. The private archive tracks progress through retries and interrupted playlists. Jobs from followed shows, and API submissions that explicitly disable redownloading, seed their archive from completed history. Successful entries are merged transactionally into SQLite after delivery. The app imports a legacy local `.downloaded.txt` file at startup when present. To recognize older downloads without a ledger, run **Scan download folder** in the library panel. This scans filenames containing known `[roosterteeth-…]`, `[youtube-…]`, or YouTube video identifiers. Files with other names require their original archive/history data. Reload a show after a scan to refresh its download status.

Earlier versions kept their queue in memory and did not consistently configure the documented `.downloaded.txt` archive. Those past in-memory jobs cannot be reconstructed automatically. Existing media stays available for the history scan. New jobs use season subfolders; earlier folders remain where they were created.

## Your library and "already downloaded" checks

The **Your library** tab lists the show folders in the current download folder (local or SMB). Click a show to see its seasons, episode codes, sizes, and dates beside the list. Filter by show or episode title and sort by name, episode count, size, or most recently added. Videos directly in the root folder appear under **Other videos**. Click **Scan download folder** to build the list. The scan also records every recognised video into completed history, replacing the earlier **Scan existing downloads into history** button. Recognised names contain a `[roosterteeth-…]`, `[youtube-…]`, or 11-character YouTube `[id]`. Downloads that finish after a scan appear in the list immediately and are confirmed by the next scan. The list is saved per destination and survives restarts.

### Finding missing episodes

The library checks for missing episodes in two ways.

- **Numbering gaps.** Each show lists the episode numbers absent between the ones on disk, season by season, counting from episode 1. For example, if Season 02 has E01, E02 and E05, then S02E03–S02E04 is listed. The show row shows how many gaps it has, and the summary line counts the shows that have any. File names alone cannot reveal episodes after the last one you have.
- **Compare with RT Archive.** Open a show and click **Compare with RT Archive** to check the folder against the full catalog. The check matches the folder name to an RT Archive show. When no show has exactly that name, it suggests close matches (for example, the separate Red vs. Blue series) for you to pick from. An episode counts as present if a file anywhere in the library has its archive ID, or if a file in the folder has the same episode code or title. Missing episodes are labelled **not downloaded**, **queued**, or **no archived copy**. Episodes that history records as downloaded but that are no longer in the folder are marked too. Tick **Only show episodes not downloaded or queued** to hide the ones already in the queue. The setting is remembered and applies to every show. **Queue N missing** downloads the ones that can be downloaded into the same show folder, using the Website/YouTube preference from the archive browser. The comparison is `GET /api/library/missing?show=<folder>`, with an optional `show_id`.

While you paste URLs, each one is labelled **downloaded**, **queued**, or **not downloaded**. Downloaded videos found in the last scan show their show and episode. Tick **Skip ones already downloaded** to queue only the new ones; otherwise pasted URLs are downloaded again as before. The archive browser shows the same status next to each episode. The check is `POST /api/library/check` with `{"urls": [...]}`, and the grouped listing is `GET /api/library`.

## Jellyfin files and artwork

Numbered show episodes use this layout.

```text
Show Title/
  tvshow.nfo
  Season 02/
    S02E03 - Episode Title [source-id].mkv
    S02E03 - Episode Title [source-id].nfo
    S02E03 - Episode Title [source-id].info.json
    S02E03 - Episode Title [source-id].jpg
```

The NFO contains the supplied or extracted title, description, release date, show, season, episode, and source identifier when available. Unknown season and episode numbers are left unspecified. Direct URL downloads use extracted metadata and can be organized in a Home Videos and Photos library. Add numbered shows to a Jellyfin Shows library. Embedded thumbnails and the thumbnail backfill tool are retained.

**Scan for missing thumbnails** looks for videos with archive identifiers, adds missing JPG sidecars, and fetches available catalog artwork. Its status reports files checked, additions, and failures. Catalog and Internet Archive availability determine which artwork can be retrieved.

## Following shows and notifications

Browse to a show, choose a check interval and the **Queue newly archived episodes** option, then click **Follow this show**. The default interval is six hours. The first successful check records the current archived catalog as a baseline. Later checks detect newly archived episodes, including previously unavailable episodes that acquire an archive link.

Automatic queuing starts disabled. Enabling it queues newly detected episodes using the selected source preference and the current destination settings. Existing episodes can be queued through the browser. Follow the same show again to update its preference, interval, or automatic queue setting. **Check now** checks followed shows immediately. **Unfollow** removes its subscription.

Save a complete ntfy topic URL, such as `https://ntfy.example.com/rt-grabber`, and an access token if your server requires it. Leave the token field blank to retain the saved token, or use **Clear saved token**. **Send test notification** verifies the saved configuration. Notifications cover new episodes, final job failures, storage pauses, and finished batches. Notification failures appear in the interface and server logs without changing a successful download into a failure. An empty topic URL disables ntfy.

To post to Discord, open a channel's **Edit Channel → Integrations → Webhooks**, create a webhook, copy its URL (`https://discord.com/api/webhooks/…`), paste it into **Discord webhook URL**, and save. The URL works like a password, so it stays hidden after saving; leave the field blank to keep it, or use **Remove Discord webhook**. Discord and ntfy can be used together; each notification goes to every configured service. Discord messages arrive as colored embeds (red for failures, amber for storage warnings) and never mention or ping anyone.

## Storage checks and Proxmox

The app checks staging and local destination free space and probes actual writability before starting a job and every three seconds while transfers are active. Low space or a failed write pauses the queue. The reserve is a threshold rather than a reservation for the eventual download size. Keep enough headroom for all workers, copies, and post-processing.

The free space inside an LXC filesystem can differ from the capacity of its Proxmox LVM thin pool. Use the optional node exporter to provide pool data and metadata percentages to RT Grabber.

1. Copy `scripts/report-thin-pool.py` to the Proxmox node that hosts the pool.
2. Choose an existing shared directory visible to both that node and the Docker guest. Make its status directory available to RT Grabber as a read-only bind mount, for example `/monitor`. The actual host paths depend on your existing LXC/shared-storage mounts.
3. Run the exporter on the Proxmox node once a minute, using cron or your scheduler. Replace the output path below with that shared directory.

```bash
python3 /path/to/report-thin-pool.py --pool pve/data --output /path/to/shared/pool-status/pve-data.json
```

4. In Compose, enable the example status-directory mount and set `POOL_STATUS_FILE=/monitor/pve-data.json`, or save that path in **Settings**. The default pause threshold is 95% for either data or metadata usage. An unreadable, invalid, failed, or more-than-three-minute-old report blocks new work and pauses active transfers.

This feed provides a pause signal. Pool expansion, reclaiming space, filesystem repair, and checking other affected guests remain Proxmox administration tasks. Configure node-level alerts as well. Restore pool capacity and repair affected filesystems before resuming an emergency-read-only guest. The app validates writes even when a mount reports `rw`.

## Updating and backups

Back up `/config` and preserve `/staging` for interrupted jobs. Stop RT Grabber when copying its SQLite database, or use SQLite’s backup facilities to produce a consistent live backup. A raw copy of just `state.sqlite3` while its WAL is active can omit recent transactions. Protect configuration and database backups because saved SMB credentials and notification tokens are stored there.

The performance update adds database summary columns and indexes automatically at startup. Existing job records are backfilled once. When rolling back to a version from before this schema update, restore its matching database backup.

Update from your checked-out deployment branch and rebuild.

```bash
git pull --ff-only
docker compose up -d --build
```

The supplied Docker health check tests the API. **Check storage** under **Saving to** checks write availability. Run a single app process per `/config` database and staging mount. Uvicorn’s multi-worker/reload modes are unsuitable for this background worker model.

## Environment variables

| Variable | Default or purpose |
| --- | --- |
| `HOST` | `127.0.0.1` natively, `0.0.0.0` in Docker |
| `PORT` | `8765` |
| `CONFIG_DIR` | Repository folder natively, `/config` in Docker |
| `OUTPUT_DIR` | Initial local output folder, `/downloads` in Docker |
| `STAGING_DIR` | Initial staging folder, `/staging` in Docker |
| `POOL_STATUS_FILE` | Optional initial path to the node-exported pool status JSON |
| `YT_DLP_BIN` | `yt-dlp` |
| `FFMPEG_BIN` | `ffmpeg` for artwork conversion |
| `LOG_LEVEL` | `INFO` |

Saved UI settings take precedence over initial environment defaults. The Docker image also directs yt-dlp’s cache to `/staging/cache`. Remote access should use your authenticated reverse proxy. API responses hide saved passwords and tokens, and the application has no built-in user login.

## Development checks

Install the normal requirements plus `httpx` for FastAPI’s test client, then run the regression suite.

```bash
python -m pip install -r requirements.txt httpx
python -m unittest discover -s tests -v
```
