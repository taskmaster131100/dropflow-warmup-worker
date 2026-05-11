"""
Motor principal de execução do warmup — adaptive limits, delays, anti-ban.
"""
import random
import time
import logging
from typing import Optional

import instagram_client as ig_client
from instagram_client import SessionExpiredError
import supabase_client as db
from crypto_utils import decrypt

logger = logging.getLogger(__name__)

# ── Limites adaptativos ────────────────────────────────────────────────────────

def calculate_adaptive_limit(yesterday_used: int, base_limit: int) -> int:
    if yesterday_used >= 60:
        return min(40, base_limit)
    if yesterday_used >= 40:
        return min(55, base_limit)
    return base_limit


# ── Delays humanizados ─────────────────────────────────────────────────────────

def delay_for_action(action_type: str) -> float:
    if action_type == "view_story":
        return random.uniform(8, 34)
    # visit_profile, like_post, like_story
    return random.uniform(47, 203)


def maybe_long_pause(action_count: int) -> None:
    """A cada 8-15 ações, pausa longa de 8-22 minutos."""
    threshold = random.randint(8, 15)
    if action_count > 0 and action_count % threshold == 0:
        pause = random.uniform(8 * 60, 22 * 60)
        logger.info("Pausa longa: %.0f segundos (~%.1f min)", pause, pause / 60)
        time.sleep(pause)


# ── Verificações de segurança ──────────────────────────────────────────────────

def should_run(campaign: dict) -> tuple[bool, str]:
    """Verifica se a campanha pode executar agora."""
    import datetime, pytz

    start_h = campaign.get("start_hour", 8)
    end_h   = campaign.get("end_hour", 22)

    tz   = pytz.timezone("America/Sao_Paulo")
    now  = datetime.datetime.now(tz)
    hour = now.hour

    if not (start_h <= hour < end_h):
        return False, f"Fora do horário permitido ({start_h}h–{end_h}h)"

    if campaign.get("status") != "active":
        return False, f"Campanha com status '{campaign.get('status')}'"

    return True, ""


def check_consecutive_errors(campaign_id: str) -> bool:
    """Retorna True se houverem 3+ erros consecutivos mais recentes."""
    last = db.get_last_consecutive_errors(campaign_id, limit=3)
    if len(last) < 3:
        return False
    return all(not row["success"] for row in last)


def check_rate_limit(campaign_id: str) -> bool:
    """Retorna True se o último erro foi de rate limit."""
    last = db.get_last_consecutive_errors(campaign_id, limit=1)
    if not last:
        return False
    row = last[0]
    return ig_client.is_rate_limited(row.get("error_message") or "", row.get("response_code"))


# ── Construção da fila de alvos ────────────────────────────────────────────────

