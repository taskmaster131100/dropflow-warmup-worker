"""
save_session.py — Faz login UMA VEZ de um IP limpo e salva a sessão no Supabase.

Execute de qualquer máquina com IP não bloqueado:
    python3 save_session.py

O worker passará a usar a sessão salva (ig_session) sem precisar de senha.
"""
import os
import json
import getpass
import sys
from pathlib import Path

# Carrega .env local se existir
env_file = Path(__file__).parent / ".env"
if env_file.exists():
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())

from instagrapi import Client
from supabase import create_client

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
sb = create_client(SUPABASE_URL, SUPABASE_KEY)


def list_campaigns():
    res = sb.table("social_warmup_campaigns").select("id, name, ig_username, status").execute()
    campaigns = res.data or []
    if not campaigns:
        print("Nenhuma campanha encontrada.")
        sys.exit(1)
    print("\nCampanhas disponíveis:")
    for i, c in enumerate(campaigns):
        print(f"  [{i+1}] {c['name']}  (@{c['ig_username']})  status={c['status']}")
    return campaigns


def main():
    print("=" * 60)
    print("  Social Warmup — Salvar sessão do Instagram")
    print("=" * 60)
    print("Execute este script de um IP limpo (ex: seu computador pessoal).")
    print("A sessão será salva no banco e o worker vai reutilizá-la.\n")

    campaigns = list_campaigns()

    raw = input("\nNúmero da campanha (ou Enter para a primeira): ").strip()
    idx = (int(raw) - 1) if raw.isdigit() else 0
    campaign = campaigns[idx]
    campaign_id = campaign["id"]
    ig_username = campaign["ig_username"]

    print(f"\nFazendo login como @{ig_username}...")
    password = getpass.getpass("Senha do Instagram: ")

    cl = Client()
    cl.delay_range = [1, 3]

    try:
        cl.login(ig_username, password)
    except Exception as e:
        print(f"\n❌ Falha no login: {e}")
        print("\nDicas:")
        print("  - Verifique se o usuário/senha estão corretos")
        print("  - Tente de uma VPN ou rede diferente")
        print("  - Se o Instagram pedir verificação, aceite pelo app e tente de novo")
        sys.exit(1)

    session = cl.get_settings()
    print(f"\n✅ Login realizado com sucesso para @{ig_username}")

    # Salva no banco
    res = sb.table("social_warmup_campaigns").update(
        {"ig_session": session, "status": "active"}
    ).eq("id", campaign_id).execute()

    if not res.data:
        print("⚠️  Sessão salva mas status não atualizado — verifique RLS")
    else:
        print(f"✅ Sessão salva para campanha '{campaign['name']}' — worker pronto para rodar!")

    # Salva também em arquivo local como backup
    backup_path = Path(__file__).parent / f"session_{ig_username}.json"
    backup_path.write_text(json.dumps(session, indent=2))
    print(f"   Backup da sessão: {backup_path}")

    print("\nAgora rode o worker:")
    print(f"  python3 main.py tick --id={campaign_id}")
    print("  # ou modo daemon (contínuo):")
    print("  python3 main.py daemon")


if __name__ == "__main__":
    main()
