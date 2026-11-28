import pytest

from app.media_planner import (
    CallInput,
    MediaPlanInfeasible,
    PhoneInput,
    plan_media,
)
from app.sdp import MODE_MUX, MODE_SEPARATE


def phone(extension: str, mode: str = MODE_MUX, ssrc: int = 100) -> PhoneInput:
    return PhoneInput(extension=extension, port_mode=mode, ssrc=ssrc)


def call(cid: str, a: str, b: str, *, ma=MODE_MUX, mb=MODE_MUX,
         sa: int = 111, sb: int = 222) -> CallInput:
    return CallInput(cid, phone(a, ma, sa), phone(b, mb, sb))


def test_single_mux_call_needs_two_ports() -> None:
    plan = plan_media([call("c1", "A1", "B1")], budget=2)
    assert plan.distinct_port_count == 2
    assert plan.negotiated_mux == {"c1": True}
    entry = plan.assignments["c1"]["caller"]
    assert entry["rtp_slot"] == entry["rtcp_slot"]


def test_single_separate_call_needs_four_ports_in_pairs() -> None:
    plan = plan_media(
        [call("c1", "A1", "B1", ma=MODE_SEPARATE, mb=MODE_SEPARATE)], budget=4
    )
    assert plan.distinct_port_count == 4
    for side in ("caller", "callee"):
        entry = plan.assignments["c1"][side]
        assert entry["rtcp_slot"] == entry["rtp_slot"] + 1


def test_budget_shortfall_is_rejected_with_minimum() -> None:
    with pytest.raises(MediaPlanInfeasible) as exc:
        plan_media(
            [call("c1", "A1", "B1", ma=MODE_SEPARATE, mb=MODE_SEPARATE)],
            budget=3,
        )
    detail = exc.value.as_dict()
    assert detail["feasible"] is False
    assert detail["minimum_required_ports"] == 4
    assert detail["budget_ports"] == 3


def test_distinct_ssrcs_allow_full_sharing() -> None:
    plan = plan_media(
        [call("c1", "A1", "B1"), call("c2", "A2", "B2", sa=333, sb=444)],
        budget=4,
    )
    # One shared mux port per side.
    assert plan.distinct_port_count == 2
    assert all(group.shared for group in plan.groups)


def test_same_caller_ssrc_forces_dedicated_sender_ports() -> None:
    # Both callers use SSRC 111; a shared caller port would make their flows
    # indistinguishable on the callee's shared socket (same source port+SSRC).
    plan = plan_media(
        [call("c1", "A1", "B1"), call("c2", "A2", "B2", sb=444)], budget=3
    )
    assert plan.distinct_port_count == 3
    caller_group = next(g for g in plan.groups if g.side == "caller")
    assert caller_group.shared is False
    with pytest.raises(MediaPlanInfeasible):
        plan_media(
            [call("c1", "A1", "B1"), call("c2", "A2", "B2", sb=444)], budget=2
        )


def test_same_callee_ssrc_also_needs_a_third_port() -> None:
    plan = plan_media(
        [call("c1", "A1", "B1", sb=222), call("c2", "A2", "B2", sa=333, sb=222)],
        budget=3,
    )
    assert plan.distinct_port_count == 3


def test_mux_offer_to_separate_answerer_falls_back() -> None:
    plan = plan_media(
        [call("c1", "A1", "B1", ma=MODE_MUX, mb=MODE_SEPARATE)], budget=4
    )
    assert plan.negotiated_mux == {"c1": False}
    assert plan.distinct_port_count == 4
    entry = plan.assignments["c1"]["caller"]
    # The mux-capable caller still gets a real even/odd pair in fallback.
    assert entry["rtcp_slot"] == entry["rtp_slot"] + 1


def test_separate_calls_share_four_ports_with_distinct_ssrcs() -> None:
    plan = plan_media(
        [
            call("c1", "A1", "B1", ma=MODE_SEPARATE, mb=MODE_SEPARATE),
            call("c2", "A2", "B2", ma=MODE_SEPARATE, mb=MODE_SEPARATE,
                 sa=333, sb=444),
        ],
        budget=4,
    )
    assert plan.distinct_port_count == 4
    assert all(g.shared for g in plan.groups)


def test_mixed_mux_and_separate_groups_never_share_ports() -> None:
    plan = plan_media(
        [
            call("m1", "A1", "B1"),
            call("s1", "A2", "B2", ma=MODE_SEPARATE, mb=MODE_SEPARATE,
                 sa=333, sb=444),
        ],
        budget=6,
    )
    # 2 mux ports + 4 separate ports, and the group layouts stay disjoint.
    assert plan.distinct_port_count == 6
    kinds = {(g.side, g.layout) for g in plan.groups}
    assert ("caller", "mux") in kinds and ("caller", "separate") in kinds


def test_receive_ports_of_one_call_never_overlap() -> None:
    plan = plan_media(
        [
            call("c1", "A1", "B1"),
            call("c2", "A2", "B2", sa=333, sb=444),
        ],
        budget=4,
    )
    for call_id, sides in plan.assignments.items():
        caller = sides["caller"]
        callee = sides["callee"]
        caller_ports = {caller["rtp_slot"], caller["rtcp_slot"]}
        callee_ports = {callee["rtp_slot"], callee["rtcp_slot"]}
        assert caller_ports.isdisjoint(callee_ports)


def test_dedicated_separate_groups_never_collide_across_phones() -> None:
    # Identical SSRCs on every side force the sender side to dedicated pairs.
    calls = [
        call(f"c{i}", f"A{i}", f"B{i}",
             ma=MODE_SEPARATE, mb=MODE_SEPARATE, sa=111, sb=222)
        for i in range(1, 4)
    ]
    plan = plan_media(calls, budget=12)
    distinct_slots: set[int] = set()
    for sides in plan.assignments.values():
        for entry in sides.values():
            # Every separate pair keeps RTCP exactly one above RTP.
            assert entry["rtcp_slot"] == entry["rtp_slot"] + 1
            distinct_slots.add(entry["rtp_slot"])
            distinct_slots.add(entry["rtcp_slot"])
    assert len(distinct_slots) == plan.distinct_port_count
    # The caller side must be dedicated (three disjoint RTP/RTCP pairs).
    caller_group = next(g for g in plan.groups if g.side == "caller")
    assert caller_group.shared is False
    assert caller_group.port_count == 6


def test_validation_rejects_bad_inputs() -> None:
    with pytest.raises(MediaPlanInfeasible):
        plan_media([call("c1", "A1", "B1", ma="weird")], budget=4)
    with pytest.raises(MediaPlanInfeasible):
        plan_media([call("c1", "A1", "B1", sa=5, sb=5)], budget=4)
    with pytest.raises(MediaPlanInfeasible):
        plan_media([call("c1", "A1", "B1"), call("c1", "A2", "B2")], budget=4)
    with pytest.raises(MediaPlanInfeasible):
        plan_media([call("c1", "A1", "B1"), call("c2", "A1", "B2")], budget=4)
