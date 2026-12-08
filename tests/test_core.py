"""Unit tests for naming, encoding policy, publication, and validation."""

import copy
import errno
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import m4b_to_mp3 as converter


PROBE_FIXTURE = Path(__file__).parent / "data" / "mp3_probe.json"


class NamingTests(unittest.TestCase):
    def test_safe_filename_preserves_readable_title(self):
        self.assertEqual(converter.safe_filename("Part / One"), "Part-One")
        self.assertEqual(converter.safe_filename("A\u0301"), "A")
        self.assertEqual(converter.safe_filename("Vendée / Imânus"), "Vendee-Imanus")
        self.assertEqual(converter.safe_filename("Straße / Æsir"), "Strasse-AEsir")
        self.assertEqual(converter.safe_filename("..."), "Untitled")
        self.assertLessEqual(len(converter.safe_filename("x" * 300)), 180)

    def test_filename_rejects_punctuation_controls_and_invalid_unicode(self):
        self.assertEqual(converter.safe_filename("What?"), "What")
        self.assertEqual(converter.safe_filename("What's * next?"), "What-s-next")
        self.assertEqual(converter.safe_filename("A\u202eB\u200bC\ud800"), "A-B-C")
        self.assertEqual(converter.safe_filename("😀???"), "Untitled")
        self.assertEqual(converter.safe_filename("Ｆｕｌｌｗｉｄｔｈ？"), "Fullwidth")
        long_name = converter.safe_filename("漢字" * 100)
        self.assertEqual(long_name, "Untitled")
        self.assertLessEqual(len(long_name.encode("utf-8")), converter.MAX_CHAPTER_STEM_BYTES)
        self.assertTrue(all(char.isascii() and (char.isalnum() or char in "-_")
                            for char in long_name))
        self.assertNotIn(" ", converter.safe_filename("Many words here"))

    def test_ascii_filename_keeps_accented_title_metadata(self):
        plan = converter.chapter_plan([
            {"start_time": "0", "end_time": "1", "tags": {"title": "Vendée"}},
            {"start_time": "1", "end_time": "2", "tags": {"title": "Imânus"}},
        ])
        self.assertEqual([item["filename"] for item in plan],
                         ["01-Vendee.mp3", "02-Imanus.mp3"])
        self.assertEqual([item["title"] for item in plan], ["Vendée", "Imânus"])

    def test_other_metadata_is_cleaned_and_capped(self):
        self.assertEqual(converter.clean_tag("A\x00\u202e B\ud800?\nC"), "A B ? C")
        self.assertLessEqual(len(converter.clean_tag("漢" * 500).encode("utf-8")),
                             converter.MAX_TAG_BYTES)
        plan = converter.chapter_plan([
            {"start_time": "0", "end_time": "1", "tags": {"title": "What?"}},
            {"start_time": "1", "end_time": "2", "tags": {"title": "What"}},
        ])
        self.assertEqual([item["filename"] for item in plan],
                         ["01-What.mp3", "02-What.mp3"])

    def test_chapter_title_is_preserved_or_repaired(self):
        original = "  What?  Next!  "
        plan = converter.chapter_plan([
            {"start_time": "0", "end_time": "1", "tags": {"title": original}},
            {"start_time": "1", "end_time": "2", "tags": {"title": "Bad\x00Title"}},
            {"start_time": "2", "end_time": "3", "tags": {"title": "\ud800"}},
            {"start_time": "3", "end_time": "4", "tags": {"title": "X" * (converter.MAX_CHAPTER_TAG_BYTES + 1)}},
            {"start_time": "4", "end_time": "5", "tags": {"title": "A\u202eB"}},
            {"start_time": "5", "end_time": "6", "tags": {"title": "A\nB"}},
            {"start_time": "6", "end_time": "7", "tags": {"title": "A\u2028B"}},
        ])
        self.assertEqual(plan[0]["title"], original)
        self.assertEqual(plan[0]["filename"], "01-What-Next.mp3")
        self.assertNotIn("title_cleaned", plan[0])
        self.assertEqual([item["title"] for item in plan[1:3]],
                         ["Bad Title", "Chapter 3"])
        self.assertEqual(len(plan[3]["title"].encode("utf-8")), converter.MAX_CHAPTER_TAG_BYTES)
        self.assertEqual([item["title"] for item in plan[4:]], ["A B"] * 3)
        self.assertTrue(all(item.get("title_cleaned") for item in plan[1:]))
        self.assertTrue(all("error" not in item for item in plan))

    def test_chapter_title_preserves_valid_unicode_joiners(self):
        title = "👩\u200d👩\u200d👧 and می\u200cروم"
        self.assertEqual(converter.clean_chapter_title(title, 1), title)

    def test_chapter_plan_uses_titles_and_zero_padded_numbers(self):
        chapters = [
            {"start_time": "0", "end_time": "1", "tags": {"title": "Opening"}},
            {"start_time": "1", "end_time": "2", "tags": {"title": "Part / One"}},
            {"start_time": "2", "end_time": "3", "tags": {}},
        ]
        plan = converter.chapter_plan(chapters)
        self.assertEqual([item["filename"] for item in plan], [
            "01-Opening.mp3", "02-Part-One.mp3", "03-Chapter-3.mp3",
        ])
        many = converter.chapter_plan([
            {"start_time": str(index), "end_time": str(index + 1)}
            for index in range(101)
        ])
        self.assertEqual(many[-1]["filename"], "101-Chapter-101.mp3")

    def test_invalid_chapter_timing_is_rejected_or_skipped(self):
        plan = converter.chapter_plan([
            {"start_time": "0", "end_time": "1"},
            {"start_time": "1", "end_time": "1"},
            {"start_time": "bad", "end_time": "2"},
        ])
        self.assertEqual(len(plan), 3)
        self.assertNotIn("error", plan[0])
        self.assertEqual([item["error"] for item in plan[1:]],
                         ["Invalid chapter timestamps"] * 2)


