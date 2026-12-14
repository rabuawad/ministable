import boa
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from tests.utils.constants import (
    ETH,
    LIQUIDATION_PENALTY,
    MAX_UINT256,
    MIN_COLLAT_RATIO,
    MINT_FEE,
    PRECISION,
)
from tests.utils.helpers import max_debt_for_collateral, max_mintable, mint_fee, price_scaled

collateral_st = st.integers(min_value=1, max_value=10_000 * ETH)
# $1 to $1M with 8-decimal precision.
feed_price_st = st.integers(min_value=10**8, max_value=10**6 * 10**8)


@settings(max_examples=200, deadline=None)
@given(collateral=collateral_st, feed_price=feed_price_st)
def test_max_mint_is_exact_bound(cdp, oracle, borrower, collateral, feed_price):
    """`max_mintable` succeeds and one wei more reverts, for any collateral and price."""
    limit = max_mintable(collateral, feed_price)
    assume(limit > 0)

    with boa.env.anchor():
        boa.env.set_balance(borrower, collateral)
        oracle.set_answer(feed_price)
        cdp.deposit(value=collateral, sender=borrower)

        with boa.reverts(dev="[cdp] undercollateralized"):
            cdp.mint(limit + 1, sender=borrower)

        cdp.mint(limit, sender=borrower)
        assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO
        # The fee is at least 0.5% of the minted value, and at most 1 wei over.
        fee = cdp.reserve()
        assert fee * price_scaled(feed_price) >= limit * MINT_FEE
        assert (fee - 1) * price_scaled(feed_price) < limit * MINT_FEE


@settings(max_examples=200, deadline=None)
@given(
    collateral=collateral_st,
    feed_price=feed_price_st,
    fraction=st.integers(min_value=0, max_value=100),
)
def test_max_withdraw_is_exact_bound(
    cdp, oracle, borrower, collateral, feed_price, fraction
):
    """After minting, withdrawing past the 150% line always reverts."""
    debt = max_mintable(collateral, feed_price) * fraction // 100
    assume(debt > 0)

    with boa.env.anchor():
        boa.env.set_balance(borrower, collateral)
        oracle.set_answer(feed_price)
        cdp.deposit(value=collateral, sender=borrower)
        cdp.mint(debt, sender=borrower)

        remaining = collateral - mint_fee(debt, feed_price)
        # Smallest collateral that still backs `debt` (no mint fee on withdraw).
        required = next(
            c
            for c in _candidates(debt, feed_price)
            if max_debt_for_collateral(c, feed_price) >= debt
        )
        free = remaining - required

        with boa.reverts(dev="[cdp] undercollateralized"):
            cdp.withdraw(free + 1, sender=borrower)

        if free > 0:
            cdp.withdraw(free, sender=borrower)
        assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO


def _candidates(debt: int, feed_price: int):
    # Analytical lower bound, then step up past integer-division rounding.
    c = debt * MIN_COLLAT_RATIO // (feed_price * 10**10)
    while True:
        yield c
        c += 1


@settings(max_examples=250, deadline=None)
@given(
    collateral=st.one_of(
        st.integers(min_value=2, max_value=10_000),
        st.integers(min_value=1, max_value=10_000 * ETH),
    ),
    open_price=feed_price_st,
    drop_bps=st.integers(min_value=1, max_value=3_000),
)
def test_partial_liquidation_always_restores_min_ratio(
    cdp, oracle, borrower, liquidator, collateral, open_price, drop_bps
):
    """Across dust and whale ranges, an uncapped partial liquidation above 110%
    always leaves the position at or above 150% and never seizes more than `collateral`."""
    debt = max_mintable(collateral, open_price)
    assume(debt > 0)
    rem_collateral = collateral - mint_fee(debt, open_price)
    crash_price = max(open_price * (10_000 - drop_bps) // 10_000, 1)
    p = price_scaled(crash_price)
    value = (rem_collateral * p // PRECISION) * PRECISION
    assume(LIQUIDATION_PENALTY * debt <= value < MIN_COLLAT_RATIO * debt)

    with boa.env.anchor():
        boa.env.set_balance(borrower, collateral)
        oracle.set_answer(open_price)
        cdp.deposit(value=collateral, sender=borrower)
        cdp.mint(debt, sender=borrower)
        cdp.transfer(liquidator, debt, sender=borrower)

        oracle.set_answer(crash_price)
        repaid = cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)

        assert 0 < repaid <= debt
        assert cdp.collateral(borrower) <= rem_collateral
        assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO
        assert cdp.totalSupply() == cdp.debt(borrower) + cdp.bad_debt()
