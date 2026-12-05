"""Set a show up from its links: website, newsletter, YouTube channel, podcast feed.

Nobody should have to type a brand guide. Everything a show needs to cut clips
that sound and look like itself is already public: its channel says what it
titles things and who it has had on, its site says what it is about and what
colour it is, its feed carries its artwork. This reads all of it and writes the
knowledge base, the logo and the look, then a person corrects what is wrong
instead of filling in what is blank.

Facts that can be read exactly are read here (yt-dlp for a channel, the XML of
a feed); the rest goes to a model that can fetch pages, and what it says comes
back through the same checks as anything else a model writes.
"""
import json
from datetime import datetime
import os
import re
import shutil
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Callable, Optional

from config.paths import paths
from services import ai_provider

WRITTEN = [
    "01-brand-identity.md", "02-voice-and-tone.md", "03-episodes-database.md",
    "05-title-formulas.md", "06-descriptions-template.md", "07-thumbnail-guide.md",
    "08-topics-themes.md", "11-inspiration-channels.md",
]
TEMPLATE_CHARS = 2500
TOOLS = ["WebFetch", "WebSearch"]
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) podcli"

SYSTEM = (
    "You set up a podcast's knowledge base from its public presence, so its clips, "
    "titles and descriptions sound and look like the show without anybody typing a "
    "brand guide.\n\n"
    "Read every source you are given. Use WebFetch on each web link and on the pages "
    "that matter from there: about, episodes, newsletter, press. Use WebSearch only to "
    "find the show's own pages. Everything you write has to come from what you read; "
    "where a source is silent, say less rather than invent.\n\n"
    "Write each knowledge file in the shape of its template below: keep the headings "
    "that apply, fill them with this show's specifics (real titles, real guests, real "
    "phrases), and drop the template's placeholder text and instructions. Episode and "
    "title examples must be real ones from the channel or feed.\n\n"
    "Also find the show's logo and its cover artwork as direct image URLs (png, jpg, "
    "svg or webp), and its brand colours as hex values, taken from the site's CSS, "
    "theme colour or artwork.\n\n"
    "Answer with JSON and nothing else:\n"
    '{"name": "...", "files": {"01-brand-identity.md": "...markdown..."}, '
    '"logo_url": "https://...", "artwork_url": "https://...", "brand_colors": ["#00CED1"], '
    '"hosts": [{"name": "...", "role": "..."}], '
    '"guests": [{"name": "...", "title": "Founder, Acme Robotics"}]}'
)


def _is_youtube(url: str) -> bool:
    return bool(re.search(r"(^|\.)(youtube\.com|youtu\.be)/", url + "/"))


def _fetch(url: str, limit: int = 3_000_000) -> tuple[bytes, str]:
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read(limit), response.headers.get("Content-Type", "")


def youtube_facts(url: str, recent: int = 40) -> Optional[dict]:
    """The channel's name, description, avatar and recent titles, read exactly."""
    try:
        import yt_dlp
    except ImportError:
        return None
    target = url.rstrip("/")
    if re.search(r"/(@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)$", target):
        target += "/videos"
    options = {"quiet": True, "no_warnings": True, "extract_flat": True,
               "playlistend": recent, "skip_download": True}
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(target, download=False)
    except Exception:
        return None
    if not info:
        return None
    thumbs = info.get("thumbnails") or []
    avatar = next((t["url"] for t in thumbs if t.get("id") == "avatar_uncropped"), None)
    return {
        "kind": "youtube",
        "url": url,
        "channel": info.get("channel") or info.get("uploader") or info.get("title"),
        "description": (info.get("description") or "")[:3000],
        "followers": info.get("channel_follower_count"),
        "avatar": avatar,
        "recent": [
            {"title": e.get("title"), "views": e.get("view_count"), "seconds": e.get("duration")}
            for e in (info.get("entries") or []) if e and e.get("title")
        ][:recent],
    }


def feed_facts(url: str, body: Optional[bytes] = None, recent: int = 40) -> Optional[dict]:
    """A podcast RSS feed's title, description, artwork and episode titles."""
    try:
        body = body if body is not None else _fetch(url)[0]
        root = ET.fromstring(body)
    except Exception:
        return None
    channel = root.find("channel")
    if channel is None:
        return None
    itunes = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
    image = channel.find(f"{itunes}image")
    artwork = image.get("href") if image is not None else channel.findtext("image/url")
    return {
        "kind": "feed",
        "url": url,
        "title": channel.findtext("title"),
        "author": channel.findtext(f"{itunes}author"),
        "description": (channel.findtext("description") or "")[:3000],
        "artwork": artwork,
        "recent": [
            {"title": item.findtext("title"), "date": item.findtext("pubDate")}
            for item in channel.findall("item")[:recent]
        ],
    }


