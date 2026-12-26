#!/usr/bin/env python3
"""Rip a DVD or Blu-ray movie to an x265 MKV with TMDb metadata and file it into the library.

Pipeline (everything is local until the final copy, so a flaky share cannot corrupt a rip):
  1. scan the disc with MakeMKV and pick the main feature (longest title)
  2. ask for the movie title, look it up on TMDb and let you confirm the match; after this
     nothing needs you, so you can walk away
  3. rip the main feature losslessly with MakeMKV into a local staging folder
  4. encode it with HandBrake to 10-bit x265 MKV, keeping every audio track as-is
     (lossless and surround included), all subtitles and chapters
  5. check the encode: duration and streams match the source, then a full decode
  6. write a Kodi/Jellyfin .nfo, poster.jpg, fanart.jpg and clearlogo.png from TMDb
  7. copy <Title (Year)>/ to the library, checking each file's SHA-256 after the copy

A failed run keeps its staging folder: run the same command again and finished steps
(rip, encode) are reused.

Requires: MakeMKV (makemkvcon), HandBrakeCLI, ffmpeg/ffprobe and a TMDb API key
  macOS:   MakeMKV from https://www.makemkv.com (the Homebrew cask is disabled)
           brew install handbrake ffmpeg
  Windows: MakeMKV and HandBrakeCLI installers, ffmpeg on PATH
  Linux:   makemkv (e.g. the makemkv-bin/oss packages), handbrake-cli, ffmpeg
  TMDb:    free key from https://www.themoviedb.org/settings/api, in TMDB_API_KEY
           (either the v3 "API key" or the v4 "read access token" works)
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

_default_library = ("/Volumes/Media/library/movies" if IS_MAC
                    else str(Path.home() / "Movies" / "library"))
DEFAULT_LIBRARY = Path(os.environ.get("RIPMOVIE_LIBRARY", _default_library))
SMB_URL = os.environ.get("RIPMOVIE_SMB_URL") or os.environ.get("CDRIP_SMB_URL")
LANGUAGE = os.environ.get("RIPMOVIE_LANGUAGE", "en-US")
TMDB_KEY = os.environ.get("TMDB_API_KEY", "")
TMDB_API = "https://api.themoviedb.org/3"
TMDB_IMG = "https://image.tmdb.org/t/p/original"
USER_AGENT = "movie-rip-script/1.0 (personal use)"
STAGING_ROOT = Path.home() / ".local/share/movie-rip/staging"

MAKEMKV_PATHS = [
    "/Applications/MakeMKV.app/Contents/MacOS/makemkvcon",
    r"C:\Program Files (x86)\MakeMKV\makemkvcon64.exe",
    r"C:\Program Files\MakeMKV\makemkvcon64.exe",
]
# every audio format HandBrake can pass through untouched; anything else (e.g. LPCM) -> FLAC
AUDIO_COPY = "aac,ac3,eac3,truehd,dts,dtshd,mp2,mp3,flac,opus"


def log(msg: str) -> None:
    print(f"\033[1m==> {msg}\033[0m", flush=True)


def ask(prompt: str, default: str = "") -> str:
    try:
        answer = input(f"{prompt} " + (f"[{default}] " if default else "")).strip()
    except EOFError:
        answer = ""
    return answer or default


def find_makemkv() -> str | None:
    for cand in [shutil.which("makemkvcon"), shutil.which("makemkvcon64"), *MAKEMKV_PATHS]:
        if cand and Path(cand).exists():
            return cand
    return None


# ---------------------------------------------------------------- setup


def ensure_share(library: Path, smb_url: str | None) -> None:
    if library.is_dir():
        return
    if smb_url and IS_MAC:
        log(f"Mounting {smb_url}")
        subprocess.run(["osascript", "-e", f'mount volume "{smb_url}"'], check=False)
    if not library.is_dir():
        sys.exit(f"Library folder {library} not available — is the share mounted?")


def eject() -> None:
    if IS_MAC:
        subprocess.run(["drutil", "eject"])
    elif IS_WIN:
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        "(New-Object -ComObject WMPlayer.OCX.7).cdromCollection.Item(0).Eject()"])
    else:
        subprocess.run(["eject"])


def safe_name(name: str) -> str:
    """A folder/file name every OS and SMB accepts: 'Mission: Impossible' -> 'Mission - Impossible'."""
    name = re.sub(r"\s*:\s*", " - ", name)
    name = name.replace("/", "-")
    name = re.sub(r'[\\*?"<>|]', "", name)
    return re.sub(r"\s+", " ", name).strip(" .")


# ---------------------------------------------------------------- MakeMKV


@dataclass
class Title:
    id: int
    name: str = ""
    duration: int = 0          # seconds
    chapters: int = 0
    size: int = 0              # bytes
    source: str = ""           # e.g. 00800.mpls or title 1 on a DVD
    segments: str = ""
    filename: str = ""         # what MakeMKV will write, e.g. title_t00.mkv
    resolution: str = ""
    audio: list[str] = field(default_factory=list)

    def describe(self) -> str:
        h, m = divmod(self.duration // 60, 60)
        return (f"title {self.id:>2}: {h}:{m:02d}  {self.chapters:>2} ch  "
                f"{self.size / 1e9:5.1f} GB  {self.resolution or '?':>9}  {self.source}")


@dataclass
class Disc:
    index: int
    label: str                 # volume label, e.g. HEAT_D1
    kind: str = ""
    name: str = ""             # title from the disc's own metadata (Blu-ray), if any
    titles: list[Title] = field(default_factory=list)


def robot_fields(line: str) -> tuple[str, list[str]]:
    tag, _, rest = line.partition(":")
    return tag, next(csv.reader([rest]))


def robot_msgs(lines: list[str]) -> list[str]:
    """The text of MSG:code,flags,count,"message",... lines."""
    return [f[3] for tag, f in map(robot_fields, lines) if tag == "MSG" and len(f) > 3]


def hms(value: str) -> int:
    secs = 0
    for part in value.split(":"):
        secs = secs * 60 + int(part or 0)
    return secs


def parse_info(lines: list[str]) -> tuple[dict[int, str], list[Title]]:
    """Parse `makemkvcon -r info` output (CINFO/TINFO/SINFO attribute lines)."""
    cinfo: dict[int, str] = {}
    titles: dict[int, Title] = {}
    kinds: dict[tuple[int, int], str] = {}
    for line in lines:
        tag, f = robot_fields(line.strip())
        try:
            if tag == "CINFO":
                cinfo[int(f[0])] = f[2]
            elif tag == "TINFO":
                t = titles.setdefault(int(f[0]), Title(int(f[0])))
                code, val = int(f[1]), f[3]
                if code == 2:
                    t.name = val
                elif code == 8:
                    t.chapters = int(val or 0)
                elif code == 9:
                    t.duration = hms(val)
                elif code == 11:
                    t.size = int(val or 0)
                elif code == 16:
                    t.source = val
                elif code == 26:
                    t.segments = val
                elif code == 27:
                    t.filename = val
            elif tag == "SINFO":
                tid, sid, code, val = int(f[0]), int(f[1]), int(f[2]), f[4]
                t = titles.setdefault(tid, Title(tid))
                if code == 1:
                    kinds[tid, sid] = val
                elif code == 19 and kinds.get((tid, sid)) == "Video" and not t.resolution:
                    t.resolution = val
                elif code == 4 and kinds.get((tid, sid)) == "Audio":
                    t.audio.append(val)
        except (IndexError, ValueError):
            continue  # a line in a format we do not use
    return cinfo, sorted(titles.values(), key=lambda t: t.id)


def find_disc(makemkv: str) -> Disc:
    """The first drive with a disc in it, from MakeMKV's drive list."""
    out = subprocess.run([makemkv, "-r", "--cache=1", "info", "disc:9999"],
                         capture_output=True, text=True).stdout
    drives = []
    for line in out.splitlines():
        if line.startswith("DRV:"):
            _, f = robot_fields(line)
            # DRV:index,state,?,flags,"drive name","disc label","device"; 256 = no drive here
            if len(f) >= 6 and f[1] != "256" and f[4]:
                drives.append((int(f[0]), f[1], f[5], f[4]))
    loaded = [d for d in drives if d[2]]
    if not loaded:
        msgs = robot_msgs(out.splitlines())
        sys.exit(("No disc found in the drive." if drives else "MakeMKV found no drive.")
                 + ("\n" + "\n".join(msgs[-3:]) if msgs else ""))
    index, _, label, drive = loaded[0]
    print(f"   {drive}: {label}")
    return Disc(index, label)


