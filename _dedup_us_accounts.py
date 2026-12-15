"""Deduplica cuentas site='us' en datos/cuentas/accounts.json.

Por cada email US conserva SOLO la entrada mas completa, con prioridad:
phone_verified=True > email_verified=True > member_accessible=True >
mas campos no vacios > created_at mas reciente.
No toca cuentas sin site o con site != 'us'.
"""
import json
import shutil
from datetime import datetime
from pathlib import Path

ACCOUNTS = Path(__file__).parent / "datos" / "cuentas" / "accounts.json"

REQUIRED_FIELDS = ["phone", "phone_verified", "email_verified", "member_accessible", "status"]


def completeness(a):
    return (
        bool(a.get("phone_verified")),
        bool(a.get("email_verified")),
        bool(a.get("member_accessible")),
        sum(1 for v in a.values() if v not in (None, "", [], {})),
        a.get("created_at") or "",
    )


def main():
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = ACCOUNTS.with_name(f"accounts.json.bak_pre_dedup_{stamp}")
    shutil.copy2(ACCOUNTS, backup)
    print(f"Backup: {backup}")

    data = json.loads(ACCOUNTS.read_text(encoding="utf-8"))
    accounts = data["accounts"]

    us_groups = {}
    for acc in accounts:
        if acc.get("site") == "us":
            us_groups.setdefault(acc.get("email") or acc.get("tm_email"), []).append(acc)

    removed = 0
    for email, group in us_groups.items():
        if len(group) < 2:
            chosen = group[0]
        else:
            group_sorted = sorted(group, key=completeness)
            chosen = group_sorted[-1]
            for loser in group_sorted[:-1]:
                accounts.remove(loser)
                removed += 1
                print(f"  eliminado duplicado: {email} (created_at={loser.get('created_at')})")
        if email and not chosen.get("email"):
            chosen["email"] = chosen.get("tm_email") or email
        for field in REQUIRED_FIELDS:
            chosen.setdefault(field, None if field != "status" else "unknown")

    ACCOUNTS.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"US antes: {sum(1 for a in accounts if a.get('site') == 'us') + removed}, eliminados: {removed}, "
          f"US despues: {sum(1 for a in accounts if a.get('site') == 'us')}, total: {len(accounts)}")

    print("\nCuentas US finales:")
    for a in sorted((a for a in accounts if a.get("site") == "us"), key=lambda x: x.get("created_at") or ""):
        print(f"  {a.get('email')} | phone={a.get('phone')!r} | p_ver={a.get('phone_verified')} | "
              f"e_ver={a.get('email_verified')} | member={a.get('member_accessible')} | "
              f"status={a.get('status')} | created_at={a.get('created_at')}")


if __name__ == "__main__":
    main()