def apple_feed(url: str) -> Optional[str]:
    """The RSS feed behind an Apple Podcasts link, from Apple's own lookup."""
    found = re.search(r"podcasts\.apple\.com/.*?/?id(\d+)", url)
    if not found:
        return None
    try:
        body, _ = _fetch(f"https://itunes.apple.com/lookup?id={found.group(1)}&entity=podcast")
        results = json.loads(body).get("results") or []
        return results[0].get("feedUrl") if results else None
    except Exception:
        return None


class _PageReader(HTMLParser):
    """A page's title, meta tags, icon and visible text, read by attribute name."""

    SKIP = {"script", "style", "noscript", "svg", "template"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.icon: Optional[str] = None
        self.title = ""
        self.text: list[str] = []
        self._skipping = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        found = {k.lower(): v for k, v in attrs if v is not None}
        if tag in self.SKIP:
            self._skipping += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (found.get("name") or found.get("property") or "").lower()
            if key and "content" in found:
                self.meta.setdefault(key, found["content"])
        elif tag == "link" and "icon" in (found.get("rel") or "").lower() and found.get("href"):
            self.icon = self.icon or found["href"]

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._skipping:
            self._skipping -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._skipping:
            self.text.append(data)


def page_facts(url: str, body: bytes, limit: int = 12000) -> Optional[dict]:
    """A web page's visible text and the brand hints in its head.

    Sent along with the link so a backend that cannot fetch pages, an API key
    rather than a CLI, still has the page to read.
    """
    html = body.decode("utf-8", errors="replace")
    if "<html" not in html.lower()[:2000] and "<body" not in html.lower():
        return None
    reader = _PageReader()
    try:
        reader.feed(html)
    except Exception:
        return None
    meta = reader.meta
    return {
        "kind": "page",
        "url": url,
        "title": re.sub(r"\s+", " ", reader.title).strip() or None,
        "description": meta.get("description") or meta.get("og:description"),
        "image": meta.get("og:image") or meta.get("twitter:image"),
        "theme_color": meta.get("theme-color"),
        "icon": urllib.parse.urljoin(url, reader.icon) if reader.icon else None,
        "text": re.sub(r"\s+", " ", " ".join(reader.text)).strip()[:limit],
    }


def gather(sources: list[str], report: Callable[[str], None]) -> tuple[list[dict], list[str]]:
    """Exact facts for the links that have them, and the links left for the model to read."""
    facts, pages = [], []
    for url in sources:
        feed = apple_feed(url)
        if feed:
            report(f"Reading the podcast feed behind {url}")
            found = feed_facts(feed)
            if found:
                facts.append(found)
                continue
        if _is_youtube(url):
            report(f"Reading the YouTube channel at {url}")
            found = youtube_facts(url)
            if found:
                facts.append(found)
                continue
        else:
            try:
                body, kind = _fetch(url, limit=400_000)
            except Exception:
                body, kind = b"", ""
            if "xml" in kind or body.lstrip()[:200].lower().find(b"<rss") >= 0:
                report(f"Reading the podcast feed at {url}")
                found = feed_facts(url, body)
                if found:
                    facts.append(found)
                    continue
            page = page_facts(url, body) if body else None
            if page:
                report(f"Reading {url}")
                facts.append(page)
        pages.append(url)
    return facts, pages


def _templates() -> str:
    from services.knowledge_base import TEMPLATES_DIR

    parts = []
    for name in WRITTEN:
        path = os.path.join(TEMPLATES_DIR, name)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                parts.append(f"### {name}\n{fh.read()[:TEMPLATE_CHARS]}")
    return "\n\n".join(parts)


def _is_image(path: str) -> bool:
    try:
        from PIL import Image
        with Image.open(path) as image:
            image.verify()
        return True
    except Exception:
        return path.lower().endswith(".svg") and os.path.getsize(path) > 0


def _import_image(url: Optional[str], name: str, report: Callable[[str], None]) -> Optional[str]:
    if not url or not url.startswith(("http://", "https://")):
        return None
    from services import asset_store

    try:
        body, kind = _fetch(url, limit=15_000_000)
        ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
               "image/svg+xml": ".svg"}.get(kind.split(";")[0].strip(), os.path.splitext(url.split("?")[0])[1] or ".png")
        os.makedirs(os.path.join(paths["assets"], "files"), exist_ok=True)
        dest = os.path.join(paths["assets"], "files", f"{name}{ext}")
        with open(dest, "wb") as fh:
            fh.write(body)
        if not _is_image(dest):
            os.remove(dest)
            report(f"  {name}: {url} was not an image, skipped")
            return None
        asset_store.register(name, dest, "logo")
        return dest
    except Exception as exc:
        report(f"  {name}: could not download {url} ({type(exc).__name__})")
        return None


