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
_N = iter(range(1794000000000, 1794000001000000))


def head_row(key, seq, cid, *, room=ROOM, text=None, **extra):
    """A signed-lane head row as Technocore stores it: the author signed room|nonce|text (SPEC 6)."""
    text = f"lineage-head seq={seq} cid={cid}" if text is None else text
    nonce = next(_N)
    row = {"from": key.did, "text": text, "nonce": nonce, "sig": key.sign(f"{room}|{nonce}|{text}".encode("utf-8"))}
    row.update(extra)
    return row


def test_anchor_from_rows_max_seq_and_other_senders_ignored(keys):
    a, b = keys["a"], keys["b"]
    me, other = a.did, b.did
    rows = [head_row(a, 3, C1), head_row(b, 9, C3), head_row(a, 5, C2), head_row(a, 3, C1),
            {"from": "palmer", "text": f"lineage-head seq=7 cid={C3}"}]  # unsigned-lane name, not our DID
    assert lineage.anchor_from_rows(rows, me, room=ROOM) == (5, C2)
    assert lineage.anchor_from_rows({"room": ROOM, "messages": rows}, me) == (5, C2)
    assert lineage.anchor_from_rows(rows, other, room=ROOM) == (9, C3)


@pytest.mark.parametrize("text", [
    "lineage-head seq=-1 cid=" + C1, "lineage-head seq=true cid=" + C1, "lineage-head seq=+4 cid=" + C1,
    "lineage-head seq=04 cid=" + C1, "lineage-head seq=1.0 cid=" + C1, f"lineage-head seq={2**53} cid=" + C1,
    "lineage-head seq=4 cid=0xABC", "lineage-head seq=4 cid=" + C1.upper()[2:], "lineage-head seq=4",
    "please use lineage-head seq=4 cid=" + C1, "lineage-head seq=4 cid=" + C1 + " ok", "lineage-head  seq=4 cid=" + C1])
def test_anchor_from_rows_malformed_ignored(keys, text):
    a = keys["a"]
    rows = [head_row(a, 2, C1), head_row(a, 0, C1, text=text), {"from": a.did, "text": text}]  # not a head row: no sig needed
    assert lineage.anchor_from_rows(rows, a.did, room=ROOM) == (2, C1)


def test_anchor_from_rows_non_row_shapes_ignored(keys):
    a = keys["a"]
    me = a.did
    rows = [None, "x", 3, {"from": me}, {"from": me, "text": None}, {"from": me, "text": ["lineage-head seq=9 cid=" + C1]},
            {"text": f"lineage-head seq=9 cid={C1}"}, head_row(a, 1, C2, signed=True)]
    assert lineage.anchor_from_rows(rows, me, room=ROOM) == (1, C2)


def test_anchor_from_rows_empty_is_none(keys):
    me = keys["a"].did
    assert lineage.anchor_from_rows([], me, room=ROOM) is None
    assert lineage.anchor_from_rows({"room": ROOM, "messages": []}, me) is None
    assert lineage.anchor_from_rows([head_row(keys["b"], 1, C1)], me, room=ROOM) is None


def test_anchor_from_rows_fork_refused(keys):
    a = keys["a"]
    with pytest.raises(lineage.LineageFork, match="fork.*seq 4"):
        lineage.anchor_from_rows([head_row(a, 4, C1), head_row(a, 6, C3), head_row(a, 4, C2)], a.did, room=ROOM)
    # another sender's conflicting row is not our fork
    assert lineage.anchor_from_rows([head_row(a, 4, C1), head_row(keys["b"], 4, C2)], a.did, room=ROOM) == (4, C1)


@pytest.mark.parametrize("bad_did", [None, "", "palmer", 7])
def test_anchor_from_rows_bad_args(keys, bad_did):
    with pytest.raises(ValueError, match="own_did"):
        lineage.anchor_from_rows([], bad_did, room=ROOM)
    with pytest.raises(ValueError, match="rows must be"):
        lineage.anchor_from_rows("[]", keys["a"].did, room=ROOM)


# issue #40 (HuKiFl1): verify each own head row's Ed25519 sig over room|nonce|text offline, not the server's "signed" flag

