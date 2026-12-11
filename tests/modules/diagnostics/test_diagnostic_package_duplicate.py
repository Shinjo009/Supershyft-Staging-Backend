"""Tests for POST /diagnostic-packages/{package_id}/duplicate (admin "Copy package")."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select, text

from modules.diagnostics.models import (
    DiagnosticPackage,
    DiagnosticPackageFilterChip,
    DiagnosticPackageFilterChipLink,
    DiagnosticPackageGroup,
    DiagnosticPackagePreparation,
    DiagnosticPackageReason,
    DiagnosticPackageSample,
    DiagnosticPackageTag,
    DiagnosticPackageTestGroup,
    DiagnosticTestGroup,
    DiagnosticTestGroupTest,
    HealthParameter,
)
from tests.helpers.auth import employee_auth_header, seed_employee

# Rows this module creates are removed afterwards and the id sequences are put
# back. The shared cleanup keeps diagnostic_package rows in the isolated test DB,
# and later suites (e.g. Healthians deal-id tests) insert fixed package ids, so
# leftover rows or an advanced sequence from here would shift ids onto theirs.
_CLEANUP_TABLES = (
    ("diagnostic_package", "diagnostic_package_id"),
    ("diagnostic_package_group", "package_group_id"),
    ("diagnostic_test_groups", "group_id"),
    ("diagnostic_profile_group", "profile_group_id"),
    ("diagnostic_package_filters_chips", "filter_chip_id"),
    ("health_parameters", "test_id"),
)


@pytest.fixture(autouse=True)
async def _remove_rows_created_here(test_db_session):
    before: dict[str, tuple[int, str, int, bool]] = {}
    for table, pk in _CLEANUP_TABLES:
        max_id = (await test_db_session.execute(text(f"SELECT COALESCE(MAX({pk}), 0) FROM {table}"))).scalar_one()
        seq = (
            await test_db_session.execute(text(f"SELECT pg_get_serial_sequence('{table}', '{pk}')"))
        ).scalar_one()
        last_value, is_called = (
            await test_db_session.execute(text(f"SELECT last_value, is_called FROM {seq}"))
        ).one()
        before[table] = (int(max_id), seq, int(last_value), bool(is_called))
    yield
    await test_db_session.rollback()
    for table, pk in _CLEANUP_TABLES:
        max_id = before[table][0]
        await test_db_session.execute(text(f"DELETE FROM {table} WHERE {pk} > :max_id"), {"max_id": max_id})
    for _table, (_max_id, seq, last_value, is_called) in before.items():
        await test_db_session.execute(
            text("SELECT setval(CAST(:seq AS regclass), :value, :called)"),
            {"seq": seq, "value": last_value, "called": is_called},
        )
    await test_db_session.commit()


async def _seed_full_package(session, *, suffix: str):
    """Package with every kind of child row, one catalog group and one package-only fork."""
    pkg_group = DiagnosticPackageGroup()
    session.add(pkg_group)
    await session.flush()

    original = DiagnosticPackage(
        package_group_id=pkg_group.package_group_id,
        is_default_for_group=True,
        reference_id=f"REF-{suffix}",
        package_name=f"Full Body {suffix}",
        package_image="https://cdn.example.com/full-body.png",
        diagnostic_provider="healthians",
        external_package_code=f"EXT-{suffix}",
        report_duration_hours=48,
        collection_type="home_collection",
        health_areas_covered="Heart, Liver, Kidney",
        about_text="A complete full body checkup.",
        bookings_count=37,
        price=Decimal("1999.00"),
        original_price=Decimal("2999.00"),
        min_price=Decimal("1499.00"),
        is_most_popular=True,
        complementary_consultation={"doctor": True, "nutritionist": False},
        gender_suitability="both",
        status="active",
        package_for="public",
        display_order=4,
    )
    chip_a = DiagnosticPackageFilterChip(chip_key=f"chip_a_{suffix}", display_name="Heart")
    chip_b = DiagnosticPackageFilterChip(chip_key=f"chip_b_{suffix}", display_name="Liver")
    albumin = HealthParameter(test_name="Albumin", parameter_type="test")
    bilirubin = HealthParameter(test_name="Bilirubin", parameter_type="test")
    hba1c = HealthParameter(test_name="HbA1c", parameter_type="test")
    extra = HealthParameter(test_name="SGPT", parameter_type="test")
    catalog_group = DiagnosticTestGroup(group_name="Diabetes Profile", group_key=f"dup_catalog_{suffix}")
    liver_catalog = DiagnosticTestGroup(group_name="Liver Profile", group_key=f"dup_liver_{suffix}")
    session.add_all([original, chip_a, chip_b, albumin, bilirubin, hba1c, extra, catalog_group, liver_catalog])
    await session.flush()

    liver_fork = DiagnosticTestGroup(
        group_name="Liver Profile",
        group_key=f"dup_liver_{suffix}_pkg_{original.diagnostic_package_id}",
        package_for="package",
        forked_from_group_id=liver_catalog.group_id,
    )
    session.add(liver_fork)
    await session.flush()

    session.add_all(
        [
            DiagnosticTestGroupTest(group_id=catalog_group.group_id, test_id=hba1c.test_id, display_order=1),
            DiagnosticTestGroupTest(group_id=liver_fork.group_id, test_id=albumin.test_id, display_order=1),
            DiagnosticTestGroupTest(group_id=liver_fork.group_id, test_id=bilirubin.test_id, display_order=2),
            DiagnosticPackageTestGroup(
                diagnostic_package_id=original.diagnostic_package_id,
                group_id=liver_fork.group_id,
                display_order=1,
            ),
            DiagnosticPackageTestGroup(
                diagnostic_package_id=original.diagnostic_package_id,
                group_id=catalog_group.group_id,
                display_order=2,
            ),
            DiagnosticPackageReason(
                diagnostic_package_id=original.diagnostic_package_id, reason_text="Tired often", display_order=1
            ),
            DiagnosticPackageReason(
                diagnostic_package_id=original.diagnostic_package_id, reason_text="Family history", display_order=2
            ),
            DiagnosticPackageTag(
                diagnostic_package_id=original.diagnostic_package_id, tag_name="Bestseller", display_order=1
            ),
            DiagnosticPackageSample(
                diagnostic_package_id=original.diagnostic_package_id,
                sample_type="Blood",
                description="5 ml venous",
                display_order=1,
            ),
            DiagnosticPackagePreparation(
                diagnostic_package_id=original.diagnostic_package_id,
                preparation_title="Fasting",
                steps=["No food for 10 hours", "Water is fine"],
                display_order=1,
            ),
            DiagnosticPackageFilterChipLink(
                diagnostic_package_id=original.diagnostic_package_id,
                filter_chip_id=chip_a.filter_chip_id,
                display_order=1,
            ),
            DiagnosticPackageFilterChipLink(
                diagnostic_package_id=original.diagnostic_package_id,
                filter_chip_id=chip_b.filter_chip_id,
                display_order=2,
            ),
        ]
    )
    await session.commit()
    return {
        "original_id": original.diagnostic_package_id,
        "original_group_id": pkg_group.package_group_id,
        "catalog_group_id": catalog_group.group_id,
        "liver_catalog_id": liver_catalog.group_id,
        "liver_fork_id": liver_fork.group_id,
        "chip_ids": [chip_a.filter_chip_id, chip_b.filter_chip_id],
        "test_ids": {"albumin": albumin.test_id, "bilirubin": bilirubin.test_id, "sgpt": extra.test_id},
    }


async def _assigned_groups(session, package_id: int) -> list[DiagnosticPackageTestGroup]:
    result = await session.execute(
        select(DiagnosticPackageTestGroup)
        .where(DiagnosticPackageTestGroup.diagnostic_package_id == package_id)
        .order_by(DiagnosticPackageTestGroup.display_order, DiagnosticPackageTestGroup.id)
    )
    return list(result.scalars().all())


async def _group_test_ids(session, group_id: int) -> list[int]:
    result = await session.execute(
        select(DiagnosticTestGroupTest.test_id)
        .where(DiagnosticTestGroupTest.group_id == group_id)
        .order_by(DiagnosticTestGroupTest.display_order, DiagnosticTestGroupTest.id)
    )
    return list(result.scalars().all())


async def _rows(session, model, package_id: int):
    result = await session.execute(select(model).where(model.diagnostic_package_id == package_id))
    return list(result.scalars().all())


@pytest.mark.asyncio
async def test_duplicate_copies_everything(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=1301, role="admin")
    seeded = await _seed_full_package(test_db_session, suffix="full")
    original_id = seeded["original_id"]

    response = await async_client.post(
        f"/diagnostic-packages/{original_id}/duplicate",
        headers=employee_auth_header(1301),
        json={"providers": ["Healthians"]},
    )
    assert response.status_code == 201, response.text
    body = response.json()["data"]
    copy_id = body["diagnostic_package_id"]
    assert copy_id != original_id
    assert body["package_name"] == "Full Body full (Copy)"
    assert body["status"] == "inactive"
    assert body["bookings_count"] == 0
    assert body["min_price"] is None
    assert body["price"] is None
    assert body["package_image"] is None

    test_db_session.expire_all()
    original = await test_db_session.get(DiagnosticPackage, original_id)
    copy = await test_db_session.get(DiagnosticPackage, copy_id)

    # Scalar fields copied as-is (price/image/codes intentionally blank).
    for field in (
        "created_by_user_id",
        "report_duration_hours",
        "collection_type",
        "health_areas_covered",
        "about_text",
        "is_most_popular",
        "complementary_consultation",
        "gender_suitability",
        "package_for",
        "display_order",
    ):
        assert getattr(copy, field) == getattr(original, field), field

    # Fields that intentionally differ.
    assert copy.package_name == f"{original.package_name} (Copy)"
    assert copy.status == "inactive"
    assert copy.bookings_count == 0
    assert copy.package_group_id is not None
    assert copy.package_group_id != original.package_group_id
    assert copy.is_default_for_group is True
    assert copy.diagnostic_provider == "Healthians"
    assert copy.price is None
    assert copy.original_price is None
    assert copy.min_price is None
    assert copy.package_image is None
    assert copy.reference_id is None
    assert copy.external_package_code is None

    # Original untouched.
    assert original.status == "active"
    assert original.bookings_count == 37
    assert original.package_group_id == seeded["original_group_id"]

    # Child rows.
    reasons = sorted(await _rows(test_db_session, DiagnosticPackageReason, copy_id), key=lambda r: r.display_order)
    assert [(r.reason_text, r.display_order) for r in reasons] == [("Tired often", 1), ("Family history", 2)]
    tags = await _rows(test_db_session, DiagnosticPackageTag, copy_id)
    assert [t.tag_name for t in tags] == ["Bestseller"]
    samples = await _rows(test_db_session, DiagnosticPackageSample, copy_id)
    assert [(s.sample_type, s.description) for s in samples] == [("Blood", "5 ml venous")]
    preps = await _rows(test_db_session, DiagnosticPackagePreparation, copy_id)
    assert [(p.preparation_title, p.steps) for p in preps] == [("Fasting", ["No food for 10 hours", "Water is fine"])]
    chips = sorted(
        await _rows(test_db_session, DiagnosticPackageFilterChipLink, copy_id), key=lambda c: c.display_order
    )
    assert [c.filter_chip_id for c in chips] == seeded["chip_ids"]

    # Test groups: catalog group shared, forked group re-forked with same tests and order.
    copy_assignments = await _assigned_groups(test_db_session, copy_id)
    assert len(copy_assignments) == 2
    forked_assignment, catalog_assignment = copy_assignments
    assert catalog_assignment.group_id == seeded["catalog_group_id"]
    assert catalog_assignment.display_order == 2

    assert forked_assignment.display_order == 1
    new_fork_id = forked_assignment.group_id
    assert new_fork_id not in (seeded["liver_fork_id"], seeded["liver_catalog_id"])
    new_fork = await test_db_session.get(DiagnosticTestGroup, new_fork_id)
    assert new_fork.forked_from_group_id == seeded["liver_catalog_id"]
    assert new_fork.group_name == "Liver Profile"
    assert await _group_test_ids(test_db_session, new_fork_id) == [
        seeded["test_ids"]["albumin"],
        seeded["test_ids"]["bilirubin"],
    ]

    # Original assignments unchanged.
    original_assignments = await _assigned_groups(test_db_session, original_id)
    assert [a.group_id for a in original_assignments] == [seeded["liver_fork_id"], seeded["catalog_group_id"]]

    # Detail API shows the full copy.
    detail = await async_client.get(f"/diagnostic-packages/{copy_id}", headers=employee_auth_header(1301))
    assert detail.status_code == 200
    data = detail.json()["data"]
    assert data["health_areas_covered"] == "Heart, Liver, Kidney"
    assert data["about_text"] == "A complete full body checkup."
    assert len(data["reasons"]) == 2
    assert len(data["tags"]) == 1
    assert len(data["samples"]) == 1
    assert len(data["preparations"]) == 1
    assert len(data["filter_chips"]) == 2

    tests_res = await async_client.get(f"/diagnostic-packages/{copy_id}/tests", headers=employee_auth_header(1301))
    groups = tests_res.json()["data"]["groups"]
    assert [g["group_id"] for g in groups] == [new_fork_id, seeded["catalog_group_id"]]


@pytest.mark.asyncio
async def test_editing_copy_tests_does_not_change_original(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=1302, role="admin")
    seeded = await _seed_full_package(test_db_session, suffix="iso")

    response = await async_client.post(
        f"/diagnostic-packages/{seeded['original_id']}/duplicate",
        headers=employee_auth_header(1302),
        json={"providers": ["Healthians"]},
    )
    assert response.status_code == 201, response.text
    copy_id = response.json()["data"]["diagnostic_package_id"]
    copy_fork_id = (await _assigned_groups(test_db_session, copy_id))[0].group_id

    # Add a test to the copy's package-only group.
    add = await async_client.post(
        f"/diagnostic-test-groups/{copy_fork_id}/tests",
        headers=employee_auth_header(1302),
        json={"test_ids": [seeded["test_ids"]["sgpt"]]},
    )
    assert add.status_code == 201, add.text
    # Remove a test from the copy's package-only group.
    remove = await async_client.delete(
        f"/diagnostic-test-groups/{copy_fork_id}/tests/{seeded['test_ids']['albumin']}",
        headers=employee_auth_header(1302),
    )
    assert remove.status_code == 204, remove.text

    test_db_session.expire_all()
    assert set(await _group_test_ids(test_db_session, copy_fork_id)) == {
        seeded["test_ids"]["bilirubin"],
        seeded["test_ids"]["sgpt"],
    }
    # Original's fork still has exactly its original tests.
    assert await _group_test_ids(test_db_session, seeded["liver_fork_id"]) == [
        seeded["test_ids"]["albumin"],
        seeded["test_ids"]["bilirubin"],
    ]


@pytest.mark.asyncio
async def test_duplicate_inactive_original_stays_inactive(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=1303, role="admin")
    group = DiagnosticPackageGroup()
    test_db_session.add(group)
    await test_db_session.flush()
    pkg = DiagnosticPackage(
        package_group_id=group.package_group_id,
        is_default_for_group=True,
        package_name="Bare",
        status="inactive",
        package_for="camp",
    )
    test_db_session.add(pkg)
    await test_db_session.commit()

    response = await async_client.post(
        f"/diagnostic-packages/{pkg.diagnostic_package_id}/duplicate",
        headers=employee_auth_header(1303),
        json={"providers": ["orange_health"]},
    )
    assert response.status_code == 201, response.text
    body = response.json()["data"]
    assert body["package_name"] == "Bare (Copy)"
    assert body["status"] == "inactive"
    assert body["package_for"] == "camp"
    assert body["diagnostic_provider"] == "orange_health"


@pytest.mark.asyncio
async def test_duplicate_two_providers_same_group(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=1305, role="admin")
    seeded = await _seed_full_package(test_db_session, suffix="multi")

    response = await async_client.post(
        f"/diagnostic-packages/{seeded['original_id']}/duplicate",
        headers=employee_auth_header(1305),
        json={"providers": ["redcliffe", "Healthians"]},
    )
    assert response.status_code == 201, response.text
    body = response.json()["data"]
    # Default is first in canonical order (Healthians before redcliffe), not request order.
    assert body["diagnostic_provider"] == "Healthians"
    assert body["price"] is None
    assert body["package_image"] is None
    default_id = body["diagnostic_package_id"]
    group_id = body["package_group_id"]

    test_db_session.expire_all()
    peers = list(
        (
            await test_db_session.execute(
                select(DiagnosticPackage).where(DiagnosticPackage.package_group_id == group_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(peers) == 2

    def _provider_value(p: DiagnosticPackage) -> str:
        raw = p.diagnostic_provider
        return raw.value if hasattr(raw, "value") else str(raw)

    providers = {_provider_value(p) for p in peers}
    assert providers == {"Healthians", "redcliffe"}
    assert all(p.price is None and p.package_image is None for p in peers)
    default = next(p for p in peers if p.diagnostic_package_id == default_id)
    assert default.is_default_for_group is True
    assert sum(1 for p in peers if p.is_default_for_group) == 1


@pytest.mark.asyncio
async def test_duplicate_rejects_empty_providers(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=1306, role="admin")
    seeded = await _seed_full_package(test_db_session, suffix="empty")
    response = await async_client.post(
        f"/diagnostic-packages/{seeded['original_id']}/duplicate",
        headers=employee_auth_header(1306),
        json={"providers": []},
    )
    # App maps RequestValidationError to 400 INVALID_INPUT.
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_duplicate_rejects_unknown_provider(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=1307, role="admin")
    seeded = await _seed_full_package(test_db_session, suffix="badprov")
    response = await async_client.post(
        f"/diagnostic-packages/{seeded['original_id']}/duplicate",
        headers=employee_auth_header(1307),
        json={"providers": ["unknown_lab"]},
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_duplicate_missing_package_returns_404(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=1304, role="admin")
    response = await async_client.post(
        "/diagnostic-packages/987654321/duplicate",
        headers=employee_auth_header(1304),
        json={"providers": ["Healthians"]},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_duplicate_requires_employee(async_client, test_db_session):
    group = DiagnosticPackageGroup()
    test_db_session.add(group)
    await test_db_session.flush()
    pkg = DiagnosticPackage(package_group_id=group.package_group_id, package_name="NoAuth", status="active")
    test_db_session.add(pkg)
    await test_db_session.commit()

    response = await async_client.post(
        f"/diagnostic-packages/{pkg.diagnostic_package_id}/duplicate",
        json={"providers": ["Healthians"]},
    )
    assert response.status_code in (401, 403)
