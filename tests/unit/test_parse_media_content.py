"""
Unit tests for the parse_media_content node's media-to-text inlining.

The node vision-describes images and writes each description back INTO the raw
message stream so media participates in preprocessing, discussion separation and
ranking as ordinary text. These tests cover that rewrite and its fail-soft path.
"""

import json


from constants import MatrixMessageType
from custom_types.common import ImageMetadata
from custom_types.field_keys import DecryptionResultKeys
from graphs.single_chat_analyzer.parse_media_content import _inline_descriptions_into_raw_messages


# ============================================================================
# TEST DATA HELPERS
# ============================================================================


def _make_raw_image_message(event_id: str, body: str = "IMG_1234.jpg") -> dict:
    """Create a raw Matrix m.image message dict."""
    return {
        DecryptionResultKeys.EVENT_ID: event_id,
        DecryptionResultKeys.SENDER: "@user:beeper.local",
        DecryptionResultKeys.ORIGIN_SERVER_TS: 1700000000000,
        DecryptionResultKeys.CONTENT: {
            DecryptionResultKeys.MSGTYPE: MatrixMessageType.IMAGE,
            DecryptionResultKeys.BODY: body,
            DecryptionResultKeys.URL: "mxc://beeper.local/abc123",
        },
    }


def _make_raw_text_message(event_id: str, body: str = "hello world") -> dict:
    """Create a raw Matrix m.text message dict."""
    return {
        DecryptionResultKeys.EVENT_ID: event_id,
        DecryptionResultKeys.SENDER: "@user:beeper.local",
        DecryptionResultKeys.ORIGIN_SERVER_TS: 1700000001000,
        DecryptionResultKeys.CONTENT: {
            DecryptionResultKeys.MSGTYPE: MatrixMessageType.TEXT,
            DecryptionResultKeys.BODY: body,
        },
    }


def _make_described_image(message_id: str, description: str | None = "A chart showing token costs") -> ImageMetadata:
    """Create ImageMetadata carrying a vision description."""
    return ImageMetadata(
        image_id="img_1",
        mxc_url="mxc://beeper.local/abc123",
        message_id=message_id,
        description=description,
        filename="test.png",
        timestamp=1700000000000,
        sender_id="@user:beeper.local",
        chat_name="LangTalks Community",
        data_source_name="langtalks",
    )


# ============================================================================
# _inline_descriptions_into_raw_messages TESTS
# ============================================================================


class TestInlineDescriptionsIntoRawMessages:
    """Tests for rewriting image bodies with their vision descriptions."""

    def test_replaces_image_body_with_description(self):
        """The m.image body becomes the vision description."""
        raw = [_make_raw_image_message("$evt_1")]
        images = [_make_described_image("$evt_1", "A chart showing token costs")]

        count = _inline_descriptions_into_raw_messages(raw, images)

        assert count == 1
        assert raw[0][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "A chart showing token costs"

    def test_preserves_message_identity_fields(self):
        """event_id, sender and timestamp survive the rewrite untouched."""
        raw = [_make_raw_image_message("$evt_1")]
        images = [_make_described_image("$evt_1")]

        _inline_descriptions_into_raw_messages(raw, images)

        assert raw[0][DecryptionResultKeys.EVENT_ID] == "$evt_1"
        assert raw[0][DecryptionResultKeys.SENDER] == "@user:beeper.local"
        assert raw[0][DecryptionResultKeys.ORIGIN_SERVER_TS] == 1700000000000
        # msgtype is intentionally left as m.image; only the body is rewritten
        assert raw[0][DecryptionResultKeys.CONTENT][DecryptionResultKeys.MSGTYPE] == MatrixMessageType.IMAGE

    def test_leaves_text_messages_untouched(self):
        """Non-image messages are never modified."""
        raw = [_make_raw_text_message("$evt_text", "original text"), _make_raw_image_message("$evt_img")]
        images = [_make_described_image("$evt_img", "Described image")]

        count = _inline_descriptions_into_raw_messages(raw, images)

        assert count == 1
        assert raw[0][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "original text"
        assert raw[1][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "Described image"

    def test_skips_images_without_description(self):
        """An image with no description keeps its original body."""
        raw = [_make_raw_image_message("$evt_1", body="IMG_0001.jpg")]
        images = [_make_described_image("$evt_1", description=None)]

        count = _inline_descriptions_into_raw_messages(raw, images)

        assert count == 0
        assert raw[0][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "IMG_0001.jpg"

    def test_skips_unmatched_event_ids(self):
        """Descriptions only land on the message that carried the image."""
        raw = [_make_raw_image_message("$evt_other", body="IMG_0002.jpg")]
        images = [_make_described_image("$evt_1", "Described image")]

        count = _inline_descriptions_into_raw_messages(raw, images)

        assert count == 0
        assert raw[0][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "IMG_0002.jpg"

    def test_returns_zero_when_no_described_images(self):
        """No described images means no rewrite at all."""
        raw = [_make_raw_image_message("$evt_1", body="IMG_0003.jpg")]

        assert _inline_descriptions_into_raw_messages(raw, []) == 0
        assert raw[0][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "IMG_0003.jpg"

    def test_handles_multiple_images(self):
        """Each described image is inlined into its own message."""
        raw = [
            _make_raw_image_message("$evt_1"),
            _make_raw_text_message("$evt_2"),
            _make_raw_image_message("$evt_3"),
        ]
        images = [
            _make_described_image("$evt_1", "First diagram"),
            _make_described_image("$evt_3", "Second diagram"),
        ]

        count = _inline_descriptions_into_raw_messages(raw, images)

        assert count == 2
        assert raw[0][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "First diagram"
        assert raw[2][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "Second diagram"

    def test_tolerates_malformed_entries(self):
        """Non-dict entries and messages without content are skipped, not fatal."""
        raw = ["not a dict", {DecryptionResultKeys.EVENT_ID: "$evt_no_content"}, _make_raw_image_message("$evt_1")]
        images = [_make_described_image("$evt_1", "Described image")]

        count = _inline_descriptions_into_raw_messages(raw, images)

        assert count == 1
        assert raw[2][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "Described image"


# ============================================================================
# ROUND-TRIP: inlined media survives JSON persistence
# ============================================================================


class TestInlinedStreamRoundTrip:
    """The rewritten stream is what preprocess_messages later reads off disk."""

    def test_rewritten_stream_round_trips_through_json(self, tmp_path):
        """Descriptions persist through the JSON write/read the node performs."""
        raw = [_make_raw_image_message("$evt_1"), _make_raw_text_message("$evt_2", "plain message")]
        images = [_make_described_image("$evt_1", "A chart showing token costs")]

        _inline_descriptions_into_raw_messages(raw, images)

        extracted_file = tmp_path / "extracted.json"
        extracted_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        reloaded = json.loads(extracted_file.read_text(encoding="utf-8"))

        bodies = [m[DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] for m in reloaded]
        assert bodies == ["A chart showing token costs", "plain message"]

    def test_handles_non_ascii_descriptions(self, tmp_path):
        """Hebrew descriptions survive the rewrite and JSON round-trip."""
        raw = [_make_raw_image_message("$evt_1")]
        images = [_make_described_image("$evt_1", "תרשים שמראה עלויות טוקנים")]

        _inline_descriptions_into_raw_messages(raw, images)

        extracted_file = tmp_path / "extracted.json"
        extracted_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        reloaded = json.loads(extracted_file.read_text(encoding="utf-8"))

        assert reloaded[0][DecryptionResultKeys.CONTENT][DecryptionResultKeys.BODY] == "תרשים שמראה עלויות טוקנים"
