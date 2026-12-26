"""
Offline tests for steam_export.py.

Purpose: pin the export, the API layer and the command line without any network access.
Author:  David Malko
Date:    2026-12-25

Every HTTP call goes through steam_export.requests.get, which FakeSteam replaces, and every
pause through time.sleep, which only records the wait.
"""

import csv
import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import requests

import steam_export

ROOT = Path(__file__).resolve().parent.parent
KEY = "FAKEKEY0123456789ABCDEF012345678"
STEAM_ID = "76561190000000000"

OWNED = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v0001/"
STORE = "https://store.steampowered.com/api/appdetails"
REVIEWS = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"
STEAMSPY = "https://steamspy.com/api.php"

COLUMNS = [
    "appid", "name", "playtime_hours", "playtime_2weeks_hours", "type", "developers",
    "publishers", "genres", "categories", "release_date", "metacritic_score", "price_current",
    "price_initial", "is_free", "short_description", "header_image", "total_positive",
    "total_negative", "review_score_desc", "total_reviews", "estimated_owners",
    "avg_playtime_global", "median_playtime_global", "steamspy_tags",
]


def answer(
    body: object = None, status: int = 200, headers: dict | None = None,
) -> requests.Response:
    """Build a real requests.Response; bytes are served as they are, anything else as JSON."""
    resp = requests.Response()
    resp.status_code = status
    resp._content = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    resp.headers.update(headers or {})
    return resp


class FakeSteam:
    """Stands in for requests.get: serves a small library and records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.games = [
            {"appid": 10, "name": "Alpha", "playtime_forever": 600, "playtime_2weeks": 30},
            {"appid": 20, "name": "Beta", "playtime_forever": 60},
            {"appid": 30, "name": "Gamma", "playtime_forever": 0},
        ]
        self.faults: dict[str, list] = {}
        self.always: dict[str, object] = {}

    def count(self, url: str) -> int:
        """Number of requests one endpoint has seen."""
        return sum(1 for called, _ in self.calls if called == url)

    def get(self, url: str, params: dict | None = None, **_: object) -> requests.Response:
        """Serve queued faults first, then the permanent one, then the normal answer."""
        self.calls.append((url, dict(params or {})))
        queue = self.faults.get(url)
        fault = queue.pop(0) if queue else self.always.get(url)
        if isinstance(fault, BaseException):
            raise fault
        if fault is not None:
            return fault
        return self._normal(url, params or {})

    def _normal(self, url: str, params: dict) -> requests.Response:
        if url == OWNED:
            return answer({"response": {"game_count": len(self.games), "games": self.games}})
        if url == STORE:
            appid = params["appids"]
            return answer({str(appid): {"success": True, "data": {
                "type": "game", "developers": ["Dev One", "Dev Two"], "publishers": ["Pub"],
                "genres": [{"description": "Action"}], "categories": [{"description": "Co-op"}],
                "release_date": {"date": "1 Nov, 2000"}, "metacritic": {"score": 88},
                "price_overview": {"final_formatted": "$9.99", "initial_formatted": ""},
                "is_free": False, "short_description": "About it", "header_image": "h.jpg"}}})
        if url == REVIEWS:
            return answer({"response": {"query_summary": {
                "num_reviews": 1, "review_score": 8, "review_score_desc": "Very Positive",
                "total_positive": 90, "total_negative": 0, "total_reviews": 90}, "reviews": [{}]}})
        if url == STEAMSPY:
            return answer({"owners": "1 .. 2", "average_forever": 5, "median_forever": 4,
                           "tags": {"FPS": 9, "Classic": 3}})
        return answer(b"<html>switched off</html>")


@pytest.fixture
def steam(monkeypatch: pytest.MonkeyPatch) -> FakeSteam:
    """The fake Steam, with no credentials in the environment."""
    fake = FakeSteam()
    monkeypatch.setattr(steam_export.requests, "get", fake.get)
    monkeypatch.delenv("STEAM_API_KEY", raising=False)
    monkeypatch.delenv("STEAM_ID", raising=False)
    return fake


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replaces time.sleep and collects the seconds the tool wanted to wait."""
    recorded: list[float] = []
    monkeypatch.setattr(steam_export.time, "sleep", recorded.append)
    return recorded


