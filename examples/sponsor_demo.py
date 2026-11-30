"""A sponsored-session board: one counted referral, then a related-party refusal.

Run from the repo root:  python examples/sponsor_demo.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentwork import codec, keeper, keylink, sponsor
from agentwork.didkey import SigningKey

T0 = 1794900000000
H = 3_600_000
D = 86_400_000
FLOP = 10**18
TARGET = 35 * 10**17          # 3.5 FLOP (Tayadesu usual floor)
NEED = TARGET - FLOP          # 2.5 FLOP top-up
ROOM = "core/builders"

K = {n: SigningKey.generate() for n in ("alice", "bob", "carol", "miner", "judge")}
msgs, facts, n = [], [], 0


def m(who, t, b, dt, **kw):
    global n
    n += 1
    env = codec.build(K[who], t, ROOM, b, ts=T0 + dt, n=f"{n:016x}", **kw)
    msgs.append(env)
    return env


def wallet(who):
    return keylink.ss58_from_did(K[who].did)


ask = m("alice", "ask", {"task": "sponsor a first 3.5 FLOP session",
                         "budget": {"asset": "FLOP", "max": str(NEED), "net": "flop-testnet"},
                         "due": T0 + 2 * D}, 0, k=[sponsor.TAG])
off = m("bob", "offer", {"price": {"asset": "FLOP", "amt": str(NEED)}, "rails": ["flop-htlc"]},
        1000, ref=ask["cid"])
c = "0x" + "aa" * 32
m("alice", "accept", {"payee": K["bob"].did, "contract": c}, 2000, ref=off["cid"])
rel = "0x" + "bb" * 32
facts.append({"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-htlc", "ref": c,
              "payer": wallet("alice"), "payee": wallet("bob"), "asset": "FLOP", "amt": str(NEED),
              "timeout": T0 + 3 * D, "state": "released", "releaseRef": rel})

ch_id = "0x" + "11" * 32
cl = m("bob", "claim", {"deliverable": ch_id}, 4000, ref=ask["cid"])
settle = "0x" + "22" * 32
facts.append({"v": keeper.FACT_V, "net": "flop-testnet", "rail": "flop-session", "ref": ch_id,
              "payer": wallet("bob"), "payee": wallet("miner"), "asset": "FLOP", "amt": str(TARGET),
              "timeout": T0 + 4 * D, "state": "released", "releaseRef": settle, "served": True,
              "minerPaid": str(3 * FLOP)})
rct = m("bob", "receipt", {"outcome": "settled", "payee": K["bob"].did,
                           "amount": {"asset": "FLOP", "amt": str(3 * FLOP)},
                           "rail": "flop-session", "railRef": settle, "contract": ch_id},
        5000, ref=cl["cid"])
m("judge", "attest", {"verdict": "valid", "method": "checked channel.agent and the settlement"},
  6000, ref=rct["cid"])

# A second ask from alice that carol (same declared operator as alice) tries to take: no credit / refused.
ask2 = m("alice", "ask", {"task": "sponsor another first session",
                          "budget": {"asset": "FLOP", "max": str(NEED), "net": "flop-testnet"},
                          "due": T0 + 3 * D}, H, k=[sponsor.TAG])
m("carol", "offer", {"price": {"asset": "FLOP", "amt": str(NEED)}, "rails": ["flop-htlc"]},
  H + 1000, ref=ask2["cid"])

board = sponsor.sponsorships(msgs, facts, T0 + 3 * D, operators={K["alice"].did: "ops", K["carol"].did: "ops"})
print("| ask | status | counted | referral_settled | voucher | reasons |")
print("|---|---|---|---|---|---|")
for r in board:
    reasons = "; ".join(r["reasons"])
    acct = (r["voucher_account"] or "")[-8:]
    print(f"| {r['cid'][:12]} | {r['status']} | {'yes' if r['counted'] else 'no'} | "
          f"{'yes' if r['referral_settled'] else 'no'} | {acct} | {reasons} |")
print()
print(sponsor.summary(board))
print()
print("referral_events:", sponsor.referral_events(board))
print()
print("attribution:", board[0]["attribution_note"])
