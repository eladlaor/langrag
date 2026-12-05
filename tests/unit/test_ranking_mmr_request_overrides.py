"""Per-request newsletter-ranking MMR overrides vs. server defaults.

An omitted `enable_mmr_diversity` / `mmr_lambda` must stay None all the way to
the ranker so RANKING_ENABLE_MMR_DIVERSITY / RANKING_MMR_LAMBDA apply; an
explicit value must reach the ranker on both the per-chat and the cross-chat
(consolidated) ranking paths.
"""

from __future__ import annotations

from custom_types.api_schemas import PeriodicNewsletterRequest
from graphs.single_chat_analyzer.state import create_single_chat_state
from graphs.state_keys import OrchestratorKeys, RankerKeys, SingleChatKeys
from graphs.subgraphs.state import create_ranker_state_from_single_chat

BASE_REQUEST = {
    "start_date": "2025-10-01",
    "end_date": "2025-10-14",
    "data_source_name": "langtalks",
    "whatsapp_chat_names_to_include": ["LangTalks Community"],
    "desired_language_for_summary": "english",
    "summary_format": "langtalks_format",
}


def _single_chat_state(**overrides):
    state = create_single_chat_state(
        chat_name="LangTalks Community",
        data_source_name="langtalks",
        start_date="2025-10-01",
        end_date="2025-10-14",
        output_dir="/tmp/out",
        summary_format="langtalks_format",
        **overrides,
    )
    state[SingleChatKeys.SEPARATE_DISCUSSIONS_FILE_PATH] = "/tmp/out/discussions.json"
    state[SingleChatKeys.DISCUSSIONS_RANKING_DIR] = "/tmp/out/ranking"
    state[SingleChatKeys.EXPECTED_DISCUSSIONS_RANKING_FILE] = "/tmp/out/ranking/ranking.json"
    return state


def test_request_mmr_fields_default_to_none_so_server_default_applies():
    request = PeriodicNewsletterRequest(**BASE_REQUEST)

    assert request.enable_mmr_diversity is None
    assert request.mmr_lambda is None


def test_orchestrator_state_carries_request_mmr_values():
    from api.newsletter_gen import build_orchestrator_state

    request = PeriodicNewsletterRequest(**BASE_REQUEST, enable_mmr_diversity=False, mmr_lambda=0.3)
    state = build_orchestrator_state(request, "/tmp/out")

    assert state[OrchestratorKeys.ENABLE_MMR_DIVERSITY] is False
    assert state[OrchestratorKeys.MMR_LAMBDA] == 0.3


def test_orchestrator_state_leaves_omitted_mmr_values_unset():
    from api.newsletter_gen import build_orchestrator_state

    state = build_orchestrator_state(PeriodicNewsletterRequest(**BASE_REQUEST), "/tmp/out")

    assert state[OrchestratorKeys.ENABLE_MMR_DIVERSITY] is None
    assert state[OrchestratorKeys.MMR_LAMBDA] is None


def test_single_chat_ranker_state_carries_explicit_mmr_values():
    ranker_state = create_ranker_state_from_single_chat(_single_chat_state(enable_mmr_diversity=False, mmr_lambda=0.25))

    assert ranker_state[RankerKeys.ENABLE_MMR_DIVERSITY] is False
    assert ranker_state[RankerKeys.MMR_LAMBDA] == 0.25


def test_single_chat_ranker_state_leaves_omitted_mmr_values_unset():
    ranker_state = create_ranker_state_from_single_chat(_single_chat_state())

    assert ranker_state[RankerKeys.ENABLE_MMR_DIVERSITY] is None
    assert ranker_state[RankerKeys.MMR_LAMBDA] is None
