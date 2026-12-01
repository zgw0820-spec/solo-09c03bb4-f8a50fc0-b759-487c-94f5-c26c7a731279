"""End-to-end tests over real UDP between the console Dialer and MockPhone."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mockphone.phone import MockPhone, PhoneConfig  # noqa: E402
from sipconsole.dialer import Dialer, DialerConfig  # noqa: E402


PORT = 5600


async def _setup(phone_config: PhoneConfig | None = None):
    global PORT
    PORT += 1
    console_port = PORT
    PORT += 1
    phone_port = PORT
    config = phone_config or PhoneConfig(
        provisional_delay=0.05, final_delay=0.4, retransmit_200=0,
    )
    phone = MockPhone(config, port=phone_port)
    await phone.start()
    dialer = Dialer(DialerConfig(
        sip_bind_host="127.0.0.1",
        sip_bind_port=console_port,
        advertise_host="127.0.0.1",
        phone_host="127.0.0.1",
        phone_port=phone_port,
    ))
    await dialer.start()
    return dialer, phone


async def _teardown(dialer: Dialer, phone: MockPhone) -> None:
    await dialer.stop()
    await phone.stop()


async def wait_for(predicate, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached in time")


def methods(phone: MockPhone, call_no: int, direction: str = "in") -> list[str]:
    return [entry["method"] or str(entry["status"])
            for entry in phone.received_for(call_no) if entry["direction"] == direction]


def run(coro):
    return asyncio.run(coro)


def test_normal_dial_answer_hangup():
    async def scenario():
        dialer, phone = await _setup()
        try:
            call = await dialer.dial("8000")
            await wait_for(lambda: call.state == "answered")
            await wait_for(lambda: call.ack_count == 1)
            await wait_for(lambda: methods(phone, call.call_no) == ["INVITE", "ACK"])
            dialer.hangup(call.call_no)
            await wait_for(lambda: call.state == "ended")
            await wait_for(lambda: methods(phone, call.call_no) == ["INVITE", "ACK", "BYE"])
            assert call.bye_count == 1
            assert dialer.current_call_no is None
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_hangup_during_ringing_sends_cancel_then_dial_next():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.3,
            final_after_cancel_delay=0.4, retransmit_200=0))
        try:
            call = await dialer.dial("8001")
            await wait_for(lambda: call.provisional_received)
            dialer.hangup(call.call_no)
            assert dialer.current_call_no is None
            second = await dialer.dial("8002")       # redial while first is pending
            await wait_for(lambda: "CANCEL" in methods(phone, call.call_no))
            await wait_for(lambda: call.cancel_confirmed)
            await wait_for(lambda: call.final_received)
            await wait_for(lambda: call.state == "ended")
            assert methods(phone, call.call_no) == ["INVITE", "CANCEL", "ACK"]
            assert second.call_no == call.call_no + 1
            # second call is untouched by the first call's 487
            await wait_for(lambda: second.state == "answered")
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_cancel_200_does_not_ack_invite_487():
    """The CANCEL 200 must not be mistaken for the INVITE final response."""
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.5,
            final_after_cancel_delay=0.7, retransmit_200=0))
        try:
            call = await dialer.dial("8003")
            await wait_for(lambda: call.provisional_received)
            dialer.hangup(call.call_no)
            await wait_for(lambda: call.cancel_confirmed)
            assert not call.final_received
            assert call.state == "cancelling"
            await wait_for(lambda: call.final_received, timeout=2.0)
            assert call.ack_count == 1  # ACK to 487, not to the CANCEL 200
            assert "ACK" in methods(phone, call.call_no)
            assert call.final_response.status_code == 487
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_old_invite_200_after_hangup_ack_and_single_bye():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.3,
            final_after_cancel_delay=0.6, retransmit_200=3,
            retransmit_interval=0.2, answer_after_cancel=True))
        try:
            call = await dialer.dial("8004")
            await wait_for(lambda: call.provisional_received)
            dialer.hangup(call.call_no)
            # 200 races in despite CANCEL; retransmitted three more times.
            await wait_for(lambda: call.ack_count >= 4, timeout=3.0)
            await wait_for(lambda: call.bye_count == 1)
            await wait_for(lambda: call.state == "ended")
            assert call.bye_count == 1, "exactly one BYE per dialog"
            sent = methods(phone, call.call_no)
            assert sent[0] == "INVITE" and sent[1] == "CANCEL"
            assert sent.count("BYE") == 1
            assert sent.count("ACK") == 4  # original 200 + 3 retransmissions
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_stale_responses_do_not_touch_current_call():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.3, final_delay=0.6,
            final_after_cancel_delay=0.5))
        try:
            old = await dialer.dial("8005")
            dialer.hangup(old.call_no)
            current = await dialer.dial("8006")
            assert dialer.current_call_no == current.call_no

            # Inject a forged 200 for the old INVITE directly at the dialer.
            forged = _forge_200_for(dialer, old)
            dialer.on_datagram(forged, ("127.0.0.1", 1))
            await asyncio.sleep(0.05)

            assert dialer.current_call_no == current.call_no
            assert current.state != "ended"
            assert current.final_response is None
            assert old.ack_count == 1
            assert old.bye_count == 1
            # and the phone really got the BYE on the old dialog
            await wait_for(lambda: "BYE" in methods(phone, old.call_no))
            assert "BYE" not in methods(phone, current.call_no)
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def _forge_200_for(dialer: Dialer, call) -> bytes:
    from sipconsole import sip
    invite = call.invitation
    assert invite is not None
    response = sip.make_response(invite, 200, to_tag=sip.make_tag(),
                                 extra_headers=[("Contact", "<sip:phone@x>")])
    return response.to_bytes()


def test_retransmitted_provisional_does_not_resend_cancel():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.5,
            final_after_cancel_delay=0.6))
        try:
            call = await dialer.dial("8007")
            await wait_for(lambda: call.provisional_received)
            dialer.hangup(call.call_no)
            await wait_for(lambda: call.cancel_sent)
            phone.send_provisional_retransmit(call)
            await asyncio.sleep(0.05)
            assert methods(phone, call.call_no).count("CANCEL") == 1
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_hangup_before_provisional_cancels_on_first_provisional():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.2, final_delay=0.5,
            final_after_cancel_delay=0.6))
        try:
            call = await dialer.dial("8008")
            dialer.hangup(call.call_no)  # no provisional yet
            assert call.state == "hangup_pending"
            assert not call.cancel_sent
            await wait_for(lambda: call.cancel_sent, timeout=2.0)
            await wait_for(lambda: call.state == "ended")
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_busy_and_rejected_finals():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.2, final_status=486))
        try:
            call = await dialer.dial("8009")
            await wait_for(lambda: call.state == "failed")
            assert call.ack_count == 1
            assert dialer.current_call_no is None
            # Seat is free again for the next call.
            nxt = await dialer.dial("8010")
            await wait_for(lambda: nxt.state == "failed")
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_dial_while_seat_occupied_is_rejected():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.3))
        try:
            call = await dialer.dial("8011")
            with pytest.raises(Exception) as info:
                await dialer.dial("8012")
            assert "seat busy" in str(info.value)
            dialer.hangup(call.call_no)
            await wait_for(lambda: call.state == "ended")
            third = await dialer.dial("8013")
            assert third.call_no == call.call_no + 1
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_several_old_calls_pending_while_new_call_dials():
    """Two hung-up calls are still waiting for the phone; a third can dial."""
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.25, final_delay=0.4,
            final_after_cancel_delay=0.5))
        try:
            first = await dialer.dial("8014")
            dialer.hangup(first.call_no)          # no provisional yet
            second = await dialer.dial("8015")
            dialer.hangup(second.call_no)         # no provisional yet
            third = await dialer.dial("8016")     # seat free again
            assert [c.call_no for c in dialer.calls.values()] == [1, 2, 3]
            assert dialer.current_call_no == third.call_no

            # Both old calls CANCEL on their first provisional; third answers.
            await wait_for(lambda: first.cancel_sent and second.cancel_sent)
            await wait_for(lambda: first.state == "ended"
                           and second.state == "ended")
            await wait_for(lambda: third.state == "answered")
            assert third.call_id != first.call_id != second.call_id
            for old in (first, second):
                got = methods(phone, old.call_no)
                assert got == ["INVITE", "CANCEL", "ACK"], got
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_duplicate_200_after_answered_hangup_keeps_single_bye():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.2,
            retransmit_200=2, retransmit_interval=0.35))
        try:
            call = await dialer.dial("8017")
            await wait_for(lambda: call.state == "answered")
            await wait_for(lambda: call.ack_count == 1)
            dialer.hangup(call.call_no)
            await wait_for(lambda: call.state == "ended")
            # One more 200 arrives after the BYE: ACKed, but no second BYE.
            await wait_for(lambda: call.ack_count == 3, timeout=3.0)
            assert call.bye_count == 1
            await asyncio.sleep(0.5)
            sent = methods(phone, call.call_no)
            assert sent.count("BYE") == 1
            assert sent.count("ACK") == 3
        finally:
            await _teardown(dialer, phone)
    run(scenario())
