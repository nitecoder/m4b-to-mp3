# M4B to MP3

A single-file Python 3 tool for splitting a readable M4B/MP4B audiobook into chapter MP3s. It also syncs a directory of books, repairing missing or unhealthy chapters. It does not remove DRM.

## Why use it with Libation?

Libation can split books into chapter MP3s while downloading them from Audible. In that workflow, the library does not also keep the M4B. Keeping both formats is useful when some of your devices play M4B and others need MP3.

This tool lets Libation download M4B files as usual, then creates chapter MP3s alongside them without removing the originals. Run it on demand or schedule `--sync` with cron. The same sync command also works on a library of M4B books you already have: it creates missing chapters, rebuilds chapters when the source changes or an MP3 is unhealthy or has the wrong encoding, and skips healthy chapters on later runs.

## Requirements

- Python 3.10 or newer
- FFmpeg and FFprobe
- LAME

On macOS, install the audio tools with `brew install ffmpeg lame`.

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
```

`--sync` accepts either a book directory containing an M4B/MP4B file or a library directory containing book directories. MP3s go into a folder named after the input file. A hidden `.m4b_to_mp3_sync.json` record lets later scans skip chapters whose source and MP3 file size and modification time have not changed. `--verify` fully checks every MP3, including decoding it. `--overwrite` rebuilds every chapter in sync mode. `--dry-run` prints planned actions without changing files.

Sync validates format, sample rate, channels, approximate bitrate, duration, tags, and decodability. It removes an obsolete chapter only if a previous sync recorded that file and it has not been edited since. If one book fails, the scan continues with the others and exits with an error summary.

## Tests

```bash
make test
```

`make test` runs the complete test suite.

The unit tests use only the Python standard library. End-to-end tests generate short M4B files from `tests/data/book.ffmetadata` in temporary directories. They require FFmpeg, FFprobe, and LAME; the suite skips them if any tool is unavailable. The tests never use a real audiobook library.

The macOS workflow in `.github/workflows/tests.yml` installs the audio tools and runs the complete suite on Python 3.10 and 3.13 for pushes and pull requests.

## Clean

```bash
make clean
```

Run `make clean` when you want to remove `__pycache__` directories and `.pyc`/`.pyo` files from the project. It leaves the Git repository, `.venv` environment, and audio files alone.

## License

This project is licensed under the [Apache License 2.0](LICENSE). FFmpeg and LAME are separate tools with their own licenses.
