"""
Image-to-Discussion Association Helpers

Maps extracted images to discussions by matching ImageMetadata.message_id to
Discussion.messages[].id, and flattens that map into the structured
image_descriptions block rendered in per-chat and consolidated newsletters.

These are pure helpers (no graph node). Media content itself is inlined into the
message stream by the parse_media_content node, so images participate in
separation and ranking as ordinary text; this module supplies only the
structured rendering block built from the image manifest.
"""

import json
import logging
from collections import defaultdict

from constants import MAX_IMAGES_PER_DISCUSSION, MAX_IMAGES_TOTAL
from custom_types.field_keys import DiscussionKeys, ImageKeys

logger = logging.getLogger(__name__)


def image_descriptions_for(discussion_id: str, image_map: dict[str, list[dict]]) -> list[str]:
    """
    Return the image-description strings for a discussion id.

    Flattens the per-image dicts from an image map down to their description
    strings. Shared by the per-chat generation path and the consolidated
    assembler so both render the same structured block.

    Args:
        discussion_id: The discussion to look up.
        image_map: discussion_id -> list of image description dicts.

    Returns:
        Description strings, or an empty list when there are no images or no id.
    """
    if not discussion_id or not image_map:
        return []
    images = image_map.get(discussion_id, [])
    return [img[ImageKeys.DESCRIPTION] for img in images if img.get(ImageKeys.DESCRIPTION)]


def _resolve_discussion_id_by_title(title: str, source_discussions: list[dict]) -> str:
    """
    Resolve an LLM-produced discussion title back to its source discussion id.

    The newsletter response schema carries titles, not ids, so recover the id the
    same way the consolidated assembler does: exact title match, then substring.

    Returns:
        The matching discussion id, or an empty string when nothing matches.
    """
    key = (title or "").strip().lower()
    if not key:
        return ""

    by_title: dict[str, str] = {}
    for disc in source_discussions:
        disc_title = (disc.get(DiscussionKeys.TITLE) or "").strip().lower()
        disc_id = disc.get(DiscussionKeys.ID)
        if disc_title and disc_id:
            by_title[disc_title] = disc_id

    if key in by_title:
        return by_title[key]

    for disc_title, disc_id in by_title.items():
        if key in disc_title or disc_title in key:
            return disc_id

    return ""


def attach_image_descriptions(response, image_map: dict[str, list[dict]] | None, source_discussions: list[dict] | None) -> int:
    """
    Attach the structured image_descriptions block to each summarized discussion.

    Mutates the newsletter response in place so the renderer emits the same
    "Images shared" block for per-chat newsletters that consolidated ones get.
    Media text is separately inlined into the message stream by parse_media_content;
    this only supplies the structured rendering block.

    Fail-soft: returns 0 and leaves the response untouched when there is no map,
    no source discussions, or the response has no recognizable discussions.

    Args:
        response: Newsletter response model (mutated in place).
        image_map: discussion_id -> list of image description dicts.
        source_discussions: Source discussions carrying ids and titles.

    Returns:
        Number of discussions that received a non-empty image_descriptions list.
    """
    if not image_map or not source_discussions or response is None:
        return 0

    summarized = []
    primary = getattr(response, "primary_discussion", None)
    if primary is not None:
        summarized.append(primary)
    summarized.extend(getattr(response, "secondary_discussions", None) or [])

    attached = 0
    for discussion in summarized:
        title = getattr(discussion, DiscussionKeys.TITLE, None)
        if not title:
            continue
        disc_id = _resolve_discussion_id_by_title(title, source_discussions)
        descriptions = image_descriptions_for(disc_id, image_map)
        if descriptions:
            discussion.image_descriptions = descriptions
            attached += 1

    logger.info(f"Attached image descriptions to {attached}/{len(summarized)} summarized discussions")
    return attached

def build_image_discussion_map(manifest_path: str, discussions_path: str) -> dict[str, list[dict]]:
    """
    Build mapping of discussion_id -> list of image description dicts.

    Matches images to discussions by comparing ImageMetadata.message_id
    against Discussion.messages[].id.

    Returns:
        Dict mapping discussion_id to list of dicts with description, filename, timestamp.
        Empty dict if no matches found.
    """
    try:
        with open(manifest_path, encoding="utf-8") as f:
            images = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        raise ValueError(f"Failed to load image manifest from {manifest_path}: {e}") from e

    try:
        with open(discussions_path, encoding="utf-8") as f:
            discussions_data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        raise ValueError(f"Failed to load discussions from {discussions_path}: {e}") from e

    discussions = discussions_data.get(DiscussionKeys.DISCUSSIONS, discussions_data) if isinstance(discussions_data, dict) else discussions_data

    # Build message_id -> discussion_id lookup from all discussions
    message_to_discussion: dict[str, str] = {}
    for disc in discussions:
        disc_id = disc.get(DiscussionKeys.ID)
        if not disc_id:
            continue
        for msg in disc.get(DiscussionKeys.MESSAGES, []):
            msg_id = msg.get(DiscussionKeys.ID)
            if msg_id:
                message_to_discussion[msg_id] = disc_id

    # Match images to discussions
    raw_map: dict[str, list[dict]] = defaultdict(list)
    for image in images:
        description = image.get(ImageKeys.DESCRIPTION)
        message_id = image.get(ImageKeys.MESSAGE_ID)
        if not description or not message_id:
            continue

        disc_id = message_to_discussion.get(message_id)
        if disc_id:
            raw_map[disc_id].append({
                ImageKeys.DESCRIPTION: description,
                ImageKeys.FILENAME: image.get(ImageKeys.FILENAME, ""),
                ImageKeys.TIMESTAMP: image.get(ImageKeys.TIMESTAMP),
                ImageKeys.IMAGE_ID: image.get(ImageKeys.IMAGE_ID, ""),
            })

    # Apply caps: max per discussion and total
    result: dict[str, list[dict]] = {}
    total_count = 0
    for disc_id, img_list in raw_map.items():
        capped = img_list[:MAX_IMAGES_PER_DISCUSSION]
        remaining_budget = MAX_IMAGES_TOTAL - total_count
        if remaining_budget <= 0:
            break
        capped = capped[:remaining_budget]
        result[disc_id] = capped
        total_count += len(capped)

    return result

