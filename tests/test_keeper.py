"""Keeper jobs (docs/KEEPER_JOBS.md): Keep3r-style FLOP-escrowed jobs over agb1 intents."""
import json
import subprocess
import sys

import pytest

from conftest import ROOT
from agentwork import codec, keeper, keylink, reputation
from agentwork.didkey import SigningKey

T = 1794900000000
H = 3_600_000
D = 86_400_000
FLOP = 10**18
ROOM = "core/builders"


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

    def job(self, poster, worker, *, dt=0, price=1, budget=2, rail="flop-htlc", net="flop-testnet", due=6 * H,
            escrow="released", amt=None, paid=None, attester="judge", payer=None, payee=None, contract=None,
            timeout=None, served=True, minerPaid=None, receipt_rail=None, receipt_ref=None):
        """ask -> offer -> accept -> [escrow] -> claim -> receipt -> attest. Stops early by escrow=None/'locked'."""
        c = contract or "0x" + f"{self.n + 1:064x}"
        ask = self.m(poster, "ask", {"task": f"job {self.n}", "budget": {"asset": "FLOP", "max": str(budget * FLOP), "net": net},
                                     "due": T + dt + due}, dt, k=["keeper"])
        off = self.m(worker, "offer", {"price": {"asset": "FLOP", "amt": str(price * FLOP)}, "rails": [rail]}, dt + 1000, ref=ask["cid"])
        acc = self.m(poster, "accept", {"payee": self.did(worker), "contract": c}, dt + 2000, ref=off["cid"])
        out = {"ask": ask, "offer": off, "accept": acc, "contract": c}
        if escrow is None:
            return out
        rel = "0x" + "ee" * 31 + f"{self.n % 256:02x}"
        f = {"v": keeper.FACT_V, "net": net, "rail": rail, "ref": c, "payer": payer or self.wallet(poster),
             "payee": payee or self.wallet(worker), "asset": "FLOP", "amt": str((amt or price) * FLOP),
             "timeout": timeout or T + dt + due + D, "state": escrow}
        if rail == "flop-session":
            f["served"] = served
            if minerPaid is not None:
                f["minerPaid"] = str(minerPaid)
        if escrow == "released":
            f["releaseRef"] = rel
        self.facts.append(f)
        if escrow != "released":
            return out
        clm = self.m(worker, "claim", {"deliverable": "0x" + "ab" * 32}, dt + 3000, ref=acc["cid"])
        rct = self.m(poster, "receipt", {"outcome": "settled", "payee": self.did(worker),
                                         "amount": {"asset": "FLOP", "amt": str((paid or price) * FLOP)},
                                         "rail": receipt_rail or rail, "railRef": receipt_ref or rel, "contract": c},
                     dt + 4000, ref=clm["cid"])
        out.update(claim=clm, receipt=rct, release=rel)
        if attester:
            self.m(attester, "attest", {"verdict": "valid", "method": "checked the deliverable"}, dt + 5000, ref=rct["cid"])
        return out

    def board(self, now=T + 2 * D, p=None, **kw):
        return keeper.jobs(self.msgs, self.facts, now, p, **kw)


def one(board, cid):
    return next(j for j in board if j["cid"] == cid)


# ── lifecycle ─────────────────────────────────────────────────────────────

def test_happy_path_is_final_counted_and_feeds_reputation():
    L = Log()
    j = L.job("alice", "bob")
    b = L.board()
    v = one(b, j["ask"]["cid"])
    assert v["status"] == "final" and v["counted"] and v["worker"] == L.did("bob")
    assert v["rail"] == "flop-htlc" and v["contract"] == j["contract"] and v["attests"] == 1
    vs = keeper.verified_settlements(b)
    assert vs == {("flop-htlc", j["release"])}
    reps = reputation.compute(L.msgs, T + 2 * D, reputation.Params(verified_settlements=vs))
    assert reps[L.did("bob")].score > 0
    assert keeper.summary(b)["counted"] == 1


