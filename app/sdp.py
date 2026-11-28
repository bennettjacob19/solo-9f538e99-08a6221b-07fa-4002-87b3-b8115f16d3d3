"""Minimal SDP offer/answer (RFC 4566) plus RTCP-mux negotiation (RFC 5761).

One media description only: ``m=audio <port> RTP/AVP 0`` (PCMU).  Each SDP
also carries an ``a=ssrc`` line so the media test can prove that two phones
on the same side are allowed to pick the same SSRC and still be told apart by
(source IP, source port, SSRC) once the sockets land on different ports.

Negotiation rules implemented here:

* a phone in ``separate`` mode only ever offers the classic two-port layout
  (RTP on the m= port, RTCP on the next, RFC 3550);
* a phone in ``mux`` mode offers ``a=rtcp-mux``;
* RTCP-mux is used only when **both** sides offer it; otherwise the answer
  drops the attribute and both sides use separate RTP/RTCP ports.
"""

from __future__ import annotations

from dataclasses import dataclass

CRLF = "\r\n"
MODE_SEPARATE = "separate"
MODE_MUX = "mux"
PORT_MODES = (MODE_SEPARATE, MODE_MUX)


@dataclass(frozen=True)
class SdpMedia:
    host: str
    rtp_port: int
    ssrc: int
    rtcp_mux: bool
    rtcp_port: int  # valid only when rtcp_mux is False
    payload_type: int = 0

    def as_dict(self) -> dict:
        return {
            "host": self.host,
            "rtp_port": self.rtp_port,
            "rtcp_port": self.rtcp_port if not self.rtcp_mux else self.rtp_port,
            "rtcp_mux": self.rtcp_mux,
            "ssrc": self.ssrc,
            "payload_type": self.payload_type,
        }


def build_sdp(
    *,
    host: str,
    rtp_port: int,
    rtcp_port: int,
    ssrc: int,
    rtcp_mux: bool,
    session_id: int,
    username: str = "media-drill",
) -> bytes:
    lines = [
        "v=0",
        f"o={username} {session_id} {session_id} IN IP4 {host}",
        "s=Media Acceptance Drill",
        f"c=IN IP4 {host}",
        "t=0 0",
        f"m=audio {rtp_port} RTP/AVP 0",
        "a=sendrecv",
        "a=rtpmap:0 PCMU/8000",
        f"a=ssrc:{ssrc}",
    ]
    if rtcp_mux:
        # RFC 5761: multiplex RTP and RTCP on the m= port.
        lines.append("a=rtcp-mux")
    else:
        # RFC 3605: explicit RTCP port; by convention rtp_port + 1.
        lines.append(f"a=rtcp:{rtcp_port} IN IP4 {host}")
    return CRLF.join(lines).encode("ascii") + CRLF.encode("ascii")


def parse_sdp(data: bytes) -> SdpMedia:
    text = data.decode("ascii", errors="strict")
    host: str | None = None
    rtp_port: int | None = None
    ssrc: int | None = None
    rtcp_port: int | None = None
    rtcp_mux = False
    payload_type = 0
    for raw in text.split(CRLF if CRLF in text else "\n"):
        line = raw.strip()
        if not line or "=" not in line:
            continue
        kind, value = line.split("=", 1)
        if kind == "c":
            # c=IN IP4 127.0.0.1
            pieces = value.split()
            if len(pieces) >= 3 and pieces[0] == "IN" and pieces[1] == "IP4":
                host = pieces[2]
        elif kind == "m":
            # m=audio 50000 RTP/AVP 0
            pieces = value.split()
            if len(pieces) < 4 or pieces[0] != "audio":
                raise ValueError(f"unsupported media description: {line!r}")
            rtp_port = int(pieces[1])
            payload_type = int(pieces[-1])
        elif kind == "a" and value.startswith("rtcp-mux"):
            rtcp_mux = True
        elif kind == "a" and value.startswith("rtcp:"):
            rest = value.split(":", 1)[1].split()
            rtcp_port = int(rest[0])
        elif kind == "a" and value.startswith("ssrc:"):
            ssrc = int(value.split(":", 1)[1].split()[0])
    if host is None or rtp_port is None or ssrc is None:
        raise ValueError("SDP is missing c=, m=audio or a=ssrc")
    if rtcp_mux:
        # RFC 5761: RTP and RTCP share the m= port; any a=rtcp port is moot.
        rtcp_port = rtp_port
    elif rtcp_port is None:
        # Classic convention when the answer omits a=rtcp.
        rtcp_port = rtp_port + 1
    return SdpMedia(
        host=host,
        rtp_port=rtp_port,
        ssrc=ssrc,
        rtcp_mux=rtcp_mux,
        rtcp_port=rtcp_port,
        payload_type=payload_type,
    )


def negotiate(offer: SdpMedia, answer_capable_mux: bool) -> tuple[bool, SdpMedia]:
    """Decide the RTCP layout from an offer and the answerer's capability.

    Returns the agreed ``rtcp_mux`` flag and the answer-side media descriptor
    the answerer should advertise.  When the offer asks for mux but the
    answerer only supports separate ports, the answer omits rtcp-mux and the
    offerer falls back (RFC 5761 section 5).
    """
    agreed_mux = offer.rtcp_mux and answer_capable_mux
    answer = SdpMedia(
        host=offer.host,  # rewritten by the caller with the answerer's host
        rtp_port=offer.rtp_port,  # rewritten with the answerer's bound port
        ssrc=offer.ssrc,  # rewritten with the answerer's SSRC
        rtcp_mux=agreed_mux,
        rtcp_port=offer.rtp_port,
        payload_type=offer.payload_type,
    )
    return agreed_mux, answer
