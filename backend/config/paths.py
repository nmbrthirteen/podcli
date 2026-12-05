from __future__ import annotations

import os
from pathlib import Path


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _marker_path() -> Path:
    return _project_root() / ".podcli-home"


def _read_home_marker() -> str | None:
    marker = _marker_path()
    if not marker.exists():
        return None
    try:
        value = marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _resolve_home() -> Path:
    env_home = os.environ.get("PODCLI_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()

    marker_home = _read_home_marker()
    if marker_home:
        marker_path = Path(marker_home).expanduser()
        if not marker_path.is_absolute():
            marker_path = (_project_root() / marker_path).resolve()
        else:
            marker_path = marker_path.resolve()
        return marker_path

    return (_project_root() / ".podcli").resolve()


NO_SHOW = "-"


def _resolve_show(home: Path) -> Path | None:
    """The active show's folder, or None when podcli runs as one unnamed show.

    PODCLI_SHOW names it for one run; `podcli show use` writes it down for the
    rest. Everything a show owns (its knowledge, logo, look, history) lives in
    there; the runtime, the models and the transcript cache stay shared, since
    a transcript belongs to a file rather than to whichever show cut it.
    """
    slug = os.environ.get("PODCLI_SHOW", "").strip()
    # NO_SHOW is a caller that already decided on no show, so the marker, which
    # may name one since, is not read. It can never be a slug: slugs never
    # start with "-".
    if slug == NO_SHOW:
        return None
    if not slug:
        try:
            slug = (home / "active-show").read_text(encoding="utf-8").strip()
        except OSError:
            slug = ""
    if not slug or "/" in slug or slug.startswith("."):
        return None
    return home / "shows" / slug


def _build_paths() -> dict[str, str]:
    home = _resolve_home()
    show = _resolve_show(home)
    own = show or home
    project_root = _project_root()
    data_dir = Path(os.environ.get("PODCLI_DATA", str(project_root / "data"))).expanduser().resolve()
    output_dir = Path(os.environ.get("PODCLI_OUTPUT", str(data_dir / "output"))).expanduser().resolve()
    return {
        "home": str(home),
        "project_root": str(project_root),
        "cache": str(data_dir / "cache"),
        "transcripts": str(data_dir / "cache" / "transcripts"),
        "packed": str(home / "packed"),
        "working": str(data_dir / "working"),
        "output": str(output_dir),
        "logs": str(data_dir / "logs"),
        "assets": str(own / "assets"),
        "assetsRegistry": str(own / "assets" / "registry.json"),
        "history": str(own / "history"),
        "clipsHistory": str(own / "history" / "clips.json"),
        "knowledge": str(own / "knowledge"),
        "uiState": str(home / "ui-state.json"),
        "thumbnailConfig": str(own / "thumbnail-config.json"),
        "corrections": str(own / "corrections.json"),
        "integrations": str(home / "integrations.json"),
        "profileMarker": str(_marker_path()),
        "show": str(own),
        "showSlug": show.name if show else "",
    }


paths = _build_paths()


def reload_paths() -> dict[str, str]:
    """Recompute paths in place after the active-home marker changes, so existing
    `from config.paths import paths` references reflect the new home without a
    process restart."""
    paths.clear()
    paths.update(_build_paths())
    return paths

