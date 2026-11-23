"""
Validation des contraintes de volume broker MetaTrader 5 / MetaApi (SEC02-17 / Passe 4.4).
Garantit l'exactitude arithmétique en Decimal, le respect des bornes [min, max]
et l'alignement strict sur le pas de cotation (volume_step).
Valide inconditionnellement les paramètres du broker et applique des règles strictes par scénario métier :
- Exécution complète (CONFIRMED_EXTERNAL_DEAL) : V_fill == V_req, V_rem == 0
- Exécution partielle (PARTIALLY_FILLED) : V_fill > 0, V_rem > 0, V_fill + V_rem == V_req, les deux respectant min/max/step
- Annulation / Absence vérifiée (ABORTED_VERIFIED_ABSENT) : V_fill == 0, V_rem == V_req
- Liste fermée et rejet systématique de toute décision inconnue ou non autorisée (SEC02-44-A).
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Tuple, Optional, Set, FrozenSet

ALLOWED_RESOLUTION_DECISIONS: FrozenSet[str] = frozenset({
    "CONFIRMED_EXTERNAL_DEAL",
    "PARTIALLY_FILLED",
    "ABORTED_VERIFIED_ABSENT"
})

ALLOWED_TERMINAL_STATES_MAPPING = {
    "CONFIRMED_EXTERNAL_DEAL": frozenset({"FILLED", "DEAL_CONFIRMED", "ORDER_STATE_FILLED"}),
    "PARTIALLY_FILLED": frozenset({
        "PARTIALLY_FILLED", "ORDER_STATE_PARTIALLY_FILLED",
        "CANCELED", "ORDER_STATE_CANCELED", "EXPIRED", "ORDER_STATE_EXPIRED"
    }),
    "ABORTED_VERIFIED_ABSENT": frozenset({
        "ORDER_STATE_CANCELED", "ORDER_STATE_REJECTED", "ORDER_STATE_EXPIRED",
        "CANCELED", "REJECTED", "EXPIRED"
    })
}


class BrokerVolumeConstraintError(ValueError):
    """Exception levée lorsqu'un volume ne respecte pas les contraintes de cotation du broker."""
    pass


@dataclass(frozen=True)
class BrokerVolumeSpecs:
    """Spécifications de négociation d'un symbole broker."""
    min_volume: Decimal
    max_volume: Decimal
    volume_step: Decimal

    def __post_init__(self):
        for name, val in [("min_volume", self.min_volume), ("max_volume", self.max_volume), ("volume_step", self.volume_step)]:
            if not isinstance(val, Decimal) or not val.is_finite():
                raise BrokerVolumeConstraintError(f"Le paramètre '{name}' doit être un Decimal fini valide.")
        if self.min_volume <= Decimal("0"):
            raise BrokerVolumeConstraintError(f"min_volume doit être strictement positif (>0), reçu: {self.min_volume}")
        if self.max_volume < self.min_volume:
            raise BrokerVolumeConstraintError(f"max_volume ({self.max_volume}) ne peut être inférieur à min_volume ({self.min_volume})")
        if self.volume_step <= Decimal("0"):
            raise BrokerVolumeConstraintError(f"volume_step doit être strictement positif (>0), reçu: {self.volume_step}")


