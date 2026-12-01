"""Keeper jobs: Keep3r-style jobs paid in FLOP, as a profile over the agb1 work intents.

Spec: docs/KEEPER_JOBS.md. No wire change: a keeper job is an ordinary `ask` tagged
`k: ["keeper"]`, and the escrow, claim and settlement ride on the fields agb1 already has
(`offer.rails`, `accept.contract`, `claim`, `receipt.rail` / `railRef` / `contract`, `attest`).

    ask(k=keeper, budget.net=flop-testnet) -> offer(rails=[flop-htlc|flop-session])
      -> accept(payee, contract=<escrow id>)      poster locks FLOP on the rail, to the worker
      -> claim(deliverable)                        worker delivers
      -> receipt(settled, rail, railRef=<release tx>, contract=<escrow id>)
      -> attest(valid) by a third party            then a challenge window, then "final"

Keep3r mapping (docs/KEEPER_JOBS.md §2): job credits -> the poster's own on-rail escrow;
`isMinKeeper(bond, earned, age)` -> `Params.min_worker_*`; `worked()` capped by a quote ->
receipt amount <= min(accepted price, escrow, budget.max); unbond + dispute window ->
`challenge_ms` before a settlement counts; expiring credits -> `due` + refund.

This module is a pure fold, like reputation.py. It never holds a key, never signs, never
fetches and never moves funds. Escrow state comes in as *escrow facts* the caller read from
the rail itself (a TCLK lock/reveal/refund, or a FLOP compute channel via the served-channel
guard or a flop-receipt-root Settlement record); `check_escrow` validates them fail-closed.

Rules enforced (each refusal names its reason):
* non-custodial: the escrow payer must be the poster's own wallet and the payee the worker's own
  wallet; nobody else's funds or keys appear anywhere;
* one wallet per participant: Path A (the did:key's own Ed25519 key is its FLOP account) unless a
  verified key-link says otherwise; a DID linked to two wallets is refused;
* no self-fill: poster and worker may not share a DID, a wallet, a declared operator, or (by
  default) a Crew;
* no wash loops: a job that pays back a counterparty who paid you inside `wash_window_ms`, or
  closes a ring of up to `max_ring_len` entities, does not count; repeat pairs are capped;
* Testnet only: `budget.net` and every escrow fact must name an allowed net (`flop-testnet`).
"""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from . import codec, didkey, keylink, reputation
from . import social as social_mod

DAY_MS = 86_400_000
TAG = "keeper"
FACT_V = "agentwork.keeper-escrow/1"
RAILS = ("flop-htlc", "flop-session")
ESCROW_STATES = ("locked", "released", "refunded")
DATING = ("at", "block")  # optional fact dating: block time (unix ms) and block number of the read
_HEX32 = re.compile(r"^0x[0-9a-f]{64}$")
_DEC = re.compile(r"^(0|[1-9][0-9]{0,77})$")

# Job statuses, in lifecycle order. "refused" jobs keep their underlying stage in `stage`.
STATUSES = ("open", "offered", "expired", "accepted-unfunded", "awaiting-escrow", "locked", "refund-due",
            "claimed", "release-overdue", "release-pending", "disputed", "released-unrecorded", "released",
            "final", "refunded", "refunded-after-delivery", "refused")


class KeeperError(ValueError):
    """A malformed escrow fact or a contradictory escrow history."""


@dataclass(frozen=True)
class Params:
    decimals: dict = field(default_factory=lambda: {"FLOP": 18})
    nets: tuple = ("flop-testnet",)       # Testnet only by default; never add a mainnet here for this profile
    rails: tuple = RAILS
    challenge_ms: int = DAY_MS            # Keep3r's unbond/dispute window: a release counts only after this
    claim_grace_ms: int = DAY_MS          # after `due`, a delivered job should be released within this
    wash_window_ms: int = 7 * DAY_MS      # A->B then B->A inside this window is a wash loop
    max_ring_len: int = 3                 # A->B->C->A (entities) inside the window is a wash ring
    pair_window_ms: int = 7 * DAY_MS
    pair_cap: int = 3                     # counted jobs per (poster, worker) entity pair per window
    min_worker_score: float = 0.0         # isMinKeeper: reputation v0 score at accept time
    min_worker_age_ms: int = 0            # isMinKeeper: first valid signed message at least this old
    min_worker_jobs: int = 0              # isMinKeeper: final keeper jobs already done
    min_attests: int = 1                  # independent valid attestations needed for "final"
    block_same_crew: bool = True

    def __post_init__(self):
        def pos_int(v):
            return isinstance(v, int) and not isinstance(v, bool) and v >= 0
        for k in ("challenge_ms", "claim_grace_ms", "wash_window_ms", "pair_window_ms", "min_worker_age_ms",
                  "min_worker_jobs"):
            if not pos_int(getattr(self, k)):
                raise ValueError(f"Params.{k} must be a non-negative int, got {getattr(self, k)!r}")
        for k in ("pair_cap", "min_attests"):
            v = getattr(self, k)
            if not pos_int(v) or v < 1:
                raise ValueError(f"Params.{k} must be an int >= 1, got {v!r}")
        if not pos_int(self.max_ring_len) or self.max_ring_len < 2:
            raise ValueError(f"Params.max_ring_len must be an int >= 2, got {self.max_ring_len!r}")
        v = self.min_worker_score
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError(f"Params.min_worker_score must be a finite number >= 0, got {v!r}")
        if not self.nets or any(not isinstance(n, str) or n not in keylink.NETS or n.endswith("mainnet") for n in self.nets):
            raise ValueError(f"Params.nets must be non-empty and name only test nets from {keylink.NETS}")
        if not self.rails or any(r not in RAILS for r in self.rails):
            raise ValueError(f"Params.rails must be a non-empty subset of {RAILS}")
        if not isinstance(self.block_same_crew, bool):
            raise ValueError("Params.block_same_crew must be a bool")