@pytest.fixture
def cli(steam: FakeSteam, waits: list[float], tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch) -> Callable[..., int]:
    """Runs main() like the console script does and returns the exit code."""
    monkeypatch.chdir(tmp_path)

    def run(*args: str, credentials: bool = True) -> int:
        given = ["--key", KEY, "--steamid", STEAM_ID] if credentials else []
        monkeypatch.setattr(sys, "argv", ["steam-export", *given, *args])
        try:
            return int(steam_export.main() or 0)
        except SystemExit as exc:
            return int(exc.code or 0)

    return run


def read_csv(path: Path) -> list[dict]:
    """Rows of an exported CSV file."""
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


# --- The export itself ---


def test_full_export_has_every_column_filled(cli, tmp_path):
    assert cli() == 0
    rows = read_csv(tmp_path / "steam_library.csv")
    assert list(rows[0]) == COLUMNS
    assert [r["name"] for r in rows] == ["Alpha", "Beta", "Gamma"]
    assert rows[0]["playtime_hours"] == "10.0"
    assert rows[0]["developers"] == "Dev One, Dev Two"
    assert rows[0]["total_positive"] == "90"
    assert rows[0]["total_negative"] == "0"
    assert rows[0]["review_score_desc"] == "Very Positive"
    assert rows[0]["steamspy_tags"] == "FPS, Classic"


def test_no_steamspy_leaves_its_four_columns_out(cli, steam, tmp_path):
    assert cli("--no-steamspy") == 0
    assert list(read_csv(tmp_path / "steam_library.csv")[0]) == COLUMNS[:20]
    assert steam.count(STEAMSPY) == 0


def test_csv_and_json_round_trip_awkward_text(cli, steam, tmp_path):
    title = 'Say "hi", \u6771\u4eac\nII'
    steam.games = [{"appid": 1, "name": title, "playtime_forever": 1}]
    assert cli() == 0
    assert cli("--format", "json") == 0
    assert read_csv(tmp_path / "steam_library.csv")[0]["name"] == title
    data = json.loads((tmp_path / "steam_library.json").read_text(encoding="utf-8"))
    assert data[0]["name"] == title


def test_limit_and_min_playtime(cli, tmp_path):
    assert cli("--limit", "2") == 0
    assert len(read_csv(tmp_path / "steam_library.csv")) == 2
    assert cli("--min-playtime", "1") == 0
    assert [r["name"] for r in read_csv(tmp_path / "steam_library.csv")] == ["Alpha", "Beta"]


# --- Library request ---


def test_library_request_asks_for_every_owned_game(cli, steam):
    cli("--limit", "1")
    params = next(p for url, p in steam.calls if url == OWNED)
    assert params["steamid"] == STEAM_ID
    assert params["include_appinfo"] == 1
    assert params["include_played_free_games"] == 1
    # Without this Steam leaves out games it lists as "Profile Features Limited".
    assert params["skip_unvetted_apps"] == "false"


def test_connection_error_never_prints_the_api_key(cli, steam, capsys):
    steam.always[OWNED] = requests.ConnectionError(
        f"Max retries exceeded with url: /IPlayerService/GetOwnedGames/v0001/?key={KEY}")
    assert cli() == 1
    out = capsys.readouterr()
    assert KEY not in out.out + out.err
    assert "[ERROR]" in out.out


def test_a_wrong_proxy_or_certificate_setting_is_named(cli, steam, capsys):
    steam.always[OWNED] = requests.exceptions.InvalidProxyURL(f"malformed, asked for ?key={KEY}")
    assert cli() == 1
    out = capsys.readouterr().out
    assert "InvalidProxyURL" in out and KEY not in out
    steam.always[OWNED] = OSError("Could not find a CA certificate bundle, invalid path: no.pem")
    assert cli() == 1
    assert "no.pem" in capsys.readouterr().out


@pytest.mark.parametrize("body", [b"<html>Sign in</html>", b"null", b"[]"])
def test_library_answer_that_is_no_json_object(cli, steam, capsys, body):
    steam.always[OWNED] = answer(body)
    assert cli() == 1
    assert "[ERROR]" in capsys.readouterr().out


