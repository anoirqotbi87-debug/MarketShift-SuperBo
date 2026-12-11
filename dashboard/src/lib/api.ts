import type {
  ApplySettingsPayload,
  ApplySettingsResponse,
  BacktestReport,
  BenchmarkPoint,
  BrokerAccount,
  BrokerConnectResponse,
  BrokerSwitchResponse,
  BrokerTestResult,
  ConnectionProfile,
  EquityPoint,
  ExecutionMetrics,
  HistoryBar,
  KellyApiResponse,
  KpiMetrics,
  MarketDepthData,
  MarketOverviewEntry,
  MlLatencyPoint,
  MlStatus,
  NewsEvent,
  OptimizeJobResponse,
  OptimizeJobStatus,
  PredictResponse,
  RestPosition,
  RuntimeSettings,
  ServerStatus,
  SettingsPatch,
  SymbolOverview,
  SystemHealth,
} from "@/types/trading";

/**
 * Client REST minimal vers l'API FastAPI du bot.
 * Tous les fetchers sont tolérants aux erreurs : en cas d'échec ils
 * retournent des valeurs par défaut sûres plutôt que de faire crasher l'UI.
 *
 * URL dynamique : la connexion hybride permet de basculer entre localhost et
 * une URL publique (tunnel). La sélection est persistée en localStorage.
 */

/** Nettoie une URL éventuellement collée en Markdown ([label](https://...)) ou avec slash final. */
export function sanitizeEndpointUrl(raw: string | undefined, fallback: string): string {
  if (!raw || !raw.trim()) return fallback;
  const trimmed = raw.trim();
  const mdMatch = trimmed.match(/\[[^\]]*\]\(([^)]+)\)/);
  const extracted = (mdMatch ? mdMatch[1] : trimmed).trim().replace(/\/+$/, "");
  return extracted || fallback;
}

const ENV_API_URL = sanitizeEndpointUrl(process.env.NEXT_PUBLIC_API_URL, "http://127.0.0.1:8000");
const ENV_WS_URL = sanitizeEndpointUrl(process.env.NEXT_PUBLIC_WS_URL, `${ENV_API_URL.replace(/^http/, "ws")}/ws`);
const STORAGE_KEY = "marketshift.connection";
type OperatorSession = { token: string; role: "viewer" | "operator"; expires_in: number };
let operatorSession: OperatorSession | null = null;

export function getOperatorToken(): string {
  return operatorSession?.token ?? "";
}

export async function signInOperator(username: string, password: string): Promise<OperatorSession["role"]> {
  const endpoint = new URL(currentApiUrl);
  const isLoopback = ["localhost", "127.0.0.1", "[::1]"].includes(endpoint.hostname);
  if (endpoint.protocol !== "https:" && !(isLoopback && endpoint.protocol === "http:")) {
    throw new Error("La connexion opérateur exige HTTPS hors de la boucle locale.");
  }
  const response = await fetch(`${currentApiUrl}/operator/session`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
    redirect: "error",
    signal: AbortSignal.timeout(8000),
  });
  if (response.status === 429) throw new Error("Trop de tentatives. Réessayez dans une minute.");
  if (response.status === 503) throw new Error("Connexion opérateur indisponible sur ce serveur.");
  if (!response.ok) throw new Error("Identifiant ou mot de passe invalide.");
  operatorSession = (await response.json()) as OperatorSession;
  return operatorSession.role;
}

export async function signOutOperator(): Promise<void> {
  const token = getOperatorToken();
  operatorSession = null;
  if (!token) return;
  const response = await fetch(`${currentApiUrl}/operator/session`, {
    method: "DELETE",
    headers: { Authorization: `Bearer ${token}` },
    redirect: "error",
    signal: AbortSignal.timeout(4000),
  });
  if (!response.ok) throw new Error("La session n’a pas pu être révoquée sur le serveur.");
}

/** Profil provenant des variables d'environnement (.env) — défaut de build. */
const ENV_PROFILE: ConnectionProfile = {
  label: ENV_API_URL.includes("localhost") || ENV_API_URL.includes("127.0.0.1") ? "Env (127.0.0.1)" : "Env (public)",
  apiUrl: ENV_API_URL,
  wsUrl: ENV_WS_URL,
};

