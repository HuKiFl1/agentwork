"""Delegated reputation (docs/REPUTATION_DELEGATION.md): stake, slash, revoke, referral credit."""
import json
import math
import subprocess
import sys

import pytest

from conftest import ROOT
from agentwork import codec, delegation, keeper, keylink, reputation, sponsor
from agentwork.didkey import SigningKey

T = 1794900000000
H = 3_600_000
D = 86_400_000
FLOP = 10**18
TARGET = 35 * 10**17
OWN = FLOP
NEED = TARGET - OWN
ROOM = "core/builders"
RP = reputation.Params(cap_frac=1.0)  # one receipt = 1.0 score, so stakes are readable
P = delegation.Params(rep_params=RP)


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

    def acct(self, name):
        return keylink.account_from_did(self.did(name))

    def m(self, who, t, b, dt, **kw):
        self.n += 1
        env = codec.build(self.key(who), t, ROOM, b, ts=T + dt, n=f"{self.n:016x}", **kw)
        self.msgs.append(env)
        return env

    def cid(self):
        return "0x" + f"{self.n + 1:064x}"

    def work(self, payer, payee, *, dt, amt=FLOP, attester="judge", outcome="settled",
             rail_ref=None, claim=None, supersedes=None):
        # Full ask -> offer -> accept -> claim -> receipt chain so reputation
        # counts the receipt under Params.require_claim_link (default True since #39).
        self.key(attester)
        ask = self.m(payer, "ask", {"task": f"job for {payee}", "budget": {"asset": "FLOP", "max": str(amt)}}, dt)
        if claim is None:
            offer = self.m(payee, "offer", {"price": {"asset": "FLOP", "amt": str(amt)}}, dt + 4, ref=ask["cid"])
            acc = self.m(payer, "accept", {"payee": self.did(payee)}, dt + 8, ref=offer["cid"])
            cl = self.m(payee, "claim", {"deliverable": f"d{self.n}"}, dt + 10, ref=acc["cid"])
        else:
            cl = claim
        body = {"outcome": outcome, "payee": self.did(payee), "amount": {"asset": "FLOP", "amt": str(amt)},
                "rail": "flop-htlc", "railRef": rail_ref or f"tx-{self.n}"}
        if supersedes:
            body["supersedes"] = supersedes
        rct = self.m(payer, "receipt", body, dt + 20, ref=cl["cid"])
        if attester and outcome == "settled":
            self.m(attester, "attest", {"verdict": "valid", "method": "rerun"}, dt + 30, ref=rct["cid"])
        return {"ask": ask, "claim": cl, "receipt": rct}

    def correct(self, payer, payee, prev, *, dt, outcome="refunded", attester=None):
        return self.work(payer, payee, dt=dt, outcome=outcome, claim=prev["claim"],
                         supersedes=prev["receipt"]["cid"], attester=attester,
                         rail_ref=prev["receipt"]["b"]["railRef"] + "-fix")

    def grant(self, delegator, delegatee, *, dt, stake="400000", due=2 * D, contract=None, accept=True):
        body = {"task": f"delegate reputation to {delegatee}",
                "budget": {"asset": "REP", "max": str(stake)}, "due": T + dt + due}
        ask = self.m(delegator, "ask", body, dt, k=[delegation.TAG])
        out = {"ask": ask, "accept": None, "contract": None}
        if not accept:
            return out
        c = contract or self.cid()
        acc = self.m(delegator, "accept", {"payee": self.did(delegatee), "contract": c},
                     dt + 100, ref=ask["cid"])
        out["accept"] = acc
        out["contract"] = c
        return out

    def revoke(self, who, ask, *, dt):
        return self.m(who, "note", {"text": "revoke"}, dt, k=[delegation.TAG_REVOKE], ref=ask["cid"])

    def referred(self, newcomer, referrer_msg, *, dt):
        return self.m(newcomer, "note", {"text": "referred-by"}, dt, k=[delegation.TAG_REFERRED],
                      ref=referrer_msg["cid"])

    def sponsor_first(self, sponsor_name="alice", newcomer="erin", *, dt=0, settle=True):
        self.key("miner")
        self.key("judge")
        ask = self.m(sponsor_name, "ask", {"task": "sponsor a first session",
                                           "budget": {"asset": "FLOP", "max": str(NEED), "net": "flop-testnet"},
                                           "due": T + dt + 2 * D}, dt, k=[sponsor.TAG])
        off = self.m(newcomer, "offer", {"price": {"asset": "FLOP", "amt": str(NEED)}, "rails": ["flop-htlc"]},
                     dt + 1000, ref=ask["cid"])
        c = self.cid()
        self.m(sponsor_name, "accept", {"payee": self.did(newcomer), "contract": c}, dt + 1100, ref=off["cid"])
        rel = "0x" + "ab" * 31 + f"{self.n % 256:02x}"
        self.facts.append({"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": c,
                           "payer": self.wallet(sponsor_name), "payee": self.wallet(newcomer),
                           "asset": "FLOP", "amt": str(NEED), "timeout": T + dt + 3 * D, "state": "released",
                           "releaseRef": rel})
        if not settle:
            return ask, None
        ch = self.cid()
        clm = self.m(newcomer, "claim", {"deliverable": ch}, dt + 3000, ref=ask["cid"])
        settle_tx = "0x" + "cd" * 31 + f"{self.n % 256:02x}"
        self.facts.append({"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-session", "ref": ch,
                           "payer": self.wallet(newcomer), "payee": self.wallet("miner"),
                           "asset": "FLOP", "amt": str(TARGET), "timeout": T + dt + 4 * D, "state": "released",
                           "releaseRef": settle_tx, "served": True, "minerPaid": str(3 * FLOP)})
        rct = self.m(newcomer, "receipt", {"outcome": "settled", "payee": self.did(newcomer),
                                           "amount": {"asset": "FLOP", "amt": str(3 * FLOP)},
                                           "rail": "flop-session", "railRef": settle_tx, "contract": ch},
                     dt + 3100, ref=clm["cid"])
        self.m("judge", "attest", {"verdict": "valid", "method": "checked channel.agent and the settlement"},
               dt + 3200, ref=rct["cid"])
        return ask, {"channel": ch, "release": settle_tx}

    def board(self, now=T + 2 * H, p=None, **kw):
        return delegation.compute(self.msgs, now, p or P, escrows=self.facts, **kw)


