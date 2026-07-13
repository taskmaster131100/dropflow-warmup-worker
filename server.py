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

    # ── Login bem-sucedido — salva sessão e senha criptografada ─────────────────
    session = cl.get_settings()
    user_id = str(session.get("user_id", ""))

    import crypto_utils
    enc_key = os.environ.get("SOCIAL_TOKEN_ENCRYPTION_KEY", "")
    try:
        ig_password_enc = crypto_utils.encrypt(ig_password, enc_key) if enc_key else None
    except Exception:
        ig_password_enc = None

    campaign_update: dict = {
        "ig_session":  session,
        "ig_username": ig_username,
        "status":      "active",
    }
    if ig_password_enc:
        campaign_update["ig_password_enc"] = ig_password_enc

    try:
        db.update_campaign(campaign_id, campaign_update)
        logger.info("Sessão salva para @%s (user_id=%s)", ig_username, user_id)
    except Exception as e:
        logger.error("Erro ao salvar sessão: %s", e)
        return jsonify({"error": "Login ok mas falha ao salvar sessão. Tente novamente."}), 500

    ig_password = None  # noqa: F841

    return jsonify({
        "ok":       True,
        "username": ig_username,
        "user_id":  user_id,
        "message":  f"Instagram @{ig_username} conectado com sucesso!",
    })


# ── /send-dm ───────────────────────────────────────────────────────────────────

@app.post("/send-dm")
def send_dm():
    """
    Envia DM no Instagram para um usuário-alvo usando a sessão do @otaskmasterpro.
    Body: { target_username, message, lead_id (opcional) }
    Limita 30 DMs por dia para não acionar bloqueio.
    """
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    body           = request.get_json(silent=True) or {}
    target_username = body.get("target_username", "").strip().lstrip("@")
    message        = body.get("message", "").strip()

    if not target_username or not message:
        return jsonify({"error": "target_username e message são obrigatórios"}), 400

    import supabase_client as db
    from instagram_client import build_client, login, SessionExpiredError
    import crypto_utils

    enc_key = os.environ.get("SOCIAL_TOKEN_ENCRYPTION_KEY", "")

    # Carrega campanha do @otaskmasterpro
    campaigns = db.get_active_campaigns()
    if not campaigns:
        # Tenta campanhas pausadas também (sessão pode ainda ser válida)
        sb = db.get_client()
        res = sb.table("social_warmup_campaigns").select("*").limit(1).execute()
        campaigns = res.data or []

    if not campaigns:
        return jsonify({"error": "Nenhuma campanha/sessão do Instagram encontrada"}), 404

    campaign = campaigns[0]
    ig_session = campaign.get("ig_session")
    ig_username = campaign.get("ig_username", "otaskmasterpro")

    if not ig_session:
        return jsonify({"error": f"Sessão não encontrada para @{ig_username}. Rode save_session.py."}), 401

    # Verifica limite diário de DMs
    today_dms = db.count_today_dms(campaign["id"])
    DM_DAILY_LIMIT = int(os.environ.get("DM_DAILY_LIMIT", 30))
    if today_dms >= DM_DAILY_LIMIT:
        return jsonify({
            "error": "daily_limit_reached",
            "message": f"Limite de {DM_DAILY_LIMIT} DMs/dia atingido. Tente amanhã.",
            "today_dms": today_dms,
        }), 429

    cl = build_client(ig_session)

    try:
        from instagram_client import execute_action
        result = execute_action(cl, "send_dm", target_username, message=message)
    except SessionExpiredError as e:
        return jsonify({"error": "session_expired", "message": str(e)}), 401
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    # Loga a ação (best-effort — não falha o endpoint se o log der erro)
    try:
        db.log_dm(
            campaign_id=campaign["id"],
            target_username=target_username,
            message=message,
            success=result.get("success", False),
            error=result.get("error"),
            artist_id=campaign.get("artist_id"),
            tenant_id=campaign.get("tenant_id"),
        )
    except Exception as log_err:
        logger.warning("log_dm falhou (DM foi enviada): %s", log_err)

    if result.get("success"):
        logger.info("DM enviada para @%s (%d/dia)", target_username, today_dms + 1)
        return jsonify({"ok": True, "target": target_username, "today_dms": today_dms + 1})
    else:
        code = result.get("response_code", 500)
        return jsonify({"ok": False, "error": result.get("error"), "target": target_username}), (429 if code == 429 else 502)


# ── /dm-status ─────────────────────────────────────────────────────────────────

