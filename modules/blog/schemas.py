"""Request bodies for the blog dashboard."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from common.validation import OptionalPhoneStr, SafeDisplayName, StatusStr


class PostWrite(BaseModel):
    title: str | None = None
    content: list[dict[str, Any]] | None = Field(
        default=None,
        description="Story blocks stored in the posts.content JSONB column.",
        examples=[[{"tag": "p", "content": "Hello", "marks": []}]],
    )
    category_id: int | None = None
    author_id: int | None = None
    slug: str | None = None
    description: str | None = None
    thumbnail_url: str | None = None
    background_color: str | None = None
    background_image_url: str | None = None
    header_section: dict[str, Any] | None = Field(
        default=None,
        description="Coloured title area (any background) with an optional image beside the title.",
    )
    status: str | None = None
    focus_keyword: str | list[str] | None = None

    model_config = {
        "extra": "ignore",
        "json_schema_extra": {
            "examples": [
                {
                    "title": "string",
                    "content": [{"tag": "p", "content": "Hello", "marks": []}],
                    "category_id": 0,
                    "author_id": 1,
                    "slug": "string",
                    "description": "string",
                    "thumbnail_url": "string",
                    "background_color": "#f4faf8",
                    "background_image_url": "string",
                    "header_section": {
                        "style": {"backgroundColor": "#f8f5ee"},
                        "image": {"src": "https://cdn.example.com/cover.png", "alt": "Cover"},
                        "imagePosition": "right",
                        "imageWidth": 50,
                    },
                    "status": "string",
                    "focus_keyword": ["AI", "personal growth"],
                }
            ]
        },
    }

    @field_validator("focus_keyword", mode="before")
    @classmethod
    def _coerce_focus_keyword(cls, value):
        if value is None:
            return None
        if isinstance(value, list):
            return [str(part) for part in value]
        return value


class CategoryWrite(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)


class AuthorWrite(BaseModel):
    name: SafeDisplayName
    phone: OptionalPhoneStr = None
    email: EmailStr | None = Field(default=None, max_length=254)
    status: Optional[StatusStr] = "active"

    @model_validator(mode="after")
    def require_phone_or_email(self) -> AuthorWrite:
        has_phone = self.phone is not None and str(self.phone).strip() != ""
        has_email = self.email is not None and str(self.email).strip() != ""
        if not has_phone and not has_email:
            raise ValueError("Provide at least one of phone or email")
        return self


class AuthorUpdate(BaseModel):
    name: SafeDisplayName
    phone: OptionalPhoneStr = None
    email: EmailStr | None = Field(default=None, max_length=254)

    @model_validator(mode="after")
    def require_phone_or_email(self) -> AuthorUpdate:
        has_phone = self.phone is not None and str(self.phone).strip() != ""
        has_email = self.email is not None and str(self.email).strip() != ""
        if not has_phone and not has_email:
            raise ValueError("Provide at least one of phone or email")
        return self
