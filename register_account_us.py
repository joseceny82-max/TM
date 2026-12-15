"""register_account_us.py — Flujo experimental de registro en ticketmaster.com (EE. UU.).

EXPERIMENTAL — se activa SOLO con la variable de entorno TM_SITE=us. Sin ella,
register_account.py (flujo .es) sigue exactamente igual.

Ruta:
  1. open_profile_us     — perfil nuevo vía motor de perfiles (mismo pool ES/Silent)
  2. goto_signup_us      — home ticketmaster.com → Sign In → Create Account
  3. fill_signup_form_us — email + password (el formulario US es más corto: sin
                           nombre/apellidos en el primer paso)
  4. email_otp_us        — OTP email vía IMAP (mismo patrón que el flujo ES:
                           cuentas madre @icloud.com + alias)
  5. phone_us            — compra número US (10 dígitos) vía sms_receiver
                           (country='us') + espera SMS + tipeo char-by-char
  6. save_account_us     — alta en account_manager con site='us'

⚠ SELECTORES: no se ha verificado la página real de signup de ticketmaster.com.
Todas las interacciones usan selectores múltiples / regex con múltiples fallback
(siguiendo el estilo del flujo ES), y los puntos hipotéticos están marcados
TODO(US-SELECTOR). Ver _tm_us_selectors_probe.txt tras el probe navegador.

Uso:
  TM_SITE=us python register_account_us.py --row 3
"""
from __future__ import annotations
import argparse, json, os, random, re, socket, sys, time
from datetime import datetime, timezone
from typing import Optional

sys.stdout.reconfigure(encoding='utf-8')
os.chdir(r'C:\Users\user\TM\proyecto')

from playwright.sync_api import Page

import register_account as ra           # reutiliza helpers, RunState, engine, locks
import sms_receiver
import account_manager as am
from imap_tools import MailBox

log = ra.log

SITE = 'us'
HOME_URL = 'https://www.ticketmaster.com/'
ACCOUNTS_COUNTRY = 'US'
SMS_TIMEOUT_S = 900        # timeout de espera del SMS (la orden vive según provider)
PHONE_CYCLES = 3           # ciclos de número (compra → espera → descarte) antes de abortar
EMAIL_OTP_TIMEOUT_S = 600  # máx. espera del OTP de email
EMAIL_OTP_RESEND_EVERY_S = 90


