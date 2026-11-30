"""Sharing, send side (docs/SHARING_PLAN.md, phase 2).

When sharing is on, every game you import is also written to a shared cloud folder (Google Drive / OneDrive /
Dropbox, synced by the cloud app) as one small zip: <folder>/<your share id>/<MatchGUID>.zip holding
game.json (the game's stored stats, nothing personal like notes, tags or file names) and track.npz (the game's
track file, when there is one). No replay file is ever shared, and the app never talks to the network: the cloud app syncs the folder.

Receive side (phase 3, below): with "receive" on, friends' files in the same folder are checked and added to your
database as shared games (origin "shared"), kept out of your own stats (store.all_matches skips them by default).

Config (config.json): share = {"enabled": bool, "receive": bool, "folder": str, "id": str, "name": str}.
"""
from __future__ import annotations

import io
import json
import os
import secrets
import threading
import zipfile
from datetime import datetime

from . import store
from .version import VERSION

FORMAT = 1
_state = {"backfill": None, "last_error": None}  # backfill progress and the last failure, for Settings
_bf_lock = threading.Lock()

# fields of a stored match that stay on your PC
_PRIVATE = {"id", "path", "note", "tags", "hidden", "edited", "deleted_at", "freed_bytes", "match_guid", "origin"}


# ---------------------------------------------------------------- settings
def settings() -> dict:
    s = dict(store.load_config().get("share") or {})
    return {"enabled": bool(s.get("enabled")), "receive": bool(s.get("receive")), "pool": bool(s.get("pool")),
            "folder": s.get("folder") or "",
            "id": s.get("id") or "", "name": s.get("name") or ""}


def pooling() -> bool:
    """Friends' shared games feed the big-picture numbers (xG model, Stats percentiles, play-style percentiles,
    friends' own histories on People). Never your own records, sessions, grades, lobby difficulty or win rate."""
    return bool((store.load_config().get("share") or {}).get("pool"))


def check_folder(folder: str) -> str | None:
    """Why a folder can't be used, or None if it's fine."""
    if not folder:
        return "Pick the shared folder first."
    if not os.path.isabs(folder):
        return "Use the folder's full path, e.g. C:\\Users\\you\\Google Drive\\RL Tracker share."
    if not os.path.isdir(folder):
        return "That folder doesn't exist. Create it in your cloud folder first (and share it with your friends)."
    real = os.path.normcase(os.path.realpath(folder))
    data = os.path.normcase(os.path.realpath(store.DATA_DIR))
    if real == data or real.startswith(data + os.sep):
        return "Pick a folder outside RL Tracker's data folder."
    if os.sep + "tagame" + os.sep in real + os.sep:
        return "Pick a folder outside Rocket League's own folders."
    return None


def save_settings(body: dict) -> dict:
    """Update the sharing settings. Turning sharing on checks the folder and makes a share id once."""
    cfg = store.load_config()
    s = dict(cfg.get("share") or {})
    if "folder" in body:
        s["folder"] = str(body["folder"] or "").strip().strip('"')[:400]
    if "name" in body:
        s["name"] = " ".join(str(body["name"] or "").split())[:40]
    if "pool" in body:  # use friends' games for the big-picture numbers (phase 4)
        s["pool"] = bool(body["pool"])
    if "receive" in body:
        if body["receive"]:
            err = check_folder(s.get("folder") or "")
            if err:
                return {"ok": False, "error": err}
        s["receive"] = bool(body["receive"])
    if "enabled" in body:
        on = bool(body["enabled"])
        if on:
            err = check_folder(s.get("folder") or "")
            if err:
                return {"ok": False, "error": err}
            if not s.get("name"):
                return {"ok": False, "error": "Add a display name so your friends know whose games these are."}
        s["enabled"] = on
    if not s.get("id"):
        s["id"] = "f-" + secrets.token_hex(6)  # random, says nothing about you; names your folder in the share
    cfg["share"] = s
    store.save_config(cfg)
    return {"ok": True, **settings()}


