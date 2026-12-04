import pytest

from app.languages import get_language
from app.translation.schemas import TermSuggestion, TranslateResult, TranslatedLine
from app.translation.translator import (
    FilmContext,
    TranslationError,
    Translator,
    build_system_prompt,
    merge_term_suggestions,
)

LINES = [{"id": 1, "text": "Kestrel, right on schedule."}, {"id": 2, "text": "Kestrel!"}]


class ScriptedProvider:
    """Returns the queued answers in order and records the prompts it was given."""

    name = "scripted"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def complete(self, system, user, schema):
        self.prompts.append(user)
        return self.answers.pop(0)


def lao(*pairs):
    return TranslateResult(lines=[TranslatedLine(id=i, text=t) for i, t in pairs])


def test_wrong_ids_are_retried_with_feedback():
    provider = ScriptedProvider(lao((1, "ເຄສເທຣລ, ມາຕົງເວລາ.")), lao((1, "ເຄສເທຣລ, ມາຕົງເວລາ."), (2, "ເຄສເທຣລ!")))
    result = Translator(provider, FilmContext(name="Mirror")).translate(LINES, get_language("lo"))
    assert [l.id for l in result.lines] == [1, 2]
    assert "missing=[2]" in provider.prompts[1]


def test_latin_text_is_rejected_for_lao():
    provider = ScriptedProvider(*[lao((1, "Kestrel, right on time."), (2, "Kestrel!"))] * 3)
    with pytest.raises(TranslationError):
        Translator(provider, FilmContext(name="Mirror")).translate(LINES, get_language("lo"))


def test_a_glossary_name_kept_in_latin_is_accepted():
    film = FilmContext(name="Mirror", glossary={"Kestrel": {"note": "courier", "translations": {"lo": "Kestrel"}}})
    provider = ScriptedProvider(lao((1, "Kestrel, ມາຕົງເວລາ."), (2, "Kestrel!")))
    result = Translator(provider, film).translate(LINES, get_language("lo"))
    assert result.lines[1].text == "Kestrel!"


def test_review_markers_never_reach_subtitles():
    provider = ScriptedProvider(*[lao((1, "[CẦN KIỂM TRA]"), (2, "ເຄສເທຣລ!"))] * 3)
    with pytest.raises(TranslationError):
        Translator(provider, FilmContext(name="Mirror")).translate(LINES, get_language("lo"))


def test_system_prompt_carries_film_context_and_glossary():
    film = FilmContext(name="The Mirror Between", synopsis="A courier returns to the Empire.",
                       glossary={"Kestrel": {"note": "female courier", "translations": {"lo": "ເຄສເທຣລ"}}})
    prompt = build_system_prompt(film)
    assert "A courier returns to the Empire." in prompt
    assert "ເຄສເທຣລ" in prompt


def test_term_suggestions_skip_known_terms_case_insensitively():
    fresh = merge_term_suggestions({"Kestrel"}, [TermSuggestion(term="kestrel", note=""),
                                                 TermSuggestion(term="Valor", note="young master"),
                                                 TermSuggestion(term="Valor", note="dup")])
    assert [t.term for t in fresh] == ["Valor"]


def test_untranslated_japanese_kana_is_rejected():
    vi = get_language("vi")
    translator = Translator(ScriptedProvider(), FilmContext(name="Film"))
    assert "kana" in translator._validate_translation_line("Cảm ơn ありがとう", vi, [])
    assert "kana" in translator._validate_translation_line("Đi thôi カナ", vi, [])
    assert translator._validate_translation_line("Cảm ơn anh", vi, []) is None


def test_extract_terms_returns_suggestions_with_japanese_rules():
    from app.translation.schemas import TermExtraction

    provider = ScriptedProvider(TermExtraction(terms=[TermSuggestion(term="田中", note="たなか / Tanaka, male lead")]))
    terms = Translator(provider, FilmContext(name="Film")).extract_terms("田中さん、ありがとう。", "ja")
    assert [t.term for t in terms] == ["田中"]
    assert "honorific" in provider.prompts[0]
    assert "田中さん" in provider.prompts[0]


def test_batches_see_preceding_translations_and_following_lines(monkeypatch):
    import dataclasses
    import json as _json
    import re as _re
    from types import SimpleNamespace

    from app.translation import translator as translator_module
    from app.translation.schemas import BatchItem

    monkeypatch.setattr(
        translator_module, "settings",
        dataclasses.replace(translator_module.settings, translate_context_lines=2, translate_lookahead_lines=2),
    )

    class BatchProvider:
        name = "batch"

        def __init__(self):
            self.prompts = []

        def complete_batch(self, system, user):
            self.prompts.append(user)
            batch = _json.loads(user.rsplit("<batch>", 1)[1].split("</batch>", 1)[0])
            return [BatchItem(id=it["id"], fixed_src=it["src"], trans=f"dòng {it['id']}") for it in batch]

    cues = [SimpleNamespace(id=i, text=f"台詞{i}") for i in range(1, 8)]
    provider = BatchProvider()
    _, trans = Translator(provider, FilmContext(name="Film")).translate_in_batches(
        cues, get_language("vi"), source_language="ja", batch_size=3
    )
    assert trans == {i: f"dòng {i}" for i in range(1, 8)}

    def block(prompt, tag):
        raw = _re.search(rf"<{tag}[^>]*>\s*(.*?)\s*</{tag}>", prompt, _re.S).group(1)
        return _json.loads(raw) if raw.startswith("[") else []

    first, second = provider.prompts[0], provider.prompts[1]
    assert block(first, "previous_context") == []
    assert [c["id"] for c in block(first, "following_context")] == [4, 5]
    assert block(second, "previous_context") == [
        {"id": 2, "src": "台詞2", "trans": "dòng 2"}, {"id": 3, "src": "台詞3", "trans": "dòng 3"},
    ]
    assert [c["id"] for c in block(second, "following_context")] == [7]


def test_job_source_language_overrides_the_film():
    from types import SimpleNamespace

    from app.db import Film, Job
    from app.pipeline.runner import _film_context

    film = Film(id=1, name="Film", source_language="zh")

    class FakeSession:
        def get(self, model, key):
            return film

        def exec(self, query):
            return SimpleNamespace(all=lambda: [])

    def job(**kw):
        return Job(title="Ep1", video_filename="ep1.mp4", **kw)

    assert _film_context(FakeSession(), job(film_id=1, source_language="ja"))[1] == "ja"
    assert _film_context(FakeSession(), job(film_id=1))[1] == "zh"
    assert _film_context(FakeSession(), job(source_language="ja"))[1] == "ja"
    assert _film_context(FakeSession(), job())[1] == "auto"
