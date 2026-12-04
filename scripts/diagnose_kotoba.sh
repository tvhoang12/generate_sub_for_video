#!/usr/bin/env bash
# Chẩn đoán nhận diện tiếng Nhật (kotoba-whisper) trên server chạy SubStudio bằng Docker.
# Chỉ ĐỌC thông tin: không sửa code, .env, DB hay model của app. Không in API key.
#
#   bash diagnose_kotoba.sh                 # thông tin môi trường, phiên bản, model, log
#   bash diagnose_kotoba.sh --run-asr 389   # + chạy thử kotoba trên audio của job 389 với KOTOBA_VAD=silero|none|funasr
#
# --run-asr dùng chính code của app (cần bản media.py mới), nạp thêm 1 bản model (~1-2 GB RAM); mỗi
# cấu hình chạy ở tiến trình riêng (lỗi/crash không ảnh hưởng app); file tạm chỉ nằm trong /tmp của container.
# Kết quả được ghi thêm vào kotoba_diag_<thời gian>.txt ở thư mục hiện tại.

CONTAINER="${CONTAINER:-substudio}"
RUN_ASR=0
JOB_ID=""
if [ "$1" = "--run-asr" ]; then RUN_ASR=1; JOB_ID="${2:-}"; fi
OUT="kotoba_diag_$(date +%Y%m%d_%H%M%S).txt"
exec > >(tee "$OUT") 2>&1

section() { echo; echo "===== $* ====="; }

section "MÁY CHỦ"
date -Is; hostname; uname -srm
echo "CPU: $(nproc) lõi"; free -h; docker --version; docker compose version 2>/dev/null

section "CONTAINER"
docker ps -a --filter "name=^${CONTAINER}$" --format "{{.Names}}  {{.Image}}  {{.Status}}"
docker inspect "$CONTAINER" --format 'Giới hạn RAM: {{.HostConfig.Memory}} (0 = không giới hạn)  CPU: {{.HostConfig.NanoCpus}}
Thư mục compose: {{index .Config.Labels "com.docker.compose.project.working_dir"}}
Mounts:{{range .Mounts}}
  {{.Source}} -> {{.Destination}}{{end}}'
docker stats --no-stream --format "Đang dùng: {{.MemUsage}}  CPU {{.CPUPerc}}" "$CONTAINER"

PROJECT_DIR="$(docker inspect "$CONTAINER" --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' 2>/dev/null)"
if [ -n "$PROJECT_DIR" ] && [ -d "$PROJECT_DIR/.git" ]; then
  section "GIT TRÊN SERVER ($PROJECT_DIR)"
  git -C "$PROJECT_DIR" branch --show-current
  git -C "$PROJECT_DIR" log --oneline -3
  git -C "$PROJECT_DIR" status --short | head -30
fi

section "BIẾN MÔI TRƯỜNG LIÊN QUAN (không có key/secret)"
docker exec "$CONTAINER" sh -c 'env | grep -E "^(JA_ASR_ENGINE|KOTOBA_|FUNASR_|MODELS_DIR|MODELSCOPE_CACHE|HF_HOME|DATA_DIR|JOBS_DIR|TRANSLATOR_PROVIDER|TRANSLATE_|CONTEXT_MAX_CHARS|MAX_CUE_SECONDS|OMP_NUM_THREADS)=" | sort'

section "PHIÊN BẢN THƯ VIỆN TRONG CONTAINER"
docker exec -i "$CONTAINER" python - <<'PY'
import importlib.metadata as md, sys, platform
print("python", sys.version.split()[0], platform.machine())
for name in ["faster-whisper", "ctranslate2", "av", "onnxruntime", "numpy", "torch", "torchaudio", "funasr", "huggingface-hub", "tokenizers"]:
    try:
        print(f"{name:16} {md.version(name)}")
    except md.PackageNotFoundError:
        print(f"{name:16} (không cài)")
# which packages require PyAV, and which version range
import re
for dist in md.distributions():
    for req in dist.requires or []:
        if re.match(r"av(?![\w-])", req, re.I):
            print("  av được yêu cầu bởi:", dist.metadata["Name"], "->", req)
try:
    import ctranslate2
    print("ctranslate2 CUDA devices:", ctranslate2.get_cuda_device_count())
    print("ctranslate2 compute types cpu:", sorted(ctranslate2.get_supported_compute_types("cpu")))
except Exception as e:
    print("ctranslate2 lỗi:", e)
PY

section "CODE ĐANG CHẠY (bản sửa đã có chưa?)"
docker exec "$CONTAINER" sh -c '
f=/app/backend/app/pipeline/media.py
for sym in "def read_wav_16k" "def _kotoba_model_dir" "DISTIL_ALIGNMENT_HEADS" "word_timestamps=True" "def _transcribe_kotoba"; do
  if grep -q "$sym" "$f"; then echo "  có   : $sym"; else echo "  THIẾU: $sym"; fi
