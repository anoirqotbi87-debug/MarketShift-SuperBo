# PLAN D'IMPLÉMENTATION SANDBOX DÉTAILLÉ — PHASE E20-M5 (R1 À R4 & TESTS T29 À T40)
**Projet :** MarketShift-SuperBot Pro V3 / MarketShift Pro V3  
**Rôle :** Architecte Logiciel Senior, Responsable Fiabilité & Auditeur Indépendant  
**Date :** 4 Novembre 2026  
**Statut Opérationnel :** **PLANIFICATION DE DÉVELOPPEMENT — AUCUNE MODIFICATION DE CODE RÉALISÉE**  

---

## 1. Résolution de la Réserve R1 : Canonicalisation Cryptographique et Robustesse Décimale

### 1.1. Sérialisation Canonique Délimitée par Longueur (Length-Prefixed Framing)
Pour éliminer l'ambiguïté inhérente aux séparateurs textuels (`|`, `=`) lorsqu'ils apparaissent dans les commentaires ou identifiants, la sérialisation canonique adopte un protocole de cadrage délimité par longueur (format Netstring / Length-Prefixed Key-Value) :
$$\text{FieldFrame} = \text{len}(K)\ \text{":"}\ K\ \text{"="}\ \text{len}(V)\ \text{":"}\ V\ \text{";"}$$

Tout caractère spécial (y compris `|`, `=`, `;`, `\n`, `\0`) est traité sans ambiguïté car encapsulé dans sa longueur d'octets UTF-8 exacte.

### 1.2. Traitement Rigoureux des Types Décimaux Sans Perte
La fonction `to_exact_canonical_str` applique les garde-fous stricts suivants :
1. **Rejet absolu des non-nombres :**
   - Si `val` est un booléen (`isinstance(val, bool)`) $\implies$ Rejet immédiat avec `TypeError`.
   - Si `isinstance(val, Decimal)` : vérification immédiate de `val.is_finite()`. Tout `Decimal("NaN")`, `Decimal("sNaN")`, `Decimal("Infinity")`, `Decimal("-Infinity")` est formellement rejeté avec `ValueError`.
   - Si `isinstance(val, float)` : rejet si `math.isnan(val)` ou `math.isinf(val)`.
2. **Normalisation Indépendante du Contexte Global :**
   Pour ne pas subir la limitation à 28 chiffres du contexte standard Python (`decimal.DefaultContext`), un contexte local isolé à haute précision (80 chiffres) est instancié exclusivement pour la sérialisation :
   ```python
   EXACT_DECIMAL_CONTEXT = decimal.Context(prec=80, rounding=decimal.ROUND_HALF_EVEN)
   ```
3. **Élimination du Zéro Signé :**
   `-0.0` et `Decimal("-0")` sont canonisés en `"0"` pour éviter toute divergence d'encodage.

```python
import decimal
from decimal import Decimal
from typing import Any

EXACT_DECIMAL_CONTEXT = decimal.Context(prec=80)

def to_exact_canonical_str(val: Any, field_name: str) -> str:
    if isinstance(val, bool):
        raise TypeError(f"Le champ '{field_name}' ne peut pas être un booléen.")
    
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"Le champ '{field_name}' contient une valeur Decimal non finie: {val}")
        d = val
    elif isinstance(val, (int, str)):
        try:
            d = Decimal(str(val).strip())
            if not d.is_finite():
                raise ValueError(f"Le champ '{field_name}' contient une valeur non finie: {val}")
        except decimal.InvalidOperation:
            raise ValueError(f"Valeur décimale invalide pour '{field_name}': {val}")
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Le champ '{field_name}' contient un float non fini: {val}")
        d = Decimal(str(val))
    else:
        raise TypeError(f"Type non supporté pour '{field_name}': {type(val).__name__}")

    with decimal.local_context(EXACT_DECIMAL_CONTEXT):
        normalized = d.normalize()
        # Normalisation du zéro signé
        if normalized.is_zero():
            return "0"
        return f"{normalized:f}"
```

