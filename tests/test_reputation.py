import math

import pytest

from agentwork import codec, reputation
from agentwork.didkey import SigningKey

NOW = 1795000000000
DAY = reputation.DAY_MS
F = 10**18
R = "core/jobs"


class World:
    def __init__(self):
        self.msgs = []
        self.t = NOW - 10 * DAY

    def tick(self):
        self.t += 1000
        return self.t

    def job(self, payer, payee, amt=F, attesters=(), verdicts=None, outcome="settled", rail_ref="tx-1", asset="FLOP",
            link_claim=True, ts=None, price=None):
        # full agb1 chain: ask -> offer (payee, price) -> accept (payer names payee) -> claim -> receipt
        price = price or {"asset": asset, "amt": str(amt)}
        ask = codec.build(payer, "ask", R, {"task": "t", "budget": {"asset": asset, "max": str(amt)}}, ts=ts or self.tick())
        offer = codec.build(payee, "offer", R, {"price": price}, ref=ask["cid"], ts=ts or self.tick())
        accept = codec.build(payer, "accept", R, {"payee": payee.did}, ref=offer["cid"], ts=ts or self.tick())
        claim = codec.build(payee, "claim", R, {"deliverable": "d"}, ref=accept["cid"], ts=ts or self.tick())
        ref = claim["cid"] if link_claim else ask["cid"]
        rc = codec.build(payer, "receipt", R, {"outcome": outcome, "payee": payee.did, "amount": {"asset": asset, "amt": str(amt)},
                                                "rail": "flop-htlc", "railRef": rail_ref}, ref=ref, ts=ts or self.tick())
        self.msgs += [ask, offer, accept, claim, rc]
        for i, a in enumerate(attesters):
            v = (verdicts or ["valid"] * len(attesters))[i]
            self.msgs.append(codec.build(a, "attest", R, {"verdict": v, "method": "rerun"}, ref=rc["cid"], ts=ts or self.tick()))
        return rc

    def scores(self, **p):
        return reputation.compute(self.msgs, NOW, reputation.Params(**p))


def score(reps, k):
    return reps.get(k.did, reputation.Rep(k.did)).score


def test_needs_attestation(keys):
    w = World(); w.job(keys["a"], keys["b"])
    assert score(w.scores(), keys["b"]) == 0


def test_attestation_from_party_does_not_count(keys):
    w = World(); w.job(keys["a"], keys["b"], attesters=[keys["a"], keys["b"]])
    assert score(w.scores(), keys["b"]) == 0


def test_independent_attestation_counts(keys):
    w = World(); w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    s = score(w.scores(), keys["b"])
    assert s > 0 and score(w.scores(), keys["a"]) == 0  # payer earns nothing from paying


def test_invalid_attest_cancels(keys):
    w = World(); w.job(keys["a"], keys["b"], attesters=[keys["c"], keys["d"]], verdicts=["valid", "invalid"])
    assert score(w.scores(), keys["b"]) == 0


def test_unsettled_unknown_asset_self_and_no_ref(keys):
    w = World()
    w.job(keys["a"], keys["b"], attesters=[keys["c"]], outcome="refunded")
    w.job(keys["a"], keys["b"], attesters=[keys["c"]], asset="USDC")
    w.job(keys["a"], keys["a"], attesters=[keys["c"]])
    w.job(keys["a"], keys["b"], attesters=[keys["c"]], rail_ref=" ")
    w.job(keys["a"], keys["b"], attesters=[keys["c"]], link_claim=False)
    assert score(w.scores(), keys["b"]) == 0 and score(w.scores(), keys["a"]) == 0


def test_verified_settlements_filter(keys):
    w = World(); w.job(keys["a"], keys["b"], attesters=[keys["c"]], rail_ref="tx-9")
    assert score(w.scores(verified_settlements=frozenset()), keys["b"]) == 0
    assert score(w.scores(verified_settlements=frozenset({("flop-htlc", "tx-9")})), keys["b"]) > 0


