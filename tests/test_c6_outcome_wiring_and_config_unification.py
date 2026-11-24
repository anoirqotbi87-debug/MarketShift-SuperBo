from types import SimpleNamespace
from unittest.mock import MagicMock

from application.engine import Engine
from infrastructure.config import AppConfig
from strategies.aggregator import SignalAggregator


def test_max_positions_is_unified_alias_to_max_concurrent_trades():
    cfg_default = AppConfig()
    assert cfg_default.MAX_POSITIONS == cfg_default.MAX_CONCURRENT_TRADES

    cfg_custom = AppConfig(MAX_CONCURRENT_TRADES=4)
    assert cfg_custom.MAX_CONCURRENT_TRADES == 4
    assert cfg_custom.MAX_POSITIONS == 4


def test_parse_strategy_sources_handles_single_and_confluence():
    assert Engine._parse_strategy_sources("SMC_US100") == ["SMC_US100"]
    assert Engine._parse_strategy_sources("Confluence_SMC_US100+RSI_MACD_US100") == [
        "SMC_US100",
        "RSI_MACD_US100",
    ]
    assert Engine._parse_strategy_sources("Aggregator_Single") == []
    assert Engine._parse_strategy_sources(None) == []


def test_refresh_kelly_history_records_c6_strategy_outcomes_without_notifier():
    strat_smc = SimpleNamespace(name="SMC_US100", weight=1.0)
    strat_rsi = SimpleNamespace(name="RSI_MACD_US100", weight=1.0)
    agg = SignalAggregator([strat_smc, strat_rsi], min_samples_for_adaptation=2)

    engine = Engine.__new__(Engine)
    engine.notifier = None  # Vérifie que le câblage C6 fonctionne même sans Telegram
    engine.db = None
    engine._deals_initialized = True
    engine._seen_deal_tickets = set()
    engine._closed_trades_cache = None
    engine._ticket_strategy_map = {}
    engine._symbol_aggregators = {"US100": agg}
    engine.position_sizer = MagicMock()
    engine.state_manager = SimpleNamespace(account=None)

    # Deux trades ouverts sur l'alias broker Exness 'USTECm' (1 simple + 1 confluence)
    engine._record_ticket_strategy(101, "USTECm", "SMC_US100")
    engine._record_ticket_strategy(102, "USTECm", "Confluence_SMC_US100+RSI_MACD_US100")

    deal1 = SimpleNamespace(
        ticket=5001, position_id=101, symbol="USTECm", profit=120.0, volume=0.05, type=0, entry=1, magic=1001, time=1700000000
    )
    deal2 = SimpleNamespace(
        ticket=5002, position_id=102, symbol="USTECm", profit=80.0, volume=0.05, type=0, entry=1, magic=1001, time=1700000060
    )
    engine.connector = MagicMock()
    engine.connector.get_history_deals.return_value = [deal1, deal2]

    engine._refresh_kelly_history()

    # Les deux deals ont été consommés et retirés du mapping (zéro fuite mémoire)
    assert engine._ticket_strategy_map == {}
    snapshot = agg.get_strategy_weights_snapshot()
    assert snapshot["SMC_US100"]["samples"] == 2
    assert snapshot["SMC_US100"]["effective_weight"] > snapshot["SMC_US100"]["base_weight"]
    assert snapshot["RSI_MACD_US100"]["samples"] == 1
