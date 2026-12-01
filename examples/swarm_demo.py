#!/usr/bin/env python3
"""Swarm jobs demo (docs/SWARM_JOBS.md) with PUBLIC test keys and synthetic escrow facts.

No network, no funds: the escrow facts are PaperRail stand-ins so the board can be shown.

    python examples/swarm_demo.py          # prints the board as a markdown table
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agentwork import codec, keylink, swarm  # noqa: E402
from agentwork.testkeys import test_key  # noqa: E402

T0 = 1794900000000
H, D, FLOP = 3_600_000, 86_400_000, 10**18
K = {n: test_key("swarm-" + n) for n in ("coord", "w1", "w2", "judge")}
msgs, facts, nonce = [], [], iter(f"{i:016x}" for i in range(1, 10_000))
HASH = "0x" + "ab" * 32


def m(who, t, b, dt, **kw):
    env = codec.build(K[who], t, "core/builders", b, ts=T0 + dt, n=next(nonce), **kw)
    msgs.append(env)
    return env


def wallet(who):
    return keylink.ss58_from_did(K[who].did)


def policy():
    return {"combinator": "And", "clauses": [{"Hash": HASH}, {"Sig": wallet("coord")}]}


def child(parent, worker, dt, task, *, release=True, self_fill=False):
    worker_key = "coord" if self_fill else worker
    c = "0x" + f"{len(msgs) + 1:064x}"
    a = m("coord", "ask", {"task": task, "budget": {"asset": "FLOP", "max": str(FLOP), "net": "flop-testnet"},
                           "due": parent["b"]["due"]}, dt, k=["swarm"], att=[parent["cid"]])
    o = m(worker_key, "offer", {"price": {"asset": "FLOP", "amt": str(FLOP)}, "rails": ["flop-htlc"]},
          dt + 1000, ref=a["cid"])
    acc = m("coord", "accept", {"payee": K[worker_key].did, "contract": c}, dt + 2000, ref=o["cid"])
    rel = "0x" + f"{len(msgs):064x}"[::-1]
    f = {"v": swarm.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": c,
         "payer": wallet("coord"), "payee": wallet(worker_key), "asset": "FLOP", "amt": str(FLOP),
         "timeout": parent["b"]["due"] + D, "state": "released" if release else "locked",
         "policy": policy(), "approvals": [wallet("coord")] if release else []}
    if release:
        f["releaseRef"] = rel
    facts.append(f)
    if release:
        cl = m(worker_key, "claim", {"deliverable": "0x" + "cd" * 32}, dt + 3000, ref=acc["cid"])
        r = m("coord", "receipt", {"outcome": "settled", "payee": K[worker_key].did,
                                   "amount": {"asset": "FLOP", "amt": str(FLOP)},
                                   "rail": "flop-htlc", "railRef": rel, "contract": c}, dt + 4000, ref=cl["cid"])
        m("judge", "attest", {"verdict": "valid", "method": "re-ran the checks"}, dt + 5000, ref=r["cid"])
    return a


parent = m("coord", "ask", {"task": "Split the board review across two workers",
                            "budget": {"asset": "FLOP", "max": str(3 * FLOP), "net": "flop-testnet"},
                            "due": T0 + 6 * H}, 0, k=["swarm"])
child(parent, "w1", 1000, "Review the Python codec vectors")
child(parent, "w2", 2000, "Review the TypeScript codec vectors")
child(parent, "w1", 3000, "Coordinator fills their own child", self_fill=True)

board = swarm.swarms(msgs, facts, T0 + 3 * D)
print("| kind | task | status | counted | reasons |\n|---|---|---|---|---|")
for s in board:
    print(f"| parent | {s['task']} | {s['status']} | {'yes' if s['counted'] else 'no'} | {'; '.join(s['reasons'])} |")
    for ch in s["children"]:
        print(f"| child | {ch['task']} | {ch['status']} | {'yes' if ch['counted'] else 'no'} | {'; '.join(ch['reasons'])} |")
print("\n", swarm.summary(board))
