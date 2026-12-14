import boa
import pytest

from tests.mocks.deployers import MOCK_AGGREGATOR
from tests.utils.constants import (
    ETH,
    ETH_USD_PRICE,
    MAX_UINT256,
    MIN_COLLAT_RATIO,
    ORACLE_TIMEOUT,
    POSITION_COLLATERAL,
    POSITION_DEBT,
    SEQUENCER_GRACE_PERIOD,
)
from tests.utils.helpers import deploy_cdp, max_mintable, to_feed_price

SEQUENCER_UP = 0
SEQUENCER_DOWN = 1


def test_mock_reports_8_decimals(oracle):
    assert oracle.decimals() == 8


def test_price_at_timeout_is_fresh(cdp, borrower):
    cdp.deposit(value=ETH, sender=borrower)
    boa.env.time_travel(seconds=ORACLE_TIMEOUT)

    cdp.mint(1, sender=borrower)

    assert cdp.debt(borrower) == 1


def test_refreshed_price_unblocks(cdp, oracle, borrower):
    cdp.deposit(value=ETH, sender=borrower)
    boa.env.time_travel(seconds=ORACLE_TIMEOUT + 1)
    oracle.set_answer(to_feed_price(2000))

    cdp.mint(1, sender=borrower)


def test_negative_price_reverts(cdp, oracle, borrower):
    cdp.deposit(value=ETH, sender=borrower)
    oracle.set_answer(-1)

    with boa.reverts(dev="[cdp] invalid price"):
        cdp.mint(1, sender=borrower)


# ================= Deployment parameters =================


def test_zero_oracle_timeout_reverts(oracle):
    with boa.reverts(dev="[cdp] zero oracle timeout"):
        deploy_cdp(oracle.address, timeout=0)


def test_custom_oracle_timeout(oracle, borrower):
    cdp = deploy_cdp(oracle.address, timeout=2 * ORACLE_TIMEOUT)
    cdp.deposit(value=ETH, sender=borrower)
    boa.env.time_travel(seconds=2 * ORACLE_TIMEOUT)

    cdp.mint(1, sender=borrower)

    boa.env.time_travel(seconds=1)
    with boa.reverts(dev="[cdp] stale price"):
        cdp.mint(1, sender=borrower)


# ================= Feed decimals =================


@pytest.mark.parametrize("decimals", [0, 6, 8, 18])
def test_feed_decimals_price_the_same(borrower, decimals):
    """$2000 reads as $2000 whatever the feed's decimals."""
    feed = MOCK_AGGREGATOR.deploy(to_feed_price(2000, decimals), decimals)
    cdp = deploy_cdp(feed.address)
    limit = max_mintable(POSITION_COLLATERAL, to_feed_price(2000, decimals), decimals)
    assert limit == max_mintable(POSITION_COLLATERAL, ETH_USD_PRICE)

    cdp.deposit(value=POSITION_COLLATERAL, sender=borrower)
    with boa.reverts(dev="[cdp] undercollateralized"):
        cdp.mint(limit + 1, sender=borrower)
    cdp.mint(limit, sender=borrower)

    assert cdp.collat_ratio(borrower) >= MIN_COLLAT_RATIO


def test_feed_with_more_than_18_decimals_reverts():
    feed = MOCK_AGGREGATOR.deploy(to_feed_price(2000, 19), 19)

    with boa.reverts(dev="[cdp] unsupported oracle decimals"):
        deploy_cdp(feed.address)


# ================= L2 sequencer =================


@pytest.fixture
def sequencer():
    feed = MOCK_AGGREGATOR.deploy(SEQUENCER_UP, 0)
    # Up since well before the grace period.
    boa.env.time_travel(seconds=SEQUENCER_GRACE_PERIOD + 1)
    return feed


@pytest.fixture
def l2_cdp(oracle, sequencer, borrower):
    oracle.set_answer(ETH_USD_PRICE)
    cdp = deploy_cdp(oracle.address, sequencer=sequencer.address)
    cdp.deposit(value=POSITION_COLLATERAL, sender=borrower)
    cdp.mint(POSITION_DEBT, sender=borrower)
    return cdp


def test_sequencer_feed_is_set(l2_cdp, sequencer):
    assert l2_cdp.SEQUENCER_UPTIME_FEED() == sequencer.address


def test_sequencer_up_allows_price_reads(l2_cdp, borrower):
    l2_cdp.mint(1, sender=borrower)


