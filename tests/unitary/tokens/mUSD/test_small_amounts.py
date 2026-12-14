"""Smallest-unit money flows through the deployed mUSD contract."""

import boa
import pytest
from eth_account import Account

from tests.utils.constants import MAX_UINT256
from tests.utils.helpers import max_mintable, to_feed_price
from tests.utils.permit import sign_permit


# ================= Positions and token balances =================


@pytest.mark.parametrize("amount", [1, 2, 3])
def test_small_position_closes_exactly(stable, borrower, amount):
    initial = boa.env.get_balance(borrower)
    # 1 wei of ETH pays the rounded-up mint fee; `amount` wei remains as collateral.
    stable.deposit(value=amount + 1, sender=borrower)
    stable.mint(amount, sender=borrower)
    assert stable.collateral(borrower) == amount
    assert stable.reserve() == 1
    assert stable.debt(borrower) == stable.balanceOf(borrower) == amount
    assert stable.totalSupply() == amount

    stable.burn(amount, sender=borrower)
    stable.withdraw(amount, sender=borrower)

    assert stable.debt(borrower) == 0
    assert stable.collat_ratio(borrower) == MAX_UINT256
    assert stable.totalSupply() == 0
    assert stable.balanceOf(borrower) == stable.collateral(borrower) == 0
    assert boa.env.get_balance(stable.address) == stable.reserve() == 1
    assert boa.env.get_balance(borrower) == initial - 1


def test_two_wei_collateral_enforces_mint_and_withdraw_limits(stable, oracle, borrower):
    # 1 wei of ETH cannot mint because the rounded-up 1-wei mint fee leaves 0 collateral.
    stable.deposit(value=1, sender=borrower)
    with boa.reverts(dev="[cdp] undercollateralized"):
        stable.mint(1, sender=borrower)

    stable.deposit(value=1, sender=borrower)
    limit = max_mintable(2, oracle.answer())
    stable.mint(limit, sender=borrower)

    with boa.reverts(dev="[cdp] undercollateralized"):
        stable.mint(1, sender=borrower)
    with boa.reverts(dev="[cdp] undercollateralized"):
        stable.withdraw(1, sender=borrower)

    assert stable.debt(borrower) == limit
    assert stable.totalSupply() == stable.balanceOf(borrower) == limit
    assert stable.collateral(borrower) == 1
    assert stable.reserve() == 1
    assert boa.env.get_balance(stable.address) == 2


def test_one_wei_adjustments_leave_other_position_intact(stable, borrower, recipient):
    stable.deposit(value=2, sender=recipient)
    stable.mint(1, sender=recipient)
    stable.deposit(value=3, sender=borrower)
    stable.mint(2, sender=borrower)

    stable.burn(1, sender=borrower)
    stable.withdraw(1, sender=borrower)

    for owner in (borrower, recipient):
        assert stable.debt(owner) == 1
        assert stable.collateral(owner) == stable.balanceOf(owner) == 1
    assert stable.totalSupply() == 2
    assert stable.reserve() == 2
    assert boa.env.get_balance(stable.address) == 4


@pytest.mark.parametrize("authorization", ["approve", "permit"])
def test_one_wei_allowance_is_consumed_once(stable, borrower, recipient, authorization):
    holder = Account.create()
    stable.deposit(value=2, sender=borrower)
    stable.mint(1, sender=borrower)
    assert stable.transfer(holder.address, 1, sender=borrower)

    if authorization == "permit":
        deadline = boa.env.timestamp + 60
        signature = sign_permit(stable, holder, recipient, 1, deadline)
        stable.permit(holder.address, recipient, 1, deadline, *signature, sender=recipient)
        assert stable.nonces(holder.address) == 1
    else:
        assert stable.approve(recipient, 1, sender=holder.address)
    assert stable.allowance(holder.address, recipient) == 1

    assert stable.transferFrom(holder.address, recipient, 1, sender=recipient)
    with boa.reverts(dev="[erc20] insufficient allowance"):
        stable.transferFrom(holder.address, recipient, 1, sender=recipient)
    assert stable.allowance(holder.address, recipient) == 0
    assert stable.balanceOf(holder.address) == stable.balanceOf(borrower) == 0
    assert stable.balanceOf(recipient) == stable.totalSupply() == 1
    assert stable.debt(borrower) == 1
    assert stable.debt(recipient) == stable.debt(holder.address) == 0


# ================= Redemption and liquidation =================


