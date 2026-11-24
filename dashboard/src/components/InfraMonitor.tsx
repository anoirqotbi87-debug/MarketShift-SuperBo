"use client";

import { useEffect, useState } from "react";
import { Activity, Clock, Cpu, MemoryStick, Server, Zap } from "lucide-react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { fetchSystemHealth } from "@/lib/api";

interface InfraPoint {
  time: string;
  latency: number | null;
  throughput: number | null;
  cpu: number;
  ram: number;
}

/** Moniteur d'infrastructure MT5 — backend /system-health, polling 2s (aucune valeur factice hors-ligne). */
export default function InfraMonitor() {
  const [points, setPoints] = useState<InfraPoint[]>([]);
  const [uptime, setUptime] = useState(0);

  useEffect(() => {
    let cancelled = false;
    const start = Date.now() / 1000;

    const tick = async () => {
      const h = await fetchSystemHealth();
      if (!h || cancelled) return;

      setUptime(Math.floor(Date.now() / 1000 - start));
      setPoints((prev) => {
        const next = [
          ...prev,
          {
            time: h.time,
            latency: typeof h.latency === "number" ? h.latency : null,
            throughput: typeof h.throughput === "number" ? h.throughput : null,
            cpu: typeof h.cpu_usage === "number" ? h.cpu_usage : 0,
            ram: typeof h.ram_usage === "number" ? h.ram_usage : 0,
          },
        ].slice(-60);
        return next;
      });
    };

    tick();
    const id = setInterval(tick, 2000);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
  }, []);

  const hasData = points.length > 0;
  const latValues = points.map((p) => p.latency).filter((v): v is number => typeof v === "number");
  const avgLat = latValues.length > 0 ? latValues.reduce((a, b) => a + b, 0) / latValues.length : null;
  const tpValues = points.map((p) => p.throughput).filter((v): v is number => typeof v === "number");
  const avgTp = tpValues.length > 0 ? tpValues.reduce((a, b) => a + b, 0) / tpValues.length : null;
  const last = hasData ? points[points.length - 1] : null;

  const fmtUptime = (s: number) =>
    [Math.floor(s / 3600), Math.floor((s % 3600) / 60), s % 60]
      .map((n) => String(n).padStart(2, "0"))
      .join(":");

  return (
    <div className="card p-4">
      <div className="mb-4 flex items-center gap-2 border-b border-zinc-800/70 pb-3">
        <Server className="h-4 w-4 text-emerald-400" />
        <h3 className="text-xs font-semibold uppercase tracking-widest text-zinc-300">
          MT5 Bridge Infrastructure
        </h3>
        <span className="ml-auto font-mono text-[10px] text-zinc-500">
          {hasData ? fmtUptime(uptime) : "Hors ligne"}
        </span>
      </div>

      <div className="mb-4 grid grid-cols-3 gap-3">
        <Metric
          icon={<Clock className="h-3.5 w-3.5" />}
          label="Ping MT5"
          value={avgLat !== null ? avgLat.toFixed(1) : "—"}
          unit={avgLat !== null ? "ms" : ""}
          accent="text-emerald-400"
        />
        <Metric
          icon={<Zap className="h-3.5 w-3.5" />}
          label="Throughput"
          value={avgTp !== null ? avgTp.toFixed(0) : "—"}
          unit={avgTp !== null ? "req/s" : ""}
          accent="text-indigo-400"
        />
        <Metric
          icon={<Activity className="h-3.5 w-3.5" />}
          label="CPU / RAM"
          value={last ? `${Math.round(last.cpu)}% / ${Math.round(last.ram)}%` : "—"}
          unit=""
          accent="text-cyan-400"
        />
      </div>

      <div className="h-48 w-full">
        {!hasData ? (
          <div className="flex h-full items-center justify-center rounded-lg border border-dashed border-zinc-800 font-mono text-[11px] text-zinc-500">
            Backend injoignable — télémétrie d&apos;infrastructure en attente.
          </div>
        ) : (
          <ResponsiveContainer width="100%" height="100%">
            <AreaChart data={points} margin={{ top: 5, right: 0, left: -16, bottom: 0 }}>
              <defs>
                <linearGradient id="infraLat" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="5%" stopColor="#34d399" stopOpacity={0.35} />
                  <stop offset="95%" stopColor="#34d399" stopOpacity={0} />
                </linearGradient>
                <linearGradient id="infraCpu" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="5%" stopColor="#22d3ee" stopOpacity={0.3} />
                  <stop offset="95%" stopColor="#22d3ee" stopOpacity={0} />
                </linearGradient>
              </defs>
              <CartesianGrid strokeDasharray="3 3" stroke="#1f1f23" vertical={false} />
              <XAxis dataKey="time" stroke="#52525b" fontSize={9} tickLine={false} minTickGap={24} />
              <YAxis yAxisId="l" stroke="#34d399" fontSize={9} tickLine={false} domain={[0, "auto"]} unit="ms" />
              <YAxis yAxisId="r" orientation="right" stroke="#22d3ee" fontSize={9} tickLine={false} domain={[0, 100]} unit="%" />
              <Tooltip
                contentStyle={{ backgroundColor: "#101012", borderColor: "#27272a", fontSize: "12px" }}
                itemStyle={{ fontWeight: "bold" }}
              />
              <Area yAxisId="l" type="monotone" dataKey="latency" name="Latence (ms)" stroke="#34d399" strokeWidth={2} fillOpacity={1} fill="url(#infraLat)" isAnimationActive={false} />
              <Area yAxisId="r" type="monotone" dataKey="cpu" name="CPU (%)" stroke="#22d3ee" strokeWidth={2} fillOpacity={1} fill="url(#infraCpu)" isAnimationActive={false} />
            </AreaChart>
          </ResponsiveContainer>
        )}
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-4 text-[11px] text-zinc-500">
        <span className="inline-flex items-center gap-1.5">
          <span className="h-2 w-2 rounded-full bg-emerald-400" /> Latence (ms)
        </span>
        <span className="inline-flex items-center gap-1.5">
          <Cpu className="h-3 w-3 text-cyan-400" /> CPU {last ? `${Math.round(last.cpu)}%` : "—"}
        </span>
        <span className="inline-flex items-center gap-1.5">
          <MemoryStick className="h-3 w-3" /> RAM {last ? `${Math.round(last.ram)}%` : "—"}
        </span>
      </div>
    </div>
  );
}

function Metric({
  icon,
  label,
  value,
  unit,
  accent,
}: {
  icon: React.ReactNode;
  label: string;
  value: string;
  unit: string;
  accent: string;
}) {
  return (
    <div className="rounded-xl border border-zinc-800/70 bg-zinc-900/60 p-3">
      <div className="mb-1 flex items-center gap-1.5 text-zinc-500">
        {icon}
        <span className="font-mono text-[9px] font-bold uppercase tracking-wider">{label}</span>
      </div>
      <div className="font-mono text-lg font-bold text-zinc-100">
        {value} {unit && <span className={`text-xs ${accent}`}>{unit}</span>}
      </div>
    </div>
  );
}
