"""
Unit tests for the image-to-discussion association helpers.

Covers the shared map builder plus the structured image_descriptions attach used
by both the per-chat generation path and the consolidated assembler.
"""

import json
import pytest

from core.generation.generators.media_associations import (
    attach_image_descriptions,
    build_image_discussion_map,
    image_descriptions_for,
)
from custom_types.field_keys import ImageKeys, DiscussionKeys


# ============================================================================
# TEST DATA HELPERS
# ============================================================================


def _make_image(message_id: str, description: str | None = "A test image", image_id: str = "img_1", filename: str = "test.png") -> dict:
    """Create a minimal image metadata dict."""
    return {
        ImageKeys.IMAGE_ID: image_id,
        ImageKeys.MESSAGE_ID: message_id,
        ImageKeys.DESCRIPTION: description,
        ImageKeys.FILENAME: filename,
        ImageKeys.TIMESTAMP: 1700000000000,
    }


def _make_discussion(disc_id: str, title: str, message_ids: list[str]) -> dict:
    """Create a minimal discussion dict with embedded messages."""
    return {
        DiscussionKeys.ID: disc_id,
        DiscussionKeys.TITLE: title,
        DiscussionKeys.MESSAGES: [{"id": mid, "content": "msg", "timestamp": 1700000000000, "sender_id": "user_1", "replies_to": None} for mid in message_ids],
    }


def _write_json(path, data):
    """Write data as JSON to path."""
    with open(str(path), "w", encoding="utf-8") as f:
        json.dump(data, f)


# ============================================================================
# build_image_discussion_map TESTS
# ============================================================================


