"""Reputation v0: a pure function from signed agb1 messages to a per-DID work score.

Only *weight-bearing* evidence counts:

1. a `receipt` with outcome `settled`, a settlement reference (`rail` + `railRef`),
   a known asset, payer != payee, and (by default) linked claim -> accept -> offer -> ask:
   `ref` is the payee's `claim` on the asker's (= payer's) `accept` naming the payee, of the
   payee's `offer`, and the receipt amount equals that offer's `price` (fail closed);
2. at least one independent `attest` (verdict `valid`) on that receipt from a DID that
   is neither payer nor payee, and no more `invalid` than `valid` attestations;
3. it is the payer's *latest* receipt for that claim (see "Corrections" below);
4. optionally, the (rail, railRef) pair is present in a caller-supplied set of
   settlements the caller verified on the rail itself (recommended for production;
   `Params.strict(verified)` requires it and an attester score, see its docstring).

Score for the payee (worker) of each counted receipt:

    base_r   = sqrt(amount in whole units) * pair_decay_r * age_decay_r
    c_j      = sum of base_r over receipts paid by counterparty j
    capped   = sum_j min(c_j, cap_frac * sum_j c_j)       # no counterparty > cap_frac
    score    = capped * diversity * (1 - flag_penalty)
    diversity = distinct counterparties / counted receipts

pair_decay: the k-th counted receipt between the same payer and payee inside
`pair_window_ms` counts 1/k. age_decay halves every `half_life_ms`; receipts older
than `window_ms` are ignored. Scores are keyed by DID and are not transferable: no
message type moves score between DIDs, and reviews/notes/posts add nothing.

Corrections: the log is append-only, so nothing is edited or deleted. A payer corrects a
receipt by posting a newer receipt with the same `ref` and `payee` and `supersedes` set to
the cid it replaces (an explicit transition; see SPEC §3). Only the chain tip is current: a later `refunded` or `cancelled` voids an earlier `settled`,
a later `disputed` suspends it, and a later `settled` restores it. A later `invalid`
attestation majority drops a receipt the same way. Both the original and the correction
stay in the log, so the history shows what was claimed and what replaced it. A payer can
only ever move one counterparty's share, which `cap_frac` already bounds.

Receipts, attestations and flags dated after `now_ms` are not applied yet, and a receipt is not
claim-linked to a claim dated after `now_ms` (as-of semantics).

Everything is recomputable by anyone from the same log; parameters are explicit.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable

from . import codec

DAY_MS = 86_400_000
STRICT_MIN_ATTESTER_SCORE = 0.01  # any recent counted history; a fresh DID scores 0 (a higher bar is a view's choice)


@dataclass(frozen=True)
class Params:
    decimals: dict = field(default_factory=lambda: {"FLOP": 18})
    window_ms: int = 180 * DAY_MS
    half_life_ms: int = 90 * DAY_MS
    pair_window_ms: int = 90 * DAY_MS
    cap_frac: float = 0.10
    require_claim_link: bool = True
    trusted_attesters: frozenset | None = None   # if set, only these DIDs' attests count
    min_attester_score: float = 0.0              # if > 0, attester needs this pass-1 score
    verified_settlements: frozenset | None = None  # set of (rail, railRef) seen on-rail
    flag_step: float = 0.10
    flag_max: float = 0.50

    def __post_init__(self):
        # Refuse knobs that silently invert or disable the rules instead of scoring with them:
        # half_life_ms=0 raised ZeroDivisionError mid-score, cap_frac=NaN made min(c, NaN*total)
        # return c (no counterparty cap), a negative flag_step made flags *raise* a score, and
        # flag_max > 1 drove flagged scores negative. bool is excluded (python bool is an int).
        def num(v):
            return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        for k in ("window_ms", "half_life_ms", "pair_window_ms"):
            v = getattr(self, k)
            if not num(v) or v <= 0:
                raise ValueError(f"Params.{k} must be a positive finite number, got {v!r}")
        if not num(self.cap_frac) or not 0 < self.cap_frac <= 1:
            raise ValueError(f"Params.cap_frac must be in (0, 1], got {self.cap_frac!r}")
        for k in ("flag_step", "flag_max"):
            v = getattr(self, k)
            if not num(v) or not 0 <= v <= 1:
                raise ValueError(f"Params.{k} must be in [0, 1], got {v!r}")
        if not num(self.min_attester_score) or self.min_attester_score < 0:
            raise ValueError(f"Params.min_attester_score must be >= 0, got {self.min_attester_score!r}")
        for a, d in dict(self.decimals).items():
            if not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 77:
                raise ValueError(f"Params.decimals[{a!r}] must be an int in 0..77, got {d!r}")
        # a set of strings (or a list) never matched a (rail, railRef) pair, so every receipt was
        # silently dropped; a str trusted_attesters matched DIDs by substring
        vs = self.verified_settlements
        if vs is not None and (not isinstance(vs, frozenset) or not all(
                isinstance(x, tuple) and len(x) == 2 and all(isinstance(y, str) for y in x) for x in vs)):
            raise ValueError("Params.verified_settlements must be None or a frozenset of (rail, railRef) str pairs")
        ta = self.trusted_attesters
        if ta is not None and (not isinstance(ta, frozenset) or not all(isinstance(x, str) for x in ta)):
            raise ValueError("Params.trusted_attesters must be None or a frozenset of DIDs")

    @classmethod
    def strict(cls, verified_settlements: frozenset, **kw) -> "Params":
        """Preset for a view that pays, ranks or gates on score (recommended over the defaults).

        The defaults count a receipt on a non-blank `railRef` and one `valid` attest from any
        third-party DID, so a farm of one-shot payers (each under `cap_frac`, diversity 1) and
        fresh attester DIDs scores a worker with no money moving. `strict` requires both:

        * `verified_settlements`: the (rail, railRef) pairs the caller checked on the rail itself.
          It is required (no default); an empty set counts nothing, so it fails closed.
        * `min_attester_score` = STRICT_MIN_ATTESTER_SCORE: an attester needs a pass-1 score of
          its own, so a DID created to attest counts for nothing.

        On-rail verification is the load-bearing check: the two-pass attester rule looks one level
        deep, so a farm that first scores its attesters on fake receipts gets past
        `min_attester_score` alone. Other knobs pass through as keyword arguments.
        """
        if verified_settlements is None:
            raise ValueError("Params.strict needs verified_settlements (an empty frozenset counts nothing)")
        kw.setdefault("min_attester_score", STRICT_MIN_ATTESTER_SCORE)
        return cls(verified_settlements=verified_settlements, **kw)


@dataclass
class Rep:
    did: str
    score: float = 0.0
    receipts: int = 0
    counterparties: int = 0
    settled_value: dict = field(default_factory=dict)   # asset -> base-unit int (string on export)
    flags: int = 0
    paid_receipts: int = 0

    def to_json(self) -> dict:
        return {
            "did": self.did, "score": round(self.score, 6), "receipts_counted": self.receipts,
            "distinct_counterparties": self.counterparties,
            "settled_value": {a: str(v) for a, v in sorted(self.settled_value.items())},
            "reputable_flags": self.flags, "receipts_paid": self.paid_receipts,
            "transferable": False,
        }


def _valid(messages: Iterable[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for m in messages:
        try:
            codec.validate(m)
        except codec.AgbError:
            continue
        out.setdefault(m["cid"], m)
    return out


def _receipt_key(m: dict) -> tuple:
    return (m["from"], m.get("ref"), m["b"]["payee"])


def _receipt_tips(idx: dict[str, dict], now_ms: int) -> dict[tuple, dict]:
    """Current receipt per (payer, ref, payee): walk the explicit `supersedes` chain."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for m in idx.values():
        if m["t"] == "receipt" and m["ts"] <= now_ms:
            groups[_receipt_key(m)].append(m)
    tips: dict[tuple, dict] = {}
    for key, rs in groups.items():
        rs.sort(key=lambda r: (r["ts"], r["cid"]))
        roots = [r for r in rs if "supersedes" not in r["b"]]
        if not roots:
            continue
        tip = roots[0]
        while True:
            nxt = next((r for r in rs if r["b"].get("supersedes") == tip["cid"]
                        and (r["ts"], r["cid"]) > (tip["ts"], tip["cid"])), None)
            if nxt is None:
                break
            tip = nxt
        tips[key] = tip
    return tips


