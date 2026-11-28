import asyncio
import socket

import pytest

from app.media import MediaBatch
from app.media_planner import CallInput, PhoneInput
from app.sdp import MODE_MUX, MODE_SEPARATE


def mux_call(cid: str, a: str, b: str, sa: int, sb: int) -> CallInput:
    return CallInput(cid, PhoneInput(a, MODE_MUX, sa), PhoneInput(b, MODE_MUX, sb))


def sep_call(cid: str, a: str, b: str, sa: int, sb: int) -> CallInput:
    return CallInput(
        cid, PhoneInput(a, MODE_SEPARATE, sa), PhoneInput(b, MODE_SEPARATE, sb)
    )


async def _run(calls, budget, **kwargs):
    batch = MediaBatch("it", calls, budget=budget, rtp_packets=4, **kwargs)
    report = await batch.run()
    return batch, report


async def test_mux_calls_with_same_caller_ssrc_full_media_exchange() -> None:
    calls = [
        mux_call("c1", "A1", "B1", 111111, 222222),
        mux_call("c2", "A2", "B2", 111111, 333333),
    ]
    _, report = await _run(calls, budget=3)
    assert report["status"] == "completed"
    assert report["media_port_peak"] == 3
    assert report["distinct_media_ports_planned"] == 3

    by_id = {c["call_id"]: c for c in report["calls"]}
    for call in calls:
        view = by_id[call.call_id]
        assert view["rtcp_mux"] is True
        # Bidirectional reception: every SSRC in the call got all 4 packets.
        stats = view["rtp_received_by_ssrc"]
        assert {int(key) for key in stats} == {call.caller.ssrc, call.callee.ssrc}
        for entry in stats.values():
            assert entry["received"] == 4
            assert entry["packets_lost"] == 0
            assert entry["highest_sequence"] == 3
            # Loopback pacing at 20 ms: jitter stays under 10 ms (80 ticks).
            assert entry["jitter"] < 80
        # One RR from each side, referencing only this call's RTP.
        assert len(view["rtcp_reports"]) == 2
        assert all(r["references_this_call_only"] for r in view["rtcp_reports"])
        referenced = {r["referenced_ssrc"] for r in view["rtcp_reports"]}
        assert referenced == {call.caller.ssrc, call.callee.ssrc}
        # The two ends never share a receive port.
        assert (
            view["negotiated"]["caller"]["rtp_receive"]
            != view["negotiated"]["callee"]["rtp_receive"]
        )

    # The shared callee socket saw both calls: prove demux by SSRC worked.
    callee_port = by_id["c1"]["negotiated"]["callee"]["rtp_receive"]
    assert callee_port == by_id["c2"]["negotiated"]["callee"]["rtp_receive"]
    received_on_shared = [
        m for c in report["calls"] for m in c["media_records"]
        if m["direction"] == "received" and m["local_addr"] == callee_port
        and m["kind"] == "rtp"
    ]
    assert {m["ssrc"] for m in received_on_shared} == {111111}
    assert len(received_on_shared) == 8


async def test_separate_mode_uses_rtp_plus_one_and_real_rtcp_port() -> None:
    calls = [
        sep_call("c1", "A1", "B1", 111, 222),
        sep_call("c2", "A2", "B2", 333, 444),
    ]
    _, report = await _run(calls, budget=4)
    assert report["status"] == "completed"
    assert report["media_port_peak"] == 4
    for view in report["calls"]:
        assert view["rtcp_mux"] is False
        for side in ("caller", "callee"):
            neg = view["negotiated"][side]
            rtp = int(neg["rtp_receive"].rsplit(":", 1)[1])
            rtcp = int(neg["rtcp_receive"].rsplit(":", 1)[1])
            assert rtcp == rtp + 1
        # RTCP RR arrives on the odd port, never on the RTP port.
        rr_records = [
            m for m in view["media_records"]
            if m["direction"] == "received" and m["kind"] == "rtcp-rr"
        ]
        rtp_records = [
            m for m in view["media_records"]
            if m["direction"] == "received" and m["kind"] == "rtp"
        ]
        assert rr_records and rtp_records
        assert {m["local_addr"] for m in rr_records}.isdisjoint(
            {m["local_addr"] for m in rtp_records}
        )


