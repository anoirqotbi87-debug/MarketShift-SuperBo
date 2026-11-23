"""
tests/test_volume_validator.py — Tests unitaires de validation exacte Decimal des volumes broker.
"""
from decimal import Decimal
import pytest

from core.volume_validator import (
    BrokerVolumeConstraintError,
    BrokerVolumeSpecs,
    validate_broker_volume_constraints,
)


def test_valid_decimal_step_volumes_accepted():
    specs = BrokerVolumeSpecs(
        min_volume=Decimal("0.01"),
        max_volume=Decimal("100.00"),
        volume_step=Decimal("0.01"),
    )
    validate_broker_volume_constraints(Decimal("0.03"), specs.min_volume, specs.max_volume, specs.volume_step)
    validate_broker_volume_constraints(Decimal("0.05"), specs.min_volume, specs.max_volume, specs.volume_step)
    validate_broker_volume_constraints(Decimal("1.00"), specs.min_volume, specs.max_volume, specs.volume_step)


def test_volume_below_min_or_above_max_rejected():
    specs = BrokerVolumeSpecs(
        min_volume=Decimal("0.01"),
        max_volume=Decimal("10.00"),
        volume_step=Decimal("0.01"),
    )
    with pytest.raises(BrokerVolumeConstraintError):
        validate_broker_volume_constraints(Decimal("0.005"), specs.min_volume, specs.max_volume, specs.volume_step)
    with pytest.raises(BrokerVolumeConstraintError):
        validate_broker_volume_constraints(Decimal("10.01"), specs.min_volume, specs.max_volume, specs.volume_step)


def test_volume_not_aligned_to_step_rejected():
    specs = BrokerVolumeSpecs(
        min_volume=Decimal("0.05"),
        max_volume=Decimal("50.00"),
        volume_step=Decimal("0.05"),
    )
    with pytest.raises(BrokerVolumeConstraintError):
        validate_broker_volume_constraints(Decimal("0.07"), specs.min_volume, specs.max_volume, specs.volume_step)


def test_zero_negative_float_or_non_finite_rejected():
    specs = BrokerVolumeSpecs(
        min_volume=Decimal("0.01"),
        max_volume=Decimal("100.00"),
        volume_step=Decimal("0.01"),
    )
    for bad in (Decimal("0"), Decimal("-0.01"), Decimal("NaN"), Decimal("Infinity"), 0.05):
        with pytest.raises(BrokerVolumeConstraintError):
            validate_broker_volume_constraints(bad, specs.min_volume, specs.max_volume, specs.volume_step)

    # allow_zero=True autorise explicitement Decimal("0")
    validate_broker_volume_constraints(Decimal("0"), specs.min_volume, specs.max_volume, specs.volume_step, allow_zero=True)