# ── wallets ───────────────────────────────────────────────────────────────

def account(x: str) -> str:
    """Normalise an SS58 (prefix 42) or 0x-hex AccountId32 to 0x + 64 lowercase hex."""
    try:
        return "0x" + keylink._account_bytes(x).hex()
    except keylink.KeylinkError as e:
        raise KeeperError(f"bad account {str(x)[:64]!r}: {e}") from None


def wallets(links: Iterable[tuple[str, str]] = ()) -> Callable[[str], str | None]:
    """did -> its one FLOP wallet. `links` are (did, account) pairs the caller took from *verified*
    key-link records (keylink.verify / active_link). A DID with no link uses Path A (its own key).
    A DID linked to two different wallets resolves to None (refused: one wallet per participant)."""
    seen: dict[str, set] = defaultdict(set)
    for did, acct in links:
        if not didkey.is_did(did):
            raise KeeperError(f"link names a non-did:key {str(did)[:64]!r}")
        seen[did].add(account(acct))

    def of(did: str) -> str | None:
        got = seen.get(did)
        if got is None:
            return keylink.account_from_did(did)
        return next(iter(got)) if len(got) == 1 else None
    return of


# ── escrow facts ──────────────────────────────────────────────────────────

def check_escrow(f: Any) -> dict:
    """Validate one escrow fact (fail closed: unknown or missing fields raise KeeperError).

    {"v": "agentwork.keeper-escrow/1", "net": "flop-testnet", "rail": "flop-htlc"|"flop-session",
     "ref": 0x+64 hex (TCLK contract id or compute-channel id; = accept.contract),
     "payer": account, "payee": account, "asset": "FLOP", "amt": base units, "timeout": unix ms,
     "state": "locked"|"released"|"refunded",
     "releaseRef": tx/settle hash (required iff released, <=128 chars),
     "served": bool (flop-session only, required), "minerPaid": base units (flop-session, optional),
     "at": unix ms block time of the read (optional), "block": block number of the read (optional)}

    `at` / `block` date the fact. A dated fact only applies to a board folded at or after it
    (see escrow_index); an undated fact applies at every now_ms.
    """
    if not isinstance(f, dict):
        raise KeeperError("escrow fact must be an object")
    req = {"v", "net", "rail", "ref", "payer", "payee", "asset", "amt", "timeout", "state"}
    opt = {"releaseRef", "served", "minerPaid", *DATING}
    unknown = set(f) - req - opt
    if unknown:
        raise KeeperError(f"escrow fact: unknown field(s) {sorted(unknown)}")
    missing = req - set(f)
    if missing:
        raise KeeperError(f"escrow fact: missing field(s) {sorted(missing)}")
    if f["v"] != FACT_V:
        raise KeeperError(f"escrow fact: v must be {FACT_V}")
    if f["net"] not in keylink.NETS:
        raise KeeperError(f"escrow fact: net must be one of {keylink.NETS}")
    if f["rail"] not in RAILS:
        raise KeeperError(f"escrow fact: rail must be one of {RAILS}")
    if not isinstance(f["ref"], str) or not _HEX32.fullmatch(f["ref"]):
        raise KeeperError("escrow fact: ref must be 0x + 64 lowercase hex")
    for k in ("payer", "payee"):
        if not isinstance(f[k], str):
            raise KeeperError(f"escrow fact: {k} must be an account string")
        account(f[k])
    if not isinstance(f["asset"], str) or not codec.ASSET_RE.fullmatch(f["asset"]):
        raise KeeperError("escrow fact: bad asset")
    for k in ("amt", "minerPaid"):
        if k in f and (not isinstance(f[k], str) or not _DEC.fullmatch(f[k])):
            raise KeeperError(f"escrow fact: {k} must be a decimal string in base units")
    if int(f["amt"]) <= 0:
        raise KeeperError("escrow fact: amt must be > 0")
    t = f["timeout"]
    if isinstance(t, bool) or not isinstance(t, int) or not 0 < t <= codec.MAX_SAFE_INT:
        raise KeeperError("escrow fact: timeout must be unix ms")
    if f["state"] not in ESCROW_STATES:
        raise KeeperError(f"escrow fact: state must be one of {ESCROW_STATES}")
    if f["state"] == "released":
        r = f.get("releaseRef")
        if not isinstance(r, str) or not r.strip() or len(r) > 128:
            raise KeeperError("escrow fact: a released escrow needs releaseRef (1..128 chars)")
    elif "releaseRef" in f:
        raise KeeperError("escrow fact: releaseRef only on a released escrow")
    check_dating(f, KeeperError)
    if f["rail"] == "flop-session":
        if not isinstance(f.get("served"), bool):
            raise KeeperError("escrow fact: flop-session needs served (bool)")
        # served-channel guard: a served channel may only settle, an unserved one may only be reclaimed
        if f["state"] == "released" and not f["served"]:
            raise KeeperError("escrow fact: an unserved channel cannot be released (served-channel guard)")
        if f["state"] == "refunded" and f["served"]:
            raise KeeperError("escrow fact: a served channel cannot be refunded (served-channel guard)")
        if "minerPaid" in f and int(f["minerPaid"]) > int(f["amt"]):
            raise KeeperError("escrow fact: minerPaid exceeds escrow")
    elif "served" in f or "minerPaid" in f:
        raise KeeperError("escrow fact: served/minerPaid only on flop-session")
    return f