def test_sqrt_value(keys):
    w1 = World(); w1.job(keys["a"], keys["b"], amt=F, attesters=[keys["c"]], ts=NOW - 1)
    w2 = World(); w2.job(keys["a"], keys["b"], amt=100 * F, attesters=[keys["c"]], ts=NOW - 1)
    assert math.isclose(score(w2.scores(), keys["b"]) / score(w1.scores(), keys["b"]), 10.0, rel_tol=1e-9)


def test_sybil_dids_without_receipts_are_zero():
    sybils = [SigningKey.generate() for _ in range(200)]
    msgs = [codec.build(s, "note", R, {"text": "gm"}) for s in sybils]
    msgs += [codec.build(s, "review", R, {"score": 5}, ref="0x" + "11" * 32) for s in sybils]
    reps = reputation.compute(msgs, NOW)
    assert all(r.score == 0 for r in reps.values())


def test_wash_pair_loses_to_honest_diverse_worker(keys):
    # wash: A and B trade 30 jobs back and forth, attested by their own sybil C
    w = World()
    for i in range(30):
        w.job(keys["a"], keys["b"], attesters=[keys["c"]], rail_ref=f"w{i}")
    wash = score(w.scores(), keys["b"])
    # honest: worker H does 10 jobs for 10 distinct payers, same per-job value
    h = World()
    payers = [SigningKey.generate() for _ in range(10)]
    for i, p in enumerate(payers):
        h.job(p, keys["h"], attesters=[keys["c"]], rail_ref=f"h{i}")
    honest = score(h.scores(), keys["h"])
    assert honest > 5 * wash
    # pair decay + 10% cap bound the wash score: <= 0.1 * sum(sqrt(1)/k) / 30
    assert wash <= 0.1 * sum(1 / k for k in range(1, 31)) / 30 + 1e-9


def test_trusted_attesters_excludes_sybil_attester(keys):
    w = World(); w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    assert score(w.scores(trusted_attesters=frozenset({keys["d"].did})), keys["b"]) == 0
    assert score(w.scores(trusted_attesters=frozenset({keys["c"].did})), keys["b"]) > 0


def test_min_attester_score_two_pass(keys):
    w = World()
    w.job(keys["a"], keys["b"], attesters=[keys["c"]])    # b has a score after pass 1
    w.job(keys["d"], keys["e"], attesters=[keys["b"]])    # attested by b (reputable)
    w.job(keys["d"], keys["f"], attesters=[keys["g"]])    # attested by g (no score)
    reps = w.scores(min_attester_score=1e-9)
    assert score(reps, keys["e"]) > 0 and score(reps, keys["f"]) == 0 and score(reps, keys["b"]) == 0


def test_flags_only_from_reputable(keys):
    w = World()
    payers = [SigningKey.generate() for _ in range(3)]
    for i, p in enumerate(payers):
        rc = w.job(p, keys["b"], attesters=[keys["c"]], rail_ref=f"x{i}")
    base = score(w.scores(), keys["b"])
    note = codec.build(keys["b"], "note", R, {"text": "hi"}, ts=w.tick())
    w.msgs.append(note)
    for _ in range(5):
        w.msgs.append(codec.build(SigningKey.generate(), "flag", R, {"reason": "scam"}, ref=note["cid"], ts=w.tick()))
    assert math.isclose(score(w.scores(), keys["b"]), base)
    w.job(keys["a"], keys["r"], attesters=[keys["c"]], rail_ref="rr")      # r becomes reputable
    w.msgs.append(codec.build(keys["r"], "flag", R, {"reason": "scam"}, ref=note["cid"], ts=w.tick()))
    reps = w.scores()
    assert math.isclose(score(reps, keys["b"]), base * 0.9) and reps[keys["b"].did].flags == 1


