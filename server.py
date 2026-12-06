#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp>=1.10,<2", "numpy"]
# ///
"""Claude Sound: an MCP server that lets Claude do sound design in Premiere Pro.

Premiere side: the Claude Sound CEP panel (panel/) runs a token-protected bridge on 127.0.0.1:47823
and executes panel/jsx/host.jsx. This side: cue finding, sound search across your folders, audio analysis,
peak alignment, mix checks and transcripts.

`server.py --selftest` checks the setup without Claude.
"""
import glob, hashlib, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.error, urllib.request, wave
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from mcp.server.fastmcp import FastMCP, Image

HOME = Path.home()
os.environ["PATH"] = f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", "")
PORT = 47823
STATE = HOME / ".claude-sound"
PASSES = STATE / "passes.jsonl"
CONFIG = STATE / "config.json"  # {"folders": ["/path/to/your/SFX", ...]}, edited by the sound_folders tool
EPIDEMIC_SETTINGS = HOME / "Library/Application Support/Epidemic Sound/es_adobe_react_extension/settings.json"
ARTLIST_SETTINGS = HOME / "Library/Application Support/io.artlist.catalog-extension/settings.json"
SOURCES = ("folders", "artlist", "epidemic", "project")
BIN = "Claude Sound"
AUDIO_EXT = {".wav", ".mp3", ".aif", ".aiff", ".m4a"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mxf"}
LABELS = ["violet", "iris", "caribbean", "lavender", "cerulean", "forest", "rose", "mango",
          "purple", "blue", "teal", "magenta", "tan", "green", "brown", "yellow"]  # Premiere's stock order
MARKER_COLORS = ["green", "red", "purple", "orange", "yellow", "white", "blue", "cyan"]
PRESETS = {"mix": "MediaIO/systempresets/3F3F3F3F_57415645/Waveform Audio 48kHz 16-bit.epr",
           "stt": "Settings/EncoderPresets/WAV_Mono_16bit_16kHz.epr"}
SFX_PEAK_DB = -16    # default peak for a placed short sound
MUSIC_LEVEL_DB = -8  # default clip level for long files (music beds)
LONG_FILE = 8.0      # seconds: longer files default to align="start" and the music level
def _words(w):  # whole words: letters may not touch them ("subtle" is not "sub"); digits, _ and spaces may
    return re.compile(rf"(?<![a-z])({w})(e?s|[pmt]?ing|[pmt]?ed)?(?![a-z])", re.I)
SWELL_NAMES = _words(r"whoosh|woosh|swoosh|swish|swipe|riser?|rising|reverse|suck ?back|build ?up|build|pass ?by|fly ?by")
HIT_NAMES = _words(r"impact|hit|boom|thud|sub|drop|click|pop|tap|knock|punch|slam|button|kick|snare|clap|stomp")

INSTRUCTIONS = """Claude Sound drives the Premiere Pro project that is open right now, through the Claude Sound panel
(Window > Extensions > Claude Sound). Times accept seconds (192.5) or the timecode Premiere shows (00:03:12:05).

Sound-designing a section:
1. premiere_status, then find_cues for the section. get_timeline shows which tracks hold VO and music,
   look() shows the frame at a cue, transcribe() gives what is said.
   No sounds found? Ask the editor where their SFX and music live and add them with sound_folders(add=[...]).
2. Plan first: add_markers, one per sound (name = the sound, comment = file + level + why), and summarise the plan.
   Place only after the editor says go, unless they already told you to place.
3. search_library, analyze_audio for multi-hit files, then place_audio on empty tracks above the VO and music.
   Never put sounds on VO or music tracks. Ask which tracks to use if it isn't obvious.
   Sources: the editor's sound folders, the Artlist and Epidemic Sound panels' download folders (found automatically),
   and the audio already in the project. Nothing local fits a cue? Give exact search terms for the Artlist or
   Epidemic panel in Premiere; once they download, search_library(source="artlist" or "epidemic", recent_minutes=15).
4. check_mix the section, fix with set_volume, report. Undo a pass with remove_clips(pass_id="last") or the panel's Undo button.

Default taste (the editor's own rules win): speech comes first; everything else is background. One impact per
graphic entrance, a whoosh on slide-ins, a soft swish on exits, nothing on talking-head jump cuts. No more than
2 sounds within 0.3 s. Sound starts on the first frame the element moves.
Typical peaks: impacts -12 dBFS, whooshes -16, swishes/UI/clicks -20, risers -18. Music clip level -5 to -10 dB
under a VO of about -20 LUFS."""

mcp = FastMCP("claude-sound", instructions=INSTRUCTIONS)


# ── bridge ───────────────────────────────────────────────────────────────────
def bridge(fn, args=None, note=None, timeout=60):
    try:
        token = (STATE / "token").read_text().strip()
    except FileNotFoundError:
        raise RuntimeError("The Claude Sound panel has never run. In Premiere: Window > Extensions > Claude Sound.")
    body = json.dumps({"fn": fn, "args": args or {}, "note": note}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/call", body,
                                 {"Content-Type": "application/json", "X-Claude-Sound-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Bridge refused the call (HTTP {e.code}): close and reopen the Claude Sound panel.")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Premiere is not answering ({e.reason}). Open Premiere, then Window > Extensions > Claude Sound.")
    except TimeoutError:
        raise RuntimeError(f"Premiere took longer than {timeout}s: it is busy or a dialog is open.")
    if not out.get("ok"):
        raise RuntimeError(out.get("error") or "unknown error")
    return out["result"]


def current():
    st = bridge("status")
    if not st.get("sequence"):
        raise RuntimeError("No active sequence: click into the sequence in Premiere's Timeline.")
    return st, st["sequence"]


def dropframe(q):
    """Drop-frame count (2 at 29.97, 4 at 59.94) when the sequence displays drop-frame timecode, else 0."""
    nom = round(q["fps"])
    return nom // 15 if q.get("drop") and nom in (30, 60) and abs(q["fps"] - nom) > 0.01 else 0


def tc(s, q):
    """Seconds from sequence start -> the timecode Premiere displays (HH:MM:SS;FF when the sequence is drop-frame)."""
    f, nom, D = round((s + q["zero"]) * q["fps"]), round(q["fps"]), dropframe(q)
    f = max(f, 0)
    if D:  # frame count -> drop-frame labels: D labels skipped each minute except every tenth
        ten, rem = divmod(f, nom * 600 - D * 9)
        f += D * 9 * ten + (D * ((rem - D) // (nom * 60 - D)) if rem > D else 0)
    ss, ff = divmod(f, nom)
    return f"{ss // 3600:02d}:{ss // 60 % 60:02d}:{ss % 60:02d}{';' if D else ':'}{ff:02d}"


def secs(v, q):
    """Seconds, "HH:MM:SS:FF" (as displayed) or "MM:SS(.ms)" (from sequence start) -> seconds from sequence start."""
    if v is None or isinstance(v, (int, float)):
        return None if v is None else float(v)
    s = str(v).strip()
    if re.fullmatch(r"-?\d+(\.\d+)?", s):
        return float(s)
    p = re.split(r"[:;]", s)
    if len(p) == 4:
        h, m, sec, f = map(int, p)
        nom = round(q["fps"])
        n = (h * 3600 + m * 60 + sec) * nom + f
        D = dropframe(q) or dropframe({**q, "drop": ";" in s})  # "HH:MM:SS;FF" is drop-frame (only at 29.97 / 59.94)
        if D:
            mins = h * 60 + m
            n -= D * (mins - mins // 10)
        return n / q["fps"] - q["zero"]
    if len(p) in (2, 3):
        return sum(float(x) * 60 ** i for i, x in enumerate(reversed(p)))
    raise ValueError(f"can't read the time {v!r}")


def wait_file(cands, timeout, err="file never appeared"):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        for c in cands:
            if c.exists():
                size = c.stat().st_size
                if size and size == last:
                    return c
                last = size
        time.sleep(0.3)
    raise RuntimeError(err)


def preset(kind):
    hits = sorted(glob.glob("/Applications/Adobe Premiere*/Adobe Premiere*.app/Contents/" + PRESETS[kind]))
    if not hits:
        raise RuntimeError(f"Premiere export preset not found: {PRESETS[kind]}")
    return hits[-1]


def render(q, a, b, kind):
    if a is None or b is None or b <= a:
        raise ValueError("give a start and an end after it")
    d = STATE / "renders"
    d.mkdir(parents=True, exist_ok=True)
    out = d / f"{kind}_{re.sub(r'[^A-Za-z0-9]+', '_', q['name'])[:40]}_{a:.2f}-{b:.2f}.wav"
    out.unlink(missing_ok=True)
    r = bridge("render", {"start": a, "end": b, "path": str(out), "preset": preset(kind)},
               note=f"Rendering audio {tc(a, q)}–{tc(b, q)}", timeout=900)
    return wait_file([out, Path(str(out) + ".wav")], 30, f"Premiere's export wrote no file ({r.get('result')})")


# ── pass log (shared with the panel's Undo button) ─────────────────────────
def events():
    if not PASSES.exists():
        return []
    out = []
    for line in PASSES.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def log_event(e):
    STATE.mkdir(exist_ok=True)
    with PASSES.open("a") as f:
        f.write(json.dumps(e) + "\n")


def new_pass(kind, q, **data):
    n = 1 + max((e.get("pass", 0) for e in events() if e.get("type") == "pass"), default=0)
    log_event({"type": "pass", "pass": n, "kind": kind, "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
               "sequence": q["name"], "sequence_id": q["id"], **data})
    return n


def find_pass(pid, q):
    evs = events()
    undone = {e["pass"] for e in evs if e.get("type") == "undo"}
    live = [e for e in evs if e.get("type") == "pass" and e["pass"] not in undone and e.get("sequence_id") == q["id"]]
    if str(pid) == "last":
        if not live:
            raise RuntimeError("nothing left to undo in this sequence")
        return live[-1]
    for e in live:
        if e["pass"] == int(pid):
            return e
    raise RuntimeError(f"pass {pid} not found in this sequence (or already undone)")


# ── library + analysis ─────────────────────────────────────────────────────
def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def config():
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return {}


def sound_dirs():
    """Sound folders by source: the editor's own folders (config.json) and the Artlist Library and Epidemic Sound panels'
    download folders, read from the panels' own settings so a changed download folder is followed."""
    out = {"folders": [Path(f).expanduser() for f in config().get("folders", [])],
           "artlist": [HOME / "Downloads/Artlist Library"], "epidemic": [HOME / "Desktop/Epidemic Sound"]}
    try:
        s = json.loads(EPIDEMIC_SETTINGS.read_text())
        if s.get("downloadFolder"):
            out["epidemic"].append(Path(s["downloadFolder"]) / "Epidemic Sound")
    except (OSError, ValueError):
        pass
    try:
        for p in (json.loads(ARTLIST_SETTINGS.read_text()).get("downloadFolderPaths") or {}).values():
            p = Path(p)
            out["artlist"].append(next((a for a in (p, *p.parents) if a.name == "Artlist Library"), p))
    except (OSError, ValueError):
        pass
    return {k: sorted({p for p in v if p.is_dir()}) for k, v in out.items()}


_durs = None


def probe_durs(paths):
    """Durations in seconds, cached per file. WAV headers are read directly; everything else goes through ffprobe,
    8 at a time. The cache is written once per call, not once per file."""
    global _durs
    f = STATE / "durations.json"
    if _durs is None:
        _durs = json.loads(f.read_text()) if f.exists() else {}

    def key(p):
        st = p.stat()
        return f"{p}|{st.st_size}|{int(st.st_mtime)}"

    def measure(p):
        try:
            with wave.open(str(p)) as w:
                return round(w.getnframes() / w.getframerate(), 3)
        except Exception:
            out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                                 capture_output=True, text=True).stdout.strip()
            return round(float(out), 3) if re.fullmatch(r"[\d.]+", out) else 0.0
    ps = [Path(p) for p in paths]
    keys = {p: key(p) for p in ps}
    todo = [p for p, k in keys.items() if k not in _durs]
    if todo:
        with ThreadPoolExecutor(8) as ex:
            for p, d in zip(todo, ex.map(measure, todo)):
                _durs[keys[p]] = d
        STATE.mkdir(exist_ok=True)
        f.write_text(json.dumps(_durs))
    return [_durs[keys[p]] for p in ps]  # one per input, in order, duplicates included


def probe_dur(p):
    return probe_durs([p])[0]


def library():
    """Every sound file in the sound folders, tagged with its source. Durations are filled in later, only for matches."""
    rows, known = [], set()
    for name, dirs in sound_dirs().items():
        for d in dirs:
            for p in d.rglob("*"):
                sp = str(p)
                if p.suffix.lower() not in AUDIO_EXT or sp in known or "-temp." in p.name or p.name.startswith("._"):
                    continue
                known.add(sp)
                rel = p.relative_to(d)
                rows.append({"path": sp, "kind": "music" if re.search(r"music|song|bgm|track", f"{d.name}/{rel.parent}", re.I) else "sfx",
                             "category": str(rel.parent) if str(rel.parent) != "." else d.name,
                             "dur": None, "peak_db": None, "source": name, "hay": f"{d.name} {rel}".lower()})
    return rows


def motion(path):
    """Per-frame change of a video (mean absolute difference at 128x72 grey), cached per file. ~4x realtime for 4K."""
    p = Path(path)
    st = p.stat()
    cache = STATE / "motion" / (hashlib.md5(f"{p}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest() + ".npz")
    if cache.exists():
        z = np.load(cache)
        return z["d"].astype(np.float32), float(z["fps"])
    rate = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0", str(p)],
                          capture_output=True, text=True).stdout.strip()
    n, _, den = rate.partition("/")
    try:
        fps = float(n) / float(den or 1)
    except ValueError:
        raise RuntimeError(f"can't read the frame rate of {p.name}: is it a damaged or unfinished render?")
    errf = tempfile.TemporaryFile()  # not a pipe: a damaged file can write more errors than a pipe holds
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-hwaccel", "videotoolbox", "-i", str(p), "-vf", "scale=128:72,format=gray",
                             "-f", "rawvideo", "-"], stdout=subprocess.PIPE, stderr=errf)
    size, parts, prev = 72 * 128, [np.zeros(1, np.float32)], None
    while True:  # 256 frames at a time instead of the whole source in memory
        buf = proc.stdout.read(size * 256)
        if not buf:
            break
        x = np.frombuffer(buf[: len(buf) // size * size], np.uint8).reshape(-1, 72, 128).astype(np.float32)
        if prev is not None:
            x = np.concatenate([prev, x])
        if len(x) > 1:
            parts.append(np.abs(np.diff(x, axis=0)).mean((1, 2)))
        prev = x[-1:]
    code = proc.wait()
    errf.seek(0)
    err = errf.read().decode(errors="replace")
    errf.close()
    if code or prev is None:
        raise RuntimeError(f"could not decode {p.name}: {err.strip()[-300:]}")
    d = np.concatenate(parts)
    cache.parent.mkdir(parents=True, exist_ok=True)
    np.savez(cache, d=d.astype(np.float16), fps=fps)
    return d, fps


def motion_events(path, t0, t1):
    """Bursts of on-screen change inside a baked render between source times t0..t1: graphics entering, swapping,
    leaving. Robust to a talking head underneath: a burst has to stand 6 MADs above the file's typical change."""
    d, fps = motion(path)
    med = float(np.median(d))
    mad = float(np.median(np.abs(d - med))) + 1e-6
    on = (d - med) / mad > 6
    runs = []
    for a, b in np.flatnonzero(np.diff(np.r_[0, on.astype(np.int8), 0])).reshape(-1, 2).tolist():
        if runs and a - runs[-1][1] < 6:  # gaps under 0.25 s are the same move
            runs[-1][1] = b
        else:
            runs.append([a, b])
    out = []
    for a, b in runs:
        t, peak = a / fps, float(d[a:b].max())
        if t0 + 2 / fps < t < t1 - 2 / fps and (b - a >= 2 or peak > med + 30 * mad):
            out.append((t, "cut" if b - a <= 2 else f"motion {(b - a) / fps:.1f}s", peak))
    return out


def project_rows():
    """Audio items already in the open Premiere project, wherever they came from (e.g. dragged in from a panel)."""
    rows = []
    items = [it for it in bridge("projectItems", {"ext": sorted(AUDIO_EXT)}, timeout=120) if Path(it["path"]).exists()]
    for it, dur in zip(items, probe_durs([it["path"] for it in items])):
        p = Path(it["path"])
        rows.append({"path": str(p), "kind": "music" if dur >= 30 else "sfx", "category": f'project/{it["bin"] or "(root)"}',
                     "dur": dur, "peak_db": None, "source": "project", "hay": f'{it["bin"]} {it["name"]} {p.name}'.lower()})
    return rows


_analysis = None


def analyze(path):
    """Duration, peak, when the loudest moment happens, and the separate hits (segments) of a sound file. Cached."""
    global _analysis
    p = Path(path).expanduser()
    if not p.exists():
        raise RuntimeError(f"file not found: {p}")
    st = p.stat()
    key = f"v2|{p}|{st.st_size}|{int(st.st_mtime)}"  # v2: per-channel peaks + attacks (v1 entries were mono-downmixed)
    cache_file = STATE / "analysis.json"
    if _analysis is None:
        _analysis = json.loads(cache_file.read_text()) if cache_file.exists() else {}
    if key in _analysis:
        return _analysis[key]
    info = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate,channels",
                           "-of", "csv=p=0", str(p)], capture_output=True, text=True).stdout.strip().split(",")
    try:
        sr, ch = int(info[0]), max(int(info[1]), 1)
    except (ValueError, IndexError):
        raise RuntimeError(f"{p.name}: no audio stream")
    hop = round(sr / 100)
    T = hop / sr  # 10 ms frames
    # every channel at the file's own rate: a mono downmix hides one-sided hits (-3 dB) and cancels out-of-phase ones.
    # Read 10 s at a time so a long music bed never sits in memory whole.
    errf = tempfile.TemporaryFile()
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-t", "600", "-i", str(p), "-f", "f32le", "-"],
                            stdout=subprocess.PIPE, stderr=errf)
    fbytes, carry, envs, pks, mags = hop * ch * 4, b"", [], [], []
    while True:
        buf = proc.stdout.read(fbytes * 1000)
        if not buf:
            break
        buf = carry + buf
        use = len(buf) // fbytes * fbytes
        carry = buf[use:]
        fr = np.frombuffer(buf[:use], np.float32).reshape(-1, hop, ch)
        envs.append(20 * np.log10(np.sqrt((fr ** 2).mean(1)).max(1) + 1e-9))  # 10 ms RMS, loudest channel
        a_ = np.abs(fr)
        pks.append(20 * np.log10(a_.max((1, 2)) + 1e-9))                       # 10 ms sample peak, any channel
        mags.append(a_.max(2).reshape(-1).astype(np.float16))                  # per-sample level, for attacks
    code = proc.wait()
    errf.close()
    if code:
        raise RuntimeError(f"{p.name}: ffmpeg could not decode it")
    env, pk = np.concatenate(envs or [np.zeros(0)]), np.concatenate(pks or [np.zeros(0)])
    mag = np.concatenate(mags or [np.zeros(0, np.float16)])
    n = len(env)
    if n < 2:
        raise RuntimeError(f"{p.name}: no audio")
    samples = n * hop + len(carry) // (4 * ch)
    on = env > max(env.max() - 30, -60)
    edges = np.flatnonzero(np.diff(np.r_[0, on.astype(np.int8), 0])).reshape(-1, 2).tolist()
    runs = []
    for a, b in edges:  # gaps under 150 ms belong to the same hit
        if runs and a - runs[-1][1] < 15:
            runs[-1][1] = b
        else:
            runs.append([a, b])
    def attack(a, b):
        """First sample of the hit within 20 dB of its peak, and whether it arrives at once (a hit) or swells in."""
        top = float(pk[a:b].max())
        i = a * hop + int(np.argmax(mag[a * hop: b * hop] >= 10 ** ((top - 20) / 20)))
        f = i // hop
        jump = pk[f: f + 2].max() - pk[max(f - 3, 0): f].max(initial=-200) >= 12  # 12 dB up within 30 ms
        rise = int(np.argmax(pk[f:b] >= top - 6)) * 10                             # ms from -20 dB to -6 dB of the peak
        return round(i / sr, 4), bool(jump or rise <= 40)
    segs = []
    for a, b in runs:
        if b - a >= 3:
            at, sharp = attack(a, b)
            segs.append({"start": round(a * T, 3), "end": round(b * T, 3), "peak_t": round((a + int(np.argmax(env[a:b]))) * T, 3),
                         "attack_t": at, "sharp": sharp, "peak_db": round(float(pk[a:b].max()), 1)})
    dur = samples / sr
    if dur >= 599:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                                   capture_output=True, text=True).stdout.strip() or dur)
    info = {"dur": round(dur, 3), "peak_db": round(float(pk.max()), 1), "peak_t": round(int(np.argmax(env)) * T, 3), "segments": segs[:24]}
    _analysis[key] = info
    STATE.mkdir(exist_ok=True)
    cache_file.write_text(json.dumps(_analysis))
    return info


