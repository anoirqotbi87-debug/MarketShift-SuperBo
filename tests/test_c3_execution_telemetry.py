from core.execution_metrics import ExecutionMetricsCollector


def test_execution_metrics_tracks_p95_signed_slippage_and_by_symbol():
    collector = ExecutionMetricsCollector(max_history=50)

    collector.record_order_attempt()
    collector.record_order_execution(
        latency_ms=10.0,
        slippage_pips=1.2,
        success=True,
        symbol="EURUSDM",
        signed_slippage_pips=1.2,
        excessive_slippage=False,
    )

    collector.record_order_attempt()
    collector.record_order_execution(
        latency_ms=100.0,
        slippage_pips=6.5,
        success=True,
        symbol="US30M",
        signed_slippage_pips=-6.5,  # amélioration de prix
        excessive_slippage=True,
    )

    collector.record_order_attempt()
    collector.record_order_execution(
        latency_ms=4000.0,
        success=False,
        symbol="US30M",
    )

    metrics = collector.get_metrics()
    assert metrics["orders_attempted"] == 3
    assert metrics["orders_executed"] == 2
    assert metrics["fill_rate_pct"] == 66.67
    assert metrics["p95_routing_latency_ms"] >= 100.0
    assert metrics["max_slippage_pips"] == 6.5
    assert metrics["avg_slippage_pips"] == 3.85
    assert metrics["avg_signed_slippage_pips"] == -2.65
    assert metrics["excessive_slippage_count"] == 1

    assert metrics["by_symbol"]["EURUSDM"]["orders_executed"] == 1
    assert metrics["by_symbol"]["US30M"]["orders_executed"] == 1
    assert metrics["by_symbol"]["US30M"]["orders_failed"] == 1
    assert metrics["by_symbol"]["US30M"]["max_slippage_pips"] == 6.5


def test_execution_metrics_reset_clears_symbol_buckets():
    collector = ExecutionMetricsCollector()
    collector.record_order_attempt()
    collector.record_order_execution(25.0, slippage_pips=0.5, success=True, symbol="XAUUSDm")
    collector.reset()
    metrics = collector.get_metrics()
    assert metrics["orders_executed"] == 0
    assert metrics["by_symbol"] == {}
    assert metrics["excessive_slippage_count"] == 0
