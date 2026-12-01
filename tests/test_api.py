"""HTTP-level tests: both FastAPI apps served over real TCP/UDP."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import httpx
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BASE = 5800
os.environ.update({
    "SIP_BIND_HOST": "127.0.0.1",
    "SIP_BIND_PORT": "5801",
    "SIP_ADVERTISE_HOST": "127.0.0.1",
    "PHONE_SIP_HOST": "127.0.0.1",
    "PHONE_SIP_PORT": "5802",
    "PHONE_HTTP_URL": "http://127.0.0.1:5803",
    "PHONE_PROVISIONAL_DELAY": "0.05",
    "PHONE_FINAL_DELAY": "0.3",
    "PHONE_RETRANSMIT_200": "2",
    "PHONE_RETRANSMIT_INTERVAL": "0.2",
    # Keep the INFO transaction timeout short for tests.
    "DTMF_T1": "0.25",
    "DTMF_T2": "1.0",
    "DTMF_TIMEOUT": "4.0",
})

import mockphone.app as phone_app  # noqa: E402
import sipconsole.app as console_app  # noqa: E402


async def wait_until(predicate, timeout=3.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not reached")


async def wait_until_async(factory, timeout=4.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await factory():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("async condition not reached")


def run(coro):
    return asyncio.run(coro)


async def _serve(*apps):
    servers = []
    for app, port in apps:
        config = uvicorn.Config(app, host="127.0.0.1", port=port,
                                log_level="warning")
        server = uvicorn.Server(config)
        servers.append(asyncio.create_task(server.serve()))
    return servers


async def _stop(servers):
    for server in servers:
        server.cancel()
    await asyncio.gather(*servers, return_exceptions=True)


async def _start_console_and_phone():
    """The two apps are module singletons: serve them exactly once per test."""
    servers = await _serve((phone_app.app, BASE + 3),
                           (console_app.app, BASE + 4))
    await wait_until(lambda: phone_app.phone.port == BASE + 2)
    await wait_until(lambda: console_app.app.state.dialer.transport is not None)
    return servers


def test_http_contract_and_dtmf():
    run(_scenario_http())


async def _scenario_http():
    servers = await _start_console_and_phone()
    try:
        console = httpx.AsyncClient(base_url=f"http://127.0.0.1:{BASE + 4}")
        await _redial_scenario(console)
        await _dtmf_scenario(console)
    finally:
        await _stop(servers)


async def _redial_scenario(console):
    first = (await console.post("/calls", json={"number": "7001"})).json()
    assert first["state"] == "dialing"
    n1 = first["call_no"]

    hung = (await console.post(f"/calls/{n1}/hangup")).json()
    assert hung["hung_up"] is True
    assert hung["cancel_sent"] is True

    second = (await console.post("/calls", json={"number": "7002"}))
    assert second.status_code == 201
    n2 = second.json()["call_no"]
    assert n2 == n1 + 1

    # Cancel confirmation arrives, then INVITE 487 -> first ends.
    async def first_done():
        return (await console.get(f"/calls/{n1}")).json()["state"] == "ended"
    await wait_until_async(first_done)

    # Second call keeps ringing/answers and is unaffected.
    async def second_answered():
        return (await console.get(f"/calls/{n2}")).json()["state"] in (
            "answered", "bye_pending", "ended")
    await wait_until_async(second_answered)

    signals = (await console.get(f"/calls/{n1}/phone-signals")).json()
    received = signals["phone_received"][0]["received"]
    inbound = [x["method"] for x in received if x["direction"] == "in"]
    assert inbound == ["INVITE", "CANCEL", "ACK"]

    status, payload = (await console.get("/seat")).status_code, \
        (await console.get("/seat")).json()
    assert status == 200
    assert payload["current_call_no"] == n2

    missing = await console.get("/calls/999")
    assert missing.status_code == 404
    busy = await console.post("/calls", json={"number": "7003"})
    assert busy.status_code == 409

    await console.post(f"/calls/{n2}/hangup")

    async def second_done():
        return (await console.get(f"/calls/{n2}")).json()["state"] == "ended"
    await wait_until_async(second_done)


async def _dtmf_scenario(console):
    phone_app.phone.config.dtmf_response_delay = 0.3  # > T1 -> retransmissions
    phone_app.phone.config.dtmf_response_retransmit = 1
    phone_app.phone.config.dtmf_reject_after = None

    # Not answered yet: DTMF is refused.
    first = (await console.post("/calls", json={"number": "7101"})).json()
    dtmf_early = await console.post(
        f"/calls/{first['call_no']}/dtmf", json={"digits": "123"})
    assert dtmf_early.status_code == 409
    assert dtmf_early.json()["detail"]["error"] == "call_not_answered"

    async def answered():
        return (await console.get(f"/calls/{first['call_no']}")).json()[
            "state"] == "answered"
    await wait_until_async(answered)

    submitted = await console.post(
        f"/calls/{first['call_no']}/dtmf",
        json={"digits": "12*3#", "duration": 120})
    assert submitted.status_code == 202
    body = submitted.json()
    assert body["sequence_no"] == 1
    assert body["state"] in ("sending", "completed")
    assert body["confirmed_count"] == 0
    assert body["total"] == 5

    # A second string on the same call while one is in flight -> 409.
    busy = await console.post(
        f"/calls/{first['call_no']}/dtmf", json={"digits": "9"})
    assert busy.status_code == 409
    assert busy.json()["detail"]["error"] == "dtmf_sequence_in_progress"
    assert busy.json()["detail"]["sequence_no"] == 1

    invalid = await console.post(
        f"/calls/{first['call_no']}/dtmf", json={"digits": "abc"})
    assert invalid.status_code == 422

    async def completed():
        data = (await console.get(
            f"/calls/{first['call_no']}/dtmf")).json()
        return data["sequence"]["state"] == "completed"
    await wait_until_async(completed)

    progress = (await console.get(
        f"/calls/{first['call_no']}/dtmf")).json()
    sequence = progress["sequence"]
    assert sequence["confirmed_digits"] == "12*3#"
    assert sequence["confirmed_count"] == 5
    assert [e["state"] for e in sequence["entries"]] == ["confirmed"] * 5
    assert progress["state"] == "answered"

    signals = (await console.get(
        f"/calls/{first['call_no']}/phone-signals")).json()
    received = signals["phone_received"][0]["received"]
    infos = [x for x in received
             if x["direction"] == "in" and x["method"] == "INFO"]
    assert {x["signal"] for x in infos} == set("12*3#")
    assert len(infos) > 5  # extra response copies, not extra keys
    phone_call = next(c for c in phone_app.phone.calls.values()
                      if c.call_no == first["call_no"])
    assert phone_call.snapshot()["keys"] == "12*3#"
    assert phone_call.info_calls == 5, "one transaction per key"

    listed = (await console.get(
        f"/calls/{first['call_no']}/dtmf/sequences")).json()
    assert listed["active_sequence_no"] is None
    assert len(listed["sequences"]) == 1

    # Hang up after the sequence: BYE takes the next CSeq after the INFOs.
    await console.post(f"/calls/{first['call_no']}/hangup")

    async def ended():
        return (await console.get(f"/calls/{first['call_no']}")).json()[
            "state"] == "ended"
    await wait_until_async(ended)
    data = (await console.get(f"/calls/{first['call_no']}")).json()
    assert data["dialog_cseq"] == 7  # 1 INVITE + 5 INFO + 1 BYE

    second = (await console.post("/calls", json={"number": "7102"})).json()

    async def second_answered():
        return (await console.get(f"/calls/{second['call_no']}")).json()[
            "state"] == "answered"
    await wait_until_async(second_answered)
    again = await console.post(
        f"/calls/{second['call_no']}/dtmf", json={"digits": "5"})
    assert again.status_code == 202
    assert again.json()["sequence_no"] == 1
    await console.post(f"/calls/{second['call_no']}/hangup")

    missing = await console.get("/calls/999/dtmf")
    assert missing.status_code == 404