def prepare(it, q, busy, allowed, label):
    """One place_audio item -> what host.jsx needs: track, frame start, source range, clip level."""
    path = str(Path(it["path"]).expanduser())
    if Path(path).suffix.lower() not in AUDIO_EXT:
        raise ValueError(f"not an audio file Premiere imports: {path}")
    info = analyze(path)
    at = secs(it["at"], q)
    seg = None
    if it.get("segment") is not None:
        if not 0 <= int(it["segment"]) < len(info["segments"]):
            raise ValueError(f"segment {it['segment']} out of range: the file has {len(info['segments'])}")
        seg = info["segments"][int(it["segment"])]
    src_in = float(it["src_in"]) if it.get("src_in") is not None else (max(seg["start"] - 0.03, 0.0) if seg else None)
    src_out = float(it["src_out"]) if it.get("src_out") is not None else (min(seg["end"] + 0.15, info["dur"]) if seg else None)
    if it.get("duration"):
        src_in = src_in or 0.0
        src_out = min(src_in + float(it["duration"]), info["dur"])
    a0 = src_in or 0.0
    a1 = src_out if src_out is not None else info["dur"]
    if a1 - a0 < 0.02:
        raise ValueError("the source range is empty")
    if not seg:
        inside = [s for s in info["segments"] if a0 <= s["peak_t"] <= a1]
        seg = max(inside, key=lambda s: s["peak_db"]) if inside else None
    peak_t = min(max(seg["peak_t"] if seg else info["peak_t"], a0), a1)
    attack_t = min(max(seg["attack_t"] if seg else a0, a0), a1)
    peak_db = seg["peak_db"] if seg else info["peak_db"]
    dur = a1 - a0
    long = dur >= LONG_FILE
    align = it.get("align") or ("start" if long else "auto")
    if align == "auto":  # hits (impacts, clicks, pops) land on their attack; swells (whooshes) on their loudest moment.
        name = "/".join(Path(path).parts[-2:])  # the file and its folder name first, the sound's shape when they say nothing
        align = ("peak" if SWELL_NAMES.search(name) else "attack" if HIT_NAMES.search(name)
                 else "attack" if seg is None or seg.get("sharp", True) else "peak")
    if align not in ("start", "peak", "attack", "end"):
        raise ValueError(f"align must be auto, attack, peak, start or end, not {align!r}")
    start = at - {"start": 0.0, "peak": peak_t - a0, "attack": attack_t - a0, "end": dur}[align]
    if start < 0:
        raise ValueError(f"would start {-start:.2f}s before the sequence")

    snap = round(start * q["fps"]) / q["fps"]  # where Premiere will put it: host.jsx snaps starts to the frame grid

    def free(n):
        return all(e <= snap + 0.01 or s >= snap + dur - 0.01 for s, e in busy.get(n, []))
    trk = int(it["track"]) if it.get("track") else next((n for n in allowed if free(n)), None)
    if trk is None:
        raise ValueError(f"no free track among A{allowed} at {tc(start, q)}: allow more tracks")
    if not free(trk):
        raise ValueError(f"A{trk} is not empty at {tc(start, q)}")
    busy.setdefault(trk, []).append((snap, snap + dur))
    if it.get("level_db") is not None:
        level = float(it["level_db"])
    elif it.get("peak_db") is not None or not long:
        if peak_db < -60:
            raise ValueError(f"{Path(path).name} is silent (peak {peak_db} dBFS): pick another file or give level_db")
        level = float(it.get("peak_db", SFX_PEAK_DB)) - peak_db
    else:
        level = MUSIC_LEVEL_DB
    send = {"path": path, "file_name": Path(path).name, "track": trk, "start": start, "dur": dur, "align": align,
            "level_db": round(max(min(level, 15.0), -60.0), 1), "fade_in": float(it.get("fade_in") or 0),
            "fade_out": float(it.get("fade_out") or 0), "label": label, "name": it.get("name")}
    if src_in is not None or src_out is not None:
        send.update(src_in=a0, src_out=a1)
    return send


