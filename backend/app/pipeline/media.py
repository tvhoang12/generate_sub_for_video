"""ffmpeg / FunASR / kotoba-whisper process and model wrappers."""

import json
import logging
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any

from ..config import settings
from .fonts import default_fonts_dir
from .subtitles import Cue, is_non_speech

log = logging.getLogger("substudio.media")

_model_lock = threading.Lock()
_asr_model: Any = None
_vad_model: Any = None
_kotoba_model: Any = None


class MediaError(RuntimeError):
    pass


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
        )
    except FileNotFoundError as e:
        raise MediaError(f"Không tìm thấy chương trình: {cmd[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise MediaError(f"{Path(cmd[0]).name} chạy quá {timeout}s") from e
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise MediaError(f"{Path(cmd[0]).name} lỗi (mã {proc.returncode}): " + " | ".join(tail))
    return proc


def probe_duration(video: Path) -> float:
    proc = _run(
        [settings.ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(video)],
        timeout=60,
    )
    return float(proc.stdout.strip() or 0)


def probe_video_dimensions(video: Path) -> tuple[int, int]:
    """Return (width, height) of the video, defaulting to (1920, 1080) on failure."""
    try:
        proc = _run(
            [settings.ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(video)],
            timeout=30,
        )
        parts = proc.stdout.strip().split("x")
        if len(parts) >= 2:
            w, h = int(parts[0]), int(parts[1])
            if w > 0 and h > 0:
                return w, h
    except Exception as e:
        log.warning("probe_video_dimensions thất bại với %s: %s", video, e)
    return 1920, 1080


def extract_audio(video: Path, wav: Path) -> None:
    """16 kHz mono PCM, the format FunASR expects."""
    cmd = [settings.ffmpeg, "-v", "error", "-y"]
    if settings.ffmpeg_threads > 0:
        cmd.extend(["-threads", str(settings.ffmpeg_threads)])
    cmd.extend([
        "-i", str(video), "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", "pcm_s16le", str(wav)
    ])
    _run(cmd, timeout=600)


def _ensure_models_dir() -> None:
    settings.models_dir.mkdir(parents=True, exist_ok=True)
    if "MODELSCOPE_CACHE" not in os.environ:
        os.environ["MODELSCOPE_CACHE"] = str(settings.models_dir)


def get_asr_model():
    global _asr_model
    if _asr_model is None:
        with _model_lock:
            if _asr_model is None:
                _ensure_models_dir()
                import torch
                if settings.funasr_threads > 0:
                    torch.set_num_threads(settings.funasr_threads)
                from funasr import AutoModel
                log.info("Loading FunASR model %s (device: %s)...", settings.funasr_model, settings.funasr_device)
                kwargs: dict[str, Any] = {
                    "model": settings.funasr_model,
                    "device": settings.funasr_device,
                    "disable_update": True,
                }
                if settings.funasr_vad_model:
                    kwargs["vad_model"] = settings.funasr_vad_model
                    kwargs["vad_kwargs"] = {
                        "max_single_segment_time": settings.funasr_vad_max_segment_ms,
                        "max_end_silence_time": settings.funasr_vad_max_silence_ms,
                        "speech_noise_thres": settings.funasr_vad_speech_noise_thres,
                    }
                if settings.funasr_punc_model:
                    kwargs["punc_model"] = settings.funasr_punc_model
                _asr_model = AutoModel(**kwargs)
    return _asr_model


def get_kotoba_model():
    """kotoba-whisper (Japanese-tuned Whisper) through faster-whisper / CTranslate2."""
    global _kotoba_model
    if _kotoba_model is None:
        with _model_lock:
            if _kotoba_model is None:
                _ensure_models_dir()
                from faster_whisper import WhisperModel
                device = settings.funasr_device
                cuda = device.startswith("cuda")
                device_index = int(device.split(":", 1)[1]) if cuda and ":" in device else 0
                compute_type = settings.kotoba_compute_type or ("float16" if cuda else "int8")
                log.info("Loading kotoba-whisper model %s (device: %s, %s)...", settings.kotoba_model, device, compute_type)
                _kotoba_model = WhisperModel(
                    _kotoba_model_dir(),
                    device="cuda" if cuda else "cpu",
                    device_index=device_index,
                    compute_type=compute_type,
                    cpu_threads=max(settings.funasr_threads, 0),
                )
    return _kotoba_model


# kotoba-whisper is distilled to a 2-layer decoder, but its published config keeps Whisper large-v3's
# alignment heads (decoder layers 7-25). CTranslate2 then reads past the decoder while computing word
# timestamps and dies with std::bad_alloc. distil-large-v3 uses every head of its last decoder layer.
DISTIL_ALIGNMENT_HEADS = [[1, h] for h in range(20)]


def _kotoba_model_dir() -> str:
    """Local folder of the kotoba model (downloaded on first use), with usable alignment heads."""
    src = Path(settings.kotoba_model)
    if not src.is_dir():
        from faster_whisper.utils import download_model
        src = Path(download_model(settings.kotoba_model, cache_dir=str(settings.models_dir / "huggingface")))
    if not settings.kotoba_fix_alignment_heads:
        return str(src)
    config = json.loads((src / "config.json").read_text(encoding="utf-8"))
    if config.get("alignment_heads") == DISTIL_ALIGNMENT_HEADS:
        return str(src)

    # Same files, linked (model.bin is ~1.5 GB), plus the corrected config.json
    fixed = settings.models_dir / "kotoba-fixed" / re.sub(r"[^\w.-]+", "_", settings.kotoba_model)
    fixed.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        target = fixed / item.name
        if item.name == "config.json" or not item.is_file():
            continue
        if target.is_symlink() or target.exists():
            target.unlink()
        try:
            target.symlink_to(item.resolve())
        except OSError:  # no symlink rights (Windows): copy instead
            import shutil
            shutil.copy2(item, target)
    config["alignment_heads"] = DISTIL_ALIGNMENT_HEADS
    (fixed / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    return str(fixed)


def get_vad_model():
    global _vad_model
    if _vad_model is None:
        with _model_lock:
            if _vad_model is None:
                _ensure_models_dir()
                import torch
                if settings.funasr_threads > 0:
                    torch.set_num_threads(settings.funasr_threads)
                from funasr import AutoModel
                log.info("Loading FunASR VAD model %s (device: %s)...", settings.funasr_vad_model, settings.funasr_device)
                _vad_model = AutoModel(
                    model=settings.funasr_vad_model,
                    device=settings.funasr_device,
                    disable_update=True,
                    max_single_segment_time=settings.funasr_vad_max_segment_ms,
                    max_end_silence_time=settings.funasr_vad_max_silence_ms,
                    speech_noise_thres=settings.funasr_vad_speech_noise_thres,
                )
    return _vad_model


def detect_speech(wav: Path) -> list[tuple[int, int]]:
    """Voice-activity regions in milliseconds on the original timeline."""
    try:
        vad = get_vad_model()
        res = vad.generate(input=str(wav))
        regions: list[tuple[int, int]] = []
        if res and isinstance(res, list) and len(res) > 0:
            value = res[0].get("value", [])
            for seg in value:
                if isinstance(seg, (list, tuple)) and len(seg) >= 2:
                    regions.append((int(seg[0]), int(seg[1])))
        return regions
    except Exception as e:
        log.warning("FunASR VAD error: %s, falling back to full audio duration", e)
        duration_ms = int(probe_duration(wav) * 1000)
        return [(0, max(duration_ms, 1000))]


def _clean_rich_text(text: str) -> str:
    """Strip rich transcription tags (<|BGM|>, <|Speech|>, emotion tags, etc.)."""
    try:
        from funasr.utils.postprocess_utils import rich_transcription_postprocess
        cleaned = rich_transcription_postprocess(text)
    except Exception:
        cleaned = text
    # Safety regex fallback for any leftover tags like <|zh|>, <|BGM|>, etc.
    cleaned = re.sub(r"<\|[^|>]+\|>", "", cleaned)
    return cleaned.strip()


def split_segment_cues(
    start_ms: int,
    end_ms: int,
    text: str,
    max_dur_ms: int = 4000,
    speech_regions: list[tuple[int, int]] | None = None,
) -> list[tuple[int, int, str]]:
    """Split a long segment into natural cadence-level subtitle cues.

    Splits by speaker pauses, sentence terminators (。？！?!；;\n), and clause
    delimiters (，,、…) when the segment duration exceeds max_dur_ms or when
    internal silence gaps / pauses are detected.
    """
    dur = end_ms - start_ms
    cleaned = text.strip()
    if not cleaned:
        return []

    # Filter speech regions that overlap with this segment
    inside_speech: list[tuple[int, int]] = []
    if speech_regions:
        inside_speech = [
            (max(start_ms, s), min(end_ms, e))
            for s, e in speech_regions
            if s < end_ms and e > start_ms and min(end_ms, e) > max(start_ms, s)
        ]

    # Split text into candidate phrases/clauses
    # Step A: Sentence terminators: 。？！?!；;\n
    parts = re.split(r"([。？！?!；;\n]+)", cleaned)
    sents: list[str] = []
    for i in range(0, len(parts), 2):
        s = parts[i]
        delim = parts[i + 1] if i + 1 < len(parts) else ""
        t = (s + delim).strip()
        if t:
            sents.append(t)

    # Step B: If long or containing internal pauses, further break on commas/pauses
    phrases: list[str] = []
    for s in (sents or [cleaned]):
        comma_parts = re.split(r"([，,、…]+)", s)
        if len(comma_parts) > 2 and (dur > max_dur_ms or len(s) > 14 or len(inside_speech) > 1):
            for j in range(0, len(comma_parts), 2):
                cp = comma_parts[j]
                cp_delim = comma_parts[j + 1] if j + 1 < len(comma_parts) else ""
                sub_clause = (cp + cp_delim).strip()
                if sub_clause:
                    phrases.append(sub_clause)
        else:
            phrases.append(s)

    # If only 1 phrase
    if len(phrases) <= 1:
        if dur <= max_dur_ms:
            return [(start_ms, end_ms, cleaned)]
        # Long phrase without punctuation: split by space (Western languages) if available
        words = cleaned.split(" ")
        if len(words) >= 4 and dur > max_dur_ms:
            mid = len(words) // 2
            phrases = [" ".join(words[:mid]), " ".join(words[mid:])]
        else:
            return [(start_ms, end_ms, cleaned)]

    # Guard against over-splitting into sub-second blips if overall duration is too short
    if dur < 1600 and len(phrases) > 1:
        return [(start_ms, end_ms, cleaned)]

    # Case A: If inside_speech count matches phrases count exactly and > 1, align 1:1!
    if len(inside_speech) == len(phrases) and len(inside_speech) > 1:
        result: list[tuple[int, int, str]] = []
        for i, p in enumerate(phrases):
            s_st, s_en = inside_speech[i]
            if s_en - s_st < 800:
                s_en = min(end_ms, s_st + 800)
            result.append((s_st, s_en, p))
        return result

    # Case B: Proportional split with silence-boundary anchoring
    total_chars = max(sum(len(p) for p in phrases), 1)
    result = []
    curr_start = start_ms
    for i, p in enumerate(phrases):
        if i == len(phrases) - 1:
            curr_end = end_ms
        else:
            fraction = len(p) / total_chars
            curr_end = curr_start + int(dur * fraction)

        # If speech regions exist, anchor curr_end to closest pause/end of speech region
        if inside_speech and i < len(phrases) - 1:
            for _, s_en in inside_speech:
                if abs(s_en - curr_end) <= 800 and s_en > curr_start + 400:
                    curr_end = s_en
                    break

        if curr_end > curr_start:
            result.append((curr_start, curr_end, p))
        curr_start = curr_end

    return result or [(start_ms, end_ms, cleaned)]


def transcribe(
    wav: Path,
    language: str,
    out_base: Path,
    speech: list[tuple[int, int]] | None = None,
) -> tuple[str, list[Cue]]:
    """Run FunASR (SenseVoiceSmall) with VAD to produce timestamped cues.
    Japanese goes to kotoba-whisper instead (JA_ASR_ENGINE=kotoba): directly when the film says so,
    or after SenseVoice's auto-detection heard Japanese."""
    if language == "ja" and _use_kotoba():
        return _transcribe_kotoba(wav, out_base, speech)
    model = get_asr_model()
    gen_kwargs: dict[str, Any] = {
        "input": str(wav),
        "use_itn": True,
        "batch_size_s": 60,
        "merge_vad": settings.funasr_merge_vad,
        "merge_length_s": settings.funasr_merge_length_s,
        "sentence_timestamp": True,
    }
    # Language: SenseVoice supports "auto", "zh", "en", "yue", "ja", "ko"
    if language and language != "auto":
        gen_kwargs["language"] = language
    else:
        gen_kwargs["language"] = "auto"

    try:
        res_list = model.generate(**gen_kwargs)
    except Exception as e:
        raise MediaError(f"Lỗi khi chạy FunASR nhận diện giọng nói: {e}") from e

    res = res_list[0] if res_list and isinstance(res_list, list) else {}
    raw_full_text = res.get("text", "")

    # Detect language if set to auto
    detected = language
    if not detected or detected == "auto":
        # Look for language tags like <|zh|>, <|en|>, <|ja|>, <|ko|>, <|yue|>
        m = re.search(r"<\|(zh|en|ja|ko|yue|vi|th)\|>", raw_full_text)
        if m:
            detected = m.group(1)
            if detected == "yue":
                detected = "zh"
        else:
            detected = "zh"  # default to Chinese for FunASR if unidentified
        if detected == "ja" and _use_kotoba():
            log.info("Auto-detection heard Japanese: transcribing again with kotoba-whisper")
            return _transcribe_kotoba(wav, out_base, speech)

    sentence_info = res.get("sentence_info", [])
    cues: list[Cue] = []
    max_cue_ms = int(settings.max_cue_seconds * 1000)

    if sentence_info:
        for seg in sentence_info:
            raw_seg_text = seg.get("text") or seg.get("sentence", "")
            clean_text = _clean_rich_text(raw_seg_text)
            if is_non_speech(clean_text):
                continue
            start_ms = int(seg.get("start", 0))
            end_ms = int(seg.get("end", 0))
            if end_ms > start_ms and clean_text:
                for sub_start, sub_end, sub_text in split_segment_cues(
                    start_ms, end_ms, clean_text, max_dur_ms=max_cue_ms, speech_regions=speech
                ):
                    cues.append(Cue(len(cues) + 1, sub_start, sub_end, sub_text))

    if not cues and raw_full_text:
        clean_text = _clean_rich_text(raw_full_text)
        if clean_text and not is_non_speech(clean_text):
            duration_ms = int(probe_duration(wav) * 1000)
            for sub_start, sub_end, sub_text in split_segment_cues(
                0, duration_ms, clean_text, max_dur_ms=max_cue_ms, speech_regions=speech
            ):
                cues.append(Cue(len(cues) + 1, sub_start, sub_end, sub_text))

    _write_asr_debug(out_base, detected, raw_full_text, sentence_info, cues)
    return detected, cues


def _write_asr_debug(out_base: Path, detected: str, raw_text: str, segments: list, cues: list[Cue], engine: str = "funasr") -> None:
    """Save debug / report JSON for traceability."""
    out_json = out_base.with_suffix(".json")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    debug_data = {
        "engine": engine,
        "detected_language": detected,
        "cue_count": len(cues),
        "raw_text": raw_text,
        "sentence_info": segments,
        "cues": [{"id": c.id, "start_ms": c.start_ms, "end_ms": c.end_ms, "text": c.text} for c in cues],
    }
    out_json.write_text(json.dumps(debug_data, ensure_ascii=False, indent=2), encoding="utf-8")


def _use_kotoba() -> bool:
    return settings.ja_asr_engine == "kotoba"


_SENTENCE_END = tuple("。？！?!")
_MAX_WORD_MS = 1500  # longer "words" are alignment errors, not speech
_NOT_COUNTED = re.compile(r"[\s。、，,.？！?!…「」『』]")  # ignored when measuring a fragment


def group_words(words: list[tuple[int, int, str]], max_dur_ms: int, max_gap_ms: int) -> list[tuple[int, int, str]]:
    """Join timed words (ms) into subtitle cues: a cue ends at a sentence end, at a pause of
    max_gap_ms or more, or before it would last longer than max_dur_ms. kotoba-whisper writes
    little punctuation, so the pauses do most of the splitting.

    A fragment of 1-2 characters is never a cue of its own: Whisper often times a segment's first
    word too early (あ@10.97 | ん@14.46 for あんた), and splitting there would break the word. Across a
    pause it moves to the start of the following words; at the end it joins the previous cue."""
    cues: list[tuple[int, int, str]] = []
    current: list[tuple[int, int, str]] = []

    def text_of(items: list[tuple[int, int, str]]) -> str:
        return "".join(t for _, _, t in items).strip()

    def tiny(items: list[tuple[int, int, str]]) -> bool:
        return len(_NOT_COUNTED.sub("", text_of(items))) <= 2

    def flush() -> None:
        text = text_of(current)
        if text:
            cues.append((current[0][0], current[-1][1], text))
        current.clear()

    for start, end, text in words:
        start = max(start, end - _MAX_WORD_MS)  # a word stretched back over silence starts too early
        if current:
            gap = start - current[-1][1] >= max_gap_ms
            if tiny(current):
                if gap:  # isolated or mistimed fragment: show it together with the speech that follows
                    current[:] = [(start, start, t) for _, _, t in current]
            elif gap or end - current[0][0] > max_dur_ms:
                flush()
        current.append((start, end, text))
        if text.strip().endswith(_SENTENCE_END) and not tiny(current):
            flush()
    if current and cues and tiny(current):  # trailing fragment: same segment, so same sentence
        prev_start, _, prev_text = cues.pop()
        current.insert(0, (prev_start, prev_start, prev_text))
    flush()
    return cues


def read_wav_16k(wav: Path):
    """The 16 kHz mono PCM WAV from extract_audio as float32 samples in [-1, 1]."""
    import wave

    import numpy as np

    with wave.open(str(wav), "rb") as f:
        if f.getframerate() != 16000 or f.getnchannels() != 1 or f.getsampwidth() != 2:
            raise MediaError(
                f"Audio phải là WAV 16 kHz mono 16-bit (nhận được {f.getframerate()} Hz, "
                f"{f.getnchannels()} kênh, {8 * f.getsampwidth()}-bit)"
            )
        frames = f.readframes(f.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0


def kotoba_vad_options(mode: str, speech: list[tuple[int, int]] | None) -> dict[str, Any]:
    """Which parts of the audio kotoba-whisper listens to (KOTOBA_VAD).

    none   - all of it (default). Slowest, but nothing is skipped before the model hears it.
    funasr - only FunASR's voice-activity regions (padded, nearby ones joined).
    silero - faster-whisper's Silero VAD. Fast, but it treats speech over music as silence: on a
             trailer it removed 34 of 49 seconds, including two spoken lines.
    """
    if mode == "silero":
        return {"vad_filter": True, "vad_parameters": {"min_silence_duration_ms": settings.funasr_vad_max_silence_ms}}
    if mode == "funasr" and speech:
        clips: list[list[int]] = []
        for start, end in sorted(speech):
            start, end = max(0, start - 300), end + 300
            if clips and start - clips[-1][1] < 1000:
                clips[-1][1] = max(clips[-1][1], end)
            else:
                clips.append([start, end])
        return {"vad_filter": False, "clip_timestamps": [ms / 1000 for clip in clips for ms in clip]}
    return {"vad_filter": False}


def _transcribe_kotoba(wav: Path, out_base: Path, speech: list[tuple[int, int]] | None) -> tuple[str, list[Cue]]:
    model = get_kotoba_model()
    try:
        segments, _info = model.transcribe(
            read_wav_16k(wav),  # decoded here: faster-whisper's own decoder needs a newer PyAV than the image has
            language="ja",
            task="transcribe",
            beam_size=settings.kotoba_beam_size,
            chunk_length=15,  # recommended by the kotoba-whisper model card
            condition_on_previous_text=False,  # avoids repetition loops over music
            word_timestamps=True,
            **kotoba_vad_options(settings.kotoba_vad, speech),
            hallucination_silence_threshold=2.0,
        )
        segments = list(segments)
    except Exception as e:
        raise MediaError(f"Lỗi khi chạy kotoba-whisper nhận diện tiếng Nhật: {e}") from e

    max_cue_ms = int(settings.max_cue_seconds * 1000)
    cues: list[Cue] = []
    debug_segments = []
    for seg in segments:
        text = seg.text.strip()
        debug_segments.append({"start": int(seg.start * 1000), "end": int(seg.end * 1000), "text": text})
        if not text or is_non_speech(text):
            continue
        words = [(int(w.start * 1000), int(w.end * 1000), w.word) for w in (seg.words or []) if w.word.strip()]
        if words:
            pieces = group_words(words, max_cue_ms, settings.funasr_vad_max_silence_ms)
        else:
            pieces = split_segment_cues(
                int(seg.start * 1000), int(seg.end * 1000), text, max_dur_ms=max_cue_ms, speech_regions=speech
            )
        for start_ms, end_ms, piece in pieces:
            if end_ms > start_ms and piece and not is_non_speech(piece):
                cues.append(Cue(len(cues) + 1, start_ms, end_ms, piece))

    raw_text = "".join(d["text"] for d in debug_segments)
    _write_asr_debug(out_base, "ja", raw_text, debug_segments, cues, engine="kotoba-whisper")
    return "ja", cues


def _filter_path(path: Path) -> str:
    """Escape a path for use inside an ffmpeg filtergraph (Windows drive colons, quotes)."""
    return str(path).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


def burn_subtitles(video: Path, ass: Path, out: Path, fonts_dir: Path | None = None) -> None:
    if fonts_dir is None:
        fonts_dir = default_fonts_dir()
    ass_path_escaped = _filter_path(ass)
    if fonts_dir:
        fonts_dir_escaped = _filter_path(fonts_dir)
        vf = f"ass='{ass_path_escaped}':fontsdir='{fonts_dir_escaped}':shaping=complex"
    else:
        vf = f"ass='{ass_path_escaped}':shaping=complex"
    cmd = [settings.ffmpeg, "-v", "error", "-y"]
    if settings.ffmpeg_threads > 0:
        cmd.extend(["-threads", str(settings.ffmpeg_threads)])
    if settings.ffmpeg_filter_threads > 0:
        cmd.extend(["-filter_threads", str(settings.ffmpeg_filter_threads)])
    cmd.extend([
        "-i", str(video), "-vf", vf,
    ])
    if settings.video_encoder == "h264_nvenc":
        cmd.extend(["-c:v", "h264_nvenc", "-preset", "p4", "-cq", str(settings.video_crf)])
    else:
        cmd.extend(["-c:v", "libx264", "-preset", settings.video_preset, "-crf", str(settings.video_crf)])
    if settings.ffmpeg_threads > 0:
        cmd.extend(["-threads", str(settings.ffmpeg_threads)])
    cmd.extend([
        "-c:a", "copy", "-movflags", "+faststart", str(out)
    ])
    _run(cmd, timeout=7200)
