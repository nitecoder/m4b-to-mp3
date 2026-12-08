"""Generate small, legal test audiobooks without using a real library."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "m4b_to_mp3.py"
METADATA = Path(__file__).parent / "data" / "book.ffmetadata"


def create_book(library, name, extension=".m4b"):
    book_dir = library / name
    book_dir.mkdir()
    source = book_dir / f"{name}{extension}"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
         "sine=frequency=440:duration=2.4:sample_rate=22050",
         "-f", "ffmetadata", "-i", str(METADATA),
         "-map", "0:a", "-map_metadata", "1", "-c:a", "aac",
         "-b:a", "64k", "-ac", "1", "-f", "mp4", str(source)],
        check=True, capture_output=True, text=True,
    )
    return source


def run_cli(*arguments, env=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *(str(argument) for argument in arguments)],
        capture_output=True, text=True, env=env,
    )


def probe(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)


def snapshot(root):
    """Include contents and timestamps so a dry-run write is detectable."""
    return {
        str(path.relative_to(root)): (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in root.rglob("*") if path.is_file()
    }
