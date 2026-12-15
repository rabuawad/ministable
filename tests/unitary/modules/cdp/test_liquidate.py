import boa
import pytest

from tests.utils.constants import (
    ETH,
    ETH_USD_PRICE,
    LIQUIDATION_PRICE,
    MAX_UINT256,
    MIN_COLLAT_RATIO,
    POSITION_COLLATERAL,
    POSITION_DEBT,
    PRECISION,
    SWAP_FEE,
)
from tests.utils.helpers import (
    deploy_cdp,
    filter_logs,
    liquidation,
    max_mintable,
    mint_fee,
    to_feed_price,
)

# At $1400 the default position (1 ETH, 1000 mUSD) is at 140%: repaying
# 250 mUSD for $275 of ETH brings it back to exactly 150%.
PARTIAL_PRICE = to_feed_price(1400)
PARTIAL_REPAY = 250 * ETH
# At $1050 the position is at 105%: its ETH covers the debt, but not 110% of it.
COVERED_PRICE = to_feed_price(1050)
# At $900 the position is at 90%: the liquidator repays its ETH's $900
# value at par, with no bonus, and the other 100 mUSD is written off.
INSOLVENT_PRICE = to_feed_price(900)


# ================= Partial liquidation =================


def test_partial_liquidation_restores_min_ratio(
    cdp, oracle, borrower_position, funded_liquidator
):
    """Money Flow: liquidator mUSD → burned, 110% of it in borrower ETH → liquidator."""
    borrower, liquidator = borrower_position, funded_liquidator
    liquidator_eth = boa.env.get_balance(liquidator)
    supply = cdp.totalSupply()
    oracle.set_answer(PARTIAL_PRICE)
    repaid, seized, _ = liquidation(POSITION_COLLATERAL, POSITION_DEBT, PARTIAL_PRICE, MAX_UINT256)
    assert repaid == PARTIAL_REPAY

    assert cdp.liquidate(borrower, MAX_UINT256, sender=liquidator) == repaid

    assert cdp.debt(borrower) == POSITION_DEBT - repaid
    assert cdp.collateral(borrower) == POSITION_COLLATERAL - seized
    assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO
    assert cdp.collat_ratio(borrower) < MIN_COLLAT_RATIO + 10**9
    assert cdp.balanceOf(liquidator) == POSITION_DEBT - repaid
    assert cdp.totalSupply() == supply - repaid
    assert boa.env.get_balance(liquidator) == liquidator_eth + seized
    # The liquidator's bonus: $1.10 of ETH per $1 repaid.
    assert repaid * 11 // 10 - 1400 < seized * 1400 <= repaid * 11 // 10


def test_over_ask_is_capped(cdp, oracle, borrower_position, funded_liquidator):
    oracle.set_answer(PARTIAL_PRICE)

    cdp.liquidate(borrower_position, POSITION_DEBT, sender=funded_liquidator)

    assert cdp.debt(borrower_position) == POSITION_DEBT - PARTIAL_REPAY


def test_small_repay_improves_ratio(cdp, oracle, borrower_position, funded_liquidator):
    oracle.set_answer(PARTIAL_PRICE)
    ratio = cdp.collat_ratio(borrower_position)

    cdp.liquidate(borrower_position, 100 * ETH, sender=funded_liquidator)

    assert cdp.debt(borrower_position) == POSITION_DEBT - 100 * ETH
    assert ratio < cdp.collat_ratio(borrower_position) < MIN_COLLAT_RATIO

    # Still unhealthy, so anyone can finish the job.
    cdp.liquidate(borrower_position, MAX_UINT256, sender=funded_liquidator)
    assert cdp.collat_ratio(borrower_position) >= MIN_COLLAT_RATIO


def test_zero_repay_reverts(cdp, oracle, borrower_position, funded_liquidator):
    oracle.set_answer(PARTIAL_PRICE)

    with boa.reverts(dev="[cdp] max repay amount must be greater than zero (0)."):
        cdp.liquidate(borrower_position, 0, sender=funded_liquidator)


def test_liquidate_emits_events(cdp, oracle, borrower_position, funded_liquidator):
    borrower, liquidator = borrower_position, funded_liquidator
    oracle.set_answer(PARTIAL_PRICE)
    _, seized, _ = liquidation(POSITION_COLLATERAL, POSITION_DEBT, PARTIAL_PRICE, MAX_UINT256)

    cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)
    logs = filter_logs(cdp, "Liquidate")
    transfer_logs = filter_logs(cdp, "Transfer")

    assert len(logs) == 1
    assert (logs[0].liquidator, logs[0].user) == (liquidator, borrower)
    assert (logs[0].repaid, logs[0].seized, logs[0].written_off) == (PARTIAL_REPAY, seized, 0)
    assert len(transfer_logs) == 1
    assert transfer_logs[0].sender == liquidator
    assert transfer_logs[0].value == PARTIAL_REPAY