def check_dating(f: dict, err: type[Exception]) -> None:
    """Optional fact dating: `at` (unix ms, the block time of the read) and `block` (block number)."""
    if "at" in f:
        t = f["at"]
        if isinstance(t, bool) or not isinstance(t, int) or not 0 < t <= codec.MAX_SAFE_INT:
            raise err("escrow fact: at must be unix ms (the block time of the read)")
    if "block" in f:
        b = f["block"]
        if isinstance(b, bool) or not isinstance(b, int) or not 0 <= b <= codec.MAX_SAFE_INT:
            raise err("escrow fact: block must be a block number (int >= 0)")


def _check_clock(facts: list[dict], err: type[Exception]) -> None:
    """Across every fact: one block has one time, and a later block is never dated earlier."""
    seen: dict[int, int] = {}
    for f in facts:
        if "at" in f and "block" in f and seen.setdefault(f["block"], f["at"]) != f["at"]:
            raise err(f"escrow facts: block {f['block']} has two different times")
    prev = None
    for b in sorted(seen):
        if prev is not None and seen[b] < seen[prev]:
            raise err(f"escrow facts: block {b} is dated before block {prev}")
        prev = b


def _visible(f: dict, as_of_ms: int | None, as_of_block: int | None) -> bool:
    if as_of_ms is not None and "at" in f and f["at"] > as_of_ms:
        return False
    if as_of_block is not None and "block" in f and f["block"] > as_of_block:
        return False
    return True


def _canon(f: dict) -> str:
    return json.dumps(f, sort_keys=True, separators=(",", ":"))


def _merge_ref(group: list[dict], err: type[Exception], volatile: tuple,
               merge: Callable[[dict, list[dict], list[dict]], None] | None) -> dict:
    """One escrow from every fact about it. A pure function of the *set* of facts."""
    ref = group[0]["ref"]
    skip = {"state", "releaseRef", *DATING, *volatile}
    terms = {k: v for k, v in group[0].items() if k not in skip}
    for f in group[1:]:
        if {k: v for k, v in f.items() if k not in skip} != terms:
            raise err(f"escrow {ref}: two facts disagree on terms")
    states = {f["state"] for f in group}
    if {"released", "refunded"} <= states:
        raise err(f"escrow {ref}: both released and refunded")
    if len({f["releaseRef"] for f in group if f["state"] == "released"}) > 1:
        raise err(f"escrow {ref}: two different releases")
    # Terminal states stay terminal: any released/refunded fact wins over every locked one,
    # whatever order the facts came in. Fact order is not a clock.
    pick = [f for f in group if f["state"] != "locked"] or group
    out = {k: v for k, v in min(pick, key=_canon).items() if k not in (*DATING, *volatile)}
    for k in DATING:
        vals = [f[k] for f in pick if k in f]
        if vals:
            out[k] = min(vals)  # the earliest read that saw this state
    if merge:
        merge(out, group, pick)
    return out


def fold_escrows(facts: Iterable[dict], check: Callable[[Any], dict], err: type[Exception], *,
                 volatile: tuple = (), merge: Callable[[dict, list[dict], list[dict]], None] | None = None,
                 as_of_ms: int | None = None, as_of_block: int | None = None) -> dict[str, dict]:
    """ref -> merged escrow, shared by keeper, sponsor and swarm.

    * Order-independent: the result is a function of the set of facts, not their order.
    * Monotone: released and refunded are terminal; a locked fact never downgrades them.
    * Replayable: a fact dated after `as_of_ms` (its `at`) or after `as_of_block` (its `block`)
      is left out, so a board folded at a past now_ms uses the escrow state of that time.
      Undated facts apply at every time (legacy input; indexers SHOULD date facts).
    * Fail closed on the whole history: contradictions raise even when the contradicting
      fact is dated after the replay point.
    """
    checked = [check(f) for f in facts]
    _check_clock(checked, err)
    groups: dict[str, list[dict]] = defaultdict(list)
    for f in checked:
        groups[f["ref"]].append(f)
    for g in groups.values():
        _merge_ref(g, err, volatile, merge)
    out: dict[str, dict] = {}
    for ref in sorted(groups):
        vis = [f for f in groups[ref] if _visible(f, as_of_ms, as_of_block)]
        if vis:
            out[ref] = _merge_ref(vis, err, volatile, merge)
    return out