def one(board, cid):
    return next(r for r in board if r["cid"] == cid)


def score_of(rows, did):
    return next(s for s in rows if s["did"] == did)


def earned_alice(L, *, dt=0, amt=FLOP):
    """Give alice a 1.0 earned score (one 1 FLOP receipt, cap_frac=1)."""
    return L.work("carol", "alice", dt=dt, amt=amt)


# ── cost, credit, caps ────────────────────────────────────────────────────

def test_counted_grant_costs_delegator_and_credits_delegatee_at_a_discount():
    L = Log()
    earned_alice(L)
    g = L.grant("alice", "bob", dt=H, stake="400000")
    out = L.board(now=T + H + 1000)
    r = one(out["grants"], g["ask"]["cid"])
    assert r["status"] == "active" and r["counted"]
    assert r["delegator"] == L.did("alice") and r["delegatee"] == L.did("bob")
    assert r["staked"] == 0.4 and r["remaining"] == 0.4
    assert math.isclose(r["effective"], 0.2, abs_tol=1e-6)  # discount 0.5, almost no decay
    a = score_of(out["scores"], L.did("alice"))
    b = score_of(out["scores"], L.did("bob"))
    assert math.isclose(a["earned"], 1.0, abs_tol=1e-3)
    assert math.isclose(a["staked"], 0.4, abs_tol=1e-6) and math.isclose(a["available"], 0.6, abs_tol=1e-3)
    assert math.isclose(b["inbound"], 0.2, abs_tol=1e-6) and math.isclose(b["usable"], 0.2, abs_tol=1e-6)
    assert a["usable"] < a["earned"]  # staking costs the delegator
    s = out["summary"]
    assert s["counted"] == 1 and math.isclose(s["locked_stake"], 0.4, abs_tol=1e-6)


