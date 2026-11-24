# MarketShift-SuperBot — Registre Central de Gouvernance

Dernière mise à jour : 2026-11-24  
Dépôt : `anoirqotbi87-debug/MarketShift-SuperBo`  
Branche de référence : `master`

## 1. PROJECT_CONTROL_MASTER

| Indicateur | État actuel |
|---|---|
| Statut CI `master` | VERT (`build-and-test` Python 3.11 + `dashboard-build` Node 20 / TypeScript / Next.js 15) |
| Suite de tests `pytest` | **49+ fichiers de tests, 0 échec** |
| Ruff CI (`E9,F63,F7,F82`) | **0 erreur** |
| Statut pilote démo Windows | **ACTIF** sur `Exness-MT5Trial16` (`.venv311`, dashboard production Vercel synchronisé) |
| Veille automatisée | Quotidienne vers 08h00 (lecture seule CI / PR / branches) |

## 2. TASK_REGISTER (Journal des chantiers)

| ID | Chantier | PR / Commit | Statut |
|---|---|---|---|
| CH-01A | Restauration CI `master` (verrou readiness fail-closed) + clôture doublon PR #10 | PR #11 (`fc6f4ed`) | TERMINÉ |
| CH-01B | Idempotence SQLite atomique E20-B3 + 5 correctifs QA/Sécurité (`synchronous=FULL`, `pre_existing_tickets`, `expanduser`) | PR #12 (`c2bc72f`) | TERMINÉ |
| CH-02 / CH-03 | Lot Sécurité pré-démo : coffre-fort AES-256-GCM `v2`, anti-CRLF `.env` (CWE-93), auth `X-API-Key` sur 21 GET, CORS strict, verrou `_trailing_stop_worker`, preflight DEMO | PR #13 (`b7135bc`) | TERMINÉ |
| CH-05A | Docker Linux non-root (`requirements-linux.txt`, `HEALTHCHECK`) + `dashboard/Dockerfile` Next.js 15 standalone | PR #14 (`1d74ea3`) | TERMINÉ |
| CH-05B | Suppression `do_push.bat`, élimination warnings pandas/XGBoost et versionnage du registre central | PR #15 (`52e14bf`) | TERMINÉ |
| S3 (T1–T7) | Vérification d'audit externe (`docs/MISSION_S2CHECK.md`) + 7 correctifs (MetaApi, WFO supervisé, MLTrainer portable, Backtester, Kelly, WS headers + `API_SECURITY.md`, hygiène VPS) | PR #36–#43 (`1e137f0`..`2047dd5`) | TERMINÉ |
| UI-LIVE | Alias Exness `/market-depth` & `/market-overview`, audit visuel & interactif des 11 onglets, suppression des mocks résiduels, contrats `/positions`, `/kpi` (`win_rate`), `/ml-latency`, `/benchmark-curve`, `/history` | PR #44–#48, #51–#54 (`075c34e`..`9251a6f`) | TERMINÉ |
| P2 / P3-a | Job CI frontend `dashboard-build` (`tsc` + `next build`) & migration XGBoost format natif JSON (`xgb_model.json`) | PR #49–#50 (`1707745`, `4ffc9b0`) | TERMINÉ |
| R-01 | Revalidation périodique (60 s) de l'identité démo dans `MT5Connector` (`local_mt5`) | PR #55 (`207d0ec`) | TERMINÉ |
| R-02 | Hook périodique (1 h, fail-safe) d'ancrage HMAC externe (`write_external_anchor`) dans `SurveillanceAgent` + synchronisation du registre | PR #56 | TERMINÉ |
| R-02b | Création automatique de la table SQLite `audit_trail_events` + ancrage chaîné SHA-256 | PR #57 (`36a8c39`) | TERMINÉ |
| C2 | Warm-up du `DedicatedInferencePool` au démarrage + `Config.ML_INFERENCE_TIMEOUT_SECONDS` | PR #58 (`8692bb7`) | TERMINÉ |
| C1 | Verrou de corrélation multi-groupes (`PreTradeValidator`) + plafonds de lots par symbole (`Config` / `PositionSizer`) | PR #59 | TERMINÉ |
| C3 | Télémétrie d'exécution enrichie (`p95`, slippage signé, ventilation par symbole, alerte `SLIPPAGE_ALERT_PIPS`) | PR #60 | TERMINÉ |
| C4 | Validation Walk-Forward purgée (`purged_walk_forward_indices`, `TimeSeriesSplit(gap=...)`, `balanced_accuracy`, `f1_score`) | PR #61 | TERMINÉ |
| C5 | Parité backtest (`spread_pips`, `slippage_pips`, `commission_per_lot`, support `SignalAggregator`) | PR #62 | TERMINÉ |
| C6 | Allocateur multi-stratégies adaptatif borné `[0.4x, 1.6x]` dans `SignalAggregator` | PR #63 | TERMINÉ |

## 3. RISK_REGISTER (Risques résiduels suivis)

| ID | Sévérité | Risque résiduel | Statut / Mitigation |
|---|---|---|---|
| P0 | **Haute** | Rotation manuelle des secrets côté utilisateur (token Telegram `/revoke`, `API_SECRET_KEY`, mots de passe démo MT5) | **À faire côté utilisateur** sur le poste local |
| R-01 | Moyen | Revalidation identité démo dans `MT5Connector` en mode `local_mt5` | **RÉSOLU** (PR #55, cycle 60 s fail-closed) |
| R-02 | Moyen | Ancrage HMAC externe (`utils/audit_trail.py:write_external_anchor`) non appelé en production | **RÉSOLU** (PR #56, hook horaire fail-safe dans `SurveillanceAgent`) |
| R-03 | Faible | Job CI Next.js (`dashboard-build`) absent de `.github/workflows/python-app.yml` | **RÉSOLU** (PR #49) |
| R-04 | Faible | Anciennes branches PR déjà mergées sur `origin` et `models/lstm_model.pt` encore suivi dans Git | Hygiène optionnelle à purger lors d'une maintenance dédiée |

## 4. DECISION_LOG

- **D-01** : PR #10 fermée en doublon de PR #11 (`7564a3a`).
- **D-02** : Passage du coffre-fort broker à AES-256-GCM (`v2`) avec lecture rétrocompatible `v1` et re-chiffrement paresseux.
- **D-03** : Conservation de `GET /status` comme sonde de santé minimale ; protection `X-API-Key` sur toutes les autres routes HTTP et WebSocket `/ws`.
- **D-04** : Suppression de `do_push.bat` pour empêcher tout push direct non contrôlé sur `master`.
- **D-05** : Gouvernance autonome sous supervision du directeur (1 tâche = 1 branche = 1 PR, CI Python + Frontend verte obligatoire avant fusion ; aucune opération broker depuis le runner Linux).