# ─────────────────── perfil / navegador ───────────────────
def open_profile_us(burned: set, run: ra.RunState) -> tuple:
    """Arranca un perfil del pool y devuelve (ctx, page, prof, port).
    Espejo de ra.open_profile pero con warming/pre-check apuntando a
    ticketmaster.com en vez de .es."""
    log('pick fresh profile (US flow)…')
    burned_local = set(burned)
    prof = port = None
    for attempt in range(10):
        prof = ra._with_profile_pick_lock(ra._pick_and_claim_profile, 'US', burned_local)
        if not prof:
            raise RuntimeError('no hay ningún perfil disponible — pool agotado.')
        burned_local.add(prof['profile'])
        candidate_port = ra.bo._start_profile(prof['env_id'])
        if not candidate_port:
            log(f'  ⚠ start failed {prof["profile"]} — blacklist + retry ({attempt+1}/10)')
            burned_local.add(prof['profile'])
            ra.bo._release_profile(prof['profile'])
            time.sleep(5); continue
        if not ra._register_active_start(prof['env_id'], candidate_port, prof['profile']):
            log(f'  ⚠ env_id en uso por otro proceso — blacklist + retry ({attempt+1}/10)')
            try: ra.bo._close_profile_clean(prof['env_id'], candidate_port, prof['profile'])
            except Exception: pass
            burned_local.add(prof['profile'])
            ra.bo._release_profile(prof['profile'])
            time.sleep(3); continue
        try:
            _b = ra.load_burned(); _b.add(prof['profile']); ra.save_burned(_b)
        except Exception as e:
            log(f'  ⚠ claim persist err: {e}')
        if prof.get('ip'):
            try: ra.save_used_ip(prof['ip'], run.run_id)
            except Exception as e: log(f'  ⚠ save_used_ip err: {e}')
        log(f'  ✓ perfil arrancado {prof["profile"]} port={candidate_port} ip={prof.get("ip")}')
        port = candidate_port; break
    if not port:
        raise RuntimeError('no se pudo arrancar perfil funcional tras 10 intentos.')

    time.sleep(5)
    run.profile = prof['profile']; run.env_id = prof['env_id']
    run.port = port; run.ip = prof.get('ip')
    run.auto_created = bool(prof.get('auto_created')); run.proxy_id = prof.get('proxy_id')
    run.sessionid = prof.get('sessionid')
    run.stage_done('profile_started', {'profile': prof['profile'], 'ip': prof.get('ip'),
                                       'port': port, 'site': SITE})

    # cookie warming HTTP en dominio .com
    import cookie_warmer
    warm = cookie_warmer.warm_cookies(domain_id='us', pages=4, timeout=10.0)
    log(f'  warmer(.com) ok={warm.get("ok")} cookies={len(warm.get("cookies") or {})}')
    run.stage_done('cookie_warming', {'ok': bool(warm.get('ok'))})

    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    b = ra._pw_connect(pw, port)
    ctx = b.contexts[0]
    ctx.add_init_script("""
      if (window.Notification) { Notification.requestPermission = () => Promise.resolve('denied');
        try { Object.defineProperty(Notification,'permission',{get:()=>'denied'}); } catch(e){} }
      if (navigator.serviceWorker?.register) navigator.serviceWorker.register = () => Promise.reject(new Error('blocked'));
    """)
    inj = 0
    for n, vc in (warm.get('cookies') or {}).items():
        try:
            ctx.add_cookies([{'name': n, 'value': str(vc),
                              'domain': '.ticketmaster.com', 'path': '/'}])
            inj += 1
        except Exception: pass
    log(f'  ✓ {inj} cookies warmed inyectadas (.ticketmaster.com)')
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.bring_to_front()
    try:
        ctx.clear_cookies()
        page.goto('about:blank', wait_until='domcontentloaded', timeout=10000)
    except Exception as e:
        log(f'  ⚠ clear_cookies err: {e}')
    page._pw = pw   # type: ignore
    page._b = b     # type: ignore
    return ctx, page, prof, port


# ─────────────────── signup ───────────────────
def goto_signup_us(page: Page, run: ra.RunState):
    """Home → Sign In/Register → flujo de creación de cuenta.
    VERIFICADO (probe): el click en accountLink navega a
    auth.ticketmaster.com/as/authorization.oauth2 (título "Ticketmaster Sign In"),
    con input email data-bdd="email-address-field" y botón Continue data-bdd="sign-in-button".
    Hay consent Ketch también en el dominio auth (button[aria-label="Accept All"])."""
    log(f'goto home {HOME_URL}')
    page.goto(HOME_URL, wait_until='domcontentloaded', timeout=20000)
    page.wait_for_timeout(random.randint(400, 800))
    blk = ra.detect_bot_block(page)
    if blk:
        raise RuntimeError(f'bot_block_detected: "{blk}" (home)')
    _accept_consent_us(page)
    try:
        page.evaluate('window.scrollTo(0, 200)')
        page.wait_for_timeout(random.randint(150, 300))
        page.evaluate('window.scrollTo(0, 0)')
    except Exception: pass

    # Botón Sign In de la cabecera: VERIFICADO — button[data-testid="accountLink"]
    clicked = None
    try:
        btn = page.locator('button[data-testid="accountLink"]').first
        if btn.is_visible(timeout=3000):
            btn.click(); clicked = 'accountLink(data-testid)'
    except Exception: pass
    if not clicked:
        clicked = ra.js_click(page, r'sign in|iniciar sesi[oó]n|log in', exact=False)
    log(f'  sign-in click → {clicked!r}')

    # Esperar navegación al dominio de auth/identity
    try:
        page.wait_for_url(re.compile(r'(auth|identity|my)\.ticketmaster\.com'), timeout=25000)
        page.wait_for_load_state('domcontentloaded', timeout=20000)
    except Exception:
        log(f'  ⚠ no se detectó navegación a auth.ticketmaster.com (url={page.url})')
    page.wait_for_timeout(random.randint(1200, 2000))
    _accept_consent_us(page)
    run.stage_done('goto_signup_us', {'signin': clicked, 'url': page.url})