const LOCAL_PROFILE: ConnectionProfile = {
  label: "Local (127.0.0.1:8000)",
  apiUrl: "http://127.0.0.1:8000",
  wsUrl: "ws://127.0.0.1:8000/ws",
};

const DEFAULT_PROFILES: ConnectionProfile[] =
  ENV_PROFILE.apiUrl === LOCAL_PROFILE.apiUrl
    ? [LOCAL_PROFILE]
    : [ENV_PROFILE, LOCAL_PROFILE];

let activeProfile = DEFAULT_PROFILES[0];
try {
  if (typeof window !== "undefined") {
    window.localStorage.removeItem("marketshift.apikey");
    const raw = window.localStorage.getItem(STORAGE_KEY);
    const previous = raw ? JSON.parse(raw) as ConnectionProfile : null;
    activeProfile = DEFAULT_PROFILES.find((profile) => profile.apiUrl === previous?.apiUrl) ?? activeProfile;
  }
} catch {
  // Private browsing can disable storage; the configured profile still works.
}
let currentApiUrl = activeProfile.apiUrl;

export function setConnection(profile: ConnectionProfile): ConnectionProfile {
  const allowed = DEFAULT_PROFILES.find((configured) => configured.apiUrl === profile.apiUrl);
  if (!allowed || allowed.apiUrl === currentApiUrl) return activeProfile;
  activeProfile = allowed;
  currentApiUrl = allowed.apiUrl;
  operatorSession = null;
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(allowed));
  } catch {
    // Only the non-secret connection preference is persisted.
  }
  return activeProfile;
}

export function getConnection(): ConnectionProfile {
  return activeProfile;
}

export { DEFAULT_PROFILES };

type AuthErrorListener = (status: number | null) => void;
const authErrorListeners = new Set<AuthErrorListener>();
let lastAuthErrorStatus: number | null = null;

export function notifyAuthError(status: number | null): void {
  if (lastAuthErrorStatus === status) return;
  lastAuthErrorStatus = status;
  authErrorListeners.forEach((cb) => cb(status));
}

function setAuthErrorStatus(status: number | null): void {
  notifyAuthError(status);
}

/** Permet à l'UI d'afficher un bandeau clair lorsqu'une requête échoue en 401/403. */
export function subscribeAuthError(listener: AuthErrorListener): () => void {
  authErrorListeners.add(listener);
  listener(lastAuthErrorStatus);
  return () => {
    authErrorListeners.delete(listener);
  };
}

async function request<T>(path: string, init?: RequestInit, timeoutMs = 8000): Promise<T | null> {
  const controller = new AbortController();
  const timer =
    typeof window !== "undefined" ? window.setTimeout(() => controller.abort(), timeoutMs) : null;
  try {
    const key = getOperatorToken();
    const res = await fetch(`${currentApiUrl}${path}`, {
      ...init,
      signal: init?.signal ?? controller.signal,
      headers: {
        "Content-Type": "application/json",
        ...(key ? { Authorization: `Bearer ${key}` } : {}),
        ...(init?.headers ?? {}),
      },
    });
    if (res.status === 401 || res.status === 403) {
      setAuthErrorStatus(res.status);
      return null;
    }
    if (!res.ok) return null;
    setAuthErrorStatus(null);
    return (await res.json()) as T;
  } catch {
    return null;
  } finally {
    if (timer !== null) window.clearTimeout(timer);
  }
}

/**
 * Requête POST JSON avec un timeout client strict (AbortController).
 * Le bouton ne tourne JAMAIS indéfiniment même si le backend ne répond pas.
 */
async function requestWithTimeout<T>(
  path: string,
  body: unknown,
  timeoutMs = 3000,
): Promise<T | null> {
  const controller = new AbortController();
  const timer =
    typeof window !== "undefined" ? window.setTimeout(() => controller.abort(), timeoutMs) : null;
  try {
    const key = getOperatorToken();
    const res = await fetch(`${currentApiUrl}${path}`, {
      method: "POST",
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        ...(key ? { Authorization: `Bearer ${key}` } : {}),
      },
      body: JSON.stringify(body),
    });
    if (res.status === 401 || res.status === 403) {
      setAuthErrorStatus(res.status);
      return null;
    }
    if (!res.ok) return null;
    setAuthErrorStatus(null);
    return (await res.json()) as T;
  } catch {
    return null;
  } finally {
    if (timer !== null) window.clearTimeout(timer);
  }
}