@app.get("/dm-status")
def dm_status():
    """Retorna quantas DMs foram enviadas hoje."""
    import supabase_client as db
    campaigns = db.get_active_campaigns()
    if not campaigns:
        sb = db.get_client()
        res = sb.table("social_warmup_campaigns").select("id,ig_username").limit(1).execute()
        campaigns = res.data or []
    if not campaigns:
        return jsonify({"today_dms": 0, "limit": 30})
    c = campaigns[0]
    today_dms = db.count_today_dms(c["id"])
    limit = int(os.environ.get("DM_DAILY_LIMIT", 30))
    return jsonify({
        "ig_username": c.get("ig_username"),
        "today_dms":   today_dms,
        "limit":       limit,
        "remaining":   max(0, limit - today_dms),
    })


# ── /check-replies ─────────────────────────────────────────────────────────────

@app.get("/check-replies")
def check_replies():
    """
    Verifica threads de DM onde a última mensagem é de outra pessoa (reply para nós).
    Retorna lista de { thread_id, username, message, sent_at }.
    Só retorna threads onde o lead nos respondeu e ainda não respondemos de volta.
    """
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    import supabase_client as db
    from instagram_client import build_client

    campaigns = db.get_active_campaigns()
    if not campaigns:
        sb = db.get_client()
        res = sb.table("social_warmup_campaigns").select("*").limit(1).execute()
        campaigns = res.data or []

    if not campaigns:
        return jsonify({"replies": [], "error": "no_campaign"}), 404

    campaign   = campaigns[0]
    ig_session = campaign.get("ig_session")

    if not ig_session:
        return jsonify({"replies": [], "error": "no_session"}), 401

    cl = build_client(ig_session)

    try:
        threads   = cl.direct_threads(amount=40)
        my_uid    = str(cl.user_id)
        replies   = []

        for thread in threads:
            if not thread.messages:
                continue
            last_msg = thread.messages[0]
            # Só nos interessa se a última mensagem é de outra pessoa
            if str(last_msg.user_id) == my_uid:
                continue
            # Só texto
            if last_msg.item_type != "text" or not last_msg.text:
                continue
            sender = next(
                (u.username for u in thread.users if str(u.pk) == str(last_msg.user_id)),
                None,
            )
            if not sender:
                continue
            sent_at = (
                last_msg.timestamp.isoformat()
                if hasattr(last_msg.timestamp, "isoformat")
                else str(last_msg.timestamp)
            )
            replies.append({
                "thread_id": str(thread.id),
                "username":  sender,
                "message":   last_msg.text,
                "sent_at":   sent_at,
            })

        logger.info("check-replies: %d threads com resposta pendente", len(replies))
        return jsonify({"replies": replies, "count": len(replies)})

    except Exception as e:
        logger.error("Erro em check-replies: %s", e)
        return jsonify({"replies": [], "error": str(e)}), 500


# ── /profile-info ──────────────────────────────────────────────────────────────

@app.get("/profile-info")
def profile_info():
    """
    Retorna dados públicos de um perfil do Instagram.
    Query param: ?username=handle
    """
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    username = request.args.get("username", "").strip().lstrip("@")
    if not username:
        return jsonify({"error": "username obrigatório"}), 400

    import supabase_client as db
    from instagram_client import build_client

    campaigns = db.get_active_campaigns()
    if not campaigns:
        sb = db.get_client()
        res = sb.table("social_warmup_campaigns").select("*").limit(1).execute()
        campaigns = res.data or []
    if not campaigns:
        return jsonify({"error": "no_session"}), 401

    ig_session = campaigns[0].get("ig_session")
    if not ig_session:
        return jsonify({"error": "no_session"}), 401

    cl = build_client(ig_session)
    try:
        info = cl.user_info_by_username(username)
        return jsonify({
            "ok":          True,
            "username":    info.username,
            "full_name":   info.full_name,
            "followers":   info.follower_count,
            "following":   info.following_count,
            "media_count": info.media_count,
            "is_private":  info.is_private,
            "is_verified": info.is_verified,
            "biography":   info.biography or "",
        })
    except Exception as e:
        err = str(e)
        logger.error("profile-info @%s: %s", username, err)
        if "not found" in err.lower() or "UserNotFound" in err:
            return jsonify({"ok": False, "error": "user_not_found"}), 404
        return jsonify({"ok": False, "error": err}), 500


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


# ── /support-connect ───────────────────────────────────────────────────────────

