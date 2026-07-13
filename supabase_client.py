"""
Todas as operações de banco — usa service role para bypass de RLS.
"""
import os
from datetime import date, datetime, timezone
from typing import Any
from supabase import create_client, Client

_sb: Client | None = None


def get_client() -> Client:
    global _sb
    if _sb is None:
        url = os.environ["SUPABASE_URL"]
        key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
        _sb = create_client(url, key)
    return _sb


# ── Campanhas ──────────────────────────────────────────────────────────────────

def get_active_campaigns() -> list[dict]:
    sb = get_client()
    res = (
        sb.table("social_warmup_campaigns")
        .select("*, social_warmup_sources(id, type, value, active)")
        .eq("status", "active")
        .execute()
    )
    return res.data or []


def get_campaign(campaign_id: str) -> dict | None:
    sb = get_client()
    res = (
        sb.table("social_warmup_campaigns")
        .select("*, social_warmup_sources(id, type, value, active)")
        .eq("id", campaign_id)
        .single()
        .execute()
    )
    return res.data


def update_campaign(campaign_id: str, data: dict) -> None:
    sb = get_client()
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    sb.table("social_warmup_campaigns").update(data).eq("id", campaign_id).execute()


def pause_campaign(campaign_id: str, reason: str = "") -> None:
    payload: dict = {"status": "paused"}
    if reason:
        payload["pause_reason"] = reason
    update_campaign(campaign_id, payload)


# ── Ações diárias ──────────────────────────────────────────────────────────────

def count_today_actions(campaign_id: str) -> int:
    sb   = get_client()
    today = date.today().isoformat()
    res = (
        sb.table("social_warmup_actions")
        .select("id", count="exact")
        .eq("campaign_id", campaign_id)
        .gte("executed_at", f"{today}T00:00:00+00:00")
        .execute()
    )
    return res.count or 0


def count_yesterday_actions(campaign_id: str) -> int:
    from datetime import timedelta
    sb        = get_client()
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    today     = date.today().isoformat()
    res = (
        sb.table("social_warmup_actions")
        .select("id", count="exact")
        .eq("campaign_id", campaign_id)
        .gte("executed_at", f"{yesterday}T00:00:00+00:00")
        .lt("executed_at",  f"{today}T00:00:00+00:00")
        .execute()
    )
    return res.count or 0


def count_today_actions_on_profile(campaign_id: str, username: str) -> int:
    sb    = get_client()
    today = date.today().isoformat()
    res = (
        sb.table("social_warmup_actions")
        .select("id", count="exact")
        .eq("campaign_id", campaign_id)
        .eq("target_username", username)
        .gte("executed_at", f"{today}T00:00:00+00:00")
        .execute()
    )
    return res.count or 0


def get_last_consecutive_errors(campaign_id: str, limit: int = 3) -> list[dict]:
    sb = get_client()
    res = (
        sb.table("social_warmup_actions")
        .select("success, error_message, response_code")
        .eq("campaign_id", campaign_id)
        .order("executed_at", desc=True)
        .limit(limit)
        .execute()
    )
    return res.data or []


def log_action(
    campaign_id: str,
    artist_id: str,
    tenant_id: str,
    action_type: str,
    target_username: str,
    success: bool,
    target_post_id: str | None = None,
    error_message: str | None = None,
    response_code: int | None = None,
) -> None:
    sb = get_client()
    sb.table("social_warmup_actions").insert({
        "campaign_id":      campaign_id,
        "artist_id":        artist_id,
        "tenant_id":        tenant_id,
        "action_type":      action_type,
        "target_username":  target_username,
        "target_post_id":   target_post_id,
        "success":          success,
        "error_message":    error_message,
        "response_code":    response_code,
        "executed_at":      datetime.now(timezone.utc).isoformat(),
    }).execute()


def upsert_daily_summary(campaign_id: str, artist_id: str, success: bool) -> None:
    sb    = get_client()
    today = date.today().isoformat()
    # Tenta buscar o registro existente
    res = (
        sb.table("social_warmup_daily_summary")
        .select("id, total_actions, errors")
        .eq("campaign_id", campaign_id)
        .eq("date", today)
        .execute()
    )
    existing = res.data[0] if res.data else None

    if existing:
        updates: dict[str, Any] = {"total_actions": existing["total_actions"] + 1}
        if not success:
            updates["errors"] = existing["errors"] + 1
        sb.table("social_warmup_daily_summary").update(updates).eq("id", existing["id"]).execute()
    else:
        sb.table("social_warmup_daily_summary").insert({
            "campaign_id":   campaign_id,
            "artist_id":     artist_id,
            "date":          today,
            "total_actions": 1,
            "limit_used":    1,
            "errors":        0 if success else 1,
        }).execute()


# ── Contas de apoio (login por usuário/senha) ──────────────────────────────────

def get_support_account(social_account_id: str) -> dict | None:
    sb = get_client()
    res = (
        sb.table("social_accounts")
        .select("*")
        .eq("id", social_account_id)
        .eq("account_role", "support")
        .single()
        .execute()
    )
    return res.data


def update_support_account(social_account_id: str, data: dict) -> None:
    sb = get_client()
    data["updated_at"] = datetime.now(timezone.utc).isoformat()
    sb.table("social_accounts").update(data).eq("id", social_account_id).execute()


# ── DM Outreach ───────────────────────────────────────────────────────────────

def count_today_dms(campaign_id: str) -> int:
    sb    = get_client()
    today = date.today().isoformat()
    res = (
        sb.table("social_warmup_actions")
        .select("id", count="exact")
        .eq("campaign_id", campaign_id)
        .eq("action_type", "send_dm")
        .gte("executed_at", f"{today}T00:00:00+00:00")
        .execute()
    )
    return res.count or 0


def log_dm(
    campaign_id: str,
    target_username: str,
    message: str,
    success: bool,
    error: str | None = None,
    artist_id: str | None = None,
    tenant_id: str | None = None,
) -> None:
    sb = get_client()
    row: dict[str, Any] = {
        "campaign_id":     campaign_id,
        "action_type":     "send_dm",
        "target_username": target_username,
        "success":         success,
        "error_message":   error,
        "executed_at":     datetime.now(timezone.utc).isoformat(),
    }
    if artist_id:
        row["artist_id"] = artist_id
    if tenant_id:
        row["tenant_id"] = tenant_id
    sb.table("social_warmup_actions").insert(row).execute()


# ── Notificações Telegram ──────────────────────────────────────────────────────

def notify_telegram(message: str) -> None:
    import requests
    token   = os.getenv("TELEGRAM_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "parse_mode": "HTML"},
            timeout=5,
        )
    except Exception:
        pass