export async function fetchServerStatus(): Promise<ServerStatus | null> {
  return request<ServerStatus>("/status");
}

export async function fetchExecutionMetrics(): Promise<ExecutionMetrics | null> {
  return request<ExecutionMetrics>("/execution-metrics");
}

export async function resetExecutionMetrics(): Promise<{ status: string; message: string } | null> {
  return request<{ status: string; message: string }>("/execution-metrics/reset", {
    method: "POST",
  });
}

export async function fetchPositions(): Promise<RestPosition[]> {
  const data = await request<RestPosition[]>("/positions");
  return Array.isArray(data) ? data : [];
}

export async function fetchEquityCurve(
  timeframe: "1D" | "1W" | "1M" = "1D",
): Promise<EquityPoint[]> {
  const data = await request<EquityPoint[]>(`/equity-curve?timeframe=${timeframe}`);
  return Array.isArray(data) ? data : [];
}

export async function fetchKpiMetrics(): Promise<KpiMetrics | null> {
  return request<KpiMetrics>("/kpi");
}

export async function fetchSymbols(): Promise<SymbolOverview[]> {
  const data = await request<SymbolOverview[]>("/symbols");
  return Array.isArray(data) ? data : [];
}

export interface ToggleSymbolResponse {
  success: boolean;
  symbol: string;
  enabled: boolean;
  activeSymbols: string[];
  availableSymbols: string[];
}

export async function toggleSymbol(
  symbol: string,
  enabled: boolean,
): Promise<ToggleSymbolResponse | null> {
  return request<ToggleSymbolResponse>("/symbols/toggle", {
    method: "POST",
    body: JSON.stringify({ symbol, enabled }),
  });
}

export async function fetchLogs(): Promise<import("@/types/trading").EngineLog[]> {
  const data = await request<import("@/types/trading").EngineLog[]>("/logs");
  return Array.isArray(data) ? data : [];
}

/** POST /control — kill switch, reset, pause, resume. */
export async function sendControlCommand(action: "kill" | "reset_kill" | "pause" | "resume") {
  const controller = new AbortController();
  const timer =
    typeof window !== "undefined" ? window.setTimeout(() => controller.abort(), 8000) : null;
  try {
    const key = getOperatorToken();
    const res = await fetch(`${currentApiUrl}/control`, {
      method: "POST",
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        ...(key ? { Authorization: `Bearer ${key}` } : {}),
      },
      body: JSON.stringify({
        action,
        ...(action === "reset_kill" ? { confirm_token: "RESET_KILL_SWITCH" } : {}),
      }),
    });
    const data = (await res.json().catch(() => ({}))) as {
      message?: string;
      error?: string;
      detail?: string;
    };
    if (!res.ok) {
      if (res.status === 401 || res.status === 403) {
        setAuthErrorStatus(res.status);
      }
      return { error: data.detail ?? data.error ?? `Erreur HTTP ${res.status}` };
    }
    setAuthErrorStatus(null);
    return data;
  } catch {
    return null;
  } finally {
    if (timer !== null) window.clearTimeout(timer);
  }
}

// ────────────────────────────────────────────────────────────────────────────
// Runtime settings
// ────────────────────────────────────────────────────────────────────────────

export async function fetchSettings(): Promise<RuntimeSettings | null> {
  return request<RuntimeSettings>("/settings");
}

export async function updateSettings(patch: SettingsPatch): Promise<RuntimeSettings | null> {
  return request<RuntimeSettings>("/settings", {
    method: "POST",
    body: JSON.stringify(patch),
  });
}

export async function fetchKelly(): Promise<KellyApiResponse | null> {
  return request<KellyApiResponse>("/kelly");
}

// ────────────────────────────────────────────────────────────────────────────
// Grid Search / Optimizer (multipart) + polling
// ────────────────────────────────────────────────────────────────────────────

