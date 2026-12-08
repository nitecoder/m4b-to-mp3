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
```

`--sync` accepts either a book directory containing an M4B/MP4B file or a library directory containing book directories. MP3s go into a folder named after the input file. A hidden `.m4b_to_mp3_sync.json` record lets later scans skip full decoding when the source and MP3 file size and modification time have not changed. The policy tag is still inspected on every sync. `--verify` fully checks every MP3, including decoding it. `--overwrite` rebuilds every chapter in sync mode. `--dry-run` prints planned actions without changing files.

If two source files in one directory have names that would map to the same output folder (for example, `Book.m4b` and `Book.mp4b`), sync reports both as errors and continues with other books. Rename or remove one source before syncing either one.

Each generated MP3 carries a canonical JSON `ENCODING_POLICY` ID3 TXXX tag (schema 1). The policy records the codec, ABR/VBR mode, requested bitrate or VBR quality, sample rate, channel layout, and compression level. The same policy supplies FFmpeg's encoding arguments. Sync parses and compares this tag, so an untagged, malformed, or mismatched MP3 is re-encoded. Existing files also undergo MP3 format, duration, ordinary tag, source-change, and readability checks. Measured bitrate, sample rate, and channel count are not used to decide whether the requested encoding policy was followed. Old untagged MP3s are migrated automatically on the next sync.

New MP3s are validated in a temporary directory beside the destination before atomic replacement. A failed encode or validation leaves an existing MP3 intact. On a successful book sync, obsolete numbered chapter MP3s (`01-Name.mp3`, `01 - Name.mp3`, and similar) are removed even if the old sync record is missing or the file was edited. Other MP3s are left alone, and cleanup waits if any chapter fails. `--dry-run` previews the removals. Recoverable chapter and book failures do not stop the rest of the run. The final summary shows counts and the first 20 errors; `--verbose` also prints captured external diagnostics. Exit codes are 0 for success, 1 for processing errors, 2 for startup or option errors, and 130 for interruption. Ctrl+C prints the summary before exit.

Generated chapter filenames have no spaces: `01-Opening-Credits.mp3`. The filename stem uses Unicode letters, numbers, combining marks, hyphens, and underscores. Other characters, including `?`, `*`, path separators, controls, invisible formatting characters, and whitespace, become hyphens. The stem is normalized and capped at 180 UTF-8 bytes. Sync recognizes both the old spaced names and the new names as generated chapters, so it creates the new name and removes the obsolete one after successful conversion.

The MP3 `title` tag keeps the embedded chapter title exactly as FFprobe reports it in ordinary cases, including punctuation, spaces, and valid Unicode joiners. A missing or blank title gets `Chapter N`. Controls, unsafe invisible formatting characters, invalid Unicode, and decoding replacement characters are changed to spaces; whitespace is collapsed only when such a repair is needed. Titles longer than 64 KiB of UTF-8 are shortened. These repairs let the chapter continue and are noted in its diagnostic line. Other copied text tags are cleaned and capped at 512 UTF-8 bytes.

MP3 metadata is written from an explicit list. The converter sets the chapter title and generated `N/total` track number. It takes the album from the source album or book title, the artist from source artist (falling back to album artist or author), and copies available year, genre, album artist, composer, publisher, copyright, author, narrator, performer, and a valid language code. `author` and `narrator` use ID3 user-defined text tags. Source comments, purchase or account identifiers, source track numbers, encoder information, and the M4B chapter table are not copied. If the source has an attached cover image, the first successfully processed chapter MP3 receives it as ID3 cover art; later chapters do not. JPEG and PNG images are copied, while other image codecs are converted to PNG. The newly written cover is checked for readability before publication.

Quality is selected from the source as before. An absolute High/Medium/Low quality target is deferred.

## Tests

```bash
make test
```

`make test` runs the complete test suite.

The unit tests use only the Python standard library. End-to-end tests generate short M4B files from `tests/data/book.ffmetadata` in temporary directories. They require FFmpeg with libmp3lame and FFprobe; the suite skips them if either tool is unavailable. The tests never use a real audiobook library.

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