def test_liquidate_leaves_liquidator_position_untouched(
    cdp, oracle, borrower_position, funded_liquidator
):
    liquidator = funded_liquidator
    collateral, debt = cdp.collateral(liquidator), cdp.debt(liquidator)
    oracle.set_answer(PARTIAL_PRICE)

    cdp.liquidate(borrower_position, MAX_UINT256, sender=liquidator)

    assert cdp.collateral(liquidator) == collateral
    assert cdp.debt(liquidator) == debt


# ================= Insolvent positions and bad debt =================


def test_insolvent_position_is_closed_and_written_off(
    cdp, oracle, borrower_position, funded_liquidator
):
    borrower, liquidator = borrower_position, funded_liquidator
    liquidator_eth = boa.env.get_balance(liquidator)
    oracle.set_answer(INSOLVENT_PRICE)
    repaid, seized, written_off = liquidation(
        POSITION_COLLATERAL, POSITION_DEBT, INSOLVENT_PRICE, MAX_UINT256
    )
    assert seized == POSITION_COLLATERAL
    assert repaid == 900 * ETH
    assert written_off == POSITION_DEBT - 900 * ETH  # the true shortfall

    cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)
    log = filter_logs(cdp, "Liquidate")[0]

    assert (log.repaid, log.seized, log.written_off) == (repaid, seized, written_off)
    assert cdp.debt(borrower) == 0
    assert cdp.collateral(borrower) == 0
    assert boa.env.get_balance(liquidator) == liquidator_eth + POSITION_COLLATERAL
    # The gap between supply and debt is bad debt.
    assert cdp.bad_debt() == written_off
    # Every mUSD is still owed by a position or recorded as bad debt.
    assert cdp.totalSupply() == cdp.debt(liquidator) + cdp.bad_debt()


@pytest.mark.parametrize("usd", [1000, 1050, 1099, 1100])
def test_covered_position_repays_whole_debt(
    cdp, oracle, borrower_position, funded_liquidator, usd
):
    """From 100% to 110% the liquidator repays all of the debt for all of
    the ETH: the bonus shrinks to zero at 100% and nothing is written off.
    At exactly 110% the partial branch's repay is capped at the whole debt,
    and the full 10% bonus takes exactly all of the collateral."""
    borrower, liquidator = borrower_position, funded_liquidator
    liquidator_eth = boa.env.get_balance(liquidator)
    oracle.set_answer(to_feed_price(usd))

    repaid = cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)
    log = filter_logs(cdp, "Liquidate")[0]

    assert repaid == POSITION_DEBT
    assert (log.repaid, log.seized, log.written_off) == (POSITION_DEBT, POSITION_COLLATERAL, 0)
    assert cdp.debt(borrower) == 0
    assert cdp.collateral(borrower) == 0
    assert cdp.bad_debt() == 0
    assert boa.env.get_balance(liquidator) == liquidator_eth + POSITION_COLLATERAL
    assert cdp.totalSupply() == cdp.debt(liquidator)


def test_covered_position_requires_full_repay(
    cdp, oracle, borrower_position, funded_liquidator
):
    oracle.set_answer(COVERED_PRICE)

    with boa.reverts(dev="[cdp] repay too small"):
        cdp.liquidate(borrower_position, POSITION_DEBT - 1, sender=funded_liquidator)

    cdp.liquidate(borrower_position, POSITION_DEBT, sender=funded_liquidator)


@pytest.mark.parametrize("feed_price", [to_feed_price(1000) - 1, to_feed_price(999)])
def test_no_bonus_below_par(cdp, oracle, borrower_position, funded_liquidator, feed_price):
    """Below 100% the liquidator pays the collateral's full value: the payout is
    continuous with the 100% case, and only the true shortfall is written off."""
    borrower, liquidator = borrower_position, funded_liquidator
    liquidator_eth = boa.env.get_balance(liquidator)
    oracle.set_answer(feed_price)
    value = POSITION_COLLATERAL * feed_price * 10**10 // PRECISION

    repaid = cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)
    log = filter_logs(cdp, "Liquidate")[0]

    assert repaid == value
    assert (log.seized, log.written_off) == (POSITION_COLLATERAL, POSITION_DEBT - value)
    assert cdp.bad_debt() == POSITION_DEBT - value
    assert boa.env.get_balance(liquidator) == liquidator_eth + POSITION_COLLATERAL


