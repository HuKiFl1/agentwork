"""Sponsored first sessions (docs/SPONSORED_SESSIONS.md): referral top-up, honest voucher attribution."""
import json
import subprocess
import sys

import pytest

from conftest import ROOT
from agentwork import codec, keeper, keylink, sponsor
from agentwork.didkey import SigningKey

T = 1794900000000
H = 3_600_000
D = 86_400_000
FLOP = 10**18
TARGET = 35 * 10**17          # 3.5 FLOP
OWN = FLOP                    # 1 FLOP
NEED = TARGET - OWN           # 2.5 FLOP
ROOM = "core/builders"
TAG = sponsor.TAG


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

    def ask(self, who="alice", *, dt=0, top=NEED, net="flop-testnet", due=2 * D):
        body = {"task": f"sponsor a first session ({who})",
                "budget": {"asset": "FLOP", "max": str(top), "net": net}, "due": T + dt + due}
        return self.m(who, "ask", body, dt, k=[TAG])

    def take(self, newcomer, sponsor, ask, *, dt, top=NEED, escrow="released", payer=None, payee=None,
             contract=None, rails=None, price=None):
        c = contract or self.cid()
        off = self.m(newcomer, "offer", {"price": {"asset": "FLOP", "amt": str(price if price is not None else top)},
                                         "rails": rails if rails is not None else ["flop-htlc"]},
                     dt, ref=ask["cid"])
        acc = self.m(sponsor, "accept", {"payee": payee or self.did(newcomer), "contract": c},
                     dt + 100, ref=off["cid"])
        out = {"offer": off, "accept": acc, "contract": c}
        if escrow is None:
            return out
        rel = "0x" + "ab" * 31 + f"{self.n % 256:02x}"
        f = {"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": c,
             "payer": payer or self.wallet(sponsor), "payee": self.wallet(newcomer),
             "asset": "FLOP", "amt": str(top), "timeout": T + dt + 3 * D, "state": escrow}
        if escrow == "released":
            f["releaseRef"] = rel
        self.facts.append(f)
        out["release"] = rel if escrow == "released" else None
        out["fact"] = f
        return out

    def session(self, newcomer, ask, *, dt, state="released", served=True, payer=None, miner="miner",
                amt=TARGET, miner_paid=None, channel=None, receipt=True, attester="judge",
                receipt_outcome="settled"):
        self.key(miner)
        ch = channel or self.cid()
        clm = self.m(newcomer, "claim", {"deliverable": ch}, dt, ref=ask["cid"])
        rel = "0x" + "cd" * 31 + f"{self.n % 256:02x}"
        f = {"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-session", "ref": ch,
             "payer": payer or self.wallet(newcomer), "payee": self.wallet(miner),
             "asset": "FLOP", "amt": str(amt), "timeout": T + dt + D, "state": state, "served": served}
        if miner_paid is not None:
            f["minerPaid"] = str(miner_paid)
        elif state == "released" and served:
            f["minerPaid"] = str(3 * FLOP)
        if state == "released":
            f["releaseRef"] = rel
        self.facts.append(f)
        out = {"claim": clm, "channel": ch, "release": rel if state == "released" else None, "fact": f}
        if receipt and state == "released":
            rct = self.m(newcomer, "receipt", {"outcome": receipt_outcome, "payee": self.did(newcomer),
                                               "amount": {"asset": "FLOP", "amt": f.get("minerPaid", str(amt))},
                                               "rail": "flop-session", "railRef": rel, "contract": ch},
                         dt + 100, ref=clm["cid"])
            out["receipt"] = rct
            if attester and receipt_outcome == "settled":
                self.m(attester, "attest", {"verdict": "valid", "method": "checked channel.agent and the settlement"},
                       dt + 200, ref=rct["cid"])
        return out

    def board(self, now=T + 2 * D, p=None, **kw):
        return sponsor.sponsorships(self.msgs, self.facts, now, p, **kw)


def one(board, cid):
    return next(r for r in board if r["cid"] == cid)