def scan_disc(makemkv: str, disc: Disc, min_minutes: int) -> None:
    log(f"Scanning disc '{disc.label}' (takes a minute)")
    res = subprocess.run([makemkv, "-r", f"--minlength={min_minutes * 60}", "info",
                          f"disc:{disc.index}"], capture_output=True, text=True)
    lines = res.stdout.splitlines()
    cinfo, disc.titles = parse_info(lines)
    disc.kind = cinfo.get(1, "")
    disc.label = cinfo.get(32) or disc.label
    disc.name = cinfo.get(2, "")
    if not disc.titles:
        msgs = robot_msgs(lines)
        sys.exit("MakeMKV found no titles on the disc:\n" + "\n".join(msgs[-8:]))


def pick_title(disc: Disc, title_id: int | None, interactive: bool) -> Title:
    by_length = sorted(disc.titles, key=lambda t: (-t.duration, -t.chapters, t.id))
    print(f"   {disc.kind or 'disc'}, {len(disc.titles)} titles:")
    for t in by_length[:10]:
        print("     " + t.describe())
    if title_id is not None:
        match = [t for t in disc.titles if t.id == title_id]
        if not match:
            sys.exit(f"No title {title_id} on the disc")
        return match[0]
    longest = by_length[0]
    # several near-identical long titles: different cuts, or playlists made to confuse rippers
    rivals = [t for t in by_length[1:] if longest.duration - t.duration < 60
              and t.segments != longest.segments]
    if rivals:
        print(f"   note: {len(rivals) + 1} titles are about as long as the main feature;"
              " they may be different cuts or decoy playlists")
        if interactive:
            ids = {t.id for t in [longest, *rivals]}
            while (choice := ask("   Title to rip?", str(longest.id))) and int(choice) not in ids:
                print(f"   pick one of {sorted(ids)}")
            return next(t for t in disc.titles if t.id == int(choice))
    return longest