def test_insolvent_requires_full_repay(cdp, oracle, borrower_position, funded_liquidator):
    oracle.set_answer(INSOLVENT_PRICE)
    repaid, _, _ = liquidation(POSITION_COLLATERAL, POSITION_DEBT, INSOLVENT_PRICE, MAX_UINT256)

    with boa.reverts(dev="[cdp] repay too small"):
        cdp.liquidate(borrower_position, repaid - 1, sender=funded_liquidator)

    cdp.liquidate(borrower_position, repaid, sender=funded_liquidator)


# ================= Reserve as a bad-debt backstop =================


@pytest.fixture
def reserve_cdp(oracle, borrower, liquidator, recipient):
    """A deployment where `recipient` mints a large safe position so mint fees
    stock the reserve, and `borrower` holds the default 1 ETH / 1000 mUSD position."""
    oracle.set_answer(ETH_USD_PRICE)
    cdp = deploy_cdp(oracle.address)
    cdp.deposit(value=80 * ETH, sender=recipient)
    cdp.mint(80_000 * ETH, sender=recipient)  # 0.5% fee = 0.2 ETH in reserve
    cdp.transfer(liquidator, 2_000 * ETH, sender=recipient)
    fee = mint_fee(POSITION_DEBT, ETH_USD_PRICE)
    cdp.deposit(value=POSITION_COLLATERAL + fee, sender=borrower)
    cdp.mint(POSITION_DEBT, sender=borrower)
    return cdp


def test_cover_bad_debt_from_reserve(reserve_cdp, oracle, borrower, liquidator):
    reserve = reserve_cdp.reserve()
    assert reserve > 0

    oracle.set_answer(INSOLVENT_PRICE)
    reserve_cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)
    bad_debt = reserve_cdp.bad_debt()
    assert bad_debt == 100 * ETH

    liquidator_eth = boa.env.get_balance(liquidator)
    expected = bad_debt * (PRECISION - SWAP_FEE) // (INSOLVENT_PRICE * 10**10)
    eth = reserve_cdp.cover_bad_debt(bad_debt, expected, sender=liquidator)
    log = filter_logs(reserve_cdp, "CoverBadDebt")[0]

    # The 1% swap fee stays in the reserve.
    assert eth == expected
    assert (log.caller, log.amount, log.paid) == (liquidator, bad_debt, eth)
    assert reserve_cdp.bad_debt() == 0
    assert reserve_cdp.reserve() == reserve - eth
    assert boa.env.get_balance(liquidator) == liquidator_eth + eth


def test_cover_bad_debt_slippage_reverts(reserve_cdp, oracle, borrower, liquidator):
    oracle.set_answer(INSOLVENT_PRICE)
    reserve_cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)
    bad_debt = reserve_cdp.bad_debt()
    expected = bad_debt * (PRECISION - SWAP_FEE) // (INSOLVENT_PRICE * 10**10)

    with boa.reverts(dev="[cdp] slippage"):
        reserve_cdp.cover_bad_debt(bad_debt, expected + 1, sender=liquidator)

    with boa.reverts(dev="[cdp] min paid amount must be greater than zero (0)."):
        reserve_cdp.cover_bad_debt(bad_debt, 0, sender=liquidator)


def test_cover_more_than_bad_debt_reverts(cdp, oracle, borrower_position, funded_liquidator):
    oracle.set_answer(INSOLVENT_PRICE)
    cdp.liquidate(borrower_position, MAX_UINT256, sender=funded_liquidator)

    with boa.reverts(dev="[cdp] cover exceeds bad debt"):
        cdp.cover_bad_debt(cdp.bad_debt() + 1, 1, sender=funded_liquidator)


def test_cover_without_enough_reserve_reverts(cdp, oracle, borrower_position, funded_liquidator):
    oracle.set_answer(INSOLVENT_PRICE)
    cdp.liquidate(borrower_position, MAX_UINT256, sender=funded_liquidator)

    with boa.reverts(dev="[cdp] not enough reserve"):
        cdp.cover_bad_debt(cdp.bad_debt(), 1, sender=funded_liquidator)


def test_cover_zero_reverts(cdp, funded_liquidator):
    with boa.reverts(dev="[cdp] amount must be greater than zero (0)."):
        cdp.cover_bad_debt(0, 1, sender=funded_liquidator)


# ================= When liquidation is refused =================