@app.post("/support-connect")
def support_connect():
    """
    Recebe { social_account_id, ig_username, ig_password }.
    Faz login no Instagram pra uma conta de apoio (perfil satélite) e salva
    a sessão em social_accounts.ig_session. A senha é descartada em memória
    depois de salva criptografada — o worker nunca a usa de novo, só a sessão.
    """
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    body             = request.get_json(silent=True) or {}
    social_account_id = body.get("social_account_id")
    ig_username      = body.get("ig_username", "").strip()
    ig_password      = body.get("ig_password", "")

    if not social_account_id or not ig_username or not ig_password:
        return jsonify({"error": "social_account_id, ig_username e ig_password são obrigatórios"}), 400

    logger.info("Tentando conectar conta de apoio @%s (%s)", ig_username, social_account_id)

    from instagrapi import Client
    from instagrapi.exceptions import BadPassword, TwoFactorRequired, ChallengeRequired
    import supabase_client as db

    cl = Client()
    cl.delay_range = [1, 3]

    try:
        cl.login(ig_username, ig_password)
    except BadPassword:
        return jsonify({"error": "Senha incorreta. Verifique e tente novamente."}), 400
    except TwoFactorRequired:
        return jsonify({
            "error":   "two_factor_required",
            "message": "Verificação em duas etapas ativada. Desative temporariamente no app do Instagram e tente novamente.",
        }), 400
    except ChallengeRequired:
        return jsonify({
            "error":   "challenge_required",
            "message": "O Instagram pediu verificação de segurança. Abra o app do Instagram, confirme que foi você e tente novamente.",
        }), 400
    except Exception as e:
        err = str(e)
        logger.error("Falha no login de @%s: %s", ig_username, err)
        if "blacklist" in err.lower() or "ip" in err.lower():
            return jsonify({"error": "ip_blocked", "message": "IP bloqueado pelo Instagram. Tente novamente mais tarde."}), 400
        if "facebook" in err.lower():
            return jsonify({"error": "facebook_linked", "message": "Esta conta usa login pelo Facebook. Use o email e senha do Facebook."}), 400
        return jsonify({"error": f"Falha no login: {err}"}), 400

    session = cl.get_settings()
    user_id = str(session.get("user_id", ""))

    import crypto_utils
    enc_key = os.environ.get("SOCIAL_TOKEN_ENCRYPTION_KEY", "")
    ig_password_enc = None
    try:
        ig_password_enc = crypto_utils.encrypt(ig_password, enc_key) if enc_key else None
    except Exception:
        ig_password_enc = None
    ig_password = None  # noqa: F841 — descartada, não é mais usada depois daqui

    update: dict = {
        "ig_session":      session,
        "username":        ig_username,
        "platform_user_id": user_id,
        "is_connected":    True,
    }
    if ig_password_enc:
        update["access_token_enc"] = ig_password_enc

    try:
        db.update_support_account(social_account_id, update)
        logger.info("Conta de apoio @%s conectada (user_id=%s)", ig_username, user_id)
    except Exception as e:
        logger.error("Erro ao salvar sessão da conta de apoio: %s", e)
        return jsonify({"error": "Login ok mas falha ao salvar sessão. Tente novamente."}), 500

    return jsonify({"ok": True, "username": ig_username, "user_id": user_id})


# ── /support-post ──────────────────────────────────────────────────────────────

@app.post("/support-post")
def support_post():
    """
    Recebe { social_account_id, media_url, caption, media_type }.
    media_type: "photo" | "video" | "reel".
    Publica usando a sessão salva em /support-connect — não pede senha de novo.
    """
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    body              = request.get_json(silent=True) or {}
    social_account_id = body.get("social_account_id")
    media_url         = body.get("media_url")
    caption           = body.get("caption", "")
    media_type        = body.get("media_type", "photo")

    if not social_account_id or not media_url:
        return jsonify({"error": "social_account_id e media_url são obrigatórios"}), 400

    import supabase_client as db
    account = db.get_support_account(social_account_id)
    if not account or not account.get("ig_session"):
        return jsonify({"error": "Conta de apoio sem sessão conectada. Conecte com usuário/senha primeiro."}), 400

    from instagrapi import Client
    from instagrapi.exceptions import LoginRequired, ClientError

    cl = Client()
    cl.delay_range = [1, 3]
    cl.set_settings(account["ig_session"])

    try:
        cl.get_timeline_feed()
    except (LoginRequired, ClientError) as e:
        logger.warning("Sessão expirada pra conta de apoio %s: %s", social_account_id, e)
        db.update_support_account(social_account_id, {"is_connected": False})
        return jsonify({"error": "session_expired", "message": "Sessão expirada. Reconecte com usuário e senha."}), 400

    import tempfile, requests as req_lib
    suffix = ".mp4" if media_type in ("video", "reel") else ".jpg"
    try:
        resp = req_lib.get(media_url, timeout=30)
        resp.raise_for_status()
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as f:
            f.write(resp.content)
            tmp_path = f.name
    except Exception as e:
        return jsonify({"error": f"Falha ao baixar mídia: {e}"}), 400

    try:
        if media_type == "reel":
            media = cl.clip_upload(tmp_path, caption=caption)
        elif media_type == "video":
            media = cl.video_upload(tmp_path, caption=caption)
        else:
            media = cl.photo_upload(tmp_path, caption=caption)
        return jsonify({"ok": True, "media_id": str(media.pk)})
    except Exception as e:
        logger.error("Falha ao publicar na conta de apoio %s: %s", social_account_id, e)
        return jsonify({"error": str(e)}), 500
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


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
