"""Minimal but strict-enough SIP/2.0 message parsing and serialization.

Only what this project needs is implemented: requests/responses, folded
headers, compact header names, Via branch / CSeq / dialog tags and the
common header construction helpers.
"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass, field

CRLF = "\r\n"

REASONS = {
    100: "Trying",
    180: "Ringing",
    181: "Call Is Being Forwarded",
    182: "Queued",
    183: "Session Progress",
    200: "OK",
    202: "Accepted",
    400: "Bad Request",
    404: "Not Found",
    405: "Method Not Allowed",
    408: "Request Timeout",
    481: "Call/Transaction Does Not Exist",
    486: "Busy Here",
    487: "Request Terminated",
    488: "Not Acceptable Here",
    500: "Server Internal Error",
    501: "Not Implemented",
    603: "Decline",
}

COMPACT_HEADERS = {
    "i": "Call-ID",
    "m": "Contact",
    "f": "From",
    "t": "To",
    "v": "Via",
    "c": "Content-Type",
    "l": "Content-Length",
    "k": "Supported",
    "s": "Subject",
    "e": "Content-Encoding",
}

_TAG_RE = re.compile(r";\s*tag\s*=\s*([^;>\s,]+)", re.IGNORECASE)
_BRANCH_RE = re.compile(r";\s*branch\s*=\s*([^;>\s,]+)", re.IGNORECASE)
_URI_HOSTPORT_RE = re.compile(r"^(?:sips?):(?:[^@;>]+@)?([^;>]+)")


def canonical_header(name: str) -> str:
    return COMPACT_HEADERS.get(name.lower(), name)


@dataclass
class SipMessage:
    is_request: bool
    method: str | None = None
    uri: str | None = None
    status_code: int | None = None
    reason: str | None = None
    version: str = "SIP/2.0"
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: str = ""

    # ---- header helpers -------------------------------------------------
    def get_all(self, name: str) -> list[str]:
        want = canonical_header(name).lower()
        return [v for k, v in self.headers if canonical_header(k).lower() == want]

    def get(self, name: str, default: str | None = None) -> str | None:
        values = self.get_all(name)
        return values[0] if values else default

    def add_header(self, name: str, value: str) -> None:
        self.headers.append((name, value))

    def set_header(self, name: str, value: str) -> None:
        want = canonical_header(name).lower()
        kept = [(k, v) for k, v in self.headers
                if canonical_header(k).lower() != want]
        self.headers = kept + [(name, value)]

    def pop_header(self, name: str) -> list[str]:
        want = canonical_header(name).lower()
        values = [v for k, v in self.headers
                  if canonical_header(k).lower() == want]
        self.headers = [(k, v) for k, v in self.headers
                        if canonical_header(k).lower() != want]
        return values

    # ---- derived fields -------------------------------------------------
    @property
    def call_id(self) -> str | None:
        return self.get("Call-ID")

    @property
    def cseq(self) -> tuple[int, str] | None:
        value = self.get("CSeq")
        if not value:
            return None
        parts = value.split()
        if len(parts) < 2:
            return None
        try:
            return int(parts[0]), parts[1].upper()
        except ValueError:
            return None

    @property
    def from_tag(self) -> str | None:
        return _tag(self.get("From"))

    @property
    def to_tag(self) -> str | None:
        return _tag(self.get("To"))

    @property
    def branch(self) -> str | None:
        vias = self.get_all("Via")
        return _branch(vias[0]) if vias else None

    def first_line(self) -> str:
        if self.is_request:
            return f"{self.method} {self.uri} {self.version}"
        return f"{self.version} {self.status_code} {self.reason or ''}".rstrip()

    def to_wire(self) -> str:
        if "Content-Length" not in [canonical_header(k) for k, _ in self.headers]:
            self.add_header("Content-Length", str(len(self.body.encode("utf-8"))))
        lines = [self.first_line()]
        lines.extend(f"{k}: {v}" for k, v in self.headers)
        return CRLF.join(lines) + CRLF + CRLF + self.body

    def to_bytes(self) -> bytes:
        return self.to_wire().encode("utf-8")


def header_tag(value: str | None) -> str | None:
    return _tag(value)


def _tag(value: str | None) -> str | None:
    if not value:
        return None
    match = _TAG_RE.search(value)
    return match.group(1) if match else None


def _branch(value: str | None) -> str | None:
    if not value:
        return None
    match = _BRANCH_RE.search(value)
    return match.group(1) if match else None


def parse_message(data: bytes | str) -> SipMessage:
    if isinstance(data, bytes):
        text = data.decode("utf-8", errors="replace")
    else:
        text = data
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    head, sep, body = text.partition("\n\n")
    lines = head.split("\n")
    if not lines or not lines[0].strip():
        raise ValueError("empty SIP message")

    start = lines[0].strip()
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        if line[:1] in (" ", "\t") and headers:
            name, value = headers[-1]
            headers[-1] = (name, value + " " + line.strip())
            continue
        if ":" not in line:
            raise ValueError(f"malformed header line: {line!r}")
        name, value = line.split(":", 1)
        headers.append((name.strip(), value.strip()))

    if start.startswith("SIP/2.0"):
        parts = start.split(" ", 2)
        if len(parts) < 2 or not parts[1].isdigit():
            raise ValueError(f"malformed status line: {start!r}")
        return SipMessage(
            is_request=False,
            status_code=int(parts[1]),
            reason=(parts[2] if len(parts) > 2 else REASONS.get(int(parts[1]), "")),
            headers=headers,
            body=body,
        )

    parts = start.split(" ")
    if len(parts) != 3 or parts[2] != "SIP/2.0":
        raise ValueError(f"malformed request line: {start!r}")
    return SipMessage(
        is_request=True,
        method=parts[0].upper(),
        uri=parts[1],
        headers=headers,
        body=body,
    )


def uri_user(uri: str) -> str | None:
    """Return the user part of sip:user@host."""
    if not uri.startswith(("sip:", "sips:")):
        return None
    rest = uri.split(":", 1)[1]
    rest = rest.split(";", 1)[0]
    rest = rest.split("?", 1)[0]
    if "@" not in rest:
        return None
    return rest.rsplit("@", 1)[0]


def uri_host_port(uri: str, default_port: int = 5060) -> tuple[str, int] | None:
    match = _URI_HOSTPORT_RE.match(uri)
    if not match:
        return None
    hostport = match.group(1)
    if ":" in hostport:
        host, port = hostport.rsplit(":", 1)
        try:
            return host, int(port)
        except ValueError:
            return host, default_port
    return hostport, default_port


def make_branch() -> str:
    return "z9hG4bK" + secrets.token_hex(8)


def make_tag() -> str:
    return secrets.token_hex(8)


def make_call_id(host: str) -> str:
    return f"{secrets.token_hex(8)}.{int(time.time() * 1000)}@{host}"


def ensure_to_tag(msg: SipMessage) -> None:
    to = msg.get("To")
    if to and _tag(to) is None:
        msg.set_header("To", to + f";tag={make_tag()}")


def make_response(
    request: SipMessage,
    status: int,
    *,
    to_tag: str | None = None,
    extra_headers: list[tuple[str, str]] | None = None,
    body: str = "",
) -> SipMessage:
    response = SipMessage(is_request=False, status_code=status,
                          reason=REASONS.get(status, ""), body=body)
    for via in request.get_all("Via"):
        response.add_header("Via", via)
    for name in ("From", "Call-ID", "CSeq"):
        value = request.get(name)
        if value:
            response.add_header(name, value)
    to = request.get("To")
    if to:
        if _tag(to) is None and to_tag:
            to = to + f";tag={to_tag}"
        response.add_header("To", to)
    for name, value in (extra_headers or []):
        response.add_header(name, value)
    response.add_header("Content-Length", str(len(body.encode("utf-8"))))
    return response


def make_ack_for_2xx(invite_200: SipMessage, *, advertise_host: str,
                     advertise_port: int, branch: str | None = None,
                     body: str = "") -> SipMessage:
    """Build the ACK for a 2xx INVITE response (new branch, not a transaction)."""
    contact = invite_200.get("Contact") or invite_200.get("m")
    target = contact_uri(contact) or invite_200.get("To", "")
    ack = SipMessage(is_request=True, method="ACK", uri=target, body=body)
    ack.add_header(
        "Via",
        f"SIP/2.0/UDP {advertise_host}:{advertise_port};branch={branch or make_branch()}",
    )
    ack.add_header("Max-Forwards", "70")
    for name in ("From", "To", "Call-ID", "CSeq"):
        value = invite_200.get(name)
        if value:
            ack.add_header(name, value)
    ack.add_header("Content-Length", str(len(body.encode("utf-8"))))
    return ack


def contact_uri(contact_header: str | None) -> str | None:
    """Extract sip:... URI from a Contact header value."""
    if not contact_header:
        return None
    match = re.search(r"<(sips?:[^>]+)>", contact_header)
    if match:
        return match.group(1)
    token = contact_header.split(";", 1)[0].strip()
    if token.startswith(("sip:", "sips:")):
        return token
    return None
