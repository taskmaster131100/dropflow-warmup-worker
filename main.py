"""
Entry point do worker Social Warmup.

Modos:
  tick            — processa todas as campanhas ativas uma vez (para n8n/cron)
  tick --id=<id>  — processa apenas uma campanha específica
  daemon          — loop contínuo (intervalo aleatório 4-9 min entre rounds)
"""
import argparse
import logging
import os
import random
import sys
import time

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("warmup.main")


def run_tick(campaign_id: str | None = None) -> None:
    import supabase_client as db
    import warmup_engine as engine

    enc_key = os.environ.get("SOCIAL_TOKEN_ENCRYPTION_KEY", "")
    if not enc_key:
        logger.error("SOCIAL_TOKEN_ENCRYPTION_KEY não definida")
        sys.exit(1)

    if campaign_id:
        campaign = db.get_campaign(campaign_id)
        if not campaign:
            logger.error("Campanha %s não encontrada", campaign_id)
            sys.exit(1)
        campaigns = [campaign]
    else:
        campaigns = db.get_active_campaigns()

    logger.info("Iniciando tick — %d campanha(s)", len(campaigns))

    for c in campaigns:
        cid = c["id"]
        try:
            result = engine.run_campaign_tick(c, enc_key)
            logger.info(
                "[%s] done: %d ações%s",
                cid,
                result["actions_done"],
                f" | parou: {result['stopped_reason']}" if result.get("stopped_reason") else "",
            )
        except Exception as e:
            logger.exception("[%s] Erro inesperado: %s", cid, e)


def run_daemon() -> None:
    logger.info("Iniciando modo daemon…")
    while True:
        try:
            run_tick()
        except Exception as e:
            logger.exception("Erro no loop daemon: %s", e)
        interval = random.uniform(4 * 60, 9 * 60)
        logger.info("Próximo tick em %.0f segundos (%.1f min)", interval, interval / 60)
        time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Social Warmup Worker")
    parser.add_argument("mode", choices=["tick", "daemon"], nargs="?", default="tick")
    parser.add_argument("--id", dest="campaign_id", default=None, help="ID da campanha (apenas no modo tick)")
    args = parser.parse_args()

    if args.mode == "daemon":
        run_daemon()
    else:
        run_tick(args.campaign_id)


if __name__ == "__main__":
    main()
