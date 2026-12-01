"""Swarm follow-ups to #51: nested child asks, block-dated escrow facts, order-independent folds.

Covers the two follow-ups named in the #51 review, and the same replay gap in keeper.py
(keeper, sponsor and swarm now share keeper.fold_escrows).
"""
import itertools
from collections import defaultdict
import json
import random
import subprocess
import sys

import pytest

from conftest import ROOT
from agentwork import keeper, swarm
from test_swarm import D, FLOP, H, Log, T, policy

STATE_RANK = {None: 0, "locked": 1, "released": 2, "refunded": 2}


def find(board, cid):
    for s in board:
        if s["cid"] == cid:
            return s
        for ch in swarm.walk(s["children"]):
            if ch["cid"] == cid:
                return ch
    raise KeyError(cid)


def sub(parent_child, worker):
    """A `parent` handle for Log.child that nests under an accepted child (its worker coordinates)."""
    return {"ask": parent_child["ask"], "coordinator": worker}


def dump(board):
    return json.dumps(board, sort_keys=True)


# ── 1. nested child asks ─────────────────────────────────────────────────

def test_grandchild_is_staged_paid_by_the_worker_and_counted():
    L = Log()
    p = L.parent(budget=3)
    c = L.child(p, "bob", dt=1000, price=2)
    g = L.child(sub(c, "bob"), "carol", dt=20_000, price=1)
    b = L.board()
    ch, gv = find(b, c["ask"]["cid"]), find(b, g["ask"]["cid"])
    assert ch["depth"] == 1 and gv["depth"] == 2 and gv["parent"] == c["ask"]["cid"]
    assert gv["coordinator"] == L.did("bob") and gv["worker"] == L.did("carol")
    assert gv["status"] == "final" and gv["counted"]
    assert ch["subtree"]["status"] == "final" and ch["subtree"]["counted"] and ch["budget_used"] == str(FLOP)
    assert ("flop-htlc", g["release"]) in swarm.verified_settlements(b)
    s = swarm.summary(b)
    assert s["nested"] == 1 and s["children"] == 2 and s["children_counted"] == 2
    # Nested asks never surface as their own top-level swarm.
    assert [x["cid"] for x in b] == [p["ask"]["cid"]]
    assert find(b, p["ask"]["cid"])["status"] == "final"


def test_grandchild_paid_from_the_coordinators_wallet_is_refused():
    """Non-custodial at every level: the sub-coordinator (worker) pays, not the top coordinator."""
    L = Log()
    p = L.parent(budget=3)
    c = L.child(p, "bob", dt=1000, price=2)
    g = L.child(sub(c, "bob"), "carol", dt=20_000, price=1, payer=L.wallet("alice"))
    gv = find(L.board(), g["ask"]["cid"])
    assert gv["status"] == "refused" and any("escrow-mismatch" in r for r in gv["reasons"])


def test_grandchild_must_be_posted_by_the_childs_worker():
    L = Log()
    p = L.parent(budget=3)
    c = L.child(p, "bob", dt=1000, price=2)
    g = L.child(sub(c, "bob"), "carol", dt=20_000, price=1, poster="alice")
    gv = find(L.board(), g["ask"]["cid"])
    assert gv["status"] == "refused" and any(r.startswith("child-asker") for r in gv["reasons"])


def test_nested_budget_is_the_childs_accepted_price():
    L = Log()
    p = L.parent(budget=5)
    c = L.child(p, "bob", dt=1000, price=2, budget=4)
    g1 = L.child(sub(c, "bob"), "carol", dt=20_000, price=1, budget=2)
    g2 = L.child(sub(c, "bob"), "dave", dt=40_000, price=2, budget=2)  # 1 + 2 > accepted price 2
    b = L.board()
    assert find(b, g1["ask"]["cid"])["counted"]
    v2 = find(b, g2["ask"]["cid"])
    assert v2["status"] == "refused" and any("exceed the parent budget" in r for r in v2["reasons"])
    assert find(b, c["ask"]["cid"])["budget_used"] == str(FLOP)


def test_nested_ask_posted_before_the_accept_is_refused():
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", dt=1000, escrow=None)  # accept at dt+2000
    early = L.m("bob", "ask", {"task": "too early", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
                               "due": T + 6 * H}, 2500, k=["swarm"], att=[c["ask"]["cid"]])
    v = find(L.board(now=T + H), early["cid"])
    # 2500 < accept ts 3000
    assert v["status"] == "refused" and any(r.startswith("nested-before-accept") for r in v["reasons"])


