r"""
Vinilo Server: sirve tu carpeta de música a cualquier navegador de tu red o VPN.

Uso:
    python server.py "D:\Musica"
    (o define la variable MUSIC_DIR)

Variables opcionales:
    MUSIC_DIR         carpeta con la música (por defecto ./musica)
    PORT              puerto (por defecto 8080)
    VINILO_PASSWORD   si la defines, el navegador pedirá contraseña (usuario: el que quieras)
"""
import base64
import hashlib
import hmac
import io
import collections
import difflib
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from functools import lru_cache
from pathlib import Path

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from mutagen import File as MFile

try:
    from PIL import Image
except Exception:  # Pillow es opcional: sin él las portadas se envían a tamaño original
    Image = None

BASE = Path(__file__).resolve().parent
MUSIC_DIR = Path(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("MUSIC_DIR", "musica")).expanduser().resolve()
PORT = int(os.environ.get("PORT", "8080"))
PASSWORD = os.environ.get("VINILO_PASSWORD", "")
CACHE_FILE = BASE / "library_cache.json"
PLAYLISTS_FILE = BASE / "playlists.json"
LYRICS_DIR = BASE / "lyrics_cache"
GENRES_FILE = BASE / "genres_cache.json"
LASTFM_URL = os.environ.get("LASTFM_API_URL", "https://ws.audioscrobbler.com/2.0/")
FFMPEG = (os.environ.get("FFMPEG", "").strip()
          or next((str(p) for p in (Path(__file__).resolve().parent / "ffmpeg.exe", Path(__file__).resolve().parent / "ffmpeg") if p.is_file()), "")
          or shutil.which("ffmpeg") or "")
if FFMPEG and not (Path(FFMPEG).is_file() or shutil.which(FFMPEG)):
    FFMPEG = ""   # la ruta que se ha puesto no existe
NORM_DIR = BASE / "norm_cache"
LOUD_FILE = BASE / "loudness_cache.json"
NORM_TARGET = float(os.environ.get("LOUDNESS_TARGET", "-14"))      # volumen al que se igualan las canciones (LUFS)
NORM_CACHE_GB = float(os.environ.get("NORM_CACHE_GB", "5"))        # espacio máximo de las copias normalizadas
NORM_PRERENDER = os.environ.get("NORMALIZE_PRERENDER", "0").strip().lower() in ("1", "true", "yes", "si", "sí")
SCAN_INTERVAL = int(os.environ.get("SCAN_INTERVAL", "30") or 0)   # segundos entre comprobaciones; 0 = desactivado
GENRES_DELAY = float(os.environ.get("GENRES_DELAY", "0.3"))       # pausa entre consultas a Last.fm
LYRICS_ONLINE = os.environ.get("LYRICS_ONLINE", "1").strip().lower() not in ("0", "false", "no", "off")
PL_LOCK = threading.Lock()
FAV_ID = "favs"  # la lista "Favoritas" siempre existe y no se puede borrar ni renombrar

EXT = {".mp3", ".flac", ".wav", ".ogg", ".oga", ".m4a", ".aac", ".opus", ".weba"}
MIME = {
    ".mp3": "audio/mpeg", ".flac": "audio/flac", ".wav": "audio/wav", ".ogg": "audio/ogg",
    ".oga": "audio/ogg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".opus": "audio/ogg",
    ".weba": "audio/webm",
}

app = Flask(__name__)
LOCK = threading.Lock()
TRACKS = []   # lo que ve el navegador
PATHS = {}    # id -> ruta real (nunca se envía al navegador)
TRACK_BY_ID = {}
LIB_VERSION = 0     # sube cada vez que se actualiza la biblioteca (la web lo consulta para refrescarse sola)
LIB_FP = None       # huella de la carpeta de música en el último escaneo
SCANNING = False


def natkey(s):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", s)]


def has_cover(f):
    try:
        if getattr(f, "pictures", None):
            return True
        tags = f.tags
        if tags is None:
            return False
        if any(str(k).startswith("APIC") for k in tags.keys()):
            return True
        return "covr" in tags or "metadata_block_picture" in tags
    except Exception:
        return False


META_VERSION = 4  # súbelo si cambias qué datos se leen de cada archivo: fuerza a releer la biblioteca
VARIOUS = {"various artists", "various", "varios artistas", "varios", "va", "v.a."}
FEAT = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+|\s*;\s*", re.I)


def primary_artist(name):
    """'Queen feat. X' o 'Queen; X' -> 'Queen'. No parte '&' ni '/' (Simon & Garfunkel, AC/DC)."""
    return FEAT.split(name.strip(), maxsplit=1)[0].strip() if name else ""


def read_meta(p):
    title = artist = album = album_artist = ""
    dur = 0.0
    no = 0
    genres = []
    year = 0
    cover = False
    try:
        easy = MFile(p, easy=True)
        if easy is not None:
            if getattr(easy, "info", None) is not None:
                dur = float(getattr(easy.info, "length", 0) or 0)

            def g(k):
                try:
                    v = easy.get(k)
                    return str(v[0]).strip() if v else ""
                except Exception:
                    return ""

            title, artist, album, album_artist = g("title"), g("artist"), g("album"), g("albumartist")
            try:
                for x in easy.get("genre") or []:
                    for part in re.split(r"[;/,]", str(x)):
                        gname = part.strip().lower()
                        if gname and not gname.strip("()0123456789") == "" and gname not in genres:
                            genres.append(gname)
            except Exception:
                pass
            ym = re.match(r"(\d{4})", g("date"))
            year = int(ym.group(1)) if ym else 0
            tn = g("tracknumber").split("/")[0].strip()
            no = int(tn) if tn.isdigit() else 0
        full = MFile(p)
        cover = has_cover(full) if full is not None else False
    except Exception:
        pass
    if not title:
        base = p.stem
        parts = base.split(" - ")
        if len(parts) >= 2:
            artist = artist or parts[0].strip()
            title = " - ".join(parts[1:]).strip()
        else:
            title = base
    # Artista para agrupar: el "artista del álbum" si existe (salvo recopilatorios), si no el artista principal
    group = album_artist if album_artist and album_artist.lower() not in VARIOUS else artist
    return {
        "title": title, "artist": artist, "album": album, "dur": round(dur, 1),
        "has_cover": cover, "no": no, "artist_group": primary_artist(group),
        "genres": genres[:6], "year": year,
    }


