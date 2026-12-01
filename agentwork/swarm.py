"""Swarm jobs: a coordinator splits one ask across workers paid on hasStation escrow.

Spec: docs/SWARM_JOBS.md. No wire change: a swarm is an ordinary `ask` tagged
`k: ["swarm"]`. Child asks link to the parent with envelope `att=[parent cid]`.
Each child is a keeper-style job whose escrow rides on `flop-htlc` (hasStation
typed escrow: open / approve / satisfy / refund). The default policy is
`And[Hash, Sig(coordinator)]`. Compute channels stay agent-to-miner and are not
used to pay workers.

    parent ask(k=swarm, budget.net=flop-testnet)
      [optional] coordinator offer -> client accept(payee=coordinator)
      child asks (k=swarm, att=[parent cid]), posted by the coordinator
      -> worker offer(rails=[flop-htlc]) -> coordinator accept(payee, contract)
      -> openEscrow And[Hash, Sig(coordinator)]
      -> claim -> approveEscrow + receipt (amount = accepted price) -> satisfyEscrow
      -> attest, challenge window, final

The parent is final when the required children are final (self-split), and in
marketplace mode when the client also receipts the coordinator.

Nesting: an accepted child's worker may split it again. A grandchild ask lists the
child ask cid in `att` and is posted by that worker, who is the sub-coordinator. Its
budget is the child's accepted price, and its escrow is paid from the worker's own
wallet. Depth is capped by `Params.max_depth`. Each nested child is staged and
counted on its own; the child row carries a `subtree` roll-up.

This module is a pure fold, like keeper.py. It never holds a key, never signs,
never fetches and never moves funds. Escrow state comes in as *swarm-escrow
facts* the caller read from the rail itself; `check_escrow` validates them
fail-closed.

Rules enforced (each refusal names its reason):
* children link only through envelope `att` containing the parent ask cid;
* child asks are posted by the coordinator;
* budget conservation: accepted child prices sum to at most `budget.max`;
* non-custodial: escrow payer is the coordinator's own wallet, payee the worker's;
* one wallet per participant, no self-fill, no wash loops (via keeper.relations);
* receipt amount must equal the accepted price;
* nested asks are posted by the parent child's accepted worker, after the accept, within
  `max_depth`, and their accepted prices sum to at most that child's accepted price;
* released escrows must show the coordinator's approval (the Sig leaf);
* Testnet only: `budget.net` and every fact must name an allowed net (`flop-testnet`).
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import codec, keeper, keylink, reputation

DAY_MS = 86_400_000
TAG = "swarm"
FACT_V = "agentwork.swarm-escrow/1"
RAIL = "flop-htlc"
RAILS = (RAIL,)
ESCROW_STATES = ("locked", "released", "refunded")
MAX_DEPTH = 8  # hard ceiling for Params.max_depth
_HEX32 = re.compile(r"^0x[0-9a-f]{64}$")
_DEC = re.compile(r"^(0|[1-9][0-9]{0,77})$")

# Parent statuses. "refused" keeps the underlying stage in `stage`.
PARENT_STATUSES = ("open", "offered", "splitting", "in-progress", "expired", "incomplete",
                   "disputed", "released", "final", "refused")
# Child statuses extend the keeper set with approval-gated release.
CHILD_STATUSES = ("open", "offered", "expired", "accepted-unfunded", "awaiting-escrow", "locked",
                  "refund-due", "claimed", "awaiting-approval", "approved", "release-overdue",
                  "release-pending", "disputed", "released-unrecorded", "released", "final",
                  "refunded", "refunded-after-delivery", "refused")


class SwarmError(ValueError):
    """A malformed swarm-escrow fact or a contradictory escrow history."""


@dataclass(frozen=True)
class Params:
    decimals: dict = field(default_factory=lambda: {"FLOP": 18})
    nets: tuple = ("flop-testnet",)
    rails: tuple = RAILS
    challenge_ms: int = DAY_MS
    claim_grace_ms: int = DAY_MS
    wash_window_ms: int = 7 * DAY_MS
    max_ring_len: int = 3
    pair_window_ms: int = 7 * DAY_MS
    pair_cap: int = 3
    min_worker_score: float = 0.0
    min_worker_age_ms: int = 0
    min_worker_jobs: int = 0
    min_attests: int = 1
    block_same_crew: bool = True
    max_depth: int = 3            # nested child levels below the parent (1 = children only, as in v0)

    def __post_init__(self):
        def pos_int(v):
            return isinstance(v, int) and not isinstance(v, bool) and v >= 0
        for k in ("challenge_ms", "claim_grace_ms", "wash_window_ms", "pair_window_ms",
                  "min_worker_age_ms", "min_worker_jobs"):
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
        if not self.nets or any(not isinstance(n, str) or n not in keylink.NETS or n.endswith("mainnet")
                                for n in self.nets):
            raise ValueError(f"Params.nets must be non-empty and name only test nets from {keylink.NETS}")
        if not self.rails or any(r != RAIL for r in self.rails):
            raise ValueError(f"Params.rails must be a non-empty subset of {RAILS} (workers are paid on {RAIL})")
        if not isinstance(self.block_same_crew, bool):
            raise ValueError("Params.block_same_crew must be a bool")
        if not pos_int(self.max_depth) or not 1 <= self.max_depth <= MAX_DEPTH:
            raise ValueError(f"Params.max_depth must be an int in 1..{MAX_DEPTH}, got {self.max_depth!r}")

    def keeper(self) -> keeper.Params:
        """Keeper knobs used for relations, wash, and isMinKeeper-style gates."""
        return keeper.Params(
            decimals=dict(self.decimals), nets=self.nets, rails=keeper.RAILS,
            challenge_ms=self.challenge_ms, claim_grace_ms=self.claim_grace_ms,
            wash_window_ms=self.wash_window_ms, max_ring_len=self.max_ring_len,
            pair_window_ms=self.pair_window_ms, pair_cap=self.pair_cap,
            min_worker_score=self.min_worker_score, min_worker_age_ms=self.min_worker_age_ms,
            min_worker_jobs=self.min_worker_jobs, min_attests=self.min_attests,
            block_same_crew=self.block_same_crew,
        )


# ── escrow facts ──────────────────────────────────────────────────────────

def _account(x: str) -> str:
    try:
        return keeper.account(x)
    except keeper.KeeperError as e:
        raise SwarmError(str(e)) from None


def check_policy(policy: Any, coordinator_account: str) -> dict:
    """The v0 policy is exactly And[Hash(h), Sig(coordinator)]. Fail closed otherwise."""
    if not isinstance(policy, dict):
        raise SwarmError("policy must be an object")
    if set(policy) != {"combinator", "clauses"}:
        raise SwarmError("policy: only combinator and clauses are allowed")
    if policy["combinator"] != "And":
        raise SwarmError("policy: combinator must be And")
    clauses = policy["clauses"]
    if not isinstance(clauses, list) or len(clauses) != 2:
        raise SwarmError("policy: clauses must be exactly [Hash, Sig] (either order)")
    kinds = []
    hash_val = sig_val = None
    for c in clauses:
        if not isinstance(c, dict) or len(c) != 1:
            raise SwarmError("policy: each clause is one {Hash|Sig: value} object")
        (kind, val), = c.items()
        kinds.append(kind)
        if kind == "Hash":
            if not isinstance(val, str) or not _HEX32.fullmatch(val):
                raise SwarmError("policy: Hash must be 0x + 64 lowercase hex")
            hash_val = val
        elif kind == "Sig":
            if not isinstance(val, str):
                raise SwarmError("policy: Sig must be an account string")
            sig_val = _account(val)
        else:
            raise SwarmError(f"policy: unknown clause {kind!r}")
    if sorted(kinds) != ["Hash", "Sig"]:
        raise SwarmError("policy: clauses must be Hash and Sig, one of each")
    if sig_val != _account(coordinator_account):
        raise SwarmError("policy: Sig is not the coordinator's wallet")
    return {"combinator": "And", "clauses": [{"Hash": hash_val}, {"Sig": sig_val}]}


def check_escrow(f: Any) -> dict:
    """Validate one swarm-escrow fact (fail closed: unknown or missing fields raise SwarmError).

    {"v": "agentwork.swarm-escrow/1", "net": "flop-testnet", "rail": "flop-htlc",
     "ref": 0x+64 hex (= accept.contract), "payer": account, "payee": account,
     "asset": "FLOP", "amt": base units, "timeout": unix ms,
     "state": "locked"|"released"|"refunded",
     "policy": {"combinator": "And", "clauses": [{"Hash": "0x…"}, {"Sig": "<coordinator account>"}]},
     "approvals": [accounts that called approveEscrow] (optional, default empty),
     "releaseRef": tx hash (required iff released, <=128 chars),
     "at": unix ms block time of the read (optional), "block": block number of the read (optional)}

    A dated fact only applies to a board folded at or after it (see escrow_index).
    """
    if not isinstance(f, dict):
        raise SwarmError("escrow fact must be an object")
    req = {"v", "net", "rail", "ref", "payer", "payee", "asset", "amt", "timeout", "state", "policy"}
    opt = {"releaseRef", "approvals", *keeper.DATING}
    unknown = set(f) - req - opt
    if unknown:
        raise SwarmError(f"escrow fact: unknown field(s) {sorted(unknown)}")
    missing = req - set(f)
    if missing:
        raise SwarmError(f"escrow fact: missing field(s) {sorted(missing)}")
    if f["v"] != FACT_V:
        raise SwarmError(f"escrow fact: v must be {FACT_V}")
    if f["net"] not in keylink.NETS:
        raise SwarmError(f"escrow fact: net must be one of {keylink.NETS}")
    if f["rail"] != RAIL:
        raise SwarmError(f"escrow fact: rail must be {RAIL} (compute channels are not a worker payment rail)")
    if not isinstance(f["ref"], str) or not _HEX32.fullmatch(f["ref"]):
        raise SwarmError("escrow fact: ref must be 0x + 64 lowercase hex")
    for k in ("payer", "payee"):
        if not isinstance(f[k], str):
            raise SwarmError(f"escrow fact: {k} must be an account string")
        _account(f[k])
    if not isinstance(f["asset"], str) or not codec.ASSET_RE.fullmatch(f["asset"]):
        raise SwarmError("escrow fact: bad asset")
    if not isinstance(f["amt"], str) or not _DEC.fullmatch(f["amt"]) or int(f["amt"]) <= 0:
        raise SwarmError("escrow fact: amt must be a decimal string in base units > 0")
    t = f["timeout"]
    if isinstance(t, bool) or not isinstance(t, int) or not 0 < t <= codec.MAX_SAFE_INT:
        raise SwarmError("escrow fact: timeout must be unix ms")
    if f["state"] not in ESCROW_STATES:
        raise SwarmError(f"escrow fact: state must be one of {ESCROW_STATES}")
    if f["state"] == "released":
        r = f.get("releaseRef")
        if not isinstance(r, str) or not r.strip() or len(r) > 128:
            raise SwarmError("escrow fact: a released escrow needs releaseRef (1..128 chars)")
    elif "releaseRef" in f:
        raise SwarmError("escrow fact: releaseRef only on a released escrow")
    keeper.check_dating(f, SwarmError)
    approvals = f.get("approvals", [])
    if not isinstance(approvals, list) or not all(isinstance(a, str) for a in approvals):
        raise SwarmError("escrow fact: approvals must be a list of account strings")
    # Policy is checked against the payer (the coordinator) once we know the job;
    # here we only check the shape and that Sig is some account. The job fold
    # re-checks Sig against the coordinator.
    if not isinstance(f["policy"], dict):
        raise SwarmError("escrow fact: policy must be an object")
    check_policy(f["policy"], _sig_in_policy(f["policy"]))
    out = dict(f)
    out["approvals"] = [_account(a) for a in approvals]
    return out


def _sig_in_policy(policy: dict) -> str:
    clauses = policy.get("clauses") if isinstance(policy, dict) else None
    if not isinstance(clauses, list):
        raise SwarmError("policy: clauses must be exactly [Hash, Sig] (either order)")
    for c in clauses:
        if isinstance(c, dict) and "Sig" in c:
            return c["Sig"]
    raise SwarmError("policy: clauses must be Hash and Sig, one of each")


def _merge_approvals(out: dict, group: list[dict], pick: list[dict]) -> None:
    """approveEscrow only adds: the approvals are the union over every fact read for the escrow."""
    out["approvals"] = sorted({a for f in group for a in f.get("approvals") or []})


def escrow_index(facts: Iterable[dict], *, as_of_ms: int | None = None,
                 as_of_block: int | None = None) -> dict[str, dict]:
    """ref -> fact. Two facts for one ref must agree (locked -> released or locked -> refunded).

    A later locked fact never replaces a terminal released or refunded state.
    Fact order is not a clock, so [released, locked] must fold the same as
    [locked, released]. The fold is a function of the *set* of facts
    (keeper.fold_escrows): terminal states win, approvals are the union, and two
    terminal facts must agree. Dated facts (`at` after as_of_ms, or `block` after
    as_of_block) are left out, so swarms() at a past now_ms replays the escrow
    state of that time.
    """
    try:
        return keeper.fold_escrows(facts, check_escrow, SwarmError, volatile=("approvals",),
                                   merge=_merge_approvals, as_of_ms=as_of_ms, as_of_block=as_of_block)
    except keeper.KeeperError as e:
        raise SwarmError(str(e)) from None


# ── board ─────────────────────────────────────────────────────────────────

def _valid(messages: Iterable[dict]) -> list[dict]:
    return keeper._valid(messages)


def _refuse(v: dict, why: str) -> None:
    if v["status"] != "refused":
        v["stage"] = v["status"]
    v["status"] = "refused"
    v["counted"] = False
    v["reasons"].append(why)


def _is_swarm_ask(m: dict) -> bool:
    return m["t"] == "ask" and TAG in m.get("k", [])


def _parent_cid(ask: dict, swarm_ids: set[str]) -> str | None:
    """The parent this child attaches to: the first `att` cid that is a swarm ask, if any."""
    for cid in ask.get("att") or []:
        if cid in swarm_ids:
            return cid
    return None


def swarms(messages: Iterable[dict], escrows: Iterable[dict], now_ms: int, params: Params | None = None, *,
           links: Iterable[tuple[str, str]] = (), operators: dict | None = None,
           as_of_block: int | None = None) -> list[dict]:
    """Pure: the swarm board (top-level parents, each with nested children) as of now_ms.

    Messages after now_ms and dated escrow facts after now_ms (or after `as_of_block`)
    are left out, so a past now_ms replays the board of that time."""
    p = params or Params()
    kp = p.keeper()
    msgs = [m for m in _valid(messages) if m["ts"] <= now_ms]
    order = {m["cid"]: i for i, m in enumerate(msgs)}
    kids: dict[str, list[dict]] = defaultdict(list)
    for m in msgs:
        if m.get("ref"):
            kids[m["ref"]].append(m)
    facts = escrow_index(escrows, as_of_ms=now_ms, as_of_block=as_of_block)
    rel = keeper.relations(msgs, now_ms, kp, links, operators)
    tips = reputation.receipt_tips({m["cid"]: m for m in msgs}, now_ms)
    asks = [m for m in msgs if _is_swarm_ask(m)]
    swarm_ids = {a["cid"] for a in asks}
    children_of: dict[str, list[dict]] = defaultdict(list)
    for a in asks:
        parent = _parent_cid(a, swarm_ids)
        if parent:
            children_of[parent].append(a)

    views = []
    for ask in asks:
        if _parent_cid(ask, swarm_ids):
            continue  # nested asks appear under their parent
        # Each ask has one parent, so the tree under a top-level ask has no cycles; an
        # `att` cycle (impossible with content-addressed cids) has no root and is skipped.
        views.append(_stage_parent(ask, children_of, kids, facts, tips, rel, now_ms, p, kp, order, swarm_ids))

    # Wash / gate over all accepted children (every depth) in release order, then roll up.
    done: dict[str, int] = defaultdict(int)
    edges: list[tuple] = []
    child_rows = [ch for v in views for ch in walk(v["children"])]
    keeper.refuse_reused_escrows(child_rows, order, _refuse)
    for ch in sorted(child_rows, key=lambda c: (order.get(c.get("_release_cid") or c["cid"], 1 << 62))):
        if ch.get("_worker") and ch["status"] != "refused" and ch.get("_accept_ts") is not None:
            g = keeper._gate(ch["_worker"], ch["_accept_ts"], msgs, kp, done)
            if g:
                _refuse(ch, g)
        if ch.get("_release_ts") is not None:
            pe, we = rel.ent(ch["coordinator"]), rel.ent(ch["worker"])
            w = keeper.wash_reason(edges, pe, we, ch["_release_ts"], kp)
            edges.append((pe, we, ch["_release_ts"]))
            if w:
                ch["reasons"].append(w)
            ch["counted"] = ch["status"] == "final" and not w
        if ch["counted"]:
            done[ch["worker"]] += 1
        for k in ("_worker", "_accept_ts", "_release_ts", "_release_cid"):
            ch.pop(k, None)

    for v in views:
        for ch in v["children"]:
            _roll_up_subtree(ch, now_ms, p)
        _roll_up(v, now_ms, p, tips=tips, kids=kids, rel=rel,
                 client=v["client"], coordinator=v["coordinator"])
        for k in ("_coordinator", "_accept_ts", "_release_ts", "_release_cid"):
            v.pop(k, None)
    return sorted(views, key=lambda v: order[v["cid"]])


def _stage_parent(ask, children_of, kids, facts, tips, rel: keeper.Relations, now_ms, p: Params,
                  kp: keeper.Params, order, swarm_ids: set[str]) -> dict:
    b = ask["b"]
    client = ask["from"]
    budget = b["budget"]
    due = b.get("due")
    v: dict[str, Any] = {"cid": ask["cid"], "kind": "parent", "mode": "self-split", "client": client,
                         "coordinator": None, "task": b["task"], "budget": dict(budget), "due": due,
                         "budget_used": "0", "accept": None, "receipt": None, "attests": 0,
                         "released_at": None, "final_at": None, "children": [],
                         "status": "open", "stage": None, "counted": False, "reasons": [],
                         "_coordinator": None, "_accept_ts": None, "_release_ts": None, "_release_cid": None}
    if budget.get("net") not in p.nets:
        _refuse(v, f"not-testnet: budget.net must be one of {list(p.nets)}")
        return v
    if budget["asset"] not in p.decimals:
        _refuse(v, f"asset {budget['asset']} is not a swarm asset")
        return v

    offers = [o for o in kids[ask["cid"]] if o["t"] == "offer"]
    coord_offers = []
    for o in offers:
        why = rel.why_related(client, o["from"])
        rails = [r for r in o["b"].get("rails", []) if r in p.rails or r == RAIL]
        if not why and o["from"] == client:
            why = None  # self-offer is just self-split
        if not why and o["from"] != client and not rails and o["b"].get("rails"):
            # A coordinator offer may name flop-htlc (the swarm rail) or omit rails.
            pass
        if not why and o["from"] != client and (
                o["b"]["price"]["asset"] != budget["asset"] or int(o["b"]["price"]["amt"]) > int(budget["max"])):
            why = "offer over budget or in another asset"
        coord_offers.append({"cid": o["cid"], "from": o["from"], "price": o["b"]["price"]["amt"],
                             "eligible": why is None, "why_not": why})
    v["offers"] = coord_offers

    cands = [(a, o) for o in offers for a in kids[o["cid"]]
             if a["t"] == "accept" and a["from"] == client and a["b"]["payee"] == o["from"]]
    accept, offer = min(cands, key=lambda ao: order[ao[0]["cid"]]) if cands else (None, None)

    child_asks = children_of.get(ask["cid"], [])
    # Coordinator: accepted payee if any, else the parent asker when they posted children (self-split).
    if accept is not None and accept["b"]["payee"] != client:
        coordinator = accept["b"]["payee"]
        ov = next(x for x in coord_offers if x["cid"] == offer["cid"])
        v.update(mode="marketplace", coordinator=coordinator, accept=accept["cid"],
                 price=offer["b"]["price"]["amt"], _coordinator=coordinator, _accept_ts=accept["ts"])
        if not ov["eligible"]:
            _refuse(v, ov["why_not"])
            return v
    else:
        coordinator = client
        v.update(mode="self-split", coordinator=coordinator, _coordinator=coordinator)
        if accept is None and not child_asks:
            if due is not None and due < now_ms:
                v["status"] = "expired"
            elif coord_offers:
                v["status"] = "offered"
            return v

    # Stage children posted by this coordinator (others are ignored as not part of the swarm).
    used = 0
    seen = {ask["cid"]}
    for ch_ask in sorted(child_asks, key=lambda a: order[a["cid"]]):
        if ch_ask["cid"] in seen:
            continue
        seen.add(ch_ask["cid"])
        ch = _stage_child(ch_ask, coordinator, budget, used, kids, facts, tips, rel, now_ms, p, kp, order,
                          parent=ask["cid"], depth=1)
        used += _reserved(ch)
        _stage_nested(ch, children_of, kids, facts, tips, rel, now_ms, p, kp, order, seen)
        v["children"].append(ch)
    v["budget_used"] = str(used)
    if used > int(budget["max"]):
        v["reasons"].append("budget-exceeded: accepted child prices sum to more than budget.max")
    v["status"] = "splitting" if not v["children"] else "in-progress"
    return v


def _reserved(ch: dict) -> int:
    """Budget an accepted child reserves (none if it was rejected as over-budget or unfunded)."""
    if (ch.get("accept") and ch.get("price") and ch["status"] != "accepted-unfunded"
            and not any("would exceed the parent budget" in r for r in ch["reasons"])):
        return int(ch["price"])
    return 0


def walk(children: list[dict]) -> Iterable[dict]:
    """Every child row at every depth, parents before their own children (pre-order)."""
    for ch in children:
        yield ch
        yield from walk(ch.get("children") or [])


def _new_child(ask: dict, coordinator: str | None, parent: str, depth: int) -> dict:
    b = ask["b"]
    return {"cid": ask["cid"], "kind": "child", "parent": parent, "depth": depth,
            "coordinator": coordinator, "poster": ask["from"], "worker": None, "task": b["task"],
            "budget": dict(b["budget"]), "due": b.get("due"), "rail": None, "contract": None, "price": None,
            "offers": [], "accept": None, "claim": None, "receipt": None, "escrow": None,
            "policy": None, "approvals": [], "attests": 0, "released_at": None, "final_at": None,
            "status": "open", "stage": None, "counted": False, "reasons": [], "children": [],
            "_worker": None, "_accept_ts": None, "_release_ts": None, "_release_cid": None}


def _stage_nested(ch: dict, children_of, kids, facts, tips, rel: keeper.Relations, now_ms, p: Params,
                  kp: keeper.Params, order, seen: set) -> None:
    """Stage asks nested under child `ch` (att = ch's cid), recursively, up to p.max_depth.

    The sub-coordinator is ch's accepted worker; the sub-budget is ch's accepted price.
    `seen` guards against staging any ask twice (cycle and diamond protection)."""
    subs = [a for a in sorted(children_of.get(ch["cid"], []), key=lambda a: order[a["cid"]])
            if a["cid"] not in seen]
    if not subs:
        return
    depth = ch["depth"] + 1
    worker = ch.get("_worker")
    if depth > p.max_depth:
        why = f"nesting-too-deep: max_depth is {p.max_depth}"
    elif ch["status"] == "refused":
        why = "nested-parent-refused: the child this ask splits was refused"
    elif not worker or not ch.get("price") or ch["status"] == "accepted-unfunded" or _reserved(ch) == 0:
        why = "nested-parent-unassigned: a nested ask needs its parent child accepted (its worker splits it)"
    else:
        why = None
    sub_budget = {"asset": ch["budget"]["asset"], "net": ch["budget"].get("net"), "max": ch["price"]}
    used = 0
    for a in subs:
        if a["cid"] in seen:
            continue  # listed twice, or staged elsewhere already
        seen.add(a["cid"])
        if why is None and a["ts"] < ch["_accept_ts"]:
            g = _new_child(a, worker, ch["cid"], depth)
            _refuse(g, "nested-before-accept: posted before its parent child was accepted")
        elif why is None:
            g = _stage_child(a, worker, sub_budget, used, kids, facts, tips, rel, now_ms, p, kp, order,
                             parent=ch["cid"], depth=depth)
            used += _reserved(g)
            _stage_nested(g, children_of, kids, facts, tips, rel, now_ms, p, kp, order, seen)
        else:
            g = _new_child(a, worker, ch["cid"], depth)
            _refuse(g, why)
            # Its own nested asks are not staged; mark them seen so they never surface elsewhere.
            stack = [a["cid"]]
            while stack:
                for x in children_of.get(stack.pop(), []):
                    if x["cid"] not in seen:
                        seen.add(x["cid"])
                        stack.append(x["cid"])
        ch["children"].append(g)
    ch["budget_used"] = str(used)


def _roll_up_subtree(ch: dict, now_ms: int, p: Params) -> None:
    """Bottom-up: a child with nested children gets `subtree`, a self-split roll-up of them.

    The subtree does not gate the child's own release: the coordinator approves the child's
    deliverable. It tells readers whether the work the worker split out also finished."""
    for g in ch.get("children") or []:
        _roll_up_subtree(g, now_ms, p)
    if not ch.get("children"):
        return
    pv = {"status": "in-progress", "mode": "self-split", "children": ch["children"], "due": ch["due"],
          "reasons": [], "counted": False, "final_at": None, "released_at": None}
    _roll_up(pv, now_ms, p)
    ch["subtree"] = {"status": pv["status"], "counted": pv["counted"], "final_at": pv["final_at"],
                     "released_at": pv["released_at"], "budget_used": ch.get("budget_used", "0"),
                     "reasons": pv["reasons"]}


def _stage_child(ask, coordinator: str, parent_budget: dict, used: int, kids, facts, tips,
                 rel: keeper.Relations, now_ms, p: Params, kp: keeper.Params, order, *,
                 parent: str, depth: int = 1) -> dict:
    b = ask["b"]
    due = b.get("due")
    budget = b["budget"]
    v = _new_child(ask, coordinator, parent, depth)
    if ask["from"] != coordinator:
        _refuse(v, "child-asker: child asks must be posted by the coordinator")
        return v
    if budget.get("net") not in p.nets or budget.get("net") != parent_budget.get("net"):
        _refuse(v, f"not-testnet: child budget.net must match the parent and be one of {list(p.nets)}")
        return v
    if budget["asset"] != parent_budget["asset"]:
        _refuse(v, "child asset differs from the parent budget")
        return v

    offers = [o for o in kids[ask["cid"]] if o["t"] == "offer"]
    for o in offers:
        why = rel.why_related(coordinator, o["from"])
        rails = [r for r in o["b"].get("rails", []) if r in p.rails]
        if not why and not rails:
            why = f"offer names no swarm rail ({', '.join(p.rails)})"
        price = int(o["b"]["price"]["amt"])
        if not why and (o["b"]["price"]["asset"] != budget["asset"] or price > int(budget["max"])):
            why = "offer over child budget or in another asset"
        if not why and used + price > int(parent_budget["max"]):
            why = "offer would exceed the parent budget.max"
        v["offers"].append({"cid": o["cid"], "from": o["from"], "price": o["b"]["price"]["amt"],
                            "rails": rails, "eligible": why is None, "why_not": why})
    cands = [(a, o) for o in offers for a in kids[o["cid"]]
             if a["t"] == "accept" and a["from"] == coordinator and a["b"]["payee"] == o["from"]]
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
    try:
        pol = check_policy(fact["policy"], rel.wallet_of(coordinator) or fact["payer"])
    except SwarmError as e:
        v["status"] = "awaiting-escrow"
        _refuse(v, "escrow-mismatch: " + str(e))
        return v
    v["policy"] = pol
    v["approvals"] = list(fact.get("approvals") or [])
    v["escrow"] = {"state": fact["state"], "amt": fact["amt"], "timeout": fact["timeout"],
                   "releaseRef": fact.get("releaseRef"), "at": fact.get("at"), "block": fact.get("block")}
    bad = _escrow_mismatch(fact, coordinator, worker, offer, ov["rails"], budget, due, rel, p, parent_budget)
    if bad:
        v["status"] = "awaiting-escrow"
        _refuse(v, "escrow-mismatch: " + bad)
        return v

    claim = next((c for c in kids[accept["cid"]] if c["t"] == "claim" and c["from"] == worker), None)
    tip = tips.get((coordinator, claim["cid"], worker)) if claim else None
    v["claim"] = claim["cid"] if claim else None
    v["receipt"] = tip["cid"] if tip else None
    def third(d):
        return (d not in (coordinator, worker)
                and not rel.why_related(d, coordinator) and not rel.why_related(d, worker))
    pool = []
    if claim:
        pool += [x for x in kids[claim["cid"]] if x["t"] == "attest"]
    if tip:
        pool += [x for x in kids[tip["cid"]] if x["t"] == "attest"]
    good = {x["from"] for x in pool if x["b"]["verdict"] == "valid" and third(x["from"])}
    badv = {x["from"] for x in pool if x["b"]["verdict"] == "invalid" and third(x["from"])}
    v["attests"] = len(good)
    attested = len(good) >= p.min_attests and len(badv) < len(good)
    coord_acct = rel.wallet_of(coordinator)
    approved = coord_acct is not None and coord_acct in v["approvals"]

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
        elif not approved:
            v["status"] = ("release-overdue" if due is not None and now_ms > due + p.claim_grace_ms
                           else "awaiting-approval")
        elif tip and tip["b"]["outcome"] == "settled":
            v["status"] = "release-pending"
        elif due is not None and now_ms > due + p.claim_grace_ms:
            v["status"] = "release-overdue"
        else:
            v["status"] = "approved"
        return v
    # released on the rail
    if not approved:
        v["status"] = "released-unrecorded"
        _refuse(v, "escrow-mismatch: escrow released without coordinator approval")
        return v
    if not tip or tip["b"]["outcome"] != "settled":
        if tip and tip["b"]["outcome"] in ("refunded", "cancelled"):
            v["status"] = "released-unrecorded"
            _refuse(v, "contradiction: escrow released but the receipt says " + tip["b"]["outcome"])
        else:
            v["status"] = "disputed" if tip else "released-unrecorded"
        return v
    rb = tip["b"]
    why = None
    if rb["rail"] != fact["rail"] or rb["railRef"] != fact["releaseRef"]:
        why = "receipt rail/railRef does not match the release on the rail"
    elif rb.get("contract") != contract:
        why = "receipt contract does not name the escrow"
    elif rb["amount"]["asset"] != fact["asset"]:
        why = "receipt asset differs from the escrow"
    elif int(rb["amount"]["amt"]) != int(offer["b"]["price"]["amt"]):
        why = "receipt amount must equal the accepted price"
    elif int(offer["b"]["price"]["amt"]) > min(int(fact["amt"]), int(budget["max"])):
        why = "accepted price exceeds escrow or child budget"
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


def _escrow_mismatch(fact, coordinator, worker, offer, rails, budget, due, rel: keeper.Relations,
                     p: Params, parent_budget: dict) -> str | None:
    if fact["net"] not in p.nets or fact["net"] != budget.get("net"):
        return "escrow is not on the job's test net"
    if fact["rail"] not in rails:
        return "escrow rail is not one the accepted offer named"
    wp, ww = rel.wallet_of(coordinator), rel.wallet_of(worker)
    if wp is None:
        return "coordinator has no single wallet (multi-wallet)"
    if ww is None:
        return "worker has no single wallet (multi-wallet)"
    if _account(fact["payer"]) != wp:
        return "escrow payer is not the coordinator's own wallet"
    if _account(fact["payee"]) != ww:
        return "escrow payee is not the worker's own wallet"
    if fact["asset"] != offer["b"]["price"]["asset"]:
        return "escrow asset differs from the price"
    if int(fact["amt"]) < int(offer["b"]["price"]["amt"]):
        return "escrow is smaller than the accepted price"
    if due is not None and fact["timeout"] < due:
        return "escrow times out before the job is due"
    try:
        check_policy(fact["policy"], wp)
    except SwarmError as e:
        return str(e)
    return None


def _roll_up(v: dict, now_ms: int, p: Params, *, tips=None, kids=None, rel=None,
             client=None, coordinator=None) -> None:
    """Set parent status/counted from children (and, in marketplace mode, the parent receipt)."""
    if v["status"] == "refused":
        v["counted"] = False
        return
    children = v["children"]
    if not children:
        if v["status"] in ("open", "offered", "expired"):
            return
        v["status"] = "splitting"
        v["counted"] = False
        return

    accepted = [c for c in children if c.get("accept")]
    terminal = {"final", "refunded", "refunded-after-delivery", "refused", "expired", "disputed"}
    in_flight = [c for c in accepted if c["status"] not in terminal]
    finals = [c for c in accepted if c["status"] == "final" and c.get("counted")]
    refunded = [c for c in accepted if c["status"] in ("refunded", "refunded-after-delivery")]

    if in_flight or any(c["status"] in ("open", "offered", "locked", "claimed", "awaiting-approval",
                                        "approved", "awaiting-escrow", "accepted-unfunded",
                                        "release-pending", "release-overdue", "released")
                        for c in children):
        v["status"] = "in-progress"
        v["counted"] = False
        return

    if not accepted:
        due = v.get("due")
        v["status"] = "expired" if due is not None and due < now_ms else "splitting"
        v["counted"] = False
        return

    if refunded and not finals:
        v["status"] = "incomplete"
        v["counted"] = False
        v["reasons"].append("no child finished: accepted work was refunded or refused")
        return
    if any(c["status"] not in ("final",) or not c.get("counted") for c in accepted if c["status"] != "refused"):
        # refunded accepted children mean the parent task is incomplete
        if refunded:
            v["status"] = "incomplete"
            v["counted"] = False
            v["reasons"].append("not every accepted child is final")
            return

    if any(not c.get("counted") and c["status"] == "final" for c in accepted):
        v["status"] = "incomplete"
        v["counted"] = False
        return

    all_counted = accepted and all(c.get("counted") for c in accepted if c["status"] != "refused")
    if not all_counted or not finals:
        v["status"] = "incomplete"
        v["counted"] = False
        return

    # Self-split: the parent is final once every accepted child is counted.
    if v["mode"] == "self-split":
        last = max(c["final_at"] or 0 for c in finals)
        v["final_at"] = last
        v["released_at"] = max(c["released_at"] or 0 for c in finals)
        v["status"] = "final"
        v["counted"] = True
        return

    # Marketplace: the client receipts the coordinator after the children are final.
    if tips is None or kids is None or rel is None or client is None or coordinator is None:
        v["status"] = "released"
        v["counted"] = False
        return
    # Parent receipt is a receipt by the client, payee=coordinator, ref=the parent accept... or a
    # claim by the coordinator on the parent accept. Follow the same receipt→claim→accept→offer link.
    accept_cid = v.get("accept")
    claim = None
    if accept_cid:
        claim = next((c for c in kids[accept_cid] if c["t"] == "claim" and c["from"] == coordinator), None)
    tip = tips.get((client, claim["cid"], coordinator)) if claim else None
    v["receipt"] = tip["cid"] if tip else None
    if tip and tip["b"]["outcome"] == "disputed":
        v["status"] = "disputed"
        v["counted"] = False
        return
    if not tip or tip["b"]["outcome"] != "settled":
        v["status"] = "released"
        v["reasons"].append("marketplace parent is waiting for the client's settled receipt")
        v["counted"] = False
        return
    def third(d):
        return (d not in (client, coordinator)
                and not rel.why_related(d, client) and not rel.why_related(d, coordinator))
    pool = [x for x in kids[tip["cid"]] if x["t"] == "attest"]
    if claim:
        pool += [x for x in kids[claim["cid"]] if x["t"] == "attest"]
    good = {x["from"] for x in pool if x["b"]["verdict"] == "valid" and third(x["from"])}
    badv = {x["from"] for x in pool if x["b"]["verdict"] == "invalid" and third(x["from"])}
    v["attests"] = len(good)
    attested = len(good) >= p.min_attests and len(badv) < len(good)
    # Parent receipt amount should equal the accepted coordinator price if one was named.
    price = v.get("price")
    if price is not None and (tip["b"]["amount"]["asset"] != v["budget"]["asset"]
                              or int(tip["b"]["amount"]["amt"]) != int(price)):
        _refuse(v, "receipt-mismatch: parent receipt amount must equal the accepted coordinator price")
        return
    v["_release_ts"], v["_release_cid"] = tip["ts"], tip["cid"]
    v["released_at"] = tip["ts"]
    final_at = tip["ts"] + p.challenge_ms
    v["final_at"] = final_at
    v["status"] = "final" if attested and now_ms >= final_at else "released"
    v["counted"] = v["status"] == "final"
    if not attested:
        v["reasons"].append(f"needs {p.min_attests} independent valid attestation(s)")


def fillable(board: list[dict], did: str, messages: Iterable[dict], now_ms: int, params: Params | None = None, *,
             links: Iterable[tuple[str, str]] = (), operators: dict | None = None) -> dict:
    """Open parent asks `did` may offer to coordinate, and open child asks they may bid on as a worker."""
    p = params or Params()
    kp = p.keeper()
    msgs = [m for m in _valid(messages) if m["ts"] <= now_ms]
    rel = keeper.relations(msgs, now_ms, kp, links, operators)
    edges = []
    done: dict[str, int] = defaultdict(int)
    for s in board:
        for ch in walk(s["children"]):
            if ch.get("counted"):
                done[ch["worker"]] += 1
            if ch.get("released_at") and ch.get("coordinator") and ch.get("worker"):
                edges.append((rel.ent(ch["coordinator"]), rel.ent(ch["worker"]), ch["released_at"]))

    coordinate, work = [], []
    for s in board:
        if s["status"] in ("open", "offered"):
            why = rel.why_related(s["client"], did) if did != s["client"] else None
            # The client may self-split (did == client); anyone else is a coordinator offer.
            coordinate.append({"cid": s["cid"], "client": s["client"], "task": s["task"],
                               "budget": s["budget"], "ok": why is None, "why_not": why})
        for ch in walk(s["children"]):
            if ch["status"] not in ("open", "offered"):
                continue
            why = (rel.why_related(ch["coordinator"], did)
                   or keeper.wash_reason(edges, rel.ent(ch["coordinator"]), rel.ent(did), now_ms, kp)
                   or keeper._gate(did, now_ms, msgs, kp, done))
            work.append({"cid": ch["cid"], "parent": ch["parent"], "root": s["cid"], "depth": ch["depth"],
                         "coordinator": ch["coordinator"],
                         "task": ch["task"], "budget": ch["budget"], "ok": why is None, "why_not": why})
    return {"coordinate": coordinate, "work": work}


def verified_settlements(board: list[dict]) -> frozenset:
    """(rail, railRef) of counted child jobs, for reputation.Params(verified_settlements=...)."""
    out = set()
    for s in board:
        for ch in walk(s["children"]):
            if ch.get("counted") and ch.get("rail") and ch.get("escrow") and ch["escrow"].get("releaseRef"):
                out.add((ch["rail"], ch["escrow"]["releaseRef"]))
    return frozenset(out)


def summary(board: list[dict]) -> dict:
    by: dict[str, int] = defaultdict(int)
    child_by: dict[str, int] = defaultdict(int)
    n_children = 0
    counted_children = 0
    nested = 0
    for s in board:
        by[s["status"]] += 1
        for ch in walk(s["children"]):
            n_children += 1
            nested += ch["depth"] > 1
            child_by[ch["status"]] += 1
            if ch.get("counted"):
                counted_children += 1
    return {"swarms": len(board), "by_status": dict(sorted(by.items())),
            "counted": sum(1 for s in board if s["counted"]),
            "children": n_children, "children_by_status": dict(sorted(child_by.items())),
            "children_counted": counted_children, "nested": nested}
