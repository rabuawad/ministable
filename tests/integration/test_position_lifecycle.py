import boa

from tests.utils.constants import ETH, ETH_USD_PRICE, MAX_UINT256, MIN_COLLAT_RATIO
from tests.utils.helpers import liquidation, max_mintable, mint_fee, to_feed_price


def test_open_and_close_position(cdp, borrower):
    """Money Flow: ETH in → mint fee to reserve, mUSD out → mUSD burned → ETH back."""
    borrower_eth = boa.env.get_balance(borrower)
    fee = mint_fee(2000 * ETH, ETH_USD_PRICE)

    # ================= Open =================
    cdp.deposit(value=2 * ETH + fee, sender=borrower)
    cdp.mint(2000 * ETH, sender=borrower)
    assert cdp.collat_ratio(borrower) == 2 * 10**18
    assert cdp.reserve() == fee

    # ================= Close =================
    cdp.burn(2000 * ETH, sender=borrower)
    cdp.withdraw(2 * ETH, sender=borrower)

    # ================= Verify =================
    assert cdp.collateral(borrower) == 0
    assert cdp.debt(borrower) == 0
    assert cdp.totalSupply() == 0
    assert boa.env.get_balance(cdp.address) == fee
    assert boa.env.get_balance(borrower) == borrower_eth - fee


def test_rising_price_frees_collateral(cdp, oracle, borrower):
    cdp.deposit(value=2 * ETH, sender=borrower)
    cdp.mint(max_mintable(2 * ETH, to_feed_price(2000)), sender=borrower)

    # At $2000 the position is maxed out, so nothing can be withdrawn.
    with boa.reverts(dev="[cdp] undercollateralized"):
        cdp.withdraw(1, sender=borrower)

    # At $4000 half the remaining collateral covers the same debt.
    oracle.set_answer(to_feed_price(4000))
    remaining = cdp.collateral(borrower)
    withdrawn = remaining // 2
    cdp.withdraw(withdrawn, sender=borrower)

    assert cdp.collateral(borrower) == remaining - withdrawn
    assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO


def test_liquidation_with_purchased_musd(
    cdp, oracle, borrower, liquidator, recipient
):
    """Liquidator buys mUSD from a third party, then liquidates the borrower
    back to 150%. The borrower keeps the rest of their ETH."""
    # ================= Setup =================
    fee = mint_fee(1000 * ETH, ETH_USD_PRICE)
    cdp.deposit(value=ETH + fee, sender=borrower)
    cdp.mint(1000 * ETH, sender=borrower)

    cdp.deposit(value=5 * ETH + fee, sender=recipient)
    cdp.mint(1000 * ETH, sender=recipient)
    cdp.transfer(liquidator, 1000 * ETH, sender=recipient)  # off-chain purchase

    liquidator_eth = boa.env.get_balance(liquidator)

    # ================= Execute =================
    oracle.set_answer(to_feed_price(1200))
    cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)

    # ================= Verify =================
    # At $1200 (120%) the liquidator repays 750 mUSD for $825 of ETH,
    # leaving the borrower with 250 mUSD of debt against $375 of ETH.
    # The 3 wei on top is `liquidate`'s collateral-value flooring margin.
    repaid, seized, _ = liquidation(ETH, 1000 * ETH, to_feed_price(1200), MAX_UINT256)
    assert repaid == 750 * ETH + 3
    assert boa.env.get_balance(liquidator) == liquidator_eth + seized
    assert cdp.balanceOf(liquidator) == 1000 * ETH - repaid
    assert cdp.debt(borrower) == 1000 * ETH - repaid
    assert cdp.collateral(borrower) == ETH - seized
    assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO

    # The seller's position is unaffected and still healthy.
    assert cdp.debt(recipient) == 1000 * ETH
    assert cdp.collat_ratio(recipient) >= MIN_COLLAT_RATIO

    # Outstanding supply equals outstanding debt; ETH held equals collateral + reserve.
    assert cdp.totalSupply() == cdp.debt(borrower) + cdp.debt(recipient)
    assert boa.env.get_balance(cdp.address) == (
        cdp.collateral(recipient) + cdp.collateral(borrower) + cdp.reserve()
    )


def test_partial_repay_rescues_position(cdp, oracle, borrower, liquidator):
    """Burning debt after a price drop lifts the position back above 150%."""
    fee = mint_fee(1000 * ETH, ETH_USD_PRICE)
    cdp.deposit(value=ETH + fee, sender=borrower)
    cdp.mint(1000 * ETH, sender=borrower)
    oracle.set_answer(to_feed_price(1400))
    assert cdp.collat_ratio(borrower) < MIN_COLLAT_RATIO

    cdp.burn(200 * ETH, sender=borrower)  # $1400 / $800 = 175%

    assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO
    with boa.reverts(dev="[cdp] position healthy"):
        cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)


def test_topping_up_collateral_rescues_position(cdp, oracle, borrower, liquidator):
    fee = mint_fee(1000 * ETH, ETH_USD_PRICE)
    cdp.deposit(value=ETH + fee, sender=borrower)
    cdp.mint(1000 * ETH, sender=borrower)
    oracle.set_answer(to_feed_price(1400))

    cdp.deposit(value=ETH, sender=borrower)  # $2800 / $1000 = 280%

    assert cdp.collat_ratio(borrower) == 28 * 10**17
    with boa.reverts(dev="[cdp] position healthy"):
        cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)


def test_mint_and_get_redeemed_costs_a_dollar_per_musd(cdp, borrower, recipient):
    """At 150% the mint fee matches the redemption fee the borrower keeps, so
    minting mUSD, selling it and being redeemed costs exactly $1 of collateral
    per mUSD: dumping freshly minted mUSD on redeemers is never free."""
    debt = 1000 * ETH
    deposit = 3 * ETH // 4 + mint_fee(debt, ETH_USD_PRICE)  # 0.75 ETH backs it at 150%
    cdp.deposit(value=deposit, sender=borrower)
    cdp.mint(debt, sender=borrower)
    assert cdp.collat_ratio(borrower) == MIN_COLLAT_RATIO

    cdp.transfer(recipient, debt, sender=borrower)  # sold
    cdp.redeem(borrower, debt, 1, sender=recipient)

    assert cdp.debt(borrower) == 0
    spent = deposit - cdp.collateral(borrower)
    assert spent * 2000 == debt