# ── tools: reading ─────────────────────────────────────────────────────────
@mcp.tool()
def premiere_status(reload: bool = False):
    """Start here. Open project, active sequence (fps, length, playhead), every track with its clip count, and how many
    sounds each source holds. reload=True re-reads host.jsx inside Premiere (after it was edited)."""
    if reload:
        bridge("reload")
    st = bridge("status")
    out = {"premiere": st.get("premiere"), "project": st.get("project"),
           "sounds": dict(Counter(r["source"] for r in library()))}
    if not out["sounds"]:
        out["sounds_hint"] = "No sound folders yet: ask the editor where their SFX live, then sound_folders(add=[...])."
    q = st.get("sequence")
    if not q:
        out["sequence"] = None
        out["hint"] = "No active sequence: click into the sequence in the Timeline."
        return out
    out.update(sequence=q["name"], fps=round(q["fps"], 3), duration=tc(q["duration"], q), playhead=tc(q["playhead"], q),
               frame=f'{q["width"]}x{q["height"]}',
               tracks=[f'{t["track"]} "{t["name"]}": {t["clips"]} clips' + (" (muted)" if t["muted"] else "") +
                       (" (locked)" if t["locked"] else "") for t in st["tracks"]])
    return out


@mcp.tool()
def get_timeline(start: str | float | None = None, end: str | float | None = None, tracks: list[str] | None = None,
                 levels: bool = False, paths: bool = False):
    """Clips and markers of the active sequence, grouped by track. Each clip: id, name, timecode, s=[start, end] seconds,
    file (full path with paths=True), src_in for audio, level_db with levels=True. tracks filters, e.g. ["A1", "V2"].
    Long sequences: narrow with start/end; over 400 clips returns per-track counts only."""
    st, q = current()
    a, b = secs(start, q), secs(end, q)
    tl = bridge("timeline", {"start": a, "end": b, "tracks": tracks or [], "levels": levels}, timeout=180)
    clips = tl["clips"]
    if len(clips) > 400:
        n = Counter(c["track"] for c in clips)
        return {"sequence": q["name"], "too_many": f"{len(clips)} clips: narrow with start/end or tracks", "clips_per_track": dict(n)}
    by = defaultdict(list)
    for c in clips:
        row = {"id": c["id"], "name": c["name"], "at": tc(c["start"], q), "s": [c["start"], c["end"]]}
        if c.get("nested"):
            row["nested"] = True
        elif c.get("path") and (paths or Path(c["path"]).name != c["name"]):
            row["file"] = c["path"] if paths else Path(c["path"]).name
        if c["track"].startswith("A") and c.get("in"):
            row["src_in"] = c["in"]
        for k in ("level_db", "disabled"):
            if c.get(k) is not None:
                row[k] = c[k]
        by[c["track"]].append(row)
    return {"sequence": q["name"], "fps": round(q["fps"], 3), "tracks": dict(by),
            "markers": [{"guid": m["guid"], "name": m["name"], "comment": m["comment"], "at": tc(m["start"], q), "s": m["start"]}
                        for m in tl["markers"]]}