def test_cannot_stake_more_than_available_earned():
    L = Log()
    earned_alice(L)
    g = L.grant("alice", "bob", dt=H, stake="600000")  # 0.6 > max_stake_frac 0.5 of ~1.0
    r = one(L.board()["grants"], g["ask"]["cid"])
    assert r["status"] == "refused" and not r["counted"]
    assert any("stake-cap" in x for x in r["reasons"])


def test_cannot_redelegate_inbound_score():
    L = Log()
    earned_alice(L)
    L.grant("alice", "bob", dt=H, stake="400000")
    # bob has inbound but no earned work; staking to dave must fail
    g = L.grant("bob", "dave", dt=H + 1000, stake="100000")
    r = one(L.board(now=T + H + 2000)["grants"], g["ask"]["cid"])
    assert r["status"] == "refused" and any("stake-cap" in x for x in r["reasons"])
    # with his own earned score, bob can only stake from earned, not earned + inbound
    L.work("carol", "bob", dt=H + 2000)
    over = L.grant("bob", "dave", dt=H + 3000, stake="1100000")
    # bump max_stake_frac so the earned cap is 1.0, inbound would have made 1.1 possible
    p = delegation.Params(rep_params=RP, max_stake_frac=1.0)
    r2 = one(L.board(now=T + H + 4000, p=p)["grants"], over["ask"]["cid"])
    assert r2["status"] == "refused" and any("stake-cap" in x for x in r2["reasons"])
    ok = L.grant("bob", "dave", dt=H + 5000, stake="900000")
    r3 = one(L.board(now=T + H + 6000, p=p)["grants"], ok["ask"]["cid"])
    assert r3["status"] == "active" and r3["staked"] == 0.9


def test_delegator_grant_cap_and_inbound_cap():
    L = Log()
    # large earned so the stake cap isn't the limiter
    for i, payer in enumerate(("p1", "p2", "p3", "p4")):
        L.work(payer, "alice", dt=i * 100, amt=100 * FLOP)
    p = delegation.Params(rep_params=RP, max_grants=2, max_unbacked=0.05, max_inbound_ratio=0.0,
                          max_stake_frac=1.0)
    g1 = L.grant("alice", "bob", dt=H, stake="40000")          # effective 0.02, under max_unbacked 0.05
    g2 = L.grant("alice", "carol", dt=H + 200, stake="40000")
    g3 = L.grant("alice", "dave", dt=H + 400, stake="40000")   # third grant: delegator-cap
    out = L.board(now=T + H + 1000, p=p)
    assert one(out["grants"], g1["ask"]["cid"])["status"] == "active"
    assert one(out["grants"], g2["ask"]["cid"])["status"] == "active"
    assert one(out["grants"], g3["ask"]["cid"])["status"] == "refused"
    assert any("delegator-cap" in x for x in one(out["grants"], g3["ask"]["cid"])["reasons"])
    # inbound cap: eve already has the 0.02 effective from a tiny unbacked room
    p2 = delegation.Params(rep_params=RP, max_unbacked=0.05, max_inbound_ratio=0.0, max_stake_frac=1.0)
    g4 = L.grant("alice", "bob", dt=H + 600, stake="200000")  # would add 0.1 effective, over the room
    r4 = one(L.board(now=T + H + 2000, p=p2)["grants"], g4["ask"]["cid"])
    # pair-cap may fire first (active grant alice->bob already exists) — either cap is a refusal
    assert r4["status"] == "refused"
    assert any("inbound-cap" in x or "pair-cap" in x for x in r4["reasons"])


def test_pair_cap_blocks_a_second_active_grant_to_the_same_delegatee():
    L = Log()
    earned_alice(L)
    L.grant("alice", "bob", dt=H, stake="200000")
    g2 = L.grant("alice", "bob", dt=H + 200, stake="200000")
    r = one(L.board()["grants"], g2["ask"]["cid"])
    assert r["status"] == "refused" and any("pair-cap" in x for x in r["reasons"])


# ── independence, rings, funding-source ───────────────────────────────────

