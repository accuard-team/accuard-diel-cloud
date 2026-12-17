"""Accuard: a firewall between an AI agent and its wallet.

This package is the Python client. The agent's script holds an agent key; the wallet's private
key stays in the Accuard server, which signs only what its policy allowed.
"""

__version__ = "0.1.0"

from .client import (  # noqa: E402
    Accuard,
    AccuardApiError,
    AccuardConnectionError,
    AccuardError,
    AccuardOutcomeUnknown,
    Decision,
    Reason,
    ScanResult,
    SendResult,
    Wallet,
)
from .intents import (  # noqa: E402
    checksum_address,
    contract_call,
    erc20_approve,
    erc20_transfer,
    format_units,
    native_transfer,
    normalize_address,
    parse_units,
)

__all__ = [
    "Accuard",
    "AccuardApiError",
    "AccuardConnectionError",
    "AccuardError",
    "AccuardOutcomeUnknown",
    "Decision",
    "Reason",
    "ScanResult",
    "SendResult",
    "Wallet",
    "__version__",
    "checksum_address",
    "contract_call",
    "erc20_approve",
    "erc20_transfer",
    "format_units",
    "native_transfer",
    "normalize_address",
    "parse_units",
]