@mcp.tool()
def find_cues(start: str | float | None = None, end: str | float | None = None, aroll_track: str = "V1",
              skip_tracks: list[str] | None = None, inside: bool = True):
    """Where sounds could go, read from the edit itself:
    enter / exit = a clip on a track above the A-roll starts / ends (graphics, B-roll, overlays);
    swap = a clip replaced by a different one on the same track; cut = the A-roll track changes to a different file
    (jump cuts inside the same file are skipped); marker = a sequence marker;
    inside = a burst of change inside a baked render (e.g. a whole section exported with its graphics): "motion 0.6s (26)" is a
    move lasting 0.6 s with strength 26 (bigger = more of the frame changes), "cut" is a hard cut inside the render.
    Renders are measured once (~4x realtime for 4K) and cached. Cues within 2 frames merge.
    Lines read: timecode, seconds, what changes, gap since the previous cue. If a caption or overlay track floods
    the list, call again with skip_tracks=["V6"]. look() at a cue before choosing its sound."""
    st, q = current()
    a = secs(start, q) or 0.0
    b = secs(end, q) or q["duration"]
    half = 0.5 / q["fps"]
    skip = set(skip_tracks or [])
    vt = [f"V{i}" for i in range(1, q["videoTracks"] + 1) if f"V{i}" not in skip]
    tl = bridge("timeline", {"start": a - 1, "end": b + 1, "tracks": vt}, timeout=180)
    by = defaultdict(list)
    for c in tl["clips"]:
        if not c.get("disabled") and not re.search(r"adjustment layer", c["name"], re.I):
            by[c["track"]].append(c)
    raw = []  # (t, track, text)
    for trk, cl in by.items():
        cl.sort(key=lambda c: c["start"])
        for i, c in enumerate(cl):
            prev, nxt = (cl[i - 1] if i else None), (cl[i + 1] if i + 1 < len(cl) else None)
            src = c.get("path") or c["name"]
            after_prev = prev is not None and abs(prev["end"] - c["start"]) < half
            changed = after_prev and (prev.get("path") or prev["name"]) != src
            if trk == aroll_track:
                if changed:
                    raw.append((c["start"], trk, f'cut {prev["name"]} -> {c["name"]}'))
                continue
            if changed:
                raw.append((c["start"], trk, f'swap {trk} {prev["name"]} -> {c["name"]}'))
            elif not after_prev:
                raw.append((c["start"], trk, f'enter {trk} "{c["name"]}"'))
            if not (nxt is not None and abs(c["end"] - nxt["start"]) < half):
                raw.append((c["end"], trk, f'exit {trk} "{c["name"]}"'))
            path, length = c.get("path") or "", c["end"] - c["start"]
            if inside and length >= 3 and Path(path).suffix.lower() in VIDEO_EXT and Path(path).exists() \
                    and c["end"] > a and c["start"] < b:
                src0 = c["in"] or 0.0
                for t, kind, peak in motion_events(path, src0, src0 + length):
                    raw.append((c["start"] + t - src0, trk, f'{kind} ({peak:.0f}) inside {trk} "{c["name"]}"'))
    raw += [(m["start"], "M", f'marker "{m["name"]}"' + (f' ({m["comment"]})' if m["comment"] else "")) for m in tl["markers"]]
    raw = sorted(r for r in raw if a <= r[0] <= b)
    merged = []
    for t, trk, text in raw:
        if merged and t - merged[-1][0] <= 2 / q["fps"]:
            merged[-1][2].append(text)
            merged[-1][1].add(trk)
        else:
            merged.append([t, {trk}, [text]])
    lines, prev_t = [], None
    for t, trks, texts in merged:
        gap = f"  (+{t - prev_t:.1f}s)" if prev_t is not None else ""
        lines.append(f"{tc(t, q)}  {t:.3f}s  " + "; ".join(texts) + gap)
        prev_t = t
    per_track = Counter(trk for _, trks, _ in merged for trk in trks)
    return {"range": f"{tc(a, q)}–{tc(b, q)}", "cues": len(lines), "per_track": dict(per_track), "lines": lines}