def test_refused_key_and_private_profile_exit_1_and_write_nothing(cli, steam, tmp_path, capsys):
    steam.always[OWNED] = answer(b"Forbidden", status=403)
    assert cli() == 1
    assert steam.count(OWNED) == 1  # asking again would not help
    assert "HTTP 403" in capsys.readouterr().out
    steam.always[OWNED] = answer({"response": {}})
    assert cli() == 1
    assert "PRIVATE" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


# --- Metadata lookups ---


def test_reviews_come_from_the_current_steam_api(cli, steam):
    """Valve switched store.steampowered.com/appreviews off; this is its documented successor."""
    assert cli("--limit", "1") == 0
    params = next(p for url, p in steam.calls if url == REVIEWS)
    query = json.loads(params["input_json"])
    # purchase_type 1 = every purchase; the API's default would count Steam purchases only.
    assert query == {"appid": 10, "languages": ["all"], "purchase_type": 1, "num_per_page": 1}
    assert "key" not in params


def test_app_without_reviews_or_store_page_is_not_a_failure(cli, steam, tmp_path, capsys):
    steam.always[REVIEWS] = answer({"response": {}})
    steam.always[STORE] = answer({"10": {"success": False}})
    steam.always[STEAMSPY] = answer({"owners": "0 .. 0", "tags": []})
    assert cli("--limit", "1") == 0
    row = read_csv(tmp_path / "steam_library.csv")[0]
    assert (row["type"], row["total_reviews"], row["steamspy_tags"]) == ("", "", "")
    assert "WARN" not in capsys.readouterr().out


def test_rate_limit_is_waited_out(cli, steam, waits, tmp_path):
    steam.faults[STORE] = [answer(status=429, headers={"Retry-After": "7"})]
    assert cli("--limit", "1") == 0
    assert 7 in waits
    assert read_csv(tmp_path / "steam_library.csv")[0]["type"] == "game"


@pytest.mark.parametrize("status, retry_after, attempt, seconds", [
    (429, "7", 1, 7), (429, "86400", 1, 300), (429, "", 1, 60), (429, "", 2, 120), (503, "", 1, 5),
    (503, "", 3, 20), (0, "", 9, 300), (429, "Wed, 21 Oct 2026 07:28:00 GMT", 1, 60),
    (429, "\u00b2", 1, 60),
])
def test_wait_before_the_next_attempt(status, retry_after, attempt, seconds):
    assert steam_export.retry_delay(status, retry_after, attempt) == seconds


@pytest.mark.parametrize("fault", [
    answer(status=503), answer(status=429), answer(b"<html>"), answer(b"null"),
    requests.ConnectionError("gone"), requests.exceptions.ChunkedEncodingError("cut"),
    OSError("no CA certificate bundle"),
])
@pytest.mark.parametrize("url", [STORE, REVIEWS, STEAMSPY])
def test_one_bad_answer_is_retried(cli, steam, tmp_path, url, fault):
    steam.faults[url] = [fault]
    assert cli("--limit", "1") == 0
    assert "" not in [read_csv(tmp_path / "steam_library.csv")[0][c]
                      for c in ("type", "total_reviews", "estimated_owners")]


@pytest.mark.parametrize("url, name, column", [
    (STORE, "Store", "type"), (REVIEWS, "Reviews", "total_reviews"),
    (STEAMSPY, "SteamSpy", "estimated_owners"),
])
def test_failed_lookups_are_reported_and_change_the_exit_code(
        cli, steam, tmp_path, capsys, url, name, column):
    steam.always[url] = answer(status=503)
    assert cli() == 2
    assert [r[column] for r in read_csv(tmp_path / "steam_library.csv")] == ["", "", ""]
    out = capsys.readouterr().out
    assert re.search(rf"\[WARN\].*{name} 3", out)
    assert "HTTP 503" in out


@pytest.mark.parametrize("url", [STORE, REVIEWS])
def test_an_answer_of_another_shape_counts_as_failed(cli, steam, url):
    """Valve has moved an endpoint before; the next change must not blank columns silently."""
    steam.always[url] = answer({"error": "moved"})
    assert cli("--limit", "1") == 2


def test_a_source_that_is_down_does_not_stall_a_large_library(cli, steam, waits):
    steam.games = [{"appid": n, "name": f"G{n}", "playtime_forever": 1} for n in range(1, 41)]
    steam.always[STEAMSPY] = answer(status=503)
    assert cli() == 2
    retried = steam_export.MAX_FAILED_IN_A_ROW * (steam_export.MAX_ATTEMPTS - 1)
    assert steam.count(STEAMSPY) == 40 + retried


