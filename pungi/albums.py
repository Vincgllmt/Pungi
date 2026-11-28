"""Albums incomplets : regroupe les MP3 de PUNGI_DOWNLOAD_DIR par album (tags album et artiste
de l'album), retrouve chaque album sur Deezer et liste les titres qui manquent.

Le scan ne fait que lire. Compléter un album crée un téléchargement des titres retenus,
rangé à côté des fichiers existants et taggé avec le même nom d'album, pour que les
lecteurs le regroupent avec eux.
"""

from __future__ import annotations

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import deezer
from .downloader import _has_bad_word, _norm, _similar, safe_name
from .duplicates import _VARIOUS, File, _artists, read_file, title_key
from .library import Task
from .spotify import Collection, Track

# mentions d'édition ignorées pour comparer deux noms d'album
_PAREN_RE = re.compile(r"[(\[][^)\]]*[)\]]")
_NUMBERED_RE = re.compile(r"^\d+\s*-\s")
MAX_CANDIDATES = 3  # éditions Deezer comparées par album


def _base(album: str) -> str:
    return _norm(_PAREN_RE.sub(" ", album)) or _norm(album)


def _artist_ok(names: set[str], deezer_name: str) -> bool:
    n = _norm(deezer_name)
    return bool(n) and any(a in n or n in a for a in names)


@dataclass
class Album:
    key: str
    album: str
    artist: str  # artiste de l'album, ou artiste principal à défaut
    files: list[File] = field(default_factory=list)
    status: str = "pending"  # pending | complete | incomplete | unmatched | error | queued
    match: dict | None = None
    tracks: list[dict] = field(default_factory=list)  # pistes Deezer, avec le fichier local s'il existe
    folder: str = ""
    numbered: bool = True
    job: str | None = None
    error: str | None = None

    @property
    def various(self) -> bool:
        return _norm(self.artist) in _VARIOUS or any(f.compilation for f in self.files)

    @property
    def missing(self) -> list[dict]:
        return [t for t in self.tracks if not t["present"]]

    def to_dict(self) -> dict:
        return {"key": self.key, "album": self.album, "artist": self.artist, "present": len(self.files),
                "status": self.status, "match": self.match, "tracks": self.tracks, "folder": self.folder,
                "missing": len(self.missing), "job": self.job, "error": self.error}


