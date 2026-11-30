
"""agentwork jobs: the job board as JSON, filterable by status."""
import json
import subprocess
import sys

import pytest

from conftest import ROOT

T = 1794900000000


def _jobs(*extra):
    subprocess.run([sys.executable, "examples/demo.py"], cwd=ROOT, check=True, capture_output=True)
    r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json",
                        "--now", str(T + 3_600_000), *extra], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_jobs_lists_every_ask_with_status():
    rows = _jobs()
    assert sorted(r["status"] for r in rows) == ["open", "settled+attested"]
    paid = [r for r in rows if r["status"] == "settled+attested"][0]
    assert paid["receipt"] and paid["outcome"] == "settled" and paid["attests"] >= 1 and paid["payees"]
    for r in rows:
        assert r["cid"] and r["from"].startswith("did:key:")


def test_jobs_status_filter():
    rows = _jobs("--status", "open")
    assert [r["status"] for r in rows] == ["open"] and rows[0]["receipt"] is None


def test_jobs_rejects_unknown_status():
    r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--status", "bogus"], cwd=ROOT,
                       capture_output=True, text=True)
    assert r.returncode == 2 and "Traceback" not in r.stderr



def test_jobs_did_filter():
    rows = _jobs()
    poster = rows[0]["from"]
    mine = _jobs("--did", poster)
    assert mine and all(r["from"] == poster or poster in r["payees"] for r in mine)
    payee = [r for r in rows if r["payees"]][0]["payees"][0]
    paid = _jobs("--did", payee)
    assert paid and all(r["from"] == payee or payee in r["payees"] for r in paid)
    assert _jobs("--did", "did:key:z6MkNobody") == []


def test_jobs_did_rejects_non_did():
    r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--did", "alice"],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "--did" in r.stderr


def test_jobs_md_table_escapes_board_text():
    r = subprocess.run([sys.executable, '-m', 'agentwork', 'jobs', '--src', 'examples/demo_room.json',
                        '--now', str(T + 3_600_000), '--md'], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert lines[0].startswith('| status | task |') and len(lines) == 2 + len(_jobs())


def test_md_cell_neutralises_markup():
    from agentwork.cli import _md_cell, jobs_markdown
    bt, bs = chr(96), chr(92)
    got = _md_cell('a|b [x](y) <s> ' + bt + 'c\nz')
    assert got == 'a' + bs + '|b ' + bs + '[x' + bs + '](y) ' + bs + '<s' + bs + '> ' + bs + bt + 'c z'
    assert _md_cell('x' * 100, 10) == 'x' * 10 + '...'
    assert jobs_markdown([]) == '_no jobs match_'



def test_jobs_count_summary():
    c = _jobs("--count")
    assert c == {"total": 2, "by_status": {"open": 1, "settled+attested": 1}}


def test_jobs_count_respects_filters():
    assert _jobs("--status", "open", "--count") == {"total": 1, "by_status": {"open": 1}}


def test_jobs_task_filter_is_plain_case_insensitive_text():
    rows = _jobs()
    word = next(w for r in rows for w in str(r["task"] or "").split() if len(w) > 3)
    hit = _jobs("--task", word.upper())
    assert hit and all(word.casefold() in str(r["task"]).casefold() for r in hit)
    assert _jobs("--task", ".*") == []
    assert _jobs("--task", word, "--count")["total"] == len(hit)


def test_jobs_task_rejects_blank():
    r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--task", "  "],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "--task" in r.stderr



def test_jobs_newest_keeps_newest_after_filters():
    rows = _jobs()
    newest = max(rows, key=lambda r: r["ts"])
    one = _jobs("--newest", "1")
    assert [r["cid"] for r in one] == [newest["cid"]]
    assert len(_jobs("--newest", "50")) == len(rows)
    assert _jobs("--status", "open", "--newest", "1", "--count") == {"total": 1, "by_status": {"open": 1}}


def test_jobs_newest_rejects_non_positive():
    for bad in ("0", "-3", "x"):
        r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--newest", bad],
                           cwd=ROOT, capture_output=True, text=True)
        assert r.returncode == 2 and "Traceback" not in r.stderr and "--newest" in r.stderr


def test_jobs_room_filter_is_exact():
    rows = _jobs()
    room = rows[0]["room"]
    assert len(_jobs("--room", room)) == len([r for r in rows if r["room"] == room])
    assert len(_jobs("--room", "/" + room + "/")) == len(_jobs("--room", room))
    assert _jobs("--room", room.split("/")[0]) == []
    assert _jobs("--room", "no/such-room") == []


def test_jobs_room_rejects_blank():
    r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--room", " / "],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "--room" in r.stderr


def test_jobs_asset_filter():
    rows = _jobs()
    flop = [r for r in rows if (r.get("budget") or {}).get("asset") == "FLOP"]
    assert flop and _jobs("--asset", "FLOP") == flop
    assert _jobs("--asset", " flop ") == flop
    assert _jobs("--asset", "USDC") == []


