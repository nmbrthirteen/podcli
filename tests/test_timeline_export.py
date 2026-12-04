import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND_ROOT = os.path.join(ROOT, "backend")
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

import cli as cli_mod  # noqa: E402
from services import clip_recipe  # noqa: E402
from services.clip_generator import plan_play_ranges  # noqa: E402
from services.integrations._shared.shorts_timeline import write_fcpxml, write_srt, write_xmeml  # noqa: E402
from services.integrations._shared.timeline_ir import (  # noqa: E402
    CaptionCue,
    MediaClip,
    Piece,
    Reframe,
    ShortSequence,
)
from services.timeline_export import _reframe, export_timelines  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed"
)


def _source(tmp_path, fps=30.0):
    return MediaClip(
        path=tmp_path / "My Episode 12.mp4",
        fps=fps,
        duration_frames=round(600 * fps),
        width=1920,
        height=1080,
        has_audio=True,
        audio_channels=2,
    )


def _sequence(tmp_path, fps=30.0, title="Big answer"):
    source = _source(tmp_path, fps)
    reframe = Reframe("fill", 120.0)
    return ShortSequence(
        title=title,
        width=1080,
        height=1920,
        fps=fps,
        pieces=[
            # 100.5s for 3s, then 110s for 2s: the second piece is a later cut.
            Piece(source, Fraction(201, 2), round(3 * fps), reframe),
            Piece(source, Fraction(110), round(2 * fps), reframe),
        ],
        captions=[
            CaptionCue(0, round(1.5 * fps), "Hello there"),
            CaptionCue(round(2.5 * fps), round(3.5 * fps), "Across the cut"),
            CaptionCue(round(4.5 * fps), round(9 * fps), "Runs past the end"),
        ],
    )


def test_fcpxml_rational_times_paths_format_and_captions(tmp_path):
    out = write_fcpxml([_sequence(tmp_path)], tmp_path / "out.fcpxml", project_name="Ep 12")
    text = out.read_text()
    assert text.startswith('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>')
    root = ET.fromstring(text.split("\n", 2)[2])
    assert root.tag == "fcpxml" and root.get("version") == "1.10"

    formats = {f.get("id"): f for f in root.iter("format")}
    seq = root.find("library/event/project/sequence")
    assert root.find("library/event").get("name") == "Ep 12"
    assert root.find("library/event/project").get("name") == "Big answer"
    seq_fmt = formats[seq.get("format")]
    assert (seq_fmt.get("width"), seq_fmt.get("height"), seq_fmt.get("frameDuration")) == ("1080", "1920", "1/30s")
    assert seq.get("duration") == "5s"
    assert seq.get("tcFormat") == "NDF"

    asset = root.find("resources/asset")
    src_fmt = formats[asset.get("format")]
    assert (src_fmt.get("width"), src_fmt.get("height")) == ("1920", "1080")
    assert asset.get("duration") == "600s"
    src = asset.find("media-rep").get("src")
    assert src.startswith("file:///") and src.endswith("/My%20Episode%2012.mp4")
    assert " " not in src

    clips = seq.findall("spine/asset-clip")
    assert [(c.get("offset"), c.get("start"), c.get("duration")) for c in clips] == [
        ("0s", "201/2s", "3s"),
        ("3s", "110s", "2s"),
    ]
    assert all(c.get("ref") == asset.get("id") for c in clips)
    assert clips[0].find("adjust-conform").get("type") == "fill"
    # 120px right on a 1920px-tall frame is 6.25% of the frame height.
    assert clips[0].find("adjust-transform").get("position") == "6.2500 0"

    first, second = clips[0].findall("caption"), clips[1].findall("caption")
    assert [c.find("text/text-style").text for c in first] == ["Hello there", "Across the cut"]
    # Anchored on the parent's source clock: 100.5s in, then 100.5 + 2.5.
    assert [(c.get("offset"), c.get("duration")) for c in first] == [("201/2s", "3/2s"), ("103s", "1s")]
    # Starts 1.5s into the second piece and is cut at the sequence end (5s).
    assert [(c.get("offset"), c.get("duration")) for c in second] == [("223/2s", "1/2s")]
    for c in first + second:
        assert c.get("lane") == "1"
        assert c.get("role") == "SRT?captionFormat=SRT.en"
        ref = c.find("text/text-style").get("ref")
        assert c.find(f"text-style-def[@id='{ref}']") is not None
    ids = [d.get("id") for d in root.iter("text-style-def")]
    assert len(ids) == len(set(ids)) == 3


