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
* DTMF runs as one sequence per call.  Each digit is one INFO transaction
  (application/dtmf-relay).  The next digit is sent only after the current
  transaction receives a 2xx.  A non-2xx or transaction timeout stops the
  sequence; the timed-out digit is "unknown" (delivery unknown) and the call
  stays up.  Retransmissions reuse the same branch and CSeq; every new INFO
  and the BYE take the next dialog CSeq.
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

DTMF_CONTENT_TYPE = "application/dtmf-relay"


@dataclass
class DialerConfig:
    sip_bind_host: str = "0.0.0.0"
    sip_bind_port: int = 5060
    advertise_host: str = "127.0.0.1"
    advertise_port: int | None = None  # None -> use the bound UDP port
    phone_host: str = "127.0.0.1"
    phone_port: int = 5060
    phone_http_url: str = "http://127.0.0.1:8080"
    # Non-INVITE transaction timers for one DTMF INFO (RFC 3261 Timer E/F).
    dtmf_t1: float = 0.5
    dtmf_t2: float = 4.0
    dtmf_timeout: float = 32.0


@dataclass
class DtmfWaiter:
    """First final response of the currently in-flight INFO transaction."""

    cseq: int
    index: int
    event: asyncio.Event = field(default_factory=asyncio.Event)
    status: int | None = None


