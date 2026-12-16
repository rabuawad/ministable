"""Deploy mUSD.

    mox run deploy                                      # pyevm, mock price feed
    mox run deploy --network anvil                      # anvil, mock price feed
    mox run deploy --network <network> --account <name> # live deploy + verification

Collateral is ETH (the chain's native currency), priced by the
`native_usd_price_feed` named contract in moccasin.toml.
Live networks must pin its address there and set `oracle_timeout`
(the feed's heartbeat plus a buffer) under `extra_data`; only local
networks deploy a mock. L2 networks set `is_l2 = true` under `extra_data`
and pin a `sequencer_uptime_feed`.
"""

from pathlib import Path

import boa
from boa.contracts.abi.abi_contract import ABIContract
from moccasin.boa_tools import VyperContract
from moccasin.config import Network, get_active_network

from script._common import (
    ZERO_ADDRESS,
    console,
    format_duration,
    format_network,
    is_dev_network,
    print_ok,
    print_step,
    print_summary,
    require,
    verify_contract,
)
from src import mUSD

IAggregatorV3 = boa.load_vyi(
    str(Path(__file__).parents[1] / "modules/cdp/interfaces/IAggregatorV3.vyi")
)

NAME = "ministable"
SYMBOL = "mUSD"
DECIMALS = 18
EIP712_NAME = NAME
EIP712_VERSION = "1"

PRICE_FEED = "native_usd_price_feed"
SEQUENCER_FEED = "sequencer_uptime_feed"
# mUSD scales answers up to 18 decimals, so feeds can't report more.
MAX_PRICE_FEED_DECIMALS = 18
# Used on local networks only; live networks must set `oracle_timeout`.
DEV_ORACLE_TIMEOUT = 3600
# Mirrors `SEQUENCER_GRACE_PERIOD` in modules/cdp/cdp.vy, which mUSD does not export.
SEQUENCER_GRACE_PERIOD = 3600


# ================= Price & sequencer feeds =================


def _oracle_timeout(network: Network) -> int:
    timeout = network.extra_data.get("oracle_timeout")
    if timeout is None and is_dev_network(network):
        return DEV_ORACLE_TIMEOUT
    # `bool` is an `int` subclass: `oracle_timeout = true` must not read as 1s.
    require(
        isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0,
        f"No `oracle_timeout` for network '{network.name}'. Set it under "
        f"[networks.{network.name}.extra_data] to the feed's heartbeat plus a buffer.",
    )
    return timeout


def _get_price_feed(network: Network) -> ABIContract | VyperContract:
    # Without a pinned address moccasin falls back to the mock deployer
    # script, which is limited to local networks.
    named = network.get_named_contract(PRICE_FEED)
    pinned = named is not None and named.address is not None
    require(
        pinned or is_dev_network(network),
        f"No `{PRICE_FEED}` address for network '{network.name}'. "
        f"Set it under [networks.{network.name}.contracts.{PRICE_FEED}] in moccasin.toml.",
    )
    return network.manifest_named(PRICE_FEED, abi=IAggregatorV3)


def _check_price_feed(feed: ABIContract | VyperContract, timeout: int) -> float:
    require(
        len(boa.env.get_code(feed.address)) > 0,
        f"No contract at price feed {feed.address}.",
    )

    decimals = feed.decimals()
    require(
        decimals <= MAX_PRICE_FEED_DECIMALS,
        f"Price feed reports {decimals} decimals, mUSD supports at most {MAX_PRICE_FEED_DECIMALS}.",
    )

    _, answer, _, updated_at, _ = feed.latestRoundData()
    require(answer > 0, f"Price feed returned a non-positive answer ({answer}).")
    age = boa.env.timestamp - updated_at
    require(
        age <= timeout,
        f"Price feed answer is {age}s old (max {timeout}s); mUSD would revert on every price read.",
    )
    price = answer / 10**decimals
    print_ok(
        f"Price feed [cyan]{feed.address}[/] "
        f"([green]${price:,.2f}[/], {decimals} decimals, updated {format_duration(age)} ago)"
    )
    return price


