# pragma version ~=0.4.3
# pragma nonreentrancy on
"""
@title Test harness for the `cdp` module
@notice Wires `cdp` into a stablecoin the same way
        `src/mUSD.vy` does, minus the plain-transfer
        `__default__`, so the module is tested on its own.
"""


from modules.cdp.interfaces import IAggregatorV3


from snekmate.auth import ownable as ow
initializes: ow


from modules.tokens import erc20
initializes: erc20[ownable := ow]


from modules.cdp import cdp
initializes: cdp[erc20 := erc20]


exports: (
    erc20.__interface__,
    cdp.deposit,
    cdp.withdraw,
    cdp.mint,
    cdp.burn,
    cdp.liquidate,
    cdp.redeem,
    cdp.cover_bad_debt,
    cdp.buy_surplus,
    cdp.debt,
    cdp.surplus,
    cdp.collat_ratio,
    cdp.MIN_COLLAT_RATIO,
    cdp.SEQUENCER_GRACE_PERIOD,
    cdp.LIQUIDATION_PENALTY,
    cdp.REDEMPTION_FEE,
    cdp.SWAP_FEE,
    cdp.MAX_STABILITY_FEE,
    cdp.ORACLE,
    cdp.ORACLE_TIMEOUT,
    cdp.SEQUENCER_UPTIME_FEED,
    cdp.STABILITY_FEE,
    cdp.collateral,
    cdp.debt_shares,
    cdp.total_debt_shares,
    cdp.rate_index,
    cdp.last_accrual,
    cdp.reserve,
    cdp.bad_debt,
)


@deploy
@payable
def __init__(
    oracle: IAggregatorV3,
    oracle_timeout_: uint256,
    sequencer_uptime_feed_: IAggregatorV3,
    stability_fee_: uint256,
):
    ow.__init__()
    erc20.__init__("ministable", "mUSD", 18, "ministable", "1")
    cdp.__init__(oracle, oracle_timeout_, sequencer_uptime_feed_, stability_fee_)
