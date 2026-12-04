"""Unit tests for translation providers, Gemini integration, and Chinese homophone checking."""

from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel

from app.languages import Language
from app.translation.homophones import (
    COMMON_CHINESE_HOMOPHONE_MAP,
    get_homophone_cleaning_prompt,
    get_homophone_translation_prompt,
)
from app.translation.providers import (
    DeepSeekProvider,
    GeminiProvider,
    MockProvider,
    OpenAIProvider,
    ProviderError,
    TokenOverflowError,
    make_provider,
)
from app.translation.schemas import (
    BatchItem,
    BatchTranslateResult,
    CleanResult,
    CleanedLine,
    HomophoneCorrection,
    TermSuggestion,
    TranslateResult,
    TranslatedLine,
)
from app.translation.translator import FilmContext, Translator


class DummySchema(BaseModel):
    id: int
    text: str


def test_make_provider_defaults_and_options():
    # Mock provider
    p_mock = make_provider("mock")
    assert isinstance(p_mock, MockProvider)
    assert p_mock.name == "mock"

    # DeepSeek provider with key
    with patch("app.translation.providers.settings", MagicMock(deepseek_api_key="mock-key")), patch("openai.OpenAI"):
        p_deepseek = make_provider("deepseek", model="deepseek-flash")
        assert isinstance(p_deepseek, DeepSeekProvider)
        assert p_deepseek.name == "deepseek"
        assert p_deepseek._model == "deepseek-flash"

    # OpenAI provider with key
    with patch("app.translation.providers.settings", MagicMock(openai_api_key="mock-key")), patch("openai.OpenAI"):
        p_openai = make_provider("openai", model="gpt-4o-mini")
        assert isinstance(p_openai, OpenAIProvider)
        assert p_openai.name == "openai"
        assert p_openai._model == "gpt-4o-mini"

    # Invalid provider
    with pytest.raises(ValueError, match="TRANSLATOR_PROVIDER không hợp lệ"):
        make_provider("invalid_provider")


