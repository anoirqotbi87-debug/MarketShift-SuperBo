---
name: security-audit
description: >-
  Exécute un audit DevSecOps complet de MarketShift-SuperBot : analyse statique Python (uvx ruff S),
  audit des dépendances Python/Node.js (uvx pip-audit, npm audit), détection de secrets/patterns risqués,
  et revue logique trading conforme aux standards FCA/MiFID II RTS 6 (.geminirules).
---

# Skill : Audit DevSecOps & Risques Trading (MarketShift-SuperBot)

Utilise cette skill lorsque l'utilisateur demande un audit de sécurité, une revue pré-commit / pré-PR, ou une vérification de conformité RTS 6 sur ce dépôt.

## Étape 1 : Scans automatisés locaux (zéro installation via `uvx`)

Exécute ces commandes depuis la racine du dépôt (en parallèle si possible) :

1. **SAST Python (règles sécurité Bandit via Ruff) :**
   ```powershell
   uvx ruff check . --select S --exclude tests,.agents --output-format concise
   ```
2. **Audit des dépendances Python (CVE) :**
   ```powershell
   uvx pip-audit -r requirements-linux.txt
   ```
   *(Utiliser `requirements-linux.txt` si `MetaTrader5` pose problème de résolution sur PyPI, ou vérifier `requirements.txt` en complément.)*
3. **Audit des dépendances Frontend Next.js :**
   ```powershell
   npm --prefix dashboard audit --audit-level=moderate
   ```
4. **Détection rapide de patterns dangereux & secrets résiduels :**
   ```powershell
   git grep -n -E "(except\s*:|shell\s*=\s*True|verify\s*=\s*False|pickle\.loads|yaml\.load\(|allow_origins.*\*|sk-[a-zA-Z0-9]{20,}|ghp_[a-zA-Z0-9]{20,}|AKIA[0-9A-Z]{16})" -- "*.py" "*.ts" "*.tsx" ":!tests/**" ":!.agents/**"
   ```

## Étape 2 : Revue logique & conformité RTS 6 (`.geminirules`)

Inspecte les fichiers modifiés ou critiques (`api/`, `agents/`, `risk/`, `core/`, `infrastructure/`) selon les 5 axes de `.geminirules` :
1. **Logique de trading** : absence de look-ahead bias, validation des clôtures de bougies, cohérence des timeframes.
2. **Gestion des risques** : placement SL/TP, dimensionnement Kelly, limites de drawdown/levier, présence effective du Kill Switch et des contrôles pré-trade.
3. **Sécurité & robustesse** : aucun secret en dur, pas de `try/except: pass` (`S110`) sur les chemins critiques d'ordres ou de surveillance, timeouts et reconnexions WebSocket/API.
4. **Hygiène infra** : vérifier que `.dockerignore` et `.gitignore` protègent `.env`, `*.db`, `logs/` et `dashboard/node_modules/`.
5. **Tests** : vérifier que les tests critiques passent (`pytest tests/ -q`).

## Étape 3 : Restitution

- Classer chaque constat par sévérité (**Critique**, **Modéré**, **Faible**) en citant **exactement** `fichier:ligne` et les sorties observées.
- Fournir une liste priorisée de correctifs et une synthèse exécutive de 10 lignes maximum.
- Ne jamais rapporter un fichier ou un test comme conforme sans l'avoir lu ou exécuté.
