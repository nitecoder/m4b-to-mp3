#!/usr/bin/env python3
"""Convert a readable M4B/MP4B audiobook to one MP3 per embedded chapter.

Requires FFmpeg, FFprobe, and LAME on PATH (on macOS: brew install ffmpeg lame).

Examples:
    python3 m4b_to_mp3.py book.m4b
    python3 m4b_to_mp3.py book.mp4b -o ~/Music/MyBook
    python3 m4b_to_mp3.py book.m4b --overwrite
    python3 m4b_to_mp3.py --sync ~/AudioBooks/LibationsLibrary
    python3 m4b_to_mp3.py --sync ~/AudioBooks/LibationsLibrary/OneBook
    python3 m4b_to_mp3.py --sync ~/AudioBooks/LibationsLibrary --verify
    python3 m4b_to_mp3.py --sync ~/AudioBooks/LibationsLibrary --dry-run

The input must be readable by FFmpeg; this script does not remove DRM.
Sync processes M4B files directly in the supplied book directory, or scans
immediate book subdirectories of a library directory. It writes each book's
MP3s into a folder named after its M4B file and records verified files in a
hidden JSON file so later scans can skip unchanged chapters quickly. Use
--verify to decode and inspect every chapter again.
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
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path


SUPPORTED_RATES = (8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000)
MPEG1_BITRATES = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
MPEG2_BITRATES = (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
MANIFEST_NAME = ".m4b_to_mp3_sync.json"
ENCODING_VERSION = 1


def safe_filename(name):
    """Keep the readable chapter name while removing unsafe path characters."""
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r'[/\\:\x00-\x1f\x7f]', "-", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:180].rstrip(" .") or "Untitled"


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
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_streams", "-show_chapters", "-show_format", "-of", "json",
         str(source)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def select_encoding_settings(metadata):
    streams = metadata.get("streams", [])
    if not streams:
        raise ValueError("No readable audio stream found in the input file.")

    audio = streams[0]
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
        quality_args = ["-V", "2"]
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
        quality_args = ["--abr", str(target_kbps)]

    return {
        "source_codec": codec,
        "source_profile": profile,
        "source_bitrate": source_kbps,
        "source_rate": source_rate,
        "source_channels": source_channels,
        "sample_rate": sample_rate,
        "channels": channels,
        "mode": "m" if channels == 1 else "j",
        "target_bitrate": target_kbps,
        "quality_args": quality_args,
    }


def convert_chapter(source, destination, start, duration, title, track, total,
                    album, artist, year, genre, settings, overwrite):
    """Decode into LAME and publish only after both processes succeed."""
    ffmpeg_cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", str(start), "-i", str(source), "-t", str(duration),
        "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-ac", str(settings["channels"]), "-ar", str(settings["sample_rate"]),
        "-f", "s16le", "-acodec", "pcm_s16le", "-",
    ]
    lame_cmd = [
        "lame", "--silent", "-r", "-s", str(settings["sample_rate"] / 1000),
        "--bitwidth", "16", "--signed", "--little-endian",
        "--resample", str(settings["sample_rate"] / 1000),
        "-m", settings["mode"], *settings["quality_args"],
        "--add-id3v2", "--tt", title, "--tn", f"{track}/{total}",
    ]
    if album:
        lame_cmd += ["--tl", album]
    if artist:
        lame_cmd += ["--ta", artist]
    if year and re.fullmatch(r"[1-9]\d{0,3}", year):
        lame_cmd += ["--ty", year]
    if genre:
        lame_cmd += ["--tg", genre]

    # A temporary directory on the output volume lets publication be atomic.
    with tempfile.TemporaryDirectory(prefix=".m4b_to_mp3-", dir=destination.parent) as workdir:
        temporary_mp3 = Path(workdir) / destination.name
        lame_cmd += ["-", str(temporary_mp3)]
        with tempfile.TemporaryFile() as decoder_errors, tempfile.TemporaryFile() as encoder_errors:
            decoder = subprocess.Popen(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=decoder_errors)
            encoder = None
            try:
                encoder = subprocess.Popen(lame_cmd, stdin=decoder.stdout, stderr=encoder_errors)
                decoder.stdout.close()
                encoder_status = encoder.wait()
                decoder_status = decoder.wait()
            except BaseException:
                if encoder is not None and encoder.poll() is None:
                    encoder.kill()
                    encoder.wait()
                if decoder.poll() is None:
                    decoder.kill()
                decoder.wait()
                raise

            if encoder_status or decoder_status or not temporary_mp3.is_file() or temporary_mp3.stat().st_size == 0:
                decoder_errors.seek(0)
                encoder_errors.seek(0)
                details = (decoder_errors.read() + encoder_errors.read()).decode("utf-8", "replace").strip()
                raise RuntimeError(
                    f"Chapter {track} failed (FFmpeg exit {decoder_status}, "
                    f"LAME exit {encoder_status}). {details[-2000:]}"
                )

        if not publish_mp3(temporary_mp3, destination, overwrite):
            print(f"[{track}/{total}] Exists, skipping: {destination.name}")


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
        title = (tags_from(chapter).get("title") or "").strip() or f"Chapter {index}"
        try:
            start = Decimal(str(chapter["start_time"]))
            end = Decimal(str(chapter["end_time"]))
        except (KeyError, InvalidOperation) as error:
            raise ValueError(f"Chapter {index} has invalid timestamps.") from error
        duration = end - start
        if not start.is_finite() or not duration.is_finite() or start < 0 or duration <= 0:
            print(f"[{index}/{total}] Skipping invalid chapter: {title}")
            continue
        planned.append({
            "index": index,
            "title": title,
            "start": start,
            "duration": duration,
            "filename": f"{index:0{digits}d} - {safe_filename(title)}.mp3",
        })
    if not planned:
        raise ValueError("No chapters have valid timestamps.")
    return planned


def book_details(source):
    metadata = probe_audiobook(source)
    chapters = metadata.get("chapters", [])
    if not chapters:
        raise ValueError("No embedded chapters found in the input file.")
    settings = select_encoding_settings(metadata)
    tags = tags_from(metadata.get("format", {}))
    for key, value in tags_from(metadata["streams"][0]).items():
        tags.setdefault(key, value)
    return {
        "chapters": chapter_plan(chapters),
        "total": len(chapters),
        "settings": settings,
        "album": tags.get("album") or tags.get("title") or source.stem,
        "artist": tags.get("artist") or tags.get("album_artist") or tags.get("author") or "",
        "year": (tags.get("date") or tags.get("year") or "")[:4],
        "genre": tags.get("genre") or "",
    }


def file_signature(path):
    stat = path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def source_signature(source):
    return {"name": source.name, **file_signature(source)}


def encoding_signature(settings):
    return {
        "version": ENCODING_VERSION,
        "sample_rate": settings["sample_rate"],
        "channels": settings["channels"],
        "quality_args": settings["quality_args"],
    }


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


def validate_mp3(path, chapter, details):
    """Check format and metadata, then decode the entire file for damage."""
    if not path.is_file() or path.stat().st_size == 0:
        return False, "missing or empty"
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True, text=True, check=True,
        )
        probe = json.loads(result.stdout)
        audio = probe["streams"][0]
        format_info = probe["format"]
        if audio.get("codec_name") != "mp3":
            return False, "audio codec is not MP3"
        settings = details["settings"]
        if positive_int(audio.get("sample_rate")) != settings["sample_rate"]:
            return False, "sample rate differs"
        if positive_int(audio.get("channels")) != settings["channels"]:
            return False, "channel count differs"

        duration = float(format_info.get("duration") or audio.get("duration"))
        expected = float(chapter["duration"])
        if abs(duration - expected) > max(0.5, expected * 0.001):
            return False, "duration differs or file is incomplete"

        target = settings["target_bitrate"]
        if target is not None:
            actual = positive_int(audio.get("bit_rate")) or positive_int(format_info.get("bit_rate"))
            # LAME ABR can land below its requested average on easy speech,
            # especially for short mono chapters; allow a broad range.
            if actual is None or not target * 0.70 <= actual / 1000 <= target * 1.40:
                return False, "MP3 bitrate differs"

        tags = tags_from(format_info)
        for key, expected_value in (
            ("title", chapter["title"]),
            ("track", f"{chapter['index']}/{details['total']}"),
            ("album", details["album"]),
            ("artist", details["artist"]),
        ):
            if expected_value and tags.get(key) != expected_value:
                return False, f"{key} tag differs"

        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-xerror", "-nostdin", "-i", str(path),
             "-map", "0:a:0", "-f", "null", "-"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        if decoded.returncode:
            return False, f"decode failed: {decoded.stderr.strip()[-300:]}"
        return True, "healthy"
    except (subprocess.CalledProcessError, json.JSONDecodeError, IndexError,
            KeyError, TypeError, ValueError, OSError) as error:
        return False, f"could not inspect: {error}"


def sync_book(source, force=False, verify=False, dry_run=False):
    output = source.parent / source.stem
    details = book_details(source)
    if output.exists() and not output.is_dir():
        raise ValueError(f"Output path is not a directory: {output}")
    if not dry_run:
        output.mkdir(parents=True, exist_ok=True)
    old = read_manifest(output)
    current_source = source_signature(source)
    current_encoding = encoding_signature(details["settings"])
    source_changed = bool(old and (old.get("source") != current_source or
                                   old.get("encoding") != current_encoding))
    fast_cache = bool(old and not source_changed and not verify and not force)
    recorded_files = old.get("files", {}) if old else {}
    if not isinstance(recorded_files, dict):
        recorded_files = {}
    old_files = recorded_files if fast_cache else {}
    new_files = {}
    expected_names = {chapter["filename"] for chapter in details["chapters"]}
    planned = 0

    print(f"\nBook: {source.parent.name}/{source.name} ({details['total']} chapters)", flush=True)
    if dry_run:
        print(f"  Output: {output}")
    if dry_run and not output.exists():
        print(f"  Would create output folder: {output}")
    for chapter in details["chapters"]:
        destination = output / chapter["filename"]
        signature = file_signature(destination) if destination.is_file() else None
        if fast_cache and signature and old_files.get(chapter["filename"]) == signature:
            new_files[chapter["filename"]] = signature
            if dry_run:
                print(f"  [{chapter['index']}/{details['total']}] Keep {chapter['filename']}: unchanged since last sync")
            continue

        healthy = False
        reason = "source or encoding changed" if source_changed else ""
        if not force and not source_changed and signature:
            # For an older collection with no sync record, a newer source makes
            # an existing output stale even if the MP3 itself is playable.
            if old is None and current_source["mtime_ns"] > signature["mtime_ns"]:
                reason = "source is newer"
            elif details["settings"]["target_bitrate"] is None and recorded_files.get(chapter["filename"]) != signature:
                reason = "VBR quality cannot be confirmed without a matching sync record"
            else:
                healthy, reason = validate_mp3(destination, chapter, details)

        if healthy:
            new_files[chapter["filename"]] = signature
            if dry_run:
                print(f"  [{chapter['index']}/{details['total']}] Keep {chapter['filename']}: validated healthy")
            continue

        if force and not reason:
            reason = "forced by --overwrite"
        action = ("Would repair" if signature else "Would create") if dry_run else ("Repairing" if signature else "Creating")
        print(f"  [{chapter['index']}/{details['total']}] {action} {chapter['filename']}"
              f"{': ' + reason if reason else ''}", flush=True)
        planned += 1
        if dry_run:
            continue
        convert_chapter(source, destination, chapter["start"], chapter["duration"],
                        chapter["title"], chapter["index"], details["total"],
                        details["album"], details["artist"], details["year"],
                        details["genre"], details["settings"], overwrite=True)
        healthy, reason = validate_mp3(destination, chapter, details)
        if not healthy:
            raise RuntimeError(f"New MP3 failed validation ({destination.name}): {reason}")
        new_files[chapter["filename"]] = file_signature(destination)

    if source_signature(source) != current_source:
        raise RuntimeError("Source changed during conversion; run sync again.")
    # Remove only obsolete files that an earlier sync recorded and that have
    # not been edited since. Leave unrelated MP3s in the folder alone.
    for name, old_signature in recorded_files.items():
        if not isinstance(name, str) or name in expected_names or Path(name).name != name or not name.lower().endswith(".mp3"):
            continue
        obsolete = output / name
        if obsolete.is_file() and file_signature(obsolete) == old_signature:
            if dry_run:
                print(f"  Would remove obsolete chapter: {name}")
            else:
                obsolete.unlink()
                print(f"  Removed obsolete chapter: {name}")
    new_manifest = {"source": current_source, "encoding": current_encoding,
                    "files": new_files}
    if dry_run:
        if old != new_manifest:
            print(f"  Would update sync record: {output / MANIFEST_NAME}")
        else:
            print("  Sync record unchanged")
        print(f"  Dry run: {planned} chapter(s) would be created or repaired")
    else:
        if old != new_manifest:
            write_manifest(output, new_manifest)
        print(f"  {'Up to date' if planned == 0 else f'{planned} chapter(s) created or repaired'}")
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


def sync_library(root, force=False, verify=False, dry_run=False):
    sources = discover_sources(root)
    if not sources:
        print("No M4B/MP4B books found here or in immediate book subdirectories.")
        return
    completed = 0
    converted = 0
    failures = []
    for source in sources:
        try:
            converted += sync_book(source, force=force, verify=verify, dry_run=dry_run)
            completed += 1
        except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError,
                RuntimeError, OSError) as error:
            print(f"  Failed: {error}", file=sys.stderr)
            failures.append(source)
    print(f"\nScanned {len(sources)} book(s): {completed} {'inspected' if dry_run else 'complete'}, "
          f"{converted} chapter(s) {'would be created or repaired' if dry_run else 'created or repaired'}, "
          f"{len(failures)} failed.")
    if failures:
        raise RuntimeError(f"{len(failures)} book(s) need attention; see errors above.")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Convert one audiobook or sync a library of chapter MP3s")
    parser.add_argument("input", type=Path, help="Audiobook file, or book/library directory with --sync")
    parser.add_argument("-o", "--output", type=Path, help="Output directory (default: input name without extension)")
    parser.add_argument("--sync", action="store_true", help="Sync a book directory or scan one level of a library")
    parser.add_argument("--verify", action="store_true", help="With --sync, fully check every MP3 instead of using the fast record")
    parser.add_argument("--overwrite", action="store_true", help="Replace existing MP3s (with --sync, rebuild every chapter)")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and print planned actions without changing files")
    args = parser.parse_args(argv)
    if args.sync and args.output:
        parser.error("--output cannot be used with --sync; each book is written beside its M4B file")
    if args.verify and not args.sync:
        parser.error("--verify requires --sync")

    for program in ("ffmpeg", "ffprobe", "lame"):
        if shutil.which(program) is None:
            parser.error(f"Missing dependency: {program} (on macOS: brew install ffmpeg lame)")

    source = args.input.expanduser().resolve()
    if args.sync:
        sync_library(source, force=args.overwrite, verify=args.verify, dry_run=args.dry_run)
        return
    if not source.is_file():
        parser.error(f"Input file not found: {source}")
    output = args.output.expanduser().resolve() if args.output else source.parent / source.stem
    details = book_details(source)
    settings = details["settings"]

    if output.exists() and not output.is_dir():
        parser.error(f"Output path is not a directory: {output}")
    if not args.dry_run:
        output.mkdir(parents=True, exist_ok=True)
    total = details["total"]
    print(f"Input:    {source}")
    print(f"Output:   {output}")
    print(f"Album:    {details['album']}")
    print(f"Chapters: {total}")
    print(f"Source:   {settings['source_codec']} {settings['source_profile']} | "
          f"{settings['source_bitrate'] or 'unknown'} kbps | "
          f"{settings['source_rate']} Hz | {settings['source_channels']} channel(s)")
    print(f"MP3:      {' '.join(settings['quality_args'])} | "
          f"{settings['sample_rate']} Hz | {settings['channels']} channel(s)\n")
    if args.dry_run and not output.exists():
        print(f"Would create output folder: {output}")

    for chapter in details["chapters"]:
        index = chapter["index"]
        filename = chapter["filename"]
        destination = output / filename
        exists = os.path.lexists(destination)
        if exists and not args.overwrite:
            print(f"[{index}/{total}] {'Keep' if args.dry_run else 'Exists, skipping'}: {filename}")
            continue
        if args.dry_run:
            print(f"[{index}/{total}] Would {'replace' if exists else 'create'}: {filename}")
            continue
        print(f"[{index}/{total}] Encoding: {filename}", flush=True)
        convert_chapter(source, destination, chapter["start"], chapter["duration"],
                        chapter["title"], index, total, details["album"], details["artist"],
                        details["year"], details["genre"], settings, args.overwrite)

    if args.dry_run:
        print("\nDry run complete. No files changed.")
    else:
        print(f"\nFinished. MP3 files are in: {output}")


if __name__ == "__main__":
    try:
        main()
    except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError,
            RuntimeError, OSError) as error:
        sys.exit(f"Conversion failed: {error}")
    except KeyboardInterrupt:
        sys.exit("\nInterrupted.")