def _merge_session(out: dict, group: list[dict], pick: list[dict]) -> None:
    """flop-session fields: every terminal fact must agree; served only ever turns on."""
    ref = out["ref"]
    if pick[0]["state"] != "locked":
        for k in ("served", "minerPaid"):
            if len({_canon(f.get(k)) for f in pick}) > 1:
                raise KeeperError(f"escrow {ref}: two facts disagree on {k} for the same {pick[0]['state']} state")
    if out["rail"] != "flop-session":
        return
    if out["state"] == "refunded" and any(f.get("served") for f in group):
        raise KeeperError(f"escrow {ref}: a served channel cannot be refunded (served-channel guard)")
    out["served"] = any(f["served"] for f in pick)
    paid = {f["minerPaid"] for f in pick if "minerPaid" in f}
    if len(paid) > 1:
        raise KeeperError(f"escrow {ref}: two facts disagree on minerPaid")
    if paid:
        out["minerPaid"] = paid.pop()


def escrow_index(facts: Iterable[dict], *, as_of_ms: int | None = None,
                 as_of_block: int | None = None) -> dict[str, dict]:
    """ref -> fact. Two facts for one ref must agree (a fact may only move locked -> released or
    locked -> refunded; released and refunded for the same escrow is a contradiction).

    Order-independent and monotone (see fold_escrows). Pass as_of_ms / as_of_block to replay
    the escrow state at a past time or block; jobs() passes its own now_ms."""
    return fold_escrows(facts, check_escrow, KeeperError, volatile=("served", "minerPaid"),
                        merge=_merge_session, as_of_ms=as_of_ms, as_of_block=as_of_block)


def refuse_reused_escrows(rows: list[dict], order: dict, refuse: Callable[[dict, str], None]) -> None:
    """One escrow funds one job. The earliest accept naming a contract keeps it; any later job
    whose accept names the same contract is refused, so one release can't count twice."""
    first: dict[str, str] = {}
    for v in sorted((r for r in rows if r.get("contract") and r.get("accept")), key=lambda r: order[r["accept"]]):
        owner = first.setdefault(v["contract"], v["cid"])
        if owner != v["cid"]:
            refuse(v, f"escrow-reused: escrow {v['contract'][:18]}… already funds {owner[:18]}…")


# Served-channel guard (flop-session-pay src/guard.mjs) transition table, replayed here.
_NEXT = {"prepared": ("opened", "abandoned", "closed"), "open": ("verified", "expired", "closed"),
         "served": ("verified", "settled", "closed"), "unserved": ("reclaimed", "closed"),
         "settled": (), "reclaimed": (), "abandoned": (), "closed": ()}
_AFTER = {"opened": "open", "verified": "served", "settled": "settled", "expired": "unserved",
          "reclaimed": "reclaimed", "abandoned": "abandoned", "closed": "closed"}


def escrow_from_guard_events(events: Iterable[dict], net: str = "flop-testnet") -> list[dict]:
    """Escrow facts from a served-channel guard log (flop-session-pay's guard JSONL: prepared,
    opened, verified, settled, expired, reclaimed). Contradicting transitions raise KeeperError,
    the same as the guard itself. Channels that never opened produce no fact."""
    chans: dict[str, dict] = {}
    for ev in events:
        if not isinstance(ev, dict) or not isinstance(ev.get("channelId"), str):
            raise KeeperError("guard event needs channelId")
        cid, typ = ev["channelId"], ev.get("type")
        if typ == "prepared":
            if cid in chans:
                raise KeeperError(f"guard: channel {cid} prepared twice")
            chans[cid] = {"state": "prepared", "agent": ev.get("agent"), "miner": ev.get("miner"),
                          "escrow": ev.get("escrow"), "deadlineMs": ev.get("deadlineMs"), "turns": 0}
            continue
        ch = chans.get(cid)
        if ch is None:
            raise KeeperError(f"guard: channel {cid} was never prepared")
        if typ not in _NEXT[ch["state"]]:
            raise KeeperError(f"guard: {typ} not allowed in state {ch['state']} for {cid}")
        ch["state"] = _AFTER[typ]
        if typ == "verified":
            ch["turns"] += 1
        if typ == "settled":
            ch["settleTx"], ch["minerPaid"] = ev.get("settleTx"), ev.get("minerPaid")
    out = []
    for cid, ch in chans.items():
        if ch["state"] in ("prepared", "abandoned"):
            continue
        state = {"settled": "released", "reclaimed": "refunded"}.get(ch["state"], "locked")
        f = {"v": FACT_V, "net": net, "rail": "flop-session", "ref": cid, "payer": ch["agent"], "payee": ch["miner"],
             "asset": "FLOP", "amt": str(ch["escrow"]), "timeout": ch["deadlineMs"], "state": state,
             "served": ch["turns"] > 0}
        if state == "released":
            f["releaseRef"] = ch.get("settleTx") or ""
            if ch.get("minerPaid") is not None:
                f["minerPaid"] = str(ch["minerPaid"])
        out.append(check_escrow(f))
    return out


