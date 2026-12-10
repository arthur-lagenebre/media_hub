"""Lecture vidéo : le plan de lecture, le fichier lu tel quel, la conversion à la volée (ffmpeg) et les sous-titres.

Sorti d'app.py pour qu'il reste d'une taille que mutator refait vite ; les routes s'enregistrent à l'import (voir la dernière ligne d'app.py).
"""

from __future__ import annotations

import subprocess
import threading
import time
from urllib.parse import quote

from .. import accounts
from .. import prefs
from ..activity import attempt_id
from ..media import probe as prober
from ..media import subs as subtitles
from ..media import tracks
from ..media.images import write_atomic
# Définis dans app.py, qui importe ce module tout en bas, une fois qu'ils existent.
from .app import CHUNK, RESUME_MIN, HttpError, client_ip, entry_of, file_sagas_of, library_movies, next_entry, order_key, route, safe_json, tagged_places, with_progress


def probe_of(hub, entry):
    """Le résumé ffprobe d'un fichier, lu une fois et gardé dans la base. Un résumé d'une version plus ancienne sert tel quel (sans chapitres) : c'est l'analyse en fond qui le refait, jamais la lecture."""
    cached = safe_json(entry["probe"], None)
    if cached:
        return cached
    lib, path = hub.path_of(entry)
    try:
        probe = prober.run_ffprobe(hub.cfg.ffprobe, path)
    except prober.ProbeError as e:
        raise HttpError(500, str(e))
    hub.db.set_probe(entry["id"], probe)
    return probe


LABEL_WORDS = {"fr": {"track": "Piste", "forced": "Forcé", "stereo": "stéréo", "subtitles": "Sous-titres"},
               "en": {"track": "Track", "forced": "Forced", "stereo": "stereo", "subtitles": "Subtitles"}}


def track_label(track, lang="fr"):
    words = LABEL_WORDS.get(lang, LABEL_WORDS["fr"])
    parts = [subtitles.language(track["lang"]) or (f"{words['track']} {track['index'] + 1}" if not track["title"] else ""), track["title"]]
    codec = track.get("codec", "")
    extra = {"ac3": "AC-3", "eac3": "E-AC-3", "dts": "DTS", "truehd": "TrueHD", "aac": "AAC", "flac": "FLAC", "opus": "Opus"}.get(codec, codec.upper())
    channels = {1: "mono", 2: words["stereo"], 6: "5.1", 8: "7.1"}.get(track.get("channels"), "")
    detail = " ".join(x for x in (extra, channels) if x)
    return " · ".join(x for x in parts if x) + (f" ({detail})" if detail else "")


def sub_label(track, lang="fr"):
    words = LABEL_WORDS.get(lang, LABEL_WORDS["fr"])
    parts = [subtitles.language(track["lang"]) or f"{words['track']} {track['index'] + 1}", track["title"], words["forced"] if track.get("forced") else ""]
    return " · ".join(x for x in parts if x)


def side_label(label, lang="fr"):
    """Le libellé d'un fichier de sous-titres voisin (« Français · Forcé »), dans la langue de la page : seuls les mots du hub changent, pas la langue ni le nom du fichier."""
    if lang == "fr":
        return label
    swap = {LABEL_WORDS["fr"]["forced"]: LABEL_WORDS[lang]["forced"], LABEL_WORDS["fr"]["subtitles"]: LABEL_WORDS[lang]["subtitles"]}
    return " · ".join(swap.get(part, part) for part in label.split(" · "))


def subtitle_list(hub, entry, probe, path, lang="fr"):
    out = []
    for sub in probe["subs"]:
        image = "pgs" if subtitles.is_pgs(sub.get("codec")) else ""
        out.append({"id": f"e{sub['index']}", "label": sub_label(sub, lang), "lang": sub["lang"], "forced": sub["forced"], "default": sub["default"], "text": sub["text"], "image": image, "where": "mkv"})
    for side in subtitles.side_files(path):
        out.append({"id": f"s{side['index']}", "label": side_label(side["label"], lang), "lang": side["lang"], "forced": side["forced"], "default": False, "text": True, "image": "", "where": "fichier"})
    for sub in out:
        extension = "vtt" if sub["text"] else "sup" if sub["image"] else ""
        sub["url"] = f"/api/subs/{entry['id']}/{sub['id']}.{extension}" if extension else ""
    return out