def test_nested_ask_under_an_unaccepted_or_refused_child_is_refused():
    L = Log()
    p = L.parent()
    open_child = L.m("alice", "ask", {"task": "open", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
                                      "due": T + 6 * H}, 1000, k=["swarm"], att=[p["ask"]["cid"]])
    g = L.m("bob", "ask", {"task": "nested", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
                           "due": T + 6 * H}, 2000, k=["swarm"], att=[open_child["cid"]])
    v = find(L.board(now=T + H), g["cid"])
    assert v["status"] == "refused" and any(r.startswith("nested-parent-unassigned") for r in v["reasons"])

    L2 = Log()
    p2 = L2.parent()
    selfc = L2.child(p2, "alice", dt=1000)  # self-fill: refused
    g2 = L2.child(sub(selfc, "alice"), "carol", dt=20_000)
    v2 = find(L2.board(), g2["ask"]["cid"])
    assert v2["status"] == "refused" and any(r.startswith("nested-parent-refused") for r in v2["reasons"])


def _chain(L, depth):
    """parent -> child -> grandchild -> ... `depth` levels, each worker splitting the next."""
    p = L.parent(budget=10)
    workers = ["bob", "carol", "dave", "erin", "frank", "gina", "hank", "ivan", "jill", "kim"]
    nodes, handle = [], p
    for d in range(depth):
        n = L.child(handle, workers[d], dt=1000 + d * 20_000, price=9 - d)
        nodes.append(n)
        handle = sub(n, workers[d])
    return p, nodes


def test_depth_limit_refuses_deeper_asks_and_hides_their_subtree():
    L = Log()
    p, nodes = _chain(L, 4)
    b = L.board(p=swarm.Params(max_depth=2))
    assert find(b, nodes[1]["ask"]["cid"])["depth"] == 2 and find(b, nodes[1]["ask"]["cid"])["counted"]
    v3 = find(b, nodes[2]["ask"]["cid"])
    assert v3["status"] == "refused" and any(r.startswith("nesting-too-deep") for r in v3["reasons"])
    with pytest.raises(KeyError):
        find(b, nodes[3]["ask"]["cid"])  # below a refused level: never staged, never top-level
    assert [x["cid"] for x in b] == [p["ask"]["cid"]]
    # Default max_depth=3: level 4 is refused.
    v4 = find(L.board(), nodes[3]["ask"]["cid"])
    assert v4["depth"] == 4 and v4["status"] == "refused"
    # max_depth=1 is v0 behaviour: children only.
    v2 = find(L.board(p=swarm.Params(max_depth=1)), nodes[1]["ask"]["cid"])
    assert v2["status"] == "refused" and any(r.startswith("nesting-too-deep") for r in v2["reasons"])


@pytest.mark.parametrize("bad", [0, -1, swarm.MAX_DEPTH + 1, True, 2.0])
def test_max_depth_is_bounded(bad):
    with pytest.raises(ValueError, match="max_depth"):
        swarm.Params(max_depth=bad)


def test_att_cycle_terminates_and_is_not_staged(monkeypatch):
    """Content-addressed cids make an att cycle infeasible; the fold must still terminate."""
    L = Log()
    p = L.parent()
    a = L.m("alice", "ask", {"task": "a", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
                             "due": T + 6 * H}, 1000, k=["swarm"])
    b_ = L.m("alice", "ask", {"task": "b", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
                              "due": T + 6 * H}, 2000, k=["swarm"])
    loop = {a["cid"]: b_["cid"], b_["cid"]: a["cid"]}
    real = swarm._parent_cid
    monkeypatch.setattr(swarm, "_parent_cid", lambda ask, ids: loop.get(ask["cid"]) or real(ask, ids))
    board = L.board(now=T + H)
    assert [x["cid"] for x in board] == [p["ask"]["cid"]]


