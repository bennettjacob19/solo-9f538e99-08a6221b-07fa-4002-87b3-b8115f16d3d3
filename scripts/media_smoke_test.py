"""Sample media-acceptance run against a live service (default :8000).

It runs the two headline samples from the acceptance brief:

1. ``mux-same-ssrc`` - two calls whose *caller-side* phones pick the same
   SSRC.  A budget of 3 forces one side onto dedicated per-call ports so the
   shared callee socket can still demultiplex by (source port, SSRC).
2. ``separate-budget-short`` - one separate-mode call asked to fit in three
   media ports.  The smallest compliant layout needs four (RTP+RTCP on each
   side), so the service must refuse with 422 and send no media at all.

Set ``DRILL_BASE_URL`` to point at another host/port.  The full JSON report is
printed so the negotiated addresses, bidirectional receive records, RTCP
references and port peak can be checked by hand.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

BASE = os.environ.get("DRILL_BASE_URL", "http://127.0.0.1:8000")


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        return exc.code, json.load(exc)


MUX_SAMPLE = {
    "calls": [
        {
            "call_id": "call-1",
            "caller": {"extension": "A1", "port_mode": "mux", "ssrc": 111111},
            "callee": {"extension": "B1", "port_mode": "mux", "ssrc": 222222},
        },
        {
            "call_id": "call-2",
            # Same caller-side SSRC as call-1: demux must come from the port.
            "caller": {"extension": "A2", "port_mode": "mux", "ssrc": 111111},
            "callee": {"extension": "B2", "port_mode": "mux", "ssrc": 333333},
        },
    ],
    "media_port_budget": 3,
    "rtp_packets": 5,
}

SEPARATE_REJECT_SAMPLE = {
    "calls": [
        {
            "call_id": "call-9",
            "caller": {"extension": "C1", "port_mode": "separate", "ssrc": 444},
            "callee": {"extension": "D1", "port_mode": "separate", "ssrc": 555},
        }
    ],
    "media_port_budget": 3,
    "rtp_packets": 3,
}

SEPARATE_OK_SAMPLE = {
    "calls": [
        {
            "call_id": "call-9",
            "caller": {"extension": "C1", "port_mode": "separate", "ssrc": 444},
            "callee": {"extension": "D1", "port_mode": "separate", "ssrc": 555},
        }
    ],
    "media_port_budget": 4,
    "rtp_packets": 3,
}


def summarize(tag: str, status: int, body: dict) -> None:
    print(f"\n=== {tag}: HTTP {status} ===")
    if status not in (200, 201):
        print("refusal detail:", json.dumps(body.get("detail", body),
                                            ensure_ascii=False, indent=2))
        return
    if status == 200 and body.get("feasible") is False:
        print("planning refusal:", json.dumps(body, ensure_ascii=False, indent=2))
        return
    if status == 200:
        print("plan-only: feasible =", body.get("feasible"),
              "distinct_media_ports =", body.get("distinct_media_ports"))
        return
    print("status            :", body["status"])
    print("budget / peak     :", body["budget_ports"], "/",
          body["media_port_peak"])
    for call in body["calls"]:
        neg = call["negotiated"]
        print(f"  {call['call_id']} rtcp_mux={call['rtcp_mux']}")
        print("    caller recv    :", neg["caller"]["rtp_receive"],
              "rtcp", neg["caller"]["rtcp_receive"])
        print("    callee recv    :", neg["callee"]["rtp_receive"],
              "rtcp", neg["callee"]["rtcp_receive"])
        for ssrc, stats in call["rtp_received_by_ssrc"].items():
            print(f"    RTP SSRC {ssrc}: recv={stats['received']} "
                  f"lost={stats['packets_lost']} max_seq={stats['highest_sequence']}")
        for rr in call["rtcp_reports"]:
            print(f"    RR by {rr['extension']}: references SSRC "
                  f"{rr['referenced_ssrc']} (this-call-only="
                  f"{rr['references_this_call_only']}, lost={rr['packets_lost']})")


def main() -> None:
    summarize("plan-only (mux sample)", *call("POST", "/api/media/plan", MUX_SAMPLE))
    summarize("mux same-SSRC, budget 3", *call("POST", "/api/media/batches", MUX_SAMPLE))
    summarize("separate call, budget 3 (must refuse)",
              *call("POST", "/api/media/batches", SEPARATE_REJECT_SAMPLE))
    summarize("separate call, budget 4 (must pass)",
              *call("POST", "/api/media/batches", SEPARATE_OK_SAMPLE))


if __name__ == "__main__":
    main()