export async function startOptimize(params: {
  symbol: string;
  initialCapital: number;
  file?: File | null;
}): Promise<OptimizeJobResponse | null> {
  const form = new FormData();
  form.append("symbol", params.symbol);
  form.append("initial_capital", String(params.initialCapital));
  if (params.file) form.append("file", params.file);

  try {
    const key = getOperatorToken();
    const res = await fetch(`${currentApiUrl}/optimize`, {
      method: "POST",
      headers: key ? { Authorization: `Bearer ${key}` } : {},
      body: form,
    });
    if (res.status === 401 || res.status === 403) {
      setAuthErrorStatus(res.status);
      return null;
    }
    if (!res.ok) return null;
    setAuthErrorStatus(null);
    return (await res.json()) as OptimizeJobResponse;
  } catch {
    return null;
  }
}

export async function fetchOptimizeStatus(jobId: string): Promise<OptimizeJobStatus | null> {
  return request<OptimizeJobStatus>(`/optimize/status/${encodeURIComponent(jobId)}`, undefined, 15000);
}

export async function applyOptimalSettings(
  payload: ApplySettingsPayload,
): Promise<ApplySettingsResponse | null> {
  const controller = new AbortController();
  const timer = typeof window !== "undefined" ? window.setTimeout(() => controller.abort(), 10000) : null;
  try {
    const key = getOperatorToken();
    const res = await fetch(`${currentApiUrl}/apply-optimal-settings`, {
      method: "POST",
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        ...(key ? { Authorization: `Bearer ${key}` } : {}),
      },
      body: JSON.stringify(payload),
    });
    if (res.status === 401 || res.status === 403) {
      setAuthErrorStatus(res.status);
      return { error: `Authentification requise (${res.status}).` };
    }
    const data = await res.json().catch(() => null);
    if (!res.ok) {
      const detail =
        (data && (data.detail || data.error || data.message)) ||
        `Erreur HTTP ${res.status}`;
      return { error: String(detail) };
    }
    setAuthErrorStatus(null);
    return data as ApplySettingsResponse;
  } catch {
    return null;
  } finally {
    if (timer !== null) window.clearTimeout(timer);
  }
}

// ────────────────────────────────────────────────────────────────────────────
// Backtest (upload CSV)
// ────────────────────────────────────────────────────────────────────────────

export async function runBacktest(params: {
  symbol: string;
  initialCapital: number;
  file?: File | null;
  timeframe?: string;
  numBars?: number;
}): Promise<BacktestReport | null> {
  const form = new FormData();
  form.append("symbol", params.symbol);
  form.append("initial_capital", String(params.initialCapital));
  if (params.timeframe) form.append("timeframe", params.timeframe);
  if (params.numBars) form.append("num_bars", String(params.numBars));
  if (params.file) form.append("file", params.file);

  try {
    const key = getOperatorToken();
    const res = await fetch(`${currentApiUrl}/backtest`, {
      method: "POST",
      headers: key ? { Authorization: `Bearer ${key}` } : {},
      body: form,
      signal: AbortSignal.timeout(60000),
    });
    if (res.status === 401 || res.status === 403) {
      setAuthErrorStatus(res.status);
      return null;
    }
    if (!res.ok) return null;
    setAuthErrorStatus(null);
    return (await res.json()) as BacktestReport;
  } catch {
    return null;
  }
}

// ────────────────────────────────────────────────────────────────────────────
// Analytique avancée — endpoints observabilité / temps réel
// ────────────────────────────────────────────────────────────────────────────

export async function fetchMlLatency(): Promise<MlLatencyPoint | null> {
  return request<MlLatencyPoint>("/ml-latency");
}

export async function fetchSystemHealth(): Promise<SystemHealth | null> {
  return request<SystemHealth>("/system-health");
}

export async function fetchMarketDepth(symbol = "EURUSD"): Promise<MarketDepthData | null> {
  return request<MarketDepthData>(`/market-depth?symbol=${encodeURIComponent(symbol)}`);
}

export async function fetchNewsEvents(): Promise<NewsEvent[]> {
  const data = await request<NewsEvent[]>("/news-events");
  return Array.isArray(data) ? data : [];
}

export async function fetchMacroNews(): Promise<import("@/types/trading").MacroNewsResponse | null> {
  return request<import("@/types/trading").MacroNewsResponse>("/macro/news");
}


export async function fetchMlStatus(): Promise<MlStatus | null> {
  return request<MlStatus>("/ml/status");
}

