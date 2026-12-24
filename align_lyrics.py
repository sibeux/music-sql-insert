#!/usr/bin/env python3
r"""
Word-level lyrics aligner for Cybeat Music UPLOAD folder.

Pipeline:
1. Find local .lrc (same folder or parent of flac/) or optionally fetch from LRCLIB.
2. Separate vocals from instruments using Demucs (--two-stems=vocals).
3. Run word-level forced alignment using stable-ts (Whisper align):
   - Line-windowed mode (default when input has line timestamps): aligns each
     lyric line inside its own [start, end] audio window so timestamps never
     collapse or drift across verses/choruses.
   - Full-song mode (when input is plain unsynced text): aligns the full track.
   - Applies anti-collapse smoothing so words in heavy-reverb sections stay
     smoothly spaced instead of piling onto one timestamp.
4. Export Enhanced LRC ([mm:ss.xx]<mm:ss.xx>word ...) and optionally JSON.

Usage examples:
    # Single track (auto-detects matching .lrc in parent folder or fetches LRCLIB)
    .\.venv-lyrics\Scripts\python.exe align_lyrics.py "2-Anisong\Akai wana who loves it  ADAMAS\flac\1. Akai Wana (Who Loves It).opus" --lang ja

    # Entire album folder
    .\.venv-lyrics\Scripts\python.exe align_lyrics.py "2-Anisong\Akai wana who loves it  ADAMAS" --lang ja

    # Fast test without Demucs vocal separation (less accurate on loud music)
    .\.venv-lyrics\Scripts\python.exe align_lyrics.py "path\to\song.opus" --no-demucs --model base
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import requests
from mutagen import File as MutagenFile

AUDIO_EXTENSIONS = {".mp3", ".flac", ".opus", ".ogg", ".m4a", ".wav", ".aac"}
SAMPLE_RATE = 16000
WINDOW_PAD_SEC = 0.35

INSTRUMENTAL_PATTERNS = re.compile(
    r"(\binstrumental\b|\boff\s*vocal\b|\bkaraoke\b|\bminus\s*one\b|\binst\.?\b)",
    re.IGNORECASE,
)
LRC_LINE_RE = re.compile(r"^\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]\s*(.*)$")
LRC_META_TAG_RE = re.compile(r"^\[(ar|ti|al|au|by|offset|re|ve|length):.*\]$", re.IGNORECASE)
WORD_TAG_RE = re.compile(r"<\d{1,2}:\d{2}(?:\.\d{1,3})?>")
NON_LYRIC_LINE_RE = re.compile(r"^[\s.…♪♫\-~_]+$")
GENIUS_NOISE_RE = re.compile(r"^(you might also like|\d*embed|see .+ live|get tickets as low as.*)$", re.IGNORECASE)


@dataclass
class WordTiming:
    text: str
    start: float
    end: float


@dataclass
class LyricLine:
    text: str
    start: float | None = None
    end: float | None = None
    words: list[WordTiming] = field(default_factory=list)


def format_lrc_time(seconds: float) -> str:
    """Format seconds into mm:ss.xx (centiseconds) standard LRC timestamp."""
    seconds = max(0.0, seconds)
    minutes = int(seconds // 60)
    secs = seconds % 60
    return f"{minutes:02d}:{secs:05.2f}"


def is_instrumental_path(audio_path: Path) -> bool:
    if any(part.lower() == "5-instrumental" for part in audio_path.parts):
        return True
    return bool(INSTRUMENTAL_PATTERNS.search(audio_path.stem))


def parse_lrc(content: str) -> tuple[list[str], list[LyricLine]]:
    """
    Parse LRC or plain text into (metadata_headers, lyric_lines).
    Strips inline <mm:ss.xx> tags, Genius section headers ([Verse 1], etc.),
    and common scrape artifacts so alignment starts clean.
    """
    headers: list[str] = []
    lines: list[LyricLine] = []

    for raw in content.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue

        match = LRC_LINE_RE.match(stripped)
        if match:
            mm, ss, frac, text = match.groups()
            frac_sec = int(frac) / (10 ** len(frac)) if frac else 0.0
            timestamp = int(mm) * 60 + int(ss) + frac_sec
            clean_text = WORD_TAG_RE.sub("", text).strip()
            if not clean_text or NON_LYRIC_LINE_RE.match(clean_text):
                continue
            lines.append(LyricLine(text=clean_text, start=timestamp))
        elif LRC_META_TAG_RE.match(stripped):
            headers.append(stripped)
        elif stripped.startswith("[") and stripped.endswith("]"):
            # Skip section markers like [Verse 1: ...], [Chorus], [Instrumental Outro]
            continue
        elif GENIUS_NOISE_RE.match(stripped):
            continue
        else:
            clean_text = WORD_TAG_RE.sub("", stripped).strip()
            if clean_text and not NON_LYRIC_LINE_RE.match(clean_text):
                lines.append(LyricLine(text=clean_text, start=None))

    # Infer each synced line's upper bound from the next line's start time
    for idx, line in enumerate(lines):
        if line.start is not None and idx + 1 < len(lines) and lines[idx + 1].start is not None:
            line.end = max(line.start + 0.5, lines[idx + 1].start)

    return headers, lines


def find_local_lrc(audio_path: Path) -> Path | None:
    """
    Look for a matching .lrc file:
    1. Same folder as audio: <dir>/<stem>.lrc
    2. Parent folder (Cybeat UPLOAD pattern: Album/song.lrc for Album/flac/song.opus)
    """
    candidates = [
        audio_path.with_suffix(".lrc"),
        audio_path.parent.parent / f"{audio_path.stem}.lrc",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def read_audio_metadata(audio_path: Path) -> dict[str, object]:
    meta: dict[str, object] = {
        "title": audio_path.stem,
        "artist": "",
        "album": "",
        "duration": None,
    }
    try:
        audio = MutagenFile(audio_path, easy=True)
        if audio is None:
            return meta
        if audio.info and getattr(audio.info, "length", None):
            meta["duration"] = int(round(audio.info.length))
        for key in ("title", "artist", "album"):
            val = audio.get(key)
            if val:
                meta[key] = val[0] if isinstance(val, list) else str(val)
    except Exception as exc:
        print(f"  [warn] Failed to read tags for {audio_path.name}: {exc}")
    return meta


def fetch_lrclib_lyrics(audio_path: Path) -> str | None:
    meta = read_audio_metadata(audio_path)
    if not meta["title"] or not meta["artist"]:
        print(f"  [skip] Missing title/artist tags for LRCLIB lookup: {audio_path.name}")
        return None

    params: dict[str, object] = {
        "track_name": meta["title"],
        "artist_name": meta["artist"],
    }
    if meta["album"]:
        params["album_name"] = meta["album"]
    if meta["duration"]:
        params["duration"] = meta["duration"]

    print(f"  [lrclib] Querying: {meta['artist']} - {meta['title']}...")
    try:
        resp = requests.get(
            "https://lrclib.net/api/get",
            params=params,
            headers={"User-Agent": "CybeatLyricsAligner/1.0"},
            timeout=15,
        )
        if resp.status_code != 200:
            print(f"  [lrclib] Not found (HTTP {resp.status_code})")
            return None
        data = resp.json()
        if data.get("instrumental"):
            print("  [lrclib] Track marked as instrumental.")
            return None
        return data.get("syncedLyrics") or data.get("plainLyrics")
    except Exception as exc:
        print(f"  [lrclib] Request failed: {exc}")
        return None


def separate_vocals_demucs(audio_path: Path, work_dir: Path, model_name: str, device: str) -> Path:
    """Run Demucs --two-stems=vocals and return path to vocals.wav."""
    out_dir = work_dir / "demucs_out"
    cmd = [
        sys.executable,
        "-m",
        "demucs",
        "--two-stems=vocals",
        "-n",
        model_name,
        "-d",
        device,
        "-o",
        str(out_dir),
        str(audio_path),
    ]
    print(f"  [demucs] Separating vocals ({model_name}, device={device})...")
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Demucs failed (exit {proc.returncode}):\n{proc.stdout}")

    vocals_path = out_dir / model_name / audio_path.stem / "vocals.wav"
    if not vocals_path.is_file():
        matches = list(out_dir.rglob("vocals.wav"))
        if not matches:
            raise FileNotFoundError(f"Demucs finished but vocals.wav not found in {out_dir}")
        vocals_path = matches[0]
    return vocals_path


def load_audio_16k_mono(audio_path: Path):
    """Decode any audio file into a 16kHz mono float32 numpy array via ffmpeg."""
    import numpy as np

    cmd = [
        "ffmpeg",
        "-nostdin",
        "-threads",
        "0",
        "-i",
        str(audio_path),
        "-f",
        "f32le",
        "-ac",
        "1",
        "-acodec",
        "pcm_f32le",
        "-ar",
        str(SAMPLE_RATE),
        "-",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg decode failed: {proc.stderr.decode('utf-8', errors='ignore')}")
    return np.frombuffer(proc.stdout, dtype=np.float32).copy()


def normalize_for_match(text: str) -> str:
    """Strip whitespace and common punctuation for character-count mapping."""
    return re.sub(r"[\s\.,!?;:'\"()\[\]{}「」『』、。！？…♪♫\-~]+", "", text).lower()


def fallback_words_for_line(line: LyricLine, line_start: float, line_end: float) -> list[WordTiming]:
    """Create evenly distributed word timings when aligner returns empty for a line."""
    tokens = line.text.split()
    if not tokens:
        return []

    span = max(0.4, line_end - line_start)
    weights = [max(1, len(tok)) for tok in tokens]
    total_weight = sum(weights)
    cursor = line_start
    result: list[WordTiming] = []

    for idx, (tok, w) in enumerate(zip(tokens, weights)):
        dur = span * (w / total_weight)
        prefix = " " if idx > 0 else ""
        result.append(WordTiming(text=f"{prefix}{tok}", start=cursor, end=cursor + dur))
        cursor += dur

    return result


def smooth_line_words(words: list[WordTiming], line_start: float, line_end: float) -> list[WordTiming]:
    """
    Fix collapsed timestamps (multiple consecutive words stuck at the exact same
    timestamp due to heavy reverb / low vocal clarity) by interpolating them
    proportionally by character length within the available time window.
    """
    if not words:
        return words

    # Ensure non-decreasing timestamps and valid bounds
    min_bound = max(0.0, line_start - WINDOW_PAD_SEC)
    max_bound = max(line_end, line_start + 0.5)

    for w in words:
        w.start = min(max(w.start, min_bound), max_bound)
        w.end = min(max(w.end, w.start), max_bound)

    n = len(words)
    i = 0
    while i < n:
        # Find a run of words whose start timestamps are practically identical (< 20ms apart)
        j = i + 1
        while j < n and abs(words[j].start - words[i].start) < 0.02:
            j += 1

        run_len = j - i
        if run_len > 1:
            run_start = words[i].start
            if j < n and words[j].start > run_start + 0.05:
                run_end = words[j].start
            else:
                # Cap end so trailing collapsed words finish naturally inside the line window
                natural_dur = min(max_bound - run_start, max(0.4, run_len * 0.35))
                run_end = run_start + max(0.2, natural_dur)

            weights = [max(1, len(words[k].text.strip())) for k in range(i, j)]
            total_weight = sum(weights)
            cursor = run_start
            span = max(0.15, run_end - run_start)

            for k, weight in zip(range(i, j), weights):
                dur = span * (weight / total_weight)
                words[k].start = cursor
                words[k].end = cursor + dur
                cursor += dur

        i = j

    # Final pass: enforce monotonic end times
    for k in range(n):
        if k + 1 < n:
            words[k].end = max(words[k].start + 0.05, min(words[k].end, words[k + 1].start))
        else:
            words[k].end = max(words[k].start + 0.12, words[k].end)

    return words


def align_line_windowed(
    samples,
    lines: list[LyricLine],
    whisper_model,
    language: str | None,
) -> list[LyricLine]:
    """
    Align each lyric line inside its own [start - pad, end + pad] audio slice.
    Prevents timestamp collapse and cross-verse drift on reverb-heavy tracks.
    """
    total_duration = len(samples) / SAMPLE_RATE
    total_lines = len(lines)

    for idx, line in enumerate(lines):
        assert line.start is not None
        next_start = lines[idx + 1].start if idx + 1 < total_lines else None
        if next_start is not None:
            line_end = max(line.start + 0.5, next_start)
        else:
            line_end = min(total_duration, line.start + 8.0)

        win_start = max(0.0, line.start - WINDOW_PAD_SEC)
        win_end = min(total_duration, line_end + WINDOW_PAD_SEC)

        s_idx = int(win_start * SAMPLE_RATE)
        e_idx = int(win_end * SAMPLE_RATE)
        clip = samples[s_idx:e_idx]

        aligned_words: list[WordTiming] = []
        if len(clip) >= int(0.2 * SAMPLE_RATE):
            try:
                res = whisper_model.align(clip, line.text, language=language, verbose=False)
                for w in res.all_words():
                    aligned_words.append(
                        WordTiming(
                            text=w.word,
                            start=win_start + float(w.start),
                            end=win_start + float(w.end),
                        )
                    )
            except Exception as exc:
                print(f"  [warn] Line {idx + 1} align failed ({exc}), using fallback spacing.")

        if not aligned_words:
            aligned_words = fallback_words_for_line(line, line.start, line_end)
        else:
            aligned_words = smooth_line_words(aligned_words, line.start, line_end)

        line.words = aligned_words
        if aligned_words:
            line.start = aligned_words[0].start
            line.end = aligned_words[-1].end

    return lines


def map_words_to_lines(lines: list[LyricLine], aligned_words: list[WordTiming]) -> list[LyricLine]:
    """
    Map flat aligned words back onto the original lyric lines (used in full-song
    mode when input lyrics have no line timestamps).
    """
    word_idx = 0
    total_words = len(aligned_words)

    for line in lines:
        target_len = len(normalize_for_match(line.text))
        if target_len == 0:
            continue

        collected: list[WordTiming] = []
        acc_len = 0

        while word_idx < total_words:
            w = aligned_words[word_idx]
            w_norm = normalize_for_match(w.text)
            collected.append(w)
            word_idx += 1
            acc_len += len(w_norm)
            if acc_len >= target_len:
                break

        if collected:
            start_est = collected[0].start
            end_est = max(collected[-1].end, start_est + 0.5)
            line.words = smooth_line_words(collected, start_est, end_est)
            if line.start is None:
                line.start = line.words[0].start
            line.end = line.words[-1].end

    if word_idx < total_words and lines:
        lines[-1].words.extend(aligned_words[word_idx:])
        lines[-1].end = lines[-1].words[-1].end

    return lines


def format_enhanced_lrc(headers: list[str], lines: list[LyricLine]) -> str:
    """Serialize aligned lines into Enhanced LRC format."""
    output: list[str] = []
    if headers:
        output.extend(headers)

    for line in lines:
        if not line.words:
            if line.start is not None:
                output.append(f"[{format_lrc_time(line.start)}]{line.text}")
            continue

        line_start = line.words[0].start
        parts: list[str] = []
        for idx, w in enumerate(line.words):
            token = w.text.strip()
            if not token:
                continue
            prefix = " " if idx > 0 and w.text.startswith(" ") else ""
            parts.append(f"{prefix}<{format_lrc_time(w.start)}>{token}")

        if parts:
            output.append(f"[{format_lrc_time(line_start)}]{''.join(parts)}")

    return "\n".join(output) + "\n"


def format_json_payload(audio_path: Path, lines: list[LyricLine]) -> dict[str, object]:
    return {
        "file": audio_path.name,
        "sync_type": "word",
        "lines": [
            {
                "start": round(line.words[0].start, 3) if line.words else line.start,
                "end": round(line.words[-1].end, 3) if line.words else line.end,
                "text": line.text,
                "words": [
                    {
                        "text": w.text.strip(),
                        "start": round(w.start, 3),
                        "end": round(w.end, 3),
                    }
                    for w in line.words
                    if w.text.strip()
                ],
            }
            for line in lines
            if line.words or line.text
        ],
    }


def collect_audio_files(target: Path) -> Iterable[Path]:
    if target.is_file():
        if target.suffix.lower() in AUDIO_EXTENSIONS:
            yield target
        return

    for path in sorted(target.rglob("*")):
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS:
            yield path


def detect_device(requested: str) -> str:
    if requested != "auto":
        return requested
    try:
        import torch

        return "cuda" if torch.cuda.is_available() else "cpu"
    except ImportError:
        return "cpu"


def process_track(
    audio_path: Path,
    whisper_model,
    *,
    explicit_lrc: Path | None,
    use_demucs: bool,
    demucs_model: str,
    device: str,
    language: str | None,
    fetch_lrclib: bool,
    overwrite: bool,
    export_json: bool,
    keep_stems: bool,
    force_full_song: bool,
) -> bool:
    print(f"\n==> Processing: {audio_path}")

    if not explicit_lrc and is_instrumental_path(audio_path):
        print("  [skip] Instrumental track detected.")
        return False

    lrc_path = explicit_lrc or find_local_lrc(audio_path)
    raw_lyrics: str | None = None

    if lrc_path and lrc_path.is_file():
        print(f"  [lrc] Using local file: {lrc_path}")
        raw_lyrics = lrc_path.read_text(encoding="utf-8-sig")
    elif fetch_lrclib:
        raw_lyrics = fetch_lrclib_lyrics(audio_path)

    if not raw_lyrics:
        print("  [skip] No lyrics found locally or via LRCLIB.")
        return False

    headers, lines = parse_lrc(raw_lyrics)
    if not lines:
        print("  [skip] Lyrics file has no alignable lines.")
        return False

    base_dir = lrc_path.parent if lrc_path else audio_path.parent
    out_lrc = base_dir / f"{audio_path.stem}.word.lrc"
    if out_lrc.exists() and not overwrite:
        print(f"  [skip] Output already exists: {out_lrc} (use --overwrite to replace)")
        return False

    work_dir = Path(tempfile.mkdtemp(prefix="cybeat_align_"))
    try:
        align_audio_path = audio_path
        if use_demucs:
            align_audio_path = separate_vocals_demucs(audio_path, work_dir, demucs_model, device)

        has_line_timestamps = all(line.start is not None for line in lines)

        if has_line_timestamps and not force_full_song:
            print(f"  [align] Running line-windowed alignment ({len(lines)} lines, lang={language or 'auto'})...")
            samples = load_audio_16k_mono(align_audio_path)
            mapped_lines = align_line_windowed(samples, lines, whisper_model, language)
        else:
            full_text = "\n".join(line.text for line in lines)
            print(f"  [align] Running full-song alignment ({len(lines)} lines, lang={language or 'auto'})...")
            result = whisper_model.align(
                str(align_audio_path),
                full_text,
                language=language,
            )
            aligned_words = [
                WordTiming(text=w.word, start=float(w.start), end=float(w.end))
                for w in result.all_words()
            ]
            if not aligned_words:
                print("  [warn] Alignment returned no words.")
                return False
            mapped_lines = map_words_to_lines(lines, aligned_words)

        enhanced_lrc = format_enhanced_lrc(headers, mapped_lines)
        out_lrc.write_text(enhanced_lrc, encoding="utf-8")
        print(f"  [done] Saved Enhanced LRC: {out_lrc}")

        if export_json:
            out_json = out_lrc.with_suffix(".json")
            payload = format_json_payload(audio_path, mapped_lines)
            out_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"  [done] Saved JSON: {out_json}")

        if keep_stems and use_demucs:
            stems_dest = base_dir / f"{audio_path.stem}_vocals.wav"
            shutil.copy2(align_audio_path, stems_dest)
            print(f"  [done] Kept vocals stem: {stems_dest}")

        return True
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate word-level synced lyrics (Enhanced LRC) using Demucs + stable-ts."
    )
    parser.add_argument("target", type=Path, help="Path to an audio file or album/category directory.")
    parser.add_argument("--lrc", type=Path, default=None, help="Explicit .lrc or plain lyrics file (single-track mode).")
    parser.add_argument("--lang", type=str, default=None, help="ISO language code (e.g. ja, id, en, ko). Recommended for best accuracy.")
    parser.add_argument("--model", type=str, default="small", help="Whisper model size: tiny, base, small, medium, large-v3 (default: small).")
    parser.add_argument("--demucs-model", type=str, default="htdemucs", help="Demucs model name (default: htdemucs).")
    parser.add_argument("--device", type=str, default="auto", choices=["auto", "cpu", "cuda"], help="Compute device (default: auto).")
    parser.add_argument("--no-demucs", action="store_true", help="Skip Demucs vocal separation (faster on CPU, lower accuracy on loud tracks).")
    parser.add_argument("--no-lrclib", action="store_true", help="Do not query LRCLIB when local .lrc is missing.")
    parser.add_argument("--full-song", action="store_true", help="Force full-song alignment even when line timestamps exist.")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing .lrc / .word.lrc output.")
    parser.add_argument("--json", action="store_true", help="Also export structured JSON alongside Enhanced LRC.")
    parser.add_argument("--keep-stems", action="store_true", help="Copy extracted vocals.wav next to output.")
    args = parser.parse_args()

    if not args.target.exists():
        print(f"Error: target not found: {args.target}", file=sys.stderr)
        return 1

    audio_files = list(collect_audio_files(args.target))
    if not audio_files:
        print(f"No audio files found in: {args.target}")
        return 1

    if args.lrc and len(audio_files) > 1:
        print("Error: --lrc can only be used when target is a single audio file.", file=sys.stderr)
        return 1

    try:
        import stable_whisper
    except ImportError:
        print(
            "Missing dependency: stable-ts (stable_whisper).\n"
            "Install dependencies first:\n"
            "  pip install -r requirements-lyrics.txt",
            file=sys.stderr,
        )
        return 1

    device = detect_device(args.device)
    print(f"Loading Whisper model '{args.model}' on device '{device}'...")
    whisper_model = stable_whisper.load_model(args.model, device=device)

    success = 0
    for audio_path in audio_files:
        try:
            if process_track(
                audio_path,
                whisper_model,
                explicit_lrc=args.lrc,
                use_demucs=not args.no_demucs,
                demucs_model=args.demucs_model,
                device=device,
                language=args.lang,
                fetch_lrclib=not args.no_lrclib,
                overwrite=args.overwrite,
                export_json=args.json,
                keep_stems=args.keep_stems,
                force_full_song=args.full_song,
            ):
                success += 1
        except Exception as exc:
            print(f"  [error] Failed on {audio_path.name}: {exc}")

    print(f"\nFinished: {success}/{len(audio_files)} track(s) aligned.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
