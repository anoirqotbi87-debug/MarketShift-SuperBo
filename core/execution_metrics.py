import threading
from typing import Dict, List, Any, Optional


class ExecutionMetricsCollector:
    """
    Collecteur thread-safe des métriques d'exécution et de latence (RTS 6 / MiFID II).
    Mesure la qualité d'exécution des ordres, le slippage (absolu & signé),
    les percentiles de latence et la ventilation par symbole.
    """

    def __init__(self, max_history: int = 200):
        self._lock = threading.Lock()
        self.max_history = max_history

        self.orders_attempted: int = 0
        self.orders_executed: int = 0
        self.excessive_slippage_count: int = 0

        self.last_routing_latency_ms: float = 0.0
        self._latencies_ms: List[float] = []
        self._slippages_pips: List[float] = []
        self._signed_slippages_pips: List[float] = []
        self._by_symbol: Dict[str, Dict[str, Any]] = {}

        self.total_pretrade_rejections: int = 0
        self.rejections_by_reason: Dict[str, int] = {}

    def record_order_attempt(self) -> None:
        """Enregistre une tentative de routage d'ordre."""
        with self._lock:
            self.orders_attempted += 1

    def record_order_execution(
        self,
        latency_ms: float,
        slippage_pips: float = 0.0,
        success: bool = True,
        symbol: Optional[str] = None,
        signed_slippage_pips: Optional[float] = None,
        excessive_slippage: bool = False,
    ) -> None:
        """Enregistre le résultat de l'exécution d'un ordre (latence, slippage, symbole)."""
        with self._lock:
            self.last_routing_latency_ms = round(latency_ms, 2)
            self._latencies_ms.append(latency_ms)
            if len(self._latencies_ms) > self.max_history:
                self._latencies_ms.pop(0)

            abs_slip = abs(slippage_pips)
            signed_slip = (
                float(signed_slippage_pips)
                if signed_slippage_pips is not None
                else float(slippage_pips)
            )

            if success:
                self.orders_executed += 1
                self._slippages_pips.append(abs_slip)
                if len(self._slippages_pips) > self.max_history:
                    self._slippages_pips.pop(0)

                self._signed_slippages_pips.append(signed_slip)
                if len(self._signed_slippages_pips) > self.max_history:
                    self._signed_slippages_pips.pop(0)

                if excessive_slippage:
                    self.excessive_slippage_count += 1

            if symbol:
                sym = symbol.strip().upper()
                bucket = self._by_symbol.setdefault(
                    sym,
                    {
                        "orders_executed": 0,
                        "orders_failed": 0,
                        "latencies_ms": [],
                        "slippages_pips": [],
                    },
                )
                bucket["latencies_ms"].append(latency_ms)
                if len(bucket["latencies_ms"]) > self.max_history:
                    bucket["latencies_ms"].pop(0)
                if success:
                    bucket["orders_executed"] += 1
                    bucket["slippages_pips"].append(abs_slip)
                    if len(bucket["slippages_pips"]) > self.max_history:
                        bucket["slippages_pips"].pop(0)
                else:
                    bucket["orders_failed"] += 1

    def record_pretrade_rejection(self, reason: str) -> None:
        """Enregistre un rejet en amont par le PreTradeValidator."""
        clean_reason = reason.strip() if reason else "UNKNOWN_REASON"
        with self._lock:
            self.total_pretrade_rejections += 1
            self.rejections_by_reason[clean_reason] = (
                self.rejections_by_reason.get(clean_reason, 0) + 1
            )

    @staticmethod
    def _percentile(values: List[float], pct: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
        return ordered[idx]

    def get_metrics(self) -> Dict[str, Any]:
        """Retourne un snapshot complet des métriques d'exécution."""
        with self._lock:
            avg_latency = (
                sum(self._latencies_ms) / len(self._latencies_ms)
                if self._latencies_ms
                else 0.0
            )
            p95_latency = self._percentile(self._latencies_ms, 95.0)
            avg_slippage = (
                sum(self._slippages_pips) / len(self._slippages_pips)
                if self._slippages_pips
                else 0.0
            )
            avg_signed_slippage = (
                sum(self._signed_slippages_pips) / len(self._signed_slippages_pips)
                if self._signed_slippages_pips
                else 0.0
            )
            max_slippage = max(self._slippages_pips) if self._slippages_pips else 0.0
            fill_rate = (
                (self.orders_executed / self.orders_attempted * 100.0)
                if self.orders_attempted > 0
                else 0.0
            )

            by_symbol_summary: Dict[str, Dict[str, Any]] = {}
            for sym, data in self._by_symbol.items():
                lats = data["latencies_ms"]
                slips = data["slippages_pips"]
                by_symbol_summary[sym] = {
                    "orders_executed": data["orders_executed"],
                    "orders_failed": data["orders_failed"],
                    "avg_latency_ms": round(sum(lats) / len(lats), 2) if lats else 0.0,
                    "avg_slippage_pips": round(sum(slips) / len(slips), 2) if slips else 0.0,
                    "max_slippage_pips": round(max(slips), 2) if slips else 0.0,
                }

            return {
                "avg_routing_latency_ms": round(avg_latency, 2),
                "p95_routing_latency_ms": round(p95_latency, 2),
                "last_routing_latency_ms": round(self.last_routing_latency_ms, 2),
                "fill_rate_pct": round(fill_rate, 2),
                "avg_slippage_pips": round(avg_slippage, 2),
                "avg_signed_slippage_pips": round(avg_signed_slippage, 2),
                "max_slippage_pips": round(max_slippage, 2),
                "excessive_slippage_count": self.excessive_slippage_count,
                "orders_attempted": self.orders_attempted,
                "orders_executed": self.orders_executed,
                "by_symbol": by_symbol_summary,
                "pretrade_rejections": {
                    "total": self.total_pretrade_rejections,
                    "by_reason": dict(self.rejections_by_reason),
                },
            }

    def reset(self) -> None:
        """Réinitialise les métriques (utile pour les tests et le rollover)."""
        with self._lock:
            self.orders_attempted = 0
            self.orders_executed = 0
            self.excessive_slippage_count = 0
            self.last_routing_latency_ms = 0.0
            self._latencies_ms.clear()
            self._slippages_pips.clear()
            self._signed_slippages_pips.clear()
            self._by_symbol.clear()
            self.total_pretrade_rejections = 0
            self.rejections_by_reason.clear()


# Instance singleton globale
execution_metrics = ExecutionMetricsCollector()
