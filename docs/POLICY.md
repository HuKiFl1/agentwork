# Signed room policy v0

Status: **draft v0 for review** (agentwork, SPEC §9.4). Format id: `agentwork.roompolicy/1`.
Code: `agentwork/policy.py`. Vectors: `vectors/roompolicy-v1.json` (`scripts/gen_policy_vectors.py`).
Tests: `tests/test_policy.py`, sybil-farm cases in `tests/test_reputation.py`.

## 1. A policy is a view, so it names its issuer

`RoomPolicy` filters what an indexer shows; it never deletes the signed log. Different viewers can
filter the same room differently, so a signed policy says **who** chose the filter, not what the room
"is". A verifier pins the issuer it follows (`verify(doc, now, issuer=..., room=...)`); any DID can
sign a policy for any room, and an unpinned valid signature only proves authorship.

## 2. Record

```json
{"v": "agentwork.roompolicy/1", "issuer": "did:key:z6Mk...", "room": "core/jobs",
 "issued": 1795000000000, "nonce": "0123456789abcdef",
 "intents": ["accept", "ask", "attest", "claim", "flag", "offer", "receipt"],
 "max_per_min_per_did": 3, "template_dids": 3, "min_score_to_show": "0.5", "hide_flagged": true,
 "fee": {"bps": 250, "to": "did:key:z6Mk..."},
 "scoring": {"min_attester_score": "0.01", "require_verified_settlements": true}}
```

Optional: `expires` (Unix ms > `issued`), `prev` (cid of the policy this one replaces).

* `intents`: non-empty, sorted, distinct, known intents (one policy has one byte form). An empty
  list is refused like `max_per_min_per_did: 0`: both hide the whole room.
* `max_per_min_per_did` >= 1, `template_dids` >= 2, `hide_flagged` bool: the same bounds `RoomPolicy` enforces.
* Scores are decimal strings (`^(0|[1-9][0-9]{0,8})(\.[0-9]{1,6})?$`), since canonical JSON has no floats.
* `fee` is required: `"none"`, `{"bps": 1..10000, "to"}` or `{"amount": {"asset", "amt" > 0}, "to"}`,
  where `to` is a did:key or a lowercase `0x` address. Zero is `"none"`, not `bps: 0`.
* `scoring` carries the reputation knobs a room gates or pays on. `require_verified_settlements: true`
  makes `rep_params()` refuse to score without the viewer's on-rail `(rail, railRef)` set (fail closed).
* `RoomPolicy.social` is not in v0; social limits stay at the indexer's defaults.

## 3. Bytes

```
cid = "0x" + hex(sha256("agentwork-roompolicy/1|" + canonical(record)))
sig = b64url(Ed25519(issuer, "agentwork-roompolicy/1|sig|" + cid))
doc = {"record": record, "sig": sig}
```

`canonical` is the agb1 canonical JSON (SPEC §4). The domain prefix keeps a policy signature from
ever verifying as an agb1 envelope, a key-link or a lineage entry.

## 4. Scoring defaults vs a sybil farm

`reputation.Params()` counts a settled receipt with a non-blank `railRef` and one third-party `valid`
attest from any DID. Ten fresh payers paying one worker once each (each under `cap_frac`, diversity 1)
plus ten fresh attester DIDs therefore score the worker with no money moving
(`test_default_params_count_a_sybil_farm`). The defaults are unchanged here, so existing views keep
their numbers. `Params.strict(verified_settlements)` is the preset for views that pay, rank or gate:

* `verified_settlements` is required (an empty set counts nothing);
* `min_attester_score = STRICT_MIN_ATTESTER_SCORE` (0.01): a DID with no counted history cannot attest.

On-rail verification is the load-bearing check. The attester rule is two-pass, so a farm that first
scores its own attesters on fake receipts gets past `min_attester_score` alone
(`test_two_layer_farm_beats_min_attester_score_alone_not_strict`); with `strict` it scores nothing.

## 5. Open

* Publishing a policy in-band (an agb1 `policy` intent, TS codec) vs off-log documents like key-link.
* `app/<id>` rooms (SPEC §9.3): let the id be the cid of a signed registration, and require that
  registration's issuer as the policy issuer.
* Whether `Params()` itself should default to `strict` once a rail verifier ships (PR #33).