class EncodingTests(unittest.TestCase):
    @staticmethod
    def settings(codec="aac", profile="LC", bitrate="64000", rate="22050", channels=1):
        metadata = {"streams": [{
            "codec_name": codec, "profile": profile, "bit_rate": bitrate,
            "sample_rate": rate, "channels": channels,
        }]}
        return converter.select_encoding_settings(metadata)

    def test_codec_profiles_choose_expected_policy_bitrate(self):
        cases = [
            ("aac", "LC", "64000", 96),
            ("aac", "HE-AAC", "32000", 64),
            ("mp3", "", "128000", 160),
        ]
        for codec, profile, bitrate, target in cases:
            with self.subTest(codec=codec, profile=profile):
                settings = self.settings(codec, profile, bitrate, "44100", 2)
                self.assertEqual(settings["policy"]["bitrate"], target)
                self.assertEqual(settings["policy"]["mode"], "abr")

    def test_lossless_missing_bitrate_and_audio_layout(self):
        lossless = self.settings("alac", "", "512000", "44100", 2)
        self.assertEqual(lossless["policy"]["mode"], "vbr")
        self.assertEqual(lossless["policy"]["vbr_quality"], 2)
        self.assertIsNone(lossless["policy"]["bitrate"])
        fallback = self.settings(bitrate="N/A")
        self.assertEqual(fallback["policy"]["bitrate"], 96)
        layout = self.settings(rate="44117", channels=6)
        self.assertEqual((layout["policy"]["sample_rate"], layout["policy"]["channels"],
                          layout["policy"]["channel_mode"]), (44100, 2, "joint_stereo"))

    def test_missing_audio_properties_fail_clearly(self):
        with self.assertRaisesRegex(ValueError, "No readable audio"):
            converter.select_encoding_settings({"streams": []})
        with self.assertRaisesRegex(ValueError, "sample rate and channel"):
            self.settings(rate="N/A")


class DiscoveryAndManifestTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_book_directory_takes_priority_and_library_scans_one_level(self):
        first = self.root / "First"
        second = self.root / "Second"
        first.mkdir()
        second.mkdir()
        (first / "book.M4B").write_bytes(b"data")
        (second / "book.mp4b").write_bytes(b"data")
        self.assertEqual(len(converter.discover_sources(self.root)), 2)
        self.assertEqual([item.name for item in converter.discover_sources(first)], ["book.M4B"])
        (self.root / "direct.m4b").write_bytes(b"data")
        self.assertEqual([item.name for item in converter.discover_sources(self.root)],
                         ["direct.m4b"])
        with self.assertRaisesRegex(ValueError, "Sync directory not found"):
            converter.discover_sources(self.root / "missing")

    def test_manifest_round_trip_and_invalid_manifest(self):
        self.assertIsNone(converter.read_manifest(self.root))
        record = {"source": {"name": "book.m4b", "size": 123}, "files": {}}
        converter.write_manifest(self.root, record)
        self.assertEqual(converter.read_manifest(self.root), record)
        self.assertEqual(list(self.root.glob(".m4b_to_mp3_sync-*.tmp")), [])
        (self.root / converter.MANIFEST_NAME).write_text("not json")
        self.assertIsNone(converter.read_manifest(self.root))


class PublishingTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.temporary_mp3 = self.root / "staged.mp3"
        self.destination = self.root / "chapter.mp3"

    def test_normal_publish_does_not_overwrite(self):
        self.temporary_mp3.write_bytes(b"first")
        self.assertTrue(converter.publish_mp3(self.temporary_mp3, self.destination, False))
        self.temporary_mp3.unlink()
        self.temporary_mp3.write_bytes(b"second")
        self.assertFalse(converter.publish_mp3(self.temporary_mp3, self.destination, False))
        self.assertEqual(self.destination.read_bytes(), b"first")
        self.assertTrue(converter.publish_mp3(self.temporary_mp3, self.destination, True))
        self.assertEqual(self.destination.read_bytes(), b"second")

    def test_smb_hard_link_fallback_renames_without_overwriting(self):
        self.temporary_mp3.write_bytes(b"first")
        unsupported = OSError(errno.ENOTSUP, "Operation not supported")
        with patch.object(converter.os, "link", side_effect=unsupported):
            self.assertTrue(converter.publish_mp3(self.temporary_mp3, self.destination, False))
        self.temporary_mp3.write_bytes(b"second")
        with patch.object(converter.os, "link", side_effect=unsupported):
            self.assertFalse(converter.publish_mp3(self.temporary_mp3, self.destination, False))
        self.assertEqual(self.destination.read_bytes(), b"first")

    def test_unexpected_publish_error_is_not_hidden(self):
        self.temporary_mp3.write_bytes(b"data")
        with patch.object(converter.os, "link", side_effect=PermissionError(errno.EACCES, "Denied")):
            with self.assertRaises(PermissionError):
                converter.publish_mp3(self.temporary_mp3, self.destination, False)

    def test_failed_staged_validation_preserves_existing_file(self):
        self.destination.write_bytes(b"existing MP3")
        chapter = {"start": 0, "duration": 1, "index": 1, "title": "Chapter"}
        details = {"settings": EncodingTests.settings(), "total": 1,
                   "album": "Book", "artist": "Author", "year": "", "genre": ""}
        success = subprocess.CompletedProcess(["ffmpeg"], 0, stderr="")
        with patch.object(converter.subprocess, "run", return_value=success), \
             patch.object(converter, "validate_mp3", return_value=(False, "duration mismatch")), \
             self.assertRaisesRegex(converter.ProcessingError, "failed validation"):
            converter.convert_chapter(self.root / "source.m4b", self.destination,
                                      chapter, details, overwrite=True)
        self.assertEqual(self.destination.read_bytes(), b"existing MP3")
        self.assertEqual(list(self.root.glob(".m4b_to_mp3-*")), [])

    def test_missing_staged_file_reports_concise_publication_error(self):
        self.destination.write_bytes(b"existing MP3")
        chapter = {"start": 0, "duration": 1, "index": 1, "title": "Chapter"}
        details = {"settings": EncodingTests.settings(), "total": 1,
                   "album": "Book", "artist": "Author", "year": "", "genre": ""}
        success = subprocess.CompletedProcess(["ffmpeg"], 0, stderr="")
        missing = FileNotFoundError(errno.ENOENT, "No such file or directory", "staged.mp3")
        with patch.object(converter.subprocess, "run", return_value=success), \
             patch.object(converter, "validate_mp3", return_value=(True, "healthy")), \
             patch.object(converter, "publish_mp3", side_effect=missing), \
             self.assertRaises(converter.ProcessingError) as raised:
            converter.convert_chapter(self.root / "source.m4b", self.destination,
                                      chapter, details, overwrite=True)
        self.assertEqual(str(raised.exception),
                         "MP3 publication failed: file or output folder missing")
        self.assertIn("staged.mp3", raised.exception.details)
        self.assertEqual(self.destination.read_bytes(), b"existing MP3")
        self.assertEqual(list(self.root.glob(".m4b_to_mp3-*")), [])

    def test_encoder_arguments_follow_the_recorded_policy(self):
        chapter = {"start": 0, "duration": 1, "index": 1, "title": "Chapter"}
        settings = EncodingTests.settings()
        policy = dict(settings["policy"], bitrate=64, sample_rate=16000)
        settings["policy"] = policy
        details = {"settings": settings, "total": 1, "album": "Book", "artist": "Author",
                   "year": "", "genre": ""}
        success = subprocess.CompletedProcess(["ffmpeg"], 0, stderr="")
        stages = []
        with patch.object(converter.subprocess, "run", return_value=success) as runner, \
             patch.object(converter, "validate_mp3", return_value=(True, "healthy")), \
             patch.object(converter, "publish_mp3", return_value=True):
            converter.convert_chapter(self.root / "source.m4b", self.destination,
                                      chapter, details, stage=stages.append)
        command = runner.call_args.args[0]
        self.assertEqual(command[command.index("-b:a") + 1], "64k")
        self.assertEqual(command[command.index("-ar") + 1], "16000")
        self.assertEqual(command[command.index("-ac") + 1], "1")
        self.assertIn(f"ENCODING_POLICY={converter.policy_json(policy)}", command)
        self.assertEqual(stages, ["Encoding", "Validating", "Publishing"])