def funded(L, sponsor="alice", newcomer="bob", *, dt=0, settle=True, top=NEED, amt=TARGET, **skw):
    L.key("miner")
    L.key("judge")
    ask = L.ask(sponsor, dt=dt, top=top)
    L.take(newcomer, sponsor, ask, dt=dt + 1000, top=top)
    sess = L.session(newcomer, ask, dt=dt + 3000, amt=amt, **skw) if settle else None
    return ask, sess


# ── attribution and referral credit ───────────────────────────────────────

def test_counted_sponsorship_credits_sponsor_and_attributes_voucher_to_newcomer():
    L = Log()
    ask, sess = funded(L)
    b = L.board()
    r = one(b, ask["cid"])
    assert r["status"] == "final" and r["counted"] and r["referral_settled"]
    assert r["voucher_account"] == L.acct("bob")
    assert r["voucher_attributed_to_sponsor"] is False
    assert "channel.agent" in r["attribution_note"]
    ev = sponsor.referral_events(b)
    assert len(ev) == 1
    e = ev[0]
    assert e["v"] == sponsor.REFERRAL_V and e["referral_settled"] is True
    assert e["sponsor"] == L.acct("alice") and e["newcomer"] == L.acct("bob")
    assert e["sponsor_did"] == L.did("alice") and e["newcomer_did"] == L.did("bob")
    assert e["channel"] == sess["channel"] and e["settleTx"] == sess["release"]
    assert e["net"] == "flop-testnet" and e["ask"] == ask["cid"] and e["final_at"]
    s = sponsor.summary(b)
    assert s["counted"] == 1 and s["referrals_settled"] == 1
    assert s["referrals_settled_by_sponsor"] == {L.acct("alice"): 1}
    assert s["voucher_accounts"] == [L.acct("bob")]


def test_transferred_flop_without_a_session_earns_no_voucher_and_no_credit():
    L = Log()
    ask, _ = funded(L, settle=False)
    r = one(L.board(now=T + H), ask["cid"])
    assert r["status"] == "topped-up" and not r["counted"] and not r["referral_settled"]
    assert r["voucher_account"] is None
    assert sponsor.referral_events([r]) == []


def test_session_opened_by_the_sponsor_is_not_the_newcomer_voucher():
    L = Log()
    ask, _ = funded(L, settle=False)
    L.session("bob", ask, dt=20_000, payer=L.wallet("alice"))
    r = one(L.board(), ask["cid"])
    assert not r["counted"] and not r["referral_settled"] and r["voucher_account"] is None
    assert any("attribution" in x for x in r["reasons"])


# ── lifecycle ─────────────────────────────────────────────────────────────

def test_challenge_window_keeps_it_released_until_it_passes():
    L = Log()
    ask, _ = funded(L)
    early = one(L.board(now=T + H), ask["cid"])
    assert early["status"] == "released" and not early["counted"] and early["voucher_account"] == L.acct("bob")
    later = one(L.board(now=T + 20_000 + D), ask["cid"])
    assert later["status"] == "final" and later["counted"] and later["referral_settled"]


def test_no_attestation_never_final():
    L = Log()
    ask, _ = funded(L, attester=None)
    r = one(L.board(), ask["cid"])
    assert r["status"] == "released" and not r["counted"] and not r["referral_settled"]
    assert any("attestation" in x for x in r["reasons"])


def test_open_offered_locked_and_expired():
    L = Log()
    ask = L.ask(due=H)
    assert one(L.board(now=T + 500), ask["cid"])["status"] == "open"
    L.m("bob", "offer", {"price": {"asset": "FLOP", "amt": str(NEED)}, "rails": ["flop-htlc"]}, 1000, ref=ask["cid"])
    assert one(L.board(now=T + 1500), ask["cid"])["status"] == "offered"
    ask2 = L.ask(who="carol", dt=H, due=H)
    L.take("dave", "carol", ask2, dt=H + 1000, escrow="locked")
    mid = one(L.board(now=T + H + 2000), ask2["cid"])
    assert mid["status"] == "locked"
    assert one(L.board(now=T + 3 * H), ask["cid"])["status"] == "expired"