def play_settings(body):
    """(capacités du lecteur, piste audio demandée, débit et hauteur demandés) d'après le corps de la requête ; 400 si un réglage n'est pas un nombre."""
    caps = body.get("caps") or {}
    try:
        audio = int(body["audio"]) if body.get("audio") is not None else None
        return caps, audio, int(body.get("max_kbps") or 0), int(body.get("max_height") or 0)
    except (TypeError, ValueError):
        raise HttpError(400, "réglages invalides")


def play_url(entry, decision, caps, kbps, height):
    """Où le lecteur va chercher le fichier : tel quel (avec des Range) ou converti à la volée par /stream."""
    base = f"/media/{entry['id']}"
    if decision["mode"] == "direct":
        return f"{base}/file"
    args = {"m": decision["mode"], "ca": int(decision["copy_audio"]), "k": kbps, "h": height, "c": min(int(caps.get("channels") or 2), 6)}
    if decision["audio"] is not None:
        args["a"] = decision["audio"]
    return f"{base}/stream?" + "&".join(f"{k}={v}" for k, v in args.items())


FULL_HD = 1080              # la hauteur à laquelle on ramène un 4K à convertir ; une vidéo dont on ne connaît pas la hauteur n'est pas au-dessus
UHD_FROM = 2000             # à partir de cette hauteur, une image est du 4K


def default_height(decision, video, height):
    """La hauteur demandée ; à défaut, 1080 p pour un 4K à convertir (en pleine taille, il ferait ramer le processeur pour rien)."""
    if decision["mode"] == "transcode" and not height and video.get("height", FULL_HD) > FULL_HD:
        return FULL_HD
    return height


def show_title(hub, entry):
    """Le titre de la série d'un épisode ; vide pour un film."""
    item = hub.db.one("SELECT title, type FROM items WHERE id=?", (entry["item_id"],))
    return item["title"] if item and item["type"] == "show" else ""


def entry_label(show, entry):
    """Le titre d'un fichier pour l'administrateur : « Série · Épisode », ou le titre seul."""
    return f"{show} · {entry['title']}" if show else entry["title"]


def play_warning(decision, video):
    if decision["mode"] == "transcode" and video.get("height", UHD_FROM - 1) >= UHD_FROM and video.get("codec") in ("hevc", "av1"):
        return "Image 4K à convertir : le serveur n'a pas de carte vidéo pour cela, la lecture risque de saccader. Le débit demandé peut être baissé."
    return ""


def resume_position(hub, user, entry):
    """Où reprendre : la position enregistrée, tant que le fichier n'est pas fini et qu'on n'en est pas au tout début."""
    progress = progress_of(hub, user, entry)
    return progress["position"] if progress and not progress["done"] and progress["position"] >= RESUME_MIN else 0


def next_summary(following):
    """Le fichier vidéo qui suit celui-ci (épisode suivant, partie suivante), ou None."""
    if following and following["kind"] == "video":
        return {"id": following["id"], "title": following["title"], "season": following["season"], "number": following["number"]}
    return None


def sagas_to_follow(hub, item, movies):
    """Les sagas où chercher la suite d'un film, (nom, [(film, rang)]) : celles du fichier dans leur ordre, puis celle de l'étiquette, sauf si une saga du fichier porte son nom (elle la remplace, comme sur la fiche)."""
    custom = hub.sagas.of_movies(movies)
    yield from file_sagas_of(custom, item).items()
    if item["grp"] and item["grp"] not in custom:
        yield item["grp"], tagged_places(hub, item["grp"], movies)


