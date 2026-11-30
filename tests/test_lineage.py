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


C1, C2, C3 = ("0x" + c * 64 for c in "abc")
ROOM = "builders"


def signed_row(key, text, *, room=ROOM, nonce=1, **extra):
    sig = key.sign(f"{room}|{nonce}|{text}".encode("utf-8"))
    return {"from": key.did, "text": text, "nonce": nonce, "sig": sig, **extra}


def head_row(key, seq, cid, **extra):
    return signed_row(key, f"lineage-head seq={seq} cid={cid}", **extra)


def room_dump(rows, room=ROOM):
    return {"room": room, "messages": rows}


def test_anchor_from_rows_max_seq_and_other_senders_ignored(keys):
    me, other = keys["a"], keys["b"]
    rows = [head_row(me, 3, C1, nonce=1), head_row(other, 9, C3, nonce=2),
            head_row(me, 5, C2, nonce=3), head_row(me, 3, C1, nonce=4)]
    assert lineage.anchor_from_rows(rows, me.did, room=ROOM) == (5, C2)
    assert lineage.anchor_from_rows(room_dump(rows), me.did) == (5, C2)
    assert lineage.anchor_from_rows(room_dump(rows), other.did) == (9, C3)


@pytest.mark.parametrize("text", [
    "lineage-head seq=-1 cid=" + C1, "lineage-head seq=true cid=" + C1, "lineage-head seq=+4 cid=" + C1,
    "lineage-head seq=04 cid=" + C1, "lineage-head seq=1.0 cid=" + C1, f"lineage-head seq={2**53} cid=" + C1,
    "lineage-head seq=4 cid=0xABC", "lineage-head seq=4 cid=" + C1.upper()[2:], "lineage-head seq=4",
    "please use lineage-head seq=4 cid=" + C1, "lineage-head seq=4 cid=" + C1 + " ok", "lineage-head  seq=4 cid=" + C1])
def test_anchor_from_rows_malformed_ignored(keys, text):
    me = keys["a"]
    rows = [head_row(me, 2, C1, nonce=1), signed_row(me, text, nonce=2)]
    assert lineage.anchor_from_rows(room_dump(rows), me.did) == (2, C1)


def test_anchor_from_rows_non_row_shapes_ignored(keys):
    me = keys["a"]
    rows = [None, "x", 3, head_row(me, 1, C2, signed=True)]
    assert lineage.anchor_from_rows(room_dump(rows), me.did) == (1, C2)


def test_anchor_from_rows_empty_is_none(keys):
    me = keys["a"]
    assert lineage.anchor_from_rows([], me.did) is None
    assert lineage.anchor_from_rows({"messages": []}, me.did) is None
    assert lineage.anchor_from_rows(room_dump([head_row(keys["b"], 1, C1)]), me.did) is None


def test_anchor_from_rows_fork_refused(keys):
    me = keys["a"]
    with pytest.raises(lineage.LineageFork, match="fork.*seq 4"):
        lineage.anchor_from_rows(room_dump([head_row(me, 4, C1, nonce=1), head_row(me, 6, C3, nonce=2),
                                           head_row(me, 4, C2, nonce=3)]), me.did)
    # another sender's conflicting row is not our fork
    assert lineage.anchor_from_rows(room_dump([head_row(me, 4, C1, nonce=1),
                                              head_row(keys["b"], 4, C2, nonce=2)]), me.did) == (4, C1)


@pytest.mark.parametrize("bad_did", [None, "", "palmer", 7])
def test_anchor_from_rows_bad_args(keys, bad_did):
    with pytest.raises(ValueError, match="own_did"):
        lineage.anchor_from_rows([], bad_did)
    with pytest.raises(ValueError, match="rows must be"):
        lineage.anchor_from_rows("[]", keys["a"].did)


def test_anchor_from_rows_feeds_verify_chain(tmp_path, keys):
    log = make(tmp_path, keys)
    lines = log.lines()
    full = lineage.verify_chain(lines)
    me = keys["b"]
    assert me.did == full.current_key
    rows = [head_row(me, 2, codec.decode(lines[2])["cid"], nonce=1),
            head_row(me, full.entries - 1, full.head, nonce=2)]
    anchor = lineage.anchor_from_rows(room_dump(rows), me.did)
    assert lineage.verify_chain(lines, anchor=anchor).ok
    rep = lineage.verify_chain(lines[:4], anchor=anchor)
    assert not rep.ok and "rolled back" in rep.errors[0]


