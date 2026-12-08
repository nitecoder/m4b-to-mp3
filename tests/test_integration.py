"""End-to-end tests using generated M4Bs in temporary book directories."""

import io
import json
import os
import pty
import select
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import m4b_to_mp3 as converter
from tests.helpers import METADATA, create_book, probe, run_cli, snapshot


AUDIO_TOOLS_AVAILABLE = all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe"))


@unittest.skipUnless(AUDIO_TOOLS_AVAILABLE, "FFmpeg and FFprobe are required")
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
        self.assertNotIn("\x1b[", first)
        self.assertIn("01-Opening-Credits.mp3", first)
        self.assertIn("CREATE", first)
        files = sorted(output.glob("*.mp3"))
        self.assertEqual([file.name for file in files], [
            "01-Opening-Credits.mp3", "02-Part-One.mp3",
        ])
        for track, file in enumerate(files, 1):
            metadata = probe(file)
            tags = {key.lower(): value for key, value in metadata["format"]["tags"].items()}
            self.assertEqual(tags["title"], ("Opening Credits", "Part / One")[track - 1])
            self.assertEqual(tags["track"], f"{track}/2")
            self.assertEqual(tags["album"], "Fixture Book")
            self.assertEqual(tags["artist"], "Fixture Author")
            self.assertEqual(json.loads(tags["encoding_policy"])["schema"], 1)
            self.assertIn(b"TXXX", file.read_bytes()[:4096])
            self.assertIn(b"ENCODING_POLICY", file.read_bytes()[:4096])
            self.assertEqual(metadata["streams"][0]["sample_rate"], "22050")
            self.assertEqual(metadata["streams"][0]["channels"], 1)
        before = snapshot(output)
        skipped = self.assert_success(source)
        self.assertIn("KEEP", skipped)
        self.assertEqual(snapshot(output), before)
        replaced = self.assert_success(source, "--overwrite")
        self.assertIn("RE-ENCODE", replaced)

    def test_terminal_shows_live_job_stages_and_clean_summary(self):
        source = create_book(self.library, "Terminal")
        master, slave = pty.openpty()
        try:
            process = subprocess.Popen(
                ["python3", str(Path(converter.__file__)), str(source), "--jobs=2"],
                stdin=subprocess.DEVNULL, stdout=slave, stderr=slave,
                env={**os.environ, "TERM": "xterm"},
            )
            os.close(slave)
            slave = None
            chunks = []
            deadline = time.monotonic() + 15
            while True:
                if time.monotonic() > deadline:
                    process.kill()
                    process.wait()
                    self.fail("Converter did not finish while terminal output was being read")
                if not select.select([master], [], [], 0.2)[0]:
                    if process.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            result = process.wait(timeout=1)
            output = b"".join(chunks).decode("utf-8", errors="replace")
        finally:
            if slave is not None:
                os.close(slave)
            os.close(master)
        self.assertEqual(result, 0, output)
        self.assertIn("\x1b[", output)
        self.assertIn("QUEUED", output)
        self.assertLess(output.index("[1/2]"), output.index("[2/2]"))
        self.assertIn("Encoding", output)
        self.assertIn("Validating", output)
        self.assertIn("Publishing", output)
        self.assertIn("Summary:", output)
        self.assertNotIn("\x1b[", output[output.index("Summary:"):])

    def test_auto_ceiling_and_fixed_sequential_cli_modes(self):
        source = create_book(self.library, "Job Modes")
        automatic = self.assert_success("--sync", source.parent, "--max-jobs", "2", "--verbose")
        self.assertIn("2 created", automatic)
        self.assertIn("Auto jobs: 1 (cap 2)", automatic)
        serial = self.assert_success("--sync", source.parent, "--jobs=1")
        self.assertIn("2 kept", serial)
        self.assertNotIn("Auto jobs:", serial)

    def test_sync_creates_skips_repairs_and_rebuilds_changed_source(self):
        first_source = create_book(self.library, "Book A")
        second_source = create_book(self.library, "Book B", ".mp4b")
        first = self.assert_success("--sync", self.library)
        self.assertIn("Summary: 2 book(s)", first)
        first_output = first_source.parent / first_source.stem
        second_output = second_source.parent / second_source.stem
        self.assertEqual(len(list(first_output.glob("*.mp3"))), 2)
        self.assertEqual(len(list(second_output.glob("*.mp3"))), 2)
        self.assertTrue((first_output / ".m4b_to_mp3_sync.json").is_file())
        before = snapshot(self.library)
        second = self.assert_success("--sync", self.library)
        self.assertEqual(second.count("KEEP"), 4)
        self.assertEqual(
            {key: value for key, value in snapshot(self.library).items() if key.endswith(".mp3")},
            {key: value for key, value in before.items() if key.endswith(".mp3")},
        )

        damaged = first_output / "01-Opening-Credits.mp3"
        damaged.write_bytes(b"broken MP3")
        other_book_before = snapshot(second_output)
        repaired = self.assert_success("--sync", self.library)
        self.assertIn("RE-ENCODE", repaired)
        self.assertGreater(damaged.stat().st_size, 1000)
        self.assertEqual(snapshot(second_output), other_book_before)

        source_stat = first_source.stat()
        os.utime(first_source, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns + 2_000_000_000))
        changed = self.assert_success("--sync", self.library)
        self.assertEqual(changed.count("source changed"), 2)

    def test_book_directory_only_and_dry_run_changes_nothing(self):
        first_source = create_book(self.library, "Book A")
        second_source = create_book(self.library, "Book B")
        book_dir = first_source.parent
        before = snapshot(self.library)
        preview = self.assert_success("--sync", book_dir, "--dry-run")
        self.assertIn("Summary: 1 book(s)", preview)
        self.assertIn("Would create output folder", preview)
        self.assertIn("01-Opening-Credits.mp3", preview)
        self.assertNotIn("Book B/Book B.m4b", preview)
        self.assertEqual(snapshot(self.library), before)
        self.assertFalse((book_dir / first_source.stem).exists())

        self.assert_success("--sync", book_dir)
        self.assertFalse((second_source.parent / second_source.stem).exists())
        preview_library = self.assert_success("--sync", self.library, "--dry-run")
        self.assertIn("Summary: 2 book(s)", preview_library)
        self.assertIn("KEEP", preview_library)
        self.assertIn("CREATE", preview_library)

    def test_verify_catches_damage_even_with_unchanged_size_and_mtime(self):
        source = create_book(self.library, "Book A")
        self.assert_success("--sync", source.parent)
        mp3 = source.parent / source.stem / "01-Opening-Credits.mp3"
        original_stat = mp3.stat()
        mp3.write_bytes(b"\0" * original_stat.st_size)
        os.utime(mp3, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        damaged_contents = mp3.read_bytes()
        fast = self.assert_success("--sync", source.parent)
        self.assertIn("RE-ENCODE", fast)
        self.assertNotEqual(mp3.read_bytes(), damaged_contents)
        before_preview = snapshot(self.library)
        preview = self.assert_success("--sync", source.parent, "--verify", "--dry-run")
        self.assertIn("KEEP", preview)
        self.assertEqual(snapshot(self.library), before_preview)
        repaired = self.assert_success("--sync", source.parent, "--verify")
        self.assertIn("KEEP", repaired)
        self.assertNotEqual(mp3.read_bytes(), damaged_contents)

    def test_wrong_encoding_and_obsolete_generated_files_are_repaired(self):
        source = create_book(self.library, "Book A")
        self.assert_success("--sync", source.parent)
        output = source.parent / source.stem
        mp3 = output / "01-Opening-Credits.mp3"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(source), "-t", "1.2",
             "-ac", "2", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "64k", str(mp3)],
            check=True, capture_output=True, text=True,
        )
        obsolete = output / "00 - Old Chapter.mp3"
        obsolete.write_bytes(b"old generated chapter")
        untracked = output / "03 - What?.mp3"
        untracked.write_bytes(b"edited output from an old naming rule")
        unrelated = output / "notes.mp3"
        unrelated.write_bytes(b"user file")
        record_path = output / ".m4b_to_mp3_sync.json"
        record = json.loads(record_path.read_text())
        stat = obsolete.stat()
        record["files"][obsolete.name] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
        record_path.write_text(json.dumps(record))
        before = snapshot(self.library)
        preview = self.assert_success("--sync", source.parent, "--dry-run")
        self.assertIn("RE-ENCODE", preview)
        self.assertIn("Would remove obsolete chapter: 00 - Old Chapter.mp3", preview)
        self.assertIn("Would remove obsolete chapter: 03 - What?.mp3", preview)
        self.assertNotIn("Would remove obsolete chapter: notes.mp3", preview)
        self.assertIn("2 would remove", preview)
        self.assertEqual(snapshot(self.library), before)
        real = self.assert_success("--sync", source.parent)
        self.assertIn("RE-ENCODE", real)
        self.assertIn("2 removed", real)
        self.assertFalse(obsolete.exists())
        self.assertFalse(untracked.exists())
        self.assertEqual(unrelated.read_bytes(), b"user file")
        self.assertEqual(probe(mp3)["streams"][0]["channels"], 1)

    def test_sync_removes_chapter_removed_from_source(self):
        source = create_book(self.library, "Book A")
        self.assert_success("--sync", source.parent)
        output = source.parent / source.stem
        old_second = output / "02-Part-One.mp3"
        self.assertTrue(old_second.exists())
        metadata = source.parent / "one.ffmetadata"
        metadata.write_text("FFMETADATA1\nalbum=Fixture Book\nartist=Fixture Author\n"
                            "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=2400\ntitle=Opening Credits\n")
        replacement = source.parent / "replacement.m4b"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=2.4:sample_rate=22050",
                        "-f", "ffmetadata", "-i", str(metadata), "-map", "0:a",
                        "-map_metadata", "1", "-c:a", "aac", "-b:a", "64k",
                        "-f", "mp4", str(replacement)],
                       check=True, capture_output=True, text=True)
        os.replace(replacement, source)
        preview = self.assert_success("--sync", source.parent, "--dry-run")
        self.assertIn("Would remove obsolete chapter: 02-Part-One.mp3", preview)
        self.assertTrue(old_second.exists())
        run = self.assert_success("--sync", source.parent)
        self.assertIn("Removed obsolete chapter: 02-Part-One.mp3", run)
        self.assertIn("1 removed", run)
        self.assertFalse(old_second.exists())
        self.assertEqual(len(list(output.glob("*.mp3"))), 1)

    def test_policy_tag_migration_mismatch_and_idempotence(self):
        source = create_book(self.library, "Book A")
        self.assert_success("--sync", source.parent)
        mp3 = source.parent / source.stem / "01-Opening-Credits.mp3"
        original_policy = probe(mp3)["format"]["tags"]["ENCODING_POLICY"]
        wrong = json.loads(original_policy)
        wrong["bitrate"] = 64
        for value in (None, "not JSON", json.dumps(wrong)):
            with self.subTest(value=value):
                staged = mp3.with_name("staged.mp3")
                command = ["ffmpeg", "-v", "error", "-y", "-i", str(mp3),
                           "-map", "0:a:0", "-c", "copy"]
                if value is None:
                    command += ["-map_metadata", "-1"]
                else:
                    command += ["-metadata", f"ENCODING_POLICY={value}"]
                subprocess.run(command + [str(staged)], check=True,
                               capture_output=True, text=True)
                os.replace(staged, mp3)
                result = self.assert_success("--sync", source.parent)
                self.assertIn("RE-ENCODE", result)
                self.assertEqual(probe(mp3)["format"]["tags"]["ENCODING_POLICY"],
                                 original_policy)
                unchanged = snapshot(source.parent / source.stem)
                repeat = self.assert_success("--sync", source.parent)
                self.assertIn("KEEP", repeat)
                self.assertEqual(snapshot(source.parent / source.stem), unchanged)

    def test_short_chapters_encode_and_validate(self):
        book_dir = self.library / "Short"
        book_dir.mkdir()
        source = book_dir / "Short.m4b"
        metadata = book_dir / "chapters.txt"
        metadata.write_text("FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=80\ntitle=Flash\n"
                            "[CHAPTER]\nTIMEBASE=1/1000\nSTART=80\nEND=160\ntitle=Blink\n")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=0.2:sample_rate=22050",
                        "-f", "ffmetadata", "-i", str(metadata), "-map", "0:a",
                        "-map_metadata", "1", "-c:a", "aac", "-b:a", "64k",
                        "-f", "mp4", str(source)], check=True, capture_output=True, text=True)
        first = self.assert_success("--sync", book_dir)
        self.assertIn("2 created", first)
        second = self.assert_success("--sync", book_dir, "--verify")
        self.assertIn("2 kept", second)

    def test_suspect_chapter_title_gets_safe_filename(self):
        book_dir = self.library / "Suspect"
        book_dir.mkdir()
        source = book_dir / "Suspect.m4b"
        metadata = book_dir / "chapters.ffmetadata"
        metadata.write_text("FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\n"
                            "START=0\nEND=1200\ntitle=What? <Now>\n")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=1.2:sample_rate=22050",
                        "-f", "ffmetadata", "-i", str(metadata), "-map", "0:a",
                        "-map_metadata", "1", "-c:a", "aac", "-b:a", "64k",
                        "-f", "mp4", str(source)], check=True, capture_output=True, text=True)
        self.assertIn("1 created", self.assert_success("--sync", book_dir))
        files = list((book_dir / source.stem).glob("*.mp3"))
        self.assertEqual([item.name for item in files], ["01-What-Now.mp3"])
        self.assertEqual(probe(files[0])["format"]["tags"]["title"], "What? <Now>")
        legacy = files[0].with_name("01 - What? <Now>.mp3")
        os.replace(files[0], legacy)
        manifest_path = files[0].parent / converter.MANIFEST_NAME
        manifest = json.loads(manifest_path.read_text())
        manifest["files"][legacy.name] = manifest["files"].pop(files[0].name)
        manifest_path.write_text(json.dumps(manifest))
        preview = self.assert_success("--sync", book_dir, "--dry-run")
        self.assertIn("Would remove obsolete chapter: 01 - What? <Now>.mp3", preview)
        self.assertTrue(legacy.exists())
        self.assertIn("Removed obsolete chapter: 01 - What? <Now>.mp3",
                      self.assert_success("--sync", book_dir))
        self.assertFalse(legacy.exists())
        self.assertTrue(files[0].exists())
        before = snapshot(files[0].parent)
        self.assertIn("1 kept", self.assert_success("--sync", book_dir))
        self.assertEqual(snapshot(files[0].parent), before)

    def test_accented_titles_use_ascii_paths_and_keep_original_tags(self):
        book_dir = self.library / "Accented"
        book_dir.mkdir()
        source = book_dir / "Accented.m4b"
        metadata = book_dir / "chapters.ffmetadata"
        titles = ("Part III In the Vendée", "What the Imânus Is Doing")
        metadata.write_text(
            "FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1200\n"
            f"title={titles[0]}\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=1200\nEND=2400\n"
            f"title={titles[1]}\n", encoding="utf-8")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
             "sine=frequency=440:duration=2.4:sample_rate=22050",
             "-f", "ffmetadata", "-i", str(metadata), "-map", "0:a",
             "-map_metadata", "1", "-c:a", "aac", "-b:a", "64k",
             "-f", "mp4", str(source)],
            check=True, capture_output=True, text=True)

        self.assertIn("2 created", self.assert_success("--sync", book_dir))
        output = book_dir / source.stem
        files = sorted(output.glob("*.mp3"))
        self.assertEqual([file.name for file in files], [
            "01-Part-III-In-the-Vendee.mp3", "02-What-the-Imanus-Is-Doing.mp3",
        ])
        self.assertEqual([probe(file)["format"]["tags"]["title"] for file in files],
                         list(titles))
        old_name = output / "01-Part-III-In-the-Vendée.mp3"
        shutil.copy2(files[0], old_name)
        repeat = self.assert_success("--sync", book_dir)
        self.assertIn("2 kept", repeat)
        self.assertIn("1 removed", repeat)
        self.assertFalse(old_name.exists())

    def test_source_metadata_is_selected_and_chapter_title_is_exact(self):
        book_dir = self.library / "Metadata"
        book_dir.mkdir()
        source = book_dir / "Metadata.m4b"
        metadata = book_dir / "source.ffmetadata"
        original_title = "  What?  Next!  "
        metadata.write_text(
            "FFMETADATA1\ntitle=Source Book\nalbum=Album Name\nartist=Reader\n"
            "album_artist=Album Creator\ncomposer=Composer\npublisher=Publisher\n"
            "copyright=2026 Holder\nauthor=Author\nnarrator=Narrator\n"
            "purchase_id=PRIVATE-ID\ncomment=Private note\ntrack=8/8\n"
            "date=2024-05-06\ngenre=Audiobook\n[CHAPTER]\nTIMEBASE=1/1000\n"
            f"START=0\nEND=1200\ntitle={original_title}\n")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=1.2:sample_rate=22050",
                        "-f", "ffmetadata", "-i", str(metadata), "-map", "0:a",
                        "-map_metadata", "1", "-movflags", "use_metadata_tags",
                        "-c:a", "aac", "-b:a", "64k", "-f", "mp4", str(source)],
                       check=True, capture_output=True, text=True)
        self.assertIn("1 created", self.assert_success("--sync", book_dir))
        mp3 = book_dir / source.stem / "01-What-Next.mp3"
        tags = {key.lower(): value for key, value in probe(mp3)["format"]["tags"].items()}
        self.assertEqual(tags["title"], original_title)
        self.assertEqual(tags["track"], "1/1")
        self.assertEqual(tags["album"], "Album Name")
        self.assertEqual(tags["artist"], "Reader")
        self.assertEqual(tags["date"], "2024")
        for key, value in {"album_artist": "Album Creator", "composer": "Composer",
                           "publisher": "Publisher", "copyright": "2026 Holder",
                           "author": "Author", "narrator": "Narrator"}.items():
            self.assertEqual(tags[key], value)
        self.assertNotIn("purchase_id", tags)
        self.assertNotIn("comment", tags)
        self.assertNotIn("language", tags)  # MP4's undefined-language marker is omitted.
        self.assertIn("1 kept", self.assert_success("--sync", book_dir))
        staged = mp3.with_name("staged.mp3")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mp3),
                        "-map", "0:a:0", "-c", "copy", "-metadata",
                        "purchase_id=PRIVATE-ID", str(staged)],
                       check=True, capture_output=True, text=True)
        os.replace(staged, mp3)
        repaired = self.assert_success("--sync", book_dir)
        self.assertIn("RE-ENCODE", repaired)
        self.assertNotIn("purchase_id", {key.lower() for key in probe(mp3)["format"]["tags"]})

    def test_malformed_chapter_title_is_cleaned_without_stopping_book(self):
        book_dir = self.library / "Dirty Title"
        book_dir.mkdir()
        source = book_dir / "Dirty Title.m4b"
        metadata = book_dir / "source.ffmetadata"
        metadata.write_text("FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\n"
                            "START=0\nEND=1200\ntitle=Safe\u202eTitle\n"
                            "[CHAPTER]\nTIMEBASE=1/1000\nSTART=1200\nEND=2400\n"
                            "title=Normal Chapter\n")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=2.4:sample_rate=22050",
                        "-f", "ffmetadata", "-i", str(metadata), "-map", "0:a",
                        "-map_metadata", "1", "-c:a", "aac", "-b:a", "64k",
                        "-f", "mp4", str(source)], check=True, capture_output=True, text=True)
        output = self.assert_success("--sync", book_dir)
        self.assertIn("title metadata cleaned", output)
        self.assertIn("2 created", output)
        first = book_dir / source.stem / "01-Safe-Title.mp3"
        self.assertEqual(probe(first)["format"]["tags"]["title"], "Safe Title")
        self.assertTrue((book_dir / source.stem / "02-Normal-Chapter.mp3").exists())
        self.assertIn("2 kept", self.assert_success("--sync", book_dir))

    def test_lossless_source_records_vbr_policy(self):
        book_dir = self.library / "Lossless"
        book_dir.mkdir()
        source = book_dir / "Lossless.m4b"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=2.4:sample_rate=44100",
                        "-f", "ffmetadata", "-i", str(METADATA), "-map", "0:a",
                        "-map_metadata", "1", "-c:a", "alac", "-f", "mp4", str(source)],
                       check=True, capture_output=True, text=True)
        self.assertIn("2 created", self.assert_success("--sync", book_dir))
        mp3 = book_dir / source.stem / "01-Opening-Credits.mp3"
        policy = json.loads(probe(mp3)["format"]["tags"]["ENCODING_POLICY"])
        self.assertEqual((policy["mode"], policy["bitrate"], policy["vbr_quality"]),
                         ("vbr", None, 2))
        self.assertIn("2 kept", self.assert_success("--sync", book_dir, "--verify"))

    def test_embedded_cover_appears_only_on_first_chapter(self):
        book_dir = self.library / "Cover"
        book_dir.mkdir()
        cover = book_dir / "cover.png"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=blue:s=64x64:d=1", "-frames:v", "1", str(cover)],
                       check=True, capture_output=True, text=True)
        source = book_dir / "Cover.m4b"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=2.4:sample_rate=22050",
                        "-i", str(cover), "-f", "ffmetadata", "-i", str(METADATA),
                        "-map", "0:a", "-map", "1:v", "-map_metadata", "2",
                        "-c:a", "aac", "-b:a", "64k", "-c:v", "png",
                        "-disposition:v:0", "attached_pic", "-f", "mp4", str(source)],
                       check=True, capture_output=True, text=True)
        self.assertIsNotNone(converter.book_details(source)["cover_index"])
        self.assertIn("2 created", self.assert_success("--sync", book_dir))
        output = book_dir / source.stem
        first = output / "01-Opening-Credits.mp3"
        second = output / "02-Part-One.mp3"

        def has_cover(path):
            return any(stream.get("disposition", {}).get("attached_pic") == 1
                       for stream in probe(path)["streams"])

        self.assertTrue(has_cover(first))
        self.assertIn(b"APIC", first.read_bytes()[:4096])
        self.assertFalse(has_cover(second))
        self.assertIn("2 kept", self.assert_success("--sync", book_dir, "--verify"))

        staged = output / "staged.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(first),
                        "-map", "0:a:0", "-c:a", "copy", str(staged)],
                       check=True, capture_output=True, text=True)
        os.replace(staged, first)
        self.assertFalse(has_cover(first))
        self.assertIn("RE-ENCODE", self.assert_success("--sync", book_dir))
        self.assertTrue(has_cover(first))

    def test_jpeg_cover_is_copied_without_reencoding_image(self):
        book_dir = self.library / "Jpeg Cover"
        book_dir.mkdir()
        cover = book_dir / "cover.jpg"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=green:s=64x64:d=1", "-frames:v", "1", str(cover)],
                       check=True, capture_output=True, text=True)
        source = book_dir / "Jpeg Cover.m4b"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=2.4:sample_rate=22050",
                        "-i", str(cover), "-f", "ffmetadata", "-i", str(METADATA),
                        "-map", "0:a", "-map", "1:v", "-map_metadata", "2",
                        "-c:a", "aac", "-b:a", "64k", "-c:v", "copy",
                        "-disposition:v:0", "attached_pic", "-f", "mp4", str(source)],
                       check=True, capture_output=True, text=True)
        self.assertIn("2 created", self.assert_success("--sync", book_dir))
        first = book_dir / source.stem / "01-Opening-Credits.mp3"
        second = book_dir / source.stem / "02-Part-One.mp3"
        self.assertEqual(next(stream["codec_name"] for stream in probe(first)["streams"]
                              if stream.get("codec_type") == "video"), "mjpeg")
        self.assertFalse(any(stream.get("codec_type") == "video" for stream in probe(second)["streams"]))

    def test_cover_moves_to_first_successful_chapter_after_failure(self):
        book_dir = self.library / "Cover Recovery"
        book_dir.mkdir()
        cover = book_dir / "cover.png"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=red:s=64x64:d=1", "-frames:v", "1", str(cover)],
                       check=True, capture_output=True, text=True)
        source = book_dir / "Cover Recovery.m4b"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=2.4:sample_rate=22050",
                        "-i", str(cover), "-f", "ffmetadata", "-i", str(METADATA),
                        "-map", "0:a", "-map", "1:v", "-map_metadata", "2",
                        "-c:a", "aac", "-b:a", "64k", "-c:v", "png",
                        "-disposition:v:0", "attached_pic", "-f", "mp4", str(source)],
                       check=True, capture_output=True, text=True)
        original_convert = converter.convert_chapter

        def fail_first(book, destination, chapter, details, overwrite=True):
            if chapter["index"] == 1:
                raise converter.ProcessingError("Test encode failure")
            return original_convert(book, destination, chapter, details, overwrite)

        stats = converter.RunStats()
        with patch.object(converter, "convert_chapter", side_effect=fail_first):
            converter.sync_book(source, stats=stats)
        self.assertEqual((stats.failed, stats.created), (1, 1))
        output = book_dir / source.stem
        second = output / "02-Part-One.mp3"
        self.assertTrue(any(stream.get("disposition", {}).get("attached_pic") == 1
                            for stream in probe(second)["streams"]))
        recovered = self.assert_success("--sync", book_dir)
        self.assertIn("1 created", recovered)
        self.assertIn("1 re-encoded", recovered)
        first = output / "01-Opening-Credits.mp3"
        self.assertTrue(any(stream.get("disposition", {}).get("attached_pic") == 1
                            for stream in probe(first)["streams"]))
        self.assertFalse(any(stream.get("codec_type") == "video" for stream in probe(second)["streams"]))

    def test_chapter_failure_continues_and_keeps_manifest_unmodified(self):
        source = create_book(self.library, "Book A")
        output = source.parent / source.stem
        output.mkdir()
        stale = output / "99 - Old.mp3"
        stale.write_bytes(b"last usable copy")
        original = converter.convert_chapter

        def fail_first(book, destination, chapter, details, overwrite=True):
            if chapter["index"] == 1:
                raise converter.ProcessingError("FFmpeg exited with code 7", "encoder failed")
            return original(book, destination, chapter, details, overwrite)

        stats = converter.RunStats()
        with patch.object(converter, "convert_chapter", side_effect=fail_first):
            converter.sync_book(source, stats=stats)
        self.assertEqual((stats.failed, stats.created), (1, 1))
        self.assertFalse((output / converter.MANIFEST_NAME).exists())
        self.assertTrue((output / "02-Part-One.mp3").exists())
        self.assertEqual(stale.read_bytes(), b"last usable copy")

    def test_failure_in_one_book_does_not_stop_others(self):
        valid = create_book(self.library, "Good")
        bad_dir = self.library / "Bad"
        bad_dir.mkdir()
        (bad_dir / "Bad.m4b").write_bytes(b"not an audiobook")
        result = run_cli("--sync", self.library)
        self.assertEqual(result.returncode, 1)
        self.assertIn("1 failed", result.stdout)
        self.assertIn("Errors (showing first 1 of 1)", result.stdout)
        self.assertTrue((valid.parent / valid.stem / "01-Opening-Credits.mp3").is_file())

    def test_source_files_sharing_an_output_folder_are_skipped(self):
        first = create_book(self.library, "Collision")
        shutil.copy2(first, first.with_suffix(".mp4b"))
        other = create_book(self.library, "Independent")
        result = run_cli("--sync", self.library)
        self.assertEqual(result.returncode, 1)
        self.assertIn("2 failed", result.stdout)
        self.assertIn("Multiple source books share the same output folder", result.stdout)
        self.assertFalse((first.parent / first.stem).exists())
        self.assertTrue((other.parent / other.stem / "01-Opening-Credits.mp3").is_file())

    def test_chapters_run_concurrently_with_bounded_jobs(self):
        source = create_book(self.library, "Parallel Chapters")
        barrier = threading.Barrier(2)
        active = 0
        peak = 0
        lock = threading.Lock()

        def convert(_source, destination, _chapter, _details, overwrite=True):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                barrier.wait(timeout=10)
                destination.write_bytes(b"test output")
            finally:
                with lock:
                    active -= 1

        stats = converter.RunStats()
        with patch.object(converter, "convert_chapter", side_effect=convert):
            converter.sync_book(source, jobs=2, stats=stats)
        self.assertEqual(peak, 2)
        self.assertEqual((stats.created, stats.failed), (2, 0))

    def test_books_overlap_without_exceeding_global_job_limit(self):
        create_book(self.library, "Parallel Book A")
        create_book(self.library, "Parallel Book B")
        original = converter.sync_book
        original_convert = converter.convert_chapter
        events = []
        book_barrier = threading.Barrier(2)
        lock = threading.Lock()
        active = 0
        peak = 0

        def track_book(source, *arguments, **options):
            with lock:
                events.append(("start", source.parent.name))
            book_barrier.wait(timeout=10)
            try:
                return original(source, *arguments, **options)
            finally:
                with lock:
                    events.append(("finish", source.parent.name))

        def track_convert(*arguments, **options):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.05)
                return original_convert(*arguments, **options)
            finally:
                with lock:
                    active -= 1

        stats = converter.RunStats()
        output = io.StringIO()
        with patch.object(converter, "sync_book", side_effect=track_book), \
             patch.object(converter, "convert_chapter", side_effect=track_convert), \
             redirect_stdout(output):
            converter.sync_library(self.library, jobs=2, stats=stats)
        self.assertEqual(sorted(event for event in events if event[0] == "start"), [
            ("start", "Parallel Book A"), ("start", "Parallel Book B"),
        ])
        self.assertEqual(len([event for event in events if event[0] == "finish"]), 2)
        self.assertEqual(peak, 2)
        self.assertEqual((stats.books, stats.created, stats.failed), (2, 4, 0))
        text = output.getvalue()
        self.assertIn("Book 1: Parallel Book A", text)
        self.assertIn("Book 2: Parallel Book B", text)

    def test_interrupted_book_does_not_publish_partial_sync_record(self):
        source = create_book(self.library, "Interrupted Book")
        details = converter.book_details(source)
        details["chapters"] = [
            {**details["chapters"][index % 2], "index": index + 1,
             "filename": f"{index + 1:02d}-Part.mp3"}
            for index in range(4)
        ]
        details["total"] = 4
        details["cover_index"] = None
        stop = threading.Event()
        barrier = threading.Barrier(2)

        def checked_chapter(*_arguments, **_options):
            barrier.wait(timeout=10)
            stop.set()
            return converter.ChapterOutcome("KEEP", signature={"size": 1, "mtime_ns": 1})

        output = io.StringIO()
        with patch.object(converter, "book_details", return_value=details), \
             patch.object(converter, "sync_chapter", side_effect=checked_chapter), \
             redirect_stdout(output):
            converter.sync_book(source, jobs=2, stop_event=stop)
        self.assertIn("Book interrupted", output.getvalue())
        self.assertFalse((source.parent / source.stem / converter.MANIFEST_NAME).exists())

    def test_single_file_dry_run_and_custom_output(self):
        source = create_book(self.library, "Book A")
        output = self.library / "custom destination"
        before = snapshot(self.library)
        preview = self.assert_success(source, "-o", output, "--dry-run")
        self.assertIn("Would create output folder", preview)
        self.assertIn("01-Opening-Credits.mp3", preview)
        self.assertIn("CREATE", preview)
        self.assertEqual(snapshot(self.library), before)
        self.assertFalse(output.exists())
        self.assert_success(source, "-o", output)
        before_replace = snapshot(self.library)
        replace_preview = self.assert_success(source, "-o", output, "--overwrite", "--dry-run")
        self.assertIn("01-Opening-Credits.mp3", replace_preview)
        self.assertIn("RE-ENCODE", replace_preview)
        self.assertEqual(snapshot(self.library), before_replace)

    def test_failed_encoder_preserves_existing_mp3_and_cleans_temporary_files(self):
        source = create_book(self.library, "Book A")
        self.assert_success(source)
        output = source.parent / source.stem
        before = snapshot(output)
        fake_bin = Path(self.temporary.name) / "fake-bin"
        fake_bin.mkdir()
        fake_ffmpeg = fake_bin / "ffmpeg"
        real_ffmpeg = shlex.quote(shutil.which("ffmpeg"))
        fake_ffmpeg.write_text("#!/bin/sh\n"
                               f"if [ \"$2\" = '-h' ]; then exec {real_ffmpeg} \"$@\"; fi\n"
                               "echo 'encoder failed' >&2\nexit 7\n")
        fake_ffmpeg.chmod(0o755)
        environment = {**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"]}
        failed = run_cli(source, "--overwrite", "--verbose", env=environment)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("FAILED", failed.stdout)
        self.assertIn("encoder failed", failed.stderr)
        self.assertEqual(snapshot(output), before)
        self.assertEqual(list(output.glob(".m4b_to_mp3-*")), [])


if __name__ == "__main__":
    unittest.main()
