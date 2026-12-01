"""Single-seat SIP caller with race-safe hangup / redial behaviour.

Design notes
------------
* Every dialled call is an independent ``Call`` object keyed by its Call-ID.
  Incoming responses are routed by Call-ID (+ CSeq method), never by "latest
  call", so a late response for an old call can never mutate the current call.
* Hanging up frees the seat immediately (``current_call_no = None``) while the
  old call keeps its own transaction state alive until its final response is
  consumed.  A new call may therefore be dialled while earlier calls are still
  waiting for the phone.
* Hanging up a call that has a provisional response but no final response
  sends CANCEL.  A 200 to CANCEL only confirms the CANCEL request; the INVITE's
  final response (487 or, in a race, 200) is still processed.
* A 200 (or retransmitted 200) to the INVITE is always ACKed.  When the call
  was already hung up, exactly one BYE is started per dialog.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from dataclasses import dataclass, field
from typing import Any

from . import sip

log = logging.getLogger("sipconsole.dialer")


@dataclass
class DialerConfig:
    sip_bind_host: str = "0.0.0.0"
    sip_bind_port: int = 5060
    advertise_host: str = "127.0.0.1"
    advertise_port: int | None = None  # None -> use the bound UDP port
    phone_host: str = "127.0.0.1"
    phone_port: int = 5060
    phone_http_url: str = "http://127.0.0.1:8080"


@dataclass
class Call:
    call_no: int
    number: str
    call_id: str
    from_header: str
    to_header: str
    invite_uri: str
    invite_branch: str
    invite_cseq: int = 1
    state: str = "dialing"
    hung_up: bool = False
    provisional_received: bool = False
    final_received: bool = False
    cancel_sent: bool = False
    cancel_confirmed: bool = False
    ack_count: int = 0
    bye_count: int = 0
    bye_branch: str | None = None
    bye_cseq: int | None = None
    dialog_contact: str | None = None
    invitation: sip.SipMessage | None = None
    final_response: sip.SipMessage | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ended(self) -> bool:
        return self.state in ("ended", "failed")

    def event(self, direction: str, summary: str, wire: str | None = None) -> None:
        self.updated_at = time.time()
        entry: dict[str, Any] = {
            "at": round(self.updated_at - self.created_at, 4),
            "direction": direction,
            "summary": summary,
        }
        if wire is not None:
            entry["wire"] = wire
        self.events.append(entry)

    def snapshot(self) -> dict[str, Any]:
        return {
            "call_no": self.call_no,
            "number": self.number,
            "call_id": self.call_id,
            "state": self.state,
            "hung_up": self.hung_up,
            "provisional_received": self.provisional_received,
            "final_received": self.final_received,
            "cancel_sent": self.cancel_sent,
            "cancel_confirmed": self.cancel_confirmed,
            "ack_count": self.ack_count,
            "bye_count": self.bye_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "events": list(self.events),
        }


class Dialer:
    def __init__(self, config: DialerConfig) -> None:
        self.config = config
        self.transport: asyncio.DatagramTransport | None = None
        self.calls: dict[int, Call] = {}
        self.by_call_id: dict[str, Call] = {}
        self.current_call_no: int | None = None
        self._next_call_no = 1
        self._phone_ip: str | None = None
        self._phone_port: int | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _DialerProtocol(self),
            local_addr=(self.config.sip_bind_host, self.config.sip_bind_port),
        )
        self.transport = transport  # type: ignore[assignment]

    async def stop(self) -> None:
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    def expire_stale_calls(self) -> None:
        """Retire hung-up calls with no final response so history stays bounded.

        Called lazily from dial/hangup; does not touch the current live call.
        """
        cutoff = time.time() - 15.0
        for call in self.calls.values():
            if call.ended or not call.hung_up:
                continue
            if call.updated_at < cutoff:
                call.state = "ended"
                call.event("state", "ended (no final response within 15s)")

    # ------------------------------------------------------------------ helpers
    @property
    def advertise_port(self) -> int:
        if self.config.advertise_port is not None:
            return self.config.advertise_port
        if self.transport is not None:
            sock = self.transport.get_extra_info("socket")
            if sock is not None:
                return int(sock.getsockname()[1])
        return self.config.sip_bind_port

    def _advertise_sip(self) -> str:
        return f"{self.config.advertise_host}:{self.advertise_port}"

    async def _resolve_phone(self) -> tuple[str, int]:
        if self._phone_ip is None:
            loop = asyncio.get_running_loop()
            infos = await loop.getaddrinfo(
                self.config.phone_host, self.config.phone_port,
                type=socket.SOCK_DGRAM,
            )
            if not infos:
                raise RuntimeError(f"cannot resolve {self.config.phone_host}")
            sockaddr = infos[0][4]
            self._phone_ip, self._phone_port = sockaddr[0], sockaddr[1]
        return self._phone_ip, self._phone_port or self.config.phone_port

    def _send(self, message: sip.SipMessage, *, addr: tuple[str, int] | None = None,
              call: Call | None = None, direction: str = "out") -> None:
        if self.transport is None:
            raise RuntimeError("dialer UDP transport not started")
        data = message.to_bytes()
        self.transport.sendto(data, addr if addr is not None else self._phone_addr())
        if call is not None:
            call.event(direction, message.first_line(), message.to_wire())

    def _phone_addr(self) -> tuple[str, int]:
        if self._phone_ip is None:
            raise RuntimeError("phone address has not been resolved")
        return self._phone_ip, self._phone_port or self.config.phone_port

    def get_call(self, call_no: int) -> Call | None:
        return self.calls.get(call_no)

    def current_call(self) -> Call | None:
        if self.current_call_no is None:
            return None
        return self.calls.get(self.current_call_no)

    def _free_seat(self, call: Call) -> None:
        if self.current_call_no == call.call_no:
            self.current_call_no = None

    # ------------------------------------------------------------------ API actions
    async def dial(self, number: str) -> Call:
        # Seat is occupied only while a non-hung-up call is current.  Hung-up
        # calls stay in self.calls (transaction state) but the seat is free.
        self.expire_stale_calls()
        active = self.current_call()
        if active is not None and not active.hung_up and not active.ended:
            raise SeatBusy(active.call_no)
        await self._resolve_phone()
        call_no = self._next_call_no
        self._next_call_no += 1
        adv = self._advertise_sip()
        phone_uri = f"sip:{number}@{self._phone_ip}:{self._phone_port}"
        call = Call(
            call_no=call_no,
            number=number,
            call_id=sip.make_call_id(self.config.advertise_host),
            from_header=f"<sip:console@{self.config.advertise_host}>;tag={sip.make_tag()}",
            to_header=f"<{phone_uri}>",
            invite_uri=phone_uri,
            invite_branch=sip.make_branch(),
        )
        invite = sip.SipMessage(is_request=True, method="INVITE", uri=phone_uri)
        invite.add_header(
            "Via", f"SIP/2.0/UDP {adv};branch={call.invite_branch};rport")
        invite.add_header("Max-Forwards", "70")
        invite.add_header("From", call.from_header)
        invite.add_header("To", call.to_header)
        invite.add_header("Call-ID", call.call_id)
        invite.add_header("CSeq", f"{call.invite_cseq} INVITE")
        invite.add_header("Contact", f"<sip:console@{adv}>")
        invite.add_header("X-Seat-Call", str(call_no))
        invite.add_header("User-Agent", "sipconsole/1.0")
        invite.add_header("Content-Length", "0")
        call.invitation = invite
        self.calls[call_no] = call
        self.by_call_id[call.call_id] = call
        self.current_call_no = call_no
        self._send(invite, call=call)
        log.info("call %s dialled %s (Call-ID %s)", call_no, number, call.call_id)
        return call

    def hangup(self, call_no: int) -> Call:
        call = self.calls.get(call_no)
        if call is None:
            raise UnknownCall(call_no)
        if call.ended:
            raise CallAlreadyEnded(call_no)
        if call.hung_up:
            return call  # idempotent

        call.hung_up = True
        self._free_seat(call)
        if call.state == "answered":
            call.state = "bye_pending"
            self._send_bye(call)
        elif call.provisional_received and not call.final_received \
                and not call.cancel_sent:
            self._send_cancel(call)
        elif not call.final_received:
            # No provisional yet.  RFC 3261: do not CANCEL before a provisional
            # response; send it as soon as one arrives (see _on_invite_response).
            call.state = "hangup_pending"
            call.event("state", "hangup_pending (awaiting provisional/final)")
        return call

    # ------------------------------------------------------------------ CANCEL / ACK / BYE builders
    def _send_cancel(self, call: Call) -> None:
        if call.cancel_sent or call.final_received:
            return
        invite = call.invitation
        assert invite is not None
        cancel = sip.SipMessage(is_request=True, method="CANCEL", uri=call.invite_uri)
        for via in invite.get_all("Via"):
            cancel.add_header("Via", via)
        cancel.add_header("Max-Forwards", "70")
        cancel.add_header("From", invite.get("From") or call.from_header)
        cancel.add_header("To", invite.get("To") or call.to_header)
        cancel.add_header("Call-ID", call.call_id)
        cancel.add_header("CSeq", f"{call.invite_cseq} CANCEL")
        cancel.add_header("X-Seat-Call", str(call.call_no))
        cancel.add_header("Content-Length", "0")
        call.cancel_sent = True
        call.state = "cancelling"
        self._send(cancel, call=call)
        log.info("call %s CANCEL sent", call.call_no)

    def _ack_2xx(self, call: Call, response: sip.SipMessage) -> None:
        ack = sip.make_ack_for_2xx(
            response,
            advertise_host=self.config.advertise_host,
            advertise_port=self.advertise_port,
        )
        ack.add_header("X-Seat-Call", str(call.call_no))
        ack.set_header("Content-Length", "0")
        call.ack_count += 1
        self._send(ack, call=call)
        log.info("call %s ACK sent for 2xx (ack #%s)", call.call_no, call.ack_count)

    def _ack_non_2xx(self, call: Call, response: sip.SipMessage) -> None:
        ack = sip.SipMessage(is_request=True, method="ACK", uri=call.invite_uri)
        for via in response.get_all("Via"):
            ack.add_header("Via", via)
        ack.add_header("Max-Forwards", "70")
        for name in ("From", "To", "Call-ID"):
            value = response.get(name)
            if value:
                ack.add_header(name, value)
        cseq = response.cseq
        num = cseq[0] if cseq else call.invite_cseq
        ack.add_header("CSeq", f"{num} ACK")
        ack.add_header("X-Seat-Call", str(call.call_no))
        ack.add_header("Content-Length", "0")
        call.ack_count += 1
        self._send(ack, call=call)
        log.info("call %s ACK sent for %s (ack #%s)",
                 call.call_no, response.status_code, call.ack_count)

    def _send_bye(self, call: Call) -> None:
        if call.bye_count > 0:
            return  # one BYE per dialog, no matter how often 200 is repeated
        response = call.final_response
        if response is None:
            raise RuntimeError("BYE requires the INVITE final response")
        target = sip.contact_uri(response.get("Contact")) \
            or sip.contact_uri(response.get("To")) \
            or call.dialog_contact or call.invite_uri
        cseq_num = call.invite_cseq + 1
        branch = sip.make_branch()
        bye = sip.SipMessage(is_request=True, method="BYE", uri=target)
        bye.add_header(
            "Via",
            f"SIP/2.0/UDP {self._advertise_sip()};branch={branch};rport",
        )
        bye.add_header("Max-Forwards", "70")
        bye.add_header("From", response.get("From") or call.from_header)
        bye.add_header("To", response.get("To") or call.to_header)
        bye.add_header("Call-ID", call.call_id)
        bye.add_header("CSeq", f"{cseq_num} BYE")
        bye.add_header("X-Seat-Call", str(call.call_no))
        bye.add_header("User-Agent", "sipconsole/1.0")
        bye.add_header("Content-Length", "0")
        call.bye_count += 1
        call.bye_cseq = cseq_num
        call.bye_branch = branch
        call.state = "bye_pending"
        call.event("state", "bye_pending")
        self._send(bye, call=call)
        log.info("call %s BYE sent (bye #%s)", call.call_no, call.bye_count)

    # ------------------------------------------------------------------ inbound
    def on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            message = sip.parse_message(data)
        except ValueError as exc:
            log.warning("dropping malformed SIP datagram from %s: %s", addr, exc)
            return
        if message.is_request:
            self._on_request(message, addr)
        else:
            self._on_response(message)

    def _on_request(self, message: sip.SipMessage, addr: tuple[str, int]) -> None:
        call = self.by_call_id.get(message.call_id or "")
        if message.method in ("CANCEL", "BYE") and call is not None:
            call.event("in", message.first_line(), message.to_wire())
        if message.method == "ACK":
            if call is not None:
                call.event("in", "ACK (in-dialog, ignored)")
            return
        if message.method == "BYE" and call is not None:
            response = sip.make_response(message, 200, to_tag=sip.header_tag(call.from_header))
            self._send(response, addr=addr, call=call)
            call.state = "ended"
            self._free_seat(call)
            return
        if message.method == "CANCEL" and call is not None:
            response = sip.make_response(message, 200)
            self._send(response, addr=addr, call=call)
            return
        response = sip.make_response(message, 501)
        self.transport.sendto(response.to_bytes(), addr)  # type: ignore[union-attr]
        log.info("rejected inbound %s with 501", message.method)

    def _on_response(self, message: sip.SipMessage) -> None:
        call = self.by_call_id.get(message.call_id or "")
        if call is None:
            log.warning("ignoring response for unknown Call-ID %s", message.call_id)
            return
        cseq = message.cseq
        method = cseq[1] if cseq else None
        if method == "INVITE":
            if cseq and cseq[0] != call.invite_cseq:
                log.warning("call %s: ignoring INVITE response with foreign CSeq %s",
                            call.call_no, cseq)
                return
            self._on_invite_response(call, message)
        elif method == "CANCEL":
            call.event("in", message.first_line(), message.to_wire())
            if message.status_code is not None and 200 <= message.status_code < 300:
                # Only confirms the CANCEL request.  The INVITE is still pending.
                call.cancel_confirmed = True
                log.info("call %s CANCEL 200 received; awaiting INVITE final response",
                         call.call_no)
            else:
                log.info("call %s CANCEL answered %s", call.call_no,
                         message.status_code)
        elif method == "BYE":
            call.event("in", message.first_line(), message.to_wire())
            if message.status_code is not None and 200 <= message.status_code < 300:
                call.state = "ended"
                self._free_seat(call)
                log.info("call %s dialog ended (BYE 200)", call.call_no)
            else:
                log.warning("call %s BYE failed with %s", call.call_no,
                            message.status_code)
        else:
            call.event("in", message.first_line(), message.to_wire())

    def _on_invite_response(self, call: Call, message: sip.SipMessage) -> None:
        call.event("in", message.first_line(), message.to_wire())
        status = message.status_code or 0

        if 100 <= status < 200:
            call.provisional_received = True
            if not call.final_received and call.hung_up and not call.cancel_sent:
                # Hangup happened before any provisional response arrived.
                self._send_cancel(call)
            elif not call.final_received and not call.hung_up:
                call.state = "ringing"
            return

        if call.final_received:
            # A final response was already handled (phone retransmitted it).
            if status == 200:
                self._ack_2xx(call, message)  # retransmitted 2xx must be ACKed
                if call.hung_up and call.bye_count == 0:
                    call.final_response = message
                    self._send_bye(call)
            else:
                self._ack_non_2xx(call, message)
            log.info("call %s duplicate final response %s", call.call_no, status)
            return

        call.final_received = True
        call.final_response = message
        call.dialog_contact = sip.contact_uri(message.get("Contact"))

        if status == 200:
            self._ack_2xx(call, message)
            if call.hung_up:
                # Race: the phone answered although the seat cancelled.
                self._send_bye(call)
            else:
                call.state = "answered"
                call.event("state", "answered")
            log.info("call %s answered (200)", call.call_no)
            return

        self._ack_non_2xx(call, message)
        if status == 487 or call.cancel_sent:
            call.state = "ended"
        else:
            call.state = "failed"
        call.event("state", call.state)
        self._free_seat(call)
        log.info("call %s INVITE final %s -> %s", call.call_no, status, call.state)


class _DialerProtocol(asyncio.DatagramProtocol):
    def __init__(self, dialer: Dialer) -> None:
        self.dialer = dialer

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.dialer.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.dialer.on_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        log.warning("UDP error: %s", exc)


class SeatBusy(Exception):
    def __init__(self, call_no: int) -> None:
        self.call_no = call_no
        super().__init__(f"seat busy with call {call_no}")


class UnknownCall(Exception):
    def __init__(self, call_no: int) -> None:
        self.call_no = call_no
        super().__init__(f"unknown call {call_no}")


class CallAlreadyEnded(Exception):
    def __init__(self, call_no: int) -> None:
        self.call_no = call_no
        super().__init__(f"call {call_no} already ended")
