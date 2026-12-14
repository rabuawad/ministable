import boa

from tests.utils.constants import (
    ORACLE_TIMEOUT,
    PRECISION,
    ZERO_ADDRESS,
)


def test_parameters(cdp, oracle):
    assert cdp.ORACLE() == oracle.address
    assert cdp.ORACLE_TIMEOUT() == ORACLE_TIMEOUT
    assert cdp.SEQUENCER_UPTIME_FEED() == ZERO_ADDRESS
    assert cdp.STABILITY_FEE() == 0


def test_initial_state(cdp):
    assert cdp.rate_index() == PRECISION
    assert cdp.last_accrual() == boa.env.evm.patch.timestamp
    assert cdp.total_debt_shares() == 0
    assert cdp.reserve() == 0
    assert cdp.bad_debt() == 0
    assert cdp.balanceOf(cdp.address) == 0
    assert cdp.totalSupply() == 0