class Mp3ValidationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "01 - Opening Credits.mp3"
        self.path.write_bytes(b"mock MP3; subprocess is mocked")
        self.probe = json.loads(PROBE_FIXTURE.read_text())
        self.chapter = {"title": "Opening Credits", "index": 1, "duration": 1.2}
        self.details = {
            "total": 2, "album": "Fixture Book", "artist": "Fixture Author",
            "settings": EncodingTests.settings(),
        }
        self.probe["format"]["tags"]["ENCODING_POLICY"] = converter.policy_json(
            self.details["settings"]["policy"])

    def validate(self, data=None, decode_status=0):
        data = self.probe if data is None else data

        def fake_run(command, **_kwargs):
            if command[0] == "ffprobe":
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(data))
            return subprocess.CompletedProcess(command, decode_status, stderr="bad audio frame")

        with patch.object(converter.subprocess, "run", side_effect=fake_run):
            return converter.validate_mp3(self.path, self.chapter, self.details)

    def test_healthy_mp3_and_decode_failure(self):
        self.assertEqual(self.validate(), (True, "healthy"))
        self.assertIn("decode failed", self.validate(decode_status=1)[1])

    def test_wrong_encoding_duration_and_tags_are_detected(self):
        cases = [
            (lambda item: item["streams"][0].update(codec_name="aac"), "codec"),
            (lambda item: item["format"].update(duration="0.1"), "duration"),
            (lambda item: item["format"]["tags"].update(title="Wrong"), "title tag"),
            (lambda item: item["format"]["tags"].update(track="2/2"), "track tag"),
            (lambda item: item["format"]["tags"].pop("ENCODING_POLICY"), "policy tag missing"),
            (lambda item: item["format"]["tags"].update(ENCODING_POLICY="bad"), "policy tag malformed"),
        ]
        for mutate, expected in cases:
            with self.subTest(expected=expected):
                data = copy.deepcopy(self.probe)
                mutate(data)
                valid, reason = self.validate(data)
                self.assertFalse(valid)
                self.assertIn(expected, reason)

    def test_policy_normalization_and_measured_properties(self):
        data = copy.deepcopy(self.probe)
        policy = self.details["settings"]["policy"]
        data["format"]["tags"]["ENCODING_POLICY"] = json.dumps(policy, indent=2)
        data["streams"][0].update(sample_rate="44100", channels=2, bit_rate="16000")
        self.assertEqual(self.validate(data), (True, "healthy"))
        changed = dict(policy, bitrate=64)
        data["format"]["tags"]["ENCODING_POLICY"] = json.dumps(changed)
        self.assertEqual(self.validate(data), (False, "encoding policy differs"))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            converter.normalize_policy('{"schema":1,"schema":1}')

    def test_missing_and_unreadable_files_are_unhealthy(self):
        self.path.unlink()
        self.assertEqual(converter.validate_mp3(self.path, self.chapter, self.details),
                         (False, "missing or empty"))
        self.path.write_bytes(b"x")
        with patch.object(converter.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "ffprobe")):
            valid, reason = converter.validate_mp3(self.path, self.chapter, self.details)
        self.assertFalse(valid)
        self.assertIn("could not inspect", reason)

    def test_cover_presence_and_readability_are_checked(self):
        with_cover = copy.deepcopy(self.probe)
        with_cover["streams"][0]["codec_type"] = "audio"
        with_cover["streams"].append({"codec_type": "video", "codec_name": "png",
                                      "disposition": {"attached_pic": 1}})
        self.assertEqual(self.validate(with_cover), (False, "unexpected cover art"))
        self.details.update(cover_index=1, cover_chapter_index=1)
        self.assertEqual(self.validate(), (False, "cover art missing"))

        def fake_run(command, **_kwargs):
            if command[0] == "ffprobe":
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(with_cover))
            status = 1 if "0:v:0" in command else 0
            return subprocess.CompletedProcess(command, status, stderr="bad picture")

        diagnostics = []
        with patch.object(converter.subprocess, "run", side_effect=fake_run):
            valid, reason = converter.validate_mp3(self.path, self.chapter, self.details,
                                                   diagnostics=diagnostics)
        self.assertFalse(valid)
        self.assertIn("cover art decode failed", reason)
        self.assertEqual(diagnostics, ["bad picture"])


