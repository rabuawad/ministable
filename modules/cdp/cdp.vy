# pragma version ~=0.4.3
# pragma nonreentrancy on
"""
@title CDP Engine Backed by the Native Coin
@custom:contract-name cdp
@notice Positions, mint fee, liquidations, bad debt, redemptions,
        the reserve and the oracle. Users lock the chain's native
        coin via `deposit` and mint the stablecoin against it at a
        minimum 150% collateral ratio, paying a one-time mint fee
        from collateral into the protocol's reserve. Positions
        below 150% can be liquidated back to 150%: the liquidator
        repays debt and receives 110% of it in collateral. Debt
        that a position's collateral cannot cover becomes bad
        debt, which callers can retire against the reserve. Anyone
        can redeem the stablecoin for $1 of collateral from a
        healthy position.

        Collateral is sent with `raw_call` only after the
        accounting is done.
@license GNU Affero General Public License v3.0 only
@author rabuawad
"""


# @dev We import the `IAggregatorV3` interface
# for the Chainlink native coin / FIAT price feed.
from .interfaces import IAggregatorV3


# @dev We import and use the `erc20` module,
# which tracks the stablecoin minted against
# the collateral.
from ..tokens import erc20
uses: erc20


# @dev Minimum collateral ratio, 1e18-scaled (150%).
MIN_COLLAT_RATIO: constant(uint256) = 15 * 10**17


# @dev Chainlink L2 sequencer uptime feed answer when the
# sequencer is up (1 means down).
SEQUENCER_UP: constant(int256) = 0


# @dev Time the L2 sequencer must have been back up
# before prices are trusted again, in seconds.
SEQUENCER_GRACE_PERIOD: constant(uint256) = 3600


# @dev Collateral a liquidator receives per mSTABLE repaid, valued
# at the oracle price, 1e18-scaled (110%: a 10% bonus).
LIQUIDATION_PENALTY: constant(uint256) = 11 * 10**17


# @dev One-time fee charged on `mint`, paid from the borrower's
# collateral into the `reserve`, 1e18-scaled (0.5%). Redeemed
# borrowers keep `REDEMPTION_FEE`, so matching it here ensures
# redeem-and-reopen loops are not free.
MINT_FEE: constant(uint256) = 5 * 10**15


# @dev Share of a redemption's collateral left with the borrower
# whose position is redeemed, at a 150% ratio, 1e18-scaled (0.5%).
# The fee rises with the ratio, so redeemers reach for the riskiest
# positions first and safer borrowers are paid more when redeemed.
REDEMPTION_FEE: constant(uint256) = 5 * 10**15


# @dev Extra redemption fee per 100% of collateral ratio above
# `MIN_COLLAT_RATIO`, 1e18-scaled (1%).
REDEMPTION_FEE_SLOPE: constant(uint256) = 10**16


# @dev Cap on the redemption fee, reached at a 600% ratio,
# 1e18-scaled (5%). It keeps every healthy position redeemable,
# so the peg floor never drops below $0.95.
MAX_REDEMPTION_FEE: constant(uint256) = 5 * 10**16


# @dev Spread the protocol keeps when paying reserve collateral for
# bad debt, 1e18-scaled (1%). Keeps `cover_bad_debt` safely above
# typical 0.5% Chainlink deviation thresholds against oracle lag.
SWAP_FEE: constant(uint256) = 10**16


# @dev Constant to calculate the precision.
PRECISION: constant(uint256) = 10**18


# @dev The native coin / FIAT price feed.
ORACLE: public(immutable(IAggregatorV3))


# @dev Maximum age of an oracle answer, in seconds.
# Set per network at deployment: the feed's heartbeat
# plus a buffer.
ORACLE_TIMEOUT: public(immutable(uint256))


# @dev Scales an oracle answer to the 1e18-scaled FIAT
# price of the native coin, so that `amount * _price() // 1e18`
# is the FIAT value of `amount` wei at 18 decimals,
# whatever the decimals of the feed.
PRICE_SCALE: immutable(uint256)


# @dev The Chainlink L2 sequencer uptime feed, or
# `empty(address)` on networks without a sequencer.
SEQUENCER_UPTIME_FEED: public(immutable(IAggregatorV3))


