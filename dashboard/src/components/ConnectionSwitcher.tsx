"use client";

import { memo, startTransition, useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Globe, Wifi, WifiOff } from "lucide-react";
import { DEFAULT_PROFILES, getConnection, setConnection, getApiKey, setApiKey, notifyAuthError } from "@/lib/api";
import type { ConnectionProfile } from "@/types/trading";

interface ConnectionSwitcherProps {
  connected: boolean;
  onReconnect: () => void;
}

const ConnectionSwitcher = memo(function ConnectionSwitcher({ connected, onReconnect }: ConnectionSwitcherProps) {
  const [profile, setProfile] = useState<ConnectionProfile>(() => getConnection());
  const [open, setOpen] = useState(false);
  const [mounted, setMounted] = useState(false);
  const [tunnelUrl, setTunnelUrl] = useState("");
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [msg, setMsg] = useState<{ text: string; isError?: boolean } | null>(null);

  const msgTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const refreshTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    setMounted(true);
    const conn = getConnection();
    setProfile(conn);
    if (conn.label === "Tunnel personnalisé") {
      setTunnelUrl(conn.apiUrl);
    }
    setApiKeyInput(getApiKey());
    return () => {
      if (msgTimerRef.current) clearTimeout(msgTimerRef.current);
      if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current);
    };
  }, []);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open]);

  // Diffère la notification globale et la reconnexion après le paint navigateur
  // pour éviter de bloquer le thread UI (INP < 50ms sur PC et mobile).
  const scheduleConnectionRefresh = useCallback(() => {
    if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current);
    refreshTimerRef.current = setTimeout(() => {
      startTransition(() => {
        notifyAuthError(null);
      });
      if (typeof window !== "undefined") {
        window.dispatchEvent(new Event("marketshift:connection-changed"));
      }
      onReconnect();
    }, 50);
  }, [onReconnect]);

  const applyProfile = useCallback(
    (p: ConnectionProfile) => {
      setConnection(p);
      setProfile(p);
      setMsg({ text: `Connexion basculée vers ${p.apiUrl}` });
      if (msgTimerRef.current) clearTimeout(msgTimerRef.current);
      msgTimerRef.current = setTimeout(() => {
        setMsg(null);
        setOpen(false);
      }, 900);
      scheduleConnectionRefresh();
    },
    [scheduleConnectionRefresh],
  );

  const popover =
    open && mounted
      ? createPortal(
          <>
            <div className="fixed inset-0 z-[90] bg-black/60 sm:bg-transparent" onClick={() => setOpen(false)} />
            <div className="fixed inset-x-3 top-16 z-[100] max-h-[82vh] overflow-y-auto rounded-xl border border-zinc-800 bg-zinc-950 p-4 shadow-2xl sm:fixed sm:inset-x-auto sm:right-4 sm:top-14 sm:max-h-[85vh] sm:w-80">
              <div className="mb-1 flex items-center justify-between">
                <p className="text-xs font-semibold uppercase tracking-widest text-zinc-400">
                  Connexion hybride
                </p>
                <button
                  type="button"
                  onClick={() => setOpen(false)}
                  className="rounded px-1.5 py-0.5 text-xs text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200"
                  aria-label="Fermer"
                >
                  ✕
                </button>
              </div>
              <p className="mb-2 truncate font-mono text-[10px] text-cyan-400/90" title={profile.apiUrl}>
                Actif : {profile.apiUrl}
              </p>

              <div className="space-y-1.5">
                {DEFAULT_PROFILES.map((p) => (
                  <button
                    key={p.apiUrl}
                    type="button"
                    onClick={() => applyProfile(p)}
                    className={`w-full rounded-lg px-3 py-2 text-left text-xs transition ${
                      profile.apiUrl === p.apiUrl
                        ? "bg-cyan-500/10 text-cyan-300 ring-1 ring-cyan-800"
                        : "text-zinc-400 hover:bg-zinc-800/60"
                    }`}
                  >
                    <p className="font-medium">{p.label}</p>
                    <p className="mt-0.5 font-mono text-[10px] text-zinc-600">{p.apiUrl}</p>
                  </button>
                ))}
              </div>

              <div className="mt-3 border-t border-zinc-800/70 pt-3">
                <p className="mb-1.5 text-[10px] uppercase tracking-wider text-zinc-500">
                  URL publique (tunnel HTTPS)
                </p>
                <div className="flex gap-2">
                  <input
                    value={tunnelUrl}
                    onChange={(e) => setTunnelUrl(e.target.value)}
                    placeholder="https://xxxx.ts.net"
                    className="w-full rounded-md border border-zinc-800 bg-zinc-900 px-2 py-1.5 font-mono text-[11px] text-zinc-200 placeholder:text-zinc-600 focus:border-cyan-700 focus:outline-none"
                  />
                  <button
                    type="button"
                    onClick={() => {
                      const cleaned = tunnelUrl.trim().replace(/\/$/, "");
                      if (!/^https?:\/\//.test(cleaned)) {
                        setMsg({ text: "URL invalide (doit commencer par http(s)).", isError: true });
                        return;
                      }
                      if (cleaned.includes("vercel.app")) {
                        setMsg({ text: "Colle l'URL du tunnel HTTPS, pas l'URL Vercel.", isError: true });
                        return;
                      }
                      const trimmedKey = apiKeyInput.trim();
                      if (trimmedKey !== getApiKey()) {
                        setApiKey(trimmedKey);
                      }
                      const wsUrl = cleaned.replace(/^http/, "ws").replace(/\/+$/, "");
                      applyProfile({
                        label: "Tunnel personnalisé",
                        apiUrl: cleaned,
                        wsUrl: `${wsUrl}/ws`,
                      });
                    }}
                    className="rounded-md bg-cyan-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-cyan-500"
                  >
                    OK
                  </button>
                </div>
                <p className="mt-2 text-[10px] leading-relaxed text-zinc-600">
                  La sélection est persistée en localStorage. Le WebSocket se reconnecte automatiquement.
                </p>
              </div>

              <div className="mt-3 border-t border-zinc-800/70 pt-3">
                <p className="mb-1.5 text-[10px] uppercase tracking-wider text-zinc-500">
                  Clé API Secrète (X-API-Key)
                </p>
                <div className="flex gap-2">
                  <input
                    type="password"
                    value={apiKeyInput}
                    onChange={(e) => setApiKeyInput(e.target.value)}
                    placeholder="Clé API (32+ caractères)"
                    className="w-full rounded-md border border-zinc-800 bg-zinc-900 px-2 py-1.5 font-mono text-[11px] text-zinc-200 placeholder:text-zinc-600 focus:border-cyan-700 focus:outline-none"
                  />
                  <button
                    type="button"
                    onClick={() => {
                      const trimmed = apiKeyInput.trim();
                      setApiKey(trimmed);
                      setMsg({ text: "Clé API enregistrée — reconnexion en cours." });
                      if (msgTimerRef.current) clearTimeout(msgTimerRef.current);
                      msgTimerRef.current = setTimeout(() => setMsg(null), 3000);
                      scheduleConnectionRefresh();
                    }}
                    className="rounded-md bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-emerald-500"
                  >
                    OK
                  </button>
                </div>
                <p className="mt-2 text-[10px] leading-relaxed text-zinc-600">
                  Sauvegardée dans votre navigateur (localStorage).
                </p>
              </div>

              {msg && (
                <p className={`mt-2 text-center text-[11px] ${msg.isError ? "text-rose-400" : "text-emerald-400"}`}>
                  {msg.text}
                </p>
              )}
            </div>
          </>,
          document.body,
        )
      : null;

  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className={`inline-flex items-center gap-2 rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
          connected
            ? "border-emerald-800 bg-emerald-500/10 text-emerald-400 hover:bg-emerald-500/20"
            : "border-zinc-700 bg-zinc-800/60 text-zinc-400 hover:bg-zinc-800"
        }`}
        title="Gérer la connexion hybride"
      >
        {connected ? <Wifi className="h-3.5 w-3.5" /> : <WifiOff className="h-3.5 w-3.5" />}
        <Globe className="h-3.5 w-3.5 opacity-60" />
        <span className="hidden max-w-[160px] truncate sm:inline">{profile.label}</span>
      </button>

      {popover}
    </div>
  );
});

export default ConnectionSwitcher;