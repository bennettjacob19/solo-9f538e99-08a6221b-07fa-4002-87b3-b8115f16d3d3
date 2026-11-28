"""RTP and RTCP (RFC 3550) packet build/parse for the media acceptance drill.

The drill only needs what the acceptance checks prove:

* real RTP data packets carrying a chosen SSRC and sequence numbers, sent from
  the negotiated receive port of each phone;
* real RTCP Receiver Report (RR) packets that reference *only* the RTP that
  this particular call actually received;
* parsers that recover SSRC / source socket / payload type so that a port
  shared across calls can demultiplex by (source IP, source port, SSRC).

RTP and RTCP are told apart the way RFC 3550 says: RTP payload types live in
0..127, RTCP packet types in 200..204.  Every packet built here is fixed size
and validates its length before being parsed.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

RTP_VERSION = 2
RTP_PT_PCMU = 0  # payload type 0, inside the RTP range 0..127

# RTCP packet types (RFC 3550 section 12.1); the drill sends only SR/RR.
RTCP_SR = 200
RTCP_RR = 201
RTCP_SDES = 202
RTCP_BYE = 203
RTCP_APP = 204


def is_rtcp(data: bytes) -> bool:
    """RFC 3550: RTCP types are 200..204, RTP payload types 0..127."""
    if len(data) < 2:
        return False
    return data[1] in (RTCP_SR, RTCP_RR, RTCP_SDES, RTCP_BYE, RTCP_APP)


@dataclass(frozen=True)
class RtpPacket:
    version: int
    padding: int
    extension: int
    csrc_count: int
    marker: int
    payload_type: int
    sequence: int
    timestamp: int
    ssrc: int
    payload: bytes

    @property
    def header_length(self) -> int:
        return 12 + 4 * self.csrc_count

    def to_bytes(self) -> bytes:
        first = (
            (self.version << 6)
            | ((self.padding & 1) << 5)
            | ((self.extension & 1) << 4)
            | (self.csrc_count & 0x0F)
        )
        second = ((self.marker & 1) << 7) | (self.payload_type & 0x7F)
        head = struct.pack(
            "!BBHII", first, second, self.sequence, self.timestamp, self.ssrc
        )
        return head + self.payload


def build_rtp(
    *,
    ssrc: int,
    sequence: int,
    timestamp: int,
    payload: bytes,
    payload_type: int = RTP_PT_PCMU,
    marker: int = 0,
) -> RtpPacket:
    if not 0 <= ssrc <= 0xFFFFFFFF:
        raise ValueError("SSRC must be an unsigned 32-bit integer")
    if not 0 <= sequence <= 0xFFFF:
        raise ValueError("sequence number must be 0..65535")
    if not 0 <= timestamp <= 0xFFFFFFFF:
        raise ValueError("timestamp must be an unsigned 32-bit integer")
    if not 0 <= payload_type <= 127:
        raise ValueError("RTP payload type must be 0..127")
    return RtpPacket(
        version=RTP_VERSION,
        padding=0,
        extension=0,
        csrc_count=0,
        marker=marker,
        payload_type=payload_type,
        sequence=sequence,
        timestamp=timestamp,
        ssrc=ssrc,
        payload=bytes(payload),
    )


def parse_rtp(data: bytes) -> RtpPacket:
    if len(data) < 12:
        raise ValueError("RTP packet shorter than the 12-byte fixed header")
    first, second, sequence, timestamp, ssrc = struct.unpack("!BBHII", data[:12])
    version = first >> 6
    if version != RTP_VERSION:
        raise ValueError(f"unsupported RTP version {version}")
    csrc_count = first & 0x0F
    header_length = 12 + 4 * csrc_count
    if len(data) < header_length:
        raise ValueError("RTP packet truncated before CSRC list end")
    payload_type = second & 0x7F
    if payload_type >= 128:
        raise ValueError("payload type 128..191 is not a valid RTP payload type")
    extension = (first >> 4) & 1
    payload = data[header_length:]
    if extension and len(payload) >= 4:
        # Skip the one header extension this drill never builds; keep the rest.
        ext_words = struct.unpack("!H", payload[2:4])[0]
        ext_len = 4 + 4 * ext_words
        payload = payload[ext_len:] if len(payload) >= ext_len else b""
    return RtpPacket(
        version=version,
        padding=(first >> 5) & 1,
        extension=extension,
        csrc_count=csrc_count,
        marker=(second >> 7) & 1,
        payload_type=payload_type,
        sequence=sequence,
        timestamp=timestamp,
        ssrc=ssrc,
        payload=payload,
    )


@dataclass(frozen=True)
class RrBlock:
    """One RFC 3550 section 6.4.1 reception report block (24 bytes)."""

    ssrc: int
    fraction_lost: int
    packets_lost: int
    highest_sequence: int
    jitter: int
    lsr: int  # last SR timestamp, 0 when no SR was ever received
    dlsr: int  # delay since last SR, 0 when no SR was ever received

    def to_bytes(self) -> bytes:
        if not 0 <= self.fraction_lost <= 255:
            raise ValueError("fraction lost must be 0..255")
        if not 0 <= self.packets_lost <= 0xFFFFFF:
            raise ValueError("cumulative packets lost must be 0..16777215")
        lost_word = (self.fraction_lost << 24) | (self.packets_lost & 0xFFFFFF)
        # Six 32-bit words: SSRC, fraction+lost, extended max seq, jitter,
        # LSR, DLSR (RFC 3550 section 6.4.1).
        return struct.pack(
            "!IIIIII",
            self.ssrc,
            lost_word,
            self.highest_sequence,
            self.jitter,
            self.lsr,
            self.dlsr,
        )


@dataclass(frozen=True)
class RtcpPacket:
    version: int
    packet_type: int
    ssrc: int  # SSRC of the reporting entity
    blocks: tuple[RrBlock, ...]

    @property
    def report_count(self) -> int:
        return len(self.blocks)

    def to_bytes(self) -> bytes:
        if self.packet_type not in (RTCP_SR, RTCP_RR):
            raise ValueError("only SR/RR RTCP packets are supported")
        first = (self.version << 6) | (self.report_count & 0x1F)
        # RR: 8-byte fixed header; SR would add a 20-byte sender info block.
        length_words = (8 + 24 * len(self.blocks)) // 4 - 1
        head = struct.pack("!BBHI", first, self.packet_type, length_words, self.ssrc)
        return head + b"".join(block.to_bytes() for block in self.blocks)


def build_rr(*, reporter_ssrc: int, blocks: list[RrBlock]) -> RtcpPacket:
    if len(blocks) > 31:
        raise ValueError("an RTCP RR carries at most 31 report blocks")
    return RtcpPacket(
        version=RTP_VERSION,
        packet_type=RTCP_RR,
        ssrc=reporter_ssrc,
        blocks=tuple(blocks),
    )


def parse_rtcp(data: bytes) -> RtcpPacket:
    if len(data) < 8:
        raise ValueError("RTCP packet shorter than the 8-byte fixed header")
    first, packet_type, length_words, ssrc = struct.unpack("!BBHI", data[:8])
    if (first >> 6) != RTP_VERSION:
        raise ValueError("unsupported RTCP version")
    if packet_type not in (RTCP_SR, RTCP_RR):
        raise ValueError(f"only SR/RR RTCP packets are supported, got {packet_type}")
    expected = (length_words + 1) * 4
    if len(data) < expected:
        raise ValueError("RTCP packet truncated before its declared length")
    count = first & 0x1F
    body = data[8:expected]
    if packet_type == RTCP_SR:
        # Skip the 20-byte sender info block; reception blocks follow it.
        body = body[20:]
    blocks: list[RrBlock] = []
    for index in range(count):
        chunk = body[index * 24 : (index + 1) * 24]
        if len(chunk) != 24:
            raise ValueError("RTCP reception report block truncated")
        (
            reported_ssrc,
            lost_word,
            highest_sequence,
            jitter,
            lsr,
            dlsr,
        ) = struct.unpack("!IIIIII", chunk)
        blocks.append(
            RrBlock(
                ssrc=reported_ssrc,
                fraction_lost=lost_word >> 24,
                packets_lost=lost_word & 0xFFFFFF,
                highest_sequence=highest_sequence,
                jitter=jitter,
                lsr=lsr,
                dlsr=dlsr,
            )
        )
    return RtcpPacket(
        version=RTP_VERSION,
        packet_type=packet_type,
        ssrc=ssrc,
        blocks=tuple(blocks),
    )


@dataclass
class ReceptionStats:
    """Reception counters for one (call, direction) RTP stream."""

    ssrc: int
    clock_rate: int = 8000
    expected: int = 0
    received: int = 0
    highest_sequence: int = -1
    cycles: int = 0
    base_sequence: int | None = None
    max_seq: int = 0
    jitter: int = 0
    last_arrival_seconds: float | None = None
    payload_bytes: int = 0

    def observe(self, packet: RtpPacket, arrival_seconds: float) -> None:
        seq = packet.sequence
        if self.base_sequence is None:
            self.base_sequence = seq
            self.max_seq = seq
            self.highest_sequence = seq
        elif seq < self.max_seq - 0x8000:
            # Sequence number wrapped (RFC 3550 appendix A.1).
            self.cycles += 1 << 16
            self.max_seq = seq
        elif seq > self.max_seq:
            self.max_seq = seq
        self.highest_sequence = self.cycles + self.max_seq
        # Interarrival jitter per RFC 3550 appendix A.8.  Both deltas must be
        # expressed in the same RTP clock units, so wall-clock seconds are
        # scaled by the stream clock rate.
        if self.last_arrival_seconds is not None:
            delta_arrival = round(
                (arrival_seconds - self.last_arrival_seconds) * self.clock_rate
            )
            delta_send = packet.timestamp - self._last_timestamp
            d = delta_arrival - delta_send
            self.jitter += abs(d) - ((self.jitter + 8) >> 4)
        self.last_arrival_seconds = arrival_seconds
        self._last_timestamp = packet.timestamp
        self.received += 1
        self.payload_bytes += len(packet.payload)
        if self.base_sequence is not None:
            self.expected = self.highest_sequence - self.base_sequence + 1

    def fraction_lost(self) -> int:
        if self.expected <= 0:
            return 0
        lost = max(0, self.expected - self.received)
        return round(lost * 256 / self.expected) & 0xFF

    def packets_lost(self) -> int:
        if self.expected <= 0:
            return 0
        return max(0, self.expected - self.received)

    def to_rr_block(self, *, lsr: int = 0, dlsr: int = 0) -> RrBlock:
        return RrBlock(
            ssrc=self.ssrc,
            fraction_lost=self.fraction_lost(),
            packets_lost=self.packets_lost(),
            highest_sequence=max(0, self.highest_sequence),
            jitter=self.jitter,
            lsr=lsr,
            dlsr=dlsr,
        )

    def __post_init__(self) -> None:
        self._last_timestamp = 0
