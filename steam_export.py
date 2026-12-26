"""
Steam Library Exporter
======================
Exports your Steam library with full metadata to CSV or JSON for analysis.

Author:  David Malko
Date:    2026-12-25
Version: see __version__ below

Pulls data from 4 sources:
  - Steam Web API (your library, playtime)
  - Steam Store API (genres, price, metacritic, description)
  - Steam Reviews API (positive/negative counts, score)
  - SteamSpy API (estimated owners, global playtime, tags)

Usage:
    python steam_export.py                               # Interactive mode
    python steam_export.py --key KEY --steamid ID        # CLI mode (CSV)
    python steam_export.py --key KEY --steamid ID --format json
    python steam_export.py --key KEY --steamid ID --sort name --min-playtime 1

Environment variables:
    STEAM_API_KEY   Your Steam Web API key
    STEAM_ID        Your Steam64 ID

Exit codes:
    0    everything exported
    1    nothing exported (API key, profile, network, filters or output file)
    2    exported, but with blank columns after failed lookups, or under another name because
         the file could not be written; also: wrong arguments
    130  stopped with Ctrl+C; what was fetched so far is in <name>.partial.<format>

Get your API key:   https://steamcommunity.com/dev/apikey
Find your Steam64:  https://steamid.io
Privacy:            Set profile + game details to PUBLIC in Steam settings.
"""

import argparse
import csv
import getpass
import io
import json
import math
import os
import sys
import tempfile
import time
from collections.abc import Callable

import requests

__version__ = "1.2.0"

# --- Endpoints ---
OWNED_GAMES_URL = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v0001/"
APP_DETAILS_URL = "https://store.steampowered.com/api/appdetails"
APP_REVIEWS_URL = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"
STEAMSPY_URL = "https://steamspy.com/api.php"

# --- Rate limit delays (seconds) ---
STORE_DELAY = 1.5
STEAMSPY_DELAY = 1.0

# --- Retries (seconds; the wait doubles after each failed attempt) ---
MAX_ATTEMPTS = 4
RETRY_DELAY = 5.0
RATE_LIMIT_DELAY = 60.0  # the store counts requests per five minutes, so a short wait is useless
MAX_RETRY_DELAY = 300.0
MAX_FAILED_IN_A_ROW = 5  # after that a source counts as down and gets one attempt per game

# --- Sort keys ---
SORT_OPTIONS = {
    "playtime": "playtime_hours",
    "name": "name",
    "metacritic": "metacritic_score",
    "reviews": "total_reviews",
}

REVIEW_COLUMNS = ("total_positive", "total_negative", "review_score_desc", "total_reviews")


# --- Requests ---


class LookupFailed(Exception):
    """A request gave no usable answer, even after the retries."""