def _get_sequencer_feed(network: Network) -> ABIContract | None:
    named = network.get_named_contract(SEQUENCER_FEED)
    address = named.address if named is not None else None
    is_l2 = bool(network.extra_data.get("is_l2", False))
    require(
        address is not None or not is_l2,
        f"No `{SEQUENCER_FEED}` address for L2 network '{network.name}'. "
        f"Set it under [networks.{network.name}.contracts.{SEQUENCER_FEED}] in moccasin.toml.",
    )
    return IAggregatorV3.at(address) if address is not None else None


def _check_sequencer_feed(feed: ABIContract) -> int:
    require(
        len(boa.env.get_code(feed.address)) > 0,
        f"No contract at sequencer uptime feed {feed.address}.",
    )
    _, answer, started_at, _, _ = feed.latestRoundData()
    require(answer == 0, "Sequencer uptime feed reports the sequencer is down.")
    up_for = boa.env.timestamp - started_at
    require(
        started_at > 0 and up_for > SEQUENCER_GRACE_PERIOD,
        f"Sequencer has been up for {up_for}s, inside the {SEQUENCER_GRACE_PERIOD}s grace period.",
    )
    print_ok(
        f"Sequencer feed [cyan]{feed.address}[/] (up for {format_duration(up_for)})"
    )
    return up_for


# ================= mUSD =================


def _check_deployment(
    stable: VyperContract,
    feed_address: str,
    timeout: int,
    sequencer_address: str,
) -> None:
    require(stable.ORACLE() == feed_address, "ORACLE does not match the price feed.")
    require(
        stable.ORACLE_TIMEOUT() == timeout,
        "ORACLE_TIMEOUT does not match the network's `oracle_timeout`.",
    )
    require(
        stable.SEQUENCER_UPTIME_FEED() == sequencer_address,
        "SEQUENCER_UPTIME_FEED does not match the network's sequencer feed.",
    )
    require(
        (stable.name(), stable.symbol(), stable.decimals())
        == (NAME, SYMBOL, DECIMALS),
        "Token metadata does not match the deploy parameters.",
    )
    _, name, version, _, verifying_contract, _, _ = stable.eip712Domain()
    require(
        (name, version, verifying_contract)
        == (EIP712_NAME, EIP712_VERSION, stable.address),
        "EIP-712 domain does not match the deploy parameters.",
    )


def deploy() -> VyperContract:
    network = get_active_network()
    console.rule(f"[bold]Deploying {NAME} ({SYMBOL})[/]")
    print_step(
        f"Network [bold]{format_network(network)}[/] • Deployer [cyan]{boa.env.eoa}[/]"
    )

    # Read the whole network config before `_get_price_feed`, which may
    # deploy a mock: a config error must not cost a transaction.
    timeout = _oracle_timeout(network)
    sequencer = _get_sequencer_feed(network)
    feed = _get_price_feed(network)

    price = _check_price_feed(feed, timeout)
    sequencer_address = sequencer.address if sequencer is not None else ZERO_ADDRESS
    sequencer_display = "[dim]None (disabled)[/]"
    if sequencer is not None:
        up_for = _check_sequencer_feed(sequencer)
        sequencer_display = f"[cyan]{sequencer.address}[/] (up {format_duration(up_for)})"

    stable: VyperContract = mUSD.deploy(
        NAME,
        SYMBOL,
        DECIMALS,
        EIP712_NAME,
        EIP712_VERSION,
        feed.address,
        timeout,
        sequencer_address,
    )
    _check_deployment(stable, feed.address, timeout, sequencer_address)
    verification_status = verify_contract(network, stable)

    print_summary(
        f"{NAME} ({SYMBOL}) Deployed",
        [
            ("Contract", f"[bold cyan]{stable.address}[/]"),
            ("Network", format_network(network)),
            ("Deployer", str(boa.env.eoa)),
            ("Price Feed", f"[cyan]{feed.address}[/] ([green]${price:,.2f}[/])"),
            ("Oracle Timeout", format_duration(timeout)),
            ("Sequencer Feed", sequencer_display),
            ("Post-Deploy Check", "[bold green]Passed[/]"),
            ("Verification", verification_status),
        ],
    )
    return stable


def moccasin_main() -> VyperContract:
    return deploy()
