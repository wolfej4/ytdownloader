"""Regression tests for durable jobs, delivery, catalog paging, and followed shows."""

import importlib.util
import json
import os
import sqlite3
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

# Import the service without starting workers or touching an existing configuration.
_IMPORT_DIRECTORY = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {"CONFIG_DIR": _IMPORT_DIRECTORY.name,
                             "OUTPUT_DIR": _IMPORT_DIRECTORY.name + "/media",
                             "STAGING_DIR": _IMPORT_DIRECTORY.name + "/stage"}):
    import app

from downloads import DownloadManager, Interrupted, destination_id
from state import JobStore


class ArchiveWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config = {**app.DEFAULTS, "output_dir": str(self.root / "output"),
                       "staging_dir": str(self.root / "staging"), "min_free_gb": 0,
                       "max_retries": 2, "ntfy_url": "", "pool_status_file": ""}
        self.store = JobStore(self.root / "config" / "state.sqlite3")
        self.manager = DownloadManager(self.store, self.config)
        self.globals = patch.multiple(app, config=self.config, store=self.store, manager=self.manager,
                                      CONFIG_DIR=self.root / "config", CONFIG_PATH=self.root / "config" / "config.json")
        self.globals.start()
        self.client = TestClient(app.app)

    def tearDown(self):
        self.globals.stop()
        self.store.close()
        self.temporary.cleanup()

    def enqueue(self, url="https://archive.org/details/roosterteeth-123", **fields):
        item = app.DownloadItem(url=url, **fields)
        result = self.store.enqueue(app.prepare_items([item]))
        return result["created"][0]

    def fake_download(self, job, media, archive):
        target = media / "Example" / "Season 02" / "S02E03 - Title [roosterteeth-123].mkv"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"video bytes")
        target.with_suffix(".info.json").write_text(json.dumps({"title": "Extracted title", "upload_date": "20261117"}))
        archive.write_text(archive.read_text() + "archive.org roosterteeth-123\n")

    def test_concurrent_enqueue_and_claim_are_unique(self):
        prepared = app.prepare_items([app.DownloadItem(url="https://youtu.be/video-id")])
        with ThreadPoolExecutor(max_workers=8) as workers:
            results = list(workers.map(lambda _: self.store.enqueue(prepared), range(20)))
        self.assertEqual(sum(len(result["created"]) for result in results), 1)
        with ThreadPoolExecutor(max_workers=8) as workers:
            claims = list(workers.map(lambda _: self.store.claim(3), range(20)))
        self.assertEqual(sum(job is not None for job in claims), 1)

    def test_history_survives_clearing_and_cross_source_aliases(self):
        jid = self.enqueue(keys=["ia:youtube-video-id", "youtube:video-id"])
        self.store.finish(jid, ["archive.org roosterteeth-123"])
        self.store.remove(jid)
        result = self.store.enqueue(app.prepare_items([app.DownloadItem(url="https://youtu.be/video-id")]))
        self.assertEqual(result["created"], [])
        self.assertEqual(result["skipped"], 1)
        self.config["output_dir"] = str(self.root / "another-destination")
        result = self.store.enqueue(app.prepare_items([app.DownloadItem(url="https://youtu.be/video-id")]))
        self.assertEqual(len(result["created"]), 1)

    def test_legacy_archive_and_playlist_entries_populate_history(self):
        archive = self.root / ".downloaded.txt"
        archive.write_text("youtube older-video\narchive.org roosterteeth-older\n")
        destination = destination_id(app.current_target())
        self.store.import_archive(archive, destination)
        done, _ = self.store.history(destination)
        self.assertTrue({"youtube:older-video", "ia:youtube-older-video", "ia:roosterteeth-older"} <= done)
        jid = self.enqueue(url="https://www.youtube.com/playlist?list=list-id")
        self.store.finish(jid, ["youtube child-video"])
        self.assertIn("youtube:child-video", self.store.history(destination)[0])

    def test_reopen_recovers_running_upload_without_redownloading(self):
        jid = self.enqueue(show="Example", season=2, episode=3)
        job = self.store.claim(3)
        media = self.root / "staging" / jid / "media"
        media.mkdir(parents=True)
        archive = media.parent / "archive.txt"
        archive.write_text("")
        self.fake_download(job, media, archive)
        self.store.update(jid, status="uploading", download_complete=True,
                          video_files=[str(p.relative_to(media)) for p in media.rglob("*.mkv")])
        self.store.close()
        self.store = JobStore(self.root / "config" / "state.sqlite3")
        app.store = self.store
        self.manager.store = self.store
        self.store.recover()
        with patch.object(self.manager, "download") as download:
            self.manager.run_job(self.store.claim(3))
            download.assert_not_called()
        self.assertEqual(self.store.get(jid)["status"], "done")
        self.assertTrue((self.root / "output" / "Example" / "Season 02" / "S02E03 - Title [roosterteeth-123].mkv").is_file())

    def test_upload_failure_keeps_media_then_retry_delivers(self):
        jid = self.enqueue(show="Example", season=2, episode=3, title="A & B", description="<p>A description</p>")
        with patch.object(self.manager, "download", side_effect=self.fake_download), patch.object(self.manager, "deliver", side_effect=OSError("SMB offline")):
            self.manager.run_job(self.store.claim(3))
        job = self.store.get(jid)
        self.assertEqual(job["status"], "retry_wait")
        self.assertTrue(job["download_complete"])
        self.assertTrue((self.root / "staging" / jid / "media").is_dir())
        self.assertFalse(self.store.history(job["destination"])[0])
        self.store.update(jid, next_attempt_at=0)
        with patch.object(self.manager, "download") as download:
            self.manager.run_job(self.store.claim(3))
            download.assert_not_called()
        self.assertEqual(self.store.get(jid)["status"], "done")
        nfo = self.root / "output" / "Example" / "Season 02" / "S02E03 - Title [roosterteeth-123].nfo"
        metadata = ET.parse(nfo).getroot()
        self.assertEqual(metadata.tag, "episodedetails")
        self.assertEqual(metadata.findtext("title"), "A & B")
        self.assertEqual(metadata.findtext("plot"), "A description")
        self.assertEqual(metadata.findtext("aired"), "2026-11-17")
        self.assertFalse((self.root / "staging" / jid).exists())

    def test_emergency_read_only_pauses_and_preserves_work(self):
        jid = self.enqueue()
        with patch.object(self.manager, "check_storage", side_effect=OSError(30, "Read-only file system")):
            self.manager.run_job(self.store.claim(3))
        self.assertEqual(self.store.get(jid)["status"], "paused")
        self.assertTrue(self.store.setting("paused"))
        self.assertIsNone(self.store.claim(3))
        self.manager.resume()
        self.assertEqual(self.store.get(jid)["status"], "queued")

    def test_pause_recovery_and_cancel_control(self):
        jid = self.enqueue()
        job = self.store.claim(3)
        self.manager.pause()
        with self.assertRaises(Interrupted):
            self.manager.control(jid)
        self.store.update(jid, status="paused")
        self.manager.resume()
        self.assertFalse(self.store.setting("paused"))
        self.assertEqual(self.store.get(jid)["status"], "queued")
        self.client.post(f"/api/jobs/{jid}/cancel")
        with self.assertRaises(Interrupted):
            self.manager.control(jid)
        self.assertEqual(self.client.post(f"/api/jobs/{jid}/retry").status_code, 200)
        with self.manager.process_lock:
            self.manager.in_flight.add(jid)
        self.store.update(jid, status="cancelled")
        self.assertEqual(self.client.post(f"/api/jobs/{jid}/retry").status_code, 409)
        self.assertEqual(self.client.delete(f"/api/jobs/{jid}").status_code, 409)

    def test_pool_status_rejects_full_stale_or_invalid_reports(self):
        path = self.root / "pool.json"
        self.config["pool_status_file"] = str(path)
        status = {"checked_at": time.time(), "pool": "pve/data", "data_percent": 100, "metadata_percent": 3.46}
        path.write_text(json.dumps(status))
        with self.assertRaisesRegex(OSError, "data_percent"):
            self.manager.check_storage()
        status.update(data_percent=50, checked_at=time.time()-181)
        path.write_text(json.dumps(status))
        with self.assertRaisesRegex(OSError, "3 minutes"):
            self.manager.check_storage()
        status["checked_at"] = time.time()
        path.write_text(json.dumps(status))
        self.assertTrue(self.manager.check_storage())
        path.write_text("not JSON")
        with self.assertRaises(OSError):
            self.manager.check_storage()

    def test_catalog_pages_beyond_5000_have_exclusive_document_cursors(self):
        def query(body):
            structured = body["structuredQuery"]
            start = 0
            if "startAt" in structured:
                self.assertFalse(structured["startAt"]["before"])
                name = structured["startAt"]["values"][0]["referenceValue"]
                self.assertTrue(name.startswith("projects/rt-archive/"))
                start = int(name.rsplit("/", 1)[1]) + 1
            return [{"id": str(i), "title": str(i), "platform": "roosterteeth", "ai_id": f"roosterteeth-{i}", "date": i}
                    for i in range(start, min(5011, start + structured["limit"]))]
        with patch.object(app, "get_shows", return_value=[]), patch.object(app, "_run_firestore_query", side_effect=query):
            first = self.client.get("/api/browse/shows/example/episodes").json()
            second = self.client.get("/api/browse/shows/example/episodes", params={"cursor": first["next_cursor"]}).json()
        self.assertEqual(len(first["episodes"]), 5000)
        self.assertEqual(len(second["episodes"]), 11)
        self.assertIsNone(second["next_cursor"])
        self.assertFalse({ep["id"] for ep in first["episodes"]} & {ep["id"] for ep in second["episodes"]})
        invalid = self.client.get("/api/browse/shows/example/episodes?cursor=invalid")
        self.assertEqual(invalid.status_code, 400)

    def test_follow_baseline_new_archive_and_no_duplicate_notifications(self):
        self.client.post("/api/follows", json={"show_id": "example", "title": "Example", "auto_queue": True})
        documents = [{"id": "old", "platform": "roosterteeth", "ai_id": "roosterteeth-old"}]
        with patch.object(app, "_catalog_page", side_effect=lambda *args: (documents, None)), patch.object(self.manager, "notify") as notify:
            app.check_follows(force=True)
            self.assertEqual(self.store.jobs(), [])
            documents.append({"id": "new", "platform": "roosterteeth", "ai_id": "roosterteeth-new"})
            app.check_follows(force=True)
            app.check_follows(force=True)
            self.assertEqual(len(self.store.jobs()), 1)
            notify.assert_called_once()
        subscription = self.store.subscriptions()[0]
        self.assertEqual(len(subscription["known_keys"]), 2)

    def test_settings_preserve_secrets_and_jobs_snapshot_destination(self):
        self.config.update(smb={"host": "server", "share": "media", "password": "secret"}, ntfy_token="ntfy-secret")
        result = self.client.get("/api/config")
        self.assertNotIn("secret", result.text)
        jid = self.enqueue()
        jobs = self.client.get("/api/jobs")
        self.assertNotIn("secret", jobs.text)
        self.config["smb"]["share"] = "elsewhere"
        self.assertEqual(self.store.get(jid)["target"]["share"], "media")
        self.assertEqual(self.client.post("/api/config", json={"bandwidth_limit": "--bad"}).status_code, 400)
        self.assertEqual(self.client.post("/api/config", json={"bandwidth_limit": "5M"}).status_code, 200)

    def test_smb_copy_verifies_then_renames_and_keeps_source(self):
        jid = self.enqueue()
        self.store.update(jid, target={"kind": "smb", "host": "server", "share": "media"})
        job = self.store.get(jid)
        media = self.root / "source"
        media.mkdir()
        original = media / "video.mkv"
        original.write_bytes(b"original")
        copied = self.root / "copied.part"
        with patch("downloads.smbclient.register_session"), patch("downloads.smbclient.makedirs"), \
             patch("downloads.smbclient.open_file", side_effect=lambda *args, **kwargs: copied.open("wb")), \
             patch("downloads.smbclient.stat", side_effect=lambda *args: copied.stat()), \
             patch("downloads.smbclient.replace") as replace:
            self.manager.deliver(job, media)
            replace.assert_called_once()
            self.assertTrue(replace.call_args.args[0].endswith(".part"))
        self.assertEqual(original.read_bytes(), b"original")
        self.assertEqual(copied.read_bytes(), b"original")

    def test_long_names_get_a_short_temporary_name_in_the_same_folder(self):
        jid = self.enqueue()
        job = self.store.get(jid)
        name = ("Let_s_Play_Minecraft_-_Episode_13_-_Find_the_Tower_Part_1_Rooster_Teeth-[8yC3Jl77Ywo].mp4 "
                "[youtube-8yC3Jl77Ywo\u29f8Let_s_Play_Minecraft_-_Episode_13_-_Find_the_Tower_Part_1_Rooster_Teeth-"
                "[8yC3Jl77Ywo].mp4].info.json")
        self.assertGreater(len(name.encode()), 210)
        media = self.root / "source"
        (media / "Let's Play Minecraft").mkdir(parents=True)
        (media / "Let's Play Minecraft" / name).write_bytes(b"{}")
        # Remote: the temporary name stays short and sits beside the destination.
        job["target"] = {"kind": "smb", "host": "server", "share": "media", "subdir": "roosterteeth"}
        copied = self.root / "copied.part"
        with patch("downloads.smbclient.register_session"), patch("downloads.smbclient.makedirs"), \
             patch("downloads.smbclient.open_file", side_effect=lambda *args, **kwargs: copied.open("wb")), \
             patch("downloads.smbclient.stat", side_effect=lambda *args: copied.stat()), \
             patch("downloads.smbclient.replace") as replace:
            self.manager.deliver(job, media)
        temporary, destination = replace.call_args.args
        folder = "\\\\server\\media\\roosterteeth\\Let's Play Minecraft\\"
        self.assertEqual(destination, folder + name)
        self.assertTrue(temporary.startswith(folder))
        self.assertLessEqual(len(temporary.rsplit("\\", 1)[1].encode()), 60)
        # Local: the file arrives under its full name with no temporary left over.
        library = self.root / "library"
        job["target"] = {"kind": "local", "path": str(library)}
        self.manager.deliver(job, media)
        self.assertEqual(sorted(p.name for p in (library / "Let's Play Minecraft").iterdir()), [name])

    def test_library_recognizes_archive_file_ids_with_a_slash(self):
        name = ("Let_s_Play_Minecraft_-_Episode_13_-_Find_the_Tower_Part_1_Rooster_Teeth-[8yC3Jl77Ywo].mp4 "
                "[youtube-8yC3Jl77Ywo\u29f8Let_s_Play_Minecraft_-_Episode_13_-_Find_the_Tower_Part_1_Rooster_Teeth-"
                "[8yC3Jl77Ywo].mp4].mkv")
        self.assertEqual(app._bracket_id(name), "youtube-8yC3Jl77Ywo")
        self.assertIn("youtube:8yC3Jl77Ywo", app._video_id_keys(app._bracket_id(name)))
        self.assertEqual(app._bracket_id("S01E02 - Title [roosterteeth-123].mkv"), "roosterteeth-123")
        self.assertEqual(app._bracket_id("Title [dQw4w9WgXcQ].mkv"), "dQw4w9WgXcQ")

    def test_5000_jobs_persist_and_dashboard_pages(self):
        items = [app.DownloadItem(url=f"https://archive.org/details/roosterteeth-{i}") for i in range(5000)]
        result = self.store.enqueue(app.prepare_items(items))
        self.assertEqual(len(result["created"]), 5000)
        first = self.client.get("/api/jobs?limit=50").json()
        self.assertEqual(len(first["jobs"]), 50)
        self.assertEqual(first["total"], 5000)
        self.assertEqual(first["counts"]["queued"], 5000)
        self.assertEqual(len(self.client.get("/api/batches").json()["batches"]), 1)

    def test_low_space_stops_before_download(self):
        jid = self.enqueue()
        self.config["min_free_gb"] = 100000
        with patch.object(self.manager, "download") as download:
            self.manager.run_job(self.store.claim(3))
            download.assert_not_called()
        self.assertEqual(self.store.get(jid)["status"], "paused")
        self.assertIn("reserve", self.store.setting("pause_reason"))

    def test_cancellation_wins_over_retry_and_completion(self):
        jid = self.enqueue()
        job = self.store.claim(3)
        self.store.update(jid, status="cancelled")
        self.manager.fail(job, RuntimeError("temporary failure"))
        self.assertEqual(self.store.get(jid)["status"], "cancelled")
        self.assertFalse(self.store.finish(jid, ["youtube should-not-complete"]))
        self.assertNotIn("youtube:should-not-complete", self.store.history(job["destination"])[0])

    def test_smb_size_mismatch_preserves_original_and_never_publishes(self):
        jid = self.enqueue()
        job = self.store.get(jid)
        job["target"] = {"kind": "smb", "host": "server", "share": "media"}
        media = self.root / "source"
        media.mkdir()
        (media / "video.mkv").write_bytes(b"original")
        temporary = self.root / "copy"
        with patch("downloads.smbclient.register_session"), patch("downloads.smbclient.makedirs"), \
             patch("downloads.smbclient.open_file", side_effect=lambda *args, **kwargs: temporary.open("wb")), \
             patch("downloads.smbclient.stat", return_value=Mock(st_size=1)), \
             patch("downloads.smbclient.replace") as replace:
            with self.assertRaisesRegex(RuntimeError, "size mismatch"):
                self.manager.deliver(job, media)
            replace.assert_not_called()
        self.assertTrue((media / "video.mkv").exists())

    def test_notification_uses_saved_token_and_failure_preserves_job_success(self):
        self.config.update(ntfy_url="https://ntfy.example.com/test", ntfy_token="private-token")
        response = Mock()
        with patch("downloads.requests.post", return_value=response) as post:
            self.assertTrue(self.manager.notify("Batch finished", "Message"))
            self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer private-token")
            self.assertEqual(post.call_args.kwargs["data"], b"Message")
        import requests
        with patch("downloads.requests.post", side_effect=requests.Timeout("temporarily unavailable")):
            self.assertFalse(self.manager.notify("Batch finished", "Message"))
            self.assertIn("temporarily unavailable", self.manager.last_notification_error)

    def test_pool_exporter_uses_lvm_report_and_writes_error_status(self):
        spec = importlib.util.spec_from_file_location("pool_exporter", Path(__file__).resolve().parents[1] / "scripts" / "report-thin-pool.py")
        exporter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(exporter)
        report = {"report": [{"lv": [{"lv_attr": "twi-aotz--", "data_percent": "75.20", "metadata_percent": "3.40"}]}]}
        destination = self.root / "shared" / "pool.json"
        with patch.object(exporter.subprocess, "run", return_value=Mock(stdout=json.dumps(report))):
            result = exporter.report("pve/data", destination)
        self.assertEqual(result["data_percent"], 75.2)
        self.assertEqual(json.loads(destination.read_text())["error"], "")
        with patch.object(exporter.subprocess, "run", side_effect=OSError("lvs unavailable")):
            result = exporter.report("pve/data", destination)
        self.assertEqual(result["error"], "lvs unavailable")

    def test_missing_staging_never_completes_or_records_history(self):
        jid = self.enqueue()
        self.store.update(jid, download_complete=True, video_files=["missing.mkv"])
        self.manager.run_job(self.store.claim(3))
        job = self.store.get(jid)
        self.assertEqual(job["status"], "retry_wait")
        self.assertIn("missing", job["error"])
        self.assertEqual(self.store.history(job["destination"])[0], set())

    def test_manual_queue_defaults_to_redownload_and_blocks_existing_jobs(self):
        jid = self.enqueue(keys=["ia:youtube-mirror", "youtube:mirror"])
        self.store.finish(jid, ["archive.org roosterteeth-123"])
        payload = {"items": [{"url": "https://youtu.be/mirror", "keys": ["ia:roosterteeth-123"]}], "redownload": False}
        normal = self.client.post("/api/download", json=payload).json()
        self.assertEqual(normal["created"], [])
        payload.pop("redownload")
        fresh = self.client.post("/api/download", json=payload).json()
        self.assertEqual(len(fresh["created"]), 1)
        job = self.store.get(fresh["created"][0])
        self.assertTrue(job["redownload"])
        self.assertEqual(job["target"], app.current_target())
        duplicate = self.client.post("/api/download", json=payload).json()
        self.assertEqual(duplicate["created"], [])
        self.assertEqual(duplicate["skipped"], 1)
        self.assertEqual(self.store.get(jid)["status"], "done")

    def test_default_redownload_uses_fresh_archive_and_overwrites_existing_file(self):
        original = self.enqueue(show="Example", season=2, episode=3)
        self.store.finish(original, ["archive.org roosterteeth-123"])
        output = self.root / "output" / "Example" / "Season 02" / "S02E03 - Title [roosterteeth-123].mkv"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"old video contents")
        result = self.client.post("/api/download", json={"items": [{
            "url": "https://archive.org/details/roosterteeth-123", "show": "Example", "season": 2, "episode": 3,
        }]}).json()
        fresh_id = result["created"][0]

        def download(job, media, archive):
            self.assertEqual(archive.read_text().strip(), "")
            self.fake_download(job, media, archive)

        with patch.object(self.manager, "download", side_effect=download):
            self.manager.run_job(self.store.claim(3))
        self.assertEqual(self.store.get(fresh_id)["status"], "done")
        self.assertEqual(output.read_bytes(), b"video bytes")
        self.assertEqual(self.store.get(original)["status"], "done")

    def test_pasted_urls_default_to_redownload_after_restart(self):
        jid = self.enqueue()
        self.store.finish(jid, ["archive.org roosterteeth-123"])
        result = self.client.post("/api/download", json={
            "urls": ["https://archive.org/details/roosterteeth-123"],
        }).json()
        fresh_id = result["created"][0]
        self.store.close()
        self.store = JobStore(self.root / "config" / "state.sqlite3")
        app.store = self.store
        self.manager.store = self.store
        self.store.recover()
        self.assertTrue(self.store.get(fresh_id)["redownload"])
        self.assertEqual(self.store.get(fresh_id)["status"], "queued")

    def test_legacy_database_migration_preserves_jobs_history_and_pause(self):
        path = self.root / "legacy.sqlite3"
        job = {"id": "legacy", "status": "done", "queued_at": 100, "next_attempt_at": 0,
               "batch_id": "legacy-batch", "title": "Straße 100%_literal", "show": "Example",
               "url": "https://archive.org/details/old", "error": "", "log": ["legacy log"],
               "delivered_bytes": 123}
        with sqlite3.connect(path) as db:
            db.executescript("""
                CREATE TABLE jobs (id TEXT PRIMARY KEY,status TEXT NOT NULL,queued_at REAL NOT NULL,
                                   next_attempt_at REAL NOT NULL DEFAULT 0,data TEXT NOT NULL);
                CREATE TABLE completed (destination TEXT,key TEXT,finished REAL,PRIMARY KEY(destination,key));
                CREATE TABLE settings (key TEXT PRIMARY KEY,data TEXT NOT NULL);
            """)
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,?)", (job["id"], job["status"], 100, 0, json.dumps(job)))
            db.execute("INSERT INTO completed VALUES ('local:old','ia:old',100)")
            db.execute("INSERT INTO settings VALUES ('paused','true')")
        migrated = JobStore(path)
        try:
            self.assertEqual(migrated.get("legacy"), job)
            self.assertEqual(migrated.job_page(q="STRASSE")[1], 1)
            self.assertEqual(migrated.job_page(q="100%_literal")[1], 1)
            self.assertEqual(migrated.summary()[1], 123)
            self.assertEqual(migrated.batches()[0]["done"], 1)
            self.assertEqual(migrated.history("local:old")[0], {"ia:old"})
            self.assertTrue(migrated.setting("paused"))
            self.assertEqual(migrated.db.execute("SELECT priority FROM jobs WHERE id='legacy'").fetchone()[0], 100)
        finally:
            migrated.close()

    def test_page_decodes_only_visible_jobs_and_summaries_skip_payloads(self):
        items = [app.DownloadItem(url=f"https://archive.org/details/roosterteeth-{i}") for i in range(150)]
        self.store.enqueue(app.prepare_items(items))
        with patch("state.json.loads", wraps=json.loads) as decode:
            page, total = self.store.job_page(offset=50, limit=25)
            self.assertEqual((len(page), total), (25, 150))
            self.assertEqual(decode.call_count, 25)
        with patch("state.json.loads", side_effect=AssertionError("Summary read a JSON payload")):
            self.assertEqual(self.store.summary()[0]["queued"], 150)
            self.assertEqual(self.store.batches()[0]["total"], 150)

    def test_log_payload_is_optional_and_opened_separately(self):
        jid = self.enqueue()
        self.store.update(jid, log=["one line", "second line"])
        compact = self.client.get("/api/jobs?limit=50&include_logs=false").json()["jobs"][0]
        self.assertNotIn("log", compact)
        self.assertTrue(compact["has_log"])
        self.assertNotIn("target", compact)
        self.assertEqual(self.client.get(f"/api/jobs/{jid}/logs").json()["log"], ["one line", "second line"])
        self.assertEqual(self.client.get("/api/jobs").json()["jobs"][0]["log"], ["one line", "second line"])
        self.assertEqual(self.client.get("/api/jobs/unknown/logs").status_code, 404)

    def test_database_search_and_summaries_follow_state_changes(self):
        first = self.enqueue()
        second = self.enqueue(url="https://archive.org/details/other")
        self.store.update(first, status="done", delivered_bytes=123, title="Straße 100%_literal")
        self.store.update(second, status="error", error="temporary failure")
        page, total = self.store.job_page(q="STRASSE", status="done", limit=1)
        self.assertEqual(total, 1)
        self.assertEqual(page[0]["id"], first)
        self.assertEqual(self.store.job_page(q="100%_literal")[1], 1)
        self.assertEqual(self.store.job_page(q="TEMPORARY FAILURE")[1], 1)
        self.assertEqual(self.store.summary()[1], 123)
        self.assertEqual(len(self.store.jobs_by_status(("error",))), 1)
        self.assertEqual(self.store.jobs_by_status(()), [])
        self.assertEqual(len(self.client.get("/api/batches?limit=1").json()["batches"]), 1)
        self.store.remove(first)
        self.assertEqual(self.store.job_page(q="STRASSE")[1], 0)
        self.assertEqual(self.store.summary()[1], 0)

    def test_storage_monitor_only_checks_active_jobs_and_unique_paths(self):
        for index in range(3):
            jid = self.enqueue(url=f"https://archive.org/details/{index}")
            self.store.update(jid, status="running")
        self.manager.stop_event = Mock()
        self.manager.stop_event.wait.side_effect = [False, True]
        with patch.object(self.store, "jobs", side_effect=AssertionError("Full history scan")), \
             patch("downloads.storage_check", return_value={}) as check:
            self.manager.monitor()
        self.assertEqual(check.call_count, 2)
        self.assertEqual({call.args[0] for call in check.call_args_list},
                         {self.config["staging_dir"], self.config["output_dir"]})

    def test_batch_notification_uses_summary_for_only_its_batch(self):
        jid = self.enqueue()
        job = self.store.get(jid)
        self.store.finish(jid, [], delivered_bytes=10)
        with patch.object(self.store, "jobs", side_effect=AssertionError("Full history scan")), \
             patch.object(self.manager, "notify", return_value=True) as notify:
            self.manager.notify_batch(job["batch_id"])
            self.manager.notify_batch(job["batch_id"])
            notify.assert_called_once()

    def test_catalog_query_projects_only_episode_fields(self):
        response = Mock()
        response.json.return_value = []
        with patch.object(app.requests, "post", return_value=response) as post:
            app._run_firestore_query({"structuredQuery": {"from": [{"collectionId": "videos"}], "limit": 50}})
        query = post.call_args.kwargs["json"]["structuredQuery"]
        fields = {field["fieldPath"] for field in query["select"]["fields"]}
        self.assertIn("linked_video_id", fields)
        self.assertIn("rt_metadata.attributes", fields)
        self.assertNotIn("rt_metadata.included", fields)
        self.assertEqual(query["limit"], 50)

    def write_video(self, relative, data=b"video"):
        path = Path(self.config["output_dir"]) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def scan_library(self):
        self.assertEqual(self.client.post("/api/library/scan").json(), {"started": True})
        for _ in range(200):
            if not self.client.get("/api/library/scan").json()["running"]:
                break
            time.sleep(0.02)
        status = self.client.get("/api/library/scan").json()
        self.assertEqual(status["error"], "")
        return status

    def test_library_scan_groups_videos_by_show_and_records_history(self):
        self.write_video("Red vs. Blue/Season 02/S02E03 - Club Wrecked [roosterteeth-123].mkv", b"x" * 10)
        self.write_video("Red vs. Blue/Season 01/S01E01 - Why Are We Here [roosterteeth-1].mp4", b"x" * 5)
        self.write_video("Red vs. Blue/Season 01/S01E01 - Why Are We Here [roosterteeth-1].nfo")
        self.write_video("Achievement Hunter/Let's Play [dQw4w9WgXcQ].webm")
        self.write_video("Loose Clip.mkv")
        self.write_video(".hidden/Ignored [roosterteeth-9].mkv")
        status = self.scan_library()
        self.assertEqual((status["checked"], status["recorded"]), (4, 3))

        library = self.client.get("/api/library").json()
        self.assertIsNotNone(library["scanned_at"])
        self.assertEqual(library["total_videos"], 4)
        self.assertEqual(library["total_size"], 10 + 5 + 5 + 5)
        self.assertEqual([show["show"] for show in library["shows"]],
                         ["Achievement Hunter", "Red vs. Blue", app.LOOSE_FILES])
        rvb = library["shows"][1]
        self.assertEqual((rvb["count"], rvb["size"]), (2, 15))
        first, second = rvb["episodes"]
        self.assertEqual((first["season"], first["episode"], first["title"]), (1, 1, "Why Are We Here"))
        self.assertEqual((second["season"], second["episode"], second["title"]), (2, 3, "Club Wrecked"))
        self.assertEqual(second["video_id"], "roosterteeth-123")
        self.assertEqual(library["shows"][0]["episodes"][0]["title"], "Let's Play")

        done, _ = self.store.history(destination_id(app.current_target()))
        self.assertTrue({"ia:roosterteeth-123", "ia:roosterteeth-1", "youtube:dQw4w9WgXcQ",
                         "ia:youtube-dQw4w9WgXcQ"} <= done)
        self.assertNotIn("ia:roosterteeth-9", done)

    def test_library_check_reports_downloaded_queued_and_new_urls(self):
        self.write_video("Red vs. Blue/Season 02/S02E03 - Club Wrecked [roosterteeth-123].mkv")
        self.write_video("Mirror/Clip [youtube-abcdefghijk].mkv")
        self.scan_library()
        history_only = self.enqueue(url="https://archive.org/details/roosterteeth-77")
        self.store.finish(history_only, [])
        self.enqueue(url="https://archive.org/details/roosterteeth-555")
        urls = ["https://archive.org/details/roosterteeth-123",
                "https://www.youtube.com/watch?v=abcdefghijk",
                "https://archive.org/details/roosterteeth-77",
                "https://archive.org/details/roosterteeth-555",
                "https://archive.org/details/roosterteeth-999",
                "not a url", "  "]
        results = self.client.post("/api/library/check", json={"urls": urls}).json()["results"]
        self.assertEqual([r["status"] for r in results],
                         ["downloaded", "downloaded", "downloaded", "queued", "new", "invalid"])
        self.assertEqual((results[0]["show"], results[0]["season"], results[0]["episode"], results[0]["title"]),
                         ("Red vs. Blue", 2, 3, "Club Wrecked"))
        self.assertTrue(results[1]["on_disk"])
        self.assertEqual(results[1]["show"], "Mirror")
        self.assertFalse(results[2]["on_disk"])

    def test_library_includes_jobs_finished_after_the_last_scan(self):
        self.scan_library()
        jid = self.enqueue(show="Example", season=2, episode=3)
        self.store.update(jid, video_files=["Example/Season 02/S02E03 - Title [roosterteeth-123].mkv"])
        self.store.finish(jid, [])
        library = self.client.get("/api/library").json()
        self.assertEqual(library["total_videos"], 1)
        episode = library["shows"][0]["episodes"][0]
        self.assertEqual((library["shows"][0]["show"], episode["title"], episode["recent"]), ("Example", "Title", True))
        check = self.client.post("/api/library/check", json={"urls": ["https://archive.org/details/roosterteeth-123"]}).json()
        self.assertTrue(check["results"][0]["on_disk"])
        self.write_video("Example/Season 02/S02E03 - Title [roosterteeth-123].mkv")
        self.scan_library()
        library = self.client.get("/api/library").json()
        self.assertEqual(library["total_videos"], 1)
        self.assertNotIn("recent", library["shows"][0]["episodes"][0])

    def test_library_reports_numbering_gaps_per_season(self):
        for name in ("S01E01 - A [roosterteeth-1]", "S01E02 - B [roosterteeth-2]", "S01E05 - E [roosterteeth-5]"):
            self.write_video(f"Show/Season 01/{name}.mkv")
        for name in ("S02E03 - C [roosterteeth-23]", "S02E04 - D [roosterteeth-24]", "S02E07 - G [roosterteeth-27]"):
            self.write_video(f"Show/Season 02/{name}.mkv")
        self.write_video("Complete/Season 01/S01E01 - Only [roosterteeth-31].mkv")
        self.scan_library()
        shows = {show["show"]: show for show in self.client.get("/api/library").json()["shows"]}
        self.assertEqual(shows["Show"]["gaps"], [
            {"season": 1, "ranges": [[3, 4]], "count": 2},
            {"season": 2, "ranges": [[1, 2], [5, 6]], "count": 4},
        ])
        self.assertEqual(shows["Complete"]["gaps"], [])

    def test_library_missing_compares_a_show_folder_with_the_catalog(self):
        self.write_video("Red vs. Blue/Season 01/S01E01 - Why Are We Here [roosterteeth-1].mkv")
        self.write_video("Red vs. Blue/Season 01/S01E02 - No ID In Name.mkv")
        self.write_video("Elsewhere/Mirror [youtube-abcdefghijk].mkv")
        self.scan_library()
        self.enqueue(url="https://archive.org/details/roosterteeth-4")
        deleted = self.enqueue(url="https://archive.org/details/roosterteeth-5")
        self.store.finish(deleted, [])

        def doc(number, **fields):
            return {"id": str(number), "title": f"Episode {number}", "platform": "roosterteeth",
                    "ai_id": f"roosterteeth-{number}", "date": number,
                    "rt_metadata": {"attributes": {"season_number": 1, "number": number}}, **fields}
        documents = [doc(1), doc(2, title="No ID In Name"), doc(3), doc(4), doc(5),
                     doc(6, ai_id="", platform=None),
                     doc(7, platform="youtube", ai_id="youtube-abcdefghijk")]
        shows = [{"id": "red-vs-blue", "title": "Red vs. Blue"}]
        with patch.object(app, "get_shows", return_value=shows), \
                patch.object(app, "_catalog_page", side_effect=lambda *args: (list(documents), None)):
            result = self.client.get("/api/library/missing", params={"show": "Red vs. Blue"}).json()
            unmatched = self.client.get("/api/library/missing", params={"show": "Unknown Show"}).json()
        self.assertEqual((result["matched"], result["show_id"], result["catalog_total"]), (True, "red-vs-blue", 7))
        self.assertEqual(result["counts"], {"present": 3, "missing": 2, "queued": 1, "unavailable": 1})
        statuses = {episode["title"]: (episode["status"], episode["downloaded_before"]) for episode in result["episodes"]}
        self.assertEqual(statuses, {"Episode 3": ("missing", False), "Episode 4": ("queued", False),
                                    "Episode 5": ("missing", True), "Episode 6": ("unavailable", False)})
        self.assertEqual(unmatched, {"show": "Unknown Show", "matched": False, "candidates": []})
        shows = [{"id": "blood-gulch", "title": "Red vs. Blue: Blood Gulch Chronicles", "rt_episode_count": 101},
                 {"id": "other", "title": "Something Else"}]
        with patch.object(app, "get_shows", return_value=shows), \
                patch.object(app, "_catalog_page", side_effect=lambda *args: (list(documents), None)):
            suggested = self.client.get("/api/library/missing", params={"show": "Red vs. Blue"}).json()
            chosen = self.client.get("/api/library/missing", params={"show": "Red vs. Blue", "show_id": "blood-gulch"}).json()
        self.assertEqual(suggested["candidates"], [{"id": "blood-gulch", "title": "Red vs. Blue: Blood Gulch Chronicles", "episode_count": 101}])
        self.assertEqual((chosen["matched"], chosen["counts"]["missing"]), (True, 2))

    def queue_show(self, show, numbers, season=1):
        ids = []
        for number in numbers:
            ids.append(self.enqueue(url=f"https://archive.org/details/roosterteeth-{show[:3]}{season}{number}",
                                    show=show, season=season, episode=number, title=f"Episode {number}"))
        return ids

    def test_transfer_list_filters_by_show_season_and_earlier_downloads(self):
        self.manager.pause()
        first = self.queue_show("Red vs. Blue", [1, 2, 3])
        self.queue_show("Red vs. Blue", [1], season=2)
        self.queue_show("Other Show", [1])
        destination = destination_id(app.current_target())
        self.store.record_existing(destination, ["ia:roosterteeth-Red11", "ia:roosterteeth-Red13"])

        page = self.client.get("/api/jobs", params={"show": "Red vs. Blue", "season": 1, "sort": "queue"}).json()
        self.assertEqual(page["total"], 3)
        self.assertEqual({job["id"]: job["downloaded_before"] for job in page["jobs"]},
                         {first[0]: True, first[1]: False, first[2]: True})
        have = self.client.get("/api/jobs", params={"show": "Red vs. Blue", "have": "true"}).json()
        self.assertEqual({job["id"] for job in have["jobs"]}, {first[0], first[2]})
        ids = self.client.get("/api/jobs/ids", params={"show": "Red vs. Blue", "status": "waiting"}).json()["ids"]
        self.assertEqual(len(ids), 4)

        facets = self.client.get("/api/jobs/facets", params={"show": "Red vs. Blue"}).json()
        self.assertEqual(facets["shows"], [{"show": "Other Show", "count": 1, "waiting": 1},
                                           {"show": "Red vs. Blue", "count": 4, "waiting": 4}])
        self.assertEqual(facets["seasons"], [{"season": 1, "count": 3}, {"season": 2, "count": 1}])
        self.assertEqual(facets["counts"], {"have": 2, "waiting": 4, "error": 0})

    def test_bulk_actions_apply_to_many_jobs_and_skip_the_rest(self):
        self.manager.pause()
        jobs = self.queue_show("Show", [1, 2, 3, 4])
        bulk = lambda action, ids: self.client.post("/api/jobs/bulk", json={"action": action, "ids": ids}).json()

        self.assertEqual(bulk("top", [jobs[3], jobs[2]]), {"done": 2, "skipped": 0})
        order = [job["id"] for job in self.client.get("/api/jobs", params={"sort": "queue"}).json()["jobs"]]
        self.assertEqual(order, [jobs[2], jobs[3], jobs[0], jobs[1]])

        self.assertEqual(bulk("pause", jobs[:2]), {"done": 2, "skipped": 0})
        self.assertEqual(bulk("resume", jobs), {"done": 2, "skipped": 2})
        self.assertEqual(bulk("cancel", jobs[:3] + ["missing"]), {"done": 3, "skipped": 1})
        self.assertEqual([self.store.get(job_id)["status"] for job_id in jobs],
                         ["cancelled", "cancelled", "cancelled", "queued"])
        self.assertEqual(bulk("remove", jobs), {"done": 3, "skipped": 1})
        self.assertEqual([job["id"] for job in self.store.jobs()], [jobs[3]])
        self.assertEqual(self.client.post("/api/jobs/bulk", json={"action": "explode", "ids": jobs}).status_code, 400)

    def test_discord_webhook_receives_embeds_alongside_ntfy(self):
        webhook = "https://discord.com/api/webhooks/123/secret-token"
        self.config.update(ntfy_url="https://ntfy.example.com/test", discord_webhook_url=webhook)
        with patch("downloads.requests.post", return_value=Mock(status_code=204)) as post:
            self.assertTrue(self.manager.notify("Download failed", "Episode @everyone\nboom", "failure"))
        self.assertEqual(post.call_count, 2)
        discord = next(call for call in post.call_args_list if call.args[0] == webhook)
        embed = discord.kwargs["json"]["embeds"][0]
        self.assertIn("Download failed", embed["title"])
        self.assertEqual(embed["description"], "Episode @everyone\nboom")
        self.assertEqual(embed["color"], 0xD72B32)
        self.assertEqual(discord.kwargs["json"]["allowed_mentions"], {"parse": []})

        import requests
        def flaky(url, **kwargs):
            if url == webhook:
                raise requests.ConnectionError("discord down")
            return Mock(status_code=200)
        with patch("downloads.requests.post", side_effect=flaky) as post:
            self.assertFalse(self.manager.notify("Batch finished", "Message"))
        self.assertEqual(post.call_count, 2)
        self.assertIn("Discord: discord down", self.manager.last_notification_error)
        self.assertNotIn("ntfy", self.manager.last_notification_error)

        self.config.update(ntfy_url="")
        limited = Mock(status_code=429)
        limited.json.return_value = {"retry_after": 0}
        with patch("downloads.requests.post", side_effect=[limited, Mock(status_code=204)]) as post:
            self.assertTrue(self.manager.notify("Batch finished", "Message"))
        self.assertEqual(post.call_count, 2)

    def test_discord_webhook_setting_is_validated_hidden_and_clearable(self):
        webhook = "https://discord.com/api/webhooks/123/secret-token"
        for bad in ("http://discord.com/api/webhooks/1/x", "https://example.com/api/webhooks/1/x",
                    "https://discord.com/channels/1/2"):
            self.assertEqual(self.client.post("/api/config", json={"discord_webhook_url": bad}).status_code, 400)
        result = self.client.post("/api/config", json={"discord_webhook_url": " " + webhook + " "})
        self.assertEqual(result.status_code, 200)
        self.assertTrue(result.json()["discord_webhook_set"])
        self.assertNotIn("secret-token", result.text)
        self.assertNotIn("secret-token", self.client.get("/api/config").text)
        self.assertEqual(self.config["discord_webhook_url"], webhook)
        with patch("downloads.requests.post", return_value=Mock(status_code=204)) as post:
            self.assertEqual(self.client.post("/api/notifications/test").status_code, 200)
        self.assertEqual(post.call_args.args[0], webhook)
        self.assertFalse(self.client.post("/api/config", json={"discord_webhook_url": ""}).json()["discord_webhook_set"])
        self.assertEqual(self.client.post("/api/notifications/test").status_code, 400)

    def test_transfer_list_sorts_by_progress_time_left_and_speed(self):
        ids = {name: self.enqueue(url=f"https://archive.org/details/roosterteeth-{name}", title=name)
               for name in ("slow", "fast", "queued", "done")}
        self.store.update(ids["slow"], status="running", percent=20, eta_seconds=900, speed_bps=1000, total_bytes=5000)
        self.store.update(ids["fast"], status="running", percent=70, eta_seconds=30, speed_bps=9000, total_bytes=900)
        self.store.update(ids["queued"], eta_seconds=1, speed_bps=99999)
        self.store.update(ids["done"], status="done", percent=0)
        order = lambda sort: [job["title"] for job in self.client.get(f"/api/jobs?sort={sort}").json()["jobs"]]
        self.assertEqual(order("progress_desc"), ["done", "fast", "slow", "queued"])
        self.assertEqual(order("progress_asc")[0], "queued")
        self.assertEqual(order("eta")[:2], ["fast", "slow"])
        self.assertEqual(order("speed")[:2], ["fast", "slow"])
        self.assertEqual(order("size")[:2], ["slow", "fast"])
        self.assertEqual(order("title"), ["done", "fast", "queued", "slow"])
        self.assertEqual(order("status")[:2], ["fast", "slow"])
        self.assertEqual(order("oldest"), ["slow", "fast", "queued", "done"])
        self.assertEqual(self.client.get("/api/jobs").json()["transfer_rate"], 10000)
        page, total = self.store.job_page(q="fast", sort="eta", limit=1)
        self.assertEqual((page[0]["title"], total), ("fast", 1))
        self.assertEqual(self.client.get("/api/jobs?sort=id;DROP TABLE jobs").status_code, 400)
        self.assertEqual(self.client.get("/downloads").status_code, 200)

    def test_pages_link_content_versioned_assets_and_revalidate(self):
        for page, scripts in (("/", ("common.js", "app.js")), ("/downloads", ("common.js", "downloads.js"))):
            response = self.client.get(page)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-cache")
            for name in (*scripts, "style.css"):
                digest = app.hashlib.sha256((app.APP_DIR / "static" / name).read_bytes()).hexdigest()[:12]
                self.assertIn(f'"/static/{name}?v={digest}"', response.text)
            self.assertNotIn('.js"', response.text)
        self.assertEqual(self.client.get("/static/app.js?v=anything").status_code, 200)

    def queue_titles(self):
        return [job["title"] for job in self.client.get("/api/jobs?sort=queue").json()["jobs"]
                if job["queue_position"]]

    def test_queue_position_controls_which_job_downloads_next(self):
        ids = {name: self.enqueue(url=f"https://archive.org/details/roosterteeth-{name}", title=name)
               for name in ("a", "b", "c", "d")}
        self.assertEqual(self.queue_titles(), ["a", "b", "c", "d"])
        jobs = {job["title"]: job for job in self.client.get("/api/jobs").json()["jobs"]}
        self.assertEqual([jobs[name]["queue_position"] for name in "abcd"], [1, 2, 3, 4])

        self.assertEqual(self.client.post(f"/api/jobs/{ids['d']}/move", json={"position": 1}).json(), {"position": 1})
        self.assertEqual(self.queue_titles(), ["d", "a", "b", "c"])
        self.assertEqual(self.client.post(f"/api/jobs/{ids['d']}/move", json={"position": 3}).json(), {"position": 3})
        self.assertEqual(self.queue_titles(), ["a", "b", "d", "c"])
        self.assertEqual(self.client.post(f"/api/jobs/{ids['a']}/move", json={"position": 99}).json(), {"position": 4})
        self.assertEqual(self.queue_titles(), ["b", "d", "c", "a"])
        self.assertEqual(self.client.post(f"/api/jobs/{ids['a']}/move", json={"position": 0}).status_code, 422)

        # Workers take the job at position 1 first.
        claimed = self.store.claim(1)
        self.assertEqual(claimed["title"], "b")
        listed = self.client.get("/api/jobs?sort=queue").json()["jobs"]
        # The waiting line comes first from #1; the running job follows it.
        self.assertEqual([(job["title"], job["queue_position"]) for job in listed],
                         [("d", 1), ("c", 2), ("a", 3), ("b", None)])
        self.assertEqual(self.queue_titles(), ["d", "c", "a"])
        self.assertEqual(self.client.post(f"/api/jobs/{ids['b']}/move", json={"position": 1}).status_code, 400)
        self.assertEqual(self.client.post("/api/jobs/unknown/move", json={"position": 1}).status_code, 404)

        # New downloads join the back; a moved job keeps its place through updates.
        self.enqueue(url="https://archive.org/details/roosterteeth-e", title="e")
        self.store.update(ids["a"], percent=5, error="Recovered after restart")
        self.assertEqual(self.queue_titles(), ["d", "c", "a", "e"])
        self.assertEqual(self.store.claim(2)["title"], "d")

    def test_retried_job_goes_to_the_back_of_the_queue(self):
        first = self.enqueue(url="https://archive.org/details/roosterteeth-1", title="first")
        self.enqueue(url="https://archive.org/details/roosterteeth-2", title="second")
        self.store.update(first, status="error", error="boom")
        self.assertEqual(self.client.post(f"/api/jobs/{first}/retry").status_code, 200)
        self.assertEqual(self.queue_titles(), ["second", "first"])
        self.client.post(f"/api/jobs/{first}/move", json={"position": 1})
        self.assertEqual(self.store.claim(1)["title"], "first")

    def test_pause_resume_and_restart_keep_queue_order(self):
        ids = {name: self.enqueue(url=f"https://archive.org/details/roosterteeth-{name}", title=name)
               for name in ("a", "b", "c", "d", "e")}
        self.assertEqual([self.store.claim(2)["title"] for _ in range(2)], ["a", "b"])
        self.client.post(f"/api/jobs/{ids['e']}/move", json={"position": 1})
        self.assertEqual(self.queue_titles(), ["e", "c", "d"])

        # Pausing interrupts the running downloads; they stay ahead of the order you set.
        for name in ("b", "a"):
            self.store.transition(ids[name], ("running", "uploading"), "paused", error="Paused")
        self.assertEqual(self.queue_titles()[2:], ["e", "c", "d"])
        self.assertEqual(set(self.queue_titles()[:2]), {"a", "b"})
        self.manager.resume()
        resumed = {self.store.claim(2)["title"] for _ in range(2)}
        self.assertEqual(resumed, {"a", "b"})
        self.assertEqual(self.queue_titles(), ["e", "c", "d"])

        # After a restart, interrupted downloads resume first and keep their
        # relative order ("a" was paused last above, so it is ahead of "b").
        self.store.recover()
        self.assertEqual(self.queue_titles(), ["a", "b", "e", "c", "d"])
        self.assertEqual(self.store.claim(1)["title"], "a")

    def test_single_download_pause_and_resume_leave_the_rest_running(self):
        ids = {name: self.enqueue(url=f"https://archive.org/details/roosterteeth-{name}", title=name)
               for name in ("a", "b", "c")}
        running = self.store.claim(3)
        self.assertEqual(running["title"], "a")
        process = Mock()
        process.poll.return_value = None
        self.manager.processes[ids["a"]] = process

        # Pausing a running download stops only its process; others still start.
        self.assertEqual(self.client.post(f"/api/jobs/{ids['a']}/pause").json(), {"paused": True})
        process.terminate.assert_called_once()
        paused = self.store.get(ids["a"])
        self.assertEqual((paused["status"], paused["held"]), ("paused", True))
        with self.assertRaises(Interrupted):
            self.manager.control(ids["a"])
        self.assertEqual(self.client.post(f"/api/jobs/{ids['c']}/pause").status_code, 200)
        self.assertEqual(self.store.claim(3)["title"], "b")
        self.assertIsNone(self.store.claim(3))
        positions = {job["title"]: job["queue_position"] for job in self.client.get("/api/jobs").json()["jobs"]}
        self.assertEqual((positions["a"], positions["b"], positions["c"]), (1, None, 2))

        # Resuming the whole queue leaves individually paused downloads alone.
        self.client.post("/api/queue/pause")
        self.store.transition(ids["b"], ("running",), "paused", error="Paused")
        self.manager.resume()
        self.assertEqual([self.store.get(ids[n])["status"] for n in "abc"], ["paused", "queued", "paused"])

        # Resuming one download puts it back in line with its place kept. Both
        # started downloads stay ahead of "c"; "b" was interrupted last, so it is first.
        self.manager.in_flight.add(ids["a"])
        self.assertEqual(self.client.post(f"/api/jobs/{ids['a']}/resume").status_code, 409)
        self.manager.in_flight.discard(ids["a"])
        result = self.client.post(f"/api/jobs/{ids['a']}/resume").json()
        self.assertEqual(result, {"resumed": True, "queue_paused": False})
        resumed = self.store.get(ids["a"])
        self.assertEqual((resumed["status"], resumed["held"]), ("queued", False))
        self.assertEqual(self.queue_titles(), ["b", "a", "c"])
        self.assertEqual([self.store.claim(3)["title"] for _ in range(2)], ["b", "a"])

        self.assertEqual(self.client.post(f"/api/jobs/{ids['a']}/resume").status_code, 400)
        self.store.update(ids["b"], status="done")
        self.assertEqual(self.client.post(f"/api/jobs/{ids['b']}/pause").status_code, 400)
        self.assertEqual(self.client.post("/api/jobs/unknown/pause").status_code, 404)

    def test_resume_all_restarts_individually_paused_downloads(self):
        ids = {name: self.enqueue(url=f"https://archive.org/details/roosterteeth-{name}", title=name)
               for name in ("a", "b", "c")}
        self.assertEqual(self.store.claim(3)["title"], "a")
        self.manager.in_flight.add(ids["a"])
        self.client.post(f"/api/jobs/{ids['b']}/pause")
        self.client.post(f"/api/jobs/{ids['c']}/pause")

        # The queue itself is running and a worker is busy; "Resume all" still works.
        self.assertEqual(self.client.post("/api/queue/resume", json={"include_held": True}).json(),
                         {"paused": False, "resumed": 2})
        self.assertEqual([self.store.get(ids[n])["status"] for n in "abc"], ["running", "queued", "queued"])
        self.assertFalse(self.store.get(ids["b"])["held"])

        # "Pause all" then "Resume all" refuses while a worker is still stopping.
        self.client.post("/api/queue/pause")
        self.assertEqual(self.client.post("/api/queue/resume", json={"include_held": True}).status_code, 409)
        self.manager.in_flight.discard(ids["a"])
        self.store.transition(ids["a"], ("running",), "paused", error="Paused")
        self.client.post(f"/api/jobs/{ids['b']}/pause")
        self.assertEqual(self.client.post("/api/queue/resume", json={"include_held": True}).json()["resumed"], 2)
        self.assertEqual([self.store.get(ids[n])["status"] for n in "abc"], ["queued"] * 3)
        self.assertEqual(self.client.get("/api/jobs").json()["paused"], False)
        # Without a body the old behaviour stays: held downloads remain paused.
        self.client.post(f"/api/jobs/{ids['c']}/pause")
        self.assertEqual(self.client.post("/api/queue/resume").json()["resumed"], 0)
        self.assertEqual(self.store.get(ids["c"])["status"], "paused")

    def test_worker_limit_is_50_and_idle_slots_do_not_claim(self):
        self.assertEqual(self.client.post("/api/workers", json={"max_workers": 50}).json(), {"max_workers": 50})
        self.assertEqual(self.client.post("/api/workers", json={"max_workers": 80}).json(), {"max_workers": 50})
        self.assertEqual(self.client.post("/api/workers", json={"max_workers": 0}).json(), {"max_workers": 1})
        import downloads
        self.assertEqual(downloads.MAX_WORKERS, 50)

        # A slot at or above the configured count never claims work.
        self.config["max_workers"] = 2
        self.enqueue()
        self.manager.stop_event.clear()
        with patch.object(self.store, "claim", wraps=self.store.claim) as claim:
            def stop_soon(*args, **kwargs):
                self.manager.stop_event.set()
                return True
            with patch.object(self.manager.wake, "wait", side_effect=stop_soon):
                self.manager.worker(slot=2)
            claim.assert_not_called()
            with patch.object(self.manager, "run_job") as run_job, \
                 patch.object(self.manager.wake, "wait", side_effect=stop_soon):
                self.manager.stop_event.clear()
                self.manager.worker(slot=1)
                self.manager.stop_event.clear()
                self.manager.worker(slot=1)
            self.assertTrue(claim.called)
            run_job.assert_called_once()


if __name__ == "__main__":
    unittest.main()
