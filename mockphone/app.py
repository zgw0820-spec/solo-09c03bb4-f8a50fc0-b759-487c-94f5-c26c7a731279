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
    dtmf_response_status: int | None = None
    dtmf_response_delay: float | None = None
    dtmf_response_retransmit: int | None = None
    dtmf_response_retransmit_interval: float | None = None
    dtmf_reject_after: int | None = None
    dtmf_reject_status: int | None = None
    dtmf_drop_info: bool | None = None


# Fields that can be set explicitly to null to switch a limit off.
NULLABLE_SCENARIO_FIELDS = {"dtmf_reject_after"}


class PeerByeRequest(BaseModel):
    call_no: int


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
        dtmf_response_status=int(os.environ.get("PHONE_DTMF_STATUS", "200")),
        dtmf_response_delay=float(os.environ.get("PHONE_DTMF_DELAY", "0.0")),
        dtmf_response_retransmit=int(
            os.environ.get("PHONE_DTMF_RETRANSMIT", "0")),
        dtmf_response_retransmit_interval=float(
            os.environ.get("PHONE_DTMF_RETRANSMIT_INTERVAL", "0.2")),
        dtmf_reject_after=(int(os.environ["PHONE_DTMF_REJECT_AFTER"])
                           if os.environ.get("PHONE_DTMF_REJECT_AFTER") else None),
        dtmf_reject_status=int(os.environ.get("PHONE_DTMF_REJECT_STATUS", "488")),
        dtmf_drop_info=os.environ.get("PHONE_DTMF_DROP", "0") == "1",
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
    supplied = request.model_dump(exclude_unset=True)
    updates = {k: v for k, v in supplied.items()
               if v is not None or k in NULLABLE_SCENARIO_FIELDS}
    for key, value in updates.items():
        setattr(phone.config, key, value)
    return {"config": phone.config.__dict__}


@app.post("/reset")
async def reset():
    phone.reset()
    return {"status": "reset"}


@app.post("/peer-bye")
async def peer_bye(request: PeerByeRequest):
    """Make the mock phone hang up the dialog itself (far-end BYE)."""
    for call_id, call in phone.calls.items():
        if call.call_no == request.call_no:
            if not phone.bye_from_phone(call_id):
                raise HTTPException(status_code=409,
                                    detail={"error": "cannot_send_bye"})
            return {"status": "bye_sent", "call_no": request.call_no}
    raise HTTPException(status_code=404, detail={"error": "unknown_call"})