def test_sequencer_grace_period(l2_cdp, sequencer, oracle, borrower):
    sequencer.set_answer(SEQUENCER_UP)  # just came back up

    with boa.reverts(dev="[cdp] sequencer grace period"):
        l2_cdp.mint(1, sender=borrower)

    boa.env.time_travel(seconds=SEQUENCER_GRACE_PERIOD)
    oracle.set_answer(ETH_USD_PRICE)
    with boa.reverts(dev="[cdp] sequencer grace period"):
        l2_cdp.mint(1, sender=borrower)

    boa.env.time_travel(seconds=1)
    l2_cdp.mint(1, sender=borrower)


def test_exits_work_while_sequencer_down(l2_cdp, sequencer, borrower):
    """Repaying and withdrawing a debt-free position never read the price."""
    sequencer.set_answer(SEQUENCER_DOWN)
    collateral = l2_cdp.collateral(borrower)

    l2_cdp.burn(POSITION_DEBT, sender=borrower)
    l2_cdp.withdraw(collateral, sender=borrower)
    l2_cdp.deposit(value=ETH, sender=borrower)

    assert l2_cdp.debt(borrower) == 0
    assert l2_cdp.collateral(borrower) == ETH


# ================= Every priced entrypoint is guarded =================
# Each call below reads the price, with arguments that pass every check
# before that read. A bad feed must stop all of them: one that skipped the
# guard would value collateral at a price nobody can trust.


def _bad_feed(mode, oracle, sequencer):
    if mode == "stale":
        boa.env.time_travel(seconds=ORACLE_TIMEOUT + 1)
    elif mode == "invalid":
        oracle.set_answer(0)
    elif mode == "sequencer down":
        sequencer.set_answer(SEQUENCER_DOWN)
    elif mode == "sequencer uninitialised":
        sequencer.set_started_at(0)
    elif mode == "sequencer grace period":
        sequencer.set_answer(SEQUENCER_UP)  # just came back up


BAD_FEEDS = {
    "stale": "[cdp] stale price",
    "invalid": "[cdp] invalid price",
    "sequencer down": "[cdp] sequencer down",
    "sequencer uninitialised": "[cdp] sequencer down",
    "sequencer grace period": "[cdp] sequencer grace period",
}

# (call, revert reason on a good feed). Liquidating a healthy position
# reverts anyway, but only after the price read that tells it is healthy.
PRICED_CALLS = {
    "mint": (lambda cdp, user: cdp.mint(1, sender=user), None),
    "withdraw with debt": (lambda cdp, user: cdp.withdraw(1, sender=user), None),
    "liquidate": (
        lambda cdp, user: cdp.liquidate(user, MAX_UINT256, sender=user),
        "[cdp] position healthy",
    ),
    "redeem": (lambda cdp, user: cdp.redeem(user, ETH, 1, sender=user), None),
    "cover_bad_debt": (lambda cdp, user: cdp.cover_bad_debt(ETH, 1, sender=user), None),
    "collat_ratio": (lambda cdp, user: cdp.collat_ratio(user), None),
}


@pytest.fixture
def priced_cdp(l2_cdp, oracle, borrower, liquidator):
    """`l2_cdp` with some bad debt on the books, so `cover_bad_debt` gets as
    far as its price read, and `borrower` holding a fresh 200% position."""
    l2_cdp.deposit(value=10 * ETH, sender=liquidator)
    l2_cdp.mint(POSITION_DEBT, sender=liquidator)
    oracle.set_answer(to_feed_price(900))
    l2_cdp.liquidate(borrower, MAX_UINT256, sender=liquidator)
    assert l2_cdp.bad_debt() > 0

    oracle.set_answer(ETH_USD_PRICE)
    l2_cdp.deposit(value=POSITION_COLLATERAL, sender=borrower)
    l2_cdp.mint(POSITION_DEBT // 2, sender=borrower)
    return l2_cdp


@pytest.mark.parametrize("call", PRICED_CALLS)
@pytest.mark.parametrize("mode", BAD_FEEDS)
def test_bad_feed_blocks_every_priced_call(priced_cdp, oracle, sequencer, borrower, call, mode):
    fn, good_feed_revert = PRICED_CALLS[call]
    with boa.env.anchor():
        if good_feed_revert is None:
            fn(priced_cdp, borrower)
        else:
            with boa.reverts(dev=good_feed_revert):
                fn(priced_cdp, borrower)

    _bad_feed(mode, oracle, sequencer)

    with boa.reverts(dev=BAD_FEEDS[mode]):
        fn(priced_cdp, borrower)
