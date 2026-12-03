"use client";

import { memo, useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowDownRight,
  ArrowUpRight,
  BrainCircuit,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Cpu,
  LayoutGrid,
  List,
  Minus,
  Search,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Terminal,
  Zap,
} from "lucide-react";
import { fetchClosedDeals } from "@/lib/api";
import {
  classifyLog,
  formatRejectionReason,
  normalizeSignals,
  type ClassifiedLog,
  type TelemetryCategory,
  type TradeActionKind,
} from "@/lib/telemetry";
import type {
  ClosedDeal,
  EngineLog,
  ExecutionMetrics,
  LogLevel,
  MlStats,
  SignalData,
} from "@/types/trading";

interface TelemetryConsoleProps {
  logs: EngineLog[];
  signals: Record<string, SignalData>;
  ml: MlStats;
  executionMetrics?: ExecutionMetrics;
  currency?: string;
}

type TelemetryTab = "overview" | "trades" | "signals" | "rejections" | "all";

const LEVEL_BADGE: Record<LogLevel, string> = {
  INFO: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  WARNING: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  ERROR: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  DEBUG: "bg-zinc-800 text-zinc-400 border-zinc-700",
};

const CATEGORY_META: Record<
  TelemetryCategory,
  { label: string; badgeClass: string; rowTint: string }
> = {
  TRADE: {
    label: "Trade",
    badgeClass: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
    rowTint: "hover:bg-emerald-500/[0.05]",
  },
  SIGNAL: {
    label: "Signal IA",
    badgeClass: "bg-cyan-500/15 text-cyan-300 border-cyan-500/30",
    rowTint: "hover:bg-cyan-500/[0.05]",
  },
  REJECTION: {
    label: "Filtre / Rejet",
    badgeClass: "bg-purple-500/15 text-purple-300 border-purple-500/30",
    rowTint: "hover:bg-purple-500/[0.05]",
  },
  SYSTEM: {
    label: "Système",
    badgeClass: "bg-zinc-800/90 text-zinc-300 border-zinc-700/80",
    rowTint: "hover:bg-zinc-800/40",
  },
};

const TRADE_ACTION_META: Record<TradeActionKind, { label: string; badgeClass: string }> = {
  OPEN: {
    label: "OUVERT",
    badgeClass: "bg-emerald-500/20 text-emerald-300 border-emerald-500/40",
  },
  CLOSE: {
    label: "CLÔTURÉ",
    badgeClass: "bg-sky-500/20 text-sky-300 border-sky-500/40",
  },
  TRAILING: {
    label: "TRAILING SL",
    badgeClass: "bg-amber-500/20 text-amber-300 border-amber-500/40",
  },
  ERROR: {
    label: "ERREUR ORDRE",
    badgeClass: "bg-rose-500/20 text-rose-300 border-rose-500/40",
  },
  OTHER: {
    label: "EXÉCUTION",
    badgeClass: "bg-zinc-700/60 text-zinc-200 border-zinc-600/60",
  },
};

function ConfidenceBar({ value }: { value: number }) {
  const clamped = Math.max(0, Math.min(100, value));
  const barColor =
    clamped >= 65
      ? "bg-emerald-400"
      : clamped >= 55
        ? "bg-cyan-400"
        : clamped >= 40
          ? "bg-amber-400"
          : "bg-zinc-600";
  const textColor =
    clamped >= 65
      ? "text-emerald-300"
      : clamped >= 55
        ? "text-cyan-300"
        : clamped >= 40
          ? "text-amber-300"
          : "text-zinc-400";

  return (
    <div className="flex items-center gap-2">
      <div className="h-1.5 w-16 overflow-hidden rounded-full bg-zinc-800">
        <div
          className={`h-full rounded-full transition-all ${barColor}`}
          style={{ width: `${clamped}%` }}
        />
      </div>
      <span className={`font-mono text-xs font-semibold ${textColor}`}>
        {clamped.toFixed(0)}%
      </span>
    </div>
  );
}

