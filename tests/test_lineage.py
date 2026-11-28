import json
import subprocess
import sys

import pytest

from agentwork import codec, lineage
from agentwork.didkey import SigningKey, save_key
from conftest import ROOT

T = 1794000000000


def make(tmp_path, keys, tomb=True):
    log = lineage.LineageLog(tmp_path / "lin.jsonl")
    k1, k2 = keys["a"], keys["b"]
    log.incept(k1, "demo agent", name="demo", model="model-1", next_key=k2.did, ts=T)
    log.append(k1, "entry", what="commit", ref="abc123", ts=T + 1)
    log.append(k1, "checkpoint", ts=T + 2)
    log.append(k1, "handoff", from_model="model-1", to_model="model-2", summary="open threads: none", ts=T + 3)
    log.append(k1, "rotation", new_key=k2.did, ts=T + 4)
    log.append(k2, "entry", what="note", ref="continuing", ts=T + 5)
    if tomb:
        log.append(k2, "tombstone", reason="retired", epitaph="built the demo", ts=T + 6)
    return log


def test_chain_verifies(tmp_path, keys):
    log = make(tmp_path, keys)
    rep = lineage.verify_chain(log.lines())
    assert rep.ok and rep.entries == 7 and rep.tombstoned and rep.current_key == keys["b"].did
    assert rep.lin.startswith("lin:0x") and rep.handoffs[0]["to_model"] == "model-2"


def test_append_after_tombstone_refused(tmp_path, keys):
    log = make(tmp_path, keys)
    with pytest.raises(ValueError):
        log.append(keys["b"], "entry", what="note", ref="x")


def mutated(lines, i, f):
    env = json.loads(lines[i][5:]); f(env)
    return lines[:i] + ["agb1 " + codec.canonical(env)] + lines[i + 1:]


@pytest.mark.parametrize("case", ["delete", "reorder", "edit", "resign-edit", "old-key-after-rotation", "extra-after-tomb"])
def test_tamper_detected(tmp_path, keys, case):
    lines = make(tmp_path, keys).lines()
    if case == "delete":
        lines = lines[:2] + lines[3:]
    elif case == "reorder":
        lines[1], lines[2] = lines[2], lines[1]
    elif case == "edit":
        lines = mutated(lines, 1, lambda e: e["b"].update(ref="other"))
    elif case == "resign-edit":
        env = json.loads(lines[1][5:]); env["b"]["ref"] = "other"
        e2 = codec.build(keys["a"], "lineage", env["room"], env["b"], ts=env["ts"])
        lines[1] = codec.encode(e2)  # validly signed, but breaks the next entry's prev
    elif case == "old-key-after-rotation":
        st = lineage.verify_chain(lines[:6])
        prev = json.loads(lines[5][5:])["cid"]
        lines = lines[:6] + [codec.encode(codec.build(keys["a"], "lineage", "lineage/" + st.lin,
                                                      {"kind": "entry", "seq": 6, "lin": st.lin, "prev": prev, "what": "note", "ref": "x"}, ts=T + 9))]
    elif case == "extra-after-tomb":
        st = lineage.verify_chain(lines)
        lines.append(codec.encode(codec.build(keys["b"], "lineage", "lineage/" + st.lin,
                                              {"kind": "entry", "seq": 7, "lin": st.lin, "prev": st.head, "what": "note", "ref": "x"}, ts=T + 9)))
    assert not lineage.verify_chain(lines).ok


def test_rotation_must_match_commitment(tmp_path, keys):
    log = lineage.LineageLog(tmp_path / "l.jsonl")
    log.incept(keys["a"], "x", next_key=keys["b"].did, ts=T)
    before = log.lines()
    with pytest.raises(ValueError, match="committed next_key_hash"):  # writer refuses; log untouched
        log.append(keys["a"], "rotation", new_key=keys["c"].did, ts=T + 1)
    assert log.lines() == before
    inc = json.loads(before[0][len(codec.PREFIX):])
    bad = codec.build(keys["a"], "lineage", "lineage/lin:" + inc["cid"], {"kind": "rotation", "seq": 1, "lin": "lin:" + inc["cid"],
                      "prev": inc["cid"], "new_key": keys["c"].did}, ts=T + 1)
    assert "committed" in " ".join(lineage.verify_chain(before + [codec.encode(bad)]).errors)  # verifier still checks


def test_cli_verify(tmp_path, keys):
    log = make(tmp_path, keys, tomb=False)
    kf = tmp_path / "k.seed"
    save_key(keys["b"], kf)
    assert oct(kf.stat().st_mode & 0o777) == "0o600"
    run = lambda *a: subprocess.run([sys.executable, "-m", "agentwork", *a], cwd=ROOT, capture_output=True, text=True)
    r = run("lineage", "verify", "--log", str(log.path))
    assert r.returncode == 0 and json.loads(r.stdout)["ok"]
    r = run("lineage", "tombstone", "--log", str(log.path), "--key", str(kf), "--fields", '{"reason":"done"}')
    assert r.returncode == 0, r.stderr
    assert lineage.verify_chain(log.lines()).tombstoned
    log.path.write_text("\n".join(log.lines()[:-2] + log.lines()[-1:]) + "\n")
    assert run("lineage", "verify", "--log", str(log.path)).returncode == 1


