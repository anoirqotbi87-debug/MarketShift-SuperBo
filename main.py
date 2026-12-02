import os
import sys
import multiprocessing
import uvicorn
import logging

# Force UTF-8 encoding for Windows terminals to prevent emoji crashes
try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except AttributeError:
    pass

logging.basicConfig(
    level=logging.DEBUG, 
    format='%(asctime)s - %(levelname)s - %(message)s',
    force=True,
    handlers=[
        logging.FileHandler("marketshift.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout)
    ]
)

# Empêcher les bibliothèques HTTP de journaliser les URLs complètes (ex: token Telegram en DEBUG)
for _noisy_logger in ("urllib3", "requests", "httpx", "httpcore"):
    logging.getLogger(_noisy_logger).setLevel(logging.WARNING)

from infrastructure.config import Config
from application.engine import Engine
from api.server import app, init_api
from infrastructure.database import engine, Base, SessionLocal

# Création des tables de la base de données
Base.metadata.create_all(bind=engine)

# La configuration de logging a été déplacée au début du fichier.

def _sync_active_broker_from_db():
    """Charge le compte broker marqué actif en base SQLite au démarrage."""
    db = SessionLocal()
    try:
        from infrastructure.models import BrokerAccount
        from infrastructure.credential_vault import decrypt_secret
        active_acc = db.query(BrokerAccount).filter(BrokerAccount.is_active.is_(True)).first()
        if active_acc is not None:
            pwd = decrypt_secret(active_acc.password_encrypted)
            if pwd:
                Config.apply_broker_credentials(
                    active_acc.broker_name,
                    int(active_acc.login or 0),
                    pwd,
                    str(active_acc.server or "").strip(),
                )
                logging.info(
                    f"[Startup] Compte actif chargé depuis la base: {active_acc.broker_name} "
                    f"#{active_acc.login} ({active_acc.server})"
                )
    except Exception as exc:
        logging.warning(f"[Startup] Chargement compte actif SQLite ignoré: {exc}")
    finally:
        db.close()


def main():
    logging.info(f"=== Démarrage MarketShift SuperBot V2.0 ({Config.ENVIRONMENT}) ===")
    _sync_active_broker_from_db()
    
    # Routeur Multi-Courtiers / Connecteur selon BROKER_MODE
    from infrastructure.broker_router import create_connector_from_config
    router = create_connector_from_config(Config)

    print("Step 2: DB Session"); sys.stdout.flush()
    db_session = SessionLocal()
    engine = Engine(router, db_session=db_session)
    
    print("Step 3: init_api"); sys.stdout.flush()
    # Injection de l'engine dans l'API
    init_api(engine)
    
    print("Step 4: engine.start()"); sys.stdout.flush()
    # Démarrage de l'engine (Thread)
    engine.start()
    
    print("Step 5: Surveillance"); sys.stdout.flush()
    # Démarrage de l'Agent de Surveillance Institutionnel
    from monitoring.surveillance_agent import SurveillanceAgent
    surveillance = SurveillanceAgent(engine)
    surveillance.start()

    tg_bot = None
    if Config.is_telegram_enabled and getattr(Config, "TELEGRAM_BOT_INTERACTIVE", True):
        try:
            from api import server as api_server
            from infrastructure.telegram_bot import TelegramBotController
            mem_handler = getattr(api_server, "_memory_handler", None)
            tg_bot = TelegramBotController(
                engine=engine,
                surveillance=surveillance,
                log_buffer_provider=mem_handler.get_logs if mem_handler is not None else None,
            )
            tg_bot.start()
        except Exception as tg_exc:
            logging.warning(f"[Startup] Démarrage bot Telegram interactif ignoré : {tg_exc}")
    
    print("Step 6: Uvicorn"); sys.stdout.flush()
    # Démarrage serveur API (Bloquant)
    api_host = os.getenv("API_HOST", "127.0.0.1")
    api_port = int(os.getenv("API_PORT", "8000"))
    logging.info(f"Démarrage du serveur API sur http://{api_host}:{api_port}")
    try:
        uvicorn.run(app, host=api_host, port=api_port, log_level="info")
    finally:
        if tg_bot is not None:
            try:
                tg_bot.stop(timeout=3.0)
            except Exception:
                pass

if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    main()
