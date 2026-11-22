# DIGITAL EXPERIMENT 2 — Registre Central de Gouvernance

Dernière mise à jour : 2026-11-22  
Dépôt : `anoirqotbi87-debug/MarketShift-SuperBo`  
Branche de référence : `master`

## 1. PROJECT_CONTROL_MASTER

| Indicateur | État actuel |
|---|---|
| Statut CI `master` | VERT (`build-and-test` Python 3.11) |
| Suite de tests `pytest` | **333 passed, 0 failed** |
| Ruff CI (`E9,F63,F7,F82`) | **0 erreur** |
| Statut pilote démo Windows | **GO technique** (après `git pull`, `pip install -r requirements.txt` et `demo_preflight.ps1`) |
| Veille automatisée | Quotidienne vers 08h00 (lecture seule CI / PR / branches) |

## 2. TASK_REGISTER (Journal des chantiers)

| ID | Chantier | PR / Commit | Statut |
|---|---|---|---|
| CH-01A | Restauration CI `master` (verrou readiness fail-closed) + clôture doublon PR #10 | PR #11 (`fc6f4ed`) | TERMINÉ |
| CH-01B | Idempotence SQLite atomique E20-B3 + 5 correctifs QA/Sécurité (`synchronous=FULL`, `pre_existing_tickets`, `expanduser`) | PR #12 (`c2bc72f`) | TERMINÉ |
| CH-02 / CH-03 | Lot Sécurité pré-démo : coffre-fort AES-256-GCM `v2`, anti-CRLF `.env` (CWE-93), auth `X-API-Key` sur 21 GET, CORS strict, verrou `_trailing_stop_worker`, preflight DEMO | PR #13 (`b7135bc`) | TERMINÉ |
| CH-05A | Docker Linux non-root (`requirements-linux.txt`, `HEALTHCHECK`) + `dashboard/Dockerfile` Next.js 15 standalone | PR #14 (`1d74ea3`) | TERMINÉ |
| CH-05B | Suppression `do_push.bat`, élimination warnings pandas/XGBoost et versionnage du registre central | PR #15 (en cours) | EN COURS |
| CH-04 | Rebase ciblé `safe-api-01`, cherry-pick barrière KillSwitch `exec-01` et purge des branches obsolètes | Planifié | EN ATTENTE |

## 3. QA_REGISTER (Preuves récentes)

- `master` (`fc6f4ed`, PR #11) : 300/300 passed, CI verte.
- `master` (`c2bc72f`, PR #12) : 305/305 passed, CI verte.
- `master` (`b7135bc`, PR #13) : 333/333 passed (dont 28 tests sécurité pré-démo), CI verte.
- `master` (`1d74ea3`, PR #14) : 333/333 passed, CI verte.

## 4. RISK_REGISTER (Risques résiduels suivis)

| ID | Sévérité | Risque résiduel | Mitigation |
|---|---|---|---|
| R-01 | Moyen | Mode `local_mt5` n'enveloppe pas `MT5Connector` dans `BrokerRouter` (revalidation identité démo sur cycle de 60–90 s) | Ajouter contrôle identité démo dans `MT5Connector` lors de la prochaine itération |
| R-02 | Moyen | `utils/audit_trail.py:write_external_anchor()` corrigé mais non encore appelé automatiquement en production | Câbler un hook périodique d'ancrage HMAC après stabilisation du pilote démo |
| R-03 | Faible | Job CI Next.js (`frontend-check`) non encore ajouté à `.github/workflows/python-app.yml` (token sans droit `Workflows`) | Ajouter le job dans l'interface GitHub ou accorder le droit `Workflows` |
| R-04 | Faible | Branches historiques non purgées (`safe-api-01`, `exec-01`, 6 branches PR #1–#9) | Traiter dans `CH-04` après archivage par tags |

## 5. DECISION_LOG

- **D-01** : PR #10 fermée en doublon de PR #11 (`7564a3a`).
- **D-02** : Passage du coffre-fort broker à AES-256-GCM (`v2`) avec lecture rétrocompatible `v1` et re-chiffrement paresseux.
- **D-03** : Conservation de `GET /status` comme sonde de santé minimale ; protection `X-API-Key` sur les 21 autres routes `GET`.
- **D-04** : Suppression de `do_push.bat` pour empêcher tout push direct non contrôlé sur `master`.
- **D-05** : Gouvernance autonome sous supervision du directeur (PR + CI verte obligatoire avant fusion ; aucune opération broker depuis le runner Linux).