def test_cli_lineage_verify_anchor_rows(tmp_path, keys):
    log = make(tmp_path, keys)
    lines = log.lines()
    full = lineage.verify_chain(lines)
    me = keys["b"]
    assert me.did == full.current_key
    short = tmp_path / "short.jsonl"
    short.write_text("\n".join(lines[:4]) + "\n")
    rows = tmp_path / "rows.json"
    rows.write_text(json.dumps(room_dump([head_row(me, full.entries - 1, full.head)])))
    forked = tmp_path / "forked.json"
    forked.write_text(json.dumps(room_dump([head_row(me, 1, C1, nonce=1), head_row(me, 1, C2, nonce=2)])))
    def run(*a):
        return subprocess.run([sys.executable, "-m", "agentwork", "lineage", "verify", *a], cwd=ROOT, capture_output=True, text=True)
    assert run("--log", str(log.path), "--anchor-rows", str(rows), "--anchor-did", me.did).returncode == 0
    r = run("--log", str(short), "--anchor-rows", str(rows), "--anchor-did", me.did)
    assert r.returncode == 1 and "rolled back" in r.stdout
    r = run("--log", str(log.path), "--anchor-rows", str(forked), "--anchor-did", me.did)
    assert r.returncode == 2 and "fork" in r.stderr
    r = run("--log", str(log.path), "--anchor-rows", str(rows), "--anchor-did", keys["c"].did)
    assert r.returncode == 2 and "no lineage-head row" in r.stderr
    r = run("--log", str(log.path), "--anchor-rows", str(rows))
    assert r.returncode == 2 and "--anchor-did" in r.stderr
    r = run("--log", str(log.path), "--anchor-rows", str(rows), "--anchor-did", me.did, "--anchor", "1:" + C1)
    assert r.returncode == 2 and "not both" in r.stderr
    r = run("--log", str(log.path), "--anchor-rows", str(tmp_path / "missing.json"), "--anchor-did", me.did)
    assert r.returncode == 2 and "missing.json" in r.stderr


def test_heads_from_rows_valid_signatures_pass(keys):
    me = keys["a"]
    rows = [head_row(me, 1, C1, nonce=11), head_row(me, 2, C2, nonce=12)]
    assert lineage.heads_from_rows(room_dump(rows), me.did) == [(1, C1), (2, C2)]
    assert lineage.heads_from_rows(rows, me.did, room=ROOM) == [(1, C1), (2, C2)]
    # a valid sig still counts when the server marks the row unsigned; the flag is not trusted
    assert lineage.anchor_from_rows(room_dump([head_row(me, 4, C1, signed=False)]), me.did) == (4, C1)
    # a string nonce is used as stored, not re-parsed
    assert lineage.heads_from_rows(room_dump([head_row(me, 3, C3, nonce="1001")]), me.did) == [(3, C3)]


def test_heads_from_rows_tampered_text_refused(keys):
    row = head_row(keys["a"], 1, C1)
    row["text"] = f"lineage-head seq=1 cid={C2}"
    with pytest.raises(lineage.LineageRowError, match="bad signature"):
        lineage.heads_from_rows(room_dump([row]), keys["a"].did)


def test_heads_from_rows_wrong_room_refused(keys):
    me = keys["a"]
    # signed for another room, presented as this room
    row = head_row(me, 1, C1, room="other")
    with pytest.raises(lineage.LineageRowError, match="bad signature"):
        lineage.heads_from_rows(room_dump([row], room=ROOM), me.did)
    # row names a different room than the one being anchored
    tagged = head_row(me, 1, C1, room=ROOM)
    tagged["room"] = "other"
    with pytest.raises(lineage.LineageRowError, match="wrong room"):
        lineage.heads_from_rows(room_dump([tagged], room=ROOM), me.did)
    with pytest.raises(lineage.LineageRowError, match="wrong room"):
        lineage.heads_from_rows(room_dump([head_row(me, 1, C1)], room=ROOM), me.did, room="other")


def test_heads_from_rows_missing_sig_refused(keys):
    me = keys["a"]
    row = head_row(me, 1, C1)
    del row["sig"]
    with pytest.raises(lineage.LineageRowError, match="unsigned row"):
        lineage.heads_from_rows(room_dump([row]), me.did)
    with pytest.raises(lineage.LineageRowError, match="unsigned row"):
        lineage.heads_from_rows(room_dump([{"from": me.did, "text": f"lineage-head seq=1 cid={C1}", "nonce": 1, "sig": ""}]), me.did)
    # a name on the unsigned lane is not a did:key and has no sig
    with pytest.raises(lineage.LineageRowError, match="unsigned row"):
        lineage.heads_from_rows(room_dump([{"from": "palmer", "text": f"lineage-head seq=7 cid={C3}"}]), me.did)


def test_heads_from_rows_bad_nonce_refused(keys):
    me = keys["a"]
    row = head_row(me, 1, C1, nonce=5)
    row["nonce"] = 6
    with pytest.raises(lineage.LineageRowError, match="bad signature"):
        lineage.heads_from_rows(room_dump([row]), me.did)
    for bad in (None, True, 1.5, "", []):
        broken = head_row(me, 1, C1, nonce=5)
        broken["nonce"] = bad
        with pytest.raises(lineage.LineageRowError, match="bad nonce"):
            lineage.heads_from_rows(room_dump([broken]), me.did)
    missing = head_row(me, 1, C1, nonce=5)
    del missing["nonce"]
    with pytest.raises(lineage.LineageRowError, match="bad nonce"):
        lineage.heads_from_rows(room_dump([missing]), me.did)


