"""Unit tests for naming, encoding policy, publication, and validation."""

import copy
import errno
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import m4b_to_mp3 as converter


PROBE_FIXTURE = Path(__file__).parent / "data" / "mp3_probe.json"


class NamingTests(unittest.TestCase):
    def test_safe_filename_preserves_readable_title(self):
        self.assertEqual(converter.safe_filename("Part / One"), "Part - One")
        self.assertEqual(converter.safe_filename("A\u0301"), "\u00c1")
        self.assertEqual(converter.safe_filename("..."), "Untitled")
        self.assertLessEqual(len(converter.safe_filename("x" * 300)), 180)

    def test_chapter_plan_uses_titles_and_zero_padded_numbers(self):
        chapters = [
            {"start_time": "0", "end_time": "1", "tags": {"title": "Opening"}},
            {"start_time": "1", "end_time": "2", "tags": {"title": "Part / One"}},
            {"start_time": "2", "end_time": "3", "tags": {}},
        ]
        plan = converter.chapter_plan(chapters)
        self.assertEqual([item["filename"] for item in plan], [
            "01 - Opening.mp3", "02 - Part - One.mp3", "03 - Chapter 3.mp3",
        ])
        many = converter.chapter_plan([
            {"start_time": str(index), "end_time": str(index + 1)}
            for index in range(101)
        ])
        self.assertEqual(many[-1]["filename"], "101 - Chapter 101.mp3")

    def test_invalid_chapter_timing_is_rejected_or_skipped(self):
        with patch("builtins.print"):
            plan = converter.chapter_plan([
                {"start_time": "0", "end_time": "1"},
                {"start_time": "1", "end_time": "1"},
            ])
        self.assertEqual(len(plan), 1)
        with self.assertRaisesRegex(ValueError, "invalid timestamps"):
            converter.chapter_plan([{"start_time": "bad", "end_time": "1"}])
        with patch("builtins.print"), self.assertRaisesRegex(ValueError, "No chapters"):
            converter.chapter_plan([{"start_time": "1", "end_time": "1"}])


class EncodingTests(unittest.TestCase):
    @staticmethod
    def settings(codec="aac", profile="LC", bitrate="64000", rate="22050", channels=1):
        metadata = {"streams": [{
            "codec_name": codec, "profile": profile, "bit_rate": bitrate,
            "sample_rate": rate, "channels": channels,
        }]}
        return converter.select_encoding_settings(metadata)

    def test_codec_profiles_choose_expected_lame_quality(self):
        cases = [
            ("aac", "LC", "64000", 96),
            ("aac", "HE-AAC", "32000", 64),
            ("mp3", "", "128000", 160),
        ]
        for codec, profile, bitrate, target in cases:
            with self.subTest(codec=codec, profile=profile):
                settings = self.settings(codec, profile, bitrate, "44100", 2)
                self.assertEqual(settings["target_bitrate"], target)
                self.assertEqual(settings["quality_args"], ["--abr", str(target)])

    def test_lossless_missing_bitrate_and_audio_layout(self):
        lossless = self.settings("alac", "", "512000", "44100", 2)
        self.assertEqual(lossless["quality_args"], ["-V", "2"])
        self.assertIsNone(lossless["target_bitrate"])
        fallback = self.settings(bitrate="N/A")
        self.assertEqual(fallback["target_bitrate"], 96)
        layout = self.settings(rate="44117", channels=6)
        self.assertEqual((layout["sample_rate"], layout["channels"], layout["mode"]),
                         (44100, 2, "j"))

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
            "settings": {"sample_rate": 22050, "channels": 1, "target_bitrate": 80},
        }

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
            (lambda item: item["streams"][0].update(sample_rate="44100"), "sample rate"),
            (lambda item: item["streams"][0].update(channels=2), "channel count"),
            (lambda item: item["streams"][0].update(bit_rate="32000"), "bitrate"),
            (lambda item: item["format"].update(duration="0.1"), "duration"),
            (lambda item: item["format"]["tags"].update(title="Wrong"), "title tag"),
            (lambda item: item["format"]["tags"].update(track="2/2"), "track tag"),
        ]
        for mutate, expected in cases:
            with self.subTest(expected=expected):
                data = copy.deepcopy(self.probe)
                mutate(data)
                valid, reason = self.validate(data)
                self.assertFalse(valid)
                self.assertIn(expected, reason)

    def test_missing_and_unreadable_files_are_unhealthy(self):
        self.path.unlink()
        self.assertEqual(converter.validate_mp3(self.path, self.chapter, self.details),
                         (False, "missing or empty"))
        self.path.write_bytes(b"x")
        with patch.object(converter.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "ffprobe")):
            valid, reason = converter.validate_mp3(self.path, self.chapter, self.details)
        self.assertFalse(valid)
        self.assertIn("could not inspect", reason)


class CliAndProbeTests(unittest.TestCase):
    def test_probe_requests_audio_chapters_and_format(self):
        response = {"streams": [{"codec_name": "aac"}], "chapters": [], "format": {}}
        completed = subprocess.CompletedProcess(["ffprobe"], 0, stdout=json.dumps(response))
        with patch.object(converter.subprocess, "run", return_value=completed) as runner:
            self.assertEqual(converter.probe_audiobook(Path("book.m4b")), response)
        command = runner.call_args.args[0]
        self.assertIn("-show_chapters", command)
        self.assertIn("-show_format", command)
        self.assertIn("a:0", command)

    def test_invalid_option_combinations_fail_before_processing(self):
        cases = [
            (["--sync", "book", "-o", "out"], "--output cannot be used"),
            (["--verify", "book.m4b"], "--verify requires --sync"),
        ]
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                errors = io.StringIO()
                with redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status:
                    converter.main(arguments)
                self.assertEqual(exit_status.exception.code, 2)
                self.assertIn(message, errors.getvalue())

    def test_missing_dependency_and_empty_library(self):
        errors = io.StringIO()
        with patch.object(converter.shutil, "which", return_value=None):
            with redirect_stderr(errors), self.assertRaises(SystemExit) as exit_status:
                converter.main(["book.m4b"])
        self.assertEqual(exit_status.exception.code, 2)
        self.assertIn("Missing dependency", errors.getvalue())

        with tempfile.TemporaryDirectory() as folder:
            output = io.StringIO()
            with redirect_stdout(output):
                converter.sync_library(Path(folder), dry_run=True)
            self.assertIn("No M4B/MP4B books found", output.getvalue())


if __name__ == "__main__":
    unittest.main()
