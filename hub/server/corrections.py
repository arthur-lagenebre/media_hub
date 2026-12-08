"""Corriger un artiste ou un album dans le hub : les corrections de l'administrateur, gardées dans la base, jamais dans la médiathèque.

Sorti d'app.py pour qu'il reste d'une taille que mutator refait vite ; les routes s'enregistrent à l'import (voir la dernière ligne d'app.py).
"""

from __future__ import annotations

from .. import artistedit
from .. import enrich
from ..scan import edits
# Définis dans app.py, qui importe ce module tout en bas, une fois qu'ils existent.
from .app import HttpError, admin_item, artist_albums, artist_photo_of, body_box, edited_fields, read_photo, require_admin, route, save_artist_photo, wanted_albums

# ---------------------------------------------------------------------------
# Corriger un artiste dans le hub (voir artistedit)
# ---------------------------------------------------------------------------
def save_artist_edits(h, lib, artist_id, changes, resets):
    """Garde les corrections de l'artiste et répond `{"ok": true, "edited": [champs corrigés]}`."""
    with artistedit.LOCK:
        kept = artistedit.save(h.hub.db, lib.id, artist_id, changes, resets)
    h.hub.db.items_changed()            # ce que la musique montre a changé (nom corrigé) : ce que les demandes en ont tiré, gardé jusqu'au prochain scan, est à refaire
    h.send_json({"ok": True, "edited": artistedit.listed(kept)})


@route("POST", r"/api/artist/([\w-]+)/(\w+)/edit")
def api_artist_edit(h, m, q):
    """Corrige la fiche d'un artiste dans le hub (administrateur seulement), sans rien écrire dans la médiathèque ni changer son identifiant : `{"name", "genres", "summary", "country", "active", "mbid"}`, un ou plusieurs champs ; `null` rétablit un champ (pour `mbid`, revient au rapprochement automatique : la fiche se choisit par `POST /api/artist/<bibliothèque>/<id>/musicbrainz`).
    Nom de 1 à 200 caractères, 20 genres de 60 caractères au plus, résumé de 5000 caractères au plus (les retours à la ligne sont gardés), pays de 100, années d'activité de 60 ; aucun caractère de contrôle. 400 au moindre champ refusé : rien n'est gardé. Rend `{"ok": true, "edited": [champs corrigés]}`."""
    require_admin(h)
    lib, _ = artist_albums(h.hub, m.group(1), m.group(2))
    try:
        changes, resets = artistedit.parse(h.body_json())
    except artistedit.Invalid as e:
        raise HttpError(400, str(e))
    save_artist_edits(h, lib, m.group(2), changes, resets)


MB_RESULTS = 10
MB_QUERY_MAX = 200


def musicbrainz_failure(e):
    """Un échec de MusicBrainz, rendu en réponse HTTP : 502, avec ce que MusicBrainz a dit."""
    return HttpError(502, f"MusicBrainz : {e}")


@route("GET", r"/api/artist/([\w-]+)/(\w+)/musicbrainz")
def api_artist_musicbrainz_search(h, m, q):
    """Les artistes que MusicBrainz trouve sous le nom `q` (200 caractères au plus ; 10 réponses au plus, de la plus à la moins pertinente) : `{"results": [{"mbid", "name", "type", "country", "disambiguation", "score"}]}`. Administrateur seulement."""
    require_admin(h)
    artist_albums(h.hub, m.group(1), m.group(2))
    query = q.get("q", "").strip()
    if not query or len(query) > MB_QUERY_MAX:
        raise HttpError(400, f"q : de 1 à {MB_QUERY_MAX} caractères")
    try:
        found = enrich.musicbrainz(h.hub.cfg).search_artists(query, MB_RESULTS)
    except enrich.MusicBrainzError as e:
        raise musicbrainz_failure(e)
    h.send_json({"results": [{"mbid": a.get("id", ""), "name": a.get("name", ""), "type": a.get("type", ""), "country": a.get("country", ""), "disambiguation": a.get("disambiguation", ""),
                              "score": a.get("score", 0)} for a in found[:MB_RESULTS]]})


@route("POST", r"/api/artist/([\w-]+)/(\w+)/musicbrainz")
def api_artist_musicbrainz(h, m, q):
    """Choisit la fiche MusicBrainz d'un artiste : `{"mbid": "<identifiant>"}` (ou l'adresse de sa fiche). Elle est demandée à MusicBrainz tout de suite (résumé, membres, liens) et passe avant celle de ses albums. `{"mbid": null}` revient au rapprochement automatique.
    Les liens corrigés sont rangés sous la fiche : ils suivent celle qui est montrée. 400 pour un identifiant invalide, 502 si MusicBrainz ne répond pas ou ne connaît pas la fiche (rien n'est alors changé). Administrateur seulement. Rend `{"ok": true, "edited": [champs corrigés]}`."""
    require_admin(h)
    lib, _ = artist_albums(h.hub, m.group(1), m.group(2))
    body = h.body_json()
    if "mbid" in body and body["mbid"] is None:
        save_artist_edits(h, lib, m.group(2), {}, ["mbid"])
        return
    try:
        mbid = artistedit.mbid(body.get("mbid"))
    except artistedit.Invalid as e:
        raise HttpError(400, str(e))
    try:
        enrich.choose_artist(h.hub.cfg, h.hub.db, mbid)
    except enrich.MusicBrainzError as e:
        raise musicbrainz_failure(e)
    save_artist_edits(h, lib, m.group(2), {"mbid": mbid}, [])