class ReportingTests(unittest.TestCase):
    def test_live_progress_updates_scheduled_rows_in_place(self):
        stream = io.StringIO()
        progress = converter.LiveProgress(stream, interval=60)
        first = ("Book", 1)
        second = ("Book", 2)
        try:
            with patch.object(converter.shutil, "get_terminal_size",
                              return_value=os.terminal_size((80, 24))):
                progress.queue(first, 1, 2, "01-Chapter.mp3")
                progress.queue(second, 2, 2, "02-Chapter.mp3")
                progress.start(first)
                progress.stage(first, "Encoding")
                with progress.lock:
                    progress.tick += 1
                    progress._draw_locked()
                progress.stage(first, "Validating")
                progress.complete(second, 2, 2, "02-Chapter.mp3", "KEEP")
                progress.complete(first, 1, 2, "01-Chapter.mp3", "CREATE")
        finally:
            progress.close()
        output = stream.getvalue()
        self.assertIn("QUEUED", output)
        self.assertIn("Checking", output)
        self.assertIn("Encoding", output)
        self.assertIn("Validating", output)
        self.assertIn("\x1b[2A\r\x1b[2K", output)
        self.assertIn("01-Chapter.mp3", output)
        self.assertIn("CREATE", output)
        self.assertEqual(output.count("\n"), 2)
        self.assertEqual(progress.jobs, {})

    def test_scrolled_off_chapter_gets_a_duplicate_final_line(self):
        stream = io.StringIO()
        progress = converter.LiveProgress(stream, interval=60)
        try:
            with patch.object(converter.shutil, "get_terminal_size",
                              return_value=os.terminal_size((80, 3))):
                for index in range(1, 4):
                    progress.queue(index, index, 3, f"0{index}-Chapter.mp3")
                before = stream.getvalue()
                progress.stage(1, "Encoding")
                self.assertEqual(stream.getvalue(), before)
                progress.complete(1, 1, 3, "01-Chapter.mp3", "CREATE")
        finally:
            progress.close()
        self.assertEqual(stream.getvalue().count("01-Chapter.mp3"), 2)
        self.assertTrue(stream.getvalue().endswith("CREATE\n"))

    def test_long_final_diagnostic_is_not_clipped(self):
        stream = io.StringIO()
        progress = converter.LiveProgress(stream, interval=60)
        reason = "detail " * 30
        try:
            with patch.object(converter.shutil, "get_terminal_size",
                              return_value=os.terminal_size((60, 10))):
                progress.queue(1, 1, 2, "01-Chapter.mp3")
                progress.queue(2, 2, 2, "02-Chapter.mp3")
                progress.complete(1, 1, 2, "01-Chapter.mp3", "FAILED", reason)
                before = stream.getvalue()
                progress.stage(2, "Encoding")
                self.assertIn("\x1b[", stream.getvalue()[len(before):])
                progress.complete(2, 2, 2, "02-Chapter.mp3", "KEEP")
        finally:
            progress.close()
        self.assertIn(reason.strip(), stream.getvalue().replace("\n", ""))
        self.assertEqual(stream.getvalue().count("01-Chapter.mp3"), 3)

    def test_late_book_lines_are_labeled_only_when_appended(self):
        plain = io.StringIO()
        output = converter.PlainProgress(plain)
        output.book_header(20, "Earlier", 95)
        output.complete(1, 1, 95, "01-First.mp3", "KEEP", book_number=20)
        output.book_header(21, "Current", 10)
        output.complete(2, 2, 95, "02-Late.mp3", "CREATE", book_number=20)
        output.complete(3, 3, 10, "03-Current.mp3", "KEEP", book_number=21)
        lines = plain.getvalue().splitlines()
        self.assertTrue(any("[ 1/95]" in line and "Book 20" not in line for line in lines))
        self.assertTrue(any("[Book 20  2/95]" in line for line in lines))
        self.assertTrue(any("[ 3/10]" in line and "Book 21" not in line for line in lines))

        terminal = io.StringIO()
        progress = converter.LiveProgress(terminal, interval=60)
        try:
            with patch.object(converter.shutil, "get_terminal_size",
                              return_value=os.terminal_size((80, 3))):
                progress.book_header(20, "Earlier", 95)
                progress.queue(1, 1, 95, "01-First.mp3", 20)
                progress.book_header(21, "Current", 10)
                progress.queue(2, 2, 95, "02-Late.mp3", 20)
                progress.complete(1, 1, 95, "01-First.mp3", "KEEP", book_number=20)
        finally:
            progress.close()
        self.assertIn("[Book 20  2/95]", terminal.getvalue())
        self.assertIn("[Book 20  1/95]", terminal.getvalue())

    def test_shared_job_tickets_admit_work_in_schedule_order(self):
        limiter = converter.FixedJobs(1)
        tickets = [limiter.reserve() for _ in range(3)]
        started = []
        threads = [threading.Thread(
            target=lambda index=index: limiter.run(
                lambda: started.append(index), lambda _result: (None, 0),
                threading.Event(), tickets[index]))
            for index in range(3)]
        for thread in reversed(threads):
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(started, [0, 1, 2])
        first = limiter.reserve()
        second = limiter.reserve()
        limiter.cancel(first)
        self.assertEqual(limiter.run(lambda: "ready", lambda _result: (None, 0),
                                     threading.Event(), second), "ready")

    def test_parallel_interrupt_reports_finished_work(self):
        stop = threading.Event()
        second_started = threading.Event()
        reported = {}

        def process(index):
            if index == 0:
                self.assertTrue(second_started.wait(timeout=10))
                raise KeyboardInterrupt
            if index == 1:
                second_started.set()
                self.assertTrue(stop.wait(timeout=10))
            return index

        def report(index, outcome):
            reported[index] = outcome

        with self.assertRaises(KeyboardInterrupt):
            converter.run_chapter_jobs([0, 1, 2], process, report, 2, stop)
        self.assertTrue(stop.is_set())
        self.assertEqual(reported[0].action, "CANCELLED")
        self.assertEqual(reported[1], 1)

    def test_parallel_jobs_take_next_chapter_when_slot_opens(self):
        started = [threading.Event() for _ in range(4)]
        release = [threading.Event() for _ in range(4)]
        result_reported = [threading.Event() for _ in range(4)]
        reported = []
        scheduled = []
        failures = []

        def process(index):
            started[index].set()
            self.assertTrue(release[index].wait(timeout=10))
            return index

        def run():
            try:
                converter.run_chapter_jobs(range(4), process, report,
                                           2, threading.Event(),
                                           scheduled=scheduled.append)
            except BaseException as error:
                failures.append(error)

        def report(_index, result):
            reported.append(result)
            result_reported[result].set()

        runner = threading.Thread(target=run)
        runner.start()
        try:
            self.assertTrue(started[0].wait(timeout=10))
            self.assertTrue(started[1].wait(timeout=10))
            self.assertFalse(started[2].is_set())
            release[1].set()
            self.assertTrue(result_reported[1].wait(timeout=10))
            self.assertFalse(result_reported[0].is_set())
            self.assertTrue(started[2].wait(timeout=10))
            self.assertFalse(started[3].is_set())
            release[0].set()
            self.assertTrue(result_reported[0].wait(timeout=10))
            self.assertTrue(started[3].wait(timeout=10))
        finally:
            for event in release:
                event.set()
            runner.join(timeout=10)
        self.assertFalse(runner.is_alive())
        self.assertFalse(failures)
        self.assertEqual(scheduled, [0, 1, 2, 3])
        self.assertEqual(reported[:2], [1, 0])
        self.assertEqual(sorted(reported), [0, 1, 2, 3])

    def test_auto_capacity_expands_from_next_chapter(self):
        tuner = converter.AdaptiveJobs(4)
        started = [threading.Event() for _ in range(4)]
        release = [threading.Event() for _ in range(4)]
        reported = []
        failures = []

        def process(index):
            started[index].set()
            if index == 0:
                with tuner.condition:
                    tuner.limit = 2
            self.assertTrue(release[index].wait(timeout=10))
            return index

        def run():
            try:
                converter.run_chapters(range(4), {"cover_index": None}, process,
                                       lambda _index, result: reported.append(result),
                                       4, threading.Event(), tuner)
            except BaseException as error:
                failures.append(error)

        runner = threading.Thread(target=run)
        runner.start()
        try:
            self.assertTrue(started[0].wait(timeout=10))
            self.assertFalse(started[1].is_set())
            release[0].set()
            self.assertTrue(started[1].wait(timeout=10))
            self.assertTrue(started[2].wait(timeout=10))
            self.assertFalse(started[3].is_set())
            release[1].set()
            self.assertTrue(started[3].wait(timeout=10))
        finally:
            for event in release:
                event.set()
            runner.join(timeout=10)
        self.assertFalse(runner.is_alive())
        self.assertFalse(failures)
        self.assertEqual(sorted(reported), [0, 1, 2, 3])

    def test_auto_jobs_ramps_then_backs_off_at_saturation(self):
        tuner = converter.AdaptiveJobs(8, min_window_seconds=0, cooldown_seconds=30)

        def window(count, started, interval):
            for index in range(count):
                with tuner.condition:
                    tuner._observe("encode", 1.0, started,
                                   started + interval * (index + 1), tuner.generation)

        window(2, 0, 1.0)       # One job: 1 unit/second.
        self.assertEqual(tuner.limit, 2)
        window(4, 2, 0.4)       # Two jobs improve enough to try four.
        self.assertEqual(tuner.limit, 4)
        window(8, 3.6, 0.5)     # Four jobs lose throughput; return to two.
        self.assertEqual(tuner.limit, 2)
        self.assertEqual(tuner.history, [1, 2, 4, 2])
        window(4, 8, 0.4)       # Cooldown prevents immediate oscillation.
        self.assertEqual(tuner.limit, 2)

    def test_auto_jobs_respects_cap_and_ignores_failed_work(self):
        tuner = converter.AdaptiveJobs(2, min_window_seconds=0)
        with tuner.condition:
            tuner._observe(None, 0, 0, 1, tuner.generation)
            tuner._observe("check", 1, 0, 1, tuner.generation)
            tuner._observe("check", 1, 0, 2, tuner.generation)
        self.assertEqual(tuner.limit, 2)
        with tuner.condition:
            for index in range(4):
                tuner._observe("check", 1, 2, 2.5 + index / 2, tuner.generation)
        self.assertEqual(tuner.limit, 2)
        self.assertEqual(tuner.history, [1, 2])

    def test_auto_jobs_recalibrates_after_work_type_changes(self):
        tuner = converter.AdaptiveJobs(4, min_window_seconds=0)
        with tuner.condition:
            tuner._observe("encode", 1, 0, 1, tuner.generation)
            tuner._observe("encode", 1, 0, 2, tuner.generation)
            self.assertEqual(tuner.limit, 2)
            tuner._observe("check", 1, 2, 3, tuner.generation)
            tuner._observe("check", 1, 2, 4, tuner.generation)
            self.assertEqual(tuner.limit, 2)
            tuner._observe("check", 1, 2, 5, tuner.generation)
        self.assertEqual((tuner.kind, tuner.limit), ("check", 1))
        self.assertEqual(tuner.history, [1, 2, 1])

    def test_error_summary_limits_and_aligns_entries(self):
        stats = converter.RunStats(books=3)
        for index in range(25):
            stats.record_error(f"Book/{index}.mp3", RuntimeError("line one\nline two"))
        output = io.StringIO()
        with redirect_stdout(output):
            converter.print_summary(stats)
        printed = output.getvalue()
        self.assertIn("Errors (showing first 20 of 25):", printed)
        self.assertIn("5 additional error(s) omitted", printed)
        self.assertIn("line one line two", printed)
        self.assertIn("20. line one line two", printed)
        self.assertNotIn("Book/20.mp3", printed)

    def test_diagnostic_paths_are_single_line(self):
        stats = converter.RunStats()
        stats.record_error("Book\n\x1bInjected/01.mp3", RuntimeError("failed"))
        self.assertEqual(stats.errors[0][1], "Book Injected/01.mp3")
        source = Path("Book\nInjected/Book.m4b")
        self.assertEqual(converter.book_label(source), "Book Injected/Book.m4b")

    def test_keyboard_interrupt_prints_summary_and_returns_130(self):
        with patch.object(converter.shutil, "which", return_value="/usr/bin/tool"), \
             patch.object(converter, "sync_library", side_effect=KeyboardInterrupt), \
             patch.object(Path, "is_dir", return_value=True):
            output = io.StringIO()
            with redirect_stdout(output):
                status = converter.main(["--sync", "/some/library"])
        self.assertEqual(status, 130)
        self.assertIn("interrupted", output.getvalue())

