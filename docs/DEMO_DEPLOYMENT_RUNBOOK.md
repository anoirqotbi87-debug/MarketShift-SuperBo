# MarketShift-SuperBot — Runbook de préparation au compte démo

## Statut

Ce document décrit une procédure de préparation. Il ne vaut pas autorisation de connexion à un compte broker, d'envoi d'ordres, de fusion de PR ou de déploiement.

**État actuel : NO-GO pour l'activation broker.** Les tests CI sont des tests logiciels/mockés; ils ne certifient pas le terminal MT5, le serveur du courtier, le compte ni le comportement réel des ordres.

## Architecture cible pour le premier pilote démo

**Déploiement strictement mono-instance sur Windows pour le premier pilote.** Lancer un seul processus `python main.py`; ne pas démarrer plusieurs copies du backend, ne pas activer plusieurs workers Uvicorn et ne pas répliquer le service.

Le dépôt contient aussi un `Dockerfile` basé sur `python:3.11-slim` et un `docker-compose.yml` Linux qui définit `WINEPREFIX` et `WINEDEBUG`. Toutefois, le `Dockerfile` n'installe ni Wine ni ses dépendances graphiques; le script VPS demande de copier `terminal64.exe` sans établir ni tester l'environnement Wine/MT5 complet. Ces variables d'environnement seules ne constituent pas une intégration MT5 vérifiée. Le chemin Docker/VPS n'est donc pas qualifié pour le premier pilote. Celui-ci doit s'exécuter directement sur Windows avec le terminal MT5 du courtier installé localement.


- Hôte Windows dédié avec MetaTrader 5 installé et connecté au compte démo désigné.
- Une seule instance du processus MarketShift-SuperBot.
- Mode broker `local_mt5`; ne pas utiliser MetaApi pour le premier pilote tant que la certification démo MetaApi n'est pas implémentée.
- API non exposée publiquement sans reverse proxy/TLS et authentification forte.
- Compte broker exclusivement démo, avec login et serveur attendus configurés exactement.
- Pas de Docker Linux pour piloter le terminal MT5 local : le README du projet indique que MT5 ne fonctionne pas nativement dans ce conteneur Linux.

## Verrous logiciels ajoutés

- `DEMO_TRADING_ENABLED` est désactivé par défaut.
- L'API `POST /trade` refuse les ordres tant que ce paramètre n'est pas explicitement activé.
- Le worker Engine refait le contrôle sous le verrou de dispatch immédiatement avant l'appel broker.
- Le compte est revalidé comme démo et comparé au login/serveur attendus.
- Pause et Kill Switch manuel partagent le verrou de dispatch.
- L'identité démo n'est pas déduite du libellé fourni par l'API : elle doit être confirmée par les informations du broker.

## Préparation de l'environnement

1. Utiliser un Windows propre et dédié, avec une version MT5 du courtier installée.
2. Installer Python 3.11 et les dépendances du dépôt.
3. Copier le modèle de préparation puis éditer le fichier local :
   ```powershell
   Copy-Item .\\config\\demo.env.example .env
   notepad .env
   ```
   Remplacer toutes les valeurs `REPLACE_*` par les valeurs exactes du compte DEMO et une clé API aléatoire robuste. Ne jamais commiter le fichier `.env`.
4. Le fichier doit contenir au minimum :
   - `ENVIRONMENT=staging`
   - `BROKER_MODE=local_mt5`
   - `DEMO_TRADING_ENABLED=false` au stade de préparation
   - login, mot de passe et serveur du compte démo attendus
   - une `API_SECRET_KEY` robuste d'au moins 32 caractères, générée localement
4. Ne jamais ajouter le fichier `.env` aux commits, tickets, captures d'écran ou prompts externes.
5. Garder le terminal et le compte broker hors de portée d'autres processus et utilisateurs.
6. Depuis la racine du dépôt, lancer le preflight sans connexion broker :
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\\scripts\\demo_preflight.ps1
   ```
   Le script vérifie Windows, Python 3.11, Git, la présence et l'exclusion Git de `.env`, la configuration de préparation et les dépendances. Il n'initialise pas MT5 et n'envoie aucun ordre.

## Contrôles obligatoires avant toute activation

- [ ] Confirmer visuellement dans MT5 le type DEMO, le login et le serveur exacts.
- [ ] Vérifier que la configuration attend exactement ce login et ce serveur.
- [ ] Vérifier que `DEMO_TRADING_ENABLED=false` bloque `POST /trade` avec HTTP 403.
- [ ] Vérifier que pause et Kill Switch empêchent tout nouveau dispatch.
- [ ] Vérifier la readiness storage et l'emplacement réel de la base SQLAlchemy.
- [ ] Vérifier sauvegarde/restauration de la base et du journal d'audit.
- [ ] Vérifier l'absence de processus/instances concurrents.
- [ ] Exécuter les tests unitaires et la CI sur le commit exact qui sera utilisé.
- [ ] Faire approuver séparément la connexion MT5 démo et tout ordre simulé.

## Limites et blocages connus

0. **Déploiement** : le dépôt a un démarrage Uvicorn mono-worker par défaut dans `main.py`, mais plusieurs processus/instances restent possibles si l'opérateur démarre plusieurs copies. Le verrou de transition broker étant process-local, une seule instance est une condition obligatoire pour le pilote initial.

1. Le verrou de gestion des comptes est process-local : il ne protège pas plusieurs processus/instances. Le premier pilote doit donc rester strictement mono-instance jusqu'à mise en place d'une coordination interprocessus.
2. La configuration SQLite présente une divergence historique entre le chemin contrôlé par la readiness et le chemin réellement utilisé par SQLAlchemy. La correction de persistance relève du chantier BRC-02 et ne doit pas être faite sans extension de périmètre.
3. MetaApi ne fournit pas actuellement de preuve démo exploitable par le contrôle fail-closed; ne pas l'utiliser pour le pilote.
4. **Persistance SQLite** : `infrastructure/database.py` lie SQLAlchemy à `marketshift.db`, tandis que la readiness/idempotence utilise historiquement `Config.SQLITE_DB_PATH` et un chemin par défaut distinct. Cette divergence doit être résolue dans le chantier BRC-02 avant toute qualification de persistance. Aucun changement DB n'est inclus dans ce runbook.
4. Les délais réels MT5, les retcodes, les stops_level, les volumes minimums et la réconciliation après timeout ne sont pas certifiés par CI.
5. Le champ historique `SIMULATION_MODE` n'est pas un mécanisme de simulation d'ordres broker. Le verrou effectif d'autorisation d'envoi démo est `DEMO_TRADING_ENABLED`.

## Séquence de mise en service — à autoriser séparément

A. Préparation statique + CI : autorisée sur la branche de travail.
B. Installation Windows et vérification MT5 en lecture seule : nécessite accès local et autorisation d'environnement.
C. Connexion au compte MT5 démo : nécessite confirmation explicite du compte et de la connexion.
D. Activation `DEMO_TRADING_ENABLED=true` : nécessite confirmation explicite.
E. Envoi d'un ordre démo contrôlé : nécessite confirmation explicite distincte, avec symbole, volume, SL/TP et fenêtre d'exécution convenus.
F. Observation et réconciliation : aucun passage en réel n'est inclus dans ce runbook.

**Aucune étape C, D ou E ne doit être inférée de l'approbation de ce document.**