def first_video(hub, item_id):
    """Le premier fichier vidéo d'un élément, ou None."""
    return min(hub.db.query("SELECT * FROM entries WHERE item_id=? AND kind='video'", (item_id,)), key=order_key, default=None)


def film_after(hub, item, films):
    """(film, fichier) du premier film présent après `item` dans `films` ([(film, rang)] dans l'ordre de la saga), ou None. Les versions de `item` ont son rang : aucune ne le suit."""
    rank = next(place for film, place in films if film["id"] == item["id"])
    later = ((film, first_video(hub, film["id"])) for film, place in films if place > rank)
    return next((found for found in later if found[1] is not None), None)


def next_in_saga(hub, entry):
    """Ce qui suit un film fini dans sa saga, sous la forme de `next` avec le nom de la saga en plus ; None si ce n'est pas un film ou s'il n'y a pas de suite présente. Seule sa bibliothèque compte : le droit de lire le film suivant est celui de lire ce film."""
    movies = library_movies(hub, entry["lib"])
    item = next((movie for movie in movies if movie["id"] == entry["item_id"]), None)
    if item is None:
        return None
    for name, films in sagas_to_follow(hub, item, movies):
        found = film_after(hub, item, films)
        if found:
            return {**next_summary(found[1]), "title": found[0]["title"], "saga": name}
    return None


def play_next(hub, user, entry):
    """Le `next` du plan de lecture : le fichier suivant de l'élément, avec la progression du compte `user` (voir with_progress), sinon, après la dernière partie d'un film, le film suivant de sa saga."""
    following = next_entry(hub, entry)
    if following is None:
        return next_in_saga(hub, entry)
    found = next_summary(following)
    return found and with_progress(found, progress_of(hub, user, following))


def progress_of(hub, user, entry):
    """La ligne de progression du compte `user` sur ce fichier, ou None s'il ne l'a pas commencé."""
    return hub.db.progress_for(user, [entry["id"]]).get(entry["id"])


@route("POST", r"/api/play/(\w+)")
def api_play(h, m, q):
    """Le plan de lecture d'un fichier vidéo pour CE lecteur. Le client l'appelle à l'ouverture, puis à chaque changement de piste audio.

    Sans piste demandée, la piste audio suit les langues audio du compte (`audio_langs`, voir tracks.pick_audio) ; `selected` marque la piste audio jouée et
    au plus un sous-titre choisi d'office d'après `sub_mode` et `sub_langs` (à défaut, la langue de la page)."""
    hub = h.hub
    entry = entry_of(h, m.group(1), "play")
    if entry["kind"] != "video":
        raise HttpError(400, "ce fichier n'est pas une vidéo")
    body = h.body_json()
    lib, path = hub.path_of(entry)
    probe = probe_of(hub, entry)
    caps, audio, kbps, height = play_settings(body)
    settings = prefs.load(hub.db, h.user["id"])
    if audio is None:                                                                       # une piste demandée par le lecteur (choix pendant la lecture) l'emporte toujours
        audio = tracks.pick_audio(probe["audio"], settings["audio_langs"])
    decision = prober.plan(probe, caps, audio, kbps, height)
    show = show_title(hub, entry)
    hub.activity.decide(h.user["id"], h.user["name"], client_ip(h), h.headers.get("User-Agent", ""), body.get("device"), entry["id"], entry_label(show, entry), caps, decision["mode"], decision["why"])
    chosen = decision["audio"]
    video = probe.get("video") or {}
    height = default_height(decision, video, height)
    subs = subtitle_list(hub, entry, probe, path, h.lang)
    heard = next((t["lang"] for t in probe["audio"] if t["index"] == chosen), "")
    picked = tracks.pick_sub(subs, settings["sub_mode"], settings["sub_langs"] or [h.lang], heard, settings["audio_langs"])
    for sub in subs:
        sub["selected"] = sub["id"] == picked
    h.send_json(with_progress({
        "entry": entry["id"], "item": entry["item_id"], "title": entry["title"], "show": show, "season": entry["season"], "number": entry["number"],
        "mode": decision["mode"], "why": decision["why"], "url": play_url(entry, decision, caps, kbps, height), "seekable": decision["mode"] == "direct",
        "duration": probe["duration"] or entry["duration"], "resume": resume_position(hub, h.user["id"], entry), "warning": play_warning(decision, video),
        "audio": [{"index": t["index"], "label": track_label(t, h.lang), "lang": t["lang"], "selected": t["index"] == chosen, "commentary": t["commentary"]} for t in probe["audio"]],
        "subs": subs,
        "video": {"codec": video.get("codec"), "width": video.get("width"), "height": video.get("height"), "hdr": video.get("hdr")} if video else None,
        "next": play_next(hub, h.user["id"], entry),
        "chapters": prober.with_skips(probe.get("chapters", [])),
    }, progress_of(hub, h.user["id"], entry)))


