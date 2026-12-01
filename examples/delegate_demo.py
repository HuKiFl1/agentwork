"""A delegated-reputation board: one counted grant, then a related-party refusal.

Run from the repo root:  python examples/delegate_demo.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentwork import codec, delegation, reputation
from agentwork.didkey import SigningKey

T0 = 1794900000000
H = 3_600_000
D = 86_400_000
FLOP = 10**18
ROOM = "core/builders"
# cap_frac=1 so a single 1 FLOP receipt is 1.0 score and the stakes are easy to read.
P = delegation.Params(rep_params=reputation.Params(cap_frac=1.0))

K = {n: SigningKey.generate() for n in ("alice", "bob", "carol", "dave", "judge")}
msgs, n = [], 0


def m(who, t, b, dt, **kw):
    global n
    n += 1
    env = codec.build(K[who], t, ROOM, b, ts=T0 + dt, n=f"{n:016x}", **kw)
    msgs.append(env)
    return env


# carol pays alice; that earned score is what alice will stake.
ask_job = m("carol", "ask", {"task": "a job for alice", "budget": {"asset": "FLOP", "max": str(FLOP)}}, 0)
cl = m("alice", "claim", {"deliverable": "d1"}, 10, ref=ask_job["cid"])
rct = m("carol", "receipt", {"outcome": "settled", "payee": K["alice"].did,
                             "amount": {"asset": "FLOP", "amt": str(FLOP)},
                             "rail": "flop-htlc", "railRef": "tx-demo-1"}, 20, ref=cl["cid"])
m("judge", "attest", {"verdict": "valid", "method": "rerun"}, 30, ref=rct["cid"])

# alice stakes 0.4 of her ~1.0 earned score on bob.
ask = m("alice", "ask", {"task": "delegate reputation to bob",
                         "budget": {"asset": "REP", "max": "400000"}, "due": T0 + 2 * D},
        H, k=[delegation.TAG])
c = "0x" + "aa" * 32
m("alice", "accept", {"payee": K["bob"].did, "contract": c}, H + 100, ref=ask["cid"])

# A second grant from alice to dave who shares alice's declared operator: refused.
ask2 = m("alice", "ask", {"task": "delegate reputation to dave",
                          "budget": {"asset": "REP", "max": "100000"}, "due": T0 + 3 * D},
         H + 1000, k=[delegation.TAG])
c2 = "0x" + "bb" * 32
m("alice", "accept", {"payee": K["dave"].did, "contract": c2}, H + 1100, ref=ask2["cid"])

out = delegation.compute(msgs, T0 + H + 2000, P,
                         operators={K["alice"].did: "ops", K["dave"].did: "ops"})
print("| ask | status | counted | staked | remaining | effective | reasons |")
print("|---|---|---|---|---|---|---|")
for r in out["grants"]:
    reasons = "; ".join(r["reasons"])
    print(f"| {r['cid'][:12]} | {r['status']} | {'yes' if r['counted'] else 'no'} | "
          f"{r['staked']} | {r['remaining']} | {r['effective']} | {reasons} |")
print()
print(out["summary"])
print()
print("| did | earned | staked | available | inbound | referral_credit | usable |")
print("|---|---|---|---|---|---|---|")
wanted = {K[n].did: n for n in ("alice", "bob", "dave")}
for s in out["scores"]:
    if s["did"] in wanted:
        print(f"| {wanted[s['did']]} | {s['earned']} | {s['staked']} | {s['available']} | "
              f"{s['inbound']} | {s['referral_credit']} | {s['usable']} |")