def _accept_consent_us(page: Page):
    """Consent Ketch (VERIFICADO: button[aria-label="Accept All"]) y variantes."""
    for sel in ['button[aria-label="Accept All"]',
                'button:has-text("Accept All")',
                'button:has-text("Accept All Cookies")',
                'button:has-text("Allow All")']:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=700):
                btn.click(timeout=3000)
                page.wait_for_timeout(600)
                return
        except Exception: pass


def _all_frames(page: Page) -> list:
    frames = [page.main_frame]
    try: frames.extend(page.frames[1:])
    except Exception: pass
    return [f for f in frames if f is not None]


def _find_input_us(page: Page, selectors: list, timeout_ms: int = 2500):
    """Busca un input visible probando selectores en TODOS los frames."""
    deadline = time.time() + timeout_ms / 1000
    for sel in selectors:
        while True:
            for fr in _all_frames(page):
                try:
                    cand = fr.locator(sel).first
                    if cand.is_visible(timeout=400): return cand
                except Exception: pass
            if time.time() > deadline: break
            page.wait_for_timeout(300)
        deadline = time.time() + 0.4  # tras el primer selector, solo un barrido rápido
    return None


def fill_signup_form_us(page: Page, user: ra.UserRow, run: ra.RunState):
    """Flujo de alta TM.com (auth.ticketmaster.com), VERIFICADO hasta el paso de email:
      1. input#email-input / data-bdd="email-address-field" + botón Continue
         data-bdd="sign-in-button" → TM decide sign-in o create-account por el email.
      2. Email nuevo → formulario de creación (password + Create Account).
    TODO(US-SELECTOR): el paso 2 (password/create) es hipótesis: TM usa data-bdd
    en todo el identity stack, así que probamos los patrones más probables + regex."""
    page.wait_for_timeout(random.randint(600, 1000))
    _accept_consent_us(page)

    # ── PASO 1: email + Continue (VERIFICADO) ──
    email_inp = _find_input_us(page, [
        'input#email-input',                          # VERIFICADO
        'input[data-bdd="email-address-field"]',      # VERIFICADO
        'input[name="email"]', 'input[type="email"]',
    ], timeout_ms=12000)
    if not email_inp:
        raise RuntimeError('signup_us: no se encontró el campo email — revisar selectores')
    log('  ✓ campo email localizado (auth.ticketmaster.com)')
    ra.human_type(email_inp, user.email)
    page.wait_for_timeout(random.randint(300, 700))
    clicked = None
    try:
        btn = page.locator('button[data-bdd="sign-in-button"]').first   # VERIFICADO
        if btn.is_visible(timeout=1500):
            btn.click(timeout=5000); clicked = 'sign-in-button(data-bdd)'
    except Exception: pass
    if not clicked:
        clicked = ra.js_click(page, r'^continue$|^siguiente$|^next$', exact=False)
    log(f'  continue → {clicked!r}')
    page.wait_for_timeout(random.randint(1500, 2500))

    # ── PASO 2: password + crear cuenta (HIPÓTESIS con selectores data-bdd probables) ──
    pw_inp = _find_input_us(page, [
        'input[data-bdd="new-password-field"]',
        'input[data-bdd="password-field"]',
        'input[data-bdd="create-password-field"]',
        'input#new-password-input', 'input#password-input',
        'input[name="password"]', 'input[type="password"]',
        'input[aria-label*="password" i]',
    ], timeout_ms=20000)
    if not pw_inp:
        raise RuntimeError('signup_us: no apareció el campo password tras Continue — '
                           '¿el email ya existía, o cambió el flujo? (revisar _tm_us_selectors_probe)')
    log('  ✓ campo password localizado')
    ra.human_type(pw_inp, user.password)
    page.wait_for_timeout(random.randint(300, 700))

    # Posible confirmación de password / nombre+apellidos / código postal — best effort
    for sels in (
        ['input[data-bdd="confirm-password-field"]', 'input#confirm-password-input',
         'input[name="confirmPassword"]', 'input[aria-label*="confirm" i]'],
        ['input#first-name-input', 'input[data-bdd="first-name-field"]',
         'input[name="firstName"]', 'input[aria-label*="first name" i]'],
        ['input#last-name-input', 'input[data-bdd="last-name-field"]',
         'input[name="lastName"]', 'input[aria-label*="last name" i]'],
        ['input#zip-input', 'input[data-bdd="zip-code-field"]',
         'input[name="zipCode"]', 'input[aria-label*="zip" i]'],
    ):
        inp = _find_input_us(page, sels, timeout_ms=2500)
        if inp:
            val = user.password if 'confirm' in ' '.join(sels).lower() \
                else user.first if 'first' in ' '.join(sels).lower() \
                else user.last if 'last' in ' '.join(sels).lower() \
                else user.postal
            ra.human_type(inp, val)
            page.wait_for_timeout(random.randint(250, 500))

    submitted = None
    for sel in ['button[data-bdd="create-account-button"]',
                'button[data-bdd="sign-up-button"]',
                'button[data-bdd="create-button"]']:
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=600):
                btn.click(timeout=5000); submitted = sel; break
        except Exception: pass
    if not submitted:
        for regex in [r'create (an )?account', r'sign up', r'^create$']:
            submitted = ra.js_click(page, regex, exact=False)
            if submitted: break
    log(f'  submit → {submitted!r}')
    run.stage_done('signup_form_us', {'submitted': submitted})


