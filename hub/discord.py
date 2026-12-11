"""Le bot Discord (music-bot, un projet à part) qui joue la bibliothèque musicale dans un salon vocal : media_hub relaie, le navigateur ne lui parle jamais (son jeton ne quitte pas le serveur).

HUB_DISCORD_URL et HUB_DISCORD_TOKEN ; sans l'un des deux, l'intégration est éteinte. Le chemin envoyé au bot est celui de la base (`entries.rel`, `meta.folder` d'un album) :
relatif à la racine de la bibliothèque musicale, qui est aussi la racine du bot (`/music` dans son conteneur), séparé par « / ».
Un essai de 5 s par appel ; le bot injoignable, ou qui répond autre chose que ce que le contrat prévoit, est un 502.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

TIMEOUT = 5             # secondes : la personne attend devant son bouton
RELAYED = (404, 409)    # les refus du bot qui parlent à la personne (chemin hors de son index, aucun salon vocal) : relayés tels quels

DISABLED = "le bot Discord n'est pas configuré sur ce serveur"
UNREACHABLE = "le bot Discord ne répond pas"
REFUSED = "le bot Discord a refusé la demande ({status})"


class BotError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def enabled(cfg):
    return bool(cfg.discord_url and cfg.discord_token)


def call(cfg, method, path, body=None):
    """La réponse JSON du bot à `method path` ({} si elle est vide, comme le 204 de /api/stop) ; BotError sinon."""
    if not enabled(cfg):
        raise BotError(503, DISABLED)
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {cfg.discord_token}", **({"Content-Type": "application/json"} if data else {})}
    request = urllib.request.Request(cfg.discord_url.rstrip("/") + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as reply:
            raw = reply.read()
    except urllib.error.HTTPError as e:
        if e.code in RELAYED:
            raise BotError(e.code, _error_of(e) or REFUSED.format(status=e.code)) from None
        raise BotError(502, REFUSED.format(status=e.code)) from None          # un 401 du bot (mauvais jeton) n'est pas celui de la session : il ne doit pas renvoyer la personne à la connexion
    except (OSError, ValueError):                                              # URLError, délai dépassé, connexion refusée, URL mal formée
        raise BotError(502, UNREACHABLE) from None
    try:
        return json.loads(raw) if raw.strip() else {}
    except ValueError:
        raise BotError(502, UNREACHABLE) from None


def _error_of(e):
    """Le message `{"error": ...}` d'un refus du bot, ou "" ."""
    try:
        found = json.loads(e.read() or b"{}")
    except (OSError, ValueError):
        return ""
    return str(found.get("error") or "") if isinstance(found, dict) else ""


def play(cfg, path):
    """Met `path` (un morceau, ou le dossier d'un album) dans la file du bot ; `{"queued": n}`."""
    return call(cfg, "POST", "/api/play", {"path": path, "voiceChannelId": None})        # None : le salon où il est déjà, sinon son salon par défaut


def status(cfg):
    """L'état du bot ; l'identifiant du salon passe en texte (64 bits : un nombre JavaScript le perdrait), le chemin complet dans son conteneur ne sort pas."""
    out = call(cfg, "GET", "/api/status")
    if out.get("voiceChannelId") is not None:
        out["voiceChannelId"] = str(out["voiceChannelId"])
    for track in [out.get("current")] + list(out.get("queue") or []):
        if isinstance(track, dict):
            track.pop("fullPath", None)
    return out


def reload_after_scan(cfg, libs, log):
    """Après le scan de `libs` : le bot relit sa bibliothèque s'il y en avait une de musique. Un échec se note au journal de la tâche, il ne fait pas échouer le scan."""
    if not any(lib.kind == "music" for lib in libs) or not enabled(cfg):
        return
    try:
        log(f"Bot Discord : {call(cfg, 'POST', '/api/reload').get('tracks', '?')} morceau(x) relu(s).")
    except BotError as e:
        log(f"Bot Discord : bibliothèque pas relue ({e.message}).")