async def test_mux_fallback_when_answerer_is_separate_only() -> None:
    calls = [
        CallInput(
            "c1",
            PhoneInput("A1", MODE_MUX, 111),
            PhoneInput("B1", MODE_SEPARATE, 222),
        )
    ]
    _, report = await _run(calls, budget=4)
    assert report["status"] == "completed"
    view = report["calls"][0]
    assert view["rtcp_mux"] is False
    assert len(view["rtcp_reports"]) == 2


async def test_budget_rejection_sends_nothing() -> None:
    calls = [sep_call("c1", "A1", "B1", 111, 222)]
    _, report = await _run(calls, budget=3)
    assert report["status"] == "rejected"
    assert report["failure"]["minimum_required_ports"] == 4
    assert report["media_port_peak"] == 0
    assert report["calls"][0]["media_records"] == []
    assert report["calls"][0]["signaling"] == []


async def test_bind_failure_sends_no_sip_or_media() -> None:
    holders = []
    for port in range(34000, 34010):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("127.0.0.1", port))
            holders.append(sock)
        except OSError:
            sock.close()
    try:
        batch = MediaBatch(
            "bindfail",
            [sep_call("c1", "A1", "B1", 111, 222)],
            budget=4,
            rtp_packets=3,
            port_low=34000,
            port_high=34005,
        )
        report = await batch.run()
        assert report["status"] == "rejected"
        assert report["failure"]["stage"] == "bind"
        assert report["media_port_peak"] == 0
        for view in report["calls"]:
            assert view["signaling"] == []
            assert view["media_records"] == []
    finally:
        for sock in holders:
            sock.close()


async def test_full_sip_transaction_and_bye_teardown() -> None:
    _, report = await _run([mux_call("c1", "A1", "B1", 111, 222)], budget=2)
    view = report["calls"][0]
    methods = [
        s["start_line"].split()[0]
        + (":" + s["start_line"].split()[1] if s["start_line"].startswith("SIP") else "")
        for s in view["signaling"]
    ]
    joined = " | ".join(methods)
    assert "INVITE" in joined and "ACK" in joined and "BYE" in joined
    assert "200" in joined
    # Every INVITE carries an SDP offer and every 200 an answer.
    bodies = [s["raw"] for s in view["signaling"]]
    assert any("m=audio" in body and "a=rtcp-mux" in body for body in bodies)


async def test_rtp_sent_from_negotiated_receive_port() -> None:
    _, report = await _run([mux_call("c1", "A1", "B1", 111, 222)], budget=2)
    view = report["calls"][0]
    for record in view["media_records"]:
        if record["direction"] != "sent" or record["kind"] != "rtp":
            continue
        owner = next(
            side for side in ("caller", "callee")
            if view["negotiated"][side]["extension"] == record["extension"]
        )
        assert record["local_addr"] == view["negotiated"][owner]["rtp_receive"]


async def test_stray_or_malformed_datagram_does_not_break_batch() -> None:
    calls = [mux_call("c1", "A1", "B1", 111, 222)]
    batch = MediaBatch("stray", calls, budget=2, rtp_packets=3)

    # Inject garbage into a bound media socket's receive callback while the
    # batch runs; the protocol handler must note and ignore it.
    async def inject_noise() -> None:
        while batch.binder is None:
            await asyncio.sleep(0.01)
        bound = batch.binder.bound[0]
        await asyncio.sleep(0.05)
        bound.protocol.datagram_received(b"not-rtp", ("127.0.0.1", 9999))
        bound.protocol.datagram_received(b"\x80\x00short", ("127.0.0.1", 9998))

    noise_task = asyncio.create_task(inject_noise())
    report = await batch.run()
    await noise_task
    assert report["status"] == "completed"
    assert any("malformed media datagram" in note["text"] for note in report["notes"])
    # The real RTP exchange still completed in both directions.
    for stats in report["calls"][0]["rtp_received_by_ssrc"].values():
        assert stats["received"] == 3
