"""Sponsored first sessions: a one-way referral top-up over agb1 intents and keeper escrow facts.

Spec: docs/SPONSORED_SESSIONS.md. No wire change: a sponsorship is an ordinary `ask`
tagged `k: ["sponsored-session"]`. The sponsor commits `budget.max` as the top-up
(so the implied session target is `own_stake_min + budget.max`; the default
`own_stake_min` of 1 FLOP and a 2.5 FLOP top-up reach Tayadesu's usual 3.5 FLOP
miner floor; a 7.5 FLOP top-up reaches the 8.5 FLOP floor often seen on flopmesh).
The newcomer offers, the sponsor accepts with `accept.contract` as a `flop-htlc`
id, the sponsor locks and releases FLOP to the newcomer's wallet, and the
newcomer opens a `flop-session` as `channel.agent`.

Why the newcomer must open the session: a FLOP Testnet compute channel has a
single `agent` — the account that signs `force_open`. Official faucet guidance
is that *your account* earns Agent vouchers when *the payment* settles, and
`rolloverRequiresSpend` checks the claimant's own address. Holding or
transferring Testnet FLOP earns nothing. If the sponsor opened the session, the
sponsor would earn the voucher and the newcomer would not unlock their refill.
This module never attributes a voucher to the sponsor.

    sponsor ask (k=sponsored-session, budget.max=top-up, net=flop-testnet)
      -> offer(rails=[flop-htlc])                 a new newcomer takes the offer
      -> accept(payee=newcomer, contract=<htlc id>)
      -> [sponsor locks and releases FLOP to the newcomer's wallet]
      -> claim(deliverable=<channel id>)          newcomer opened the session
      -> receipt(settled, rail=flop-session, railRef=<settle tx>, contract=<channel id>)
      -> attest(valid) by a third party           then a challenge window, then "final"

On a counted final round the sponsor earns referral credit (`referral_settled`,
exposed as `agentwork.referral-settled/1` events for a tracker to read). The
newcomer is the only `voucher_account`. A later refund-back of the top-up from
the newcomer's refill is tracked and never required, and does not remove the
credit.

The module is a pure fold, like keeper.py. It never holds a key, never signs,
never fetches and never moves funds. Escrow state comes in as keeper escrow
facts the caller read from the rail.

Rules enforced (each refusal or no-credit reason is named):
* honest attribution: `voucher_account` is the newcomer's wallet only, and only
  when the session fact's payer is that wallet;
* own stake: session escrow minus the released top-up must be >= `own_stake_min`;
* newcomer is new: no earlier flop-session fact or counted sponsorship for that
  wallet or entity;
* independence: sponsor and newcomer may not share a DID, wallet, declared
  operator or (by default) a Crew; the session miner may not be either wallet;
* funding-source: a prior payment edge between the two wallets (another HTLC in
  the fact set, or an earlier sponsorship) earns no credit;
* daily cap: at most `sponsor_cap_per_day` counted or in-flight sponsorships
  per sponsor entity per 24 h;
* no credit if the session refunds instead of settling;
* Testnet only.
"""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import codec, didkey, keeper, keylink, reputation

DAY_MS = 86_400_000
TAG = "sponsored-session"
REFERRAL_V = "agentwork.referral-settled/1"
# Tayadesu's published normal min escrow as of the 0.3.0 tracker; flopmesh signed offers are often 8.5.
DEFAULT_TARGET = str(35 * 10**17)   # 3.5 FLOP
DEFAULT_OWN = str(10**18)           # 1 FLOP
_DEC = re.compile(r"^(0|[1-9][0-9]{0,77})$")
_HEX32 = re.compile(r"^0x[0-9a-f]{64}$")

# In-flight statuses occupy a daily-cap slot (a spray of open top-ups would otherwise dodge the cap).
IN_FLIGHT = frozenset({
    "accepted-unfunded", "awaiting-escrow", "locked", "topped-up", "claimed",
    "released", "disputed",
})
TERMINAL_NO_SLOT = frozenset({
    "refused", "expired", "absconded", "session-refunded", "final",
})
STATUSES = (
    "open", "offered", "accepted-unfunded", "awaiting-escrow", "locked", "topped-up",
    "claimed", "expired", "absconded", "session-refunded", "disputed", "released",
    "final", "refused",
)


class SponsorError(ValueError):
    """A malformed escrow fact, or a Params value that would silently invert a rule."""