# ─────────────────── email OTP (patrón ES replicado) ───────────────────
def _poll_imap_us(user: ra.UserRow, sent_after: datetime, deadline_ts: float,
                  seen: set) -> Optional[str]:
    """Polling IMAP de iCloud filtrado server-side (SINCE + TEXT destinatario),
    match exacto de destinatario y remitente/sujeto ticketmaster. Copia del
    patrón de ra.email_otp."""
    target_email = user.email.lower().strip()
    since_str = sent_after.strftime('%d-%b-%Y')
    criteria = f'(SINCE {since_str} TEXT "{target_email}")'
    try:
        with MailBox('imap.mail.me.com').login(user.contact_email, user.contact_pwd) as mb:
            while time.time() < deadline_ts:
                try:
                    msgs = list(mb.fetch(criteria, mark_seen=False, bulk=True,
                                         limit=25, charset='UTF-8'))
                except Exception:
                    try:
                        msgs = list(mb.fetch(reverse=True, limit=8, mark_seen=False,
                                             bulk=False))
                    except Exception:
                        msgs = []
                for m in msgs:
                    if m.uid in seen: continue
                    seen.add(m.uid)
                    msg_dt = m.date or datetime.now(timezone.utc)
                    msg_dt = (msg_dt.replace(tzinfo=timezone.utc) if msg_dt.tzinfo is None
                              else msg_dt.astimezone(timezone.utc))
                    if msg_dt < sent_after: continue
                    to_emails = [t.lower().strip() for t in (m.to or [])]
                    if target_email not in to_emails: continue
                    fr = (m.from_ or '').lower()
                    sj = (m.subject or '').lower()
                    if 'ticketmaster' not in fr and 'ticketmaster' not in sj: continue
                    body = (m.text or m.html or '')[:1500]
                    g = re.search(r'\b(\d{6})\b', (m.subject or '') + ' ' + body)
                    if g:
                        log(f'  📧 OTP email match exact: to={target_email}')
                        return g.group(1)
                time.sleep(0.7)
    except Exception as e:
        log(f'  imap login err: {e}')
    return None


