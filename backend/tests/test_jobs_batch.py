"""Batch delete and batch download of subtitle jobs (DELETE /api/jobs, GET /api/jobs/download/batch)."""

import zipfile
from io import BytesIO
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.db import Job, JobStatus, engine, init_db
from app.main import create_app
from app.pipeline.runner import job_dir


def make_job(status: str, title: str, outputs: dict[str, bytes] | None = None) -> int:
    """A job on disk with an uploaded video and, when given, output files listed in its report."""
    init_db()
    with Session(engine) as s:
        job = Job(title=title, video_filename="in.mp4", languages=["my"], status=status,
                  report={"outputs": [{"file": n, "kind": "srt", "lang": "my"} for n in (outputs or {})]})
        s.add(job)
        s.commit()
        job_id = job.id
    base = job_dir(job_id)
    (base / "input").mkdir(parents=True, exist_ok=True)
    (base / "input" / "in.mp4").write_bytes(b"video")
    (base / "out").mkdir(exist_ok=True)
    for name, data in (outputs or {}).items():
        (base / "out" / name).write_bytes(data)
    return job_id


@pytest.fixture
def client():
    with TestClient(create_app(runner=MagicMock(), hls_runner=MagicMock())) as c:
        yield c


def test_batch_delete_removes_files_and_skips_active_jobs(client):
    done = make_job(JobStatus.DONE, "A", {"A.my.srt": b"1"})
    failed = make_job(JobStatus.FAILED, "B")
    running = make_job(JobStatus.RUNNING, "C")

    res = client.request("DELETE", "/api/jobs", json={"ids": [done, failed, running]})
    assert res.status_code == 200
    assert sorted(res.json()["deleted"]) == sorted([done, failed])
    assert res.json()["skipped"] == [running]
    assert not job_dir(done).exists() and not job_dir(failed).exists()
    assert job_dir(running).exists()
    assert client.get(f"/api/jobs/{done}").status_code == 404
    assert client.get(f"/api/jobs/{running}").status_code == 200

    assert client.request("DELETE", "/api/jobs", json={}).status_code == 400


def test_batch_delete_all_keeps_queued_jobs(client):
    finished = make_job(JobStatus.DONE, "D")
    queued = make_job(JobStatus.QUEUED, "E")
    res = client.request("DELETE", "/api/jobs", json={"all": True}).json()
    assert finished in res["deleted"] and queued in res["skipped"]
    assert job_dir(queued).exists() and not job_dir(finished).exists()


def test_batch_download_zips_done_jobs_in_folders(client):
    a = make_job(JobStatus.DONE, "Tập 1", {"Tập 1.my.srt": b"a"})
    b = make_job(JobStatus.DONE, "Tập 1", {"Tập 1.my.srt": b"b"})  # same title: folder gets the id
    failed = make_job(JobStatus.FAILED, "Lỗi", {"x.srt": b"x"})

    res = client.get("/api/jobs/download/batch", params={"ids": f"{a},{b},{failed}"})
    assert res.status_code == 200
    names = set(zipfile.ZipFile(BytesIO(res.content)).namelist())
    assert names == {"Tập 1/Tập 1.my.srt", f"Tập 1 ({b})/Tập 1.my.srt"}

    assert client.get("/api/jobs/download/batch", params={"ids": str(failed)}).status_code == 404
    assert client.get("/api/jobs/download/batch").status_code == 400
    assert client.get("/api/jobs/download/batch", params={"ids": "x"}).status_code == 422
    assert client.get("/api/jobs/download/batch", params={"all": "true"}).status_code == 200
