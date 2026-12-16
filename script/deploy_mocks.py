from moccasin.boa_tools import VyperContract
from moccasin.config import get_active_network

from script._common import is_dev_network, print_ok, require
from tests.mocks import mock_aggregator
from tests.utils.constants import ETH_USD_PRICE, ORACLE_DECIMALS


def deploy_price_feed() -> VyperContract:
    network = get_active_network()
    # Last line of defence: a mock oracle on a live network would let
    # anyone with the mock's setters drain every position.
    require(
        is_dev_network(network),
        f"Refusing to deploy a mock price feed on live network '{network.name}'.",
    )
    feed: VyperContract = mock_aggregator.deploy(ETH_USD_PRICE, ORACLE_DECIMALS)
    price = ETH_USD_PRICE / 10**ORACLE_DECIMALS
    print_ok(
        f"Mock ETH/USD price feed deployed at [cyan]{feed.address}[/] "
        f"([green]${price:,.2f}[/], owner [dim]{feed.owner()}[/])"
    )
    return feed


def moccasin_main() -> VyperContract:
    return deploy_price_feed()
