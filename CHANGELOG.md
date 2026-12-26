# Changelog

All notable changes to this project will be documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [1.2.0] — 2026-12-26

### Fixed
- **The four review columns were empty for every game**, without any message. Valve has switched off the endpoint they came
  from (announced for 22 October 2026); they now come from its successor, `IUserReviewsService/GetAppReviews`. Exports made
  with 1.1.1 or earlier since then are worth running again.
- **A failed connection printed the Steam API key** as part of the error message. If you shared such output (an issue, a CI log),
  [create a new key](https://steamcommunity.com/dev/apikey).
- **Failed lookups went unnoticed**: a rate limit or a server error left blank columns and the run still ended with `[DONE]` and
  exit code 0. Lookups are now repeated (`Retry-After` is honoured), failures are reported, and the exit code is 2.
- An export no longer gets lost at the very end because the output file is open in Excel or its folder does not exist: the path
  is checked before the first request, and if the file gets locked meanwhile, the export is saved under a name with a
  timestamp and the exit code is 2.
- A full disk no longer destroys the previous export, and an empty (`null`) field in a store answer no longer ends the run.
- Ctrl+C keeps the games fetched so far, in `steam_library.partial.csv`. The previous export stays as it is. The exit code is 130.
- On Windows the tool crashed when its output was redirected or piped, as in `steam-export ... > run.log`.
- Games that Steam lists as "Profile Features Limited" were missing from the library.
- Interactive mode: `no` was taken for yes, the key preview showed 8 characters of the key, and a typed key was visible
  (in Git Bash it still is).
- `--sort name` ignores upper and lower case; negative numbers for `--limit` and `--min-playtime` are refused.

### Added
- `--dry-run` shows how many games would be exported and how long that takes, without fetching metadata or writing a file.
- An offline test suite, which CI runs on Python 3.10 to 3.15.

---

## [1.1.1] — 2026-10-18

### Changed
- **README:** install from PyPI with `pip` or `pipx` (plus how to upgrade), run it with the `steam-export` console
  command, where the export file is written, and setting credentials in PowerShell; the docs were re-checked against the CLI and corrected.
  The package has been on PyPI as `steam-library-exporter` (console command `steam-export`) since 1.1.0.
- **CI:** pin `ruff<0.16` (0.16 changed its default rules and failed lint on unchanged code), and add a job that
  builds the sdist and wheel, runs `twine check`, installs the wheel and runs `steam-export --help`.

Docs and CI only — no code changes.

---

## [1.1.0] — 2026-04-13

### Added
- **Interactive mode**: run without arguments for a guided step-by-step setup (credentials, format, sort, filters — all prompted with defaults).
- **Environment variable support**: set `STEAM_API_KEY` and `STEAM_ID` to skip typing credentials every run; works in both CLI and interactive modes.
- **JSON export**: `--format json` writes a structured JSON array alongside the existing CSV support.
- **Sort options**: `--sort playtime|name|metacritic|reviews` to control output order (default: playtime descending).
- **Min-playtime filter**: `--min-playtime N` skips games with fewer than N hours played.
- **Progress with ETA**: each game now shows elapsed time and estimated time remaining during export.
- **Export summary**: after writing, prints total playtime, played/unplayed counts, average Metacritic score, and top genres.
- **`--version` flag**: prints the current version and exits.

### Changed
- `--key` and `--steamid` are no longer required when their corresponding environment variables are set.
- Default output filename adapts to format: `steam_library.csv` or `steam_library.json`.

---

## [1.0.0] — 2026-03-26

### Added
- `steam_export.py`: CLI tool to export a Steam library to CSV with 24 columns of metadata.
- Pulls data from four APIs: Steam Web API, Steam Store API, Steam Reviews API, and SteamSpy.
- `--key`, `--steamid`, `--output`, `--limit`, and `--no-steamspy` CLI flags.
- Rate-limiting delays (1.5 s / Store, 1.0 s / SteamSpy) to respect upstream limits.
- `requirements.txt` pinning `requests>=2.28.0`.
- `.gitignore` covering common Python artefacts and sensitive credential files.
- `LICENSE` (MIT, © 2026 David Malko).
- `README.md` with badges, usage examples, output column reference, and performance notes.
- `__version__` constant (`1.0.0`) in `steam_export.py`.

---

<!-- insertion point — add new entries above this line -->
