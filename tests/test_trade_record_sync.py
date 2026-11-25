"""Vérifie la synchro TradeRecord : sens réel BUY/SELL et enregistrement du close_price."""
from types import SimpleNamespace
from unittest.mock import MagicMock

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from application.engine import Engine
from infrastructure.database import Base
from infrastructure.models import TradeRecord


def test_sync_history_inverts_close_deal_direction_and_stores_close_price():
    # Deal de clôture MT5 (entry=1, type=0 DEAL_TYPE_BUY) -> position d'origine SELL
    close_sell_deal = SimpleNamespace(
        ticket=999001,
        symbol="USOILc",
        type=0,  # DEAL_TYPE_BUY
        entry=1,  # DEAL_ENTRY_OUT
        volume=0.03,
        profit=-8.31,
        price=83.155,
        magic=10801,
        time=1764100943,
    )

    assert Engine._deal_position_direction(close_sell_deal) == "SELL"

    # Base SQLite en mémoire pour tester la persistance réelle TradeRecord
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    Session = sessionmaker(bind=eng)
    db = Session()

    engine_obj = Engine.__new__(Engine)
    engine_obj.connector = MagicMock()
    engine_obj.connector.get_history_deals.return_value = [close_sell_deal]
    engine_obj._deals_initialized = True
    engine_obj._seen_deal_tickets = {999001}
    engine_obj._closed_trades_cache = []
    engine_obj.position_sizer = MagicMock()
    engine_obj.notifier = None
    engine_obj.db = db
    engine_obj.state_manager = MagicMock()
    engine_obj.state_manager.account = SimpleNamespace(login=123456)

    engine_obj._refresh_kelly_history()

    rec = db.query(TradeRecord).filter(TradeRecord.ticket == 999001).one()
    assert rec.type == "SELL"
    assert rec.close_price == 83.155
    assert rec.profit == -8.31
    assert rec.magic == 10801
    db.close()
