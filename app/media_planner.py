"""Port-budget planning for one media acceptance batch.

The batch describes 1..N calls; every phone in a call either supports only
separate RTP/RTCP ports (``separate``: an even RTP port plus the next odd RTCP
port, RFC 3550) or also supports RTP/RTCP multiplexing (``mux``: one port,
RFC 5761).  RTCP-mux is enabled for a call only when **both** phones offer it.

Sharing rules that this planner enforces:

1. The receive ports of the two phones in one call never overlap.
2. Same-side, same-kind ports may be shared across calls: every caller-side
   socket may reuse one port (or one RTP/RTCP pair), and likewise for the
   callee side.  ``mux`` and ``separate`` layouts never share ports with each
   other.
3. A shared port must still let every packet be attributed to one call by the
   tuple (source IP, source port, SSRC).  Two flows are indistinguishable on a
   shared socket exactly when their remote source socket and SSRC are both
   identical.  On loopback the source IP is always the same, so the planner
   checks (source port, SSRC).
4. The number of distinct UDP media ports bound at once must stay within the
   batch budget.  SIP signaling sockets are not media ports and are excluded.

A *port group* is the set of sockets one side uses for one negotiated layout:

* a mux group owns one socket per phone when dedicated, or one shared socket;
* a separate group owns one RTP/RTCP pair per phone when dedicated, or one
  shared pair.

The search space is tiny (one shared/dedicated choice per side group), so we
enumerate every combination, verify the demultiplexing keys and keep the
minimum-port feasible plan.  When nothing fits the budget we report the
provably smallest feasible count and never proceed to media.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .sdp import MODE_MUX, MODE_SEPARATE

MAX_CALLS = 6
MIN_CALLS = 1


class MediaPlanInfeasible(ValueError):
    def __init__(self, reason: str, *, detail: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}

    def as_dict(self) -> dict:
        return {"feasible": False, "reason": self.reason, **self.detail}


@dataclass(frozen=True)
class PhoneInput:
    extension: str
    port_mode: str  # "separate" | "mux"
    ssrc: int


@dataclass(frozen=True)
class CallInput:
    call_id: str
    caller: PhoneInput
    callee: PhoneInput


@dataclass(frozen=True)
class Flow:
    """One media flow landing on a receiver socket of one call leg."""

    call_id: str
    receiver_extension: str
    receiver_side: str  # "caller" | "callee"
    receiver_kind: str  # "rtp" | "rtcp" | "mux"
    sender_extension: str
    sender_side: str
    sender_kind: str
    ssrc: int


@dataclass
class PortGroup:
    """Sockets owned by one side for one negotiated port layout."""

    side: str
    layout: str  # "mux" | "separate"
    shared: bool
    extensions: list[str] = field(default_factory=list)
    # Abstract base slot and concrete bound ports, filled in later stages.
    base_slot: int = 0
    ports: list[int] = field(default_factory=list)

    @property
    def port_count(self) -> int:
        if not self.extensions:
            return 0
        phones = len(self.extensions)
        if self.shared:
            return 1 if self.layout == "mux" else 2
        return phones if self.layout == "mux" else 2 * phones

    def rtp_slot_for(self, extension: str) -> int:
        if self.layout == "mux":
            return self.base_slot if self.shared else (
                self.base_slot + self.extensions.index(extension)
            )
        if self.shared:
            return self.base_slot
        return self.base_slot + 2 * self.extensions.index(extension)

    def rtcp_slot_for(self, extension: str) -> int:
        rtp = self.rtp_slot_for(extension)
        return rtp if self.layout == "mux" else rtp + 1


@dataclass
class MediaPlan:
    calls: tuple[CallInput, ...]
    budget: int
    negotiated_mux: dict[str, bool]
    groups: list[PortGroup]
    assignments: dict[str, dict[str, dict]]
    distinct_port_count: int

    def as_dict(self) -> dict:
        return {
            "feasible": True,
            "budget_ports": self.budget,
            "distinct_media_ports": self.distinct_port_count,
            "negotiated_mux": dict(self.negotiated_mux),
            "groups": [
                {
                    "side": group.side,
                    "layout": group.layout,
                    "shared": group.shared,
                    "extensions": list(group.extensions),
                    "planned_port_count": group.port_count,
                    "bound_ports": list(group.ports),
                }
                for group in self.groups
            ],
            "calls": [
                {
                    "call_id": call.call_id,
                    "rtcp_mux": self.negotiated_mux[call.call_id],
                    "caller": self.assignments[call.call_id]["caller"],
                    "callee": self.assignments[call.call_id]["callee"],
                }
                for call in self.calls
            ],
        }


def _validate(calls: list[CallInput], budget: int) -> None:
    if not (MIN_CALLS <= len(calls) <= MAX_CALLS):
        raise MediaPlanInfeasible(
            f"a batch needs between {MIN_CALLS} and {MAX_CALLS} calls, "
            f"got {len(calls)}",
            detail={"calls": len(calls)},
        )
    if budget <= 0:
        raise MediaPlanInfeasible(
            "media port budget must be positive", detail={"budget": budget}
        )
    seen_ids: set[str] = set()
    seen_extensions: set[str] = set()
    for call in calls:
        if call.call_id in seen_ids:
            raise MediaPlanInfeasible(
                f"call_id must be unique, duplicated {call.call_id!r}",
                detail={"call_id": call.call_id},
            )
        seen_ids.add(call.call_id)
        for phone in (call.caller, call.callee):
            if phone.port_mode not in (MODE_SEPARATE, MODE_MUX):
                raise MediaPlanInfeasible(
                    f"extension {phone.extension}: port_mode must be "
                    f"{MODE_SEPARATE!r} or {MODE_MUX!r}",
                    detail={"extension": phone.extension,
                            "port_mode": phone.port_mode},
                )
            if not 0 <= phone.ssrc <= 0xFFFFFFFF:
                raise MediaPlanInfeasible(
                    f"extension {phone.extension}: SSRC must be an unsigned "
                    "32-bit integer",
                    detail={"extension": phone.extension, "ssrc": phone.ssrc},
                )
            if phone.extension in seen_extensions:
                raise MediaPlanInfeasible(
                    f"extension numbers must be unique within a batch, "
                    f"duplicated {phone.extension!r}",
                    detail={"extension": phone.extension},
                )
            seen_extensions.add(phone.extension)
        if call.caller.ssrc == call.callee.ssrc:
            raise MediaPlanInfeasible(
                f"call {call.call_id}: the two ends must not pick the same "
                "SSRC within one call (a receiver could not label its streams)",
                detail={"call_id": call.call_id, "ssrc": call.caller.ssrc},
            )


def _build_groups(calls: list[CallInput], mux: dict[str, bool]) -> list[PortGroup]:
    groups: dict[tuple[str, str], PortGroup] = {}

    def group_for(side: str, layout: str) -> PortGroup:
        key = (side, layout)
        if key not in groups:
            groups[key] = PortGroup(side=side, layout=layout, shared=True)
        return groups[key]

    for call in calls:
        for side, phone in (("caller", call.caller), ("callee", call.callee)):
            layout = "mux" if mux[call.call_id] else "separate"
            group_for(side, layout).extensions.append(phone.extension)
    ordered: list[PortGroup] = []
    for side in ("caller", "callee"):
        if (side, "mux") in groups:
            ordered.append(groups[(side, "mux")])
        if (side, "separate") in groups:
            ordered.append(groups[(side, "separate")])
    return ordered


def _flows_for(calls: list[CallInput], mux: dict[str, bool]) -> list[Flow]:
    """All flows each receiver socket will see, with their demux keys."""
    flows: list[Flow] = []
    for call in calls:
        if mux[call.call_id]:
            flows.append(
                Flow(call.call_id, call.caller.extension, "caller", "mux",
                     call.callee.extension, "callee", "mux", call.callee.ssrc)
            )
            flows.append(
                Flow(call.call_id, call.callee.extension, "callee", "mux",
                     call.caller.extension, "caller", "mux", call.caller.ssrc)
            )
        else:
            flows.extend([
                Flow(call.call_id, call.caller.extension, "caller", "rtp",
                     call.callee.extension, "callee", "rtp", call.callee.ssrc),
                Flow(call.call_id, call.caller.extension, "caller", "rtcp",
                     call.callee.extension, "callee", "rtcp", call.callee.ssrc),
                Flow(call.call_id, call.callee.extension, "callee", "rtp",
                     call.caller.extension, "caller", "rtp", call.caller.ssrc),
                Flow(call.call_id, call.callee.extension, "callee", "rtcp",
                     call.caller.extension, "caller", "rtcp", call.caller.ssrc),
            ])
    return flows


def _group_of(groups: list[PortGroup], side: str, kind: str) -> PortGroup:
    layout = "mux" if kind == "mux" else "separate"
    return next(g for g in groups if g.side == side and g.layout == layout)


def _sender_slot(group: PortGroup, extension: str, kind: str) -> int:
    if kind == "mux":
        return group.rtp_slot_for(extension)
    if kind == "rtp":
        return group.rtp_slot_for(extension)
    return group.rtcp_slot_for(extension)


def _demux_ok(groups: list[PortGroup], flows: list[Flow]) -> tuple[bool, str | None]:
    """Check (source slot, SSRC) uniqueness on every shared receiver socket."""
    seen: dict[tuple[str, int], set[tuple[int, int]]] = {}
    for flow in flows:
        receiver_group = _group_of(
            groups, flow.receiver_side, flow.receiver_kind
        )
        if not receiver_group.shared:
            continue
        receiver_slot = _sender_slot(
            receiver_group, flow.receiver_extension, flow.receiver_kind
        )
        sender_group = _group_of(groups, flow.sender_side, flow.sender_kind)
        source_slot = _sender_slot(
            sender_group, flow.sender_extension, flow.sender_kind
        )
        key = (source_slot, flow.ssrc)
        bucket = seen.setdefault(
            (receiver_group.side, receiver_slot), set()
        )
        if key in bucket:
            return False, (
                f"shared {receiver_group.side} {flow.receiver_kind} port "
                "cannot tell calls apart: duplicate source key "
                f"(source_slot={source_slot}, ssrc={flow.ssrc})"
            )
        bucket.add(key)
    return True, None


def plan_media(calls: list[CallInput], budget: int) -> MediaPlan:
    """Return the minimum-port compliant plan or raise MediaPlanInfeasible."""
    _validate(calls, budget)

    mux = {
        call.call_id: call.caller.port_mode == MODE_MUX
        and call.callee.port_mode == MODE_MUX
        for call in calls
    }
    prototype = _build_groups(calls, mux)
    flows = _flows_for(calls, mux)

    best: MediaPlan | None = None
    best_reason = ""
    # Each port group is either shared or dedicated (one socket/pair per phone).
    for mask in range(1 << len(prototype)):
        trial = [
            PortGroup(
                side=group.side,
                layout=group.layout,
                shared=not bool(mask & (1 << idx)),
                extensions=list(group.extensions),
            )
            for idx, group in enumerate(prototype)
        ]
        cursor = 0
        for group in trial:
            group.base_slot = cursor
            cursor += group.port_count
        total = cursor
        if best is not None and total >= best.distinct_port_count:
            continue
        ok, reason = _demux_ok(trial, flows)
        if not ok:
            best_reason = reason or "demultiplexing keys collide"
            continue
        plan = _materialize(trial, calls, mux, total, budget)
        if best is None or total < best.distinct_port_count:
            best = plan

    if best is None:
        raise MediaPlanInfeasible(
            "no compliant port assignment exists: " + best_reason,
            detail={"budget_ports": budget},
        )
    if best.distinct_port_count > budget:
        raise MediaPlanInfeasible(
            f"budget of {budget} media port(s) is too small: the smallest "
            f"compliant assignment needs {best.distinct_port_count} port(s)",
            detail={
                "budget_ports": budget,
                "minimum_required_ports": best.distinct_port_count,
            },
        )
    return best


def _materialize(
    groups: list[PortGroup],
    calls: list[CallInput],
    mux: dict[str, bool],
    total: int,
    budget: int,
) -> MediaPlan:
    assignments: dict[str, dict[str, dict]] = {}
    for call in calls:
        assignments[call.call_id] = {"caller": {}, "callee": {}}
        for side, phone in (("caller", call.caller), ("callee", call.callee)):
            layout = "mux" if mux[call.call_id] else "separate"
            group = next(
                g for g in groups
                if g.side == side and g.layout == layout
            )
            rtp_slot = group.rtp_slot_for(phone.extension)
            rtcp_slot = group.rtcp_slot_for(phone.extension)
            assignments[call.call_id][side] = {
                "extension": phone.extension,
                "port_mode": phone.port_mode,
                "rtcp_mux": mux[call.call_id],
                "ssrc": phone.ssrc,
                "rtp_slot": rtp_slot,
                "rtcp_slot": rtcp_slot,
                "side": side,
                "layout": layout,
            }
    return MediaPlan(
        calls=tuple(calls),
        budget=budget,
        negotiated_mux=mux,
        groups=groups,
        assignments=assignments,
        distinct_port_count=total,
    )