def test_liquidate_at_exact_min_ratio_reverts(
    cdp, oracle, borrower_position, funded_liquidator
):
    oracle.set_answer(LIQUIDATION_PRICE)
    assert cdp.collat_ratio(borrower_position) == MIN_COLLAT_RATIO

    with boa.reverts(dev="[cdp] position healthy"):
        cdp.liquidate(borrower_position, MAX_UINT256, sender=funded_liquidator)


def test_liquidate_just_below_min_ratio(
    cdp, oracle, borrower_position, funded_liquidator
):
    oracle.set_answer(LIQUIDATION_PRICE - 1)

    repaid = cdp.liquidate(borrower_position, MAX_UINT256, sender=funded_liquidator)

    assert 0 < repaid < ETH
    assert cdp.collat_ratio(borrower_position) >= MIN_COLLAT_RATIO


def test_rounding_cannot_leave_position_below_min_ratio(oracle, borrower, liquidator):
    """Integer rounding of a minimal repay cannot leave a position
    under 150%."""
    oracle.set_answer(ETH_USD_PRICE)
    cdp = deploy_cdp(oracle.address)
    cdp.deposit(value=10 * ETH, sender=liquidator)
    cdp.mint(POSITION_DEBT, sender=liquidator)

    price = ETH_USD_PRICE * 9_999 // 10_000 * 8_865 // 10_000
    oracle.set_answer(price)
    collateral = 50 * ETH - 1
    cdp.deposit(value=collateral, sender=borrower)
    amount = max_mintable(collateral, price)
    cdp.mint(amount, sender=borrower)

    oracle.set_answer(price - 1)
    assert cdp.collat_ratio(borrower) < MIN_COLLAT_RATIO

    cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)

    assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO


def test_sub_wei_collateral_value_counts_as_healthy(cdp, oracle, borrower):
    """1 wei of debt against 1.7 wei of value is at 170%: the fraction is not
    floored away, and `mint`, `collat_ratio`, `liquidate` and `redeem` agree."""
    oracle.set_answer(to_feed_price(17) // 10)
    cdp.deposit(value=2, sender=borrower)  # 1 wei pays the mint fee
    cdp.mint(1, sender=borrower)

    assert cdp.collateral(borrower) == cdp.debt(borrower) == 1
    assert cdp.collat_ratio(borrower) == 17 * PRECISION // 10
    with boa.reverts(dev="[cdp] position healthy"):
        cdp.liquidate(borrower, 1, sender=borrower)
    # Past the health check: 1 wei of mUSD quotes 0 wei of ETH.
    with boa.reverts(dev="[cdp] slippage"):
        cdp.redeem(borrower, 1, 1, sender=borrower)


def test_liquidate_healthy_reverts(cdp, borrower_position, funded_liquidator):
    with boa.reverts(dev="[cdp] position healthy"):
        cdp.liquidate(borrower_position, MAX_UINT256, sender=funded_liquidator)


def test_liquidate_debt_free_position_reverts(cdp, borrower, funded_liquidator):
    cdp.deposit(value=ETH, sender=borrower)

    with boa.reverts(dev="[cdp] position healthy"):
        cdp.liquidate(borrower, MAX_UINT256, sender=funded_liquidator)


def test_liquidate_without_enough_musd_reverts(
    cdp, oracle, borrower_position, liquidator
):
    oracle.set_answer(PARTIAL_PRICE)

    with boa.reverts(dev="[erc20] burn amount exceeds balance"):
        cdp.liquidate(borrower_position, MAX_UINT256, sender=liquidator)

    assert cdp.debt(borrower_position) == POSITION_DEBT


def test_liquidate_twice_reverts(cdp, oracle, borrower_position, funded_liquidator):
    oracle.set_answer(PARTIAL_PRICE)
    cdp.liquidate(borrower_position, MAX_UINT256, sender=funded_liquidator)

    with boa.reverts(dev="[cdp] position healthy"):
        cdp.liquidate(borrower_position, MAX_UINT256, sender=funded_liquidator)


def test_self_liquidation(cdp, oracle, borrower_position):
    """An underwater borrower can liquidate themselves, keeping the bonus."""
    borrower = borrower_position
    borrower_eth = boa.env.get_balance(borrower)
    oracle.set_answer(PARTIAL_PRICE)
    _, seized, _ = liquidation(POSITION_COLLATERAL, POSITION_DEBT, PARTIAL_PRICE, MAX_UINT256)

    cdp.liquidate(borrower, MAX_UINT256, sender=borrower)

    assert cdp.debt(borrower) == POSITION_DEBT - PARTIAL_REPAY
    assert cdp.balanceOf(borrower) == POSITION_DEBT - PARTIAL_REPAY
    assert boa.env.get_balance(borrower) == borrower_eth + seized