class Source:
    """Counts the failed lookups of one metadata source."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.failed = 0
        self.failed_in_a_row = 0


def retry_delay(status: int, retry_after: str, attempt: int) -> float:
    """Seconds to wait before the next attempt; a Retry-After header wins."""
    if retry_after.strip().isdecimal():
        return min(float(retry_after), MAX_RETRY_DELAY)
    first = RATE_LIMIT_DELAY if status == 429 else RETRY_DELAY
    return min(first * 2 ** (attempt - 1), MAX_RETRY_DELAY)


def fetch_json(
    name: str, url: str, params: dict, attempts: int = MAX_ATTEMPTS, timeout: int = 15,
) -> dict:
    """GET a JSON object; rate limits, server errors and lost connections are retried.

    The reason in LookupFailed never quotes an exception of requests or the URL: for GetOwnedGames
    both contain the API key.
    """
    reason = ""
    for attempt in range(1, attempts + 1):
        status, retry_after = 0, ""
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            status, retry_after = resp.status_code, resp.headers.get("Retry-After", "")
            data = resp.json() if status == 200 else None
        except requests.JSONDecodeError:
            reason = "the answer is not JSON"
        except (OSError, ValueError) as exc:  # every other error of requests is one of these
            # A plain OSError names a missing certificate file (REQUESTS_CA_BUNDLE), never the URL.
            reason = str(exc) if type(exc) is OSError else type(exc).__name__
        else:
            if isinstance(data, dict):
                return data
            reason = "unexpected answer" if status == 200 else f"HTTP {status}"
            if 400 <= status < 500 and status != 429:
                break
        if attempt < attempts:
            wait = retry_delay(status, retry_after, attempt)
            print(f"  [WAIT] {name}: {reason}, next try in {format_duration(wait)}")
            time.sleep(wait)
    raise LookupFailed(reason) from None


def as_dict(value: object) -> dict:
    """The value if it is a JSON object, otherwise an empty dict."""
    return value if isinstance(value, dict) else {}


def lookup(source: Source, fetch: Callable[[int, int], dict], appid: int) -> dict:
    """Run one metadata lookup; a failure is reported, counted and answered with {}."""
    attempts = 1 if source.failed_in_a_row >= MAX_FAILED_IN_A_ROW else MAX_ATTEMPTS
    try:
        data = fetch(appid, attempts)
    except LookupFailed as exc:
        source.failed += 1
        source.failed_in_a_row += 1
        print(f"  [WARN] {source.name} lookup failed for {appid}: {exc}")
        return {}
    source.failed_in_a_row = 0
    return data


def get_owned_games(api_key: str, steam_id: str) -> list[dict]:
    """Fetch owned games list via Steam Web API."""
    params = {
        "key": api_key,
        "steamid": steam_id,
        "include_appinfo": 1,
        "include_played_free_games": 1,
        # By default Steam leaves out games it lists as "Profile Features Limited".
        "skip_unvetted_apps": "false",
        "format": "json",
    }
    try:
        data = fetch_json("Steam", OWNED_GAMES_URL, params, timeout=30)
    except LookupFailed as exc:
        print(f"[ERROR] Could not read the game list from Steam: {exc}")
        print("        Check the API key, the Steam64 ID (17 digits) and your connection.")
        sys.exit(1)

    games = as_dict(data.get("response")).get("games", [])

    if not games:
        print("[WARNING] Got empty games list.")
        print("          Possible causes:")
        print("          - Profile or game details set to PRIVATE")
        print("          - Incorrect Steam64 ID (must be 17-digit number)")
        print("          - API key revoked or invalid")
        sys.exit(1)

    print(f"[OK] Found {len(games)} games in library.")
    return games


def get_store_details(appid: int, attempts: int = MAX_ATTEMPTS) -> dict:
    """Fetch genre, price, metacritic, etc. from Steam Store API ({} = no store page)."""
    result = fetch_json("Store", APP_DETAILS_URL, {"appids": appid, "l": "english"}, attempts)
    app_data = as_dict(result.get(str(appid)))
    if "success" not in app_data:
        raise LookupFailed("unexpected answer")
    return as_dict(app_data.get("data")) if app_data["success"] else {}


def get_review_summary(appid: int, attempts: int = MAX_ATTEMPTS) -> dict:
    """Fetch review counts from Steam Reviews API (blank values = no store page)."""
    # purchase_type 1 counts every review; the API's default leaves out keys activated on Steam.
    query = {"appid": appid, "languages": ["all"], "purchase_type": 1, "num_per_page": 1}
    result = fetch_json("Reviews", APP_REVIEWS_URL, {"input_json": json.dumps(query)}, attempts)
    if "response" not in result:
        raise LookupFailed("unexpected answer")
    summary = as_dict(as_dict(result["response"]).get("query_summary"))
    return {column: summary.get(column, "") for column in REVIEW_COLUMNS}


def get_steamspy_data(appid: int, attempts: int = MAX_ATTEMPTS) -> dict:
    """Fetch estimated owners, avg playtime, tags from SteamSpy."""
    data = fetch_json("SteamSpy", STEAMSPY_URL, {"request": "appdetails", "appid": appid}, attempts)
    return {
        "estimated_owners": data.get("owners", ""),
        "avg_playtime_global": data.get("average_forever", ""),
        "median_playtime_global": data.get("median_forever", ""),
        "steamspy_tags": ", ".join(as_dict(data.get("tags"))),
    }


def new_sources() -> dict[str, Source]:
    """Fresh failure counters for one export run."""
    return {name: Source(name) for name in ("Store", "Reviews", "SteamSpy")}


def enrich_game(
    game: dict, use_steamspy: bool = True, sources: dict[str, Source] | None = None,
) -> dict:
    """Combine all sources into one flat row; failed lookups are counted in `sources`."""
    sources = sources or new_sources()
    appid = game["appid"]
    name = game.get("name", f"Unknown ({appid})")
    playtime_hrs = round(game.get("playtime_forever", 0) / 60, 1)
    playtime_2wk = round(game.get("playtime_2weeks", 0) / 60, 1)

    row = {
        "appid": appid,
        "name": name,
        "playtime_hours": playtime_hrs,
        "playtime_2weeks_hours": playtime_2wk,
    }

    # --- Store details ---
    store = lookup(sources["Store"], get_store_details, appid)
    if store:
        # A field without a value can be missing, null or []: none of them may end the run.
        genres = store.get("genres") or []
        categories = store.get("categories") or []
        price_data = as_dict(store.get("price_overview"))

        row["type"] = store.get("type", "")
        row["developers"] = ", ".join(store.get("developers") or [])
        row["publishers"] = ", ".join(store.get("publishers") or [])
        row["genres"] = ", ".join(g["description"] for g in genres)
        row["categories"] = ", ".join(c["description"] for c in categories)
        row["release_date"] = as_dict(store.get("release_date")).get("date", "")
        row["metacritic_score"] = as_dict(store.get("metacritic")).get("score", "")
        row["price_current"] = price_data.get("final_formatted", "")
        row["price_initial"] = price_data.get("initial_formatted", "")
        row["is_free"] = store.get("is_free", "")
        row["short_description"] = store.get("short_description", "")
        row["header_image"] = store.get("header_image", "")
    else:
        for k in [
            "type", "developers", "publishers", "genres", "categories",
            "release_date", "metacritic_score", "price_current",
            "price_initial", "is_free", "short_description", "header_image",
        ]:
            row[k] = ""

    time.sleep(STORE_DELAY)

    # --- Reviews ---
    reviews = lookup(sources["Reviews"], get_review_summary, appid)
    for column in REVIEW_COLUMNS:
        row[column] = reviews.get(column, "")

    time.sleep(STORE_DELAY)

    # --- SteamSpy ---
    if use_steamspy:
        spy = lookup(sources["SteamSpy"], get_steamspy_data, appid)
        row["estimated_owners"] = spy.get("estimated_owners", "")
        row["avg_playtime_global"] = spy.get("avg_playtime_global", "")
        row["median_playtime_global"] = spy.get("median_playtime_global", "")
        row["steamspy_tags"] = spy.get("steamspy_tags", "")
        time.sleep(STEAMSPY_DELAY)

    return row


# --- Helpers ---


def format_duration(seconds: float) -> str:
    """Format seconds into a human-readable duration string."""
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = int(seconds // 60)
    secs = int(seconds % 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours = minutes // 60
    mins = minutes % 60
    return f"{hours}h {mins:02d}m"


def export_rows(rows: list[dict], output: str, fmt: str) -> None:
    """Write rows to the specified output format; a failed write leaves the old file as it was."""
    before = None
    if os.path.isfile(output):
        with open(output, "rb") as f:
            before = f.read()
    try:
        # errors="replace": half an emoji in one title must not cost the whole export.
        if fmt == "json":
            with open(output, "w", encoding="utf-8", errors="replace") as f:
                json.dump(rows, f, indent=2, ensure_ascii=False)
        else:
            fieldnames = list(rows[0].keys())
            with open(output, "w", newline="", encoding="utf-8", errors="replace") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(rows)
    except BaseException:
        # Full disk or Ctrl+C: half a file must neither replace the last export nor pass for one.
        if before is not None:
            with open(output, "wb") as f:
                f.write(before)
        elif os.path.isfile(output):
            os.remove(output)
        raise


def check_output(path: str) -> None:
    """Stop before the slow part if the export could not be written at the end."""
    existed = os.path.exists(path) or os.path.islink(path)  # a link may lead to a new file
    try:
        with open(path, "a", encoding="utf-8"):
            pass
    except OSError as exc:
        print(f"[ERROR] Cannot write to {path}: {exc.strerror}")
        print("        Close it if another program has it open, or choose another --output.")
        sys.exit(1)
    if not existed:
        os.remove(path)


def save_rows(rows: list[dict], output: str, fmt: str) -> str:
    """Write the rows and return the path used.

    Fetching them took minutes or hours, so a file that got locked meanwhile (Excel) must not
    cost the result: it then goes next to the target, or to the temp folder, under a new name.
    """
    root, ext = os.path.splitext(output)
    spare = f"{root}.{time.strftime('%Y%m%d_%H%M%S')}{ext}"
    paths = [output, spare]
    try:
        paths.append(os.path.join(tempfile.gettempdir(), os.path.basename(spare)))
    except FileNotFoundError:
        pass  # a read-only container may have no temp folder at all; the target can still be fine
    for path in paths:
        try:
            export_rows(rows, path, fmt)
        except OSError as exc:
            print(f"[WARN] Cannot write to {path}: {exc.strerror}")
        else:
            return path
    print("[ERROR] The export could not be saved anywhere.")
    sys.exit(1)


def sort_rows(rows: list[dict], sort_key: str) -> list[dict]:
    """Sort enriched rows by the given key."""
    field = SORT_OPTIONS.get(sort_key, "playtime_hours")
    reverse = sort_key != "name"

    def sort_val(row: dict) -> object:
        val = row.get(field, "")
        if not reverse:
            return str(val).casefold(), str(val)
        return val if isinstance(val, (int, float)) else -1

    return sorted(rows, key=sort_val, reverse=reverse)


def print_summary(rows: list[dict]) -> None:
    """Print summary statistics after export."""
    total_playtime = sum(r.get("playtime_hours", 0) for r in rows)
    played = [r for r in rows if r.get("playtime_hours", 0) > 0]
    unplayed = len(rows) - len(played)

    genre_counts: dict[str, int] = {}
    for r in rows:
        for g in str(r.get("genres", "")).split(", "):
            g = g.strip()
            if g:
                genre_counts[g] = genre_counts.get(g, 0) + 1
    top_genres = sorted(genre_counts.items(), key=lambda x: x[1], reverse=True)[:5]

    scores = [
        r["metacritic_score"] for r in rows
        if isinstance(r.get("metacritic_score"), (int, float))
        and r["metacritic_score"] != ""
    ]
    avg_meta = round(sum(scores) / len(scores), 1) if scores else "N/A"

    print(f"\n{'-' * 50}")
    print(" Export Summary")
    print(f"{'-' * 50}")
    print(f"  Total games exported : {len(rows)}")
    print(f"  Played               : {len(played)}")
    print(f"  Unplayed             : {unplayed}")
    print(f"  Total playtime       : {total_playtime:,.1f} hours")
    if played:
        print(f"  Avg playtime (played): {total_playtime / len(played):,.1f} hours")
    print(f"  Avg Metacritic score : {avg_meta}")
    if top_genres:
        genre_str = ", ".join(f"{g} ({c})" for g, c in top_genres)
        print(f"  Top genres           : {genre_str}")
    print(f"{'-' * 50}")


# --- Interactive mode ---


def prompt_choice(prompt: str, options: list[str], default: str) -> str:
    """Prompt the user to pick from a list of options."""
    while True:
        val = input(f"  {prompt} [{'/'.join(options)}] ({default}): ").strip().lower()
        if not val:
            return default
        if val in options:
            return val
        print(f"    Invalid choice. Options: {', '.join(options)}")


def prompt_int(prompt: str, default: int) -> int:
    """Prompt the user for an integer."""
    while True:
        val = input(f"  {prompt} ({default}): ").strip()
        if not val:
            return default
        if val.isdecimal():
            return int(val)
        print("    Please enter a whole number, 0 or more.")


def prompt_string(prompt: str, default: str = "", required: bool = False) -> str:
    """Prompt the user for a string value."""
    suffix = f" ({default})" if default else ""
    while True:
        val = input(f"  {prompt}{suffix}: ").strip()
        if not val and default:
            return default
        if not val and required:
            print("    This field is required.")
            continue
        if val:
            return val
        return default


def prompt_secret(prompt: str) -> str:
    """Prompt for a required value without echoing it."""
    # Without a real terminal (Git Bash, a pipe) getpass would hang or complain. Windows calls the
    # null device a terminal, too; unlike a real one it is seekable.
    null_device = os.name == "nt" and sys.stdin.seekable()
    ask = getpass.getpass if sys.stdin.isatty() and not null_device else input
    while True:
        val = ask(f"  {prompt}: ").strip()
        # In a classic Windows console getpass gets Ctrl+V as a character, not as a paste.
        if val and val.isprintable():
            return val
        print("    This field is required. If Ctrl+V does not paste, try a right-click.")


def confirm(prompt: str) -> bool:
    """Ask a yes/no question; Enter means yes, anything unclear is asked again."""
    while True:
        val = input(f"  {prompt} [Y/n]: ").strip().lower()
        if val in ("", "y", "yes"):
            return True
        if val in ("n", "no"):
            return False
        print("    Please answer y or n.")


def describe_secret(value: str) -> str:
    """Enough of a key to recognise it, never enough to use it."""
    return f"****{value[-4:]}" if len(value) >= 16 else f"{len(value)} characters"


def interactive_mode() -> dict:
    """Run the interactive menu when no CLI args are provided."""
    print(f"\n{'=' * 55}")
    print(f"  Steam Library Exporter v{__version__} - Interactive Mode")
    print(f"{'=' * 55}")
    print()
    print("  No arguments detected. Starting guided setup.")
    print("  (Tip: run with --help to see CLI flags)")
    print()

    # --- Credentials ---
    env_key = os.environ.get("STEAM_API_KEY", "")
    env_id = os.environ.get("STEAM_ID", "")

    print("--- Credentials -----------------------------------")
    if env_key:
        print(f"  Found STEAM_API_KEY in environment: {describe_secret(env_key)}")
        api_key = env_key if confirm("Use this key?") else prompt_secret("Steam API Key")
    else:
        print("  Get your key at: https://steamcommunity.com/dev/apikey")
        api_key = prompt_secret("Steam API Key")

    print()
    if env_id:
        print(f"  Found STEAM_ID in environment: {env_id}")
        use_env = confirm("Use this ID?")
        steam_id = env_id if use_env else prompt_string("Steam64 ID", required=True)
    else:
        print("  Find yours at: https://steamid.io")
        steam_id = prompt_string("Steam64 ID (17-digit number)", required=True)

    # --- Export Options ---
    print()
    print("--- Export Options --------------------------------")
    fmt = prompt_choice("Export format", ["csv", "json"], "csv")
    sort_by = prompt_choice(
        "Sort by", ["playtime", "name", "metacritic", "reviews"], "playtime",
    )
    min_playtime = prompt_int("Min playtime in hours (0 = include all)", 0)
    limit = prompt_int("Limit to top N games (0 = all)", 0)
    use_steamspy = prompt_choice("Include SteamSpy data?", ["y", "n"], "y") == "y"

    default_output = f"steam_library.{fmt}"
    output = prompt_string("Output filename", default=default_output)

    # --- Confirm ---
    print()
    print("--- Review ----------------------------------------")
    print(f"  Format      : {fmt.upper()}")
    print(f"  Sort        : {sort_by}")
    if min_playtime:
        print(f"  Min playtime: {min_playtime}h")
    else:
        print("  Min playtime: all games")
    if limit:
        print(f"  Limit       : top {limit}")
    else:
        print("  Limit       : all games")
    print(f"  SteamSpy    : {'yes' if use_steamspy else 'no'}")
    print(f"  Output      : {output}")
    print()

    if not confirm("Proceed?"):
        print("\n  Export cancelled.")
        sys.exit(0)

    return {
        "key": api_key,
        "steamid": steam_id,
        "output": output,
        "format": fmt,
        "sort": sort_by,
        "min_playtime": min_playtime,
        "limit": limit,
        "no_steamspy": not use_steamspy,
    }


# --- Export pipeline ---


def run_export(cfg: dict) -> int:
    """Run the export pipeline with the given configuration and return the exit code."""
    print(f"\n{'=' * 55}")
    print(" Steam Library Exporter")
    print(f"{'=' * 55}\n")

    dry_run = cfg.get("dry_run", False)
    if not dry_run:
        check_output(cfg["output"])

    games = get_owned_games(cfg["key"], cfg["steamid"])
    games.sort(key=lambda g: g.get("playtime_forever", 0), reverse=True)

    if cfg["limit"] > 0:
        games = games[: cfg["limit"]]
        print(f"[INFO] Limited to top {cfg['limit']} games by playtime.\n")

    if cfg["min_playtime"] > 0:
        before = len(games)
        min_mins = cfg["min_playtime"] * 60
        games = [g for g in games if g.get("playtime_forever", 0) >= min_mins]
        skipped = before - len(games)
        print(
            f"[INFO] Filtered to {len(games)} games with >= {cfg['min_playtime']}h "
            f"playtime (removed {skipped}).\n"
        )

    use_steamspy = not cfg["no_steamspy"]
    if dry_run:
        per_game = 2 * STORE_DELAY + (STEAMSPY_DELAY if use_steamspy else 0)
        print(f"[DRY RUN] {len(games)} games would be exported to {cfg['output']} in about "
              f"{format_duration(per_game * len(games))}. Nothing was written.")
        return 0

    rows: list[dict] = []
    total = len(games)
    export_start = time.time()
    sources = new_sources()
    interrupted = False

    try:
        for i, game in enumerate(games, 1):
            name = game.get("name", game["appid"])
            elapsed = time.time() - export_start
            if i > 1:
                avg_per_game = elapsed / (i - 1)
                remaining = avg_per_game * (total - i + 1)
                eta_str = (f" | elapsed {format_duration(elapsed)}, "
                           f"ETA ~{format_duration(remaining)}")
            else:
                eta_str = ""
            print(f"  [{i}/{total}] {name}...{eta_str}")
            rows.append(enrich_game(game, use_steamspy, sources))
    except KeyboardInterrupt:
        print(f"\n[INFO] Stopped with Ctrl+C after {len(rows)} of {total} games.")
        interrupted = True

    if not rows:
        if interrupted:
            return 130
        print("[ERROR] No data to write.")
        sys.exit(1)

    # Re-sort after enrichment when sorting by metadata fields
    sort_key = cfg.get("sort", "playtime")
    if sort_key != "playtime":
        rows = sort_rows(rows, sort_key)

    fmt = cfg.get("format", "csv")
    output = cfg["output"]
    if interrupted:
        # An unfinished export must not replace a complete one.
        root, ext = os.path.splitext(output)
        output = f"{root}.partial{ext}"
    wanted = output
    output = save_rows(rows, wanted, fmt)

    total_time = time.time() - export_start
    print(f"\n[DONE] Exported {len(rows)} games -> {output} ({format_duration(total_time)})")

    if fmt == "csv":
        fieldnames = list(rows[0].keys())
        print(f"       Columns: {', '.join(fieldnames)}")

    print_summary(rows)

    failed = ", ".join(f"{s.name} {s.failed}" for s in sources.values() if s.failed)
    if failed:
        print(f"[WARN] Failed lookups left blank columns: {failed}. Run the export again later.")
    if interrupted:
        return 130
    return 2 if failed or output != wanted else 0


# --- CLI entry point ---


def non_negative_int(text: str) -> int:
    """argparse type: a whole number, 0 or more."""
    if not text.isdecimal():
        raise argparse.ArgumentTypeError(f"must be a whole number, 0 or more: {text!r}")
    return int(text)


def non_negative_float(text: str) -> float:
    """argparse type: a number, 0 or more."""
    try:
        value = float(text)
    except ValueError:
        value = -1.0
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"must be a number, 0 or more: {text!r}")
    return value


def main() -> int:
    """Command-line entry point; returns the exit code."""
    try:
        return run_command_line()
    except KeyboardInterrupt:
        # At a prompt or during the library request, whose traceback could show the API key.
        print("\n[INFO] Stopped with Ctrl+C.")
        return 130


def run_command_line() -> int:
    """Read the arguments, or ask for them, and run the export."""
    # Redirected output on Windows cannot hold every game title: print '?' instead of crashing.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")

    # Interactive mode when run with no arguments
    if len(sys.argv) == 1:
        return run_export(interactive_mode())

    parser = argparse.ArgumentParser(
        description="Export Steam library to CSV or JSON",
        epilog="Run without arguments for interactive mode. "
               "Set STEAM_API_KEY / STEAM_ID env vars to skip typing credentials.",
    )
    parser.add_argument(
        "--key",
        default=os.environ.get("STEAM_API_KEY", ""),
        help="Steam Web API key (or set STEAM_API_KEY env var)",
    )
    parser.add_argument(
        "--steamid",
        default=os.environ.get("STEAM_ID", ""),
        help="Steam64 ID (or set STEAM_ID env var)",
    )
    parser.add_argument(
        "--output", default="",
        help="Output file path (default: steam_library.<format>)",
    )
    parser.add_argument(
        "--format", choices=["csv", "json"], default="csv",
        help="Export format (default: csv)",
    )
    parser.add_argument(
        "--sort", choices=["playtime", "name", "metacritic", "reviews"],
        default="playtime",
        help="Sort order (default: playtime descending)",
    )
    parser.add_argument(
        "--min-playtime", type=non_negative_float, default=0,
        help="Minimum playtime in hours to include a game (default: 0 = all)",
    )
    parser.add_argument(
        "--no-steamspy", action="store_true",
        help="Skip SteamSpy API calls (faster export)",
    )
    parser.add_argument(
        "--limit", type=non_negative_int, default=0,
        help="Export only top N games by playtime (0 = all)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Read the library and apply the filters, then stop: no metadata, no file",
    )
    parser.add_argument(
        "--version", action="version",
        version=f"%(prog)s {__version__}",
    )
    args = parser.parse_args()

    if not args.key:
        parser.error("--key is required (or set STEAM_API_KEY environment variable)")
    if not args.steamid:
        parser.error("--steamid is required (or set STEAM_ID environment variable)")

    if not args.output:
        args.output = f"steam_library.{args.format}"

    cfg = {
        "key": args.key,
        "steamid": args.steamid,
        "output": args.output,
        "format": args.format,
        "sort": args.sort,
        "min_playtime": args.min_playtime,
        "limit": args.limit,
        "no_steamspy": args.no_steamspy,
        "dry_run": args.dry_run,
    }
    return run_export(cfg)


if __name__ == "__main__":
    sys.exit(main())