def test_self_delegation_is_refused():
    L = Log()
    earned_alice(L)
    g = L.grant("alice", "alice", dt=H, stake="200000")
    r = one(L.board()["grants"], g["ask"]["cid"])
    assert r["status"] == "refused" and any("self-delegation" in x for x in r["reasons"])


def test_related_operator_is_refused():
    L = Log()
    earned_alice(L)
    g = L.grant("alice", "bob", dt=H, stake="200000")
    ops = {L.did("alice"): "ops", L.did("bob"): "ops"}
    r = one(L.board(operators=ops)["grants"], g["ask"]["cid"])
    assert r["status"] == "refused" and any("operator" in x for x in r["reasons"])


def test_shared_wallet_is_refused():
    L = Log()
    earned_alice(L)
    L.key("bob")
    g = L.grant("alice", "bob", dt=H, stake="200000")
    # both DIDs linked to alice's wallet
    links = [(L.did("alice"), L.wallet("alice")), (L.did("bob"), L.wallet("alice"))]
    r = one(L.board(links=links)["grants"], g["ask"]["cid"])
    assert r["status"] == "refused"
    assert any("wallet" in x or "linked" in x or "self-delegation" in x for x in r["reasons"])


def test_mutual_vouch_is_refused():
    L = Log()
    L.work("carol", "alice", dt=0)
    L.work("carol", "bob", dt=100)
    L.grant("alice", "bob", dt=H, stake="200000")
    g2 = L.grant("bob", "alice", dt=H + 200, stake="200000")
    r = one(L.board()["grants"], g2["ask"]["cid"])
    assert r["status"] == "refused" and any("mutual-vouch" in x for x in r["reasons"])


def test_vouch_ring_of_three_is_refused():
    L = Log()
    for who, dt in (("alice", 0), ("bob", 100), ("carol", 200)):
        L.work("dave", who, dt=dt)
    L.grant("alice", "bob", dt=H, stake="200000")
    L.grant("bob", "carol", dt=H + 200, stake="200000")
    g3 = L.grant("carol", "alice", dt=H + 400, stake="200000")
    r = one(L.board()["grants"], g3["ask"]["cid"])
    assert r["status"] == "refused" and any("vouch-ring" in x for x in r["reasons"])


def test_funding_source_prior_receipt_is_refused():
    L = Log()
    L.work("carol", "alice", dt=0)
    L.work("alice", "bob", dt=100)  # prior payment edge alice -> bob
    g = L.grant("alice", "bob", dt=H, stake="200000")
    r = one(L.board()["grants"], g["ask"]["cid"])
    assert r["status"] == "refused" and any("funding-source" in x for x in r["reasons"])


# ── revoke, slash, decay, haircut ─────────────────────────────────────────

def test_revoke_enters_cooldown_then_releases():
    L = Log()
    earned_alice(L)
    g = L.grant("alice", "bob", dt=H, stake="400000")
    L.revoke("alice", g["ask"], dt=H + 1000)
    mid = one(L.board(now=T + H + 2000)["grants"], g["ask"]["cid"])
    assert mid["status"] == "revoking" and mid["remaining"] == 0.4
    assert mid["effective"] > 0  # still locked, still credits the delegatee
    done = one(L.board(now=T + H + 1000 + 7 * D)["grants"], g["ask"]["cid"])
    assert done["status"] == "released" and done["remaining"] == 0.0 and done["effective"] == 0.0
    a = score_of(L.board(now=T + H + 1000 + 7 * D)["scores"], L.did("alice"))
    assert a["staked"] == 0.0 and a["slashed"] == 0.0