def test_fcpxml_ntsc_rate_is_exact(tmp_path):
    seq = _sequence(tmp_path, fps=29.97)
    root = ET.parse(write_fcpxml([seq], tmp_path / "ntsc.fcpxml", project_name="Ep", language="ka")).getroot()
    fmt = {f.get("id"): f for f in root.iter("format")}[root.find(".//project/sequence").get("format")]
    assert fmt.get("frameDuration") == "1001/30000s"
    seq_el = root.find(".//project/sequence")
    assert seq_el.get("tcFormat") == "DF"
    assert seq_el.get("duration") == "1001/200s"  # 150 frames at 30000/1001
    assert {c.get("role") for c in root.iter("caption")} == {"SRT?captionFormat=SRT.ka"}


def test_resolve_variant_wraps_each_short_in_a_compound(tmp_path):
    a = _sequence(tmp_path, title="One")
    b = _sequence(tmp_path, title="Two")
    root = ET.parse(write_fcpxml([a, b], tmp_path / "r.fcpxml", project_name="Ep", compound=True)).getroot()
    media = root.findall("resources/media")
    assert [m.get("name") for m in media] == ["One", "Two"]
    assert all(m.find("sequence/spine/asset-clip") is not None for m in media)
    projects = root.findall("library/event/project")
    assert len(projects) == 1
    refs = projects[0].findall("sequence/spine/ref-clip")
    assert [(r.get("ref"), r.get("offset"), r.get("duration")) for r in refs] == [
        (media[0].get("id"), "0s", "5s"),
        (media[1].get("id"), "5s", "5s"),
    ]
    assert len(root.findall("resources/asset")) == 1


def test_resolve_ref_clip_never_outruns_its_compound(tmp_path):
    a = _sequence(tmp_path, fps=30.0, title="Thirty")
    b = _sequence(tmp_path, fps=25.0, title="Twenty-five")
    b.pieces[0].frames = 53  # 103 frames at 25fps is 123.6 frames at 30
    root = ET.parse(write_fcpxml([a, b], tmp_path / "r.fcpxml", project_name="Ep", compound=True)).getroot()
    compounds = {m.get("id"): Fraction(m.find("sequence").get("duration")[:-1]) for m in root.iter("media")}
    for ref in root.iter("ref-clip"):
        assert Fraction(ref.get("duration")[:-1]) <= compounds[ref.get("ref")]


def test_resolve_writes_one_timeline_per_format_and_rate(tmp_path, monkeypatch):
    from services import timeline_export as te

    seqs = [
        _sequence(tmp_path, fps=30.0, title="A"),
        _sequence(tmp_path, fps=25.0, title="B"),
        _sequence(tmp_path, fps=30.0, title="C"),
    ]
    def loaded(shorts):
        return lambda root: (shorts, [{"title": s.title, "clip_stem": s.title} for s in shorts], [])

    monkeypatch.setattr(te, "load_sequences", loaded(seqs))
    result = export_timelines(str(tmp_path), ["resolve"])
    out = tmp_path / "timelines"
    assert result["resolve_all"] == [
        str(out / f"{tmp_path.name} (Resolve, 1080x1920 30fps).fcpxml"),
        str(out / f"{tmp_path.name} (Resolve, 1080x1920 25fps).fcpxml"),
    ]
    assert result["timelines"] == {"resolve": result["resolve_all"][0]}
    names = [[m.get("name") for m in ET.parse(p).getroot().iter("media")] for p in result["resolve_all"]]
    assert names == [["A", "C"], ["B"]]

    monkeypatch.setattr(te, "load_sequences", loaded(seqs[:1]))
    result = export_timelines(str(tmp_path), ["resolve"])
    assert result["timelines"] == {"resolve": str(out / f"{tmp_path.name} (Resolve).fcpxml")}
    assert "resolve_all" not in result


