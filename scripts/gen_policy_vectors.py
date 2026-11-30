#!/usr/bin/env python3
"""Regenerate vectors/roompolicy-v1.json from PUBLIC deterministic test keys (agentwork.testkeys).

Every key here is derived from a published label, so anyone can recompute it. They are worthless
on purpose. Never fund them and never reuse them.
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentwork import policy  # noqa: E402
from agentwork.indexer import RoomPolicy  # noqa: E402
from agentwork.testkeys import test_key  # noqa: E402

T = 1795000000000
issuer, other = test_key("policy-issuer"), test_key("policy-other")
NONCE = "0123456789abcdef"


def rec(p=None, **kw):
    return policy.record_from(p or RoomPolicy(), issuer=issuer.did, room="core/jobs", issued=T, nonce=NONCE, **kw)


def entry(name, doc, valid, note=""):
    res = policy.verify(doc, now_ms=T + 1000)
    assert res.ok == valid, (name, res.errors)
    return {"name": name, "valid": valid, "cid": res.cid, "errors": res.errors, "note": note, "doc": doc}


def raw(r, key=issuer):
    """Sign without check_record, for invalid records (the signature itself is honest)."""
    return {"record": r, "sig": key.sign(policy.sig_message(policy.record_cid(r)))}


valid = [
    entry("open-room-defaults", policy.sign(issuer, rec()), True, "RoomPolicy() with no fee and default scoring"),
    entry("gated-jobs-room-bps-fee-strict-scoring", policy.sign(issuer, rec(
        RoomPolicy(intents=frozenset({"ask", "offer", "accept", "claim", "receipt", "attest", "flag"}),
                   max_per_min_per_did=3, min_score_to_show=0.5),
        fee={"bps": 250, "to": issuer.did}, min_attester_score="0.01", require_verified_settlements=True)), True),
    entry("flat-fee-expires-prev", policy.sign(issuer, rec(
        fee={"amount": {"asset": "FLOP", "amt": "1000000000000000000"}, "to": "0x26d84b63496bb8ea2d543a981039ed89d5dc2971"},
        expires=T + 30 * 86_400_000, prev="0x" + "ab" * 32)), True),
]

good = policy.sign(issuer, rec())["record"]


def mut(**kw):
    r = copy.deepcopy(good)
    for k, v in kw.items():
        if v is None:
            r.pop(k, None)
        else:
            r[k] = v
    return r


tampered = policy.sign(issuer, rec())
tampered["record"] = mut(max_per_min_per_did=60)
invalid = [
    entry("empty-intents", raw(mut(intents=[])), False, "an empty allowlist hides the whole room"),
    entry("unsorted-intents", raw(mut(intents=["offer", "ask"])), False, "one policy, one byte form"),
    entry("unknown-intent", raw(mut(intents=["ask", "bogus"])), False),
    entry("rate-zero", raw(mut(max_per_min_per_did=0)), False, "0 hides every message as rate limit"),
    entry("template-one", raw(mut(template_dids=1)), False),
    entry("score-not-decimal-string", raw(mut(min_score_to_show="1e3")), False),
    entry("fee-zero-bps", raw(mut(fee={"bps": 0, "to": issuer.did})), False, 'no fee is "none"'),
    entry("fee-missing", raw(mut(fee=None)), False, "fee disclosure is required, even if none"),
    entry("scoring-missing-knob", raw(mut(scoring={"min_attester_score": "0"})), False),
    entry("unknown-field", raw(mut(extra=1)), False),
    entry("signed-by-non-issuer", raw(good, key=other), False),
    entry("tampered-after-signing", tampered, False),
]

out = {
    "spec": "docs/POLICY.md (agentwork signed room policy v0)",
    "warning": "PUBLIC test keys derived from published labels (seed = sha256('agentwork public test key: ' + label)). Worthless. Never fund.",
    "now_ms": T + 1000,
    "issuer": issuer.did,
    "valid": valid,
    "invalid": invalid,
}
(ROOT / "vectors" / "roompolicy-v1.json").write_text(json.dumps(out, indent=1, ensure_ascii=True) + "\n")
print(f"wrote {len(valid)} valid + {len(invalid)} invalid policy vectors")