@dataclass(frozen=True)
class Params:
    decimals: dict = field(default_factory=lambda: {"FLOP": 18})
    nets: tuple = ("flop-testnet",)       # Testnet only; never add a mainnet here
    target_escrow: str = DEFAULT_TARGET   # minimum implied session target (base units)
    own_stake_min: str = DEFAULT_OWN      # newcomer must put this much of their own FLOP in the session
    sponsor_cap_per_day: int = 3          # counted + in-flight sponsorships per sponsor entity per 24 h
    challenge_ms: int = DAY_MS
    session_grace_ms: int = DAY_MS
    cap_window_ms: int = DAY_MS
    wash_window_ms: int = 7 * DAY_MS
    max_ring_len: int = 3
    min_attests: int = 1
    block_same_crew: bool = True

    def __post_init__(self):
        def pos_int(v):
            return isinstance(v, int) and not isinstance(v, bool) and v >= 0

        for k in ("challenge_ms", "session_grace_ms", "cap_window_ms", "wash_window_ms"):
            if not pos_int(getattr(self, k)):
                raise ValueError(f"Params.{k} must be a non-negative int, got {getattr(self, k)!r}")
        if not pos_int(self.min_attests) or self.min_attests < 1:
            raise ValueError(f"Params.min_attests must be an int >= 1, got {self.min_attests!r}")
        if not pos_int(self.sponsor_cap_per_day) or self.sponsor_cap_per_day < 1:
            raise ValueError(f"Params.sponsor_cap_per_day must be an int >= 1, got {self.sponsor_cap_per_day!r}")
        if not pos_int(self.max_ring_len) or self.max_ring_len < 2:
            raise ValueError(f"Params.max_ring_len must be an int >= 2, got {self.max_ring_len!r}")
        for k in ("target_escrow", "own_stake_min"):
            v = getattr(self, k)
            if not isinstance(v, str) or not _DEC.fullmatch(v) or int(v) <= 0:
                raise ValueError(f"Params.{k} must be a positive decimal string in base units, got {v!r}")
        if int(self.target_escrow) <= int(self.own_stake_min):
            raise ValueError("Params.target_escrow must exceed own_stake_min")
        if not self.nets or any(not isinstance(n, str) or n not in keylink.NETS or n.endswith("mainnet") for n in self.nets):
            raise ValueError(f"Params.nets must be non-empty and name only test nets from {keylink.NETS}")
        if not isinstance(self.block_same_crew, bool):
            raise ValueError("Params.block_same_crew must be a bool")
        if not isinstance(self.decimals, dict) or "FLOP" not in self.decimals:
            raise ValueError("Params.decimals must include FLOP")
        dec = self.decimals["FLOP"]
        if isinstance(dec, bool) or not isinstance(dec, int) or dec < 0 or dec > 36:
            raise ValueError("Params.decimals['FLOP'] must be an int 0..36")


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


def _kp(p: Params) -> keeper.Params:
    return keeper.Params(nets=p.nets, min_attests=p.min_attests, block_same_crew=p.block_same_crew,
                         challenge_ms=p.challenge_ms, wash_window_ms=p.wash_window_ms,
                         max_ring_len=p.max_ring_len)


def _refuse(v: dict, why: str) -> None:
    if v["status"] != "refused":
        v["stage"] = v["status"]
    v["status"] = "refused"
    v["counted"] = False
    v["referral_settled"] = False
    if why not in v["reasons"]:
        v["reasons"].append(why)


def _wallet(rel: keeper.Relations, did: str) -> str | None:
    return rel.wallet_of(did)


def _acct(x: str) -> str:
    return keeper.account(x)


# ── the fold ──────────────────────────────────────────────────────────────