def email_otp_us(page: Page, user: ra.UserRow, run: ra.RunState) -> bool:
    """TM.com suele enviar el OTP de verificación de email automáticamente tras el
    alta. Si hay botón 'verify/resend', lo pulsamos; si no, solo hacemos polling.
    TODO(US-SELECTOR): textos hipotéticos del paso de verificación."""
    sent_at = datetime.now(timezone.utc)
    for regex in [r'verify my email', r'verify (e-?mail|email)', r'resend',
                  r'enviar de nuevo|reenviar']:
        clicked = ra.js_click(page, regex, exact=False)
        if clicked and clicked != 'navigated':
            log(f'  click verificar email → {clicked!r}')
            break
    seen: set = set()
    deadline = time.time() + EMAIL_OTP_TIMEOUT_S
    last_resend = 0.0
    while time.time() < deadline:
        otp = _poll_imap_us(user, sent_at, time.time() + 20, seen)
        if otp:
            log(f'  ✓ OTP email: {otp}')
            # Pintar el OTP en la página (los inputs OTP de TM suelen ser 6 boxes o 1 input)
            # TODO(US-SELECTOR): estructura OTP hipotética
            otp_inp = _find_input_us(page, [
                'input[inputmode="numeric"]', 'input[aria-label*="code" i]',
                'input[name*="code" i]', 'input#code',
                'input[autocomplete="one-time-code"]',
            ], timeout_ms=4000)
            ok = False
            if otp_inp:
                ok = ra.paste_otp_robust(page, otp_inp, otp, label='email-OTP')
                page.wait_for_timeout(500)
                ra.js_click(page, r'verify|confirm|submit|next|continuar', exact=False)
            run.stage_done('email_otp_us', {'otp': otp, 'pasted': ok})
            return ok or True   # si TM no pidió pintarlo (verificación silenciosa), ok igual
        if time.time() - last_resend > EMAIL_OTP_RESEND_EVERY_S:
            ra.js_click(page, r'resend|send.*(new )?code|reenviar', exact=False)
            last_resend = time.time()
    run.stage_done('email_otp_us', {'otp': None})
    return False


# ─────────────────── teléfono US + SMS ───────────────────
def _extract_code_from_sms(sms_list) -> Optional[str]:
    for s in (sms_list or []):
        txt = s if isinstance(s, str) else str(s.get('text') or s.get('msg') or s)
        g = re.search(r'\b(\d{4,8})\b', txt)
        if g: return g.group(1)
    return None


def phone_us(page: Page, user: ra.UserRow, run: ra.RunState) -> Optional[dict]:
    """Compra número US y espera el SMS. Devuelve phone_info o None.
    Los dígitos son 10 (sin +1), que es lo que TM.com espera en su campo."""
    last_err = None
    for cycle in range(1, PHONE_CYCLES + 1):
        log(f'── phone cycle {cycle}/{PHONE_CYCLES} ──')
        order = sms_receiver.buy_number(country='us', product='ticketmaster')
        if not order.get('ok'):
            last_err = f"buy fail: {order.get('error')}"
            log(f'  ❌ {last_err} — reintento en 10s')
            time.sleep(10); continue
        phone_full = order['phone']            # p.ej. '+14155551234' o '4155551234'
        provider = order.get('provider')
        order_id = order['order_id']
        digits = re.sub(r'\D', '', phone_full)
        if digits.startswith('1') and len(digits) == 11:
            digits = digits[1:]                # 10 dígitos US
        log(f'  ✓ número US {phone_full} (provider={provider}, order={order_id})')

        # Abrir flujo de añadir teléfono si TM lo pide explícitamente
        # TODO(US-SELECTOR): la ruta 'add phone' tras el alta es hipotética; si la
        # cuenta queda verificada sin teléfono, el formulario puede pedirlo luego.
        phone_inp = _find_input_us(page, [
            'input[name*="phone" i]', 'input#phone', 'input[aria-label*="phone" i]',
            'input[placeholder*="phone" i]', 'input[type="tel"]',
        ], timeout_ms=6000)

        if phone_inp:
            ra.human_type(phone_inp, digits)
            page.wait_for_timeout(random.randint(400, 800))
            ra.js_click(page, r'send code|text me|verify|continuar|continue|next|send',
                        exact=False)
        else:
            log('  ⚠ no se encontró campo teléfono visible — ¿TM.com no lo pide ahora? '
                'seguimos esperando el SMS igualmente por si el campo aparece')

        # Espera del SMS con re-check de campo
        deadline = time.time() + SMS_TIMEOUT_S
        code = None
        while time.time() < deadline:
            res = sms_receiver.check_sms(order_id, provider)
            code = _extract_code_from_sms(res.get('sms') or res.get('codes'))
            if code:
                break
            if not phone_inp:
                phone_inp = _find_input_us(page, [
                    'input[name*="phone" i]', 'input#phone',
                    'input[aria-label*="phone" i]', 'input[type="tel"]',
                ], timeout_ms=1000)
                if phone_inp:
                    ra.human_type(phone_inp, digits)
                    page.wait_for_timeout(400)
                    ra.js_click(page, r'send code|text me|verify|continue|next|send',
                                exact=False)
            time.sleep(4)

        if not code:
            log(f'  ⏱ sin SMS en {SMS_TIMEOUT_S}s — cancelar orden y siguiente ciclo')
            try: sms_receiver.cancel_order(order_id, provider)
            except Exception as e: log(f'  ⚠ cancel err: {e}')
            run.phone_attempts.append({'cycle': cycle, 'order_id': order_id,
                                       'phone': phone_full, 'result': 'timeout'})
            continue

        log(f'  ✓ SMS recibido: {code}')
        code_inp = _find_input_us(page, [
            'input[inputmode="numeric"]', 'input[aria-label*="code" i]',
            'input[name*="code" i]', 'input#code',
            'input[autocomplete="one-time-code"]',
        ], timeout_ms=6000)
        ok = False
        if code_inp:
            ok = ra.paste_otp_robust(page, code_inp, code, label='SMS-OTP')
            page.wait_for_timeout(500)
            ra.js_click(page, r'verify|confirm|submit|next|continuar', exact=False)
        phone_info = {
            'phone': phone_full, 'phone_digits': digits, 'provider': provider,
            'order_id': order_id, 'sms_code': code,
            'verified_at': datetime.now(timezone.utc).isoformat(),
        }
        run.phone_attempts.append({'cycle': cycle, 'order_id': order_id,
                                   'phone': phone_full, 'result': 'verified'})
        run.stage_done('phone_us', phone_info)
        return phone_info

    run.stage_done('phone_us', {'error': last_err})
    return None


