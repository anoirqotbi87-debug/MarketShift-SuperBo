"use client";

import { memo, useState } from "react";
import {
  Activity,
  Ban,
  BookOpen,
  CircleOff,
  Globe,
  Menu,
  Play,
  Power,
  RefreshCcw,
  ShieldAlert,
  ShieldCheck,
  Wifi,
  WifiOff,
} from "lucide-react";

import { sendControlCommand } from "@/lib/api";
import type { WsSnapshot } from "@/types/trading";
import EmergencyModal from "./EmergencyModal";
import ConnectionSwitcher from "./ConnectionSwitcher";

interface HeaderProps {
  snapshot: WsSnapshot;
  connected: boolean;
  latencyMs: number | null;
  symbolsCount?: number | null;
  onReconnect: () => void;
  onOpenMenu?: () => void;
  onOpenGuide?: () => void;
  onOpenSymbols?: () => void;
  title?: string;
}

const Header = memo(function Header({
  snapshot,
  connected,
  latencyMs,
  onReconnect,
  onOpenMenu,
  onOpenGuide,
  onOpenSymbols,
  title,
}: HeaderProps) {
  const [showEmergency, setShowEmergency] = useState(false);
  const [busy, setBusy] = useState(false);
  const [actionMsg, setActionMsg] = useState<{ text: string; isError: boolean } | null>(null);

  const { account, killSwitch, isPaused } = snapshot;

  const runAction = async (action: "kill" | "reset_kill" | "pause" | "resume") => {
    setBusy(true);
    setActionMsg(null);
    try {
      const res = await sendControlCommand(action);
      if (!res) {
        setActionMsg({ text: "Échec : backend injoignable", isError: true });
      } else if (res.error) {
        setActionMsg({ text: res.error, isError: true });
      } else {
        setActionMsg({ text: res.message ?? "Action confirmée", isError: false });
      }
    } catch {
      setActionMsg({ text: "Erreur réseau vers le backend", isError: true });
    } finally {
      setBusy(false);
      setTimeout(() => setActionMsg(null), 5000);
    }
  };

  const brokerLabel = !connected
    ? "Non connecté"
    : account?.broker === "XM"
      ? "XMGlobal-MT5"
      : account?.broker === "EXNESS"
        ? "Exness-MT5"
        : (account?.server || "—");

  return (
    <header className="card relative z-[60] flex flex-col gap-2 px-4 py-2.5">
      {/* Ligne 1 : Marque + Commandes critiques (toujours visibles sans débordement) */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-3">
          {onOpenMenu && (
            <button
              onClick={onOpenMenu}
              className="rounded-lg p-1.5 text-zinc-400 hover:bg-zinc-800 lg:hidden"
              aria-label="Ouvrir le menu"
            >
              <Menu className="h-5 w-5" />
            </button>
          )}
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-lg bg-emerald-500/10">
            <Activity className="h-5 w-5 text-emerald-400" />
          </div>
          <div className="min-w-0">
            <h1 className="flex min-w-0 items-center gap-2 text-sm font-semibold tracking-wide text-zinc-100">
              <span className="shrink-0">MarketShift</span>
              <span className="truncate rounded bg-zinc-800 px-1.5 py-0.5 font-mono text-[10px] font-medium text-zinc-400" title={title ?? "SUPERBOT"}>
                {title ?? "SUPERBOT"}
              </span>
            </h1>
            <div className="mt-0.5 flex items-center gap-1.5 text-xs text-zinc-500">
              {connected ? (
                <>
                  <span className="live-dot bg-emerald-400" />
                  <span className="whitespace-nowrap text-emerald-400">WebSocket connecté</span>
                </>
              ) : (
                <>
                  <WifiOff className="h-3.5 w-3.5 shrink-0 text-rose-400" />
                  <span className="whitespace-nowrap text-rose-400">Déconnecté · reconnexion…</span>
                </>
              )}
              {latencyMs !== null && (
                <span className="ml-1 whitespace-nowrap font-mono text-[10px] text-zinc-500">
                  <Wifi className="mr-0.5 inline h-3 w-3" />
                  {latencyMs} ms
                </span>
              )}
            </div>
          </div>
        </div>

        {/* Commandes de sécurité */}
        <div className="flex flex-wrap items-center gap-2">
          <ConnectionSwitcher connected={connected} onReconnect={onReconnect} />
          {onOpenGuide && (
            <button
              onClick={onOpenGuide}
              className="inline-flex whitespace-nowrap items-center gap-1.5 rounded-lg border border-zinc-800 bg-zinc-900 px-2.5 py-1.5 text-xs font-semibold text-zinc-300 transition hover:border-cyan-700 hover:bg-cyan-500/10 hover:text-cyan-300"
              title="Ouvrir le Mode Opératoire"
            >
              <BookOpen className="h-3.5 w-3.5 text-cyan-400" />
              <span className="hidden sm:inline">Guide</span>
            </button>
          )}
          {actionMsg && (
            <span className={`text-[11px] font-medium ${actionMsg.isError ? "text-amber-300" : "text-emerald-400"}`}>
              {actionMsg.text}
            </span>
          )}
          {isPaused ? (
            <button
              onClick={() => runAction("resume")}
              disabled={busy || !connected}
              className="inline-flex whitespace-nowrap items-center gap-1.5 rounded-lg border border-emerald-800 bg-emerald-500/10 px-3 py-1.5 text-xs font-semibold text-emerald-400 transition hover:bg-emerald-500/20 disabled:opacity-50"
            >
              <Play className="h-3.5 w-3.5" /> Reprendre
            </button>
          ) : (
            <button
              onClick={() => runAction("pause")}
              disabled={busy || !connected}
              className="inline-flex whitespace-nowrap items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-800/60 px-3 py-1.5 text-xs font-semibold text-zinc-300 transition hover:bg-zinc-800 disabled:opacity-50"
            >
              <CircleOff className="h-3.5 w-3.5" /> Pause
            </button>
          )}
          {killSwitch ? (
            <button
              onClick={() => runAction("reset_kill")}
              disabled={busy}
              className="inline-flex whitespace-nowrap items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-800/60 px-3 py-1.5 text-xs font-semibold text-zinc-300 transition hover:bg-zinc-800 disabled:opacity-50"
            >
              <RefreshCcw className="h-3.5 w-3.5" /> Reset Circuit Breaker
            </button>
          ) : (
            <button
              onClick={() => setShowEmergency(true)}
              disabled={busy || !connected}
              className="inline-flex whitespace-nowrap items-center gap-1.5 rounded-lg border border-rose-800 bg-rose-500/10 px-3 py-1.5 text-xs font-semibold text-rose-400 transition hover:bg-rose-500/20 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Power className="h-3.5 w-3.5" /> Emergency Kill Switch
            </button>
          )}
          <div className="hidden xl:flex" title="Protection active">
            <ShieldCheck className="h-4 w-4 text-emerald-500/70" />
          </div>
        </div>
      </div>

      {/* Ligne 2 : Barre de télémétrie compacte */}
      <div className="flex flex-wrap items-center gap-2 border-t border-zinc-800/70 pt-2 text-[11px] font-mono text-zinc-400">
        <span className="whitespace-nowrap rounded-md border border-zinc-800 bg-zinc-900 px-2 py-0.5">
          Broker : <span className="text-zinc-200">{brokerLabel}</span>
        </span>
        <span className="whitespace-nowrap rounded-md border border-zinc-800 bg-zinc-900 px-2 py-0.5">
          Latence : <span className="text-cyan-300">{snapshot.executionMetrics?.avg_routing_latency_ms ? `${Math.round(snapshot.executionMetrics.avg_routing_latency_ms)}ms` : "—"}</span>
        </span>
        {killSwitch && (
          <span className="inline-flex whitespace-nowrap items-center gap-1 rounded-md border border-rose-900 bg-rose-500/10 px-2 py-0.5 font-semibold text-rose-400">
            <Ban className="h-3 w-3" /> KILL SWITCH ARMÉ
          </span>
        )}
        {isPaused && (
          <span className="inline-flex whitespace-nowrap items-center gap-1 rounded-md border border-amber-800 bg-amber-500/10 px-2 py-0.5 font-semibold text-amber-400">
            <CircleOff className="h-3 w-3" /> PAUSE
          </span>
        )}
        {!connected ? (
          <span
            className="inline-flex whitespace-nowrap items-center gap-1 rounded-md border border-zinc-800 bg-zinc-900 px-2 py-0.5 text-[11px] font-semibold text-zinc-500"
            title="Statut macro indisponible hors ligne"
          >
            <ShieldCheck className="h-3 w-3" /> MACRO —
          </span>
        ) : snapshot.macro?.isAnyEmbargoActive ? (
          <span
            className="inline-flex whitespace-nowrap items-center gap-1 rounded-md border border-rose-800 bg-rose-500/15 px-2 py-0.5 font-semibold text-rose-400 animate-pulse text-[11px]"
            title={`Embargo actif sur: ${snapshot.macro.blockedSymbols.join(", ")}`}
          >
            <ShieldAlert className="h-3 w-3" /> EMBARGO ({snapshot.macro.blockedSymbols.length})
          </span>
        ) : (
          <span
            className="inline-flex whitespace-nowrap items-center gap-1 rounded-md border border-emerald-900/60 bg-emerald-500/10 px-2 py-0.5 text-[11px] font-semibold text-emerald-400"
            title="Aucun embargo macro en cours"
          >
            <ShieldCheck className="h-3 w-3" /> MACRO LIBRE
          </span>
        )}

        {onOpenSymbols && (
          <button
            type="button"
            onClick={onOpenSymbols}
            className="inline-flex whitespace-nowrap items-center gap-1.5 rounded-md border border-zinc-800 bg-zinc-900 px-2.5 py-0.5 text-[11px] font-mono text-zinc-300 hover:border-cyan-700 hover:bg-zinc-800 hover:text-cyan-300 transition"
            title="Ouvrir l'Univers Symboles (Gestion complète)"
          >
            <Globe className="h-3 w-3 text-cyan-400" />
            <span>Univers :</span>
            <span className="font-bold text-cyan-300">
              {snapshot.activeSymbols?.length ?? 0}/{snapshot.availableSymbols?.length ?? 21}
            </span>
          </button>
        )}
      </div>

      <EmergencyModal
        open={showEmergency}
        onClose={() => setShowEmergency(false)}
        onConfirm={async () => {
          setShowEmergency(false);
          await runAction("kill");
        }}
      />
    </header>
  );
});

export default Header;