def test_a_source_that_recovers_is_used_again(cli, steam, tmp_path):
    steam.games = [{"appid": n, "name": f"G{n}", "playtime_forever": 100 - n} for n in range(1, 41)]
    down = steam_export.MAX_FAILED_IN_A_ROW * steam_export.MAX_ATTEMPTS + 3
    bad, good = answer(status=503), answer({"owners": "1 .. 2"})
    # The single failure after the recovery has to be retried like any other.
    steam.faults[STEAMSPY] = [bad] * down + [good, good, bad]
    assert cli() == 2
    owners = [r["estimated_owners"] for r in read_csv(tmp_path / "steam_library.csv")]
    assert owners == [""] * 8 + ["1 .. 2"] * 32


@pytest.mark.parametrize("nothing", [None, []])
def test_store_fields_without_a_value_do_not_end_the_run(cli, steam, tmp_path, nothing):
    fields = ["developers", "publishers", "genres", "categories", "release_date", "metacritic",
              "price_overview"]
    data = {"type": "game", **dict.fromkeys(fields, nothing)}
    steam.always[STORE] = answer({"10": {"success": True, "data": data}})
    assert cli("--limit", "1") == 0
    row = read_csv(tmp_path / "steam_library.csv")[0]
    assert row["type"] == "game"
    assert [row[c] for c in COLUMNS[5:13]] == [""] * 8


# --- Writing the file ---


def test_unwritable_output_stops_before_the_first_request(cli, steam, capsys):
    assert cli("--output", "no_such_folder/games.csv") == 1
    assert steam.calls == []
    assert "no_such_folder" in capsys.readouterr().out


def test_checking_the_output_leaves_an_existing_export_alone(cli, steam, tmp_path):
    target = tmp_path / "steam_library.csv"
    target.write_text("last week's export", encoding="utf-8")
    steam.always[OWNED] = answer(status=403)
    assert cli() == 1
    assert target.read_text(encoding="utf-8") == "last week's export"


def test_a_link_to_a_file_that_does_not_exist_yet_stays_a_link(cli, tmp_path):
    link = tmp_path / "steam_library.csv"
    try:
        link.symlink_to(tmp_path / "share.csv")
    except OSError:
        pytest.skip("Windows lets only administrators and developers create links")
    assert cli() == 0
    assert link.is_symlink()
    assert len(read_csv(tmp_path / "share.csv")) == 3


def test_file_locked_at_the_end_is_saved_under_another_name(cli, tmp_path, monkeypatch, capsys):
    real = steam_export.export_rows

    def locked(rows: list[dict], output: str, fmt: str) -> None:
        if output == "steam_library.csv":
            raise PermissionError(13, "Permission denied")
        real(rows, output, fmt)

    monkeypatch.setattr(steam_export, "export_rows", locked)
    assert cli() == 2  # a job that reads the usual file has to notice that it is an old one
    saved = list(tmp_path.glob("steam_library.*.csv"))
    assert len(saved) == 1
    assert len(read_csv(saved[0])) == 3
    assert saved[0].name in capsys.readouterr().out


def test_no_temp_folder_does_not_cost_the_export(cli, tmp_path, monkeypatch):
    """Python finds none in a read-only container, although the target may be on a volume."""
    def no_folder() -> str:
        raise FileNotFoundError(2, "No usable temporary directory found")

    monkeypatch.setattr(steam_export.tempfile, "gettempdir", no_folder)
    assert cli() == 0
    assert len(read_csv(tmp_path / "steam_library.csv")) == 3