@mcp.tool()
def look(times: list[str | float], width: int = 960):
    """See the program monitor at up to 6 times (this moves the playhead). Check what a cue really is before choosing a sound."""
    st, q = current()
    d = STATE / "frames"
    d.mkdir(parents=True, exist_ok=True)
    out = []
    for t in times[:6]:
        s = secs(t, q)
        base = d / f"frame_{int(time.time() * 1000)}"
        bridge("frame", {"time": s, "path": str(base)}, note=f"Looking at {tc(s, q)}")
        png = wait_file([base.with_suffix(".png"), base], 20, f"no frame exported at {tc(s, q)}")
        if png.suffix != ".png":
            png = png.rename(png.with_suffix(".png"))
        subprocess.run(["sips", "-Z", str(width), str(png), "--out", str(png)], capture_output=True)
        out += [f"{tc(s, q)} ({s:.2f}s)", Image(path=str(png))]
    return out


@mcp.tool()
def transcribe(start: str | float, end: str | float, words: bool = False, model: str = "small.en"):
    """What is said between start and end: renders that range in Premiere, runs local Whisper, returns lines with
    sequence timecodes (words=True adds every word with its seconds). Roughly 10-20 s per minute of audio."""
    st, q = current()
    if not shutil.which("whisper"):
        raise RuntimeError("Whisper isn't installed: run  brew install openai-whisper  in Terminal, then try again.")
    a, b = secs(start, q), secs(end, q)
    wav = render(q, a, b, "stt")
    outdir = STATE / "transcripts"
    outdir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["whisper", str(wav), "--model", model, "--language", "en", "--word_timestamps", "True", "--fp16", "False",
                    "--output_format", "json", "--output_dir", str(outdir), "--verbose", "False"], capture_output=True, check=True)
    data = json.loads((outdir / f"{wav.stem}.json").read_text())
    ws = [w for s in data["segments"] for w in s.get("words", [])]
    lines, cur = [], []
    for w in ws:
        if cur and (w["start"] - cur[-1]["end"] > 0.6 or len(cur) >= 14):
            lines.append(cur)
            cur = []
        cur.append(w)
        if w["word"].strip()[-1:] in (".", "?", "!"):
            lines.append(cur)
            cur = []
    if cur:
        lines.append(cur)
    out = {"range": f"{tc(a, q)}–{tc(b, q)}", "lines": [f"{tc(a + l[0]['start'], q)}  {''.join(w['word'] for w in l).strip()}" for l in lines]}
    if words:
        out["words"] = [f"{w['word'].strip()}@{a + w['start']:.2f}" for w in ws]
    return out


