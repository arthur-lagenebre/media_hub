"""De quoi appeler le gestionnaire HTTP sans réseau : une requête en mémoire, la réponse relue telle qu'elle serait écrite sur la connexion."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import threading
import types
from unittest import mock

from tests import fixtures
from hub import accounts, config, inbox
from hub.activity import Activity

fixtures.REPO  # noqa: B018  (rend `libraries` importable)
config.use_media_library(fixtures.REPO)

from hub.db import Database  # noqa: E402
from hub.sagas import Sagas  # noqa: E402
from hub.server import app  # noqa: E402
from hub import artist_search, request_search  # noqa: E402


class Reply:
    """Ce que le gestionnaire a écrit : statut, en-têtes (clés en minuscules) et corps."""

    def __init__(self, raw):
        head, _, self.body = raw.partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        self.status = int(lines[0].split()[1])
        self.pairs = [(key.lower(), value) for key, _, value in (line.partition(": ") for line in lines[1:])]
        self.headers = dict(self.pairs)

    def json(self):
        return json.loads(self.body)


class MiniHub(app.Hub):
    """Le Hub sans ses fils ni ses images : une vraie base, les vraies méthodes, rien d'autre."""

    def __init__(self, root, libraries=(), **cfg):
        self.db = Database(root / "hub.db")
        data = root / "data"
        data.mkdir(exist_ok=True)
        limits = {"inbox": data / "inbox", "inbox_keep_free": 0, "inbox_max_uploads": 2, "request_max": 20, "discord_url": "", "discord_token": ""}
        self.cfg = types.SimpleNamespace(data=data, libraries=list(libraries), web=root / "web", max_streams=2, ffmpeg="", ffprobe="", tmdb_key="", repo=None, admin="", **{**limits, **cfg})
        cfg = self.cfg          # pas `self` dans la lambda : sans ce cycle, le hub (et sa base, voir Database.__del__) se libère dans le fil du test
        cfg.library = lambda ident: next((lib for lib in cfg.libraries if lib.id == ident), None)
        self.images, self.jobs = mock.MagicMock(), mock.MagicMock()
        self.jobs.busy.return_value = self.jobs.blocking.return_value = False
        self.sagas = Sagas(data / "sagas.json")
        self.throttle = accounts.Throttle()
        self.inbox = inbox.Inbox(self.cfg, self.db)
        self.finder = request_search.Finder(self.cfg)
        self.artist_finder = artist_search.Finder(self.cfg)
        self.streams = threading.BoundedSemaphore(2)
        self.active = 0
        self.active_lock = threading.Lock()
        self.activity = Activity()
        self.secret = "ab" * 32
        self.started = 0.0

    def cookie(self, row):
        return {"Cookie": f"hub={self.session_token(row)}"}


class Rig(app.Handler):
    """Un gestionnaire sans connexion : la requête donnée, la réponse dans `wfile`."""

    def __init__(self, hub, method="GET", target="/", body=b"", headers=None):
        self.hub = hub
        self.command, self.path = method, target
        self.request_version, self.requestline = "HTTP/1.1", f"{method} {target} HTTP/1.1"
        self.client_address = ("127.0.0.1", 50000)
        message = http.client.HTTPMessage()
        sent = {"Content-Length": str(len(body))} if body or method == "POST" else {}
        for key, value in {**sent, **(headers or {})}.items():
            message[key] = value
        self.headers = message
        self.rfile, self.wfile = io.BytesIO(body), io.BytesIO()
        self.connection = mock.MagicMock()
        self.close_connection = False
        self.routes = app.ROUTES
        self.user = None
        self.body_taken = False
        self.stderr = ""

    def reply(self):
        raw = self.wfile.getvalue()
        return Reply(raw) if raw else None


def call(hub, method, target, body=None, headers=None, rig=Rig):
    """(le gestionnaire, la réponse) d'une requête passée par `dispatch`, avec le journal d'erreurs relevé."""
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else (body or b"")
    handler = rig(hub, method, target, data, headers)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        handler.dispatch()
    handler.stderr = err.getvalue()
    return handler, handler.reply()
