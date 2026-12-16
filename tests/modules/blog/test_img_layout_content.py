"""Standalone img blocks: width/height (%) and align persisted on posts.content."""

import pytest

from modules.blog.content import normalize_blocks, present_blocks, render_blocks
from modules.blog.errors import ApiError


def img(**attrs):
    return {"tag": "img", "attributes": {"src": "https://cdn.example.com/a.png", "alt": "A", **attrs}}


def test_img_keeps_width_height_and_align():
    [block] = normalize_blocks([img(width=50, height=75, align="center")])
    assert block["attributes"] == {
        "src": "https://cdn.example.com/a.png",
        "alt": "A",
        "width": 50,
        "height": 75,
        "align": "center",
    }


def test_img_defaults_to_full_width_full_height_left():
    [block] = normalize_blocks([img()])
    assert block["attributes"]["width"] == 100
    assert block["attributes"]["height"] == 100
    assert block["attributes"]["align"] == "left"


def test_legacy_src_alt_only_still_valid():
    [block] = normalize_blocks([{"tag": "img", "attributes": {"src": "https://cdn.example.com/a.png", "alt": "A"}}])
    assert block["attributes"]["src"] == "https://cdn.example.com/a.png"
    assert block["attributes"]["alt"] == "A"
    assert block["attributes"]["width"] == 100
    assert block["attributes"]["height"] == 100
    assert block["attributes"]["align"] == "left"


@pytest.mark.parametrize(
    "attrs, message",
    [
        ({"width": 40}, "25, 50, 75 or 100"),
        ({"height": 40}, "25, 50, 75 or 100"),
        ({"align": "justify"}, "left, center or right"),
        ({"width": "wide"}, "25, 50, 75 or 100"),
        ({"height": "tall"}, "25, 50, 75 or 100"),
    ],
)
def test_img_bad_layout_rejected(attrs, message):
    with pytest.raises(ApiError, match=message):
        normalize_blocks([img(**attrs)])


def test_present_and_render_keep_layout():
    stored = img(width=75, height=50, align="right")
    [shown] = present_blocks([stored])
    assert shown["attributes"]["width"] == 75
    assert shown["attributes"]["height"] == 50
    assert shown["attributes"]["align"] == "right"
    html = render_blocks([stored])
    assert 'data-width="75"' in html
    assert 'data-height="50"' in html
    assert 'data-align="right"' in html
    assert "width:75%" in html
    assert "aspect-ratio:100/50" in html