def test_xmeml_frames_paths_reframe_and_audio(tmp_path):
    out = write_xmeml([_sequence(tmp_path), _sequence(tmp_path, title="Second")], tmp_path / "p.xml", project_name="Ep 12")
    text = out.read_text()
    assert "<!DOCTYPE xmeml>" in text
    root = ET.fromstring(text.split("\n", 2)[2])
    assert root.tag == "xmeml" and root.get("version") == "4"
    assert root.find("project/name").text == "Ep 12"
    seqs = root.findall("project/children/sequence")
    assert [s.find("name").text for s in seqs] == ["Big answer", "Second"]

    seq = seqs[0]
    assert seq.find("duration").text == "150"
    assert (seq.find("rate/timebase").text, seq.find("rate/ntsc").text) == ("30", "FALSE")
    chars = seq.find("media/video/format/samplecharacteristics")
    assert (chars.find("width").text, chars.find("height").text) == ("1080", "1920")

    items = seq.findall("media/video/track/clipitem")
    assert [(i.find("start").text, i.find("end").text, i.find("in").text, i.find("out").text) for i in items] == [
        ("0", "90", "3015", "3105"),
        ("90", "150", "3300", "3360"),
    ]
    path = items[0].find("file/pathurl").text
    assert path.startswith("file://localhost/") and path.endswith("/My%20Episode%2012.mp4")
    # The file is declared once in the document and referenced after that.
    assert len([f for f in root.iter("file") if f.find("pathurl") is not None]) == 1

    params = {p.find("parameterid").text: p for p in items[0].iter("parameter")}
    assert params["scale"].find("value").text == "177.78"
    assert params["center"].find("value/horiz").text == f"{120 / 1080:.6f}"

    tracks = seq.findall("media/audio/track")
    assert len(tracks) == 2
    assert [t.find("clipitem/sourcetrack/trackindex").text for t in tracks] == ["1", "2"]
    assert all(len(t.findall("clipitem")) == 2 for t in tracks)


def test_xmeml_ntsc_flag(tmp_path):
    root = ET.parse(write_xmeml([_sequence(tmp_path, fps=29.97)], tmp_path / "n.xml", project_name="Ep")).getroot()
    rate = root.find("project/children/sequence/rate")
    assert (rate.find("timebase").text, rate.find("ntsc").text) == ("30", "TRUE")


def test_srt_numbers_cues_and_clamps_to_the_sequence(tmp_path):
    seq = _sequence(tmp_path)
    seq.captions.append(CaptionCue(200, 260, "After the end"))
    text = write_srt(seq, tmp_path / "c.srt").read_text()
    assert text.split("\n\n")[0] == "1\n00:00:00,000 --> 00:00:01,500\nHello there"
    assert "3\n00:00:04,500 --> 00:00:05,000\nRuns past the end" in text
    assert "After the end" not in text


def test_reframe_centres_on_the_main_face_and_stays_in_frame(tmp_path):
    source = _source(tmp_path)
    faces = {"clusters": [{"center_x": 700, "count": 10}, {"center_x": 1300, "count": 90}]}
    reframe, kind = _reframe({"crop_strategy": "face"}, faces, source, 1080, 1920)
    scale = 1920 / 1080
    assert (reframe.mode, kind) == ("fill", "face")
    assert reframe.offset_x == pytest.approx((960 - 1300) * scale)

    edge = {"clusters": [{"center_x": 1910, "count": 5}]}
    reframe, _ = _reframe({}, edge, source, 1080, 1920)
    assert reframe.offset_x == pytest.approx(-(1920 * scale - 1080) / 2)

    assert _reframe({"crop_strategy": "center"}, faces, source, 1080, 1920) == (Reframe("fill", 0.0), "center")
    assert _reframe({"format": "horizontal"}, faces, source, 1920, 1080) == (Reframe("fit", 0.0), "fit")
    split = {**faces, "is_split_screen": True}
    assert _reframe({}, split, source, 1080, 1920)[1] == "center"