class TestBuildImageDiscussionMap:
    """Tests for the core image-to-discussion matching logic."""

    def test_matches_images_to_discussions_by_message_id(self, tmp_path):
        """Images are matched to discussions via message_id."""
        manifest = tmp_path / "manifest.json"
        discussions = tmp_path / "discussions.json"

        _write_json(manifest, [
            _make_image("msg_1", "Screenshot of API docs", image_id="img_1"),
            _make_image("msg_3", "Architecture diagram", image_id="img_2"),
        ])
        _write_json(discussions, {
            DiscussionKeys.DISCUSSIONS: [
                _make_discussion("disc_A", "API Discussion", ["msg_1", "msg_2"]),
                _make_discussion("disc_B", "Architecture", ["msg_3", "msg_4"]),
            ]
        })

        result = build_image_discussion_map(str(manifest), str(discussions))

        assert "disc_A" in result
        assert "disc_B" in result
        assert len(result["disc_A"]) == 1
        assert result["disc_A"][0][ImageKeys.DESCRIPTION] == "Screenshot of API docs"
        assert result["disc_B"][0][ImageKeys.DESCRIPTION] == "Architecture diagram"

    def test_skips_images_without_description(self, tmp_path):
        """Images with no description are excluded from the map."""
        manifest = tmp_path / "manifest.json"
        discussions = tmp_path / "discussions.json"

        _write_json(manifest, [
            _make_image("msg_1", description=None, image_id="img_1"),
            _make_image("msg_2", description="Valid description", image_id="img_2"),
        ])
        _write_json(discussions, {
            DiscussionKeys.DISCUSSIONS: [
                _make_discussion("disc_A", "Test", ["msg_1", "msg_2"]),
            ]
        })

        result = build_image_discussion_map(str(manifest), str(discussions))

        assert len(result["disc_A"]) == 1
        assert result["disc_A"][0][ImageKeys.DESCRIPTION] == "Valid description"

    def test_skips_images_with_no_matching_discussion(self, tmp_path):
        """Images whose message_id doesn't match any discussion are excluded."""
        manifest = tmp_path / "manifest.json"
        discussions = tmp_path / "discussions.json"

        _write_json(manifest, [_make_image("msg_orphan", "Orphan image")])
        _write_json(discussions, {
            DiscussionKeys.DISCUSSIONS: [
                _make_discussion("disc_A", "Test", ["msg_1"]),
            ]
        })

        result = build_image_discussion_map(str(manifest), str(discussions))

        assert result == {}

    def test_caps_images_per_discussion(self, tmp_path):
        """Respects MAX_IMAGES_PER_DISCUSSION cap (3)."""
        manifest = tmp_path / "manifest.json"
        discussions = tmp_path / "discussions.json"

        images = [_make_image(f"msg_{i}", f"Image {i}", image_id=f"img_{i}") for i in range(5)]
        _write_json(manifest, images)
        _write_json(discussions, {
            DiscussionKeys.DISCUSSIONS: [
                _make_discussion("disc_A", "Busy discussion", [f"msg_{i}" for i in range(5)]),
            ]
        })

        result = build_image_discussion_map(str(manifest), str(discussions))

        assert len(result["disc_A"]) == 3

    def test_caps_total_images(self, tmp_path):
        """Respects MAX_IMAGES_TOTAL cap (15)."""
        manifest = tmp_path / "manifest.json"
        discussions = tmp_path / "discussions.json"

        # 6 discussions x 3 images each = 18, should be capped to 15
        all_images = []
        all_discussions = []
        for d in range(6):
            msg_ids = [f"msg_{d}_{i}" for i in range(3)]
            all_discussions.append(_make_discussion(f"disc_{d}", f"Discussion {d}", msg_ids))
            for i, mid in enumerate(msg_ids):
                all_images.append(_make_image(mid, f"Image {d}-{i}", image_id=f"img_{d}_{i}"))

        _write_json(manifest, all_images)
        _write_json(discussions, {DiscussionKeys.DISCUSSIONS: all_discussions})

        result = build_image_discussion_map(str(manifest), str(discussions))

        total = sum(len(imgs) for imgs in result.values())
        assert total <= 15

    def test_returns_empty_dict_when_no_images(self, tmp_path):
        """Returns empty dict when manifest has no images."""
        manifest = tmp_path / "manifest.json"
        discussions = tmp_path / "discussions.json"

        _write_json(manifest, [])
        _write_json(discussions, {DiscussionKeys.DISCUSSIONS: [_make_discussion("d1", "Test", ["msg_1"])]})

        result = build_image_discussion_map(str(manifest), str(discussions))

        assert result == {}

    def test_handles_discussions_as_plain_list(self, tmp_path):
        """Works when discussions file is a plain list (not wrapped in {discussions: ...})."""
        manifest = tmp_path / "manifest.json"
        discussions = tmp_path / "discussions.json"

        _write_json(manifest, [_make_image("msg_1", "Test image")])
        _write_json(discussions, [_make_discussion("disc_A", "Test", ["msg_1"])])

        result = build_image_discussion_map(str(manifest), str(discussions))

        assert "disc_A" in result

    def test_raises_on_corrupt_manifest(self, tmp_path):
        """ValueError raised when manifest JSON is corrupt."""
        manifest = tmp_path / "manifest.json"
        manifest.write_text("not valid json{{{")
        discussions = tmp_path / "discussions.json"
        _write_json(discussions, {DiscussionKeys.DISCUSSIONS: []})

        with pytest.raises(ValueError, match="Failed to load image manifest"):
            build_image_discussion_map(str(manifest), str(discussions))

    def test_raises_on_corrupt_discussions(self, tmp_path):
        """ValueError raised when discussions JSON is corrupt."""
        manifest = tmp_path / "manifest.json"
        _write_json(manifest, [])
        discussions = tmp_path / "discussions.json"
        discussions.write_text("not valid json{{{")

        with pytest.raises(ValueError, match="Failed to load discussions"):
            build_image_discussion_map(str(manifest), str(discussions))


# ============================================================================
# image_descriptions_for TESTS
# ============================================================================


