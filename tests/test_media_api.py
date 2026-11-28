import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app

pytestmark = pytest.mark.asyncio


def mux_payload(budget: int = 3, same_ssrc: bool = True) -> dict:
    second_caller_ssrc = 111111 if same_ssrc else 555555
    return {
        "calls": [
            {
                "call_id": "call-1",
                "caller": {"extension": "A1", "port_mode": "mux", "ssrc": 111111},
                "callee": {"extension": "B1", "port_mode": "mux", "ssrc": 222222},
            },
            {
                "call_id": "call-2",
                "caller": {"extension": "A2", "port_mode": "mux",
                           "ssrc": second_caller_ssrc},
                "callee": {"extension": "B2", "port_mode": "mux", "ssrc": 333333},
            },
        ],
        "media_port_budget": budget,
        "rtp_packets": 3,
    }


async def client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_media_docs_include_new_endpoints() -> None:
    async with await client() as http:
        schema = (await http.get("/openapi.json")).json()
        paths = schema["paths"]
        assert "/api/media/plan" in paths
        assert "/api/media/batches" in paths
        assert "/api/media/batches/{batch_id}" in paths


async def test_plan_endpoint_reports_minimum_ports_without_sending() -> None:
    async with await client() as http:
        ok = await http.post("/api/media/plan", json=mux_payload(budget=3))
        assert ok.status_code == 200
        body = ok.json()
        assert body["feasible"] is True
        assert body["distinct_media_ports"] == 3
        rejected = await http.post("/api/media/plan", json=mux_payload(budget=2))
        assert rejected.status_code == 200  # plan endpoint never raises
        assert rejected.json()["feasible"] is False
        assert rejected.json()["minimum_required_ports"] == 3


async def test_full_batch_runs_real_media_and_returns_trace() -> None:
    async with await client() as http:
        resp = await http.post("/api/media/batches", json=mux_payload(budget=3))
        assert resp.status_code == 201
        body = resp.json()
        assert body["status"] == "completed"
        assert body["media_port_peak"] == 3
        for call in body["calls"]:
            assert call["rtcp_mux"] is True
            for stats in call["rtp_received_by_ssrc"].values():
                assert stats["received"] == 3
            assert len(call["rtcp_reports"]) == 2
            assert all(
                rr["references_this_call_only"] for rr in call["rtcp_reports"]
            )
        # Stored and retrievable by id.
        batch_id = body["batch_id"]
        fetched = (await http.get(f"/api/media/batches/{batch_id}")).json()
        assert fetched["batch_id"] == batch_id
        assert (await http.get("/api/media/batches/nope")).status_code == 404


async def test_infeasible_batch_is_422_and_sends_no_media() -> None:
    async with await client() as http:
        resp = await http.post("/api/media/batches", json=mux_payload(budget=2))
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["feasible"] is False
        assert detail["minimum_required_ports"] == 3


async def test_request_validation_duplicate_extension_and_ssrc() -> None:
    async with await client() as http:
        bad = {
            "calls": [
                {
                    "call_id": "c1",
                    "caller": {"extension": "A1", "port_mode": "mux", "ssrc": 7},
                    "callee": {"extension": "A1", "port_mode": "mux", "ssrc": 8},
                }
            ],
            "media_port_budget": 2,
        }
        assert (await http.post("/api/media/batches", json=bad)).status_code == 422
        same_ssrc = {
            "calls": [
                {
                    "call_id": "c1",
                    "caller": {"extension": "A1", "port_mode": "mux", "ssrc": 7},
                    "callee": {"extension": "B1", "port_mode": "mux", "ssrc": 7},
                }
            ],
            "media_port_budget": 2,
        }
        assert (
            await http.post("/api/media/batches", json=same_ssrc)
        ).status_code == 422


async def test_separate_mode_batch_uses_four_ports() -> None:
    payload = {
        "calls": [
            {
                "call_id": "c1",
                "caller": {"extension": "A1", "port_mode": "separate", "ssrc": 111},
                "callee": {"extension": "B1", "port_mode": "separate", "ssrc": 222},
            }
        ],
        "media_port_budget": 4,
        "rtp_packets": 2,
    }
    async with await client() as http:
        resp = await http.post("/api/media/batches", json=payload)
        assert resp.status_code == 201
        body = resp.json()
        assert body["media_port_peak"] == 4
        call = body["calls"][0]
        assert call["rtcp_mux"] is False
        for side in ("caller", "callee"):
            neg = call["negotiated"][side]
            rtp = int(neg["rtp_receive"].rsplit(":", 1)[1])
            rtcp = int(neg["rtcp_receive"].rsplit(":", 1)[1])
            assert rtcp == rtp + 1
