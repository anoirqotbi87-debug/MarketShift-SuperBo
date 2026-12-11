# Spécification et Matrice de Sécurité de l'API MarketShift SuperBot

## 1. Principes Directeurs
- **Accès public** : `GET /healthz` expose uniquement `{"status":"ok"}`. `GET /status` requiert une authentification et n'est pas une sonde publique.
- **Clients machine** : `X-API-Key` reste disponible pour les intégrations serveur à serveur. Ne jamais le transmettre au dashboard, dans un `NEXT_PUBLIC_*` ou dans une URL. Révoquer puis remplacer toute ancienne clé publiée, stockée dans un navigateur ou envoyée dans une URL.
- **Dashboard** : `POST /operator/session` échange un identifiant et un mot de passe individuels contre un jeton opaque conservé uniquement en mémoire navigateur. Il est envoyé en `Authorization: Bearer …` pour REST, et via `{"type":"auth","session_token":"…"}` dans le premier message WebSocket. La session expire après une heure, un redémarrage de l'API, une nouvelle connexion du même utilisateur ou `DELETE /operator/session`. Les paramètres WebSocket `?api_key=` sont refusés même avec un en-tête valide.
- **Privilèges** : `viewer` peut consulter les routes `GET` protégées, sauf le suivi d'ordre qui peut réconcilier l'état. Les mutations et la réconciliation exigent le rôle `operator` ou la clé machine. Un socket navigateur doit provenir d'une origine CORS explicitement autorisée.
- **Déploiement** : Configurer `OPERATOR_ACCOUNTS_JSON` uniquement dans l'environnement du backend, sous la forme `{"identifiant":{"role":"viewer","password_hash":"SEL_HEX:HASH_HEX"}}`. Chaque sel aléatoire fait 16 octets et le hash est PBKDF2-HMAC-SHA256 (600 000 itérations, 32 octets). Exécuter `python -c 'import getpass, hashlib, secrets; p=getpass.getpass(); s=secrets.token_bytes(16); print(s.hex()+":"+hashlib.pbkdf2_hmac("sha256", p.encode(), s, 600000).hex())'` pour chaque compte. Un seul processus API est pris en charge pour les sessions et limites en mémoire. Utiliser HTTPS/WSS hors localhost et ajouter l'origine exacte du dashboard à `CORS_ALLOWED_ORIGINS`.
- **Protection DoS / Resource Exhaustion** : Les uploads de données de backtest et d'optimisation sont strictement limités à 20 Mo.

## 2. Matrice d'Authentification par Endpoint (Synchronisée avec `api/server.py`)

| Méthode | Route | Rôle | Authentification Requise |
|---|---|---|---|
| `GET` | `/healthz` | Disponibilité du processus HTTP | Non |
| `GET` | `/status` | État du moteur et métriques financières | **Oui** (session ou `X-API-Key`) |
| `WS` | `/ws` | Flux temps réel WebSocket | **Oui** (session dans le premier message ou authentification machine à l'upgrade) |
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