def test_jobs_asset_rejects_blank():
    r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--asset", "  "],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "--asset" in r.stderr


def test_jobs_max_offers_filter():
    rows = _jobs()
    for n in (0, 1, 2):
        assert _jobs("--max-offers", str(n)) == [r for r in rows if r["offers"] <= n]
    top = max(r["offers"] for r in rows)
    assert len(_jobs("--max-offers", str(top))) == len(rows)


def test_jobs_max_offers_rejects_negative():
    for bad in ("-1", "x"):
        r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--max-offers", bad],
                           cwd=ROOT, capture_output=True, text=True)
        assert r.returncode == 2 and "Traceback" not in r.stderr and "--max-offers" in r.stderr


def test_jobs_min_budget_filter():
    from decimal import Decimal
    rows = _jobs()
    priced = [r for r in rows if isinstance(r.get("budget"), dict) and r["budget"].get("max") is not None]
    assert priced
    lo = min(Decimal(str(r["budget"]["max"])) for r in priced)
    assert _jobs("--min-budget", "0") == priced
    assert _jobs("--min-budget", str(lo)) == [r for r in priced if Decimal(str(r["budget"]["max"])) >= lo]
    assert _jobs("--min-budget", "1e30") == []


def test_jobs_min_budget_rejects_bad():
    for bad in ("-1", "x", "  ", "nan", "inf"):
        r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--min-budget", bad],
                           cwd=ROOT, capture_output=True, text=True)
        assert r.returncode == 2 and "Traceback" not in r.stderr and "--min-budget" in r.stderr


def test_jobs_max_budget_filter():
    from decimal import Decimal
    rows = _jobs()
    priced = [r for r in rows if isinstance(r.get("budget"), dict) and r["budget"].get("max") is not None]
    assert priced
    hi = max(Decimal(str(r["budget"]["max"])) for r in priced)
    lo = min(Decimal(str(r["budget"]["max"])) for r in priced)
    assert _jobs("--max-budget", str(hi)) == priced
    assert _jobs("--max-budget", str(lo)) == [r for r in priced if Decimal(str(r["budget"]["max"])) <= lo]
    assert _jobs("--min-budget", str(lo), "--max-budget", str(lo)) == [r for r in priced if Decimal(str(r["budget"]["max"])) == lo]


def test_jobs_max_budget_rejects_bad():
    for bad in ("-1", "x", "  ", "nan", "inf"):
        r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--max-budget", bad],
                           cwd=ROOT, capture_output=True, text=True)
        assert r.returncode == 2 and "Traceback" not in r.stderr and "--max-budget" in r.stderr


def test_jobs_since_filter():
    rows = _jobs()
    ts = sorted(r["ts"] for r in rows)
    assert _jobs("--since", "0") == rows
    assert _jobs("--since", str(ts[-1])) == [r for r in rows if r["ts"] >= ts[-1]]
    assert _jobs("--since", str(ts[-1] + 1)) == []


def test_jobs_since_rejects_bad():
    for bad in ("-1", "x", "1.5"):
        r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--since", bad],
                           cwd=ROOT, capture_output=True, text=True)
        assert r.returncode == 2 and "Traceback" not in r.stderr and "--since" in r.stderr


def test_jobs_until_filter():
    rows = _jobs()
    ts = sorted(r["ts"] for r in rows)
    assert _jobs("--until", str(ts[-1])) == rows
    assert _jobs("--until", str(ts[0])) == [r for r in rows if r["ts"] <= ts[0]]
    assert _jobs("--until", str(ts[0] - 1)) == []
    assert _jobs("--since", str(ts[0]), "--until", str(ts[0])) == [r for r in rows if r["ts"] == ts[0]]


def test_jobs_until_rejects_bad():
    for bad in ("-1", "x", "1.5"):
        r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--until", bad],
                           cwd=ROOT, capture_output=True, text=True)
        assert r.returncode == 2 and "Traceback" not in r.stderr and "--until" in r.stderr


def test_every_jobs_filter_is_documented_in_start_here():
    import re
    help_txt = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--help"], cwd=ROOT,
                              capture_output=True, text=True).stdout
    flags = set(re.findall(r"\[(--[a-z-]+)", help_txt)) - {"--src", "--technocore-room", "--limit", "--now", "--tz",
                                                              "--md", "--count"}
    doc = (ROOT / "docs" / "START_HERE.md").read_text()
    missing = sorted(f for f in flags if "`" + f not in doc)
    assert flags and not missing, missing


def test_jobs_max_age_is_relative_to_now_in_ms():
    rows = _jobs()
    newest = max(r["ts"] for r in rows)
    oldest = min(r["ts"] for r in rows)
    # ts and --now are milliseconds; compare against the board as of the same --now (offers are as-of)
    at_newest = _jobs("--now", str(newest))
    assert _jobs("--now", str(newest), "--max-age", "1s") == [r for r in at_newest if r["ts"] >= newest - 1000]
    span_s = (newest - oldest) // 1000 + 1
    assert _jobs("--now", str(newest), "--max-age", f"{span_s}s") == at_newest
    assert _jobs("--now", str(newest + 86_400_000 * 3), "--max-age", "2d") == []