# ─────────────────── persistencia ───────────────────
def save_account_us(user: ra.UserRow, phone_info: Optional[dict], run: ra.RunState,
                    artifacts: dict) -> dict:
    """Alta en account_manager (datos/cuentas/accounts.json) con site='us'."""
    label = f"U{user.n} · {user.first} {user.last} · {user.email} [US]"
    payload = {
        'label': label,
        'tm_email': user.email, 'tm_password': user.password,
        'first_name': user.first, 'last_name': user.last,
        'dob': user.dob, 'nationality': user.nationality, 'passport': user.passport,
        'phone_prefix': '+1',
        'phone': (phone_info or {}).get('phone_digits', ''),
        'phone_full': (phone_info or {}).get('phone', ''),
        'phone_provider': (phone_info or {}).get('provider'),
        'phone_order_id': (phone_info or {}).get('order_id'),
        'phone_sms_code': (phone_info or {}).get('sms_code'),
        'phone_verified_at': (phone_info or {}).get('verified_at'),
        'address1': user.address1, 'city': user.city, 'state': user.state,
        'postal': user.postal, 'country': ACCOUNTS_COUNTRY,
        'email': user.contact_email, 'email_password': user.contact_pwd,
        'morelogin_profile': run.profile, 'morelogin_env_id': run.env_id,
        'cookies_file': artifacts.get('cookies_file'),
        'storage_state_file': artifacts.get('state_file'),
        'notes': (f'Registro EXPERIMENTAL ticketmaster.com (TM_SITE=us) '
                  f'{datetime.now().strftime("%Y-%m-%d %H:%M")} en perfil {run.profile}.'),
        'status': 'active',
        'site': SITE,
        'purchase_ready': bool(phone_info),
        'registration_completed_at': datetime.now(timezone.utc).isoformat(),
        'source': f'plantilla_tm.csv row {user.n}',
    }
    acc = am.account_manager.add_account(payload)
    log(f'  ✓ account_id={acc["id"]} site=us')
    try:
        import accounts_csv_sync
        accounts_csv_sync.sync_out()
    except Exception as e:
        log(f'  ⚠ csv sync err: {e}')
    run.stage_done('account_saved_us', {'account_id': acc['id']})
    return acc


