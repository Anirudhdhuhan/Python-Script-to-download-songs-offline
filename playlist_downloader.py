#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PLAYLIST DOWNLOADER
===================
Reads your playlists from Spotify or Apple Music (in a real browser window),
finds each song on YouTube, downloads it (yout.com and/or yt-dlp) and saves it
in  song/<playlist name>/Title - Artist.mp3

Settings and login live in:  account_credentials.txt
Step by step help is in:     HOW_TO_RUN.txt

Run:
    python playlist_downloader.py                 normal run
    python playlist_downloader.py --limit 2       test with 2 songs per playlist
    python playlist_downloader.py --playlist Atif only playlists with "Atif" in the name
    python playlist_downloader.py --retry         download the options you picked in unmatched_songs.csv
    python playlist_downloader.py --again         search again for songs that were "not sure" before
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import difflib
import html
import hashlib
import json
import os
import random
import re
import shutil
import sys
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Optional

try:
    from playwright.async_api import async_playwright
    from playwright.async_api import Error as PWError
    from playwright.async_api import TimeoutError as PWTimeout

    HAVE_PLAYWRIGHT = True
except ImportError:  # the script explains this to the user in main()
    HAVE_PLAYWRIGHT = False
    PWError = Exception  # type: ignore
    PWTimeout = Exception  # type: ignore

# ----------------------------------------------------------------------------
#  PATHS AND CONSTANTS
# ----------------------------------------------------------------------------
BASE = Path(__file__).resolve().parent
CRED_FILE = BASE / "account_credentials.txt"
LOG_DIR = BASE / "logs"
LAYOUT_DIR = LOG_DIR / "layout_problems"
TEMP_DIR = BASE / "_temp_downloads"
RUN_LOG = LOG_DIR / "run_log.txt"
PROGRESS_FILE = LOG_DIR / "progress.json"
UNMATCHED_CSV = LOG_DIR / "unmatched_songs.csv"
FAILED_CSV = LOG_DIR / "failed_downloads.csv"
SUMMARY_HTML = LOG_DIR / "summary.html"
LIMITS_FILE = LOG_DIR / "site_limits.json"  # remembers "come back later" messages of websites between runs

ALLOWED_APPS = {"spotify": "Spotify", "apple music": "Apple Music"}
ALLOWED_DOWNLOADERS = ("yout", "yt-dlp", "auto")
ALLOWED_BROWSERS = ("edge", "chrome")

YOUT_DOWNLOAD_TIMEOUT_MS = 150_000
LOGIN_WAIT_SECONDS = 600
BLOCK_WAIT_SECONDS = 300

COL_SONG, COL_ARTIST, COL_PLAYLIST = "Song", "Artist", "Playlist"
COL_DURATION = "Duration (seconds)"
COL_WHAT, COL_CHOICE = "What happened", "Your choice"
COL_OPTIONS = ("Option 1", "Option 2", "Option 3")
UNMATCHED_COLUMNS = [COL_SONG, COL_ARTIST, COL_PLAYLIST, COL_DURATION, COL_WHAT, *COL_OPTIONS, COL_CHOICE]
FAILED_COLUMNS = [COL_SONG, COL_ARTIST, COL_PLAYLIST, COL_DURATION, COL_WHAT, "YouTube link"]

# ----------------------------------------------------------------------------
#  TERMINAL COLORS AND SIMPLE LOGGING
# ----------------------------------------------------------------------------
if os.name == "nt":
    os.system("")  # switches on colors in the Windows terminal
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass


class Color:
    GREEN = "\033[92m"
    BLUE = "\033[94m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    PURPLE = "\033[95m"
    CYAN = "\033[96m"
    GREY = "\033[90m"
    BOLD = "\033[1m"
    END = "\033[0m"


class Log:
    """Very simple log lines: time, a symbol, and one short sentence."""

    def __init__(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        # Only the LAST run is kept: old pictures/notes of problems and the old summary are removed,
        # and run_log.txt is started fresh ("w" = overwrite instead of "a" = add to the end).
        # NOT touched: progress.json, unmatched_songs.csv, failed_downloads.csv. They are not just logs,
        # the script needs them to remember your choices and what is already done.
        shutil.rmtree(LAYOUT_DIR, ignore_errors=True)
        try:
            SUMMARY_HTML.unlink(missing_ok=True)
        except OSError:
            pass
        self.f = open(RUN_LOG, "w", encoding="utf-8")
        self.f.write(f"===== Run started on {datetime.now():%d %b %Y at %H:%M} =====\n")
        self.f.flush()

    def _w(self, symbol: str, text: str, color: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        self.f.write(f"{stamp}  {symbol} {text}\n")
        self.f.flush()
        print(f"{Color.GREY}{stamp}{Color.END}  {color}{symbol} {text}{Color.END}")

    def info(self, t: str) -> None:
        self._w("ℹ", t, Color.CYAN)

    def done(self, t: str) -> None:
        self._w("✔ Done:", t, Color.GREEN)

    def skip(self, t: str) -> None:
        self._w("⏭ Skipped:", t, Color.BLUE)

    def unsure(self, t: str) -> None:
        self._w("❓ Not sure:", t, Color.YELLOW)

    def fail(self, t: str) -> None:
        self._w("✘ Failed:", t, Color.RED)

    def site(self, t: str) -> None:
        self._w("🛠 Website changed:", t, Color.PURPLE)

    def warn(self, t: str) -> None:
        self._w("⚠ Note:", t, Color.YELLOW)

    def limit(self, t: str) -> None:
        self._w("⛔ Limit reached:", t, Color.RED)


def fatal(lines: list[str]) -> None:
    print()
    for line in lines:
        print(f"{Color.RED}{line}{Color.END}")
    print()
    sys.exit(1)


# ----------------------------------------------------------------------------
#  EXCEPTIONS
# ----------------------------------------------------------------------------
class StopAll(Exception):
    """Something is so broken that all workers should stop."""


class LoginFailed(Exception):
    pass


class DownloadFailed(Exception):
    pass


class LayoutChanged(Exception):
    """A website no longer looks the way the script expects."""

    def __init__(self, site: str, part: str) -> None:
        super().__init__(f"{site}: {part}")
        self.site = site
        self.part = part


class Blocked(Exception):
    """A website is showing a captcha or telling us to slow down."""

    def __init__(self, site: str) -> None:
        super().__init__(site)
        self.site = site


class LimitHit(Exception):
    """A website says: daily limit reached / too many requests / come back later."""

    def __init__(self, site: str, message: str, wait_seconds: Optional[int] = None) -> None:
        super().__init__(f"{site}: {message}")
        self.site = site
        self.message = message
        self.wait_seconds = wait_seconds


# ----------------------------------------------------------------------------
#  CONFIG
# ----------------------------------------------------------------------------
@dataclass
class Config:
    app: str
    email: str
    password: str
    downloader: str
    browser: str
    workers: int
    tolerance: int
    output: str


def load_config(retry_mode: bool) -> Config:
    if not CRED_FILE.exists():
        fatal([f"I cannot find {CRED_FILE.name} next to the script.",
               "Please put it in the same folder as playlist_downloader.py."])
    raw: dict[str, str] = {}
    for line in CRED_FILE.read_text(encoding="utf-8-sig").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, value = s.split("=", 1)
        key, value = key.strip().lower(), value.strip()
        if key not in ("email", "password"):
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        raw[key] = value

    problems: list[str] = []

    app = ALLOWED_APPS.get(raw.get("app", "").lower())
    if not app:
        problems.append(f'"app" must be one of:  Spotify  |  Apple Music      (you wrote: "{raw.get("app", "")}")')

    downloader = raw.get("downloader", "auto").lower()
    if downloader not in ALLOWED_DOWNLOADERS:
        problems.append(f'"downloader" must be one of:  yout  |  yt-dlp  |  auto      (you wrote: "{downloader}")')

    browser = raw.get("browser", "edge").lower()
    if browser not in ALLOWED_BROWSERS:
        problems.append(f'"browser" must be one of:  edge  |  chrome      (you wrote: "{browser}")')

    def number(name: str, default: int, low: int, high: int) -> int:
        text = raw.get(name, str(default))
        try:
            n = int(text)
            if not low <= n <= high:
                raise ValueError
            return n
        except ValueError:
            problems.append(f'"{name}" must be a number from {low} to {high}      (you wrote: "{text}")')
            return default

    workers = number("workers", 3, 1, 6)
    tolerance = number("duration_tolerance", 5, 1, 60)

    email = raw.get("email", "")
    password = raw.get("password", "")
    if not retry_mode:
        if not email or email.lower() == "you@gmail.com":
            problems.append('"email" is still the example. Please write your own email.')
        if not password or password == "yourpassword":
            problems.append('"password" is still the example. Please write your own password.')

    out_raw = raw.get("output_folder", "song").strip().strip('"').strip("'")
    if out_raw.lower() in ("downloads", "download", "downloads folder"):
        output = "downloads"  # special word: the Downloads folder of this PC
    elif out_raw and Path(out_raw).is_absolute():
        output = out_raw  # a full path such as C:\Music
    else:
        output = re.sub(r'[<>:"/\\|?*]', "_", out_raw).strip() or "song"

    if problems:
        fatal(["Please fix these things in account_credentials.txt and run me again:", *[f"  - {p}" for p in problems]])

    return Config(app or "Spotify", email, password, downloader, browser, workers, tolerance, output)


# ----------------------------------------------------------------------------
#  TEXT HELPERS (names, durations, matching)
# ----------------------------------------------------------------------------
def strip_accents(s: str) -> str:
    # only for Latin text: removing marks from Hindi etc. would damage the words
    if all(ord(c) < 0x250 for c in s):
        s = unicodedata.normalize("NFKD", s)
        return "".join(c for c in s if not unicodedata.combining(c))
    return unicodedata.normalize("NFC", s)


def simple(s: str) -> str:
    s = strip_accents(s or "").lower()
    s = "".join(" " if unicodedata.category(c)[0] in "PS" else c for c in s)
    return re.sub(r"\s+", " ", s).strip()


JUNK_BRACKETS = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
SUFFIX_RE = re.compile(
    r"\s+-\s+(from|remaster|re-master|live|radio|single|album|original|mono|stereo|version|bonus|deluxe|\d{4}|feat|ft)\b.*$",
    re.I,
)


def clean_song_title(title: str) -> str:
    t = JUNK_BRACKETS.sub(" ", title or "")
    t = SUFFIX_RE.sub("", t)
    # Spotify sometimes appends localized soundtrack metadata to the title.
    t = re.sub(r"\s+-\s+(?:m[uú]sica original|m[uú]sica de|original soundtrack|music from)\b.*$", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip()
    return t or (title or "").strip()


def core_title(s: str) -> str:
    s = JUNK_BRACKETS.sub(" ", s or "")
    s = re.sub(r"\b(feat|ft|featuring)\b.*$", " ", s, flags=re.I)
    return simple(s)


def clean_channel(c: str) -> str:
    c = re.sub(r"\s*-\s*topic\s*$", "", c or "", flags=re.I)
    c = re.sub(r"vevo|official", "", c, flags=re.I)
    return c


def parse_duration(text: Optional[str]) -> Optional[int]:
    if not text:
        return None
    m = re.fullmatch(r"\s*(?:(\d+):)?(\d{1,2}):(\d{2})\s*", text)
    if not m:
        return None
    h, mi, s = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
    return h * 3600 + mi * 60 + s


def fmt_duration(sec: Optional[int]) -> str:
    if sec is None:
        return "?"
    h, rest = divmod(int(sec), 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def sanitize(name: str, max_len: int = 120) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name or "").strip(" .")
    if not name:
        name = "untitled"
    if name.split(".")[0].upper() in _RESERVED:
        name = "_" + name
    return name[:max_len].rstrip(" .") or "untitled"


def same_name(a: str, b: str) -> bool:
    return simple(Path(a).stem) == simple(Path(b).stem)


MIN_MP3_BYTES = 30_000  # anything smaller is treated as broken / not downloaded


def good_file(p: Path) -> bool:
    """True if the file exists and is big enough to be a real song."""
    try:
        return p.is_file() and p.stat().st_size >= MIN_MP3_BYTES
    except OSError:
        return False


# ----------------------------------------------------------------------------
#  SONGS AND MATCHING
# ----------------------------------------------------------------------------
@dataclass
class Song:
    title: str
    artists: list[str]
    duration: Optional[int]
    playlists: list[str] = field(default_factory=list)
    forced_vid: Optional[str] = None  # set by --retry

    @property
    def key(self) -> str:
        return simple(", ".join(self.artists)) + "|" + simple(self.title)

    @property
    def artist_text(self) -> str:
        return ", ".join(self.artists)

    @property
    def pretty(self) -> str:
        return f'"{self.title}" by {self.artist_text}' if self.artists else f'"{self.title}"'

    @property
    def filename(self) -> str:
        base = f"{self.title} - {self.artist_text}" if self.artists else self.title
        return sanitize(base, 150) + ".mp3"

    @property
    def search_query(self) -> str:
        first = self.artists[0] if self.artists else ""
        return f"{first} - {clean_song_title(self.title)}".strip(" -")

    @property
    def search_queries(self) -> list[str]:
        title = clean_song_title(self.title)
        exact = self.title.strip()
        album = re.search(r'\bfrom\s+["\u201c](.*?)["\u201d]', self.title, re.I)
        context = album.group(1) if album else ""
        artists = self.artist_text
        return [q for q in dict.fromkeys([
            self.search_query,
            f'"{exact}" {artists}',
            f'"{title}" {artists} official audio',
            f'"{title}" {artists} lyrics',
            f'"{title}" {context} soundtrack'.strip(),
            f'{title} {artists} song',
        ]) if q.strip()]


@dataclass
class Candidate:
    vid: str
    title: str
    channel: str
    duration: Optional[int]
    score: float = 0.0
    accepted: bool = False
    reason: str = ""
    verified: bool = False

    @property
    def url(self) -> str:
        if self.vid.startswith("http"):
            return self.vid
        return f"https://www.youtube.com/watch?v={self.vid}"

    def describe(self) -> str:
        return f"{self.title} | by {self.channel} | {fmt_duration(self.duration)} | {self.url} | {self.reason}"


BAD_WORDS = ["live", "remix", "cover", "slowed", "reverb", "sped up", "speed up", "instrumental", "karaoke",
             "8d", "lofi", "lo fi", "mashup", "reaction", "tutorial", "nightcore", "bass boosted", "shorts",
             "jukebox", "medley", "female version", "male version", "reprise", "unplugged", "acoustic", "version"]


def title_similarity(wanted: str, cand: str) -> float:
    if not wanted or not cand:
        return 0.0
    ratio = difflib.SequenceMatcher(None, wanted, cand).ratio()
    w, c = set(wanted.split()), set(cand.split())
    contain = len(w & c) / len(w) if w else 0.0
    return max(ratio, contain * 0.95)


def artist_similarity(artists: list[str], cand_title: str, channel: str) -> float:
    def normalize(text: str) -> str:
        return re.sub(r"\b(and|the)\b\s*", "", simple(text))
    names = [normalize(a) for a in artists if simple(a)]
    if not names:
        return 1.0
    hay = " " + normalize(cand_title) + " " + normalize(clean_channel(channel)) + " "
    hits = sum(1 for n in names if f" {n} " in hay)
    return min(1.0, hits / min(len(names), 2))


def candidate_song_title(title: str, artists: list[str]) -> str:
    """Use the song heading, not the film/credits appended after pipe separators."""
    parts = [part.strip() for part in re.split(r"[|\u00a6]", title) if part.strip()]
    labels = set("official full audio video music lyrical lyrics song hd 4k new latest visualizer".split())
    artist_words = set(simple(" ".join(artists)).split())
    for part in parts:
        words = set(simple(part).split())
        if words and (words <= labels or words <= artist_words):
            continue
        return part
    return title


def song_title_similarity(wanted: str, title: str, artists: list[str]) -> float:
    # Video titles often put the song after a film/album prefix, or append
    # generic upload labels such as "Full Audio Song". Compare each title
    # segment and ignore those labels, while retaining version descriptors.
    labels = {"official", "full", "audio", "video", "music", "lyrical", "lyrics", "song", "hd", "4k",
              "new", "latest", "visualizer", "topic"}
    artist_words = set(simple(" ".join(artists)).split())
    headings: list[str] = []
    for part in re.split(r"[|\u00a6]", title or ""):
        heading = part.strip()
        heading = re.sub(r'[\(\[\{]\s*from\b[^\)\]\}]*[\)\]\}]', '', heading, flags=re.I)
        heading = re.sub(r'\s+[-\u2013\u2014]\s+from\b.*$', '', heading, flags=re.I)
        heading = re.sub(r"\b(?:official|full|audio|video|lyrical|lyrics|song|visualizer)\b", " ", heading, flags=re.I)
        heading = re.sub(r"\s+", " ", heading).strip(" -–—")
        words = set(simple(heading).split())
        if not words or words <= labels or words <= artist_words:
            continue
        headings.append(heading)
    if not headings:
        headings = [candidate_song_title(title, artists)]
    best_heading = max(headings, key=lambda h: max(title_similarity(wanted, core_title(h)),
                                                   title_similarity(wanted, simple(h))))
    score = max(title_similarity(wanted, core_title(best_heading)), title_similarity(wanted, simple(best_heading)))
    if len(wanted.split()) <= 2:
        # Short titles are especially ambiguous. Require the song heading to
        # start with the requested name after an optional singer/promo prefix.
        lead = core_title(best_heading)
        names = sorted((simple(a) for a in artists), key=len, reverse=True)
        labels = {'official', 'full', 'audio', 'video', 'music', 'lyrical', 'lyrics', 'song', 'hd', '4k', 'new', 'latest'}
        while lead:
            previous = lead
            for name in names:
                if name and lead.startswith(name + ' '):
                    lead = lead[len(name):].strip()
                    break
            if lead.split()[0] in labels and not (lead == wanted or lead.startswith(wanted + ' ')):
                lead = ' '.join(lead.split()[1:])
            if lead == previous:
                break
        if not (lead == wanted or lead.startswith(wanted + ' ')):
            return 0.0
    return score


def score_candidates(song: Song, raws: list[dict], tolerance: int) -> list[Candidate]:
    wanted_core = core_title(clean_song_title(song.title))
    song_simple = simple(song.title)
    out: list[Candidate] = []
    for r in raws:
        dur = r.get("duration")
        if isinstance(dur, str):
            dur = parse_duration(dur)
        elif dur is not None:
            dur = int(dur)
        c = Candidate(r.get("id", ""), r.get("title") or "", r.get("channel") or "", dur)
        c.verified = bool(r.get("channel_is_verified"))
        if not c.vid:
            continue
        # Version labels may follow a dash on Spotify but be parenthesized on
        # YouTube. Compare the intact title too, so those labels are not lost.
        t = song_title_similarity(wanted_core, c.title, song.artists)
        if r.get("track"):
            t = max(t, song_title_similarity(wanted_core, r["track"], song.artists))
        # Search cards often omit the singers. Official audio descriptions and
        # music metadata contain the credits even when the uploader is a label.
        credits = r.get("artists") or []
        if isinstance(credits, str):
            credits = [credits]
        evidence = " ".join([c.title, r.get("artist") or "", ", ".join(credits),
                             (r.get("description") or "")[:4000]])
        a = artist_similarity(song.artists, evidence, c.channel)
        reasons: list[str] = []
        if t < 0.82:
            reasons.append("title does not match closely")
        if a < 0.5:
            reasons.append("artist credits not confirmed")
        if song.duration is not None and c.duration is not None:
            diff = abs(song.duration - c.duration)
            # Allow small intro/outro differences, never a much shorter edit or
            # an extended music video just because it has the right title.
            # Official album/single cuts can differ from Spotify by a short
            # intro or outro. Give close title + artist matches a little more
            # room, while keeping unrelated edits and extended videos out.
            allowed = max(tolerance, min(30, round(song.duration * 0.10))) if t >= 0.9 and a >= 0.5 else tolerance
            dur_ok = diff <= allowed
            dscore = max(0.0, 1 - diff / max(1, allowed * 3))
            if not dur_ok:
                reasons.append(f"length differs by {diff}s (wanted {fmt_duration(song.duration)})")
        else:
            dur_ok, dscore = False, 0.0
            reasons.append("duration unavailable")
        unwanted = [w for w in BAD_WORDS
                    if re.search(rf"\b{re.escape(w)}\b", simple(c.title)) and
                    not re.search(rf"\b{re.escape(w)}\b", song_simple)]
        # A duet can have the same title, lead singer and running time as the
        # solo recording. Require explicitly featured names in the request.
        requested_credits = simple(song.title + " " + song.artist_text)
        for feature in re.finditer(r"\b(?:feat\.?|ft\.?|featuring)\s+([^\)\]\|\[]+)", c.title, re.I):
            names = re.split(r"\s*(?:,|&|\band\b)\s*", feature.group(1), flags=re.I)
            if any(simple(name) and simple(name) not in requested_credits for name in names):
                unwanted.append("unrequested featured artist")
                break
        if r.get("live_status") in ("is_live", "is_upcoming", "was_live"):
            unwanted.append("livestream")
        if unwanted:
            reasons.append("different version: " + ", ".join(unwanted))
        c.score = 0.45 * t + 0.25 * a + 0.30 * dscore - 0.25 * len(unwanted)
        c.accepted = t >= 0.82 and a >= 0.5 and dur_ok and not unwanted
        c.reason = "; ".join(reasons) if reasons else "title, artist and duration match"
        out.append(c)
    out.sort(key=lambda x: (x.accepted, x.verified if x.accepted else False, x.score), reverse=True)
    return out


def write_tags(path: Path, song: Song) -> None:
    try:
        from mutagen.mp3 import EasyMP3

        audio = EasyMP3(str(path))
        if audio.tags is None:
            audio.add_tags()
        audio["title"] = song.title
        if song.artists:
            audio["artist"] = song.artist_text
        audio.save()
    except Exception:
        pass  # tags are a nice extra, never a reason to fail


# ----------------------------------------------------------------------------
#  PROGRESS + CSV LOGS
# ----------------------------------------------------------------------------
class Progress:
    def __init__(self) -> None:
        self.data: dict[str, dict] = {}
        if PROGRESS_FILE.exists():
            try:
                self.data = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
            except Exception:
                self.data = {}

    def status(self, key: str) -> str:
        return self.data.get(key, {}).get("status", "")

    def set(self, key: str, status: str) -> None:
        self.data[key] = {"status": status, "when": datetime.now().isoformat(timespec="seconds")}
        PROGRESS_FILE.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")


class SiteLimits:
    """Remembers 'this website said: come back later' between runs (logs/site_limits.json)."""

    def __init__(self) -> None:
        self.data: dict[str, dict] = {}
        if LIMITS_FILE.exists():
            try:
                self.data = json.loads(LIMITS_FILE.read_text(encoding="utf-8"))
            except Exception:
                self.data = {}

    def set(self, site: str, until: float, message: str) -> None:
        now = time.time()
        self.data = {s: i for s, i in self.data.items() if float(i.get("until", 0) or 0) > now}  # forget old ones
        self.data[site] = {"until": until, "message": message, "saved": datetime.now().isoformat(timespec="seconds")}
        try:
            LIMITS_FILE.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass


class CsvLog:
    """A small CSV file that is easy to open in Excel. Rows are kept between runs."""

    def __init__(self, path: Path, columns: list[str]) -> None:
        self.path, self.columns = path, columns
        self.pending_path = path.with_name(path.stem + "_updated.csv")
        self.warned_locked = False
        self.rows: dict[str, dict] = {}
        if path.exists():
            try:
                with open(path, newline="", encoding="utf-8-sig") as f:
                    for row in csv.DictReader(f):
                        self.rows[self._key(row)] = row
            except Exception:
                self.rows = {}
        if self.pending_path.exists():
            try:
                with open(self.pending_path, newline="", encoding="utf-8-sig") as f:
                    pending = {self._key(row): row for row in csv.DictReader(f)}
                for key, row in pending.items():
                    choice = self.rows.get(key, {}).get(COL_CHOICE)
                    if choice:
                        row[COL_CHOICE] = choice
                self.rows = pending
            except (OSError, csv.Error):
                pass

    @staticmethod
    def _key(row: dict) -> str:
        return simple(row.get(COL_ARTIST, "")) + "|" + simple(row.get(COL_SONG, ""))

    def add(self, row: dict) -> None:
        k = self._key(row)
        old = self.rows.get(k)
        if old:
            playlists = dict.fromkeys(p.strip() for text in (old.get(COL_PLAYLIST, ""), row.get(COL_PLAYLIST, ""))
                                      for p in text.split(";") if p.strip())
            row[COL_PLAYLIST] = "; ".join(playlists)
        if old and old.get(COL_CHOICE) and not row.get(COL_CHOICE):
            row[COL_CHOICE] = old[COL_CHOICE]  # never lose a choice the user already typed
        self.rows[k] = row

    def remove(self, song_key: str) -> None:
        self.rows.pop(song_key, None)

    def save(self) -> None:
        if not self.rows and not self.path.exists():
            return
        # Write completely before replacing the current log. Excel may lock
        # the destination; keep the updated copy instead of losing the run.
        with open(self.pending_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=self.columns, extrasaction="ignore")
            w.writeheader()
            for row in self.rows.values():
                w.writerow(row)
        try:
            os.replace(self.pending_path, self.path)
            self.warned_locked = False
        except PermissionError:
            if not self.warned_locked:
                print(f"Log file is open or locked: {self.path.name}. Updated results are in {self.pending_path.name}. "
                      "Close the original file to allow updates on the next save.", flush=True)
                self.warned_locked = True


def songs_from_retry(log: Log) -> list[Song]:
    if not UNMATCHED_CSV.exists():
        log.info("There is no unmatched_songs.csv yet, so there is nothing to retry.")
        return []
    songs: list[Song] = []
    with open(UNMATCHED_CSV, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            choice = (row.get(COL_CHOICE) or "").strip()
            if choice not in ("1", "2", "3"):
                continue
            m = re.search(r"[?&]v=([\w-]{11})", row.get(f"Option {choice}") or "")
            if not m:
                log.warn(f'For "{row.get(COL_SONG)}" you chose option {choice}, but that option is empty.')
                continue
            artists = [a.strip() for a in (row.get(COL_ARTIST) or "").split(",") if a.strip()]
            playlists = [p.strip() for p in (row.get(COL_PLAYLIST) or "").split(";") if p.strip()]
            songs.append(Song(row.get(COL_SONG) or "", artists, None, playlists or ["Retry"], forced_vid=m.group(1)))
    if not songs:
        log.info('No song has a number (1, 2 or 3) in the "Your choice" column yet.')
    return songs


# ----------------------------------------------------------------------------
#  BROWSER HELPERS
# ----------------------------------------------------------------------------
BLOCK_RE = re.compile(
    r"unusual traffic|not a robot|verify you are human|too many requests|rate limit|try again later"
    r"|(solve|complete|verify)[^.\n]{0,30}captcha",
    re.I,
)


def unnecessary_youtube_resource(url: str, resource_type: str, frame_url: str) -> bool:
    """Metadata needs HTML/API responses, not video playback or thumbnails."""
    frame_host = (urllib.parse.urlparse(frame_url).hostname or "").lower()
    if frame_host != "youtube.com" and not frame_host.endswith(".youtube.com"):
        return False
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return (resource_type in ("image", "font", "media") or
            host == "googlevideo.com" or host.endswith(".googlevideo.com"))


async def configure_browser_resources(ctx) -> None:
    async def route_request(route):
        request = route.request
        try:
            frame_url = request.frame.url
        except PWError:
            frame_url = ""
        if unnecessary_youtube_resource(request.url, request.resource_type, frame_url):
            await route.abort()
        else:
            await route.continue_()
    # Routing disables the browser HTTP cache. Blocking service workers keeps
    # requests on this path and prevents new offline caches from accumulating.
    await ctx.route("**/*", route_request)


async def show_worker_status(page, heading: str, message: str) -> None:
    """Unload the previous site while showing a small, local progress page."""
    content = ("<!doctype html><html><head><meta charset='utf-8'>"
               "<title>Playlist Downloader</title><style>"
               "body{font:18px system-ui;background:#f5f7fa;color:#172033;margin:0;padding:8vh 8vw}"
               "main{max-width:720px;background:white;padding:32px;border-radius:16px}"
               "h1{font-size:28px}p{line-height:1.6}small{color:#596579}"
               "</style></head><body><main><small>Playlist Downloader</small><h1>"
               + html.escape(heading) + "</h1><p>" + html.escape(message) +
               "</p><small>Detailed results are shown in the terminal.</small></main></body></html>")
    await page.goto("data:text/html;charset=utf-8," + urllib.parse.quote(content),
                    wait_until="domcontentloaded", timeout=10000)


async def launch_context(pw, cfg: Config, log: Log):
    flags = [
        "--disable-blink-features=AutomationControlled",
        "--autoplay-policy=user-gesture-required",
        "--start-maximized",
    ]
    order = [cfg.browser] + [b for b in ALLOWED_BROWSERS if b != cfg.browser]
    last: Optional[Exception] = None
    for name in order:
        channel = "msedge" if name == "edge" else "chrome"
        try:
            ctx = await pw.chromium.launch_persistent_context(
                str(BASE / f"browser_profile_{name}"), channel=channel, headless=False, accept_downloads=True,
                no_viewport=True, args=flags, service_workers="block", ignore_default_args=["--enable-automation"])
            await configure_browser_resources(ctx)
            log.info(f"Browser opened ({name}).")
            return ctx
        except Exception as e:  # try the next one
            last = e
    try:
        ctx = await pw.chromium.launch_persistent_context(
            str(BASE / "browser_profile_chromium"), headless=False, accept_downloads=True, no_viewport=True,
            args=flags, service_workers="block", ignore_default_args=["--enable-automation"])
        await configure_browser_resources(ctx)
        log.info("Browser opened (built-in Chromium).")
        return ctx
    except Exception as e:
        last = e
    raise StopAll("I could not open Edge or Chrome. Please install one of them. "
                  "If you still see this, run:  python -m playwright install chromium   "
                  f"(technical detail: {str(last)[:150]})")


async def page_text(page, n: int = 4000) -> str:
    try:
        return await page.evaluate("(n) => document.body ? document.body.innerText.slice(0, n) : ''", n)
    except Exception:
        return ""


async def looks_blocked(page) -> bool:
    url = (getattr(page, "url", "") or "").lower()
    if "/sorry/" in url or "captcha" in url:
        return True
    return bool(BLOCK_RE.search(await page_text(page)))


# "Rate limit exceeded" / "You've reached your daily free limit" (yout.com shows this after 1 free video per day)
LIMIT_RE = re.compile(r"rate limit exceeded|limit exceeded|daily (free )?limit|reached your (daily )?(free )?limit", re.I)
WAIT_RE = re.compile(r"available in\s*:?\s*(?:(\d+):)?(\d{1,2}):(\d{2})", re.I)
# messages that yt-dlp / other tools give when a site refuses too many requests
LIMIT_TEXT_RE = re.compile(
    r"HTTP Error 429|too many requests|rate[- ]?limit|confirm you.?re not a bot|sign in to confirm|captcha", re.I)


def fmt_wait(sec: float) -> str:
    sec = max(0, int(sec))
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}"


def short_error(e: Exception) -> str:
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
    return re.sub(r"\s+", " ", text).strip()[:110] or type(e).__name__


def limit_reason(e: Exception) -> Optional[str]:
    """If an error message means 'too many requests / blocked', returns a short reason, else None."""
    if LIMIT_TEXT_RE.search(str(e)):
        return f"it refused the request ({short_error(e)})"
    return None


async def detect_limit(page, site: str) -> Optional[LimitHit]:
    text = await page_text(page, 20000)
    if not LIMIT_RE.search(text):
        return None
    wait: Optional[int] = None
    w = WAIT_RE.search(text)
    if w:
        wait = int(w.group(1) or 0) * 3600 + int(w.group(2)) * 60 + int(w.group(3))
    message = "daily free limit reached"
    d = re.search(r"free limit of\s*([^.]{1,30})", text, re.I)
    if d:
        message += f" (free limit: {d.group(1).strip()})"
    return LimitHit(site, message, wait)


async def raise_if_blocked(page, site: str) -> None:
    lim = await detect_limit(page, site)  # a "limit exceeded" box also contains the words "rate limit",
    if lim:                               # so it must be recognised first, before the captcha check
        raise lim
    if await looks_blocked(page):
        raise Blocked(site)


async def wait_until_unblocked(page, site: str, log: Log) -> bool:
    log.warn(f"{site} is showing a captcha or asked me to slow down. "
             f"If you see a puzzle in the browser, please solve it. I will wait up to {BLOCK_WAIT_SECONDS // 60} minutes.")
    start = time.time()
    while time.time() - start < BLOCK_WAIT_SECONDS:
        await asyncio.sleep(5)
        if not await looks_blocked(page):
            log.info(f"{site} is OK again. Going on.")
            return True
    return False


async def find(page, candidates: list, site: str, part: str, timeout: int = 15000):
    """Wait for the first of several possible locators. If none shows up: blocked, or layout changed."""
    loc = candidates[0]
    for c in candidates[1:]:
        loc = loc.or_(c)
    try:
        await loc.first.wait_for(state="visible", timeout=timeout)
    except PWTimeout:
        await raise_if_blocked(page, site)
        raise LayoutChanged(site, part)
    return loc.first


async def click_if_visible(loc, wait_ms: int = 1500) -> bool:
    try:
        await loc.first.wait_for(state="visible", timeout=wait_ms)
        await loc.first.click()
        return True
    except Exception:
        return False


async def is_visible(loc, wait_ms: int = 1500) -> bool:
    try:
        await loc.first.wait_for(state="visible", timeout=wait_ms)
        return True
    except Exception:
        return False


async def find_yout_button(page, timeout: float = 25.0):
    """
    Finds the big blue "Format Shift to MP3" button on yout.com.
    IMPORTANT: the page also has the sentence 'By clicking "Format shift" you agree to our Terms'.
    That sentence must NOT be matched, so the text has to be "Format Shift TO <format>".
    The candidates are tried in order (most exact first), not mixed together.
    """
    pattern = re.compile(r"format\s*shift\s*to\s*\w+", re.I)
    candidates = [
        page.get_by_role("button", name=pattern),
        page.locator("button, a, [role='button'], input[type='submit']").filter(has_text=pattern),
        page.get_by_text(re.compile(r"^\s*format\s*shift\s*to\s*\w+\s*$", re.I)),
    ]
    deadline = time.time() + timeout
    while time.time() < deadline:
        for cand in candidates:
            try:
                if await cand.count() and await cand.first.is_visible():
                    return cand.first
            except Exception:
                continue
        await asyncio.sleep(0.5)
    await raise_if_blocked(page, "yout.com")
    raise LayoutChanged("yout.com", 'the blue "Format Shift to MP3" button')


# ----------------------------------------------------------------------------
#  SPOTIFY: LOGIN AND READING PLAYLISTS
# ----------------------------------------------------------------------------
async def spotify_logged_in(page, wait_ms: int = 6000) -> bool:
    if "open.spotify.com" not in page.url:
        return False
    widget = page.get_by_test_id("user-widget-link").or_(page.get_by_test_id("user-widget-avatar"))
    if await is_visible(widget, wait_ms):
        return True
    login_btn = page.get_by_test_id("login-button").or_(page.get_by_role("button", name=re.compile(r"^\s*log in\s*$", re.I)))
    try:
        if await login_btn.first.is_visible():
            return False
        return await page.get_by_test_id("rootlist").count() > 0
    except Exception:
        return False


async def popup_or_same_page(ctx, page, button):
    """Click a button that may open a popup window or may change the same tab."""
    try:
        async with ctx.expect_page(timeout=5000) as info:
            await button.first.click()
        return await info.value
    except PWTimeout:
        return page


async def email_shown_anywhere(page, email: str) -> bool:
    for frame in page.frames:
        try:
            text = await frame.evaluate(
                "() => [...document.querySelectorAll('input')].map(i => i.value).join(' ') + ' ' + "
                "(document.body ? document.body.innerText : '')")
            if email.lower() in text.lower():
                return True
        except Exception:
            continue
    return False


async def spotify_try_google(eng, page, login_url: str) -> bool:
    btn = (page.get_by_test_id("google-login")
           .or_(page.get_by_role("button", name=re.compile(r"google", re.I)))
           .or_(page.get_by_role("link", name=re.compile(r"google", re.I))))
    if not await is_visible(btn, 8000):
        eng.log.info("I do not see a Google button here. Skipping Google.")
        return False
    eng.log.info("Trying 'Continue with Google'...")
    gp = await popup_or_same_page(eng.ctx, page, btn)
    try:
        await gp.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    email = eng.cfg.email
    account = gp.locator(f'[data-identifier="{email}" i], [data-email="{email}" i]')
    if not await is_visible(account, 9000):
        eng.log.info("Your Google email was not offered there, so I skip Google.")
        if gp is not page:
            await gp.close()
        else:
            await page.goto(login_url)
        return False
    await account.first.click()
    await click_if_visible(gp.get_by_role("button", name=re.compile(r"^\s*(continue|allow|yes, continue)\s*$", re.I)), 6000)
    return True


async def spotify_try_apple(eng, page, login_url: str) -> bool:
    btn = (page.get_by_test_id("apple-login")
           .or_(page.get_by_role("button", name=re.compile(r"apple", re.I)))
           .or_(page.get_by_role("link", name=re.compile(r"apple", re.I))))
    if not await is_visible(btn, 8000):
        eng.log.info("I do not see an Apple button here. Skipping Apple.")
        return False
    eng.log.info("Trying 'Continue with Apple'...")
    ap = await popup_or_same_page(eng.ctx, page, btn)
    try:
        await ap.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    await asyncio.sleep(6)  # Apple's sign-in box loads slowly
    if not await email_shown_anywhere(ap, eng.cfg.email):
        eng.log.info("Apple does not show your email there, so I skip Apple.")
        if ap is not page:
            await ap.close()
        else:
            await page.goto(login_url)
        return False
    for frame in ap.frames:
        try:
            go = frame.locator("#sign-in, button[type='submit']").first
            if await go.is_visible():
                await go.click()
                break
        except Exception:
            continue
    return True


async def spotify_try_password(eng, page, login_url: str) -> bool:
    eng.log.info("Trying email and password...")
    user = await find(page, [page.locator("#login-username"), page.locator('input[autocomplete="username"]'),
                             page.get_by_label(re.compile(r"email or username", re.I))],
                      "Spotify", "the email box on the login page")
    await user.fill(eng.cfg.email)
    cont = page.locator("#login-button").or_(page.get_by_role("button", name=re.compile(r"^\s*(continue|log in)\s*$", re.I)))
    await cont.first.click()
    pw_field = page.locator("#login-password, input[type='password']")
    pw_link = (page.get_by_role("button", name=re.compile(r"password", re.I))
               .or_(page.get_by_text(re.compile(r"log in with a password", re.I))))
    try:
        await pw_field.or_(pw_link).first.wait_for(state="visible", timeout=15000)
    except PWTimeout:
        await raise_if_blocked(page, "Spotify")
        raise LayoutChanged("Spotify", "the password step of the login page")
    if not await pw_field.first.is_visible():
        await pw_link.first.click()
    pw = await find(page, [pw_field], "Spotify", "the password box on the login page")
    await pw.fill(eng.cfg.password)
    await page.locator("#login-button").or_(
        page.get_by_role("button", name=re.compile(r"^\s*log in\s*$", re.I))).first.click()
    return True


async def wait_for_login(eng, check, what: str) -> None:
    start, told = time.time(), False
    while time.time() - start < LOGIN_WAIT_SECONDS:
        if await check():
            eng.log.info(f"Logged in to {what}.")
            return
        if not told and time.time() - start > 25:
            eng.log.info("Waiting for you to finish the login in the browser window (captcha, code, etc.). "
                         "I will go on by myself.")
            told = True
        await asyncio.sleep(2)
    raise LoginFailed(f"The login to {what} was not finished in {LOGIN_WAIT_SECONDS // 60} minutes.")


async def login_spotify(eng, page) -> None:
    await page.goto("https://open.spotify.com/", wait_until="domcontentloaded", timeout=60000)
    await click_if_visible(page.locator("#onetrust-accept-btn-handler"), 2500)
    if await spotify_logged_in(page):
        eng.log.info("You are already logged in to Spotify.")
        return
    login_btn = await find(page, [page.get_by_test_id("login-button"),
                                  page.get_by_role("button", name=re.compile(r"^\s*log in\s*$", re.I))],
                           "Spotify", 'the "Log in" button')
    await login_btn.click()
    try:
        await page.wait_for_url(re.compile(r"accounts\.spotify\.com"), timeout=20000)
    except PWTimeout:
        raise LayoutChanged("Spotify", 'the "Log in" button (it did not open the login page)')
    login_url = page.url
    steps = (("Google", spotify_try_google), ("Apple", spotify_try_apple), ("email and password", spotify_try_password))
    for name, fn in steps:
        if page.is_closed():
            break
        if "accounts.spotify.com" not in page.url:
            await page.goto(login_url)
        try:
            if await fn(eng, page, login_url):
                break
        except LayoutChanged as lc:
            await eng.report_layout(lc, page)
        except Blocked:
            break  # a captcha is showing: the person will solve it, then we wait below
        except (PWTimeout, PWError) as e:
            eng.log.warn(f"The {name} login step had a problem ({type(e).__name__}). Trying the next way.")
    await wait_for_login(eng, lambda: spotify_logged_in(page, 2500), "Spotify")


# --- Song rows -------------------------------------------------------------
# IMPORTANT: rows are only taken from the MAIN part of the page (the playlist the
# page is showing). The left "Your Library" list, the right "Now playing / Queue"
# panel and everything else are ignored. Before, the script could accidentally read
# the Queue panel (= the playlist that was playing, e.g. your Hindi playlist) and
# think it was the playlist it had just opened.
SP_ROW_SEL = 'main [data-testid="tracklist-row"], main div[role="row"]:has(a[href^="/track/"])'

JS_SP_ROWS = r"""
() => {
  const SIDE = 'aside, nav, [data-testid="NPV_Panel_OpenDiv"], [data-testid="right-sidebar"], ' +
               '.Root__right-sidebar, #Desktop_LeftSidebar_Id, [data-testid="rootlist"]';
  const main = document.querySelector('main') || document;
  const root = main.querySelector('[data-testid="playlist-tracklist"]') || main.querySelector('[role="grid"]') || main;
  const rows = root.querySelectorAll('[data-testid="tracklist-row"], div[role="row"]:has(a[href^="/track/"])');
  return [...rows].filter(r => !r.closest(SIDE)).map(r => {
    const idx = parseInt((r.closest('[aria-rowindex]') || r).getAttribute('aria-rowindex') || '0', 10);
    const t = r.querySelector('a[data-testid="internal-track-link"]') || r.querySelector('a[href^="/track/"]');
    const title = t ? t.textContent.trim() : '';
    const artists = [...new Set([...r.querySelectorAll('a[href^="/artist/"]')].map(a => a.textContent.trim()).filter(Boolean))];
    const times = (r.innerText.match(/\b\d{1,2}:\d{2}\b/g) || []);
    return {idx, title, artists, duration: times.length ? times[times.length - 1] : ''};
  });
}
"""

# The number of songs is written in the playlist header ("54 songs, 3 hr 10 min").
# The LAST match is used, because a playlist name like "Top 50 songs" comes before it.
JS_EXPECTED_COUNT = r"""
() => {
  const root = document.querySelector('main [data-testid="playlist-page"]') ||
               document.querySelector('[data-testid="playlist-page"]') ||
               document.querySelector('main');
  if (!root) return null;
  const all = [...(root.innerText || '').slice(0, 1500).matchAll(/(\d[\d,\.]*)\s+songs?\b/gi)];
  if (!all.length) return null;
  return parseInt(all[all.length - 1][1].replace(/[,\.]/g, ''), 10);
}
"""

# Keep discovery and scrolling in the SAME library container. A link outside
# main may belong to Now Playing, so "not in main" is not a library selector.
JS_LIBRARY_HELPERS = r"""
const excluded = '[data-testid="NPV_Panel_OpenDiv"], [data-testid="right-sidebar"], .Root__right-sidebar, footer, [data-testid="now-playing-bar"]';
const itemSelector = 'a[href*="/playlist/"], a[href$="/collection/tracks"], [data-uri^="spotify:playlist:"], [data-encore-id="listRow"], [data-testid="library-row"], [role="listitem"], [role="row"], [role="button"][aria-labelledby]';
function libraryRoot() {
  const known = [...document.querySelectorAll('#Desktop_LeftSidebar_Id, [data-testid="rootlist"], [data-testid="your-library"], [aria-label="Your Library" i], .Root__nav-bar')].find(e => !e.closest(excluded) && e.querySelector(itemSelector));
  if (known) return known;
  // Spotify also renders the library with unnamed containers and clickable
  // cards instead of anchors. Locate its heading, then its containing panel.
  const heading = [...document.querySelectorAll('h1,h2,h3,button,span')].find(e =>
    /^your library$/i.test((e.textContent || '').trim()) && !e.closest(excluded));
  for (let e = heading?.parentElement; e && e !== document.body; e = e.parentElement) {
    if (e.querySelector(itemSelector) && !e.querySelector('main') && !e.matches('main')) return e;
  }
  return null;
}
function libraryItems() {
  const root = libraryRoot();
  if (!root) return [];
  return [...root.querySelectorAll(itemSelector)].flatMap(node => {
    if (node.closest(excluded)) return [];
    const link = node.matches('a[href]') ? node : node.querySelector('a[href*="/playlist/"],a[href$="/collection/tracks"]');
    const labelId = node.getAttribute('aria-labelledby') || node.querySelector('[id^="listrow-title-spotify:"]')?.id || '';
    const labelUri = labelId.match(/spotify:(playlist:[A-Za-z0-9]+|collection:tracks)/)?.[0] || '';
    const uri = node.getAttribute('data-uri') || node.querySelector('[data-uri]')?.getAttribute('data-uri') || labelUri;
    const raw = link?.getAttribute('href') || (uri.startsWith('spotify:playlist:') ? '/playlist/' + uri.split(':')[2] : uri === 'spotify:collection:tracks' ? '/collection/tracks' : '');
    let href = '';
    if (raw) {
      const url = new URL(raw, location.origin);
      if (url.origin === location.origin && (/^\/playlist\/[^/]+\/?$/.test(url.pathname) || url.pathname === '/collection/tracks')) href = url.pathname;
    }
    const text = (node.innerText || node.textContent || node.getAttribute('aria-label') || '').trim();
    if (!href && !/\bplaylist\b|liked songs/i.test(text)) return [];
    if (!href && node.querySelector(itemSelector)) return [];
    const titleNode = node.querySelector('[data-encore-id="listRowTitle"]') || document.getElementById(labelId.split(' ')[0]);
    const title = titleNode?.textContent.trim() || text.split('\n').map(t => t.trim()).find(Boolean) || 'Liked Songs';
    return [{node, href, text: title, key: href || title}];
  });
}
function libraryScroller() {
  const root = libraryRoot();
  if (!root) return null;
  const candidates = [root, ...root.querySelectorAll('*')];
  for (let e = root.parentElement; e && e !== document.body && !e.querySelector('main'); e = e.parentElement) candidates.push(e);
  return candidates.find(e => /auto|scroll/.test(getComputedStyle(e).overflowY) && e.scrollHeight > e.clientHeight + 5) || null;
}
"""

JS_SCROLL_LIBRARY = "(reset) => {" + JS_LIBRARY_HELPERS + r"""
  const el = libraryScroller();
  if (!el) return false;
  const before = el.scrollTop;
  if (reset) el.scrollTop = 0;
  else el.scrollTop += Math.max(100, el.clientHeight * 0.65);
  return el.scrollTop !== before;
}
"""

JS_DIAGNOSE = r"""
() => {
  const ids = {}, kinds = {};
  document.querySelectorAll('[data-testid]').forEach(e => { const k = e.getAttribute('data-testid'); ids[k] = (ids[k] || 0) + 1; });
  document.querySelectorAll('a[href]').forEach(a => {
    const m = (a.getAttribute('href') || '').match(/^\/?([a-z-]+)/i);
    const k = m ? m[1] : '(other)'; kinds[k] = (kinds[k] || 0) + 1;
  });
  return {url: location.href, title: document.title, data_testids: ids, link_kinds: kinds};
}
"""

JS_LIBRARY_LINKS = "() => {" + JS_LIBRARY_HELPERS + r"""
  return libraryItems().map(({node, ...item}) => item);
}
"""

JS_CLICK_LIBRARY_ITEM = "(key) => {" + JS_LIBRARY_HELPERS + r"""
  const item = libraryItems().find(i => i.key === key);
  if (!item) return false;
  item.node.click();
  return true;
}
"""

JS_SCROLL_ROWS = r"""
({area, reset}) => {
  const root = document.querySelector(area);
  if (!root) return false;
  let el = root.querySelector('[data-testid="tracklist-row"], [data-testid="track-list-item"], .songs-list-row, [role="row"]') || root;
  while (el && el !== document.body) {
    if (/auto|scroll/.test(getComputedStyle(el).overflowY) && el.scrollHeight > el.clientHeight + 5) {
      const before = el.scrollTop;
      if (reset) el.scrollTop = 0;
      else el.scrollTop += Math.max(100, el.clientHeight * 0.65);
      return el.scrollTop !== before;
    }
    el = el.parentElement;
  }
  return false;
}
"""

# What the page says about itself right now. Three independent sources for the name:
#   h1  = the big title that is drawn on the page (can still be old for a moment)
#   og  = the title Spotify wrote into the page when it was loaded (always the right playlist)
#   tab = the browser tab title
JS_PAGE_STATE = r"""
() => {
  const generic = /^\s*(your library|spotify|home|search|spotify\s*[-\u2013\u2014]\s*web player.*)\s*$/i;
  const main = document.querySelector('main') || document;
  let h1 = '';
  for (const h of main.querySelectorAll('[data-testid="entityTitle"] h1, [data-testid="playlist-page"] h1, h1')) {
    const t = (h.textContent || '').trim();
    if (t && !generic.test(t)) { h1 = t; break; }
  }
  const ogEl = document.querySelector('meta[property="og:title"]');
  let og = ogEl ? (ogEl.getAttribute('content') || '').trim() : '';
  if (generic.test(og)) og = '';
  let tab = '';
  const m = (document.title || '').match(/^(.*?)\s+[-\u2013|]\s+(playlist|spotify)/i);
  if (m && !generic.test(m[1])) tab = m[1].trim();
  return {h1, og, tab, path: location.pathname};
}
"""


async def save_debug(eng, page, tag: str) -> None:
    """Saves a screenshot and a small text file so a wrong/odd page can be examined later."""
    try:
        LAYOUT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = f"{sanitize(tag)}_{datetime.now():%Y%m%d_%H%M%S}"
        try:
            await page.screenshot(path=str(LAYOUT_DIR / f"{stamp}.png"))
        except Exception:
            pass
        try:
            info = await page.evaluate(JS_DIAGNOSE)
            info["page_state"] = await page.evaluate(JS_PAGE_STATE)
            (LAYOUT_DIR / f"{stamp}.txt").write_text(json.dumps(info, indent=1, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        eng.log.info(f"I saved a picture and details of this page in logs/layout_problems ({stamp}).")
    except Exception:
        pass


async def collect_rows(page, rows_js: str, area_selector: str, limit: Optional[int], expected: Optional[int]) -> list[dict]:
    seen: dict = {}
    idle = 0
    await page.evaluate(JS_SCROLL_ROWS, {"area": area_selector, "reset": True})
    await page.wait_for_timeout(500)
    for _ in range(500):
        rows = await page.evaluate(rows_js)
        before = len(seen)
        for r in rows:
            if not r.get("title"):
                continue
            key = (r.get("idx") or 0, r["title"], tuple(r.get("artists", [])))
            seen.setdefault(key, r)
        if limit and len(seen) >= limit:
            break
        if expected and len(seen) >= expected:
            break
        moved = await page.evaluate(JS_SCROLL_ROWS, {"area": area_selector, "reset": False})
        idle = idle + 1 if len(seen) == before and not moved else 0
        if idle >= 8:
            break
        await page.wait_for_timeout(450)
    ordered = sorted(seen.values(), key=lambda r: r.get("idx") or 0)
    if expected:
        ordered = ordered[:expected]
    if limit:
        ordered = ordered[:limit]
    return ordered


def rows_to_songs(rows: list[dict]) -> list[dict]:
    return [{"title": r["title"], "artists": r.get("artists") or [], "duration": parse_duration(r.get("duration"))}
            for r in rows]


def rows_signature(rows: list[dict]) -> tuple:
    return tuple(simple(r["title"]) + "|" + simple(",".join(r.get("artists") or [])) for r in rows)


async def read_spotify_playlist(eng, page, href: str, fresh: bool = False) -> Optional[tuple[str, list[dict]]]:
    """
    Opens ONE playlist with a clean page load and reads its songs.
    Returns (name, rows)  - rows can be empty for an empty playlist -
    or None if Spotify did not really show the playlist that was asked for.
    """
    if fresh:  # start from a blank page so nothing from the page before can stay behind
        try:
            await page.goto("about:blank", timeout=15000)
        except Exception:
            pass
    await page.goto("https://open.spotify.com" + href, wait_until="domcontentloaded", timeout=60000)

    want = href.rstrip("/")
    state: dict = {}
    for _ in range(60):  # up to ~30 seconds for the page to settle
        try:
            state = await page.evaluate(JS_PAGE_STATE) or {}
        except Exception:  # the page is still navigating
            state = {}
        on_right_url = (state.get("path") or "").rstrip("/") == want
        if on_right_url and state.get("h1"):
            og = state.get("og") or ""
            # the drawn title must agree with the title Spotify wrote when loading the page
            if href == "/collection/tracks" or not og or simple(og) == simple(state["h1"]):
                break
        await page.wait_for_timeout(500)

    if (state.get("path") or "").rstrip("/") != want:
        eng.log.warn(f"Spotify did not open the page I asked for ({href}). It showed "
                     f"{state.get('path') or 'something else'}. Skipping this one.")
        await save_debug(eng, page, "spotify_wrong_page")
        return None

    if href == "/collection/tracks":
        name = "Liked Songs"
    else:
        name = state.get("h1") or state.get("og") or state.get("tab") or ""
    # Spotify occasionally serves a transient error page at the correct URL.
    # Do not mistake its heading for a playlist name (or create a folder for it).
    for _ in range(2):
        if simple(name) not in {"something went wrong", "spotify", "error"}:
            break
        eng.log.warn(f'Spotify showed a temporary error while opening "{name}". Retrying the playlist.')
        await page.wait_for_timeout(1500)
        try:
            await page.reload(wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        for _ in range(30):
            try:
                state = await page.evaluate(JS_PAGE_STATE) or {}
            except Exception:
                state = {}
            if (state.get("path") or "").rstrip("/") == want and state.get("h1"):
                break
            await page.wait_for_timeout(500)
        name = state.get("h1") or state.get("og") or state.get("tab") or ""
    if simple(name) in {"something went wrong", "spotify", "error"}:
        eng.log.warn(f'Skipping the Spotify error page for {href}; it is not a playlist.')
        return None
    if not name:
        raise LayoutChanged("Spotify", "the title of a playlist page")

    try:
        await page.locator(SP_ROW_SEL).first.wait_for(state="visible", timeout=15000)
    except PWTimeout:
        visible_text = simple(await page_text(page, 2500))
        if "something went wrong" in visible_text:
            eng.log.warn(f'Spotify failed to load "{name}". Refreshing once before skipping it.')
            try:
                await page.reload(wait_until="domcontentloaded", timeout=60000)
                await page.locator(SP_ROW_SEL).first.wait_for(state="visible", timeout=20000)
            except Exception:
                eng.log.warn(f'Skipping the temporary error page for "{name}"; no empty playlist folder will be made.')
                return None
        else:
            eng.log.info(f'"{name}" looks empty. Skipping it.')
            return name, []

    await page.wait_for_timeout(800)  # let the list finish drawing
    expected = await page.evaluate(JS_EXPECTED_COUNT)
    rows = await collect_rows(page, JS_SP_ROWS, '[data-testid="playlist-page"], main', eng.args.limit, expected)
    if expected and not eng.args.limit and len(rows) < expected:
        eng.log.warn(f'"{name}" has {expected} songs but I could only read {len(rows)}. Some songs may be missing. '
                     f"Running me again will pick up the rest.")
    return name, rows


async def discover_spotify_playlists(eng, page) -> list[dict]:
    await page.goto("https://open.spotify.com/", wait_until="domcontentloaded", timeout=60000)
    await click_if_visible(page.locator("#onetrust-accept-btn-handler"), 1500)
    await click_if_visible(page.locator('[data-testid="language-selection-modal"] [data-testid="close-button"]'), 500)
    for _ in range(60):
        if await page.evaluate(JS_LIBRARY_LINKS):
            break
        await page.wait_for_timeout(500)
    await page.evaluate(JS_SCROLL_LIBRARY, True)
    await page.wait_for_timeout(500)
    found: dict[str, dict] = {}
    idle = 0
    for _ in range(500):
        before = len(found)
        for item in await page.evaluate(JS_LIBRARY_LINKS):
            found.setdefault(item["key"], item)
        moved = await page.evaluate(JS_SCROLL_LIBRARY, False)
        idle = idle + 1 if len(found) == before and not moved else 0
        if idle >= 8:
            break
        await page.wait_for_timeout(500)
    else:
        eng.log.warn("Library scrolling reached its safety limit; some playlists may be missing.")
    if not found:
        await save_debug(eng, page, "spotify_library")
        raise LayoutChanged("Spotify", "the playlists inside Your Library (not the Now Playing panel)")
    links = list(found.values())
    eng.log.info(f"I found {len(links)} playlists in your Spotify library: " +
                 ", ".join(item["text"] for item in links))
    if len(links) < 2:
        eng.log.warn("Only one library playlist was visible. Check that the library is expanded and its search is clear.")
        await save_debug(eng, page, "spotify_library")
    return links


async def spotify_playlist_href(page, item: dict) -> str:
    if item["href"]:
        return item["href"]
    # Some library cards have no anchor/href. Find the card again after the
    # virtual list has scrolled, click it, and use the resulting playlist URL.
    await page.goto("https://open.spotify.com/", wait_until="domcontentloaded", timeout=60000)
    for _ in range(60):
        if await page.evaluate(JS_LIBRARY_LINKS):
            break
        await page.wait_for_timeout(500)
    await page.evaluate(JS_SCROLL_LIBRARY, True)
    await page.wait_for_timeout(500)
    idle = 0
    for _ in range(500):
        if await page.evaluate(JS_CLICK_LIBRARY_ITEM, item["key"]):
            await page.wait_for_url(re.compile(r"https://open\.spotify\.com/(playlist/[^/?]+|collection/tracks)(?:[/?].*)?$"), timeout=15000)
            return urllib.parse.urlparse(page.url).path
        moved = await page.evaluate(JS_SCROLL_LIBRARY, False)
        idle = 0 if moved else idle + 1
        if idle >= 8:
            break
        await page.wait_for_timeout(500)
    raise LayoutChanged("Spotify", f'the library card "{item["text"]}"')


async def read_spotify(eng, page) -> AsyncIterator[tuple[str, list[dict]]]:
    links = await discover_spotify_playlists(eng, page)
    seen_sigs: dict[tuple, str] = {}
    for number, item in enumerate(links, 1):
        if eng.stop:
            break
        text = item["text"]
        if eng.args.playlist and text and eng.args.playlist.lower() not in text.lower():
            continue
        eng.log.info(f'Opening playlist {number}/{len(links)}: "{text}".')
        try:
            href = await spotify_playlist_href(page, item)
            res = await read_spotify_playlist(eng, page, href)
            if res is None:
                continue
            name, rows = res
            if eng.args.playlist and eng.args.playlist.lower() not in name.lower():
                continue
            sig = rows_signature(rows)
            if rows and sig in seen_sigs:
                eng.log.warn(f'"{name}" shows the same songs as "{seen_sigs[sig]}". Checking with a fresh page...')
                again = await read_spotify_playlist(eng, page, href, fresh=True)
                if again is not None:
                    name, rows = again
                    sig = rows_signature(rows)
                if rows and sig in seen_sigs:
                    await save_debug(eng, page, "spotify_same_songs")
            if rows:
                seen_sigs.setdefault(sig, name)
        except LayoutChanged as lc:
            await eng.report_layout(lc, page)
            eng.log.warn(f'Could not read "{text}". Moving to the next playlist.')
            continue
        except (PWTimeout, PWError) as e:
            eng.log.warn(f'Could not open/read "{text}" ({type(e).__name__}). Moving to the next playlist.')
            await save_debug(eng, page, "spotify_playlist_failed")
            continue
        eng.log.info(f'Read "{name}": {len(rows)} songs.')
        # The caller completes this playlist's downloads before requesting
        # the next item from this asynchronous iterator.
        yield name, rows_to_songs(rows)


# ----------------------------------------------------------------------------
#  APPLE MUSIC: LOGIN AND READING PLAYLISTS
# ----------------------------------------------------------------------------
async def apple_logged_in(page, wait_ms: int = 8000) -> bool:
    if "music.apple.com" not in page.url:
        return False
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    sign_in = page.get_by_role("button", name=re.compile(r"^\s*sign in\s*$", re.I))
    return not await is_visible(sign_in, wait_ms)


async def login_apple(eng, page) -> None:
    await page.goto("https://music.apple.com/library/playlists", wait_until="domcontentloaded", timeout=60000)
    if await apple_logged_in(page):
        eng.log.info("You are already logged in to Apple Music.")
        return
    btn = await find(page, [page.get_by_role("button", name=re.compile(r"^\s*sign in\s*$", re.I))],
                     "Apple Music", 'the "Sign In" button')
    await btn.click()
    frame = page.frame_locator('iframe[src*="idmsa.apple.com"], iframe#aid-auth-widget-iFrame, iframe[title*="sign" i]')
    email_box = frame.locator("#account_name_text_field, input[autocomplete='username']").first
    try:
        await email_box.wait_for(state="visible", timeout=20000)
    except PWTimeout:
        raise LayoutChanged("Apple Music", "the sign-in box")
    await email_box.fill(eng.cfg.email)
    await click_if_visible(frame.locator("#remember-me"), 1000)
    await email_box.press("Enter")
    pw_box = frame.locator("#password_text_field, input[type='password']").first
    try:
        await pw_box.wait_for(state="visible", timeout=20000)
        await pw_box.fill(eng.cfg.password)
        await pw_box.press("Enter")
    except PWTimeout:
        eng.log.info("I could not find the password box. Please finish the login yourself in the browser.")
    await click_if_visible(frame.get_by_role("button", name=re.compile(r"^\s*trust\s*$", re.I)), 8000)
    await wait_for_login(eng, lambda: apple_logged_in(page, 3000), "Apple Music")


JS_APPLE_ROWS = r"""
() => {
  const rows = [...document.querySelectorAll('[data-testid="track-list-item"], div.songs-list-row')];
  return rows.map(r => {
    const t = r.querySelector('[data-testid="track-title"], .songs-list-row__song-name');
    const by = r.querySelector('[data-testid="track-title-by-line"], .songs-list-row__by-line');
    let artists = by ? [...by.querySelectorAll('a')].map(a => a.textContent.trim()).filter(Boolean) : [];
    if (!artists.length && by) artists = by.textContent.split(/,|&/).map(s => s.trim()).filter(Boolean);
    const d = r.querySelector('[data-testid="track-duration"], time, .songs-list-row__length');
    let duration = d ? d.textContent.trim() : '';
    if (!/^\d{1,2}:\d{2}$/.test(duration)) {
      const m = (r.innerText.match(/\b\d{1,2}:\d{2}\b/g) || []);
      duration = m.length ? m[m.length - 1] : '';
    }
    return {idx: 0, title: t ? t.textContent.trim() : '', artists, duration};
  });
}
"""

JS_APPLE_LINKS = r"""
() => [...document.querySelectorAll('a[href*="/library/playlist/"]')].map(a => ({
  href: a.href,
  text: (a.getAttribute('aria-label') || a.textContent || '').trim()
}))
"""


async def read_apple(eng, page) -> AsyncIterator[tuple[str, list[dict]]]:
    await page.goto("https://music.apple.com/library/playlists", wait_until="domcontentloaded", timeout=60000)
    await find(page, [page.locator('a[href*="/library/playlist/"]')], "Apple Music", "the list of your playlists", 30000)
    links: dict[str, str] = {}
    idle = 0
    for _ in range(80):
        before = len(links)
        for item in await page.evaluate(JS_APPLE_LINKS):
            links.setdefault(item["href"], item["text"])
        idle = idle + 1 if len(links) == before else 0
        if idle >= 4:
            break
        await page.mouse.move(700, 450)
        await page.mouse.wheel(0, 900)
        await page.wait_for_timeout(500)
    eng.log.info(f"I found {len(links)} playlists in your Apple Music library.")

    for href, text in links.items():
        if eng.stop:
            break
        if eng.args.playlist and eng.args.playlist.lower() not in text.lower():
            continue
        try:
            await page.goto(href, wait_until="domcontentloaded", timeout=60000)
            try:
                name = (await page.locator("h1").first.inner_text(timeout=15000)).strip()
            except PWTimeout:
                name = text.split("\n")[0].strip() or "Apple Music playlist"
            try:
                await page.locator('[data-testid="track-list-item"], div.songs-list-row').first.wait_for(state="visible", timeout=15000)
            except PWTimeout:
                eng.log.info(f'"{name}" looks empty (or its song list looks different). Skipping it.')
                continue
            rows = await collect_rows(page, JS_APPLE_ROWS, "main", eng.args.limit, None)
        except (PWTimeout, PWError) as e:
            eng.log.warn(f'Could not read "{text}" ({type(e).__name__}). Moving to the next playlist.')
            await save_debug(eng, page, "apple_playlist_failed")
            continue
        eng.log.info(f'Read "{name}": {len(rows)} songs.')
        yield name, rows_to_songs(rows)


# ----------------------------------------------------------------------------
#  YOUTUBE SEARCH
# ----------------------------------------------------------------------------
JS_YT_RESULTS = r"""
(max) => {
  const out = [], seen = new Set();
  const text = value => value?.simpleText || (value?.runs || []).map(r => r.text || '').join('');
  // The result data includes durations before thumbnails/badges finish loading.
  function visit(value) {
    if (!value || typeof value !== 'object' || out.length >= max) return;
    const v = value.videoRenderer;
    if (v?.videoId && !seen.has(v.videoId)) {
      seen.add(v.videoId);
      out.push({id:v.videoId, title:text(v.title),
        channel:text(v.ownerText || v.longBylineText || v.shortBylineText), duration:text(v.lengthText),
        channel_is_verified:(v.ownerBadges || []).some(b => /verified/i.test(JSON.stringify(b))),
        description:text(v.descriptionSnippet) || (v.detailedMetadataSnippets || []).map(s=>text(s.snippetText)).join(' ')});
    }
    for (const child of Object.values(value)) visit(child);
  }
  visit(window.ytInitialData);
  for (const it of document.querySelectorAll('ytd-video-renderer, yt-lockup-view-model')) {
    if (out.length >= max) break;
    const a = it.querySelector('a[href*="/watch?v="]');
    if (!a) continue;
    const m = (a.getAttribute('href') || '').match(/[?&]v=([\w-]{11})/);
    if (!m || seen.has(m[1])) continue;
    seen.add(m[1]);
    let title = '';
    const t = it.querySelector('#video-title, a.yt-lockup-metadata-view-model__title, h3 a, h3');
    if (t) title = (t.getAttribute('title') || t.textContent || t.getAttribute('aria-label') || '').trim();
    if (!title) title = (a.getAttribute('title') || a.textContent || '').trim();
    let channel = '';
    const c = it.querySelector('ytd-channel-name a, #channel-name a, a[href^="/@"], a[href^="/channel/"], a[href^="/c/"]');
    if (c) channel = c.textContent.trim();
    let dur = '';
    for (const el of it.querySelectorAll('span, div, badge-shape')) {
      if (el.children.length === 0) {
        const tx = (el.textContent || '').trim();
        if (/^\d{1,2}(:\d{2}){1,2}$/.test(tx)) { dur = tx; break; }
      }
    }
    out.push({id: m[1], title, channel, duration: dur, description:it.querySelector('.metadata-snippet-text')?.textContent || ''});
  }
  return out;
}
"""


async def youtube_search_browser(page, query: str, max_results: int = 8) -> list[dict]:
    url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query)
    await page.goto(url, wait_until="domcontentloaded", timeout=45000)
    for name in (r"reject all", r"accept all", r"i agree"):
        if await click_if_visible(page.get_by_role("button", name=re.compile(name, re.I)), 800):
            break
    try:
        await page.locator("ytd-video-renderer, yt-lockup-view-model").first.wait_for(state="visible", timeout=15000)
    except PWTimeout:
        text = (await page_text(page, 1500)).lower()
        if "no results" in text:
            return []
        await raise_if_blocked(page, "YouTube")
        raise LayoutChanged("YouTube", "the list of search results")
    return await page.evaluate(JS_YT_RESULTS, max_results)


async def youtube_details_browser(page, vid: str) -> dict:
    await page.goto(f"https://www.youtube.com/watch?v={vid}", wait_until="domcontentloaded", timeout=45000)
    for _ in range(30):
        details = await page.evaluate("""(id) => {
          const v = window.ytInitialPlayerResponse?.videoDetails;
          if (!v || v.videoId !== id) return null;
          document.querySelectorAll('video').forEach(video => video.pause());
          return {id:v.videoId,title:v.title,channel:v.author,duration:Number(v.lengthSeconds) || null,
                  description:v.shortDescription || '', live_status:v.isLiveContent ? 'was_live' : null};
        }""", vid)
        if details:
            return details
        await page.wait_for_timeout(500)
    await raise_if_blocked(page, "YouTube")
    raise DownloadFailed("YouTube did not provide the video's title, credits and duration.")


def ytdlp_options() -> dict:
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 20,
            "retries": 1, "extractor_retries": 1, "fragment_retries": 1,
            "source_address": "0.0.0.0"}  # IPv6 connections stall on this PC; IPv4 works.
    if shutil.which("node"):
        opts["js_runtimes"] = {"node": {}}
    return opts


def ytdlp_search(query: str, n: int = 8) -> list[dict]:
    import yt_dlp

    opts = {**ytdlp_options(), "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{n}:{query}", download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        if e and e.get("id"):
            out.append({"id": e["id"], "title": e.get("title") or "",
                        "channel": e.get("channel") or e.get("uploader") or "", "duration": e.get("duration"),
                        "description": e.get("description") or "", "artists": e.get("artists") or [],
                        "channel_is_verified": e.get("channel_is_verified", False),
                        "live_status": e.get("live_status")})
    return out


def ytdlp_details(vid: str) -> dict:
    import yt_dlp
    with yt_dlp.YoutubeDL({**ytdlp_options(), "skip_download": True, "noplaylist": True,
                           "ignore_no_formats_error": True}) as ydl:
        source = vid if vid.startswith("http") else f"https://www.youtube.com/watch?v={vid}"
        info = ydl.extract_info(source, download=False) or {}
    return {"id": vid, "title": info.get("title") or "", "channel": info.get("channel") or info.get("uploader") or "",
            "duration": info.get("duration"), "description": info.get("description") or "",
            "artists": info.get("artists") or [], "artist": info.get("artist") or "",
            "track": info.get("track") or "", "live_status": info.get("live_status")}


def ytdlp_search_soundcloud(query: str, n: int = 8) -> list[dict]:
    import yt_dlp

    opts = {**ytdlp_options(), "extract_flat": True, "skip_download": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"scsearch{n}:{query}", download=False)
    out = []
    for e in (info or {}).get("entries") or []:
        # yt-dlp's flat SoundCloud result exposes an API URL first. The public
        # track page is the reliable URL for playback/download extraction.
        url = (e or {}).get("webpage_url") or (e or {}).get("url") or ""
        if e and url.startswith("http"):
            out.append({"id": url, "title": e.get("title") or "",
                        "channel": e.get("uploader") or e.get("channel") or "", "duration": e.get("duration")})
    return out


def ytdlp_download(source: str, out_dir: Path, stem: str) -> Path:
    """source = a YouTube video id OR a full link (for example a SoundCloud link)."""
    import yt_dlp

    url = source if source.startswith("http") else f"https://www.youtube.com/watch?v={source}"

    opts = {
        **ytdlp_options(),
        "format": "bestaudio/best", "outtmpl": str(out_dir / (stem + ".%(ext)s")), "noplaylist": True,
        "quiet": True, "no_warnings": True,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"}],
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    p = out_dir / (stem + ".mp3")
    if not p.exists() or p.stat().st_size < 30_000:
        raise DownloadFailed("yt-dlp finished but the MP3 file is missing or too small.")
    return p


# ----------------------------------------------------------------------------
#  STATS AND SUMMARY
# ----------------------------------------------------------------------------
@dataclass
class Stats:
    done: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    limits: list[str] = field(default_factory=list)
    layout: dict = field(default_factory=dict)


def show_summary(stats: Stats, log: Log) -> None:
    lines = [
        (Color.GREEN, "✔", "Downloaded OK", len(stats.done), "Saved in your playlist folders."),
        (Color.BLUE, "⏭", "Already had them (skipped)", len(stats.skipped), "Nothing to do for these."),
        (Color.YELLOW, "❓", "Not sure which song", len(stats.unmatched),
         "Open logs/unmatched_songs.csv, type 1, 2 or 3 under 'Your choice', then run:  python playlist_downloader.py --retry"),
        (Color.RED, "✘", "Failed", len(stats.failed),
         "See logs/failed_downloads.csv. Run the script again and I will retry them."),
        (Color.RED, "⛔", "Site limits or blocks", len(stats.limits),
         "A website said 'limit exceeded' or refused me. I switched to other sources. See the ⛔ lines above."),
        (Color.PURPLE, "🛠", "Website looked different", sum(stats.layout.values()),
         "See the pictures in logs/layout_problems. This part of the script needs an update."),
    ]
    print("\n" + "=" * 70)
    print(f"{Color.BOLD}  FINAL SUMMARY{Color.END}")
    print("=" * 70)
    for color, sym, label, count, hint in lines:
        shown = color if count else Color.GREY
        print(f"{shown}  {sym}  {label:<30} {count:>5}{Color.END}")
        if count:
            print(f"{Color.GREY}       {hint}{Color.END}")
    for (site, part), n in stats.layout.items():
        print(f"{Color.PURPLE}       - {site}: could not find {part} ({n}x){Color.END}")
    print("=" * 70 + "\n")

    log.f.write("\n--- FINAL SUMMARY ---\n")
    for _, sym, label, count, _ in lines:
        log.f.write(f"{sym} {label}: {count}\n")
    for (site, part), n in stats.layout.items():
        log.f.write(f"🛠 {site}: could not find {part} ({n}x)\n")
    log.f.flush()
    write_summary_html(stats, lines)


def write_summary_html(stats: Stats, lines: list) -> None:
    css_colors = {Color.GREEN: "#1b8a3a", Color.BLUE: "#1f6fd1", Color.YELLOW: "#b8860b",
                  Color.RED: "#c62828", Color.PURPLE: "#7b2fb5"}
    lists = {"Downloaded OK": stats.done, "Already had them (skipped)": stats.skipped,
             "Not sure which song": stats.unmatched, "Failed": [f"{n} - {why}" for n, why in stats.failed],
             "Site limits or blocks": stats.limits,
             "Website looked different": [f"{s}: could not find {p} ({n}x)" for (s, p), n in stats.layout.items()]}
    cards = []
    for color, sym, label, count, hint in lines:
        items = "".join(f"<li>{html.escape(x)}</li>" for x in lists.get(label, []))
        cards.append(f'<div class="card" style="border-color:{css_colors[color]}"><h2 style="color:{css_colors[color]}">'
                     f"{sym} {html.escape(label)}: {count}</h2><p>{html.escape(hint)}</p>"
                     f"<ul>{items}</ul></div>")
    page = ("<!doctype html><meta charset='utf-8'><title>Playlist Downloader - Summary</title>"
            "<style>body{font-family:Segoe UI,Arial,sans-serif;max-width:820px;margin:30px auto;padding:0 16px;"
            "background:#fafafa;color:#222}.card{background:#fff;border-left:8px solid;border-radius:8px;"
            "padding:6px 18px;margin:14px 0;box-shadow:0 1px 4px #0002}h2{margin:10px 0 4px}p{color:#555}"
            "li{margin:3px 0}</style>"
            f"<h1>Summary of the run - {datetime.now():%d %b %Y, %H:%M}</h1>" + "".join(cards))
    SUMMARY_HTML.write_text(page, encoding="utf-8")


# ----------------------------------------------------------------------------
#  THE ENGINE
# ----------------------------------------------------------------------------
class Engine:
    def __init__(self, cfg: Config, args, log: Log, can_ytdlp: bool) -> None:
        self.cfg, self.args, self.log = cfg, args, log
        self.can_ytdlp = can_ytdlp
        self.ctx = None
        self.guard = False  # closes ad popups once downloads begin
        self.worker_pages: set = set()
        self.stop = False
        self.stats = Stats()
        self.progress = Progress()
        self.unmatched_csv = CsvLog(UNMATCHED_CSV, UNMATCHED_COLUMNS)
        self.failed_csv = CsvLog(FAILED_CSV, FAILED_COLUMNS)
        if cfg.output == "downloads":
            self.out_root = Path.home() / "Downloads" / "song"  # C:\Users\<you>\Downloads\song\<playlist>\
        elif Path(cfg.output).is_absolute():
            self.out_root = Path(cfg.output)
        else:
            self.out_root = BASE / cfg.output
        self.folder_of: dict[str, Path] = {}
        self.index: dict[str, dict[str, Path]] = {}  # playlist folder name (lowercase) -> {song name -> file}
        self.streak: dict[str, int] = {}
        self.disabled: set[str] = set()
        self.limited: dict[str, float] = {}  # website -> time (seconds) when it can be used again
        self.saved_limits = SiteLimits()
        self.search_cache: dict[tuple, list[Candidate]] = {}

    # ---- browser events -------------------------------------------------
    async def on_new_page(self, p) -> None:
        if self.guard and p not in self.worker_pages:
            try:
                await p.close()
            except Exception:
                pass

    # ---- website layout problems ----------------------------------------
    async def report_layout(self, lc: LayoutChanged, page) -> None:
        key = (lc.site, lc.part)
        self.stats.layout[key] = self.stats.layout.get(key, 0) + 1
        self.streak[lc.site] = self.streak.get(lc.site, 0) + 1
        shot = ""
        try:
            LAYOUT_DIR.mkdir(parents=True, exist_ok=True)
            name = f"{sanitize(lc.site)}_{datetime.now():%Y%m%d_%H%M%S}.png"
            await getattr(page, "page", page).screenshot(path=str(LAYOUT_DIR / name))
            shot = name
        except Exception:
            pass
        try:  # a small text file that tells which parts the page really has (helps fixing the script)
            info = await getattr(page, "page", page).evaluate(JS_DIAGNOSE)
            info["looking_for"] = lc.part
            (LAYOUT_DIR / (f"{sanitize(lc.site)}_{datetime.now():%Y%m%d_%H%M%S}.txt")).write_text(
                json.dumps(info, indent=1, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
        extra = f" A picture of the page is saved in logs/layout_problems/{shot}." if shot else ""
        self.log.site(f"{lc.site} looks different now. I could not find {lc.part}. "
                      f"The website design probably changed, so this part of the script needs an update.{extra}")
        if self.streak[lc.site] >= 3 and lc.site not in self.disabled and lc.site not in ("Spotify", "Apple Music"):
            self.disabled.add(lc.site)
            self.log.site(f"I will stop using {lc.site} for the rest of this run because it failed 3 times in a row.")

    def site_ok(self, site: str) -> None:
        self.streak[site] = 0

    # ---- building the song list -----------------------------------------
    def build_master(self, data: list[tuple[str, list[dict]]]) -> list[Song]:
        songs: dict[str, Song] = {}
        used = {folder.name.lower() for folder in self.folder_of.values()}
        for name, raws in data:
            folder = sanitize(name)
            base, n = folder, 2
            while folder.lower() in used:
                folder, n = f"{base} ({n})", n + 1
            used.add(folder.lower())
            self.folder_of[name] = self.out_root / folder
            for r in raws:
                s = Song(r["title"], r["artists"], r["duration"])
                existing = songs.setdefault(s.key, s)
                if name not in existing.playlists:
                    existing.playlists.append(name)
        return list(songs.values())

    def build_from_songs(self, songs: list[Song]) -> None:
        for s in songs:
            for p in s.playlists:
                if p not in self.folder_of:
                    self.folder_of[p] = self.out_root / sanitize(p)

    # ---- checking what is already on disk ---------------------------------
    def scan_existing(self) -> None:
        """Looks into the song folder and every playlist folder in it, and remembers which songs are there."""
        self.index = {}
        if not self.out_root.exists():
            self.log.info(f'The folder {self.out_root} does not exist yet, so everything will be new.')
            return
        songs_found = 0
        for folder in sorted(self.out_root.iterdir()):
            if not folder.is_dir():
                continue
            files: dict[str, Path] = {}
            try:
                for f in folder.glob("*.mp3"):
                    if good_file(f):
                        files[simple(f.stem)] = f
            except OSError:
                continue
            self.index[folder.name.lower()] = files
            songs_found += len(files)
        self.log.info(f'Checked {self.out_root}: {len(self.index)} playlist folders with '
                      f"{songs_found} songs already saved.")

    def find_existing(self, folder: Path, song: Song) -> Optional[Path]:
        """The saved file of this song inside this playlist folder (None if missing, deleted or broken)."""
        files = self.index.get(folder.name.lower())
        if not files:
            return None
        p = files.get(simple(Path(song.filename).stem))
        return p if p and good_file(p) else None

    def find_anywhere(self, song: Song) -> Optional[Path]:
        """The saved file of this song in ANY playlist folder (so it can be copied instead of downloaded again)."""
        key = simple(Path(song.filename).stem)
        for files in self.index.values():
            p = files.get(key)
            if p and good_file(p):
                return p
        return None

    def note_file(self, folder: Path, song: Song, path: Path) -> None:
        self.index.setdefault(folder.name.lower(), {})[simple(Path(song.filename).stem)] = path

    def plan_downloads(self, songs: list[Song]) -> list[Song]:
        """
        Decides what really has to be downloaded:
          - song already in all its playlist folders        -> skipped
          - song missing in some folders but saved somewhere -> copied (no download)
          - song saved nowhere (new, or deleted)             -> goes to the download list
        """
        todo: list[Song] = []
        already = copied = 0
        for song in songs:
            fname = song.filename
            folders = [self.folder_of[p] for p in song.playlists]
            found = {f: self.find_existing(f, song) for f in folders}
            missing = [f for f, p in found.items() if p is None]
            if not missing:
                already += 1
                self.stats.skipped.append(song.pretty)
                self.unmatched_csv.remove(song.key)
                self.failed_csv.remove(song.key)
                continue
            source = next((p for p in found.values() if p), None) or self.find_anywhere(song)
            if source:
                try:
                    for f in missing:
                        f.mkdir(parents=True, exist_ok=True)
                        target = f / fname
                        if shutil.disk_usage(f).free < 250_000_000 + source.stat().st_size:
                            raise StopAll("Disk space is low. Stopping before copying more songs; saved songs are safe.")
                        shutil.copy2(source, target)
                        self.note_file(f, song, target)
                    copied += 1
                    self.stats.skipped.append(song.pretty)
                    self.unmatched_csv.remove(song.key)
                    self.failed_csv.remove(song.key)
                    self.log.skip(f"{song.pretty}. I already had it, so I copied it into: "
                                  f"{', '.join(f.name for f in missing)}.")
                    continue
                except OSError:
                    pass  # copy did not work: download it instead
            todo.append(song)
        self.log.info(f"Folder check: {already} songs already in place, {copied} copied from another playlist folder, "
                      f"{len(todo)} still to download.")
        return todo

    # ---- recording results ----------------------------------------------
    def record_unmatched(self, song: Song, cands: list[Candidate]) -> None:
        what = ("YouTube showed me no results for this song." if not cands else
                "No candidate passed the title, artist, version and duration checks. " + cands[0].reason)
        row = {COL_SONG: song.title, COL_ARTIST: song.artist_text, COL_PLAYLIST: "; ".join(song.playlists),
               COL_DURATION: song.duration if song.duration is not None else "", COL_WHAT: what}
        for i, col in enumerate(COL_OPTIONS):
            row[col] = cands[i].describe() if i < len(cands) else ""
        row[COL_CHOICE] = ""
        self.unmatched_csv.add(row)
        self.progress.set(song.key, "unmatched")
        self.stats.unmatched.append(song.pretty)
        self.log.unsure(f"No confident match for {song.pretty}. {what}")

    def record_failed(self, song: Song, vid: Optional[str], reason: str) -> None:
        self.failed_csv.add({COL_SONG: song.title, COL_ARTIST: song.artist_text, COL_PLAYLIST: "; ".join(song.playlists),
                             COL_DURATION: song.duration if song.duration is not None else "",
                             COL_WHAT: reason, "YouTube link": f"https://www.youtube.com/watch?v={vid}" if vid else ""})
        self.progress.set(song.key, "failed")
        self.stats.failed.append((song.pretty, reason))
        self.log.fail(f"{song.pretty}. {reason}")

    # ---- website limits ("limit exceeded", "too many requests") ---------
    def is_limited(self, site: str) -> bool:
        return self.limited.get(site, 0) > time.time()

    def note_limit(self, site: str, message: str, wait_seconds: Optional[int] = None) -> None:
        """Writes a clear line in the terminal EVERY time a website says 'limit reached' and pauses that website."""
        now = time.time()
        first = not self.is_limited(site)
        until = now + (wait_seconds if wait_seconds else 600)
        self.limited[site] = max(self.limited.get(site, 0), until)
        if wait_seconds:
            self.saved_limits.set(site, until, message)  # remembered for the next run too
            text = (f"{site}: {message}. It is free again in {fmt_wait(wait_seconds)} "
                    f"(about {datetime.fromtimestamp(until):%H:%M}). I will use other sources until then.")
        else:
            text = f"{site}: {message}. I will not use it for the next 10 minutes and will use other sources."
        self.log.limit(text)
        if first:
            self.stats.limits.append(text)

    def load_saved_limits(self) -> None:
        now = time.time()
        for site, info in self.saved_limits.data.items():
            until = float(info.get("until", 0) or 0)
            if until > now:
                self.limited[site] = until
                text = (f"{site}: {info.get('message', 'limit reached')} (from an earlier run). It is free again in "
                        f"{fmt_wait(until - now)} (about {datetime.fromtimestamp(until):%H:%M}). "
                        f"I will use other sources until then.")
                self.log.limit(text)
                self.stats.limits.append(text)

    async def soundcloud_download(self, song: Song, tmp: Path, stem: str) -> Path:
        raws = await asyncio.to_thread(ytdlp_search_soundcloud, song.search_query)
        good = [c for c in score_candidates(song, raws, self.cfg.tolerance) if c.accepted]
        if not good:
            raise DownloadFailed("SoundCloud has no song with the same name, artist and length.")
        return await asyncio.to_thread(ytdlp_download, good[0].vid, tmp, stem)

    # ---- searching ------------------------------------------------------
    async def search(self, page, song: Song) -> list[Candidate]:
        cache_key = (song.key, song.duration)
        if cache_key in self.search_cache:
            return self.search_cache[cache_key]
        found: dict[str, dict] = {}
        for query in song.search_queries:
            raws = None
            if page is not None and "YouTube" not in self.disabled:
                try:
                    raws = await youtube_search_browser(page, query, 10)
                    self.site_ok("YouTube")
                except LayoutChanged as lc:
                    await self.report_layout(lc, page)
                except LimitHit as lh:
                    self.note_limit("YouTube search page", lh.message, lh.wait_seconds)
                    raise DownloadFailed("YouTube search is rate limited; leaving this song for another run.")
                except Blocked:
                    raise DownloadFailed("YouTube search asked for verification; leaving this song for another run.")
                except (PWTimeout, PWError) as e:
                    self.log.warn(f"The YouTube search page had a problem ({type(e).__name__}). Trying yt-dlp.")
            if raws is None:
                if not self.can_ytdlp:
                    raise StopAll("YouTube search stopped working and yt-dlp is not installed.")
                try:
                    raws = await asyncio.to_thread(ytdlp_search, query, 10)
                except Exception as e:
                    self.log.warn(f"Search failed for {song.pretty} ({type(e).__name__}).")
                    continue
            for raw in raws:
                if raw.get("id"):
                    previous = found.get(raw["id"], {})
                    found[raw["id"]] = {**previous, **{k: v for k, v in raw.items() if v not in (None, "", [])}}
            scored = score_candidates(song, list(found.values()), self.cfg.tolerance)
            if any(c.accepted for c in scored):
                self.search_cache[cache_key] = scored
                return scored

        # Browser search results can be incomplete when YouTube changes its
        # search page. Add yt-dlp's independent results before declaring a miss.
        if self.can_ytdlp:
            for query in song.search_queries[:4]:
                try:
                    raws = await asyncio.to_thread(ytdlp_search, query, 20)
                except Exception as e:
                    self.log.warn(f"Backup search failed for {song.pretty} ({type(e).__name__}).")
                    continue
                for raw in raws:
                    if raw.get("id"):
                        previous = found.get(raw["id"], {})
                        found[raw["id"]] = {**previous, **{k: v for k, v in raw.items() if v not in (None, "", [])}}
                scored = score_candidates(song, list(found.values()), self.cfg.tolerance)
                if any(c.accepted for c in scored):
                    self.search_cache[cache_key] = scored
                    return scored

            # SoundCloud is already a download fallback. Search it for a
            # matching track too, so songs missing from YouTube can still use
            # the available fallback instead of being marked unmatched.
            for query in song.search_queries[:3]:
                try:
                    raws = await asyncio.to_thread(ytdlp_search_soundcloud, query, 20)
                except Exception as e:
                    self.log.warn(f"SoundCloud search failed for {song.pretty} ({type(e).__name__}).")
                    continue
                for raw in raws:
                    if raw.get("id"):
                        previous = found.get(raw["id"], {})
                        found[raw["id"]] = {**previous, **{k: v for k, v in raw.items() if v not in (None, "", [])}}
                scored = score_candidates(song, list(found.values()), self.cfg.tolerance)
                if any(c.accepted for c in scored):
                    self.search_cache[cache_key] = scored
                    return scored

        # Read credits and missing durations from promising videos only. Do not
        # loosen the artist check just because an uploader is a record label.
        scored = score_candidates(song, list(found.values()), self.cfg.tolerance)
        checked = 0
        for candidate in scored:
            if checked >= 5:
                break
            if "title does not match" in candidate.reason or "different version:" in candidate.reason:
                continue
            if "length differs" in candidate.reason:
                continue
            checked += 1
            try:
                if candidate.vid.startswith("http") and self.can_ytdlp:
                    details = await asyncio.to_thread(ytdlp_details, candidate.vid)
                elif page is not None and "YouTube" not in self.disabled:
                    details = await youtube_details_browser(page, candidate.vid)
                elif self.can_ytdlp:
                    details = await asyncio.to_thread(ytdlp_details, candidate.vid)
                else:
                    break
                found[candidate.vid].update({k: v for k, v in details.items() if v not in (None, "", [])})
            except Exception as e:
                self.log.warn(f"Could not verify one candidate for {song.pretty} ({type(e).__name__}).")
                continue
            rescored = score_candidates(song, list(found.values()), self.cfg.tolerance)
            if any(c.accepted for c in rescored):
                self.search_cache[cache_key] = rescored
                return rescored
        scored = score_candidates(song, list(found.values()), self.cfg.tolerance)
        self.search_cache[cache_key] = scored
        return scored

    # ---- yout.com -------------------------------------------------------
    async def yout_download(self, page, vid: str, song: Song, tmp: Path, stem: str) -> tuple[Path, str]:
        url = f"https://yout.com/watch?v={vid}"  # youtube.com -> yout.com (the "ube" is removed)
        last = "The download took too long."
        for attempt in (1, 2, 3):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await raise_if_blocked(page, "yout.com")
                try:
                    await page.bring_to_front()
                except Exception:
                    pass
                btn = await find_yout_button(page, 25.0)
                lim = await detect_limit(page, "yout.com")  # the popup can already be open before any click
                if lim:
                    raise lim
                await self._yout_choose_mp3(page, btn)
                await self._yout_fill_tags(page, song)
                path, suggested = await self._yout_click_and_save(page, btn, tmp, stem)
                self.site_ok("yout.com")
                return path, suggested
            except LayoutChanged:
                if attempt >= 2:
                    raise
                last = "The yout.com page looked strange."
            except Blocked:
                if not await wait_until_unblocked(page, "yout.com", self.log):
                    raise DownloadFailed("yout.com asked for a captcha or told me to slow down, and it did not clear up.")
            except (PWTimeout, PWError, DownloadFailed) as e:
                last = str(e) if isinstance(e, DownloadFailed) else "The download took too long."
            await asyncio.sleep(3 * attempt)
        raise DownloadFailed(f"{last} I tried 3 times.")

    async def _yout_choose_mp3(self, page, btn) -> None:
        try:
            radio = page.get_by_label(re.compile(r"^\s*MP3\s*$", re.I))
            if await radio.count():
                await radio.first.check(timeout=3000)
        except Exception:
            pass
        try:
            if "mp3" not in (await btn.inner_text()).lower():
                await page.get_by_text(re.compile(r"^\s*MP3\s*$")).first.click(timeout=3000)
        except Exception:
            pass

    async def _yout_fill_tags(self, page, song: Song) -> None:
        for label, value in (("Title", song.title), ("Artist", song.artist_text)):
            if not value:
                continue
            try:
                box = page.get_by_label(re.compile(rf"^\s*{label}\s*:?\s*$", re.I)).first
                await box.fill(value, timeout=3000)
                continue
            except Exception:
                pass
            try:
                box = page.locator(f"xpath=//label[contains(normalize-space(.),'{label}')]/following::input[1]").first
                await box.fill(value, timeout=3000)
            except Exception:
                pass  # the fields are a bonus; the file gets renamed later anyway

    async def _yout_press(self, page, btn) -> None:
        """Clicks the blue button. If a normal click is blocked (overlay, ad), stronger ways are tried."""
        try:
            await page.bring_to_front()
        except Exception:
            pass
        await click_if_visible(page.get_by_role(
            "button", name=re.compile(r"^\s*(accept( all)?|agree|i agree|got it|ok)\s*$", re.I)), 600)
        try:
            await btn.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass
        for how in ("normal", "force", "js", "mouse"):
            try:
                if how == "normal":
                    await btn.click(timeout=8000)
                elif how == "force":
                    await btn.click(timeout=5000, force=True)
                elif how == "js":
                    await btn.evaluate("el => el.click()")
                else:
                    box = await btn.bounding_box()
                    if not box:
                        continue
                    await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                return
            except Exception:
                continue
        raise LayoutChanged("yout.com", 'the blue "Format Shift to MP3" button (it could not be clicked)')

    async def _yout_click_and_save(self, page, btn, tmp: Path, stem: str) -> tuple[Path, str]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()

        def got_download(d) -> None:
            if not fut.done():
                fut.set_result(d)

        page.on("download", got_download)  # listen BEFORE clicking so the download cannot be missed
        try:
            await self._yout_press(page, btn)
            started = last_click = time.time()
            clicks, pressed_download = 1, False
            while not fut.done() and time.time() - started < YOUT_DOWNLOAD_TIMEOUT_MS / 1000:
                await asyncio.sleep(1)
                if fut.done():
                    break
                lim = await detect_limit(page, "yout.com")  # the "Rate limit exceeded" box appears after the click
                if lim:
                    raise lim
                # Nothing happened and the blue button still looks the same: press it again (max 3 times).
                if clicks < 3 and time.time() - last_click > 15:
                    try:
                        unchanged = "format shift" in (await btn.inner_text(timeout=1000)).lower()
                    except Exception:
                        unchanged = False
                    if unchanged:
                        await self._yout_press(page, btn)
                        clicks += 1
                    last_click = time.time()
                # Some versions show a separate "Download" button after converting.
                if not pressed_download and time.time() - started > 25:
                    later = (page.get_by_role("link", name=re.compile(r"^\s*download", re.I))
                             .or_(page.get_by_role("button", name=re.compile(r"^\s*download", re.I))))
                    if await is_visible(later, 300):
                        pressed_download = True
                        try:
                            await later.first.click(timeout=5000)
                        except Exception:
                            pass
            if not fut.done():
                await raise_if_blocked(page, "yout.com")
                await save_debug(self, page, "yout_no_download")
                raise LayoutChanged("yout.com", 'the download after clicking "Format Shift to MP3"')
            dl = fut.result()
        finally:
            try:
                page.remove_listener("download", got_download)
            except Exception:
                pass
        target = tmp / f"{stem}.mp3"
        await dl.save_as(str(target))
        failure = await dl.failure()
        if failure:
            raise DownloadFailed("The browser said the download failed.")
        if not target.exists() or target.stat().st_size < 30_000:
            raise DownloadFailed("The downloaded file is empty or too small.")
        return target, dl.suggested_filename

    # ---- picking the download method -------------------------------------
    async def download(self, n: int, page, tmp: Path, song: Song, vid: str) -> tuple[Path, str]:
        """
        Order of sources:  1) yout.com   2) yt-dlp on YouTube   3) SoundCloud (through yt-dlp)
        Every time a site says "limit exceeded" / "too many requests" a clear line is written in the terminal.
        """
        # SoundCloud candidates are full URLs; never place their slashes or
        # query characters in yt-dlp's temporary output path.
        suffix = hashlib.sha1(vid.encode("utf-8")).hexdigest()[:12] if vid.startswith("http") else vid
        mode, stem = self.cfg.downloader, f"w{n}_{suffix}"
        why = ""

        # ---- source 1: yout.com (a website, used in the browser) ----
        if mode in ("yout", "auto") and page is not None and not vid.startswith("http") and "yout.com" not in self.disabled:
            if self.is_limited("yout.com"):
                left = self.limited["yout.com"] - time.time()
                self.log.limit(f"yout.com is still over its limit (free again in {fmt_wait(left)}). "
                               f"Not using it for {song.pretty}.")
                why = "yout.com is over its daily limit."
            else:
                try:
                    return await self.yout_download(page, vid, song, tmp, stem)
                except LimitHit as lh:
                    self.note_limit(lh.site, lh.message, lh.wait_seconds)
                    why = "yout.com is over its daily limit."
                except LayoutChanged as lc:
                    await self.report_layout(lc, page)
                    why = "yout.com looks different now, so I could not click its button."
                except DownloadFailed as e:
                    why = str(e)
                except (PWTimeout, PWError) as e:
                    why = f"The browser had a problem ({type(e).__name__})."
            if mode == "yout":
                if self.is_limited("yout.com"):
                    raise StopAll('yout.com is over its daily limit and your setting is "downloader = yout", so I have '
                                  'no other source. In account_credentials.txt set "downloader = auto" (and install '
                                  'yt-dlp + ffmpeg if I told you they are missing), then run me again.')
                if "yout.com" in self.disabled:
                    raise StopAll('yout.com keeps looking different, so I stop. In account_credentials.txt set '
                                  '"downloader = auto" or "downloader = yt-dlp" and run me again.')
                raise DownloadFailed(why)
            self.log.warn(f"yout.com did not work for {song.pretty} ({why}). Trying other sources.")
        elif mode == "yout":
            raise StopAll('yout.com is switched off for this run. Set "downloader = auto" or "yt-dlp" and run me again.')

        if not self.can_ytdlp:
            raise DownloadFailed("yt-dlp is not installed, so there is no other way to download it.")

        errors: list[str] = [why] if why else []

        # ---- source 2: yt-dlp on YouTube ----
        soundcloud_source = vid.startswith(("https://soundcloud.com/", "https://api.soundcloud.com/"))
        if self.is_limited("yt-dlp (YouTube)") and not soundcloud_source:
            left = self.limited["yt-dlp (YouTube)"] - time.time()
            self.log.limit(f"yt-dlp (YouTube) is paused because YouTube refused it earlier (back in {fmt_wait(left)}). "
                           f"Not using it for {song.pretty}.")
            errors.append("yt-dlp (YouTube) is paused")
        else:
            try:
                return await asyncio.to_thread(ytdlp_download, vid, tmp, stem), ""
            except Exception as e:
                reason = limit_reason(e)
                if reason:
                    self.note_limit("SoundCloud" if soundcloud_source else "yt-dlp (YouTube)", reason)
                errors.append(f"yt-dlp: {short_error(e)}")
                self.log.warn(f"yt-dlp (YouTube) failed for {song.pretty}: {short_error(e)}. Trying SoundCloud next.")

        # ---- source 3: SoundCloud (searched and downloaded with yt-dlp) ----
        if self.is_limited("SoundCloud"):
            left = self.limited["SoundCloud"] - time.time()
            self.log.limit(f"SoundCloud is paused because it refused me earlier (back in {fmt_wait(left)}). "
                           f"Not using it for {song.pretty}.")
            errors.append("SoundCloud is paused")
        else:
            try:
                path = await self.soundcloud_download(song, tmp, stem)
                self.log.info(f"{song.pretty} was found on SoundCloud.")
                return path, ""
            except Exception as e:
                reason = limit_reason(e)
                if reason:
                    self.note_limit("SoundCloud", reason)
                errors.append(f"SoundCloud: {short_error(e)}")
                self.log.warn(f"SoundCloud failed for {song.pretty}: {short_error(e)}")

        raise DownloadFailed("No source worked. " + " | ".join(errors))

    # ---- handling one song ----------------------------------------------
    async def process_song(self, n: int, page, tmp: Path, song: Song) -> None:
        folders = [self.folder_of[p] for p in song.playlists]
        fname = song.filename
        have = [f / fname for f in folders if (f / fname).exists()]
        if have:
            for f in folders:
                if not (f / fname).exists():
                    f.mkdir(parents=True, exist_ok=True)
                    if shutil.disk_usage(f).free < 250_000_000 + have[0].stat().st_size:
                        raise StopAll("Disk space is low. Stopping before copying more songs; saved songs are safe.")
                    shutil.copy2(have[0], f / fname)
            self.stats.skipped.append(song.pretty)
            self.unmatched_csv.remove(song.key)
            self.failed_csv.remove(song.key)
            self.log.skip(f"{song.pretty}. I already have this song.")
            return
        if not song.forced_vid and self.progress.status(song.key) == "unmatched" and not self.args.again:
            self.stats.unmatched.append(song.pretty)
            self.log.skip(f"{song.pretty}. I could not find it last time. Choose an option in unmatched_songs.csv "
                          f"(then run with --retry), or run with --again to search once more.")
            return

        needed = 250_000_000 + (song.duration or 300) * 50_000 * (len(folders) + 1)
        if shutil.disk_usage(self.out_root).free < needed:
            raise StopAll("Disk space is low. Stopping before the drive fills up; saved songs are safe.")
        vid = song.forced_vid
        good: list[Candidate] = []
        if not vid:
            cands = await self.search(page, song)
            good = [c for c in cands if c.accepted]
            if not good:
                self.record_unmatched(song, cands)
                return
            vid = good[0].vid
            self.log.info(f"Matched {song.pretty}: {good[0].title} ({fmt_duration(good[0].duration)}).")

        choices = [c.vid for c in good[:3]] if good else [vid]
        last_error: Optional[DownloadFailed] = None
        for selected_vid in choices:
            try:
                tmp_file, suggested = await self.download(n, page, tmp, song, selected_vid)
                break
            except DownloadFailed as e:
                last_error = e
                self.log.warn(f"A matching upload could not be downloaded for {song.pretty}. {short_error(e)}")
        else:
            raise last_error or DownloadFailed("None of the confidently matched uploads could be downloaded.")

        note = "The file name was already right." if suggested and same_name(suggested, fname) else "I fixed the file name."
        write_tags(tmp_file, song)
        first = folders[0] / fname
        first.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp_file), str(first))
        for f in folders[1:]:
            f.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(f).free < 250_000_000 + first.stat().st_size:
                raise StopAll("Disk space is low. Stopping before copying more songs; saved songs are safe.")
            shutil.copy2(first, f / fname)
        for f in folders:
            self.note_file(f, song, f / fname)
        self.stats.done.append(song.pretty)
        self.progress.set(song.key, "done")
        self.unmatched_csv.remove(song.key)
        self.failed_csv.remove(song.key)
        self.log.done(f"{song.pretty} is saved in: {', '.join(song.playlists)}. {note}")

    async def worker(self, n: int, page, queue: asyncio.Queue) -> None:
        tmp = TEMP_DIR / f"worker_{n}"
        tmp.mkdir(parents=True, exist_ok=True)
        while not self.stop:
            try:
                song = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                await self.process_song(n, page, tmp, song)
            except StopAll as e:
                self.log.fail(str(e))
                self.stop = True
                break
            except DownloadFailed as e:
                self.record_failed(song, None, str(e))
            except Blocked as b:
                self.record_failed(song, None, f"{b.site} asked for a captcha or told me to slow down.")
            except LimitHit as lh:
                self.note_limit(lh.site, lh.message, lh.wait_seconds)
                self.record_failed(song, None, f"{lh.site}: {lh.message}.")
            except (PWTimeout, PWError) as e:
                self.record_failed(song, None, f"The browser had a problem ({type(e).__name__}).")
            except Exception as e:
                self.record_failed(song, None, f"Something unexpected happened ({type(e).__name__}: {str(e)[:80]}).")
            finally:
                # Release the song page's DOM/player between songs instead of
                # leaving it running during the next download or idle period.
                if page is not None and not page.is_closed():
                    try:
                        if self.stop:
                            heading, message = "Downloads stopped", "See the terminal for the reason. Saved songs are safe."
                        elif self.progress.status(song.key) == "unmatched":
                            heading = "Song left for review"
                            message = f"{song.pretty}. Use --again to retry previously unmatched songs. Continuing through the playlist."
                        else:
                            heading, message = "Continuing through your playlist", f"Finished checking {song.pretty}."
                        await show_worker_status(page, heading, message)
                    except PWError:
                        pass
            await asyncio.sleep(random.uniform(0.8, 2.0))

    async def download_batch(self, songs: list[Song]) -> None:
        for song in songs:
            for csv_log in (self.unmatched_csv, self.failed_csv):
                old = csv_log.rows.get(song.key)
                if old:
                    csv_log.add({**old, COL_PLAYLIST: "; ".join(song.playlists)})
        pending = [s for s in songs if self.unmatched_csv.rows.get(s.key) and
                   (self.unmatched_csv.rows[s.key].get(COL_CHOICE) or "").strip()]
        if pending:
            self.log.info(f"You already picked an option for {len(pending)} songs in unmatched_songs.csv. "
                          "Run with --retry to download them.")
        try:
            todo = self.plan_downloads(songs)
        except StopAll as e:
            self.log.fail(str(e))
            self.stop = True
            return
        if not todo:
            self.log.info("All songs in this batch are already saved.")
            return  # finish this playlist, not the entire run
        queue: asyncio.Queue = asyncio.Queue()
        for song in todo:
            queue.put_nowait(song)
        pages: list = []
        needs_page = self.cfg.downloader in ("yout", "auto") or not self.can_ytdlp
        self.guard = False
        try:
            for _ in range(min(self.cfg.workers, len(todo))):
                # Preserve the library page while workers search/download.
                page = await self.ctx.new_page() if needs_page else None
                if page is not None:
                    self.worker_pages.add(page)
                    await show_worker_status(page, "Processing your playlist",
                                             "Checking saved songs and searching for missing tracks.")
                pages.append(page)
            self.guard = True
            await asyncio.gather(*[self.worker(i + 1, page, queue) for i, page in enumerate(pages)])
        finally:
            self.guard = False
            for page in pages:
                if page is not None:
                    self.worker_pages.discard(page)
                    try:
                        await page.close()
                    except PWError:
                        pass
            # Keep choices and failures safe between playlists, too.
            self.unmatched_csv.save()
            self.failed_csv.save()

    # ---- the whole run --------------------------------------------------
    async def run(self) -> None:
        cfg, a = self.cfg, self.args
        try:
            self.scan_existing()
            self.load_saved_limits()
            async with async_playwright() as pw:
                self.ctx = await launch_context(pw, cfg, self.log)
                self.ctx.on("page", self.on_new_page)
                main_page = self.ctx.pages[0] if self.ctx.pages else await self.ctx.new_page()
                try:
                    if a.retry:
                        songs = songs_from_retry(self.log)
                        if songs:
                            self.build_from_songs(songs)
                            await self.download_batch(songs)
                        return
                    self.log.info(f"Processing {cfg.app} playlists one at a time. Downloader: {cfg.downloader}. "
                                  f"Songs at once within each playlist: {cfg.workers}.")
                    if a.playlist:
                        self.log.info(f'Playlist filter is active: "{a.playlist}". Other playlists will be skipped.')
                    if cfg.app == "Spotify":
                        await login_spotify(self, main_page)
                        playlists = read_spotify(self, main_page)
                    else:
                        await login_apple(self, main_page)
                        playlists = read_apple(self, main_page)
                    completed = 0
                    async for name, rows in playlists:
                        self.log.info(f'Starting downloads for "{name}": {len(rows)} songs read.')
                        songs = self.build_master([(name, rows)])
                        await self.download_batch(songs)
                        if self.stop:
                            self.log.warn(f'Stopped during "{name}". Remaining playlists have not been processed.')
                            break
                        completed += 1
                        self.log.info(f'Finished "{name}". Moving to the next playlist.')
                    if not self.stop:
                        self.log.info(f"Finished processing {completed} playlists.")
                        if not completed:
                            self.log.warn("No playlists were processed. Check the library and any --playlist filter.")
                except LayoutChanged as lc:
                    await self.report_layout(lc, main_page)
                    self.log.fail(f"I cannot read the playlist library ({lc.site}: {lc.part}).")
                except LoginFailed as e:
                    self.log.fail(str(e))
                except Blocked as b:
                    self.log.fail(f"{b.site} is showing a captcha or a 'slow down' page. Please try again later.")
                except (PWTimeout, PWError) as e:
                    self.log.fail(f"The browser had a problem ({type(e).__name__}). Please run me again.")
                finally:
                    self.guard = False
                    try:
                        await self.ctx.close()
                    except PWError:
                        pass
        finally:
            self.finish()

    def finish(self) -> None:
        self.unmatched_csv.save()
        self.failed_csv.save()
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
        show_summary(self.stats, self.log)


# ----------------------------------------------------------------------------
#  START
# ----------------------------------------------------------------------------
def check_tools(cfg: Config, log: Log) -> bool:
    """Returns True if yt-dlp can be used. Explains missing things in simple words."""
    try:
        import yt_dlp  # noqa: F401
        ytdlp_ok = True
    except ImportError:
        ytdlp_ok = False
    ffmpeg_ok = shutil.which("ffmpeg") is not None
    needs_both = cfg.downloader in ("yt-dlp", "auto")
    if needs_both and not (ytdlp_ok and ffmpeg_ok):
        missing = []
        if not ytdlp_ok:
            missing.append("yt-dlp  (install with:  pip install -r requirements.txt)")
        if not ffmpeg_ok:
            missing.append("ffmpeg  (install with:  winget install Gyan.FFmpeg   then open a NEW terminal)")
        if cfg.downloader == "yt-dlp":
            fatal(['You chose "downloader = yt-dlp", but these are missing:', *[f"  - {m}" for m in missing]])
        log.warn("These are missing, so 'auto' will use yout.com only: " + "; ".join(missing))
        cfg.downloader = "yout"
    return ytdlp_ok


def _quiet_unraisable(unraisable) -> None:
    # Windows prints a harmless "Event loop is closed" message when you press Ctrl+C. Hide only that one.
    if isinstance(unraisable.exc_value, RuntimeError) and "Event loop is closed" in str(unraisable.exc_value):
        return
    sys.__unraisablehook__(unraisable)


def hide_shutdown_noise() -> None:
    """
    Python on Windows can print a harmless 'Event loop is closed' error while it is
    shutting down (it happens after all the work is finished). The normal hook cannot
    catch it because it happens too late, so the error output is switched off here.
    This is only called when the run has ended normally or was stopped with Ctrl+C.
    """
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        sys.stderr = open(os.devnull, "w")
    except Exception:
        pass


def main() -> None:
    sys.unraisablehook = _quiet_unraisable
    ap = argparse.ArgumentParser(description="Download your Spotify / Apple Music playlists as MP3 files.")
    ap.add_argument("--retry", action="store_true", help='download the options you picked in logs/unmatched_songs.csv')
    ap.add_argument("--again", action="store_true", help='search again for songs that were "not sure" last time')
    ap.add_argument("--limit", type=int, default=None, help="only read the first N songs of each playlist (for a test)")
    ap.add_argument("--playlist", default=None, help="only playlists whose name contains this text")
    ap.add_argument("--workers", type=int, choices=range(1, 7), default=1,
                    help="simultaneous downloads (default: 1 to reduce memory use)")
    args = ap.parse_args()

    if not HAVE_PLAYWRIGHT:
        fatal(["The 'playwright' package is not installed yet.", "Please run:   pip install -r requirements.txt",
               "More help is in HOW_TO_RUN.txt"])

    cfg = load_config(args.retry)
    if args.workers is not None:
        cfg.workers = args.workers
    log = Log()
    can_ytdlp = check_tools(cfg, log)
    engine = Engine(cfg, args, log, can_ytdlp)
    try:
        asyncio.run(engine.run())
    except StopAll as e:
        log.fail(str(e))
    except KeyboardInterrupt:
        print("\nStopped by you. Songs already downloaded are safe. Run me again to continue.")
    hide_shutdown_noise()


if __name__ == "__main__":
    main()