def validate_broker_volume_constraints(
    volume: Decimal,
    min_volume: Decimal,
    max_volume: Decimal,
    volume_step: Decimal,
    allow_zero: bool = False
) -> None:
    """
    Vérifie qu'un volume respecte les contraintes broker :
    - Valide inconditionnellement que tous les paramètres sont des Decimal finis et cohérents
    - min_volume > 0, max_volume >= min_volume, volume_step > 0
    - Si allow_zero est True et volume == 0, la validation réussit (uniquement après vérification des paramètres)
    - min_volume <= volume <= max_volume
    - (volume - min_volume) est un multiple entier exact de volume_step
    """
    # 1. Contrôle strict de type et de finitude sur TOUS les paramètres
    for name, val in [("volume", volume), ("min_volume", min_volume), ("max_volume", max_volume), ("volume_step", volume_step)]:
        if not isinstance(val, Decimal) or not val.is_finite():
            raise BrokerVolumeConstraintError(f"Le paramètre '{name}' doit être un Decimal fini, reçu: {val}")

    # 2. Validation inconditionnelle de la cohérence des paramètres broker
    if min_volume <= Decimal("0"):
        raise BrokerVolumeConstraintError(f"min_volume doit être strictement positif (>0), reçu: {min_volume}")

    if max_volume < min_volume:
        raise BrokerVolumeConstraintError(f"max_volume ({max_volume}) ne peut être inférieur à min_volume ({min_volume})")

    if volume_step <= Decimal("0"):
        raise BrokerVolumeConstraintError(f"volume_step doit être strictement positif (>0), reçu: {volume_step}")

    if volume < Decimal("0"):
        raise BrokerVolumeConstraintError(f"Le volume ne peut pas être strictement négatif, reçu: {volume}")

    # 3. Cas particulier autorisé : volume nul pour attestation d'absence ou reliquat nul
    if allow_zero and volume == Decimal("0"):
        return

    # 4. Respect des bornes et du pas
    if volume < min_volume:
        raise BrokerVolumeConstraintError(f"Volume ({volume}) inférieur au minimum broker ({min_volume})")

    if volume > max_volume:
        raise BrokerVolumeConstraintError(f"Volume ({volume}) supérieur au maximum broker ({max_volume})")

    remainder = (volume - min_volume) % volume_step
    if remainder != Decimal("0"):
        raise BrokerVolumeConstraintError(
            f"Volume ({volume}) n'est pas un multiple exact de volume_step ({volume_step}) "
            f"à partir de min_volume ({min_volume}). Reste: {remainder}"
        )