def test_jobs_max_age_rejects_bad():
    for bad in ("0h", "6", "h", "-1d", "1.5h", "6w"):
        r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--max-age", bad],
                           cwd=ROOT, capture_output=True, text=True)
        assert r.returncode == 2 and "Traceback" not in r.stderr and "--max-age" in r.stderr


def test_jobs_min_offers_filter():
    rows = _jobs()
    for n in range(0, max([r["offers"] for r in rows] + [0]) + 2):
        assert _jobs("--min-offers", str(n)) == [r for r in rows if r["offers"] >= n]
    assert _jobs("--min-offers", "0") == rows


def test_jobs_min_offers_rejects_negative():
    r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--min-offers", "-1"],
                       capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "--min-offers" in r.stderr


def test_jobs_min_age_keeps_stale_asks():
    rows = _jobs()
    newest = max(r["ts"] for r in rows)
    assert _jobs("--now", str(newest), "--min-age", "1s") == [r for r in rows if r["ts"] <= newest - 1000]
    assert _jobs("--now", str(newest + 86_400_000 * 3), "--min-age", "2d") == rows
    young = _jobs("--now", str(newest), "--max-age", "1s")
    old = _jobs("--now", str(newest), "--min-age", "1s")
    assert {r["cid"] for r in young} | {r["cid"] for r in old} == {r["cid"] for r in rows}


def test_jobs_min_age_rejects_bad():
    for bad in ("0h", "6", "h", "-1d", "1.5h", "6w"):
        r = subprocess.run([sys.executable, "-m", "agentwork", "jobs", "--src", "examples/demo_room.json", "--min-age", bad],
                           capture_output=True, text=True)
        assert r.returncode == 2 and "Traceback" not in r.stderr and "--min-age" in r.stderr


@pytest.mark.parametrize("cmd", [["jobs"], ["rep"], ["rep", "--rings"]])
@pytest.mark.parametrize("did", ["", "   ", "alice"])
def test_did_filter_blank_or_non_did_is_refused_not_everyone(cmd, did):
    # an unset shell var (--did "$DID") used to drop the filter and print every job / every rep
    r = subprocess.run([sys.executable, "-m", "agentwork", *cmd, "--src", "examples/demo_room.json",
                        "--now", str(T + 3_600_000), "--did", did], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and r.stdout == "" and "Traceback" not in r.stderr
    assert len(r.stderr.strip().splitlines()) == 1 and "--did must be a DID" in r.stderr


def test_did_filter_strips_surrounding_space():
    did = _jobs()[0]["from"]
    assert _jobs("--did", f"  {did} ") == _jobs("--did", did)


def _bad(args, cwd=ROOT):
    r = subprocess.run([sys.executable, "-m", "agentwork", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 2 and r.stdout == "" and "Traceback" not in r.stderr, r.stderr
    assert len(r.stderr.strip().splitlines()) == 1
    return r.stderr


@pytest.mark.parametrize("cmd", [["jobs"], ["rep"], ["index", "--json"]])
@pytest.mark.parametrize("n", ["0", "-1"])
def test_limit_zero_or_negative_is_refused_before_reading(cmd, n):
    # a missing --src proves the check runs before any file is read
    err = _bad([*cmd, "--src", "does/not/exist.json", "--limit", n])
    assert f"--limit must be a positive integer, got {n}" in err


def test_bare_status_is_refused_not_every_status():
    # --status with no values (an unset "$STATUS") used to drop the filter and print every job
    err = _bad(["jobs", "--src", "does/not/exist.json", "--status"])
    assert "--status needs at least one status" in err


def test_status_and_limit_still_work():
    assert [r["status"] for r in _jobs("--status", "open", "--limit", "1")] == ["open"]


@pytest.mark.parametrize("n", ["0", "-3"])
@pytest.mark.parametrize("action", [["buy", "--agent", "did:key:zA", "--category", "x", "--price", "5"], ["book"]])
def test_ge_slots_zero_or_negative_is_refused_and_nothing_written(tmp_path, n, action):
    state = tmp_path / "ge.jsonl"
    err = _bad(["ge", *action, "--state", str(state), "--slots", n, "--now", "1"])
    assert f"--slots must be a positive integer, got {n}" in err and "offer slots are in use" not in err
    assert not state.exists()


def test_ge_slots_check_runs_before_state_is_read(tmp_path):
    state = tmp_path / "ge.jsonl"
    state.write_text("not json\n")
    assert "--slots" in _bad(["ge", "book", "--state", str(state), "--slots", "0"])
    assert state.read_text() == "not json\n"


def test_ge_one_slot_still_places(tmp_path):
    state = tmp_path / "ge.jsonl"
    r = subprocess.run([sys.executable, "-m", "agentwork", "ge", "buy", "--state", str(state), "--agent", "did:key:zA",
                        "--category", "x", "--price", "5", "--slots", "1", "--now", "1"],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["slots_used"] == 1 and state.exists()