@mcp.tool()
def search_library(query: str = "", kind: str = "sfx", category: str = "", source: str = "any",
                   recent_minutes: float | None = None, max_dur: float | None = None, min_dur: float | None = None,
                   limit: int = 15):
    """Search the editor's sounds. Sources: folders = their own sound folders (see sound_folders), artlist / epidemic =
    the download folders of the Artlist Library and Epidemic Sound panels in Premiere (new downloads appear at once),
    project = audio already imported into the open project. source="any" = all but project.
    Every query word has to appear in the file path ("whoosh low", "riser", "cash"); if none match, any word does.
    kind: sfx | music | any (music = files in folders named music / song / bgm / track). recent_minutes: only files
    saved in the last N minutes, newest first (what they just downloaded). No query, category or recent_minutes
    lists the categories (folder names)."""
    if source not in ("any", *SOURCES):
        raise ValueError(f"source must be any or one of {SOURCES}")
    rows = project_rows() if source == "project" else [r for r in library() if source in ("any", r["source"])]
    rows = [r for r in rows if kind == "any" or r["kind"] == kind]
    if recent_minutes:
        since = time.time() - recent_minutes * 60
        for r in rows:
            r["mtime"] = os.path.getmtime(r["path"]) if os.path.exists(r["path"]) else 0
        rows = sorted((r for r in rows if r["mtime"] >= since), key=lambda r: -r["mtime"])
    elif not query and not category and source != "project":
        return {"sources": dict(Counter(r["source"] for r in rows)),
                "categories": dict(sorted(Counter(r["category"].split("/")[0] for r in rows).items()))}
    if category:
        rows = [r for r in rows if category.lower() in r["category"].lower()]
    words = query.lower().split()
    hits = [r for r in rows if all(w in r["hay"] for w in words)]
    if not hits:  # loosen to any word
        hits = [r for r in rows if any(w in r["hay"] for w in words)]
    need = [r for r in hits if r["dur"] is None]
    for r, d in zip(need, probe_durs([r["path"] for r in need])):
        r["dur"] = d
    if max_dur is not None:
        hits = [r for r in hits if r["dur"] <= max_dur]
    if min_dur is not None:
        hits = [r for r in hits if r["dur"] >= min_dur]
    if words or not recent_minutes:  # recent with no query stays newest-first
        hits.sort(key=lambda r: (-sum(w in r["hay"] for w in words), r["dur"]))
    return {"matches": len(hits), "results": [{"path": r["path"], "source": r["source"], "category": r["category"],
                                                "dur": round(r["dur"], 2)} for r in hits[:limit]]}


@mcp.tool()
def sound_folders(add: list[str] | None = None, remove: list[str] | None = None):
    """The folders search_library looks in. add / remove folder paths (the editor's SFX and music folders, any depth;
    an external drive works). Artlist and Epidemic Sound panel downloads are found on their own. Returns the list."""
    cfg = config()
    folders = [str(Path(f).expanduser()) for f in cfg.get("folders", [])]
    for f in add or []:
        p = Path(f).expanduser()
        if not p.is_dir():
            raise ValueError(f"not a folder: {p}")
        if str(p) not in folders:
            folders.append(str(p))
    gone = {str(Path(f).expanduser()) for f in remove or []}
    cfg["folders"] = [f for f in folders if f not in gone]
    STATE.mkdir(exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2))
    counts = Counter(r["source"] for r in library())
    return {"folders": cfg["folders"], "sounds": dict(counts)}


@mcp.tool()
def analyze_audio(paths: list[str]):
    """Measure sound files: duration, peak dBFS (loudest channel), when the loudest moment happens (peak_t) and the
    separate hits (segments) inside multi-hit files, each with its attack_t and whether it hits at once (sharp). place_audio does this itself for alignment; call it to choose a segment."""
    return {p: analyze(p) for p in paths[:20]}