export async function fetchPredict(symbol = "EURUSD"): Promise<PredictResponse | null> {
  return request<PredictResponse>(`/predict?symbol=${encodeURIComponent(symbol)}`);
}

export async function fetchMarketOverview(): Promise<MarketOverviewEntry[]> {
  const data = await request<MarketOverviewEntry[]>("/market-overview");
  return Array.isArray(data) ? data : [];
}

export async function fetchBenchmarkCurve(
  timeframe = "1M",
  asset = "BASKET_TOP5",
): Promise<BenchmarkPoint[]> {
  const data = await request<BenchmarkPoint[]>(
    `/benchmark-curve?timeframe=${encodeURIComponent(timeframe)}&asset=${encodeURIComponent(asset)}`,
  );
  return Array.isArray(data) ? data : [];
}

export async function fetchClosedDeals(): Promise<import("@/types/trading").ClosedDeal[]> {
  const data = await request<import("@/types/trading").ClosedDeal[]>("/history");
  return Array.isArray(data) ? data : [];
}

export async function fetchHistory(symbol = "EURUSD", timeframe = "M15", bars = 200): Promise<HistoryBar[]> {
  const data = await request<any[]>(
    `/history?symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(timeframe)}&num_bars=${bars}`,
  );
  if (!Array.isArray(data)) return [];
  // Si le backend renvoie des deals au lieu de bougies, on ne crash pas
  if (data.length > 0 && "openPrice" in data[0] && !("close" in data[0])) {
    return [];
  }
  return data as HistoryBar[];
}

export async function retrainMlModel(): Promise<{ status?: string; error?: string } | null> {
  try {
    const key = getOperatorToken();
    const res = await fetch(`${currentApiUrl}/ml/retrain`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(key ? { Authorization: `Bearer ${key}` } : {}),
      },
    });
    if (res.status === 401 || res.status === 403) {
      setAuthErrorStatus(res.status);
      return null;
    }
    if (!res.ok) return null;
    setAuthErrorStatus(null);
    return (await res.json()) as { status?: string; error?: string };
  } catch {
    return null;
  }
}

/** Récupère l'historique MT5 /export-history (URL brute). */
export function exportHistoryUrl(symbol: string, timeframe = "M15", numBars = 50000): string {
  return `${currentApiUrl}/export-history?symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(timeframe)}&num_bars=${numBars}`;
}

/**
 * Extrait et télécharge le CSV historique MT5 via fetch authentifié (X-API-Key).
 * Retourne aussi un objet File prêt à être injecté directement dans Backtest Studio.
 */
