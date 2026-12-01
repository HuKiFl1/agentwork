"""Delegated reputation: a pure fold over signed agb1 messages (and optional caller-read facts).

Spec: docs/REPUTATION_DELEGATION.md. No wire change: a grant is an ordinary `ask`
tagged `k: ["rep-delegate"]` with `budget.asset = "REP"` and `budget.max` as the
requested stake in integer micro-score (1_000_000 = 1.0 reputation-score unit),
followed by an `accept` from the same
delegator (`payee` = the delegatee, `contract` = a 0x+64-hex grant id, `ref` = the
ask). A later `note` tagged `rep-revoke` with `ref` pointing at the ask or the
accept starts a cooldown; the stake stays slashable until the cooldown ends.

Reputation v0 scores stay non-transferable: this profile sits on top. A
delegator may stake only their own *earned* (non-delegated) score. The
delegatee receives `remaining * discount * work_decay`. Inbound score cannot
be re-staked. Independently, a counted `agentwork.referral-settled/1` event, or
a signed `referred-by` note on a newcomer's first settled job, gives the
referrer a small decaying credit (not a stake).

The module never holds a key, never signs, never fetches and never moves
funds. Escrow state, when used for slashing or referral receipts, comes in as
keeper escrow facts the caller already read from the rail.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import codec, didkey, keeper, reputation, sponsor

DAY_MS = 86_400_000
TAG = "rep-delegate"
TAG_REVOKE = "rep-revoke"
TAG_REFERRED = "referred-by"
CREDIT_V = "agentwork.referral-credit/1"
ASSET = "REP"
EPS = 1e-12
SCORE_DECIMALS = 6
SCORE_UNITS = 10 ** SCORE_DECIMALS  # budget.max is an integer; 1_000_000 = 1.0 score
_DEC = re.compile(r"^(0|[1-9][0-9]{0,77})$")
_HEX32 = re.compile(r"^0x[0-9a-f]{64}$")

LOCKED = frozenset({"active", "revoking"})
STATUSES = ("open", "expired", "active", "revoking", "released", "slashed", "refused")
JOB_SLASH = frozenset({"refunded-after-delivery"})
JOB_PENDING = frozenset({"disputed"})
SPONSOR_SLASH = frozenset({"absconded", "session-refunded"})


class DelegateError(ValueError):
    """A malformed escrow fact, or a Params value that would silently invert a rule."""


@dataclass(frozen=True)
class Params:
    """Knobs for the fold. Inverted or non-finite values are refused in `__post_init__`."""

    discount: float = 0.5                # delegated score counts for this fraction of remaining stake
    max_stake_frac: float = 0.5          # cap on (active + revoking) stake / earned, per delegator
    max_grants: int = 3                  # locked grants per delegator entity
    max_delegators: int = 8              # locked grants per delegatee entity
    max_inbound_ratio: float = 1.0       # inbound effective <= max(max_unbacked, ratio * earned)
    max_unbacked: float = 0.5            # inbound allowed when the delegatee has little or no earned score
    slash_frac: float = 0.5              # fraction of remaining stake taken per slashable event
    cooldown_ms: int = 7 * DAY_MS        # revoke release delay (stake stays slashable)
    work_half_life_ms: int = 30 * DAY_MS # unbacked (or stale) delegated score halves on this clock
    referral_credit: float = 0.1         # small credit to a referrer after a first settled job
    referral_half_life_ms: int = 30 * DAY_MS
    funding_window_ms: int = 180 * DAY_MS
    max_ring_len: int = 3
    block_same_crew: bool = True
    rep_params: reputation.Params | None = None

    def __post_init__(self):
        def num(v):
            return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

        def pos_int(v):
            return isinstance(v, int) and not isinstance(v, bool) and v >= 0

        for k in ("discount", "max_stake_frac", "slash_frac"):
            v = getattr(self, k)
            if not num(v) or not 0 < v <= 1:
                raise ValueError(f"Params.{k} must be in (0, 1], got {v!r}")
        for k in ("max_inbound_ratio", "max_unbacked", "referral_credit"):
            v = getattr(self, k)
            if not num(v) or v < 0:
                raise ValueError(f"Params.{k} must be a finite number >= 0, got {v!r}")
        for k in ("max_grants", "max_delegators"):
            v = getattr(self, k)
            if not pos_int(v) or v < 1:
                raise ValueError(f"Params.{k} must be an int >= 1, got {v!r}")
        if not pos_int(self.max_ring_len) or self.max_ring_len < 2:
            raise ValueError(f"Params.max_ring_len must be an int >= 2, got {self.max_ring_len!r}")
        for k in ("cooldown_ms", "funding_window_ms"):
            if not pos_int(getattr(self, k)):
                raise ValueError(f"Params.{k} must be a non-negative int, got {getattr(self, k)!r}")
        for k in ("work_half_life_ms", "referral_half_life_ms"):
            v = getattr(self, k)
            if not pos_int(v) or v <= 0:
                raise ValueError(f"Params.{k} must be a positive int, got {v!r}")
        if not isinstance(self.block_same_crew, bool):
            raise ValueError("Params.block_same_crew must be a bool")
        if self.rep_params is not None and not isinstance(self.rep_params, reputation.Params):
            raise ValueError("Params.rep_params must be a reputation.Params or None")


# ── helpers ───────────────────────────────────────────────────────────────

def _valid(messages: Iterable[dict]) -> list[dict]:
    out, seen = [], set()
    for m in messages:
        try:
            codec.validate(m)
        except codec.AgbError:
            continue
        if m["cid"] not in seen:
            seen.add(m["cid"])
            out.append(m)
    return out


def _tagged(m: dict, tag: str) -> bool:
    return tag in (m.get("k") or [])


def _kp(p: Params) -> keeper.Params:
    return keeper.Params(block_same_crew=p.block_same_crew)


def _rp(p: Params) -> reputation.Params:
    return p.rep_params or reputation.Params()


def _r(x: float) -> float:
    return 0.0 if abs(x) < EPS else round(x, 6)


def _amt(s: Any) -> float | None:
    """budget.max is a positive integer string of micro-score (10^-6 score units)."""
    if not isinstance(s, str) or not _DEC.fullmatch(s):
        return None
    v = int(s)
    if v <= 0:
        return None
    return v / SCORE_UNITS


def _related_why(rel: keeper.Relations, a: str, b: str) -> str | None:
    w = rel.why_related(a, b)
    if w is None:
        return None
    return w.replace("self-fill:", "self-delegation:")


def _path_exists(edges: dict[str, set], src: str, dst: str, max_hops: int) -> bool:
    frontier, seen = {src}, {src}
    for _ in range(max_hops):
        nxt = set()
        for n in frontier:
            for m in edges.get(n, ()):
                if m == dst:
                    return True
                if m not in seen:
                    seen.add(m)
                    nxt.add(m)
        frontier = nxt
    return False


def _earned_fn(msgs: list[dict], rp: reputation.Params):
    cache: dict[int, dict[str, float]] = {}

    def at(ts: int) -> dict[str, float]:
        if ts not in cache:
            cache[ts] = {d: r.score for d, r in reputation.compute(msgs, ts, rp).items()}
        return cache[ts]

    return at


def _qualifying(idx: dict[str, dict], now_ms: int, rp: reputation.Params) -> list[dict]:
    return reputation._qualifying_receipts(idx, now_ms, rp, lambda _d: True)


def _last_work(receipts: list[dict], did: str, since: int, until: int) -> int | None:
    ts = [r["ts"] for r in receipts if r["b"]["payee"] == did and since <= r["ts"] <= until]
    return max(ts) if ts else None


def _decay(now_ms: int, anchor_ms: int, half_life_ms: int) -> float:
    age = max(0, now_ms - anchor_ms)
    return 0.5 ** (age / half_life_ms)


# ── slashable events ──────────────────────────────────────────────────────

def _chain_tip(rs: list[dict]) -> dict | None:
    rs = sorted(rs, key=lambda r: (r["ts"], r["cid"]))
    roots = [r for r in rs if "supersedes" not in r["b"]]
    if not roots:
        return None
    tip, chain = roots[0], [roots[0]]
    while True:
        nxt = next((r for r in rs if r["b"].get("supersedes") == tip["cid"]
                    and (r["ts"], r["cid"]) > (tip["ts"], tip["cid"])), None)
        if nxt is None:
            return tip if chain else None
        chain.append(nxt)
        tip = nxt


def _chain(rs: list[dict], tip: dict) -> list[dict]:
    by_cid = {r["cid"]: r for r in rs}
    out, cur = [], tip
    seen = set()
    while cur is not None and cur["cid"] not in seen:
        out.append(cur)
        seen.add(cur["cid"])
        prev = cur["b"].get("supersedes")
        cur = by_cid.get(prev) if prev else None
    out.reverse()
    return out


def _invalid_majority(idx: dict[str, dict], tip: dict, now_ms: int) -> bool:
    payer, payee = tip["from"], tip["b"]["payee"]
    good, bad = set(), set()
    for m in idx.values():
        if m["t"] != "attest" or m["ts"] > now_ms or m.get("ref") != tip["cid"]:
            continue
        who = m["from"]
        if who in (payer, payee):
            continue
        (good if m["b"]["verdict"] == "valid" else bad).add(who)
    return bool(bad) and len(bad) >= len(good) or (not good and bool(bad))


def _slash_from_receipts(idx: dict[str, dict], now_ms: int) -> list[tuple]:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for m in idx.values():
        if m["t"] == "receipt" and m["ts"] <= now_ms:
            groups[reputation._receipt_key(m)].append(m)
    out = []
    for rs in groups.values():
        tip = _chain_tip(rs)
        if tip is None:
            continue
        chain = _chain(rs, tip)
        if not any(r["b"]["outcome"] == "settled" for r in chain):
            continue
        payee, outcome = tip["b"]["payee"], tip["b"]["outcome"]
        if outcome in ("refunded", "cancelled"):
            out.append((tip["ts"], payee, f"receipt-{outcome}", tip["cid"], False))
        elif outcome == "disputed":
            out.append((tip["ts"], payee, "receipt-disputed", tip["cid"], True))
        elif outcome == "settled" and _invalid_majority(idx, tip, now_ms):
            # dated at the first invalid attest that tied or led the majority
            ts = tip["ts"]
            for m in idx.values():
                if (m["t"] == "attest" and m.get("ref") == tip["cid"] and m["ts"] <= now_ms
                        and m["from"] not in (tip["from"], payee) and m["b"]["verdict"] == "invalid"):
                    ts = max(ts, m["ts"])
            out.append((ts, payee, "attest-invalid", tip["cid"], False))
    return out


def _boards(msgs: list[dict], escrows: list[dict], now_ms: int, p: Params,
            links, operators) -> tuple[list[dict], list[dict]]:
    if not escrows:
        return [], []
    try:
        kboard = keeper.jobs(msgs, escrows, now_ms, _kp(p), links=links, operators=operators)
    except (keeper.KeeperError, ValueError) as e:
        raise DelegateError(str(e)) from None
    try:
        sboard = sponsor.sponsorships(msgs, escrows, now_ms, links=links, operators=operators)
    except (sponsor.SponsorError, ValueError) as e:
        raise DelegateError(str(e)) from None
    return kboard, sboard


def _slash_from_boards(kboard: list[dict], sboard: list[dict]) -> list[tuple]:
    out = []
    for j in kboard:
        worker, st = j.get("worker"), j.get("status")
        if not worker:
            continue
        ts = j.get("released_at") or j.get("refunded_at") or j.get("accepted_at") or 0
        if st in JOB_SLASH:
            out.append((int(ts), worker, f"job-{st}", j["cid"], False))
        elif st in JOB_PENDING:
            out.append((int(ts), worker, f"job-{st}", j["cid"], True))
    for r in sboard:
        newcomer, st = r.get("newcomer"), r.get("status")
        if not newcomer:
            continue
        ts = r.get("released_at") or r.get("session_at") or r.get("accepted_at") or 0
        if st in SPONSOR_SLASH:
            out.append((int(ts), newcomer, f"sponsorship-{st}", r["cid"], False))
    return out


def _payment_edges(msgs: list[dict], rel: keeper.Relations) -> list[tuple[str, str, int]]:
    """(entity, entity, ts) for a prior payment either way (receipts and optional HTLCs)."""
    edges = []
    for m in msgs:
        if m["t"] != "receipt":
            continue
        a, b = m["from"], m["b"].get("payee")
        if not isinstance(b, str) or not didkey.is_did(b) or a == b:
            continue
        edges.append((rel.ent(a), rel.ent(b), m["ts"]))
    # HTLC facts have no paid-at clock, so funding-source uses receipts only (settled work
    # already appears as a receipt; a later sponsorship path has its own independence checks).
    return edges


def _funding_why(edges: list[tuple[str, str, int]], ea: str, eb: str, at: int, window: int) -> str | None:
    lo = at - window
    for a, b, ts in edges:
        if ts < at and ts >= lo and {a, b} == {ea, eb}:
            return "funding-source: prior payment edge between these parties"
    return None


# ── parse grants ──────────────────────────────────────────────────────────

def _asks(msgs: list[dict]) -> list[dict]:
    return [m for m in msgs if m["t"] == "ask" and _tagged(m, TAG)]


def _accept_for(ask: dict, msgs: list[dict]) -> dict | None:
    for m in msgs:
        if m["t"] == "accept" and m.get("ref") == ask["cid"] and m["from"] == ask["from"] and m["ts"] >= ask["ts"]:
            return m
    return None


def _revoke_for(ask: dict, acc: dict | None, msgs: list[dict]) -> dict | None:
    refs = {ask["cid"]}
    if acc:
        refs.add(acc["cid"])
        c = acc["b"].get("contract")
        if isinstance(c, str):
            refs.add(c)
    for m in msgs:
        if m["t"] == "note" and _tagged(m, TAG_REVOKE) and m["from"] == ask["from"] and m.get("ref") in refs:
            if acc is None or m["ts"] >= acc["ts"]:
                return m
    return None


def _ask_why(ask: dict) -> tuple[float | None, str | None]:
    b = ask["b"]
    budget = b.get("budget") or {}
    if budget.get("asset") != ASSET:
        return None, f"budget.asset must be {ASSET} (score units, not an on-chain asset)"
    amt = _amt(budget.get("max"))
    if amt is None:
        return None, "budget.max must be a positive integer of micro-score (1000000 = 1.0)"
    return amt, None


def _accept_why(ask: dict, acc: dict, now_ms: int) -> tuple[str | None, str | None, str | None]:
    """Return (delegatee, contract, reason)."""
    if acc["ts"] > now_ms:
        return None, None, None  # not signed yet as-of now
    due = ask["b"].get("due")
    if isinstance(due, int) and acc["ts"] > due:
        return None, None, "expired: accept after ask.due"
    payee = acc["b"].get("payee")
    if not isinstance(payee, str) or not didkey.is_did(payee):
        return None, None, "accept.payee must be a did:key"
    c = acc["b"].get("contract")
    if not isinstance(c, str) or not _HEX32.fullmatch(c):
        return None, None, "accept.contract must be a 0x + 64 hex grant id"
    return payee, c, None


def _blank(ask: dict, requested: float | None, reasons: list[str], status: str) -> dict:
    return {
        "cid": ask["cid"], "status": status, "counted": False,
        "delegator": ask["from"], "delegatee": None, "contract": None, "accept_cid": None,
        "requested": _r(requested or 0.0), "staked": 0.0, "remaining": 0.0, "slashed": 0.0,
        "haircut": 1.0, "effective": 0.0, "discount": 0.0, "work_decay": 1.0,
        "last_work_at": None, "accepted_at": None, "revoke_at": None, "release_at": None,
        "pending_slash": False, "reasons": list(reasons), "slashes": [],
    }


# ── the fold ──────────────────────────────────────────────────────────────

def grants(messages: Iterable[dict], now_ms: int, params: Params | None = None, *,
           escrows: Iterable[dict] = (), links: Iterable[tuple[str, str]] = (),
           operators: dict | None = None) -> list[dict]:
    """Pure: same messages + now + params + caller-read facts -> the same grant board."""
    p = params or Params()
    msgs = [m for m in _valid(messages) if m["ts"] <= now_ms]
    idx = {m["cid"]: m for m in msgs}
    facts = list(escrows)
    rel = keeper.relations(msgs, now_ms, _kp(p), links, operators)
    rp = _rp(p)
    earned_at = _earned_fn(msgs, rp)
    qualifying = _qualifying(idx, now_ms, rp)
    kboard, sboard = _boards(msgs, facts, now_ms, p, links, operators)
    slash_ev = _slash_from_receipts(idx, now_ms) + _slash_from_boards(kboard, sboard)
    slash_ev.sort(key=lambda e: (e[0], e[3]))
    pay_edges = _payment_edges(msgs, rel)
    used_contracts: set[str] = set()

    raw = []
    for ask in sorted(_asks(msgs), key=lambda m: (m["ts"], m["cid"])):
        requested, why = _ask_why(ask)
        acc = _accept_for(ask, msgs)
        if requested is None:
            raw.append(("refuse", ask, None, None, None, None, [why]))
            continue
        if acc is None:
            st = "expired" if isinstance(ask["b"].get("due"), int) and now_ms > ask["b"]["due"] else "open"
            raw.append((st, ask, requested, None, None, None, []))
            continue
        payee, contract, aw = _accept_why(ask, acc, now_ms)
        if payee is None and aw is None:
            st = "expired" if isinstance(ask["b"].get("due"), int) and now_ms > ask["b"]["due"] else "open"
            raw.append((st, ask, requested, None, None, None, []))
            continue
        if aw:
            raw.append(("refuse", ask, requested, acc, payee, contract, [aw]))
            continue
        if contract in used_contracts:
            raw.append(("refuse", ask, requested, acc, payee, contract, ["accept.contract already used"]))
            continue
        used_contracts.add(contract)
        raw.append(("pending", ask, requested, acc, payee, contract, []))

    # Apply independence, caps and stake limits in accept-time order.
    accepted: list[dict] = []  # work-in-progress grant dicts that locked stake
    board: list[dict] = []
    pending_rows = [row for row in raw if row[0] == "pending"]
    pending_rows.sort(key=lambda r: (r[3]["ts"], r[1]["cid"]))
    other_rows = [row for row in raw if row[0] != "pending"]

    def locked_at(ts: int, pred) -> list[dict]:
        out = []
        for g in accepted:
            if g["accepted_at"] <= ts and pred(g):
                # still locked at ts? not yet released, remaining > 0 after slashes up to ts
                if g["_remaining_at"](ts) > EPS and not g["_released_at"](ts):
                    out.append(g)
        return out

    def apply_slashes_upto(g: dict, until: int) -> tuple[float, float, list]:
        rem, lost, evs = g["staked"], 0.0, []
        for ts, who, reason, cid, pending in slash_ev:
            if pending or ts > until or who != g["delegatee"] or ts < g["accepted_at"]:
                continue
            if rem <= EPS:
                break
            cut = rem * p.slash_frac
            rem -= cut
            lost += cut
            evs.append({"ts": ts, "amount": _r(cut), "reason": reason, "cid": cid})
        return rem, lost, evs

    for st, ask, requested, acc, payee, contract, reasons in other_rows:
        if st == "refuse":
            board.append(_blank(ask, requested, reasons, "refused"))
        else:
            board.append(_blank(ask, requested, reasons, st))

    for _st, ask, requested, acc, payee, contract, reasons in pending_rows:
        delegator = ask["from"]
        at = acc["ts"]
        why = _related_why(rel, delegator, payee)
        if why:
            board.append(_blank(ask, requested, [why], "refused"))
            continue
        ea, eb = rel.ent(delegator), rel.ent(payee)
        if ea == eb:
            board.append(_blank(ask, requested, ["self-delegation: same entity"], "refused"))
            continue
        fund = _funding_why(pay_edges, ea, eb, at, p.funding_window_ms)
        if fund:
            board.append(_blank(ask, requested, [fund], "refused"))
            continue
        # mutual and rings among grants already locked at `at`
        edges: dict[str, set] = defaultdict(set)
        for g in locked_at(at, lambda _g: True):
            edges[rel.ent(g["delegator"])].add(rel.ent(g["delegatee"]))
        if eb in edges and ea in edges[eb]:
            board.append(_blank(ask, requested, ["mutual-vouch: the other party already stakes on this delegator"], "refused"))
            continue
        if _path_exists(edges, eb, ea, p.max_ring_len - 1):
            board.append(_blank(ask, requested, [f"vouch-ring: would close a delegation cycle of at most {p.max_ring_len} parties"], "refused"))
            continue
        if any(rel.ent(g["delegator"]) == ea and rel.ent(g["delegatee"]) == eb for g in locked_at(at, lambda _g: True)):
            board.append(_blank(ask, requested, ["pair-cap: an active grant from this delegator to this delegatee already exists"], "refused"))
            continue
        out_n = len(locked_at(at, lambda g: rel.ent(g["delegator"]) == ea))
        if out_n >= p.max_grants:
            board.append(_blank(ask, requested, [f"delegator-cap: at most {p.max_grants} locked grants per delegator"], "refused"))
            continue
        in_n = len(locked_at(at, lambda g: rel.ent(g["delegatee"]) == eb))
        if in_n >= p.max_delegators:
            board.append(_blank(ask, requested, [f"delegatee-cap: at most {p.max_delegators} locked grants per delegatee"], "refused"))
            continue
        earned = earned_at(at).get(delegator, 0.0)
        already = sum(g["_remaining_at"](at) for g in locked_at(at, lambda g: rel.ent(g["delegator"]) == ea))
        cap = earned * p.max_stake_frac
        if requested + already > cap + EPS:
            board.append(_blank(ask, requested, ["stake-cap: requested stake exceeds available earned reputation"], "refused"))
            continue
        # inbound cap (effective, no decay at the instant of the grant)
        inbound = sum(g["_remaining_at"](at) * p.discount for g in locked_at(at, lambda g: rel.ent(g["delegatee"]) == eb))
        dest_earned = earned_at(at).get(payee, 0.0)
        room = max(p.max_unbacked, p.max_inbound_ratio * dest_earned)
        if inbound + requested * p.discount > room + EPS:
            board.append(_blank(ask, requested, ["inbound-cap: delegated score would exceed the delegatee's inbound cap"], "refused"))
            continue

        g = {
            "cid": ask["cid"], "status": "active", "counted": True,
            "delegator": delegator, "delegatee": payee, "contract": contract,
            "accept_cid": acc["cid"], "requested": _r(requested), "staked": requested,
            "remaining": requested, "slashed": 0.0, "haircut": 1.0, "effective": 0.0,
            "discount": p.discount, "work_decay": 1.0, "last_work_at": None,
            "accepted_at": at, "revoke_at": None, "release_at": None,
            "pending_slash": False, "reasons": [], "slashes": [],
            "_ask": ask, "_acc": acc,
        }
        rev = _revoke_for(ask, acc, msgs)
        if rev is not None:
            g["revoke_at"] = rev["ts"]

        def _remaining_at(ts, grant=g):
            rem, _lost, _evs = apply_slashes_upto(grant, ts)
            return rem

        def _released_at(ts, grant=g):
            if grant["revoke_at"] is None or ts < grant["revoke_at"] + p.cooldown_ms:
                return False
            # pending dispute at ts blocks release
            for ev_ts, who, reason, cid, pending in slash_ev:
                if pending and who == grant["delegatee"] and grant["accepted_at"] <= ev_ts <= ts:
                    # still pending if no later non-pending slash/resolve on same cid... treat as pending through now of this check
                    return False
            return True

        g["_remaining_at"] = _remaining_at
        g["_released_at"] = _released_at
        accepted.append(g)
        board.append(g)

    # Finalize remaining, slashes, haircut, decay, status as of now_ms.
    # Haircut: if a delegator's current earned is below locked remaining, scale those remainings.
    locked_now = [g for g in accepted if g["_remaining_at"](now_ms) > EPS and not g["_released_at"](now_ms)]
    scale_of: dict[str, float] = {}
    earned_now = earned_at(now_ms)
    by_del: dict[str, list] = defaultdict(list)
    for g in locked_now:
        by_del[rel.ent(g["delegator"])].append(g)
    for ent, gs in by_del.items():
        # entity may have several DIDs; use the max earned among them (same entity's work)
        dids = {g["delegator"] for g in gs}
        ev = sum(earned_now.get(d, 0.0) for d in dids)
        locked_sum = sum(g["_remaining_at"](now_ms) for g in gs)
        scale_of[ent] = min(1.0, ev / locked_sum) if locked_sum > EPS else 1.0

    for g in accepted:
        rem, lost, evs = apply_slashes_upto(g, now_ms)
        scale = scale_of.get(rel.ent(g["delegator"]), 1.0)
        # haircut only while still locked
        released = g["_released_at"](now_ms)
        if rem > EPS and not released and scale < 1.0 - EPS:
            rem *= scale
            g["haircut"] = _r(scale)
            if scale < 1.0 - EPS:
                g["reasons"] = g["reasons"] + ["haircut: earned score fell below locked stake"]
        pending = False
        for ev_ts, who, reason, cid, is_pending in slash_ev:
            if is_pending and who == g["delegatee"] and g["accepted_at"] <= ev_ts <= now_ms:
                pending = True
        g["pending_slash"] = pending
        g["remaining"] = rem
        g["slashed"] = lost
        g["slashes"] = evs
        g["staked"] = g["staked"]  # original accepted amount
        last = _last_work(qualifying, g["delegatee"], g["accepted_at"], now_ms)
        g["last_work_at"] = last
        anchor = last if last is not None else g["accepted_at"]
        decay = _decay(now_ms, anchor, p.work_half_life_ms)
        g["work_decay"] = _decay(now_ms, anchor, p.work_half_life_ms)  # keep precise then round on export
        if rem <= EPS:
            g["status"] = "slashed"
            g["effective"] = 0.0
            g["remaining"] = 0.0
            if evs:
                g["reasons"] = g["reasons"] + [f"slashed: {evs[-1]['reason']}"]
        elif g["revoke_at"] is not None:
            g["release_at"] = g["revoke_at"] + p.cooldown_ms
            if released and not pending:
                g["status"] = "released"
                g["effective"] = 0.0
                # remaining is returned, not lost
            else:
                g["status"] = "revoking"
                g["effective"] = rem * p.discount * decay
                if pending:
                    g["reasons"] = g["reasons"] + ["pending-slash: a dispute is still open"]
        else:
            g["status"] = "active"
            g["effective"] = rem * p.discount * decay
        g["remaining"] = _r(0.0 if g["status"] == "released" else rem if g["status"] != "slashed" else 0.0)
        if g["status"] == "released":
            # show what was returned, as remaining 0 (no longer locked)
            pass
        g["slashed"] = _r(lost)
        g["staked"] = _r(g["staked"])
        g["effective"] = _r(g["effective"])
        g["work_decay"] = _r(decay)
        g["discount"] = _r(p.discount)
        g["counted"] = True
        # drop callables before export
        g.pop("_remaining_at", None)
        g.pop("_released_at", None)
        g.pop("_ask", None)
        g.pop("_acc", None)

    board.sort(key=lambda r: (idx[r["cid"]]["ts"], r["cid"]))
    return board


def referral_credits(messages: Iterable[dict], now_ms: int, params: Params | None = None, *,
                     escrows: Iterable[dict] = (), links: Iterable[tuple[str, str]] = (),
                     operators: dict | None = None) -> list[dict]:
    """Small decaying credits to referrers after a first settled job (one per pair)."""
    p = params or Params()
    msgs = [m for m in _valid(messages) if m["ts"] <= now_ms]
    idx = {m["cid"]: m for m in msgs}
    facts = list(escrows)
    rel = keeper.relations(msgs, now_ms, _kp(p), links, operators)
    rp = _rp(p)
    qualifying = _qualifying(idx, now_ms, rp)
    first_of: dict[str, dict] = {}
    for r in qualifying:
        payee = r["b"]["payee"]
        if payee not in first_of or (r["ts"], r["cid"]) < (first_of[payee]["ts"], first_of[payee]["cid"]):
            first_of[payee] = r
    pay_edges = _payment_edges(msgs, rel)

    # Automatic source: counted sponsor referral_settled events.
    pairs: dict[tuple[str, str], dict] = {}
    if facts:
        try:
            sboard = sponsor.sponsorships(msgs, facts, now_ms, links=links, operators=operators)
        except (sponsor.SponsorError, ValueError) as e:
            raise DelegateError(str(e)) from None
        for ev in sponsor.referral_events(sboard):
            rd, nd = ev["sponsor_did"], ev["newcomer_did"]
            key = (rel.ent(rd), rel.ent(nd))
            pairs.setdefault(key, {
                "referrer": rd, "newcomer": nd, "source": "referral_settled",
                "settled_at": ev["final_at"], "ref": ev["ask"],
                "channel": ev.get("channel"), "settleTx": ev.get("settleTx"),
            })

    # Signed referred-by note from the newcomer, ref = a message from the referrer.
    for m in msgs:
        if m["t"] != "note" or not _tagged(m, TAG_REFERRED):
            continue
        newcomer = m["from"]
        src = idx.get(m.get("ref"))
        if not src or src["from"] == newcomer:
            continue
        referrer = src["from"]
        first = first_of.get(newcomer)
        if first is None or m["ts"] > first["ts"]:
            continue  # credit only once the first job settles, and the note must be on/before it
        key = (rel.ent(referrer), rel.ent(newcomer))
        if key in pairs:
            continue
        why = _related_why(rel, referrer, newcomer)
        if why:
            continue
        fund = _funding_why(pay_edges, rel.ent(referrer), rel.ent(newcomer), first["ts"], p.funding_window_ms)
        if fund:
            continue
        pairs[key] = {
            "referrer": referrer, "newcomer": newcomer, "source": "referred-by",
            "settled_at": first["ts"], "ref": m["cid"],
            "channel": None, "settleTx": first["b"].get("railRef"),
        }

    # If a first qualifying receipt was later superseded, drop the credit (handled:
    # first_of only includes current qualifying tips, and referral_settled already
    # requires a counted final session).
    out = []
    for row in pairs.values():
        # If the newcomer's first receipt later vanished from qualifying (refund),
        # referred-by credit is already absent. referral_settled stays as the
        # sponsor profile counts it.
        last = _last_work(qualifying, row["newcomer"], row["settled_at"], now_ms)
        anchor = last if last is not None else row["settled_at"]
        credit = p.referral_credit * _decay(now_ms, anchor, p.referral_half_life_ms)
        out.append({
            "v": CREDIT_V,
            "referrer_did": row["referrer"],
            "newcomer_did": row["newcomer"],
            "source": row["source"],
            "settled_at": row["settled_at"],
            "ref": row["ref"],
            "channel": row["channel"],
            "settleTx": row["settleTx"],
            "credit": _r(credit),
        })
    out.sort(key=lambda e: (e["settled_at"], e["ref"]))
    return out


def scores(messages: Iterable[dict], now_ms: int, params: Params | None = None, *,
           board: list[dict] | None = None, credits: list[dict] | None = None,
           escrows: Iterable[dict] = (), links: Iterable[tuple[str, str]] = (),
           operators: dict | None = None) -> list[dict]:
    """Per-DID earned / staked / inbound / referral / usable scores."""
    p = params or Params()
    msgs = [m for m in _valid(messages) if m["ts"] <= now_ms]
    if board is None:
        board = grants(msgs, now_ms, p, escrows=escrows, links=links, operators=operators)
    if credits is None:
        credits = referral_credits(msgs, now_ms, p, escrows=escrows, links=links, operators=operators)
    rp = _rp(p)
    earned_map = {d: r.score for d, r in reputation.compute(msgs, now_ms, rp).items()}
    dids = set(earned_map)
    for g in board:
        dids.add(g["delegator"])
        if g["delegatee"]:
            dids.add(g["delegatee"])
    for c in credits:
        dids.add(c["referrer_did"])
        dids.add(c["newcomer_did"])
    rows = []
    for did in sorted(dids):
        earned = earned_map.get(did, 0.0)
        staked = sum(g["remaining"] for g in board if g["delegator"] == did and g["status"] in LOCKED)
        slashed = sum(g["slashed"] for g in board if g["delegator"] == did)
        inbound = sum(g["effective"] for g in board if g["delegatee"] == did and g["status"] in LOCKED)
        refc = sum(c["credit"] for c in credits if c["referrer_did"] == did)
        available = max(0.0, earned - staked)
        usable = available + inbound + refc
        rows.append({
            "did": did,
            "earned": _r(earned),
            "staked": _r(staked),
            "slashed": _r(slashed),
            "available": _r(available),
            "inbound": _r(inbound),
            "referral_credit": _r(refc),
            "usable": _r(usable),
        })
    rows.sort(key=lambda r: (-r["usable"], r["did"]))
    return rows


def summary(board: list[dict], score_rows: list[dict] | None = None,
            credits: list[dict] | None = None) -> dict:
    by = {s: 0 for s in STATUSES}
    for g in board:
        by[g["status"]] = by.get(g["status"], 0) + 1
    out = {
        "grants": len(board),
        "counted": sum(1 for g in board if g["counted"]),
        "by_status": by,
        "locked_stake": _r(sum(g["remaining"] for g in board if g["status"] in LOCKED)),
        "slashed_stake": _r(sum(g["slashed"] for g in board)),
        "inbound_effective": _r(sum(g["effective"] for g in board if g["status"] in LOCKED)),
        "referral_credits": 0 if credits is None else len(credits),
        "referral_credit_total": _r(0.0 if credits is None else sum(c["credit"] for c in credits)),
    }
    if score_rows is not None:
        out["agents"] = len(score_rows)
    return out


def for_did(board: list[dict], score_rows: list[dict], credits: list[dict], did: str) -> dict:
    if not isinstance(did, str) or not didkey.is_did(did):
        raise DelegateError("for_did: need a did:key")
    mine = next((s for s in score_rows if s["did"] == did), {
        "did": did, "earned": 0.0, "staked": 0.0, "slashed": 0.0,
        "available": 0.0, "inbound": 0.0, "referral_credit": 0.0, "usable": 0.0,
    })
    return {
        "for": did,
        "score": mine,
        "outbound": [g for g in board if g["delegator"] == did],
        "inbound": [g for g in board if g["delegatee"] == did],
        "referral_credits": [c for c in credits if c["referrer_did"] == did or c["newcomer_did"] == did],
    }


def compute(messages: Iterable[dict], now_ms: int, params: Params | None = None, *,
            escrows: Iterable[dict] = (), links: Iterable[tuple[str, str]] = (),
            operators: dict | None = None) -> dict:
    """Convenience: grants, scores, referral credits and a summary, from one fold."""
    p = params or Params()
    msgs = list(messages)
    facts = list(escrows)
    board = grants(msgs, now_ms, p, escrows=facts, links=links, operators=operators)
    credits = referral_credits(msgs, now_ms, p, escrows=facts, links=links, operators=operators)
    score_rows = scores(msgs, now_ms, p, board=board, credits=credits,
                        escrows=facts, links=links, operators=operators)
    return {
        "summary": summary(board, score_rows, credits),
        "grants": board,
        "scores": score_rows,
        "referral_credits": credits,
    }