def sponsorships(messages: Iterable[dict], escrows: Iterable[dict], now_ms: int,
                 params: Params | None = None, *, links: Iterable[tuple[str, str]] = (),
                 operators: dict | None = None, as_of_block: int | None = None) -> list[dict]:
    """Pure: every sponsored-session ask and its settlement, as of now_ms.

    `escrows` are agentwork.keeper-escrow/1 facts the caller read from the rail
    (the top-up HTLC, the newcomer's flop-session, and any earlier sessions used
    to decide whether the newcomer is new). `links` and `operators` have the
    same meaning as in keeper.jobs (block only). Dated facts (`at` after now_ms, or
    `block` after `as_of_block`) are left out, as in keeper.jobs.
    """
    p = params or Params()
    msgs = [m for m in _valid(messages) if m["ts"] <= now_ms]
    order = {m["cid"]: i for i, m in enumerate(msgs)}
    kids: dict[str, list[dict]] = defaultdict(list)
    for m in msgs:
        if m.get("ref"):
            kids[m["ref"]].append(m)
    try:
        facts = keeper.escrow_index(escrows, as_of_ms=now_ms, as_of_block=as_of_block)
    except keeper.KeeperError as e:
        raise SponsorError(str(e)) from e
    rel = keeper.relations(msgs, now_ms, _kp(p), links, operators)
    tips = reputation.receipt_tips({m["cid"]: m for m in msgs}, now_ms)
    asks = [m for m in msgs if m["t"] == "ask" and TAG in m.get("k", []) and not m.get("ref")]

    htlc_by_ref = {r: f for r, f in facts.items() if f["rail"] == "flop-htlc"}
    session_opens = []
    for r, f in facts.items():
        if f["rail"] == "flop-session":
            try:
                session_opens.append((r, _acct(f["payer"])))
            except keeper.KeeperError:
                continue

    views: list[dict] = []
    # First pass: stage each ask. Second pass (in log order) applies cap, newness,
    # wash and funding-source using earlier outcomes.
    for ask in asks:
        views.append(_stage(ask, kids, facts, tips, rel, now_ms, p))

    counted_slots: list[tuple] = []   # (entity, ts) of counted or in-flight
    referral_edges: list[tuple] = []  # (sponsor_e, newcomer_e, ts) of counted referrals
    seen_newcomers: set[str] = set()  # entity or wallet already used as a newcomer
    # Contracts that belong to this board (the top-up and any refund-back on the same thread)
    # must not be treated as "prior history".
    board_contracts = set()
    for ask in asks:
        for m in [ask, *kids[ask["cid"]]]:
            if m["t"] == "accept" and m["b"].get("contract"):
                board_contracts.add(m["b"]["contract"])
        for o in kids[ask["cid"]]:
            if o["t"] == "offer":
                for a in kids[o["cid"]]:
                    if a["t"] == "accept" and a["b"].get("contract"):
                        board_contracts.add(a["b"]["contract"])
    background_pairs = set()
    for ref, f in htlc_by_ref.items():
        if ref in board_contracts:
            continue
        try:
            background_pairs.add(frozenset({_acct(f["payer"]), _acct(f["payee"])}))
        except keeper.KeeperError:
            continue

    for v in sorted(views, key=lambda r: order.get(r["cid"], 1 << 62)):
        # Funding-source uses only background (off-board) payment edges. Payback
        # *inside* this board is a wash-loop, not a funding-source hit.
        _apply_credit_rules(v, rel, p, counted_slots, referral_edges, seen_newcomers,
                            session_opens, background_pairs)
        ts = v.get("accepted_at") or v.get("released_at")
        if v["sponsor"] and ts is not None and (v["counted"] or v["status"] in IN_FLIGHT):
            counted_slots.append((rel.ent(v["sponsor"]), ts))
        if v["counted"] and v["newcomer"] and v.get("released_at") is not None:
            referral_edges.append((rel.ent(v["sponsor"]), rel.ent(v["newcomer"]), v["released_at"]))
            w = v["newcomer_wallet"]
            if w:
                seen_newcomers.add(w)
            seen_newcomers.add(rel.ent(v["newcomer"]))

    return sorted(views, key=lambda r: order.get(r["cid"], 1 << 62))


