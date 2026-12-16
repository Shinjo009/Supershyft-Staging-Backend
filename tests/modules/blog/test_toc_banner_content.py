"""Table of contents, heading link names, and promo banner blocks."""

import pytest

from modules.blog.content import (
    assign_heading_anchors,
    blocks_are_empty,
    build_toc,
    normalize_blocks,
    present_blocks,
    reading_text,
)
from modules.blog.errors import ApiError

BANNER = {
    "tag": "banner",
    "attributes": {
        "placement": "top",
        "layout": "card",
        "label": "FREE HEALTH CHECK",
        "heading": "Know your body in 69 parameters",
        "text": "Book a full-body test at home.",
        "points": ["Home sample collection", "Report in 48 hours"],
        "image": {"src": "https://cdn.example.com/core.png", "alt": "Core+ report"},
        "button": {"text": "Book now", "href": "https://www.supershyft.com/gifting"},
        "style": {"backgroundColor": "#0B2C2A", "color": "#FFF", "buttonColor": "#cc203b"},
    },
}


def heading(tag, text, **attrs):
    block = {"tag": tag, "text": text, "marks": []}
    if attrs:
        block["attributes"] = attrs
    return block


# ------------------------------------------------------------------ toc block


def test_toc_block_defaults():
    blocks = normalize_blocks([{"tag": "toc"}, {"tag": "p", "text": "Hi", "marks": []}])
    assert blocks[0] == {"tag": "toc", "text": "Table of Contents", "attributes": {"depth": 1}}


def test_toc_block_keeps_title_and_depth():
    blocks = normalize_blocks([{"tag": "toc", "text": "In this article", "attributes": {"depth": 2}}])
    assert blocks[0] == {"tag": "toc", "text": "In this article", "attributes": {"depth": 2}}


def test_toc_rejects_bad_depth():
    with pytest.raises(ApiError, match="depth"):
        normalize_blocks([{"tag": "toc", "attributes": {"depth": 4}}])


def test_only_one_toc_per_post():
    with pytest.raises(ApiError, match="only one table of contents"):
        normalize_blocks([{"tag": "toc"}, {"tag": "toc"}])


def test_toc_not_allowed_in_section():
    with pytest.raises(ApiError, match="inside a section"):
        normalize_blocks(
            [{"tag": "section", "attributes": {"style": {"backgroundColor": "#eff6ff"}}, "content": [{"tag": "toc"}]}]
        )


def test_toc_alone_is_empty_content():
    assert blocks_are_empty(normalize_blocks([{"tag": "toc"}]))


# ------------------------------------------------------------ heading anchors


def test_heading_keeps_toc_attributes_with_alignment():
    blocks = normalize_blocks(
        [
            heading(
                "h2",
                "Why sleep matters",
                anchor="why-sleep",
                tocLabel="Sleep",
                tocHidden=True,
                style={"textAlign": "center"},
            )
        ]
    )
    assert blocks[0]["attributes"] == {
        "style": {"textAlign": "center"},
        "anchor": "why-sleep",
        "tocLabel": "Sleep",
        "tocHidden": True,
    }
    assert present_blocks(blocks)[0]["attributes"] == blocks[0]["attributes"]


def test_heading_rejects_bad_anchor():
    with pytest.raises(ApiError, match="link name"):
        normalize_blocks([heading("h2", "Hello", anchor="Not Valid!")])


def test_paragraph_drops_toc_attributes():
    blocks = normalize_blocks([{"tag": "p", "text": "Body", "marks": [], "attributes": {"anchor": "x"}}])
    assert "attributes" not in blocks[0]


def test_assign_anchors_slugs_and_dedupes_across_sections():
    blocks = assign_heading_anchors(
        [
            heading("h1", "Why Sleep Matters?"),
            {
                "tag": "section",
                "attributes": {"style": {"backgroundColor": "#eff6ff"}},
                "content": [heading("h2", "Why sleep matters"), {"tag": "p", "text": "x", "marks": []}],
            },
            heading("h3", "नमस्ते"),
            heading("h2", "Kept", anchor="custom-link"),
        ]
    )
    assert blocks[0]["attributes"]["anchor"] == "why-sleep-matters"
    assert blocks[1]["content"][0]["attributes"]["anchor"] == "why-sleep-matters-2"
    assert blocks[2]["attributes"]["anchor"] == "section"
    assert blocks[3]["attributes"]["anchor"] == "custom-link"


