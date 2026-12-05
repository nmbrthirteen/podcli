"""Check rendered clips against what is actually said in them.

usage: check_caption_sync.py <clip.mp4 | folder> [...]

Transcribes each clip's own audio, up to where the outro starts, and compares it
with the clip's caption file: how far each caption cue sits from the moment its
first word is spoken, and whether the clip stops in the middle of a sentence.
Writes e2e-artifacts/caption-sync/report.md and exits 1 when any clip fails.
"""
import json
import os
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from services import transcription_whispercpp as wcpp  # noqa: E402
from services.transcript_align import align_to_reference  # noqa: E402
from services.transcript_parser import parse_srt  # noqa: E402
from services.transcription import _whispercpp_cli, _whispercpp_model  # noqa: E402

ARTIFACT_DIR = ROOT / "e2e-artifacts" / "caption-sync"
MAX_CUE_OFFSET = 0.6
SENTENCE_END = (".", "?", "!")


def speech_seconds(clip: Path) -> float | None:
    recipe = clip.with_name(clip.stem + ".recipe.json")
    if not recipe.exists():
        return None
    ranges = json.loads(recipe.read_text()).get("play_ranges") or []
    return sum(r["end"] - r["start"] for r in ranges) or None


def heard_words(clip: Path, seconds: float | None) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        wav = os.path.join(tmp, "speech.wav")
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(clip), "-ar", "16000", "-ac", "1"]
        if seconds:
            cmd += ["-t", f"{seconds:.3f}"]
        subprocess.run(cmd + [wav], check=True)
        result = wcpp.transcribe_file(
            wav, model_path=_whispercpp_model("small"), whisper_cli=_whispercpp_cli() or "whisper-cli",
            wav_path=wav,
        )
    return result["words"]


def check(clip: Path) -> dict:
    srt = clip.with_suffix(".srt")
    seconds = speech_seconds(clip)
    heard = heard_words(clip, seconds)
    report = {"clip": clip.name, "speech_seconds": seconds, "failures": []}

    cues = parse_srt(srt.read_text(encoding="utf-8"))
    aligned = align_to_reference(cues, heard) if heard else None
    if aligned is None:
        report["failures"].append("captions do not match the audio at all")
        offsets = []
    else:
        offsets, cursor = [], 0
        for seg in cues["segments"]:
            count = len(seg["text"].split())
            offsets.append(round(seg["start"] - aligned["words"][cursor]["start"], 2))
            cursor += count
        worst = max(offsets, key=abs)
        report["cue_offsets"] = offsets
        report["median_offset"] = round(statistics.median(abs(o) for o in offsets), 2)
        report["worst_offset"] = worst
        if abs(worst) > MAX_CUE_OFFSET:
            report["failures"].append(f"a caption is {worst:+.2f}s from its speech (limit {MAX_CUE_OFFSET}s)")

    last = heard[-1]["word"] if heard else ""
    report["last_heard"] = " ".join(w["word"] for w in heard[-8:])
    if not last.endswith(SENTENCE_END):
        report["failures"].append(f'speech stops mid-sentence at "{last}"')
    report["passed"] = not report["failures"]
    return report


def clips_in(paths: list[str]) -> list[Path]:
    found = []
    for p in map(Path, paths):
        if p.is_dir():
            found += sorted(c for c in p.glob("*.mp4") if c.with_suffix(".srt").exists())
        else:
            found.append(p)
    return found


def main() -> int:
    clips = clips_in(sys.argv[1:])
    if not clips:
        print(__doc__)
        return 2
    reports = []
    for clip in clips:
        r = check(clip)
        reports.append(r)
        print(f"{'PASS' if r['passed'] else 'FAIL'}  {clip.name}  {'; '.join(r['failures'])}")

    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    (ARTIFACT_DIR / "report.json").write_text(json.dumps(reports, indent=2))
    lines = ["# Caption sync", "", "| Clip | Result | Median offset | Worst offset | Last words heard |", "|---|---|---|---|---|"]
    for r in reports:
        lines.append(
            f"| {r['clip']} | {'pass' if r['passed'] else 'FAIL: ' + '; '.join(r['failures'])} "
            f"| {r.get('median_offset', '-')}s | {r.get('worst_offset', '-')}s | {r['last_heard']} |"
        )
    (ARTIFACT_DIR / "report.md").write_text("\n".join(lines) + "\n")
    print(f"Report: {ARTIFACT_DIR / 'report.md'}")
    return 0 if all(r["passed"] for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