def load_cache():
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def scan():
    global TRACKS, PATHS, TRACK_BY_ID
    with LOCK:
        print(f"Leyendo biblioteca en {MUSIC_DIR} ...")
        old = load_cache()
        new = {}
        found = []
        for p in MUSIC_DIR.rglob("*"):
            try:
                if p.suffix.lower() in EXT and p.is_file():
                    found.append(p)
            except OSError:
                continue
        found.sort(key=lambda p: natkey(p.relative_to(MUSIC_DIR).as_posix()))
        tracks, paths = [], {}
        for i, p in enumerate(found, 1):
            rel = p.relative_to(MUSIC_DIR).as_posix()
            try:
                st = p.stat()
            except OSError:
                continue
            c = old.get(rel)
            if c and c.get("v") == META_VERSION and c.get("m") == st.st_mtime_ns and c.get("s") == st.st_size:
                meta = c["meta"]
            else:
                meta = read_meta(p)
            new[rel] = {"m": st.st_mtime_ns, "s": st.st_size, "v": META_VERSION, "meta": meta}
            tid = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12]
            parent = p.parent.relative_to(MUSIC_DIR).as_posix()
            folder = MUSIC_DIR.name if parent == "." else parent.replace("/", " / ")
            d = {"id": tid, "folder": folder, **meta, "added": int(st.st_mtime)}
            d["fgenres"] = list(d.get("genres", []))   # los que traen los archivos; "genres" suma los de Last.fm
            tracks.append(d)
            paths[tid] = p
            if i % 200 == 0:
                print(f"  {i}/{len(found)}")
        TRACKS, PATHS = tracks, paths
        TRACK_BY_ID = {t["id"]: t for t in tracks}
        try:
            CACHE_FILE.write_text(json.dumps(new), encoding="utf-8")
        except OSError:
            pass
        cover_bytes.cache_clear()
        print(f"Biblioteca lista: {len(tracks)} canciones.")


def extract_cover(p):
    f = MFile(p)
    if f is None:
        return None
    pics = getattr(f, "pictures", None)
    if pics:
        return pics[0].data, pics[0].mime
    tags = f.tags
    if tags is None:
        return None
    for k in list(tags.keys()):
        if str(k).startswith("APIC"):
            a = tags[k]
            return a.data, a.mime
    if "covr" in tags:
        c = tags["covr"][0]
        mime = "image/png" if getattr(c, "imageformat", 0) == 14 else "image/jpeg"
        return bytes(c), mime
    if "metadata_block_picture" in tags:
        from mutagen.flac import Picture
        pic = Picture(base64.b64decode(tags["metadata_block_picture"][0]))
        return pic.data, pic.mime
    return None


@lru_cache(maxsize=400)
def cover_bytes(path, size):
    try:
        got = extract_cover(Path(path))
    except Exception:
        return None
    if not got:
        return None
    data, mime = got
    if size and Image is not None:
        try:
            im = Image.open(io.BytesIO(data)).convert("RGB")
            im.thumbnail((size, size))
            out = io.BytesIO()
            im.save(out, "JPEG", quality=82)
            return out.getvalue(), "image/jpeg"
        except Exception:
            pass
    return data, mime


# ---------- Buscar una canción por texto (para Siri / Atajos y para ?play= en la web) ----------
def norm(s):
    s = unicodedata.normalize("NFD", s or "")
    return "".join(c for c in s if unicodedata.category(c) != "Mn").lower()


# palabras que Siri añade al dictar ("pon la canción X de Y") y que no ayudan a buscar
STOP = {"pon", "ponme", "poner", "reproduce", "reproducir", "quiero", "escuchar", "la", "el", "los", "las",
        "una", "un", "de", "del", "por", "favor", "cancion", "canciones", "tema", "musica", "algo", "play"}


def find_tracks(q):
    """Devuelve (tipo, lista de canciones). tipo: track | artist | random | none"""
    toks = [w for w in re.findall(r"\w+", norm(q)) if w not in STOP]
    if not TRACKS:
        return "none", []
    if not toks:
        return "random", random.sample(TRACKS, min(len(TRACKS), 50))
    joined = " ".join(toks)
    scored = []
    for t in TRACKS:
        title = norm(t["title"])
        artist = norm(t["artist"] + " " + t["artist_group"])
        hay = title + " " + artist + " " + norm(t["album"])
        if all(w in hay for w in toks):
            sc = sum(3 if w in title else 2 if w in artist else 1 for w in toks)
            if joined == title:
                sc += 10
            elif title.startswith(joined):
                sc += 4
            scored.append((-sc, len(title), t))
    if scored:
        scored.sort(key=lambda x: (x[0], x[1]))
        title_hit = any(all(w in norm(t["title"]) for w in toks) for _, _, t in scored)
        if not title_hit:
            by_artist = [t for _, _, t in scored if all(w in norm(t["artist_group"]) for w in toks)]
            if by_artist:
                return "artist", by_artist[:50]
        return "track", [t for _, _, t in scored[:50]]
    # sin coincidencia exacta: parecido aproximado (el dictado a veces falla letras)
    best = []
    for t in TRACKS:
        r = max(difflib.SequenceMatcher(None, joined, norm(t["title"])).ratio(),
                difflib.SequenceMatcher(None, joined, norm(t["title"] + " " + t["artist"])).ratio())
        best.append((r, t))
    best.sort(key=lambda x: -x[0])
    if best and best[0][0] >= 0.6:
        return "track", [t for r, t in best[:10] if r >= 0.6]
    return "none", []


# ---------- Canciones parecidas (radio) ----------
# Se calcula con lo que hay en tu biblioteca: géneros de las etiquetas, tus listas de reproducción
# (canciones que aparecen juntas) y, si defines LASTFM_API_KEY, los artistas parecidos de Last.fm.
LASTFM_FILE = BASE / "lastfm_cache.json"
LASTFM_MEM = {}   # artista normalizado -> (momento, {artista normalizado: parecido 0..1} | None si falló)
try:
    LASTFM_MEM = {k: (v[0], v[1]) for k, v in json.loads(LASTFM_FILE.read_text(encoding="utf-8")).items()}
except Exception:
    pass


