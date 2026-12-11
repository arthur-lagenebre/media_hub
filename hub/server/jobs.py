"""Tâches de fond : scan d'une bibliothèque, analyse des vidéos (ffprobe), enrichissement TMDB, nettoyage. Une seule à la fois, dans l'ordre d'arrivée.

Rien ne se lance tout seul (sauf le premier scan d'une bibliothèque vide, le rescan périodique si HUB_AUTOSCAN_HOURS le demande, et l'analyse des vidéos pas encore sondées après chaque scan) : le bouton « Mettre à jour » de l'interface est le déclencheur habituel.
"""

from __future__ import annotations

import errno
import os
import queue
import re
import stat
import threading
import time
from collections import deque
from pathlib import Path

from libraries.music import coverfile, wanted

from .. import discord, enrich, labels, request_search, scan
from ..media import probe as prober
from ..scan.common import is_album_cover

LOG_LINES = 400
PROBE_LABEL = "Analyse des vidéos"
PROBE_KEY = ("probe",)


class Job:
    def __init__(self, ident, label, func, key=None):
        self.id, self.label, self.func = ident, label, func
        self.key = label if key is None else key          # ce qui reconnaît la même demande (voir Jobs._submit) ; l'intitulé, lui, n'est que ce qu'on affiche
        self.status = "waiting"           # waiting | running | done | failed
        self.log = deque(maxlen=LOG_LINES)
        self.queued = time.time()
        self.started = self.ended = None
        self.result = None

    def line(self, text):
        self.log.append(text)

    def public(self, with_log=False):
        out = {"id": self.id, "label": self.label, "status": self.status, "queued": int(self.queued), "started": int(self.started) if self.started else None,
               "ended": int(self.ended) if self.ended else None, "result": self.result}
        if with_log:
            out["log"] = list(self.log)
        return out