def _stage(ask, kids, facts, tips, rel: keeper.Relations, now_ms: int, p: Params) -> dict:
    b = ask["b"]
    budget = b["budget"]
    due = b.get("due")
    sponsor = ask["from"]
    top = budget.get("max")
    target = str(int(p.own_stake_min) + int(top)) if isinstance(top, str) and _DEC.fullmatch(top) else p.target_escrow
    v: dict[str, Any] = {
        "cid": ask["cid"], "kind": "sponsorship", "sponsor": sponsor, "newcomer": None,
        "sponsor_wallet": _wallet(rel, sponsor), "newcomer_wallet": None,
        "task": b["task"], "budget": dict(budget), "due": due, "status": "open", "stage": None,
        "counted": False, "referral_settled": False, "reasons": [],
        "top_up": top, "target_escrow": target, "own_stake_min": p.own_stake_min,
        "contract": None, "channel": None, "session": None, "miner": None,
        "voucher_account": None, "voucher_attributed_to_sponsor": False,
        "attribution_note": (
            "Agent vouchers and faucet rolloverRequiresSpend follow the account that signed "
            "force_open (channel.agent). The sponsor of this top-up is not that account; they "
            "earn referral credit only, and only when this row is counted."
        ),
        "attests": 0, "final_at": None, "accepted_at": None, "released_at": None,
        "receipt": None, "claim": None, "refund_back": "0", "refund_back_complete": False,
        "offer": None, "accept": None, "htlc_state": None,
    }
    if budget.get("net") not in p.nets:
        _refuse(v, f"not-testnet: budget.net must be one of {list(p.nets)}")
        return v
    if budget["asset"] not in p.decimals:
        _refuse(v, f"asset {budget['asset']} is not a sponsor asset")
        return v
    if not isinstance(top, str) or not _DEC.fullmatch(top) or int(top) <= 0:
        _refuse(v, "top-up: budget.max must be a positive decimal string in base units")
        return v
    if int(target) < int(p.target_escrow):
        _refuse(v, f"target-escrow: own_stake_min + budget.max must be at least {p.target_escrow} base units")
        return v
    if v["sponsor_wallet"] is None:
        _refuse(v, "multi-wallet: sponsor is linked to more than one wallet")
        return v

    offers = [o for o in kids[ask["cid"]] if o["t"] == "offer"]
    if not offers:
        if due is not None and now_ms > due:
            v["status"] = "expired"
        return v
    v["status"] = "offered"

    # Pick the first eligible offer in log order; later ones are ignored once one is accepted.
    picked = None
    accepted = None
    for o in sorted(offers, key=lambda m: (m["ts"], m["cid"])):
        why = _offer_why(o, sponsor, budget, rel, p)
        if why:
            v["reasons"].append(f"offer {o['cid'][:12]}: {why}")
            continue
        acc = next((a for a in kids[o["cid"]] if a["t"] == "accept" and a["from"] == sponsor), None)
        if acc is None:
            if picked is None:
                picked = o
            continue
        if acc["b"]["payee"] != o["from"]:
            v["reasons"].append("accept.payee must be the newcomer (they receive the top-up)")
            continue
        picked, accepted = o, acc
        break

    if accepted is None:
        if picked is not None:
            v["newcomer"] = picked["from"]
            v["newcomer_wallet"] = _wallet(rel, picked["from"])
            v["offer"] = picked["cid"]
        if due is not None and now_ms > due:
            v["status"] = "expired"
        return v

    newcomer = picked["from"]
    v["newcomer"] = newcomer
    v["newcomer_wallet"] = _wallet(rel, newcomer)
    v["offer"] = picked["cid"]
    v["accept"] = accepted["cid"]
    v["accepted_at"] = accepted["ts"]
    if v["newcomer_wallet"] is None:
        _refuse(v, "multi-wallet: newcomer is linked to more than one wallet")
        return v
    related = rel.why_related(sponsor, newcomer)
    if related:
        _refuse(v, related.replace("self-fill", "related"))
        return v

    contract = accepted["b"].get("contract")
    if not contract:
        v["status"] = "accepted-unfunded"
        return v
    v["contract"] = contract
    fact = facts.get(contract)
    if fact is None:
        v["status"] = "awaiting-escrow"
        if due is not None and now_ms > due:
            v["status"] = "expired"
        return v
    bad = _htlc_why(fact, sponsor, newcomer, picked, rel, p, budget)
    if bad:
        v["status"] = "awaiting-escrow"
        _refuse(v, "escrow-mismatch: " + bad)
        return v
    v["htlc_state"] = fact["state"]
    if fact["state"] == "locked":
        v["status"] = "locked"
        if due is not None and now_ms > due:
            v["status"] = "expired"
        return v
    if fact["state"] == "refunded":
        v["status"] = "expired"
        v["reasons"].append("top-up HTLC was refunded")
        return v

    # Released to the newcomer (custodial moment).
    v["status"] = "topped-up"
    v["released_at"] = accepted["ts"]
    released = int(fact["amt"])

    claims = [c for c in kids[ask["cid"]] if c["t"] == "claim" and c["from"] == newcomer]
    claim = claims[0] if claims else None
    channel = None
    if claim:
        d = claim["b"]["deliverable"].strip()
        if not _HEX32.fullmatch(d):
            v["reasons"].append("claim deliverable must be the compute-channel id (0x + 64 lowercase hex)")
        else:
            channel = d
            v["channel"] = channel
            v["claim"] = claim["cid"]

    session = facts.get(channel) if channel else None
    if session and session["rail"] != "flop-session":
        v["reasons"].append("session-mismatch: escrow fact for the channel is not rail flop-session")
        session = None
    if session:
        v["session"] = {"state": session["state"], "amt": session["amt"], "payer": session["payer"],
                        "payee": session["payee"], "served": session.get("served"),
                        "minerPaid": session.get("minerPaid"), "releaseRef": session.get("releaseRef")}
        v["miner"] = session["payee"]

    tip = tips.get((newcomer, claim["cid"], newcomer)) if claim else None
    v["receipt"] = tip["cid"] if tip else None
    parties = {sponsor, newcomer}

    def third(d: str) -> bool:
        return d not in parties and not rel.why_related(d, sponsor) and not rel.why_related(d, newcomer)

    pool_att = []
    if claim:
        pool_att += [x for x in kids[claim["cid"]] if x["t"] == "attest"]
    if tip:
        pool_att += [x for x in kids[tip["cid"]] if x["t"] == "attest"]
    good = {x["from"] for x in pool_att if x["b"]["verdict"] == "valid" and third(x["from"])}
    badv = {x["from"] for x in pool_att if x["b"]["verdict"] == "invalid" and third(x["from"])}
    v["attests"] = len(good)
    attested = len(good) >= p.min_attests and len(badv) < len(good)

    last_rel = v["released_at"]
    settle_by = last_rel + p.session_grace_ms
    if due is not None:
        settle_by = max(settle_by, due)

    if session is None:
        if claim:
            v["status"] = "claimed"
        if now_ms > settle_by:
            v["status"] = "absconded"
            v["reasons"].append("session-overdue: top-up released but no settled independent session")
        _refund_back(v, kids, facts, rel, ask, sponsor, newcomer)
        return v

    why = _session_why(session, v, rel, p, released, int(target))
    if why:
        if session["state"] == "refunded" or (session.get("served") is False and session["state"] != "locked"):
            v["status"] = "session-refunded"
            v["reasons"].append(why)
            v["reasons"].append("no referral credit: the session did not settle")
            _refund_back(v, kids, facts, rel, ask, sponsor, newcomer)
            return v
        v["reasons"].append(why)
        if session["state"] == "released":
            # A settled session with a mismatch still does not credit the sponsor.
            v["status"] = "claimed"
        elif now_ms > settle_by:
            v["status"] = "absconded"
        else:
            v["status"] = "claimed"
        _refund_back(v, kids, facts, rel, ask, sponsor, newcomer)
        return v

    # Honest attribution of the *voucher* (chain reality), even if referral credit later fails.
    v["voucher_account"] = v["newcomer_wallet"]
    if tip and tip["b"]["outcome"] == "disputed":
        v["status"] = "disputed"
        v["voucher_account"] = None
        _refund_back(v, kids, facts, rel, ask, sponsor, newcomer)
        return v
    if not tip or tip["b"]["outcome"] != "settled":
        v["status"] = "claimed"
        v["reasons"].append("session settled on the rail but no matching settled receipt" if not tip
                            else "receipt outcome is not settled")
        v["voucher_account"] = None
        _refund_back(v, kids, facts, rel, ask, sponsor, newcomer)
        return v
    rb = tip["b"]
    if rb.get("rail") != "flop-session" or rb.get("railRef") != session.get("releaseRef"):
        v["reasons"].append("receipt-mismatch: rail/railRef does not match the session settlement")
        v["status"] = "claimed"
        v["voucher_account"] = None
        _refund_back(v, kids, facts, rel, ask, sponsor, newcomer)
        return v
    if rb.get("contract") and rb["contract"] != channel:
        v["reasons"].append("receipt-mismatch: contract is not the channel id")
        v["status"] = "claimed"
        v["voucher_account"] = None
        _refund_back(v, kids, facts, rel, ask, sponsor, newcomer)
        return v

    final_at = tip["ts"] + p.challenge_ms
    v["final_at"] = final_at
    v["status"] = "final" if attested and now_ms >= final_at else "released"
    if not attested:
        v["reasons"].append(f"needs {p.min_attests} independent valid attestation(s)")
    # counted / referral_settled are decided in the second pass.
    _refund_back(v, kids, facts, rel, ask, sponsor, newcomer)
    return v


