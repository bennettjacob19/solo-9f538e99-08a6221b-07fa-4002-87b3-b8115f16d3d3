"""One media acceptance batch: real SIP/SDP, real RTP/RTCP over UDP.

A batch runs 1..6 calls between local sample phones.  Each phone owns one SIP
signaling socket (ephemeral, outside the media budget) and the media sockets
the binder gave it.  Every call performs a real UDP SIP transaction

    INVITE (SDP offer) -> 100 Trying -> 180 Ringing -> 200 OK (SDP answer)
    -> ACK -> [media test] -> BYE -> 200 OK

and the negotiated connection lines, not any hard-coded addresses, decide
where RTP and RTCP packets go.  When planning or binding rejected the batch,
none of this runs and no media packet is sent.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import rtp as rtp_mod
from .media_binder import BoundSocket, MediaBinder, PortBindError
from .media_planner import (
    CallInput,
    MediaPlan,
    MediaPlanInfeasible,
    PhoneInput,
    plan_media,
)
from .sdp import (
    MODE_MUX,
    SdpMedia,
    build_sdp,
    negotiate,
    parse_sdp,
)
from .sip import (
    SipMessage,
    build_request,
    build_response,
    new_branch,
    new_tag,
)

SIP_TIMEOUT_SECONDS = 5.0
# 160 PCMU samples at 8 kHz is one 20 ms frame; the send pacing matches the
# RTP timestamp cadence so the measured interarrival jitter stays near zero.
RTP_SPACING_SECONDS = 0.02
RTP_CLOCK_RATE = 8000
RTP_SAMPLES_PER_PACKET = 160
RTP_PAYLOAD = bytes([0xFF] * 160)  # PCMU comfort frame, distinguishable in traces


class MediaProtocolError(RuntimeError):
    """Raised when the real SIP/SDP exchange cannot complete."""


@dataclass
class CallSession:
    call_id: str
    caller_ext: str
    callee_ext: str
    ssrc_a: int  # caller SSRC
    ssrc_b: int  # callee SSRC
    rtcp_mux: bool
    state: str = "scheduled"
    offer: SdpMedia | None = None
    answer: SdpMedia | None = None
    from_tag: str = field(default_factory=new_tag)
    to_tag: str = field(default_factory=new_tag)
    branch: str = field(default_factory=new_branch)
    cseq: int = 1
    # Reception statistics keyed by the SSRC of the stream being measured.
    rtp_stats: dict[int, rtp_mod.ReceptionStats] = field(default_factory=dict)
    media_records: list[dict] = field(default_factory=list)
    signaling: list[dict] = field(default_factory=list)
    rr_checks: list[dict] = field(default_factory=list)


class _SipProtocol(asyncio.DatagramProtocol):
    def __init__(self, phone: "MediaPhone") -> None:
        self.phone = phone

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.phone.on_sip_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:  # pragma: no cover - ICMP noise
        pass


class MediaPhone:
    """One sample phone: a SIP socket plus its planned media sockets."""

    def __init__(self, spec: PhoneInput, host: str) -> None:
        self.spec = spec
        self.extension = spec.extension
        self.host = host
        self.sip_transport: asyncio.DatagramTransport | None = None
        self.sip_port: int | None = None
        # slot -> bound media socket (may be shared with same-side phones).
        self.media_sockets: dict[int, BoundSocket] = {}
        self._batch: "MediaBatch | None" = None
        self._closed = False

    def attach(self, batch: "MediaBatch") -> None:
        self._batch = batch

    @property
    def uri(self) -> str:
        return f"sip:{self.extension}@{self.host}:{self.sip_port}"

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.sip_transport, _ = await loop.create_datagram_endpoint(
            lambda: _SipProtocol(self), local_addr=(self.host, 0)
        )
        self.sip_port = self.sip_transport.get_extra_info("sockname")[1]

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.sip_transport is not None:
            self.sip_transport.close()

    def on_sip_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        assert self._batch is not None
        self._batch.on_phone_sip(self.extension, data, addr)

    def send_sip(self, message: SipMessage, addr: tuple[str, int]) -> None:
        assert self.sip_transport is not None
        self.sip_transport.sendto(message.to_bytes(), addr)

    def media_socket_for_slot(self, slot: int) -> BoundSocket:
        return self.media_sockets[slot]


class MediaBatch:
    def __init__(
        self,
        batch_id: str,
        calls: list[CallInput],
        budget: int,
        host: str = "127.0.0.1",
        *,
        rtp_packets: int = 5,
        port_low: int | None = None,
        port_high: int | None = None,
    ) -> None:
        self.batch_id = batch_id
        self.calls_input = calls
        self.budget = budget
        self.host = host
        self.rtp_packets = rtp_packets
        self.created_at = datetime.now(timezone.utc)
        self.plan: MediaPlan | None = None
        self.binder: MediaBinder | None = None
        self.phones: dict[str, MediaPhone] = {}
        self.sessions: dict[str, CallSession] = {}
        self.notes: list[dict] = []
        self.status = "created"
        self.feasible = True
        self.failure: dict | None = None
        self._signaling_seq = 0
        self._media_seq = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._t0 = 0.0
        # Every response landing on a phone is queued per (call, extension) so
        # a burst of 100/180/200 cannot overtake the next await point.
        self._sip_queues: dict[tuple[str, str], asyncio.Queue] = {}
        self._port_range = (
            {"port_low": port_low, "port_high": port_high}
            if port_low is not None and port_high is not None
            else {}
        )
        # Captured at teardown while every media socket is still bound.
        self._peak_ports = 0

    # -- lifecycle -----------------------------------------------------------
    async def run(self) -> dict:
        self._loop = asyncio.get_running_loop()
        self._t0 = self._loop.time()
        try:
            self.plan = plan_media(self.calls_input, self.budget)
            await self._start_phones()
            self.binder = MediaBinder(
                self.plan, self.host,
                on_datagram=self._on_media_datagram, **self._port_range,
            )
            await self.binder.bind_all()
            self._peak_ports = len(self.binder.slot_ports)
            self._assign_media_sockets()
            self._open_sessions()
            await self._run_calls()
            await self._media_phase()
            await self._teardown_calls()
            self.status = "completed"
        except MediaPlanInfeasible as exc:
            self._fail(exc.as_dict())
        except PortBindError as exc:
            self._fail(exc.as_dict())
        except (MediaProtocolError, asyncio.TimeoutError) as exc:
            self._fail({
                "feasible": False,
                "stage": "signaling",
                "reason": str(exc),
            })
        finally:
            self._cleanup()
        return self.snapshot()

    def _fail(self, detail: dict) -> None:
        self.feasible = False
        self.failure = detail
        self.status = "rejected"
        self.note(f"batch rejected at stage {detail.get('stage', 'plan')}: "
                  f"{detail.get('reason')}")

    def _cleanup(self) -> None:
        if self.binder is not None:
            # Snapshot the peak while every media socket is still bound.
            self._peak_ports = len(self.binder.slot_ports)
            self.binder.close_all()
        for phone in self.phones.values():
            phone.close()

    async def _start_phones(self) -> None:
        for call in self.calls_input:
            for spec in (call.caller, call.callee):
                if spec.extension not in self.phones:
                    phone = MediaPhone(spec, self.host)
                    phone.attach(self)
                    await phone.start()
                    self.phones[spec.extension] = phone

    def _assign_media_sockets(self) -> None:
        assert self.plan is not None and self.binder is not None
        for call in self.plan.calls:
            for side in ("caller", "callee"):
                entry = self.plan.assignments[call.call_id][side]
                phone = self.phones[entry["extension"]]
                for slot_key in ("rtp_slot", "rtcp_slot"):
                    slot = entry[slot_key]
                    bound = next(
                        (b for b in self.binder.bound if b.slot == slot), None
                    )
                    if bound is None:
                        raise PortBindError(
                            f"no bound socket for slot {slot}",
                            detail={"slot": slot, "extension": entry["extension"]},
                        )
                    phone.media_sockets[slot] = bound

    def _open_sessions(self) -> None:
        assert self.plan is not None
        for call in self.calls_input:
            self.sessions[call.call_id] = CallSession(
                call_id=call.call_id,
                caller_ext=call.caller.extension,
                callee_ext=call.callee.extension,
                ssrc_a=call.caller.ssrc,
                ssrc_b=call.callee.ssrc,
                rtcp_mux=self.plan.negotiated_mux[call.call_id],
            )

    # -- timing / tracing ----------------------------------------------------
    def relative_now(self) -> float:
        if self._loop is None:
            return 0.0
        return round(self._loop.time() - self._t0, 4)

    def note(self, text: str) -> None:
        self.notes.append({"at_seconds": self.relative_now(), "text": text})

    def trace_sip(
        self, direction: str, message: SipMessage, call_id: str,
        extension: str, peer: tuple[str, int] | None,
    ) -> None:
        self._signaling_seq += 1
        self.session(call_id).signaling.append({
            "seq": self._signaling_seq,
            "at_seconds": self.relative_now(),
            "direction": direction,
            "extension": extension,
            "peer": f"{peer[0]}:{peer[1]}" if peer else None,
            "start_line": message.start_line,
            "call_id": message.get("Call-ID"),
            "cseq": message.get("CSeq"),
            "raw": message.to_bytes().decode("utf-8", errors="replace"),
        })

    def trace_media(
        self, *, direction: str, call_id: str, extension: str,
        local: tuple[str, int], peer: tuple[str, int], kind: str,
        ssrc: int, sequence: int | None, payload_len: int, extra: dict | None = None,
    ) -> None:
        self._media_seq += 1
        record = {
            "seq": self._media_seq,
            "at_seconds": self.relative_now(),
            "direction": direction,
            "call_id": call_id,
            "extension": extension,
            "kind": kind,
            "ssrc": ssrc,
            "sequence": sequence,
            "local_addr": f"{local[0]}:{local[1]}",
            "peer_addr": f"{peer[0]}:{peer[1]}",
            "payload_bytes": payload_len,
        }
        if extra:
            record.update(extra)
        self.session(call_id).media_records.append(record)

    def session(self, call_id: str) -> CallSession:
        return self.sessions[call_id]

    # -- SIP transport -------------------------------------------------------
    def on_phone_sip(
        self, extension: str, data: bytes, addr: tuple[str, int]
    ) -> None:
        try:
            message = SipMessage.parse(data)
        except ValueError:
            self.note(f"{extension}: malformed SIP datagram ignored")
            return
        call_id = message.get("Call-ID") or ""
        session = self.sessions.get(call_id)
        if session is None:
            self.note(f"{extension}: SIP for unknown Call-ID {call_id!r} ignored")
            return
        # Requests are traced inside their UAS handlers to avoid double logs.
        if message.method is None:
            self.trace_sip("received", message, call_id, extension, addr)
            queue = self._sip_queues.setdefault(
                (call_id, extension), asyncio.Queue()
            )
            queue.put_nowait((message, addr))
        # UAS side: answer INVITE, ACK, BYE.
        if message.method == "INVITE":
            self._uas_on_invite(session, extension, message, addr)
        elif message.method == "ACK":
            self.trace_sip("received", message, call_id, extension, addr)
            session.state = "in_call"
        elif message.method == "BYE":
            self._uas_on_bye(session, extension, message, addr)

    def _send_sip(
        self, phone: MediaPhone, message: SipMessage, call_id: str,
        peer: tuple[str, int],
    ) -> None:
        phone.send_sip(message, peer)
        self.trace_sip("sent", message, call_id, phone.extension, peer)

    async def _wait_response(
        self, call_id: str, receiver_ext: str,
        *, timeout: float = SIP_TIMEOUT_SECONDS,
    ) -> tuple[SipMessage, tuple[str, int]]:
        """Pop the next SIP response that landed on one phone's socket."""
        queue = self._sip_queues.setdefault(
            (call_id, receiver_ext), asyncio.Queue()
        )
        try:
            return await asyncio.wait_for(queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            raise MediaProtocolError(
                f"timed out waiting for a SIP response on call {call_id} "
                f"at extension {receiver_ext}"
            )

    # -- UAS behaviour -------------------------------------------------------
    def _uas_on_invite(
        self, session: CallSession, extension: str,
        invite: SipMessage, addr: tuple[str, int],
    ) -> None:
        phone = self.phones[extension]
        self.trace_sip("received", invite, session.call_id, extension, addr)
        # 100 Trying then 180 Ringing, then 200 OK carrying the answer SDP.
        trying = build_response(
            code=100, reason="Trying", request=invite,
            local_host=self.host, local_port=phone.sip_port or 0,
            received=addr,
        )
        ringing = build_response(
            code=180, reason="Ringing", request=invite,
            local_host=self.host, local_port=phone.sip_port or 0,
            to_tag=session.to_tag, received=addr,
        )
        self._send_sip(phone, trying, session.call_id, addr)
        self._send_sip(phone, ringing, session.call_id, addr)
        offer = parse_sdp(invite.body)
        session.offer = offer
        capable_mux = phone.spec.port_mode == MODE_MUX
        agreed_mux, answer_media = negotiate(offer, capable_mux)
        # The answer describes this phone's own negotiated receive sockets.
        entry = self.plan.assignments[session.call_id]["callee"]
        rtp_slot = entry["rtp_slot"]
        rtcp_slot = entry["rtcp_slot"]
        rtp_socket = phone.media_sockets[rtp_slot]
        rtcp_port = (
            rtp_socket.port if agreed_mux
            else phone.media_sockets[rtcp_slot].port
        )
        answer_media = SdpMedia(
            host=self.host,
            rtp_port=rtp_socket.port,
            ssrc=session.ssrc_b,
            rtcp_mux=agreed_mux,
            rtcp_port=rtcp_port,
        )
        session.answer = answer_media
        session.rtcp_mux = agreed_mux
        sdp = build_sdp(
            host=answer_media.host,
            rtp_port=answer_media.rtp_port,
            rtcp_port=answer_media.rtcp_port,
            ssrc=answer_media.ssrc,
            rtcp_mux=agreed_mux,
            session_id=rtp_socket.port,
            username=f"phone-{extension}",
        )
        ok = build_response(
            code=200, reason="OK", request=invite,
            local_host=self.host, local_port=phone.sip_port or 0,
            to_tag=session.to_tag, contact=phone.uri,
            body=sdp, received=addr,
        )
        self._send_sip(phone, ok, session.call_id, addr)

    def _uas_on_bye(
        self, session: CallSession, extension: str,
        bye: SipMessage, addr: tuple[str, int],
    ) -> None:
        phone = self.phones[extension]
        self.trace_sip("received", bye, session.call_id, extension, addr)
        ok = build_response(
            code=200, reason="OK", request=bye,
            local_host=self.host, local_port=phone.sip_port or 0,
            to_tag=session.to_tag, received=addr,
        )
        self._send_sip(phone, ok, session.call_id, addr)
        session.state = "ended"

    # -- per-call signaling --------------------------------------------------
    async def _run_calls(self) -> None:
        await asyncio.gather(*(self._run_one_call(call) for call in self.calls_input))

    async def _run_one_call(self, call: CallInput) -> None:
        session = self.sessions[call.call_id]
        caller = self.phones[call.caller.extension]
        callee = self.phones[call.callee.extension]
        peer = (self.host, callee.sip_port or 0)
        entry = self.plan.assignments[call.call_id]["caller"]
        rtp_socket = caller.media_sockets[entry["rtp_slot"]]
        # The offer layout follows the *negotiated* mode: a mux-capable caller
        # paired with a separate-only callee must offer the two-port layout.
        offer_mux = session.rtcp_mux
        offer_sdp = build_sdp(
            host=self.host,
            rtp_port=rtp_socket.port,
            rtcp_port=(
                rtp_socket.port if offer_mux
                else caller.media_sockets[entry["rtcp_slot"]].port
            ),
            ssrc=session.ssrc_a,
            rtcp_mux=offer_mux,
            session_id=rtp_socket.port,
            username=f"phone-{caller.extension}",
        )
        invite = build_request(
            method="INVITE",
            uri=callee.uri,
            from_uri=caller.uri,
            to_uri=callee.uri,
            call_id=call.call_id,
            cseq=session.cseq,
            contact=caller.uri,
            local_host=self.host,
            local_port=caller.sip_port or 0,
            branch=session.branch,
            from_tag=session.from_tag,
            body=offer_sdp,
        )
        session.state = "inviting"
        self._send_sip(caller, invite, call.call_id, peer)
        # Consume 100 and 180, then the 200.
        for expected in (100, 180, 200):
            message, _ = await self._wait_response(
                call.call_id, caller.extension
            )
            if message.status_code != expected:
                raise MediaProtocolError(
                    f"call {call.call_id}: expected {expected}, got "
                    f"{message.start_line}"
                )
            if expected == 200:
                answer = parse_sdp(message.body)
                session.answer = answer
                session.rtcp_mux = answer.rtcp_mux and offer_mux
        ack = build_request(
            method="ACK",
            uri=callee.uri,
            from_uri=caller.uri,
            to_uri=callee.uri,
            call_id=call.call_id,
            cseq=session.cseq,
            contact=caller.uri,
            local_host=self.host,
            local_port=caller.sip_port or 0,
            branch=new_branch(),
            from_tag=session.from_tag,
            to_tag=session.to_tag,
        )
        self._send_sip(caller, ack, call.call_id, peer)
        session.state = "in_call"
        self._verify_negotiated_addresses(session, call)

    def _verify_negotiated_addresses(self, session: CallSession, call: CallInput) -> None:
        assert self.plan is not None
        for side, ext in (("caller", call.caller.extension),
                          ("callee", call.callee.extension)):
            entry = self.plan.assignments[call.call_id][side]
            phone = self.phones[ext]
            rtp_port = phone.media_sockets[entry["rtp_slot"]].port
            # In mux mode rtp_slot == rtcp_slot, so the same socket serves
            # both protocols; otherwise the RTCP slot is the odd pair member.
            rtcp_port = phone.media_sockets[entry["rtcp_slot"]].port
            media = session.offer if side == "caller" else session.answer
            if media is None or media.rtp_port != rtp_port:
                raise MediaProtocolError(
                    f"call {call.call_id} {side}: negotiated RTP port "
                    f"{media.rtp_port if media else None} does not match the "
                    f"bound port {rtp_port}"
                )
            if media.rtcp_port != rtcp_port:
                raise MediaProtocolError(
                    f"call {call.call_id} {side}: negotiated RTCP port "
                    f"{media.rtcp_port} does not match bound port {rtcp_port}"
                )
        # Same-call receive ports must never overlap.
        caller_entry = self.plan.assignments[call.call_id]["caller"]
        callee_entry = self.plan.assignments[call.call_id]["callee"]
        a_rtp = self.phones[call.caller.extension].media_sockets[caller_entry["rtp_slot"]].port
        b_rtp = self.phones[call.callee.extension].media_sockets[callee_entry["rtp_slot"]].port
        if a_rtp == b_rtp:
            raise MediaProtocolError(
                f"call {call.call_id}: the two ends share RTP port {a_rtp}, "
                "which the rules forbid"
            )
        self.note(f"call {call.call_id}: SDP negotiation verified "
                  f"(rtcp_mux={session.rtcp_mux}, RTP {a_rtp}<->{b_rtp})")

    # -- media phase ---------------------------------------------------------
    def _on_media_datagram(
        self, data: bytes, addr: tuple[str, int], local_port: int | None
    ) -> None:
        # Route by the local socket that received the datagram.
        if local_port is None:
            self.note("media datagram without a known local port ignored")
            return
        try:
            if rtp_mod.is_rtcp(data):
                packet = rtp_mod.parse_rtcp(data)
                ssrc = packet.ssrc
                kind = "rtcp"
            else:
                packet = rtp_mod.parse_rtp(data)
                ssrc = packet.ssrc
                kind = "rtp"
        except ValueError as exc:
            self.note(
                f"malformed media datagram on port {local_port} from {addr} "
                f"ignored: {exc}"
            )
            return
        session, extension = self._route(local_port, addr, ssrc)
        if session is None:
            self.note(
                f"media datagram on port {local_port} from {addr} SSRC {ssrc} "
                "matched no planned flow"
            )
            return
        if kind == "rtcp":
            try:
                self._handle_rtcp(session, extension, data, addr, local_port)
            except ValueError as exc:
                self.note(
                    f"malformed RTCP datagram on port {local_port} from {addr} "
                    f"ignored: {exc}"
                )
            return
        arrival = (
            self._loop.time() if self._loop is not None else 0.0
        )
        stats = session.rtp_stats.setdefault(
            packet.ssrc, rtp_mod.ReceptionStats(ssrc=packet.ssrc)
        )
        stats.observe(packet, arrival)
        self.trace_media(
            direction="received", call_id=session.call_id, extension=extension,
            local=(self.host, local_port), peer=addr, kind="rtp",
            ssrc=packet.ssrc, sequence=packet.sequence,
            payload_len=len(packet.payload),
            extra={"timestamp": packet.timestamp, "payload_type": packet.payload_type},
        )

    def _route(
        self, local_port: int, addr: tuple[str, int], ssrc: int
    ) -> tuple[CallSession | None, str | None]:
        """Attribute a datagram using (local port, source port, SSRC).

        This is the runtime counterpart of the planner's demux check: on a
        shared receive port the source socket and SSRC uniquely identify the
        call; on a dedicated port the local socket alone already does.
        """
        source_port = addr[1]
        for call in self.calls_input:
            session = self.sessions[call.call_id]
            for side in ("caller", "callee"):
                entry = self.plan.assignments[call.call_id][side]
                phone = self.phones[entry["extension"]]
                bound_ports = {b.port for b in phone.media_sockets.values()}
                if local_port not in bound_ports:
                    continue
                peer_side = "callee" if side == "caller" else "caller"
                peer_entry = self.plan.assignments[call.call_id][peer_side]
                peer_phone = self.phones[peer_entry["extension"]]
                peer_ports = {b.port for b in peer_phone.media_sockets.values()}
                expected_ssrc = (
                    session.ssrc_b if side == "caller" else session.ssrc_a
                )
                if source_port in peer_ports and ssrc == expected_ssrc:
                    return session, entry["extension"]
        return None, None

    def _handle_rtcp(
        self, session: CallSession, extension: str, data: bytes,
        addr: tuple[str, int], local_port: int,
    ) -> None:
        packet = rtp_mod.parse_rtcp(data)
        for block in packet.blocks:
            check = {
                "at_seconds": self.relative_now(),
                "extension": extension,
                "reporter_ssrc": packet.ssrc,
                "referenced_ssrc": block.ssrc,
                "fraction_lost": block.fraction_lost,
                "packets_lost": block.packets_lost,
                "highest_sequence": block.highest_sequence,
                "jitter": block.jitter,
                "references_this_call_only": self._ssrc_in_call(session, block.ssrc),
            }
            session.rr_checks.append(check)
        self.trace_media(
            direction="received", call_id=session.call_id, extension=extension,
            local=(self.host, local_port), peer=addr, kind="rtcp-rr",
            ssrc=packet.ssrc, sequence=None, payload_len=len(data),
            extra={"report_blocks": [
                {
                    "ssrc": b.ssrc, "fraction_lost": b.fraction_lost,
                    "packets_lost": b.packets_lost,
                    "highest_sequence": b.highest_sequence, "jitter": b.jitter,
                }
                for b in packet.blocks
            ]},
        )

    def _ssrc_in_call(self, session: CallSession, ssrc: int) -> bool:
        return ssrc in (session.ssrc_a, session.ssrc_b)

    async def _media_phase(self) -> None:
        assert self.plan is not None
        # Every phone sends RTP from its own negotiated receive socket to the
        # peer's negotiated RTP/mux address.
        await asyncio.gather(*(
            self._send_rtp_for_call(call) for call in self.calls_input
        ))
        # Let the last in-flight datagrams land before building RR packets.
        await asyncio.sleep(0.15)
        await asyncio.gather(*(
            self._send_rr_for_call(call) for call in self.calls_input
        ))
        await asyncio.sleep(0.15)

    async def _send_rtp_for_call(self, call: CallInput) -> None:
        session = self.sessions[call.call_id]
        for side, peer_side, ssrc in (
            ("caller", "callee", session.ssrc_a),
            ("callee", "caller", session.ssrc_b),
        ):
            entry = self.plan.assignments[call.call_id][side]
            peer_entry = self.plan.assignments[call.call_id][peer_side]
            phone = self.phones[entry["extension"]]
            socket_ = phone.media_sockets[entry["rtp_slot"]]
            peer_phone = self.phones[peer_entry["extension"]]
            peer_socket = peer_phone.media_sockets[peer_entry["rtp_slot"]]
            peer_addr = (self.host, peer_socket.port)
            timestamp = 0
            for sequence in range(self.rtp_packets):
                packet = rtp_mod.build_rtp(
                    ssrc=ssrc,
                    sequence=sequence,
                    timestamp=timestamp,
                    payload=RTP_PAYLOAD,
                )
                socket_.transport.sendto(packet.to_bytes(), peer_addr)
                self.trace_media(
                    direction="sent", call_id=call.call_id,
                    extension=entry["extension"],
                    local=(self.host, socket_.port), peer=peer_addr,
                    kind="rtp", ssrc=ssrc, sequence=sequence,
                    payload_len=len(packet.payload),
                    extra={"timestamp": timestamp,
                           "payload_type": rtp_mod.RTP_PT_PCMU},
                )
                timestamp += RTP_SAMPLES_PER_PACKET
                await asyncio.sleep(RTP_SPACING_SECONDS)

    async def _send_rr_for_call(self, call: CallInput) -> None:
        session = self.sessions[call.call_id]
        for side, peer_side, reporter_ssrc in (
            ("caller", "callee", session.ssrc_a),
            ("callee", "caller", session.ssrc_b),
        ):
            entry = self.plan.assignments[call.call_id][side]
            peer_entry = self.plan.assignments[call.call_id][peer_side]
            phone = self.phones[entry["extension"]]
            peer_phone = self.phones[peer_entry["extension"]]
            peer_ssrc = (
                session.ssrc_b if side == "caller" else session.ssrc_a
            )
            stats = session.rtp_stats.get(peer_ssrc)
            if stats is None or stats.received == 0:
                raise MediaProtocolError(
                    f"call {call.call_id} {side}: no RTP received from SSRC "
                    f"{peer_ssrc}, cannot build an RTCP RR"
                )
            block = stats.to_rr_block()
            rr = rtp_mod.build_rr(reporter_ssrc=reporter_ssrc, blocks=[block])
            if session.rtcp_mux:
                socket_ = phone.media_sockets[entry["rtp_slot"]]
                peer_socket = peer_phone.media_sockets[peer_entry["rtp_slot"]]
            else:
                socket_ = phone.media_sockets[entry["rtcp_slot"]]
                peer_socket = peer_phone.media_sockets[peer_entry["rtcp_slot"]]
            peer_addr = (self.host, peer_socket.port)
            socket_.transport.sendto(rr.to_bytes(), peer_addr)
            self.trace_media(
                direction="sent", call_id=call.call_id,
                extension=entry["extension"],
                local=(self.host, socket_.port), peer=peer_addr,
                kind="rtcp-rr", ssrc=reporter_ssrc, sequence=None,
                payload_len=len(rr.to_bytes()),
                extra={"report_blocks": [{
                    "ssrc": block.ssrc,
                    "fraction_lost": block.fraction_lost,
                    "packets_lost": block.packets_lost,
                    "highest_sequence": block.highest_sequence,
                    "jitter": block.jitter,
                }]},
            )

    # -- teardown ------------------------------------------------------------
    async def _teardown_calls(self) -> None:
        for call in self.calls_input:
            await self._bye_for_call(call)

    async def _bye_for_call(self, call: CallInput) -> None:
        session = self.sessions[call.call_id]
        caller = self.phones[call.caller.extension]
        callee = self.phones[call.callee.extension]
        bye = build_request(
            method="BYE",
            uri=callee.uri,
            from_uri=caller.uri,
            to_uri=callee.uri,
            call_id=call.call_id,
            cseq=session.cseq + 1,
            contact=None,
            local_host=self.host,
            local_port=caller.sip_port or 0,
            branch=new_branch(),
            from_tag=session.from_tag,
            to_tag=session.to_tag,
        )
        peer = (self.host, callee.sip_port or 0)
        self._send_sip(caller, bye, call.call_id, peer)
        message, _ = await self._wait_response(call.call_id, caller.extension)
        if message.status_code != 200:
            raise MediaProtocolError(
                f"call {call.call_id}: BYE got {message.start_line}"
            )

    # -- report --------------------------------------------------------------
    async def stop(self) -> None:
        """Release sockets/transports if a batch is shut down mid-flight."""
        if self.binder is not None:
            self._peak_ports = len(self.binder.slot_ports)
            self.binder.close_all()
        for phone in self.phones.values():
            phone.close()

    def _negotiated_view(self, call: CallInput, side: str) -> dict:
        entry = self.plan.assignments[call.call_id][side]
        phone = self.phones.get(entry["extension"])
        if phone is None or entry["rtp_slot"] not in phone.media_sockets:
            # Bind stage failed: report the planned abstract slots only.
            return {
                "extension": entry["extension"],
                "side": side,
                "host": self.host,
                "rtp_receive": None,
                "rtcp_receive": None,
                "rtcp_mux": entry["rtcp_mux"],
                "ssrc": entry["ssrc"],
                "planned_rtp_slot": entry["rtp_slot"],
                "planned_rtcp_slot": entry["rtcp_slot"],
            }
        rtp_port = phone.media_sockets[entry["rtp_slot"]].port
        rtcp_port = phone.media_sockets[entry["rtcp_slot"]].port
        return {
            "extension": entry["extension"],
            "side": side,
            "host": self.host,
            "rtp_receive": f"{self.host}:{rtp_port}",
            "rtcp_receive": f"{self.host}:{rtcp_port}",
            "rtcp_mux": entry["rtcp_mux"],
            "ssrc": entry["ssrc"],
        }

    def snapshot(self) -> dict:
        if self.plan is None:
            # Rejected at the planning stage: no phones, sockets or sessions
            # exist, but still describe each call's intended participants.
            calls_view = [
                {
                    "call_id": call.call_id,
                    "state": "rejected",
                    "rtcp_mux": None,
                    "negotiated": {
                        "caller": {
                            "extension": call.caller.extension,
                            "side": "caller", "rtp_receive": None,
                            "rtcp_receive": None, "rtcp_mux": None,
                            "ssrc": call.caller.ssrc,
                        },
                        "callee": {
                            "extension": call.callee.extension,
                            "side": "callee", "rtp_receive": None,
                            "rtcp_receive": None, "rtcp_mux": None,
                            "ssrc": call.callee.ssrc,
                        },
                    },
                    "rtp_received_by_ssrc": {},
                    "rtcp_reports": [],
                    "signaling": [],
                    "media_records": [],
                }
                for call in self.calls_input
            ]
            return {
                "batch_id": self.batch_id,
                "status": self.status,
                "feasible": self.feasible,
                "failure": self.failure,
                "created_at": self.created_at.isoformat(),
                "elapsed_seconds": self.relative_now(),
                "host": self.host,
                "budget_ports": self.budget,
                "distinct_media_ports_planned": 0,
                "media_port_peak": 0,
                "plan": None,
                "calls": calls_view,
                "notes": list(self.notes),
            }
        calls_view = []
        for call in self.calls_input:
            session = self.sessions.get(call.call_id)
            rtp_received = {
                str(ssrc): {
                    "received": stats.received,
                    "expected": stats.expected,
                    "fraction_lost": stats.fraction_lost(),
                    "packets_lost": stats.packets_lost(),
                    "highest_sequence": max(0, stats.highest_sequence),
                    "jitter": stats.jitter,
                    "payload_bytes": stats.payload_bytes,
                }
                for ssrc, stats in (session.rtp_stats.items() if session else [])
            }
            calls_view.append({
                "call_id": call.call_id,
                "state": session.state if session else "scheduled",
                "rtcp_mux": self.plan.negotiated_mux[call.call_id],
                "negotiated": {
                    "caller": self._negotiated_view(call, "caller"),
                    "callee": self._negotiated_view(call, "callee"),
                },
                "rtp_received_by_ssrc": rtp_received,
                "rtcp_reports": list(session.rr_checks) if session else [],
                "signaling": list(session.signaling) if session else [],
                "media_records": list(session.media_records) if session else [],
            })
        peak = self._peak_ports
        return {
            "batch_id": self.batch_id,
            "status": self.status,
            "feasible": self.feasible,
            "failure": self.failure,
            "created_at": self.created_at.isoformat(),
            "elapsed_seconds": self.relative_now(),
            "host": self.host,
            "budget_ports": self.budget,
            "distinct_media_ports_planned": self.plan.distinct_port_count,
            "media_port_peak": peak,
            "plan": self.plan.as_dict(),
            "calls": calls_view,
            "notes": list(self.notes),
        }
