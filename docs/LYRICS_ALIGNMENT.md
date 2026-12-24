# Word-Level Lyrics Alignment (`align_lyrics.py`)

Automated pipeline for generating **word-level synced lyrics** (Enhanced LRC and JSON) for the Cybeat Music `UPLOAD` library using **Demucs** vocal separation and **stable-ts** (Whisper) forced alignment.

---

## How It Works

1. **Lyrics Discovery**
   - Searches for a matching local `.lrc` file in the same folder as the audio file or in the parent folder (supporting the `Album/song.lrc` + `Album/flac/song.opus` layout).
   - If no local `.lrc` is found, reads audio metadata (`title`, `artist`, `album`, `duration`) via `mutagen` and queries [LRCLIB](https://lrclib.net/) automatically (unless `--no-lrclib` is set).
   - Automatically skips instrumental tracks (anything under `5-instrumental/` or filenames containing `Instrumental`, `Off Vocal`, `Karaoke`, `Minus One`, or `Inst.`).
2. **Vocal Separation (Demucs)**
   - Runs `demucs --two-stems=vocals` (`htdemucs` by default) to isolate `vocals.wav` from instruments, significantly improving alignment accuracy on loud or dense mixes.
   - Temporary stem files are cleaned up automatically after each track unless `--keep-stems` is passed.
3. **Word-Level Forced Alignment (`stable-ts`)**
   - Aligns the lyric text against the isolated vocal track using Whisper forced alignment and maps word timings back onto the original line breaks.
4. **Export**
   - Saves an **Enhanced LRC** file (`<track_stem>.word.lrc`) next to the source `.lrc` (or next to the audio file if fetched from LRCLIB), preserving existing `.lrc` files unless `--overwrite` is passed.
   - Optionally exports structured word-timing JSON (`--json`).

---

## Prerequisites

- **Python 3.10+**
- **FFmpeg** available in your system `PATH`
- *(Optional)* **NVIDIA GPU with CUDA** for faster processing (CPU is supported automatically as fallback)

---

## Installation

It is recommended to install the alignment dependencies in a dedicated virtual environment so they stay isolated from other upload scripts.

### Windows (PowerShell)

```powershell
cd "c:\Users\Nasrul Wahabi\Downloads\Music\UPLOAD"
python -m venv .venv-lyrics
.\.venv-lyrics\Scripts\Activate.ps1
```

**CPU-only setup:**
```powershell
pip install -r requirements-lyrics.txt
```

**NVIDIA GPU (CUDA) setup** — install PyTorch with CUDA *before* installing the requirements file:
```powershell
pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu124
pip install -r requirements-lyrics.txt
```

---

## Usage

Make sure `.venv-lyrics` is activated first (`.\.venv-lyrics\Scripts\Activate.ps1`), **or** invoke the virtual environment's Python directly without activating (recommended if PowerShell script execution is restricted):

```powershell
.\.venv-lyrics\Scripts\python.exe align_lyrics.py "path\to\song.opus" --lang en --json
```

### 1. Align a Single Track
```powershell
python align_lyrics.py "2-Anisong\Akai wana who loves it  ADAMAS\flac\1. Akai Wana (Who Loves It).opus" --lang ja
```

### 2. Align an Entire Album or Category Folder
```powershell
python align_lyrics.py "2-Anisong\Akai wana who loves it  ADAMAS" --lang ja
```

### 3. Export Both Enhanced LRC and JSON
```powershell
python align_lyrics.py "2-Anisong\Akai wana who loves it  ADAMAS\flac\1. Akai Wana (Who Loves It).opus" --lang ja --json
```

### 4. Fast Test Run on CPU (Skip Demucs + Smaller Model)
```powershell
python align_lyrics.py "path\to\song.opus" --lang en --no-demucs --model base
```

### 5. Use an Explicit Lyrics File (Single Track Only)
```powershell
python align_lyrics.py "path\to\song.flac" --lrc "path\to\lyrics.txt" --lang id
```

---

## CLI Options Reference

| Argument / Flag | Default | Description |
|---|---|---|
| `target` | *(required)* | Path to a single audio file or a directory to scan recursively (`.mp3`, `.flac`, `.opus`, `.ogg`, `.m4a`, `.wav`, `.aac`). |
| `--lrc PATH` | `None` | Explicit `.lrc` or plain-text lyrics file (single-track mode only). |
| `--lang CODE` | `None` (auto) | ISO 639-1 language code (`en`, `id`, `ja`, `ko`, etc.). Explicitly setting this is strongly recommended for higher accuracy. |
| `--model SIZE` | `small` | Whisper model size: `tiny`, `base`, `small`, `medium`, `large-v3`. Larger models are more accurate but slower. |
| `--demucs-model NAME` | `htdemucs` | Demucs separation model name. |
| `--device MODE` | `auto` | Compute device: `auto`, `cpu`, or `cuda`. |
| `--no-demucs` | `False` | Skip Demucs vocal separation. Faster on CPU, but less accurate on loud/dense tracks. |
| `--no-lrclib` | `False` | Disable automatic LRCLIB fallback when no local `.lrc` file is found. |
| `--overwrite` | `False` | Overwrite existing `.lrc` / `.word.lrc` output instead of skipping. |
| `--json` | `False` | Export a structured `.json` file alongside the Enhanced LRC output. |
| `--keep-stems` | `False` | Save the extracted `<track_stem>_vocals.wav` file next to the output. |

---

## Output Formats

### Enhanced LRC (`.word.lrc`)
Standard LRC line timestamps paired with inline `<mm:ss.xx>` word timestamps:
```lrc
[00:07.14]<00:07.14>それでも<00:08.05>アナタに<00:09.18>惹かれて<00:10.12>しまった
[00:11.40]<00:11.40>物語の<00:12.32>歯車は<00:13.20>止められない
```

### JSON (`--json`)
```json
{
  "file": "1. Akai Wana (Who Loves It).opus",
  "sync_type": "word",
  "lines": [
    {
      "start": 7.14,
      "end": 10.95,
      "text": "それでもアナタに惹かれてしまった",
      "words": [
        { "text": "それでも", "start": 7.14, "end": 8.05 },
        { "text": "アナタに", "start": 8.05, "end": 9.18 }
      ]
    }
  ]
}
```

---

## Tips for Best Accuracy

- **Always pass `--lang`**: Auto-detection can occasionally misclassify short intros or mixed-language songs (e.g., Japanese songs with English hooks).
- **Use native scripts for Japanese/Korean**: Whisper aligns kanji/kana and hangul much more accurately than romaji/romanized lyrics.
- **Keep lyrics verbatim**: Forced alignment expects the lyrics text to match the sung order. Avoid shorthand like `[Chorus x2]`; write out repeated sections in full.
- **Audio format**: Both lossy (`.mp3`, `.opus`, `.m4a`) and lossless (`.flac`, `.wav`) work equally well for alignment since Whisper resamples vocals to 16 kHz mono internally.
- **Performance expectations**:
  - **GPU (CUDA)**: ~10–25 seconds per 4-minute track (Demucs + `small`/`medium` alignment).
  - **CPU**: ~1–3 minutes per 4-minute track. For large batches, process one album folder at a time or use `--model small`.

---

## Troubleshooting

- **`Missing dependency: stable-ts (stable_whisper)`**: This usually means `python` is invoking the global Python installation instead of `.venv-lyrics`. Either activate the environment first (`.\.venv-lyrics\Scripts\Activate.ps1`) or run directly with `.\.venv-lyrics\Scripts\python.exe align_lyrics.py ...`. Also ensure `pip install -r requirements-lyrics.txt` has completed inside the venv.
- **`ModuleNotFoundError: No module named 'PIL'` (or `send2trash`) when running other scripts (e.g., `rename_folder.py`)**: `.venv-lyrics` is isolated to alignment dependencies only and does not include `Pillow` or `send2trash`. Either run `deactivate` and use your system Python (or switch the VS Code Python interpreter back to system Python), or install the packages inside the venv with `.\.venv-lyrics\Scripts\python.exe -m pip install pillow send2trash`.
- **`Demucs failed` or FFmpeg errors**: Verify `ffmpeg -version` works in the same terminal session.
- **First run is slow**: On the first run, Demucs (`htdemucs`) and Whisper (`small`) automatically download their model weights and cache them locally for subsequent runs.
- **Slight global timing offset**: If every word in a track is consistently early or late by a fixed amount, store a per-track `offset_ms` value in the database rather than re-running alignment.
