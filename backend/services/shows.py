"""Shows: each one owns its knowledge, logo, look and history.

A show is a folder under the podcli home. Creating one only names it; setting it
up (reading its website, channel or feed and writing everything down) is
show_setup's job, so a show can exist before anybody has a link for it.
"""
import json
import os
import re
import shutil
from datetime import datetime, timezone
from typing import Optional

from config.paths import paths, reload_paths

# What a show owns. Everything else in the home is shared between shows.
OWNED = ("knowledge", "assets", "history", "presets", "brand-kit.json",
         "thumbnail-config.json", "corrections.json")


def _shows_dir() -> str:
    return os.path.join(paths["home"], "shows")


# PODCLI_SHOW=none already means no show, so no show may be called that.
RESERVED = {"none"}


def slug_for(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "show"
    return f"{slug}-show" if slug in RESERVED else slug


def _manifest(slug: str) -> str:
    return os.path.join(_shows_dir(), slug, "show.json")


def load(slug: str) -> Optional[dict]:
    try:
        with open(_manifest(slug), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def save(show: dict) -> None:
    path = _manifest(show["slug"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(show, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def all_shows() -> list[dict]:
    root = _shows_dir()
    if not os.path.isdir(root):
        return []
    return sorted((s for s in (load(d) for d in os.listdir(root)) if s), key=lambda s: s["name"].lower())


def current() -> Optional[dict]:
    return load(paths["showSlug"]) if paths.get("showSlug") else None


def use(slug: Optional[str]) -> None:
    """Make a show the active one for every later run; None goes back to no show."""
    marker = os.path.join(paths["home"], "active-show")
    if slug:
        if not load(slug):
            raise ValueError(f"No show called {slug!r}. `podcli show list` shows the ones there are.")
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write(slug)
    elif os.path.exists(marker):
        os.remove(marker)
    reload_paths()


def create(name: str, sources: Optional[list[str]] = None, adopt_current: bool = False) -> dict:
    """Name a new show. adopt_current copies what podcli already had before shows
    existed, so a long-time user's knowledge and logo become their first show."""
    base = slug_for(name)
    slug, n = base, 2
    while load(slug):
        slug, n = f"{base}-{n}", n + 1
    folder = os.path.join(_shows_dir(), slug)
    os.makedirs(folder, exist_ok=True)
    if adopt_current:
        for item in OWNED:
            source = os.path.join(paths["home"], item)
            if os.path.isdir(source):
                shutil.copytree(source, os.path.join(folder, item), dirs_exist_ok=True)
            elif os.path.isfile(source):
                shutil.copy2(source, os.path.join(folder, item))
    show = {
        "name": name.strip(),
        "slug": slug,
        "sources": list(dict.fromkeys(sources or [])),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    save(show)
    return show
