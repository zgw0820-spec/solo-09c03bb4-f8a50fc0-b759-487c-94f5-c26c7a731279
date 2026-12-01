"""DTMF sequence tests over real UDP between Dialer and MockPhone."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mockphone.phone import MockPhone, PhoneConfig  # noqa: E402
from sipconsole import sip  # noqa: E402
from sipconsole.dialer import (  # noqa: E402
    Dialer,
    DialerConfig,
    DtmfSequenceBusy,
    DtmfUnavailable,
)

PORT = 6000


async def _setup(phone_config: PhoneConfig | None = None, *,
                 dtmf_t1: float = 0.1, dtmf_t2: float = 0.4,
                 dtmf_timeout: float = 2.0):
    global PORT
    PORT += 1
    console_port = PORT
    PORT += 1
    phone_port = PORT
    config = phone_config or PhoneConfig(
        provisional_delay=0.05, final_delay=0.2, retransmit_200=0)
    phone = MockPhone(config, port=phone_port)
    await phone.start()
    dialer = Dialer(DialerConfig(
        sip_bind_host="127.0.0.1",
        sip_bind_port=console_port,
        advertise_host="127.0.0.1",
        phone_host="127.0.0.1",
        phone_port=phone_port,
        dtmf_t1=dtmf_t1,
        dtmf_t2=dtmf_t2,
        dtmf_timeout=dtmf_timeout,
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
            for entry in phone.received_for(call_no)
            if entry["direction"] == direction]


def info_entries(phone: MockPhone, call_no: int) -> list[dict]:
    """All INFO requests the phone received, in order."""
    return [entry for entry in phone.received_for(call_no)
            if entry["direction"] == "in" and entry["method"] == "INFO"]


def run(coro):
    return asyncio.run(coro)


async def answered_call(dialer: Dialer, number: str = "8000"):
    call = await dialer.dial(number)
    await wait_for(lambda: call.state == "answered")
    return call


def test_full_sequence_sent_key_by_key_and_bye_after():
    """Responses are delayed -> same INFO is retransmitted; phone records once."""
    async def scenario():
        # 0.3 s response delay vs T1 0.1 s => several retransmissions per key.
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.2,
            dtmf_response_delay=0.25), dtmf_t1=0.1, dtmf_t2=0.4)
        try:
            call = await answered_call(dialer)
            sequence = await dialer.submit_dtmf(call.call_no, "1234")
            # Submission is asynchronous: returns before any key is confirmed.
            assert sequence.sequence_no == 1
            assert sequence.state == "sending"
            assert sequence.snapshot()["confirmed_count"] == 0

            await wait_for(lambda: sequence.state == "completed", timeout=5)
            status = sequence.snapshot()
            assert status["confirmed_count"] == 4
            assert status["confirmed_digits"] == "1234"
            assert [e["state"] for e in status["entries"]] == ["confirmed"] * 4

            infos = info_entries(phone, call.call_no)
            assert len(infos) > 4, "expected retransmissions of the same INFO"
            phone_call = phone.calls[call.call_id]
            assert phone_call.info_calls == 4, "one distinct transaction per key"
            assert phone_call.keys_recorded and phone_call.snapshot()["keys"] == "1234"

            # Every distinct key has its own CSeq; retransmissions reuse it.
            distinct: dict[int, str] = {}
            for entry in infos:
                number = int(entry["cseq"].split()[0])
                distinct.setdefault(number, entry["signal"])
            assert sorted(distinct) == [2, 3, 4, 5]
            assert [distinct[n] for n in sorted(distinct)] == list("1234")
            # Each transaction keeps its own branch; retransmissions repeat it.
            branches_per_cseq: dict[int, set[str]] = {}
            for entry in infos:
                number = int(entry["cseq"].split()[0])
                branches_per_cseq.setdefault(number, set()).add(entry["via_branch"])
            assert all(len(b) == 1 for b in branches_per_cseq.values())

            dialer.hangup(call.call_no)
            await wait_for(lambda: call.state == "ended")
            bye = [e for e in phone.received_for(call.call_no)
                   if e["direction"] == "in" and e["method"] == "BYE"]
            assert len(bye) == 1
            assert int(bye[0]["cseq"].split()[0]) == call.dialog_cseq == 6
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_duplicate_and_late_responses_never_advance_progress():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.2,
            dtmf_response_delay=0.15,
            dtmf_response_retransmit=2,
            dtmf_response_retransmit_interval=0.1), dtmf_t1=0.3)
        try:
            call = await answered_call(dialer)
            sequence = await dialer.submit_dtmf(call.call_no, "123")
            await wait_for(lambda: sequence.state == "completed", timeout=4)
            # Wait for the extra response copies to arrive; none may change state.
            await asyncio.sleep(0.6)
            status = sequence.snapshot()
            assert status["confirmed_count"] == 3
            assert status["confirmed_digits"] == "123"
            assert phone.calls[call.call_id].snapshot()["keys"] == "123"
            assert any("ignored" in e["summary"] for e in call.events)

            # Forge a late 200 for an already completed INFO transaction.
            forged = _forge_info_200(call, call_id=call.call_id, cseq=2)
            dialer.on_datagram(forged, ("127.0.0.1", 1))
            forged = _forge_info_200(call, call_id=call.call_id, cseq=99)
            dialer.on_datagram(forged, ("127.0.0.1", 1))
            await asyncio.sleep(0.05)
            assert sequence.snapshot()["confirmed_count"] == 3
            assert sequence.state == "completed"
            assert call.state == "answered"
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_non_2xx_stops_sequence_but_call_stays_up():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.2,
            dtmf_reject_after=2, dtmf_reject_status=488))
        try:
            call = await answered_call(dialer)
            sequence = await dialer.submit_dtmf(call.call_no, "12345")
            await wait_for(lambda: sequence.state == "stopped")
            status = sequence.snapshot()
            assert status["stop_reason"] == "rejected"
            assert status["confirmed_count"] == 2
            assert status["confirmed_digits"] == "12"
            assert [e["state"] for e in status["entries"]] == [
                "confirmed", "confirmed", "rejected", "unsent", "unsent"]
            assert status["entries"][2]["last_status"] == 488
            # The rejection is a final answer: nothing more is sent afterwards.
            await asyncio.sleep(0.5)
            assert [e["signal"] for e in info_entries(phone, call.call_no)] == [
                "1", "2", "3"], "no INFO after the rejected key"
            # The call is still up; a new sequence can be sent and gets a new CSeq.
            assert call.state == "answered"
            assert call.active_dtmf() is None
            # The mock keeps rejecting, so make the next key acceptable again.
            phone.config.dtmf_reject_after = None
            second = await dialer.submit_dtmf(call.call_no, "7")
            await wait_for(lambda: second.state == "completed")
            assert second.snapshot()["confirmed_digits"] == "7"
            infos = info_entries(phone, call.call_no)
            last = infos[-1]
            assert int(last["cseq"].split()[0]) > int(infos[2]["cseq"].split()[0])
            dialer.hangup(call.call_no)
            await wait_for(lambda: call.state == "ended")
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_timeout_marks_digit_unknown_and_keeps_call():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.2, dtmf_drop_info=True),
            dtmf_t1=0.1, dtmf_t2=0.2, dtmf_timeout=0.5)
        try:
            call = await answered_call(dialer)
            sequence = await dialer.submit_dtmf(call.call_no, "12")
            await wait_for(lambda: sequence.state == "stopped", timeout=3)
            status = sequence.snapshot()
            assert status["stop_reason"] == "timeout"
            assert status["confirmed_count"] == 0
            assert status["entries"][0]["state"] == "unknown"
            assert status["entries"][0]["reason"] == "timeout"
            assert status["entries"][0]["attempts"] > 1
            assert status["entries"][1]["state"] == "unsent"

            # Timeout was a transaction-level failure, not a call failure.
            assert call.state == "answered"
            assert call.dtmf_retransmit_count > 0
            infos = info_entries(phone, call.call_no)
            assert len(infos) > 1
            cseqs = {int(e["cseq"].split()[0]) for e in infos}
            branches = {e["via_branch"] for e in infos}
            assert cseqs == {2}, "retransmissions keep the same CSeq"
            assert len(branches) == 1, "retransmissions keep the same branch"
            assert all(e["signal"] == "1" for e in infos), "only the timed-out key"
            # The dialog can still be ended normally.
            dialer.hangup(call.call_no)
            await wait_for(lambda: call.state == "ended")
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_hangup_mid_sequence_stops_info_retransmissions():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.2,
            dtmf_response_delay=0.5), dtmf_t1=0.5)
        try:
            call = await answered_call(dialer)
            sequence = await dialer.submit_dtmf(call.call_no, "12345")
            await wait_for(lambda: len(info_entries(phone, call.call_no)) == 1)
            dialer.hangup(call.call_no)          # must not wait for INFO
            assert call.state == "bye_pending"
            assert sequence.state == "stopped"
            assert sequence.stop_reason == "call_ended"
            await wait_for(lambda: call.state == "ended")
            await asyncio.sleep(1.0)             # > retransmit delay + response
            sent = methods(phone, call.call_no)
            assert sent.count("INFO") == 1, "no INFO after BYE/hangup"
            assert sent.index("BYE") > sent.index("INFO")
            bye = [e for e in phone.received_for(call.call_no)
                   if e["direction"] == "in" and e["method"] == "BYE"][0]
            # INFO took CSeq 2; the BYE is the next in-dialog CSeq.
            assert int(bye["cseq"].split()[0]) == 3, "BYE follows the INFO CSeq"
            assert sequence.snapshot()["entries"][1]["state"] == "cancelled"
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_peer_bye_stops_sequence():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.2,
            dtmf_response_delay=0.4), dtmf_t1=0.4)
        try:
            call = await answered_call(dialer)
            sequence = await dialer.submit_dtmf(call.call_no, "98765")
            await wait_for(lambda: len(info_entries(phone, call.call_no)) == 1)
            assert phone.bye_from_phone(call.call_id)
            await wait_for(lambda: call.state == "ended")
            assert sequence.state == "stopped"
            assert sequence.stop_reason == "call_ended"
            await asyncio.sleep(0.9)  # past response delay + retransmit interval
            assert len(info_entries(phone, call.call_no)) == 1
            assert dialer.current_call_no is None
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def test_only_one_sequence_and_only_on_answered_call():
    async def scenario():
        dialer, phone = await _setup(PhoneConfig(
            provisional_delay=0.05, final_delay=0.4,
            dtmf_response_delay=0.3), dtmf_t1=0.3)
        try:
            ringing = await dialer.dial("8010")
            with pytest.raises(DtmfUnavailable) as early:
                await dialer.submit_dtmf(ringing.call_no, "1")
            assert early.value.code == "call_not_answered"
            await wait_for(lambda: ringing.state == "answered")
            sequence = await dialer.submit_dtmf(ringing.call_no, "12")
            with pytest.raises(DtmfSequenceBusy) as busy:
                await dialer.submit_dtmf(ringing.call_no, "34")
            assert busy.value.sequence_no == sequence.sequence_no
            await wait_for(lambda: sequence.state == "completed")
            # After completion another string is accepted as a new sequence.
            nxt = await dialer.submit_dtmf(ringing.call_no, "34")
            assert nxt.sequence_no == 2
            await wait_for(lambda: nxt.state == "completed")
            dialer.hangup(ringing.call_no)
            await wait_for(lambda: ringing.state == "ended")
            with pytest.raises(DtmfUnavailable) as ended:
                await dialer.submit_dtmf(ringing.call_no, "5")
            assert ended.value.code == "call_not_active"
        finally:
            await _teardown(dialer, phone)
    run(scenario())


def _forge_info_200(call, *, call_id: str, cseq: int) -> bytes:
    """An unsolicited but in-dialog INFO 200 for an arbitrary CSeq."""
    response = sip.SipMessage(
        is_request=False, status_code=200, reason="OK",
    )
    response.add_header("Via", f"SIP/2.0/UDP console:5060;branch=forged")
    response.add_header("From", call.from_header)
    response.add_header("To", call.dialog_to_header())
    response.add_header("Call-ID", call_id)
    response.add_header("CSeq", f"{cseq} INFO")
    response.add_header("Content-Length", "0")
    return response.to_bytes()
