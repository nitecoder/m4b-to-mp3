#!/usr/bin/env python3
"""Convert a readable M4B/MP4B audiobook to one MP3 per embedded chapter.

Requires FFmpeg with libmp3lame and FFprobe on PATH (on macOS: brew install ffmpeg).

Examples:
    python3 m4b_to_mp3.py book.m4b
    python3 m4b_to_mp3.py book.mp4b -o ~/Music/MyBook
    python3 m4b_to_mp3.py book.m4b --overwrite
    python3 m4b_to_mp3.py --sync ~/AudioBooks/LibationsLibrary
    python3 m4b_to_mp3.py --sync ~/AudioBooks/LibationsLibrary/OneBook
    python3 m4b_to_mp3.py --sync ~/AudioBooks/LibationsLibrary --verify
    python3 m4b_to_mp3.py --sync ~/AudioBooks/LibationsLibrary --dry-run
    python3 m4b_to_mp3.py --sync ~/AudioBooks/LibationsLibrary --jobs 4

The input must be readable by FFmpeg; this script does not remove DRM.
Sync processes M4B files directly in the supplied book directory, or scans
immediate book subdirectories of a library directory. It writes each book's
MP3s into a folder named after its M4B file and records verified files in a
hidden JSON file so later scans can skip decoding unchanged chapters. The
encoding policy tag is still inspected on every sync. Use --verify to decode
every chapter again.
"""

import argparse
import errno
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path


