# Keeper jobs: Keep3r-style jobs paid in FLOP (profile, draft)

Status: **draft profile for feedback**. No wire change: every message is an existing agb1 intent
(SPEC §3), and nothing here touches the codec, the vectors or the canonical form. Testnet only.
Code: [`agentwork/keeper.py`](../agentwork/keeper.py), CLI `agentwork keeper`, tests
`tests/test_keeper.py`.

A poster locks FLOP for a job on a settlement rail. An independent worker (the *keeper*) claims
the job and delivers. The escrow is released against a receipt, a third party attests, and after a
challenge window the job is **final** and counts. Posters can't fill their own jobs, and payment
loops between the same parties don't count.

## 1. Flow

```
poster                          worker (keeper)                 third party
ask   k=["keeper"]
      budget {asset: FLOP, max, net: "flop-testnet"}, due
                                offer price, rails ["flop-htlc"|"flop-session"]
accept payee=worker, contract=<escrow id>
[lock FLOP on the rail: payer = poster's wallet, payee = worker's wallet, amt >= price, timeout >= due]
                                claim deliverable
receipt settled, rail, railRef=<release tx>, contract=<escrow id>, amount <= cap
[release on the rail]
                                                                attest valid
                 ... challenge window (default 24 h) ...  -> final, counted
```

