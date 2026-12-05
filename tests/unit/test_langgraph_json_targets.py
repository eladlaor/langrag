"""Every graph target in langgraph.json must resolve to a compiled graph.

`langgraph dev` / LangGraph Studio load each "<file>:<attribute>" entry; a
dangling attribute only fails when someone opens Studio, so pin it here.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest
from langgraph.graph.state import CompiledStateGraph

REPO_ROOT = Path(__file__).resolve().parents[2]
LANGGRAPH_JSON = REPO_ROOT / "langgraph.json"
SRC_DIR = REPO_ROOT / "src"


def _graph_targets() -> list[tuple[str, str, str]]:
    config = json.loads(LANGGRAPH_JSON.read_text())
    targets = []
    for name, target in config["graphs"].items():
        file_part, attribute = target.split(":")
        module_path = (REPO_ROOT / file_part).resolve().relative_to(SRC_DIR).with_suffix("")
        targets.append((name, ".".join(module_path.parts), attribute))
    return targets


@pytest.mark.parametrize(("graph_name", "module_name", "attribute"), _graph_targets())
def test_langgraph_json_target_resolves_to_compiled_graph(graph_name: str, module_name: str, attribute: str):
    module = importlib.import_module(module_name)

    assert hasattr(module, attribute), f"langgraph.json graph '{graph_name}' points at missing {module_name}:{attribute}"
    assert isinstance(getattr(module, attribute), CompiledStateGraph)
