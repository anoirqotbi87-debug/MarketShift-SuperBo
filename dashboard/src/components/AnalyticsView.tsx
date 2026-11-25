"use client";

import { useState } from "react";
import { Activity } from "lucide-react";
import MarketOverview from "./MarketOverview";
import MarketDepthChart from "./MarketDepthChart";
import NewsFeed from "./NewsFeed";
import InfraMonitor from "./InfraMonitor";
import PositionDistribution from "./PositionDistribution";
import EquityChart from "./EquityChart";
import type { EquityPoint, WsSnapshot } from "@/types/trading";

interface AnalyticsViewProps {
  snapshot: WsSnapshot;
  equity1D: EquityPoint[];
  equity1M: EquityPoint[];
  benchmark: EquityPoint[];
  loadingChart: boolean;
  connected: boolean;
}

/** Vue Analytics — réunit courbe d'équité, market overview, carnet d'ordres, news, infra et répartition. */
export default function AnalyticsView({
  snapshot,
  equity1D,
  equity1M,
  benchmark,
  loadingChart,
  connected,
}: AnalyticsViewProps) {
  const [depthSymbol, setDepthSymbol] = useState("EURUSD");
  const depthSymbols = snapshot.activeSymbols?.length ? snapshot.activeSymbols : snapshot.availableSymbols?.length ? snapshot.availableSymbols : ["EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "US30", "US100", "BTCUSD", "ETHUSD"];
  const [tab, setTab] = useState<"market" | "depth" | "news" | "infra">("market");

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="inline-flex items-center gap-1.5 text-xs font-semibold uppercase tracking-widest text-zinc-400">
          <Activity className="h-4 w-4 text-cyan-400" />
          Sous-vues analytiques
        </span>
        {(tab === "market" || tab === "depth") && (
          <select
            aria-label="Symbole du carnet d'ordres"
            value={depthSymbol}
            onChange={(e) => setDepthSymbol(e.target.value)}
            className="rounded-lg border border-zinc-800 bg-zinc-900 px-2.5 py-1 font-mono text-xs text-zinc-200 focus:border-cyan-700 focus:outline-none"
          >
            {depthSymbols.map((sym) => (
              <option key={sym} value={sym}>{sym}</option>
            ))}
          </select>
        )}
        <div className="ml-auto flex gap-1 rounded-lg border border-zinc-800 bg-zinc-900/60 p-1">
          {(["market", "depth", "news", "infra"] as const).map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              className={`rounded-md px-2.5 py-1 text-[10px] font-bold uppercase tracking-wider transition ${
                tab === t ? "bg-cyan-500/20 text-cyan-300" : "text-zinc-500 hover:bg-zinc-800"
              }`}
            >
              {t === "market" ? "Marché" : t === "depth" ? "Carnet" : t === "news" ? "News" : "Infra"}
            </button>
          ))}
        </div>
      </div>

      {tab === "market" && (
        <>
          <EquityChart
            data1D={equity1D}
            data1M={equity1M}
            benchmark={benchmark}
            loading={loadingChart}
            connected={connected}
            currency={snapshot.account?.currency || "USD"}
          />
          <MarketOverview />
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <PositionDistribution snapshot={snapshot} />
            <div className="flex flex-col gap-3">
              <MarketDepthChart symbol={depthSymbol} symbols={depthSymbols} onSymbolChange={setDepthSymbol} />
            </div>
          </div>
        </>
      )}

      {tab === "depth" && (
        <MarketDepthChart symbol={depthSymbol} symbols={depthSymbols} onSymbolChange={setDepthSymbol} />
      )}

      {tab === "news" && <NewsFeed />}

      {tab === "infra" && <InfraMonitor />}
    </div>
  );
}