def suggestions() -> list[str]:
    """Usual cloud folders on this PC, to help pick the shared folder (only ones that exist)."""
    home = os.path.expanduser("~")
    cands = [os.path.join(home, "Google Drive"), os.path.join(home, "My Drive"), "G:\\My Drive", "G:\\Shared drives",
             os.path.join(home, "Dropbox"), os.environ.get("OneDrive") or os.path.join(home, "OneDrive")]
    out = []
    for c in cands:
        if c and os.path.isdir(c) and c not in out:
            out.append(c)
    return out


def _my_dir(s: dict) -> str:
    return os.path.join(s["folder"], s["id"])


# ---------------------------------------------------------------- one game
def build(mid: int) -> tuple[str, bytes] | None:
    """(MatchGUID, zip bytes) for one of your games, or None if it can't be shared
    (hidden, shared from someone else, or no MatchGUID). Games without a track file go as stats only."""
    s = settings()
    with store.conn() as c:
        r = c.execute("SELECT data, hidden, match_guid, origin FROM matches WHERE id=?", (mid,)).fetchone()
    if not r or r["hidden"] or r["origin"] != "own" or not r["match_guid"]:
        return None
    track = os.path.join(store.DATA_DIR, "tracks", f"{mid}.npz")
    has_track = os.path.isfile(track)
    data = {k: v for k, v in json.loads(r["data"]).items() if k not in _PRIVATE}
    rep = data.get("replay") or {}
    data["replay"] = {k: rep.get(k) for k in ("date", "map", "match_type")}  # no file names
    game = {"format": FORMAT, "app_version": VERSION, "sender": {"id": s["id"], "name": s["name"]},
            "match_guid": r["match_guid"], "played_at": data.get("played_at"), "has_track": has_track, "shared_at": datetime.now().isoformat(timespec="seconds"),
            "match": data}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("game.json", json.dumps(game, separators=(",", ":")))
        if has_track:
            z.write(track, "track.npz")
    return r["match_guid"], buf.getvalue()


def _safe_name(guid: str) -> str:
    return "".join(ch for ch in guid if ch.isalnum() or ch in "-_")[:64]


def export(mid: int, overwrite: bool = False) -> str:
    """Write one game to the shared folder. Returns "sent", "exists", "skipped", "off" or "error"."""
    s = settings()
    if not s["enabled"]:
        return "off"
    if check_folder(s["folder"]):
        _state["last_error"] = check_folder(s["folder"])
        return "error"
    try:
        g = build(mid)
        if not g:
            return "skipped"
        guid, blob = g
        d = _my_dir(s)
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, _safe_name(guid) + ".zip")
        if os.path.exists(dst) and not overwrite:
            return "exists"
        tmp = os.path.join(d, "." + _safe_name(guid) + ".partial")  # never read by anyone; renamed when complete
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, dst)
        _write_sender(s)
        return "sent"
    except Exception as e:  # never stops an import
        _state["last_error"] = f"{type(e).__name__}: {e}"
        return "error"


def _write_sender(s: dict):
    p = os.path.join(_my_dir(s), "sender.json")
    tmp = p + ".partial"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"format": FORMAT, "id": s["id"], "name": s["name"], "app_version": VERSION,
                   "updated": datetime.now().isoformat(timespec="seconds")}, f)
    os.replace(tmp, p)


def after_import(mid: int):
    """Called by the replay import for every new game."""
    if settings()["enabled"]:
        export(mid)


# ---------------------------------------------------------------- existing games, removal, status
def share_existing() -> dict:
    """Start sending the games already in your database (in the background)."""
    s = settings()
    if not s["enabled"]:
        return {"ok": False, "error": "Turn sharing on first."}
    with _bf_lock:
        if _state["backfill"] and _state["backfill"].get("running"):
            return {"ok": True, "already": True}
        with store.conn() as c:
            ids = [r["id"] for r in c.execute("SELECT id FROM matches WHERE origin='own' AND hidden=0 "
                                              "AND match_guid IS NOT NULL ORDER BY played_at")]
        _state["backfill"] = {"running": True, "total": len(ids), "done": 0, "sent": 0, "exists": 0, "skipped": 0, "error": 0}

    def run():
        bf = _state["backfill"]
        for mid in ids:
            if not settings()["enabled"]:
                break
            res = export(mid)
            bf[res if res in bf else "error"] += 1
            bf["done"] += 1
        bf["running"] = False
    threading.Thread(target=run, daemon=True, name="share-existing").start()
    return {"ok": True, "total": len(ids)}