def escrow_from_settlement(rec: dict, timeout_ms: int, net: str = "flop-testnet") -> dict:
    """A released flop-session fact from a flop-receipt-root `Settlement` record (agent/miner are
    32-byte public keys, as flop-session-pay's settlementRecord writes them)."""
    for k in ("channelId", "agent", "miner", "escrow", "settleTx"):
        if not rec.get(k):
            raise KeeperError(f"settlement record: missing {k}")
    hx = lambda v: v if str(v).startswith("0x") else "0x" + str(v)  # noqa: E731
    f = {"v": FACT_V, "net": net, "rail": "flop-session", "ref": hx(rec["channelId"]).lower(),
         "payer": hx(rec["agent"]).lower(), "payee": hx(rec["miner"]).lower(), "asset": "FLOP",
         "amt": str(rec["escrow"]), "timeout": timeout_ms, "state": "released", "served": True,
         "releaseRef": str(rec["settleTx"])}
    if rec.get("minerPaid") is not None:
        f["minerPaid"] = str(rec["minerPaid"])
    return check_escrow(f)


# ── relatedness (who may not fill whose job) ──────────────────────────────

class _UF:
    def __init__(self):
        self.p: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[max(ra, rb)] = min(ra, rb)


@dataclass
class Relations:
    wallet_of: Callable[[str], str | None]
    operator_of: dict
    crews_of: Callable[[str], list]
    entity: _UF
    block_same_crew: bool = True

    def why_related(self, a: str, b: str) -> str | None:
        if a == b:
            return "self-fill: same DID"
        wa, wb = self.wallet_of(a), self.wallet_of(b)
        if wa is None or wb is None:
            return "multi-wallet: a participant is linked to more than one wallet"
        if wa == wb:
            return "self-fill: same wallet"
        oa, ob = self.operator_of.get(a), self.operator_of.get(b)
        if oa is not None and oa == ob:
            return "self-fill: same operator"
        if self.entity.find(a) == self.entity.find(b):
            return "self-fill: linked through a shared wallet or operator"
        if self.block_same_crew and set(self.crews_of(a)) & set(self.crews_of(b)):
            return "self-fill: same Crew"
        return None

    def ent(self, did: str) -> str:
        return self.entity.find(did)


def _declared_owners(msgs: Iterable[dict]) -> dict:
    """did -> lineage inception `owner` (declared, unverified; used only to *block*, never to grant)."""
    out = {}
    for m in msgs:
        if m["t"] == "lineage" and m["b"].get("kind") == "inception" and m["b"].get("owner"):
            out.setdefault(m["from"], "declared:" + " ".join(m["b"]["owner"].split()).casefold())
    return out


def relations(msgs: list[dict], now_ms: int, p: Params, links: Iterable[tuple[str, str]] = (),
              operators: dict | None = None) -> Relations:
    links = list(links)
    wallet_of = wallets(links)
    ops = dict(_declared_owners(msgs))
    for did, label in (operators or {}).items():
        ops[did] = "given:" + str(label)
    uf = _UF()
    dids = {m["from"] for m in msgs} | {d for d, _ in links} | set(ops)
    by_wallet: dict[str, str] = {}
    by_op: dict[str, str] = {}
    for d in sorted(dids):
        uf.find(d)
        w = wallet_of(d)
        if w is not None:
            if w in by_wallet:
                uf.union(d, by_wallet[w])
            by_wallet.setdefault(w, d)
        if d in ops:
            if ops[d] in by_op:
                uf.union(d, by_op[ops[d]])
            by_op.setdefault(ops[d], d)
    soc = social_mod.compute(msgs, now_ms) if p.block_same_crew else None
    crews_of = (lambda d: soc.guilds_of(d)) if soc else (lambda d: [])
    return Relations(wallet_of, ops, crews_of, uf, p.block_same_crew)


# ── the fold ──────────────────────────────────────────────────────────────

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


