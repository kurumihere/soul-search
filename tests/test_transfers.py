import asyncio
import tempfile
import threading
import unittest
from io import BytesIO
from pathlib import Path, PureWindowsPath
from unittest.mock import AsyncMock, Mock, patch
from zipfile import ZipFile

import requests

from soul_search import bot
from soul_search.messages import language
from soul_search.messages import translate as tr
from soul_search.soulseek import Candidate, Soulseek


class TransferTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.enterContext(patch.object(bot, "ROOT", self.root))
        locale_token = language.set("en")
        self.addCleanup(language.reset, locale_token)

        self.app = bot.Bot.__new__(bot.Bot)
        self.app.transfers = {}
        self.app.contact = "test@example.com"
        self.app.upload_limit = 1024
        self.app.mtproto_lock = threading.Lock()
        self.app.soulseek = Soulseek("http://unused")
        self.app.soulseek.selection = Mock(side_effect=lambda item, *_: [item.file])
        self.app.soulseek.json = Mock()
        self.app.send = Mock()
        self.update = Mock()
        self.remove_progress = Mock()
        self.app.download_progress = Mock(return_value=(self.update, self.remove_progress))
        self.app.deliver = AsyncMock(side_effect=self.record_upload)
        self.uploaded = []
        self.candidates = [
            Candidate(
                {"username": username},
                PureWindowsPath("Music/Artist - Track.mp3"),
                {"filename": r"Music\Artist - Track.mp3", "size": 4},
            )
            for username in ("first", "backup")
        ]

    async def record_upload(self, chat_id, output, *_):
        self.uploaded.append((chat_id, output.read_bytes()))

    def assert_cleaned_up(self):
        self.assertEqual(self.app.transfers, {})
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_peer_falls_back_and_uploads_backup(self):
        def slskd(method, route, **kwargs):
            if method == "POST":
                payload = kwargs["json"]
                if payload["username"] == "backup":
                    destination = self.root / payload["options"]["destination"]
                    destination.mkdir()
                    (destination / "track.mp3").write_bytes(b"song")
                return {"batch": {"transfers": []}}
            self.assertEqual(method, "GET")
            if self.app.soulseek.selection.call_count == 1:
                return {"transfers": [{"id": "first-transfer", "state": "Failed", "endedAt": "end"}]}
            return {
                "transfers": [
                    {"id": "backup-transfer", "state": "Succeeded", "endedAt": "end", "bytesTransferred": 4}
                ]
            }

        self.app.soulseek.json.side_effect = slskd
        with self.assertLogs("soul-search", "INFO") as logs:
            self.app.job(1, self.app.download, self.candidates, False)

        attempts = [
            call.kwargs["json"]["username"]
            for call in self.app.soulseek.json.call_args_list
            if call.args[0] == "POST"
        ]
        self.assertEqual(attempts, ["first", "backup"])
        self.assertIn("Peer attempt 1 failed during download from peer: ValueError", logs.output[0])
        self.remove_progress.assert_any_call(tr("trying_source"))
        self.remove_progress.assert_called_with(tr("sent"))
        self.app.deliver.assert_awaited_once()
        self.assertEqual(self.uploaded, [(1, b"song")])
        self.app.send.assert_not_called()
        self.assert_cleaned_up()

    def test_cancel_stops_active_transfer_without_trying_backup(self):
        def slskd(method, route, **kwargs):
            if method == "POST":
                return {"batch": {"transfers": []}}
            if method == "GET":
                key = self.app.transfers[1].key
                self.assertEqual(self.app.cancel_transfer(1, key), tr("cancelling"))
                return {"transfers": [{"id": "active", "state": "InProgress", "bytesTransferred": 1}]}
            self.assertEqual(method, "DELETE")
            return None

        self.app.soulseek.json.side_effect = slskd
        self.app.job(1, self.app.download, self.candidates, False)

        calls = self.app.soulseek.json.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["POST", "GET", "DELETE"])
        self.assertEqual(calls[-1].args[1], "/transfers/downloads/first/active")
        self.app.soulseek.selection.assert_called_once_with(self.candidates[0], False, "all")
        self.update.assert_called_with(tr("cancelled"), final=True)
        self.app.deliver.assert_not_awaited()
        self.app.send.assert_not_called()
        self.assert_cleaned_up()

    def test_upload_error_logs_stage_and_status_without_request_url(self):
        def slskd(method, route, **kwargs):
            if method == "POST":
                destination = self.root / kwargs["json"]["options"]["destination"]
                destination.mkdir()
                (destination / "track.mp3").write_bytes(b"song")
                return {"batch": {"transfers": []}}
            return {
                "transfers": [
                    {"id": "transfer", "state": "Succeeded", "endedAt": "end", "bytesTransferred": 4}
                ]
            }

        self.app.soulseek.json.side_effect = slskd
        response = requests.Response()
        response.status_code = 403
        self.app.deliver.side_effect = requests.HTTPError(
            "https://example.invalid/bot-secret-token/sendAudio", response=response
        )

        with self.assertLogs("soul-search", "ERROR") as logs:
            self.app.job(1, self.app.download, self.candidates, False)

        self.assertIn("Job download failed during upload to Telegram: HTTPError (HTTP 403)", logs.output[0])
        self.assertNotIn("bot-secret-token", "\n".join(logs.output))
        self.update.assert_called_with(tr("upload_failed"), final=True)
        self.app.send.assert_called_once_with(1, tr("job_failed"))
        self.assert_cleaned_up()

    def test_fifth_peer_is_untried_after_four_failures(self):
        item = self.candidates[0]
        candidates = [Candidate({"username": str(i)}, item.path, item.file) for i in range(5)]
        self.app.soulseek.selection.side_effect = ValueError("unavailable")
        self.app.download(1, candidates, False)
        self.assertEqual(self.app.soulseek.selection.call_count, 4)
        self.app.send.assert_called_once_with(1, tr("download_failed"))
        self.assert_cleaned_up()

    @patch("soul_search.bot.artwork")
    def test_best_album_archives_one_format_and_cover(self, artwork):
        files = [
            {"filename": f"Album/{name}", "size": 1}
            for name in ("01.flac", "02.flac", "01.mp3", "02.mp3", "cover.jpg")
        ]
        item = Candidate({"username": "peer"}, PureWindowsPath(files[0]["filename"]), files[0])
        client = self.app.soulseek
        del client.selection
        client.directory = Mock(return_value=files)

        def download(source, selected, job, **kwargs):
            job.mkdir()
            for file in selected:
                (job / Path(file["filename"]).name).write_bytes(b"x")
            return list(job.iterdir())

        client.download = download
        self.app.download(1, [item], True)
        with ZipFile(BytesIO(self.uploaded[0][1])) as archive:
            self.assertEqual(archive.namelist(), ["01.flac", "02.flac", "cover.jpg"])
        self.assert_cleaned_up()


class UploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_during_upload_disconnects_without_publishing(self):
        app = bot.Bot.__new__(bot.Bot)
        app.token = "local"
        client = AsyncMock()
        app.mtproto_client = Mock(return_value=client)
        control = bot.TransferControl()
        stopped = asyncio.Event()

        async def stalled(*args, **kwargs):
            control.cancel()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        client.upload_file.side_effect = stalled
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fixture.zip"
            path.write_bytes(b"fixture")
            with self.assertRaises(bot.TransferCancelled):
                await asyncio.wait_for(app.deliver(1, path, Mock(), control), 3)
        self.assertTrue(stopped.is_set())
        client.send_file.assert_not_called()
        client.disconnect.assert_awaited_once()