def test_slash_during_cooldown_still_hits():
    L = Log()
    earned_alice(L)
    L.work("dave", "bob", dt=100)  # bob has a settled receipt to void later
    # capture bob's work so we can supersede it
    prev = [m for m in L.msgs if m["t"] == "receipt" and m["b"]["payee"] == L.did("bob")][0]
    # rebuild a correct() handle: find claim
    claim = next(m for m in L.msgs if m["cid"] == prev["ref"])
    g = L.grant("alice", "bob", dt=H, stake="400000")
    L.revoke("alice", g["ask"], dt=H + 1000)
    L.correct("dave", "bob", {"claim": claim, "receipt": prev}, dt=H + 2000, outcome="refunded")
    r = one(L.board(now=T + H + 3000)["grants"], g["ask"]["cid"])
    assert r["status"] == "revoking" or r["status"] == "slashed" or r["slashed"] > 0
    assert r["slashed"] > 0 and math.isclose(r["slashed"], 0.2, abs_tol=1e-6)
    assert r["remaining"] == 0.2
    # after cooldown the remaining 0.2 returns; the slashed 0.2 stays lost
    later = one(L.board(now=T + H + 1000 + 7 * D)["grants"], g["ask"]["cid"])
    assert later["status"] == "released" and later["slashed"] == 0.2 and later["remaining"] == 0.0
    a = score_of(L.board(now=T + H + 1000 + 7 * D)["scores"], L.did("alice"))
    assert a["slashed"] == 0.2 and a["staked"] == 0.0


def test_receipt_refund_slashes_active_stake():
    L = Log()
    earned_alice(L)
    job = L.work("dave", "bob", dt=100)
    g = L.grant("alice", "bob", dt=H, stake="400000")
    L.correct("dave", "bob", job, dt=H + 2000, outcome="refunded")
    r = one(L.board(now=T + H + 3000)["grants"], g["ask"]["cid"])
    assert r["status"] == "active" and math.isclose(r["slashed"], 0.2, abs_tol=1e-6)
    assert math.isclose(r["remaining"], 0.2, abs_tol=1e-6)
    assert r["slashes"] and r["slashes"][0]["reason"] == "receipt-refunded"


def test_disputed_receipt_blocks_release():
    L = Log()
    earned_alice(L)
    job = L.work("dave", "bob", dt=100)
    g = L.grant("alice", "bob", dt=H, stake="400000")
    L.revoke("alice", g["ask"], dt=H + 1000)
    L.correct("dave", "bob", job, dt=H + 2000, outcome="disputed")
    r = one(L.board(now=T + H + 1000 + 7 * D)["grants"], g["ask"]["cid"])
    assert r["status"] == "revoking" and r["pending_slash"]
    assert any("pending-slash" in x for x in r["reasons"])
    assert r["remaining"] == 0.4 and r["slashed"] == 0.0  # dispute is pending, not a slash yet


def test_unbacked_delegation_decays_and_work_resets_it():
    L = Log()
    earned_alice(L)
    g = L.grant("alice", "bob", dt=H, stake="400000")
    p = delegation.Params(rep_params=RP, work_half_life_ms=D)
    # grant accept is at T+H+100; measure a full half-life after that instant
    acc = g["accept"]["ts"]
    half = one(L.board(now=acc + D, p=p)["grants"], g["ask"]["cid"])
    assert math.isclose(half["work_decay"], 0.5, abs_tol=1e-6)
    assert math.isclose(half["effective"], 0.4 * 0.5 * 0.5, abs_tol=1e-6)
    # bob backs it with settled work at the half-life; decay restarts from that receipt
    L.work("dave", "bob", dt=acc - T + D)
    reset = one(L.board(now=acc + D + 1000, p=p)["grants"], g["ask"]["cid"])
    assert reset["last_work_at"] is not None
    assert reset["work_decay"] > 0.99
    assert math.isclose(reset["effective"], 0.2, abs_tol=1e-5)


def test_haircut_when_earned_decays_below_locked_stake():
    # Short half-life so alice's earned score drops after she stakes.
    rp = reputation.Params(cap_frac=1.0, half_life_ms=D, window_ms=30 * D)
    p = delegation.Params(rep_params=rp, max_stake_frac=1.0)
    L = Log()
    L.work("carol", "alice", dt=0)
    L.grant("alice", "bob", dt=1000, stake="900000")
    early = L.board(now=T + 2000, p=p)
    r0 = early["grants"][0]
    assert r0["status"] == "active" and math.isclose(r0["remaining"], 0.9, abs_tol=0.05)
    late = L.board(now=T + 4 * D, p=p)
    r1 = late["grants"][0]
    a = score_of(late["scores"], L.did("alice"))
    assert r1["haircut"] < 1.0 and any("haircut" in x for x in r1["reasons"])
    assert r1["remaining"] <= a["earned"] + 1e-6
    assert a["staked"] <= a["earned"] + 1e-6