def _bookend_render(tmp_path, monkeypatch, *, rendered_frames, srt, overlaps=None, deleted=(), **settings):
    """A recipe whose 10s body was rendered with bookends, with every probe stubbed."""
    from services import timeline_export as te

    for name in ("ep.mp4", "intro.mp4", "outro.mp4", "c.mp4"):
        if name not in deleted:
            (tmp_path / name).write_bytes(b"x")
    (tmp_path / "c.srt").write_text(srt, encoding="utf-8")
    probes = {
        "ep.mp4": dict(width=1920, height=1080, fps=30.0, duration_frames=30000, has_audio=True, audio_channels=2),
        "intro.mp4": dict(width=1080, height=1920, fps=30.0, duration_frames=60, has_audio=True, audio_channels=2),
        "outro.mp4": dict(width=1080, height=1920, fps=30.0, duration_frames=90, has_audio=True, audio_channels=2),
        "c.mp4": dict(width=1080, height=1920, fps=30.0, duration_frames=rendered_frames, has_audio=True,
                      audio_channels=2),
    }
    monkeypatch.setattr(te, "probe_media", lambda p: probes[Path(p).name])
    recipe = {
        "video": str(tmp_path / "ep.mp4"),
        "start_second": 100,
        "end_second": 110,
        "play_ranges": [{"start": 100.0, "end": 110.0}],
        "settings": {"format": "vertical", "crop_strategy": "center",
                     **{k: str(tmp_path / v) if k.endswith("_path") else v for k, v in settings.items()}},
    }
    if overlaps is not None:
        recipe["bookend_overlaps"] = overlaps
    return te.build_sequence(recipe, tmp_path / "c.mp4", words=[], face_map=None)


def test_bookend_fade_overlaps_the_intro_and_outro_like_the_render(tmp_path, monkeypatch):
    # The render: 2s intro, 10s body, 3s outro, 0.5s crossfades, so 14s.
    # Its captions shift by the intro minus the fade: body 0s lands at 1.5s.
    seq, info = _bookend_render(
        tmp_path, monkeypatch, rendered_frames=420,
        srt="1\n00:00:01,500 --> 00:00:02,500\nfirst words\n",
        intro_path="intro.mp4", outro_path="outro.mp4", bookend_fade=0.5,
        overlaps={"intro": 0.5, "outro": 0.5},
    )
    intro, body, outro = seq.pieces
    assert intro.frames == 45
    assert seq.captions[0].start_frame == intro.frames
    assert (body.frames, outro.frames, outro.source_start) == (300, 75, Fraction(1, 2))
    assert seq.frames == 420
    assert "warning" not in info


def test_bookend_without_fade_keeps_whole_bookends(tmp_path, monkeypatch):
    seq, info = _bookend_render(
        tmp_path, monkeypatch, rendered_frames=360, srt="1\n00:00:02,000 --> 00:00:03,000\nfirst\n",
        intro_path="intro.mp4", bookend_fade=0.0,
    )
    assert [p.frames for p in seq.pieces] == [60, 300]
    assert seq.captions[0].start_frame == 60
    assert "warning" not in info


def test_bookends_use_the_overlap_the_render_recorded(tmp_path, monkeypatch):
    # Both crossfades failed and the render hard cut: 2s + 10s + 3s = 15s.
    seq, info = _bookend_render(
        tmp_path, monkeypatch, rendered_frames=450, srt="1\n00:00:02,000 --> 00:00:03,000\nfirst\n",
        intro_path="intro.mp4", outro_path="outro.mp4", bookend_fade=0.5,
        overlaps={"intro": 0.0, "outro": 0.0},
    )
    intro, body, outro = seq.pieces
    assert (intro.frames, body.frames, outro.frames, outro.source_start) == (60, 300, 90, Fraction(0))
    assert seq.captions[0].start_frame == intro.frames
    assert "warning" not in info


def test_a_bookend_deleted_after_the_render_fails_the_clip(tmp_path, monkeypatch):
    for overlaps in (None, {"intro": 0.5}):
        with pytest.raises(ValueError, match="the intro this clip was rendered with is missing"):
            _bookend_render(
                tmp_path, monkeypatch, rendered_frames=345, srt="", deleted=("intro.mp4",),
                intro_path="intro.mp4", bookend_fade=0.5, overlaps=overlaps,
            )


def test_a_bookend_the_render_never_used_stays_off(tmp_path, monkeypatch):
    seq, info = _bookend_render(
        tmp_path, monkeypatch, rendered_frames=300, srt="", deleted=("intro.mp4",),
        intro_path="intro.mp4", bookend_fade=0.5, overlaps={},
    )
    assert [p.frames for p in seq.pieces] == [300]
    assert "warning" not in info


def test_an_older_recipe_with_a_fade_warns_the_bookends_are_approximate(tmp_path, monkeypatch):
    # 2s intro, 10s body, 0.5s fade: the full-fade guess matches this render.
    _, info = _bookend_render(
        tmp_path, monkeypatch, rendered_frames=345, srt="",
        intro_path="intro.mp4", bookend_fade=0.5, overlaps=None,
    )
    assert "rendered before podcli recorded bookend overlaps" in info["warning"]