def _offer_why(o: dict, sponsor: str, budget: dict, rel: keeper.Relations, p: Params) -> str | None:
    if o["from"] == sponsor:
        return "sponsor cannot take their own offer"
    why = rel.why_related(sponsor, o["from"])
    if why:
        return why.replace("self-fill", "related")
    if _wallet(rel, o["from"]) is None:
        return "multi-wallet: a participant is linked to more than one wallet"
    if not didkey.is_did(o["from"]):
        return "offer must be from a did:key"
    price = o["b"]["price"]
    if price["asset"] not in p.decimals:
        return f"asset {price['asset']} is not a sponsor asset"
    if int(price["amt"]) > int(budget["max"]):
        return "offer price exceeds the sponsor's budget.max"
    rails = o["b"].get("rails") or []
    if "flop-htlc" not in rails:
        return "offer must name rail flop-htlc"
    return None


def _htlc_why(fact, sponsor, newcomer, offer, rel: keeper.Relations, p: Params, budget: dict) -> str | None:
    if fact["net"] not in p.nets:
        return f"net must be one of {list(p.nets)}"
    if fact["rail"] != "flop-htlc":
        return "top-up escrow must be rail flop-htlc"
    if fact["asset"] not in p.decimals:
        return f"asset {fact['asset']} is not a sponsor asset"
    sw, nw = _wallet(rel, sponsor), _wallet(rel, newcomer)
    if sw is None or nw is None:
        return "a participant is linked to more than one wallet"
    if _acct(fact["payer"]) != _acct(sw):
        return "payer must be the sponsor's own wallet"
    if _acct(fact["payee"]) != _acct(nw):
        return "payee must be the newcomer's own wallet"
    if int(fact["amt"]) <= 0:
        return "amt must be > 0"
    if int(fact["amt"]) > int(budget["max"]):
        return "locked amount exceeds the sponsor's budget.max"
    need = int(p.target_escrow) - int(p.own_stake_min)
    # Allow a larger top-up (higher target) as long as it stays within budget.max; require at least the floor need.
    if int(fact["amt"]) < need:
        return f"locked amount is below the minimum top-up ({need} base units)"
    if int(fact["amt"]) < int(offer["b"]["price"]["amt"]) and int(offer["b"]["price"]["amt"]) > 0:
        # A zero or token price is fine; a stated contribution must be locked in full.
        return "locked amount is below the offered amount"
    return None