class Jobs:
    def __init__(self, cfg, db):
        self.cfg, self.db = cfg, db
        self.queue = queue.Queue()
        self.history = deque(maxlen=30)
        self.counter = 0
        self.lock = threading.Lock()
        self.unreadable = set()            # les vidéos que ffprobe n'a pas su lire (voir probe_key) : pas redemandées à chaque scan, seulement au redémarrage ou quand le fichier change
        self.worker = threading.Thread(target=self._run, name="jobs", daemon=True)
        self.worker.start()

    def _submit(self, label, func, key=None, again=False, joined=("waiting", "running")):
        """Met la tâche en file, ou rend celle qui attend ou tourne déjà pour la même demande. La demande est reconnue à `key` (sans lui, à l'intitulé) : l'intitulé porte le libellé affiché
        d'une bibliothèque, que l'administrateur peut changer ou fixer à « tout » ; il ne doit jamais décider si deux demandes sont la même.
        `again` : la tâche en cours se remet elle-même en file, derrière celles qui attendent (voir probe) ; elle ne doit pas se reconnaître. `joined` : les états d'une tâche qu'on rejoint au lieu d'en mettre une autre en file."""
        key = label if key is None else key
        with self.lock:
            same = None if again else next((j for j in self.history if j.key == key and j.status in joined), None)
            if same:
                return same
            self.counter += 1
            job = Job(self.counter, label, func, key)
            self.history.appendleft(job)
        self.queue.put(job)
        return job

    def _run(self):
        while True:
            job = self.queue.get()
            job.status, job.started = "running", time.time()
            try:
                job.result = job.func(job.line)
                job.status = "done"
            except Exception as e:           # une tâche qui échoue ne doit pas arrêter les suivantes
                job.line(f"ERREUR : {request_search.without_key(e, getattr(self.cfg, 'tmdb_key', ''))}")          # la clé TMDB ne va pas au journal, que l'administrateur lit
                job.status = "failed"
            job.ended = time.time()

    # --- Les tâches --------------------------------------------------------
    def scan(self, lib):
        return self._submit(f"Mise à jour · {labels.shown(self.db, lib)}", self._then_probe(lambda log: scan.scan_library(self.db, lib, log), [lib]), ("scan", lib.id))

    def scan_all(self):
        def run(log):
            return [scan.scan_library(self.db, lib, log) for lib in self.cfg.libraries]
        return self._submit("Mise à jour · tout", self._then_probe(run, self.cfg.libraries), ("scan-all",))

    def _then_probe(self, first, libs):
        """La tâche qui fait `first` (le scan de `libs`), demande au bot Discord de relire sa bibliothèque si `libs` en a une de musique, puis met en file l'analyse des vidéos, s'il en reste à sonder et que ffprobe est là : une tâche à part, pour que le scan rende la main tout de suite."""
        def run(log):
            result = first(log)
            discord.reload_after_scan(self.cfg, libs, log)
            self.probe_pending()
            return result
        return run

    def probe_pending(self):
        """Met l'analyse des vidéos en file s'il reste à sonder et que ffprobe est là : après un scan, et au démarrage (sondes d'une version plus ancienne, analyse interrompue par un arrêt)."""
        if self.cfg.ffprobe and unprobed(self.cfg, self.db, self.unreadable):
            self.probe()

    def probe(self, again=False):
        """L'analyse des vidéos pas encore sondées ou sondées par une version plus ancienne (voir probe_videos). Elle peut durer (une médiathèque entière la première fois) : dès qu'une autre tâche attend, elle s'arrête entre deux fichiers
        et se remet en file derrière elle. Ce qui est sondé est déjà dans la base : la reprise ne refait rien."""
        def run(log):
            result = probe_videos(self.cfg, self.db, log, self.unreadable, stop=lambda: not self.queue.empty())
            if result["interrupted"]:
                self.probe(again=True)
            return result
        return self._submit(PROBE_LABEL, run, PROBE_KEY, again)

    def enrich(self, lib, force=False):
        return self._submit(f"Enrichissement TMDB · {labels.shown(self.db, lib)}", self._then_ratings(enrich.enrich_shows, lib, force), ("enrich", lib.id))

    def enrich_sagas(self, lib, force=False):
        return self._submit(f"Sagas TMDB · {labels.shown(self.db, lib)}", self._then_ratings(enrich.enrich_sagas, lib, force), ("sagas", lib.id))

    def _then_ratings(self, first, lib, force):
        """La tâche qui fait `first` (fiches des séries, sagas des films) puis la passe des notes TMDB de la même bibliothèque : un seul bilan, les échecs des deux additionnés."""
        def run(log):
            started = int(time.time())
            counts = first(self.cfg, self.db, lib, log, force)
            ratings = enrich.enrich_ratings(self.cfg, self.db, lib, log, force, since=started)          # forcé : ce que `first` vient de noter (les séries) n'est pas redemandé
            return {**counts, "rated": ratings["rated"], "failed": counts["failed"] + ratings["failed"]}
        return run

    def enrich_artists(self, lib, force=False):
        return self._submit(f"Fiches artistes · {labels.shown(self.db, lib)}", lambda log: enrich.enrich_artists(self.cfg, self.db, lib, log, force), ("artists", lib.id))

    def enrich_person(self, name, person_id, force=False):
        """Les films que TMDB attribue à une personne (`person_id` : son identifiant TMDB ; `name` : pour l'intitulé de la tâche)."""
        return self._submit(f"Films de {name}", lambda log: enrich.enrich_person(self.cfg, self.db, person_id, log, force))

    def enrich_people(self, libs, label="bibliothèques de films", force=False):
        """Les films des réalisateurs et des acteurs de premier plan de ces bibliothèques `libs` : voir enrich.enrich_people. `label` : « bibliothèques de films » ou le nom de la catégorie (« Séries »), pour l'intitulé de la tâche : une tâche par catégorie."""
        return self._submit(f"Films manquants · {label}", lambda log: enrich.enrich_people(self.cfg, self.db, libs, log, force), ("people", tuple(lib.id for lib in libs)))

    def request_posters(self):
        """Les affiches des demandes qui n'en ont pas (voir request_search.fetch_posters), lancée après chaque nouvelle demande. Seule une tâche **en attente** est rejointe :
        celle qui tourne a peut-être déjà lu les demandes, la nouvelle attendrait la suivante."""
        return self._submit(request_search.POSTERS_LABEL, lambda log: request_search.fetch_posters(self.cfg, self.db, log), ("request-posters",), joined=("waiting",))

    def cleanup(self, apply):
        def run(log):
            return clean_junk(self.cfg.libraries, apply, log)
        return self._submit("Fichiers parasites · " + ("Nettoyage" if apply else "Compter"), run)

    def snapshot(self, with_log=False):
        return [j.public(with_log) for j in list(self.history)]

    def busy(self):
        return any(j.status in ("waiting", "running") for j in list(self.history))      # une copie : _submit peut ajouter une tâche depuis un autre fil pendant la lecture

    def blocking(self):
        """Une tâche autre que l'analyse des vidéos tourne ou attend. L'analyse peut durer des heures, mais elle cède la place à toute tâche mise en file et reprend d'elle-même après un redémarrage : elle n'empêche ni le scan automatique ni de relancer le serveur."""
        return any(j.status in ("waiting", "running") and j.key != PROBE_KEY for j in list(self.history))