def test_heads_from_rows_wrong_key_refused(keys):
    row = head_row(keys["a"], 1, C1)
    row["from"] = keys["b"].did
    with pytest.raises(lineage.LineageRowError, match="bad signature"):
        lineage.heads_from_rows(room_dump([row]), keys["a"].did)


def test_heads_from_rows_pipes_in_text_still_verify(keys):
    me = keys["a"]
    piped = signed_row(me, "note with | pipes | inside", nonce=1)
    head = head_row(me, 2, C2, nonce=2)
    assert lineage.heads_from_rows(room_dump([piped, head]), me.did) == [(2, C2)]
    # the signed message is room|nonce|text; pipes in text stay in the text field and still verify
    assert lineage.heads_from_rows(room_dump([piped]), me.did) == []


def test_heads_from_rows_needs_room_when_rows_present(keys):
    with pytest.raises(lineage.LineageRowError, match="room is required"):
        lineage.heads_from_rows([head_row(keys["a"], 1, C1)], keys["a"].did)


def test_cli_lineage_verify_anchor_rows_unsigned_refused(tmp_path, keys):
    log = make(tmp_path, keys)
    me = keys["b"]
    rows = tmp_path / "unsigned.json"
    unsigned = head_row(me, 1, C1)
    del unsigned["sig"]
    rows.write_text(json.dumps(room_dump([unsigned])))
    r = subprocess.run([sys.executable, "-m", "agentwork", "lineage", "verify",
                        "--log", str(log.path), "--anchor-rows", str(rows), "--anchor-did", me.did],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "unsigned row" in r.stderr and "Traceback" not in r.stderr


@pytest.mark.parametrize("bad", ["", "z6Mkbogus", "did:key:z6Mkbogus", 7])
def test_incept_refuses_non_did_next_key(tmp_path, keys, bad):
    # a typo'd next_key used to commit sha256 of garbage; no rotation could ever match it
    log = lineage.LineageLog(tmp_path / "lin.jsonl")
    with pytest.raises(ValueError, match="next_key must be a did:key"):
        log.incept(keys["a"], "x", next_key=bad, ts=T)
    assert log.lines() == []


@pytest.mark.parametrize("seq", ["²", "٣", "１", "²³", "1" * 5000])  # isdigit() but not ASCII decimal (int() raises or misreads), or past int() digit limit
def test_cli_lineage_verify_anchor_non_ascii_digits_refused(tmp_path, keys, seq):
    log = make(tmp_path, keys)
    r = subprocess.run([sys.executable, "-m", "agentwork", "lineage", "verify", "--log", str(log.path), "--anchor", f"{seq}:{C1}"],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "SEQ:CID" in r.stderr and "Traceback" not in r.stderr


def test_lower_own_head_conflict_caught(tmp_path, keys):
    # reconverged fork: the top own head matches the log, a lower own head names another cid at its seq
    log = make(tmp_path, keys)
    lines = log.lines()
    full = lineage.verify_chain(lines)
    me = keys["b"]
    assert me.did == full.current_key
    rows = [head_row(me, 2, C1, nonce=1), head_row(me, full.entries - 1, full.head, nonce=2)]
    heads = lineage.heads_from_rows(room_dump(rows), me.did)
    assert heads == [(2, C1), (full.entries - 1, full.head)]
    rep = lineage.verify_chain(lines, anchors=heads)
    assert not rep.ok and "entry 2 cid does not match anchor" in rep.errors[0]
    good = [(2, codec.decode(lines[2])["cid"]), (full.entries - 1, full.head)]
    assert lineage.verify_chain(lines, anchors=good).ok
    rep = lineage.verify_chain(lines[:4], anchors=good)  # rollback still judged against the highest head
    assert not rep.ok and "rolled back" in rep.errors[0]
    rows_file = tmp_path / "rows.json"
    rows_file.write_text(json.dumps(room_dump(rows)))
    r = subprocess.run([sys.executable, "-m", "agentwork", "lineage", "verify", "--log", str(log.path),
                        "--anchor-rows", str(rows_file), "--anchor-did", me.did], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 1 and "entry 2 cid does not match anchor" in r.stdout


@pytest.mark.parametrize("bad", [[(1, "0xab"), (-1, "0xab")], [(1, "0xab"), "1:0xab"], "1:0xab", (1, "0xab")])
def test_anchors_malformed_refused(tmp_path, keys, bad):
    rep = lineage.verify_chain(make(tmp_path, keys).lines(), anchors=bad)
    assert not rep.ok and "anchor must be" in rep.errors[0]
