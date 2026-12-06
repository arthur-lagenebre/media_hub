---
name: deliver
description: >
  Livre le travail en cours : vérifications, branche, commits, push et pull
  request au format du dépôt. Use only when the user runs /deliver or explicitly
  asks to commit, push or open a PR.
disable-model-invocation: true
---

# deliver

Le dépôt avance par **branches thématiques** (`accueil`, `titre-invisible`, `apercu-compter`…) fusionnées par pull request sur `main` (`Merge pull request #81 from arthur-lagenebre/titre-invisible`). `/deliver` vaut accord de l'utilisateur pour pousser et ouvrir **cette** PR, pas les suivantes.

## Étapes

1. **Vérifier** : la CI (`tests.yml`) relance toute la suite du serveur sur chaque PR, en Python 3.14 et 3.15, mais pas l'interface (Chromium). En local, `/deliver` ne lance donc que ce que la CI ne lance pas, en parallèle, d'après les fichiers que la PR touche (`git diff --name-only main...HEAD` plus `git status --short`) :

   | La PR touche… | En local |
   |---|---|
   | `hub/**` (serveur ou interface) | `python -m tests.parallel tests.test_ui tests.test_labels_ui tests.test_popups tests.test_i18n`, plus les autres modules de `tests/` que la PR modifie |
   | `tests/**`, sans `hub/` | `python -m tests.parallel <les modules modifiés>` |
   | seulement la doc, `.claude/`, `deploy/` ou `.github/` | rien : la CI suffit |

   L'interface se lance même quand seul le serveur change : ses tests voient les régressions du serveur qui se répercutent à l'écran. Rapporte le résultat exact (nombre de tests, échecs, erreurs, **sautés**) et ne continue pas si un point bloque. Des tests d'interface sautés (Playwright ou ffmpeg absent) bloquent aussi : la CI ne les rattrapera pas. Une fonctionnalité ou une route nouvelle doit aussi se retrouver dans `docs/api.md` et dans le tableau « Interface HTTP » du README. Ses limites connues vont dans la description de la PR (`/merged` les reporte dans Notion après la fusion) : `docs/TODO.md` n'est plus qu'un renvoi vers Notion, n'y ajoute rien.
2. **Version** : lis le diff contre `main` et règle `__version__` (`hub/__init__.py`) selon ce que la PR change pour l'utilisateur, en une seule fois par PR, même avec plusieurs commits :

   | La PR… | `__version__` |
   |---|---|
   | ajoute une fonction visible (route, écran, réglage `HUB_*`, comportement de scan ou de lecture) | **MINOR** : `0.2.0` → `0.3.0` |
   | corrige un défaut, sans fonction nouvelle | **PATCH** : `0.2.0` → `0.2.1` |
   | ne touche que les tests, la doc, `.claude/` ou `deploy/` | **inchangée** |

   Si le diff retire ou renomme un champ de l'API, `API_VERSION` monte aussi (MINOR au moins) ; s'il change le schéma, `SCHEMA_VERSION` monte avec sa migration dans `MIGRATIONS` : vérifie que c'est fait. On reste en `0.x` : passer en `1.0.0` est une décision de l'utilisateur, jamais un effet de `/deliver`. Le choix MINOR ou PATCH est un jugement : écris-le dans la description de la PR (« version 0.2.0 → 0.3.0 : nouvelle route ») pour que l'utilisateur puisse le contester avant de fusionner. Le numéro monte dans le même commit que le changement qui le justifie, pas dans un commit à part.
3. **Changelog** : si `__version__` a monté, écris en tête de `hub/CHANGELOG.md` l'entrée de la nouvelle version, **dans le même commit** que le changement de `__version__` (le test `tests.test_changelog` échoue tant que la première version du fichier n'est pas `__version__`). Format réduit, rien d'autre : `## X.Y.Z — AAAA-MM-JJ` (date du jour), puis une à quatre lignes `- texte`. Elles s'adressent aux gens de la maison, qui les lisent dans Réglages › À propos : au tutoiement, sans jargon (ni route, ni nom de fichier, ni « refactorisation »), elles disent ce que l'utilisateur voit ou peut faire de nouveau et ce qui ne se produit plus. Ne les recopie pas des messages de commit, qui sont écrits pour un développeur. Une PR qui touche `hub/` sans effet visible monte en PATCH et son entrée n’a que la ligne `- Corrections internes.` ; une PR qui ne change pas `__version__` (tests, doc, `.claude/`, `deploy/`) n’écrit rien.
4. **Branche** : si on est sur `main`, crée d'abord une branche courte en kebab-case qui nomme le sujet (`accueil`, `titre-invisible`). Jamais de commit direct sur `main`.
5. **Commits** : petits, ordonnés, un sujet chacun. Message **en français**, titre `<Sujet> : <ce qui change>` (« Accueil : 24 nouveautés, 8 au plus par bibliothèque »), puis un corps en trois paragraphes, comme les commits existants :
   - **Pourquoi** : le besoin ou le défaut, tel que l'utilisateur l'a vu ;
   - **Quoi** : ce qui change, côté serveur et côté interface ;
   - **Preuve** : les tests ajoutés (écrits avant le code et vus échouer quand c'est le cas), les totaux de tests qui passent, mutator ou captures d'écran s'ils ont servi.
   Termine par la ligne d'attribution demandée par l'environnement.
6. **Ne commite jamais** un secret, une base de données, un cache, un fichier de la médiathèque ni de la configuration locale. Relis `git status` avant `git add` et ajoute les fichiers un par un, pas `git add -A`.
7. **Push** de la branche (`git push -u origin <branche>`), puis **PR** vers `main` avec `gh pr create` : titre court dans la même forme que les commits, description qui dit le *pourquoi*, ce qui change pour l'utilisateur, la preuve (tests) et les limites connues. Si le travail vient d'une ou plusieurs cartes du backlog Notion, ajoute pour chacune une ligne `Carte Notion : <lien>` : `/merged` s'en sert pour les mettre à jour après la fusion. Termine la description avec la ligne d'attribution demandée par l'environnement.
8. **Attends la CI** : `gh pr checks <numéro> --watch --interval 30` (environ 6 min ; délai de la commande à 10 min). C'est elle qui passe les tests du serveur : ne dis pas la PR prête avant. Rapporte l'état de chaque vérification ; en cas d'échec, voir les garde-fous.
9. Donne le lien de la PR avec le résultat de la CI. Ne fusionne pas : c'est à l'utilisateur de le faire (ensuite, `/merged`).

## Garde-fous

- Pas de `--force`, pas de `--no-verify`, pas de réécriture d'un historique déjà poussé.
- Ne lance pas les tests d'interface pendant qu'une autre session les lance (un autre `/deliver` ou `/check`) : deux lots de Chromium sur le même poste se ralentissent et font échouer les tests qui comptent sur le temps.
- Si une vérification échoue après le push (CI éventuelle), rapporte l'échec et sa cause (`gh run view --log-failed`) au lieu de pousser un correctif à l'aveugle.