@route("GET", r"/api/play/(\w+)/start")
def api_play_start(h, m, q):
    """D'où part vraiment un flux `remux` redemandé à `t` secondes : l'image est recopiée, elle ne peut commencer que sur une image clé. Le client compte sa position (horloge, sous-titres, progression) depuis ce `start`, et demande le flux avec `&start=<start>`."""
    hub = h.hub
    entry = entry_of(h, m.group(1), "play")
    if entry["kind"] != "video":
        raise HttpError(400, "ce fichier n'est pas une vidéo")
    at = max(0.0, query_number(q, "t", float, 0.0))
    lib, path = hub.path_of(entry)
    h.send_json({"start": prober.keyframe_at(hub.cfg.ffprobe, path, at)})


@route("POST", r"/api/play/(\w+)/vlc")
def api_play_vlc(h, m, q):
    """Pour « Ouvrir dans VLC » : `{url, title, resume}`. `url` est relative (`/media/<id>/file?token=<jeton VLC>`, le navigateur y met son adresse), sans jeton quand le serveur est ouvert ; `resume`, la position à reprendre en secondes."""
    h.body_json()
    entry = entry_of(h, m.group(1), "play")
    if entry["kind"] != "video":
        raise HttpError(400, "ce fichier n'est pas une vidéo")
    url = f"/media/{entry['id']}/file"
    if h.hub.auth():
        url += "?token=" + h.hub.vlc_token(accounts.by_id(h.hub.db, h.user["id"]), entry["id"])
    h.send_json({"url": url, "title": entry_label(show_title(h.hub, entry), entry), "resume": resume_position(h.hub, h.user["id"], entry)})


