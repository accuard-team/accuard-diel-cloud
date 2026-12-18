"""Set up and run the Accuard server from Python: what ``accuard init`` and ``accuard up`` use.

The server is a Node program, published as ``@accuard/api``. This module only finds it and starts
it; the rules, the signing and the key handling stay in one place. It looks in
``$ACCUARD_SERVER_DIR``, then in the repository this package sits in, then in
``~/.accuard/server``, where it installs the one exact version it was tested with.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .client import AccuardError

MIN_NODE = 24
#: The server version this client was tested with. Never "latest": it handles a wallet.
SERVER_VERSION = "0.2.1"


def default_dir(network: str) -> Path:
    return Path.home() / ".accuard" / network


def _server_dir() -> Path:
    return Path.home() / ".accuard" / "server" / SERVER_VERSION


def _script(folder: Path, name: str) -> Optional[Path]:
    """``name`` in a source checkout (``src/*.ts``) or an installed package (``dist/*.js``)."""
    for choice in (folder / "src" / f"{name}.ts", folder / "dist" / f"{name}.js"):
        if choice.is_file():
            return choice
    return None


def _find(name: str) -> Optional[Path]:
    named = os.environ.get("ACCUARD_SERVER_DIR")
    if named:
        folder = Path(named).expanduser()
        found = _script(folder, name) or _script(folder / "apps" / "api", name)
        if not found:
            raise AccuardError(f"ACCUARD_SERVER_DIR={named} does not hold the Accuard server.")
        return found
    for parent in Path(__file__).resolve().parents:
        # In a checkout the server only runs once its own dependencies are there.
        if (parent / "apps/api/node_modules").is_dir():
            found = _script(parent / "apps" / "api", name)
            if found:
                return found
    return _script(_server_dir() / "node_modules" / "@accuard" / "api", name)


def server_script(name: str) -> Path:
    """The path of the server's ``name`` program, installing the server if it is missing."""
    found = _find(name)
    if found:
        return found
    npm = shutil.which("npm")
    if not npm:
        raise AccuardError("Installing the Accuard server needs npm, which comes with Node.")
    target = _server_dir()
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    print(f"Installing the Accuard server {SERVER_VERSION} in {target} ...", file=sys.stderr)
    # No install scripts: nothing here needs them, and they are a common way in for malware.
    done = subprocess.run(
        [npm, "install", "--prefix", str(target), "--ignore-scripts", "--no-audit", "--no-fund",
         "--save-exact", f"@accuard/api@{SERVER_VERSION}"],
        capture_output=True, text=True, check=False)
    found = _find(name)
    if done.returncode or not found:
        lines = [line for line in done.stderr.splitlines() if line.strip()]
        raise AccuardError("Could not install the Accuard server: "
                           + (lines[0] if lines else "npm failed") + ". From a copy of the "
                           "repository, set ACCUARD_SERVER_DIR to it instead.")
    return found


def _node() -> str:
    node = shutil.which("node")
    if not node:
        raise AccuardError(f"The Accuard server needs Node {MIN_NODE} or newer: https://nodejs.org")
    version = subprocess.run([node, "--version"], capture_output=True, text=True,
                             check=False).stdout.strip()
    try:
        major = int(version.lstrip("v").split(".")[0])
    except ValueError:
        major = 0
    if major < MIN_NODE:
        raise AccuardError(f"The Accuard server needs Node {MIN_NODE} or newer; this is {version}.")
    return node


def _has_anvil() -> bool:
    return bool(os.environ.get("ANVIL_PATH") or shutil.which("anvil")
                or (Path.home() / ".foundry/bin/anvil").exists())


def init(folder: Path, network: str, *, allow: Optional[List[str]] = None,
         port: Optional[int] = None, rpc_url: Optional[str] = None) -> Dict[str, Any]:
    """Create a wallet, policy, keys and config in ``folder``. Never overwrites anything."""
    command = [_node(), str(server_script("init")),
               "--dir", str(folder.expanduser().absolute()), "--network", network]
    for address in allow or []:
        command += ["--allow", address]
    if port is not None:
        command += ["--port", str(port)]
    if rpc_url:
        command += ["--rpc-url", rpc_url]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode:
        raise AccuardError(done.stderr.strip() or "Setup failed.")
    return json.loads(done.stdout)


def up(folder: Path) -> int:
    """Run the server in the foreground until Ctrl-C."""
    folder = folder.expanduser().absolute()
    config, wallet = folder / "config.json", folder / "wallet.env"
    if not config.is_file() or not wallet.is_file():
        first = "accuard init" + (" --network mainnet --real-funds"
                                  if folder.name == "mainnet" else "")
        raise AccuardError(f"No agent in {folder}. Run `{first}` first.")
    if os.name == "posix" and wallet.stat().st_mode & 0o077:
        raise AccuardError(f"Other users can read {wallet}. Run: chmod 600 '{wallet}'")
    if not _has_anvil():
        raise AccuardError("Simulation needs Foundry's anvil: https://getfoundry.sh")
    env = dict(os.environ)
    for line in wallet.read_text(encoding="utf-8").splitlines():
        name, eq, value = line.strip().partition("=")
        if eq and not name.startswith("#"):
            env[name] = value
    # The server needs none of the client's keys.
    env.pop("ACCUARD_KEY", None)
    env.pop("ACCUARD_OWNER_KEY", None)
    command = [_node(), str(server_script("main")), str(config)]
    if os.name == "posix":
        os.execvpe(command[0], command, env)
    return subprocess.call(command, env=env)
