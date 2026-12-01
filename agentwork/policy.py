"""Signed room policy v0 (SPEC §9.4): a RoomPolicy and its scoring knobs as a record an issuer signs.

Spec: docs/POLICY.md. Offline only, like keylink: this module builds and verifies records; it never
reads a network. A policy is a *view*: it says how one issuer (a room operator, an app, a viewer)
filters and scores the room. It is not a property of the room, so a verifier names the issuer it
follows, and any other DID can sign a different policy for the same room.

Document: {"record": {...}, "sig": <b64url Ed25519 by record.issuer>}

    cid = "0x" + sha256("agentwork-roompolicy/1|" + canonical(record))
    sig = Ed25519(issuer, "agentwork-roompolicy/1|sig|" + cid)

Scores are decimal strings ("0.5"), not floats: canonical JSON has no floats (SPEC §4).
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from . import codec, didkey, reputation
from .indexer import RoomPolicy

FORMAT = "agentwork.roompolicy/1"
DOMAIN = b"agentwork-roompolicy/1|"
CLOCK_SKEW_MS = 300_000
MAX_BPS = 10_000

_HEX32 = re.compile(r"^0x[0-9a-f]{64}$")
_ADDR = re.compile(r"^0x[0-9a-f]{40}$")
_NONCE = re.compile(r"^[0-9a-f]{16,64}$")
_SCORE = re.compile(r"^(0|[1-9][0-9]{0,8})(\.[0-9]{1,6})?$")
_FIELDS = {"v", "issuer", "room", "issued", "expires", "nonce", "prev", "intents", "max_per_min_per_did",
           "template_dids", "min_score_to_show", "hide_flagged", "fee", "scoring"}
_REQUIRED = _FIELDS - {"expires", "prev"}


class PolicyError(ValueError):
    pass


def _req(cond: bool, why: str) -> None:
    if not cond:
        raise PolicyError(why)


def _int(v: Any, lo: int, hi: int = codec.MAX_SAFE_INT) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def _score(v: Any) -> bool:
    return isinstance(v, str) and bool(_SCORE.fullmatch(v))


def score_str(x: float | int | str) -> str:
    """Canonical decimal string for a score (<= 6 places, no trailing zeros, no exponent)."""
    _req(isinstance(x, (int, float, str)) and not isinstance(x, bool), f"score must be a number, got {x!r}")
    try:
        d = Decimal(str(x))
    except InvalidOperation:
        raise PolicyError(f"score must be a number, got {x!r}") from None
    _req(d.is_finite() and d >= 0, f"score must be a finite number >= 0, got {x!r}")
    _req(d == d.quantize(Decimal("0.000001")), f"score {x!r} has more than 6 decimal places")
    s = format(d.normalize(), "f")
    _req(_score(s), f"score {x!r} out of range")
    return s


def _check_fee(f: Any) -> None:
    if f == "none":
        return
    _req(isinstance(f, dict) and "to" in f and len(f) == 2 and ("bps" in f or "amount" in f),
         'fee must be "none", {"bps", "to"} or {"amount", "to"}')
    to = f["to"]
    _req(didkey.is_did(to) or (isinstance(to, str) and bool(_ADDR.fullmatch(to))),
         "fee.to must be a did:key or a lowercase 0x + 40 hex address")
    if "bps" in f:
        _req(_int(f["bps"], 1, MAX_BPS), f'fee.bps must be an int in 1..{MAX_BPS} (no fee is "none")')
    else:
        a = f["amount"]
        _req(isinstance(a, dict) and set(a) == {"asset", "amt"} and isinstance(a["asset"], str)
             and bool(codec.ASSET_RE.fullmatch(a["asset"])) and isinstance(a["amt"], str)
             and bool(codec.AMOUNT_RE.fullmatch(a["amt"])) and a["amt"] != "0",
             'fee.amount must be {asset, amt} with amt a decimal string > 0 (no fee is "none")')


def check_record(r: Any) -> dict:
    _req(isinstance(r, dict), "record must be an object")
    _req(set(r) <= _FIELDS, f"unknown record fields: {sorted(set(r) - _FIELDS)}")
    _req(_REQUIRED <= set(r), f"missing record fields: {sorted(_REQUIRED - set(r))}")
    _req(r["v"] == FORMAT, f"v must be {FORMAT}")
    _req(didkey.is_did(r["issuer"]), "issuer must be an Ed25519 did:key")
    _req(isinstance(r["room"], str) and bool(codec.ROOM_RE.fullmatch(r["room"])), "room must be an agb1 room name")
    _req(_int(r["issued"], 1), "issued must be Unix ms")
    if "expires" in r:
        _req(_int(r["expires"], 1) and r["issued"] < r["expires"], "expires must be Unix ms > issued")
    _req(isinstance(r["nonce"], str) and bool(_NONCE.fullmatch(r["nonce"])), "nonce must be 16-64 lowercase hex")
    _req("prev" not in r or (isinstance(r["prev"], str) and bool(_HEX32.fullmatch(r["prev"]))),
         "prev must be the cid of the policy this one replaces")
    it = r["intents"]
    # sorted + unique so one policy has one byte form; empty would hide the whole room
    _req(isinstance(it, list) and it and all(isinstance(x, str) for x in it) and it == sorted(set(it))
         and set(it) <= set(codec.INTENTS), "intents must be a non-empty sorted list of distinct known intents")
    _req(_int(r["max_per_min_per_did"], 1), "max_per_min_per_did must be an int >= 1")
    _req(_int(r["template_dids"], 2), "template_dids must be an int >= 2")
    _req(_score(r["min_score_to_show"]), 'min_score_to_show must be a decimal string like "0" or "0.5"')
    _req(isinstance(r["hide_flagged"], bool), "hide_flagged must be a bool")
    _check_fee(r["fee"])
    s = r["scoring"]
    _req(isinstance(s, dict) and set(s) == {"min_attester_score", "require_verified_settlements"},
         "scoring must be {min_attester_score, require_verified_settlements}")
    _req(_score(s["min_attester_score"]), "scoring.min_attester_score must be a decimal string")
    _req(isinstance(s["require_verified_settlements"], bool), "scoring.require_verified_settlements must be a bool")
    try:
        codec.canonical(r)
    except codec.AgbError as e:
        raise PolicyError(str(e)) from None
    return r


def record_cid(r: dict) -> str:
    return "0x" + hashlib.sha256(DOMAIN + codec.canonical(r).encode("ascii")).hexdigest()


def sig_message(cid: str) -> bytes:
    return DOMAIN + b"sig|" + cid.encode("ascii")


def record_from(policy: RoomPolicy, *, issuer: str, room: str, issued: int, nonce: str, fee: Any = "none",
                min_attester_score: float | str = 0, require_verified_settlements: bool = False,
                expires: int | None = None, prev: str | None = None) -> dict:
    """The record for a RoomPolicy plus fee disclosure and scoring knobs (not signed yet).

    `policy.social` is not part of v0 (social limits stay at the indexer's defaults)."""
    r: dict[str, Any] = {
        "v": FORMAT, "issuer": issuer, "room": room, "issued": issued, "nonce": nonce,
        "intents": sorted(policy.intents), "max_per_min_per_did": policy.max_per_min_per_did,
        "template_dids": policy.template_dids, "min_score_to_show": score_str(policy.min_score_to_show),
        "hide_flagged": policy.hide_flagged, "fee": fee,
        "scoring": {"min_attester_score": score_str(min_attester_score),
                    "require_verified_settlements": require_verified_settlements},
    }
    if expires is not None:
        r["expires"] = expires
    if prev is not None:
        r["prev"] = prev
    return check_record(r)


def sign(key: didkey.SigningKey, record: dict) -> dict:
    """Sign a record as its issuer. Nothing is sent anywhere."""
    check_record(record)
    _req(key.did == record["issuer"], "signing key is not the record's issuer")
    return {"record": record, "sig": key.sign(sig_message(record_cid(record)))}


@dataclass
class Result:
    ok: bool
    cid: str | None = None
    issuer: str | None = None
    room: str | None = None
    errors: list = field(default_factory=list)

    def to_json(self) -> dict:
        return self.__dict__.copy()


def verify(doc: Any, now_ms: int | None = None, *, issuer: str | None = None, room: str | None = None) -> Result:
    """Verify a signed policy document offline. Pass `issuer` (and `room`) to pin whose view you follow:
    a valid signature only says *who* issued the policy, not that the room uses it."""
    res = Result(ok=False)
    try:
        _req(isinstance(doc, dict) and set(doc) == {"record", "sig"}, "document must be {record, sig}")
        r = check_record(doc["record"])
    except PolicyError as e:
        res.errors.append(str(e))
        return res
    res.cid, res.issuer, res.room = record_cid(r), r["issuer"], r["room"]
    if not (isinstance(doc["sig"], str) and didkey.verify(r["issuer"], doc["sig"], sig_message(res.cid))):
        res.errors.append("issuer signature does not verify")
    if issuer is not None and r["issuer"] != issuer:
        res.errors.append("issued by a different DID than the one followed")
    if room is not None and r["room"] != room:
        res.errors.append("policy is for a different room")
    if now_ms is not None:
        if r["issued"] > now_ms + CLOCK_SKEW_MS:
            res.errors.append("issued is in the future")
        if "expires" in r and r["expires"] <= now_ms:
            res.errors.append("policy has expired")
    res.ok = not res.errors
    return res


def room_policy(record: dict) -> RoomPolicy:
    """The indexer view filter a (checked) record describes."""
    r = check_record(record)
    return RoomPolicy(intents=frozenset(r["intents"]), max_per_min_per_did=r["max_per_min_per_did"],
                      template_dids=r["template_dids"], min_score_to_show=float(r["min_score_to_show"]),
                      hide_flagged=r["hide_flagged"])


def rep_params(record: dict, verified_settlements: frozenset | None = None, **kw) -> reputation.Params:
    """reputation.Params for a (checked) record. Fails closed: a policy that requires on-rail
    verification refuses to score without the caller's verified (rail, railRef) set."""
    r = check_record(record)
    s = r["scoring"]
    if s["require_verified_settlements"] and verified_settlements is None:
        raise PolicyError("policy requires verified_settlements; pass the (rail, railRef) pairs checked on-rail")
    return reputation.Params(min_attester_score=float(s["min_attester_score"]),
                             verified_settlements=verified_settlements, **kw)
