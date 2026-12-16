"""Verify an already-deployed mUSD on the block explorer.

    mox run verify --network <network>

Targets the latest mUSD deployment moccasin recorded for the network
(in .deployments.db), e.g. when `mox run deploy` succeeded but verification
failed. Sends no transactions.

The constructor arguments are read back from the deployed contract, not
from moccasin.toml, so they match the deployment even if the config has
changed since. The local source must still compile to the deployed code:
check out the commit it was deployed from first.
"""

import boa
from moccasin.boa_tools import VyperContract
from moccasin.config import get_active_network

from script._common import (
    ZERO_ADDRESS,
    console,
    format_duration,
    format_network,
    print_summary,
    require,
    verify_contract,
)
from src import mUSD


def _onchain_constructor_args(stable: VyperContract) -> tuple:
    """`mUSD.__init__`'s arguments, as the deployed contract reports them."""
    _, eip712_name, eip712_version, _, _, _, _ = stable.eip712Domain()
    return (
        stable.name(),
        stable.symbol(),
        stable.decimals(),
        eip712_name,
        eip712_version,
        stable.ORACLE(),
        stable.ORACLE_TIMEOUT(),
        stable.SEQUENCER_UPTIME_FEED(),
    )


def verify() -> VyperContract:
    network = get_active_network()
    console.rule("[bold]Verifying mUSD[/]")

    deployed = network.get_latest_contract_unchecked(
        "mUSD", chain_id=network.chain_id
    )
    require(
        deployed is not None,
        f"No mUSD deployment recorded for network '{network.name}'.",
    )

    # Deployed code is the runtime bytecode followed by the immutables.
    code = boa.env.get_code(deployed.address)
    require(
        code.startswith(mUSD.compiler_data.bytecode_runtime),
        f"The code at {deployed.address} does not match src/mUSD.vy as it "
        "compiles now. Check out the commit it was deployed from.",
    )

    stable: VyperContract = mUSD.at(deployed.address)
    args = _onchain_constructor_args(stable)
    name, symbol, decimals, eip712_name, eip712_version, oracle, timeout, sequencer = args
    # `at()` doesn't know the constructor arguments, which the explorer needs
    # to match the creation bytecode.
    stable.ctor_calldata = stable._ctor.prepare_calldata(*args)

    sequencer_display = (
        "[dim]None (disabled)[/]"
        if sequencer == ZERO_ADDRESS
        else f"[cyan]{sequencer}[/]"
    )
    status = verify_contract(network, stable)
    print_summary(
        "mUSD Verification",
        [
            ("Contract", f"[bold cyan]{stable.address}[/]"),
            ("Network", format_network(network)),
            ("Token", f"{name} ({symbol}, {decimals} decimals)"),
            ("EIP-712", f"{eip712_name} v{eip712_version}"),
            ("Oracle", f"[cyan]{oracle}[/]"),
            ("Oracle Timeout", format_duration(timeout)),
            ("Sequencer Feed", sequencer_display),
            ("Status", status),
        ],
        border_style="cyan",
    )
    return stable


def moccasin_main() -> VyperContract:
    return verify()