SUPPORTED_RATES = (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000)
MPEG1_BITRATES = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
MPEG2_BITRATES = (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
MANIFEST_NAME = ".m4b_to_mp3_sync.json"
ENCODING_VERSION = 1
POLICY_TAG = "encoding_policy"
POLICY_KEYS = {"schema", "codec", "mode", "bitrate", "sample_rate", "channels", "channel_mode", "vbr_quality", "compression_level"}
MAX_CHAPTER_STEM_BYTES = 180
ASCII_FOLDS = {"ß": "ss", "ẞ": "SS", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE",
               "ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D",
               "ð": "d", "Ð": "D", "þ": "th", "Þ": "Th", "ı": "i"}
MAX_TAG_BYTES = 512
MAX_CHAPTER_TAG_BYTES = 65536
COPY_SOURCE_TAGS = ("album_artist", "composer", "publisher", "copyright",
                    "author", "narrator", "performer", "language")
GENERATED_CHAPTER_RE = re.compile(r"[0-9]{2,}(?: - |-).+\.mp3", re.IGNORECASE)


class ProcessingError(RuntimeError):
    def __init__(self, message, details=""):
        super().__init__(message)
        self.details = details


def one_line(value):
    cleaned = "".join(" " if unicodedata.category(char)[0] == "C" else char
                      for char in str(value))
    return " ".join(cleaned.split())


def book_label(source):
    return one_line(f"{source.parent.name}/{source.name}")


def default_jobs():
    """Cap automatic concurrency at eight reported logical CPUs."""
    return min(8, max(1, os.cpu_count() or 1))


def error_description(error):
    if isinstance(error, ProcessingError):
        return one_line(error)
    if isinstance(error, PermissionError):
        return "Permission denied"
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return "Insufficient disk space"
    if isinstance(error, subprocess.CalledProcessError):
        program = error.cmd[0] if isinstance(error.cmd, (list, tuple)) else error.cmd
        return f"{Path(str(program)).name} exited with code {error.returncode}"
    return one_line(error) or type(error).__name__


@dataclass
class RunStats:
    books: int = 0
    kept: int = 0
    created: int = 0
    reencoded: int = 0
    removed: int = 0
    would_create: int = 0
    would_reencode: int = 0
    would_remove: int = 0
    failed: int = 0
    error_count: int = 0
    errors: list = field(default_factory=list)
    detail_lines: list = field(default_factory=list)
    defer_details: bool = False

    def absorb(self, other):
        for field_name in ("kept", "created", "reencoded", "removed", "would_create",
                           "would_reencode", "would_remove", "failed", "error_count"):
            setattr(self, field_name, getattr(self, field_name) + getattr(other, field_name))
        self.errors.extend(other.errors[:max(0, 20 - len(self.errors))])
        self.detail_lines.extend(other.detail_lines)

    def record_error(self, path, error, verbose=False):
        description = error_description(error)
        self.failed += 1
        self.error_count += 1
        if len(self.errors) < 20:
            self.errors.append((description, one_line(path)))
        if verbose:
            details = (getattr(error, "details", "") or getattr(error, "stderr", "")
                       or ("" if isinstance(error, ProcessingError) else str(error)))
            if details:
                line = f"    Details: {one_line(details)}"
                if self.defer_details:
                    self.detail_lines.append(line)
                else:
                    print(line, file=sys.stderr)


@dataclass
class ChapterOutcome:
    action: str
    reason: str = ""
    signature: dict = None
    error: Exception = None
    work_kind: str = None


class AdaptiveJobs:
    """Raise a shared concurrency limit until useful throughput stops improving."""

    def __init__(self, maximum, clock=None, min_window_seconds=0.5, cooldown_seconds=30.0):
        self.maximum = maximum
        self.limit = 1
        self.clock = clock or time.monotonic
        self.min_window_seconds = min_window_seconds
        self.cooldown_seconds = cooldown_seconds
        self.condition = threading.Condition()
        self.active = 0
        self.waiters = deque()
        self.generation = 0
        self.kind = None
        self.candidate_kind = None
        self.candidate_count = 0
        self.window_start = None
        self.window_count = 0
        self.window_units = 0.0
        self.best_limit = self.limit
        self.best_rate = None
        self.cooldown_until = 0.0
        self.history = [self.limit]

    def _set_limit(self, value):
        if value != self.limit:
            self.limit = value
            self.generation += 1
            self.history.append(value)
        self.window_start = None
        self.window_count = 0
        self.window_units = 0.0

    def current_limit(self):
        with self.condition:
            return self.limit

    def reserve(self):
        ticket = object()
        with self.condition:
            self.waiters.append(ticket)
            self.condition.notify_all()
        return ticket

    def cancel(self, ticket):
        with self.condition:
            try:
                self.waiters.remove(ticket)
            except ValueError:
                pass
            self.condition.notify_all()

    def _observe(self, kind, units, started, finished, generation):
        if generation != self.generation or kind is None or units <= 0:
            return
        if self.kind is None:
            self.kind = kind
        elif kind != self.kind:
            self.window_start = None
            self.window_count = 0
            self.window_units = 0.0
            if kind == self.candidate_kind:
                self.candidate_count += 1
            else:
                self.candidate_kind = kind
                self.candidate_count = 1
            if self.candidate_count >= 3:
                self.kind = kind
                self.candidate_kind = None
                self.candidate_count = 0
                self.best_rate = None
                self.best_limit = 1
                self.cooldown_until = 0
                self._set_limit(1)
            return
        else:
            self.candidate_kind = None
            self.candidate_count = 0
        if self.window_start is None:
            self.window_start = started
        else:
            self.window_start = min(self.window_start, started)
        self.window_count += 1
        self.window_units += units
        elapsed = finished - self.window_start
        if self.window_count < max(2, 2 * self.limit) or elapsed < self.min_window_seconds:
            return
        rate = self.window_units / max(elapsed, 0.001)
        if self.best_rate is None or self.limit == self.best_limit:
            self.best_rate = rate
            self.best_limit = self.limit
            next_limit = min(self.maximum, 2 * self.limit)
            self._set_limit(next_limit if finished >= self.cooldown_until else self.limit)
        elif rate >= self.best_rate * 1.10:
            self.best_rate = rate
            self.best_limit = self.limit
            self._set_limit(min(self.maximum, 2 * self.limit))
        else:
            self._set_limit(self.best_limit)
            self.cooldown_until = finished + self.cooldown_seconds
            self.best_rate = None
        self.condition.notify_all()

    def run(self, work, measure, stop_event, ticket=None):
        if ticket is None:
            ticket = self.reserve()
        with self.condition:
            while ((self.waiters[0] is not ticket or self.active >= self.limit)
                   and not stop_event.is_set()):
                self.condition.wait(timeout=0.2)
            if stop_event.is_set():
                self.waiters.remove(ticket)
                self.condition.notify_all()
                return ChapterOutcome("CANCELLED")
            self.waiters.popleft()
            self.active += 1
            generation = self.generation
            started = self.clock()
        outcome = None
        try:
            outcome = work()
            return outcome
        finally:
            finished = self.clock()
            with self.condition:
                self.active -= 1
                if outcome is not None:
                    kind, units = measure(outcome)
                    self._observe(kind, units, started, finished, generation)
                self.condition.notify_all()


class FixedJobs(AdaptiveJobs):
    """Share a fixed job limit across concurrently processed books."""

    def __init__(self, maximum):
        super().__init__(maximum)
        self.limit = maximum
        self.history = [maximum]

    def _observe(self, kind, units, started, finished, generation):
        pass


def chapter_measure(chapter, outcome):
    if outcome.work_kind is None:
        return None, 0
    if outcome.work_kind == "check":
        return "check", 1.0
    return outcome.work_kind, max(1.0, float(chapter["duration"]))


def run_limited(limiter, stop_event, work, measure, ticket=None):
    if stop_event.is_set():
        if ticket is not None:
            limiter.cancel(ticket)
        return ChapterOutcome("CANCELLED")
    if isinstance(limiter, AdaptiveJobs):
        return limiter.run(work, measure, stop_event, ticket)
    if limiter is not None:
        with limiter:
            if stop_event.is_set():
                return ChapterOutcome("CANCELLED")
            return work()
    return work()


class LiveProgress:
    """Update scheduled chapter rows while they remain on screen."""

    FRAMES = {
        "Checking": "◐◓◑◒",
        "Decoding": "◴◷◶◵",
        "Encoding": "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏",
        "Validating": "◇◈",
        "Publishing": "↑↗→↘↓↙←↖",
    }

    def __init__(self, stream, interval=0.1):
        self.stream = stream
        self.interval = interval
        self.lock = threading.Lock()
        self.jobs = {}
        self.lines_written = 0
        self.terminal_size = None
        self.current_book = None
        self.tick = 0
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._animate, daemon=True)
        self.thread.start()

    @staticmethod
    def _char_width(char):
        return (0 if unicodedata.category(char).startswith("M") else
                2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1)

    @classmethod
    def _clip(cls, text, columns):
        used = 0
        output = []
        for char in text:
            width = cls._char_width(char)
            if used + width > columns:
                break
            output.append(char)
            used += width
        return "".join(output)

    def _size_locked(self):
        size = shutil.get_terminal_size(fallback=(80, 24))
        if self.terminal_size is not None and size != self.terminal_size:
            for job in self.jobs.values():
                job["line"] = None
        self.terminal_size = size
        return max(1, size.columns - 1), max(1, size.lines)

    def _append_locked(self, text):
        columns, _height = self._size_locked()
        for line in str(text).split("\n"):
            if not line:
                self.stream.write("\n")
                self.lines_written += 1
                continue
            while line:
                part = self._clip(line, columns)
                if not part:
                    # Even one wide character cannot fit in this terminal.
                    for job in self.jobs.values():
                        job["line"] = None
                    part = line[0]
                self.stream.write(part + "\n")
                self.lines_written += 1
                line = line[len(part):]
        self.stream.flush()

    def _visible_locked(self, job):
        _columns, height = self._size_locked()
        line = job["line"]
        if line is None:
            return False
        distance = self.lines_written - line
        if distance >= height:
            job["line"] = None
            return False
        return distance > 0

    def _rewrite_locked(self, job, text):
        distance = self.lines_written - job["line"]
        self.stream.write(f"\x1b[{distance}A\r\x1b[2K{text}\x1b[{distance}B\r")
        self.stream.flush()

    def _live_line_locked(self, job):
        columns, _height = self._size_locked()
        stage = job["stage"]
        if stage == "QUEUED":
            status = stage
        else:
            frames = self.FRAMES.get(stage, self.FRAMES["Checking"])
            status = f"{frames[self.tick % len(frames)]} {stage}"
        width = len(str(job["total"]))
        book = f"Book {job['display_book']} " if job["display_book"] is not None else ""
        prefix = f"  [{book}{job['index']:>{width}}/{job['total']}] "
        name_width = max(0, columns - len(prefix) - len(status) - 2)
        name = self._clip(job["filename"], name_width)
        padding = max(0, min(40, name_width) - sum(map(self._char_width, name)))
        line = f"{prefix}{name}{' ' * padding}  {status}"
        return self._clip(line, columns)

    def _draw_locked(self):
        for job in self.jobs.values():
            if job["stage"] != "QUEUED" and self._visible_locked(job):
                self._rewrite_locked(job, self._live_line_locked(job))

    def _animate(self):
        while not self.stopped.wait(self.interval):
            with self.lock:
                if self.jobs:
                    self.tick += 1
                    self._draw_locked()

    def book_header(self, number, label, total):
        with self.lock:
            self.current_book = number
            self._append_locked(f"\nBook {number}: {label} ({total} chapters)")

    def queue(self, key, index, total, filename, book_number=None):
        with self.lock:
            job = {"index": index, "total": total, "filename": filename,
                   "stage": "QUEUED", "line": None,
                   "display_book": (book_number if book_number is not None and
                                    book_number != self.current_book else None)}
            self.jobs[key] = job
            self._append_locked(self._live_line_locked(job))
            job["line"] = self.lines_written - 1

    def start(self, key):
        self.stage(key, "Checking")

    def stage(self, key, stage):
        with self.lock:
            if key in self.jobs:
                job = self.jobs[key]
                job["stage"] = stage
                if self._visible_locked(job):
                    self._rewrite_locked(job, self._live_line_locked(job))

    def complete(self, key, index, total, filename, action, reason="", book_number=None):
        with self.lock:
            self._size_locked()
            job = self.jobs.pop(key, None)
            visible = job is not None and self._visible_locked(job)
            display_book = (job["display_book"] if visible else
                            book_number if book_number is not None and
                            book_number != self.current_book else None)
            line = format_chapter_line(index, total, filename, action, reason, display_book)
            columns, _height = self._size_locked()
            if visible:
                if self._clip(line, columns) == line:
                    self._rewrite_locked(job, line)
                    return
                width = len(str(total))
                book = f"Book {display_book} " if display_book is not None else ""
                compact = f"  [{book}{index:>{width}}/{total}] {action:<10} {filename}"
                self._rewrite_locked(job, self._clip(compact, columns))
                display_book = (book_number if book_number is not None and
                                book_number != self.current_book else None)
                line = format_chapter_line(index, total, filename, action, reason,
                                           display_book)
            self._append_locked(line)

    def emit(self, line, book_number=None):
        with self.lock:
            if book_number is not None and book_number != self.current_book:
                line = f"  [Book {book_number}] {one_line(line)}"
            self._append_locked(line)

    def close(self):
        self.stopped.set()
        self.thread.join()
        with self.lock:
            self.jobs.clear()


