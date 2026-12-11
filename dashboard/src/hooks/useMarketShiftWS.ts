"use client";

import { startTransition, useCallback, useEffect, useRef, useState } from "react";
import type { WsSnapshot } from "@/types/trading";
import { getConnection, getOperatorToken, notifyAuthError } from "@/lib/api";

/**
 * Client WebSocket temps réel avec reconnexion exponentielle.
 *
 * - Authentification par session dans le premier message, jamais dans l’URL.
 * - Reconnexion : 1s, 2s, 5s, 10s (puis plafonné à 10s).
 * - État exposé : snapshot (dernier état reçu), connected, latency.
 * - Garde-fou : ignore les messages "ping" / malformés.
 */

const RECONNECT_DELAYS = [1000, 2000, 5000, 10000];

const DEFAULT_SNAPSHOT: WsSnapshot = {
  type: "snapshot",
  timestamp: "",
  account: {
    login: 0,
    balance: 0,
    equity: 0,
    freeMargin: 0,
    marginLevel: 0,
    currency: "USD",
    server: "Déconnecté",
    broker: "XM",
    isConnected: false,
    dailyPnL: 0,
    dailyPnLPct: 0,
  },
  positions: [],
  signals: {},
  kelly: { winRate: 0, rrRatio: 0, tradeCount: 0 },
  ml: { trained: false, accuracy: 0, sampleCount: 0, lastTrained: "", featureImportances: [] },
  logs: [],
  killSwitch: false,
  isPaused: false,
  executionMetrics: {
    avg_routing_latency_ms: 0,
    last_routing_latency_ms: 0,
    fill_rate_pct: 100,
    avg_slippage_pips: 0,
    orders_attempted: 0,
    orders_executed: 0,
    pretrade_rejections: {
      total: 0,
      by_reason: {},
    },
  },
};

export function useMarketShiftWS() {
  const [snapshot, setSnapshot] = useState<WsSnapshot>(DEFAULT_SNAPSHOT);
  const [connected, setConnected] = useState(false);
  const [latencyMs, setLatencyMs] = useState<number | null>(null);

  const wsRef = useRef<WebSocket | null>(null);
  const retryRef = useRef(0);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pingTimerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  // Latence mesurée au prochain message reçu après un ping keep-alive.
  const pendingLatencyAtRef = useRef<number | null>(null);

  // connect et scheduleReconnect sont mutuellement récursifs ; on passe par
  // des refs pour stabiliser les identités sans dépendance circulaire.
  const connectRef = useRef<() => void>(() => {});
  const scheduleReconnectRef = useRef<() => void>(() => {});

  const connect = useCallback(() => {
    // Si une socket est en cours d'ouverture/connexion, on ne relance pas.
    if (wsRef.current && wsRef.current.readyState <= WebSocket.OPEN) return;

    // URL dynamique : suit la connexion active (bascule localhost ↔ tunnel).
    const token = getOperatorToken();
    if (!token) return;
    const { apiUrl, wsUrl } = getConnection();
    let ws: WebSocket;
    try {
      const target = new URL(wsUrl);
      const origin = target.origin.replace(/^ws/, "http");
      if (origin !== new URL(apiUrl).origin || target.search || target.hash || target.username || target.password) return;
      ws = new WebSocket(target);
    } catch {
      scheduleReconnectRef.current();
      return;
    }
    wsRef.current = ws;

    ws.onopen = () => {
      ws.send(JSON.stringify({ type: "auth", session_token: token }));
      // On attend la validation effective (premier snapshot) avant de passer connected=true
      // pour éviter le clignotement en cas de fermeture 1008 (clé API invalide).
      setTimeout(() => {
        if (ws.readyState === WebSocket.OPEN) {
          pendingLatencyAtRef.current = performance.now();
          ws.send(JSON.stringify({ type: "ping" }));
        }
      }, 400);
      if (pingTimerRef.current) clearInterval(pingTimerRef.current);
      pingTimerRef.current = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          pendingLatencyAtRef.current = performance.now();
          ws.send(JSON.stringify({ type: "ping" }));
        }
      }, 15000);
    };

    ws.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data as string) as WsSnapshot & { type?: string };
        if (!data || typeof data !== "object") return;
        if (data.type === "ping") return;
        if (data.type === "pong") {
          if (pendingLatencyAtRef.current !== null) {
            setLatencyMs(Math.round(performance.now() - pendingLatencyAtRef.current));
            pendingLatencyAtRef.current = null;
          }
          return;
        }
        if (data.type !== "snapshot") return;

        setConnected(true);
        retryRef.current = 0;
        notifyAuthError(null);
        const measuredLatency =
          pendingLatencyAtRef.current !== null
            ? Math.round(performance.now() - pendingLatencyAtRef.current)
            : null;
        pendingLatencyAtRef.current = null;
        startTransition(() => {
          setSnapshot(data);
          if (measuredLatency !== null) {
            setLatencyMs(measuredLatency);
          }
        });
      } catch {
        // Message non-JSON : ignorer silencieusement.
      }
    };

    ws.onclose = (event) => {
      setConnected(false);
      if (pingTimerRef.current) clearInterval(pingTimerRef.current);
      // Code 1008 (Policy Violation) = clé API manquante ou invalide côté serveur :
      // on affiche le bandeau d'authentification et on évite la boucle de reconnexion.
      if (event.code === 1008) {
        notifyAuthError(401);
        return;
      }
      scheduleReconnectRef.current();
    };

    ws.onerror = () => {
      // On laisse onclose déclencher la reconnexion.
    };
  }, []);

  const scheduleReconnect = useCallback(() => {
    if (reconnectTimerRef.current) return;
    const delay = RECONNECT_DELAYS[Math.min(retryRef.current, RECONNECT_DELAYS.length - 1)];
    retryRef.current += 1;
    reconnectTimerRef.current = setTimeout(() => {
      reconnectTimerRef.current = null;
      connectRef.current();
    }, delay);
  }, []);

  connectRef.current = connect;
  scheduleReconnectRef.current = scheduleReconnect;

  useEffect(() => {
    connect();
    return () => {
      if (wsRef.current) wsRef.current.close();
      if (pingTimerRef.current) clearInterval(pingTimerRef.current);
      if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
    };
  }, [connect]);

  /** Force une reconnexion immédiate (utilisé lors d'un changement d'endpoint). */
  const reconnect = useCallback(() => {
    setSnapshot(DEFAULT_SNAPSHOT);
    setConnected(false);
    setLatencyMs(null);
    pendingLatencyAtRef.current = null;
    if (wsRef.current) {
      wsRef.current.onmessage = null;
      wsRef.current.onopen = null;
      wsRef.current.onclose = null;
      wsRef.current.close();
      wsRef.current = null;
    }
    if (pingTimerRef.current) {
      clearInterval(pingTimerRef.current);
      pingTimerRef.current = null;
    }
    if (reconnectTimerRef.current) {
      clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
    retryRef.current = 0;
    connect();
  }, [connect]);

  return { snapshot, connected, latencyMs, reconnect };
}
