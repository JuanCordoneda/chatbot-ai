"""
Prueba el token de Meta del agente automático antes de cargarlo en Railway.

    python scripts/meta_ig_probar.py <TOKEN>                 → cuentas de IG del token (META_IG_USER_ID)
    python scripts/meta_ig_probar.py <TOKEN> <IG_USER_ID> <@cliente> [...]
                                                             → últimos posts de esos clientes

Con META_IG_TOKEN y META_IG_USER_ID ya cargadas (ej. en Railway), sin pegar el
token en la terminal:

    railway run --service chatbot-ai -- python scripts/meta_ig_probar.py --env [@cliente ...]
    (sin clientes prueba con todos los clientes activos de la cuenta de Facu)

Solo lee: no publica ni manda nada.
"""
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from common import meta_ig  # noqa: E402


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    if sys.argv[1] == "--env":
        usuarios = sys.argv[2:] or _clientes_de_facu()
        _probar(usuarios)
        return
    token = sys.argv[1]
    if len(sys.argv) == 2:
        cuentas = meta_ig.cuentas_del_token(token)
        if not cuentas:
            sys.exit("El token no llega a ninguna cuenta de Instagram Business. ¿La "
                     "cuenta está vinculada a una página de Facebook y el token tiene "
                     "instagram_basic + pages_show_list?")
        for c in cuentas:
            print(f"META_IG_USER_ID={c['ig_user_id']}   (@{c['username']}, página {c['pagina']})")
        return
    os.environ.update(META_IG_TOKEN=token, META_IG_USER_ID=sys.argv[2])
    _probar(sys.argv[3:])


def _clientes_de_facu():
    from common import repository as repo
    cuenta = repo.get_account_by_crm_email("FRigonatto@growi.com") or {}
    return [c["ig_username"] for c in repo.list_clients(cuenta.get("id"))
            if c.get("status") == "active"] if cuenta.get("id") else []


def _probar(usuarios):
    print(f"Probando {len(usuarios)} perfil(es) con la cuenta {os.environ.get('META_IG_USER_ID')}")
    for u in usuarios:
        try:
            posts = meta_ig.ultimos_posts(u)
        except meta_ig.MetaError as e:
            print(f"@{u.lstrip('@')}: ✗ {e}")
            continue
        print(f"@{u.lstrip('@')}: ✓ {len(posts)} posts")
        for p in posts[:3]:
            cuando = datetime.fromtimestamp(p["taken_at"]).strftime("%d/%m %H:%M") if p["taken_at"] else "?"
            print(f"    {cuando}  {p['url']}")


if __name__ == "__main__":
    main()