def rip_title(makemkv: str, disc: Disc, title: Title, outdir: Path) -> Path:
    log(f"Ripping title {title.id} ({title.size / 1e9:.1f} GB) with MakeMKV")
    outdir.mkdir(parents=True, exist_ok=True)
    for old in outdir.glob("*.mkv"):
        old.unlink()
    proc = subprocess.Popen([makemkv, "-r", "--progress=-same", "mkv", f"disc:{disc.index}",
                             str(title.id), str(outdir)],
                            stdout=subprocess.PIPE, text=True, bufsize=1)
    msgs = []
    assert proc.stdout
    for line in proc.stdout:
        if line.startswith("PRGV:"):
            _, f = robot_fields(line)
            cur, total, top = (int(x) for x in f[:3])
            if top:
                print(f"\r   {100 * total / top:5.1f}%", end="", flush=True)
        elif line.startswith("MSG:"):
            msgs += robot_msgs([line])
    proc.wait()
    print()
    mkvs = sorted(outdir.glob("*.mkv"))
    if proc.returncode != 0 or len(mkvs) != 1:
        sys.exit(f"MakeMKV failed (exit {proc.returncode}):\n" + "\n".join(msgs[-8:]))
    errors = [m for m in msgs if re.search(r"error|fail|hash check", m, re.I)]
    for m in errors[:5]:
        print(f"   MakeMKV: {m}")
    return mkvs[0]


