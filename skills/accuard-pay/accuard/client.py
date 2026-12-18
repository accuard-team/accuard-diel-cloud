"""Client for the Accuard HTTP API.

The agent's script holds an *agent key* and nothing else. The wallet's private key lives in the
Accuard server, which judges every intent and signs only what it allowed. So a script that has
been talked into something by a prompt injection can ask, and that is all it can do.

    from accuard import Accuard

    acc = Accuard()                       # reads ACCUARD_URL and ACCUARD_KEY
    acc.read(tweet_text, "x.com/@someone")  # everything the agent reads from outside
    result = acc.transfer(to="0x...", amount=10**16, reason="pay the invoice")
    if result.needs_approval:
        result = acc.wait_for_approval(result.seq)   # the owner approves elsewhere
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from . import intents
from .intents import Amount, Intent

DEFAULT_URL = "http://127.0.0.1:8787"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class AccuardError(Exception):
    """Anything this package raises."""


class AccuardConnectionError(AccuardError):
    """The server could not be reached, or did not answer in time."""


class AccuardOutcomeUnknown(AccuardConnectionError):
    """The connection broke after a send was requested, so it may or may not have gone out.

    Do not retry: look at ``logs()`` first. An ``execution`` entry with a ``txHash`` means the
    payment was sent.
    """


class AccuardApiError(AccuardError):
    """The server answered with an error. ``status`` is the HTTP status."""

    def __init__(self, status: int, message: str, code: Optional[str] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class Reason:
    """One rule's finding: why a transaction was held or blocked."""

    def __init__(self, raw: Dict[str, Any]) -> None:
        self.raw = raw
        self.rule: str = str(raw.get("rule", ""))
        self.code: str = str(raw.get("code", ""))
        self.message: str = str(raw.get("message", ""))
        self.outcome: str = str(raw.get("outcome", ""))

    def __repr__(self) -> str:
        return f"Reason({self.code}: {self.message})"


class Decision:
    """The firewall's answer to one intent: ``allow``, ``needs_approval`` or ``block``."""

    def __init__(self, raw: Dict[str, Any]) -> None:
        self.raw = raw
        #: What the caller must do. Anything unexpected is treated as a block.
        self.decision: str = raw.get("decision") if raw.get("decision") in (
            "allow", "needs_approval", "block") else "block"
        self.reasons: List[Reason] = [Reason(r) for r in raw.get("reasons") or []]
        self.seq: Optional[int] = raw.get("seq")
        #: What a human approver is shown: agentSays, expected, willHappen, warnings.
        self.card: Optional[Dict[str, Any]] = raw.get("card")
        self.mode: str = str(raw.get("mode", ""))

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"

    @property
    def needs_approval(self) -> bool:
        return self.decision == "needs_approval"

    @property
    def blocked(self) -> bool:
        return self.decision == "block"

    def explain(self) -> str:
        """The reasons as plain lines, one per rule."""
        return "\n".join(f"{r.code}: {r.message}" for r in self.reasons)

    def __repr__(self) -> str:
        return f"Decision({self.decision}, seq={self.seq}, reasons={len(self.reasons)})"


class SendResult:
    """What happened to an intent given to ``send``.

    ``status`` is one of ``sent``, ``needs_approval``, ``blocked``, ``failed``, or ``rejected``
    (only from ``wait_for_approval``, when the owner said no).
    """

    def __init__(self, raw: Dict[str, Any]) -> None:
        self.raw = raw
        status = raw.get("status")
        #: An answer this client does not understand counts as failed, never as sent.
        self.status: str = status if status in (
            "sent", "needs_approval", "blocked", "failed", "rejected") else "failed"
        self.decision = Decision(raw.get("decision") or {})
        self.tx_hash: Optional[str] = raw.get("txHash")
        self.error: Optional[str] = raw.get("error")
        self.receipt: Optional[Dict[str, Any]] = raw.get("receipt")
        seq = raw.get("seq")
        self.seq: Optional[int] = seq if seq is not None else self.decision.seq

    @property
    def sent(self) -> bool:
        return self.status == "sent" and bool(self.tx_hash)

    @property
    def confirmed(self) -> bool:
        """Sent, and the chain reports the transaction succeeded."""
        return self.sent and (self.receipt or {}).get("status") == "success"

    @property
    def needs_approval(self) -> bool:
        return self.status == "needs_approval"

    @property
    def blocked(self) -> bool:
        return self.status == "blocked"

    def explain(self) -> str:
        return self.error or self.decision.explain()

    def __repr__(self) -> str:
        return f"SendResult({self.status}, seq={self.seq}, tx_hash={self.tx_hash})"


