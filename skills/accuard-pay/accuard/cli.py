"""The ``accuard`` command: check, send and approve from a terminal or a shell script.

Keys come from the environment, never from the command line, so they do not land in shell
history or a process list:

    ACCUARD_URL        the server (default http://127.0.0.1:8787)
    ACCUARD_KEY        the agent key, for everything the agent does
    ACCUARD_OWNER_KEY  the owner key, for ``approve`` and ``reject`` only

Exit codes, so a script can branch on the answer:

    0  done: sent, or the check said allow
    2  bad usage, or the server could not be reached
    3  held: the owner must approve
    4  blocked by the firewall
    5  failed: it was allowed but could not be sent, or the owner rejected it
    6  unknown: the connection broke while sending. Check ``accuard logs``; do not retry blindly
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import __version__, intents, policyfile, server
from .client import Accuard, AccuardError, AccuardOutcomeUnknown, Decision, SendResult

EXIT_OK, EXIT_USAGE, EXIT_HELD, EXIT_BLOCKED, EXIT_FAILED, EXIT_UNKNOWN = 0, 2, 3, 4, 5, 6


def _client(args: argparse.Namespace, *, owner: bool = False) -> Accuard:
    env = "ACCUARD_OWNER_KEY" if owner else "ACCUARD_KEY"
    key = os.environ.get(env, "")
    if not key:
        raise AccuardError(f"Set {env} first. Keys are read from the environment only.")
    return Accuard(args.url, key)


def _either_client(args: argparse.Namespace) -> Accuard:
    """For read-only commands both keys may use: prefer the agent key."""
    return _client(args, owner=not os.environ.get("ACCUARD_KEY")
                   and bool(os.environ.get("ACCUARD_OWNER_KEY")))


def _emit(args: argparse.Namespace, raw: Any, lines: List[str]) -> None:
    if args.json:
        print(json.dumps(raw, indent=2, sort_keys=True))
    else:
        print("\n".join(lines))


def _card_lines(card: Optional[Dict[str, Any]]) -> List[str]:
    if not card:
        return []
    out = []
    if card.get("agentSays"):
        out.append(f"  Agent says:   {card['agentSays']}")
    for label, key in (("Expected:    ", "expected"), ("Will happen: ", "willHappen"),
                       ("Warning:     ", "warnings")):
        for line in card.get(key) or []:
            out.append(f"  {label} {line}")
    return out


def _decision_lines(decision: Decision) -> List[str]:
    title = {"allow": "ALLOW", "needs_approval": "NEEDS APPROVAL", "block": "BLOCK"}
    out = [title[decision.decision] + (f"  (decision {decision.seq})"
                                       if decision.seq is not None else "")]
    out += [f"  - {r.message}  [{r.code}]" for r in decision.reasons]
    said = {r.message for r in decision.reasons}
    out += [line for line in _card_lines(decision.card)
            if not line.startswith("  Warning:") or line[len("  Warning:      "):] not in said]
    return out


def _decision_exit(decision: Decision) -> int:
    return {"allow": EXIT_OK, "needs_approval": EXIT_HELD}.get(decision.decision, EXIT_BLOCKED)


def _send_lines(result: SendResult) -> List[str]:
    if result.status == "sent":
        again = " (already sent earlier; do not send it again)" if result.raw.get(
            "alreadySent") else ""
        out = [f"SENT  {result.tx_hash}{again}"]
        if result.receipt:
            out.append(f"  receipt: {result.receipt.get('status')} "
                       f"in block {result.receipt.get('blockNumber')}")
        return out
    if result.status == "needs_approval":
        return _decision_lines(result.decision) + [
            f"  The owner approves with:  accuard approve {result.seq}"]
    if result.status == "blocked":
        return _decision_lines(result.decision)
    if result.status == "rejected":
        return [f"REJECTED  the owner rejected decision {result.seq}"]
    return [f"FAILED  {result.error or 'the transaction was not sent'}"]


def _send_exit(result: SendResult) -> int:
    if result.status == "sent":
        # Sent but reverted on chain is not a success.
        reverted = (result.receipt or {}).get("status") == "reverted"
        return EXIT_FAILED if reverted else EXIT_OK
    return {"needs_approval": EXIT_HELD, "blocked": EXIT_BLOCKED}.get(result.status, EXIT_FAILED)


def _build_intent(args: argparse.Namespace, acc: Accuard) -> Dict[str, Any]:
    if args.intent:
        text = sys.stdin.read() if args.intent == "-" else _read_file(args.intent)
        intent = json.loads(text)
        if not isinstance(intent, dict):
            raise AccuardError("The intent file must hold one JSON object.")
        return intent
    if not args.to:
        raise AccuardError("Give --to and an amount, or --intent FILE.")
    wallet = acc.wallet()
    common = {"chain_id": wallet.chain_id, "sender": wallet.address, "reason": args.reason}
    if args.data is not None:
        value = intents.parse_units(args.value, 18) if args.value else 0
        return intents.contract_call(to=args.to, data=args.data, value=value, **common)
    if args.token:
        if args.units is not None:
            amount = intents.to_base_units(args.units)
        elif args.amount is not None and args.decimals is not None:
            amount = intents.parse_units(args.amount, args.decimals)
        else:
            raise AccuardError(
                "For a token give --units (base units), or --amount with --decimals.")
        return intents.erc20_transfer(token=args.token, to=args.to, amount=amount, **common)
    if args.wei is not None:
        value = intents.to_base_units(args.wei)
    elif args.value is not None:
        value = intents.parse_units(args.value, 18)
    else:
        raise AccuardError("Give --value (in the chain's coin, e.g. 0.01) or --wei.")
    return intents.native_transfer(to=args.to, value=value, **common)


def _read_file(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


# ---------------------------------------------------------------------- commands


def _folder(args: argparse.Namespace) -> Path:
    return Path(args.dir) if args.dir else server.default_dir(args.network)


def cmd_init(args: argparse.Namespace) -> int:
    if args.network == "mainnet" and not args.real_funds:
        raise AccuardError(
            "Mainnet moves real money, and Accuard is pre-release and not audited. Try testnet "
            "first. To go on anyway, add --real-funds and only fund what you can lose.")
    made = server.init(_folder(args), args.network, allow=args.allow, port=args.port,
                       rpc_url=args.rpc_url)
    where = f" --dir '{made['dir']}'" if args.dir else (
        " --network mainnet" if args.network == "mainnet" else "")
    caps = made["caps"]
    _emit(args, made, [
        f"New agent wallet on Robinhood Chain {made['network']} (chain {made['chainId']}):",
        f"  {made['address']}",
        f"Limits: {intents.format_units(caps['maxPerTx'], 18)} ETH per payment, "
        f"{intents.format_units(caps['dailyCap'], 18)} ETH per day. Change them in policy.json.",
        "",
        f"Files, readable only by you, in {made['dir']}:",
        "  wallet.env   the wallet's private key. Back it up; losing it loses the funds.",
        "  owner.env    your key, for approving. Never give it to the agent.",
        "  agent.env    the agent's key, the only one its script needs.",
        "  policy.json  what the agent may do",
        "",
        "Next:",
        "  1. Send a little ETH to the address above.",
        f"  2. accuard up{where}",
        f"  3. In the agent's terminal:  source '{made['dir']}/agent.env' && accuard status",
        f"  4. In your own terminal:     source '{made['dir']}/owner.env' && accuard pending",
    ])
    return EXIT_OK


def cmd_up(args: argparse.Namespace) -> int:
    return server.up(_folder(args))


def cmd_allow(args: argparse.Namespace) -> int:
    done = policyfile.allow_address(_folder(args), args.address, args.label)
    address = intents.checksum_address(done["address"])
    _emit(args, done, [
        (f"Allowed {address}: the agent may pay it within your limits without asking."
         if done["added"] else f"{address} was already allowed."),
        f"Restart `accuard up{_where(args)}` to apply it.",
    ])
    return EXIT_OK


def cmd_token_add(args: argparse.Namespace) -> int:
    folder = _folder(args)
    done = policyfile.add_token(folder, args.address, max_per_tx=args.max_per_tx,
                                daily_cap=args.daily_cap, untrusted_max=args.untrusted_max,
                                rpc=policyfile.rpc_for(folder, args.rpc_url))
    d, sym = done["decimals"], done["symbol"]
    if done.get("updated"):
        _emit(args, done, [
            f"{sym} was already listed. Its new code is now listed too: "
            + ", ".join(intents.checksum_address(a) for a in done["runs"]),
            f"Its limits are unchanged. Restart `accuard up{_where(args)}` to apply it.",
        ])
        return EXIT_OK
    lines = [
        f"Added {sym} ({intents.checksum_address(done['address'])}, {d} decimals):",
        f"  {intents.format_units(done['maxPerTx'], d)} {sym} per payment, "
        f"{intents.format_units(done['dailyCap'], d)} {sym} per day, at most "
        f"{intents.format_units(done['untrustedMaxPerTx'], d)} {sym} to a new address "
        "with your approval.",
    ]
    if done["runs"]:
        lines.append("  It is a proxy. Also listed, as the code it runs: "
                     + ", ".join(intents.checksum_address(a) for a in done["runs"]))
        lines.append("  If the token is upgraded, its payments wait for you until you run this "
                     "again with the new code listed.")
    lines.append(f"Restart `accuard up{_where(args)}` to apply it.")
    _emit(args, done, lines)
    return EXIT_OK


def _where(args: argparse.Namespace) -> str:
    if args.dir:
        return f" --dir '{args.dir}'"
    return " --network mainnet" if args.network == "mainnet" else ""


def _balance_lines(raw: Dict[str, Any]) -> List[str]:
    if not str(raw.get("balance", "")).isdigit():
        return []
    native = raw.get("native") or {}
    amount = intents.format_units(int(raw["balance"]), int(native.get("decimals", 18)))
    empty = "  (send some before the agent can pay)" if int(raw["balance"]) == 0 else ""
    return [f"balance  {amount} {native.get('symbol', 'ETH')}{empty}"]


def cmd_status(args: argparse.Namespace) -> int:
    acc = _either_client(args)
    acc.health()
    wallet = acc.wallet()
    _emit(args, wallet.raw, [
        f"server   {acc!r}  ok",
        f"agent    {wallet.agent_id}",
        f"wallet   {intents.checksum_address(wallet.address)}",
        f"chain    {wallet.chain_id}",
    ] + _balance_lines(wallet.raw))
    return EXIT_OK


def cmd_scan(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.file in (None, "-") else _read_file(args.file)
    result = _client(args).read(text, args.source)
    lines = [f"{result.verdict.upper()}  score {result.score}"]
    if result.encodings:
        lines.append(f"  hidden in: {', '.join(result.encodings)}")
    lines.append(f"  addresses now untrusted: {result.addresses}")
    if result.hold:
        lines.append("  Payments are on hold: the next ones need the owner.")
    _emit(args, result.raw, lines)
    return EXIT_OK if result.verdict == "clean" else EXIT_HELD if result.verdict == "suspicious" \
        else EXIT_BLOCKED


def cmd_check(args: argparse.Namespace) -> int:
    acc = _client(args)
    decision = acc.check(_build_intent(args, acc))
    _emit(args, decision.raw, _decision_lines(decision))
    return _decision_exit(decision)


def cmd_send(args: argparse.Namespace) -> int:
    acc = _client(args)
    result = acc.send(_build_intent(args, acc))
    if result.needs_approval and args.wait and result.seq is not None:
        if not args.json:
            print("\n".join(_send_lines(result)))
            print(f"  Waiting up to {args.wait:g}s for the owner...", flush=True)
        try:
            result = acc.wait_for_approval(result.seq, timeout=args.wait)
        except TimeoutError:
            _emit(args, result.raw, ["  No answer yet. Nothing was sent."])
            return EXIT_HELD
    _emit(args, result.raw, _send_lines(result))
    return _send_exit(result)


def cmd_execute(args: argparse.Namespace) -> int:
    acc = _client(args)
    sent = acc.sent_tx(args.seq)
    if sent:
        result = SendResult({"status": "sent", "seq": args.seq, "txHash": sent,
                             "alreadySent": True})
        _emit(args, result.raw, _send_lines(result))
        return EXIT_OK
    verdict = acc.verdict_of(args.seq)
    if verdict is None:
        raise AccuardError(f"There is no decision {args.seq}. Use the number `send` printed.")
    if verdict == "needs_approval":
        answer = acc.approval_status(args.seq)
        if answer == "rejected":
            result = SendResult({"status": "rejected", "seq": args.seq})
            _emit(args, result.raw, _send_lines(result))
            return EXIT_FAILED
        if answer is None:
            _emit(args, {"status": "needs_approval", "seq": args.seq},
                  [f"Decision {args.seq} is still waiting for the owner. Nothing was sent.",
                   f"  Or wait for the answer:  accuard wait {args.seq}"])
            return EXIT_HELD
    result = acc.send_approved(args.seq)
    _emit(args, result.raw, _send_lines(result))
    return _send_exit(result)


def cmd_wait(args: argparse.Namespace) -> int:
    try:
        result = _client(args).wait_for_approval(args.seq, timeout=args.timeout)
    except TimeoutError:
        _emit(args, {"status": "needs_approval", "seq": args.seq},
              ["No answer yet. Nothing was sent."])
        return EXIT_HELD
    _emit(args, result.raw, _send_lines(result))
    return _send_exit(result)


def _ago(seconds: int) -> str:
    return f"{seconds}s ago" if seconds < 120 else f"{seconds // 60} min ago"


def cmd_pending(args: argparse.Namespace) -> int:
    waiting = _either_client(args).pending()
    lines = []
    now = time.time() * 1000
    for entry in waiting:
        intent = entry.get("intent") or {}
        age = max(0, int((now - (entry.get("ts") or now)) / 1000))
        value, data = intent.get("value"), intent.get("data")
        expected = (entry.get("card") or {}).get("expected") or []
        what = ("; ".join(expected) if expected
                else f"to {intent.get('to')}: a contract call" if data not in (None, "0x")
                else f"send {intents.format_units(int(value or 0), 18)} ETH to {intent.get('to')}")
        late = "  EXPIRED: approving it no longer works" if entry.get("expired") else ""
        lines.append(f"decision {entry.get('seq')}  ({_ago(age)})  {what}{late}")
        if intent.get("reason"):
            lines.append(f"  Agent says: {intent['reason']}")
        lines += [f"  - {r.get('message')}  [{r.get('code')}]" for r in entry.get("reasons") or []]
    _emit(args, waiting, lines or ["Nothing is waiting for approval."])
    return EXIT_OK


def cmd_resolve(args: argparse.Namespace) -> int:
    acc = _client(args, owner=True)
    approved = args.command == "approve"
    result = acc.approve(args.seq, args.approver) if approved else acc.reject(args.seq,
                                                                             args.approver)
    lines = [f"{str(result.get('status', '')).upper()}  decision {args.seq}"]
    if result.get("newlyKnown"):
        lines.append(f"  now known addresses: {', '.join(result['newlyKnown'])}")
    if approved:
        lines.append(f"  If the agent is not already waiting for it, it sends it with:  "
                     f"accuard execute {args.seq}  (within 10 minutes)")
    _emit(args, result, lines)
    return EXIT_OK


def cmd_logs(args: argparse.Namespace) -> int:
    entries = _either_client(args).logs(args.limit)
    lines = []
    for entry in entries:
        body = entry.get("body") if isinstance(entry.get("body"), dict) else {}
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime((entry.get("ts") or 0) / 1000))
        detail = (body.get("decision") or body.get("status") or body.get("txHash")
                  or body.get("error") or body.get("verdict") or "")
        ref = f" of decision {body['decisionSeq']}" if "decisionSeq" in body else ""
        lines.append(f"{entry.get('seq')!s:>6}  {stamp}  {entry.get('kind')}{ref}  {detail}")
    _emit(args, entries, lines or ["The log is empty."])
    return EXIT_OK


# ---------------------------------------------------------------------- parser


def _add_intent_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--to", help="recipient, or the contract when --data is given")
    p.add_argument("--value", help="amount of the chain's own coin, e.g. 0.01")
    p.add_argument("--wei", help="the same amount in wei, as a whole number")
    p.add_argument("--token", help="ERC-20 token address: send this token instead of the coin")
    p.add_argument("--amount", help="token amount as people write it, e.g. 1.5 (needs --decimals)")
    p.add_argument("--decimals", type=int, help="the token's decimals, e.g. 6 for USDC")
    p.add_argument("--units", help="token amount in base units, as a whole number")
    p.add_argument("--data", help="0x calldata for a contract call you encoded yourself")
    p.add_argument("--reason", help="what the agent says this payment is for")
    p.add_argument("--intent", metavar="FILE", help="a full intent as JSON ('-' for stdin)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="accuard",
        description="Check, send and approve an AI agent's transactions through Accuard.",
        epilog="Keys are read from ACCUARD_KEY (agent) and ACCUARD_OWNER_KEY (owner).",
    )
    parser.add_argument("--version", action="version", version=f"accuard {__version__}")
    parser.add_argument("--url", default=None,
                        help="server URL (default: ACCUARD_URL, else http://127.0.0.1:8787)")
    parser.add_argument("--json", action="store_true", help="print the server's JSON")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    p = sub.add_parser("init", help="make a wallet, a cautious policy and the keys")
    p.add_argument("--network", choices=("testnet", "mainnet"), default="testnet")
    p.add_argument("--dir", help="where to put it (default: ~/.accuard/<network>)")
    p.add_argument("--allow", action="append", metavar="ADDRESS",
                   help="an address the agent may pay without asking (repeatable)")
    p.add_argument("--port", type=int, help="local port for the server (default 8787)")
    p.add_argument("--rpc-url", help="your own RPC; the public one is rate-limited")
    p.add_argument("--real-funds", action="store_true",
                   help="required for mainnet: you accept that this is real money")
    p.set_defaults(run=cmd_init)

    p = sub.add_parser("up", help="run the server that holds the wallet (Ctrl-C stops it)")
    p.add_argument("--network", choices=("testnet", "mainnet"), default="testnet")
    p.add_argument("--dir", help="the folder `accuard init` made")
    p.set_defaults(run=cmd_up)

    def owner_files(p: argparse.ArgumentParser) -> None:
        p.add_argument("--network", choices=("testnet", "mainnet"), default="testnet")
        p.add_argument("--dir", help="the folder `accuard init` made")

    p = sub.add_parser("allow", help="let the agent pay an address without asking each time")
    p.add_argument("address")
    p.add_argument("--label", default="Allowed by the owner", help="a note for the log")
    owner_files(p)
    p.set_defaults(run=cmd_allow)

    p = sub.add_parser("token", help="let the agent pay in an ERC-20 token")
    token = p.add_subparsers(dest="token_command", required=True, metavar="action")
    p = token.add_parser("add", help="add a token and its limits, reading it from the chain")
    p.add_argument("address")
    p.add_argument("--max-per-tx", required=True, metavar="AMOUNT", help="e.g. 0.5")
    p.add_argument("--daily-cap", required=True, metavar="AMOUNT", help="e.g. 2")
    p.add_argument("--untrusted-max", metavar="AMOUNT",
                   help="most you may approve to a new address (default: --max-per-tx)")
    p.add_argument("--rpc-url", help="default: the one in config.json")
    owner_files(p)
    p.set_defaults(run=cmd_token_add)

    sub.add_parser("status", help="is the server up, and which wallet is this").set_defaults(
        run=cmd_status)

    p = sub.add_parser("scan", help="show the firewall text the agent read from outside")
    p.add_argument("file", nargs="?", help="file to read (default: stdin)")
    p.add_argument("--source", required=True, help="where the text came from, e.g. x.com/@name")
    p.set_defaults(run=cmd_scan)

    p = sub.add_parser("check", help="ask what the firewall would decide; sends nothing")
    _add_intent_args(p)
    p.set_defaults(run=cmd_check)

    p = sub.add_parser("send", help="check, and send only if the firewall allows it")
    _add_intent_args(p)
    p.add_argument("--wait", type=float, default=0, metavar="SECONDS",
                   help="if held, wait this long for the owner, then send")
    p.set_defaults(run=cmd_send)

    p = sub.add_parser("execute", help="send a decision the owner approved")
    p.add_argument("seq", type=int, help="the decision number")
    p.set_defaults(run=cmd_execute)

    p = sub.add_parser("wait", help="wait for the owner's answer, then send if approved")
    p.add_argument("seq", type=int, help="the decision number")
    p.add_argument("--timeout", type=float, default=480, metavar="SECONDS")
    p.set_defaults(run=cmd_wait)

    sub.add_parser("pending", help="list what is waiting for the owner").set_defaults(
        run=cmd_pending)

    for name, text in (("approve", "approve a held transaction (owner key)"),
                       ("reject", "reject a held transaction (owner key)")):
        p = sub.add_parser(name, help=text)
        p.add_argument("seq", type=int, help="the decision number")
        p.add_argument("--as", dest="approver", default=os.environ.get("USER") or "owner",
                       help="who is answering, for the audit log (default: your user name)")
        p.set_defaults(run=cmd_resolve)

    p = sub.add_parser("logs", help="the newest audit-log entries")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(run=cmd_logs)

    # Accept --json after the command as well as before it.
    for command in sub.choices.values():
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                             help="print the server's JSON")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.run(args))
    except AccuardOutcomeUnknown as error:
        print(f"accuard: {error}", file=sys.stderr)
        return EXIT_UNKNOWN
    except (AccuardError, ValueError, OSError) as error:
        print(f"accuard: {error}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
