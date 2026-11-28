import pytest

from app.rtp import (
    RTCP_RR,
    RTP_VERSION,
    ReceptionStats,
    RrBlock,
    build_rr,
    build_rtp,
    is_rtcp,
    parse_rtcp,
    parse_rtp,
)
from app.sdp import MODE_MUX, MODE_SEPARATE, build_sdp, negotiate, parse_sdp

# One PCMU frame: 20 ms of wall clock, 160 RTP clock ticks at 8 kHz.
FRAME_SECONDS = 0.02
FRAME_TICKS = 160


# ---------------------------------------------------------------------------
# RTP
# ---------------------------------------------------------------------------
def test_rtp_roundtrip_carries_ssrc_and_sequence() -> None:
    packet = build_rtp(ssrc=0xDEADBEEF, sequence=7, timestamp=160, payload=b"\xff" * 10)
    raw = packet.to_bytes()
    assert raw[0] >> 6 == RTP_VERSION
    parsed = parse_rtp(raw)
    assert parsed.ssrc == 0xDEADBEEF
    assert parsed.sequence == 7
    assert parsed.timestamp == 160
    assert parsed.payload == b"\xff" * 10
    assert is_rtcp(raw) is False


def test_rtp_rejects_bad_version_and_short_packet() -> None:
    with pytest.raises(ValueError):
        parse_rtp(b"\x00" * 4)
    packet = build_rtp(ssrc=1, sequence=0, timestamp=0, payload=b"")
    raw = bytearray(packet.to_bytes())
    raw[0] = 0x1F  # version 0
    with pytest.raises(ValueError):
        parse_rtp(bytes(raw))


def test_rtp_sequence_wrap_extends_highest_sequence() -> None:
    stats = ReceptionStats(ssrc=42)
    stats.observe(
        build_rtp(ssrc=42, sequence=65535, timestamp=0, payload=b"x"), 0.0
    )
    stats.observe(
        build_rtp(ssrc=42, sequence=0, timestamp=FRAME_TICKS, payload=b"x"),
        FRAME_SECONDS,
    )
    assert stats.highest_sequence == 65536
    assert stats.received == 2
    assert stats.packets_lost() == 0


def test_reception_stats_detects_loss() -> None:
    stats = ReceptionStats(ssrc=9)
    # Sequences 0, 1, 3: sequence 2 never arrives.
    for index, seq in enumerate((0, 1, 3)):
        stats.observe(
            build_rtp(ssrc=9, sequence=seq, timestamp=seq * FRAME_TICKS,
                      payload=b"x"),
            index * FRAME_SECONDS,
        )
    assert stats.expected == 4
    assert stats.received == 3
    assert stats.packets_lost() == 1
    assert stats.fraction_lost() > 0


def test_jitter_is_near_zero_for_paced_stream() -> None:
    # Timestamps and wall-clock spacing both advance one frame at a time.
    stats = ReceptionStats(ssrc=9)
    for seq in range(5):
        stats.observe(
            build_rtp(ssrc=9, sequence=seq, timestamp=seq * FRAME_TICKS,
                      payload=b"x"),
            seq * FRAME_SECONDS,
        )
    assert stats.jitter == 0


def test_jitter_grows_when_packets_arrive_late() -> None:
    stats = ReceptionStats(ssrc=9)
    arrivals = [0.0, 0.02, 0.06]  # the third packet lands 20 ms late
    for index, seq in enumerate((0, 1, 2)):
        stats.observe(
            build_rtp(ssrc=9, sequence=seq, timestamp=seq * FRAME_TICKS,
                      payload=b"x"),
            arrivals[index],
        )
    # A 20 ms delay equals 160 RTP clock ticks of transit variation.
    assert stats.jitter >= 160 >> 4


# ---------------------------------------------------------------------------
# RTCP RR
# ---------------------------------------------------------------------------
def test_rr_wire_format_is_rfc3550_layout() -> None:
    block = RrBlock(
        ssrc=222, fraction_lost=1, packets_lost=2, highest_sequence=9,
        jitter=17, lsr=0, dlsr=0,
    )
    rr = build_rr(reporter_ssrc=111, blocks=[block])
    raw = rr.to_bytes()
    # 8-byte RR header + one 24-byte report block.
    assert len(raw) == 32
    assert raw[1] == RTCP_RR
    assert raw[0] & 0x1F == 1  # reception report count
    parsed = parse_rtcp(raw)
    assert parsed.ssrc == 111
    assert parsed.report_count == 1
    got = parsed.blocks[0]
    assert (got.ssrc, got.fraction_lost, got.packets_lost,
            got.highest_sequence, got.jitter) == (222, 1, 2, 9, 17)
    assert is_rtcp(raw) is True


def test_rr_roundtrip_multiple_blocks() -> None:
    blocks = [RrBlock(ssrc=i, fraction_lost=0, packets_lost=0,
                      highest_sequence=3, jitter=0, lsr=0, dlsr=0)
              for i in (10, 20, 30)]
    rr = build_rr(reporter_ssrc=99, blocks=blocks)
    parsed = parse_rtcp(rr.to_bytes())
    assert [b.ssrc for b in parsed.blocks] == [10, 20, 30]
    assert len(rr.to_bytes()) == 8 + 24 * 3


def test_parse_rtcp_rejects_truncated_packet() -> None:
    rr = build_rr(reporter_ssrc=1, blocks=[RrBlock(2, 0, 0, 0, 0, 0, 0)])
    with pytest.raises(ValueError):
        parse_rtcp(rr.to_bytes()[:10])


# ---------------------------------------------------------------------------
# SDP offer/answer
# ---------------------------------------------------------------------------
def test_sdp_mux_offer_parses_with_single_port() -> None:
    raw = build_sdp(
        host="127.0.0.1", rtp_port=30000, rtcp_port=30000, ssrc=111,
        rtcp_mux=True, session_id=1,
    )
    media = parse_sdp(raw)
    assert media.rtp_port == 30000
    assert media.rtcp_mux is True
    assert media.rtcp_port == 30000
    assert media.ssrc == 111


def test_sdp_separate_offer_keeps_rtcp_port_plus_one() -> None:
    raw = build_sdp(
        host="127.0.0.1", rtp_port=30000, rtcp_port=30001, ssrc=111,
        rtcp_mux=False, session_id=1,
    )
    media = parse_sdp(raw)
    assert media.rtcp_mux is False
    assert media.rtcp_port == 30001


def test_rtcp_mux_requires_both_sides() -> None:
    offer_mux = parse_sdp(build_sdp(
        host="127.0.0.1", rtp_port=30000, rtcp_port=30000, ssrc=1,
        rtcp_mux=True, session_id=1))
    agreed, _ = negotiate(offer_mux, answer_capable_mux=True)
    assert agreed is True
    agreed, answer = negotiate(offer_mux, answer_capable_mux=False)
    assert agreed is False
    assert answer.rtcp_mux is False

    offer_sep = parse_sdp(build_sdp(
        host="127.0.0.1", rtp_port=30000, rtcp_port=30001, ssrc=1,
        rtcp_mux=False, session_id=1))
    agreed, _ = negotiate(offer_sep, answer_capable_mux=True)
    assert agreed is False