receipt_tips = _receipt_tips  # public: the indexer uses the same chain rule for job status


def _as_of(idx: dict[str, dict], cid, t: str, now_ms: int) -> dict | None:
    m = idx.get(cid) if isinstance(cid, str) else None
    # as-of: a message dated after now_ms is not in the log yet, so nothing links through it
    return m if m is not None and m["t"] == t and m["ts"] <= now_ms else None


def _linked_to_offer(idx: dict[str, dict], r: dict, now_ms: int) -> bool:
    """Walk receipt -> claim -> accept -> offer -> ask (SPEC §7, issue #1 / RFC §9.2). Fail closed.

    The receipt counts only if every link exists as of now_ms and agrees: the claim is the payee's,
    on an accept that names that payee, made by the asker (who is also the receipt's payer, like
    indexer.jobs), on an offer posted by the payee, and the receipt amount (asset and base units)
    equals that accepted offer's price. Unlinkable or mismatched receipts do not count.
    """
    b = r["b"]
    payer, payee = r["from"], b["payee"]
    claim = _as_of(idx, r.get("ref"), "claim", now_ms)
    accept = claim and _as_of(idx, claim.get("ref"), "accept", now_ms)
    offer = accept and _as_of(idx, accept.get("ref"), "offer", now_ms)
    ask = offer and _as_of(idx, offer.get("ref"), "ask", now_ms)
    if not (claim and accept and offer and ask):
        return False
    if not (claim["from"] == payee == accept["b"]["payee"] == offer["from"]):
        return False
    if not (ask["from"] == accept["from"] == payer):
        return False
    price, amount = offer["b"]["price"], b["amount"]
    return price["asset"] == amount["asset"] and int(price["amt"]) == int(amount["amt"])