@dataclass
class DtmfSequence:
    """One submitted DTMF string; digits are sent strictly one after another."""

    sequence_no: int
    digits: str
    duration: int = 100
    state: str = "sending"  # sending -> completed | stopped
    stop_reason: str | None = None  # timeout | rejected | call_ended
    entries: list[dict[str, Any]] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    task: asyncio.Task | None = field(default=None, repr=False, compare=False)
    waiter: DtmfWaiter | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        for index, digit in enumerate(self.digits):
            self.entries.append({
                "index": index,
                "digit": digit,
                "state": "pending",
                "cseq": None,
                "attempts": 0,
                "last_status": None,
                "reason": None,
            })

    @property
    def active(self) -> bool:
        return self.state == "sending"

    def snapshot(self) -> dict[str, Any]:
        confirmed = [entry for entry in self.entries
                     if entry["state"] == "confirmed"]
        pending_index = next(
            (entry["index"] for entry in self.entries
             if entry["state"] in ("pending", "sending")),
            len(self.entries),
        )
        return {
            "sequence_no": self.sequence_no,
            "digits": self.digits,
            "duration": self.duration,
            "state": self.state,
            "stop_reason": self.stop_reason,
            "total": len(self.entries),
            "confirmed_count": len(confirmed),
            # Plain left-to-right list of confirmed keys for the operator.
            "confirmed_digits": "".join(entry["digit"] for entry in confirmed),
            "confirmed_positions": [entry["index"] for entry in confirmed],
            "next_index": pending_index,
            "entries": [{k: v for k, v in entry.items() if not k.startswith("_")}
                        for entry in self.entries],
            "started_at": self.started_at,
            "updated_at": self.updated_at,
        }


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
    dialog_cseq: int = 1
    dtmf_sequences: dict[int, DtmfSequence] = field(default_factory=dict)
    next_dtmf_sequence_no: int = 1
    dtmf_info_count: int = 0
    dtmf_retransmit_count: int = 0
    invitation: sip.SipMessage | None = None
    final_response: sip.SipMessage | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ended(self) -> bool:
        return self.state in ("ended", "failed")

    def next_cseq(self) -> int:
        """Allocate the next in-dialog CSeq (shared by INFO and BYE)."""
        self.dialog_cseq += 1
        return self.dialog_cseq

    def active_dtmf(self) -> DtmfSequence | None:
        for sequence in self.dtmf_sequences.values():
            if sequence.active:
                return sequence
        return None

    def dialog_target(self) -> str:
        """Request URI for in-dialog requests (the phone's Contact)."""
        if self.final_response is not None:
            contact = sip.contact_uri(self.final_response.get("Contact"))
            if contact:
                return contact
        return self.dialog_contact or self.invite_uri

    def dialog_to_header(self) -> str:
        """To header with the remote tag established by the INVITE 200."""
        if self.final_response is not None:
            to = self.final_response.get("To")
            if to:
                return to
        return self.to_header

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
        active = self.active_dtmf()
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
            "dialog_cseq": self.dialog_cseq,
            "dtmf_info_count": self.dtmf_info_count,
            "dtmf_retransmit_count": self.dtmf_retransmit_count,
            "dtmf": {
                "active_sequence_no": active.sequence_no if active else None,
                "sequences": [sequence.snapshot()
                              for sequence in self.dtmf_sequences.values()],
            },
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
        for call in self.calls.values():
            for sequence in call.dtmf_sequences.values():
                if sequence.task is not None and not sequence.task.done():
                    sequence.task.cancel()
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
        self._stop_dtmf(call, "call_ended", stop_retransmits=True)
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

    # ------------------------------------------------------------------ DTMF
    async def submit_dtmf(self, call_no: int, digits: str,
                          duration: int = 100) -> DtmfSequence:
        """Start one DTMF string on an answered call; returns immediately."""
        call = self.calls.get(call_no)
        if call is None:
            raise UnknownCall(call_no)
        if call.ended:
            raise DtmfUnavailable("call_not_active", "the call has ended")
        if call.hung_up:
            raise DtmfUnavailable("call_not_active",
                                  "the call is hung up")
        if call.state != "answered" or not call.final_received:
            raise DtmfUnavailable("call_not_answered",
                                  f"call state is {call.state!r}")
        if call.active_dtmf() is not None:
            raise DtmfSequenceBusy(call.active_dtmf().sequence_no)
        if not digits:
            raise DtmfInvalidDigits("empty sequence")

        sequence = DtmfSequence(
            sequence_no=call.next_dtmf_sequence_no,
            digits=digits,
            duration=duration,
        )
        call.next_dtmf_sequence_no += 1
        call.dtmf_sequences[sequence.sequence_no] = sequence
        sequence.task = asyncio.get_running_loop().create_task(
            self._run_dtmf(call, sequence))
        sequence.task.add_done_callback(
            lambda task: _consume_task_error(task, call.call_no))
        call.event("state", f"dtmf sequence #{sequence.sequence_no} submitted: "
                            f"{digits!r} ({len(digits)} keys)")
        log.info("call %s DTMF #%s submitted %r", call_no,
                 sequence.sequence_no, digits)
        return sequence

    def _stop_dtmf(self, call: Call, reason: str,
                   *, stop_retransmits: bool = True) -> None:
        """Stop the active sequence and wake its runner so it exits promptly."""
        sequence = call.active_dtmf()
        if sequence is None:
            return
        sequence.state = "stopped"
        sequence.stop_reason = reason
        sequence.updated_at = time.time()
        for entry in sequence.entries:
            if entry["state"] == "sending":
                # Hangup/peer BYE raced the in-flight INFO: we cannot know
                # whether the key was delivered.
                entry.update(state="unknown", reason=reason)
            elif entry["state"] == "pending":
                entry["state"] = "cancelled"
        if stop_retransmits:
            sequence.waiter = None
        if sequence.task is not None and not sequence.task.done():
            sequence.task.cancel()
            call.event("state", f"dtmf sequence #{sequence.sequence_no} "
                                f"stopped ({reason})")
            log.info("call %s DTMF #%s stopped (%s)", call.call_no,
                     sequence.sequence_no, reason)

    async def _run_dtmf(self, call: Call, sequence: DtmfSequence) -> None:
        try:
            for index, digit in enumerate(sequence.digits):
                entry = sequence.entries[index]
                if call.hung_up or call.ended:
                    raise _DtmfAborted("call_ended")
                if sequence.state != "sending":
                    return
                entry["state"] = "sending"
                entry["attempts"] = 1
                sequence.updated_at = time.time()
                self._send_dtmf_info(call, sequence, index)
                status = await self._await_dtmf_response(call, sequence,
                                                         index)
                if sequence.state != "sending":
                    # Stopped while waiting (hangup / peer BYE / cancel).
                    if entry["state"] == "sending":
                        entry.update(state="unknown", reason=sequence.stop_reason)
                    return
                if status is None:
                    entry.update(state="unknown", reason="timeout")
                    self._finish_dtmf(
                        call, sequence, "stopped", "timeout",
                        f"digit #{index} {digit!r} timed out "
                        f"(delivery unknown)")
                    return
                entry["last_status"] = status
                if 200 <= status < 300:
                    entry.update(state="confirmed", reason=None)
                    sequence.updated_at = time.time()
                    log.info("call %s DTMF #%s digit #%s %r confirmed (%s)",
                             call.call_no, sequence.sequence_no, index,
                             digit, status)
                else:
                    # Non-2xx final answer: stop sending; later keys are unsent.
                    entry.update(state="rejected", reason=f"status_{status}")
                    self._finish_dtmf(
                        call, sequence, "stopped", "rejected",
                        f"digit #{index} {digit!r} rejected with {status}")
                    return
            self._finish_dtmf(call, sequence, "completed", None,
                              f"dtmf sequence #{sequence.sequence_no} completed")
        except asyncio.CancelledError:
            raise
        except _DtmfAborted:
            self._finish_dtmf(call, sequence, "stopped", "call_ended",
                              "call ended before all keys were sent")
        except Exception:  # noqa: BLE001 - keep the task from dying silently
            log.exception("call %s DTMF sequence #%s failed", call.call_no,
                          sequence.sequence_no)
            self._finish_dtmf(call, sequence, "stopped", "error",
                              "internal error while sending DTMF")
        finally:
            sequence.waiter = None

    async def _await_dtmf_response(self, call: Call, sequence: DtmfSequence,
                                   index: int) -> int | None:
        """Wait for the first final response, retransmitting the same INFO.

        Returns the final status, or ``None`` when the transaction timed out.
        Retransmissions reuse the identical branch and CSeq, so a phone that
        accepts the first copy ignores the retransmissions (records the key once).
        """
        entry = sequence.entries[index]
        waiter = DtmfWaiter(cseq=call.dialog_cseq, index=index)
        sequence.waiter = waiter
        deadline = asyncio.get_running_loop().time() + self.config.dtmf_timeout
        interval = self.config.dtmf_t1
        retransmissions = 0
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                entry["attempts"] = 1 + retransmissions
                return waiter.status if waiter.event.is_set() else None
            try:
                # wait_for returns early when the final response arrives.
                await asyncio.wait_for(waiter.event.wait(),
                                       timeout=min(interval, remaining))
                break
            except asyncio.TimeoutError:
                if waiter.event.is_set():
                    break
                if call.hung_up or call.ended:
                    raise _DtmfAborted("call_ended")
                if sequence.state != "sending":
                    return waiter.status
                interval = min(self.config.dtmf_t2, interval * 2)
                retransmissions += 1
                entry["attempts"] = 1 + retransmissions
                call.dtmf_retransmit_count += 1
                self._send_dtmf_info(call, sequence, index, retransmit=True)
        entry["attempts"] = 1 + retransmissions
        return waiter.status

    def _send_dtmf_info(self, call: Call, sequence: DtmfSequence, index: int,
                        *, retransmit: bool = False) -> None:
        """Send (or retransmit) the INFO for digit ``index``.

        A new digit takes a fresh branch and the next dialog CSeq.  A retransmission
        reuses the exact branch and CSeq of the original transaction.
        """
        entry = sequence.entries[index]
        if entry["index"] != index:  # pragma: no cover - defensive
            raise AssertionError
        if not retransmit or entry["cseq"] is None:
            branch = sip.make_branch()
            cseq_num = call.next_cseq()
            entry["cseq"] = cseq_num
            entry["_branch"] = branch
        else:
            branch = entry["_branch"]
            cseq_num = entry["cseq"]
            assert branch is not None and cseq_num is not None
        body = f"Signal={entry['digit']}\r\nDuration={sequence.duration}\r\n"
        info = sip.SipMessage(is_request=True, method="INFO",
                              uri=call.dialog_target(), body=body)
        info.add_header("Via",
                        f"SIP/2.0/UDP {self._advertise_sip()};branch={branch};rport")
        info.add_header("Max-Forwards", "70")
        info.add_header("From", call.from_header)
        info.add_header("To", call.dialog_to_header())
        info.add_header("Call-ID", call.call_id)
        info.add_header("CSeq", f"{cseq_num} INFO")
        info.add_header("Contact", f"<sip:console@{self._advertise_sip()}>")
        info.add_header("X-Seat-Call", str(call.call_no))
        info.add_header("User-Agent", "sipconsole/1.0")
        info.add_header("Content-Type", DTMF_CONTENT_TYPE)
        info.add_header("Content-Length", str(len(body.encode("utf-8"))))
        call.dtmf_info_count += 1
        self._send(info, call=call)
        log.info("call %s DTMF #%s digit #%s %r INFO CSeq %s%s",
                 call.call_no, sequence.sequence_no, index, entry["digit"],
                 cseq_num, " (retransmission)" if retransmit else "")

    def _finish_dtmf(self, call: Call, sequence: DtmfSequence, state: str,
                     reason: str | None, summary: str) -> None:
        if sequence.state != "sending":
            return  # already stopped by hangup / BYE
        sequence.state = state
        sequence.stop_reason = reason
        sequence.updated_at = time.time()
        sequence.waiter = None
        for entry in sequence.entries:
            if entry["state"] in ("pending", "sending"):
                entry["state"] = "unsent" if reason in ("timeout", "rejected") \
                    else "cancelled"
        call.event("state", summary)
        log.info("call %s DTMF #%s %s (%s)", call.call_no,
                 sequence.sequence_no, state, reason or "ok")

    def dtmf_status(self, call_no: int) -> tuple[Call, DtmfSequence | None]:
        call = self.calls.get(call_no)
        if call is None:
            raise UnknownCall(call_no)
        if not call.dtmf_sequences:
            return call, None
        active = call.active_dtmf()
        if active is not None:
            return call, active
        return call, list(call.dtmf_sequences.values())[-1]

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
        target = call.dialog_target()
        # INFO and BYE share one incrementing in-dialog CSeq.
        cseq_num = call.next_cseq()
        branch = sip.make_branch()
        bye = sip.SipMessage(is_request=True, method="BYE", uri=target)
        bye.add_header(
            "Via",
            f"SIP/2.0/UDP {self._advertise_sip()};branch={branch};rport",
        )
        bye.add_header("Max-Forwards", "70")
        bye.add_header("From", response.get("From") or call.from_header)
        bye.add_header("To", call.dialog_to_header())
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
            self._stop_dtmf(call, "call_ended", stop_retransmits=True)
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
                self._stop_dtmf(call, "call_ended", stop_retransmits=True)
                log.info("call %s dialog ended (BYE 200)", call.call_no)
            else:
                log.warning("call %s BYE failed with %s", call.call_no,
                            message.status_code)
        elif method == "INFO":
            self._on_dtmf_response(call, message)
        else:
            call.event("in", message.first_line(), message.to_wire())

    def _on_dtmf_response(self, call: Call, message: sip.SipMessage) -> None:
        """Route an INFO response to the in-flight transaction.

        Only the first final response for the exact in-flight CSeq can advance
        the sequence.  Duplicate/late responses, provisional responses and
        responses for an already completed CSeq are recorded but ignored.
        """
        cseq = message.cseq
        status = message.status_code
        sequence = call.active_dtmf()
        if cseq is not None and status is not None and status >= 200:
            call.event("in", message.first_line(), message.to_wire() + "\n"
                       f"(INFO response to CSeq {cseq[0]})")
        if sequence is None or sequence.waiter is None or cseq is None:
            if cseq is not None and status is not None and status >= 200:
                call.event("dtmf", f"ignored late INFO response "
                                  f"{status} for CSeq {cseq[0]} "
                                  f"(no transaction waiting)")
            return
        waiter = sequence.waiter
        if cseq[0] != waiter.cseq:
            if status is not None and status >= 200:
                call.event("dtmf", f"ignored INFO response {status} for "
                                  f"CSeq {cseq[0]} (in-flight is {waiter.cseq})")
            return
        if status is None or status < 200:
            return  # provisional response: keep waiting
        if waiter.event.is_set():
            call.event("dtmf", f"ignored duplicate INFO response {status} "
                              f"for CSeq {cseq[0]}")
            return
        waiter.status = status
        waiter.event.set()
        log.info("call %s INFO CSeq %s -> %s", call.call_no, cseq[0], status)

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


class DtmfUnavailable(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class DtmfSequenceBusy(Exception):
    def __init__(self, sequence_no: int) -> None:
        self.sequence_no = sequence_no
        super().__init__(f"DTMF sequence {sequence_no} is still sending")


class DtmfInvalidDigits(Exception):
    pass


class _DtmfAborted(Exception):
    pass


def _consume_task_error(task: asyncio.Task, call_no: int) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:  # pragma: no cover - defensive, run() handles errors
        log.error("DTMF task for call %s crashed", call_no, exc_info=exc)
