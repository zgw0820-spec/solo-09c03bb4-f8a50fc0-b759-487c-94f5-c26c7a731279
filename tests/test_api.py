"""HTTP-level tests: both FastAPI apps served over real TCP/UDP."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import httpx
import pytest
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


def run(coro):
    return asyncio.run(coro)


def test_http_contract_redial_after_hangup():
    async def scenario():
        servers = []
        for app, port in ((phone_app.app, BASE + 3), (console_app.app, BASE + 4)):
            config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
            server = uvicorn.Server(config)
            servers.append(asyncio.create_task(server.serve()))
        try:
            console = httpx.AsyncClient(base_url=f"http://127.0.0.1:{BASE + 4}")
            phone = httpx.AsyncClient(base_url=f"http://127.0.0.1:{BASE + 3}")
            await wait_until(lambda: phone_app.phone.port == BASE + 2)
            await wait_until(lambda: console_app.app.state.dialer.transport is not None)

            first = (await console.post("/calls", json={"number": "7001"})).json()
            assert first["state"] == "dialing"
            assert first["call_no"] == 1

            hung = (await console.post("/calls/1/hangup")).json()
            assert hung["hung_up"] is True
            assert hung["cancel_sent"] is True

            second = (await console.post("/calls", json={"number": "7002"}))
            assert second.status_code == 201
            assert second.json()["call_no"] == 2

            # Cancel confirmation arrives, then INVITE 487 -> first ends.
            async def first_done():
                return (await console.get("/calls/1")).json()["state"] == "ended"
            await wait_until_async(first_done)

            # Second call keeps ringing/answers and is unaffected.
            async def second_answered():
                return (await console.get("/calls/2")).json()["state"] in (
                    "answered", "bye_pending", "ended")
            await wait_until_async(second_answered)

            signals = (await console.get("/calls/1/phone-signals")).json()
            received = signals["phone_received"][0]["received"]
            inbound = [x["method"] for x in received if x["direction"] == "in"]
            assert inbound == ["INVITE", "CANCEL", "ACK"]

            status, payload = (await console.get("/seat")).status_code, \
                (await console.get("/seat")).json()
            assert status == 200
            assert payload["current_call_no"] == 2

            missing = await console.get("/calls/999")
            assert missing.status_code == 404
            busy = await console.post("/calls", json={"number": "7003"})
            assert busy.status_code == 409

            await console.post("/calls/2/hangup")
            async def second_done():
                return (await console.get("/calls/2")).json()["state"] == "ended"
            await wait_until_async(second_done)
        finally:
            for server in servers:
                server.cancel()
            await asyncio.gather(*servers, return_exceptions=True)
    run(scenario())


def wait_until_async(factory, timeout=4.0):
    async def inner():
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if await factory():
                return
            await asyncio.sleep(0.05)
        raise AssertionError("async condition not reached")
    return inner()