def _session_why(session, v, rel: keeper.Relations, p: Params, released: int, target: int) -> str | None:
    if session.get("net") and session["net"] not in p.nets:
        return f"not-testnet: session net must be one of {list(p.nets)}"
    if session["rail"] != "flop-session":
        return "session must be rail flop-session"
    if session["state"] == "refunded" or (session.get("served") is False and session["state"] != "locked"):
        return "session was not served (refunded or unserved)"
    if session["state"] != "released" or not session.get("served"):
        return "session has not settled (needs a served, released flop-session fact)"
    if _acct(session["payer"]) != _acct(v["newcomer_wallet"]):
        return ("attribution: session payer / channel.agent is not the newcomer's wallet; "
                "the voucher, if any, would not accrue to this newcomer")
    try:
        miner_acct = _acct(session["payee"])
    except keeper.KeeperError:
        return "session miner is not a valid account"
    for did, label in ((v["sponsor"], "sponsor"), (v["newcomer"], "newcomer")):
        w = _wallet(rel, did) if did else None
        if w and _acct(w) == miner_acct:
            return f"independent-demand: session miner is the {label}'s wallet"
    if int(session["amt"]) < target:
        return f"session escrow {session['amt']} is below the implied target {target}"
    own = int(session["amt"]) - released
    if own < int(p.own_stake_min):
        return (f"own-stake: session escrow minus released top-up is {own}, "
                f"below own_stake_min {p.own_stake_min}")
    if "minerPaid" in session and int(session["minerPaid"]) <= 0:
        return "session minerPaid must be > 0 when present"
    return None