# @dev Returns the collateral (in wei)
# locked by an `address`.
collateral: public(HashMap[address, uint256])


# @dev Returns the mSTABLE debt of an `address`.
debt: public(HashMap[address, uint256])


# @dev Returns the collateral (in wei) collected from mint fees
# and held to cover bad debt.
reserve: public(uint256)


# @dev Returns the mSTABLE in circulation that no position
# owes: debt written off when a position's collateral could not
# cover it, not yet covered by the reserve.
bad_debt: public(uint256)


# @dev Emitted when `user` locks `amount` wei
# of collateral.
event Deposit:
    user: indexed(address)
    amount: uint256


# @dev Emitted when `user` withdraws `amount`
# wei of collateral.
event Withdraw:
    user: indexed(address)
    amount: uint256


# @dev Emitted when `user` mints `amount` mSTABLE
# against their collateral, moving `fee` wei of
# collateral into the reserve.
event Mint:
    user: indexed(address)
    amount: uint256
    fee: uint256


# @dev Emitted when `user` burns `amount` mSTABLE
# to repay their debt.
event Burn:
    user: indexed(address)
    amount: uint256


# @dev Emitted when `liquidator` burns `repaid` mSTABLE
# of `user`'s debt and receives `seized` wei of
# their collateral. `written_off` is debt the collateral
# could not cover, moved to `bad_debt`.
event Liquidate:
    liquidator: indexed(address)
    user: indexed(address)
    repaid: uint256
    seized: uint256
    written_off: uint256


# @dev Emitted when `redeemer` burns `amount` mSTABLE of
# `user`'s debt and receives `paid` wei of their
# collateral.
event Redeem:
    redeemer: indexed(address)
    user: indexed(address)
    amount: uint256
    paid: uint256


# @dev Emitted when `caller` burns `amount` mSTABLE of
# bad debt and receives `paid` wei of collateral
# from the reserve.
event CoverBadDebt:
    caller: indexed(address)
    amount: uint256
    paid: uint256


@deploy
@payable
def __init__(
    oracle: IAggregatorV3,
    oracle_timeout_: uint256,
    sequencer_uptime_feed_: IAggregatorV3,
):
    assert oracle_timeout_ > 0 # dev: [cdp] zero oracle timeout
    oracle_decimals: uint8 = staticcall oracle.decimals()
    assert oracle_decimals <= 18 # dev: [cdp] unsupported oracle decimals
    ORACLE = oracle
    ORACLE_TIMEOUT = oracle_timeout_
    # @dev The native coin has 18 decimals.
    PRICE_SCALE = 10 ** (18 - convert(oracle_decimals, uint256))
    SEQUENCER_UPTIME_FEED = sequencer_uptime_feed_


# @dev Locks the sent native coin as collateral for `msg.sender`.
@payable
@external
def deposit():
    self._deposit(msg.sender, msg.value)


# @dev Withdraws `amount` wei of the caller's collateral. The
# caller must stay above the minimum ratio.
@external
def withdraw(amount: uint256):
    assert amount > 0 # dev: [cdp] amount must be greater than zero (0).
    self.collateral[msg.sender] -= amount
    assert self._collat_ratio(msg.sender) >= MIN_COLLAT_RATIO # dev: [cdp] undercollateralized
    log Withdraw(user=msg.sender, amount=amount)
    raw_call(msg.sender, b"", value=amount)