def build_target_queue(cl, sources: list[dict], limit: int) -> list[str]:
    targets: list[str] = []
    active_sources = [s for s in sources if s.get("active")]
    if not active_sources:
        return []

    per_source = max(1, (limit * 2) // len(active_sources))  # coleta 2× para ter folga

    for source in active_sources:
        src_type = source.get("type")
        value    = source.get("value", "").strip()
        try:
            if src_type == "hashtag":
                batch = ig_client.get_targets_from_hashtag(cl, value, limit=per_source)
            elif src_type == "profile":
                batch = ig_client.get_targets_from_profile(cl, value, limit=per_source)
            else:
                logger.warning("Tipo de source desconhecido: %s", src_type)
                batch = []
        except Exception as e:
            logger.warning("Falha ao coletar targets de %s '%s': %s", src_type, value, e)
            batch = []

        targets.extend(batch)

    # Embaralha e remove duplicatas mantendo ordem
    seen: set[str] = set()
    unique: list[str] = []
    random.shuffle(targets)
    for t in targets:
        if t not in seen:
            seen.add(t)
            unique.append(t)

    return unique


# ── Seleção de ação ────────────────────────────────────────────────────────────

ACTION_WEIGHTS = {
    "visit_profile": 20,
    "like_post":     50,
    "view_story":    20,
    "like_story":    10,
}


def pick_action() -> str:
    actions  = list(ACTION_WEIGHTS.keys())
    weights  = list(ACTION_WEIGHTS.values())
    return random.choices(actions, weights=weights, k=1)[0]


# ── Loop principal ─────────────────────────────────────────────────────────────

def run_campaign_tick(campaign: dict, encryption_key: str) -> dict:
    """
    Executa um tick de ações para a campanha.
    Retorna dict com: actions_done, stopped_reason (opcional).
    """
    campaign_id = campaign["id"]
    artist_id   = campaign["artist_id"]
    tenant_id   = campaign["tenant_id"]
    base_limit  = campaign.get("daily_limit", 30)
    sources     = campaign.get("social_warmup_sources") or []

    # ── Verificar se pode rodar ────────────────────────────────────────────────
    ok, reason = should_run(campaign)
    if not ok:
        logger.info("[%s] Skip: %s", campaign_id, reason)
        return {"actions_done": 0, "stopped_reason": reason}

    # ── Verificar rate limit anterior ─────────────────────────────────────────
    if check_rate_limit(campaign_id):
        msg = "Rate limit detectado — aguardando janela de segurança"
        logger.warning("[%s] %s", campaign_id, msg)
        return {"actions_done": 0, "stopped_reason": msg}

    # ── Limite adaptativo ──────────────────────────────────────────────────────
    yesterday_used  = db.count_yesterday_actions(campaign_id)
    adaptive_limit  = calculate_adaptive_limit(yesterday_used, base_limit)
    today_done      = db.count_today_actions(campaign_id)

    remaining = adaptive_limit - today_done
    if remaining <= 0:
        logger.info("[%s] Limite diário atingido (%d/%d)", campaign_id, today_done, adaptive_limit)
        return {"actions_done": 0, "stopped_reason": "Limite diário atingido"}

    # ── Login Instagram ────────────────────────────────────────────────────────
    ig_password_enc = campaign.get("ig_password_enc", "")
    ig_username     = campaign.get("ig_username", "")
    ig_session      = campaign.get("ig_session")  # JSONB ou None

    try:
        password = decrypt(ig_password_enc, encryption_key)
    except Exception as e:
        logger.error("[%s] Falha ao descriptografar senha: %s", campaign_id, e)
        db.pause_campaign(campaign_id, "Falha de descriptografia")
        return {"actions_done": 0, "stopped_reason": "Falha de descriptografia"}

    cl = ig_client.build_client(ig_session)
    try:
        cl, session_dict = ig_client.login(cl, ig_username, password, ig_session)
        # Persiste sessão atualizada
        db.update_campaign(campaign_id, {"ig_session": session_dict})
    except SessionExpiredError as e:
        logger.error("[%s] Sessão expirada: %s", campaign_id, e)
        db.pause_campaign(campaign_id, "Sessão expirada")
        db.notify_telegram(
            f"⚠️ Warmup <b>PAUSADO</b> — sessão expirada para @{ig_username}\n"
            f"Execute <code>save_session.py</code> de um IP limpo para renovar."
        )
        return {"actions_done": 0, "stopped_reason": "Sessão expirada — rode save_session.py"}
    except Exception as e:
        logger.error("[%s] Falha de login: %s", campaign_id, e)
        db.pause_campaign(campaign_id, f"Falha de login: {e}")
        db.notify_telegram(f"⚠️ Warmup PAUSADO — falha de login para @{ig_username}: {e}")
        return {"actions_done": 0, "stopped_reason": str(e)}

    # ── Coletar alvos ──────────────────────────────────────────────────────────
    targets = build_target_queue(cl, sources, limit=remaining)
    if not targets:
        logger.warning("[%s] Nenhum alvo encontrado nas fontes", campaign_id)
        return {"actions_done": 0, "stopped_reason": "Nenhum alvo disponível"}

    # ── Executar ações ─────────────────────────────────────────────────────────
    actions_done      = 0
    actions_this_tick = 0  # contador para pausa longa

    for username in targets:
        if actions_done >= remaining:
            break

        # Máx 5 ações por perfil por dia
        profile_count = db.count_today_actions_on_profile(campaign_id, username)
        if profile_count >= 5:
            continue

        action_type = pick_action()

        result = ig_client.execute_action(cl, action_type, username)

        success       = result.get("success", False)
        post_id       = result.get("post_id")
        error_msg     = result.get("error")
        response_code = result.get("response_code")

        db.log_action(
            campaign_id    = campaign_id,
            artist_id      = artist_id,
            tenant_id      = tenant_id,
            action_type    = action_type,
            target_username= username,
            success        = success,
            target_post_id = post_id,
            error_message  = error_msg,
            response_code  = response_code,
        )
        db.upsert_daily_summary(campaign_id, artist_id, success)

        if success:
            actions_done      += 1
            actions_this_tick += 1
            logger.info("[%s] ✓ %s → @%s", campaign_id, action_type, username)
        else:
            logger.warning("[%s] ✗ %s → @%s: %s", campaign_id, action_type, username, error_msg)

            # Rate limit imediato → parar tudo
            if ig_client.is_rate_limited(error_msg or "", response_code):
                logger.error("[%s] Rate limit detectado — pausando por segurança", campaign_id)
                db.pause_campaign(campaign_id, "Rate limit / challenge")
                db.notify_telegram(
                    f"⚠️ Warmup <b>PAUSADO</b> — rate limit detectado para @{ig_username}\n"
                    f"Campanha: {campaign_id}"
                )
                return {"actions_done": actions_done, "stopped_reason": "Rate limit"}

            # 3 erros consecutivos → parar e notificar
            if check_consecutive_errors(campaign_id):
                db.pause_campaign(campaign_id, "3 erros consecutivos")
                db.notify_telegram(
                    f"⚠️ Warmup <b>PAUSADO</b> — 3 erros consecutivos para @{ig_username}\n"
                    f"Último erro: {error_msg}\nCampanha: {campaign_id}"
                )
                return {"actions_done": actions_done, "stopped_reason": "3 erros consecutivos"}

        # ── Delay entre ações ──────────────────────────────────────────────────
        delay = delay_for_action(action_type)
        logger.debug("[%s] Aguardando %.0fs antes da próxima ação", campaign_id, delay)
        time.sleep(delay)

        # ── Pausa longa ocasional ──────────────────────────────────────────────
        maybe_long_pause(actions_this_tick)

    logger.info("[%s] Tick concluído: %d ações", campaign_id, actions_done)
    return {"actions_done": actions_done}