def _refund_back(v, kids, facts, rel: keeper.Relations, ask, sponsor: str, newcomer: str) -> None:
    """Optional repayment from the newcomer to the sponsor after a session (tracked, not enforced)."""
    owed = int(v.get("top_up") or "0")
    if owed <= 0 or not v.get("newcomer_wallet") or not v.get("sponsor_wallet"):
        return
    repaid = 0
    for o in kids[ask["cid"]]:
        if o["t"] != "offer" or o["from"] != newcomer:
            continue
        acc = next((a for a in kids[o["cid"]] if a["t"] == "accept" and a["from"] == sponsor), None)
        if acc is None or acc["b"]["payee"] != sponsor:
            continue
        contract = acc["b"].get("contract")
        fact = facts.get(contract) if contract else None
        if not fact or fact["state"] != "released" or fact["rail"] != "flop-htlc":
            continue
        if _acct(fact["payer"]) != _acct(v["newcomer_wallet"]):
            continue
        if _acct(fact["payee"]) != _acct(v["sponsor_wallet"]):
            continue
        repaid += int(fact["amt"])
    v["refund_back"] = str(repaid)
    v["refund_back_complete"] = repaid >= owed and owed > 0


def _apply_credit_rules(v, rel: keeper.Relations, p: Params, counted_slots, referral_edges,
                        seen_newcomers: set[str], session_opens: list, funding_pairs: set) -> None:
    """Set counted / referral_settled. A settled session can still name voucher_account
    even when the sponsor earns no credit (newcomer not new, cap, funding-source, relations)."""
    if v["status"] != "final":
        v["counted"] = False
        v["referral_settled"] = False
        # Still record newness issues on earlier stages so a tracker can see them.
        if v["newcomer"] and v["status"] not in ("open", "expired", "refused"):
            why = _newcomer_new_reason(v, rel, seen_newcomers, session_opens)
            if why and why not in v["reasons"]:
                v["reasons"].append(why)
        return

    why = None
    if not v["newcomer"] or not v["sponsor"]:
        why = "missing sponsor or newcomer"
    if not why:
        why = rel.why_related(v["sponsor"], v["newcomer"])
        if why:
            why = why.replace("self-fill", "related")
    if not why:
        why = _newcomer_new_reason(v, rel, seen_newcomers, session_opens)
    if not why:
        why = _funding_why(v, funding_pairs)
    if not why:
        why = _wash_why(v, rel, p, referral_edges)
    if not why:
        why = _cap_why(v, rel, p, counted_slots)

    if why:
        v["reasons"].append(why)
        v["counted"] = False
        v["referral_settled"] = False
        return
    v["counted"] = True
    v["referral_settled"] = True


def _newcomer_new_reason(v, rel, seen_newcomers: set[str], session_opens: list) -> str | None:
    nw = v.get("newcomer_wallet")
    ent = rel.ent(v["newcomer"]) if v.get("newcomer") else None
    current = v.get("channel")
    prior_payers = {payer for ref, payer in session_opens if ref != current}
    if nw and _acct(nw) in prior_payers:
        return "newcomer-not-new: this wallet already opened a compute channel"
    if nw and _acct(nw) in seen_newcomers:
        return "newcomer-not-new: this wallet already received a counted sponsorship"
    if ent and ent in seen_newcomers:
        return "newcomer-not-new: this entity already received a counted sponsorship"
    return None


def _funding_why(v, funding_pairs: set) -> str | None:
    """A prior payment edge between these two wallets (background facts or earlier sponsorships)."""
    sw, nw = v.get("sponsor_wallet"), v.get("newcomer_wallet")
    if not sw or not nw:
        return None
    pair = frozenset({_acct(sw), _acct(nw)})
    if pair in funding_pairs:
        return "funding-source: a prior payment edge already exists between these wallets"
    return None


def _wash_why(v, rel, p: Params, referral_edges: list[tuple]) -> str | None:
    se, ne = rel.ent(v["sponsor"]), rel.ent(v["newcomer"])
    ts = v.get("released_at") or v.get("accepted_at") or 0
    lo, hi = ts - p.wash_window_ms, ts + p.wash_window_ms
    # Payback: this newcomer previously sponsored this sponsor.
    if any(a == ne and b == se and lo <= t <= hi for a, b, t in referral_edges):
        return "wash-loop: newcomer previously sponsored this sponsor inside the window"
    # Short ring of referral credit.
    if p.max_ring_len >= 3:
        adj: dict[str, set] = defaultdict(set)
        for a, b, t in referral_edges:
            if lo <= t <= hi:
                adj[a].add(b)
        frontier, seen = {ne}, {ne}
        for _ in range(p.max_ring_len - 1):
            nxt = set()
            for n in frontier:
                for m in adj[n]:
                    if m == se:
                        return f"wash-ring: closes a referral ring of at most {p.max_ring_len} parties inside the window"
                    if m not in seen:
                        seen.add(m)
                        nxt.add(m)
            frontier = nxt
    return None


