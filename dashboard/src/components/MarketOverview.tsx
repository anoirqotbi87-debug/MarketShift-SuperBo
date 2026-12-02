"use client";

import { useEffect, useState } from "react";
import { ArrowDownRight, ArrowUpRight, LineChart as LineChartIcon } from "lucide-react";
import { Line, LineChart, ResponsiveContainer, Tooltip, YAxis } from "recharts";
import { fetchMarketOverview } from "@/lib/api";
import type { MarketOverviewEntry } from "@/types/trading";

/** Vue d'ensemble marché : prix 24h + sparklines réels depuis /market-overview (aucune donnée simulée). */
export default function MarketOverview() {
  const [entries, setEntries] = useState<MarketOverviewEntry[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;

    const load = async () => {
      const list = await fetchMarketOverview();
      if (!cancelled) {
        setEntries(list);
        setLoading(false);
      }
    };

    load();
    const id = setInterval(load, 15000);
    window.addEventListener("marketshift:connection-changed", load);
    return () => {
      cancelled = true;
      clearInterval(id);
      window.removeEventListener("marketshift:connection-changed", load);
    };
  }, []);

  if (loading && entries.length === 0) {
    return (
      <div className="card p-4 text-xs text-zinc-500">Chargement du marché…</div>
    );
  }

  return (
    <div className="card p-4">
      <div className="mb-3 flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <LineChartIcon className="h-4 w-4 text-cyan-400" />
          <h3 className="text-xs font-semibold uppercase tracking-widest text-zinc-300">
            Market Overview · 24h
          </h3>
        </div>
        <span className="font-mono text-[10px] text-zinc-500">
          {entries.length > 0 ? `${entries.length} actifs live` : "Indisponible"}
        </span>
      </div>

      {entries.length === 0 ? (
        <div className="rounded-xl border border-zinc-800/70 bg-zinc-900/40 p-4 text-xs text-zinc-400">
          Données de marché 24h non disponibles — connectez le backend MT5 pour afficher les cotations réelles.
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {entries.map((e) => {
            const rawPrice =
              typeof e.price === "number"
                ? e.price
                : typeof e.currentPrice === "number"
                  ? e.currentPrice
                  : 0;
            const rawChangePct =
              typeof e.changePct === "number"
                ? e.changePct
                : typeof e.change24hPct === "number"
                  ? e.change24hPct
                  : 0;
            const up = rawChangePct >= 0;
            const decimals = typeof e.digits === "number" ? Math.min(5, Math.max(2, e.digits)) : rawPrice < 10 ? 5 : 2;
            const points = (e.history24h ?? []).map((pt, i) => ({ i, v: pt.price }));

            return (
              <div
                key={e.symbol}
                className="rounded-xl border border-zinc-800/70 bg-zinc-900/50 p-3"
              >
                <div className="mb-1 flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5">
                    <span className="font-mono text-xs font-bold text-zinc-200">{e.symbol}</span>
                    {e.resolvedSymbol && e.resolvedSymbol !== e.symbol && (
                      <span className="font-mono text-[10px] text-zinc-500">{e.resolvedSymbol}</span>
                    )}
                  </div>
                  {e.signal && e.signal !== "WAIT" && (
                    <span
                      className={`rounded px-1.5 py-0.5 font-mono text-[9px] font-bold ${
                        e.signal === "BUY"
                          ? "bg-emerald-500/15 text-emerald-400"
                          : e.signal === "SELL"
                            ? "bg-rose-500/15 text-rose-400"
                            : "bg-zinc-700/40 text-zinc-400"
                      }`}
                    >
                      {e.signal}
                    </span>
                  )}
                </div>
                <div className="flex items-end justify-between gap-2">
                  <div>
                    <p className="font-mono text-lg font-bold text-zinc-100">
                      {rawPrice.toFixed(decimals)}
                    </p>
                    <p
                      className={`inline-flex items-center gap-1 font-mono text-[11px] ${
                        up ? "text-emerald-400" : "text-rose-400"
                      }`}
                    >
                      {up ? <ArrowUpRight className="h-3 w-3" /> : <ArrowDownRight className="h-3 w-3" />}
                      {up ? "+" : ""}
                      {rawChangePct.toFixed(2)}%
                    </p>
                  </div>
                  <div className="h-10 w-24">
                    {points.length > 1 ? (
                      <ResponsiveContainer width="100%" height="100%">
                        <LineChart data={points}>
                          <YAxis hide domain={["dataMin", "dataMax"]} />
                          <Tooltip
                            contentStyle={{ backgroundColor: "#101012", borderColor: "#27272a", fontSize: "10px" }}
                            formatter={(v) => [Number(v ?? 0).toFixed(decimals), "Prix"]}
                          />
                          <Line
                            type="monotone"
                            dataKey="v"
                            stroke={up ? "#34d399" : "#fb7185"}
                            strokeWidth={1.5}
                            dot={false}
                            isAnimationActive={false}
                          />
                        </LineChart>
                      </ResponsiveContainer>
                    ) : (
                      <div className="grid h-full place-items-center font-mono text-[9px] text-zinc-600">
                        —
                      </div>
                    )}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
