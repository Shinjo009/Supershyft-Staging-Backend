"""Blog queries."""

from __future__ import annotations

import math

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from modules.blog.models import Author, Category, Keyword, Post
from modules.employee.models import Employee, EmployeeCategoryPermission, EmployeeRole
from modules.partners.models import Partner, PartnerRole


class BlogRepository:
    def _post_query(self):
        return select(Post).options(
            selectinload(Post.author).selectinload(Author.partner),
            selectinload(Post.author).selectinload(Author.employee),
            selectinload(Post.category),
            selectinload(Post.keywords),
        )

    async def get_author_by_partner(self, db: AsyncSession, partner_id: int) -> Author | None:
        result = await db.execute(select(Author).where(Author.partner_id == partner_id))
        return result.scalar_one_or_none()

    async def get_author(self, db: AsyncSession, author_id: int) -> Author | None:
        result = await db.execute(
            select(Author)
            .options(selectinload(Author.partner), selectinload(Author.employee))
            .where(Author.id == author_id)
        )
        return result.scalar_one_or_none()

    async def list_author_partners(self, db: AsyncSession) -> list[Partner]:
        """All partners with role author (source of dropdown names)."""
        query = (
            select(Partner)
            .where(Partner.role == PartnerRole.author.value)
            .order_by(Partner.name.asc(), Partner.partner_id.asc())
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_blog_employees(self, db: AsyncSession) -> list[Employee]:
        """Active admins and inferior admins with blog view or edit permission."""
        admin_result = await db.execute(
            select(Employee)
            .where(
                Employee.role == EmployeeRole.admin.value,
                Employee.status == "active",
            )
            .order_by(Employee.name.asc(), Employee.employee_id.asc())
        )
        admins = list(admin_result.scalars().all())

        inferior_result = await db.execute(
            select(Employee)
            .join(
                EmployeeCategoryPermission,
                EmployeeCategoryPermission.employee_id == Employee.employee_id,
            )
            .where(
                Employee.role == EmployeeRole.inferior_admin.value,
                Employee.status == "active",
                EmployeeCategoryPermission.category_key == "blog",
                or_(
                    EmployeeCategoryPermission.can_view.is_(True),
                    EmployeeCategoryPermission.can_edit.is_(True),
                ),
            )
            .order_by(Employee.name.asc(), Employee.employee_id.asc())
        )
        inferiors = list(inferior_result.scalars().unique().all())

        seen: set[int] = set()
        rows: list[Employee] = []
        for employee in [*admins, *inferiors]:
            if employee.employee_id in seen:
                continue
            seen.add(employee.employee_id)
            rows.append(employee)
        rows.sort(key=lambda item: ((item.name or "").lower(), item.employee_id))
        return rows

    async def list_partner_authors(self, db: AsyncSession) -> list[tuple[Author, Partner]]:
        query = (
            select(Author, Partner)
            .join(Partner, Author.partner_id == Partner.partner_id)
            .where(Partner.role == PartnerRole.author.value)
            .order_by(Partner.name.asc(), Author.id.asc())
        )
        result = await db.execute(query)
        return [(row[0], row[1]) for row in result.all()]

    async def get_post(self, db: AsyncSession, post_id: int) -> Post | None:
        result = await db.execute(self._post_query().where(Post.id == post_id))
        return result.scalar_one_or_none()

    async def slug_taken(self, db: AsyncSession, slug: str, *, exclude_id: int | None = None) -> bool:
        query = select(Post.id).where(Post.slug == slug)
        if exclude_id is not None:
            query = query.where(Post.id != exclude_id)
        result = await db.execute(query.limit(1))
        return result.scalar_one_or_none() is not None

    async def get_category(self, db: AsyncSession, category_id: int) -> Category | None:
        result = await db.execute(select(Category).where(Category.id == category_id))
        return result.scalar_one_or_none()

    async def category_slug_taken(self, db: AsyncSession, slug: str) -> bool:
        result = await db.execute(select(Category.id).where(Category.slug == slug).limit(1))
        return result.scalar_one_or_none() is not None

    async def list_categories(self, db: AsyncSession) -> list[tuple[Category, int]]:
        post_count = func.count(Post.id).label("post_count")
        counts = (
            select(Post.category_id, post_count)
            .group_by(Post.category_id)
            .subquery()
        )
        query = (
            select(Category, func.coalesce(counts.c.post_count, 0))
            .outerjoin(counts, counts.c.category_id == Category.id)
            .order_by(Category.name.asc())
        )
        result = await db.execute(query)
        return [(row[0], int(row[1])) for row in result.all()]

    async def list_posts(
        self,
        db: AsyncSession,
        *,
        status: str,
        category: str,
        search: str,
        page: int,
        limit: int,
    ) -> tuple[list[Post], int, int]:
        page = max(1, page)
        limit = min(50, max(1, limit))
        filters = []
        if status != "all":
            filters.append(Post.status == status)
        if category and category != "all":
            filters.append(Post.category.has(Category.name == category))
        if search:
            like = f"%{search}%"
            filters.append(or_(Post.title.ilike(like), Post.description.ilike(like)))

        count_query = select(func.count(Post.id)).select_from(Post)
        list_query = self._post_query()
        for item in filters:
            count_query = count_query.where(item)
            list_query = list_query.where(item)

        total = int((await db.execute(count_query)).scalar_one())
        rows = await db.execute(
            list_query.order_by(Post.updated_at.desc(), Post.id.desc()).offset((page - 1) * limit).limit(limit)
        )
        posts = list(rows.scalars().unique().all())
        pages = math.ceil(total / limit) if limit else 0
        return posts, total, pages

    async def save_keywords(self, db: AsyncSession, post: Post, focus: str) -> None:
        focus_value = focus.strip() or None
        result = await db.execute(select(Keyword).where(Keyword.post_id == post.id))
        row = result.scalar_one_or_none()
        if row is None:
            db.add(Keyword(post_id=post.id, focus_keyword=focus_value))
            return
        row.focus_keyword = focus_value