def _cap_why(v, rel, p: Params, counted_slots: list[tuple]) -> str | None:
    se = rel.ent(v["sponsor"])
    ts = v.get("accepted_at") or v.get("released_at") or 0
    lo = ts - p.cap_window_ms
    n = sum(1 for e, t in counted_slots if e == se and lo <= t <= ts)
    if n >= p.sponsor_cap_per_day:
        return f"cap: sponsor already has {p.sponsor_cap_per_day} counted or in-flight sponsorships in {p.cap_window_ms} ms"
    return None


# ── views ─────────────────────────────────────────────────────────────────

def referral_events(board: list[dict]) -> list[dict]:
    """Stable, tracker-readable records for counted referrals.

    Each event is:
      {"v": "agentwork.referral-settled/1",
       "sponsor": "<AccountId32 0x…>", "newcomer": "<AccountId32 0x…>",
       "sponsor_did": "did:key:…", "newcomer_did": "did:key:…",
       "channel": "<compute-channel id>", "settleTx": "<session releaseRef>",
       "net": "flop-testnet", "ask": "<ask cid>", "final_at": <ms>,
       "referral_settled": true}
    """
    out = []
    for v in board:
        if not v.get("referral_settled") or not v.get("counted"):
            continue
        sess = v.get("session") or {}
        out.append({
            "v": REFERRAL_V,
            "sponsor": v["sponsor_wallet"],
            "newcomer": v["newcomer_wallet"],
            "sponsor_did": v["sponsor"],
            "newcomer_did": v["newcomer"],
            "channel": v.get("channel"),
            "settleTx": sess.get("releaseRef"),
            "net": (v.get("budget") or {}).get("net") or "flop-testnet",
            "ask": v["cid"],
            "final_at": v.get("final_at"),
            "referral_settled": True,
        })
    return out


def summary(board: list[dict]) -> dict:
    by: dict[str, int] = defaultdict(int)
    for v in board:
        by[v["status"]] += 1
    per_sponsor: dict[str, int] = defaultdict(int)
    for ev in referral_events(board):
        per_sponsor[ev["sponsor"]] += 1
    return {
        "sponsorships": len(board),
        "by_status": dict(sorted(by.items())),
        "counted": sum(1 for v in board if v["counted"]),
        "referrals_settled": sum(1 for v in board if v["referral_settled"]),
        "referrals_settled_by_sponsor": dict(sorted(per_sponsor.items())),
        "voucher_accounts": sorted({v["voucher_account"] for v in board if v["counted"] and v["voucher_account"]}),
        "refunds_back": sum(1 for v in board if v.get("refund_back_complete")),
    }


def for_did(board: list[dict], did: str, messages: Iterable[dict] | None = None,
            now_ms: int | None = None, params: Params | None = None, *,
            links: Iterable[tuple[str, str]] = (), operators: dict | None = None) -> list[dict]:
    """Open sponsorships `did` may take as a newcomer, each with `ok` and `why_not`."""
    if not didkey.is_did(did):
        raise SponsorError(f"not a did:key: {did!r}")
    p = params or Params()
    out = []
    for v in board:
        if v["status"] not in ("open", "offered"):
            continue
        row = {"cid": v["cid"], "sponsor": v["sponsor"], "task": v["task"], "budget": v["budget"],
               "ok": False, "why_not": None, "can_sponsor": v["sponsor"] == did and v["status"] == "open"}
        if v["sponsor"] == did:
            row["why_not"] = "sponsor cannot take their own offer"
            out.append(row)
            continue
        # Independence is re-checked if we have a relations context; without messages, only same-DID.
        if messages is not None and now_ms is not None:
            msgs = [m for m in _valid(messages) if m["ts"] <= now_ms]
            rel = keeper.relations(msgs, now_ms, _kp(p), links, operators)
            why = rel.why_related(v["sponsor"], did)
            if why:
                row["why_not"] = why.replace("self-fill", "related")
                out.append(row)
                continue
        row["ok"] = True
        out.append(row)
    return out