def test_stage_nested_never_stages_an_ask_twice():
    """`seen` guards a self-loop or a diamond in children_of (defence in depth)."""
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", dt=1000, price=1)
    g = L.child(sub(c, "bob"), "carol", dt=20_000, price=1)
    board = L.board()
    ch = find(board, c["ask"]["cid"])
    # Re-run nesting on a copy whose children_of loops back to the child itself and repeats g.
    row = dict(ch, children=[], _worker=L.did("bob"), _accept_ts=c["accept"]["ts"])
    children_of = {c["ask"]["cid"]: [c["ask"], g["ask"], g["ask"]], g["ask"]["cid"]: [c["ask"]]}
    p_ = swarm.Params()
    msgs = [m for m in swarm._valid(L.msgs)]
    rel = keeper.relations(msgs, T + 2 * D, p_.keeper())
    swarm._stage_nested(row, children_of, defaultdict(list), {}, {}, rel, T + 2 * D, p_, p_.keeper(),
                        {m["cid"]: i for i, m in enumerate(msgs)}, {p["ask"]["cid"], c["ask"]["cid"]})
    assert [x["cid"] for x in swarm.walk(row["children"])] == [g["ask"]["cid"]]


def test_wash_loop_through_a_nested_level_does_not_count():
    """alice pays bob, then bob (as sub-coordinator) pays alice back inside the wash window."""
    L = Log()
    p = L.parent(budget=3)
    c = L.child(p, "bob", dt=1000, price=2)
    g = L.child(sub(c, "bob"), "alice", dt=20_000, price=1)
    gv = find(L.board(), g["ask"]["cid"])
    assert not gv["counted"] and any("wash" in r for r in gv["reasons"])


def test_fillable_lists_open_nested_work_with_its_parent():
    L = Log()
    p = L.parent(budget=3)
    c = L.child(p, "bob", dt=1000, price=2)
    g = L.m("bob", "ask", {"task": "nested open", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
                           "due": T + 6 * H}, 30_000, k=["swarm"], att=[c["ask"]["cid"]])
    b = L.board(now=T + H)
    rows = swarm.fillable(b, L.did("carol"), L.msgs, T + H)["work"]
    r = next(x for x in rows if x["cid"] == g["cid"])
    assert r["ok"] and r["parent"] == c["ask"]["cid"] and r["root"] == p["ask"]["cid"] and r["depth"] == 2
    mine = swarm.fillable(b, L.did("bob"), L.msgs, T + H)["work"]
    assert next(x for x in mine if x["cid"] == g["cid"])["ok"] is False  # bob may not fill his own split


def test_parent_field_is_the_swarm_parent_not_the_first_att():
    L = Log()
    p = L.parent()
    other = "0x" + "ab" * 32  # a non-swarm reference listed first
    ask = L.m("alice", "ask", {"task": "x", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
                               "due": T + 6 * H}, 1000, k=["swarm"], att=[other, p["ask"]["cid"]])
    assert find(L.board(now=T + H), ask["cid"])["parent"] == p["ask"]["cid"]


# ── 2. block-dated escrow facts and replay ───────────────────────────────

def _dated_child():
    """A child whose escrow history is read at three blocks: lock, approve, release."""
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", dt=1000)          # accept T+3000, claim T+4000, receipt T+5000, attest T+6000
    released = L.facts.pop()
    locked = {k: v for k, v in released.items() if k != "releaseRef"}
    L.facts += [
        {**locked, "state": "locked", "approvals": [], "at": T + 3500, "block": 10},
        {**locked, "state": "locked", "approvals": [L.wallet("alice")], "at": T + 4500, "block": 11},
        {**released, "at": T + 5000, "block": 12},
    ]
    return L, p, c


@pytest.mark.parametrize("now, status", [
    (T + 3200, "awaiting-escrow"),
    (T + 3600, "locked"),
    (T + 4200, "awaiting-approval"),
    (T + 4600, "approved"),
    (T + 5500, "released"),
    (T + 6000 + D, "final"),
])
def test_past_now_ms_replays_the_escrow_state_of_that_time(now, status):
    L, p, c = _dated_child()
    assert find(L.board(now=now), c["ask"]["cid"])["status"] == status


def test_undated_terminal_fact_is_the_legacy_gap():
    """Without `at`, a released fact applies at every now_ms: a past replay sees a release
    before the claim exists (released-unrecorded). Dating the fact closes the gap."""
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", dt=1000)
    assert find(L.board(now=T + 3600), c["ask"]["cid"])["status"] == "released-unrecorded"
    L.facts[-1]["at"] = T + 5000
    assert find(L.board(now=T + 3600), c["ask"]["cid"])["status"] == "awaiting-escrow"


def test_as_of_block_replays_by_block():
    L, p, c = _dated_child()
    now = T + 6000 + D
    assert find(L.board(now=now, as_of_block=9), c["ask"]["cid"])["status"] == "awaiting-escrow"
    assert find(L.board(now=now, as_of_block=11), c["ask"]["cid"])["status"] == "release-pending"
    v = find(L.board(now=now, as_of_block=12), c["ask"]["cid"])
    assert v["status"] == "final" and v["escrow"]["block"] == 12 and v["escrow"]["at"] == T + 5000