export async function downloadHistoryCsv(params: {
  symbol: string;
  timeframe?: string;
  numBars?: number;
  triggerDownload?: boolean;
}): Promise<{ ok: boolean; file?: File; filename?: string; error?: string }> {
  const timeframe = params.timeframe ?? "M15";
  const numBars = params.numBars ?? 5000;
  const controller = new AbortController();
  const timer =
    typeof window !== "undefined" ? window.setTimeout(() => controller.abort(), 30000) : null;
  try {
    const key = getOperatorToken();
    const url = exportHistoryUrl(params.symbol, timeframe, numBars);
    const res = await fetch(url, {
      method: "GET",
      signal: controller.signal,
      headers: key ? { Authorization: `Bearer ${key}` } : {},
    });
    if (res.status === 401 || res.status === 403) {
      setAuthErrorStatus(res.status);
      return { ok: false, error: `Accès refusé (HTTP ${res.status}) — vérifiez votre clé X-API-Key.` };
    }
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try {
        const j = await res.json();
        detail = j?.detail || j?.error || detail;
      } catch {
        // ignore
      }
      return { ok: false, error: detail };
    }
    setAuthErrorStatus(null);
    const blob = await res.blob();
    const dispo = res.headers.get("Content-Disposition") || "";
    const match = dispo.match(/filename=([^;]+)/i);
    const filename = match
      ? match[1].replace(/["']/g, "").trim()
      : `${params.symbol}_${timeframe}_historical_data.csv`;

    if (params.triggerDownload !== false && typeof window !== "undefined") {
      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objUrl;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(objUrl);
    }

    const file = new File([blob], filename, { type: "text/csv" });
    return { ok: true, file, filename };
  } catch {
    return { ok: false, error: "Backend injoignable ou timeout lors de l'extraction MT5." };
  } finally {
    if (timer !== null) window.clearTimeout(timer);
  }
}

// ────────────────────────────────────────────────────────────────────────────
// Comptes Broker — gestion & connexion multi-comptes
// ────────────────────────────────────────────────────────────────────────────

/** Liste les comptes enregistrés (le mot de passe n'est jamais renvoyé). */
export async function fetchBrokerAccounts(): Promise<BrokerAccount[]> {
  const data = await request<BrokerAccount[]>("/brokers/accounts");
  return Array.isArray(data) ? data : [];
}

/**
 * Teste une connexion MT5 (server/login/password) auprès du backend.
 * Timeout client strict (3s) — le bouton ne tourne jamais indéfiniment.
 * Le mot de passe transite uniquement chiffré (TLS), jamais stocké côté frontend.
 */
export async function testBrokerConnection(params: {
  server: string;
  login: number;
  password: string;
}): Promise<BrokerTestResult | null> {
  return requestWithTimeout<BrokerTestResult>("/brokers/test-connection", params, 10000);
}

/** Enregistre un compte (persistance chiffrée côté backend), timeout client 10s. */
export async function connectBrokerAccount(params: {
  server: string;
  login: number;
  password: string;
  broker_name: string;
  account_type: "DEMO" | "REAL";
}): Promise<BrokerConnectResponse | null> {
  return requestWithTimeout<BrokerConnectResponse>("/brokers/connect", params, 10000);
}

/** Bascule le bot sur le compte donné (retourne le détail exact en cas de 403/409/503, avec retry court sur 409). */
export async function switchActiveBroker(accountId: number): Promise<BrokerSwitchResponse | null> {
  const controller = new AbortController();
  const timer =
    typeof window !== "undefined" ? window.setTimeout(() => controller.abort(), 90000) : null;
  try {
    const key = getOperatorToken();
    const maxAttempts = 3;
    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      const res = await fetch(`${currentApiUrl}/brokers/switch-active`, {
        method: "POST",
        signal: controller.signal,
        headers: {
          "Content-Type": "application/json",
          ...(key ? { Authorization: `Bearer ${key}` } : {}),
        },
        body: JSON.stringify({ account_id: accountId }),
      });
      if (res.status === 409 && attempt < maxAttempts - 1) {
        await new Promise((resolve) => setTimeout(resolve, 600));
        continue;
      }
      let payload: { success?: boolean; error?: string; detail?: string; account?: BrokerAccount } | null = null;
      try {
        payload = await res.json();
      } catch {
        payload = null;
      }
      if (res.status === 401) {
        setAuthErrorStatus(401);
        return { success: false, error: payload?.detail || "Clé API manquante ou invalide (HTTP 401)" };
      }
      if (!res.ok) {
        const detail = payload?.detail || payload?.error || `HTTP ${res.status}`;
        if (res.status === 403 && !detail.toLowerCase().includes("demo")) {
          setAuthErrorStatus(403);
        }
        return { success: false, error: detail };
      }
      setAuthErrorStatus(null);
      return (payload as BrokerSwitchResponse) ?? { success: false, error: "Réponse invalide du serveur" };
    }
    return { success: false, error: "Bascule broker interrompue après tentatives 409" };
  } catch {
    return null;
  } finally {
    if (timer !== null) window.clearTimeout(timer);
  }
}

/** Supprime un compte enregistré. */
export async function deleteBrokerAccount(accountId: number): Promise<{ success?: boolean; error?: string } | null> {
  return request<{ success?: boolean; error?: string }>(`/brokers/accounts/${accountId}`, {
    method: "DELETE",
  });
}

// ────────────────────────────────────────────────────────────────────────────
// Walk-Forward Optimization (WFO) — proposition en attente & approbation
// ────────────────────────────────────────────────────────────────────────────

export async function fetchWfoProposal(): Promise<import("@/types/trading").WfoProposalResponse | null> {
  return request<import("@/types/trading").WfoProposalResponse>("/wfo/proposal");
}

export async function approveWfoProposal(): Promise<{
  success?: boolean;
  proposal?: import("@/types/trading").WfoProposal;
  error?: string;
  detail?: string;
} | null> {
  return requestWithTimeout("/wfo/approve", {}, 15000);
}