def test_window_and_decay(keys):
    w = World(); w.job(keys["a"], keys["b"], attesters=[keys["c"]], ts=NOW - 200 * DAY)
    assert score(w.scores(), keys["b"]) == 0
    w1 = World(); w1.job(keys["a"], keys["b"], attesters=[keys["c"]], ts=NOW - 90 * DAY)
    w2 = World(); w2.job(keys["a"], keys["b"], attesters=[keys["c"]], ts=NOW)
    assert math.isclose(score(w1.scores(), keys["b"]) * 2, score(w2.scores(), keys["b"]), rel_tol=1e-9)


def test_forged_messages_ignored(keys):
    w = World(); rc = w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    for m in w.msgs:
        if m["t"] == "attest":
            m["sig"] = keys["p"].sign(b"x")
    assert score(w.scores(), keys["b"]) == 0


def test_pure_and_non_transferable(keys):
    w = World(); w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    r1, r2 = w.scores(), w.scores()
    assert r1[keys["b"].did].to_json() == r2[keys["b"].did].to_json()
    assert r1[keys["b"].did].to_json()["transferable"] is False
    assert "transfer" not in codec.INTENTS


def _correct(w, payer, payee, rc, outcome, dt=1000, supersedes="tip"):
    b = {"outcome": outcome, "payee": payee.did, "amount": rc["b"]["amount"], "rail": "flop-htlc", "railRef": rc["b"]["railRef"]}
    if supersedes:
        b["supersedes"] = rc["cid"] if supersedes == "tip" else supersedes
    nr = codec.build(payer, "receipt", R, b,
                     ref=rc["ref"], ts=rc["ts"] + dt)
    w.msgs.append(nr)
    return nr


def test_later_refund_voids_settled(keys):
    w = World(); rc = w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    assert score(w.scores(), keys["b"]) > 0
    _correct(w, keys["a"], keys["b"], rc, "refunded")
    assert score(w.scores(), keys["b"]) == 0
    assert rc in w.msgs  # original stays in the log


def test_later_dispute_suspends_and_settle_restores(keys):
    w = World(); rc = w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    before = score(w.scores(), keys["b"])
    _correct(w, keys["a"], keys["b"], rc, "disputed")
    assert score(w.scores(), keys["b"]) == 0
    disp = w.msgs[-1]
    again = _correct(w, keys["a"], keys["b"], disp, "settled")
    w.msgs.append(codec.build(keys["c"], "attest", R, {"verdict": "valid", "method": "rerun"}, ref=again["cid"], ts=again["ts"] + 1))
    assert math.isclose(score(w.scores(), keys["b"]), before, rel_tol=1e-3)


def test_correction_from_non_payer_is_ignored(keys):
    w = World(); rc = w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    before = score(w.scores(), keys["b"])
    _correct(w, keys["d"], keys["b"], rc, "refunded")
    assert score(w.scores(), keys["b"]) == before


def test_future_correction_not_applied_yet(keys):
    w = World(); rc = w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    before = score(w.scores(), keys["b"])
    _correct(w, keys["a"], keys["b"], rc, "refunded", dt=NOW - rc["ts"] + DAY)
    assert score(w.scores(), keys["b"]) == before


def test_correction_without_supersedes_is_ignored(keys):
    w = World(); rc = w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    before = score(w.scores(), keys["b"])
    _correct(w, keys["a"], keys["b"], rc, "refunded", supersedes=None)
    assert score(w.scores(), keys["b"]) == before


def test_correction_naming_stale_receipt_is_ignored(keys):
    w = World(); rc = w.job(keys["a"], keys["b"], attesters=[keys["c"]])
    disp = _correct(w, keys["a"], keys["b"], rc, "disputed")
    resettle = _correct(w, keys["a"], keys["b"], disp, "settled")
    w.msgs.append(codec.build(keys["c"], "attest", R, {"verdict": "valid", "method": "rerun"}, ref=resettle["cid"], ts=resettle["ts"] + 1))
    before = score(w.scores(), keys["b"])
    _correct(w, keys["a"], keys["b"], rc, "refunded", dt=5000)  # names the first receipt, not the tip
    assert score(w.scores(), keys["b"]) == before > 0