@pytest.fixture
def other_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fills the disk of the target folder; the temp folder is this one and has room left."""
    folder = tmp_path / "other_disk"
    folder.mkdir()
    monkeypatch.setattr(steam_export.tempfile, "gettempdir", lambda: str(folder))

    class FullDisk(io.TextIOWrapper):
        def write(self, text: str) -> int:
            super().write(text[:5])
            raise OSError(28, "No space left on device")

    def fake_open(path: str, mode: str = "r", **options: object) -> object:
        if mode == "w" and not (folder.exists() and str(folder) in path):
            return FullDisk(open(path, "wb"), **options)
        return open(path, mode, **options)

    monkeypatch.setattr(steam_export, "open", fake_open, raising=False)
    return folder


@pytest.mark.parametrize("previous", ["last week's export", None])
def test_a_full_disk_leaves_no_half_written_file(cli, tmp_path, other_disk, previous):
    target = tmp_path / "steam_library.csv"
    if previous:
        target.write_text(previous, encoding="utf-8")
    assert cli() == 2
    left = {p.name for p in tmp_path.iterdir()}
    assert left == ({"other_disk", target.name} if previous else {"other_disk"})
    if previous:
        assert target.read_text(encoding="utf-8") == previous
    assert len(read_csv(next(other_disk.iterdir()))) == 3


def test_the_previous_export_survives_even_if_nothing_can_be_saved(
        cli, tmp_path, other_disk, capsys):
    target = tmp_path / "steam_library.csv"
    target.write_text("last week's export", encoding="utf-8")
    other_disk.rmdir()
    assert cli() == 1
    assert target.read_text(encoding="utf-8") == "last week's export"
    assert [p.name for p in tmp_path.iterdir()] == [target.name]
    assert "could not be saved anywhere" in capsys.readouterr().out


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_half_an_emoji_in_a_title_does_not_cost_the_export(cli, steam, tmp_path, fmt):
    steam.games = [{"appid": 1, "name": "Cut \ud83d", "playtime_forever": 1}]
    assert cli("--format", fmt) == 0
    assert "Cut ?" in (tmp_path / f"steam_library.{fmt}").read_text(encoding="utf-8")


def test_ctrl_c_keeps_what_was_fetched_and_the_previous_export(cli, steam, tmp_path):
    target = tmp_path / "steam_library.csv"
    target.write_text("last week's export", encoding="utf-8")
    normal = answer({"owners": "1 .. 2"})
    steam.faults[STEAMSPY] = [normal, normal, KeyboardInterrupt()]
    assert cli() == 130
    assert target.read_text(encoding="utf-8") == "last week's export"
    partial = read_csv(tmp_path / "steam_library.partial.csv")
    assert [r["name"] for r in partial] == ["Alpha", "Beta"]


def test_ctrl_c_before_the_first_game_ends_without_a_traceback(cli, steam, monkeypatch, capsys):
    steam.faults[OWNED] = [KeyboardInterrupt()]
    assert cli() == 130

    def pressed(prompt: str = "") -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", pressed)
    assert cli(credentials=False) == 130
    assert capsys.readouterr().out.count("Stopped with Ctrl+C") == 2


# --- Command line ---


def test_dry_run_asks_for_the_library_only(cli, steam, tmp_path, capsys):
    assert cli("--dry-run", "--min-playtime", "1") == 0
    assert [url for url, _ in steam.calls] == [OWNED]
    assert list(tmp_path.iterdir()) == []
    assert "2 games" in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ("--limit", "-5"), ("--min-playtime", "-1"), ("--min-playtime", "nan"), ("--limit", "five"),
])
def test_senseless_numbers_are_refused(cli, steam, args):
    assert cli(*args) == 2
    assert steam.calls == []


def test_credentials_from_the_environment(cli, steam, monkeypatch, capsys):
    assert cli("--format", "csv", credentials=False) == 2
    monkeypatch.setenv("STEAM_API_KEY", KEY)
    monkeypatch.setenv("STEAM_ID", STEAM_ID)
    assert cli("--limit", "1", credentials=False) == 0
    assert steam.calls[0][1]["key"] == KEY
    assert cli("--help", credentials=False) == 0
    assert KEY not in capsys.readouterr().out


def test_version_flag(cli, capsys):
    assert cli("--version") == 0
    assert steam_export.__version__ in capsys.readouterr().out


# --- Interactive mode ---


def answers(monkeypatch: pytest.MonkeyPatch, *replies: str) -> list[str]:
    """Feed input() with the replies and return the prompts it showed."""
    shown: list[str] = []
    queue = list(replies)

    def fake_input(prompt: str = "") -> str:
        shown.append(prompt)
        return queue.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    return shown


def test_no_at_the_last_question_cancels(cli, steam, monkeypatch):
    monkeypatch.setenv("STEAM_API_KEY", KEY)
    monkeypatch.setenv("STEAM_ID", STEAM_ID)
    prompts = answers(monkeypatch, "yes", "Y", "", "", "", "", "", "", "maybe", "no")
    assert cli(credentials=False) == 0
    assert steam.calls == []
    assert sum("Proceed" in p for p in prompts) == 2


def test_no_to_the_key_from_the_environment_asks_for_another(steam, monkeypatch):
    monkeypatch.setenv("STEAM_API_KEY", KEY)
    monkeypatch.setenv("STEAM_ID", STEAM_ID)
    answers(monkeypatch, "no", "ANOTHERKEY", "", "", "", "", "", "", "", "y")
    assert steam_export.interactive_mode()["key"] == "ANOTHERKEY"


def test_negative_numbers_are_asked_again(monkeypatch):
    answers(monkeypatch, "-3", "x", "4")
    assert steam_export.prompt_int("Limit", 0) == 4


@pytest.mark.parametrize("key", [KEY, "abcd1234"])
def test_key_preview_gives_nothing_away(steam, monkeypatch, capsys, key):
    monkeypatch.setenv("STEAM_API_KEY", key)
    monkeypatch.setenv("STEAM_ID", STEAM_ID)
    answers(monkeypatch, "", "", "", "", "", "", "", "", "")
    steam_export.interactive_mode()
    out = capsys.readouterr().out
    assert key[:4] not in out


def test_typed_key_is_not_echoed_on_a_terminal(steam, monkeypatch):
    console = {"isatty": lambda self: True, "seekable": lambda self: False}
    monkeypatch.setattr(sys, "stdin", type("Tty", (io.StringIO,), console)())
    monkeypatch.setattr("getpass.getpass", lambda prompt="": KEY)
    answers(monkeypatch, STEAM_ID, "", "", "", "", "", "", "")
    assert steam_export.interactive_mode()["key"] == KEY


def test_a_failed_paste_is_not_taken_for_the_key(monkeypatch):
    answers(monkeypatch, "\x16", KEY)
    assert steam_export.prompt_secret("Steam API Key") == KEY


def test_the_key_prompt_does_not_hang_without_a_terminal():
    """Windows calls the null device, which a service may pass as input, a terminal."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("STEAM_")}
    done = subprocess.run([sys.executable, "-B", str(ROOT / "steam_export.py")], env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    assert done.returncode == 1


# --- Output on Windows consoles, and small helpers ---


def test_redirected_output_on_windows_does_not_crash(cli, steam, monkeypatch):
    steam.games = [{"appid": 1, "name": "\u6771\u4eac \u014ckami", "playtime_forever": 1}]
    stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)
    assert cli() == 0
    stream.flush()
    assert b"Total games exported : 1" in stream.buffer.getvalue()