class TestImageDescriptionsFor:
    """Tests for flattening an image map into description strings."""

    def test_returns_descriptions_for_discussion(self):
        """Descriptions are flattened in order for the requested discussion."""
        image_map = {"disc_A": [_make_image("m1", "First image"), _make_image("m2", "Second image")]}

        assert image_descriptions_for("disc_A", image_map) == ["First image", "Second image"]

    def test_returns_empty_for_unknown_discussion(self):
        """Unknown discussion ids yield no descriptions."""
        assert image_descriptions_for("disc_missing", {"disc_A": [_make_image("m1")]}) == []

    def test_returns_empty_for_missing_inputs(self):
        """Empty id or empty map yields no descriptions."""
        assert image_descriptions_for("", {"disc_A": [_make_image("m1")]}) == []
        assert image_descriptions_for("disc_A", {}) == []

    def test_skips_images_without_description(self):
        """Images lacking a description are omitted."""
        image_map = {"disc_A": [_make_image("m1", None), _make_image("m2", "Kept")]}

        assert image_descriptions_for("disc_A", image_map) == ["Kept"]


# ============================================================================
# attach_image_descriptions TESTS
# ============================================================================


class _FakeSummarizedDiscussion:
    """Stand-in for SummarizedDiscussion (title + settable image_descriptions)."""

    def __init__(self, title: str):
        self.title = title
        self.image_descriptions = None


class _FakeResponse:
    """Stand-in for the newsletter response schema."""

    def __init__(self, primary_title: str, secondary_titles: list[str] | None = None):
        self.primary_discussion = _FakeSummarizedDiscussion(primary_title)
        self.secondary_discussions = [_FakeSummarizedDiscussion(t) for t in (secondary_titles or [])]


class TestAttachImageDescriptions:
    """Tests for attaching the structured image block to a newsletter response."""

    def test_attaches_to_primary_and_secondary_by_title(self):
        """Titles are resolved back to discussion ids and descriptions attached."""
        response = _FakeResponse("API Discussion", ["Architecture"])
        source = [
            _make_discussion("disc_A", "API Discussion", ["m1"]),
            _make_discussion("disc_B", "Architecture", ["m2"]),
        ]
        image_map = {
            "disc_A": [_make_image("m1", "Screenshot of API docs")],
            "disc_B": [_make_image("m2", "Architecture diagram")],
        }

        attached = attach_image_descriptions(response, image_map, source)

        assert attached == 2
        assert response.primary_discussion.image_descriptions == ["Screenshot of API docs"]
        assert response.secondary_discussions[0].image_descriptions == ["Architecture diagram"]

    def test_matches_title_case_insensitively(self):
        """Title resolution ignores case and surrounding whitespace."""
        response = _FakeResponse("  api discussion  ")
        source = [_make_discussion("disc_A", "API Discussion", ["m1"])]
        image_map = {"disc_A": [_make_image("m1", "Screenshot")]}

        assert attach_image_descriptions(response, image_map, source) == 1
        assert response.primary_discussion.image_descriptions == ["Screenshot"]

    def test_leaves_discussions_without_images_untouched(self):
        """Discussions with no matching images keep image_descriptions unset."""
        response = _FakeResponse("API Discussion", ["Unrelated Topic"])
        source = [
            _make_discussion("disc_A", "API Discussion", ["m1"]),
            _make_discussion("disc_B", "Unrelated Topic", ["m2"]),
        ]
        image_map = {"disc_A": [_make_image("m1", "Screenshot")]}

        attached = attach_image_descriptions(response, image_map, source)

        assert attached == 1
        assert response.secondary_discussions[0].image_descriptions is None

    def test_noop_without_map_or_sources(self):
        """Fail-soft: missing map or sources leaves the response untouched."""
        response = _FakeResponse("API Discussion")
        source = [_make_discussion("disc_A", "API Discussion", ["m1"])]

        assert attach_image_descriptions(response, None, source) == 0
        assert attach_image_descriptions(response, {}, source) == 0
        assert attach_image_descriptions(response, {"disc_A": [_make_image("m1")]}, None) == 0
        assert response.primary_discussion.image_descriptions is None