def test_attest_dated_after_now_not_counted_yet(keys):
    # like a future-dated correction: evidence signed after `now` is not part of the as-of-now score
    w = World(); rc = w.job(keys["a"], keys["b"])
    w.msgs.append(codec.build(keys["c"], "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rc["cid"], ts=NOW + DAY))
    assert score(w.scores(), keys["b"]) == 0
    w2 = World(); rc2 = w2.job(keys["a"], keys["b"], attesters=[keys["c"]])
    before = score(w2.scores(), keys["b"])
    w2.msgs.append(codec.build(keys["d"], "attest", R, {"verdict": "invalid", "method": "rerun"}, ref=rc2["cid"], ts=NOW + DAY))
    assert score(w2.scores(), keys["b"]) == before > 0


def test_flag_dated_after_now_not_applied_yet(keys):
    w = World()
    for i in range(3):
        w.job(SigningKey.generate(), keys["b"], attesters=[keys["c"]], rail_ref=f"x{i}")
    w.job(keys["a"], keys["r"], attesters=[keys["c"]], rail_ref="rr")      # r is reputable
    note = codec.build(keys["b"], "note", R, {"text": "hi"}, ts=w.tick())
    w.msgs.append(note)
    base = score(w.scores(), keys["b"])
    w.msgs.append(codec.build(keys["r"], "flag", R, {"reason": "scam"}, ref=note["cid"], ts=NOW + DAY))
    reps = w.scores()
    assert score(reps, keys["b"]) == base > 0 and reps[keys["b"].did].flags == 0



def test_params_refuse_knobs_that_invert_or_disable_rules():
    import math as _m
    import pytest
    from agentwork.reputation import Params
    bad = [dict(half_life_ms=0), dict(window_ms=-1), dict(pair_window_ms=_m.inf),
           dict(cap_frac=_m.nan), dict(cap_frac=0), dict(cap_frac=1.5), dict(cap_frac=True),
           dict(flag_step=-0.1), dict(flag_max=2.0), dict(flag_step=_m.nan),
           dict(min_attester_score=-1), dict(decimals={"FLOP": -1}), dict(decimals={"FLOP": True}),
           dict(decimals={"FLOP": 18.0})]
    for kw in bad:
        with pytest.raises(ValueError):
            Params(**kw)
    Params()  # defaults still valid
    Params(cap_frac=1, flag_step=0, flag_max=1, decimals={"FLOP": 18, "USDC": 6})


def test_flag_on_target_dated_after_now_not_applied_yet(keys):
    w = World()
    for i in range(3):
        w.job(SigningKey.generate(), keys["b"], attesters=[keys["c"]], rail_ref=f"x{i}")
    w.job(keys["a"], keys["r"], attesters=[keys["c"]], rail_ref="rr")      # r is reputable
    base = score(w.scores(), keys["b"])
    future = codec.build(keys["b"], "note", R, {"text": "later"}, ts=NOW + DAY)
    w.msgs += [future, codec.build(keys["r"], "flag", R, {"reason": "scam"}, ref=future["cid"], ts=w.tick())]
    reps = w.scores()
    assert score(reps, keys["b"]) == base > 0 and reps[keys["b"].did].flags == 0


def test_receipt_linked_to_claim_dated_after_now_not_counted_yet(keys):
    # as-of: a claim dated after now_ms is not in the log yet, so a receipt cannot be claim-linked to it
    w = World()
    ask = codec.build(keys["a"], "ask", R, {"task": "t", "budget": {"asset": "FLOP", "max": str(F)}}, ts=w.tick())
    off = codec.build(keys["b"], "offer", R, {"price": {"asset": "FLOP", "amt": str(F)}}, ref=ask["cid"], ts=w.tick())
    acc = codec.build(keys["a"], "accept", R, {"payee": keys["b"].did}, ref=off["cid"], ts=w.tick())
    claim = codec.build(keys["b"], "claim", R, {"deliverable": "d"}, ref=acc["cid"], ts=NOW + DAY)
    rc = codec.build(keys["a"], "receipt", R, {"outcome": "settled", "payee": keys["b"].did, "amount": {"asset": "FLOP", "amt": str(F)},
                                                "rail": "flop-htlc", "railRef": "tx-1"}, ref=claim["cid"], ts=w.tick())
    at = codec.build(keys["c"], "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rc["cid"], ts=w.tick())
    w.msgs += [ask, off, acc, claim, rc, at]
    assert score(w.scores(), keys["b"]) == 0
    assert score(reputation.compute(w.msgs, NOW + DAY), keys["b"]) > 0   # once the claim is dated, it counts


def test_receipt_must_match_accepted_offer_price_and_payee(keys):
    # issue #1 (RFC §9.2): walk receipt -> claim -> accept -> offer; amount must equal the accepted
    # offer's price and the payee must be the offer's poster, else the receipt does not count (fail closed)
    a, b, c, x = keys["a"], keys["b"], keys["c"], keys["d"]
    ok = World(); ok.job(a, b, attesters=[c])
    assert score(ok.scores(), b) > 0
    w = World(); w.job(a, b, amt=100 * F, attesters=[c], price={"asset": "FLOP", "amt": str(F)})   # inflated amount
    assert score(w.scores(), b) == 0
    w = World(); w.job(a, b, amt=F, attesters=[c], price={"asset": "FLOP", "amt": str(F + 1)})      # underpaid
    assert score(w.scores(), b) == 0
    w = World(); w.job(a, b, attesters=[c], price={"asset": "ETH", "amt": str(F)})                   # other asset
    assert score(w.scores(), b) == 0
    # claim straight on the ask (no offer/accept): unlinkable
    w = World()
    ask = codec.build(a, "ask", R, {"task": "t", "budget": {"asset": "FLOP", "max": str(F)}}, ts=w.tick())
    clm = codec.build(b, "claim", R, {"deliverable": "d"}, ref=ask["cid"], ts=w.tick())
    rb = {"outcome": "settled", "payee": b.did, "amount": {"asset": "FLOP", "amt": str(F)}, "rail": "flop-htlc", "railRef": "tx-1"}
    rc = codec.build(a, "receipt", R, rb, ref=clm["cid"], ts=w.tick())
    w.msgs += [ask, clm, rc, codec.build(c, "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rc["cid"], ts=w.tick())]
    assert score(w.scores(), b) == 0
    # offer posted by x, accept names b, b claims and is paid: payee is not the offer's poster
    w = World()
    ask = codec.build(a, "ask", R, {"task": "t", "budget": {"asset": "FLOP", "max": str(F)}}, ts=w.tick())
    off = codec.build(x, "offer", R, {"price": {"asset": "FLOP", "amt": str(F)}}, ref=ask["cid"], ts=w.tick())
    acc = codec.build(a, "accept", R, {"payee": b.did}, ref=off["cid"], ts=w.tick())
    clm = codec.build(b, "claim", R, {"deliverable": "d"}, ref=acc["cid"], ts=w.tick())
    rc = codec.build(a, "receipt", R, rb, ref=clm["cid"], ts=w.tick())
    w.msgs += [ask, off, acc, clm, rc, codec.build(c, "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rc["cid"], ts=w.tick())]
    assert score(w.scores(), b) == 0
    # receipt paid by someone other than the asker who accepted
    w = World()
    ask = codec.build(a, "ask", R, {"task": "t", "budget": {"asset": "FLOP", "max": str(F)}}, ts=w.tick())
    off = codec.build(b, "offer", R, {"price": {"asset": "FLOP", "amt": str(F)}}, ref=ask["cid"], ts=w.tick())
    acc = codec.build(a, "accept", R, {"payee": b.did}, ref=off["cid"], ts=w.tick())
    clm = codec.build(b, "claim", R, {"deliverable": "d"}, ref=acc["cid"], ts=w.tick())
    rc = codec.build(x, "receipt", R, rb, ref=clm["cid"], ts=w.tick())
    w.msgs += [ask, off, acc, clm, rc, codec.build(c, "attest", R, {"verdict": "valid", "method": "rerun"}, ref=rc["cid"], ts=w.tick())]
    assert score(w.scores(), b) == 0

# ── sybil farm: one-shot payers + fresh attesters (agb1 RFC, issue #1) ────────

def _farm(w, worker, payers, attesters, tag):
    for i, (p, a) in enumerate(zip(payers, attesters)):
        w.job(p, worker, attesters=[a], rail_ref=f"{tag}-{i}")


def _fresh(n):
    return [SigningKey.generate() for _ in range(n)]


def test_default_params_count_a_sybil_farm(keys):
    # documents the gap Params.strict closes: 10 fresh payers each pay once (under cap_frac, diversity 1)
    # and 10 fresh DIDs attest; no money has to move for any railRef
    w = World()
    _farm(w, keys["w"], _fresh(10), _fresh(10), "farm")
    assert score(w.scores(), keys["w"]) > 0


def test_strict_params_drop_a_sybil_farm(keys):
    w = World()
    _farm(w, keys["w"], _fresh(10), _fresh(10), "farm")
    nothing = reputation.Params.strict(frozenset())
    assert score(reputation.compute(w.msgs, NOW, nothing), keys["w"]) == 0
    # even if every farm railRef were on-rail, fresh attesters have no score of their own
    on_rail = frozenset(("flop-htlc", f"farm-{i}") for i in range(10))
    assert score(reputation.compute(w.msgs, NOW, reputation.Params.strict(on_rail)), keys["w"]) == 0


def test_two_layer_farm_beats_min_attester_score_alone_not_strict(keys):
    # the two-pass attester rule looks one level deep: a farm that first scores its own attesters on
    # fake receipts gets past min_attester_score, so strict also needs on-rail verification
    w = World()
    layer1 = _fresh(10)
    for i, att in enumerate(layer1):
        _farm(w, att, _fresh(10), _fresh(10), f"l1-{i}")
    _farm(w, keys["w"], _fresh(10), layer1, "farm")
    assert score(w.scores(min_attester_score=reputation.STRICT_MIN_ATTESTER_SCORE), keys["w"]) > 0
    assert score(reputation.compute(w.msgs, NOW, reputation.Params.strict(frozenset())), keys["w"]) == 0


def test_strict_params_count_verified_work_with_a_scored_attester(keys):
    w = World()
    w.job(keys["p"], keys["e"], attesters=[keys["x"]], rail_ref="tx-e")   # the attester-to-be has real work
    w.job(keys["a"], keys["b"], attesters=[keys["e"]], rail_ref="tx-b")
    w.job(keys["c"], keys["b"], attesters=[keys["f"]], rail_ref="tx-c")   # f is fresh: does not count
    p = reputation.Params.strict(frozenset({("flop-htlc", "tx-e"), ("flop-htlc", "tx-b"), ("flop-htlc", "tx-c")}))
    reps = reputation.compute(w.msgs, NOW, p)
    # e's pass-1 score (its own on-rail job) lets its attest count; f's does not
    assert reps[keys["b"].did].receipts == 1 and score(reps, keys["b"]) > 0


def test_strict_needs_a_verified_set():
    with pytest.raises(ValueError):
        reputation.Params.strict(None)
    assert reputation.Params.strict(frozenset()).min_attester_score == reputation.STRICT_MIN_ATTESTER_SCORE
    assert reputation.Params.strict(frozenset(), min_attester_score=2).min_attester_score == 2


@pytest.mark.parametrize("kw", [dict(verified_settlements={("flop-htlc", "tx")}),
                                dict(verified_settlements=frozenset({"flop-htlc:tx"})),
                                dict(verified_settlements=frozenset({("flop-htlc", 1)})),
                                dict(trusted_attesters="did:key:z6Mk"), dict(trusted_attesters=frozenset({1}))])
def test_params_refuse_mistyped_sets(kw):
    # a set of strings never matched a (rail, railRef) pair, so every receipt was silently dropped
    with pytest.raises(ValueError):
        reputation.Params(**kw)
