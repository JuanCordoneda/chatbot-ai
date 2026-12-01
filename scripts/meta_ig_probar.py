"""
Prueba el token de Meta del agente automático antes de cargarlo en Railway.

    python scripts/meta_ig_probar.py <TOKEN>                 → cuentas de IG del token (META_IG_USER_ID)
    python scripts/meta_ig_probar.py <TOKEN> <IG_USER_ID> <@cliente> [...]
                                                             → últimos posts de esos clientes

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
    for u in sys.argv[3:]:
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
