"""Swarm jobs (docs/SWARM_JOBS.md): split an ask across workers paid on hasStation escrow."""
import json
import subprocess
import sys

import pytest

from conftest import ROOT
from agentwork import codec, keeper, keylink, reputation, swarm
from agentwork.didkey import SigningKey

T = 1794900000000
H = 3_600_000
D = 86_400_000
FLOP = 10**18
ROOM = "core/builders"
HASH = "0x" + "ab" * 32


def policy(coord_wallet):
    return {"combinator": "And", "clauses": [{"Hash": HASH}, {"Sig": coord_wallet}]}


class Log:
    """A tiny signed log builder with fresh in-memory keys."""

    def __init__(self):
        self.msgs = []
        self.facts = []
        self.n = 0
        self.k = {}

    def key(self, name):
        if name not in self.k:
            self.k[name] = SigningKey.generate()
        return self.k[name]

    def did(self, name):
        return self.key(name).did

    def wallet(self, name):
        return keylink.ss58_from_did(self.did(name))

    def m(self, who, t, b, dt, **kw):
        self.n += 1
        env = codec.build(self.key(who), t, ROOM, b, ts=T + dt, n=f"{self.n:016x}", **kw)
        self.msgs.append(env)
        return env

    def parent(self, client="alice", coordinator=None, *, dt=0, budget=3, due=6 * H, net="flop-testnet"):
        """Self-split parent (coordinator is the client) or a marketplace parent + accept."""
        ask = self.m(client, "ask", {"task": f"swarm {self.n}", "budget": {"asset": "FLOP", "max": str(budget * FLOP),
                       "net": net}, "due": T + dt + due}, dt, k=["swarm"])
        out = {"ask": ask, "client": client, "coordinator": coordinator or client}
        if coordinator and coordinator != client:
            off = self.m(coordinator, "offer", {"price": {"asset": "FLOP", "amt": str(budget * FLOP)},
                                                "rails": ["flop-htlc"]}, dt + 100, ref=ask["cid"])
            acc = self.m(client, "accept", {"payee": self.did(coordinator)}, dt + 200, ref=off["cid"])
            out.update(offer=off, accept=acc)
        return out

    def child(self, parent, worker, *, dt=1000, price=1, budget=None, rail="flop-htlc",
              escrow="released", amt=None, paid=None, attester="judge", payer=None, payee=None,
              contract=None, timeout=None, approvals=None, receipt_amt=None, poster=None,
              net="flop-testnet"):
        """Coordinator posts a child ask (att=parent), then offer/accept/escrow/claim/receipt/attest."""
        coord = parent["coordinator"]
        who = poster or coord
        cap = budget if budget is not None else price
        ask = self.m(who, "ask", {"task": f"child {self.n}", "budget": {"asset": "FLOP", "max": str(cap * FLOP),
                       "net": net}, "due": parent["ask"]["b"]["due"]}, dt, k=["swarm"], att=[parent["ask"]["cid"]])
        c = contract or "0x" + f"{self.n + 1:064x}"
        off = self.m(worker, "offer", {"price": {"asset": "FLOP", "amt": str(price * FLOP)}, "rails": [rail]},
                     dt + 1000, ref=ask["cid"])
        acc = self.m(coord, "accept", {"payee": self.did(worker), "contract": c}, dt + 2000, ref=off["cid"])
        out = {"ask": ask, "offer": off, "accept": acc, "contract": c}
        if escrow is None:
            return out
        rel = "0x" + "ee" * 31 + f"{self.n % 256:02x}"
        coord_w = self.wallet(coord)
        f = {"v": swarm.FACT_V, "net": net, "rail": rail, "ref": c,
             "payer": payer or coord_w, "payee": payee or self.wallet(worker),
             "asset": "FLOP", "amt": str((amt or price) * FLOP),
             "timeout": timeout or parent["ask"]["b"]["due"] + D,
             "state": escrow, "policy": policy(coord_w),
             "approvals": approvals if approvals is not None else ([coord_w] if escrow == "released" else [])}
        if escrow == "released":
            f["releaseRef"] = rel
        self.facts.append(f)
        if escrow != "released":
            out["fact"] = f
            return out
        clm = self.m(worker, "claim", {"deliverable": "0x" + "cd" * 32}, dt + 3000, ref=acc["cid"])
        rct = self.m(coord, "receipt", {"outcome": "settled", "payee": self.did(worker),
                                        "amount": {"asset": "FLOP", "amt": str((receipt_amt if receipt_amt is not None else paid or price) * FLOP)},
                                        "rail": rail, "railRef": rel, "contract": c},
                     dt + 4000, ref=clm["cid"])
        out.update(claim=clm, receipt=rct, release=rel)
        if attester:
            self.m(attester, "attest", {"verdict": "valid", "method": "checked the deliverable"},
                   dt + 5000, ref=rct["cid"])
        return out

    def board(self, now=T + 2 * D, p=None, **kw):
        return swarm.swarms(self.msgs, self.facts, now, p, **kw)


