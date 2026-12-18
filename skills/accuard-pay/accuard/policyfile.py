"""Small, safe edits to the owner's ``policy.json``: allow an address, add a token.

These run on the machine that holds the policy, as the owner. They only ever add to what the
agent may do in the way the owner asked; they never loosen a rule. The server reads the policy
when it starts, so each change applies after ``accuard up`` is restarted.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .client import AccuardError
from .intents import normalize_address, parse_units

#: EIP-1967 storage slots: where a proxy keeps its implementation, or its beacon.
IMPLEMENTATION_SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
BEACON_SLOT = "0xa3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50"
SYMBOL, DECIMALS, IMPLEMENTATION = "0x95d89b41", "0x313ce567", "0x5c60da1b"

Rpc = Callable[[str, List[Any]], Any]


def _files(folder: Path) -> Dict[str, Path]:
    folder = folder.expanduser().absolute()
    policy, config = folder / "policy.json", folder / "config.json"
    if not policy.is_file():
        raise AccuardError(f"No policy in {folder}. Run `accuard init` first.")
    return {"policy": policy, "config": config}


def _load(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path: Path, data: Dict[str, Any]) -> None:
    """Write in one step, keeping the file readable only by its owner."""
    text = json.dumps(data, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".policy-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(text)
        os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def rpc_for(folder: Path, rpc_url: Optional[str] = None) -> Rpc:
    """A JSON-RPC caller for the chain this agent's server uses (``config.json``'s ``rpcUrl``)."""
    url = rpc_url
    if not url:
        config = _files(folder)["config"]
        agents = _load(config).get("agents") if config.is_file() else None
        url = agents[0].get("rpcUrl") if agents else None
    if not url:
        raise AccuardError("No RPC URL in config.json. Pass --rpc-url.")

    def call(method: str, params: List[Any]) -> Any:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        last: Exception = AccuardError("no answer")
        for attempt in range(4):  # the public RPC stalls at times; these calls only read
            try:
                request = urllib.request.Request(url, data=body.encode(), method="POST",
                                                 headers={"content-type": "application/json"})
                with urllib.request.urlopen(request, timeout=20) as answer:
                    reply = json.load(answer)
                if "error" in reply:
                    raise AccuardError(f"{method}: {reply['error'].get('message', reply['error'])}")
                return reply["result"]
            except AccuardError:
                raise
            except Exception as error:  # network trouble: try again
                last = error
                time.sleep(1.5 * (attempt + 1))
        raise AccuardError(f"Could not reach the RPC at {url}: {last}")

    return call


def _word_address(word: str) -> Optional[str]:
    value = int(word, 16) if word and word != "0x" else 0
    return normalize_address("0x" + format(value, "040x")[-40:]) if value else None


def _decode_string(data: str) -> str:
    raw = bytes.fromhex(data[2:])
    if len(raw) == 32:  # some old tokens return bytes32
        return raw.rstrip(b"\0").decode("utf-8", "replace")
    offset = int.from_bytes(raw[:32], "big")
    length = int.from_bytes(raw[offset:offset + 32], "big")
    return raw[offset + 32:offset + 32 + length].decode("utf-8", "replace")


def token_facts(address: str, rpc: Rpc) -> Dict[str, Any]:
    """The token's symbol and decimals, read from the chain, and the code a proxy runs."""
    address = normalize_address(address)
    if rpc("eth_getCode", [address, "latest"]) in ("0x", "0x0", None):
        raise AccuardError(f"There is no contract at {address} on this chain.")
    try:
        symbol = _decode_string(rpc("eth_call", [{"to": address, "data": SYMBOL}, "latest"]))
        decimals = int(rpc("eth_call", [{"to": address, "data": DECIMALS}, "latest"]), 16)
    except (AccuardError, ValueError) as error:
        raise AccuardError(f"{address} does not answer like an ERC-20 token ({error}).") from error
    if not 0 <= decimals <= 36:
        raise AccuardError(f"{address} reports {decimals} decimals, which is not a token.")
    runs: List[str] = []
    implementation = _word_address(rpc("eth_getStorageAt", [address, IMPLEMENTATION_SLOT, "latest"]))
    if implementation:
        runs.append(implementation)
    beacon = _word_address(rpc("eth_getStorageAt", [address, BEACON_SLOT, "latest"]))
    if beacon:
        answer = rpc("eth_call", [{"to": beacon, "data": IMPLEMENTATION}, "latest"])
        code = _word_address(answer[:66] if answer else "0x")
        if not code:
            raise AccuardError(f"{address} is a beacon proxy, but its beacon gave no code address.")
        runs.append(code)
    return {"address": address, "symbol": symbol, "decimals": decimals, "runs": runs}


def allow_address(folder: Path, address: str, label: str) -> Dict[str, Any]:
    """Let the agent pay ``address`` within the limits, without asking the owner each time."""
    path = _files(folder)["policy"]
    policy = _load(path)
    address = normalize_address(address)
    listed = policy.setdefault("addressAllowlist", {"enabled": False, "addresses": []})
    entries = listed.setdefault("addresses", [])
    if any(normalize_address(e["address"]) == address for e in entries):
        return {"address": address, "added": False}
    entries.append({"address": address, "label": label})
    _save(path, policy)
    return {"address": address, "added": True}


def add_token(folder: Path, address: str, *, max_per_tx: str, daily_cap: str,
              rpc: Rpc, untrusted_max: Optional[str] = None) -> Dict[str, Any]:
    """Add an ERC-20 with its limits (human amounts such as ``"0.5"``), read from the chain."""
    path = _files(folder)["policy"]
    policy = _load(path)
    facts = token_facts(address, rpc)
    decimals = facts["decimals"]
    per_tx, per_day = parse_units(max_per_tx, decimals), parse_units(daily_cap, decimals)
    untrusted = parse_units(untrusted_max, decimals) if untrusted_max is not None else per_tx
    if not 0 < per_tx <= per_day:
        raise AccuardError("The limit per payment must be above 0 and at most the daily limit.")
    if untrusted > per_tx:
        raise AccuardError("--untrusted-max cannot be more than --max-per-tx.")
    tokens = policy.setdefault("tokens", [])
    callees = policy.setdefault("simulation", {}).setdefault("allowedCallees", [])
    fresh = [c for c in facts["runs"] if c not in {k.lower() for k in callees}]
    listed = next((t for t in tokens if t.get("address", "").lower() == facts["address"]), None)
    if listed is not None:
        # Run again after an upgrade: list the new code, and leave the limits alone.
        if not fresh:
            raise AccuardError(f"{facts['symbol']} is already in policy.json, with its current "
                               "code listed. Change its limits there.")
        callees += fresh
        _save(path, policy)
        return {**facts, "runs": fresh, "updated": True, "maxPerTx": listed["maxPerTx"],
                "dailyCap": listed["dailyCap"],
                "untrustedMaxPerTx": listed.get("untrustedMaxPerTx", "0")}
    tokens.append({
        "address": facts["address"], "symbol": facts["symbol"], "decimals": decimals,
        "maxPerTx": str(per_tx), "dailyCap": str(per_day), "untrustedMaxPerTx": str(untrusted),
    })
    # A proxy runs its code elsewhere. Name exactly that code, so a payment is not held for it;
    # after an upgrade the new code is not named, and payments wait for the owner again.
    callees += fresh
    _save(path, policy)
    return {**facts, "maxPerTx": str(per_tx), "dailyCap": str(per_day),
            "untrustedMaxPerTx": str(untrusted)}