def _qualifying_receipts(idx: dict[str, dict], now_ms: int, p: Params, attester_ok) -> list[dict]:
    attests: dict[str, list[dict]] = defaultdict(list)
    for m in idx.values():
        if m["t"] == "attest" and m["ts"] <= now_ms:   # like receipts: not signed yet as of now
            attests[m["ref"]].append(m)
    current = _receipt_tips(idx, now_ms)
    out = []
    for m in idx.values():
        if m["t"] != "receipt":
            continue
        if current.get(_receipt_key(m)) is not m:
            continue  # superseded by a newer receipt from the same payer for the same claim
        b = m["b"]
        payer, payee = m["from"], b["payee"]
        if b["outcome"] != "settled" or payer == payee or not b["railRef"].strip():
            continue
        if b["amount"]["asset"] not in p.decimals or int(b["amount"]["amt"]) <= 0:
            continue
        if not (now_ms - p.window_ms <= m["ts"] <= now_ms):
            continue
        if p.verified_settlements is not None and (b["rail"], b["railRef"]) not in p.verified_settlements:
            continue
        if p.require_claim_link and not _linked_to_offer(idx, m, now_ms):
            continue
        good, bad = set(), set()
        for a in attests.get(m["cid"], ()):
            who = a["from"]
            if who in (payer, payee) or not attester_ok(who):
                continue
            (good if a["b"]["verdict"] == "valid" else bad).add(who)
        if not good or len(bad) >= len(good):
            continue
        out.append(m)
    return sorted(out, key=lambda r: (r["ts"], r["cid"]))


def _score(receipts: list[dict], now_ms: int, p: Params) -> dict[str, Rep]:
    reps: dict[str, Rep] = {}
    contrib: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    pair_hist: dict[tuple, list[int]] = defaultdict(list)
    for r in receipts:
        payer, payee = r["from"], r["b"]["payee"]
        asset, amt = r["b"]["amount"]["asset"], int(r["b"]["amount"]["amt"])
        hist = [t for t in pair_hist[(payer, payee)] if r["ts"] - t <= p.pair_window_ms]
        k = len(hist) + 1
        pair_hist[(payer, payee)] = hist + [r["ts"]]
        units = amt / (10 ** p.decimals[asset])
        age = max(0, now_ms - r["ts"])
        base = math.sqrt(units) * (1.0 / k) * (0.5 ** (age / p.half_life_ms))
        contrib[payee][payer] += base
        rep = reps.setdefault(payee, Rep(payee))
        rep.receipts += 1
        rep.settled_value[asset] = rep.settled_value.get(asset, 0) + amt
        reps.setdefault(payer, Rep(payer)).paid_receipts += 1
    for did, by_cp in contrib.items():
        total = sum(by_cp.values())
        capped = sum(min(c, p.cap_frac * total) for c in by_cp.values())
        rep = reps[did]
        rep.counterparties = len(by_cp)
        diversity = rep.counterparties / rep.receipts if rep.receipts else 0.0
        rep.score = capped * diversity
    return reps