def test_an_older_hard_cut_render_gets_both_warnings(tmp_path, monkeypatch):
    # Both crossfades failed: 2s + 10s rendered as 12s, the guess says 11.5s.
    _, info = _bookend_render(
        tmp_path, monkeypatch, rendered_frames=360, srt="",
        intro_path="intro.mp4", bookend_fade=0.5, overlaps=None,
    )
    assert "the rendered clip 12.00s" in info["warning"]
    assert "rendered before podcli recorded bookend overlaps" in info["warning"]


def test_half_a_second_of_drift_warns(tmp_path, monkeypatch):
    _, info = _bookend_render(tmp_path, monkeypatch, rendered_frames=315, srt="")
    assert "the rendered clip 10.50s" in info["warning"]


def test_plan_play_ranges_puts_the_hook_first():
    ranges = plan_play_ranges(
        start_second=10.0,
        end_second=40.0,
        keep_segments=[{"start": 10.0, "end": 20.0}, {"start": 25.0, "end": 40.0}],
        hook={"start": 30.0, "end": 33.0, "mode": "repeat"},
        trim_opening=None,
        transcript_words=[],
        source_duration=100.0,
    )
    assert [(r["start"], r["end"]) for r in ranges] == [(30.0, 33.0), (10.0, 20.0), (25.0, 40.0)]


def test_recipe_records_play_ranges(tmp_path):
    played = [{"start": 9.5, "end": 21.0}]
    recipe = clip_recipe.build(
        video_path=str(tmp_path / "episode.mp4"),
        clip={"start_second": 10.0, "end_second": 20.0, "title": "T"},
        settings={},
        result={"output_path": str(tmp_path / "T_short.mp4"), "play_ranges": played},
        words_path=None,
        quality=None,
    )
    assert recipe["play_ranges"] == played


def test_recipe_records_the_rendered_bookend_overlaps(tmp_path):
    recipe = clip_recipe.build(
        video_path=str(tmp_path / "episode.mp4"),
        clip={"start_second": 10.0, "end_second": 20.0, "title": "T"},
        settings={},
        result={"output_path": str(tmp_path / "T_short.mp4"), "bookend_overlaps": {"intro": 0.0}},
        words_path=None,
        quality=None,
    )
    assert recipe["bookend_overlaps"] == {"intro": 0.0}


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args], check=True)


@pytest.fixture
def run_folder(tmp_path):
    episode = tmp_path / "src" / "Ep 1 source.mp4"
    episode.parent.mkdir()
    _ffmpeg("-f", "lavfi", "-i", "testsrc=s=320x240:r=30:d=12", "-f", "lavfi", "-i", "sine=f=440:d=12",
            "-ac", "2", "-shortest", "-pix_fmt", "yuv420p", str(episode))
    folder = tmp_path / "Ep 1 - Shorts"
    folder.mkdir()

    def clip(stem, title, ranges, previous=None, render=True):
        out = folder / f"{stem}.mp4"
        if render:
            seconds = sum(r["end"] - r["start"] for r in ranges)
            _ffmpeg("-f", "lavfi", "-i", f"color=c=black:s=180x320:r=30:d={seconds}", "-f", "lavfi",
                    "-i", f"sine=d={seconds}", "-shortest", "-pix_fmt", "yuv420p", str(out))
        recipe = clip_recipe.build(
            video_path=str(episode),
            clip={"start_second": ranges[0]["start"], "end_second": ranges[-1]["end"], "title": title,
                  "segments": ranges},
            settings={"crop_strategy": "face", "format": "vertical"},
            result={"output_path": str(out), "play_ranges": ranges},
            words_path=None,
            quality="high",
            previous=previous,
        )
        clip_recipe.save(recipe)
        return out

    first = clip("First_short", "First: the old cut", [{"start": 1.0, "end": 3.0}])
    clip("First_short-2", "First", [{"start": 1.0, "end": 3.0}, {"start": 5.0, "end": 6.5}], previous=str(first))
    clip("Gone_short", "Gone", [{"start": 2.0, "end": 4.0}], render=False)
    (folder / "First_short-2.srt").write_text("1\n00:00:00,000 --> 00:00:02,500\nHi there\n\n2\n00:00:02,500 --> 00:00:03,500\nBye\n")
    return folder, episode


