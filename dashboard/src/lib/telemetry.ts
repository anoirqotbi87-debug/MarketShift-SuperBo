import type { EngineLog, LogLevel, SignalData } from "@/types/trading";

export type TelemetryCategory = "TRADE" | "SIGNAL" | "REJECTION" | "SYSTEM";

export type TradeActionKind = "OPEN" | "CLOSE" | "TRAILING" | "ERROR" | "OTHER";

export interface ClassifiedLog {
  id: string;
  time: string;
  level: LogLevel;
  category: TelemetryCategory;
  tradeAction: TradeActionKind;
  symbol: string | null;
  summary: string;
  rawMessage: string;
}

export interface NormalizedSignalRow {
  symbol: string;
  direction: "BUY" | "SELL" | "HOLD";
  confidencePct: number;
  source: string;
  slPips?: number;
  tpPips?: number;
}

const KNOWN_SYMBOL_RE =
  /\b(EURUSD|GBPUSD|USDJPY|AUDUSD|USDCAD|USDCHF|NZDUSD|EURGBP|EURJPY|GBPJPY|XAUUSD|XAGUSD|SILVER|GOLD|US30|US100|US500|NAS100|SPX500|BTCUSD|ETHUSD|SOLUSD|WTI|BRENT)(?:m|\.raw|_i)?\b/i;

const REJECTION_REASON_LABELS: Record<string, string> = {
  correlation: "Double exposition (corrélation)",
  correlated_position: "Double exposition (corrélation)",
  double_exposure: "Double exposition (corrélation)",
  spread: "Spread trop élevé",
  high_spread: "Spread trop élevé",
  rate_limit: "Anti-rafale (cooldown)",
  cooldown: "Anti-rafale (cooldown)",
  revenge_trading: "Protection anti-revenge",
  revenge: "Protection anti-revenge",
  ml_confidence: "Confiance IA insuffisante",
  low_confidence: "Confiance IA insuffisante",
  confidence: "Confiance IA insuffisante",
  max_positions: "Nombre max de positions atteint",
  max_concurrent_trades: "Nombre max de positions atteint",
  margin: "Marge libre insuffisante",
  insufficient_margin: "Marge libre insuffisante",
  kill_switch: "Kill Switch actif",
  daily_loss: "Limite de perte journalière",
  market_closed: "Marché fermé",
  macro_embargo: "Embargo annonce macro",
  volatility: "Volatilité hors plage",
};

