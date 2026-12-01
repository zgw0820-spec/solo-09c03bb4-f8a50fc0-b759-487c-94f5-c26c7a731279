"""Local mock SIP phone used for tests and the Docker Compose demo.

It is deliberately scriptable: provisional/final response delays,
retransmission of the final 200, and an "answer races the CANCEL" mode.
Every received SIP message is recorded under the ``X-Seat-Call`` number the
console puts on its requests, and exposed over HTTP for verification.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, field

from sipconsole import sip

log = logging.getLogger("mockphone")


@dataclass
class PhoneConfig:
    trying_immediate: bool = True
    provisional_delay: float = 0.2       # seconds before 180 Ringing
    final_delay: float = 1.0             # seconds after 180 before final
    final_status: int = 200              # 200 answer, or e.g. 486/603
    retransmit_200: int = 0              # extra copies of the final 200
    retransmit_interval: float = 0.3
    final_after_cancel_delay: float = 0.4
    answer_after_cancel: bool = False    # hoop: 200 arrives despite CANCEL
    cancel_response_status: int = 200    # 200 expected; >299 exercises errors
    bye_response_status: int = 200
    # DTMF INFO behaviour.  delay > 0 makes the console retransmit the same
    # transaction; reject_after accepts N keys then answers non-2xx; the extra
    # response copies exercise duplicate/late-response handling.
    dtmf_response_status: int = 200
    dtmf_response_delay: float = 0.0
    dtmf_response_retransmit: int = 0
    dtmf_response_retransmit_interval: float = 0.2
    dtmf_reject_after: int | None = None
    dtmf_reject_status: int = 488
    dtmf_drop_info: bool = False         # never answer INFO (timeout scenario)


@dataclass
class PhoneCall:
    call_no: int
    call_id: str
    invite: sip.SipMessage
    source: tuple[str, int]
    to_tag: str
    answered: bool = False
    final_sent: bool = False
    canceled: bool = False
    ended: bool = False
    received: list[dict] = field(default_factory=list)
    tasks: set[asyncio.Task] = field(default_factory=set)
    created_at: float = field(default_factory=time.monotonic)
    # DTMF: the key recorded per accepted transaction.  A transaction is
    # identified by branch + CSeq; retransmissions are answered but never
    # recorded twice (like a real phone).
    keys: dict[tuple[str | None, int | None], str] = field(default_factory=dict)
    info_transactions: dict[tuple[str | None, int | None],
                             tuple[int, int]] = field(default_factory=dict)
    info_calls: int = 0          # distinct INFO transactions received
    info_retransmissions: int = 0
    keys_recorded: list[dict] = field(default_factory=list)
    last_cseq: int = 0
    bye_from_peer: bool = False

    def record(self, message: sip.SipMessage, direction: str = "in") -> None:
        entry = {
            "at": round(time.monotonic() - self.created_at, 4),
            "direction": direction,
            "method": message.method,
            "status": message.status_code,
            "first_line": message.first_line(),
            "cseq": message.get("CSeq"),
            "via_branch": message.branch,
            "has_to_tag": sip.header_tag(message.get("To")) is not None,
            "content_type": message.get("Content-Type"),
            "signal": dtmf_signal(message.body) if message.method == "INFO" else None,
            "wire": message.to_wire(),
        }
        self.received.append(entry)

    def snapshot(self) -> dict:
        return {
            "call_no": self.call_no,
            "call_id": self.call_id,
            "answered": self.answered,
            "final_sent": self.final_sent,
            "canceled": self.canceled,
            "ended": self.ended,
            "bye_from_peer": self.bye_from_peer,
            "info_calls": self.info_calls,
            "info_retransmissions": self.info_retransmissions,
            "keys": "".join(self.keys.values()),
            "keys_recorded": list(self.keys_recorded),
            "received": list(self.received),
        }


def dtmf_signal(body: str) -> str | None:
    for line in body.replace("\r", "").split("\n"):
        name, _, value = line.partition("=")
        if name.strip().lower() == "signal":
            return value.strip()
    return None


class MockPhone:
    def __init__(self, config: PhoneConfig, *, host: str = "0.0.0.0",
                 port: int = 5060, contact_host: str = "127.0.0.1") -> None:
        self.config = config
        self.host = host
        self.port = port
        self.contact_host = contact_host
        self.transport: asyncio.DatagramTransport | None = None
        self.calls: dict[str, PhoneCall] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        transport, _ = await self._loop.create_datagram_endpoint(
            lambda: _PhoneProtocol(self), local_addr=(self.host, self.port),
        )
        self.transport = transport  # type: ignore[assignment]
        self.port = self.transport.get_extra_info("socket").getsockname()[1]

    async def stop(self) -> None:
        for call in self.calls.values():
            for task in call.tasks:
                task.cancel()
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    # ------------------------------------------------------------------
    def _send_to(self, message: sip.SipMessage, call: PhoneCall) -> None:
        if self.transport is None:
            return
        self.transport.sendto(message.to_bytes(), call.source)
        call.record(message, direction="out")

    def _schedule(self, call: PhoneCall, delay: float, coro_factory) -> None:
        """Run ``coro_factory()`` after ``delay`` seconds.

        A factory (not a coroutine) is used so tasks cancelled before they
        start never leave an un-awaited coroutine behind.
        """
        async def runner() -> None:
            try:
                await asyncio.sleep(delay)
                await coro_factory()
            except asyncio.CancelledError:
                pass
            finally:
                call.tasks.discard(asyncio.current_task())

        assert self._loop is not None
        task = self._loop.create_task(runner())
        call.tasks.add(task)

    # ------------------------------------------------------------------
    def on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            message = sip.parse_message(data)
        except ValueError as exc:
            log.warning("phone: bad SIP datagram from %s: %s", addr, exc)
            return
        if not message.is_request:
            return
        call_no_raw = message.get("X-Seat-Call")
        try:
            call_no = int(call_no_raw) if call_no_raw else 0
        except ValueError:
            call_no = 0
        call_id = message.call_id or ""

        if message.method == "INVITE":
            self._on_invite(message, addr, call_no, call_id)
            return
        if message.method == "CANCEL":
            self._on_cancel(message, addr, call_id)
            return
        if message.method == "ACK":
            self._on_ack(message, call_id)
            return
        if message.method == "BYE":
            self._on_bye(message, addr, call_id)
            return
        if message.method == "INFO":
            self._on_info(message, addr, call_id)
            return
        self._reply_simple(message, addr, 501)

    def _get(self, call_id: str) -> PhoneCall | None:
        return self.calls.get(call_id)

    def _reply_simple(self, message: sip.SipMessage, addr, status: int) -> None:
        response = sip.make_response(message, status, to_tag=sip.header_tag(message.get("To")))
        if self.transport is not None:
            self.transport.sendto(response.to_bytes(), addr)

    def _on_invite(self, message, addr, call_no, call_id) -> None:
        existing = self.calls.get(call_id)
        if existing is not None and call_id:
            # INVITE retransmission: replay the latest final, else ignore.
            existing.record(message)
            if existing.final_sent:
                self._send_to(sip.make_response(
                    message, self.config.final_status,
                    to_tag=existing.to_tag,
                    extra_headers=[("Contact", self._contact(call_id))],
                ), existing)
            return
        call = PhoneCall(
            call_no=call_no,
            call_id=call_id,
            invite=message,
            source=addr,
            to_tag=sip.make_tag(),
        )
        self.calls[call_id] = call
        call.record(message)
        log.info("phone: INVITE for seat call %s from %s", call_no, addr)
        if self.config.trying_immediate:
            self._send_to(sip.make_response(message, 100), call)
        self._schedule(call, self.config.provisional_delay,
                       lambda: self._send_provisional(call))

    def send_provisional_retransmit(self, call) -> None:
        """Push an extra 180 for the INVITE (tests retransmission handling)."""
        phone_call = self.calls.get(call.call_id)
        if phone_call is None or phone_call.final_sent:
            return
        self._send_to(sip.make_response(
            phone_call.invite, 180, to_tag=phone_call.to_tag), phone_call)

    def _contact(self, call_id: str) -> str:  # noqa: ARG002 - Contact per call
        return f"<sip:phone@{self.contact_host}:{self.port}>"

    async def _send_provisional(self, call: PhoneCall) -> None:
        if call.final_sent or call.canceled:
            return
        self._send_to(sip.make_response(call.invite, 180, to_tag=call.to_tag), call)
        self._schedule(call, self.config.final_delay, lambda: self._send_final(call))

    async def _send_final(self, call: PhoneCall) -> None:
        self._deliver_final(call)

    def _deliver_final(self, call: PhoneCall) -> None:
        if call.final_sent:
            return
        status = self.config.final_status
        headers = [("Contact", self._contact(call.call_id))]
        if status == 200:
            call.answered = True
        call.final_sent = True
        self._send_to(sip.make_response(
            call.invite, status, to_tag=call.to_tag, extra_headers=headers), call)
        log.info("phone: final %s for seat call %s", status, call.call_no)
        if status == 200:
            self._schedule_retransmissions(call)

    def _schedule_retransmissions(self, call: PhoneCall) -> None:
        for index in range(self.config.retransmit_200):
            delay = self.config.retransmit_interval * (index + 1)

            async def resend(call: PhoneCall) -> None:
                if self.config.final_status != 200:
                    return
                self._send_to(sip.make_response(
                    call.invite, 200, to_tag=call.to_tag,
                    extra_headers=[("Contact", self._contact(call.call_id))]),
                    call)
                log.info("phone: retransmitted 200 for seat call %s", call.call_no)

            self._schedule(call, delay, lambda: resend(call))

    def _on_cancel(self, message, addr, call_id) -> None:
        call = self._get(call_id)
        if call is None:
            self._reply_simple(message, addr, 481)
            return
        call.record(message)
        call.canceled = True
        status = self.config.cancel_response_status
        response = sip.make_response(message, status, to_tag=call.to_tag)
        self._send_to(response, call)
        log.info("phone: CANCEL for seat call %s -> %s", call.call_no, status)
        if call.final_sent:
            return
        for task in list(call.tasks):
            task.cancel()
        call.tasks.clear()
        if self.config.answer_after_cancel:
            # Race: INVITE 200 is produced even though CANCEL was received.
            self._schedule(call, self.config.final_after_cancel_delay,
                           lambda: self._final_after_cancel_200(call))
            return
        self._schedule(call, self.config.final_after_cancel_delay,
                       lambda: self._final_after_cancel_487(call))

    async def _final_after_cancel_200(self, call: PhoneCall) -> None:
        if call.final_sent:
            return
        self._deliver_final(call)

    async def _final_after_cancel_487(self, call: PhoneCall) -> None:
        if call.final_sent:
            return
        call.final_sent = True
        self._send_to(sip.make_response(
            call.invite, 487, to_tag=call.to_tag), call)
        log.info("phone: 487 Request Terminated for seat call %s", call.call_no)

    def _on_ack(self, message, call_id) -> None:
        call = self._get(call_id)
        if call is None:
            return
        call.record(message)
        log.info("phone: ACK for seat call %s (CSeq %s)",
                 call.call_no, message.get("CSeq"))

    def _on_bye(self, message, addr, call_id) -> None:
        call = self._get(call_id)
        if call is None:
            self._reply_simple(message, addr, 481)
            return
        call.record(message)
        call.ended = True
        status = self.config.bye_response_status
        response = sip.make_response(message, status, to_tag=call.to_tag)
        if self.transport is not None:
            self.transport.sendto(response.to_bytes(), addr)
        log.info("phone: BYE for seat call %s -> %s", call.call_no, status)

    # ------------------------------------------------------------------ DTMF INFO
    def _on_info(self, message, addr, call_id) -> None:
        call = self._get(call_id)
        if call is None:
            self._reply_simple(message, addr, 481)
            return
        call.record(message)
        key = (message.branch, (message.cseq or (None, None))[0])
        existing = call.info_transactions.get(key)
        if existing is not None:
            # Same branch + CSeq: a retransmission of the same transaction.
            # Answer it, but never record the key a second time.
            call.info_retransmissions += 1
            status, remaining = existing
            call.info_transactions[key] = (status, max(0, remaining - 1))
            if self.config.dtmf_drop_info:
                return
            delay = self.config.dtmf_response_delay if remaining > 0 else 0.0
            self._schedule(call, delay,
                           lambda: self._send_info_response(message, call, status))
            log.info("phone: INFO retransmission (branch %s CSeq %s) "
                     "for seat call %s; key not recorded again",
                     message.branch, message.cseq, call.call_no)
            return

        call.info_calls += 1
        cseq = message.cseq[0] if message.cseq else 0
        call.last_cseq = max(call.last_cseq, cseq)
        signal = dtmf_signal(message.body)
        if self.config.dtmf_drop_info:
            # Record the transaction but never answer: console must time out.
            call.info_transactions[key] = (0, 0)
            log.info("phone: INFO key %r on seat call %s dropped (no response)",
                     signal, call.call_no)
            return
        # The phone rejects keys after N accepted ones (when configured).
        accepted = len(call.keys)
        if (self.config.dtmf_reject_after is not None
                and accepted >= self.config.dtmf_reject_after):
            status = self.config.dtmf_reject_status
            log.info("phone: rejecting DTMF key %r on seat call %s with %s",
                     signal, call.call_no, status)
        else:
            status = self.config.dtmf_response_status
            call.keys[key] = signal or ""
            call.keys_recorded.append({
                "at": round(time.monotonic() - call.created_at, 4),
                "signal": signal,
                "cseq": cseq,
                "branch": key[0],
            })
        copies = self.config.dtmf_response_retransmit
        call.info_transactions[key] = (status, copies)
        self._schedule(call, self.config.dtmf_response_delay,
                       lambda: self._send_info_response(message, call, status,
                                                        copies=copies))
        log.info("phone: INFO key %r on seat call %s -> %s (CSeq %s)",
                 signal, call.call_no, status, cseq)

    async def _send_info_response(self, message, call: PhoneCall, status: int,
                                  *, copies: int = 0) -> None:
        self._send_to(sip.make_response(message, status, to_tag=call.to_tag), call)
        for index in range(copies):
            async def resend() -> None:
                self._send_to(
                    sip.make_response(message, status, to_tag=call.to_tag), call)
                log.info("phone: extra INFO response %s for seat call %s",
                         status, call.call_no)

            self._schedule(call,
                           self.config.dtmf_response_retransmit_interval
                           * (index + 1),
                           lambda: resend())

    def bye_from_phone(self, call_id: str) -> bool:
        """Simulate the far end hanging up (peer BYE) for this dialog."""
        call = self._get(call_id)
        if call is None or self.transport is None:
            return False
        call.last_cseq += 1
        from_header = call.invite.get("To")
        to_header = call.invite.get("From")
        if from_header is None or to_header is None:
            return False
        bye = sip.SipMessage(
            is_request=True, method="BYE",
            uri=sip.contact_uri(call.invite.get("Contact")) or "",
        )
        bye.add_header("Via", f"SIP/2.0/UDP "
                              f"{self.contact_host}:{self.port};branch={sip.make_branch()}")
        bye.add_header("Max-Forwards", "70")
        bye.add_header("From", from_header)
        bye.add_header("To", to_header)
        bye.add_header("Call-ID", call.call_id)
        bye.add_header("CSeq", f"{call.last_cseq} BYE")
        bye.add_header("Content-Length", "0")
        call.bye_from_peer = True
        self._send_to(bye, call)
        log.info("phone: peer BYE sent for seat call %s", call.call_no)
        return True

    # ------------------------------------------------------------------ HTTP helpers
    def received_for(self, call_no: int) -> list[dict]:
        return [entry for call in self.calls.values() if call.call_no == call_no
                for entry in call.received]

    def snapshot(self) -> list[dict]:
        return [call.snapshot() for call in self.calls.values()]

    def reset(self) -> None:
        for call in self.calls.values():
            for task in call.tasks:
                task.cancel()
        self.calls.clear()


class _PhoneProtocol(asyncio.DatagramProtocol):
    def __init__(self, phone: MockPhone) -> None:
        self.phone = phone

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.phone.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.phone.on_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        log.warning("phone UDP error: %s", exc)
