from src import mUSD
from tests.mocks.deployers import CDP_HARNESS, ERC20_HARNESS
from tests.utils.constants import (
    LIQUIDATION_PENALTY,
    MAX_REDEMPTION_FEE,
    MIN_COLLAT_RATIO,
    MINT_FEE,
    ORACLE_DECIMALS,
    ORACLE_TIMEOUT,
    PRECISION,
    REDEMPTION_FEE,
    REDEMPTION_FEE_SLOPE,
    ZERO_ADDRESS,
)


def deploy_stable(oracle, timeout=ORACLE_TIMEOUT, sequencer=ZERO_ADDRESS):
    """The production mUSD contract. Module tests use the harnesses below."""
    return mUSD.deploy(
        "ministable", "mUSD", 18, "ministable", "1", oracle, timeout, sequencer
    )


def deploy_erc20(
    name="ministable", symbol="mUSD", decimals=18, name_eip712="ministable", version_eip712="1"
):
    """The `erc20` test harness, with `mint`/`burn` exposed."""
    return ERC20_HARNESS.deploy(name, symbol, decimals, name_eip712, version_eip712)


def deploy_cdp(oracle, timeout=ORACLE_TIMEOUT, sequencer=ZERO_ADDRESS):
    """The `cdp` test harness."""
    return CDP_HARNESS.deploy(oracle, timeout, sequencer)


def held_collateral(cdp, accounts) -> int:
    """Collateral `cdp` owes: every listed position plus the reserve."""
    return sum(cdp.collateral(a) for a in accounts) + cdp.reserve()


def to_feed_price(usd: int, decimals: int = ORACLE_DECIMALS) -> int:
    """Whole-dollar ETH/USD price in a Chainlink feed's format."""
    return usd * 10**decimals


def price_scaled(feed_price: int, decimals: int = ORACLE_DECIMALS) -> int:
    """USD price of 1 ETH, 1e18-scaled (mirrors `_price`)."""
    return feed_price * 10 ** (18 - decimals)


def mint_fee(
    amount: int,
    feed_price: int,
    decimals: int = ORACLE_DECIMALS,
) -> int:
    """Collateral wei charged as the one-time mint fee (mirrors `mint`)."""
    p = price_scaled(feed_price, decimals)
    return -(-amount * MINT_FEE // p)


def max_debt_for_collateral(
    collateral: int,
    feed_price: int,
    decimals: int = ORACLE_DECIMALS,
) -> int:
    """Largest debt `collateral` wei can back without paying a mint fee (mirrors `_collat_ratio`)."""
    value = collateral * price_scaled(feed_price, decimals) // PRECISION
    return value * PRECISION // MIN_COLLAT_RATIO


def max_mintable(
    collateral: int,
    feed_price: int,
    decimals: int = ORACLE_DECIMALS,
    existing_debt: int = 0,
) -> int:
    """Largest new `amount` that can be minted from `collateral` wei at `feed_price` (mirrors `mint`)."""
    p = price_scaled(feed_price, decimals)
    max_total = collateral * p // MIN_COLLAT_RATIO
    if max_total <= existing_debt:
        return 0
    lo, hi = 0, max_total - existing_debt
    while lo < hi:
        mid = (lo + hi + 1) // 2
        fee = -(-mid * MINT_FEE // p)
        if fee <= collateral and (
            ((collateral - fee) * p // PRECISION) * PRECISION // (existing_debt + mid)
            >= MIN_COLLAT_RATIO
        ):
            lo = mid
        else:
            hi = mid - 1
    return lo


def redemption_fee(ratio: int) -> int:
    """1e18-scaled redemption fee for a position at `ratio` (mirrors `redeem`)."""
    return min(
        REDEMPTION_FEE + (ratio - MIN_COLLAT_RATIO) * REDEMPTION_FEE_SLOPE // PRECISION,
        MAX_REDEMPTION_FEE,
    )


def filter_logs(contract, event_name: str, computation=None) -> list:
    """Decoded logs of `contract`'s last call (or of `computation`) named `event_name`."""
    logs = (
        contract.get_logs(computation)
        if computation is not None
        else contract.get_logs()
    )
    return [log for log in logs if type(log).__name__ == event_name]


def liquidation(
    collateral: int,
    debt: int,
    feed_price: int,
    max_repay: int,
    decimals: int = ORACLE_DECIMALS,
) -> tuple[int, int, int]:
    """(repaid, seized, written_off) for a liquidation (mirrors `liquidate`)."""
    price = price_scaled(feed_price, decimals)
    value = collateral * price // PRECISION * PRECISION
    if value >= LIQUIDATION_PENALTY * debt:
        step = MIN_COLLAT_RATIO - LIQUIDATION_PENALTY
        needed = MIN_COLLAT_RATIO * debt - value + PRECISION
        repay = min(-(-needed // step), debt, max_repay)
        return repay, min(repay * LIQUIDATION_PENALTY // price, collateral), 0
    if value >= debt * PRECISION:
        return debt, collateral, 0
    repay = value // PRECISION
    return repay, collateral, debt - repay
