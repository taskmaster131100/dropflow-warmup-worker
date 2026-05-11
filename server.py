"""
server.py — Servidor HTTP do worker Social Warmup.

Endpoints:
  POST /connect      — faz login no Instagram e salva sessão (nunca persiste senha)
  POST /disconnect   — remove sessão da campanha
  GET  /health       — healthcheck

Variáveis de ambiente:
  SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, SOCIAL_TOKEN_ENCRYPTION_KEY
  WORKER_SECRET      — chave de acesso entre Next.js e este servidor
  RUN_DAEMON=true    — inicia o daemon de warmup em thread paralela
  PORT               — porta HTTP (padrão: 5001)
"""
import os
import logging
import threading
from flask import Flask, request, jsonify
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("warmup.server")

app = Flask(__name__)

# Chave de acesso interna — o Next.js envia no header Authorization
WORKER_SECRET = os.environ.get("WORKER_SECRET", "")


def _check_auth() -> bool:
    if not WORKER_SECRET:
        return True  # sem secret configurado, aceita tudo (desenvolvimento)
    auth = request.headers.get("Authorization", "")
    return auth == f"Bearer {WORKER_SECRET}"


# ── /health ────────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return jsonify({"ok": True})


# ── /connect ───────────────────────────────────────────────────────────────────

@app.post("/connect")
def connect():
    """
    Recebe { campaign_id, ig_username, ig_password }.
    Faz login no Instagram, salva APENAS a sessão no banco.
    A senha é descartada — nunca vai ao banco.
    """
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    body       = request.get_json(silent=True) or {}
    campaign_id = body.get("campaign_id")
    ig_username = body.get("ig_username", "").strip()
    ig_password = body.get("ig_password", "")

    if not campaign_id or not ig_username or not ig_password:
        return jsonify({"error": "campaign_id, ig_username e ig_password são obrigatórios"}), 400

    logger.info("Tentando conectar @%s para campanha %s", ig_username, campaign_id)

    # Importa aqui para não bloquear o startup
    from instagrapi import Client
    from instagrapi.exceptions import (
        BadPassword, TwoFactorRequired, ChallengeRequired,
        LoginRequired, ClientError,
    )
    import supabase_client as db

    cl = Client()
    cl.delay_range = [1, 3]

    try:
        cl.login(ig_username, ig_password)

    except BadPassword:
        logger.warning("Senha incorreta para @%s", ig_username)
        return jsonify({"error": "Senha incorreta. Verifique e tente novamente."}), 400

    except TwoFactorRequired:
        logger.warning("2FA necessário para @%s", ig_username)
        return jsonify({
            "error":         "two_factor_required",
            "message":       "Verificação em duas etapas ativada. Desative temporariamente no app do Instagram e tente novamente.",
        }), 400

    except ChallengeRequired:
        logger.warning("Challenge necessário para @%s", ig_username)
        return jsonify({
            "error":   "challenge_required",
            "message": "O Instagram pediu verificação de segurança. Abra o app do Instagram, confirme que foi você e tente novamente.",
        }), 400

    except Exception as e:
        err = str(e)
        logger.error("Falha no login de @%s: %s", ig_username, err)

        if "blacklist" in err.lower() or "ip" in err.lower():
            return jsonify({
                "error":   "ip_blocked",
                "message": "IP bloqueado pelo Instagram. O servidor precisa de um IP residencial.",
            }), 400

        if "facebook" in err.lower():
            return jsonify({
                "error":   "facebook_linked",
                "message": "Esta conta usa login pelo Facebook. Use o email e senha do Facebook.",
            }), 400

        return jsonify({"error": f"Falha no login: {err}"}), 400

    # ── Login bem-sucedido — salva APENAS a sessão, descarta senha ─────────────
    session = cl.get_settings()
    user_id = str(session.get("user_id", ""))

    try:
        db.update_campaign(campaign_id, {
            "ig_session":    session,
            "ig_username":   ig_username,
            "status":        "active",
        })
        logger.info("Sessão salva para @%s (user_id=%s)", ig_username, user_id)
    except Exception as e:
        logger.error("Erro ao salvar sessão: %s", e)
        return jsonify({"error": "Login ok mas falha ao salvar sessão. Tente novamente."}), 500

    # Senha nunca chegou ao banco — descartada aqui no escopo local
    ig_password = None  # noqa: F841 — explicitamente descartada

    return jsonify({
        "ok":       True,
        "username": ig_username,
        "user_id":  user_id,
        "message":  f"Instagram @{ig_username} conectado com sucesso!",
    })


# ── /disconnect ────────────────────────────────────────────────────────────────

@app.post("/disconnect")
def disconnect():
    """Remove a sessão da campanha sem deletar a campanha."""
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    body        = request.get_json(silent=True) or {}
    campaign_id = body.get("campaign_id")
    if not campaign_id:
        return jsonify({"error": "campaign_id obrigatório"}), 400

    import supabase_client as db
    db.update_campaign(campaign_id, {"ig_session": None, "status": "paused"})
    logger.info("Sessão removida da campanha %s", campaign_id)
    return jsonify({"ok": True})


def _start_daemon():
    """Inicia o loop de warmup em thread background."""
    import time, random
    import supabase_client as db
    from warmup_engine import run_campaign_tick

    enc_key = os.environ.get("SOCIAL_TOKEN_ENCRYPTION_KEY", "")
    logger.info("Daemon de warmup iniciado")

    while True:
        try:
            campaigns = db.get_active_campaigns()
            for campaign in campaigns:
                try:
                    result = run_campaign_tick(campaign, enc_key)
                    logger.info("Campanha %s: %d ações", campaign["id"][:8], result.get("actions_done", 0))
                except Exception as e:
                    logger.error("Erro no tick da campanha %s: %s", campaign["id"][:8], e)
        except Exception as e:
            logger.error("Erro ao buscar campanhas: %s", e)

        # Intervalo entre ciclos: 4–9 minutos
        sleep = random.uniform(4 * 60, 9 * 60)
        logger.info("Próximo ciclo em %.0f minutos", sleep / 60)
        time.sleep(sleep)


# Inicia daemon automaticamente se configurado
if os.environ.get("RUN_DAEMON", "").lower() == "true":
    t = threading.Thread(target=_start_daemon, daemon=True, name="warmup-daemon")
    t.start()
    logger.info("Thread do daemon iniciada")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5001))
    logger.info("Worker server iniciando na porta %d", port)
    app.run(host="0.0.0.0", port=port, debug=False)
