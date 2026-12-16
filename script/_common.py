"""Shared network guards, explorer verification, and Rich CLI helpers for scripts."""

from unittest.mock import patch

import boa
from boa.explorer import SESSION, Etherscan
from moccasin.boa_tools import VyperContract
from moccasin.config import Network
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

ANVIL_CHAIN_ID = 31337
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

console = Console()


# ================= Guards =================


def require(condition: bool, message: str) -> None:
    if not condition:
        console.print(f"[bold red]✗[/] {message}")
        raise RuntimeError(message)


def is_dev_network(network: Network) -> bool:
    return network.is_local_or_forked_network() or network.chain_id == ANVIL_CHAIN_ID


# ================= Formatting =================


def format_network(network: Network) -> str:
    if network.chain_id is None:
        return network.name
    return f"{network.name} (chain {network.chain_id})"


def format_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    units = ((86400, "d"), (3600, "h"), (60, "m"))
    parts: list[str] = []
    remaining = seconds
    for unit_seconds, label in units:
        if remaining >= unit_seconds:
            count, remaining = divmod(remaining, unit_seconds)
            parts.append(f"{count}{label}")
    if remaining and len(parts) < 2:
        parts.append(f"{remaining}s")
    return f"{' '.join(parts[:2])} ({seconds:,}s)"


def print_step(message: str) -> None:
    console.print(f"[bold cyan]•[/] {message}")


def print_ok(message: str) -> None:
    console.print(f"[bold green]✓[/] {message}")


def print_warn(message: str) -> None:
    console.print(f"[bold yellow]![/] {message}")


def print_summary(
    title: str,
    rows: list[tuple[str, str]],
    border_style: str = "green",
) -> None:
    table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0))
    table.add_column("Field", style="bold dim", no_wrap=True)
    table.add_column("Value", overflow="fold")
    for field, value in rows:
        table.add_row(field, value)
    console.print(
        Panel(
            table,
            title=f"[bold]{title}[/]",
            title_align="left",
            border_style=border_style,
            box=box.ROUNDED,
            expand=False,
        )
    )


# ================= Explorer verification =================


class _Etherscan(Etherscan):
    # titanoboa 0.2.8 sends `chainid` only in the verification POST body, but
    # Etherscan's v2 API reads it from the query string ("Missing or unsupported
    # chainid parameter"). Fixed on titanoboa master; until that ships, add the
    # query param whenever boa hasn't.
    def verify(self, *args, **kwargs):
        post = SESSION.post

        def post_with_chainid(url, **post_kwargs):
            if "chainid=" not in url:
                post_kwargs.setdefault("params", {"chainid": self.chain_id})
            return post(url, **post_kwargs)

        with patch.object(SESSION, "post", post_with_chainid):
            return super().verify(*args, **kwargs)


def verify_contract(network: Network, contract: VyperContract) -> str:
    """Verify `contract` on the network's explorer and return a status string."""
    if is_dev_network(network) or not network.has_explorer():
        return "[dim]Skipped (local network)[/]"

    api_key = network.explorer_api_key
    # moccasin leaves `${VAR}` unexpanded when the env var is unset.
    if network.explorer_type == "etherscan" and (
        not api_key or api_key.startswith("$")
    ):
        print_warn("Skipping verification: no Etherscan API key configured.")
        return "[yellow]Skipped (no API key)[/]"

    verifier_class = network.get_verifier_class()
    if verifier_class is Etherscan:
        verifier_class = _Etherscan
    verifier = verifier_class(network.explorer_uri, api_key)
    # `Network.moccasin_verify` leaves Etherscan's v2 API on chain 1.
    if hasattr(verifier, "set_chain_id"):
        verifier.set_chain_id(network.chain_id)

    label = f"{contract.contract_name} at {contract.address}"
    try:
        with console.status(f"[cyan]Verifying {label}...[/]"):
            boa.verify(contract, verifier).wait_for_verification()
        print_ok(f"Verified {label}")
        return "[bold green]Verified[/]"
    except Exception as e:
        # The deployment itself succeeded; don't mask it with a verifier error.
        print_warn(f"Verification of {label} failed: {e}")
        return f"[yellow]Failed[/] ({e})"
