"""E2E RBAC for the blog dashboard (author partners, full admins, and granted employees)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from modules.blog.models import Author
from modules.employee.models import EmployeeRole
from tests.helpers.auth import (
    employee_auth_header,
    partner_auth_header,
    seed_employee,
    seed_partner,
    user_auth_header,
)
from tests.modules.employee.test_inferior_admin_permissions import _seed_employee as seed_inferior_admin


def _paragraph_post(category_id: int, *, title: str = "RBAC story", status: str = "draft") -> dict:
    return {
        "title": title,
        "content": [{"tag": "p", "content": "body", "marks": []}],
        "category_id": category_id,
        "status": status,
    }


async def _create_category(async_client, headers: dict[str, str], name: str = "RBAC") -> int:
    response = await async_client.post(
        "/blog/categories",
        headers=headers,
        json={"name": name},
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["category"]["id"]


@pytest.mark.asyncio
async def test_assign_author_role_on_partner_create_links_author_row(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=8200, role="admin")

    create = await async_client.post(
        "/partners",
        headers=employee_auth_header(8200),
        json={"name": "Blog Author", "phone": "8200000001", "role": "author"},
    )
    assert create.status_code in {200, 201}, create.text
    partner_id = create.json()["data"]["partner_id"]

    row = (
        await test_db_session.execute(select(Author).where(Author.partner_id == partner_id))
    ).scalar_one_or_none()
    assert row is not None
    assert row.partner_id == partner_id


@pytest.mark.asyncio
async def test_promote_phlebo_to_author_can_write_posts(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=8201, role="admin")
    phlebo = await seed_partner(
        test_db_session,
        partner_id=8202,
        role="phlebo",
        phone="8202000001",
        name="Was Phlebo",
    )

    updated = await async_client.put(
        f"/partners/{phlebo.partner_id}",
        headers=employee_auth_header(8201),
        json={
            "name": "Now Author",
            "phone": phlebo.phone,
            "role": "author",
        },
    )
    assert updated.status_code == 200, updated.text

    author_row = (
        await test_db_session.execute(
            select(Author).where(Author.partner_id == phlebo.partner_id)
        )
    ).scalar_one_or_none()
    assert author_row is not None

    headers = partner_auth_header(phlebo.partner_id)
    category_id = await _create_category(async_client, headers, name="Promoted")
    post = await async_client.post(
        "/blog/posts",
        headers=headers,
        json=_paragraph_post(category_id, title="After promotion"),
    )
    assert post.status_code == 201, post.text


@pytest.mark.asyncio
async def test_inferior_admin_without_partners_grant_cannot_create_author(async_client, test_db_session):
    await seed_inferior_admin(
        test_db_session,
        employee_id=8210,
        role=EmployeeRole.inferior_admin,
        grants={"users": (True, True)},
    )

    create = await async_client.post(
        "/partners",
        headers=employee_auth_header(8210),
        json={"name": "Blocked Author", "phone": "8210000001", "role": "author"},
    )
    assert create.status_code == 403
    assert create.json()["error_code"] == "PERMISSION_DENIED"


@pytest.mark.asyncio
async def test_inferior_admin_with_partners_edit_can_create_author_but_not_use_blog(
    async_client, test_db_session,
):
    await seed_inferior_admin(
        test_db_session,
        employee_id=8211,
        role=EmployeeRole.inferior_admin,
        grants={"partners": (True, True)},
    )

    create = await async_client.post(
        "/partners",
        headers=employee_auth_header(8211),
        json={"name": "IA Created Author", "phone": "8211000001", "role": "author"},
    )
    assert create.status_code in {200, 201}, create.text

    blog_write = await async_client.post(
        "/blog/posts",
        headers=employee_auth_header(8211),
        json=_paragraph_post(1, title="Should fail"),
    )
    assert blog_write.status_code == 403
    assert blog_write.json()["error_code"] == "PERMISSION_DENIED"


@pytest.mark.asyncio
async def test_blog_rbac_access_matrix(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=8220, role="admin")
    author = await seed_partner(
        test_db_session,
        partner_id=8221,
        role="author",
        phone="8221000001",
        name="Primary Author",
    )
    other_author = await seed_partner(
        test_db_session,
        partner_id=8222,
        role="author",
        phone="8222000001",
        name="Other Author",
    )
    phlebo = await seed_partner(test_db_session, partner_id=8223, role="phlebo", phone="8223000001")
    expert = await seed_partner(test_db_session, partner_id=8224, role="expert", phone="8224000001")
    org_mgr = await seed_partner(
        test_db_session,
        partner_id=8225,
        role="organization_manager",
        phone="8225000001",
    )
    inactive_author = await seed_partner(
        test_db_session,
        partner_id=8226,
        role="author",
        phone="8226000001",
        status="inactive",
    )
    await seed_inferior_admin(
        test_db_session,
        employee_id=8227,
        role=EmployeeRole.inferior_admin,
        grants={"users": (True, True), "partners": (True, True)},
    )

    # Ensure author rows for seeded author partners (create flow also does this).
    for pid in (author.partner_id, other_author.partner_id, inactive_author.partner_id):
        test_db_session.add(Author(partner_id=pid))
    await test_db_session.commit()

    author_headers = partner_auth_header(author.partner_id)
    category_id = await _create_category(async_client, author_headers, name="Matrix")

    draft = await async_client.post(
        "/blog/posts",
        headers=author_headers,
        json=_paragraph_post(category_id, title="Draft matrix", status="draft"),
    )
    assert draft.status_code == 201, draft.text
    draft_id = draft.json()["data"]["id"]

    published = await async_client.post(
        "/blog/posts",
        headers=author_headers,
        json=_paragraph_post(category_id, title="Published matrix", status="published"),
    )
    assert published.status_code == 201, published.text
    published_id = published.json()["data"]["id"]

    assert (await async_client.get(f"/blog/posts/{draft_id}")).status_code == 404
    pub_detail = await async_client.get(f"/blog/posts/{published_id}")
    assert pub_detail.status_code == 200
    assert pub_detail.json()["data"]["post"]["title"] == "Published matrix"

    for headers in (None, user_auth_header(1)):
        post_kwargs = {"json": _paragraph_post(category_id)}
        if headers:
            post_kwargs["headers"] = headers
        unauth_post = await async_client.post("/blog/posts", **post_kwargs)
        assert unauth_post.status_code in {401, 403}

    for denied_headers in (
        partner_auth_header(phlebo.partner_id),
        partner_auth_header(expert.partner_id),
        partner_auth_header(org_mgr.partner_id),
        partner_auth_header(inactive_author.partner_id),
        employee_auth_header(8227),
        user_auth_header(1),
    ):
        assert (
            await async_client.post(
                "/blog/posts",
                headers=denied_headers,
                json=_paragraph_post(category_id),
            )
        ).status_code in {401, 403}
        assert (
            await async_client.get("/blog/categories", headers=denied_headers)
        ).status_code in {401, 403}

    admin_headers = employee_auth_header(8220)
    admin_list = await async_client.get("/blog/posts", headers=admin_headers)
    assert admin_list.status_code == 200
    titles = {row["title"] for row in admin_list.json()["data"]["posts"]}
    assert "Draft matrix" in titles
    assert "Published matrix" in titles

    author_list = await async_client.get("/blog/posts", headers=author_headers)
    assert author_list.status_code == 200
    assert "Draft matrix" in {row["title"] for row in author_list.json()["data"]["posts"]}

    own_update = await async_client.put(
        f"/blog/posts/{draft_id}",
        headers=author_headers,
        json=_paragraph_post(category_id, title="Author edited", status="draft"),
    )
    assert own_update.status_code == 200

    blocked = await async_client.put(
        f"/blog/posts/{draft_id}",
        headers=partner_auth_header(other_author.partner_id),
        json=_paragraph_post(category_id, title="Hijack", status="published"),
    )
    assert blocked.status_code == 403

    admin_update = await async_client.put(
        f"/blog/posts/{draft_id}",
        headers=admin_headers,
        json=_paragraph_post(category_id, title="Admin edited", status="draft"),
    )
    assert admin_update.status_code == 200

    deleted = await async_client.delete(f"/blog/posts/{draft_id}", headers=author_headers)
    assert deleted.status_code == 200


@pytest.mark.asyncio
async def test_inferior_admin_with_blog_view_can_read_not_write(async_client, test_db_session):
    await seed_inferior_admin(
        test_db_session,
        employee_id=8240,
        role=EmployeeRole.inferior_admin,
        grants={"blog": (True, False)},
    )
    await seed_employee(test_db_session, employee_id=8241, role="admin")
    author = await seed_partner(
        test_db_session,
        partner_id=8242,
        role="author",
        phone="8242000001",
        name="Seed Author",
    )
    test_db_session.add(Author(partner_id=author.partner_id))
    await test_db_session.commit()

    author_headers = partner_auth_header(author.partner_id)
    category_id = await _create_category(async_client, author_headers, name="ViewOnly")
    draft = await async_client.post(
        "/blog/posts",
        headers=author_headers,
        json=_paragraph_post(category_id, title="View grant draft", status="draft"),
    )
    assert draft.status_code == 201, draft.text
    draft_id = draft.json()["data"]["id"]

    view_headers = employee_auth_header(8240)
    listed = await async_client.get("/blog/posts", headers=view_headers)
    assert listed.status_code == 200
    assert "View grant draft" in {row["title"] for row in listed.json()["data"]["posts"]}

    categories = await async_client.get("/blog/categories", headers=view_headers)
    assert categories.status_code == 200

    blocked = await async_client.post(
        "/blog/posts",
        headers=view_headers,
        json=_paragraph_post(category_id, title="Should fail"),
    )
    assert blocked.status_code == 403
    assert blocked.json()["error_code"] == "PERMISSION_DENIED"

    blocked_update = await async_client.put(
        f"/blog/posts/{draft_id}",
        headers=view_headers,
        json=_paragraph_post(category_id, title="Nope", status="draft"),
    )
    assert blocked_update.status_code == 403
    assert blocked_update.json()["error_code"] == "PERMISSION_DENIED"


@pytest.mark.asyncio
async def test_inferior_admin_with_blog_edit_can_manage_any_post(async_client, test_db_session):
    await seed_inferior_admin(
        test_db_session,
        employee_id=8250,
        role=EmployeeRole.inferior_admin,
        grants={"blog": (True, True)},
    )
    author = await seed_partner(
        test_db_session,
        partner_id=8251,
        role="author",
        phone="8251000001",
        name="Other Author",
    )
    test_db_session.add(Author(partner_id=author.partner_id))
    await test_db_session.commit()

    author_headers = partner_auth_header(author.partner_id)
    category_id = await _create_category(async_client, author_headers, name="EditGrant")
    seed_post = await async_client.post(
        "/blog/posts",
        headers=author_headers,
        json=_paragraph_post(category_id, title="Authors post", status="draft"),
    )
    assert seed_post.status_code == 201, seed_post.text
    post_id = seed_post.json()["data"]["id"]

    employee_headers = employee_auth_header(8250)
    created = await async_client.post(
        "/blog/posts",
        headers=employee_headers,
        json=_paragraph_post(category_id, title="Employee post", status="draft"),
    )
    assert created.status_code == 201, created.text

    updated = await async_client.put(
        f"/blog/posts/{post_id}",
        headers=employee_headers,
        json=_paragraph_post(category_id, title="Employee edited author", status="draft"),
    )
    assert updated.status_code == 200

    deleted = await async_client.delete(f"/blog/posts/{post_id}", headers=employee_headers)
    assert deleted.status_code == 200


@pytest.mark.asyncio
async def test_author_partner_cannot_access_admin_employee_surfaces(async_client, test_db_session):
    author = await seed_partner(
        test_db_session,
        partner_id=8230,
        role="author",
        phone="8230000001",
    )
    test_db_session.add(Author(partner_id=author.partner_id))
    await test_db_session.commit()

    headers = partner_auth_header(author.partner_id)
    for path in ("/partners", "/employees", "/engagements"):
        response = await async_client.get(path, headers=headers)
        assert response.status_code in {401, 403}, f"{path} returned {response.status_code}"


@pytest.mark.asyncio
async def test_blog_authors_crud_and_post_author_selection(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=8300, role="admin", name="Admin Writer")
    await seed_inferior_admin(
        test_db_session,
        employee_id=8301,
        role=EmployeeRole.inferior_admin,
        grants={"blog": (True, True)},
    )
    await seed_inferior_admin(
        test_db_session,
        employee_id=8302,
        role=EmployeeRole.inferior_admin,
        grants={"users": (True, True)},
    )
    seeded_partner = await seed_partner(
        test_db_session,
        partner_id=8303,
        role="author",
        phone="8303000001",
        name="Existing Partner Author",
    )
    test_db_session.add(Author(partner_id=seeded_partner.partner_id))
    await test_db_session.commit()

    admin_headers = employee_auth_header(8300)
    blog_ia_headers = employee_auth_header(8301)
    no_blog_headers = employee_auth_header(8302)
    partner_headers = partner_auth_header(seeded_partner.partner_id)

    denied = await async_client.get("/blog/authors", headers=partner_headers)
    assert denied.status_code == 403

    denied_ia = await async_client.get("/blog/authors", headers=no_blog_headers)
    assert denied_ia.status_code == 403

    created = await async_client.post(
        "/blog/authors",
        headers=blog_ia_headers,
        json={
            "name": "Dashboard Author",
            "phone": "8301000099",
            "email": "dash.author@test.example",
            "status": "active",
        },
    )
    assert created.status_code == 201, created.text
    created_author = created.json()["data"]["author"]
    assert created_author["name"] == "Dashboard Author"
    assert created_author["author_id"] > 0

    renamed = await async_client.put(
        f"/blog/authors/{created_author['author_id']}",
        headers=blog_ia_headers,
        json={
            "name": "Renamed Dashboard Author",
            "phone": "8301000099",
            "email": "dash.author@test.example",
        },
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["data"]["author"]["name"] == "Renamed Dashboard Author"

    listed = await async_client.get("/blog/authors", headers=admin_headers)
    assert listed.status_code == 200, listed.text
    authors = listed.json()["data"]["authors"]
    by_id = {row["author_id"]: row for row in authors}
    assert created_author["author_id"] in by_id
    assert by_id[created_author["author_id"]]["source"] == "partner"

    employee_rows = [row for row in authors if row.get("source") == "employee"]
    employee_names = {row["name"] for row in employee_rows}
    assert "Admin Writer" in employee_names
    assert any(row["partner_id"] == 8301 for row in employee_rows)
    assert all(row["partner_id"] != 8302 for row in employee_rows)

    partner_author_id = next(
        row["author_id"]
        for row in authors
        if row.get("source") == "partner" and row["partner_id"] == seeded_partner.partner_id
    )
    employee_author_id = next(
        row["author_id"] for row in employee_rows if row["partner_id"] == 8301
    )

    category_id = await _create_category(async_client, admin_headers, name="AuthorPick")

    partner_post = await async_client.post(
        "/blog/posts",
        headers=admin_headers,
        json={
            **_paragraph_post(category_id, title="Attributed to partner", status="draft"),
            "author_id": partner_author_id,
        },
    )
    assert partner_post.status_code == 201, partner_post.text
    partner_post_id = partner_post.json()["data"]["id"]

    partner_detail = await async_client.get(
        f"/blog/posts/{partner_post_id}", headers=admin_headers
    )
    assert partner_detail.status_code == 200
    assert partner_detail.json()["data"]["post"]["author_id"] == partner_author_id
    assert partner_detail.json()["data"]["post"]["author_name"] == "Existing Partner Author"

    employee_post = await async_client.post(
        "/blog/posts",
        headers=admin_headers,
        json={
            **_paragraph_post(category_id, title="Attributed to employee", status="draft"),
            "author_id": employee_author_id,
        },
    )
    assert employee_post.status_code == 201, employee_post.text
    employee_post_id = employee_post.json()["data"]["id"]

    employee_detail = await async_client.get(
        f"/blog/posts/{employee_post_id}", headers=admin_headers
    )
    assert employee_detail.status_code == 200
    assert employee_detail.json()["data"]["post"]["author_id"] == employee_author_id

    reassigned = await async_client.put(
        f"/blog/posts/{employee_post_id}",
        headers=blog_ia_headers,
        json={
            **_paragraph_post(category_id, title="Reassigned to partner", status="draft"),
            "author_id": partner_author_id,
        },
    )
    assert reassigned.status_code == 200, reassigned.text
    after = await async_client.get(f"/blog/posts/{employee_post_id}", headers=admin_headers)
    assert after.json()["data"]["post"]["author_id"] == partner_author_id