def probe_key(row):
    """Ce qui reconnaît un fichier tel qu'il était quand ffprobe a échoué : changé (taille, date), il sera réessayé."""
    return row["id"], row["size"], row["mtime"]


# À sonder : pas de résumé, un résumé illisible, ou d'une version plus ancienne. CASE : json_type et json_extract lèvent une erreur sur un texte qui n'est pas du JSON, et seul CASE garantit qu'ils ne le voient pas.
UNPROBED_SQL = ("SELECT id, lib, rel, size, mtime FROM entries WHERE kind='video' AND CASE WHEN json_valid(probe) "
                "THEN json_type(probe, '$.probe_version') IS NOT 'integer' OR json_extract(probe, '$.probe_version') < ? ELSE 1 END ORDER BY lib, rel")


def unprobed(cfg, db, unreadable=()):
    """[(ligne, chemin)] des vidéos des bibliothèques configurées à sonder (voir UNPROBED_SQL), sans celles que ffprobe n'a pas su lire."""
    libs = {lib.id: lib for lib in cfg.libraries}
    rows = db.query(UNPROBED_SQL, (prober.PROBE_VERSION,))
    return [(row, Path(libs[row["lib"]].path) / row["rel"]) for row in rows if row["lib"] in libs and probe_key(row) not in unreadable]


def probe_one(ffprobe, db, row, path, log):
    """Sonde un fichier et garde son résumé dans la base ; faux (et une ligne au journal) si ffprobe ne sait pas le lire : le résumé déjà gardé reste alors tel quel."""
    try:
        db.set_probe(row["id"], prober.run_ffprobe(ffprobe, path))
        return True
    except (prober.ProbeError, ValueError) as e:            # ValueError : une réponse de ffprobe qui n'est pas du JSON, ou un nombre qui n'en est pas un
        log(f"  illisible : {row['rel']} : {e}")
        return False


def probe_videos(cfg, db, log, unreadable, stop=lambda: False):
    """Sonde (ffprobe) les vidéos qui ne l'ont pas encore été, ou par une version plus ancienne, une par une : la fiche en tire qualité d'image et langues sans attendre la première lecture. Rend {probed, failed, left, interrupted}.

    Un fichier illisible est dit au journal, noté dans `unreadable` s'il existe (absent, il peut être sur un volume pas encore monté : la prochaine analyse le reprend) et n'arrête rien ; sans ffprobe, rien n'est sondé et rien n'échoue. `stop()` est demandé avant chaque fichier : vrai, on s'arrête là (`interrupted`)."""
    todo = unprobed(cfg, db, unreadable)
    if not todo:
        log("Aucune vidéo à analyser.")
        return {"probed": 0, "failed": 0, "left": 0, "interrupted": False}
    if not cfg.ffprobe:
        log("ffprobe est introuvable : les vidéos ne sont pas analysées (installe ffmpeg sur le serveur, voir deploy/README.md).")
        return {"probed": 0, "failed": 0, "left": len(todo), "interrupted": False}
    log(f"{len(todo)} vidéo(s) à analyser.")
    probed = failed = 0
    for row, path in todo:
        if stop():
            left = len(todo) - probed - failed
            log(f"Interrompue : {probed} vidéo(s) analysée(s), il en reste {left} ; la suite après la tâche qui attend.")
            return {"probed": probed, "failed": failed, "left": left, "interrupted": True}
        if probe_one(cfg.ffprobe, db, row, path, log):
            probed += 1
        else:
            if path.exists():
                unreadable.add(probe_key(row))
            failed += 1
    log(f"{probed} vidéo(s) analysée(s)" + (f", {failed} illisible(s)." if failed else "."))
    return {"probed": probed, "failed": failed, "left": 0, "interrupted": False}


JUNK = ("thumbs.db", "desktop.ini", ".ds_store", "albumartsmall.jpg")
# Lecteur Windows Media : AlbumArt_{identifiant}_Large.jpg et AlbumArt_{identifiant}_Small.jpg, semés dans chaque dossier d'album
ALBUM_ART = re.compile(r"^albumart_\{[0-9a-f-]{36}\}_(large|small)\.jpg$", re.IGNORECASE)
SKIP_DIRS = {".zfs"}        # instantanés ZFS : lecture seule, et copies de tout
CANDIDATES_DIRS = {coverfile.CANDIDATES_DIR.casefold()}      # les pochettes entre lesquelles Cover.py --candidates laisse choisir : elles n'ont pas encore été choisies


