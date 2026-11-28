import asyncio
import socket

import pytest

from app.media_binder import MediaBinder, PortBindError
from app.media_planner import CallInput, PhoneInput, plan_media
from app.sdp import MODE_MUX, MODE_SEPARATE


def _separate_call(cid: str = "c1") -> CallInput:
    return CallInput(
        cid,
        PhoneInput("A1", MODE_SEPARATE, 111),
        PhoneInput("B1", MODE_SEPARATE, 222),
    )


async def test_binder_creates_adjacent_even_odd_pairs() -> None:
    plan = plan_media([_separate_call()], budget=4)
    binder = MediaBinder(plan, "127.0.0.1", port_low=32000, port_high=32100)
    try:
        bound = await binder.bind_all()
        ports = sorted(item.port for item in bound)
        assert len(ports) == 4
        # Two pairs, each RTCP port exactly RTP + 1.
        rtp_ports = sorted(
            item.port for item in bound if item.kind == "rtp"
        )
        for rtp in rtp_ports:
            assert rtp + 1 in ports
    finally:
        binder.close_all()


async def test_binder_mux_uses_single_sockets() -> None:
    plan = plan_media(
        [CallInput("c1", PhoneInput("A1", MODE_MUX, 1),
                   PhoneInput("B1", MODE_MUX, 2))],
        budget=2,
    )
    binder = MediaBinder(plan, "127.0.0.1", port_low=32200, port_high=32300)
    try:
        bound = await binder.bind_all()
        assert len(bound) == 2
        assert all(item.kind == "mux" for item in bound)
    finally:
        binder.close_all()


async def test_bind_failure_closes_everything_and_reports_cause() -> None:
    # Occupy the whole tiny range so no pair can be acquired.
    holders = []
    for port in range(33000, 33006):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind(("127.0.0.1", port))
            holders.append(sock)
        except OSError:
            sock.close()
    plan = plan_media([_separate_call()], budget=4)
    binder = MediaBinder(plan, "127.0.0.1", port_low=33000, port_high=33004)
    with pytest.raises(PortBindError) as exc:
        await binder.bind_all()
    assert exc.value.as_dict()["stage"] == "bind"
    # bind_all already rolled back: nothing stays bound.
    assert binder.bound == []
    for sock in holders:
        sock.close()


async def test_shared_socket_is_one_transport_for_two_phones() -> None:
    calls = [
        CallInput("c1", PhoneInput("A1", MODE_MUX, 111),
                  PhoneInput("B1", MODE_MUX, 222)),
        CallInput("c2", PhoneInput("A2", MODE_MUX, 333),
                  PhoneInput("B2", MODE_MUX, 444)),
    ]
    plan = plan_media(calls, budget=2)
    binder = MediaBinder(plan, "127.0.0.1", port_low=32400, port_high=32500)
    try:
        bound = await binder.bind_all()
        # Two shared mux sockets, each listed once but serving two extensions.
        assert len(bound) == 2
        assert all(len(item.extensions) == 2 for item in bound)
        assert all(item.shared for item in bound)
    finally:
        binder.close_all()