export function formatRejectionReason(key: string): string {
  const normalized = key.trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (REJECTION_REASON_LABELS[normalized]) {
    return REJECTION_REASON_LABELS[normalized];
  }
  return key
    .replace(/[_-]+/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

export function safeLogLevel(lvl: string | undefined, msg: string): LogLevel {
  if (lvl === "INFO" || lvl === "WARNING" || lvl === "ERROR" || lvl === "DEBUG") {
    return lvl;
  }
  if (/❌|🚫|Erreur|erreur|REJET|VETO|Traceback|Exception/i.test(msg)) return "ERROR";
  if (/⚠|⚠️|WARNING|bloqué|ignoré/i.test(msg)) return "WARNING";
  return "INFO";
}

export function formatLogTime(t: string): string {
  const d = new Date(t);
  if (Number.isNaN(d.getTime())) return t;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

export function extractSymbol(msg: string): string | null {
  const match = msg.match(KNOWN_SYMBOL_RE);
  if (!match) return null;
  return match[1].toUpperCase();
}

export function cleanLogMessage(msg: string): string {
  return msg
    .replace(/^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}[,.]\d+\s*-\s*(INFO|WARNING|ERROR|DEBUG)\s*-\s*/i, "")
    .replace(/^\[(Engine|OrderExecutor|DynamicTrailingStop|PreTradeValidator|Validator|MLPredictor|MLTrainer|BrokerRouter|TelegramBot|Startup|SignalAggregator)\]\s*/i, "")
    .trim();
}

export function classifyLog(log: EngineLog, index: number): ClassifiedLog {
  const raw = log.message ?? "";
  const level = safeLogLevel(log.level, raw);
  const symbol = extractSymbol(raw);
  const summary = cleanLogMessage(raw) || raw;

  // 1. Rejets pré-trade, sécurité & filtres de risque
  const isRejection =
    /\[PreTradeValidator\]|\[Validator\]|REJET|VETO|Double exposition|Revenge|Rate Limit|Spread trop|Kill Switch|Circuit Breaker|bloqué|on ignore|Confiance insuffisante|embargo/i.test(
      raw,
    );

  // 2. Trades exécutés, clôturés ou gérés (SL/TP/Trailing)
  const isTrade =
    !isRejection &&
    (/Ticket\s*#|Ordre exécuté|Ordre envoyé|Order executed|Position ouverte|Position clôturée|clôturé|closed|Trailing Stop|SL déplacé|SL remonté|Breakeven|TP atteint|SL atteint|AuditTrail|\b(BUY|SELL)\s+\d+(\.\d+)?\s+[A-Z0-9]+/i.test(
      raw,
    ));

  // 3. Signaux IA / Stratégies / Évaluations ML
  const isSignal =
    !isRejection &&
    !isTrade &&
    (/\[MLPredictor\]|\[Signal|Signal\b|Confiance|Confidence|RSI_MACD|EMA|Breakout|Consensus|prédiction|prediction|proba|\b(BUY|SELL)\b.*%/i.test(
      raw,
    ));

  let category: TelemetryCategory = "SYSTEM";
  if (isTrade) category = "TRADE";
  else if (isRejection) category = "REJECTION";
  else if (isSignal) category = "SIGNAL";

  let tradeAction: TradeActionKind = "OTHER";
  if (category === "TRADE") {
    if (level === "ERROR" || /échec|failed|erreur|invalid stops/i.test(raw)) {
      tradeAction = "ERROR";
    } else if (/Trailing|SL déplacé|SL remonté|Breakeven/i.test(raw)) {
      tradeAction = "TRAILING";
    } else if (/clôtur|closed|TP atteint|SL atteint|PnL/i.test(raw)) {
      tradeAction = "CLOSE";
    } else {
      tradeAction = "OPEN";
    }
  }

  const rawTime = log.time ?? (log as { timestamp?: string }).timestamp ?? "--:--:--";
  return {
    id: `${rawTime}-${index}`,
    time: formatLogTime(rawTime),
    level,
    category,
    tradeAction,
    symbol,
    summary,
    rawMessage: raw,
  };
}

export function normalizeSignals(signals: Record<string, SignalData> | undefined): NormalizedSignalRow[] {
  if (!signals) return [];
  const rows: NormalizedSignalRow[] = Object.entries(signals).map(([symbol, data]) => {
    const rawDir = (data?.direction ?? "HOLD").toUpperCase();
    const direction: "BUY" | "SELL" | "HOLD" =
      rawDir === "BUY" || rawDir === "LONG"
        ? "BUY"
        : rawDir === "SELL" || rawDir === "SHORT"
          ? "SELL"
          : "HOLD";

    const rawConf = Number(data?.confidence ?? 0);
    const confidencePct = Number.isFinite(rawConf)
      ? rawConf <= 1
        ? rawConf * 100
        : rawConf
      : 0;

    return {
      symbol,
      direction,
      confidencePct: Math.max(0, Math.min(100, confidencePct)),
      source: data?.source || "Consensus IA",
      slPips: data?.sl_pips,
      tpPips: data?.tp_pips,
    };
  });

  // Signaux actifs (BUY/SELL) en tête, triés par confiance décroissante
  return rows.sort((a, b) => {
    const aActive = a.direction !== "HOLD" ? 1 : 0;
    const bActive = b.direction !== "HOLD" ? 1 : 0;
    if (aActive !== bActive) return bActive - aActive;
    if (b.confidencePct !== a.confidencePct) return b.confidencePct - a.confidencePct;
    return a.symbol.localeCompare(b.symbol);
  });
}
