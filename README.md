# ministable (mUSD)

A minimal stablecoin in Vyper, backed by the chain's native coin and inspired
by DAI / Sky USD and
[MicroStable](https://github.com/shafu0x/MicroStable-World/tree/main/vyper).
Unlike MicroStable, the CDP engine lives inside the token contract: one
contract holds the collateral, tracks positions and mints/burns mUSD.

| File | Contents |
| --- | --- |
| `src/mUSD.vy` | The deployed token: wires the modules below together and treats plain transfers as deposits |
| `modules/tokens/erc20.vy` | ERC-20 + EIP-2612 permit |
| `modules/cdp/cdp.vy` | The CDP engine, backed by the native coin: positions, debt, mint fee, liquidations, redemptions, bad debt, the reserve and the oracle. Receives the coin via `deposit` and sends it with `raw_call` once the accounting is done |

## Mechanism

- **Collateral:** ETH (the chain's native currency). Lock it by calling
  `deposit()` or by sending it directly to the contract — both route through the
  internal `_deposit`.
- **Minimum collateral ratio:** 150%. Minting and withdrawing must leave the
  position at or above it.
- **Price:** a Chainlink AggregatorV3 ETH/USD feed (any decimals up to 18).
  Non-positive or stale answers revert. The staleness limit, `ORACLE_TIMEOUT`,
  is set per network at deployment (the feed's heartbeat plus a buffer) and is
  immutable afterwards.
- **L2 sequencer:** on L2 rollups, the contract reads Chainlink's sequencer
  uptime feed and refuses to price positions while the sequencer is down and for
  an hour after it returns. Ethereum Mainnet (and L2 testnets without an uptime
  feed) deploys without the feed, which skips the check. `deposit`, `burn` and
  debt-free `withdraw` never read the price, so users can always repay and exit.
- **Mint fee:** debt carries 0% ongoing interest. Instead, `mint(amount)` charges
  a one-time 0.5% fee (`MINT_FEE`), moved from the borrower's collateral into the
  protocol's `reserve` (rounded up to the nearest wei so tiny mints cannot split
  around the fee) before checking the 150% ratio. Matching the 0.5% base
  redemption fee keeps redeem-and-reopen looping from being free while keeping
  debt exact with no interest index.
- **Liquidation:** any position below 150% can be liquidated. The liquidator
  repays mUSD and receives 110% of it in collateral (a 10% bonus). They repay
  only what brings the position back to 150%, so the borrower keeps the rest of
  their collateral.
- **Bad debt:** if a position's collateral is worth less than 110% of its debt
  but still covers it, the liquidator repays the whole debt and takes all of the
  collateral, so the bonus shrinks to zero at 100% and nothing is written off.
  Below 100%, the liquidator repays the collateral's full value at par (no bonus,
  since the borrower has no equity left to fund one) and takes all of it; the rest
  of the debt is written off as `bad_debt`. Anyone can retire bad debt with
  `cover_bad_debt(amount, min_paid)`, which burns their mUSD for native coin from
  the `reserve` at the oracle price, less a 1% swap fee (`SWAP_FEE`) to stay
  safely above typical 0.5% Chainlink deviation thresholds. Because the reserve
  is held in the native coin, it is a first-loss buffer for routine shortfalls
  rather than a guarantee against an extreme price gap.
- **Redemptions:** anyone can swap mUSD for $1 of collateral per mUSD from any
  healthy position with `redeem(user, amount, min_paid)`, less a fee that stays
  with the borrower. This puts a floor under the peg. The redeemer picks the
  position, since sorting positions by risk onchain (as Liquity does) costs too
  much for a contract this small. Instead the fee rises with the position's
  ratio: 0.5% at 150%, plus 1% per 100% above it, capped at 5% from 600%. A
  redeemer pays least for the riskiest positions, so those are redeemed first,
  and safer borrowers keep more when they are redeemed. `min_paid` (must be
  greater than zero) reverts the call if the borrower adds collateral first and
  the fee rises.
- **Token:** ERC-20 + EIP-2612 permit, 18 decimals.

| Function | Description |
| --- | --- |
| `deposit()` / plain transfer | Lock `msg.value` of the native coin as collateral |
| `mint(amount)` | Mint mUSD against your collateral, moving 0.5% of the minted value in collateral to `reserve` (ratio ≥ 150%) |
| `burn(amount)` | Burn mUSD to repay your debt |
| `withdraw(amount)` | Withdraw collateral (ratio must stay ≥ 150%) |
| `liquidate(user, max_repay)` | Repay up to `max_repay` of `user`'s debt for 110% of it in collateral (ratio < 150%) |
| `redeem(user, amount, min_paid)` | Burn `amount` mUSD of `user`'s debt for $1 of their collateral each, less a 0.5–5% fee that rises with the ratio (ratio ≥ 150%) |
| `cover_bad_debt(amount, min_paid)` | Burn `amount` mUSD of bad debt for its value in reserve coin, less 1% |
| `collat_ratio(user)` | 1e18-scaled collateral ratio (`1.5e18` = 150%) |
| `collateral(user)` / `debt(user)` | Position state |
| `reserve()` / `bad_debt()` | Protocol-held native coin (from mint fees) and unbacked mUSD |

## Quickstart

```bash
mox compile        # compile
mox test           # run the test suite
mox run deploy     # deploy with a mock $2000 oracle on pyevm
```

The price feed is the `native_usd_price_feed` named contract in
`moccasin.toml`. Local networks (`pyevm`, `anvil`) deploy
`tests/mocks/mock_aggregator.vy`; live networks (Ethereum Mainnet or an L2)
use the Chainlink ETH/USD feed address pinned in `moccasin.toml` and refuse to
deploy a mock.

```bash
mox run deploy --network <network> --fork             # dry run against a fork
mox run deploy --network <network> --account <name>   # live deploy + explorer verification
mox run verify --network <network>                    # re-verify the latest recorded deployment
```

Each live network sets `oracle_timeout` under `[networks.<name>.extra_data]`,
and L2 networks with a sequencer uptime feed set `is_l2 = true` and pin
`sequencer_uptime_feed` (the deploy script refuses to deploy to an L2 marked
`is_l2 = true` without one). See `moccasin.toml` for the configured networks,
feed addresses, and required RPC environment variables.

Before deploying, the script checks that the feed is a contract, reports at most
18 decimals and has a fresh, positive answer, and that the sequencer (if any) is
up and past its grace period. After deploying, it reads the contract back to
confirm its parameters. Explorer verification uses Etherscan's v2 API and
requires `ETHERSCAN_API_KEY` in `.env`.

## Tests

The mUSD unit tests deploy `src/mUSD.vy`. Module tests use the harness
contracts in `tests/mocks/`.

| Directory | Contents |
| --- | --- |
| `tests/unitary/tokens/mUSD/` | Production contract wiring, token allowances, and smallest-unit position and reserve accounting |
| `tests/unitary/modules/cdp/` | One file per behavior: deposit, mint, burn, withdraw, liquidate, redeem, oracle, collateral ratio, reentrancy |
| `tests/unitary/modules/erc20/` | The token on its own: transfers, allowances, mint/burn, metadata, permit |
| `tests/integration/` | Multi-step `cdp` position lifecycles (open/close, rescue, liquidation with bought mUSD, the mint fee offsetting the redemption fee at 150%) |
| `tests/fuzz/` | Hypothesis on `cdp`: exact mint/withdraw bounds, and a stateful model of mint fees, liquidations, bad debt, reserve cover and redemptions checking solvency invariants |
| `tests/mocks/` | Module harnesses (`cdp`, `erc20`), a mock Chainlink feed, and a contract position holder (rejecting the native coin, reentrancy) |

```bash
mox test tests/unitary   # fast unit tests only
mox test tests/fuzz      # property + stateful fuzzing (~45s)
FUZZ_EXAMPLES=1000 mox test tests/fuzz   # deeper stateful run (~10 min)
```

The stateful model checks after every step that:

- every position, balance, reserve and bad debt match an independent reference
  model;
- total debt plus bad debt equals mUSD supply exactly;
- the native coin the contract holds equals total collateral plus the reserve,
  and none is created or destroyed;
- a liquidation not capped by `max_repay` leaves the position at 150% or more,
  and a redemption never lowers the redeemed position's ratio;
- a position that owes mUSD always has collateral, so unbacked mUSD only ever
  shows up as bad debt;
- replaying the contract's events alone rebuilds every position, the reserve
  and the bad debt.

The model mirrors the contract's formulas, so each payout is also checked
against bounds stated independently of them: the mint fee is at least 0.5%,
a redeemer gets between $0.95 and $0.995 per mUSD, a liquidator between par and
110%, debt is written off only when the collateral is worth less than it, and
bad-debt cover always leaves the 1% swap fee in the reserve. Targeted rules
send positions into each liquidation branch (partial, close-out, write-off) and
let a keeper redeem and cover bad debt, so every run exercises those paths.

## Status

ministable has not been audited. Live networks are configured (with
`prompt_live = true`), but don't deploy to production before an outside review
of the frozen code, such as a competitive audit.