def test_assign_anchors_is_stable_on_reread():
    once = assign_heading_anchors([heading("h2", "A"), heading("h2", "A")])
    twice = assign_heading_anchors(once)
    assert [b["attributes"]["anchor"] for b in twice] == ["a", "a-2"]


# ----------------------------------------------------------------- build_toc


def test_build_toc_empty_without_toc_block():
    assert build_toc(assign_heading_anchors([heading("h2", "A")])) == []


def test_build_toc_main_headings_only_by_default():
    blocks = assign_heading_anchors(
        [
            {"tag": "toc", "text": "Contents", "attributes": {"depth": 1}},
            heading("h1", "Who is Rishi"),
            heading("h3", "Early days"),
            heading("h2", "Why it matters", tocLabel="Why"),
            heading("h2", "Hidden one", tocHidden=True),
            heading("h4", "Too deep"),
        ]
    )
    assert build_toc(blocks) == [
        {"id": "who-is-rishi", "label": "Who is Rishi", "level": 1},
        {"id": "why-it-matters", "label": "Why", "level": 1},
    ]


def test_build_toc_depth_two_includes_h3_inside_sections():
    blocks = assign_heading_anchors(
        [
            {"tag": "toc", "attributes": {"depth": 2}},
            {
                "tag": "section",
                "attributes": {"style": {"backgroundColor": "#eff6ff"}},
                "content": [heading("h2", "Main"), heading("h3", "Sub")],
            },
        ]
    )
    assert build_toc(blocks) == [
        {"id": "main", "label": "Main", "level": 1},
        {"id": "sub", "label": "Sub", "level": 2},
    ]


# -------------------------------------------------------------------- banner


def test_banner_normalizes():
    blocks = normalize_blocks([BANNER])
    assert blocks == [
        {
            "tag": "banner",
            "attributes": {
                "placement": "top",
                "layout": "card",
                "heading": "Know your body in 69 parameters",
                "label": "FREE HEALTH CHECK",
                "text": "Book a full-body test at home.",
                "points": ["Home sample collection", "Report in 48 hours"],
                "image": {"src": "https://cdn.example.com/core.png", "alt": "Core+ report"},
                "button": {"text": "Book now", "href": "https://www.supershyft.com/gifting"},
                "style": {
                    "backgroundColor": "#0b2c2a",
                    "color": "#ffffff",
                    "buttonColor": "#cc203b",
                    "buttonTextColor": "#ffffff",
                },
            },
        }
    ]
    assert present_blocks(blocks) == blocks


def test_banner_minimal_defaults():
    blocks = normalize_blocks([{"tag": "banner", "attributes": {"heading": "Hello"}}])
    attrs = blocks[0]["attributes"]
    assert attrs["placement"] == "inline"
    assert attrs["layout"] == "strip"
    assert "button" not in attrs and "image" not in attrs
    assert attrs["style"]["backgroundColor"] == "#0b2c2a"


@pytest.mark.parametrize(
    "patch, message",
    [
        ({"heading": ""}, "needs a heading"),
        ({"placement": "side"}, "placement"),
        ({"layout": "huge"}, "layout"),
        ({"points": ["a", "b", "c", "d", "e"]}, "at most 4 points"),
        ({"button": {"text": "Go"}}, "both text and a link"),
        ({"button": {"text": "Go", "href": "/gifting"}}, "http or https"),
        ({"style": {"backgroundColor": "red"}}, "hex"),
        ({"image": {"src": "http://insecure.example.com/a.png"}}, "https"),
        ({"heading": "x" * 121}, "heading is too long"),
    ],
)
def test_banner_rejects(patch, message):
    attrs = {**BANNER["attributes"], **patch}
    with pytest.raises(ApiError, match=message):
        normalize_blocks([{"tag": "banner", "attributes": attrs}])


def test_only_one_top_banner():
    with pytest.raises(ApiError, match="only one top banner"):
        normalize_blocks([BANNER, BANNER])


def test_top_banner_not_in_section():
    with pytest.raises(ApiError, match="top banner cannot be inside a section"):
        normalize_blocks(
            [{"tag": "section", "attributes": {"style": {"backgroundColor": "#eff6ff"}}, "content": [BANNER]}]
        )


def test_banner_limit_per_post():
    inline = {"tag": "banner", "attributes": {"heading": "Hi"}}
    with pytest.raises(ApiError, match="at most 5 banners"):
        normalize_blocks([inline] * 6)


def test_banner_is_not_story_text():
    blocks = normalize_blocks([BANNER])
    assert blocks_are_empty(blocks)
    assert reading_text(blocks) == ""
