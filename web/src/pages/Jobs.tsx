import { useCallback, useEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { ChevronRight, Download, FileVideo, ListVideo, Search, Trash2, X } from "lucide-react";
import { api, formatTime, STEP_LABELS, type Job } from "../api";
import { useLanguageLabel } from "../meta";
import { Alert, Button, EmptyState, LinkButton, PageHeader, ProgressBar, StatusBadge } from "../components/ui";

export function useJobsPolling() {
  const [jobs, setJobs] = useState<Job[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const loadRef = useRef<() => void>(() => {});
  useEffect(() => {
    let timer: number;
    let alive = true;
    const load = async () => {
      clearTimeout(timer);
      try {
        const data = await api.jobs();
        if (!alive) return;
        setJobs(data);
        setError(null);
        const active = data.some((j) => j.status === "queued" || j.status === "running");
        timer = window.setTimeout(load, active ? 2000 : 10000);
      } catch (e) {
        if (!alive) return;
        setError((e as Error).message);
        timer = window.setTimeout(load, 5000);
      }
    };
    loadRef.current = load;
    load();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, []);
  const reload = useCallback(() => loadRef.current(), []);
  return { jobs, error, reload };
}

type StatusFilter = "all" | "processing" | "done" | "failed";

const isActive = (j: Job) => j.status === "queued" || j.status === "running";

/** Click once to arm, click again within 3 s to run: the same guard the HLS page uses. */
function useConfirm<T>() {
  const [armed, setArmed] = useState<T | null>(null);
  const arm = (key: T) => {
    setArmed(key);
    window.setTimeout(() => setArmed((cur) => (cur === key ? null : cur)), 3000);
  };
  return { armed, arm, reset: () => setArmed(null) };
}

export function JobsPage() {
  const { jobs, error, reload } = useJobsPolling();
  const langLabel = useLanguageLabel();

  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set());
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const confirm = useConfirm<string>();

  const list = jobs ?? [];
  const runningCount = list.filter((j) => j.status === "running").length;
  const queuedCount = list.filter((j) => j.status === "queued").length;
  const countProcessing = runningCount + queuedCount;
  const countDone = list.filter((j) => j.status === "done").length;
  const countFailed = list.filter((j) => j.status === "failed").length;

  // Drop selections of jobs that no longer exist (deleted elsewhere, or by this page).
  useEffect(() => {
    if (!jobs) return;
    const ids = new Set(jobs.map((j) => j.id));
    setSelectedIds((prev) => {
      const next = new Set([...prev].filter((id) => ids.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [jobs]);

  const filteredJobs = list.filter((job) => {
    const q = searchQuery.trim().toLowerCase();
    if (q && !job.title.toLowerCase().includes(q) && !job.video_filename.toLowerCase().includes(q)) return false;
    if (statusFilter === "processing") return isActive(job);
    if (statusFilter === "done") return job.status === "done";
    if (statusFilter === "failed") return job.status === "failed";
    return true;
  });

  const selectedJobs = list.filter((j) => selectedIds.has(j.id));
  const selectedDoneIds = selectedJobs.filter((j) => j.status === "done").map((j) => j.id);
  const selectedDeletable = selectedJobs.filter((j) => !isActive(j)).length;
  const deletableTotal = list.filter((j) => !isActive(j)).length;

  const allFilteredSelected = filteredJobs.length > 0 && filteredJobs.every((j) => selectedIds.has(j.id));
  const toggleSelectAllFiltered = () => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (allFilteredSelected) filteredJobs.forEach((j) => next.delete(j.id));
      else filteredJobs.forEach((j) => next.add(j.id));
      return next;
    });
  };
  const toggleOne = (id: number, checked: boolean) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  };

  const runDelete = async (ids: number[] | undefined, all: boolean) => {
    setBusy(true);
    setActionError(null);
    setNotice(null);
    try {
      const { deleted, skipped } = await api.deleteJobs(ids, all);
      setSelectedIds((prev) => new Set([...prev].filter((id) => !deleted.includes(id))));
      setNotice(
        `Đã xoá ${deleted.length} công việc cùng video và file kết quả.` +
          (skipped.length ? ` Bỏ qua ${skipped.length} công việc đang chạy hoặc đang chờ.` : ""),
      );
      reload();
    } catch (e) {
      setActionError((e as Error).message);
    } finally {
      setBusy(false);
      confirm.reset();
    }
  };

  const handleDeleteOne = async (job: Job) => {
    const key = `job-${job.id}`;
    if (confirm.armed !== key) return confirm.arm(key);
    await runDelete([job.id], false);
  };
  const handleDeleteSelected = async () => {
    if (selectedDeletable === 0) return;
    if (confirm.armed !== "selected") return confirm.arm("selected");
    await runDelete([...selectedIds], false);
  };
  const handleDeleteAll = async () => {
    if (confirm.armed !== "all") return confirm.arm("all");
    await runDelete(undefined, true);
  };

  const filterTab = (value: StatusFilter, label: string, count: number) => (
    <button
      type="button"
      onClick={() => setStatusFilter(value)}
      className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-colors ${
        statusFilter === value ? "bg-primary text-on-primary" : "bg-muted text-muted-foreground hover:bg-muted/80"
      }`}
    >
      {label} ({count})
    </button>
  );

  return (
    <>
      <PageHeader
        title="Công việc"
        description="Video đang xử lý và đã hoàn thành. Trang tự cập nhật."
        actions={
          <div className="flex flex-wrap items-center gap-3">
            {jobs && countProcessing > 0 && (
              <div className="flex items-center gap-2 rounded-xl border border-border bg-card px-3.5 py-2 text-xs shadow-xs">
                <span className="flex size-2 rounded-full bg-primary animate-pulse" />
                <span className="font-semibold text-foreground">Hàng đợi Phụ đề:</span>
                <span className="text-muted-foreground">
                  {runningCount} đang chạy · {queuedCount} đang chờ
                </span>
              </div>
            )}
            <LinkButton href="/" variant="primary">
              Tạo phụ đề mới
            </LinkButton>
          </div>
        }
      />
      {error && <div className="mb-4"><Alert tone="error" title="Không tải được danh sách">{error}</Alert></div>}
      {actionError && <div className="mb-4"><Alert tone="error" title="Không xoá được">{actionError}</Alert></div>}
      {notice && <div className="mb-4"><Alert tone="info" title={notice} /></div>}

      {jobs === null ? (
        <p className="text-muted-foreground">Đang tải…</p>
      ) : jobs.length === 0 ? (
        <EmptyState icon={ListVideo} title="Chưa có công việc nào">
          <Link to="/" className="font-semibold text-primary-strong hover:underline">Tải video đầu tiên lên</Link>
        </EmptyState>
      ) : (
        <section className="flex flex-col gap-4">
          {/* Toolbar */}
          <div className="flex flex-col gap-3 rounded-xl border border-border bg-card p-4 shadow-sm sm:flex-row sm:items-center sm:justify-between">
            <div className="relative flex-1 max-w-md">
              <Search className="absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden />
              <input
                type="text"
                placeholder="Tìm theo tên video..."
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                aria-label="Tìm theo tên video"
                className="w-full rounded-lg border border-slate-300 bg-white pl-9 pr-8 py-2 text-sm text-foreground focus:border-primary focus:outline-none"
              />
              {searchQuery && (
                <button
                  type="button"
                  onClick={() => setSearchQuery("")}
                  aria-label="Xoá tìm kiếm"
                  className="absolute right-2.5 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                >
                  <X className="size-3.5" />
                </button>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {filterTab("all", "Tất cả", list.length)}
              {filterTab("processing", "Đang xử lý", countProcessing)}
              {filterTab("done", "Hoàn thành", countDone)}
              {filterTab("failed", "Lỗi", countFailed)}
            </div>
          </div>

          {/* Batch actions bar (when something is selected) */}
          {selectedIds.size > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-primary/30 bg-primary/5 p-3">
              <div className="flex items-center gap-2">
                <span className="text-sm font-semibold text-foreground">Đã chọn {selectedIds.size} công việc</span>
                <button
                  type="button"
                  onClick={() => setSelectedIds(new Set())}
                  className="text-xs text-muted-foreground hover:text-foreground underline"
                >
                  Bỏ chọn
                </button>
              </div>
              <div className="flex items-center gap-2">
                {selectedDoneIds.length > 0 ? (
                  <a
                    href={api.batchZipUrl(selectedDoneIds)}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-card px-3 py-1.5 text-xs font-semibold text-foreground hover:bg-muted shadow-xs transition-colors"
                    download
                  >
                    <Download className="size-3.5" /> Tải ZIP đã chọn ({selectedDoneIds.length})
                  </a>
                ) : (
                  <button
                    type="button"
                    disabled
                    className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-card/50 px-3 py-1.5 text-xs font-semibold text-muted-foreground/60 cursor-not-allowed"
                    title="Chưa có công việc hoàn thành nào trong số đã chọn"
                  >
                    <Download className="size-3.5" /> Tải ZIP đã chọn (0)
                  </button>
                )}
                <Button
                  variant="danger"
                  className={`h-8 min-h-0 px-3 text-xs ${confirm.armed === "selected" ? "bg-destructive text-white hover:bg-destructive hover:text-white" : ""}`}
                  onClick={handleDeleteSelected}
                  disabled={busy || selectedDeletable === 0}
                  title={selectedDeletable === 0 ? "Không thể xoá công việc đang chạy hoặc đang chờ" : undefined}
                >
                  <Trash2 className="size-3.5" />
                  {confirm.armed === "selected" ? `Chắc chắn xoá ${selectedDeletable}?` : `Xoá đã chọn (${selectedDeletable})`}
                </Button>
              </div>
            </div>
          )}

          {/* Global actions: select all, download all, delete all */}
          <div className="flex flex-wrap items-center justify-between gap-3 text-xs">
            {filteredJobs.length > 0 ? (
              <label className="flex items-center gap-2 cursor-pointer font-medium text-muted-foreground hover:text-foreground">
                <input
                  type="checkbox"
                  checked={allFilteredSelected}
                  onChange={toggleSelectAllFiltered}
                  className="size-4 rounded border-slate-300 text-primary focus:ring-primary"
                />
                <span>Chọn tất cả ({filteredJobs.length})</span>
              </label>
            ) : <div />}
            <div className="flex items-center gap-3">
              {countDone > 0 && (
                <a
                  href={api.batchZipUrl(undefined, true)}
                  className="inline-flex items-center gap-1 font-semibold text-primary hover:underline"
                  download
                >
                  <Download className="size-3.5" /> Tải toàn bộ video xong ({countDone})
                </a>
              )}
              {deletableTotal > 0 && (
                <button
                  type="button"
                  onClick={handleDeleteAll}
                  disabled={busy}
                  className={`font-semibold transition-colors disabled:opacity-50 ${
                    confirm.armed === "all" ? "text-destructive font-bold" : "text-muted-foreground hover:text-destructive"
                  }`}
                  title="Công việc đang chạy hoặc đang chờ sẽ được giữ lại"
                >
                  {confirm.armed === "all" ? `Chắc chắn xoá ${deletableTotal} công việc?` : "Xoá tất cả công việc"}
                </button>
              )}
            </div>
          </div>

          {/* Job cards */}
          {filteredJobs.length === 0 ? (
            <EmptyState icon={ListVideo} title="Không tìm thấy công việc phù hợp" />
          ) : (
            <ul className="flex flex-col gap-3">
              {filteredJobs.map((job) => {
                const isSelected = selectedIds.has(job.id);
                const armed = confirm.armed === `job-${job.id}`;
                return (
                  <li
                    key={job.id}
                    className={`group flex items-center gap-3 rounded-xl border p-4 shadow-sm transition-colors duration-200 ${
                      isSelected ? "border-primary bg-primary/5" : "border-border bg-card hover:border-primary"
                    }`}
                  >
                    <input
                      type="checkbox"
                      checked={isSelected}
                      onChange={(e) => toggleOne(job.id, e.target.checked)}
                      aria-label={`Chọn ${job.title}`}
                      className="size-4 shrink-0 rounded border-slate-300 text-primary focus:ring-primary"
                    />
                    <FileVideo className="size-5 shrink-0 text-primary" aria-hidden />
                    <Link to={`/jobs/${job.id}`} className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <p className="truncate font-semibold group-hover:text-primary-strong">{job.title}</p>
                        <StatusBadge status={job.status} />
                      </div>
                      <p className="mt-1 text-sm text-muted-foreground">
                        {job.languages.map(langLabel).join(", ")} · {formatTime(job.created_at)}
                      </p>
                      {job.status === "running" && (
                        <div className="mt-3 flex items-center gap-3">
                          <ProgressBar value={job.progress} label={`Tiến độ ${job.title}`} />
                          <span className="shrink-0 text-xs font-semibold text-muted-foreground">
                            {job.step ? STEP_LABELS[job.step] : ""} {job.progress}%
                          </span>
                        </div>
                      )}
                      {job.status === "failed" && job.error && (
                        <p className="mt-2 line-clamp-1 text-sm text-destructive">{job.error}</p>
                      )}
                    </Link>

                    <div className="flex shrink-0 items-center gap-2">
                      {job.status === "done" && (
                        <a
                          href={api.zipUrl(job.id)}
                          className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-border bg-card px-2.5 text-xs font-semibold text-foreground hover:bg-muted"
                          title="Tải toàn bộ file kết quả (ZIP)"
                          download
                        >
                          <Download className="size-3" /> ZIP
                        </a>
                      )}
                      {!isActive(job) && (
                        <button
                          type="button"
                          onClick={() => handleDeleteOne(job)}
                          disabled={busy}
                          className={`rounded-lg px-2.5 py-1.5 text-xs font-semibold transition-colors disabled:opacity-50 ${
                            armed
                              ? "bg-destructive text-white"
                              : "text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                          }`}
                          title="Xoá công việc"
                          aria-label={`Xoá ${job.title}`}
                        >
                          {armed ? "Chắc chắn xoá?" : <Trash2 className="size-3.5" />}
                        </button>
                      )}
                      <Link to={`/jobs/${job.id}`} aria-label={`Mở ${job.title}`}>
                        <ChevronRight className="size-5 text-muted-foreground transition-colors group-hover:text-primary" aria-hidden />
                      </Link>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </section>
      )}
    </>
  );
}