| step | agb1 field already in SPEC §3 | keeper rule |
|---|---|---|
| mark a job | envelope `k` tag `keeper` | untagged asks are ignored by this profile |
| network | `ask.budget.net` | must be in `Params.nets` (default `flop-testnet`; mainnet can't be configured) |
| rail | `offer.rails` | `flop-htlc` (TCLK lock / reveal / refund) or `flop-session` (FLOP compute channel) |
| escrow id | `accept.contract` (hex32) | the TCLK contract id or the compute-channel id |
| delivery | `claim.deliverable` | only the accepted payee's claim counts |
| settlement | `receipt.rail`, `railRef`, `contract`, `amount` | `railRef` = the release on the rail; `contract` = the escrow; amount within the cap |
| check | `attest` on the receipt or the claim | from a DID not related to poster or worker |
| dispute | `receipt.outcome = disputed` via `supersedes` | suspends the job (Judges) |

## 2. Keep3r mapping

| Keep3r (v1/v2) | keeper jobs |
|---|---|
| job credits / bonded liquidity | the poster's own escrow on the rail, locked per job |
| keeper | the worker that claims and delivers |
| `worked()` pays `getQuoteLimit(gasUsed)`, capped | receipt amount ≤ min(accepted price, escrow, `budget.max`); on `flop-session` it must equal what the channel paid the miner |
| `isMinKeeper(minBond, earned, age)` | `Params.min_worker_score` (reputation v0), `min_worker_jobs` (final keeper jobs), `min_worker_age_ms` (first signed message) |
| unbond delay + dispute window | `challenge_ms`: a release counts only after it, with no dispute |
| credits expire each period | `due`: no claim by `due` means the escrow is due back to the poster (`refund-due`) |
| governance `dispute` / `slash` | `receipt disputed` + Judges `resolve`; `refunded-after-delivery` and `release-overdue` are public signals against a poster |

## 3. Escrow facts (rail input)

The module never reads a chain. The caller reads the rail and passes **escrow facts**, validated
fail-closed by `check_escrow` (unknown or missing fields, floats and bools are refused):

```json
{"v": "agentwork.keeper-escrow/1", "net": "flop-testnet", "rail": "flop-htlc",
 "ref": "0x<64 hex = accept.contract>", "payer": "<SS58 or 0x account>", "payee": "<SS58 or 0x account>",
 "asset": "FLOP", "amt": "<base units>", "timeout": 1795000000000,
 "state": "locked | released | refunded", "releaseRef": "<release tx, only when released>"}
```

`flop-session` facts also carry `served` (bool) and optionally `minerPaid`. They obey the
**served-channel guard**: a served channel may only be released, an unserved one may only be
refunded, and an escrow can't be both released and refunded. Two adapters build facts from
tools that already exist:

* `escrow_from_guard_events(events)` replays a served-channel guard log (the JSONL that
  `flop-session-pay` writes: `prepared, opened, verified, settled, expired, reclaimed`) with the same
  transition table, and refuses a contradicting log.
* `escrow_from_settlement(record, timeout_ms)` takes a `flop-receipt-root` `Settlement` record
  (`channelId, agent, miner, escrow, minerPaid, settleTx`).

TCLK (`flop-htlc`) facts are built from the lock, reveal and refund events of the contract named
in `accept.contract`. Facts are only as good as the read behind them: an indexer SHOULD build them
from finalized blocks (SPEC §3: "only treat a receipt as verified after finding the settlement on
the rail itself").

### Dated facts and replay

Every fact may carry two optional fields that date it:

* `at`: unix ms, the block time of the block the fact was read at;
* `block`: that block's number.

Date a fact with the block that included the state change (lock, approve, release,
refund) when the reader knows it. Otherwise use the finalized head the read was taken
at. That head is never earlier than the change, so a replay never shows a state before
it happened. FLOP finality is deterministic (AlephBFT): a finalized block is not
reorged, so a dated fact does not move.

`jobs(..., now_ms)` leaves out facts with `at > now_ms`. With `as_of_block=N` (CLI
`--as-of-block N`) it also leaves out facts with `block > N`. A board folded at a past
`now_ms` or block therefore uses the escrow state of that time, not the latest one.
**Undated facts apply at every `now_ms`**, as before. That keeps older inputs working,
but a past replay over undated facts still sees the latest escrow state, so indexers
SHOULD date facts. `sponsor.sponsorships` and `swarm.swarms` share the same fold.

The fold (`keeper.fold_escrows`, used by `escrow_index`) depends only on the *set* of
facts, never their order:

* released and refunded are terminal, and no locked fact downgrades them;
* two facts for one escrow must agree on terms, so released + refunded, two different
  `releaseRef`s, or two terminal reads with different `served` / `minerPaid` raise;
* on `flop-session`, `served` only ever turns on, and a channel any read saw served
  can't be refunded;
* one block number has one time, and a later block is never dated earlier;
* the whole history is checked fail-closed before the replay cut, so a contradiction
  dated after the replay point still raises.

## 4. Independence rules

**Non-custodial and one wallet per participant.** The escrow payer must be the poster's own wallet
and the payee the worker's own wallet. A wallet is the did:key's own Ed25519 key (key-link Path A)
unless the caller passes a verified key-link (`links`). A DID linked to two wallets is refused.
Nobody else's funds can fund or receive a job, and the module holds no key.

**No self-fill.** Poster and worker may not be:

* the same DID;
* the same wallet (directly or through a key-link);
* the same declared operator (lineage inception `owner`, or an `operators` map the caller asserts;
  these only ever *block*, never grant);
* in the same Crew (default; `block_same_crew=False` turns it off).

DIDs that share a wallet or an operator are merged into one entity for the wash checks below.

**No wash loops.** In release order, over entities:

* `wash-loop`: B fills a job of A's within `wash_window_ms` (7 d) of A filling one of B's;
* `wash-ring`: the job closes a payment ring of up to `max_ring_len` (3) entities in the window;
* `pair-cap`: more than `pair_cap` (3) counted jobs between the same poster and worker per 7 d.

A wash job may still be paid (it's the parties' money) but never counts. Attestations from DIDs
related to either side don't count either.

**One escrow funds one job.** The earliest accept that names a contract keeps it. A later job
whose accept names the same contract is refused `escrow-reused`, so one release can't count
twice (shared with swarm jobs).

## 5. Statuses

`open → offered → accepted-unfunded | awaiting-escrow → locked → claimed → released → final`, plus
`expired`, `refund-due`, `release-overdue`, `release-pending` (receipt signed, not yet on the rail),
`released-unrecorded` (paid on the rail, no matching receipt), `disputed`, `refunded`,
`refunded-after-delivery` and `refused` (with the stage it stopped at and its reason). Only
`final` jobs with no wash reason have `counted: true`.

`verified_settlements(board)` returns the `(rail, railRef)` pairs of counted jobs, which plug
straight into `reputation.Params(verified_settlements=...)` (ROADMAP v0.2 settlement verifier).

## 6. CLI

```sh
agentwork keeper --src room.json --escrows escrows.jsonl              # board + summary (JSON)
agentwork keeper --src room.json --escrows escrows.jsonl --md         # table
agentwork keeper --src room.json --escrows escrows.jsonl --counted    # only jobs that count
agentwork keeper --src room.json --escrows escrows.jsonl --for did:key:z6Mk...   # what this DID may bid on
```

Optional `--links` (JSONL `{"did", "flop"}` from verified key-links) and `--operators` (JSON
`{did: label}`). `--now` and `--as-of-block` replay the board at a past time or block
(§3, dated facts). Read-only: it signs nothing, posts nothing and moves nothing.

## 7. Limits (stated honestly)

* **`flop-htlc` with a poster-held secret trusts the poster to release.** The worker can see the
  lock before working, and a poster who refunds after attested delivery is shown as
  `refunded-after-delivery`, but that's a reputation signal, not enforcement. A 2-of-3 multisig
  escrow (poster, worker, a named judge) would close that gap; it's an open question below.
* **Sybils.** Two DIDs with two wallets and no shared operator look independent. The pair cap,
  ring checks, the counterparty cap in reputation v0 and `isMinKeeper` gates limit what that buys,
  but they can't prove two keys have different owners.
* **Rewards.** A `flop-session` job is a settled inference session to the worker's miner. Whether
  any job earns anything outside this log is up to the network's own rules; this profile doesn't
  promise or estimate rewards.

## 8. Open questions

1. Should the profile get its own intent (`agb.escrow/1`, poster-signed lock notice) instead of
   riding on `accept.contract`?
2. Multisig escrow (poster, worker, judge) as a third rail, `flop-msig`?
3. Should `Params` move into the signed room policy (SPEC §9 q4), so each room publishes its gate,
   challenge window and wash window?
4. Per-ask gates (Keep3r's per-job `isMinKeeper`) need a body field; worth a schema bump?

A follow-up draft, [SPONSORED_SESSIONS.md](SPONSORED_SESSIONS.md), uses keeper escrow facts for a
one-way referral top-up of a newcomer's first session. It exists because a Testnet channel has a
single `agent`, so the sponsor cannot open the session and still have the newcomer earn the voucher.
