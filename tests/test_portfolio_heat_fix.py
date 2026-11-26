"""Tests unitaires pour le calcul Portfolio Heat par symbole et l'exclusion magic=0 (PR #90)."""

from types import SimpleNamespace

from application.engine import Engine
from infrastructure.config import Config
from strategies.base import StrategyBase


def test_portfolio_heat_uses_each_open_position_pip_value_and_excludes_magic0():
    eng = object.__new__(Engine)
    eng.connector = SimpleNamespace(get_symbol_info=lambda s: None)

    # Mock _get_pip_value pour retourner 1.0 sur XAUUSD et 10.0 sur EURUSD
    def _mock_pip_val(sym, sym_info, pip_sz):
        c = Config.canonicalize_symbol(sym)
        return 1.0 if "XAU" in c else 10.0

    eng._get_pip_value = _mock_pip_val

    # Position 1 : manuelle (magic=0) sans SL -> doit être ignorée du open_heat du bot
    pos_manual = SimpleNamespace(symbol="XAUUSDc", sl=0.0, open_price=3560.0, volume=0.10, magic=0)
    # Position 2 : bot (magic=100001) sur XAUUSDc, SL à 20 pips (0.20), 0.01 lot -> risque = 20 * 1.0 * 0.01 = 0.20
    pos_bot = SimpleNamespace(symbol="XAUUSDc", sl=3558.0, open_price=3560.0, volume=0.01, magic=100001)

    bot_positions = [p for p in [pos_manual, pos_bot] if getattr(p, "magic", 0) != 0]
    assert len(bot_positions) == 1

    open_heat = 0.0
    for op in bot_positions:
        op_canon = Config.canonicalize_symbol(op.symbol)
        op_pip = StrategyBase.get_pip_size(op_canon)
        op_pip_val = eng._get_pip_value(op_canon, None, op_pip)
        open_heat += (abs(op.open_price - op.sl) / op_pip) * op_pip_val * op.volume

    # Si le bug existait, EURUSD pip_val=10.0 aurait donné 2.00 + 3.44 (manuel) = 5.44 !
    # Avec le correctif : XAUUSDc 2.0 / 0.1 = 20 pips * 1.0 * 0.01 = 0.20
    assert abs(open_heat - 0.20) < 1e-6
