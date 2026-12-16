"""Sections with an optional side image (image beside the text, any background)."""

import pytest

from modules.blog.content import normalize_blocks, normalize_header_section, present_blocks, render_blocks
from modules.blog.errors import ApiError

TEXT = [{"tag": "h2", "text": "Free health check", "marks": []}, {"tag": "p", "text": "Book today.", "marks": []}]


def section(**attrs):
    return {"tag": "section", "attributes": {"style": {"backgroundColor": "#F8F5EE"}, **attrs}, "content": TEXT}


def test_section_keeps_side_image_and_any_background():
    [block] = normalize_blocks(
        [
            section(
                image={"src": "https://cdn.example.com/cover.png", "alt": "Report cover"},
                imagePosition="right",
                imageWidth=30,
            )
        ]
    )
    attrs = block["attributes"]
    assert attrs["style"]["backgroundColor"].lower() == "#f8f5ee"
    assert attrs["image"] == {"src": "https://cdn.example.com/cover.png", "alt": "Report cover"}
    assert attrs["imagePosition"] == "right"
    assert attrs["imageWidth"] == 30
    assert len(block["content"]) == 2


def test_section_image_defaults_to_left_and_40_percent():
    [block] = normalize_blocks([section(image={"src": "https://cdn.example.com/a.png"})])
    assert block["attributes"]["imagePosition"] == "left"
    assert block["attributes"]["imageWidth"] == 40
    assert block["attributes"]["image"]["alt"] == ""


def test_section_without_image_is_unchanged():
    [block] = normalize_blocks([section()])
    assert set(block["attributes"]) == {"style"}


@pytest.mark.parametrize(
    "attrs, message",
    [
        ({"imagePosition": "top"}, "left or right"),
        ({"imageWidth": 75}, "30, 40 or 50"),
    ],
)
def test_section_image_bad_values_rejected(attrs, message):
    with pytest.raises(ApiError, match=message):
        normalize_blocks([section(image={"src": "https://cdn.example.com/a.png"}, **attrs)])


def test_present_and_render_keep_side_image():
    stored = section(image={"src": "https://cdn.example.com/a.png", "alt": "A"}, imagePosition="right", imageWidth=50)
    [shown] = present_blocks([stored])
    assert shown["attributes"]["image"]["src"] == "https://cdn.example.com/a.png"
    assert shown["attributes"]["imagePosition"] == "right"
    html = render_blocks([stored])
    assert 'data-image-position="right"' in html
    assert '<img src="https://cdn.example.com/a.png" alt="A"/>' in html
    assert '<div class="story-section-body">' in html


def test_full_width_section_is_kept_and_rendered():
    [block] = normalize_blocks([section(fullWidth=True)])
    assert block["attributes"]["fullWidth"] is True
    [shown] = present_blocks([block])
    assert shown["attributes"]["fullWidth"] is True
    assert 'data-full-width="true"' in render_blocks([block])
    [boxed] = normalize_blocks([section(fullWidth=False)])
    assert "fullWidth" not in boxed["attributes"]


def test_full_width_must_be_boolean():
    with pytest.raises(ApiError, match="fullWidth"):
        normalize_blocks([section(fullWidth="yes")])


def test_header_section_any_colour_and_side_image():
    header = normalize_header_section(
        {
            "style": {"backgroundColor": "#1E3A8A"},
            "image": {"src": "https://cdn.example.com/hero.png", "alt": "Hero"},
            "imagePosition": "right",
            "imageWidth": 50,
        }
    )
    assert header["style"]["backgroundColor"].lower() == "#1e3a8a"
    assert header["image"] == {"src": "https://cdn.example.com/hero.png", "alt": "Hero"}
    assert header["imagePosition"] == "right"
    assert header["imageWidth"] == 50


def test_header_section_off_and_errors():
    assert normalize_header_section(None) is None
    assert normalize_header_section({}) is None
    assert set(normalize_header_section({"style": {"backgroundColor": "#fff"}})) == {"style"}
    with pytest.raises(ApiError, match="background color"):
        normalize_header_section({"style": {}})
    with pytest.raises(ApiError, match="left or right"):
        normalize_header_section(
            {"style": {"backgroundColor": "#fff"}, "image": {"src": "https://cdn.example.com/a.png"}, "imagePosition": "up"}
        )


def test_header_section_keeps_cta_button():
    header = normalize_header_section(
        {
            "style": {"backgroundColor": "#1E3A8A"},
            "cta": {
                "tag": "a",
                "type": "button",
                "text": "Book a call",
                "attributes": {"href": "https://supershyft.com/contact", "target": "_blank", "style": {"backgroundColor": "#cc203b"}},
                "alignment": "center",
            },
        }
    )
    cta = header["cta"]
    assert cta["text"] == "Book a call"
    assert cta["attributes"]["href"] == "https://supershyft.com/contact"
    assert cta["attributes"]["style"]["backgroundColor"] == "#CC203B"
    assert cta["alignment"] == "center"


def test_header_section_cta_errors():
    base = {"style": {"backgroundColor": "#fff"}}
    with pytest.raises(ApiError, match="link"):
        normalize_header_section({**base, "cta": {"tag": "a", "type": "button", "text": "Go", "attributes": {}}})
    with pytest.raises(ApiError, match="text"):
        normalize_header_section(
            {**base, "cta": {"tag": "a", "type": "button", "text": "", "attributes": {"href": "https://a.com"}}}
        )
    with pytest.raises(ApiError, match="object"):
        normalize_header_section({**base, "cta": "Go"})