class CliAndProbeTests(unittest.TestCase):
    def test_probe_requests_audio_chapters_and_format(self):
        response = {"streams": [{"codec_name": "aac"}], "chapters": [], "format": {}}
        completed = subprocess.CompletedProcess(["ffprobe"], 0, stdout=json.dumps(response))
        with patch.object(converter.subprocess, "run", return_value=completed) as runner:
            self.assertEqual(converter.probe_audiobook(Path("book.m4b")), response)
        command = runner.call_args.args[0]
        self.assertIn("-show_chapters", command)
        self.assertIn("-show_format", command)
        self.assertIn("-show_streams", command)
        self.assertNotIn("-select_streams", command)

    def test_invalid_option_combinations_fail_before_processing(self):
        cases = [
            (["--sync", "book", "-o", "out"], "--output cannot be used"),
            (["--verify", "book.m4b"], "--verify requires --sync"),
            (["--jobs", "0", "book.m4b"], "--jobs must be at least 1"),
            (["--jobs", "many", "book.m4b"], "--jobs must be 'auto'"),
            (["--max-jobs", "0", "book.m4b"], "--max-jobs must be at least 1"),
            (["--jobs", "4", "--max-jobs", "8", "book.m4b"],
             "--max-jobs is only valid with --jobs auto"),
        ]
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                errors = io.StringIO()
                with redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status:
                    converter.main(arguments)
                self.assertEqual(exit_status.exception.code, 2)
                self.assertIn(message, errors.getvalue())

    def test_auto_ceiling_and_fixed_job_options(self):
        encoder = subprocess.CompletedProcess(["ffmpeg"], 0, stdout="Encoder libmp3lame")
        with patch.object(converter.shutil, "which", return_value="/usr/bin/tool"), \
             patch.object(converter.subprocess, "run", return_value=encoder), \
             patch.object(Path, "is_dir", return_value=True), \
             patch.object(converter, "sync_library") as sync, \
             redirect_stdout(io.StringIO()):
            converter.main(["--sync", "/library", "--max-jobs", "3"])
            self.assertEqual(sync.call_args.kwargs["jobs"], 3)
            self.assertIsInstance(sync.call_args.kwargs["limiter"], converter.AdaptiveJobs)
            converter.main(["--sync", "/library", "--jobs", "auto", "--max_jobs", "2"])
            self.assertEqual(sync.call_args.kwargs["jobs"], 2)
            self.assertIsInstance(sync.call_args.kwargs["limiter"], converter.AdaptiveJobs)
            converter.main(["--sync", "/library", "--jobs", "1"])
            self.assertEqual(sync.call_args.kwargs["jobs"], 1)
            self.assertIsNone(sync.call_args.kwargs["limiter"])

    def test_missing_dependency_and_empty_library(self):
        errors = io.StringIO()
        with patch.object(converter.shutil, "which", return_value=None):
            with redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status:
                converter.main(["book.m4b"])
        self.assertEqual(exit_status.exception.code, 2)
        self.assertIn("Missing dependency", errors.getvalue())

        errors = io.StringIO()
        missing_encoder = subprocess.CompletedProcess(["ffmpeg"], 0, stdout="Unknown encoder")
        with patch.object(converter.shutil, "which", return_value="/usr/bin/tool"), \
             patch.object(converter.subprocess, "run", return_value=missing_encoder), \
             redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status:
            converter.main(["--sync", "missing"])
        self.assertEqual(exit_status.exception.code, 2)
        self.assertIn("libmp3lame", errors.getvalue())

        with tempfile.TemporaryDirectory() as folder:
            output = io.StringIO()
            with redirect_stdout(output):
                converter.sync_library(Path(folder), dry_run=True)
            self.assertIn("No M4B/MP4B books found", output.getvalue())


if __name__ == "__main__":
    unittest.main()
