# Spécification et Matrice de Sécurité de l'API MarketShift SuperBot

## 1. Principes Directeurs
- **Zero Trust** : Tous les endpoints (lecture analytique, télémétrie, administration, trading, ML, backtest, optimisation et comptes brokers) requièrent une clé d'API valide via l'en-tête HTTP `X-API-Key`, à l'unique exception de la sonde de disponibilité `GET /status`.
- **Authentification WebSocket (`/ws`)** : Par ordre de priorité :
  1. En-tête d'upgrade HTTP `X-API-Key`.
  2. En-tête d'upgrade `Sec-WebSocket-Protocol` (ex. `marketshift-v1, api-key.<CLE>`).
  3. Premier message JSON après ouverture : `{"type": "auth", "api_key": "<CLE>"}` (utilisé par le dashboard Next.js).
  4. Paramètre de requête `?api_key=` (**déprécié**, journalisé en `WARNING`, conservé uniquement pour compatibilité ascendante).
- **Fail-Fast** : En environnement non-développement (`production`, `staging`), l'accès aux endpoints protégés ou au WebSocket sans `API_SECRET_KEY` configurée est strictement refusé.
- **Protection DoS / Resource Exhaustion** : Les uploads de données de backtest et d'optimisation sont strictement limités à 20 Mo.

## 2. Matrice d'Authentification par Endpoint (Synchronisée avec `api/server.py`)

| Méthode | Route | Rôle | Authentification Requise |
|---|---|---|---|
| `GET` | `/status` | Sonde globale de disponibilité & état trading | Non (Lecture publique / Liveness) |
| `WS` | `/ws` | Flux temps réel WebSocket | **Oui** (`X-API-Key`, `Sec-WebSocket-Protocol`, 1er message JSON `auth`, ou `?api_key=` déprécié) |
| `GET` | `/kpi` | Métriques de performance | **Oui** (`X-API-Key`) |
| `GET` | `/equity-curve` | Courbe d'équité historique | **Oui** (`X-API-Key`) |
| `GET` | `/benchmark-curve` | Courbe benchmark comparée | **Oui** (`X-API-Key`) |
| `GET` | `/market-overview` | Snapshot de marché | **Oui** (`X-API-Key`) |
| `GET` | `/symbols` | Liste des symboles surveillés & signaux | **Oui** (`X-API-Key`) |
| `POST` | `/symbols/toggle` | Activation/désactivation d'un symbole | **Oui** (`X-API-Key`) |
| `GET` | `/system-health` | Diagnostic santé système (CPU/RAM/MT5) | **Oui** (`X-API-Key`) |
| `GET` | `/market-depth` | Données de carnet / spread | **Oui** (`X-API-Key`) |
| `GET` | `/logs` | Logs récents en mémoire | **Oui** (`X-API-Key`) |
| `GET` | `/account-information` | Informations détaillées du compte actif | **Oui** (`X-API-Key`) |
| `GET` | `/positions` | Positions ouvertes | **Oui** (`X-API-Key`) |
| `GET` | `/history` | Historique réel des deals (60 jours) | **Oui** (`X-API-Key`) |
| `GET` | `/export-history` | Export CSV de l'historique | **Oui** (`X-API-Key`) |
| `GET` | `/execution-metrics` | Qualité d'exécution & rejets pré-trade | **Oui** (`X-API-Key`) |
| `POST` | `/execution-metrics/reset` | Réinitialisation des métriques d'exécution | **Oui** (`X-API-Key`) |
| `GET` | `/ml/status` | État du modèle ML | **Oui** (`X-API-Key`) |
| `GET` | `/ml-latency` | Historique de latence d'inférence ML | **Oui** (`X-API-Key`) |
| `POST` | `/ml/retrain` | Déclenchement de ré-entraînement ML | **Oui** (`X-API-Key`) |
| `GET` | `/predict` | Prédiction ML + Agrégateur pour un symbole | **Oui** (`X-API-Key`) |
| `GET` | `/kelly` | Statistiques Kelly du `PositionSizer` | **Oui** (`X-API-Key`) |
| `GET` | `/macro/news`, `/news-filter`, `/news-events` | Filtre et calendrier macro-économique | **Oui** (`X-API-Key`) |
| `GET` | `/settings` | Lecture des paramètres runtime | **Oui** (`X-API-Key`) |
| `POST` | `/settings` | Modification des paramètres runtime | **Oui** (`X-API-Key`) |
| `GET` | `/wfo/proposal` | Statut de la proposition WFO en attente | **Oui** (`X-API-Key`) |
| `POST` | `/wfo/approve` | Approbation humaine et application WFO (`.env` + runtime) | **Oui** (`X-API-Key`) |
| `POST` | `/apply-optimal-settings` | Application manuelle des réglages WFO au `.env` | **Oui** (`X-API-Key`) |
| `POST` | `/control` | Démarrage, pause, arrêt, kill-switch | **Oui** (`X-API-Key`) |
| `POST` | `/trade` | Exécution d'ordre manuel | **Oui** (`X-API-Key`) |
| `GET` | `/trade/status/{idem_key}` | Suivi d'idempotence d'un ordre soumis | **Oui** (`X-API-Key`) |
| `POST` | `/close` | Clôture d'une position active | **Oui** (`X-API-Key`) |
| `POST` | `/backtest` | Exécution d'un backtest historique (CSV) | **Oui** (`X-API-Key` + max 20 Mo) |
| `POST` | `/optimize` | Démarrage d'un job Grid Search | **Oui** (`X-API-Key` + max 20 Mo) |
| `GET` | `/optimize/status/{job_id}` | Statut d'un job d'optimisation | **Oui** (`X-API-Key`) |
| `GET` | `/brokers/accounts` | Liste des comptes enregistrés | **Oui** (`X-API-Key`) |
| `POST` | `/brokers/test-connection` | Test de connexion broker | **Oui** (`X-API-Key`) |
| `POST` | `/brokers/connect` | Enregistrement/chiffrement compte | **Oui** (`X-API-Key`) |
| `POST` | `/brokers/switch-active` | Basculement de broker actif | **Oui** (`X-API-Key`) |
| `DELETE` | `/brokers/accounts/{account_id}` | Suppression de compte | **Oui** (`X-API-Key`) |
