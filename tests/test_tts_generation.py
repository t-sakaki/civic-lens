"""TTSのモデル切替・費用上限・Google側エラーの表示（外部通信なし）。"""
from types import SimpleNamespace as NS

import pytest

import cost_guard
import gemini_models
import voice_panel


class APIError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__("private Google response")


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.delenv("GEMINI_MODELS_TTS", raising=False)
    monkeypatch.delenv("GEMINI_TTS_MODEL", raising=False)
    cost_guard.reset_state()
    yield
    cost_guard.reset_state()


def response():
    # 音声が必ず先頭のpartにあるとは限らない。
    return NS(candidates=[NS(content=NS(parts=[
        NS(inline_data=None),
        NS(inline_data=NS(data=b"\x01\x00" * 10, mime_type="audio/pcm;rate=24000")),
    ]))])


@pytest.mark.parametrize("vertexai", [False, True])
def test_falls_back_when_primary_model_is_unavailable(vertexai):
    calls = []

    def generate(**kwargs):
        calls.append(kwargs["model"])
        if len(calls) == 1:
            raise APIError(404)
        return response()

    client = NS(vertexai=vertexai, models=NS(generate_content=generate))
    assert voice_panel._synthesize_line(client, "Kore", "確認です。") == b"\x01\x00" * 10
    assert calls == gemini_models.tts_model_chain(vertexai)
    assert cost_guard.usage("tts")["count"] == 2


def test_preserves_explicit_model_configuration(monkeypatch):
    monkeypatch.setenv("GEMINI_TTS_MODEL", "custom-tts")
    assert gemini_models.tts_model_chain() == ["custom-tts"]
    monkeypatch.setenv("GEMINI_MODELS_TTS", " first, second, first ")
    assert gemini_models.tts_model_chain() == ["first", "second"]


def test_tts_can_use_vertex_without_using_the_gemini_api_key(monkeypatch):
    monkeypatch.setenv("GEMINI_TTS_VERTEX_LOCATION", "global")
    vertex_client = object()

    def make_client(project, location):
        assert (project, location) == ("test-project", "global")
        return vertex_client

    monkeypatch.setattr(voice_panel, "_vertex_tts_client", make_client)
    assert voice_panel.tts_client(NS(project_id="test-project")) is vertex_client


def test_budget_stops_fallback(monkeypatch):
    monkeypatch.setenv("TTS_DAILY_CALL_LIMIT", "1")
    calls = []

    def generate(**kwargs):
        calls.append(kwargs)
        raise APIError(429)

    with pytest.raises(cost_guard.BudgetExceeded):
        voice_panel._synthesize_line(NS(models=NS(generate_content=generate)), "Kore", "確認")
    assert len(calls) == 1


def test_rejects_response_without_audio():
    client = NS(models=NS(generate_content=lambda **kwargs: NS(candidates=[])))
    with pytest.raises(RuntimeError, match="no audio"):
        voice_panel._synthesize_line(client, "Kore", "確認")


def test_account_wide_spending_cap_does_not_retry_another_model():
    calls = []
    error = APIError(429)
    error.args = ("Your billing account has exceeded its monthly spending cap.",)

    def generate(**kwargs):
        calls.append(kwargs)
        raise error

    with pytest.raises(APIError):
        voice_panel._synthesize_line(NS(models=NS(generate_content=generate)), "Kore", "確認")
    assert len(calls) == 1
    assert "請求先全体の月額利用上限" in voice_panel.synthesis_error_detail(error)


@pytest.mark.parametrize("code,expected", [(429, "利用枠"), (403, "権限"), (404, "リージョン")])
def test_error_details_explain_recovery_without_leaking_response(code, expected):
    detail = voice_panel.synthesis_error_detail(APIError(code))
    assert expected in detail
    assert "private" not in detail
