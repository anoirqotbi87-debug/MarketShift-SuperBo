"use client";

import { memo, useEffect, useRef, useState, type FormEvent } from "react";
import { Globe, Wifi, WifiOff } from "lucide-react";
import { DEFAULT_PROFILES, getConnection, notifyAuthError, setConnection, signInOperator, signOutOperator } from "@/lib/api";

interface ConnectionSwitcherProps {
  connected: boolean;
  onReconnect: () => void;
}

const ConnectionSwitcher = memo(function ConnectionSwitcher({ connected, onReconnect }: ConnectionSwitcherProps) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [profile, setProfile] = useState(DEFAULT_PROFILES[0]);
  const [role, setRole] = useState<"viewer" | "operator" | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");

  useEffect(() => setProfile(getConnection()), []);

  async function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    setBusy(true);
    setMessage("");
    try {
      setRole(await signInOperator(String(values.get("username")), String(values.get("password"))));
      notifyAuthError(null);
      window.dispatchEvent(new Event("marketshift:connection-changed"));
      onReconnect();
    } catch (error) {
      setMessage(error instanceof Error && !(error instanceof TypeError) ? error.message : "Serveur injoignable. Vérifiez la connexion API.");
    } finally {
      form.reset();
      setBusy(false);
    }
  }

  async function disconnect() {
    setBusy(true);
    const revocation = signOutOperator();
    onReconnect();
    try {
      await revocation;
      window.location.reload();
    } catch {
      setRole(null);
      setMessage("Session effacée dans ce navigateur, mais révocation serveur non confirmée.");
      setBusy(false);
    }
  }

  return (
    <div className="relative">
      <button
        type="button"
        onClick={() => dialog.current?.showModal()}
        aria-haspopup="dialog"
        className={`inline-flex items-center gap-2 rounded-lg border px-3 py-1.5 text-xs font-medium transition ${
          connected
            ? "border-emerald-800 bg-emerald-500/10 text-emerald-400 hover:bg-emerald-500/20"
            : "border-zinc-700 bg-zinc-800/60 text-zinc-400 hover:bg-zinc-800"
        }`}
        title="Gérer la connexion hybride"
      >
        {connected ? <Wifi className="h-3.5 w-3.5" /> : <WifiOff className="h-3.5 w-3.5" />}
        <Globe className="h-3.5 w-3.5 opacity-60" />
        <span className="hidden max-w-40 truncate sm:inline">{profile.label}</span>
      </button>
      <dialog ref={dialog} aria-labelledby="operator-title" className="fixed inset-0 m-auto w-[min(26rem,calc(100%-2rem))] rounded-xl border border-zinc-700 bg-zinc-950 p-5 text-zinc-100 shadow-2xl backdrop:bg-black/60">
        <div className="mb-4 flex items-center justify-between gap-3">
          <h2 id="operator-title" className="text-base font-semibold">Connexion opérateur</h2>
          <button type="button" onClick={() => dialog.current?.close()} className="rounded px-2 py-1 text-sm text-zinc-300 hover:bg-zinc-800">Fermer</button>
        </div>
        {DEFAULT_PROFILES.length > 1 && (
          <label className="mb-4 flex flex-col gap-1.5 text-sm text-zinc-300">
            Serveur
            <select value={profile.apiUrl} disabled={busy || role !== null} onChange={(event) => {
              const nextProfile = DEFAULT_PROFILES.find((item) => item.apiUrl === event.target.value);
              if (nextProfile) {
                setConnection(nextProfile);
                window.location.reload();
              }
            }} className="rounded-md border border-zinc-700 bg-zinc-900 p-2 text-zinc-100">
              {DEFAULT_PROFILES.map((item) => <option key={item.apiUrl} value={item.apiUrl}>{item.label}</option>)}
            </select>
          </label>
        )}
        {role ? (
          <div className="flex flex-col gap-3">
            <p role="status" className="text-sm">Session active · {role === "viewer" ? "Lecture seule" : "Opérateur"}</p>
            <button type="button" onClick={disconnect} disabled={busy} className="rounded-md border border-zinc-700 px-3 py-2 text-sm hover:bg-zinc-800">Se déconnecter</button>
          </div>
        ) : (
          <form onSubmit={connect} className="flex flex-col gap-3">
            <label className="flex flex-col gap-1 text-sm text-zinc-300">
              Identifiant
              <input name="username" autoComplete="username" required maxLength={128} className="rounded-md border border-zinc-700 bg-zinc-900 p-2 text-zinc-100" />
            </label>
            <label className="flex flex-col gap-1 text-sm text-zinc-300">
              Mot de passe
              <input name="password" type="password" autoComplete="current-password" required maxLength={256} className="rounded-md border border-zinc-700 bg-zinc-900 p-2 text-zinc-100" />
            </label>
            <button disabled={busy} type="submit" className="rounded-md bg-cyan-300 px-3 py-2 text-sm font-semibold text-zinc-950 hover:bg-cyan-200 disabled:opacity-60">{busy ? "Connexion…" : "Se connecter"}</button>
          </form>
        )}
        {message && <p role="alert" className="mt-3 text-sm text-rose-300">{message}</p>}
      </dialog>
    </div>
  );
});

export default ConnectionSwitcher;