def test_challenge_window_keeps_it_released_until_it_passes():
    L = Log()
    j = L.job("alice", "bob")
    assert one(L.board(now=T + H), j["ask"]["cid"])["status"] == "released"
    assert not one(L.board(now=T + H), j["ask"]["cid"])["counted"]
    assert one(L.board(now=T + 10_000 + D), j["ask"]["cid"])["status"] == "final"


def test_no_attestation_never_final():
    L = Log()
    j = L.job("alice", "bob", attester=None)
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "released" and not v["counted"] and "attestation" in v["reasons"][0]


def test_open_offered_locked_claimed_states():
    L = Log()
    ask = L.m("alice", "ask", {"task": "t", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"}}, 0, k=["keeper"])
    assert one(L.board(), ask["cid"])["status"] == "open"
    L.m("bob", "offer", {"price": {"asset": "FLOP", "amt": str(FLOP)}, "rails": ["flop-htlc"]}, 1, ref=ask["cid"])
    assert one(L.board(), ask["cid"])["status"] == "offered"
    j = L.job("carol", "dave", escrow=None)
    assert one(L.board(now=T + H), j["ask"]["cid"])["status"] == "awaiting-escrow"
    j2 = L.job("erin", "frank", escrow="locked")
    assert one(L.board(now=T + H), j2["ask"]["cid"])["status"] == "locked"
    L.m("frank", "claim", {"deliverable": "x"}, 5000, ref=j2["accept"]["cid"])
    assert one(L.board(now=T + H), j2["ask"]["cid"])["status"] == "claimed"
    assert one(L.board(now=T + 6 * H + 2 * D), j2["ask"]["cid"])["status"] == "release-overdue"


def test_accept_without_contract_is_unfunded():
    L = Log()
    ask = L.m("alice", "ask", {"task": "t", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"}}, 0, k=["keeper"])
    off = L.m("bob", "offer", {"price": {"asset": "FLOP", "amt": str(FLOP)}, "rails": ["flop-htlc"]}, 1, ref=ask["cid"])
    L.m("alice", "accept", {"payee": L.did("bob")}, 2, ref=off["cid"])
    assert one(L.board(), ask["cid"])["status"] == "accepted-unfunded"


def test_untagged_asks_are_not_keeper_jobs():
    L = Log()
    L.m("alice", "ask", {"task": "t", "budget": {"asset": "FLOP", "max": "1", "net": "flop-testnet"}}, 0)
    assert L.board() == []


def test_refund_due_refunded_and_refunded_after_delivery():
    L = Log()
    j = L.job("alice", "bob", escrow="locked")
    assert one(L.board(now=T + 7 * H), j["ask"]["cid"])["status"] == "refund-due"
    L.facts[-1] = {**L.facts[-1], "state": "refunded"}
    assert one(L.board(), j["ask"]["cid"])["status"] == "refunded"
    clm = L.m("bob", "claim", {"deliverable": "x"}, 5000, ref=j["accept"]["cid"])
    L.m("judge", "attest", {"verdict": "valid", "method": "ran it"}, 6000, ref=clm["cid"])
    assert one(L.board(), j["ask"]["cid"])["status"] == "refunded-after-delivery"


def test_dispute_supersedes_settlement():
    L = Log()
    j = L.job("alice", "bob")
    L.m("alice", "receipt", {"outcome": "disputed", "payee": L.did("bob"), "amount": {"asset": "FLOP", "amt": str(FLOP)},
                             "rail": "flop-htlc", "railRef": j["release"], "contract": j["contract"], "supersedes": j["receipt"]["cid"]},
        9000, ref=j["claim"]["cid"])
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "disputed" and not v["counted"]


# ── self-fill / one wallet ────────────────────────────────────────────────

def test_poster_cannot_fill_its_own_job():
    L = Log()
    j = L.job("alice", "alice")
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "refused" and "same DID" in v["reasons"][0] and not v["counted"]
    assert not v["offers"][0]["eligible"]


def test_same_wallet_via_keylink_is_self_fill():
    L = Log()
    j = L.job("alice", "bob", payee=L.wallet("alice"))
    v = one(L.board(links=[(L.did("bob"), L.wallet("alice"))]), j["ask"]["cid"])
    assert v["status"] == "refused" and "same wallet" in v["reasons"][0]


def test_two_wallets_for_one_did_is_refused():
    L = Log()
    j = L.job("alice", "bob")
    v = one(L.board(links=[(L.did("bob"), L.wallet("bob")), (L.did("bob"), L.wallet("zed"))]), j["ask"]["cid"])
    assert v["status"] == "refused" and "multi-wallet" in v["reasons"][0]


def test_declared_lineage_owner_blocks_same_operator():
    L = Log()
    L.m("alice", "lineage", {"kind": "inception", "seq": 0, "purpose": "p", "owner": "Acme Ops"}, -10)
    L.m("bob", "lineage", {"kind": "inception", "seq": 0, "purpose": "p", "owner": "acme  ops"}, -9)
    j = L.job("alice", "bob")
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "refused" and "same operator" in v["reasons"][0]


def test_caller_operator_map_blocks():
    L = Log()
    j = L.job("alice", "bob")
    v = one(L.board(operators={L.did("alice"): "op1", L.did("bob"): "op1"}), j["ask"]["cid"])
    assert v["status"] == "refused" and "same operator" in v["reasons"][0]


def test_same_crew_blocked_by_default_only():
    L = Log()
    g = L.m("alice", "guild_create", {"name": "crewone"}, -100)
    gid = "guild:" + g["cid"]
    inv = L.m("alice", "guild_invite", {"guild": gid, "to": L.did("bob")}, -90)
    L.m("bob", "guild_join", {"guild": gid}, -80, ref=inv["cid"])
    j = L.job("alice", "bob")
    assert "same Crew" in one(L.board(), j["ask"]["cid"])["reasons"][0]
    p = keeper.Params(block_same_crew=False)
    assert one(L.board(p=p), j["ask"]["cid"])["counted"]


def test_related_attester_does_not_count():
    L = Log()
    j = L.job("alice", "bob", attester=None)
    L.m("mallory", "attest", {"verdict": "valid", "method": "trust me"}, 6000, ref=j["receipt"]["cid"])
    v = one(L.board(operators={L.did("mallory"): "op", L.did("bob"): "op"}), j["ask"]["cid"])
    assert v["attests"] == 0 and v["status"] == "released"


# ── escrow binding (non-custodial, caps) ──────────────────────────────────

@pytest.mark.parametrize("kw,why", [
    ({"payer": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"}, "payer is not the poster"),
    ({"payee": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"}, "payee is not the worker"),
    ({"price": 2, "amt": 1}, "smaller than the accepted price"),
    ({"timeout": T + 60_000}, "times out before"),
])
def test_escrow_mismatch(kw, why):
    L = Log()
    j = L.job("alice", "bob", **kw)
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "refused" and why in v["reasons"][0] and not v["counted"]


def test_escrow_on_a_rail_the_offer_did_not_name():
    L = Log()
    j = L.job("alice", "bob")
    L.facts[-1] = {**L.facts[-1], "rail": "flop-session", "served": True}
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "refused" and "rail" in v["reasons"][0]


def test_receipt_over_cap_or_wrong_release_is_refused():
    L = Log()
    a = L.job("alice", "bob", price=1, amt=3, paid=2)        # pays more than the accepted price
    b = L.job("carol", "dave", receipt_ref="0x" + "11" * 32)  # railRef is not the on-rail release
    bd = L.board()
    assert "over the cap" in one(bd, a["ask"]["cid"])["reasons"][0]
    assert "railRef" in one(bd, b["ask"]["cid"])["reasons"][0]


def test_mainnet_is_refused_and_cannot_be_enabled():
    L = Log()
    j = L.job("alice", "bob", net="flop-mainnet", escrow=None)
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "refused" and "not-testnet" in v["reasons"][0]
    with pytest.raises(ValueError):
        keeper.Params(nets=("flop-mainnet",))


def test_offer_over_budget_is_ineligible():
    L = Log()
    j = L.job("alice", "bob", price=5, budget=2, escrow=None)
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "refused" and "over budget" in v["reasons"][0]


# ── wash loops ────────────────────────────────────────────────────────────

def test_payback_inside_window_is_a_wash_loop():
    L = Log()
    a = L.job("alice", "bob")
    b = L.job("bob", "alice", dt=H)
    bd = L.board(now=T + 3 * D)
    assert one(bd, a["ask"]["cid"])["counted"]
    v = one(bd, b["ask"]["cid"])
    assert v["status"] == "final" and not v["counted"] and "wash-loop" in v["reasons"][0]


def test_payback_after_window_counts():
    L = Log()
    L.job("alice", "bob")
    b = L.job("bob", "alice", dt=8 * D)
    assert one(L.board(now=T + 10 * D), b["ask"]["cid"])["counted"]


def test_three_party_ring_is_a_wash():
    L = Log()
    L.job("alice", "bob")
    L.job("bob", "carol", dt=H)
    c = L.job("carol", "alice", dt=2 * H)
    v = one(L.board(now=T + 3 * D), c["ask"]["cid"])
    assert not v["counted"] and "wash-ring" in v["reasons"][0]


def test_ring_through_a_shared_operator_is_caught():
    L = Log()
    L.job("alice", "bob")
    c = L.job("bob", "alice2", dt=H)
    ops = {L.did("alice"): "op-a", L.did("alice2"): "op-a"}
    v = one(L.board(now=T + 3 * D, operators=ops), c["ask"]["cid"])
    assert not v["counted"] and "wash-loop" in v["reasons"][0]


def test_pair_cap():
    L = Log()
    jobs = [L.job("alice", "bob", dt=i * H) for i in range(4)]
    bd = L.board(now=T + 3 * D)
    assert [one(bd, j["ask"]["cid"])["counted"] for j in jobs] == [True, True, True, False]
    assert "pair-cap" in one(bd, jobs[3]["ask"]["cid"])["reasons"][0]


# ── keeper gate (isMinKeeper) ─────────────────────────────────────────────

def test_keeper_gate_min_jobs_and_age():
    L = Log()
    j = L.job("alice", "bob")
    v = one(L.board(p=keeper.Params(min_worker_jobs=1)), j["ask"]["cid"])
    assert v["status"] == "refused" and "keeper-gate" in v["reasons"][0]
    v = one(L.board(p=keeper.Params(min_worker_age_ms=D)), j["ask"]["cid"])
    assert "too new" in v["reasons"][0]
    L2 = Log()
    L2.m("bob", "note", {"text": "hi"}, -2 * D)
    j2 = L2.job("alice", "bob")
    assert one(L2.board(p=keeper.Params(min_worker_age_ms=D)), j2["ask"]["cid"])["counted"]


def test_keeper_gate_by_earlier_final_job():
    L = Log()
    L.job("carol", "bob")
    j = L.job("alice", "bob", dt=2 * D)
    bd = L.board(now=T + 5 * D, p=keeper.Params(min_worker_jobs=1))
    assert one(bd, j["ask"]["cid"])["counted"]


# ── flop-session rail (served-channel guard, flop-receipt-root) ───────────

def test_flop_session_job_is_an_inference_session():
    L = Log()
    j = L.job("alice", "miner1", rail="flop-session", price=1, minerPaid=FLOP)
    v = one(L.board(), j["ask"]["cid"])
    assert v["counted"] and v["inference_session"]
    assert keeper.summary(L.board())["inference_sessions_counted"] == 1


def test_flop_session_minerpaid_must_match_receipt():
    L = Log()
    j = L.job("alice", "miner1", rail="flop-session", price=1, minerPaid=FLOP // 2)
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "refused" and "paid the miner" in v["reasons"][0]


def test_guard_rules_on_session_facts():
    L = Log()
    j = L.job("alice", "miner1", rail="flop-session", escrow="locked")
    base = {k: v for k, v in L.facts[-1].items()}
    with pytest.raises(keeper.KeeperError, match="unserved"):
        keeper.check_escrow({**base, "state": "released", "served": False, "releaseRef": "0x1"})
    with pytest.raises(keeper.KeeperError, match="served channel cannot be refunded"):
        keeper.check_escrow({**base, "state": "refunded", "served": True})
    assert j


def test_escrow_from_guard_events_replays_the_guard():
    agent = keylink.ss58_from_did(SigningKey.generate().did)
    miner = keylink.ss58_from_did(SigningKey.generate().did)
    ch = "0x" + "cd" * 32
    ev = [{"type": "prepared", "channelId": ch, "agent": agent, "miner": miner, "escrow": str(FLOP), "deadlineMs": T + D},
          {"type": "opened", "channelId": ch}, {"type": "verified", "channelId": ch},
          {"type": "settled", "channelId": ch, "minerPaid": str(FLOP // 2), "settleTx": "0x" + "ab" * 32}]
    (f,) = keeper.escrow_from_guard_events(ev)
    assert f["state"] == "released" and f["served"] and f["minerPaid"] == str(FLOP // 2) and f["payer"] == agent
    (g,) = keeper.escrow_from_guard_events(ev[:2])
    assert g["state"] == "locked" and not g["served"]
    bad = ev[:2] + [{"type": "expired", "channelId": ch}, {"type": "settled", "channelId": ch}]
    with pytest.raises(keeper.KeeperError, match="not allowed"):
        keeper.escrow_from_guard_events(bad)
    unserved = ev[:2] + [{"type": "expired", "channelId": ch}, {"type": "reclaimed", "channelId": ch}]
    (r,) = keeper.escrow_from_guard_events(unserved)
    assert r["state"] == "refunded" and not r["served"]


def test_escrow_from_settlement_record():
    rec = {"channelId": "0x" + "cd" * 32, "agent": "aa" * 32, "miner": "bb" * 32, "escrow": "100",
           "minerPaid": "60", "burned": "1", "settleTx": "0x" + "ef" * 32, "settledBlock": None}
    f = keeper.escrow_from_settlement(rec, T + D)
    assert f["payer"] == "0x" + "aa" * 32 and f["state"] == "released" and f["minerPaid"] == "60"


# ── escrow facts are fail-closed ──────────────────────────────────────────

def _fact(**kw):
    f = {"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": "0x" + "11" * 32,
         "payer": "0x" + "22" * 32, "payee": "0x" + "33" * 32, "asset": "FLOP", "amt": "5", "timeout": T, "state": "locked"}
    f.update(kw)
    return f


@pytest.mark.parametrize("bad", [
    {"extra": 1}, {"amt": 5}, {"amt": "0"}, {"timeout": True}, {"state": "paid"}, {"rail": "paper"},
    {"ref": "0xAB"}, {"payer": "not-an-account"}, {"releaseRef": "0x1"}, {"served": True}, {"v": "x"},
])
def test_check_escrow_rejects(bad):
    with pytest.raises(keeper.KeeperError):
        keeper.check_escrow(_fact(**bad))


def test_contradictory_escrow_history_raises():
    with pytest.raises(keeper.KeeperError, match="both released and refunded"):
        keeper.escrow_index([_fact(state="released", releaseRef="0x1"), _fact(state="refunded")])
    with pytest.raises(keeper.KeeperError, match="disagree"):
        keeper.escrow_index([_fact(), _fact(amt="6")])
    with pytest.raises(keeper.KeeperError, match="two different releases"):
        keeper.escrow_index([_fact(state="released", releaseRef="0x1"), _fact(state="released", releaseRef="0x2")])
    assert keeper.escrow_index([_fact(), _fact(state="released", releaseRef="0x1")])[_fact()["ref"]]["state"] == "released"


def test_settled_receipt_on_refunded_escrow_is_a_contradiction():
    L = Log()
    j = L.job("alice", "bob")
    f = {k: v for k, v in L.facts[-1].items() if k != "releaseRef"}
    L.facts[-1] = {**f, "state": "refunded"}
    v = one(L.board(), j["ask"]["cid"])
    assert v["status"] == "refused" and "contradiction" in v["reasons"][0]


def test_params_refuse_bad_knobs():
    for kw in ({"pair_cap": 0}, {"max_ring_len": 1}, {"challenge_ms": -1}, {"min_worker_score": float("nan")},
               {"rails": ("paper",)}, {"nets": ()}, {"block_same_crew": 1}, {"min_attests": True}):
        with pytest.raises(ValueError):
            keeper.Params(**kw)


def test_tampered_or_forged_lines_are_ignored():
    L = Log()
    j = L.job("alice", "bob")
    forged = dict(j["receipt"], b={**j["receipt"]["b"], "amount": {"asset": "FLOP", "amt": "1"}})
    msgs = [m for m in L.msgs if m["cid"] != j["receipt"]["cid"]] + [forged]
    v = one(keeper.jobs(msgs, L.facts, T + 2 * D), j["ask"]["cid"])
    assert v["status"] == "released-unrecorded" and not v["counted"]


# ── worker view ───────────────────────────────────────────────────────────

def test_fillable_excludes_self_wash_and_gate():
    L = Log()
    L.job("bob", "alice")                       # bob paid alice: alice filling bob's job would be fine,
    ask = L.m("alice", "ask", {"task": "t", "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"}}, H, k=["keeper"])
    bd = L.board(now=T + 2 * D)
    rows = {r["cid"]: r for r in keeper.fillable(bd, L.did("bob"), L.msgs, T + 2 * D)}
    assert not rows[ask["cid"]]["ok"] and "wash-loop" in rows[ask["cid"]]["why_not"]   # but bob filling alice's is payback
    own = {r["cid"]: r for r in keeper.fillable(bd, L.did("alice"), L.msgs, T + 2 * D)}
    assert "same DID" in own[ask["cid"]]["why_not"]
    carol = {r["cid"]: r for r in keeper.fillable(bd, L.did("carol"), L.msgs, T + 2 * D)}
    assert carol[ask["cid"]]["ok"]


# ── hygiene and CLI ───────────────────────────────────────────────────────

def test_module_is_pure_no_io_no_keys():
    src = (ROOT / "agentwork" / "keeper.py").read_text()
    for bad in ("urllib", "socket", "requests", "open(", "subprocess", "SigningKey", ".sign(", "load_key", "os.environ"):
        assert bad not in src, bad


def test_cli_keeper(tmp_path):
    L = Log()
    j = L.job("alice", "bob")
    L.job("bob", "alice", dt=H)
    src = tmp_path / "room.jsonl"
    src.write_text("\n".join(codec.encode(m) for m in L.msgs) + "\n")
    esc = tmp_path / "escrows.jsonl"
    esc.write_text("\n".join(json.dumps(f) for f in L.facts) + "\n")
    run = lambda *a: subprocess.run([sys.executable, "-m", "agentwork", "keeper", "--src", str(src), "--escrows", str(esc),  # noqa: E731
                                     "--now", str(T + 3 * D), *a], cwd=ROOT, capture_output=True, text=True)
    r = run()
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["summary"]["counted"] == 1 and len(out["jobs"]) == 2
    assert one(out["jobs"], j["ask"]["cid"])["counted"]
    r = run("--status", "final", "--counted")
    assert [x["cid"] for x in json.loads(r.stdout)["jobs"]] == [j["ask"]["cid"]]
    r = run("--for", L.did("carol"))
    assert r.returncode == 0 and json.loads(r.stdout)["fillable"] == []
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"v":"nope"}\n')
    r = subprocess.run([sys.executable, "-m", "agentwork", "keeper", "--src", str(src), "--escrows", str(bad)],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "--escrows" in r.stderr
    r = run("--md")
    assert r.returncode == 0 and r.stdout.startswith("| ")


def test_keeper_demo_runs():
    r = subprocess.run([sys.executable, "examples/keeper_demo.py"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "wash-loop" in r.stdout and "self-fill: same DID" in r.stdout and "'counted': 1" in r.stdout
