"""HTTP API and static web UI."""

import json
import logging
import shutil
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlmodel import Session, select

from .config import settings
from .db import Film, GlossaryTerm, Job, JobStatus, ProcessingRun, STEPS, get_session, init_db
from .hls import HlsRunner, hls_router
from .languages import LANGUAGES, SOURCE_LANGUAGES
from .pipeline.runner import JobRunner, job_dir, safe_name
from .usage_report import build_report
from .zipstream import zip_response

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class SuppressSuccessfulPollingFilter(logging.Filter):
    """Suppress 200 OK access logs for high-frequency polling endpoints."""

    POLLING_PATHS = {
        "/api/hls/jobs",
        "/api/hls/queue",
        "/api/jobs",
        "/api/queue",
        "/api/meta",
        "/health",
    }

    def _is_polling(self, path: str) -> bool:
        clean = path.split("?")[0].rstrip("/")
        return clean in self.POLLING_PATHS

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access":
            if hasattr(record, "args") and isinstance(record.args, tuple) and len(record.args) >= 5:
                status = record.args[4]
                path = str(record.args[2])
                if status == 200 and self._is_polling(path):
                    return False
            msg = record.getMessage()
            if " 200 " in msg or msg.endswith(" 200") or msg.endswith(" 200 OK"):
                for p in self.POLLING_PATHS:
                    if f'"{p}' in msg or f'"GET {p}' in msg:
                        return False
        return True


_polling_filter = SuppressSuccessfulPollingFilter()
logging.getLogger("uvicorn.access").addFilter(_polling_filter)

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
SessionDep = Annotated[Session, Depends(get_session)]