class Albums(Task):
    def __init__(self, root: Path, workers: int = 4) -> None:
        super().__init__(root, workers)
        self.status = "idle"  # idle | scanning | ready
        self.albums: list[Album] = []
        self.unreadable = 0
        self.min_present = 2
        self.phase = "files"  # files (lecture des tags) | deezer (recherche des albums)
        self._index: dict[str, list[File]] = {}  # titre normalisé → fichiers, toute la bibliothèque

    def to_dict(self, albums: bool = False) -> dict:
        counts = Counter(a.status for a in self.albums)
        d = {"root": str(self.root), "status": self.status, "done": self.done, "total": self.total,
             "error": self.error, "counts": counts, "min_present": self.min_present,
             "phase": self.phase, "unreadable": self.unreadable}
        if albums:
            d["albums"] = [a.to_dict() for a in self.albums]
        return d

    # ------------------------------------------------------------------ scan

    def scan(self, min_present: int = 2) -> None:
        self.min_present = max(1, min_present)
        self._start("scanning", self._scan)

    def _scan(self) -> None:
        files = [File(p, p.relative_to(self.root).as_posix()) for p in self._files()]
        self.albums, self._index, self.phase = [], {}, "files"
        self.done, self.total = 0, len(files)

        def read(f: File) -> None:
            try:
                read_file(f)
            except Exception as exc:
                f.status, f.error = "error", str(exc)[:200] or type(exc).__name__
            self._tick()

        with ThreadPoolExecutor(self.workers, thread_name_prefix="pungi-albums") as pool:
            list(pool.map(read, files))
        ok = [f for f in files if f.status == "ok"]
        self.unreadable = len(files) - len(ok)
        for f in ok:
            self._index.setdefault(f.key, []).append(f)

        groups = [a for a in self._group(ok) if len(a.files) >= self.min_present and not self._single(a)]
        self.albums = sorted(groups, key=lambda a: (_norm(a.artist), _norm(a.album)))
        self.done, self.total, self.phase = 0, len(self.albums), "deezer"

        def work(a: Album) -> None:
            try:
                self._check(a)
            except Exception as exc:
                a.status, a.error = "error", str(exc)[:200] or type(exc).__name__
            self._tick()

        with ThreadPoolExecutor(self.workers, thread_name_prefix="pungi-albums") as pool:
            list(pool.map(work, self.albums))

    @staticmethod
    def _group(files: list[File]) -> list[Album]:
        """Par nom d'album, puis par artiste de l'album. Un fichier sans artiste de l'album
        rejoint le groupe dont il partage un artiste (titres en featuring)."""
        by_album: dict[str, list[File]] = {}
        for f in files:
            if f.album:
                by_album.setdefault(_norm(f.album), []).append(f)
        albums = []
        for key, members in by_album.items():
            groups: list[tuple[set[str], Album]] = []
            # ceux qui ont un artiste de l'album d'abord : ils fixent les groupes
            for f in sorted(members, key=lambda f: not f.album_artist):
                names = {_norm(f.album_artist)} if f.album_artist else _artists(f)
                target = next((g for g in groups if g[0] & (names | _artists(f))), None)
                if target is None:
                    artist = f.album_artist or (f.artists[0] if f.artists else "")
                    target = (set(names), Album(f"{key}|{_norm(artist)}", f.album, artist))
                    groups.append(target)
                target[0].update(names)
                target[1].files.append(f)
            albums += [g[1] for g in groups]
        return albums

    @staticmethod
    def _single(a: Album) -> bool:
        """Un fichier seul dont l'album porte le nom du titre (ou noté piste 1/1) : un single."""
        return len(a.files) == 1 and a.files[0].single

    def _check(self, a: Album) -> None:
        names = {n for f in a.files for n in _artists(f)} | ({_norm(a.artist)} - {""})
        queries = [a.album] if a.various else [f"{a.artist} {a.album}", a.album]
        candidates, seen = [], set()
        for q in queries:
            for r in deezer.client.search(q, "album", 15):
                if r["id"] in seen:
                    continue
                title_ok = _base(r.get("title", "")) == _base(a.album) or _similar(r.get("title", ""), a.album) >= 0.85
                artist = (r.get("artist") or {}).get("name", "")
                if title_ok and (a.various or _artist_ok(names, artist)):
                    seen.add(r["id"])
                    candidates.append(r)
            if candidates:
                break
        if not candidates:
            a.status, a.error = "unmatched", "Album introuvable sur Deezer."
            return

        # nom exact d'abord, en écartant les éditions trop courtes pour contenir le dossier (un single
        # homonyme de l'album), puis la plus courte ; on garde ensuite celle qui contient le plus de fichiers
        candidates.sort(key=lambda r: (_norm(r.get("title", "")) != _norm(a.album),
                                       (r.get("nb_tracks") or 0) < len(a.files), r.get("nb_tracks") or 0))
        best = None
        for r in candidates[:MAX_CANDIDATES]:
            tracks = list(deezer.client.pages(f"/album/{r['id']}/tracks", limit=500))
            listing, matched = self._compare(a, tracks)
            score = (matched, _norm(r.get("title", "")) == _norm(a.album), -len(tracks))
            if best is None or score > best[0]:
                best = (score, r, listing)
        _, r, listing = best
        if best[0][0] == 0:
            a.status, a.error = "unmatched", (f"Aucun titre du dossier ne figure dans « {r.get('title')} » "
                                              f"sur Deezer.")
            return

        al = deezer.client.album(r["id"])
        a.match = {"id": al["id"], "title": al.get("title"), "artist": (al.get("artist") or {}).get("name"),
                   "link": al.get("link"), "cover": al.get("cover_medium"),
                   "cover_xl": al.get("cover_xl") or al.get("cover_big"),
                   "year": (al.get("release_date") or "")[:4] or None, "nb_tracks": len(listing)}
        a.tracks = listing
        a.status = "incomplete" if a.missing else "complete"
        if a.missing:
            self._destination(a)

    def _compare(self, a: Album, tracks: list[dict]) -> tuple[list[dict], int]:
        """Pistes Deezer de l'album, chacune avec son fichier dans le dossier s'il y est, et sinon
        un exemplaire du même titre ailleurs dans la bibliothèque."""
        local = {f.key: f for f in a.files}
        used: set[str] = set()
        listing, matched = [], 0
        for t in tracks:
            title = t.get("title", "")
            keys = {title_key(title), title_key(t.get("title_short") or title)}
            present = next((local[k] for k in keys if k in local and k not in used
                            and not _has_bad_word(local[k].title, title)), None)
            if present is None:  # orthographe un peu différente
                present = next((f for k, f in local.items() if k not in used and not _has_bad_word(f.title, title)
                                and max(_similar(title, f.title), _similar(t.get("title_short") or "", f.title)) >= 0.9),
                               None)
            elsewhere = None
            if present:
                used.add(present.key)
                matched += 1
            else:
                artist = {_norm((t.get("artist") or {}).get("name", ""))}
                # même titre et même artiste, mais pas une version live, remix, reprise…
                elsewhere = next((f for k in keys for f in self._index.get(k, [])
                                  if (_artists(f) & artist or not _artists(f)) and not _has_bad_word(f.title, title)),
                                 None)
            listing.append({
                "id": t["id"], "position": t.get("track_position"), "disc": t.get("disk_number") or 1,
                "title": title, "artist": (t.get("artist") or {}).get("name", ""),
                "duration": t.get("duration") or 0, "present": present.rel if present else None,
                "elsewhere": elsewhere.rel if elsewhere else None,
            })
        return listing, matched

    def _destination(self, a: Album) -> None:
        """Le dossier des fichiers de l'album s'il ne contient que lui, sinon un dossier à son nom."""
        folder = Counter(f.path.parent for f in a.files).most_common(1)[0][0]
        mine = {f.path for f in a.files}
        others = [p for p in folder.glob("*.mp3") if p not in mine and not p.name.endswith(".part.mp3")]
        if folder != self.root and not others:
            a.numbered = sum(bool(_NUMBERED_RE.match(f.path.name)) for f in a.files) * 2 >= len(a.files)
        else:
            folder = self.root / safe_name(a.album)
            a.numbered = True
        a.folder = folder.relative_to(self.root).as_posix() if folder != self.root else ""

    # ------------------------------------------------------------- complétion

    def collection(self, key: str, track_ids: list[int]) -> tuple[Album, Collection, Path]:
        """Titres manquants retenus d'un album, prêts à télécharger dans son dossier."""
        a = next((a for a in self.albums if a.key == key), None)
        if a is None or not a.match:
            raise KeyError("Album inconnu : relance le scan.")
        wanted = set(track_ids)
        m = a.match
        # tags alignés sur les fichiers existants : même album, même artiste de l'album
        album_artist = next((f.album_artist for f in a.files if f.album_artist), "") or m["artist"]
        tracks = []
        for t in a.missing:
            if t["id"] not in wanted:
                continue
            tracks.append(Track(spotify_id="", title=t["title"], artists=[t["artist"]],
                                duration_ms=t["duration"] * 1000, album=a.album, album_artist=album_artist,
                                cover_url=m["cover_xl"], year=m["year"] or next((f.year for f in a.files if f.year), None),
                                track_number=t["position"]))
        if not tracks:
            raise ValueError("Aucun titre manquant sélectionné.")
        name = f"{a.album} (compléter)"
        return a, Collection("album", str(m["id"]), name, a.artist, m["cover_xl"], tracks), self.root / a.folder
