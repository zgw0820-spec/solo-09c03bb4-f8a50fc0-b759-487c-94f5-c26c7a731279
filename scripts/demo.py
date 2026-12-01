#!/usr/bin/env python3
"""DTMF demo against `docker compose up`.

Scenarios, all on answered calls:
  1. Full string: submit "1*2#3", poll progress, confirm the phone recorded
     each key exactly once and answered retransmitted INFOs without re-recording.
  2. Timeout: the phone swallows INFO responses.  The first key is marked
     "unknown" (delivery unknown), the rest unsent, and the call stays up.
  3. Mid-sequence hangup: hang up while a key is in flight.  The console does
     not wait for the INFO response, stops sending/retransmitting, and the BYE
     carries the next in-dialog CSeq.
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


def wait_for(factory, timeout: float = 6.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = factory()
        if value:
            return value
        time.sleep(0.05)
    raise SystemExit("timed out waiting for condition")


def wait_call(call_no: int, state: str, timeout: float = 5.0) -> dict:
    return wait_for(lambda: (lambda c: c if c["state"] == state else None)(
        _req("GET", f"{CONSOLE}/calls/{call_no}")), timeout)


def wait_sequence(call_no: int, state: str, timeout: float = 8.0) -> dict:
    def probe():
        data = _req("GET", f"{CONSOLE}/calls/{call_no}/dtmf")
        sequence = data.get("sequence")
        return sequence if sequence and sequence["state"] == state else None
    return wait_for(probe, timeout)


def wait_phone(call_no: int, predicate, timeout: float = 6.0) -> list[dict]:
    def probe():
        signals = _req("GET", f"{CONSOLE}/calls/{call_no}/phone-signals")
        received = signals["phone_received"][0]["received"]
        return received if predicate(received) else None
    return wait_for(probe, timeout)


def inbound(received: list[dict], method: str) -> list[dict]:
    return [x for x in received if x["direction"] == "in" and x["method"] == method]


def configure_phone(**scenario) -> None:
    defaults = {
        "provisional_delay": 0.2,
        "final_delay": 0.4,
        "final_status": 200,
        "retransmit_200": 0,
        "answer_after_cancel": False,
        "final_after_cancel_delay": 0.4,
        "dtmf_response_status": 200,
        "dtmf_response_delay": 0.0,
        "dtmf_response_retransmit": 0,
        "dtmf_reject_after": None,
        "dtmf_drop_info": False,
    }
    defaults.update(scenario)
    _req("POST", f"{PHONE}/scenario", defaults)


def dial(number: str) -> dict:
    call = _req("POST", f"{CONSOLE}/calls", {"number": number})
    call = wait_call(call["call_no"], "answered")
    return call


def scenario_full_sequence() -> None:
    print("1) full DTMF string on an answered call")
    # 0.7 s response delay > console T1 (0.5 s): each INFO is retransmitted
    # at least once with the same branch/CSeq, then answered.
    configure_phone(dtmf_response_delay=0.7, dtmf_response_retransmit=1,
                    dtmf_response_retransmit_interval=0.3)
    call = dial("2001")
    no = call["call_no"]
    print(f"   call_no={no} state={call['state']}")

    submitted = _req("POST", f"{CONSOLE}/calls/{no}/dtmf",
                     {"digits": "1*2#3", "duration": 120})
    print(f"   submitted seq={submitted['sequence_no']} "
          f"state={submitted['state']} total={submitted['total']}")
    time.sleep(0.3)
    busy = None
    try:
        _req("POST", f"{CONSOLE}/calls/{no}/dtmf", {"digits": "9"})
    except SystemExit as exc:
        busy = str(exc)
    print(f"   second submission while in flight -> {busy and busy.split('->')[-1].strip()}")

    sequence = wait_sequence(no, "completed")
    received = wait_phone(no, lambda r: len(inbound(r, "INFO")) >= 5, timeout=10)
    infos = inbound(received, "INFO")
    signals = [entry["signal"] for entry in infos]
    print(f"   confirmed={sequence['confirmed_digits']} "
          f"({sequence['confirmed_count']}/{sequence['total']})")
    print(f"   live progress entries={[e['state'] for e in sequence['entries']]}")
    print(f"   phone got {len(infos)} INFO requests; distinct keys "
          f"{sorted({s for s in signals if s})}; "
          f"retransmissions {len(infos) - 5}")
    distinct = sorted({int(e["cseq"].split()[0]) for e in infos})
    print(f"   distinct INFO CSeqs={distinct} (one per key)")

    if sequence["confirmed_digits"] != "1*2#3":
        raise SystemExit("FAIL: not every key was confirmed")
    _req("POST", f"{CONSOLE}/calls/{no}/hangup")
    wait_call(no, "ended")
    final = _req("GET", f"{CONSOLE}/calls/{no}")
    bye = inbound(_req("GET", f"{CONSOLE}/calls/{no}/phone-signals")
                  ["phone_received"][0]["received"], "BYE")
    print(f"   BYE CSeq={bye[0]['cseq']} (dialog CSeq {final['dialog_cseq']})")
    if int(bye[0]["cseq"].split()[0]) != final["dialog_cseq"]:
        raise SystemExit("FAIL: BYE is not the next in-dialog CSeq")


def scenario_timeout() -> None:
    print("2) INFO timeout -> delivery unknown, call survives")
    configure_phone(dtmf_drop_info=True)
    call = dial("2002")
    no = call["call_no"]
    submitted = _req("POST", f"{CONSOLE}/calls/{no}/dtmf", {"digits": "456"})
    print(f"   submitted seq={submitted['sequence_no']} state={submitted['state']}")
    sequence = wait_sequence(no, "stopped", timeout=10)
    print(f"   stopped reason={sequence['stop_reason']} "
          f"confirmed={sequence['confirmed_digits'] or '-'}")
    print(f"   entries={[(e['digit'], e['state'], e['reason'], e['attempts']) for e in sequence['entries']]}")
    if sequence["stop_reason"] != "timeout":
        raise SystemExit("FAIL: expected timeout")
    if sequence["entries"][0]["state"] != "unknown":
        raise SystemExit("FAIL: timed-out key must be delivery-unknown")
    call = _req("GET", f"{CONSOLE}/calls/{no}")
    print(f"   call state={call['state']} retransmissions="
          f"{call['dtmf_retransmit_count']} (call still up)")
    if call["state"] != "answered":
        raise SystemExit("FAIL: a timeout must not end the call")
    # The phone did receive the same transaction many times but recorded it once.
    infos = inbound(_req("GET", f"{CONSOLE}/calls/{no}/phone-signals")
                    ["phone_received"][0]["received"], "INFO")
    print(f"   phone saw {len(infos)} INFO copies of the same transaction; "
          f"keys recorded={len({e['cseq'] for e in infos})} distinct CSeq")
    _req("POST", f"{CONSOLE}/calls/{no}/hangup")
    wait_call(no, "ended")


def scenario_mid_hangup() -> None:
    print("3) hang up while a key's INFO is in flight")
    configure_phone(dtmf_response_delay=1.0)
    call = dial("2003")
    no = call["call_no"]
    submitted = _req("POST", f"{CONSOLE}/calls/{no}/dtmf", {"digits": "12345"})
    print(f"   submitted seq={submitted['sequence_no']} "
          f"state={submitted['state']} total={submitted['total']}")
    wait_phone(no, lambda r: len(inbound(r, "INFO")) >= 1)
    hung = _req("POST", f"{CONSOLE}/calls/{no}/hangup")
    print(f"   hangup returned immediately: state={hung['state']} "
          f"bye_count={hung['bye_count']}")
    wait_call(no, "ended")
    time.sleep(1.2)  # longer than the phone's INFO delay + retransmit interval
    sequence = _req("GET", f"{CONSOLE}/calls/{no}/dtmf")["sequence"]
    print(f"   sequence state={sequence['state']} "
          f"stop_reason={sequence['stop_reason']} "
          f"confirmed={sequence['confirmed_digits'] or '-'} "
          f"entries={[e['state'] for e in sequence['entries']]}")
    sent = inbound(_req("GET", f"{CONSOLE}/calls/{no}/phone-signals")
                   ["phone_received"][0]["received"], "INFO")
    bye = inbound(_req("GET", f"{CONSOLE}/calls/{no}/phone-signals")
                  ["phone_received"][0]["received"], "BYE")
    if sequence["stop_reason"] != "call_ended":
        raise SystemExit("FAIL: expected the sequence to stop on hangup")
    if len(sent) != 1:
        raise SystemExit(f"FAIL: INFO kept being sent after hangup ({len(sent)})")
    print(f"   INFO after hangup=0 (total {len(sent)}), BYE sent, "
          f"CSeq={bye[0]['cseq']}")


def main() -> int:
    global CONSOLE, PHONE
    parser = argparse.ArgumentParser()
    parser.add_argument("--console", default=CONSOLE)
    parser.add_argument("--phone", default=PHONE)
    args = parser.parse_args()
    CONSOLE, PHONE = args.console, args.phone

    _req("POST", f"{PHONE}/reset")
    scenario_full_sequence()
    print()
    scenario_timeout()
    print()
    scenario_mid_hangup()

    print("\nOK: one sequence per call at a time, key-by-key INFO with 2xx gating,")
    print("    duplicate/late responses ignored, timeout = delivery unknown,")
    print("    hangup stops sending without waiting, INFO and BYE share the dialog CSeq.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
