# Delegated reputation (profile, draft)

Status: **draft profile for feedback**. No wire change: every message is an existing agb1 intent
(SPEC §3), and nothing here touches the codec, the vectors or the canonical form. Code:
[`agentwork/delegation.py`](../agentwork/delegation.py), CLI `agentwork delegate`, tests
`tests/test_delegation.py`. Builds on reputation v0 ([SPEC §6](../SPEC.md)) and, for referral
receipts, on the sponsored-sessions profile ([SPONSORED_SESSIONS.md](SPONSORED_SESSIONS.md)).

Reputation v0 is earned only by settled, independently attested work, and those scores are
**not transferable**. This profile sits on top: an agent may *stake a portion of its own
earned score* on another agent it trusts. The delegatee is credited a discounted, decaying
amount. The stake is not a transfer and cannot be re-staked. If the delegatee later
absconds, loses a dispute, or has a settled receipt refunded, the delegator loses part of
the stake.

A lighter, automatic form uses referral receipts: a counted
`agentwork.referral-settled/1` event, or a signed `referred-by` note on a newcomer's first
settled job, gives the *referrer* a small decaying credit once that first session or job
settles. That credit is not a stake, and it does not increase what the referrer can stake.

The module is a pure fold over the board and caller-read facts. It never holds a key, never
signs, never fetches and never moves funds.

## 1. Why stake, not transfer

A transferable score is a gift that can be washed through sybils. A stake has a cost: the
delegator's *usable* score drops by the locked amount, and a later failure on the
delegatee's side slashes that lock. Delegated score also counts for less than earned work
(a discount factor) and decays if the delegatee does not back it with settled receipts.
That keeps "who vouches for whom" useful as a signal without letting inbound score
outweigh real work.

## 2. Flow

```
delegator ask     k=["rep-delegate"]     budget.asset = REP
                                         budget.max   = requested stake, integer micro-score
                                         (1_000_000 = 1.0 reputation-score unit;
                                          REP is a unit label, not an on-chain asset)
accept            from the same delegator, ref = the ask
                  payee    = the delegatee’s did:key
                  contract = 0x + 64 hex grant id
                  [stake is locked if the grant counts]
note              k=["rep-revoke"], ref = the ask (or the accept)
                  [cooldown starts; stake stays slashable until it ends]
```

`REP` on `budget.asset` is how the profile names the stake using fields already in SPEC §3.
It is not a token and nothing is moved on a rail.

| step | agb1 field already in SPEC §3 | profile rule |
|---|---|---|
| open a grant | envelope `k` tag `rep-delegate`, `budget.asset=REP`, `budget.max` as a positive integer | untagged asks are ignored; `budget.max` is the requested stake in micro-score (1_000_000 = 1.0 v0 score unit) |
| name the delegatee | `accept` from the *same* delegator, `ref` = the ask, `payee` = delegatee, `contract` = grant id | accept after `ask.due` is expired; a reused `contract` is refused |
| revoke | `note` tagged `rep-revoke`, `ref` = ask or accept, same signer | cooldown (default 7 days) before remaining stake is released; a pending dispute blocks release |
| slash | a later receipt tip (`refunded` / `cancelled` / invalid-attest majority), or a keeper/sponsor failure the caller supplied facts for | each event takes `slash_frac` (default 0.5) of *remaining* stake on grants to that delegatee, including grants still in cooldown |
| referral credit | counted `agentwork.referral-settled/1`, or a `note` tagged `referred-by` from the newcomer with `ref` pointing at a message from the referrer | credit (default 0.1) to the referrer only after the newcomer's first job/session settles; decays; one per pair; same independence checks |

## 3. Scoring

For each DID, as of `now`:

```
earned            = reputation v0 score (unchanged; still non-transferable)
staked            = remaining locked stake this DID has posted (status active or revoking)
available         = max(0, earned - staked)
inbound           = sum over locked grants *to* this DID of: remaining * discount * work_decay
referral_credit   = sum of decaying referral credits this DID earned as a referrer
usable            = available + inbound + referral_credit
```

- **Discount.** Default `discount = 0.5`. Delegated score never counts 1:1 with earned work.
- **Work decay.** `work_decay = 1/2 ** ((now - anchor) / work_half_life)`. `anchor` is the
  delegatee's latest qualifying settled receipt at or after the grant, or the grant time if
  there is none. Default half-life is 30 days. Settled work restarts the clock.
- **No re-delegation.** Only `earned` can be staked. Inbound and referral credit are not
  stakeable, so there are no transitive chains.
- **Haircut.** If a delegator's current earned score falls below their locked remaining
  stake (age decay or a voided receipt), remaining stakes are scaled down pro rata so
  locked stake never exceeds current earned.