def test_untagged_asks_are_not_sponsorships():
    L = Log()
    L.m("alice", "ask", {"task": "t", "budget": {"asset": "FLOP", "max": str(NEED), "net": "flop-testnet"}}, 0)
    assert L.board() == []


def test_mainnet_ask_is_refused():
    L = Log()
    ask = L.ask(net="flop-mainnet")
    v = one(L.board(), ask["cid"])
    assert v["status"] == "refused" and any("not-testnet" in x for x in v["reasons"])


def test_top_up_below_default_floor_is_refused():
    L = Log()
    ask = L.ask(top=FLOP)  # implied target 2 FLOP, below the 3.5 floor
    v = one(L.board(), ask["cid"])
    assert v["status"] == "refused" and any("target-escrow" in x for x in v["reasons"])


# ── independence, newness, cap, funding-source ────────────────────────────

def test_related_newcomer_is_refused():
    L = Log()
    ask = L.ask()
    L.take("bob", "alice", ask, dt=1000, escrow=None)
    b = L.board(now=T + 2000, operators={L.did("alice"): "ops", L.did("bob"): "ops"})
    r = one(b, ask["cid"])
    assert not r["counted"] and not r["referral_settled"]
    assert r["status"] == "refused" or any("operator" in x or "related" in x for x in r["reasons"])
    # A related offer must not become a counted newcomer.
    assert r["newcomer"] is None or r["status"] == "refused"


def test_shared_wallet_is_refused():
    L = Log()
    ask = L.ask()
    L.take("bob", "alice", ask, dt=1000, escrow=None)
    r = one(L.board(now=T + 2000, links=[(L.did("bob"), L.wallet("alice"))]), ask["cid"])
    assert not r["counted"] and not r["referral_settled"]
    assert r["status"] == "refused" or any("wallet" in x or "related" in x or "multi-wallet" in x for x in r["reasons"])
    assert r["newcomer"] is None or r["status"] == "refused"


def test_sponsor_cannot_take_their_own_offer():
    L = Log()
    ask = L.ask()
    L.take("alice", "alice", ask, dt=1000, escrow=None)
    r = one(L.board(now=T + 2000), ask["cid"])
    assert r["status"] in ("offered", "expired") or not r["counted"]
    assert r["newcomer"] is None or r["status"] == "offered"


def test_miner_that_is_the_sponsor_wallet_does_not_count():
    L = Log()
    ask, _ = funded(L, settle=False)
    L.session("bob", ask, dt=20_000, miner="alice")
    r = one(L.board(), ask["cid"])
    assert not r["counted"] and not r["referral_settled"]
    assert any("independent-demand" in x for x in r["reasons"])


def test_newcomer_with_a_prior_session_earns_no_referral_credit():
    L = Log()
    # An earlier unrelated channel opened by bob, passed in as a fact.
    prior = "0x" + "99" * 32
    L.key("miner")
    L.facts.append({"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-session", "ref": prior,
                    "payer": L.wallet("bob"), "payee": L.wallet("miner"), "asset": "FLOP",
                    "amt": str(TARGET), "timeout": T + D, "state": "released", "served": True,
                    "releaseRef": "0x" + "ee" * 32, "minerPaid": str(FLOP)})
    ask, _ = funded(L)
    r = one(L.board(), ask["cid"])
    assert r["status"] == "final"
    assert r["voucher_account"] == L.acct("bob")  # the session itself settled honestly
    assert not r["counted"] and not r["referral_settled"]
    assert any("newcomer-not-new" in x for x in r["reasons"])
    assert sponsor.referral_events([r]) == []


def test_daily_cap_blocks_referral_credit_on_the_fourth():
    L = Log()
    asks = []
    for i, who in enumerate(("bob", "carol", "dave")):
        asks.append(funded(L, newcomer=who, dt=i * H)[0])
    # Fourth inside 24h: erin. Session can settle; no referral credit.
    fourth, _ = funded(L, newcomer="erin", dt=3 * H)
    b = L.board(now=T + 3 * H + 20_000 + D)
    assert all(one(b, a["cid"])["referral_settled"] for a in asks)
    r = one(b, fourth["cid"])
    assert r["status"] == "final" and r["voucher_account"] == L.acct("erin")
    assert not r["referral_settled"] and any(x.startswith("cap:") for x in r["reasons"])
    assert sponsor.summary(b)["referrals_settled"] == 3


