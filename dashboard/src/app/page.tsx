"use client";

import dynamic from "next/dynamic";
import { startTransition, useCallback, useEffect, useState } from "react";
import { ShieldAlert, X } from "lucide-react";
import Header from "@/components/Header";
import KpiGrid from "@/components/KpiGrid";
import ActivePositions from "@/components/ActivePositions";
import TelemetryConsole from "@/components/TelemetryConsole";
import Sidebar, { type DashboardView } from "@/components/Sidebar";
import {
  fetchBenchmarkCurve,
  fetchEquityCurve,
  fetchKpiMetrics,
  fetchSettings,
  subscribeAuthError,
} from "@/lib/api";
import { useMarketShiftWS } from "@/hooks/useMarketShiftWS";
import type { EquityPoint, KpiMetrics, WsSnapshot } from "@/types/trading";

const ViewLoader = () => (
  <div className="card flex min-h-[260px] items-center justify-center font-mono text-xs text-zinc-500">
    Chargement du module…
  </div>
);

const GridSearch = dynamic(() => import("@/components/GridSearch"), { loading: ViewLoader });
const BacktestStudio = dynamic(() => import("@/components/BacktestStudio"), { loading: ViewLoader });
const ConfigPanel = dynamic(() => import("@/components/ConfigPanel"), { loading: ViewLoader });
const AnalyticsView = dynamic(() => import("@/components/AnalyticsView"), { loading: ViewLoader });
const MlEngineView = dynamic(() => import("@/components/MlEngineView"), { loading: ViewLoader });
const Mt5BridgeView = dynamic(() => import("@/components/Mt5BridgeView"), { loading: ViewLoader });
const BrokerAccounts = dynamic(() => import("@/components/BrokerAccounts"), { loading: ViewLoader });
const LogsView = dynamic(() => import("@/components/LogsView"), { loading: ViewLoader });
const RiskMetricsPanel = dynamic(() => import("@/components/RiskMetricsPanel"), { loading: ViewLoader });
const KellySizer = dynamic(() => import("@/components/KellySizer"), { loading: ViewLoader });
const PriceAlerts = dynamic(() => import("@/components/PriceAlerts"), { loading: ViewLoader });
const UserGuide = dynamic(() => import("@/components/UserGuide"), { loading: ViewLoader });
const SymbolManager = dynamic(() => import("@/components/SymbolManager"), { loading: ViewLoader });

const POLL_MS = 10000;

const EMPTY_LOGS: WsSnapshot["logs"] = [];
const EMPTY_SIGNALS: WsSnapshot["signals"] = {};
const EMPTY_POSITIONS: WsSnapshot["positions"] = [];
const DEFAULT_ML: NonNullable<WsSnapshot["ml"]> = {
  trained: false,
  accuracy: 0,
  sampleCount: 0,
  lastTrained: "",
  featureImportances: [],
};
const DEFAULT_ACCOUNT: NonNullable<WsSnapshot["account"]> = {
  login: 0,
  balance: 0,
  equity: 0,
  freeMargin: 0,
  marginLevel: 0,
  currency: "USD",
  server: "",
  broker: "",
  isConnected: false,
  dailyPnL: 0,
  dailyPnLPct: 0,
};

const VIEW_TITLES: Record<DashboardView, string> = {
  live: "LIVE MONITORING",
  symbols: "UNIVERS SYMBOLES & ACTIFS",
  analytics: "ANALYTICS",
  grid: "GRID SEARCH",
  backtest: "BACKTEST STUDIO",
  ml: "ML ENGINE",
  mt5: "MT5 & COMPTES BROKER",
  config: "CONFIG & RISQUE",
  logs: "TERMINAL LOGS",
  guide: "MODE OPÉRATOIRE & GUIDE UTILISATEUR",
};

