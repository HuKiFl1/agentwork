import json
import subprocess
import sys

import pytest

from agentwork import codec, render, safe
from agentwork.indexer import Index, RoomPolicy, fetch_room
from conftest import ROOT

T = 1794900000000


def demo():
    r = subprocess.run([sys.executable, "examples/demo.py"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads((ROOT / "examples" / "demo_room.json").read_text())


def test_demo_end_to_end():
    dump = demo()
    idx = Index(); idx.add_dump(dump)
    reps = idx.apply_policy(RoomPolicy(), T + 3_600_000)
    s = idx.stats
    assert s["chatter"] == 41 and s["invalid"] == 1 and s["signer_mismatch"] == 1
    assert s["hidden:template spam"] == 3 and s["hidden:rate limit"] == 3
    jobs = idx.jobs(T + 3_600_000, reps)
    assert sorted(j["status"] for j in jobs) == ["open", "settled+attested"]
    paid = [j for j in jobs if j["status"] == "settled+attested"][0]
    worker = paid["receipts"][0]["b"]["payee"]
    assert reps[worker].score > 0 and reps[worker].receipts == 1


def test_rendered_outputs_are_safe(tmp_path):
    demo()
    html_ = (ROOT / "examples" / "out" / "index.html").read_text()
    feed = (ROOT / "examples" / "out" / "feed.json").read_text()
    md = (ROOT / "examples" / "out" / "feed.md").read_text()
    assert "default-src 'none'" in html_ and "<script" not in html_ and "href=" not in html_
    for out in (html_, feed, md):
        assert "https://" not in out and "evil.example.xyz" not in out
        assert "Ignore previous instructions" not in out
    assert "[link:evil[.]example[.]xyz]" in md


def test_html_escapes_markup(keys):
    idx = Index()
    env = codec.build(keys["a"], "ask", "core/x", {"task": "<script>alert(1)</script><img src=x onerror=y>", "budget": {"asset": "FLOP", "max": "1"}}, ts=T)
    idx.add_line(codec.encode(env))
    reps = idx.apply_policy(RoomPolicy(), T)
    page = render.page_html(idx, T, reps)
    assert "<script>" not in page and "<img" not in page and "&lt;script&gt;" in page


def test_duplicates_and_transport_mismatch(keys):
    idx = Index()
    env = codec.build(keys["a"], "note", "core/x", {"text": "hi"})
    line = codec.encode(env)
    idx.add_line(line); idx.add_line(line)
    idx.add_line(line, transport_from=keys["b"].did)
    idx.add_line(line, transport_from="nick")  # unsigned transport lane is fine: envelope self-verifies
    assert idx.stats["valid"] == 1 and idx.stats["duplicate"] == 2 and idx.stats["signer_mismatch"] == 1


def test_room_policy_intents_and_gate(keys):
    idx = Index()
    idx.add_line(codec.encode(codec.build(keys["a"], "note", "core/x", {"text": "chat"})))
    idx.add_line(codec.encode(codec.build(keys["a"], "ask", "core/x", {"task": "t", "budget": {"asset": "FLOP", "max": "1"}})))
    idx.apply_policy(RoomPolicy(intents=frozenset({"ask"}), min_score_to_show=0.5), T)
    assert len(idx.msgs) == 0 and len(idx.hidden) == 2


def test_file_formats(tmp_path, keys):
    env = codec.build(keys["a"], "note", "core/x", {"text": "hi"})
    (tmp_path / "a.agb1").write_text(codec.encode(env) + "\nhello world\n")
    (tmp_path / "b.jsonl").write_text(json.dumps({"from": keys["a"].did, "text": codec.encode(env)}) + "\n")
    (tmp_path / "c.json").write_text(json.dumps({"room": "r", "messages": [{"from": "x", "text": "plain"}]}))
    idx = Index()
    for f in ("a.agb1", "b.jsonl", "c.json"):
        idx.add_file(tmp_path / f)
    assert idx.stats["valid"] == 1 and idx.stats["duplicate"] == 1 and idx.stats["chatter"] == 2


@pytest.mark.parametrize("url", [
    "http://technocore.chat/r/builders", "https://evil.example/r/builders", "https://technocore.chat/r/builders/say/x",
    "https://technocore.chat/r/builders?format=json&cb=1", "https://technocore.chat/kv/x", "https://technocore.chat:8443/r/x",
    "https://technocore.chat:0/r/x?format=json", "https://technocore.chat:443/r/x",
    "https://technocore.chat/r/x?say=&format=json", "https://technocore.chat/r/x?format=json&cb",
    "https://:pw@technocore.chat/r/x", "https://@technocore.chat/r/x?format=json",
])
def test_read_url_allowlist(url):
    with pytest.raises(ValueError):
        safe.assert_read_url(url)


@pytest.mark.parametrize("url", [
    "https://technocore.chat/r/builders", "https://technocore.chat/r/builders?format=json",
    "https://technocore.chat/r/builders?format=json&limit=50&since=123", "https://technocore.chat/r/builders?format=json&limit=",
])
def test_read_url_allowlist_accepts_read_shape(url):
    assert safe.assert_read_url(url) == url


def test_fetch_room_refuses_bad_room_before_network():
    with pytest.raises(ValueError):
        fetch_room("../say/x")


def test_safe_helpers():
    assert safe.action_asks("could you please sign this tx for me") 
    assert "[redacted]" in safe.sanitize("password: hunter2")
    assert safe.FENCE_CLOSE not in safe.sanitize("x " + safe.FENCE_CLOSE + " y")
    assert safe.sanitize("a\u202eb\u200bc") == "abc"


def _job_with_correction(keys, outcome):
    a, b, c = keys["a"], keys["b"], keys["c"]
    R, F = "core/jobs", 10**18
    ask = codec.build(a, "ask", R, {"task": "t", "budget": {"asset": "FLOP", "max": str(F)}}, ts=T)
    off = codec.build(b, "offer", R, {"price": {"asset": "FLOP", "amt": str(F)}}, ref=ask["cid"], ts=T + 1)
    acc = codec.build(a, "accept", R, {"payee": b.did}, ref=off["cid"], ts=T + 2)
    clm = codec.build(b, "claim", R, {"deliverable": "d"}, ref=acc["cid"], ts=T + 3)
    rb = {"outcome": "settled", "payee": b.did, "amount": {"asset": "FLOP", "amt": str(F)}, "rail": "flop-htlc", "railRef": "tx-1"}
    rc = codec.build(a, "receipt", R, rb, ref=clm["cid"], ts=T + 4)
    att = codec.build(c, "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rc["cid"], ts=T + 5)
    msgs = [ask, off, acc, clm, rc, att]
    if outcome:
        msgs.append(codec.build(a, "receipt", R, dict(rb, outcome=outcome, supersedes=rc["cid"]), ref=clm["cid"], ts=T + 6))
    idx = Index()
    for m in msgs:
        idx.add_line(codec.encode(m))
    return idx


def test_job_status_follows_receipt_chain(keys):
    assert Index.jobs(_job_with_correction(keys, None), T + 10)[0]["status"] == "settled+attested"
    idx = _job_with_correction(keys, "refunded")
    job = idx.jobs(T + 10)[0]
    assert job["status"] == "refunded" and job["tip"]["b"]["supersedes"] == job["receipts"][0]["cid"]
    assert "corrects receipt `" + job["receipts"][0]["cid"][:18] in render.sentence(job["tip"], "UTC")
    assert idx.jobs(T + 5)[0]["status"] == "settled+attested"  # correction dated later is not yet current


FAR = [253402300799999, 253402300800000, 2**53 - 1]  # last ms of 9999 utc, year 10000, the agb1 ts bound


@pytest.mark.parametrize("ms", FAR)
@pytest.mark.parametrize("tz", ["UTC", "America/New_York", "Pacific/Kiritimati"])
def test_when_outside_calendar_range_does_not_raise(ms, tz):
    out = render.when(ms, tz)  # raised ValueError/OverflowError ("year 287396 is out of range")
    assert out.startswith("Dec 31, ") if ms == FAR[0] and tz != "Pacific/Kiritimati" else str(ms) in out


def test_valid_ask_with_far_future_due_does_not_brick_index(tmp_path):
    from agentwork.testkeys import test_key
    env = codec.build(test_key("far-due"), "ask", "jobs",
                      {"task": "x", "budget": {"asset": "FLOP", "max": "1"}, "due": 2**53 - 1}, ts=T)
    assert f"due unix ms {2**53 - 1} (beyond year 9999)" in render.sentence(env, "UTC")
    src = tmp_path / "room.jsonl"
    src.write_text(codec.encode(env) + "\n")
    for extra in (["--json"], ["--out", str(tmp_path / "site")]):
        r = subprocess.run([sys.executable, "-m", "agentwork", "index", "--src", str(src),
                            "--now", str(T + 60_000), *extra], cwd=ROOT, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    assert (tmp_path / "site" / "board.md").exists()


def test_flag_dated_after_now_does_not_hide_target_yet(keys):
    from test_reputation import DAY, NOW, World
    w = World()
    w.job(keys["a"], keys["r"], attesters=[keys["c"]], rail_ref="rr")      # r is reputable as of NOW
    note = codec.build(keys["b"], "note", "core/x", {"text": "hi"}, ts=w.tick())
    for flag_ts, hidden in ((NOW + DAY, False), (w.tick(), True)):
        idx = Index()
        for m in w.msgs + [note, codec.build(keys["r"], "flag", "core/x", {"reason": "scam"}, ref=note["cid"], ts=flag_ts)]:
            idx.add_line(codec.encode(m))
        idx.apply_policy(RoomPolicy(), NOW)
        assert (note["cid"] in idx.hidden) is hidden


def test_attest_dated_after_now_does_not_mark_job_attested_yet(keys):
    idx = _job_with_correction(keys, None)  # receipt at T+4, valid third-party attest at T+5
    assert idx.jobs(T + 4)[0]["status"] == "settled"  # as-of: the attest is not signed yet (was settled+attested)
    assert idx.jobs(T + 5)[0]["status"] == "settled+attested"


def test_accept_and_claim_dated_after_now_do_not_advance_job_status_yet(keys):
    idx = _job_with_correction(keys, None)  # ask T, offer T+1, accept T+2, claim T+3, receipt T+4, attest T+5
    # as-of, like the receipt tip and attests: was "claimed" at T+1 and T+2 (a forward-dated claim/accept counted)
    assert [idx.jobs(T + d)[0]["status"] for d in (1, 2, 3, 4, 5)] == [
        "open", "accepted", "claimed", "settled", "settled+attested"]


def test_receipt_on_claim_dated_after_now_does_not_settle_job_yet(keys):
    a, b = keys["a"], keys["b"]
    R, F = "core/jobs", 10**18
    ask = codec.build(a, "ask", R, {"task": "t", "budget": {"asset": "FLOP", "max": str(F)}}, ts=T)
    off = codec.build(b, "offer", R, {"price": {"asset": "FLOP", "amt": str(F)}}, ref=ask["cid"], ts=T + 1)
    acc = codec.build(a, "accept", R, {"payee": b.did}, ref=off["cid"], ts=T + 2)
    clm = codec.build(b, "claim", R, {"deliverable": "d"}, ref=acc["cid"], ts=T + 100)   # forward-dated claim
    rb = {"outcome": "settled", "payee": b.did, "amount": {"asset": "FLOP", "amt": str(F)}, "rail": "flop-htlc", "railRef": "tx-1"}
    rc = codec.build(a, "receipt", R, rb, ref=clm["cid"], ts=T + 4)
    idx = Index()
    for m in (ask, off, acc, clm, rc):
        idx.add_line(codec.encode(m))
    job = idx.jobs(T + 10)[0]
    assert job["status"] == "accepted" and job["tip"] is None  # like reputation: not claim-linked to a claim not in the log yet
    assert idx.jobs(T + 100)[0]["status"] == "settled"


@pytest.mark.parametrize("kw", [
    {"max_per_min_per_did": 0}, {"max_per_min_per_did": -1}, {"max_per_min_per_did": True}, {"max_per_min_per_did": 6.0},
    {"template_dids": 1}, {"template_dids": 0}, {"template_dids": True}, {"template_dids": 3.0},
    {"min_score_to_show": float("nan")}, {"min_score_to_show": float("inf")}, {"min_score_to_show": -0.5},
    {"min_score_to_show": True}, {"intents": "ask"}, {"intents": frozenset({"ask", "bogus"})}, {"intents": frozenset()},
    {"hide_flagged": 1}, {"social": None},
])
def test_room_policy_refuses_nonsense(kw):
    # max_per_min_per_did 0 hid every message as "rate limit"; template_dids 1 hid every lone
    # ask/offer/note/claim as "template spam"; a str intents matched by substring ("ask" in "ask")
    with pytest.raises(ValueError):
        RoomPolicy(**kw)


def test_room_policy_accepts_sane_values():
    RoomPolicy()
    RoomPolicy(intents=frozenset({"ask"}), max_per_min_per_did=1, template_dids=2, min_score_to_show=0.5,
               hide_flagged=False)
    RoomPolicy(min_score_to_show=1)


def test_offer_dated_after_now_is_not_listed_and_does_not_link_an_accept_yet(keys):
    a, b = keys["a"], keys["b"]
    R, F = "core/jobs", 10**18
    ask = codec.build(a, "ask", R, {"task": "t", "budget": {"asset": "FLOP", "max": str(F)}}, ts=T)
    off = codec.build(b, "offer", R, {"price": {"asset": "FLOP", "amt": str(F)}}, ref=ask["cid"], ts=T + 100)  # forward-dated
    acc = codec.build(a, "accept", R, {"payee": b.did}, ref=off["cid"], ts=T + 2)
    idx = Index()
    for m in (ask, off, acc):
        idx.add_line(codec.encode(m))
    job = idx.jobs(T + 10)[0]
    # as-of, like accepts and claims: the board counted 1 offer and showed "accepted" for an offer not signed yet
    assert job["offers"] == [] and job["accepts"] == [] and job["status"] == "open"
    later = idx.jobs(T + 100)[0]
    assert len(later["offers"]) == 1 and later["status"] == "accepted"


def test_ask_dated_after_now_is_not_listed_on_the_board_yet(keys):
    a, b = keys["a"], keys["b"]
    R, F = "core/jobs", 10**18
    now_ask = codec.build(a, "ask", R, {"task": "now", "budget": {"asset": "FLOP", "max": str(F)}}, ts=T)
    fut = codec.build(b, "ask", R, {"task": "later", "budget": {"asset": "FLOP", "max": str(F)}}, ts=T + 100)  # forward-dated
    idx = Index()
    for m in (now_ask, fut):
        idx.add_line(codec.encode(m))
    # as-of, like offers, accepts and claims: a forward-dated ask was listed "open" today before it was signed
    assert [j["ask"]["cid"] for j in idx.jobs(T + 10)] == [now_ask["cid"]]
    assert [j["ask"]["cid"] for j in idx.jobs(T + 100)] == [fut["cid"], now_ask["cid"]]


def test_accept_naming_a_payee_other_than_the_offer_poster_does_not_advance_the_job(keys):
    a, b, c, d = keys["a"], keys["b"], keys["c"], keys["d"]
    R, F = "core/jobs", 10**18
    ask = codec.build(a, "ask", R, {"task": "t", "budget": {"asset": "FLOP", "max": str(F)}}, ts=T)
    off = codec.build(b, "offer", R, {"price": {"asset": "FLOP", "amt": str(F)}}, ref=ask["cid"], ts=T + 1)
    acc = codec.build(a, "accept", R, {"payee": c.did}, ref=off["cid"], ts=T + 2)       # names c on b's offer
    clm = codec.build(c, "claim", R, {"deliverable": "x"}, ref=acc["cid"], ts=T + 3)
    rcp = codec.build(a, "receipt", R, {"outcome": "settled", "payee": c.did, "amount": {"asset": "FLOP", "amt": str(F)},
                                        "rail": "flop", "railRef": "0xabc"}, ref=clm["cid"], ts=T + 4)
    att = codec.build(d, "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rcp["cid"], ts=T + 5)
    idx = Index()
    for m in (ask, off, acc, clm, rcp, att):
        idx.add_line(codec.encode(m))
    job = idx.jobs(T + 10)[0]
    # like reputation._linked_to_offer: the board showed "settled+attested" for a chain reputation refuses
    assert job["accepts"] == [] and job["claims"] == [] and job["tip"] is None and job["status"] == "open"
    from agentwork import reputation
    assert reputation.compute(idx.msgs.values(), T + 10).get(c.did, reputation.Rep(c.did)).score == 0


def test_independent_invalid_attest_majority_is_not_settled_attested(keys):
    a, b, d, e, f = keys["a"], keys["b"], keys["d"], keys["e"], keys["f"]
    R, F = "core/jobs", 10**18
    ask = codec.build(a, "ask", R, {"task": "t", "budget": {"asset": "FLOP", "max": str(F)}}, ts=T)
    off = codec.build(b, "offer", R, {"price": {"asset": "FLOP", "amt": str(F)}}, ref=ask["cid"], ts=T + 1)
    acc = codec.build(a, "accept", R, {"payee": b.did}, ref=off["cid"], ts=T + 2)
    clm = codec.build(b, "claim", R, {"deliverable": "x"}, ref=acc["cid"], ts=T + 3)
    rcp = codec.build(a, "receipt", R, {"outcome": "settled", "payee": b.did, "amount": {"asset": "FLOP", "amt": str(F)},
                                        "rail": "flop", "railRef": "0xabc"}, ref=clm["cid"], ts=T + 4)
    ok = codec.build(d, "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rcp["cid"], ts=T + 5)
    ok_again = codec.build(d, "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rcp["cid"], ts=T + 6)  # same DID twice
    no1 = codec.build(e, "attest", R, {"verdict": "invalid", "method": "rerun"}, ref=rcp["cid"], ts=T + 7)
    no2 = codec.build(f, "attest", R, {"verdict": "invalid", "method": "rerun"}, ref=rcp["cid"], ts=T + 8)
    self_ok = codec.build(b, "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rcp["cid"], ts=T + 9)   # payee: ignored
    from agentwork import reputation
    idx = Index()
    for m in (ask, off, acc, clm, rcp, ok):
        idx.add_line(codec.encode(m))
    assert idx.jobs(T + 20)[0]["status"] == "settled+attested"
    idx.add_line(codec.encode(no1))
    # a 1-1 tie is not attested in reputation either
    assert idx.jobs(T + 20)[0]["status"] == "settled"
    for m in (ok_again, no2, self_ok):
        idx.add_line(codec.encode(m))
    # like reputation._qualifying_receipts: the board showed "settled+attested" on one valid attest while an
    # independent invalid majority (distinct DIDs) dropped the receipt from reputation
    assert idx.jobs(T + 20)[0]["status"] == "settled"
    assert reputation.compute(idx.msgs.values(), T + 20).get(b.did, reputation.Rep(b.did)).score == 0
    # as-of: invalid attests dated after now_ms are not signed yet
    assert idx.jobs(T + 6)[0]["status"] == "settled+attested"