def create_app(runner: JobRunner | None = None, hls_runner: HlsRunner | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.getLogger("uvicorn.access").addFilter(_polling_filter)
        init_db()
        app.state.runner = runner or JobRunner()
        app.state.runner.start()
        app.state.hls_runner = hls_runner or HlsRunner()
        app.state.hls_runner.start()
        yield

    app = FastAPI(title="SubStudio", lifespan=lifespan)
    app.include_router(_api_routes())
    app.include_router(hls_router)
    if settings.web_dist.is_dir():
        app.mount("/assets", StaticFiles(directory=settings.web_dist / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            file = settings.web_dist / path
            if path and file.is_file():
                return FileResponse(file)
            # index.html names the hashed JS/CSS bundles: never cache it, or a deploy keeps showing the old UI
            return FileResponse(settings.web_dist / "index.html", headers={"Cache-Control": "no-cache"})

    return app


# ---- request bodies ---------------------------------------------------------------------------

class FilmIn(BaseModel):
    name: str
    source_language: str = "auto"
    synopsis: str = ""
    characters: str = ""
    style_notes: str = ""


class TermIn(BaseModel):
    term: str
    note: str = ""
    translations: dict[str, str] = {}
    suggested: bool = False


class JobsDeleteIn(BaseModel):
    ids: list[int] | None = None
    all: bool = False


def _api_routes():
    from fastapi import APIRouter

    api = APIRouter(prefix="/api")

    def get_or_404(s: Session, model, obj_id: int):
        obj = s.get(model, obj_id)
        if obj is None:
            raise HTTPException(404, "Không tìm thấy")
        return obj

    @api.get("/meta")
    def meta(request: Request):
        model = {
            "deepseek": settings.deepseek_model,
            "claude": settings.claude_model,
            "openai": settings.openai_model,
            "gemini": settings.gemini_model,
        }.get(settings.translator, "")
        sub_runner = getattr(request.app.state, "runner", None)
        hls_runner = getattr(request.app.state, "hls_runner", None)
        return {
            "languages": [{"code": l.code, "label": l.label} for l in LANGUAGES.values()],
            "source_languages": [{"code": c, "label": n} for c, n in SOURCE_LANGUAGES.items()],
            "provider": settings.translator,
            "model": model,
            "steps": STEPS,
            "queues": {
                "subtitle": sub_runner.get_status() if (sub_runner and hasattr(sub_runner, "get_status")) else {},
                "hls": hls_runner.get_status() if (hls_runner and hasattr(hls_runner, "get_status")) else {},
            },
        }

    @api.get("/queue")
    def subtitle_queue_status(request: Request):
        runner = getattr(request.app.state, "runner", None)
        if runner and hasattr(runner, "get_status"):
            return runner.get_status()
        return {"running": 0, "queued": 0, "max_concurrent": 1}

    # ---- cost statistics ----

    @api.get("/usage")
    def usage(
        s: SessionDep,
        date_from: date | None = None,
        date_to: date | None = None,
        source_language: str | None = None,
        job_id: int | None = None,
    ):
        return build_report(s, date_from, date_to, source_language, job_id)

    # ---- films & glossary ----

    @api.get("/films")
    def list_films(s: SessionDep):
        films = s.exec(select(Film).order_by(Film.name)).all()
        counts = {}
        for t in s.exec(select(GlossaryTerm)).all():
            c = counts.setdefault(t.film_id, {"term_count": 0, "suggested_count": 0})
            c["suggested_count" if t.suggested else "term_count"] += 1
        return [{**f.model_dump(), **counts.get(f.id, {"term_count": 0, "suggested_count": 0})} for f in films]

    @api.post("/films", status_code=201)
    def create_film(body: FilmIn, s: SessionDep):
        if not body.name.strip():
            raise HTTPException(422, "Tên phim không được để trống")
        film = Film(**body.model_dump())
        s.add(film)
        s.commit()
        s.refresh(film)
        return film

    @api.get("/films/{film_id}")
    def get_film(film_id: int, s: SessionDep):
        film = get_or_404(s, Film, film_id)
        terms = s.exec(select(GlossaryTerm).where(GlossaryTerm.film_id == film_id).order_by(GlossaryTerm.term)).all()
        return {**film.model_dump(), "terms": terms}

    @api.put("/films/{film_id}")
    def update_film(film_id: int, body: FilmIn, s: SessionDep):
        film = get_or_404(s, Film, film_id)
        for key, value in body.model_dump().items():
            setattr(film, key, value)
        s.add(film)
        s.commit()
        s.refresh(film)
        return film

    @api.delete("/films/{film_id}", status_code=204)
    def delete_film(film_id: int, s: SessionDep):
        film = get_or_404(s, Film, film_id)
        for t in s.exec(select(GlossaryTerm).where(GlossaryTerm.film_id == film_id)).all():
            s.delete(t)
        for j in s.exec(select(Job).where(Job.film_id == film_id)).all():
            j.film_id = None  # jobs and their outputs are kept
            s.add(j)
        s.delete(film)
        s.commit()

    @api.post("/films/{film_id}/terms", status_code=201)
    def add_term(film_id: int, body: TermIn, s: SessionDep):
        get_or_404(s, Film, film_id)
        if not body.term.strip():
            raise HTTPException(422, "Thuật ngữ không được để trống")
        term = GlossaryTerm(film_id=film_id, **body.model_dump())
        s.add(term)
        s.commit()
        s.refresh(term)
        return term

    @api.put("/terms/{term_id}")
    def update_term(term_id: int, body: TermIn, s: SessionDep):
        term = get_or_404(s, GlossaryTerm, term_id)
        for key, value in body.model_dump().items():
            setattr(term, key, value)
        term.translations = {k: v for k, v in body.translations.items() if v.strip()}
        s.add(term)
        s.commit()
        s.refresh(term)
        return term

    @api.delete("/terms/{term_id}", status_code=204)
    def delete_term(term_id: int, s: SessionDep):
        s.delete(get_or_404(s, GlossaryTerm, term_id))
        s.commit()

    # ---- jobs ----

    @api.post("/jobs", status_code=201)
    def create_job(
        request: Request,
        s: SessionDep,
        file: UploadFile = File(...),
        languages: str = Form(...),
        title: str = Form(""),
        film_id: int | None = Form(None),
        episode_notes: str = Form(""),
        subtitle_config: str = Form("{}"),
        source_language: str = Form(""),
    ):
        filename = Path(file.filename or "video.mp4").name
        if Path(filename).suffix.lower() not in VIDEO_EXTENSIONS:
            raise HTTPException(422, "Chỉ nhận file video: " + ", ".join(sorted(VIDEO_EXTENSIONS)))
        codes = [c.strip() for c in languages.split(",") if c.strip()]
        if not codes or any(c not in LANGUAGES for c in codes):
            raise HTTPException(422, "Chọn ít nhất một ngôn ngữ hợp lệ")
        if film_id is not None:
            get_or_404(s, Film, film_id)
        if source_language and source_language not in SOURCE_LANGUAGES:
            raise HTTPException(422, "Ngôn ngữ gốc không hợp lệ")

        parsed_config: dict = {}
        if subtitle_config:
            try:
                parsed_config = json.loads(subtitle_config)
            except Exception:
                parsed_config = {}

        job = Job(
            title=title.strip() or Path(filename).stem,
            video_filename=filename,
            film_id=film_id,
            languages=list(dict.fromkeys(codes)),
            episode_notes=episode_notes,
            subtitle_config=parsed_config,
            source_language=source_language,
        )
        s.add(job)
        s.commit()
        s.refresh(job)
        dest = job_dir(job.id) / "input"
        dest.mkdir(parents=True, exist_ok=True)
        with open(dest / filename, "wb") as f:
            shutil.copyfileobj(file.file, f, length=4 * 1024 * 1024)
        request.app.state.runner.submit(job.id)
        return job

    @api.get("/jobs")
    def list_jobs(s: SessionDep):
        return s.exec(select(Job).order_by(Job.id.desc())).all()

    @api.get("/jobs/{job_id}")
    def get_job(job_id: int, s: SessionDep):
        return get_or_404(s, Job, job_id)

    @api.post("/jobs/{job_id}/retry")
    def retry_job(job_id: int, request: Request, s: SessionDep):
        job = get_or_404(s, Job, job_id)
        if job.status not in (JobStatus.FAILED, JobStatus.DONE):
            raise HTTPException(409, "Job đang chạy hoặc đang chờ")
        job.status, job.step, job.progress, job.error = JobStatus.QUEUED, None, 0, None
        s.add(job)
        s.commit()
        request.app.state.runner.submit(job.id)
        return job

    def _remove_job(s: Session, job: Job) -> None:
        """Delete a finished job, its uploaded video and every output file (caller commits)."""
        shutil.rmtree(job_dir(job.id), ignore_errors=True)
        for run in s.exec(select(ProcessingRun).where(ProcessingRun.job_id == job.id)).all():
            run.job_deleted = True  # the cost was paid; keep it in the statistics
            s.add(run)
        s.delete(job)

    @api.delete("/jobs/{job_id}", status_code=204)
    def delete_job(job_id: int, s: SessionDep):
        job = get_or_404(s, Job, job_id)
        if job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
            raise HTTPException(409, "Không thể xoá job đang chạy hoặc đang chờ")
        _remove_job(s, job)
        s.commit()

    @api.delete("/jobs")
    def delete_jobs(body: JobsDeleteIn, s: SessionDep):
        """Delete several jobs at once; queued/running ones are skipped, not an error."""
        if body.all:
            targets = s.exec(select(Job)).all()
        elif body.ids:
            targets = s.exec(select(Job).where(Job.id.in_(body.ids))).all()
        else:
            raise HTTPException(400, "Vui lòng cung cấp danh sách ids hoặc all: true để xoá")
        deleted: list[int] = []
        skipped: list[int] = []
        for job in targets:
            if job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
                skipped.append(job.id)
                continue
            _remove_job(s, job)
            deleted.append(job.id)
        s.commit()
        return {"deleted": deleted, "skipped": skipped}

    def _output_files(job: Job) -> list[Path]:
        out = job_dir(job.id) / "out"
        return [out / o["file"] for o in job.report.get("outputs", []) if (out / o["file"]).is_file()]

    @api.get("/jobs/download/batch")
    def download_batch(s: SessionDep, ids: str | None = None, all: bool = False):
        """One ZIP with a folder per finished job, holding its videos and SRT files."""
        query = select(Job).where(Job.status == JobStatus.DONE).order_by(Job.id)
        if not all:
            try:
                id_list = [int(i) for i in (ids or "").split(",") if i.strip()]
            except ValueError:
                raise HTTPException(422, "Danh sách ids không hợp lệ")
            if not id_list:
                raise HTTPException(400, "Vui lòng cung cấp danh sách ids hoặc all=true")
            query = query.where(Job.id.in_(id_list))
        entries: list[tuple[Path, str]] = []
        used: set[str] = set()
        count = 0
        for job in s.exec(query).all():
            files = _output_files(job)
            if not files:
                continue
            folder = safe_name(job.title)
            if folder in used:
                folder = f"{folder} ({job.id})"
            used.add(folder)
            entries.extend((p, f"{folder}/{p.name}") for p in files)
            count += 1
        if not entries:
            raise HTTPException(404, "Không có job nào đã hoàn thành để tải xuống")
        return zip_response(entries, f"phu_de_{count}_video_{date.today().isoformat()}.zip")

    @api.get("/jobs/{job_id}/files/{name}")
    def download_file(job_id: int, name: str, s: SessionDep):
        job = get_or_404(s, Job, job_id)
        for path in _output_files(job):
            if path.name == name:
                return FileResponse(path, filename=name)
        raise HTTPException(404, "Không tìm thấy file")

    @api.get("/jobs/{job_id}/download")
    def download_all(job_id: int, s: SessionDep):
        job = get_or_404(s, Job, job_id)
        files = _output_files(job)
        if job.status != JobStatus.DONE or not files:
            raise HTTPException(409, "Job chưa hoàn thành")
        # Streamed: no copy of the videos is written to disk for the download.
        (job_dir(job_id) / f"{job_id}.zip").unlink(missing_ok=True)  # left by older versions
        return zip_response([(p, p.name) for p in files], f"{safe_name(job.title)}.zip")

    return api


app = create_app()
