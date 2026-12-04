"""Background worker: runs one job at a time through extract → transcribe → clean → translate → render."""

import logging
import queue
import re
import shutil
import threading
from pathlib import Path
from typing import Callable

from sqlmodel import Session, select

from ..config import settings
from ..db import Film, GlossaryTerm, Job, JobStatus, engine, utcnow
from ..languages import get_language
from ..translation.providers import LLMProvider, make_provider
from ..translation.translator import FilmContext, Translator, merge_term_suggestions
from . import media
from .subtitles import Cue, format_timestamp, parse_srt, tighten_timing, to_ass, to_srt, uncovered_speech
from .tracking import RunTracker, mark_interrupted_runs

log = logging.getLogger("substudio.runner")


def job_dir(job_id: int) -> Path:
    return settings.jobs_dir / str(job_id)


def safe_name(title: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")
    return name or "video"


def _update(job_id: int, **fields) -> None:
    with Session(engine) as s:
        job = s.get(Job, job_id)
        for key, value in fields.items():
            setattr(job, key, value)
        s.add(job)
        s.commit()


def _film_context(s: Session, job: Job) -> tuple[FilmContext, str]:
    film = s.get(Film, job.film_id) if job.film_id else None
    if film is None:
        return FilmContext(name=job.title, episode_notes=job.episode_notes), job.source_language or "auto"
    terms = s.exec(
        select(GlossaryTerm).where(GlossaryTerm.film_id == film.id, GlossaryTerm.suggested == False)  # noqa: E712
    ).all()
    glossary = {t.term: {"note": t.note, "translations": t.translations or {}} for t in terms}
    ctx = FilmContext(
        name=film.name, synopsis=film.synopsis, characters=film.characters, style_notes=film.style_notes,
        episode_notes=job.episode_notes, glossary=glossary,
    )
    return ctx, job.source_language or film.source_language or "auto"


def _save_suggestions(job: Job, suggestions) -> list[dict]:
    if not job.film_id or not suggestions:
        return []
    with Session(engine) as s:
        existing = {t.term for t in s.exec(select(GlossaryTerm).where(GlossaryTerm.film_id == job.film_id)).all()}
        fresh = merge_term_suggestions(existing, suggestions)
        for t in fresh:
            s.add(GlossaryTerm(film_id=job.film_id, term=t.term.strip(), note=t.note, suggested=True))
        s.commit()
    return [t.model_dump() for t in fresh]


def run_job(job_id: int, provider_factory: Callable[[], LLMProvider] = make_provider) -> None:
    with RunTracker() as tracker:
        _run_job(job_id, provider_factory, tracker)


def _run_job(job_id: int, provider_factory: Callable[[], LLMProvider], tracker: RunTracker) -> None:
    with Session(engine) as s:
        job = s.get(Job, job_id)
        film_ctx, source_language = _film_context(s, job)
        languages = [get_language(code) for code in job.languages]
        subtitle_config = dict(job.subtitle_config or {})

    base = job_dir(job_id)
    video = base / "input" / job.video_filename
    work, out = base / "work", base / "out"
    shutil.rmtree(out, ignore_errors=True)  # a re-run (e.g. after a restart) starts clean
    work.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    stem = safe_name(job.title)
    report: dict = {"dropped": [], "warnings": [], "outputs": [], "suggested_terms": [], "homophone_corrections": []}

    if settings.test_mode:
        _run_test_mode(job_id, job, languages, subtitle_config, video, work, out, stem, report)
        return

    provider = provider_factory()
    tracker.start(job, provider.name, source_language)  # not in TEST_MODE: nothing is translated there
    provider.on_usage = tracker.record_llm
    tracker.step("extract")
    _update(job_id, status=JobStatus.RUNNING, step="extract", progress=2, error=None, provider=provider.name,
            report=report, finished_at=None)

    wav = work / "audio.wav"
    media.extract_audio(video, wav)
    try:
        tracker.update(video_seconds=media.probe_duration(video))
    except Exception as e:  # noqa: BLE001 - only used for statistics
        log.warning("Job %d: không đo được thời lượng video: %s", job_id, e)
    video_width, video_height = media.probe_video_dimensions(video)

    tracker.step("transcribe")
    _update(job_id, step="transcribe", progress=8)
    speech = media.detect_speech(wav)
    detected, cues = media.transcribe(wav, source_language, work / "asr", speech=speech)
    if not cues:
        raise RuntimeError("Không phát hiện lời thoại nào trong video")
    cues = tighten_timing(cues, speech, int(settings.max_cue_seconds * 1000))
    if missed := uncovered_speech(cues, speech):
        at = ", ".join(f"{s // 60000:02d}:{s // 1000 % 60:02d}" for s, _ in missed[:20])
        report["warnings"].append(
            f"Có thể sót lời thoại: {len(missed)} đoạn có tiếng nói nhưng không có phụ đề, tại {at}"
            + (" …" if len(missed) > 20 else "") + ". Có thể chỉ là nhạc/hát nền — nên kiểm tra lại."
        )
        log.warning("Job %d: %d đoạn có tiếng nói không có phụ đề: %s", job_id, len(missed), at)
    report["source_language"] = detected
    tracker.update(source_language=detected, cue_count=len(cues))

    tracker.step("clean")
    _update(job_id, step="clean", progress=25, report=report)
    translator = Translator(provider, film_ctx)
    raw_transcript = " ".join(c.text for c in cues)
    try:
        try:
            global_context = translator.extract_global_context(raw_transcript, detected)
            report["global_context"] = global_context
            log.info("Job %d: Trích xuất ngữ cảnh toàn cục: %s", job_id, global_context[:200])
        except Exception as e:
            global_context = ""
            report["global_context"] = ""
            warn_msg = f"Không thể trích xuất ngữ cảnh toàn cục ({e}). Tiếp tục dịch với ngữ cảnh mặc định."
            report.setdefault("warnings", []).append(warn_msg)
            log.warning("Job %d: %s", job_id, warn_msg)

        try:
            terms = merge_term_suggestions(set(film_ctx.glossary), translator.extract_terms(raw_transcript, detected))
            report["suggested_terms"] = _save_suggestions(job, terms) if job.film_id else [t.model_dump() for t in terms]
            if terms:  # every batch then spells/renders the same names, even before the editor confirms them
                global_context += "\n\nNames and terms heard in this episode (render each one the same way every time):\n" + "\n".join(
                    f"- {t.term}: {t.note}" for t in terms
                )
        except Exception as e:  # noqa: BLE001 - suggestions are optional
            log.warning("Job %d: Không thể nhận diện tên riêng: %s", job_id, e)

        burn_files: dict[str, Path] = {}
        homophone_fixed_source: dict[int, str] = {}

        for i, lang in enumerate(languages):
            tracker.step("translate")
            _update(job_id, step="translate", progress=35 + int(30 * i / len(languages)), report=report)
            # Later languages translate the source text the first pass already corrected, so they agree.
            src_cues = cues if not homophone_fixed_source else [
                Cue(c.id, c.start_ms, c.end_ms, homophone_fixed_source.get(c.id) or c.text) for c in cues
            ]
            fixed_src_by_id, trans_by_id = translator.translate_in_batches(
                src_cues,
                lang=lang,
                source_language=detected,
                global_context=global_context,
                batch_size=settings.gemini_batch_size if provider.name == "gemini" else settings.translate_chunk_size,
                concurrency=settings.gemini_concurrency if provider.name == "gemini" else 1,
            )

            if not homophone_fixed_source:
                homophone_fixed_source = fixed_src_by_id
                for c in cues:
                    fixed = fixed_src_by_id.get(c.id, c.text)
                    if fixed != c.text:
                        report["homophone_corrections"].append({
                            "id": c.id,
                            "original": c.text,
                            "corrected": fixed,
                        })
                if report["homophone_corrections"]:
                    log.info("Job %d: Phát hiện và sửa %d lỗi đồng âm", job_id, len(report["homophone_corrections"]))

            translated = [Cue(c.id, c.start_ms, c.end_ms, trans_by_id.get(c.id, "")) for c in cues]
            srt = out / f"{stem}.{lang.code}.srt"
            srt.write_text(to_srt(translated), encoding="utf-8")
            ass = work / f"{lang.code}.ass"
            ass.write_text(
                to_ass(translated, lang.font, config=subtitle_config, video_width=video_width, video_height=video_height),
                encoding="utf-8",
            )
            burn_files[lang.code] = ass
            report["outputs"].append({"file": srt.name, "kind": "srt", "lang": lang.code})
    finally:
        # Also on failure: tokens of the calls already made are billed.
        if log_summary := getattr(provider, "log_usage_summary", None):
            log_summary(job_id)

    tracker.step("finalize")
    # Write source SRT with corrected homophones
    source_cues = [
        Cue(c.id, c.start_ms, c.end_ms, homophone_fixed_source.get(c.id, c.text))
        for c in cues
    ]
    source_srt = out / f"{stem}.{detected}.srt"
    source_srt.write_text(to_srt(source_cues), encoding="utf-8")
    report["outputs"].append({"file": source_srt.name, "kind": "srt", "lang": detected})
    _update(job_id, progress=65, report=report)

    if subtitle_config.get("burn_video", True):
        for i, lang in enumerate(languages):
            tracker.step("render")
            _update(job_id, step="render", progress=65 + int(35 * i / len(languages)))
            mp4 = out / f"{stem} - {lang.code}.mp4"
            media.burn_subtitles(video, burn_files[lang.code], mp4)
            report["outputs"].append({"file": mp4.name, "kind": "video", "lang": lang.code})
            _update(job_id, report=report)
    else:
        log.info("Job %d: burn_video is False, skipping video rendering", job_id)

    _update(job_id, status=JobStatus.DONE, step=None, progress=100, report=report, finished_at=utcnow())


def _run_test_mode(job_id, job, languages, subtitle_config, video, work, out, stem, report) -> None:
    """TEST_MODE: no ASR, no LLM — burn the cues from TEST_SUBTITLE_FILE for every selected language."""
    srt_file = settings.test_subtitle_file
    if not srt_file.is_file():
        raise RuntimeError(f"TEST_MODE: không tìm thấy file phụ đề {srt_file}")
    cues = parse_srt(srt_file.read_text(encoding="utf-8-sig"))
    if not cues:
        raise RuntimeError(f"TEST_MODE: file phụ đề {srt_file.name} không có cue nào")
    log.info("Job %d: TEST_MODE — dùng %d cue từ %s", job_id, len(cues), srt_file)
    report["test_mode"] = True
    report["warnings"].append(f"TEST_MODE: bỏ qua nhận dạng/dịch, phụ đề lấy từ {srt_file.name}")

    _update(job_id, status=JobStatus.RUNNING, step="extract", progress=2, error=None, provider="test",
            report=report, finished_at=None)
    video_width, video_height = media.probe_video_dimensions(video)

    burn_files: dict[str, Path] = {}
    for lang in languages:
        srt = out / f"{stem}.{lang.code}.srt"
        srt.write_text(to_srt(cues), encoding="utf-8")
        ass = work / f"{lang.code}.ass"
        ass.write_text(
            to_ass(cues, lang.font, config=subtitle_config, video_width=video_width, video_height=video_height),
            encoding="utf-8",
        )
        burn_files[lang.code] = ass
        report["outputs"].append({"file": srt.name, "kind": "srt", "lang": lang.code})
    _update(job_id, progress=65, report=report)

    if subtitle_config.get("burn_video", True):
        for i, lang in enumerate(languages):
            _update(job_id, step="render", progress=65 + int(35 * i / len(languages)))
            mp4 = out / f"{stem} - {lang.code}.mp4"
            media.burn_subtitles(video, burn_files[lang.code], mp4)
            report["outputs"].append({"file": mp4.name, "kind": "video", "lang": lang.code})
            _update(job_id, report=report)

    _update(job_id, status=JobStatus.DONE, step=None, progress=100, report=report, finished_at=utcnow())


class JobRunner:
    """A single worker thread: CPU-bound FunASR/ffmpeg runs are not worth parallelising on one machine."""

    def __init__(self, provider_factory: Callable[[], LLMProvider] = make_provider) -> None:
        self._queue: queue.Queue[int] = queue.Queue()
        self._provider_factory = provider_factory
        self._thread: threading.Thread | None = None
        self._active_job_id: int | None = None

    def start(self) -> None:
        mark_interrupted_runs()
        with Session(engine) as s:
            pending = s.exec(
                select(Job).where(Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING])).order_by(Job.id)
            ).all()
            for job in pending:  # interrupted by a restart: run again from the start
                job.status, job.step, job.progress = JobStatus.QUEUED, None, 0
                s.add(job)
            s.commit()
            ids = [j.id for j in pending]
        self._thread = threading.Thread(target=self._loop, name="job-runner", daemon=True)
        self._thread.start()
        for job_id in ids:
            self.submit(job_id)

    def submit(self, job_id: int) -> None:
        self._queue.put(job_id)

    def get_status(self) -> dict:
        return {
            "running": 1 if self._active_job_id is not None else 0,
            "active_job_id": self._active_job_id,
            "queued": self._queue.qsize(),
            "max_concurrent": 1,
        }

    def _loop(self) -> None:
        while True:
            job_id = self._queue.get()
            self._active_job_id = job_id
            try:
                run_job(job_id, self._provider_factory)
            except Exception as e:  # noqa: BLE001 - any failure ends the job, never the worker
                log.exception("job %s failed", job_id)
                _update(job_id, status=JobStatus.FAILED, error=str(e) or type(e).__name__, finished_at=utcnow())
            finally:
                self._active_job_id = None