def test_deepseek_provider_missing_api_key(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    with patch("app.translation.providers.settings", MagicMock(deepseek_api_key="")):
        with pytest.raises(ProviderError, match="Chưa cấu hình DEEPSEEK_API_KEY"):
            DeepSeekProvider()


def test_deepseek_provider_complete_success(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "stop"
    mock_choice.message.content = '{"id": 1, "text": "DeepSeek翻译测试"}'
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.create.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = DeepSeekProvider()
        result = provider.complete("system instruction", "user prompt", DummySchema)
        assert result.id == 1
        assert result.text == "DeepSeek翻译测试"


def test_deepseek_provider_json_markdown_fallback(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "stop"
    mock_choice.message.content = '```json\n{"id": 2, "text": "Markdown Codeblock Cleaned"}\n```'
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.create.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = DeepSeekProvider()
        result = provider.complete("system instruction", "user prompt", DummySchema)
        assert result.id == 2
        assert result.text == "Markdown Codeblock Cleaned"


def test_deepseek_provider_complete_batch(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "stop"
    mock_choice.message.content = '{"items": [{"id": 10, "fixed_src": "你好", "trans": "Hello"}]}'
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.create.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = DeepSeekProvider()
        items = provider.complete_batch("system", "user")
        assert len(items) == 1
        assert items[0].id == 10
        assert items[0].fixed_src == "你好"
        assert items[0].trans == "Hello"


def test_deepseek_provider_extract_global_context(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.message.content = "Genre: Drama. Setting: Ancient China."
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.create.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = DeepSeekProvider()
        context = provider.extract_global_context("system", "user")
        assert "Ancient China" in context


def test_deepseek_provider_fallback_on_api_error_succeeds(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    mock_settings = MagicMock(
        deepseek_api_key="test-deepseek-key",
        deepseek_base_url="https://api.deepseek.com/v1",
        deepseek_model="deepseek-flash",
        deepseek_fallback_models="deepseek-v4-pro",
        translate_temperature=0.3,
        translate_max_tokens=8192,
    )

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "stop"
    mock_choice.message.content = '{"id": 1, "text": "Fallback Pro OK"}'
    mock_response = MagicMock(choices=[mock_choice])

    # First attempt fails on deepseek-flash, second succeeds on deepseek-v4-pro
    mock_client.chat.completions.create.side_effect = [
        Exception("503 Service Unavailable"),
        mock_response,
    ]

    with patch("app.translation.providers.settings", mock_settings), patch("openai.OpenAI", return_value=mock_client):
        DeepSeekProvider._shared_model_idx = 0
        provider = DeepSeekProvider()
        assert provider._models == ["deepseek-flash", "deepseek-v4-pro"]

        result = provider.complete("system instruction", "user prompt", DummySchema)
        assert result.id == 1
        assert result.text == "Fallback Pro OK"
        assert provider._model == "deepseek-v4-pro"


def test_gemini_provider_missing_api_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    with patch("app.translation.providers.settings", MagicMock(gemini_api_key="")):
        with pytest.raises(ProviderError, match="Chưa cấu hình GEMINI_API_KEY"):
            GeminiProvider()


def test_gemini_provider_complete_success(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.candidates = [MagicMock(finish_reason="STOP")]
    mock_response.parsed = DummySchema(id=1, text="测试文本")
    mock_client.models.generate_content.return_value = mock_response

    with patch("google.genai.Client", return_value=mock_client):
        provider = GeminiProvider()
        result = provider.complete("system instruction", "user prompt", DummySchema)
        assert result.id == 1
        assert result.text == "测试文本"


def test_gemini_provider_json_text_fallback(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_response.candidates = [MagicMock(finish_reason="STOP")]
    mock_response.parsed = None
    mock_response.text = '```json\n{"id": 2, "text": "已修复同音字"}\n```'
    mock_client.models.generate_content.return_value = mock_response

    with patch("google.genai.Client", return_value=mock_client):
        provider = GeminiProvider()
        result = provider.complete("system instruction", "user prompt", DummySchema)
        assert result.id == 2
        assert result.text == "已修复同音字"


def test_gemini_provider_safety_refusal(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")

    mock_client = MagicMock()
    mock_response = MagicMock()
    mock_candidate = MagicMock()
    mock_candidate.finish_reason = "SAFETY"
    mock_response.candidates = [mock_candidate]
    mock_client.models.generate_content.return_value = mock_response

    with patch("google.genai.Client", return_value=mock_client):
        provider = GeminiProvider()
        with pytest.raises(ProviderError, match="an toàn"):
            provider.complete("system", "user", DummySchema)


def test_openai_provider_missing_api_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "")
    with patch("app.translation.providers.settings", MagicMock(openai_api_key="")):
        with pytest.raises(ProviderError, match="Chưa cấu hình OPENAI_API_KEY"):
            OpenAIProvider()


def test_openai_provider_complete_success(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "stop"
    mock_choice.message.refusal = None
    mock_choice.message.parsed = DummySchema(id=1, text="Xin chào thế giới")
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.parse.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = OpenAIProvider()
        result = provider.complete("system", "user", DummySchema)
        assert result.id == 1
        assert result.text == "Xin chào thế giới"


def test_openai_provider_json_fallback(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "stop"
    mock_choice.message.refusal = None
    mock_choice.message.parsed = None
    mock_choice.message.content = '```json\n{"id": 2, "text": "Phụ đề dịch"}\n```'
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.parse.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = OpenAIProvider()
        result = provider.complete("system", "user", DummySchema)
        assert result.id == 2
        assert result.text == "Phụ đề dịch"


def test_openai_provider_refusal(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.message.refusal = "Nội dung vi phạm chính sách"
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.parse.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = OpenAIProvider()
        with pytest.raises(ProviderError, match="an toàn"):
            provider.complete("system", "user", DummySchema)


def test_openai_provider_token_overflow(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "length"
    mock_choice.message.refusal = None
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.parse.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = OpenAIProvider()
        with pytest.raises(TokenOverflowError, match="max_tokens"):
            provider.complete("system", "user", DummySchema)


def test_openai_provider_extract_global_context(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.message.content = "Bối cảnh: Phim cổ trang Trung Quốc"
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.create.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = OpenAIProvider()
        ctx = provider.extract_global_context("system", "user")
        assert "Phim cổ trang" in ctx


def test_openai_provider_complete_batch(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "stop"
    mock_choice.message.refusal = None
    mock_choice.message.parsed = BatchTranslateResult(
        items=[BatchItem(id=1, fixed_src="你好", trans="Chào bạn")]
    )
    mock_response = MagicMock(choices=[mock_choice])
    mock_client.chat.completions.parse.return_value = mock_response

    with patch("openai.OpenAI", return_value=mock_client):
        provider = OpenAIProvider()
        items = provider.complete_batch("system", "user")
        assert len(items) == 1
        assert items[0].id == 1
        assert items[0].trans == "Chào bạn"



def test_chinese_homophone_prompts():
    zh_prompt = get_homophone_cleaning_prompt("zh")
    assert "CHINESE HOMOPHONE ERROR CHECKING" in zh_prompt
    assert "同音字" in zh_prompt
    assert "顾总" in zh_prompt
    assert "homophone_corrections" in zh_prompt

    # For non-Chinese, prompt should be empty
    en_prompt = get_homophone_cleaning_prompt("en")
    assert en_prompt == ""

    # Translation prompt for Chinese
    zh_trans_prompt = get_homophone_translation_prompt("zh")
    assert "Chinese Homophone Context Awareness" in zh_trans_prompt


def test_chinese_homophone_common_map():
    assert "他" in COMMON_CHINESE_HOMOPHONE_MAP
    assert "在" in COMMON_CHINESE_HOMOPHONE_MAP
    assert "顾总" in COMMON_CHINESE_HOMOPHONE_MAP
    assert "权力" in COMMON_CHINESE_HOMOPHONE_MAP
    assert COMMON_CHINESE_HOMOPHONE_MAP["顾总"]["confusions"] == ["雇总"]


def test_mock_provider_clean_and_translate_with_homophones():
    provider = MockProvider()
    film = FilmContext(name="Thần Vương Trở Lại", characters="Diệp Thiên (nam chính), Cố Tuyết (nữ chính)")
    translator = Translator(provider, film)

    input_lines = [
        {"id": 1, "text": "雇总，材料准备好了。"},
        {"id": 2, "text": "在见。"},
    ]
    clean_res = translator.clean(input_lines, source_language="zh")
    assert len(clean_res.lines) == 2
    assert clean_res.lines[0].id == 1
    assert clean_res.homophone_corrections == []

    vi_lang = Language("vi", "Tiếng Việt", "Vietnamese", "Arial", "Noto Sans", None, 36)
    trans_res = translator.translate([{"id": 1, "text": clean_res.lines[0].text}], vi_lang, source_language="zh")
    assert len(trans_res.lines) == 1
    assert trans_res.lines[0].id == 1


def test_clean_result_schema_with_homophone_corrections():
    data = {
        "lines": [{"id": 1, "text": "顾总，这是合同。", "unclear": False}],
        "new_terms": [{"term": "顾总", "note": "Tổng tài Cố Dạ Bạch"}],
        "homophone_corrections": [
            {
                "id": 1,
                "original": "雇总",
                "corrected": "顾总",
                "pinyin": "gù zǒng",
                "explanation": "Tên nhân vật Tổng tài họ Cố bị ASR nhận diện nhầm thành 雇 (thuê)",
            }
        ],
    }
    result = CleanResult.model_validate(data)
    assert len(result.lines) == 1
    assert len(result.homophone_corrections) == 1
    corr = result.homophone_corrections[0]
    assert corr.id == 1
    assert corr.original == "雇总"
    assert corr.corrected == "顾总"
    assert corr.pinyin == "gù zǒng"


def test_gemini_fallback_on_api_error_succeeds(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")
    mock_settings = MagicMock(
        gemini_api_key="test-api-key",
        gemini_backup_api_key="",
        gemini_model="model-broken",
        gemini_fallback_models="model-working",
    )

    mock_client = MagicMock()
    mock_success_response = MagicMock()
    mock_success_response.candidates = [MagicMock(finish_reason="STOP")]
    mock_success_response.parsed = DummySchema(id=99, text="Fallback thành công")

    # Lần gọi đầu tiên (model-broken) gặp lỗi 503 UNAVAILABLE
    # Lần gọi thứ hai (model-working) thành công
    mock_client.models.generate_content.side_effect = [
        Exception("503 UNAVAILABLE. Model currently experiencing high demand"),
        mock_success_response,
    ]

    with patch("app.translation.providers.settings", mock_settings), patch("google.genai.Client", return_value=mock_client):
        # Reset shared indices for isolation
        GeminiProvider._shared_model_idx = 0
        GeminiProvider._shared_key_idx = 0
        provider = GeminiProvider()
        assert provider._models == ["model-broken", "model-working"]

        result = provider.complete("system instruction", "user prompt", DummySchema)
        assert result.id == 99
        assert result.text == "Fallback thành công"
        assert provider._model == "model-working"


def test_gemini_all_models_fail_raises_provider_error(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")
    mock_settings = MagicMock(
        gemini_api_key="test-api-key",
        gemini_backup_api_key="",
        gemini_model="model-1",
        gemini_fallback_models="model-2",
    )

    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = Exception("404 Model Not Found")

    with patch("app.translation.providers.settings", mock_settings), patch("google.genai.Client", return_value=mock_client):
        GeminiProvider._shared_model_idx = 0
        provider = GeminiProvider()
        with pytest.raises(ProviderError, match="không gọi đc đến API AI|đều không thể hoàn thành"):
            provider.complete("system", "user", DummySchema)


def test_openai_fallback_on_api_error_succeeds(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    mock_settings = MagicMock(
        openai_api_key="test-key",
        openai_model="gpt-broken",
        openai_fallback_models="gpt-working",
    )

    mock_client = MagicMock()
    mock_choice = MagicMock()
    mock_choice.finish_reason = "stop"
    mock_choice.message.refusal = None
    mock_choice.message.parsed = DummySchema(id=100, text="OpenAI Fallback OK")
    mock_success_response = MagicMock(choices=[mock_choice])

    # Lần gọi 1 fail (ví dụ 404 hoặc 503), lần 2 thành công
    mock_client.chat.completions.parse.side_effect = [
        Exception("503 Service Unavailable"),
        mock_success_response,
    ]

    with patch("app.translation.providers.settings", mock_settings), patch("openai.OpenAI", return_value=mock_client):
        OpenAIProvider._shared_model_idx = 0
        provider = OpenAIProvider()
        assert provider._models == ["gpt-broken", "gpt-working"]

        result = provider.complete("system", "user", DummySchema)
        assert result.id == 100
        assert result.text == "OpenAI Fallback OK"
        assert provider._model == "gpt-working"


def test_claude_fallback_on_api_error_succeeds(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    mock_settings = MagicMock(
        claude_model="claude-broken",
        claude_fallback_models="claude-working",
        claude_effort="medium",
    )

    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.stop_reason = "stop"
    mock_resp.parsed_output = DummySchema(id=101, text="Claude Fallback OK")

    mock_client.messages.parse.side_effect = [
        Exception("529 Overloaded"),
        mock_resp,
    ]

    from app.translation.providers import ClaudeProvider
    with patch("app.translation.providers.settings", mock_settings), patch("anthropic.Anthropic", return_value=mock_client):
        ClaudeProvider._shared_model_idx = 0
        provider = ClaudeProvider()
        assert provider._models == ["claude-broken", "claude-working"]

        result = provider.complete("system", "user", DummySchema)
        assert result.id == 101
        assert result.text == "Claude Fallback OK"
        assert provider._model == "claude-working"



def test_japanese_source_translation_prompt():
    assert "Japanese source" in get_homophone_translation_prompt("ja")
    assert get_homophone_translation_prompt("en") == ""