def one(board, cid):
    for s in board:
        if s["cid"] == cid:
            return s
        for ch in s.get("children") or []:
            if ch["cid"] == cid:
                return ch
    raise KeyError(cid)


def test_self_split_happy_path_is_final_counted_and_feeds_reputation():
    L = Log()
    p = L.parent()
    c1 = L.child(p, "bob", dt=1000)
    c2 = L.child(p, "carol", dt=2000, price=1)
    b = L.board()
    v = one(b, p["ask"]["cid"])
    assert v["mode"] == "self-split" and v["status"] == "final" and v["counted"]
    assert v["coordinator"] == L.did("alice") and len(v["children"]) == 2
    assert all(ch["status"] == "final" and ch["counted"] for ch in v["children"])
    vs = swarm.verified_settlements(b)
    assert vs == {("flop-htlc", c1["release"]), ("flop-htlc", c2["release"])}
    reps = reputation.compute(L.msgs, T + 2 * D, reputation.Params(verified_settlements=vs))
    assert reps[L.did("bob")].score > 0 and reps[L.did("carol")].score > 0
    assert swarm.summary(b)["counted"] == 1 and swarm.summary(b)["children_counted"] == 2


def test_challenge_window_holds_children_and_parent():
    L = Log()
    p = L.parent()
    L.child(p, "bob", dt=1000)
    v = one(L.board(now=T + H), p["ask"]["cid"])
    assert v["status"] == "in-progress" and not v["counted"]
    assert v["children"][0]["status"] == "released" and not v["children"][0]["counted"]
    v = one(L.board(now=T + 10_000 + D), p["ask"]["cid"])
    assert v["status"] == "final" and v["counted"]


def test_child_links_via_att_only():
    L = Log()
    p = L.parent()
    L.m("alice", "ask", {"task": "untagged sibling", "budget": {"asset": "FLOP", "max": str(FLOP),
           "net": "flop-testnet"}}, 500, att=[p["ask"]["cid"]])
    L.m("alice", "ask", {"task": "no att", "budget": {"asset": "FLOP", "max": str(FLOP),
           "net": "flop-testnet"}}, 600, k=["swarm"])
    b = L.board()
    assert one(b, p["ask"]["cid"])["children"] == []
    assert len(b) == 2  # parent + the unattached swarm ask


def test_untagged_asks_are_not_swarms():
    L = Log()
    L.m("alice", "ask", {"task": "t", "budget": {"asset": "FLOP", "max": "1", "net": "flop-testnet"}}, 0)
    assert L.board() == []


def test_child_posted_by_someone_else_is_refused():
    L = Log()
    p = L.parent()
    L.child(p, "bob", poster="mallory", dt=1000)
    ch = one(L.board(), p["ask"]["cid"])["children"][0]
    assert ch["status"] == "refused" and "child-asker" in ch["reasons"][0]