@mcp.tool()
def check_mix(start: str | float, end: str | float, spike_db: float = 6.0):
    """Listen by measurement: renders start..end from Premiere and reports EBU R128 loudness, true peak, the speech
    baseline (median momentary loudness) and every moment that jumps spike_db above it, with the short audio clips
    under it (usually a sound that is too loud). Run it after every placement pass."""
    st, q = current()
    a, b = secs(start, q), secs(end, q)
    wav = render(q, a, b, "mix")
    err = subprocess.run(["ffmpeg", "-nostats", "-i", str(wav), "-af", "ebur128=peak=true", "-f", "null", "-"],
                         capture_output=True, text=True).stderr

    def f(x):
        try:
            return max(float(x), -120.0)
        except ValueError:
            return -120.0
    T, M, P = [], [], []
    for line in err.splitlines():
        m = re.search(r"\bt:\s*([\d.]+)\s.*?\bM:\s*(\S+)", line)
        if m:
            fp = re.search(r"FTPK:\s*(.*?)\s*dBFS", line)
            T.append(float(m[1]) - 0.2)  # momentary = 400 ms window ending at t
            M.append(f(m[2]))
            P.append(max(f(x) for x in fp[1].split()) if fp else -120.0)
    if not T:
        raise RuntimeError("ffmpeg measured nothing in the render")
    M, P = np.array(M), np.array(P)

    def last(pat):
        hits = re.findall(pat, err)
        return f(hits[-1]) if hits else None
    speech = M[M > -45]
    base = float(np.median(speech)) if len(speech) else -120.0
    short = [c for c in bridge("timeline", {"start": a, "end": b, "markers": False})["clips"]
             if c["track"].startswith("A") and c["end"] - c["start"] < LONG_FILE]

    def groups(mask):
        out, cur = [], []
        for i in np.flatnonzero(mask):
            if cur and T[i] - T[cur[-1]] > 0.3:
                out.append(cur)
                cur = []
            cur.append(i)
        return out + ([cur] if cur else [])

    def describe(g):
        t0, t1 = a + T[g[0]], a + T[g[-1]]
        under = [f'{c["track"]} {c["name"]} ({c["id"]})' for c in short if c["start"] - 0.4 <= t1 and c["end"] + 0.1 >= t0]
        return {"at": tc(t0, q), "s": round(t0, 2), "over_baseline_db": round(float(M[g].max()) - base, 1),
                "peak_dbfs": round(float(P[g].max()), 1), "clips": under}
    spikes = [describe(g) for g in groups(M > base + spike_db)]
    clipping = [describe(g) for g in groups(P > -1.0)]
    return {"range": f"{tc(a, q)}–{tc(b, q)}", "integrated_lufs": last(r"I:\s+(-?[\d.]+) LUFS"),
            "lra_lu": last(r"LRA:\s+([\d.]+) LU\n"), "true_peak_dbfs": last(r"Peak:\s+(-?[\d.]+|-inf) dBFS"),
            "speech_baseline_lufs": round(base, 1),
            "spikes": spikes[:30], "spike_count": len(spikes), "clipping": clipping[:15], "file": str(wav)}


# ── tools: writing ─────────────────────────────────────────────────────────
@mcp.tool()
def place_audio(items: list[dict], tracks: list[int] | None = None, label: str = "mango", note: str = ""):
    """Place sounds: imports each file into the "Claude Sound" bin and puts it on an empty audio track. Never overwrites
    (a busy spot is an error for that item). Returns clip ids and a pass number for undo.

    items: [{path, at, ...}]
      path       a file from search_library (any wav/mp3/aif/m4a)
      at         the cue (seconds or "HH:MM:SS:FF")
      align      "auto" (default under 8 s): a hit (impact, click, pop) lands its attack on `at`, a swell (whoosh)
                 its loudest moment; or force "attack" | "peak"; "start" (default for longer files and music);
                 "end": the sound ends at `at` (risers)
      segment    index from analyze_audio, to use one hit of a multi-hit file
      src_in / src_out / duration   use part of the file (seconds into the file); a music bed: duration = cue length
      peak_db    target peak of the placed sound in dBFS (default -16 for short sounds)
      level_db   raw clip Volume level instead (default -8 for files 8 s and longer)
      fade_in / fade_out   seconds
      track      force an audio track number; otherwise the first free one in `tracks`
      name       clip name on the timeline
    tracks: audio track numbers Claude may use, e.g. [6, 7, 8]; overlapping sounds checkerboard across them. Missing
      tracks past the last one are added.
    label: label colour of the placed clips, Premiere stock name (mango, iris, caribbean, cerulean, ...).
    note: one line shown in the panel."""
    st, q = current()
    if not items:
        raise ValueError("no items")
    allowed = [int(t) for t in (tracks or [])]
    forced = [int(it["track"]) for it in items if it.get("track")]
    if not allowed and len(forced) < len(items):
        raise ValueError("pass tracks=[...] (empty audio tracks Claude may use) or a track on every item")
    need = max(allowed + forced)
    if need > q["audioTracks"]:
        r = bridge("addAudioTracks", {"count": need - q["audioTracks"]})
        if r["after"] < need:
            raise RuntimeError(f"the sequence has {r['after']} audio tracks and adding more failed: add tracks up to A{need} "
                               "in Premiere (Sequence > Add Tracks) and retry")
    tl = bridge("timeline", {"tracks": sorted({f"A{n}" for n in allowed + forced}), "markers": False}, timeout=120)
    busy = defaultdict(list)
    for c in tl["clips"]:
        busy[int(c["track"][1:])].append((c["start"], c["end"]))
    li = LABELS.index(label.lower()) if label.lower() in LABELS else LABELS.index("mango")
    sends, errors = [], []
    for i, it in enumerate(items):
        try:
            sends.append((i, prepare(it, q, busy, allowed, li)))
        except Exception as e:
            errors.append({"item": i, "error": str(e)})
    placed = []
    if sends:
        res = bridge("place", {"items": [s for _, s in sends], "bin": BIN}, note=note or f"Placing {len(sends)} sounds",
                     timeout=60 + 4 * len(sends))
        for (i, s), r in zip(sends, res):
            if r.get("ok"):
                placed.append({"item": i, "id": r["id"], "track": r["track"], "at": tc(r["start"], q), "start": r["start"],
                               "end": r["end"], "level_db": r["level_db"], "align": s["align"], "path": s["path"]})
            else:
                errors.append({"item": i, "error": r.get("error")})
    out = {"placed": [{k: v for k, v in p.items() if k != "path"} | {"file": Path(p["path"]).name} for p in placed], "errors": errors}
    if placed:
        out["pass"] = new_pass("place", q, clips=[{k: p[k] for k in ("id", "track", "start", "path")} for p in placed])
    if any(p["level_db"] > 6 for p in placed):
        out["warning"] = "some levels are above +6 dB: Premiere may cap clip Volume there; check with check_mix"
    return out


