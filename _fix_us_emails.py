"""_fix_us_emails.py — Reparación puntual (16-dic-2026).

Bug: save_account_us guardó 'email' = madre (griselda.garrido@icloud.com) en
vez del alias de la fila. Las cuentas US afectadas tienen el alias correcto en
'tm_email', así que la reparación es: a['email'] = a['tm_email'] para las
entradas site='us' cuyo email sea la madre.

Antes de tocar nada: backup de accounts.json. Además verifica cada alias
reparado contra los logs de fila (logs/batch10_row<N>_<alias>.log) y reporta
cualquier discrepancia.
"""
import glob, json, os, re, shutil, sys
from datetime import datetime

sys.stdout.reconfigure(encoding='utf-8')
os.chdir(r'C:\Users\user\TM\proyecto')
ACC = os.path.join('datos', 'cuentas', 'accounts.json')
MADRE = 'griselda.garrido@icloud.com'

def main():
    d = json.load(open(ACC, encoding='utf-8'))
    accs = d['accounts'] if isinstance(d, dict) else d
    affected = [a for a in accs
                if a.get('site') == 'us'
                and (a.get('email') or '').lower() == MADRE
                and a.get('tm_email')]
    print(f'Entradas US afectadas: {len(affected)}')
    if not affected:
        print('Nada que reparar.')
        return

    # Índice de aliases presentes en logs de fila (row<N>_<alias>.log)
    logged = set()
    for p in glob.glob(os.path.join('logs', 'batch10_row*_*.log')):
        m = re.match(r'batch10_row\d+_(.+)\.log$', os.path.basename(p))
        if m:
            logged.add(m.group(1).lower())

    for a in affected:
        alias = a['tm_email']
        ok_log = alias.split('@')[0].lower() in logged
        print(f"  {a['id']}  {alias}  (log fila: {'✓' if ok_log else '✗ NO ENCONTRADO'})  "
              f"status={a.get('status')}  created={a.get('created_at','')[:16]}")
        a['email'] = alias
        if not ok_log:
            print(f'    ⚠ alias sin log de fila — revisar manualmente: {alias}')

    bak = ACC + f'.bak_pre_us_email_fix_{datetime.now():%Y%m%d_%H%M%S}'
    shutil.copy2(ACC, bak)
    print(f'Backup: {bak}')
    with open(ACC, 'w', encoding='utf-8') as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
    print(f'✓ Reparadas {len(affected)} entradas (email := tm_email).')

    dup = {}
    for a in accs:
        if a.get('site') == 'us':
            dup.setdefault((a.get('tm_email') or '').lower(), []).append(a['id'])
    for em, ids in dup.items():
        if em and len(ids) > 1:
            print(f'  ⚠ duplicada {em}: ids {ids} (mismo alias 2 veces — decidir cuál conservar)')

if __name__ == '__main__':
    main()
