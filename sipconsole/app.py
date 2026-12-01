"""FastAPI single-seat dial console."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .dialer import (
    CallAlreadyEnded,
    Dialer,
    DialerConfig,
    DtmfInvalidDigits,
    DtmfSequenceBusy,
    DtmfUnavailable,
    SeatBusy,
    UnknownCall,
)


def config_from_env() -> DialerConfig:
    return DialerConfig(
        sip_bind_host=os.environ.get("SIP_BIND_HOST", "0.0.0.0"),
        sip_bind_port=int(os.environ.get("SIP_BIND_PORT", "5060")),
        advertise_host=os.environ.get("SIP_ADVERTISE_HOST", "127.0.0.1"),
        advertise_port=int(os.environ["SIP_ADVERTISE_PORT"])
        if os.environ.get("SIP_ADVERTISE_PORT") else None,
        phone_host=os.environ.get("PHONE_SIP_HOST", "phone"),
        phone_port=int(os.environ.get("PHONE_SIP_PORT", "5060")),
        phone_http_url=os.environ.get("PHONE_HTTP_URL", "http://phone:8080"),
        dtmf_t1=float(os.environ.get("DTMF_T1", "0.5")),
        dtmf_t2=float(os.environ.get("DTMF_T2", "4.0")),
        dtmf_timeout=float(os.environ.get("DTMF_TIMEOUT", "32.0")),
    )


class DialRequest(BaseModel):
    number: str = Field(min_length=1, max_length=64, pattern=r"^[0-9*#+;,]+$")


class DtmfRequest(BaseModel):
    # One string of keys per call: 0-9, * and #.
    digits: str = Field(min_length=1, max_length=64, pattern=r"^[0-9*#]+$")
    duration: int = Field(default=100, ge=1, le=6000)


def _snapshot(call) -> dict:
    return call.snapshot()


def create_app(dialer: Dialer | None = None) -> FastAPI:
    dialer = dialer or Dialer(config_from_env())
    http_client = httpx.AsyncClient(timeout=5.0)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await dialer.start()
        try:
            yield
        finally:
            await dialer.stop()
            await http_client.aclose()

    app = FastAPI(title="Single-seat SIP dial console", lifespan=lifespan)
    app.state.dialer = dialer

    @app.get("/health")
    async def health():
        return {"status": "ok", "phone_http": dialer.config.phone_http_url}

    @app.get("/seat")
    async def seat():
        current = dialer.current_call()
        return {
            "current_call_no": dialer.current_call_no,
            "current": _snapshot(current) if current else None,
            "calls": [_snapshot(c) for c in dialer.calls.values()],
        }

    @app.post("/calls", status_code=201)
    async def dial(request: DialRequest):
        try:
            call = await dialer.dial(request.number)
        except SeatBusy as exc:
            raise HTTPException(
                status_code=409,
                detail={"error": "seat_busy", "current_call_no": exc.call_no},
            )
        return _snapshot(call)

    @app.post("/calls/{call_no}/hangup")
    async def hangup(call_no: int):
        try:
            call = dialer.hangup(call_no)
        except UnknownCall:
            raise HTTPException(status_code=404,
                                detail={"error": "unknown_call"})
        except CallAlreadyEnded:
            raise HTTPException(status_code=409,
                                detail={"error": "call_already_ended"})
        return _snapshot(call)

    @app.get("/calls")
    async def list_calls():
        return {"current_call_no": dialer.current_call_no,
                "calls": [_snapshot(c) for c in dialer.calls.values()]}

    @app.post("/calls/{call_no}/dtmf", status_code=202)
    async def submit_dtmf(call_no: int, request: DtmfRequest):
        """Submit one whole key string; returns the sequence number immediately."""
        try:
            sequence = await dialer.submit_dtmf(
                call_no, request.digits, request.duration)
        except UnknownCall:
            raise HTTPException(status_code=404,
                                detail={"error": "unknown_call"})
        except DtmfUnavailable as exc:
            raise HTTPException(status_code=409,
                                detail={"error": exc.code,
                                        "message": exc.message})
        except DtmfSequenceBusy as exc:
            raise HTTPException(
                status_code=409,
                detail={"error": "dtmf_sequence_in_progress",
                        "sequence_no": exc.sequence_no})
        except DtmfInvalidDigits:
            raise HTTPException(status_code=422,
                                detail={"error": "empty_dtmf_sequence"})
        return {"call_no": call_no, **sequence.snapshot()}

    @app.get("/calls/{call_no}/dtmf")
    async def get_dtmf(call_no: int):
        """Progress of the active sequence, or the latest one if none is active."""
        try:
            call, sequence = dialer.dtmf_status(call_no)
        except UnknownCall:
            raise HTTPException(status_code=404,
                                detail={"error": "unknown_call"})
        if sequence is None:
            return {"call_no": call_no, "sequence": None,
                    "state": call.state}
        return {"call_no": call_no, "state": call.state,
                "sequence": sequence.snapshot()}

    @app.get("/calls/{call_no}/dtmf/sequences")
    async def list_dtmf(call_no: int):
        call = dialer.get_call(call_no)
        if call is None:
            raise HTTPException(status_code=404,
                                detail={"error": "unknown_call"})
        active = call.active_dtmf()
        return {"call_no": call_no, "state": call.state,
                "active_sequence_no": active.sequence_no if active else None,
                "sequences": [sequence.snapshot() for sequence
                              in call.dtmf_sequences.values()]}

    @app.get("/calls/{call_no}")
    async def get_call(call_no: int):
        call = dialer.get_call(call_no)
        if call is None:
            raise HTTPException(status_code=404,
                                detail={"error": "unknown_call"})
        return _snapshot(call)

    @app.get("/calls/{call_no}/phone-signals")
    async def phone_signals(call_no: int):
        """What the mock phone actually received for this call (its log)."""
        if dialer.get_call(call_no) is None:
            raise HTTPException(status_code=404,
                                detail={"error": "unknown_call"})
        url = dialer.config.phone_http_url.rstrip("/") + "/received"
        try:
            response = await http_client.get(url, params={"call_no": call_no})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502,
                detail={"error": "phone_unreachable", "message": str(exc)},
            )
        return {"call_no": call_no,
                "phone_received": response.json()["received"]}

    return app


app = create_app()

