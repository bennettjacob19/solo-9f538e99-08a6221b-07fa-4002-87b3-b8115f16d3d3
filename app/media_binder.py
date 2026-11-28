"""Bind the abstract media plan onto real UDP sockets within a port range.

The planner works in abstract slot numbers; this binder maps each slot to a
concrete host port and actually binds it, proving the batch fits the host as
well as the budget.

* ``mux`` slots bind a single free UDP port.
* ``separate`` RTP slots bind an RTP/RTCP pair atomically: RTP on the chosen
  (even) port and RTCP on port + 1, per RFC 3550.
* SIP signaling sockets bind ephemeral ports elsewhere and are never counted.

Binding failure aborts the whole batch before any SIP or media packet is
sent: every socket acquired so far is released and the cause is reported.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .media_planner import MediaPlan, PortGroup

DEFAULT_PORT_LOW = 30000
DEFAULT_PORT_HIGH = 39999
MAX_BIND_ATTEMPTS = 512


class PortBindError(RuntimeError):
    def __init__(self, reason: str, *, detail: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}

    def as_dict(self) -> dict:
        return {"feasible": False, "stage": "bind", "reason": self.reason,
                **self.detail}


@dataclass
class BoundSocket:
    slot: int
    port: int
    side: str
    kind: str  # "rtp" | "rtcp" | "mux"
    transport: asyncio.DatagramTransport
    shared: bool
    extensions: list[str]
    protocol: "_CollectProtocol | None" = None

    def close(self) -> None:
        self.transport.close()


class _CollectProtocol(asyncio.DatagramProtocol):
    """One protocol instance per bound socket; remembers its local port."""

    def __init__(self, on_datagram) -> None:
        self._on_datagram = on_datagram
        self.local_port: int | None = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        sockname = transport.get_extra_info("sockname")
        if sockname:
            self.local_port = sockname[1]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._on_datagram(data, addr, self.local_port)

    def error_received(self, exc: Exception) -> None:  # pragma: no cover - ICMP noise
        pass


class MediaBinder:
    def __init__(
        self,
        plan: MediaPlan,
        host: str,
        *,
        port_low: int = DEFAULT_PORT_LOW,
        port_high: int = DEFAULT_PORT_HIGH,
        on_datagram=None,
    ) -> None:
        self.plan = plan
        self.host = host
        self.port_low = port_low
        self.port_high = port_high
        self._on_datagram = on_datagram or (lambda data, addr, local_port: None)
        self.bound: list[BoundSocket] = []
        self.slot_ports: dict[int, int] = {}
        self._used_ports: set[int] = set()

    async def bind_all(self) -> list[BoundSocket]:
        try:
            for group in self.plan.groups:
                await self._bind_group(group)
            self._verify_pair_integrity()
        except PortBindError:
            self.close_all()
            raise
        return self.bound

    def close_all(self) -> None:
        for item in self.bound:
            try:
                item.close()
            except RuntimeError:
                # Transport may already be closed by a previous shutdown.
                pass
        self.bound.clear()
        self.slot_ports.clear()
        self._used_ports.clear()

    async def _bind_group(self, group: PortGroup) -> None:
        # One slot set per phone for dedicated groups; one set for a shared
        # group (every phone in the group maps to the same slots).
        entries = self._entries_for(group)
        seen_slots: set[int] = set()
        for entry in entries:
            rtp_slot = entry["rtp_slot"]
            if rtp_slot in seen_slots:
                continue
            seen_slots.add(rtp_slot)
            if group.layout == "mux":
                port = await self._bind_single(group, rtp_slot, kind="mux")
                group.ports.append(port)
            else:
                rtp_port, rtcp_port = await self._bind_pair(group, rtp_slot)
                group.ports.extend((rtp_port, rtcp_port))

    def _entries_for(self, group: PortGroup) -> list[dict]:
        result = []
        for call in self.plan.calls:
            for side in ("caller", "callee"):
                entry = self.plan.assignments[call.call_id][side]
                if entry["side"] == group.side and entry["layout"] == group.layout:
                    result.append(entry)
        return result

    async def _open(self, loop: asyncio.AbstractEventLoop, port: int):
        protocol = _CollectProtocol(self._on_datagram)
        transport, _ = await loop.create_datagram_endpoint(
            lambda: protocol,
            local_addr=(self.host, port),
            allow_broadcast=False,
        )
        return transport, protocol

    def _register(
        self, group: PortGroup, slot: int, port: int,
        transport: asyncio.DatagramTransport, kind: str,
        protocol: "_CollectProtocol",
    ) -> None:
        self.bound.append(BoundSocket(
            slot=slot, port=port, side=group.side, kind=kind,
            transport=transport, shared=group.shared,
            extensions=list(group.extensions), protocol=protocol,
        ))
        self.slot_ports[slot] = port
        self._used_ports.add(port)

    async def _bind_single(self, group: PortGroup, slot: int, *, kind: str) -> int:
        loop = asyncio.get_running_loop()
        last_error: str | None = None
        for candidate in self._single_candidates():
            try:
                transport, protocol = await self._open(loop, candidate)
            except OSError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue
            port = transport.get_extra_info("sockname")[1]
            self._register(group, slot, port, transport, kind, protocol)
            return port
        raise PortBindError(
            f"could not bind a free UDP {kind} port for {group.side} "
            f"slot {slot} within {self.port_low}-{self.port_high}",
            detail={
                "slot": slot, "side": group.side, "kind": kind,
                "port_low": self.port_low, "port_high": self.port_high,
                "last_error": last_error,
                "already_bound_ports": sorted(self._used_ports),
            },
        )

    async def _bind_pair(
        self, group: PortGroup, rtp_slot: int
    ) -> tuple[int, int]:
        loop = asyncio.get_running_loop()
        last_error: str | None = None
        for even in self._pair_candidates():
            try:
                rtp_transport, rtp_proto = await self._open(loop, even)
                try:
                    rtcp_transport, rtcp_proto = await self._open(loop, even + 1)
                except OSError as exc:
                    rtp_transport.close()
                    last_error = f"RTCP pair member: {type(exc).__name__}: {exc}"
                    continue
            except OSError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                continue
            rtp_port = rtp_transport.get_extra_info("sockname")[1]
            rtcp_port = rtcp_transport.get_extra_info("sockname")[1]
            self._register(group, rtp_slot, rtp_port, rtp_transport,
                           "rtp", rtp_proto)
            self._register(group, rtp_slot + 1, rtcp_port, rtcp_transport,
                           "rtcp", rtcp_proto)
            return rtp_port, rtcp_port
        raise PortBindError(
            f"could not bind a free RTP/RTCP pair for {group.side} "
            f"slot {rtp_slot} within {self.port_low}-{self.port_high} "
            f"after {MAX_BIND_ATTEMPTS} attempts",
            detail={
                "rtp_slot": rtp_slot, "side": group.side,
                "port_low": self.port_low, "port_high": self.port_high,
                "last_error": last_error,
                "already_bound_ports": sorted(self._used_ports),
            },
        )

    def _single_candidates(self):
        for port in range(self.port_low, self.port_high + 1)[:MAX_BIND_ATTEMPTS]:
            if port not in self._used_ports:
                yield port

    def _pair_candidates(self):
        start = self.port_low + (self.port_low & 1)  # first even port
        for even in range(start, self.port_high - 1, 2)[:MAX_BIND_ATTEMPTS]:
            if even not in self._used_ports and even + 1 not in self._used_ports:
                yield even

    def _verify_pair_integrity(self) -> None:
        for call in self.plan.calls:
            for side in ("caller", "callee"):
                entry = self.plan.assignments[call.call_id][side]
                if entry["rtcp_mux"]:
                    continue
                rtp_port = self.slot_ports[entry["rtp_slot"]]
                rtcp_port = self.slot_ports[entry["rtcp_slot"]]
                if rtcp_port != rtp_port + 1:  # pragma: no cover - defensive
                    raise PortBindError(
                        "RTCP port is not RTP port + 1",
                        detail={
                            "extension": entry["extension"],
                            "rtp_port": rtp_port,
                            "rtcp_port": rtcp_port,
                        },
                    )
