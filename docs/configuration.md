# Configuration

## Environment variables

Copy `.env.example` to `.env`, or export these in your shell. `setup.sh` copies the file for you.

| Variable | Default | What it does |
| -------- | ------- | ------------ |
| `PODCLI_HOME` | managed folder (installed) or `./.podcli` (source) | Config home: knowledge, presets, assets, history, settings |
| `PODCLI_DATA` | managed folder (installed) or `./data` (source) | Runtime data: cache, working files, logs |
| `PODCLI_OUTPUT` | `./podcli-clips` (installed) or `$PODCLI_DATA/output` (source) | Where rendered clips are written |
| `PODCLI_QUALITY` | `high` | Render quality profile |
| `PODCLI_NVENC_CQ` | `23` | NVENC constant-quality target on NVIDIA GPUs, from 1 to 51. Lower values give higher quality; `0` lets the encoder choose. The CPU path uses a libx264 CRF from `PODCLI_QUALITY` (18 on `high`), on a separate scale. An NVENC encode that exits with an error reruns on libx264; one that times out does not |
| `PODCLI_WHISPER_DEVICE` | auto | `cpu` or `cuda` for the whisper-py engine. Auto picks `cuda` when a CUDA build of torch sees an NVIDIA GPU, and falls back to `cpu` if the GPU load or run fails. It does not affect whisper.cpp, which uses Metal in macOS builds and the CPU in Windows and Linux builds |
| `PODCLI_NO_UPDATE` | unset | Set to `1` to skip the update check. Same as `podcli config set update.auto off` |
| `PODCLI_LOG_LEVEL` | `info` | Logging verbosity |
| `PODCLI_CLOUD_SYNC` | unset (off) | Set to `1` to upload each rendered clip video and transcript slice to your podcli Pro workspace. Applies only when signed in |
| `PODCLI_PORT` | `3847` | Web studio port. `PORT` also works. Set it in the MCP client's env too, or the MCP tools render without live studio progress |
| `HF_TOKEN` | unset | Hugging Face token, required for speaker diarization |
| `PODCLI_ENV_FILE` | `./.env` | Path to an alternate `.env` |
| `PODCLI_BACKEND` | resolved | Override the Python backend directory |
| `PODCLI_PYTHON` | resolved | Override the Python interpreter. The launcher exports the resolved path as `PYTHON_PATH` for internal use |
| `PODCLI_TRANSITION_AUTOFIX_PASSES` | auto | Transition QA/autofix passes. Runs only on reframes that can produce hard cuts. Set a number to force it, `0` disables; the renderer caps it at 2 |
| `PODCLI_FACE_WORKERS` | auto | Threads used for face detection during reframing. Auto sizes by core count (max 12) and by clip length, so short clips stay serial rather than paying to build detectors they cannot amortize. Set `1` to force serial, the first thing to try when bisecting a framing regression, since it changes speed only, never the result |
| `PODCLI_CROP_DUMP` | unset | Directory to write each clip's computed camera path to as `<clip>.crop.json`. Diagnostics only; use it to diff framing decisions before and after a change |
| `FFMPEG_PATH` / `FFPROBE_PATH` | `ffmpeg` / `ffprobe` | Override the FFmpeg binaries |

Installed builds provision their own Python, Node, FFmpeg, and whisper.cpp, so the
override variables are only needed when running from source or debugging.

The Whisper model is chosen per run with `--model` (or `podcli setup --model`), not
through an environment variable.

## Config profiles

A portable bundle zips your config home. Cache and rendered clips are excluded.

```bash
podcli config export ~/backups/myshow.zip
podcli config import ~/backups/myshow.zip --home ~/.podcli-myshow --activate
podcli config status
```

To point at a config root without importing:

```bash
podcli config use ~/.podcli-myshow    # writes .podcli-home in the project
```

Settings live in the config home (`PODCLI_HOME`, tracked by the `.podcli-home`
marker). Heavy runtime files live under `PODCLI_DATA`. The marker file records
which config home is active; it does not replace either root.

MCP equivalent: `manage_config`.

## Upgrading from older layouts

Older releases kept the transcription cache under `project/.podcli/cache/` (now
`data/cache/`) and presets under `project/presets/` (now `.podcli/presets/`).
Migration runs automatically when legacy files are still present, across the CLI,
web UI, and MCP server. To preview or run it by hand:

```bash
podcli config migrate --dry-run   # preview only
podcli config migrate             # apply
```

## Transcript format

podcli auto-transcribes with Whisper, and it accepts an existing transcript with
`--transcript`: `.txt`, `.srt`, `.vtt`, and `.json` are detected by content. The
same formats drag-drop into the studio. When the video was transcribed before,
`--transcript` reuses the cached face map so speaker framing survives the swap.

```
Speaker Name (00:00)
What they said goes here as plain text.

Another Speaker (00:45)
Their response text here.
```

The time offset field (default `-1s`) shifts every timestamp to sync with the audio.

## Knowledge base

`.md` files in `$PODCLI_HOME/knowledge/` teach the AI your show. The clip suggestion
engine reads them for voice rules and title formulas, and checks the episode database
so it does not resuggest a moment you already published.

`podcli knowledge init` creates the 14 starter templates covering brand identity,
voice and tone, the episode database, shorts criteria, title formulas, description
templates, thumbnail guides, topics, workflow, quick reference, and cross-episode
learnings. Fill them in with your show's details.

Edit them in the studio under Knowledge, or through the `knowledge_base` MCP tool.
