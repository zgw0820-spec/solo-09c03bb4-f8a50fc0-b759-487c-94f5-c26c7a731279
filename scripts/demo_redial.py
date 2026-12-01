#!/usr/bin/env python3
"""(Original) hang-up / redial demo against `docker compose up`.

Kept alongside demo.py (DTMF) as the pre-existing race-behaviour demo.

Flow:
 1. Configure the mock phone so a hung-up INVITE still gets a 200 that is
    retransmitted twice (the hard race the console must survive).
 2. Dial call 1, wait for provisional 180, hang up -> CANCEL.
 3. Dial call 2 while call 1 still has no final response.
 4. Let call 1 receive 200 + retransmissions -> ACK each, BYE exactly once.
 5. Show call 2 is untouched, query what the phone actually received.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

CONSOLE = "http://127.0.0.1:8000"
PHONE = "http://127.0.0.1:8080"


def _req(method: str, url: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        raise SystemExit(f"{method} {url} -> {exc.code}: {body}") from exc


def wait_state(call_no: int, state: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        call = _req("GET", f"{CONSOLE}/calls/{call_no}")
        if call["state"] == state:
            return call
        time.sleep(0.05)
    raise SystemExit(f"call {call_no} never reached {state!r}; "
                     f"last state {_req('GET', f'{CONSOLE}/calls/{call_no}')['state']!r}")


def wait_phone(call_no: int, predicate, timeout: float = 5.0) -> list[dict]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        signals = _req("GET", f"{CONSOLE}/calls/{call_no}/phone-signals")
        received = signals["phone_received"][0]["received"]
        if predicate(received):
            return received
        time.sleep(0.05)
    raise SystemExit("phone did not record the expected signals in time")


def inbound(received: list[dict]) -> list[str]:
    return [x["method"] for x in received if x["direction"] == "in"]


def main() -> int:
    global CONSOLE, PHONE
    parser = argparse.ArgumentParser()
    parser.add_argument("--console", default=CONSOLE)
    parser.add_argument("--phone", default=PHONE)
    args = parser.parse_args()
    CONSOLE, PHONE = args.console, args.phone

    _req("POST", f"{PHONE}/reset")
    _req("POST", f"{PHONE}/scenario", {
        "provisional_delay": 0.2,
        "final_delay": 0.4,
        "final_status": 200,
        "retransmit_200": 2,
        "retransmit_interval": 0.3,
        "answer_after_cancel": True,
        "final_after_cancel_delay": 0.5,
    })

    print("1) dial 1001")
    call1 = _req("POST", f"{CONSOLE}/calls", {"number": "1001"})
    print(f"   call_no={call1['call_no']} state={call1['state']}")
    call_no1 = call1["call_no"]

    wait_phone(call_no1, lambda r: any(x["status"] == 180 for x in r))
    print("2) 180 received -> hang up (CANCEL expected)")
    hung = _req("POST", f"{CONSOLE}/calls/{call_no1}/hangup")
    print(f"   state={hung['state']} cancel_sent={hung['cancel_sent']} "
          f"seat={_req('GET', f'{CONSOLE}/seat')['current_call_no']}")

    print("3) dial 1002 immediately, while call 1 has no final response")
    call2 = _req("POST", f"{CONSOLE}/calls", {"number": "1002"})
    call_no2 = call2["call_no"]
    print(f"   call_no={call_no2} state={call2['state']}")

    print("4) wait for the old INVITE's 200 (+2 retransmissions)")
    received = wait_phone(
        call_no1,
        lambda r: inbound(r).count("ACK") >= 3 and "BYE" in inbound(r))
    print("   phone received:", inbound(received))
    call1 = wait_state(call_no1, "ended")
    print(f"   call1: ack_count={call1['ack_count']} bye_count={call1['bye_count']}")
    if call1["bye_count"] != 1:
        raise SystemExit("FAIL: expected exactly one BYE")
    if call1["ack_count"] < 3:
        raise SystemExit("FAIL: expected ACK for each 200/retransmission")

    print("5) confirm call 2 is untouched by call 1's late responses")
    seat = _req("GET", f"{CONSOLE}/seat")
    if seat["current_call_no"] != call_no2:
        raise SystemExit(f"FAIL: seat moved to {seat['current_call_no']}")
    call2 = wait_state(call_no2, "answered")
    print(f"   call2: state={call2['state']} call_id matches dial "
          f"{call2['call_id'] == _req('GET', f'{CONSOLE}/calls/{call_no2}')['call_id']}")

    print("6) hang up call 2 -> BYE")
    _req("POST", f"{CONSOLE}/calls/{call_no2}/hangup")
    wait_state(call_no2, "ended")
    received2 = _req("GET", f"{CONSOLE}/calls/{call_no2}/phone-signals")
    print("   phone received for call 2:",
          inbound(received2["phone_received"][0]["received"]))

    print("\nOK: hangup+CANCEL, immediate redial, ACK per 200, one BYE per dialog,")
    print("    old responses never touched the current call.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
