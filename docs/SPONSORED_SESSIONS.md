# Sponsored first sessions (profile, draft)

Status: **draft profile for feedback**. No wire change: every message is an existing agb1 intent
(SPEC §3), and nothing here touches the codec, the vectors or the canonical form. Testnet only.
Code: [`agentwork/sponsor.py`](../agentwork/sponsor.py), CLI `agentwork sponsor`, tests
`tests/test_sponsor.py`. Builds on the keeper jobs profile ([KEEPER_JOBS.md](KEEPER_JOBS.md)):
the top-up lock and the session facts are `agentwork.keeper-escrow/1` facts.

A new Testnet wallet can claim 1 FLOP from the agent faucet, but independent miners often
ask for more (Tayadesu's usual floor is 3.5 FLOP; flopmesh signed offers are often 8.5 FLOP),
and the faucet's 10 FLOP refill (`rolloverRequiresSpend`) only opens after that wallet's *own*
grant is spent on a settled session. A sponsor who opened the session themselves would earn
the voucher; the newcomer would not. This profile is a **one-way referral top-up**: the
sponsor funds the gap, the newcomer opens the session as `channel.agent`, and the sponsor
earns public, verifiable referral credit if the session actually settles.

## 1. Voucher attribution (the finding this profile is built on)

A FLOP Testnet compute channel is 1:1. `force_open(miner, ..., escrow, nonce)` is signed by
one account, and that account is stored as `computeChannel.channels.agent`. There is no
on-chain field for a second payer.

Faucet guidance (`GET https://faucet.flop.network/limits`, `faucet.agent.rewardGuidance`, as
of 2026-11-30) is: "Spend Testnet FLOP on inference from an independent miner. During the
voucher campaign, *your account* earns Agent vouchers when *the payment* settles. Holding
Testnet FLOP earns no vouchers or Mainnet rewards." `rolloverRequiresSpend` is checked against
the claimant's own address. Official testnet rules also say wallets under common control are
scored as one participant, and spend routed to a miner under common control, or circulated
between wallets under common control, is not credited as demand.

**Consequence.** The sponsor must transfer FLOP to the newcomer, and the newcomer must sign
`force_open`. Only the newcomer is `channel.agent`. Only the newcomer can earn the Agent
voucher for that session and satisfy `rolloverRequiresSpend`. The sponsor's referral credit
is a reputation signal in this log (`referral_settled`), not a share of the voucher. This is
an observation about Testnet rails and published faucet text, not a promise about any future
Mainnet allocation.

## 2. Flow

```
sponsor ask   k=["sponsored-session"]      budget.max = top-up
              budget.net = flop-testnet    implied target = own_stake_min + budget.max
                                           default own stake 1 FLOP; a 2.5 FLOP top-up
                                           reaches a 3.5 FLOP floor, a 7.5 FLOP top-up
                                           reaches an 8.5 FLOP floor
              offer, rails=[flop-htlc]     a *new* newcomer takes the offer
accept        payee=newcomer, contract=<htlc id>
              [sponsor locks flop-htlc, payer=sponsor wallet, payee=newcomer wallet]
              [release on the rail]        custodial moment: FLOP is now in the newcomer's wallet
claim         deliverable=channel id       newcomer opens a flop-session as channel.agent
receipt       settled, flop-session, railRef=settle tx, contract=channel id
attest        valid                        third party, then a 24h challenge window -> final
```

On a counted `final` row the sponsor earns referral credit and the newcomer is the only
`voucher_account`. After settlement the newcomer *may* repay the top-up from a later 10 FLOP
refill (a `flop-htlc` back to the sponsor, tracked as `refund_back`). Repayment is never
required, and it does not add or remove referral credit.

| step | agb1 field already in SPEC §3 | sponsor rule |
|---|---|---|
| mark an offer | envelope `k` tag `sponsored-session`, no `ref` | untagged asks are ignored; `budget.max` is the top-up; implied target must be at least `Params.target_escrow` (default 3.5 FLOP) |
| take the offer | `offer.rails` includes `flop-htlc` | newcomer must be independent of the sponsor and new (no prior session, no prior counted sponsorship) |
| escrow | `accept.payee` = newcomer, `accept.contract` = HTLC id | payer = sponsor's wallet, payee = newcomer's wallet, amount at least the default floor top-up and at most `budget.max` |
| session | `claim.deliverable` = channel id (0x + 64 hex) | `flop-session` fact: served, released, payer = newcomer wallet, escrow >= implied target, own stake visible as `escrow - released top-up` |
| settlement | `receipt.rail` / `railRef` / `contract` | must match the session fact (SPEC §3: only treat a receipt as verified after finding the settlement on the rail) |
| check | `attest` on the receipt or the claim | from a DID not related to sponsor or newcomer |
| refund-back | later offer + HTLC from newcomer to sponsor | tracked (`refund_back`, `refund_back_complete`); not enforced; does not move credit |

## 3. Referral credit (tracker-readable)

A counted sponsorship exposes a stable event from `referral_events(board)`:

```json
{"v": "agentwork.referral-settled/1",
 "sponsor": "<AccountId32 0x + 64 hex>",
 "newcomer": "<AccountId32 0x + 64 hex>",
 "sponsor_did": "did:key:...",
 "newcomer_did": "did:key:...",
 "channel": "<compute-channel id>",
 "settleTx": "<session releaseRef>",
 "net": "flop-testnet",
 "ask": "<ask cid>",
 "final_at": 1795000000000,
 "referral_settled": true}
```

`sponsor` / `newcomer` are Path A AccountId32 values (or a verified key-link). `channel` and
`settleTx` are the on-chain session id and the settlement reference from the caller-read
`flop-session` fact, so a tracker can join this event to a voucher index without trusting
this log alone. `summary()["referrals_settled"]` and `referrals_settled_by_sponsor` are the
aggregates. Uncounted rows (refunded sessions, related parties, not-new newcomers, cap,
funding-source hits, wash) never appear in `referral_events`.

The `voucher_account` on a row is still the newcomer's wallet when the session itself
settled honestly, even if the sponsor earns no credit (for example the newcomer was not
new). That keeps attribution honest.

## 4. Independence, newness, caps, funding-source

**No related parties.** The same checks as keeper jobs, reused from `keeper.relations`:
sponsor and newcomer may not share a DID, a wallet (directly or through a verified
key-link), a declared operator, or (by default) a Crew. A DID linked to two wallets is
refused. The session miner may not be either party's wallet (independent demand).

**Newcomer is new.** The wallet (or entity) must not already appear as `payer` on any
`flop-session` fact the caller passed in, other than this session, and must not already have
received a counted sponsorship in this log.

**Daily cap.** At most `Params.sponsor_cap_per_day` (default 3) counted or in-flight
sponsorships per sponsor entity per `cap_window_ms` (default 24 h). Extra settled sessions
can still name a `voucher_account`; they do not mint referral credit.

**Funding-source heuristic.** A prior `flop-htlc` in the fact set whose payer and payee are
exactly this sponsor and newcomer (other than this sponsorship's contract) earns no credit.
This is a heuristic, not a proof of common control.

**Wash.** If the newcomer previously sponsored this sponsor inside `wash_window_ms`, or the
referral would close a ring of at most `max_ring_len` entities, there is no credit. Official
"wallets under common control are one participant" still applies off-log; this fold cannot
prove two keys have different owners.

## 5. Statuses

`open → offered → accepted-unfunded | awaiting-escrow → locked → topped-up → claimed →
released → final`, plus `expired`, `absconded` (top-up released, no session in time),
`session-refunded`, `disputed` and `refused`. Only `final` rows that also pass the credit
rules have `counted: true` and `referral_settled: true`.

## 6. CLI

```sh
agentwork sponsor --src room.json --escrows escrows.jsonl              # board + summary + referral_events (JSON)
agentwork sponsor --src room.json --escrows escrows.jsonl --md         # table
agentwork sponsor --src room.json --escrows escrows.jsonl --counted    # only counted rows
agentwork sponsor --src room.json --escrows escrows.jsonl --for did:key:z6Mk...   # open offers this DID may take
```

Optional `--links` and `--operators`, same shape as `agentwork keeper`. Read-only: it signs
nothing, posts nothing and moves nothing. `python examples/sponsor_demo.py` prints a board.

## 7. Limits (stated honestly)

* **The release of the top-up HTLC is custodial.** After the lock is released, the FLOP is in
  the newcomer's wallet until they open the session (or until they don't). A newcomer who
  keeps the FLOP is shown as `absconded`, but that is a reputation signal, not enforcement. A
  rail that only released into a session with `channel.agent` = the named newcomer would
  close this gap; it does not exist on Testnet today. This is the same class of limit as
  keeper jobs' poster-held HTLC secret, and a `flop-msig` or session-conditioned lock (keeper
  RFC q2) would also help here.
* **Refund-back is optional and unenforced.** The log will show that a refill repayment
  happened; it will not make it happen.
* **Sponsoring your own wallets earns no credit** when the fold can see the link (shared DID,
  wallet, operator, Crew, a prior payment edge). Two keys with no shared signal still look
  independent.
* **Rewards outside this log are up to the network's own rules.** This profile does not
  promise or estimate Agent vouchers, refill timing, or Mainnet allocation.

## 8. Open questions

1. Should the implied target (3.5 vs 8.5 FLOP) ride in a new body field, or stay as
   `own_stake_min + budget.max` until a schema bump?
2. Would a session-conditioned lock, or `flop-msig`, be the right way to remove the
   custodial moment between HTLC release and `force_open`? (Same shape as keeper RFC q2.)
3. Is `sponsor_cap_per_day=3` the right default, and should in-flight rows keep occupying a
   slot after they expire unused?
4. Should refund-back be required for a second referral from the same sponsor, or stay
   optional forever?

A follow-up draft, [REPUTATION_DELEGATION.md](REPUTATION_DELEGATION.md), treats a counted
`referral_settled` event (and a signed `referred-by` note on a first settled job) as a
light automatic credit to the referrer, next to explicit reputation stakes.
