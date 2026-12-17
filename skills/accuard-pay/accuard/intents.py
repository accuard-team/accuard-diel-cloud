"""Build the intents Accuard judges: plain transfers, token transfers and token approvals.

An intent is the transaction the agent wants sent: ``chainId``, ``from``, ``to``, ``value`` and
``data`` are what would be signed. ``token``, ``amount`` and ``reason`` are the agent's own
description; the firewall checks them against the calldata and never takes them on trust.

Amounts are whole numbers of base units (wei, or the token's smallest unit), as ``int`` or a
decimal string. Floats are refused: ``0.1 + 0.2`` is not ``0.3``, and money must not round.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Union

from ._keccak import keccak256

Amount = Union[int, str]
Intent = Dict[str, Any]

MAX_UINT256 = (1 << 256) - 1

_TRANSFER_SELECTOR = "a9059cbb"  # transfer(address,uint256)
_APPROVE_SELECTOR = "095ea7b3"  # approve(address,uint256)


def checksum_address(address: str) -> str:
    """The EIP-55 mixed-case form of an address."""
    body = _hex_body(address).lower()
    digest = keccak256(body.encode("ascii")).hex()
    return "0x" + "".join(
        ch.upper() if ch.isalpha() and int(digest[i], 16) >= 8 else ch
        for i, ch in enumerate(body)
    )


def normalize_address(address: str) -> str:
    """Validate an address and return it in lower case.

    An address written in mixed case carries a checksum. If that checksum is wrong the address
    was mistyped or altered, and this raises instead of sending money to it. All-lower-case and
    all-upper-case addresses carry no checksum and are accepted as they are.
    """
    body = _hex_body(address)
    if body != body.lower() and body != body.upper():
        if "0x" + body != checksum_address("0x" + body):
            raise ValueError(
                f"address {address} fails its checksum: it was mistyped or changed"
            )
    return "0x" + body.lower()


def _hex_body(address: str) -> str:
    if not isinstance(address, str):
        raise ValueError("an address must be a string")
    if not (address.startswith("0x") or address.startswith("0X")):
        raise ValueError(f"address {address!r} must start with 0x")
    body = address[2:]
    if len(body) != 40 or any(c not in "0123456789abcdefABCDEF" for c in body):
        raise ValueError(f"address {address!r} must be 0x followed by 40 hex characters")
    return body


def to_base_units(amount: Amount) -> int:
    """A whole number of base units, from an ``int`` or a decimal string."""
    if isinstance(amount, bool) or isinstance(amount, float):
        raise ValueError(
            "amounts must be an int or a string of base units, not a float: "
            "use parse_units('1.5', 6) for a human amount"
        )
    if isinstance(amount, str):
        if not amount.isascii() or not amount.isdigit():
            raise ValueError(f"amount {amount!r} must be a whole number of base units")
        amount = int(amount)
    if not isinstance(amount, int):
        raise ValueError("amounts must be an int or a string of base units")
    if amount < 0 or amount > MAX_UINT256:
        raise ValueError("amount is outside the uint256 range")
    return amount


def parse_units(text: str, decimals: int) -> int:
    """Turn a human amount such as ``"1.5"`` into base units, exactly.

    ``parse_units("1.5", 6)`` is ``1500000``. More decimal places than the token has is an
    error, not a silent rounding.
    """
    if not isinstance(text, str):
        raise ValueError("pass the amount as a string, e.g. '1.5', so nothing is rounded")
    if not isinstance(decimals, int) or isinstance(decimals, bool) or not 0 <= decimals <= 36:
        raise ValueError("decimals must be a whole number from 0 to 36")
    whole, dot, frac = text.strip().partition(".")
    digits = whole + frac
    if not digits or not digits.isascii() or not digits.isdigit() or (dot and not frac):
        raise ValueError(f"amount {text!r} is not a plain decimal number")
    if len(frac) > decimals:
        raise ValueError(f"amount {text!r} has more than {decimals} decimal places")
    return to_base_units(int(whole or "0") * 10**decimals + int(frac.ljust(decimals, "0") or "0"))


def format_units(amount: Amount, decimals: int) -> str:
    """Base units as a human amount: ``format_units(1500000, 6)`` is ``"1.5"``."""
    value = to_base_units(amount)
    whole, frac = divmod(value, 10**decimals)
    tail = str(frac).rjust(decimals, "0").rstrip("0") if decimals else ""
    return f"{whole}.{tail}" if tail else str(whole)


def _word(value: int) -> str:
    return format(value, "064x")


def _address_word(address: str) -> str:
    return normalize_address(address)[2:].rjust(64, "0")


def _base(chain_id: int, sender: str, to: str, value: int, data: str,
          reason: Optional[str]) -> Intent:
    if not isinstance(chain_id, int) or isinstance(chain_id, bool) or chain_id <= 0:
        raise ValueError("chain_id must be a positive whole number")
    intent: Intent = {
        "chainId": chain_id,
        "from": normalize_address(sender),
        "to": normalize_address(to),
        "value": str(value),
        "data": data,
    }
    if reason:
        intent["reason"] = reason
    return intent


def native_transfer(*, chain_id: int, sender: str, to: str, value: Amount,
                    reason: Optional[str] = None) -> Intent:
    """Send the chain's own coin (ETH on Robinhood Chain) to ``to``. ``value`` is in wei."""
    wei = to_base_units(value)
    intent = _base(chain_id, sender, to, wei, "0x", reason)
    intent["token"] = "native"
    intent["amount"] = str(wei)
    return intent


def erc20_transfer(*, chain_id: int, sender: str, token: str, to: str, amount: Amount,
                   reason: Optional[str] = None) -> Intent:
    """Send ``amount`` base units of the ERC-20 ``token`` to ``to``."""
    units = to_base_units(amount)
    data = "0x" + _TRANSFER_SELECTOR + _address_word(to) + _word(units)
    intent = _base(chain_id, sender, token, 0, data, reason)
    intent["token"] = normalize_address(token)
    intent["amount"] = str(units)
    return intent


def erc20_approve(*, chain_id: int, sender: str, token: str, spender: str, amount: Amount,
                  reason: Optional[str] = None) -> Intent:
    """Let ``spender`` move up to ``amount`` base units of ``token`` from the wallet."""
    units = to_base_units(amount)
    data = "0x" + _APPROVE_SELECTOR + _address_word(spender) + _word(units)
    intent = _base(chain_id, sender, token, 0, data, reason)
    intent["token"] = normalize_address(token)
    intent["amount"] = str(units)
    return intent


def contract_call(*, chain_id: int, sender: str, to: str, data: str, value: Amount = 0,
                  reason: Optional[str] = None) -> Intent:
    """Call a contract with calldata you encoded yourself (web3.py, eth-abi, ...)."""
    if not isinstance(data, str) or not data.startswith("0x") or len(data) % 2:
        raise ValueError("data must be 0x-prefixed hex with whole bytes")
    if any(c not in "0123456789abcdefABCDEF" for c in data[2:]):
        raise ValueError("data must be 0x-prefixed hex with whole bytes")
    return _base(chain_id, sender, to, to_base_units(value), data.lower(), reason)