class PlainProgress:
    """Serialize interleaved book output when stdout is not a terminal."""

    def __init__(self, stream):
        self.stream = stream
        self.lock = threading.Lock()
        self.current_book = None

    def book_header(self, number, label, total):
        with self.lock:
            self.current_book = number
            print(f"\nBook {number}: {label} ({total} chapters)", file=self.stream, flush=True)

    def emit(self, line, book_number=None):
        with self.lock:
            if book_number is not None and book_number != self.current_book:
                line = f"  [Book {book_number}] {one_line(line)}"
            print(line, file=self.stream, flush=True)

    def queue(self, key, index, total, filename, book_number=None):
        pass

    def start(self, key):
        pass

    def stage(self, key, stage):
        pass

    def complete(self, key, index, total, filename, action, reason="", book_number=None):
        with self.lock:
            display_book = (book_number if book_number is not None and
                            book_number != self.current_book else None)
            print(format_chapter_line(index, total, filename, action, reason, display_book),
                  file=self.stream, flush=True)


def format_chapter_line(index, total, filename, action, reason="", book_number=None):
    width = len(str(total))
    book = f"Book {book_number} " if book_number is not None else ""
    line = f"  [{book}{index:>{width}}/{total}] {filename:<40}  {action:<10}"
    if reason:
        line += f" ({one_line(reason)})"
    return line.rstrip()


def chapter_line(index, total, filename, action, reason="", emit=None):
    line = format_chapter_line(index, total, filename, action, reason)
    if emit is None:
        print(line, flush=True)
    else:
        emit(line)


def run_chapter_jobs(items, process, report, jobs, stop_event, capacity=None, scheduled=None):
    """Start the next items as slots open, and report each completed result."""
    if jobs == 1 or len(items) < 2:
        for item in items:
            if stop_event.is_set():
                break
            if scheduled is not None:
                scheduled(item)
            try:
                outcome = process(item)
            except KeyboardInterrupt:
                report(item, ChapterOutcome("CANCELLED"))
                raise
            report(item, outcome)
        return
    with ThreadPoolExecutor(max_workers=jobs) as executor:
        pending = {}
        next_submit = 0

        def fill_slots():
            nonlocal next_submit
            available = min(jobs, max(1, capacity() if capacity is not None else jobs))
            while (next_submit < len(items) and len(pending) < available
                   and not stop_event.is_set()):
                index = next_submit
                next_submit += 1
                if scheduled is not None:
                    scheduled(items[index])
                pending[executor.submit(process, items[index])] = index

        try:
            fill_slots()
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    index = pending.pop(future)
                    try:
                        outcome = future.result()
                    except KeyboardInterrupt:
                        report(items[index], ChapterOutcome("CANCELLED"))
                        raise
                    report(items[index], outcome)
                fill_slots()
        except KeyboardInterrupt:
            stop_event.set()
            for future in pending:
                future.cancel()
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    index = pending.pop(future)
                    if future.cancelled():
                        report(items[index], ChapterOutcome("CANCELLED"))
                        continue
                    try:
                        outcome = future.result()
                    except KeyboardInterrupt:
                        report(items[index], ChapterOutcome("CANCELLED"))
                        continue
                    report(items[index], outcome)
            raise


def run_chapters(chapters, details, process, report, jobs, stop_event, limiter=None,
                 scheduled=None):
    """Settle cover placement before running independent remaining chapters."""
    remaining_start = 0
    if details["cover_index"] is not None:
        for remaining_start, chapter in enumerate(chapters, 1):
            details["cover_chapter_index"] = chapter["index"]
            if scheduled is not None:
                scheduled(chapter)
            try:
                outcome = process(chapter)
            except KeyboardInterrupt:
                report(chapter, ChapterOutcome("CANCELLED"))
                raise
            report(chapter, outcome)
            if outcome.action != "FAILED":
                break
    capacity = limiter.current_limit if isinstance(limiter, AdaptiveJobs) else None
    run_chapter_jobs(chapters[remaining_start:], process, report, jobs, stop_event,
                     capacity, scheduled)


def print_summary(stats, interrupted=False, dry_run=False):
    if dry_run:
        print(f"\nSummary: {stats.books} book(s), {stats.kept} kept, "
              f"{stats.would_create} would create, {stats.would_reencode} would re-encode, "
              f"{stats.would_remove} would remove, {stats.failed} failed (dry run)"
              f"{' (interrupted)' if interrupted else ''}.")
    else:
        print(f"\nSummary: {stats.books} book(s), {stats.kept} kept, "
              f"{stats.created} created, {stats.reencoded} re-encoded, {stats.removed} removed, "
              f"{stats.failed} failed{' (interrupted)' if interrupted else ''}.")
    if stats.error_count:
        print(f"Errors (showing first {len(stats.errors)} of {stats.error_count}):")
        number_width = len(str(min(stats.error_count, 20)))
        for number, (description, path) in enumerate(stats.errors, 1):
            print(f"  {number:>{number_width}}. {description:<30} - {path}")
        omitted = stats.error_count - len(stats.errors)
        if omitted:
            print(f"  {omitted} additional error(s) omitted.")


def truncate_utf8(text, limit):
    """Limit UTF-8 bytes without cutting a base character from its marks."""
    result = []
    used = 0
    cluster = ""
    for char in text:
        if unicodedata.category(char).startswith("M") and cluster:
            cluster += char
            continue
        if cluster:
            size = len(cluster.encode("utf-8"))
            if used + size > limit:
                break
            result.append(cluster)
            used += size
        cluster = char
    if cluster and used + len(cluster.encode("utf-8")) <= limit:
        result.append(cluster)
    return "".join(result)


def clean_tag(value, limit=MAX_TAG_BYTES):
    """Keep readable metadata while removing controls and invalid Unicode."""
    value = unicodedata.normalize("NFC", str(value)[:4096])
    cleaned = "".join(" " if unicodedata.category(char).startswith("C") or char == "\ufffd"
                      else char for char in value)
    return truncate_utf8(re.sub(r"\s+", " ", cleaned).strip(), limit).strip()


def clean_chapter_title(value, index):
    """Keep ordinary titles intact, repairing only unsafe display text."""
    fallback = f"Chapter {index}"
    if value is None or not str(value).strip():
        return fallback
    original = str(value)

    def unsafe(char):
        category = unicodedata.category(char)
        return (category in {"Cc", "Cs", "Cn", "Zl", "Zp"} or
                (category == "Cf" and char not in {"\u200c", "\u200d"}) or
                char == "\ufffd")

    cleaned = "".join(
        " " if unsafe(char) else char for char in original
    )
    if cleaned != original:
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = truncate_utf8(cleaned, MAX_CHAPTER_TAG_BYTES)
    return cleaned or fallback