@mcp.tool()
def set_volume(ids: list[str], level_db: float | None = None, change_db: float | None = None,
               fade_in: float = 0, fade_out: float = 0, note: str = ""):
    """Change audio clip Volume: level_db sets an absolute level, change_db nudges (keeps existing fades);
    fade_in / fade_out (seconds) rebuild the fades."""
    st, q = current()
    r = bridge("setVolume", {"ids": ids, "level_db": level_db, "delta_db": change_db, "fade_in": fade_in, "fade_out": fade_out},
               note=note or f"Volume on {len(ids)} clips")
    return {"changed": r, "not_found": sorted(set(ids) - {x["id"] for x in r})}


@mcp.tool()
def remove_clips(ids: list[str] | None = None, pass_id: str | int | None = None):
    """Remove audio clips by id, or undo a whole pass (pass_id = number or "last"): its clips and its plan markers.
    Only audio clips can be removed."""
    st, q = current()
    if pass_id is None:
        if not ids:
            raise ValueError("give ids or pass_id")
        r = bridge("removeClips", {"ids": ids}, note=f"Removing {len(ids)} clips")
        return {"removed": r["removed"], "not_found": sorted(set(ids) - set(r["removed"]))}
    p = find_pass(pass_id, q)
    clips = p.get("clips", [])
    removed = bridge("removeClips", {"ids": [c["id"] for c in clips]}, note=f"Undoing pass {p['pass']}")["removed"] if clips else []
    left = [c for c in clips if c["id"] not in set(removed)]
    if left:  # clip ids change when the project is reopened: match by track + start + file
        tl = bridge("timeline", {"tracks": sorted({c["track"] for c in left}), "markers": False})["clips"]
        more = [t["id"] for c in left for t in tl if t["track"] == c["track"] and abs(t["start"] - c["start"]) < 0.02 and t.get("path") == c["path"]]
        if more:
            removed += bridge("removeClips", {"ids": more})["removed"]
    markers = bridge("deleteMarkers", {"guids": p["markers"]})["deleted"] if p.get("markers") else 0
    log_event({"type": "undo", "pass": p["pass"], "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "by": "claude"})
    return {"pass": p["pass"], "removed_clips": len(removed), "removed_markers": markers, "not_found": len(clips) - len(removed)}


@mcp.tool()
def add_markers(items: list[dict], color: str = "orange", note: str = ""):
    """Put a sound-design plan on the timeline as sequence markers so the editor can review it in Premiere before anything is
    placed. items: [{at, name, comment, color, duration}]: name = the sound ("whoosh low"), comment = file + level + why.
    Colours: green red purple orange yellow white blue cyan. Logged as a pass: remove_clips(pass_id=...) deletes the plan."""
    st, q = current()
    send = []
    for it in items:
        t = secs(it["at"], q)
        c = str(it.get("color") or color).lower()
        send.append({"time": t, "end": t + float(it["duration"]) if it.get("duration") else None, "name": it.get("name", ""),
                     "comment": it.get("comment", ""), "color": MARKER_COLORS.index(c) if c in MARKER_COLORS else 3})
    guids = bridge("addMarkers", {"items": send}, note=note or f"Plan: {len(send)} markers")
    return {"pass": new_pass("markers", q, markers=guids), "markers": len(guids)}


@mcp.tool()
def delete_markers(guids: list[str] | None = None, name_prefix: str | None = None):
    """Delete sequence markers by guid (get_timeline lists them) or by name prefix. A whole plan: remove_clips(pass_id=...)."""
    if not guids and not name_prefix:
        raise ValueError("give guids or name_prefix")
    return bridge("deleteMarkers", {"guids": guids or [], "prefix": name_prefix}, note="Deleting markers")


@mcp.tool()
def run_extendscript(code: str):
    """Escape hatch: run ExtendScript in Premiere and get the value of the last expression (plain objects, arrays,
    strings, numbers). host.jsx helpers are in scope: seq(), tracksOf(s), frameTime(s, sec), levelProp(clip),
    applyVolume(clip, {level_db}). Prefer the dedicated tools, and never delete or move the editor's clips without asking."""
    return bridge("eval", {"code": code}, note="Running ExtendScript", timeout=120)


# ── selftest ───────────────────────────────────────────────────────────────
def selftest():
    rows = []
    for t in ("ffmpeg", "ffprobe", "sips"):
        rows.append((t, bool(shutil.which(t)), shutil.which(t) or "missing"))
    rows.append(("whisper", True if shutil.which("whisper") else None,  # optional: only transcribe needs it
                 shutil.which("whisper") or "not installed (optional, only for transcripts: brew install openai-whisper)"))
    for k in PRESETS:
        try:
            rows.append((f"preset {k}", True, Path(preset(k)).name))
        except Exception as e:
            rows.append((f"preset {k}", False, str(e)))
    try:
        lib = library()
        sfx = [r for r in lib if r["kind"] == "sfx"]
        rows.append(("sounds", True if lib else None, f"{len(sfx)} sfx, {len(lib) - len(sfx)} music" if lib else
                     "none yet: tell Claude where your SFX folder is (it calls sound_folders)"))
        for src, dirs in sound_dirs().items():
            rows.append((f"  {src}", True, ", ".join(str(d) for d in dirs) or "none"))
        if sfx:
            info = analyze(sfx[0]["path"])
            rows.append(("analysis", True, f'{Path(sfx[0]["path"]).name}: {info["dur"]}s, peak {info["peak_db"]} dB, {len(info["segments"])} segment(s)'))
    except Exception as e:
        rows.append(("sounds", False, str(e)))
    try:
        st = bridge("status")
        rows.append(("premiere bridge", True, f'{st.get("project")} / {(st.get("sequence") or {}).get("name")}'))
    except Exception as e:
        rows.append(("premiere bridge", None if not (STATE / "token").exists() else False, str(e)))
    for name, ok, detail in rows:
        print(f"{ {True: 'ok ', None: '-- ', False: 'XX '}[ok] } {name:16} {detail}")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else mcp.run()