export default function DashboardPage() {
  const { snapshot, connected, latencyMs, reconnect } = useMarketShiftWS();
  const [view, setView] = useState<DashboardView>("live");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  const [equity1D, setEquity1D] = useState<EquityPoint[]>([]);
  const [equity1M, setEquity1M] = useState<EquityPoint[]>([]);
  const [benchmark, setBenchmark] = useState<EquityPoint[]>([]);
  const [kpi, setKpi] = useState<KpiMetrics | null>(null);
  const [maxConcurrentTrades, setMaxConcurrentTrades] = useState<number | undefined>(undefined);
  const [loadingChart, setLoadingChart] = useState(true);
  const [authErrorStatus, setAuthErrorStatus] = useState<number | null>(null);
  const [authBannerDismissed, setAuthBannerDismissed] = useState(false);

  const handleSelectView = useCallback((nextView: DashboardView) => {
    startTransition(() => setView(nextView));
  }, []);
  const handleToggleCollapsed = useCallback(() => setSidebarCollapsed((v) => !v), []);
  const handleCloseMobile = useCallback(() => setMobileMenuOpen(false), []);
  const handleOpenMenu = useCallback(() => setMobileMenuOpen(true), []);
  const handleOpenGuide = useCallback(() => startTransition(() => setView("guide")), []);
  const handleOpenSymbols = useCallback(() => startTransition(() => setView("symbols")), []);

  useEffect(() => {
    return subscribeAuthError((status) => {
      setAuthErrorStatus(status);
      if (status !== null) setAuthBannerDismissed(false);
    });
  }, []);

  // Rafraîchissement périodique des données REST (équité, benchmark, KPI, settings),
  // automatiquement mis en pause lorsque l'onglet navigateur est masqué.
  useEffect(() => {
    let cancelled = false;

    const load = async () => {
      if (typeof document !== "undefined" && document.hidden) return;
      try {
        const [e1d, e1m, benchRaw, k, settings] = await Promise.all([
          fetchEquityCurve("1D"),
          fetchEquityCurve("1M"),
          fetchBenchmarkCurve("1D"),
          fetchKpiMetrics(),
          fetchSettings(),
        ]);
        if (cancelled) return;
        setEquity1D(e1d);
        setEquity1M(e1m);
        setBenchmark(
          benchRaw.map((b) => ({
            time: b.time,
            equity: b.benchmarkEquity,
            dailyPnL: 0,
            balance: b.benchmarkEquity,
          })),
        );
        setKpi(k);
        if (settings?.max_concurrent_trades) {
          setMaxConcurrentTrades(settings.max_concurrent_trades);
        }
      } catch {
        // silencieux : le WS garde l'UI vivante même si REST échoue.
      } finally {
        if (!cancelled) setLoadingChart(false);
      }
    };

    const handleVisibility = () => {
      if (!document.hidden) load();
    };

    load();
    const id = setInterval(load, POLL_MS);
    const handleConnChange = () => {
      load();
    };
    document.addEventListener("visibilitychange", handleVisibility);
    window.addEventListener("marketshift:connection-changed", handleConnChange);
    return () => {
      cancelled = true;
      clearInterval(id);
      document.removeEventListener("visibilitychange", handleVisibility);
      window.removeEventListener("marketshift:connection-changed", handleConnChange);
    };
  }, []);

  return (
    <div className="flex h-screen w-full overflow-hidden bg-zinc-950 text-zinc-100">
      {/* Sidebar pliable (desktop) / drawer (mobile) */}
      <Sidebar
        view={view}
        onSelect={handleSelectView}
        collapsed={sidebarCollapsed}
        onToggleCollapsed={handleToggleCollapsed}
        mobileOpen={mobileMenuOpen}
        onCloseMobile={handleCloseMobile}
      />

      {/* Zone principale */}
      <div className="flex min-w-0 flex-1 flex-col">
        <Header
          snapshot={snapshot}
          connected={connected}
          latencyMs={latencyMs}
          symbolsCount={snapshot.signals ? Object.keys(snapshot.signals).length : null}
          onReconnect={reconnect}
          onOpenMenu={handleOpenMenu}
          onOpenGuide={handleOpenGuide}
          onOpenSymbols={handleOpenSymbols}
          title={VIEW_TITLES[view]}
        />

        <main className="flex-1 overflow-y-auto p-4 lg:p-6">
          <div className="mx-auto flex min-h-full w-full max-w-[1600px] flex-col gap-4">
            {authErrorStatus !== null && !authBannerDismissed && (
              <div className="flex items-center justify-between gap-3 rounded-lg border border-amber-500/40 bg-amber-500/10 px-4 py-2.5 text-xs text-amber-200">
                <div className="flex items-center gap-2">
                  <ShieldAlert className="h-4 w-4 shrink-0 text-amber-400" />
                  <span>
                    Accès API refusé (HTTP {authErrorStatus}) — renseigne ta clé{" "}
                    <code className="rounded bg-zinc-900 px-1.5 py-0.5 font-mono text-[11px]">X-API-Key</code> dans le
                    sélecteur de connexion en haut à droite pour afficher les KPI et réglages.
                  </span>
                </div>
                <button
                  type="button"
                  onClick={() => setAuthBannerDismissed(true)}
                  aria-label="Fermer l'alerte"
                  className="rounded p-1 text-amber-300/80 hover:bg-amber-500/20 hover:text-amber-100"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            )}

            {view === "live" && (
              <>
                <KpiGrid snapshot={snapshot} equityCurve={equity1D} kpi={kpi} />

                <TelemetryConsole
                  logs={snapshot.logs ?? EMPTY_LOGS}
                  signals={snapshot.signals ?? EMPTY_SIGNALS}
                  ml={snapshot.ml ?? DEFAULT_ML}
                  executionMetrics={snapshot.executionMetrics}
                />

                <ActivePositions
                  positions={snapshot.positions ?? EMPTY_POSITIONS}
                  maxPositions={maxConcurrentTrades}
                  currency={snapshot.account?.currency || "USD"}
                />
              </>
            )}

            {view === "symbols" && <SymbolManager snapshot={snapshot} />}

            {view === "grid" && <GridSearch />}

            {view === "backtest" && <BacktestStudio />}

            {view === "config" && (
              <>
                <RiskMetricsPanel snapshot={snapshot} equityCurve={equity1D} maxConcurrentTrades={maxConcurrentTrades} connected={connected} />
                <ConfigPanel />
                <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                  <KellySizer snapshot={snapshot} />
                  <PriceAlerts />
                </div>
              </>
            )}

            {view === "analytics" && (
              <AnalyticsView
                snapshot={snapshot}
                equity1D={equity1D}
                equity1M={equity1M}
                benchmark={benchmark}
                loadingChart={loadingChart}
                connected={connected}
              />
            )}

            {view === "ml" && <MlEngineView wsMl={snapshot.ml} />}

            {view === "mt5" && (
              <div className="space-y-4">
                <Mt5BridgeView snapshot={snapshot} connected={connected} pingMs={latencyMs} onReconnect={reconnect} />
                <BrokerAccounts
                  embedded
                  engineRunning={connected}
                  accountInfo={snapshot.account ?? DEFAULT_ACCOUNT}
                />
              </div>
            )}

            {view === "logs" && <LogsView logs={snapshot.logs ?? EMPTY_LOGS} />}
            {view === "guide" && <UserGuide onNavigate={handleSelectView} />}
          </div>
        </main>
      </div>
    </div>
  );
}