def test_replay_is_deterministic_and_never_downgrades_over_time():
    L, p, c = _dated_child()
    rng = random.Random(51)
    prev = 0
    for now in range(T + 3000, T + 7000, 250):
        b1 = L.board(now=now)
        facts = list(L.facts)
        rng.shuffle(facts)
        b2 = swarm.swarms(L.msgs, facts, now)
        assert dump(b1) == dump(b2) == dump(L.board(now=now))
        esc = find(b1, c["ask"]["cid"])["escrow"]
        rank = STATE_RANK[esc["state"] if esc else None]
        assert rank >= prev
        prev = rank


def test_contradiction_dated_after_the_replay_point_still_fails_closed():
    L, p, c = _dated_child()
    L.facts.append({**{k: v for k, v in L.facts[0].items() if k not in ("approvals",)},
                    "state": "refunded", "at": T + 9000, "block": 20})
    with pytest.raises(swarm.SwarmError, match="both released and refunded"):
        L.board(now=T + 3600)


@pytest.mark.parametrize("bad, why", [
    ({"at": 0}, "at must be"), ({"at": True}, "at must be"), ({"at": 1.5}, "at must be"),
    ({"block": -1}, "block must be"), ({"block": False}, "block must be"), ({"block": "7"}, "block must be"),
])
def test_dating_fields_fail_closed(bad, why):
    f = {"v": swarm.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": "0x" + "11" * 32,
         "payer": "0x" + "aa" * 32, "payee": "0x" + "bb" * 32, "asset": "FLOP", "amt": "1",
         "timeout": T + D, "state": "locked", "policy": policy("0x" + "aa" * 32), **bad}
    with pytest.raises(swarm.SwarmError, match=why):
        swarm.check_escrow(f)
    kf = {k: v for k, v in f.items() if k != "policy"} | {"v": keeper.FACT_V}
    with pytest.raises(keeper.KeeperError, match=why):
        keeper.check_escrow(kf)


def test_block_clock_must_be_consistent():
    base = _sfact()
    other = {**base, "ref": "0x" + "12" * 32}
    with pytest.raises(swarm.SwarmError, match="two different times"):
        swarm.escrow_index([{**base, "block": 5, "at": T}, {**other, "block": 5, "at": T + 1}])
    with pytest.raises(swarm.SwarmError, match="dated before"):
        swarm.escrow_index([{**base, "block": 5, "at": T + 10}, {**other, "block": 6, "at": T}])
    assert swarm.escrow_index([{**base, "block": 5, "at": T}, {**other, "block": 6, "at": T}])


# ── 3. order-independent folds (property tests over fact permutations) ───

def _sfact(**kw):
    f = {"v": swarm.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": "0x" + "11" * 32,
         "payer": "0x" + "aa" * 32, "payee": "0x" + "bb" * 32, "asset": "FLOP", "amt": "1",
         "timeout": T + D, "state": "locked", "policy": policy("0x" + "aa" * 32), "approvals": []}
    f.update(kw)
    return f


def _kfact(**kw):
    f = {"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-session", "ref": "0x" + "11" * 32,
         "payer": "0x" + "22" * 32, "payee": "0x" + "33" * 32, "asset": "FLOP", "amt": "5", "timeout": T,
         "state": "locked", "served": False}
    f.update(kw)
    return f


ACCTS = ["0x" + "aa" * 32, "0x" + "cc" * 32, "0x" + "dd" * 32]


def _swarm_history(rng):
    """A consistent history for 1-2 escrows: locked reads (random approvals, dates), then maybe a terminal."""
    facts = []
    for r in range(rng.randint(1, 2)):
        ref = "0x" + f"{r + 0x11:02x}" * 32
        blk = 0
        for _ in range(rng.randint(1, 3)):
            blk += rng.randint(1, 3)
            f = _sfact(ref=ref, approvals=rng.sample(ACCTS, rng.randint(0, 2)))
            if rng.random() < 0.7:
                f.update(block=blk, at=T + blk * 1000)
            facts.append(f)
        end = rng.choice([None, "released", "refunded"])
        for _ in range(rng.randint(1, 2) if end else 0):
            blk += rng.randint(0, 2)
            f = _sfact(ref=ref, state=end, approvals=rng.sample(ACCTS, rng.randint(0, 2)))
            if end == "released":
                f["releaseRef"] = "0x" + "ee" * 32
            if rng.random() < 0.7:
                f.update(block=blk, at=T + blk * 1000)
            facts.append(f)
    return facts


