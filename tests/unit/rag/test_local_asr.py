"""Local transcription route: mlx-whisper on the Mac GPU plus pyannote speaker turns.

Both tools run as subprocesses; these tests replace the subprocess runner, so no
model, GPU or network is touched.
"""

import json
import subprocess
from pathlib import Path

import pytest

from constants import LOCAL_ASR_MLX_WHISPER_REQUIREMENT, LOCAL_ASR_MODEL_BY_LANGUAGE, LOCAL_DIARIZATION_MODEL
from rag.transcription.local_asr import DIARIZE_SCRIPT, LocalAsr, LocalAsrError
from rag.transcription.local_transcripts import SEGMENTS_FILENAME, TURNS_FILENAME


class FakeRunner:
    """Records commands and plays the tool: writes the file the real tool would write."""

    def __init__(self, raw_segments: list[dict] | None = None, fail: bool = False) -> None:
        self.commands: list[list[str]] = []
        self.raw_segments = raw_segments if raw_segments is not None else [{"start": 0.0, "end": 2.004, "text": " שלום "}, {"start": 2.004, "end": 3.0, "text": "  "}, {"start": 3.0, "end": 5.5, "text": "עולם"}]
        self.fail = fail

    def __call__(self, command: list[str], **kwargs) -> subprocess.CompletedProcess:
        self.commands.append(command)
        if self.fail:
            raise subprocess.CalledProcessError(1, command, stderr="model exploded")
        if "--output-dir" in command:
            out = Path(command[command.index("--output-dir") + 1]) / f"{command[command.index('--output-name') + 1]}.json"
            out.write_text(json.dumps({"text": "x", "segments": self.raw_segments}), encoding="utf-8")
        else:
            Path(command[-1]).write_text(json.dumps([{"start": 0.0, "end": 5.5, "speaker": "SPEAKER_00"}]))
        return subprocess.CompletedProcess(command, 0, "", "")


def _asr(runner: FakeRunner, language: str = "he") -> LocalAsr:
    return LocalAsr(language=language, run=runner, which=lambda name: f"/bin/{name}")


def test_transcribe_runs_pinned_mlx_whisper_with_the_hebrew_model_and_writes_segments(tmp_path):
    runner = FakeRunner()
    audio = tmp_path / "ep.mp3"

    path = _asr(runner).transcribe(audio, tmp_path / "ep")

    command = runner.commands[0]
    assert command[:3] == ["/bin/uvx", "--from", LOCAL_ASR_MLX_WHISPER_REQUIREMENT]
    assert command[command.index("--model") + 1] == LOCAL_ASR_MODEL_BY_LANGUAGE["he"]
    assert command[command.index("--language") + 1] == "he"
    assert path == tmp_path / "ep" / SEGMENTS_FILENAME
    # Blank segments are dropped, text is trimmed, times rounded; the raw tool output is removed.
    assert json.loads(path.read_text(encoding="utf-8")) == [{"start": 0.0, "end": 2.0, "text": "שלום"}, {"start": 3.0, "end": 5.5, "text": "עולם"}]
    assert sorted(p.name for p in (tmp_path / "ep").iterdir()) == [SEGMENTS_FILENAME]


def test_transcribe_with_no_text_fails(tmp_path):
    with pytest.raises(LocalAsrError, match="no text"):
        _asr(FakeRunner(raw_segments=[{"start": 0.0, "end": 1.0, "text": " "}])).transcribe(tmp_path / "ep.mp3", tmp_path / "ep")


def test_a_language_without_a_local_model_fails_fast():
    with pytest.raises(LocalAsrError, match="no local ASR model"):
        _asr(FakeRunner(), language="en")


def test_diarize_runs_the_tracked_pyannote_script_in_an_isolated_env(tmp_path):
    runner = FakeRunner()
    (tmp_path / "ep").mkdir()

    path = _asr(runner).diarize(tmp_path / "ep.mp3", tmp_path / "ep")

    command = runner.commands[0]
    assert command[:3] == ["/bin/uv", "run", "--no-project"]
    assert any(arg.startswith("pyannote.audio==") for arg in command)
    assert str(DIARIZE_SCRIPT) in command and DIARIZE_SCRIPT.is_file()
    assert command[command.index("--model") + 1] == LOCAL_DIARIZATION_MODEL
    assert path == tmp_path / "ep" / TURNS_FILENAME
    assert json.loads(path.read_text())[0]["speaker"] == "SPEAKER_00"


def test_a_failing_tool_raises_with_its_stderr(tmp_path):
    with pytest.raises(LocalAsrError, match="model exploded"):
        _asr(FakeRunner(fail=True)).transcribe(tmp_path / "ep.mp3", tmp_path / "ep")


def test_a_missing_uv_binary_fails_fast():
    with pytest.raises(LocalAsrError, match="not on PATH"):
        LocalAsr(language="he", run=FakeRunner(), which=lambda name: None)
