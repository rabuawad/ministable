import boa

from tests.utils.constants import ETH, ETH_USD_PRICE, MIN_COLLAT_RATIO, POSITION_DEBT
from tests.utils.helpers import filter_logs, max_mintable, mint_fee, to_feed_price


def test_mint_issues_debt_and_tokens(cdp, borrower):
    """Money Flow: new mUSD → borrower, debt recorded, mint fee → reserve."""
    amount = 1000 * ETH
    fee = mint_fee(amount, ETH_USD_PRICE)
    cdp.deposit(value=ETH, sender=borrower)

    # ================= Execute =================
    cdp.mint(amount, sender=borrower)

    # ================= Verify state =================
    assert cdp.debt(borrower) == amount
    assert cdp.balanceOf(borrower) == amount
    assert cdp.totalSupply() == amount
    assert cdp.collateral(borrower) == ETH - fee
    assert cdp.reserve() == fee
    assert boa.env.get_balance(cdp.address) == ETH


def test_mint_emits_events(cdp, borrower):
    amount = 1000 * ETH
    fee = mint_fee(amount, ETH_USD_PRICE)
    cdp.deposit(value=ETH, sender=borrower)

    cdp.mint(amount, sender=borrower)

    mint_logs = filter_logs(cdp, "Mint")
    assert len(mint_logs) == 1
    assert mint_logs[0].user == borrower
    assert mint_logs[0].amount == amount
    assert mint_logs[0].fee == fee

    transfer_logs = filter_logs(cdp, "Transfer")
    assert len(transfer_logs) == 1
    assert transfer_logs[0].sender == boa.eval("empty(address)")
    assert transfer_logs[0].receiver == borrower
    assert transfer_logs[0].value == amount


def test_mint_zero_reverts(cdp, borrower):
    cdp.deposit(value=ETH, sender=borrower)

    with boa.reverts(dev="[cdp] amount must be greater than zero (0)."):
        cdp.mint(0, sender=borrower)


def test_mint_up_to_limit(cdp, borrower):
    cdp.deposit(value=ETH, sender=borrower)
    limit = max_mintable(ETH, ETH_USD_PRICE)

    cdp.mint(limit, sender=borrower)

    assert cdp.debt(borrower) == limit
    assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO


def test_mint_one_wei_above_limit_reverts(cdp, borrower):
    cdp.deposit(value=ETH, sender=borrower)
    limit = max_mintable(ETH, ETH_USD_PRICE)

    with boa.reverts(dev="[cdp] undercollateralized"):
        cdp.mint(limit + 1, sender=borrower)


def test_mint_in_steps_respects_limit(cdp, borrower):
    cdp.deposit(value=ETH, sender=borrower)
    first = max_mintable(ETH, ETH_USD_PRICE) // 2
    cdp.mint(first, sender=borrower)
    rest = max_mintable(cdp.collateral(borrower), ETH_USD_PRICE, existing_debt=first)
    cdp.mint(rest, sender=borrower)

    assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO
    with boa.reverts(dev="[cdp] undercollateralized"):
        cdp.mint(1, sender=borrower)


def test_mint_without_collateral_reverts(cdp, borrower):
    with boa.reverts(dev="[cdp] undercollateralized"):
        cdp.mint(1, sender=borrower)


def test_mint_fee_rounds_up_preventing_split_dodge(cdp, borrower):
    """Even a 1-wei mint pays at least 1 wei of collateral to the reserve."""
    cdp.deposit(value=ETH, sender=borrower)

    cdp.mint(1, sender=borrower)

    assert cdp.reserve() == 1
    assert cdp.collateral(borrower) == ETH - 1


def test_mint_limit_tracks_price(cdp, oracle, borrower):
    cdp.deposit(value=ETH, sender=borrower)
    first = max_mintable(ETH, ETH_USD_PRICE)
    cdp.mint(first, sender=borrower)

    oracle.set_answer(to_feed_price(4000))
    more = max_mintable(
        cdp.collateral(borrower), to_feed_price(4000), existing_debt=first
    )
    cdp.mint(more, sender=borrower)
    assert cdp.debt(borrower) == first + more
    assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO


def test_transferring_musd_does_not_move_debt(cdp, borrower_position, recipient):
    cdp.transfer(recipient, POSITION_DEBT, sender=borrower_position)

    assert cdp.debt(borrower_position) == POSITION_DEBT
    assert cdp.debt(recipient) == 0