@route("POST", r"/api/artist/([\w-]+)/(\w+)/photo/crop")
def api_artist_photo_crop(h, m, q):
    """Ne garde de la photo de l'artiste que le cadre `{"x", "y", "w", "h"}` (fractions de l'image) : ce qui est hors du cadre disparaît du fichier. Administrateur seulement."""
    require_admin(h)
    hub = h.hub
    lib, rows = artist_albums(hub, m.group(1), m.group(2))
    box = body_box(h.body_json())
    path = artist_photo_of(hub, lib, rows, m.group(2))
    if path is None:
        raise HttpError(404, "pas de photo à recadrer")
    save_artist_photo(hub, lib, rows, m.group(2), read_photo(path), box)
    h.send_json({"ok": True})


@route("GET", r"/img/artist/([\w-]+)/(\w+)")
def artist_image(h, m, q):
    """La photo d'un artiste, réduite comme les pochettes ; 404 s'il n'en a pas (la page garde alors la pochette de son premier album)."""
    hub = h.hub
    h.require(m.group(1))
    lib, rows = artist_albums(hub, m.group(1), m.group(2))
    path = artist_photo_of(hub, lib, rows, m.group(2))
    try:
        width = int(q.get("w", 0))
    except ValueError:
        width = 0
    found = hub.images.file(f"artist:{lib.id}:{m.group(2)}", path, width) if path else None
    if found is None:
        raise HttpError(404, "pas de photo")
    data, mime, key = found
    tag = f'"{key}"'
    if h.headers.get("If-None-Match") == tag:
        h.send_body(b"", mime, 304, {"ETag": tag, "Cache-Control": "private, no-cache"})
        return
    h.send_body(data, mime, 200, {"ETag": tag, "Cache-Control": "private, no-cache"}, h.command == "HEAD")


@route("GET", r"/img/wanted/([\w-]+)/(\w+)/([\w-]+)")
def wanted_image(h, m, q):
    """La pochette d'un album manquant, posée dans le dossier de l'artiste ; 404 s'il n'en a pas (la fiche montre alors une case grisée)."""
    hub = h.hub
    h.require(m.group(1))
    lib, _ = artist_albums(hub, m.group(1), m.group(2))
    found = next((w for w in wanted_albums(hub, lib.id, m.group(2)) if w["key"] == m.group(3) and w["cover"]), None)
    path = (lib.path / found["cover"]).resolve() if found else None
    if path is None or lib.path.resolve() not in path.parents:
        raise HttpError(404, "pas de pochette")
    try:
        width = int(q.get("w", 0))
    except ValueError:
        width = 0
    served = hub.images.file(f"wanted:{lib.id}:{m.group(2)}:{m.group(3)}", path, width)
    if served is None:
        raise HttpError(404, "pas de pochette")
    data, mime, key = served
    tag = f'"{key}"'
    if h.headers.get("If-None-Match") == tag:
        h.send_body(b"", mime, 304, {"ETag": tag, "Cache-Control": "private, no-cache"})
        return
    h.send_body(data, mime, 200, {"ETag": tag, "Cache-Control": "private, no-cache"}, h.command == "HEAD")


@route("POST", r"/api/item/(\w+)/edit")
def api_item_edit(h, m, q):
    """Corrige un album dans le hub (administrateur seulement), sans rien écrire dans la médiathèque : `{"title", "year", "genres", "label", "type", "poster"}`, un ou plusieurs champs ; `null` rétablit la valeur lue dans les étiquettes (pour `poster`, l'image d'origine : la pochette se choisit par `POST /api/item/<id>/poster`).
    Titre de 1 à 300 caractères, année de quatre chiffres (de 1000 à l'an prochain), 20 genres de 60 caractères au plus, label de 200 au plus, type parmi `album`, `ep`, `single`, `compilation`, `live`, `soundtrack`, `remix` (le premier des types de sortie). 400 au moindre champ refusé : rien n'est gardé. Rend `{"ok": true, "edited": [champs corrigés]}`."""
    item = admin_item(h, m.group(1), ("album",), "seul un album se corrige")
    try:
        changes, resets = edits.parse(h.body_json())
    except edits.Invalid as e:
        raise HttpError(400, str(e))
    with edits.LOCK:          # le même verrou que le scan : deux administrateurs ne s'écrasent pas, et un scan n'écrit pas la bibliothèque entre la lecture de la ligne et sa réécriture
        edits.save(h.hub.db, h.hub.item(item["id"]), changes, resets)          # la ligne est relue sous le verrou : celle d'avant peut avoir changé (un autre enregistrement, un scan)
        if "poster" in resets:
            h.hub.images.clear_poster(item["id"])
    h.send_json({"ok": True, "edited": edited_fields(h.hub, item)})