function DirectionBadge({ direction }: { direction: "BUY" | "SELL" | "HOLD" }) {
  if (direction === "BUY") {
    return (
      <span className="inline-flex items-center gap-1 rounded-md border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-[11px] font-semibold text-emerald-300">
        <ArrowUpRight className="h-3 w-3" /> ACHAT
      </span>
    );
  }
  if (direction === "SELL") {
    return (
      <span className="inline-flex items-center gap-1 rounded-md border border-rose-500/40 bg-rose-500/15 px-2 py-0.5 text-[11px] font-semibold text-rose-300">
        <ArrowDownRight className="h-3 w-3" /> VENTE
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 rounded-md border border-zinc-700/80 bg-zinc-800/70 px-2 py-0.5 text-[11px] font-medium text-zinc-400">
      <Minus className="h-3 w-3" /> NEUTRE
    </span>
  );
}

function formatPnl(pnl: number, currency = "USD"): string {
  const ccy = currency.trim().toUpperCase() || "USD";
  const sign = pnl > 0 ? "+" : pnl < 0 ? "-" : "";
  const unit = ccy === "USD" ? "$" : ` ${ccy}`;
  return ccy === "USD"
    ? `${sign}$${Math.abs(pnl).toFixed(2)}`
    : `${sign}${Math.abs(pnl).toFixed(2)}${unit}`;
}

const DEALS_POLL_MS = 30_000;

const TelemetryConsole = memo(function TelemetryConsole({
  logs,
  signals,
  ml,
  executionMetrics,
  currency = "USD",
}: TelemetryConsoleProps) {
  const [activeTab, setActiveTab] = useState<TelemetryTab>("overview");
  const [levelFilter, setLevelFilter] = useState<LogLevel | "ALL">("ALL");
  const [searchQuery, setSearchQuery] = useState("");
  const [collapsed, setCollapsed] = useState(false);
  const [closedDeals, setClosedDeals] = useState<ClosedDeal[]>([]);

  useEffect(() => {
    let cancelled = false;
    const loadDeals = async () => {
      if (typeof document !== "undefined" && document.hidden) return;
      try {
        const deals = await fetchClosedDeals();
        if (!cancelled && Array.isArray(deals)) {
          // Les plus récents en tête
          setClosedDeals(deals.slice().reverse().slice(0, 30));
        }
      } catch {
        // Silencieux si API hors ligne
      }
    };

    loadDeals();
    const timer = setInterval(loadDeals, DEALS_POLL_MS);
    const onConnChange = () => loadDeals();
    window.addEventListener("marketshift:connection-changed", onConnChange);
    return () => {
      cancelled = true;
      clearInterval(timer);
      window.removeEventListener("marketshift:connection-changed", onConnChange);
    };
  }, []);

  const classifiedLogs = useMemo(() => {
    return (logs ?? [])
      .filter((l) => l.level !== "DEBUG")
      .slice(0, 120)
      .map((l, idx) => classifyLog(l, idx));
  }, [logs]);

  const tradeLogs = useMemo(
    () => classifiedLogs.filter((l) => l.category === "TRADE"),
    [classifiedLogs],
  );
  const signalLogs = useMemo(
    () => classifiedLogs.filter((l) => l.category === "SIGNAL"),
    [classifiedLogs],
  );
  const rejectionLogs = useMemo(
    () => classifiedLogs.filter((l) => l.category === "REJECTION" || l.level === "ERROR"),
    [classifiedLogs],
  );

  const normalizedSignals = useMemo(() => normalizeSignals(signals), [signals]);
  const activeSignalsCount = useMemo(
    () => normalizedSignals.filter((s) => s.direction !== "HOLD").length,
    [normalizedSignals],
  );
  const buySignalsCount = useMemo(
    () => normalizedSignals.filter((s) => s.direction === "BUY").length,
    [normalizedSignals],
  );
  const sellSignalsCount = useMemo(
    () => normalizedSignals.filter((s) => s.direction === "SELL").length,
    [normalizedSignals],
  );

  const nbErrors = useMemo(
    () => classifiedLogs.filter((l) => l.level === "ERROR").length,
    [classifiedLogs],
  );

  const pretradeTotal = executionMetrics?.pretrade_rejections?.total ?? 0;
  const rejectionReasons = useMemo(() => {
    const map = executionMetrics?.pretrade_rejections?.by_reason ?? {};
    return Object.entries(map)
      .filter(([, count]) => count > 0)
      .sort((a, b) => b[1] - a[1]);
  }, [executionMetrics]);

  const mlAccuracyPct = useMemo(() => {
    const raw = ml?.accuracy ?? 0;
    return raw <= 1 ? raw * 100 : raw;
  }, [ml?.accuracy]);

  const filteredAllLogs = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return classifiedLogs.filter((l) => {
      if (levelFilter !== "ALL" && l.level !== levelFilter) return false;
      if (!q) return true;
      return (
        l.summary.toLowerCase().includes(q) ||
        (l.symbol && l.symbol.toLowerCase().includes(q)) ||
        CATEGORY_META[l.category].label.toLowerCase().includes(q)
      );
    });
  }, [classifiedLogs, levelFilter, searchQuery]);

  const totalTradesDisplay = closedDeals.length > 0 ? closedDeals.length : tradeLogs.length;

  const tabs: Array<{
    id: TelemetryTab;
    label: string;
    count: number;
    accent: string;
    icon: typeof LayoutGrid;
  }> = [
    {
      id: "overview",
      label: "Synthèse",
      count: activeSignalsCount + totalTradesDisplay,
      accent: "text-cyan-300",
      icon: LayoutGrid,
    },
    {
      id: "trades",
      label: "Trades exécutés",
      count: totalTradesDisplay,
      accent: "text-emerald-300",
      icon: Zap,
    },
    {
      id: "signals",
      label: "Signaux IA",
      count: activeSignalsCount || signalLogs.length,
      accent: "text-sky-300",
      icon: Sparkles,
    },
    {
      id: "rejections",
      label: "Filtres & Rejets",
      count: pretradeTotal || rejectionLogs.length,
      accent: pretradeTotal > 0 || nbErrors > 0 ? "text-purple-300" : "text-zinc-400",
      icon: ShieldAlert,
    },
    {
      id: "all",
      label: "Journal complet",
      count: classifiedLogs.length,
      accent: "text-zinc-300",
      icon: List,
    },
  ];

  const renderTradeLogRow = (item: ClassifiedLog) => {
    const actionMeta = TRADE_ACTION_META[item.tradeAction];
    return (
      <tr
        key={item.id}
        className="border-b border-zinc-800/60 transition-colors hover:bg-emerald-500/[0.04]"
      >
        <td className="whitespace-nowrap px-3 py-2 font-mono text-xs text-zinc-500">
          {item.time}
        </td>
        <td className="whitespace-nowrap px-3 py-2">
          <span
            className={`inline-flex rounded border px-1.5 py-0.5 text-[10px] font-bold tracking-wide ${actionMeta.badgeClass}`}
          >
            {actionMeta.label}
          </span>
        </td>
        <td className="whitespace-nowrap px-3 py-2 font-mono text-xs font-semibold text-zinc-100">
          {item.symbol ? (
            <span className="rounded bg-zinc-800 px-1.5 py-0.5 text-cyan-200">{item.symbol}</span>
          ) : (
            <span className="text-zinc-600">—</span>
          )}
        </td>
        <td className="px-3 py-2 text-xs text-zinc-200">{item.summary}</td>
      </tr>
    );
  };

  const renderClosedDealRow = (deal: ClosedDeal, compact = false) => {
    const isWin = deal.pnl > 0;
    const isLoss = deal.pnl < 0;
    const pnlClass = isWin
      ? "text-emerald-300 bg-emerald-500/15 border-emerald-500/35"
      : isLoss
        ? "text-rose-300 bg-rose-500/15 border-rose-500/35"
        : "text-zinc-300 bg-zinc-800 border-zinc-700";

    return (
      <tr
        key={`deal-${deal.ticket}`}
        className={`border-b border-zinc-800/50 transition-colors ${
          isWin
            ? "bg-emerald-500/[0.03] hover:bg-emerald-500/[0.07]"
            : isLoss
              ? "bg-rose-500/[0.03] hover:bg-rose-500/[0.07]"
              : "hover:bg-zinc-800/30"
        }`}
      >
        <td className="whitespace-nowrap px-3 py-2 font-mono text-xs text-zinc-500">
          {deal.closeTime}
        </td>
        <td className="whitespace-nowrap px-3 py-2 font-mono text-xs font-bold text-zinc-100">
          <span className="rounded bg-zinc-800/90 px-1.5 py-0.5 text-cyan-200">
            {deal.symbol}
          </span>
        </td>
        <td className="whitespace-nowrap px-3 py-2">
          <div className="flex items-center gap-1.5">
            <DirectionBadge direction={deal.type === "BUY" ? "BUY" : "SELL"} />
            <span className="font-mono text-[11px] text-zinc-400">
              {Number(deal.lots ?? 0).toFixed(2)}
            </span>
          </div>
        </td>
        <td className="whitespace-nowrap px-3 py-2">
          <span
            className={`inline-flex items-center gap-1 rounded-md border px-2 py-0.5 font-mono text-xs font-bold ${pnlClass}`}
          >
            {formatPnl(Number(deal.pnl ?? 0), currency)}
          </span>
        </td>
        {!compact && (
          <>
            <td className="whitespace-nowrap px-3 py-2 font-mono text-xs text-zinc-400">
              {Number(deal.closePrice ?? 0).toFixed(
                Number(deal.closePrice ?? 0) > 100 ? 2 : 5,
              )}
            </td>
            <td className="max-w-[180px] truncate px-3 py-2 text-xs text-zinc-400" title={deal.signalReason || ""}>
              {deal.signalReason || `#${deal.ticket}`}
            </td>
          </>
        )}
      </tr>
    );
  };

  return (
    <section className="card flex h-full flex-col overflow-hidden">
      {/* Entête principal */}
      <div className="border-b border-zinc-800/80 px-4 py-3.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2.5">
            <h2 className="inline-flex items-center gap-2 text-xs font-semibold uppercase tracking-widest text-zinc-300">
              <Terminal className="h-4 w-4 text-cyan-400" />
              Télémétrie IA &amp; Activité Live
            </h2>
            <span className="hidden rounded-full border border-zinc-800 bg-zinc-900/90 px-2.5 py-0.5 text-[11px] text-zinc-400 sm:inline-flex">
              Vue simplifiée · Signaux et Trades séparés
            </span>
          </div>
          <button
            type="button"
            onClick={() => setCollapsed((v) => !v)}
            className="inline-flex items-center gap-1 rounded-md border border-zinc-800 bg-zinc-900/80 px-2 py-1 text-[11px] text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200"
            aria-label={collapsed ? "Déplier la télémétrie" : "Replier la télémétrie"}
          >
            {collapsed ? (
              <>
                Afficher <ChevronDown className="h-3.5 w-3.5" />
              </>
            ) : (
              <>
                Réduire <ChevronUp className="h-3.5 w-3.5" />
              </>
            )}
          </button>
        </div>

        {/* 4 Cartes de synthèse couleur lisibles au premier coup d'œil */}
        <div className="mt-3 grid grid-cols-1 gap-2.5 sm:grid-cols-2 xl:grid-cols-4">
          {/* Carte 1 : Modèle IA */}
          <div
            className={`rounded-lg border px-3 py-2.5 ${
              ml.trained
                ? "border-emerald-500/25 bg-emerald-500/[0.06]"
                : "border-amber-500/25 bg-amber-500/[0.06]"
            }`}
          >
            <div className="flex items-center justify-between text-[11px] text-zinc-400">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <BrainCircuit
                  className={`h-3.5 w-3.5 ${ml.trained ? "text-emerald-400" : "text-amber-400"}`}
                />
                Modèle IA
              </span>
              <span
                className={`rounded px-1.5 py-0.5 text-[10px] font-semibold ${
                  ml.trained
                    ? "bg-emerald-500/20 text-emerald-300"
                    : "bg-amber-500/20 text-amber-300"
                }`}
              >
                {ml.trained ? "ACTIF" : "EN ATTENTE"}
              </span>
            </div>
            <div className="mt-1.5 flex items-baseline justify-between">
              <span className="font-mono text-base font-bold text-zinc-100">
                {mlAccuracyPct.toFixed(1)}%
                <span className="ml-1 text-[11px] font-normal text-zinc-400">précision</span>
              </span>
              <span className="text-[11px] text-zinc-400">
                {(ml.sampleCount ?? 0).toLocaleString("fr-FR")} éch.
              </span>
            </div>
          </div>

          {/* Carte 2 : Signaux IA */}
          <div className="rounded-lg border border-cyan-500/25 bg-cyan-500/[0.06] px-3 py-2.5">
            <div className="flex items-center justify-between text-[11px] text-zinc-400">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <Cpu className="h-3.5 w-3.5 text-cyan-400" />
                Signaux IA
              </span>
              <span className="text-[11px] text-cyan-300">
                {normalizedSignals.length} marchés suivis
              </span>
            </div>
            <div className="mt-1.5 flex items-center justify-between">
              <span className="font-mono text-base font-bold text-zinc-100">
                {activeSignalsCount}
                <span className="ml-1 text-[11px] font-normal text-zinc-400">
                  actif{activeSignalsCount > 1 ? "s" : ""}
                </span>
              </span>
              <div className="flex items-center gap-1.5 text-[11px] font-semibold">
                <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-emerald-300">
                  ↑ {buySignalsCount}
                </span>
                <span className="rounded bg-rose-500/15 px-1.5 py-0.5 text-rose-300">
                  ↓ {sellSignalsCount}
                </span>
              </div>
            </div>
          </div>

          {/* Carte 3 : Exécution des trades */}
          <div className="rounded-lg border border-sky-500/25 bg-sky-500/[0.06] px-3 py-2.5">
            <div className="flex items-center justify-between text-[11px] text-zinc-400">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <Activity className="h-3.5 w-3.5 text-sky-400" />
                Exécution Trades
              </span>
              <span className="font-mono text-[11px] text-sky-300">
                {executionMetrics ? `${Math.round(executionMetrics.last_routing_latency_ms)} ms` : "—"}
              </span>
            </div>
            <div className="mt-1.5 flex items-baseline justify-between">
              <span className="font-mono text-base font-bold text-zinc-100">
                {executionMetrics ? executionMetrics.orders_executed : totalTradesDisplay}
                <span className="ml-1 text-[11px] font-normal text-zinc-400">
                  {executionMetrics
                    ? `/ ${executionMetrics.orders_attempted} ordres`
                    : "trades"}
                </span>
              </span>
              <span className="text-[11px] text-zinc-400">
                {executionMetrics
                  ? `Fill ${executionMetrics.fill_rate_pct.toFixed(0)}%`
                  : "Historique MT5"}
              </span>
            </div>
          </div>

          {/* Carte 4 : Filtres & Sécurité */}
          <div
            className={`rounded-lg border px-3 py-2.5 ${
              nbErrors > 0
                ? "border-rose-500/35 bg-rose-500/[0.08]"
                : pretradeTotal > 0
                  ? "border-purple-500/30 bg-purple-500/[0.07]"
                  : "border-zinc-800 bg-zinc-900/50"
            }`}
          >
            <div className="flex items-center justify-between text-[11px] text-zinc-400">
              <span className="inline-flex items-center gap-1.5 font-medium">
                {nbErrors > 0 ? (
                  <AlertTriangle className="h-3.5 w-3.5 text-rose-400" />
                ) : (
                  <ShieldCheck className="h-3.5 w-3.5 text-purple-400" />
                )}
                Filtres &amp; Sécurité
              </span>
              {nbErrors === 0 && pretradeTotal === 0 ? (
                <span className="inline-flex items-center gap-1 text-[10px] font-semibold text-emerald-400">
                  <CheckCircle2 className="h-3 w-3" /> RAS
                </span>
              ) : (
                <span className="text-[10px] font-semibold text-purple-300">Protection active</span>
              )}
            </div>
            <div className="mt-1.5 flex items-baseline justify-between">
              <span className="font-mono text-base font-bold text-zinc-100">
                {pretradeTotal}
                <span className="ml-1 text-[11px] font-normal text-zinc-400">
                  rejet{pretradeTotal > 1 ? "s" : ""} pré-trade
                </span>
              </span>
              {nbErrors > 0 && (
                <span className="rounded bg-rose-500/20 px-1.5 py-0.5 text-[11px] font-semibold text-rose-300">
                  {nbErrors} err.
                </span>
              )}
            </div>
          </div>
        </div>

        {/* Barre d'onglets clairs */}
        {!collapsed && (
          <div className="mt-3.5 flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              {tabs.map((t) => {
                const Icon = t.icon;
                const active = activeTab === t.id;
                return (
                  <button
                    key={t.id}
                    type="button"
                    onClick={() => setActiveTab(t.id)}
                    className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
                      active
                        ? "border-cyan-500/50 bg-cyan-500/15 text-zinc-100 shadow-sm"
                        : "border-zinc-800 bg-zinc-900/70 text-zinc-400 hover:border-zinc-700 hover:text-zinc-200"
                    }`}
                  >
                    <Icon className={`h-3.5 w-3.5 ${active ? t.accent : "text-zinc-500"}`} />
                    <span>{t.label}</span>
                    <span
                      className={`rounded-full px-1.5 py-0.2 font-mono text-[10px] ${
                        active ? "bg-zinc-950/70 text-zinc-200" : "bg-zinc-800 text-zinc-400"
                      }`}
                    >
                      {t.count}
                    </span>
                  </button>
                );
              })}
            </div>

            {/* Filtres rapides uniquement sur l'onglet Journal complet */}
            {activeTab === "all" && (
              <div className="flex flex-wrap items-center gap-2">
                <div className="relative">
                  <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-zinc-500" />
                  <input
                    type="text"
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="Filtrer (BTCUSD, Trailing…)"
                    className="w-44 rounded-md border border-zinc-800 bg-zinc-950/90 py-1 pl-8 pr-2.5 text-xs text-zinc-200 placeholder:text-zinc-600 focus:border-cyan-500/60 focus:outline-none"
                  />
                </div>
                <div className="flex items-center gap-1">
                  {(["ALL", "INFO", "WARNING", "ERROR"] as const).map((lvl) => (
                    <button
                      key={lvl}
                      type="button"
                      onClick={() => setLevelFilter(lvl)}
                      className={`rounded-md border px-2 py-1 text-[10px] font-semibold transition ${
                        levelFilter === lvl
                          ? "border-zinc-600 bg-zinc-700 text-zinc-100"
                          : "border-zinc-800 bg-zinc-900 text-zinc-500 hover:bg-zinc-800 hover:text-zinc-300"
                      }`}
                    >
                      {lvl}
                    </button>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {/* Corps selon l'onglet sélectionné */}
      {!collapsed && (
        <div className="flex-1 overflow-hidden">
          {/* 1. VUE SYNTHÈSE : 2 colonnes clairement séparées (Signaux IA | Trades exécutés & Historique) */}
          {activeTab === "overview" && (
            <div className="grid grid-cols-1 divide-y divide-zinc-800/80 lg:grid-cols-2 lg:divide-x lg:divide-y-0">
              {/* Colonne gauche : Tableau des Signaux IA */}
              <div className="flex flex-col">
                <div className="flex items-center justify-between border-b border-zinc-800/70 bg-cyan-500/[0.04] px-4 py-2">
                  <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-cyan-300">
                    <Sparkles className="h-3.5 w-3.5" />
                    Signaux IA en temps réel
                  </span>
                  <span className="text-[11px] text-zinc-500">
                    Triés par signal actif &amp; confiance
                  </span>
                </div>
                <div className="max-h-[360px] overflow-y-auto">
                  {normalizedSignals.length === 0 ? (
                    <p className="py-10 text-center text-xs text-zinc-500">
                      En attente du premier scan des marchés…
                    </p>
                  ) : (
                    <table className="w-full text-left">
                      <thead className="sticky top-0 bg-zinc-950/95 text-[10px] uppercase tracking-wider text-zinc-500">
                        <tr className="border-b border-zinc-800/80">
                          <th className="px-3 py-2 font-semibold">Marché</th>
                          <th className="px-3 py-2 font-semibold">Signal</th>
                          <th className="px-3 py-2 font-semibold">Confiance IA</th>
                          <th className="px-3 py-2 font-semibold">Stratégie</th>
                        </tr>
                      </thead>
                      <tbody>
                        {normalizedSignals.map((sig) => (
                          <tr
                            key={sig.symbol}
                            className={`border-b border-zinc-800/50 transition-colors ${
                              sig.direction === "BUY"
                                ? "bg-emerald-500/[0.04] hover:bg-emerald-500/[0.08]"
                                : sig.direction === "SELL"
                                  ? "bg-rose-500/[0.04] hover:bg-rose-500/[0.08]"
                                  : "hover:bg-zinc-800/30"
                            }`}
                          >
                            <td className="whitespace-nowrap px-3 py-2 font-mono text-xs font-bold text-zinc-100">
                              {sig.symbol}
                            </td>
                            <td className="whitespace-nowrap px-3 py-2">
                              <DirectionBadge direction={sig.direction} />
                            </td>
                            <td className="whitespace-nowrap px-3 py-2">
                              <ConfidenceBar value={sig.confidencePct} />
                            </td>
                            <td
                              className="max-w-[160px] truncate px-3 py-2 text-xs text-zinc-400"
                              title={sig.source}
                            >
                              {sig.source}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              </div>

              {/* Colonne droite : Tableau des Trades exécutés (Historique MT5 + Logs live) */}
              <div className="flex flex-col">
                <div className="flex items-center justify-between border-b border-zinc-800/70 bg-emerald-500/[0.04] px-4 py-2">
                  <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-emerald-300">
                    <Zap className="h-3.5 w-3.5" />
                    Derniers trades exécutés (MT5)
                  </span>
                  <span className="text-[11px] text-zinc-500">
                    {closedDeals.length} clôturé{closedDeals.length > 1 ? "s" : ""}
                    {tradeLogs.length > 0 ? ` · ${tradeLogs.length} live` : ""}
                  </span>
                </div>
                <div className="max-h-[360px] overflow-y-auto">
                  {closedDeals.length === 0 && tradeLogs.length === 0 ? (
                    <div className="flex flex-col items-center justify-center gap-1.5 py-10 text-center">
                      <Zap className="h-5 w-5 text-zinc-700" />
                      <p className="text-xs text-zinc-400">Aucun trade enregistré pour le moment.</p>
                      <p className="text-[11px] text-zinc-600">
                        Les ordres exécutés, clôtures avec PnL et Trailing Stops apparaîtront ici.
                      </p>
                    </div>
                  ) : (
                    <>
                      {closedDeals.length > 0 && (
                        <table className="w-full text-left">
                          <thead className="sticky top-0 bg-zinc-950/95 text-[10px] uppercase tracking-wider text-zinc-500">
                            <tr className="border-b border-zinc-800/80">
                              <th className="px-3 py-2 font-semibold">Date</th>
                              <th className="px-3 py-2 font-semibold">Marché</th>
                              <th className="px-3 py-2 font-semibold">Sens / Lot</th>
                              <th className="px-3 py-2 font-semibold">Résultat</th>
                            </tr>
                          </thead>
                          <tbody>
                            {closedDeals.slice(0, 15).map((deal) => renderClosedDealRow(deal, true))}
                          </tbody>
                        </table>
                      )}
                      {tradeLogs.length > 0 && (
                        <div className="border-t border-zinc-800/80">
                          <div className="bg-zinc-900/70 px-3 py-1.5 text-[10px] font-semibold uppercase tracking-wider text-zinc-400">
                            Activité live (Ouvertures &amp; Trailing SL)
                          </div>
                          <table className="w-full text-left">
                            <tbody>{tradeLogs.slice(0, 8).map(renderTradeLogRow)}</tbody>
                          </table>
                        </div>
                      )}
                    </>
                  )}
                </div>
              </div>
            </div>
          )}

          {/* 2. ONGLET TRADES EXÉCUTÉS */}
          {activeTab === "trades" && (
            <div className="max-h-[420px] divide-y divide-zinc-800/80 overflow-y-auto">
              {closedDeals.length === 0 && tradeLogs.length === 0 ? (
                <p className="py-10 text-center text-xs text-zinc-500">
                  Aucun trade exécuté dans l&apos;historique MT5 ni dans le flux live.
                </p>
              ) : (
                <>
                  {closedDeals.length > 0 && (
                    <div>
                      <div className="bg-emerald-500/[0.04] px-4 py-2 text-[11px] font-semibold text-emerald-300">
                        Historique des trades clôturés MT5 ({closedDeals.length} plus récents)
                      </div>
                      <table className="w-full text-left">
                        <thead className="sticky top-0 bg-zinc-950/95 text-[10px] uppercase tracking-wider text-zinc-500">
                          <tr className="border-b border-zinc-800/80">
                            <th className="px-3 py-2 font-semibold">Date</th>
                            <th className="px-3 py-2 font-semibold">Marché</th>
                            <th className="px-3 py-2 font-semibold">Sens / Lot</th>
                            <th className="px-3 py-2 font-semibold">PnL Net</th>
                            <th className="px-3 py-2 font-semibold">Prix</th>
                            <th className="px-3 py-2 font-semibold">Référence</th>
                          </tr>
                        </thead>
                        <tbody>{closedDeals.map((deal) => renderClosedDealRow(deal, false))}</tbody>
                      </table>
                    </div>
                  )}

                  {tradeLogs.length > 0 && (
                    <div>
                      <div className="bg-zinc-900/80 px-4 py-2 text-[11px] font-semibold text-zinc-300">
                        Événements d&apos;exécution &amp; Trailing Stop en direct ({tradeLogs.length})
                      </div>
                      <table className="w-full text-left">
                        <thead className="bg-zinc-950/95 text-[10px] uppercase tracking-wider text-zinc-500">
                          <tr className="border-b border-zinc-800/80">
                            <th className="px-3 py-2 font-semibold">Heure</th>
                            <th className="px-3 py-2 font-semibold">Action</th>
                            <th className="px-3 py-2 font-semibold">Marché</th>
                            <th className="px-3 py-2 font-semibold">Détail</th>
                          </tr>
                        </thead>
                        <tbody>{tradeLogs.map(renderTradeLogRow)}</tbody>
                      </table>
                    </div>
                  )}
                </>
              )}
            </div>
          )}

          {/* 3. ONGLET SIGNAUX IA */}
          {activeTab === "signals" && (
            <div className="max-h-[420px] divide-y divide-zinc-800/80 overflow-y-auto">
              <div>
                <div className="bg-cyan-500/[0.04] px-4 py-2 text-[11px] font-semibold text-cyan-300">
                  État actuel par marché ({normalizedSignals.length})
                </div>
                <table className="w-full text-left">
                  <thead className="bg-zinc-950/95 text-[10px] uppercase tracking-wider text-zinc-500">
                    <tr className="border-b border-zinc-800/80">
                      <th className="px-3 py-2 font-semibold">Marché</th>
                      <th className="px-3 py-2 font-semibold">Direction</th>
                      <th className="px-3 py-2 font-semibold">Confiance IA</th>
                      <th className="px-3 py-2 font-semibold">Stratégie</th>
                      <th className="px-3 py-2 font-semibold">SL / TP (pips)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {normalizedSignals.map((sig) => (
                      <tr
                        key={sig.symbol}
                        className="border-b border-zinc-800/50 hover:bg-cyan-500/[0.04]"
                      >
                        <td className="px-3 py-2 font-mono text-xs font-bold text-zinc-100">
                          {sig.symbol}
                        </td>
                        <td className="px-3 py-2">
                          <DirectionBadge direction={sig.direction} />
                        </td>
                        <td className="px-3 py-2">
                          <ConfidenceBar value={sig.confidencePct} />
                        </td>
                        <td className="px-3 py-2 text-xs text-zinc-300">{sig.source}</td>
                        <td className="px-3 py-2 font-mono text-xs text-zinc-400">
                          {sig.slPips || sig.tpPips
                            ? `${sig.slPips ?? "—"} / ${sig.tpPips ?? "—"}`
                            : "Auto ATR"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              {signalLogs.length > 0 && (
                <div>
                  <div className="bg-zinc-900/80 px-4 py-2 text-[11px] font-semibold text-zinc-300">
                    Journal des analyses &amp; prédictions IA ({signalLogs.length})
                  </div>
                  <table className="w-full text-left">
                    <tbody>
                      {signalLogs.map((item) => (
                        <tr
                          key={item.id}
                          className="border-b border-zinc-800/50 hover:bg-cyan-500/[0.04]"
                        >
                          <td className="w-24 whitespace-nowrap px-3 py-2 font-mono text-xs text-zinc-500">
                            {item.time}
                          </td>
                          <td className="w-24 whitespace-nowrap px-3 py-2 font-mono text-xs font-semibold text-cyan-300">
                            {item.symbol ?? "IA"}
                          </td>
                          <td className="px-3 py-2 text-xs text-zinc-300">{item.summary}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}

          {/* 4. ONGLET FILTRES & REJETS PRÉ-TRADE */}
          {activeTab === "rejections" && (
            <div className="max-h-[420px] space-y-3 overflow-y-auto p-4">
              {rejectionReasons.length > 0 && (
                <div>
                  <h3 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-purple-300">
                    Répartition des blocages pré-trade ({pretradeTotal} au total)
                  </h3>
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
                    {rejectionReasons.map(([reason, count]) => (
                      <div
                        key={reason}
                        className="flex items-center justify-between rounded-lg border border-purple-500/25 bg-purple-500/[0.07] px-3 py-2"
                      >
                        <span className="text-xs text-zinc-200">
                          {formatRejectionReason(reason)}
                        </span>
                        <span className="rounded-md bg-purple-500/20 px-2 py-0.5 font-mono text-xs font-bold text-purple-200">
                          {count}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              <div>
                <h3 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-zinc-400">
                  Alertes de sécurité, rejets et erreurs ({rejectionLogs.length})
                </h3>
                {rejectionLogs.length === 0 ? (
                  <p className="rounded-lg border border-zinc-800/80 bg-zinc-900/40 py-6 text-center text-xs text-zinc-500">
                    Aucun rejet ni erreur enregistré récemment.
                  </p>
                ) : (
                  <div className="overflow-hidden rounded-lg border border-zinc-800/80">
                    <table className="w-full text-left">
                      <thead className="bg-zinc-950/95 text-[10px] uppercase tracking-wider text-zinc-500">
                        <tr className="border-b border-zinc-800/80">
                          <th className="px-3 py-2 font-semibold">Heure</th>
                          <th className="px-3 py-2 font-semibold">Gravité</th>
                          <th className="px-3 py-2 font-semibold">Marché</th>
                          <th className="px-3 py-2 font-semibold">Motif</th>
                        </tr>
                      </thead>
                      <tbody>
                        {rejectionLogs.map((item) => (
                          <tr
                            key={item.id}
                            className="border-b border-zinc-800/50 hover:bg-purple-500/[0.05]"
                          >
                            <td className="whitespace-nowrap px-3 py-2 font-mono text-xs text-zinc-500">
                              {item.time}
                            </td>
                            <td className="whitespace-nowrap px-3 py-2">
                              <span
                                className={`inline-flex rounded border px-1.5 py-0.5 text-[10px] font-semibold ${LEVEL_BADGE[item.level]}`}
                              >
                                {item.level}
                              </span>
                            </td>
                            <td className="whitespace-nowrap px-3 py-2 font-mono text-xs font-semibold text-purple-200">
                              {item.symbol ?? "—"}
                            </td>
                            <td className="px-3 py-2 text-xs text-zinc-200">{item.summary}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            </div>
          )}

          {/* 5. ONGLET JOURNAL COMPLET STRUCTURÉ */}
          {activeTab === "all" && (
            <div className="max-h-[420px] overflow-y-auto">
              {filteredAllLogs.length === 0 ? (
                <p className="py-10 text-center text-xs text-zinc-500">
                  Aucun événement ne correspond aux filtres sélectionnés.
                </p>
              ) : (
                <table className="w-full text-left">
                  <thead className="sticky top-0 bg-zinc-950/95 text-[10px] uppercase tracking-wider text-zinc-500">
                    <tr className="border-b border-zinc-800/80">
                      <th className="px-3 py-2 font-semibold">Heure</th>
                      <th className="px-3 py-2 font-semibold">Catégorie</th>
                      <th className="px-3 py-2 font-semibold">Niveau</th>
                      <th className="px-3 py-2 font-semibold">Marché</th>
                      <th className="px-3 py-2 font-semibold">Message</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredAllLogs.map((item) => {
                      const cat = CATEGORY_META[item.category];
                      return (
                        <tr
                          key={item.id}
                          className={`border-b border-zinc-800/50 transition-colors ${cat.rowTint}`}
                        >
                          <td className="whitespace-nowrap px-3 py-2 font-mono text-xs text-zinc-500">
                            {item.time}
                          </td>
                          <td className="whitespace-nowrap px-3 py-2">
                            <span
                              className={`inline-flex rounded border px-1.5 py-0.5 text-[10px] font-semibold ${cat.badgeClass}`}
                            >
                              {cat.label}
                            </span>
                          </td>
                          <td className="whitespace-nowrap px-3 py-2">
                            <span
                              className={`inline-flex rounded border px-1.5 py-0.5 text-[10px] font-semibold ${LEVEL_BADGE[item.level]}`}
                            >
                              {item.level}
                            </span>
                          </td>
                          <td className="whitespace-nowrap px-3 py-2 font-mono text-xs font-semibold text-zinc-200">
                            {item.symbol ?? <span className="text-zinc-600">—</span>}
                          </td>
                          <td className="px-3 py-2 text-xs text-zinc-300">{item.summary}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
});

export default TelemetryConsole;