@pytest.mark.parametrize("seed", range(40))
def test_swarm_escrow_fold_is_order_independent_and_monotone(seed):
    rng = random.Random(seed)
    facts = _swarm_history(rng)
    perms = list(itertools.permutations(facts)) if len(facts) <= 5 else [rng.sample(facts, len(facts)) for _ in range(120)]
    for as_of in (None, T + 2000, T + 5000):
        want = swarm.escrow_index(facts, as_of_ms=as_of)
        for perm in perms:
            assert swarm.escrow_index(list(perm), as_of_ms=as_of) == want
    full = swarm.escrow_index(facts)
    for ref, f in full.items():
        mine = [x for x in facts if x["ref"] == ref]
        if any(x["state"] != "locked" for x in mine):
            assert f["state"] != "locked"  # terminal never downgrades
        assert set(f["approvals"]) == {a for x in mine for a in x["approvals"]}
    # Monotone in time: replay rank never goes down as as_of_ms grows.
    prev = {}
    for now in range(T, T + 15_000, 500):
        idx = swarm.escrow_index(facts, as_of_ms=now)
        for ref in {x["ref"] for x in facts}:
            r = STATE_RANK[idx[ref]["state"] if ref in idx else None]
            assert r >= prev.get(ref, 0)
            prev[ref] = r


@pytest.mark.parametrize("seed", range(20))
def test_contradictions_raise_in_every_order(seed):
    """A consistent history plus one contradiction raises whatever the order."""
    rng = random.Random(1000 + seed)
    facts = [f for f in _swarm_history(rng) if f["ref"] == "0x" + "11" * 32 and f["state"] == "locked"]
    release = _sfact(state="released", releaseRef="0x" + "ee" * 32)
    bad = rng.choice([
        [release, _sfact(state="refunded")],                                  # released and refunded
        [release, _sfact(state="released", releaseRef="0x" + "01" * 32)],    # two different releases
        [_sfact(amt="2")],                                                    # terms disagree
    ])
    facts = facts + bad
    perms = itertools.permutations(facts) if len(facts) <= 5 else (rng.sample(facts, len(facts)) for _ in range(120))
    for perm in perms:
        with pytest.raises(swarm.SwarmError):
            swarm.escrow_index(list(perm))


def test_equal_length_approvals_used_to_depend_on_order():
    """Before: two locked facts with different, equally long approvals -> the last one won."""
    a, b = _sfact(approvals=[ACCTS[0]]), _sfact(approvals=[ACCTS[1]])
    assert swarm.escrow_index([a, b]) == swarm.escrow_index([b, a])
    assert swarm.escrow_index([a, b])[a["ref"]]["approvals"] == sorted(ACCTS[:2])


def test_released_without_approval_read_does_not_hide_an_earlier_approval():
    """Before: a released fact with no approvals replaced a locked fact that showed the Sig leaf."""
    locked = _sfact(approvals=[ACCTS[0]])
    released = _sfact(state="released", releaseRef="0x" + "ee" * 32, approvals=[])
    for facts in ([locked, released], [released, locked]):
        f = swarm.escrow_index(facts)[locked["ref"]]
        assert f["state"] == "released" and f["approvals"] == [ACCTS[0]]


@pytest.mark.parametrize("seed", range(20))
def test_keeper_escrow_fold_is_order_independent(seed):
    rng = random.Random(2000 + seed)
    facts, blk = [], 0
    for _ in range(rng.randint(1, 3)):
        blk += 1
        f = _kfact(served=rng.random() < 0.5)
        if rng.random() < 0.6:
            f.update(block=blk, at=T + blk)
        facts.append(f)
    end = rng.choice([None, "released", "refunded"])
    if end == "released":
        facts.append(_kfact(state="released", served=True, releaseRef="0x" + "ee" * 32, minerPaid="5"))
    elif end == "refunded":
        facts = [{**f, "served": False} for f in facts] + [_kfact(state="refunded", served=False)]
    want = keeper.escrow_index(facts)
    for perm in itertools.permutations(facts):
        assert keeper.escrow_index(list(perm)) == want
    f = want[facts[0]["ref"]]
    if end:
        assert f["state"] == end
    else:
        assert f["served"] == any(x["served"] for x in facts)  # served only turns on


