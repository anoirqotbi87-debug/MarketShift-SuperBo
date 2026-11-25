"use client";

import { useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  BarChart3,
  Bell,
  BookOpen,
  BrainCircuit,
  CheckCircle2,
  ChevronRight,
  GaugeCircle,
  Globe,
  HelpCircle,
  Layers,
  LineChart,
  Lock,
  Newspaper,
  Radio,
  Search,
  Server,
  Settings2,
  ShieldAlert,
  ShieldCheck,
  SquareTerminal,
  X,
  Zap,
} from "lucide-react";
import type { DashboardView } from "./Sidebar";

interface UserGuideProps {
  onNavigate?: (view: DashboardView) => void;
}

type GuideSection = "quickstart" | "modules" | "risk" | "faq";

interface ModuleDoc {
  id: DashboardView;
  title: string;
  icon: typeof Activity;
  desc: string;
  details: string[];
}

interface RiskRuleDoc {
  title: string;
  badge: string;
  borderClass: string;
  iconColorClass: string;
  icon: typeof ShieldAlert;
  body: string;
}

interface FaqDoc {
  q: string;
  r: string;
}

const MODULES_DOCS: ModuleDoc[] = [
  {
    id: "live",
    title: "1. Live Monitoring (Surveillance Temps Réel)",
    icon: Activity,
    desc: "Poste de pilotage temps réel : KPI financiers, Télémétrie IA centrée en pleine largeur et positions actives.",
    details: [
      "KpiGrid : Solde, Équité, Marge Libre, P&L Journalier en devise native (USC sur compte Cent, USD, EUR...), Win Rate et Expectancy.",
      "Télémétrie IA pleine largeur : Console centrale agrandie affichant le statut ML, le nombre de symboles suivis, les rejets pré-trade et les logs live filtrables (ALL / INFO / WARNING / ERROR).",
      "Positions Ouvertes : Suivi de chaque ticket actif avec SL, TP, P&L flottant en devise native et bouton de clôture rapide d'urgence.",
      "Header Status & Kill Switch : Voyants CONNECTÉ / DÉCONNECTÉ, badge MACRO LIBRE ou EMBARGO NEWS, menu Univers et bouton rouge KILL SWITCH.",
    ],
  },
  {
    id: "symbols",
    title: "2. Univers Symboles (Gestion de Portefeuille)",
    icon: Globe,
    desc: "Pilotez l'univers complet jusqu'à 21 actifs (Forex, Métaux, Énergie, Indices, Cryptos) avec persistance atomique.",
    details: [
      "Activation Instantanée : Activez ou mettez en pause chaque symbole en un clic ; les modifications s'appliquent en mémoire et sont écrites dans .env.",
      "Canonicalisation Broker : Résolution automatique des suffixes courtier (ex: EURUSD → EURUSDc, SILVER → XAGUSDc, US100 → USTECc sur Exness Cent).",
      "Filtres par Catégorie & Actions Groupées : Onglets Forex Majeurs, Crosses, Matières Premières, Indices et Cryptos.",
      "Indicateur d'Embargo Live : Tout symbole suspendu par une annonce économique majeure affiche son statut d'embargo en direct.",
    ],
  },
  {
    id: "analytics",
    title: "3. Analytics (Courbe d'Équité, Marché & Macro)",
    icon: LineChart,
    desc: "Vue analytique complète : courbe d'équité, vue marché, carnet d'ordres, calendrier macro avec compte à rebours et infra.",
    details: [
      "Courbe d'Équité & Benchmark (sous-vue Marché) : Graphiques 1J (1D), 1M (1M) et comparaison avec le panier de référence.",
      "Répartition & Carnet d'Ordres (DOM) : Concentration des lots par symbole et profondeur de marché Bid/Ask.",
      "Calendrier Macro & Compte à Rebours : Annonces High Impact ForexFactory avec fenêtre ±30 min et délai exact restant (remainingMinutes).",
      "Infra Monitor : Latence de routage p95, ping MT5, fill rate, débit requêtes et santé CPU/RAM.",
    ],
  },
  {
    id: "grid",
    title: "4. Grid Search (Optimiseur d'Hyperparamètres)",
    icon: GaugeCircle,
    desc: "Explorez des combinaisons de paramètres pour maximiser le ratio de Sharpe et la robustesse hors-échantillon.",
    details: [
      "Plages de recherche : Multiplicateurs ATR SL/TP, seuil de confiance ML, fraction Kelly et pondérations SMC/AMD.",
      "Fonctions objectifs : Maximisation du Ratio de Sharpe, Profit Factor ou Profit Net sous contrainte de drawdown.",
      "Heatmap interactive : Repérage visuel des zones stables (évite le sur-apprentissage sur un pic isolé).",
      "Application directe : Chargez les meilleurs paramètres retenus dans la configuration active du bot.",
    ],
  },
  {
    id: "backtest",
    title: "5. Backtest Studio (Simulation Historique & Export)",
    icon: BarChart3,
    desc: "Simulez vos stratégies directement depuis l'historique MT5 ou via CSV, avec modèle de coûts réaliste.",
    details: [
      "Backtest Direct MT5 : Lancez une simulation sans importer de fichier CSV grâce au connecteur historique MT5 intégré (POST /backtest).",
      "Export CSV Historique : Téléchargez vos deals MT5 clôturés (GET /export-history) pour audit externe ou journal de trading.",
      "Modèle de Coûts Réaliste : Intègre spread, slippage et commission par actif pour éviter les courbes artificiellement optimistes.",
      "Walk-Forward & Buy & Hold : Comparez la stratégie au marché passif avec métriques Sharpe, Max Drawdown et Profit Factor.",
    ],
  },
  {
    id: "ml",
    title: "6. ML Engine (Intelligence Artificielle & VETO)",
    icon: BrainCircuit,
    desc: "Supervise les modèles XGBoost / LSTM, la latence d'inférence C2 et le seuil de VETO (58%).",
    details: [
      "Validation Purged Walk-Forward : Entraînement sur +89 000 échantillons avec contrôle anti-fuite temporelle.",
      "Pool C2 Borné & Timeout 2.5s : Exécution asynchrone préchauffée (2 workers) pour ne jamais bloquer la boucle de trading.",
      "Prédiction Live : Testez l'inférence IA à la demande sur n'importe quel symbole (direction + % de confiance).",
      "Feature Importances & Hot-Reload : Visualisez les variables dominantes (RSI, ATR, EMA, structure) et ré-entraînez en arrière-plan.",
    ],
  },
  {
    id: "mt5",
    title: "7. MT5 & Comptes (Bridge & Multi-Courtiers)",
    icon: Radio,
    desc: "Vue unifiée de la passerelle MetaTrader 5, du compte actif et de la bascule multi-comptes.",
    details: [
      "Santé du Bridge MT5 : Statut IPC temps réel, serveur connecté (ex: Exness-MT5Real34), devise native (USC / USD) et logs horodatés [HH:MM:SS].",
      "Sécurité Mode Réel : Contrôle strict login/serveur et garde-fou ALLOW_REAL_TRADING pour les comptes Cent ou Réels.",
      "Gestion des Comptes en Attente : Le compte actif est isolé en tête de vue ; seuls les autres profils apparaissent dans la liste de bascule.",
      "Verrouillage en Cours d'Exécution : La bascule de compte est protégée tant que le moteur Engine tourne afin d'éviter toute coupure d'ordre.",
    ],
  },
  {
    id: "config",
    title: "8. Stratégies & Risque (Profils MTF, Kelly & Alertes)",
    icon: Settings2,
    desc: "Réglez les profils MTF, la gestion du risque, le dimensionnement Kelly et les alertes de prix.",
    details: [
      "4 Profils de Trading : Scalping M5, Day Trading M15, Institutional MTF (H1+M5 recommandé) et Swing H1 avec hot-reload atomique dans .env.",
      "Risk Metrics Panel : Suivi du Drawdown journalier, High Water Mark (HWM) et plafonds d'exposition.",
      "Kelly Sizer (25%) : Calcule automatiquement la taille de lot optimale selon votre Win Rate et R/R réalisés.",
      "Alertes de Prix : Définissez des seuils de surveillance personnalisés par actif.",
    ],
  },
  {
    id: "logs",
    title: "9. Terminal Logs (Journal d'Événements Complet)",
    icon: SquareTerminal,
    desc: "Console détaillée (jusqu'à 200 lignes) avec recherche textuelle et filtrage par sévérité.",
    details: [
      "Filtres par Niveau : ALL, INFO, WARNING, ERROR et DEBUG.",
      "Recherche Instantanée : Filtrez par symbole (XAUUSD, EURJPY), module (NewsFilter, MLPredictor, PreTradeValidator) ou numéro de ticket.",
      "Flux WebSocket Temps Réel : Chaque cycle, veto ML, embargo news (avec heure de reprise) et ajustement de trailing stop apparaît en direct.",
    ],
  },
  {
    id: "guide",
    title: "10. Mode Opératoire (Documentation & Dépannage)",
    icon: BookOpen,
    desc: "Documentation vivante de la plateforme avec recherche transverse et liens directs vers chaque module.",
    details: [
      "Recherche Multi-Sections : Tapez un mot-clé (ex: Kelly, USC, Telegram, corrélation, 401) pour filtrer instantanément toute la documentation.",
      "Navigation Directe : Chaque fiche module dispose d'un raccourci 'Ouvrir la vue' pour accéder immédiatement à l'écran concerné.",
    ],
  },
];