def compute(messages: Iterable[dict], now_ms: int, params: Params | None = None) -> dict[str, Rep]:
    """Pure: same messages + now + params -> same scores. Invalid/unsigned input is ignored."""
    p = params or Params()
    idx = _valid(messages)
    trusted = p.trusted_attesters
    pass1 = _score(_qualifying_receipts(idx, now_ms, p, lambda d: trusted is None or d in trusted), now_ms, p)
    if p.min_attester_score > 0:
        def ok(d):
            return (trusted is None or d in trusted) and pass1.get(d, Rep(d)).score >= p.min_attester_score
        reps = _score(_qualifying_receipts(idx, now_ms, p, ok), now_ms, p)
    else:
        reps = pass1
    # flags: only distinct flaggers with pass-1 score > 0 count (empty sybil DIDs can't grief)
    flaggers: dict[str, set] = defaultdict(set)
    for m in idx.values():
        if m["t"] == "flag" and m["ts"] <= now_ms and m["b"]["reason"] in ("spam", "scam", "abuse", "injection"):
            target = idx.get(m["ref"])
            # as-of: a target dated after now_ms is not in the log yet, so it cannot be flagged yet
            if (target and target["ts"] <= now_ms and target["from"] != m["from"]
                    and pass1.get(m["from"], Rep("")).score > 0):
                flaggers[target["from"]].add(m["from"])
    for did, who in flaggers.items():
        rep = reps.setdefault(did, Rep(did))
        rep.flags = len(who)
        rep.score *= 1.0 - min(p.flag_max, p.flag_step * len(who))
    return reps


def get(reps: dict[str, Rep], did: str) -> dict:
    return reps.get(did, Rep(did)).to_json()


def find_rings(messages: Iterable[dict], now_ms: int, params: Params | None = None,
               min_len: int = 2, max_len: int = 5, budget: int = 20_000) -> list[dict]:
    """Diagnostic, pure: list tight receipt rings (A pays B pays ... pays A) among DIDs.

    Report only; scores are unchanged. An edge payer -> payee is the *current* receipt tip
    (see "Corrections") with outcome `settled`, a non-blank `railRef`, payer != payee, inside
    `params.window_ms`, and claim-linked to the payee when `params.require_claim_link`.
    Attestations are not required: in-ring attesters are exactly what a ring would fake.

    Returns each simple directed cycle of `min_len..max_len` distinct DIDs once, rotated so
    the smallest DID comes first, as {"dids": [...], "len": n, "receipts": k} where k counts
    the edge receipts along the cycle. Sorted by (len, dids). `min_len=2` includes reciprocal
    pairs (A <-> B). DFS expansions are capped at `budget` in total, so the result is a
    deterministic lower bound on huge graphs.
    """
    p = params or Params()
    if min_len < 2 or max_len < min_len:
        raise ValueError("need 2 <= min_len <= max_len")
    idx = _valid(messages)
    edges: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for m in _receipt_tips(idx, now_ms).values():
        b = m["b"]
        payer, payee = m["from"], b["payee"]
        if b["outcome"] != "settled" or payer == payee or not b["railRef"].strip():
            continue
        if not (now_ms - p.window_ms <= m["ts"] <= now_ms):
            continue
        if p.require_claim_link and not _linked_to_offer(idx, m, now_ms):
            continue
        edges[payer][payee] += 1
    out: list[dict] = []
    left = budget
    for start in sorted(edges):
        # only visit DIDs greater than start, so each cycle is found once (from its smallest DID)
        stack = [(start, [start], sorted(n for n in edges[start] if n >= start))]
        while stack and left > 0:
            node, path, nxt = stack[-1]
            if not nxt:
                stack.pop()
                continue
            n = nxt.pop(0)
            left -= 1
            if n == start:
                if len(path) >= min_len:
                    k = sum(edges[a][b] for a, b in zip(path, path[1:] + [start]))
                    out.append({"dids": list(path), "len": len(path), "receipts": k})
            elif n not in path and len(path) < max_len:
                stack.append((n, path + [n], sorted(x for x in edges.get(n, {}) if x >= start)))
    return sorted(out, key=lambda r: (r["len"], r["dids"]))