def test_one_wei_redemption_checks_minimum_payout(stable, oracle, borrower, recipient):
    # At $0.50, one mUSD base unit buys one native wei after fees.
    oracle.set_answer(to_feed_price(1) // 2)
    stable.deposit(value=5, sender=borrower)
    stable.mint(1, sender=borrower)  # 1 wei fee -> 4 wei collateral, 1 wei reserve
    stable.transfer(recipient, 1, sender=borrower)
    initial = boa.env.get_balance(recipient)

    with boa.reverts(dev="[cdp] slippage"):
        stable.redeem(borrower, 1, 2, sender=recipient)
    with boa.reverts(dev="[cdp] min paid amount must be greater than zero (0)."):
        stable.redeem(borrower, 1, 0, sender=recipient)

    assert stable.redeem(borrower, 1, 1, sender=recipient) == 1
    assert boa.env.get_balance(recipient) == initial + 1
    assert stable.collateral(borrower) == 3
    assert stable.reserve() == 1
    assert boa.env.get_balance(stable.address) == 4
    assert stable.debt(borrower) == 0
    assert stable.balanceOf(recipient) == stable.totalSupply() == 0


def test_one_wei_redemption_with_zero_quote_reverts(stable, borrower):
    stable.deposit(value=2, sender=borrower)
    stable.mint(1, sender=borrower)
    with boa.reverts(dev="[cdp] slippage"):
        stable.redeem(borrower, 1, 1, sender=borrower)
    assert stable.collateral(borrower) == stable.debt(borrower) == 1
    assert stable.balanceOf(borrower) == stable.totalSupply() == 1


@pytest.mark.parametrize(
    "collateral, debt, price, seized, remaining_debt, bad_debt",
    [
        pytest.param(6, 5, 1, 1, 4, 0, id="partial"),
        pytest.param(1, 1000, 1400, 0, 999, 0, id="partial-zero-payout"),
        pytest.param(1, 1, 1, 1, 0, 0, id="fully-covered"),
        pytest.param(1, 2, 1, 1, 0, 1, id="write-off"),
    ],
)
def test_liquidation_capped_at_one_wei(
    stable, oracle, borrower, liquidator, collateral, debt, price, seized, remaining_debt, bad_debt
):
    # Deposit +1 wei to cover the 1-wei rounded-up mint fee so `collateral` remains.
    stable.deposit(value=collateral + 1, sender=borrower)
    stable.mint(debt, sender=borrower)
    stable.transfer(liquidator, 1, sender=borrower)
    oracle.set_answer(to_feed_price(price))
    initial = boa.env.get_balance(liquidator)

    assert stable.liquidate(borrower, 1, sender=liquidator) == 1

    assert boa.env.get_balance(liquidator) == initial + seized
    assert stable.collateral(borrower) == collateral - seized
    assert stable.reserve() == 1
    assert boa.env.get_balance(stable.address) == collateral - seized + 1
    assert stable.debt(borrower) == remaining_debt
    assert stable.bad_debt() == bad_debt
    assert stable.balanceOf(liquidator) == 0
    assert stable.totalSupply() == stable.balanceOf(borrower) == remaining_debt + bad_debt


@pytest.mark.parametrize("debt", [3, 4], ids=["fully-covered", "insolvent"])
def test_one_wei_cap_below_required_closeout_reverts(stable, oracle, borrower, liquidator, debt):
    stable.deposit(value=4, sender=borrower)
    stable.mint(debt, sender=borrower)  # 1 wei fee -> 3 wei collateral
    stable.transfer(liquidator, 1, sender=borrower)
    oracle.set_answer(to_feed_price(1))

    with boa.reverts(dev="[cdp] repay too small"):
        stable.liquidate(borrower, 1, sender=liquidator)

    assert stable.collateral(borrower) == 3
    assert stable.reserve() == 1
    assert boa.env.get_balance(stable.address) == 4
    assert stable.totalSupply() == stable.debt(borrower) == debt
    assert stable.balanceOf(liquidator) == 1
    assert stable.bad_debt() == 0


# ================= Reserve and bad-debt cover =================


def test_cover_one_wei_of_bad_debt_checks_minimum_payout(
    stable, oracle, borrower, liquidator
):
    oracle.set_answer(to_feed_price(2))
    # 6 wei deposited -> 1 wei mint fee goes to reserve, 5 wei stays as collateral.
    stable.deposit(value=6, sender=borrower)
    stable.mint(6, sender=borrower)
    stable.transfer(liquidator, 4, sender=borrower)

    # At $0.75 the 5 wei are worth 3: the liquidator repays 3 at par.
    oracle.set_answer(to_feed_price(3) // 4)
    assert stable.liquidate(borrower, 3, sender=liquidator) == 3
    assert stable.bad_debt() == stable.totalSupply() == 3
    assert stable.reserve() == stable.balanceOf(liquidator) == 1

    # At $2.00 a 1-wei cover quotes 0 ETH and must revert on `min_paid`.
    oracle.set_answer(to_feed_price(2))
    with boa.reverts(dev="[cdp] slippage"):
        stable.cover_bad_debt(1, 1, sender=liquidator)

    # At $0.75 a 1-wei cover pays 1 wei of ETH from the reserve.
    oracle.set_answer(to_feed_price(3) // 4)
    with boa.reverts(dev="[cdp] slippage"):
        stable.cover_bad_debt(1, 2, sender=liquidator)
    with boa.reverts(dev="[cdp] min paid amount must be greater than zero (0)."):
        stable.cover_bad_debt(1, 0, sender=liquidator)

    initial = boa.env.get_balance(liquidator)
    assert stable.cover_bad_debt(1, 1, sender=liquidator) == 1

    assert stable.bad_debt() == stable.totalSupply() == 2
    assert stable.reserve() == boa.env.get_balance(stable.address) == 0
    assert stable.balanceOf(liquidator) == 0
    assert boa.env.get_balance(liquidator) == initial + 1
