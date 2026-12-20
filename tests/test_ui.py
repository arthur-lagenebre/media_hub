"""L'interface dans un vrai navigateur (Chromium via Playwright) : navigation à la télécommande (flèches, Entrée, Retour), lecture, reprise, lecteurs.

Sauté si Playwright ou ffmpeg manquent. Ce que ces tests ne peuvent pas garantir : la lecture sur TON téléviseur (codecs, HDR, son) — à essayer sur place.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
import types
import unicodedata
import unittest
import urllib.parse
import urllib.request
import zipfile
import zlib
from datetime import date
from pathlib import Path
from unittest import mock

from tests import fixtures
from tests.test_server import FakeTmdb, Running
from hub import artist_search, enrich
from hub.media import images

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:                                  # pragma: no cover
    expect = sync_playwright = None

SUBS = "1\n00:00:02,000 --> 00:00:30,000\nPremier <i>sous-titre</i>\n\n2\n00:00:31,000 --> 00:00:50,000\nSecond\n"


def make_media(root):
    films, series = root / "srv" / "Films", root / "srv" / "Series"
    fixtures.write_video(films / "Long (2023)" / "Long (2023).mkv", seconds=90, size="160x90", acodec="ac3", channels=6, subtitle=SUBS)
    fixtures.write_video(films / "Direct (2022)" / "Direct (2022).mkv", seconds=60, size="160x90", acodec="aac", channels=2)
    fixtures.write_video(series / "Vidéo Série" / "Saison 1" / "01 - Un.mkv", seconds=8, size="160x90", acodec="aac", channels=2)
    fixtures.write_video(series / "Vidéo Série" / "Saison 1" / "02 - Deux.mkv", seconds=8, size="160x90", acodec="aac", channels=2)


ARTIST_MBID = "99999999-aaaa-bbbb-cccc-000000000001"
OFFICIAL = "https://daftpunk.example/"
WIKIPEDIA = "https://fr.wikipedia.org/wiki/Daft_Punk"
MUSICBRAINZ = f"https://musicbrainz.org/artist/{ARTIST_MBID}"


def give_artist_a_sheet(db):
    """Donne à Daft Punk (la seule artiste de la médiathèque factice) un identifiant MusicBrainz et une fiche gardée : un site officiel, Wikipédia, MusicBrainz. Son identifiant, et de quoi tout remettre."""
    row = db.one("SELECT id, meta FROM items WHERE lib='musique' AND type='album'")
    meta = json.loads(row["meta"])
    db.execute("UPDATE items SET meta=? WHERE id=?", (json.dumps({**meta, "artist_mbid": ARTIST_MBID}), row["id"]))
    db.kv_set(f"artist:{ARTIST_MBID}", {"fetched": "2099-01-01", "info": {"type": "Group", "members": [], "links": [{"label": "Site officiel", "url": OFFICIAL}],
                                                                           "wiki": {"lang": "fr", "title": "Daft Punk", "url": WIKIPEDIA, "extract": "Un duo."}}})

    def undo():
        db.execute("UPDATE items SET meta=? WHERE id=?", (row["meta"], row["id"]))
        db.kv_delete(f"artist:{ARTIST_MBID}")
        db.kv_delete(f"artistlinks:{ARTIST_MBID}")
    return meta["artist_id"], undo


PROSE = 70          # la largeur maximale des textes courants (--prose), en rem


def width_rem(locator):
    """La largeur réellement occupée par l'élément, en rem (pas son `max-width` : un parent plus étroit la réduit)."""
    return locator.evaluate("el => el.getBoundingClientRect().width / parseFloat(getComputedStyle(document.documentElement).fontSize)")


def columns_of(grid):
    """Le nombre de colonnes d'une grille, telle que le navigateur l'a mise en page."""
    return grid.evaluate("g => getComputedStyle(g).gridTemplateColumns.split(' ').length")


PORTS_HINT = ("ERR_NO_BUFFER_SPACE : Windows n'avait plus de port éphémère libre pour cette connexion (WSAENOBUFS, 10055). Journal Système, fournisseur Tcpip, événement 4231 :\n"
              "  Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Tcpip'} -MaxEvents 5   (son heure doit être celle de la panne)\n")


def watch_requests(case, page):
    """Note dans `case.failed_requests` chaque requête que le navigateur n'a pas pu finir (heure, méthode, adresse, motif ; `ERR_ABORTED`, normal quand on quitte une page, est écarté).
    Les notes ne font échouer aucun test : elles s'ajoutent au rapport d'un test déjà en échec, où elles disent quelle ressource a manqué (`net::ERR_NO_BUFFER_SPACE`, par exemple)."""
    if not hasattr(case, "failed_requests"):
        case.failed_requests = []
        case.addCleanup(add_failed_requests_to_report, case)

    def noted(request):
        failure = request.failure
        if "ERR_ABORTED" not in str(failure):
            now = time.time()
            case.failed_requests.append(f"{time.strftime('%H:%M:%S', time.localtime(now))}.{int(now * 1000) % 1000:03d} {request.method} {request.url} : {failure}")
    page.on("requestfailed", noted)


def add_failed_requests_to_report(case):
    """Après `tearDown` : si le test a échoué, ses notes rejoignent son rapport (`result.failures` / `result.errors` ; une fois par échec, sous-tests compris)."""
    result = getattr(getattr(case, "_outcome", None), "result", None)
    if not case.failed_requests or result is None:
        return
    note = "\nRequêtes que le navigateur n'a pas pu finir :\n  " + "\n  ".join(case.failed_requests) + "\n"
    if any("ERR_NO_BUFFER_SPACE" in line for line in case.failed_requests):
        note += PORTS_HINT
    for bucket in (result.failures, result.errors):
        for index, (test, text) in enumerate(bucket):
            if getattr(test, "test_case", test) is case:
                bucket[index] = (test, text + note)


@unittest.skipUnless(sync_playwright and fixtures.FFMPEG, "Playwright ou ffmpeg absent")
class UiCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        import pathlib
        root = pathlib.Path(cls.tmp)
        fixtures.build_library(root / "srv")
        make_media(root)
        cls.add_media(root)
        cls.run_ = Running.__new__(Running)           # Running reconstruit la bibliothèque : on la prépare nous-mêmes
        cls.run_.root = root
        cls.start(root)
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        cls.base = f"http://127.0.0.1:{cls.run_.port}"

    @classmethod
    def add_media(cls, root):
        """Les films en plus qu'une classe de tests veut dans la médiathèque (les autres n'en ont pas besoin, et leurs comptes resteraient justes)."""

    @classmethod
    def start(cls, root, password=""):
        import threading
        from hub import config
        from hub.server.app import make_server
        cfg = config.load({"HUB_SRV": str(root / "srv"), "HUB_DATA": str(root / "data"), "HUB_REPO": str(fixtures.REPO), "HUB_PORT": "0", "HUB_PASSWORD": password})
        cfg.tmdb_key = ""       # jamais la vraie clé du .env de media_library (comme Running) : un test qui veut TMDB pose la sienne avec son faux client
        cls.run_.server = make_server(cfg)
        cls.run_.hub = cls.run_.server.hub
        cls.run_.port = cls.run_.server.server_address[1]
        cls.run_.libs = {}
        threading.Thread(target=cls.run_.server.serve_forever, daemon=True).start()
        for lib in cfg.libraries:
            cls.run_.hub.jobs.scan(lib)
        cls.run_.wait_jobs()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.run_.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.errors = []
        self.use_context(viewport={"width": 1920, "height": 1080})

    def use_context(self, **options):
        """Ouvre une fenêtre de navigateur aux `options` de Playwright (un téléphone tactile, par exemple) ; celle d'avant se ferme. Les erreurs JavaScript y sont relevées comme partout."""
        if getattr(self, "context", None):
            self.context.close()
        self.context = self.browser.new_context(**options)
        self.page = self.context.new_page()
        slow_down(self.page)
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" and not any(code in m.text for code in ("404", "500", "503")) else None)
        watch_requests(self, self.page)

    def tearDown(self):
        self.context.close()
        self.assertEqual(self.errors, [], "erreurs JavaScript")

    # --- Aides ---------------------------------------------------------------
    def api(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req))

    def item(self, lib, title):
        return next(i for i in self.api(f"/api/library/{lib}")["items"] if i["title"] == title)

    def entries(self, lib, title):
        return self.api("/api/item/" + self.item(lib, title)["id"])["entries"]

    def open(self, hash=""):
        self.page.goto(self.base + "/" + hash)
        self.page.wait_for_selector("#nav .link", state="attached")

    def focused(self):
        return self.page.evaluate("(() => { var e = document.activeElement; return e ? (e.getAttribute('title') || e.getAttribute('aria-label') || e.textContent || e.className).trim() : '' })()")

    def press(self, *keys, wait=120):
        for key in keys:
            self.page.keyboard.press(key)
            self.page.wait_for_timeout(wait)

    def view(self, selector="", **kw):
        return self.page.locator(f"#views > .view:visible {selector}".strip(), **kw)

    def shown_form(self):
        """La fenêtre de champs, une fois H.form installé : il sélectionne le texte du premier champ ~30 ms après l'ouverture (le focus, lui, y est dès l'ouverture) ; un `fill` plus tôt peut écrire dans ce champ.
        Attendre seulement le focus ne suffit pas (TestPersonSheetEditUi, TestAlbumEditUi : une saisie sur 150 dans le mauvais champ). Un premier champ vide n'a rien à sélectionner : le focus suffit alors."""
        form = self.page.locator(".menu.form")
        self.page.wait_for_function("(() => { var f = document.querySelector('.menu.form textarea, .menu.form input'); return f && document.activeElement === f && (!f.value || (f.selectionStart === 0 && f.selectionEnd === f.value.length)) })()")
        return form

    def shown(self, hash):
        """Attend que la page d'adresse `hash` soit affichée. L'adresse change un instant avant que la page suive (`hashchange`) : jusque-là, `view()` désigne encore l'ancienne page, cartes et titre compris."""
        self.page.wait_for_function("h => { var c = window.Hub.current(); return !!c && c.hash === h && c.el.style.display !== 'none'; }", arg=hash)

    def saves(self, position):
        """À employer avec `with` autour de ce qui fait tourner les pages : attend la réponse du serveur à l'enregistrement de cette position de lecture. La liseuse l'enregistre 1,5 s après le dernier geste ; attendre la réponse plutôt qu'un délai tient aussi sur un navigateur lent."""
        return self.page.expect_response(lambda r: r.url.endswith("/api/progress") and r.request.method == "POST" and json.loads(r.request.post_data)["position"] == position)

    def until(self, condition, tries=40):
        """Attend (au plus quelques secondes) que `condition()` devienne vraie : l'écran ou le serveur ne suivent pas à l'instant du clic."""
        for _ in range(tries):
            if condition():
                return
            self.page.wait_for_timeout(100)
        self.fail("la condition n'est jamais devenue vraie")

    def video_time(self):
        return self.page.evaluate("document.querySelector('.player video').currentTime")

    def wait_playing(self, timeout=20000):
        self.page.wait_for_function("(() => { var v = document.querySelector('.player video'); return v && v.currentTime > 0.6 && !v.paused })()", timeout=timeout)


class TestNavigation(UiCase):
    def test_the_ui_server_never_holds_a_tmdb_key(self):
        """Jamais la clé du .env de media_library : aucun test de l'interface ne peut joindre le vrai TMDB."""
        self.assertEqual(self.run_.hub.cfg.tmdb_key, "")
        self.assertFalse(self.api("/api/state")["tmdb"])

    def test_home_shelves_and_remote_navigation(self):
        self.open()
        self.view(".shelf").first.wait_for()
        self.assertIn("Nouveautés", self.view(".shelf h2").all_inner_texts())
        first = self.focused()
        self.assertNotIn("Médiathèque", first)                      # le focus est dans le contenu, pas sur la barre du haut
        self.press("ArrowRight")
        second = self.focused()
        self.assertNotEqual(first, second)
        self.press("ArrowDown", "ArrowDown")
        self.assertNotEqual(self.focused(), second)
        self.press("ArrowLeft", "ArrowLeft", "ArrowLeft")           # jamais bloqué dans un coin
        self.assertNotEqual(self.focused(), "")

    def test_enter_opens_detail_and_back_restores_focus(self):
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        self.press("ArrowRight", "ArrowRight")
        title = self.focused()
        self.press("Enter", wait=600)
        self.assertIn("#/i/", self.page.url)
        self.assertEqual(self.view("h1").first.inner_text(), title)
        self.press("Escape", wait=500)
        self.assertTrue(self.page.url.endswith("#/l/films"))
        self.assertEqual(self.focused(), title)

    def test_filter_genre_menu_and_back_closes_menu_only(self):
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        total = self.view(".grid .card").count()
        self.view("input[type=search]").fill("dceu")
        self.page.wait_for_timeout(700)
        self.assertEqual(self.view(".grid .card.saga").count(), 1)          # les films sont regroupés en sagas : une seule vignette
        self.view("input[type=search]").fill("")
        self.page.wait_for_timeout(700)
        self.assertEqual(self.view(".grid .card").count(), total)
        self.view(".tools .btn", ).first.click()                    # « Genre »
        self.page.wait_for_selector(".veil .opt")
        url = self.page.url
        self.press("Escape", wait=400)
        self.assertEqual(self.page.locator(".veil").count(), 0)
        self.assertEqual(self.page.url, url)
        self.view(".tools .btn").first.click()
        genre = self.page.locator(".veil .opt .lbl").nth(1).inner_text()
        self.page.locator(".veil .opt").nth(1).click()
        self.page.wait_for_timeout(600)
        self.assertEqual(self.view(".tools .btn.flt").first.inner_text(), "Genre : " + genre)
        self.assertTrue(0 < self.view(".grid .card").count() <= total)
        self.assertEqual(self.page.locator(".veil").count(), 0)

    def test_filter_typing_keeps_focus_in_field(self):
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        field = self.view("input[type=search]")
        field.click()
        self.page.keyboard.type("dc", delay=150)
        self.page.wait_for_timeout(700)                                     # le filtre a relancé la liste
        self.assertTrue(field.evaluate("el => el === document.activeElement"))
        self.page.keyboard.type("eu")
        self.assertEqual(field.input_value(), "dceu")

    def test_search_page(self):
        self.open("#/search")
        self.page.fill(".view:visible input[type=search]", "dark")
        self.page.wait_for_selector(".view:visible .results .card")
        self.assertEqual(self.view(".results .card").first.get_attribute("title"), "Dark")

    def test_typing_the_digit_4_is_not_the_back_key(self):
        # Une vraie frappe (keydown) : `fill()` n'en envoie pas. « 4 » est un code de la touche Retour de certaines télécommandes, pas le caractère.
        self.open("#/search")
        field = self.page.locator(".view:visible input[type=search]")
        field.click()
        self.page.keyboard.type("4 mariages", delay=30)
        self.assertEqual(self.page.evaluate("location.hash"), "#/search")
        self.assertEqual(field.input_value(), "4 mariages")

    def test_no_horizontal_overflow_on_phone(self):
        self.context.close()
        self.context = self.browser.new_context(viewport={"width": 390, "height": 800}, has_touch=True)
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        watch_requests(self, self.page)
        for hash in ("", "#/l/films", "#/l/musique", "#/admin", "#/search"):
            self.open(hash)
            self.page.wait_for_timeout(600)
            self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 391, hash)


    def test_a_late_save_of_the_settings_does_not_scroll_the_page_we_moved_to(self):
        """Un réglage enregistré rend le focus à son bouton quand le serveur répond : la page des paramètres, quittée, est masquée, et la page affichée ne doit pas défiler pour « montrer » un bouton qui n'est plus là."""
        self.addCleanup(lambda: self.api("/api/me/settings", {"home_latest": "show"}))
        self.page.set_viewport_size({"width": 1920, "height": 500})
        late = []
        self.page.route(lambda url: url.endswith("/api/me/settings"), lambda route: late.append(route) if route.request.method == "POST" else route.continue_())
        self.open("#/settings?tab=preferences")
        self.page.locator("#views > .settings [data-key='display-home_latest']").click()
        self.page.locator(".menu .opt", has_text="Masqué").click()
        self.until(lambda: len(late) == 1)
        self.page.goto(self.base + "/#/admin")
        self.shown("#/admin")
        self.view(".tabs").wait_for()
        self.page.evaluate("window.scrollTo(0, 300)")
        self.until(lambda: self.page.evaluate("window.scrollY") == 300)
        for route in late:
            route.continue_()
        self.page.wait_for_selector("#views > .settings span:text-is('Sur la page d’accueil : Masqué')", state="attached")       # la page masquée s'est redessinée
        self.assertEqual(self.page.evaluate("window.scrollY"), 300)

class TestDetailPages(UiCase):
    def test_show_seasons_and_episodes(self):
        item = self.item("series", "Dark")
        self.open("#/i/" + item["id"])
        self.view(".ep").first.wait_for()
        self.assertEqual(self.view(".ep").count(), 2)
        self.view(".chip", has_text="Saison 2").click()
        self.assertEqual(self.view(".ep").count(), 1)
        self.assertIn("Retour", self.view(".ep").first.inner_text())

    def test_movie_detail_saga_and_cast(self):
        self.open("#/i/" + self.item("films", "Man of Steel")["id"])
        self.view(".hero").wait_for()
        self.assertEqual(self.view(".sagabox .card").count(), 2)     # la saga

    def test_album_plays_in_the_bar_and_moves_to_next_track(self):
        self.open("#/i/" + self.item("musique", "Discovery")["id"])
        self.view(".trk").first.wait_for()
        self.view(".actions .btn").first.click()
        self.page.wait_for_selector("#abar:not([hidden])")
        self.assertEqual(self.page.inner_text("#abar .ti"), "One More Time")
        self.assertEqual(self.page.locator(".trk.now").count(), 1)
        self.page.locator("#abar .btn").nth(2).click()               # suivant
        self.page.wait_for_function("document.querySelector('#abar .ti').textContent !== 'One More Time'")     # les pistes d'essai durent 1 s : la file avance vite
        self.assertEqual(self.page.locator(".trk.now").count(), 1)
        self.page.locator("#abar .btn").last.click()                 # fermer
        self.assertTrue(self.page.locator("#abar").is_hidden())

    def test_a_listened_track_shows_no_check_mark(self):
        track = self.entries("musique", "Discovery")[0]["id"]
        self.api("/api/progress", {"entry": track, "position": 3, "duration": 3, "done": True})        # écoutée jusqu'au bout
        self.addCleanup(lambda: self.api(f"/api/entry/{track}/seen", {"done": False}))
        self.open("#/i/" + self.item("musique", "Discovery")["id"])
        self.view(".trk").first.wait_for()
        self.assertEqual(self.view(".trk .seen").count(), 0)

    def test_guests_of_a_track_come_from_its_artist_or_its_title(self):
        self.open("#/i/" + self.item("musique", "Discovery")["id"])
        self.view(".trk").first.wait_for()
        guests = lambda title, artist: self.page.evaluate("([t, a]) => Hub.music.guests(t, a)", [title, artist])
        self.assertEqual(guests("Protovision", "Kavinsky feat. Havoc"), {"title": "Protovision", "guests": "Havoc"})
        self.assertEqual(guests("Alive 1997 (feat. Quelqu'un)", "Mouss"), {"title": "Alive 1997", "guests": "Quelqu'un"})
        self.assertEqual(guests("One More Time", "Daft Punk"), {"title": "One More Time", "guests": ""})
        self.assertEqual(self.view(".trk .ti small").count(), 0)           # aucune piste de l'album n'a d'invité : rien sous les titres

    def test_the_line_under_a_track_title_follows_the_album_artist(self):
        self.open("")
        credit = lambda title, artist, album: self.page.evaluate("([t, a, b]) => Hub.music.credit(t, a, b)", [title, artist, album])
        self.assertEqual(credit("One More Time", "Daft Punk", "Daft Punk"), {"title": "One More Time", "line": ""})
        self.assertEqual(credit("Protovision", "Kavinsky feat. Havoc", "Kavinsky"), {"title": "Protovision", "line": "feat. Havoc"})
        self.assertEqual(credit("Alive 1997 (feat. Quelqu'un)", "Mouss", "mouss "), {"title": "Alive 1997", "line": "feat. Quelqu'un"})
        self.assertEqual(credit("New Tristram", "Russell Brower, Laurence Juber & Matt Uelmen", "Various Artists"), {"title": "New Tristram", "line": "Russell Brower, Laurence Juber & Matt Uelmen"})
        self.assertEqual(credit("Titre (feat. Invité)", "Mouss", "Various Artists"), {"title": "Titre", "line": "Mouss feat. Invité"})
        self.assertEqual(credit("Titre", "", "Various Artists"), {"title": "Titre", "line": ""})

    def test_the_line_under_a_track_title_lists_the_guests_of_artists_without_any_link(self):
        self.open("")
        ids = {"BABYMETAL": "id-baby", "Poppy": "id-poppy", "Electric Callboy": "id-callboy", "Polyphia": "id-poly", "Bloodywood": "id-blood", "A": "id-a", "B": "id-b", "Guest": "id-guest"}
        named = lambda *names: [{"name": n, "id": ids.get(n, "")} for n in names]
        credit = lambda artist, artists, album_ids, album="BABYMETAL", title="Titre": self.page.evaluate("([t, a, b, l, i]) => Hub.music.credit(t, a, b, l, i)", [title, artist, album, artists, album_ids])
        baby = ["id-baby"]
        for artist in ("BABYMETAL feat. Poppy", "BABYMETAL x Poppy", "BABYMETAL & Poppy", "BABYMETAL / Poppy"):        # seule la liste compte, pas la liaison
            self.assertEqual(credit(artist, named("BABYMETAL", "Poppy"), baby), {"title": "Titre", "line": "Poppy"}, artist)
        self.assertEqual(credit("BABYMETAL feat. Polyphia", named("BABYMETAL", "Polyphia"), baby)["line"], "Polyphia")
        self.assertEqual(credit("BABYMETAL x Electric Callboy", named("BABYMETAL", "Electric Callboy"), baby)["line"], "Electric Callboy")
        self.assertEqual(credit("BABYMETAL feat. Poppy, Bloodywood", named("BABYMETAL", "Poppy", "Bloodywood"), baby)["line"], "Poppy, Bloodywood")
        self.assertEqual(credit("A, B", named("A", "B"), [])["line"], "A, B")                                # ni l'un ni l'autre n'est l'artiste de l'album (une compilation) : comme avant
        self.assertEqual(credit("BABYMETAL", named("BABYMETAL"), baby), {"title": "Titre", "line": ""})        # la piste de l'artiste seul : rien
        self.assertEqual(credit("A & B feat. Guest", named("A", "B", "Guest"), ["id-a", "id-b"], album="A & B")["line"], "Guest")     # un artiste d'album à deux identifiants : seul l'invité reste
        self.assertEqual(credit("A & B", named("A", "B"), ["id-a", "id-b"], album="A & B")["line"], "")
        self.assertEqual(credit("BABYMETAL feat. Poppy", named("BABYMETAL", "Poppy"), ["id-autre"], album="Autre")["line"], "BABYMETAL feat. Poppy")        # l'artiste de l'album n'est pas de la piste : comme avant

    def test_without_identifiers_the_guests_are_found_by_name(self):
        self.open("")
        credit = lambda artist, artists, album_ids, album: self.page.evaluate("([a, b, l, i]) => Hub.music.credit('Titre', a, b, l, i)", [artist, album, artists, album_ids])
        unpaired = [{"name": "BABYMETAL", "id": ""}, {"name": "Poppy", "id": ""}]          # ARTISTS et MUSICBRAINZ_ARTISTID de longueurs différentes : le hub n'en associe aucun
        self.assertEqual(credit("BABYMETAL feat. Poppy", unpaired, ["id-baby"], "babymetal ")["line"], "Poppy")
        self.assertEqual(credit("BABYMETAL feat. Poppy", unpaired, [], "BABYMETAL")["line"], "Poppy")
        self.assertEqual(credit("BABYMETAL feat. Poppy", [{"name": "BABYMETAL", "id": "id-baby"}, {"name": "Poppy", "id": ""}], ["id-baby"], "BABYMETAL")["line"], "Poppy")      # un seul identifiant manque : toute la piste se compare par les noms
        self.assertEqual(credit("Various x Poppy", unpaired, ["id-va"], "Various Artists")["line"], "Various x Poppy")      # compilation : comme avant

    def test_a_file_without_artists_keeps_the_rule_on_the_artist_tag(self):
        self.open("")
        credit = lambda title, artist, album, artists=None: self.page.evaluate("([t, a, b, l]) => Hub.music.credit(t, a, b, l, ['id-kav'])", [title, artist, album, artists])
        for artists in (None, []):
            self.assertEqual(credit("Protovision", "Kavinsky feat. Havoc", "Kavinsky", artists), {"title": "Protovision", "line": "feat. Havoc"})
            self.assertEqual(credit("New Tristram", "Russell Brower & Matt Uelmen", "Various Artists", artists), {"title": "New Tristram", "line": "Russell Brower & Matt Uelmen"})
            self.assertEqual(credit("Titre (feat. X)", "Kavinsky", "Kavinsky", artists), {"title": "Titre", "line": "feat. X"})
        solo = [{"name": "Kavinsky", "id": "id-kav"}]          # ARTISTS n'y donne aucun invité : celui du titre reste
        self.assertEqual(credit("Titre (feat. X)", "Kavinsky", "Kavinsky", solo), {"title": "Titre", "line": "feat. X"})

    def set_track_artists(self, album, album_artist, artists, credits=None, album_ids=None):
        """Donne aux pistes de l'album les artistes `artists` (dans l'ordre) et à l'album l'artiste `album_artist` ; tout est remis après.
        `credits` : la liste ARTISTS de chaque piste ([{name, id}]), `album_ids` : les identifiants de l'artiste de l'album."""
        db = self.run_.hub.db
        rows = db.query("SELECT id, meta FROM entries WHERE item_id=? ORDER BY number", (album["id"],))
        row = db.one("SELECT grp, meta FROM items WHERE id=?", (album["id"],))
        self.addCleanup(db.execute, "UPDATE items SET grp=?, meta=? WHERE id=?", (row["grp"], row["meta"], album["id"]))
        for r in rows:
            self.addCleanup(db.execute, "UPDATE entries SET meta=? WHERE id=?", (r["meta"], r["id"]))
        for r, artist in zip(rows, artists):
            meta = json.loads(r["meta"])
            meta.setdefault("info", {})["artist"] = artist
            db.execute("UPDATE entries SET meta=? WHERE id=?", (json.dumps(meta), r["id"]))
        for r, listed in zip(rows, credits or []):
            meta = json.loads(db.one("SELECT meta FROM entries WHERE id=?", (r["id"],))["meta"])
            meta["info"]["artists"] = listed
            db.execute("UPDATE entries SET meta=? WHERE id=?", (json.dumps(meta), r["id"]))
        meta = json.loads(row["meta"])
        meta["artist"] = album_artist
        if album_ids:
            meta["artist_mbids"] = album_ids
        db.execute("UPDATE items SET grp=?, meta=? WHERE id=?", (album_artist, json.dumps(meta), album["id"]))

    def test_a_compilation_shows_the_artist_of_each_track_under_its_title(self):
        album = self.item("musique", "Discovery")
        self.set_track_artists(album, "Various Artists", ["Russell Brower & Laurence Juber", "Matt Uelmen feat. Quelqu'un", "Daft Punk"])
        self.open("#/i/" + album["id"])
        self.view(".trk").first.wait_for()
        self.assertEqual(self.view(".trk .ti small").all_inner_texts()[:3], ["Russell Brower & Laurence Juber", "Matt Uelmen feat. Quelqu'un", "Daft Punk"])

    def test_an_album_of_one_artist_shows_nothing_under_the_titles_but_the_guests(self):
        album = self.item("musique", "Discovery")
        self.set_track_artists(album, "Daft Punk", ["Daft Punk", "Daft Punk feat. Quelqu'un", "daft punk"])
        self.open("#/i/" + album["id"])
        self.view(".trk").first.wait_for()
        self.assertEqual(self.view(".trk .ti small").all_inner_texts(), ["feat. Quelqu'un"])

    def test_the_guests_of_the_artists_list_show_under_the_titles_as_names_only(self):
        album = self.item("musique", "Discovery")
        named = lambda *names: [{"name": n, "id": "id-" + n.lower().replace(" ", "")} for n in names]
        self.set_track_artists(album, "BABYMETAL", ["BABYMETAL feat. Poppy", "BABYMETAL x Electric Callboy", "BABYMETAL"],
                               credits=[named("BABYMETAL", "Poppy"), named("BABYMETAL", "Electric Callboy"), named("BABYMETAL")], album_ids=["id-babymetal"])
        self.open("#/i/" + album["id"])
        self.view(".trk").first.wait_for()
        self.assertEqual(self.view(".trk .ti small").all_inner_texts(), ["Poppy", "Electric Callboy"])

    def set_discs(self, album, discs, titles=None):
        """Range les pistes de l'album sur les disques `discs` (un numéro par piste, dans l'ordre) et donne à l'album `titles` ({"2": "Bonus"}) comme titres de disques ; tout est remis après."""
        db = self.run_.hub.db
        rows = db.query("SELECT id, disc FROM entries WHERE item_id=? ORDER BY number", (album["id"],))
        row = db.one("SELECT meta FROM items WHERE id=?", (album["id"],))
        self.addCleanup(db.execute, "UPDATE items SET meta=? WHERE id=?", (row["meta"], album["id"]))
        for r in rows:
            self.addCleanup(db.execute, "UPDATE entries SET disc=? WHERE id=?", (r["disc"], r["id"]))
        for r, disc in zip(rows, discs):
            db.execute("UPDATE entries SET disc=? WHERE id=?", (disc, r["id"]))
        meta = json.loads(row["meta"])
        meta["discs"] = len(set(discs))
        if titles is not None:
            meta["disc_titles"] = titles
        db.execute("UPDATE items SET meta=? WHERE id=?", (json.dumps(meta), album["id"]))

    def disc_headings(self, album):
        self.open("#/i/" + album["id"])
        self.view(".trk").first.wait_for()
        return self.view("h3.grp").all_inner_texts()

    def test_the_title_of_a_disc_shows_after_its_number(self):
        album = self.item("musique", "Discovery")
        self.set_discs(album, [1, 1, 2], {"2": "Bonus"})
        self.assertEqual(self.disc_headings(album), ["Disque 1", "Disque 2 · Bonus"])

    def test_discs_without_a_title_keep_their_number_alone(self):
        album = self.item("musique", "Discovery")
        self.set_discs(album, [1, 1, 2])
        self.assertEqual(self.disc_headings(album), ["Disque 1", "Disque 2"])

    def test_an_album_of_one_disc_shows_no_disc_heading_even_with_a_title(self):
        album = self.item("musique", "Discovery")
        self.set_discs(album, [1, 1, 1], {"1": "Live à Paris"})
        self.assertEqual(self.disc_headings(album), [])

    def test_the_title_of_a_disc_that_is_not_in_the_album_is_ignored(self):
        album = self.item("musique", "Discovery")
        self.set_discs(album, [1, 1, 2], {"2": 7, "3": "Fantôme", "1": ""})
        self.assertEqual(self.disc_headings(album), ["Disque 1", "Disque 2"])

    def album_facts(self, album, types):
        """La ligne de faits de la fiche de l'album, quand l'album porte les types `types` (RELEASETYPE) ; l'album est remis après."""
        db = self.run_.hub.db
        row = db.one("SELECT meta FROM items WHERE id=?", (album["id"],))
        self.addCleanup(db.execute, "UPDATE items SET meta=? WHERE id=?", (row["meta"], album["id"]))
        if types is not None:
            db.execute("UPDATE items SET meta=? WHERE id=?", (json.dumps({**json.loads(row["meta"]), "release_types": types}), album["id"]))
        self.page.goto("about:blank")                                       # une même adresse à « # » près ne recharge pas la page : la fiche garderait l'ancien type
        self.open("#/i/" + album["id"])
        self.view(".trk").first.wait_for()
        return self.view(".info .meta").inner_text()

    def test_the_facts_line_of_an_album_ends_with_its_type(self):
        album = self.item("musique", "Discovery")
        self.assertEqual(self.album_facts(album, ["album"]), "2001 · 3 pistes · FLAC · Album")

    def test_the_facts_line_names_each_type_in_french(self):
        album = self.item("musique", "Discovery")
        for types, shown in ((["single"], "Single"), (["ep"], "EP"), (["album", "live"], "Album, Live"), (["soundtrack"], "Bande originale"),
                             (["compilation", "remix"], "Compilation, Remix"), (["dj-mix"], "Dj-mix")):
            with self.subTest(types):
                self.assertTrue(self.album_facts(album, types).endswith(" · FLAC · " + shown))

    def test_the_facts_line_of_an_album_without_type_is_unchanged(self):
        album = self.item("musique", "Discovery")
        self.assertEqual(self.album_facts(album, None), "2001 · 3 pistes · FLAC")
        self.assertEqual(self.album_facts(album, [7, ""]), "2001 · 3 pistes · FLAC")

    def test_admin_runs_an_update(self):
        self.open("#/admin")
        self.view(".panel").first.wait_for()
        with self.page.expect_response(lambda r: r.url.endswith("/api/scan") and r.request.method == "POST") as started:
            self.view("button", has_text="Tout mettre à jour").click()
        job = started.value.json()["job"]                                                    # la tâche qu'on vient de lancer, pas une ligne du démarrage ni une autre qui porterait le même titre
        self.assertEqual(job["label"], "Mise à jour · tout")
        expect(self.view(f'.job[data-job="{job["id"]}"] .jt span')).to_have_text("terminée", timeout=60_000)


def probe_summary(width, height, hdr=False, audio=(), subs=()):
    """Un résumé ffprobe tel que la base le garde : ce que le serveur lit pour les badges (taille, HDR, langues ; « + » au bout d'un code : commentaire ou sous-titres forcés)."""
    def tracks(codes, flag):
        return [{"index": i, "lang": c.rstrip("+"), flag: c.endswith("+"), "title": "", "default": i == 0, "codec": "aac", "channels": 2} for i, c in enumerate(codes)]
    return {"container": "mkv", "duration": 8.0, "bitrate": 1, "size": 1, "video": {"codec": "h264", "profile": "", "width": width, "height": height, "fps": 24, "depth": 8, "pix_fmt": "yuv420p", "hdr": hdr, "bitrate": 1},
            "audio": tracks(audio, "commentary"), "subs": tracks(subs, "forced")}


class TestDiscord(UiCase):
    """Le bot Discord branché (un faux bot sur la machine, voir test_discord) : « ▶ Discord » sur l'album et sur la piste, la télécommande de la musique."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        import threading
        from http.server import ThreadingHTTPServer
        from tests.test_discord import FakeBot
        track = {"id": 1, "relativePath": "a.flac", "fullPath": "/music/a.flac", "title": "Un morceau du salon"}
        answers = {"/api/play": (200, {"queued": 2}), "/api/pause": (200, {"ok": True}), "/api/status": (200, {"current": track, "paused": False, "queue": [], "voiceChannelId": 2 ** 62 + 1})}
        cls.bot = ThreadingHTTPServer(("127.0.0.1", 0), type("Bot", (FakeBot,), {"answers": answers, "seen": []}))
        threading.Thread(target=cls.bot.serve_forever, daemon=True).start()
        cls.run_.hub.cfg.discord_url, cls.run_.hub.cfg.discord_token = f"http://127.0.0.1:{cls.bot.server_port}", "jeton"

    @classmethod
    def tearDownClass(cls):
        cls.bot.shutdown()
        cls.bot.server_close()
        super().tearDownClass()

    def sent(self):
        return [(path, body) for _, path, _, body in self.bot.RequestHandlerClass.seen]

    def setUp(self):
        super().setUp()
        del self.bot.RequestHandlerClass.seen[:]

    def test_the_album_button_sends_its_folder_and_says_how_many_tracks_were_added(self):
        self.open("#/i/" + self.item("musique", "Discovery")["id"])
        self.view(".actions .btn", has_text="Discord").click()
        expect(self.page.locator("#toast")).to_have_text("Ajouté sur Discord : 2 pistes")
        self.assertEqual(self.sent(), [("/api/play", {"path": "Daft Punk/2001 - Discovery", "voiceChannelId": None})])

    def test_the_menu_of_a_track_sends_the_track(self):
        self.open("#/i/" + self.item("musique", "Discovery")["id"])
        self.view(".trkmore").first.click()
        self.page.locator(".menu .opt", has_text="▶ Discord").click()
        expect(self.page.locator("#toast")).to_have_text("Ajouté sur Discord : 2 pistes")
        self.assertEqual(self.sent(), [("/api/play", {"path": "Daft Punk/2001 - Discovery/01 - One More Time.flac", "voiceChannelId": None})])

    def test_the_remote_shows_what_plays_and_pauses_it(self):
        self.open("#/l/musique")
        self.view(".tools .btn", has_text="Discord").click()
        expect(self.page.locator(".menu.queue .qrow.now")).to_have_text(re.compile("Un morceau du salon"))
        self.page.locator(".menu.queue .btn", has_text="Pause").click()
        self.until(lambda: ("/api/pause", None) in self.sent())
        self.page.keyboard.press("Escape")


class TestQualityTags(UiCase):
    """Les badges de qualité et de langues, sous le titre d'un film et sous les saisons d'une série : seulement ce que l'API donne, rien quand le fichier n'est pas sondé, jamais de focus."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        db = cls.run_.hub.db
        rows = {(r["title"], r["season"], r["number"]): r["entry"] for r in db.query(
            "SELECT i.title, e.season, e.number, e.id AS entry FROM entries e JOIN items i ON i.id = e.item_id WHERE e.kind='video'")}
        db.execute("UPDATE entries SET probe=NULL WHERE kind='video'")                  # rien de sondé, sauf ce qui suit (la tâche du démarrage a sondé ce qu'elle a pu)
        probes = {("Direct", None, None): probe_summary(3840, 1600, True, ("fre", "eng", "eng+"), ("eng", "fre+", "fra")),
                  ("Dark", 1, 1): probe_summary(1920, 1080, True, ("ger", "fre"), ("fre", "eng")),
                  ("Dark", 1, 2): probe_summary(1920, 800, False, ("ger",), ("fre",)),
                  ("Vidéo Série", 1, 1): probe_summary(1280, 720, False, ("und",)),
                  ("Vidéo Série", 1, 2): probe_summary(1280, 720),
                  ("Man of Steel", None, None): probe_summary(3840, 2160)}
        for (title, season, number), probe in probes.items():
            entry = next(e for (t, s, n), e in rows.items() if t == title and (season is None or (s, n) == (season, number)))
            db.set_probe(entry, probe)

    def tags(self, scope=".hero"):
        """[(libellé du groupe, [badges])] de la rangée de badges de `scope`, ou None s'il n'y en a pas."""
        row = self.view(f"{scope} .tags")
        if not row.count() or not row.first.is_visible():
            return None
        return row.first.evaluate("el => Array.prototype.map.call(el.querySelectorAll('.tgrp'), g => { var l = g.querySelector('.tlab'); "
                                  "return [l ? l.textContent : '', Array.prototype.map.call(g.querySelectorAll('.tag'), t => t.textContent)]; })")

    def open_item(self, lib, title, ready=".hero"):
        self.open("#/i/" + self.item(lib, title)["id"])
        self.view(ready).first.wait_for()

    def test_a_film_shows_its_quality_hdr_and_languages(self):
        self.open_item("films", "Direct")
        self.assertEqual(self.tags(), [["", ["4K", "HDR"]], ["Audio", ["FR", "EN"]], ["Sous-titres", ["EN", "FR"]]])
        self.assertEqual(self.view(".hero .tags .sep").count(), 2)                       # « · » entre les groupes, pas avant le premier

    def test_a_film_that_is_not_probed_shows_nothing(self):
        self.open_item("films", "Long")
        self.assertEqual(self.view(".hero .tags").count(), 0)
        self.assertEqual(self.view(".hero .meta").count(), 1)

    def test_each_season_shows_what_all_its_probed_episodes_share(self):
        self.open_item("series", "Dark", ".ep")
        self.assertEqual(self.tags(".episodes"), [["", ["Full HD"]], ["Audio", ["DE"]], ["Sous-titres", ["FR"]]])
        self.assertIsNone(self.tags(".hero"))                                            # une série les porte sur ses saisons, pas sous son titre
        self.view(".chip", has_text="Saison 2").click()
        self.until(lambda: self.view(".ep").count() == 1)
        self.assertIsNone(self.tags(".episodes"))                                        # aucun épisode sondé : rien, pas de rangée vide
        self.view(".chip", has_text="Saison 1").click()
        self.until(lambda: self.tags(".episodes") is not None)

    def test_an_empty_list_hides_its_group(self):
        self.open_item("series", "Vidéo Série", ".ep")
        self.assertEqual(self.tags(".episodes"), [["", ["HD"]]])
        self.assertEqual(self.view(".episodes .tags .sep").count(), 0)

    def test_the_tags_never_take_the_focus(self):
        self.open_item("films", "Direct")
        focusable = "a, button, input, select, textarea, [tabindex], .f"
        self.assertEqual(self.view(f".hero .tags :is({focusable})").count(), 0)
        for _ in range(12):
            self.press("ArrowDown")
            self.press("ArrowRight")
            self.assertFalse(self.page.evaluate("!!(document.activeElement && document.activeElement.closest('.tags'))"))

    def test_the_labels_follow_the_language_of_the_page(self):
        self.context.add_cookies([{"name": "hub_lang", "value": "en", "url": self.base}])
        self.page.add_init_script("localStorage.setItem('hub.lang', JSON.stringify('en'))")
        self.open_item("films", "Direct")
        self.assertEqual(self.tags(), [["", ["4K", "HDR"]], ["Audio", ["FR", "EN"]], ["Subtitles", ["EN", "FR"]]])

    def test_they_fit_on_every_device(self):
        for device, width in (("phone", 360), ("phone", 390), ("tablet", 800), ("tv", 1920), ("pc", 1280)):
            with self.subTest(device=device):
                context = self.browser.new_context(viewport={"width": width, "height": 800})          # un appareil par page : l'appareil retenu ne se change pas en cours de route
                self.addCleanup(context.close)
                context.add_init_script(f"localStorage.setItem('hub.device', JSON.stringify('{device}'))")
                self.page = context.new_page()
                self.page.on("pageerror", lambda e: self.errors.append(str(e)))
                watch_requests(self, self.page)
                self.open_item("films", "Direct")
                self.assertEqual(self.page.evaluate("document.documentElement.getAttribute('data-device')"), device)
                box, column = self.view(".hero .tags").bounding_box(), self.view(".hero .info").bounding_box()
                self.assertGreater(box["height"], 0)
                self.assertLessEqual(box["x"] + box["width"], column["x"] + column["width"] + 0.5)           # dans la colonne du texte : ils passent à la ligne plutôt que de déborder
                last = self.view(".hero .tags .tag").last.bounding_box()
                self.assertLessEqual(last["x"] + last["width"], column["x"] + column["width"] + 0.5)
                self.assertFalse(self.page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth"))
                size = self.view(".hero .tags .tag").first.evaluate("el => parseFloat(getComputedStyle(el).fontSize)")
                self.assertGreaterEqual(size, 12)                                         # lisible, même sur un téléphone

    # --- Sur la vignette d'un film : la qualité seule, sur l'affiche ---------
    def card(self, lib, title):
        return self.view(f".card[data-key='{self.item(lib, title)['id']}']")

    def test_a_film_card_shows_its_quality_on_its_poster(self):
        self.open("#/l/films")
        self.card("films", "Direct").wait_for()
        self.assertEqual(self.card("films", "Direct").locator(".poster .qual").inner_text(), "4K HDR")
        self.assertEqual(self.card("films", "Long").locator(".qual").count(), 0)                 # pas sondé : rien
        self.assertEqual(self.view(".qual :is(a, button, [tabindex], .f)").count(), 0)          # une étiquette : rien à atteindre
        self.open("#/l/series")
        self.card("series", "Dark").wait_for()
        self.assertEqual(self.view(".card .qual").count(), 0)                                    # une série n'en porte pas sur sa vignette

    def test_the_quality_stays_clear_of_the_part_and_of_the_progress(self):
        film = self.item("films", "Man of Steel")["id"]
        self.api("/api/progress", {"entry": self.entries("films", "Man of Steel")[0]["id"], "position": 300, "duration": 8000})
        self.addCleanup(lambda: self.api("/api/item/" + film + "/seen", {"done": False}))
        self.open("#/saga/films?g=Saga%20DCEU")
        card = self.view(f".card[data-key='{film}']")
        card.locator(".qual").wait_for()
        boxes = [card.locator(sel).bounding_box() for sel in (".part", ".qual", ".badge")]
        self.assertTrue(all(boxes), boxes)
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                apart = a["x"] + a["width"] <= b["x"] or b["x"] + b["width"] <= a["x"] or a["y"] + a["height"] <= b["y"] or b["y"] + b["height"] <= a["y"]
                self.assertTrue(apart, (a, b))

    def test_the_card_quality_fits_on_every_device(self):
        for device, width in (("phone", 360), ("tablet", 800), ("tv", 1920), ("pc", 1280)):
            with self.subTest(device=device):
                context = self.browser.new_context(viewport={"width": width, "height": 800})
                self.addCleanup(context.close)
                context.add_init_script(f"localStorage.setItem('hub.device', JSON.stringify('{device}'))")
                self.page = context.new_page()
                self.page.on("pageerror", lambda e: self.errors.append(str(e)))
                watch_requests(self, self.page)
                self.open("#/l/films")
                chip = self.card("films", "Direct").locator(".qual")
                chip.wait_for()
                box, poster = chip.bounding_box(), self.card("films", "Direct").locator(".poster").bounding_box()
                self.assertLessEqual(box["x"] + box["width"], poster["x"] + poster["width"] / 2 + 0.5)        # dans la moitié gauche : la coche ou « En cours » ont la droite
                self.assertGreaterEqual(chip.evaluate("el => parseFloat(getComputedStyle(el).fontSize)"), 11)


class TestVideoPlayer(UiCase):
    def begin(self, lib, title):
        entry = self.entries(lib, title)[0]["id"]
        self.open("#/play/" + entry)
        self.page.wait_for_selector(".player video")
        return entry

    def test_ac3_file_is_converted_and_plays_with_subtitles(self):
        self.begin("films", "Long")
        self.wait_playing()
        self.assertEqual(self.page.inner_text(".player .pill"), "Son converti")
        self.page.locator(".player .btn", has_text="Sous-titres").click()
        self.page.wait_for_selector(".veil .opt")
        self.page.locator(".veil .opt").nth(1).click()
        self.page.wait_for_function("document.querySelector('.player .cue').textContent.indexOf('Premier') >= 0", timeout=15000)
        self.assertEqual(self.page.locator(".cue i").count(), 1)      # l'italique est gardé
        self.assertIsNone(self.page.evaluate("localStorage.getItem('hub.subLang')"))        # le choix vaut pour cette lecture : les préférences durables sont celles du compte

    def test_on_a_phone_every_control_stays_on_screen(self):
        """Sur un téléphone, en hauteur comme en largeur, la rangée de boutons du lecteur ne passe plus sous le bord droit."""
        self.begin("films", "Long")
        self.wait_playing()
        for size in ({"width": 390, "height": 844}, {"width": 844, "height": 390}):
            self.page.set_viewport_size(size)
            self.page.mouse.move(size["width"] / 2, size["height"] / 2)            # les contrôles réapparaissent
            self.page.wait_for_function("!document.querySelector('.player .ctl').hidden", timeout=5000)
            outside = self.page.evaluate("""() => [...document.querySelectorAll('.player .btns .btn')].filter(b => b.offsetParent)
                .filter(b => { var r = b.getBoundingClientRect(); return r.left < 0 || r.right > innerWidth || r.bottom > innerHeight; })
                .map(b => b.getAttribute('aria-label'))""")
            self.assertEqual(outside, [], size)
            sub = self.page.locator(".player .btn", has_text="Sous-titres")
            self.assertEqual(sub.get_attribute("aria-label"), "Sous-titres")         # l'icône seule garde son nom

    def test_remote_seek_when_controls_hidden_and_resume(self):
        self.begin("films", "Direct")
        self.wait_playing()
        self.page.wait_for_function("document.querySelector('.player .ctl').hidden", timeout=9000)
        before = self.video_time()
        self.press("ArrowRight", "ArrowRight", "ArrowRight", wait=80)
        self.page.wait_for_timeout(1200)
        self.assertGreater(self.video_time(), before + 25)
        self.press("Enter", wait=300)                                  # pause
        self.assertTrue(self.page.evaluate("document.querySelector('.player video').paused"))
        self.page.wait_for_timeout(300)
        saved = self.api("/api/item/" + self.item("films", "Direct")["id"])["entries"][0]["progress"]
        self.assertGreater(saved["position"], 10)
        self.press("Escape", wait=600)
        self.assertIn("#/", self.page.url)
        # la fiche propose de reprendre
        self.open("#/i/" + self.item("films", "Direct")["id"])
        self.assertIn("Reprendre", self.view(".actions .btn").first.inner_text())
        self.assertGreater(self.api("/api/home")["continue"][0]["position"], 10)

    def test_audio_menu_and_quality_menu_open_and_close(self):
        self.begin("films", "Long")
        self.wait_playing()
        self.page.locator(".player .btn", has_text="Qualité").click()
        self.page.wait_for_selector(".veil .opt")
        self.assertEqual(self.page.locator(".veil .opt").count(), 4)
        self.press("Escape", wait=300)
        self.assertEqual(self.page.locator(".veil").count(), 0)
        self.assertIn("#/play/", self.page.url)                        # Retour a fermé le menu, pas le film

    def test_the_track_menus_never_pile_up(self):
        """Un bouton « Audio », « Sous-titres » ou « Qualité » activé derrière un menu déjà ouvert (la télécommande, un double appui) ferme d'abord ce menu : une seule fenêtre à la fois."""
        self.begin("films", "Long")
        self.wait_playing()
        menus = "Array.prototype.map.call(document.querySelectorAll('.veil .menu'), function (m) { return m.getAttribute('aria-label'); })"
        button = "Array.prototype.filter.call(document.querySelectorAll('.player .btn'), function (b) { return b.textContent.indexOf(%r) >= 0; })[0].click()"
        self.page.locator(".player .btn", has_text="Sous-titres").click()
        self.page.wait_for_selector(".veil .opt")
        for label, expected in (("Sous-titres", "Sous-titres"), ("Audio", "Audio"), ("Audio", "Audio"), ("Qualité", "Qualité"), ("Sous-titres", "Sous-titres")):
            self.page.evaluate(button % label)
            self.page.wait_for_function(f"(() => {{ var m = {menus}; return m.length === 1 && m[0] === {expected!r}; }})()", timeout=5000)
        self.page.evaluate(button % "Audio")
        self.page.evaluate(button % "Sous-titres")
        self.page.wait_for_function(f"(() => {{ var m = {menus}; return m.length === 1 && m[0] === 'Sous-titres'; }})()", timeout=5000)
        self.page.wait_for_timeout(300)
        self.assertEqual(self.page.evaluate(menus), ["Sous-titres"])
        self.press("Escape", wait=400)
        self.assertEqual(self.page.locator(".veil").count(), 0)
        self.assertIn("#/play/", self.page.url)                        # Retour a fermé le seul menu, pas le film

    def test_in_full_screen_the_menus_and_the_messages_show_over_the_film(self):
        """En plein écran, seul le lecteur est affiché : le menu « Sous-titres » et les messages doivent s'y poser, puis revenir dans la page à la sortie."""
        self.begin("films", "Long")
        self.wait_playing()
        self.page.locator(".player .btn[aria-label='Plein écran']").click()
        self.page.wait_for_function("!!document.fullscreenElement")
        self.page.locator(".player .btn", has_text="Sous-titres").click()
        self.page.wait_for_selector(".veil .opt")
        self.assertTrue(self.page.evaluate("document.fullscreenElement.contains(document.querySelector('.veil'))"))
        seen = "(() => { var o = document.querySelector(%s), r = o.getBoundingClientRect(); return o.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)); })()"
        self.assertTrue(self.page.evaluate(seen % "'.veil .opt'"))                                  # le choix est à l'écran, pas derrière le film
        self.assertTrue(self.page.evaluate("!!document.activeElement.closest('.veil')"))             # et la télécommande y est
        self.page.locator(".veil .opt").nth(1).click()
        self.page.wait_for_selector(".veil", state="detached")
        self.page.evaluate("Hub.toast('Essai plein écran', 10000)")
        self.assertTrue(self.page.evaluate("document.fullscreenElement.contains(document.getElementById('toast'))"))
        self.page.evaluate("document.exitFullscreen()")
        self.page.wait_for_function("!document.fullscreenElement && document.getElementById('toast').parentNode === document.body")      # l'événement `fullscreenchange` suit de peu
        self.press("Escape", wait=600)                                                               # le lecteur quitté, les messages marchent encore
        self.page.evaluate("Hub.toast('Après le lecteur')")
        self.assertEqual(self.page.inner_text("#toast"), "Après le lecteur")

    def test_end_of_episode_goes_to_next_one(self):
        eps = self.entries("series", "Vidéo Série")
        self.open("#/play/" + eps[0]["id"])
        self.wait_playing()
        self.page.evaluate("(() => { var v = document.querySelector('.player video'); v.currentTime = v.duration - 0.4 })()")
        self.page.wait_for_function(f"location.hash.indexOf('{eps[1]['id']}') >= 0", timeout=15000)
        self.assertTrue(self.api("/api/item/" + self.item("series", "Vidéo Série")["id"])["entries"][0]["progress"]["done"])
        self.page.wait_for_selector(".player video")
        self.press("Escape", wait=600)
        self.assertNotIn("#/play/", self.page.url)                     # Retour ne rejoue pas l'épisode précédent

    # --- Vitesse de lecture ------------------------------------------------------------
    def rate(self):
        return self.page.evaluate("document.querySelector('.player video').playbackRate")

    def watch_loads(self):
        """Compte les rechargements de la source de la vidéo à partir de maintenant (`loadstart`)."""
        self.page.evaluate("(() => { var v = document.querySelector('.player video'); window.loads = 0; window.src0 = v.src; v.addEventListener('loadstart', function () { window.loads++; }); })()")

    def pick_speed(self, label):
        self.page.locator(".player .btn.spd").click()
        self.page.wait_for_selector(".veil .opt")
        self.page.locator(".veil .opt").filter(has=self.page.locator(".lbl", has_text=re.compile("^" + re.escape(label) + "$"))).click()
        self.page.wait_for_selector(".veil", state="detached")

    def test_the_speed_menu_changes_the_rate_without_reloading_and_comes_back_to_normal(self):
        """« Vitesse » : 1,5× change `playbackRate` sans recharger la source (le film continue où il est, le son garde sa hauteur) ; le bouton l'affiche ; 1× se retrouve aux flèches dans le même menu."""
        self.begin("films", "Direct")
        self.wait_playing()
        self.watch_loads()
        self.page.locator(".player .btn", has_text="Vitesse").click()
        self.page.wait_for_selector(".veil .opt")
        self.assertEqual(self.page.locator(".veil .opt .lbl").all_inner_texts(), ["0,75×", "1×", "1,25×", "1,5×", "2×"])
        self.assertEqual(self.page.evaluate("document.activeElement.querySelector('.lbl').textContent"), "1×")     # le menu s'ouvre sur la vitesse en cours
        self.page.locator(".veil .opt", has_text="1,5×").click()
        self.page.wait_for_selector(".veil", state="detached")
        self.assertEqual(self.rate(), 1.5)
        self.assertTrue(self.page.evaluate("document.querySelector('.player video').preservesPitch !== false"))
        before = self.video_time()
        self.page.wait_for_timeout(1000)
        self.assertGreater(self.video_time(), before + 1.1)                                         # elle avance plus vite qu'une seconde par seconde
        self.assertEqual(self.page.evaluate("window.loads"), 0)
        self.assertEqual(self.page.evaluate("document.querySelector('.player video').src === window.src0"), True)
        self.assertEqual(self.page.inner_text(".player .btn.spd"), "1,5×")
        self.assertIn("on", self.page.get_attribute(".player .btn.spd", "class").split())
        # Retour à 1× à la télécommande : le menu s'ouvre sur 1,5×, 1× est deux crans plus haut.
        self.page.locator(".player .btn.spd").focus()
        self.press("Enter", wait=300)
        self.assertEqual(self.page.evaluate("document.activeElement.querySelector('.lbl').textContent"), "1,5×")
        self.press("ArrowUp", "ArrowUp")
        self.assertEqual(self.page.evaluate("document.activeElement.querySelector('.lbl').textContent"), "1×")
        self.press("Enter", wait=300)
        self.assertEqual(self.rate(), 1)
        self.assertEqual(self.page.inner_text(".player .btn.spd"), "Vitesse")
        self.assertNotIn("on", self.page.get_attribute(".player .btn.spd", "class").split())
        self.assertEqual(self.page.evaluate("window.loads"), 0)

    def test_a_new_opening_of_the_player_starts_at_normal_speed(self):
        """Rien n'est mémorisé : quitter le lecteur puis le rouvrir repart à 1×."""
        entry = self.begin("films", "Direct")
        self.wait_playing()
        self.pick_speed("2×")
        self.assertEqual(self.rate(), 2)
        self.press("Escape", wait=600)
        self.assertNotIn("#/play/", self.page.url)
        self.view(".actions .btn.primary").click()                                                  # « Lecture » sur la fiche : le lecteur gardé de côté revient et repart
        self.shown("#/play/" + entry)
        self.wait_playing()
        self.assertEqual(self.rate(), 1)
        self.assertEqual(self.page.inner_text(".player .btn.spd"), "Vitesse")
        self.assertIsNone(self.page.evaluate("localStorage.getItem('hub.speed')"))

    def test_with_converted_sound_the_speed_survives_a_jump_and_the_clock_stays_right(self):
        """Son converti : un saut relance le flux depuis une autre origine ; la vitesse reste, et la position affichée suit `currentTime` (pas le temps écoulé)."""
        self.begin("films", "Long")
        self.wait_playing()
        self.assertEqual(self.page.inner_text(".player .pill"), "Son converti")
        self.pick_speed("1,5×")
        self.page.locator(".player .seekbar").click(position={"x": 960, "y": 5})         # au milieu : ~45 s, le flux repart de là
        self.page.wait_for_function("(() => { var m = /&start=([0-9.]+)/.exec(document.querySelector('.player video').src); return m && +m[1] > 30; })()", timeout=15000)
        self.wait_playing()
        self.assertEqual(self.rate(), 1.5)
        shown = self.page.evaluate("(() => { var p = document.querySelector('.player .times span').textContent.split(':'); return +p[0] * 60 + +p[1]; })()")
        start = float(re.search(r"&start=([\d.]+)", self.page.evaluate("document.querySelector('.player video').src")).group(1))
        self.assertAlmostEqual(shown, start + self.video_time(), delta=1.5)
        self.assertGreater(start, 30)

    def test_the_next_episode_keeps_the_speed(self):
        """La vitesse tient tant que le lecteur reste ouvert : « Suivant » enchaîne l'épisode à la même vitesse."""
        eps = self.entries("series", "Vidéo Série")
        self.open("#/play/" + eps[0]["id"])
        self.page.wait_for_selector(".player video")
        self.wait_playing(timeout=8000)
        self.pick_speed("1,25×")
        self.page.locator(".player .btn", has_text="Suivant").click()
        self.page.wait_for_function(f"location.hash.indexOf('{eps[1]['id']}') >= 0", timeout=15000)
        self.page.wait_for_function("(() => { var v = document.querySelector('.player video'); return v && v.currentTime > 0.3; })()", timeout=15000)
        self.assertEqual(self.rate(), 1.25)
        self.assertEqual(self.page.inner_text(".player .btn.spd"), "1,25×")

    def test_a_speed_the_browser_refuses_is_not_offered(self):
        """Un navigateur qui refuse une vitesse (exception à l'affectation) : elle n'est pas proposée."""
        self.page.add_init_script("""(() => {
            var d = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'playbackRate');
            Object.defineProperty(HTMLMediaElement.prototype, 'playbackRate', { configurable: true, get: d.get,
                set: function (v) { if (v > 1.5) throw new DOMException('non', 'NotSupportedError'); d.set.call(this, v); } });
        })()""")
        self.begin("films", "Direct")
        self.wait_playing()
        self.page.locator(".player .btn.spd").click()
        self.page.wait_for_selector(".veil .opt")
        self.assertEqual(self.page.locator(".veil .opt .lbl").all_inner_texts(), ["0,75×", "1×", "1,25×", "1,5×"])

    # --- Lecteur ouvert directement, puis quitté ------------------------------------------
    def shown_time(self):
        """La position affichée par le lecteur, en secondes (« 0:45 » -> 45)."""
        return self.page.evaluate("(() => { var p = document.querySelector('.player .times span').textContent.split(':'); return +p[0] * 60 + +p[1]; })()")

    def leave_a_player_opened_directly(self, title, mode):
        """Ouvre `#/play/<id>` par son adresse (rien derrière le lecteur), saute au milieu du film, puis Retour : la fiche prend sa place et le lecteur est mis de côté, pas détruit.
        Vérifie qu'il s'est tu et a lâché son flux, puis revient au lecteur par Retour."""
        entry = self.begin("films", title)
        self.addCleanup(self.run_.hub.db.execute, "DELETE FROM progress WHERE entry_id=?", (entry,))           # la position enregistrée ferait reprendre au milieu les tests suivants
        self.wait_playing()
        self.assertEqual(self.page.inner_text(".player .pill"), mode)
        self.page.locator(".player .seekbar").click(position={"x": 960, "y": 5})                                  # au milieu : au-delà des 20 s sous lesquelles rien n'est enregistré
        self.page.wait_for_function("(() => { var v = document.querySelector('.player video'); return !v.paused && !v.seeking && v.readyState >= 3; })()", timeout=15000)
        self.until(lambda: self.shown_time() > 25)
        sheet = "#/i/" + self.item("films", title)["id"]
        asked = []
        self.press("Escape")
        self.shown(sheet)
        left = self.shown_time()
        self.page.wait_for_function("(() => { var v = document.querySelector('.player video'); return v.paused && !v.getAttribute('src') && v.networkState === HTMLMediaElement.NETWORK_EMPTY; })()", timeout=5000)
        self.page.on("request", lambda r: asked.append(r.url) if f"/media/{entry}/" in r.url else None)
        self.until(lambda: abs(self.entries("films", title)[0]["progress"]["position"] - left) < 2)               # la position est enregistrée en partant
        expect(self.view(".actions .btn").first).to_be_visible()
        self.assertEqual(asked, [])                                                                              # le lecteur de côté ne lit plus rien
        # Retour depuis la fiche : le même lecteur revient, au même endroit, en pause.
        self.press("Escape")
        self.shown("#/play/" + entry)
        self.page.wait_for_function("document.querySelector('.player video').readyState >= 2", timeout=15000)
        self.assertAlmostEqual(self.shown_time(), left, delta=2)
        self.assertTrue(self.page.evaluate("document.querySelector('.player video').paused"))
        self.assertEqual(self.focused(), "Lecture / pause")
        self.assertTrue(self.page.evaluate("Hub.current().el.querySelector('.btns .btn .ic').outerHTML === Hub.icon('play').outerHTML"))      # l'icône dit la pause
        self.press("Enter")
        self.wait_playing()

    def test_a_player_opened_directly_then_left_goes_quiet_in_direct_play(self):
        self.leave_a_player_opened_directly("Direct", "Lecture directe")

    def test_a_player_opened_directly_then_left_goes_quiet_with_converted_sound(self):
        self.leave_a_player_opened_directly("Long", "Son converti")

    def park_in_the_middle(self, title):
        """Ouvre `title` par son adresse, saute au milieu, puis Retour vers la fiche : le lecteur est mis de côté. Rend l'entrée et l'adresse de la fiche."""
        entry = self.begin("films", title)
        self.addCleanup(self.run_.hub.db.execute, "DELETE FROM progress WHERE entry_id=?", (entry,))
        self.wait_playing()
        self.page.locator(".player .seekbar").click(position={"x": 960, "y": 5})
        self.until(lambda: self.shown_time() > 25)
        sheet = "#/i/" + self.item("films", title)["id"]
        self.press("Escape")
        self.shown(sheet)
        self.page.wait_for_function("document.querySelector('.player video').networkState === HTMLMediaElement.NETWORK_EMPTY", timeout=5000)
        return entry, sheet

    def test_the_resume_card_brings_back_a_parked_player_playing(self):
        """Un lien vers le lecteur mis de côté (la carte « Reprendre » de l'accueil) est une demande de lecture, comme « Lecture » sur la fiche : seul Retour le rouvre en pause."""
        entry, _ = self.park_in_the_middle("Direct")
        self.page.evaluate("location.hash = '#/'")
        self.shown("#/")
        self.view(f"a.card[href='#/play/{entry}']").click()
        self.shown("#/play/" + entry)
        self.page.wait_for_function("(() => { var v = Hub.current().el.querySelector('video'); return v.currentTime > 20 && !v.paused; })()", timeout=15000)

    def test_leaving_while_a_converted_stream_is_still_starting_keeps_the_resume_point(self):
        """Son converti, reprise à 40 s : le serveur n'a pas encore dit de quelle image clé partir quand on quitte. La position gardée est celle visée, pas 0."""
        entry = self.entries("films", "Long")[0]["id"]
        self.addCleanup(self.run_.hub.db.execute, "DELETE FROM progress WHERE entry_id=?", (entry,))
        self.api("/api/progress", {"entry": entry, "position": 40.3, "duration": 90, "done": False})
        held, gate = [], {"closed": True}
        self.page.route("**/api/play/*/start*", lambda route: held.append(route) if gate["closed"] else route.continue_())
        self.open("#/play/" + entry)
        self.until(lambda: held)                                                                 # le départ est demandé, sa réponse attend
        sheet = "#/i/" + self.item("films", "Long")["id"]
        self.press("Escape")
        self.shown(sheet)
        gate["closed"] = False
        for route in held:
            route.continue_()
        self.view(".actions .btn.primary").click()
        self.shown("#/play/" + entry)
        self.page.wait_for_function("(() => { var m = /&start=([0-9.]+)/.exec(Hub.current().el.querySelector('video').src); return m && +m[1] > 30; })()", timeout=15000)

    def test_a_player_brought_back_by_back_and_left_without_playing_writes_nothing(self):
        """Rouvert par Retour, puis quitté sans avoir rejoué : sa position, déjà enregistrée en partant, peut être périmée (une autre lecture a avancé depuis). Il ne la réécrit pas."""
        entry, sheet = self.park_in_the_middle("Direct")
        self.api("/api/progress", {"entry": entry, "position": 50, "duration": 60, "done": False})          # une autre lecture est allée plus loin
        self.press("Escape")
        self.shown("#/play/" + entry)
        self.page.wait_for_function("Hub.current().el.querySelector('video').readyState >= 2", timeout=15000)
        sent = []
        self.page.on("request", lambda r: sent.append(r.post_data_json) if r.url.endswith("/api/progress") else None)
        self.page.evaluate("location.hash = '#/'")                                               # mis de côté une deuxième fois
        self.shown("#/")
        self.page.wait_for_function("document.querySelector('.player video').networkState === HTMLMediaElement.NETWORK_EMPTY", timeout=5000)
        self.page.evaluate("Hub.dropParked()")                                                    # puis détruit
        self.page.wait_for_function("!document.querySelector('.player')")
        self.assertEqual([b for b in sent if b["entry"] == entry], [])
        self.assertEqual(self.entries("films", "Direct")[0]["progress"]["position"], 50)

    def test_unplayable_file_shows_error_with_actions(self):
        broken = self.entries("films", "Sans Etiquette")[0]["id"]
        self.open("#/play/" + broken)
        self.page.wait_for_selector(".player .err:not([hidden])", timeout=15000)
        self.assertIn("Lecture impossible", self.page.inner_text(".player .err"))

    def test_a_typed_address_brings_back_a_parked_player_playing(self):
        """L'adresse du lecteur mis de côté, tapée ou collée dans le navigateur, est une demande de lecture ; le bouton Retour du navigateur, lui, le rouvre en pause."""
        entry, sheet = self.park_in_the_middle("Direct")
        self.page.go_back()                                                                          # le Retour du navigateur, sans la touche de l'application
        self.shown("#/play/" + entry)
        self.page.wait_for_function("Hub.current().el.querySelector('video').readyState >= 2", timeout=15000)
        self.assertTrue(self.page.evaluate("Hub.current().el.querySelector('video').paused"))
        self.page.go_forward()
        self.shown(sheet)
        self.page.goto(self.base + "/#/play/" + entry)                                              # même document : seul le fragment change, comme une adresse tapée
        self.shown("#/play/" + entry)
        self.page.wait_for_function("(() => { var v = Hub.current().el.querySelector('video'); return v.currentTime > 20 && !v.paused; })()", timeout=15000)

    def test_a_player_left_on_its_error_panel_comes_back_to_it_without_reloading(self):
        """« Lecture impossible » : rien ne se lit. Quitté puis retrouvé par Retour, le lecteur montre le même panneau, sans relancer la source (« Réessayer » le fait)."""
        broken = self.entries("films", "Sans Etiquette")[0]["id"]
        self.open("#/play/" + broken)
        self.page.wait_for_selector(".player .err:not([hidden])", timeout=15000)
        self.press("Escape")
        self.page.wait_for_function("Hub.current().hash.indexOf('#/play/') < 0")
        asked = []
        self.page.on("request", lambda r: asked.append(r.url) if f"/media/{broken}/" in r.url or f"/api/play/{broken}" in r.url else None)
        self.press("Escape")
        self.shown("#/play/" + broken)
        expect(self.page.locator(".player .err")).to_contain_text("Lecture impossible")
        expect(self.page.locator(".player .err .btn", has_text="Réessayer")).to_be_visible()
        self.page.evaluate("new Promise(function (done) { setTimeout(done, 0); })")                 # un tour de boucle : un rechargement serait déjà demandé
        self.assertEqual(asked, [])


class TestVideoVolume(UiCase):
    """Le volume de la vidéo : un bouton muet et un curseur sur ordinateur et tablette, gardés dans `videoVolume` (pas dans `volume`, celle de la musique), rétablis à chaque ouverture."""

    @classmethod
    def add_media(cls, root):
        film = root / "srv" / "Films" / "Deux Voix (2024)" / "Deux Voix (2024).mkv"
        film.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([fixtures.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24:duration=60",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=60", "-f", "lavfi", "-i", "sine=frequency=880:duration=60",
                        "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "12", "-c:a", "aac", "-ac", "2",
                        "-metadata:s:a:0", "language=fre", "-metadata:s:a:1", "language=eng", str(film)], check=True)

    VOLUME = "(() => { var v = document.querySelector('.player video'); return [Math.round(v.volume * 100) / 100, v.muted]; })()"

    def begin(self, title):
        entry = self.entries("films", title)[0]["id"]
        self.open("#/play/" + entry)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        return entry

    def volume(self):
        return self.page.evaluate(self.VOLUME)

    def pref(self, key):
        return self.page.evaluate(f"JSON.parse(localStorage.getItem('hub.{key}'))")

    def new_source(self):
        """Attend que la vidéo ait changé de source depuis `mark_source`, puis qu'elle joue."""
        self.page.wait_for_function("document.querySelector('.player video').src !== window.src0", timeout=15000)
        self.wait_playing()

    def mark_source(self):
        self.page.evaluate("window.src0 = document.querySelector('.player video').src")

    def pick(self, button, option):
        self.page.locator(".player .btn", has_text=button).click()
        self.page.wait_for_selector(".veil .opt")
        self.page.locator(".veil .opt", has_text=option).click()
        self.page.wait_for_selector(".veil", state="detached")

    def test_the_slider_sets_the_volume_which_survives_a_new_audio_track_and_a_new_quality(self):
        self.begin("Deux Voix")
        self.page.evaluate("window.loads = 0; document.querySelector('.player video').addEventListener('loadstart', function () { window.loads++; })")
        self.page.locator(".player .vol").fill("0.3")
        self.assertEqual(self.volume(), [0.3, False])
        self.assertEqual(self.page.evaluate("window.loads"), 0)                         # le film n'est pas relancé
        self.mark_source()
        self.page.locator(".player .btn", has_text="Audio").click()
        self.page.wait_for_selector(".veil .opt")
        self.page.locator(".veil .opt").nth(1).click()
        self.new_source()
        self.assertEqual(self.volume(), [0.3, False])
        self.mark_source()
        self.pick("Qualité", "720p")
        self.new_source()
        self.assertEqual(self.volume(), [0.3, False])
        self.assertEqual(self.page.locator(".player .vol").input_value(), "0.3")

    def test_with_converted_sound_the_volume_survives_a_jump(self):
        self.begin("Long")
        self.assertEqual(self.page.inner_text(".player .pill"), "Son converti")
        self.page.locator(".player .vol").fill("0.4")
        self.page.locator(".player .seekbar").click(position={"x": 960, "y": 5})         # le flux repart de là : une nouvelle source sur le même <video>
        self.page.wait_for_function("(() => { var m = /&start=([0-9.]+)/.exec(document.querySelector('.player video').src); return m && +m[1] > 30; })()", timeout=15000)
        self.wait_playing()
        self.assertEqual(self.volume(), [0.4, False])

    def test_the_setting_comes_back_with_the_next_video_and_leaves_the_music_alone(self):
        self.page.add_init_script("if (!localStorage.getItem('hub.volume')) localStorage.setItem('hub.volume', JSON.stringify({ v: 0.8, m: false }))")
        self.begin("Direct")
        self.page.locator(".player .vol").fill("0.25")
        self.page.locator(".player .btn[aria-label='Couper le son']").click()
        self.assertEqual(self.volume(), [0.25, True])
        self.until(lambda: self.pref("videoVolume") == {"v": 0.25, "m": True})                 # enregistrée à l'événement `volumechange`, qui suit de peu
        self.assertEqual(self.pref("volume"), {"v": 0.8, "m": False})
        entry = self.entries("films", "Deux Voix")[0]["id"]
        self.page.evaluate(f"location.hash = '#/play/{entry}'")
        self.shown("#/play/" + entry)
        self.page.wait_for_function("window.Hub.current().el.querySelector('video').readyState >= 1", timeout=15000)
        now = self.page.evaluate("(() => { var v = window.Hub.current().el.querySelector('video'); return [Math.round(v.volume * 100) / 100, v.muted]; })()")
        self.assertEqual(now, [0.25, True])                                                   # rétabli à l'ouverture
        self.assertEqual(self.page.evaluate("[document.getElementById('audio').volume, document.getElementById('audio').muted]"), [0.8, False])     # la musique garde le sien
        self.assertEqual(self.page.evaluate("window.Hub.current().el.querySelector('.vl .btn').getAttribute('aria-label')"), "Remettre le son")

    def test_m_mutes_and_brings_the_sound_back(self):
        self.begin("Direct")
        self.press("m")
        self.assertEqual(self.volume()[1], True)
        self.assertEqual(self.page.locator(".player .vl .btn").get_attribute("aria-label"), "Remettre le son")
        self.press("M")
        self.assertEqual(self.volume()[1], False)
        self.assertEqual(self.page.locator(".player .vl .btn").get_attribute("aria-label"), "Couper le son")

    def test_the_slider_is_reached_and_set_with_the_arrows_without_moving_in_the_film(self):
        """Aux flèches : de « Avancer de 10 s » au bouton muet, puis au curseur ; gauche et droite y règlent le volume sans déplacer la lecture ; haut en sort, comme sur la barre de musique."""
        self.begin("Direct")
        self.page.locator(".player .vol").fill("0.5")
        self.page.locator(".player .btn[aria-label='Avancer de 10 s']").focus()
        self.press("ArrowRight")
        self.assertEqual(self.focused(), "Couper le son")
        self.press("ArrowRight")
        self.assertEqual(self.focused(), "Volume")
        before = self.video_time()
        self.press("ArrowRight")
        self.assertEqual(self.volume(), [0.55, False])
        self.press("ArrowLeft", "ArrowLeft")
        self.assertEqual(self.volume(), [0.45, False])
        expect(self.page.locator(".player .osd")).to_be_hidden()                             # aucun saut annoncé
        self.assertLess(self.video_time(), before + 3)
        self.assertGreater(self.video_time(), before)
        self.press("ArrowUp")
        self.assertNotEqual(self.focused(), "Volume")                                      # haut et bas naviguent : le volume ne bouge pas
        self.assertEqual(self.volume(), [0.45, False])

    def test_nothing_on_a_phone_or_a_tv_and_both_on_a_tablet(self):
        for device, shown in (("phone", False), ("tv", False), ("tablet", True)):
            with self.subTest(device=device):
                context = self.browser.new_context(viewport={"width": 1280, "height": 800})
                self.addCleanup(context.close)
                context.add_init_script(f"localStorage.setItem('hub.device', JSON.stringify('{device}'))")
                self.page = context.new_page()
                self.page.on("pageerror", lambda e: self.errors.append(str(e)))
                watch_requests(self, self.page)
                self.begin("Direct")
                self.assertEqual(self.page.locator(".player .vl").count(), 1 if shown else 0)
                self.press("m")
                self.assertEqual(self.volume()[1], shown)                                  # sans commande à l'écran, `m` ne coupe pas un son qu'on ne saurait plus remettre

    def test_a_volume_the_browser_does_not_let_set_hides_the_slider_and_keeps_the_mute_button(self):
        self.page.add_init_script("""(() => {          // iPhone, iPad : `volume` ne change pas, il reste à 1
            Object.defineProperty(HTMLMediaElement.prototype, 'volume', { configurable: true, get: function () { return 1; }, set: function () {} });
        })()""")
        self.begin("Direct")
        expect(self.page.locator(".player .vol")).to_be_hidden()
        mute = self.page.locator(".player .vl .btn")
        expect(mute).to_be_visible()
        mute.click()
        self.assertEqual(self.volume(), [1, True])
        expect(mute).to_have_attribute("aria-label", "Remettre le son")


class TestNextFilmOfASaga(UiCase):
    """À la fin d'un film de saga, le lecteur propose le film suivant sans le lancer ; « Suivant » y va, sans dire que le film quitté est vu."""

    @classmethod
    def add_media(cls, root):
        for name in ("Saga Un (2001)", "Saga Deux (2002)"):
            fixtures.write_video(root / "srv" / "Films" / name / f"{name}.mkv", seconds=40, size="160x90", acodec="aac", channels=2)

    @classmethod
    def start(cls, root, password=""):
        super().start(root, password)
        cls.run_.hub.db.execute("UPDATE items SET grp='Duo' WHERE lib='films' AND title IN ('Saga Un', 'Saga Deux')")

    def setUp(self):
        super().setUp()
        self.run_.hub.db.execute("DELETE FROM progress")
        self.first, self.second = self.entries("films", "Saga Un")[0]["id"], self.entries("films", "Saga Deux")[0]["id"]
        self.sheet = "#/i/" + self.item("films", "Saga Un")["id"]
        self.panel = self.page.locator(".player .err:not([hidden])")

    def play(self, entry):
        self.open("#/play/" + entry)
        self.page.wait_for_selector(".player video")
        self.wait_playing()

    def seek(self, position):
        """Met le film en pause à `position` : les commandes restent affichées."""
        self.page.evaluate("""at => new Promise(done => {
            var v = document.querySelector('.player video');
            v.pause(); v.addEventListener('seeked', done, { once: true }); v.currentTime = at;
        })""", position)

    def finish(self, entry):
        self.play(entry)
        self.page.evaluate("(() => { var v = document.querySelector('.player video'); v.currentTime = v.duration - 0.4; })()")

    def offered(self):
        self.finish(self.first)
        expect(self.panel).to_contain_text("Film suivant de « Duo »", timeout=15000)

    def button(self, label):
        return self.panel.locator(".btn", has_text=label)

    def progress(self, title, lib="films"):
        return self.entries(lib, title)[0].get("progress")

    def wait_on(self, entry):
        self.page.wait_for_function("id => location.hash.indexOf(id) >= 0", arg=entry, timeout=15000)

    def test_the_end_of_a_saga_film_offers_the_next_one_and_launches_nothing(self):
        with self.page.expect_response(lambda r: r.url.endswith("/api/progress") and r.request.post_data_json["done"]):
            self.offered()
        expect(self.panel).to_contain_text("Saga Deux")
        expect(self.button("Regarder")).to_be_focused()
        expect(self.button("Retour à la fiche")).to_be_visible()
        self.assertIn(self.first, self.page.url)
        self.assertTrue(self.progress("Saga Un")["done"])
        self.assertIsNone(self.progress("Saga Deux"))

    def test_watch_opens_the_next_film_from_the_remote(self):
        self.offered()
        expect(self.button("Regarder")).to_be_focused()
        self.page.keyboard.press("Enter")
        self.wait_on(self.second)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        expect(self.panel).to_have_count(0)

    def test_the_arrows_stay_in_the_panel_even_after_the_mouse_moved(self):
        self.offered()
        self.page.mouse.move(300, 300)
        self.page.mouse.move(320, 320)
        expect(self.page.locator(".player .ctl")).to_be_hidden()
        self.page.keyboard.press("ArrowRight")
        expect(self.button("Retour à la fiche")).to_be_focused()
        self.page.keyboard.press("ArrowDown")
        expect(self.button("Retour à la fiche")).to_be_focused()
        self.page.keyboard.press("ArrowLeft")
        expect(self.button("Regarder")).to_be_focused()

    def test_back_to_the_page_opens_the_film_page(self):
        self.offered()
        self.button("Retour à la fiche").click()
        self.shown(self.sheet)
        self.assertNotIn("#/play/", self.page.url)

    def test_the_back_key_does_the_same_as_back_to_the_page(self):
        self.open("#/")
        self.page.evaluate("h => { location.hash = h; }", "#/play/" + self.first)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        self.page.evaluate("(() => { var v = document.querySelector('.player video'); v.currentTime = v.duration - 0.4; })()")
        expect(self.panel).to_contain_text("Film suivant de « Duo »", timeout=15000)
        self.page.keyboard.press("Escape")
        self.shown(self.sheet)

    def test_coming_from_the_film_page_the_panel_goes_back_to_it_without_a_second_copy(self):
        self.open(self.sheet)
        self.shown(self.sheet)
        self.page.evaluate("h => { location.hash = h; }", "#/play/" + self.first)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        self.page.evaluate("(() => { var v = document.querySelector('.player video'); v.currentTime = v.duration - 0.4; })()")
        expect(self.panel).to_contain_text("Film suivant de « Duo »", timeout=15000)
        self.button("Retour à la fiche").click()
        self.shown(self.sheet)
        self.assertEqual(self.page.evaluate("document.querySelectorAll('#views > .view').length"), 1)

    def back_to_the_panel(self):
        """Du panneau à la fiche, puis la touche Retour : on revient au lecteur, film fini, panneau toujours là."""
        self.button("Retour à la fiche").click()
        self.shown(self.sheet)
        self.page.keyboard.press("Escape")
        self.shown("#/play/" + self.first)
        expect(self.panel).to_contain_text("Film suivant de « Duo »")
        self.assertTrue(self.page.evaluate("document.querySelector('.player video').ended"))

    def test_a_player_opened_directly_does_not_leave_the_app_after_its_film_page(self):
        self.offered()
        self.back_to_the_panel()

    def test_a_player_reopened_from_its_film_page_does_not_restart_the_film(self):
        self.play(self.first)
        self.page.keyboard.press("Escape")
        self.shown(self.sheet)
        self.view(".actions .btn.primary").click()                                                  # « Lecture » sur la fiche
        self.shown("#/play/" + self.first)
        self.wait_playing()
        self.page.evaluate("(() => { var v = document.querySelector('.player video'); v.play(); v.currentTime = v.duration - 0.4; })()")
        expect(self.panel).to_contain_text("Film suivant de « Duo »", timeout=15000)
        self.back_to_the_panel()

    def test_the_next_film_of_a_saga_starts_at_normal_speed(self):
        self.play(self.first)
        self.page.locator(".player .btn.spd").click()
        self.page.locator(".veil .opt", has_text="1,5×").click()
        self.page.wait_for_selector(".veil", state="detached")
        self.page.evaluate("(() => { var v = document.querySelector('.player video'); v.currentTime = v.duration - 0.4; })()")
        expect(self.panel).to_contain_text("Film suivant de « Duo »", timeout=15000)
        self.button("Regarder").click()
        self.wait_on(self.second)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        self.assertEqual(self.page.evaluate("document.querySelector('.player video').playbackRate"), 1)
        self.assertEqual(self.page.inner_text(".player .btn.spd"), "Vitesse")

    def test_the_last_film_of_the_saga_goes_back_to_its_page_as_before(self):
        self.finish(self.second)
        self.shown("#/i/" + self.item("films", "Saga Deux")["id"])
        expect(self.panel).to_have_count(0)

    def test_next_in_the_middle_of_a_saga_film_opens_the_next_one_and_leaves_this_one_to_resume(self):
        self.play(self.first)
        self.seek(25)
        sent = []
        self.page.on("request", lambda r: sent.append(r.post_data_json) if r.url.endswith("/api/progress") else None)
        with self.page.expect_response(lambda r: r.url.endswith("/api/progress") and r.request.post_data_json["entry"] == self.first):
            self.page.locator(".player .btn", has_text="Suivant").click()
        self.wait_on(self.second)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        self.assertEqual([body["done"] for body in sent if body["entry"] == self.first and body["done"]], [])
        saved = self.progress("Saga Un")
        self.assertFalse(saved["done"])
        self.assertGreaterEqual(saved["position"], 20)
        self.assertIn(self.first, [card["id"] for card in self.api("/api/home")["continue"]])

    def test_the_next_track_key_at_the_start_of_a_saga_film_does_not_mark_it_seen(self):
        self.play(self.first)
        self.page.keyboard.press("MediaTrackNext")
        self.wait_on(self.second)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        self.assertIsNone(self.progress("Saga Un"))

    def test_next_on_an_episode_still_marks_it_seen(self):
        episodes = self.entries("series", "Vidéo Série")
        self.play(episodes[0]["id"])
        with self.page.expect_response(lambda r: r.url.endswith("/api/progress")):
            self.page.locator(".player .btn", has_text="Suivant").click()
        self.wait_on(episodes[1]["id"])
        self.assertTrue(self.progress("Vidéo Série", "series")["done"])


def chapter(start, end, title="", skip=None):
    return {"title": title, "start": float(start), "end": float(end), "skip": skip}


FILM_TIME = "(() => { var v = document.querySelector('.player video'), m = /&start=([0-9.]+)/.exec(v.src); return (m ? +m[1] : 0) + v.currentTime; })()"
INTRO = [chapter(0, 10, "Avant"), chapter(10, 40, "Intro", "intro"), chapter(40, 50, "Milieu"), chapter(50, 60, "Générique", "credits")]
# Note chaque apparition du bouton de saut, dès l'ouverture de la page : un bouton revenu un instant se voit ici, même entre deux regards du test.
WATCH_SKIP = """window.skipSeen = [];
new MutationObserver(function (list) { list.forEach(function (m) { var t = m.target; if (t.classList && t.classList.contains('skip') && !t.hidden) window.skipSeen.push(t.textContent); }); })
  .observe(document, { subtree: true, attributes: true, attributeFilter: ['hidden'] });"""


class TestChapters(UiCase):
    """Les chapitres du plan de lecture, ajoutés à la réponse du serveur sur de vraies vidéos : la liste, et le bouton qui propose de passer une introduction ou un générique."""

    @classmethod
    def add_media(cls, root):
        films = root / "srv" / "Films"
        one = root / "une-piste.mkv"
        fixtures.write_video(one, seconds=60, size="160x90", acodec="aac", channels=2, subtitle=SUBS)
        two = films / "Pistes (2020)" / "Pistes (2020).mkv"
        two.parent.mkdir(parents=True)
        subprocess.run([fixtures.FFMPEG, "-v", "error", "-y", "-i", str(one), "-map", "0:v", "-map", "0:a", "-map", "0:a", "-map", "0:s", "-c", "copy", "-metadata:s:a:0", "language=fre", "-metadata:s:a:1", "language=eng", str(two)], check=True)
        one.unlink()
        for name in ("Chap Un (2001)", "Chap Deux (2002)"):
            fixtures.write_video(films / name / f"{name}.mkv", seconds=12, size="160x90", acodec="aac", channels=2)

    @classmethod
    def start(cls, root, password=""):
        super().start(root, password)
        cls.run_.hub.db.execute("UPDATE items SET grp='Duo' WHERE lib='films' AND title IN ('Chap Un', 'Chap Deux')")

    def setUp(self):
        super().setUp()
        self.run_.hub.db.execute("DELETE FROM progress")
        self.page.add_init_script(WATCH_SKIP)
        self.skip = self.page.locator(".player .skip")
        self.button = self.page.locator(".player .btn", has_text="Chapitres")

    def serve(self, entry, chapters):
        """Le plan de lecture de `entry` porte ces chapitres (`None` : le champ manque, comme sur un serveur plus ancien)."""
        def answer(route):
            reply = route.fetch()
            plan = reply.json()
            plan.pop("chapters", None)
            if chapters is not None:
                plan["chapters"] = chapters
            route.fulfill(response=reply, json=plan)
        self.page.route(lambda url: url.endswith("/api/play/" + entry), answer)

    def keyframes(self, entry, before):
        """Le flux recopié repart `before(t)` secondes avant l'instant demandé `t`, comme sur une image clé lointaine."""
        def answer(route):
            at = float(urllib.parse.parse_qs(urllib.parse.urlparse(route.request.url).query)["t"][0])
            route.fulfill(json={"start": max(0, at - before(at))})
        self.page.route(lambda url: f"/api/play/{entry}/start" in url, answer)

    def play(self, title, chapters, lib="films", query=""):
        entry = self.entries(lib, title)[0]["id"]
        self.serve(entry, chapters)
        self.open("#/play/" + entry + query)
        self.page.wait_for_selector(".player video")
        return entry

    def playing(self, title, chapters, **kw):
        entry = self.play(title, chapters, **kw)
        self.wait_playing()
        return entry

    def seek(self, position):
        self.page.evaluate("at => new Promise(done => { var v = document.querySelector('.player video'); v.addEventListener('seeked', done, { once: true }); v.currentTime = at; })", position)

    def wait_time(self, condition, arg):
        self.page.wait_for_function(f"t => {FILM_TIME} {condition} t", arg=arg, timeout=20000)

    def controls(self):
        self.page.mouse.move(300, 300)
        self.page.mouse.move(320, 320)
        expect(self.page.locator(".player .ctl")).to_be_visible()

    def controls_gone(self):
        expect(self.page.locator(".player .ctl")).to_be_hidden(timeout=15000)

    def open_list(self):
        self.controls()
        self.button.click()
        self.page.wait_for_selector(".veil .opt")

    def pick(self, index):
        self.page.locator(".veil .opt").nth(index).click()
        self.page.wait_for_selector(".veil", state="detached")

    def seen(self):
        return self.page.evaluate("window.skipSeen")

    def menus(self):
        return self.page.evaluate("Array.prototype.map.call(document.querySelectorAll('.veil .menu'), function (m) { return m.getAttribute('aria-label'); })")

    # --- La liste ------------------------------------------------------------------
    def test_the_list_is_in_order_and_marks_the_current_chapter(self):
        self.playing("Direct", [chapter(0, 20, "Début"), chapter(20, 40), chapter(40, 60, "<b>Fin</b>")])
        self.seek(25)
        self.open_list()
        expect(self.page.locator(".veil .menu")).to_have_attribute("aria-label", "Chapitres")
        self.assertEqual(self.page.locator(".veil .opt .lbl").all_inner_texts(), ["Début", "Chapitre 2", "<b>Fin</b>"])         # un titre vient du fichier : du texte, jamais du HTML
        self.assertEqual(self.page.locator(".veil .opt .det").all_inner_texts(), ["0:00", "0:20", "0:40"])
        expect(self.page.locator(".veil .opt.on .lbl")).to_have_text("Chapitre 2")
        expect(self.page.locator(".veil .opt.on")).to_be_focused()

    def test_choosing_a_chapter_moves_the_film_without_reloading_it(self):
        self.playing("Direct", INTRO)
        self.page.evaluate("(() => { window.loads = 0; document.querySelector('.player video').addEventListener('loadstart', function () { window.loads++; }); })()")
        self.open_list()
        self.pick(2)
        self.wait_time(">=", 40)
        self.assertLess(self.video_time(), 50)
        self.assertEqual(self.page.evaluate("window.loads"), 0)

    def test_choosing_a_chapter_with_converted_sound_restarts_the_stream_there(self):
        self.playing("Long", [chapter(0, 45, "Début"), chapter(45, 90, "Suite")])
        self.assertEqual(self.page.inner_text(".player .pill"), "Son converti")
        self.open_list()
        self.pick(1)
        self.page.wait_for_function("/&start=(4[0-9]|5[0-9])/.test(document.querySelector('.player video').src)", timeout=15000)
        self.wait_playing()
        self.wait_time(">=", 45)

    def test_a_chapter_keeps_the_audio_track_the_subtitles_and_the_speed(self):
        self.playing("Pistes", [chapter(0, 31, "Début"), chapter(31, 60, "Suite")])
        self.controls()
        self.page.locator(".player .btn", has_text="Audio").click()
        self.page.wait_for_selector(".veil .opt")
        self.pick(1)
        self.page.wait_for_function("/[?&]a=1/.test(document.querySelector('.player video').src)", timeout=15000)
        self.wait_playing()
        self.controls()
        self.page.locator(".player .btn", has_text="Sous-titres").click()
        self.page.wait_for_selector(".veil .opt")
        self.pick(1)
        self.controls()
        self.page.locator(".player .btn.spd").click()
        self.page.wait_for_selector(".veil .opt")
        self.page.locator(".veil .opt", has_text="1,5×").click()
        self.page.wait_for_selector(".veil", state="detached")
        self.open_list()
        self.pick(1)
        self.page.wait_for_function("/&start=[1-9]/.test(document.querySelector('.player video').src)", timeout=15000)
        self.wait_playing()
        self.assertIn("a=1", self.page.evaluate("document.querySelector('.player video').src"))
        self.assertEqual(self.page.evaluate("document.querySelector('.player video').playbackRate"), 1.5)
        expect(self.page.locator(".player .cue")).to_contain_text("Second", timeout=15000)

    def test_the_chapter_list_and_the_track_menus_never_pile_up(self):
        self.playing("Pistes", [chapter(0, 31, "Début"), chapter(31, 60, "Suite")])
        self.open_list()
        click = "label => Array.prototype.filter.call(document.querySelectorAll('.player .btn'), function (b) { return b.textContent.indexOf(label) >= 0; })[0].click()"
        for label in ("Audio", "Chapitres", "Chapitres", "Sous-titres", "Chapitres"):
            self.page.evaluate(click, label)
            self.page.wait_for_function("label => { var m = document.querySelectorAll('.veil .menu'); return m.length === 1 && m[0].getAttribute('aria-label') === label; }", arg=label, timeout=5000)
        self.assertEqual(self.menus(), ["Chapitres"])
        self.page.keyboard.press("Escape")
        self.page.wait_for_selector(".veil", state="detached")
        self.assertIn("#/play/", self.page.url)

    # --- Le bouton -----------------------------------------------------------------
    def test_the_button_shows_only_during_a_named_chapter_with_the_right_label(self):
        self.playing("Direct", INTRO)
        expect(self.skip).to_be_hidden()
        self.seek(12)
        expect(self.skip).to_have_text("Passer l’introduction")
        expect(self.skip).to_be_visible()
        self.seek(45)
        expect(self.skip).to_be_hidden()
        self.seek(52)
        expect(self.skip).to_have_text("Passer le générique")
        expect(self.skip).to_be_visible()
        self.assertEqual(self.seen(), ["Passer l’introduction", "Passer le générique"])

    def test_the_film_never_jumps_by_itself_and_the_button_never_takes_the_focus(self):
        self.playing("Direct", [chapter(10, 20, "Intro", "intro")])
        self.controls_gone()
        self.seek(18.8)
        self.page.evaluate("(() => { window.seeks = 0; document.querySelector('.player video').addEventListener('seeking', function () { window.seeks++; }); })()")
        expect(self.skip).to_be_visible()
        expect(self.skip).not_to_be_focused()
        self.wait_time(">", 20.4)
        expect(self.skip).to_be_hidden()
        self.assertEqual(self.page.evaluate("window.seeks"), 0)

    def test_the_button_goes_to_the_end_of_the_chapter_and_stays_away(self):
        self.playing("Direct", INTRO)
        self.seek(12)
        self.skip.click()
        self.wait_time(">=", 40)
        expect(self.skip).to_be_hidden()
        self.assertEqual(self.seen(), ["Passer l’introduction"])

    def test_going_back_inside_a_skipped_chapter_does_not_offer_it_again_but_going_before_it_does(self):
        self.playing("Direct", INTRO)
        self.seek(12)
        self.skip.click()
        self.wait_time(">=", 40)
        width = self.page.viewport_size["width"]
        bar = self.page.locator(".player .seekbar")
        margin = bar.bounding_box()["x"]
        self.controls()
        bar.click(position={"x": (width - 2 * margin) * 15 / 60, "y": 5})
        self.wait_time("<", 39)
        self.wait_time(">", 15.5)
        self.assertEqual(self.seen(), ["Passer l’introduction"])
        self.controls()
        bar.click(position={"x": (width - 2 * margin) * 9.2 / 60, "y": 5})
        expect(self.skip).to_be_visible(timeout=15000)
        self.assertEqual(self.seen(), ["Passer l’introduction", "Passer l’introduction"])

    def test_choosing_a_skipped_chapter_in_the_list_offers_it_again(self):
        self.playing("Direct", [chapter(0, 20, "Intro", "intro"), chapter(20, 60, "Suite")])
        expect(self.skip).to_be_visible()
        self.skip.click()
        self.wait_time(">=", 20)
        self.open_list()
        self.pick(0)
        expect(self.skip).to_be_visible()

    def test_with_converted_sound_a_keyframe_inside_the_chapter_does_not_bring_the_button_back(self):
        entry = self.entries("films", "Long")[0]["id"]
        self.keyframes(entry, lambda at: 6 if at >= 30 else 0)
        self.playing("Long", [chapter(10, 30, "Intro", "intro"), chapter(30, 90, "Suite")], query="?t=12")
        expect(self.skip).to_be_visible()
        self.skip.click()
        self.page.wait_for_function("/&start=24/.test(document.querySelector('.player video').src)", timeout=15000)
        self.wait_time(">", 24.8)
        expect(self.skip).to_be_hidden()
        self.assertEqual(self.seen(), ["Passer l’introduction"])

    def test_with_converted_sound_a_keyframe_before_the_chapter_does_not_bring_the_button_back(self):
        entry = self.entries("films", "Long")[0]["id"]
        self.keyframes(entry, lambda at: 21 if at >= 20 else 0)
        self.playing("Long", [chapter(1, 3, "Avant"), chapter(3, 20, "Intro", "intro"), chapter(20, 90, "Suite")], query="?t=5")
        expect(self.skip).to_be_visible()
        self.skip.click()
        self.page.wait_for_function("(() => { var v = document.querySelector('.player video'); return /&start=0\\.000/.test(v.src) || v.src.indexOf('start=') < 0; })()", timeout=15000)
        self.wait_time(">", 3.8)
        self.assertEqual(self.seen(), ["Passer l’introduction"])

    def test_skipping_final_credits_ends_the_episode_normally(self):
        episodes = self.entries("series", "Vidéo Série")
        self.playing("Vidéo Série", [chapter(0, 3, "Début"), chapter(3, 8, "Générique", "credits")], lib="series")
        self.seek(4)
        self.skip.click()
        self.page.wait_for_function("id => location.hash.indexOf(id) >= 0", arg=episodes[1]["id"], timeout=15000)
        self.assertTrue(self.entries("series", "Vidéo Série")[0]["progress"]["done"])

    def test_the_button_leaves_when_the_next_film_of_a_saga_is_offered(self):
        self.playing("Chap Un", [chapter(0, 5, "Début"), chapter(5, 12, "Générique", "credits")])
        self.seek(6)
        self.skip.click()
        expect(self.page.locator(".player .err:not([hidden])")).to_contain_text("Film suivant de « Duo »", timeout=15000)
        expect(self.skip).to_be_hidden()

    def test_a_new_plan_keeps_the_button_and_a_resume_does_not_flash_the_first_chapter(self):
        self.playing("Direct", [chapter(0, 40, "Intro", "intro"), chapter(40, 60, "Suite")], query="?t=12")
        expect(self.skip).to_be_visible()
        self.page.evaluate("(() => { window.loads = 0; document.querySelector('.player video').addEventListener('loadstart', function () { window.loads++; }); })()")
        self.controls()
        self.page.locator(".player .btn", has_text="Qualité").click()
        self.page.wait_for_selector(".veil .opt")
        self.pick(2)
        self.page.wait_for_function("window.loads > 0")
        self.wait_time(">", 12)
        expect(self.skip).to_be_visible()
        self.assertEqual(self.seen(), ["Passer l’introduction"])

    def test_opening_further_in_the_film_does_not_flash_the_first_chapter(self):
        self.play("Direct", [chapter(0, 10, "Intro", "intro"), chapter(10, 60, "Suite")], query="?t=30")
        self.wait_time(">", 30.6)
        expect(self.skip).to_be_hidden()
        self.assertEqual(self.seen(), [])

    # --- Sans chapitre -------------------------------------------------------------
    def test_without_chapters_nothing_shows_and_the_film_plays(self):
        for chapters in ([], None):
            self.page.unroute_all()
            self.playing("Direct", chapters)
            self.controls()
            expect(self.button).to_be_hidden()
            expect(self.skip).to_be_hidden()
            self.assertEqual(self.seen(), [])

    # --- Télécommande --------------------------------------------------------------
    def test_up_or_down_reaches_the_button_and_the_side_arrows_keep_moving_the_film(self):
        self.playing("Direct", [chapter(5, 45, "Intro", "intro"), chapter(45, 60, "Suite")])
        self.seek(10)
        self.controls_gone()
        expect(self.skip).to_be_visible()
        self.page.keyboard.press("ArrowDown")
        expect(self.skip).to_be_focused()
        expect(self.page.locator(".player .ctl")).to_be_hidden()
        self.page.keyboard.press("ArrowRight")
        self.wait_time(">=", 20)
        expect(self.skip).to_be_focused()
        self.page.keyboard.press("ArrowLeft")
        self.wait_time("<", 18)
        expect(self.skip).to_be_focused()
        self.page.keyboard.press("Enter")
        self.wait_time(">=", 45)
        self.assertFalse(self.page.evaluate("document.querySelector('.player video').paused"))

    def test_without_the_button_up_and_down_still_open_the_controls_and_enter_still_pauses(self):
        self.playing("Direct", [chapter(30, 60, "Intro", "intro")])
        self.controls_gone()
        self.page.keyboard.press("ArrowUp")
        expect(self.page.locator(".player .seekbar")).to_be_focused()
        self.controls_gone()
        self.page.keyboard.press("Enter")
        self.page.wait_for_function("document.querySelector('.player video').paused")

    def test_enter_still_pauses_while_the_button_shows_without_the_focus(self):
        self.playing("Direct", [chapter(0, 60, "Intro", "intro")])
        self.controls_gone()
        expect(self.skip).to_be_visible()
        self.page.keyboard.press("Enter")
        self.page.wait_for_function("document.querySelector('.player video').paused")
        expect(self.skip).not_to_be_focused()

    def test_when_the_button_leaves_with_the_controls_shown_the_focus_goes_to_play(self):
        self.playing("Direct", INTRO)
        self.page.evaluate("document.querySelector('.player video').pause()")
        self.seek(12)
        expect(self.skip).to_be_visible()
        self.skip.focus()
        self.seek(45)
        expect(self.skip).to_be_hidden()
        expect(self.page.locator(".player .btns .btn").first).to_be_focused()

    def test_when_the_button_leaves_with_the_controls_hidden_the_focus_is_released(self):
        self.playing("Direct", [chapter(5, 45, "Intro", "intro"), chapter(45, 60, "Suite")])
        self.seek(10)
        self.controls_gone()
        self.page.keyboard.press("ArrowDown")
        expect(self.skip).to_be_focused()
        self.seek(46)
        expect(self.skip).to_be_hidden()
        self.page.wait_for_function("document.activeElement === document.body")
        self.page.keyboard.press("Enter")
        self.page.wait_for_function("document.querySelector('.player video').paused")

    # --- Petit écran ---------------------------------------------------------------
    def test_on_a_phone_the_button_stays_on_screen_above_the_controls(self):
        self.playing("Direct", [chapter(0, 60, "Intro", "intro")])
        expect(self.skip).to_be_visible()
        for size in ({"width": 390, "height": 844}, {"width": 844, "height": 390}):
            self.page.set_viewport_size(size)
            self.page.mouse.move(size["width"] / 2, size["height"] / 2 - 40)
            self.page.mouse.move(size["width"] / 2, size["height"] / 2)
            expect(self.page.locator(".player .ctl")).to_be_visible()
            skip, bottom = self.skip.bounding_box(), self.page.locator(".player .bottom").bounding_box()
            self.assertGreaterEqual(skip["x"], 0, size)
            self.assertLessEqual(skip["x"] + skip["width"], size["width"], size)
            self.assertLessEqual(skip["y"] + skip["height"], bottom["y"], size)
            self.assertGreaterEqual(skip["height"], 40, size)
            self.assertEqual(self.button.get_attribute("aria-label"), "Chapitres")

    def test_a_long_title_without_spaces_stays_inside_the_list(self):
        self.playing("Direct", [chapter(0, 30, "x" * 120), chapter(30, 60, "Suite")])
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.open_list()
        out = self.page.evaluate("""() => { var l = document.querySelector('.veil .menu-list'), m = document.querySelector('.veil .menu').getBoundingClientRect(), d = document.querySelector('.veil .opt .det').getBoundingClientRect();
            return { overflow: l.scrollWidth - l.clientWidth, inside: d.left >= m.left && d.right <= m.right }; }""")
        self.assertEqual(out, {"overflow": 0, "inside": True})

    def test_the_button_never_covers_a_long_subtitle(self):
        """La zone des sous-titres est remplie à la main : le film d'essai n'a pas de réplique aussi longue."""
        self.playing("Direct", [chapter(0, 60, "Intro", "intro")])
        expect(self.skip).to_be_visible()
        line = "Une longue réplique de sous-titre qui occupe presque toute la largeur de l'image pendant le générique"
        self.page.evaluate("t => { document.querySelector('.player .cue').style.transition = 'none'; document.querySelector('.player .skip').style.transition = 'none'; document.querySelector('.player .cue').textContent = t; }", line)
        apart = """() => { var r = document.createRange(); r.selectNodeContents(document.querySelector('.player .cue')); var a = r.getBoundingClientRect(), b = document.querySelector('.player .skip').getBoundingClientRect();
            return !(a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom); }"""
        self.controls_gone()
        self.page.wait_for_function(apart, timeout=5000)
        for size in ({"width": 1920, "height": 1080}, {"width": 390, "height": 844}, {"width": 844, "height": 390}):
            self.page.set_viewport_size(size)
            self.controls()
            self.page.wait_for_function(apart, timeout=5000)


class TestVideoResume(UiCase):
    """Reprendre un film dont le son est converti : l'image est recopiée, le flux ne peut partir que d'une image clé, et le lecteur compte sa position depuis celle-là (sinon l'horloge et les sous-titres glissent)."""

    @classmethod
    def add_media(cls, root):
        fixtures.write_video(root / "srv" / "Films" / "Reprise (2024)" / "Reprise (2024).mkv", seconds=60, size="160x90", acodec="ac3", channels=6)

    def test_the_stream_restarts_from_the_keyframe_the_server_names_and_the_clock_counts_from_there(self):
        entry = self.entries("films", "Reprise")[0]["id"]
        self.api("/api/progress", {"entry": entry, "position": 40.3, "duration": 60, "done": False})
        start = self.api(f"/api/play/{entry}/start?t=40.3")["start"]
        self.assertLess(start, 40.3)                                                   # l'image clé précède l'instant de la reprise : c'est ce que l'ancien lecteur ignorait
        self.assertGreater(start, 39.7)
        self.open("#/play/" + entry)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        self.assertEqual(self.page.inner_text(".player .pill"), "Son converti")
        self.assertIn(f"&start={start:.3f}", self.page.evaluate("document.querySelector('.player video').src"))
        shown = self.page.evaluate("document.querySelector('.player .times span').textContent")       # « 0:40 » : l'horloge part de l'image clé, pas de l'instant demandé
        self.assertEqual(shown, "0:40")


class TestSpoilers(UiCase):
    """« Masquer les épisodes non vus » (réglage de compte `hide_spoilers`) : selon le choix du compte, l'image (`image`), l'image et le résumé (`image_summary`) ou tout, titre compris (`all`), d'un épisode pas encore commencé sont floutés ; le numéro et la durée restent lisibles."""

    def setUp(self):
        super().setUp()
        self.dark = self.item("series", "Dark")
        self.first, self.second, self.third = self.entries("series", "Dark")             # S1E1 « Pilote », S1E2 « Suite », S2E1 « Retour »
        self.api(f"/api/item/{self.dark['id']}/seen", {"done": False})
        self.hide("show")
        self.addCleanup(self.hide, "show")

    def hide(self, level):
        """`level` : `show` (rien), `image`, `image_summary` ou `all`."""
        self.api("/api/me/settings", {"hide_spoilers": level})

    def row(self, entry, page=None):
        return (page or self.page).locator(f"#views > .view:visible .ep[data-key='{entry['id']}']")

    def sheet(self, page=None):
        page = page or self.page
        page.goto(self.base + "/#/i/" + self.dark["id"])
        page.locator("#views > .view:visible .ep").first.wait_for()

    def test_with_the_setting_off_nothing_is_blurred(self):
        self.sheet()
        expect(self.row(self.second).locator(".ti")).to_contain_text("Suite")
        expect(self.view(".spoiler")).to_have_count(0)

    def test_an_episode_not_started_is_blurred_one_in_progress_or_seen_is_not_and_its_number_and_length_stay_readable(self):
        self.api("/api/progress", {"entry": self.second["id"], "position": 600, "duration": 3000})
        self.api(f"/api/entry/{self.third['id']}/seen", {"done": True})
        self.hide("all")
        self.sheet()
        unseen = self.row(self.first)                                                    # le seul des trois qui a une image
        expect(unseen.locator(".ti .spoiler")).to_have_text("Pilote")                    # le vrai titre reste dans l'élément
        expect(unseen.locator(".ti .spoiler")).to_have_attribute("aria-hidden", "true")
        expect(unseen.locator(".ti")).to_contain_text("Épisode non vu")                  # ce que lit un lecteur d'écran
        expect(unseen.locator(".su.spoiler")).to_have_text("Début.")
        expect(unseen.locator("img.spoiler")).to_have_count(1)
        expect(unseen.locator(".ti b")).to_have_text("1.")
        expect(unseen.locator(".du")).to_have_text(re.compile(r"min"))
        self.assertEqual(unseen.locator(".ti b, .du").evaluate_all("els => els.filter(e => e.closest('.spoiler')).length"), 0)
        self.assertNotEqual(unseen.locator(".ti .spoiler").evaluate("e => getComputedStyle(e).filter"), "none")
        expect(self.row(self.second).locator(".ti")).to_contain_text("Suite")
        expect(self.row(self.second).locator(".spoiler")).to_have_count(0)               # en cours
        self.view(".chip", has_text="Saison 2").click()
        expect(self.row(self.third).locator(".ti")).to_contain_text("Retour")
        expect(self.row(self.third).locator(".spoiler")).to_have_count(0)                # vu

    def test_marking_an_episode_seen_removes_the_blur_without_reloading(self):
        self.hide("all")
        self.sheet()
        expect(self.row(self.first).locator(".spoiler")).to_have_count(3)               # titre, résumé, image
        self.page.evaluate("window.__same = 1")
        self.view(f".epmore[data-key='m{self.first['id']}']").click()
        self.page.locator(".menu .opt .lbl", has_text="Marquer comme vu").click()
        expect(self.row(self.first).locator(".seen")).to_have_count(1)
        expect(self.row(self.first).locator(".spoiler")).to_have_count(0)
        self.assertEqual(self.page.evaluate("window.__same"), 1)

    def test_turning_the_setting_off_clears_the_blur_when_coming_back_to_the_sheet(self):
        self.hide("all")
        self.sheet()
        expect(self.row(self.first).locator(".spoiler")).to_have_count(3)
        self.page.evaluate("window.__same = 1")
        self.page.evaluate("location.hash = '#/settings?tab=preferences'")                 # dans l'application : la fiche reste dans la pile
        line = self.view(".panel .line").filter(has=self.page.locator("b", has_text=re.compile("^Masquer les épisodes non vus$")))
        line.locator("button", has_text="Changer").click()
        self.page.locator(".menu .opt .lbl", has_text=re.compile("^Désactivé$")).click()
        expect(line).to_contain_text("Désactivé")
        self.page.go_back()                                                                # Retour
        expect(self.row(self.first).locator(".ti")).to_contain_text("Pilote")
        expect(self.view(".spoiler")).to_have_count(0)
        self.assertEqual(self.page.evaluate("window.__same"), 1)                           # sans recharger

    def test_the_menu_and_the_report_of_a_blurred_episode_name_it_by_its_number_only(self):
        self.hide("all")
        self.sheet()
        self.view(f".epmore[data-key='m{self.first['id']}']").click()
        menu = self.page.locator(".menu")
        expect(menu).to_contain_text("S1 · E1")
        expect(menu).not_to_contain_text("Pilote")
        menu.locator(".opt .lbl", has_text="Signaler un problème").click()
        form = self.page.locator(".menu", has_text="Envoyer le signalement")
        expect(form).to_contain_text("S1 · E1")
        expect(form).not_to_contain_text("Pilote")
        self.page.keyboard.press("Escape")
        self.hide("show")
        self.page.reload()                                                                 # réglage coupé : le titre revient
        self.view(f".epmore[data-key='m{self.first['id']}']").click()
        expect(self.page.locator(".menu")).to_contain_text("Pilote")

    def test_resume_offers_the_next_episode_with_the_picture_of_the_show_and_without_its_title(self):
        self.api("/api/progress", {"entry": self.first["id"], "position": 2950, "duration": 3000})
        card = self.view(f".card[data-key='c{self.second['id']}']")
        self.open("#/")
        expect(card).to_contain_text("S1 · E2 · Suite")                                  # réglage coupé : le titre de l'épisode
        self.hide("all")
        asked = []
        self.page.on("request", lambda r: asked.append(r.url))
        self.page.reload()                                                               # les réglages se lisent au chargement de la page
        expect(card.locator("img")).to_have_attribute("src", re.compile("/img/item/" + self.dark["id"]))
        expect(card.locator("img")).to_have_class(re.compile(r"(^|\s)in(\s|$)"))               # l'image est arrivée : celle de l'épisode n'a jamais été demandée
        self.assertEqual([u for u in asked if "/img/entry/" + self.second["id"] in u], [])
        expect(card).to_contain_text("S1 · E2")
        expect(card).not_to_contain_text("Suite")
        expect(card.locator(".spoiler")).to_have_count(0)                                # pas de flou sur l'accueil

    def test_the_setting_follows_the_account_to_another_browser(self):
        self.open("#/settings?tab=preferences")
        line = self.view(".panel .line").filter(has=self.page.locator("b", has_text=re.compile("^Masquer les épisodes non vus$")))
        expect(line).to_contain_text("Sur les fiches des séries et dans « Reprendre » : Désactivé")      # la note dit tout ce que le réglage change
        line.locator("button", has_text="Changer").click()
        self.page.locator(".menu .opt .lbl", has_text=re.compile("^Tout$")).click()
        expect(line).to_contain_text("Tout")
        other = self.browser.new_context(viewport={"width": 1280, "height": 900})
        self.addCleanup(other.close)
        page = other.new_page()
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.sheet(page)
        expect(self.row(self.first, page).locator(".ti .spoiler")).to_have_text("Pilote")

    def test_image_only_blurs_the_picture_and_leaves_the_title_and_summary_readable(self):
        self.hide("image")
        self.sheet()
        unseen = self.row(self.first)
        expect(unseen.locator("img.spoiler")).to_have_count(1)
        expect(unseen.locator(".spoiler")).to_have_count(1)                              # l'image seule
        expect(unseen.locator(".ti")).to_contain_text("Pilote")
        expect(unseen.locator(".ti")).not_to_contain_text("Épisode non vu")
        expect(unseen.locator(".su")).to_have_text("Début.")
        self.view(f".epmore[data-key='m{self.first['id']}']").click()
        expect(self.page.locator(".menu")).to_contain_text("Pilote")                    # le titre n'est pas caché : le menu le dit

    def test_image_and_summary_blur_both_and_leave_the_title_readable(self):
        self.hide("image_summary")
        self.sheet()
        unseen = self.row(self.first)
        expect(unseen.locator("img.spoiler")).to_have_count(1)
        expect(unseen.locator(".su.spoiler")).to_have_text("Début.")
        expect(unseen.locator(".su")).to_have_attribute("aria-hidden", "true")
        expect(unseen.locator(".ti .spoiler")).to_have_count(0)
        expect(unseen.locator(".ti")).to_contain_text("Pilote")
        expect(unseen.locator(".ti")).not_to_contain_text("Épisode non vu")
        self.view(f".epmore[data-key='m{self.first['id']}']").click()
        expect(self.page.locator(".menu")).to_contain_text("Pilote")

    def test_resume_takes_the_picture_of_the_show_but_keeps_the_title_when_only_the_image_is_hidden(self):
        self.api("/api/progress", {"entry": self.first["id"], "position": 2950, "duration": 3000})
        card = self.view(f".card[data-key='c{self.second['id']}']")
        for level in ("image", "image_summary"):
            self.hide(level)
            asked = []
            self.page.on("request", lambda r: asked.append(r.url))
            self.open("#/")
            self.page.reload()                                                           # les réglages se lisent au chargement de la page
            expect(card.locator("img")).to_have_attribute("src", re.compile("/img/item/" + self.dark["id"]))
            expect(card.locator("img")).to_have_class(re.compile(r"(^|\s)in(\s|$)"))
            self.assertEqual([u for u in asked if "/img/entry/" + self.second["id"] in u], [], level)
            expect(card).to_contain_text("S1 · E2 · Suite")                              # le titre n'est pas caché

    def test_on_a_tv_the_focus_stays_visible_on_a_blurred_row(self):
        self.hide("all")
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.sheet()
        self.assertEqual(self.page.evaluate("document.documentElement.getAttribute('data-device')"), "tv")
        row = self.row(self.first)
        expect(row.locator(".spoiler")).to_have_count(3)
        row.focus()
        expect(row).to_be_focused()
        style = row.evaluate("e => { var s = getComputedStyle(e); return [s.outlineStyle, parseFloat(s.outlineWidth), s.filter]; }")
        self.assertEqual((style[0], style[1] > 0, style[2]), ("solid", True, "none"))


def ycc(y, cr, cb):
    """Le rouge, vert, bleu d'une entrée de palette PGS (norme BT.709, image HD), comme le décodeur les calcule."""
    l = 1.164 * (y - 16)
    return [l + 1.793 * (cr - 128), l - 0.213 * (cb - 128) - 0.533 * (cr - 128), l + 2.112 * (cb - 128)]


SUP_ROWS = [[(1, 1), (2, 70), (0, 9)], [(3, 64), (0, 16)]]                      # 80 × 2 : un rouge, 70 verts, 9 vides ; 64 bleus à moitié transparents, 16 vides
SUP_PALETTE = {1: fixtures.RED, 2: fixtures.GREEN, 3: fixtures.HALF_BLUE}


class TestPgsDecoder(UiCase):
    """pgs.js : un .sup fabriqué octet par octet, décodé et dessiné par la page."""
    DRAW = """([b64, at]) => {
      var bytes = Uint8Array.from(atob(b64), function (c) { return c.charCodeAt(0); });
      var track = Hub.pgs.parse(bytes.buffer), canvas = document.createElement('canvas');
      Hub.pgs.draw(canvas, track, Hub.pgs.at(track, at));
      var ctx = canvas.getContext('2d');
      return { size: [track.width, track.height], sets: track.sets.length,
               shown: [[100, 900], [101, 900], [170, 900], [171, 900], [100, 901], [163, 901], [164, 901], [102, 900], [109, 900], [110, 900]].map(function (p) { return Array.from(ctx.getImageData(p[0], p[1], 1, 1).data); }) };
    }"""

    def draw(self, sup, at=3):
        import base64
        self.open()
        return self.page.evaluate(self.DRAW, [base64.b64encode(sup).decode(), at])

    def assertPixel(self, got, rgb, alpha):
        self.assertEqual(got[3], alpha, got)
        for channel, expected in zip(got[:3], rgb):
            self.assertAlmostEqual(channel, max(0, min(255, expected)), delta=3, msg=got)

    def test_runs_palette_and_transparency_are_decoded(self):
        sup = fixtures.pgs_show(2, SUP_ROWS, SUP_PALETTE) + fixtures.pgs_clear(15)
        out = self.draw(sup)
        self.assertEqual((out["size"], out["sets"]), ([1920, 1080], 2))
        red, green, blue = ycc(*fixtures.RED[:3]), ycc(*fixtures.GREEN[:3]), ycc(*fixtures.HALF_BLUE[:3])
        shown = out["shown"]
        self.assertPixel(shown[0], red, 255)           # l'octet seul
        self.assertPixel(shown[1], green, 255)         # le début de la répétition de 70
        self.assertPixel(shown[2], green, 255)         # sa fin
        self.assertEqual(shown[3], [0, 0, 0, 0])       # les 9 pixels vides qui suivent
        self.assertPixel(shown[4], blue, 128)          # la deuxième ligne : une répétition de 64, la transparence de la palette est gardée
        self.assertPixel(shown[5], blue, 128)
        self.assertEqual(shown[6], [0, 0, 0, 0])

    def test_an_image_sent_in_two_pieces_is_the_same_image(self):
        whole = self.draw(fixtures.pgs_show(2, SUP_ROWS, SUP_PALETTE))["shown"]
        pieces = self.draw(fixtures.pgs_show(2, SUP_ROWS, SUP_PALETTE, fragments=2))["shown"]
        self.assertEqual(pieces, whole)
        self.assertEqual(whole[0][3], 255)

    def test_a_cropped_object_shows_only_its_part_at_its_position(self):
        out = self.draw(fixtures.pgs_show(2, SUP_ROWS, SUP_PALETTE, crop=(2, 0, 10, 1)))["shown"]
        green = ycc(*fixtures.GREEN[:3])
        self.assertPixel(out[0], green, 255)                          # le pixel n° 2 de l'image, posé à l'endroit de l'objet
        self.assertPixel(out[8], green, 255)                          # (109, 900) : le dernier des 10 pixels gardés
        self.assertEqual(out[9], [0, 0, 0, 0])                        # (110, 900) : déjà hors de la découpe
        self.assertEqual(out[4], [0, 0, 0, 0])                        # la deuxième ligne est découpée

    def test_what_is_on_screen_depends_on_the_time(self):
        import base64
        self.open()
        sup = base64.b64encode(fixtures.pgs_show(2, SUP_ROWS, SUP_PALETTE) + fixtures.pgs_clear(15) + fixtures.pgs_show(20, SUP_ROWS, SUP_PALETTE)).decode()
        shown = self.page.evaluate("""(b64) => {
          var bytes = Uint8Array.from(atob(b64), function (c) { return c.charCodeAt(0); }), track = Hub.pgs.parse(bytes.buffer);
          return [0, 1.99, 2, 14.9, 15, 19, 20, 24.9, 25.1].map(function (t) { var s = Hub.pgs.at(track, t); return s ? s.s : null; });
        }""", sup)
        self.assertEqual(shown, [None, None, 2, 2, None, None, 20, 20, None])       # sans suite, un ensemble ne dure que 5 s

    def test_garbage_is_not_a_subtitle_track(self):
        self.open()
        out = self.page.evaluate("""() => [new ArrayBuffer(0), new Uint8Array([80, 71, 1, 2, 3]).buffer, new Uint8Array(200).buffer].map(function (b) { return Hub.pgs.parse(b).sets.length; })""")
        self.assertEqual(out, [0, 0, 0])


class TestLanguages(UiCase):
    """Les langues du compte : le serveur choisit le sous-titre (`subs[].selected`), le lecteur l'applique à l'ouverture et garde ensuite le choix de l'utilisateur ;
    l'ancien choix retenu par le navigateur (`subLang`) passe une fois dans le compte ; Paramètres › Préférences › Langues règle tout cela."""

    @classmethod
    def add_media(cls, root):
        film = fixtures.write_video(root / "srv" / "Films" / "Langues (2024)" / "Langues (2024).mkv", seconds=30, size="160x90", acodec="aac", channels=2)
        film.with_name("Langues (2024).fr.srt").write_text("1\n00:00:00,000 --> 00:00:29,000\nBonjour\n", encoding="utf-8")

    def setUp(self):
        super().setUp()
        self.addCleanup(self.api, "/api/me/settings", {"audio_langs": [], "sub_langs": [], "sub_mode": "forced"})

    def settings(self):
        return self.api("/api/me/settings")["settings"]

    def play(self):
        self.open("#/play/" + self.entries("films", "Langues")[0]["id"])
        self.page.wait_for_selector(".player video")
        self.wait_playing()

    def cue(self):
        return self.page.evaluate("(() => { var c = document.querySelector('.player .cue'); return c ? c.textContent : ''; })()")

    def wait_cue(self, text):
        self.page.wait_for_function("t => (document.querySelector('.player .cue') || {}).textContent === t", arg=text, timeout=15000)

    def test_the_subtitles_the_server_chose_are_shown_from_the_start(self):
        self.api("/api/me/settings", {"sub_langs": ["fr"], "sub_mode": "always"})
        self.play()
        self.wait_cue("Bonjour")

    def test_without_a_choice_full_subtitles_are_not_shown(self):
        self.play()
        self.page.wait_for_timeout(1500)
        self.assertEqual(self.cue(), "")                                                    # « forcés » par défaut : un fichier .fr.srt complet ne s'affiche pas

    def test_a_choice_made_in_the_player_stays_when_the_plan_is_asked_again(self):
        self.api("/api/me/settings", {"sub_langs": ["fr"], "sub_mode": "always"})
        self.play()
        self.wait_cue("Bonjour")
        self.page.locator(".player .btn", has_text="Sous-titres").click()
        self.page.wait_for_selector(".veil .opt")
        self.page.locator(".veil .opt").nth(0).click()                                      # « Désactivés »
        self.wait_cue("")
        self.page.locator(".player .btn", has_text="Qualité").click()                       # un autre plan : le serveur y marque encore le français
        self.page.wait_for_selector(".veil .opt")
        self.page.locator(".veil .opt", has_text="480p").click()
        self.wait_playing()
        self.page.wait_for_timeout(1500)
        self.assertEqual(self.cue(), "")
        self.assertEqual(self.settings()["sub_mode"], "always")                             # le menu du lecteur ne change pas les préférences du compte

    def reload_with(self, value):
        self.open()
        self.page.evaluate("v => localStorage.setItem('hub.subLang', JSON.stringify(v))", value)
        self.open()
        self.page.wait_for_function("localStorage.getItem('hub.subLang') === null", timeout=10000)

    def test_the_old_choice_off_of_the_browser_becomes_never(self):
        self.reload_with("off")
        self.assertEqual(self.settings()["sub_mode"], "never")

    def test_the_old_language_of_the_browser_becomes_the_full_subtitles_of_the_account(self):
        self.reload_with("fre")
        settings = self.settings()
        self.assertEqual((settings["sub_langs"], settings["sub_mode"]), (["fr"], "always"))

    def test_the_old_choice_is_dropped_when_it_means_nothing_or_the_account_already_chose(self):
        for value in ("any", "xyz"):
            self.reload_with(value)
            settings = self.settings()
            self.assertEqual((settings["sub_langs"], settings["sub_mode"]), ([], "forced"), value)
        self.api("/api/me/settings", {"sub_langs": ["en"]})
        self.reload_with("off")
        settings = self.settings()
        self.assertEqual((settings["sub_langs"], settings["sub_mode"]), (["en"], "forced"))

    def panel(self):
        self.open("#/settings?tab=preferences")
        panel = self.view(".panel", has_text="Langues")
        panel.wait_for()
        return panel

    def wait_key(self, key, present=True):
        self.page.wait_for_function("k => !!document.querySelector(\"[data-key='\" + k + \"']\") === " + ("true" if present else "false"), arg=key, timeout=5000)

    def add(self, which, name, code):
        self.view(f"[data-key='add-{which}']").click()
        self.page.locator(".veil .opt", has_text=name).click()
        self.wait_key(f"rm-{which}-{code}")

    def test_the_languages_are_chosen_in_order_in_the_settings(self):
        panel = self.panel()
        self.assertIn("Piste par défaut du fichier", panel.inner_text())
        self.add("audio_langs", "日本語", "ja")
        self.add("audio_langs", "Français", "fr")
        self.assertEqual(self.settings()["audio_langs"], ["ja", "fr"])
        self.assertEqual(self.view("[data-key='up-audio_langs-ja']").count(), 0)              # la première ne monte plus
        self.view("[data-key='up-audio_langs-fr']").click()                                   # « Monter »
        self.wait_key("up-audio_langs-ja")
        self.assertEqual(self.settings()["audio_langs"], ["fr", "ja"])
        self.view("[data-key='rm-audio_langs-ja']").click()                                   # « Retirer »
        self.wait_key("rm-audio_langs-ja", present=False)
        self.assertEqual(self.settings()["audio_langs"], ["fr"])
        self.add("sub_langs", "English", "en")
        self.view("[data-key='sub_mode']").click()
        self.page.locator(".veil .opt", has_text="Si le son est étranger").click()
        self.page.wait_for_function("document.querySelector(\"[data-key='sub_mode']\").parentNode.textContent.indexOf('Si le son est étranger') >= 0", timeout=5000)
        settings = self.settings()
        self.assertEqual((settings["sub_langs"], settings["sub_mode"]), (["en"], "foreign"))

    def test_the_language_lines_are_reached_and_used_with_the_keys(self):
        self.api("/api/me/settings", {"sub_langs": ["fr", "en"]})
        self.panel()
        self.wait_key("up-sub_langs-en")
        self.view("[data-key='up-sub_langs-en']").focus()
        self.press("Enter", wait=200)
        self.wait_key("up-sub_langs-fr")
        self.assertEqual(self.settings()["sub_langs"], ["en", "fr"])
        self.assertEqual(self.page.evaluate("document.activeElement.getAttribute('data-key')"), "rm-sub_langs-en")    # le focus suit la langue déplacée (passée première : plus de « Monter »)


class TestPgsInThePlayer(UiCase):
    @classmethod
    def add_media(cls, root):
        sup = fixtures.pgs_show(2, SUP_ROWS, SUP_PALETTE, x=100, y=900) + fixtures.pgs_clear(15)
        fixtures.write_video(root / "srv" / "Films" / "Image (2024)" / "Image (2024).mkv", seconds=20, size="160x90", acodec="aac", channels=2, sup=sup)

    def pixel(self, x, y):
        return self.page.evaluate("(p) => Array.from(document.querySelector('.player .pgs').getContext('2d').getImageData(p[0], p[1], 1, 1).data)", [x, y])

    def test_the_picture_subtitles_of_a_blu_ray_are_drawn_over_the_film(self):
        entry = self.entries("films", "Image")[0]["id"]
        track = self.api("/api/play/" + entry, {})["subs"][0]
        self.assertEqual((track["text"], track["image"], track["url"]), (False, "pgs", f"/api/subs/{entry}/e0.sup"))
        self.open("#/play/" + entry)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        self.assertTrue(self.page.locator(".player .pgs").is_hidden())              # jamais choisie d'office : l'extraire peut durer
        self.page.locator(".player .btn", has_text="Sous-titres").click()
        self.page.wait_for_selector(".veil .opt")
        self.assertIn("image · mkv", self.page.locator(".veil .opt").nth(1).inner_text())
        self.assertTrue(self.page.locator(".veil .opt").nth(1).is_enabled())
        self.page.locator(".veil .opt").nth(1).click()
        self.page.wait_for_function("(() => { var c = document.querySelector('.player .pgs'); return !c.hidden && c.getContext('2d').getImageData(150, 900, 1, 1).data[3] > 0 })()", timeout=20000)
        red, green = self.pixel(100, 900), self.pixel(150, 900)
        self.assertGreater(red[0], 230)
        self.assertLess(red[1], 60)
        self.assertGreater(green[1], 150)                                           # le vert de la répétition, au bon endroit de l'écran du Blu-ray
        self.assertEqual(self.pixel(100, 950)[3], 0)
        self.assertIsNone(self.page.evaluate("localStorage.getItem('hub.subLang')"))        # rien n'est retenu dans le navigateur
        self.page.locator(".player .btn", has_text="Sous-titres").click()
        self.page.wait_for_selector(".veil .opt")
        self.page.locator(".veil .opt").nth(0).click()                              # « Désactivés »
        self.page.wait_for_function("document.querySelector('.player .pgs').hidden")


class TestReader(UiCase):
    def test_cbz_pages_keys_and_progress(self):
        """Naruto est rangé dans « Manga » : il s'ouvre de droite à gauche, la flèche gauche avance."""
        entry = self.entries("livres", "Naruto")[0]["id"]
        self.open("#/read/" + entry)
        self.page.wait_for_function("document.querySelector('.reader .page') && document.querySelector('.reader .page').complete && document.querySelector('.reader .page').naturalWidth > 0")
        self.assertEqual(self.page.evaluate("document.querySelector('.reader .pg').textContent"), "Page 1 / 3")
        with self.saves(1):
            self.press("ArrowLeft", wait=300)
            self.assertEqual(self.page.evaluate("document.querySelector('.reader .pg').textContent"), "Page 2 / 3")
            self.press("ArrowRight", wait=300)
            self.press("ArrowRight", wait=300)
            self.assertEqual(self.page.evaluate("document.querySelector('.reader .pg').textContent"), "Page 1 / 3")
            self.press("ArrowLeft", wait=300)
        self.assertEqual(self.api("/api/book/" + entry)["position"], 1)
        self.open("#/read/" + entry)
        self.page.wait_for_function("document.querySelector('.reader .pg').textContent === 'Page 2 / 3'")      # reprend où l'on s'était arrêté
        with self.saves(2):
            self.press("ArrowLeft", wait=300)
        self.assertTrue(self.api("/api/item/" + self.item("livres", "Naruto")["id"])["entries"][0]["progress"]["done"])   # dernière page : tome lu

    def test_epub_scrolls_and_changes_chapter(self):
        entry = self.entries("livres", "Dumas")[0]["id"]
        self.open("#/read/" + entry)
        self.page.wait_for_selector(".reader iframe")
        self.page.wait_for_function("document.querySelector('.reader iframe').contentDocument && document.querySelector('.reader iframe').contentDocument.body && document.querySelector('.reader iframe').contentDocument.body.textContent.length > 20")
        self.assertIn("Chapitre 1 / 2", self.page.evaluate("document.querySelector('.reader .pg').textContent"))
        self.press("ArrowRight", "ArrowRight", wait=500)
        self.assertIn("Chapitre 2", self.page.evaluate("document.querySelector('.reader .pg').textContent"))

    def test_unreadable_format_offers_download(self):
        (self.run_.root / "srv" / "Livres" / "Romans" / "Autre" / "Livre.mobi").parent.mkdir(parents=True, exist_ok=True)
        (self.run_.root / "srv" / "Livres" / "Romans" / "Autre" / "Livre.mobi").write_bytes(b"x" * 100)
        self.api("/api/scan", {"lib": "livres"})
        self.run_.wait_jobs()
        entry = self.entries("livres", "Autre")[0]["id"]
        self.open("#/read/" + entry)
        self.page.wait_for_selector(".reader .err:not([hidden])")
        self.assertIn("Télécharger", self.page.inner_text(".reader .err"))

    def test_the_download_offered_when_the_book_cannot_load_carries_a_title(self):
        """La fiche du livre ne vient pas : le titre de l'en-tête reste vide, mais le fichier proposé au téléchargement porte un nom (le toast « Le téléchargement de « … » s'est interrompu » ne doit pas citer un titre vide)."""
        entry = self.entries("livres", "Dumas")[0]["id"]
        self.page.route(lambda url: url.endswith("/api/book/" + entry), lambda route: route.fulfill(status=500, content_type="application/json", body='{"error": "boom"}'))
        self.open("#/")
        self.page.evaluate("() => { window.asked = []; Hub.actions.download = function (files) { window.asked.push(files); }; }")
        self.page.evaluate("id => { location.hash = '#/read/' + id; }", entry)
        self.page.wait_for_selector(".reader .err:not([hidden])")
        self.page.locator(".reader .err a", has_text="Télécharger le fichier").click()
        asked = self.page.evaluate("window.asked")
        self.assertEqual([f["id"] for f in asked[0]], [entry])
        self.assertNotEqual(asked[0][0]["title"].strip(), "")


def scroll_mode(page):
    """La liseuse de romans en mode défilement (le réglage de la barre « Affichage », posé avant chaque ouverture) : les classes qui l'emploient vérifient que ce mode marche comme avant les pages."""
    page.add_init_script("try { localStorage.setItem('hub.bookLayout', JSON.stringify('scroll')); } catch (e) { /* about:blank n'a pas de localStorage */ }")


class TestReaderGamebook(UiCase):
    """Un livre dont vous êtes le héros : les chapitres se renvoient l'un à l'autre, et Retour quitte le livre au lieu d'y reculer."""

    @classmethod
    def add_media(cls, root):
        links = {1: '<p><a href="c3.xhtml">Aller au trois</a></p><p><a href="http://example.org/dehors">Lien dehors</a></p><p><a href="notes.xhtml">Les notes</a></p>',
                 2: '<div style="height:3000px"></div><h2 id="fin">La fin</h2><div style="height:3000px"></div><p><a name="vieux">Le vieil ancrage</a></p><div style="height:2000px"></div>', 3: '<p><a href="c1.xhtml">Retour au un</a></p><p><a href="c2.xhtml#fin">Vers la fin</a></p><p><a href="c2.xhtml#vieux">Vers le vieil ancrage</a></p>'
                    '<p><a href="#bas">Aller en bas</a></p><div style="height:3000px"></div><p id="bas">En bas</p><p><a href="c3.xhtml">Au début</a></p>'}
        fixtures.write_epub(root / "srv" / "Livres" / "Romans" / "Heros" / "Livre-jeu.epub", "Livre-jeu", "Auteur", chapters=3,
                            body=lambda n: f"<h1>Chapitre {n}</h1>{links[n]}")
        fixtures.write_epub(root / "srv" / "Livres" / "Romans" / "Ancres" / "Ancres.epub", "Ancres", "Auteur", chapters=1,          # une ancre nommée (sans href) couvre tout l'écran : elle n'est pas un lien
                            body=lambda n: '<a id="nm" style="position:fixed;left:0;top:0;width:100vw;height:100vh"></a><h1>Chapitre 1</h1><div style="height:4000px"></div>')

    def setUp(self):
        super().setUp()
        scroll_mode(self.page)

    def book(self, title):
        """Le livre, remis au début : les tests se suivent sur le même serveur, et la liseuse reprend où l'on s'était arrêté."""
        entry = self.entries("livres", title)[0]["id"]
        self.api("/api/progress", {"entry": entry, "position": 0, "duration": 4})
        return entry

    def frame(self):
        return self.page.frame_locator(".reader iframe")

    def chapter(self):
        return self.page.evaluate("document.querySelector('.reader .pg').textContent")

    def follow(self, text, label):
        self.frame().locator("a", has_text=text).click()
        self.page.wait_for_function("l => document.querySelector('.reader .pg').textContent.indexOf(l) === 0", arg=label)
        self.page.wait_for_function("t => document.querySelector('.reader iframe').contentDocument.body.textContent.indexOf(t) >= 0", arg=label.split(" / ")[0])

    def test_internal_links_change_chapter_and_back_leaves_the_book(self):
        entry = self.book("Heros")
        self.open("#/i/" + self.item("livres", "Heros")["id"])
        self.page.evaluate("location.hash = '#/read/" + entry + "'")
        self.page.wait_for_function("document.querySelector('.reader iframe') && document.querySelector('.reader iframe').contentDocument && document.querySelector('.reader iframe').contentDocument.body && document.querySelector('.reader iframe').contentDocument.body.textContent.length > 20")
        self.assertIn("Chapitre 1 / 3", self.chapter())
        self.follow("Aller au trois", "Chapitre 3 / 3")
        self.follow("Retour au un", "Chapitre 1 / 3")
        self.follow("Aller au trois", "Chapitre 3 / 3")
        self.until(lambda: self.api("/api/book/" + entry)["position"] == 2, tries=150)          # la progression suit le chapitre atteint par le lien (enregistrée 1,5 s après : un navigateur ralenti y met bien plus)
        if self.page.evaluate("document.querySelector('.reader .rbar').hidden"):
            self.page.keyboard.press("Enter")                                       # la barre s'est masquée pendant l'attente
        self.page.locator(".reader .rbar button[aria-label=Retour]").click()
        self.shown("#/i/" + self.item("livres", "Heros")["id"])                     # un seul appui : on a quitté le livre

    def test_a_link_to_an_anchor_in_another_chapter_and_the_links_that_lead_nowhere(self):
        entry = self.book("Heros")
        self.open("#/read/" + entry)
        self.page.wait_for_function("document.querySelector('.reader iframe') && document.querySelector('.reader iframe').contentDocument && document.querySelector('.reader iframe').contentDocument.body && document.querySelector('.reader iframe').contentDocument.body.textContent.length > 20")
        for text in ("Lien dehors", "Les notes"):                                  # un site extérieur, un fichier du livre qui n'est pas un chapitre : on prévient, on ne bouge pas
            self.frame().locator("a", has_text=text).click()
            self.page.locator("#toast.on", has_text="Ce lien ne mène pas à un chapitre du livre.").wait_for()
            self.page.evaluate("document.getElementById('toast').classList.remove('on')")
            self.assertIn("/epub/c1.xhtml", self.page.evaluate("document.querySelector('.reader iframe').contentWindow.location.href"))
            self.assertIn("Chapitre 1 / 3", self.chapter())
        self.follow("Aller au trois", "Chapitre 3 / 3")
        self.follow("Vers la fin", "Chapitre 2 / 3")
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 1000")                # l'ancre est suivie : le chapitre est défilé jusqu'à « La fin »

    def test_a_named_anchor_without_href_does_not_swallow_the_click(self):
        entry = self.book("Ancres")
        self.open("#/read/" + entry)
        self.page.wait_for_function("document.querySelector('.reader iframe') && document.querySelector('.reader iframe').contentDocument && document.querySelector('.reader iframe').contentDocument.body && document.querySelector('.reader iframe').contentDocument.body.textContent.length > 5")
        self.frame().locator("#nm").click(position={"x": 1750, "y": 500})          # le bord droit de l'écran : tourner la page, comme partout ailleurs sur le texte
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 100")

    def test_an_anchor_survives_a_theme_change_made_while_the_chapter_loads(self):
        entry = self.book("Heros")
        self.open("#/read/" + entry)
        self.page.wait_for_function("document.querySelector('.reader iframe') && document.querySelector('.reader iframe').contentDocument && document.querySelector('.reader iframe').contentDocument.body && document.querySelector('.reader iframe').contentDocument.body.textContent.length > 20")
        self.follow("Aller au trois", "Chapitre 3 / 3")
        self.page.evaluate("""() => {          // d'un seul tour : le thème change avant que le chapitre 2 soit arrivé
          var doc = document.querySelector('.reader iframe').contentDocument;
          Array.from(doc.querySelectorAll('a')).find(function (a) { return a.textContent === 'Vers la fin'; }).click();
          Array.from(document.querySelectorAll('.reader .btns button')).find(function (b) { return b.textContent.indexOf('Thème') >= 0; }).click();
        }""")
        self.page.wait_for_function("l => document.querySelector('.reader .pg').textContent.indexOf(l) === 0", arg="Chapitre 2 / 3")
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 1000")          # l'ancre « La fin » est rejointe quand même

    def test_enter_follows_the_focused_link(self):
        entry = self.book("Heros")
        self.open("#/read/" + entry)
        self.page.wait_for_function("document.querySelector('.reader iframe') && document.querySelector('.reader iframe').contentDocument && document.querySelector('.reader iframe').contentDocument.body && document.querySelector('.reader iframe').contentDocument.body.textContent.length > 20")
        self.frame().locator("a", has_text="Aller au trois").focus()               # Tab amène le focus sur un lien, comme sur une page web
        self.press("Enter")
        self.page.wait_for_function("l => document.querySelector('.reader .pg').textContent.indexOf(l) === 0", arg="Chapitre 3 / 3")
        self.assertFalse(self.page.evaluate("document.activeElement === document.querySelector('.reader .seekbar')"))          # Entrée a suivi le lien : elle n'a pas pris le curseur de progression

    def test_a_link_to_the_chapter_already_shown_reloads_it_from_the_top(self):
        entry = self.book("Heros")
        self.open("#/read/" + entry)
        self.page.wait_for_function("document.querySelector('.reader iframe') && document.querySelector('.reader iframe').contentDocument && document.querySelector('.reader iframe').contentDocument.body && document.querySelector('.reader iframe').contentDocument.body.textContent.length > 20")
        self.follow("Aller au trois", "Chapitre 3 / 3")
        self.frame().locator("a", has_text="Aller en bas").click()
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 1000")
        self.frame().locator("a", has_text="Au début").click()                     # un lien vers le chapitre lu, sans ancre : on y revient au début
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY === 0")
        self.assertIn("Chapitre 3 / 3", self.chapter())

    def test_an_old_style_named_anchor_is_reached(self):
        entry = self.book("Heros")
        self.open("#/read/" + entry)
        self.page.wait_for_function("document.querySelector('.reader iframe') && document.querySelector('.reader iframe').contentDocument && document.querySelector('.reader iframe').contentDocument.body && document.querySelector('.reader iframe').contentDocument.body.textContent.length > 20")
        self.follow("Aller au trois", "Chapitre 3 / 3")
        self.follow("Vers le vieil ancrage", "Chapitre 2 / 3")                      # <a name="vieux"> (EPUB 2), pas un id
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 5000")

    def test_a_link_to_an_anchor_of_the_same_chapter_scrolls_without_leaving_it_or_stacking_history(self):
        entry = self.book("Heros")
        self.open("#/i/" + self.item("livres", "Heros")["id"])
        self.page.evaluate("location.hash = '#/read/" + entry + "'")
        self.page.wait_for_function("document.querySelector('.reader iframe') && document.querySelector('.reader iframe').contentDocument && document.querySelector('.reader iframe').contentDocument.body && document.querySelector('.reader iframe').contentDocument.body.textContent.length > 20")
        self.follow("Aller au trois", "Chapitre 3 / 3")
        self.frame().locator("a", has_text="Aller en bas").click()
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 1000")
        self.assertIn("Chapitre 3 / 3", self.chapter())                            # le chapitre n'a pas changé (en bas de page, le compteur ne passe pas au suivant)
        self.page.locator(".reader .rbar button[aria-label=Retour]").click()
        self.shown("#/i/" + self.item("livres", "Heros")["id"])                    # l'ancre n'a rien ajouté à l'historique


def toc_nav(items):
    """Un nav EPUB 3 ; `items` : [(lien, titre échappé, [enfants])]."""
    def rows(entries):
        return "".join(f'<li><a href="{href}">{title}</a>{"<ol>" + rows(kids) + "</ol>" if kids else ""}</li>' for href, title, kids in entries)
    return f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol>{rows(items)}</ol></nav></body></html>'


class TestReaderToc(UiCase):
    """Le sommaire d'un EPUB : un choix dans la barre de la liseuse, qui saute au chapitre ou à l'ancre et laisse les flèches tourner les pages."""
    NAV_ITEM = '<item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>'
    TALL = '<div style="height:3000px"></div>'

    @classmethod
    def add_media(cls, root):
        bodies = {1: f"<h1>Chapitre 1</h1>{cls.TALL}", 2: f'<h1>Chapitre 2</h1>{cls.TALL}<h2 id="a">Partie A</h2>{cls.TALL}<h2 id="b c">Partie B</h2>{cls.TALL}{cls.TALL}', 3: f"<h1>Chapitre 3</h1>{cls.TALL}"}
        plan = toc_nav([("c1.xhtml", "Un", []), ("c2.xhtml", "Deux", [("c2.xhtml#a", "Partie A", []), ("c2.xhtml#b%20c", "Partie B", [])]), ("c3.xhtml", "&lt;b&gt;Trois&lt;/b&gt;", [])])
        fixtures.write_epub(root / "srv" / "Livres" / "Romans" / "Plan" / "Plan.epub", "Plan", "Auteur", chapters=3, body=lambda n: bodies[n], manifest_extra=cls.NAV_ITEM, files={"nav.xhtml": plan})
        nested = [("c2.xhtml", "Niveau 5 " + "tresloingsansespace" * 8, [])]
        for level in (4, 3, 2, 1):
            nested = [("c2.xhtml", f"Niveau {level}", nested)]
        many = nested + [("c2.xhtml", f"Entrée {n}", []) for n in range(60)] + [("c2.xhtml", "Long" + "titresansespace" * 10, [])]
        end = toc_nav([("c1.xhtml", "Début", []), ("c1.xhtml#fin", "Dernière section", []), ("c2.xhtml", "Suite", [])])
        fixtures.write_epub(root / "srv" / "Livres" / "Romans" / "Bout" / "Bout.epub", "Bout", "Auteur", chapters=2, manifest_extra=cls.NAV_ITEM, files={"nav.xhtml": end},
                            body=lambda n: f'<h1>Chapitre 1</h1>{cls.TALL}<h2 id="fin">Dernière section</h2><p>Quelques lignes.</p>' if n == 1 else "<h1>Chapitre 2</h1>")
        fixtures.write_epub(root / "srv" / "Livres" / "Romans" / "Profond" / "Profond.epub", "Profond", "Auteur", chapters=3, body=lambda n: f"<h1>Chapitre {n}</h1>", manifest_extra=cls.NAV_ITEM, files={"nav.xhtml": toc_nav(many)})

    def setUp(self):
        super().setUp()
        scroll_mode(self.page)

    def read(self, title="Plan", position=0):
        """Ouvre le livre à cette position et attend que le chapitre soit affiché et mis en forme."""
        entry = self.entries("livres", title)[0]["id"]
        self.api("/api/progress", {"entry": entry, "position": position, "duration": 4})
        self.reopen(entry)
        self.arrived(int(position) + 1)
        return entry

    def reopen(self, entry):
        """La liseuse dans une page neuve : changer seulement d'adresse garderait l'ancienne en réserve, avec son iframe."""
        self.page.goto("about:blank")
        self.open("#/read/" + entry)

    def arrived(self, number):
        self.page.wait_for_function("""n => { var f = document.querySelector('.reader iframe'), d = f && f.contentDocument;
          return !!d && !!d.getElementById('hub-style') && !!d.body && d.body.textContent.indexOf('Chapitre ' + n) === 0 && document.querySelector('.reader .pg').textContent.indexOf('Chapitre ' + n + ' /') === 0; }""", arg=number)

    def scroll_y(self):
        return self.page.evaluate("document.querySelector('.reader iframe').contentWindow.scrollY")

    def scroll_to(self, y):
        self.page.evaluate("y => document.querySelector('.reader iframe').contentWindow.scrollTo(0, y)", y)
        self.page.wait_for_function("y => Math.abs(document.querySelector('.reader iframe').contentWindow.scrollY - y) < 2", arg=y)

    def button(self):
        return self.page.locator(".reader .bottom .btn", has_text="Sommaire")

    def open_toc(self):
        if self.page.evaluate("document.querySelector('.reader .rbar').hidden"):
            self.page.keyboard.press("Enter")                                       # la barre s'était masquée
            expect(self.button()).to_be_visible()
        self.button().click()
        self.page.wait_for_selector(".veil .menu.choice .opt")

    def pick(self, title):
        self.page.locator(".veil .opt", has_text=title).click()
        self.page.wait_for_selector(".veil", state="detached")

    def labels(self):
        return self.page.evaluate("Array.prototype.map.call(document.querySelectorAll('.veil .opt .lbl'), function (l) { return l.textContent; })")

    def current(self):
        """Le titre de l'entrée marquée, une fois qu'elle a le focus."""
        self.page.wait_for_function("document.activeElement && document.activeElement.classList.contains('opt') && document.activeElement.classList.contains('on')")
        return self.page.evaluate("document.activeElement.querySelector('.lbl').textContent")

    def close(self):
        self.page.keyboard.press("Escape")
        self.page.wait_for_selector(".veil", state="detached")

    def saved(self, accept):
        """À employer avec `with` : attend l'enregistrement d'une position que `accept` admet (la liseuse l'envoie 1,5 s après le dernier mouvement)."""
        return self.page.expect_response(lambda r: r.url.endswith("/api/progress") and r.request.method == "POST" and accept(json.loads(r.request.post_data)["position"]))

    def mark_page(self):
        """Une marque dans le chapitre affiché : elle disparaît s'il est rechargé."""
        self.page.evaluate("document.querySelector('.reader iframe').contentWindow.hubSame = true")

    def assert_not_reloaded(self):
        self.assertTrue(self.page.evaluate("document.querySelector('.reader iframe').contentWindow.hubSame === true"))

    def test_the_button_is_there_only_for_an_epub_with_a_table_of_contents(self):
        self.read()
        expect(self.button()).to_be_visible()
        self.reopen(self.entries("livres", "Dumas")[0]["id"])
        expect(self.page.locator(".reader .bottom .btn", has_text="Chapitre suivant")).to_be_visible()
        expect(self.button()).to_have_count(0)
        self.reopen(self.entries("livres", "Naruto")[0]["id"])
        expect(self.page.locator(".reader .bottom .btn", has_text="Ajuster")).to_be_visible()
        expect(self.button()).to_have_count(0)

    def test_the_levels_are_shown_by_an_indent(self):
        self.read()
        self.open_toc()
        self.assertEqual(self.labels(), ["Un", "Deux", "Partie A", "Partie B", "<b>Trois</b>"])
        left = self.page.evaluate("Array.prototype.map.call(document.querySelectorAll('.veil .opt .lbl'), function (l) { return l.getBoundingClientRect().left; })")
        self.assertEqual((left[0], left[1], left[4]), (left[0], left[0], left[0]))
        self.assertGreater(left[2], left[0])
        self.assertEqual(left[2], left[3])

    def test_a_deep_entry_with_a_long_title_fits_a_narrow_phone(self):
        self.page.set_viewport_size({"width": 390, "height": 800})
        self.read("Profond")
        self.open_toc()
        sizes = self.page.evaluate("""() => { var list = document.querySelector('.veil .menu-list'), deep = list.querySelectorAll('.opt')[4], label = deep.querySelector('.lbl').getBoundingClientRect();
          return { scroll: list.scrollWidth, client: list.clientWidth, label: label.width, row: deep.getBoundingClientRect().width }; }""")
        self.assertLessEqual(sizes["scroll"], sizes["client"])
        self.assertGreater(sizes["label"], sizes["row"] * 0.6)                      # le retrait laisse la place au titre

    def test_a_title_with_html_stays_text(self):
        self.read()
        self.open_toc()
        expect(self.page.locator(".veil .opt", has_text="<b>Trois</b>")).to_have_count(1)
        expect(self.page.locator(".veil .opt b")).to_have_count(0)

    def test_a_pick_goes_to_another_chapter_from_its_start(self):
        self.read()
        self.scroll_to(1000)
        self.open_toc()
        self.pick("Trois")
        self.arrived(3)
        self.assertEqual(self.scroll_y(), 0)

    def test_the_remote_chooses_with_the_arrows_and_enter(self):
        self.read()
        self.open_toc()
        self.assertEqual(self.current(), "Un")
        self.page.keyboard.press("ArrowDown")
        self.page.wait_for_function("document.activeElement.textContent.indexOf('Deux') >= 0")
        self.page.keyboard.press("Enter")
        self.arrived(2)

    def test_a_pick_reaches_an_anchor_in_another_chapter(self):
        self.read()
        self.open_toc()
        self.pick("Partie B")
        self.arrived(2)
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 5000")

    def test_a_pick_reaches_an_anchor_of_the_chapter_read_without_reloading_it(self):
        self.read(position=1)
        self.mark_page()
        self.open_toc()
        self.pick("Partie A")
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 2000")
        self.assert_not_reloaded()

    def test_a_pick_without_anchor_in_the_chapter_read_returns_to_its_start(self):
        self.read(position=1)
        self.scroll_to(4000)
        self.mark_page()
        self.open_toc()
        self.pick("Deux")
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY === 0")
        self.assert_not_reloaded()

    def test_the_current_entry_is_marked_and_focused(self):
        self.read()
        self.open_toc()
        self.assertEqual(self.current(), "Un")
        self.pick("Trois")
        self.arrived(3)
        self.open_toc()
        self.assertEqual(self.current(), "<b>Trois</b>")
        expect(self.page.locator(".veil .opt.on")).to_have_count(1)

    def test_the_current_entry_follows_the_reading_position_among_the_anchors(self):
        self.read(position=1)
        self.open_toc()
        self.assertEqual(self.current(), "Deux")
        self.close()
        for y, title in ((3200, "Partie A"), (5000, "Partie A"), (6300, "Partie B"), (1000, "Deux")):
            self.scroll_to(y)
            self.open_toc()
            self.assertEqual(self.current(), title, y)
            self.close()

    def test_the_last_anchor_counts_as_passed_at_the_end_of_the_chapter(self):
        self.read(position=1)
        self.page.evaluate("var w = document.querySelector('.reader iframe').contentWindow, b = w.document.body; b.removeChild(b.lastElementChild); b.removeChild(b.lastElementChild); w.scrollTo(0, w.document.documentElement.scrollHeight)")
        self.page.wait_for_function("(() => { var w = document.querySelector('.reader iframe').contentWindow; return w.scrollY > 0 && w.scrollY + w.innerHeight >= w.document.documentElement.scrollHeight - 2; })()")
        self.open_toc()
        self.assertEqual(self.current(), "Partie B")

    def test_without_an_entry_before_the_chapter_nothing_is_marked_and_the_first_is_focused(self):
        self.read("Profond")
        self.open_toc()
        expect(self.page.locator(".veil .opt.on")).to_have_count(0)
        self.page.wait_for_function("document.activeElement === document.querySelector('.veil .opt')")

    def test_a_chapter_without_entry_marks_the_last_one_before_it_and_shows_it(self):
        self.read("Profond", position=2)
        self.open_toc()
        self.assertTrue(self.current().startswith("Long"))
        self.page.wait_for_function("""(() => { var list = document.querySelector('.veil .menu-list').getBoundingClientRect(), on = document.querySelector('.veil .opt.on').getBoundingClientRect();
          return on.top >= list.top - 1 && on.bottom <= list.bottom + 1; })()""")

    def test_the_position_is_saved_and_resumed_after_a_jump(self):
        entry = self.read()
        self.open_toc()
        self.pick("Partie B")
        self.arrived(2)
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 5000")
        self.until(lambda: 1 < self.api("/api/book/" + entry)["position"] < 2)
        self.reopen(entry)
        self.arrived(2)
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 5000")

    def test_a_jump_to_the_end_of_a_chapter_is_resumed_in_that_chapter(self):
        entry = self.read("Bout")
        self.open_toc()
        with self.saved(lambda position: position > 0.5) as reply:
            self.pick("Dernière section")
        self.assertLess(json.loads(reply.value.request.post_data)["position"], 1)
        self.reopen(entry)
        self.arrived(1)
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 1000")

    def test_the_end_of_the_last_chapter_still_finishes_the_book(self):
        entry = self.read(position=2)
        with self.saved(lambda position: position == 3) as reply:
            self.page.evaluate("var w = document.querySelector('.reader iframe').contentWindow; w.scrollTo(0, w.document.documentElement.scrollHeight)")
        self.assertIs(reply.value.json()["done"], True)
        item = self.item("livres", "Plan")["id"]
        self.assertEqual(entry, self.api("/api/item/" + item)["entries"][0]["id"])

    def test_escape_and_back_close_without_changing_anything(self):
        entry = self.read(position=1)
        self.scroll_to(4000)
        self.mark_page()
        self.open_toc()
        self.close()
        self.page.wait_for_function("document.activeElement && document.activeElement.textContent.indexOf('Sommaire') >= 0")
        self.open_toc()
        self.page.go_back()
        self.page.wait_for_selector(".veil", state="detached")
        self.assertEqual(self.scroll_y(), 4000)
        self.assert_not_reloaded()
        self.assertIn(entry, self.page.url)

    def test_the_arrows_turn_the_pages_after_a_jump(self):
        self.read(position=1)
        self.open_toc()
        self.pick("Partie A")
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 2000")
        before = self.scroll_y()
        self.page.keyboard.press("ArrowRight")
        self.page.wait_for_function("y => document.querySelector('.reader iframe').contentWindow.scrollY > y", arg=before)
        self.open_toc()
        self.pick("Trois")
        self.arrived(3)
        self.page.keyboard.press("ArrowRight")
        self.page.wait_for_function("document.querySelector('.reader iframe').contentWindow.scrollY > 0")

    def test_the_bar_stays_while_the_menu_is_open_and_hides_after_it_closes(self):
        entry = self.entries("livres", "Plan")[0]["id"]
        self.api("/api/progress", {"entry": entry, "position": 0, "duration": 4})
        self.open()
        self.page.evaluate("""hash => {          // le délai de la barre, raccourci et compté (l'horloge de Playwright s'injecterait aussi dans l'iframe sans script)
          var later = window.setTimeout; window.hubBarTimers = 0;
          window.setTimeout = function (fn, ms) { return ms !== 6000 ? later(fn, ms) : later(function () { window.hubBarTimers++; fn(); }, 200); };
          location.hash = hash; }""", "#/read/" + entry)
        self.arrived(1)
        self.button().evaluate("b => b.click()")                                    # par le code : la barre peut déjà s'être masquée
        self.page.wait_for_selector(".veil .opt")
        seen = self.page.evaluate("window.hubBarTimers")
        self.page.wait_for_function("n => window.hubBarTimers >= n + 2", arg=seen)  # le délai est écoulé deux fois, menu ouvert
        expect(self.page.locator(".reader .rbar")).to_be_visible()
        self.close()
        expect(self.page.locator(".reader .rbar")).to_be_hidden()


class TestReaderPages(UiCase):
    """Un roman lu page par page, le mode par défaut : des colonnes de la hauteur de la vue, deux par écran en paysage large, une sinon. La position reste « chapitre + fraction »."""
    WIN = "document.querySelector('.reader iframe').contentWindow"
    OUTSIDE = """() => { var w = document.querySelector('.reader iframe').contentWindow, d = w.document, range = d.createRange(), walk = d.createTreeWalker(d.body, NodeFilter.SHOW_TEXT), node, boxes = [], out = [];
      while ((node = walk.nextNode())) { range.selectNodeContents(node); Array.from(range.getClientRects()).forEach(r => boxes.push([r, node.textContent.slice(0, 30)])); }
      Array.from(d.images).forEach(i => boxes.push([i.getBoundingClientRect(), 'image']));
      boxes.forEach(([r, what]) => {
        if (!r.width || r.right <= 0 || r.left >= w.innerWidth) return;          // une autre page
        if (r.left < -0.5 || r.right > w.innerWidth + 0.5 || r.top < -0.5 || r.bottom > w.innerHeight + 0.5) out.push(what + ' ' + JSON.stringify([r.left, r.top, r.right, r.bottom]));
      });
      return out; }"""
    COLUMNS = """() => { var w = document.querySelector('.reader iframe').contentWindow, lefts = {};
      Array.from(w.document.querySelectorAll('p')).forEach(p => Array.from(p.getClientRects()).forEach(r => { if (r.width && r.right > 0 && r.left < w.innerWidth) lefts[Math.round(r.left)] = true; }));
      return Object.keys(lefts).length; }"""

    @classmethod
    def add_media(cls, root):
        def paras(first, end):
            return "".join(f"<p>Paragraphe {k}. " + "Une phrase assez longue pour remplir les lignes de la colonne, avec des mots ordinaires. " * 5 + "</p>" for k in range(first, end))
        bodies = {1: f'<h1>Chapitre 1</h1>{paras(0, 30)}<p><img src="grand.png" alt=""/></p><p>{"anticonstitutionnellement" * 6}</p>{paras(30, 45)}<h2 id="milieu">Milieu du chapitre</h2>{paras(45, 70)}',
                  2: f"<h1>Chapitre 2</h1>{paras(0, 40)}", 3: '<h1>Chapitre 3</h1><p><a href="c1.xhtml#milieu">Vers le milieu</a></p>'}
        plan = toc_nav([("c1.xhtml", "Un", [("c1.xhtml#milieu", "Milieu", [])]), ("c2.xhtml", "Deux", []), ("c3.xhtml", "Trois", [])])
        fixtures.write_epub(root / "srv" / "Livres" / "Romans" / "Pages" / "Pages.epub", "Pages", "Auteur", chapters=3, body=lambda n: bodies[n],
                            manifest_extra=TestReaderToc.NAV_ITEM, files={"nav.xhtml": plan, "grand.png": solid_png(300, 3000)})          # une image plus haute qu'une page, un mot plus long qu'une ligne

    def read(self, position=0):
        """Ouvre le livre à cette position ; la liseuse d'avant est d'abord quittée, sinon elle enregistrerait la sienne en partant, par-dessus."""
        entry = self.entries("livres", "Pages")[0]["id"]
        self.page.goto("about:blank")
        self.api("/api/progress", {"entry": entry, "position": position, "duration": 4})
        self.open("#/read/" + entry)
        return entry

    def reopen(self, entry):
        self.page.goto("about:blank")
        self.open("#/read/" + entry)

    def wait_page(self, chapter, page=0):
        """Attend que le chapitre soit arrivé et mis en page, et que la liseuse en montre cette page (à partir de 1 ; 0 : n'importe laquelle ; -1 : la dernière)."""
        self.page.wait_for_function(r"""a => { var f = document.querySelector('.reader iframe'), d = f && f.contentDocument, m = /^Chapitre (\d+) \/ \d+ · page (\d+)\/(\d+)$/.exec(document.querySelector('.reader .pg').textContent);
          return !!d && !!d.getElementById('hub-style') && !!d.body && d.body.textContent.indexOf('Chapitre ' + a[0]) === 0 && !!m && +m[1] === a[0] && (a[1] === 0 || (a[1] < 0 ? m[2] === m[3] : +m[2] === a[1])); }""", arg=[chapter, page])

    def state(self):
        """(chapitre, page, pages du chapitre), lus dans la barre."""
        found = re.match(r"^Chapitre (\d+) / \d+ · page (\d+)/(\d+)$", self.page.evaluate("document.querySelector('.reader .pg').textContent"))
        return tuple(int(n) for n in found.groups())

    def scroll_x(self):
        return self.page.evaluate(self.WIN + ".scrollX")

    def width(self):
        return self.page.evaluate(self.WIN + ".innerWidth")

    def turn(self, key, chapter, page):
        self.page.keyboard.press(key)
        self.wait_page(chapter, page)

    def tool(self, name):
        """Appuie sur ce bouton de la barre (que l'on fait d'abord apparaître), puis masque la barre d'un appui au milieu du texte : les flèches tournent de nouveau les pages."""
        if self.page.evaluate("document.querySelector('.reader .rbar').hidden"):
            self.page.keyboard.press("Enter")
        self.page.locator(".reader .rbar .btn", has_text=name).click()
        size = self.page.viewport_size
        self.page.locator(".reader iframe").click(position={"x": size["width"] // 2, "y": size["height"] // 2})
        expect(self.page.locator(".reader .rbar")).to_be_hidden()

    def test_the_text_never_leaves_the_reading_area(self):
        for width, height in ((1920, 1080), (390, 844)):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": height})
                self.read()
                self.wait_page(1, 1)
                pages = self.state()[2]
                self.assertGreater(pages, 3)
                for page in range(1, pages + 1):
                    self.assertEqual(self.page.evaluate(self.OUTSIDE), [], f"page {page}")
                    if page < pages:
                        self.turn("ArrowRight", 1, page + 1)

    def test_a_turn_moves_by_one_page_and_the_end_of_a_chapter_opens_the_next_at_its_first_page(self):
        self.read()
        self.wait_page(1, 1)
        width = self.width()
        self.assertEqual(self.scroll_x(), 0)
        self.turn("ArrowRight", 1, 2)
        self.assertEqual(self.scroll_x(), width)
        self.turn(" ", 1, 3)
        self.turn("PageDown", 1, 4)
        frame = self.page.locator(".reader iframe")
        frame.click(position={"x": 1850, "y": 540})                                 # le bord droit tourne la page, le gauche la ramène
        self.wait_page(1, 5)
        frame.click(position={"x": 70, "y": 540})
        self.wait_page(1, 4)
        self.assertEqual(self.scroll_x(), 3 * width)
        pages = self.state()[2]
        for page in range(4, pages):
            self.turn("ArrowRight", 1, page + 1)
        self.turn("ArrowRight", 2, 1)
        self.assertEqual(self.scroll_x(), 0)

    def test_going_back_opens_the_previous_chapter_at_its_last_page(self):
        self.read(position=1)
        self.wait_page(2, 1)
        self.turn("ArrowLeft", 1, -1)
        chapter, page, pages = self.state()
        self.assertGreater(pages, 1)
        self.assertEqual(self.scroll_x(), (pages - 1) * self.width())

    def test_two_pages_side_by_side_in_a_wide_landscape_window_one_in_portrait(self):
        self.read()
        self.wait_page(1, 1)
        self.assertEqual(self.page.evaluate(self.COLUMNS), 2)
        self.page.set_viewport_size({"width": 800, "height": 1200})
        self.page.wait_for_function("(" + self.COLUMNS + ")() === 1")
        self.page.set_viewport_size({"width": 1920, "height": 1080})
        self.page.wait_for_function("(" + self.COLUMNS + ")() === 2")

    def test_the_fraction_is_kept_when_the_text_grows_and_the_window_changes(self):
        self.read(position=0.5)
        self.wait_page(1)
        chapter, page, pages = self.state()
        self.assertEqual(page - 1, pages // 2)                                       # la page de la fraction 0,5
        self.tool("Texte +")
        self.tool("Texte +")
        self.until(lambda: self.state()[2] > pages)
        chapter, page, grown = self.state()
        self.assertEqual(page - 1, grown // 2)                                       # plus de pages, la même fraction : pas de retour au début
        self.page.set_viewport_size({"width": 1000, "height": 1300})
        self.page.wait_for_function("(" + self.COLUMNS + ")() === 1")
        self.until(lambda: self.state()[2] != grown)
        chapter, page, narrow = self.state()
        self.assertEqual(page - 1, narrow // 2)

    def test_an_anchor_leads_to_the_page_that_holds_it(self):
        on_screen = "(() => { var w = " + self.WIN + ", r = w.document.getElementById('milieu').getBoundingClientRect(); return r.left >= 0 && r.right <= w.innerWidth && r.bottom <= w.innerHeight; })()"
        self.read()
        self.wait_page(1, 1)
        if self.page.evaluate("document.querySelector('.reader .rbar').hidden"):
            self.page.keyboard.press("Enter")
        self.page.locator(".reader .bottom .btn", has_text="Sommaire").click()
        self.page.locator(".veil .opt", has_text="Milieu").click()
        self.page.wait_for_selector(".veil", state="detached")
        self.page.wait_for_function(on_screen)                                      # le sommaire mène à la page de l'ancre, pas en haut du chapitre
        page = self.state()[1]
        self.assertGreater(page, 1)
        self.read(position=2)
        self.wait_page(3, 1)
        self.assertEqual(self.state()[2], 1)                                         # un chapitre plus court qu'une page
        self.page.frame_locator(".reader iframe").locator("a", has_text="Vers le milieu").click()          # un lien du livre : la même page
        self.wait_page(1, page)
        self.assertTrue(self.page.evaluate(on_screen))

    def test_reopening_resumes_at_the_same_page(self):
        entry = self.read()
        self.wait_page(1, 1)
        pages = self.state()[2]
        with self.page.expect_response(lambda r: r.url.endswith("/api/progress") and r.request.method == "POST" and abs(json.loads(r.request.post_data)["position"] - 3 / pages) < 1e-6):
            for page in (2, 3, 4):
                self.turn("ArrowRight", 1, page)
        self.reopen(entry)
        self.wait_page(1, 4)
        self.assertEqual(self.scroll_x(), 3 * self.width())

    def test_the_scroll_mode_still_works_and_is_remembered(self):
        entry = self.read(position=0.5)
        self.wait_page(1)
        self.tool("Affichage : pages")
        expect(self.page.locator(".reader .rbar .btn", has_text="Affichage : défilement")).to_have_count(1)
        self.page.wait_for_function("(() => { var w = " + self.WIN + ", max = w.document.documentElement.scrollHeight - w.innerHeight; return w.scrollX === 0 && Math.abs(w.scrollY / max - 0.5) < 0.05; })()")          # la même fraction, en défilement
        expect(self.page.locator(".reader .pg")).to_have_text("Chapitre 1 / 3")
        before = self.page.evaluate(self.WIN + ".scrollY")
        self.page.keyboard.press("ArrowRight")
        self.page.wait_for_function("y => " + self.WIN + ".scrollY > y", arg=before)
        self.reopen(entry)
        expect(self.page.locator(".reader .rbar .btn", has_text="Affichage : défilement")).to_have_count(1)
        self.page.wait_for_function(self.WIN + ".scrollY > 0")                    # repris en défilement, au même endroit
        self.assertEqual(self.scroll_x(), 0)

    def test_the_bar_label_fits_a_narrow_phone(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.read()
        self.wait_page(1, 1)
        box = self.page.evaluate("(() => { var l = document.querySelector('.reader .pg'), r = document.createRange(); r.selectNodeContents(l); return { lines: r.getClientRects().length, right: l.getBoundingClientRect().right }; })()")
        self.assertEqual(box["lines"], 1)
        self.assertLessEqual(box["right"], 390)

    def test_a_comic_is_unchanged(self):
        self.reopen(self.entries("livres", "Naruto")[0]["id"])
        expect(self.page.locator(".reader .rbar .btn", has_text="Ajuster")).to_have_count(1)
        expect(self.page.locator(".reader .rbar .btn", has_text="Affichage")).to_have_count(0)
        expect(self.page.locator(".reader .pg")).to_have_text(re.compile(r"^Page \d+ / 3$"))


def solid_png(width, height):
    """Un vrai PNG uni de cette taille : la liseuse décide du couplage des pages d'après leurs dimensions."""
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    rows = b"".join(b"\x00" + bytes((200, 90, 60)) * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def write_sized_cbz(path, sizes, **info):
    """Un .cbz dont la page n a la taille sizes[n] (largeur, hauteur)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for n, (width, height) in enumerate(sizes):
            z.writestr(f"{n:03d}.png", solid_png(width, height))
        z.writestr("ComicInfo.xml", fixtures.comicinfo_xml(**info))


PORTRAIT, LANDSCAPE = (200, 300), (400, 200)


class ReaderCase(UiCase):
    """La liseuse de BD : ouvrir un tome avec des réglages donnés, voir ses pages, appuyer sur les boutons de sa barre (aides seulement, les tests sont dans les classes filles)."""

    def entry(self, title):
        return self.entries("livres", title)[0]["id"]

    def setUp(self):
        super().setUp()
        self.held, self.released = [], True

    def prefs(self, double=True, **pref):
        """Pose le mode double page et les autres réglages dans le navigateur."""
        self.open()
        self.page.evaluate("p => { localStorage.setItem('hub.spread', JSON.stringify(p.double)); Object.keys(p.more).forEach(k => localStorage.setItem('hub.' + k, JSON.stringify(p.more[k]))); }", {"double": double, "more": pref})

    def hold(self, *numbers):
        """Retient les images de ces pages (de tout tome) jusqu'à `release()` : la liseuse les attend, comme sur un réseau lent."""
        self.held, self.released = [], False
        pattern = re.compile(r".*/book/\w+/page/(%s)$" % "|".join(str(n) for n in numbers))
        self.page.route(pattern, lambda route: route.continue_() if self.released else self.held.append(route))

    def release(self):
        self.released = True
        for route in self.held:
            route.continue_()
        self.held = []

    def leave(self):
        self.page.evaluate("location.hash = '#/'")

    def read(self, title, double=True, page=0, **pref):
        """Ouvre le premier tome de la série ; le mode double page et les autres réglages sont posés dans le navigateur avant l'ouverture."""
        entry = self.entry(title)
        if page is not None:
            self.api(f"/api/entry/{entry}/seen", {"done": False})     # la progression d'un test précédent ne compte pas
        self.prefs(double, **pref)
        target = f"#/read/{entry}" + (f"?p={page}" if page is not None else "")           # à une page donnée, ou à la reprise (`page=None`)
        self.page.goto(self.base + "/" + target)
        self.shown(target)
        self.wait_pages(None)
        return entry

    def pages(self):
        """Les numéros des pages à l'écran, de gauche à droite (celles qui sont chargées)."""
        return self.page.evaluate("""Array.from(document.querySelectorAll('.reader .page')).map(i => ({n: +i.getAttribute('src').split('/').pop(), x: i.getBoundingClientRect().left, done: i.complete && i.naturalWidth > 0}))
                                     .sort((a, b) => a.x - b.x).filter(i => i.done).map(i => i.n)""")

    def wait_pages(self, expected):
        """Attend que la liseuse montre ces pages (de gauche à droite), toutes chargées ; `None` : qu'elle en montre, quelles qu'elles soient."""
        self.until(lambda: self.pages() == expected if expected is not None else bool(self.pages()))

    def label(self):
        return self.page.inner_text(".reader .pg")

    def buttons(self):
        return self.page.inner_text(".reader .rbar .btns")

    def turn(self, key):
        self.press(key, wait=250)

    def tool(self, name):
        """Appuie sur le bouton de la barre (qu'on fait apparaître d'un clic au centre si elle est masquée), puis la masque : les flèches tournent de nouveau les pages."""
        size = self.page.viewport_size
        center = {"position": {"x": size["width"] // 2, "y": size["height"] * 46 // 100}}
        if not self.page.locator(".reader .rbar").is_visible():
            self.page.locator(".reader .stage").click(**center)
        self.page.locator(".reader .rbar .btn", has_text=name).click()
        self.page.locator(".reader .stage").click(**center)

    def tool_hidden(self, name):
        """Le bouton est-il retiré de la barre ? (on regarde l'attribut : la barre elle-même se masque au bout de quelques secondes)"""
        return self.page.evaluate("name => Array.from(document.querySelectorAll('.reader .rbar .btn')).find(b => b.textContent.indexOf(name) >= 0).hidden", name)


class TestReaderSpreads(ReaderCase):
    """La liseuse en double page : le couplage des pages, le sens de lecture, la progression, la fenêtre en portrait."""

    @classmethod
    def add_media(cls, root):
        books = root / "srv" / "Livres"
        write_sized_cbz(books / "BD" / "Diptyque" / "Tome 01.cbz", [PORTRAIT] * 3 + [LANDSCAPE] + [PORTRAIT] * 3, Series="Diptyque", Number="1")   # pages 0 à 6, la 3 en paysage
        write_sized_cbz(books / "Manga" / "Droite" / "Tome 01.cbz", [PORTRAIT] * 6, Series="Droite", Number="1")
        write_sized_cbz(books / "Manga" / "Gauche" / "Tome 01.cbz", [PORTRAIT] * 5, Series="Gauche", Number="1", Manga="Yes")
        write_sized_cbz(books / "BD" / "Inverse" / "Tome 01.cbz", [PORTRAIT] * 4, Series="Inverse", Number="1", Manga="YesAndRightToLeft")

    def test_a_late_answer_of_the_home_page_does_not_take_the_focus_off_the_reader(self):
        """L'accueil charge ses rayons en arrière-plan : si la réponse arrive quand on est déjà dans la liseuse, le focus ne doit pas aller sur sa barre (les flèches n'y tournent plus les pages)."""
        home = []
        self.page.route("**/api/home", lambda route: home.append(route))             # retenue : l'accueil répondra après l'ouverture de la liseuse
        self.read("Diptyque")
        self.assertEqual(len(home), 1)
        for route in home:
            route.continue_()
        self.page.wait_for_selector(".home .greeting", state="attached")             # l'accueil a reçu sa réponse (il est masqué : la liseuse est devant)
        self.assertFalse(self.page.evaluate("!!document.activeElement.closest('.rbar')"))
        self.turn("ArrowRight")
        self.wait_pages([1, 2])

    def read_while_a_page_waits(self, hash, request):
        """Ouvre la page `hash` dont la réponse (la requête qui contient `request`) est retenue, passe à la liseuse, puis rend la réponse : la page, masquée, se dessine derrière la liseuse."""
        entry = self.entry("Diptyque")
        self.api(f"/api/entry/{entry}/seen", {"done": False})
        self.prefs(True)
        late = []
        self.page.route(lambda url: request in url, lambda route: late.append(route))
        self.page.goto(self.base + "/" + hash)
        self.until(lambda: len(late) == 1)
        target = f"#/read/{entry}?p=0"
        self.page.goto(self.base + "/" + target)
        self.shown(target)
        self.wait_pages(None)
        return late

    def assert_the_reader_keeps_the_focus(self, late, drawn):
        """Rend les réponses retenues, attend que la page masquée se soit dessinée (`drawn`, un sélecteur de sa vue), puis vérifie que la liseuse a gardé le focus : ni sur sa barre, ni sur la page quittée, et une flèche tourne la page."""
        for route in late:
            route.continue_()
        self.page.wait_for_selector(drawn, state="attached")
        self.assertFalse(self.page.evaluate("!!document.activeElement.closest('.rbar')"), "le focus a pris la barre de la liseuse")
        self.assertFalse(self.page.evaluate("!!document.activeElement.closest('#views > .view:not(.reader)')"), "le focus est dans la page quittée")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])

    def test_a_late_film_sheet_does_not_take_the_focus_off_the_reader(self):
        late = self.read_while_a_page_waits("#/i/" + self.item("films", "Man of Steel")["id"], "/api/item/")
        self.assert_the_reader_keeps_the_focus(late, "#views > .detail .hero")

    def test_a_late_saga_page_does_not_take_the_focus_off_the_reader(self):
        late = self.read_while_a_page_waits("#/saga/films?g=Saga%20DCEU", "group=Saga%20DCEU")
        self.assert_the_reader_keeps_the_focus(late, "#views > .sagapage .hero")

    def test_a_late_artist_sheet_does_not_take_the_focus_off_the_reader(self):
        artist, undo = give_artist_a_sheet(self.run_.hub.db)
        self.addCleanup(undo)
        late = self.read_while_a_page_waits(f"#/artist/musique/{artist}", f"/api/artist/musique/{artist}")
        self.assert_the_reader_keeps_the_focus(late, "#views > .detail .hero")

    def test_a_late_saga_editor_does_not_take_the_focus_off_the_reader(self):
        late = self.read_while_a_page_waits("#/sagas?g=Inconnue", "/api/sagas")
        self.assert_the_reader_keeps_the_focus(late, "#views > .sagaedit .blank")

    def test_a_late_administration_page_does_not_take_the_focus_off_the_reader(self):
        late = self.read_while_a_page_waits("#/admin", "/api/jobs")
        self.assert_the_reader_keeps_the_focus(late, "#views > .admin .tabs")

    def test_a_late_save_of_the_settings_does_not_take_the_focus_off_the_reader(self):
        """Un réglage enregistré redessine la page des paramètres quand le serveur répond : si la personne l'a quittée, la réponse ne lui prend pas le focus."""
        self.addCleanup(lambda: self.api("/api/me/settings", {"home_latest": "show"}))
        entry = self.entry("Diptyque")
        self.api(f"/api/entry/{entry}/seen", {"done": False})
        self.prefs(True)
        late = []
        self.page.route(lambda url: url.endswith("/api/me/settings"), lambda route: late.append(route) if route.request.method == "POST" else route.continue_())
        self.page.goto(self.base + "/#/settings?tab=preferences")
        self.page.locator("#views > .settings [data-key='display-home_latest']").click()
        self.page.locator(".menu .opt", has_text="Masqué").click()
        self.until(lambda: len(late) == 1)
        target = f"#/read/{entry}?p=0"
        self.page.goto(self.base + "/" + target)
        self.shown(target)
        self.wait_pages(None)
        self.assert_the_reader_keeps_the_focus(late, "#views > .settings span:text-is('Sur la page d’accueil : Masqué')")           # la page s'est redessinée avec le réglage enregistré

    def test_the_double_page_shows_the_cover_alone_then_pairs_of_pages(self):
        self.read("Diptyque")
        self.wait_pages([0])
        self.assertEqual(self.label(), "Page 1 / 7")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])
        self.assertEqual(self.label(), "Pages 2–3 / 7")
        self.assertEqual(len(self.page.query_selector_all(".reader .page")), 2)

    def test_a_landscape_page_is_shown_alone_and_the_pairs_go_on_after_it(self):
        self.read("Diptyque")
        for expected in ([1, 2], [3], [4, 5], [6]):
            self.turn("ArrowRight")
            self.wait_pages(expected)
        self.assertEqual(self.label(), "Page 7 / 7")

    def test_going_back_gives_the_same_spreads_as_going_forward(self):
        self.read("Diptyque")
        for expected in ([1, 2], [3], [4, 5], [6]):
            self.turn("ArrowRight")
            self.wait_pages(expected)
        for expected in ([4, 5], [3], [1, 2], [0]):
            self.turn("ArrowLeft")
            self.wait_pages(expected)

    def test_a_page_before_a_landscape_one_goes_alone(self):
        self.read("Diptyque")
        self.tool("Décaler d’une page")
        self.wait_pages([0, 1])                         # décalé : la couverture avec la page 2, puis la page 3...
        for expected in ([2], [3], [4, 5], [6]):        # ...seule, la page 4 est en paysage
            self.turn("ArrowRight")
            self.wait_pages(expected)

    def test_a_landscape_page_stays_alone_and_the_pairs_after_it_stay_right_after_a_jump(self):
        self.read("Diptyque", page=3)
        self.wait_pages([3])
        box = self.page.locator(".reader .seekbar").bounding_box()
        self.page.mouse.click(box["x"] + box["width"] * 5.5 / 7, box["y"] + box["height"] / 2)    # la page 6 (rang 5)
        self.wait_pages([4, 5])                         # le couple qui la contient, pas celui qui commence par elle
        self.assertEqual(self.label(), "Pages 5–6 / 7")
        self.turn("ArrowRight")
        self.wait_pages([6])

    def test_turning_the_double_page_on_from_an_even_page_keeps_the_pairs_of_the_volume(self):
        self.read("Diptyque", double=False, page=2)
        self.wait_pages([2])
        self.tool("Double page")
        self.wait_pages([1, 2])                         # le couple du volume qui contient la page, pas [2, 3]
        for expected in ([3], [4, 5], [6]):
            self.turn("ArrowRight")
            self.wait_pages(expected)

    def test_the_shift_button_pairs_an_even_page_with_the_next_one(self):
        self.read("Gauche", double=False, page=2)
        self.tool("Double page")
        self.wait_pages([1, 2])
        self.tool("Décaler d’une page")
        self.wait_pages([2, 3])                         # la page lue reste à l'écran, avec sa voisine de l'autre côté

    def test_the_lowest_page_is_on_the_right_when_reading_right_to_left(self):
        self.read("Droite")
        self.assertIn("droite → gauche", self.buttons())
        self.turn("ArrowLeft")                          # de droite à gauche : la flèche gauche avance
        self.wait_pages([2, 1])                         # à l'écran, de gauche à droite : la page 3 puis la page 2
        self.assertEqual(self.label(), "Pages 2–3 / 6")

    def test_the_lowest_page_is_on_the_left_when_reading_left_to_right(self):
        self.read("Gauche")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])

    def test_every_way_of_turning_goes_one_spread_forward(self):
        self.read("Gauche")
        self.turn("Space")
        self.wait_pages([1, 2])
        self.turn("PageDown")
        self.wait_pages([3, 4])
        self.turn("PageUp")
        self.wait_pages([1, 2])
        self.page.mouse.click(1800, 500)                # le bord droit : page suivante
        self.wait_pages([3, 4])
        self.page.mouse.click(100, 500)                 # le bord gauche : page précédente
        self.wait_pages([1, 2])

    def test_the_saved_position_is_the_first_page_of_the_spread(self):
        entry = self.read("Droite")
        with self.saves(3):
            self.turn("ArrowLeft")
            self.turn("ArrowLeft")
            self.wait_pages([4, 3])
        self.assertEqual(self.api("/api/book/" + entry)["position"], 3)

    def test_a_volume_started_in_single_mode_shows_the_spread_holding_its_page_in_double_mode(self):
        entry = self.read("Gauche", double=False)
        with self.saves(1):
            self.turn("ArrowRight")
            self.turn("ArrowRight")
            self.wait_pages([2])
            self.assertEqual(self.label(), "Page 3 / 5")
            self.tool("Double page")
            self.wait_pages([1, 2])
            self.assertEqual(self.label(), "Pages 2–3 / 5")
        self.assertEqual(self.api("/api/book/" + entry)["position"], 1)              # la première page du couple
        self.tool("Double page")                        # et inversement : on revient à la page seule
        self.wait_pages([2])
        self.assertEqual(self.page.evaluate("localStorage.getItem('hub.spread')"), "false")

    def test_a_volume_closed_in_one_mode_is_resumed_at_the_same_place_in_the_other(self):
        self.read("Droite", double=False)
        with self.saves(1):
            self.turn("ArrowLeft")                      # de droite à gauche : la flèche gauche avance
            self.wait_pages([1])
        self.read("Droite", double=True, page=None)
        self.wait_pages([2, 1])                         # la page 2 (rang 1) est la première de la vue : à droite
        self.assertEqual(self.label(), "Pages 2–3 / 6")
        with self.saves(3):
            self.turn("ArrowLeft")
            self.wait_pages([4, 3])
        self.read("Droite", double=False, page=None)
        self.wait_pages([3])
        self.assertEqual(self.label(), "Page 4 / 6")

    def test_the_last_spread_marks_the_volume_as_read(self):
        self.read("Gauche")
        with self.saves(4):
            for _ in range(2):
                self.turn("ArrowRight")
            self.wait_pages([3, 4])                     # la dernière page est à l'écran
        progress = self.api("/api/item/" + self.item("livres", "Gauche")["id"])["entries"][0]["progress"]
        self.assertEqual((progress["done"], progress["position"]), (True, 4))        # la page 5 (rang 4) : sans cela, un tome fini en double page ne serait jamais lu

    def test_the_slider_jumps_to_the_spread_that_holds_the_page(self):
        self.read("Gauche")
        box = self.page.locator(".reader .seekbar").bounding_box()
        self.page.mouse.click(box["x"] + box["width"] * 0.45, box["y"] + box["height"] / 2)    # 45 % de 5 pages : la page 2
        self.wait_pages([1, 2])
        self.assertEqual(self.page.evaluate("document.querySelector('.reader .seekbar i').style.width"), "60%")     # la dernière page vue est la 3e sur 5

    def test_a_window_in_portrait_turns_the_double_page_off_and_wide_again_brings_it_back(self):
        self.read("Gauche")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])
        self.page.set_viewport_size({"width": 800, "height": 1000})
        self.wait_pages([1])
        self.assertTrue(self.tool_hidden("Double page"))
        self.assertEqual(self.label(), "Page 2 / 5")
        self.page.set_viewport_size({"width": 1920, "height": 1080})
        self.wait_pages([1, 2])
        self.assertFalse(self.tool_hidden("Double page"))

    def test_the_window_has_to_be_a_fifth_wider_than_tall(self):
        self.read("Gauche")
        self.turn("ArrowRight")
        self.page.set_viewport_size({"width": 1199, "height": 1000})
        self.wait_pages([1])
        self.page.set_viewport_size({"width": 1200, "height": 1000})
        self.wait_pages([1, 2])

    def test_the_double_page_button_says_its_state_and_starts_off(self):
        self.read("Gauche", double=None)                # aucun réglage mémorisé
        self.wait_pages([0])
        self.assertIn("Double page : non", self.buttons())
        self.tool("Double page")
        self.assertIn("Double page : oui", self.buttons())
        self.assertEqual(self.page.evaluate("localStorage.getItem('hub.spread')"), "true")

    def test_the_shift_button_moves_the_pairs_by_one_page_for_this_session_only(self):
        self.read("Gauche")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])
        self.tool("Décaler d’une page")
        self.wait_pages([0, 1])                          # la couverture se couple avec la page suivante
        self.turn("ArrowRight")
        self.wait_pages([2, 3])
        self.assertIsNone(self.page.evaluate("Object.keys(localStorage).find(k => /shift/i.test(k)) || null"))
        self.read("Gauche")                              # la liseuse rouverte : rien n'est mémorisé
        self.wait_pages([0])

    def test_the_shift_button_is_only_there_in_double_mode(self):
        self.read("Gauche", double=False)
        self.assertTrue(self.tool_hidden("Décaler"))
        self.tool("Double page")
        self.assertFalse(self.tool_hidden("Décaler"))

    def test_the_fit_in_width_shows_the_two_pages_side_by_side_each_half_the_window(self):
        self.read("Gauche", fit="width")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])
        widths = self.page.evaluate("Array.from(document.querySelectorAll('.reader .page')).map(i => Math.round(i.getBoundingClientRect().width))")
        self.assertEqual(widths, [960, 960])

    def test_the_fit_in_height_keeps_each_page_within_half_the_window_and_the_whole_height(self):
        self.read("Gauche")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])
        sizes = self.page.evaluate("Array.from(document.querySelectorAll('.reader .page')).map(i => { var r = i.getBoundingClientRect(); return [r.width, r.height]; })")
        for width, height in sizes:
            self.assertLessEqual(width, 960.5)
            self.assertLessEqual(height, 1080.5)

    def test_the_end_of_the_volume_is_announced_before_leaving_it(self):
        self.read("Gauche")
        for _ in range(2):
            self.turn("ArrowRight")
        self.wait_pages([3, 4])
        self.turn("ArrowRight")
        self.page.locator("text=Fin du volume").first.wait_for()
        self.wait_pages([3, 4])                         # on reste sur la dernière vue

    def test_going_back_after_a_jump_finds_the_pairs_that_end_just_before(self):
        self.hold(3)                                    # la page paysage n'est pas encore connue à l'ouverture...
        self.read("Diptyque", page=5)
        self.wait_pages([5, 6])
        self.release()                                  # ...elle l'est en reculant : le couplage se refait d'après elle
        for expected in ([4], [3], [1, 2], [0]):
            self.turn("ArrowLeft")
            self.wait_pages(expected)

    def test_the_direction_button_turns_the_spread_on_screen_over(self):
        self.read("Droite")
        self.turn("ArrowLeft")
        self.wait_pages([2, 1])
        self.tool("Lecture")
        self.wait_pages([1, 2])

    # --- Images lentes : ce qui se passe pendant qu'une vue se charge ---------
    def test_two_quick_turns_in_single_mode_are_both_counted(self):
        self.hold(1, 2)
        self.read("Gauche", double=False)
        self.press("ArrowRight", wait=100)
        self.press("ArrowRight", wait=100)
        self.release()
        self.wait_pages([2])
        self.assertEqual(self.label(), "Page 3 / 5")

    def test_a_turn_followed_at_once_by_a_turn_back_never_leaves_the_screen_empty(self):
        self.hold(3, 4)
        self.read("Gauche")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])
        self.press("ArrowRight", wait=100)              # [3, 4] se charge...
        self.press("ArrowLeft", wait=100)               # ...et on recule déjà
        self.release()
        self.page.wait_for_timeout(800)
        self.assertEqual((self.pages(), self.label()), ([1, 2], "Pages 2–3 / 5"))

    def test_turns_queued_while_loading_are_not_replayed_after_the_end_of_the_volume(self):
        self.hold(3, 4)
        self.read("Gauche")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])
        for _ in range(4):
            self.press("ArrowRight", wait=50)           # la dernière vue se charge, trois tours attendent derrière elle
        self.release()
        self.wait_pages([3, 4])
        self.page.wait_for_timeout(500)
        self.turn("ArrowLeft")
        self.wait_pages([1, 2])                         # les tours en trop sont perdus, ils ne reviennent pas défaire ce retour
        self.page.wait_for_timeout(500)
        self.assertEqual(self.pages(), [1, 2])

    def test_a_jump_on_the_slider_wins_over_a_step_back_still_looking_for_its_pairs(self):
        self.hold(3, 4)
        self.read("Diptyque", page=5)
        self.wait_pages([5, 6])
        self.press("ArrowLeft", wait=100)               # sans historique : le recul attend les pages 3 et 4
        box = self.page.locator(".reader .seekbar").bounding_box()
        self.page.mouse.click(box["x"] + 2, box["y"] + box["height"] / 2)           # le début de la barre : la page 0
        self.wait_pages([0])
        self.release()
        self.page.wait_for_timeout(600)
        self.assertEqual(self.pages(), [0])

    def test_leaving_before_the_first_view_is_loaded_keeps_the_saved_place(self):
        entry = self.entry("Gauche")
        self.api("/api/progress", {"entry": entry, "position": 3, "duration": 5})
        self.prefs()
        self.hold(3, 4)
        target = f"#/read/{entry}"
        self.page.goto(self.base + "/" + target)
        self.shown(target)
        self.page.wait_for_selector(".reader .rbar .btn")
        self.leave()
        self.release()
        self.page.wait_for_timeout(500)
        self.assertEqual(self.api("/api/book/" + entry)["position"], 3)

    def test_a_window_resized_before_the_first_view_is_loaded_still_resumes_where_it_stood(self):
        entry = self.entry("Gauche")
        self.api("/api/progress", {"entry": entry, "position": 3, "duration": 5})
        self.prefs()
        self.hold(3, 4)
        target = f"#/read/{entry}"
        self.page.goto(self.base + "/" + target)
        self.shown(target)
        self.page.wait_for_selector(".reader .rbar .btn")
        self.page.set_viewport_size({"width": 1900, "height": 1080})
        self.release()
        self.wait_pages([3, 4])
        self.assertEqual(self.label(), "Pages 4–5 / 5")

    def test_a_view_still_loading_when_the_reader_is_closed_is_never_shown_nor_saved(self):
        self.hold(3, 4)
        self.read("Gauche")
        self.turn("ArrowRight")
        self.wait_pages([1, 2])
        self.press("ArrowRight", wait=100)              # la dernière vue se charge...
        self.leave()                                    # ...et on quitte
        self.release()
        self.page.wait_for_timeout(2500)
        progress = self.api("/api/item/" + self.item("livres", "Gauche")["id"])["entries"][0]["progress"]
        self.assertFalse(progress["done"])              # la page 5 n'a jamais été vue

    def test_an_image_that_never_comes_gives_way_to_a_retry_and_the_keys_turn_the_pages_again(self):
        """Une requête d'image sans réponse ne bloque plus la liseuse : passé le délai de garde (abaissé ici), la page « Image indisponible » s'affiche et les flèches tournent de nouveau les pages."""
        self.context.add_init_script("window.Hub = { pageTimeout: 800 }")        # le délai de garde (15 s d'ordinaire), lu par la liseuse
        self.hold(1)                                    # la page 2 ne répondra jamais
        self.read("Gauche", double=False)
        self.turn("ArrowRight")
        self.page.locator(".reader .missing", has_text="Image indisponible").wait_for()
        self.assertEqual(self.label(), "Page 2 / 5")
        self.assertTrue(self.page.locator(".reader .missing .btn", has_text="Réessayer").is_visible())
        self.turn("ArrowRight")
        self.wait_pages([2])
        self.turn("ArrowLeft")
        self.page.locator(".reader .missing").wait_for()       # la requête court toujours, sans réponse : de nouveau le délai, puis la page de secours
        self.release()
        self.assertEqual(self.focused(), "Réessayer")           # à la télécommande : le bouton a le focus...
        self.press("Enter")                                     # ...et Entrée redemande la page, qui arrive
        self.wait_pages([1])

    # --- Le sens de lecture, série par série ---------------------------------
    def test_the_server_gives_the_starting_direction(self):
        self.read("Droite")
        self.assertIn("droite → gauche", self.buttons())            # section Manga
        self.read("Gauche")
        self.assertIn("gauche → droite", self.buttons())            # Manga=Yes l'emporte sur la section
        self.read("Inverse")
        self.assertIn("droite → gauche", self.buttons())            # Manga=YesAndRightToLeft l'emporte sur la section BD
        self.read("Diptyque")
        self.assertIn("gauche → droite", self.buttons())

    def test_the_button_changes_the_direction_of_this_series_and_it_wins_over_the_default(self):
        item = self.item("livres", "Droite")["id"]
        self.read("Droite", double=False)
        self.tool("Lecture")
        self.assertEqual(self.page.evaluate("localStorage.getItem('hub.rtl.%s')" % item), "false")
        self.turn("ArrowRight")
        self.wait_pages([1])                             # gauche → droite : la flèche droite avance
        self.read("Droite", double=False)                # on rouvre le tome : le choix est gardé
        self.assertIn("gauche → droite", self.buttons())
        self.turn("ArrowRight")
        self.wait_pages([1])
        self.read("Inverse", double=False)               # une autre série garde son départ
        self.assertIn("droite → gauche", self.buttons())

    def test_a_series_made_to_read_right_to_left_by_hand_stays_so(self):
        item = self.item("livres", "Diptyque")["id"]
        self.read("Diptyque", double=False, **{"rtl." + item: True})
        self.assertIn("droite → gauche", self.buttons())
        self.turn("ArrowLeft")
        self.wait_pages([1])

    def test_the_old_global_setting_is_no_longer_read(self):
        self.read("Diptyque", double=False, rtl=True)
        self.assertIn("gauche → droite", self.buttons())
        self.turn("ArrowRight")
        self.wait_pages([1])


TALL = (600, 900)

# Les pages à l'écran (`box`, en coordonnées de la fenêtre) et la zone de lecture (`stage`), au moment de l'appel.
READER_BOX = """() => { var s = document.querySelector('.reader .stage'), r = s.getBoundingClientRect(), b = Array.from(s.querySelectorAll('.page')).map(p => p.getBoundingClientRect());
  return {box: {l: Math.min(...b.map(x => x.left)), t: Math.min(...b.map(x => x.top)), r: Math.max(...b.map(x => x.right)), b: Math.max(...b.map(x => x.bottom))},
          stage: {l: r.left, t: r.top, w: s.clientWidth, h: s.clientHeight, x: s.scrollLeft, y: s.scrollTop, mx: s.scrollWidth - s.clientWidth, my: s.scrollHeight - s.clientHeight}}; }"""


class TestReaderZoom(ReaderCase):
    """Le zoom dans une page de BD : le bouton de la barre, + et −, le double appui et le pincement ; zoomé, tous les bords s'atteignent, les flèches déplacent l'image, un appui ne tourne pas la page."""

    @classmethod
    def add_media(cls, root):
        write_sized_cbz(root / "srv" / "Livres" / "BD" / "Loupe" / "Tome 01.cbz", [TALL] * 6, Series="Loupe", Number="1")
        write_sized_cbz(root / "srv" / "Livres" / "Manga" / "Envers" / "Tome 01.cbz", [TALL] * 6, Series="Envers", Number="1")          # rangé dans « Manga » : de droite à gauche

    def setUp(self):
        super().setUp()
        self.page.set_viewport_size({"width": 1000, "height": 700})          # assez large pour la double page, assez petit pour que la page zoomée déborde des deux côtés

    # --- Aides ---------------------------------------------------------------
    def zoom_button(self):
        return self.page.locator(".reader .rbar .btn .lbl", has_text="Zoom")

    def wait_zoom(self, percent):
        expect(self.zoom_button()).to_have_text(f"Zoom : {percent} %")

    def keys(self, *steps):
        """Chaque touche, puis le zoom qu'elle doit donner."""
        for key, percent in steps:
            self.page.keyboard.press(key)
            self.wait_zoom(percent)

    def geometry(self):
        return self.page.evaluate(READER_BOX)

    def size(self):
        box = self.geometry()["box"]
        return box["r"] - box["l"], box["b"] - box["t"]

    def under(self, x, y):
        """Où tombe le point (x, y) de la fenêtre sur les pages, en fraction de leur largeur et de leur hauteur."""
        box = self.geometry()["box"]
        return (x - box["l"]) / (box["r"] - box["l"]), (y - box["t"]) / (box["b"] - box["t"])

    def middle(self):
        stage = self.geometry()["stage"]
        return stage["l"] + stage["w"] / 2, stage["t"] + stage["h"] / 2

    def scrolled(self, axis, beyond):
        self.page.wait_for_function("a => document.querySelector('.reader .stage')[a.prop] > a.beyond", arg={"prop": "scrollLeft" if axis == "x" else "scrollTop", "beyond": beyond})

    def push_to_edge(self, key, axis, held=False):
        """Appuie sur la flèche jusqu'au bord (chaque appui doit déplacer l'image), sans aller plus loin ; `held` : la touche reste enfoncée, le navigateur envoie des répétitions."""
        for _ in range(30):
            stage = self.geometry()["stage"]
            if stage[axis] >= stage["m" + axis] - 1:
                return
            if held:
                self.page.keyboard.down(key)
            else:
                self.page.keyboard.press(key)
            self.scrolled(axis, stage[axis])
        self.fail("le bord n'est jamais atteint")

    def hide_bar(self):
        """Masque la barre d'un clic au milieu. Son minuteur peut l'avoir masquée juste avant le clic, qui la remontre : on recommence jusqu'à la voir masquée."""
        bar, size = self.page.locator(".reader .rbar"), self.page.viewport_size
        for _ in range(3):
            if not bar.is_visible():
                return
            self.page.locator(".reader .stage").click(position={"x": size["width"] // 2, "y": size["height"] // 2})
            try:
                expect(bar).to_be_hidden(timeout=2000)
                return
            except AssertionError:
                continue
        self.fail("la barre ne se masque pas")

    def bar_shows(self, act):
        """`act` (un appui au milieu, ou sur un côté quand on est zoomé) doit faire apparaître la barre. Elle part masquée : masquée, elle n'a pas de minuteur qui la change toute seule."""
        self.hide_bar()
        act()
        expect(self.page.locator(".reader .rbar")).to_be_visible()

    def phone(self):
        """Un téléphone tactile (390 × 800) ; les gestes passent par `touch`."""
        self.use_context(viewport={"width": 390, "height": 800}, has_touch=True)
        self.cdp = self.context.new_cdp_session(self.page)

    def touch(self, *steps):
        """Envoie des événements tactiles : (type, [points]) ; `touchEnd` sans point lève tous les doigts."""
        for kind, points in steps:
            self.cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": x, "y": y, "id": i} for i, (x, y) in enumerate(points)]})

    def tap(self, x, y):
        self.touch(("touchStart", [(x, y)]), ("touchEnd", []))

    def swipe(self, x, y, dx, dy):
        self.touch(("touchStart", [(x, y)]), *[("touchMove", [(x + dx * k / 6, y + dy * k / 6)]) for k in range(1, 7)], ("touchEnd", []))

    # --- Tests ---------------------------------------------------------------
    def test_the_zoom_button_goes_through_150_200_300_then_back_to_100(self):
        self.read("Loupe", double=False)
        self.wait_zoom(100)
        width, height = self.size()
        for percent in (150, 200, 300, 100):
            self.tool("Zoom")
            self.wait_zoom(percent)
            now = self.size()
            self.assertAlmostEqual(now[0] / width, percent / 100, delta=0.02)
            self.assertAlmostEqual(now[1] / height, percent / 100, delta=0.02)

    def test_every_edge_of_a_zoomed_page_can_be_reached(self):
        """En flex centré, ce qui dépasse en haut et à gauche d'une vue plus grande que l'écran est hors d'atteinte : zoomé, les quatre bords doivent l'être."""
        for fit, double in (("height", False), ("width", False), ("height", True), ("width", True)):
            with self.subTest(fit=fit, double=double):
                self.read("Loupe", double=double, page=1, fit=fit)
                self.wait_pages([1, 2] if double else [1])
                self.keys(("+", 150), ("+", 200), ("+", 300))
                edges = self.page.evaluate("""() => { var s = document.querySelector('.reader .stage'), get = """ + READER_BOX + """;
                  s.scrollLeft = 0; s.scrollTop = 0; var a = get();
                  s.scrollLeft = s.scrollWidth; s.scrollTop = s.scrollHeight; var z = get();
                  return {wider: a.box.r - a.box.l > a.stage.w, taller: a.box.b - a.box.t > a.stage.h, top: a.box.t >= a.stage.t - 1, left: a.box.l >= a.stage.l - 1,
                          bottom: z.box.b <= z.stage.t + z.stage.h + 1, right: z.box.r <= z.stage.l + z.stage.w + 1}; }""")
                self.assertEqual(edges, {"wider": True, "taller": True, "top": True, "left": True, "bottom": True, "right": True})

    def scroll_to(self, side):
        """Amène l'image zoomée au bord gauche ou droit (comme si on l'y avait fait défiler), une fois retombé l'élan du glissement d'avant : il l'en écarterait de nouveau."""
        self.page.wait_for_function("() => { var st = document.querySelector('.reader .stage'), at = st.scrollLeft + ',' + st.scrollTop, still = window.lastPan === at; window.lastPan = at; return still; }", polling=250)
        self.page.evaluate("s => { var st = document.querySelector('.reader .stage'); st.scrollLeft = s === 'gauche' ? 0 : st.scrollWidth; }", side)
        self.until(lambda: self.corner()[0] == side)

    def test_a_click_on_a_side_turns_a_zoomed_page_only_at_the_edge(self):
        """Zoomé, un appui sur un côté montre la barre tant que l'image peut encore aller de ce côté ; au bord, il tourne la page, comme la flèche."""
        self.read("Loupe", double=False, page=1)
        self.keys(("+", 150), ("+", 200), ("+", 300))          # centrée : l'image peut aller des deux côtés
        for x in (40, 960):
            self.bar_shows(lambda: self.page.locator(".reader .stage").click(position={"x": x, "y": 350}))
            self.assertEqual(self.label(), "Page 2 / 6")
            self.wait_zoom(300)
        self.hide_bar()
        self.scroll_to("droite")
        self.page.locator(".reader .stage").click(position={"x": 960, "y": 350})
        self.turned_to("Page 3 / 6", 300, ("gauche", "haut"))
        self.page.locator(".reader .stage").click(position={"x": 40, "y": 350})          # la nouvelle page s'ouvre au bord gauche : le côté gauche recule
        self.turned_to("Page 2 / 6", 300, ("droite", "bas"))

    def corner(self):
        """Où en est le défilement de la page zoomée : (« gauche » ou « droite », « haut » ou « bas »), ou None sur un axe qui n'est à aucun bord."""
        stage = self.geometry()["stage"]
        side = "gauche" if stage["x"] <= 1 else "droite" if stage["x"] >= stage["mx"] - 1 else None
        height = "haut" if stage["y"] <= 1 else "bas" if stage["y"] >= stage["my"] - 1 else None
        return side, height

    def turned_to(self, label, percent, corner):
        """La page tournée garde le zoom et s'ouvre à ce coin."""
        expect(self.page.locator(".reader .pg")).to_have_text(label)
        self.wait_zoom(percent)
        self.until(lambda: self.corner() == corner)

    def test_the_arrows_move_a_zoomed_page_then_turn_it_at_the_edge(self):
        self.read("Loupe", double=False)
        self.keys(("+", 150), ("+", 200), ("+", 300))
        self.push_to_edge("ArrowRight", "x")
        self.assertEqual(self.label(), "Page 1 / 6")
        self.page.keyboard.press("ArrowRight")                 # déjà au bord : la page tourne, zoomée, et s'ouvre en haut à gauche, où l'on commence à lire
        self.turned_to("Page 2 / 6", 300, ("gauche", "haut"))
        self.push_to_edge("ArrowDown", "y")
        self.assertEqual(self.label(), "Page 2 / 6")
        self.page.keyboard.press("ArrowDown")
        self.turned_to("Page 3 / 6", 300, ("gauche", "haut"))

    def test_a_zoomed_page_turned_back_opens_at_its_end(self):
        """En revenant en arrière, on reprend la page précédente là où l'on avait fini de la lire : en bas à droite."""
        self.read("Loupe", double=False, page=2)
        self.keys(("+", 150), ("+", 200), ("+", 300))          # à 300 %, la page déborde aussi en largeur
        self.page.evaluate("document.querySelector('.reader .stage').scrollLeft = 0")
        self.until(lambda: self.corner()[0] == "gauche")
        self.page.keyboard.press("ArrowLeft")                  # au bord gauche : page précédente
        self.turned_to("Page 2 / 6", 300, ("droite", "bas"))

    def test_a_zoomed_manga_page_opens_at_the_top_right(self):
        """Un manga se lit de droite à gauche : la page suivante s'ouvre en haut à droite, la précédente en bas à gauche."""
        self.read("Envers", double=False, page=1)
        self.keys(("+", 150), ("+", 200), ("+", 300))
        self.page.evaluate("document.querySelector('.reader .stage').scrollLeft = 0")
        self.until(lambda: self.corner()[0] == "gauche")
        self.page.keyboard.press("ArrowLeft")                  # de droite à gauche, la flèche gauche avance
        self.turned_to("Page 3 / 6", 300, ("droite", "haut"))
        self.page.evaluate("var s = document.querySelector('.reader .stage'); s.scrollLeft = s.scrollWidth")
        self.until(lambda: self.corner()[0] == "droite")
        self.page.keyboard.press("ArrowRight")                 # et la flèche droite recule
        self.turned_to("Page 2 / 6", 300, ("gauche", "bas"))

    def test_the_zoom_goes_back_to_100_when_the_window_changes_or_the_book_reopens(self):
        entry = self.read("Loupe", double=False)
        self.keys(("+", 150))
        self.page.set_viewport_size({"width": 900, "height": 700})
        self.wait_zoom(100)
        self.keys(("+", 150))
        self.page.evaluate("location.hash = '#/'")
        self.page.evaluate("e => { location.hash = '#/read/' + e; }", entry)
        self.shown("#/read/" + entry)
        self.wait_pages(None)
        self.wait_zoom(100)

    def test_a_held_arrow_stops_at_the_edge_of_a_zoomed_page(self):
        """À la télécommande, on garde la flèche enfoncée pour aller au bord : ses répétitions s'y arrêtent, seul un nouvel appui tourne la page."""
        self.read("Loupe", double=False)
        self.keys(("+", 150), ("+", 200), ("+", 300))
        self.push_to_edge("ArrowRight", "x", held=True)
        for _ in range(3):
            self.page.keyboard.down("ArrowRight")              # encore des répétitions, au bord
        self.page.keyboard.up("ArrowRight")
        self.assertEqual(self.label(), "Page 1 / 6")
        self.page.keyboard.press("ArrowRight")                 # si les répétitions avaient tourné des pages, celle-ci irait plus loin que la 2
        expect(self.page.locator(".reader .pg")).to_have_text("Page 2 / 6")

    def test_plus_and_minus_zoom_around_the_middle_of_the_screen(self):
        self.read("Loupe", double=False)
        width, _ = self.size()
        for key, percent in (("+", 150), ("+", 200), ("-", 150), ("-", 100), ("-", 100), ("+", 150), ("=", 200)):
            self.page.keyboard.press(key)
            self.wait_zoom(percent)
            self.assertAlmostEqual(self.size()[0] / width, percent / 100, delta=0.02)
            for got in self.under(*self.middle()):
                self.assertAlmostEqual(got, 0.5, delta=0.01)

    def test_zooming_does_not_change_the_saved_page(self):
        with self.saves(1):
            entry = self.read("Loupe", double=False, page=1)
        self.keys(("+", 150), ("+", 200))
        y = self.geometry()["stage"]["y"]
        self.page.keyboard.press("ArrowDown")
        self.scrolled("y", y)
        with self.saves(1):
            self.leave()
        self.assertEqual(self.api("/api/book/" + entry)["position"], 1)

    def test_a_tap_turns_the_page_but_a_swipe_does_not(self):
        self.phone()
        self.read("Loupe", double=False)
        self.tap(370, 400)                                     # un appui à droite : page suivante
        expect(self.page.locator(".reader .pg")).to_have_text("Page 2 / 6")
        self.wait_pages([1])
        self.swipe(370, 400, -120, 0)                          # un glissement du même côté : rien
        self.swipe(20, 400, 120, 0)
        self.bar_shows(lambda: self.tap(195, 400))             # un appui au milieu passe, lui
        self.assertEqual(self.label(), "Page 2 / 6")

    def test_a_double_tap_zooms_on_the_point_under_the_finger_and_one_finger_still_scrolls(self):
        self.phone()
        self.read("Loupe", double=False)
        before = self.under(100, 300)
        self.tap(100, 300)
        self.tap(100, 300)
        self.wait_zoom(200)
        for got, want in zip(self.under(100, 300), before):
            self.assertAlmostEqual(got, want, delta=0.01)
        y = self.geometry()["stage"]["y"]
        self.swipe(200, 600, 0, -250)                          # un doigt fait défiler la page agrandie
        self.scrolled("y", y + 50)
        self.assertEqual(self.label(), "Page 1 / 6")
        self.tap(200, 400)
        self.tap(200, 400)
        self.wait_zoom(100)

    def test_a_swipe_turns_a_zoomed_page_only_when_it_starts_at_the_edge(self):
        """Zoomé, un glissement fait défiler l'image ; commencé alors qu'elle est déjà au bord, il tourne la page. Le glissement qui l'amène au bord ne la tourne pas."""
        self.phone()
        self.read("Loupe", double=False, page=1)
        self.tap(195, 400)
        self.tap(195, 400)
        self.wait_zoom(200)
        x = self.geometry()["stage"]["x"]
        self.swipe(300, 400, -150, 0)                          # au milieu de l'image : elle défile vers la droite
        self.scrolled("x", x)
        self.scroll_to("droite")
        self.swipe(200, 600, 0, -200)                          # un glissement vertical au bord droit : rien que du défilement
        self.swipe(300, 400, 150, 0)                           # vers la droite, au bord droit : l'image revient vers la gauche
        self.until(lambda: self.corner()[0] != "droite")
        self.assertEqual(self.label(), "Page 2 / 6")
        self.scroll_to("droite")
        self.swipe(300, 400, -150, 0)                          # vers la gauche, déjà au bord droit : page suivante
        self.turned_to("Page 3 / 6", 200, ("gauche", "haut"))
        self.swipe(100, 400, 150, 0)                           # vers la droite, au bord gauche où elle s'ouvre : page précédente
        self.turned_to("Page 2 / 6", 200, ("droite", "bas"))

    def test_a_pinch_zooms_the_page_and_not_the_browser(self):
        self.phone()
        self.read("Loupe", double=False)
        before = self.under(195, 400)
        steps = [("touchStart", [(145, 400)]), ("touchStart", [(145, 400), (245, 400)])]
        steps += [("touchMove", [(145 - 10 * k, 400), (245 + 10 * k, 400)]) for k in range(1, 6)]          # les doigts passent de 100 à 200 px d'écart
        self.touch(*steps, ("touchEnd", []))
        self.wait_zoom(200)
        for got, want in zip(self.under(195, 400), before):
            self.assertAlmostEqual(got, want, delta=0.01)
        self.assertEqual(self.page.evaluate("visualViewport.scale"), 1)
        self.assertEqual(self.label(), "Page 1 / 6")


class TestSagasInLibrary(UiCase):
    def test_saga_card_opens_the_saga_page_with_every_film(self):
        self.open("#/l/films")
        card = self.view(".grid .card.saga")
        card.first.wait_for()
        self.assertIn("film", self.view(".count").inner_text())
        card.first.click()
        self.page.wait_for_selector(".sagapage .card")
        self.assertIn("#/saga/films", self.page.url)
        self.assertEqual(self.view("h1").inner_text(), "Saga DCEU")
        self.assertEqual(self.view(".card").count(), 2)
        self.press("Escape", wait=500)
        self.assertTrue(self.page.url.endswith("#/l/films"))

    def test_the_saga_page_marks_every_film_seen_and_back(self):
        films = [f for f in self.api("/api/library/films?group=Saga%20DCEU&sort=part&limit=600")["items"]]
        for film in films:
            self.addCleanup(lambda film=film: self.api("/api/item/" + film["id"] + "/seen", {"done": False}))
        self.open("#/saga/films?g=Saga%20DCEU")
        button = self.view(".actions .btn", has_text="Marquer la saga vue")
        button.wait_for()
        button.click()
        self.view(".actions .btn", has_text="Marquer la saga non vue").wait_for()
        self.assertIn("Tous vus", self.view(".meta").inner_text())
        self.assertEqual(self.view(".sagaall .badge.done").count(), len(films))
        self.assertTrue(all(self.api("/api/item/" + f["id"])["entries"][0]["progress"]["done"] for f in films))
        self.view(".actions .btn", has_text="Marquer la saga non vue").click()
        self.view(".actions .btn", has_text="Marquer la saga vue").wait_for()
        self.assertNotIn("vus", self.view(".meta").inner_text())
        self.assertEqual(self.view(".sagaall .badge.done").count(), 0)

    def choose_films(self, view):
        self.api("/api/me/settings", {"movie_view": view})
        self.addCleanup(lambda: self.api("/api/me/settings", {"movie_view": "sagas"}))

    def test_by_default_the_films_are_grouped_in_sagas_and_the_page_has_no_button_for_it(self):
        self.open("#/l/films")
        self.view(".grid .card.saga").first.wait_for()
        self.assertEqual(self.view(".tools .btn", has_text="Sagas").count(), 0)

    def test_an_account_that_chose_plain_films_sees_every_film_on_its_own(self):
        self.choose_films("films")
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        self.assertEqual(self.view(".grid .card.saga").count(), 0)
        titles = self.view(".grid .card").evaluate_all("els => els.map(e => e.title)")
        self.assertIn("Man of Steel", titles)
        self.assertIn("Batman v Superman", titles)
        self.assertEqual(self.view(".count").inner_text(), f"{len(titles)} films")

    def test_the_films_choice_made_in_the_settings_applies_when_coming_back_to_the_library(self):
        self.addCleanup(lambda: self.api("/api/me/settings", {"movie_view": "sagas"}))
        self.open("#/l/films")
        self.view(".grid .card.saga").first.wait_for()
        self.open("#/settings?tab=preferences")
        panel = self.view(".panel", has_text="Affichage")
        panel.locator(".line", has_text="films").locator("button", has_text="Changer").click()
        self.page.locator(".menu .opt .lbl", has_text="Films").click()
        self.until(lambda: self.api("/api/me/settings")["settings"]["movie_view"] == "films")
        self.page.locator("#nav .link", has_text="Films").click()
        self.view(".grid .card").first.wait_for()
        self.until(lambda: self.view(".grid .card.saga").count() == 0)

    def test_the_old_choice_not_to_group_is_ignored(self):
        self.page.add_init_script("localStorage.setItem('hub.sagas.films', JSON.stringify('0'))")
        self.open("#/l/films")
        self.view(".grid .card.saga").first.wait_for()
        self.assertEqual(self.view(".grid .card.saga").count(), 1)


class TestStackedCards(UiCase):
    """Une série de livres de 2 tomes ou plus se dessine comme une saga (pile d'affiches, titre à la couleur de la bibliothèque) mais ouvre sa fiche ; une saga de films, la page de la saga."""
    ACCENT = {"livres": "rgb(155, 209, 107)", "films": "rgb(242, 180, 65)"}
    TEXT = "rgb(236, 232, 225)"

    @classmethod
    def add_media(cls, root):
        for name, count in (("Trois Tomes", 3), ("Un Seul", 1), ("Cinq Tomes", 5)):
            for n in range(1, count + 1):
                fixtures.write_cbz(root / "srv" / "Livres" / "Manga" / name / f"Tome {n:02d}.cbz", Series=name, Number=str(n))
        for n in range(1, 6):
            fixtures.write_mkv(root / "srv" / "Films" / "_Cinq" / f"{n} - Film {n}.mkv", fixtures.movie_blocks(f"Film {n}", "", f"200{n}-01-01", f"movie/9000{n}", "Action", collection="Saga Cinq", part=n), minutes=90)

    def card(self, lib, title):
        self.open("#/l/" + lib)
        card = self.view(f'.grid .card[title="{title}"]')
        card.wait_for()
        return card

    def colour(self, card):
        return card.locator(".t").evaluate("el => getComputedStyle(el).color")

    def test_a_series_of_three_volumes_is_a_stack_of_three_posters_in_the_accent_colour(self):
        card = self.card("livres", "Trois Tomes")
        self.assertIn("multi", card.get_attribute("class").split())
        self.assertNotIn("saga", card.get_attribute("class").split())
        self.assertEqual(card.locator(".stack").count(), 1)
        self.assertEqual(card.locator(".stack .poster").count(), 3)
        self.assertEqual(self.colour(card), self.ACCENT["livres"])
        self.assertEqual(card.locator(".s").inner_text(), "3 volumes")

    def test_a_series_of_one_volume_keeps_the_plain_card(self):
        card = self.card("livres", "Un Seul")
        self.assertNotIn("multi", card.get_attribute("class").split())
        self.assertEqual(card.locator(".stack").count(), 0)
        self.assertEqual(card.locator(".poster").count(), 1)
        self.assertEqual(self.colour(card), self.TEXT)

    def test_a_series_of_five_volumes_and_a_saga_of_five_films_show_three_posters(self):
        self.assertEqual(self.card("livres", "Cinq Tomes").locator(".stack .poster").count(), 3)
        saga = self.card("films", "Saga Cinq")
        self.assertIn("saga", saga.get_attribute("class").split())
        self.assertEqual(saga.locator(".stack .poster").count(), 3)
        self.assertEqual(self.colour(saga), self.ACCENT["films"])

    def test_the_series_card_opens_the_sheet_not_a_saga_page(self):
        card = self.card("livres", "Trois Tomes")
        item = self.item("livres", "Trois Tomes")["id"]
        self.assertEqual(card.get_attribute("href"), "#/i/" + item)
        card.click()
        self.shown("#/i/" + item)
        self.assertEqual(self.view("h1").first.inner_text(), "Trois Tomes")

    def test_the_stack_zooms_as_a_block_on_focus_and_on_hover_without_moving_its_posters(self):
        card = self.card("livres", "Trois Tomes")
        zoom = lambda: card.locator(".stack").evaluate("el => getComputedStyle(el).transform")          # noqa: E731
        card.focus()
        self.until(lambda: zoom() != "none")                                                                # la pile grossit d'un bloc
        self.assertEqual(card.locator(".stack .poster").first.evaluate("el => getComputedStyle(el).transform"), "none")        # sans que chaque affiche bouge de son côté
        self.page.evaluate("document.activeElement.blur()")
        self.page.mouse.move(0, 0)
        self.until(lambda: zoom() == "none")
        card.hover()
        self.until(lambda: zoom() != "none")

    def test_the_saga_page_shows_three_posters_of_five_films(self):
        self.open("#/saga/films?g=Saga%20Cinq")
        self.view(".stack-big .poster").first.wait_for()
        self.assertEqual(self.view(".stack-big .poster").count(), 3)

    def test_the_remote_reaches_the_stack_and_enter_opens_the_sheet(self):
        self.card("livres", "Trois Tomes")
        self.until(lambda: self.focused() != "")                                                            # le focus est posé dans le contenu
        for _ in range(8):
            if self.focused() == "Trois Tomes":
                break
            self.press("ArrowRight", wait=80)
        self.assertEqual(self.focused(), "Trois Tomes")
        item = self.item("livres", "Trois Tomes")["id"]
        self.press("Enter", wait=100)
        self.shown("#/i/" + item)


class TestSagaEditor(UiCase):
    """L'éditeur de sagas (Administration > Médiathèque > Sagas) et « Ajouter à une saga » de la fiche d'un film. Inception : 27205 ; Man of Steel : 49521 ; Batman v Superman : 209112."""

    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: (self.run_.hub.cfg.data / "sagas.json").unlink(missing_ok=True))
        self.api("/api/sagas", {"sagas": [{"name": "Ma saga", "films": [209112, 999999, 27205]}]})        # le film du milieu n'est pas dans la médiathèque

    def stored(self):
        return {s["name"]: [f["tmdb"] for f in s["films"]] for s in self.api("/api/sagas")["sagas"]}

    def test_gestion_leads_to_the_editor(self):
        self.open("#/admin")
        self.view("a.btn", has_text="Composer").click()
        self.page.wait_for_selector("#views > .sagaedit .line")               # l'éditeur est chargé : jusque-là, les `.line` visibles sont ceux d'Administration. `.sagaedit` est la racine de la vue : on cherche dedans
        self.assertEqual(self.view(".line b").all_inner_texts(), ["Ma saga"])

    def test_the_lead_and_the_empty_page_use_the_prose_width(self):
        self.open("#/sagas")
        self.view(".lead").first.wait_for()
        self.assertAlmostEqual(width_rem(self.view(".lead").first), PROSE, delta=0.1)
        self.open("#/sagas?g=" + urllib.parse.quote("mot " * 120))                      # un nom assez long pour que la phrase remplisse la largeur permise
        self.view(".blank p").wait_for()
        self.assertAlmostEqual(width_rem(self.view(".blank p")), PROSE, delta=0.1)      # le texte lui-même, pas seulement son plafond : le conteneur ne doit pas le rétrécir

    def test_a_saga_lists_its_films_and_moves_them(self):
        self.open("#/sagas?g=Ma%20saga")
        self.view(".sfilm").first.wait_for()
        self.assertEqual(self.view(".sfilm b").all_inner_texts(), ["Batman v Superman", "Film absent de la médiathèque", "Inception"])
        self.view(".sfilm [data-key=d0]").click()
        self.until(lambda: self.view(".sfilm b").first.inner_text() == "Film absent de la médiathèque")           # attendre l'écran : l'envoi suivant est ignoré tant que le précédent n'est pas revenu
        self.assertEqual(self.stored()["Ma saga"], [999999, 209112, 27205])
        self.view(".sfilm [data-key=r0]").click()
        self.until(lambda: self.view(".sfilm").count() == 2)
        self.assertEqual(self.stored()["Ma saga"], [209112, 27205])

    def test_the_picker_adds_a_film(self):
        self.open("#/sagas?g=Ma%20saga")
        self.view("[data-key=add]").click()
        self.page.locator(".picker .opt", has_text="Man of Steel").click()
        self.until(lambda: 49521 in self.stored()["Ma saga"])
        self.until(lambda: self.page.locator(".picker .opt.on").count() == 3)             # Batman v Superman, Inception et maintenant Man of Steel
        self.page.locator(".picker [data-key=pick-close]").click()
        self.assertEqual(self.view(".sfilm").count(), 4)

    def test_a_film_page_adds_the_film_to_a_saga(self):
        self.open("#/i/" + self.item("films", "Man of Steel")["id"])
        self.view("[data-key=saga-add]").click()
        self.page.locator(".menu .opt", has_text="Ma saga").click()
        self.until(lambda: 49521 in self.stored()["Ma saga"])
        self.view(".sagabox h2", has_text="Ma saga").wait_for()

    def test_a_film_without_tmdb_id_cannot_join_a_saga(self):
        self.open("#/i/" + self.item("films", "Sans Etiquette")["id"])
        self.view(".hero").wait_for()
        self.assertEqual(self.view("[data-key=saga-add]").count(), 0)


class TestMissingFilmsInTheUi(UiCase):
    """Les films qui manquent à une saga, grisés à leur rang (TMDB est simulé : voir FakeTmdb). « Saga DCEU » : Man of Steel et Batman v Superman, plus trois films absents."""

    def setUp(self):
        super().setUp()
        hub = self.run_.hub
        hub.cfg.tmdb_key = "fake"
        self.addCleanup(setattr, hub.cfg, "tmdb_key", "")
        self.addCleanup(hub.db.execute, "DELETE FROM kv WHERE key='sagainfo'")
        self.addCleanup(lambda: (hub.cfg.data / "sagas.json").unlink(missing_ok=True))
        with mock.patch("hub.enrich.Tmdb", FakeTmdb):
            self.api("/api/enrich", {"lib": "films"})
            self.run_.wait_jobs()

    def test_the_saga_page_greys_out_the_missing_films_at_their_rank(self):
        self.open("#/saga/films?g=Saga%20DCEU")
        self.view(".card.wanted").first.wait_for()
        self.assertEqual(self.view(".sagaall .part").all_inner_texts(), ["1", "2", "3", "4", "5"])
        self.assertEqual(self.view(".card.wanted").count(), 3)
        self.assertIn("3 manquants", self.view(".info .meta").inner_text())
        self.assertEqual(self.view(".card.wanted[href]").count(), 0)                       # rien à ouvrir ni à lire...
        self.assertEqual(self.view(".card.wanted.f").count(), 3)                           # ...mais chacun se demande (serveur ouvert : l'administrateur peut demander) : voir TestRequestsInTheUi

    def test_a_film_not_out_yet_is_greyed_as_coming_and_is_not_counted_as_missing(self):
        FakeTmdb.movies = {**FakeTmdb.movies, 3000: {"id": 3000, "title": "À venir", "release_date": "2099-06-01", "poster_path": None}}
        self.addCleanup(FakeTmdb.movies.pop, 3000, None)
        self.api("/api/sagas", {"sagas": [{"name": "Ma saga", "films": [209112, 1000, 3000]}]})
        with mock.patch("hub.enrich.Tmdb", FakeTmdb):
            self.api("/api/enrich", {"lib": "films"})
            self.run_.wait_jobs()
        self.open("#/saga/films?g=Ma%20saga")
        self.view(".card.wanted").first.wait_for()
        cards = {c.locator(".t").inner_text(): c for c in self.view(".card.wanted").all()}
        self.assertEqual(cards["À venir"].locator(".s").inner_text(), "2099 · À venir")
        self.assertEqual(cards["Film intermédiaire"].locator(".s").inner_text(), "2014 · Manquant")
        self.assertEqual(cards["À venir"].get_attribute("title"), "À venir (pas encore sorti)")
        self.assertIn("1 manquant", self.view(".info .meta").inner_text())                          # le film annoncé ne manque à personne
        self.assertNotIn("2 manquants", self.view(".info .meta").inner_text())

    def test_a_missing_film_can_be_hidden_and_shown_again(self):
        self.open("#/saga/films?g=Saga%20DCEU")
        self.view("[data-key=hide-1000]").click()
        self.until(lambda: self.view(".card.wanted").count() == 2)
        self.assertEqual(self.view(".sagaall .part").all_inner_texts(), ["1", "3", "4", "5"])      # le numéro ne bouge pas
        self.open("#/sagas")
        self.view("[data-key=show-1000]").click()
        self.until(lambda: self.view("[data-key=show-1000]").count() == 0)
        self.open("#/saga/films?g=Saga%20DCEU")
        self.view(".card.wanted").first.wait_for()
        self.assertEqual(self.view(".card.wanted").count(), 3)

    def test_the_film_page_shows_them_without_the_hide_button(self):
        self.open("#/i/" + self.item("films", "Batman v Superman")["id"])
        self.view(".sagabox").first.wait_for()
        self.assertIn("3 manquants", self.view(".sagabox h2").first.inner_text())
        self.assertEqual(self.view(".sagabox .mhide").count(), 0)


class TestCleanupConfirmation(UiCase):
    def test_deleting_junk_asks_first(self):
        self.open("#/admin")
        self.view("[data-key=junk-del]").click()
        dialog = self.page.locator(".menu.confirm", has_text="Supprimer les fichiers parasites ?")
        dialog.locator("button.danger", has_text="Supprimer définitivement").wait_for()
        dialog.locator("button", has_text="Annuler").click()
        self.page.wait_for_timeout(300)
        self.assertFalse([j for j in self.api("/api/jobs")["jobs"] if j["label"] == "Fichiers parasites · Nettoyage"])          # annuler ne lance rien

    def test_the_dialog_lists_the_first_files_it_would_delete(self):
        junk = []
        for name in ("Inception (2010)/Thumbs.db", "Inception (2010)/desktop.ini"):
            path = self.run_.root / "srv" / "Films" / name
            path.write_bytes(b"x")
            junk.append(path)
        self.addCleanup(lambda: [p.unlink() for p in junk if p.exists()])
        self.open("#/admin")
        self.view("[data-key=junk-del]").click()
        dialog = self.page.locator(".menu.confirm", has_text="Supprimer les fichiers parasites ?")
        dialog.locator("[data-key=junk-recount]").click()
        dialog.locator("p.lead", has_text="Fichiers trouvés").wait_for()
        names = dialog.locator(".sample li").all_inner_texts()
        self.assertEqual(sorted(names), ["Films/Inception (2010)/Thumbs.db", "Films/Inception (2010)/desktop.ini"])
        self.assertEqual(self.api("/api/jobs?log=1")["jobs"][0]["result"]["found"], 2)
        self.assertTrue(all(p.exists() for p in junk))                                           # compter n'efface rien

    def test_the_dialog_can_count_again_without_closing(self):
        self.open("#/admin")
        self.view("[data-key=junk-del]").click()
        dialog = self.page.locator(".menu.confirm", has_text="Supprimer les fichiers parasites ?")
        dialog.locator("[data-key=junk-recount]").click()
        dialog.locator("p.lead", has_text="Fichiers trouvés").wait_for()
        self.assertRegex(dialog.locator("p.lead").last.inner_text(), r"Fichiers trouvés : \d+\.")
        self.assertTrue(dialog.is_visible())                                                              # la fenêtre reste ouverte
        self.assertFalse([j for j in self.api("/api/jobs")["jobs"] if j["label"] == "Fichiers parasites · Nettoyage"])          # compter n'efface rien

class TestBackupButton(UiCase):
    """Administration > Serveur > Sauvegarde : le bouton télécharge l'archive de GET /api/backup sans quitter la page ; une erreur du serveur se lit dans un message."""

    def open_server_tab(self):
        self.open("#/admin?tab=serveur")
        return self.view("[data-key=backup]")

    def test_the_button_downloads_an_archive_of_the_hub_data(self):
        button = self.open_server_tab()
        self.assertIn("mot de passe", self.view(".panel", has_text="Sauvegarde").inner_text())          # l'archive se garde comme un mot de passe : la page le dit
        with self.page.expect_download() as info:
            button.click()
        download = info.value
        self.assertRegex(download.suggested_filename, r"^media_hub-\d+\.\d+\.\d+-\d{8}-\d{6}\.zip$")
        with zipfile.ZipFile(download.path()) as z:
            self.assertIn("hub.db", z.namelist())
            self.assertIn("manifest.json", z.namelist())
        self.page.locator("#toast", has_text="Sauvegarde téléchargée").wait_for()
        self.assertEqual(self.page.evaluate("location.hash"), "#/admin?tab=serveur")          # on reste sur la page
        self.until(lambda: button.is_enabled())

    def test_a_server_error_is_shown_and_the_page_stays(self):
        self.page.route("**/api/backup", lambda route: route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "sauvegarde impossible : disque plein"})))
        self.open_server_tab().click()
        self.page.locator("#toast", has_text="sauvegarde impossible : disque plein").wait_for()
        self.assertEqual(self.page.evaluate("location.hash"), "#/admin?tab=serveur")
        self.until(lambda: self.view("[data-key=backup]").is_enabled())                        # on peut réessayer

    def test_the_button_is_reached_with_the_keyboard(self):
        self.open_server_tab().wait_for()
        self.view("[data-key=tab-serveur]").focus()
        for _ in range(6):
            if self.page.evaluate("document.activeElement.getAttribute('data-key')") == "backup":
                break
            self.press("ArrowDown")
        self.assertEqual(self.page.evaluate("document.activeElement.getAttribute('data-key')"), "backup")
        with self.page.expect_download():
            self.press("Enter")


def activity_transfer(**over):
    now = int(time.time())
    return {"user": "alice", "title": "Dark · Épisode 1", "library": "series", "kind": "transcode", "origin": "internet", "agent": "Chrome 120 · Android",
            "started": now - 120, "last": now, "bytes": 52428800, "connections": 1, **over}


def activity_decision(**over):
    return {"at": int(time.time()) - 30, "user": "alice", "device": "tv", "agent": "Chrome 120 · Android", "entry": "ab12", "title": "Dark · Épisode 1",
            "caps": {"video": ["h264"], "audio": ["aac"], "containers": ["mp4"], "channels": 2}, "mode": "transcode", "why": ["image HEVC non lisible"], **over}


class TestAdminStatusTab(UiCase):
    """Administration > État : ce que le hub fait en ce moment (pour savoir si on peut relancer le serveur) et les dernières décisions de lecture.
    `GET /api/activity` est simulée (`page.route`) pour maîtriser ce qu'elle répond d'un passage à l'autre ; l'intervalle est ramené à 0,3 s, sauf pour le test qui mesure le vrai."""
    URL = "#/admin?tab=etat"

    def setUp(self):
        super().setUp()
        self.activity = {"version": "9.9.9", "uptime": 5400, "busy": False, "blocking": False, "streams": 0, "max_streams": 2,
                         "counts": {"playing": 0, "downloads": 0, "uploads": 0, "remux": 0, "transcodes": 0, "backups": 0}, "transfers": [], "decisions": []}
        self.calls, self.held, self.hold, self.failing = [], [], False, False
        self.page.route("**/api/activity", self.answer)

    def answer(self, route):
        self.calls.append(time.monotonic())
        if self.hold:
            self.held.append(route)
        elif self.failing:
            route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "activité indisponible"}))
        else:
            route.fulfill(content_type="application/json", body=json.dumps(self.activity))

    def open_status(self, every=300, url=URL):
        self.open()
        self.page.evaluate("e => { Hub.adminStatus.every = e }", every)
        self.page.evaluate("h => { location.hash = h }", url)
        self.shown(url)

    def fact(self, label):
        return self.view(f"[data-etat=live] dt:text-is('{label}') + dd")

    def message(self):
        return self.view("[data-etat=relaunch]")

    def rows(self):
        return self.view("[data-etat=live] .transfer")

    def settle(self, ms=1000):
        self.page.wait_for_timeout(ms)
        return len(self.calls)

    def test_the_tab_sits_before_the_server_and_the_first_tab_stays_the_default(self):
        self.open("#/admin")
        self.assertEqual(self.view(".tabs .tab").all_inner_texts()[-2:], ["État", "Serveur"])
        self.assertEqual(self.view(".tabs .tab[aria-selected=true]").inner_text(), "Médiathèque")

    def test_nobody_is_playing_so_the_server_can_be_restarted(self):
        self.open_status()
        expect(self.message()).to_have_text("Personne ne lit ni ne télécharge : le serveur peut être relancé.", timeout=20000)
        expect(self.fact("Lectures")).to_have_text("0")
        expect(self.fact("Version")).to_have_text("9.9.9")
        expect(self.fact("Fonctionne depuis")).to_have_text("1 h 30")
        expect(self.fact("Flux ffmpeg")).to_have_text("0 sur 2")

    def test_a_running_task_changes_the_message(self):
        self.activity["busy"] = self.activity["blocking"] = True
        self.open_status()
        expect(self.message()).to_have_text("Personne ne lit ni ne télécharge, mais une tâche est en cours.", timeout=20000)
        expect(self.fact("Tâches")).to_have_text("en cours")

    def test_the_video_analysis_alone_does_not_prevent_a_restart(self):
        """Elle reprend d'elle-même au démarrage, sans rien perdre : la ligne « Tâches » la montre, le message ne la compte pas."""
        self.activity["busy"] = True
        self.open_status()
        expect(self.message()).to_have_text("Personne ne lit ni ne télécharge : le serveur peut être relancé.", timeout=20000)
        expect(self.fact("Tâches")).to_have_text("en cours")

    def test_a_transfer_appears_and_goes_without_reloading(self):
        self.open_status()
        expect(self.message()).to_be_visible(timeout=20000)
        self.activity["transfers"] = [activity_transfer(kind="download", title="Film.mkv")]
        expect(self.rows()).to_have_count(1, timeout=20000)
        expect(self.message()).to_have_count(0)                                                          # pas de phrase rassurante tant qu'on télécharge
        expect(self.fact("Téléchargements")).to_have_text("1")
        self.assertIn("alice", self.rows().inner_text())
        self.assertIn("Film.mkv", self.rows().inner_text())
        self.assertIn("Internet", self.rows().inner_text())
        self.activity["transfers"] = []
        expect(self.rows()).to_have_count(0, timeout=20000)
        expect(self.message()).to_be_visible()
        expect(self.fact("Téléchargements")).to_have_text("0")

    def test_the_device_is_named_and_the_agent_is_the_fallback(self):
        self.activity["transfers"] = [activity_transfer(device="tv", title="A"), activity_transfer(user="bob", title="B", agent="Firefox 120 · Linux", origin="local")]
        self.open_status()
        expect(self.rows()).to_have_count(2, timeout=20000)
        self.assertIn("Télévision", self.rows().nth(0).inner_text())
        self.assertNotIn("Chrome", self.rows().nth(0).inner_text())
        self.assertIn("Firefox 120 · Linux", self.rows().nth(1).inner_text())
        self.assertIn("Local", self.rows().nth(1).inner_text())

    def test_the_origin_of_a_transfer_is_local_tailscale_or_internet(self):
        self.activity["transfers"] = [activity_transfer(title="A", origin="local"), activity_transfer(title="B", origin="tailscale"), activity_transfer(title="C", origin="internet")]
        self.open_status()
        expect(self.rows()).to_have_count(3, timeout=20000)
        for i, origin in enumerate(("Local", "Tailscale", "Internet")):
            line = self.rows().nth(i).locator("span").first
            expect(line).to_have_text(re.compile(f"alice · .* · {origin}$"))
        self.assertNotIn("à distance", self.view("[data-etat=live]").inner_text())

    def test_a_direct_play_without_connection_is_not_finished(self):
        """Entre deux requêtes Range, le navigateur lit sa mémoire tampon : `connections: 0` ne veut pas dire fini, et on ne relance pas pour autant."""
        self.activity["transfers"] = [activity_transfer(kind="direct", connections=0, title="Mémoire tampon")]
        self.open_status()
        expect(self.rows()).to_have_count(1, timeout=20000)
        self.assertNotIn("terminé", self.rows().inner_text())
        self.assertEqual(self.rows().get_attribute("data-state"), "ongoing")
        expect(self.message()).to_have_count(0)
        expect(self.fact("Lectures")).to_have_text("1")

    def test_a_finished_download_is_said_so_is_not_counted_and_still_blocks_the_message(self):
        """Terminé, mais encore listé pendant 60 s : la phrase rassurante attend que la liste soit vide (prudent) ; le résumé « en cours » ne le compte pas."""
        self.activity["transfers"] = [activity_transfer(kind="download", connections=0, title="Fini.mkv"), activity_transfer(kind="upload", connections=0, title="Envoi.zip"),
                                      activity_transfer(kind="transcode", connections=0, title="Converti")]
        self.open_status()
        expect(self.rows()).to_have_count(3, timeout=20000)
        for i in range(3):
            self.assertIn("terminé", self.rows().nth(i).inner_text())
            self.assertEqual(self.rows().nth(i).get_attribute("data-state"), "finished")
        for label in ("Téléchargements", "Envois", "Conversions", "Lectures"):
            expect(self.fact(label)).to_have_text("0")
        expect(self.message()).to_have_count(0)

    def test_coming_back_to_the_tab_does_not_repeat_an_old_restart_message(self):
        """L'ancienne lecture ne dit plus rien de sûr : la phrase rassurante attend la réponse suivante."""
        self.open_status()
        expect(self.message()).to_be_visible(timeout=20000)
        self.view(".tabs [data-key=tab-serveur]").click()
        expect(self.message()).to_have_count(0)
        self.hold = True
        self.view(".tabs [data-key=tab-etat]").click()
        self.until(lambda: self.held, tries=200)
        expect(self.message()).to_have_count(0)
        self.hold = False
        for route in self.held:
            route.fulfill(content_type="application/json", body=json.dumps(self.activity))
        expect(self.message()).to_be_visible(timeout=20000)

    def test_two_decisions_of_the_same_second_open_separately(self):
        second = int(time.time()) - 30
        self.activity["decisions"] = [activity_decision(at=second, caps={"video": ["hevc"]}), activity_decision(at=second, caps={"video": ["av1"]})]
        self.open_status()
        rows = self.view("[data-etat=decisions] .decision")
        expect(rows).to_have_count(2, timeout=20000)
        rows.nth(1).locator("[data-detail]").click()
        expect(rows.nth(1)).to_contain_text("av1")
        self.assertNotIn("hevc", rows.nth(0).inner_text())
        expect(rows.nth(1).locator("[data-detail]")).to_be_focused()

    def test_the_summary_counts_the_running_transfers_by_kind(self):
        self.activity.update(streams=2, transfers=[activity_transfer(kind="direct"), activity_transfer(kind="audio", title="Piste"), activity_transfer(kind="remux", title="R"),
                                                   activity_transfer(kind="transcode", title="T"), activity_transfer(kind="download", title="D"), activity_transfer(kind="upload", title="U"),
                                                   activity_transfer(kind="backup", title="Sauvegarde.zip")])
        self.open_status()
        expect(self.rows()).to_have_count(7, timeout=20000)
        for label, count in (("Lectures", "4"), ("Remux", "1"), ("Conversions", "1"), ("Téléchargements", "1"), ("Envois", "1"), ("Sauvegardes", "1"), ("Flux ffmpeg", "2 sur 2")):
            expect(self.fact(label)).to_have_text(count)

    def test_a_title_with_html_stays_text(self):
        evil = '<b id="evil">gras</b><img src=x onerror="window.pwned=1">'
        self.activity["transfers"] = [activity_transfer(title=evil, user="<i>u</i>", agent='<script>window.pwned=1</script>')]
        self.activity["decisions"] = [activity_decision(title=evil, user="<i>u</i>", agent=evil, device="", caps={"video": ["<u>x</u>"]}, why=[evil])]
        self.open_status()
        expect(self.rows()).to_have_count(1, timeout=20000)
        self.assertIn(evil, self.rows().inner_text())
        decision = self.view("[data-etat=decisions] .decision")
        decision.locator("[data-detail]").click()
        self.assertIn(evil, decision.inner_text())
        self.assertIn("<u>x</u>", decision.inner_text())
        self.page.wait_for_timeout(300)
        self.assertEqual(self.view("#evil, [data-etat] img, [data-etat] script, [data-etat] u, [data-etat] i").count(), 0)
        self.assertIsNone(self.page.evaluate("window.pwned"))

    def test_a_missing_library_is_told_apart_from_an_empty_one(self):
        libs = self.api("/api/state")["libraries"]
        name = libs[0].get("label") or libs[0]["id"]

        def lose_the_first(route):
            response = route.fetch()
            data = response.json()
            data["libraries"][0]["exists"] = False
            route.fulfill(response=response, body=json.dumps(data))
        self.page.route("**/api/state", lose_the_first)
        self.open_status()
        panel = self.view("[data-etat=libs]")
        expect(panel).to_be_visible(timeout=20000)
        self.assertIn(name, panel.inner_text())
        self.assertIn("partage réseau", panel.inner_text())
        expect(self.fact("Bibliothèques introuvables")).to_have_text("1")

    def test_nothing_is_said_about_libraries_when_they_are_all_there(self):
        self.open_status()
        expect(self.message()).to_be_visible(timeout=20000)
        self.assertEqual(self.view("[data-etat=libs]").count(), 0)
        expect(self.fact("Bibliothèques introuvables")).to_have_text("0")

    def test_the_last_decisions_show_the_device_the_modes_and_the_reasons(self):
        self.activity["decisions"] = [activity_decision(), activity_decision(at=int(time.time()) - 900, user="bob", device="", agent="Firefox 120 · Linux", entry="cd34", title="Autre film",
                                                      mode="direct", why=[], caps={})]
        self.open_status()
        rows = self.view("[data-etat=decisions] .decision")
        expect(rows).to_have_count(2, timeout=20000)
        first, second = rows.nth(0), rows.nth(1)
        for text in ("alice", "Télévision", "Dark · Épisode 1", "Image convertie", "image HEVC non lisible"):
            self.assertIn(text, first.inner_text())
        for text in ("bob", "Firefox 120 · Linux", "Autre film", "Lecture directe"):
            self.assertIn(text, second.inner_text())
        self.assertNotIn("h264", first.inner_text())                                                      # le détail se demande
        button = first.locator("[data-detail]")
        self.assertEqual(button.get_attribute("aria-expanded"), "false")
        button.click()
        self.assertEqual(button.get_attribute("aria-expanded"), "true")
        for text in ("h264", "aac", "mp4"):
            self.assertIn(text, first.inner_text())

    def test_the_reasons_may_be_a_text_as_well_as_a_list(self):
        self.activity["decisions"] = [activity_decision(why="le conteneur ne passe pas")]
        self.open_status()
        expect(self.view("[data-etat=decisions] .decision")).to_contain_text("le conteneur ne passe pas", timeout=20000)

    def test_a_real_play_leaves_its_decision_with_the_device(self):
        self.page.unroute("**/api/activity")
        entry = self.entries("films", "Direct")[0]["id"]
        self.open()
        self.page.evaluate("Hub.device = 'tv'")
        self.page.evaluate("id => { location.hash = '#/play/' + id }", entry)
        self.page.wait_for_selector(".player video")
        self.wait_playing()
        self.page.evaluate("h => { location.hash = h }", self.URL)
        self.shown(self.URL)
        row = self.view("[data-etat=decisions] .decision")
        expect(row.first).to_contain_text("Direct", timeout=20000)
        self.assertIn("Télévision", row.first.inner_text())
        self.assertIn("Lecture directe", row.first.inner_text())

    def test_the_real_server_answers(self):
        self.page.unroute("**/api/activity")
        self.open()
        self.page.evaluate("h => { location.hash = h }", self.URL)
        self.shown(self.URL)
        expect(self.fact("Version")).to_have_text(self.api("/api/state")["version"], timeout=20000)

    def test_nothing_is_read_outside_the_tab_or_once_the_page_is_left(self):
        self.open()
        self.page.evaluate("Hub.adminStatus.every = 300")
        self.page.evaluate("location.hash = '#/admin'")
        self.shown("#/admin")
        self.assertEqual(self.settle(1200), 0)                                                            # l'onglet par défaut ne lit rien
        self.view("[data-key=tab-etat]").click()
        self.until(lambda: len(self.calls) >= 2, tries=200)
        self.view("[data-key=tab-serveur]").click()
        before = self.settle(700)
        self.assertEqual(self.settle(1200), before)
        self.view("[data-key=tab-etat]").click()
        self.until(lambda: len(self.calls) > before, tries=200)
        self.page.evaluate("location.hash = '#/settings'")
        self.shown("#/settings")
        before = self.settle(700)
        self.assertEqual(self.settle(1200), before)                                                       # la page quittée est masquée, pas détruite : elle ne lit plus
        self.page.go_back()
        self.shown("#/admin")
        self.until(lambda: len(self.calls) > before, tries=200)                                           # le retour reprend

    def test_a_hidden_document_pauses_the_reading_and_showing_it_again_resumes(self):
        self.open_status()
        self.until(lambda: len(self.calls) >= 2, tries=200)
        self.page.evaluate("Object.defineProperty(document, 'hidden', { configurable: true, get: () => true }); document.dispatchEvent(new Event('visibilitychange'))")
        before = self.settle(700)
        self.assertEqual(self.settle(1200), before)
        self.page.evaluate("Object.defineProperty(document, 'hidden', { configurable: true, get: () => false }); document.dispatchEvent(new Event('visibilitychange'))")
        self.until(lambda: len(self.calls) > before, tries=200)

    def test_it_reads_about_every_three_seconds(self):
        self.open_status(every=3000)
        self.until(lambda: len(self.calls) >= 3, tries=400)
        gaps = [b - a for a, b in zip(self.calls, self.calls[1:])]
        self.assertGreaterEqual(min(gaps), 2.7, gaps)

    def test_an_answer_that_arrives_after_the_tab_changed_does_nothing(self):
        self.hold = True
        self.open_status()
        self.until(lambda: self.held, tries=200)
        self.view("[data-key=tab-serveur]").click()
        self.hold = False
        self.activity["transfers"] = [activity_transfer()]
        self.held.pop().fulfill(content_type="application/json", body=json.dumps(self.activity))
        before = self.settle(500)
        self.assertEqual(self.settle(1200), before)
        self.assertEqual(self.view("[data-etat]").count(), 0)

    def test_an_answer_from_before_leaving_and_coming_back_to_the_tab_is_ignored(self):
        self.hold = True
        self.open_status()
        self.until(lambda: self.held, tries=200)
        self.view("[data-key=tab-serveur]").click()
        self.view("[data-key=tab-etat]").click()
        self.until(lambda: len(self.held) == 2, tries=200)                                                # la lecture d'avant le détour, puis celle d'après
        stale, fresh = self.held
        self.activity["transfers"] = [activity_transfer(title="Réponse périmée")]
        stale.fulfill(content_type="application/json", body=json.dumps(self.activity))
        self.page.wait_for_timeout(600)
        self.assertEqual(self.rows().count(), 0)
        self.hold = False
        self.activity["transfers"] = []
        fresh.fulfill(content_type="application/json", body=json.dumps(self.activity))
        expect(self.message()).to_be_visible(timeout=20000)

    def test_an_answer_that_arrives_after_the_page_was_left_does_nothing(self):
        self.hold = True
        self.open_status()
        self.until(lambda: self.held, tries=200)
        self.page.evaluate("location.hash = '#/settings'")
        self.shown("#/settings")
        self.hold = False
        self.held.pop().fulfill(content_type="application/json", body=json.dumps(self.activity))
        before = self.settle(500)
        self.assertEqual(self.settle(1200), before)

    def test_a_network_error_shows_once_in_the_section_without_toasts_and_recovers(self):
        self.activity["transfers"] = [activity_transfer(title="Visible avant")]
        self.open_status()
        expect(self.rows()).to_have_count(1, timeout=20000)
        self.failing = True
        error = self.view("[data-etat=error]")
        expect(error).to_have_count(1, timeout=20000)
        expect(error).to_contain_text("activité indisponible")
        self.assertEqual(self.view("[data-etat=relaunch]").count(), 0)                                    # une lecture qui échoue ne dit jamais « on peut relancer »
        n = len(self.calls)
        self.until(lambda: len(self.calls) >= n + 3, tries=200)
        self.assertEqual(error.count(), 1)
        expect(self.page.locator("#toast")).not_to_contain_text("activité indisponible")
        self.failing = False
        self.activity["transfers"] = []
        expect(self.view("[data-etat=error]")).to_have_count(0, timeout=20000)
        expect(self.message()).to_be_visible()

    def test_a_refresh_keeps_the_focus_and_the_open_detail(self):
        self.activity["decisions"] = [activity_decision()]
        self.open_status()
        button = self.view("[data-etat=decisions] [data-detail]")
        button.wait_for(timeout=20000)
        button.click()
        key = button.get_attribute("data-key")
        self.activity["transfers"] = [activity_transfer(title="Nouveau")]
        self.activity["decisions"] = [activity_decision(at=int(time.time()), entry="zz99", title="Plus récente")] + self.activity["decisions"]
        expect(self.rows()).to_have_count(1, timeout=20000)
        expect(self.view("[data-etat=decisions] .decision")).to_have_count(2, timeout=20000)
        self.assertEqual(self.page.evaluate("document.activeElement.getAttribute('data-key')"), key)
        self.assertEqual(self.view(f"[data-key='{key}']").get_attribute("aria-expanded"), "true")

    def test_a_page_redrawn_by_the_state_poll_keeps_the_tab_and_the_focus(self):
        bump = {"n": 0}

        def moved(route):
            response = route.fetch()
            data = response.json()
            data["libraries"][0]["count"] += bump["n"]
            route.fulfill(response=response, body=json.dumps(data))
        self.page.route("**/api/state", moved)
        self.activity["decisions"] = [activity_decision()]
        self.open_status()
        button = self.view("[data-etat=decisions] [data-detail]")
        button.wait_for(timeout=20000)
        button.click()
        key = button.get_attribute("data-key")
        self.page.evaluate("window.before = document.querySelector('[data-etat=decisions] [data-detail]')")
        bump["n"] = 7
        with self.page.expect_request(lambda r: r.url.endswith("/api/state"), timeout=20000):
            self.activity["busy"] = self.activity["blocking"] = True                                      # le changement de `busy` relit l'état et les tâches
        expect(self.message()).to_have_text("Personne ne lit ni ne télécharge, mais une tâche est en cours.", timeout=20000)
        self.page.wait_for_timeout(500)
        self.assertFalse(self.page.evaluate("window.before.isConnected"))                                  # la page a bien été redessinée
        self.assertEqual(self.view(".tabs .tab[aria-selected=true]").inner_text(), "État")
        self.assertEqual(self.page.evaluate("document.activeElement.getAttribute('data-key')"), key)
        self.assertEqual(self.view(f"[data-key='{key}']").get_attribute("aria-expanded"), "true")


class TestPlayerSendsTheDevice(UiCase):
    def test_the_play_request_carries_the_device(self):
        entry = self.entries("films", "Direct")[0]["id"]
        self.open()
        self.page.evaluate("Hub.device = 'tv'")
        with self.page.expect_request(lambda r: "/api/play/" in r.url and r.method == "POST") as info:
            self.page.evaluate("id => { location.hash = '#/play/' + id }", entry)
        self.assertEqual(json.loads(info.value.post_data)["device"], "tv")


class TestStatusTabOfAnOrdinaryAccount(unittest.TestCase):
    @unittest.skipUnless(sync_playwright, "Playwright absent")
    def test_there_is_no_status_tab_and_nothing_is_read(self):
        tmp = tempfile.mkdtemp()
        try:
            run = Running(tmp, password="secret")
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                context = browser.new_context()
                base = f"http://127.0.0.1:{run.port}"
                form = {"Content-Type": "application/x-www-form-urlencoded"}
                context.request.post(base + "/api/login", data="password=secret", headers=form)
                context.request.post(base + "/api/users", data=json.dumps({"name": "lea", "password": "motdepasse12", "role": "user"}), headers={"Content-Type": "application/json"})
                context.request.post(base + "/api/logout")
                context.clear_cookies()
                context.request.post(base + "/api/login", data="user=lea&password=motdepasse12", headers=form)
                page = context.new_page()
                seen = []
                page.on("request", lambda r: seen.append(r.url) if "/api/activity" in r.url else None)
                page.goto(base + "/#/admin?tab=etat")
                page.wait_for_function("location.hash === '#/settings'")
                page.wait_for_selector(".tabs .tab")
                self.assertEqual(page.locator("[data-key=tab-etat]").count(), 0)
                page.wait_for_timeout(500)
                self.assertEqual(seen, [])
                browser.close()
            run.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestMusicQueueAndPlaylists(UiCase):
    def open_music(self):
        self.open("#/l/musique")
        self.view(".grid .card").first.wait_for()

    def test_card_play_button_starts_the_album(self):
        self.open_music()
        card = self.view(".grid .card", has_text="Discovery")
        card.hover()
        card.locator(".qbtn").first.click()
        self.page.wait_for_selector("#abar:not([hidden])")
        self.assertEqual(self.page.inner_text("#abar .ti"), "One More Time")
        self.assertIn("#/l/musique", self.page.url)                  # on reste dans la liste

    def test_play_next_and_queue_panel(self):
        self.page.add_init_script("HTMLMediaElement.prototype.play = function () { return Promise.resolve(); }")     # les pistes factices durent une seconde : sans lecture, la file n'avance pas toute seule pendant le test
        self.open_music()
        card = self.view(".grid .card", has_text="Discovery")
        card.hover()
        card.locator(".qbtn").first.click()
        self.page.wait_for_selector("#abar:not([hidden])")
        card.hover()
        card.locator(".qbtn").nth(1).click()                          # ⋯
        self.page.locator(".veil .opt", has_text="Jouer ensuite").click()
        expect(self.page.locator("#abar .qn")).to_have_text("1/6")
        self.page.locator("#abar [aria-label=\"File d’attente\"]").click()
        expect(self.page.locator(".menu.queue .qrow")).to_have_count(6)
        expect(self.page.locator(".menu.queue .qrow.now")).to_have_count(1)
        self.page.locator(".menu.queue .qrow").nth(2).locator(".qt").click()          # saute à la piste 3
        expect(self.page.locator("#abar .qn")).to_have_text("3/6")
        self.page.locator(".menu.queue [aria-label=\"Retirer de la file\"]").last.click()
        expect(self.page.locator(".menu.queue .qrow")).to_have_count(5)

    def test_queue_survives_a_reload(self):
        self.open_music()
        card = self.view(".grid .card", has_text="Discovery")
        card.hover()
        card.locator(".qbtn").first.click()
        self.page.wait_for_selector("#abar:not([hidden])")
        self.page.reload()
        self.page.wait_for_selector("#abar:not([hidden])")
        self.assertEqual(self.page.inner_text("#abar .ti"), "One More Time")

    def test_the_music_bar_speed_changes_the_rate_keeps_it_from_track_to_track_and_restarts_at_normal(self):
        """Barre de musique : 1,5× sans recharger la piste ; la piste suivante garde la vitesse ; 1× revient ; fermer la barre puis relancer un album repart à 1×."""
        rate = "document.getElementById('audio').playbackRate"
        self.page.add_init_script("HTMLMediaElement.prototype.play = function () { return Promise.resolve(); }")     # les pistes factices durent une seconde : sans lecture, la file reste sur la piste choisie
        self.open_music()
        card = self.view(".grid .card", has_text="Discovery")
        card.hover()
        card.locator(".qbtn").first.click()
        self.page.wait_for_selector("#abar:not([hidden])")
        self.assertEqual(self.page.inner_text("#abar .btn.spd"), "1×")
        self.page.evaluate("(() => { var a = document.getElementById('audio'); window.loads = 0; window.src0 = a.src; a.addEventListener('loadstart', function () { window.loads++; }); })()")
        self.page.locator("#abar .btn.spd").click()
        self.page.wait_for_selector(".veil .opt")
        self.assertEqual(self.page.locator(".veil .opt .lbl").all_inner_texts(), ["0,75×", "1×", "1,25×", "1,5×", "2×"])
        self.page.locator(".veil .opt", has_text="1,5×").click()
        self.page.wait_for_selector(".veil", state="detached")
        self.assertEqual(self.page.evaluate(rate), 1.5)
        self.assertEqual(self.page.evaluate("window.loads"), 0)
        self.assertTrue(self.page.evaluate("document.getElementById('audio').src === window.src0"))
        self.assertEqual(self.page.inner_text("#abar .btn.spd"), "1,5×")
        self.page.locator("#abar [aria-label='Piste suivante']").click()
        self.page.wait_for_function("document.getElementById('audio').src !== window.src0")
        self.page.wait_for_timeout(300)
        self.assertEqual(self.page.evaluate(rate), 1.5)                         # la piste suivante, même vitesse
        self.page.locator("#abar .btn.spd").focus()
        self.press("Enter", wait=300)
        self.press("ArrowUp", "ArrowUp", "Enter", wait=200)                      # à la télécommande : deux crans plus haut, 1×
        self.assertEqual(self.page.evaluate(rate), 1)
        self.assertEqual(self.page.inner_text("#abar .btn.spd"), "1×")
        self.page.locator("#abar .btn.spd").click()
        self.page.locator(".veil .opt", has_text="2×").click()
        self.page.wait_for_selector(".veil", state="detached")
        self.assertEqual(self.page.evaluate(rate), 2)
        self.page.locator("#abar [aria-label='Fermer le lecteur']").click()
        self.page.wait_for_selector("#abar", state="hidden")
        card.hover()
        card.locator(".qbtn").first.click()
        self.page.wait_for_selector("#abar:not([hidden])")
        self.page.wait_for_timeout(300)
        self.assertEqual(self.page.evaluate(rate), 1)                           # une nouvelle ouverture repart à 1×
        self.assertEqual(self.page.inner_text("#abar .btn.spd"), "1×")

    def test_create_a_playlist_from_an_album_and_play_it(self):
        self.open("#/i/" + self.item("musique", "Discovery")["id"])
        self.view(".trk").first.wait_for()
        self.view(".actions .btn", has_text="Playlist").click()
        self.page.locator(".veil .opt", has_text="Nouvelle playlist").click()
        self.page.fill(".menu.prompt input", "Soirée")
        self.page.keyboard.press("Enter")
        self.page.wait_for_selector("#toast.on, #toast:not(:empty)")
        lists = self.api("/api/playlists")["playlists"]
        self.assertEqual([(p["name"], p["count"]) for p in lists], [("Soirée", 3)])
        self.open("#/playlists")
        self.view(".card", has_text="Soirée").click()
        self.page.wait_for_selector(".playlist .trk")
        self.assertEqual(self.page.locator(".playlist .trk").count(), 3)
        self.view(".actions .btn", has_text="Lire").click()
        self.page.wait_for_selector("#abar:not([hidden])")
        self.assertEqual(self.page.inner_text("#abar .ti"), "One More Time")


@unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow absent")
class TestArtistPhotoCrop(UiCase):
    def two_halves(self):
        import io
        from PIL import Image

        image = Image.new("RGB", (400, 200), (220, 0, 0))
        image.paste((0, 0, 220), (200, 0, 400, 200))
        out = io.BytesIO()
        image.save(out, "PNG")
        return out.getvalue()

    def test_the_chosen_photo_is_cropped_in_the_frame_then_saved_as_webp(self):
        from PIL import Image

        artist = self.item("musique", "Discovery")["artist_id"]
        home = Path(self.tmp) / "srv" / "Musique" / "Daft Punk" / "artist.webp"
        self.addCleanup(home.unlink, True)
        self.open(f"#/artist/musique/{artist}")
        self.view(".actions .btn", has_text="Tout lire").wait_for()
        self.assertEqual(self.view(".actions .btn", has_text="Recadrer").count(), 0)           # pas de photo, rien à recadrer
        self.page.set_input_files("input[type=file]", files={"name": "daft.png", "mimeType": "image/png", "buffer": self.two_halves()})
        self.page.wait_for_selector(".menu.crop .crop-stage")
        valider = self.page.locator(".menu.crop .btn", has_text="Valider")
        self.page.wait_for_function("!document.querySelector('.menu.crop .btn.primary').disabled")
        box = self.page.locator(".crop-stage").bounding_box()
        self.page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        self.page.mouse.down()
        self.page.mouse.move(box["x"] + box["width"] / 2 - 400, box["y"] + box["height"] / 2, steps=5)       # on pousse l'image à gauche : la moitié bleue est dans le cadre
        self.page.mouse.up()
        valider.click()
        self.page.wait_for_selector(".menu.crop", state="detached")
        self.until(home.exists)
        with Image.open(home) as stored:
            self.assertEqual(stored.format, "WEBP")
            self.assertEqual(stored.size[0], stored.size[1])                                       # carrée, comme la vignette
            self.assertLessEqual(stored.size[0], 200)                                              # le cadre ne couvre que la hauteur : 200 px au plus
            self.assertTrue(stored.convert("RGB").getpixel((stored.width // 2, stored.height // 2))[2] > 150)
        self.view(".actions .btn", has_text="Recadrer").wait_for()
        self.view(".actions .btn", has_text="Recadrer").click()                                    # la photo gardée se recadre encore
        self.page.wait_for_function("!document.querySelector('.menu.crop .btn.primary').disabled")
        self.page.locator(".menu.crop input[type=range]").fill("100")                              # zoom maximal
        self.page.locator(".menu.crop .btn", has_text="Valider").click()
        self.page.wait_for_selector(".menu.crop", state="detached")
        self.until(lambda: Image.open(home).size[0] < 100)
        self.view(".actions .btn", has_text="Recadrer").click()
        self.page.locator(".menu.crop .btn", has_text="Annuler").click()                           # annuler ne touche à rien
        self.page.wait_for_selector(".menu.crop", state="detached")


class TestClickableGenres(UiCase):
    """Chaque genre d'une fiche (film, album, artiste) ouvre sa bibliothèque filtrée sur ce genre ; Retour revient à la fiche.
    « Sans Etiquette » porte 62 genres : avec ceux d'Inception, la bibliothèque des films en a plus de 60, et « Zéro & Un » (un accent, une esperluette, le dernier par nom) n'est pas des 60 du menu."""

    RARE = "Zéro & Un"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        db = cls.run_.hub.db
        films = {row["title"]: row["id"] for row in db.query("SELECT id, title FROM items WHERE lib='films'")}
        db.update_item_meta(films["Inception"], genres=["Science-Fiction", "Action", cls.RARE])
        db.update_item_meta(films["Sans Etiquette"], genres=[f"Genre {n:03d}" for n in range(62)])

    def genre_button(self):
        return self.view(".tools .flt").first

    def arrive(self, lib, genre):
        """Attend la bibliothèque `lib` filtrée sur `genre` : l'adresse, le bouton « Genre » et les cartes."""
        self.shown(f"#/l/{lib}?genre=" + urllib.parse.quote(genre, safe=""))
        expect(self.genre_button()).to_contain_text(genre)
        self.view(".grid .card").first.wait_for()
        return self.view(".grid .card").evaluate_all("els => els.map(e => e.title)")

    def film_sheet(self, title="Inception"):
        self.open("#/i/" + self.item("films", title)["id"])
        self.view(".info .genres a").first.wait_for()

    def test_the_genres_of_a_film_are_links_on_the_same_line_and_one_opens_the_filtered_library(self):
        self.film_sheet()
        self.assertEqual(self.view(".info .genres").inner_text(), f"Science-Fiction, Action, {self.RARE}")       # la ligne garde son aspect, séparateurs compris
        self.assertEqual(self.view(".info .genres a.f").all_inner_texts(), ["Science-Fiction", "Action", self.RARE])
        self.view(".info .genres a", has_text="Action").click()
        titles = self.arrive("films", "Action")
        self.assertIn("Inception", titles)
        self.assertNotIn("Sans Etiquette", titles)

    def test_a_rare_genre_with_an_ampersand_and_an_accent_stays_filtered(self):
        self.assertNotIn(self.RARE, [g[0] for g in self.api("/api/library/films")["genres"]])         # hors des 60 du menu sans demande
        self.film_sheet()
        self.view(".info .genres a", has_text=self.RARE).click()
        self.assertEqual(self.arrive("films", self.RARE), ["Inception"])

    def test_the_genre_of_an_album_opens_the_music_in_the_view_of_the_account(self):
        for view, card in (("albums", "Discovery"), ("artists", "Daft Punk")):
            with self.subTest(view=view):
                self.api("/api/me/settings", {"music_view": view})
                self.addCleanup(lambda: self.api("/api/me/settings", {"music_view": "albums"}))
                self.page.goto("about:blank")                       # une autre ancre de la même page ne la recharge pas : les réglages du compte seraient ceux d'avant
                self.open("#/i/" + self.item("musique", "Discovery")["id"])
                self.view(".info .genres a", has_text="Electronic").click()
                self.assertIn(card, self.arrive("musique", "Electronic"))

    def test_the_genre_of_an_artist_opens_the_music_filtered(self):
        artist = self.api("/api/item/" + self.item("musique", "Discovery")["id"])["artist_id"]
        self.open(f"#/artist/musique/{artist}")
        self.view(".info .genres a", has_text="Electronic").click()
        self.assertIn("Discovery", self.arrive("musique", "Electronic"))

    def test_enter_on_a_genre_opens_it_and_back_returns_to_the_sheet(self):
        self.film_sheet()
        sheet = self.page.url
        self.view(".info .genres a", has_text="Science-Fiction").focus()
        self.page.keyboard.press("Enter")
        self.assertEqual(self.arrive("films", "Science-Fiction"), ["Inception"])
        self.page.keyboard.press("Escape")
        self.page.wait_for_url(sheet)
        self.page.wait_for_function("document.activeElement && document.activeElement.getAttribute('data-key') === 'genre-Science-Fiction'")      # le focus retrouve le genre choisi

    def test_on_a_tv_the_arrows_go_from_genre_to_genre_and_up_and_down_around_the_line(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.film_sheet()
        focused = lambda: self.page.evaluate("document.activeElement.textContent.trim()")
        self.page.wait_for_function("document.activeElement && document.activeElement.classList.contains('primary')")
        self.press("ArrowUp")
        self.assertEqual(focused(), "Christopher Nolan")
        self.press("ArrowUp")
        self.assertEqual(focused(), "Science-Fiction")
        self.press("ArrowRight")
        self.assertEqual(focused(), "Action")
        self.press("ArrowRight")
        self.assertEqual(focused(), self.RARE)
        self.press("ArrowLeft", "ArrowLeft")
        self.assertEqual(focused(), "Science-Fiction")
        self.press("ArrowDown")
        self.assertEqual(focused(), "Christopher Nolan")
        self.press("ArrowDown")
        self.assertTrue(self.page.evaluate("document.activeElement.classList.contains('primary')"))


class TestArtistSheetGenres(UiCase):
    """La ligne des genres de la fiche d'un artiste ne porte que des genres : la description courte de MusicBrainz va avec les faits."""

    def setUp(self):
        super().setUp()
        db = self.run_.hub.db
        self.artist, undo = give_artist_a_sheet(db)
        self.addCleanup(undo)
        sheet = db.kv_get(f"artist:{ARTIST_MBID}")
        db.kv_set(f"artist:{ARTIST_MBID}", {**sheet, "info": {**sheet["info"], "disambiguation": "duo électro français"}})

    def test_the_genre_line_holds_only_genres_and_the_disambiguation_joins_the_facts(self):
        self.open(f"#/artist/musique/{self.artist}")
        self.view(".info .genres").wait_for()
        self.assertEqual(self.view(".info .genres").inner_text(), "Electronic")
        self.assertIn("duo électro français", self.view(".info p.meta").first.inner_text())


class TestArtistLinks(UiCase):
    """La section « Liens » de la fiche d'un artiste : l'administrateur retire et ajoute des liens ; une télé et un compte ordinaire ne font que les lire."""

    def setUp(self):
        super().setUp()
        self.artist, undo = give_artist_a_sheet(self.run_.hub.db)
        self.addCleanup(undo)

    def open_sheet(self):
        self.open(f"#/artist/musique/{self.artist}")
        self.view(".links-out a").first.wait_for()

    def shown(self):
        return self.view(".links-out a").all_inner_texts()

    def kept(self):
        return [link["url"] for link in self.api(f"/api/artist/musique/{self.artist}")["info"]["links"]]

    def toast(self, text):
        """Attend le message, puis l'efface : le suivant ne se confond pas avec lui."""
        self.page.locator("#toast.on", has_text=text).wait_for()
        self.page.evaluate("document.getElementById('toast').classList.remove('on')")

    def ask_to_add(self, url):
        self.view(".links-out .btn", has_text="Ajouter un lien").click()
        self.page.locator(".menu.prompt input").fill(url)
        self.page.locator(".menu.prompt .btn.primary").click()

    def remove_first(self):
        self.view(".links-out .linkx").first.click()
        self.page.locator(".menu.confirm .btn.danger", has_text="Retirer le lien").click()

    def forgive_refusals(self):
        """Chromium journalise chaque réponse 400 : ici, elles sont voulues."""
        self.errors[:] = [e for e in self.errors if "status of 400" not in e]

    def test_the_administrator_gets_a_cross_per_link_and_a_button_to_add_one(self):
        self.open_sheet()
        self.assertEqual(self.shown(), ["Site officiel", "Wikipédia", "MusicBrainz"])
        self.assertEqual(self.view(".links-out .linkx").count(), 3)
        self.assertEqual(self.view(".links-out .linkx").first.get_attribute("aria-label"), "Retirer le lien « Site officiel »")
        self.view(".links-out .btn", has_text="Ajouter un lien").wait_for()

    def test_a_link_is_removed_after_a_confirmation_without_reloading_the_page(self):
        self.open_sheet()
        self.page.evaluate("window.sameDocument = true")
        self.view(".links-out .linkx").first.click()
        self.page.locator(".menu.confirm .btn", has_text="Annuler").click()              # refuser ne retire rien
        self.page.wait_for_selector(".menu", state="detached")
        self.assertEqual(self.shown(), ["Site officiel", "Wikipédia", "MusicBrainz"])
        self.remove_first()
        self.until(lambda: self.shown() == ["Wikipédia", "MusicBrainz"])
        self.toast("Lien retiré")
        self.assertEqual(self.view(".links-out .linkx").count(), 2)
        self.assertTrue(self.page.evaluate("window.sameDocument"))
        self.assertEqual(self.kept(), [WIKIPEDIA, MUSICBRAINZ])

    def test_a_valid_address_is_added_and_appears_at_once(self):
        self.open_sheet()
        self.page.evaluate("window.sameDocument = true")
        self.ask_to_add("https://www.facebook.com/daftpunk")
        self.until(lambda: "Facebook" in self.shown())
        self.toast("Lien ajouté")
        link = self.view(".links-out a", has_text="Facebook")
        self.assertEqual((link.get_attribute("href"), link.get_attribute("rel"), link.get_attribute("target")), ("https://www.facebook.com/daftpunk", "noopener noreferrer", "_blank"))
        self.assertEqual(self.shown(), ["Site officiel", "Facebook", "Wikipédia", "MusicBrainz"])
        self.assertEqual(self.view(".links-out .linkx").count(), 4)
        self.assertTrue(self.page.evaluate("window.sameDocument"))
        self.assertIn("https://www.facebook.com/daftpunk", self.kept())

    def test_an_address_that_is_not_a_web_link_shows_the_error_of_the_server_and_adds_nothing(self):
        self.open_sheet()
        for bad in ("javascript:alert(1)", "ftp://example.org/fichier"):
            self.ask_to_add(bad)
            self.toast("l'adresse doit être un lien web (http:// ou https://)")
            self.assertEqual(self.shown(), ["Site officiel", "Wikipédia", "MusicBrainz"], bad)
        self.assertEqual(self.kept(), [OFFICIAL, WIKIPEDIA, MUSICBRAINZ])
        self.assertIsNone(self.run_.hub.db.kv_get(f"artistlinks:{ARTIST_MBID}"))
        self.forgive_refusals()

    def test_an_address_that_would_run_a_script_never_gets_into_the_page(self):
        self.open_sheet()
        for bad in ("javascript:window.scriptRan=true", "JaVaScRiPt:alert(1)", "data:text/html,<script>1</script>"):
            self.ask_to_add(bad)
            self.toast("l'adresse doit être un lien web")
        self.assertEqual(self.page.locator("a[href^=javascript i], a[href^=data i]").count(), 0)
        self.assertIsNone(self.page.evaluate("window.scriptRan"))
        self.assertEqual(self.kept(), [OFFICIAL, WIKIPEDIA, MUSICBRAINZ])
        self.forgive_refusals()

    def test_the_section_stays_with_its_button_when_every_link_has_been_removed(self):
        self.open_sheet()
        for left in (2, 1, 0):
            self.remove_first()
            self.until(lambda: self.view(".links-out .linkx").count() == left)
        self.assertEqual(self.view(".links-out h2").inner_text(), "Liens")
        self.view(".links-out .btn", has_text="Ajouter un lien").wait_for()
        self.assertEqual(self.kept(), [])
        self.open(f"#/artist/musique/{self.artist}")                                    # rouverte : toujours là, sans lien
        self.view(".links-out .btn", has_text="Ajouter un lien").wait_for()
        self.assertEqual(self.view(".links-out a").count(), 0)

    def test_a_television_shows_the_links_without_a_cross_or_a_button(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.open_sheet()
        self.assertEqual(self.shown(), ["Site officiel", "Wikipédia", "MusicBrainz"])
        self.assertEqual(self.view(".links-out .linkx").count(), 0)
        self.assertEqual(self.view(".links-out .btn", has_text="Ajouter un lien").count(), 0)

    def test_a_television_shows_no_empty_section(self):
        for url in (OFFICIAL, WIKIPEDIA, MUSICBRAINZ):
            self.api(f"/api/artist/musique/{self.artist}/links/remove", {"url": url})
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.open(f"#/artist/musique/{self.artist}")
        self.view(".actions .btn", has_text="Tout lire").wait_for()
        self.assertEqual(self.view(".links-out").count(), 0)


MB_OTHER = "22222222-2222-2222-2222-222222222222"


class FakeArtistMusicBrainz:
    """MusicBrainz et Wikipédia sans réseau, pour choisir la fiche d'un artiste : la recherche rend un homonyme canadien, puis le groupe de la médiathèque."""
    SHEETS = {MB_OTHER: {"type": "Person", "area": {"name": "Canada"}, "life-span": {"begin": "1980"}, "disambiguation": "homonyme", "relations": []},
              ARTIST_MBID: {"type": "Group", "relations": []}}

    def artist(self, mbid):
        return {"id": mbid, **self.SHEETS[mbid]}

    def external(self, url):
        raise enrich.MusicBrainzError("pas d'article", 404)

    def search_artists(self, name, limit=10):
        return [{"id": MB_OTHER, "name": "Daft Punk", "type": "Person", "country": "CA", "disambiguation": "homonyme", "score": 100},
                {"id": ARTIST_MBID, "name": "Daft Punk", "type": "Group", "country": "FR", "score": 90}]


class TestArtistEditUi(UiCase):
    """L'administrateur corrige la fiche d'un artiste (« Modifier l'artiste » : nom affiché, genres, résumé, pays, années ; « Choisir la fiche MusicBrainz ») : tout vit dans la base du hub, l'identifiant de l'artiste ne change pas. Hors télé, et seulement l'administrateur."""

    def setUp(self):
        super().setUp()
        db = self.run_.hub.db
        self.artist, undo = give_artist_a_sheet(db)
        self.addCleanup(undo)
        self.addCleanup(db.kv_delete, f"artistedit:musique:{self.artist}")
        self.addCleanup(db.kv_delete, f"artist:{MB_OTHER}")

    def sheet(self):
        return self.api(f"/api/artist/musique/{self.artist}")

    def open_sheet(self):
        self.open(f"#/artist/musique/{self.artist}")
        self.view(".actions .btn.primary").wait_for()                                             # « Tout lire », quelle que soit la langue

    def open_form(self):
        self.open_sheet()
        self.view(".actions [data-key=artist-edit]").click()
        return self.shown_form()

    def field(self, form, label):
        return form.locator(".flab", has_text=label).locator("input, textarea")

    def save(self, form):
        """Enregistre et rend ce que la fenêtre a envoyé (le corps de chaque POST …/edit) : `[]` si elle s'est fermée sans rien envoyer."""
        sent = []
        self.page.on("request", lambda r: sent.append(r.post_data_json) if r.method == "POST" and r.url.endswith("/edit") else None)
        form.locator(".btns .btn.primary").click()
        expect(self.page.locator(".menu.form")).to_have_count(0)
        return sent

    def say_where_and_since(self, area="Germany", begin="2011"):
        """MusicBrainz dit de l'artiste (un groupe) son pays, en anglais comme il le donne, et son début d'activité : la fiche rend « Allemagne » et « depuis 2011 »."""
        db = self.run_.hub.db
        kept = db.kv_get(f"artist:{ARTIST_MBID}")
        kept["info"].update(area=area, begin=begin)
        db.kv_set(f"artist:{ARTIST_MBID}", kept)                    # `give_artist_a_sheet` efface la fiche à la fin du test

    def correct_everything(self):
        """Chaque champ de la fenêtre est corrigé : chacun porte son « Rétablir » (la fenêtre la plus haute)."""
        self.api(f"/api/artist/musique/{self.artist}/edit", {"name": "Les Robots", "genres": ["Electronic"], "summary": "Deux robots.", "country": "Mars", "active": "depuis toujours"})

    def admin_buttons(self):
        return self.view(".actions [data-key=artist-edit], .actions [data-key=artist-mb]")

    def test_the_name_is_corrected_and_the_sheet_the_album_cards_the_artists_view_and_its_search_show_it(self):
        self.addCleanup(lambda: self.api("/api/me/settings", {"music_view": "albums"}))
        form = self.open_form()
        expect(form).to_contain_text("Correction limitée au hub : les fichiers ne sont pas modifiés.")
        expect(self.field(form, "Nom affiché")).to_have_value("Daft Punk")
        expect(self.field(form, "Genres")).to_have_value("Electronic")
        self.field(form, "Nom affiché").fill("Les Robots")
        self.save(form)
        expect(self.view(".info h1")).to_have_text("Les Robots")
        self.assertEqual(self.sheet()["edited"], ["name"])
        self.open("#/l/musique")
        expect(self.view(".grid .card", has_text="Les Robots")).to_have_count(1)            # la carte de l'album porte le nom corrigé
        self.api("/api/me/settings", {"music_view": "artists"})
        self.open("#/l/musique")
        expect(self.view(".grid .card", has_text="Les Robots")).to_have_count(1)
        self.view("input[type=search]").fill("robots")
        expect(self.view(".grid .card")).to_have_count(1)
        self.view("input[type=search]").fill("daft")
        expect(self.view(".grid .card")).to_have_count(0)

    def test_a_field_left_as_it_was_is_not_sent(self):
        form = self.open_form()
        self.field(form, "Pays").fill("France")
        with self.page.expect_response(lambda r: r.url.endswith("/edit")) as sent:
            form.locator(".btn", has_text="Enregistrer").click()
        self.assertEqual(sent.value.request.post_data_json, {"country": "France"})
        expect(self.page.locator(".menu.form")).to_have_count(0)

    def test_restore_gives_back_the_name_of_the_files(self):
        self.api(f"/api/artist/musique/{self.artist}/edit", {"name": "Les Robots"})
        form = self.open_form()
        expect(self.field(form, "Nom affiché")).to_have_value("Les Robots")
        with self.page.expect_response(lambda r: r.url.endswith("/edit")) as sent:
            form.locator("[data-key=restore-name]").click()
        self.assertEqual(sent.value.request.post_data_json, {"name": None})
        expect(self.page.locator(".menu.form")).to_have_count(0)
        expect(self.view(".info h1")).to_have_text("Daft Punk")
        self.assertEqual(self.sheet()["edited"], [])

    def test_a_corrected_genre_the_library_does_not_have_is_not_a_link(self):
        self.api(f"/api/artist/musique/{self.artist}/edit", {"genres": ["Electronic", "Inexistant"]})
        self.open_sheet()
        expect(self.view(".info .genres")).to_have_text("Electronic, Inexistant")
        expect(self.view(".info .genres a")).to_have_text(["Electronic"])

    def test_a_summary_with_html_stays_text(self):
        text = "<b>gras</b> <img src=x onerror=\"window.pwned=1\">\nDeuxième ligne"
        self.api(f"/api/artist/musique/{self.artist}/edit", {"summary": text})
        self.open_sheet()
        summary = self.view(".info .synopsis")
        expect(summary).to_contain_text("<b>gras</b>")
        self.assertEqual(summary.locator("b, img").count(), 0)
        self.assertIsNone(self.page.evaluate("window.pwned"))
        self.assertEqual(summary.locator("a.src").count(), 0)                                    # le texte n'est plus celui de Wikipédia : pas de lien vers lui

    def test_a_musicbrainz_sheet_is_searched_chosen_then_given_up_for_the_automatic_one(self):
        with mock.patch.object(enrich, "musicbrainz", return_value=FakeArtistMusicBrainz()):
            self.open_sheet()
            self.view(".actions [data-key=artist-mb]").click()
            box = self.page.locator(".menu.picker")
            expect(box.locator(".opt")).to_have_count(2)                                         # la recherche part toute seule, sur le nom de l'artiste
            expect(box.locator(".opt").first).to_contain_text("Daft Punk")
            expect(box.locator(".opt").first).to_contain_text("homonyme · CA")
            expect(box.locator("[data-key=mb-auto]")).to_have_count(0)                              # rien n'est encore choisi : rien à quitter
            with self.page.expect_response(lambda r: r.url.endswith("/musicbrainz") and r.request.method == "POST") as sent:
                box.locator(".opt").first.click()
            self.assertEqual(sent.value.request.post_data_json, {"mbid": MB_OTHER})
            expect(self.page.locator(".menu")).to_have_count(0)
            expect(self.view(".info p.meta").first).to_contain_text("Canada")
            self.assertEqual(self.sheet()["edited"], ["mbid"])
            self.view(".actions [data-key=artist-mb]").click()
            box = self.page.locator(".menu.picker")
            expect(box.locator(".opt.on")).to_contain_text("homonyme")                            # la fiche choisie est cochée
            with self.page.expect_response(lambda r: r.url.endswith("/musicbrainz") and r.request.method == "POST") as sent:
                box.locator("[data-key=mb-auto]").click()
            self.assertEqual(sent.value.request.post_data_json, {"mbid": None})
            expect(self.page.locator(".menu")).to_have_count(0)
            expect(self.view(".info p.meta").first).not_to_contain_text("Canada")
            self.assertEqual(self.sheet()["edited"], [])

    def test_the_administrator_has_both_buttons_an_ordinary_account_and_a_television_none(self):
        self.open_sheet()
        expect(self.admin_buttons()).to_have_count(2)
        self.page.goto("about:blank")                                                             # sans quoi `open` ne change que le #, et la fiche de l'administrateur, gardée de côté, revient le temps que /api/artist réponde
        self.open("#/search")                                                                     # une page neuve : la fiche gardée de l'administrateur ne sert pas
        self.page.evaluate("Hub.session.auth = true; Hub.session.user = { id: 'x', name: 'bob', role: 'user' }; location.hash = " + json.dumps(f"#/artist/musique/{self.artist}"))
        self.view(".actions .btn", has_text="Tout lire").wait_for()
        self.assertEqual(self.admin_buttons().count(), 0)
        self.use_context(viewport={"width": 1920, "height": 1080})
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.open_sheet()
        self.assertEqual(self.admin_buttons().count(), 0)

    def test_the_country_and_years_of_musicbrainz_fill_the_form_and_are_not_frozen_by_a_new_name(self):
        self.say_where_and_since()
        form = self.open_form()
        expect(self.field(form, "Pays")).to_have_value("Allemagne")                              # le pays en français, comme la fiche
        expect(self.field(form, "Années")).to_have_value("depuis 2011")
        expect(form.locator("[data-key=restore-country], [data-key=restore-active]")).to_have_count(0)        # rien n'est corrigé : rien à rétablir
        self.field(form, "Nom affiché").fill("Les Robots")
        self.assertEqual(self.save(form), [{"name": "Les Robots"}])                              # ni `country` ni `active` : la valeur de MusicBrainz ne se fige pas
        self.assertEqual(self.sheet()["edited"], ["name"])
        self.open_sheet()
        expect(self.view(".info p.meta").first).to_contain_text("Allemagne")
        expect(self.view(".info p.meta").first).to_contain_text("depuis 2011")

    def test_a_corrected_country_and_years_fill_the_form_as_written_and_emptying_the_country_gives_back_the_one_of_musicbrainz(self):
        self.say_where_and_since()
        self.api(f"/api/artist/musique/{self.artist}/edit", {"country": "Mars", "active": "depuis 1990"})
        form = self.open_form()
        expect(self.field(form, "Pays")).to_have_value("Mars")
        expect(self.field(form, "Années")).to_have_value("depuis 1990")                            # la correction telle quelle, sans passer par la traduction
        expect(form.locator("[data-key=restore-country], [data-key=restore-active]")).to_have_count(2)
        self.field(form, "Pays").fill("")
        self.assertEqual(self.save(form), [{"country": None}])                                    # jamais une chaîne vide
        self.assertEqual(self.sheet()["edited"], ["active"])
        self.assertEqual(self.sheet()["info"]["country"], "Allemagne")
        self.open_sheet()
        expect(self.view(".info p.meta").first).to_contain_text("Allemagne")
        expect(self.view(".info p.meta").first).to_contain_text("depuis 1990")

    def test_emptying_a_field_that_was_not_corrected_sends_nothing(self):
        self.say_where_and_since()
        form = self.open_form()
        self.field(form, "Pays").fill("")
        self.field(form, "Années").fill("")
        self.assertEqual(self.save(form), [])                                                     # aucune correction `""`, la fenêtre se ferme
        self.assertEqual(self.sheet()["edited"], [])
        form = self.open_form()
        self.field(form, "Pays").fill("")
        self.field(form, "Nom affiché").fill("Les Robots")
        self.assertEqual(self.save(form), [{"name": "Les Robots"}])                              # le champ vidé n'accompagne pas ce qui a changé
        self.assertEqual(self.sheet()["info"]["country"], "Allemagne")

    def test_without_any_sheet_the_country_and_years_are_empty_and_filling_them_is_a_correction(self):
        self.run_.hub.db.kv_delete(f"artist:{ARTIST_MBID}")
        form = self.open_form()
        expect(self.field(form, "Pays")).to_have_value("")
        expect(self.field(form, "Années")).to_have_value("")
        self.field(form, "Pays").fill("France")
        self.field(form, "Années").fill("1993 – 2021")
        self.assertEqual(self.save(form), [{"country": "France", "active": "1993 – 2021"}])

    def test_the_years_of_musicbrainz_are_translated_in_the_form_a_corrected_text_is_not(self):
        self.context.add_cookies([{"name": "hub_lang", "value": "en", "url": self.base}])
        self.page.add_init_script("localStorage.setItem('hub.lang', JSON.stringify('en'))")
        self.say_where_and_since()
        form = self.open_form()
        expect(self.field(form, "Country")).to_have_value("Germany")
        expect(self.field(form, "Years active")).to_have_value("since 2011")
        self.field(form, "Displayed name").fill("Les Robots")
        self.assertEqual(self.save(form), [{"name": "Les Robots"}])                              # « since 2011 » n'est pas une correction : le texte français reste celui de la fiche
        self.api(f"/api/artist/musique/{self.artist}/edit", {"active": "depuis 1990"})
        self.page.reload()                                                                        # la fiche vue plus haut est gardée : une correction faite par l'API ne la rafraîchit pas
        form = self.open_form()
        expect(self.field(form, "Years active")).to_have_value("depuis 1990")

    def test_the_window_has_no_scrollbar_on_the_screens_where_it_fits(self):
        """Hauteur du contenu / de la fenêtre (84vh au plus), mesurée au rem par défaut, sans correction : 752/907 à 1920×1080, 669/756 à 1440×900, 669/645 à 1366×768 (défile de 24 px).
        On n'affirme rien sous 1440×900. Avec chaque champ corrigé (chacun porte son « Rétablir »), la fenêtre est plus haute : 907/907 à 1920×1080 (à 0,6 px près, trop juste pour une assertion),
        807/756 à 1440×900 et 807/645 à 1366×768 : elle y défile par sa barre."""
        for width, height in ((1920, 1080), (1440, 900)):
            with self.subTest(screen=f"{width}×{height}"):
                self.use_context(viewport={"width": width, "height": height})
                form = self.open_form()
                scroll, shown = form.evaluate("f => [f.scrollHeight, f.clientHeight]")
                self.assertLessEqual(scroll, shown)

    def test_on_a_phone_the_window_scrolls_and_every_field_stays_reachable(self):
        self.correct_everything()                                                                 # la fenêtre la plus haute
        context = self.browser.new_context(viewport={"width": 360, "height": 640}, has_touch=True)
        self.addCleanup(context.close)
        context.add_init_script("localStorage.setItem('hub.device', JSON.stringify('phone'))")
        self.page = context.new_page()
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        watch_requests(self, self.page)
        form = self.open_form()
        self.assertEqual(self.page.evaluate("document.documentElement.getAttribute('data-device')"), "phone")
        self.assertEqual(form.evaluate("f => getComputedStyle(f).overflowY"), "auto")
        scroll, shown = form.evaluate("f => [f.scrollHeight, f.clientHeight]")
        self.assertGreater(scroll, shown)                                                         # elle ne tient pas : elle défile
        self.assertLessEqual(form.evaluate("f => f.scrollWidth - f.clientWidth"), 0)             # et pas de côté
        reach = """el => {      // amené dans la fenêtre par son défilement, entier à l'écran, et c'est bien lui qu'un doigt toucherait
            el.scrollIntoView({ block: 'nearest' });
            var r = el.getBoundingClientRect(), top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
            return r.top >= 0 && r.bottom <= window.innerHeight && (el === top || el.contains(top));
        }"""
        for key, label in (("name", "Nom affiché"), ("genres", "Genres"), ("summary", "Résumé"), ("country", "Pays"), ("active", "Années")):
            with self.subTest(field=key):
                self.assertTrue(self.field(form, label).evaluate(reach))
                self.assertTrue(form.locator(f"[data-key=restore-{key}]").evaluate(reach))
        self.assertTrue(form.locator(".btns .btn.primary").evaluate(reach))

    def test_the_summary_of_this_window_has_three_lines_and_another_long_text_keeps_five(self):
        form = self.open_form()
        summary = self.field(form, "Résumé")
        self.assertEqual(summary.get_attribute("rows"), "3")
        small = summary.evaluate("t => t.clientHeight")
        form.locator(".btn", has_text="Annuler").click()
        expect(self.page.locator(".menu.form")).to_have_count(0)
        self.open("#/suggestions")
        self.view("[data-key=sg-new]").click()
        big = self.shown_form().locator("textarea")
        self.assertEqual(big.get_attribute("rows"), "5")
        self.assertGreater(big.evaluate("t => t.clientHeight"), small)                           # le minimum commun des textarea (7 rem) ne vaut que pour elle
        self.assertGreaterEqual(big.evaluate("t => t.clientHeight / parseFloat(getComputedStyle(document.documentElement).fontSize)"), 7)


class TestBooksQuickAccess(UiCase):
    def test_section_chips_filter_the_shelf(self):
        self.open("#/l/livres")
        self.view(".quick .chip").first.wait_for()
        names = self.view(".quick .chip").evaluate_all("els => els.map(e => e.getAttribute('data-section'))")
        self.assertEqual(names[0], "")
        self.assertTrue({"Manga", "Artbook", "Romans"} <= set(names), names)
        total = self.view(".grid .card").count()
        self.view(".quick .chip[data-section=Manga]").click()
        self.page.wait_for_timeout(500)
        titles = self.view(".grid .card").evaluate_all("els => els.map(e => e.title)")
        self.assertEqual(titles, ["Naruto"])
        self.assertEqual(self.view(".quick .chip.on").get_attribute("data-section"), "Manga")
        self.page.reload()                                            # le choix est retenu
        self.view(".quick .chip.on").wait_for()
        self.assertEqual(self.view(".quick .chip.on").get_attribute("data-section"), "Manga")
        self.view(".quick .chip[data-section=\"\"]").click()
        self.page.wait_for_timeout(500)
        self.assertEqual(self.view(".grid .card").count(), total)

    def test_chips_are_reachable_with_the_remote(self):
        self.open("#/l/livres")
        self.view(".quick .chip").first.wait_for()
        self.press("ArrowDown", wait=200)
        for _ in range(6):
            if self.page.evaluate("document.activeElement.classList.contains('chip')"):
                break
            self.press("ArrowUp", wait=150)
        self.assertTrue(self.page.evaluate("document.activeElement.classList.contains('chip')"))
        self.press("ArrowRight", "Enter", wait=400)
        self.assertEqual(self.view(".quick .chip.on").count(), 1)
        self.assertNotEqual(self.view(".quick .chip.on").get_attribute("data-section"), "")


class TestLogin(unittest.TestCase):
    @unittest.skipUnless(sync_playwright, "Playwright absent")
    def test_password_gate(self):
        tmp = tempfile.mkdtemp()
        try:
            run = Running(tmp, password="secret")
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{run.port}/")
                page.wait_for_selector("input[type=password]")
                page.fill("input[type=password]", "nope")
                page.keyboard.press("Enter")
                page.wait_for_selector("text=Mot de passe incorrect")
                page.fill("input[type=password]", "secret")
                page.keyboard.press("Enter")
                page.wait_for_selector("#nav .link")
                self.assertEqual(page.locator("#nav .link").count(), 4)
                browser.close()
            run.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRightsInTheUi(unittest.TestCase):
    """L'administrateur règle les droits d'un compte dans Administration > Comptes ; le compte ne voit plus la bibliothèque fermée et n'a plus le bouton de téléchargement là où il est retiré."""

    def api(self, base, path, body=None, token=""):
        headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
        req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, headers=headers)
        return json.load(urllib.request.urlopen(req))

    def sign_in(self, page, base, name, password):
        page.goto(base + "/login")
        page.fill("input[name=user]", name)
        page.fill("input[type=password]", password)
        page.keyboard.press("Enter")
        page.wait_for_selector("#nav .link", state="attached")

    @unittest.skipUnless(sync_playwright, "Playwright absent")
    def test_the_administrator_sets_the_rights_and_the_account_sees_them(self):
        tmp = tempfile.mkdtemp()
        try:
            run = Running(tmp, password="secret")
            base = f"http://127.0.0.1:{run.port}"
            token = self.api(base, "/api/token", {"password": "secret"})["token"]
            alice = self.api(base, "/api/users", {"name": "alice", "password": "motdepasse12"}, token)
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                admin = browser.new_page()
                self.sign_in(admin, base, "admin", "secret")
                admin.goto(base + "/#/admin?tab=comptes")
                admin.locator(f'[data-key="rights-{alice["id"]}"]').click()
                admin.locator(".rights").wait_for()
                size = admin.evaluate("(() => { var m = document.querySelector('.menu.rightsbox'); var r = document.querySelector('.rights .rrow'); return [m.scrollHeight, m.clientHeight, m.getBoundingClientRect().height, innerHeight, r.getBoundingClientRect().height, getComputedStyle(m).fontFamily]; })()")
                self.assertLessEqual(size[0], size[1], f"la fenêtre défile : {size}")       # la fenêtre tient sans défiler
                widths = "Array.prototype.map.call(document.querySelectorAll('.rights .chip'), function (c) { return c.getBoundingClientRect().width; })"
                before = admin.evaluate(widths)
                admin.locator('[data-key="r-download-films"]').click()                    # films : voir sans télécharger
                admin.locator('[data-key="r-view-livres"]').click()                       # livres : fermés
                self.assertTrue(admin.locator('[data-key="r-download-livres"]').is_disabled())
                self.assertTrue(admin.locator('[data-key="r-play-livres"]').is_disabled())
                admin.locator('[data-key="r-play-series"]').click()                       # séries : se voient et se téléchargent, ne se lisent pas
                self.assertEqual(admin.evaluate(widths), before)                           # coché ou non, un bouton garde la même largeur
                admin.locator(".menu .btn", has_text="Enregistrer").click()
                admin.locator(f'[data-user="{alice["id"]}"] [data-rights]', has_text="Consulter : Films").wait_for()
                self.assertIn("Télécharger : Séries", admin.locator(f'[data-rights="{alice["id"]}"]').inner_text())
                self.assertIn("Lecture : Films, Musique", admin.locator(f'[data-rights="{alice["id"]}"]').inner_text())
                self.assertEqual(admin.locator('[data-user="default"] [data-key^="rights-"]').count(), 0)       # un administrateur n'a pas de droits à régler
                saved = {u["name"]: u["rights"] for u in self.api(base, "/api/users", token=token)["users"]}["alice"]
                self.assertEqual((saved["films"], saved["series"], saved["livres"]), ({"view": True, "play": True, "download": False}, {"view": True, "play": False, "download": True},
                                                                                  {"view": False, "play": False, "download": False}))
                page = browser.new_page()
                self.sign_in(page, base, "alice", "motdepasse12")
                self.assertEqual(page.locator("#nav .link").count(), 3)                   # les livres ont disparu
                state = self.api(base, "/api/token", {"user": "alice", "password": "motdepasse12"})["token"]
                film = next(i for i in self.api(base, "/api/library/films", token=state)["items"] if i["title"] == "Inception")["id"]
                dark = next(i for i in self.api(base, "/api/library/series", token=state)["items"] if i["title"] == "Dark")["id"]
                page.goto(f"{base}/#/i/{film}")
                page.locator("#views > .view:visible .actions .btn", has_text="Marquer comme vu").wait_for()
                self.assertEqual(page.locator("#views > .view:visible .actions .btn", has_text="Télécharger").count(), 0)
                self.assertEqual(page.locator("#views > .view:visible .actions .btn.primary").count(), 1)        # films : le bouton « Lire » est là
                page.goto(f"{base}/#/i/{dark}")
                page.locator("#views > .view:visible .actions .btn", has_text="Télécharger").wait_for()          # séries : télécharger est permis...
                self.assertEqual(page.locator("#views > .view:visible .actions .btn.primary").count(), 0)        # ...lire non : pas de bouton « Lire »
                page.locator(".ep").first.click()
                page.locator("#toast", has_text="Ta lecture est fermée").wait_for()
                self.assertTrue(page.url.endswith(f"/#/i/{dark}"))                        # le lecteur ne s'est pas ouvert
                browser.close()
            run.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestActionsMenu(UiCase):
    """Le bouton « … » : voir / revoir et vu / non vu sur les films, les sagas, les séries et chaque épisode."""

    def done(self, lib, title):
        return [bool((e.get("progress") or {}).get("done")) for e in self.entries(lib, title)]

    def forget(self, lib, title):
        self.addCleanup(lambda: self.api("/api/item/" + self.item(lib, title)["id"] + "/seen", {"done": False}))

    def choose(self, label):
        self.page.locator(".menu .opt", has_text=label).click()

    def card(self, lib, title):
        self.open("#/l/" + lib)
        card = self.view(f'.card[data-key="{self.item(lib, title)["id"]}"]')
        card.wait_for()
        return card

    def test_a_film_has_its_seen_button_and_a_show_speaks_of_every_season(self):
        self.open("#/i/" + self.item("films", "Inception")["id"])
        self.view(".actions .btn", has_text="Marquer comme vu").wait_for()
        self.open("#/i/" + self.item("series", "Dark")["id"])
        self.view(".actions .btn", has_text="Marquer toutes les saisons comme vu").wait_for()
        self.assertEqual(self.view(".actions .btn", has_text="Marquer comme vu").count(), 0)

    def test_the_show_button_marks_every_season_then_none(self):
        self.forget("series", "Dark")
        self.open("#/i/" + self.item("series", "Dark")["id"])
        self.view(".actions .btn", has_text="Marquer toutes les saisons comme vu").click()
        self.until(lambda: all(self.done("series", "Dark")))
        self.view(".actions .btn", has_text="Marquer toutes les saisons non vu").click()
        self.until(lambda: not any(self.done("series", "Dark")))

    def test_an_episode_is_marked_seen_from_its_own_menu(self):
        self.forget("series", "Dark")
        self.open("#/i/" + self.item("series", "Dark")["id"])
        self.view(".epmore").first.wait_for()
        self.view(".epmore").first.click()
        self.choose("Marquer comme vu")
        self.until(lambda: sum(self.done("series", "Dark")) == 1)
        self.view(".ep .seen").first.wait_for()
        self.view(".epmore").first.click()
        self.choose("Marquer non vu")
        self.until(lambda: sum(self.done("series", "Dark")) == 0)

    def test_a_film_card_marks_the_film_seen_and_updates_its_badge(self):
        self.forget("films", "Inception")
        card = self.card("films", "Inception")
        card.locator(".qbtn").click()
        self.assertEqual(self.page.locator(".menu h3").inner_text(), "Inception")
        self.choose("Marquer comme vu")
        self.until(lambda: all(self.done("films", "Inception")))
        self.until(lambda: self.view(".card .badge.done").count() == 1)
        card.locator(".qbtn").click()
        self.choose("Marquer non vu")
        self.until(lambda: not any(self.done("films", "Inception")))

    def test_a_film_card_plays_the_film_and_a_seen_one_is_watched_again_from_the_start(self):
        self.forget("films", "Inception")
        self.card("films", "Inception").locator(".qbtn").click()
        self.choose("Voir")
        self.page.wait_for_url("**#/play/*")
        self.page.wait_for_function("() => { var c = window.Hub.current(); return !!c && c.hash.indexOf('#/play/') === 0 && c.el.style.display !== 'none'; }")      # l'adresse change avant la page : sans attendre, le retour sur la liste peut la trouver déjà affichée et ne pas la rafraîchir
        self.assertNotIn("t=0", self.page.url)
        self.api("/api/item/" + self.item("films", "Inception")["id"] + "/seen", {"done": True})
        # De retour sur la liste (sans rechargement), la grille d'avant s'affiche d'abord, puis la réponse de /api/library la remplace : on attend la pastille « vu », sinon le clic tombe sur la carte périmée, dont le menu n'offre pas « Revoir »
        card = self.card("films", "Inception")
        card.locator(".badge.done").wait_for()
        card.locator(".qbtn").click()
        self.choose("Revoir")
        self.page.wait_for_url("**#/play/*t=0")

    def test_the_context_menu_key_or_a_right_click_opens_the_same_menu(self):
        card = self.card("films", "Inception")
        card.click(button="right")
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()
        self.press("Escape", wait=300)
        card.focus()
        self.press("ContextMenu", wait=300)
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()

    def test_a_film_known_to_tmdb_offers_its_page_and_a_saga_to_join(self):
        self.card("films", "Inception").locator(".qbtn").click()
        self.page.locator(".menu .opt", has_text="Ajouter à une saga").wait_for()
        self.page.evaluate("window.open = function (url) { window.opened = url; }")
        self.choose("TMDB")
        self.until(lambda: self.page.evaluate("window.opened") == "https://www.themoviedb.org/movie/27205")

    def test_the_menu_can_add_the_film_to_a_saga(self):
        self.card("films", "Inception").locator(".qbtn").click()
        self.choose("Ajouter à une saga")
        self.assertEqual(self.page.locator(".menu h3").inner_text(), "Ajouter « Inception » à une saga")
        self.page.locator(".menu .opt", has_text="Nouvelle saga").wait_for()

    def test_a_film_unknown_to_tmdb_offers_neither(self):
        self.card("films", "Sans Etiquette").locator(".qbtn").click()
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()
        self.assertEqual(self.page.locator(".menu .opt").all_inner_texts(), ["Voir", "Marquer comme vu", "Mon avis", "Télécharger", "Infos du fichier", "Signaler un problème"])

    def test_a_show_knows_its_tmdb_page_once_enriched_and_a_saga_never_does(self):
        item = self.item("series", "Dark")
        self.run_.hub.db.update_item_meta(item["id"], meta={"tmdb": 70523})
        self.addCleanup(self.run_.hub.db.update_item_meta, item["id"], meta={"tmdb": None})
        self.card("series", "Dark").locator(".qbtn").click()
        self.page.evaluate("window.open = function (url) { window.opened = url; }")
        self.choose("TMDB")
        self.until(lambda: self.page.evaluate("window.opened") == "https://www.themoviedb.org/tv/70523")
        self.open("#/l/films")
        self.view(".grid .card.saga .qbtn").first.click()
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()
        self.assertEqual(self.page.locator(".menu .opt").all_inner_texts(), ["Voir", "Marquer comme vu"])

    def test_a_show_card_marks_every_season(self):
        self.forget("series", "Dark")
        self.card("series", "Dark").locator(".qbtn").click()
        self.choose("Marquer toutes les saisons comme vu")
        self.until(lambda: all(self.done("series", "Dark")))

    def test_a_saga_card_marks_every_film_of_the_saga(self):
        titles = ("Man of Steel", "Batman v Superman")
        for title in titles:
            self.forget("films", title)
        self.open("#/l/films")
        saga = self.view(".grid .card.saga").first
        saga.wait_for()
        saga.locator(".qbtn").click()
        self.assertEqual(self.page.locator(".menu h3").inner_text(), "Saga DCEU")
        self.choose("Marquer comme vu")
        self.until(lambda: all(all(self.done("films", title)) for title in titles))
        self.until(lambda: self.view(".grid .card.saga .badge.done").count() == 1)


class TestFileInfo(UiCase):
    """« Infos du fichier » dans les menus « … » (film, épisode, piste, tome, et « Infos des fichiers » pour une série ou un album) : une fenêtre en lecture seule, le détail lu par GET /api/entry/<id> pour un fichier,
    le nombre de fichiers et le poids total (somme des `size` de GET /api/item/<id>, sans requête par fichier) pour plusieurs. Ce qui manque est omis."""

    GIB = 2 ** 30

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        db = cls.run_.hub.db
        rows = {(r["title"], r["season"], r["number"]) if r["title"] in ("Dark", "Vidéo Série") else (r["title"], None, None): r for r in db.query(
            "SELECT i.title, e.season, e.number, e.id, e.rel, e.item_id FROM entries e JOIN items i ON i.id = e.item_id")}
        cls.rows = rows
        db.execute("UPDATE entries SET probe=NULL WHERE kind='video'")                  # rien de sondé, sauf ce qui suit (la tâche du démarrage a sondé ce qu'elle a pu)
        film = rows[("Direct", None, None)]["id"]
        db.set_probe(film, {"container": "mkv", "duration": 9300.0, "bitrate": 22_400_000, "size": 1,
                            "video": {"codec": "hevc", "profile": "", "width": 3840, "height": 1600, "fps": 23.976, "depth": 10, "pix_fmt": "yuv420p10le", "hdr": True, "bitrate": 0},
                            "audio": [{"index": 0, "codec": "eac3", "channels": 6, "lang": "fre", "title": "", "default": True, "commentary": False},
                                      {"index": 1, "codec": "truehd", "channels": 8, "lang": "eng", "title": "", "default": False, "commentary": False}],
                            "subs": [{"index": 0, "codec": "subrip", "lang": "fra", "title": "", "forced": True, "default": False, "text": True},
                                     {"index": 1, "codec": "subrip", "lang": "fra", "title": "", "forced": False, "default": False, "text": True},
                                     {"index": 2, "codec": "subrip", "lang": "eng", "title": "", "forced": False, "default": False, "text": True}]})
        db.execute("UPDATE entries SET size=?, duration=? WHERE id=?", (int(24.3 * cls.GIB), 9300, film))
        db.execute("UPDATE entries SET size=?, duration=? WHERE id=?", (int(1.5 * cls.GIB), 5400, rows[("Long", None, None)]["id"]))
        for key, gib in ((("Dark", 1, 1), 1), (("Dark", 1, 2), 2), (("Dark", 2, 1), 0.5)):
            db.execute("UPDATE entries SET size=?, duration=? WHERE id=?", (int(gib * cls.GIB), 3000, rows[key]["id"]))
        cls.tracks = db.query("SELECT e.id, e.rel FROM entries e JOIN items i ON i.id = e.item_id WHERE i.title='Discovery' ORDER BY e.number")
        for track in cls.tracks:
            db.execute("UPDATE entries SET size=?, duration=? WHERE id=?", (10 * 2 ** 20, 300, track["id"]))

    def window(self):
        """Les lignes de la fenêtre, une fois ouverte."""
        box = self.page.locator(".menu.confirm.fileinfo")
        box.wait_for()
        return box.locator(".lead").all_inner_texts()

    def pick(self, label):
        self.page.locator(".menu .opt", has_text=label).click()

    def card_menu(self, lib, title):
        self.open("#/l/" + lib)
        card = self.view(f'.card[data-key="{self.item(lib, title)["id"]}"]')
        card.wait_for()
        card.locator(".qbtn").last.click()

    def episode_menu(self, key):
        self.open("#/i/" + self.rows[key]["item_id"])
        self.view(f".epmore[data-key='m{self.rows[key]['id']}']").click()

    def test_a_probed_film_lists_its_size_picture_sound_and_subtitles(self):
        self.card_menu("films", "Direct")
        self.pick("Infos du fichier")
        self.assertEqual(self.window(), ["Direct (2022).mkv", "Taille : 24,3 Go", "Format : MKV · 2 h 35 · 22,4 Mb/s", "Image : HEVC 10 bits · 3840 × 1600 · 23,976 i/s · HDR",
                                         "Son : Français E-AC-3 5.1 · Anglais TrueHD 7.1", "Sous-titres : Français (forcés) · Français · Anglais"])
        self.assertEqual(self.page.locator(".menu h3").inner_text(), "Infos du fichier")

    def test_a_film_that_is_not_probed_shows_its_name_size_format_and_length_only(self):
        self.card_menu("films", "Long")
        self.pick("Infos du fichier")
        self.assertEqual(self.window(), ["Long (2023).mkv", "Taille : 1,5 Go", "Format : MKV · 1 h 30"])

    def test_a_show_and_an_album_give_the_file_count_and_the_total_size_without_one_request_per_file(self):
        asked = []
        self.page.on("request", lambda r: asked.append(r.url))
        self.card_menu("series", "Dark")
        self.pick("Infos des fichiers")
        self.assertEqual(self.window(), ["Dark", "3 fichiers · 3,5 Go"])
        self.assertEqual(self.page.locator(".menu h3").inner_text(), "Infos des fichiers")
        self.page.keyboard.press("Escape")
        self.card_menu("musique", "Discovery")
        self.pick("Infos des fichiers")
        self.assertEqual(self.window(), ["Discovery", f"{len(self.tracks)} fichiers · {10 * len(self.tracks)} Mo"])
        self.assertEqual([u for u in asked if "/api/entry/" in u and "/seen" not in u], [])

    def test_a_track_shows_its_average_bitrate_and_a_saga_has_no_such_option(self):
        self.open("#/i/" + self.item("musique", "Discovery")["id"])
        self.view(f".trkmore[data-key='m{self.tracks[0]['id']}']").click()
        self.pick("Infos du fichier")
        self.assertEqual(self.window(), [self.tracks[0]["rel"].replace("\\", "/").rsplit("/", 1)[-1], "Taille : 10 Mo", "Format : FLAC · 5 min · 280 kb/s"])
        self.page.keyboard.press("Escape")
        self.open("#/l/films")
        self.view(".grid .card.saga .qbtn").first.click()
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()
        self.assertNotIn("Infos du fichier", " ".join(self.page.locator(".menu .opt").all_inner_texts()))

    def test_an_episode_and_a_book_volume_open_the_same_window(self):
        self.episode_menu(("Dark", 1, 2))
        self.pick("Infos du fichier")
        self.assertEqual(self.window()[:3], ["02 - Suite.mkv", "Taille : 2 Go", "Format : MKV · 50 min"])
        self.page.keyboard.press("Escape")
        self.open("#/i/" + self.item("livres", "Naruto")["id"])
        self.view(".volumes .qbtn").first.click()
        self.pick("Infos du fichier")
        lines = self.window()
        self.assertEqual((lines[0], lines[-1]), ("Tome 01.cbz", "Format : CBZ"))

    def test_a_blurred_episode_is_named_by_its_number_and_never_by_its_file(self):
        self.api("/api/me/settings", {"hide_spoilers": "all"})
        self.addCleanup(self.api, "/api/me/settings", {"hide_spoilers": "show"})
        self.episode_menu(("Dark", 1, 1))
        self.pick("Infos du fichier")
        lines = self.window()
        self.assertEqual(lines[0], "S1 · E1")
        self.assertNotIn("Pilote", " ".join(lines) + self.page.locator(".menu.fileinfo").inner_text())

    def test_a_server_error_gives_the_usual_message_and_no_window(self):
        self.page.route("**/api/entry/*", lambda route: route.fulfill(status=404, content_type="application/json", body='{"error": "fichier inconnu"}') if route.request.method == "GET" else route.continue_())
        self.card_menu("films", "Direct")
        self.pick("Infos du fichier")
        expect(self.page.locator("#toast")).to_have_text("fichier inconnu")
        self.assertEqual(self.page.locator(".menu").count(), 0)

    def test_a_late_answer_does_not_open_over_another_page(self):
        held = []
        self.page.route("**/api/entry/*", lambda route: held.append(route) if route.request.method == "GET" else route.continue_())
        self.card_menu("films", "Direct")
        with self.page.expect_request("**/api/entry/*"):
            self.pick("Infos du fichier")
        self.open("#/l/series")
        with self.page.expect_response("**/api/entry/*"):
            held[0].continue_()
        self.page.wait_for_timeout(300)
        self.assertEqual(self.page.locator(".menu").count(), 0)

    def test_the_window_opens_and_closes_with_the_keyboard_and_gives_the_focus_back(self):
        self.episode_menu(("Dark", 1, 2))
        self.page.locator(".menu .opt", has_text="Infos du fichier").focus()
        self.press("Enter", wait=300)
        self.window()
        self.assertEqual(self.page.evaluate("document.activeElement.closest('.menu') && document.activeElement.closest('.menu').classList.contains('fileinfo')"), True)
        self.assertEqual(self.focused(), "Annuler")
        self.press("ArrowLeft", wait=200)
        self.assertEqual(self.focused(), "Compris")
        self.press("Enter", wait=300)
        self.assertEqual(self.page.locator(".menu").count(), 0)
        self.assertIn("epmore", self.page.evaluate("document.activeElement.className"))
        self.episode_menu(("Dark", 1, 2))
        self.page.locator(".menu .opt", has_text="Infos du fichier").click()
        self.window()
        self.press("Escape", wait=300)
        self.assertEqual(self.page.locator(".menu").count(), 0)

    def test_what_the_server_does_not_know_is_left_out_and_a_long_name_wraps_on_a_phone(self):
        self.use_context(viewport={"width": 360, "height": 740}, has_touch=True, is_mobile=True)
        long_name = "Une.Tres.Longue.Version.Du.Film.Sans.Aucune.Espace.Dans.Le.Nom.2160p.HDR.x265.REMUX-GROUPE" * 2 + ".mkv"
        answer = {"id": "x", "item": "y", "kind": "video", "name": long_name, "size": 0, "duration": 0, "format": "mkv", "container": "mkv", "bitrate": 0,
                  "video": {"codec": "h264", "profile": "", "width": 0, "height": 0, "fps": 0, "depth": 8, "pix_fmt": "", "hdr": False, "bitrate": 0},
                  "audio": [{"index": 0, "codec": "aac", "channels": 0, "lang": "und", "title": "", "default": True, "commentary": False}, {"index": 1, "codec": "", "channels": 2, "lang": "", "title": "", "default": False, "commentary": True},
                            {"index": 2, "codec": "dts", "channels": 3, "lang": "", "title": "", "default": False, "commentary": False}],
                  "subs": [{"index": 0, "codec": "subrip", "lang": "und", "title": "", "forced": False, "default": False, "text": True}]}
        self.page.route("**/api/entry/*", lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(answer)) if route.request.method == "GET" else route.continue_())
        self.card_menu("films", "Direct")
        self.pick("Infos du fichier")
        lines = self.window()
        self.assertEqual(lines, [long_name, "Format : MKV", "Image : H.264", "Son : AAC · 2.0 (commentaires) · DTS 3 canaux"])          # ni « 0 », ni « und », ni ligne vide
        box = self.page.locator(".menu.fileinfo")
        self.assertTrue(box.evaluate("el => el.scrollWidth <= el.clientWidth && Array.prototype.every.call(el.querySelectorAll('.lead'), p => p.getBoundingClientRect().right <= el.getBoundingClientRect().right)"))

    def test_a_film_sheet_has_the_button_and_the_focus_comes_back_to_it(self):
        self.open("#/i/" + self.item("films", "Direct")["id"])
        button = self.view(".actions .btn[data-key='info']")
        button.wait_for()
        self.assertEqual(button.inner_text(), "Infos du fichier")
        button.focus()
        self.press("Enter", wait=300)
        self.assertEqual(self.window()[:3], ["Direct (2022).mkv", "Taille : 24,3 Go", "Format : MKV · 2 h 35 · 22,4 Mb/s"])
        self.press("Escape", wait=300)
        self.assertEqual(self.page.locator(".menu").count(), 0)
        self.assertEqual(self.page.evaluate("document.activeElement.getAttribute('data-key')"), "info")

    def test_a_film_in_several_files_gives_their_count_and_total_size_from_its_sheet(self):
        id_ = self.item("films", "Direct")["id"]

        def two_files(route):
            body = route.fetch().json()
            body["entries"] = [dict(body["entries"][0], size=self.GIB), dict(body["entries"][0], size=2 * self.GIB)]
            route.fulfill(response=route.fetch(), body=json.dumps(body))
        self.page.route(f"**/api/item/{id_}", two_files)
        self.open("#/i/" + id_)
        self.view(".actions .btn[data-key='info']", has_text="Infos des fichiers").click()
        self.assertEqual(self.window(), ["Direct", "2 fichiers · 3 Go"])

    def test_a_show_an_album_and_a_book_sheet_have_no_such_button(self):
        for lib, title in (("series", "Dark"), ("musique", "Discovery"), ("livres", "Naruto")):
            self.open("#/i/" + self.item(lib, title)["id"])
            self.view(".actions .btn[data-key='report']").wait_for()
            self.assertEqual(self.view(".actions .btn[data-key='info']").count(), 0, title)

    def test_the_window_is_in_english(self):
        self.context.add_cookies([{"name": "hub_lang", "value": "en", "url": self.base}])
        self.page.add_init_script("localStorage.setItem('hub.lang', JSON.stringify('en'))")
        self.card_menu("films", "Direct")
        self.pick("File info")
        self.assertEqual(self.window(), ["Direct (2022).mkv", "Size: 24.3 GB", "Format: MKV · 2 h 35 · 22.4 Mb/s", "Video: HEVC 10-bit · 3840 × 1600 · 23.976 fps · HDR",
                                         "Audio: French E-AC-3 5.1 · English TrueHD 7.1", "Subtitles: French (forced) · French · English"])
        self.assertEqual(self.page.locator(".menu .btns .primary").inner_text(), "Got it")
        self.page.keyboard.press("Escape")
        self.card_menu("series", "Dark")
        self.pick("Files info")
        self.assertEqual(self.window(), ["Dark", "3 files · 3.5 GB"])
        self.assertEqual(self.page.evaluate("Hub.missing"), [])


class TestPersonalRating(UiCase):
    """« Mon avis » : J'aime / Bof / Je n'aime pas, posé depuis la fiche ou depuis le menu « … » d'une carte, montré par une pastille sur l'affiche (elle prend la place de la coche « Vu », jamais celle de l'avancement),
    et rangé dans le tri « Mon avis ». Films et séries seulement. Aucune attente à l'aveugle : on attend la réponse de la route ou l'état de la pastille."""

    def setUp(self):
        super().setUp()
        self.addCleanup(self.reset)

    def reset(self):
        for lib, title in (("films", "Inception"), ("films", "Sans Etiquette"), ("series", "Dark")):
            ident = self.item(lib, title)["id"]
            self.api(f"/api/item/{ident}/rating", {"rating": None})
            self.api(f"/api/item/{ident}/seen", {"done": False})

    def close_menu(self):
        self.page.keyboard.press("Escape")
        expect(self.page.locator(".menu")).to_have_count(0)

    def posted(self, ident):
        """Attend la réponse de la route de l'avis de cet élément : `with self.posted(id) as sent: <geste>`, puis `sent.value.status`."""
        return self.page.expect_response(lambda r: r.url.endswith(f"/api/item/{ident}/rating") and r.request.method == "POST")

    def card(self, lib, title):
        self.open("#/l/" + lib)
        card = self.view(f'.card[data-key="{self.item(lib, title)["id"]}"]')
        card.wait_for()
        return card

    def rating_menu(self, card):
        """Ouvre « … » puis « Mon avis » : la fenêtre des avis."""
        card.locator(".qbtn").click()
        self.page.locator(".menu .opt", has_text="Mon avis").click()
        self.page.wait_for_function("() => document.querySelectorAll('.menu').length === 1 && document.querySelector('.menu h3').textContent === 'Mon avis'")

    def pick(self, label):
        return self.page.locator(".menu .opt").filter(has=self.page.locator(".lbl", has_text=re.compile(f"^{label}$")))

    def rate_from_menu(self, card, ident, label):
        self.rating_menu(card)
        with self.posted(ident) as sent:
            self.pick(label).click()
        self.assertEqual(sent.value.status, 200)

    def test_a_film_is_rated_from_its_page_changed_and_cleared_by_clicking_it_again(self):
        film = self.item("films", "Inception")["id"]
        self.open("#/i/" + film)
        row = self.view(".myrating")
        row.wait_for()
        self.assertEqual(row.locator(".btn").all_inner_texts(), ["J’aime", "Bof", "Je n’aime pas"])
        expect(row.locator('[aria-pressed="true"]')).to_have_count(0)
        expect(row.locator('[data-key="rate-clear"]')).to_have_count(0)
        with self.posted(film) as sent:
            row.locator('[data-key="rate-up"]').click()
        self.assertEqual(sent.value.status, 200)
        expect(row.locator('[data-key="rate-up"]')).to_have_attribute("aria-pressed", "true")
        expect(row.locator('[data-key="rate-up"]')).to_be_focused()
        self.assertEqual(self.api("/api/item/" + film)["rating"], "up")
        with self.posted(film):
            row.locator('[data-key="rate-mid"]').click()
        expect(row.locator('[data-key="rate-mid"]')).to_have_attribute("aria-pressed", "true")
        expect(row.locator('[data-key="rate-up"]')).to_have_attribute("aria-pressed", "false")
        self.assertEqual(self.api("/api/item/" + film)["rating"], "mid")
        with self.posted(film):
            row.locator('[data-key="rate-mid"]').click()                      # l'avis déjà choisi : un second clic l'efface
        expect(row.locator('[aria-pressed="true"]')).to_have_count(0)
        expect(row.locator('[data-key="rate-clear"]')).to_have_count(0)
        self.assertNotIn("rating", self.api("/api/item/" + film))

    def test_the_clear_button_removes_the_rating_and_the_focus_stays_among_the_rating_buttons(self):
        film = self.item("films", "Inception")["id"]
        self.api(f"/api/item/{film}/rating", {"rating": "down"})
        self.open("#/i/" + film)
        row = self.view(".myrating")
        expect(row.locator('[data-key="rate-down"]')).to_have_attribute("aria-pressed", "true")
        with self.posted(film):
            row.locator('[data-key="rate-clear"]').click()
        expect(row.locator('[aria-pressed="true"]')).to_have_count(0)
        expect(row.locator('[data-key="rate-down"]')).to_be_focused()         # « Effacer » a disparu : le focus reste sur le bouton de l'avis qu'on vient de retirer
        self.assertNotIn("rating", self.api("/api/item/" + film))

    def test_the_rating_buttons_are_reached_with_the_arrow_keys_and_pressed_with_enter(self):
        film = self.item("films", "Inception")["id"]
        self.open("#/i/" + film)
        row = self.view(".myrating")
        row.locator('[data-key="rate-up"]').focus()
        self.page.keyboard.press("ArrowRight")
        expect(row.locator('[data-key="rate-mid"]')).to_be_focused()
        with self.posted(film) as sent:
            self.page.keyboard.press("Enter")
        self.assertEqual(sent.value.status, 200)
        expect(row.locator('[data-key="rate-mid"]')).to_have_attribute("aria-pressed", "true")

    def test_a_show_is_rated_from_its_page_too(self):
        dark = self.item("series", "Dark")["id"]
        self.open("#/i/" + dark)
        with self.posted(dark):
            self.view(".myrating").locator('[data-key="rate-down"]').click()
        expect(self.view(".myrating").locator('[data-key="rate-down"]')).to_have_attribute("aria-pressed", "true")
        self.assertEqual(self.api("/api/item/" + dark)["rating"], "down")

    def test_the_rating_replaces_the_seen_tick_on_the_poster_and_the_tick_comes_back_when_it_is_cleared(self):
        film = self.item("films", "Inception")["id"]
        self.api(f"/api/item/{film}/seen", {"done": True})
        card = self.card("films", "Inception")
        expect(card.locator(".badge.done")).to_have_count(1)
        expect(card.locator(".badge.mine")).to_have_count(0)
        self.rate_from_menu(card, film, "J’aime")
        expect(card.locator(".badge.mine")).to_have_count(1)
        expect(card.locator(".badge.done")).to_have_count(0)
        expect(card.locator(".badge")).to_have_count(1)
        self.rating_menu(card)
        with self.posted(film):
            self.pick("Effacer").click()
        expect(card.locator(".badge.mine")).to_have_count(0)
        expect(card.locator(".badge.done")).to_have_count(1)

    def test_a_film_that_was_not_seen_shows_only_its_rating(self):
        film = self.item("films", "Inception")["id"]
        card = self.card("films", "Inception")
        expect(card.locator(".badge")).to_have_count(0)
        self.rate_from_menu(card, film, "Bof")
        expect(card.locator(".badge")).to_have_count(1)
        expect(card.locator(".badge.mine[data-rating='mid']")).to_have_count(1)

    def test_the_progress_counter_of_a_show_in_progress_is_never_hidden_by_the_rating(self):
        dark = self.item("series", "Dark")["id"]
        self.api(f"/api/entry/{self.entries('series', 'Dark')[0]['id']}/seen", {"done": True})
        card = self.card("series", "Dark")
        counter = card.locator(".badge:not(.mine):not(.done)")
        expect(counter).to_have_text(re.compile(r"^1/\d+$"))
        self.rate_from_menu(card, dark, "J’aime")
        expect(card.locator(".badge.mine")).to_have_count(1)
        expect(counter).to_have_text(re.compile(r"^1/\d+$"))                         # toujours là, sous l'avis
        box = "el => ({top: el.offsetTop, bottom: el.offsetTop + el.offsetHeight, width: el.offsetWidth})"           # la mise en page, pas le rectangle à l'écran : l'affiche grossit au survol, par une transition
        rate, count = card.locator(".badge.mine").evaluate(box), counter.evaluate(box)
        self.assertLessEqual(rate["bottom"], count["top"], "l'avancement passe sous l'avis, sans le recouvrir")
        self.assertGreater(count["width"], 0)

    def test_a_show_seen_to_the_end_gets_its_rating_in_place_of_the_tick(self):
        dark = self.item("series", "Dark")["id"]
        self.api(f"/api/item/{dark}/seen", {"done": True})
        card = self.card("series", "Dark")
        expect(card.locator(".badge.done")).to_have_count(1)
        self.rate_from_menu(card, dark, "Je n’aime pas")
        expect(card.locator(".badge.mine[data-rating='down']")).to_have_count(1)
        expect(card.locator(".badge")).to_have_count(1)

    def test_the_badge_says_the_rating_in_words_and_is_a_mark_not_a_button(self):
        film = self.item("films", "Inception")["id"]
        card = self.card("films", "Inception")
        for label, value in (("J’aime", "up"), ("Bof", "mid"), ("Je n’aime pas", "down")):
            self.rate_from_menu(card, film, label)
            badge = card.locator(".badge.mine")
            expect(badge).to_have_attribute("aria-label", label)
            expect(badge).to_have_attribute("title", label)
            expect(badge).to_have_attribute("data-rating", value)
        mark = badge.evaluate("el => ({tag: el.tagName, tabindex: el.getAttribute('tabindex'), focusable: el.matches('.f, a, button, [tabindex]'), role: el.getAttribute('role'), pointer: getComputedStyle(el).pointerEvents})")
        self.assertEqual(mark, {"tag": "SPAN", "tabindex": None, "focusable": False, "role": "img", "pointer": "none"})

    def test_the_three_icons_have_three_different_shapes(self):
        film = self.item("films", "Inception")["id"]
        card = self.card("films", "Inception")
        shapes = []
        for label in ("J’aime", "Bof", "Je n’aime pas"):
            self.rate_from_menu(card, film, label)
            expect(card.locator(".badge.mine")).to_have_attribute("aria-label", label)
            shapes.append(card.locator(".badge.mine svg path").get_attribute("d"))
        self.assertEqual(len(set(shapes)), 3)
        self.assertTrue(all(shapes))

    def test_the_card_menu_offers_my_rating_marks_the_current_one_and_clears_it(self):
        film = self.item("films", "Inception")["id"]
        card = self.card("films", "Inception")
        card.locator(".qbtn").click()
        mine = self.page.locator(".menu .opt", has_text="Mon avis")
        expect(mine.locator(".det")).to_have_count(0)                              # pas d'avis : rien à dire
        mine.click()
        self.page.wait_for_function("() => document.querySelectorAll('.menu').length === 1 && document.querySelector('.menu h3').textContent === 'Mon avis'")
        self.assertEqual(self.page.locator(".menu .opt .lbl").all_inner_texts(), ["J’aime", "Bof", "Je n’aime pas", "Effacer"])
        self.assertTrue(self.pick("Effacer").is_disabled())                        # rien à effacer
        expect(self.page.locator(".menu .opt.on")).to_have_count(0)
        with self.posted(film):
            self.pick("Bof").click()
        expect(card.locator(".badge.mine")).to_have_attribute("aria-label", "Bof")
        self.assertEqual(self.api("/api/item/" + film)["rating"], "mid")
        card.locator(".qbtn").click()
        expect(self.page.locator(".menu .opt", has_text="Mon avis").locator(".det")).to_have_text("Bof")
        self.page.locator(".menu .opt", has_text="Mon avis").click()
        self.page.wait_for_function("() => document.querySelectorAll('.menu').length === 1 && document.querySelector('.menu h3').textContent === 'Mon avis'")
        expect(self.page.locator(".menu .opt.on .lbl")).to_have_text("Bof")         # l'avis actuel est marqué
        self.assertFalse(self.pick("Effacer").is_disabled())
        with self.posted(film):
            self.pick("Effacer").click()
        expect(card.locator(".badge.mine")).to_have_count(0)
        self.assertNotIn("rating", self.api("/api/item/" + film))

    def test_a_show_card_menu_rates_the_whole_show(self):
        dark = self.item("series", "Dark")["id"]
        card = self.card("series", "Dark")
        self.rate_from_menu(card, dark, "J’aime")
        expect(card.locator(".badge.mine[data-rating='up']")).to_have_count(1)
        self.assertEqual(self.api("/api/item/" + dark)["rating"], "up")

    def test_a_refused_rating_shows_the_error_and_the_icon_does_not_change(self):
        film = self.item("films", "Inception")["id"]
        self.api(f"/api/item/{film}/rating", {"rating": "up"})
        card = self.card("films", "Inception")
        expect(card.locator(".badge.mine")).to_have_attribute("aria-label", "J’aime")
        self.page.route("**/api/item/*/rating", lambda route: route.fulfill(status=400, content_type="application/json", body=json.dumps({"error": "cette bibliothèque ne se note pas"})))
        self.rating_menu(card)
        with self.posted(film) as sent:
            self.pick("Bof").click()
        self.assertEqual(sent.value.status, 400)
        expect(self.page.locator("#toast")).to_have_text("cette bibliothèque ne se note pas")
        self.errors[:] = [e for e in self.errors if "status of 400" not in e]                     # le navigateur journalise la réponse refusée : c'est voulu ici
        expect(card.locator(".badge.mine")).to_have_attribute("aria-label", "J’aime")
        self.assertEqual(self.api("/api/item/" + film)["rating"], "up")

    def test_a_refused_rating_from_the_page_shows_the_error_and_keeps_the_buttons(self):
        film = self.item("films", "Inception")["id"]
        self.open("#/i/" + film)
        row = self.view(".myrating")
        row.wait_for()
        self.page.route("**/api/item/*/rating", lambda route: route.fulfill(status=404, content_type="application/json", body=json.dumps({"error": "élément inconnu"})))
        with self.posted(film):
            row.locator('[data-key="rate-up"]').click()
        expect(self.page.locator("#toast")).to_have_text("élément inconnu")
        expect(row.locator('[aria-pressed="true"]')).to_have_count(0)

    def test_the_list_behind_the_page_shows_the_rating_when_one_comes_back(self):
        film = self.item("films", "Inception")["id"]
        card = self.card("films", "Inception")
        card.click()
        self.shown("#/i/" + film)
        with self.posted(film):
            self.view(".myrating").locator('[data-key="rate-up"]').click()
        expect(self.view(".myrating").locator('[data-key="rate-up"]')).to_have_attribute("aria-pressed", "true")
        self.page.go_back()
        self.shown("#/l/films")
        expect(self.view(f'.card[data-key="{film}"] .badge.mine')).to_have_attribute("aria-label", "J’aime")

    def test_the_cards_of_the_film_inside_its_sagas_show_its_rating_too(self):
        film = self.item("films", "Man of Steel")["id"]
        self.addCleanup(self.api, f"/api/item/{film}/rating", {"rating": None})
        self.open("#/i/" + film)
        with self.posted(film):
            self.view(".myrating").locator('[data-key="rate-mid"]').click()
        expect(self.view(".sagabox .card.now .badge.mine[data-rating=mid]")).to_have_count(1)          # sa propre carte dans la saga de sa fiche

    def test_a_music_album_a_book_a_saga_and_an_episode_have_no_rating_entry(self):
        self.open("#/l/musique")
        self.view(".grid .card .qbtn").last.click()
        self.page.locator(".menu .opt").first.wait_for()
        self.assertNotIn("Mon avis", self.page.locator(".menu .opt .lbl").all_inner_texts())
        self.close_menu()
        self.open("#/l/livres")
        self.view(".grid .card").first.wait_for()
        self.assertEqual(self.view(".grid .card .qbtn").count(), 0)                  # les livres n'ont pas de menu « … »
        self.assertEqual(self.view(".grid .card .badge.mine").count(), 0)
        self.open("#/l/films")
        self.view(".grid .card.saga .qbtn").first.click()
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()
        self.assertNotIn("Mon avis", self.page.locator(".menu .opt .lbl").all_inner_texts())
        self.close_menu()
        self.open("#/i/" + self.item("series", "Dark")["id"])
        self.view(".epmore").first.click()
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()
        self.assertNotIn("Mon avis", self.page.locator(".menu .opt .lbl").all_inner_texts())

    def test_the_page_of_an_album_a_book_and_the_card_of_a_saga_have_no_rating(self):
        for lib, title in (("musique", "Discovery"), ("livres", "Naruto")):
            with self.subTest(title=title):
                self.open("#/i/" + self.item(lib, title)["id"])
                self.view(".hero h1").wait_for()
                self.assertEqual(self.view(".myrating").count(), 0)
        self.open("#/l/films")
        self.view(".grid .card.saga").first.wait_for()
        self.assertEqual(self.view(".grid .card.saga .badge.mine").count(), 0)

    def test_the_sort_by_my_rating_puts_the_liked_first_and_the_disliked_last(self):
        liked, disliked = self.item("films", "Sans Etiquette")["id"], self.item("films", "Inception")["id"]
        self.api(f"/api/item/{liked}/rating", {"rating": "up"})
        self.api(f"/api/item/{disliked}/rating", {"rating": "down"})
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        flt = self.view(".tools .btn.flt")
        flt.nth(1).click()
        with self.page.expect_response(lambda r: "/api/library/films" in r.url and "sort=my-rating" in r.url) as sent:
            self.page.locator(".veil .opt", has_text="Mon avis").click()
        self.assertEqual(sent.value.status, 200)
        expect(flt.nth(1)).to_have_text("Tri : Mon avis")
        wanted = [i["title"] for i in self.api("/api/library/films?sort=my-rating&sagas=1&limit=240")["items"]]
        self.assertEqual((wanted[0], wanted[-1]), ("Sans Etiquette", "Inception"))
        expect(self.view(".grid .card .t")).to_have_text(wanted)
        self.assertEqual(self.view(".grid .card .badge.mine").evaluate_all("els => els.map(e => e.getAttribute('aria-label'))"), ["J’aime", "Je n’aime pas"])

    def test_the_sort_by_my_rating_is_offered_for_films_and_shows_only(self):
        self.open("#/l/series")
        self.view(".grid .card").first.wait_for()
        self.view(".tools .btn.flt").nth(1).click()
        expect(self.page.locator(".veil .opt", has_text="Mon avis")).to_have_count(1)
        self.close_menu()
        self.open("#/l/livres")
        self.view(".grid .card").first.wait_for()
        self.view(".tools .btn.flt").nth(1).click()
        self.page.wait_for_selector(".veil .opt")
        expect(self.page.locator(".veil .opt", has_text="Mon avis")).to_have_count(0)


class TestPersonalRatingIsPrivate(unittest.TestCase):
    """L'avis est celui d'un compte : un autre compte, devant les mêmes films, n'en voit ni la pastille ni le bouton enfoncé."""

    def api(self, base, path, body=None, token=""):
        headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
        req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, headers=headers)
        return json.load(urllib.request.urlopen(req))

    def sign_in(self, page, base, name, password):
        page.goto(base + "/login")
        page.fill("input[name=user]", name)
        page.fill("input[type=password]", password)
        page.keyboard.press("Enter")
        page.wait_for_selector("#nav .link", state="attached")

    @unittest.skipUnless(sync_playwright, "Playwright absent")
    def test_an_account_does_not_see_the_rating_of_another(self):
        tmp = tempfile.mkdtemp()
        try:
            run = Running(tmp, password="secret")
            base = f"http://127.0.0.1:{run.port}"
            admin = self.api(base, "/api/token", {"password": "secret"})["token"]
            for name in ("alice", "bob"):
                self.api(base, "/api/users", {"name": name, "password": "motdepasse12"}, admin)
            token = {name: self.api(base, "/api/token", {"user": name, "password": "motdepasse12"})["token"] for name in ("alice", "bob")}
            film = next(i for i in self.api(base, "/api/library/films", token=token["alice"])["items"] if i["title"] == "Inception")["id"]
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                mine, other = browser.new_page(), browser.new_page()
                self.sign_in(mine, base, "alice", "motdepasse12")
                self.sign_in(other, base, "bob", "motdepasse12")
                mine.goto(f"{base}/#/i/{film}")
                row = mine.locator("#views > .view:visible .myrating")
                with mine.expect_response(lambda r: r.url.endswith(f"/api/item/{film}/rating") and r.request.method == "POST") as sent:
                    row.locator('[data-key="rate-up"]').click()
                self.assertEqual(sent.value.status, 200)
                expect(row.locator('[data-key="rate-up"]')).to_have_attribute("aria-pressed", "true")
                mine.goto(f"{base}/#/l/films")
                expect(mine.locator(f'#views > .view:visible .card[data-key="{film}"] .badge.mine')).to_have_attribute("aria-label", "J’aime")
                other.goto(f"{base}/#/l/films")
                card = other.locator(f'#views > .view:visible .card[data-key="{film}"]')
                expect(card).to_be_visible()
                expect(card.locator(".badge.mine")).to_have_count(0)                  # la même carte, chez Bob : aucune pastille
                other.goto(f"{base}/#/i/{film}")
                row = other.locator("#views > .view:visible .myrating")
                expect(row.locator(".btn").first).to_be_visible()
                expect(row.locator('[aria-pressed="true"]')).to_have_count(0)
                expect(row.locator('[data-key="rate-clear"]')).to_have_count(0)
                self.assertNotIn("rating", self.api(base, "/api/item/" + film, token=token["bob"]))
                self.assertEqual(self.api(base, "/api/item/" + film, token=token["alice"])["rating"], "up")
                browser.close()
            run.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestDownloads(UiCase):
    """Télécharger : toujours un fichier à la fois, jamais de zip ; une saison, une série ou un album sont des téléchargements enchaînés."""

    def watch(self):
        names = []
        self.page.on("download", lambda d: names.append(d.suggested_filename))
        return names

    def settled(self, names, expected):
        self.until(lambda: len(names) >= expected, tries=400)        # une file : chaque fichier attend que le serveur ait fini d'envoyer le précédent
        self.page.wait_for_timeout(1800)               # rien de plus que prévu n'arrive ensuite
        self.assertEqual(len(names), expected, names)
        return sorted(names)

    def choose(self, label):
        self.page.locator(".menu .opt", has_text=label).click()

    def count(self, lib, title):
        return len(self.entries(lib, title))

    def test_a_film_card_downloads_the_file(self):
        names = self.watch()
        self.open("#/l/films")
        card = self.view(f'.card[data-key="{self.item("films", "Inception")["id"]}"]')
        card.wait_for()
        card.locator(".qbtn").click()
        self.choose("Télécharger")
        self.assertEqual(self.settled(names, 1), ["Inception (2010).mkv"])

    def test_a_film_page_has_a_download_button(self):
        names = self.watch()
        self.open("#/i/" + self.item("films", "Inception")["id"])
        self.view(".actions .btn", has_text="Télécharger").click()
        self.assertEqual(self.settled(names, 1), ["Inception (2010).mkv"])

    def test_a_show_downloads_one_season_or_all_of_them(self):
        names = self.watch()
        self.open("#/i/" + self.item("series", "Dark")["id"])
        self.view(".actions .btn", has_text="Télécharger").click()
        self.choose("Saison 1")
        self.assertEqual(self.settled(names, 2), ["01 - Pilote.mkv", "02 - Suite.mkv"])
        del names[:]
        self.view(".actions .btn", has_text="Télécharger").click()
        self.choose("Toute la série")
        self.assertEqual(len(self.settled(names, 3)), 3)

    def test_an_episode_has_its_own_download(self):
        names = self.watch()
        self.open("#/i/" + self.item("series", "Dark")["id"])
        self.view(".epmore").first.click()
        self.choose("Télécharger")
        self.assertEqual(self.settled(names, 1), ["01 - Pilote.mkv"])

    def test_a_show_card_downloads_every_episode(self):
        names = self.watch()
        self.open("#/l/series")
        card = self.view(f'.card[data-key="{self.item("series", "Dark")["id"]}"]')
        card.wait_for()
        card.locator(".qbtn").click()
        self.choose("Télécharger")
        self.assertEqual(len(self.settled(names, self.count("series", "Dark"))), 3)

    def test_an_album_downloads_its_tracks_and_a_track_its_own_file(self):
        names = self.watch()
        tracks = self.count("musique", "Discovery")
        self.open("#/i/" + self.item("musique", "Discovery")["id"])
        self.view(".trk").first.wait_for()
        self.view(".actions .btn", has_text="Télécharger").click()
        self.assertEqual(len(self.settled(names, tracks)), tracks)
        del names[:]
        self.view(".trkmore").first.click()
        self.choose("Télécharger")
        self.assertEqual(len(self.settled(names, 1)), 1)

    def test_a_book_series_downloads_its_volumes_and_a_volume_its_own_file(self):
        names = self.watch()
        volumes = self.count("livres", "Naruto")
        self.open("#/i/" + self.item("livres", "Naruto")["id"])
        self.view(".volumes .card").first.wait_for()
        self.view(".actions .btn", has_text="Télécharger").click()
        self.assertEqual(len(self.settled(names, volumes)), volumes)
        del names[:]
        self.view(".volumes .card .qbtn").first.click()
        self.choose("Télécharger")
        self.assertEqual(len(self.settled(names, 1)), 1)

    def test_the_download_is_a_whole_file_with_its_ranges_and_never_counts_as_a_conversion(self):
        entry = self.entries("films", "Inception")[0]["id"]
        req = urllib.request.Request(self.base + f"/media/{entry}/file?download=1", headers={"Range": "bytes=0-9"})
        reply = urllib.request.urlopen(req)
        self.assertEqual(reply.status, 206)
        self.assertIn("attachment", reply.headers["Content-Disposition"])
        self.assertEqual(self.api("/api/state")["streams"], 0)

    def test_a_television_is_not_offered_downloads(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.open("#/i/" + self.item("films", "Inception")["id"])
        self.view(".actions").wait_for()
        self.assertEqual(self.view(".actions .btn", has_text="Télécharger").count(), 0)
        self.open("#/l/films")
        card = self.view(f'.card[data-key="{self.item("films", "Inception")["id"]}"]')
        card.wait_for()
        card.click(button="right")
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()
        self.assertEqual(self.page.locator(".menu .opt", has_text="Télécharger").count(), 0)


class TestOpenInVlc(UiCase):
    """« Ouvrir dans VLC » (PC seulement) : le navigateur fabrique un .m3u8 avec l'adresse absolue du fichier (`POST /api/play/<id>/vlc`), la reprise du compte et un titre sur une seule ligne, et le télécharge sans repasser par le serveur."""

    def vlc_entry(self, lib="films", title="Direct", number=0):
        return self.entries(lib, title)[number]["id"]

    def progress(self, entry, position, duration=60):
        self.api("/api/progress", {"entry": entry, "position": position, "duration": duration})
        self.addCleanup(lambda: self.api("/api/entry/" + entry + "/seen", {"done": False}))

    def film_page(self, title="Direct"):
        self.open("#/i/" + self.item("films", title)["id"])
        self.view(".actions .btn.primary").wait_for()

    def vlc_button(self):
        return self.view(".actions .btn", has_text="Ouvrir dans VLC")

    def downloaded(self, click):
        """Le fichier que `click` fait télécharger : (nom, lignes)."""
        with self.page.expect_download() as info:
            click()
        return info.value.suggested_filename, Path(info.value.path()).read_bytes().decode("utf-8").splitlines()

    def trapped(self, title, resume=0):
        """Le serveur répond avec ce `title` (il ne le nettoie pas : c'est au navigateur de le faire)."""
        body = {"url": "/media/abc123/file?token=u.abc123.9999999999." + "a" * 64, "title": title, "resume": resume}
        self.page.route("**/api/play/*/vlc", lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(body)))

    def test_the_film_page_has_the_button_on_a_pc_and_on_no_other_device(self):
        self.film_page()
        expect(self.vlc_button()).to_have_count(1)
        for device in ("phone", "tablet", "tv"):
            self.page.evaluate(f"localStorage.setItem('hub.device', JSON.stringify('{device}'))")
            self.page.reload()
            self.view(".actions .btn.primary").wait_for()
            self.assertEqual(self.page.evaluate("document.documentElement.getAttribute('data-device')"), device)
            expect(self.vlc_button()).to_have_count(0)

    def test_the_button_downloads_a_playlist_of_the_whole_file_from_the_start(self):
        entry = self.vlc_entry()
        title = self.api(f"/api/play/{entry}/vlc", {})["title"]
        self.film_page()
        name, lines = self.downloaded(self.vlc_button().click)
        self.assertEqual(name, f"{title}.m3u8")
        self.assertEqual(lines, ["#EXTM3U", f"#EXTINF:-1,{title}", f"{self.base}/media/{entry}/file"])          # serveur ouvert : pas de jeton ; pas de reprise : pas de start-time

    def test_a_saved_position_is_the_start_time(self):
        entry = self.vlc_entry()
        self.progress(entry, 40)
        self.film_page()
        title = self.api(f"/api/play/{entry}/vlc", {})["title"]
        _, lines = self.downloaded(self.vlc_button().click)
        self.assertEqual(lines, ["#EXTM3U", f"#EXTINF:-1,{title}", "#EXTVLCOPT:start-time=40", f"{self.base}/media/{entry}/file"])

    def test_a_show_opens_the_file_that_play_would_open(self):
        first, second = self.vlc_entry("series", "Vidéo Série", 0), self.vlc_entry("series", "Vidéo Série", 1)
        self.api("/api/entry/" + first + "/seen", {"done": True})
        self.addCleanup(lambda: self.api("/api/entry/" + first + "/seen", {"done": False}))
        self.open("#/i/" + self.item("series", "Vidéo Série")["id"])
        self.view(".actions .btn.primary", has_text="Lire").wait_for()
        _, lines = self.downloaded(self.vlc_button().click)
        self.assertEqual(lines[-1], f"{self.base}/media/{second}/file")            # le premier épisode est vu : « Lire » ouvre le deuxième
        self.assertIn("Vidéo Série", lines[1])
        self.assertEqual([line for line in lines if line.startswith("#EXTVLCOPT")], [])

    def test_a_title_with_line_breaks_never_adds_a_line_to_the_file(self):
        self.trapped("Film\n#EXTVLCOPT:start-time=999\r\n#EXTINF:-1,Autre\u0085\u2028fin\x00\x1b", resume=12)
        self.film_page()
        name, lines = self.downloaded(self.vlc_button().click)
        self.assertEqual(len(lines), 4, lines)                                                                       # EXTM3U, EXTINF, start-time, adresse : rien de plus
        self.assertTrue(lines[1].startswith("#EXTINF:-1,Film "), lines[1])
        self.assertEqual([line for line in lines if line.startswith("#EXTVLCOPT")], ["#EXTVLCOPT:start-time=12"])
        self.assertEqual(lines[3], f"{self.base}/media/abc123/file?token=u.abc123.9999999999." + "a" * 64)
        self.assertFalse(re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", lines[1]))
        self.assertEqual(name, "Film #EXTVLCOPT start-time=999 #EXTINF -1,Autre fin.m3u8")

    def test_the_file_name_has_no_character_windows_forbids_and_the_title_is_bounded(self):
        self.trapped('A<B>:"C"/D\\E|F?G*' + "x" * 400)
        self.film_page()
        name, lines = self.downloaded(self.vlc_button().click)
        self.assertTrue(name.endswith(".m3u8"))
        self.assertFalse(re.search(r'[<>:"/\\|?*]', name), name)
        self.assertLessEqual(len(lines[1]), len("#EXTINF:-1,") + 200)
        self.assertLessEqual(len(name), 120)

    def test_a_title_that_is_only_control_characters_still_gives_a_file(self):
        self.trapped("\n\r\t")
        self.film_page()
        name, lines = self.downloaded(self.vlc_button().click)
        self.assertEqual(name, "media_hub.m3u8")
        self.assertEqual(lines[1], "#EXTINF:-1,")

    def test_an_episode_menu_offers_it_on_a_pc_only(self):
        second = self.vlc_entry("series", "Dark", 1)
        self.progress(second, 30, 3000)
        self.open("#/i/" + self.item("series", "Dark")["id"])
        self.view(".epmore").nth(1).click()
        _, lines = self.downloaded(self.page.locator(".menu .opt", has_text="Ouvrir dans VLC").click)
        self.assertEqual(lines[-2:], ["#EXTVLCOPT:start-time=30", f"{self.base}/media/{second}/file"])
        self.page.evaluate("localStorage.setItem('hub.device', JSON.stringify('tablet'))")
        self.page.reload()
        self.view(".epmore").first.click()
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()
        expect(self.page.locator(".menu .opt", has_text="Ouvrir dans VLC")).to_have_count(0)

    def test_a_book_volume_is_not_offered_to_vlc(self):
        self.open("#/i/" + self.item("livres", "Naruto")["id"])
        self.view(".volumes .card .qbtn").first.click()
        self.page.locator(".menu .opt", has_text="Marquer comme vu").wait_for()
        expect(self.page.locator(".menu .opt", has_text="Ouvrir dans VLC")).to_have_count(0)

    def test_the_first_download_says_what_to_do_and_the_next_ones_do_not(self):
        self.film_page()
        self.downloaded(self.vlc_button().click)
        expect(self.page.locator("#toast")).to_have_text("Ouvre le fichier téléchargé : VLC lit la vidéo directement.")
        self.page.evaluate("document.getElementById('toast').textContent = ''")
        self.downloaded(self.vlc_button().click)
        self.page.wait_for_timeout(300)
        expect(self.page.locator("#toast")).to_have_text("")

    def test_a_refusal_of_the_server_is_shown_and_nothing_is_downloaded(self):
        self.page.route("**/api/play/*/vlc", lambda route: route.fulfill(status=403, content_type="application/json", body=json.dumps({"error": "lecture non autorisée"})))
        names = []
        self.page.on("download", lambda d: names.append(d.suggested_filename))
        self.film_page()
        self.vlc_button().click()
        expect(self.page.locator("#toast")).to_have_text("lecture non autorisée")
        self.page.wait_for_timeout(300)
        self.assertEqual(names, [])
        self.page.evaluate("document.getElementById('toast').textContent = ''")
        self.vlc_button().click()                                      # le bouton reste utilisable après une erreur
        expect(self.page.locator("#toast")).to_have_text("lecture non autorisée")
        self.errors[:] = [e for e in self.errors if "403" not in e]      # le navigateur note les deux refus attendus


class TestDownloadQueue(UiCase):
    """Plusieurs fichiers forment une file : un seul lien à la fois, le suivant quand le serveur a tout envoyé (`GET /api/downloads`).
    Dans la plupart des tests, la réponse de `/api/downloads` est tenue par le test (`self.states`) et l'horloge de la page aussi (`page.clock`) : chaque étape s'attend par un état, sans délai."""

    POLL = 3000                 # au-delà de l'intervalle d'interrogation de la page (2 à 3 s)

    def setUp(self):
        super().setUp()
        self.states = {}                                                    # dl -> réponse voulue ; `unknown` sinon
        self.launched = []                                                  # (page, entrée, dl), dans l'ordre des liens suivis
        self.dark = self.entries("series", "Dark")

    @staticmethod
    def parse(url):
        parts = urllib.parse.urlsplit(url)
        return parts.path.split("/")[2], urllib.parse.parse_qs(parts.query).get("dl", [""])[0]

    def answer(self, route):
        ids = urllib.parse.parse_qs(urllib.parse.urlsplit(route.request.url).query).get("dl", [""])[0].split(",")
        body = {"downloads": {dl: self.states.get(dl, {"state": "unknown"}) for dl in ids if dl}}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    def set(self, index, state):
        self.states[self.launched[index][2]] = {"state": state, "bytes": 5, "size": 10}

    def drive(self, page=None):
        """L'horloge de la page à la main, ses téléchargements notés, /api/downloads tenu par le test."""
        page = page or self.page
        page.clock.install()
        page.on("download", lambda d: self.launched.append((page, *self.parse(d.url))))
        page.route("**/api/downloads?*", self.answer)
        return page

    def tick(self, page=None, times=1):
        for _ in range(times):
            (page or self.page).clock.run_for(self.POLL)

    def wait_launched(self, n, page=None):
        """Fait passer le temps de la page jusqu'au n-ième lien suivi, puis vérifie qu'il n'en est pas venu d'autre."""
        for _ in range(60):
            if len(self.launched) >= n:
                break
            self.tick(page)
            (page or self.page).wait_for_timeout(50)
        self.assertEqual(len(self.launched), n, [(e, dl) for _, e, dl in self.launched])

    def whole_show(self, page=None):
        page = page or self.page
        page.goto(self.base + "/#/i/" + self.item("series", "Dark")["id"])
        page.locator("#views > .view:visible .actions .btn", has_text="Télécharger").click()
        page.locator(".menu .opt", has_text="Toute la série").click()

    def bar(self, page=None):
        return (page or self.page).locator("#dlbar")

    def reload(self):
        self.page.reload()
        self.page.wait_for_selector("#nav .link", state="attached")

    def test_the_second_file_starts_only_after_the_first_is_done(self):
        self.drive()
        self.whole_show()
        self.wait_launched(1)
        self.assertRegex(self.launched[0][2], r"^[A-Za-z0-9]{8,32}$")
        expect(self.bar()).to_contain_text("Téléchargement 1 / 3 : " + self.dark[0]["title"])
        self.set(0, "running")
        self.tick(times=3)
        self.assertEqual(len(self.launched), 1)                            # en cours : rien d'autre ne part
        self.set(0, "done")
        self.wait_launched(2)
        expect(self.bar()).to_contain_text("Téléchargement 2 / 3 : " + self.dark[1]["title"])
        self.assertNotEqual(self.launched[0][2], self.launched[1][2])      # une tentative par fichier
        self.assertEqual([e for _, e, _ in self.launched], [self.dark[0]["id"], self.dark[1]["id"]])

    def test_the_queue_stays_visible_while_browsing(self):
        self.drive()
        self.whole_show()
        self.wait_launched(1)
        self.page.goto(self.base + "/#/l/films")
        self.view(".card").first.wait_for()
        expect(self.bar()).to_contain_text("Téléchargement 1 / 3")

    def test_an_interrupted_file_does_not_block_the_queue_and_is_in_the_summary(self):
        self.drive()
        self.whole_show()
        self.wait_launched(1)
        self.set(0, "stopped")
        self.wait_launched(2)
        self.set(1, "done")
        self.wait_launched(3)
        self.set(2, "done")
        self.tick()
        expect(self.bar()).to_contain_text("échoué")
        expect(self.bar()).to_contain_text(self.dark[0]["title"])
        self.bar().get_by_role("button", name="Réessayer ceux-là").click()
        self.wait_launched(4)
        self.assertEqual(self.launched[3][1], self.dark[0]["id"])
        self.set(3, "done")
        self.tick()
        expect(self.bar()).to_contain_text("Téléchargements finis")
        self.bar().get_by_role("button", name="Fermer").click()
        expect(self.bar()).to_be_hidden()

    def test_a_link_never_taken_pauses_the_queue_and_resume_launches_it_again(self):
        self.drive()
        self.whole_show()
        self.wait_launched(1)
        self.tick(times=11)                                                 # plus de 30 s sans que le serveur ait rien vu
        expect(self.bar()).to_contain_text("autorise")
        self.assertEqual(len(self.launched), 1)                            # la file ne continue pas à l'aveugle
        self.bar().get_by_role("button", name="Reprendre").click()
        self.wait_launched(2)
        self.assertEqual(self.launched[1][1], self.dark[0]["id"])
        self.assertNotEqual(self.launched[1][2], self.launched[0][2])
        expect(self.bar()).to_contain_text("Téléchargement 1 / 3")

    def test_a_paused_queue_goes_on_by_itself_once_the_server_sees_the_link(self):
        self.drive()
        self.whole_show()
        self.wait_launched(1)
        self.tick(times=11)
        expect(self.bar()).to_contain_text("autorise")
        self.set(0, "running")                                              # la personne a autorisé le téléchargement après coup : le fichier part
        self.tick()
        expect(self.bar()).to_contain_text("Téléchargement 1 / 3")
        self.assertEqual(len(self.launched), 1)                            # « Reprendre » n'est plus à faire : le fichier ne part pas deux fois
        self.set(0, "done")
        self.wait_launched(2)

    def test_a_reload_resumes_the_queue_without_launching_a_finished_file_again(self):
        self.drive()
        self.whole_show()
        self.wait_launched(1)
        self.set(0, "done")
        self.wait_launched(2)
        self.set(1, "running")
        self.reload()
        expect(self.bar()).to_contain_text("Téléchargement 2 / 3")
        self.tick(times=3)
        self.assertEqual(len(self.launched), 2)                            # le fichier en cours est suivi, pas relancé ; le fini ne repart pas
        self.set(1, "done")
        self.wait_launched(3)
        self.assertEqual(self.launched[2][1], self.dark[2]["id"])

    def test_after_a_reload_an_attempt_the_server_never_saw_is_launched_again(self):
        self.drive()
        self.whole_show()
        self.wait_launched(1)
        self.reload()
        self.wait_launched(2)
        self.assertEqual(self.launched[1][1], self.dark[0]["id"])

    def test_two_tabs_do_not_launch_the_same_file_twice(self):
        other = self.drive(self.context.new_page())
        self.drive()
        other.goto(self.base + "/#/")
        self.whole_show()
        self.wait_launched(1)
        self.tick(other, times=2)
        expect(self.bar(other)).to_contain_text("Téléchargement 1 / 3")      # l'autre onglet montre la file sans la mener
        self.set(0, "done")
        for _ in range(20):
            if len(self.launched) >= 2:
                break
            self.tick(other)
            self.tick()
        for _ in range(3):
            self.tick(other)
            self.tick()
        self.assertEqual([e for _, e, _ in self.launched], [self.dark[0]["id"], self.dark[1]["id"]])

    def test_stopping_the_queue_stops_everything(self):
        self.drive()
        self.whole_show()
        self.wait_launched(1)
        self.bar().get_by_role("button", name="Arrêter la file").click()
        expect(self.bar()).to_be_hidden()
        self.set(0, "done")
        self.tick(times=4)
        self.assertEqual(len(self.launched), 1)
        self.reload()
        self.tick(times=4)
        self.assertEqual(len(self.launched), 1)
        expect(self.bar()).to_be_hidden()

    def test_a_new_request_joins_the_end_of_the_queue_without_duplicates(self):
        self.drive()
        self.whole_show()
        self.wait_launched(1)
        self.page.locator("#views > .view:visible .actions .btn", has_text="Télécharger").click()
        self.page.locator(".menu .opt", has_text="Saison 1").click()      # l'épisode 2 attend déjà : pas deux fois ; l'épisode 1, en cours, revient à la fin
        expect(self.bar()).to_contain_text("Téléchargement 1 / 4")
        for n in range(1, 4):
            self.set(n - 1, "done")
            self.wait_launched(n + 1)
        self.assertEqual([e for _, e, _ in self.launched], [self.dark[0]["id"], self.dark[1]["id"], self.dark[2]["id"], self.dark[0]["id"]])

    # --- Le vrai serveur ---------------------------------------------------
    def events(self):
        """Le journal des liens suivis et des fins que la page a apprises du vrai serveur, dans l'ordre."""
        log = []
        self.page.on("download", lambda d: log.append(("launch", self.parse(d.url)[1])))

        def seen(response):
            if "/api/downloads?" in response.url and response.ok:
                slot = len(log)
                log.append(("done", ""))                                    # la place de la réponse, prise avant de lire son corps : pendant la lecture, le lien suivant est déjà noté
                done = [dl for dl, s in response.json()["downloads"].items() if s["state"] == "done"]
                log[slot] = ("done", done[0] if done else "")
        self.page.on("response", seen)
        return log

    def one_after_the_other(self, log, expected):
        expect(self.bar()).to_contain_text("Téléchargements finis", timeout=90000)
        launches = [dl for kind, dl in log if kind == "launch"]
        self.assertEqual(len(launches), expected, log)
        for previous, current in zip(launches, launches[1:]):
            self.assertLess(log.index(("done", previous)), log.index(("launch", current)), log)

    def test_a_show_of_three_episodes_goes_one_after_the_other_on_the_real_server(self):
        log = self.events()
        self.whole_show()
        self.one_after_the_other(log, 3)

    def test_an_album_goes_one_after_the_other_on_the_real_server(self):
        log = self.events()
        self.open("#/i/" + self.item("musique", "Discovery")["id"])
        self.view(".trk").first.wait_for()
        self.view(".actions .btn", has_text="Télécharger").click()
        self.one_after_the_other(log, len(self.entries("musique", "Discovery")))

    def test_a_single_episode_is_one_link_without_a_visible_queue(self):
        log = self.events()
        self.open("#/i/" + self.item("series", "Dark")["id"])
        self.view(".epmore").first.click()
        self.page.locator(".menu .opt", has_text="Télécharger").click()
        expect(self.page.locator("#toast")).to_have_text("Téléchargement lancé")
        self.until(lambda: ("done", next((dl for kind, dl in log if kind == "launch"), "")) in log, tries=300)      # le suivi silencieux a vu la fin
        expect(self.bar()).to_be_hidden()
        self.assertEqual(len([1 for kind, _ in log if kind == "launch"]), 1)


class TestPosters(UiCase):
    """Changer l'affiche d'un film ou d'une série : l'image reste dans HUB_DATA, la médiathèque n'est pas touchée."""

    def served(self, item):
        return urllib.request.urlopen(self.base + "/img/item/" + item["id"]).read()

    def reset_later(self, item):
        """L'affiche choisie ne se retire pas depuis l'interface : le test la retire lui-même pour que les suivants retrouvent l'original."""
        def forget():
            images, key = self.run_.hub.images, "poster:" + item["id"]
            name = images.db.kv_get(key)
            images.db.kv_delete(key)
            path = images._poster_file(name)
            for _ in range(50):
                try:
                    return path.unlink(missing_ok=True) if path else None
                except PermissionError:                  # Windows : le serveur lit encore le fichier pour la page qui vient de se recharger
                    time.sleep(0.1)
            if path:
                path.unlink(missing_ok=True)
        self.addCleanup(forget)

    def send(self, payload):
        with self.page.expect_file_chooser() as chooser:
            self.view(".actions .btn", has_text="Changer l’affiche").click()
        chooser.value.set_files(payload)

    CHOSEN = b"\xff\xd8\xff\xe0affiche choisie"

    def chosen(self):
        return {"name": "affiche.jpg", "mimeType": "image/jpeg", "buffer": self.CHOSEN}

    def test_the_poster_is_replaced_and_there_is_no_way_back_to_the_original(self):
        item = self.item("films", "Inception")
        self.reset_later(item)
        original = self.served(item)
        self.open("#/i/" + item["id"])
        self.view(".actions .btn", has_text="Changer l’affiche").wait_for()
        self.send(self.chosen())
        self.until(lambda: self.served(item) == self.CHOSEN)
        self.assertNotEqual(self.served(item), original)
        self.assertNotIn("poster_custom", self.api("/api/item/" + item["id"]))
        self.open("#/i/" + item["id"])
        self.view(".actions .btn", has_text="Changer l’affiche").wait_for()
        self.assertEqual(self.view(".actions .btn", has_text="Affiche d’origine").count(), 0)

    @unittest.skipUnless(images.Image is not None and images.can_webp(""), "Pillow sans WebP")
    def test_a_webp_poster_is_kept_as_a_jpeg(self):
        item = self.item("films", "Inception")
        self.reset_later(item)
        buffer = io.BytesIO()
        images.Image.new("RGB", (30, 20), "red").save(buffer, "WEBP")
        self.open("#/i/" + item["id"])
        self.view(".actions .btn", has_text="Changer l’affiche").wait_for()
        self.send({"name": "affiche.webp", "mimeType": "image/webp", "buffer": buffer.getvalue()})
        self.until(lambda: images.sniff(self.served(item)) == "image/jpeg" and self.served(item)[:2] == bytes([255, 216]))
        self.assertEqual(images.sniff(self.served(item)), "image/jpeg")

    def test_a_show_has_the_same_buttons(self):
        item = self.item("series", "Dark")
        self.reset_later(item)
        self.open("#/i/" + item["id"])
        self.view(".actions .btn", has_text="Changer l’affiche").wait_for()
        self.send(self.chosen())
        self.until(lambda: self.served(item) == self.CHOSEN)

    def test_a_file_that_is_not_an_image_is_refused_with_a_message(self):
        item = self.item("films", "Inception")
        self.reset_later(item)
        self.open("#/i/" + item["id"])
        self.view(".actions .btn", has_text="Changer l’affiche").wait_for()
        self.send({"name": "notes.txt", "mimeType": "text/plain", "buffer": b"du texte"})
        self.page.locator("#toast.on", has_text="pas une image").wait_for()
        self.assertNotEqual(self.served(item), b"du texte")
        del self.errors[:]                      # le navigateur note la réponse 415, attendue ici

    def test_a_television_has_no_poster_button(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.open("#/i/" + self.item("films", "Inception")["id"])
        self.view(".actions .btn").first.wait_for()
        self.assertEqual(self.view(".actions .btn", has_text="Changer l’affiche").count(), 0)


class TestResumeMenu(UiCase):
    """La carte de « Reprendre » : un clic droit (ou ✕) propose Garder, Retirer de Reprendre et Remettre à zéro."""

    def started(self):
        entry = self.entries("films", "Direct")[0]
        item = self.item("films", "Direct")
        self.api("/api/progress", {"entry": entry["id"], "position": 40, "duration": 60})
        self.addCleanup(lambda: self.api("/api/item/" + item["id"] + "/seen", {"done": False}))
        self.addCleanup(lambda: self.run_.hub.db.execute("DELETE FROM kv WHERE key LIKE 'dismiss:%'"))
        return item, entry

    def menu(self):
        self.open()
        card = self.view(".shelf .card.wide", has_text="Direct")
        card.wait_for()
        card.click(button="right")
        self.page.locator(".menu .opt").first.wait_for()
        return self.page.locator(".menu .opt .lbl").all_inner_texts()

    def progress(self, item):
        return self.api("/api/item/" + item["id"])["entries"][0].get("progress")

    def test_the_menu_offers_three_choices_and_keeps_by_default(self):
        item, _ = self.started()
        self.assertEqual(self.menu(), ["Garder", "Retirer de Reprendre", "Remettre à zéro"])
        self.assertEqual(self.focused(), "GarderRien ne change")          # Entrée ne détruit rien
        self.press("Enter", wait=400)
        self.assertEqual(self.view(".shelf .card.wide", has_text="Direct").count(), 1)
        self.assertEqual(self.progress(item)["position"], 40)

    def test_hiding_keeps_the_progress(self):
        item, _ = self.started()
        self.menu()
        self.page.locator(".menu .opt", has_text="Retirer de Reprendre").click()
        self.until(lambda: self.view(".shelf .card.wide", has_text="Direct").count() == 0)
        self.assertEqual(self.progress(item)["position"], 40)

    def test_resetting_erases_the_progress(self):
        item, _ = self.started()
        self.menu()
        self.page.locator(".menu .opt", has_text="Remettre à zéro").click()
        self.until(lambda: self.view(".shelf .card.wide", has_text="Direct").count() == 0)
        self.assertIsNone(self.progress(item))
        self.assertEqual([c["item"]["id"] for c in self.api("/api/home")["continue"] if c["item"]["id"] == item["id"]], [])


class FakeShowTmdb:
    """TMDB pour les séries : deux séries portent le titre « Dark », la plus connue en premier."""
    found = [{"id": 70523, "name": "Dark", "first_air_date": "2017-12-01", "overview": "Série allemande", "vote_count": 5000, "popularity": 80},
             {"id": 2567, "name": "Dark", "first_air_date": "1950-01-01", "overview": "Vieille série", "vote_count": 2, "popularity": 1}]

    def __init__(self, key, language="fr-FR", **kwargs):
        pass

    def search_tv(self, name, year=None):
        return [dict(show) for show in self.found]

    def series(self, show_id):
        show = next(s for s in self.found if s["id"] == int(show_id))
        return {"name": show["name"], "overview": f"Fiche {show_id}", "first_air_date": show["first_air_date"], "poster_path": "/p.jpg", "genres": []}

    def season(self, show_id, number):
        return {}

    def aggregate_credits(self, show_id):
        return {"cast": []}

    def save_image(self, image_path, size, dest):
        Path(dest).write_bytes(fixtures.PNG)


class TestTmdbSheet(UiCase):
    """Choisir la fiche TMDB d'une série quand la recherche sur son nom tombe sur un homonyme (TMDB est simulé : voir FakeShowTmdb)."""

    def setUp(self):
        super().setUp()
        hub = self.run_.hub
        hub.cfg.tmdb_key = "fake"
        patcher = mock.patch("hub.enrich.Tmdb", FakeShowTmdb)
        patcher.start()
        self.addCleanup(self.forget, patcher)
        self.dark = self.item("series", "Dark")

    def forget(self, patcher):
        hub = self.run_.hub
        patcher.stop()
        hub.cfg.tmdb_key = ""
        hub.db.execute("DELETE FROM kv WHERE key LIKE 'enrich:series:%' OR key LIKE 'tmdb-pin:%'")
        hub.jobs.scan(hub.cfg.library("series"))                # le scan rend la série telle qu'elle était, sans fiche
        self.run_.wait_jobs()

    def open_sheet(self):
        self.open("#/i/" + self.dark["id"])
        self.view(".actions .btn", has_text="Changer la fiche TMDB").wait_for()

    def sheet(self):
        return self.api("/api/item/" + self.dark["id"])

    def test_a_sheet_is_searched_by_name_and_chosen(self):
        self.open_sheet()
        self.view(".actions .btn", has_text="Changer la fiche TMDB").click()
        self.page.locator(".prompt input").fill("Dark")
        self.page.locator(".prompt .primary").click()
        self.page.locator(".menu .opt", has_text="1950").click()
        self.until(lambda: self.sheet().get("tmdb") == 2567)
        self.assertEqual(self.sheet()["summary"], "Fiche 2567")

    def test_the_address_of_the_sheet_is_enough(self):
        self.open_sheet()
        self.view(".actions .btn", has_text="Changer la fiche TMDB").click()
        self.page.locator(".prompt input").fill("https://www.themoviedb.org/tv/2567-dark")
        self.page.locator(".prompt .primary").click()
        self.until(lambda: self.sheet().get("tmdb") == 2567)

    def test_a_search_that_hesitates_between_two_series_says_so_on_the_sheet(self):
        self.api("/api/enrich", {"lib": "series"})
        self.run_.wait_jobs()
        self.open("#/i/" + self.dark["id"])
        self.view(".info .doubt").wait_for()
        self.assertIn("titre partagé avec Dark (1950)", self.view(".info .doubt").inner_text())
        self.view(".actions .btn", has_text="Changer la fiche TMDB").click()
        self.page.locator(".prompt input").fill("Dark")
        self.page.locator(".prompt .primary").click()
        self.page.locator(".menu .opt", has_text="2017").click()
        self.until(lambda: self.view(".info .doubt").count() == 0)                # le doute est levé : on a choisi

    # --- Revenir à la fiche automatique -------------------------------------------
    def pin(self, tmdb):
        self.api("/api/item/" + self.dark["id"] + "/tmdb", {"tmdb": tmdb})
        self.until(lambda: self.sheet().get("tmdb") == tmdb and self.sheet().get("pinned"))

    def back_button(self):
        return self.view(".actions .btn", has_text="Revenir à la fiche automatique")

    def test_without_a_choice_there_is_no_way_back(self):
        self.open_sheet()
        self.assertEqual(self.back_button().count(), 0)

    def test_a_choice_is_removed_and_the_sheet_of_the_folder_name_comes_back(self):
        self.pin(2567)
        self.open_sheet()
        self.back_button().wait_for()
        self.back_button().click()
        box = self.page.locator(".veil .menu.confirm")
        box.locator(".btn.primary").click()
        box.wait_for(state="detached")
        self.back_button().wait_for(state="detached")
        self.view(".actions .btn", has_text="Changer la fiche TMDB").wait_for()
        self.page.wait_for_function("document.activeElement && document.activeElement.getAttribute('data-key') === 'tmdb'")    # le focus ne se perd pas avec le bouton
        self.assertEqual(self.page.inner_text("#toast"), "Fiche automatique rétablie")
        self.until(lambda: self.sheet().get("tmdb") == 70523)                     # la plus connue des deux « Dark » : celle que trouve le nom du dossier
        self.assertNotIn("pinned", self.sheet())
        self.assertEqual(self.sheet()["summary"], "Fiche 70523")

    def test_when_tmdb_finds_nothing_without_the_choice_the_window_says_so_and_stays(self):
        self.pin(2567)
        message = "TMDB ne trouve pas cette série sans choix manuel : la fiche choisie est gardée"
        self.page.route("**/api/item/*/tmdb", lambda route: route.fulfill(status=404, content_type="application/json", body=json.dumps({"error": message})) if route.request.method == "POST" else route.continue_())
        self.open_sheet()
        self.back_button().click()
        box = self.page.locator(".veil .menu.confirm")
        box.locator(".btn.primary").click()
        box.locator(".formerr", has_text=message).wait_for()
        self.assertEqual(box.count(), 1)                                            # la fenêtre reste ouverte
        self.assertEqual(self.sheet().get("tmdb"), 2567)
        self.assertTrue(self.sheet().get("pinned"))

    def test_a_film_has_no_such_button(self):
        self.open("#/i/" + self.item("films", "Inception")["id"])
        self.view(".actions .btn").first.wait_for()
        self.assertEqual(self.view(".actions .btn", has_text="Changer la fiche TMDB").count(), 0)

    def test_a_television_has_no_such_button(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.open("#/i/" + self.dark["id"])
        self.view(".actions .btn").first.wait_for()
        self.assertEqual(self.view(".actions .btn", has_text="Changer la fiche TMDB").count(), 0)


class TestHeroImage(UiCase):
    """L'image de gauche de l'en-tête d'une fiche part du haut de l'encart, même quand le texte à côté est plus haut qu'elle."""

    def gap(self, target):
        self.open(target)
        self.view(".hero-in").wait_for()
        return self.view(".hero-in").evaluate("el => el.firstElementChild.getBoundingClientRect().top - el.getBoundingClientRect().top")

    def pages(self):
        album = self.item("musique", "Discovery")
        return {"film": "#/i/" + self.item("films", "Inception")["id"], "série": "#/i/" + self.item("series", "Dark")["id"], "album": "#/i/" + album["id"],
                "artiste": "#/artist/musique/" + self.api("/api/item/" + album["id"])["artist_id"], "saga": "#/saga/films?g=Saga%20DCEU"}

    def test_the_image_starts_at_the_top_on_every_kind_of_page(self):
        self.page.set_viewport_size({"width": 1000, "height": 800})            # des boutons qui passent à la ligne : le texte est plus haut que l'image
        for name, target in self.pages().items():
            self.assertAlmostEqual(self.gap(target), 0, delta=1, msg=name)

    def test_and_on_a_phone(self):
        self.page.set_viewport_size({"width": 390, "height": 800})
        for name, target in self.pages().items():
            self.assertAlmostEqual(self.gap(target), 0, delta=1, msg=name)


LONG_TITLE = "Les Aventures anticonstitutionnellement extraordinaires du capitaine Abracadabrantesque"


class TestHeroOnANarrowPhone(UiCase):
    """L'en-tête de la fiche tient dans l'écran d'un téléphone étroit : un titre long, tous les badges et les boutons passent à la ligne au lieu d'être coupés au bord droit."""

    @classmethod
    def add_media(cls, root):
        fixtures.write_video(root / "srv" / "Films" / f"{LONG_TITLE} (2021)" / f"{LONG_TITLE} (2021).mkv", seconds=4, size="160x90")

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        db = cls.run_.hub.db
        entry = db.one("SELECT e.id FROM entries e JOIN items i ON i.id = e.item_id WHERE i.title=?", (LONG_TITLE,))["id"]
        db.set_probe(entry, probe_summary(3840, 2160, True, ("fre", "eng", "ger", "ita", "spa"), ("fre", "eng", "ger", "ita", "spa", "por")))

    def test_the_header_of_a_long_film_fits_a_narrow_phone(self):
        for width in (360, 390):
            with self.subTest(width=width):
                context = self.browser.new_context(viewport={"width": width, "height": 780}, has_touch=True)
                self.addCleanup(context.close)
                context.add_init_script("localStorage.setItem('hub.device', JSON.stringify('phone'))")
                self.page = context.new_page()
                self.page.on("pageerror", lambda e: self.errors.append(str(e)))
                watch_requests(self, self.page)
                self.open("#/i/" + self.item("films", LONG_TITLE)["id"])
                self.view(".hero .tags").wait_for()
                self.assertEqual(self.page.evaluate("document.documentElement.getAttribute('data-device')"), "phone")
                inner, own, outer = self.view(".hero-in").evaluate("el => [el.scrollWidth, el.clientWidth, el.parentElement.clientWidth]")
                self.assertLessEqual(inner, outer)                                        # rien de caché par le `overflow: hidden` de `.hero`
                self.assertLessEqual(inner, own)                                          # ni ne déborde dans la marge de l'encart
                room = self.view(".hero-in").bounding_box()
                for sel in (".hero .actions .btn", ".hero .tags .tag", ".hero h1"):
                    for box in [b.bounding_box() for b in self.view(sel).all()]:
                        self.assertLessEqual(box["x"] + box["width"], room["x"] + room["width"] + 0.5, (sel, box, room))


class TestGenreFromAddress(UiCase):
    """Un genre posé par l'adresse (`#/l/films?genre=Animation`) : filtre la bibliothèque s'il existe, retombe sur « Tous » sinon, et se retire avec les filtres."""

    @classmethod
    def add_media(cls, root):
        fixtures.write_mkv(root / "srv" / "Films" / "Coco (2017)" / "Coco (2017).mkv", fixtures.movie_blocks("Coco", "Un garçon.", "2017-10-27", "movie/354912", "Animation, Famille"), minutes=105)

    def genre_button(self):
        return self.view(".tools .btn.flt").first

    def test_a_genre_the_library_does_not_have_falls_back_to_all(self):
        self.open("#/l/films?genre=Inconnu")
        self.view(".grid .card").first.wait_for()
        self.assertEqual(self.genre_button().inner_text(), "Genre : Tous")
        total = self.api("/api/library/films?sagas=1")["total"]
        self.assertEqual(self.view(".grid .card").count(), total)                          # toute la bibliothèque (sagas regroupées), pas une liste vide
        self.assertTrue(self.view(".blank").count() == 0 or not self.view(".blank").first.is_visible())

    def test_removing_the_filters_still_clears_a_genre_that_came_from_the_address(self):
        self.open("#/l/films?genre=Animation")
        self.view(".grid .card").first.wait_for()
        self.view("input[type=search]").fill("zzzz")
        self.view("button", has_text="Retirer les filtres").click()                       # n'existe qu'une fois la liste vide relue : le clic l'attend
        self.until(lambda: self.genre_button().inner_text() == "Genre : Tous" and self.view(".grid .card").count() > 1, tries=100)      # la liste est relue, puis les boutons repeints


class TestPersonPage(UiCase):
    """Les noms d'une fiche (réalisateur, acteurs) ouvrent la page de la personne, au clavier comme à la souris."""

    @classmethod
    def add_media(cls, root):
        films = root / "srv" / "Films"
        fixtures.write_mkv(films / "Premier Essai (2001)" / "Premier Essai (2001).mkv", fixtures.movie_blocks("Premier Essai", "Un.", "2001-01-01", "movie/9001", "Drame", ["Jane Campion"], ["Holly Hunter (Ada)", "Zoé O'Brien (Flora)"]))
        fixtures.write_mkv(films / "Second Essai (2003)" / "Second Essai (2003).mkv", fixtures.movie_blocks("Second Essai", "Deux.", "2003-01-01", "movie/9002", "Drame", ["Jane Campion"], ["Holly Hunter (Mère)"]))

    def sheet(self):
        self.open("#/i/" + self.item("films", "Premier Essai")["id"])
        self.view(".cast .who").first.wait_for()

    def person(self, name):
        self.open("#/person?n=" + name)
        self.view(".shelf .card, .results > p").first.wait_for()

    def titles(self):
        return self.view(".shelf .card").evaluate_all("els => els.map(e => e.title)")

    def focused_key(self):
        return self.page.evaluate("document.activeElement && document.activeElement.getAttribute('data-key')")

    def test_clicking_an_actor_opens_the_page_with_their_titles_and_back_returns_to_the_sheet(self):
        self.sheet()
        sheet_url = self.page.url
        self.view(".cast .who", has_text="Holly Hunter").click()
        self.view(".shelf .card").first.wait_for()
        self.assertTrue(self.page.url.endswith("#/person?n=Holly%20Hunter"))
        self.assertEqual(self.view("h1").inner_text(), "Holly Hunter")
        self.assertEqual(self.view(".roles").inner_text(), "Acteur · 2 titres")           # aucun rôle de réalisateur : il n'est pas annoncé
        self.assertEqual(sorted(self.titles()), ["Premier Essai", "Second Essai"])
        self.assertTrue(self.page.evaluate("document.activeElement.classList.contains('card')"))      # le focus est sur la première carte
        self.press("Escape", wait=500)
        self.assertEqual(self.page.url, sheet_url)
        self.assertEqual(self.focused_key(), "who-a-Holly Hunter")                      # le focus retrouve le nom cliqué

    def test_the_director_line_links_each_name_and_keeps_its_sentence(self):
        self.sheet()
        self.assertEqual(self.view(".credit").first.inner_text(), "De Jane Campion")
        self.view(".credit .who").click()
        self.view(".shelf .card").first.wait_for()
        self.assertEqual(self.view(".roles").inner_text(), "Réalisateur · 2 titres")

    def test_a_name_with_an_accent_and_an_apostrophe(self):
        self.sheet()
        self.view(".cast .who", has_text="O'Brien").click()
        self.view(".shelf .card").first.wait_for()
        self.assertEqual(self.view("h1").inner_text(), "Zoé O'Brien")
        self.assertEqual(self.titles(), ["Premier Essai"])
        self.person("zoe%20o'brien")                                                    # l'adresse écrite sans accent, en minuscules : même personne, graphie de la médiathèque
        self.assertEqual(self.view("h1").inner_text(), "Zoé O'Brien")
        self.assertEqual(self.titles(), ["Premier Essai"])

    def test_the_keyboard_goes_from_one_name_to_the_next_and_enter_opens_the_page(self):
        self.sheet()
        self.view(".cast .who").first.focus()
        self.assertEqual(self.focused_key(), "who-a-Holly Hunter")
        self.press("ArrowRight")
        self.assertEqual(self.focused_key(), "who-a-Zoé O'Brien")
        self.press("ArrowLeft")
        self.assertEqual(self.focused_key(), "who-a-Holly Hunter")
        self.press("Enter", wait=600)
        self.assertTrue(self.page.url.endswith("#/person?n=Holly%20Hunter"))

    def test_a_name_nobody_in_the_library_carries(self):
        self.person("Personne%20Inconnue")
        self.assertEqual(self.view("h1").inner_text(), "Personne Inconnue")
        self.assertEqual(self.view(".results > p").first.inner_text(), "Aucun titre pour Personne Inconnue dans ta médiathèque.")
        self.assertTrue(self.view(".roles").is_hidden())
        self.assertEqual(self.focused(), "Rechercher")                                  # une page sans carte garde de quoi viser à la télécommande
        self.press("Enter", wait=500)
        self.assertTrue(self.page.url.endswith("#/search"))

    def test_signs_that_are_part_of_the_address_survive_the_round_trip(self):
        self.person("A%26B%20%2BC%20%231%3F%20100%25%20%22x%22")                        # A&B +C #1? 100% "x"
        self.assertEqual(self.view("h1").inner_text(), 'A&B +C #1? 100% "x"')
        self.assertEqual(self.view(".results > p").first.inner_text(), 'Aucun titre pour A&B +C #1? 100% "x" dans ta médiathèque.')

    def test_coming_back_to_the_page_keeps_the_focus_on_the_card_that_was_opened(self):
        self.person("Holly%20Hunter")
        self.view(".shelf .card").first.wait_for()
        card = self.view(".shelf .card").first
        key = card.get_attribute("data-key")
        card.click()
        self.view(".hero").wait_for()
        self.press("Escape", wait=800)                                                  # la page se rafraîchit au retour
        self.view(".shelf .card").first.wait_for()
        self.assertEqual(self.focused_key(), key)

    def test_a_name_is_inserted_as_text(self):
        self.person("%3Cb%3Ex%3C%2Fb%3E")                                              # <b>x</b>
        self.assertEqual(self.view("h1").inner_text(), "<b>x</b>")
        self.assertEqual(self.view("h1 b").count(), 0)


class FakePersonTmdb:
    """TMDB pour la page d'une personne : « Acteur Test » (8200) a joué deux films qu'on a (9101, 9102) et trois qu'on n'a pas ; « Réal Test » (8100) n'a réalisé que 9101."""
    calls = []
    credits = {
        "person/8200/movie_credits": {"cast": [
            {"id": 9101, "title": "Premier Film", "release_date": "2001-01-01", "order": 0, "vote_count": 900, "poster_path": "/p1.jpg"},
            {"id": 9102, "title": "Second Film", "release_date": "2003-01-01", "order": 1, "vote_count": 900, "poster_path": None},
            {"id": 9301, "title": "Absent Un", "release_date": "2010-05-05", "order": 0, "vote_count": 500, "poster_path": "/a1.jpg"},
            {"id": 9302, "title": "Absent Deux", "release_date": "2005-05-05", "order": 2, "vote_count": 500, "poster_path": None},
            {"id": 9303, "title": "<b>x</b>", "release_date": "2008-08-08", "order": 3, "vote_count": 500, "poster_path": None}]},
        "person/8100/movie_credits": {"crew": [{"id": 9101, "title": "Premier Film", "job": "Director", "release_date": "2001-01-01", "vote_count": 900, "poster_path": "/p1.jpg"}]},
        "person/8300/movie_credits": {"cast": [{"id": 9500, "title": "Film de la voix", "release_date": "2015-05-05", "order": 0, "vote_count": 400, "poster_path": None}]}}

    def __init__(self, key, language="fr-FR", **kwargs):
        pass

    def get(self, endpoint, language=None):
        """La fiche d'une personne et ses films en un appel (`person/<id>?append_to_response=movie_credits`), avec une biographie : pas de second appel en anglais."""
        from libraries.video.tmdb import TmdbError
        FakePersonTmdb.calls.append(endpoint)
        credits = self.credits.get(endpoint.replace("?append_to_response=movie_credits", "/movie_credits"))
        if credits is None:
            raise TmdbError("introuvable sur TMDB (HTTP 404)")
        return {"biography": "Une vie.", "movie_credits": credits}

    def save_image(self, image_path, size, dest):
        Path(dest).write_bytes(fixtures.PNG)


class TestPersonSheetUi(UiCase):
    """L'en-tête de la page d'une personne quand `/api/person` rend sa fiche (`info`, gardée par la passe des personnes) : photo, nom, métier, dates, biographie repliée. Sans fiche, la page d'avant."""

    PEOPLE = {"Vivante Test": 8400, "Disparu Test": 8401, "Sans Fiche": 8402, "Longue Bio": 8403}
    LONG = " ".join(["Une phrase de biographie qui prend de la place sur la ligne."] * 40) + " <b>gras</b> FIN"

    @classmethod
    def add_media(cls, root):
        films = root / "srv" / "Films"
        ids = {name: ident for name, ident in cls.PEOPLE.items()}
        fixtures.write_mkv(films / "Film Fiche (2004)" / "Film Fiche (2004).mkv", fixtures.movie_blocks("Film Fiche", "Un.", "2004-01-01", "movie/9600", "Drame", ["Disparu Test"], ["Vivante Test", "Sans Fiche", "Longue Bio"], person_ids=ids))

    def setUp(self):
        super().setUp()
        hub = self.run_.hub
        sheet = lambda **over: {"biography": "Née sur scène.", "birthday": "1960-03-03", "deathday": "", "place_of_birth": "Lyon, France", "known_for_department": "Acting", "profile_path": "/v.jpg", **over}
        kept = {8400: sheet(), 8401: sheet(biography="Un réalisateur.", birthday="1930-05-12", deathday="2001-11-02", place_of_birth="", known_for_department="Directing", profile_path=""),
                8403: sheet(biography=self.LONG, profile_path="")}
        for ident, info in kept.items():
            hub.db.kv_set(f"personinfo:{ident}", {"at": 1, "films": [], "info": info})
        hub.db.kv_set("personinfo:8402", {"at": 1, "films": []})          # une fiche d'avant : des films, pas d'info
        folder = hub.cfg.data / "tmdb"
        folder.mkdir(exist_ok=True)
        (folder / "person-8400.jpg").write_bytes(fixtures.PNG)
        self.addCleanup(hub.db.execute, "DELETE FROM kv WHERE key LIKE 'personinfo:%'")

    def person(self, name):
        self.open("#/person?n=" + name.replace(" ", "%20"))
        self.view(".shelf .card").first.wait_for()

    def age(self, born):
        today = date.today()
        return today.year - born.year - ((today.month, today.day) < (born.month, born.day))

    def test_a_person_with_a_sheet_has_her_photo_name_trade_dates_and_biography(self):
        self.person("Vivante Test")
        head = self.view(".hero")
        expect(head.locator("h1")).to_have_text("Vivante Test")
        expect(head.locator("img")).to_have_attribute("src", re.compile(r"^/img/person/8400\?w=\d+$"))
        expect(head.locator(".trade")).to_have_text("Interprétation")
        expect(head.locator(".dates")).to_have_text(f"Naissance : 3 mars 1960, Lyon, France · {self.age(date(1960, 3, 3))} ans")
        expect(head.locator(".bio")).to_have_text("Née sur scène.")
        expect(head.locator(".more")).to_be_hidden()                                 # une biographie courte n'a rien à déplier
        expect(self.view(".shelf .card").first).to_be_focused()                      # la filmographie reste juste en dessous, et le focus y va

    def test_a_dead_person_has_the_date_of_death_and_no_age(self):
        self.person("Disparu Test")
        head = self.view(".hero")
        expect(head.locator(".trade")).to_have_text("Réalisation")
        expect(head.locator(".dates")).to_have_text("Naissance : 12 mai 1930 · Décès : 2 novembre 2001")
        expect(head.locator(".dates")).not_to_contain_text("ans")

    def test_without_a_photo_there_is_no_empty_box(self):
        self.person("Disparu Test")
        head = self.view(".hero")
        expect(head.locator("h1")).to_have_text("Disparu Test")
        expect(head.locator(".poster, img, .hero-bg")).to_have_count(0)

    def test_without_a_sheet_the_page_is_unchanged(self):
        self.person("Sans Fiche")
        expect(self.view("> h1")).to_have_text("Sans Fiche")
        for part in (".hero", ".bio", ".dates", ".more"):
            expect(self.view(part)).to_have_count(0)
        self.assertEqual(self.page.locator("#views > .view.person:visible").evaluate("e => Array.from(e.children).map(c => c.tagName + '.' + c.className)"),
                         ["H1.", "P.roles", "P.actions", "DIV.results"])

    def test_a_sheet_that_is_gone_when_the_page_comes_back_leaves_the_page_as_before(self):
        """La fiche disparue entre deux visites (un homonyme scanné, un droit retiré) : au retour sur la page, plus rien de l'ancienne fiche, la page d'avant."""
        self.person("Vivante Test")
        expect(self.view(".hero .bio")).to_have_text("Née sur scène.")
        self.run_.hub.db.kv_delete("personinfo:8400")
        self.view(".shelf .card").first.click()
        self.view(".hero h1").wait_for()
        self.shown(self.page.evaluate("location.hash"))
        with self.page.expect_response(lambda r: "/api/person?" in r.url):
            self.page.keyboard.press("Escape")                                       # retour : la page de la personne se recharge
        expect(self.view("> h1")).to_have_text("Vivante Test")
        for part in (".hero", ".bio", ".dates", ".more", "img"):
            expect(self.view(part)).to_have_count(0)
        self.assertEqual(self.page.locator("#views > .view.person:visible").evaluate("e => Array.from(e.children).map(c => c.tagName + '.' + c.className)"),
                         ["H1.", "P.roles", "P.actions", "DIV.results"])

    def test_a_long_biography_is_folded_and_read_more_works_with_the_keyboard(self):
        self.person("Longue Bio")
        bio, more = self.view(".hero .bio"), self.view(".hero .more")
        expect(more).to_be_visible()
        expect(more).to_have_text("Lire la suite")
        expect(more).to_have_class(re.compile(r"\bf\b"))                             # atteignable à la télécommande
        folded = bio.evaluate("e => e.scrollHeight > e.clientHeight + 1")
        self.assertTrue(folded)
        more.focus()
        self.page.keyboard.press("Enter")
        expect(more).to_have_text("Réduire")
        expect(more).to_have_attribute("aria-expanded", "true")
        self.until(lambda: bio.evaluate("e => e.scrollHeight <= e.clientHeight + 1"))
        expect(more).to_be_focused()
        self.page.keyboard.press("Enter")
        expect(more).to_have_text("Lire la suite")
        expect(more).to_have_attribute("aria-expanded", "false")

    def test_on_the_tv_read_more_is_reached_with_the_remote_and_the_films_stay_just_below(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.person("Longue Bio")
        card, more, shelf = self.view(".shelf .card").first, self.view(".hero .more"), self.view(".shelf .head").first
        expect(card).to_be_focused()                                                   # la filmographie d'abord : l'en-tête ne prend pas le focus
        self.page.keyboard.press("ArrowUp")
        expect(shelf).to_be_focused()                                                  # le titre du rayon, puis l'en-tête juste au-dessus
        self.page.keyboard.press("ArrowUp")
        expect(more).to_be_focused()
        self.page.keyboard.press("Enter")
        expect(more).to_have_attribute("aria-expanded", "true")
        self.page.keyboard.press("ArrowDown")
        expect(shelf).to_be_focused()
        self.page.keyboard.press("ArrowDown")
        expect(card).to_be_focused()

    def test_a_biography_with_html_stays_text(self):
        self.person("Longue Bio")
        bio = self.view(".hero .bio")
        expect(bio).to_contain_text("<b>gras</b> FIN")
        expect(bio.locator("b")).to_have_count(0)

    def test_it_reads_on_a_phone(self):
        self.use_context(viewport={"width": 390, "height": 800}, has_touch=True)
        self.person("Longue Bio")
        expect(self.view(".hero .more")).to_be_visible()
        self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), 391)
        box = self.view(".hero .info").bounding_box()
        self.assertLessEqual(box["x"] + box["width"], 391)

    def test_in_english_the_trade_and_the_dates_are_translated(self):
        self.page.context.add_cookies([{"name": "hub_lang", "value": "en", "url": self.base}])
        self.person("Disparu Test")
        head = self.view(".hero")
        expect(head.locator(".trade")).to_have_text("Directing")
        expect(head.locator(".dates")).to_have_text("Born: 12 May 1930 · Died: 2 November 2001")
        self.assertEqual(self.page.evaluate("Hub.missing"), [])


class TestPersonSheetEditUi(UiCase):
    """L'administrateur corrige la fiche d'une personne depuis sa page : « Modifier la fiche » (une fenêtre de champs), « Changer la photo » (le recadrage d'un artiste), « Photo de TMDB ». Hors télé, et seulement l'administrateur."""

    PEOPLE = {"Vivante Test": 8400, "Sans Fiche": 8402}

    @classmethod
    def add_media(cls, root):
        films = root / "srv" / "Films"
        fixtures.write_mkv(films / "Film Correction (2005)" / "Film Correction (2005).mkv", fixtures.movie_blocks("Film Correction", "Un.", "2005-01-01", "movie/9700", "Drame", [], list(cls.PEOPLE), person_ids=dict(cls.PEOPLE)))

    def setUp(self):
        super().setUp()
        hub = self.run_.hub
        hub.db.kv_set("personinfo:8400", {"at": 1, "films": [], "info": {"biography": "Née sur scène.", "birthday": "1960-03-03", "deathday": "", "place_of_birth": "Lyon, France",
                                                                        "known_for_department": "Acting", "profile_path": "/v.jpg"}})
        hub.db.kv_set("personinfo:8402", {"at": 1, "films": []})
        folder = hub.cfg.data / "tmdb"
        folder.mkdir(exist_ok=True)
        (folder / "person-8400.jpg").write_bytes(solid_png(60, 90))
        own = hub.cfg.data / "people"
        self.addCleanup(lambda: [f.unlink() for f in own.glob("*")] if own.is_dir() else None)
        self.addCleanup(hub.db.execute, "DELETE FROM kv WHERE key LIKE 'personinfo:%' OR key LIKE 'personedit:%'")

    def person(self, name="Vivante Test"):
        self.open("#/person?n=" + name.replace(" ", "%20"))
        self.view(".shelf .card").first.wait_for()

    def edits(self):
        return self.run_.hub.db.kv_get("personedit:8400")

    def open_form(self):
        self.person()
        self.view(".hero [data-key=person-edit]").click()
        return self.shown_form()

    def field(self, form, label):
        return form.locator(".flab", has_text=label).locator("input, textarea")

    def test_the_buttons_are_there_for_the_administrator_and_not_without_a_sheet(self):
        self.person()
        for key in ("person-edit", "person-photo", "person-crop"):
            expect(self.view(f".hero [data-key={key}]")).to_be_visible()
            expect(self.view(f".hero [data-key={key}]")).to_have_class(re.compile(r"\bf\b"))
        expect(self.view(".hero [data-key=person-unphoto]")).to_be_hidden()             # la photo est celle de TMDB : rien à retirer
        self.person("Sans Fiche")
        for key in ("person-edit", "person-photo", "person-crop", "person-unphoto"):
            expect(self.view(f"[data-key={key}]")).to_be_hidden()
        expect(self.view("> .actions")).to_be_hidden()

    def test_on_the_tv_and_for_an_ordinary_account_there_is_nothing_to_edit(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.person()
        expect(self.view(".hero .bio")).to_have_text("Née sur scène.")
        expect(self.view("[data-key=person-edit]")).to_be_hidden()
        expect(self.view("[data-key=person-photo]")).to_be_hidden()
        self.use_context(viewport={"width": 1920, "height": 1080})
        self.open("#/search")
        self.page.evaluate("Hub.session.auth = true; Hub.session.user = { id: 'x', name: 'bob', role: 'user' }; location.hash = '#/person?n=Vivante%20Test';")
        self.view(".hero .bio").wait_for()
        expect(self.view("[data-key=person-edit]")).to_be_hidden()
        expect(self.view("[data-key=person-photo]")).to_be_hidden()

    def test_a_corrected_text_is_shown_and_only_what_changed_is_sent(self):
        form = self.open_form()
        expect(self.field(form, "Biographie")).to_have_value("Née sur scène.")
        expect(self.field(form, "Métier")).to_have_value("Interprétation")
        expect(self.field(form, "Naissance (AAAA-MM-JJ)")).to_have_value("1960-03-03")
        self.field(form, "Biographie").fill("Corrigée à la main.")
        self.field(form, "Lieu de naissance").fill("Villeurbanne")
        with self.page.expect_response(lambda r: r.url.endswith("/api/person/8400/sheet")):
            form.locator(".btn", has_text="Enregistrer").click()
        expect(self.page.locator(".menu.form")).to_have_count(0)
        expect(self.view(".hero .bio")).to_have_text("Corrigée à la main.")
        expect(self.view(".hero .dates")).to_contain_text("Villeurbanne")
        expect(self.view(".hero .trade")).to_have_text("Interprétation")
        self.assertEqual(self.edits(), {"biography": "Corrigée à la main.", "place_of_birth": "Villeurbanne"})          # le métier, inchangé, n'est pas envoyé : il suit TMDB

    def test_a_bad_date_keeps_the_form_open_with_the_message(self):
        form = self.open_form()
        self.field(form, "Décès (AAAA-MM-JJ)").fill("2/11/2001")
        form.locator(".btn", has_text="Enregistrer").click()
        expect(form.locator(".formerr")).to_have_text("date de décès invalide : AAAA-MM-JJ attendu")
        expect(form).to_be_visible()
        self.assertIsNone(self.edits())
        self.errors[:] = [e for e in self.errors if "status of 400" not in e]                     # le navigateur journalise la réponse refusée : c'est voulu ici

    def test_in_english_the_buttons_the_form_and_the_refusal_are_translated(self):
        self.page.context.add_cookies([{"name": "hub_lang", "value": "en", "url": self.base}])
        self.person()
        expect(self.view(".hero [data-key=person-edit]")).to_have_text("Edit sheet")
        self.view(".hero [data-key=person-edit]").click()
        form = self.shown_form()
        self.field(form, "Died (YYYY-MM-DD)").fill("2/11/2001")
        form.locator(".btn", has_text="Save").click()
        expect(form.locator(".formerr")).to_have_text("invalid date of death: YYYY-MM-DD expected")
        self.assertEqual(self.page.evaluate("Hub.missing"), [])
        self.errors[:] = [e for e in self.errors if "status of 400" not in e]                     # le navigateur journalise la réponse refusée : c'est voulu ici

    def test_everything_can_be_given_back_to_tmdb(self):
        self.run_.hub.db.kv_set("personedit:8400", {"biography": "Corrigée.", "department": "Chant"})
        form = self.open_form()
        expect(self.field(form, "Métier")).to_have_value("Chant")
        with self.page.expect_response(lambda r: r.url.endswith("/api/person/8400/sheet")):
            form.locator(".btn", has_text="Tout reprendre de TMDB").click()
        expect(self.view(".hero .bio")).to_have_text("Née sur scène.")
        expect(self.view(".hero .trade")).to_have_text("Interprétation")
        self.assertIsNone(self.edits())

    def test_a_new_photo_is_cropped_saved_and_shown_square_then_tmdb_comes_back(self):
        self.person()
        expect(self.view(".hero .poster")).not_to_have_class(re.compile(r"\bsq\b"))                # celle de TMDB : un portrait
        with self.page.expect_file_chooser() as chooser:
            self.view(".hero [data-key=person-photo]").click()
        chooser.value.set_files(files=[{"name": "moi.png", "mimeType": "image/png", "buffer": solid_png(300, 200)}])
        self.page.wait_for_function("(() => { var b = document.querySelector('.menu.crop .btn.primary'); return b && !b.disabled })()")
        with self.page.expect_response(lambda r: "/api/person/8400/photo?crop=" in r.url) as sent:
            self.page.locator(".menu.crop .btn", has_text="Valider").click()
        self.assertEqual(sent.value.status, 200)
        expect(self.page.locator(".menu.crop")).to_have_count(0)
        expect(self.view(".hero .poster")).to_have_class(re.compile(r"\bsq\b"))                    # envoyée : carrée, comme son cadre
        expect(self.view(".hero .poster img")).to_have_attribute("src", re.compile(r"^/img/person/8400\?w=\d+&v=\d+$"))
        unphoto = self.view(".hero [data-key=person-unphoto]")
        expect(unphoto).to_be_visible()
        self.assertEqual(len(list((self.run_.hub.cfg.data / "people").glob("8400.*"))), 1)
        unphoto.click()
        self.page.locator(".menu .btn.danger").click()
        expect(unphoto).to_be_hidden()
        expect(self.view(".hero [data-key=person-photo]")).to_be_focused()
        expect(self.view(".hero .poster")).not_to_have_class(re.compile(r"\bsq\b"))
        self.assertEqual(list((self.run_.hub.cfg.data / "people").glob("8400.*")), [])

    def test_the_photo_of_tmdb_can_be_cropped_with_the_keyboard(self):
        self.person()
        self.view(".hero [data-key=person-crop]").focus()
        self.page.keyboard.press("Enter")
        self.page.wait_for_function("(() => { var b = document.querySelector('.menu.crop .btn.primary'); return b && !b.disabled })()")
        with self.page.expect_response(lambda r: r.url.endswith("/api/person/8400/photo/crop")) as sent:
            self.page.keyboard.press("Enter")                                                   # Entrée valide le cadre
        self.assertEqual(sent.value.status, 200)
        expect(self.view(".hero [data-key=person-unphoto]")).to_be_visible()
        expect(self.view(".hero [data-key=person-crop]")).to_be_focused()                       # le focus reste sur le bouton : la télécommande ne repart pas au début


class TestPersonMissingUi(UiCase):
    """La page d'une personne dit aussi ses films qu'on n'a pas : un bouton pour l'administrateur qui les demande à TMDB, puis des cases grisées que la télécommande ne vise pas."""

    @classmethod
    def add_media(cls, root):
        films = root / "srv" / "Films"
        ids = {"Réal Test": 8100, "Acteur Test (Premier)": 8200, "Acteur Test (Second)": 8200}
        fixtures.write_mkv(films / "Premier Film (2001)" / "Premier Film (2001).mkv", fixtures.movie_blocks("Premier Film", "Un.", "2001-01-01", "movie/9101", "Drame", ["Réal Test"], ["Acteur Test (Premier)"], person_ids=ids))
        fixtures.write_mkv(films / "Second Film (2003)" / "Second Film (2003).mkv", fixtures.movie_blocks("Second Film", "Deux.", "2003-01-01", "movie/9102", "Drame", [], ["Acteur Test (Second)"], person_ids=ids))

    def setUp(self):
        super().setUp()
        hub = self.run_.hub
        FakePersonTmdb.calls = []
        hub.cfg.tmdb_key = "fake"
        self.addCleanup(setattr, hub.cfg, "tmdb_key", "")
        self.addCleanup(hub.db.execute, "DELETE FROM kv WHERE key LIKE 'personinfo:%'")

    def person(self, name="Acteur%20Test"):
        self.open("#/person?n=" + name)
        self.view(".shelf .card").first.wait_for()

    def ask(self, name="Acteur%20Test"):
        """Ouvre la page, clique « Chercher ses films manquants » (TMDB simulé) et attend que la tâche soit finie et la page rechargée."""
        self.person(name)
        with mock.patch("hub.enrich.Tmdb", FakePersonTmdb):
            self.view("[data-key=person-enrich]").click()
            self.until(lambda: FakePersonTmdb.calls, tries=100)
            self.run_.wait_jobs()
            self.page.locator("#toast.on", has_text="Terminé").or_(self.page.locator("#toast.on", has_text="Aucun film ne manque")).wait_for()

    def missing_titles(self):
        return self.view(".card.wanted .t").all_inner_texts()

    def test_nothing_is_missing_until_tmdb_was_asked_and_the_button_is_there(self):
        self.person()
        self.assertEqual(self.view(".card.wanted").count(), 0)
        self.assertEqual(self.view("[data-key=person-enrich]").inner_text().strip(), "Chercher ses films manquants")
        self.assertTrue(self.view("[data-key=person-enrich]").evaluate("e => e.classList.contains('f')"))          # atteignable à la télécommande

    def test_the_button_asks_tmdb_then_the_page_greys_out_what_is_missing_the_latest_first(self):
        self.ask()
        self.assertEqual(self.missing_titles(), ["Absent Un", "<b>x</b>", "Absent Deux"])          # 2010, 2008, 2005 ; les deux films qu'on a n'y sont pas
        self.assertEqual(self.view(".card.wanted .s").all_inner_texts(), ["2010 · Acteur", "2008 · Acteur", "2005 · Acteur"])
        self.assertEqual(self.view("section.missing h2").inner_text(), "Films qui manquent · 3")
        self.assertEqual(self.view("section.missing .part").count(), 0)          # le rang n'a pas de sens ici : pas de pastille
        self.assertEqual(FakePersonTmdb.calls, ["person/8200?append_to_response=movie_credits"])
        self.assertEqual(self.view("section.missing b").count(), 0)          # « <b>x</b> » est un titre, pas du HTML

    def test_the_greyed_films_open_nothing_but_each_one_can_be_requested(self):
        """Rien à ouvrir ni à lire ; le compte peut demander (serveur ouvert : l'administrateur), donc chaque case est un bouton « Demander ». Sans ce droit, elles restent hors d'atteinte : voir TestRequestsInTheUi."""
        self.ask()
        self.assertEqual(self.view(".card.wanted[href], .card.wanted [data-key]").count(), 0)
        self.assertEqual(self.view(".card.wanted.f[role=button]").count(), 3)
        self.assertEqual(self.view(".card.wanted .rqbtn").all_inner_texts(), ["Demander"] * 3)
        self.assertEqual(self.view(".card.wanted").first.get_attribute("title"), "Absent Un (manquant)")

    def test_the_remote_can_press_the_button_and_keeps_the_focus_on_it_after_the_page_is_redrawn(self):
        self.person()
        button = self.view("[data-key=person-enrich]")
        button.focus()
        with mock.patch("hub.enrich.Tmdb", FakePersonTmdb):
            self.press("Enter", wait=200)
            self.view(".card.wanted").first.wait_for()
            self.run_.wait_jobs()
        self.assertEqual(self.page.evaluate("document.activeElement && document.activeElement.getAttribute('data-key')"), "person-enrich")

    def test_a_second_press_while_the_search_runs_asks_nothing_more(self):
        self.person()
        with mock.patch("hub.enrich.Tmdb", FakePersonTmdb):
            self.view("[data-key=person-enrich]").dblclick()
            self.view(".card.wanted").first.wait_for()
            self.run_.wait_jobs()
        self.assertEqual(FakePersonTmdb.calls, ["person/8200?append_to_response=movie_credits"])

    def test_on_a_phone_the_page_does_not_scroll_sideways(self):
        self.page.set_viewport_size({"width": 390, "height": 800})
        self.ask()
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
        self.assertTrue(self.view("[data-key=person-enrich]").evaluate("e => e.getBoundingClientRect().height >= 36"))          # une cible tactile assez grande

    def test_a_failed_search_is_never_presented_as_nothing_missing(self):
        with mock.patch.object(FakePersonTmdb, "credits", {}):                      # TMDB ne connaît pas cette personne : la tâche finit, comptée en échec
            self.person()
            with mock.patch("hub.enrich.Tmdb", FakePersonTmdb):
                self.view("[data-key=person-enrich]").click()
                self.page.locator("#toast.on", has_text="La recherche a échoué").wait_for(timeout=15000)
                self.run_.wait_jobs()
        self.assertNotIn("Aucun film ne manque", self.page.inner_text("#toast"))
        self.assertEqual(self.view(".card.wanted").count(), 0)
        self.until(lambda: self.view("[data-key=person-enrich]").get_attribute("aria-busy") is None)          # le bouton sert à nouveau

    def test_a_refused_key_is_a_failure_too(self):
        self.person()
        with mock.patch("hub.enrich.Tmdb", FakePersonTmdb), mock.patch.object(FakePersonTmdb, "get", side_effect=__import__("libraries.video.tmdb", fromlist=["TmdbAuthError"]).TmdbAuthError("clé refusée")):
            self.view("[data-key=person-enrich]").click()
            self.page.locator("#toast.on", has_text="La recherche a échoué").wait_for(timeout=15000)
            self.run_.wait_jobs()

    def test_a_person_with_nothing_missing_is_told_so(self):
        self.ask("R%C3%A9al%20Test")
        self.assertIn("Aucun film ne manque", self.page.inner_text("#toast"))
        self.assertEqual(self.view(".card.wanted").count(), 0)

    def test_a_person_already_known_shows_her_missing_films_without_a_click(self):
        self.run_.hub.db.kv_set("personinfo:8200", {"at": 1, "films": [{"tmdb": 9101, "title": "Premier Film", "year": "2001", "date": "2001-01-01", "role": "actor", "poster": ""},
                                                                      {"tmdb": 9400, "title": "Réalisé ailleurs", "year": "1999", "date": "1999-09-09", "role": "director", "poster": ""}]})
        self.person()
        self.assertEqual(self.missing_titles(), ["Réalisé ailleurs"])
        self.assertEqual(self.view(".card.wanted .s").inner_text(), "1999 · Réalisateur")

    def test_a_movie_library_has_a_missing_movies_button_and_the_general_one_is_gone(self):
        self.open_libraries_detail()
        self.assertEqual(self.view("[data-key=enrich-people]").count(), 0)                    # plus de bouton global dans l'en-tête du panneau
        self.assertNotIn("bibliothèques de films", self.page.inner_text("body"))
        button = self.view("[data-key=people-films]")
        self.assertEqual(button.inner_text().strip(), "Films manquants")                       # le bouton d'une bibliothèque de films
        self.assertIn("réalisateurs et des acteurs de cette bibliothèque", button.get_attribute("title"))
        self.assertIn("une heure ou plus", button.get_attribute("title"))                       # la durée du traitement se lit toujours dans l'infobulle
        self.assertTrue(button.evaluate("e => e.classList.contains('f')"))                     # atteignable à la télécommande
        with mock.patch("hub.enrich.Tmdb", FakePersonTmdb):
            button.click()
            self.page.locator("#toast.on", has_text="Recherche des films manquants lancée : Films").wait_for()
            self.until(lambda: len(FakePersonTmdb.calls) >= 2, tries=100)
            self.run_.wait_jobs()
        self.assertEqual(sorted(FakePersonTmdb.calls), ["person/8100?append_to_response=movie_credits", "person/8200?append_to_response=movie_credits"])
        self.person()                                                                          # sans cliquer sur la page : tout est déjà là
        self.assertEqual(self.missing_titles(), ["Absent Un", "<b>x</b>", "Absent Deux"])
        self.assertEqual(self.view("[data-key=person-enrich]").count(), 1)

    def give_a_voice_to_the_show(self):
        """La série « Vidéo Série » a un acteur dont l'enrichissement TMDB a gardé l'identifiant (8300) ; l'état d'avant est remis à la fin."""
        db = self.run_.hub.db
        row = db.one("SELECT id, meta FROM items WHERE lib='series' AND title='Vidéo Série'")
        meta = json.loads(row["meta"])
        db.update_item_meta(row["id"], meta={"actors": [{"name": "Voix Test", "role": "Narrateur"}], "person_ids": {"Voix Test": 8300}})
        self.addCleanup(db.execute, "UPDATE items SET meta=? WHERE id=?", (row["meta"], row["id"]))
        self.assertNotIn("person_ids", meta)

    def open_libraries_detail(self):
        self.open("#/admin")
        self.view("[data-key=scan-films]").wait_for()

    def test_a_category_has_its_own_button_for_the_people_of_its_series(self):
        self.give_a_voice_to_the_show()
        self.open_libraries_detail()
        for lib in ("films", "series"):
            self.assertEqual(self.view(f"[data-key=people-{lib}]").count(), 1, lib)                  # films et séries : une catégorie chacune
        self.assertEqual(self.view("[data-key=people-musique], [data-key=people-livres]").count(), 0)
        self.assertEqual(self.view("[data-key=people-films]").inner_text().strip(), "Films manquants")                  # d'après le genre de la bibliothèque : films...
        self.assertEqual(self.view("[data-key=people-series]").inner_text().strip(), "Films des personnes (TMDB)")       # ...séries (genre « shows »)
        self.assertIn("Les identifiants viennent de", self.view("[data-key=people-series]").get_attribute("title"))
        self.assertTrue(self.view("[data-key=people-series]").evaluate("e => e.classList.contains('f')"))
        with mock.patch("hub.enrich.Tmdb", FakePersonTmdb):
            self.view("[data-key=people-series]").click()
            self.page.locator("#toast.on", has_text="Recherche des films manquants lancée").wait_for()
            self.until(lambda: FakePersonTmdb.calls, tries=100)
            self.run_.wait_jobs()
        self.assertEqual(FakePersonTmdb.calls, ["person/8300?append_to_response=movie_credits"])                      # les personnes de cette catégorie seulement, pas celles des films
        self.open("#/person?n=Voix%20Test")
        self.view(".shelf .card").first.wait_for()
        self.assertEqual(self.missing_titles(), ["Film de la voix"])
        self.assertEqual(self.view("[data-key=person-enrich]").count(), 1)                         # et la page de cette personne a son bouton

    def test_the_category_buttons_need_a_tmdb_key_too(self):
        self.run_.hub.cfg.tmdb_key = ""
        self.open("#/admin")
        self.view("[data-key=scan-films]").wait_for()
        self.assertEqual(self.view("[data-key^=people-]").count(), 0)

    def test_without_a_tmdb_key_there_is_no_button(self):
        self.run_.hub.cfg.tmdb_key = ""
        self.person()
        self.assertEqual(self.view("[data-key=person-enrich]").count(), 0)

    def test_a_person_without_an_id_has_no_button(self):
        self.open("#/person?n=Personne%20Inconnue")
        self.view(".results > p").first.wait_for()
        self.assertEqual(self.view("[data-key=person-enrich]").count(), 0)

    def test_an_ordinary_account_sees_the_list_but_has_no_button(self):
        self.run_.hub.db.kv_set("personinfo:8200", {"at": 1, "films": [{"tmdb": 9400, "title": "Réalisé ailleurs", "year": "1999", "date": "1999-09-09", "role": "director", "poster": ""}]})
        self.open("#/")
        self.page.evaluate("Hub.session.auth = true; Hub.session.user = { id: 'x', name: 'bob', role: 'user' }; location.hash = '#/person?n=Acteur%20Test';")
        self.view(".shelf .card").first.wait_for()
        self.assertEqual(self.missing_titles(), ["Réalisé ailleurs"])
        self.assertEqual(self.view("[data-key=person-enrich]").count(), 0)


class TestPeopleInSearchUi(UiCase):
    """La recherche propose aussi les personnes : une rangée de pastilles « nom · N titres » au-dessus des résultats."""

    @classmethod
    def add_media(cls, root):
        films = root / "srv" / "Films"
        fixtures.write_mkv(films / "Premier Essai (2001)" / "Premier Essai (2001).mkv", fixtures.movie_blocks("Premier Essai", "Un.", "2001-01-01", "movie/9001", "Drame", ["Jane Campion"], ["Holly Hunter (Ada)", "Holly Berry (Zed)", "Zoé O'Brien (Flora)"]))
        fixtures.write_mkv(films / "Second Essai (2003)" / "Second Essai (2003).mkv", fixtures.movie_blocks("Second Essai", "Deux.", "2003-01-01", "movie/9002", "Drame", ["Jane Campion"], ["Holly Hunter (Mère)"]))
        fixtures.write_mkv(films / "Hunter Blues (2010)" / "Hunter Blues (2010).mkv", fixtures.movie_blocks("Hunter Blues", "Trois.", "2010-01-01", "movie/9003", "Drame"))      # un titre qui porte le même texte qu'un nom

    def search(self, text):
        self.open("#/search")
        self.view("input[type=search]").fill(text)
        self.view(".people .chip, .shelf .card, .results > p").first.wait_for()

    def chips(self):
        return self.view(".people .chip").evaluate_all("els => els.map(e => e.textContent)")

    def test_a_search_shows_the_people_with_their_number_of_titles_most_titles_first(self):
        self.search("holly")
        self.assertEqual(self.view(".people h2").inner_text(), "Personnes")
        self.assertEqual(self.chips(), ["Holly Hunter · 2 titres", "Holly Berry · 1 titre"])
        self.assertEqual(self.view(".shelf .card").count(), 0)                         # aucun titre ne porte ce texte : pas de message « aucun résultat » non plus
        self.assertEqual(self.view(".results > p").count(), 0)

    def test_clicking_a_chip_opens_the_page_of_the_person_and_back_returns_to_the_search(self):
        self.search("hunter")
        self.view(".people .chip").click()
        self.shown("#/person?n=Holly%20Hunter")                                          # l'adresse change avant la page : jusque-là, `.shelf .card` serait la recherche parquée
        self.view(".shelf .card").first.wait_for()
        self.assertEqual(self.view("h1").inner_text(), "Holly Hunter")
        self.press("Escape")
        self.shown("#/search")
        self.assertEqual(self.chips(), ["Holly Hunter · 2 titres"])                  # la recherche est retrouvée telle quelle

    def test_accents_case_and_an_apostrophe(self):
        self.search("ZOE O'B")
        self.assertEqual(self.chips(), ["Zoé O'Brien · 1 titre"])
        self.view(".people .chip").click()
        self.page.locator("#views > .view.person:visible").wait_for()                   # la page de la personne, pas encore la recherche
        self.view(".shelf .card").first.wait_for()
        self.assertEqual(self.view("h1").inner_text(), "Zoé O'Brien")

    def test_the_remote_reaches_the_chips_first_then_moves_between_them_and_opens_one(self):
        self.search("holly")
        self.view("input[type=search]").focus()
        self.press("Enter")                                                             # du champ aux résultats : la première pastille
        self.assertEqual(self.focused(), "Holly Hunter · 2 titres")
        self.press("ArrowRight")
        self.assertEqual(self.focused(), "Holly Berry · 1 titre")
        self.press("ArrowLeft", "Enter", wait=600)
        self.assertTrue(self.page.url.endswith("#/person?n=Holly%20Hunter"))

    def test_without_any_person_there_is_no_row(self):
        self.search("essai")
        self.assertEqual(self.view(".people").count(), 0)                               # personne ne porte ce texte : pas de rangée
        self.assertEqual(self.view(".shelf .card").count(), 2)

    def test_the_chips_come_before_the_titles_that_match(self):
        self.search("hunter")
        self.view(".shelf .card").first.wait_for()
        self.assertEqual(self.chips(), ["Holly Hunter · 2 titres"])
        self.assertEqual(self.view(".results > *").evaluate_all("els => els.map(e => e.className)"), ["people", "shelf"])
        self.assertEqual(self.view(".shelf .card").evaluate_all("els => els.map(e => e.title)"), ["Hunter Blues"])

    def test_nothing_found_says_so_and_a_short_search_asks_for_more(self):
        self.search("zzzz")
        self.assertEqual(self.view(".people").count(), 0)
        self.assertEqual(self.view(".results > p").inner_text(), "Aucun résultat pour « zzzz ».")
        self.view("input[type=search]").fill("z")
        self.view(".results > p", has_text="Tape au moins deux lettres.").wait_for()
        self.assertEqual(self.view(".people").count(), 0)


class TestLibraryToolbar(UiCase):
    """La barre d'une bibliothèque : « Genre : Tous » (le nom en gras, la valeur en poids normal, une largeur qui ne bouge pas) et le compteur de la musique."""

    def filters(self):
        return self.view(".tools .btn.flt")

    def widths(self):
        return self.filters().evaluate_all("els => els.map(e => e.getBoundingClientRect().width)")

    def test_the_name_of_each_filter_comes_first_in_bold_then_its_value_in_normal_weight(self):
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        self.assertEqual(self.filters().all_inner_texts(), ["Genre : Tous", "Tri : Titre", "Statut : Tous"])
        weights = self.filters().evaluate_all("els => els.map(e => [+getComputedStyle(e.querySelector('b')).fontWeight, +getComputedStyle(e.querySelector('.val')).fontWeight])")
        self.assertTrue(all(name >= 600 and value <= 500 for name, value in weights), weights)
        self.assertEqual(self.filters().evaluate_all("els => els.map(e => e.querySelector('b').textContent)"), ["Genre :", "Tri :", "Statut :"])

    def test_the_best_rated_sort_puts_the_rated_film_first_and_is_not_offered_for_books(self):
        db = self.run_.hub.db
        inception = self.item("films", "Inception")["id"]
        db.update_item_meta(inception, meta={"tmdb_rating": {"tmdb": 27205, "vote": 8.4, "votes": 37000, "at": 0}})
        self.addCleanup(db.update_item_meta, inception, meta={"tmdb_rating": None})
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        self.filters().nth(1).click()
        self.page.locator(".veil .opt", has_text="Mieux notés").click()
        self.until(lambda: self.view(".grid .card").first.get_attribute("title") == "Inception")
        self.assertEqual(self.filters().nth(1).inner_text(), "Tri : Mieux notés")
        self.open("#/l/livres")
        self.view(".grid .card").first.wait_for()
        self.filters().nth(1).click()
        self.page.wait_for_selector(".veil .opt")
        self.assertEqual(self.page.locator(".veil .opt", has_text="Mieux notés").count(), 0)

    def test_the_buttons_keep_their_width_whatever_their_value(self):
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        before = self.widths()
        self.filters().nth(0).click()
        self.page.locator(".veil .opt", has_text="Science-Fiction").click()
        expect(self.filters().nth(0)).to_have_text("Genre : Science-Fiction")         # le bouton se repeint à la réponse du serveur : on attend l'état, pas un délai
        self.filters().nth(1).click()
        self.page.locator(".veil .opt").nth(1).click()
        expect(self.filters().nth(1)).to_have_text("Tri : Ajouts récents")
        self.assertEqual(self.widths(), before)

    def test_a_value_too_long_for_its_button_is_cut_and_the_button_does_not_grow(self):
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        before = self.widths()
        self.filters().nth(0).evaluate("el => { el.querySelector('.val').textContent = 'Un genre au nom vraiment très très long pour ce bouton'; }")
        self.assertEqual(self.widths(), before)
        self.assertTrue(self.filters().nth(0).evaluate("el => { var l = el.querySelector('.lbl'); return l.scrollWidth > l.clientWidth && getComputedStyle(l).textOverflow === 'ellipsis'; }"))

    def test_the_buttons_stay_readable_on_a_tv_and_on_a_phone(self):
        self.open("#/l/films")
        self.view(".grid .card").first.wait_for()
        self.page.evaluate("document.documentElement.setAttribute('data-device', 'tv')")
        self.assertTrue(self.filters().evaluate_all("els => els.every(e => { var l = e.querySelector('.lbl'); return l.scrollWidth <= l.clientWidth && parseFloat(getComputedStyle(e).fontSize) >= 18; })"))
        self.page.evaluate("document.documentElement.setAttribute('data-device', 'phone')")
        self.page.set_viewport_size({"width": 390, "height": 800})
        self.assertEqual(self.page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), True)
        self.assertTrue(self.filters().evaluate_all("els => els.every(e => { var l = e.querySelector('.lbl'); return l.scrollWidth <= l.clientWidth; })"))

    def test_the_music_counter_gives_the_artists_and_the_albums_in_both_views(self):
        self.addCleanup(lambda: self.api("/api/me/settings", {"music_view": "albums"}))
        for view in ("albums", "artists"):
            self.api("/api/me/settings", {"music_view": view})
            self.open("#/l/musique")
            self.view(".grid .card").first.wait_for()
            self.assertEqual(self.view(".count").inner_text(), "1 artiste · 1 album", view)

    def test_the_counters_of_the_other_libraries_do_not_change(self):
        self.open("#/l/series")
        self.view(".grid .card").first.wait_for()
        total = self.api("/api/library/series")["total"]
        self.assertEqual(self.view(".count").inner_text(), f"{total} série" + ("s" if total > 1 else ""))


class TestMusicReleaseCounters(UiCase):
    """La ligne de compteurs de la musique sépare albums, EP et singles (« Discovery » de Daft Punk est un album sans type ; Air a deux EP et deux singles) ; un compteur d'EP ou de singles à zéro ne s'affiche pas."""

    @classmethod
    def add_media(cls, root):
        for year, title, kind in (("2000", "Maxi", "ep"), ("2001", "Court", "EP"), ("2002", "Face A", "single"), ("2003", "Face B", "single")):
            path = fixtures.write_flac(root / "srv" / "Musique" / "Air" / f"{year} - {title}" / "01 - Piste.flac", "Piste", title, "Air", 1, 1, year=year, genre="Pop")
            fixtures.add_tags(path, ("RELEASETYPE", kind))

    def choose(self, view):
        self.api("/api/me/settings", {"music_view": view})
        self.addCleanup(lambda: self.api("/api/me/settings", {"music_view": "albums"}))

    def counter(self):
        self.view(".grid .card").first.wait_for()
        return self.view(".count")

    def test_the_line_gives_the_albums_the_eps_and_the_singles_in_both_views(self):
        for view in ("albums", "artists"):
            with self.subTest(view=view):
                self.choose(view)
                self.open("#/l/musique")
                expect(self.counter()).to_have_text("2 artistes · 1 album · 2 EP · 2 singles")         # « EP » ne prend pas de s

    def test_a_count_at_zero_hides_the_eps_and_the_singles_but_never_the_albums(self):
        for view in ("albums", "artists"):
            with self.subTest(view=view):
                self.choose(view)
                self.open("#/l/musique?genre=Electronic")
                expect(self.counter()).to_have_text("1 artiste · 1 album")
                self.open("#/l/musique")
                self.counter()
                self.view(".tools input").fill("face a")
                expect(self.view(".count")).to_have_text("1 artiste · 0 album · 1 single")

    def test_without_the_new_fields_the_line_stays_the_old_one(self):
        def old(route):
            response = route.fetch()
            out = response.json()
            out.pop("eps", None), out.pop("singles", None)
            route.fulfill(response=response, json=out)
        self.page.route("**/api/library/musique*", old)
        self.open("#/l/musique")
        expect(self.counter()).to_have_text("2 artistes · 1 album")

    def test_the_line_breaks_between_two_counters_never_inside_one(self):
        self.use_context(viewport={"width": 390, "height": 800}, has_touch=True)
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('phone'))")
        self.open("#/l/musique")
        count = self.counter()
        expect(count).to_have_text("2 artistes · 1 album · 2 EP · 2 singles")
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
        count.evaluate("el => { el.style.width = '7em'; }")                                        # trop étroit pour deux compteurs : chacun va à la ligne en entier
        lines = count.locator("span").evaluate_all("els => els.map(e => e.getClientRects().length)")
        self.assertEqual(lines, [1, 1, 1, 1])
        self.assertGreater(count.evaluate("el => el.getBoundingClientRect().height / parseFloat(getComputedStyle(el).lineHeight || 20)"), 1.5)

    def test_the_line_is_in_english(self):
        self.context.add_cookies([{"name": "hub_lang", "value": "en", "url": self.base}])
        self.page.add_init_script("localStorage.setItem('hub.lang', JSON.stringify('en'))")
        self.open("#/l/musique")
        expect(self.counter()).to_have_text("2 artists · 1 album · 2 EPs · 2 singles")
        self.view(".tools input").fill("face a")
        expect(self.view(".count")).to_have_text("1 artist · 0 albums · 1 single")
        self.view(".tools input").fill("maxi")
        expect(self.view(".count")).to_have_text("1 artist · 0 albums · 1 EP")


class TestAlbumEditUi(UiCase):
    """L'administrateur corrige un album depuis sa fiche (« Modifier l'album » : titre, année, genres, label, type ; « Changer la pochette » et « Rétablir la pochette ») : tout vit dans la base du hub, rien dans la médiathèque. Hors télé, et seulement l'administrateur."""

    ALL_NULL = {"title": None, "year": None, "genres": None, "label": None, "type": None, "poster": None}

    def setUp(self):
        super().setUp()
        self.album = self.item("musique", "Discovery")
        self.addCleanup(lambda: self.api(f"/api/item/{self.album['id']}/edit", self.ALL_NULL))          # la classe partage une médiathèque : le test rétablit tout

    def sheet(self):
        return self.api("/api/item/" + self.album["id"])

    def open_sheet(self):
        self.open("#/i/" + self.album["id"])
        self.view(".trk").first.wait_for()

    def open_form(self):
        self.open_sheet()
        self.view(".actions [data-key=album-edit]").click()
        return self.shown_form()

    def field(self, form, label):
        return form.locator(".flab", has_text=label).locator("input")

    def save(self, form):
        with self.page.expect_response(lambda r: r.url.endswith("/edit")):
            form.locator(".btn", has_text="Enregistrer").click()
        expect(self.page.locator(".menu.form")).to_have_count(0)

    def served(self):
        return urllib.request.urlopen(self.base + "/img/item/" + self.album["id"]).read()

    def as_ordinary_account(self, hash):
        self.open("#/search")
        self.page.evaluate("Hub.session.auth = true; Hub.session.user = { id: 'x', name: 'bob', role: 'user' }; location.hash = " + json.dumps(hash))

    def test_the_title_and_a_genre_are_corrected_and_the_sheet_and_the_list_show_it(self):
        self.open("#/l/musique")
        self.view(".grid .card", has_text="Discovery").click()
        self.view(".trk").first.wait_for()
        self.view(".actions [data-key=album-edit]").click()
        form = self.shown_form()
        expect(form).to_contain_text("La correction ne vaut que dans le hub. Pour corriger le fichier, passe par l’atelier.")
        expect(self.field(form, "Titre")).to_have_value("Discovery")
        expect(self.field(form, "Année")).to_have_value("2001")
        expect(self.field(form, "Genres")).to_have_value("Electronic")
        self.field(form, "Titre").fill("Discovery (corrigé)")
        self.field(form, "Genres").fill("Electronic, House")
        self.save(form)
        expect(self.view(".info h1")).to_have_text("Discovery (corrigé)")
        expect(self.view(".info .genres a")).to_have_text(["Electronic", "House"])
        self.assertEqual(self.sheet()["edited"], ["title", "genres"])
        self.page.go_back()                                                          # la liste gardée derrière la fiche se relit au retour
        expect(self.view(".grid .card", has_text="Discovery (corrigé)")).to_have_count(1)
        self.open("#/l/musique?genre=House")
        expect(self.view(".grid .card", has_text="Discovery (corrigé)")).to_have_count(1)

    def test_a_field_left_as_it_was_is_not_sent(self):
        form = self.open_form()
        self.field(form, "Label").fill("Virgin")
        self.save(form)
        self.assertEqual(self.sheet()["edited"], ["label"])

    def put_back(self, row):
        """Le titre et les genres lus dans les fichiers, remis après les corrections : une correction rétablie rend ce qu'elle a gardé comme valeur d'origine."""
        self.api(f"/api/item/{self.album['id']}/edit", self.ALL_NULL)
        self.run_.hub.db.execute("UPDATE items SET title=?, genres=? WHERE id=?", (row[0], row[1], self.album["id"]))

    def test_a_field_left_alone_is_not_sent_even_when_its_text_has_odd_spaces(self):
        """Le formulaire normalise les espaces de ce qu'il rend (espace insécable, fine insécable, doubles) : un champ que l'administrateur n'a pas touché ne doit pas partir pour autant."""
        row = self.run_.hub.db.execute("SELECT title, genres FROM items WHERE id=?", (self.album["id"],)).fetchone()
        self.addCleanup(self.put_back, row)
        self.run_.hub.db.execute("UPDATE items SET title=?, genres=? WHERE id=?", ("Discovery : live", json.dumps(["Electronic", "House Music", "Deep  Funk"]), self.album["id"]))
        form = self.open_form()
        self.field(form, "Année").fill("1999")
        with self.page.expect_response(lambda r: r.url.endswith("/edit")) as sent:
            form.locator(".btn", has_text="Enregistrer").click()
        self.assertEqual(sent.value.request.post_data_json, {"year": "1999"})
        expect(self.page.locator(".menu.form")).to_have_count(0)
        self.assertEqual(self.sheet()["edited"], ["year"])

    def test_restoring_one_field_keeps_what_was_typed_in_the_others(self):
        self.api(f"/api/item/{self.album['id']}/edit", {"title": "Autre titre"})
        form = self.open_form()
        self.field(form, "Label").fill("  Virgin   Records ")
        self.field(form, "Genres").fill("Electronic")             # tel qu'il était : rien à envoyer
        with self.page.expect_response(lambda r: r.url.endswith("/edit")) as sent:
            form.locator("[data-key=restore-title]").click()
        self.assertEqual(sent.value.request.post_data_json, {"title": None, "label": "Virgin Records"})
        expect(self.page.locator(".menu.form")).to_have_count(0)
        expect(self.view(".info h1")).to_have_text("Discovery")
        self.assertEqual(self.sheet()["edited"], ["label"])

    def test_restoring_the_release_type_keeps_what_was_typed_in_the_fields(self):
        self.api(f"/api/item/{self.album['id']}/edit", {"type": "ep"})
        form = self.open_form()
        self.field(form, "Année").fill("1999")
        with self.page.expect_response(lambda r: r.url.endswith("/edit")) as sent:
            form.locator("[data-key=restore-type]").click()
        self.assertEqual(sent.value.request.post_data_json, {"type": None, "year": "1999"})
        expect(self.page.locator(".menu.form")).to_have_count(0)
        self.assertEqual(self.sheet()["edited"], ["year"])

    def test_the_restore_buttons_have_their_own_room_and_a_big_target_on_a_phone_and_a_tablet(self):
        self.api(f"/api/item/{self.album['id']}/edit", {"title": "Autre titre", "year": 1999, "genres": ["Rock"], "label": "Virgin", "type": "ep"})
        for device, width in (("phone", 360), ("tablet", 800)):
            with self.subTest(device=device):
                context = self.browser.new_context(viewport={"width": width, "height": 800}, has_touch=True)
                self.addCleanup(context.close)
                context.add_init_script(f"localStorage.setItem('hub.device', JSON.stringify('{device}'))")
                self.page = context.new_page()
                self.page.on("pageerror", lambda e: self.errors.append(str(e)))
                watch_requests(self, self.page)
                form = self.open_form()
                self.assertEqual(self.page.evaluate("document.documentElement.getAttribute('data-device')"), device)
                expect(form.locator("[data-key^=restore-]")).to_have_count(5)
                crossings = form.evaluate("""form => {
                    var out = [], hit = function (a, b) { return a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom; };
                    form.querySelectorAll('.fld').forEach(function (fld) {
                        var button = fld.querySelector('.restore').getBoundingClientRect(), what = fld.querySelector('.restore').dataset.key;
                        if (button.height < 40) out.push(what + ' trop basse : ' + button.height);
                        var rects = [];
                        Array.prototype.forEach.call(fld.children, function (kid) {
                            if (kid.classList.contains('restore')) return;
                            var range = document.createRange();
                            range.selectNodeContents(kid);                                   // chaque ligne de texte, chaque champ, chaque puce
                            rects = rects.concat(Array.prototype.slice.call(range.getClientRects()), Array.prototype.map.call(kid.querySelectorAll('input, .chip'), function (e) { return e.getBoundingClientRect(); }));
                        });
                        rects.forEach(function (r) { if (r.width && hit(button, r)) out.push(what + ' recouvre un voisin'); });
                    });
                    return out;
                }""")
                self.assertEqual(crossings, [])
                self.assertFalse(self.page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth"))

    def test_restore_gives_back_the_value_of_the_tags_one_field_at_a_time(self):
        self.api(f"/api/item/{self.album['id']}/edit", {"title": "Autre titre", "year": 1999})
        form = self.open_form()
        expect(self.field(form, "Titre")).to_have_value("Autre titre")
        expect(form.locator("[data-key=restore-title]")).to_have_text("Rétablir")
        expect(form.locator("[data-key=restore-year]")).to_have_text("Rétablir")
        expect(form.locator("[data-key^=restore-]")).to_have_count(2)                # ni genres, ni label, ni type : rien n'y est corrigé
        with self.page.expect_response(lambda r: r.url.endswith("/edit")) as sent:
            form.locator("[data-key=restore-title]").click()
        self.assertEqual(sent.value.request.post_data_json, {"title": None})
        expect(self.page.locator(".menu.form")).to_have_count(0)
        expect(self.view(".info h1")).to_have_text("Discovery")
        self.assertEqual(self.sheet()["edited"], ["year"])
        self.assertEqual(self.sheet()["year"], "1999")

    def test_a_release_type_changed_to_ep_changes_the_line_and_the_counters(self):
        form = self.open_form()
        expect(form.locator(".chip")).to_have_text(["✓Album", "✓EP", "✓Single", "✓Compilation", "✓Live", "✓Bande originale", "✓Remix"])
        form.locator("[data-key=ae-type-ep]").click()
        expect(form.locator("[data-key=ae-type-ep]")).to_have_attribute("aria-pressed", "true")
        self.save(form)
        expect(self.view(".info .meta")).to_contain_text("EP")
        self.assertEqual(self.sheet()["release_types"][0], "ep")
        self.open("#/l/musique")
        self.view(".grid .card").first.wait_for()
        expect(self.view(".count")).to_have_text("1 artiste · 0 album · 1 EP")

    def test_a_refused_bound_shows_its_message_in_the_window(self):
        form = self.open_form()
        self.field(form, "Année").fill("12")
        form.locator(".btn", has_text="Enregistrer").click()
        expect(form.locator(".formerr")).to_have_text("année : quatre chiffres, de 1000 à l'an prochain")
        expect(form).to_be_visible()
        self.assertEqual(self.sheet()["edited"], [])
        self.errors[:] = [e for e in self.errors if "status of 400" not in e]        # le navigateur journalise la réponse refusée : c'est voulu ici

    def test_there_is_nothing_to_correct_for_an_ordinary_account(self):
        self.as_ordinary_account("#/i/" + self.album["id"])
        self.view(".trk").first.wait_for()
        expect(self.view(".actions .btn").first).to_be_visible()
        for key in ("album-edit", "poster", "poster-reset"):
            expect(self.view(f"[data-key={key}]")).to_have_count(0)

    def test_there_is_nothing_to_correct_on_the_tv(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.open_sheet()
        expect(self.view(".actions .btn").first).to_be_visible()
        for key in ("album-edit", "poster", "poster-reset"):
            expect(self.view(f"[data-key={key}]")).to_have_count(0)

    def test_the_chosen_cover_is_shown_and_giving_it_back_removes_it(self):
        chosen = solid_png(60, 60)
        original = self.served()
        self.open_sheet()
        expect(self.view("[data-key=poster-reset]")).to_have_count(0)                # rien à rétablir tant qu'aucune pochette n'est choisie
        with self.page.expect_file_chooser() as chooser:
            self.view(".actions .btn", has_text="Changer la pochette").click()
        chooser.value.set_files(files=[{"name": "pochette.png", "mimeType": "image/png", "buffer": chosen}])
        reset = self.view(".actions [data-key=poster-reset]")
        expect(reset).to_have_text("Rétablir la pochette")
        self.assertEqual(self.served(), chosen)
        self.assertEqual(self.sheet()["edited"], ["poster"])
        expect(self.view(".hero .poster img")).to_have_js_property("naturalWidth", 60)      # l'image choisie est chargée dans l'en-tête, pas celle d'avant
        self.page.evaluate("location.hash = '#/l/musique'")
        expect(self.view(".grid .card", has_text="Discovery").locator(".poster img")).to_have_js_property("naturalWidth", 60)      # et sur la carte de la liste
        self.page.go_back()
        self.view(".actions [data-key=poster-reset]").wait_for()
        reset.click()
        self.page.locator(".menu .btn.danger").click()
        expect(reset).to_have_count(0)
        expect(self.view(".actions .btn", has_text="Changer la pochette")).to_be_focused()
        self.assertEqual(self.served(), original)
        self.assertEqual(self.sheet()["edited"], [])

    def test_the_focus_goes_to_change_the_cover_even_when_the_sheet_is_redrawn_under_the_window(self):
        with self.page.expect_file_chooser() as chooser:
            self.open_sheet()
            self.view(".actions .btn", has_text="Changer la pochette").click()
        chooser.value.set_files(files=[{"name": "pochette.png", "mimeType": "image/png", "buffer": solid_png(60, 60)}])
        reset = self.view(".actions [data-key=poster-reset]")
        reset.wait_for()
        self.page.evaluate("location.hash = '#/l/musique'")
        self.view(".grid .card").first.wait_for()
        held, sheet = [], re.compile(rf"/api/item/{self.album['id']}$")
        self.page.route(sheet, lambda route: held.append(route))
        with self.page.expect_request(sheet):                       # Retour montre la fiche gardée et la relit : la réponse attend
            self.page.go_back()
        reset.click()
        self.page.locator(".menu .btn.danger").wait_for()
        self.page.evaluate("document.querySelector('[data-key=poster-reset]').setAttribute('data-old', '1')")
        held[0].continue_()
        expect(self.page.locator("[data-old]")).to_have_count(0)    # redessinée sous la fenêtre
        self.page.unroute(sheet)
        self.page.locator(".menu .btn.danger").click()
        expect(reset).to_have_count(0)
        expect(self.view(".actions .btn", has_text="Changer la pochette")).to_be_focused()

    def test_in_english_the_buttons_the_form_and_the_refusal_are_translated(self):
        self.api(f"/api/item/{self.album['id']}/edit", {"title": "Autre titre"})
        self.page.context.add_cookies([{"name": "hub_lang", "value": "en", "url": self.base}])
        self.open_sheet()
        expect(self.view(".actions [data-key=album-edit]")).to_have_text("Edit album")
        expect(self.view(".actions", has_text="Change cover")).to_be_visible()
        self.view(".actions [data-key=album-edit]").click()
        form = self.shown_form()
        expect(form).to_contain_text("This correction only applies in the hub. To fix the file itself, use the workshop.")
        expect(form.locator("[data-key=restore-title]")).to_have_text("Restore")
        self.field(form, "Year").fill("12")
        form.locator(".btn", has_text="Save").click()
        expect(form.locator(".formerr")).to_have_text("year: four digits, from 1000 to next year")
        self.assertEqual(self.page.evaluate("Hub.missing"), [])
        self.errors[:] = [e for e in self.errors if "status of 400" not in e]


class TestMusicPreload(UiCase):
    """La piste suivante se charge dans un second <audio> pendant les dernières secondes de la piste en cours, puis les deux s'échangent à la fin.
    « Long » a trois pistes de 30 s : au départ, la fin est loin ; on y saute en plaçant `currentTime`, sans attendre."""

    TITLES = ("Un", "Deux", "Trois")
    ACTIVE = "document.getElementById('audio')"

    @classmethod
    def add_media(cls, root):
        for n, title in enumerate(cls.TITLES, 1):
            fixtures.write_flac(root / "srv" / "Musique" / "Air" / "2004 - Long" / f"{n:02d} - {title}.flac", title, "Long", "Air", n, 3, year="2004", seconds=30)

    def setUp(self):
        super().setUp()
        self.tracks = [e["id"] for e in self.entries("musique", "Long")]
        self.asked = []                                                        # (piste, instant) de chaque requête de fichier de l'album
        self.page.on("request", lambda r: self.asked.extend((t, time.monotonic()) for t in self.tracks if f"/media/{t}/file" in r.url))

    def begin(self):
        self.open("#/l/musique")
        card = self.view(".grid .card", has_text="Long")
        card.hover()
        card.locator(".qbtn").first.click()
        self.playing(0)

    def playing(self, n):
        """Attend que la piste `n` joue, dans l'élément actif."""
        expect(self.page.locator("#abar .ti")).to_have_text(self.TITLES[n])
        self.page.wait_for_function(f"(() => {{ var a = {self.ACTIVE}; return a.src.indexOf('/media/{self.tracks[n]}/file') >= 0 && !a.paused && a.currentTime > 0 && a.duration > 0; }})()")

    def near_end(self, left=1):
        self.page.evaluate(f"(() => {{ var a = {self.ACTIVE}; a.currentTime = a.duration - {left}; }})()")

    def asked_for(self, n):
        return [at for t, at in self.asked if t == self.tracks[n]]

    def active_players(self):
        return self.page.evaluate("Array.prototype.filter.call(document.querySelectorAll('audio'), function (a) { return !a.paused; }).length")

    def test_the_next_track_is_asked_before_the_end_of_the_current_one(self):
        self.begin()
        self.assertEqual(self.asked_for(1), [])                                 # 30 s restantes : rien n'est encore chargé
        self.page.evaluate(f"{self.ACTIVE}.pause()")                           # en pause, la piste ne peut pas finir : seul le préchargement demande la suivante
        with self.page.expect_request(lambda r: f"/media/{self.tracks[1]}/file" in r.url, timeout=10000):
            self.near_end(5)
        self.assertIn(f"/media/{self.tracks[0]}/file", self.page.evaluate(f"{self.ACTIVE}.src"))
        expect(self.page.locator("#abar .ti")).to_have_text("Un")
        self.assertEqual(self.active_players(), 0)                             # préchargée, pas jouée

    def test_at_the_end_the_next_track_plays_at_once_and_only_one_plays(self):
        self.begin()
        self.near_end(5)
        self.page.wait_for_function("(() => { var n = document.getElementById('audio-next'); return !!n && n.readyState >= 3; })()")
        before = len(self.asked_for(1))
        self.near_end(0.3)
        self.playing(1)
        self.assertEqual(self.active_players(), 1)
        self.assertTrue(self.page.evaluate("document.getElementById('audio-next').paused && !document.getElementById('audio-next').getAttribute('src')"))
        self.assertGreaterEqual(before, 1)

    def test_a_manual_jump_cancels_the_preload(self):
        self.begin()
        with self.page.expect_request(lambda r: f"/media/{self.tracks[1]}/file" in r.url):
            self.near_end(5)
        self.page.locator("#abar [aria-label=\"File d’attente\"]").click()
        self.page.locator(".menu.queue .qrow").nth(2).locator(".qt").click()         # saute à la piste 3
        jumped = time.monotonic()
        self.playing(2)
        self.assertEqual(self.page.evaluate("(() => { var n = document.getElementById('audio-next'); return [n.getAttribute('src'), n.networkState]; })()"), [None, 0])   # NETWORK_EMPTY : plus rien ne charge
        self.page.wait_for_function(f"{self.ACTIVE}.currentTime > 0.5")
        self.assertEqual([at for at in self.asked_for(1) if at > jumped], [])     # pas de nouvelle requête vers l'ancienne suivante
        self.assertEqual(self.active_players(), 1)

    def test_the_queue_changing_under_the_preload_cancels_it(self):
        self.begin()
        with self.page.expect_request(lambda r: f"/media/{self.tracks[1]}/file" in r.url):
            self.near_end(5)
        self.page.locator("#abar [aria-label=\"File d’attente\"]").click()
        self.page.locator(".menu.queue [aria-label=\"Retirer de la file\"]").nth(1).click()     # la suivante quitte la file
        self.page.wait_for_function("!document.getElementById('audio-next').getAttribute('src')")
        self.page.keyboard.press("Escape")
        self.near_end(0.3)
        self.playing(1 + 1)                                                    # c'est « Trois » qui suit

    def test_never_more_than_two_audio_elements_after_several_tracks(self):
        self.begin()
        for n in (1, 2):
            self.near_end(5)
            self.page.wait_for_function("(() => { var n = document.getElementById('audio-next'); return !!n && !!n.getAttribute('src'); })()")
            self.near_end(0.3)
            self.playing(n)
            self.assertEqual(self.active_players(), 1)
        self.assertEqual(self.page.evaluate("document.querySelectorAll('audio').length"), 2)

    def test_when_the_browser_refuses_the_preloaded_element_the_next_track_still_plays(self):
        """Safari (iPhone, iPad) n'autorise la lecture sans geste que sur un élément déjà joué : le second <audio> se voit refuser `play()`. La suivante joue alors dans l'ancien élément, comme avant le préchargement."""
        self.begin()
        self.page.evaluate("() => { document.getElementById('audio-next').play = function () { return Promise.reject(new DOMException('refusé', 'NotAllowedError')); }; }")
        self.near_end(5)
        self.page.wait_for_function("!!document.getElementById('audio-next').getAttribute('src')")
        self.near_end(0.3)
        self.playing(1)
        self.assertEqual(self.active_players(), 1)
        self.assertEqual(self.page.evaluate("document.querySelectorAll('audio').length"), 2)
        self.assertTrue(self.page.evaluate("!document.getElementById('audio-next').getAttribute('src')"))       # l'élément refusé s'est vidé : il resservira

    def test_volume_and_speed_follow_the_track_that_plays(self):
        self.begin()
        self.page.locator("#abar .btn.spd").click()
        self.page.locator(".veil .opt", has_text="1,5×").click()
        self.page.wait_for_selector(".veil", state="detached")
        self.page.locator("#abar .vol").fill("0.3")
        self.near_end(5)
        self.page.wait_for_function("!!document.getElementById('audio-next').getAttribute('src')")
        self.near_end(0.3)
        self.playing(1)
        self.assertEqual(self.page.evaluate(f"[{self.ACTIVE}.playbackRate, {self.ACTIVE}.volume]"), [1.5, 0.3])
        self.page.locator("#abar .vol").fill("0.6")
        self.assertEqual(self.page.evaluate(f"{self.ACTIVE}.volume"), 0.6)
        expect(self.page.locator("#abar .btn.spd")).to_have_text("1,5×")


class TestCollaborationsUi(UiCase):
    """Un album en collaboration (« Daft Punk & Poppy », dans le dossier de Daft Punk ; Poppy n'a pas de dossier) : la section « Collaborations » de chaque fiche, et les noms crédités de l'album qui mènent chacun à sa fiche. Muse n'a pas de collaboration."""

    @classmethod
    def add_media(cls, root):
        music = root / "srv" / "Musique"
        path = fixtures.write_flac(music / "Daft Punk" / "2013 - Duo" / "01 - Ensemble.flac", "Ensemble", "Duo", "Daft Punk & Poppy", 1, 1, year="2013")
        fixtures.add_tags(path, ("ALBUMARTISTS", "Daft Punk"), ("ALBUMARTISTS", "Poppy"))
        (path.parent / "cover.png").write_bytes(fixtures.PNG)
        remix = fixtures.write_flac(music / "Daft Punk" / "2014 - Remix" / "01 - Remix.flac", "Remix", "Remix", "DP feat. P", 1, 1, year="2014")       # une étiquette qui n'écrit pas les noms en entier
        fixtures.add_tags(remix, ("ALBUMARTISTS", "Daft Punk"), ("ALBUMARTISTS", "Poppy"))
        fixtures.write_flac(music / "Muse" / "2003 - Absolution" / "01 - Time.flac", "Time", "Absolution", "Muse", 1, 1, year="2003")
        for title, label, names in cls.LABELS:             # à la racine : aucun artiste de dossier ne les compte
            path = fixtures.write_flac(music / f"2020 - {title}" / "01 - Piste.flac", "Piste", title, label, 1, 1, year="2020")
            fixtures.add_tags(path, *[("ALBUMARTISTS", n) for n in names])

    # (album, ALBUMARTIST, ALBUMARTISTS) : des étiquettes où retrouver les noms crédités demande du soin.
    LABELS = (("Ordre", "Beta & Alpha", ["Alpha", "Beta"]),                                     # pas dans l'ordre des crédits
              ("Mot", "Gammaland feat. Gamma & Delta", ["Gamma", "Delta"]),                    # « Gamma » dans un autre mot
              ("Prefixe", "Epsilon Zeta & Epsilon", ["Epsilon", "Epsilon Zeta"]),              # un nom qui commence un autre
              ("Kana", "宇多田ヒカル & Omega", ["ヒカル", "Omega"]),                            # une écriture sans majuscules
              ("Casse", "SIGMA & ÉTA", ["Sigma", "Eta"]),                                       # majuscules et accents
              ("Trait", "Kilo-Lima & Mike", ["Kilo", "Mike"]),                                  # « Kilo » dans un nom à trait d'union
              ("Apostrophe", "Romeo’s & Sierra", ["Romeo", "Sierra"]),                          # « Romeo » dans un nom à apostrophe
              ("Compose", "Oscar-Papa & Quebec", ["Oscar-Papa", "Quebec"]),                     # un nom crédité à trait d'union, lui
              ("Hangul", "한 & 할", ["할", "한"]),                                               # deux syllabes de même consonne initiale
              ("Devanagari", "कमला & Xray", ["कमल", "Xray"]),                                    # « कमल » suivi d'un signe de voyelle : le mot continue
              ("Grec", "ΟΔΥΣΣΕΑΣ & Yoke", ["Οδυσσέας", "Yoke"]),                                # le sigma final du crédit, en capitale dans l'étiquette
              ("Turc", "KIRAÇ & Zoom", ["Kıraç", "Zoom"]),                                      # le i sans point du crédit, en capitale dans l'étiquette
              ("Nfd", unicodedata.normalize("NFD", "Ébène") + " & Nu", ["Ébène", "Nu"]),        # accents écrits à part dans l'étiquette (macOS), pas dans le crédit
              ("Colle", "Tango-Uniform", ["Tango", "Uniform"]),                                 # deux crédités reliés par un trait d'union, sans espace
              ("Astral", "\U00020bb7野 & Victor", ["野", "Victor"]),                            # « 野 » après une lettre codée sur deux unités (𠮷)
              ("Cyrillique", "Ий & Ии", ["Ии", "Ий"]),                                          # deux noms qui ne diffèrent que d'une brève
              ("Homonymes", "Kirac & Kıraç", ["Kıraç", "Kirac"]),                               # deux artistes que l'interface compare pareil, que le serveur distingue
              ("Dakuten", "が & Hotel", ["が", "Hotel"]),                         # « が » écrit « か » suivi du dakuten à part
              ("Jamo", "한 & India", ["한", "India"]),                     # « 한 » écrit en trois lettres coréennes séparées
              ("Tiret", "Kilo–Lima & Mike", ["Kilo", "Mike"]),                             # « Kilo » dans un nom à tiret typographique
              ("Apostrophe2", "Romeoʼs & Sierra", ["Romeo", "Sierra"]),                    # « Romeo » dans un nom à apostrophe « ʼ »
              ("Longueur", "Alpha Beta & Alpha", ["Alpha", "alpha beta"]),                      # le nom long n'est pas écrit à l'identique, le court l'est
              ("Okina", "TangoʼUniform", ["Tango", "Uniform"]),                            # « ʼ » est une lettre : « TangoʼUniform » est un seul mot
              ("Nakaguro", "宇多田ヒカル・Omega", ["宇多田ヒカル", "Omega"]),                # le point médian japonais sépare deux noms
              ("Arabe", "علي، سعيد", ["علي", "سعيد"]),                                       # la virgule arabe
              ("Maqaf", "אבי־דני", ["אבי", "דני"]),                                         # le trait d'union hébreu
              ("Emoji", "Sept\U0001f3b5Huit", ["Sept", "Huit"]),                                # un émoji entre deux noms
              ("Coeur", "Neuf❤️Dix", ["Neuf", "Dix"]),                                 # un émoji suivi de son sélecteur de variante
              ("Ordinal", "Xª & Bravo", ["X", "Bravo"]),                                         # « ª » est une lettre sans majuscule : « Xª » est un mot
              ("Exposant", "Ten² & Bravo", ["Ten", "Bravo"]),                                    # « ² » est un chiffre : « Ten² » est un mot
              ("Insecable", "Alpha Beta & Gamma", ["Alpha Beta", "Gamma"]),                # un espace insécable dans un nom
              ("Double", "Delta  Epsilon & Gamma", ["Delta Epsilon", "Gamma"]),                 # un double espace dans un nom
              ("Elision", "Orchestre de l'Opéra & Choeur", ["Opéra", "Choeur"]),                # une élision avant un nom crédité
              ("TraitGauche", "Kilo-Lima & Mike", ["Lima", "Mike"]),                            # « Lima » à la fin d'un nom à trait d'union
              ("Philharmonie", "Orchestre Philharmonique et Grand Chœur Symphonique de la Radio Nationale Française & Whisky",
               ["Orchestre Philharmonique et Grand Chœur Symphonique de la Radio Nationale Française", "Whisky"]),       # un nom plus long qu'un écran de téléphone
              ("Longue", "Alpha Beta Gamma featuring Delta Epsilon & Zeta Eta Theta Iota Kappa", ["Alpha Beta Gamma", "Delta Epsilon", "Zeta Eta Theta Iota Kappa"]))

    def setUp(self):
        super().setUp()
        self.duo = self.item("musique", "Duo")
        self.dp, self.poppy = (c["id"] for c in self.duo["credits"])

    def sheet(self, artist):
        self.open(f"#/artist/musique/{artist}")
        self.view(".info h1").wait_for()

    def section(self, title):
        return self.view("section", has=self.page.locator("h2", has_text=re.compile(f"^{title}$")))

    def test_the_main_artist_sheet_lists_the_collaboration_apart_and_counts_it(self):
        self.sheet(self.dp)
        self.assertEqual(self.section("Albums").locator(".card .t").all_inner_texts(), ["Discovery"])
        self.assertEqual(self.section("Collaborations").locator(".card .t").all_inner_texts(), ["Duo", "Remix"])
        self.assertIn("1 album · 2 collaborations", self.view(".info p.credit, .info p.meta").all_inner_texts()[-1])
        self.assertEqual(self.errors, [])

    def test_the_collaboration_card_opens_its_album_from_the_keyboard(self):
        self.sheet(self.dp)
        self.section("Collaborations").locator(".card").first.focus()
        self.page.keyboard.press("Enter")
        self.page.wait_for_url(f"**#/i/{self.duo['id']}")

    def test_an_artist_without_collaboration_has_no_such_section(self):
        self.sheet(self.api("/api/item/" + self.item("musique", "Absolution")["id"])["artist_id"])
        self.assertEqual(self.section("Albums").locator(".card .t").all_inner_texts(), ["Absolution"])
        self.assertEqual(self.section("Collaborations").count(), 0)

    def test_a_participant_sheet_opens_with_the_cover_of_the_collaboration(self):
        self.sheet(self.poppy)
        self.assertEqual(self.view(".info h1").inner_text(), "Poppy")
        self.assertEqual(self.section("Collaborations").locator(".card .t").all_inner_texts(), ["Duo", "Remix"])
        self.assertEqual(self.section("Albums").count(), 0)
        self.assertIn(f"/img/item/{self.duo['id']}", self.view(".hero-in .sq.big").first.evaluate("e => e.outerHTML"))
        self.assertIn("2 collaborations", self.view(".info").inner_text())
        self.assertNotIn("album", self.view(".info p.credit, .info p.meta").all_inner_texts()[-1])         # pas de « 0 album »
        self.assertEqual(self.errors, [])

    def test_the_credited_names_of_the_album_lead_to_each_sheet(self):
        self.open("#/i/" + self.duo["id"])
        line = self.view(".info p.credit", has=self.page.locator("a.f"))
        line.wait_for()
        self.assertEqual(line.inner_text(), "Daft Punk & Poppy")                   # le texte d'ALBUMARTIST, tel quel
        self.assertEqual(line.locator("a.f").all_inner_texts(), ["Daft Punk", "Poppy"])
        line.locator("a.f", has_text="Poppy").click()
        self.shown(f"#/artist/musique/{self.poppy}")
        self.page.go_back()
        self.view(".info p.credit a.f", has_text="Daft Punk").click()
        self.shown(f"#/artist/musique/{self.dp}")

    def test_on_a_tv_the_arrows_go_from_one_credited_name_to_the_next(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.open("#/i/" + self.duo["id"])
        self.view(".info p.credit a.f", has_text="Daft Punk").focus()
        self.press("ArrowRight")
        self.assertEqual(self.page.evaluate("document.activeElement.textContent.trim()"), "Poppy")
        self.page.keyboard.press("Enter")
        self.shown(f"#/artist/musique/{self.poppy}")

    def test_credited_names_missing_from_the_label_follow_it(self):
        self.open("#/i/" + self.item("musique", "Remix")["id"])
        line = self.view(".info p.credit", has=self.page.locator("a.f"))
        line.wait_for()
        self.assertEqual(line.inner_text(), "DP feat. P · Daft Punk · Poppy")
        self.assertEqual(line.locator("a.f").all_inner_texts(), ["Daft Punk", "Poppy"])

    # D'un texte à l'autre, en pixels : le cadre d'un lien compterait son retrait.
    TEXT_BOX = "n => { var r = document.createRange(); r.selectNodeContents(n); return r.getBoundingClientRect(); }"

    def credit_line_on(self, device, viewport, album, prepare=None):
        """La ligne des artistes de l'album `album`, sur l'appareil `device`, dans une fenêtre neuve ; `prepare(page)` agit sur la fenêtre avant l'ouverture (intercepter une réponse)."""
        self.use_context(viewport=viewport)
        self.page.add_init_script(f"localStorage.setItem('hub.device', JSON.stringify('{device}'))")
        if prepare:
            prepare(self.page)
        self.open("#/i/" + album)
        line = self.view(".info p.credit", has=self.page.locator("a.f"))
        line.wait_for()
        return line

    def assertFlushWithGenres(self):
        """La ligne des artistes commence là où commencent les genres, au-dessus (son premier nom, ou le texte qui le précède)."""
        genres = self.view(".info .genres").evaluate(f"p => ({self.TEXT_BOX})(p).left")
        start = self.view(".info p.credit", has=self.page.locator("a.f")).evaluate(f"p => ({self.TEXT_BOX})(p.firstChild).left")
        self.assertLess(abs(genres - start), 1)

    DEVICES = (("pc", {"width": 1920, "height": 1080}), ("tablet", {"width": 1024, "height": 768}), ("phone", {"width": 390, "height": 844}))

    def test_the_credit_line_reads_without_gaps_and_flush_with_the_genres_on_every_device(self):
        for title, text in (("Duo", "Daft Punk & Poppy"), ("Remix", "DP feat. P · Daft Punk · Poppy")):          # Remix : des noms absents de l'étiquette, à la suite après « · »
            for device, viewport in self.DEVICES:
                with self.subTest(album=title, device=device):
                    line = self.credit_line_on(device, viewport, self.item("musique", title)["id"])
                    self.assertEqual(line.inner_text(), text)
                    gaps = line.evaluate(f"""p => {{ var box = {self.TEXT_BOX}, out = [];
                        p.querySelectorAll('a.f').forEach(a => {{ if (a.nextSibling && a.nextSibling.nodeType === 3) out.push(box(a.nextSibling).left - box(a).right); }});
                        return out; }}""")
                    self.assertEqual(len(gaps), 1)                               # « Daft Punk » est suivi de « & » ou de « · » ; « Poppy » finit la ligne
                    self.assertLess(abs(gaps[0]), 1)                             # rien entre le nom et ce qui le suit
                    self.assertFlushWithGenres()

    def credit_parts(self, title, prepare=None):
        """[(texte ou lien, ce qu'il dit)] de la ligne des artistes de l'album `title`, dans l'ordre ; chaque lien porte l'identifiant de la fiche où il mène."""
        line = self.credit_line_on("pc", dict(self.DEVICES)["pc"], self.item("musique", title)["id"], prepare)
        return line.evaluate("p => [...p.childNodes].map(n => n.nodeType === 3 ? ['texte', n.textContent] : ['lien', n.textContent, n.getAttribute('href').split('/').pop()])")

    def ids(self, title):
        """{nom crédité: identifiant de sa fiche} de l'album `title`, d'après le serveur."""
        return {c["name"]: c["id"] for c in self.item("musique", title)["credits"]}

    def test_names_written_in_another_order_than_the_credits_are_each_linked_in_place(self):
        ids = self.ids("Ordre")
        self.assertEqual(self.credit_parts("Ordre"), [["lien", "Beta", ids["Beta"]], ["texte", " & "], ["lien", "Alpha", ids["Alpha"]]])          # ni nom en double, ni « · » à la fin

    def test_a_name_is_linked_where_it_is_a_whole_word_only(self):
        ids = self.ids("Mot")
        self.assertEqual(self.credit_parts("Mot"), [["texte", "Gammaland feat. "], ["lien", "Gamma", ids["Gamma"]], ["texte", " & "], ["lien", "Delta", ids["Delta"]]])

    def test_a_name_that_begins_another_does_not_take_its_place(self):
        ids = self.ids("Prefixe")
        self.assertEqual(self.credit_parts("Prefixe"), [["lien", "Epsilon Zeta", ids["Epsilon Zeta"]], ["texte", " & "], ["lien", "Epsilon", ids["Epsilon"]]])

    def test_a_name_inside_a_word_of_a_script_without_capitals_is_not_linked_there(self):
        # Sous Chromium, qui connaît \p{L} ; une vieille télé qui ne le connaît pas donne la même ligne (test_an_old_tv_without_unicode_classes_draws_every_credit_line_like_chromium).
        ids = self.ids("Kana")
        self.assertEqual(self.credit_parts("Kana"), [["texte", "宇多田ヒカル & "], ["lien", "Omega", ids["Omega"]], ["texte", " · "], ["lien", "ヒカル", ids["ヒカル"]]])

    def test_a_label_in_capitals_or_with_accents_keeps_its_text_and_links_each_name(self):
        ids = self.ids("Casse")
        self.assertEqual(self.credit_parts("Casse"), [["lien", "SIGMA", ids["Sigma"]], ["texte", " & "], ["lien", "ÉTA", ids["Eta"]]])          # le texte de l'étiquette, tel quel

    def test_a_name_inside_a_word_joined_by_a_hyphen_or_an_apostrophe_is_not_linked_there(self):
        for title, word, name, other in (("Trait", "Kilo-Lima", "Kilo", "Mike"), ("Apostrophe", "Romeo’s", "Romeo", "Sierra"),
                                         ("Tiret", "Kilo–Lima", "Kilo", "Mike"), ("Apostrophe2", "Romeoʼs", "Romeo", "Sierra")):
            with self.subTest(album=title):
                ids = self.ids(title)
                self.assertEqual(self.credit_parts(title), [["texte", word + " & "], ["lien", other, ids[other]], ["texte", " · "], ["lien", name, ids[name]]])

    def test_a_name_followed_by_a_vowel_sign_is_inside_a_word(self):
        ids = self.ids("Devanagari")
        self.assertEqual(self.credit_parts("Devanagari"), [["texte", "कमला & "], ["lien", "Xray", ids["Xray"]], ["texte", " · "], ["lien", "कमल", ids["कमल"]]])

    def test_a_label_in_capitals_finds_a_greek_final_sigma_or_a_turkish_dotless_i(self):
        for title, label, name, other in (("Grec", "ΟΔΥΣΣΕΑΣ", "Οδυσσέας", "Yoke"), ("Turc", "KIRAÇ", "Kıraç", "Zoom")):
            with self.subTest(album=title):
                ids = self.ids(title)
                self.assertEqual(self.credit_parts(title), [["lien", label, ids[name]], ["texte", " & "], ["lien", other, ids[other]]])          # le texte de l'étiquette, tel quel

    def test_a_label_whose_accents_are_written_apart_links_its_names(self):
        ids, label = self.ids("Nfd"), unicodedata.normalize("NFD", "Ébène")
        self.assertEqual(self.credit_parts("Nfd"), [["lien", label, ids["Ébène"]], ["texte", " & "], ["lien", "Nu", ids["Nu"]]])          # le texte de l'étiquette, accents à part compris

    def test_two_credited_names_joined_by_a_hyphen_are_both_linked(self):
        ids = self.ids("Colle")
        self.assertEqual(self.credit_parts("Colle"), [["lien", "Tango", ids["Tango"]], ["texte", "-"], ["lien", "Uniform", ids["Uniform"]]])

    def test_a_letter_outside_the_basic_plane_belongs_to_the_word(self):
        ids = self.ids("Astral")
        self.assertEqual(self.credit_parts("Astral"), [["texte", "\U00020bb7野 & "], ["lien", "Victor", ids["Victor"]], ["texte", " · "], ["lien", "野", ids["野"]]])

    def test_cyrillic_names_differing_by_a_breve_are_each_linked(self):
        ids = self.ids("Cyrillique")
        self.assertEqual(ids["Ий"], ids["Ии"])                                   # le serveur en fait un seul artiste : aucun lien ne peut mener à la mauvaise fiche
        self.assertEqual(self.credit_parts("Cyrillique"), [["lien", "Ий", ids["Ий"]], ["texte", " & "], ["lien", "Ии", ids["Ии"]]])
        keys = self.view(".info p.credit a.f").evaluate_all("els => els.map(a => a.getAttribute('data-key'))")
        self.assertEqual(sorted(keys), sorted([f"credit-{ids['Ий']}", f"credit-{ids['Ий']}-2"]))          # le repère suit l'artiste ; un second lien vers la même fiche a le sien

    def test_two_names_that_compare_alike_each_link_to_their_own_sheet(self):
        ids = self.ids("Homonymes")
        self.assertNotEqual(ids["Kirac"], ids["Kıraç"])
        self.assertEqual(self.credit_parts("Homonymes"), [["lien", "Kirac", ids["Kirac"]], ["texte", " & "], ["lien", "Kıraç", ids["Kıraç"]]])        # le nom écrit à l'identique l'emporte

    def test_a_longer_name_keeps_its_place_even_when_only_a_shorter_one_is_written_identically(self):
        ids = self.ids("Longueur")
        self.assertEqual(self.credit_parts("Longueur"), [["lien", "Alpha Beta", ids["alpha beta"]], ["texte", " & "], ["lien", "Alpha", ids["Alpha"]]])

    def test_a_modifier_apostrophe_is_a_letter_not_a_link_between_two_names(self):
        ids = self.ids("Okina")
        self.assertEqual(self.credit_parts("Okina"), [["texte", "TangoʼUniform"], ["texte", " · "], ["lien", "Tango", ids["Tango"]], ["texte", " · "], ["lien", "Uniform", ids["Uniform"]]])

    # Une vieille télé sans \p{L} ni \p{M} : le constructeur RegExp refuse le drapeau « u », avant que l'interface se charge.
    WITHOUT_UNICODE = """(() => { var R = window.RegExp;
        window.RegExp = function (source, flags) { if (flags && flags.indexOf('u') >= 0) throw new SyntaxError('u'); return R(source, flags); };
        window.RegExp.prototype = R.prototype; })()"""

    def every_credit_line(self, titles, without_unicode):
        """{album: ce que dit sa ligne des artistes (voir credit_parts)}, dans une seule fenêtre de navigateur, avec ou sans \\p{L} ni \\p{M}."""
        self.use_context(viewport=dict(self.DEVICES)["pc"])
        if without_unicode:
            self.page.add_init_script(self.WITHOUT_UNICODE)
        out = {}
        for title in titles:
            hash = "#/i/" + self.item("musique", title)["id"]
            self.open(hash)
            self.shown(hash)
            line = self.view(".info p.credit", has=self.page.locator("a.f"))
            line.wait_for()
            out[title] = line.evaluate("p => [...p.childNodes].map(n => n.nodeType === 3 ? ['texte', n.textContent] : ['lien', n.textContent, n.getAttribute('href').split('/').pop()])")
        if without_unicode:
            self.assertFalse(self.page.evaluate("(() => { try { new RegExp('a', 'u'); return true; } catch (e) { return false; } })()"))       # la règle de secours a bien servi
        return out

    def test_an_old_tv_without_unicode_classes_draws_every_credit_line_like_chromium(self):
        titles = ["Duo", "Remix"] + [title for title, _, _ in self.LABELS]
        expected, fallback = self.every_credit_line(titles, False), self.every_credit_line(titles, True)          # deux fenêtres en tout, pas deux par album
        for title in titles:
            with self.subTest(album=title):
                self.assertEqual(fallback[title], expected[title])

    def test_separators_of_other_scripts_and_an_emoji_part_two_names(self):
        for title, first, sep, second in (("Nakaguro", "宇多田ヒカル", "・", "Omega"), ("Arabe", "علي", "، ", "سعيد"), ("Maqaf", "אבי", "־", "דני"), ("Emoji", "Sept", "\U0001f3b5", "Huit"),
                                          ("Coeur", "Neuf", "❤️", "Dix")):
            with self.subTest(album=title):
                ids = self.ids(title)
                self.assertEqual(self.credit_parts(title), [["lien", first, ids[first]], ["texte", sep], ["lien", second, ids[second]]])

    def test_a_no_break_or_double_space_inside_a_name_still_finds_it(self):
        for title, label, name in (("Insecable", "Alpha Beta", "Alpha Beta"), ("Double", "Delta  Epsilon", "Delta Epsilon")):
            with self.subTest(album=title):
                ids = self.ids(title)
                self.assertEqual(self.credit_parts(title), [["lien", label, ids[name]], ["texte", " & "], ["lien", "Gamma", ids["Gamma"]]])          # le texte de l'étiquette, tel quel

    def test_an_elision_before_a_name_does_not_hide_it_but_a_hyphen_does(self):
        ids = self.ids("Elision")
        self.assertEqual(self.credit_parts("Elision"), [["texte", "Orchestre de l'"], ["lien", "Opéra", ids["Opéra"]], ["texte", " & "], ["lien", "Choeur", ids["Choeur"]]])
        ids = self.ids("TraitGauche")
        self.assertEqual(self.credit_parts("TraitGauche"), [["texte", "Kilo-Lima & "], ["lien", "Mike", ids["Mike"]], ["texte", " · "], ["lien", "Lima", ids["Lima"]]])          # « Lima » n'est pas lié dans « Kilo-Lima »

    def test_a_mark_or_a_letter_written_apart_in_kana_or_hangul_links_its_name(self):
        for title, label, name, other in (("Dakuten", "が", "が", "Hotel"), ("Jamo", "한", "한", "India")):
            with self.subTest(album=title):
                ids = self.ids(title)
                self.assertEqual(self.credit_parts(title), [["lien", label, ids[name]], ["texte", " & "], ["lien", other, ids[other]]])

    def test_on_a_phone_a_credited_name_longer_than_the_screen_wraps_inside_the_line(self):
        line = self.credit_line_on("phone", dict(self.DEVICES)["phone"], self.item("musique", "Philharmonie")["id"])
        self.assertTrue(line.evaluate("p => p.scrollWidth <= p.clientWidth + 1"))                                                # rien ne dépasse de la ligne
        self.assertTrue(line.locator("a.f").evaluate_all("els => els.every(a => [...a.getClientRects()].every(b => b.right <= innerWidth + 1))"))
        self.assertGreater(line.locator("a.f").first.evaluate("a => a.getClientRects().length > 1 ? 2 : Math.round(a.getBoundingClientRect().height / parseFloat(getComputedStyle(a).lineHeight))"), 1)       # le nom se replie

    def test_a_credited_name_with_a_hyphen_is_linked_whole(self):
        ids = self.ids("Compose")
        self.assertEqual(self.credit_parts("Compose"), [["lien", "Oscar-Papa", ids["Oscar-Papa"]], ["texte", " & "], ["lien", "Quebec", ids["Quebec"]]])

    def test_korean_names_sharing_a_first_consonant_each_lead_to_their_own_sheet(self):
        ids = self.ids("Hangul")
        self.assertEqual(self.credit_parts("Hangul"), [["lien", "한", ids["한"]], ["texte", " & "], ["lien", "할", ids["할"]]])

    def test_an_empty_credited_name_is_left_out_and_the_page_does_not_hang(self):
        duo = self.duo["id"]

        def without_a_name(route):
            body = route.fetch().json()
            body["credits"][:0] = [{"name": "", "id": "deadbeef"}, {"name": " ", "id": "deadbee5"}]          # le scan n'en écrit jamais (noms vides ou blancs écartés) : on les ajoute à la réponse
            route.fulfill(json=body)

        served = []
        self.assertEqual(self.credit_parts("Duo", lambda page: page.route(f"**/api/item/{duo}", lambda route: (served.append(1), without_a_name(route)))),
                         [["lien", "Daft Punk", self.dp], ["texte", " & "], ["lien", "Poppy", self.poppy]])
        self.assertTrue(served)                                                  # la page a bien reçu le nom vide

    def test_on_a_phone_a_wrapped_credit_line_keeps_even_line_spacing_and_large_targets(self):
        line = self.credit_line_on("phone", dict(self.DEVICES)["phone"], self.item("musique", "Longue")["id"])
        tops = line.evaluate("""p => { var w = document.createTreeWalker(p, NodeFilter.SHOW_TEXT), out = new Set(), n;           // le haut du texte de chaque ligne, sans les cadres des liens
            while ((n = w.nextNode())) { var r = document.createRange(); r.selectNodeContents(n); [...r.getClientRects()].forEach(b => out.add(Math.round(b.top))); }
            return [...out].sort((a, b) => a - b); }""")
        self.assertGreaterEqual(len(tops), 3)                                   # la ligne se replie bien sur un téléphone
        steps = [b - a for a, b in zip(tops, tops[1:])]
        self.assertLess(max(steps) - min(steps), 2, tops)                        # un nom ne grandit pas la ligne qui le porte
        self.assertTrue(line.locator("a.f").evaluate_all("els => els.every(a => [...a.getClientRects()].every(b => b.height >= 28))"))        # une cible tactile assez grande

    def test_credits_without_a_usable_name_keep_the_single_artist_link(self):
        duo = self.duo["id"]

        def blank_credits(route):
            body = route.fetch().json()
            body["credits"] = [{"name": " ", "id": "deadbeef"}, {"name": "", "id": "deadbee5"}]          # le serveur n'en envoie jamais : on les met dans la réponse
            route.fulfill(json=body)

        line = self.credit_line_on("pc", dict(self.DEVICES)["pc"], duo, lambda page: page.route(f"**/api/item/{duo}", blank_credits))
        self.assertEqual(line.locator("a.f").evaluate_all("els => els.map(a => [a.textContent, a.getAttribute('href').split('/').pop(), a.getAttribute('data-key')])"),
                         [["Daft Punk & Poppy", self.dp, f"credit-{self.dp}"]])          # l'artiste principal, comme un album d'un seul artiste

    def test_on_a_tv_the_focus_comes_back_to_the_single_artist_link(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        album = self.item("musique", "Discovery")
        self.open("#/i/" + album["id"])
        link = self.view(".info p.credit a.f")
        link.wait_for()
        link.focus()
        self.page.keyboard.press("Enter")
        self.page.wait_for_url(f"**#/artist/musique/{album['artist_id']}")
        self.page.keyboard.press("Escape")
        self.page.wait_for_function("k => document.activeElement && document.activeElement.getAttribute('data-key') === k", arg=f"credit-{album['artist_id']}")

    def test_an_album_without_credits_keeps_a_single_artist_link_that_reacts_like_the_credited_names(self):
        line = self.credit_line_on("pc", {"width": 1920, "height": 1080}, self.item("musique", "Discovery")["id"])
        link = line.locator("a.f")
        self.assertEqual(link.all_inner_texts(), ["Daft Punk"])
        link.hover()
        self.assertIn("underline", link.evaluate("a => getComputedStyle(a).textDecorationLine"))      # comme un nom crédité ou un réalisateur
        self.assertFlushWithGenres()


class TestArtistsView(UiCase):
    """La bibliothèque de musique par artiste : un artiste par carte, sans ses albums, quand le compte l'a choisi dans ses paramètres."""

    def choose(self, view):
        self.api("/api/me/settings", {"music_view": view})
        self.addCleanup(lambda: self.api("/api/me/settings", {"music_view": "albums"}))

    def artists(self):
        return self.view(".grid .card[data-type=artist]")

    def test_by_default_the_library_shows_the_albums_under_their_artists(self):
        self.open("#/l/musique")
        self.view(".grid .card").first.wait_for()
        self.assertGreaterEqual(self.view(".grid .card[data-type=album]").count(), 1)
        self.assertEqual(self.artists().count(), 0)
        self.assertGreaterEqual(self.view("h3.grp").count(), 1)

    def test_an_account_that_chose_artists_sees_one_card_per_artist_without_albums(self):
        self.choose("artists")
        self.open("#/l/musique")
        self.artists().first.wait_for()
        self.assertEqual(self.view(".grid .card[data-type=album]").count(), 0)
        self.assertEqual(self.view("h3.grp").count(), 0)
        total = self.api("/api/library/musique?view=artists")["total"]
        self.assertEqual(self.artists().count(), total)
        self.assertIn("album", self.artists().first.inner_text())
        out = self.api("/api/library/musique?view=artists")
        self.assertEqual(self.view(".count").inner_text(), f"{out['artists']} artiste" + ("s" if out["artists"] > 1 else "") + " · " + f"{out['albums']} album" + ("s" if out["albums"] > 1 else ""))      # les artistes et leurs albums

    def test_a_card_opens_the_page_of_its_artist(self):
        self.choose("artists")
        self.open("#/l/musique")
        card = self.artists().first
        card.wait_for()
        name = card.get_attribute("title")
        card.click()
        self.page.wait_for_url("**#/artist/musique/*")
        self.view("h1", has_text=name).wait_for()

    def test_the_card_falls_back_to_the_cover_of_the_first_album_when_there_is_no_photo(self):
        self.choose("artists")
        self.open("#/l/musique")
        self.artists().first.wait_for()
        self.until(lambda: "/img/item/" in (self.artists().first.locator("img").first.get_attribute("src") or ""))

    def test_an_album_title_in_the_filter_finds_its_artist(self):
        self.choose("artists")
        self.open("#/l/musique")
        self.artists().first.wait_for()
        self.view("input[type=search]").fill("discovery")
        self.until(lambda: self.artists().count() == 1)
        self.assertEqual(self.artists().first.get_attribute("title"), "Daft Punk")

    def test_the_choice_made_in_the_settings_applies_when_coming_back_to_the_library(self):
        self.addCleanup(lambda: self.api("/api/me/settings", {"music_view": "albums"}))
        self.open("#/l/musique")
        self.view(".grid .card[data-type=album]").first.wait_for()
        self.open("#/settings?tab=preferences")
        panel = self.view(".panel", has_text="Affichage")
        panel.locator(".line", has_text="musique").locator("button", has_text="Changer").click()
        self.page.locator(".menu .opt .lbl", has_text="Artistes").click()
        self.until(lambda: self.api("/api/me/settings")["settings"]["music_view"] == "artists")
        self.page.locator("#nav .link", has_text="Musique").click()
        self.artists().first.wait_for()
        self.assertEqual(self.view(".grid .card[data-type=album]").count(), 0)


class TestTextSize(UiCase):
    def root_size(self):
        return self.page.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)")

    def test_the_text_is_the_size_of_the_device_until_a_smaller_one_is_chosen(self):
        self.open("#/settings?tab=preferences")
        self.assertEqual(self.page.evaluate("document.documentElement.getAttribute('data-text')"), None)
        normal = self.root_size()
        self.view('button[data-key="textSize"]').click()
        self.page.locator(".menu .opt .lbl", has_text="Petite").click()
        self.until(lambda: self.root_size() < normal)
        self.assertAlmostEqual(self.root_size() / normal, 0.88, places=2)

    def test_the_choice_is_kept_and_does_not_depend_on_the_device(self):
        for device in ("pc", "tv"):
            with self.subTest(device=device):
                page = self.context.new_page()
                page.add_init_script(f"localStorage.setItem('hub.device', JSON.stringify('{device}'))")
                page.goto(self.base + "/")
                page.evaluate("localStorage.removeItem('hub.textSize')")          # le contexte garde le choix du tour précédent
                page.reload()
                page.wait_for_selector("#nav .link", state="attached")
                size = lambda: page.evaluate("parseFloat(getComputedStyle(document.documentElement).fontSize)")
                normal = size()
                page.evaluate("localStorage.setItem('hub.textSize', JSON.stringify('small'))")
                page.reload()
                page.wait_for_selector("#nav .link", state="attached")
                self.assertAlmostEqual(size() / normal, 0.88, places=2)
                page.close()


class TestLibraryStatusList(UiCase):
    """« Statut : Tous » : une liste déroulante comme « Genre » et « Tri » (Tous · À voir · En cours · Terminés), accordée d'après le genre de la bibliothèque, pas d'après son nom."""

    def setUp(self):
        super().setUp()
        film = self.item("films", "Inception")
        self.addCleanup(self.api, f"/api/item/{film['id']}/seen", {"done": False})
        self.film = film

    def status(self):
        return self.view(".tools .btn.flt", has_text="Statut")

    def options(self):
        return self.page.locator(".veil .opt .lbl").all_inner_texts()

    def pick(self, label):
        self.status().click()
        self.page.locator(".veil .opt", has_text=label).click()
        self.page.wait_for_selector(".veil", state="detached")

    def titles(self):
        return self.view(".grid .card").evaluate_all("els => els.map(e => e.getAttribute('data-key'))")

    def open_library(self, lib="films"):
        self.open("#/l/" + lib)
        self.view(".grid .card").first.wait_for()

    def test_the_list_sits_with_genre_and_sort_in_the_same_component_and_says_all_at_first(self):
        self.open_library()
        self.assertEqual(self.view(".tools .btn.flt").all_inner_texts(), ["Genre : Tous", "Tri : Titre", "Statut : Tous"])
        self.assertEqual(self.view(".tools .btn.flt").evaluate_all("els => els.map(e => e.className)"), ["btn f flt wide"] * 3)         # la même fabrique, le même style
        self.assertEqual(self.status().evaluate("e => e.querySelector('b').textContent"), "Statut :")
        self.assertEqual(self.view(".seg").count(), 0)
        self.assertEqual(self.view(".tools .mark, .tools [role=radio]").count(), 0)             # ni coche, ni fond plein : du texte, comme les deux autres

    def test_the_options_are_those_of_the_kind_of_the_library_movies_in_the_masculine_shows_and_books_in_the_feminine(self):
        for lib, want in (("films", ["Tous", "À voir", "En cours", "Terminés"]), ("series", ["Toutes", "À voir", "En cours", "Terminées"]), ("livres", ["Toutes", "À voir", "En cours", "Terminées"])):
            with self.subTest(lib=lib):
                self.open_library(lib)
                self.status().click()
                self.page.wait_for_selector(".veil .opt")
                self.assertEqual(self.options(), want)
                self.assertEqual(self.page.locator(".veil .opt.on .lbl").all_inner_texts(), [want[0]])
                self.press("Escape", wait=300)
                self.assertEqual(self.status().inner_text(), "Statut : " + want[0])

    def test_the_agreement_follows_the_kind_never_the_name_of_the_library(self):
        self.open("#/")
        self.page.evaluate("Hub.libs.forEach(l => { if (l.id === 'series') l.label = 'Films'; if (l.id === 'films') l.label = 'Séries'; })")      # les bibliothèques se renomment
        self.open_library("series")
        self.status().click()
        self.page.wait_for_selector(".veil .opt")
        self.assertEqual(self.options(), ["Toutes", "À voir", "En cours", "Terminées"])
        self.press("Escape", wait=300)
        self.open_library("films")
        self.status().click()
        self.page.wait_for_selector(".veil .opt")
        self.assertEqual(self.options(), ["Tous", "À voir", "En cours", "Terminés"])

    def test_each_choice_asks_the_server_for_its_state_and_shows_what_it_says(self):
        self.api("/api/progress", {"entry": self.entries("films", "Inception")[0]["id"], "position": 600, "duration": 8880})
        asked = []
        self.page.on("request", lambda r: asked.append(r.url) if "/api/library/films" in r.url else None)
        self.open_library()
        for label, state in (("À voir", "todo"), ("En cours", "progress"), ("Terminés", "done"), ("Tous", "")):
            del asked[:]
            self.pick(label)
            self.assertEqual(self.status().inner_text(), "Statut : " + label)
            self.until(lambda: asked)
            self.assertTrue(f"&filter={state}&" in asked[-1] if state else "filter=" not in asked[-1], asked[-1])
            wanted = self.api("/api/library/films?sagas=1&limit=240" + (f"&filter={state}" if state else ""))["total"]
            self.until(lambda wanted=wanted: self.view(".grid .card").count() == wanted or (wanted == 0 and self.view("button", has_text="Retirer les filtres").count()))
        self.pick("En cours")
        self.until(lambda: self.view(".grid .card").count() == 1)
        self.assertIn(self.film["id"], self.titles())
        self.pick("À voir")
        self.until(lambda: self.film["id"] not in self.titles() and self.view(".grid .card").count() > 1)

    def test_the_series_choice_asks_for_done_and_says_terminees(self):
        asked = []
        self.page.on("request", lambda r: asked.append(r.url) if "/api/library/series" in r.url else None)
        self.open_library("series")
        self.pick("Terminées")
        self.until(lambda: any("filter=done" in u for u in asked))
        self.assertEqual(self.status().inner_text(), "Statut : Terminées")

    def test_the_value_changes_at_the_choice_not_when_the_list_arrives(self):
        self.open_library()
        held = []
        self.page.route("**/api/library/films*", lambda route: held.append(route))                 # la réponse du serveur est retenue (un NAS lent)
        self.pick("En cours")
        self.until(lambda: held)
        self.assertEqual(self.status().inner_text(), "Statut : En cours")
        self.page.unroute("**/api/library/films*")
        self.until(lambda: self.view(".grid .card").count() == self.api("/api/library/films?sagas=1&filter=progress")["total"])
        self.assertEqual(self.status().inner_text(), "Statut : En cours")

    def test_a_film_seen_to_the_end_moves_to_done(self):
        self.api(f"/api/item/{self.film['id']}/seen", {"done": True})
        self.open_library()
        self.pick("Terminés")
        self.until(lambda: self.titles() == [self.film["id"]])

    def test_an_empty_choice_says_so_and_removing_the_filters_goes_back_to_all(self):
        self.open_library()
        total = self.view(".grid .card").count()
        self.pick("Terminés")
        self.view("button", has_text="Retirer les filtres").wait_for()                       # rien de terminé : la liste est vide
        self.assertEqual(self.view("h2", has_text="Rien ne correspond").count(), 1)
        self.view("button", has_text="Retirer les filtres").click()
        self.until(lambda: self.status().inner_text() == "Statut : Tous" and self.view(".grid .card").count() == total, tries=100)

    def test_the_music_library_has_no_status_list(self):
        self.open("#/l/musique")
        self.view(".tools").first.wait_for()
        self.assertEqual(self.view(".tools .btn.flt", has_text="Statut").count(), 0)

    def test_the_list_fits_one_clean_row_on_a_phone_without_overflowing(self):
        self.open_library()
        self.page.evaluate("document.documentElement.setAttribute('data-device', 'phone')")
        self.page.set_viewport_size({"width": 390, "height": 800})
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
        box = self.status().bounding_box()
        self.assertTrue(0 <= box["x"] and box["x"] + box["width"] <= 390, box)
        self.assertTrue(self.status().evaluate("e => { var l = e.querySelector('.lbl'); return l.scrollWidth <= l.clientWidth; }"))
        sort = self.view(".tools .btn.flt", has_text="Tri").bounding_box()
        self.assertGreater(box["y"], sort["y"] - 1)                                          # pas par-dessus la recherche


class TestLibraryStatusListOnTv(UiCase):
    """À la télécommande (data-device="tv") : le focus se voit sur la liste, Entrée l'ouvre, les flèches choisissent, Échap la referme sans rien changer."""

    def setUp(self):
        super().setUp()
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")

    def status(self):
        return self.view(".tools .btn.flt", has_text="Statut")

    def open_library(self, lib="films"):
        self.open("#/l/" + lib)
        self.view(".grid .card").first.wait_for()

    def test_the_focus_is_visible_enter_opens_the_arrows_choose_and_escape_closes_without_changing(self):
        self.open_library()
        self.assertEqual(self.page.evaluate("document.documentElement.getAttribute('data-device')"), "tv")
        self.status().focus()
        self.assertEqual(self.focused(), "Statut : Tous")
        outline = self.status().evaluate("e => getComputedStyle(e).outlineStyle + ' ' + getComputedStyle(e).outlineWidth")
        self.assertTrue(outline.startswith("solid") and outline != "solid 0px", outline)         # le focus se voit de loin
        self.press("Enter", wait=400)
        self.page.wait_for_selector(".veil .opt")
        self.assertEqual(self.focused(), "Tous")                                                 # le focus part sur le choix en cours
        self.press("Escape", wait=400)
        self.assertEqual(self.page.locator(".veil").count(), 0)
        self.assertEqual(self.status().inner_text(), "Statut : Tous")
        self.assertEqual(self.focused(), "Statut : Tous")                                        # et revient sur la liste
        self.press("Enter", wait=400)
        self.press("ArrowDown", wait=200)
        self.assertEqual(self.focused(), "À voir")
        self.press("Enter", wait=500)
        self.until(lambda: self.status().inner_text() == "Statut : À voir")
        self.assertEqual(self.focused(), "Statut : À voir")

    def test_the_arrows_reach_the_list_from_the_other_filters(self):
        self.open_library()
        self.view(".tools .btn.flt", has_text="Tri").focus()
        self.press("ArrowRight", wait=200)
        self.assertEqual(self.focused(), "Statut : Tous")


class TestHome(UiCase):
    """L'accueil : un bonjour, ce qu'on reprend, puis les derniers ajouts de toutes les bibliothèques, mêlés."""

    def latest_from_api(self):
        libs = self.api("/api/home")["libraries"]
        return {it["id"]: it["added"] for lib in libs for it in lib["recent"]}

    def expected_latest(self):
        """Les ids que l'accueil doit montrer : ce que chaque bibliothèque rend, mêlé du plus récent au plus ancien, deux rangées au plus."""
        mixed = [(-it["added"], i, k, it["id"]) for i, lib in enumerate(self.api("/api/home")["libraries"]) for k, it in enumerate(lib["recent"])]
        return [row[3] for row in sorted(mixed)][:2 * columns_of(self.view(".shelf.latest .grid"))]

    def test_the_home_says_hello_and_mixes_the_latest_additions_of_every_library(self):
        self.open()
        self.view(".shelf.latest .card").first.wait_for()
        self.assertEqual(self.view(".greeting").inner_text(), "Bonjour")                       # serveur ouvert : pas de nom à dire
        cards = self.view(".shelf.latest .card")
        known = self.latest_from_api()
        shown = cards.evaluate_all("els => els.map(e => e.getAttribute('data-key'))")
        self.assertEqual(shown, self.expected_latest())
        libs = set(cards.evaluate_all("els => els.map(e => e.getAttribute('data-lib'))"))
        self.assertGreaterEqual(len(libs), 3)
        added = [known[key] for key in shown]
        self.assertEqual(added, sorted(added, reverse=True))                                    # du plus récent au plus ancien
        self.assertEqual(self.view(".shelf[data-lib]:not(.unseen)").count(), 0)                 # plus d'étagère d'ajouts par bibliothèque
        self.assertEqual(self.view(".card.more").count(), 0)

    def test_each_card_has_a_dot_in_the_colour_of_its_library_and_no_word_for_its_kind(self):
        self.open()
        self.view(".shelf.latest .card").first.wait_for()
        for lib, colour in (("films", "rgb(242, 180, 65)"), ("series", "rgb(76, 195, 176)"), ("musique", "rgb(255, 138, 92)"), ("livres", "rgb(155, 209, 107)")):
            card = self.view(f".shelf.latest .card[data-lib={lib}]").first
            card.wait_for()
            self.assertEqual(card.locator(".s .dot").evaluate("el => getComputedStyle(el).backgroundColor"), colour, lib)
            self.assertNotRegex(card.locator(".s").inner_text(), r"^(Film|Série|Album|Livre)\b", lib)               # le point dit la bibliothèque : pas de mot en plus

    def test_the_mix_keeps_the_newest_first_and_stops_at_the_number_asked(self):
        self.open()
        out = self.page.evaluate("""() => {
          var mk = (id, added) => ({ id: id, added: added });
          var libs = [{ id: 'a', recent: [mk('a1', 50), mk('a2', 10)] }, { id: 'b', recent: [mk('b1', 60), mk('b2', 50)] }];
          var many = { id: 'c', recent: Array.from({ length: 24 }, (_, i) => mk('c' + i, 1000 - i)) };
          return { few: Hub.latest(libs, 24).map(x => x.item.id + '@' + x.lib.id), many: Hub.latest([many], 20).length, firstMany: Hub.latest([many], 20)[0].item.id };
        }""")
        self.assertEqual(out["few"], ["b1@b", "a1@a", "b2@b", "a2@a"])           # à date égale, l'ordre des bibliothèques puis celui de leur liste
        self.assertEqual((out["many"], out["firstMany"]), (20, "c0"))

    def test_a_row_that_scrolls_is_cut_at_the_margin_on_the_right_as_on_the_left(self):
        for lib, title in (("films", "Inception"), ("series", "Dark"), ("livres", "Naruto")):
            entry = self.entries(lib, title)[0]
            self.api("/api/progress", {"entry": entry["id"], "position": 2 if lib == "livres" else 100, "duration": 4 if lib == "livres" else 3000, "done": False})
            self.addCleanup(lambda lib=lib, title=title: self.api("/api/item/" + self.item(lib, title)["id"] + "/seen", {"done": False}))
        self.page.set_viewport_size({"width": 560, "height": 800})
        self.open()
        row = self.view(".shelf .row").first
        row.wait_for()
        self.assertGreaterEqual(row.locator(".card").count(), 3)
        edges = row.evaluate("el => { var r = el.getBoundingClientRect(); return [el.querySelector('.card').getBoundingClientRect().left, innerWidth - r.right]; }")
        self.assertGreater(edges[0], 8)                                       # la première carte part de la marge
        self.assertAlmostEqual(edges[0], edges[1], delta=1)                   # la rangée est coupée à la même marge à droite : la carte qui dépasse n'est pas coupée par le bord de l'écran
        row.evaluate("el => { el.style.scrollBehavior = 'auto'; el.scrollLeft = el.scrollWidth; }")
        self.page.wait_for_timeout(200)
        last = row.locator(".card").last.evaluate("el => el.getBoundingClientRect().right")
        self.assertLessEqual(last, self.page.evaluate("innerWidth") - edges[1] + 1)      # au bout, la dernière carte reste dans la marge


class HomeShelvesCase(UiCase):
    """Un accueil aux rayons bien remplis : 100 films et 100 séries de plus, jamais vus."""

    def setUp(self):
        super().setUp()
        db = self.run_.hub.db
        for lib in ("films", "series"):                                                          # de quoi remplir un rayon dans chacune, au-delà des nouveautés
            items = [dict(r) for r in db.query("SELECT * FROM items WHERE lib=?", (lib,))]
            entries = [dict(r) for r in db.query("SELECT * FROM entries WHERE lib=?", (lib,))]
            old = [{**items[0], "id": f"vieux{lib}{n:03d}", "title": f"Vieux {lib} {n:03d}", "sort": f"vieux {lib} {n:03d}", "grp": "", "added": 100 + n, "meta": "{}"} for n in range(100)]
            files = [{**entries[0], "id": f"vieuxf{lib}{n:03d}", "item_id": f"vieux{lib}{n:03d}", "rel": f"vieux{lib}{n:03d}/film.mkv"} for n in range(100)]
            db.replace_library(lib, items + old, entries + files)
            self.addCleanup(db.replace_library, lib, items, entries)
        day = mock.patch("hub.server.app.today", return_value="2026-11-04")          # le serveur tourne dans ce processus : l'ordre du jour ne change pas pendant le test
        day.start()
        self.addCleanup(day.stop)
        self.addCleanup(lambda: self.api("/api/me/settings", {"home_latest": "show", "home_unseen": "show", "home_shelf_rows": "2", "home_unseen_sort": "random", "home_requests": "show"}))

    def libraries(self):
        return self.api("/api/home")["libraries"]

    def offered(self, lib="films"):
        return [u["id"] for l in self.libraries() if l["id"] == lib for u in l["unseen"]]

    def keys(self, shelf):
        return self.view(f"{shelf} .card").evaluate_all("els => els.map(e => e.getAttribute('data-key'))")

    def shown(self, lib="films"):
        return self.keys(f".shelf.unseen[data-lib={lib}]")

    def capacity(self, shelf, rows=2):
        return rows * columns_of(self.view(f"{shelf} .grid"))


class TestHomeUnseen(HomeShelvesCase):
    """« Pas encore vu » à l'accueil, après « Nouveautés » : des films et des séries que le compte n'a pas touchés ; chaque rayon se masque dans les réglages du compte."""

    FILMS = ".shelf.unseen[data-lib=films]"

    def test_each_video_library_has_its_own_shelf_after_the_new_ones(self):
        self.open()
        self.view(".shelf.unseen .card").first.wait_for()
        wanted = [l["label"] for l in self.libraries() if "unseen" in l and l["unseen"]]
        self.assertGreater(len(wanted), 1)                                                                  # films, séries : pas un seul rayon pour tout
        self.assertEqual(self.view(".shelf h2").all_inner_texts(), ["Nouveautés"] + ["Pas encore vu · " + label for label in wanted])
        self.assertEqual(self.view(".shelf.unseen").evaluate_all("els => els.map(e => e.getAttribute('data-lib'))"), [l["id"] for l in self.libraries() if l.get("unseen")])
        self.assertEqual(self.view(".shelf.unseen[data-lib=films] h2 a").get_attribute("href"), "#/l/films")      # le titre mène à la bibliothèque

    def test_the_shelf_never_repeats_a_film_the_new_ones_already_show(self):
        self.open()
        self.view(".shelf.unseen .card").first.wait_for()
        latest = self.view(".shelf.latest .card").evaluate_all("els => els.map(e => e.getAttribute('data-key'))")
        shown = self.view(".shelf.unseen[data-lib=films] .card").evaluate_all("els => els.map(e => e.getAttribute('data-key'))")
        self.assertEqual(shown, [i for i in self.offered() if i not in latest][:self.capacity(self.FILMS)])
        self.assertEqual(len(shown), self.capacity(self.FILMS))
        self.assertFalse(set(shown) & set(latest))

    def test_a_film_that_is_started_leaves_the_shelf(self):
        self.open()
        self.view(".shelf.unseen .card").first.wait_for()
        first = self.view(".shelf.unseen .card").first.get_attribute("data-key")
        entry = self.run_.hub.db.one("SELECT id FROM entries WHERE item_id=?", (first,))["id"]
        self.api("/api/progress", {"entry": entry, "position": 5, "duration": 100})
        self.open()
        self.view(".shelf.unseen .card").first.wait_for()
        self.assertNotIn(first, self.view(".shelf.unseen .card").evaluate_all("els => els.map(e => e.getAttribute('data-key'))"))

    def test_a_film_the_account_does_not_like_leaves_the_shelf_and_comes_back_when_the_rating_is_cleared(self):
        self.open()
        self.view(".shelf.unseen .card").first.wait_for()
        first = self.view(".shelf.unseen[data-lib=films] .card").first.get_attribute("data-key")
        self.addCleanup(self.api, f"/api/item/{first}/rating", {"rating": None})
        self.api(f"/api/item/{first}/rating", {"rating": "down"})
        self.open()
        self.view(".shelf.unseen[data-lib=films] .card").first.wait_for()
        self.assertNotIn(first, self.shown())                                                                # le « pas intéressé » du compte
        self.assertEqual(len(self.shown()), self.capacity(self.FILMS))                                       # le rayon se remplit avec le suivant
        self.api(f"/api/item/{first}/rating", {"rating": "mid"})                                              # « Bof » n'exclut rien
        self.open()
        self.view(".shelf.unseen[data-lib=films] .card").first.wait_for()
        self.assertEqual(self.shown()[0], first)
        self.api(f"/api/item/{first}/rating", {"rating": None})
        self.open()
        self.view(".shelf.unseen[data-lib=films] .card").first.wait_for()
        self.assertEqual(self.shown()[0], first)

    def test_each_shelf_is_hidden_on_its_own_by_the_settings_of_the_account(self):
        self.api("/api/me/settings", {"home_unseen": "hide"})
        self.open()
        self.view(".shelf.latest .card").first.wait_for()
        self.assertEqual(self.view(".shelf h2").all_inner_texts(), ["Nouveautés"])
        self.api("/api/me/settings", {"home_unseen": "show", "home_latest": "hide"})
        self.open()
        self.view(".shelf.unseen .card").first.wait_for()
        self.assertNotIn("Nouveautés", self.view(".shelf h2").all_inner_texts())
        shown = self.view(".shelf.unseen[data-lib=films] .card").evaluate_all("els => els.map(e => e.getAttribute('data-key'))")
        self.assertEqual(shown, self.offered()[:self.capacity(self.FILMS)])                                # sans nouveautés, rien à ne pas répéter
        self.api("/api/me/settings", {"home_unseen": "hide"})
        self.open()
        self.view(".greeting").wait_for()
        self.until(lambda: self.view(".shelf").count() == 0)

    def test_the_account_settings_have_a_choice_for_each_shelf(self):
        self.open("#/settings?tab=preferences")
        panel = self.view(".panel", has_text="Affichage")
        for title, key, name in (("Nouveautés", "home_latest", "Nouveautés"), ("Pas encore vu", "home_unseen", "Pas encore vu")):
            line = panel.locator(".line").filter(has=self.page.locator("b", has_text=re.compile(f"^{title}$")))
            self.assertIn("Affiché", line.inner_text())
            line.locator("button", has_text="Changer").click()
            self.page.locator(".menu .opt .lbl", has_text="Masqué").click()
            self.until(lambda key=key: self.api("/api/me/settings")["settings"][key] == "hide")
            self.until(lambda line=line: "Masqué" in line.inner_text())

    def test_the_order_of_the_shelf_is_chosen_in_the_settings_of_the_account_and_the_home_follows(self):
        self.open("#/settings?tab=preferences")
        line = self.view(".panel", has_text="Affichage").locator(".line").filter(has=self.page.locator("b", has_text="Pas encore vu : trier par"))
        self.assertIn("Au hasard", line.inner_text())
        line.locator("button", has_text="Changer").click()
        self.assertEqual(self.page.locator(".menu .opt .lbl").all_inner_texts(), ["Au hasard", "Note TMDB", "Date d’ajout"])
        self.page.locator(".menu .opt .lbl", has_text="Date d’ajout").click()
        self.until(lambda: self.api("/api/me/settings")["settings"]["home_unseen_sort"] == "added")
        self.until(lambda: "Date d’ajout" in line.inner_text())
        self.open()
        self.view(".shelf.unseen .card").first.wait_for()
        latest = self.view(".shelf.latest .card").evaluate_all("els => els.map(e => e.getAttribute('data-key'))")
        self.assertEqual(self.shown(), [i for i in self.offered() if i not in latest][:self.capacity(self.FILMS)])      # l'ordre vient du serveur
        added = {r["id"]: r["added"] for r in self.run_.hub.db.query("SELECT id, added FROM items WHERE lib='films'")}
        offered = [added[i] for i in self.offered()]
        self.assertEqual(offered, sorted(offered, reverse=True))                                          # du plus récemment ajouté au plus ancien

    def add_newest_films(self, count=60, rated=False):
        """`count` films jamais vus, tous plus récents que le reste (des dates d'ajout distinctes) ; `rated` : les plus récents sont aussi les mieux notés. « Nouveautés » en prend ses rangées : le rayon ne doit pas s'en trouver vide. Remis en l'état par le nettoyage de `setUp` (celui qui restaure les films d'origine)."""
        db = self.run_.hub.db
        items = [dict(r) for r in db.query("SELECT * FROM items WHERE lib='films'")]
        entries = [dict(r) for r in db.query("SELECT * FROM entries WHERE lib='films'")]
        top = db.one("SELECT MAX(added) AS top FROM items")["top"]
        meta = lambda n: json.dumps({"tmdb_rating": {"vote": 5 + n / 10, "votes": 1000}} if rated else {})
        new = [{**items[0], "id": f"neuf{n:03d}", "title": f"Neuf {n:03d}", "sort": f"neuf {n:03d}", "grp": "", "added": top + 1000 + n, "meta": meta(n)} for n in range(count)]
        files = [{**entries[0], "id": f"neuff{n:03d}", "item_id": f"neuf{n:03d}", "rel": f"neuf{n:03d}/film.mkv"} for n in range(count)]
        db.replace_library("films", items + new, entries + files)

    def assert_the_shelf_stays_full_of_cards_that_the_new_ones_do_not_show(self):
        self.open()
        self.view(".shelf.unseen[data-lib=films] .card").first.wait_for()
        latest = self.view(".shelf.latest .card").evaluate_all("els => els.map(e => e.getAttribute('data-key'))")
        self.assertEqual(sum(key.startswith("neuf") for key in latest), len(latest))                        # les nouveautés ne sont faites que de ces films
        shown = self.shown()
        self.assertEqual(len(shown), self.capacity(self.FILMS))
        self.assertFalse(set(shown) & set(latest))
        self.assertTrue(all(key.startswith("neuf") for key in shown), shown)                                  # le tri a bien pris les plus récents / les mieux notés, pas le reste

    def test_sorted_by_date_added_the_shelf_is_not_emptied_by_the_new_ones(self):
        self.add_newest_films()
        self.api("/api/me/settings", {"home_unseen_sort": "added"})
        self.assert_the_shelf_stays_full_of_cards_that_the_new_ones_do_not_show()

    def test_sorted_by_rating_the_shelf_is_not_emptied_when_the_best_rated_are_the_newest(self):
        self.add_newest_films(rated=True)
        self.api("/api/me/settings", {"home_unseen_sort": "rating"})
        self.assert_the_shelf_stays_full_of_cards_that_the_new_ones_do_not_show()


class TestHomeShelfRows(HomeShelvesCase):
    """« Rangées par rayon » : chaque rayon de l'accueil montre colonnes × rangées cartes, se recoupe quand la grille change, et les cartes en trop ne sont pas dans la page."""

    LATEST = ".shelf.latest"
    FILMS = ".shelf.unseen[data-lib=films]"
    SERIES = ".shelf.unseen[data-lib=series]"
    WIDTHS = (1920, 800)

    def home(self, rows="2", width=1920, text=None):
        self.api("/api/me/settings", {"home_shelf_rows": rows})
        self.page.set_viewport_size({"width": width, "height": 900})
        self.open()
        self.page.evaluate("t => t ? localStorage.setItem('hub.textSize', JSON.stringify(t)) : localStorage.removeItem('hub.textSize')", text)
        self.open()
        self.view(f"{self.FILMS} .card").first.wait_for()

    def assert_full(self, shelf, rows=2):
        self.page.wait_for_function("""([shelf, rows]) => {
          var grid = Hub.current().el.querySelector(shelf + ' .grid');
          return !!grid && grid.offsetWidth > 0 && grid.querySelectorAll('.card').length === rows * getComputedStyle(grid).gridTemplateColumns.split(' ').length;
        }""", arg=[shelf, rows])                                                                            # la grille et ses cartes lues ensemble : l'accueil peut être en train de se redessiner
        tops = self.view(f"{shelf} .card").evaluate_all("els => els.map(e => e.offsetTop)")
        self.assertEqual(len(set(tops)), rows, shelf)

    def assert_no_repeat(self, rows=2):
        latest = self.keys(self.LATEST)
        self.assertEqual(self.shown(), [i for i in self.offered() if i not in latest][:self.capacity(self.FILMS, rows)])

    def offered_beyond(self):
        """Une carte du rayon « Pas encore vu » des films, et la première qu'il ne montre pas (ni « Nouveautés »)."""
        shown, latest = self.shown(), self.keys(self.LATEST)
        return shown[0], [i for i in self.offered() if i not in shown and i not in latest][0]

    def test_each_shelf_shows_full_rows_at_every_width_and_text_size(self):
        for width in self.WIDTHS:
            for text in (None, "small"):
                for rows in (1, 2, 3):
                    with self.subTest(width=width, text=text, rows=rows):
                        self.home(str(rows), width, text)
                        for shelf in (self.LATEST, self.FILMS, self.SERIES):
                            self.assert_full(shelf, rows)
                        self.assert_no_repeat(rows)

    def test_resizing_cuts_again_and_puts_the_cards_back_without_asking_the_server(self):
        self.home()
        before = self.keys(self.LATEST)
        calls = []
        self.page.on("request", lambda r: calls.append(r.url) if "/api/home" in r.url else None)
        self.page.set_viewport_size({"width": 800, "height": 900})
        self.assert_full(self.LATEST)
        narrow = self.keys(self.LATEST)
        self.assertLess(len(narrow), len(before))
        self.assertEqual(narrow, before[:len(narrow)])
        self.assert_full(self.FILMS)
        self.assert_no_repeat()
        self.page.set_viewport_size({"width": 1920, "height": 900})
        expect(self.view(f"{self.LATEST} .card")).to_have_count(len(before))
        self.assertEqual(self.keys(self.LATEST), before)
        self.assert_full(self.FILMS)
        self.assert_no_repeat()
        self.assertEqual(calls, [])

    def test_changing_the_text_size_cuts_again(self):
        self.home(width=1000)
        before = columns_of(self.view(f"{self.LATEST} .grid"))
        self.page.evaluate("Hub.pref('textSize', 'small'); Hub.applyTextSize()")
        self.until(lambda: columns_of(self.view(f"{self.LATEST} .grid")) > before)
        self.assert_full(self.LATEST)
        self.assert_full(self.FILMS)

    def test_the_focus_of_a_card_that_is_cut_goes_to_a_card_that_stays(self):
        self.home()
        self.view(f"{self.LATEST} .card").last.focus()
        self.page.set_viewport_size({"width": 800, "height": 900})
        self.assert_full(self.LATEST)
        self.until(lambda: self.page.evaluate("document.activeElement.getAttribute('data-key')") == self.keys(self.LATEST)[-1])

    def test_closing_a_menu_whose_card_was_cut_puts_the_focus_on_a_card_that_stays(self):
        self.home()
        before = self.keys(self.LATEST)
        card = self.view(f"{self.LATEST} .card[data-type=movie]").last
        key = card.get_attribute("data-key")
        card.focus()
        self.page.keyboard.press("ContextMenu")
        self.page.locator(".veil .menu.choice").wait_for()
        self.page.set_viewport_size({"width": 800, "height": 900})
        self.assert_full(self.LATEST)
        kept = self.keys(self.LATEST)
        self.assertNotIn(key, kept)
        self.assertTrue(self.page.evaluate("!!document.activeElement.closest('.veil')"))                    # la coupe ne prend pas le focus à la fenêtre ouverte
        self.page.keyboard.press("Escape")
        self.page.locator(".veil").wait_for(state="detached")
        self.assertEqual(self.page.evaluate("document.activeElement.getAttribute('data-key')"), kept[min(before.index(key), len(kept) - 1)])

    def test_without_resize_observer_the_window_size_still_cuts_again(self):
        self.page.add_init_script("delete window.ResizeObserver")                                           # un vieux navigateur de télé
        self.home()
        before = self.keys(self.LATEST)
        self.page.set_viewport_size({"width": 800, "height": 900})
        self.assert_full(self.LATEST)
        self.assert_full(self.FILMS)
        self.assert_no_repeat()
        self.assertLess(len(self.keys(self.LATEST)), len(before))

    def test_a_short_shelf_keeps_an_incomplete_last_row(self):
        def short(route):
            data = route.fetch().json()
            for lib in data["libraries"]:
                lib["unseen"] = lib.get("unseen", [])[:3]
            route.fulfill(json=data)
        self.api("/api/me/settings", {"home_latest": "hide"})
        self.page.route("**/api/home", short)
        self.open()
        expect(self.view(f"{self.FILMS} .card")).to_have_count(3)

    def test_a_shelf_with_nothing_left_beside_the_new_ones_is_hidden(self):
        def only_the_latest(route):
            data = route.fetch().json()
            films = next(l for l in data["libraries"] if l["id"] == "films")
            films["recent"][0]["added"] = 9_999_999_999                                                     # le premier des nouveautés, quelle que soit la largeur
            films["unseen"] = films["recent"][:1]
            route.fulfill(json=data)
        self.page.route("**/api/home", only_the_latest)
        self.open()
        self.view(f"{self.SERIES} .card").first.wait_for()
        expect(self.view(f"{self.FILMS}:visible")).to_have_count(0)

    def test_resume_and_arrived_requests_are_never_cut(self):
        entry = self.entries("films", "Inception")[0]
        self.api("/api/progress", {"entry": entry["id"], "position": 100, "duration": 3000, "done": False})
        self.addCleanup(lambda: self.api("/api/item/" + self.item("films", "Inception")["id"] + "/seen", {"done": False}))

        def crowded(route):
            data = route.fetch().json()
            card = data["libraries"][0]["recent"][0]
            data["requests_ready"] = [{"id": f"r{n}", "kind": "movie", "tmdb": n, "title": "x", "year": "", "item": card["id"], "card": {**card, "id": f"demande{n}"}} for n in range(40)]
            data["continue"] = [{**data["continue"][0], "id": f"reprise{n}"} for n in range(24)]
            route.fulfill(json=data)
        self.page.route("**/api/home", crowded)
        self.api("/api/me/settings", {"home_shelf_rows": "1"})
        self.open()
        expect(self.view(".shelf.ready .card")).to_have_count(40)
        expect(self.view(".shelf .row .card")).to_have_count(24)
        self.page.set_viewport_size({"width": 800, "height": 900})
        self.assert_full(self.LATEST, 1)
        self.assertEqual((self.view(".shelf.ready .card").count(), self.view(".shelf .row .card").count()), (40, 24))

    def test_a_card_that_is_not_liked_is_replaced_by_the_next_one_and_a_cut_one_never_comes_back(self):
        self.home()
        first, spare = self.offered_beyond()
        self.page.evaluate("id => Hub.rated(id, 'down')", first)
        self.until(lambda: first not in self.shown() and len(self.shown()) == self.capacity(self.FILMS))
        self.page.evaluate("id => Hub.rated(id, 'down')", spare)
        self.page.set_viewport_size({"width": 2560, "height": 900})
        self.assert_full(self.FILMS)
        self.assertNotIn(spare, self.shown())

    def test_a_card_that_was_cut_comes_back_with_its_new_rating(self):
        self.home(width=800)
        _, spare = self.offered_beyond()
        self.page.evaluate("id => Hub.rated(id, 'up')", spare)
        self.page.set_viewport_size({"width": 2560, "height": 900})
        self.assert_full(self.FILMS)
        expect(self.view(f'.card[data-key="{spare}"] .badge.mine').first).to_be_visible()                   # dans ce rayon, ou dans « Nouveautés » qui s'est agrandi

    def test_the_rows_are_chosen_in_the_settings_and_the_home_follows_without_a_reload(self):
        self.home()
        self.page.evaluate("window.sameDocument = true")
        self.page.evaluate("location.hash = '#/settings?tab=preferences'")
        line = self.view(".panel", has_text="Affichage").locator(".line").filter(has=self.page.locator("b", has_text="Rangées par rayon"))
        self.until(lambda: "2 rangées" in line.inner_text())
        line.locator("button", has_text="Changer").click()
        self.assertEqual(self.page.locator(".menu .opt .lbl").all_inner_texts(), ["1 rangée", "2 rangées", "3 rangées"])
        self.page.locator(".menu .opt .lbl", has_text="3 rangées").click()
        self.until(lambda: self.api("/api/me/settings")["settings"]["home_shelf_rows"] == "3")
        self.until(lambda: "3 rangées" in line.inner_text())
        self.page.evaluate("location.hash = '#/'")
        self.view(f"{self.LATEST} .card").first.wait_for()
        self.assert_full(self.LATEST, 3)
        self.assert_full(self.FILMS, 3)
        self.assertTrue(self.page.evaluate("window.sameDocument"))

    def test_a_home_that_was_parked_is_cut_for_the_new_width_when_it_comes_back(self):
        self.home()
        self.page.evaluate("location.hash = '#/settings'")
        self.view(".panel").first.wait_for()
        self.page.set_viewport_size({"width": 800, "height": 900})
        self.page.evaluate("location.hash = '#/'")
        self.view(f"{self.LATEST} .card").first.wait_for()
        self.assert_full(self.LATEST)
        self.assert_full(self.FILMS)

    def test_the_observer_stops_with_the_page(self):
        self.page.add_init_script("""(() => {
          var Real = window.ResizeObserver;
          window.observers = [];
          window.ResizeObserver = class extends Real {
            constructor(cb) { super(cb); this.watching = 0; window.observers.push(this); }
            observe(el) { this.watching++; super.observe(el); }
            disconnect() { this.watching = 0; super.disconnect(); }
          };
        })()""")
        self.home()
        self.assertGreater(self.page.evaluate("observers.reduce((n, o) => n + o.watching, 0)"), 0)
        self.page.evaluate("location.hash = '#/settings'")
        self.view(".panel").first.wait_for()
        self.page.evaluate("Hub.dropParked()")
        self.assertEqual(self.page.evaluate("observers.reduce((n, o) => n + o.watching, 0)"), 0)


class TestHomeWithNoShelf(UiCase):
    """L'accueil quand aucun rayon n'est affiché (réglages masqués, ou rien à proposer) : « Bonjour », une phrase, puis les bibliothèques en tuiles."""

    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: self.api("/api/me/settings", {"home_latest": "show", "home_unseen": "show", "home_requests": "show"}))

    def hide(self, *names):
        self.api("/api/me/settings", {name: "hide" for name in names})

    def tiles(self):
        return self.view(".libtiles a.libtile")

    def libraries(self):
        return self.api("/api/home")["libraries"]

    def test_the_libraries_appear_as_tiles_under_the_greeting_when_every_shelf_is_hidden(self):
        self.hide("home_latest", "home_unseen")
        self.open()
        self.tiles().first.wait_for()
        self.assertEqual(self.view(".shelf").count(), 0)
        libs = self.libraries()
        self.assertEqual(self.tiles().count(), len(libs))
        self.assertEqual(self.tiles().evaluate_all("els => els.map(e => e.getAttribute('href'))"), ["#/l/" + l["id"] for l in libs])
        self.assertEqual(self.view("h1.greeting").inner_text(), "Bonjour")                                          # serveur ouvert : pas de nom
        self.assertEqual(self.view(".libtiles-note").inner_text(), "Tu as masqué tous les rayons de l’accueil : Paramètres > Préférences, pour les remettre")
        for tile, lib in zip(self.tiles().all(), libs):
            self.assertEqual(tile.locator("b").inner_text(), lib["label"])
            self.assertEqual(tile.locator(".what > span").inner_text(), f"{lib['count']} élément" + ("s" if lib["count"] > 1 else ""))
        order = self.page.evaluate("(() => { var t = document.querySelector('.view:not([style*=\"none\"]) .libtiles'); var h = document.querySelector('.view:not([style*=\"none\"]) h1.greeting'); var n = document.querySelector('.view:not([style*=\"none\"]) .libtiles-note'); return [h.compareDocumentPosition(n), n.compareDocumentPosition(t)]; })()")
        self.assertEqual(order, [4, 4])                                                                              # « Bonjour », la phrase, puis les tuiles

    def test_a_tile_has_the_cover_of_the_latest_addition_or_the_colour_of_its_library(self):
        self.hide("home_latest", "home_unseen")

        def without_cover(route):
            data = route.fetch().json()
            for lib in data["libraries"]:
                if lib["id"] == "livres":
                    lib["recent"] = []
            route.fulfill(json=data)
        self.page.route("**/api/home", without_cover)
        pixel = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
        self.page.route("**/img/item/**", lambda route: route.fulfill(body=pixel, content_type="image/png"))          # les médias d'essai n'ont pas de pochette : une image d'un point
        self.open()
        self.tiles().first.wait_for()
        films, books = self.view(".libtiles a[data-lib=films]"), self.view(".libtiles a[data-lib=livres]")
        self.assertEqual(films.locator("img").count(), 1)
        self.assertTrue(films.locator("img").get_attribute("src").startswith("/img/item/"))
        self.assertEqual(books.locator("img").count(), 0)                                                            # rien à montrer : la couleur de la bibliothèque
        self.assertTrue(books.locator(".thumb").evaluate("e => getComputedStyle(e).backgroundColor !== 'rgba(0, 0, 0, 0)'"))
        colours = self.tiles().evaluate_all("els => els.map(e => getComputedStyle(e.querySelector('.dot')).backgroundColor)")
        self.assertEqual(len(set(colours)), len(colours))                                                            # chaque bibliothèque a sa couleur

    def test_with_one_shelf_still_shown_the_home_keeps_its_shelves_and_has_no_tiles(self):
        self.hide("home_unseen")
        self.open()
        self.view(".shelf.latest .card").first.wait_for()
        self.assertEqual(self.view(".libtiles").count(), 0)
        self.assertEqual(self.view(".libtiles-note").count(), 0)

    def test_a_home_with_nothing_to_resume_or_discover_says_so(self):
        self.hide("home_latest")                                                                                     # « Pas encore vu » est affiché, mais tout est vu
        seen = []
        for lib in ("films", "series"):
            for item in self.api(f"/api/library/{lib}")["items"]:
                self.api(f"/api/item/{item['id']}/seen", {"done": True})
                seen.append(item["id"])
        self.addCleanup(lambda: [self.api(f"/api/item/{i}/seen", {"done": False}) for i in seen])
        self.open()
        self.tiles().first.wait_for()
        self.assertEqual(self.view(".libtiles-note").inner_text(), "Rien à reprendre ni à découvrir pour l’instant")
        self.assertEqual(self.view(".shelf").count(), 0)

    def test_the_tiles_are_real_links_the_remote_reaches_and_the_first_has_the_focus(self):
        self.hide("home_latest", "home_unseen")
        self.open()
        self.tiles().first.wait_for()
        self.assertTrue(self.tiles().evaluate_all("els => els.every(e => e.tagName === 'A' && e.classList.contains('f') && e.getAttribute('href'))"))
        self.assertEqual(self.tiles().first.get_attribute("data-autofocus"), "1")
        self.until(lambda: self.page.evaluate("document.activeElement === document.querySelector('.libtiles a.libtile')"))      # le focus part sur la première tuile
        first, seen = self.focused(), []
        for _ in range(len(self.libraries()) + 1):
            self.press("ArrowRight")
            seen.append(self.page.evaluate("document.activeElement.getAttribute('data-lib')"))
        self.assertGreaterEqual(len({s for s in seen if s}), 3)                                                       # les flèches parcourent la grille
        self.tiles().first.focus()
        self.press("Enter", wait=500)
        self.assertIn("#/l/", self.page.url)

    def test_on_a_phone_the_tiles_are_one_or_two_columns_without_sideways_scroll(self):
        self.hide("home_latest", "home_unseen")
        self.page.set_viewport_size({"width": 390, "height": 800})
        self.open()
        self.tiles().first.wait_for()
        self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
        lefts = self.tiles().evaluate_all("els => els.map(e => Math.round(e.getBoundingClientRect().left))")
        self.assertLessEqual(len(set(lefts)), 2)
        self.assertTrue(self.tiles().evaluate_all("els => els.every(e => e.getBoundingClientRect().right <= innerWidth && e.getBoundingClientRect().height >= 44)"))       # dans l'écran, assez grandes au doigt

    def test_the_text_and_the_tiles_are_in_english(self):
        self.hide("home_latest", "home_unseen")
        self.context.add_cookies([{"name": "hub_lang", "value": "en", "url": self.base}])
        self.page.add_init_script("localStorage.setItem('hub.lang', JSON.stringify('en'))")
        self.open()
        self.tiles().first.wait_for()
        self.assertEqual(self.view(".libtiles-note").inner_text(), "You have hidden every shelf on the home page: Settings > Preferences, to bring them back")
        self.assertIn("Movies", self.tiles().locator("b").all_inner_texts())
        self.assertIn(" items", self.tiles().first.locator(".what > span").inner_text())
        self.assertEqual(self.page.evaluate("Hub.missing || []"), [])


class TestHomeNewArtist(UiCase):
    def test_the_arrival_of_an_artist_is_one_card_that_opens_his_page(self):
        db = self.run_.hub.db
        items = [dict(r) for r in db.query("SELECT * FROM items WHERE lib='musique'")]
        entries = [dict(r) for r in db.query("SELECT * FROM entries WHERE lib='musique'")]
        now = max([i["added"] for i in items] + [0]) + 1000
        new = [{**items[0], "id": f"nv{n}", "title": f"Album {n}", "sort": f"album {n}", "grp": "Nouvel Artiste", "added": now - n,
                "meta": json.dumps({"artist_id": "nouvelartiste"})} for n in range(3)]
        db.replace_library("musique", items + new, entries)
        self.addCleanup(db.replace_library, "musique", items, entries)
        self.open()
        card = self.view(".shelf.latest .card[data-type=artist]")
        card.first.wait_for()
        self.assertEqual(card.count(), 1)
        self.assertEqual(card.first.get_attribute("href"), "#/artist/musique/nouvelartiste")
        self.assertEqual(card.first.locator(".t").inner_text(), "Nouvel Artiste")
        self.assertIn("3 albums", card.first.locator(".s").inner_text())
        self.assertEqual(self.view(".shelf.latest .card[data-key^=nv]").count(), 0)             # ses trois albums ne sont plus là un par un
        self.assertEqual(card.first.get_attribute("data-lib"), "musique")


class TestHomeGreeting(unittest.TestCase):
    @unittest.skipUnless(sync_playwright, "Playwright absent")
    def test_the_greeting_uses_the_name_of_the_account(self):
        tmp = tempfile.mkdtemp()
        try:
            run = Running(tmp, password="secret")
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                context = browser.new_context()
                base = f"http://127.0.0.1:{run.port}"
                form = {"Content-Type": "application/x-www-form-urlencoded"}
                context.request.post(base + "/api/login", data="password=secret", headers=form)
                context.request.post(base + "/api/users", data=json.dumps({"name": "lea", "password": "motdepasse12", "role": "user"}), headers={"Content-Type": "application/json"})
                context.clear_cookies()
                context.request.post(base + "/api/login", data="user=lea&password=motdepasse12", headers=form)
                page = context.new_page()
                page.goto(base + "/")
                page.wait_for_selector(".greeting")
                self.assertEqual(page.locator(".greeting").inner_text(), "Bonjour lea")
                browser.close()
            run.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestSignOutOthers(unittest.TestCase):
    @unittest.skipUnless(sync_playwright, "Playwright absent")
    def test_the_account_panel_signs_out_the_other_devices_and_keeps_this_one(self):
        tmp = tempfile.mkdtemp()
        try:
            run = Running(tmp, password="secret")
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                base = f"http://127.0.0.1:{run.port}"
                form = {"Content-Type": "application/x-www-form-urlencoded"}
                here, elsewhere = browser.new_context(), browser.new_context()
                for context in (here, elsewhere):
                    context.request.post(base + "/api/login", data="password=secret", headers=form)
                    self.assertEqual(context.request.get(base + "/api/state").status, 200)
                page = here.new_page()
                page.goto(base + "/#/settings")
                page.locator(".tabs .tab", has_text="Mon compte").click()
                page.locator("[data-key=signout-others]").click()
                dialog = page.locator("[role=dialog]")
                dialog.locator("input[type=password]").fill("faux")
                dialog.get_by_role("button", name="Déconnecter").click()
                page.wait_for_function("document.querySelector('.formerr').textContent.length > 0")
                self.assertIn("incorrect", dialog.locator(".formerr").inner_text())
                self.assertEqual(elsewhere.request.get(base + "/api/state").status, 200)             # un mauvais mot de passe ne coupe rien
                dialog.locator("input[type=password]").fill("secret")
                dialog.get_by_role("button", name="Déconnecter").click()
                page.wait_for_function("document.getElementById('toast').textContent.includes('autres appareils')")
                self.assertEqual(elsewhere.request.get(base + "/api/state").status, 401)
                self.assertEqual(here.request.get(base + "/api/state").status, 200)                   # cet appareil reste connecté
                browser.close()
            run.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestRenameAccount(unittest.TestCase):
    """« Changer mon nom » (Paramètres > Mon compte) et « Renommer » (Administration > Comptes), à la télécommande."""

    def setUp(self):
        if not sync_playwright:
            self.skipTest("Playwright absent")
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.run_ = Running(self.tmp, password="secret")
        self.addCleanup(self.run_.stop)
        self.base = f"http://127.0.0.1:{self.run_.port}"
        token = self.api("/api/token", {"password": "secret"})["token"]
        self.alice = self.api("/api/users", {"name": "alice", "password": "motdepasse12"}, token)
        self.pw = sync_playwright().start()
        self.addCleanup(self.pw.stop)
        self.browser = self.pw.chromium.launch()
        self.addCleanup(self.browser.close)

    def api(self, path, body, token=""):
        headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
        return json.load(urllib.request.urlopen(urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers=headers)))

    def login_status(self, name, password):
        try:
            return urllib.request.urlopen(urllib.request.Request(self.base + "/api/token", data=json.dumps({"user": name, "password": password}).encode(), headers={"Content-Type": "application/json"})).status
        except urllib.error.HTTPError as e:
            e.close()
            return e.code

    def sign_in(self, name, password):
        page = self.browser.new_page()
        page.goto(self.base + "/login")
        page.fill("input[name=user]", name)
        page.fill("input[type=password]", password)
        page.keyboard.press("Enter")
        page.wait_for_selector("#nav .link", state="attached")
        return page

    def focused_key(self, page, key):
        page.wait_for_function("k => document.activeElement && document.activeElement.getAttribute('data-key') === k", arg=key)

    def wait_selected(self, page):
        """Le nom prérempli a le focus et il est sélectionné (H.form le sélectionne un instant après l'ouverture) : ce qu'on tape le remplace."""
        page.wait_for_function("(() => { var e = document.activeElement; return !!e && e.matches('[role=dialog] input[type=text]') && e.value.length > 0 && e.selectionStart === 0 && e.selectionEnd === e.value.length; })()")

    def test_an_account_changes_its_name_with_the_remote_and_sees_it_everywhere(self):
        page = self.sign_in("alice", "motdepasse12")
        page.goto(self.base + "/#/settings?tab=compte")
        page.locator("[data-key=mypw]").focus()
        page.keyboard.press("ArrowLeft")                                                           # à côté de « Changer mon mot de passe »
        self.focused_key(page, "myname")
        page.keyboard.press("Enter")
        dialog = page.locator("[role=dialog]")
        name = dialog.locator("input[autocomplete=username]")
        name.wait_for()
        self.assertEqual(name.input_value(), "alice")                                             # prérempli
        self.wait_selected(page)
        page.keyboard.type("Zoé")                                                                   # le texte prérempli est sélectionné : il est remplacé
        page.keyboard.press("Enter")                                                                # Entrée passe au mot de passe
        self.assertTrue(dialog.locator("input[type=password]").evaluate("e => e === document.activeElement"))
        page.keyboard.type("faux-mot-de-passe")
        page.keyboard.press("Enter")
        page.wait_for_function("document.querySelector('.formerr').textContent.length > 0")
        self.assertIn("incorrect", dialog.locator(".formerr").inner_text())
        dialog.locator("input[type=password]").fill("motdepasse12")
        dialog.locator("input[type=password]").press("Enter")
        page.wait_for_function("document.getElementById('toast').textContent.includes('Nom changé')")
        self.assertEqual(page.locator("#toast").inner_text(), "Nom changé. Utilise-le à ta prochaine connexion.")
        self.focused_key(page, "myname")                                                            # le focus revient au bouton
        page.locator("#views > .view:visible .panel .what b", has_text="Zoé").wait_for()           # Mon compte
        page.goto(self.base + "/#/")
        page.locator(".greeting", has_text="Bonjour Zoé").wait_for()                               # l'accueil
        self.assertEqual((self.login_status("Zoé", "motdepasse12"), self.login_status("alice", "motdepasse12")), (200, 401))

    def test_an_empty_name_is_refused_before_the_server(self):
        page = self.sign_in("alice", "motdepasse12")
        page.goto(self.base + "/#/settings?tab=compte")
        page.locator("[data-key=myname]").click()
        dialog = page.locator("[role=dialog]")
        dialog.locator("input[autocomplete=username]").fill("   ")
        dialog.locator("input[type=password]").fill("motdepasse12")
        dialog.locator("input[type=password]").press("Enter")
        dialog.locator(".formerr", has_text="nom").wait_for()
        self.assertEqual(self.login_status("alice", "motdepasse12"), 200)

    def test_the_administrator_renames_an_account_with_the_remote(self):
        page = self.sign_in("admin", "secret")
        page.goto(self.base + "/#/admin?tab=comptes")
        key = f"ren-{self.alice['id']}"
        page.locator(f'[data-key="pw-{self.alice["id"]}"]').focus()
        page.keyboard.press("ArrowLeft")                                                           # à côté de « Mot de passe »
        self.focused_key(page, key)
        self.assertEqual(page.locator(f'[data-key="{key}"]').get_attribute("aria-label"), "Renommer le compte de alice")
        page.keyboard.press("Enter")
        dialog = page.locator("[role=dialog]")
        field = dialog.locator("input")
        field.wait_for()
        self.assertEqual(field.input_value(), "alice")
        self.wait_selected(page)
        page.keyboard.type("ADMIN")
        page.keyboard.press("Enter")
        dialog.locator(".formerr", has_text="déjà pris").wait_for()                               # la fenêtre reste ouverte avec le refus du serveur
        field.fill("Zoé")
        field.press("Enter")
        page.locator(f'[data-user="{self.alice["id"]}"] .what b', has_text="Zoé").wait_for()
        self.focused_key(page, key)
        self.assertIn("Zoé", page.locator("#toast").inner_text())
        self.assertEqual(self.login_status("Zoé", "motdepasse12"), 200)

    def test_the_administrator_renames_their_own_account_with_their_password(self):
        page = self.sign_in("admin", "secret")
        page.goto(self.base + "/#/admin?tab=comptes")
        page.locator('[data-key="ren-default"]').click()
        dialog = page.locator("[role=dialog]")
        self.assertEqual(dialog.locator("input[type=password]").count(), 1)                        # son propre compte : même formulaire que « Changer mon nom »
        dialog.locator("input[autocomplete=username]").fill("Chef")
        dialog.locator("input[type=password]").fill("secret")
        dialog.locator("input[type=password]").press("Enter")
        page.locator('[data-user="default"] .what b', has_text="Chef").wait_for()
        self.focused_key(page, "ren-default")


class TestSettings(UiCase):
    """Deux pages à onglets : « Paramètres » (#/settings), ce qui concerne le compte connecté, et « Administration » (#/admin), ce qui concerne la médiathèque et les autres comptes."""

    def tabs(self):
        return self.view(".tabs .tab").all_inner_texts()

    def tab(self, name):
        self.view(".tabs .tab", has_text=name).click()

    def titles(self):
        return self.view(".panel h2").all_inner_texts()

    def selected(self):
        return self.view(".tabs .tab[aria-selected=true]").inner_text()

    def test_the_films_library_can_reread_its_covers(self):
        film = self.item("films", "Inception")
        urllib.request.urlopen(self.base + "/img/item/" + film["id"] + "?w=160").read()          # la vignette est dans le cache
        cache = self.run_.hub.images.cache
        before = len(list(cache.glob("*.jpg")))
        self.assertGreater(before, 0)
        self.open("#/admin")
        self.view("[data-key=covers-films]").click()
        self.page.locator("#toast.on", has_text="Covers à relire").wait_for()
        self.assertLess(len(list(cache.glob("*.jpg"))), before)
        self.assertEqual(self.view("[data-key^=covers-]").count(), 1)                              # seule la bibliothèque de films a ce bouton
        urllib.request.urlopen(self.base + "/img/item/" + film["id"] + "?w=160").read()          # et elle se refait à la demande

    def test_the_settings_keep_only_what_concerns_the_account(self):
        self.open("#/settings")
        self.view(".panel").first.wait_for()
        self.assertEqual(self.view("h1").inner_text(), "Paramètres")
        self.assertEqual(self.page.locator("#nav .tool[data-nav='#/settings']").get_attribute("aria-label"), "Paramètres")
        self.assertEqual(self.tabs(), ["Préférences", "Mon compte", "À propos"])

    def test_the_administration_has_its_own_entry_and_opens_on_the_media_library(self):
        self.open("#/")
        entries = self.page.locator("#nav .tool[data-nav]")
        self.assertEqual([entries.nth(i).get_attribute("data-nav") for i in range(entries.count())][-2:], ["#/admin", "#/settings"])      # juste avant l'engrenage
        self.assertEqual(self.page.locator("#nav .tool[data-nav='#/admin']").get_attribute("aria-label"), "Administration")
        self.page.locator("#nav .tool[data-nav='#/admin']").click()
        self.shown("#/admin")
        self.view(".panel").first.wait_for()
        self.assertEqual(self.view("h1").inner_text(), "Administration")
        self.assertEqual(self.tabs(), ["Médiathèque", "Demandes", "Suggestions", "Boîte de réception", "Comptes", "État", "Serveur"])
        self.assertEqual(self.selected(), "Médiathèque")
        self.assertEqual(self.titles(), ["Bibliothèques", "Sagas", "Entretien", "Tâches"])
        self.assertEqual(self.page.locator("#nav .tool[data-nav='#/admin']").get_attribute("aria-current"), "page")

    def test_the_about_tab_credits_tmdb_with_its_logo(self):
        """Les conditions de l'API TMDB demandent la mention et le logo : dans Paramètres > À propos, que tous les comptes voient, et plus dans le panneau Serveur."""
        self.open("#/settings?tab=apropos")
        credit = self.view(".credit-tmdb")
        credit.wait_for()
        self.assertIn("n’est ni approuvé ni certifié par TMDB", credit.inner_text())
        logo = credit.locator("img")
        self.assertEqual(logo.get_attribute("alt"), "TMDB")
        self.until(lambda: logo.evaluate("img => img.complete && img.naturalWidth > 0"))          # le fichier est bien servi
        self.assertIn("Version", self.view("dl").inner_text())
        self.open("#/admin?tab=serveur")
        self.view(".panel dl").wait_for()
        self.assertEqual(self.view(".credit-tmdb").count(), 0)

    def test_the_about_tab_shows_the_news_of_the_current_version(self):
        """Réglages › À propos montre « Nouveautés du hub », lues dans hub/CHANGELOG.md : la version la plus récente est celle du serveur."""
        from hub import __version__
        self.open("#/settings?tab=apropos")
        news = self.view(".news")
        news.first.wait_for()
        self.assertEqual(self.view(".about h2").all_inner_texts(), ["À propos", "Nouveautés du hub"])
        self.assertIn(__version__, news.first.inner_text())
        self.assertTrue(news.first.locator("li").count() > 0)

    def changelog(self, count):
        versions = [{"version": f"0.{40 - i}.0", "date": f"2026-10-{i + 1:02d}", "items": [f"Point {i}"]} for i in range(count)]
        self.page.route("**/api/changelog", lambda route: route.fulfill(content_type="application/json", body=json.dumps({"versions": versions})))

    def test_the_news_show_five_versions_and_the_remote_unfolds_the_rest(self):
        """Cinq versions d'abord, puis « Tout voir » déplie les autres ; à la télécommande, chaque version est un arrêt (le texte se lit en descendant) et le focus va sur la première version dépliée."""
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.changelog(7)
        self.open("#/settings?tab=apropos")
        more = self.view(".about .btn", has_text="Tout voir")
        more.wait_for()
        self.assertEqual(self.view(".news").count(), 5)
        self.assertIn("01/10/2026", self.view(".news").first.inner_text())          # la date à la façon du reste de l’interface (H.date)
        self.page.keyboard.press("ArrowDown")                                          # depuis l'onglet : la première version
        self.until(lambda: self.page.evaluate("document.activeElement.classList.contains('news')"))
        self.press(*["ArrowDown"] * 5)
        self.assertEqual(self.focused(), "Tout voir")
        self.press("Enter")
        self.until(lambda: self.view(".news").count() == 7)
        self.assertEqual(more.count(), 0)
        self.assertIn("0.35.0", self.focused())

    def test_the_news_are_hidden_when_the_route_fails(self):
        self.page.route("**/api/changelog", lambda route: route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "erreur interne"})))
        self.open("#/settings?tab=apropos")
        self.view(".credit-tmdb").wait_for()
        self.page.wait_for_timeout(300)
        self.assertEqual(self.view(".about h2").all_inner_texts(), ["À propos"])
        self.assertEqual(self.view(".news").count(), 0)
        self.assertEqual(self.page.locator("#toast.on").count(), 0)

    def bell(self):
        return self.page.locator("#nav .bell")

    def notifications(self):
        return self.page.locator(".veil .menu.notifs")

    def test_the_bell_shows_the_latest_news_and_leads_to_the_whole_list(self):
        """La cloche ouvre le centre de notifications : la dernière version seule, et un lien vers toute la liste ; Retour revient à la page d'où l'on venait."""
        self.changelog(3)
        self.open("#/")
        self.bell().click()
        box = self.notifications()
        box.wait_for()
        self.assertEqual(box.locator("h3").first.inner_text(), "Notifications")
        self.assertIn("Nouveautés du hub", box.inner_text())
        self.assertEqual(box.locator(".news").count(), 1)
        self.assertIn("0.40.0", box.locator(".news").inner_text())
        self.assertIn("Point 0", box.locator(".news").inner_text())
        box.locator(".btn", has_text="Voir toutes les nouveautés").click()
        self.shown("#/settings?tab=apropos")
        self.until(lambda: self.view(".about .news").count() == 3)
        self.assertEqual(self.page.locator(".veil").count(), 0)
        self.page.go_back()
        self.shown("#/")
        self.assertEqual(self.page.locator(".veil").count(), 0)

    def test_the_remote_reads_the_notification_closes_it_and_follows_the_link(self):
        self.page.add_init_script("localStorage.setItem('hub.device', JSON.stringify('tv'))")
        self.changelog(2)
        self.open("#/")
        self.bell().focus()
        self.press("Enter")
        self.notifications().wait_for()
        self.until(lambda: "0.40.0" in self.focused())                                 # le texte d'abord : il défile aux flèches s'il est long
        self.press("ArrowDown")
        self.assertEqual(self.focused(), "Voir toutes les nouveautés")
        self.press("Escape")
        self.until(lambda: self.notifications().count() == 0)
        self.assertEqual(self.focused(), "Notifications")                              # le focus revient sur la cloche
        self.press("Enter")
        self.notifications().wait_for()
        self.until(lambda: "0.40.0" in self.focused())
        self.press("ArrowDown", "Enter")
        self.shown("#/settings?tab=apropos")

    def test_the_notification_centre_says_when_it_is_empty_or_unreachable(self):
        def answering(status, body):
            return lambda route: route.fulfill(status=status, content_type="application/json", body=json.dumps(body))
        for status, body, text in ((200, {"versions": []}, "Aucune notification pour le moment."), (500, {"error": "erreur interne"}, "Impossible de charger les notifications.")):
            self.page.unroute("**/api/changelog")
            self.page.route("**/api/changelog", answering(status, body))
            self.open("#/")
            self.bell().click()
            box = self.notifications()
            box.wait_for()
            self.assertIn(text, box.inner_text())
            self.assertEqual(box.locator(".news").count(), 0)
            self.assertEqual(box.locator(".btn", has_text="Voir toutes les nouveautés").count(), 0)
            self.assertEqual(box.locator(".btn", has_text="Fermer").count(), 1)

    def test_a_slow_answer_opens_one_window_and_none_after_leaving_the_page(self):
        held = []
        self.page.route("**/api/changelog", lambda route: held.append(route))
        answer = json.dumps({"versions": [{"version": "0.40.0", "date": "2026-10-01", "items": ["Point"]}]})
        self.open("#/")
        self.bell().click()
        self.bell().click()
        self.until(lambda: len(held) >= 1)
        self.page.wait_for_timeout(200)
        self.assertEqual(len(held), 1)                                                 # le second appui ne relance rien
        self.page.evaluate("location.hash = '#/search'")
        self.shown("#/search")
        held[0].fulfill(content_type="application/json", body=answer)
        self.page.wait_for_timeout(300)
        self.assertEqual(self.notifications().count(), 0)                              # on est parti : la réponse tardive n'ouvre rien
        self.bell().click()                                                            # et la cloche marche encore
        self.until(lambda: len(held) == 2)
        held[1].fulfill(content_type="application/json", body=answer)
        self.notifications().wait_for()

    def test_the_old_management_addresses_lead_to_the_administration(self):
        for old, new in (("gestion", "Médiathèque"), ("taches", "Médiathèque"), ("serveur", "Serveur"), ("inbox", "Boîte de réception"), ("demandes", "Demandes"), ("comptes", "Comptes")):
            self.open("#/settings?tab=" + old)
            self.shown("#/admin?tab=" + {"gestion": "mediatheque", "taches": "mediatheque"}.get(old, old))
            self.view(".tabs").wait_for()
            self.assertEqual(self.view("h1").inner_text(), "Administration", old)
            self.until(lambda: self.selected().startswith(new))
        self.open("#/admin?tab=gestion")                                                           # l'ancien nom de l'onglet, dans la nouvelle adresse
        self.view(".tabs").wait_for()
        self.assertEqual(self.selected(), "Médiathèque")

    def test_each_tab_has_its_own_panels(self):
        self.open("#/settings")
        self.view(".tabs").wait_for()
        for name, titles in (("Préférences", ["Interface", "Lecture", "Langues", "Affichage"]), ("Mon compte", ["Mon compte"]), ("À propos", ["À propos", "Nouveautés du hub"])):
            self.tab(name)
            self.until(lambda: self.selected() == name)
            self.until(lambda: self.titles() == titles)                                      # « Nouveautés du hub » arrive après le fetch du journal : on attend l'état, pas un instant
            self.assertEqual(self.titles(), titles, name)
        self.open("#/admin")
        self.view(".tabs").wait_for()
        for name, titles in (("Comptes", ["Comptes"]), ("Serveur", ["Serveur", "Sauvegarde"]), ("Médiathèque", ["Bibliothèques", "Sagas", "Entretien", "Tâches"])):
            self.tab(name)
            self.until(lambda: self.selected() == name)
            self.assertEqual(self.titles(), titles, name)
        self.tab("Serveur")
        self.until(lambda: self.selected() == "Serveur")
        self.assertIn("Version", self.view("dl").inner_text())

    def test_the_libraries_are_always_unfolded(self):
        """Chaque bibliothèque a sa ligne et ses boutons dès l'ouverture : plus de « Détail par bibliothèque » à déplier, même pendant une mise à jour."""
        self.open("#/admin")
        self.view(".panel").first.wait_for()
        total = len(self.api("/api/state")["libraries"])
        self.assertEqual(self.view("[data-key=libs-toggle]").count(), 0)
        self.assertEqual(self.view(".line[data-lib]").count(), total)
        self.assertEqual(self.view("[data-key^=scan-]").count(), total + 1)                        # « Tout mettre à jour » et un bouton par bibliothèque
        self.view("[data-key=scan-all]").click()                                                     # la page se reconstruit pendant la mise à jour : les lignes restent
        self.page.wait_for_timeout(2500)
        self.assertEqual(self.view(".line[data-lib]").count(), total)

    def test_the_former_tabs_lead_to_their_new_place(self):
        for old in ("lecture", "interface"):
            self.open("#/settings?tab=" + old)
            self.until(lambda: self.selected() == "Préférences")

    def test_the_preferences_are_one_tab_in_four_panels(self):
        """Interface : l'appareil, la taille du texte et la langue. Lecture : la vidéo et le son. Langues : celles du compte pour le son et les sous-titres (vides par défaut).
        Affichage : les rayons de l'accueil et l'ouverture des bibliothèques."""
        self.open("#/settings?tab=preferences")
        self.view(".panel").first.wait_for()
        panels = self.view(".panel")
        self.assertEqual(panels.count(), 4)
        self.assertEqual(panels.nth(0).locator(".line .what b").all_inner_texts(), ["Appareil", "Taille du texte", "Langue"])
        self.assertEqual(panels.nth(1).locator(".line .what b").all_inner_texts(), ["Qualité", "Son surround 5.1"])
        self.assertEqual(panels.nth(2).locator(".line .what b").all_inner_texts(), ["Langues du son", "Langues des sous-titres", "Sous-titres d’office"])
        self.assertEqual(panels.nth(3).locator(".line .what b").all_inner_texts(), ["Bibliothèque de musique", "Bibliothèque de films", "Rangées par rayon", "Nouveautés", "Pas encore vu", "Pas encore vu : trier par", "Tes demandes sont arrivées", "Parce que tu as aimé…", "Masquer les épisodes non vus"])

    def test_the_tabs_stay_at_the_top_when_the_page_scrolls(self):
        self.page.set_viewport_size({"width": 1280, "height": 300})
        self.open("#/admin")
        self.view(".tabs").wait_for()
        self.page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        self.page.wait_for_timeout(200)
        self.assertGreater(self.page.evaluate("window.scrollY"), 50)
        top = self.view(".tabs").evaluate("el => el.getBoundingClientRect().top")
        self.assertTrue(0 <= top < 120, top)

    def test_a_button_of_the_media_library_tab_does_not_scroll_the_page_back_to_the_top(self):
        self.page.set_viewport_size({"width": 1280, "height": 300})
        self.open("#/admin")
        self.view(".tabs").wait_for()
        button = self.view("[data-key^='scan-']:not([data-key='scan-all'])").last
        button.click()                                  # Playwright amène le bouton à l'écran avant de cliquer : on mesure après
        before = self.page.evaluate("window.scrollY")
        self.assertGreater(before, 50)
        self.page.locator("#toast.on", has_text="Mise à jour lancée").wait_for()
        self.page.wait_for_timeout(2500)                # la page est reconstruite quand la mise à jour change l'état des bibliothèques
        self.assertEqual(self.page.evaluate("window.scrollY"), before)

    def test_the_account_chooses_how_the_music_library_opens(self):
        self.addCleanup(lambda: self.api("/api/me/settings", {"music_view": "albums"}))
        self.open("#/settings?tab=preferences")
        panel = self.view(".panel", has_text="Affichage")
        panel.wait_for()
        self.assertIn("Albums", panel.inner_text())
        panel.locator(".line", has_text="musique").locator("button", has_text="Changer").click()
        self.page.locator(".menu .opt .lbl", has_text="Artistes").click()
        self.until(lambda: self.api("/api/me/settings")["settings"]["music_view"] == "artists")
        self.until(lambda: "Artistes" in self.view(".panel", has_text="Affichage").inner_text())
        panel = self.view(".panel", has_text="Affichage")
        panel.locator(".line", has_text="musique").locator("button", has_text="Changer").click()
        self.page.locator(".menu .opt .lbl", has_text="Albums").click()
        self.until(lambda: self.api("/api/me/settings")["settings"]["music_view"] == "albums")

    def test_the_tab_chosen_is_remembered(self):
        """Chaque page garde le sien : choisir un onglet d'Administration ne change pas celui de Paramètres."""
        self.open("#/settings")
        self.view(".tabs").wait_for()
        self.tab("Mon compte")
        self.open("#/admin")
        self.view(".tabs").wait_for()
        self.tab("Comptes")
        self.page.reload()
        self.view(".tabs").wait_for()
        self.assertEqual(self.selected(), "Comptes")
        self.open("#/settings")
        self.view(".tabs").wait_for()
        self.assertEqual(self.selected(), "Mon compte")
        self.open("#/settings?tab=preferences")
        self.view(".tabs").wait_for()
        self.assertEqual(self.selected(), "Préférences")

    def test_the_tabs_are_reached_with_the_remote(self):
        self.open("#/admin?tab=mediatheque")
        self.view(".tabs .tab").first.wait_for()
        self.view(".tabs .tab", has_text="Médiathèque").focus()
        self.press("ArrowRight", "ArrowRight", "ArrowRight", "Enter", wait=300)          # Médiathèque, Demandes, Suggestions, Boîte de réception
        self.assertEqual(self.selected(), "Boîte de réception")

    def test_the_tasks_unfold_one_by_one_or_all_at_once(self):
        self.open("#/admin")
        self.view(".tabs").wait_for()
        self.view(".job").first.wait_for()
        jobs = self.view(".job .jhead")
        total = jobs.count()
        self.assertGreaterEqual(total, 2)
        self.assertEqual(self.view(".job .jhead[aria-expanded=true]").count(), 0)
        jobs.nth(1).click()
        self.assertEqual(self.view(".job .jhead[aria-expanded=true]").count(), 1)
        self.view("button", has_text="Tout déplier").click()
        self.assertEqual(self.view(".job .jhead[aria-expanded=true]").count(), total)
        self.assertEqual(self.view("button", has_text="Tout replier").count(), 1)
        self.view("button", has_text="Tout replier").click()
        self.assertEqual(self.view(".job .jhead[aria-expanded=true]").count(), 0)

    def test_a_running_task_log_keeps_its_scroll_and_the_focus_while_it_grows(self):
        import threading
        grow, bottom = threading.Event(), threading.Event()

        def work(log):
            for n in range(100):
                log(f"ligne {n}")
            grow.wait(20)
            for n in range(100, 140):
                log(f"ligne {n}")
            bottom.wait(20)
            log("ligne finale")
        self.addCleanup(lambda: (grow.set(), bottom.set(), self.run_.wait_jobs()))
        self.run_.hub.jobs._submit("Essai défilement", work)
        self.open("#/admin?tab=mediatheque")
        job = self.view(".job", has_text="Essai défilement")
        job.locator(".jhead").click()
        pre = job.locator("pre")
        pre.wait_for()
        self.page.wait_for_function("document.querySelector('.job pre').textContent.indexOf('ligne 99') >= 0")
        self.assertGreater(pre.evaluate("el => el.scrollHeight - el.clientHeight"), 100)
        head = job.locator(".jhead")
        head.focus()
        head.evaluate("el => { window.__head = el; }")
        pre.evaluate("el => { el.scrollTop = 80; }")
        grow.set()
        self.page.wait_for_function("document.querySelector('.job pre').textContent.indexOf('ligne 139') >= 0", timeout=10000)
        self.assertEqual(pre.evaluate("el => el.scrollTop"), 80)                     # le journal n'est pas revenu en haut
        self.assertTrue(self.page.evaluate("document.activeElement === window.__head"))   # le focus est resté sur l'en-tête (rien n'a été reconstruit)
        pre.evaluate("el => { el.scrollTop = el.scrollHeight; }")                    # lu jusqu'en bas : on suit la fin du journal
        bottom.set()
        self.page.wait_for_function("document.querySelector('.job pre').textContent.indexOf('ligne finale') >= 0", timeout=10000)
        self.page.wait_for_function("(() => { var p = document.querySelector('.job pre'); return p.scrollHeight - p.scrollTop - p.clientHeight < 4; })()")

    def test_the_text_selected_in_a_running_log_survives_its_updates(self):
        import threading
        grow, finish = threading.Event(), threading.Event()

        def work(log):
            for n in range(100):
                log(f"ligne {n}")
            grow.wait(20)
            for n in range(100, 140):
                log(f"ligne {n}")
            finish.wait(20)          # la tâche reste en cours : sa fin referait toute la page
        self.addCleanup(lambda: (grow.set(), finish.set(), self.run_.wait_jobs()))
        self.run_.hub.jobs._submit("Essai sélection", work)
        self.open("#/admin?tab=mediatheque")
        job = self.view(".job", has_text="Essai sélection")
        job.locator(".jhead").click()
        self.page.wait_for_function("document.querySelector('.job pre').textContent.indexOf('ligne 99') >= 0")
        job.locator("pre").evaluate("el => { var r = document.createRange(); r.setStart(el.firstChild, 0); r.setEnd(el.firstChild, 7); var s = getSelection(); s.removeAllRanges(); s.addRange(r); }")
        self.assertEqual(self.page.evaluate("getSelection().toString()"), "ligne 0")
        grow.set()
        self.page.wait_for_function("document.querySelector('.job pre').textContent.indexOf('ligne 139') >= 0", timeout=10000)
        self.assertEqual(self.page.evaluate("getSelection().toString()"), "ligne 0")          # copier un extrait d'une tâche en cours n'est pas interrompu par la mise à jour

    def test_a_task_view_that_is_gone_stops_polling_even_when_a_reply_is_late(self):
        import threading
        release = threading.Event()
        self.addCleanup(lambda: (release.set(), self.run_.wait_jobs()))
        self.run_.hub.jobs._submit("Essai minuteur", lambda log: release.wait(30))
        self.open("#/")
        self.page.evaluate("location.hash = '#/admin?tab=mediatheque'")
        self.shown("#/admin?tab=mediatheque")
        self.view(".job", has_text="Essai minuteur").wait_for()
        self.page.evaluate("""() => {          // les réponses de /api/jobs arrivent une seconde plus tard ; on compte les appels
          var fetchNow = window.fetch; window.jobsCalls = 0;
          window.fetch = function (url) {
            if (String(url).indexOf('/api/jobs') < 0) return fetchNow.apply(this, arguments);
            var self = this, args = arguments; window.jobsCalls += 1;
            return new Promise(function (ok) { setTimeout(ok, 1000); }).then(function () { return fetchNow.apply(self, args); });
          };
        }""")
        self.page.evaluate("() => { Hub.current().view.refresh(); history.back(); }")          # une interrogation part, puis la page est quittée (la vue est détruite) avant sa réponse
        self.shown("#/")
        self.page.wait_for_timeout(3500)          # la réponse arrive, puis un tour de 1,5 s s'écoulerait si le minuteur était réarmé
        self.assertEqual(self.page.evaluate("window.jobsCalls"), 1)

    def test_an_open_log_keeps_its_scroll_when_another_task_arrives_or_is_unfolded(self):
        import threading
        release = threading.Event()

        def work(log):
            for n in range(100):
                log(f"ligne {n}")
            release.wait(20)
        self.addCleanup(lambda: (release.set(), self.run_.wait_jobs()))
        self.run_.hub.jobs._submit("Essai long", work)
        self.open("#/admin?tab=mediatheque")
        first = self.view(".job", has_text="Essai long")
        first.locator(".jhead").click()
        self.page.wait_for_function("document.querySelector('.job pre').textContent.indexOf('ligne 99') >= 0")
        first.locator("pre").evaluate("el => { el.scrollTop = 80; }")
        self.run_.hub.jobs._submit("Essai court", lambda log: log("fait"))          # attend derrière la première : la liste gagne une tâche, le panneau est refait
        second = self.view(".job", has_text="Essai court")
        second.wait_for(timeout=10000)
        self.assertEqual(self.view(".job", has_text="Essai long").locator("pre").evaluate("el => el.scrollTop"), 80)
        second.locator(".jhead").click()                                          # déplier une autre tâche refait le panneau aussi
        second.locator(".muted").wait_for()
        self.assertEqual(self.view(".job", has_text="Essai long").locator("pre").evaluate("el => el.scrollTop"), 80)

    def test_every_task_of_the_history_is_listed_not_only_the_last_six(self):
        self.open("#/admin?tab=mediatheque")
        self.view(".job").first.wait_for()
        listed = self.view(".job").count()
        self.assertEqual(listed, min(30, len(self.api("/api/jobs")["jobs"])))


class TestSettingsOfAnOrdinaryAccount(unittest.TestCase):
    @unittest.skipUnless(sync_playwright, "Playwright absent")
    def test_only_the_settings_are_shown_and_the_administration_is_out_of_reach(self):
        tmp = tempfile.mkdtemp()
        try:
            run = Running(tmp, password="secret")
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                context = browser.new_context()
                base = f"http://127.0.0.1:{run.port}"
                form = {"Content-Type": "application/x-www-form-urlencoded"}
                context.request.post(base + "/api/login", data="password=secret", headers=form)
                context.request.post(base + "/api/users", data=json.dumps({"name": "lea", "password": "motdepasse12", "role": "user"}), headers={"Content-Type": "application/json"})
                context.request.post(base + "/api/logout")
                context.clear_cookies()
                context.request.post(base + "/api/login", data="user=lea&password=motdepasse12", headers=form)
                page = context.new_page()
                page.goto(base + "/#/settings")
                page.wait_for_selector(".tabs .tab")
                self.assertEqual(page.locator(".tabs .tab").all_inner_texts(), ["Préférences", "Mon compte", "À propos"])
                self.assertEqual(page.locator("#nav [data-nav='#/admin']").count(), 0)                 # pas d'entrée Administration dans la barre
                page.locator(".tabs .tab", has_text="Mon compte").click()
                page.wait_for_selector(".panel h2")
                self.assertEqual(page.locator(".panel h2").all_inner_texts(), ["Mon compte"])
                page.locator(".tabs .tab", has_text="À propos").click()
                page.locator("#views > .view:visible .credit-tmdb img").wait_for()                     # la mention TMDB, que ce compte ne voyait jamais
                for old in ("serveur", "gestion", "demandes"):                                         # un onglet parti dans Administration ne s'ouvre pas pour lui
                    page.goto(base + "/#/settings?tab=" + old)
                    shown = page.locator("#views > .view:visible .tabs .tab[aria-selected=true]")       # l'ancienne page reste, cachée, derrière la nouvelle
                    shown.wait_for()
                    self.assertEqual(shown.inner_text(), "Préférences", old)
                page.goto(base + "/#/admin")                                                           # l'ancienne adresse de ses paramètres y mène encore
                page.wait_for_function("location.hash === '#/settings'")
                self.assertEqual(page.locator("#views > .view:visible h1").inner_text(), "Paramètres")
                browser.close()
            run.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestArtistLinksOfAnOrdinaryAccount(unittest.TestCase):
    @unittest.skipUnless(sync_playwright and fixtures.FFMPEG, "Playwright ou ffmpeg absent")
    def test_the_links_are_read_only(self):
        tmp = tempfile.mkdtemp()
        try:
            run = Running(tmp, password="secret")
            artist, _ = give_artist_a_sheet(run.hub.db)
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                context = browser.new_context()
                base = f"http://127.0.0.1:{run.port}"
                form = {"Content-Type": "application/x-www-form-urlencoded"}
                context.request.post(base + "/api/login", data="password=secret", headers=form)
                context.request.post(base + "/api/users", data=json.dumps({"name": "lea", "password": "motdepasse12", "role": "user"}), headers={"Content-Type": "application/json"})
                context.request.post(base + "/api/logout")
                context.clear_cookies()
                context.request.post(base + "/api/login", data="user=lea&password=motdepasse12", headers=form)
                page = context.new_page()
                page.goto(f"{base}/#/artist/musique/{artist}")
                page.wait_for_selector(".links-out a")
                self.assertEqual(page.locator(".links-out a").all_inner_texts(), ["Site officiel", "Wikipédia", "MusicBrainz"])
                self.assertEqual(page.locator(".links-out .linkx").count(), 0)
                self.assertEqual(page.locator(".links-out .btn", has_text="Ajouter un lien").count(), 0)
                refused = context.request.post(f"{base}/api/artist/musique/{artist}/links", data=json.dumps({"url": "https://example.org/"}), headers={"Content-Type": "application/json"})
                self.assertEqual(refused.status, 403)                      # le serveur refuse aussi : l'interface n'est pas la seule garde
                browser.close()
            run.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class InboxUiCase(unittest.TestCase):
    """La boîte de réception dans le navigateur : la page « Envoyer », le droit « Envoyer » d'un compte, l'onglet de l'administrateur.

    Un serveur avec comptes (`admin` / `secret`, `alice` a le droit d'envoyer, `bob` non) pour toute la classe ; la boîte est vidée entre deux tests.
    """
    PASSWORD = "motdepasse12"

    @classmethod
    def setUpClass(cls):
        if not sync_playwright:
            raise unittest.SkipTest("Playwright absent")
        cls.tmp = tempfile.mkdtemp()
        cls.run_ = Running(cls.tmp, password="secret")
        cls.hub = cls.run_.hub
        cls.base = f"http://127.0.0.1:{cls.run_.port}"
        from hub import accounts
        cls.alice = accounts.create(cls.hub.db, "alice", cls.PASSWORD)
        cls.bob = accounts.create(cls.hub.db, "bob", cls.PASSWORD)
        accounts.set_can_upload(cls.hub.db, cls.alice["id"], True)
        cls.admin_id = next(row["id"] for row in accounts.rows(cls.hub.db) if row["role"] == "admin")
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()
        cls.box = Path(cls.tmp) / "data" / "inbox"

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.run_.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        shutil.rmtree(self.box, ignore_errors=True)
        inbox = self.hub.inbox
        inbox.keep_free = 0                                  # le disque de la machine d'essai n'a pas à avoir 10 Go de libres
        self.errors = []
        self.pages = []

    def tearDown(self):
        for context in self.pages:
            for page in context.pages:
                page.unroute_all(behavior="ignoreErrors")           # une route en vol (`route.fetch`) échoue à la fermeture du contexte, et l'erreur tomberait sur le test suivant
            context.close()
        self.hub.inbox.keep_free = 0
        shutil.rmtree(self.box, ignore_errors=True)
        self.assertEqual(self.errors, [], "erreurs JavaScript")

    # --- Aides ---------------------------------------------------------------
    def session(self, name, lang=None, device=None, width=1280):
        """Une page connectée en tant que `name` (l'administrateur se connecte avec `secret`)."""
        context = self.browser.new_context(viewport={"width": width, "height": 900}, accept_downloads=True)
        self.pages.append(context)
        if lang:
            context.add_cookies([{"name": "hub_lang", "value": lang, "url": self.base}])
            context.add_init_script(f"localStorage.setItem('hub.lang', JSON.stringify('{lang}'))")
        if device:
            context.add_init_script(f"localStorage.setItem('hub.device', JSON.stringify('{device}'))")
        page = context.new_page()
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" and "Failed to load resource" not in m.text else None)
        watch_requests(self, page)
        page.goto(self.base + "/login")
        page.fill("input[name=user]", name)
        page.fill("input[type=password]", "secret" if name == "admin" else self.PASSWORD)
        page.keyboard.press("Enter")
        page.wait_for_selector("#nav .link", state="attached")
        return page

    def token(self, name):
        req = urllib.request.Request(self.base + "/api/token", data=json.dumps({"user": name, "password": "secret" if name == "admin" else self.PASSWORD}).encode(), headers={"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req))["token"]

    def users(self):
        req = urllib.request.Request(self.base + "/api/users", headers={"Authorization": "Bearer " + self.token("admin")})
        return {u["name"]: u for u in json.load(urllib.request.urlopen(req))["users"]}

    def put(self, name, filename, data=b"contenu", mtime=None, dir=None):
        """Un fichier dans la boîte de `name` (dans son sous-dossier `dir`, s'il y en a un), par l'API."""
        url = self.base + "/api/inbox?name=" + urllib.parse.quote(filename) + ("&dir=" + urllib.parse.quote(dir) if dir else "")
        req = urllib.request.Request(url, data=data, method="POST", headers={"Authorization": "Bearer " + self.token(name), "Content-Type": "application/octet-stream"})
        stored = json.load(urllib.request.urlopen(req))
        if mtime:
            os.utime(self.box / stored["account"] / stored["dir"] / stored["name"], (mtime, mtime))
        return stored

    def member(self, name):
        """Un compte qui a le droit d'envoyer, retiré à la fin du test (les autres tests comptent les comptes)."""
        from hub import accounts
        row = accounts.create(self.hub.db, name, self.PASSWORD)
        accounts.set_can_upload(self.hub.db, row["id"], True)
        self.addCleanup(lambda: accounts.by_id(self.hub.db, row["id"]) and accounts.delete(self.hub.db, row["id"]))
        return row

    def admin_inbox(self, **kw):
        """La liste de la boîte de réception, vue par l'administrateur."""
        page = self.session("admin", **kw)
        page.goto(self.base + "/#/admin?tab=inbox")
        page.locator("#views > .view:visible .inbox-file").first.wait_for()
        return page, page.locator("#views > .view:visible .inbox-file")

    def shown(self, page, hash):
        page.wait_for_function("h => { var c = window.Hub.current(); return !!c && c.hash === h && c.el.style.display !== 'none'; }", arg=hash)

    def upload_page(self, name="alice", **kw):
        page = self.session(name, **kw)
        page.goto(self.base + "/#/upload")
        self.shown(page, "#/upload")
        page.wait_for_selector("#views > .view:visible .used .usedline")             # la page a lu l'espace utilisé
        return page

    def send(self, page, *files):
        """Choisit des fichiers `(nom, octets)` comme le ferait la personne avec le bouton « Choisir des fichiers »."""
        page.set_input_files("#views > .view:visible input[type=file]:not([webkitdirectory])", [{"name": n, "mimeType": "application/octet-stream", "buffer": b} for n, b in files])

    def sends(self, page, state=""):
        return page.locator("#views > .view:visible .send" + (f'[data-state="{state}"]' if state else ""))

    def sending(self, page):
        """Attend qu'un envoi soit en cours avec une progression visible."""
        page.wait_for_function("(() => { var m = document.querySelector('#views > .view:not([style*=\"none\"]) .send[data-state=\"send\"] .meter'); return !!m && !m.hidden && +m.getAttribute('aria-valuenow') > 0; })()", timeout=15000)

    def throttle(self, page, bytes_per_second):
        cdp = page.context.new_cdp_session(page)
        cdp.send("Network.enable")
        cdp.send("Network.emulateNetworkConditions", {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": bytes_per_second})

    def stored(self, folder_name="alice"):
        """Les fichiers du dossier `folder_name` de la boîte : le dossier porte le nom du compte."""
        folder = self.box / folder_name
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def wait_for(self, condition, tries=100):
        for _ in range(tries):
            if condition():
                return
            time.sleep(0.1)
        self.fail("la condition n'est jamais devenue vraie")

    # --- Le droit « Envoyer » ----------------------------------------------------
    def test_the_entry_and_the_page_exist_only_for_those_who_may_upload(self):
        for name, allowed in (("alice", True), ("admin", True), ("bob", False)):
            with self.subTest(name=name):
                page = self.session(name)
                self.assertEqual(page.locator('#nav [data-nav="#/upload"]').count(), 1 if allowed else 0)
                page.goto(self.base + "/#/upload")
                if allowed:
                    self.shown(page, "#/upload")
                    self.assertEqual(page.locator("#views > .view:visible h1").inner_text(), "Envoyer")
                else:
                    page.locator("#toast", has_text="Tu n’as pas le droit d’envoyer des fichiers").wait_for()
                    self.shown(page, "#/")                                                 # l'adresse directe retombe sur l'accueil
                    self.assertEqual(page.locator("#views > .view:visible .upload").count(), 0)

    def rights_box(self, page, who):
        """La boîte « Droits de {nom} » du compte `who`, ouverte depuis Administration > Comptes."""
        page.goto(self.base + "/#/admin?tab=comptes")
        page.locator(f'[data-key="rights-{who["id"]}"]').click()
        page.locator(".menu.rightsbox").wait_for()
        return page.locator(".menu.rightsbox")

    def calls(self, page):
        """Les appels d'écriture de droits que la page envoie : « rights » et « upload »."""
        seen = []
        page.on("request", lambda r: seen.append(r.url.rsplit("/", 1)[1]) if r.method == "POST" and re.search(r"/api/user/\w+/(rights|upload)$", r.url) else None)
        return seen

    def reset_rights(self, row):
        """Les droits du compte `row` sont remis comme au départ à la fin du test (la classe partage ses comptes)."""
        from hub import accounts
        def undo():
            ids = [lib.id for lib in self.hub.cfg.libraries]
            accounts.set_can_upload(self.hub.db, row["id"], row["id"] == self.alice["id"])
            accounts.set_rights(self.hub.db, row["id"], set(ids), {i: {"view": True, "play": True, "download": True} for i in ids})
        self.addCleanup(undo)

    def test_the_administrator_gives_and_withdraws_the_right_in_the_rights_box(self):
        self.reset_rights(self.bob)
        page = self.session("admin")
        page.goto(self.base + "/#/admin?tab=comptes")
        line = page.locator(f'[data-user="{self.bob["id"]}"]')
        line.wait_for()
        self.assertEqual(page.locator(f'[data-key="upload-{self.bob["id"]}"]').count(), 0)               # plus de pastille à part dans la ligne du compte
        self.assertIn("Envoyer des fichiers : non", line.locator("[data-rights]").inner_text())
        box = self.rights_box(page, self.bob)
        self.assertEqual(box.locator(".rrow[data-upload-right] b").inner_text(), "Envoyer des fichiers")
        yes, no = box.locator('[data-key="r-upload-yes"]'), box.locator('[data-key="r-upload-no"]')
        self.assertEqual((yes.inner_text().strip("✓ \n"), no.inner_text().strip("✓ \n")), ("Oui", "Non"))
        self.assertEqual((yes.get_attribute("aria-pressed"), no.get_attribute("aria-pressed")), ("false", "true"))
        self.assertTrue(yes.evaluate("e => e.classList.contains('f')") and no.evaluate("e => e.classList.contains('f')"))       # atteignables à la télécommande
        yes.click()
        self.assertEqual((yes.get_attribute("aria-pressed"), no.get_attribute("aria-pressed")), ("true", "false"))
        self.assertFalse(self.users()["bob"]["can_upload"])                                              # rien n'est écrit avant « Enregistrer »
        box.locator(".btn", has_text="Enregistrer").click()
        page.locator(".menu.rightsbox").wait_for(state="detached")
        line.locator("[data-rights]", has_text="Envoyer des fichiers : oui").wait_for()
        self.assertTrue(self.users()["bob"]["can_upload"])
        bob = self.session("bob")                                                                        # le droit vaut tout de suite
        self.assertEqual(bob.locator('#nav [data-nav="#/upload"]').count(), 1)
        box = self.rights_box(page, self.bob)
        self.assertEqual(box.locator('[data-key="r-upload-yes"]').get_attribute("aria-pressed"), "true")
        box.locator('[data-key="r-upload-no"]').click()
        box.locator(".btn", has_text="Enregistrer").click()
        line.locator("[data-rights]", has_text="Envoyer des fichiers : non").wait_for()
        self.assertFalse(self.users()["bob"]["can_upload"])

    def test_an_administrator_always_sends_and_has_no_box_for_it(self):
        page = self.session("admin")
        page.goto(self.base + "/#/admin?tab=comptes")
        line = page.locator(f'[data-user="{self.admin_id}"]')
        line.wait_for()
        self.assertIn("toujours", line.locator("[data-upload]").inner_text())
        self.assertEqual(line.locator('[data-key^="upload-"], [data-key^="rights-"]').count(), 0)       # ni interrupteur, ni boîte pour cela

    def test_only_what_changed_is_sent(self):
        self.reset_rights(self.bob)
        page = self.session("admin")
        calls = self.calls(page)
        box = self.rights_box(page, self.bob)
        box.locator('[data-key="r-upload-yes"]').click()                                                 # le droit d'envoi seul
        box.locator(".btn", has_text="Enregistrer").click()
        page.locator(".menu.rightsbox").wait_for(state="detached")
        self.assertEqual(calls, ["upload"])
        box = self.rights_box(page, self.bob)
        box.locator('[data-key="r-download-films"]').click()                                             # un droit de bibliothèque seul
        box.locator(".btn", has_text="Enregistrer").click()
        page.locator(".menu.rightsbox").wait_for(state="detached")
        self.assertEqual(calls, ["upload", "rights"])
        box = self.rights_box(page, self.bob)
        box.locator('[data-key="r-download-films"]').click()                                             # remis comme avant, avec le droit d'envoi retiré : les deux partent
        box.locator('[data-key="r-upload-no"]').click()
        box.locator(".btn", has_text="Enregistrer").click()
        page.locator(".menu.rightsbox").wait_for(state="detached")
        self.assertEqual(sorted(calls[2:]), ["rights", "upload"])

    def test_one_refusal_says_which_part_failed_and_keeps_the_box_open(self):
        self.reset_rights(self.bob)
        page = self.session("admin")
        calls = self.calls(page)
        page.route("**/api/user/*/rights", lambda route: route.fulfill(status=500, content_type="application/json", body='{"error": "disque en panne"}'))
        box = self.rights_box(page, self.bob)
        box.locator('[data-key="r-upload-yes"]').click()
        box.locator('[data-key="r-download-films"]').click()
        box.locator(".btn", has_text="Enregistrer").click()
        error = box.locator(".formerr")
        error.filter(has_text="disque en panne").wait_for()
        self.assertIn("Envoyer des fichiers", error.inner_text())
        self.assertIn("enregistré", error.inner_text())                                                  # l'envoi, lui, a réussi : on le dit
        self.assertTrue(self.users()["bob"]["can_upload"])
        self.assertEqual(self.users()["bob"]["rights"]["films"]["download"], True)                       # les droits de bibliothèque, non
        self.assertEqual(page.locator(".menu.rightsbox").count(), 1)                                     # la boîte reste ouverte
        page.unroute("**/api/user/*/rights")
        del calls[:]
        box.locator(".btn", has_text="Enregistrer").click()                                              # on réessaie : seul ce qui manque est renvoyé
        page.locator(".menu.rightsbox").wait_for(state="detached")
        self.assertEqual(calls, ["rights"])
        self.assertEqual(self.users()["bob"]["rights"]["films"]["download"], False)
        self.assertTrue(self.users()["bob"]["can_upload"])

    def test_closing_after_a_half_saved_attempt_shows_what_was_saved(self):
        self.reset_rights(self.bob)
        page = self.session("admin")
        page.route("**/api/user/*/rights", lambda route: route.fulfill(status=500, content_type="application/json", body='{"error": "disque en panne"}'))
        box = self.rights_box(page, self.bob)
        box.locator('[data-key="r-upload-yes"]').click()
        box.locator('[data-key="r-download-films"]').click()
        box.locator(".btn", has_text="Enregistrer").click()
        box.locator(".formerr", has_text="disque en panne").wait_for()
        box.locator(".btn", has_text="Annuler").click()
        page.locator(".menu.rightsbox").wait_for(state="detached")
        page.locator(f'[data-user="{self.bob["id"]}"] [data-rights]', has_text="Envoyer des fichiers : oui").wait_for()      # la liste dit ce qui est enregistré
        self.assertIn("Télécharger : tout", page.locator(f'[data-rights="{self.bob["id"]}"]').inner_text())                # les droits de bibliothèque, refusés, sont restés ce qu'ils étaient

    def test_a_refused_upload_right_does_not_make_the_library_rights_look_refused(self):
        self.reset_rights(self.bob)
        page = self.session("admin")
        page.route("**/api/user/*/upload", lambda route: route.fulfill(status=500, content_type="application/json", body='{"error": "base verrouillée"}'))
        box = self.rights_box(page, self.bob)
        box.locator('[data-key="r-upload-yes"]').click()
        box.locator('[data-key="r-download-series"]').click()
        box.locator(".btn", has_text="Enregistrer").click()
        error = box.locator(".formerr")
        error.filter(has_text="base verrouillée").wait_for()
        self.assertIn("droits de bibliothèque", error.inner_text())
        self.assertIn("enregistrés", error.inner_text())
        self.assertFalse(self.users()["bob"]["can_upload"])
        self.assertFalse(self.users()["bob"]["rights"]["series"]["download"])
        page.unroute("**/api/user/*/upload")
        box.locator('[data-key="r-upload-no"]').click()                                                  # on renonce à l'envoi : les droits de bibliothèque, eux, sont gardés
        box.locator(".btn", has_text="Enregistrer").click()
        page.locator(".menu.rightsbox").wait_for(state="detached")
        self.assertFalse(self.users()["bob"]["can_upload"])
        self.assertFalse(self.users()["bob"]["rights"]["series"]["download"])

    def test_the_upload_choice_fits_a_phone(self):
        self.reset_rights(self.bob)
        page = self.session("admin", device="phone", width=390)
        box = self.rights_box(page, self.bob)
        chips = box.locator(".rrow[data-upload-right] .chip")
        edge = box.evaluate("e => e.getBoundingClientRect().right")
        self.assertTrue(chips.evaluate_all("(els, edge) => els.every(e => e.getBoundingClientRect().right <= edge)", edge))        # rien ne dépasse de la fenêtre
        self.assertTrue(chips.evaluate_all("els => els.every(e => e.getBoundingClientRect().height >= 32)"))                       # une cible tactile assez grande

    def test_the_arrow_keys_reach_the_upload_choice_and_escape_closes_the_box(self):
        self.reset_rights(self.bob)
        page = self.session("admin")
        box = self.rights_box(page, self.bob)
        box.locator('[data-key="r-download-livres"]').focus()                                            # le dernier choix de la dernière bibliothèque
        page.keyboard.press("ArrowDown")
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('data-key')"), "r-upload-no")      # la colonne de droite descend sur « Non »
        page.keyboard.press("ArrowLeft")
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('data-key')"), "r-upload-yes")
        page.keyboard.press("Enter")
        self.assertEqual(box.locator('[data-key="r-upload-yes"]').get_attribute("aria-pressed"), "true")
        page.keyboard.press("Escape")
        page.locator(".menu.rightsbox").wait_for(state="detached")
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('data-key')"), f"rights-{self.bob['id']}")
        self.assertFalse(self.users()["bob"]["can_upload"])

    # --- Envoyer -------------------------------------------------------------
    def test_the_intro_uses_the_prose_width(self):
        page = self.upload_page(width=1920)
        self.assertAlmostEqual(width_rem(page.locator("#views > .view:visible .intro")), PROSE, delta=0.1)

    def test_a_file_goes_through_and_keeps_the_name_the_server_gave_it(self):
        page = self.upload_page()
        self.send(page, ("Film.mkv", b"a" * 5000))
        self.sends(page, "done").first.wait_for()
        self.assertIn("Envoyé", self.sends(page).first.inner_text())
        self.assertEqual(self.stored(), ["Film.mkv"])
        self.send(page, ("Film.mkv", b"b" * 3000))                                        # le serveur ne l'écrase pas : il le renomme
        self.wait_for(lambda: self.sends(page, "done").count() == 2)
        self.assertEqual(self.stored(), ["Film (2).mkv", "Film.mkv"])
        self.assertEqual(self.sends(page, "done").nth(1).locator("b").inner_text(), "Film (2).mkv")
        self.assertIn("Film.mkv", self.sends(page, "done").nth(1).locator(".what > span").inner_text())     # et le dit : « tu l'avais appelé… »
        page.locator("#views > .view:visible .mine-file", has_text="Film (2).mkv").wait_for()         # « Mes envois » suit
        self.assertEqual(page.locator("#views > .view:visible .mine-file").count(), 2)
        self.assertIn("Espace utilisé", page.locator("#views > .view:visible .usedline").inner_text())

    def test_files_go_one_at_a_time(self):
        page = self.upload_page()
        starts = []
        page.on("request", lambda r: starts.append(r.url) if r.method == "POST" and "/api/inbox" in r.url else None)
        self.send(page, ("Un.mkv", b"u" * 4000), ("Deux.mkv", b"d" * 4000), ("Trois.mkv", b"t" * 4000))
        self.wait_for(lambda: self.sends(page, "done").count() == 3)
        self.assertEqual(len(starts), 3)
        self.assertEqual(self.stored(), ["Deux.mkv", "Trois.mkv", "Un.mkv"])
        order = [self.sends(page).nth(i).locator("b").inner_text() for i in range(3)]
        self.assertEqual(order, ["Un.mkv", "Deux.mkv", "Trois.mkv"])

    def test_a_file_dropped_on_the_page_is_sent(self):
        page = self.upload_page()
        script = """(kind) => {
            var el = document.querySelector('#views > .view.upload:not([style*="none"])');
            var dt = new DataTransfer();
            dt.items.add(new File(['bonjour glisser'], 'Glissé.mkv', { type: 'video/x-matroska' }));
            el.dispatchEvent(new DragEvent(kind, { dataTransfer: dt, bubbles: true, cancelable: true }));
            return el.querySelector('.drop').classList.contains('over');
        }"""
        self.assertTrue(page.evaluate(script, "dragenter"))
        self.assertFalse(page.evaluate(script, "drop"))
        self.sends(page, "done").first.wait_for()
        self.assertEqual(self.stored(), ["Glissé.mkv"])

    def test_the_progress_is_shown_while_the_file_goes(self):
        page = self.upload_page()
        self.throttle(page, 150_000)
        self.send(page, ("Lent.mkv", b"x" * 450_000))
        self.sending(page)
        page.wait_for_function("(() => { var s = document.querySelector('#views > .view:not([style*=\"none\"]) .send[data-state=\"send\"] .what > span'); return !!s && /reste/.test(s.textContent) })()", timeout=15000)
        text = self.sends(page, "send").first.locator(".what > span").inner_text()
        self.assertRegex(text, r"^\d+ % · .+ sur .+ · .+/s · reste ")                     # pourcentage, octets envoyés, débit moyen, durée restante
        self.assertLess(int(self.sends(page, "send").first.locator(".meter").get_attribute("aria-valuenow")), 100)
        self.sends(page, "done").first.wait_for(timeout=30000)
        self.assertEqual(self.stored(), ["Lent.mkv"])

    def test_an_extension_the_server_refuses_shows_its_message(self):
        page = self.upload_page()
        self.send(page, ("virus.exe", b"MZ" * 100), ("Suite.mkv", b"s" * 3000))
        self.sends(page, "error").first.wait_for()
        self.assertIn("type de fichier refusé", self.sends(page, "error").first.inner_text())
        self.wait_for(lambda: self.sends(page, "done").count() == 1)                       # un refus n'arrête pas la file
        self.assertEqual(self.stored(), ["Suite.mkv"])

    def test_a_server_without_room_refuses_with_507_and_the_message_shows(self):
        page = self.upload_page()
        self.hub.inbox.keep_free = 1 << 60                                                 # HUB_INBOX_KEEP_FREE très haut : l'espace libre « tomberait en dessous »
        self.send(page, ("Plein.mkv", b"p" * 3000))
        self.sends(page, "error").first.wait_for()
        self.assertIn("plus assez de place sur le serveur", self.sends(page, "error").first.inner_text())
        self.assertEqual(self.sends(page, "error").first.locator("button").inner_text(), "Retirer de la liste")
        self.assertEqual(self.stored(), [])
        self.hub.inbox.keep_free = 0
        self.send(page, ("Suite.mkv", b"s" * 3000))                                        # un refus n'arrête pas la file : l'envoi suivant passe dès qu'il y a de la place
        self.sends(page, "done").first.wait_for()
        self.assertEqual(self.stored(), ["Suite.mkv"])

    def test_a_busy_server_gets_the_file_back_in_the_queue(self):
        page = self.upload_page()
        page.evaluate("Hub.upload.retry = 200")
        calls = []

        def busy(route):
            calls.append(1)
            if len(calls) == 1:
                route.fulfill(status=429, content_type="application/json", body=json.dumps({"error": "trop d'envois en cours : réessaie dans un moment"}))
            else:
                route.continue_()
        page.route("**/api/inbox?name=*", busy)
        self.send(page, ("Occupé.mkv", b"o" * 3000))
        page.locator("#views > .view:visible .send[data-state=wait]", has_text="occupé").wait_for()
        self.sends(page, "done").first.wait_for()
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.stored(), ["Occupé.mkv"])

    def test_an_expired_session_stops_the_queue(self):
        page = self.upload_page()
        page.route("**/api/inbox?name=*", lambda route: route.fulfill(status=401, content_type="application/json", body=json.dumps({"error": "connexion requise"})))
        self.send(page, ("Un.mkv", b"1" * 3000), ("Deux.mkv", b"2" * 3000))
        self.wait_for(lambda: self.sends(page, "error").count() == 2)
        self.assertIn("la session a expiré", self.sends(page, "error").nth(1).inner_text())
        self.assertTrue(page.locator("#views > .view:visible [role=alert] a[href='/login']").is_visible())
        self.assertEqual(page.evaluate("Hub.current().hash"), "#/upload")                    # la page reste : on voit ce qui n'est pas parti
        self.assertEqual(self.stored(), [])

    def test_a_cancelled_upload_leaves_nothing_on_the_server(self):
        page = self.upload_page()
        self.throttle(page, 150_000)
        self.send(page, ("Annulé.mkv", b"x" * 600_000), ("Suivant.mkv", b"y" * 2000))
        self.sending(page)
        self.sends(page, "send").first.locator("button", has_text="Annuler").click()
        self.sends(page, "cancel").first.wait_for()
        self.assertEqual(self.sends(page, "cancel").first.locator(".what > span").inner_text(), "Annulé")
        self.assertEqual(self.sends(page).first.locator("button").inner_text(), "Retirer de la liste")
        self.throttle(page, -1)
        self.sends(page, "done").first.wait_for(timeout=20000)                               # le suivant part
        self.wait_for(lambda: self.stored() == ["Suivant.mkv"])                              # le serveur a effacé le .part
        self.sends(page, "cancel").first.locator("button").click()                           # « Retirer de la liste »
        self.assertEqual(self.sends(page, "cancel").count(), 0)
        self.assertEqual(self.sends(page).count(), 1)

    # --- Mes envois ------------------------------------------------------------
    def test_my_uploads_list_and_delete_with_confirmation(self):
        self.put("alice", "Premier.mkv", b"1" * 2048, mtime=1_700_000_000)
        self.put("alice", "Second.mkv", b"2" * 4096, mtime=1_700_100_000)
        self.put("admin", "Pas à elle.mkv", b"3")
        page = self.upload_page()
        rows = page.locator("#views > .view:visible .mine-file")
        self.assertEqual(rows.count(), 2)
        self.assertEqual(rows.nth(0).locator("b").inner_text(), "Second.mkv")                  # le plus récent d'abord
        self.assertIn("4 Ko", rows.nth(0).locator(".what > span").inner_text())
        self.assertRegex(rows.nth(0).locator(".what > span").inner_text(), r"\d{2}/\d{2}/\d{4}")
        rows.nth(0).locator("button", has_text="Supprimer").click()
        dialog = page.locator(".menu[role=dialog]")
        dialog.wait_for()
        self.assertIn("Second.mkv", dialog.inner_text())
        dialog.get_by_role("button", name="Annuler", exact=True).click()                                   # Annuler ne supprime rien
        self.assertEqual(self.stored(), ["Premier.mkv", "Second.mkv"])
        rows.nth(0).locator("button", has_text="Supprimer").click()
        page.locator(".menu .btn.danger").click()
        self.wait_for(lambda: self.stored() == ["Premier.mkv"])
        self.wait_for(lambda: rows.count() == 1)
        self.assertEqual(self.stored("admin"), ["Pas à elle.mkv"])
        rows.first.locator("button", has_text="Supprimer").click()
        page.locator(".menu .btn.danger").click()
        page.locator("#views > .view:visible .mine .empty").wait_for()
        self.assertIn("rien envoyé", page.locator("#views > .view:visible .mine .empty").inner_text())

    # --- Quitter la page ---------------------------------------------------------
    def test_leaving_during_an_upload_asks_first(self):
        page = self.upload_page()
        posts = []
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" and "/api/inbox" in r.url else None)
        self.throttle(page, 150_000)
        self.send(page, ("Long.mkv", b"x" * 600_000), ("Après.mkv", b"y" * 1000))
        self.sending(page)
        self.wait_for(lambda: self.stored() == ["Long.mkv.part"])                              # le serveur a ouvert l'envoi : sans cela, « boîte vide » plus bas serait vrai avant qu'il ne commence, pas après son nettoyage
        page.locator("#nav .brand").click()                                                    # une autre page du routeur
        dialog = page.locator(".menu[role=dialog]")
        dialog.wait_for()
        self.assertEqual(dialog.locator("h3").inner_text(), "Quitter la page ?")
        self.assertEqual(page.evaluate("Hub.current().hash"), "#/upload")                     # l'adresse n'a pas bougé
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        dialog.wait_for(state="detached")
        self.assertEqual(self.sends(page, "send").count(), 1)                                  # l'envoi continue
        page.locator("#nav .brand").click()
        page.locator(".menu .btn.danger", has_text="Quitter et annuler").click()
        self.shown(page, "#/")
        self.throttle(page, -1)
        self.wait_for(lambda: self.stored() == [])                                             # rien n'est resté sur le serveur, et « Après.mkv » n'est pas parti
        page.wait_for_timeout(300)
        self.assertEqual(self.stored(), [])
        self.assertEqual(len(posts), 1)                                                        # l'annulation n'a pas lancé « Après.mkv » au passage

    def test_the_browser_is_asked_before_the_tab_closes_during_an_upload(self):
        page = self.upload_page()
        self.throttle(page, 150_000)
        page.mouse.click(300, 400)                                                             # le navigateur ne pose la question qu'à une page où l'on a agi
        self.send(page, ("Long.mkv", b"x" * 600_000))
        self.sending(page)
        kinds = []
        page.on("dialog", lambda d: (kinds.append(d.type), d.dismiss()))
        page.close(run_before_unload=True)
        page.context.new_page().wait_for_timeout(500)                                           # (les rappels de Playwright ne passent que pendant un de ses appels)
        self.assertEqual(kinds, ["beforeunload"])
        self.assertFalse(page.is_closed())                                                     # « Rester sur la page » : elle reste, et l'envoi continue
        self.assertEqual(self.sends(page, "send").count(), 1)

    def test_leaving_without_an_upload_asks_nothing(self):
        page = self.upload_page()
        page.locator("#nav .brand").click()
        self.shown(page, "#/")
        self.assertEqual(page.locator(".menu[role=dialog]").count(), 0)

    # --- L'administrateur ------------------------------------------------------------
    def test_the_administrator_reads_downloads_and_deletes_the_inbox(self):
        self.put("alice", "Ancien.mkv", b"ancien contenu", mtime=1_700_000_000)
        self.put("alice", "Récent.mkv", b"recent", mtime=1_700_200_000)
        self.put("admin", "Du patron.zip", b"zip", mtime=1_700_100_000)
        page = self.session("admin")
        page.goto(self.base + "/#/admin?tab=inbox")
        rows = page.locator("#views > .view:visible .inbox-file")
        rows.first.wait_for()
        self.assertEqual(page.locator("#views > .view:visible .tabs .tab[aria-selected=true]").inner_text(), "Boîte de réception")
        self.assertEqual([rows.nth(i).locator("b").inner_text() for i in range(3)], ["Récent.mkv", "Du patron.zip", "Ancien.mkv"])        # du plus récent au plus ancien
        self.assertIn("alice", rows.nth(0).locator(".what > span").inner_text())
        self.assertIn("admin", rows.nth(1).locator(".what > span").inner_text())
        for i in range(3):
            self.assertEqual(rows.nth(i).locator(".btn").all_inner_texts(), ["Télécharger", "Supprimer"])       # aucun bouton qui range dans une bibliothèque
        with page.expect_download() as info:
            rows.nth(2).locator("a", has_text="Télécharger").click()
        download = info.value
        self.assertEqual(download.suggested_filename, "Ancien.mkv")
        self.assertEqual(Path(download.path()).read_bytes(), b"ancien contenu")
        rows.nth(0).locator("button", has_text="Supprimer").click()
        dialog = page.locator(".menu[role=dialog]")
        self.assertIn("alice", dialog.inner_text())
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        self.assertEqual(self.stored(), ["Ancien.mkv", "Récent.mkv"])
        rows.nth(0).locator("button", has_text="Supprimer").click()
        page.locator(".menu .btn.danger").click()
        self.wait_for(lambda: self.stored() == ["Ancien.mkv"])
        self.wait_for(lambda: rows.count() == 2)
        for expected in ([], ):
            rows.nth(1).locator("button", has_text="Supprimer").click()
            page.locator(".menu .btn.danger").click()
            self.wait_for(lambda: self.stored() == expected)
        self.wait_for(lambda: rows.count() == 1)
        rows.nth(0).locator("button", has_text="Supprimer").click()
        page.locator(".menu .btn.danger").click()
        page.locator("#views > .view:visible .inbox .empty").wait_for()
        self.assertEqual(page.locator("#views > .view:visible .inbox .empty").inner_text(), "La boîte de réception est vide.")
        self.assertEqual(self.stored("admin"), [])

    def test_only_the_administrator_has_the_inbox_tab(self):
        page = self.session("alice")
        page.goto(self.base + "/#/admin?tab=inbox")
        page.wait_for_function("location.hash === '#/settings'")                                  # renvoyée à ses paramètres
        page.wait_for_selector("#views > .view:visible .tabs .tab")
        self.assertEqual(page.locator("#views > .view:visible .tabs .tab").all_inner_texts(), ["Préférences", "Mon compte", "À propos"])
        self.assertEqual(page.context.request.get(self.base + "/api/inbox").status, 403)

    # --- Le dossier d'un compte porte son nom --------------------------------------------
    def test_an_upload_lands_in_a_folder_named_after_the_account(self):
        marmotte = self.member("Marmotte")
        page = self.upload_page("Marmotte")
        self.send(page, ("Film.mkv", b"f" * 2000), ("Été.mkv", b"e" * 2000))
        self.wait_for(lambda: self.sends(page, "done").count() == 2)
        self.assertEqual(sorted(p.name for p in self.box.iterdir()), ["Marmotte"])               # ni l'identifiant du compte, ni « default »
        self.assertNotIn(marmotte["id"], [p.name for p in self.box.iterdir()])
        self.assertEqual(self.stored("Marmotte"), ["Film.mkv", "Été.mkv"])
        page.locator("#views > .view:visible .mine-file").first.wait_for()
        self.assertEqual(sorted(page.locator("#views > .view:visible .mine-file b").all_inner_texts()), ["Film.mkv", "Été.mkv"])
        row = page.locator("#views > .view:visible .mine-file", has_text="Film.mkv")                # elle supprime le sien, par l'adresse de son dossier
        row.locator("button", has_text="Supprimer").click()
        page.locator(".menu .btn.danger").click()
        self.wait_for(lambda: self.stored("Marmotte") == ["Été.mkv"])

    def test_the_administrator_sees_the_name_of_the_account_and_downloads_and_deletes_whatever_its_accents(self):
        for name in ("Marmotte", "Léa", "Élodie"):
            with self.subTest(account=name):
                self.member(name)
                self.put(name, "Été à Paris (2).mkv", name.encode() * 50)
                self.assertEqual(self.stored(name), ["Été à Paris (2).mkv"])
                page, rows = self.admin_inbox()
                self.assertEqual(rows.count(), 1)
                self.assertEqual(rows.get_attribute("data-account"), name)                         # le dossier, tel que l'administrateur le lit sur le partage
                what = rows.locator(".what > span").inner_text()
                self.assertTrue(what.startswith(name + " · "), what)                               # le nom du compte, sans mention « supprimé »
                self.assertNotIn("supprimé", what)
                with page.expect_download() as info:
                    rows.locator("a", has_text="Télécharger").click()
                self.assertEqual(info.value.suggested_filename, "Été à Paris (2).mkv")
                self.assertEqual(Path(info.value.path()).read_bytes(), name.encode() * 50)
                rows.locator("button", has_text="Supprimer").click()
                self.assertIn(name, page.locator(".menu[role=dialog]").inner_text())
                page.locator(".menu .btn.danger").click()
                page.locator("#views > .view:visible .inbox .empty").wait_for()
                self.assertEqual(self.stored(name), [])

    def test_the_files_of_a_deleted_account_stay_for_the_administrator_marked_as_such(self):
        from hub import accounts
        lea = self.member("Léa")
        self.member("Marmotte")
        self.put("Léa", "Souvenir.mkv", b"souvenir", mtime=1_700_000_000)
        self.put("Marmotte", "Récent.mkv", b"recent", mtime=1_700_100_000)
        accounts.delete(self.hub.db, lea["id"])
        page, rows = self.admin_inbox()
        self.assertEqual(rows.count(), 2)
        alive, gone = rows.nth(0), rows.nth(1)
        self.assertEqual(alive.locator("b").inner_text(), "Récent.mkv")
        self.assertTrue(alive.locator(".what > span").inner_text().startswith("Marmotte · "))
        self.assertEqual(gone.locator("b").inner_text(), "Souvenir.mkv")
        self.assertTrue(gone.locator(".what > span").inner_text().startswith("Léa (compte supprimé) · "), gone.locator(".what > span").inner_text())
        self.assertEqual(self.stored("Léa"), ["Souvenir.mkv"])                                     # le compte parti, ses fichiers restent sur le disque
        with page.expect_download() as info:
            gone.locator("a", has_text="Télécharger").click()
        self.assertEqual(Path(info.value.path()).read_bytes(), b"souvenir")
        gone.locator("button", has_text="Supprimer").click()
        page.locator(".menu .btn.danger").click()
        self.wait_for(lambda: self.stored("Léa") == [])
        self.wait_for(lambda: rows.count() == 1)
        self.assertEqual(self.stored("Marmotte"), ["Récent.mkv"])

    def test_the_deleted_account_mention_is_in_english(self):
        from hub import accounts
        lea = self.member("Léa")
        self.put("Léa", "Souvenir.mkv")
        accounts.delete(self.hub.db, lea["id"])
        page, rows = self.admin_inbox(lang="en")
        self.assertTrue(rows.locator(".what > span").inner_text().startswith("Léa (deleted account) · "), rows.locator(".what > span").inner_text())
        self.assertEqual(page.evaluate("Hub.missing"), [])

    def test_an_account_that_comes_back_under_the_name_of_a_deleted_one_has_its_own_folder(self):
        from hub import accounts
        lea = self.member("Léa")
        self.put("Léa", "Ancien.mkv")
        accounts.delete(self.hub.db, lea["id"])
        self.member("Léa")
        self.put("Léa", "Neuf.mkv")
        self.assertEqual((self.stored("Léa"), self.stored("Léa (2)")), (["Ancien.mkv"], ["Neuf.mkv"]))
        page = self.upload_page("Léa")
        self.assertEqual(page.locator("#views > .view:visible .mine-file b").all_inner_texts(), ["Neuf.mkv"])      # elle ne voit pas les fichiers de l'ancienne
        _, rows = self.admin_inbox()
        self.assertEqual(sorted(rows.nth(i).locator(".what > span").inner_text().split(" · ")[0] for i in range(rows.count())), ["Léa", "Léa (compte supprimé)"])

    def test_an_account_that_may_upload_sees_and_touches_only_its_own_files(self):
        self.member("Marmotte")
        self.put("Marmotte", "A moi.mkv", b"moi")
        self.put("alice", "A elle.mkv", b"elle")
        self.put("admin", "Du patron.zip", b"zip")
        page = self.upload_page("Marmotte")
        self.assertEqual(page.locator("#views > .view:visible .mine-file b").all_inner_texts(), ["A moi.mkv"])
        self.assertEqual(page.context.request.get(self.base + "/api/inbox").status, 403)                       # la liste de tous : pour l'administrateur
        self.assertEqual(page.context.request.get(self.base + "/api/inbox/alice/A%20elle.mkv").status, 403)    # le téléchargement aussi
        self.assertEqual(page.context.request.get(self.base + "/api/inbox/Marmotte/A%20moi.mkv").status, 403)  # même celui de son propre dossier
        self.assertEqual(page.context.request.delete(self.base + "/api/inbox/alice/A%20elle.mkv").status, 403)
        self.assertEqual(self.stored("alice"), ["A elle.mkv"])
        self.assertEqual(page.context.request.delete(self.base + "/api/inbox/Marmotte/A%20moi.mkv").status, 200)
        self.assertEqual(self.stored("Marmotte"), [])

    # --- Télévision, anglais -------------------------------------------------------------
    def test_a_television_has_neither_the_entry_nor_the_page(self):
        page = self.session("alice", device="tv", width=1920)
        self.assertEqual(page.evaluate("Hub.device"), "tv")
        self.assertEqual(page.locator('#nav [data-nav="#/upload"]').count(), 0)
        page.goto(self.base + "/#/upload")
        page.locator("#toast", has_text="télévision").wait_for()
        self.shown(page, "#/")
        self.assertEqual(page.locator("#views > .view:visible .upload").count(), 0)
        self.assertEqual(page.locator("#views > .view:visible input[type=file]").count(), 0)

    def test_changing_the_device_in_the_settings_moves_the_entry(self):
        page = self.session("alice")
        page.goto(self.base + "/#/settings?tab=preferences")
        page.locator('[data-key="device"]').wait_for()
        self.assertEqual(page.locator('#nav [data-nav="#/upload"]').count(), 1)
        page.locator('[data-key="device"]').click()
        page.locator(".menu .opt", has_text="Télévision").click()
        page.wait_for_function("document.querySelectorAll('#nav [data-nav=\"#/upload\"]').length === 0")

    def test_the_upload_page_is_in_english(self):
        page = self.upload_page(lang="en")
        self.assertEqual(page.locator('#nav [data-nav="#/upload"]').get_attribute("aria-label"), "Upload")
        self.assertEqual(page.locator("#views > .view:visible h1").inner_text(), "Upload")
        self.assertEqual(page.locator("#views > .view:visible .drop .btn").all_inner_texts(), ["Choose files", "Send a folder"])
        self.assertIn("Space used", page.locator("#views > .view:visible .usedline").inner_text())
        self.assertEqual(page.locator("#views > .view:visible .mine .empty").inner_text(), "You haven’t uploaded anything yet.")
        self.send(page, ("virus.exe", b"MZ" * 100), ("Film.mkv", b"f" * 3000))
        self.sends(page, "error").first.wait_for()
        self.assertEqual(self.sends(page, "error").first.locator(".what > span").inner_text(), "file type refused: « .exe »")      # le message du serveur, traduit
        self.wait_for(lambda: self.sends(page, "done").count() == 1)
        self.assertIn("Uploaded", self.sends(page, "done").first.inner_text())
        self.assertEqual(self.sends(page, "error").first.locator("button").inner_text(), "Remove from the list")
        page.locator("#views > .view:visible .mine-file").wait_for()
        self.assertIn("2.9 KB", page.locator("#views > .view:visible .mine-file .what > span").inner_text())                         # les tailles suivent la langue
        self.hub.inbox.keep_free = 1 << 60
        self.send(page, ("Plein.mkv", b"p" * 3000))
        page.locator("#views > .view:visible .send[data-state=error]", has_text="not enough room on the server").wait_for()
        self.assertEqual(page.evaluate("Hub.missing"), [])

    def test_the_inbox_tab_and_the_upload_choice_are_in_english(self):
        self.put("alice", "Film.mkv", b"f" * 2000)
        page = self.session("admin", lang="en")
        page.goto(self.base + "/#/admin?tab=inbox")
        page.locator("#views > .view:visible .inbox-file").wait_for()
        self.assertEqual(page.locator("#views > .view:visible .tabs .tab").all_inner_texts(), ["Media library", "Requests", "Suggestions", "Inbox", "Accounts", "State", "Server"])
        self.assertEqual(page.locator("#views > .view:visible .inbox-file .btn").all_inner_texts(), ["Download", "Delete"])
        self.assertEqual(page.locator("#views > .view:visible .inbox .total").inner_text(), "1 file · 2 KB")
        page.goto(self.base + "/#/admin?tab=comptes")
        page.locator(f'[data-key="rights-{self.bob["id"]}"]').click()
        page.locator(".menu.rightsbox .rrow[data-upload-right]").wait_for()
        self.assertEqual(page.locator(".menu.rightsbox .rrow[data-upload-right] b").inner_text(), "Upload files")
        self.assertEqual([t.strip("✓ \n") for t in page.locator(".menu.rightsbox .rrow[data-upload-right] .chip").all_inner_texts()], ["Yes", "No"])
        self.assertIn("Upload files: no", page.locator(f'[data-user="{self.bob["id"]}"] [data-rights]').inner_text())
        page.locator(".menu.rightsbox .btn", has_text="Cancel").click()
        self.assertIn("always", page.locator(f'[data-upload="{self.admin_id}"]').inner_text())
        self.assertEqual(page.evaluate("Hub.missing"), [])

    # --- Retours de la relecture : historique, noms de fichiers, cas limites ------------------
    def start_upload_from_home(self):
        page = self.session("alice")
        page.locator('#nav [data-nav="#/upload"]').click()
        self.shown(page, "#/upload")
        page.wait_for_selector("#views > .view:visible .used .usedline")
        self.throttle(page, 150_000)
        self.send(page, ("Long.mkv", b"x" * 600_000))
        self.sending(page)
        return page

    def test_the_back_button_asks_and_staying_keeps_the_page_and_its_address(self):
        page = self.start_upload_from_home()
        page.go_back()                                                                         # Retour du navigateur (ou de la télécommande)
        dialog = page.locator(".menu[role=dialog]")
        dialog.wait_for()
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        dialog.wait_for(state="detached")
        page.wait_for_function("location.hash === '#/upload'")                                 # on reste sur la page, adresse comprise
        self.assertEqual(self.sends(page, "send").count(), 1)                                  # et l'envoi continue
        self.throttle(page, -1)
        self.sends(page, "done").first.wait_for(timeout=20000)

    def test_the_back_button_then_leaving_cancels_the_upload(self):
        page = self.start_upload_from_home()
        page.go_back()
        page.locator(".menu .btn.danger", has_text="Quitter et annuler").click()
        self.shown(page, "#/")
        self.assertIn(page.evaluate("location.hash"), ("", "#/"))                              # l'accueil d'où l'on venait
        self.assertEqual(page.locator(".menu[role=dialog]").count(), 0)
        self.throttle(page, -1)
        page.wait_for_timeout(300)
        self.assertEqual(self.stored(), [])

    def test_after_leaving_by_a_link_one_back_returns_to_the_page(self):
        page = self.upload_page()
        self.throttle(page, 150_000)
        self.send(page, ("Long.mkv", b"x" * 600_000))
        self.sending(page)
        page.locator('#nav [data-nav="#/search"]').click()
        page.locator(".menu .btn.danger", has_text="Quitter et annuler").click()
        self.shown(page, "#/search")
        page.go_back()                                                                         # un seul Retour, pas deux : l'historique n'a pas de doublon
        self.shown(page, "#/upload")
        self.throttle(page, -1)

    def test_a_name_with_html_and_url_characters_is_text_and_survives_the_links(self):
        page = self.upload_page()
        nasty = "<img src=x onerror=window.pwned=1> a#b%41&c é'x.mkv"
        self.send(page, (nasty, b"n" * 2000))
        self.sends(page, "done").first.wait_for()
        kept = self.stored()[0]
        self.assertIn("#", kept)
        self.assertIn("%41", kept)
        self.assertEqual(self.sends(page, "done").first.locator("b").inner_text(), kept)
        self.assertEqual(self.sends(page).locator("img").count(), 0)                           # du texte, jamais du HTML
        self.assertIsNone(page.evaluate("window.pwned"))
        admin = self.session("admin")
        admin.goto(self.base + "/#/admin?tab=inbox")
        row = admin.locator("#views > .view:visible .inbox-file")
        row.first.wait_for()
        self.assertEqual(row.locator("b").inner_text(), kept)
        with admin.expect_download() as info:
            row.locator("a", has_text="Télécharger").click()
        self.assertEqual(Path(info.value.path()).read_bytes(), b"n" * 2000)                    # le nom est bien encodé dans l'adresse
        row.locator("button", has_text="Supprimer").click()
        admin.locator(".menu .btn.danger").click()
        self.wait_for(lambda: self.stored() == [])                                             # et dans celle de la suppression

    def test_a_file_waiting_for_a_new_try_can_be_cancelled(self):
        page = self.upload_page()
        page.evaluate("Hub.upload.retry = 60000")
        calls = []

        def busy(route):
            calls.append(1)
            route.fulfill(status=429, content_type="application/json", body=json.dumps({"error": "trop d'envois en cours : réessaie dans un moment"}))
        page.route("**/api/inbox?name=*", busy)
        self.send(page, ("Occupé.mkv", b"o" * 3000))
        page.locator("#views > .view:visible .send[data-state=wait]", has_text="occupé").wait_for()
        self.sends(page, "wait").first.locator("button", has_text="Annuler").click()
        self.sends(page, "cancel").first.wait_for()
        page.wait_for_timeout(300)
        self.assertEqual(len(calls), 1)                                                        # plus d'essai
        self.assertEqual(page.evaluate("document.querySelectorAll('#views > .view .send[data-state=wait]').length"), 0)

    def test_after_the_session_expires_a_new_file_is_not_left_waiting(self):
        page = self.upload_page()
        page.route("**/api/inbox?name=*", lambda route: route.fulfill(status=401, content_type="application/json", body=json.dumps({"error": "connexion requise"})))
        self.send(page, ("Un.mkv", b"1" * 3000))
        self.sends(page, "error").first.wait_for()
        self.send(page, ("Deux.mkv", b"2" * 3000))
        self.wait_for(lambda: self.sends(page, "error").count() == 2)
        self.assertIn("la session a expiré", self.sends(page, "error").nth(1).inner_text())
        self.assertEqual(self.sends(page, "wait").count(), 0)
        page.locator("#nav .brand").click()                                                    # rien n'est en cours : on part sans question
        self.shown(page, "#/")
        self.assertEqual(page.locator(".menu[role=dialog]").count(), 0)

    def test_a_connection_cut_without_an_answer_says_so(self):
        page = self.upload_page()
        page.route("**/api/inbox?name=*", lambda route: route.abort("connectionreset"))
        self.send(page, ("Coupé.mkv", b"c" * 3000))
        self.sends(page, "error").first.wait_for()
        self.assertIn("connexion a été coupée", self.sends(page, "error").first.inner_text())
        self.assertIn("occupé", self.sends(page, "error").first.inner_text())

    def test_the_focus_goes_back_to_the_page_when_a_line_is_removed(self):
        page = self.upload_page()
        self.send(page, ("virus.exe", b"MZ" * 100))
        self.sends(page, "error").first.wait_for()
        page.locator("#views > .view:visible .send button").focus()
        page.keyboard.press("Enter")                                                           # « Retirer de la liste » à la télécommande
        self.assertEqual(self.sends(page).count(), 0)
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('data-key')"), "choose")

    def test_a_phone_gets_no_drag_and_drop_wording(self):
        page = self.upload_page(device="phone", width=390)
        self.assertEqual(page.locator("#views > .view:visible .dropline").inner_text(), "Choisis les fichiers à envoyer depuis cet appareil.")

    # --- Envoyer un dossier --------------------------------------------------------------
    def make_folder(self, name, files):
        """Un vrai dossier sur le disque de la machine d'essai, tel que la personne le choisirait : `files` associe un chemin relatif à son contenu."""
        root = Path(tempfile.mkdtemp(dir=self.tmp)) / name
        for relative, data in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return root

    def pick_folder(self, page, root):
        page.set_input_files("#views > .view:visible input[webkitdirectory]", str(root))

    def dialog(self, page):
        dialog = page.locator(".menu[role=dialog]")
        dialog.wait_for()
        return dialog

    def confirm(self, page, label="Envoyer"):
        """Répond « oui » à la fenêtre ouverte et attend qu'elle se ferme."""
        dialog = self.dialog(page)
        dialog.get_by_role("button", name=label, exact=True).click()
        dialog.wait_for(state="detached")

    def tree(self, account="alice"):
        """Tous les fichiers du dossier du compte dans la boîte, sous-dossiers compris, en chemins relatifs."""
        base = self.box / account
        return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()) if base.is_dir() else []

    def folders(self, page, state=""):
        return page.locator("#views > .view:visible .send.folder" + (f'[data-state="{state}"]' if state else ""))

    def posts(self, page):
        """Les adresses des envois (POST /api/inbox) que la page fait à partir de maintenant."""
        found = []
        page.on("request", lambda r: found.append(urllib.parse.unquote(r.url)) if r.method == "POST" and "/api/inbox" in r.url else None)
        return found

    def line(self, folder):
        """Le texte d'état de la ligne d'un dossier."""
        return folder.locator(":scope > .what > span").inner_text()

    def test_a_folder_with_a_subfolder_is_sent_one_file_at_a_time(self):
        page = self.upload_page()
        posts = self.posts(page)
        root = self.make_folder("Film", {"a.mkv": b"a" * 3000, "Bonus/b.mkv": b"b" * 2000, "Bonus/Coupes/c.srt": b"c" * 1000})
        self.pick_folder(page, root)
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator("h3").inner_text(), "Envoyer ce dossier ?")
        self.assertEqual(dialog.locator(".lead").inner_text(), "Envoyer le dossier « Film » : 3 fichiers (5,9 Ko).")
        self.assertEqual(dialog.locator(".skipped").count(), 0)                           # rien d'écarté : pas de liste à déplier
        page.wait_for_timeout(300)
        self.assertEqual(posts, [])                                                       # rien ne part avant la confirmation
        self.confirm(page)
        folder = self.folders(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(folder.count(), 1)                                               # une ligne par dossier, pas une par fichier
        self.assertEqual(self.sends(page).count(), 1)
        self.assertEqual(folder.locator(":scope > .what > b").inner_text(), "Film")
        self.assertEqual(self.line(folder), "3 / 3 fichiers · 5,9 Ko · Envoyé")
        self.assertEqual(self.tree(), sorted(["Film/a.mkv", "Film/Bonus/b.mkv", "Film/Bonus/Coupes/c.srt"]))
        self.assertEqual(self.stored(), ["Film"])
        self.assertEqual(sorted(u.split("name=")[1] for u in posts), sorted(["a.mkv&dir=Film", "b.mkv&dir=Film/Bonus", "c.srt&dir=Film/Bonus/Coupes"]))
        details = folder.locator(":scope > .sendfiles")
        self.assertTrue(details.is_hidden())                                              # replié : les fichiers se voient à la demande
        folder.locator(":scope > button[data-key^=files-]").click()
        self.assertTrue(details.is_visible())
        children = details.locator(".sendfile")
        self.assertEqual([children.nth(i).locator("b").inner_text() for i in range(3)], ["a.mkv", "Bonus/b.mkv", "Bonus/Coupes/c.srt"])
        self.assertEqual(details.locator(".sendfile[data-state=done]").count(), 3)
        rows = page.locator("#views > .view:visible .mine-file")
        self.wait_for(lambda: rows.count() == 3)                                           # « Mes envois » suit, avec le sous-dossier de chacun
        listed = sorted(rows.nth(i).locator("b").inner_text() + " @ " + rows.nth(i).get_attribute("data-dir") for i in range(3))
        self.assertEqual(listed, ["a.mkv @ Film", "b.mkv @ Film/Bonus", "c.srt @ Film/Bonus/Coupes"])
        self.assertIn("Film/Bonus/Coupes", rows.filter(has_text="c.srt").locator(".what > span").inner_text())

    def test_files_a_folder_cannot_send_are_left_out_and_counted(self):
        page = self.upload_page()
        posts = self.posts(page)
        root = self.make_folder("Saison", {
            "01.mkv": b"1" * 2000, "02.mkv": b"2" * 2000, "Un/Deux/Trois/ok.mkv": b"o",                          # 4 niveaux avec « Saison » : accepté
            "notes.txt": b"n", "virus.exe": b"MZ",                                                                 # des types que le serveur refuse
            ".cache/x.mkv": b"x", "Thumbs.db": b"t", "desktop.ini": b"d", ".DS_Store": b"d", ".cache.mkv": b"h",   # cachés
            "Un/Deux/Trois/Quatre/Cinq/profond.mkv": b"p",                                                         # trop profond
            "vide.mkv": b""})
        self.pick_folder(page, root)
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator(".lead").inner_text(),
                         "Envoyer le dossier « Saison » : 3 fichiers (3,9 Ko), 9 ignorés (types non acceptés, fichiers cachés, dossiers trop profonds, fichiers vides).")
        toggle = dialog.locator("button[data-key=skipped]")
        self.assertEqual(toggle.inner_text(), "Voir les fichiers ignorés")
        skipped = dialog.locator(".skipped")
        self.assertTrue(skipped.is_hidden())
        toggle.click()
        self.assertTrue(skipped.is_visible())
        self.assertEqual(toggle.inner_text(), "Masquer les fichiers ignorés")
        lines = skipped.locator("li").all_inner_texts()
        self.assertEqual(len(lines), 9)
        self.assertIn("Saison/notes.txt — type non accepté", lines)
        self.assertIn("Saison/virus.exe — type non accepté", lines)
        self.assertIn("Saison/.cache/x.mkv — fichier caché", lines)
        self.assertIn("Saison/Thumbs.db — fichier caché", lines)
        self.assertIn("Saison/Un/Deux/Trois/Quatre/Cinq/profond.mkv — trop profond (4 niveaux au plus)", lines)
        self.assertIn("Saison/vide.mkv — fichier vide", lines)
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(self.line(self.folders(page)), "3 / 3 fichiers · 3,9 Ko · Envoyé")
        self.assertEqual(self.tree(), ["Saison/01.mkv", "Saison/02.mkv", "Saison/Un/Deux/Trois/ok.mkv"])
        self.assertEqual(len(posts), 3)                                                                            # les écartés ne sont même pas tentés

    def test_a_long_list_of_left_out_files_is_cut_short(self):
        page = self.upload_page()
        self.pick_folder(page, self.make_folder("Vrac", {"a.mkv": b"a", **{f"x{n:03d}.txt": b"x" for n in range(130)}}))
        dialog = self.dialog(page)
        dialog.locator("button", has_text="Voir les fichiers ignorés").click()
        lines = dialog.locator(".skipped li").all_inner_texts()
        self.assertEqual(len(lines), 101)
        self.assertEqual(lines[-1], "… et 30 autres")

    def test_cancelling_the_confirmation_sends_nothing(self):
        page = self.upload_page()
        posts = self.posts(page)
        self.pick_folder(page, self.make_folder("Film", {"a.mkv": b"a" * 3000}))
        dialog = self.dialog(page)
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        dialog.wait_for(state="detached")
        page.wait_for_timeout(300)
        self.assertEqual(posts, [])
        self.assertEqual(self.folders(page).count(), 0)
        self.assertTrue(page.locator("#views > .view:visible .sends").locator("xpath=..").is_hidden())             # le panneau « Envois » reste caché
        self.assertEqual(self.tree(), [])
        self.pick_folder(page, self.make_folder("Film", {"a.mkv": b"a" * 3000}))                                   # et on peut choisir de nouveau (même dossier)
        self.confirm(page)
        self.folders(page, "done").wait_for()

    def test_a_folder_with_nothing_the_server_accepts_says_so(self):
        page = self.upload_page()
        posts = self.posts(page)
        self.pick_folder(page, self.make_folder("Papiers", {"notes.txt": b"n", "Scans/photo.png": b"p", ".hidden.mkv": b"h"}))
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator("h3").inner_text(), "Rien à envoyer")
        self.assertIn("Aucun fichier du dossier « Papiers » ne peut être envoyé (types non acceptés, fichiers cachés)", dialog.inner_text())
        self.assertEqual(dialog.locator(".btn.primary").inner_text(), "Compris")
        dialog.locator(".btn.primary").click()
        dialog.wait_for(state="detached")
        self.assertEqual(posts, [])
        self.assertEqual(self.folders(page).count(), 0)

    def test_cancelling_a_folder_in_progress_cancels_what_is_left(self):
        page = self.upload_page()
        posts = self.posts(page)
        self.throttle(page, 150_000)
        self.pick_folder(page, self.make_folder("Album", {f"{n}.flac": b"x" * 300_000 for n in range(1, 5)}))
        self.confirm(page)
        self.sending(page)
        folder = self.folders(page, "send")
        self.assertRegex(self.line(folder), r"^0 / 4 fichiers · 1,1 Mo · \d+ %")                                   # l'avancement global
        self.assertEqual(folder.locator(":scope > button:visible").all_inner_texts(), ["Voir les fichiers", "Annuler"])
        folder.locator(":scope > button", has_text="Annuler").click()
        self.folders(page, "cancel").wait_for()
        self.assertEqual(self.line(self.folders(page)), "0 / 4 fichiers · 1,1 Mo · Annulé")
        self.assertEqual(self.folders(page).locator(":scope > button:visible").all_inner_texts(), ["Voir les fichiers", "Retirer de la liste"])
        self.assertEqual(page.locator("#views > .view:visible .sendfile[data-state=cancel]").count(), 4)
        self.throttle(page, -1)
        page.wait_for_timeout(500)
        self.assertEqual(len(posts), 1)                                                        # l'annulation n'a pas lancé le suivant
        self.wait_for(lambda: self.tree() == [])                                               # le serveur a effacé le .part
        self.wait_for(lambda: self.stored() == [])                                             # et le dossier créé pour lui
        self.folders(page).locator(":scope > button", has_text="Retirer de la liste").click()
        self.assertEqual(self.folders(page).count(), 0)

    def test_a_file_that_fails_does_not_stop_the_folder_and_can_be_tried_again_alone(self):
        page = self.upload_page()
        calls = []

        def flaky(route):
            if "name=b.mkv" in route.request.url:
                calls.append(1)
                if len(calls) == 1:
                    route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "écriture impossible : le disque du serveur est peut-être plein"}))
                    return
            route.continue_()
        page.route("**/api/inbox?name=*", flaky)
        self.pick_folder(page, self.make_folder("Série", {"a.mkv": b"a" * 2000, "b.mkv": b"b" * 2000, "c.mkv": b"c" * 2000}))
        self.confirm(page)
        self.folders(page, "error").wait_for()
        self.assertEqual(self.tree(), ["Série/a.mkv", "Série/c.mkv"])                           # le fichier en erreur n'a pas arrêté les autres
        folder = self.folders(page)
        self.assertEqual(self.line(folder), "2 / 3 fichiers · 5,9 Ko · 1 en erreur")
        self.assertEqual(folder.locator(":scope > button:visible").all_inner_texts(), ["Voir les fichiers", "Réessayer", "Retirer de la liste"])
        folder.locator(":scope > button[data-key^=files-]").click()
        failed = folder.locator(".sendfile[data-state=error]")
        self.assertEqual(failed.count(), 1)
        self.assertEqual(failed.locator("b").inner_text(), "b.mkv")
        self.assertIn("le disque du serveur est peut-être plein", failed.locator(".what > span").inner_text())
        failed.locator("button", has_text="Réessayer").click()                                  # lui seul repart
        self.folders(page, "done").wait_for()
        self.assertEqual(self.tree(), ["Série/a.mkv", "Série/b.mkv", "Série/c.mkv"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.line(folder), "3 / 3 fichiers · 5,9 Ko · Envoyé")

    def test_the_failed_files_of_a_folder_are_retried_together_from_its_line(self):
        page = self.upload_page()
        mode = {"fail": True}
        page.route("**/api/inbox?name=*", lambda route: route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "écriture impossible : le disque du serveur est peut-être plein"})) if mode["fail"] else route.continue_())
        self.pick_folder(page, self.make_folder("Série", {"a.mkv": b"a" * 2000, "b.mkv": b"b" * 2000}))
        self.confirm(page)
        self.folders(page, "error").wait_for()
        self.assertEqual(self.line(self.folders(page)), "0 / 2 fichiers · 3,9 Ko · 2 en erreur")
        mode["fail"] = False
        self.folders(page).locator(":scope > button", has_text="Réessayer").click()
        self.folders(page, "done").wait_for()
        self.assertEqual(self.tree(), ["Série/a.mkv", "Série/b.mkv"])

    def test_names_with_accents_go_through_and_come_back_the_same(self):
        page = self.upload_page()
        root = self.make_folder("Été à Paris", {"Épisode 1 – é.mkv": b"e" * 2000, "Bonus ça/Ça va.mkv": b"c" * 2500})
        self.pick_folder(page, root)
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(self.tree(), ["Été à Paris/Bonus ça/Ça va.mkv", "Été à Paris/Épisode 1 – é.mkv"])
        self.assertEqual(self.folders(page).locator(":scope > .what > b").inner_text(), "Été à Paris")
        rows = page.locator("#views > .view:visible .mine-file")
        self.wait_for(lambda: rows.count() == 2)
        row = rows.filter(has_text="Ça va.mkv")
        self.assertEqual(row.get_attribute("data-dir"), "Été à Paris/Bonus ça")
        self.assertIn("Été à Paris/Bonus ça", row.locator(".what > span").inner_text())
        admin, inbox = self.admin_inbox()
        listed = inbox.filter(has_text="Ça va.mkv")
        with admin.expect_download() as info:
            listed.locator("a", has_text="Télécharger").click()
        self.assertEqual(info.value.suggested_filename, "Ça va.mkv")
        self.assertEqual(Path(info.value.path()).read_bytes(), b"c" * 2500)

    def test_my_uploads_show_the_subfolder_and_deleting_passes_it_along(self):
        self.put("alice", "a.mkv", b"a" * 2048, mtime=1_700_100_000, dir="Film/Bonus")
        self.put("alice", "b.mkv", b"b" * 2048, mtime=1_700_000_000, dir="Film")
        self.put("alice", "c.mkv", b"c" * 2048, mtime=1_699_000_000)
        page = self.upload_page()
        deletes = []
        page.on("request", lambda r: deletes.append(r.url) if r.method == "DELETE" else None)
        rows = page.locator("#views > .view:visible .mine-file")
        self.assertEqual(rows.count(), 3)
        self.assertEqual([rows.nth(i).locator("b").inner_text() for i in range(3)], ["a.mkv", "b.mkv", "c.mkv"])
        self.assertEqual([rows.nth(i).get_attribute("data-dir") for i in range(3)], ["Film/Bonus", "Film", ""])
        self.assertTrue(rows.nth(0).locator(".what > span").inner_text().startswith("Film/Bonus · 2 Ko · "))
        self.assertTrue(rows.nth(2).locator(".what > span").inner_text().startswith("2 Ko · "))                  # à la racine : rien devant
        rows.nth(0).locator("button", has_text="Supprimer").click()
        self.assertIn("« Film/Bonus/a.mkv »", self.dialog(page).inner_text())
        page.locator(".menu .btn.danger").click()
        self.wait_for(lambda: rows.count() == 2)
        self.assertTrue(deletes[0].endswith("/api/inbox/alice/a.mkv?dir=Film%2FBonus"), deletes)                  # `?dir=` encodé par encodeURIComponent
        self.assertFalse((self.box / "alice" / "Film" / "Bonus").exists())                                         # le dossier devenu vide a disparu
        rows.nth(0).locator("button", has_text="Supprimer").click()
        page.locator(".menu .btn.danger").click()
        self.wait_for(lambda: rows.count() == 1)
        self.assertFalse((self.box / "alice" / "Film").exists())                                                   # et celui qui l'enfermait
        self.assertEqual(self.tree(), ["c.mkv"])
        rows.nth(0).locator("button", has_text="Supprimer").click()
        page.locator(".menu .btn.danger").click()
        page.locator("#views > .view:visible .mine .empty").wait_for()
        self.assertEqual(self.stored(), [])

    def test_the_administrator_downloads_and_deletes_a_file_of_a_subfolder(self):
        self.put("alice", "Épisode.mkv", b"dans un sous-dossier", mtime=1_700_100_000, dir="Série/Saison 1")
        self.put("alice", "Épisode.mkv", b"a la racine", mtime=1_700_000_000)                                       # même nom, ailleurs
        page, rows = self.admin_inbox()
        deletes = []
        page.on("request", lambda r: deletes.append(r.url) if r.method == "DELETE" else None)
        self.assertEqual(rows.count(), 2)
        deep = rows.nth(0)
        self.assertEqual(deep.get_attribute("data-dir"), "Série/Saison 1")
        self.assertTrue(deep.locator(".what > span").inner_text().startswith("alice · Série/Saison 1 · "), deep.locator(".what > span").inner_text())
        self.assertTrue(rows.nth(1).locator(".what > span").inner_text().startswith("alice · 11 octets · "))
        with page.expect_download() as info:
            deep.locator("a", has_text="Télécharger").click()
        self.assertEqual(info.value.suggested_filename, "Épisode.mkv")
        self.assertEqual(Path(info.value.path()).read_bytes(), b"dans un sous-dossier")                              # celui du sous-dossier, pas celui de la racine
        with page.expect_download() as info:
            rows.nth(1).locator("a", has_text="Télécharger").click()
        self.assertEqual(Path(info.value.path()).read_bytes(), b"a la racine")
        deep.locator("button", has_text="Supprimer").click()
        self.assertIn("« Série/Saison 1/Épisode.mkv »", self.dialog(page).inner_text())
        page.locator(".menu .btn.danger").click()
        self.wait_for(lambda: rows.count() == 1)
        self.assertEqual(self.tree(), ["Épisode.mkv"])
        self.assertTrue(deletes[0].endswith("/api/inbox/alice/%C3%89pisode.mkv?dir=S%C3%A9rie%2FSaison%201"), deletes)
        self.assertFalse((self.box / "alice" / "Série").exists())                                                    # plus rien dans « Série » : le dossier a disparu
        self.assertEqual(rows.nth(0).get_attribute("data-dir"), "")

    DROP = """(spec) => {
        var reads = window.dropReads = { files: 0, folders: {} };                      // ce que le parcours a lu : des fichiers, et des paquets d'entrées par dossier
        function leaf(name, text, broken) { return { isFile: true, isDirectory: false, name: name, file: function (ok, bad) { reads.files++; setTimeout(function () { if (broken) bad(new Error('illisible')); else ok(new File([text], name)); }, 0); } }; }
        function folder(name, children, failAfter) {
            return { isFile: false, isDirectory: true, name: name, createReader: function () {
                var at = 0, calls = 0;                         // comme le navigateur : au plus 100 entrées par appel, puis un paquet vide ; `failAfter` : le nombre d'appels qui réussissent avant une erreur
                return { readEntries: function (ok, bad) {
                    reads.folders[name] = (reads.folders[name] || 0) + 1;
                    var batch = children.slice(at, at + 100); at += 100;
                    setTimeout(function () { if (failAfter !== undefined && calls++ >= failAfter) bad(new Error('lecture')); else ok(batch); }, 0);
                } };
            } };
        }
        function build(node) { return node.children ? folder(node.name, node.children.map(build), node.failAfter) : leaf(node.name, node.text, node.broken); }
        var specs = Array.isArray(spec) ? spec : [spec], el = document.querySelector('#views > .view.upload:not([style*="none"])');
        var files = [], items = specs.map(function (s) {                    // comme le navigateur : `items` a aussi les textes glissés (`{"string": …}`), `files` seulement les fichiers et dossiers
            if (s.string !== undefined) return { kind: 'string', type: 'text/plain', webkitGetAsEntry: function () { return null; }, getAsFile: function () { return null; } };
            var file = new File(s.children ? [] : [s.text], s.name), entry = s.children ? build(s) : { isFile: true, isDirectory: false, name: s.name };
            files.push(file);
            return { kind: 'file', webkitGetAsEntry: function () { return entry; }, getAsFile: function () { return file; } };
        });
        var dt = { types: ['Files'], files: files, items: items };
        var event = new Event('drop', { bubbles: true, cancelable: true });
        Object.defineProperty(event, 'dataTransfer', { value: dt });
        el.dispatchEvent(event);
    }"""

    def test_a_folder_dropped_on_the_page_is_read_to_the_end(self):
        page = self.upload_page()
        posts = self.posts(page)
        big = {"name": "Série", "children": [{"name": f"e{n:03d}.srt", "text": "sous-titre"} for n in range(125)] + [{"name": "Extras", "children": [{"name": f"x{n}.mkv", "text": "extra"} for n in range(5)]}]}
        page.evaluate(self.DROP, big)
        dialog = self.dialog(page)
        self.assertIn("130 fichiers", dialog.locator(".lead").inner_text())                  # au-delà des 100 premiers : le parcours a relu jusqu'au paquet vide
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        dialog.wait_for(state="detached")
        self.assertEqual(posts, [])
        page.evaluate(self.DROP, {"name": "Mini", "children": [{"name": "m1.srt", "text": "un"}, {"name": "Sous", "children": [{"name": "m2.srt", "text": "deux"}]}]})
        self.assertIn("Envoyer le dossier « Mini » : 2 fichiers", self.dialog(page).locator(".lead").inner_text())
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(self.tree(), ["Mini/Sous/m2.srt", "Mini/m1.srt"])

    def test_text_dropped_with_a_folder_and_a_file_does_not_shift_them(self):
        """Un texte glissé avec un dossier et un fichier est dans `items`, pas dans `files` : le dossier reste un dossier, le fichier part sous son nom."""
        page = self.upload_page()
        posts = self.posts(page)
        page.evaluate(self.DROP, [{"string": "un texte"}, {"name": "Dossier", "children": [{"name": "d.srt", "text": "d"}]}, {"name": "seul.srt", "text": "s"}])
        self.assertIn("Envoyer le dossier « Dossier » : 1 fichier", self.dialog(page).locator(".lead").inner_text())
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.wait_for(lambda: self.sends(page, "done").count() == 2)
        self.assertEqual(self.tree(), ["Dossier/d.srt", "seul.srt"])
        self.assertEqual(len(posts), 2)

    def test_my_uploads_are_read_once_after_a_folder_not_during(self):
        """Pendant l'envoi d'un dossier, « Mes envois » n'est pas relue (elle reconstruirait la liste sous le focus) : une seule lecture quand la file se vide."""
        page = self.upload_page()
        reads = []
        page.on("request", lambda r: reads.append(r.url) if r.method == "GET" and "/api/inbox" in r.url else None)
        self.throttle(page, 40_000)
        root = self.make_folder("Lot", {f"f{n}.mkv": bytes([65 + n]) * 30_000 for n in range(4)})
        self.pick_folder(page, root)
        self.confirm(page)
        self.folders(page, "done").wait_for(timeout=30000)
        page.wait_for_timeout(2000)
        self.assertEqual(len(reads), 1, reads)
        self.assertEqual(page.locator("#views > .view:visible .mine-file").count(), 4)

    def test_several_folders_dropped_with_a_file_are_confirmed_one_after_the_other(self):
        page = self.upload_page()
        page.evaluate(self.DROP, [{"name": "Un", "children": [{"name": "a.srt", "text": "a"}]}, {"name": "Deux", "children": [{"name": "b.srt", "text": "b"}]}, {"name": "seul.srt", "text": "s"}])
        self.sends(page, "done").first.wait_for()                                             # le fichier isolé part tout de suite
        titles = []
        for _ in range(2):
            dialog = self.dialog(page)
            titles.append(dialog.locator(".lead").inner_text().split(" : ")[0])
            dialog.get_by_role("button", name="Envoyer", exact=True).click()
            page.wait_for_timeout(300)                                                        # (la fenêtre suivante prend aussitôt la place de celle-ci)
        self.assertEqual(sorted(titles), ["Envoyer le dossier « Deux »", "Envoyer le dossier « Un »"])
        self.wait_for(lambda: self.folders(page, "done").count() == 2)
        self.assertEqual(self.tree(), ["Deux/b.srt", "Un/a.srt", "seul.srt"])

    def test_a_browser_without_folder_support_has_no_folder_button(self):
        page = self.session("alice")
        page.context.add_init_script("delete HTMLInputElement.prototype.webkitdirectory")
        page.reload()
        page.wait_for_selector("#nav .link", state="attached")
        page.goto(self.base + "/#/upload")
        self.shown(page, "#/upload")
        page.wait_for_selector("#views > .view:visible .used .usedline")
        self.assertEqual(page.evaluate("'webkitdirectory' in document.createElement('input')"), False)
        self.assertEqual(page.locator("#views > .view:visible .drop .btn").all_inner_texts(), ["Choisir des fichiers"])
        self.assertEqual(page.locator("#views > .view:visible input[type=file]").count(), 1)
        self.assertEqual(page.locator("#toast").inner_text(), "")                              # et pas un mot d'erreur
        self.send(page, ("Suite.mkv", b"s" * 3000))                                            # les fichiers un à un marchent comme avant
        self.sends(page, "done").first.wait_for()

    def test_the_server_refusals_of_a_folder_file_are_shown_on_that_file(self):
        page = self.upload_page()
        page.evaluate("Hub.upload.retry = 200")
        refusals = {
            "a.mkv": (400, "segment de dossier vide, « . » ou « .. » refusé"),
            "b.mkv": (409, "trop de sous-dossiers dans ton dossier (1000 au plus)"),
            "c.mkv": (415, "type de fichier refusé : « .exe »"),
            "e.mkv": (409, "« Série » : un fichier ou un lien porte déjà ce nom"),
        }
        busy = []

        def refuse(route):
            name = route.request.url.split("name=")[1].split("&")[0]
            if name in refusals:
                status, message = refusals[name]
                route.fulfill(status=status, content_type="application/json", body=json.dumps({"error": message}))
            elif name == "d.mkv" and not busy:                                                  # 429 : déjà deux envois en cours, la file patiente
                busy.append(1)
                route.fulfill(status=429, content_type="application/json", body=json.dumps({"error": "trop d'envois en cours : réessaie dans un moment"}))
            else:
                route.continue_()
        page.route("**/api/inbox?name=*", refuse)
        self.pick_folder(page, self.make_folder("Série", {f"{c}.mkv": c.encode() * 1000 for c in "abcde"}))
        self.confirm(page)
        self.folders(page, "error").wait_for()
        folder = self.folders(page)
        self.assertEqual(self.line(folder), "1 / 5 fichiers · 4,9 Ko · 4 en erreur")
        self.assertEqual(self.tree(), ["Série/d.mkv"])                                          # le 429 a patienté puis le fichier est passé
        self.assertEqual(busy, [1])
        folder.locator(":scope > button[data-key^=files-]").click()
        said = {folder.locator(".sendfile").nth(i).locator("b").inner_text(): folder.locator(".sendfile").nth(i).locator(".what > span").inner_text() for i in range(5)}
        self.assertEqual(said["a.mkv"], "segment de dossier vide, « . » ou « .. » refusé")
        self.assertEqual(said["b.mkv"], "trop de sous-dossiers dans ton dossier (1000 au plus)")
        self.assertEqual(said["c.mkv"], "type de fichier refusé : « .exe »")
        self.assertEqual(said["e.mkv"], "« Série » : un fichier ou un lien porte déjà ce nom")
        self.assertTrue(said["d.mkv"].startswith("Envoyé"))

    def test_a_file_in_the_place_of_a_subfolder_is_a_409_on_the_real_server(self):
        page = self.upload_page()
        self.send(page, ("Dossier.zip", b"z" * 2000))                                          # un fichier occupe déjà le nom
        self.sends(page, "done").first.wait_for()
        self.pick_folder(page, self.make_folder("Dossier.zip", {"a.mkv": b"a" * 2000}))
        self.confirm(page)
        self.folders(page, "error").wait_for()
        self.folders(page).locator(":scope > button[data-key^=files-]").click()
        self.assertIn("« Dossier.zip » : un fichier ou un lien porte déjà ce nom", self.folders(page).locator(".sendfile .what > span").inner_text())
        self.assertEqual(self.tree(), ["Dossier.zip"])

    def test_leaving_the_page_during_a_folder_asks_first_and_cancels_the_rest(self):
        page = self.upload_page()
        posts = self.posts(page)
        self.throttle(page, 150_000)
        self.pick_folder(page, self.make_folder("Album", {f"{n}.flac": b"x" * 300_000 for n in range(1, 4)}))
        self.confirm(page)
        self.sending(page)
        page.locator("#nav .brand").click()
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator("h3").inner_text(), "Quitter la page ?")
        dialog.get_by_role("button", name="Annuler", exact=True).click()
        dialog.wait_for(state="detached")
        self.assertEqual(self.folders(page, "send").count(), 1)                                 # le dossier continue
        page.locator("#nav .brand").click()
        page.locator(".menu .btn.danger", has_text="Quitter et annuler").click()
        self.shown(page, "#/")
        self.throttle(page, -1)
        self.wait_for(lambda: self.tree() == [])
        page.wait_for_timeout(300)
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.tree(), [])

    def test_the_folder_dialog_and_the_folder_line_are_in_english(self):
        page = self.upload_page(lang="en")
        self.assertEqual(page.locator("#views > .view:visible .drop .btn").all_inner_texts(), ["Choose files", "Send a folder"])
        self.pick_folder(page, self.make_folder("Film", {"a.mkv": b"a" * 3000, "notes.txt": b"n", "Thumbs.db": b"t"}))
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator("h3").inner_text(), "Send this folder?")
        self.assertEqual(dialog.locator(".lead").inner_text(), "Send the folder “Film”: 1 file (2.9 KB), 2 skipped (unsupported types, hidden files).")
        dialog.locator("button", has_text="Show the skipped files").click()
        self.assertEqual(sorted(dialog.locator(".skipped li").all_inner_texts()), ["Film/Thumbs.db — hidden file", "Film/notes.txt — unsupported type"])
        self.confirm(page, "Upload")
        self.folders(page, "done").wait_for()
        self.assertEqual(self.line(self.folders(page)), "1 / 1 file · 2.9 KB · Uploaded")
        self.assertEqual(self.folders(page).locator(":scope > button:visible").all_inner_texts(), ["Show the files", "Remove from the list"])
        self.pick_folder(page, self.make_folder("Papiers", {"notes.txt": b"n"}))
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator("h3").inner_text(), "Nothing to send")
        self.assertIn("None of the files in the folder “Papiers” can be sent (unsupported types): there is nothing to send.", dialog.inner_text())
        self.assertEqual(page.evaluate("Hub.missing"), [])

    def test_the_server_refusals_of_a_folder_file_are_in_english(self):
        page = self.upload_page(lang="en")
        refusals = {
            "a.mkv": (400, "segment de dossier vide, « . » ou « .. » refusé"),
            "b.mkv": (400, "dossiers trop profonds : 4 niveaux au plus"),
            "c.mkv": (409, "trop de sous-dossiers dans ton dossier (1000 au plus)"),
            "d.mkv": (409, "« Film » : un fichier ou un lien porte déjà ce nom"),
            "e.mkv": (400, "« \\ » n'est pas un séparateur de dossiers : sépare-les par « / » (?dir=…)"),
            "f.mkv": (409, "« Film » existe déjà sous un autre nom ou n'est pas un dossier ordinaire : choisis un autre nom"),
            "g.mkv": (503, "la boîte de réception du serveur est inutilisable : préviens l'administrateur"),
        }

        def refuse(route):
            status, message = refusals[route.request.url.split("name=")[1].split("&")[0]]
            route.fulfill(status=status, content_type="application/json", body=json.dumps({"error": message}))
        page.route("**/api/inbox?name=*", refuse)
        self.pick_folder(page, self.make_folder("Film", {f"{c}.mkv": c.encode() * 100 for c in "abcdefg"}))
        self.confirm(page, "Upload")
        self.folders(page, "error").wait_for()
        folder = self.folders(page)
        self.assertEqual(self.line(folder), "0 / 7 files · 700 bytes · 7 failed")
        folder.locator(":scope > button[data-key^=files-]").click()
        said = {folder.locator(".sendfile").nth(i).locator("b").inner_text(): folder.locator(".sendfile").nth(i).locator(".what > span").inner_text() for i in range(7)}
        self.assertEqual(said, {
            "a.mkv": "empty folder segment, “.” or “..” refused",
            "b.mkv": "folders nested too deep: 4 levels at most",
            "c.mkv": "too many subfolders in your folder (1000 at most)",
            "d.mkv": "“Film”: a file or a link already has this name",
            "e.mkv": "“\\” isn’t a folder separator: separate them with “/” (?dir=…)",
            "f.mkv": "“Film” already exists under another name or isn’t an ordinary folder: pick another name",
            "g.mkv": "the server’s inbox is unusable: tell the administrator",
        })
        self.assertEqual(page.evaluate("Hub.missing"), [])

    def test_a_folder_name_with_html_and_url_characters_is_text_and_survives_the_links(self):
        page = self.upload_page()
        nasty = "a &amp; b #1 %41 'q' é"                                                            # (Windows refuse « < » dans un nom de dossier : l'entité fait le même travail)
        self.pick_folder(page, self.make_folder(nasty, {"a.mkv": b"a" * 2000, "x&y/b.mkv": b"b" * 2000}))
        dialog = self.dialog(page)
        self.assertIn(nasty, dialog.locator(".lead").inner_text())
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(self.folders(page).locator(":scope > .what > b").inner_text(), nasty)       # du texte, jamais du HTML
        self.assertEqual(self.tree(), sorted([nasty + "/a.mkv", nasty + "/x&y/b.mkv"]))              # `dir` bien encodé dans l'adresse
        rows = page.locator("#views > .view:visible .mine-file")
        self.wait_for(lambda: rows.count() == 2)
        rows.filter(has_text="b.mkv").locator("button", has_text="Supprimer").click()
        page.locator(".menu .btn.danger").click()                                                    # et dans celle de la suppression
        self.wait_for(lambda: self.tree() == [nasty + "/a.mkv"])


    def test_two_folders_with_the_same_name_are_two_lines_and_cancelling_one_leaves_the_other(self):
        page = self.upload_page()
        self.throttle(page, 150_000)
        self.pick_folder(page, self.make_folder("Film", {"a.mkv": b"a" * 300_000, "b.mkv": b"b" * 300_000}))
        self.confirm(page)
        self.sending(page)
        self.pick_folder(page, self.make_folder("Film", {"c.mkv": b"c" * 2000}))                      # le même nom, pendant que le premier part
        self.confirm(page)
        folders = self.folders(page)
        self.assertEqual(folders.count(), 2)
        first, second = folders.nth(0), folders.nth(1)
        self.assertEqual(first.get_attribute("data-folder"), second.get_attribute("data-folder"))
        self.assertNotEqual(first.get_attribute("data-send"), second.get_attribute("data-send"))      # deux lignes distinctes
        first.locator(":scope > button", has_text="Annuler").click()
        self.folders(page, "cancel").wait_for()
        self.throttle(page, -1)
        self.folders(page, "done").wait_for()                                                          # l'autre dossier part quand même
        self.assertEqual(self.line(self.folders(page, "done")), "1 / 1 fichier · 2 Ko · Envoyé")
        self.assertEqual(self.line(self.folders(page, "cancel")), "0 / 2 fichiers · 585,9 Ko · Annulé")
        self.wait_for(lambda: self.tree() == ["Film/c.mkv"])

    def test_the_same_folder_sent_twice_merges_and_numbers_the_files_of_the_same_name(self):
        page = self.upload_page()
        for sent in range(2):
            self.pick_folder(page, self.make_folder("Film", {"a.mkv": b"a" * 2000, "Bonus/b.mkv": b"b" * 2000}))
            self.confirm(page)
            self.wait_for(lambda: self.folders(page, "done").count() == sent + 1)
        self.assertEqual(self.folders(page).count(), 2)
        self.assertEqual(self.tree(), ["Film/Bonus/b (2).mkv", "Film/Bonus/b.mkv", "Film/a (2).mkv", "Film/a.mkv"])
        self.assertEqual(self.stored(), ["Film"])                                                      # un seul dossier, jamais « Film (2) »
        folder = self.folders(page).nth(1)
        folder.locator(":scope > button[data-key^=files-]").click()
        self.assertEqual(folder.locator(".sendfile b").all_inner_texts(), ["a (2).mkv", "Bonus/b (2).mkv"])      # la ligne dit le nom que le serveur a retenu
        self.assertIn("enregistré sous ce nom (tu l’avais appelé « a.mkv »)", folder.locator(".sendfile .what > span").first.inner_text())

    def test_cancelling_a_folder_while_a_file_waits_for_a_new_try_sends_nothing_more(self):
        page = self.upload_page()
        page.evaluate("Hub.upload.retry = 60000")
        calls = []

        def busy(route):
            calls.append(1)
            route.fulfill(status=429, content_type="application/json", body=json.dumps({"error": "trop d'envois en cours : réessaie dans un moment"}))
        page.route("**/api/inbox?name=*", busy)
        self.pick_folder(page, self.make_folder("Série", {"a.mkv": b"a" * 2000, "b.mkv": b"b" * 2000}))
        self.confirm(page)
        folder = self.folders(page, "wait")
        folder.wait_for()
        folder.locator(":scope > button[data-key^=files-]").click()
        folder.locator(".sendfile[data-state=wait]", has_text="occupé").wait_for()                     # le fichier attend son nouvel essai
        folder.locator(":scope > button", has_text="Annuler").click()
        self.folders(page, "cancel").wait_for()
        page.wait_for_timeout(300)
        self.assertEqual(len(calls), 1)                                                                # ni nouvel essai, ni fichier suivant
        self.assertEqual(self.line(self.folders(page)), "0 / 2 fichiers · 3,9 Ko · Annulé")
        self.assertEqual(page.locator("#views > .view:visible .sendfile[data-state=cancel]").count(), 2)
        self.assertEqual(self.tree(), [])

    def test_a_server_that_gives_no_extensions_leaves_the_refusals_to_the_server_file_by_file(self):
        page = self.session("alice")

        def old_server(route):                                                                         # un serveur d'avant `extensions` : la liste ne les donne pas
            reply = route.fetch()
            body = reply.json()
            body.pop("extensions", None)
            route.fulfill(response=reply, json=body)
        page.route(re.compile(r"/api/inbox\?mine=1"), old_server)
        page.goto(self.base + "/#/upload")
        self.shown(page, "#/upload")
        page.wait_for_selector("#views > .view:visible .used .usedline")
        self.pick_folder(page, self.make_folder("Papiers", {"a.mkv": b"a" * 2000, "notes.txt": b"n" * 100, ".cache/x.mkv": b"x"}))
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator(".lead").inner_text(), "Envoyer le dossier « Papiers » : 2 fichiers (2,1 Ko), 1 ignoré (fichiers cachés).")      # les types ne sont pas jugés, le reste l'est
        self.confirm(page)
        self.folders(page, "error").wait_for()
        self.assertEqual(self.line(self.folders(page)), "1 / 2 fichiers · 2,1 Ko · 1 en erreur")
        self.folders(page).locator(":scope > button[data-key^=files-]").click()
        failed = self.folders(page).locator(".sendfile[data-state=error]")
        self.assertEqual(failed.locator("b").inner_text(), "notes.txt")
        self.assertIn("type de fichier refusé", failed.locator(".what > span").inner_text())          # le message du serveur, sur ce fichier
        self.assertEqual(self.tree(), ["Papiers/a.mkv"])

    def test_a_dropped_file_the_browser_cannot_read_is_left_out_and_said(self):
        page = self.upload_page()
        page.evaluate(self.DROP, {"name": "Série", "children": [{"name": "a.srt", "text": "a"}, {"name": "b.srt", "text": "b", "broken": True}]})
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator(".lead").inner_text(), "Envoyer le dossier « Série » : 1 fichier (1 octets), 1 ignoré (fichiers illisibles).")
        dialog.locator("button", has_text="Voir les fichiers ignorés").click()
        self.assertEqual(dialog.locator(".skipped li").all_inner_texts(), ["Série/b.srt — illisible"])
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(self.tree(), ["Série/a.srt"])

    def test_a_dropped_folder_whose_reading_fails_midway_does_not_freeze_the_page(self):
        page = self.upload_page()
        posts = self.posts(page)
        page.evaluate(self.DROP, [{"name": "Gros", "failAfter": 1, "children": [{"name": f"e{n:03d}.srt", "text": "s"} for n in range(125)]}, {"name": "Autre", "children": [{"name": "o.srt", "text": "o"}]}])
        first = self.dialog(page)
        self.assertEqual(first.locator("h3").inner_text(), "Envoyer ce dossier ?")                     # la fenêtre s'ouvre malgré l'erreur de lecture
        leads = first.locator(".lead").all_inner_texts()
        self.assertIn("100 fichiers", leads[0])                                                         # ce qui a été lu
        self.assertIn("La lecture du dossier « Gros » a échoué : il peut manquer des fichiers.", leads)  # et le dossier tronqué ne passe pas pour complet
        first.locator("button", has_text="Voir les fichiers ignorés").click()
        self.assertEqual(first.locator(".skipped li").all_inner_texts(), ["Gros — lecture du dossier échouée"])
        first.get_by_role("button", name="Annuler", exact=True).click()
        page.locator(".menu[role=dialog] .lead", has_text="« Autre »").wait_for()                      # et les dossiers suivants passent
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(self.tree(), ["Autre/o.srt"])
        self.assertEqual(len(posts), 1)

    def test_a_dropped_folder_whose_reading_fails_at_once_says_reading_was_impossible_and_a_failed_subfolder_is_named(self):
        page = self.upload_page()
        posts = self.posts(page)
        page.evaluate(self.DROP, {"name": "Vide", "failAfter": 0, "children": [{"name": "a.srt", "text": "a"}]})
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator("h3").inner_text(), "Dossier illisible")                       # pas « Rien à envoyer » : le dossier n'est pas vide, on n'a pas pu le lire
        self.assertEqual(dialog.locator(".lead").all_inner_texts(), ["La lecture du dossier « Vide » a échoué : aucun fichier n’a pu être lu."])
        dialog.get_by_role("button", name="Compris").click()
        dialog.wait_for(state="detached")
        page.evaluate(self.DROP, {"name": "Série", "children": [{"name": "a.srt", "text": "a"}, {"name": "Extras", "failAfter": 0, "children": [{"name": "x.srt", "text": "x"}]}]})
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator("h3").inner_text(), "Envoyer ce dossier ?")                      # le reste se lit : on peut l'envoyer, en connaissance de cause
        self.assertIn("La lecture du dossier « Série/Extras » a échoué : il peut manquer des fichiers.", dialog.locator(".lead").all_inner_texts())
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(self.tree(), ["Série/a.srt"])
        self.assertEqual(len(posts), 1)

    def test_a_folder_confirmation_does_not_open_once_the_page_has_been_left(self):
        page = self.session("alice")
        held, first = [], []

        def late(route):                                                                               # un serveur d'avant `extensions` : chaque dépôt relit la liste, ici une réponse que l'on retient
            if not first:
                first.append(1)
                reply = route.fetch()
                body = reply.json()
                body.pop("extensions", None)
                route.fulfill(response=reply, json=body)
            else:
                held.append(route)
        page.route(re.compile(r"/api/inbox\?mine=1"), late)
        page.goto(self.base + "/#/upload")
        self.shown(page, "#/upload")
        page.wait_for_selector("#views > .view:visible .used .usedline")
        page.evaluate(self.DROP, {"name": "Série", "children": [{"name": "a.srt", "text": "a"}]})
        for _ in range(50):                                                                             # la lecture du dossier est finie, la liste des types n'est pas arrivée
            if held:
                break
            page.wait_for_timeout(100)                                                                  # (et non time.sleep : le gestionnaire de route ne tourne que pendant les appels à la page)
        self.assertEqual(len(held), 1)
        page.locator("#nav .brand").click()
        self.shown(page, "#/")                                                                          # la page est quittée avant la réponse
        held[0].continue_()
        page.wait_for_timeout(600)
        self.assertEqual(page.locator(".menu[role=dialog], .menu.sendfolder").count(), 0)               # et aucune confirmation ne s'ouvre sur l'accueil

    def test_a_dropped_folder_does_not_enter_hidden_or_too_deep_folders(self):
        page = self.upload_page()
        posts = self.posts(page)
        junk = [{"name": f"m{n}.srt", "text": "m"} for n in range(3000)]
        page.evaluate(self.DROP, {"name": "Série", "children": [
            {"name": "a.srt", "text": "a"},
            {"name": "node_modules", "children": junk}, {"name": ".git", "children": junk},                             # des milliers d'entrées qu'on ne lit pas
            {"name": "N1", "children": [{"name": "N2", "children": [{"name": "N3", "children": [                         # « Série » compte pour un niveau : N3 est le quatrième, le dernier accepté
                {"name": "ok.srt", "text": "o"}, {"name": "N4", "children": [{"name": "N5", "children": junk}, {"name": "profond.srt", "text": "p"}]}]}]}]}]})
        dialog = self.dialog(page)
        self.assertEqual(dialog.locator(".lead").inner_text(), "Envoyer le dossier « Série » : 2 fichiers (2 octets), 3 ignorés (fichiers cachés, dossiers trop profonds).")
        dialog.locator("button", has_text="Voir les fichiers ignorés").click()
        self.assertEqual(sorted(dialog.locator(".skipped li").all_inner_texts()), sorted(["Série/.git — fichier caché", "Série/node_modules — fichier caché", "Série/N1/N2/N3/N4 — trop profond (4 niveaux au plus)"]))
        reads = page.evaluate("window.dropReads")
        self.assertEqual(reads["files"], 2)                                                                              # a.srt et ok.srt : rien d'autre n'a été ouvert
        self.assertEqual(sorted(reads["folders"]), ["N1", "N2", "N3", "Série"])                                           # ni node_modules, ni .git, ni N4 (le premier trop profond), ni N5
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(self.tree(), ["Série/N1/N2/N3/ok.srt", "Série/a.srt"])
        self.assertEqual(len(posts), 2)

    def test_the_files_of_a_folder_are_sorted_in_natural_order_with_one_collator(self):
        page = self.upload_page()
        page.evaluate("window.localeCompares = 0; var compare = String.prototype.localeCompare; String.prototype.localeCompare = function () { if (arguments[2] && arguments[2].numeric) window.localeCompares++; return compare.apply(this, arguments); };")
        self.pick_folder(page, self.make_folder("Épisodes", {f"f{n}.srt": b"s" for n in (10, 2, 1, 11, 3, 20, 9)}))
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.folders(page).locator(":scope > button[data-key^=files-]").click()
        files = self.folders(page).locator(".sendfile b")
        self.assertEqual(files.all_inner_texts(), ["f1.srt", "f2.srt", "f3.srt", "f9.srt", "f10.srt", "f11.srt", "f20.srt"])        # « 2 » avant « 10 »
        self.assertEqual(page.evaluate("window.localeCompares"), 0)                                                              # un collateur créé une fois, pas un `localeCompare` (et son collateur) par comparaison

    def test_the_name_of_a_dropped_folder_is_not_judged_hidden(self):
        page = self.upload_page()
        page.evaluate(self.DROP, {"name": ".Archive", "children": [{"name": "a.srt", "text": "a"}]})
        self.assertEqual(self.dialog(page).locator(".lead").inner_text(), "Envoyer le dossier « .Archive » : 1 fichier (1 octets).")      # le dossier désigné par la personne n'est pas écarté
        self.confirm(page)
        self.folders(page, "done").wait_for()
        self.assertEqual(self.tree(), ["Archive/a.srt"])                                                                                 # (le serveur range « .Archive » sous un nom sans point)

    def test_a_backslash_in_a_dropped_folder_name_is_refused_on_that_file_and_in_a_file_name_it_keeps_the_last_part(self):
        page = self.upload_page()
        page.evaluate(self.DROP, {"name": "Film", "children": [{"name": "ok.srt", "text": "ok"}, {"name": "x\\y", "children": [{"name": "a.srt", "text": "a"}]}, {"name": "b\\c.srt", "text": "b"}]})
        self.confirm(page)
        self.folders(page, "error").wait_for()
        self.assertEqual(self.line(self.folders(page)), "2 / 3 fichiers · 4 octets · 1 en erreur")
        self.folders(page).locator(":scope > button[data-key^=files-]").click()
        failed = self.folders(page).locator(".sendfile[data-state=error]")
        self.assertEqual(failed.locator("b").inner_text(), "x\\y/a.srt")                              # le dossier au `\` : refusé, sur ce fichier seul
        self.assertIn("pas un séparateur de dossiers", failed.locator(".what > span").inner_text())
        self.assertEqual(self.tree(), ["Film/c.srt", "Film/ok.srt"])                                    # le nom à `\` garde sa dernière partie, comme le serveur le dit
        renamed = self.folders(page).locator(".sendfile[data-state=done]", has_text="c.srt")
        self.assertIn("tu l’avais appelé « b\\c.srt »", renamed.locator(".what > span").inner_text())

    def test_the_administrator_sees_the_subfolders_of_a_deleted_account_and_reaches_them(self):
        from hub import accounts
        lea = self.member("Léa")
        self.put("Léa", "Épisode.mkv", b"profond", mtime=1_700_000_000, dir="Été/Saison 1")
        self.put("Léa", "Bonus.mkv", b"bonus", mtime=1_699_000_000, dir="Été")
        accounts.delete(self.hub.db, lea["id"])
        page, rows = self.admin_inbox()
        self.assertEqual(rows.count(), 2)
        deep = rows.nth(0)
        self.assertEqual(deep.get_attribute("data-dir"), "Été/Saison 1")
        self.assertTrue(deep.locator(".what > span").inner_text().startswith("Léa (compte supprimé) · Été/Saison 1 · "), deep.locator(".what > span").inner_text())
        with page.expect_download() as info:
            deep.locator("a", has_text="Télécharger").click()
        self.assertEqual(Path(info.value.path()).read_bytes(), b"profond")
        deep.locator("button", has_text="Supprimer").click()
        self.assertIn("« Été/Saison 1/Épisode.mkv », envoyé par Léa", self.dialog(page).inner_text())
        page.locator(".menu .btn.danger").click()
        self.wait_for(lambda: rows.count() == 1)
        self.assertEqual(self.tree("Léa"), ["Été/Bonus.mkv"])
        self.assertFalse((self.box / "Léa" / "Été" / "Saison 1").exists())                              # le sous-dossier vidé a disparu, pas celui qui garde un fichier


def slow_down(page):
    """Un poste chargé, à volonté : `HUB_UI_SLOWDOWN=8` ralentit le navigateur d'autant, pour débusquer les attentes qui comptent sur le temps."""
    slowdown = float(os.environ.get("HUB_UI_SLOWDOWN", "1"))
    if slowdown > 1:
        page.context.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": slowdown})


class RequestsUiCase(unittest.TestCase):
    """Le serveur des tests de demandes (sans test à lui) : un serveur avec comptes (`admin` / `secret`, `alice` et `bob`) pour toute la classe ; « Saga DCEU » attend deux films (« Film intermédiaire », 1000, et « Wonder Woman », 297762),
    « Réal Demande » en a réalisé un qu'on n'a pas (« Absent Personne », 9500). Les demandes sont effacées entre deux tests.
    """
    PASSWORD = "motdepasse12"
    SAGA = "#/saga/films?g=Saga%20DCEU"
    PERSON = "#/person?n=R%C3%A9al%20Demande"

    @classmethod
    def setUpClass(cls):
        if not (sync_playwright and fixtures.FFMPEG):
            raise unittest.SkipTest("Playwright ou ffmpeg absent")
        from hub import accounts, missing
        cls.tmp = tempfile.mkdtemp()
        cls.run_ = Running(cls.tmp, password="secret")
        cls.hub = cls.run_.hub
        cls.base = f"http://127.0.0.1:{cls.run_.port}"
        cls.films = Path(cls.tmp) / "srv" / "Films"
        fixtures.write_mkv(cls.films / "Film Personne (2001)" / "Film Personne (2001).mkv",
                           fixtures.movie_blocks("Film Personne", "Un.", "2001-01-01", "movie/9101", "Drame", ["Réal Demande"], [], person_ids={"Réal Demande": 8300}))
        cls.rescan()
        now = int(time.time())
        missing.save(cls.hub.db, {"films": {"1000": {"title": "Film intermédiaire", "year": "2014", "date": "2014-01-01", "poster": ""},
                                            "297762": {"title": "Wonder Woman", "year": "2017", "date": "2017-05-31", "poster": ""}},
                                  "collections": {"Saga DCEU": {"id": 9000, "films": [49521, 1000, 209112, 297762], "at": now}}})
        cls.hub.db.kv_set("personinfo:8300", {"at": now, "films": [{"tmdb": 9500, "title": "Absent Personne", "year": "2005", "date": "2005-01-01", "role": "director", "poster": ""}]})
        cls.alice = accounts.create(cls.hub.db, "alice", cls.PASSWORD)
        cls.bob = accounts.create(cls.hub.db, "bob", cls.PASSWORD)
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def rescan(cls):
        cls.hub.jobs.scan(next(lib for lib in cls.hub.cfg.libraries if lib.id == "films"))
        cls.run_.wait_jobs()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.run_.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        from hub import accounts
        self.hub.db.execute("DELETE FROM request_users")
        self.hub.db.execute("DELETE FROM requests")
        for who in (self.alice, self.bob):
            accounts.set_can_request(self.hub.db, who["id"], True)
        self.errors = []
        self.pages = []

    def tearDown(self):
        for context in self.pages:
            context.close()
        self.hub.cfg.request_max = 20
        self.assertEqual(self.errors, [], "erreurs JavaScript")

    # --- Aides ---------------------------------------------------------------
    def session(self, name, lang=None, device=None, width=1280, headers=None):
        """Une page connectée en tant que `name` (l'administrateur se connecte avec `secret`). `headers` : envoyés avec chaque requête (`X-Forwarded-For` : le serveur croit la page venue d'ailleurs que du réseau local)."""
        context = self.browser.new_context(viewport={"width": width, "height": 900}, extra_http_headers=headers)
        self.pages.append(context)
        if lang:
            context.add_cookies([{"name": "hub_lang", "value": lang, "url": self.base}])
            context.add_init_script(f"localStorage.setItem('hub.lang', JSON.stringify('{lang}'))")
        if device:
            context.add_init_script(f"localStorage.setItem('hub.device', JSON.stringify('{device}'))")
        page = context.new_page()
        slow_down(page)
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" and "Failed to load resource" not in m.text else None)
        watch_requests(self, page)
        page.goto(self.base + "/login")
        page.fill("input[name=user]", name)
        page.fill("input[type=password]", "secret" if name == "admin" else self.PASSWORD)
        page.keyboard.press("Enter")
        page.wait_for_selector("#nav .link", state="attached")
        return page

    def token(self, name):
        req = urllib.request.Request(self.base + "/api/token", data=json.dumps({"user": name, "password": "secret" if name == "admin" else self.PASSWORD}).encode(), headers={"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req))["token"]

    def call(self, name, path, body=None):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None, headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.token(name)})
        return json.load(urllib.request.urlopen(req))

    def ask(self, name, tmdb, note=None):
        return self.call(name, "/api/requests", {"kind": "movie", "tmdb": tmdb, **({"note": note} if note else {})})

    def mine(self, name):
        return self.call(name, "/api/requests?mine=1")["requests"]

    def view(self, page, selector=""):
        return page.locator(f"#views > .view:visible {selector}".strip())

    def rows(self, page):
        return self.view(page, ".reqrow")

    def count_rows(self, page, n):
        page.wait_for_function("n => document.querySelectorAll('#views > .view:not([style*=\"none\"]) .reqrow').length === n", arg=n)

    def shown(self, page, hash):
        page.wait_for_function("h => { var c = window.Hub.current(); return !!c && c.hash === h && c.el.style.display !== 'none'; }", arg=hash)

    def open(self, page, hash):
        page.goto(self.base + "/" + hash)
        self.shown(page, hash)

    def card(self, page, title):
        """La case grisée du film `title` (saga ou personne), une fois la page dessinée."""
        card = page.locator("#views > .view:visible .card.wanted", has_text=title)
        card.wait_for()
        return card

    def sent(self, page):
        """Attend la réponse à `POST /api/requests` déclenchée dans le bloc `with`."""
        return page.expect_response(lambda r: r.url.endswith("/api/requests") and r.request.method == "POST")

    def dialog(self, page):
        return page.locator(".veil .menu")

    def escape_the_dialog(self, page):
        """Échap quitte d'abord le champ (déjà fait par l'appelant), puis ferme la fenêtre. Si la page, dessous, finit un chargement entre les deux, `H.focus.first()` rend le focus au champ : le deuxième Échap ne fait alors que le quitter encore. On appuie donc jusqu'à la fermeture, au lieu de compter les Échap."""
        for _ in range(3):
            page.keyboard.press("Escape")
            try:
                expect(self.dialog(page)).to_be_hidden(timeout=3000)
                return
            except AssertionError:
                continue
        expect(self.dialog(page)).to_be_hidden()

    def title_link(self, row):
        """Le lien du titre d'une ligne (demande ou résultat de recherche)."""
        return row.locator("b a")

    def assert_tmdb_link(self, link, title, address):
        """`link` mène à la fiche TMDB `address` dans un nouvel onglet, sans lien avec cette page, et dit où il va."""
        expect(link).to_have_text(title)
        expect(link).to_have_attribute("href", address)
        expect(link).to_have_attribute("target", "_blank")
        self.assertIn("noopener", link.get_attribute("rel").split())
        expect(link).to_have_attribute("aria-label", f"Ouvrir « {title} » sur TMDB (nouvel onglet)")

    def assert_opens_in_a_new_tab(self, page, link, address):
        """Un clic sur `link` ouvre `address` dans un autre onglet (TMDB simulé) ; la page reste où elle est, sans fenêtre ouverte."""
        page.context.route("https://www.themoviedb.org/**", lambda route: route.fulfill(status=200, content_type="text/html", body="<title>TMDB</title>"))
        here = page.url
        with page.context.expect_page() as opened:
            link.click()
        expect(opened.value).to_have_url(address)
        opened.value.close()
        self.assertEqual(page.url, here)
        expect(self.dialog(page)).to_have_count(0)

    def focused_key(self, page, key):
        page.wait_for_function("k => document.activeElement && document.activeElement.getAttribute('data-key') === k", arg=key)

    def key(self, page):
        return page.evaluate("document.activeElement && document.activeElement.getAttribute('data-key')")


class TestOpenInVlcWithAccounts(RequestsUiCase):
    """Avec des comptes : l'adresse du .m3u8 porte un jeton VLC qui ouvre ce fichier ; sans le droit de lire, ni bouton ni entrée de menu."""

    def film(self):
        item = next(i for i in self.call("admin", "/api/library/films")["items"] if i["title"] == "Inception")
        return item["id"], self.call("admin", "/api/item/" + item["id"])["entries"][0]["id"]

    def downloaded(self, page, click):
        with page.expect_download() as info:
            click()
        return Path(info.value.path()).read_bytes().decode("utf-8").splitlines()

    def close_films_to_play(self, who):
        from hub import accounts
        ids = [lib.id for lib in self.hub.cfg.libraries]
        accounts.set_rights(self.hub.db, who["id"], set(ids), {i: {"view": True, "play": i != "films", "download": True} for i in ids})
        self.addCleanup(lambda: accounts.set_rights(self.hub.db, who["id"], set(ids), {i: {"view": True, "play": True, "download": True} for i in ids}))

    def test_the_address_carries_a_vlc_token_that_opens_that_file_only(self):
        item, entry = self.film()
        page = self.session("admin")
        self.open(page, "#/i/" + item)
        page.locator("#views > .view:visible .actions .btn.primary").wait_for()
        lines = self.downloaded(page, page.locator("#views > .view:visible .actions .btn", has_text="Ouvrir dans VLC").click)
        self.assertEqual(len(lines), 3, lines)
        found = re.fullmatch(re.escape(f"{self.base}/media/{entry}/file?token=") + r"\w+\.%s\.\d+\.[0-9a-f]{64}" % entry, lines[2])
        self.assertIsNotNone(found, lines[2])
        reply = urllib.request.urlopen(urllib.request.Request(lines[2], headers={"Range": "bytes=0-9"}))
        self.assertEqual(reply.status, 206)                                         # VLC lit le fichier avec ce seul jeton, sans cookie

    def test_without_the_right_to_play_there_is_no_button_and_no_menu_entry(self):
        self.close_films_to_play(self.alice)
        page = self.session("alice")
        item, _ = self.film()
        self.open(page, "#/i/" + item)
        page.locator("#views > .view:visible .actions .btn", has_text="Marquer comme vu").wait_for()
        expect(page.locator("#views > .view:visible .actions .btn", has_text="Ouvrir dans VLC")).to_have_count(0)
        dark = next(i for i in self.call("admin", "/api/library/series")["items"] if i["title"] == "Dark")["id"]
        self.open(page, "#/i/" + dark)                                              # les séries restent lisibles pour ce compte
        page.locator("#views > .view:visible .actions .btn", has_text="Ouvrir dans VLC").wait_for()
        page.locator("#views > .view:visible .epmore").first.click()
        page.locator(".menu .opt", has_text="Ouvrir dans VLC").wait_for()


class TestDiscordRightInTheUi(RequestsUiCase):
    """Le droit « Discord » : sa ligne dans la fenêtre des droits (seulement si le bot est configuré), et les boutons qui disparaissent pour le compte qui ne l'a plus. Aucun bot n'est appelé."""

    def setUp(self):
        super().setUp()
        from hub import accounts
        accounts.set_can_discord(self.hub.db, self.bob["id"], True)
        self.configure("http://127.0.0.1:9")
        self.addCleanup(self.configure, "")

    def configure(self, url):
        self.hub.cfg.discord_url, self.hub.cfg.discord_token = url, "jeton"

    def rights_box(self, page):
        page.goto(self.base + "/#/admin?tab=comptes")
        page.locator(f'[data-key="rights-{self.bob["id"]}"]').click()
        box = page.locator(".menu.rightsbox")
        box.wait_for()
        return box

    def discord_button(self, page):
        page.goto(self.base + "/#/l/musique")
        page.locator(".view:not([hidden]) .tools .btn", has_text="Playlists").wait_for()
        return page.locator(".view:not([hidden]) .tools .btn", has_text="Discord")

    def test_the_right_taken_back_in_the_box_hides_the_buttons_of_the_account(self):
        self.assertEqual(self.discord_button(self.session("bob")).count(), 1)
        page = self.session("admin")
        box = self.rights_box(page)
        row = box.locator(".rrow[data-discord-right]")
        self.assertEqual(row.locator("b").inner_text(), "Discord")
        self.assertEqual(row.locator('[data-key="r-discord-yes"]').get_attribute("aria-pressed"), "true")
        row.locator('[data-key="r-discord-no"]').click()
        box.locator(".btn", has_text="Enregistrer").click()
        page.locator(f'[data-user="{self.bob["id"]}"] [data-rights]', has_text="Discord : non").wait_for()
        self.assertEqual(self.rights_box(page).locator('[data-key="r-discord-no"]').get_attribute("aria-pressed"), "true")
        self.assertEqual(self.discord_button(self.session("bob")).count(), 0)

    def test_its_buttons_line_up_with_the_other_rights_and_the_remote_hint_stays_under_its_row(self):
        page = self.session("admin")
        for width in (1920, 390):
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": 1000})
                box = self.rights_box(page)
                rows = box.locator(".rrow:not([data-lib])")
                self.assertEqual(rows.count(), 4)
                spots = rows.evaluate_all("rows => rows.map(r => [].map.call(r.querySelectorAll('.chip'), c => { var b = c.getBoundingClientRect(); return [Math.round(b.left), Math.round(b.width)]; }))")
                self.assertEqual(spots, [spots[0]] * 4)
                self.assertTrue(rows.evaluate_all("rows => rows.every(r => r.querySelector('.chip').getBoundingClientRect().top < r.querySelector('b').getBoundingClientRect().bottom)"))          # le nom et ses boutons sur une seule ligne
                self.assertEqual(box.locator(".rrow[data-remote-right] + [data-remote-hint]").count(), 1)
                self.assertTrue(box.evaluate("b => b.scrollWidth <= b.clientWidth"))
                box.locator(".btn", has_text="Annuler").click()

    def test_a_failed_save_of_the_right_is_said(self):
        page = self.session("admin")
        page.route(re.compile("/api/user/.*/discord$"), lambda route: route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "base verrouillée"})))
        box = self.rights_box(page)
        box.locator('[data-key="r-discord-no"]').click()
        box.locator(".btn", has_text="Enregistrer").click()
        expect(box.locator(".formerr")).to_contain_text("« Discord » n’a pas été enregistré : base verrouillée")

    def test_without_a_bot_the_box_does_not_mention_it(self):
        self.configure("")
        page = self.session("admin")
        box = self.rights_box(page)
        self.assertEqual(box.locator(".rrow[data-discord-right]").count(), 0)
        self.assertNotIn("Discord", page.locator(f'[data-user="{self.bob["id"]}"]').inner_text())


class TestRemoteDownloadInTheUi(RequestsUiCase):
    """« Télécharger à distance » : la case de la fenêtre des droits d'un compte, et ce que l'interface fait quand la connexion ne vient pas du réseau local.
    Le serveur est réel : une page qui envoie `X-Forwarded-For` y passe pour une connexion venue d'Internet (voir tests/test_remote.py). `bob` retrouve le droit au début de chaque test."""
    AWAY = {"X-Forwarded-For": "8.8.8.8"}
    REFUSED = "téléchargement non autorisé à distance"

    def setUp(self):
        super().setUp()
        from hub import accounts
        accounts.set_remote_download(self.hub.db, self.bob["id"], True)

    def item(self, lib, title):
        return next(i for i in self.call("admin", f"/api/library/{lib}")["items"] if i["title"] == title)["id"]

    def remote_right(self, name):
        return next(u for u in self.call("admin", "/api/users")["users"] if u["name"] == name)["remote_download"]

    def rights_box(self, page, who):
        page.goto(self.base + "/#/admin?tab=comptes")
        page.locator(f'[data-key="rights-{who["id"]}"]').click()
        box = page.locator(".menu.rightsbox")
        box.wait_for()
        return box

    def withdraw(self):
        from hub import accounts
        accounts.set_remote_download(self.hub.db, self.bob["id"], False)

    def toasts(self, page):
        """Les messages que la page affiche en toast à partir d'ici (relevés à chaque appel de `Hub.toast`)."""
        page.evaluate("() => { window.shown = []; var t = Hub.toast; Hub.toast = function (m) { window.shown.push(m); return t.apply(this, arguments); }; }")
        return lambda: page.evaluate("window.shown")

    # --- La case ---------------------------------------------------------------
    def test_the_right_is_set_in_the_rights_box_and_read_again_when_reopened(self):
        page = self.session("admin")
        box = self.rights_box(page, self.bob)
        line = page.locator(f'[data-user="{self.bob["id"]}"]')
        row = box.locator(".rrow[data-remote-right]")
        self.assertEqual(row.locator("b").inner_text(), "Télécharger à distance")
        hint = box.locator("[data-remote-hint]").inner_text()
        self.assertIn("ts.net", hint)
        self.assertIn("à la maison", hint)
        self.assertIn("copie", hint)                                                                                       # le droit n'empêche pas de copier ce qui se lit
        self.assertIn("« Lecture »", hint)                                                                                  # le nom du droit, tel que la fenêtre l'affiche
        self.assertIn("Lecture", box.inner_text())
        yes, no = row.locator('[data-key="r-remote-yes"]'), row.locator('[data-key="r-remote-no"]')
        self.assertEqual((yes.inner_text().strip("✓ \n"), no.inner_text().strip("✓ \n")), ("Oui", "Non"))
        self.assertEqual((yes.get_attribute("aria-pressed"), no.get_attribute("aria-pressed")), ("true", "false"))        # un compte l'a par défaut
        self.assertTrue(yes.evaluate("e => e.classList.contains('f')") and no.evaluate("e => e.classList.contains('f')"))       # atteignables à la télécommande
        no.click()
        self.assertTrue(self.remote_right("bob"))                                                                         # rien n'est écrit avant « Enregistrer »
        with page.expect_response(lambda r: r.url.endswith("/remote_download")):
            box.locator(".btn", has_text="Enregistrer").click()
        line.locator("[data-rights]", has_text="Télécharger à distance : non").wait_for()
        self.assertFalse(self.remote_right("bob"))
        box = self.rights_box(page, self.bob)
        self.assertEqual(box.locator('[data-key="r-remote-no"]').get_attribute("aria-pressed"), "true")                   # relue à la réouverture
        box.locator('[data-key="r-remote-yes"]').click()
        box.locator(".btn", has_text="Enregistrer").click()
        line.locator("[data-rights]", has_text="Télécharger à distance : oui").wait_for()
        self.assertTrue(self.remote_right("bob"))

    def test_an_administrator_has_no_box_for_it_and_always_downloads(self):
        page = self.session("admin")
        page.goto(self.base + "/#/admin?tab=comptes")
        line = page.locator("[data-user]", has=page.locator("[data-upload]"))
        line.wait_for()
        self.assertIn("Télécharger à distance : toujours", line.locator("[data-upload]").inner_text())
        self.assertEqual(line.locator('[data-key^="rights-"]').count(), 0)

    def test_a_failed_save_of_the_right_is_said_and_the_rest_stays_saved(self):
        page = self.session("admin")
        page.route("**/remote_download", lambda route: route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "base verrouillée"})))
        box = self.rights_box(page, self.bob)
        box.locator('[data-key="r-remote-no"]').click()
        box.locator('[data-key="r-request-no"]').click()
        box.locator(".btn", has_text="Enregistrer").click()
        expect(box.locator(".formerr")).to_contain_text("« Télécharger à distance » n’a pas été enregistré : base verrouillée")
        expect(box.locator(".formerr")).to_contain_text("Le reste est enregistré.")
        self.assertTrue(self.remote_right("bob"))
        self.assertFalse(next(u for u in self.call("admin", "/api/users")["users"] if u["name"] == "bob")["can_request"])

    # --- Les boutons Télécharger ---------------------------------------------------
    def assert_no_download_anywhere(self, page):
        """La fiche d'un film, le menu de sa carte, la fiche d'une série (la saison) et le menu d'un épisode, la fiche d'un album : aucun « Télécharger »."""
        film, dark, album = self.item("films", "Inception"), self.item("series", "Dark"), self.item("musique", "Discovery")
        actions = "#views > .view:visible .actions .btn"
        self.open(page, "#/i/" + film)
        page.locator(actions, has_text="Signaler un problème").wait_for()
        self.assertEqual(page.locator(actions, has_text="Télécharger").count(), 0)
        self.open(page, "#/l/films")
        page.locator(f'#views > .view:visible .card[data-key="{film}"] .qbtn').click()
        page.locator(".menu .opt", has_text="Signaler un problème").wait_for()
        self.assertEqual(page.locator(".menu .opt", has_text="Télécharger").count(), 0)
        page.keyboard.press("Escape")
        self.open(page, "#/i/" + dark)
        page.locator(actions, has_text="Signaler un problème").wait_for()
        self.assertEqual(page.locator(actions, has_text="Télécharger").count(), 0)
        page.locator("#views > .view:visible .epmore").first.click()
        page.locator(".menu .opt", has_text="Signaler un problème").wait_for()
        self.assertEqual(page.locator(".menu .opt", has_text="Télécharger").count(), 0)
        page.keyboard.press("Escape")
        self.open(page, "#/i/" + album)
        page.locator("#views > .view:visible .actions .btn.primary").wait_for()
        self.assertEqual(page.locator(actions, has_text="Télécharger").count(), 0)

    def test_away_from_home_without_the_right_there_is_no_download_button(self):
        self.withdraw()
        self.assert_no_download_anywhere(self.session("bob", headers=self.AWAY))

    def test_at_home_without_the_right_the_download_stays(self):
        self.withdraw()
        page = self.session("bob")
        self.open(page, "#/i/" + self.item("films", "Inception"))
        page.locator("#views > .view:visible .actions .btn", has_text="Télécharger").wait_for()

    def test_away_from_home_with_the_right_the_download_stays(self):
        page = self.session("bob", headers=self.AWAY)
        self.open(page, "#/i/" + self.item("films", "Inception"))
        page.locator("#views > .view:visible .actions .btn", has_text="Télécharger").wait_for()

    # --- Un refus malgré tout ------------------------------------------------------
    def test_a_refusal_after_the_right_is_withdrawn_is_a_toast_and_no_broken_screen(self):
        page = self.session("bob", headers=self.AWAY)
        self.open(page, "#/i/" + self.item("films", "Inception"))
        button = page.locator("#views > .view:visible .actions .btn", has_text="Télécharger")
        button.wait_for()                                                                                                 # la page a été chargée quand le droit existait
        shown = self.toasts(page)
        self.withdraw()
        button.click()
        expect(page.locator("#toast")).to_have_text(self.REFUSED)
        self.assertEqual([m for m in shown() if "non autorisé" in m], [self.REFUSED])
        expect(page.locator("#dlbar")).to_be_hidden()
        self.assertIn("/#/i/", page.url)                                                                                  # la page n'a pas été remplacée par la réponse JSON
        page.locator("#views > .view:visible .actions .btn", has_text="Signaler un problème").wait_for()

    def test_a_refused_season_stops_at_the_first_file_with_one_message(self):
        page = self.session("bob", headers=self.AWAY)
        self.open(page, "#/i/" + self.item("series", "Dark"))
        button = page.locator("#views > .view:visible .actions .btn", has_text="Télécharger")
        button.wait_for()
        shown = self.toasts(page)
        self.withdraw()
        button.click()
        page.locator(".menu .opt", has_text="Toute la série").click()
        expect(page.locator("#toast")).to_have_text(self.REFUSED)
        expect(page.locator("#dlbar")).to_be_hidden()
        page.wait_for_function("() => !Object.keys(localStorage).some(function (k) { return k.indexOf('hub.dlq.') === 0 && !/\\.lock$/.test(k); })")        # la file est vidée, pas en pause
        page.wait_for_timeout(3500)                                                                                       # rien ne revient ensuite : ni deuxième message, ni file relancée
        self.assertEqual([m for m in shown() if "non autorisé" in m], [self.REFUSED])
        expect(page.locator("#dlbar")).to_be_hidden()

    def test_the_refusal_is_in_english_in_english(self):
        page = self.session("bob", lang="en", headers=self.AWAY)
        self.open(page, "#/i/" + self.item("films", "Inception"))
        button = page.locator("#views > .view:visible .actions .btn", has_text="Download")
        button.wait_for()
        self.withdraw()
        button.click()
        expect(page.locator("#toast")).to_have_text("download not allowed away from home")


class TestRequestsInTheUi(RequestsUiCase):
    """Les demandes de films dans le navigateur : demander depuis la case grisée d'une saga ou d'une personne, rejoindre, retirer, « Mes demandes », le rayon de l'accueil, l'onglet de l'administrateur et le droit « Peut demander »."""

    # --- Demander -------------------------------------------------------------
    def test_a_missing_film_of_a_saga_is_requested_with_a_message_and_the_card_follows(self):
        page = self.session("alice")
        self.open(page, self.SAGA)
        card = self.card(page, "Film intermédiaire")
        self.assertTrue(card.evaluate("e => e.classList.contains('f')"))                                    # atteignable à la télécommande
        self.assertEqual(card.locator(".rqbtn").inner_text().strip(), "Demander")
        card.focus()
        page.keyboard.press("Enter")
        box = self.dialog(page)
        box.wait_for()
        self.assertTrue(box.evaluate("e => e.classList.contains('form')"))                                  # la famille « form » de docs/popups.md
        self.assertEqual(box.locator("h3").inner_text(), "Demander « Film intermédiaire »")
        field = box.locator("input")
        self.assertEqual(field.get_attribute("maxlength"), "200")
        field.fill("Pour   dimanche <b>soir</b>")
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.status, 201)
        box.wait_for(state="detached")
        card.locator(".rqbtn", has_text="Demandé").wait_for()                                               # la case suit, sans recharger la page
        page.wait_for_function("document.activeElement && document.activeElement.getAttribute('data-key') === 'req-1000'")      # le focus reste sur la case
        self.assertEqual([(r["tmdb"], r["note"], r["title"], r["status"]) for r in self.mine("alice")], [(1000, "Pour dimanche <b>soir</b>", "Film intermédiaire", "pending")])
        self.assertEqual(self.card(page, "Wonder Woman").locator(".rqbtn").inner_text().strip(), "Demander")      # l'autre film n'a pas bougé

    def test_a_missing_film_of_a_person_is_requested_without_a_message(self):
        page = self.session("alice")
        self.open(page, self.PERSON)
        card = self.card(page, "Absent Personne")
        self.assertEqual(card.locator(".s").inner_text(), "2005 · Réalisateur")
        card.click()
        with self.sent(page) as info:
            self.dialog(page).locator(".btn.primary").click()
        self.assertEqual(info.value.status, 201)
        card.locator(".rqbtn", has_text="Demandé").wait_for()
        self.assertEqual([(r["tmdb"], r["note"]) for r in self.mine("alice")], [(9500, "")])

    def test_the_remote_reaches_the_card_opens_the_window_and_back_closes_it(self):
        page = self.session("alice", device="tv")
        self.open(page, self.SAGA)
        self.card(page, "Film intermédiaire")
        self.view(page, ".sagaall .card.f:not(.wanted)").first.focus()                                       # Man of Steel, premier de la saga
        page.keyboard.press("ArrowRight")
        self.assertEqual(self.key(page), "req-1000")
        page.keyboard.press("Enter")
        self.dialog(page).wait_for()
        page.wait_for_function("document.activeElement && document.activeElement.tagName === 'INPUT'")          # le message, prêt à être tapé
        page.keyboard.press("Escape")                                                                        # Échap quitte d'abord le champ (comme partout), puis ferme la fenêtre
        page.wait_for_function("document.activeElement && document.activeElement.tagName !== 'INPUT'")
        expect(self.dialog(page)).to_be_visible()                                                            # le premier Échap n'a fait que quitter le champ
        self.escape_the_dialog(page)                                                         # rien n'est demandé
        page.wait_for_function("document.activeElement && document.activeElement.getAttribute('data-key') === 'req-1000'")
        self.assertEqual(self.mine("alice"), [])

    def test_joining_a_request_of_another_account_never_shows_who_made_it(self):
        self.ask("bob", 1000, "Le message de Bob")
        page = self.session("alice")
        self.open(page, self.SAGA)
        card = self.card(page, "Film intermédiaire")
        self.assertEqual(card.locator(".rqstate").inner_text(), "Déjà demandé")
        self.assertEqual(card.locator(".rqbtn").inner_text().strip(), "Demander aussi")
        self.assertNotIn("bob", page.locator("body").inner_text().lower())
        self.assertNotIn("Le message de Bob", page.content())
        card.click()
        with self.sent(page) as info:
            self.dialog(page).locator(".btn.primary").click()
        self.assertEqual(info.value.status, 200)                                                            # rejointe, pas créée
        card.locator(".rqbtn", has_text="Demandé").wait_for()
        self.assertEqual(card.locator(".rqstate").count(), 0)
        self.open(page, "#/requests")
        self.rows(page).first.wait_for()
        self.assertNotIn("bob", self.view(page).inner_text().lower())
        self.assertNotIn("Le message de Bob", page.content())

    def test_withdrawing_from_the_card_asks_first_and_cancel_keeps_the_request(self):
        rid = self.ask("alice", 1000)["id"]
        page = self.session("alice")
        self.open(page, self.SAGA)
        card = self.card(page, "Film intermédiaire")
        self.assertEqual(card.locator(".rqbtn").inner_text().strip(), "Demandé")
        card.focus()
        page.keyboard.press("Enter")
        box = self.dialog(page)
        box.wait_for()
        self.assertTrue(box.evaluate("e => e.classList.contains('confirm')"))
        self.assertEqual(box.locator("h3").inner_text(), "Retirer ta demande ?")
        page.wait_for_function("document.activeElement && document.activeElement.textContent.trim() === 'Annuler'")      # Entrée ne retire rien
        page.keyboard.press("Enter")
        box.wait_for(state="detached")
        self.assertEqual(len(self.mine("alice")), 1)
        listed = []
        page.on("request", lambda r: listed.append(r.url) if "mine=1" in r.url else None)
        card.click()
        with page.expect_response(lambda r: r.url.endswith(f"/api/requests/{rid}/delete")):
            self.dialog(page).locator(".btn.danger").click()
        card.locator(".rqbtn", has_text="Demander").wait_for()
        self.assertEqual(self.mine("alice"), [])
        self.assertEqual(listed, [])                                                                        # l'`id` de la case suffit : « Mes demandes » n'est pas relue

    def test_the_ceiling_is_said_in_the_window_and_the_card_does_not_change(self):
        self.hub.cfg.request_max = 1
        self.ask("alice", 9500)
        page = self.session("alice")
        self.open(page, self.SAGA)
        card = self.card(page, "Film intermédiaire")
        card.click()
        box = self.dialog(page)
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.status, 409)
        box.locator(".formerr", has_text="trop de demandes en attente (1)").wait_for()
        self.assertEqual(box.count(), 1)                                                                    # la fenêtre reste ouverte
        box.locator(".btn", has_text="Annuler").click()
        box.wait_for(state="detached")
        self.assertEqual(card.locator(".rqbtn").inner_text().strip(), "Demander")

    def test_a_film_already_in_the_library_offers_to_open_it(self):
        inception = next(i for i in self.call("alice", "/api/library/films")["items"] if i["title"] == "Inception")["id"]
        page = self.session("alice")
        page.route("**/api/requests", lambda route: route.fulfill(status=409, content_type="application/json", body=json.dumps({"error": "déjà dans la médiathèque", "item": inception})) if route.request.method == "POST" else route.continue_())
        self.open(page, self.SAGA)
        card = self.card(page, "Film intermédiaire")
        card.click()
        box = self.dialog(page)
        box.locator(".btn.primary").click()
        box.locator(".formerr", has_text="déjà dans la médiathèque").wait_for()
        self.assertEqual(card.locator(".rqbtn").inner_text().strip(), "Demander")
        box.locator("[data-key=req-open]").click()
        self.shown(page, "#/i/" + inception)
        self.assertEqual(self.dialog(page).count(), 0)

    def test_a_declined_request_is_shown_without_action(self):
        rid = self.ask("alice", 1000)["id"]
        self.call("admin", f"/api/requests/{rid}/status", {"status": "declined", "reason": "Introuvable"})
        page = self.session("alice")
        self.open(page, self.SAGA)
        card = self.card(page, "Film intermédiaire")
        self.assertEqual(card.locator(".rqstate").inner_text(), "Refusé")
        self.assertEqual(card.locator(".rqbtn").count(), 0)
        self.assertFalse(card.evaluate("e => e.classList.contains('f') || e.hasAttribute('tabindex')"))     # rien à faire : pas dans la navigation

    def test_without_the_right_the_card_stays_out_of_reach(self):
        from hub import accounts
        accounts.set_can_request(self.hub.db, self.bob["id"], False)
        page = self.session("bob")
        self.open(page, self.SAGA)
        card = self.card(page, "Film intermédiaire")
        self.assertEqual(self.view(page, ".card.wanted.f").count(), 0)
        self.assertEqual(self.view(page, ".card.wanted [data-key], .card.wanted[tabindex], .card.wanted .rq").count(), 0)
        card.click()
        self.assertEqual(self.dialog(page).count(), 0)

    # --- Mes demandes ------------------------------------------------------------
    def test_my_requests_lists_states_reasons_and_messages_and_withdraws(self):
        self.ask("alice", 1000, "Pour les enfants")
        rid = self.ask("alice", 9500)["id"]
        self.call("admin", f"/api/requests/{rid}/status", {"status": "declined", "reason": "Pas en <i>France</i>"})
        page = self.session("alice")
        self.open(page, "#/settings?tab=compte")
        link = self.view(page, "[data-key=my-requests]")
        self.assertTrue(link.evaluate("e => e.classList.contains('f')"))
        link.click()
        self.shown(page, "#/requests")
        rows = self.rows(page)
        rows.first.wait_for()
        self.assertEqual(self.view(page, "h1").inner_text(), "Mes demandes")
        self.assertEqual(rows.count(), 2)
        declined, pending = rows.filter(has_text="Absent Personne"), rows.filter(has_text="Film intermédiaire")
        self.assertIn("Refusé", declined.inner_text())
        self.assertIn("Pas en <i>France</i>", declined.inner_text())                                       # le motif est du texte, pas du HTML
        self.assertEqual(declined.locator("i").count(), 0)
        self.assertIn("En attente", pending.inner_text())
        self.assertIn("2014", pending.inner_text())
        self.assertIn("Pour les enfants", pending.inner_text())
        pending.locator("button", has_text="Retirer").click()
        box = self.dialog(page)
        self.assertTrue(box.evaluate("e => e.classList.contains('confirm')"))
        box.locator(".btn.danger").click()
        self.count_rows(page, 1)
        self.assertEqual([r["tmdb"] for r in self.mine("alice")], [9500])
        declined.locator("button", has_text="Retirer").click()
        self.dialog(page).locator(".btn.danger").click()
        self.view(page, ".reqempty").wait_for()                                                            # l'état vide est expliqué
        self.assertIn("case grisée", self.view(page, ".reqempty").inner_text())
        page.keyboard.press("Escape")                                                                       # Retour remonte aux paramètres
        self.shown(page, "#/settings?tab=compte")

    def test_an_added_request_the_account_cannot_open_says_to_ask_the_administrator(self):
        """Ajoutée, mais sans élément que le compte voit (une bibliothèque qui lui est cachée, ou marquée ajoutée avant le scan) : la ligne le dit, sans dire où, au lieu de rester muette."""
        rid = self.ask("alice", 297762)["id"]
        self.call("admin", f"/api/requests/{rid}/status", {"status": "added"})
        self.ask("alice", 9500)
        page = self.session("alice")
        page.goto(self.base + "/#/requests")
        self.count_rows(page, 2)
        added, pending = self.rows(page).filter(has_text="Wonder Woman"), self.rows(page).filter(has_text="Absent Personne")
        self.assertEqual(added.locator(".rqhint").inner_text(), "Pas encore visible pour toi : demande à l’administrateur où le trouver.")
        self.assertEqual(added.locator("a:not([data-aside])").count(), 0)                                   # rien à ouvrir (le titre mène seulement à TMDB)
        self.assertEqual(pending.locator(".rqhint").count(), 0)
        english = self.session("alice", lang="en")
        english.goto(self.base + "/#/requests")
        self.count_rows(english, 2)
        self.assertEqual(self.rows(english).locator(".rqhint").inner_text(), "Not visible to you yet: ask the administrator where to find it.")

    # --- L'accueil ---------------------------------------------------------------
    def test_an_arrived_request_is_on_the_home_until_it_is_opened(self):
        self.ask("alice", 1000)
        arrived = self.films / "Film intermédiaire (2014)" / "Film intermédiaire (2014).mkv"
        fixtures.write_mkv(arrived, fixtures.movie_blocks("Film intermédiaire", "Arrivé.", "2014-01-01", "movie/1000", "Drame"))
        self.addCleanup(self.rescan)
        self.addCleanup(shutil.rmtree, arrived.parent, True)
        self.rescan()
        page = self.session("alice")
        shelf = self.view(page, ".shelf.ready")
        shelf.wait_for()
        self.assertEqual(shelf.locator("h2").inner_text(), "Tes demandes sont arrivées")
        card = shelf.locator(".card")
        self.assertEqual(card.locator(".t").inner_text(), "Film intermédiaire")
        self.assertTrue(card.evaluate("e => e.classList.contains('f')"))
        with page.expect_response(lambda r: r.url.endswith("/ack")):
            card.click()
        page.wait_for_function("location.hash.indexOf('#/i/') === 0")
        self.assertTrue(self.mine("alice")[0]["ack"])
        page.go_back()
        self.shown(page, "#/")
        page.wait_for_function("!document.querySelector('#views > .view:not([style*=\"none\"]) .shelf.ready')")
        self.view(page, ".shelf").first.wait_for()                                                         # les autres rayons restent
        self.open(page, "#/requests")
        self.rows(page).locator("a", has_text="Ouvrir").wait_for()                                          # « Mes demandes » mène à l'élément arrivé

    def test_the_arrived_shelf_is_hidden_in_the_settings_and_the_home_is_never_bare(self):
        self.ask("alice", 1000)
        arrived = self.films / "Film intermédiaire (2014)" / "Film intermédiaire (2014).mkv"
        fixtures.write_mkv(arrived, fixtures.movie_blocks("Film intermédiaire", "Arrivé.", "2014-01-01", "movie/1000", "Drame"))
        self.addCleanup(self.rescan)
        self.addCleanup(shutil.rmtree, arrived.parent, True)
        self.addCleanup(lambda: self.call("alice", "/api/me/settings", {"home_latest": "show", "home_unseen": "show", "home_requests": "show"}))
        self.rescan()
        page = self.session("alice")
        self.view(page, ".shelf.ready").wait_for()
        self.open(page, "#/settings?tab=preferences")
        line = self.view(page, ".panel .line").filter(has=page.locator("b", has_text=re.compile("^Tes demandes sont arrivées$")))
        self.assertIn("Sur la page d’accueil : Affiché", line.inner_text())
        line.locator("button", has_text="Changer").click()
        page.locator(".menu .opt .lbl", has_text="Masqué").click()
        line.filter(has_text="Masqué").wait_for()
        self.assertEqual(self.call("alice", "/api/me/settings")["settings"]["home_requests"], "hide")
        self.open(page, "#/")
        self.view(page, ".shelf").first.wait_for()                                                         # les autres rayons restent
        self.assertEqual(self.view(page, ".shelf.ready").count(), 0)
        self.assertFalse(self.mine("alice")[0]["ack"])                                                      # caché n'est pas vu : il reviendra
        self.call("alice", "/api/me/settings", {"home_latest": "hide", "home_unseen": "hide"})            # plus aucun rayon : les bibliothèques, pas une page nue
        page.reload()
        self.view(page, ".libtiles .libtile").first.wait_for()
        self.assertEqual(self.view(page, ".shelf.ready").count(), 0)
        self.call("alice", "/api/me/settings", {"home_requests": "show"})                                  # remontré : seul ce rayon, sans les tuiles
        page.reload()
        self.view(page, ".shelf.ready .card").wait_for()
        self.assertEqual(self.view(page, ".libtiles").count(), 0)

    def test_without_an_arrival_the_home_keeps_its_own_shelves(self):
        page = self.session("bob")
        self.view(page, ".shelf").first.wait_for()
        self.assertEqual(self.view(page, ".shelf.ready").count(), 0)

    # --- L'administrateur ----------------------------------------------------------
    def test_the_administrator_lists_marks_declines_and_deletes_and_the_counter_follows(self):
        self.ask("alice", 1000, "Alice le veut")
        self.ask("bob", 1000, "Bob aussi")
        self.ask("alice", 9500)
        page = self.session("admin")
        gear = page.locator("#nav [data-nav='#/admin'] .pend")
        gear.wait_for()
        self.assertEqual(gear.inner_text(), "2")
        self.open(page, "#/admin?tab=demandes")
        rows = self.rows(page)
        rows.first.wait_for()
        self.assertTrue(self.view(page, ".tabs .tab[aria-selected=true]").inner_text().startswith("Demandes"))
        both = rows.filter(has_text="Film intermédiaire")
        self.assertIn("2 demandeurs", both.inner_text())
        self.assertIn("alice", both.inner_text())
        self.assertIn("Bob aussi", both.inner_text())
        self.assertIn("En attente", both.inner_text())
        both.locator("button", has_text="Marquer ajouté").click()
        both.locator(".rqstatus", has_text="Ajouté").wait_for()
        page.wait_for_function("(() => { var c = document.querySelector(\"#nav [data-nav='#/admin'] .pend\"); return !!c && c.textContent === '1'; })()")
        one = rows.filter(has_text="Absent Personne")
        one.locator("button", has_text="Refuser").click()
        box = self.dialog(page)
        self.assertTrue(box.evaluate("e => e.classList.contains('form')"))
        box.locator("input").fill("Pas disponible")
        box.locator(".btn.primary").click()
        one.locator(".rqstatus", has_text="Refusé").wait_for()
        self.assertIn("Pas disponible", one.inner_text())
        page.locator("#nav [data-nav='#/admin'] .pend").wait_for(state="detached")
        self.view(page, "[data-key=rf-declined]").click()                                                  # le filtre « Refusées »
        self.count_rows(page, 1)
        self.view(page, "[data-key=rf-all]").click()
        self.count_rows(page, 2)
        rows.filter(has_text="Absent Personne").locator("button", has_text="Remettre en attente").click()
        rows.filter(has_text="Absent Personne").locator(".rqstatus", has_text="En attente").wait_for()
        rows.filter(has_text="Film intermédiaire").locator("button", has_text="Supprimer").click()
        box = self.dialog(page)
        self.assertTrue(box.evaluate("e => e.classList.contains('confirm')"))
        box.locator(".btn.danger").click()
        self.count_rows(page, 1)
        self.assertEqual([(r["tmdb"], r["status"]) for r in self.call("admin", "/api/requests")["requests"]], [(9500, "pending")])

    def arrive(self, title, tmdb):
        """Le film `title` (TMDB `tmdb`) arrive dans la médiathèque ; il en repart à la fin du test."""
        arrived = self.films / f"{title} (2014)" / f"{title} (2014).mkv"
        fixtures.write_mkv(arrived, fixtures.movie_blocks(title, "Arrivé.", "2014-01-01", f"movie/{tmdb}", "Drame"))
        self.addCleanup(self.rescan)
        self.addCleanup(shutil.rmtree, arrived.parent, True)
        self.rescan()

    def test_a_request_whose_film_is_there_cannot_be_put_back_to_pending(self):
        """Le serveur refuse (409) de remettre en attente une demande dont le film est là : le bouton n'est pas proposé. Une demande refusée le garde."""
        self.ask("alice", 1000)
        declined = self.ask("alice", 9500)["id"]
        self.call("admin", f"/api/requests/{declined}/status", {"status": "declined"})
        self.arrive("Film intermédiaire", 1000)
        page = self.session("admin")
        self.open(page, "#/admin?tab=demandes")
        self.count_rows(page, 2)
        there, refused = self.rows(page).filter(has_text="Film intermédiaire"), self.rows(page).filter(has_text="Absent Personne")
        self.assertEqual(there.locator(".rqstatus").inner_text(), "Ajouté")
        self.assertEqual(there.locator("button", has_text="Remettre en attente").count(), 0)
        self.assertEqual(there.locator("a", has_text="Ouvrir").count(), 1)
        self.assertEqual(refused.locator("button", has_text="Remettre en attente").count(), 1)

    def test_marking_added_a_request_whose_film_arrived_meanwhile_keeps_the_focus_on_its_row(self):
        """La liste a été lue avant l'arrivée du film : après « Marquer ajouté », « Remettre en attente » n'existe pas ; le focus va à « Ouvrir » de la même ligne, pas à la voisine."""
        rid = self.ask("alice", 1000)["id"]
        self.ask("alice", 9500)
        page = self.session("admin")
        self.open(page, "#/admin?tab=demandes")
        self.count_rows(page, 2)
        self.arrive("Film intermédiaire", 1000)
        self.rows(page).filter(has_text="Film intermédiaire").locator("button", has_text="Marquer ajouté").click()
        page.wait_for_function("k => document.activeElement && document.activeElement.getAttribute('data-key') === k", arg=f"open-{rid}")

    # --- Une demande qui disparaît ailleurs, un filtre, une erreur de chargement --------------
    def test_a_request_withdrawn_elsewhere_closes_the_window_on_the_card(self):
        rid = self.ask("alice", 1000)["id"]
        page = self.session("alice")
        self.open(page, self.SAGA)
        card = self.card(page, "Film intermédiaire")
        card.click()
        box = self.dialog(page)
        box.wait_for()
        self.call("alice", f"/api/requests/{rid}/delete", {})                                               # retirée depuis un autre appareil
        with page.expect_response(lambda r: r.url.endswith("/delete")) as info:
            box.locator(".btn.danger").click()
        self.assertEqual(info.value.status, 404)
        box.wait_for(state="detached")                                                                       # la fenêtre ne reste pas bloquée
        card.locator(".rqbtn", has_text="Demander").wait_for()

    def test_a_request_withdrawn_elsewhere_leaves_my_requests(self):
        rid = self.ask("alice", 1000)["id"]
        page = self.session("alice")
        self.open(page, "#/requests")
        self.rows(page).first.wait_for()
        self.rows(page).locator("button", has_text="Retirer").click()
        self.call("alice", f"/api/requests/{rid}/delete", {})
        self.dialog(page).locator(".btn.danger").click()
        self.dialog(page).wait_for(state="detached")
        self.view(page, ".reqempty").wait_for()

    def test_a_request_deleted_elsewhere_leaves_the_administrator_list(self):
        rid = self.ask("alice", 1000)["id"]
        page = self.session("admin")
        self.open(page, "#/admin?tab=demandes")
        self.rows(page).first.wait_for()
        self.rows(page).locator("button", has_text="Supprimer").click()
        self.call("admin", f"/api/requests/{rid}/delete", {})
        self.dialog(page).locator(".btn.danger").click()
        self.dialog(page).wait_for(state="detached")
        self.count_rows(page, 0)

    def test_under_a_filter_the_focus_goes_to_the_next_request_not_to_the_tabs(self):
        self.ask("alice", 1000)
        self.ask("alice", 9500)
        page = self.session("admin")
        self.open(page, "#/admin?tab=demandes")
        self.rows(page).first.wait_for()
        self.view(page, "[data-key=rf-pending]").click()
        page.wait_for_function("(() => { var b = document.querySelector('#views > .view:not([style*=\"none\"]) [data-key=rf-pending]'); return b && b.classList.contains('on') && document.querySelectorAll('#views > .view:not([style*=\"none\"]) .reqrow').length === 2; })()")
        first = self.rows(page).first
        first.locator("button", has_text="Marquer ajouté").click()                                         # la ligne sort du filtre
        self.count_rows(page, 1)
        page.wait_for_function("document.activeElement && (document.activeElement.getAttribute('data-key') || '').indexOf('rq-') === 0")
        self.rows(page).first.locator("button", has_text="Refuser").click()                                 # la dernière : le focus revient au filtre, pas à l'onglet
        self.dialog(page).locator(".btn.primary").click()
        self.count_rows(page, 0)
        page.wait_for_function("document.activeElement && document.activeElement.getAttribute('data-key') === 'rf-pending'")

    def test_a_failed_load_can_be_retried_and_the_tab_is_read_again_when_reopened(self):
        page = self.session("admin")
        page.route("**/api/requests", lambda route: route.fulfill(status=500, content_type="application/json", body=json.dumps({"error": "base verrouillée"})))
        self.open(page, "#/admin?tab=demandes")
        retry = self.view(page, "[data-key=rq-retry]")
        retry.wait_for()
        self.assertIn("base verrouillée", self.view(page, ".panel").inner_text())
        page.unroute("**/api/requests")
        self.ask("alice", 1000)
        retry.click()
        self.rows(page).first.wait_for()
        self.view(page, "[data-key=tab-comptes]").click()
        self.view(page, "[data-key=tab-comptes][aria-selected=true]").wait_for()
        self.ask("bob", 9500)                                                                                # arrivée pendant qu'on regardait ailleurs
        self.view(page, "[data-key=tab-demandes]").click()
        self.count_rows(page, 2)                                                                             # relue, pas la liste d'avant

    def test_the_administrator_tab_is_reached_with_the_remote(self):
        self.ask("alice", 1000)
        page = self.session("admin", device="tv")
        self.open(page, "#/admin?tab=demandes")
        self.rows(page).first.wait_for()
        self.view(page, "[data-key=rf-all]").focus()
        page.keyboard.press("ArrowDown")
        self.assertTrue(page.evaluate("!!document.activeElement.closest('.reqrow')"))                       # les boutons de la demande sont atteignables
        page.keyboard.press("Enter")                                                                         # « Marquer ajouté »
        self.rows(page).locator(".rqstatus", has_text="Ajouté").wait_for()

    def test_the_right_to_request_is_set_in_the_rights_box(self):
        page = self.session("admin")
        page.goto(self.base + "/#/admin?tab=comptes")
        line = page.locator(f'[data-user="{self.bob["id"]}"]')
        line.wait_for()
        self.assertIn("Peut demander : oui", line.locator("[data-rights]").inner_text())
        self.assertIn("Peut demander : toujours", page.locator("[data-user] [data-upload]").first.inner_text())
        page.locator(f'[data-key="rights-{self.bob["id"]}"]').click()
        box = page.locator(".menu.rightsbox")
        row = box.locator(".rrow[data-request-right]")
        self.assertEqual(row.locator("b").inner_text(), "Peut demander")
        self.assertEqual(box.locator('[data-key="r-request-yes"]').get_attribute("aria-pressed"), "true")
        box.locator('[data-key="r-request-no"]').click()
        with page.expect_response(lambda r: r.url.endswith("/request")):
            box.locator(".btn", has_text="Enregistrer").click()
        line.locator("[data-rights]", has_text="Peut demander : non").wait_for()
        self.assertFalse(next(u for u in self.call("admin", "/api/users")["users"] if u["name"] == "bob")["can_request"])

    def test_the_pages_fit_a_phone(self):
        self.ask("alice", 1000, "Un message assez long pour passer sur deux lignes au moins sur un téléphone étroit")
        page = self.session("alice", device="phone", width=390)
        wide = "document.documentElement.scrollWidth <= window.innerWidth"
        self.open(page, self.SAGA)
        card = self.card(page, "Wonder Woman")
        edge = card.evaluate("e => e.getBoundingClientRect().right")
        self.assertLessEqual(card.locator(".rqbtn").evaluate("e => e.getBoundingClientRect().right"), edge + 1)        # la pastille tient dans la case
        self.assertTrue(page.evaluate(wide))
        card.click()
        box = self.dialog(page)
        box.wait_for()
        self.assertLessEqual(box.evaluate("e => e.getBoundingClientRect().right"), 390)
        box.locator(".btn", has_text="Annuler").click()
        self.open(page, "#/requests")
        self.rows(page).first.wait_for()
        self.assertTrue(page.evaluate(wide))
        self.assertTrue(self.rows(page).locator("button").evaluate_all("els => els.every(e => e.getBoundingClientRect().height >= 32)"))       # une cible tactile assez grande

    # --- Le titre mène à la fiche TMDB --------------------------------------------------
    def ask_film_and_show(self, name):
        """`name` demande un film (1000) puis une série (5001) ; rend leurs identifiants de demande."""
        film = self.ask(name, 1000)["id"]
        return film, self.call(name, "/api/requests", {"kind": "show", "tmdb": 5001, "title": "Une série", "year": "2015"})["id"]

    def test_my_requests_link_each_title_to_its_tmdb_page(self):
        self.ask_film_and_show("alice")
        page = self.session("alice")
        self.open(page, "#/requests")
        self.count_rows(page, 2)
        film = self.title_link(self.rows(page).filter(has_text="Film intermédiaire"))
        self.assert_tmdb_link(film, "Film intermédiaire (2014)", "https://www.themoviedb.org/movie/1000")
        self.assert_tmdb_link(self.title_link(self.rows(page).filter(has_text="Une série")), "Une série (2015)", "https://www.themoviedb.org/tv/5001")
        self.assert_opens_in_a_new_tab(page, film, "https://www.themoviedb.org/movie/1000")
        self.assertEqual(len(self.mine("alice")), 2)

    def test_the_title_link_never_takes_the_landing_focus_and_keeps_the_arrows_order(self):
        film, show = self.ask_film_and_show("alice")
        page = self.session("alice")
        self.open(page, "#/requests")
        self.count_rows(page, 2)
        first, second = (show, film) if self.rows(page).first.get_attribute("data-request") == str(show) else (film, show)
        self.focused_key(page, "req-new")                                                                   # l'arrivée est sur « Nouvelle demande » (toujours là pour qui peut demander)
        self.view(page, f"[data-key=rm-{first}]").focus()                                                   # le bouton de la ligne, pas le lien
        page.keyboard.press("ArrowDown")
        self.focused_key(page, f"rm-{second}")                                                              # d'un bouton au bouton suivant
        page.keyboard.press("ArrowLeft")
        title = "tmdb-show-5001" if second == show else "tmdb-movie-1000"
        self.focused_key(page, title)                                                                       # le lien s'atteint aux flèches
        self.assertNotEqual(page.evaluate("getComputedStyle(document.activeElement).outlineStyle"), "none")
        self.assertIn("underline", page.evaluate("getComputedStyle(document.activeElement).textDecorationLine"))
        page.keyboard.press("ArrowRight")
        self.focused_key(page, f"rm-{second}")

    def test_a_refreshed_list_keeps_the_focus_on_the_title_link(self):
        self.ask("alice", 1000)
        page = self.session("alice")
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        self.title_link(self.rows(page)).evaluate("e => { e.setAttribute('data-before', '1'); e.focus(); }")
        page.evaluate("location.hash = '#/settings'")
        self.shown(page, "#/settings")
        page.keyboard.press("Escape")                                                                       # au retour, la liste est relue et redessinée
        self.shown(page, "#/requests")
        page.wait_for_function("document.activeElement && document.activeElement.getAttribute('data-key') === 'tmdb-movie-1000' && !document.activeElement.hasAttribute('data-before')")

    def test_the_administrator_list_links_titles_and_its_buttons_still_work(self):
        self.ask_film_and_show("alice")
        page = self.session("admin")
        self.open(page, "#/admin?tab=demandes")
        self.count_rows(page, 2)
        rows = self.rows(page)
        row = rows.filter(has_text="Film intermédiaire")
        self.assert_tmdb_link(self.title_link(row), "Film intermédiaire (2014)", "https://www.themoviedb.org/movie/1000")
        self.assert_tmdb_link(self.title_link(rows.filter(has_text="Une série")), "Une série (2015)", "https://www.themoviedb.org/tv/5001")
        self.assert_opens_in_a_new_tab(page, self.title_link(row), "https://www.themoviedb.org/movie/1000")
        self.assertEqual({r["status"] for r in self.call("admin", "/api/requests")["requests"]}, {"pending"})   # le lien ne touche pas à la demande
        row.locator("button", has_text="Marquer ajouté").click()
        row.locator(".rqstatus", has_text="Ajouté").wait_for()
        expect(self.title_link(row)).to_have_attribute("href", "https://www.themoviedb.org/movie/1000")

    def test_on_a_narrow_screen_the_arrows_go_from_button_to_button(self):
        self.ask_film_and_show("alice")
        page = self.session("alice", width=390)
        self.open(page, "#/requests")
        self.count_rows(page, 2)
        first, second = (self.rows(page).nth(i).get_attribute("data-request") for i in range(2))
        self.view(page, f"[data-key=rm-{first}]").focus()
        page.keyboard.press("ArrowDown")
        self.focused_key(page, f"rm-{second}")                                                              # pas le lien du titre, pourtant plus proche
        page.keyboard.press("ArrowUp")
        self.focused_key(page, f"rm-{first}")

    def test_the_arrows_reach_the_title_from_the_first_button_of_an_administrator_row(self):
        rid = self.ask("alice", 1000)["id"]
        page = self.session("admin")
        self.open(page, "#/admin?tab=demandes")
        self.count_rows(page, 1)
        self.view(page, f"[data-key=rq-declined-{rid}]").focus()
        page.keyboard.press("ArrowLeft")
        self.focused_key(page, f"rq-added-{rid}")                                                           # entre deux boutons, rien ne change
        page.keyboard.press("ArrowLeft")
        self.focused_key(page, "tmdb-movie-1000")
        page.keyboard.press("ArrowRight")
        self.focused_key(page, f"rq-added-{rid}")
        page.keyboard.press("ArrowRight")
        self.focused_key(page, f"rq-declined-{rid}")

    def test_the_title_looks_like_a_link_at_rest_on_touch_devices_only(self):
        self.ask("alice", 1000)
        for device, line in (("phone", "underline"), ("tablet", "underline"), ("pc", "none")):
            page = self.session("alice", device=device)
            self.open(page, "#/requests")
            self.count_rows(page, 1)
            link = self.title_link(self.rows(page))
            self.assert_tmdb_link(link, "Film intermédiaire (2014)", "https://www.themoviedb.org/movie/1000")
            expect(link).to_have_css("text-decoration-line", line)

    def test_on_the_tv_a_request_title_is_plain_text(self):
        self.ask_film_and_show("alice")
        for name, target in (("alice", "#/requests"), ("admin", "#/admin?tab=demandes")):
            page = self.session(name, device="tv")
            self.open(page, target)
            self.count_rows(page, 2)
            expect(self.rows(page).locator("b", has_text="Film intermédiaire (2014)")).to_have_count(1)
            expect(self.rows(page).locator(".what a")).to_have_count(0)

    def test_a_request_without_an_address_shows_its_title_as_text(self):
        self.ask("alice", 1000)
        page = self.session("alice")

        def without_url(route):
            answer = route.fetch().json()
            for request in answer["requests"]:
                del request["url"]
            route.fulfill(status=200, content_type="application/json", body=json.dumps(answer))
        page.route(lambda url: url.endswith("/api/requests?mine=1"), without_url)
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        expect(self.rows(page).locator("b", has_text="Film intermédiaire (2014)")).to_have_count(1)
        expect(self.rows(page).locator(".what a")).to_have_count(0)

    # --- En anglais ----------------------------------------------------------------
    def test_requests_are_in_english(self):
        self.hub.cfg.request_max = 1
        self.ask("alice", 9500)
        page = self.session("alice", lang="en")
        self.open(page, self.SAGA)
        card = self.card(page, "Film intermédiaire")
        self.assertEqual(card.locator(".rqbtn").inner_text().strip(), "Request")
        card.click()
        box = self.dialog(page)
        self.assertEqual(box.locator("h3").inner_text(), "Request “Film intermédiaire”")
        box.locator(".btn.primary").click()
        box.locator(".formerr", has_text="too many pending requests (1)").wait_for()
        box.locator(".btn", has_text="Cancel").click()
        self.open(page, "#/requests")
        self.rows(page).first.wait_for()
        self.assertEqual(self.view(page, "h1").inner_text(), "My requests")
        self.assertIn("Waiting", self.rows(page).inner_text())                                         # « En attente », comme ailleurs dans l’interface
        self.open(page, "#/settings?tab=preferences")
        self.view(page, ".panel .line b", ).filter(has_text="Your requests have arrived").wait_for()          # le réglage du rayon de l'accueil
        self.assertEqual(page.evaluate("Hub.missing"), [])
        admin = self.session("admin", lang="en")
        self.open(admin, "#/admin?tab=demandes")
        self.rows(admin).first.wait_for()
        self.assertIn("1 requester", self.rows(admin).inner_text())
        self.assertEqual(admin.evaluate("Hub.missing"), [])


HOSTILE = "<img src=x onerror=window.pwned=1>"          # un titre TMDB, ou un texte cherché, qui serait du HTML actif si l'interface l'insérait tel quel


class FakeRequestTmdb:
    """TMDB pour la recherche des demandes (voir hub/request_search.py) : quatre films et une série, trouvés quand leur titre contient le texte cherché.
    `error` est levée à chaque appel ; la recherche de « lent » attend que `slow` soit posé (il l'est d'emblée). Les affiches sont de vraies images."""
    FILMS = {4001: {"id": 4001, "title": "Le Grand Voyage", "release_date": "1999-05-02", "overview": "Un très long voyage <b>en</b> voiture, de Paris à Lisbonne. " * 5, "poster_path": "/gv.jpg"},
             4002: {"id": 4002, "title": "Le Grand Retour", "release_date": "2099-01-01", "overview": "Pas encore sorti.", "poster_path": "/gr.jpg"},
             4100: {"id": 4100, "title": "Le Film Lent", "release_date": "2010-01-01", "overview": "", "poster_path": None},
             4200: {"id": 4200, "title": "Le Film Rapide", "release_date": "2011-01-01", "overview": "", "poster_path": None},
             9101: {"id": 9101, "title": "Film Personne", "release_date": "2001-01-01", "overview": "Déjà dans la médiathèque.", "poster_path": None},
             4300: {"id": 4300, "title": HOSTILE, "release_date": "2012-01-01", "overview": "Résumé " + HOSTILE, "poster_path": None}}
    SHOWS = {5001: {"id": 5001, "name": "La Grande Série", "first_air_date": "2015-09-01", "overview": "Une série.", "poster_path": "/gs.jpg"}}

    def __init__(self):
        import threading
        self.error, self.slow, self.calls = None, threading.Event(), []
        self.slow.set()

    def get(self, endpoint, language=None):
        from urllib.error import HTTPError
        from libraries.video.tmdb import TmdbError
        self.calls.append(endpoint)
        if self.error is not None:
            raise self.error
        path, _, query = endpoint.partition("?")
        text = urllib.parse.unquote(query.partition("=")[2]).casefold()
        if text == "lent":
            self.slow.wait(20)
        if path in ("search/movie", "search/tv"):
            table, name = (self.FILMS, "title") if path == "search/movie" else (self.SHOWS, "name")
            return {"results": [dict(v) for v in table.values() if text in v[name].casefold()]}
        kind, _, n = path.partition("/")
        table = {"movie": self.FILMS, "tv": self.SHOWS}.get(kind, {})
        if n.isdigit() and int(n) in table:
            return dict(table[int(n)])
        error = TmdbError("introuvable sur TMDB (HTTP 404)")
        error.__cause__ = HTTPError("https://api.themoviedb.org/3/x", 404, "Not Found", {}, None)
        raise error

    def save_image(self, image_path, size, dest):
        Path(dest).write_bytes(fixtures.PNG)


class FakeMusicBrainz:
    """MusicBrainz pour la recherche d'artistes des demandes (voir hub/artist_search.py) : `found` donne, pour un texte cherché (sans casse), les artistes tels que MusicBrainz les rend ; un texte inconnu n'en a aucun.
    `error` est levée à chaque appel ; `asked` garde les textes cherchés. Jamais d'appel au vrai MusicBrainz."""

    def __init__(self):
        self.found, self.error, self.asked = {}, None, []

    def search_artists(self, name, limit=10):
        self.asked.append(name)
        if self.error is not None:
            raise self.error
        return [dict(r) for r in self.found.get(name.casefold(), [])]


def mb_artist(mbid, name, **more):
    """Un artiste tel que la recherche de MusicBrainz le rend : un groupe français actif de 1995 à 2005, sauf indication contraire."""
    return {"id": mbid, "name": name, "type": "Group", "country": "FR", "score": 100, "life-span": {"begin": "1995-03-01", "end": "2005-06-30"}, **more}


class TestSuggestionsInTheUi(RequestsUiCase):
    """Les suggestions dans l'interface : « Mes suggestions » (proposer, lire la réponse, retirer), l'onglet de l'administrateur (répondre, filtrer, supprimer) et la pastille qui additionne demandes et suggestions."""

    def setUp(self):
        super().setUp()
        self.hub.db.execute("DELETE FROM suggestions")

    def suggest(self, name, text, category="improvement"):
        return self.call(name, "/api/suggestions", {"category": category, "text": text})

    def sg_rows(self, page):
        return self.view(page, ".sgrow")

    def count_sg_rows(self, page, n):
        page.wait_for_function("n => document.querySelectorAll('#views > .view:not([style*=\"none\"]) .sgrow').length === n", arg=n)

    def test_an_account_proposes_a_suggestion_reads_it_as_text_and_withdraws_it(self):
        page = self.session("alice")
        self.open(page, "#/settings?tab=compte")
        link = self.view(page, "[data-key=my-suggestions]")
        self.assertTrue(link.evaluate("e => e.classList.contains('f')"))
        link.click()
        self.shown(page, "#/suggestions")
        self.assertEqual(self.view(page, "h1").inner_text(), "Mes suggestions")
        self.view(page, ".sgempty").wait_for()                                                              # l'état vide est expliqué
        self.view(page, "[data-key=sg-new]").click()
        box = self.dialog(page)
        self.assertTrue(box.evaluate("e => e.classList.contains('form')"))
        self.assertEqual(box.locator("textarea").get_attribute("maxlength"), "1000")
        self.assertEqual(box.locator("[data-key=sg-cat-improvement]").get_attribute("aria-pressed"), "true")   # « Amélioration » par défaut
        box.locator(".btn.primary").click()
        box.locator(".formerr", has_text="Écris ta suggestion.").wait_for()                                 # un texte vide ne part pas
        box.locator("[data-key=sg-cat-bug]").click()
        self.assertEqual(box.locator("[data-key=sg-cat-bug]").get_attribute("aria-pressed"), "true")
        self.assertEqual(box.locator("[data-key=sg-cat-improvement]").get_attribute("aria-pressed"), "false")
        box.locator("textarea").fill("Le lecteur <b>saute</b>")
        box.locator("textarea").press("Shift+Enter")                                                       # Maj+Entrée : un retour à la ligne, la fenêtre reste ouverte
        box.locator("textarea").type("au chapitre 2")
        self.assertTrue(box.is_visible())
        with page.expect_response(lambda r: r.url.endswith("/api/suggestions") and r.request.method == "POST"):
            box.locator(".btn.primary").click()
        self.count_sg_rows(page, 1)
        row = self.sg_rows(page).first
        self.assertIn("Bug", row.inner_text())
        self.assertIn("Nouvelle", row.inner_text())
        self.assertEqual(row.locator(".sgtext").inner_text(), "Le lecteur <b>saute</b>\nau chapitre 2")    # du texte, pas du HTML, retour à la ligne gardé
        self.assertEqual(row.locator("b", has_text="saute").count(), 0)
        self.assertEqual([(s["category"], s["text"]) for s in self.call("alice", "/api/suggestions?mine=1")["suggestions"]], [("bug", "Le lecteur <b>saute</b>\nau chapitre 2")])
        self.assertEqual(self.key(page), "sg-rm-" + str(self.call("alice", "/api/suggestions?mine=1")["suggestions"][0]["id"]))   # le focus va à la suggestion envoyée
        row.locator("button", has_text="Retirer").click()
        box = self.dialog(page)
        self.assertTrue(box.evaluate("e => e.classList.contains('confirm')"))
        box.locator(".btn.danger").click()
        self.view(page, ".sgempty").wait_for()
        self.assertEqual(self.call("alice", "/api/suggestions?mine=1")["suggestions"], [])
        page.keyboard.press("Escape")                                                                       # Retour remonte aux paramètres
        self.shown(page, "#/settings?tab=compte")

    def test_the_administrator_answers_filters_and_deletes_and_the_badge_follows(self):
        self.suggest("alice", "Un mode sombre plus sombre", "evolution")
        self.suggest("bob", "La recherche oublie les accents", "bug")
        page = self.session("admin")
        badge = page.locator("#nav [data-nav='#/admin'] .pend")
        badge.wait_for()
        self.assertEqual(badge.inner_text(), "2")
        self.assertIn("2 suggestions", page.locator("#nav [data-nav='#/admin']").get_attribute("aria-label"))
        self.open(page, "#/admin?tab=suggestions")
        rows = self.sg_rows(page)
        rows.first.wait_for()
        tab = self.view(page, ".tabs .tab[aria-selected=true]")
        self.assertTrue(tab.inner_text().startswith("Suggestions"))
        self.assertEqual(tab.locator(".pend").inner_text(), "2")
        self.count_sg_rows(page, 2)
        bug = rows.filter(has_text="La recherche oublie les accents")
        self.assertIn("bob", bug.inner_text())
        self.assertIn("Bug", bug.inner_text())
        self.assertIn("Nouvelle", bug.inner_text())
        bug.locator("button", has_text="Répondre").click()
        box = self.dialog(page)
        self.assertTrue(box.evaluate("e => e.classList.contains('form')"))
        self.assertIn("La recherche oublie les accents", box.inner_text())                                  # le texte est rappelé dans la fenêtre
        self.assertEqual(box.locator("[data-key=sg-st-new]").get_attribute("aria-pressed"), "true")
        box.locator("[data-key=sg-st-planned]").click()
        box.locator("textarea").fill("Pour la prochaine version")
        box.locator(".btn.primary").click()
        bug.locator(".sgstatus", has_text="Prévue").wait_for()
        self.assertIn("Pour la prochaine version", bug.inner_text())
        page.wait_for_function("(() => { var c = document.querySelector(\"#nav [data-nav='#/admin'] .pend\"); return !!c && c.textContent === '1'; })()")
        self.view(page, "[data-key=sc-bug]").click()                                                        # le filtre « Bug »
        self.count_sg_rows(page, 1)
        self.view(page, "[data-key=sf-new]").click()                                                        # « Nouvelles » et « Bug » : plus rien
        self.view(page, ".sgempty").wait_for()
        self.view(page, "[data-key=sc-all]").click()
        self.count_sg_rows(page, 1)
        self.view(page, "[data-key=sf-all]").click()
        self.count_sg_rows(page, 2)
        rows.filter(has_text="Un mode sombre").locator("button", has_text="Supprimer").click()
        box = self.dialog(page)
        self.assertTrue(box.evaluate("e => e.classList.contains('confirm')"))
        box.locator(".btn.danger").click()
        self.count_sg_rows(page, 1)
        page.locator("#nav [data-nav='#/admin'] .pend").wait_for(state="detached")
        self.assertEqual(self.call("alice", "/api/suggestions?mine=1")["suggestions"], [])

        bob = self.session("bob")                                                                           # l'auteur lit l'état et la réponse
        self.open(bob, "#/suggestions")
        self.count_sg_rows(bob, 1)
        mine = self.sg_rows(bob).first
        self.assertIn("Prévue", mine.inner_text())
        self.assertIn("Réponse de l’administrateur : « Pour la prochaine version »", mine.inner_text())

    def test_the_badge_adds_pending_requests_and_new_suggestions(self):
        self.ask("alice", 1000)
        self.suggest("bob", "Une idée")
        page = self.session("admin")
        badge = page.locator("#nav [data-nav='#/admin'] .pend")
        badge.wait_for()
        self.assertEqual(badge.inner_text(), "2")
        self.assertEqual(page.locator("#nav [data-nav='#/admin']").get_attribute("aria-label"), "Administration · 1 demande, 1 suggestion en attente")
        self.open(page, "#/admin?tab=demandes")
        self.assertEqual(self.view(page, "[data-key=tab-demandes] .pend").inner_text(), "1")
        self.assertEqual(self.view(page, "[data-key=tab-suggestions] .pend").inner_text(), "1")

    def test_an_account_that_is_not_administrator_has_no_badge_and_no_tab(self):
        self.suggest("alice", "Une idée")
        page = self.session("alice")
        self.assertEqual(page.locator("#nav [data-nav='#/admin']").count(), 0)
        self.open(page, "#/suggestions")
        self.count_sg_rows(page, 1)
        self.assertNotIn("alice", self.sg_rows(page).first.inner_text())                                    # l'auteur ne se voit pas nommé : c'est sa page

    def test_my_suggestions_is_in_english(self):
        self.suggest("alice", "An idea", "bug")
        page = self.session("alice", lang="en")
        self.open(page, "#/suggestions")
        self.count_sg_rows(page, 1)
        self.assertEqual(self.view(page, "h1").inner_text(), "My suggestions")
        self.assertIn("Bug", self.sg_rows(page).first.inner_text())
        self.assertIn("New", self.sg_rows(page).first.inner_text())
        self.assertIn("Suggest an improvement", self.view(page, "[data-key=sg-new]").inner_text())

    TV_HINT = "Pour proposer une amélioration, utilise un ordinateur, une tablette ou un téléphone."

    def test_a_television_lists_and_withdraws_but_does_not_propose(self):
        self.suggest("alice", "Une idée")
        page = self.session("alice", device="tv")
        self.open(page, "#/suggestions")
        self.count_sg_rows(page, 1)
        self.assertEqual(self.view(page, "[data-key=sg-new]").count(), 0)                                  # pas de texte long à la télécommande
        self.assertEqual(self.view(page, ".sgtv").inner_text(), self.TV_HINT)
        self.assertIn("Nouvelle", self.sg_rows(page).first.inner_text())
        self.sg_rows(page).first.locator("button", has_text="Retirer").click()                              # retirer reste possible
        self.dialog(page).locator(".btn.danger").click()
        self.view(page, ".sgempty").wait_for()
        self.assertEqual(self.call("alice", "/api/suggestions?mine=1")["suggestions"], [])

    def test_a_television_hint_is_in_english(self):
        page = self.session("alice", lang="en", device="tv")
        self.open(page, "#/suggestions")
        self.view(page, ".sgempty").wait_for()
        self.assertEqual(self.view(page, ".sgtv").inner_text(), "To suggest an improvement, use a computer, a tablet or a phone.")

    def test_a_pc_still_proposes_and_shows_no_hint(self):
        page = self.session("alice", device="pc")
        self.open(page, "#/suggestions")
        self.view(page, "[data-key=sg-new]").wait_for()
        self.assertEqual(self.view(page, ".sgtv").count(), 0)

    def test_the_administrator_on_a_television_filters_and_deletes_but_does_not_answer(self):
        self.suggest("alice", "Un mode sombre plus sombre", "evolution")
        self.suggest("bob", "La recherche oublie les accents", "bug")
        page = self.session("admin", device="tv")
        self.open(page, "#/admin?tab=suggestions")
        self.count_sg_rows(page, 2)
        rows = self.sg_rows(page)
        self.assertEqual(rows.locator("button", has_text="Répondre").count(), 0)                            # répondre ouvre un texte long
        self.assertEqual(rows.locator("button", has_text="Supprimer").count(), 2)
        self.view(page, "[data-key=sc-bug]").click()                                                        # les filtres restent
        self.count_sg_rows(page, 1)
        rows.first.locator("button", has_text="Supprimer").click()
        self.dialog(page).locator(".btn.danger").click()
        self.view(page, ".sgempty").wait_for()
        self.assertEqual([s["text"] for s in self.call("admin", "/api/suggestions")["suggestions"]], ["Un mode sombre plus sombre"])

    def test_the_administrator_on_a_pc_still_answers(self):
        self.suggest("alice", "Une idée")
        page = self.session("admin", device="pc")
        self.open(page, "#/admin?tab=suggestions")
        self.count_sg_rows(page, 1)
        self.assertEqual(self.sg_rows(page).first.locator("button", has_text="Répondre").count(), 1)


class TestReportsInTheUi(RequestsUiCase):
    """Signaler un problème sur un titre : depuis la fiche, le menu d'une carte, d'un épisode, d'une piste et le panneau « Lecture impossible » ; la cause obligatoire, le message facultatif ; la télé (la cause seule) ;
    puis le suivi, dans « Mes suggestions » et dans l'onglet Suggestions de l'administrateur (filtre « Signalements », contexte de lecture à la demande)."""
    ENTRY = "Signaler un problème"
    CAUSES = ["image", "sound", "subtitles", "playback", "other"]

    def setUp(self):
        super().setUp()
        self.hub.db.execute("DELETE FROM suggestions")

    # --- Aides ---------------------------------------------------------------
    def item(self, lib, title):
        return next(i for i in self.call("admin", f"/api/library/{lib}")["items"] if i["title"] == title)["id"]

    def entries(self, lib, title):
        return self.call("admin", "/api/item/" + self.item(lib, title))["entries"]

    def reports(self, name="alice"):
        return [s for s in self.call(name, "/api/suggestions?mine=1")["suggestions"] if s["item"]]

    def sheet_button(self, page, label):
        return page.locator("#views > .view:visible .actions .btn", has_text=label)

    def report_dialog(self, page):
        box = self.dialog(page)
        box.wait_for()
        self.assertTrue(box.evaluate("e => e.classList.contains('form')"))
        return box

    def cause_labels(self, box):
        return [box.locator(f"[data-key=rp-cause-{c}]").inner_text().strip().lstrip("✓").strip() for c in self.CAUSES]

    def send_report(self, page, box, cause, text=None):
        box.locator(f"[data-key=rp-cause-{cause}]").click()
        if text is not None:
            box.locator("textarea").fill(text)
        with page.expect_response(lambda r: r.url.endswith("/api/suggestions") and r.request.method == "POST"):
            box.locator(".btn.primary").click()
        expect(self.dialog(page)).to_have_count(0)

    def menu_report(self, page):
        page.locator(".menu .opt", has_text=self.ENTRY).click()
        return self.report_dialog(page)

    def sg_rows(self, page):
        return self.view(page, ".sgrow")

    def count_sg_rows(self, page, n):
        page.wait_for_function("n => document.querySelectorAll('#views > .view:not([style*=\"none\"]) .sgrow').length === n", arg=n)

    # --- Signaler ------------------------------------------------------------
    def test_a_film_is_reported_from_its_sheet_with_a_cause_and_a_message(self):
        item = self.item("films", "Inception")
        page = self.session("alice")
        self.open(page, "#/i/" + item)
        self.sheet_button(page, self.ENTRY).click()
        box = self.report_dialog(page)
        self.assertEqual(box.locator("h3").inner_text(), self.ENTRY)
        self.assertEqual(self.cause_labels(box), ["Image", "Son", "Sous-titres", "Ne se lit pas", "Autre"])
        self.assertEqual(box.locator("[aria-pressed=true]").count(), 0)                                      # aucune cause d'office
        self.assertEqual(box.locator("textarea").get_attribute("maxlength"), "1000")
        self.send_report(page, box, "image", "L'affiche <b>est</b> floue")
        self.assertEqual([(s["category"], s["item"], s["entry"], s["cause"], s["text"]) for s in self.reports()], [("bug", item, "", "image", "L'affiche <b>est</b> floue")])
        page.locator("#toast.on", has_text="Signalement envoyé").wait_for()

    def test_the_cause_is_required_and_the_message_is_not(self):
        item = self.item("films", "Inception")
        page = self.session("alice")
        self.open(page, "#/i/" + item)
        self.sheet_button(page, self.ENTRY).click()
        box = self.report_dialog(page)
        box.locator("textarea").fill("Un message sans cause")
        box.locator(".btn.primary").click()
        box.locator(".formerr", has_text="Choisis la cause.").wait_for()                                     # rien ne part sans cause
        self.assertEqual(self.reports(), [])
        self.send_report(page, box, "sound")                                                                 # la cause choisie, le message déjà écrit part avec
        self.assertEqual([(s["cause"], s["text"]) for s in self.reports()], [("sound", "Un message sans cause")])

    def test_a_report_with_the_cause_alone_sends_no_text(self):
        item = self.item("films", "Inception")
        page = self.session("alice")
        self.open(page, "#/i/" + item)
        self.sheet_button(page, self.ENTRY).click()
        self.send_report(page, self.report_dialog(page), "subtitles")
        self.assertEqual([(s["cause"], s["text"]) for s in self.reports()], [("subtitles", "")])

    def test_a_server_error_stays_in_the_window(self):
        item = self.item("films", "Inception")
        page = self.session("alice")
        self.open(page, "#/i/" + item)
        page.route("**/api/suggestions", lambda r: r.fulfill(status=400, json={"error": "ce fichier n'est pas dans cet élément"}) if r.request.method == "POST" else r.continue_())
        self.sheet_button(page, self.ENTRY).click()
        box = self.report_dialog(page)
        box.locator("[data-key=rp-cause-other]").click()
        box.locator(".btn.primary").click()
        box.locator(".formerr", has_text="ce fichier n'est pas dans cet élément").wait_for()
        self.assertTrue(box.is_visible())

    def test_a_film_card_menu_reports_the_film(self):
        item = self.item("films", "Inception")
        page = self.session("alice")
        self.open(page, "#/l/films")
        card = self.view(page, f'.card[data-key="{item}"]')
        card.wait_for()
        card.locator(".qbtn").click()
        self.send_report(page, self.menu_report(page), "playback")
        self.assertEqual([(s["item"], s["entry"], s["cause"]) for s in self.reports()], [(item, "", "playback")])

    def test_an_episode_is_reported_from_its_menu(self):
        show = self.item("series", "Dark")
        episode = self.entries("series", "Dark")[0]["id"]
        page = self.session("alice")
        self.open(page, "#/i/" + show)
        self.view(page, f'.epmore[data-key="m{episode}"]').click()
        self.send_report(page, self.menu_report(page), "sound")
        self.assertEqual([(s["item"], s["entry"], s["cause"]) for s in self.reports()], [(show, episode, "sound")])

    def test_a_track_is_reported_from_its_menu(self):
        album = self.item("musique", "Discovery")
        track = self.entries("musique", "Discovery")[0]["id"]
        page = self.session("alice")
        self.open(page, "#/i/" + album)
        self.view(page, f'.trkmore[data-key="m{track}"]').click()
        self.send_report(page, self.menu_report(page), "other", "Saute au milieu")
        self.assertEqual([(s["item"], s["entry"], s["cause"], s["text"]) for s in self.reports()], [(album, track, "other", "Saute au milieu")])

    def test_the_player_error_panel_offers_the_report_of_the_file_that_failed(self):
        film = self.item("films", "Sans Etiquette")
        broken = self.entries("films", "Sans Etiquette")[0]["id"]
        page = self.session("alice")
        self.open(page, "#/play/" + broken)
        page.wait_for_selector(".player .err:not([hidden])", timeout=15000)
        page.locator(".player .err .btn", has_text=self.ENTRY).click()
        box = self.report_dialog(page)
        self.assertTrue(box.locator("[data-key=rp-cause-playback]").is_visible())
        self.send_report(page, box, "playback")
        self.assertEqual([(s["item"], s["entry"], s["cause"]) for s in self.reports()], [(film, broken, "playback")])

    def test_the_player_error_panel_reports_with_the_sheet_behind_it_when_the_plan_never_came(self):
        film = self.item("films", "Inception")
        entry = self.entries("films", "Inception")[0]["id"]
        page = self.session("alice")
        page.route("**/api/play/*", lambda r: r.fulfill(status=500, json={"error": "Le fichier n'a pas pu être sondé."}) if r.request.method == "POST" else r.continue_())
        self.open(page, "#/i/" + film)
        page.locator("#views > .view:visible .actions .btn.primary").click()
        page.wait_for_selector(".player .err:not([hidden])", timeout=15000)
        page.locator(".player .err .btn", has_text=self.ENTRY).click()
        self.send_report(page, self.report_dialog(page), "playback")
        self.assertEqual([(s["item"], s["entry"], s["cause"]) for s in self.reports()], [(film, entry, "playback")])

    def fail_the_plan(self, page):
        page.route("**/api/play/*", lambda r: r.fulfill(status=500, json={"error": "Le fichier n'a pas pu être sondé."}) if r.request.method == "POST" else r.continue_())

    def play_from_sheet(self, page, sheet, entry):
        """Ouvre la fiche `sheet`, attend qu'elle soit dessinée, puis passe au lecteur de `entry` (un lien direct, comme un retour arrière peut en laisser), dont le plan ne vient pas."""
        self.fail_the_plan(page)
        self.open(page, "#/i/" + sheet)
        self.view(page, ".hero").wait_for()
        page.evaluate("hash => { location.hash = hash }", "#/play/" + entry)
        page.wait_for_selector(".player .err:not([hidden])", timeout=15000)

    def reports_after_a_failed_plan(self, sheet, entry):
        page = self.session("alice")
        self.play_from_sheet(page, sheet, entry)
        page.locator(".player .err .btn", has_text=self.ENTRY).click()
        self.send_report(page, self.report_dialog(page), "playback")
        return [(s["item"], s["entry"], s["cause"]) for s in self.reports()]

    def test_the_player_error_panel_reports_the_episode_when_the_show_sheet_is_behind_it(self):
        show = self.item("series", "Dark")
        episode = self.entries("series", "Dark")[0]["id"]
        self.assertEqual(self.reports_after_a_failed_plan(show, episode), [(show, episode, "playback")])

    def test_the_player_error_panel_reports_the_track_when_the_album_sheet_is_behind_it(self):
        album = self.item("musique", "Discovery")
        track = self.entries("musique", "Discovery")[0]["id"]
        self.assertEqual(self.reports_after_a_failed_plan(album, track), [(album, track, "playback")])

    def test_the_player_error_panel_does_not_offer_the_report_when_the_sheet_behind_it_is_another_title(self):
        other = self.item("films", "Inception")
        stranger = self.entries("films", "Sans Etiquette")[0]["id"]
        page = self.session("alice")
        self.play_from_sheet(page, other, stranger)
        expect(page.locator(".player .err .btn", has_text="Réessayer")).to_have_count(1)           # le panneau est dessiné en entier
        expect(page.locator(".player .err .btn", has_text=self.ENTRY)).to_have_count(0)
        self.assertEqual(self.reports(), [])

    def test_the_player_error_panel_does_not_offer_the_report_when_nothing_is_behind_it(self):
        stranger = self.entries("films", "Sans Etiquette")[0]["id"]
        page = self.session("alice")
        self.fail_the_plan(page)
        self.open(page, "#/play/" + stranger)
        page.wait_for_selector(".player .err:not([hidden])", timeout=15000)
        expect(page.locator(".player .err .btn", has_text="Réessayer")).to_have_count(1)
        expect(page.locator(".player .err .btn", has_text=self.ENTRY)).to_have_count(0)

    def test_a_television_picks_the_cause_without_a_text_field_and_the_report_goes(self):
        item = self.item("films", "Inception")
        page = self.session("alice", device="tv")
        self.open(page, "#/i/" + item)
        self.sheet_button(page, self.ENTRY).click()
        box = self.report_dialog(page)
        self.assertEqual(box.locator("textarea, input").count(), 0)                                          # pas de saisie à la télécommande
        self.focused_key(page, "rp-cause-image")                                                             # le focus est sur la première cause
        self.send_report(page, box, "playback")
        self.assertEqual([(s["cause"], s["text"]) for s in self.reports()], [("playback", "")])

    def test_a_report_form_is_in_english(self):
        item = self.item("films", "Inception")
        page = self.session("alice", lang="en")
        self.open(page, "#/i/" + item)
        self.sheet_button(page, "Report a problem").click()
        box = self.report_dialog(page)
        self.assertEqual(box.locator("h3").inner_text(), "Report a problem")
        self.assertEqual(self.cause_labels(box), ["Picture", "Sound", "Subtitles", "Won’t play", "Other"])
        self.send_report(page, box, "image")
        page.locator("#toast.on", has_text="Report sent").wait_for()

    # --- Suivre : Mes suggestions ------------------------------------------------
    def test_my_suggestions_shows_the_report_with_its_title_cause_state_and_reply(self):
        item = self.item("films", "Inception")
        report = self.call("alice", "/api/suggestions", {"item": item, "cause": "image", "text": "Floue"})
        self.call("admin", f"/api/suggestions/{report['id']}/status", {"status": "planned", "reply": "Je cherche une autre affiche"})
        page = self.session("alice")
        self.open(page, "#/suggestions")
        self.count_sg_rows(page, 1)
        row = self.sg_rows(page).first
        title = row.locator(".sgsubject a")
        expect(title).to_have_text("Inception")
        expect(title).to_have_attribute("href", "#/i/" + item)
        self.assertIn("Image", row.locator(".sgcause").inner_text())
        self.assertIn("Prévue", row.inner_text())
        self.assertIn("Floue", row.inner_text())
        self.assertIn("Je cherche une autre affiche", row.inner_text())
        title.click()
        self.shown(page, "#/i/" + item)

    def test_a_report_without_a_link_shows_its_title_as_plain_text(self):
        item = self.item("films", "Inception")
        page = self.session("alice")
        reply = {"suggestions": [{"id": 1, "category": "bug", "text": "", "status": "new", "reply": "", "created": 1700000000, "updated": 1700000000, "item": item, "entry": "", "cause": "sound", "subject": HOSTILE}]}
        page.route("**/api/suggestions?mine=1", lambda r: r.fulfill(status=200, json=reply))
        self.open(page, "#/suggestions")
        self.count_sg_rows(page, 1)
        row = self.sg_rows(page).first
        self.assertEqual(row.locator(".sgsubject").inner_text(), HOSTILE)                                    # le titre disparu reste lisible, sans lien, et c'est du texte
        self.assertEqual(row.locator(".sgsubject a").count(), 0)
        self.assertEqual(row.locator("img").count(), 0)
        self.assertIsNone(page.evaluate("window.pwned"))

    def test_a_hostile_title_stays_text_even_with_a_link(self):
        item = self.item("films", "Inception")
        page = self.session("alice")
        reply = {"suggestions": [{"id": 1, "category": "bug", "text": "", "status": "new", "reply": "", "created": 1700000000, "updated": 1700000000, "item": item, "entry": "", "cause": "image", "subject": HOSTILE, "link": {"item": item}}]}
        page.route("**/api/suggestions?mine=1", lambda r: r.fulfill(status=200, json=reply))
        self.open(page, "#/suggestions")
        self.count_sg_rows(page, 1)
        link = self.sg_rows(page).first.locator(".sgsubject a")
        expect(link).to_have_text(HOSTILE)
        self.assertEqual(self.sg_rows(page).first.locator("img").count(), 0)
        self.assertIsNone(page.evaluate("window.pwned"))

    # --- Suivre : l'administrateur ----------------------------------------------------
    def test_the_administrator_filters_the_reports_and_reads_the_playback_context_on_demand(self):
        film = self.item("films", "Inception")
        entry = self.entries("films", "Inception")[0]["id"]
        self.call("bob", "/api/suggestions", {"category": "evolution", "text": "Un mode sombre"})
        plan = self.call("alice", "/api/play/" + entry, {"device": "tv"})
        self.call("alice", "/api/suggestions", {"item": film, "entry": entry, "cause": "playback", "text": "Rien ne démarre"})
        page = self.session("admin")
        self.open(page, "#/admin?tab=suggestions")
        self.count_sg_rows(page, 2)
        self.view(page, "[data-key=sc-reports]").click()                                                     # le filtre « Signalements »
        self.count_sg_rows(page, 1)
        row = self.sg_rows(page).first
        self.assertEqual(self.view(page, "[data-key=sc-reports]").get_attribute("aria-pressed"), "true")
        self.assertIn("alice", row.inner_text())
        self.assertEqual(row.locator(".sgsubject").inner_text(), self.call("admin", "/api/suggestions?reports=1")["suggestions"][0]["subject"])
        self.assertIn("Ne se lit pas", row.locator(".sgcause").inner_text())
        self.assertIn("Rien ne démarre", row.inner_text())
        self.assertEqual(row.locator(".sgctx").count(), 0)                                                   # le contexte attend la demande
        row.locator("[data-key^=sg-ctx-]").click()
        context = row.locator(".sgctx")
        context.wait_for()
        modes = {"direct": "Lecture directe", "remux": "Son converti", "transcode": "Image convertie"}
        text = context.inner_text()
        self.assertIn(modes[plan["mode"]], text)
        self.assertIn("Télévision", text)
        for why in plan["why"]:
            self.assertIn(why, text)
        self.assertEqual(row.locator("[data-key^=sg-ctx-]").get_attribute("aria-expanded"), "true")
        row.locator("[data-key^=sg-ctx-]").click()                                                           # se replie
        expect(row.locator(".sgctx")).to_have_count(0)
        row.locator("button", has_text="Répondre").click()                                                   # répondre et changer l'état passent par les boutons existants
        box = self.dialog(page)
        self.assertIn("Rien ne démarre", box.inner_text())
        box.locator("[data-key=sg-st-done]").click()
        box.locator("textarea").fill("Corrigé")
        box.locator(".btn.primary").click()
        row.locator(".sgstatus", has_text="Faite").wait_for()
        self.assertEqual(self.reports()[0]["reply"], "Corrigé")
        self.view(page, "[data-key=sc-all]").click()
        self.count_sg_rows(page, 2)

    def test_a_report_without_any_recorded_playback_says_so(self):
        film = self.item("films", "Inception")
        self.call("alice", "/api/suggestions", {"item": film, "cause": "image"})
        page = self.session("admin")
        self.open(page, "#/admin?tab=suggestions")
        self.count_sg_rows(page, 1)
        self.sg_rows(page).first.locator("[data-key^=sg-ctx-]").click()
        self.sg_rows(page).first.locator(".sgctx", has_text="Aucune lecture récente").wait_for()

    def test_the_badge_of_the_administrator_rises_with_a_report(self):
        film = self.item("films", "Inception")
        self.call("bob", "/api/suggestions", {"category": "bug", "text": "Une idée"})
        page = self.session("admin")
        badge = page.locator("#nav [data-nav='#/admin'] .pend")
        badge.wait_for()
        self.assertEqual(badge.inner_text(), "1")
        self.call("alice", "/api/suggestions", {"item": film, "cause": "image"})
        page.reload()
        page.wait_for_function("(() => { var c = document.querySelector(\"#nav [data-nav='#/admin'] .pend\"); return !!c && c.textContent === '2'; })()")
        self.open(page, "#/admin?tab=suggestions")
        self.assertEqual(self.view(page, "[data-key=tab-suggestions] .pend").inner_text(), "2")


class RequestSearchCase(RequestsUiCase):
    """Le serveur des tests de la page « Demander » : TMDB simulé (FakeRequestTmdb) avec une clé, et les aides pour chercher et lire les résultats."""
    PAGE = "#/request"

    def setUp(self):
        super().setUp()
        from hub import request_search
        hub = self.hub
        self.tmdb = FakeRequestTmdb()
        patcher = mock.patch.object(request_search, "Tmdb", lambda *args, **kwargs: self.tmdb)          # la tâche « Affiches des demandes » : jamais le vrai TMDB
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(setattr, hub.cfg, "tmdb_key", "")
        self.addCleanup(setattr, hub, "finder", hub.finder)
        hub.cfg.tmdb_key = "fake"
        hub.finder = request_search.Finder(hub.cfg, make=lambda cfg: self.tmdb)          # neuf à chaque test : la cadence (30 par minute) et la mémoire repartent de zéro
        self.addCleanup(self.run_.wait_jobs)                                             # la tâche des affiches finit avant que TMDB simulé et la clé ne s'en aillent
        self.addCleanup(self.tmdb.slow.set)
        self.mb = FakeMusicBrainz()
        self.enterContext(mock.patch.object(enrich, "musicbrainz", lambda cfg, **options: self.mb))          # la recherche d'artistes : jamais le vrai MusicBrainz
        self.addCleanup(setattr, hub, "artist_finder", hub.artist_finder)
        hub.artist_finder = artist_search.Finder(hub.cfg, sleep=lambda seconds: None)                        # neuf à chaque test : la mémoire et la cadence (30 par minute) repartent de zéro, sans attendre la seconde de MusicBrainz

    # --- Aides ---------------------------------------------------------------
    def searched(self, page):
        """Attend la réponse à `GET /api/requests/search` déclenchée dans le bloc `with`."""
        return page.expect_response(lambda r: "/api/requests/search" in r.url)

    def search(self, page, text):
        """Tape `text` dans le champ de la page et rend la réponse du serveur (la recherche part d'elle-même, sans Entrée)."""
        with self.searched(page) as info:
            self.view(page, "input[type=search]").fill(text)
        return info.value

    def hits(self, page):
        return self.view(page, ".rqhit")

    def hit(self, page, title):
        return self.hits(page).filter(has_text=title)

    def ask_for(self, name, kind, tmdb):
        return self.call(name, "/api/requests", {"kind": kind, "tmdb": tmdb})

    @staticmethod
    def refuse(status, message):
        """Un gestionnaire de `page.route` qui répond `status` avec ce message d'erreur, sans passer par le serveur."""
        def handler(route):
            route.fulfill(status=status, content_type="application/json", body=json.dumps({"error": message}))
        return handler

    def library_search(self, page, text):
        """Cherche `text` dans la recherche habituelle de la médiathèque (#/search) et attend que la page ait répondu."""
        self.open(page, "#/search")
        with page.expect_response(lambda r: "/api/search?" in r.url):
            self.view(page, "input[type=search]").fill(text)
        self.view(page, ".results > *").first.wait_for()


class TestRequestSearchInTheUi(RequestSearchCase):
    """Demander un film ou une série que la médiathèque n'a pas : la page « Demander un film ou une série » (#/request), qui cherche dans TMDB par le serveur (TMDB simulé : FakeRequestTmdb),
    ses entrées (« Nouvelle demande » dans « Mes demandes », « Pas trouvé ? » dans la recherche), ses erreurs, la télécommande, l'anglais, et les affiches qui arrivent après la demande."""

    # --- Chercher et demander --------------------------------------------------------
    def test_a_film_is_found_requested_with_a_message_and_its_button_follows(self):
        page = self.session("alice")
        self.open(page, "#/requests")
        self.view(page, "[data-key=req-new]").click()
        self.shown(page, self.PAGE)
        self.assertEqual(self.view(page, "h1").inner_text(), "Demander un film, une série ou un artiste")
        reply = self.search(page, "grand")
        self.assertIn("q=grand", reply.url)
        self.assertNotIn("kind=", reply.url)                                                                 # « Films/Série » cherche les deux
        hits = self.hits(page)
        expect(hits).to_have_count(3)
        self.assertEqual(hits.locator(".rqkind").all_inner_texts(), ["Film", "Film", "Série"])               # les films d'abord, la sorte en toutes lettres
        self.assertEqual(hits.locator(".rqkind").first.evaluate("e => getComputedStyle(e).color"), page.evaluate("getComputedStyle(document.body).color"))      # la pastille en couleur de texte, pas grisée
        voyage = self.hit(page, "Le Grand Voyage")
        self.assertEqual(voyage.locator(".rqtitle").inner_text(), "Le Grand Voyage")
        self.assertIn("1999", voyage.inner_text())
        summary = voyage.locator(".rqsum")
        self.assertIn("<b>en</b>", summary.inner_text())                                                     # le résumé vient de TMDB : du texte, pas du HTML
        self.assertEqual(summary.locator("b").count(), 0)
        self.assertEqual(summary.evaluate("e => getComputedStyle(e).webkitLineClamp"), "2")
        self.assertIn("À venir", self.hit(page, "Le Grand Retour").inner_text())
        self.assertNotIn("À venir", voyage.inner_text())
        self.assertEqual(self.view(page, ".rqhit img, .rqhit .poster").count(), 0)                           # pas d'affiche dans les résultats
        searches = []
        page.on("request", lambda r: searches.append(r.url) if "/api/requests/search" in r.url else None)
        button = voyage.locator("button")
        self.assertEqual(button.inner_text().strip(), "Demander")
        button.click()
        box = self.dialog(page)
        box.wait_for()
        self.assertTrue(box.evaluate("e => e.classList.contains('form')"))                                  # la fenêtre des cases grisées
        self.assertEqual(box.locator("h3").inner_text(), "Demander « Le Grand Voyage »")
        self.assertEqual(box.locator("input").get_attribute("maxlength"), "200")
        box.locator("input").fill("Pour le week-end")
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.status, 201)
        box.wait_for(state="detached")
        voyage.locator("button", has_text="Demandé").wait_for()                                             # le bouton suit, sans relancer la recherche
        self.focused_key(page, "rq-movie-4001")
        self.assertEqual(searches, [])
        self.assertEqual([(r["kind"], r["tmdb"], r["note"], r["title"]) for r in self.mine("alice")], [("movie", 4001, "Pour le week-end", "Le Grand Voyage")])

    def test_a_series_is_found_alongside_films_and_requested_without_a_message(self):
        page = self.session("alice")
        self.open(page, self.PAGE + "?kind=show")                                                           # une ancienne adresse ouvre la recherche commune
        reply = self.search(page, "grand")
        self.assertNotIn("kind=", reply.url)
        expect(self.hits(page)).to_have_count(3)
        hit = self.hit(page, "La Grande Série")
        self.assertEqual(hit.locator(".rqkind").inner_text(), "Série")
        hit.locator("button").click()
        box = self.dialog(page)
        self.assertIn("la série", box.locator(".lead").inner_text())
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.status, 201)
        hit.locator("button", has_text="Demandé").wait_for()
        self.assertEqual([(r["kind"], r["tmdb"], r["note"], r["title"]) for r in self.mine("alice")], [("show", 5001, "", "La Grande Série")])

    def test_a_title_asked_by_another_is_asked_too_and_a_declined_one_has_no_button(self):
        self.ask("bob", 4001, "Le message de Bob")
        declined = self.ask("bob", 4002)["id"]
        self.call("admin", f"/api/requests/{declined}/status", {"status": "declined", "reason": "Pas encore sorti"})
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.search(page, "grand")
        voyage = self.hit(page, "Le Grand Voyage")
        voyage.locator(".rqstate", has_text="Déjà demandé").wait_for()
        self.assertEqual(voyage.locator("button").inner_text().strip(), "Demander aussi")
        retour = self.hit(page, "Le Grand Retour")
        self.assertIn("Refusé", retour.inner_text())
        self.assertEqual(retour.locator("button, a:not([data-aside]), .f:not([data-aside])").count(), 0)    # rien à faire : seul le titre mène à TMDB
        expect(retour.locator("a")).to_have_count(1)
        self.assertNotIn("bob", page.locator("body").inner_text().lower())
        voyage.locator("button").click()
        with self.sent(page) as info:
            self.dialog(page).locator(".btn.primary").click()
        self.assertEqual(info.value.status, 200)                                                            # rejointe, pas créée
        voyage.locator("button", has_text="Demandé").wait_for()
        self.assertEqual(voyage.locator(".rqstate").count(), 0)
        voyage.locator("button").click()                                                                     # « Demandé » : retirer la sienne, comme sur une case grisée
        box = self.dialog(page)
        self.assertEqual(box.locator("h3").inner_text(), "Retirer ta demande ?")
        with page.expect_response(lambda r: r.url.endswith("/delete")):
            box.locator(".btn.danger").click()
        voyage.locator("button", has_text="Demander aussi").wait_for()                                      # Bob la demande toujours
        self.assertEqual(self.mine("alice"), [])

    def test_a_hostile_title_and_a_hostile_search_stay_text(self):
        page = self.session("alice")
        self.library_search(page, HOSTILE)
        link = self.view(page, "[data-key=req-notfound]")
        self.assertEqual(link.inner_text().strip(), f"Pas trouvé ? Demander « {HOSTILE} »")
        with self.searched(page) as info:
            link.click()
        self.assertEqual(info.value.status, 200)
        expect(self.hits(page)).to_have_count(1)
        hit = self.hits(page).first
        self.assertEqual(hit.locator(".rqtitle").inner_text(), HOSTILE)
        self.assertEqual(hit.locator(".rqsum").inner_text(), "Résumé " + HOSTILE)
        self.assertEqual(self.view(page, "input[type=search]").input_value(), HOSTILE)
        self.assertEqual(page.locator("img[src=x]").count(), 0)                                             # rien d'injecté, rien d'exécuté
        self.assertIsNone(page.evaluate("window.pwned"))
        hit.locator("button").click()
        self.assertEqual(self.dialog(page).locator("h3").inner_text(), f"Demander « {HOSTILE} »")
        self.assertEqual(page.locator("img[src=x]").count(), 0)
        self.assertIsNone(page.evaluate("window.pwned"))

    def test_a_title_already_in_the_library_is_opened_not_requested(self):
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.search(page, "personne")
        hit = self.hit(page, "Film Personne")
        link = hit.locator("a", has_text="Ouvrir")
        link.wait_for()
        self.assertTrue(link.evaluate("e => e.classList.contains('f')"))
        self.assertEqual(hit.locator("button").count(), 0)
        link.click()
        page.wait_for_function("location.hash.indexOf('#/i/') === 0")
        page.locator("#views > .view:visible h1", has_text="Film Personne").wait_for()

    # --- Erreurs, états ---------------------------------------------------------------
    def test_errors_are_said_in_french_and_the_results_stay(self):
        from libraries.video.tmdb import TmdbError
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.search(page, "grand")
        expect(self.hits(page)).to_have_count(3)
        say = self.view(page, ".rqsay")
        for status, message in ((429, "trop de recherches : réessaie dans 12 s"), (503, "le serveur est occupé, réessaie dans un instant")):
            page.route("**/api/requests/search*", self.refuse(status, message))
            self.assertEqual(self.search(page, f"grand {status}").status, status)
            expect(say).to_have_text(message)
            expect(self.hits(page)).to_have_count(3)                                                         # les résultats d'avant restent
            page.unroute("**/api/requests/search*")
        self.tmdb.error = TmdbError("panne")
        self.assertEqual(self.search(page, "voyage").status, 502)
        expect(say).to_have_text("TMDB ne répond pas, réessaie plus tard")
        expect(self.hits(page)).to_have_count(3)
        self.tmdb.error = None
        self.assertEqual(self.search(page, "voyages").status, 200)
        expect(say).to_have_text("Aucun titre trouvé dans TMDB pour « voyages ».")
        expect(self.hits(page)).to_have_count(0)
        self.view(page, "input[type=search]").fill("v")
        expect(say).to_have_text("Tape au moins deux lettres.")

    def test_a_slow_search_never_replaces_the_one_typed_after_it(self):
        self.tmdb.slow.clear()
        page = self.session("alice")
        # Un témoin, dans la page, de chaque réponse lue par l'interface, posé une fois ses `then` passés : le signal qu'une réponse périmée est arrivée et a été ignorée.
        page.evaluate("""() => { window.readSearches = []; var text = Response.prototype.text;
            Response.prototype.text = function () { var url = this.url; return text.call(this).then(function (t) { setTimeout(function () { window.readSearches.push(url); }, 0); return t; }); }; }""")
        self.open(page, self.PAGE)
        with page.expect_request(lambda r: "q=lent" in r.url):
            self.view(page, "input[type=search]").fill("lent")
        expect(self.view(page, ".rqsay")).to_have_text("Recherche…")                                         # l'état de chargement
        self.search(page, "rapide")
        expect(self.hits(page)).to_have_count(1)
        self.tmdb.slow.set()
        page.wait_for_function("window.readSearches.some(function (u) { return u.indexOf('q=lent') >= 0; })")
        self.assertEqual(self.hits(page).locator(".rqtitle").all_inner_texts(), ["Le Film Rapide"])
        self.assertEqual(self.view(page, "input[type=search]").input_value(), "rapide")

    # --- Entrées ----------------------------------------------------------------------
    def test_not_found_in_the_library_leads_to_the_request_page_with_the_text(self):
        page = self.session("alice")
        self.library_search(page, "Grand Voyage")
        link = self.view(page, "[data-key=req-notfound]")
        expect(link).to_have_text("Pas trouvé ? Demander « Grand Voyage »")
        self.assertTrue(link.evaluate("e => e.classList.contains('f')"))
        with self.searched(page) as info:
            link.click()
        self.shown(page, "#/request?q=Grand%20Voyage")
        self.assertIn("q=Grand%20Voyage", info.value.url)
        self.assertEqual(self.view(page, "input[type=search]").input_value(), "Grand Voyage")
        expect(self.hits(page)).to_have_count(1)
        self.library_search(page, "Inception")                                                               # quand la recherche trouve, rien
        self.assertEqual(self.view(page, "[data-key=req-notfound]").count(), 0)

    def test_without_a_tmdb_key_nothing_searches_for_a_film(self):
        """Sans clé, la page ne cherche rien dans TMDB : elle ne propose que l'artiste (voir TestArtistRequestsInTheUi) ; « Pas trouvé ? » n'apparaît pas."""
        self.hub.cfg.tmdb_key = ""
        self.ask("alice", 1000)
        page = self.session("alice")
        self.assertFalse(page.evaluate("Hub.session.requestSearch"))
        self.library_search(page, "Grand Voyage")
        self.assertEqual(self.view(page, "[data-key=req-notfound]").count(), 0)
        self.open(page, self.PAGE)
        self.assertEqual(self.view(page, "[data-key=rq-kind]").count(), 0)
        self.assertEqual(self.view(page, ".rqhit").count(), 0)
        self.assertEqual(self.tmdb.calls, [])

    def test_without_the_right_to_request_the_page_is_closed_and_no_entry_leads_there(self):
        from hub import accounts
        accounts.set_can_request(self.hub.db, self.bob["id"], False)
        page = self.session("bob")
        self.assertFalse(page.evaluate("Hub.session.requestSearch"))
        self.open(page, "#/requests")
        self.view(page, ".reqempty").wait_for()
        self.assertEqual(self.view(page, "[data-key=req-new]").count(), 0)
        self.library_search(page, "Grand Voyage")
        self.assertEqual(self.view(page, "[data-key=req-notfound]").count(), 0)
        self.open(page, self.PAGE)
        expect(self.view(page, "p")).to_contain_text("retiré le droit de demander")
        self.assertEqual(self.view(page, "input").count(), 0)
        self.assertEqual(page.context.request.get(self.base + "/api/requests/search?q=grand").status, 403)
        self.assertEqual(self.tmdb.calls, [])

    # --- Télécommande, téléphone, anglais ---------------------------------------------------
    def test_the_remote_alone_searches_requests_and_back_climbs_one_level(self):
        page = self.session("alice", device="tv")
        self.open(page, "#/requests")
        self.view(page, ".reqempty").wait_for()
        self.focused_key(page, "req-search")
        page.keyboard.press("ArrowUp")
        self.focused_key(page, "req-new")
        page.keyboard.press("Enter")
        self.shown(page, self.PAGE)
        self.focused_key(page, "rq-kind")                                                                   # sur la télé, le champ n'ouvre pas le clavier tout seul
        self.assertNotEqual(page.evaluate("getComputedStyle(document.activeElement).outlineStyle"), "none")   # le focus se voit
        page.keyboard.press("Enter")
        menu = self.dialog(page)
        menu.wait_for()
        page.keyboard.press("Enter")
        menu.wait_for(state="detached")
        self.focused_key(page, "rq-kind")
        self.assertIn("Films/Série", self.view(page, "[data-key=rq-kind]").inner_text())
        page.keyboard.press("ArrowLeft")
        page.wait_for_function("document.activeElement && document.activeElement.type === 'search'")
        with self.searched(page) as info:
            page.keyboard.type("grand")
            page.keyboard.press("Enter")
        self.assertNotIn("kind=", info.value.url)
        self.focused_key(page, "rq-movie-4001")                                                             # Entrée mène au premier résultat
        expect(self.hits(page)).to_have_count(3)
        page.keyboard.press("ArrowDown")
        self.focused_key(page, "rq-movie-4002")
        page.keyboard.press("ArrowUp")
        self.focused_key(page, "rq-movie-4001")
        page.keyboard.press("Enter")
        self.dialog(page).wait_for()
        page.wait_for_function("document.activeElement && document.activeElement.tagName === 'INPUT' && !!document.activeElement.closest('.veil')")
        page.keyboard.press("Escape")
        page.wait_for_function("document.activeElement && document.activeElement.tagName !== 'INPUT'")
        expect(self.dialog(page)).to_be_visible()                                                            # le premier Échap n'a fait que quitter le champ
        self.escape_the_dialog(page)
        self.focused_key(page, "rq-movie-4001")
        page.keyboard.press("ArrowUp")
        page.wait_for_function("document.activeElement && !!document.activeElement.closest('.tools')")
        if self.key(page) == "rq-kind":
            page.keyboard.press("ArrowLeft")
        page.wait_for_function("document.activeElement && document.activeElement.type === 'search'")
        page.keyboard.press("Escape")                                                                        # Retour sort d'abord du champ…
        self.focused_key(page, "rq-kind")
        self.assertTrue(page.evaluate("location.hash === '#/request'"))
        page.keyboard.press("Escape")                                                                        # … puis remonte d'une page
        self.shown(page, "#/requests")
        self.focused_key(page, "req-new")
        self.assertEqual(self.mine("alice"), [])

    def test_the_request_page_fits_a_phone(self):
        page = self.session("alice", device="phone", width=390)
        self.open(page, self.PAGE)
        self.search(page, "grand")
        expect(self.hits(page)).to_have_count(3)
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
        self.assertTrue(self.hits(page).locator("button").evaluate_all("els => els.every(e => e.getBoundingClientRect().height >= 32 && e.getBoundingClientRect().right <= 390)"))

    def test_the_request_search_is_in_english(self):
        from libraries.video.tmdb import TmdbError
        page = self.session("alice", lang="en")
        self.open(page, "#/requests")
        expect(self.view(page, "[data-key=req-new]")).to_have_text("New request")
        self.open(page, self.PAGE)
        self.assertEqual(self.view(page, "h1").inner_text(), "Request a movie, a series or an artist")
        self.assertIn("Movies/Series", self.view(page, "[data-key=rq-kind]").inner_text())
        self.search(page, "grand")
        expect(self.hits(page)).to_have_count(3)
        self.assertEqual(self.hits(page).locator(".rqkind").all_inner_texts(), ["Movie", "Movie", "Series"])
        self.assertIn("Coming soon", self.hit(page, "Le Grand Retour").inner_text())
        expect(self.title_link(self.hit(page, "Le Grand Voyage"))).to_have_attribute("aria-label", "Open “Le Grand Voyage” on TMDB (new tab)")
        self.hit(page, "Le Grand Voyage").locator("button", has_text="Request").click()
        box = self.dialog(page)
        self.assertEqual(box.locator("h3").inner_text(), "Request “Le Grand Voyage”")
        box.locator(".btn", has_text="Cancel").click()
        box.wait_for(state="detached")
        self.tmdb.error = TmdbError("panne")
        self.search(page, "voyage")
        expect(self.view(page, ".rqsay")).to_have_text("TMDB isn’t responding, try again later")
        self.tmdb.error = None
        self.library_search(page, "Grand Voyage")
        expect(self.view(page, "[data-key=req-notfound]")).to_have_text("Not found? Request “Grand Voyage”")
        self.assertEqual(page.evaluate("Hub.missing"), [])

    # --- Le titre mène à la fiche TMDB --------------------------------------------------
    def test_a_result_title_links_to_its_tmdb_page_and_its_button_still_asks(self):
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.search(page, "grand")
        expect(self.hits(page)).to_have_count(3)
        film = self.title_link(self.hit(page, "Le Grand Voyage"))
        self.assert_tmdb_link(film, "Le Grand Voyage", "https://www.themoviedb.org/movie/4001")
        self.assert_tmdb_link(self.title_link(self.hit(page, "La Grande Série")), "La Grande Série", "https://www.themoviedb.org/tv/5001")
        self.assert_opens_in_a_new_tab(page, film, "https://www.themoviedb.org/movie/4001")
        self.assertEqual(self.mine("alice"), [])                                                             # le lien ne demande rien
        self.hit(page, "Le Grand Voyage").locator("button", has_text="Demander").click()
        self.dialog(page).wait_for()

    def test_enter_lands_on_the_action_of_the_first_result_not_on_its_title(self):
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.search(page, "grand")
        expect(self.hits(page)).to_have_count(3)
        page.keyboard.press("Enter")
        self.focused_key(page, "rq-movie-4001")
        page.keyboard.press("ArrowDown")
        self.focused_key(page, "rq-movie-4002")                                                              # d'un bouton au bouton suivant, sans passer par le lien
        page.keyboard.press("ArrowLeft")
        self.focused_key(page, "tmdb-movie-4002")                                                            # le titre de la même ligne, si loin soit-il
        page.keyboard.press("ArrowRight")
        self.focused_key(page, "rq-movie-4002")
        self.view(page, "input[type=search]").focus()
        self.search(page, "personne")
        expect(self.hits(page)).to_have_count(1)
        page.keyboard.press("Enter")
        self.focused_key(page, "rq-movie-9101")                                                              # « Ouvrir », pour un titre déjà là
        self.assertIn("Ouvrir", page.evaluate("document.activeElement.textContent"))

    def test_a_declined_result_keeps_its_title_within_reach_of_the_arrows(self):
        declined = self.ask_for("bob", "movie", 4002)["id"]
        self.call("admin", f"/api/requests/{declined}/status", {"status": "declined"})
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.search(page, "grand")
        expect(self.hits(page)).to_have_count(3)
        page.keyboard.press("Enter")
        self.focused_key(page, "rq-movie-4001")
        page.keyboard.press("ArrowLeft")
        self.focused_key(page, "tmdb-movie-4001")
        page.keyboard.press("ArrowDown")
        self.focused_key(page, "tmdb-movie-4002")                                                           # sa ligne n'a pas de bouton : le titre reste une étape

    def test_on_the_tv_a_result_title_is_plain_text(self):
        page = self.session("alice", device="tv")
        self.open(page, self.PAGE)
        self.search(page, "grand")
        expect(self.hits(page)).to_have_count(3)
        expect(self.hit(page, "Le Grand Voyage").locator(".rqtitle")).to_have_text("Le Grand Voyage")
        expect(self.hits(page).locator(".what a")).to_have_count(0)

    def test_a_result_without_an_address_shows_its_title_as_text(self):
        page = self.session("alice")
        body = json.dumps({"results": [{"kind": "movie", "tmdb": 7, "title": "Sans adresse", "year": "", "date": "", "overview": ""}]})
        page.route("**/api/requests/search*", lambda route: route.fulfill(status=200, content_type="application/json", body=body))
        self.open(page, self.PAGE)
        self.search(page, "adresse")
        expect(self.hit(page, "Sans adresse").locator(".rqtitle")).to_have_text("Sans adresse")
        expect(self.hits(page).locator(".what a")).to_have_count(0)

    # --- Affiches -----------------------------------------------------------------------
    def test_the_posters_arrive_in_my_requests_once_the_task_has_run(self):
        self.ask_for("alice", "movie", 4001)
        show = self.ask_for("alice", "show", 5001)["id"]
        self.run_.wait_jobs()                                                                                # « Affiches des demandes », lancée par la création
        loaded = """() => { var imgs = document.querySelectorAll('#views > .view:not([style*="none"]) .reqrow .rqpic img');
            return imgs.length === 2 && Array.prototype.every.call(imgs, function (i) { return i.complete && i.naturalWidth > 0; }); }"""
        for name, hash in (("alice", "#/requests"), ("admin", "#/admin?tab=demandes")):
            with self.subTest(name=name):
                page = self.session(name)
                self.open(page, hash)
                self.count_rows(page, 2)
                page.wait_for_function(loaded)
                sources = self.rows(page).locator(".rqpic img").evaluate_all("els => els.map(e => e.getAttribute('src'))")
                self.assertTrue(any(s.startswith("/img/film/4001") for s in sources), sources)
                self.assertTrue(any(s.startswith(f"/img/request/{show}") for s in sources), sources)


class TestArtistRequestsInTheUi(RequestSearchCase):
    """Demander un artiste par son nom : le choix « Artiste » de la page « Demander » (un champ texte à la place de la recherche TMDB), « Mes demandes », l'Administration et l'accueil.
    Une demande d'artiste n'a ni affiche ni fiche TMDB : une case neutre avec une note de musique."""
    NAME = "Zazie Test"
    HOSTILE_NAME = "<img src=x onerror=window.pwned=1> Test"

    def ask_artist(self, name, who="alice", note=None):
        return self.call(who, "/api/requests", {"kind": "artist", "name": name, **({"note": note} if note else {})})

    def field(self, page):
        return self.view(page, "input[type=search]")

    def pick_kind(self, page, label):
        self.view(page, "[data-key=rq-kind]").click()
        self.dialog(page).locator(".opt", has_text=label).click()

    def pick_artist(self, page):
        self.pick_kind(page, "Artiste")
        expect(self.field(page)).to_have_attribute("placeholder", "Nom de l’artiste")

    def type_and_ask(self, page, name):
        """Cherche `name` (MusicBrainz simulé n'en connaît aucun) puis l'envoie tel quel : la fenêtre du message s'ouvre."""
        self.field(page).fill(name)
        self.view(page, "[data-key=rq-search]").click()
        self.view(page, "[data-key=rq-asis]").click()
        box = self.dialog(page)
        box.wait_for()
        return box

    def toast(self, page):
        return page.locator("#toast.on")

    # --- Demander ---------------------------------------------------------------
    def test_an_artist_is_asked_by_name_with_a_message_and_shows_in_my_requests(self):
        page = self.session("alice")
        self.open(page, self.PAGE)
        expect(self.view(page, "[data-key=rq-search]")).to_be_hidden()                                      # le bouton n'existe que pour un artiste
        self.pick_artist(page)
        self.assertIn("Artiste", self.view(page, "[data-key=rq-kind]").inner_text())
        box = self.type_and_ask(page, self.NAME)
        self.assertTrue(box.evaluate("e => e.classList.contains('form')"))                                  # la fenêtre des films : une famille « form »
        self.assertEqual(box.locator("h3").inner_text(), f"Demander « {self.NAME} »")
        self.assertIn("l’artiste", box.locator(".lead").inner_text())
        self.assertEqual(box.locator("input").get_attribute("maxlength"), "200")
        box.locator("input").fill("Pour   la route")
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.status, 201)
        self.assertEqual(info.value.request.post_data_json, {"kind": "artist", "name": self.NAME, "note": "Pour la route"})
        box.wait_for(state="detached")
        expect(self.toast(page)).to_have_text(f"Demandé : {self.NAME}")
        self.assertEqual([(r["kind"], r["title"], r["note"], r["status"]) for r in self.mine("alice")], [("artist", self.NAME, "Pour la route", "pending")])
        self.assertEqual(self.tmdb.calls, [])                                                               # aucune recherche : le nom n'est pas cherché
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        row = self.rows(page).first
        self.assertEqual(row.locator(".what > b").inner_text(), self.NAME)
        self.assertEqual(row.locator(".rqstatus").inner_text(), "En attente")
        self.assertEqual(row.locator(".rqnote").inner_text(), "Ton message : « Pour la route »")
        self.assertEqual(row.locator("img").count(), 0)                                                     # pas d'image cassée
        expect(row.locator(".rqpic .ic")).to_have_count(1)                                                  # une case neutre, une note de musique
        self.assertEqual(row.locator(".what a").count(), 0)                                                 # ni fiche TMDB, ni lien

    def test_the_artist_name_alone_is_enough_and_enter_in_the_field_searches_then_the_name_is_sent_as_it_is(self):
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.pick_artist(page)
        self.field(page).fill(self.NAME)
        self.field(page).press("Enter")
        expect(self.dialog(page)).to_have_count(0)                                                          # Entrée cherche : rien n'est demandé tant qu'on n'a pas choisi
        self.view(page, "[data-key=rq-asis]").click()
        box = self.dialog(page)
        box.wait_for()
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.request.post_data_json, {"kind": "artist", "name": self.NAME})            # sans message : pas de `note`
        box.wait_for(state="detached")
        self.assertEqual([r["title"] for r in self.mine("alice")], [self.NAME])

    def test_an_empty_name_is_not_sent(self):
        page = self.session("alice")
        sent = []
        page.on("request", lambda r: sent.append(r.url) if r.method == "POST" and r.url.endswith("/api/requests") else None)
        self.open(page, self.PAGE)
        self.pick_artist(page)
        self.view(page, "[data-key=rq-search]").click()
        expect(self.view(page, ".rqsay")).to_have_text("Écris le nom de l’artiste.")
        self.field(page).fill("    ")
        self.field(page).press("Enter")
        expect(self.view(page, ".rqsay")).to_have_text("Écris le nom de l’artiste.")
        expect(self.dialog(page)).to_have_count(0)                                                          # la fenêtre ne s'ouvre pas
        self.assertEqual((sent, self.mine("alice"), self.mb.asked), ([], [], []))                           # ni envoyé, ni cherché
        self.field(page).fill(self.NAME)
        expect(self.view(page, ".rqsay")).to_have_text("")                                                  # le reproche part avec la frappe

    # --- Regroupement et refus -----------------------------------------------------------
    def test_a_second_account_typing_the_same_name_otherwise_is_told_it_is_already_asked(self):
        self.ask_artist("  ZAZIE   test ", "bob", "Le message de Bob")
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.pick_artist(page)
        box = self.type_and_ask(page, "zazie test")
        self.assertNotIn("bob", page.locator("body").inner_text().lower())
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.status, 200)                                                            # rejointe, pas créée
        box.wait_for(state="detached")
        expect(self.toast(page)).to_have_text("Déjà demandé : zazie test. Tu la retrouves dans « Mes demandes ».")
        self.assertEqual([(r["title"], r["mine"]) for r in self.mine("alice")], [("ZAZIE   test", True)])    # le nom du premier demandeur reste, tel qu'il l'a tapé (espaces de bord retirés)
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        self.assertNotIn("Le message de Bob", page.content())
        self.assertNotIn("bob", self.view(page).inner_text().lower())

    def test_the_server_errors_stay_in_the_window(self):
        declined = self.ask_artist("Refusée Test", "bob")["id"]
        self.call("admin", f"/api/requests/{declined}/status", {"status": "declined", "reason": "Pas de ça ici"})
        self.hub.cfg.request_max = 1
        self.ask_artist("Une Autre", "alice")
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.pick_artist(page)
        for name, message in (("refusée TEST", "cette demande a été refusée : Pas de ça ici"), ("Troisième", "trop de demandes en attente (1)"), ("Daft  Punk", "déjà dans la médiathèque")):
            box = self.type_and_ask(page, name)
            box.locator(".btn.primary").click()
            box.locator(".formerr", has_text=message).wait_for()
            box.locator(".btn", has_text="Annuler").click()
            box.wait_for(state="detached")
        self.assertEqual([r["title"] for r in self.mine("alice")], ["Une Autre"])

    def test_the_name_errors_of_the_server_are_shown(self):
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.pick_artist(page)
        page.route(lambda url: url.endswith("/api/requests"), self.refuse(400, "nom d'artiste : aucun caractère de contrôle permis"))
        box = self.type_and_ask(page, self.NAME)
        box.locator(".btn.primary").click()
        box.locator(".formerr", has_text="nom d'artiste : aucun caractère de contrôle permis").wait_for()

    # --- Administration ----------------------------------------------------------------
    def test_the_administrator_sees_both_requesters_of_an_artist_and_the_buttons_are_unchanged(self):
        self.ask_artist(self.NAME, "alice", "Alice le veut")
        self.ask_artist("zazie TEST", "bob", "Bob aussi")
        page = self.session("admin")
        self.open(page, "#/admin?tab=demandes")
        self.count_rows(page, 1)
        row = self.rows(page).first
        self.assertEqual(row.locator(".what > b").inner_text(), self.NAME)
        self.assertIn("2 demandeurs", row.inner_text())
        people = row.locator(".rqusers li")
        expect(people).to_have_count(2)
        self.assertEqual([t.split(" · ")[0] for t in people.all_inner_texts()], ["alice", "bob"])
        self.assertIn("Alice le veut", people.nth(0).inner_text())
        self.assertIn("Bob aussi", people.nth(1).inner_text())
        self.assertEqual(row.locator("img").count(), 0)
        expect(row.locator(".rqpic .ic")).to_have_count(1)
        self.assertEqual(row.locator(".what a").count(), 0)
        self.assertEqual(row.locator("button .lbl").all_inner_texts(), ["Marquer ajouté", "Refuser", "Supprimer"])
        row.locator("button", has_text="Refuser").click()
        box = self.dialog(page)
        box.locator("input").fill("Pas pour nous")
        box.locator(".btn.primary").click()
        row.locator(".rqstatus", has_text="Refusé : Pas pour nous").wait_for()
        row.locator("button", has_text="Remettre en attente").click()
        row.locator(".rqstatus", has_text="En attente").wait_for()
        row.locator("button", has_text="Marquer ajouté").click()
        row.locator(".rqstatus", has_text="Ajouté").wait_for()
        self.assertEqual(row.locator("a:not([data-aside])").count(), 0)                                    # marquée à la main : rien à ouvrir
        alice = self.mine("alice")[0]
        self.assertEqual((alice["status"], "artist" in alice), ("added", False))

    def test_a_refusal_with_its_reason_shows_in_my_requests(self):
        rid = self.ask_artist(self.NAME)["id"]
        self.call("admin", f"/api/requests/{rid}/status", {"status": "declined", "reason": "Pas dans le budget"})
        page = self.session("alice")
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        self.assertEqual(self.rows(page).first.locator(".rqstatus").inner_text(), "Refusé : Pas dans le budget")


    # --- Arrivée --------------------------------------------------------------------------
    def arrive(self, artist):
        """Un album de `artist` apparaît dans la musique (scan) ; la médiathèque est remise comme avant à la fin du test."""
        folder = Path(self.tmp) / "srv" / "Musique" / artist
        self.addCleanup(self.rescan_music)
        self.addCleanup(shutil.rmtree, folder, True)
        fixtures.write_flac(folder / "2003 - Arrivée" / "01 - Piste.flac", "Piste", "Arrivée", artist, 1, 1, year="2003")
        self.rescan_music()

    def rescan_music(self):
        self.hub.jobs.scan(next(lib for lib in self.hub.cfg.libraries if lib.id == "musique"))
        self.run_.wait_jobs()

    def test_an_arrived_artist_is_on_the_home_and_opens_his_page(self):
        self.ask_artist("Air Test")
        self.arrive("Air Test")
        got = self.mine("alice")[0]
        address = f"#/artist/{got['artist']['lib']}/{got['artist']['id']}"
        page = self.session("alice")
        shelf = self.view(page, ".shelf.ready")
        shelf.wait_for()
        self.assertEqual(shelf.locator("h2").inner_text(), "Tes demandes sont arrivées")
        card = shelf.locator(".card")
        expect(card).to_have_count(1)
        self.assertEqual(card.locator(".t").inner_text(), "Air Test")
        self.assertTrue(card.evaluate("e => e.classList.contains('f')"))                                    # atteignable à la télécommande
        expect(card).to_have_attribute("href", address)
        self.assertEqual(card.locator("img").count(), 0)
        expect(card.locator(".poster .ic")).to_have_count(1)
        with page.expect_response(lambda r: r.url.endswith("/ack")):
            card.click()
        page.wait_for_function("location.hash.indexOf('#/artist/') === 0")
        self.assertTrue(self.mine("alice")[0]["ack"])
        page.go_back()
        self.shown(page, "#/")
        page.wait_for_function("!document.querySelector('#views > .view:not([style*=\"none\"]) .shelf.ready')")
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        expect(self.rows(page).first.locator("a", has_text="Ouvrir")).to_have_attribute("href", address)    # « Mes demandes » mène à la fiche arrivée
        self.assertEqual(self.rows(page).first.locator(".rqstatus").inner_text(), "Ajouté")

    def test_an_arrived_artist_without_a_page_opens_the_library_filtered_on_his_name(self):
        self.ask_artist("Air Test")
        self.arrive("Air Test")
        page = self.session("alice")

        def without_id(route):
            answer = route.fetch().json()
            for r in answer["requests_ready"]:
                del r["artist"]["id"]
            route.fulfill(status=200, content_type="application/json", body=json.dumps(answer))
        page.route(lambda url: url.endswith("/api/home"), without_id)
        page.reload()
        card = self.view(page, ".shelf.ready .card")
        card.wait_for()
        expect(card).to_have_attribute("href", "#/l/musique?q=Air%20Test")
        card.click()
        self.shown(page, "#/l/musique?q=Air%20Test")
        expect(self.field(page)).to_have_value("Air Test")                                                  # la bibliothèque est filtrée sur le nom
        expect(self.view(page, ".card .t")).to_have_text(["Arrivée"])

    # --- Sécurité --------------------------------------------------------------------------
    def test_a_name_with_html_stays_text_everywhere(self):
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.pick_artist(page)
        box = self.type_and_ask(page, self.HOSTILE_NAME)
        self.assertEqual(box.locator("h3").inner_text(), f"Demander « {self.HOSTILE_NAME} »")
        box.locator("input").fill(HOSTILE)
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.status, 201)
        box.wait_for(state="detached")
        expect(self.toast(page)).to_have_text(f"Demandé : {self.HOSTILE_NAME}")
        self.assertEqual(self.mine("alice")[0]["title"], self.HOSTILE_NAME)
        for name, target in (("alice", "#/requests"), ("admin", "#/admin?tab=demandes")):
            seen = self.session(name)
            self.open(seen, target)
            self.count_rows(seen, 1)
            row = self.rows(seen).first
            self.assertEqual(row.locator(".what > b").inner_text(), self.HOSTILE_NAME)
            self.assertIn(HOSTILE, row.inner_text())                                                         # le message aussi
            self.assertEqual(row.locator("img").count(), 0)
            self.assertIsNone(seen.evaluate("window.pwned"))
        self.assertIsNone(page.evaluate("window.pwned"))

    # --- La recherche dans MusicBrainz ----------------------------------------------------------
    AIR, AIR_OTHER, AIR_BARE = "a1a1a1a1-0000-4000-8000-000000000001", "a1a1a1a1-0000-4000-8000-000000000002", "a1a1a1a1-0000-4000-8000-000000000003"
    SEARCH_FAILED = "MusicBrainz ne répond pas : tu peux envoyer le nom tel quel"
    SEARCH_BUSY = "la recherche d'artistes est occupée : tu peux envoyer le nom tel quel"

    def air(self):
        """Trois « Air » dans MusicBrainz : un groupe français, un homonyme américain, et un résultat sans rien d'autre que son nom."""
        self.mb.found["air"] = [
            mb_artist(self.AIR, "Air", disambiguation="groupe français de musique électronique"),
            mb_artist(self.AIR_OTHER, "Air", type="Person", country="US", disambiguation="homonyme", **{"life-span": {"begin": "1950", "end": "1999"}}),
            {"id": self.AIR_BARE, "name": "Air"}]

    def find(self, page, text):
        """Tape `text`, clique « Chercher » et rend la réponse de la recherche."""
        self.field(page).fill(text)
        with page.expect_response(lambda r: "/api/requests/artists" in r.url) as info:
            self.view(page, "[data-key=rq-search]").click()
        return info.value

    def artist_page(self, who="alice", **options):
        page = self.session(who, **options)
        self.open(page, self.PAGE)
        self.pick_artist(page)
        return page

    def test_a_search_tells_the_namesakes_apart_and_the_chosen_one_is_asked_with_its_mbid(self):
        self.air()
        page = self.artist_page()
        reply = self.find(page, "Air")
        self.assertIn("q=Air", reply.url)
        hits = self.hits(page)
        expect(hits).to_have_count(3)
        group, person, bare = hits.nth(0), hits.nth(1), hits.nth(2)
        self.assertEqual([h.locator(".rqtitle").inner_text() for h in (group, person, bare)], ["Air", "Air", "Air"])
        for needle in ("groupe français de musique électronique", "Groupe", "France", "1995 – 2005"):
            self.assertIn(needle, group.inner_text())
        for needle in ("homonyme", "Personne", "États-Unis", "1950 – 1999"):
            self.assertIn(needle, person.inner_text())
        self.assertEqual((bare.locator(".rqsum").count(), bare.locator(".rqyear").count()), (0, 0))         # rien d'affiché de vide : ni ligne, ni tiret
        self.assertNotIn("–", bare.inner_text())
        self.assertNotIn("·", bare.inner_text())
        expect(hits.locator(".rqpic .ic")).to_have_count(3)                                                  # la case neutre à note de musique
        self.assertEqual(hits.locator("img").count(), 0)
        person.locator("button").click()
        box = self.dialog(page)
        box.wait_for()
        self.assertEqual(box.locator("h3").inner_text(), "Demander « Air »")
        box.locator("input").fill("Celui des années 50")
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.status, 201)
        self.assertEqual(info.value.request.post_data_json, {"kind": "artist", "name": "Air", "mbid": self.AIR_OTHER, "note": "Celui des années 50"})
        box.wait_for(state="detached")
        expect(self.toast(page)).to_have_text("Demandé : Air")
        expect(person.locator("button")).to_have_text("Demandé")                                             # le résultat suit, sans relancer la recherche
        self.focused_key(page, "rq-artist-" + self.AIR_OTHER)
        self.assertEqual(self.mb.asked, ["Air"])
        self.assertEqual([(r["kind"], r["title"], r["mbid"]) for r in self.mine("alice")], [("artist", "Air", self.AIR_OTHER)])
        address = f"https://musicbrainz.org/artist/{self.AIR_OTHER}"
        for name, target in (("alice", "#/requests"), ("admin", "#/admin?tab=demandes")):
            seen = self.session(name)
            self.open(seen, target)
            self.count_rows(seen, 1)
            link = self.rows(seen).first.locator(".what > b a")
            expect(link).to_have_attribute("href", address)
            expect(link).to_have_attribute("target", "_blank")
            self.assertIn("noopener", link.get_attribute("rel").split())
            expect(link).to_have_attribute("aria-label", "Ouvrir « Air » sur MusicBrainz (nouvel onglet)")
            self.assertEqual(self.rows(seen).first.locator("a[href*='themoviedb']").count(), 0)             # le lien MusicBrainz tient la place de celui de TMDB

    def test_a_search_without_result_says_so_and_the_name_is_sent_without_an_mbid(self):
        page = self.artist_page()
        self.find(page, "Zazie  Test")
        expect(self.view(page, ".rqsay")).to_have_text("Aucun artiste trouvé dans MusicBrainz pour « Zazie Test ».")
        self.assertEqual(self.hits(page).count(), 0)
        asis = self.view(page, "[data-key=rq-asis]")
        expect(asis).to_have_text("Demander « Zazie Test » tel quel")
        asis.click()
        box = self.dialog(page)
        box.wait_for()
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.request.post_data_json, {"kind": "artist", "name": "Zazie Test"})        # le nom tapé, sans mbid
        box.wait_for(state="detached")
        expect(self.toast(page)).to_have_text("Demandé : Zazie Test")
        expect(self.field(page)).to_have_value("")
        self.assertEqual(self.view(page, "[data-key=rq-asis]").count(), 0)
        self.assertEqual(["mbid" in r for r in self.mine("alice")], [False])
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        self.assertEqual(self.rows(page).first.locator(".what a").count(), 0)                               # sans mbid, pas de lien MusicBrainz

    def test_the_typed_name_can_always_be_sent_under_the_results(self):
        self.air()
        page = self.artist_page()
        self.find(page, "Air")
        expect(self.hits(page)).to_have_count(3)
        expect(self.view(page, "[data-key=rq-asis]")).to_have_text("Demander « Air » tel quel")
        self.assertEqual(self.view(page, ".rqhits > :last-child [data-key=rq-asis]").count(), 1)             # sous les résultats, pas avant

    def test_a_failing_search_shows_the_message_and_the_name_can_still_be_sent(self):
        page = self.artist_page()
        self.mb.error = enrich.MusicBrainzError("délai dépassé")
        self.find(page, "Air")
        say = self.view(page, ".rqsay")
        expect(say).to_have_text(self.SEARCH_FAILED)
        self.assertTrue(say.evaluate("e => e.classList.contains('bad')"))
        self.assertLess(say.bounding_box()["height"], 100)                                                   # une ligne de la page, pas le panneau d'erreur du lecteur qui couvre tout
        expect(self.view(page, "[data-key=rq-asis]")).to_have_text("Demander « Air » tel quel")
        self.mb.error = None
        self.view(page, "[data-key=rq-asis]").click()
        box = self.dialog(page)
        box.wait_for()
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.request.post_data_json, {"kind": "artist", "name": "Air"})
        box.wait_for(state="detached")
        self.assertEqual([r["title"] for r in self.mine("alice")], ["Air"])

    def test_a_busy_search_shows_the_message_and_the_name_can_still_be_sent(self):
        page = self.artist_page()
        page.route(lambda url: "/api/requests/artists" in url, self.refuse(503, self.SEARCH_BUSY))
        self.find(page, "Air")
        expect(self.view(page, ".rqsay")).to_have_text(self.SEARCH_BUSY)
        self.view(page, "[data-key=rq-asis]").click()
        box = self.dialog(page)
        box.wait_for()
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.request.post_data_json, {"kind": "artist", "name": "Air"})
        box.wait_for(state="detached")
        self.assertEqual([r["title"] for r in self.mine("alice")], ["Air"])

    def test_nothing_is_searched_while_typing_only_on_enter_or_the_button(self):
        self.air()
        page = self.artist_page()
        sent = []
        page.on("request", lambda r: sent.append(r.url) if "/api/requests/artists" in r.url else None)
        self.field(page).click()
        page.keyboard.type("Air", delay=120)
        page.evaluate("new Promise(done => setTimeout(done, 700))")                                          # plus que les 400 ms de la recherche de films : une frappe n'a rien lancé
        self.assertEqual((sent, self.mb.asked), ([], []))
        self.assertEqual(self.hits(page).count(), 0)
        with page.expect_response(lambda r: "/api/requests/artists" in r.url):
            page.keyboard.press("Enter")
        expect(self.hits(page)).to_have_count(3)
        self.assertEqual((len(sent), self.mb.asked), (1, ["Air"]))
        page.keyboard.type(" Test", delay=120)                                                              # retaper ne cherche pas non plus, et les résultats restent
        page.evaluate("new Promise(done => setTimeout(done, 700))")
        self.assertEqual((len(sent), self.hits(page).count()), (1, 3))

    def test_a_result_already_asked_shows_its_state_and_one_in_the_library_opens_its_page(self):
        self.mb.found["daft"] = [mb_artist(self.AIR_BARE, "Daft Punk"), mb_artist(self.AIR, "Air")]
        self.ask_artist("Air", "bob")
        page = self.artist_page()
        self.find(page, "daft")
        hits = self.hits(page)
        expect(hits).to_have_count(2)
        library, other = hits.nth(0), hits.nth(1)
        link = library.locator("a.btn")
        expect(link).to_have_text("Ouvrir la fiche")
        self.assertRegex(link.get_attribute("href"), r"^#/artist/musique/")
        self.assertEqual(library.locator("button").count(), 0)                                               # rien à demander : il est là
        self.assertEqual(library.locator(".rqstate").count(), 0)
        expect(other.locator(".rqstate")).to_have_text("Déjà demandé")                                       # un autre compte l'a demandé : ni qui, ni combien
        expect(other.locator("button")).to_have_text("Demander aussi")
        self.assertNotIn("bob", page.locator("body").inner_text().lower())
        link.click()
        page.wait_for_function("location.hash.indexOf('#/artist/musique/') === 0")

    def test_my_own_asked_result_says_so_and_can_be_withdrawn(self):
        self.air()
        self.ask_artist("Air", "alice")
        page = self.artist_page()
        self.find(page, "air")
        hits = self.hits(page)
        expect(hits).to_have_count(3)
        self.assertEqual([hits.nth(n).locator("button").inner_text().strip() for n in range(3)], ["Demandé"] * 3)      # la demande est celle du nom, pour les trois homonymes
        hits.nth(1).locator("button").click()
        box = self.dialog(page)
        box.wait_for()
        self.assertEqual(box.locator("h3").inner_text(), "Retirer ta demande ?")
        box.locator(".btn.danger").click()
        box.wait_for(state="detached")
        expect(self.toast(page)).to_have_text("Demande retirée : Air")
        expect(hits.nth(1).locator("button")).to_have_text("Demander")
        self.assertEqual(self.mine("alice"), [])

    def test_html_in_a_name_or_a_disambiguation_stays_text(self):
        self.mb.found[self.HOSTILE_NAME.casefold()] = [mb_artist(self.AIR, self.HOSTILE_NAME, disambiguation=HOSTILE)]
        page = self.artist_page()
        self.find(page, self.HOSTILE_NAME)
        hit = self.hits(page).first
        hit.wait_for()
        self.assertEqual(hit.locator(".rqtitle").inner_text(), self.HOSTILE_NAME)
        self.assertIn(HOSTILE, hit.locator(".rqsum").inner_text())
        self.assertEqual(hit.locator(".rqsum *, .rqtitle a *").count(), 0)                                     # du texte, pas des éléments
        self.assertEqual(hit.locator("img").count(), 0)
        expect(self.view(page, "[data-key=rq-asis]")).to_have_text(f"Demander « {self.HOSTILE_NAME} » tel quel")
        hit.locator("button").click()
        box = self.dialog(page)
        box.wait_for()
        self.assertEqual(box.locator("h3").inner_text(), f"Demander « {self.HOSTILE_NAME} »")
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        box.wait_for(state="detached")
        self.assertEqual(info.value.status, 201)
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        self.assertEqual(self.rows(page).first.locator(".what > b").inner_text(), self.HOSTILE_NAME)
        self.assertIsNone(page.evaluate("window.pwned"))

    def test_only_a_musicbrainz_address_becomes_a_link(self):
        self.call("alice", "/api/requests", {"kind": "artist", "name": "Air", "mbid": self.AIR})
        page = self.session("alice")
        shown = {"url": None}

        def rewrite(route):
            answer = route.fetch().json()
            for r in answer["requests"]:
                r["url"] = shown["url"]
            route.fulfill(status=200, content_type="application/json", body=json.dumps(answer))
        page.route(lambda url: url.endswith("/api/requests?mine=1"), rewrite)
        self.open(page, "#/requests")
        for bad in ("https://evil.example/artist/x", "javascript:window.pwned=1", "http://musicbrainz.org/artist/x", "https://musicbrainz.org.evil.example/x", ""):
            shown["url"] = bad
            page.reload()                                                                                    # la page redemande ses demandes, avec l'adresse de ce tour
            self.shown(page, "#/requests")
            self.count_rows(page, 1)
            self.assertEqual(self.rows(page).first.locator("a").count(), 0, bad)
        shown["url"] = "https://musicbrainz.org/artist/" + self.AIR
        page.reload()
        self.shown(page, "#/requests")
        self.count_rows(page, 1)
        expect(self.rows(page).first.locator(".what > b a")).to_have_attribute("href", shown["url"])
        self.assertIsNone(page.evaluate("window.pwned"))

    def test_on_the_tv_the_title_of_an_asked_artist_is_plain_text(self):
        self.call("alice", "/api/requests", {"kind": "artist", "name": "Air", "mbid": self.AIR})
        page = self.session("alice", device="tv")
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        self.assertEqual(self.rows(page).first.locator(".what a").count(), 0)                                # rien à y atteindre à la télécommande

    # --- Le droit retiré, sans clé TMDB ---------------------------------------------------------
    def test_without_the_right_the_closed_page_and_the_lines_speak_of_films_series_and_artists(self):
        from hub import accounts
        accounts.set_can_request(self.hub.db, self.bob["id"], False)
        page = self.session("bob")
        self.open(page, self.PAGE)
        self.assertEqual(self.view(page, "h1").inner_text(), "Demander")                                    # un titre neutre : ni film, ni artiste
        expect(self.view(page, "p")).to_have_text("L’administrateur t’a retiré le droit de demander des films, des séries ou des artistes.")
        self.open(page, "#/requests")
        expect(self.view(page, ".reqlist p.muted")).to_have_text("L’administrateur t’a retiré le droit de demander des films, des séries ou des artistes ; tes demandes déjà faites restent ici.")
        self.open(page, "#/settings?tab=compte")
        expect(self.view(page, "[data-key=my-requests]").locator("xpath=ancestor::div[contains(@class,'line')][1]")).to_contain_text("Tu ne peux plus demander de film, de série ni d’artiste ; tes demandes déjà faites restent visibles")
        english = self.session("bob", lang="en")
        self.open(english, self.PAGE)
        self.assertEqual(self.view(english, "h1").inner_text(), "Request")
        expect(self.view(english, "p")).to_have_text("The administrator took away your right to request movies, series or artists.")
        self.open(english, "#/requests")
        expect(self.view(english, ".reqlist p.muted")).to_have_text("The administrator took away your right to request movies, series or artists; the requests you already made stay here.")
        self.open(english, "#/settings?tab=compte")
        expect(self.view(english, "[data-key=my-requests]").locator("xpath=ancestor::div[contains(@class,'line')][1]")).to_contain_text("You can no longer request movies, series or artists; the requests you already made stay visible")
        self.assertEqual(english.evaluate("Hub.missing"), [])

    def test_with_a_tmdb_key_the_artist_intro_does_not_repeat_the_greyed_out_box_sentence(self):
        page = self.artist_page()
        self.assertNotIn("case grisée", self.view(page, ".intro").inner_text())

    # --- Télécommande, téléphone ---------------------------------------------------------------
    def test_the_remote_searches_goes_down_the_results_chooses_and_back_returns_to_the_field(self):
        self.air()
        page = self.session("alice", device="tv")
        self.open(page, self.PAGE)
        self.focused_key(page, "rq-kind")
        self.assertNotEqual(page.evaluate("getComputedStyle(document.activeElement).outlineStyle"), "none")   # le focus se voit
        page.keyboard.press("Enter")
        self.dialog(page).wait_for()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        self.dialog(page).wait_for(state="detached")
        self.focused_key(page, "rq-kind")
        page.keyboard.press("ArrowRight")
        self.focused_key(page, "rq-search")                                                                  # le bouton « Chercher » s'atteint aux flèches
        self.assertNotEqual(page.evaluate("getComputedStyle(document.activeElement).outlineStyle"), "none")
        page.keyboard.press("ArrowLeft")
        self.focused_key(page, "rq-kind")
        page.keyboard.press("ArrowLeft")
        page.wait_for_function("document.activeElement && document.activeElement.type === 'search'")
        page.keyboard.type("Air")
        with page.expect_response(lambda r: "/api/requests/artists" in r.url):
            page.keyboard.press("Enter")
        self.focused_key(page, "rq-artist-" + self.AIR)                                                      # Entrée mène au premier résultat
        expect(self.hits(page)).to_have_count(3)
        page.keyboard.press("ArrowDown")
        self.focused_key(page, "rq-artist-" + self.AIR_OTHER)
        page.keyboard.press("ArrowDown")
        self.focused_key(page, "rq-artist-" + self.AIR_BARE)
        page.keyboard.press("ArrowDown")
        self.focused_key(page, "rq-asis")                                                                    # puis le nom tel quel
        self.assertNotEqual(page.evaluate("getComputedStyle(document.activeElement).outlineStyle"), "none")
        page.keyboard.press("ArrowUp")
        page.keyboard.press("ArrowUp")
        self.focused_key(page, "rq-artist-" + self.AIR_OTHER)
        page.keyboard.press("Enter")                                                                         # Entrée choisit : la fenêtre du message
        box = self.dialog(page)
        box.wait_for()
        self.assertEqual(box.locator("h3").inner_text(), "Demander « Air »")
        page.wait_for_function("document.activeElement && document.activeElement.tagName === 'INPUT' && !!document.activeElement.closest('.veil')")
        page.keyboard.press("Escape")
        page.wait_for_function("document.activeElement && document.activeElement.tagName !== 'INPUT'")
        self.escape_the_dialog(page)
        self.focused_key(page, "rq-artist-" + self.AIR_OTHER)                                                # Retour ferme la fenêtre, le focus revient sur le résultat
        self.assertEqual(self.mine("alice"), [])
        page.keyboard.press("Escape")                                                                        # Retour revient au champ
        page.wait_for_function("document.activeElement && document.activeElement.type === 'search'")
        self.assertEqual(self.hits(page).count(), 3)                                                         # les résultats restent
        page.keyboard.press("Escape")                                                                        # puis sort du champ…
        self.focused_key(page, "rq-kind")
        page.keyboard.press("Escape")                                                                        # … puis remonte d'une page
        self.shown(page, "#/")

    def test_the_search_button_alone_searches_and_the_remote_goes_down_to_the_results(self):
        self.air()
        page = self.session("alice", device="tv")
        self.open(page, self.PAGE + "?kind=artist&q=Air")
        expect(self.view(page, "[data-key=rq-search]")).to_be_visible()
        self.assertEqual(self.mb.asked, [])                                                                  # une adresse ne cherche rien toute seule
        self.focused_key(page, "rq-kind")
        page.keyboard.press("ArrowRight")
        self.focused_key(page, "rq-search")
        with page.expect_response(lambda r: "/api/requests/artists" in r.url):
            page.keyboard.press("Enter")
        expect(self.hits(page)).to_have_count(3)
        self.focused_key(page, "rq-artist-" + self.AIR)                                                      # comme Entrée dans le champ : le premier résultat
        page.keyboard.press("ArrowUp")
        self.focused_key(page, "rq-search")                                                                  # et Haut revient au bouton

    def test_the_artist_results_fit_a_phone(self):
        self.mb.found["air"] = [mb_artist(self.AIR, "Air " + "très long nom " * 8, disambiguation="une précision très longue " * 8), mb_artist(self.AIR_OTHER, "Air")]
        page = self.artist_page(device="phone", width=390)
        self.find(page, "Air")
        expect(self.hits(page)).to_have_count(2)
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
        self.assertTrue(self.hits(page).locator("button").evaluate_all("els => els.every(e => e.getBoundingClientRect().height >= 32 && e.getBoundingClientRect().right <= 390)"))
        asis = self.view(page, "[data-key=rq-asis]")
        self.assertTrue(asis.evaluate("e => e.getBoundingClientRect().right <= 390 && e.getBoundingClientRect().height >= 32"))

    def test_the_artist_search_is_in_english(self):
        self.air()
        page = self.session("alice", lang="en")
        self.open(page, self.PAGE)
        self.pick_kind(page, "Artist")
        self.find(page, "Air")
        hits = self.hits(page)
        expect(hits).to_have_count(3)
        for needle in ("Artist", "Group", "France", "1995 – 2005"):
            self.assertIn(needle, hits.nth(0).inner_text())
        self.assertIn("Person", hits.nth(1).inner_text())
        self.assertIn("United States", hits.nth(1).inner_text())
        expect(self.view(page, "[data-key=rq-asis]")).to_have_text("Request “Air” as it is")
        expect(self.view(page, "[data-key=rq-search]")).to_have_text("Search")
        self.mb.error = enrich.MusicBrainzError("délai dépassé")
        self.find(page, "Air again")
        expect(self.view(page, ".rqsay")).to_have_text("MusicBrainz isn’t responding: you can send the name as it is")
        self.mb.error = None
        self.find(page, "Nobody")
        expect(self.view(page, ".rqsay")).to_have_text("No artist found in MusicBrainz for “Nobody”.")
        self.assertEqual(page.evaluate("Hub.missing"), [])

    # --- Droits, films, séries -------------------------------------------------------------
    def test_without_a_tmdb_key_the_page_offers_the_artist_alone(self):
        self.hub.cfg.tmdb_key = ""
        page = self.session("alice")
        self.assertFalse(page.evaluate("Hub.session.requestSearch"))
        self.open(page, "#/requests")
        self.view(page, ".reqempty").wait_for()
        self.view(page, "[data-key=req-new]").click()
        self.shown(page, self.PAGE)
        self.assertEqual(self.view(page, "h1").inner_text(), "Demander un artiste")
        self.assertIn("Un film qui manque à une saga, ou à la filmographie d’une personne, se demande depuis sa case grisée.", self.view(page, ".intro").inner_text())      # le seul moyen de demander un film
        self.assertEqual(self.view(page, "[data-key=rq-kind]").count(), 0)                                   # un seul choix : pas de menu
        expect(self.field(page)).to_have_attribute("placeholder", "Nom de l’artiste")
        box = self.type_and_ask(page, self.NAME)
        with self.sent(page) as info:
            box.locator(".btn.primary").click()
        self.assertEqual(info.value.status, 201)
        box.wait_for(state="detached")
        self.assertEqual([r["title"] for r in self.mine("alice")], [self.NAME])
        self.assertEqual(self.tmdb.calls, [])

    def test_going_back_to_films_restores_the_search_and_a_film_is_still_asked(self):
        page = self.session("alice")
        searches = []
        page.on("request", lambda r: searches.append(r.url) if "/api/requests/search" in r.url else None)
        self.open(page, self.PAGE)
        self.pick_artist(page)
        self.field(page).fill("grand")
        self.field(page).press("Enter")                                                                      # en mode artiste, Entrée cherche dans MusicBrainz, jamais dans TMDB
        self.view(page, "[data-key=rq-asis]").wait_for()
        self.assertEqual((searches, self.tmdb.calls, self.mb.asked), ([], [], ["grand"]))
        with self.searched(page):
            self.pick_kind(page, "Films/Série")                                                              # revenir aux titres relance la recherche du texte tapé
        expect(self.field(page)).to_have_attribute("placeholder", "Titre d’un film ou d’une série")
        expect(self.view(page, "[data-key=rq-search]")).to_be_hidden()
        expect(self.view(page, "[data-key=rq-asis]")).to_have_count(0)                                       # les résultats d'artistes sont partis
        voyage = self.hit(page, "Le Grand Voyage")
        voyage.locator("button").click()
        box = self.dialog(page)
        with self.sent(page) as sent:
            box.locator(".btn.primary").click()
        self.assertEqual(sent.value.status, 201)
        self.assertEqual([(r["kind"], r["tmdb"]) for r in self.mine("alice")], [("movie", 4001)])

    def test_the_menu_only_offers_films_and_series_together_or_an_artist(self):
        page = self.session("alice")
        self.open(page, self.PAGE)
        self.assertEqual(self.view(page, "h1").inner_text(), "Demander un film, une série ou un artiste")
        choice = self.view(page, "[data-key=rq-kind]")
        expect(choice).to_contain_text("Films/Série")
        choice.click()
        menu = self.dialog(page)
        expect(menu).to_have_class(re.compile(r"\bchoice\b"))
        expect(menu.locator(".opt")).to_have_text(["Films/Série", "Artiste"])

    # --- Télécommande, anglais ---------------------------------------------------------------
    def test_the_remote_alone_asks_an_artist(self):
        page = self.session("alice", device="tv")
        self.open(page, self.PAGE)
        self.focused_key(page, "rq-kind")
        page.keyboard.press("Enter")
        menu = self.dialog(page)
        menu.wait_for()
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        menu.wait_for(state="detached")
        self.focused_key(page, "rq-kind")
        page.keyboard.press("ArrowLeft")
        page.wait_for_function("document.activeElement && document.activeElement.type === 'search'")
        page.keyboard.type(self.NAME)
        page.keyboard.press("Enter")
        self.focused_key(page, "rq-asis")                                                                   # aucun résultat : Entrée mène au nom tel quel
        page.keyboard.press("Enter")
        box = self.dialog(page)
        box.wait_for()
        self.assertEqual(box.locator("h3").inner_text(), f"Demander « {self.NAME} »")
        page.wait_for_function("document.activeElement && document.activeElement.tagName === 'INPUT' && !!document.activeElement.closest('.veil')")      # le message, prêt à être tapé
        page.keyboard.press("Escape")
        page.wait_for_function("document.activeElement && document.activeElement.tagName !== 'INPUT'")
        self.escape_the_dialog(page)
        self.assertEqual(self.mine("alice"), [])                                                            # rien n'est demandé
        self.focused_key(page, "rq-asis")                                                                   # le focus revient sur ce qui avait ouvert la fenêtre
        page.keyboard.press("Escape")
        page.wait_for_function("document.activeElement && document.activeElement.type === 'search'")             # Retour revient au champ

    def test_the_artist_request_is_in_english(self):
        self.ask_artist(self.NAME, "bob")
        page = self.session("alice", lang="en")
        self.open(page, self.PAGE)
        self.assertEqual(self.view(page, "h1").inner_text(), "Request a movie, a series or an artist")
        self.view(page, "[data-key=rq-kind]").click()
        expect(self.dialog(page).locator(".opt")).to_have_text(["Movies/Series", "Artist"])
        self.dialog(page).locator(".opt", has_text="Artist").click()
        expect(self.field(page)).to_have_attribute("placeholder", "Artist name")
        self.view(page, "[data-key=rq-search]").click()
        expect(self.view(page, ".rqsay")).to_have_text("Type the artist’s name.")
        box = self.type_and_ask(page, self.NAME.lower())
        self.assertEqual(box.locator("h3").inner_text(), f"Request “{self.NAME.lower()}”")
        self.assertIn("the artist", box.locator(".lead").inner_text())
        box.locator(".btn.primary").click()
        expect(self.toast(page)).to_have_text(f"Already requested: {self.NAME.lower()}. You will find it in “My requests”.")
        self.open(page, "#/requests")
        self.count_rows(page, 1)
        self.assertEqual(page.evaluate("Hub.missing"), [])
        admin = self.session("admin", lang="en")
        self.open(admin, "#/admin?tab=demandes")
        self.count_rows(admin, 1)
        self.assertEqual(admin.evaluate("Hub.missing"), [])


class TestRecommendationsInTheUi(unittest.TestCase):
    """« Parce que tu as aimé <titre> » à l'accueil : un rayon par ancre, juste après « Reprendre », arrivé sans déplacer le focus ; « Pourquoi cette suggestion ? » et « Pas intéressé » dans le menu « … » ;
    une carte notée « Je n'aime pas » quitte aussi « Pas encore vu » ; le réglage `home_recommend` masque le rayon sans appeler la route.

    Un serveur avec comptes (`alice` et `bob`) ; deux ancres possibles, « Ancre Polar » (réalisée par « Réal Polar », 1974) et « Ancre Western » (« Réal Western »), cinq voisins chacune,
    et des films sans rien en commun (aucune particularité ne doit être portée par trop de films). Avis, progression et réglages sont remis à zéro entre deux tests.
    """
    PASSWORD = "motdepasse12"
    ROUTE = "/api/recommendations"
    EVERY_REASON = [{"kind": "director", "value": "Réal Polar"}, {"kind": "actor", "value": "Acteur Polar"}, {"kind": "genre", "value": "Polar"},
                    {"kind": "saga", "value": "Saga Polar"}, {"kind": "decade", "value": "1970"}]

    @classmethod
    def setUpClass(cls):
        if not (sync_playwright and fixtures.FFMPEG):
            raise unittest.SkipTest("Playwright ou ffmpeg absent")
        from hub import accounts
        cls.tmp = tempfile.mkdtemp()
        cls.run_ = Running(cls.tmp, password="secret")
        cls.hub = cls.run_.hub
        cls.base = f"http://127.0.0.1:{cls.run_.port}"
        db = cls.hub.db
        items = [dict(r) for r in db.query("SELECT * FROM items WHERE lib='films'")]
        entries = [dict(r) for r in db.query("SELECT * FROM entries WHERE lib='films'")]
        model = next(i for i in items if i["type"] == "movie" and any(e["item_id"] == i["id"] for e in entries))
        file = next(e for e in entries if e["item_id"] == model["id"])

        def film(ident, title, directors=(), actors=(), genres=(), year=""):
            meta = {"directors": list(directors), "actors": [{"name": a, "role": ""} for a in actors]}
            return {**model, "id": ident, "title": title, "sort": title.casefold(), "letter": title[:1].upper(), "grp": "", "year": year, "added": 100,
                    "genres": json.dumps(list(genres)), "meta": json.dumps(meta), "summary": ""}
        made = [film("ancrepolar", "Ancre Polar", ["Réal Polar"], ["Acteur Polar"], ["Polar"], "1974"),
                film("polar1", "Polar Un", ["Réal Polar"], ["Acteur Polar"], [], "2001"),
                film("polar2", "Polar Deux", ["Réal Polar"], [], [], "1976"),
                film("polar3", "Polar Trois", ["Réal Polar"], [], ["Polar"], "2005"),
                film("polar4", "Polar Quatre", ["Réal Polar"], [], [], "2010"),
                film("polar5", "Polar Cinq", ["Réal Polar"], [], [], "2012"),
                film("ancrewestern", "Ancre Western", ["Réal Western"], [], [], "1990")] \
            + [film(f"western{n}", f"Western {n}", ["Réal Western"], [], [], "1950") for n in range(1, 6)] \
            + [film(f"autre{n:02d}", f"Autre {n:02d}", [], [], [f"Genre {n}"]) for n in range(24)]
        files = [{**file, "id": "v" + it["id"], "item_id": it["id"], "rel": it["id"] + "/film.mkv"} for it in made]
        db.replace_library("films", items + made, entries + files)
        cls.resume = (file["id"], file["duration"] or 100)                                    # un film à entamer : le rayon « Reprendre »
        cls.alice = accounts.create(db, "alice", cls.PASSWORD)
        cls.bob = accounts.create(db, "bob", cls.PASSWORD)
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.run_.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        from hub import prefs
        db = self.hub.db
        db.execute("DELETE FROM ratings")
        db.execute("DELETE FROM progress")
        for who in (self.alice, self.bob):
            prefs.save(db, who["id"], {"home_recommend": "show", "home_latest": "show", "home_unseen": "show"})
        self.errors = []
        self.pages = []

    def tearDown(self):
        for context in self.pages:
            context.close()
        self.assertEqual(self.errors, [], "erreurs JavaScript")

    def test_a_long_shelf_is_cut_to_the_rows_of_the_account(self):
        self.like("alice", "ancrepolar", "ancrewestern")

        def long_shelves(route):
            data = route.fetch().json()
            for shelf in data["shelves"]:
                shelf["items"] = [{**shelf["items"][0], "id": f"{shelf['anchor']['id']}{n}"} for n in range(48)]
            route.fulfill(json=data)
        page, _ = self.opened("alice", setup=lambda p: p.route("**" + self.ROUTE, long_shelves))
        expect(self.shelves(page)).to_have_count(2)
        wanted = 2 * columns_of(self.view(page, ".shelf.recommend .grid").first)
        for n in range(2):
            expect(self.shelves(page).nth(n).locator(".card")).to_have_count(wanted)

    # --- Aides ---------------------------------------------------------------
    def opened(self, name, lang=None, setup=None):
        """Une page connectée en tant que `name`, arrivée sur l'accueil, et la réponse de `GET /api/recommendations` que l'accueil a demandée.
        `setup(page)` est appelé avant la connexion (une route interceptée)."""
        context = self.browser.new_context(viewport={"width": 1280, "height": 900})
        self.pages.append(context)
        if lang:
            context.add_cookies([{"name": "hub_lang", "value": lang, "url": self.base}])
            context.add_init_script(f"localStorage.setItem('hub.lang', JSON.stringify('{lang}'))")
        page = context.new_page()
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" and "Failed to load resource" not in m.text else None)
        watch_requests(self, page)
        if setup:
            setup(page)
        page.goto(self.base + "/login")
        page.fill("input[name=user]", name)
        page.fill("input[type=password]", self.PASSWORD)
        with page.expect_response(lambda r: r.url.endswith(self.ROUTE)) as info:
            page.keyboard.press("Enter")
        page.wait_for_selector("#nav .link", state="attached")
        return page, info.value

    def token(self, name):
        req = urllib.request.Request(self.base + "/api/token", data=json.dumps({"user": name, "password": self.PASSWORD}).encode(), headers={"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req))["token"]

    def call(self, name, path, body=None):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None, headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.token(name)})
        return json.load(urllib.request.urlopen(req))

    def like(self, name, *idents, value="up"):
        for ident in idents:
            self.call(name, f"/api/item/{ident}/rating", {"rating": value})

    def view(self, page, selector=""):
        return page.locator(f"#views > .view:visible {selector}".strip())

    def shelves(self, page):
        return self.view(page, ".shelf.recommend")

    def titles(self, page):
        return self.view(page, ".shelf h2").all_inner_texts()

    def every_reason(self, route):
        """La réponse du serveur, la première carte expliquée par les cinq sortes de particularités."""
        data = route.fetch().json()
        data["shelves"][0]["items"][0]["why"] = self.EVERY_REASON
        route.fulfill(json=data)

    def menu(self, page, card):
        """Ouvre le menu « … » de la carte à la souris et rend les libellés de ses entrées."""
        card.hover()
        card.locator(".qbtn").click()
        page.locator(".veil .menu.choice").wait_for()
        return page.locator(".veil .opt .lbl").all_inner_texts()

    def pick(self, page, label):
        page.locator(".veil .opt", has=page.locator(".lbl", has_text=re.compile("^" + re.escape(label) + "$"))).click()

    def arrow_to(self, page, text):
        """Descend aux flèches dans le menu ouvert jusqu'à l'entrée `text`, puis Entrée."""
        for _ in range(12):
            if text in page.evaluate("document.activeElement.textContent"):
                break
            page.keyboard.press("ArrowDown")
        self.assertIn(text, page.evaluate("document.activeElement.textContent"))
        page.keyboard.press("Enter")

    def active(self, page):
        return page.evaluate("(() => { var e = document.activeElement; if (!e || e === document.body) return null; var s = e.closest('.shelf');"
                             " return {key: e.getAttribute('data-key'), cls: e.className, shelf: s ? s.className : null, inView: !!e.closest('#views > .view:not([style*=\"none\"])')}; })()")

    def shown(self, page, hash):
        page.wait_for_function("h => { var c = window.Hub.current(); return !!c && c.hash === h && c.el.style.display !== 'none'; }", arg=hash)

    # --- Le rayon ---------------------------------------------------------------
    def test_two_liked_films_bring_their_shelves_right_after_resume_with_the_usual_cards(self):
        entry, total = self.resume
        self.hub.db.save_progress(self.alice["id"], entry, total / 3, total, False)
        self.like("alice", "ancrepolar", "ancrewestern")
        self.like("alice", "polar1", value="mid")
        page, reply = self.opened("alice")
        data = reply.json()
        self.assertEqual(len(data["shelves"]), 2)
        self.shelves(page).nth(1).wait_for()
        titles = self.titles(page)
        self.assertEqual(titles[0], "Reprendre")
        self.assertEqual(titles[1:3], ["Parce que tu as aimé " + s["anchor"]["title"] for s in data["shelves"]])      # juste après « Reprendre », dans l'ordre du serveur
        self.assertEqual(titles[3], "Nouveautés")
        for shelf, given in zip(self.shelves(page).all(), data["shelves"]):
            cards = shelf.locator(".card")
            self.assertEqual(cards.evaluate_all("els => els.map(e => e.getAttribute('data-key'))"), [i["id"] for i in given["items"]])
            self.assertTrue(cards.evaluate_all("els => els.every(e => e.tagName === 'A' && e.classList.contains('f') && e.querySelector('.poster') && e.querySelector('.qbtn'))"))
            self.assertEqual(shelf.locator(".qual").count(), sum(1 for i in given["items"] if i.get("quality")))          # la qualité, comme sur les autres cartes
        polar = self.shelves(page).filter(has_text="Ancre Polar")
        self.assertEqual(polar.locator(".card[data-key=polar1] .badge.mine").get_attribute("data-rating"), "mid")       # la pastille d'avis aussi
        self.assertEqual(page.evaluate("Hub.missing"), [])

    def test_arriving_on_an_untouched_home_the_shelf_takes_the_focus_and_the_page_stays_at_the_top(self):
        """Personne n'a encore bougé : le focus que l'accueil avait posé de lui-même (la première nouveauté) passe à la première suggestion, et la page reste en haut, sur « Bonjour »."""
        self.like("alice", "ancrepolar", "ancrewestern")
        held, flow = [], {"hold": True}
        page, _ = self.opened("alice")
        page.set_viewport_size({"width": 1280, "height": 520})
        page.route("**" + self.ROUTE, lambda r: held.append(r) if flow["hold"] else r.continue_())
        with page.expect_request(lambda r: r.url.endswith(self.ROUTE)):
            page.reload()
        page.wait_for_function("document.activeElement && document.activeElement.closest('.shelf.latest')")      # avant : la première nouveauté, posée par l'accueil
        self.assertEqual(page.evaluate("scrollY"), 0)
        flow["hold"] = False
        held[0].continue_()
        self.shelves(page).nth(1).wait_for()
        first = self.shelves(page).first.locator(".card").first
        where = self.active(page)
        self.assertEqual((where["key"], "recommend" in (where["shelf"] or "")), (first.get_attribute("data-key"), True))      # la même carte peut être aussi dans « Nouveautés »
        self.assertEqual(page.evaluate("scrollY"), 0)                                                     # « Bonjour » reste en vue
        self.assertTrue(page.evaluate("(() => { var r = document.querySelector('#views > .view:not([style*=\"none\"]) .greeting').getBoundingClientRect(); return r.top >= 0; })()"))

    def test_a_focused_card_pushed_down_by_the_arriving_shelves_stays_focused_and_in_view(self):
        """Une carte que la personne a choisie (ici, aux flèches) garde le focus et reste en vue quand les suggestions arrivent au-dessus."""
        self.like("alice", "ancrepolar", "ancrewestern")
        held, flow = [], {"hold": True}
        page, _ = self.opened("alice")
        page.set_viewport_size({"width": 1280, "height": 520})
        page.route("**" + self.ROUTE, lambda r: held.append(r) if flow["hold"] else r.continue_())
        with page.expect_request(lambda r: r.url.endswith(self.ROUTE)):
            page.reload()
        first = self.view(page, ".shelf.latest .card").first
        first.wait_for()
        page.wait_for_function("document.activeElement && document.activeElement.closest('.shelf.latest')")
        page.keyboard.press("ArrowRight")                                                                 # la personne a bougé
        key = page.evaluate("document.activeElement.getAttribute('data-key')")
        self.assertNotEqual(key, first.get_attribute("data-key"))
        self.assertEqual(self.shelves(page).count(), 0)
        flow["hold"] = False
        held[0].continue_()
        self.shelves(page).nth(1).wait_for()                                                             # les rayons sont arrivés, au-dessus de la carte
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('data-key')"), key)             # le focus n'a pas bougé
        self.assertTrue(page.evaluate("(() => { var r = document.activeElement.getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight; })()"))     # et la carte est restée en vue

    def test_shelves_arriving_on_a_home_of_tiles_take_the_place_of_the_sentence_and_the_tiles(self):
        """Les suggestions sont du contenu : arrivées sur un accueil sans autre rayon, elles remplacent la phrase et les tuiles des bibliothèques, et le focus d'une tuile passe à leur première carte."""
        self.call("alice", "/api/me/settings", {"home_latest": "hide", "home_unseen": "hide"})
        self.like("alice", "ancrepolar", "ancrewestern")
        held, flow = [], {"hold": True}
        page, _ = self.opened("alice")
        page.route("**" + self.ROUTE, lambda r: held.append(r) if flow["hold"] else r.continue_())
        with page.expect_request(lambda r: r.url.endswith(self.ROUTE)):
            page.reload()
        self.view(page, ".libtiles-note").wait_for()                                                       # avant : la phrase et les tuiles, la première avec le focus
        page.wait_for_function("document.activeElement && document.activeElement.classList.contains('libtile')")
        flow["hold"] = False
        held[0].continue_()
        self.shelves(page).nth(1).wait_for()
        self.assertEqual(self.view(page, ".libtiles-note").count(), 0)
        self.assertEqual(self.view(page, ".libtiles").count(), 0)
        first = self.shelves(page).first.locator(".card").first
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('data-key')"), first.get_attribute("data-key"))

    def test_shelves_arriving_on_a_home_that_has_other_shelves_never_bring_tiles(self):
        """Avec « Pas encore vu » à côté des suggestions, l'accueil n'a jamais de tuiles, ni avant ni après leur arrivée."""
        self.call("alice", "/api/me/settings", {"home_latest": "hide"})
        self.like("alice", "ancrepolar", "ancrewestern")
        page, _ = self.opened("alice")
        self.shelves(page).nth(1).wait_for()
        self.view(page, ".shelf.unseen .card").first.wait_for()
        self.assertEqual(self.view(page, ".libtiles").count(), 0)
        self.assertEqual(self.view(page, ".libtiles-note").count(), 0)

    def test_with_a_single_liked_film_there_is_no_shelf(self):
        self.like("alice", "ancrepolar")
        page, reply = self.opened("alice")
        self.assertEqual(reply.json(), {"shelves": []})
        self.view(page, ".shelf.latest .card").first.wait_for()
        self.assertEqual(self.shelves(page).count(), 0)

    def test_the_shelf_is_hidden_in_the_settings_and_the_route_is_then_never_called(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        page, _ = self.opened("alice")
        self.shelves(page).first.wait_for()
        page.goto(self.base + "/#/settings?tab=preferences")
        line = self.view(page, ".panel .line").filter(has=page.locator("b", has_text=re.compile("^Parce que tu as aimé…$")))
        self.assertIn("Sur la page d’accueil : Affiché", line.inner_text())
        line.locator("button", has_text="Changer").click()
        page.locator(".menu .opt .lbl", has_text="Masqué").click()
        line.filter(has_text="Masqué").wait_for()
        self.assertEqual(self.call("alice", "/api/me/settings")["settings"]["home_recommend"], "hide")
        page.add_init_script("window.__calls = []; (function () { var f = window.fetch; window.fetch = function (u) { window.__calls.push(String(u)); return f.apply(this, arguments); }; })();")
        page.goto(self.base + "/#/")
        page.reload()                                                                               # l'espion n'est posé qu'au chargement d'une page
        self.view(page, ".shelf.latest .card").first.wait_for()                                     # l'accueil est dessiné : la route serait déjà partie
        calls = page.evaluate("window.__calls")
        self.assertIn("/api/home", calls)
        self.assertEqual([c for c in calls if self.ROUTE in c], [])
        self.assertEqual(self.shelves(page).count(), 0)
        self.call("alice", "/api/me/settings", {"home_recommend": "show"})                          # remontré : il revient
        page.reload()
        self.shelves(page).first.wait_for()

    def test_a_failing_route_leaves_the_home_as_it_is(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        page, reply = self.opened("alice", setup=lambda p: p.route("**" + self.ROUTE, lambda r: r.fulfill(status=500, json={"error": "panne des suggestions"})))
        self.assertEqual(reply.status, 500)
        self.view(page, ".shelf.latest .card").first.wait_for()
        self.assertEqual(self.shelves(page).count(), 0)
        self.assertNotIn("panne", page.locator("body").inner_text())                                   # ni rayon vide, ni message
        self.assertEqual(self.view(page, ".blank").count(), 0)
        self.assertEqual(self.view(page, ".libtiles").count(), 0)

    def test_a_late_answer_never_lands_on_the_page_now_shown(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        held, flow = [], {"hold": True}
        page, _ = self.opened("alice")
        page.route("**" + self.ROUTE, lambda r: held.append(r) if flow["hold"] else r.continue_())
        with page.expect_request(lambda r: r.url.endswith(self.ROUTE)):
            page.reload()
        self.view(page, ".shelf.latest .card").first.wait_for()
        page.evaluate("location.hash = '#/l/films'")
        self.shown(page, "#/l/films")
        self.view(page, ".card").first.wait_for()
        self.view(page, ".card").first.focus()
        before = self.active(page)
        self.assertEqual(len(held), 1)
        flow["hold"] = False
        with page.expect_event("requestfinished", predicate=lambda r: r.url.endswith(self.ROUTE)):
            held[0].continue_()
        page.evaluate("new Promise(r => setTimeout(r))")                                                  # la réponse est traitée par la page
        self.assertEqual(self.shelves(page).count(), 0)                                                   # rien sur la bibliothèque
        self.assertEqual(self.active(page), before)                                                      # et le focus n'a pas bougé
        with page.expect_request(lambda r: r.url.endswith(self.ROUTE)):                                   # l'accueil mis en cache se redessine au retour : les anciens rayons partent, la route est redemandée
            page.go_back()
        self.shown(page, "#/")
        self.shelves(page).nth(1).wait_for()                                                             # de retour à l'accueil : les rayons, une seule fois
        self.assertEqual(self.shelves(page).count(), 2)

    # --- Le menu « … » -------------------------------------------------------------
    def test_why_this_suggestion_lists_what_the_film_shares_in_full_words(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        page, reply = self.opened("alice", setup=lambda p: p.route("**" + self.ROUTE, self.every_reason))
        first = reply.json()["shelves"][0]
        card = self.shelves(page).first.locator(".card").first
        card.wait_for()
        options = self.menu(page, card)
        self.assertIn("Pourquoi cette suggestion ?", options)
        self.assertIn("Pas intéressé", options)
        self.assertEqual(options.count("Mon avis"), 1)                                                   # l'avis du lot 7 reste, une seule fois
        self.pick(page, "Pourquoi cette suggestion ?")
        box = page.locator(".veil .menu")
        box.locator("h3", has_text="Pourquoi cette suggestion ?").wait_for()
        self.assertTrue(box.evaluate("e => e.classList.contains('confirm')"))                             # la famille « confirm » de docs/popups.md
        self.assertEqual(box.locator("p.lead").all_inner_texts(), ["Parce que tu as aimé " + first["anchor"]["title"], "Même réalisateur : Réal Polar", "Même acteur : Acteur Polar",
                                                                   "Même genre : Polar", "Même saga : Saga Polar", "Même époque : années 1970"])
        page.keyboard.press("Escape")
        box.wait_for(state="detached")
        self.assertEqual(self.shelves(page).first.locator(".card").count(), len(first["items"]))       # rien n'est retiré, rien n'est noté
        self.assertIsNone(self.call("alice", "/api/item/" + first["items"][0]["id"]).get("rating"))

    def test_the_reasons_the_server_gives_are_written_out(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        page, reply = self.opened("alice")
        shelf = reply.json()["shelves"][0]
        given = shelf["items"][0]
        self.menu(page, self.shelves(page).first.locator(".card").first)
        self.pick(page, "Pourquoi cette suggestion ?")
        names = {"director": "Même réalisateur : ", "actor": "Même acteur : ", "genre": "Même genre : ", "saga": "Même saga : "}
        wanted = [names[w["kind"]] + w["value"] if w["kind"] in names else "Même époque : années " + w["value"] for w in given["why"]]
        self.assertTrue(wanted)
        self.assertEqual(page.locator(".veil .menu.confirm p.lead").all_inner_texts()[1:], wanted)

    def test_not_interested_rates_the_film_down_and_takes_its_card_away_at_once(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        page, reply = self.opened("alice")
        shelf = self.shelves(page).first
        shelf.locator(".card").first.wait_for()
        first = reply.json()["shelves"][0]
        gone = first["items"][1]["id"]
        page.evaluate("window.__same = 1")                                                               # pas de rechargement
        self.menu(page, shelf.locator(f".card[data-key={gone}]"))
        with page.expect_response(lambda r: r.url.endswith(f"/api/item/{gone}/rating")):
            self.pick(page, "Pas intéressé")
        shelf.locator(f".card[data-key={gone}]").wait_for(state="detached")
        self.assertEqual(shelf.locator(".card").count(), len(first["items"]) - 1)
        self.assertEqual(self.view(page, f".card[data-key={gone}]").count(), 0)                           # ni ici, ni dans « Pas encore vu »
        self.assertEqual(self.call("alice", "/api/item/" + gone)["rating"], "down")
        self.assertEqual(page.evaluate("window.__same"), 1)

    def test_a_refused_rating_is_shown_in_french_and_the_card_stays(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        page, reply = self.opened("alice", setup=lambda p: p.route("**/rating", lambda r: r.fulfill(status=500, json={"error": "avis refusé pour le moment"})))
        card = self.shelves(page).first.locator(".card").first
        card.wait_for()
        self.menu(page, card)
        self.pick(page, "Pas intéressé")
        page.locator("#toast.on", has_text="avis refusé pour le moment").wait_for()
        self.assertEqual(self.shelves(page).first.locator(".card").count(), len(reply.json()["shelves"][0]["items"]))

    def test_when_the_last_shelf_is_emptied_the_home_shows_the_libraries_and_the_focus_goes_to_the_first(self):
        self.call("alice", "/api/me/settings", {"home_latest": "hide"})                                   # « Pas encore vu » sera le seul rayon
        kept = {}

        def one_card(route):
            data = route.fetch().json()
            for lib in data["libraries"]:
                if "unseen" in lib:
                    kept.setdefault("id", next((u["id"] for u in lib["unseen"] if lib["id"] == "films"), None) or kept.get("id"))
                    lib["unseen"] = [u for u in lib["unseen"] if u["id"] == kept.get("id")]
            route.fulfill(json=data)
        page, _ = self.opened("alice", setup=lambda p: p.route("**/api/home", one_card))
        card = self.view(page, ".shelf.unseen .card")
        card.wait_for()
        self.assertEqual(self.view(page, ".shelf").count(), 1)
        card.focus()
        page.keyboard.press("ContextMenu")
        page.locator(".veil .menu.choice").wait_for()
        self.arrow_to(page, "Mon avis")
        page.locator(".veil .menu.choice h3", has_text="Mon avis").wait_for()
        self.arrow_to(page, "Je n’aime pas")
        tile = self.view(page, ".libtiles a.libtile").first
        tile.wait_for()                                                                                      # jamais un accueil réduit à « Bonjour »
        self.assertEqual(self.view(page, ".shelf").count(), 0)
        page.wait_for_function("document.activeElement === document.querySelector('#views > .view:not([style*=\"none\"]) .libtiles a.libtile')")

    def test_a_card_rated_not_liked_leaves_the_unseen_shelf_at_once(self):
        page, _ = self.opened("alice")
        shelf = self.view(page, ".shelf.unseen[data-lib=films]")
        card = shelf.locator(".card").first
        card.wait_for()
        key, count = card.get_attribute("data-key"), shelf.locator(".card").count()
        page.evaluate("window.__same = 1")
        self.menu(page, card)
        self.pick(page, "Mon avis")
        page.locator(".veil .menu.choice h3", has_text="Mon avis").wait_for()
        self.pick(page, "Je n’aime pas")
        shelf.locator(f".card[data-key='{key}']").wait_for(state="detached")
        self.assertEqual(shelf.locator(".card").count(), count)                                   # la suivante, jusque-là coupée, prend sa place
        self.assertEqual(self.call("alice", "/api/item/" + key)["rating"], "down")
        self.assertEqual(page.evaluate("window.__same"), 1)

    def test_an_emptied_shelf_disappears_and_the_focus_goes_to_a_neighbour(self):
        self.like("alice", "ancrepolar", "ancrewestern")

        def one_each(route):
            data = route.fetch().json()
            for shelf in data["shelves"]:
                shelf["items"] = shelf["items"][:1]
            route.fulfill(json=data)
        page, reply = self.opened("alice", setup=lambda p: p.route("**" + self.ROUTE, one_each))
        self.shelves(page).nth(1).wait_for()
        lone = reply.json()["shelves"][0]["items"][0]["id"]
        self.shelves(page).first.locator(".card").focus()
        page.keyboard.press("ContextMenu")                                                                  # la touche « Menu » de la télécommande
        page.locator(".veil .menu.choice").wait_for()
        self.arrow_to(page, "Pas intéressé")
        self.view(page, f".shelf.recommend .card[data-key={lone}]").wait_for(state="detached")
        self.assertEqual(self.shelves(page).count(), 1)                                                   # le rayon vidé a disparu
        where = self.active(page)
        self.assertIsNotNone(where)                                                                          # jamais dans le vide
        self.assertTrue(where["inView"])
        self.assertIn("f", where["cls"].split())

    def test_the_remote_reaches_the_cards_and_the_menu_and_back_closes_the_window(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        page, _ = self.opened("alice")
        self.shelves(page).nth(1).wait_for()
        for _ in range(12):                                                                                  # des flèches seulement, jusqu'à une carte du rayon
            where = self.active(page)
            if where and "recommend" in (where["shelf"] or ""):
                break
            page.keyboard.press("ArrowUp")
        where = self.active(page)
        self.assertIn("recommend", where["shelf"])
        look = page.evaluate("(() => { var s = getComputedStyle(document.activeElement); return s.outlineStyle + '|' + s.boxShadow; })()")
        self.assertNotEqual(look, "none|none")                                                              # le focus se voit
        start = where["key"]
        page.keyboard.press("ArrowRight")
        self.assertNotEqual(self.active(page)["key"], start)                                               # les flèches parcourent le rayon
        page.keyboard.press("ArrowLeft")
        self.assertEqual(self.active(page)["key"], start)
        page.keyboard.press("ContextMenu")
        page.locator(".veil .menu.choice").wait_for()
        self.arrow_to(page, "Pourquoi cette suggestion ?")
        box = page.locator(".veil .menu.confirm")
        box.wait_for()
        page.keyboard.press("Escape")                                                                       # Retour ferme la fenêtre
        box.wait_for(state="detached")
        page.wait_for_function("k => document.activeElement && document.activeElement.getAttribute('data-key') === k", arg=start)     # le focus revient sur la carte
        page.keyboard.press("ContextMenu")
        page.locator(".veil .menu.choice").wait_for()
        self.arrow_to(page, "Pas intéressé")
        self.view(page, f".shelf.recommend .card[data-key={start}]").wait_for(state="detached")
        where = self.active(page)
        self.assertIsNotNone(where)
        self.assertIn("recommend", where["shelf"])                                                        # une voisine du même rayon
        self.assertNotEqual(where["key"], start)

    # --- Les comptes, la langue -------------------------------------------------------
    def test_another_account_sees_nothing_of_the_first(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        page, reply = self.opened("bob")
        self.assertEqual(reply.json(), {"shelves": []})
        self.view(page, ".shelf.latest .card").first.wait_for()
        self.assertEqual(self.shelves(page).count(), 0)
        self.assertNotIn("Ancre", " ".join(self.titles(page)))
        mine, _ = self.opened("alice")
        self.shelves(mine).nth(1).wait_for()

    def test_the_shelf_its_menu_and_its_window_are_in_english(self):
        self.like("alice", "ancrepolar", "ancrewestern")
        page, reply = self.opened("alice", lang="en", setup=lambda p: p.route("**" + self.ROUTE, self.every_reason))
        first = reply.json()["shelves"][0]
        self.shelves(page).nth(1).wait_for()
        self.assertEqual(self.shelves(page).first.locator("h2").inner_text(), "Because you liked " + first["anchor"]["title"])
        options = self.menu(page, self.shelves(page).first.locator(".card").first)
        self.assertIn("Why this suggestion?", options)
        self.assertIn("Not interested", options)
        self.pick(page, "Why this suggestion?")
        box = page.locator(".veil .menu.confirm")
        box.wait_for()
        self.assertEqual(box.locator("h3").inner_text(), "Why this suggestion?")
        self.assertEqual(box.locator("p.lead").all_inner_texts(), ["Because you liked " + first["anchor"]["title"], "Same director: Réal Polar", "Same actor: Acteur Polar",
                                                                   "Same genre: Polar", "Same saga: Saga Polar", "Same era: the 1970s"])
        page.keyboard.press("Escape")
        box.wait_for(state="detached")
        page.goto(self.base + "/#/settings?tab=preferences")
        self.view(page, ".panel .line b").filter(has_text=re.compile("^Because you liked…$")).wait_for()
        self.assertEqual(page.evaluate("Hub.missing"), [])


class FakePage:
    """Une page qui ne garde que ses écouteurs : de quoi simuler les événements du navigateur sans navigateur."""

    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler


def refused(url, failure="net::ERR_NO_BUFFER_SPACE"):
    return types.SimpleNamespace(url=url, method="GET", failure=failure)


class TestFailedRequestsNote(unittest.TestCase):
    """Les requêtes que le navigateur n'a pas pu finir sont notées, et rejoignent le rapport d'un test déjà en échec (elles n'en font échouer aucun)."""

    def report_of(self, fails, failure="net::ERR_NO_BUFFER_SPACE"):
        """Le rapport d'un test qui voit une page signaler une requête refusée et une annulée, puis échoue (ou non). Défini ici : la découverte ne doit pas le prendre pour un vrai test."""
        class Probe(unittest.TestCase):
            def runTest(case):
                page = FakePage()
                watch_requests(case, page)
                page.handlers["requestfailed"](refused("http://127.0.0.1:1/i18n.js", failure))
                page.handlers["requestfailed"](refused("http://127.0.0.1:1/vieille-page", "net::ERR_ABORTED"))
                if fails:
                    case.fail("exprès")
        out = io.StringIO()
        result = unittest.TextTestRunner(stream=out, verbosity=0).run(Probe())
        return result, out.getvalue()

    def test_a_failing_test_report_names_the_request_the_browser_could_not_finish(self):
        result, text = self.report_of(True)
        self.assertEqual((len(result.failures), len(result.errors)), (1, 0))
        self.assertIn("http://127.0.0.1:1/i18n.js", text)
        self.assertIn("net::ERR_NO_BUFFER_SPACE", text)
        self.assertIn("exprès", text)                                          # la vraie cause reste dite

    def test_a_port_exhaustion_is_explained_with_where_to_check_it(self):
        """`ERR_NO_BUFFER_SPACE` est Windows à court de ports éphémères : le rapport le dit et nomme l'événement du journal Système qui confirme l'heure."""
        _, text = self.report_of(True)
        self.assertIn("Tcpip", text)
        self.assertIn("4231", text)

    def test_another_failure_gets_no_such_explanation(self):
        _, text = self.report_of(True, "net::ERR_CONNECTION_REFUSED")
        self.assertIn("net::ERR_CONNECTION_REFUSED", text)
        self.assertNotIn("4231", text)

    def test_a_cancelled_request_is_not_noted(self):
        _, text = self.report_of(True)
        self.assertNotIn("vieille-page", text)

    def test_a_passing_test_is_left_alone(self):
        result, text = self.report_of(False)
        self.assertTrue(result.wasSuccessful())
        self.assertNotIn("i18n.js", text)

    @unittest.skipUnless(sync_playwright, "Playwright absent")
    def test_the_browser_reports_a_refused_request_and_a_cancelled_one(self):
        """Avec un vrai navigateur : une route qui refuse laisse une note (adresse et motif), une route qui annule n'en laisse pas."""
        page_html = '<img src="/refusee.png"><img src="/annulee.png">'

        def serve(route):
            url = route.request.url
            if url.endswith("/refusee.png"):
                route.abort()
            elif url.endswith("/annulee.png"):
                route.abort("aborted")
            else:
                route.fulfill(body=page_html, content_type="text/html")
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            seen = []
            page.on("requestfailed", lambda request: seen.append(request.url))      # tout ce que le navigateur signale, notes ou non
            watch_requests(self, page)
            page.route("http://faux.test/**", serve)
            page.goto("http://faux.test/")
            for _ in range(50):
                if len(seen) >= 2:
                    break
                page.wait_for_timeout(100)
            browser.close()
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(self.failed_requests), 1)
        self.assertIn("http://faux.test/refusee.png", self.failed_requests[0])
        self.assertIn("net::ERR_FAILED", self.failed_requests[0])


if __name__ == "__main__":
    unittest.main()
