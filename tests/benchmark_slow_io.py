"""Explore converter throughput under a synthetic slow-share I/O model.

This is an optional benchmark, not a pass/fail test or an SMB emulator. Real
FFmpeg conversion and MP3 validation still run against temporary local files.
The model adds latency and a shared transfer budget at converter I/O boundaries.
"""

import argparse
import io
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import m4b_to_mp3 as converter


class SlowShare:
    def __init__(self, latency_ms, bandwidth_mibps, contention_ms):
        self.latency = latency_ms / 1000
        self.seconds_per_byte = 0 if bandwidth_mibps == 0 else 1 / (bandwidth_mibps * 1024 * 1024)
        self.contention = contention_ms / 1000
        self.lock = threading.Lock()
        self.active = 0
        self.link_free_at = 0

    def access(self, byte_count=0):
        with self.lock:
            peers = self.active
            self.active += 1
        try:
            time.sleep(self.latency + self.contention * peers)
            with self.lock:
                now = time.monotonic()
                finish = max(now, self.link_free_at) + byte_count * self.seconds_per_byte
                self.link_free_at = finish
            remaining = finish - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
        finally:
            with self.lock:
                self.active -= 1


def create_fixture(root, books, chapters):
    metadata = root / "chapters.ffmetadata"
    metadata.write_text("FFMETADATA1\nalbum=Slow I/O Fixture\nartist=Fixture\n" + "".join(
        f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={index * 300}\n"
        f"END={(index + 1) * 300}\ntitle=Part {index + 1}\n"
        for index in range(chapters)
    ))
    template = root / "template.m4b"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         f"sine=frequency=440:duration={chapters * 0.3}:sample_rate=22050",
         "-f", "ffmetadata", "-i", str(metadata), "-map", "0:a",
         "-map_metadata", "1", "-c:a", "aac", "-b:a", "64k",
         "-f", "mp4", str(template)],
        check=True, capture_output=True, text=True,
    )
    library = root / "library"
    library.mkdir()
    for index in range(books):
        book = library / f"Book {index + 1:02d}"
        book.mkdir()
        shutil.copy2(template, book / f"{book.name}.m4b")
    return library


def run_mode(library, jobs, mode, share, limiter=None):
    real_probe = converter.probe_audiobook
    real_convert = converter.convert_chapter
    real_validate = converter.validate_mp3
    real_signature = converter.file_signature
    real_read_manifest = converter.read_manifest
    real_write_manifest = converter.write_manifest

    def probe(source):
        share.access(min(source.stat().st_size, 64 * 1024))
        return real_probe(source)

    def signature(path):
        share.access()
        return real_signature(path)

    def read_manifest(path):
        share.access(4096)
        return real_read_manifest(path)

    def write_manifest(path, record):
        share.access(4096)
        return real_write_manifest(path, record)

    def validate(path, chapter, details, decode=True, diagnostics=None):
        size = path.stat().st_size if path.is_file() else 0
        share.access(min(size, 4096) + (size if decode else 0))
        return real_validate(path, chapter, details, decode=decode, diagnostics=diagnostics)

    def convert(source, destination, chapter, details, overwrite=True):
        share.access(source.stat().st_size // details["total"])
        result = real_convert(source, destination, chapter, details, overwrite=overwrite)
        share.access(destination.stat().st_size)
        return result

    stats = converter.RunStats()
    start = time.monotonic()
    with patch.object(converter, "probe_audiobook", side_effect=probe), \
         patch.object(converter, "file_signature", side_effect=signature), \
         patch.object(converter, "read_manifest", side_effect=read_manifest), \
         patch.object(converter, "write_manifest", side_effect=write_manifest), \
         patch.object(converter, "validate_mp3", side_effect=validate), \
         patch.object(converter, "convert_chapter", side_effect=convert), \
         redirect_stdout(io.StringIO()):
        converter.sync_library(library, force=mode == "rebuild", verify=mode == "verify",
                               jobs=jobs, stats=stats, limiter=limiter)
    if stats.error_count:
        raise RuntimeError(f"Benchmark encountered {stats.error_count} processing errors")
    return time.monotonic() - start, stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--books", type=int, default=2)
    parser.add_argument("--chapters", type=int, default=6)
    parser.add_argument("--jobs", default="1,2,4,8,auto",
                        help="Comma-separated fixed counts and/or auto")
    parser.add_argument("--max-jobs", type=int, default=8,
                        help="Ceiling for the auto benchmark")
    parser.add_argument("--latency-ms", type=float, default=15)
    parser.add_argument("--bandwidth-mibps", type=float, default=1,
                        help="Shared modeled throughput; 0 removes the cap")
    parser.add_argument("--contention-ms", type=float, default=0,
                        help="Extra delay per concurrent operation, modeling seek contention")
    parser.add_argument("--mode", choices=("rebuild", "keep", "verify"), default="rebuild")
    args = parser.parse_args()
    try:
        jobs = [value if value == "auto" else int(value) for value in args.jobs.split(",")]
    except ValueError:
        parser.error("--jobs must contain positive integers and/or auto")
    if (args.books < 1 or args.chapters < 1 or args.max_jobs < 1 or
            any(value < 1 for value in jobs if value != "auto") or
            args.latency_ms < 0 or args.bandwidth_mibps < 0 or args.contention_ms < 0):
        parser.error("Counts and job limits must be positive; delays and bandwidth must be nonnegative")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        parser.error("FFmpeg and FFprobe are required")

    with tempfile.TemporaryDirectory(prefix="m4b-slow-io-") as folder:
        library = create_fixture(Path(folder), args.books, args.chapters)
        with redirect_stdout(io.StringIO()):
            converter.sync_library(library, jobs=1)
        print(f"Synthetic {args.mode}: {args.books} books x {args.chapters} chapters; "
              f"latency={args.latency_ms:g} ms, bandwidth={args.bandwidth_mibps:g} MiB/s, "
              f"contention={args.contention_ms:g} ms/peer")
        print("Jobs  Seconds  Kept  Re-encoded  Auto limits tried")
        for count in jobs:
            share = SlowShare(args.latency_ms, args.bandwidth_mibps, args.contention_ms)
            tuner = converter.AdaptiveJobs(args.max_jobs) if count == "auto" else None
            seconds, stats = run_mode(library, args.max_jobs if tuner else count,
                                      args.mode, share, limiter=tuner)
            history = " -> ".join(map(str, tuner.history)) if tuner else ""
            print(f"{str(count):>4}  {seconds:>7.2f}  {stats.kept:>4}  "
                  f"{stats.reencoded:>10}  {history}")
        print("Model only: no network mount, SMB server, or disk cache is measured.")


if __name__ == "__main__":
    main()