const RISK_RULES: RiskRuleDoc[] = [
  {
    title: "Règle M-01 : Stop Loss Obligatoire",
    badge: "BLOQUANT",
    borderClass: "border-l-rose-500",
    iconColorClass: "text-rose-400",
    icon: ShieldAlert,
    body: "Aucun ordre n'est transmis au courtier sans Stop Loss strictement > 0. En cas de SL manquant ou invalide, le PreTradeValidator rejette immédiatement l'ordre avant routage.",
  },
  {
    title: "Circuit Breaker & High Water Mark",
    badge: "PROTECTION COMPTE",
    borderClass: "border-l-amber-500",
    iconColorClass: "text-amber-400",
    icon: AlertTriangle,
    body: "Si la perte journalière atteint le seuil maximal configuré (5% par défaut), le Circuit Breaker coupe les positions actives et verrouille toute nouvelle entrée jusqu'au rollover de minuit.",
  },
  {
    title: "Règle M-02 : Embargo Macro (±30m) + Compte à Rebours",
    badge: "NEWS FILTER",
    borderClass: "border-l-rose-600",
    iconColorClass: "text-rose-400",
    icon: Newspaper,
    body: "Les entrées sont suspendues 30 minutes avant et 30 minutes après chaque annonce High Impact ForexFactory sur les devises concernées. Les logs indiquent désormais le délai restant et l'heure exacte de reprise (ex: reprise dans 12 min à 15:00).",
  },
  {
    title: "Verrou de Corrélation (5 Groupes) & Anti-Pyramiding",
    badge: "EXPOSITION",
    borderClass: "border-l-indigo-500",
    iconColorClass: "text-indigo-400",
    icon: Lock,
    body: "Le PreTradeValidator contrôle l'exposition sur 5 groupes corrélés (EUR, GBP, JPY, Métaux/Énergie, Indices/Crypto), interdit le pyramiding sur un même symbole, et applique une garde intra-cycle pour éviter les rafales simultanées.",
  },
  {
    title: "Filtre VETO Machine Learning (Seuil 58%)",
    badge: "IA GATEKEEPER",
    borderClass: "border-l-cyan-500",
    iconColorClass: "text-cyan-400",
    icon: BrainCircuit,
    body: "Tout signal technique (SMC / AMD / RSI+MACD / EMA) doit obtenir l'accord directionnel du modèle IA avec une confiance ≥ 58% (timeout 2.5s), sinon il est rejeté.",
  },
  {
    title: "Kelly Fractionnaire (25%) & Trailing Stop Élastique",
    badge: "SIZING & SORTIE",
    borderClass: "border-l-emerald-500",
    iconColorClass: "text-emerald-400",
    icon: CheckCircle2,
    body: "PositionSizer ajuste le lot via Kelly 25% selon votre historique réel. Le Trailing Stop Élastique s'active à 2.2 ATR (verrouillage +0.5 ATR / 75% TP, traîne 2.0 ATR) pour laisser respirer les gains sans sorties prématurées.",
  },
  {
    title: "Monitoring Telegram Temps Réel & Rapport Quant (4h)",
    badge: "SURVEILLANCE",
    borderClass: "border-l-sky-500",
    iconColorClass: "text-sky-400",
    icon: Bell,
    body: "En plus des alertes d'ouverture/clôture et du résumé de minuit, le bot envoie un rapport quantitatif toutes les 4h (TELEGRAM_QUANT_REPORT_INTERVAL_HOURS) : solde/équité en devise native (USC/USD), PnL jour, WR, R/R, Profit Factor, latence p95 et top rejets pré-trade.",
  },
  {
    title: "Sécurité API (X-API-Key) & Piste d'Audit HMAC",
    badge: "INTÉGRITÉ",
    borderClass: "border-l-zinc-500",
    iconColorClass: "text-zinc-300",
    icon: ShieldCheck,
    body: "Les endpoints sensibles et le WebSocket exigent la clé API_SECRET_KEY (X-API-Key). Les événements critiques sont chaînés par ancrage HMAC (logs/audit_anchor.hmac) pour garantir l'intégrité de l'historique.",
  },
];