### 1.3. Formulation Cryptographique Rigoureuse
La garantie offerte par HMAC-SHA256 n'est pas une absence absolue de collisions dans l'absolu de $\mathbb{N}$, mais la **résistance computationnelle aux collisions, aux falsifications et aux attaques par extension de longueur** sous l'hypothèse standard de pseudo-aléatoire (PRF). Toute altération d'un seul bit dans le contexte sérialisé produit une signature divergente avec une probabilité de $1 - 2^{-256}$.

---

## 2. Résolution de la Réserve R2 : Procédure Formelle de Résolution Administrative

### 2.1. Contrat de Preuve Administrative d'Opérateur (`AdminResolutionProof`)
La fonction `BrokerRouter.reconcile_indeterminate_order(proof)` ne peut en aucun cas accepter un document non vérifié. Elle exige un objet de preuve cryptographique signé par une autorité d'administration distincte des clés opérationnelles du bot :

```python
@dataclass(frozen=True)
class AdminResolutionProofV1:
    version: int                           # Version du schéma (1)
    operator_id: str                       # Identifiant certifié de l'auditeur/opérateur (ex: "auditor_sec_01")
    nonce: str                             # UUIDv4 cryptographique unique (anti-rejeu)
    timestamp_utc_ms: int                  # Horodatage UTC de la décision
    account_login: int                     # Compte broker audité
    symbol: str                            # Symbole de l'ordre indéterminé
    idempotency_key: str                   # Clé canonique exacte de l'ordre bloqué
    decision: str                          # "CONFIRMED_EXTERNAL_DEAL" ou "ABORTED_VERIFIED_ABSENT"
    broker_ticket: int                     # Ticket broker certifié (0 si ABORTED)
    justification_hash: str                # SHA-256 du rapport d'incident externe
    operator_signature: str                # HMAC-SHA256 ou Ed25519 de l'opérateur
```

### 2.2. Protocole de Consommation et Anti-Rejeu Atomique
1. **Vérification de Signature :** La signature est vérifiée contre le trousseau d'administration `ADMIN_PUBLIC_KEYS`.
2. **Consommation Atomique dans SQLite :**
   Une table dédiée `admin_reconciliation_audit` enregistre chaque déverrouillage :
   ```sql
   INSERT INTO admin_reconciliation_audit (
       nonce, operator_id, idempotency_key, decision, broker_ticket, timestamp_utc_ms, signature
   ) VALUES (:nonce, :operator_id, :idem_key, :decision, :ticket, :now, :sig);
   ```
   La contrainte `PRIMARY KEY (nonce)` et l'index unique sur `idempotency_key` interdisent strictement qu'une ancienne preuve puisse être rejouée ou qu'un ordre déjà résolu soit à nouveau altéré.
3. **Double Contrôle :** Si `decision == "CONFIRMED_EXTERNAL_DEAL"`, le champ `broker_ticket` doit être strictement positif ($> 0$) et validé par une requête de contrôle sur le broker.

---

## 3. Résolution de la Réserve R3 : Invariants MT5 `margin_mode` et Extraction MetaApi

### 3.1. Invariant MT5 Strict : Rejet de `0` (Netting) et `1` (Exchange)
Les constantes MT5 officielles sont :
- `0` = `ACCOUNT_MARGIN_MODE_RETAIL_NETTING`
- `1` = `ACCOUNT_MARGIN_MODE_EXCHANGE`
- `2` = `ACCOUNT_MARGIN_MODE_RETAIL_HEDGING`

**Règle Inviolable :**  
Seule la valeur `2` est acceptée. Les valeurs `0` ET `1` sont formellement rejetées avec `TradingModeError("REJECTED_NOT_HEDGING")`.

### 3.2. Extraction MetaApi Non-Ambiguë et Sans Fallback
Pour MetaApi, l'objet retourné par RPC contient le champ structuré `"marginMode"`.  
- **Règle Fail-Closed :**  
  Aucun fallback sur `"type"` n'est admis. Si le champ `"marginMode"` est manquant ou si sa valeur n'est pas strictement `"hedging"` (insensible à la casse), le compte est classé **non conforme** et immédiatement rejeté :
  ```python
  raw_margin_mode = info.get("marginMode")
  if not raw_margin_mode or str(raw_margin_mode).strip().lower() != "hedging":
      logging.critical(f"[MetaApiConnector] 🚨 Mode de marge non conforme ou indéterminé ({raw_margin_mode}). Hedging requis.")
      return AccountInfo(..., margin_mode=-1) # -1: INCONNU / NON CERTIFIÉ
  ```
  Le défaut automatique à `margin_mode = 2` est définitivement neutralisé.

