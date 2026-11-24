"use client";

import { useState } from "react";
import { Activity, ArrowRight, Landmark, Radio, ShieldCheck } from "lucide-react";
import { fetchServerStatus } from "@/lib/api";
import type { WsSnapshot } from "@/types/trading";

interface Mt5BridgeViewProps {
  snapshot: WsSnapshot;
  connected: boolean;
  pingMs: number | null;
  onReconnect: () => void;
  onOpenBrokers?: () => void;
}

function fmtAmount(value: number, currency: string): string {
  const formatted = value.toLocaleString("fr-FR", { maximumFractionDigits: 2 });
  return currency === "USD" ? `$${formatted}` : `${formatted} ${currency}`;
}

/** Vue MT5 Bridge — diagnostic de liaison temps réel, logs récents et santé du bridge. */
export default function Mt5BridgeView({
  snapshot,
  connected,
  pingMs,
  onReconnect,
  onOpenBrokers,
}: Mt5BridgeViewProps) {
  const [pong, setPong] = useState<{ text: string; ok: boolean } | null>(null);
  const [pinging, setPinging] = useState(false);

  const { account, executionMetrics, killSwitch, isPaused } = snapshot;
  const currency = account?.currency || "USD";

  const handlePing = async () => {
    setPinging(true);
    const t0 = performance.now();
    try {
      const status = await fetchServerStatus();
      const rtt = Math.round(performance.now() - t0);
      if (status) {
        setPong({
          text: `API /status OK en ${rtt} ms · WS ${connected ? `${pingMs ?? rtt} ms` : "en attente"}`,
          ok: true,
        });
      } else {
        setPong({
          text: `Backend injoignable (${rtt} ms) — vérifiez le tunnel ou le serveur local`,
          ok: false,
        });
      }
    } finally {
      setPinging(false);
    }
  };

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
      <div className="space-y-4 lg:col-span-2">
        <div className="card p-4">
          <div className="mb-3 flex items-center gap-2 border-b border-zinc-800/70 pb-3">
            <Radio className="h-4 w-4 text-emerald-400" />
            <h3 className="text-xs font-semibold uppercase tracking-widest text-zinc-300">
              État Bridge MT5
            </h3>
            <span
              className={`ml-auto inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 font-mono text-[10px] font-bold ${
                connected ? "bg-emerald-500/15 text-emerald-400" : "bg-rose-500/15 text-rose-400"
              }`}
            >
              <span className={`h-1.5 w-1.5 rounded-full ${connected ? "live-dot bg-emerald-400" : "bg-rose-400"}`} />
              {connected ? "CONNECTÉ" : "DÉCONNECTÉ"}
            </span>
          </div>

          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <BridgeStat
              label="Compte"
              value={connected && account?.login ? `${account.broker || "MT5"} · ${account.login}` : "—"}
            />
            <BridgeStat label="Serveur" value={connected && account?.server ? account.server : "—"} small />
            <BridgeStat
              label="Latence WS"
              value={pingMs !== null ? `${pingMs} ms` : "—"}
              accent="text-emerald-400"
            />
            <BridgeStat
              label="Fonds"
              value={fmtAmount(account?.balance ?? 0, currency)}
              accent="text-cyan-400"
            />
          </div>

          <div className="mt-4 flex flex-wrap gap-2">
            <button
              onClick={handlePing}
              disabled={pinging}
              className="inline-flex items-center gap-2 rounded-lg border border-emerald-800 bg-emerald-500/10 px-3 py-2 text-xs font-semibold text-emerald-300 transition hover:bg-emerald-500/20 disabled:opacity-50"
            >
              {pinging ? (
                <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-emerald-300/30 border-t-emerald-300" />
              ) : (
                <Radio className="h-3.5 w-3.5" />
              )}
              Tester la liaison
            </button>
            <button
              onClick={onReconnect}
              className="inline-flex items-center gap-2 rounded-lg border border-zinc-700 bg-zinc-800/60 px-3 py-2 text-xs font-semibold text-zinc-300 transition hover:bg-zinc-800"
            >
              <ShieldCheck className="h-3.5 w-3.5" />
              Forcer la reconnexion WS
            </button>
          </div>
          {pong && (
            <p className={`mt-3 font-mono text-[11px] ${pong.ok ? "text-emerald-400" : "text-rose-400"}`}>
              {pong.text}
            </p>
          )}
        </div>

        <div className="card p-4">
          <h3 className="mb-3 text-xs font-semibold uppercase tracking-widest text-zinc-300">
            Journal récent (extrait)
          </h3>
          <div className="max-h-64 space-y-1.5 overflow-y-auto pr-1">
            {(snapshot.logs ?? []).length === 0 ? (
              <p className="py-4 text-center font-mono text-[11px] text-zinc-500">
                Aucun log récent — en attente de connexion au bridge MT5.
              </p>
            ) : (
              (snapshot.logs ?? []).slice(0, 40).map((log, i) => {
                const ts = (log as { timestamp?: string; time?: string }).timestamp || log.time || "—";
                return (
                  <div
                    key={`${ts}-${i}`}
                    className="rounded-md border border-zinc-800/50 bg-zinc-900/40 px-2.5 py-1.5 font-mono text-[10px]"
                  >
                    <span className="text-zinc-500">[{ts}]</span>{" "}
                    <span
                      className={
                        log.level === "ERROR"
                          ? "text-rose-400"
                          : log.level === "WARNING" || log.level === "DEBUG"
                            ? "text-amber-400"
                            : "text-zinc-300"
                      }
                    >
                      {log.level}
                    </span>{" "}
                    <span className="text-zinc-400">{log.message}</span>
                  </div>
                );
              })
            )}
          </div>
        </div>
      </div>

      {/* Panneau Santé réelle du Bridge MT5 */}
      <div className="lg:col-span-1">
        <div className="card p-4">
          <div className="mb-3 flex items-center gap-2 border-b border-zinc-800/70 pb-3">
            <Activity className="h-4 w-4 text-cyan-400" />
            <h3 className="text-xs font-semibold uppercase tracking-widest text-zinc-300">
              Santé du Bridge
            </h3>
          </div>

          <div className="space-y-2.5 font-mono text-xs">
            <HealthRow
              label="Équité"
              value={connected ? fmtAmount(account?.equity ?? 0, currency) : "—"}
              accent="text-zinc-100"
            />
            <HealthRow
              label="Marge libre"
              value={connected ? fmtAmount(account?.freeMargin ?? 0, currency) : "—"}
              accent="text-zinc-200"
            />
            <HealthRow
              label="Devise compte"
              value={connected ? currency : "—"}
              accent="text-cyan-300"
            />
            <HealthRow
              label="Latence routage"
              value={
                executionMetrics?.avg_routing_latency_ms
                  ? `${Math.round(executionMetrics.avg_routing_latency_ms)} ms`
                  : "—"
              }
              accent="text-emerald-400"
            />
            <HealthRow
              label="Fill rate"
              value={
                executionMetrics && executionMetrics.orders_attempted > 0
                  ? `${executionMetrics.fill_rate_pct.toFixed(1)}% (${executionMetrics.orders_executed}/${executionMetrics.orders_attempted})`
                  : "—"
              }
              accent="text-zinc-200"
            />
            <HealthRow
              label="Kill Switch"
              value={killSwitch ? "ARMÉ" : "LIBRE"}
              accent={killSwitch ? "text-rose-400" : "text-emerald-400"}
            />
            <HealthRow
              label="État moteur"
              value={!connected ? "HORS LIGNE" : isPaused ? "EN PAUSE" : "ACTIF"}
              accent={!connected ? "text-zinc-500" : isPaused ? "text-amber-400" : "text-emerald-400"}
            />
          </div>

          {onOpenBrokers && (
            <button
              type="button"
              onClick={onOpenBrokers}
              className="mt-4 inline-flex w-full items-center justify-center gap-2 rounded-lg border border-cyan-800/70 bg-cyan-500/10 px-3 py-2 text-xs font-semibold text-cyan-300 transition hover:bg-cyan-500/20"
            >
              <Landmark className="h-3.5 w-3.5" />
              Gérer les comptes Broker
              <ArrowRight className="h-3.5 w-3.5" />
            </button>
          )}
          <p className="mt-3 text-[10px] leading-relaxed text-zinc-500">
            Les identifiants MT5 sont gérés exclusivement dans <code>.env</code> et le coffre chiffré de{" "}
            <strong className="text-zinc-400">Comptes Broker</strong>.
          </p>
        </div>
      </div>
    </div>
  );
}

function BridgeStat({
  label,
  value,
  accent = "text-zinc-100",
  small = false,
}: {
  label: string;
  value: string;
  accent?: string;
  small?: boolean;
}) {
  return (
    <div className="rounded-lg border border-zinc-800/70 bg-zinc-900/50 p-2.5">
      <p className="font-mono text-[9px] uppercase tracking-wider text-zinc-500">{label}</p>
      <p className={`font-mono font-bold ${small ? "text-xs" : "text-sm"} ${accent} truncate`}>{value}</p>
    </div>
  );
}

function HealthRow({
  label,
  value,
  accent = "text-zinc-200",
}: {
  label: string;
  value: string;
  accent?: string;
}) {
  return (
    <div className="flex items-center justify-between gap-2 rounded-md border border-zinc-800/60 bg-zinc-900/40 px-2.5 py-1.5">
      <span className="text-[10px] uppercase tracking-wider text-zinc-500">{label}</span>
      <span className={`font-semibold ${accent}`}>{value}</span>
    </div>
  );
}