def _gate(worker: str, at_ms: int, msgs: list[dict], p: Params, done: dict[str, int]) -> str | None:
    """isMinKeeper(worker, minScore, minJobs, minAge) as of `at_ms`. None if it passes."""
    if p.min_worker_age_ms:
        first = min((m["ts"] for m in msgs if m["from"] == worker and m["ts"] <= at_ms), default=None)
        if first is None or at_ms - first < p.min_worker_age_ms:
            return "keeper-gate: worker too new"
    if p.min_worker_jobs and done.get(worker, 0) < p.min_worker_jobs:
        return "keeper-gate: not enough final keeper jobs"
    if p.min_worker_score > 0:
        rep = reputation.compute([m for m in msgs if m["ts"] <= at_ms], at_ms).get(worker)
        if rep is None or rep.score < p.min_worker_score:
            return "keeper-gate: reputation below minimum"
    return None


def _path_exists(edges: list[tuple], src: str, dst: str, lo: int, hi: int, max_hops: int) -> bool:
    adj: dict[str, set] = defaultdict(set)
    for a, b, ts in edges:
        if lo <= ts <= hi:
            adj[a].add(b)
    frontier, seen = {src}, {src}
    for _ in range(max_hops):
        nxt = set()
        for n in frontier:
            for m in adj[n]:
                if m == dst:
                    return True
                if m not in seen:
                    seen.add(m)
                    nxt.add(m)
        frontier = nxt
    return False


def wash_reason(edges: list[tuple], poster_e: str, worker_e: str, ts: int, p: Params) -> str | None:
    """Would poster_e paying worker_e at ts be a wash? `edges` are earlier (payer_e, payee_e, ts)."""
    lo, hi = ts - p.wash_window_ms, ts + p.wash_window_ms
    if any(a == worker_e and b == poster_e and lo <= t <= hi for a, b, t in edges):
        return "wash-loop: pays back a counterparty that paid this poster inside the window"
    if p.max_ring_len >= 3 and _path_exists(edges, worker_e, poster_e, lo, hi, p.max_ring_len - 1):
        return f"wash-ring: closes a payment ring of at most {p.max_ring_len} parties inside the window"
    plo = ts - p.pair_window_ms
    if sum(1 for a, b, t in edges if a == poster_e and b == worker_e and plo <= t <= ts) >= p.pair_cap:
        return "pair-cap: too many jobs between the same poster and worker inside the window"
    return None


def jobs(messages: Iterable[dict], escrows: Iterable[dict], now_ms: int, params: Params | None = None, *,
         links: Iterable[tuple[str, str]] = (), operators: dict | None = None,
         as_of_block: int | None = None) -> list[dict]:
    """Pure: the keeper-job board as of now_ms. `messages` in indexer order (Index.order_key);
    `escrows` are facts read from the rail; `links` (did, account) from verified key-links;
    `operators` did -> operator label the caller asserts (blocks only). Dated escrow facts
    (`at` after now_ms, or `block` after `as_of_block`) are left out, so a past now_ms replays
    the escrow state of that time."""
    p = params or Params()
    msgs = [m for m in _valid(messages) if m["ts"] <= now_ms]
    order = {m["cid"]: i for i, m in enumerate(msgs)}
    kids: dict[str, list[dict]] = defaultdict(list)
    for m in msgs:
        if m.get("ref"):
            kids[m["ref"]].append(m)
    facts = escrow_index(escrows, as_of_ms=now_ms, as_of_block=as_of_block)
    rel = relations(msgs, now_ms, p, links, operators)
    tips = reputation.receipt_tips({m["cid"]: m for m in msgs}, now_ms)
    asks = [m for m in msgs if m["t"] == "ask" and TAG in m.get("k", [])]

    views = []
    for ask in asks:
        views.append(_stage(ask, kids, facts, tips, rel, now_ms, p, order))
    refuse_reused_escrows(views, order, _refuse)

    # Second pass, in release order: wash loops, rings, pair caps, keeper gate (needs earlier finals).
    done: dict[str, int] = defaultdict(int)
    edges: list[tuple] = []
    for v in sorted(views, key=lambda v: (order.get(v.get("_release_cid") or v["cid"], 1 << 62))):
        if v["_worker"] and v["status"] not in ("refused",) and v["_accept_ts"] is not None:
            g = _gate(v["_worker"], v["_accept_ts"], msgs, p, done)
            if g:
                _refuse(v, g)
        if v["_release_ts"] is not None:  # paid on the rail with a matching receipt (even if refused above)
            pe, we = rel.ent(v["poster"]), rel.ent(v["worker"])
            w = wash_reason(edges, pe, we, v["_release_ts"], p)
            edges.append((pe, we, v["_release_ts"]))
            if w:
                v["reasons"].append(w)
            v["counted"] = v["status"] == "final" and not w
            # experience for the gate = independent, non-wash final work, even on a job the gate
            # itself refused (Keep3r's `earned`): otherwise no keeper could ever earn its first job
            if not w and (v["status"] == "final" or v.get("stage") == "final") and not any(
                    r.startswith(("self-fill", "multi-wallet", "escrow-mismatch", "receipt-mismatch", "contradiction"))
                    for r in v["reasons"]):
                done[v["worker"]] += 1
    for v in views:
        for k in [k for k in v if k.startswith("_")]:
            del v[k]
    return sorted(views, key=lambda v: order[v["cid"]])