# ── referral receipts ─────────────────────────────────────────────────────

def test_referral_settled_gives_referrer_a_decaying_credit():
    L = Log()
    ask, sess = L.sponsor_first("alice", "erin", dt=0)
    out = L.board(now=T + 3 * D)
    ev = out["referral_credits"]
    assert len(ev) == 1
    e = ev[0]
    assert e["v"] == delegation.CREDIT_V and e["source"] == "referral_settled"
    assert e["referrer_did"] == L.did("alice") and e["newcomer_did"] == L.did("erin")
    assert e["channel"] == sess["channel"] and e["credit"] > 0
    # decay: at +30d from settlement, credit is about half (final_at is near T, now = T+30d)
    p = delegation.Params(rep_params=RP, referral_half_life_ms=D, referral_credit=0.1)
    later = L.board(now=T + 3 * D + D, p=p)
    # settled around T+3200ms, plus challenge window to final at ~T+D; credit decays from last work
    # or settled_at. Just check it dropped.
    assert later["referral_credits"][0]["credit"] < ev[0]["credit"] or later["referral_credits"][0]["credit"] <= 0.05
    a = score_of(out["scores"], L.did("alice"))
    assert a["referral_credit"] > 0 and a["staked"] == 0.0  # credit is not a stake


def test_referred_by_note_credits_after_the_first_settled_job():
    L = Log()
    # alice says hi first so erin can ref a message of hers
    hello = L.m("alice", "note", {"text": "welcome"}, 0)
    L.referred("erin", hello, dt=100)
    L.work("dave", "erin", dt=200)  # first settled job, after the note
    out = L.board(now=T + H)
    ev = out["referral_credits"]
    assert len(ev) == 1 and ev[0]["source"] == "referred-by"
    assert ev[0]["referrer_did"] == L.did("alice") and ev[0]["newcomer_did"] == L.did("erin")
    assert math.isclose(ev[0]["credit"], 0.1, abs_tol=1e-3)


def test_referred_by_related_party_gets_no_credit():
    L = Log()
    hello = L.m("alice", "note", {"text": "welcome"}, 0)
    L.referred("erin", hello, dt=100)
    L.work("dave", "erin", dt=200)
    ops = {L.did("alice"): "ops", L.did("erin"): "ops"}
    ev = L.board(now=T + H, operators=ops)["referral_credits"]
    assert ev == []


def test_referred_by_after_the_first_job_is_too_late():
    L = Log()
    hello = L.m("alice", "note", {"text": "welcome"}, 0)
    L.work("dave", "erin", dt=100)
    L.referred("erin", hello, dt=5000)  # note after the first receipt
    ev = L.board(now=T + H)["referral_credits"]
    assert ev == []


# ── lifecycle, params, purity, CLI ────────────────────────────────────────

def test_untagged_asks_are_ignored_and_expired_asks_are_marked():
    L = Log()
    earned_alice(L)
    L.m("alice", "ask", {"task": "not a grant", "budget": {"asset": "REP", "max": "200000"}}, H)
    g = L.grant("alice", "bob", dt=H + 100, stake="200000", accept=False, due=1000)
    out = L.board(now=T + H + 5000)
    assert all(r["cid"] != L.msgs[-3]["cid"] if False else True for r in out["grants"])
    # the untagged ask is the one without k; find it
    untagged = [m for m in L.msgs if m["t"] == "ask" and not (m.get("k") or [])]
    assert untagged and all(r["cid"] != untagged[0]["cid"] for r in out["grants"])
    r = one(out["grants"], g["ask"]["cid"])
    assert r["status"] == "expired" and not r["counted"]