def remove_mine() -> dict:
    """Stop sharing and move your folder in the share to the Recycle Bin (never a hard delete)."""
    s = settings()
    save_settings({"enabled": False})
    if not s["folder"] or not s["id"]:
        return {"ok": True, "removed": 0}
    d = _my_dir(s)
    if not os.path.isdir(d):
        return {"ok": True, "removed": 0}
    n = sum(1 for f in os.listdir(d) if f.endswith(".zip"))
    from send2trash import send2trash
    send2trash(d)
    return {"ok": True, "removed": n}


def status() -> dict:
    s = settings()
    out = {**settings(), "folder_error": check_folder(s["folder"]) if s["folder"] else None,
           "sent": 0, "sent_mb": 0.0, "backfill": _state["backfill"], "last_error": _state["last_error"],
           "suggestions": suggestions()}
    with store.conn() as c:
        out["shareable"] = c.execute("SELECT count(*) FROM matches WHERE origin='own' AND hidden=0 "
                                     "AND match_guid IS NOT NULL").fetchone()[0]
    if s["folder"] and s["id"] and os.path.isdir(_my_dir(s)):
        zs = [e for e in os.scandir(_my_dir(s)) if e.name.endswith(".zip")]
        out["sent"] = len(zs)
        out["sent_mb"] = round(sum(e.stat().st_size for e in zs) / 1e6, 1)
    out["received"] = received()
    out["import"] = _state.get("import")
    return out


# ================================================================ receive side (phase 3)
# Friends' files arrive through a synced folder anyone with access can write to, so every file is treated as
# untrusted: size limits, only known entries, a rebuilt match with only known fields, a re-saved track (no
# pickles), and stats recomputed here from the track. Nothing in the shared folder is ever changed or deleted.
import re as _re

MAX_ZIP = 8 * 1024 * 1024          # one shared game is ~1 MB
MAX_JSON = 4 * 1024 * 1024
MAX_TRACK = 64 * 1024 * 1024       # uncompressed
MAX_FRAMES = 90_000                # ~50 min at 30 fps
SETTLE_S = 10                      # a file must be unchanged this long (sync finished)
PER_PASS = 200
_SENDER_RE = _re.compile(r"^f-[0-9a-f]{12}$")
_GUID_RE = _re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_STATS = ("score", "goals", "assists", "saves", "shots")
_TRACK_ARRAYS = {  # name: (dtype, shape after the frame count; None = number of cars)
    "t": ("<f4", ()), "clock": ("<i2", ()),
    "ball_pos": ("<i2", (3,)), "ball_rot": ("<i2", (4,)), "ball_vel": ("<i2", (3,)), "ball_angvel": ("<i2", (3,)),
    "car_pos": ("<i2", (None, 3)), "car_rot": ("<i2", (None, 4)), "car_vel": ("<i2", (None, 3)),
    "car_angvel": ("<i2", (None, 3)), "car_boost": ("|u1", (None,)), "car_throttle": ("|u1", (None,)),
    "car_steer": ("|u1", (None,)), "car_state": ("|u1", (None,)),
}


class Reject(Exception):
    pass