def safe_filename(name):
    """Fold titles to ASCII so chapter paths are portable across SMB filesystems."""
    name = unicodedata.normalize("NFKD", str(name)[:4096])
    output = []
    for char in name:
        if char.isascii() and (char.isalnum() or char == "_"):
            output.append(char)
        elif char in ASCII_FOLDS:
            output.append(ASCII_FOLDS[char])
        elif unicodedata.category(char).startswith("M"):
            continue
        else:
            output.append("-")
    stem = "".join(output)
    stem = re.sub(r"-+", "-", stem).strip("-_")
    return truncate_utf8(stem, MAX_CHAPTER_STEM_BYTES).strip("-_") or "Untitled"


def tags_from(item):
    return {str(key).lower(): str(value) for key, value in item.get("tags", {}).items()}


def positive_int(value):
    try:
        number = int(value)
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None


def probe_audiobook(source):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_chapters",
         "-show_format", "-of", "json",
         str(source)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def first_audio_stream(metadata):
    streams = metadata.get("streams", [])
    audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), None)
    if audio is None and streams and all("codec_type" not in stream for stream in streams):
        audio = streams[0]  # Older mocked metadata omits codec_type.
    if audio is None:
        raise ValueError("No readable audio stream found in the input file.")
    return audio


def select_encoding_settings(metadata):
    audio = first_audio_stream(metadata)
    codec = str(audio.get("codec_name") or "unknown").lower()
    profile = str(audio.get("profile") or "").lower()
    source_rate = positive_int(audio.get("sample_rate"))
    source_channels = positive_int(audio.get("channels"))
    if source_rate is None or source_channels is None:
        raise ValueError("FFprobe did not report a valid sample rate and channel count.")

    source_bitrate = positive_int(audio.get("bit_rate"))
    if source_bitrate is None:
        source_bitrate = positive_int(metadata.get("format", {}).get("bit_rate"))
    source_kbps = source_bitrate / 1000 if source_bitrate else None

    sample_rate = min(SUPPORTED_RATES, key=lambda rate: abs(rate - source_rate))
    channels = min(source_channels, 2)
    lossless = codec in {"alac", "flac", "wavpack", "ape", "truehd"} or codec.startswith("pcm_")

    if lossless:
        target_kbps = None
    else:
        if source_kbps is None:
            desired_kbps = 96 if channels == 1 else 160
        elif codec == "aac" and ("he-aac" in profile or "he aac" in profile):
            desired_kbps = source_kbps * 2
        elif codec == "mp3":
            desired_kbps = source_kbps * 1.25
        else:
            desired_kbps = source_kbps * 1.5

        allowed = MPEG1_BITRATES if sample_rate >= 32000 else MPEG2_BITRATES
        minimum = 32 if channels == 1 else 64
        allowed = tuple(bitrate for bitrate in allowed if bitrate >= minimum)
        target_kbps = min(allowed, key=lambda bitrate: (abs(bitrate - desired_kbps), -bitrate))

    policy = {
        "schema": ENCODING_VERSION,
        "codec": "libmp3lame",
        "mode": "vbr" if target_kbps is None else "abr",
        "bitrate": target_kbps,
        "sample_rate": sample_rate,
        "channels": channels,
        "channel_mode": "mono" if channels == 1 else "joint_stereo",
        "vbr_quality": 2 if target_kbps is None else None,
        "compression_level": 5,
    }
    return {
        "source_codec": codec,
        "source_profile": profile,
        "source_bitrate": source_kbps,
        "source_rate": source_rate,
        "source_channels": source_channels,
        "policy": policy,
    }


def normalize_policy(value):
    """Reject incomplete or inconsistent tags before comparing policy values."""
    if isinstance(value, str):
        def unique_keys(pairs):
            result = {}
            for key, item in pairs:
                if key in result:
                    raise ValueError("Duplicate encoding policy key")
                result[key] = item
            return result
        value = json.loads(value, object_pairs_hook=unique_keys)
    if not isinstance(value, dict) or set(value) != POLICY_KEYS:
        raise ValueError("Invalid encoding policy tag")
    if type(value["schema"]) is not int or value["schema"] != ENCODING_VERSION:
        raise ValueError("Invalid encoding policy tag")
    if value["codec"] != "libmp3lame" or value["mode"] not in {"abr", "vbr"}:
        raise ValueError("Invalid encoding policy tag")
    if type(value["sample_rate"]) is not int or value["sample_rate"] not in SUPPORTED_RATES:
        raise ValueError("Invalid encoding policy tag")
    if type(value["channels"]) is not int or value["channels"] not in (1, 2):
        raise ValueError("Invalid encoding policy tag")
    if value["channel_mode"] != ("mono" if value["channels"] == 1 else "joint_stereo"):
        raise ValueError("Invalid encoding policy tag")
    if type(value["compression_level"]) is not int or not 0 <= value["compression_level"] <= 9:
        raise ValueError("Invalid encoding policy tag")
    allowed = MPEG1_BITRATES if value["sample_rate"] >= 32000 else MPEG2_BITRATES
    if value["mode"] == "abr":
        if type(value["bitrate"]) is not int or value["bitrate"] not in allowed or value["vbr_quality"] is not None:
            raise ValueError("Invalid encoding policy tag")
    elif value["bitrate"] is not None or type(value["vbr_quality"]) is not int or not 0 <= value["vbr_quality"] <= 9:
        raise ValueError("Invalid encoding policy tag")
    return value


def policy_json(policy):
    return json.dumps(normalize_policy(policy), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def convert_chapter(source, destination, chapter, details, overwrite=True, stage=None):
    """Encode and validate in the destination volume before atomic publication."""
    policy = normalize_policy(details["settings"]["policy"])
    include_cover = (details.get("cover_index") is not None and
                     chapter["index"] == details.get("cover_chapter_index"))
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", str(chapter["start"]), "-i", str(source),
    ]
    if include_cover:
        cmd += ["-i", str(source)]  # Unseeked input keeps the attached picture.
    cmd += [
        "-t", str(chapter["duration"]), "-map", "0:a:0", "-sn", "-dn",
        "-map_metadata", "-1",
        "-map_metadata:s:a:0", "-1", "-map_chapters", "-1",
        "-c:a", policy["codec"], "-ac", str(policy["channels"]),
        "-ar", str(policy["sample_rate"]),
        "-compression_level", str(policy["compression_level"]),
    ]
    if include_cover:
        cmd += ["-map", f"1:{details['cover_index']}",
                "-map_metadata:s:v:0", "-1",
                "-c:v", "copy" if details["cover_codec"] in {"mjpeg", "png"} else "png",
                "-disposition:v:0", "attached_pic",
                "-metadata:s:v:0", "title=Album cover",
                "-metadata:s:v:0", "comment=Cover (front)"]
    else:
        cmd += ["-vn"]
    if policy["channels"] == 2:
        cmd += ["-joint_stereo", "1"]
    if policy["mode"] == "abr":
        cmd += ["-abr", "1", "-b:a", f"{policy['bitrate']}k"]
    else:
        cmd += ["-q:a", str(policy["vbr_quality"])]
    cmd += ["-id3v2_version", "3", "-write_id3v1", "0",
            "-metadata", f"title={chapter['title']}",
            "-metadata", f"track={chapter['index']}/{details['total']}",
            "-metadata", f"album={details['album']}",
            "-metadata", f"artist={details['artist']}",
            "-metadata", f"ENCODING_POLICY={policy_json(policy)}"]
    if details["year"] and re.fullmatch(r"[1-9]\d{0,3}", details["year"]):
        cmd += ["-metadata", f"date={details['year']}"]
    if details["genre"]:
        cmd += ["-metadata", f"genre={details['genre']}"]
    for key, value in details.get("extra_tags", {}).items():
        cmd += ["-metadata", f"{key}={value}"]
    with tempfile.TemporaryDirectory(prefix=".m4b_to_mp3-", dir=destination.parent) as workdir:
        staged = Path(workdir) / destination.name
        if stage is not None:
            stage("Encoding")
        result = subprocess.run(cmd + ["-f", "mp3", str(staged)], capture_output=True, text=True)
        if result.returncode:
            raise ProcessingError(f"FFmpeg exited with code {result.returncode}", result.stderr)
        diagnostics = []
        if stage is not None:
            stage("Validating")
            valid, reason = validate_mp3(staged, chapter, details, diagnostics=diagnostics,
                                         stage=stage)
        else:
            valid, reason = validate_mp3(staged, chapter, details, diagnostics=diagnostics)
        if not valid:
            raise ProcessingError(f"New MP3 failed validation: {reason}",
                                  "\n".join(part for part in (result.stderr, *diagnostics) if part))
        if stage is not None:
            stage("Publishing")
        try:
            published = publish_mp3(staged, destination, overwrite)
        except FileNotFoundError as error:
            raise ProcessingError("MP3 publication failed: file or output folder missing",
                                  str(error)) from error
        if not published:
            raise ProcessingError("Unable to replace file")