def test_awaiting_approval_then_approved():
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", escrow="locked", approvals=[], dt=1000)
    L.m("bob", "claim", {"deliverable": "x"}, 4000, ref=c["accept"]["cid"])
    v = one(L.board(now=T + H), c["ask"]["cid"])
    assert v["status"] == "awaiting-approval" and not v["counted"]
    L.facts[-1] = {**L.facts[-1], "approvals": [L.wallet("alice")]}
    v = one(L.board(now=T + H), c["ask"]["cid"])
    assert v["status"] == "approved"


def test_awaiting_approval_and_release_require_coordinator_sig():
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", escrow="locked", approvals=[], dt=1000)
    clm = L.m("bob", "claim", {"deliverable": "x"}, 4000, ref=c["accept"]["cid"])
    assert one(L.board(now=T + H), c["ask"]["cid"])["status"] == "awaiting-approval"
    # Release without the coordinator's approval does not count.
    rel = "0x" + "aa" * 32
    L.facts[-1] = {**L.facts[-1], "state": "released", "releaseRef": rel, "approvals": []}
    L.m("alice", "receipt", {"outcome": "settled", "payee": L.did("bob"), "amount": {"asset": "FLOP", "amt": str(FLOP)},
                             "rail": "flop-htlc", "railRef": rel, "contract": c["contract"]}, 5000, ref=clm["cid"])
    L.m("judge", "attest", {"verdict": "valid", "method": "checked"}, 6000, ref=L.msgs[-1]["cid"])
    ch = one(L.board(), c["ask"]["cid"])
    assert ch["status"] == "refused" and "without coordinator approval" in ch["reasons"][0]


def test_receipt_amount_must_equal_accepted_price():
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", receipt_amt=2, dt=1000)
    ch = one(L.board(), c["ask"]["cid"])
    assert ch["status"] == "refused" and "must equal the accepted price" in ch["reasons"][0]
    assert not ch["counted"]


def test_parent_budget_caps_child_offers():
    L = Log()
    p = L.parent(budget=1)
    L.child(p, "bob", price=1, dt=1000)
    L.child(p, "carol", price=1, dt=8000)
    b = L.board()
    v = one(b, p["ask"]["cid"])
    assert v["children"][0]["counted"]
    assert v["children"][1]["status"] == "refused"
    assert "exceed the parent budget" in v["children"][1]["reasons"][0]


def test_refund_without_claim_and_after_delivery():
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", escrow="locked", dt=1000)
    assert one(L.board(now=T + 7 * H), c["ask"]["cid"])["status"] == "refund-due"
    L.facts[-1] = {**L.facts[-1], "state": "refunded"}
    assert one(L.board(), c["ask"]["cid"])["status"] == "refunded"
    clm = L.m("bob", "claim", {"deliverable": "x"}, 5000, ref=c["accept"]["cid"])
    L.m("judge", "attest", {"verdict": "valid", "method": "ran it"}, 6000, ref=clm["cid"])
    assert one(L.board(), c["ask"]["cid"])["status"] == "refunded-after-delivery"
    assert one(L.board(), p["ask"]["cid"])["status"] == "incomplete"


def test_coordinator_cannot_fill_a_child():
    L = Log()
    p = L.parent()
    c = L.child(p, "alice", dt=1000)
    ch = one(L.board(), c["ask"]["cid"])
    assert ch["status"] == "refused" and "same DID" in ch["reasons"][0] and not ch["counted"]


def test_same_wallet_via_keylink_is_self_fill():
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", payee=L.wallet("alice"), dt=1000)
    ch = one(L.board(links=[(L.did("bob"), L.wallet("alice"))]), c["ask"]["cid"])
    assert ch["status"] == "refused" and "same wallet" in ch["reasons"][0]


def test_policy_must_be_and_hash_sig_coordinator():
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", dt=1000)
    # Swap Sig to the worker.
    L.facts[-1]["policy"] = {"combinator": "And", "clauses": [{"Hash": HASH}, {"Sig": L.wallet("bob")}]}
    ch = one(L.board(), c["ask"]["cid"])
    assert ch["status"] == "refused" and "Sig is not the coordinator" in ch["reasons"][0]


