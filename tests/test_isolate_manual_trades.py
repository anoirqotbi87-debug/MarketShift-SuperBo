"""Tests unitaires garantissant l'isolation des trades manuels (magic=0) hors Kelly & Cooldown (PR #89)."""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from application.engine import Engine
from application.position_sizer import PositionSizer
from infrastructure.models import Base, TradeRecord
from risk.pretrade_validator import PreTradeValidator


def _make_inmemory_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return Session()


def test_pretrade_validator_ignores_manual_magic0_losses():
    db = _make_inmemory_db()
    for i in range(3):
        db.add(TradeRecord(ticket=100 + i, magic=0, symbol="XAUUSDc", profit=-500.0, volume=0.25, type="SELL"))
    db.commit()

    validator = PreTradeValidator(db_session=db)
    validator._check_consecutive_losses()
    assert validator._cooldown_until == 0.0

    # Ajouter 3 pertes du bot (magic != 0) -> cooldown déclenché
    for i in range(3):
        db.add(TradeRecord(ticket=200 + i, magic=100001, symbol="EURUSDc", profit=-5.0, volume=0.01, type="BUY"))
    db.commit()

    validator._check_consecutive_losses()
    assert validator._cooldown_until > time.time()


def test_position_sizer_load_from_db_ignores_manual_magic0():
    db = _make_inmemory_db()
    db.add(TradeRecord(ticket=1, magic=0, symbol="XAUUSDc", profit=-1312.8, volume=0.25, type="SELL"))
    db.add(TradeRecord(ticket=2, magic=100001, symbol="EURUSDc", profit=12.0, volume=0.01, type="BUY"))
    db.add(TradeRecord(ticket=3, magic=100002, symbol="GBPUSDc", profit=-4.0, volume=0.01, type="SELL"))
    db.commit()

    ps = PositionSizer(db_session=db)
    ps._load_from_db()
    assert len(ps._trade_history) == 2
    assert all(t["pnl"] != -1312.8 for t in ps._trade_history)


def test_engine_refresh_kelly_history_filters_out_magic0_deals():
    eng = object.__new__(Engine)
    eng.db = None
    eng.notifier = None
    eng._deals_initialized = True
    eng._seen_deal_tickets = set()
    eng._closed_trades_cache = None
    eng._ticket_strategy_map = {}
    eng.position_sizer = MagicMock()
    eng.state_manager = SimpleNamespace(account=SimpleNamespace(login=253754374))
    eng.connector = SimpleNamespace(
        get_history_deals=lambda *args, **kwargs: [
            SimpleNamespace(ticket=1, position_id=1, symbol="XAUUSDc", profit=-1312.8, volume=0.25, magic=0, type=1, entry=1, price=3599.9, time=1700000000),
            SimpleNamespace(ticket=2, position_id=2, symbol="EURUSDc", profit=10.5, volume=0.01, magic=100001, type=0, entry=1, price=1.095, time=1700000100),
        ]
    )

    eng._refresh_kelly_history()
    eng.position_sizer.update_history.assert_called_once()
    passed_deals = eng.position_sizer.update_history.call_args[0][0]
    assert len(passed_deals) == 1
    assert passed_deals[0]["ticket"] == 2
    assert passed_deals[0]["magic"] == 100001


def test_pretrade_validator_ignores_expired_consecutive_losses_older_than_cooldown():
    from datetime import datetime, timedelta
    db = _make_inmemory_db()
    old_time = datetime.now() - timedelta(hours=3)
    for i in range(3):
        db.add(TradeRecord(
            ticket=300 + i,
            magic=100001,
            symbol="EURJPYc",
            profit=-2.0,
            volume=0.01,
            type="SELL",
            close_time=old_time + timedelta(minutes=i),
        ))
    db.commit()

    validator = PreTradeValidator(db_session=db)
    validator._check_consecutive_losses()
    assert validator._cooldown_until == 0.0


def test_pretrade_validator_uses_remaining_cooldown_for_recent_losses():
    from datetime import datetime, timedelta
    db = _make_inmemory_db()
    recent_time = datetime.now() - timedelta(minutes=5)
    for i in range(3):
        db.add(TradeRecord(
            ticket=400 + i,
            magic=100001,
            symbol="USDCHFc",
            profit=-2.0,
            volume=0.01,
            type="SELL",
            close_time=recent_time,
        ))
    db.commit()

    validator = PreTradeValidator(db_session=db)
    validator._check_consecutive_losses()
    remaining = validator._cooldown_until - time.time()
    # 20 min - 5 min = ~15 min (900s)
    assert 840.0 <= remaining <= 930.0


def test_pretrade_validator_clears_cooldown_on_winning_trade():
    from datetime import datetime, timedelta
    db = _make_inmemory_db()
    now = datetime.now()
    for i in range(3):
        db.add(TradeRecord(
            ticket=500 + i,
            magic=100001,
            symbol="XAUUSDm",
            profit=-3.0,
            volume=0.01,
            type="BUY",
            close_time=now - timedelta(minutes=2),
        ))
    db.commit()

    validator = PreTradeValidator(db_session=db)
    validator._check_consecutive_losses()
    assert validator._cooldown_until > time.time()

    # Un trade ouvert clôture ensuite en gain -> lève le cooldown immédiatement
    db.add(TradeRecord(
        ticket=503,
        magic=100001,
        symbol="BTCUSDm",
        profit=0.88,
        volume=0.01,
        type="BUY",
        close_time=now,
    ))
    db.commit()

    validator._check_consecutive_losses()
    assert validator._cooldown_until == 0.0
