# pragma version ~=0.4.3
# pragma nonreentrancy on
"""
@title Test harness for the `cdp` module
@notice Wires `cdp` into a stablecoin the same way
        `src/mUSD.vy` does, minus the plain-transfer
        `__default__`, so the module is tested on its own.
"""


from modules.cdp.interfaces import IAggregatorV3


from modules.tokens import erc20
initializes: erc20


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
    cdp.collat_ratio,
    cdp.ORACLE,
    cdp.ORACLE_TIMEOUT,
    cdp.SEQUENCER_UPTIME_FEED,
    cdp.collateral,
    cdp.debt,
    cdp.reserve,
    cdp.bad_debt,
)


@deploy
@payable
def __init__(
    oracle: IAggregatorV3,
    oracle_timeout_: uint256,
    sequencer_uptime_feed_: IAggregatorV3,
):
    erc20.__init__("ministable", "mUSD", 18, "ministable", "1")
    cdp.__init__(oracle, oracle_timeout_, sequencer_uptime_feed_)
