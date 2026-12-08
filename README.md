# M4B to MP3

A single-file Python 3 tool for splitting a readable M4B/MP4B audiobook into chapter MP3s. It also syncs a directory of books, repairing missing or unhealthy chapters. It does not remove DRM.

## Why use it with Libation?

Libation can split books into chapter MP3s while downloading them from Audible. In that workflow, the library does not also keep the M4B. Keeping both formats is useful when some of your devices play M4B and others need MP3.

This tool lets Libation download M4B files as usual, then creates chapter MP3s alongside them without removing the originals. Run it on demand or schedule `--sync` with cron. The same sync command also works on a library of M4B books you already have: it creates missing chapters, rebuilds chapters when the source changes or an MP3 is unhealthy or has the wrong encoding, and skips healthy chapters on later runs.

## Requirements

- Python 3.10 or newer
- FFmpeg with libmp3lame and FFprobe

On macOS, install the audio tools with `brew install ffmpeg`.

You can run the script directly or install the command with `python3 -m pip install .` and use `m4b-to-mp3` in place of `python3 m4b_to_mp3.py`.

## Use

```bash
python3 m4b_to_mp3.py book.m4b
python3 m4b_to_mp3.py book.m4b -o /path/to/output
python3 m4b_to_mp3.py book.m4b --overwrite
python3 m4b_to_mp3.py --sync /path/to/library
python3 m4b_to_mp3.py --sync /path/to/library/one-book
python3 m4b_to_mp3.py --sync /path/to/library --dry-run
python3 m4b_to_mp3.py --sync /path/to/library --verify
python3 m4b_to_mp3.py --sync /path/to/library --verbose
python3 m4b_to_mp3.py --sync /path/to/library --jobs 1
python3 m4b_to_mp3.py --sync /path/to/library --jobs 4
python3 m4b_to_mp3.py --sync /path/to/library --max-jobs 6
```

`--sync` accepts a book directory or a library directory containing book directories. MP3s go into a folder named after each input file. `--verify` decodes every existing MP3, `--overwrite` rebuilds every chapter, and `--dry-run` previews changes without writing files.

## Sync behavior

Up to two books can run at once. Their chapters share one job limit, and workers take each book's chapters in number order. Finished results appear as jobs complete. Book headers carry a run number (`Book 1`, `Book 2`, and so on); a chapter line printed beneath another book's header includes its own `Book N` label. `--jobs N` fixes the total number of simultaneous chapter jobs; `--jobs 1` runs everything sequentially. The default `--jobs auto` starts with one job and adjusts the shared limit as it measures throughput. Its default maximum is the lesser of eight and the logical CPU count. `--max-jobs N` changes that maximum and works only with auto mode. Use `--verbose` to see the limits tried. Short runs may finish before auto increases the job count.

Interactive terminals show a row for each scheduled chapter in number order. Its queued state changes to a spinning processing stage and then a final result. If the row has scrolled off screen, the final result is printed again at the bottom. Redirected output and `TERM=dumb` use plain final lines. A hidden sync record lets later runs skip full decoding of unchanged MP3s; `--verify` performs it anyway. Every run still checks the encoding policy, MP3 structure, duration, metadata, and source changes. A missing, malformed, or different policy triggers re-encoding.

New MP3s are validated before atomic replacement, so a failed encode or validation leaves an existing file intact. After every chapter in a book succeeds, sync removes obsolete numbered chapter MP3s, including names from previous naming rules; it leaves other files alone. Recoverable chapter or book failures do not stop later work. A graceful Ctrl+C cancels queued work, reports active jobs as they finish, and prints a summary. The summary includes counts and the first 20 errors; `--verbose` adds captured external diagnostics. Exit codes are 0 for success, 1 for processing errors, 2 for startup or option errors, and 130 for interruption.

If two source files would use the same output folder, such as `Book.m4b` and `Book.mp4b`, sync reports both as errors and continues with other books.

## Output files and metadata

Generated filenames use a chapter number and an ASCII-only title without spaces, such as `01-Opening-Credits.mp3`. Accents are folded where possible (`Vendée` becomes `Vendee`); unsupported characters, punctuation, path separators, controls, and whitespace become hyphens. Names are capped to fit typical filesystems. The MP3 `title` tag usually preserves the original chapter title, including accents, punctuation, and spaces; malformed or unsafe text is cleaned so conversion can continue.

MP3s receive a chapter title, `N/total` track number, album, and artist, plus available year, genre, album artist, composer, publisher, copyright, author, narrator, performer, and valid language metadata from the source. Source comments, account identifiers, and source track numbers are not copied. An attached cover appears on the first successfully processed chapter only; its image is checked before publication.

Encoding settings are chosen from the source audio. Each MP3 records the requested settings in a canonical JSON `ENCODING_POLICY` tag, which sync uses to decide whether the file needs re-encoding. Measured bitrate, sample rate, and channel count do not substitute for that policy.

## Tests

```bash
make test
```

`make test` runs the complete test suite.

The unit tests use only the Python standard library. End-to-end tests generate short M4B files from `tests/data/book.ffmetadata` in temporary directories. They require FFmpeg with libmp3lame and FFprobe; the suite skips them if either tool is unavailable. The tests never use a real audiobook library.

An optional slow-I/O model can compare fixed job counts without a network mount:

```bash
python3 -m tests.benchmark_slow_io --jobs 1,2,4,8 --latency-ms 15 --bandwidth-mibps 1
```

It runs real conversion on local temporary files while injecting modeled request latency and shared bandwidth at converter I/O boundaries. It is a scheduling experiment, not a measurement or emulator of an SMB server. For a real share, compare job settings on representative books before drawing performance conclusions.

The macOS workflow in `.github/workflows/tests.yml` installs the audio tools and runs the complete suite on Python 3.10 and 3.13 for pushes and pull requests.

## Clean

```bash
make clean
```

Run `make clean` when you want to remove `__pycache__` directories and `.pyc`/`.pyo` files from the project. It leaves the Git repository, `.venv` environment, and audio files alone.

## License

This project is licensed under the [Apache License 2.0](LICENSE). FFmpeg and libmp3lame have their own licenses.

## Full Disclosure

Ideas are author's. Execution and bugs are ChatGPT's. Don't sue me - PR instead!
