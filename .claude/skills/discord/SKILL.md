---
name: discord
description: >
  Pilote le bot Discord music-bot par l'API du hub : jouer un album ou un
  morceau dans le salon vocal, voir ce qui joue, pause, reprise, suivant, stop.
  Use only when the user runs /discord (`/discord` ou `/discord état`,
  `/discord <album>`, `/discord <album> / <morceau>`, `/discord pause|reprendre|suivant|stop`).
disable-model-invocation: true
---

# discord

Le bot ne se pilote **que par le hub** (`/api/discord/…`, voir `docs/api.md`, « Bot Discord ») : comme le navigateur, on ne parle jamais au bot directement et on ne touche pas à `HUB_DISCORD_TOKEN`. Taper `/discord …` vaut accord pour **cette** commande sur le bot en service, pas pour les suivantes.

## Connexion au hub

- `HUB_URL` : l'adresse du hub (par défaut `http://127.0.0.1:8080`).
- `HUB_API_TOKEN` : un jeton de session du hub (`POST /api/token`, voir `docs/api.md`, « Authentification »), que l'utilisateur pose lui-même dans son environnement. Sans comptes sur le serveur (mode ouvert), il n'en faut pas.

Chaque appel passe par `curl -sS -w '\n%{http_code}'`, avec `-H "Authorization: Bearer $HUB_API_TOKEN"` quand la variable existe. Le jeton s'écrit **toujours** `$HUB_API_TOKEN`, jamais en clair : ne l'affiche pas, ne le demande pas dans la conversation, et ne demande jamais de mot de passe. Un 401 veut dire qu'il manque ou qu'il a expiré : dis à l'utilisateur de le régénérer et arrête-toi.

D'abord, `GET /api/state` : si `discord` vaut `false`, regarde `user.can_discord` : à `false`, l'administrateur a retiré à ce compte le droit « Discord » ; sinon le bot n'est pas configuré sur ce hub (`HUB_DISCORD_URL` et `HUB_DISCORD_TOKEN`, voir le README) ; dis-le et arrête-toi.

## Commandes

| Tapé | Appel |
|---|---|
| `/discord`, `/discord état` | `GET /api/discord/status` |
| `/discord pause` | `POST /api/discord/pause` |
| `/discord reprendre` | `POST /api/discord/resume` |
| `/discord suivant` | `POST /api/discord/skip` |
| `/discord stop` | `POST /api/discord/stop` (vide toute la file du salon, pas seulement ce que tu y as mis) |
| `/discord <album>` | voir « Jouer » |
| `/discord <album> / <morceau>` | voir « Jouer » |

Les `POST` partent avec le corps `{}` et `Content-Type: application/json`.

## Jouer

1. `GET /api/search?q=<album>` (texte encodé dans l'URL). Ne garde que les éléments de `type` `album` des bibliothèques de `kind` `music`.
2. **Un seul album** dont le titre correspond (sans casse ni accents), ou un seul résultat : c'est lui. **Plusieurs** : montre-les (`title`, artiste `grp`, `year`) et demande lequel ; ne choisis pas au hasard. **Aucun** : dis-le.
3. Sans `/ <morceau>` : `POST /api/discord/play/item/<id de l'album>`.
4. Avec `/ <morceau>` : `GET /api/item/<id de l'album>`, cherche dans `entries` le titre qui correspond, de la même façon (un seul, sinon demande), puis `POST /api/discord/play/entry/<id du fichier>`.

## Rendre compte

En une ou deux lignes, en français :

- jouer : « <album ou morceau> : n morceau(x) ajouté(s) à la file Discord » (`queued` de la réponse) ;
- état : le morceau en cours (`current.title`, « en pause » si `paused`), puis la file (`queue`, 10 titres au plus, et le nombre restant) ; rien en cours ni en attente : « rien ne joue » ;
- pause, reprise : `ok` à `false` veut dire que le bot n'est dans aucun salon ; suivant : `skipped` à `false`, rien à passer ;
- une erreur : son code et le message `error` du hub, tels quels (404 et 409 viennent du bot : chemin inconnu de son index, aucun salon vocal ; 502 : bot injoignable ; 403 : le compte n'a pas le droit « Discord », ou pas celui de lire la musique).

## Garde-fous

- Seulement les routes `/api/discord/…`, `/api/state`, `/api/search` et `/api/item/<id>` : rien d'autre sur le hub, et jamais l'adresse du bot.
- Une commande tapée, une commande envoyée : pas d'enchaînement (« stop puis album ») que l'utilisateur n'a pas écrit.
- Rien ne change dans le dépôt.
