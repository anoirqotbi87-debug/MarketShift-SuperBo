#!/bin/bash
set -euo pipefail

echo "===================================================="
echo "🚀 MARKETSHIFT SUPERBOT - DÉPLOIEMENT DOCKER LINUX"
echo "===================================================="

# 1. Vérification de Docker et Docker Compose (v2 ou legacy)
if ! command -v docker &> /dev/null; then
    echo "[!] Docker n'est pas installé. Installation en cours..."
    curl -fsSL https://get.docker.com -o get-docker.sh
    sudo sh get-docker.sh
    sudo usermod -aG docker "$USER"
    rm -f get-docker.sh
    echo "[+] Docker installé. Reconnectez-vous si nécessaire pour le groupe docker."
fi

if docker compose version &> /dev/null; then
    COMPOSE_CMD="docker compose"
elif command -v docker-compose &> /dev/null; then
    COMPOSE_CMD="docker-compose"
else
    echo "[!] Docker Compose introuvable. Installez le plugin docker-compose-plugin."
    exit 1
fi

# 2. Vérification du fichier .env (mode MetaApi Cloud ou tunnel local, sans terminal MT5 local)
if [ ! -f ".env" ]; then
    echo "[!] Fichier .env introuvable à la racine du projet."
    echo "⚠️ Créez .env (ex. depuis .env.example) avec BROKER_MODE=metaapi et API_SECRET_KEY."
    exit 1
fi

# 3. Build et démarrage des conteneurs (bind strict sur 127.0.0.1 défini dans docker-compose.yml)
echo "[+] Build des conteneurs Docker (Backend & Dashboard)..."
$COMPOSE_CMD build

echo "[+] Démarrage de MarketShift SuperBot..."
$COMPOSE_CMD up -d

echo "===================================================="
echo "✅ DÉPLOIEMENT TERMINÉ !"
echo "🔒 Services liés localement sur loopback (docker-compose.yml) :"
echo "   • Backend API : http://127.0.0.1:8000"
echo "   • Dashboard   : http://127.0.0.1:3000"
echo "🌐 Accès distant recommandé : tunnel Cloudflare (cloudflared) ou tunnel SSH"
echo "   Ex. : cloudflared tunnel --url http://127.0.0.1:8000"
echo "📡 Logs Backend : $COMPOSE_CMD logs -f marketshift-backend"
echo "===================================================="