ARTIST_PHOTO = f"{enrich.PHOTO_STEM}.webp"        # la photo d'un artiste, dans son dossier


def is_junk(name, music=False):
    """Ce nom de fichier est-il un déchet ? Ceux que Windows ou macOS sèment (Thumbs.db, AlbumArt_{...}_Large.jpg...) ; et, en musique, toute image qui n'est pas cover.{ext}, la seule pochette d'un album, ni la pochette d'un album manquant ("1997 - OK Computer.jpg"), ni artist.webp, la photo d'un artiste."""
    if name.casefold() in JUNK or ALBUM_ART.match(name):
        return True
    return music and os.path.splitext(name.casefold())[1] in coverfile.EXTS and not is_album_cover(name) and name.casefold() != ARTIST_PHOTO and wanted.parse(name) is None


def walk_junk(root, music=False):
    """Les chemins des fichiers parasites sous `root`, sans suivre les liens symboliques ni entrer dans .zfs."""
    for folder, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not (music and d.casefold() in CANDIDATES_DIRS)]
        for name in files:
            path = os.path.join(folder, name)
            if is_junk(name, music) and not os.path.islink(path):
                yield path


def force_unlink(path):
    """Efface `path`, comme `rm -f` : si les droits l'interdisent (fichier en lecture seule, dossier non modifiable), les rend le temps d'effacer, puis remet ceux du dossier. Un système de fichiers monté en lecture seule (EROFS) reste, lui, infranchissable."""
    try:
        os.unlink(path)
        return
    except PermissionError:
        pass
    folder = os.path.dirname(path)
    mode = os.stat(folder).st_mode
    try:
        os.chmod(folder, mode | stat.S_IWUSR | stat.S_IXUSR)
        os.chmod(path, stat.S_IWUSR | stat.S_IRUSR)
        os.unlink(path)
    finally:
        os.chmod(folder, mode)


SAMPLE = 20           # les premiers fichiers que la simulation nomme : de quoi voir ce qui partirait avant de confirmer


def erase(path, lib, read_only, log):
    """Efface `path` (de force) ; rend (effacé ?, fichiers vus sur un volume en lecture seule, celui-ci compris). Une erreur est dite pour son fichier ; un volume en lecture seule, une seule fois."""
    try:
        force_unlink(path)
        return True, read_only
    except OSError as e:
        if e.errno != errno.EROFS:
            log(f"  impossible d'effacer {path} : {e}")
        elif not read_only:         # le volume entier est en lecture seule : une seule ligne par bibliothèque suffit
            log(f"  impossible d'effacer {path} : volume en lecture seule (retire « :ro » du volume {lib.path} dans docker-compose.yml)")
        return False, read_only + (e.errno == errno.EROFS)


def shown_name(lib, path):
    """Le nom d'un fichier dans la liste : depuis le dossier de sa bibliothèque (« Musique/Daft Punk/Thumbs.db »), avec des « / »."""
    return f"{Path(lib.path).name}/{os.path.relpath(path, lib.path).replace(os.sep, '/')}"


def list_sample(sample, found, log):
    """Dans le journal d'une simulation : les premiers fichiers, puis combien d'autres."""
    for name in sample:
        log(f"  {name}")
    if found > len(sample):
        log(f"  … et {found - len(sample)} autre(s).")


def clean_junk(libraries, apply, log):
    """Les fichiers parasites : ceux que Windows et macOS sèment dans les dossiers, et les images de musique autres que cover.{ext} : comptés (les premiers nommés), et effacés si `apply` (de force : voir force_unlink)."""
    found = removed = 0
    sample = []
    for lib in libraries:
        read_only = 0
        for path in walk_junk(lib.path, lib.kind == "music"):
            found += 1
            if len(sample) < SAMPLE:
                sample.append(shown_name(lib, path))
            if apply:
                erased, read_only = erase(path, lib, read_only, log)
                removed += erased
        if read_only > 1:
            log(f"  … et {read_only - 1} autre(s) fichier(s) de {lib.path} sur ce volume en lecture seule.")
    sample.sort()
    if not apply:
        list_sample(sample, found, log)
    log(f"{found} fichier(s) de ce genre" + (f", {removed} effacé(s)." if apply else " (simulation : rien n'a été effacé)."))
    return {"found": found, "removed": removed, "sample": sample}
