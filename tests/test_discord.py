"""Le relais vers le bot Discord (music-bot) : un faux bot sur la machine, les routes appelées comme le fait le navigateur.

Le navigateur ne parle qu'au hub ; le hub envoie au bot le chemin de la base (jamais un chemin du client), avec le jeton, et rend ses refus (404, 409) tels quels.
"""

from __future__ import annotations

import dataclasses
import json
import socket
import sqlite3
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.rig import call
from tests.test_server_routes import RouteCase
from tests.test_server_views import entry, item
from hub import accounts, config, discord
from hub import db as database

TOKEN = "jeton-du-bot"
CHANNEL = 123456789012345678901          # plus de 53 bits : un nombre JavaScript le perdrait


class FakeBot(BaseHTTPRequestHandler):
    """Répond `answers[chemin]` ((statut, corps)) et note chaque requête dans `seen`."""
    answers, seen = {}, []

    def handle_one(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        self.seen.append((self.command, self.path, self.headers.get("Authorization"), body))
        status, answer = self.answers.get(self.path, (404, {"error": "introuvable"}))
        raw = answer if isinstance(answer, bytes) else b"" if answer is None else json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = handle_one

    def log_message(self, *args):
        pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class DiscordCase(RouteCase):
    kind = "music"

    def setUp(self):
        super().setUp()
        self.fill([item("al", "album", meta={"folder": "Daft Punk/2001 - Discovery"}), item("mv")],
                  [entry("t1", "al", kind="audio", rel="Daft Punk/2001 - Discovery/01 - One More Time.flac"), entry("v1", "mv")])
        self.bot = ThreadingHTTPServer(("127.0.0.1", 0), type("Bot", (FakeBot,), {"answers": {}, "seen": []}))
        threading.Thread(target=self.bot.serve_forever, daemon=True).start()
        self.addCleanup(self.bot.server_close)
        self.addCleanup(self.bot.shutdown)
        self.hub.cfg.discord_url = f"http://127.0.0.1:{self.bot.server_port}/"
        self.hub.cfg.discord_token = TOKEN

    @property
    def seen(self):
        return self.bot.RequestHandlerClass.seen

    def answer(self, path, status, body):
        self.bot.RequestHandlerClass.answers[path] = (status, body)


class TestPlay(DiscordCase):
    def test_a_track_is_sent_by_its_path_in_the_library_with_the_token(self):
        self.answer("/api/play", 200, {"queued": 1})
        reply = self.post("/api/discord/play/entry/t1")
        self.assertEqual((reply.status, reply.json()), (200, {"queued": 1}))
        self.assertEqual(self.seen, [("POST", "/api/play", f"Bearer {TOKEN}", {"path": "Daft Punk/2001 - Discovery/01 - One More Time.flac", "voiceChannelId": None})])

    def test_an_album_is_sent_by_its_folder(self):
        self.answer("/api/play", 200, {"queued": 12})
        self.assertEqual(self.post("/api/discord/play/item/al").json(), {"queued": 12})
        self.assertEqual(self.seen[0][3]["path"], "Daft Punk/2001 - Discovery")

    def test_the_bot_refusals_keep_their_status_and_message(self):
        for status, message in ((404, "chemin inconnu du bot"), (409, "aucun salon vocal")):
            with self.subTest(status=status):
                self.answer("/api/play", status, {"error": message})
                reply = self.post("/api/discord/play/entry/t1")
                self.assertEqual((reply.status, reply.json()["error"]), (status, message))

    def test_a_bot_that_does_not_answer_is_a_502(self):
        self.hub.cfg.discord_url = f"http://127.0.0.1:{free_port()}"
        _, reply = call(self.hub, "POST", "/api/discord/play/entry/t1", {})
        self.assertEqual((reply.status, reply.json()["error"]), (502, discord.UNREACHABLE))

    def test_an_answer_that_is_not_json_is_a_502(self):
        self.answer("/api/play", 200, b"<html>")
        reply = self.post("/api/discord/play/entry/t1")
        self.assertEqual((reply.status, reply.json()["error"]), (502, discord.UNREACHABLE))

    def test_a_refusal_that_is_not_json_keeps_its_status(self):
        self.answer("/api/play", 404, b"<html>")
        reply = self.post("/api/discord/play/entry/t1")
        self.assertEqual((reply.status, reply.json()["error"]), (404, discord.REFUSED.format(status=404)))

    def test_a_token_refused_by_the_bot_is_a_502_not_a_401(self):
        self.answer("/api/play", 401, {"error": "unauthorized"})
        self.assertEqual(self.post("/api/discord/play/entry/t1").status, 502)          # un 401 renverrait la personne à la page de connexion

    def test_only_a_track_or_an_album_of_a_music_library_is_played(self):
        self.assertEqual(self.post("/api/discord/play/entry/v1").status, 400)
        self.assertEqual(self.post("/api/discord/play/item/mv").status, 400)
        self.assertEqual(self.post("/api/discord/play/entry/inconnu").status, 404)
        self.assertEqual(self.seen, [])

    def test_an_audio_file_of_a_library_that_is_not_music_is_refused(self):
        self.hub.cfg.libraries[0] = dataclasses.replace(self.lib, kind="movies")
        self.assertEqual(self.post("/api/discord/play/entry/t1").status, 400)
        self.assertEqual(self.seen, [])

    def test_an_album_without_a_folder_is_refused(self):
        self.fill([item("al", "album", meta={"folder": ""})], [])
        self.assertEqual(self.post("/api/discord/play/item/al").status, 400)          # un chemin vide serait toute la bibliothèque
        self.assertEqual(self.seen, [])

    def test_an_account_that_cannot_play_the_library_cannot_send_it(self):
        accounts.create(self.db, "root", "motdepasse12", role="admin")
        bob = accounts.create(self.db, "bob", "motdepasse12")
        accounts.set_rights(self.db, bob["id"], ["lib"], {"lib": {"play": False}})
        self.answer("/api/play", 200, {"queued": 1})
        self.assertEqual(self.post("/api/discord/play/entry/t1", headers=self.hub.cookie(bob)).status, 403)
        self.assertEqual(self.get("/api/discord/status", headers=self.hub.cookie(bob)).status, 403)
        self.assertEqual(self.post("/api/discord/stop", headers=self.hub.cookie(bob)).status, 403)
        self.assertEqual(self.seen, [])


class TestRight(DiscordCase):
    """Le droit « Discord » d'un compte : donné par défaut, retiré par l'administrateur sans toucher à l'écoute dans le hub."""
    ROUTES = (("GET", "status"), ("POST", "play/entry/t1"), ("POST", "play/item/al"), ("POST", "skip"), ("POST", "stop"), ("POST", "pause"), ("POST", "resume"))

    def setUp(self):
        super().setUp()
        self.boss = accounts.create(self.db, "boss", "motdepasse12")
        self.bob = accounts.create(self.db, "bob", "motdepasse12")
        for path in ("play", "status", "skip", "stop", "pause", "resume"):
            self.answer(f"/api/{path}", 200, {})

    def ask(self, method, path, row):
        return call(self.hub, method, f"/api/discord/{path}", {} if method == "POST" else None, headers=self.hub.cookie(row))[1]

    def set_right(self, value, uid=None, by=None):
        return self.post(f"/api/user/{uid or self.bob['id']}/discord", {"discord": value}, headers=self.hub.cookie(by or self.boss))

    def state(self, row):
        return self.get("/api/state", headers=self.hub.cookie(row)).json()

    def test_an_account_has_the_right_by_default(self):
        self.assertTrue(self.state(self.bob)["discord"])
        self.assertTrue(self.state(self.bob)["user"]["can_discord"])
        for method, path in self.ROUTES:
            with self.subTest(path=path):
                self.assertEqual(self.ask(method, path, self.bob).status, 200)

    def test_without_the_right_every_route_is_refused_and_listening_stays_open(self):
        reply = self.set_right(False)
        self.assertEqual((reply.status, reply.json()["can_discord"]), (200, False))
        for method, path in self.ROUTES:
            with self.subTest(path=path):
                reply = self.ask(method, path, self.bob)
                self.assertEqual((reply.status, reply.json()["error"]), (403, "tu n'as pas le droit d'utiliser le bot Discord"))
        self.assertEqual(self.seen, [])
        state = self.state(self.bob)
        self.assertEqual((state["discord"], state["user"]["can_discord"], state["libraries"][0]["play"]), (False, False, True))
        self.assertTrue(self.state(self.boss)["discord"])
        self.assertTrue(self.set_right(True).json()["can_discord"])
        self.assertEqual(self.ask("POST", "skip", self.bob).status, 200)

    def test_only_an_administrator_changes_it_with_a_boolean_and_never_for_an_administrator(self):
        self.assertEqual(self.set_right(False, by=self.bob).status, 403)
        for wrong in (None, 0, "false"):
            self.assertEqual(self.set_right(wrong).status, 400, wrong)
        self.assertEqual(self.set_right(False, uid=self.boss["id"]).status, 400)
        self.assertEqual(self.set_right(False, uid="inconnu").status, 404)
        self.assertTrue(self.state(self.bob)["discord"])

    def test_a_base_in_version_12_gives_the_right_to_every_account_and_keeps_the_rest(self):
        path = self.root / "ancienne.db"
        db = database.Database(path)
        accounts.create(db, "boss", "motdepasse12")
        alice = accounts.create(db, "alice", "motdepasse12")
        accounts.set_can_request(db, alice["id"], False)
        db.save_progress(alice["id"], "e1", 12.5, 100, False)
        db.connection().close()
        conn = sqlite3.connect(path)
        conn.executescript("ALTER TABLE users DROP COLUMN can_discord; UPDATE kv SET value='12' WHERE key='schema';")
        conn.close()
        db = database.Database(path)
        self.assertEqual((db.kv_get("schema"), database.SCHEMA_VERSION), (13, 13))
        self.assertEqual([tuple(r) for r in db.query("SELECT name, can_request, can_discord FROM users ORDER BY name")], [("alice", 0, 1), ("boss", 1, 1)])
        self.assertEqual([tuple(r) for r in db.query("SELECT entry_id, position FROM progress")], [("e1", 12.5)])


class TestRemote(DiscordCase):
    def test_the_status_carries_the_channel_as_text_and_not_the_full_path(self):
        track = {"id": 1, "relativePath": "a.flac", "fullPath": "/music/a.flac", "title": "A"}
        self.answer("/api/status", 200, {"current": track, "paused": False, "queue": [dict(track)], "voiceChannelId": CHANNEL})
        out = self.get("/api/discord/status").json()
        self.assertEqual(out["voiceChannelId"], str(CHANNEL))
        self.assertNotIn("fullPath", out["current"])
        self.assertNotIn("fullPath", out["queue"][0])

    def test_skip_stop_pause_and_resume_are_relayed(self):
        self.answer("/api/skip", 200, {"skipped": True})
        self.answer("/api/stop", 204, None)
        self.answer("/api/pause", 200, {"ok": False})
        self.answer("/api/resume", 200, {"ok": True})
        self.assertEqual(self.post("/api/discord/skip").json(), {"skipped": True})
        self.assertEqual(self.post("/api/discord/stop").json(), {})
        self.assertEqual(self.post("/api/discord/pause").json(), {"ok": False})
        self.assertEqual(self.post("/api/discord/resume").json(), {"ok": True})
        self.assertEqual([path for _, path, _, _ in self.seen], ["/api/skip", "/api/stop", "/api/pause", "/api/resume"])

    def test_only_these_commands_are_relayed(self):
        self.assertEqual(self.post("/api/discord/reload").status, 404)


class TestDisabled(DiscordCase):
    def test_without_url_or_token_nothing_reaches_the_bot_and_the_button_is_hidden(self):
        for url, token in (("", TOKEN), (self.hub.cfg.discord_url, "")):
            with self.subTest(url=url, token=token):
                self.hub.cfg.discord_url, self.hub.cfg.discord_token = url, token
                self.assertFalse(self.get("/api/state").json()["discord"])
                self.assertEqual(self.post("/api/discord/play/entry/t1").status, 503)
                self.assertEqual(self.get("/api/discord/status").status, 503)
        self.assertEqual(self.seen, [])

    def test_the_state_says_when_it_is_on(self):
        self.assertTrue(self.get("/api/state").json()["discord"])

    def test_the_settings_come_from_the_environment(self):
        cfg = config.load({"HUB_SRV": str(self.root), "HUB_DISCORD_URL": " http://nas:8095 ", "HUB_DISCORD_TOKEN": TOKEN})
        self.assertEqual((cfg.discord_url, cfg.discord_token), ("http://nas:8095", TOKEN))
        self.assertFalse(discord.enabled(config.load({"HUB_SRV": str(self.root)})))


class TestReloadAfterScan(DiscordCase):
    def test_a_music_scan_asks_the_bot_to_reload(self):
        self.answer("/api/reload", 200, {"tracks": 42})
        log = []
        discord.reload_after_scan(self.hub.cfg, [self.lib], log.append)
        self.assertEqual([path for _, path, _, _ in self.seen], ["/api/reload"])
        self.assertIn("42", log[0])

    def test_a_failure_is_only_logged(self):
        self.hub.cfg.discord_url = f"http://127.0.0.1:{free_port()}"
        log = []
        discord.reload_after_scan(self.hub.cfg, [self.lib], log.append)          # ne lève pas
        self.assertIn(discord.UNREACHABLE, log[0])

    def test_a_scan_without_music_does_not_call_the_bot(self):
        discord.reload_after_scan(self.hub.cfg, [config.Library("films", "Films", "movies", self.root)], [].append)
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
