"use client";

import { useEffect, useState } from "react";
import { BookOpen } from "lucide-react";
import { fetchMarketDepth } from "@/lib/api";
import type { MarketDepthData } from "@/types/trading";

const SYMBOLS = [
  "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
  "EURGBP", "EURJPY", "GBPJPY", "GOLD", "XAUUSD", "SILVER", "USOIL",
  "US30", "US100", "US500", "GER40", "BTCUSD", "ETHUSD", "SOLUSD"
];

interface MarketDepthChartProps {
  symbol?: string;
  symbols?: string[];
  onSymbolChange?: (symbol: string) => void;
  height?: number;
}

/** Carnet d'ordres (DOM) / Bid-Ask réel — backend /market-depth. */
export default function MarketDepthChart({
  symbol = "EURUSD",
  symbols,
  onSymbolChange,
  height = 320,
}: MarketDepthChartProps) {
  const [sym, setSym] = useState(symbol);
  const [data, setData] = useState<MarketDepthData | null>(null);
  const [loading, setLoading] = useState(true);
  const symbolOptions = symbols?.length ? symbols : SYMBOLS;

  useEffect(() => {
    setSym(symbol);
  }, [symbol]);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);

    const load = async () => {
      const res = await fetchMarketDepth(sym);
      if (!cancelled) {
        if (res) {
          setData(res);
        } else {
          setData(null);
        }
        setLoading(false);
      }
    };

    load();
    const id = setInterval(load, 5000);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, [sym]);

  if (loading && !data) {
    return (
      <div className="grid h-[320px] place-items-center text-xs text-zinc-500">
        Chargement du carnet d&apos;ordres…
      </div>
    );
  }

  const bids = data?.bids ?? [];
  const asks = data?.asks ?? [];
  const maxVol = data
    ? Math.max(1, ...bids.map((b) => b.totalVolume), ...asks.map((a) => a.totalVolume))
    : 1;

  const bestBid = bids.length > 0 ? bids[0].price : data?.bid;
  const bestAsk = asks.length > 0 ? asks[0].price : data?.ask;
  const spread =
    typeof data?.spread === "number"
      ? data.spread
      : typeof bestBid === "number" && typeof bestAsk === "number"
        ? Math.max(0, bestAsk - bestBid)
        : undefined;
  const decimals = (data?.midPrice ?? 0) >= 100 ? 2 : (data?.midPrice ?? 0) >= 10 ? 3 : 5;

  return (
    <div className="card p-4">
      <div className="mb-3 flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <BookOpen className="h-4 w-4 text-cyan-400" />
          <h3 className="text-xs font-semibold uppercase tracking-widest text-zinc-300">
            Market Depth (Carnet d&apos;Ordres)
          </h3>
          {data?.resolvedSymbol && data.resolvedSymbol !== sym && (
            <span className="rounded bg-zinc-800/80 px-1.5 py-0.5 font-mono text-[10px] text-zinc-400">
              {data.resolvedSymbol}
            </span>
          )}
        </div>
        <select
          aria-label="Symbole du carnet"
          value={sym}
          onChange={(e) => {
            setSym(e.target.value);
            onSymbolChange?.(e.target.value);
          }}
          className="rounded-md border border-zinc-800 bg-zinc-900 px-2 py-1 font-mono text-xs text-zinc-200 focus:border-cyan-700 focus:outline-none"
        >
          {symbolOptions.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
      </div>

      {!data ? (
        <p className="text-xs text-zinc-500">Aucune donnée de marché disponible.</p>
      ) : (
        <div className="space-y-2" style={{ minHeight: bids.length || asks.length ? height : undefined }}>
          {[...asks]
            .reverse()
            .map((ask) => (
              <DepthRow key={`a-${ask.price}`} level={ask} side="ask" maxVol={maxVol} decimals={decimals} />
            ))}

          <div className="mt-1 flex flex-wrap items-center justify-between gap-2 rounded-md border border-zinc-800 bg-zinc-900/80 px-3 py-2">
            <span className="font-mono text-[10px] uppercase text-zinc-500">Mid</span>
            <span className="font-mono text-sm font-bold text-cyan-300">
              {(data.midPrice ?? 0).toFixed(decimals)}
            </span>
            <span className="font-mono text-[11px] text-zinc-300">
              <span className="text-emerald-400">
                {typeof bestBid === "number" ? bestBid.toFixed(decimals) : "—"}
              </span>
              {" / "}
              <span className="text-rose-400">
                {typeof bestAsk === "number" ? bestAsk.toFixed(decimals) : "—"}
              </span>
            </span>
          </div>

          {bids.length === 0 && asks.length === 0 && (
            <div className="grid grid-cols-3 gap-2 pt-1 font-mono text-xs">
              <div className="rounded-md border border-emerald-500/20 bg-emerald-500/5 px-3 py-2">
                <div className="text-[10px] uppercase text-zinc-500">Bid</div>
                <div className="font-semibold text-emerald-300">
                  {typeof bestBid === "number" ? bestBid.toFixed(decimals) : "—"}
                </div>
              </div>
              <div className="rounded-md border border-rose-500/20 bg-rose-500/5 px-3 py-2">
                <div className="text-[10px] uppercase text-zinc-500">Ask</div>
                <div className="font-semibold text-rose-300">
                  {typeof bestAsk === "number" ? bestAsk.toFixed(decimals) : "—"}
                </div>
              </div>
              <div className="rounded-md border border-zinc-800 bg-zinc-900/50 px-3 py-2">
                <div className="text-[10px] uppercase text-zinc-500">Spread</div>
                <div className="font-semibold text-zinc-200">
                  {typeof spread === "number" ? spread.toFixed(decimals) : "—"}
                </div>
              </div>
            </div>
          )}

          {bids.length === 0 && asks.length === 0 && (
            <p className="pt-1 text-[11px] text-zinc-500">
              Cotations Bid/Ask temps réel MT5 (la profondeur DOM multi-niveaux n&apos;est pas exposée par le broker).
            </p>
          )}

          {bids.map((bid) => (
            <DepthRow key={`b-${bid.price}`} level={bid} side="bid" maxVol={maxVol} decimals={decimals} />
          ))}
        </div>
      )}
    </div>
  );
}

function DepthRow({
  level,
  side,
  maxVol,
  decimals,
}: {
  level: MarketDepthData["bids"][number];
  side: "bid" | "ask";
  maxVol: number;
  decimals: number;
}) {
  const pct = Math.min(100, ((level.totalVolume ?? 0) / Math.max(1, maxVol)) * 100);
  const isBid = side === "bid";

  return (
    <div className="relative overflow-hidden rounded-md border border-zinc-800/60 px-3 py-1.5 font-mono text-[11px]">
      <div
        className={`absolute inset-y-0 left-0 opacity-25 ${isBid ? "bg-emerald-500" : "bg-rose-500"}`}
        style={{ width: `${pct}%` }}
      />
      <div className="relative flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className={`h-1.5 w-1.5 rounded-full ${isBid ? "bg-emerald-400" : "bg-rose-400"}`} />
          <span className={isBid ? "text-emerald-300" : "text-rose-300"}>
            {(level.price ?? 0).toFixed(decimals)}
          </span>
        </div>
        <div className="flex items-center gap-3 text-zinc-500">
          <span>{(level.volume ?? 0).toFixed(1)}</span>
          <span className="w-16 text-right text-zinc-400">{(level.totalVolume ?? 0).toFixed(1)}</span>
          <span className="w-8 text-right text-zinc-600">{level.ordersCount ?? 0} ordres</span>
        </div>
      </div>
    </div>
  );
}