@pytest.mark.parametrize("layout", ["no-final-newline", "trailing-blank", "blank-between", "crlf"])
def test_append_survives_log_layout(tmp_path, keys, layout):
    # verify_chain skips blank lines and a missing final "\n"; append must too, or it either crashes
    # (blank last line: JSONDecodeError) or glues the new entry onto the last line and bricks the log
    log = make(tmp_path, keys, tomb=False)
    lines = log.lines()
    text = {"no-final-newline": "\n".join(lines),
            "trailing-blank": "\n".join(lines) + "\n\n \n",
            "blank-between": "\n".join(lines[:3]) + "\n\n" + "\n".join(lines[3:]) + "\n",
            "crlf": "\r\n".join(lines)}[layout]
    log.path.write_bytes(text.encode("ascii"))
    assert lineage.verify_chain(log.path.read_text().splitlines()).ok
    log.append(keys["b"], "checkpoint", ts=T + 7)
    log.append(keys["b"], "entry", what="note", ref="after", ts=T + 8)
    rep = lineage.verify_chain(log.path.read_text().splitlines())
    assert rep.ok and rep.entries == 8, rep.errors
    assert log.lines() == lines + log.lines()[6:] and len(log.lines()) == 8


def test_incept_on_blank_only_log(tmp_path, keys):
    p = tmp_path / "l.jsonl"
    p.write_text("\n \n")  # verify calls this an empty log, so init must not claim it has an inception
    log = lineage.LineageLog(p)
    log.incept(keys["a"], "x", ts=T)
    assert lineage.verify_chain(log.lines()).ok and len(log.lines()) == 1


@pytest.mark.parametrize("skew_ms", [1500, 60_000])
def test_append_default_ts_survives_clock_behind_last_entry(tmp_path, keys, skew_ms):
    # a restarted agent whose clock reads behind the last entry (host clock skew, NTP step, or an
    # entry written by another machine) must still append with no explicit ts: the entry takes
    # max(now, last ts) so ts stays non-decreasing instead of "timestamp goes backwards" forever
    import time
    ahead = int(time.time() * 1000) + skew_ms
    log = lineage.LineageLog(tmp_path / "l.jsonl")
    log.incept(keys["a"], "x", ts=ahead)
    log.append(keys["a"], "entry", what="note", ref="after-restart")
    log.append(keys["a"], "checkpoint")
    rep = lineage.verify_chain(log.lines())
    assert rep.ok and rep.entries == 3, rep.errors
    ts = [json.loads(l[len(codec.PREFIX):])["ts"] for l in log.lines()]
    assert ts[1] >= ahead and ts[2] >= ts[1]


def test_append_explicit_backwards_ts_still_refused(tmp_path, keys):
    log = lineage.LineageLog(tmp_path / "l.jsonl")
    log.incept(keys["a"], "x", ts=T)
    with pytest.raises(ValueError, match="timestamp goes backwards"):
        log.append(keys["a"], "entry", what="note", ref="r", ts=T - 1)
    assert len(log.lines()) == 1


def test_anchor_detects_rollback_and_rewrite(tmp_path, keys):
    log = make(tmp_path, keys)
    lines = log.lines()
    full = lineage.verify_chain(lines)
    head = (full.entries - 1, full.head)
    assert lineage.verify_chain(lines, anchor=head).ok
    mid = codec.decode(lines[3])["cid"]
    assert lineage.verify_chain(lines, anchor=(3, mid)).ok  # an older anchor still passes on a longer log
    assert lineage.verify_chain(lines[:5]).ok  # a truncated log alone looks fine
    rep = lineage.verify_chain(lines[:5], anchor=head)
    assert not rep.ok and "rolled back" in rep.errors[0]
    rep = lineage.verify_chain(lines, anchor=(3, "0x" + "00" * 32))
    assert not rep.ok and "does not match anchor" in rep.errors[0]


@pytest.mark.parametrize("bad", [(-1, "0xab"), (True, "0xab"), (1.0, "0xab"), (1, ""), (1, None), (1,), "1:0xab"])
def test_anchor_malformed_refused(tmp_path, keys, bad):
    rep = lineage.verify_chain(make(tmp_path, keys).lines(), anchor=bad)
    assert not rep.ok and "anchor must be" in rep.errors[0]


def test_cli_lineage_verify_anchor(tmp_path, keys):
    log = make(tmp_path, keys)
    lines = log.lines()
    head = lineage.verify_chain(lines)
    short = tmp_path / "short.jsonl"
    short.write_text("\n".join(lines[:4]) + "\n")
    def run(*a):
        return subprocess.run([sys.executable, "-m", "agentwork", "lineage", "verify", *a], cwd=ROOT, capture_output=True, text=True)
    assert run("--log", str(log.path), "--anchor", f"{head.entries - 1}:{head.head}").returncode == 0
    r = run("--log", str(short), "--anchor", f"{head.entries - 1}:{head.head}")
    assert r.returncode == 1 and "rolled back" in r.stdout
    r = run("--log", str(log.path), "--anchor", "x:y")
    assert r.returncode != 0 and "SEQ:CID" in r.stderr