const FAQ_ITEMS: FaqDoc[] = [
  {
    q: "Où est passée la courbe d'équité qui était dans l'onglet Live ?",
    r: "Elle a été déplacée en pleine largeur en haut de l'onglet Analytics (sous-vue Marché). Cela permet de centrer l'onglet Live sur la Télémétrie IA et les logs temps réel, beaucoup plus lisibles sans être comprimés sur une colonne étroite.",
  },
  {
    q: "Pourquoi les montants s'affichent-ils en USC sur un compte Exness Cent ?",
    r: "Le bot et le dashboard respectent la devise native renvoyée par MT5 (USC = US Cents sur Exness Real Cent, soit 100 USC = 1 USD). Ni l'interface ni les rapports Telegram n'affichent de '$' hardcodé sur un compte en cents.",
  },
  {
    q: "Comment savoir combien de temps dure un embargo 'EMBARGO NEWS' ?",
    r: "Chaque ligne d'embargo dans le Terminal Logs / Télémétrie IA indique maintenant directement le temps restant et l'heure locale de reprise (ex: 'reprise dans 12 min (à 15:00)'). Vous pouvez aussi voir toutes les annonces de la semaine dans Analytics > News.",
  },
  {
    q: "Comment fonctionne le rapport quantitatif Telegram toutes les 4 heures ?",
    r: "Il est actif par défaut toutes les 4h après le démarrage (sans spam immédiat au lancement). Vous pouvez changer la fréquence via TELEGRAM_QUANT_REPORT_INTERVAL_HOURS dans le fichier .env (ex: 2 pour 2h, ou 0 pour le désactiver).",
  },
  {
    q: "Pourquoi le bouton de bascule de compte broker est-il bloqué dans 'MT5 & Comptes' ?",
    r: "Par sécurité, le changement de compte actif à chaud est verrouillé tant que l'Engine de trading tourne, afin d'éviter toute désynchronisation d'ordres ouverts. Arrêtez d'abord le moteur, basculez de compte, puis relancez.",
  },
  {
    q: "Pourquoi le Dashboard affiche-t-il 'HTTP 401/403' ou 'DÉCONNECTÉ' ?",
    r: "Vérifiez que le backend Python tourne (lancer_app.bat sur le port 8000) et que l'URL + la clé X-API-Key renseignées dans le sélecteur de connexion (en haut à droite) correspondent exactement à API_SECRET_KEY dans votre fichier .env.",
  },
  {
    q: "Le bot tourne sans prendre de trade, est-ce normal ?",
    r: "Oui. Chaque opportunité doit passer 5 filtres successifs : 1) Signal technique + ADX suffisant, 2) Absence d'embargo news sur la devise, 3) Accord ML ≥ 58%, 4) Validation pré-trade (spread, SL obligatoire, limite de corrélation, plafond de 5 positions), 5) Sizing Kelly positif.",
  },
  {
    q: "Comment désactiver définitivement un symbole pour qu'il ne revienne pas au redémarrage ?",
    r: "Le toggle dans l'onglet 'Univers Symboles' ou 'Stratégies & Risque' met à jour .env de façon atomique. Vérifiez simplement la ligne TRADING_SYMBOLS dans votre fichier .env local si vous éditez manuellement votre configuration.",
  },
];

