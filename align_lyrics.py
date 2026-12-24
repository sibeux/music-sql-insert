#!/usr/bin/env python3
"""
Word-level lyrics aligner for Cybeat Music UPLOAD folder.

Pipeline:
1. Find local .lrc (same folder or parent of flac/) or optionally fetch from LRCLIB.
2. Separate vocals from instruments using Demucs (--two-stems=vocals).
3. Run word-level forced alignment using stable-ts (Whisper align).
4. Export Enhanced LRC ([mm:ss.xx] <mm:ss.xx>word ...) and optionally JSON.

Usage examples:
    # Single track (auto-detects matching .lrc in parent folder or fetches LRCLIB)
    python align_lyrics.py "2-Anisong/Akai wana who loves it  ADAMAS/flac/1. Akai Wana (Who Loves It).opus" --lang ja

    # Entire album folder
    python align_lyrics.py "2-Anisong/Akai wana who loves it  ADAMAS" --lang ja

    # Fast test without Demucs vocal separation (less accurate on loud music)
    python align_lyrics.py "path/to/song.opus" --no-demucs --model base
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
INSTRUMENTAL_PATTERNS = re.compile(
    r"(\binstrumental\b|\boff\s*vocal\b|\bkaraoke\b|\bminus\s*one\b|\binst\.?\b)",
    re.IGNORECASE,
)
LRC_LINE_RE = re.compile(r"^\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]\s*(.*)$")
WORD_TAG_RE = re.compile(r"<\d{1,2}:\d{2}(?:\.\d{1,3})?>")
NON_LYRIC_LINE_RE = re.compile(r"^[\s.…♪♫\-~_]+$")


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
    Strips any existing inline <mm:ss.xx> tags so re-alignment starts clean.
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
            frac_sec = 0.0
            if frac:
                frac_sec = int(frac) / (10 ** len(frac))
            timestamp = int(mm) * 60 + int(ss) + frac_sec
            clean_text = WORD_TAG_RE.sub("", text).strip()
            if not clean_text or NON_LYRIC_LINE_RE.match(clean_text):
                continue
            lines.append(LyricLine(text=clean_text, start=timestamp))
        elif stripped.startswith("[") and stripped.endswith("]"):
            headers.append(stripped)
        else:
            clean_text = WORD_TAG_RE.sub("", stripped).strip()
            if clean_text and not NON_LYRIC_LINE_RE.match(clean_text):
                lines.append(LyricLine(text=clean_text, start=None))

    # Infer rough end time for synced lines from the next line's start time
    for idx, line in enumerate(lines):
        if line.start is not None and idx + 1 < len(lines) and lines[idx + 1].start is not None:
            line.end = lines[idx + 1].start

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


def normalize_for_match(text: str) -> str:
    """Strip whitespace and common punctuation for character-count mapping."""
    return re.sub(r"[\s\.,!?;:'\"()\[\]{}「」『』、。！？…♪♫\-~]+", "", text).lower()


def map_words_to_lines(lines: list[LyricLine], aligned_words: list[WordTiming]) -> list[LyricLine]:
    """
    Map flat aligned words back onto the original lyric lines so line breaks
    stay identical to the source LRC.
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
            line.words = collected
            # Prefer aligned first-word start if line didn't have a timestamp
            if line.start is None:
                line.start = collected[0].start
            line.end = collected[-1].end

    # Attach any trailing words to the last non-empty line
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
) -> bool:
    print(f"\n==> Processing: {audio_path}")

    if is_instrumental_path(audio_path):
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

    # Determine output path (next to original .lrc if found, else next to audio)
    base_dir = lrc_path.parent if lrc_path else audio_path.parent
    out_lrc = base_dir / (f"{audio_path.stem}.lrc" if overwrite else f"{audio_path.stem}.word.lrc")
    if out_lrc.exists() and not overwrite:
        print(f"  [skip] Output already exists: {out_lrc} (use --overwrite to replace)")
        return False

    work_dir = Path(tempfile.mkdtemp(prefix="cybeat_align_"))
    try:
        align_audio_path = audio_path
        if use_demucs:
            align_audio_path = separate_vocals_demucs(audio_path, work_dir, demucs_model, device)

        full_text = "\n".join(line.text for line in lines)
        print(f"  [align] Running stable-ts forced alignment ({len(lines)} lines, lang={language or 'auto'})...")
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
            ):
                success += 1
        except Exception as exc:
            print(f"  [error] Failed on {audio_path.name}: {exc}")

    print(f"\nFinished: {success}/{len(audio_files)} track(s) aligned.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