def _edited(path: str, name: str) -> bool:
    from services.knowledge_base import TEMPLATES_DIR

    shipped = os.path.join(TEMPLATES_DIR, name)
    try:
        with open(path, encoding="utf-8") as fh, open(shipped, encoding="utf-8") as tpl:
            return fh.read().strip() != tpl.read().strip()
    except OSError:
        return True


def write_knowledge(kb_dir: str, files: dict, report: Callable[[str], None] = print) -> list[str]:
    """Write the knowledge files setup produced, keeping aside any that were edited.

    Setting a show up again must not cost the corrections somebody made since:
    a file that differs from the shipped template, even by one filled-in line,
    is copied to knowledge/.before-setup/<time>/ before it is replaced.
    """
    written = []
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(kb_dir, ".before-setup", stamp)
    for name, body in files.items():
        if name not in WRITTEN or not isinstance(body, str) or len(body.strip()) <= 80:
            continue
        target = os.path.join(kb_dir, name)
        if os.path.exists(target) and _edited(target, name):
            os.makedirs(backup, exist_ok=True)
            shutil.copy2(target, os.path.join(backup, name))
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(body.strip() + "\n")
        written.append(name)
    if os.path.isdir(backup):
        report(f"Kept the earlier knowledge files in knowledge/.before-setup/{stamp}")
    return written


def setup_show(show: dict, sources: list[str], report: Callable[[str], None] = print,
               model: Optional[str] = None, timeout: int = 1200) -> dict:
    """Write the active show's knowledge base, logo and look from its links.

    Returns what was done, for the caller to print or hand to the app.
    """
    from services import asset_store, shows
    from services.knowledge_base import TEMPLATES_DIR
    from services.show_designer import design_show, save_brand_kit
    from services.visual_planner import visuals_model

    facts, pages = gather(sources, report)
    kb_dir = paths["knowledge"]
    os.makedirs(kb_dir, exist_ok=True)
    for name in sorted(os.listdir(TEMPLATES_DIR)):
        if name.endswith(".md") and not os.path.exists(os.path.join(kb_dir, name)):
            shutil.copy2(os.path.join(TEMPLATES_DIR, name), os.path.join(kb_dir, name))

    report("Reading the show's pages and writing its knowledge base (this takes a few minutes)")
    ask = (f"{SYSTEM}\n\nThe show: {show['name']}\n\nLinks to read:\n"
           + "\n".join(f"- {u}" for u in pages or sources)
           + f"\n\nFacts already read from its channel and feed:\n{json.dumps(facts, ensure_ascii=False)[:20000]}"
           + f"\n\nTemplates:\n\n{_templates()}")
    data, result = None, None
    # A long answer occasionally comes back cut short or wrapped in prose; one
    # more try is cheaper than a show left half set up.
    for attempt in range(2):
        data, result = ai_provider.generate_json(ask, purpose="show_setup", timeout=timeout,
                                                 model=model or visuals_model(), tools=TOOLS)
        if isinstance(data, dict) and data.get("files"):
            break
        report("The answer came back unusable, asking once more")
    if not isinstance(data, dict) or not data.get("files"):
        raise RuntimeError((result.error if result else "") or "No AI answered with a usable setup.")

    written = write_knowledge(kb_dir, data.get("files") or {}, report)
    report(f"Wrote {len(written)} knowledge files")

    avatar = next((f.get("avatar") or f.get("artwork") for f in facts if f.get("avatar") or f.get("artwork")), None)
    logo = _import_image(data.get("logo_url"), "logo", report) or _import_image(avatar, "logo", report)
    artwork = _import_image(data.get("artwork_url") or avatar, "artwork", report)
    if logo:
        asset_store.set_default("logo")
        report("Saved the show's logo")

    guests = [g for g in data.get("guests") or [] if isinstance(g, dict) and g.get("name")]
    show = {**show, "sources": list(dict.fromkeys(show.get("sources", []) + sources)),
            "hosts": [h for h in data.get("hosts") or [] if isinstance(h, dict) and h.get("name")],
            "guests": guests,
            "brand_colors": [c for c in data.get("brand_colors") or [] if isinstance(c, str)][:6]}
    shows.save(show)

    report("Designing the show's look")
    # Colours are read from pixels, and a vector logo has none to read.
    raster_logo = logo if logo and not logo.lower().endswith(".svg") else None
    kit = design_show(model=model, logo_path=raster_logo or artwork or logo, timeout=300)
    if kit:
        save_brand_kit(kit)
    return {"show": show, "knowledge": written, "logo": logo, "artwork": artwork,
            "look": (kit or {}).get("why"), "facts": [f["kind"] for f in facts]}