def publish_mp3(temporary_mp3, destination, overwrite):
    """Move a finished MP3 into place, including on shares without hard links."""
    if overwrite:
        os.replace(temporary_mp3, destination)
        return True

    try:
        os.link(temporary_mp3, destination)  # Atomic no-overwrite where supported.
        return True
    except FileExistsError:
        return False
    except OSError as error:
        if error.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            raise

    # macOS SMB commonly rejects hard links. Rename within the same share
    # still publishes the completed file without copying it through /tmp.
    # Recheck existence because ordinary rename can replace an existing file.
    if os.path.lexists(destination):
        return False
    os.rename(temporary_mp3, destination)
    return True


def chapter_plan(chapters):
    """Return the expected name, title, and timing for every valid chapter."""
    total = len(chapters)
    digits = max(2, len(str(total)))
    planned = []
    for index, chapter in enumerate(chapters, 1):
        original_title = tags_from(chapter).get("title")
        title = clean_chapter_title(original_title, index)
        item = {"index": index, "title": title,
                "filename": f"{index:0{digits}d}-{safe_filename(title)}.mp3"}
        if title != original_title and original_title and original_title.strip():
            item["title_cleaned"] = True
        try:
            start = Decimal(str(chapter["start_time"]))
            end = Decimal(str(chapter["end_time"]))
            duration = end - start
            if not start.is_finite() or not duration.is_finite() or start < 0 or duration <= 0:
                raise InvalidOperation
            item.update(start=start, duration=duration)
        except (KeyError, InvalidOperation):
            item.setdefault("error", "Invalid chapter timestamps")
        planned.append(item)
    return planned


def book_details(source):
    metadata = probe_audiobook(source)
    chapters = metadata.get("chapters", [])
    if not chapters:
        raise ValueError("No embedded chapters found in the input file.")
    settings = select_encoding_settings(metadata)
    audio = first_audio_stream(metadata)
    tags = tags_from(metadata.get("format", {}))
    for key, value in tags_from(audio).items():
        tags.setdefault(key, value)
    cover = next((stream for stream in metadata.get("streams", [])
                  if stream.get("codec_type") == "video" and
                  stream.get("disposition", {}).get("attached_pic") == 1 and
                  isinstance(stream.get("index"), int)), None)
    extra_tags = {key: clean_tag(tags[key]) for key in COPY_SOURCE_TAGS if tags.get(key)}
    language = extra_tags.get("language", "")
    if not re.fullmatch(r"[A-Za-z]{3}(?:,[A-Za-z]{3})*", language) or language.lower() == "und":
        extra_tags.pop("language", None)
    year = (tags.get("date") or tags.get("year") or "")[:4]
    planned = chapter_plan(chapters)
    first_valid = next((chapter["index"] for chapter in planned if "error" not in chapter), None)
    return {
        "chapters": planned,
        "total": len(chapters),
        "settings": settings,
        "album": clean_tag(tags.get("album") or tags.get("title") or source.stem) or "Unknown Book",
        "artist": clean_tag(tags.get("artist") or tags.get("album_artist") or tags.get("author") or ""),
        "year": year if re.fullmatch(r"[1-9]\d{0,3}", year) else "",
        "genre": clean_tag(tags.get("genre") or ""),
        "extra_tags": {key: value for key, value in extra_tags.items() if value},
        "cover_index": cover["index"] if cover else None,
        "cover_codec": cover.get("codec_name") if cover else None,
        "cover_chapter_index": first_valid,
    }


def file_signature(path):
    stat = path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def source_signature(source):
    return {"name": source.name, **file_signature(source)}


def encoding_signature(settings):
    return settings["policy"]


def read_manifest(output):
    try:
        with (output / MANIFEST_NAME).open(encoding="utf-8") as file:
            manifest = json.load(file)
            return manifest if isinstance(manifest, dict) else None
    except (FileNotFoundError, OSError, ValueError):
        return None