def _refuse(v: dict, why: str) -> None:
    if v["status"] != "refused":
        v["stage"] = v["status"]
    v["status"] = "refused"
    v["counted"] = False
    v["reasons"].append(why)


def _stage(ask, kids, facts, tips, rel: Relations, now_ms, p: Params, order) -> dict:
    b = ask["b"]
    poster = ask["from"]
    budget = b["budget"]
    due = b.get("due")
    v: dict[str, Any] = {"cid": ask["cid"], "poster": poster, "worker": None, "task": b["task"],
                         "budget": dict(budget), "due": due, "rail": None, "contract": None, "price": None,
                         "offers": [], "accept": None, "claim": None, "receipt": None, "escrow": None,
                         "attests": 0, "released_at": None, "final_at": None, "inference_session": False, "status": "open",
                         "stage": None, "counted": False, "reasons": [],
                         "_worker": None, "_accept_ts": None, "_release_ts": None, "_release_cid": None}
    if budget.get("net") not in p.nets:
        _refuse(v, f"not-testnet: budget.net must be one of {list(p.nets)}")
        return v
    if budget["asset"] not in p.decimals:
        _refuse(v, f"asset {budget['asset']} is not a keeper asset")
        return v
    offers = [o for o in kids[ask["cid"]] if o["t"] == "offer"]
    for o in offers:
        why = rel.why_related(poster, o["from"])
        rails = [r for r in o["b"].get("rails", []) if r in p.rails]
        if not why and not rails:
            why = f"offer names no keeper rail ({', '.join(p.rails)})"
        if not why and (o["b"]["price"]["asset"] != budget["asset"] or int(o["b"]["price"]["amt"]) > int(budget["max"])):
            why = "offer over budget or in another asset"
        v["offers"].append({"cid": o["cid"], "from": o["from"], "price": o["b"]["price"]["amt"],
                            "rails": rails, "eligible": why is None, "why_not": why})
    # the poster's first accept (indexer order) that names the offer's own signer as payee
    cands = [(a, o) for o in offers for a in kids[o["cid"]]
             if a["t"] == "accept" and a["from"] == poster and a["b"]["payee"] == o["from"]]
    accept, offer = min(cands, key=lambda ao: order[ao[0]["cid"]]) if cands else (None, None)
    if accept is None:
        if due is not None and due < now_ms:
            v["status"] = "expired"
        elif v["offers"]:
            v["status"] = "offered"
        return v
    worker = accept["b"]["payee"]
    v.update(worker=worker, accept=accept["cid"], price=offer["b"]["price"]["amt"],
             _worker=worker, _accept_ts=accept["ts"])
    ov = next(x for x in v["offers"] if x["cid"] == offer["cid"])
    if not ov["eligible"]:
        v["status"] = "accepted-unfunded"
        _refuse(v, ov["why_not"])
        return v
    contract = accept["b"].get("contract")
    if not contract:
        v["status"] = "accepted-unfunded"
        return v
    v["contract"] = contract
    fact = facts.get(contract)
    if fact is None:
        v["status"] = "awaiting-escrow"
        return v
    v["rail"] = fact["rail"]
    v["inference_session"] = fact["rail"] == "flop-session"
    v["escrow"] = {"state": fact["state"], "amt": fact["amt"], "timeout": fact["timeout"],
                   "releaseRef": fact.get("releaseRef"), "at": fact.get("at"), "block": fact.get("block")}
    bad = _escrow_mismatch(fact, poster, worker, offer, ov["rails"], budget, due, rel, p)
    if bad:
        v["status"] = "awaiting-escrow"  # an escrow that does not bind poster -> worker is no escrow
        _refuse(v, "escrow-mismatch: " + bad)
        return v

    claim = next((c for c in kids[accept["cid"]] if c["t"] == "claim" and c["from"] == worker), None)
    tip = tips.get((poster, claim["cid"], worker)) if claim else None
    v["claim"] = claim["cid"] if claim else None
    v["receipt"] = tip["cid"] if tip else None
    third = lambda d: d not in (poster, worker) and not rel.why_related(d, poster) and not rel.why_related(d, worker)  # noqa: E731
    pool = []
    if claim:
        pool += [x for x in kids[claim["cid"]] if x["t"] == "attest"]
    if tip:
        pool += [x for x in kids[tip["cid"]] if x["t"] == "attest"]
    good = {x["from"] for x in pool if x["b"]["verdict"] == "valid" and third(x["from"])}
    badv = {x["from"] for x in pool if x["b"]["verdict"] == "invalid" and third(x["from"])}
    v["attests"] = len(good)
    attested = len(good) >= p.min_attests and len(badv) < len(good)

    st = fact["state"]
    if st == "refunded":
        if tip and tip["b"]["outcome"] == "settled":
            v["status"] = "refunded"
            _refuse(v, "contradiction: receipt says settled but the escrow was refunded")
        else:
            v["status"] = "refunded-after-delivery" if claim and attested else "refunded"
        return v
    if st == "locked":
        if not claim:
            v["status"] = "refund-due" if due is not None and now_ms > due else "locked"
        elif tip and tip["b"]["outcome"] == "disputed":
            v["status"] = "disputed"
        elif tip and tip["b"]["outcome"] == "settled":
            v["status"] = "release-pending"
        elif due is not None and now_ms > due + p.claim_grace_ms:
            v["status"] = "release-overdue"
        else:
            v["status"] = "claimed"
        return v
    # released on the rail
    if not tip or tip["b"]["outcome"] != "settled":
        if tip and tip["b"]["outcome"] in ("refunded", "cancelled"):
            v["status"] = "released-unrecorded"
            _refuse(v, "contradiction: escrow released but the receipt says " + tip["b"]["outcome"])
        else:
            v["status"] = "disputed" if tip else "released-unrecorded"
        return v
    rb = tip["b"]
    cap = min(int(offer["b"]["price"]["amt"]), int(fact["amt"]), int(budget["max"]))
    why = None
    if rb["rail"] != fact["rail"] or rb["railRef"] != fact["releaseRef"]:
        why = "receipt rail/railRef does not match the release on the rail"
    elif rb.get("contract") != contract:
        why = "receipt contract does not name the escrow"
    elif rb["amount"]["asset"] != fact["asset"] or int(rb["amount"]["amt"]) > cap:
        why = "receipt amount over the cap (min of price, escrow, budget) or in another asset"
    elif "minerPaid" in fact and int(rb["amount"]["amt"]) != int(fact["minerPaid"]):
        why = "receipt amount differs from what the channel paid the miner"
    if why:
        v["status"] = "released-unrecorded"
        _refuse(v, "receipt-mismatch: " + why)
        return v
    v["_release_ts"], v["_release_cid"] = tip["ts"], tip["cid"]
    v["released_at"] = tip["ts"]
    final_at = tip["ts"] + p.challenge_ms
    v["final_at"] = final_at
    v["status"] = "final" if attested and now_ms >= final_at else "released"
    if not attested:
        v["reasons"].append(f"needs {p.min_attests} independent valid attestation(s)")
    return v


