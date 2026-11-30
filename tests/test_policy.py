import hashlib
import json

import pytest

from agentwork import codec, policy, reputation
from agentwork.indexer import Index, RoomPolicy
from conftest import ROOT

VEC = json.loads((ROOT / "vectors" / "roompolicy-v1.json").read_text())
T = 1795000000000
NONCE = "0123456789abcdef"


def _rec(k, p=None, **kw):
    return policy.record_from(p or RoomPolicy(), issuer=k.did, room="core/jobs", issued=T, nonce=NONCE, **kw)


@pytest.mark.parametrize("v", VEC["valid"] + VEC["invalid"], ids=lambda v: v["name"])
def test_vectors(v):
    res = policy.verify(v["doc"], now_ms=VEC["now_ms"])
    assert res.ok == v["valid"], res.errors
    assert res.cid == v["cid"] and res.errors == v["errors"]


def test_cid_is_over_canonical_bytes():
    r = VEC["valid"][0]["doc"]["record"]
    assert policy.record_cid(r) == "0x" + hashlib.sha256(b"agentwork-roompolicy/1|" + codec.canonical(r).encode()).hexdigest()
    assert policy.record_cid(dict(reversed(list(r.items())))) == policy.record_cid(r)   # key order never matters


def test_sign_verify_roundtrip_and_view(keys):
    p = RoomPolicy(intents=frozenset({"ask", "offer"}), max_per_min_per_did=2, template_dids=4,
                   min_score_to_show=0.25, hide_flagged=False)
    doc = policy.sign(keys["a"], _rec(keys["a"], p, fee={"bps": 100, "to": keys["a"].did}))
    res = policy.verify(doc, T, issuer=keys["a"].did, room="core/jobs")
    assert res.ok and res.issuer == keys["a"].did
    assert policy.room_policy(doc["record"]) == p


def test_issuer_and_room_are_pinned(keys):
    doc = policy.sign(keys["a"], _rec(keys["a"]))
    # a valid signature says who issued the view; a follower pins the issuer it trusts
    assert not policy.verify(doc, T, issuer=keys["b"].did).ok
    assert not policy.verify(doc, T, room="core/other").ok


def test_only_the_issuer_can_sign(keys):
    with pytest.raises(policy.PolicyError):
        policy.sign(keys["b"], _rec(keys["a"]))


def test_time_bounds(keys):
    doc = policy.sign(keys["a"], _rec(keys["a"], expires=T + 10))
    assert policy.verify(doc, T).ok
    assert "policy has expired" in policy.verify(doc, T + 10).errors
    assert "issued is in the future" in policy.verify(doc, T - policy.CLOCK_SKEW_MS - 1).errors


@pytest.mark.parametrize("fee", [
    "None", {"bps": 0, "to": "x"}, {"bps": 10_001, "to": "0x" + "00" * 20}, {"bps": True, "to": "0x" + "00" * 20},
    {"bps": 5, "to": "0xABC"}, {"bps": 5}, {"amount": {"asset": "FLOP", "amt": "0"}, "to": "0x" + "00" * 20},
    {"amount": {"asset": "FLOP", "amt": 5}, "to": "0x" + "00" * 20}, {"bps": 5, "amount": {"asset": "FLOP", "amt": "1"}, "to": "0x" + "00" * 20},
])
def test_fee_disclosure_refuses_nonsense(keys, fee):
    with pytest.raises(policy.PolicyError):
        _rec(keys["a"], fee=fee)


@pytest.mark.parametrize("x", [float("nan"), float("inf"), -1, True, "abc", 0.0000001, 1e12])
def test_score_str_refuses_nonsense(x):
    with pytest.raises(policy.PolicyError):
        policy.score_str(x)


@pytest.mark.parametrize("x,s", [(0, "0"), (0.5, "0.5"), ("1.250", "1.25"), (10, "10"), (0.000001, "0.000001")])
def test_score_str_canonical(x, s):
    assert policy.score_str(x) == s


def test_rep_params_fail_closed_without_verified_set(keys):
    r = _rec(keys["a"], min_attester_score="0.01", require_verified_settlements=True)
    with pytest.raises(policy.PolicyError):
        policy.rep_params(r)
    p = policy.rep_params(r, frozenset())
    assert p.min_attester_score == 0.01 and p.verified_settlements == frozenset()
    assert policy.rep_params(_rec(keys["a"])) == reputation.Params()


def test_signed_policy_drives_the_indexer(keys):
    doc = policy.sign(keys["z"], _rec(keys["z"], RoomPolicy(intents=frozenset({"ask"}))))
    assert policy.verify(doc, T, issuer=keys["z"].did).ok
    idx = Index()
    ask = codec.build(keys["a"], "ask", "core/jobs", {"task": "t", "budget": {"asset": "FLOP", "max": "1"}}, ts=T)
    note = codec.build(keys["b"], "note", "core/jobs", {"text": "hi"}, ts=T + 1)
    for m in (ask, note):
        idx.add_line(codec.encode(m))
    idx.apply_policy(policy.room_policy(doc["record"]), T + 10, policy.rep_params(doc["record"]))
    assert ask["cid"] in idx.msgs and idx.hidden[note["cid"]][1] == "intent not allowed in room"