@route("GET", r"/media/(\w+)/file")
def media_file(h, m, q):
    entry = entry_of(h, m.group(1), "download" if q.get("download") else "play")         # `?download=1` demande le droit de télécharger ; sans lui, c'est la lecture directe (Range) : le droit de lire
    lib, path = h.hub.path_of(entry)
    extra = {"Cache-Control": "private, max-age=3600"}
    if q.get("download"):
        extra["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(path.name)
    h.send_file(path, headers=extra, track=file_track(h, entry, bool(q.get("download"))), attempt=download_attempt(h, q))


def download_attempt(h, q):
    """La tentative de téléchargement que nomme `dl` (voir Activity.attempt), ou None : sans `?download=1`, ou avec un `dl` absent ou mal formé, le fichier part comme avant.
    `dl` ne donne aucun droit : `entry_of` a déjà vérifié celui de télécharger."""
    dl = attempt_id(q.get("dl")) if q.get("download") else ""
    return (lambda start, size: h.hub.activity.attempt(h.user["id"], dl, start, size)) if dl else None


def file_track(h, entry, download):
    """Ce que l'envoi de ce fichier inscrit dans l'activité (voir Handler.send_file), ou None : un téléchargement, une vidéo lue en direct (`direct`) ou une piste (`audio`).
    Un livre qu'on lit n'est pas suivi : ses pages sont chargées d'un coup, un redémarrage ne coupe pas une page déjà là."""
    kind = "download" if download else {"video": "direct", "audio": "audio"}.get(entry["kind"])
    if kind is None:
        return None
    return lambda: h.transfer(kind, entry["id"], entry_label(show_title(h.hub, entry), entry), entry["lib"])


def query_number(q, name, cast=int, default=0):
    try:
        return cast(q.get(name, default))
    except ValueError:
        raise HttpError(400, f"paramètre {name} invalide")


def stream_command(hub, path, probe, q):
    """La commande ffmpeg qui répond à la requête : copie de l'image et du son (remux) ou ré-encodage (transcode), départ, plafonds et nombre de voies demandés."""
    mode = "transcode" if q.get("m") == "transcode" else "remux"
    audio = query_number(q, "a") if "a" in q else None
    decision = {"mode": mode, "audio": audio if probe["audio"] else None, "copy_video": mode == "remux", "copy_audio": mode == "remux" and query_number(q, "ca", int, 1) == 1}
    return prober.ffmpeg_command(hub.cfg.ffmpeg, path, probe, decision, start=max(0.0, query_number(q, "start", float, 0.0)), max_kbps=query_number(q, "k"),
                                 max_height=query_number(q, "h"), channels=max(1, min(6, query_number(q, "c", int, 2))))


def first_chunk(proc, errors):
    """Les premiers octets que ffmpeg produit ; 500, avec sa dernière ligne d'erreur, s'il n'en produit pas."""
    first = proc.stdout.read1(CHUNK)
    if not first:
        proc.wait(timeout=5)
        time.sleep(0.05)
        raise HttpError(500, "ffmpeg n'a rien produit : " + ((errors[0].strip().splitlines() or ["erreur inconnue"])[-1] if errors else "erreur inconnue"))
    return first


def send_stream(h, proc, first, sent):
    """Les octets de ffmpeg vers le client, comptés par `sent` ; rien pour un HEAD."""
    h.send_response(200)
    h.send_header("Content-Type", "video/mp4")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Accept-Ranges", "none")
    h.send_header("Connection", "close")
    h.end_headers()
    h.close_connection = True
    if h.command == "HEAD":
        return
    h.connection.settimeout(3600)
    h.wfile.write(first)
    sent(len(first))
    while True:
        chunk = proc.stdout.read1(CHUNK)
        if not chunk:
            break
        h.wfile.write(chunk)
        sent(len(chunk))


def stop_stream(proc):
    """Arrête ffmpeg s'il tourne encore et ferme ses tubes."""
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.SubprocessError:
        pass
    for pipe in (proc.stdout, proc.stderr):
        try:
            pipe.close()
        except OSError:
            pass


@route("GET", r"/media/(\w+)/stream")
def media_stream(h, m, q):
    """Un MP4 fragmenté produit à la volée. Pas de Content-Length, pas de Range : pour avancer, le client redemande avec ?start=."""
    hub = h.hub
    entry = entry_of(h, m.group(1), "play")
    lib, path = hub.path_of(entry)
    if not hub.cfg.ffmpeg:
        raise HttpError(501, "ffmpeg est introuvable sur le serveur : seule la lecture directe est possible.")
    cmd = stream_command(hub, path, probe_of(hub, entry), q)
    if not hub.streams.acquire(blocking=False):
        raise HttpError(503, f"{hub.cfg.max_streams} conversions en cours : attends la fin de l'une d'elles.")
    hub.count_stream(1)
    proc = None
    try:
        kind = "transcode" if q.get("m") == "transcode" else "remux"
        with h.transfer(kind, entry["id"], entry_label(show_title(hub, entry), entry), entry["lib"], leave_empty=False) as sent:          # dès le lancement : ffmpeg peut mettre des secondes à produire son premier bloc, et relancer le serveur couperait déjà cette lecture
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
            errors = []
            threading.Thread(target=lambda: errors.append(proc.stderr.read().decode("utf-8", "replace")), daemon=True).start()
            send_stream(h, proc, first_chunk(proc, errors), sent)
    finally:
        if proc is not None:
            stop_stream(proc)
        hub.count_stream(-1)
        hub.streams.release()


@route("GET", r"/api/subs/(\w+)/([es])(\d+)\.(vtt|sup)")
def api_subs(h, m, q):
    hub = h.hub
    entry = entry_of(h, m.group(1), "play")
    lib, path = hub.path_of(entry)
    kind, index, extension = m.group(2), int(m.group(3)), m.group(4)
    cache = hub.cfg.data / "subs"
    cache.mkdir(parents=True, exist_ok=True)
    if extension == "sup":
        send_sup(h, hub, entry, path, kind, index, cache)
        return
    side, suffix = side_file(path, index) if kind == "s" else (None, "")
    stamp = f"{entry['id']}-{entry['mtime']}-{kind}{index}{suffix}"
    target = cache / f"{stamp}.vtt"
    if not target.is_file():
        try:
            text = subtitles.ffmpeg_vtt(hub.cfg.ffmpeg, path, index) if kind == "e" else subtitles.side_vtt(hub.cfg.ffmpeg, side)
        except RuntimeError as e:                     # ffmpeg : le message dit déjà, en français, ce qui a échoué
            raise HttpError(500, str(e))
        except OSError as e:                          # le fichier voisin .srt ou .vtt ne se lit pas : le système le dit en anglais
            raise HttpError(500, f"sous-titres illisibles : {e}")
        write_atomic(target, text.encode("utf-8"))
    tag = f'"{stamp}"'
    if h.headers.get("If-None-Match") == tag:
        h.send_body(b"", "text/vtt; charset=utf-8", 304, {"ETag": tag, "Cache-Control": "private, no-cache"})
        return
    h.send_body(target.read_bytes(), "text/vtt; charset=utf-8", 200, {"ETag": tag, "Cache-Control": "private, no-cache"}, h.command == "HEAD")


def side_file(path, index):
    """(chemin, fin de clé) du sous-titre posé à côté de la vidéo : sa taille et sa date entrent dans la clé, sinon corriger un .srt resterait sans effet."""
    sides = subtitles.side_files(path)
    if index >= len(sides):
        raise HttpError(404, "sous-titres introuvables")
    side = sides[index]["path"]
    try:
        st = side.stat()
    except OSError:
        raise HttpError(404, "sous-titres introuvables")
    return side, f"-{st.st_size}-{st.st_mtime_ns}"


def send_sup(h, hub, entry, path, kind, index, cache):
    """Une piste PGS du fichier, en .sup, pour que le navigateur la dessine : le fichier voisin et les pistes qui ne sont pas des PGS n'en ont pas (404)."""
    tracks = probe_of(hub, entry)["subs"]
    if kind != "e" or not any(t["index"] == index and subtitles.is_pgs(t.get("codec")) for t in tracks):
        raise HttpError(404, "sous-titres introuvables")
    stamp = f"{entry['id']}-{entry['mtime']}-e{index}"
    target = cache / f"{stamp}.sup"
    if not target.is_file():
        try:
            data = subtitles.ffmpeg_sup(hub.cfg.ffmpeg, path, index)
        except RuntimeError as e:                     # ffmpeg qui ne tourne pas ou échoue : voir subtitles.run_ffmpeg
            raise HttpError(500, str(e))
        write_atomic(target, data)
    tag = f'"{stamp}"'
    if h.headers.get("If-None-Match") == tag:
        h.send_body(b"", "application/octet-stream", 304, {"ETag": tag, "Cache-Control": "private, no-cache"})
        return
    h.send_body(target.read_bytes(), "application/octet-stream", 200, {"ETag": tag, "Cache-Control": "private, no-cache"}, h.command == "HEAD")