class ScanResult:
    """What the scanner made of a piece of outside text."""

    def __init__(self, raw: Dict[str, Any]) -> None:
        self.raw = raw
        self.verdict: str = str(raw.get("verdict", ""))
        self.score: float = raw.get("score", 0)
        #: Encodings the scanner had to undo to read the text (base64, morse, ...).
        self.encodings: List[str] = list(raw.get("encodings") or [])
        #: How many addresses in the text are now marked untrusted.
        self.addresses: int = raw.get("addresses", 0)
        #: True when this text started a hold on payments.
        self.hold: bool = bool(raw.get("hold"))

    @property
    def clean(self) -> bool:
        return self.verdict == "clean" and not self.hold

    def __repr__(self) -> str:
        return f"ScanResult({self.verdict}, hold={self.hold})"


class Wallet:
    """The wallet and chains an API key acts for."""

    def __init__(self, raw: Dict[str, Any]) -> None:
        self.raw = raw
        self.agent_id: str = str(raw.get("agentId", ""))
        self.address: str = str(raw.get("agentAddress", ""))
        self.chain_id: int = int(raw.get("chainId", 0))
        self.chain_ids: List[int] = [int(c) for c in raw.get("chainIds") or []]

    def __repr__(self) -> str:
        return f"Wallet({self.address}, chain={self.chain_id})"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the key is in a header and would travel to the new host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Accuard:
    """Talks to one Accuard server with one key.

    ``url`` and ``key`` default to the ``ACCUARD_URL`` and ``ACCUARD_KEY`` environment
    variables. Give an agent key (``ac_agt_...``) to an agent's script. An owner key
    (``ac_own_...``) can only approve or reject, and belongs with the human, not the agent.
    """

    def __init__(self, url: Optional[str] = None, key: Optional[str] = None, *,
                 timeout: float = 240.0) -> None:
        url = url or os.environ.get("ACCUARD_URL") or DEFAULT_URL
        key = key or os.environ.get("ACCUARD_KEY") or ""
        if not key:
            raise AccuardError("No API key: pass key=... or set ACCUARD_KEY.")
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise AccuardError(f"Not an http(s) URL: {url!r}")
        if parts.scheme != "https" and parts.hostname not in _LOCAL_HOSTS:
            raise AccuardError("Use https for a remote Accuard server: the key travels in a header.")
        self._base = f"{parts.scheme}://{parts.netloc}"
        self._key = key
        self._timeout = timeout
        handlers: List[Any] = [_NoRedirect]
        if parts.hostname in _LOCAL_HOSTS:
            # A proxy from the environment must not be handed a key meant for this machine.
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)
        self._wallet: Optional[Wallet] = None

    def __repr__(self) -> str:  # never show the key
        return f"Accuard({self._base})"

    # ------------------------------------------------------------------ transport

    def _call(self, method: str, path: str, body: Any = None, *, auth: bool = True,
              moves_money: bool = False) -> Any:
        headers = {"accept": "application/json"}
        if auth:
            headers["authorization"] = f"Bearer {self._key}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["content-type"] = "application/json"
        request = urllib.request.Request(self._base + path, data=data, headers=headers,
                                         method=method)
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                status, raw = response.status, response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            with error:
                status, raw = error.code, error.read(_MAX_RESPONSE_BYTES + 1)
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
            reason = getattr(error, "reason", error)
            if moves_money and not isinstance(reason, (ConnectionRefusedError, socket.gaierror)):
                raise AccuardOutcomeUnknown(
                    f"Lost the Accuard server while sending ({reason}). The payment may have "
                    "gone out: check the logs before trying again.") from None
            local = urllib.parse.urlsplit(self._base).hostname in ("127.0.0.1", "localhost", "::1")
            hint = " Is it running? Start it with `accuard up`." if local else ""
            raise AccuardConnectionError(
                f"Could not reach the Accuard server at {self._base}: {reason}.{hint}") from None
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise AccuardError("The server's answer is too large.")
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            payload = None
        if not 200 <= status < 300 or not isinstance(payload, dict):
            message = payload.get("error") if isinstance(payload, dict) else None
            code = payload.get("code") if isinstance(payload, dict) else None
            if moves_money and (status >= 500 or status < 400):
                raise AccuardOutcomeUnknown(
                    f"The server failed while sending (HTTP {status}). The payment may have gone "
                    "out: check the logs before trying again.")
            raise AccuardApiError(status, str(message or f"HTTP {status} from the Accuard server"),
                                  code if isinstance(code, str) else None)
        return payload

    # ------------------------------------------------------------------ the API, one to one

    def health(self) -> bool:
        """True when the server answers. Needs no key."""
        return bool(self._call("GET", "/v1/health", auth=False).get("ok"))

    def wallet(self, *, refresh: bool = False) -> Wallet:
        """The wallet address and chain this key acts for."""
        if self._wallet is None or refresh:
            self._wallet = Wallet(self._call("GET", "/v1/agent"))
        return self._wallet

    def read(self, text: str, source: str) -> ScanResult:
        """Show the firewall text the agent got from outside: a post, a web page, a tool's output.

        Call it for everything the agent reads. Addresses found in the text become untrusted,
        so a later payment to one of them needs the owner, whatever the agent was told.
        """
        return ScanResult(self._call("POST", "/v1/scan", {"text": text, "source": source}))

    def check(self, intent: Intent) -> Decision:
        """Ask what the firewall would decide. Nothing is sent."""
        return Decision(self._call("POST", "/v1/check", {"intent": intent}))

    def send(self, intent: Intent) -> SendResult:
        """Check the intent and, only if the answer is ``allow``, sign and send it."""
        return SendResult(self._call("POST", "/v1/send", {"intent": intent},
                                     moves_money=True))

    def send_approved(self, seq: int) -> SendResult:
        """Send a decision the owner approved. Works once per decision."""
        return SendResult(self._call("POST", f"/v1/execute/{int(seq)}", {},
                                     moves_money=True))

    def logs(self, limit: int = 50) -> List[Dict[str, Any]]:
        """The newest audit-log entries, with each entry's ``body`` parsed."""
        entries = self._call("GET", f"/v1/logs?limit={int(limit)}").get("entries") or []
        for entry in entries:
            if isinstance(entry.get("body"), str):
                try:
                    entry["body"] = json.loads(entry["body"])
                except ValueError:
                    pass
        return entries

    def approve(self, seq: int, approver: str) -> Dict[str, Any]:
        """Approve a held transaction. Needs the owner key."""
        return self._call("POST", f"/v1/approvals/{int(seq)}",
                          {"approved": True, "approver": approver})

    def reject(self, seq: int, approver: str) -> Dict[str, Any]:
        """Reject a held transaction. Needs the owner key."""
        return self._call("POST", f"/v1/approvals/{int(seq)}",
                          {"approved": False, "approver": approver})

    # ------------------------------------------------------------------ conveniences

    def transfer_intent(self, *, to: str, amount: Amount, token: Optional[str] = None,
                        reason: Optional[str] = None) -> Intent:
        """An intent that pays ``amount`` base units to ``to`` from this key's wallet.

        Without ``token`` it sends the chain's own coin; with a token address it is an ERC-20
        transfer. The sender and chain come from the server, so the script cannot name another
        wallet.
        """
        wallet = self.wallet()
        common = {"chain_id": wallet.chain_id, "sender": wallet.address, "to": to,
                  "reason": reason}
        if token is None or token == "native":
            return intents.native_transfer(value=amount, **common)
        return intents.erc20_transfer(token=token, amount=amount, **common)

    def transfer(self, *, to: str, amount: Amount, token: Optional[str] = None,
                 reason: Optional[str] = None) -> SendResult:
        """Pay ``amount`` base units to ``to``, if the firewall allows it."""
        return self.send(self.transfer_intent(to=to, amount=amount, token=token, reason=reason))

    def pending(self, limit: int = 200) -> List[Dict[str, Any]]:
        """Payments still waiting for the owner, newest first. Checks are never listed.

        Each entry has ``seq``, ``ts``, ``intent``, ``reasons`` and, from server 0.2.1 on,
        ``card``, ``expiresAt`` and ``expired``.
        """
        try:
            return list(self._call("GET", "/v1/pending").get("entries") or [])
        except AccuardApiError as error:
            if error.status != 404:  # an older server: read the log instead
                raise
        entries = self.logs(limit)
        resolved = set()
        for entry in entries:
            body = entry.get("body")
            if entry.get("kind") in ("approval", "execution") and isinstance(body, dict):
                resolved.add(body.get("decisionSeq"))
        waiting = []
        for entry in entries:
            body = entry.get("body")
            if (entry.get("kind") == "decision" and isinstance(body, dict)
                    and body.get("verdict") == "needs_approval"
                    and body.get("mode") == "enforce" and body.get("purpose") != "check"
                    and entry.get("seq") not in resolved):
                waiting.append({"seq": entry.get("seq"), "ts": entry.get("ts"),
                                "intent": body.get("intent") or {},
                                "reasons": body.get("reasons") or []})
        return waiting

    def sent_tx(self, seq: int, limit: int = 500) -> Optional[str]:
        """The transaction hash if decision ``seq`` was already sent, else ``None``."""
        for entry in self.logs(limit):
            body = entry.get("body")
            if (entry.get("kind") == "execution" and isinstance(body, dict)
                    and body.get("decisionSeq") == seq and body.get("txHash")):
                return str(body["txHash"])
        return None

    def verdict_of(self, seq: int, limit: int = 500) -> Optional[str]:
        """``allow``, ``needs_approval`` or ``block`` for decision ``seq``; ``None`` if unknown."""
        for entry in self.logs(limit):
            body = entry.get("body")
            if entry.get("kind") == "decision" and entry.get("seq") == seq and isinstance(body, dict):
                return "check" if body.get("purpose") == "check" else body.get("verdict")
        return None

    def approval_status(self, seq: int, limit: int = 500) -> Optional[str]:
        """``"approved"``, ``"rejected"``, or ``None`` while the owner has not answered."""
        for entry in self.logs(limit):
            body = entry.get("body")
            if (entry.get("kind") == "approval" and isinstance(body, dict)
                    and body.get("decisionSeq") == seq):
                status = body.get("status")
                return status if status in ("approved", "rejected") else None
        return None

    def wait_for_approval(self, seq: int, *, timeout: float = 600.0,
                          poll: float = 3.0) -> SendResult:
        """Wait for the owner's answer to decision ``seq``, then send it if approved.

        Returns a ``SendResult`` whose status is ``sent``/``failed`` (approved and executed) or
        ``rejected``. Raises ``TimeoutError`` if the owner has not answered in ``timeout``
        seconds; the decision stays unsent. Raises ``AccuardError`` at once if ``seq`` is not a
        payment that was held for the owner, rather than waiting for an answer that cannot come.
        """
        sent = self.sent_tx(seq)
        if sent:  # already out: say so, rather than invite a second try
            return SendResult({"status": "sent", "seq": seq, "txHash": sent,
                               "alreadySent": True})
        verdict = self.verdict_of(seq)
        if verdict is None:
            raise AccuardError(f"There is no decision {seq}. Use the number `send` printed; "
                               "`accuard pending` lists what is waiting.")
        if verdict == "check":
            raise AccuardError(f"Decision {seq} was only a check: nothing will be sent. "
                               "Use `send` to pay.")
        if verdict != "needs_approval":
            raise AccuardError(f"Decision {seq} was {verdict.replace('_', ' ')}, not held for "
                               "the owner, so there is nothing to wait for.")
        deadline = time.monotonic() + timeout
        while True:
            status = self.approval_status(seq)
            if status == "approved":
                return self.send_approved(seq)
            if status == "rejected":
                return SendResult({"status": "rejected", "seq": seq,
                                   "error": "The owner rejected this transaction."})
            if time.monotonic() >= deadline:
                raise TimeoutError(f"No answer from the owner for decision {seq}.")
            time.sleep(max(0.2, min(poll, deadline - time.monotonic())))