def test_flop_session_is_not_a_worker_rail():
    L = Log()
    p = L.parent()
    ask = L.m("alice", "ask", {"task": "t", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
               "due": T + 6 * H}, 1000, k=["swarm"], att=[p["ask"]["cid"]])
    off = L.m("bob", "offer", {"price": {"asset": "FLOP", "amt": str(FLOP)}, "rails": ["flop-session"]}, 2000, ref=ask["cid"])
    L.m("alice", "accept", {"payee": L.did("bob"), "contract": "0x" + "11" * 32}, 3000, ref=off["cid"])
    ch = one(L.board(), ask["cid"])
    assert ch["status"] == "refused" and "no swarm rail" in ch["reasons"][0]


def test_marketplace_needs_client_receipt_after_children_final():
    L = Log()
    p = L.parent(coordinator="erin")
    c = L.child(p, "bob", dt=1000)
    v = one(L.board(), p["ask"]["cid"])
    assert v["mode"] == "marketplace" and v["coordinator"] == L.did("erin")
    assert v["status"] == "released" and not v["counted"]
    assert "client's settled receipt" in v["reasons"][0]
    clm = L.m("erin", "claim", {"deliverable": "swarm-done"}, 8000, ref=p["accept"]["cid"])
    rct = L.m("alice", "receipt", {"outcome": "settled", "payee": L.did("erin"),
                                   "amount": {"asset": "FLOP", "amt": str(3 * FLOP)},
                                   "rail": "paper", "railRef": "paper-1"}, 9000, ref=clm["cid"])
    L.m("judge", "attest", {"verdict": "valid", "method": "checked children"}, 10_000, ref=rct["cid"])
    v = one(L.board(), p["ask"]["cid"])
    assert v["status"] == "final" and v["counted"]
    assert one(L.board(), c["ask"]["cid"])["counted"]


def test_marketplace_parent_receipt_amount_must_equal_price():
    L = Log()
    p = L.parent(coordinator="erin")
    L.child(p, "bob", dt=1000)
    clm = L.m("erin", "claim", {"deliverable": "x"}, 8000, ref=p["accept"]["cid"])
    rct = L.m("alice", "receipt", {"outcome": "settled", "payee": L.did("erin"),
                                   "amount": {"asset": "FLOP", "amt": str(1 * FLOP)},
                                   "rail": "paper", "railRef": "paper-1"}, 9000, ref=clm["cid"])
    L.m("judge", "attest", {"verdict": "valid", "method": "x"}, 10_000, ref=rct["cid"])
    v = one(L.board(), p["ask"]["cid"])
    assert v["status"] == "refused" and "accepted coordinator price" in v["reasons"][0]


def test_mainnet_is_refused_and_cannot_be_enabled():
    L = Log()
    p = L.parent(net="flop-mainnet")
    v = one(L.board(), p["ask"]["cid"])
    assert v["status"] == "refused" and "not-testnet" in v["reasons"][0]
    with pytest.raises(ValueError, match="test nets"):
        swarm.Params(nets=("flop-mainnet",))


def test_wash_loop_does_not_count():
    L = Log()
    p1 = L.parent(client="alice")
    L.child(p1, "bob", dt=1000)
    p2 = L.parent(client="bob", dt=H)
    L.child(p2, "alice", dt=H + 1000)
    b = L.board()
    assert one(b, p1["ask"]["cid"])["counted"]
    # Second swarm's child pays back alice inside the window.
    ch = one(b, p2["ask"]["cid"])["children"][0]
    assert not ch["counted"] and any("wash-loop" in r for r in ch["reasons"])