@needs_ffmpeg
def test_export_folder_writes_every_target(run_folder):
    folder, episode = run_folder
    result = export_timelines(str(folder), ["resolve", "fcp", "premiere"])
    out = folder / "timelines"
    assert result["timelines"] == {
        "fcp": str(out / "Ep 1 - Shorts.fcpxml"),
        "resolve": str(out / "Ep 1 - Shorts (Resolve).fcpxml"),
        "premiere": str(out / "Ep 1 - Shorts (Premiere).xml"),
    }
    assert result["premiere_captions"] == [str(out / "Premiere captions" / "First_short-2.srt")]
    reasons = sorted(os.path.basename(s["recipe"]) + ": " + s["reason"] for s in result["skipped"])
    assert reasons == [
        "First_short.recipe.json: a newer version of this clip replaced it",
        "Gone_short.recipe.json: the rendered clip is missing",
    ]
    [seq] = result["sequences"]
    assert (seq["title"], seq["width"], seq["height"], seq["fps"]) == ("First", 180, 320, 30.0)
    assert (seq["pieces"], seq["captions"], seq["duration"]) == (2, 2, 3.5)
    assert seq["reframe"] == "center"
    assert "warning" not in seq

    fcp = ET.parse(result["timelines"]["fcp"]).getroot()
    clips = fcp.findall(".//project/sequence/spine/asset-clip")
    assert [(c.get("start"), c.get("duration")) for c in clips] == [("1s", "2s"), ("5s", "3/2s")]
    assert Path(url2pathname(urlparse(fcp.find(".//media-rep").get("src")).path)) == episode.resolve()
    assert [c.get("offset") for c in fcp.iter("caption")] == ["1s", "11/2s"]
    premiere = ET.parse(result["timelines"]["premiere"]).getroot()
    assert [i.find("in").text for i in premiere.findall(".//video/track/clipitem")] == ["30", "150"]
    resolve = ET.parse(result["timelines"]["resolve"]).getroot()
    assert [m.get("name") for m in resolve.findall("resources/media")] == ["First"]


@needs_ffmpeg
def test_export_cli_json(run_folder, monkeypatch, capsys):
    folder, _ = run_folder
    monkeypatch.setattr(sys, "argv", ["podcli", "export", str(folder), "--to", "premiere", "--json"])
    monkeypatch.setattr(cli_mod, "_auto_migrate_cli", lambda args: None)
    monkeypatch.setenv("PODCLI_NO_ONBOARDING", "1")
    cli_mod.main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert list(payload["timelines"]) == ["premiere"]
    assert os.path.isfile(payload["timelines"]["premiere"])


def test_export_cli_json_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["podcli", "export", str(tmp_path), "--json"])
    monkeypatch.setattr(cli_mod, "_auto_migrate_cli", lambda args: None)
    monkeypatch.setenv("PODCLI_NO_ONBOARDING", "1")
    with pytest.raises(SystemExit) as e:
        cli_mod.main()
    assert e.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "No rendered clips" in payload["error"]


@needs_ffmpeg
def test_missing_source_and_words_file_is_named(run_folder):
    folder, episode = run_folder
    recipe_path = folder / "First_short-2.recipe.json"
    recipe = json.loads(recipe_path.read_text())
    recipe["words"] = str(folder / "gone.words.json")
    recipe_path.write_text(json.dumps(recipe))
    episode.unlink()
    with pytest.raises(ValueError, match="First_short-2.recipe.json: the source episode is missing"):
        export_timelines(str(folder), ["fcp"])


def test_process_json_carries_timelines():
    import io

    out = io.StringIO()
    timelines = {"ok": True, "timelines": {"fcp": "/x/timelines/Ep.fcpxml"}}
    cli_mod._emit_process_json(json_out=out, video_path="ep.mp4", output_dir="/x", quality="high",
                               clips=[], results=[], interrupted=False, timelines=timelines)
    assert json.loads(out.getvalue())["timelines"] == timelines
    out = io.StringIO()
    cli_mod._emit_process_json(json_out=out, video_path="ep.mp4", output_dir="/x", quality="high",
                               clips=[], results=[], interrupted=False)
    assert "timelines" not in json.loads(out.getvalue())


def test_process_timelines_use_the_episode_language():
    assert cli_mod._caption_language({"language": "ka"}, {}) == "ka"
    assert cli_mod._caption_language({"language": "und"}, {"language": "es"}) == "es"
    assert cli_mod._caption_language({}, {}) == "en"