# ---------------------------------------------------------------- ffprobe / encode / verify


def probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams",
                          "-of", "json", str(path)], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def streams(info: dict, kind: str) -> list[dict]:
    return [s for s in info["streams"] if s.get("codec_type") == kind]


def encode(src: Path, dest: Path, quality: float | None, speed: str | None, logfile: Path) -> None:
    video = streams(probe(src), "video")[0]
    height = int(video.get("height", 1080))
    preset = "H.265 MKV 2160p60 4K" if height > 1088 else "H.265 MKV 1080p30"
    cmd = ["HandBrakeCLI", "-i", str(src), "-o", str(dest), "-Z", preset,
           "--all-audio", "--audio-lang-list", "any", "-E", "copy",
           "--audio-copy-mask", AUDIO_COPY, "--audio-fallback", "flac24",
           "--all-subtitles", "--subtitle-lang-list", "any", "--markers"]
    if height <= 576:
        cmd.append("--detelecine")       # film DVDs are often telecined to 29.97 fps
    if quality is not None:
        cmd += ["-q", str(quality)]
    if speed:
        cmd += ["--encoder-preset", speed]
    log(f"Encoding to x265 with HandBrake ({preset}"
        + (f", RF {quality}" if quality is not None else "") + "); this takes hours")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(logfile, "w") as lf:
        res = subprocess.run(cmd, stderr=lf)
    print()
    if res.returncode != 0 or not dest.exists():
        sys.exit(f"HandBrake failed (exit {res.returncode}); log: {logfile}")


def verify_encode(src: Path, dest: Path, decode: bool) -> None:
    log("Checking the encode")
    a, b = probe(src), probe(dest)
    da, db = float(a["format"]["duration"]), float(b["format"]["duration"])
    problems = []
    if abs(da - db) > max(2.0, da * 0.002):
        problems.append(f"duration {db:.1f}s, source {da:.1f}s")
    vb = streams(b, "video")
    if not vb or vb[0].get("codec_name") != "hevc":
        problems.append("no HEVC video stream")
    if len(streams(b, "audio")) != len(streams(a, "audio")):
        problems.append(f"{len(streams(b, 'audio'))} audio tracks, source has "
                        f"{len(streams(a, 'audio'))}")
    if problems:
        sys.exit("Encode check failed: " + "; ".join(problems))
    ns_a, ns_b = len(streams(a, "subtitle")), len(streams(b, "subtitle"))
    if ns_b < ns_a:
        print(f"   note: {ns_b} of {ns_a} subtitle tracks kept")
    if decode:
        log("Decoding the whole encode to catch corruption")
        res = subprocess.run(["ffmpeg", "-v", "error", "-hwaccel", "auto", "-i", str(dest),
                              "-map", "0:v", "-map", "0:a", "-f", "null", "-"],
                             capture_output=True, text=True)
        if res.returncode != 0 or res.stderr.strip():
            sys.exit("Decode check failed:\n" + res.stderr[-2000:])
    print(f"   {db / 60:.0f} min, {len(streams(b, 'audio'))} audio, {ns_b} subtitle tracks, "
          f"{dest.stat().st_size / 1e9:.1f} GB")


# ---------------------------------------------------------------- TMDb


def tmdb(path: str, **params) -> dict:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if TMDB_KEY.startswith("eyJ"):                    # v4 read access token (a JWT)
        headers["Authorization"] = f"Bearer {TMDB_KEY}"
    else:
        params["api_key"] = TMDB_KEY
    url = f"{TMDB_API}{path}?{urllib.parse.urlencode(params)}"
    for attempt in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                sys.exit("TMDb rejected the API key (TMDB_API_KEY)")
            if e.code not in (429, 500, 502, 503, 504):
                raise
        except urllib.error.URLError:
            pass
        time.sleep(2 * (attempt + 1))
    sys.exit(f"TMDb unreachable: {path}")