def _db():
    with store._lock, store.conn() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS shared_files (
                path TEXT PRIMARY KEY, size INTEGER, mtime REAL, sender TEXT, match_guid TEXT,
                status TEXT, error TEXT, match_id INTEGER, seen_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS shared_senders (id TEXT PRIMARY KEY, name TEXT, updated TEXT);
        """)


def _s(v, n=64) -> str:
    if not isinstance(v, str):
        raise Reject("a text field isn't text")
    return "".join(ch for ch in v if ch.isprintable())[:n]


def _int(v, lo, hi):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or not lo <= v <= hi:
        raise Reject("a number is out of range")
    return int(v)


def clean_match(g: dict, guid: str, sender: str) -> dict:
    """The shared game rebuilt from known fields only (like a match read from your own replay)."""
    if not isinstance(g, dict) or g.get("format") != FORMAT:
        raise Reject("unknown file format (the friend may need to update RL Tracker)")
    if g.get("match_guid") != guid:
        raise Reject("the file name and its game don't match")
    m = g.get("match")
    if not isinstance(m, dict):
        raise Reject("no game in the file")
    try:
        when = datetime.fromisoformat(_s(g.get("played_at") or m.get("played_at"), 32)).replace(tzinfo=None)
    except ValueError:
        raise Reject("bad date")
    if not datetime(2015, 1, 1) <= when <= datetime.now().replace(year=datetime.now().year + 1):
        raise Reject("bad date")
    teams_in = m.get("teams")
    if not isinstance(teams_in, list) or len(teams_in) != 2:
        raise Reject("a game needs two teams")
    teams = []
    for idx, t in enumerate(teams_in):
        if not isinstance(t, dict) or not isinstance(t.get("players"), list) or len(t["players"]) > 8:  # 4v4 plus bots that replaced leavers
            raise Reject("bad team")
        ps = []
        for p in t["players"]:
            if not isinstance(p, dict) or not isinstance(p.get("stats"), dict):
                raise Reject("bad player")
            name = _s(p.get("name"))
            if not name.strip():
                raise Reject("a player has no name")
            pid = p.get("platform_id")
            q = {"name": name, "platform_id": _s(pid, 120) if pid is not None else None,
                 "replay_name": _s(p["replay_name"]) if p.get("replay_name") is not None else name,
                 "stats": {k: _int(p["stats"].get(k), 0, 100_000) for k in _STATS}}
            if p.get("bot") is True:
                q["bot"] = True
            ps.append(q)
        color = ("blue", "orange")[idx]
        teams.append({"name": color.upper(), "color": color, "score": _int(t.get("score"), 0, 99),
                      "winner": t.get("winner") is True, "players": ps})
    if not any(t["players"] for t in teams):
        raise Reject("no players")
    rep = m.get("replay") if isinstance(m.get("replay"), dict) else {}
    ts = _int(m.get("team_size"), 1, 4) or max(len(t["players"]) for t in teams)
    lp = m.get("local_player")
    return {"source": "replay", "path": "shared:" + guid, "played_at": when.isoformat(),
            "is_scoreboard": True, "is_final": True,
            "columns": [{"key": k, "label": k.upper()} for k in _STATS], "teams": teams, "team_size": ts,
            "ranked": m.get("ranked") if isinstance(m.get("ranked"), bool) else None,
            "local_player": _s(lp) if isinstance(lp, str) else None,
            "replay": {k: _s(rep[k]) for k in ("date", "map", "match_type") if isinstance(rep.get(k), str)},
            "shared_by": [sender]}


def clean_track(blob: bytes):
    """(meta, arrays, events) from a shared track.npz, checked; raises Reject."""
    import numpy as np
    try:
        infos = zipfile.ZipFile(io.BytesIO(blob)).infolist()
    except zipfile.BadZipFile:
        raise Reject("the track data is damaged")
    names = {i.filename[:-4] for i in infos if i.filename.endswith(".npy")}
    if (len(infos) != len(names) or not names <= set(_TRACK_ARRAYS) | {"meta", "events"}
            or not {"t", "meta", "events", "car_pos", "ball_pos"} <= names):
        raise Reject("unexpected track contents")
    if sum(i.file_size for i in infos) > MAX_TRACK:
        raise Reject("track data too big")
    try:
        with np.load(io.BytesIO(blob), allow_pickle=False) as z:
            arrays = {k: z[k] for k in z.files}
    except Exception:
        raise Reject("the track data can't be read")
    meta_b, events_b = arrays.pop("meta"), arrays.pop("events")
    if meta_b.dtype != np.uint8 or events_b.dtype != np.uint8 or meta_b.ndim != 1 or events_b.ndim != 1:
        raise Reject("bad track details")
    try:
        meta = json.loads(bytes(meta_b).decode("utf-8"))
        events = json.loads(bytes(events_b).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Reject("bad track details")
    if not isinstance(meta, dict) or not isinstance(events, list):
        raise Reject("bad track details")
    F = len(arrays["t"])
    if not 0 < F <= MAX_FRAMES or meta.get("frames") != F:
        raise Reject("bad track length")
    cars = arrays["car_pos"].shape[1] if arrays["car_pos"].ndim == 3 else -1
    if not 1 <= cars <= 16:
        raise Reject("bad number of cars in the track")
    for k, a in arrays.items():
        dt, tail = _TRACK_ARRAYS[k]
        want = (F,) + tuple(cars if x is None else x for x in tail)
        if a.dtype.str != dt or a.shape != want:
            raise Reject(f"bad track array {k}")
    return meta, arrays, events


def _read_one(path: str, size: int, sender: str, guid: str):
    """Check one shared file and add its game. Returns (status, note, match_id, sender name)."""
    if size > MAX_ZIP:
        raise Reject("file too big")
    with open(path, "rb") as f:
        blob = f.read(MAX_ZIP + 1)
    if len(blob) > MAX_ZIP:
        raise Reject("file too big")
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
        infos = {i.filename: i for i in zf.infolist()}
    except zipfile.BadZipFile:
        raise Reject("not a zip file (maybe still syncing)")
    if len(infos) != len(zf.infolist()) or not set(infos) <= {"game.json", "track.npz"} or "game.json" not in infos:
        raise Reject("unexpected files inside")
    if infos["game.json"].file_size > MAX_JSON or ("track.npz" in infos and infos["track.npz"].file_size > MAX_ZIP * 4):
        raise Reject("contents too big")
    try:
        g = json.loads(zf.read("game.json").decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Reject("game.json can't be read")
    match = clean_match(g, guid, sender)
    track = clean_track(zf.read("track.npz")) if "track.npz" in infos else None
    snd = g.get("sender")
    sname = _s(snd.get("name"), 40) if isinstance(snd, dict) and isinstance(snd.get("name"), str) else ""
    # the same match already here?
    with store.conn() as c:
        have = c.execute("SELECT id, origin, data FROM matches WHERE match_guid=?", (guid,)).fetchone()
    if have and have["origin"] == "own":
        return "have_it", None, have["id"], sname
    if have:
        d = json.loads(have["data"])
        if sender in (d.get("shared_by") or []):
            return "imported", None, have["id"], sname  # this friend's own file, read again (e.g. re-synced)
        else:
            d["shared_by"] = (d.get("shared_by") or []) + [sender]
            with store._lock, store.conn() as c:
                c.execute("UPDATE matches SET data=? WHERE id=?", (store._dump(d), have["id"]))
        return "duplicate", None, have["id"], sname
    from . import replay_extract, replays
    with store._lock, store.conn() as c:
        mid = c.execute("INSERT INTO matches(path, played_at, data, match_guid, origin) VALUES (?,?,?,?,'shared')",
                        (match["path"], match["played_at"], store._dump(match), guid)).lastrowid
    if track:
        try:
            tp = replay_extract.save(str(mid), *track)  # re-saved in our own format
            replays._attach_stats(mid, tp)              # advanced stats computed here, from the track
        except Exception as e:
            return "imported", f"stats only ({type(e).__name__})", mid, sname
    return "imported", None, mid, sname


def receive_scan() -> dict:
    """One pass over the shared folder: add friends' new games. Your own folder there is skipped."""
    s = dict(store.load_config().get("share") or {})
    out = {"read": 0, "imported": 0, "skipped": 0}
    if not s.get("receive") or check_folder(s.get("folder") or ""):
        return out
    _db()
    with store.conn() as c:
        known = {r["path"]: (r["size"], r["mtime"]) for r in c.execute("SELECT path, size, mtime FROM shared_files")}
    now = datetime.now().timestamp()
    todo = []
    with os.scandir(s["folder"]) as top:
        for d in top:
            if not _SENDER_RE.match(d.name) or d.name == s.get("id") or not d.is_dir(follow_symlinks=False):
                continue
            with os.scandir(d.path) as inner:
                for e in inner:
                    if not e.name.endswith(".zip") or not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                    if known.get(e.path) == (st.st_size, st.st_mtime) or now - st.st_mtime < SETTLE_S:
                        continue
                    todo.append((e.path, st.st_size, st.st_mtime, d.name, e.name[:-4]))
    for path, size, mtime, sender, guid in sorted(todo, key=lambda x: x[2])[:PER_PASS]:
        if store.space()["capped"]:
            break  # storage cap: the rest wait (they're read again once there's room)
        status, note, mid, sname = "skipped", None, None, ""
        try:
            if not _GUID_RE.match(guid):
                raise Reject("bad file name")
            status, note, mid, sname = _read_one(path, size, sender, guid)
        except Reject as e:
            note = str(e)
        except Exception as e:
            note = f"couldn't read it ({type(e).__name__})"
        with store._lock, store.conn() as c:
            c.execute("INSERT OR REPLACE INTO shared_files(path, size, mtime, sender, match_guid, status, error, match_id, seen_at) "
                      "VALUES (?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)", (path, size, mtime, sender, guid, status, note, mid))
            if sname:
                c.execute("INSERT INTO shared_senders(id, name, updated) VALUES (?,?,CURRENT_TIMESTAMP) "
                          "ON CONFLICT(id) DO UPDATE SET name=excluded.name, updated=excluded.updated", (sender, sname))
        out["read"] += 1
        if status in ("imported", "skipped"):
            out[status] += 1
    if out["imported"]:
        out["yours"] = claim_mine()
    return out


def claim_mine() -> int:
    """Friends' games you played in become your games: a game you played is yours, whoever saved the replay.
    You're found only by your account id (learned from your own replays) or a name you set in Settings, never by a
    guess, and never as the friend who shared it. The game keeps where it came from (data from_friend, path
    "shared:<guid>"). Returns how many games moved."""
    from . import stats
    cfg = store.load_config()
    names = [n for n in cfg.get("player_names") or [] if n.strip()]
    names += [a["name"] for a in cfg.get("aliases") or [] if (a.get("alias") or "").strip().lower() == "me"]
    if not names and not stats._id_config()["ids"]:
        return 0
    with store.conn() as c:
        rows = c.execute("SELECT id, data FROM matches WHERE origin='shared'").fetchall()
    if not rows:
        return 0
    by_sender = stats.sharers()["by_sender"]
    todo = []
    for r in rows:
        d = json.loads(r["data"])
        sender = (d.get("shared_by") or [None])[0]
        _ti, p = stats.find_me(d, names)
        if p is not None and p.get("platform_id") not in (by_sender.get(sender) or ()):
            d["from_friend"] = sender
            todo.append((store._dump(d), r["id"]))
    if todo:
        store.backup_named("before-friends-games-you-played")
        with store._lock, store.conn() as c:
            c.executemany("UPDATE matches SET origin='own', data=? WHERE id=? AND origin='shared'", todo)
        stats._sharers_cache.update(key=None, at=0.0)
    return len(todo)


def received() -> dict:
    """What's come in from friends, for Settings."""
    _db()
    with store.conn() as c:
        by = {r["sender"]: dict(r) for r in c.execute(
            "SELECT sender, sum(status='imported') imported, sum(status IN ('duplicate','have_it')) dupes, "
            "sum(status='skipped') skipped, max(seen_at) last FROM shared_files GROUP BY sender")}
        names = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM shared_senders")}
        bad = [dict(r) for r in c.execute("SELECT sender, match_guid, error, seen_at FROM shared_files "
                                          "WHERE status='skipped' ORDER BY seen_at DESC LIMIT 20")]
        games = c.execute("SELECT count(*) FROM matches WHERE origin='shared'").fetchone()[0]
        yours = c.execute("SELECT count(*) FROM matches WHERE origin='own' AND path LIKE 'shared:%'").fetchone()[0]
    from . import stats
    alias_ids = store.load_config().get("alias_ids") or {}
    sh = stats.sharers()["by_sender"]

    def key(sender, name):  # their profile key: your own alias for one of their accounts, else their name
        a = next((alias_ids[p] for p in sorted(sh.get(sender) or ()) if alias_ids.get(p)), None) or name
        return "@" + a.lower() if a else None
    return {"games": games, "yours": yours, "friends": [{**v, "name": names.get(k) or k, "key": key(k, names.get(k))} for k, v in by.items()],
            "problems": [{**b, "name": names.get(b["sender"]) or b["sender"]} for b in bad]}


# ================================================================ one file for a friend (no shared folder)
# "Download my games for a friend" puts every game you'd share into one zip: <your share id>/<MatchGUID>.zip, the
# same per-game files as the shared folder, plus rltracker-share.json. "Import a friend's file" reads each of
# those through the same checks as the shared folder (_read_one), so the games arrive as shared games.
BUNDLE_INFO = "rltracker-share.json"
BUNDLE_MAX_FILES = 100_000
_BUNDLE_RE = _re.compile(r"^(f-[0-9a-f]{12})/([A-Za-z0-9_-]{8,64})\.zip$")
_state["import"] = None


class _Done(Exception):
    """This game is already here: nothing to read."""
_imp_lock = threading.Lock()


def _tmp_dir() -> str:
    """The app's own scratch folder (its files are made and removed by the app; never anything of yours)."""
    d = os.path.join(store.DATA_DIR, "tmp")
    os.makedirs(d, exist_ok=True)
    return d


def _clear_tmp(prefix: str):
    for f in os.listdir(_tmp_dir()):
        if f.startswith(prefix):
            try:
                os.remove(os.path.join(_tmp_dir(), f))
            except OSError:
                pass  # still open (a download in progress): removed next time


def bundle() -> dict:
    """Write all your shareable games into one zip in the app's tmp folder. Needs your display name."""
    s = settings()
    if not s["name"]:
        return {"ok": False, "error": "Add your name first, so your friend knows whose games these are."}
    if not s["id"]:
        s = {**s, **save_settings({})}
    _clear_tmp("bundle-")
    with store.conn() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM matches WHERE origin='own' AND hidden=0 "
                                          "AND match_guid IS NOT NULL ORDER BY played_at")]
    path = os.path.join(_tmp_dir(), f"bundle-{secrets.token_hex(4)}.zip")
    n = 0
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:  # each game is already compressed
        for mid in ids:
            g = build(mid)
            if not g:
                continue
            guid, blob = g
            z.writestr(f"{s['id']}/{_safe_name(guid)}.zip", blob)
            n += 1
        z.writestr(BUNDLE_INFO, json.dumps({"format": FORMAT, "id": s["id"], "name": s["name"], "games": n,
                                            "app_version": VERSION,
                                            "made": datetime.now().isoformat(timespec="seconds")}))
    safe = "".join(ch for ch in s["name"] if ch.isalnum() or ch in " -_").strip() or "games"
    return {"ok": True, "path": path, "games": n,
            "filename": f"RL Tracker games - {safe} - {datetime.now():%Y-%m-%d}.zip"}


