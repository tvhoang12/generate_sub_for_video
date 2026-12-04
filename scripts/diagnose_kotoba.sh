#!/usr/bin/env bash
# Chẩn đoán nhận diện tiếng Nhật (kotoba-whisper) trên server chạy SubStudio bằng Docker.
# Chỉ ĐỌC thông tin: không sửa code, .env, DB hay model của app. Không in API key.
#
#   bash diagnose_kotoba.sh                 # thông tin môi trường, phiên bản, model, log
#   bash diagnose_kotoba.sh --run-asr 388   # + chạy thử kotoba trên audio của job 388 (3 cấu hình)
#
# --run-asr nạp thêm 1 bản model (~1-2 GB RAM) trong container, mỗi cấu hình chạy ở tiến trình riêng
# (lỗi/crash không ảnh hưởng app); file tạm chỉ nằm trong /tmp của container.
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
"""One kotoba run in its own process: argv = job_id mode (original-nowords | original-words | fixed-words)."""
import json, sys, tempfile, time, traceback, wave
from pathlib import Path
import numpy as np
sys.path.insert(0, "/app/backend")
from app.config import settings
from faster_whisper import WhisperModel
from faster_whisper.utils import download_model

job_id, mode = sys.argv[1], sys.argv[2]
model_id = getattr(settings, "kotoba_model", "kotoba-tech/kotoba-whisper-v2.0-faster")
wav = settings.jobs_dir / job_id / "work" / "audio.wav"
with wave.open(str(wav), "rb") as f:
    print(f"audio: {wav}  {f.getframerate()} Hz, {f.getnchannels()} kênh, {8*f.getsampwidth()}-bit, {f.getnframes()/f.getframerate():.1f}s")
    audio = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").astype(np.float32) / 32768.0

src = Path(download_model(model_id, cache_dir=str(settings.models_dir / "huggingface"), local_files_only=True))
model_dir = src
if mode.startswith("fixed"):
    model_dir = Path(tempfile.mkdtemp(prefix="kotoba_fixed_"))
    for item in src.iterdir():
        if item.is_file() and item.name != "config.json":
            (model_dir / item.name).symlink_to(item.resolve())
    cfg = json.loads((src / "config.json").read_text())
    cfg["alignment_heads"] = [[1, h] for h in range(20)]
    (model_dir / "config.json").write_text(json.dumps(cfg))
print("alignment_heads:", json.loads((model_dir / "config.json").read_text()).get("alignment_heads"))

device = settings.funasr_device
cuda = device.startswith("cuda")
compute = getattr(settings, "kotoba_compute_type", "") or ("float16" if cuda else "int8")
t0 = time.time()
try:
    model = WhisperModel(str(model_dir), device="cuda" if cuda else "cpu", compute_type=compute,
                         cpu_threads=max(settings.funasr_threads, 0))
    print(f"nạp model: {time.time()-t0:.1f}s ({device}, {compute})")
    words = mode.endswith("-words") and not mode.endswith("nowords")
    t1 = time.time()
    segs, info = model.transcribe(
        audio, language="ja", task="transcribe", beam_size=getattr(settings, "kotoba_beam_size", 5),
        chunk_length=15, condition_on_previous_text=False, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": settings.funasr_vad_max_silence_ms},
        word_timestamps=words, **({"hallucination_silence_threshold": 2.0} if words else {}),
    )
    segs = list(segs)
    n_words = sum(len(s.words or []) for s in segs)
    print(f"KẾT QUẢ: OK  {len(segs)} đoạn, {n_words} từ, nhận diện {time.time()-t1:.1f}s")
    for s in segs[:8]:
        print(f"  [{s.start:6.2f} -> {s.end:6.2f}] {s.text}")
        if s.words:
            print("     từ:", " | ".join(f"{w.word}@{w.start:.2f}" for w in s.words[:12]))
except BaseException as e:
    print(f"KẾT QUẢ: LỖI {type(e).__name__}: {e}")
    traceback.print_exc(limit=3)
PY
  for mode in original-nowords original-words fixed-words; do
    echo; echo "----- $mode -----"
    docker exec "$CONTAINER" python /tmp/kotoba_diag.py "$JOB_ID" "$mode"
    echo "(mã thoát: $?  — 139 = segfault, 137 = bị kill do hết RAM)"
  done
  docker exec "$CONTAINER" sh -c 'rm -rf /tmp/kotoba_diag.py /tmp/kotoba_fixed_*'
fi

echo; echo "Đã lưu: $(pwd)/$OUT"