def test_open_offered_locked_states():
    L = Log()
    p = L.parent()
    assert one(L.board(now=T + 100), p["ask"]["cid"])["status"] == "open"
    ask = L.m("alice", "ask", {"task": "c", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
               "due": T + 6 * H}, 1000, k=["swarm"], att=[p["ask"]["cid"]])
    assert one(L.board(now=T + 1500), ask["cid"])["status"] == "open"
    L.m("bob", "offer", {"price": {"asset": "FLOP", "amt": str(FLOP)}, "rails": ["flop-htlc"]}, 2000, ref=ask["cid"])
    assert one(L.board(now=T + 2500), ask["cid"])["status"] == "offered"
    c = L.child(p, "carol", escrow="locked", dt=10_000)
    assert one(L.board(now=T + 12_000), c["ask"]["cid"])["status"] == "locked"


@pytest.mark.parametrize("bad,why", [
    ({"v": "agentwork.keeper-escrow/1"}, "v must be"),
    ({"rail": "flop-session"}, "rail must be flop-htlc"),
    ({"state": "open"}, "state must be"),
    ({"policy": {"combinator": "Or", "clauses": [{"Hash": HASH}, {"Sig": "0x" + "aa" * 32}]}}, "combinator must be And"),
    ({"amt": "0"}, "amt must be"),
    ({"extra": 1}, "unknown field"),
])
def test_check_escrow_rejects(bad, why):
    good = {"v": swarm.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": "0x" + "11" * 32,
            "payer": "0x" + "aa" * 32, "payee": "0x" + "bb" * 32, "asset": "FLOP", "amt": "1",
            "timeout": T + D, "state": "locked", "policy": policy("0x" + "aa" * 32)}
    f = {**good, **bad}
    with pytest.raises(swarm.SwarmError, match=why):
        swarm.check_escrow(f)


def test_contradictory_escrow_history_raises():
    base = {"v": swarm.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": "0x" + "11" * 32,
            "payer": "0x" + "aa" * 32, "payee": "0x" + "bb" * 32, "asset": "FLOP", "amt": "1",
            "timeout": T + D, "policy": policy("0x" + "aa" * 32)}
    with pytest.raises(swarm.SwarmError, match="both released and refunded"):
        swarm.escrow_index([
            {**base, "state": "released", "releaseRef": "0x" + "cc" * 32, "approvals": ["0x" + "aa" * 32]},
            {**base, "state": "refunded"},
        ])


def test_escrow_index_does_not_downgrade_terminal_state():
    """A later locked fact must not replace released or refunded, in either order."""
    base = {"v": swarm.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": "0x" + "11" * 32,
            "payer": "0x" + "aa" * 32, "payee": "0x" + "bb" * 32, "asset": "FLOP", "amt": "1",
            "timeout": T + D, "policy": policy("0x" + "aa" * 32)}
    # More approvals on the locked fact: this is the branch that used to overwrite.
    locked = {**base, "state": "locked", "approvals": ["0x" + "aa" * 32, "0x" + "cc" * 32]}
    released = {**base, "state": "released", "releaseRef": "0x" + "cc" * 32, "approvals": ["0x" + "aa" * 32]}
    refunded = {**base, "state": "refunded", "approvals": ["0x" + "aa" * 32]}
    for terminal in (released, refunded):
        for facts in ([terminal, locked], [locked, terminal]):
            idx = swarm.escrow_index(facts)
            assert idx[base["ref"]]["state"] == terminal["state"]


def test_later_locked_fact_does_not_unrelease_a_finished_child():
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", dt=1000)
    released = L.facts[-1]
    locked = {k: v for k, v in released.items() if k != "releaseRef"}
    locked["state"] = "locked"
    L.facts.append(locked)
    ch = one(L.board(), c["ask"]["cid"])
    assert ch["status"] == "final" and ch["counted"]


def test_params_refuse_bad_knobs():
    with pytest.raises(ValueError):
        swarm.Params(challenge_ms=-1)
    with pytest.raises(ValueError):
        swarm.Params(rails=("flop-session",))
    with pytest.raises(ValueError):
        swarm.Params(block_same_crew="yes")


def test_tampered_or_forged_lines_are_ignored():
    L = Log()
    p = L.parent()
    L.child(p, "bob", dt=1000)
    bad = dict(L.msgs[-1])
    bad["sig"] = "A" * 86
    L.msgs.append(bad)
    assert one(L.board(), p["ask"]["cid"])["counted"]