def import_upload(fileobj) -> dict:
    """Save an uploaded friend's file and add its games in the background (progress in status()["import"])."""
    with _imp_lock:
        if _state["import"] and _state["import"].get("running"):
            return {"ok": False, "error": "Already importing a file; wait for it to finish."}
        _state["import"] = {"running": True, "stage": "upload", "total": 0, "done": 0, "imported": 0, "dupes": 0,
                            "skipped": 0, "name": "", "error": None}
    _clear_tmp("import-")
    path = os.path.join(_tmp_dir(), f"import-{secrets.token_hex(4)}.zip")
    try:
        fileobj.save(path)
    except Exception as e:
        _state["import"].update(running=False, error=f"The upload failed ({type(e).__name__}).")
        return {"ok": False, "error": _state["import"]["error"]}
    threading.Thread(target=_import_bundle, args=(path,), daemon=True).start()
    return {"ok": True}


def _import_bundle(path: str):
    st = _state["import"]
    st["stage"] = "read"
    try:
        try:
            zf = zipfile.ZipFile(path)
            infos = zf.infolist()
        except zipfile.BadZipFile:
            raise Reject("That isn't an RL Tracker games file (not a zip).")
        if len(infos) > BUNDLE_MAX_FILES:
            raise Reject("That file has too many entries.")
        info, name = {}, ""
        if BUNDLE_INFO in {i.filename for i in infos}:
            i = zf.getinfo(BUNDLE_INFO)
            if i.file_size < 64 * 1024:
                try:
                    info = json.loads(zf.read(i).decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    info = {}
            if isinstance(info, dict) and isinstance(info.get("name"), str):
                name = _s(info["name"], 40)
        games = [(i, *m.groups()) for i in infos if (m := _BUNDLE_RE.match(i.filename))]
        if not games:
            raise Reject("No games found in that file. Use the file from \"Download my games for a friend\".")
        me = settings()["id"]
        if me and all(sender == me for _, sender, _ in games):
            raise Reject("That's your own games file. Send it to your friend to import on their PC.")
        st.update(stage="add", total=len(games), name=name)
        _db()
        store.backup_named("before-friend-import")
        one = os.path.join(_tmp_dir(), f"import-one-{secrets.token_hex(4)}.zip")
        try:
            for zi, sender, guid in games:
                if store.space()["capped"]:
                    st["error"] = "Stopped: the storage limit was reached (Settings › Storage & sessions)."
                    break
                status, note, mid, sname, again = "skipped", None, None, "", False
                try:
                    if sender == me:
                        raise Reject("your own game")
                    if zi.file_size > MAX_ZIP:
                        raise Reject("file too big")
                    with store.conn() as c:  # already here (your own copy, or this file imported before)?
                        have = c.execute("SELECT id, origin, data FROM matches WHERE match_guid=?", (guid,)).fetchone()
                    if have and (have["origin"] == "own" or sender in (json.loads(have["data"]).get("shared_by") or [])):
                        # your own copy, or this friend's game imported before (stays counted as theirs)
                        status, mid, again = ("have_it" if have["origin"] == "own" else "imported"), have["id"], True
                        raise _Done
                    with open(one, "wb") as f:
                        f.write(zf.read(zi))
                    status, note, mid, sname = _read_one(one, zi.file_size, sender, guid)
                except _Done:
                    pass
                except Reject as e:
                    note = str(e)
                except Exception as e:
                    note = f"couldn't read it ({type(e).__name__})"
                sname = sname or name
                with store._lock, store.conn() as c:
                    c.execute("INSERT OR REPLACE INTO shared_files(path, size, mtime, sender, match_guid, status, error, match_id, seen_at) "
                              "VALUES (?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)",
                              (f"file:{sender}/{guid}", zi.file_size, 0, sender, guid, status, note, mid))
                    if sname:
                        c.execute("INSERT INTO shared_senders(id, name, updated) VALUES (?,?,CURRENT_TIMESTAMP) "
                                  "ON CONFLICT(id) DO UPDATE SET name=excluded.name, updated=excluded.updated", (sender, sname))
                st["done"] += 1
                key = "dupes" if again else {"imported": "imported", "duplicate": "dupes", "have_it": "dupes"}.get(status, "skipped")
                st[key] += 1
        finally:
            try:
                os.remove(one)
            except OSError:
                pass
        zf.close()
        st["yours"] = claim_mine()
    except Reject as e:
        st["error"] = str(e)
    except Exception as e:
        st["error"] = f"Couldn't import that file ({type(e).__name__}: {e})."
    finally:
        st.update(running=False, stage="done")
        try:
            os.remove(path)
        except OSError:
            pass