def write_manifest(output, manifest):
    """Replace the sync record only after the book has been fully checked."""
    path = output / MANIFEST_NAME
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", prefix=".m4b_to_mp3_sync-",
                                         suffix=".tmp", dir=output, delete=False) as file:
            temporary = Path(file.name)
            json.dump(manifest, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def validate_mp3(path, chapter, details, decode=True, diagnostics=None, stage=None):
    """Check MP3 structure, duration, tags, policy, and optionally full decoding."""
    if not path.is_file() or path.stat().st_size == 0:
        return False, "missing or empty"
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format",
             "-of", "json", str(path)],
            capture_output=True, text=True, check=True,
        )
        probe = json.loads(result.stdout)
        audio = first_audio_stream(probe)
        format_info = probe["format"]
        if audio.get("codec_name") != "mp3":
            return False, "audio codec is not MP3"
        attached = [stream for stream in probe["streams"]
                    if stream.get("codec_type") == "video" and
                    stream.get("disposition", {}).get("attached_pic") == 1]
        expect_cover = (details.get("cover_index") is not None and
                        chapter["index"] == details.get("cover_chapter_index"))
        if expect_cover and not attached:
            return False, "cover art missing"
        if not expect_cover and attached:
            return False, "unexpected cover art"
        settings = details["settings"]
        duration = float(format_info.get("duration") or audio.get("duration"))
        expected = float(chapter["duration"])
        if abs(duration - expected) > max(0.12, expected * 0.001):
            return False, "duration mismatch"

        tags = tags_from(format_info)
        raw_policy = tags.get(POLICY_TAG)
        if raw_policy is None:
            return False, "policy tag missing"
        try:
            actual_policy = normalize_policy(raw_policy)
        except (ValueError, TypeError):
            return False, "policy tag malformed"
        if actual_policy != normalize_policy(settings["policy"]):
            return False, "encoding policy differs"
        for key, expected_value in (
            ("title", chapter["title"]),
            ("track", f"{chapter['index']}/{details['total']}"),
            ("album", details["album"]),
            ("artist", details["artist"]),
            ("genre", details.get("genre", "")),
            ("date", details.get("year", "")),
            *details.get("extra_tags", {}).items(),
        ):
            if tags.get(key, "") != expected_value:
                return False, f"{key} tag differs"
        allowed_tags = {"title", "track", "album", "artist", "genre", "date",
                        POLICY_TAG, "encoder", *details.get("extra_tags", {})}
        if set(tags) - allowed_tags:
            return False, "unexpected metadata tag"

        if decode:
            if stage is not None:
                stage("Decoding")
            decoded = subprocess.run(
                ["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", str(path),
                 "-map", "0:a:0", "-f", "null", "-"],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            if decoded.returncode:
                if diagnostics is not None:
                    diagnostics.append(decoded.stderr)
                return False, f"decode failed (FFmpeg exit {decoded.returncode})"
            if expect_cover:
                if stage is not None:
                    stage("Validating")
                decoded_cover = subprocess.run(
                    ["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", str(path),
                     "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                )
                if decoded_cover.returncode:
                    if diagnostics is not None:
                        diagnostics.append(decoded_cover.stderr)
                    return False, f"cover art decode failed (FFmpeg exit {decoded_cover.returncode})"
        return True, "healthy"
    except (subprocess.CalledProcessError, json.JSONDecodeError, IndexError,
            KeyError, TypeError, ValueError, OSError) as error:
        if diagnostics is not None:
            diagnostics.append(getattr(error, "stderr", "") or str(error))
        return False, "could not inspect MP3"


def sync_chapter(source, output, chapter, details, recorded_files, current_source,
                 source_changed, fast_cache, no_manifest, force, verify, dry_run,
                 stage=None):
    """Inspect and, if needed, publish one chapter without changing run statistics."""
    if chapter.get("error"):
        error = ProcessingError(chapter["error"])
        return ChapterOutcome("FAILED", error_description(error), error=error)
    destination = output / chapter["filename"]
    reason = ""
    diagnostics = []
    try:
        exists = os.path.lexists(destination)
        signature = file_signature(destination) if destination.is_file() else None
        healthy = False
        if exists and signature is None:
            reason = "missing or unreadable"
        elif signature and not force and not source_changed:
            if no_manifest and current_source["mtime_ns"] > signature["mtime_ns"]:
                reason = "source is newer"
            else:
                decode = not (fast_cache and recorded_files.get(chapter["filename"]) == signature)
                if stage is not None:
                    healthy, reason = validate_mp3(destination, chapter, details, decode=decode,
                                                   diagnostics=diagnostics, stage=stage)
                else:
                    healthy, reason = validate_mp3(destination, chapter, details, decode=decode,
                                                   diagnostics=diagnostics)
                if verify and healthy:
                    reason = ""
        elif force and exists:
            reason = "forced by --overwrite"
        elif source_changed and exists:
            reason = "source changed"
        if healthy:
            return ChapterOutcome("KEEP", signature=signature,
                                  work_kind="verify" if decode else "check")
        action = "RE-ENCODE" if exists else "CREATE"
        if chapter.get("title_cleaned"):
            reason = f"{reason}; title metadata cleaned" if reason else "title metadata cleaned"
        if dry_run:
            return ChapterOutcome(action, f"dry run; {reason}" if reason else "dry run",
                                  work_kind="check")
        if stage is not None:
            convert_chapter(source, destination, chapter, details, overwrite=True, stage=stage)
        else:
            convert_chapter(source, destination, chapter, details, overwrite=True)
        return ChapterOutcome(action, reason, signature=file_signature(destination),
                              work_kind="encode")
    except (ProcessingError, subprocess.CalledProcessError, ValueError, RuntimeError, OSError) as error:
        description = error_description(error)
        if diagnostics and not getattr(error, "details", ""):
            error = ProcessingError(description, "\n".join(diagnostics))
        return ChapterOutcome("FAILED", description, error=error)


def sync_book(source, force=False, verify=False, dry_run=False, stats=None, verbose=False,
              jobs=None, limiter=None, stop_event=None, progress=None, book_number=None):
    stats = stats if stats is not None else RunStats()
    output = source.parent / source.stem
    details = book_details(source)
    if output.exists() and not output.is_dir():
        raise ValueError(f"Output path is not a directory: {output}")
    if not dry_run:
        output.mkdir(parents=True, exist_ok=True)
    old = read_manifest(output)
    current_source = source_signature(source)
    current_encoding = encoding_signature(details["settings"])
    source_changed = bool(old and old.get("source") != current_source)
    fast_cache = bool(old and not source_changed and not verify and not force)
    recorded_files = old.get("files", {}) if old else {}
    if not isinstance(recorded_files, dict):
        recorded_files = {}
    new_files = {}
    expected_names = {chapter["filename"] for chapter in details["chapters"]}
    planned = 0
    book_failed = False
    jobs = default_jobs() if jobs is None else jobs
    stop_event = stop_event if stop_event is not None else threading.Event()
    tickets = {}
    ticket_lock = threading.Lock()

    def output_line(line):
        if progress is None:
            print(line, flush=True)
        else:
            progress.emit(line, book_number)

    if book_number is None:
        output_line(f"\nBook: {book_label(source)} ({details['total']} chapters)")
    elif progress is None:
        print(f"\nBook {book_number}: {book_label(source)} ({details['total']} chapters)",
              flush=True)
    else:
        progress.book_header(book_number, book_label(source), details["total"])
    if dry_run:
        output_line(f"  Output: {output}")
    if dry_run and not output.exists():
        output_line(f"  Would create output folder: {output}")

    def scheduled(chapter):
        if progress is not None:
            progress.queue((str(source), chapter["index"]), chapter["index"],
                           details["total"], chapter["filename"], book_number)
        if isinstance(limiter, AdaptiveJobs):
            ticket = limiter.reserve()
            with ticket_lock:
                tickets[chapter["index"]] = ticket

    def process(chapter):
        with ticket_lock:
            ticket = tickets.pop(chapter["index"], None)
        def work():
            if progress is None or isinstance(progress, PlainProgress):
                return sync_chapter(source, output, chapter, details, recorded_files,
                                    current_source, source_changed, fast_cache, old is None,
                                    force, verify, dry_run)
            key = (str(source), chapter["index"])
            progress.start(key)
            return sync_chapter(source, output, chapter, details, recorded_files,
                                current_source, source_changed, fast_cache, old is None,
                                force, verify, dry_run,
                                stage=lambda name: progress.stage(key, name))
        return run_limited(limiter, stop_event, work,
                           lambda outcome: chapter_measure(chapter, outcome), ticket)

    def report(chapter, outcome):
        nonlocal planned, book_failed
        if outcome.action == "CANCELLED":
            book_failed = True
            with ticket_lock:
                ticket = tickets.pop(chapter["index"], None)
            if ticket is not None:
                limiter.cancel(ticket)
            if progress is not None:
                progress.complete((str(source), chapter["index"]), chapter["index"],
                                  details["total"], chapter["filename"], "CANCELLED",
                                  book_number=book_number)
            return
        if outcome.action == "FAILED":
            book_failed = True
            stats.record_error(f"{book_label(source)}/{chapter['filename']}", outcome.error,
                               verbose)
        elif outcome.action == "KEEP":
            stats.kept += 1
            new_files[chapter["filename"]] = outcome.signature
        else:
            planned += 1
            if dry_run:
                if outcome.action == "CREATE":
                    stats.would_create += 1
                else:
                    stats.would_reencode += 1
            else:
                if outcome.action == "CREATE":
                    stats.created += 1
                else:
                    stats.reencoded += 1
                new_files[chapter["filename"]] = outcome.signature
        if progress is None:
            chapter_line(chapter["index"], details["total"], chapter["filename"],
                         outcome.action, outcome.reason)
        else:
            progress.complete((str(source), chapter["index"]), chapter["index"],
                              details["total"], chapter["filename"], outcome.action,
                              outcome.reason, book_number)

    try:
        run_chapters(details["chapters"], details, process, report, jobs, stop_event,
                     limiter, scheduled if progress is not None or
                     isinstance(limiter, AdaptiveJobs) else None)
    finally:
        with ticket_lock:
            remaining_tickets = list(tickets.values())
            tickets.clear()
        for ticket in remaining_tickets:
            limiter.cancel(ticket)

    if stop_event.is_set():
        book_failed = True

    if source_signature(source) != current_source:
        raise ProcessingError("Source changed during conversion")
    # A numbered MP3 in this output folder is a generated chapter, including
    # output from versions without a usable sync record. Keep other files.
    if not book_failed and output.is_dir():
        for obsolete in sorted(output.iterdir()):
            if (obsolete.name in expected_names or
                    not GENERATED_CHAPTER_RE.fullmatch(obsolete.name) or
                    not (obsolete.is_file() or obsolete.is_symlink())):
                continue
            if dry_run:
                stats.would_remove += 1
                output_line(f"  Would remove obsolete chapter: {obsolete.name}")
            else:
                obsolete.unlink()
                stats.removed += 1
                output_line(f"  Removed obsolete chapter: {obsolete.name}")
    new_manifest = {"source": current_source, "encoding": current_encoding,
                    "files": new_files}
    if dry_run:
        if old != new_manifest:
            output_line(f"  Would update sync record: {output / MANIFEST_NAME}")
        else:
            output_line("  Sync record unchanged")
        output_line(f"  Dry run: {planned} chapter(s) would be created or re-encoded")
    else:
        if not book_failed and old != new_manifest:
            write_manifest(output, new_manifest)
        if book_failed:
            status = "interrupted" if stop_event.is_set() else "had chapter errors"
            output_line(f"  Book {status}; sync record was not updated")
    return planned


def discover_sources(root):
    """Use files in one book directory, or files one level below a library."""
    if not root.is_dir():
        raise ValueError(f"Sync directory not found: {root}")
    direct_sources = sorted(source for source in root.iterdir()
                            if source.is_file() and source.suffix.lower() in {".m4b", ".mp4b"})
    return direct_sources or [source for book_dir in sorted(root.iterdir())
                              if book_dir.is_dir() and not book_dir.is_symlink()
                              for source in sorted(book_dir.iterdir())
                              if source.is_file() and source.suffix.lower() in {".m4b", ".mp4b"}]


def sync_library(root, force=False, verify=False, dry_run=False, stats=None, verbose=False,
                 jobs=None, limiter=None, progress=None):
    stats = stats if stats is not None else RunStats()
    sources = discover_sources(root)
    if not sources:
        message = "No M4B/MP4B books found here or in immediate book subdirectories."
        if progress is None:
            print(message)
        else:
            progress.emit(message)
        return
    output_counts = {}
    for source in sources:
        output_key = str(source.parent / source.stem).casefold()
        output_counts[output_key] = output_counts.get(output_key, 0) + 1
    jobs = default_jobs() if jobs is None else jobs
    limiter = limiter if limiter is not None else FixedJobs(jobs)
    output = progress if progress is not None else PlainProgress(sys.stdout)
    stop_event = threading.Event()

    def process_book(source, number):
        book_stats = RunStats(defer_details=stats.defer_details)
        try:
            sync_book(source, force=force, verify=verify, dry_run=dry_run,
                      stats=book_stats, verbose=verbose, jobs=jobs, limiter=limiter,
                      stop_event=stop_event, progress=output, book_number=number)
        except KeyboardInterrupt:
            stop_event.set()
            return book_stats, True
        except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError,
                RuntimeError, OSError) as error:
            description = error_description(error)
            line = f"  FAILED ({description}) - {book_label(source)}"
            output.emit(line, number)
            book_stats.record_error(book_label(source), error, verbose)
        return book_stats, False

    pending = {}
    next_source = 0

    def fill_books(executor):
        nonlocal next_source
        while (next_source < len(sources) and len(pending) < min(2, jobs)
               and not stop_event.is_set()):
            source = sources[next_source]
            number = next_source + 1
            next_source += 1
            stats.books += 1
            if output_counts[str(source.parent / source.stem).casefold()] > 1:
                error = ProcessingError("Multiple source books share the same output folder")
                output.emit(f"  FAILED ({error}) - {book_label(source)}", number)
                stats.record_error(book_label(source), error, verbose)
                continue
            pending[executor.submit(process_book, source, number)] = number

    with ThreadPoolExecutor(max_workers=min(2, jobs)) as executor:
        try:
            fill_books(executor)
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    pending.pop(future)
                    book_stats, interrupted = future.result()
                    stats.absorb(book_stats)
                    if interrupted:
                        raise KeyboardInterrupt
                fill_books(executor)
        except KeyboardInterrupt:
            stop_event.set()
            for future in pending:
                future.cancel()
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    pending.pop(future)
                    if not future.cancelled():
                        book_stats, _interrupted = future.result()
                        stats.absorb(book_stats)
            raise
    return stats


def single_chapter(source, output, chapter, details, force, dry_run, stage=None):
    """Convert one chapter for direct input-file mode."""
    if chapter.get("error"):
        error = ProcessingError(chapter["error"])
        return ChapterOutcome("FAILED", error_description(error), error=error)
    destination = output / chapter["filename"]
    try:
        exists = os.path.lexists(destination)
        if exists and not force:
            return ChapterOutcome("KEEP")
        action = "RE-ENCODE" if exists else "CREATE"
        reason = "title metadata cleaned" if chapter.get("title_cleaned") else ""
        if dry_run:
            return ChapterOutcome(action, f"dry run; {reason}" if reason else "dry run",
                                  work_kind="check")
        if stage is not None:
            convert_chapter(source, destination, chapter, details, overwrite=True, stage=stage)
        else:
            convert_chapter(source, destination, chapter, details, overwrite=True)
        return ChapterOutcome(action, reason, work_kind="encode")
    except (ProcessingError, subprocess.CalledProcessError, ValueError, RuntimeError, OSError) as error:
        return ChapterOutcome("FAILED", error_description(error), error=error)


def convert_single(source, output, force=False, dry_run=False, stats=None, verbose=False,
                   jobs=None, limiter=None, progress=None):
    stats = stats if stats is not None else RunStats()
    stats.books += 1
    details = book_details(source)
    if output.exists() and not output.is_dir():
        raise ValueError(f"Output path is not a directory: {output}")
    if not dry_run:
        output.mkdir(parents=True, exist_ok=True)
    emit = progress.emit if progress is not None else lambda line: print(line, flush=True)
    emit(f"\nBook: {book_label(source)} ({details['total']} chapters)")
    if dry_run and not output.exists():
        emit(f"  Would create output folder: {output}")
    jobs = default_jobs() if jobs is None else jobs
    stop_event = threading.Event()
    tickets = {}
    ticket_lock = threading.Lock()

    def scheduled(chapter):
        if progress is not None:
            progress.queue((str(source), chapter["index"]), chapter["index"],
                           details["total"], chapter["filename"])
        if isinstance(limiter, AdaptiveJobs):
            ticket = limiter.reserve()
            with ticket_lock:
                tickets[chapter["index"]] = ticket

    def process(chapter):
        with ticket_lock:
            ticket = tickets.pop(chapter["index"], None)
        def work():
            if progress is None:
                return single_chapter(source, output, chapter, details, force, dry_run)
            key = (str(source), chapter["index"])
            progress.start(key)
            return single_chapter(source, output, chapter, details, force, dry_run,
                                  stage=lambda name: progress.stage(key, name))
        return run_limited(limiter, stop_event, work,
                           lambda outcome: chapter_measure(chapter, outcome), ticket)

    def report(chapter, outcome):
        if outcome.action == "CANCELLED":
            with ticket_lock:
                ticket = tickets.pop(chapter["index"], None)
            if ticket is not None:
                limiter.cancel(ticket)
            if progress is not None:
                progress.complete((str(source), chapter["index"]), chapter["index"],
                                  details["total"], chapter["filename"], "CANCELLED")
            return
        if outcome.action == "FAILED":
            stats.record_error(f"{book_label(source)}/{chapter['filename']}", outcome.error,
                               verbose)
        elif outcome.action == "KEEP":
            stats.kept += 1
        elif dry_run:
            if outcome.action == "CREATE":
                stats.would_create += 1
            else:
                stats.would_reencode += 1
        elif outcome.action == "CREATE":
            stats.created += 1
        else:
            stats.reencoded += 1
        if progress is None:
            chapter_line(chapter["index"], details["total"], chapter["filename"],
                         outcome.action, outcome.reason)
        else:
            progress.complete((str(source), chapter["index"]), chapter["index"],
                              details["total"], chapter["filename"], outcome.action,
                              outcome.reason)

    try:
        run_chapters(details["chapters"], details, process, report, jobs, stop_event,
                     limiter, scheduled if progress is not None or
                     isinstance(limiter, AdaptiveJobs) else None)
    finally:
        with ticket_lock:
            remaining_tickets = list(tickets.values())
            tickets.clear()
        for ticket in remaining_tickets:
            limiter.cancel(ticket)
    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(description="Convert one audiobook or sync a library of chapter MP3s")
    parser.add_argument("input", type=Path, help="Audiobook file, or book/library directory with --sync")
    parser.add_argument("-o", "--output", type=Path, help="Output directory (default: input name without extension)")
    parser.add_argument("--sync", action="store_true", help="Sync a book directory or scan one level of a library")
    parser.add_argument("--verify", action="store_true", help="With --sync, fully check every MP3 instead of using the fast record")
    parser.add_argument("--overwrite", action="store_true", help="Replace existing MP3s (with --sync, rebuild every chapter)")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and print planned actions without changing files")
    parser.add_argument("--verbose", action="store_true", help="Show external error details when processing fails")
    parser.add_argument("--jobs", default="auto", metavar="N|auto",
                        help="Fixed chapter job count, or auto tuning (default: auto)")
    parser.add_argument("--max-jobs", "--max_jobs", type=int, metavar="N",
                        help="Ceiling for auto tuning (default: up to 8 logical CPUs)")
    args = parser.parse_args(argv)
    if args.max_jobs is not None and args.max_jobs < 1:
        parser.error("--max-jobs must be at least 1")
    if args.jobs == "auto":
        jobs = args.max_jobs or default_jobs()
        tuner = AdaptiveJobs(jobs)
    else:
        try:
            jobs = int(args.jobs)
        except ValueError:
            parser.error("--jobs must be 'auto' or a positive integer")
        if jobs < 1:
            parser.error("--jobs must be at least 1")
        if args.max_jobs is not None:
            parser.error("--max-jobs is only valid with --jobs auto")
        tuner = None
    if args.sync and args.output:
        parser.error("--output cannot be used with --sync; each book is written beside its M4B file")
    if args.verify and not args.sync:
        parser.error("--verify requires --sync")

    for program in ("ffmpeg", "ffprobe"):
        if shutil.which(program) is None:
            parser.error(f"Missing dependency: {program} (on macOS: brew install ffmpeg)")
    try:
        encoder = subprocess.run(["ffmpeg", "-hide_banner", "-h", "encoder=libmp3lame"],
                                 capture_output=True, text=True)
    except OSError as error:
        parser.error(f"Unable to start FFmpeg: {error}")
    if encoder.returncode or "Encoder libmp3lame" not in encoder.stdout:
        parser.error("FFmpeg does not provide the libmp3lame encoder")

    source = args.input.expanduser().resolve()
    if not args.sync and not source.is_file():
        parser.error(f"Input file not found: {source}")
    if args.sync and not source.is_dir():
        parser.error(f"Sync directory not found: {source}")
    output = args.output.expanduser().resolve() if args.output else source.parent / source.stem
    if not args.sync and output.exists() and not output.is_dir():
        parser.error(f"Output path is not a directory: {output}")
    progress = (LiveProgress(sys.stdout) if sys.stdout.isatty() and
                os.environ.get("TERM") != "dumb" else None)
    stats = RunStats(defer_details=progress is not None)
    interrupted = False
    try:
        if args.sync:
            sync_library(source, force=args.overwrite, verify=args.verify,
                         dry_run=args.dry_run, stats=stats, verbose=args.verbose,
                         jobs=jobs, limiter=tuner, progress=progress)
        else:
            try:
                convert_single(source, output, force=args.overwrite, dry_run=args.dry_run,
                               stats=stats, verbose=args.verbose, jobs=jobs, limiter=tuner,
                               progress=progress)
            except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError,
                    RuntimeError, OSError) as error:
                line = f"  FAILED ({error_description(error)}) - {book_label(source)}"
                if progress is None:
                    print(line, flush=True)
                else:
                    progress.emit(line)
                stats.record_error(book_label(source), error, args.verbose)
    except KeyboardInterrupt:
        interrupted = True
    except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError,
            RuntimeError, OSError) as error:
        line = f"  FAILED ({error_description(error)}) - {source}"
        if progress is None:
            print(line, flush=True)
        else:
            progress.emit(line)
        stats.record_error(str(source), error, args.verbose)
    finally:
        if progress is not None:
            progress.close()
            for detail in stats.detail_lines:
                print(detail, file=sys.stderr)
        if tuner is not None and args.verbose:
            print(f"  Auto jobs: {' -> '.join(map(str, tuner.history))} (cap {jobs})")
        print_summary(stats, interrupted=interrupted, dry_run=args.dry_run)
    return 130 if interrupted else (1 if stats.error_count else 0)


if __name__ == "__main__":
    sys.exit(main())