export default function UserGuide({ onNavigate }: UserGuideProps) {
  const [section, setSection] = useState<GuideSection>("quickstart");
  const [search, setSearch] = useState("");

  const sections = [
    { id: "quickstart" as const, label: "1. Démarrage & Pipeline", icon: Zap },
    { id: "modules" as const, label: "2. Guide des Modules (10 vues)", icon: Activity },
    { id: "risk" as const, label: "3. Sécurité & Risque", icon: ShieldCheck },
    { id: "faq" as const, label: "4. FAQ & Dépannage", icon: HelpCircle },
  ];

  const query = search.trim().toLowerCase();

  const searchResults = useMemo(() => {
    if (!query) return null;
    const modules = MODULES_DOCS.filter(
      (m) =>
        m.title.toLowerCase().includes(query) ||
        m.desc.toLowerCase().includes(query) ||
        m.details.some((d) => d.toLowerCase().includes(query))
    );
    const risks = RISK_RULES.filter(
      (r) =>
        r.title.toLowerCase().includes(query) ||
        r.badge.toLowerCase().includes(query) ||
        r.body.toLowerCase().includes(query)
    );
    const faqs = FAQ_ITEMS.filter(
      (f) => f.q.toLowerCase().includes(query) || f.r.toLowerCase().includes(query)
    );
    return { modules, risks, faqs, total: modules.length + risks.length + faqs.length };
  }, [query]);

  return (
    <div className="space-y-6 pb-12">
      {/* Bannière d'en-tête */}
      <div className="relative overflow-hidden rounded-2xl border border-cyan-800/40 bg-gradient-to-br from-zinc-900 via-zinc-950 to-cyan-950/30 p-6 shadow-2xl">
        <div className="flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
          <div>
            <div className="inline-flex items-center gap-2 rounded-full border border-cyan-500/30 bg-cyan-500/10 px-3 py-1 font-mono text-xs font-semibold text-cyan-300">
              <BookOpen className="h-3.5 w-3.5" />
              DOCUMENTATION OFFICIELLE V2.1
            </div>
            <h1 className="mt-3 text-2xl font-black tracking-tight text-white sm:text-3xl">
              Mode Opératoire du SuperBot
            </h1>
            <p className="mt-1 text-xs text-zinc-400 sm:text-sm">
              Exploitation temps réel, pipeline MTF + ML (seuil 58%), filtre macro avec compte à rebours, contrôle de corrélation et monitoring Telegram 4h.
            </p>
          </div>

          {/* Recherche rapide transverse */}
          <div className="relative w-full sm:w-80">
            <Search className="absolute left-3 top-2.5 h-4 w-4 text-zinc-500" />
            <input
              type="text"
              placeholder="Rechercher (ex: Kelly, USC, Telegram, 401...)"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="w-full rounded-xl border border-zinc-800 bg-zinc-900/90 pl-9 pr-8 py-2 text-xs text-zinc-200 placeholder-zinc-500 focus:border-cyan-600 focus:outline-none focus:ring-1 focus:ring-cyan-600"
            />
            {search && (
              <button
                type="button"
                onClick={() => setSearch("")}
                aria-label="Effacer la recherche"
                className="absolute right-2.5 top-2 rounded p-0.5 text-zinc-500 hover:bg-zinc-800 hover:text-zinc-200"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </div>

        {/* Navigation des sous-sections du guide */}
        {!searchResults && (
          <div className="mt-6 flex flex-wrap gap-2 border-t border-zinc-800/80 pt-4">
            {sections.map((s) => {
              const Icon = s.icon;
              const active = section === s.id;
              return (
                <button
                  key={s.id}
                  onClick={() => setSection(s.id)}
                  className={`inline-flex items-center gap-2 rounded-lg px-3 py-1.5 font-mono text-xs font-semibold transition ${
                    active
                      ? "bg-cyan-500 text-zinc-950 shadow-md shadow-cyan-500/20"
                      : "border border-zinc-800 bg-zinc-900/60 text-zinc-400 hover:bg-zinc-800 hover:text-zinc-200"
                  }`}
                >
                  <Icon className="h-3.5 w-3.5" />
                  {s.label}
                </button>
              );
            })}
          </div>
        )}
      </div>

      {/* RÉSULTATS DE RECHERCHE TRANSVERSE */}
      {searchResults && (
        <div className="space-y-4">
          <div className="flex items-center justify-between text-xs text-zinc-400">
            <span>
              <strong className="text-cyan-300">{searchResults.total}</strong> résultat(s) pour{" "}
              <code className="rounded bg-zinc-900 px-1.5 py-0.5 text-zinc-200">{search}</code>
            </span>
            <button
              type="button"
              onClick={() => setSearch("")}
              className="font-mono text-cyan-400 hover:underline"
            >
              Revenir aux onglets
            </button>
          </div>

          {searchResults.total === 0 && (
            <div className="card p-6 text-center text-xs text-zinc-500">
              Aucun élément correspondant. Essayez un autre mot-clé (ex: <code>Telegram</code>, <code>MT5</code>, <code>Kelly</code>, <code>embargo</code>).
            </div>
          )}

          {searchResults.modules.map((mod) => {
            const Icon = mod.icon;
            return (
              <div key={mod.id} className="card p-5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2.5">
                    <span className="rounded bg-cyan-500/10 px-2 py-0.5 font-mono text-[10px] font-bold text-cyan-300">
                      MODULE
                    </span>
                    <Icon className="h-4 w-4 text-cyan-400" />
                    <h3 className="text-sm font-bold text-zinc-100">{mod.title}</h3>
                  </div>
                  {onNavigate && (
                    <button
                      onClick={() => onNavigate(mod.id)}
                      className="inline-flex items-center gap-1 rounded-lg border border-zinc-800 bg-zinc-900 px-2.5 py-1 font-mono text-xs text-cyan-300 hover:border-cyan-700"
                    >
                      Ouvrir <ArrowRight className="h-3 w-3" />
                    </button>
                  )}
                </div>
                <p className="mt-1.5 text-xs text-zinc-400">{mod.desc}</p>
                <ul className="mt-3 space-y-1.5 text-xs text-zinc-300">
                  {mod.details.map((d, i) => (
                    <li key={i} className="flex items-start gap-2">
                      <ChevronRight className="mt-0.5 h-3.5 w-3.5 shrink-0 text-cyan-500" />
                      <span>{d}</span>
                    </li>
                  ))}
                </ul>
              </div>
            );
          })}

          {searchResults.risks.map((rule, i) => {
            const Icon = rule.icon;
            return (
              <div key={i} className={`card p-5 border-l-4 ${rule.borderClass}`}>
                <div className="flex items-center gap-2">
                  <span className="rounded bg-zinc-800 px-2 py-0.5 font-mono text-[10px] font-bold text-zinc-300">
                    SÉCURITÉ · {rule.badge}
                  </span>
                  <Icon className={`h-4 w-4 ${rule.iconColorClass}`} />
                  <h3 className="text-sm font-bold text-zinc-100">{rule.title}</h3>
                </div>
                <p className="mt-2 text-xs text-zinc-400 leading-relaxed">{rule.body}</p>
              </div>
            );
          })}

          {searchResults.faqs.map((item, i) => (
            <div key={i} className="card p-4">
              <div className="flex items-start gap-2 text-xs font-bold text-zinc-100 sm:text-sm">
                <HelpCircle className="mt-0.5 h-4 w-4 shrink-0 text-cyan-400" />
                <span>{item.q}</span>
              </div>
              <p className="mt-2 pl-6 text-xs text-zinc-400 leading-relaxed">{item.r}</p>
            </div>
          ))}
        </div>
      )}

      {/* SECTION 1 : DÉMARRAGE RAPIDE & PIPELINE */}
      {!searchResults && section === "quickstart" && (
        <div className="space-y-6">
          <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
            <div className="card p-5 border-l-4 border-l-cyan-500">
              <span className="font-mono text-xs font-bold text-cyan-400">ÉTAPE 1</span>
              <h3 className="mt-2 text-sm font-bold text-zinc-100">Ouvrir MetaTrader 5</h3>
              <p className="mt-1 text-xs text-zinc-400 leading-relaxed">
                Lancez votre terminal Exness ou XM (<code className="text-zinc-300">terminal64.exe</code>). Vérifiez que le compte cible est connecté avec &quot;Trading algorithmique autorisé&quot; actif.
              </p>
            </div>

            <div className="card p-5 border-l-4 border-l-violet-500">
              <span className="font-mono text-xs font-bold text-violet-400">ÉTAPE 2</span>
              <h3 className="mt-2 text-sm font-bold text-zinc-100">Démarrer le SuperBot</h3>
              <p className="mt-1 text-xs text-zinc-400 leading-relaxed">
                Exécutez <code className="text-zinc-300">.\lancer_app.bat</code> (après <code className="text-zinc-300">git pull origin master</code> pour récupérer les mises à jour). L&apos;API FastAPI démarre sur le port <code className="text-zinc-300">8000</code>.
              </p>
            </div>

            <div className="card p-5 border-l-4 border-l-emerald-500">
              <span className="font-mono text-xs font-bold text-emerald-400">ÉTAPE 3</span>
              <h3 className="mt-2 text-sm font-bold text-zinc-100">Connecter le Dashboard</h3>
              <p className="mt-1 text-xs text-zinc-400 leading-relaxed">
                Ouvrez le dashboard (local ou Vercel), renseignez l&apos;URL API et votre <code className="text-zinc-300">X-API-Key</code> dans le sélecteur de connexion, puis vérifiez les voyants <b>CONNECTÉ</b> et <b>MACRO LIBRE</b>.
              </p>
            </div>
          </div>

          {/* Pipeline d'un trade en 6 étapes */}
          <div className="card p-6">
            <h2 className="flex items-center gap-2 text-sm font-bold uppercase tracking-wider text-zinc-200">
              <Layers className="h-4 w-4 text-cyan-400" />
              Pipeline de Décision d&apos;un Ordre (6 Étapes)
            </h2>
            <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-6">
              {[
                { step: "1. Signal", desc: "SMC + AMD + RSI/MACD + EMA Cross en MTF (H1 + M5)." },
                { step: "2. Volatilité", desc: "Rejet automatique des marchés atones (ADX < 18)." },
                { step: "3. Macro", desc: "Vérification embargo ForexFactory (±30 min)." },
                { step: "4. Veto ML", desc: "Accord IA XGBoost/LSTM requis à ≥ 58% (timeout 2.5s)." },
                { step: "5. Pré-Trade", desc: "SL obligatoire, spread max, 5 groupes de corrélation, max 5 positions." },
                { step: "6. Exécution", desc: "Sizing Kelly 25%, routage MT5 & Trailing Stop Élastique (2s)." },
              ].map((item) => (
                <div key={item.step} className="rounded-xl border border-zinc-800/80 bg-zinc-900/50 p-3">
                  <div className="font-mono text-xs font-bold text-cyan-400">{item.step}</div>
                  <p className="mt-1 text-[11px] leading-relaxed text-zinc-400">{item.desc}</p>
                </div>
              ))}
            </div>
          </div>

          <div className="card p-6">
            <h2 className="flex items-center gap-2 text-sm font-bold uppercase tracking-wider text-zinc-200">
              <Server className="h-4 w-4 text-cyan-400" />
              Architecture Système
            </h2>
            <div className="mt-4 grid grid-cols-1 gap-6 lg:grid-cols-2">
              <div className="rounded-xl border border-zinc-800/80 bg-zinc-900/50 p-4">
                <h4 className="font-mono text-xs font-bold uppercase text-emerald-400">
                  Moteur Backend (Python Asyncio / Machine Locale ou VPS)
                </h4>
                <ul className="mt-3 space-y-2 text-xs text-zinc-400">
                  <li className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-400" />
                    <span><b>Boucle Multi-Actifs :</b> Analyse jusqu&apos;à 21 symboles configurables dans <code>TRADING_SYMBOLS</code> avec canonicalisation automatique des suffixes courtier.</span>
                  </li>
                  <li className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-400" />
                    <span><b>Trailing Stop Worker (2s) :</b> Suit chaque position toutes les 2 secondes et sécurise les gains à partir de 2.2 ATR.</span>
                  </li>
                  <li className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-400" />
                    <span><b>Surveillance Telegram Automatique :</b> Notifications d&apos;ordres, résumé de minuit et rapport quantitatif complet toutes les 4 heures.</span>
                  </li>
                  <li className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-emerald-400" />
                    <span><b>ML Pool Borné C2 :</b> 2 workers préchauffés (~90 000 échantillons, précision ~63.9%, timeout 2.5s) sans bloquer la boucle asyncio.</span>
                  </li>
                </ul>
              </div>

              <div className="rounded-xl border border-zinc-800/80 bg-zinc-900/50 p-4">
                <h4 className="font-mono text-xs font-bold uppercase text-cyan-400">
                  Interface Dashboard (Next.js / Vercel ou Local)
                </h4>
                <ul className="mt-3 space-y-2 text-xs text-zinc-400">
                  <li className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-cyan-400" />
                    <span><b>Live Monitoring Centré Logs :</b> Télémétrie IA pleine largeur pour une lecture directe des décisions, vetos ML et comptes à rebours macro.</span>
                  </li>
                  <li className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-cyan-400" />
                    <span><b>Analytics &amp; Courbe d&apos;Équité :</b> Courbes 1D/1M, benchmark, répartition des lots, carnet d&apos;ordres et calendrier ForexFactory.</span>
                  </li>
                  <li className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-cyan-400" />
                    <span><b>MT5 &amp; Comptes Unifiés :</b> Diagnostic IPC, devise native (USC/USD) et bascule multi-comptes sécurisée.</span>
                  </li>
                  <li className="flex items-start gap-2">
                    <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-cyan-400" />
                    <span><b>Authentification X-API-Key :</b> Handshake WebSocket et appels REST protégés avec gestion explicite des erreurs 401/403.</span>
                  </li>
                </ul>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* SECTION 2 : GUIDE DÉTAILLÉ DES 10 MODULES */}
      {!searchResults && section === "modules" && (
        <div className="space-y-4">
          {MODULES_DOCS.map((mod) => {
            const Icon = mod.icon;
            return (
              <div key={mod.id} className="card p-5 transition hover:border-zinc-700">
                <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
                  <div className="flex items-center gap-3">
                    <div className="rounded-xl bg-cyan-500/10 p-2 text-cyan-400">
                      <Icon className="h-5 w-5" />
                    </div>
                    <div>
                      <h3 className="text-sm font-bold text-zinc-100">{mod.title}</h3>
                      <p className="text-xs text-zinc-400">{mod.desc}</p>
                    </div>
                  </div>
                  {onNavigate && (
                    <button
                      onClick={() => onNavigate(mod.id)}
                      className="inline-flex items-center gap-1.5 self-start rounded-lg border border-zinc-800 bg-zinc-900 px-3 py-1.5 font-mono text-xs text-cyan-300 transition hover:bg-cyan-500/10 hover:border-cyan-700 sm:self-auto"
                    >
                      Ouvrir la vue
                      <ArrowRight className="h-3.5 w-3.5" />
                    </button>
                  )}
                </div>

                <ul className="mt-4 grid grid-cols-1 gap-2 border-t border-zinc-800/60 pt-3 text-xs text-zinc-300 sm:grid-cols-2">
                  {mod.details.map((d, i) => (
                    <li key={i} className="flex items-start gap-2">
                      <ChevronRight className="mt-0.5 h-3.5 w-3.5 shrink-0 text-cyan-500" />
                      <span>{d}</span>
                    </li>
                  ))}
                </ul>
              </div>
            );
          })}
        </div>
      )}

      {/* SECTION 3 : SÉCURITÉ & RISQUE */}
      {!searchResults && section === "risk" && (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          {RISK_RULES.map((rule, i) => {
            const Icon = rule.icon;
            return (
              <div key={i} className={`card p-5 border-l-4 ${rule.borderClass}`}>
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <Icon className={`h-5 w-5 ${rule.iconColorClass}`} />
                    <h3 className="text-sm font-bold text-zinc-100">{rule.title}</h3>
                  </div>
                  <span className="rounded bg-zinc-800/80 px-2 py-0.5 font-mono text-[10px] font-bold text-zinc-300">
                    {rule.badge}
                  </span>
                </div>
                <p className="mt-2 text-xs text-zinc-400 leading-relaxed">{rule.body}</p>
              </div>
            );
          })}
        </div>
      )}

      {/* SECTION 4 : FAQ & DÉPANNAGE */}
      {!searchResults && section === "faq" && (
        <div className="space-y-4">
          {FAQ_ITEMS.map((item, i) => (
            <div key={i} className="card p-4">
              <h4 className="flex items-start gap-2 text-xs font-bold text-zinc-100 sm:text-sm">
                <HelpCircle className="mt-0.5 h-4 w-4 shrink-0 text-cyan-400" />
                <span>{item.q}</span>
              </h4>
              <p className="mt-2 text-xs text-zinc-400 leading-relaxed pl-6">{item.r}</p>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
