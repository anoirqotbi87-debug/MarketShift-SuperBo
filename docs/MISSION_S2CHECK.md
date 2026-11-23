# MISSION S2CHECK — Vérification Indépendante de l'Audit Externe (Vibe)

- **Dépôt** : `anoirqotbi87-debug/MarketShift-SuperBo` (branche `master`)
- **SHA de référence de l'audit externe (Vibe)** : `872c7452315ab9f193d3d24cb9463738bf0fcde5`
- **SHA vérifié en lecture seule (Phase 0)** : `b0016e57f2de16079a4d68f422c33c450bc54356`
- **Date de vérification** : 2026-11-23

## Résumé Exécutif

Les **5 constats cardinaux** (`R1-OPT`, `R1-RND`, `R2-COLS`, `R2-TF`, `R2-SDK`) sont **tous CONFIRMÉS** au SHA `b0016e5` : aucun n'est déjà corrigé. Les corrections T1 à T7 peuvent donc être engagées dans l'ordre prévu après publication de ce rapport.

Deux constats non cardinaux présentent une évolution depuis le SHA audité par Vibe :
- **`R6-WS`** est **DIFFÉRENT** (partiellement corrigé par PR #33 `808801a` via premier message JSON `{"type":"auth"}`, mais sans support des headers d'upgrade `X-API-Key` / `Sec-WebSocket-Protocol` ni warning déprécié sur `?api_key=`).
- **`R7-HYG`** est **DIFFÉRENT** (`ui/` a déjà été supprimé au commit `ea74c70`, tandis que `.gitignore` et `deploy_vps.sh` restent confirmés).

---

## Matrice de Vérification (Phase 0 — Lecture Seule)

| ID | Verdict | Preuve (`fichier:ligne` au SHA `b0016e5`) | Détail factuel |
|---|---|---|---|
| **R1-OPT** | **CONFIRMÉ** | `monitoring/surveillance_agent.py:101-118`, `123-128` | Après un WFO hebdomadaire (`status["status"] == "completed"`), `best_params` est appliqué automatiquement à `api.server._runtime_settings` (`sl_multiplier`, `tp_multiplier`, `ml_confidence_threshold`, L105-110) et persisté dans `.env` (`ATR_SL_MULTIPLIER`, `ATR_TP_MULTIPLIER`, `ML_CONFIDENCE_THRESHOLD`, L115-118) via `atomic_update_env` (L128), sans validation humaine. |
| **R1-RND** | **CONFIRMÉ** | `optimization/auto_optimizer.py:129-133` | Lorsque `not has_ml`, l'optimiseur génère `np.random.uniform(50, 95, len(df))` (L132) et `np.random.choice([-1, 1], len(df))` (L133) avec `np.random.seed(42)` (L131). Les `bestParams` issus de bruit pur peuvent ensuite être appliqués par `R1-OPT`. |
| **R2-COLS** | **CONFIRMÉ** | `infrastructure/metaapi_connector.py:372-379` vs `application/engine.py:687,695`, `strategies/base.py:61`, `strategies/amd_ict.py:123`, `strategies/ema_crossover.py:31,47`, `strategies/smc_ict.py:83,123` | `_async_get_historical_data` renomme les colonnes en `"Open"`, `"High"`, `"Low"`, `"Close"`, `"Volume"` (capitalisées), alors que l'Engine et toutes les stratégies lisent `df['close']`, `df['high']`, `df['low']` en minuscules (`KeyError` garanti en mode MetaApi). |
| **R2-TF** | **CONFIRMÉ** | `infrastructure/metaapi_connector.py:363-364` ; `application/engine.py:54-58` | `tf_map = {1: "1m", 5: "5m", 15: "15m", 30: "30m", 60: "1h", 240: "4h", 1440: "1d"}` et `tf_map.get(timeframe, "1h")`. Les constantes MT5 (`TIMEFRAME_H1=16385` dans `application/engine.py:57` — note : l'audit externe mentionnait `16373` par erreur de constante, la vraie constante MT5 `0x4001` est `16385` —, `TIMEFRAME_H4=16388`, `TIMEFRAME_D1=16408` L58) ne matchent aucune clé et retombent silencieusement sur `"1h"`. |
| **R2-SDK** | **CONFIRMÉ** | `requirements.txt`, `requirements-linux.txt` | `metaapi-cloud-sdk` est totalement absent des deux fichiers de dépendances (`0` occurrence). |
| **R3-TRN** | **CONFIRMÉ** | `ml/trainer.py:35-54` | `_run_isolated_training` importe `MT5Connector` (L38) et l'instancie en dur avec `MT5Connector(xm_login, Config.XM_PASSWORD, Config.XM_SERVER)` (L51), cassant l'auto-retrain sur Linux/Docker où `MetaTrader5` est absent. |
| **R4-BT** | **CONFIRMÉ** | `application/backtester.py:109,145,148-149,169` vs `strategies/base.py:131-154` | Le backtester calcule en dur `* 10000` (L109, L169), slippage `0.0001` (L145) et `/ 10000` (L148-149) avec `pip_value=10.0`, sans réutiliser `BaseStrategy.get_pip_size(symbol)` (`strategies/base.py:131-154`). |
| **R5-PSZ** | **CONFIRMÉ** | `application/position_sizer.py:126-127` | `capped_kelly = min(max(fractional_kelly, 0.01), self.MAX_RISK_PCT)` impose un plancher forcé de `1%` même lorsque `raw_kelly <= 0`. (Note : L114-119 retourne aussi `0.005` quand `p < MIN_WIN_RATE`.) |
| **R6-WS** | **DIFFÉRENT** | `api/server.py:248-287` | Partiellement corrigé depuis PR #33 (`808801a`) : `/ws` privilégie désormais le premier message JSON `{"type": "auth", "api_key": ...}` (L270-284) et garde `?api_key=` en repli (L265-269). Toutefois, le repli `?api_key=` n'émet pas de log `WARNING` de dépréciation, et les headers d'upgrade (`X-API-Key` / `Sec-WebSocket-Protocol`) ne sont pas encore supportés. |
| **R6-DOC** | **CONFIRMÉ** | `docs/API_SECURITY.md:13-21,31,33` vs `api/server.py:670,698,959,1014,2274,2468,2527,2652,2878,3000` | `docs/API_SECURITY.md` marque `/kpi`, `/equity-curve`, `/market-overview`, `/symbols`, `/system-health`, `/market-depth`, `/logs` et `/optimize/status/{id}` en « Lecture publique », alors que tous exigent `Depends(verify_api_key)` dans `api/server.py` (seul `GET /status` L529-530 est public). La doc indique aussi `/brokers/test` et `/brokers/switch` au lieu de `/brokers/test-connection` et `/brokers/switch-active`, et ne reflète pas les modes d'auth `/ws`. |
| **R7-HYG** | **DIFFÉRENT** | `.gitignore` (absent : `*.pt`, `*.keras`, `*.pth`) ; `ui/` (supprimé à `ea74c70`) ; `deploy_vps.sh:27-32,43` vs `docker-compose.yml:9,26` | **`.gitignore`** : **CONFIRMÉ** (aucun motif `*.pt`/`*.keras`/`*.pth`). **`ui/`** : **DÉJÀ CORRIGÉ** (dossier supprimé au commit `ea74c70`, archivé dans `archive/legacy-ui-capacitor`, `0` fichier suivi). **`deploy_vps.sh`** : **CONFIRMÉ** (vérifie `terminal64.exe` L27-32 et affiche `http://<IP_DE_VOTRE_VPS>` L43 alors que `docker-compose.yml` bind tout sur `127.0.0.1:8000` et `127.0.0.1:3000`). |

---

## Plan d'Exécution des PRs (1 tâche = 1 branche = 1 PR)

1. **PR Phase 0** (`docs/mission-s2check`) : publication de ce rapport `docs/MISSION_S2CHECK.md`.
2. **T1** (`fix/t1-metaapi-compat`) : colonnes minuscules, `tf_map` complet (`16385`, `16388`, `16408` + abandon propre sur timeframe inconnu), `metaapi-cloud-sdk` épinglé dans `requirements.txt` & `requirements-linux.txt`, tests d'intégration.
3. **T2** (`fix/t2-wfo-supervision`) : mode supervision WFO (notification + endpoint d'approbation dédié avant application runtime/`.env`) et suppression du fallback `np.random` (`status: "no_ml_data"`).
4. **T3** (`fix/t3-portable-trainer`) : injection du connecteur actif dans `ml/trainer.py` + fallback explicite `status: "no_data_source"`, tests avec fake connector.
5. **T4** (`fix/t4-backtester-pip-size`) : réutilisation de `BaseStrategy.get_pip_size`, `pip_value` paramétrable, marqueur `approximation: "forex_standard"` si symbole inconnu, tests Gold (`XAUUSD`).
6. **T5** (`fix/t5-kelly-floor-config`) : remplacement du plancher forcé `0.01` par un paramètre configurable `min_risk_pct` (défaut `0.0`), docstring et tests.
7. **T6** (`fix/t6-ws-headers-and-doc`) : support `X-API-Key` / `Sec-WebSocket-Protocol` sur `/ws` (en conservant le 1er message JSON et le repli `?api_key=` avec warning déprécié) + resynchronisation complète de `docs/API_SECURITY.md`.
8. **T7** (`chore/t7-hygiene-vps`) : ajout `*.pt`/`*.keras`/`*.pth` dans `.gitignore` et mise à jour de `deploy_vps.sh` pour Docker Linux (`127.0.0.1` + tunnel, sans `terminal64.exe`). (`ui/` déjà absent du dépôt.)