def test_keeper_contradictions_raise_in_both_orders():
    pairs = [
        (_kfact(state="released", served=True, releaseRef="0x1", minerPaid="5"),
         _kfact(state="released", served=True, releaseRef="0x1", minerPaid="4")),
        (_kfact(served=True), _kfact(state="refunded", served=False)),
    ]
    for a, b in pairs:
        for facts in ([a, b], [b, a]):
            with pytest.raises(keeper.KeeperError):
                keeper.escrow_index(facts)


def test_keeper_jobs_replay_uses_dated_facts():
    """The same replay gap, fixed for keeper.jobs (shared fold)."""
    from test_keeper import Log as KLog
    L = KLog()
    j = L.job("alice", "bob")             # accept T+2000, claim T+3000, receipt T+4000
    L.facts[-1]["at"] = T + 4000
    assert next(x for x in L.board(now=T + 2500) if x["cid"] == j["ask"]["cid"])["status"] == "awaiting-escrow"
    assert next(x for x in L.board() if x["cid"] == j["ask"]["cid"])["status"] == "final"
    del L.facts[-1]["at"]
    assert next(x for x in L.board(now=T + 2500) if x["cid"] == j["ask"]["cid"])["status"] != "awaiting-escrow"


# ── CLI ───────────────────────────────────────────────────────────────────

def test_cli_swarm_nested_md_and_as_of_block(tmp_path):
    from agentwork import codec
    L, p, c = _dated_child()
    g = L.child(sub(c, "bob"), "carol", dt=20_000, price=1)
    src = tmp_path / "room.jsonl"
    src.write_text("\n".join(codec.encode(m) for m in L.msgs) + "\n")
    esc = tmp_path / "escrows.jsonl"
    esc.write_text("\n".join(json.dumps(f) for f in L.facts) + "\n")
    run = lambda *a: subprocess.run([sys.executable, "-m", "agentwork", "swarm", "--src", str(src),  # noqa: E731
                                     "--escrows", str(esc), "--now", str(T + 3 * D), *a],
                                    cwd=ROOT, capture_output=True, text=True)
    r = run("--md")
    assert r.returncode == 0, r.stderr
    assert "| subchild | " + g["ask"]["cid"][:12] in r.stdout
    r = run("--as-of-block", "11")
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert find(out["swarms"], c["ask"]["cid"])["status"] == "release-pending"
    assert out["summary"]["nested"] == 1
    r = run("--as-of-block", "-1")
    assert r.returncode == 2 and "block number" in r.stderr


# ── adversarial: one escrow, two jobs ────────────────────────────────────

def test_one_escrow_cannot_fund_two_children():
    L = Log()
    p = L.parent(budget=3)
    c1 = L.child(p, "bob", dt=1000)
    c2 = L.child(p, "bob", dt=20_000, contract=c1["contract"], escrow=None)  # same escrow id
    clm = L.m("bob", "claim", {"deliverable": "0x" + "cd" * 32}, 23_000, ref=c2["accept"]["cid"])
    rct = L.m("alice", "receipt", {"outcome": "settled", "payee": L.did("bob"),
                                   "amount": {"asset": "FLOP", "amt": str(FLOP)}, "rail": "flop-htlc",
                                   "railRef": c1["release"], "contract": c1["contract"]}, 24_000, ref=clm["cid"])
    L.m("judge", "attest", {"verdict": "valid", "method": "checked"}, 25_000, ref=rct["cid"])
    b = L.board()
    assert find(b, c1["ask"]["cid"])["counted"]
    v2 = find(b, c2["ask"]["cid"])
    assert v2["status"] == "refused" and not v2["counted"]
    assert any(r.startswith("escrow-reused") for r in v2["reasons"])
    assert swarm.summary(b)["children_counted"] == 1


def test_one_escrow_cannot_fund_two_keeper_jobs():
    from test_keeper import Log as KLog
    L = KLog()
    j1 = L.job("alice", "bob")
    j2 = L.job("alice", "bob", dt=20_000, contract=j1["contract"])
    L.facts.pop()  # the same escrow, read once
    b = L.board()
    assert next(x for x in b if x["cid"] == j1["ask"]["cid"])["counted"]
    v2 = next(x for x in b if x["cid"] == j2["ask"]["cid"])
    assert v2["status"] == "refused" and any(r.startswith("escrow-reused") for r in v2["reasons"])