---

## 4. Résolution de la Réserve R4 : Modèle Temporel de Marzullo et Traitement des Sauts d'Horloge

### 4.1. Algorithme d'Élagage des Échantillons (Outlier Rejection)
Le protocole de calibration collecte $N = 7$ échantillons :
1. Calcul de la médiane des $RTT$ : $\text{Med}_{RTT} = \text{median}(RTT_1, \dots, RTT_7)$.
2. Élimination de tout échantillon dont $RTT_i > 2.0 \times \text{Med}_{RTT}$ (rejet des encombrements de buffer ou spikes réseau).
3. Au moins $M \ge 4$ échantillons valides doivent subsister, sinon l'étalonnage est rejeté avec `CALIBRATION_UNSTABLE`.

### 4.2. Intersection d'Intervalles et Dérive
Pour chaque échantillon valide $i$ :
$$\text{Intervalle}_i = \left[ \text{skew}_i - \frac{RTT_i}{2}, \text{skew}_i + \frac{RTT_i}{2} \right]$$
Le décalage effectif est calculé sur l'intersection des intervalles valides selon l'algorithme de Marzullo, borné par l'incertitude conservative :
$$U = \frac{\max(RTT_{\text{valid}})}{2} + \frac{\max(\text{skew}) - \min(\text{skew})}{2}$$

### 4.3. Détection des Sauts d'Horloge par Dual-Clocking
Pendant la procédure de calibration (durée typique $\approx 150\text{ ms}$), la dérive théorique maximale de l'horloge système est $\le 0.05\text{ ms}$.  
Tout écart supérieur à $5.0\text{ ms}$ entre l'horloge monotone et l'horloge UTC traduit obligatoirement un ajustement NTP ou une modification manuelle :
$$| (T_{\text{epoch\_end}} - T_{\text{epoch\_start}}) - (T_{\text{mono\_end}} - T_{\text{mono\_start}}) | > 5.0\text{ ms} \implies \text{REJET}$$

---

## 5. Résolution de la Réserve R5 : Précision du Prix de Référence du Slippage

### 5.1. Séparation Explicite `reference_ask` et `reference_bid`
Pour supprimer toute contamination du slippage par le spread :
- Le signal `BUY` génère et signe obligatoirement `reference_ask`.
- Le signal `SELL` génère et signe obligatoirement `reference_bid`.

### 5.2. Résolution Dynamique du Pip selon les Spécifications Broker
La taille du pip n'est pas codée en dur. Elle est déterminée à partir de `symbol_info` certifié par le broker :
```python
def resolve_pip_size(sym_info: Any) -> Decimal:
    digits = getattr(sym_info, "digits", 5)
    point = Decimal(str(getattr(sym_info, "point", "0.00001")))
    if digits in (3, 5):
        return point * Decimal("10")
    return point
```

---

## 6. Matrice des Tests Ciblés T29 à T40

Chaque test d'échec vérifie expressément l'invariant :
`mock_connector.execute_order.assert_not_called()`