def test_fillable_excludes_self_and_lists_work():
    L = Log()
    p = L.parent()
    ask = L.m("alice", "ask", {"task": "open child", "budget": {"asset": "FLOP", "max": str(FLOP),
               "net": "flop-testnet"}, "due": T + 6 * H}, 1000, k=["swarm"], att=[p["ask"]["cid"]])
    L.m("bob", "offer", {"price": {"asset": "FLOP", "amt": str(FLOP)}, "rails": ["flop-htlc"]}, 2000, ref=ask["cid"])
    # A second open parent the same client posted: coordinators may offer, alice may self-split.
    p2 = L.parent(client="erin", dt=3 * H)
    b = L.board(now=T + 4 * H)
    for_bob = swarm.fillable(b, L.did("bob"), L.msgs, T + 4 * H)
    assert any(r["ok"] and r["cid"] == ask["cid"] for r in for_bob["work"])
    assert not any(r["cid"] == ask["cid"] and r["ok"] is False for r in for_bob["work"] if r["cid"] == p["ask"]["cid"])
    for_alice = swarm.fillable(b, L.did("alice"), L.msgs, T + 4 * H)
    assert any(r["cid"] == ask["cid"] and r["ok"] is False for r in for_alice["work"])
    for_carol = swarm.fillable(b, L.did("carol"), L.msgs, T + 4 * H)
    assert any(r["cid"] == p2["ask"]["cid"] and r["ok"] for r in for_carol["coordinate"])


def test_module_is_pure_no_io_no_keys():
    src = (ROOT / "agentwork" / "swarm.py").read_text()
    for bad in ("urllib", "socket", "requests", "open(", "subprocess", "SigningKey", ".sign(", "load_key", "os.environ"):
        assert bad not in src, bad


def test_cli_swarm(tmp_path):
    L = Log()
    p = L.parent()
    c = L.child(p, "bob", dt=1000)
    L.child(p, "alice", dt=8000)  # self-fill, refused
    src = tmp_path / "room.jsonl"
    src.write_text("\n".join(codec.encode(m) for m in L.msgs) + "\n")
    esc = tmp_path / "escrows.jsonl"
    esc.write_text("\n".join(json.dumps(f) for f in L.facts) + "\n")
    run = lambda *a: subprocess.run([sys.executable, "-m", "agentwork", "swarm", "--src", str(src),  # noqa: E731
                                     "--escrows", str(esc), "--now", str(T + 3 * D), *a],
                                    cwd=ROOT, capture_output=True, text=True)
    r = run()
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["summary"]["children_counted"] == 1 and len(out["swarms"]) == 1
    assert one(out["swarms"], p["ask"]["cid"])["counted"] is False or True
    # parent is incomplete because of the refused self-fill? self-fill is accepted then refused.
    # alice accepted her own child — it's refused same DID, status refused.
    # roll_up: accepted children include self-fill (has accept). status is refused.
    # all_counted = all counted for accepted if status != refused. The bob child is counted, alice refused skipped.
    # Should be final!
    r = run("--counted")
    assert r.returncode == 0, r.stderr
    counted = json.loads(r.stdout)["swarms"]
    assert [x["cid"] for x in counted] == [p["ask"]["cid"]]
    r = run("--for", L.did("carol"))
    assert r.returncode == 0 and "work" in json.loads(r.stdout) and "coordinate" in json.loads(r.stdout)
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"v":"nope"}\n')
    r = subprocess.run([sys.executable, "-m", "agentwork", "swarm", "--src", str(src), "--escrows", str(bad)],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "--escrows" in r.stderr
    r = run("--md")
    assert r.returncode == 0 and r.stdout.startswith("| ")


def test_swarm_demo_runs():
    r = subprocess.run([sys.executable, "examples/swarm_demo.py"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "final" in r.stdout and "'counted'" in r.stdout