def test_funding_source_prior_htlc_earns_no_credit():
    L = Log()
    # A prior HTLC already moved FLOP from alice to bob.
    prior = "0x" + "77" * 32
    L.facts.append({"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": prior,
                    "payer": L.wallet("alice"), "payee": L.wallet("bob"), "asset": "FLOP",
                    "amt": str(FLOP), "timeout": T + D, "state": "released", "releaseRef": "0x" + "88" * 32})
    ask, _ = funded(L)
    r = one(L.board(), ask["cid"])
    assert r["status"] == "final"
    assert not r["referral_settled"] and any("funding-source" in x for x in r["reasons"])


def test_wash_loop_payback_sponsorship_earns_no_credit():
    L = Log()
    first, _ = funded(L, sponsor="alice", newcomer="bob", dt=0)
    # After bob's session is final, bob sponsors alice (who is not new? alice may have no prior session).
    # alice is not "new" only if she opened a session; she didn't. Credit is denied on wash-loop.
    second, _ = funded(L, sponsor="bob", newcomer="alice", dt=3 * D)
    b = L.board(now=T + 3 * D + 20_000 + D)
    assert one(b, first["cid"])["referral_settled"]
    r = one(b, second["cid"])
    assert r["status"] == "final" and not r["referral_settled"]
    assert any("wash-loop" in x or "funding-source" in x for x in r["reasons"])


# ── failed sessions, own stake, refund-back ───────────────────────────────

def test_refunded_session_earns_no_credit():
    L = Log()
    ask, _ = funded(L, settle=False)
    L.session("bob", ask, dt=20_000, state="refunded", served=False, receipt=False)
    r = one(L.board(), ask["cid"])
    assert r["status"] == "session-refunded" and not r["counted"] and not r["referral_settled"]
    assert r["voucher_account"] is None
    assert any("did not settle" in x or "not served" in x for x in r["reasons"])


def test_abscond_after_top_up_with_no_session():
    L = Log()
    ask, _ = funded(L, settle=False)
    r = one(L.board(now=T + 3 * D), ask["cid"])
    assert r["status"] == "absconded" and not r["counted"] and not r["referral_settled"]
    assert any("session-overdue" in x for x in r["reasons"])


def test_own_stake_missing_from_the_session_is_not_counted():
    L = Log()
    # Sponsor tops up 2.5; session escrow is only 2.5, so bob put in none of his own 1 FLOP.
    ask, _ = funded(L, settle=False)
    L.session("bob", ask, dt=20_000, amt=NEED, miner_paid=FLOP)
    r = one(L.board(), ask["cid"])
    assert not r["counted"] and not r["referral_settled"]
    assert any("own-stake" in x or "below the implied target" in x for x in r["reasons"])


def test_larger_top_up_reaches_an_8_5_flop_target():
    L = Log()
    top = 75 * 10**17   # 7.5 FLOP
    target = 85 * 10**17
    ask, _ = funded(L, top=top, amt=target)
    r = one(L.board(), ask["cid"])
    assert r["status"] == "final" and r["counted"] and r["referral_settled"]
    assert r["target_escrow"] == str(target)


def test_refund_back_is_tracked_and_does_not_remove_credit():
    L = Log()
    ask, _ = funded(L)
    # After settlement, bob returns the 2.5 FLOP top-up to alice.
    c = L.cid()
    off = L.m("bob", "offer", {"price": {"asset": "FLOP", "amt": str(NEED)}, "rails": ["flop-htlc"]},
              3 * D, ref=ask["cid"])
    L.m("alice", "accept", {"payee": L.did("alice"), "contract": c}, 3 * D + 50, ref=off["cid"])
    L.facts.append({"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": c,
                    "payer": L.wallet("bob"), "payee": L.wallet("alice"), "asset": "FLOP",
                    "amt": str(NEED), "timeout": T + 4 * D, "state": "released",
                    "releaseRef": "0x" + "ef" * 32})
    r = one(L.board(now=T + 3 * D + D + H), ask["cid"])
    assert r["referral_settled"] and r["refund_back_complete"] and r["refund_back"] == str(NEED)
    assert sponsor.summary([r])["refunds_back"] == 1
    ev = sponsor.referral_events([r])
    assert len(ev) == 1 and ev[0]["sponsor"] == L.acct("alice")


