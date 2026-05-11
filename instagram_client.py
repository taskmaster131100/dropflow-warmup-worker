"""
Wrapper do instagrapi com tratamento de erros e gestão de sessão.
"""
import json
import random
import logging
from typing import Optional
from instagrapi import Client
from instagrapi.exceptions import LoginRequired, ClientError, UserNotFound, MediaNotFound

logger = logging.getLogger(__name__)


def build_client(ig_session: dict | None = None) -> Client:
    cl = Client()
    cl.delay_range = [1, 3]  # delay base mínimo entre chamadas internas
    if ig_session:
        cl.set_settings(ig_session)
    return cl


class SessionExpiredError(Exception):
    """Sessão salva expirou — precisa rodar save_session.py novamente."""


def login(
    cl: Client,
    username: str,
    password: str,
    ig_session: dict | None = None,
) -> tuple[Client, dict]:
    """
    Login preferindo sessão salva.
    Se há sessão mas ela expirou → lança SessionExpiredError (não tenta senha,
    pois o IP pode estar bloqueado).
    Se não há sessão → faz login com senha (só funciona de IP limpo).
    """
    if ig_session:
        cl.set_settings(ig_session)
        try:
            cl.get_timeline_feed()
            logger.info("Sessão reutilizada para %s", username)
            return cl, cl.get_settings()
        except (LoginRequired, ClientError) as e:
            logger.warning("Sessão expirada para %s: %s", username, e)
            raise SessionExpiredError(
                f"Sessão expirada para @{username}. "
                "Execute workers/social-warmup/save_session.py de um IP limpo para renovar."
            ) from e

    # Sem sessão — tenta login direto (requer IP não bloqueado)
    cl.login(username, password)
    logger.info("Login realizado para %s", username)
    return cl, cl.get_settings()


# ── Busca de alvos ─────────────────────────────────────────────────────────────

def get_targets_from_hashtag(cl: Client, hashtag: str, limit: int = 40) -> list[str]:
    """Retorna usernames únicos a partir de posts recentes de uma hashtag."""
    hashtag = hashtag.lstrip("#")
    try:
        medias = cl.hashtag_medias_recent(hashtag, amount=limit)
        return list({m.user.username for m in medias if m.user.username})
    except Exception as e:
        logger.warning("Erro ao buscar hashtag #%s: %s", hashtag, e)
        return []


def get_targets_from_profile(cl: Client, ref_username: str, limit: int = 40) -> list[str]:
    """Retorna seguidores/seguindo de um perfil de referência."""
    try:
        user_id   = cl.user_id_from_username(ref_username)
        followers = cl.user_followers(user_id, amount=limit)
        return [u.username for u in followers.values() if u.username]
    except Exception as e:
        logger.warning("Erro ao buscar seguidores de @%s: %s", ref_username, e)
        return []


# ── Ações ──────────────────────────────────────────────────────────────────────

def execute_action(
    cl: Client,
    action_type: str,
    target_username: str,
) -> dict:
    """
    Executa uma ação no Instagram.
    Retorna dict com: success, post_id (opcional), error (opcional), response_code (opcional).
    """
    try:
        user_id = cl.user_id_from_username(target_username)
    except UserNotFound:
        return {"success": False, "error": f"Usuário @{target_username} não encontrado.", "response_code": 404}
    except Exception as e:
        return {"success": False, "error": str(e)}

    if action_type == "visit_profile":
        try:
            cl.user_info(user_id)
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    elif action_type == "like_post":
        try:
            medias = cl.user_medias(user_id, amount=8)
            if not medias:
                return {"success": False, "error": "Nenhum post encontrado."}
            # Escolhe um post aleatório para não curtir sempre o mais recente
            media = random.choice(medias)
            cl.media_like(media.id)
            return {"success": True, "post_id": str(media.pk)}
        except MediaNotFound:
            return {"success": False, "error": "Post não encontrado ou privado."}
        except Exception as e:
            return {"success": False, "error": str(e)}

    elif action_type == "view_story":
        try:
            stories = cl.user_stories(user_id)
            if not stories:
                return {"success": False, "error": "Nenhum story disponível."}
            # Vê até 3 stories do mesmo perfil (com delay entre eles feito pelo chamador)
            ids_to_view = [s.id for s in stories[:min(3, len(stories))]]
            cl.story_seen(ids_to_view)
            return {"success": True, "post_id": str(ids_to_view[0])}
        except Exception as e:
            return {"success": False, "error": str(e)}

    elif action_type == "like_story":
        try:
            stories = cl.user_stories(user_id)
            if not stories:
                return {"success": False, "error": "Nenhum story disponível."}
            story = random.choice(stories)
            cl.story_like(story.id)
            return {"success": True, "post_id": str(story.id)}
        except Exception as e:
            return {"success": False, "error": str(e)}

    return {"success": False, "error": f"Tipo de ação desconhecido: {action_type}"}


def is_rate_limited(error: str, response_code: Optional[int]) -> bool:
    err_lower = (error or "").lower()
    return response_code in (429, 403) or "rate" in err_lower or "challenge" in err_lower or "spam" in err_lower