done
grep -n "kotoba_fix_alignment_heads" /app/backend/app/config.py >/dev/null && echo "  có   : KOTOBA_FIX_ALIGNMENT_HEADS trong config.py" || echo "  THIẾU: KOTOBA_FIX_ALIGNMENT_HEADS trong config.py"'

section "MODEL KOTOBA TRÊN ĐĨA"
docker exec -i "$CONTAINER" python - <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, "/app/backend")
from app.config import settings
print("KOTOBA_MODEL:", getattr(settings, "kotoba_model", "(chưa có trong config)"))
root = settings.models_dir
print("MODELS_DIR:", root)
found = False
for cfg in sorted(root.glob("**/config.json")):
    if "kotoba" not in str(cfg).lower():
        continue
    found = True
    d = cfg.parent
    try:
        heads = json.loads(cfg.read_text()).get("alignment_heads")
    except Exception as e:
        heads = f"không đọc được: {e}"
    print(f"\n{d}")
    for f in sorted(d.iterdir()):
        size = f.stat().st_size if f.exists() else -1
        link = f" -> {f.resolve()}" if f.is_symlink() else ""
        print(f"  {f.name:28} {size/1e6:10.1f} MB{link}")
    print("  alignment_heads:", heads)
if not found:
    print("Không thấy model kotoba nào trong MODELS_DIR")
PY

section "LOG GẦN ĐÂY (kotoba / lỗi)"
docker logs --tail 400 "$CONTAINER" 2>&1 | grep -iE "kotoba|faster_whisper|bad_alloc|MemoryError|Traceback|Error|job [0-9]+ (failed|done)|Killed|OOM" | tail -60
echo "--- kernel OOM (nếu có quyền đọc dmesg)"
dmesg 2>/dev/null | grep -iE "out of memory|oom-kill" | tail -5 || true

if [ "$RUN_ASR" = "1" ]; then
  section "CHẠY THỬ KOTOBA TRÊN JOB ${JOB_ID:-?}"
  if [ -z "$JOB_ID" ]; then echo "Thiếu job id: bash $0 --run-asr <job_id>"; exit 1; fi
  docker exec -i "$CONTAINER" sh -c 'cat > /tmp/kotoba_diag.py' <<'PY'
"""One kotoba run through the app's own code, in its own process: argv = job_id vad_mode (silero | none | funasr)."""
import dataclasses, sys, tempfile, time, traceback
from pathlib import Path
sys.path.insert(0, "/app/backend")
from app.config import settings
from app.pipeline import media
from app.pipeline.subtitles import tighten_timing, uncovered_speech

job_id, mode = sys.argv[1], sys.argv[2]
wav = settings.jobs_dir / job_id / "work" / "audio.wav"
media.settings = dataclasses.replace(settings, kotoba_vad=mode)
mmss = lambda ms: f"{ms // 60000:02d}:{ms / 1000 % 60:05.2f}"
try:
    speech = media.detect_speech(wav)
    print(f"FunASR VAD: {len(speech)} vùng có tiếng nói:", ", ".join(f"{mmss(s)}-{mmss(e)}" for s, e in speech[:40]))
    t = time.time()
    _, cues = media._transcribe_kotoba(wav, Path(tempfile.mkdtemp()) / "asr", speech)
    cues = tighten_timing(cues, speech, int(settings.max_cue_seconds * 1000))
    print(f"KẾT QUẢ: OK  {len(cues)} dòng phụ đề, {time.time() - t:.1f}s")
    for c in cues[:60]:
        print(f"  {mmss(c.start_ms)} -> {mmss(c.end_ms)}  {c.text}")
    missed = uncovered_speech(cues, speech)
    print(f"Vùng có tiếng nói nhưng KHÔNG có phụ đề: {len(missed)}", ", ".join(f"{mmss(s)}-{mmss(e)}" for s, e in missed[:40]))
except BaseException as e:
    print(f"KẾT QUẢ: LỖI {type(e).__name__}: {e}")
    traceback.print_exc(limit=4)
PY
  for mode in silero none funasr; do
    echo; echo "----- KOTOBA_VAD=$mode -----"
    docker exec "$CONTAINER" python /tmp/kotoba_diag.py "$JOB_ID" "$mode"
    echo "(mã thoát: $?  — 139 = segfault, 137 = bị kill do hết RAM)"
  done
  docker exec "$CONTAINER" sh -c 'rm -rf /tmp/kotoba_diag.py'
fi

echo; echo "Đã lưu: $(pwd)/$OUT"
