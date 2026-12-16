"""Blog dashboard and public read APIs."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from common.phone import normalize_phone_for_storage
from core.config import settings
from core.exceptions import AppError
from modules.blog.author_link import ensure_author_profile, ensure_employee_author
from modules.blog.content import (
    assign_heading_anchors,
    blocks_are_empty,
    build_toc,
    normalize_blocks,
    normalize_header_section,
    normalize_hex,
    parse_keyword_value,
    present_blocks,
    read_minutes,
    story_chars,
)
from modules.blog.dependencies import BlogActor
from modules.blog.errors import ApiError
from modules.blog.models import Author, Category, Post
from modules.blog.repository import BlogRepository
from modules.blog.schemas import AuthorUpdate, AuthorWrite, CategoryWrite, PostWrite
from modules.blog.textutil import as_int, fmt_dt, make_slug
from modules.employee.models import EmployeeRole
from modules.employee.permissions import PermissionAction, inferior_admin_task_allowed
from modules.partners.models import Partner, PartnerRole
from modules.partners.repository import PartnersRepository
from modules.partners.role_utils import partner_role_value

MAX_TITLE_CHARS = 200
MAX_DESCRIPTION_CHARS = 500
MAX_STORY_CHARS = 100_000
IMAGE_MAX_BYTES = 5 * 1024 * 1024

_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_MEDIA_TYPES = {
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/wav": ".wav",
    "audio/ogg": ".ogg",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
}
_ALLOWED = {**_IMAGE_TYPES, **_MEDIA_TYPES}


def _enum_text(value) -> str:
    if value is None:
        return ""
    if hasattr(value, "value"):
        return str(value.value)
    return str(value)


def _sniff_media(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"ID3"):
        return "audio/mpeg"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0 and (data[1] & 0x06) != 0:
        return "audio/mpeg"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        size = int.from_bytes(data[:4], "big")
        end = min(len(data), size if 16 <= size <= 256 else 64)
        brands = data[8:end]
        if b"M4A " in brands or b"M4B " in brands:
            return "audio/mp4"
        return "video/mp4"
    return None


_ALLOWED_AUTHOR_STATUS = {"active", "inactive", "archived"}


def _normalize_email(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    return normalized or None


def _normalize_phone(value: str | None) -> str | None:
    if value is None:
        return None
    return normalize_phone_for_storage(value, strict=False)


class BlogService:
    def __init__(
        self,
        repository: BlogRepository | None = None,
        partners_repository: PartnersRepository | None = None,
    ):
        self._repository = repository or BlogRepository()
        self._partners_repository = partners_repository or PartnersRepository()

    async def list_posts(
        self,
        db: AsyncSession,
        *,
        status: str,
        category: str,
        search: str,
        page: int,
        limit: int,
        public_only: bool = False,
    ) -> dict:
        status_filter = (status or "all").strip() or "all"
        if public_only:
            status_filter = "published"
        posts, total, pages = await self._repository.list_posts(
            db,
            status=status_filter,
            category=category,
            search=search,
            page=page,
            limit=limit,
        )
        return {
            "posts": [self._list_item(post) for post in posts],
            "total": total,
            "page": max(1, page),
            "limit": min(50, max(1, limit)),
            "totalPages": pages,
        }

    async def get_post(self, db: AsyncSession, post_id: int, *, public_only: bool = False) -> dict:
        post = await self._repository.get_post(db, post_id)
        if post is None:
            raise ApiError("Post not found", 404)
        if public_only and _enum_text(post.status) != "published":
            raise ApiError("Post not found", 404)
        return {"post": self._detail(post)}

    async def create_post(self, db: AsyncSession, body: PostWrite, actor: BlogActor) -> dict:
        title = self._title(body.title, required=True)
        content = self._story(body)
        category_id = await self._category_id(db, body.category_id)
        slug_source = (body.slug or "").strip() or make_slug(title) or "post"
        slug = await self._unique_slug(db, slug_source)
        status = self._status(body.status)
        published_at = datetime.now(timezone.utc) if status == "published" else None
        author_id = await self._resolve_post_author_id(db, body.author_id, actor, for_create=True)
        post = Post(
            title=title,
            slug=slug,
            content=content,
            description=self._description(body.description),
            thumbnail_url=(body.thumbnail_url or "").strip() or None,
            background_color=self._background_color(body.background_color),
            background_image_url=self._background_image(body.background_image_url),
            header_section=normalize_header_section(body.header_section, site_url=settings.MEDIA_BASE_URL),
            category_id=category_id,
            author_id=author_id,
            status=status,
            published_at=published_at,
        )
        db.add(post)
        await db.flush()
        await self._repository.save_keywords(db, post, self._focus_keyword_store(body.focus_keyword))
        await db.flush()
        return {"success": True, "id": post.id, "slug": post.slug}

    async def update_post(self, db: AsyncSession, post_id: int, body: PostWrite, actor: BlogActor) -> dict:
        post = await self._repository.get_post(db, post_id)
        if post is None:
            raise ApiError("Post not found", 404)
        self._assert_can_mutate(post, actor)
        status = self._status(body.status)
        post.title = self._title(body.title, required=True)
        post.content = self._story(body)
        post.description = self._description(body.description)
        post.thumbnail_url = (body.thumbnail_url or "").strip() or None
        post.background_color = self._background_color(body.background_color)
        post.background_image_url = self._background_image(body.background_image_url)
        post.header_section = normalize_header_section(body.header_section, site_url=settings.MEDIA_BASE_URL)
        post.category_id = await self._category_id(db, body.category_id)
        if body.author_id is not None:
            post.author_id = await self._resolve_post_author_id(
                db, body.author_id, actor, for_create=False
            )
        post.status = status
        if body.slug and body.slug.strip() and body.slug.strip() != post.slug:
            post.slug = await self._unique_slug(db, body.slug.strip(), exclude_id=post.id)
        if status == "published" and post.published_at is None:
            post.published_at = datetime.now(timezone.utc)
        await self._repository.save_keywords(db, post, self._focus_keyword_store(body.focus_keyword))
        await db.flush()
        return {"success": True, "id": post.id, "slug": post.slug}

    async def delete_post(self, db: AsyncSession, post_id: int, actor: BlogActor) -> dict:
        post = await self._repository.get_post(db, post_id)
        if post is None:
            raise ApiError("Post not found", 404)
        self._assert_can_mutate(post, actor)
        await db.delete(post)
        await db.flush()
        return {"success": True}

    async def list_categories(self, db: AsyncSession) -> dict:
        rows = await self._repository.list_categories(db)
        return {
            "categories": [
                {"id": row.id, "name": row.name, "slug": row.slug, "post_count": count}
                for row, count in rows
            ]
        }

    async def create_category(self, db: AsyncSession, body: CategoryWrite) -> dict:
        name = body.name.strip()
        if not name:
            raise ApiError("Category name is required")
        row = Category(name=name, slug=await self._unique_category_slug(db, name))
        db.add(row)
        await db.flush()
        return {"success": True, "category": {"id": row.id, "name": row.name, "slug": row.slug}}

    async def update_category(self, db: AsyncSession, category_id: int, body: CategoryWrite) -> dict:
        row = await self._repository.get_category(db, category_id)
        if row is None:
            raise ApiError("Category not found", 404)
        name = body.name.strip()
        if not name:
            raise ApiError("Category name is required")
        row.name = name
        await db.flush()
        return {"success": True, "category": {"id": row.id, "name": row.name, "slug": row.slug}}

    async def delete_category(self, db: AsyncSession, category_id: int) -> dict:
        row = await self._repository.get_category(db, category_id)
        if row is None:
            raise ApiError("Category not found", 404)
        await db.delete(row)
        await db.flush()
        return {"success": True}

    async def list_authors(self, db: AsyncSession, actor: BlogActor) -> dict:
        self._assert_blog_admin(actor)
        authors: list[dict] = []
        seen_author_ids: set[int] = set()

        partners = await self._repository.list_author_partners(db)
        for partner in partners:
            author = await ensure_author_profile(db, partner)
            if author is None or author.id in seen_author_ids:
                continue
            seen_author_ids.add(author.id)
            authors.append(
                {
                    "author_id": author.id,
                    "partner_id": partner.partner_id,
                    "name": (partner.name or "").strip(),
                    "phone": partner.phone,
                    "email": partner.email,
                    "status": _enum_text(partner.status) or "active",
                    "source": "partner",
                    "role_label": "author",
                }
            )

        employees = await self._repository.list_blog_employees(db)
        for employee in employees:
            author = await ensure_employee_author(db, employee)
            if author.id in seen_author_ids:
                continue
            seen_author_ids.add(author.id)
            role = employee.role
            role_value = role.value if isinstance(role, EmployeeRole) else str(role or "")
            role_label = "admin" if role_value == EmployeeRole.admin.value else "employee"
            authors.append(
                {
                    "author_id": author.id,
                    "partner_id": employee.employee_id,
                    "name": (employee.name or "").strip(),
                    "phone": employee.phone,
                    "email": employee.email,
                    "status": _enum_text(employee.status) or "active",
                    "source": "employee",
                    "role_label": role_label,
                }
            )

        authors.sort(key=lambda item: ((item.get("name") or "").lower(), item["author_id"]))
        return {"authors": authors}

    async def create_author(self, db: AsyncSession, body: AuthorWrite, actor: BlogActor) -> dict:
        self._assert_blog_admin(actor)
        status_value = str(body.status or "active").strip().lower() or "active"
        if status_value not in _ALLOWED_AUTHOR_STATUS:
            raise ApiError("Invalid status")
        phone = _normalize_phone(body.phone)
        email = _normalize_email(str(body.email) if body.email else None)
        role = PartnerRole.author.value
        if phone:
            existing = await self._partners_repository.get_by_phone_and_role(db, phone, role)
            if existing is not None:
                raise AppError(
                    status_code=409,
                    error_code="PARTNER_ALREADY_EXISTS",
                    message="Phone already exists for Author partner",
                )
        if email:
            existing = await self._partners_repository.get_by_email(db, email)
            if existing is not None:
                raise AppError(
                    status_code=409,
                    error_code="PARTNER_ALREADY_EXISTS",
                    message="Email already exists for a partner",
                )
        row = Partner(
            name=body.name.strip(),
            phone=phone,
            email=email,
            role=role,
            status=status_value,
        )
        try:
            row = await self._partners_repository.create(db, row)
        except IntegrityError as exc:
            raise AppError(
                status_code=409,
                error_code="PARTNER_ALREADY_EXISTS",
                message="Phone or email already exists for Author partner",
            ) from exc
        author = await ensure_author_profile(db, row)
        if author is None:
            raise ApiError("Failed to create author profile")
        return {
            "success": True,
            "author": {
                "author_id": author.id,
                "partner_id": row.partner_id,
                "name": row.name,
                "phone": row.phone,
                "email": row.email,
                "status": _enum_text(row.status) or status_value,
            },
        }

    async def update_author(
        self, db: AsyncSession, author_id: int, body: AuthorUpdate, actor: BlogActor
    ) -> dict:
        self._assert_blog_admin(actor)
        author = await self._repository.get_author(db, author_id)
        if author is None:
            raise ApiError("Author not found", 404)
        partner = await self._partners_repository.get_by_id(db, author.partner_id)
        if partner is None or partner_role_value(partner.role) != PartnerRole.author.value:
            raise ApiError("Author not found", 404)
        phone = _normalize_phone(body.phone)
        email = _normalize_email(str(body.email) if body.email else None)
        role = PartnerRole.author.value
        if phone:
            existing = await self._partners_repository.get_by_phone_and_role(db, phone, role)
            if existing is not None and existing.partner_id != partner.partner_id:
                raise AppError(
                    status_code=409,
                    error_code="PARTNER_ALREADY_EXISTS",
                    message="Phone already exists for Author partner",
                )
        if email:
            existing = await self._partners_repository.get_by_email(db, email)
            if existing is not None and existing.partner_id != partner.partner_id:
                raise AppError(
                    status_code=409,
                    error_code="PARTNER_ALREADY_EXISTS",
                    message="Email already exists for a partner",
                )
        partner.name = body.name.strip()
        partner.phone = phone
        partner.email = email
        partner.role = role
        try:
            partner = await self._partners_repository.update(db, partner)
        except IntegrityError as exc:
            raise AppError(
                status_code=409,
                error_code="PARTNER_ALREADY_EXISTS",
                message="Phone or email already exists for Author partner",
            ) from exc
        await ensure_author_profile(db, partner)
        return {
            "success": True,
            "author": {
                "author_id": author.id,
                "partner_id": partner.partner_id,
                "name": partner.name,
                "phone": partner.phone,
                "email": partner.email,
                "status": _enum_text(partner.status) or "active",
            },
        }

    async def save_upload(self, upload: UploadFile) -> str:
        if upload is None or not upload.filename:
            raise ApiError("No file uploaded")
        data = await upload.read()
        if not data:
            raise ApiError("No file uploaded")
        mime = _sniff_media(data)
        if mime not in _ALLOWED:
            raise ApiError(
                "Invalid file type. Only JPG, PNG, WebP, GIF, MP3, M4A, WAV, OGG, MP4, and WebM are allowed."
            )
        limit = IMAGE_MAX_BYTES if mime in _IMAGE_TYPES else settings.MAX_REQUEST_BODY_MB * 1024 * 1024
        if len(data) > limit:
            megabytes = max(1, limit // (1024 * 1024))
            raise ApiError(f"File too large. Max {megabytes} MB.")
        folder = Path(settings.MEDIA_ROOT) / "blog"
        folder.mkdir(parents=True, exist_ok=True)
        filename = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4) + _ALLOWED[mime]
        dest = (folder / filename).resolve()
        if folder.resolve() not in dest.parents:
            raise ApiError("Invalid file name")
        dest.write_bytes(data)
        return f"{settings.MEDIA_BASE_URL.rstrip('/')}/blog/{filename}"

    async def _unique_slug(self, db: AsyncSession, slug: str, *, exclude_id: int | None = None) -> str:
        base = make_slug(slug) or "post"
        candidate = base
        index = 1
        while await self._repository.slug_taken(db, candidate, exclude_id=exclude_id):
            candidate = f"{base}-{index}"
            index += 1
        return candidate

    async def _unique_category_slug(self, db: AsyncSession, name: str) -> str:
        base = make_slug(name) or "category"
        candidate = base
        index = 1
        while await self._repository.category_slug_taken(db, candidate):
            candidate = f"{base}-{index}"
            index += 1
        return candidate

    async def _category_id(self, db: AsyncSession, value) -> int:
        category_id = as_int(value, 0)
        if category_id <= 0 or await self._repository.get_category(db, category_id) is None:
            raise ApiError("Field 'category_id' is required")
        return category_id

    def _story(self, body: PostWrite) -> list:
        blocks = assign_heading_anchors(normalize_blocks(body.content, site_url=settings.MEDIA_BASE_URL))
        if blocks_are_empty(blocks):
            raise ApiError("Field 'content' is required")
        if story_chars(blocks) > MAX_STORY_CHARS:
            raise ApiError("Blog content must be at most 100,000 characters")
        return blocks

    def _title(self, value: str | None, *, required: bool) -> str:
        title = (value or "").strip()
        if required and not title:
            raise ApiError("Field 'title' is required")
        if len(title) > MAX_TITLE_CHARS:
            raise ApiError("Field 'title' must be at most 200 characters")
        return title

    def _description(self, value: str | None) -> str:
        text = (value or "").strip()
        if len(text) > MAX_DESCRIPTION_CHARS:
            raise ApiError("Field 'description' must be at most 500 characters")
        return text

    def _status(self, value: str | None) -> str:
        if value is None or not str(value).strip():
            return "draft"
        status = str(value).strip()
        if status not in {"draft", "published"}:
            raise ApiError("Field 'status' must be draft or published")
        return status

    def _background_color(self, value: str | None) -> str | None:
        text = (value or "").strip()
        if not text:
            return None
        color = normalize_hex(text)
        if not color:
            raise ApiError("Background color must be a hex color like #rgb or #rrggbb")
        return color

    def _background_image(self, value: str | None) -> str | None:
        """Validate a page wallpaper URL."""
        raw = (value or "").strip()
        if not raw:
            return None
        blocks = normalize_blocks(
            [{"tag": "img", "attributes": {"src": raw, "alt": ""}}],
            site_url=settings.MEDIA_BASE_URL,
        )
        attrs = blocks[0].get("attributes") if blocks else None
        src = attrs.get("src") if isinstance(attrs, dict) else None
        if not blocks or blocks[0].get("tag") != "img" or not src:
            raise ApiError("Invalid background image")
        return str(src)

    def _list_item(self, post: Post) -> dict:
        author = post.author
        return {
            "id": post.id,
            "title": post.title,
            "slug": post.slug,
            "description": post.description,
            "thumbnail_url": post.thumbnail_url,
            "background_color": post.background_color,
            "background_image_url": post.background_image_url,
            "author_name": self._author_name(author),
            "author_role": self._author_role(author),
            "avatar_url": author.avatar_url if author else None,
            "published_at": fmt_dt(post.published_at),
            "updated_at": fmt_dt(post.updated_at),
            "read_time": read_minutes(post.content or []),
            "status": _enum_text(post.status),
            "category": post.category.name if post.category else None,
        }

    def _detail(self, post: Post) -> dict:
        author = post.author
        tags = self._focus_keyword_tags(
            post.keywords.focus_keyword if post.keywords else None
        )
        content = assign_heading_anchors(present_blocks(post.content))
        return {
            "id": post.id,
            "title": post.title,
            "slug": post.slug,
            "content": content,
            "toc": build_toc(content),
            "description": post.description,
            "thumbnail_url": post.thumbnail_url,
            "background_color": post.background_color,
            "background_image_url": post.background_image_url,
            "header_section": post.header_section or None,
            "category_id": post.category_id,
            "author_id": post.author_id,
            "author_name": self._author_name(author),
            "author_role": self._author_role(author),
            "author_bio": author.author_bio if author and author.author_bio else "",
            "avatar_url": author.avatar_url if author else None,
            "status": _enum_text(post.status),
            "focus_keyword": ", ".join(tags),
            "read_time": read_minutes(post.content or []),
            "published_at": fmt_dt(post.published_at),
            "created_at": fmt_dt(post.created_at),
            "updated_at": fmt_dt(post.updated_at),
            "category": post.category.name if post.category else None,
        }

    def _assert_blog_admin(self, actor: BlogActor) -> None:
        if actor.is_admin:
            return
        raise AppError(
            status_code=403,
            error_code="FORBIDDEN",
            message="You do not have permission to perform this action",
        )

    async def _resolve_post_author_id(
        self,
        db: AsyncSession,
        author_id: int | None,
        actor: BlogActor,
        *,
        for_create: bool,
    ) -> int:
        if author_id is None:
            if for_create:
                return actor.author.id
            raise ApiError("Field 'author_id' is required")
        if not actor.is_admin:
            if author_id != actor.author.id:
                raise AppError(
                    status_code=403,
                    error_code="FORBIDDEN",
                    message="You do not have permission to perform this action",
                )
            return actor.author.id
        author = await self._repository.get_author(db, int(author_id))
        if author is None:
            raise ApiError("Author not found", 404)
        if not await self._is_assignable_author(db, author):
            raise ApiError("Author must be a blog partner author or blog-permission employee")
        return author.id

    def _assert_can_mutate(self, post: Post, actor: BlogActor) -> None:
        """Partner authors may change only their own posts; admin employees may change any."""
        if actor.is_admin:
            return
        if post.author_id == actor.author.id:
            return
        raise AppError(
            status_code=403,
            error_code="FORBIDDEN",
            message="You do not have permission to perform this action",
        )

    async def _is_assignable_author(self, db: AsyncSession, author: Author) -> bool:
        partner = author.partner
        if partner is not None and partner_role_value(partner.role) == PartnerRole.author.value:
            return True
        employee = author.employee
        if employee is None:
            return False
        status = _enum_text(employee.status).lower()
        if status and status != "active":
            return False
        role = employee.role
        role_value = role.value if isinstance(role, EmployeeRole) else str(role or "")
        if role_value == EmployeeRole.admin.value:
            return True
        if role_value != EmployeeRole.inferior_admin.value:
            return False
        return await inferior_admin_task_allowed(
            db,
            employee.employee_id,
            "blog",
            "posts",
            PermissionAction.view,
        )

    def _author_name(self, author: Author | None) -> str:
        partner = author.partner if author else None
        if partner is not None and partner_role_value(partner.role) == PartnerRole.author.value:
            return (partner.name or "").strip()
        employee = author.employee if author else None
        if employee is not None:
            return (employee.name or "").strip()
        return (partner.name or "").strip() if partner else ""

    def _author_role(self, author: Author | None) -> str:
        partner = author.partner if author else None
        if partner is not None and partner_role_value(partner.role) == PartnerRole.author.value:
            return "author"
        employee = author.employee if author else None
        if employee is None:
            return "author" if author else ""
        role = employee.role
        value = role.value if isinstance(role, EmployeeRole) else str(role or "")
        if value == EmployeeRole.admin.value:
            return "admin"
        if value == EmployeeRole.inferior_admin.value:
            return "employee"
        return "employee"

    def _admin_employee(self, author: Author | None):
        employee = author.employee if author else None
        if employee is None:
            return None
        role = employee.role
        value = role.value if isinstance(role, EmployeeRole) else str(role or "")
        if value != EmployeeRole.admin.value:
            return None
        return employee

    def _focus_keyword_store(self, value: str | list[str] | None) -> str:
        tags = self._focus_keyword_tags(value)
        return ", ".join(tags)

    def _focus_keyword_tags(self, value) -> list[str]:
        items = parse_keyword_value(value) or []
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            text = str(item).strip()
            if not text:
                continue
            key = text.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(text)
        return out