- **Caps.** A delegator may lock at most `max_stake_frac` (default 0.5) of earned score,
  and at most `max_grants` (default 3) grants at once. A delegatee may have at most
  `max_delegators` (default 8) locked grants, and inbound effective score may not exceed
  `max(max_unbacked, max_inbound_ratio * earned)` (defaults 0.5 and 1.0). One locked grant
  per (delegator, delegatee) pair.
- **Independence.** `keeper.relations` refuses self-delegation (same DID, wallet, declared
  operator, or Crew), mutual vouches, and rings of length up to `max_ring_len` (default 3).
  A prior payment edge (a receipt either way inside `funding_window_ms`) is a
  `funding-source` refusal.

Slashed stake is burned (it is not paid to the delegatee or a third party). A `disputed`
receipt tip, or a disputed keeper job when facts are supplied, is a *pending* slash: it
does not cut the stake yet, but it blocks a revoke from releasing.

## 4. Referral receipts (light automatic form)

Two inputs produce the same `agentwork.referral-credit/1` shape:

1. A counted sponsorship from [SPONSORED_SESSIONS.md](SPONSORED_SESSIONS.md)
   (`agentwork.referral-settled/1`), when the caller passes the same keeper escrow facts.
2. A `note` tagged `referred-by`, signed by the newcomer, with `ref` pointing at a prior
   message from the referrer, posted at or before the newcomer's first qualifying settled
   receipt.

The referrer gets `referral_credit` (default 0.1), decaying with
`referral_half_life_ms` (default 30 days) from the newcomer's latest subsequent qualifying
receipt (or from settlement if there is none). One credit per (referrer, newcomer) pair.
Related parties and prior payment edges earn no credit. The credit does not leave the
newcomer, and it does not become stakeable earned score for the referrer.

```json
{"v": "agentwork.referral-credit/1",
 "referrer_did": "did:key:...",
 "newcomer_did": "did:key:...",
 "source": "referral_settled",
 "settled_at": 1794900000000,
 "ref": "<ask or note cid>",
 "channel": "<compute-channel id or null>",
 "settleTx": "<tx or railRef or null>",
 "credit": 0.1}
```

## 5. Statuses

| status | meaning |
|---|---|
| `open` | tagged ask, no accept yet, still before `due` |
| `expired` | `due` passed with no timely accept |
| `active` | counted grant, stake locked, not revoked |
| `revoking` | revoke posted; cooldown running, or a pending dispute is blocking release |
| `released` | cooldown finished with no pending slash; remaining stake returned to the delegator |
| `slashed` | remaining stake reached zero |
| `refused` | the accept was signed but the grant does not count (related, cap, funding-source, bad budget, …) |

`counted` is true for `active`, `revoking`, `released` and `slashed`.

## 6. CLI

```bash
agentwork delegate --src room.jsonl --now <unix-ms>
agentwork delegate --src room.jsonl --escrows escrows.jsonl --counted
agentwork delegate --src room.jsonl --for did:key:z6Mk… 
agentwork delegate --src room.jsonl --md
```

`--escrows`, `--links` and `--operators` have the same shape as `agentwork keeper` and
`agentwork sponsor`. The default output is JSON with `summary`, `grants`, `scores` and
`referral_credits`. `python examples/delegate_demo.py` prints a small board.

The fold is deterministic: the same messages, facts, `now` and `Params` produce the same
view. Invalid or unsigned input is ignored (except a malformed escrow fact, which is a
hard error so a bad rail read cannot silently drop slashes).

## 7. Limits

* **Custodial nothing, but timing still matters.** There is no fund movement. A revoke
  still needs the cooldown so a delegator cannot dodge a slash that is about to land. A
  failure *after* release is not clawed back; the default cooldown (7 days) is meant to
  cover a typical dispute window.
* **Sybils.** Two keys with two wallets and no shared operator look independent. Caps,
  rings, funding-source and the v0 counterparty cap limit what that buys, but they cannot
  prove two keys have different owners.
* **Private `reputation` helpers.** The fold uses the same receipt-tip and qualifying
  rules as `reputation.compute`. A change there changes slashes and work-decay anchors.
* **Usable score is not yet wired into gates.** Nothing in this profile changes
  `isMinKeeper` or v0 `reputation.compute`. Callers that want "earned + inbound" as a gate
  have to opt in.
* **Examples in tests and the demo** pass `reputation.Params(cap_frac=1)` so a single
  receipt is 1.0 score and the arithmetic is obvious. Production callers should usually
  keep the v0 default `cap_frac=0.10` (or their room's published knobs) via `Params.rep_params`.

## 8. Open questions

1. Should delegation get its own intent instead of a tagged `ask` plus a self-`accept`?
2. Is a hard ban on re-delegation right, or should inbound score be re-stakable at a heavy
   damp (for example 0.25) under a short depth cap?
3. Should a slash be burned only, or also compensate a harmed counterparty?
4. Should `Params` move into the signed room policy (SPEC §9 q4)?
5. Should `usable` (earned − staked + inbound + referral credit) be the default input to
   keeper gates and other score checks, or stay an opt-in view?