def split_year(text: str) -> tuple[str, str | None]:
    """'Heat 1995' -> ('Heat', '1995'); a trailing number that cannot be a release year stays."""
    m = re.match(r"^(.*?)[\s(\[]*((?:18|19|20)\d\d)[)\]]?\s*$", text)
    if m and m.group(1).strip() and int(m.group(2)) <= time.localtime().tm_year + 1:
        return m.group(1).strip(), m.group(2)
    return text.strip(), None


def choose_movie(query: str, tmdb_id: int | None, yes: bool) -> dict:
    if tmdb_id is None:
        title, year = split_year(query)
        params = {"query": title, "language": LANGUAGE, "include_adult": "false"}
        results = tmdb("/search/movie", **params, **({"year": year} if year else {}))["results"]
        if not results and year:
            # the number may be part of the title ("Blade Runner 2049"), or the disc's year may
            # differ from TMDb's release year
            results = (tmdb("/search/movie", **{**params, "query": query.strip()})["results"]
                       or tmdb("/search/movie", **params)["results"])
        if not results:
            sys.exit(f"TMDb found nothing for '{query}'; try another spelling or --tmdb-id")
        results = results[:8]
        for i, r in enumerate(results, 1):
            overview = (r.get("overview") or "").replace("\n", " ")
            print(f"   {i}. {r['title']} ({(r.get('release_date') or '????')[:4]})"
                  f" — {overview[:70]}{'…' if len(overview) > 70 else ''}")
        pick = 1
        if not yes and len(results) > 1:
            while not (c := ask("   Which one?", "1")).isdigit() or not 1 <= int(c) <= len(results):
                pass
            pick = int(c)
        tmdb_id = results[pick - 1]["id"]
    lang = LANGUAGE.split("-")[0]
    return tmdb(f"/movie/{tmdb_id}", language=LANGUAGE,
                append_to_response="credits,release_dates,external_ids,images",
                include_image_language=f"{lang},en,null")


def movie_name(movie: dict) -> str:
    year = (movie.get("release_date") or "")[:4]
    return safe_name(f"{movie['title']} ({year})" if year else movie["title"])


def certification(movie: dict) -> str:
    region = LANGUAGE.split("-")[-1].upper() if "-" in LANGUAGE else "US"
    by_country = {c["iso_3166_1"]: c["release_dates"]
                  for c in movie.get("release_dates", {}).get("results", [])}
    for country in dict.fromkeys([region, "US"]):
        for rd in sorted(by_country.get(country, []), key=lambda r: r.get("type", 9)):
            if rd.get("certification"):
                return rd["certification"] if country == "US" else f"{country}:{rd['certification']}"
    return ""


