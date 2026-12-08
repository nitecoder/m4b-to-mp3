"""End-to-end tests using generated M4Bs in temporary book directories."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.helpers import create_book, probe, run_cli, snapshot


AUDIO_TOOLS_AVAILABLE = all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe", "lame"))


@unittest.skipUnless(AUDIO_TOOLS_AVAILABLE, "FFmpeg, FFprobe, and LAME are required")
class ConverterIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.library = Path(self.temporary.name) / "library"
        self.library.mkdir()

    def assert_success(self, *arguments):
        result = run_cli(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def test_single_book_conversion_names_tags_and_overwrite(self):
        source = create_book(self.library, "Book A")
        output = source.parent / source.stem
        first = self.assert_success(source)
        self.assertIn("Encoding: 01 - Opening Credits.mp3", first)
        files = sorted(output.glob("*.mp3"))
        self.assertEqual([file.name for file in files], [
            "01 - Opening Credits.mp3", "02 - Part - One.mp3",
        ])
        for track, file in enumerate(files, 1):
            metadata = probe(file)
            tags = {key.lower(): value for key, value in metadata["format"]["tags"].items()}
            self.assertEqual(tags["title"], ("Opening Credits", "Part / One")[track - 1])
            self.assertEqual(tags["track"], f"{track}/2")
            self.assertEqual(tags["album"], "Fixture Book")
            self.assertEqual(tags["artist"], "Fixture Author")
            self.assertEqual(metadata["streams"][0]["sample_rate"], "22050")
            self.assertEqual(metadata["streams"][0]["channels"], 1)
        before = snapshot(output)
        skipped = self.assert_success(source)
        self.assertIn("Exists, skipping", skipped)
        self.assertEqual(snapshot(output), before)
        replaced = self.assert_success(source, "--overwrite")
        self.assertIn("Encoding: 01 - Opening Credits.mp3", replaced)

    def test_sync_creates_skips_repairs_and_rebuilds_changed_source(self):
        first_source = create_book(self.library, "Book A")
        second_source = create_book(self.library, "Book B", ".mp4b")
        first = self.assert_success("--sync", self.library)
        self.assertIn("Scanned 2 book(s)", first)
        first_output = first_source.parent / first_source.stem
        second_output = second_source.parent / second_source.stem
        self.assertEqual(len(list(first_output.glob("*.mp3"))), 2)
        self.assertEqual(len(list(second_output.glob("*.mp3"))), 2)
        self.assertTrue((first_output / ".m4b_to_mp3_sync.json").is_file())
        before = snapshot(self.library)
        second = self.assert_success("--sync", self.library)
        self.assertEqual(second.count("Up to date"), 2)
        self.assertEqual(
            {key: value for key, value in snapshot(self.library).items() if key.endswith(".mp3")},
            {key: value for key, value in before.items() if key.endswith(".mp3")},
        )

        damaged = first_output / "01 - Opening Credits.mp3"
        damaged.write_bytes(b"broken MP3")
        other_book_before = snapshot(second_output)
        repaired = self.assert_success("--sync", self.library)
        self.assertIn("Repairing 01 - Opening Credits.mp3", repaired)
        self.assertGreater(damaged.stat().st_size, 1000)
        self.assertEqual(snapshot(second_output), other_book_before)

        source_stat = first_source.stat()
        os.utime(first_source, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns + 2_000_000_000))
        changed = self.assert_success("--sync", self.library)
        self.assertEqual(changed.count("source or encoding changed"), 2)

    def test_book_directory_only_and_dry_run_changes_nothing(self):
        first_source = create_book(self.library, "Book A")
        second_source = create_book(self.library, "Book B")
        book_dir = first_source.parent
        before = snapshot(self.library)
        preview = self.assert_success("--sync", book_dir, "--dry-run")
        self.assertIn("Scanned 1 book(s)", preview)
        self.assertIn("Would create output folder", preview)
        self.assertIn("Would create 01 - Opening Credits.mp3", preview)
        self.assertNotIn("Book B/Book B.m4b", preview)
        self.assertEqual(snapshot(self.library), before)
        self.assertFalse((book_dir / first_source.stem).exists())

        self.assert_success("--sync", book_dir)
        self.assertFalse((second_source.parent / second_source.stem).exists())
        preview_library = self.assert_success("--sync", self.library, "--dry-run")
        self.assertIn("Scanned 2 book(s)", preview_library)
        self.assertIn("Keep 01 - Opening Credits.mp3", preview_library)
        self.assertIn("Would create 01 - Opening Credits.mp3", preview_library)

    def test_verify_catches_damage_even_with_unchanged_size_and_mtime(self):
        source = create_book(self.library, "Book A")
        self.assert_success("--sync", source.parent)
        mp3 = source.parent / source.stem / "01 - Opening Credits.mp3"
        original_stat = mp3.stat()
        mp3.write_bytes(b"\0" * original_stat.st_size)
        os.utime(mp3, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        damaged_contents = mp3.read_bytes()
        fast = self.assert_success("--sync", source.parent)
        self.assertIn("Up to date", fast)
        self.assertEqual(mp3.read_bytes(), damaged_contents)
        before_preview = snapshot(self.library)
        preview = self.assert_success("--sync", source.parent, "--verify", "--dry-run")
        self.assertIn("Would repair 01 - Opening Credits.mp3", preview)
        self.assertEqual(snapshot(self.library), before_preview)
        repaired = self.assert_success("--sync", source.parent, "--verify")
        self.assertIn("Repairing 01 - Opening Credits.mp3", repaired)
        self.assertNotEqual(mp3.read_bytes(), damaged_contents)

    def test_wrong_encoding_and_obsolete_tracked_file_are_repaired(self):
        source = create_book(self.library, "Book A")
        self.assert_success("--sync", source.parent)
        output = source.parent / source.stem
        mp3 = output / "01 - Opening Credits.mp3"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(source), "-t", "1.2",
             "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "64k", str(mp3)],
            check=True, capture_output=True, text=True,
        )
        obsolete = output / "00 - Old Chapter.mp3"
        obsolete.write_bytes(b"old generated chapter")
        record_path = output / ".m4b_to_mp3_sync.json"
        record = json.loads(record_path.read_text())
        stat = obsolete.stat()
        record["files"][obsolete.name] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        record_path.write_text(json.dumps(record))
        before = snapshot(self.library)
        preview = self.assert_success("--sync", source.parent, "--dry-run")
        self.assertIn("Would repair 01 - Opening Credits.mp3", preview)
        self.assertIn("Would remove obsolete chapter: 00 - Old Chapter.mp3", preview)
        self.assertEqual(snapshot(self.library), before)
        real = self.assert_success("--sync", source.parent)
        self.assertIn("Repairing 01 - Opening Credits.mp3", real)
        self.assertFalse(obsolete.exists())
        self.assertEqual(probe(mp3)["streams"][0]["channels"], 1)

    def test_failure_in_one_book_does_not_stop_others(self):
        valid = create_book(self.library, "Good")
        bad_dir = self.library / "Bad"
        bad_dir.mkdir()
        (bad_dir / "Bad.m4b").write_bytes(b"not an audiobook")
        result = run_cli("--sync", self.library)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("1 failed", result.stdout)
        self.assertIn("Failed:", result.stderr)
        self.assertTrue((valid.parent / valid.stem / "01 - Opening Credits.mp3").is_file())

    def test_single_file_dry_run_and_custom_output(self):
        source = create_book(self.library, "Book A")
        output = self.library / "custom destination"
        before = snapshot(self.library)
        preview = self.assert_success(source, "-o", output, "--dry-run")
        self.assertIn("Would create output folder", preview)
        self.assertIn("Would create: 01 - Opening Credits.mp3", preview)
        self.assertEqual(snapshot(self.library), before)
        self.assertFalse(output.exists())
        self.assert_success(source, "-o", output)
        before_replace = snapshot(self.library)
        replace_preview = self.assert_success(source, "-o", output, "--overwrite", "--dry-run")
        self.assertIn("Would replace: 01 - Opening Credits.mp3", replace_preview)
        self.assertEqual(snapshot(self.library), before_replace)

    def test_failed_encoder_preserves_existing_mp3_and_cleans_temporary_files(self):
        source = create_book(self.library, "Book A")
        self.assert_success(source)
        output = source.parent / source.stem
        before = snapshot(output)
        fake_bin = Path(self.temporary.name) / "fake-bin"
        fake_bin.mkdir()
        fake_lame = fake_bin / "lame"
        fake_lame.write_text("#!/bin/sh\nexit 7\n")
        fake_lame.chmod(0o755)
        environment = {**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"]}
        failed = run_cli(source, "--overwrite", env=environment)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Conversion failed", failed.stderr)
        self.assertEqual(snapshot(output), before)
        self.assertEqual(list(output.glob(".m4b_to_mp3-*")), [])


if __name__ == "__main__":
    unittest.main()
