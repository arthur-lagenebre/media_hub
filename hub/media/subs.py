"""Sous-titres : ceux posés à côté de la vidéo (.srt, .vtt, .ass) et ceux que le .mkv porte, rendus en WebVTT.

Le lecteur les affiche lui-même (voir player.js) : les repères de temps sont ceux du film, même quand la lecture repart d'un autre point. Les sous-titres en image ne se convertissent pas en texte : les PGS (Blu-ray) sont extraits tels quels en .sup et dessinés par le navigateur (voir pgs.js) ; les VobSub (DVD) sont listés, mais grisés.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .badges import lang_code

SIDE_EXTS = {".srt", ".vtt", ".ass", ".ssa"}
TIMESTAMP = re.compile(r"(\d{1,2}:\d{2}:\d{2}),(\d{3})")
# Les langues que le hub nomme, par leur code canonique (ISO 639-1) ; les codes à trois lettres s'y ramènent par badges.lang_code (formes B et T d'ISO 639-2).
LANG_NAMES = {"fr": "Français", "en": "English", "es": "Español", "de": "Deutsch", "it": "Italiano", "ja": "日本語", "pt": "Português", "nl": "Nederlands", "sv": "Svenska",
              "da": "Dansk", "no": "Norsk", "fi": "Suomi", "pl": "Polski", "ru": "Русский", "ko": "한국어", "zh": "中文", "ar": "العربية", "he": "עברית", "tr": "Türkçe"}


def canonical(code):
    """Le code à deux lettres d'une langue que le hub connaît (« fre », « FRA », « fr-FR » -> « fr ») ; vide sans langue (« », « und ») ou pour une langue qu'il ne connaît pas."""
    two = lang_code(code)
    return two if two in LANG_NAMES else ""


def language(code):
    """Le nom d'une langue d'après son code ; un code inconnu à deux ou trois lettres en majuscules (« CAT ») ; vide sans langue ; autre chose tel quel."""
    two = canonical(code)
    if two:
        return LANG_NAMES[two]
    raw = (code or "").strip()
    if raw.lower() == "und":
        return ""
    return raw.upper() if len(raw) in (2, 3) and raw.isalpha() else raw


def siblings(folder):
    """Les fichiers de sous-titres d'un dossier, triés sans tenir compte de la casse ; aucun si le dossier ne se lit pas."""
    try:
        return sorted((p for p in Path(folder).iterdir() if p.suffix.lower() in SIDE_EXTS), key=lambda p: p.name.casefold())
    except OSError:
        return []


def side_files(video, listed=None):
    """[{'index', 'path', 'label', 'lang', 'forced'}] : les fichiers de sous-titres qui portent le nom de la vidéo (« Film.fr.forced.srt »).
    `listed` : ce que `siblings` a rendu pour son dossier, quand on l'a déjà (une saison entière : le dossier n'est lu qu'une fois)."""
    video = Path(video)
    paths = [p for p in (siblings(video.parent) if listed is None else listed) if p.name.casefold().startswith(video.stem.casefold())]
    found = []
    for path in paths:
        label, lang, forced = describe_side(path.stem[len(video.stem):].strip(" ._-"))
        found.append({"index": len(found), "path": path, "label": label, "lang": lang, "forced": forced})
    return found


def describe_side(tail):
    """(libellé, langue, forcé ?) d'après ce que dit le nom d'un fichier de sous-titres après celui de la vidéo (« fr.forced », « eng SDH »)."""
    words = [w.lower() for w in re.split(r"[ ._-]+", tail) if w]
    forced = any(w in ("forced", "force", "forcé") for w in words)
    sdh = any(w in ("sdh", "cc", "hi") for w in words)
    lang = next((w for w in words if w == "und" or canonical(w)), "")          # « und » dit qu'il n'y a pas de langue : c'est un mot du nom, pas son libellé
    label = " · ".join(x for x in (language(lang) or (tail if not lang else ""), "Forcé" if forced else "", "SDH" if sdh else "") if x) or "Sous-titres"
    return label, lang, forced


def decode(data):
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def srt_to_vtt(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    return "WEBVTT\n\n" + TIMESTAMP.sub(r"\1.\2", text)


def run_ffmpeg(cmd, timeout, failure):
    """La sortie de ffmpeg lancé sur `cmd`. RuntimeError s'il ne peut pas tourner, échoue ou ne produit rien : `failure` (en français) d'abord, puis ce que ffmpeg ou le système en a dit, en anglais."""
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"{failure} : {e}") from None
    if done.returncode != 0 or not done.stdout:
        said = done.stderr.decode("utf-8", "replace").strip()[:200]
        raise RuntimeError(f"{failure} : {said}" if said else failure)
    return done.stdout


def ffmpeg_vtt(ffmpeg, source, stream=None, timeout=120):
    """WebVTT d'une piste du fichier (ou de sa première piste, pour un .ass) via ffmpeg."""
    if not ffmpeg:
        raise RuntimeError("ffmpeg est introuvable : impossible de convertir ces sous-titres.")
    cmd = [ffmpeg, "-v", "error", "-nostdin", "-i", str(source)]
    cmd += ["-map", f"0:s:{stream}"] if stream is not None else []
    cmd += ["-f", "webvtt", "pipe:1"]
    return run_ffmpeg(cmd, timeout, "conversion impossible").decode("utf-8", "replace")


def is_pgs(codec):
    return codec == "hdmv_pgs_subtitle"


def ffmpeg_sup(ffmpeg, source, stream, timeout=900):
    """Une piste PGS du fichier telle quelle (format .sup), sans rien décoder : ffmpeg lit tout le fichier pour la trouver, d'où le délai large pour un remux de 30 Go."""
    if not ffmpeg:
        raise RuntimeError("ffmpeg est introuvable : impossible d'extraire ces sous-titres.")
    return run_ffmpeg([ffmpeg, "-v", "error", "-nostdin", "-i", str(source), "-map", f"0:s:{stream}", "-c", "copy", "-f", "sup", "pipe:1"], timeout, "extraction impossible")


def side_vtt(ffmpeg, path):
    path = Path(path)
    if path.suffix.lower() == ".vtt":
        return decode(path.read_bytes())
    if path.suffix.lower() == ".srt":
        return srt_to_vtt(decode(path.read_bytes()))
    return ffmpeg_vtt(ffmpeg, path)