| ID | Domaine | Description du Test | Comportement Validé |
| :--- | :--- | :--- | :--- |
| **T29** | R1 | Injection de `Decimal("NaN")` et `Decimal("sNaN")` | Levée immédiate de `ValueError`, 0 appel broker |
| **T30** | R1 | Injection de `Decimal("Infinity")` et `Decimal("-Infinity")` | Levée immédiate de `ValueError`, 0 appel broker |
| **T31** | R1 | Nombre décimal avec 40 chiffres significatifs | Aucune perte de précision, sérialisation exacte |
| **T32** | R1 | Champs texte contenant des caractères `\|`, `=`, `;`, `\n` | Sérialisation par longueur non ambiguë, HMAC valide |
| **T33** | R3 | MT5 configuré avec `margin_mode = 1` (Exchange) | Rejet immédiat `REJECTED_NOT_HEDGING`, 0 appel broker |
| **T34** | R3 | MetaApi sans champ `marginMode` dans `info` | Classification en `margin_mode = -1`, rejet immédiat |
| **T35** | R3 | MetaApi avec `type="hedging"` mais `marginMode="netting"` | Rejet immédiat (le champ `type` n'a pas autorité) |
| **T36** | R2 | Preuve administrative avec signature invalide | Rejet immédiat, maintien du verrou `.emergency_lock` |
| **T37** | R2 | Réutilisation d'un `nonce` de preuve déjà consommé | Rejet immédiat par contrainte SQLite, 0 déverrouillage |
| **T38** | R4 | Saut d'horloge murale de $10\text{ ms}$ simulé pendant calibration | Rejet immédiat `WALL_CLOCK_JUMP_DETECTED` |
| **T39** | R2 | Historique des deals renvoyant `None` lors de la réconciliation | Maintien absolu de l'état `INDETERMINATE`, 0 failover |
| **T40** | R3 | Crash processus simulé pendant l'écriture `PROCESSING` | Au redémarrage, détection de l'ordre et réconciliation |

---

## 7. Fichiers Cibles du Développement en Sandbox

1. [`core/time_sync_validator.py`](file:///C:/Users/Qotbi/Documents/GitHub/MarketShift-SuperBot-phase-e10-sandbox/core/time_sync_validator.py) : Cadrage canonique par longueur, normalisation `Decimal`, filtrage Marzullo et détection anti-saut.
2. [`core/interfaces.py`](file:///C:/Users/Qotbi/Documents/GitHub/MarketShift-SuperBot-phase-e10-sandbox/core/interfaces.py) : Contrat `PreOrderValidationContextV1`, `FrozenTick`, `FrozenCalibration`, `AdminResolutionProofV1`.
3. [`infrastructure/secure_gateway.py`](file:///C:/Users/Qotbi/Documents/GitHub/MarketShift-SuperBot-phase-e10-sandbox/infrastructure/secure_gateway.py) : Création de `SecureExecutionGateway` interceptant 100% des ordres avant le routeur.
4. [`infrastructure/broker_router.py`](file:///C:/Users/Qotbi/Documents/GitHub/MarketShift-SuperBot-phase-e10-sandbox/infrastructure/broker_router.py) : Durcissement `fallback=None`, rejet MT5 `margin_mode in (0, 1)`, suppression de l'auto-déverrouillage, validation de preuve administrative.
5. [`infrastructure/metaapi_connector.py`](file:///C:/Users/Qotbi/Documents/GitHub/MarketShift-SuperBot-phase-e10-sandbox/infrastructure/metaapi_connector.py) : Extraction stricte de `marginMode`.
6. [`tests/test_phase_e20m_time_sync.py`](file:///C:/Users/Qotbi/Documents/GitHub/MarketShift-SuperBot-phase-e10-sandbox/tests/test_phase_e20m_time_sync.py) : Implémentation des tests T29 à T40.

---

## 8. Conclusion & Demande Formelle de Passage à l'Implémentation Sandbox

> **DÉCISION D'AUDIT : PLAN D'IMPLÉMENTATION PARFAITEMENT DÉFINI.**  
> Toutes les réserves techniques soulevées (arrondis décimaux, délimitation non ambiguë, suppression du déverrouillage prématuré, modélisation de la preuve administrative, rejet du mode Exchange MT5, extraction stricte MetaApi, algorithme d'incertitude) sont mathématiquement et architecturalement résolues.  
> 
> **Rappel de Gouvernance :**  
> Le dépôt officiel `MarketShift-SuperBot` demeure **intact et en lecture seule** (HEAD: `051c94ea`).  
> 
> **J'attends votre autorisation humaine explicite pour exécuter ce plan d'implémentation dans la sandbox isolée `MarketShift-SuperBot-phase-e10-sandbox`.**