def validate_resolution_volume_scenario(
    requested_volume: Decimal,
    filled_volume: Decimal,
    remaining_volume: Decimal,
    decision: str,
    specs: Optional[BrokerVolumeSpecs] = None,
    broker_volume_specs: Optional[BrokerVolumeSpecs] = None,
    terminal_state: Optional[str] = None
) -> None:
    """
    Valide l'ensemble des volumes d'une résolution administrative selon le scénario métier exact (SEC02-44-A) :
    1. Liste fermée des décisions autorisées : rejet systématique de toute décision inconnue ou non autorisée.
    2. requested_volume doit être strictement valide (min <= req <= max et aligné sur volume_step).
    3. Conservation arithmétique stricte : requested_volume == filled_volume + remaining_volume.
    4. Scénario 'CONFIRMED_EXTERNAL_DEAL' (Exécution intégrale) :
       - filled_volume == requested_volume
       - remaining_volume == Decimal("0") obligatoire
       - Si terminal_state est fourni, doit correspondre à une exécution complète.
    5. Scénario 'PARTIALLY_FILLED' (Exécution partielle) :
       - filled_volume > Decimal("0") et respecte min/max/step.
       - remaining_volume > Decimal("0") obligatoire et respecte min/max/step.
       - Si terminal_state est fourni, doit correspondre à une exécution partielle.
    6. Scénario 'ABORTED_VERIFIED_ABSENT' (Ordre annulé / absent vérifié) :
       - filled_volume == Decimal("0") obligatoirement.
       - remaining_volume == requested_volume obligatoirement.
       - Si terminal_state est fourni, doit correspondre à une annulation / rejet / absence.
    """
    # 0. Contrôle de la spécification de volume
    if specs is None and broker_volume_specs is not None:
        specs = broker_volume_specs
    if specs is None:
        raise BrokerVolumeConstraintError("Spécifications de volume broker obligatoires (specs ou broker_volume_specs).")
    if not isinstance(specs, BrokerVolumeSpecs):
        raise BrokerVolumeConstraintError("Les spécifications broker doivent être une instance valide de BrokerVolumeSpecs.")

    # 1. Liste fermée et rejet strict de toute décision inconnue (SEC02-44-A)
    if not isinstance(decision, str) or decision not in ALLOWED_RESOLUTION_DECISIONS:
        raise BrokerVolumeConstraintError(
            f"Décision administrative inconnue ou non autorisée: '{decision}'. "
            f"Décisions autorisées (liste fermée): {sorted(ALLOWED_RESOLUTION_DECISIONS)}"
        )

    # 1b. Validation stricte préalable de type, finitude et positivité sur TOUS les volumes (SEC02-45-A1)
    for name, vol in [("requested_volume", requested_volume), ("filled_volume", filled_volume), ("remaining_volume", remaining_volume)]:
        if not isinstance(vol, Decimal) or not vol.is_finite():
            raise BrokerVolumeConstraintError(
                f"Le paramètre '{name}' doit être une instance stricte de Decimal fini (NaN et Infinis strictement rejetés), reçu: {vol}"
            )
        if vol < Decimal("0"):
            raise BrokerVolumeConstraintError(
                f"Le paramètre '{name}' ne peut pas être strictement négatif, reçu: {vol}"
            )

    # 2. Validation inconditionnelle de requested_volume (pas de allow_zero pour le volume demandé)
    validate_broker_volume_constraints(
        volume=requested_volume,
        min_volume=specs.min_volume,
        max_volume=specs.max_volume,
        volume_step=specs.volume_step,
        allow_zero=False
    )

    # 3. Principe fondamental de conservation du volume
    if requested_volume != (filled_volume + remaining_volume):
        raise BrokerVolumeConstraintError(
            f"Violation de la conservation du volume : requested ({requested_volume}) "
            f"!= filled ({filled_volume}) + remaining ({remaining_volume})"
        )

    # 4. Cohérence terminal_state si fourni
    if terminal_state is not None:
        allowed_states = ALLOWED_TERMINAL_STATES_MAPPING.get(decision, frozenset())
        if terminal_state not in allowed_states:
            raise BrokerVolumeConstraintError(
                f"Incohérence entre décision '{decision}' et terminal_state broker '{terminal_state}'. "
                f"États autorisés pour {decision}: {sorted(allowed_states)}"
            )

    # 5. Contrôles stricts et distincts par scénario métier

    # Scénario A : Exécution intégrale confirmée
    if decision == "CONFIRMED_EXTERNAL_DEAL":
        if remaining_volume != Decimal("0"):
            raise BrokerVolumeConstraintError(
                f"Pour une exécution intégrale (CONFIRMED_EXTERNAL_DEAL), le volume restant doit être exactement 0, "
                f"reçu remaining_volume={remaining_volume} (utiliser PARTIALLY_FILLED si exécution partielle)"
            )
        if filled_volume != requested_volume:
            raise BrokerVolumeConstraintError(
                f"Pour une exécution intégrale (CONFIRMED_EXTERNAL_DEAL), le volume exécuté ({filled_volume}) "
                f"doit être strictement égal au volume demandé ({requested_volume})"
            )
        validate_broker_volume_constraints(
            volume=filled_volume,
            min_volume=specs.min_volume,
            max_volume=specs.max_volume,
            volume_step=specs.volume_step,
            allow_zero=False
        )

    # Scénario B : Exécution partielle confirmée
    elif decision == "PARTIALLY_FILLED":
        if filled_volume <= Decimal("0"):
            raise BrokerVolumeConstraintError(
                f"Pour une exécution partielle (PARTIALLY_FILLED), le volume exécuté doit être strictement positif (>0), "
                f"reçu: {filled_volume}"
            )
        if remaining_volume <= Decimal("0"):
            raise BrokerVolumeConstraintError(
                f"Pour une exécution partielle (PARTIALLY_FILLED), le volume restant doit être strictement positif (>0), "
                f"reçu: {remaining_volume} (utiliser CONFIRMED_EXTERNAL_DEAL si exécution totale)"
            )
        # Validation stricte des deux volumes contre les contraintes de lotissement broker
        validate_broker_volume_constraints(
            volume=filled_volume,
            min_volume=specs.min_volume,
            max_volume=specs.max_volume,
            volume_step=specs.volume_step,
            allow_zero=False
        )
        validate_broker_volume_constraints(
            volume=remaining_volume,
            min_volume=specs.min_volume,
            max_volume=specs.max_volume,
            volume_step=specs.volume_step,
            allow_zero=False
        )

    # Scénario C : Ordre annulé / absent vérifié
    elif decision == "ABORTED_VERIFIED_ABSENT":
        if filled_volume != Decimal("0"):
            raise BrokerVolumeConstraintError(
                f"Pour un ordre avorté / absent (ABORTED_VERIFIED_ABSENT), le volume exécuté doit être exactement 0, "
                f"reçu: {filled_volume}"
            )
        if remaining_volume != requested_volume:
            raise BrokerVolumeConstraintError(
                f"Pour un ordre avorté (ABORTED_VERIFIED_ABSENT), le volume restant ({remaining_volume}) "
                f"doit être égal au volume demandé ({requested_volume})"
            )