# @dev Mints `amount` mSTABLE against the caller's collateral.
# A one-time `MINT_FEE` of the minted value is moved from the
# caller's collateral to the `reserve` before the 150% check
# (effective starting ratio >= 150.5%), rounded up so tiny
# mints cannot split around the fee.
@external
def mint(amount: uint256):
    assert amount > 0 # dev: [cdp] amount must be greater than zero (0).
    p: uint256 = self._price()
    fee: uint256 = (amount * MINT_FEE + p - 1) // p
    c: uint256 = self.collateral[msg.sender]
    assert fee <= c # dev: [cdp] undercollateralized
    c -= fee
    d: uint256 = self.debt[msg.sender] + amount
    assert (c * p // PRECISION) * PRECISION // d >= MIN_COLLAT_RATIO # dev: [cdp] undercollateralized
    self.collateral[msg.sender] = c
    self.reserve += fee
    self.debt[msg.sender] = d
    erc20._mint(msg.sender, amount)
    log Mint(user=msg.sender, amount=amount, fee=fee)


# @dev Burns `amount` mSTABLE to repay the caller's debt.
@external
def burn(amount: uint256):
    self.debt[msg.sender] -= amount
    erc20._burn(msg.sender, amount)
    log Burn(user=msg.sender, amount=amount)


# @dev Returns the 1e18-scaled collateral ratio of `user`.
@view
@external
def collat_ratio(user: address) -> uint256:
    return self._collat_ratio(user)


# @dev Liquidates an undercollateralized `user`. The caller
# repays up to `max_repay` mSTABLE of their debt and receives
# `LIQUIDATION_PENALTY` (110%) of it in collateral. Returns
# the mSTABLE repaid.
#
# If the collateral covers 110% of the debt, the liquidator
# repays only what brings the position back to 150%, and
# the borrower keeps the rest of their collateral. If it covers
# the debt but not 110% of it, the liquidator repays the whole
# debt and takes all of the collateral, so the bonus shrinks
# to zero at 100% and no debt is written off. Otherwise the
# liquidator repays the collateral's full value, takes all of
# it, and the rest of the debt becomes bad debt. No bonus is
# paid below 100%: the borrower has no equity left to fund it,
# so it would only add to the bad debt that mSTABLE holders carry.
@external
def liquidate(user: address, max_repay: uint256) -> uint256:
    assert max_repay > 0 # dev: [cdp] max repay amount must be greater than zero (0).
    d: uint256 = self.debt[user]
    assert d > 0 # dev: [cdp] position healthy
    p: uint256 = self._price()
    c: uint256 = self.collateral[user]
    # @dev FIAT value of the collateral, 1e18-scaled (`usd`) and
    # 1e36-scaled (`value`). Floored as in `_collat_ratio`, so
    # `needed` below is positive.
    usd: uint256 = c * p // PRECISION
    value: uint256 = usd * PRECISION
    assert value // d < MIN_COLLAT_RATIO # dev: [cdp] position healthy

    repay: uint256 = 0
    seized: uint256 = 0
    written_off: uint256 = 0
    if value >= LIQUIDATION_PENALTY * d:
        # @dev Solve (value - 1.1x) / (d - x) = 1.5 for x,
        # rounding up so the position ends at or above 150%.
        # `+ PRECISION` covers the collateral value flooring
        # by up to 1 wei after the repay.
        needed: uint256 = MIN_COLLAT_RATIO * d - value + PRECISION
        step: uint256 = MIN_COLLAT_RATIO - LIQUIDATION_PENALTY
        repay = min(min((needed + step - 1) // step, d), max_repay)
        seized = repay * LIQUIDATION_PENALTY // p
        self.debt[user] = d - repay
    else:
        # @dev Par, not 110%: `written_off` is then the true
        # shortfall, and the payout is continuous with the
        # `repay = d` case at exactly 100%.
        repay = min(d, usd)
        assert max_repay >= repay # dev: [cdp] repay too small
        seized = c
        written_off = d - repay
        self.debt[user] = 0
        self.bad_debt += written_off

    self.collateral[user] -= seized
    erc20._burn(msg.sender, repay)
    log Liquidate(liquidator=msg.sender, user=user, repaid=repay, seized=seized, written_off=written_off)
    raw_call(msg.sender, b"", value=seized)
    return repay


# @dev Swaps `amount` of the caller's mSTABLE for $1 of collateral
# per mSTABLE from `user`'s position, at the oracle price,
# less the redemption fee, which stays with the borrower.
# This puts a floor under the peg. Only healthy positions
# can be redeemed; the redeemer picks which, and pays
# more for safer ones. Reverts if the collateral paid is
# below `min_paid`. Returns the collateral paid, in wei.
@external
def redeem(user: address, amount: uint256, min_paid: uint256) -> uint256:
    assert amount > 0 # dev: [cdp] amount must be greater than zero (0).
    assert min_paid > 0 # dev: [cdp] min paid amount must be greater than zero (0).
    d: uint256 = self.debt[user]
    assert amount <= d # dev: [cdp] repay exceeds debt
    p: uint256 = self._price()
    ratio: uint256 = (self.collateral[user] * p // PRECISION) * PRECISION // d
    assert ratio >= MIN_COLLAT_RATIO # dev: [cdp] position unhealthy
    # @dev Fee: `REDEMPTION_FEE` at 150%, plus `REDEMPTION_FEE_SLOPE` per
    # 100% above it, up to `MAX_REDEMPTION_FEE`. Capped before scaling so
    # extreme ratios cannot overflow.
    excess: uint256 = min(
        ratio - MIN_COLLAT_RATIO,
        (MAX_REDEMPTION_FEE - REDEMPTION_FEE) * PRECISION // REDEMPTION_FEE_SLOPE,
    )
    fee: uint256 = REDEMPTION_FEE + excess * REDEMPTION_FEE_SLOPE // PRECISION
    paid: uint256 = amount * (PRECISION - fee) // p
    assert paid >= min_paid # dev: [cdp] slippage
    self.debt[user] = d - amount
    self.collateral[user] -= paid
    erc20._burn(msg.sender, amount)
    log Redeem(redeemer=msg.sender, user=user, amount=amount, paid=paid)
    raw_call(msg.sender, b"", value=paid)
    return paid


# @dev Burns `amount` mSTABLE of bad debt from the caller and
# pays them its value in native coin from the reserve, at the
# oracle price, less `SWAP_FEE`, which stays in the reserve.
# Reverts if the collateral paid is below `min_paid`. Returns
# the collateral paid, in wei.
@external
def cover_bad_debt(amount: uint256, min_paid: uint256) -> uint256:
    assert amount > 0 # dev: [cdp] amount must be greater than zero (0).
    assert min_paid > 0 # dev: [cdp] min paid amount must be greater than zero (0).
    assert amount <= self.bad_debt # dev: [cdp] cover exceeds bad debt
    paid: uint256 = amount * (PRECISION - SWAP_FEE) // self._price()
    assert paid >= min_paid # dev: [cdp] slippage
    assert paid <= self.reserve # dev: [cdp] not enough reserve
    self.bad_debt -= amount
    self.reserve -= paid
    erc20._burn(msg.sender, amount)
    log CoverBadDebt(caller=msg.sender, amount=amount, paid=paid)
    raw_call(msg.sender, b"", value=paid)
    return paid


# @dev Credits `amount` wei, already received, to `user`.
# `deposit` and plain native coin transfers to the contract
# wrapping this module both land here.
@internal
def _deposit(user: address, amount: uint256):
    assert amount > 0 # dev: [cdp] zero deposit
    self.collateral[user] += amount
    log Deposit(user=user, amount=amount)


# @dev The FIAT price of the native coin, 1e18-scaled. Reverts while
# the L2 sequencer is down, and for `SEQUENCER_GRACE_PERIOD` seconds
# after it comes back, so positions aren't liquidated on prices users
# could not react to.
@view
@internal
def _price() -> uint256:
    round_id: uint80 = 0
    answer: int256 = 0
    started_at: uint256 = 0
    updated_at: uint256 = 0
    answered_in_round: uint80 = 0
    if SEQUENCER_UPTIME_FEED.address != empty(address):
        round_id, answer, started_at, updated_at, answered_in_round = staticcall SEQUENCER_UPTIME_FEED.latestRoundData()
        assert answer == SEQUENCER_UP # dev: [cdp] sequencer down
        # @dev Arbitrum reports 0 before the feed is initialised.
        assert started_at > 0 # dev: [cdp] sequencer down
        assert block.timestamp - started_at > SEQUENCER_GRACE_PERIOD # dev: [cdp] sequencer grace period

    round_id, answer, started_at, updated_at, answered_in_round = staticcall ORACLE.latestRoundData()
    assert answer > 0 # dev: [cdp] invalid price
    assert block.timestamp - updated_at <= ORACLE_TIMEOUT # dev: [cdp] stale price
    return convert(answer, uint256) * PRICE_SCALE


@view
@internal
def _collat_ratio(user: address) -> uint256:
    d: uint256 = self.debt[user]
    if d == 0:
        return max_value(uint256)
    value: uint256 = self.collateral[user] * self._price() // PRECISION
    return value * PRECISION // d