def lastfm_similar(artist):
    key = os.environ.get("LASTFM_API_KEY", "").strip()
    if not key or not artist:
        return {}
    k = norm(artist)
    now = time.time()
    hit = LASTFM_MEM.get(k)
    if hit and now - hit[0] < (30 * 86400 if hit[1] is not None else 600):
        return hit[1] or {}
    out = None
    try:
        url = LASTFM_URL + "?" + urllib.parse.urlencode({
            "method": "artist.getsimilar", "artist": artist, "api_key": key,
            "format": "json", "limit": 100, "autocorrect": 1})
        with urllib.request.urlopen(url, timeout=4) as r:
            data = json.load(r)
        arts = (data.get("similarartists") or {}).get("artist") or []
        out = {norm(a.get("name", "")): float(a.get("match", 0) or 0) for a in arts if a.get("name")}
    except Exception:
        out = None
    LASTFM_MEM[k] = (now, out)
    if out is not None:
        try:
            ok = {kk: vv for kk, vv in LASTFM_MEM.items() if vv[1] is not None}
            LASTFM_FILE.write_text(json.dumps(ok, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return out or {}


def similar_tracks(seed, n, exclude, own_cap=2, rng=random):
    """Canciones parecidas a `seed`, de mejor a peor, sin repetir artista pegado. Devuelve (lista, motivos)."""
    total = max(len(TRACKS), 1)
    gfreq = collections.Counter(g for t in TRACKS for g in set(t.get("genres", [])))
    plmap = collections.defaultdict(dict)
    for p in pl_load():
        w = 1.5 if p.get("id") == FAV_ID else 3.0
        for tid in p.get("tracks", []):
            plmap[tid][p.get("id")] = w
    seed_pls = plmap.get(seed["id"], {})
    seed_group = norm(seed.get("artist_group", ""))
    seed_genres = set(seed.get("genres", []))
    fm = lastfm_similar(seed.get("artist_group", ""))
    cands = []
    for t in TRACKS:
        if t["id"] == seed["id"] or t["id"] in exclude:
            continue
        grp = norm(t.get("artist_group", ""))
        score, signal, why = 0.0, 0.0, set()
        shared = seed_genres & set(t.get("genres", []))
        if shared:
            v = min(8.0, sum(1 + 4 * (1 - gfreq[g] / total) for g in shared))  # género raro pesa más
            score += v; signal += v; why.add("género")
        if grp and grp in fm:
            v = 10 * fm[grp]
            score += v; signal += v; why.add("Last.fm")
        cp = sum(w for pid, w in plmap.get(t["id"], {}).items() if pid in seed_pls)
        if cp:
            score += cp; signal += cp; why.add("listas")
        if signal <= 0:
            continue
        if seed_group and grp == seed_group:
            score += 2
        if seed.get("year") and t.get("year"):
            d = abs(seed["year"] - t["year"])
            score += 2 if d <= 3 else 1 if d <= 8 else 0
        cands.append((score + rng.random() * 1.5, t, why))
    cands.sort(key=lambda x: -x[0])
    chosen, per_artist, rest = [], collections.Counter(), []
    for sc, t, why in cands:
        g = norm(t.get("artist_group", ""))
        same = bool(seed_group) and g == seed_group
        # del mismo artista que la semilla solo se cuelan 2; de los demás, hasta 3 y el resto si falta relleno
        if per_artist[g] < (own_cap if same else 3):
            per_artist[g] += 1
            chosen.append((t, why))
        elif not same:
            rest.append((t, why))
        if len(chosen) >= n:
            break
    chosen += rest[: max(0, n - len(chosen))]
    # que no suenen dos del mismo artista seguidos si se puede evitar
    ordered, pool = [], list(chosen)
    while pool:
        last = norm(ordered[-1][0].get("artist_group", "")) if ordered else seed_group
        pick = next((x for x in pool if norm(x[0].get("artist_group", "")) != last), pool[0])
        pool.remove(pick)
        ordered.append(pick)
    basis = sorted({w for _, why in ordered for w in why})
    return [t for t, _ in ordered], basis


# ---------- Letras ----------
# Orden de búsqueda: 1) archivo .lrc o .txt con el mismo nombre junto al audio, 2) letra guardada en las
# etiquetas del archivo, 3) LRCLIB (base de datos abierta de letras sincronizadas), solo si el portátil
# tiene internet y no pones LYRICS_ONLINE=0. Lo que se descarga se guarda en la carpeta lyrics_cache.
LRC_TS = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
LRC_WORD = re.compile(r"<\d+:\d+(?:[.:]\d+)?>")
LRCLIB = "https://lrclib.net/api"
LYRICS_UA = "Vinilo/1.0 (reproductor personal autoalojado)"


def parse_lrc(text):
    lines, offset = [], 0.0
    for raw in text.splitlines():
        mo = re.match(r"\s*\[offset:\s*([+-]?\d+)\s*\]", raw, re.I)
        if mo:
            offset = int(mo.group(1)) / 1000.0
            continue
        stamps = list(LRC_TS.finditer(raw))
        if not stamps:
            continue
        txt = LRC_WORD.sub("", LRC_TS.sub("", raw)).strip()
        for m in stamps:
            frac = m.group(3) or "0"
            sec = int(m.group(1)) * 60 + int(m.group(2)) + int(frac) / (10 ** len(frac))
            lines.append([round(max(0.0, sec - offset), 2), txt])
    lines.sort(key=lambda x: x[0])
    return lines


def lyrics_from_text(text, source):
    text = (text or "").strip()[:200000]
    if not text:
        return None
    synced = parse_lrc(text)
    if len(synced) >= 2:
        return {"source": source, "synced": synced, "plain": None, "instrumental": False}
    return {"source": source, "synced": None, "plain": text, "instrumental": False}


def read_text_file(f):
    raw = f.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def lrc_from_sylt(frame):
    if getattr(frame, "format", 2) != 2:  # 1 = fotogramas MPEG: no se puede convertir a segundos
        return ""
    out = []
    for text, ms in frame.text:
        sec = ms / 1000.0
        out.append(f"[{int(sec // 60):02d}:{sec % 60:05.2f}]{str(text).strip()}")
    return "\n".join(out)


def embedded_lyrics(p):
    """Letra guardada dentro de las etiquetas del archivo (ID3, MP4, Vorbis/FLAC/Opus)."""
    try:
        f = MFile(p)
        tags = getattr(f, "tags", None)
        if f is None or tags is None:
            return ""
        keys = [str(k) for k in tags.keys()]
        for k in keys:
            if k.startswith("SYLT"):
                t = lrc_from_sylt(tags[k])
                if t:
                    return t
        for k in keys:
            if k.startswith("USLT"):
                t = str(tags[k].text).strip()
                if t:
                    return t
        for name in ("\xa9lyr", "syncedlyrics", "SYNCEDLYRICS", "lyrics", "LYRICS", "unsyncedlyrics", "UNSYNCEDLYRICS"):
            try:
                v = tags.get(name)
            except Exception:
                v = None
            if v:
                t = str(v[0] if isinstance(v, (list, tuple)) else v).strip()
                if t:
                    return t
    except Exception:
        pass
    return ""


def lyrics_local(p):
    for ext, src in ((".lrc", "archivo .lrc"), (".txt", "archivo .txt")):
        f = p.with_suffix(ext)
        try:
            if f.is_file():
                res = lyrics_from_text(read_text_file(f), src)
                if res:
                    return res
        except OSError:
            pass
    return lyrics_from_text(embedded_lyrics(p), "etiquetas del archivo")


def _lrclib_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": LYRICS_UA})
    with urllib.request.urlopen(req, timeout=6) as r:
        return json.load(r)


def lyrics_online(t):
    """Devuelve (resultado | None si no hay, error: bool)."""
    artist = (t.get("artist") or t.get("artist_group") or "").strip()
    title = (t.get("title") or "").strip()
    if not title:
        return None, False
    data = None
    try:
        if artist:
            params = {"artist_name": artist, "track_name": title}
            if t.get("album"):
                params["album_name"] = t["album"]
            if t.get("dur"):
                params["duration"] = int(round(t["dur"]))
            try:
                data = _lrclib_get(f"{LRCLIB}/get?" + urllib.parse.urlencode(params))
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
        if not data:
            res = _lrclib_get(f"{LRCLIB}/search?" + urllib.parse.urlencode({"q": (artist + " " + title).strip()}))
            res = [r for r in res if isinstance(r, dict)]
            if t.get("dur"):
                res = [r for r in res if r.get("duration") and abs(float(r["duration"]) - t["dur"]) <= 5]
            data = res[0] if res else None
    except Exception:
        return None, True
    if not data:
        return None, False
    if data.get("instrumental"):
        return {"source": "LRCLIB", "synced": None, "plain": None, "instrumental": True}, False
    res = lyrics_from_text(data.get("syncedLyrics") or "", "LRCLIB") or lyrics_from_text(data.get("plainLyrics") or "", "LRCLIB")
    return res, False


def get_lyrics(tid):
    t, p = TRACK_BY_ID.get(tid), PATHS.get(tid)
    if not t or not p:
        return None
    res = lyrics_local(p)
    if res:
        return res
    cache = LYRICS_DIR / f"{tid}.json"
    try:
        c = json.loads(cache.read_text(encoding="utf-8"))
        if c.get("found"):
            return c["res"]
        if time.time() - c.get("ts", 0) < 7 * 86400:  # no volver a preguntar cada vez por lo que no existe
            return {"source": "none", "synced": None, "plain": None, "instrumental": False}
    except Exception:
        pass
    if not LYRICS_ONLINE:
        return {"source": "none", "synced": None, "plain": None, "instrumental": False}
    res, err = lyrics_online(t)
    if err:  # sin internet o LRCLIB caído: no guardar nada, se reintentará
        return {"source": "error", "synced": None, "plain": None, "instrumental": False}
    try:
        LYRICS_DIR.mkdir(exist_ok=True)
        cache.write_text(json.dumps({"found": bool(res), "res": res, "ts": time.time()}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return res or {"source": "none", "synced": None, "plain": None, "instrumental": False}


# ---------- Géneros automáticos (Last.fm) y escaneo automático ----------
GENRES_MEM = {}   # artista normalizado -> (momento, [géneros])
GENRES = {"enabled": False, "total": 0, "done": 0, "running": False, "error": False}
GENRE_EVENT = threading.Event()
try:
    _gd = json.loads(GENRES_FILE.read_text(encoding="utf-8"))
    if _gd.get("v") == 2:   # la versión 1 guardaba los géneros sin acentos: se descarta y se vuelve a pedir
        GENRES_MEM = {k: (v[0], list(v[1])) for k, v in _gd["d"].items()}
except Exception:
    pass

# etiquetas de Last.fm que no describen un género
JUNK_TAGS = {"seen live", "favorites", "favourites", "favorite", "favourite", "fav", "my favorites", "love", "loved",
             "awesome", "best", "good", "great", "amazing", "cool", "beautiful", "epic", "nice", "sexy", "classic",
             "legend", "legends", "the best", "male vocalists", "female vocalists", "male vocalist", "female vocalist",
             "under 2000 listeners", "albums i own", "my music", "all", "music", "check out", "spotify", "buy"}


def clean_tags(tags, artist):
    out, a = [], norm(artist)
    for tg in tags:
        try:
            name = str(tg.get("name", "")).strip().lower()
            cnt = int(tg.get("count", 0) or 0)
        except Exception:
            continue
        if cnt < 25 or not name or len(name) > 30 or name in JUNK_TAGS or name.isdigit() or name == a or name in out:
            continue
        out.append(name)
        if len(out) >= 5:
            break
    return out


def lastfm_top_tags(artist):
    """Géneros de un artista según Last.fm. Lanza excepción si no hay red o la clave falla."""
    key = os.environ.get("LASTFM_API_KEY", "").strip()
    url = LASTFM_URL + "?" + urllib.parse.urlencode({
        "method": "artist.gettoptags", "artist": artist, "api_key": key, "format": "json", "autocorrect": 1})
    with urllib.request.urlopen(url, timeout=6) as r:
        data = json.load(r)
    if isinstance(data, dict) and "error" in data:
        if data["error"] in (6, 7):   # artista no encontrado
            return []
        raise RuntimeError(f"Last.fm error {data['error']}")
    tags = (data.get("toptags") or {}).get("tag") or []
    if isinstance(tags, dict):
        tags = [tags]
    return clean_tags(tags, artist)


def apply_artist_genres():
    """Cada canción usa los géneros de su archivo; si no tiene, los de su artista (Last.fm). No se toca ningún archivo."""
    for t in TRACKS:
        fg = t.get("fgenres") or []
        if fg:
            t["genres"] = fg
            continue
        hit = GENRES_MEM.get(norm(t.get("artist_group", "")))
        t["genres"] = list(hit[1]) if hit else []


def genres_missing():
    now, todo = time.time(), {}
    for t in TRACKS:
        g = t.get("artist_group", "")
        if t.get("fgenres") or not g:
            continue
        k = norm(g)
        hit = GENRES_MEM.get(k)
        if hit and now - hit[0] < (90 * 86400 if hit[1] else 7 * 86400):
            continue
        todo.setdefault(k, g)
    return todo


def save_genres():
    try:
        GENRES_FILE.write_text(json.dumps({"v": 2, "d": GENRES_MEM}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def genres_pass():
    key = os.environ.get("LASTFM_API_KEY", "").strip()
    GENRES["enabled"] = bool(key)
    GENRES["error"] = False
    if not key:
        GENRES.update(total=0, done=0, running=False)
        apply_artist_genres()
        return
    todo = genres_missing()
    GENRES.update(total=len(todo), done=0, running=bool(todo))
    for k, name in todo.items():
        try:
            tags = lastfm_top_tags(name)
        except Exception:
            GENRES["error"] = True   # sin red o clave rechazada: se reintenta más tarde
            break
        GENRES_MEM[k] = (time.time(), tags)
        GENRES["done"] += 1
        if GENRES["done"] % 10 == 0:
            apply_artist_genres()
            save_genres()
        if GENRES_DELAY:
            time.sleep(GENRES_DELAY)
    apply_artist_genres()
    save_genres()
    GENRES["running"] = False


def genre_worker():
    while True:
        GENRE_EVENT.wait(timeout=1800)   # tras un escaneo, o cada 30 min para reintentar lo pendiente
        GENRE_EVENT.clear()
        try:
            genres_pass()
        except Exception:
            GENRES["running"] = False


def fingerprint():
    """Huella barata de la carpeta (nº de audios, nombres, fechas y tamaños). No depende del orden."""
    n, acc, stack = 0, 0, [str(MUSIC_DIR)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif os.path.splitext(e.name)[1].lower() in EXT:
                            st = e.stat()
                            acc = (acc + hash((e.path, st.st_mtime_ns, st.st_size))) & 0xFFFFFFFFFFFFFFFF
                            n += 1
                    except OSError:
                        pass
        except OSError:
            pass
    return n, acc


def scan_and_publish():
    global SCANNING, LIB_VERSION, LIB_FP
    SCANNING = True
    try:
        fp = fingerprint()
        scan()
        apply_artist_genres()
        LIB_FP = fp
        LIB_VERSION += 1
        globals()["PRE_IDX"] = 0
        GENRE_EVENT.set()
        NORM_EVENT.set()
    finally:
        SCANNING = False


def auto_scan_worker():
    while True:
        time.sleep(SCAN_INTERVAL)
        try:
            if SCANNING:
                continue
            fp = fingerprint()
            if fp == LIB_FP:
                continue
            time.sleep(min(5, SCAN_INTERVAL))   # por si aún se está copiando
            if fingerprint() != fp:
                continue                          # sigue cambiando: se mira otra vez en la próxima vuelta
            print("Cambios en la carpeta de música: actualizando biblioteca ...")
            scan_and_publish()
        except Exception:
            pass


# ---------- Historial de escucha y mixes automáticos ----------
HISTORY_FILE = BASE / "history.json"
HIST_LOCK = threading.Lock()
HIST = {}   # id de canción -> [veces escuchada, última vez (momento)]
try:
    HIST = {k: [int(v[0]), float(v[1])] for k, v in json.loads(HISTORY_FILE.read_text(encoding="utf-8")).items()}
except Exception:
    pass


def hist_add(tid):
    with HIST_LOCK:
        c = HIST.get(tid, [0, 0])
        HIST[tid] = [c[0] + 1, time.time()]
        try:
            tmp = HISTORY_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(HIST), encoding="utf-8")
            tmp.replace(HISTORY_FILE)
        except OSError:
            pass


def _akey(t):
    return norm(t.get("artist_group", "")) or "?"


def spread(tracks):
    """Reordena para que no suenen dos del mismo artista seguidos, si se puede."""
    out, pool = [], list(tracks)
    while pool:
        last = _akey(out[-1]) if out else None
        pick = next((x for x in pool if _akey(x) != last), pool[0])
        pool.remove(pick)
        out.append(pick)
    return out


def pick_diverse(cands, n, rng, per_artist=3, caps=None, prefer=()):
    """prefer: canciones que entran antes que el resto (se barajan aparte)."""
    first, pool = list(prefer), [t for t in cands if t not in prefer]
    rng.shuffle(first)
    rng.shuffle(pool)
    pool = first + pool
    cnt, chosen = collections.Counter(), []
    for t in pool:
        k = _akey(t)
        if cnt[k] < (caps or {}).get(k, per_artist):
            cnt[k] += 1
            chosen.append(t)
        if len(chosen) >= n:
            break
    return spread(chosen)


def _blurb(tracks):
    names = []
    for t, _ in collections.Counter((t.get("artist_group") or "").strip() for t in tracks if t.get("artist_group")).most_common():
        if t not in names:
            names.append(t)
    if not names:
        return ""
    return ", ".join(names[:3]) + (" y más" if len(names) > 3 else "")


def build_mixes(seed):
    """Listas que se generan solas con lo que hay en la biblioteca. Con la misma semilla salen igual."""
    rng = random.Random(seed)
    N = len(TRACKS)
    mixes = []

    def add(mid, title, tracks, sub=None):
        if len(tracks) < 8:
            return
        covers, seen = [], set()
        for t in tracks:
            key = t.get("album") or t["id"]
            if t.get("has_cover") and key not in seen:
                seen.add(key)
                covers.append(t["id"])
            if len(covers) == 4:
                break
        mixes.append({"id": mid, "title": title, "sub": sub if sub is not None else _blurb(tracks),
                      "tracks": [t["id"] for t in tracks], "covers": covers})

    if N < 8:
        return mixes
    add("day", "Mix del día", pick_diverse(TRACKS, 50, rng, per_artist=2))

    # favoritas y parecidas
    favs = next((p for p in pl_load() if p.get("id") == FAV_ID), None)
    fav_tracks = [TRACK_BY_ID[i] for i in (favs or {}).get("tracks", []) if i in TRACK_BY_ID]
    if len(fav_tracks) >= 5:
        seeds = rng.sample(fav_tracks, min(5, len(fav_tracks)))
        fav_ids = {t["id"] for t in fav_tracks}
        sims = []
        for sd in seeds:
            sims += similar_tracks(sd, 12, fav_ids | {t["id"] for t in sims}, own_cap=2, rng=rng)[0]
        mine = rng.sample(fav_tracks, min(15, len(fav_tracks)))
        add("favs", "Tus favoritas y parecidas", pick_diverse(mine + sims, 40, rng, per_artist=3,
                                                          caps={_akey(t): 5 for t in fav_tracks}, prefer=mine))

    # según lo que has escuchado
    plays = [(HIST[t["id"]], t) for t in TRACKS if t["id"] in HIST]
    total_plays = sum(h[0] for h, _ in plays)
    if len(plays) >= 8:
        top = sorted(plays, key=lambda x: (-x[0][0], -x[0][1]))[:40]
        add("top", "Tus más escuchadas", [t for _, t in top])
        old = [t for h, t in plays if time.time() - h[1] > 21 * 86400]
        add("forgot", "Redescubre", pick_diverse(old, 40, rng, per_artist=3))
    if total_plays >= 20:
        add("unheard", "Aún sin escuchar", pick_diverse([t for t in TRACKS if t["id"] not in HIST], 40, rng, per_artist=2))

    # por artista (solo si hay con qué completar)
    by_artist = collections.defaultdict(list)
    for t in TRACKS:
        if t.get("artist_group"):
            by_artist[_akey(t)].append(t)
    for k, ts in sorted(by_artist.items(), key=lambda kv: -len(kv[1]))[:4]:
        if len(ts) < 4:
            continue
        sd = rng.choice(ts)
        sims = similar_tracks(sd, 30, {t["id"] for t in ts}, own_cap=1, rng=rng)[0]
        if len(sims) >= 5:
            add("artist:" + k, "Mix de " + sd["artist_group"], pick_diverse(rng.sample(ts, min(10, len(ts))) + sims, 40, rng, per_artist=3, caps={k: 10}))

    # por género
    gtracks = collections.defaultdict(list)
    for t in TRACKS:
        for g in t.get("genres", []):
            gtracks[g].append(t)
    used = []
    for g, ts in sorted(gtracks.items(), key=lambda kv: -len(kv[1])):
        if len(used) >= 5:
            break
        ids = {t["id"] for t in ts}
        if len(ts) < 8 or len({_akey(t) for t in ts}) < 3 or (N > 40 and len(ts) > 0.7 * N):
            continue
        if any(len(ids & u) > 0.8 * min(len(ids), len(u)) for u in used):
            continue   # casi las mismas canciones que otro género ya elegido
        used.append(ids)
        add("genre:" + g, "Mix de " + g[:1].upper() + g[1:], pick_diverse(ts, 40, rng, per_artist=3))

    # por década
    dec = collections.defaultdict(list)
    for t in TRACKS:
        if t.get("year"):
            dec[t["year"] // 10 * 10].append(t)
    for d, ts in sorted(dec.items(), key=lambda kv: -len(kv[1]))[:3]:
        if len(ts) >= 12 and len({_akey(t) for t in ts}) >= 3:
            add(f"decade:{d}", f"Años {d % 100}" if d < 2000 else f"Años {d}", pick_diverse(ts, 40, rng, per_artist=3))

    recent = sorted(TRACKS, key=lambda t: -t.get("added", 0))[:40]
    add("new", "Añadidas hace poco", recent)
    return mixes


# ---------- Volumen parejo ----------
# Se mide el volumen de cada canción (ffmpeg, norma EBU R128) y, si se pide con ?n=1, se sirve una copia
# con la ganancia corregida (AAC 256 kbps en norm_cache). Se prepara en segundo plano: si la copia aún no
# está lista, suena el original sin esperar. Nunca se tocan tus archivos y el iPhone no necesita nada especial.
LOUD = {}                 # id -> {"m": fecha, "s": tamaño, "lufs": volumen, "peak": pico}
NORM_Q = collections.deque()
NORM_QSET = set()
NORM_LOCK = threading.Lock()
NORM_EVENT = threading.Event()
NORM_FAIL = set()         # canciones que ffmpeg no ha podido procesar (no se reintentan)
NORM = {"available": bool(FFMPEG), "pending": 0, "busy": False}
NORM_CUR = None
PRE_IDX = 0
try:
    LOUD = json.loads(LOUD_FILE.read_text(encoding="utf-8"))
except Exception:
    pass


def run_ffmpeg(args, timeout):
    cmd = [FFMPEG, "-nostdin", "-hide_banner"] + args
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x00004000 | 0x08000000   # prioridad baja y sin ventana negra
    elif shutil.which("nice"):
        cmd = ["nice", "-n", "10"] + cmd                  # que no le quite CPU al reproductor
    return subprocess.run(cmd, capture_output=True, timeout=timeout, **kw)


def analyze_loudness(path, dur):
    """Volumen integrado (LUFS) y pico real (dBFS). En canciones largas se mide un trozo de 90 s del medio."""
    args = ["-nostats"]
    if dur and dur > 200:
        args += ["-ss", f"{dur * 0.3:.1f}", "-t", "90"]
    args += ["-i", str(path), "-vn", "-af", "ebur128=peak=true:framelog=quiet", "-f", "null", "-"]
    out = run_ffmpeg(args, 240).stderr.decode("utf-8", "replace")
    seg = out[out.rfind("Summary:"):] if "Summary:" in out else out
    mi = re.search(r"I:\s+(-?\d+(?:\.\d+)?)\s+LUFS", seg)
    mp = re.search(r"Peak:\s+(-?\d+(?:\.\d+)?)\s+dBFS", seg)
    if not mi or float(mi.group(1)) <= -69:   # sin audio o silencio
        return None
    return {"lufs": float(mi.group(1)), "peak": float(mp.group(1)) if mp else None}


def norm_gain(e):
    """Decibelios que hay que sumar (o restar) para llegar al volumen objetivo, sin pasar de -1 dB de pico."""
    if not e or e.get("lufs") is None:
        return None
    g = NORM_TARGET - e["lufs"]
    if g > 0 and e.get("peak") is not None:
        g = min(g, max(0.0, -1.0 - e["peak"]))   # subir solo hasta donde no haya distorsión
    return round(g, 1)


def norm_dest(tid, g):
    return NORM_DIR / f"{tid}_{int(round(g * 10))}.m4a"


def _loud_entry(tid):
    """Medición guardada de una canción (solo si el archivo sigue igual)."""
    p = PATHS.get(tid)
    e = LOUD.get(tid)
    if not p or not e:
        return None
    try:
        st = p.stat()
    except OSError:
        return None
    return e if e.get("m") == st.st_mtime_ns and e.get("s") == st.st_size else None


def norm_ready(tid):
    """True si no hay nada pendiente: o no hace falta corregirla, o su copia ya existe."""
    e = _loud_entry(tid)
    if e is None:
        return tid in NORM_FAIL
    g = norm_gain(e)
    return g is None or abs(g) < 1.0 or norm_dest(tid, g).exists()


def norm_lookup(tid):
    """Ruta de la copia normalizada si está lista; si no, la encarga y devuelve None (suena el original)."""
    if not NORM["available"] or tid not in PATHS or tid in NORM_FAIL:
        return None
    e = _loud_entry(tid)
    if e:
        g = norm_gain(e)
        if g is None or abs(g) < 1.0:
            return None
        dest = norm_dest(tid, g)
        if dest.exists():
            try:
                os.utime(dest)   # se usa: los más antiguos son los que se borran primero
            except OSError:
                pass
            return dest
    norm_enqueue([tid], front=True)
    return None


def norm_enqueue(tids, front=False):
    if not NORM["available"]:
        return 0
    n = 0
    with NORM_LOCK:
        for tid in (reversed(tids) if front else tids):
            if tid == NORM_CUR or tid in NORM_FAIL or tid not in PATHS:
                continue
            if tid in NORM_QSET:
                if not front:
                    continue
                NORM_Q.remove(tid)
            else:
                NORM_QSET.add(tid)
            (NORM_Q.appendleft if front else NORM_Q.append)(tid)
            n += 1
        NORM["pending"] = len(NORM_Q) + (1 if NORM["busy"] else 0)
    if n:
        NORM_EVENT.set()
    return n


def save_loud():
    try:
        LOUD_FILE.write_text(json.dumps(LOUD), encoding="utf-8")
    except OSError:
        pass


def norm_trim():
    """Si las copias pasan del límite, se borran las menos usadas."""
    try:
        files = [(f.stat().st_mtime, f.stat().st_size, f) for f in NORM_DIR.glob("*.m4a")]
    except OSError:
        return
    limit, total = NORM_CACHE_GB * 1024 ** 3, sum(sz for _, sz, _ in files)
    if total <= limit:
        return
    for _, sz, f in sorted(files, key=lambda x: x[0]):
        try:
            f.unlink()
            total -= sz
        except OSError:
            pass
        if total <= limit * 0.9:
            break


def norm_process(tid):
    t, p = TRACK_BY_ID.get(tid), PATHS.get(tid)
    if not t or not p:
        return
    e = _loud_entry(tid)
    if e is None:
        st = p.stat()
        res = analyze_loudness(p, t.get("dur"))
        e = {"m": st.st_mtime_ns, "s": st.st_size, "lufs": res["lufs"] if res else None, "peak": res["peak"] if res else None}
        LOUD[tid] = e
    g = norm_gain(e)
    if g is None or abs(g) < 1.0:
        return
    dest = norm_dest(tid, g)
    if dest.exists():
        return
    NORM_DIR.mkdir(exist_ok=True)
    tmp = NORM_DIR / (dest.name + ".part")
    r = run_ffmpeg(["-y", "-v", "error", "-i", str(p), "-vn", "-map", "0:a:0", "-af", f"volume={g}dB",
                    "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", "-f", "mp4", str(tmp)], 900)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1000:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise RuntimeError("ffmpeg no pudo crear la copia")
    tmp.replace(dest)
    norm_trim()


def _next_unprocessed():
    global PRE_IDX
    while PRE_IDX < len(TRACKS):
        tid = TRACKS[PRE_IDX]["id"]
        PRE_IDX += 1
        if not norm_ready(tid):
            return tid
    return None


def norm_worker():
    global NORM_CUR
    done = 0
    while True:
        tid = None
        with NORM_LOCK:
            if NORM_Q:
                tid = NORM_Q.popleft()
                NORM_QSET.discard(tid)
        if tid is None and NORM_PRERENDER:
            tid = _next_unprocessed()
        if tid is None:
            NORM["busy"] = False
            NORM["pending"] = 0
            if done:
                save_loud()
                done = 0
            NORM_EVENT.wait(timeout=30)
            NORM_EVENT.clear()
            continue
        NORM["busy"] = True
        NORM_CUR = tid
        NORM["pending"] = len(NORM_Q) + 1
        try:
            norm_process(tid)
        except Exception:
            NORM_FAIL.add(tid)
        NORM_CUR = None
        done += 1
        if done % 10 == 0:
            save_loud()
        NORM["pending"] = len(NORM_Q)


@app.before_request
def guard():
    if not PASSWORD:
        return None
    a = request.authorization
    if a and hmac.compare_digest((a.password or "").encode("utf-8"), PASSWORD.encode("utf-8")):
        return None
    return Response("Hace falta contraseña", 401, {"WWW-Authenticate": 'Basic realm="Vinilo"'})


@app.route("/")
def index():
    return send_from_directory(BASE, "index.html")


@app.route("/api/tracks")
def api_tracks():
    return jsonify(TRACKS)


@app.route("/api/rescan", methods=["POST"])
def api_rescan():
    scan_and_publish()
    return jsonify({"count": len(TRACKS)})


@app.route("/api/status")
def api_status():
    return jsonify({"version": LIB_VERSION, "scanning": SCANNING, "tracks": len(TRACKS),
                    "genres": dict(GENRES), "autoscan": SCAN_INTERVAL > 0,
                    "normalize": {"available": NORM["available"], "pending": NORM["pending"], "target": NORM_TARGET}})


@app.route("/api/find")
def api_find():
    kind, tracks = find_tracks(request.args.get("q", ""))
    return jsonify({"type": kind, "tracks": tracks[:50]})


@app.route("/api/similar", methods=["POST"])
def api_similar():
    body = request.get_json(silent=True) or {}
    seed = TRACK_BY_ID.get(str(body.get("id", "")))
    if not seed:
        abort(404)
    n = body.get("n", 40)
    n = min(max(n if isinstance(n, int) else 40, 1), 100)
    ex = body.get("exclude", [])
    exclude = {x for x in ex if isinstance(x, str)} if isinstance(ex, list) else set()
    own = body.get("own", 2)
    own = min(max(own if isinstance(own, int) else 2, 1), 10)
    tracks, basis = similar_tracks(seed, n, exclude, own)
    return jsonify({"quality": "ok" if tracks else "none", "basis": basis, "tracks": tracks})


@app.route("/api/lyrics/<tid>")
def api_lyrics(tid):
    res = get_lyrics(tid)
    if res is None:
        abort(404)
    return jsonify(res)


@app.route("/api/mixes")
def api_mixes():
    seed = request.args.get("seed", type=int)
    if seed is None:
        seed = int(time.time() // 86400)   # un mix distinto cada día, igual durante todo el día
    return jsonify({"seed": seed, "mixes": build_mixes(seed)})


@app.route("/api/played", methods=["POST"])
def api_played():
    tid = str((request.get_json(silent=True) or {}).get("id", ""))
    if tid not in TRACK_BY_ID:
        abort(404)
    hist_add(tid)
    return jsonify({"ok": True})


@app.route("/api/prepare", methods=["POST"])
def api_prepare():
    """La web avisa de las canciones que van a sonar para que su copia normalizada esté lista antes."""
    ids = (request.get_json(silent=True) or {}).get("ids", [])
    ids = [i for i in ids if isinstance(i, str) and i in PATHS][:12] if isinstance(ids, list) else []
    queued = norm_enqueue([i for i in ids if not norm_ready(i)], front=True)
    return jsonify({"queued": queued, "available": NORM["available"]})


@app.route("/api/play")
def api_play():
    """Devuelve directamente el audio de la mejor coincidencia (pensado para un Atajo de iPhone)."""
    kind, tracks = find_tracks(request.args.get("q", ""))
    if not tracks:
        abort(404, description="No encontré esa canción")
    t = tracks[0] if kind == "track" else random.choice(tracks)
    p = PATHS.get(t["id"])
    if not p:
        abort(404)
    name = (t["artist"] + " - " if t["artist"] else "") + t["title"] + p.suffix.lower()
    return send_file(p, mimetype=MIME.get(p.suffix.lower(), "application/octet-stream"),
                     conditional=True, download_name=name)


@app.route("/api/stream/<tid>")
def api_stream(tid):
    p = PATHS.get(tid)
    if not p:
        abort(404)
    if request.args.get("n") == "1":   # volumen parejo
        np_ = norm_lookup(tid)
        if np_:
            return send_file(np_, mimetype="audio/mp4", conditional=True, max_age=3600)
    # conditional=True activa las peticiones Range: permite saltar a mitad de canción
    return send_file(p, mimetype=MIME.get(p.suffix.lower(), "application/octet-stream"), conditional=True, max_age=3600)


@app.route("/api/cover/<tid>")
def api_cover(tid):
    p = PATHS.get(tid)
    if not p:
        abort(404)
    size = request.args.get("s", type=int)
    size = min(size, 600) if size else None
    got = cover_bytes(str(p), size)
    if not got:
        abort(404)
    data, mime = got
    return Response(data, mimetype=mime, headers={"Cache-Control": "public, max-age=86400"})


# ---------- Listas de reproducción (se guardan en playlists.json, compartidas por todos tus dispositivos) ----------
def pl_load():
    try:
        data = json.loads(PLAYLISTS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def pl_save(data):
    tmp = PLAYLISTS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(PLAYLISTS_FILE)


@app.route("/api/playlists", methods=["GET"])
def api_pl_list():
    with PL_LOCK:
        data = pl_load()
        if not any(p.get("id") == FAV_ID for p in data):
            data.insert(0, {"id": FAV_ID, "name": "Favoritas", "tracks": []})
            pl_save(data)
    return jsonify(data)


@app.route("/api/playlists", methods=["POST"])
def api_pl_create():
    name = str((request.get_json(silent=True) or {}).get("name", "")).strip()[:80]
    if not name:
        abort(400)
    with PL_LOCK:
        data = pl_load()
        tracks = (request.get_json(silent=True) or {}).get("tracks", [])
        tracks = [t for t in tracks if isinstance(t, str)][:5000] if isinstance(tracks, list) else []
        pl = {"id": uuid.uuid4().hex[:10], "name": name, "tracks": tracks}
        data.append(pl)
        pl_save(data)
    return jsonify(pl)


@app.route("/api/playlists/<pid>", methods=["PUT"])
def api_pl_update(pid):
    body = request.get_json(silent=True) or {}
    with PL_LOCK:
        data = pl_load()
        pl = next((p for p in data if p.get("id") == pid), None)
        if pl is None:
            abort(404)
        if pid != FAV_ID and isinstance(body.get("name"), str) and body["name"].strip():
            pl["name"] = body["name"].strip()[:80]
        if isinstance(body.get("tracks"), list):
            pl["tracks"] = [t for t in body["tracks"] if isinstance(t, str)][:5000]
        pl_save(data)
    return jsonify(pl)


@app.route("/api/playlists/<pid>", methods=["DELETE"])
def api_pl_delete(pid):
    if pid == FAV_ID:
        abort(400)
    with PL_LOCK:
        data = pl_load()
        if not any(p.get("id") == pid for p in data):
            abort(404)
        pl_save([p for p in data if p.get("id") != pid])
    return jsonify({"ok": True})


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    if not MUSIC_DIR.is_dir():
        sys.exit(f"No existe la carpeta de música: {MUSIC_DIR}\nPásala como argumento: python server.py \"D:\\Musica\"")
    scan_and_publish()
    threading.Thread(target=genre_worker, daemon=True).start()
    GENRE_EVENT.set()
    if SCAN_INTERVAL > 0:
        threading.Thread(target=auto_scan_worker, daemon=True).start()
    if NORM["available"]:
        for f in NORM_DIR.glob("*.part") if NORM_DIR.exists() else []:
            f.unlink()
        threading.Thread(target=norm_worker, daemon=True).start()
    print()
    print(f"Abre en el móvil u otro PC:  http://{lan_ip()}:{PORT}")
    print("Con VPN usa la IP que te dé la VPN para este portátil.")
    print("Escaneo automático:", f"cada {SCAN_INTERVAL} s" if SCAN_INTERVAL > 0 else "desactivado")
    print("Géneros de Last.fm:", "activados" if os.environ.get("LASTFM_API_KEY", "").strip() else "desactivados (falta LASTFM_API_KEY)")
    print("Volumen parejo:", f"disponible (ffmpeg, objetivo {NORM_TARGET:g} LUFS)" if NORM["available"] else "no disponible (falta ffmpeg, mira el LEEME)")
    print("Contraseña:", "activada" if PASSWORD else "sin contraseña (para activarla, define VINILO_PASSWORD)")
    print("Para parar: Ctrl+C\n")
    try:
        from waitress import serve
        serve(app, host="0.0.0.0", port=PORT, threads=8)
    except ImportError:
        app.run(host="0.0.0.0", port=PORT, threaded=True)