def write_nfo(movie: dict, path: Path) -> None:
    """A Kodi-style movie .nfo, read by Kodi, Jellyfin and Emby."""
    root = ET.Element("movie")

    def add(tag: str, text, parent=root, **attrs):
        if text not in (None, "", []):
            el = ET.SubElement(parent, tag, **attrs)
            el.text = str(text)
            return el

    add("title", movie.get("title"))
    add("originaltitle", movie.get("original_title"))
    add("year", (movie.get("release_date") or "")[:4])
    add("premiered", movie.get("release_date"))
    add("plot", movie.get("overview"))
    add("outline", movie.get("overview"))
    add("tagline", movie.get("tagline"))
    add("runtime", movie.get("runtime"))
    add("mpaa", certification(movie))
    if movie.get("vote_count"):
        ratings = ET.SubElement(root, "ratings")
        r = ET.SubElement(ratings, "rating", name="themoviedb", max="10", default="true")
        add("value", f"{movie['vote_average']:.1f}", r)
        add("votes", movie["vote_count"], r)
    add("uniqueid", movie["id"], type="tmdb", default="true")
    if imdb := movie.get("imdb_id") or movie.get("external_ids", {}).get("imdb_id"):
        add("uniqueid", imdb, type="imdb")
    for g in movie.get("genres", []):
        add("genre", g["name"])
    for c in movie.get("production_countries", []):
        add("country", c["name"])
    for s in movie.get("production_companies", [])[:3]:
        add("studio", s["name"])
    if coll := movie.get("belongs_to_collection"):
        s = ET.SubElement(root, "set")
        add("name", coll["name"], s)
    crew = movie.get("credits", {}).get("crew", [])
    for p in crew:
        if p.get("job") == "Director":
            add("director", p["name"])
    for p in crew:
        if p.get("department") == "Writing":
            add("credits", p["name"])
    for i, p in enumerate(movie.get("credits", {}).get("cast", [])[:20]):
        a = ET.SubElement(root, "actor")
        add("name", p["name"], a)
        add("role", p.get("character"), a)
        add("order", i, a)
        if p.get("profile_path"):
            add("thumb", TMDB_IMG + p["profile_path"], a)
    ET.indent(root)
    path.write_text('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                    + ET.tostring(root, encoding="unicode") + "\n", encoding="utf-8")


def download(url: str, dest: Path) -> bool:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                dest.write_bytes(r.read())
            return True
        except (urllib.error.URLError, OSError):
            time.sleep(2 * (attempt + 1))
    print(f"   could not download {url}")
    return False


def write_metadata(movie: dict, folder: Path, name: str) -> None:
    log("Writing metadata and artwork from TMDb")
    write_nfo(movie, folder / f"{name}.nfo")
    lang = LANGUAGE.split("-")[0]
    images = movie.get("images", {})
    got = [f"{name}.nfo"]
    if movie.get("poster_path") and download(TMDB_IMG + movie["poster_path"], folder / "poster.jpg"):
        got.append("poster.jpg")
    if movie.get("backdrop_path") and download(TMDB_IMG + movie["backdrop_path"], folder / "fanart.jpg"):
        got.append("fanart.jpg")
    logos = [l for l in images.get("logos", []) if l["file_path"].endswith(".png")]
    logos.sort(key=lambda l: (l.get("iso_639_1") != lang, l.get("iso_639_1") != "en",
                              -l.get("vote_average", 0)))
    if logos and download(TMDB_IMG + logos[0]["file_path"], folder / "clearlogo.png"):
        got.append("clearlogo.png")
    print("   " + ", ".join(got))


# ---------------------------------------------------------------- publish


def duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{seconds // 3600} h {round(seconds % 3600 / 60)} min"


def size(n: float) -> str:
    for unit, scale in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= scale:
            return f"{n / scale:.1f} {unit}"
    return f"{n:.0f} B"


class Progress:
    """One self-updating line: '   1/5 Heat (1995).mkv: copying 37% of 8.2 GB, 1.1 MB/s, 2 h left'."""

    def __init__(self, label: str, total: int, stage: str):
        self.label, self.total, self.stage = label, max(total, 1), stage
        self.started = self.shown = time.monotonic()

    def __call__(self, done: int) -> None:
        now = time.monotonic()
        if now - self.shown < 1 and done < self.total:
            return
        self.shown = now
        rate = done / max(now - self.started, 1e-3)
        left = f", {duration((self.total - done) / rate)} left" if 0 < rate and done < self.total else ""
        print(f"\r{self.label}: {self.stage} {100 * done / self.total:.0f}% of "
              f"{size(self.total)}, {size(rate)}/s{left}\033[K", end="", flush=True)


CHUNK = 1 << 23   # 8 MB


def sha256(path: Path, progress: Progress | None = None) -> str:
    h, done = hashlib.sha256(), 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done)
    return h.hexdigest()


def copy_file(src: Path, dest: Path, progress: Progress) -> None:
    done = 0
    with open(src, "rb") as fin, open(dest, "wb") as fout:
        for chunk in iter(lambda: fin.read(CHUNK), b""):
            fout.write(chunk)
            done += len(chunk)
            progress(done)


def publish(folder: Path, library: Path, replace: bool) -> Path:
    """Copy the finished movie folder to the library, checksum-verified, retrying flaky writes.

    A movie is gigabytes, so progress is shown within each file: copying, then reading the
    copy back for the checksum (over a slow share that takes about as long again).
    """
    dest_dir = library / folder.name
    if dest_dir.exists() and any(dest_dir.iterdir()) and not replace:
        sys.exit(f"{dest_dir} already exists; re-run with --replace to overwrite "
                 f"(the finished files are kept in {folder})")
    files = sorted(p for p in folder.iterdir() if p.is_file())
    total = sum(f.stat().st_size for f in files)
    log(f"Copying {len(files)} files ({size(total)}) to {dest_dir}")
    started = time.monotonic()
    for i, src in enumerate(files, 1):
        dest = dest_dir / src.name
        nbytes = src.stat().st_size
        label = f"   {i}/{len(files)} {src.name}"
        t0 = time.monotonic()
        want = sha256(src, Progress(label, nbytes, "preparing"))
        part = dest.with_name(f".{dest.name}.part")
        for attempt in range(1, 6):
            try:
                dest_dir.mkdir(parents=True, exist_ok=True)
                copy_file(src, part, Progress(label, nbytes, "copying"))
                if sha256(part, Progress(label, nbytes, "checking")) == want:
                    part.replace(dest)
                    break
                print(f"\r{label}: checksum mismatch (attempt {attempt})\033[K")
            except OSError as e:
                print(f"\r{label}: copy failed (attempt {attempt}): {e}\033[K")
            time.sleep(2 * attempt)
        else:
            part.unlink(missing_ok=True)
            sys.exit(f"could not copy {src} to the library (finished files kept in {folder})")
        secs = max(time.monotonic() - t0, 1e-3)
        print(f"\r{label} ({size(nbytes)} in {duration(secs)}, {size(nbytes / secs)}/s)\033[K")
    secs = max(time.monotonic() - started, 1e-3)
    print(f"   {size(total)} in {duration(secs)} ({size(total / secs)}/s, "
          "including the read-back check)")
    return dest_dir


# ---------------------------------------------------------------- main


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("title", nargs="?", help='movie title, optionally with the year: "Heat 1995"')
    ap.add_argument("--tmdb-id", type=int, help="use this TMDb movie ID instead of searching")
    ap.add_argument("-y", "--yes", action="store_true",
                    help="take the first TMDb match and the longest title without asking")
    ap.add_argument("--title-id", type=int, help="rip this disc title instead of the longest")
    ap.add_argument("--min-minutes", type=int, default=20,
                    help="ignore disc titles shorter than this (default 20)")
    ap.add_argument("-q", "--quality", type=float,
                    help="x265 RF, lower is better and bigger (default: preset's, 22 for 1080p)")
    ap.add_argument("--speed", help="x265 preset, e.g. medium (faster) or slower (default: slow)")
    ap.add_argument("--no-decode-check", action="store_true",
                    help="skip the full decode of the finished encode")
    ap.add_argument("--from-mkv", type=Path,
                    help="skip the disc: encode an MKV already ripped with MakeMKV")
    ap.add_argument("--library", type=Path, default=DEFAULT_LIBRARY,
                    help="movie library root (env RIPMOVIE_LIBRARY)")
    ap.add_argument("--smb-url", default=SMB_URL,
                    help="share to mount if the library is missing (env RIPMOVIE_SMB_URL)")
    ap.add_argument("--replace", action="store_true", help="overwrite a movie already in the library")
    ap.add_argument("--eject", action="store_true", help="eject the disc when done")
    args = ap.parse_args()

    makemkv = None
    if not args.from_mkv:
        makemkv = find_makemkv()
        if not makemkv:
            sys.exit("makemkvcon not found — install MakeMKV from https://www.makemkv.com")
    for tool in ("HandBrakeCLI", "ffprobe", "ffmpeg"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found — " + ("brew install handbrake ffmpeg" if IS_MAC
                                               else "install HandBrakeCLI and ffmpeg"))
    if not TMDB_KEY:
        sys.exit("TMDB_API_KEY is not set — get a free key at "
                 "https://www.themoviedb.org/settings/api")
    try:
        ensure_share(args.library, args.smb_url)
    except SystemExit:
        print("   library not reachable yet; will retry before copying")

    # 1. what is on the disc
    disc = title = None
    suggestion = ""
    if args.from_mkv:
        if not args.from_mkv.is_file():
            sys.exit(f"{args.from_mkv} not found")
        hint = args.from_mkv.stem
    else:
        disc = find_disc(makemkv)
        scan_disc(makemkv, disc, args.min_minutes)
        title = pick_title(disc, args.title_id, not args.yes)
        hint = disc.label
        # Blu-rays often carry a readable title ("Heat") next to the label ("HEAT_D1");
        # offer it as the default answer, but not when it is just the label again
        if re.search(r"[a-z]", disc.name) and disc.name != disc.label:
            suggestion = disc.name
        print(f"   main feature: {title.describe()}")

    # 2. which movie it is: the last step that needs you
    query = args.title or (None if args.tmdb_id
                           else ask(f"Movie title (disc: {hint})?", suggestion))
    if not query and not args.tmdb_id:
        sys.exit("No title given")
    log("Looking up the movie on TMDb")
    movie = choose_movie(query or "", args.tmdb_id, args.yes)
    name = movie_name(movie)
    print(f"   {name} — https://www.themoviedb.org/movie/{movie['id']}")
    existing = args.library / name
    if not args.replace and existing.is_dir() and any(existing.glob("*.mkv")):
        sys.exit(f"{existing} is already in the library; use --replace to rip it again")

    staging = STAGING_ROOT / f"tmdb-{movie['id']}"
    remux_dir, final = staging / "remux", staging / "out" / name
    state_file = staging / "state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}

    def save(**kw) -> None:
        state.update(kw)
        state_file.write_text(json.dumps(state, indent=2))

    staging.mkdir(parents=True, exist_ok=True)
    if state:
        print(f"   resuming from {staging}")

    # 3. rip
    if args.from_mkv:
        remux = args.from_mkv
    elif state.get("ripped") and state.get("title_id") == title.id and Path(state["remux"]).exists():
        remux = Path(state["remux"])
        print(f"   reusing rip {remux.name}")
    else:
        free = shutil.disk_usage(staging).free
        if free < title.size * 1.4 + 2e9:
            sys.exit(f"Not enough space in {staging}: {free / 1e9:.0f} GB free, "
                     f"need about {(title.size * 1.4 + 2e9) / 1e9:.0f} GB")
        save(ripped=False, encoded=False)
        remux = rip_title(makemkv, disc, title, remux_dir)
        got = float(probe(remux)["format"]["duration"])
        if abs(got - title.duration) > max(5, title.duration * 0.01):
            sys.exit(f"Rip is {got / 60:.1f} min, the disc title {title.duration / 60:.1f} min")
        save(ripped=True, title_id=title.id, remux=str(remux), encoded=False)
    if args.eject and disc:
        eject()   # the disc is no longer needed

    # 4-5. encode and check
    out = final / f"{name}.mkv"
    if state.get("encoded") and state.get("source") == str(remux) and out.exists():
        print(f"   reusing encode {out.name}")
    else:
        part = out.with_name(f"{name}.part.mkv")
        encode(remux, part, args.quality, args.speed, staging / "handbrake.log")
        verify_encode(remux, part, not args.no_decode_check)
        part.replace(out)
        save(encoded=True, source=str(remux))

    # 6. metadata
    write_metadata(movie, final, name)

    # 7. publish
    try:
        ensure_share(args.library, args.smb_url)
    except SystemExit as e:
        sys.exit(f"{e}\nThe finished movie is kept in {final}; run the same command again "
                 "once the share is available to copy it")
    dest = publish(final, args.library, args.replace)
    shutil.rmtree(staging, ignore_errors=True)
    log(f"Done: {dest}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nInterrupted; run the same command again to resume")