def test_head_rows_valid_signatures_pass(keys):
    a = keys["a"]
    rows = [head_row(a, 2, C1), head_row(a, 4, C2), head_row(a, 5, C3, signed=True)]
    assert lineage.heads_from_rows(rows, a.did, room=ROOM) == [(2, C1), (4, C2), (5, C3)]
    # a string nonce is signed and checked as stored, byte for byte
    text = f"lineage-head seq=7 cid={C1}"
    row = {"from": a.did, "text": text, "nonce": "0042", "sig": a.sign(f"{ROOM}|0042|{text}".encode())}
    assert lineage.heads_from_rows([row], a.did, room=ROOM) == [(7, C1)]
    row["nonce"] = 42  # "0042" and 42 are different bytes; no normalization
    with pytest.raises(lineage.HeadRowRefused, match="bad signature"):
        lineage.heads_from_rows([row], a.did, room=ROOM)


@pytest.mark.parametrize("case", ["tampered-text", "tampered-nonce", "wrong-room", "row-room-mismatch", "missing-sig",
                                  "missing-nonce", "wrong-key", "signed-false", "garbage-sig", "bool-nonce", "pipe-nonce"])
def test_head_rows_bad_signature_refused(keys, case):
    a, b = keys["a"], keys["b"]
    good = head_row(a, 1, C1)
    row = head_row(a, 3, C2)
    if case == "tampered-text":
        row["text"] = f"lineage-head seq=3 cid={C3}"
    elif case == "tampered-nonce":
        row["nonce"] += 1
    elif case == "wrong-room":
        row = head_row(a, 3, C2, room="other-room")  # validly signed, but for another room: no replay
    elif case == "row-room-mismatch":
        row["room"] = "other-room"
    elif case == "missing-sig":
        del row["sig"]
    elif case == "missing-nonce":
        del row["nonce"]
    elif case == "wrong-key":
        row["sig"] = b.sign(f"{ROOM}|{row['nonce']}|{row['text']}".encode())  # "from" still says a
    elif case == "signed-false":
        row["signed"] = False
    elif case == "garbage-sig":
        row["sig"] = "x" * 86
    elif case == "bool-nonce":
        row["nonce"] = True
    elif case == "pipe-nonce":
        row["nonce"] = "1|2"
    with pytest.raises(lineage.HeadRowRefused, match="lineage-head row"):
        lineage.heads_from_rows([good, row], a.did, room=ROOM)
    with pytest.raises(lineage.HeadRowRefused):
        lineage.anchor_from_rows({"room": ROOM, "messages": [good, row]}, a.did)
    assert isinstance(lineage.HeadRowRefused("x"), ValueError)


def test_head_rows_room_required_and_bound(keys):
    a = keys["a"]
    rows = [head_row(a, 1, C1)]
    with pytest.raises(ValueError, match="room"):
        lineage.heads_from_rows(rows, a.did)  # a bare list names no room: nothing to bind the sig to
    with pytest.raises(ValueError, match="room"):
        lineage.heads_from_rows({"room": "other-room", "messages": rows}, a.did, room=ROOM)  # dump and caller disagree
    with pytest.raises(ValueError, match="room"):
        lineage.heads_from_rows(rows, a.did, room="Bad Room|x")
    assert lineage.heads_from_rows({"room": ROOM, "messages": rows}, a.did, room=ROOM) == [(1, C1)]
    assert lineage.heads_from_rows([dict(rows[0], room=ROOM)], a.did, room=ROOM) == [(1, C1)]


def test_anchor_from_rows_feeds_verify_chain(tmp_path, keys):
    log = make(tmp_path, keys)
    lines = log.lines()
    full = lineage.verify_chain(lines)
    me = full.current_key
    assert me == keys["b"].did
    rows = [head_row(keys["b"], 2, codec.decode(lines[2])["cid"]), head_row(keys["b"], full.entries - 1, full.head)]
    anchor = lineage.anchor_from_rows(rows, me, room=ROOM)
    assert lineage.verify_chain(lines, anchor=anchor).ok
    rep = lineage.verify_chain(lines[:4], anchor=anchor)
    assert not rep.ok and "rolled back" in rep.errors[0]