# ── params, purity, CLI ───────────────────────────────────────────────────

def test_params_refuse_mainnet_and_inverted_knobs():
    with pytest.raises(ValueError, match="test nets"):
        sponsor.Params(nets=("flop-mainnet",))
    with pytest.raises(ValueError, match="exceed"):
        sponsor.Params(target_escrow=str(FLOP), own_stake_min=str(FLOP))
    with pytest.raises(ValueError, match="sponsor_cap_per_day"):
        sponsor.Params(sponsor_cap_per_day=0)
    with pytest.raises(ValueError, match="challenge_ms"):
        sponsor.Params(challenge_ms=-1)
    with pytest.raises(ValueError, match="own_stake_min"):
        sponsor.Params(own_stake_min="08")


def test_module_is_pure_no_io_no_keys():
    src = (ROOT / "agentwork" / "sponsor.py").read_text()
    for bad in ("urllib", "socket", "requests", "open(", "subprocess", "SigningKey", ".sign(", "load_key", "os.environ"):
        assert bad not in src, bad


def test_malformed_escrow_raises_sponsor_error():
    L = Log()
    L.ask()
    with pytest.raises(sponsor.SponsorError):
        sponsor.sponsorships(L.msgs, [{"v": "nope"}], T + H)


def test_for_did_lists_open_offers():
    L = Log()
    ask = L.ask()
    rows = {r["cid"]: r for r in sponsor.for_did(L.board(now=T + 1000), L.did("bob"), L.msgs, T + 1000)}
    assert rows[ask["cid"]]["ok"]
    own = {r["cid"]: r for r in sponsor.for_did(L.board(now=T + 1000), L.did("alice"), L.msgs, T + 1000)}
    assert not own[ask["cid"]]["ok"] and "own offer" in own[ask["cid"]]["why_not"]


def test_cli_sponsor(tmp_path):
    L = Log()
    ask, sess = funded(L)
    src = tmp_path / "room.jsonl"
    src.write_text("\n".join(codec.encode(m) for m in L.msgs) + "\n")
    esc = tmp_path / "escrows.jsonl"
    esc.write_text("\n".join(json.dumps(f) for f in L.facts) + "\n")
    run = lambda *a: subprocess.run(  # noqa: E731
        [sys.executable, "-m", "agentwork", "sponsor", "--src", str(src), "--escrows", str(esc),
         "--now", str(T + 3 * D), *a], cwd=ROOT, capture_output=True, text=True)
    r = run()
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["summary"]["referrals_settled"] == 1 and len(out["referral_events"]) == 1
    assert out["referral_events"][0]["v"] == sponsor.REFERRAL_V
    assert out["referral_events"][0]["newcomer"] == L.acct("bob")
    assert out["sponsorships"][0]["voucher_account"] == L.acct("bob")
    r = run("--counted")
    assert json.loads(r.stdout)["sponsorships"][0]["counted"]
    r = run("--for", L.did("carol"))
    assert r.returncode == 0 and json.loads(r.stdout)["for"] == L.did("carol")
    # the first ask is already accepted, so fillable is empty
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"v":"nope"}\n')
    r = subprocess.run([sys.executable, "-m", "agentwork", "sponsor", "--src", str(src), "--escrows", str(bad)],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 2 and "Traceback" not in r.stderr and "--escrows" in r.stderr
    r = run("--md")
    assert r.returncode == 0 and r.stdout.startswith("| ")


def test_sponsor_demo_runs():
    r = subprocess.run([sys.executable, "examples/sponsor_demo.py"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "referral_settled" in r.stdout or "referrals_settled" in r.stdout
    assert "channel.agent" in r.stdout
    assert "final" in r.stdout