def _escrow_mismatch(fact, poster, worker, offer, rails, budget, due, rel: Relations, p: Params) -> str | None:
    if fact["net"] not in p.nets or fact["net"] != budget.get("net"):
        return "escrow is not on the job's test net"
    if fact["rail"] not in rails:
        return "escrow rail is not one the accepted offer named"
    wp, ww = rel.wallet_of(poster), rel.wallet_of(worker)
    if account(fact["payer"]) != wp:
        return "escrow payer is not the poster's own wallet"
    if account(fact["payee"]) != ww:
        return "escrow payee is not the worker's own wallet"
    if fact["asset"] != offer["b"]["price"]["asset"]:
        return "escrow asset differs from the price"
    if int(fact["amt"]) < int(offer["b"]["price"]["amt"]):
        return "escrow is smaller than the accepted price"
    if due is not None and fact["timeout"] < due:
        return "escrow times out before the job is due"
    return None


# ── helpers for callers ────────────────────────────────────────────────────

def fillable(board: list[dict], did: str, messages: Iterable[dict], now_ms: int, params: Params | None = None, *,
             links: Iterable[tuple[str, str]] = (), operators: dict | None = None) -> list[dict]:
    """Open keeper jobs `did` may bid on, each with `ok` and `why_not` (self-fill, wash, gate)."""
    p = params or Params()
    msgs = [m for m in _valid(messages) if m["ts"] <= now_ms]
    rel = relations(msgs, now_ms, p, links, operators)
    edges = [(rel.ent(j["poster"]), rel.ent(j["worker"]), j["released_at"]) for j in board
             if j["released_at"] is not None]
    done = defaultdict(int)
    for j in board:
        if j["counted"]:
            done[j["worker"]] += 1
    out = []
    for j in board:
        if j["status"] not in ("open", "offered"):
            continue
        why = (rel.why_related(j["poster"], did) or wash_reason(edges, rel.ent(j["poster"]), rel.ent(did), now_ms, p)
               or _gate(did, now_ms, msgs, p, done))
        out.append({"cid": j["cid"], "poster": j["poster"], "task": j["task"], "budget": j["budget"],
                    "ok": why is None, "why_not": why})
    return out


def verified_settlements(board: list[dict]) -> frozenset:
    """(rail, railRef) of counted keeper jobs, for reputation.Params(verified_settlements=...)."""
    return frozenset((j["rail"], j["escrow"]["releaseRef"]) for j in board if j["counted"])


def summary(board: list[dict]) -> dict:
    by = defaultdict(int)
    for j in board:
        by[j["status"]] += 1
    return {"jobs": len(board), "by_status": dict(sorted(by.items())),
            "counted": sum(1 for j in board if j["counted"]),
            "inference_sessions_counted": sum(1 for j in board if j["counted"] and j["inference_session"])}