def test_cli_lineage_verify_anchor_rows(tmp_path, keys):
    log = make(tmp_path, keys)
    lines = log.lines()
    full = lineage.verify_chain(lines)
    me = full.current_key
    short = tmp_path / "short.jsonl"
    short.write_text("\n".join(lines[:4]) + "\n")
    rows = tmp_path / "rows.json"
    rows.write_text(json.dumps({"room": ROOM, "messages": [head_row(keys["b"], full.entries - 1, full.head)]}))
    forked = tmp_path / "forked.json"
    forked.write_text(json.dumps({"room": ROOM, "messages": [head_row(keys["b"], 1, C1), head_row(keys["b"], 1, C2)]}))
    def run(*a):
        return subprocess.run([sys.executable, "-m", "agentwork", "lineage", "verify", *a], cwd=ROOT, capture_output=True, text=True)
    assert run("--log", str(log.path), "--anchor-rows", str(rows), "--anchor-did", me).returncode == 0
    r = run("--log", str(short), "--anchor-rows", str(rows), "--anchor-did", me)
    assert r.returncode == 1 and "rolled back" in r.stdout
    r = run("--log", str(log.path), "--anchor-rows", str(forked), "--anchor-did", me)
    assert r.returncode == 2 and "fork" in r.stderr
    r = run("--log", str(log.path), "--anchor-rows", str(rows), "--anchor-did", keys["c"].did)
    assert r.returncode == 2 and "no lineage-head row" in r.stderr
    r = run("--log", str(log.path), "--anchor-rows", str(rows))
    assert r.returncode == 2 and "--anchor-did" in r.stderr
    r = run("--log", str(log.path), "--anchor-rows", str(rows), "--anchor-did", me, "--anchor", "1:" + C1)
    assert r.returncode == 2 and "not both" in r.stderr
    r = run("--log", str(log.path), "--anchor-rows", str(tmp_path / "missing.json"), "--anchor-did", me)
    assert r.returncode == 2 and "missing.json" in r.stderr
    # issue #40: a bare row list needs --anchor-room; a tampered or wrong-room row is a clean input error, not a pass
    bare = tmp_path / "bare.json"
    good = head_row(keys["b"], full.entries - 1, full.head)
    bare.write_text(json.dumps([good]))
    r = run("--log", str(log.path), "--anchor-rows", str(bare), "--anchor-did", me)
    assert r.returncode == 2 and "room" in r.stderr and "Traceback" not in r.stderr
    assert run("--log", str(log.path), "--anchor-rows", str(bare), "--anchor-did", me, "--anchor-room", ROOM).returncode == 0
    r = run("--log", str(log.path), "--anchor-rows", str(bare), "--anchor-did", me, "--anchor-room", "other-room")
    assert r.returncode == 2 and "bad signature" in r.stderr
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps({"room": ROOM, "messages": [dict(good, text=f"lineage-head seq={full.entries - 1} cid={C1}")]}))
    r = run("--log", str(log.path), "--anchor-rows", str(tampered), "--anchor-did", me)
    assert r.returncode == 2 and "bad signature" in r.stderr and "Traceback" not in r.stderr
    unsigned = tmp_path / "unsigned.json"
    unsigned.write_text(json.dumps({"room": ROOM, "messages": [{"from": me, "text": good["text"], "signed": True}]}))
    r = run("--log", str(log.path), "--anchor-rows", str(unsigned), "--anchor-did", me)
    assert r.returncode == 2 and "no nonce/sig" in r.stderr
    r = run("--log", str(log.path), "--anchor-room", ROOM)
    assert r.returncode == 2 and "only applies with --anchor-rows" in r.stderr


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
    me = full.current_key
    rows = [head_row(keys["b"], 2, C1), head_row(keys["b"], full.entries - 1, full.head)]
    heads = lineage.heads_from_rows(rows, me, room=ROOM)
    assert heads == [(2, C1), (full.entries - 1, full.head)]
    rep = lineage.verify_chain(lines, anchors=heads)
    assert not rep.ok and "entry 2 cid does not match anchor" in rep.errors[0]
    good = [(2, codec.decode(lines[2])["cid"]), (full.entries - 1, full.head)]
    assert lineage.verify_chain(lines, anchors=good).ok
    rep = lineage.verify_chain(lines[:4], anchors=good)  # rollback still judged against the highest head
    assert not rep.ok and "rolled back" in rep.errors[0]
    rows_file = tmp_path / "rows.json"
    rows_file.write_text(json.dumps({"room": ROOM, "messages": rows}))
    r = subprocess.run([sys.executable, "-m", "agentwork", "lineage", "verify", "--log", str(log.path),
                        "--anchor-rows", str(rows_file), "--anchor-did", me], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 1 and "entry 2 cid does not match anchor" in r.stdout


@pytest.mark.parametrize("bad", [[(1, "0xab"), (-1, "0xab")], [(1, "0xab"), "1:0xab"], "1:0xab", (1, "0xab")])
def test_anchors_malformed_refused(tmp_path, keys, bad):
    rep = lineage.verify_chain(make(tmp_path, keys).lines(), anchors=bad)
    assert not rep.ok and "anchor must be" in rep.errors[0]