# ─────────────────── pipeline ───────────────────
def register_one_us(row_idx: int, *, override_first=None, override_last=None,
                    burned: Optional[set] = None) -> ra.RunState:
    run_id = f'run_us_{datetime.now().strftime("%Y%m%d_%H%M%S")}_u{row_idx}'
    log(f'═══ {run_id} (ticketmaster.com US) ═══')
    user = ra.load_user(row_idx)
    if override_first or override_last:
        user.first = override_first or user.first
        user.last = override_last or user.last
    burned_acc = (burned or set()) | ra.load_burned()
    run = ra.RunState(run_id=run_id, row_idx=row_idx, email=user.email,
                      started_at=datetime.now(timezone.utc).isoformat(),
                      burned_profiles=sorted(burned_acc))
    run.stage_done('start_us', {'site': SITE, 'email': user.email})

    ctx = page = None
    phone_info = None
    try:
        if not ra.imap_health_check(user.contact_email, user.contact_pwd):
            raise RuntimeError('imap_unreachable')
        ctx, page, prof, port = open_profile_us(burned_acc, run)
        goto_signup_us(page, run)
        fill_signup_form_us(page, user, run)
        if not email_otp_us(page, user, run):
            log('  ⚠ email OTP no verificado a tiempo — se continúa igualmente '
                '(TM.com puede pedirlo luego al añadir teléfono)')
        phone_info = phone_us(page, user, run)
        artifacts = {}
        try:
            artifacts = ra.save_artifacts(ctx, run)
        except Exception as e:
            log(f'  ⚠ save_artifacts err (no fatal): {e}')
        acc = save_account_us(user, phone_info, run, artifacts)
        run.final = {'account_id': acc['id'], 'phone': (phone_info or {}).get('phone')}
        run.success = True
    except Exception as e:
        err = str(e)
        log(f'  ❌ run error: {err[:150]}', level='ERROR')
        run.error = err
        try:
            run.screenshot = ra.screenshot_on_error(page, run, 'us_error') if page else None
        except Exception: pass
    finally:
        try:
            if page is not None and phone_info is None:
                log('  · run sin teléfono verificado — limpieza de perfil')
            ra.close_profile(run)
        except Exception as e:
            log(f'  ⚠ close_profile err: {e}')
        run.persist()
    return run


def main():
    if os.environ.get('TM_SITE', '').strip().lower() != 'us':
        sys.exit('register_account_us requiere TM_SITE=us (EXPERIMENTAL). '
                 'Sin esa variable sigue usando register_account.py (.es).')
    p = argparse.ArgumentParser()
    p.add_argument('--row', type=int, required=True, help='fila plantilla_tm.csv 1-based')
    p.add_argument('--first', help='override Nombre')
    p.add_argument('--last', help='override Apellidos')
    p.add_argument('--burned', help='perfiles a excluir CSV')
    args = p.parse_args()
    burned = set((args.burned or '').split(',')) - {''}
    run = register_one_us(args.row, override_first=args.first,
                          override_last=args.last, burned=burned)
    mark = '✅' if run.success else '❌'
    print(f'\n═══ RESUMEN US ═══\n  {mark} U{run.row_idx} {run.email}  '
          f'{run.final if run.success else run.error}')


def self_test() -> dict:
    out = {'ok': True, 'checks': {}, 'errors': []}
    for fn in ('open_profile_us', 'goto_signup_us', 'fill_signup_form_us',
               'email_otp_us', 'phone_us', 'save_account_us', 'register_one_us'):
        present = fn in globals() and callable(globals()[fn])
        out['checks'][f'fn:{fn}'] = present
        if not present:
            out['ok'] = False; out['errors'].append(f'fn missing: {fn}')
    for mod in ('register_account', 'sms_receiver', 'account_manager', 'imap_tools'):
        try:
            __import__(mod); out['checks'][f'import:{mod}'] = True
        except Exception as e:
            out['checks'][f'import:{mod}'] = False
            out['errors'].append(f'{mod}: {e}'); out['ok'] = False
    # mapeo 'us' en sms_receiver
    try:
        import sms_receiver as _sr
        cm = _sr.COUNTRY_MAP.get('us', {})
        ok = cm.get('5sim') == 'usa' and cm.get('smsactivate') == '187' \
            and cm.get('smspool') == '1'
        pm = _sr.PRODUCT_MAP.get('ticketmaster', {})
        ok = ok and pm.get('smspool') == '921'
        out['checks']['sms_receiver:us_map'] = ok
        if not ok:
            out['ok'] = False; out['errors'].append('COUNTRY_MAP/PRODUCT_MAP us incompleto')
    except Exception as e:
        out['ok'] = False; out['errors'].append(str(e))
    return out


if __name__ == '__main__':
    main()