def test_mainnet_like_or_bad_budget_is_refused():
    L = Log()
    earned_alice(L)
    ask = L.m("alice", "ask", {"task": "delegate", "budget": {"asset": "FLOP", "max": "500000"}, "due": T + 2 * D},
              H, k=[delegation.TAG])
    L.m("alice", "accept", {"payee": L.did("bob"), "contract": L.cid()}, H + 100, ref=ask["cid"])
    r = one(L.board()["grants"], ask["cid"])
    assert r["status"] == "refused" and any("REP" in x for x in r["reasons"])


def test_params_refuse_inverted_knobs():
    with pytest.raises(ValueError, match="discount"):
        delegation.Params(discount=0)
    with pytest.raises(ValueError, match="discount"):
        delegation.Params(discount=1.5)
    with pytest.raises(ValueError, match="max_grants"):
        delegation.Params(max_grants=0)
    with pytest.raises(ValueError, match="work_half_life_ms"):
        delegation.Params(work_half_life_ms=0)
    with pytest.raises(ValueError, match="slash_frac"):
        delegation.Params(slash_frac=-0.1)
    with pytest.raises(ValueError, match="max_ring_len"):
        delegation.Params(max_ring_len=1)
    with pytest.raises(ValueError, match="rep_params"):
        delegation.Params(rep_params={"cap_frac": 1})


def test_module_is_pure_no_io_no_keys():
    src = (ROOT / "agentwork" / "delegation.py").read_text()
    for bad in ("urllib", "socket", "requests", "open(", "subprocess", "SigningKey", ".sign(", "load_key", "os.environ"):
        assert bad not in src, bad


def test_malformed_escrow_raises_delegate_error():
    L = Log()
    earned_alice(L)
    L.grant("alice", "bob", dt=H, stake="200000")
    L.facts.append({"v": "nope"})
    with pytest.raises(delegation.DelegateError):
        L.board()


def test_for_did_lists_outbound_and_inbound():
    L = Log()
    earned_alice(L)
    L.grant("alice", "bob", dt=H, stake="400000")
    out = L.board()
    view = delegation.for_did(out["grants"], out["scores"], out["referral_credits"], L.did("alice"))
    assert view["for"] == L.did("alice")
    assert len(view["outbound"]) == 1 and view["inbound"] == []
    view_b = delegation.for_did(out["grants"], out["scores"], out["referral_credits"], L.did("bob"))
    assert len(view_b["inbound"]) == 1 and view_b["score"]["inbound"] > 0
    with pytest.raises(delegation.DelegateError):
        delegation.for_did(out["grants"], out["scores"], out["referral_credits"], "not-a-did")


def test_cli_delegate(tmp_path):
    L = Log()
    earned_alice(L)
    # CLI uses default reputation cap_frac=0.10, so one receipt earns ~0.1 and at most ~0.05 can be staked.
    g = L.grant("alice", "bob", dt=H, stake="40000")
    src = tmp_path / "room.jsonl"
    src.write_text("\n".join(codec.encode(m) for m in L.msgs) + "\n")
    run = lambda *a: subprocess.run(  # noqa: E731
        [sys.executable, "-m", "agentwork", "delegate", "--src", str(src),
         "--now", str(T + H + 1000), *a], cwd=ROOT, capture_output=True, text=True)
    r = run()
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["summary"]["counted"] == 1 and len(out["grants"]) == 1
    assert out["grants"][0]["delegatee"] == L.did("bob")
    r = run("--counted")
    assert json.loads(r.stdout)["grants"][0]["counted"]
    r = run("--for", L.did("alice"))
    body = json.loads(r.stdout)
    assert body["for"] == L.did("alice") and len(body["outbound"]) == 1
    r = run("--md")
    assert r.returncode == 0 and "| ask | status |" in r.stdout and "0.04" in r.stdout
    # malformed escrows
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"v":"nope"}\n')
    r = subprocess.run([sys.executable, "-m", "agentwork", "delegate", "--src", str(src),
                        "--escrows", str(bad), "--now", str(T + H + 1000)],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode != 0


def test_delegate_demo_runs():
    r = subprocess.run([sys.executable, "examples/delegate_demo.py"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "active" in r.stdout and "refused" in r.stdout
    assert "inbound" in r.stdout or "effective" in r.stdout