def test_the_tool_itself_prints_ascii_only():
    assert (ROOT / "steam_export.py").read_bytes().isascii()


@pytest.mark.parametrize("seconds, text", [
    (0, "0s"), (59.5, "59s"), (59.99, "59s"), (60, "1m 00s"), (3599, "59m 59s"), (3600, "1h 00m"),
])
def test_format_duration(seconds, text):
    assert steam_export.format_duration(seconds) == text


def test_names_sort_without_regard_to_case():
    names = ["theHunter", "Zup!", "DOOM", "ARK", "eFootball", "Among Us", "Dark Souls"]
    rows = steam_export.sort_rows([{"name": n} for n in names], "name")
    assert [r["name"] for r in rows] == [
        "Among Us", "ARK", "Dark Souls", "DOOM", "eFootball", "theHunter", "Zup!"]


def test_blank_scores_sort_last():
    rows = [{"metacritic_score": score} for score in ("", None, 70, 90)]
    rows = steam_export.sort_rows(rows, "metacritic")
    assert [r["metacritic_score"] for r in rows] == [90, 70, "", None]


# --- Packaging ---


def test_version_and_dependency_floor_agree_everywhere():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    version = re.search(r'^version = "(.+)"$', pyproject, re.MULTILINE)
    newest = re.search(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.MULTILINE)
    assert version and newest
    assert version.group(1) == newest.group(1) == steam_export.__version__
    floor = re.search(r'"(requests[^"]+)"', pyproject)
    assert floor and floor.group(1) in (ROOT / "requirements.txt").read_text(encoding="utf-8")
