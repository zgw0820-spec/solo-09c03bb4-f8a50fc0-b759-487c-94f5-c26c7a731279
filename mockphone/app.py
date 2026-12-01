"""HTTP wrapper for the mock phone: configuration for the demo + received log."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .phone import MockPhone, PhoneConfig


class ScenarioRequest(BaseModel):
    provisional_delay: float | None = None
    final_delay: float | None = None
    final_status: int | None = None
    retransmit_200: int | None = None
    retransmit_interval: float | None = None
    answer_after_cancel: bool | None = None
    final_after_cancel_delay: float | None = None
    cancel_response_status: int | None = None
    bye_response_status: int | None = None


def config_from_env() -> PhoneConfig:
    return PhoneConfig(
        provisional_delay=float(os.environ.get("PHONE_PROVISIONAL_DELAY", "0.2")),
        final_delay=float(os.environ.get("PHONE_FINAL_DELAY", "1.0")),
        final_status=int(os.environ.get("PHONE_FINAL_STATUS", "200")),
        retransmit_200=int(os.environ.get("PHONE_RETRANSMIT_200", "0")),
        retransmit_interval=float(os.environ.get("PHONE_RETRANSMIT_INTERVAL", "0.3")),
        answer_after_cancel=os.environ.get("PHONE_ANSWER_AFTER_CANCEL", "0") == "1",
        # Delay before the 487/final response that terminates a CANCELed INVITE.
        final_after_cancel_delay=float(
            os.environ.get("PHONE_CANCEL_FINAL_DELAY", "0.4")),
        cancel_response_status=int(os.environ.get("PHONE_CANCEL_STATUS", "200")),
        bye_response_status=int(os.environ.get("PHONE_BYE_STATUS", "200")),
    )


phone = MockPhone(config_from_env(),
                  host=os.environ.get("PHONE_SIP_HOST", "0.0.0.0"),
                  port=int(os.environ.get("PHONE_SIP_PORT", "5060")),
                  contact_host=os.environ.get("PHONE_CONTACT_HOST", "127.0.0.1"))

# The HTTP server and SIP socket share one loop; /scenario mutates phone.config
# between calls, /reset gives each test a clean slate.

app = FastAPI(title="Mock SIP phone")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await phone.start()
    try:
        yield
    finally:
        await phone.stop()


app.router.lifespan_context = lifespan


@app.get("/health")
async def health():
    return {"status": "ok", "sip_port": phone.port, "config": phone.config.__dict__}


@app.get("/received")
async def received(call_no: int | None = None):
    if call_no is None:
        data = phone.snapshot()
    else:
        data = [{"call_no": call_no, "received": phone.received_for(call_no)}]
    return {"received": data}


@app.post("/scenario")
async def scenario(request: ScenarioRequest):
    updates = {k: v for k, v in request.model_dump().items() if v is not None}
    for key, value in updates.items():
        setattr(phone.config, key, value)
    return {"config": phone.config.__dict__}


@app.post("/reset")
async def reset():
    phone.reset()
    return {"status": "reset"}
