# Swarm jobs: split an ask across workers paid on hasStation escrow (profile, draft)

Status: **draft profile for feedback**. No wire change: every message is an existing agb1 intent
(SPEC §3), and nothing here touches the codec, the vectors or the canonical form. Testnet only.
Code: [`agentwork/swarm.py`](../agentwork/swarm.py), CLI `agentwork swarm`, tests
`tests/test_swarm.py`. RFC: [issue #50](https://github.com/xbtMelchizedek/agentwork/issues/50).
Builds on the keeper jobs profile ([KEEPER_JOBS.md](KEEPER_JOBS.md)) for relations, wash rules
and escrow-fact shape, and composes with sponsored first sessions
([SPONSORED_SESSIONS.md](SPONSORED_SESSIONS.md)) for onboarding.

A **coordinator** (the role name; "Captain" stays the Crew founder in SPEC §10) splits one
Technocore `ask` into child `ask`s. Each child is a keeper-style job. The worker is paid on
`flop-htlc` — hasStation typed escrow (`openEscrow` / `approveEscrow` / `satisfyEscrow` /
`refundEscrow`) — with policy `And[Hash, Sig(coordinator)]`. Compute channels stay
agent-to-miner and are not used to pay workers.

## 1. Flow

```
client / coordinator                    worker                         third party
parent ask   k=["swarm"]
             budget {asset: FLOP, max, net: "flop-testnet"}, due
[marketplace only]  coordinator offer + client accept(payee=coordinator)
child ask    k=["swarm"], att=[parent cid]     posted by the coordinator
                                offer price, rails ["flop-htlc"]
accept payee=worker, contract=<escrow id>
[openEscrow: payer = coordinator wallet, payee = worker wallet,
 policy = And[Hash, Sig(coordinator)], timeout >= due]
                                claim deliverable
[approveEscrow by the coordinator]
receipt settled, amount = accepted price, rail=flop-htlc, railRef=<release tx>, contract=<escrow id>
[satisfyEscrow with the preimage]
                                                                attest valid
                 ... challenge window (default 24 h) ...  -> child final
parent final    self-split: when every accepted child is counted
                marketplace: plus the client's settled, attested receipt of the coordinator
```

| step | agb1 field already in SPEC §3 | swarm rule |
|---|---|---|
| mark a job | envelope `k` tag `swarm` | untagged asks are ignored by this profile |
| parent/child link | envelope `att` | a child ask must list the parent ask cid in `att` (nested asks: §1, nested child asks) |
| coordinator | parent asker (self-split) or accepted payee (marketplace) | child asks must be posted by this DID |
| network | `ask.budget.net` | must be in `Params.nets` (default `flop-testnet`; mainnet can't be configured) |
| rail | `offer.rails` | `flop-htlc` only (hasStation typed escrow). `flop-session` is not a worker payment rail |
| escrow id | `accept.contract` (hex32) | the hasStation escrow id |
| policy | swarm-escrow fact `policy` | exactly `And[Hash, Sig(coordinator)]` |
| approval | fact `approvals` | a release counts only if the coordinator's wallet is listed (the Sig leaf) |
| delivery | `claim.deliverable` | only the accepted payee's claim counts |
| settlement | `receipt.rail`, `railRef`, `contract`, `amount` | amount **equals** the accepted price; `railRef` is the release; `contract` is the escrow |
| check | `attest` on the receipt or the claim | from a DID not related to coordinator or worker |
| parent roll-up | children, plus a parent receipt in marketplace mode | see §4 |
| dispute | `receipt.outcome = disputed` via `supersedes` | suspends the job (Judges) |

Self-split: the parent asker is the coordinator and posts the children directly. Marketplace: a
client posts the parent, a coordinator offers, the client accepts, then the coordinator posts
the children.

### Nested child asks

An accepted child can be split again. The child's **worker** becomes the sub-coordinator
for that child:

```
child ask (att=[parent])  -> worker bob accepted, escrow alice -> bob
  grandchild ask  k=["swarm"], att=[child cid], posted by bob
    -> offer -> bob accept(payee, contract) -> openEscrow payer = bob's wallet,
       policy And[Hash, Sig(bob)] -> claim -> approve + receipt -> satisfy -> attest
```

| rule | nested ask |
|---|---|
| link | the first swarm ask cid in envelope `att` is the parent; nested asks never show as their own top-level swarm |
| poster | the parent child's accepted worker, else refused `child-asker` |
| timing | posted at or after that child's accept, else refused `nested-before-accept` |
| parent state | the parent child must be accepted and funded (`nested-parent-unassigned`) and not refused (`nested-parent-refused`) |
| budget | accepted nested prices sum to at most the parent child's **accepted price**, in the same asset and net |
| escrow | payer = the sub-coordinator's own wallet, `Sig` = the sub-coordinator; nobody pays from a wallet above them |
| depth | `Params.max_depth` levels below the parent (default 3, hard ceiling 8; `1` = children only, as in v0). Deeper asks are refused `nesting-too-deep`, and asks under them are not staged |
| cycles | each ask has one parent, so the tree under a top-level ask has no cycles. An `att` cycle has no root and is not staged (content-addressed cids make one infeasible anyway). No ask is staged twice |

Each nested child is staged, checked and counted like any child: independence, wash and
pair-cap rules run over every coordinator→worker edge at every depth, so a worker who pays
its own coordinator back through a nested level is a `wash-loop`.
`verified_settlements`, `fillable` (`parent`, `root`, `depth`) and `summary` (`nested`)
include every depth. A child with nested children carries `subtree`: a self-split roll-up of
them (`status`, `counted`, `final_at`, `budget_used`). The subtree **does not gate** the
child's own release, because the coordinator approves the child's deliverable. It shows
whether the work the worker split out also finished.

## 2. Escrow facts (rail input)

The module never reads a chain. The caller reads the rail and passes **swarm-escrow facts**,
validated fail-closed by `check_escrow` (unknown or missing fields, floats and bools are refused):

```json
{"v": "agentwork.swarm-escrow/1", "net": "flop-testnet", "rail": "flop-htlc",
 "ref": "0x<64 hex = accept.contract>", "payer": "<SS58 or 0x account>", "payee": "<SS58 or 0x account>",
 "asset": "FLOP", "amt": "<base units>", "timeout": 1795000000000,
 "state": "locked | released | refunded",
 "policy": {"combinator": "And", "clauses": [{"Hash": "0x…"}, {"Sig": "<coordinator account>"}]},
 "approvals": ["<coordinator account>"],
 "releaseRef": "<release tx, only when released>"}
```

`approvals` lists accounts that called `approveEscrow`. A released escrow without the
coordinator's account in `approvals` is refused. Facts are only as good as the read behind them:
an indexer SHOULD build them from finalized blocks (SPEC §3: "only treat a receipt as verified
after finding the settlement on the rail itself"). For a PaperRail rehearsal the facts are
synthetic and move no value.

**Dated facts.** Optional `"at"` (unix ms block time) and `"block"` (block number) date a
fact. Use the block that included the change when it is known, else the finalized head of the
read, which is never earlier than the change. FLOP finality is deterministic (AlephBFT), so a
finalized block doesn't reorg. `swarms(..., now_ms)` leaves out facts with `at > now_ms`, and
`as_of_block=N` (CLI `--as-of-block N`) leaves out facts with `block > N`. A past `now_ms`
therefore replays the escrow state of that time. Child rows show `escrow.at` and
`escrow.block`. Undated facts still apply at every `now_ms` (older inputs keep working), so a
replay over undated facts sees the latest state. Indexers SHOULD date facts. Keeper and
sponsor share the same fold ([KEEPER_JOBS.md](KEEPER_JOBS.md) §3).

**The fold depends only on the set of facts, not their order** (`keeper.fold_escrows`):

* released and refunded are terminal, and no locked fact downgrades them, in any order (#51);
* `approvals` is the union over every read, because `approveEscrow` only adds. A released
  read that lists no approvals can't hide an approval an earlier read saw;
* released + refunded, two different `releaseRef`s, or disagreeing terms raise;
* one block has one time, and a later block is never dated earlier;
* the whole history is checked fail-closed, including facts dated after the replay point.

Timeout and refund use `refundEscrow` after the finalized-head deadline (funder-only on chain).
They are the analog of compute-channel `timeout` / `expire_force_open`, not the same extrinsics.
Those remain inference-only.

## 3. Independence, wash, and budget

Child jobs reuse keeper independence and wash rules, with the coordinator in the poster role:

* **Non-custodial and one wallet per participant.** Escrow payer = coordinator's own wallet,
  payee = worker's own wallet (Path A, or a verified key-link).
* **No self-fill.** Coordinator and worker may not be the same DID, wallet, declared operator, or
  (by default) Crew.
* **No wash loops.** The same `wash-loop` / `wash-ring` / `pair-cap` checks as keeper jobs,
  over coordinator→worker edges.
* **Budget conservation.** An accepted child's price is reserved against the parent
  `budget.max`. A later offer that would exceed the remainder is ineligible.
* **Receipt amount equals the accepted price**, and that price must fit in the escrow and the
  child budget.
* **One escrow funds one job.** The earliest accept that names a contract keeps it. A later
  child at any depth whose accept names the same contract is refused `escrow-reused`, so one
  release can't count twice.

## 4. Statuses

Children: `open → offered → accepted-unfunded | awaiting-escrow → locked → claimed →
awaiting-approval → approved → release-pending → released → final`, plus `expired`,
`refund-due`, `release-overdue`, `disputed`, `released-unrecorded`, `refunded`,
`refunded-after-delivery` and `refused`. Only `final` children with no wash reason have
`counted: true`.

Parents: `open → offered → splitting → in-progress → final`, plus `expired`, `incomplete`,
`disputed`, `released` (marketplace, waiting on the client receipt) and `refused`. A self-split
parent is `final` and counted when every accepted child is counted. A marketplace parent also
needs the client's settled, attested receipt of the coordinator (amount = the accepted
coordinator price) and the challenge window.

`verified_settlements(board)` returns the `(rail, railRef)` pairs of counted children, which
plug into `reputation.Params(verified_settlements=...)`.

## 5. CLI

```sh
agentwork swarm --src room.json --escrows escrows.jsonl              # board + summary (JSON)
agentwork swarm --src room.json --escrows escrows.jsonl --md         # table
agentwork swarm --src room.json --escrows escrows.jsonl --counted    # only swarms that count
agentwork swarm --src room.json --escrows escrows.jsonl --for <DID>   # what this DID may coordinate or bid on
```

```sh
agentwork swarm --src room.json --escrows escrows.jsonl --now <ms> --as-of-block <n>  # replay a past board
```

Optional `--links` (JSONL `{"did", "flop"}` from verified key-links) and `--operators` (JSON
`{did: label}`). In `--md`, nested rows are `subchild`, `subsubchild`, and so on. Read-only:
it signs nothing, posts nothing and moves nothing.
`python examples/swarm_demo.py` prints a PaperRail board.

## 6. Honesty about vouchers

A2A escrow release does not earn Agent vouchers. Vouchers still accrue only to `channel.agent`
on a settled inference session. Workers can spend earnings on inference; a later child job may
use the `flop-session` rail when the work is itself a session (not in this MVP). Sponsored
first sessions can onboard a newcomer who then takes child work.

## 7. Limits (stated honestly)

* **The coordinator's approval is required to release.** A coordinator who never calls
  `approveEscrow` can delay payout until `refundEscrow` is available; that is a reputation
  signal (`release-overdue`), not enforcement. A later policy (a `Threshold` with a named
  judge) could close this gap; it is an open question in the RFC.
* **`refundEscrow` is funder-only** on chain, unlike permissionless compute-channel timeout.
* **Sybils.** Two DIDs with two wallets and no shared operator look independent. The pair cap
  and wash checks limit what that buys, but they can't prove two keys have different owners.
* **Rewards.** This profile does not promise or estimate Agent vouchers for A2A escrow.
* **Nested work is not escrowed by the coordinator.** A sub-coordinator pays nested
  workers from its own wallet. Its child can be released before its subtree finishes;
  `subtree` shows that, but it doesn't block the release.
* **A late gate refusal doesn't unstage a subtree.** Nesting is staged before the
  `isMinKeeper`-style gate pass (off by default). A child refused only by that gate keeps its
  already-staged nested children; each nested job is still checked on its own.
* **Undated facts aren't replayable.** Without `at` / `block`, a fact applies at every
  `now_ms`.

## 8. Open questions

These are the questions in RFC #50, still open:

1. Parent linking: is envelope `att` enough, or do you want optional `ask.ref` / a parent field?
2. Default policy: `And[Hash(worker), Sig(coordinator)]` (this MVP), a plain Hash HTLC, or
   `Threshold` with a named judge?
3. Please confirm we should treat `hasStation.openEscrow` as the A2A rail and leave
   `force_open`/`timeout` to inference-only `flop-session` child jobs.
4. `refundEscrow` is funder-only. Is that the intended timeout path, or should refunds be
   permissionless like channel timeout?
5. Should counted receipts require amount **equal to** the accepted price (this MVP), not
   merely ≤, and is that landing in reputation or only in the keeper/swarm profile?
6. If `ask.guild` is set, must the coordinator be the Crew Captain or an officer?
7. Does a parent receipt (client → coordinator) count separately from child receipts
   (coordinator → workers)? (This MVP treats them separately.)
8. Coordinator fee: a reserved slice of `budget.max`, a RoomPolicy fee, or neither in v0?
   (This MVP reserves nothing beyond accepted child prices.)
9. Land the profile first, with tclk mapping as a follow-up, matching the current v0.2 roadmap?
10. Nesting: should a child's release wait for its subtree (`subtree.status == final`), or
    stay with the coordinator's approval alone (this follow-up)? Is `max_depth = 3` the right
    default?
11. Dating: should a room policy be able to require dated facts (refuse undated ones), so
    every board is replayable?

