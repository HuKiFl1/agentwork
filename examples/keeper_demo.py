#!/usr/bin/env python3
"""Keeper jobs demo (docs/KEEPER_JOBS.md) with PUBLIC test keys and synthetic escrow facts.

No network, no funds: the escrow facts are made up here to show what the board does with them.

    python examples/keeper_demo.py          # prints the board as a markdown table
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agentwork import codec, keeper, keylink  # noqa: E402
from agentwork.testkeys import test_key  # noqa: E402

T0 = 1794900000000
H, D, FLOP = 3_600_000, 86_400_000, 10**18
K = {n: test_key("keeper-" + n) for n in ("poster", "keeper1", "keeper2", "judge")}
msgs, facts, nonce = [], [], iter(f"{i:016x}" for i in range(1, 10_000))


def m(who, t, b, dt, **kw):
    env = codec.build(K[who], t, "core/builders", b, ts=T0 + dt, n=next(nonce), **kw)
    msgs.append(env)
    return env


def job(poster, worker, dt, task, release=True):
    c = "0x" + f"{len(msgs) + 1:064x}"
    a = m(poster, "ask", {"task": task, "budget": {"asset": "FLOP", "max": str(2 * FLOP), "net": "flop-testnet"},
                          "due": T0 + dt + 6 * H}, dt, k=["keeper"])
    o = m(worker, "offer", {"price": {"asset": "FLOP", "amt": str(FLOP)}, "rails": ["flop-htlc"]}, dt + 1000, ref=a["cid"])
    acc = m(poster, "accept", {"payee": K[worker].did, "contract": c}, dt + 2000, ref=o["cid"])
    rel = "0x" + f"{len(msgs):064x}"[::-1]
    f = {"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": c,
         "payer": keylink.ss58_from_did(K[poster].did), "payee": keylink.ss58_from_did(K[worker].did),
         "asset": "FLOP", "amt": str(FLOP), "timeout": T0 + dt + 6 * H + D, "state": "released" if release else "locked"}
    if release:
        f["releaseRef"] = rel
    facts.append(f)
    if release:
        cl = m(worker, "claim", {"deliverable": "0x" + "ab" * 32}, dt + 3000, ref=acc["cid"])
        r = m(poster, "receipt", {"outcome": "settled", "payee": K[worker].did, "amount": {"asset": "FLOP", "amt": str(FLOP)},
                                  "rail": "flop-htlc", "railRef": rel, "contract": c}, dt + 4000, ref=cl["cid"])
        m("judge", "attest", {"verdict": "valid", "method": "re-ran the checks"}, dt + 5000, ref=r["cid"])


job("poster", "keeper1", 0, "Re-run the agb1 vectors on the TS codec and report diffs")
job("keeper1", "poster", H, "Summarise SPEC §9 replies")          # pays back inside 7 d: wash-loop
job("poster", "poster", 2 * H, "Self-filled job")                  # self-fill: refused
job("poster", "keeper2", 3 * H, "Benchmark 3 Testnet RPCs", release=False)

board = keeper.jobs(msgs, facts, T0 + 3 * D)
print("| task | status | counted | reasons |\n|---|---|---|---|")
for j in board:
    print(f"| {j['task']} | {j['status']} | {'yes' if j['counted'] else 'no'} | {'; '.join(j['reasons'])} |")
print("\n", keeper.summary(board))
