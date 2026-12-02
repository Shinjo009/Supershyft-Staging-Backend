"""Tests for Redcliffe area search coordinate resolution."""

from __future__ import annotations

import pytest

from modules.diagnostics.redcliffe.booking_helpers import build_redcliffe_place_query
from modules.diagnostics.redcliffe import service as redcliffe_service


def test_build_redcliffe_place_query_joins_parts():
    q = build_redcliffe_place_query(
        address_line="Flat 1, Block C",
        landmark="Near mall",
        city="Mumbai",
        pincode="400069",
    )
    assert "Flat 1" in q
    assert "400069" in q


@pytest.mark.asyncio
async def test_resolve_coordinates_for_booking_success(monkeypatch):
    async def fake_search(*, place_query: str):
        return {"results": [{"eloc": "P3I97P", "address": {"city": "Mumbai", "state": "Maharashtra", "pincode": "400069"}}]}

    async def fake_coords(*, eloc: str):
        return {"latitude": 19.07, "longitude": 72.87}

    monkeypatch.setattr(redcliffe_service.redcliffe_client, "search_area", fake_search)
    monkeypatch.setattr(redcliffe_service.redcliffe_client, "get_coordinates", fake_coords)

    geocoded = await redcliffe_service.resolve_coordinates_for_booking(
        None,
        address_line="Mumbai address",
        landmark=None,
        city="Mumbai",
        pincode="400069",
    )
    assert geocoded["latitude"] == pytest.approx(19.07)
    assert geocoded["geocoding_provider"] == "redcliffe"


@pytest.mark.asyncio
async def test_resolve_coordinates_empty_when_no_results_without_fallback(monkeypatch):
    async def fake_search(*, place_query: str):
        return {"results": []}

    monkeypatch.setattr(redcliffe_service.redcliffe_client, "search_area", fake_search)

    geocoded = await redcliffe_service.resolve_coordinates_for_booking(
        None,
        address_line="nowhere",
        landmark=None,
        city="X",
        pincode="111111",
    )
    assert geocoded == {}


@pytest.mark.asyncio
async def test_resolve_coordinates_tries_city_pincode_after_full_query_fails(monkeypatch):
    calls: list[str] = []

    async def fake_search(*, place_query: str):
        calls.append(place_query)
        if "Flat" in place_query:
            return {"results": []}
        return {"results": [{"eloc": "P3I97P", "address": {"city": "Mumbai", "pincode": "400069"}}]}

    async def fake_coords(*, eloc: str):
        return {"latitude": 19.07, "longitude": 72.87}

    monkeypatch.setattr(redcliffe_service.redcliffe_client, "search_area", fake_search)
    monkeypatch.setattr(redcliffe_service.redcliffe_client, "get_coordinates", fake_coords)

    geocoded = await redcliffe_service.resolve_coordinates_for_booking(
        None,
        address_line="Flat 1",
        landmark=None,
        city="Mumbai",
        pincode="400069",
    )
    assert geocoded["latitude"] == pytest.approx(19.07)
    assert len(calls) >= 2


@pytest.mark.asyncio
async def test_resolve_coordinates_accepts_live_data_array_shape(monkeypatch):
    async def fake_search(*, place_query: str):
        return {
            "status": "Success",
            "data": [
                {
                    "type": "LOCALITY",
                    "eloc": "00RO9D",
                    "placeName": "Nityanadanagar",
                    "placeAddress": "Mumbai, Maharashtra, 400069",
                }
            ],
        }

    async def fake_coords(*, eloc: str):
        return {"latitude": 19.1176, "longitude": 72.8527}

    monkeypatch.setattr(redcliffe_service.redcliffe_client, "search_area", fake_search)
    monkeypatch.setattr(redcliffe_service.redcliffe_client, "get_coordinates", fake_coords)

    geocoded = await redcliffe_service.resolve_coordinates_for_booking(
        None,
        address_line="1705 Pearl heaven",
        landmark=None,
        city="Mumbai",
        pincode="400069",
    )
    assert geocoded["latitude"] == pytest.approx(19.1176)
    assert geocoded["pincode"] == "400069"
    assert geocoded["state"] == "Maharashtra"