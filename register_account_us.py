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
    # (VERIFICADO en captura real 15-dic: el form SIGN UP tiene First Name,
    # Last Name, Country of Residence (dropdown) y Zip/Postal Code)
    for sels, val in (
        (['input[data-bdd="confirm-password-field"]', 'input#confirm-password-input',
          'input[name="confirmPassword"]', 'input[aria-label*="confirm" i]'], user.password),
        (['input#first-name-input', 'input[data-bdd="first-name-field"]',
          'input[name="firstName"]', 'input[aria-label*="first name" i]',
          'input[placeholder*="first name" i]'], user.first),
        (['input#last-name-input', 'input[data-bdd="last-name-field"]',
          'input[name="lastName"]', 'input[aria-label*="last name" i]',
          'input[placeholder*="last name" i]'], user.last),
        (['input#zip-input', 'input[data-bdd="zip-code-field"]',
          'input[name="zipCode"]', 'input[aria-label*="zip" i]',
          'input[placeholder*="zip" i]'], user.postal),
    ):
        inp = _find_input_us(page, sels, timeout_ms=2500)
        if inp:
            ra.human_type(inp, val)
            page.wait_for_timeout(random.randint(250, 500))

    # ── Checkbox términos (VERIFICADO: botón "Next" queda disabled hasta marcarlo) ──
    _acknowledge_terms_us(page)
    page.wait_for_timeout(random.randint(300, 600))

    # ── Submit: botón "Next" (VERIFICADO) además de create-account ──
    submitted = None
    try:
        btn = page.get_by_role('button', name=re.compile(r'^next$', re.I)).first
        if btn.is_visible(timeout=1200):
            if not btn.is_enabled():
                log('  ⚠ botón Next aún disabled tras marcar checkbox — esperando 5s…')
                try: btn.wait_for(state='enabled', timeout=5000)
                except Exception: pass
                if not btn.is_enabled():
                    log('  ❌ Next sigue disabled — se intenta click igualmente (re-reporte)')
            btn.click(timeout=5000); submitted = 'Next'
    except Exception as e:
        log(f'  ⚠ click Next err: {str(e)[:80]}')
    if not submitted:
        for sel in ['button[data-bdd="create-account-button"]',
                    'button[data-bdd="sign-up-button"]',
                    'button[data-bdd="create-button"]']:
            try:
                btn = page.locator(sel).first
                if btn.is_visible(timeout=600):
                    btn.click(timeout=5000); submitted = sel; break
            except Exception: pass
    if not submitted:
        for regex in [r'^next$', r'create (an )?account', r'sign up', r'^create$']:
            submitted = ra.js_click(page, regex, exact=False)
            if submitted: break
    log(f'  submit → {submitted!r}')
    page.wait_for_timeout(random.randint(2500, 4000))
    # reCAPTCHA enterprise: normalmente invisible y auto-resuelta con el click real.
    # Si seguimos en auth con iframe recaptcha presente, esperamos y re-pulsamos Next 1 vez.
    try:
        if 'auth.ticketmaster.com' in (page.url or '') and page.evaluate(
                "() => !!document.querySelector('iframe[src*=\"recaptcha\"]')"):
            log('  · reCAPTCHA iframe presente post-Next — esperando resolución (6s)…')
            page.wait_for_timeout(6000)
            if 'auth.ticketmaster.com' in (page.url or ''):
                try:
                    page.get_by_role('button', name=re.compile(r'^next$', re.I)).first.click(timeout=4000)
                    log('  · re-click Next tras reCAPTCHA')
                    page.wait_for_timeout(3000)
                except Exception: pass
    except Exception: pass
    ok = _detect_signup_success(page)
    run.stage_done('signup_form_us', {'submitted': submitted, 'success': ok})
    return ok


def _acknowledge_terms_us(page: Page) -> bool:
    """Marca el checkbox 'I acknowledge… Terms of Use' del SIGN UP.
    VERIFICADO 15-dic: el botón Next queda disabled hasta marcarlo. Soporta
    checkbox nativo (input[type=checkbox]) y custom (click en label/elemento
    junto al texto 'acknowledge'/'Terms of Use'). Devuelve True si quedó marcado."""
    # 1) checkbox nativo cuyo label/padre mencione acknowledge/terms
    checked = page.evaluate(r"""() => {
      const boxes = Array.from(document.querySelectorAll('input[type=checkbox]'));
      const hit = boxes.find(b => {
        const lab = b.closest('label') || (b.id && document.querySelector(`label[for="${b.id}"]`))
                    || b.parentElement;
        const t = (lab ? lab.innerText : '') || b.getAttribute('aria-label') || '';
        return /acknowledge|terms of use|agree/i.test(t);
      });
      if (!hit) return null;
      if (!hit.checked) { hit.scrollIntoView({block:'center'}); hit.click(); }
      return hit.checked || hit.getAttribute('aria-checked') === 'true';
    }""")
    if checked:
        log('  ✓ checkbox términos marcado (input[type=checkbox])')
        return True
    # 2) custom checkbox: click en el elemento junto al texto acknowledge/terms
    clicked = page.evaluate(r"""() => {
      const els = Array.from(document.querySelectorAll('label, [role=checkbox], div, span'));
      const el = els.find(e => /i acknowledge|terms of use/i.test(e.innerText || '')
                 && (e.innerText || '').length < 400);
      if (!el) return null;
      const box = el.querySelector('[role=checkbox]') || el;
      box.scrollIntoView({block:'center'}); box.click();
      return true;
    }""")
    if clicked:
        page.wait_for_timeout(400)
        # verificación post-click
        st = page.evaluate(r"""() => {
          const b = document.querySelector('[role=checkbox][aria-checked]');
          return b ? b.getAttribute('aria-checked') : null;
        }""")
        log(f'  ✓ click custom checkbox términos (aria-checked={st})')
        return True
    log('  ⚠ no se localizó checkbox de términos — el submit puede quedar bloqueado')
    return False


def _detect_signup_success(page: Page, wait_s: int = 8) -> bool:
    """Heurística de éxito del alta: salir del dominio auth.ticketmaster.com
    (redirect a /member, myaccount o www), o ausencia de errores de formulario
    visibles tras el submit. No es infalible — si hay duda devuelve True cuando
    no hay error visible (la cuenta se guarda igual con status creado)."""
    deadline = time.time() + wait_s
    while time.time() < deadline:
        url = (page.url or '').lower()
        if 'auth.ticketmaster.com' not in url and 'sign-in' not in url:
            log(f'  ✓ signup: navegación fuera de auth ({url[:70]})')
            return True
        try:
            err = page.evaluate(r"""() => {
              const els = Array.from(document.querySelectorAll('[role="alert"], .error, [class*="Error"], [data-bdd*="error" i]'));
              for (const e of els) {
                const t = (e.innerText || '').trim();
                if (!t) continue;
                // Ignorar la checklist de requisitos de password ("Contain at least 12
                // characters / requirement met") — NO es un error (falso positico 15-dic)
                if (/requirement met|contain at least|include a|must contain/i.test(t) && !/error|invalid|incorrect/i.test(t)) continue;
                if (/error|invalid|incorrect|already (registered|exists|in use)|try again|failed|required|must be|doesn'?t match/i.test(t)) return t.slice(0, 140);
              }
              return '';
            }""")
            if err:
                log(f'  ⚠ signup: error visible → {err!r}')
                return False
        except Exception: pass
        page.wait_for_timeout(1000)
    # Seguimos en auth sin error visible: no concluyente, no bloqueamos el save.
    # Diagnóstico post-Next: reCAPTCHA enterprise invisible (ver probe: iframe
    # google.com/recaptcha/enterprise) suele resolverse sola al hacer click real;
    # si bloquea, el estado queda aquí para análisis.
    try:
        diag = page.evaluate(r"""() => ({
          url: location.href.slice(0, 120),
          recaptcha: !!document.querySelector('iframe[src*="recaptcha"]'),
          buttons: Array.from(document.querySelectorAll('button')).map(b =>
            ((b.innerText || '').trim() + (b.disabled ? ' [disabled]' : '')).slice(0, 40)),
          text: (document.body.innerText || '').slice(0, 400),
        })""")
        log(f'  · diag post-Next: {json.dumps(diag, ensure_ascii=False)[:400]}')
    except Exception: pass
    log('  ⚠ signup: sin redirect ni error tras 8s — se asume creada (no concluyente)')
    return True


# ─────────────────── verificación email tras el teléfono ───────────────────
def _verify_email_after_phone(page: Page, user: ra.UserRow, run: ra.RunState) -> bool:
    """Estrategia robusta (la pantalla ALMOST THERE puede haber desaparecido tras
    añadir el teléfono — TM a veces redirige a /member con la cuenta ya usable):
      (a) si "Verify My Email" sigue visible → click + email_otp_us.
      (b) si no, ir a /member y a la home buscando banners "Verify/Confirm your email".
      (c) si tampoco → email pendiente: devuelve False (la cuenta con teléfono
          verificado ya es válida; email_verified=False queda registrado)."""
    # (a) botón aún visible en la pantalla actual
    clicked = ra.js_click(page, r'verify my email', exact=False)
    if clicked and clicked != 'navigated':
        log(f'  ✓ "Verify My Email" visible post-teléfono → {clicked!r}')
        return email_otp_us(page, user, run)
    page.wait_for_timeout(1500)

    # (b) navegar a /member y home buscando prompts de verificación
    for url, label in (('https://www.ticketmaster.com/member', '/member'),
                       (HOME_URL, 'home')):
        try:
            if url not in (page.url or ''):
                page.goto(url, wait_until='domcontentloaded', timeout=20000)
                page.wait_for_timeout(random.randint(1500, 2500))
        except Exception as e:
            log(f'  ⚠ goto {label} err (no fatal): {str(e)[:80]}')
            continue
        try:
            found = page.evaluate(r"""() => {
              const els = Array.from(document.querySelectorAll('button,a,[role=button]'));
              const el = els.find(e => /verify (my|your) email|confirm (my|your) email/i.test((e.innerText||'').trim()) && !e.disabled);
              if (!el) return null;
              el.scrollIntoView({block:'center'}); el.click();
              return (el.innerText || '').trim().slice(0, 50);
            }""")
        except Exception:
            found = None
        if found:
            log(f'  ✓ prompt verificación email en {label} → {found!r}')
            page.wait_for_timeout(1500)
            return email_otp_us(page, user, run)
        log(f'  · sin prompt de verificación email en {label}')

    # (c) email pendiente
    log('  ⚠ verificación email no localizable — queda pendiente (email_verified=False)')
    run.stage_done('email_verify_after_phone', {'result': 'pending_not_found'})
    return False


_CONTINUE_FINAL_RE = r'continue|done|finish|start shopping|continue to my account'


def _continue_after_verified(page: Page, run: ra.RunState) -> Optional[str]:
    """PASO FINAL del interstitial: cuando ambos factores están verificados (o
    tras el último factor verificado), TM muestra un botón de continuación
    ('Continue|Done|Finish|Start Shopping|Continue to My Account'). Clickarlo y
    esperar hasta 15s la redirección fuera de auth.ticketmaster.com."""
    clicked = ra.js_click(page, _CONTINUE_FINAL_RE, exact=False)
    if not clicked or clicked == 'navigated':
        return None
    log(f'  ✓ click final "{clicked}" — esperando redirect fuera de auth…')
    deadline = time.time() + 15
    while time.time() < deadline:
        if 'auth.ticketmaster.com' not in (page.url or ''):
            break
        page.wait_for_timeout(500)
    log(f'  · url tras Continue: {page.url}')
    run.stage_done('continue_final', {'clicked': clicked, 'url': page.url})
    return clicked


# ─────────────────── email OTP ───────────────────
# Diagnóstico 15-dic (run_us_20261215_152306_u3): el OTP de TM.com NO usaba un
# remitente distinto — iCloud reescribe los from a no-reply_at_info_ticketmaster_*,
# igual que en .es. El matcher original se quedaba corto en: (a) regex fija de 6
# dígitos, (b) solo m.text (el código puede ir solo en HTML), (c) filtro de fecha
# estricto sin margen de skew de reloj, (d) cero telemetría de near-misses.
# Nuevo matcher: AGNÓSTICO al dominio (.com/.es/otro), 5-8 dígitos, text+html
# strippeado, margen de -120s, y log de cada candidato descartado.

def _strip_html(h: str) -> str:
    h = re.sub(r'(?is)<(script|style).*?</\1>', ' ', h or '')
    h = re.sub(r'(?s)<[^>]+>', ' ', h)
    h = re.sub(r'&nbsp;?', ' ', h)
    h = re.sub(r'\s+', ' ', h)
    return h


def _extract_otp_from_mail(subject: str, text: str, html: str) -> Optional[str]:
    """Busca el código OTP: preferimos dígitos 5-8 cerca de 'code/código' y fuera
    de URLs (los links de tracking de TM llevan números largos)."""
    plain = _strip_html(html)
    hay = f'{subject or ""} || {text or ""} || {plain}'
    # 1) dígitos precedidos/followed por palabra clave (ventana de 60 chars)
    for m in re.finditer(r'(.{0,60}?)\b(\d{5,8})\b(.{0,40}?)', hay):
        ctx = (m.group(1) + m.group(3)).lower()
        if re.search(r'code|c[oó]digo|verification|verificaci|confirm|one.?time', ctx) \
                and 'http' not in m.group(1)[-12:].lower():
            return m.group(2)
    # 2) fallback: primer número 5-8 dígitos que no parezca parte de URL/ID largo
    for m in re.finditer(r'\b(\d{5,8})\b', hay):
        seg = hay[max(0, m.start() - 10):m.end() + 10]
        if 'http' not in seg.lower() and not re.search(r'\d{9,}', seg.replace(m.group(1), '')):
            return m.group(1)
    return None


def _poll_imap_us(user: ra.UserRow, sent_after: datetime, deadline_ts: float,
                  seen: set, diag: list) -> Optional[str]:
    """Polling IMAP iCloud. Filtro fuerte = match EXACTO de destinatario (el alias
    es único por cuenta). El remitente se acepta si menciona ticketmaster en
    from/subject/body — válido para .com y .es; si el remitente es otro pero el
    asunto huele a código de verificación, también se acepta (con log)."""
    target_email = user.email.lower().strip()
    since_str = sent_after.strftime('%d-%b-%Y')
    criteria = f'(SINCE {since_str} TEXT "{target_email}")'
    sent_floor = sent_after.timestamp() - 120   # margen skew de reloj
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
                    if msg_dt.timestamp() < sent_floor: continue
                    to_emails = [t.lower().strip() for t in (m.to or [])]
                    if target_email not in to_emails:
                        diag.append({'uid': m.uid, 'skip': 'to_mismatch',
                                     'from': (m.from_ or '')[:60],
                                     'to': list(m.to or [])[:3],
                                     'subj': (m.subject or '')[:60], 'date': str(m.date)})
                        continue
                    fr = (m.from_ or '').lower()
                    sj = (m.subject or '').lower()
                    body_txt = (m.text or '')[:4000]
                    body_html = (m.html or '')[:8000]
                    tm_hint = ('ticketmaster' in fr or 'ticketmaster' in sj
                               or 'ticketmaster' in (body_txt + body_html).lower())
                    code_hint = re.search(r'code|c[oó]digo|verification|verificaci|autenticaci', sj)
                    if not tm_hint and not code_hint:
                        diag.append({'uid': m.uid, 'skip': 'not_tm',
                                     'from': (m.from_ or '')[:60],
                                     'subj': (m.subject or '')[:60], 'date': str(m.date)})
                        continue
                    otp = _extract_otp_from_mail(m.subject or '', body_txt, body_html)
                    if otp:
                        log(f'  📧 OTP email: to={target_email} from={fr[:40]} subj={sj[:40]}')
                        return otp
                    diag.append({'uid': m.uid, 'skip': 'no_code_extracted',
                                 'from': (m.from_ or '')[:60],
                                 'subj': (m.subject or '')[:60], 'date': str(m.date)})
                    log(f'  ⚠ mail TM sin código extraíble (uid={m.uid} subj={sj[:50]!r})')
                time.sleep(0.7)
    except Exception as e:
        log(f'  imap login err: {e}')
    return None


def email_otp_us(page: Page, user: ra.UserRow, run: ra.RunState) -> bool:
    """TM.com envía el OTP de verificación de email automáticamente tras el alta.
    Si hay botón 'verify/resend', lo pulsamos; si no, solo hacemos polling IMAP.
    Devuelve True si el OTP se recibió (y se pintó si había campo).
    TODO(US-SELECTOR): textos hipotéticos del paso de verificación."""
    sent_at = datetime.now(timezone.utc)
    for regex in [r'verify my email', r'verify (e-?mail|email)', r'resend',
                  r'enviar de nuevo|reenviar']:
        clicked = ra.js_click(page, regex, exact=False)
        if clicked and clicked != 'navigated':
            log(f'  click verificar email → {clicked!r}')
            break
    seen: set = set()
    diag: list = []
    deadline = time.time() + EMAIL_OTP_TIMEOUT_S
    last_resend = 0.0
    while time.time() < deadline:
        otp = _poll_imap_us(user, sent_at, time.time() + 20, seen, diag)
        if otp:
            log(f'  ✓ OTP email: {otp}')
            otp_sels = [
                'input[inputmode="numeric"]', 'input[aria-label*="code" i]',
                'input[name*="code" i]', 'input#code',
                'input[autocomplete="one-time-code"]',
            ]
            otp_inp = _find_input_us(page, otp_sels, timeout_ms=4000)
            if not otp_inp:
                log('  ⚠ input OTP no visible aún — esperando 10s y re-localizando…')
                page.wait_for_timeout(10000)
                otp_inp = _find_input_us(page, otp_sels, timeout_ms=4000)
            ok = False
            otp_inp2 = None
            if otp_inp:
                ok = ra.paste_otp_robust(page, otp_inp, otp, label='email-OTP')
                if not ok:
                    # R1: reintento 1 vez con input re-localizado tras 2s
                    log('  ↻ reintento pegado OTP email con input re-localizado (2s)…')
                    page.wait_for_timeout(2000)
                    otp_inp2 = _find_input_us(page, otp_sels, timeout_ms=4000)
                    if otp_inp2:
                        ok = ra.paste_otp_robust(page, otp_inp2, otp, label='email-OTP')
                page.wait_for_timeout(500)
                # Confirm DENTRO del modal (bug u16: no clickear el botón de la
                # sección de fondo) + verificación de cierre del modal; fallback Enter.
                clicked = _click_dialog_confirm(page, 'email-OTP')
                if not clicked:
                    try:
                        (otp_inp2 or otp_inp).press('Enter')
                        log('  ✓ fallback: Enter en input email-OTP')
                    except Exception: pass
            if not ok:
                # R1: OTP recibido pero NO pegado → NO verificación a ciega
                log('  ❌ OTP email recibido pero no quedó pegado tras reintento — '
                    'verificación NO contada')
                run.stage_done('email_otp_us', {'otp': otp, 'pasted': False,
                                                'diag': diag[-10:]})
                return False
            # VERIFICACIÓN PRIMARIA (sin reload): 8s + innerText — 'email verified'
            # = éxito; invalid/incorrect/try again = fallo; sin señal → reload-check.
            verified = _verify_factor_primary(page, run, 'email')
            if verified is False:
                log('  ⚠ email no verificado tras verify (señal de fallo) — reintento 1 vez')
                inp_r = _find_input_us(page, otp_sels, timeout_ms=6000)
                if inp_r and ra.paste_otp_robust(page, inp_r, otp, label='email-OTP(retry)'):
                    page.wait_for_timeout(500)
                    _click_dialog_confirm(page, 'email-OTP(retry)')
                    verified = _verify_factor_primary(page, run, 'email')
                else:
                    log('  ⚠ input OTP email no disponible para el reintento')
            if verified is False:
                log('  ❌ email sigue REQUIRED tras reload+reintento — email_verified=False')
                run.stage_done('email_otp_us', {'otp': otp, 'pasted': True,
                                                'confirmed': False, 'diag': diag[-10:]})
                return False
            run.stage_done('email_otp_us', {'otp': otp, 'pasted': True,
                                            'confirmed': True, 'diag': diag[-10:]})
            return True
        if time.time() - last_resend > EMAIL_OTP_RESEND_EVERY_S:
            ra.js_click(page, r'resend|send.*(new )?code|reenviar', exact=False)
            last_resend = time.time()
    log(f'  ⏱ email OTP no llegó en {EMAIL_OTP_TIMEOUT_S}s '
        f'({len(diag)} candidatos descartados — ver run json diag)')
    run.stage_done('email_otp_us', {'otp': None, 'diag': diag[-20:]})
    return False


# ─────────────────── teléfono US + SMS ───────────────────
def _extract_code_from_sms(sms_list) -> Optional[str]:
    """Extrae el código SMS con los patrones de contexto del flujo ES
    (ra._extract_tm_code): 'código/code/verification … 123456', etc., con
    fallback al primer \\d{4,8} si no hay contexto."""
    def _one(txt: str) -> Optional[str]:
        t = (txt or '').lower()
        if not t: return None
        for pat in (
            r'(?:c[oó]digo|code|verification|verificaci[oó]n)[\s\S]{0,30}?(\d{4,8})',
            r'(\d{4,8})[\s\S]{0,30}?(?:ticketmaster|tu c[oó]digo|tm)',
            r'\bticketmaster\b[\s\S]{0,30}?(\d{4,8})',
        ):
            m = re.search(pat, t)
            if m and 4 <= len(m.group(1)) <= 8:
                return m.group(1)
        nums = [n for n in re.findall(r'\b(\d{4,8})\b', t) if 4 <= len(n) <= 8]
        return nums[0] if nums else None

    for s in (sms_list or []):
        txt = s if isinstance(s, str) else str(s.get('text') or s.get('msg') or s.get('code') or s)
        c = _one(txt)
        if c: return c
    return None


_PHONE_INPUT_SELECTORS = [
    'input[name*="phone" i]', 'input#phone', 'input[aria-label*="phone" i]',
    'input[placeholder*="phone" i]', 'input[type="tel"]',
]


def _find_phone_input_us(page: Page, timeout_ms: int = 6000):
    return _find_input_us(page, _PHONE_INPUT_SELECTORS, timeout_ms=timeout_ms)


# ─────────────────── Add My Phone (pantalla ALMOST THERE) ───────────────────
# Pantalla "ALMOST THERE / VERIFY YOUR ACCOUNT" con botones "Verify My Email",
# "Add My Phone", "Cancel" (coexisten). Se ejecuta ANTES de la verificación de
# email: si el email se verifica primero, la pantalla desaparece (redirect a
# /member) y este paso se queda sin botón. La compra del número se hace SOLO
# tras localizar el campo de teléfono visible — nunca antes.
ADD_MY_PHONE_RE = r'add my phone|add phone|add a phone|añadir tel[eé]fono'
# VERIFICADO en diag vivo: el botón de envío del form ASVD es "Add Number"
# con data-bdd="asvd-submit-button" (Cancel = data-bdd="asvd-cancel-button");
# input teléfono: input[type=tel] (id ":r0:-input"); tras enviar aparece el
# input del código y el botón "Confirm Code".
SEND_CODE_RE = r'add number|send code|get code|text me|send(ing)? (the )?code'
SEND_CODE_SELECTOR = 'button[data-bdd="asvd-submit-button"], [data-bdd="asvd-submit-button"]'
RESEND_LINK_RE = r'resend|send (it )?again|send a new code|new code|get a new code'
SMS_POLL_INTERVAL_S = 2      # polling SMS (réplica flujo ES ~2s)
SMS_WAIT_TIMEOUT_S = 480     # timeout total de espera del SMS (~orden smspool 1200s)
SMS_RESEND_AT_S = 240        # tras 4 min sin SMS, 1 reenvío permitido si hay enlace
MAX_PHONE_NUMBERS = 2        # tras 2 números sin SMS: phone_verified=False y cerrar


def _click_dialog_confirm(page: Page, label: str = 'confirm') -> Optional[str]:
    """Click en el botón Confirm/Verify DENTRO del diálogo/modal visible.
    Bug real 15-dic (run_u16): el flujo clickeó 'Verify My Email' de la sección
    en vez del 'Confirm Code' del modal abierto, que quedó sin pulsar. Aquí el
    scope es SIEMPRE el dialog visible ([role=dialog]/modal), nunca la página
    de fondo. Tras el click, verifica que el modal se CERRÓ (5s); si sigue
    abierto, re-localiza el botón y re-clickea (máx 3 intentos en total)."""
    for attempt in range(1, 4):
        clicked = page.evaluate(r"""() => {
          const dlg = Array.from(document.querySelectorAll('[role="dialog"], [class*=modal], [class*=Modal]'))
            .find(e => e.offsetParent !== null && (e.offsetWidth > 50));
          const scope = dlg || document;
          const els = Array.from(scope.querySelectorAll('button, [role="button"]'))
            .filter(e => e.offsetParent !== null && !e.disabled);
          const re = /^(confirm code|verify code|confirm|verify)$/i;
          const el = els.find(e => re.test((e.innerText || '').trim()))
                  || els.find(e => /confirm code|verify code/i.test(e.innerText || ''));
          if (!el) return null;
          el.scrollIntoView({block: 'center'}); el.click();
          return (el.innerText || '').trim().slice(0, 40);
        }""")
        if clicked:
            log(f'  ✓ [{label}] click dentro del dialog → "{clicked}" (intento {attempt})')
            page.wait_for_timeout(5000)
            closed = page.evaluate(r"""() => {
              const dlg = Array.from(document.querySelectorAll('[role="dialog"], [class*=modal], [class*=Modal]'))
                .find(e => e.offsetParent !== null && (e.offsetWidth > 50));
              return !dlg;
            }""")
            if closed:
                log(f'  ✓ [{label}] modal cerrado')
                return clicked
            log(f'  ⚠ [{label}] modal sigue abierto tras el click — re-localizando botón…')
        else:
            log(f'  ⚠ [{label}] sin botón confirm en el dialog (intento {attempt})')
            page.wait_for_timeout(1500)
    log(f'  ❌ [{label}] el modal no se cerró tras 3 intentos')
    return None


def _human_type_verified(inp, text: str, label: str = '') -> bool:
    """Tipeo HUMANO carácter a carácter con verificación de input_value.
    NUNCA fill() JS (norma explícita del flujo US). Reintenta 1 vez."""
    text = str(text)
    import re as _re
    # Los inputs con máscara (p.ej. teléfono US) auto-formatean: "(225) 287-3779".
    # Para textos numéricos se compara por dígitos; el resto, comparación exacta.
    numeric = text.isdigit()
    for attempt in (1, 2):
        try:
            inp.click()
            for _ in range(len(inp.input_value() or '') + 3):
                inp.press('Backspace')
            ra.human_type(inp, text)
            got = (inp.input_value() or '').strip()
            ok = (_re.sub(r'\D', '', got) == text) if numeric else (got == text)
            if ok:
                log(f'  ✓ {label} tipeado y verificado (value="{got}")')
                return True
            log(f'  ⚠ {label} value="{got}" != "{text}" (intento {attempt})')
        except Exception as e:
            log(f'  ⚠ {label} type err: {str(e)[:80]}')
    return False


def _dump_ui_state(page: Page, label: str):
    """Vuelca al log el estado UI actual (url, botones visibles con data-bdd/
    data-testid/type/disabled, inputs visibles, primeros 500 chars del texto).
    Es el diag que necesitamos para conocer selectores reales cuando un click
    no matchea nada."""
    try:
        diag = page.evaluate(r"""() => ({
          url: location.href.slice(0, 150),
          buttons: Array.from(document.querySelectorAll('button, a, [role=button]'))
            .filter(e => e.offsetParent !== null)
            .map(e => ({t: (e.innerText || '').trim().slice(0, 60),
                        bdd: e.getAttribute('data-bdd'),
                        tid: e.getAttribute('data-testid'),
                        type: e.getAttribute('type'),
                        dis: !!e.disabled})).slice(0, 25),
          inputs: Array.from(document.querySelectorAll('input'))
            .filter(e => e.offsetParent !== null)
            .map(e => ({type: e.type, ph: e.getAttribute('placeholder'),
                        name: e.name, id: e.id})).slice(0, 20),
          text: (document.body.innerText || '').slice(0, 500),
        })""")
        log(f'  · DIAG[{label}]: {json.dumps(diag, ensure_ascii=False)[:1500]}')
    except Exception as e:
        log(f'  ⚠ diag err: {str(e)[:80]}')


_OK_FACTOR_RE = {
    'phone': r'phone.{0,25}verified|verified.{0,25}phone|number.{0,25}verified',
    'email': r'email.{0,25}verified|verified.{0,25}email',
}
_FAIL_TEXT_RE = r'invalid|incorrect|try again|c[oó]digo (no v[aá]lido|incorrecto)'


def _verify_factor_primary(page: Page, run: ra.RunState, kind: str) -> Optional[bool]:
    """Criterio PRIMARIO tras Confirm Code / Verify My Email (evidencia 15-dic:
    'Phone Verified' con check aparece SIN recargar; el reload del interstitial
    mostraba REQUIRED stale e interrumpía el flujo): espera 8s, lee innerText
    SIN recargar: éxito = texto '…verified' del factor; fallo = invalid/incorrect/
    try again. Solo si NO hay señal en ningún sentido → UN reload-check fallback."""
    page.wait_for_timeout(8000)
    try:
        shot_dir = os.path.join(ra.RUNS_DIR, 'screenshots')
        os.makedirs(shot_dir, exist_ok=True)
        shot_path = os.path.join(shot_dir, f'{run.run_id}_{kind}_wait.png')
        page.screenshot(path=shot_path)
        log(f'  📸 wait [{kind}]: {shot_path}')
    except Exception as e:
        log(f'  ⚠ wait screenshot err (no fatal): {str(e)[:70]}')
    try:
        body = (page.evaluate('()=>document.body.innerText') or '')[:3000]
    except Exception:
        body = ''
    low = body.lower()
    if re.search(_FAIL_TEXT_RE, low):
        _mini_diag(page, f'verify_{kind}', 'fail_text')
        return False
    if re.search(_OK_FACTOR_RE[kind], low):
        _mini_diag(page, f'verify_{kind}', 'verified_text')
        return True
    log('  · sin señal clara tras 8s — fallback: UN reload-check (el interstitial '
        'puede tener estado stale, pero confirmamos)')
    return _reload_factor_verified(page, kind)


def _reload_factor_verified(page: Page, kind: str) -> Optional[bool]:
    """FALLBACK tras la verificación sin reload: solo se usa cuando el innerText
    no da señal ni de éxito ni de fallo. OJO: el interstitial puede tener estado
    stale y mostrar REQUIRED engañoso (evidencia 15-dic) — el criterio primario
    es _verify_factor_primary. Devuelve True (SIN REQUIRED), False (sigue
    REQUIRED), None (indeterminable). Mini-diag siempre."""
    try:
        page.reload(wait_until='domcontentloaded', timeout=30000)
    except Exception as e:
        log(f'  ⚠ reload err (no fatal): {str(e)[:80]}')
        return None
    page.wait_for_timeout(3000)
    try:
        body = (page.evaluate('()=>document.body.innerText') or '')[:4000]
    except Exception:
        return None
    low = body.lower()
    word = r'phone|number|tel' if kind == 'phone' else r'email'
    required = bool(re.search(rf'{word}[\s\S]{{0,250}}?required', low)) or \
               bool(re.search(rf'required[\s\S]{{0,250}}?{word}', low))
    _mini_diag(page, f'reload_{kind}', 'no_required(OK)' if not required else 'STILL_REQUIRED')
    return not required


def _mini_diag(page: Page, label: str, outcome):
    """Volca 300 chars del innerText tras una confirmación (éxito o fallo)."""
    try:
        txt = (page.evaluate('()=>document.body.innerText') or '')[:300]
        log(f'  · DIAG[{label}] outcome={outcome}: {txt!r}')
    except Exception as e:
        log(f'  ⚠ mini-diag err: {str(e)[:60]}')


def _send_code_us(page: Page, phone_inp) -> Optional[str]:
    """Fallbacks de envío del código SMS cuando SEND_CODE_RE no matchea:
    (a) click en botón visible (no disabled) cuyo texto contenga
        send|code|text|continue|next|verify (excluyendo verify-my-email /
        add-my-phone para no salir del formulario);
    (b) foco en el input del teléfono + Enter;
    (c) re-localizar el formulario y repetir (a).
    Devuelve el texto del botón pulsado (o 'Enter'), None si todo falla."""
    for round_ in ('a', 'c'):
        if round_ == 'c':
            phone_inp = _find_phone_input_us(page, timeout_ms=5000) or phone_inp
            page.wait_for_timeout(800)
        hit = page.evaluate(r"""() => {
          const els = Array.from(document.querySelectorAll('button, a, [role=button]'))
            .filter(e => e.offsetParent !== null && !e.disabled);
          const el = els.find(e => {
            const t = (e.innerText || '').trim();
            return t.length > 0 && t.length < 60
                && /send|code|text|continue|next|verify/i.test(t)
                && !/verify my email|add my phone/i.test(t);
          });
          if (!el) return null;
          el.scrollIntoView({block: 'center'}); el.click();
          return (el.innerText || '').trim().slice(0, 60);
        }""")
        if hit:
            log(f'  ✓ send-code fallback ({round_}) → botón "{hit}"')
            return hit
        if round_ == 'a':
            try:
                if phone_inp:
                    phone_inp.click()
                    phone_inp.press('Enter')
                    log('  ✓ send-code fallback (b): Enter en input teléfono')
                    return 'Enter'
            except Exception as e:
                log(f'  ⚠ fallback Enter err: {str(e)[:60]}')
    return None


def phone_us(page: Page, user: ra.UserRow, run: ra.RunState) -> Optional[dict]:
    """PASO sobre la pantalla 'ALMOST THERE / VERIFY YOUR ACCOUNT' (recibe el page
    en el momento del click "Add My Phone" y opera sobre lo que venga después):
    compra número US → tipeo humano → Send Code → poll SMS (~2s, 1 reenvío, 480s)
    → tipeo humano código → Verify.
    Reglas: compra SOLO con campo visible; máx 2 números; fracaso → None
    (phone_verified=False; la cuenta sigue siendo válida)."""
    _accept_consent_us(page)   # limpiar overlay Ketch que intercepte clicks
    clicked = ra.js_click(page, ADD_MY_PHONE_RE, exact=False)
    if clicked == 'navigated':
        page.wait_for_timeout(2000)
        clicked = ra.js_click(page, ADD_MY_PHONE_RE, exact=False)
    if not clicked:
        log('  · pantalla sin botón "Add My Phone" — flujo distinto; no se compra '
            'número (phone_verified=False)')
        run.stage_done('phone_us', {'skipped': 'no_add_my_phone_button'})
        return None
    log(f'  ✓ click Add My Phone → {clicked!r}')
    page.wait_for_timeout(random.randint(900, 1600))
    _accept_consent_us(page)   # el banner Ketch puede aparecer también aquí

    # Localizar campo ANTES de comprar (norma: no quemar órdenes).
    # Si no aparece en 15s: re-click "Add My Phone" 1 vez (el primer click puede
    # perderse por el banner de consent/overlay) y esperar otros 10s.
    phone_inp = _find_phone_input_us(page, timeout_ms=15000)
    if not phone_inp:
        log('  ⚠ campo teléfono no visible en 15s — re-click "Add My Phone" (1 vez)')
        _accept_consent_us(page)
        re_clicked = ra.js_click(page, ADD_MY_PHONE_RE, exact=False)
        log(f'  · re-click Add My Phone → {re_clicked!r}')
        page.wait_for_timeout(random.randint(800, 1500))
        phone_inp = _find_phone_input_us(page, timeout_ms=10000)
    if not phone_inp:
        log('  ⚠ no apareció campo de teléfono tras re-click — no se compra número')
        _dump_ui_state(page, 'no_phone_field')
        run.stage_done('phone_us', {'skipped': 'no_phone_field'})
        return None
    log('  ✓ campo teléfono visible — se procede a la compra del número US')

    for cycle in range(1, MAX_PHONE_NUMBERS + 1):
        log(f'── phone cycle {cycle}/{MAX_PHONE_NUMBERS} ──')
        order = None
        for attempt in range(3):
            order = sms_receiver.buy_number(country='us', product='ticketmaster')
            if order.get('ok'):
                break
            log(f'  ❌ buy fail ({order.get("error")}) — reintento {attempt + 2}/3 en 10s')
            time.sleep(10)
        if not order or not order.get('ok'):
            run.stage_done('phone_us', {'error': f"buy fail: {(order or {}).get('error')}"})
            return None
        phone_full = order['phone']
        provider = order.get('provider')
        order_id = order['order_id']
        digits = re.sub(r'\D', '', phone_full)
        if digits.startswith('1') and len(digits) == 11:
            digits = digits[1:]                # 10 dígitos US
        log(f'  ✓ número US {phone_full} (provider={provider}, order={order_id})')

        if not _human_type_verified(phone_inp, digits, 'teléfono'):
            log('  ❌ no se pudo tipear el teléfono verificado — cancelar y siguiente ciclo')
            try: sms_receiver.cancel_order(order_id, provider)
            except Exception as e: log(f'  ⚠ cancel err: {e}')
            run.phone_attempts.append({'cycle': cycle, 'order_id': order_id,
                                       'phone': phone_full, 'result': 'type_fail'})
            continue

        page.wait_for_timeout(random.randint(400, 800))
        sent = None
        # 1) selector REAL verificado: data-bdd="asvd-submit-button" ("Add Number")
        try:
            btn = page.locator(SEND_CODE_SELECTOR).first
            if btn.is_visible(timeout=1000):
                btn.click(timeout=5000)
                sent = 'asvd-submit-button(Add Number)'
        except Exception: pass
        # 2) regex textos (add number | send code | …)
        if not sent:
            sent = ra.js_click(page, SEND_CODE_RE, exact=False)
        if sent and sent != 'navigated':
            log(f'  ✓ send code → {sent!r}')
        else:
            # Click de envío sin match: DIAG del estado + fallbacks (a/b/c)
            log('  ⚠ click Send Code → None — volcando DIAG y aplicando fallbacks')
            _dump_ui_state(page, 'send_code_none')
            sent = _send_code_us(page, phone_inp)
            if not sent:
                log('  ❌ send code falló tras fallbacks — se sigue esperando el SMS '
                    'por si el envío ocurrió de todas formas (diag ya volcado)')

        # Espera del SMS: polling ~2s, 1 reenvío a los 240s, timeout 480s
        deadline = time.time() + SMS_WAIT_TIMEOUT_S
        start = time.time()
        code = None
        resent = False
        while time.time() < deadline:
            res = sms_receiver.check_sms(order_id, provider)
            code = _extract_code_from_sms(res.get('sms') or res.get('codes'))
            if code:
                break
            if not resent and time.time() - start > SMS_RESEND_AT_S:
                r = ra.js_click(page, RESEND_LINK_RE, exact=False)
                if r:
                    resent = True
                    log(f'  ↻ reenvío de código solicitado → {r!r}')
            time.sleep(SMS_POLL_INTERVAL_S)

        if not code:
            # ÚLTIMO check pre-cancel (copia del flujo ES): el SMS puede llegar en
            # el instante del timeout y cancelar encima lo mataría.
            try:
                chk = sms_receiver.check_sms(order_id, provider)
                code = _extract_code_from_sms(chk.get('sms') or chk.get('codes'))
                if code:
                    log(f'  📱 SMS={code} capturado en último check pre-cancel')
            except Exception as e:
                log(f'  ⚠ último check pre-cancel err (no fatal): {e}')
        if not code:
            log(f'  ⏱ sin SMS en {SMS_WAIT_TIMEOUT_S}s — cancelar orden '
                f'{"(y último ciclo)" if cycle == MAX_PHONE_NUMBERS else "y siguiente número"}')
            try: sms_receiver.cancel_order(order_id, provider)
            except Exception as e: log(f'  ⚠ cancel err: {e}')
            run.phone_attempts.append({'cycle': cycle, 'order_id': order_id,
                                       'phone': phone_full, 'result': 'timeout'})
            continue

        log(f'  ✓ SMS recibido: {code}')
        code_sels = [
            'input[inputmode="numeric"]', 'input[aria-label*="code" i]',
            'input[name*="code" i]', 'input#code',
            'input[autocomplete="one-time-code"]',
        ]
        code_inp = _find_input_us(page, code_sels, timeout_ms=6000)
        if not code_inp:
            log('  ⚠ input código no visible aún — volcando DIAG, esperando 10s y '
                're-localizando…')
            _dump_ui_state(page, 'sms_code_input_missing')
            page.wait_for_timeout(10000)
            code_inp = _find_input_us(page, code_sels, timeout_ms=6000)
        ok_code = False
        code_inp2 = None
        if code_inp:
            ok_code = _human_type_verified(code_inp, code, 'SMS-OTP')
            if not ok_code:
                # R1: reintento 1 vez con input re-localizado tras 2s
                log('  ↻ reintento de pegado del código con input re-localizado (2s)…')
                page.wait_for_timeout(2000)
                code_inp2 = _find_input_us(page, code_sels, timeout_ms=4000)
                if code_inp2:
                    ok_code = _human_type_verified(code_inp2, code, 'SMS-OTP')
            page.wait_for_timeout(random.randint(400, 700))
            # Confirm DENTRO del modal ("Confirm Code") + verificación de cierre;
            # fallback Enter. (Bug u16: nunca clickear botones de la sección de fondo.)
            clicked = _click_dialog_confirm(page, 'SMS-OTP')
            if not clicked:
                try:
                    (code_inp2 or code_inp).press('Enter')
                    log('  ✓ fallback: Enter en input SMS')
                except Exception: pass
            # VERIFICACIÓN PRIMARIA (sin reload): 8s + innerText — 'phone verified'
            # = éxito; señal de fallo → reintento completo (el código puede seguir
            # válido); sin señal → fallback reload-check (puede ser stale).
            verified = _verify_factor_primary(page, run, 'phone')
            if verified is False:
                log('  ⚠ teléfono no verificado tras confirm (señal de fallo) — reintento 1 vez')
                inp_r = _find_input_us(page, code_sels, timeout_ms=6000)
                if inp_r and _human_type_verified(inp_r, code, 'SMS-OTP (retry)'):
                    page.wait_for_timeout(500)
                    _click_dialog_confirm(page, 'SMS-OTP(retry)')
                    verified = _verify_factor_primary(page, run, 'phone')
                else:
                    log('  ⚠ input código no disponible para el reintento')
            if verified is False:
                log('  ❌ teléfono sigue REQUIRED tras reload+reintento — '
                    'phone_verified=False (log honesto)')
                run.phone_attempts.append({'cycle': cycle, 'order_id': order_id,
                                           'phone': phone_full, 'result': 'code_rejected',
                                           'code': code})
                run.stage_done('phone_us', {'error': 'sms_still_required',
                                            'order_id': order_id, 'phone': phone_full})
                return None
        if not ok_code:
            # R1: pegado fallido tras reintento → phone_verified=False (la orden
            # ya recibió SMS y no es cancelable; se registra y se cierra).
            log('  ❌ código SMS no quedó tipeado tras reintento — phone_verified=False')
            run.phone_attempts.append({'cycle': cycle, 'order_id': order_id,
                                       'phone': phone_full, 'result': 'paste_fail',
                                       'code': code})
            run.stage_done('phone_us', {'error': 'sms_paste_failed', 'order_id': order_id,
                                        'phone': phone_full, 'code': code})
            return None
        phone_info = {
            'phone': phone_full, 'phone_digits': digits, 'provider': provider,
            'order_id': order_id, 'sms_code': code, 'phone_verified': True,
            'verified_at': datetime.now(timezone.utc).isoformat(),
        }
        run.phone_attempts.append({'cycle': cycle, 'order_id': order_id,
                                   'phone': phone_full, 'result': 'verified'})
        run.stage_done('phone_us', phone_info)
        return phone_info

    log('  ⏱ 2 números sin SMS — se abandona el teléfono (phone_verified=False; '
        'la cuenta email-verificada es válida)')
    run.stage_done('phone_us', {'error': 'sms_timeout_both_numbers'})
    return None


# ─────────────────── persistencia ───────────────────
def save_account_us(user: ra.UserRow, phone_info: Optional[dict], run: ra.RunState,
                    artifacts: dict, status: str = 'created_unverified') -> dict:
    """Alta inmediata en account_manager (datos/cuentas/accounts.json) con
    site='us'. Se llama EN CUANTO el submit de create-account tiene éxito — ANTES
    del email OTP y del teléfono — para no perder la cuenta si el proceso muere
    a mitad (lección 15-dic). status: 'created_unverified' o 'success'."""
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
        # email = ALIAS de la fila (bug 16-dic: se guardaba la madre en 'email'
        # y corrompía el campo para todo el sistema). La madre va aparte.
        'email': user.email,
        'icloud_mother': user.contact_email, 'email_password': user.contact_pwd,
        'morelogin_profile': run.profile, 'morelogin_env_id': run.env_id,
        'cookies_file': artifacts.get('cookies_file'),
        'storage_state_file': artifacts.get('state_file'),
        'notes': (f'Registro EXPERIMENTAL ticketmaster.com (TM_SITE=us) '
                  f'{datetime.now().strftime("%Y-%m-%d %H:%M")} en perfil {run.profile}.'),
        'status': status,
        'site': SITE,
        'phone_verified': False,
        'purchase_ready': bool(phone_info),
        'registration_completed_at': datetime.now(timezone.utc).isoformat(),
        'source': f'plantilla_tm.csv row {user.n}',
    }
    acc = am.account_manager.add_account(payload)
    log(f'  ✓ account_id={acc["id"]} site=us status={status}')
    try:
        import accounts_csv_sync
        accounts_csv_sync.sync_out()
    except Exception as e:
        log(f'  ⚠ csv sync err: {e}')
    run.stage_done('account_saved_us', {'account_id': acc['id'], 'status': status})
    return acc


def _dismiss_passkey_us(page: Page, run: ra.RunState) -> None:
    """Tras Continue/Done y la navegación a /member, TM puede mostrar
    'ADD A PASSKEY' con botón 'Not Right Now' — hay que pulsarlo para completar
    el redirect a www.ticketmaster.com. Hasta 2 rondas (puede haber segundo
    modal). Defensivo: si no aparece el botón, log y seguir."""
    for attempt in (1, 2):
        try:
            clicked = page.evaluate(r"""() => {
              const els = Array.from(document.querySelectorAll('button, a, [role=button], [role=link]'))
                .filter(e => e.offsetParent !== null && !e.disabled);
              const el = els.find(e => /not right now|maybe later|no thanks/i.test(e.innerText || '')
                     || /^\s*(skip|not now)\s*$/i.test(e.innerText || ''));
              if (!el) return null;
              el.scrollIntoView({block: 'center'}); el.click();
              return (el.innerText || '').trim().slice(0, 40);
            }""")
        except Exception as e:
            log(f'  ⚠ passkey dismiss err (no fatal): {str(e)[:60]}')
            return
        if not clicked:
            if attempt == 1:
                log('  · sin botón "Not Right Now"/skip — se sigue (defensivo)')
            return
        log(f'  ✓ passkey dismiss → "{clicked}" (ronda {attempt})')
        deadline = time.time() + 10
        while time.time() < deadline:
            u = page.url or ''
            if u.startswith('https://www.ticketmaster.com') \
                    and 'auth.' not in u and 'identity.' not in u:
                break
            page.wait_for_timeout(500)
        log(f'  · url tras dismiss: {page.url}')
        page.wait_for_timeout(1500)


# ─────────────────── método de pago (cuenta operativa para comprar) ───────────────────
# TODO(US-SELECTOR): la estructura de /member de TM.com y del form de tarjeta son
# hipótesis razonables (mismo identity stack, convención data-bdd). Cualquier
# fallo deja diag en el log para fijar selectores reales. NUNCA se hacen compras
# reales: solo añadir el método de pago. 3DS/banco → pending_3ds, no se resuelve.
_PAYMENT_LINK_RE = r'payment options|payment methods|my payments|billing|my cards|wallet'
# /member/payment_methods NO existe en TM.com (404). Candidatas directas:
_CARD_URLS = ('https://www.ticketmaster.com/myaccount/payment',
              'https://www.ticketmaster.com/myaccount',
              'https://account.ticketmaster.com')


def _payment_screenshot(run: ra.RunState, page) -> Optional[str]:
    try:
        shot_dir = os.path.join(ra.RUNS_DIR, 'screenshots')
        os.makedirs(shot_dir, exist_ok=True)
        p = os.path.join(shot_dir, f'{run.run_id}_payment.png')
        page.screenshot(path=p)
        log(f'  📸 payment: {p}')
        return p
    except Exception as e:
        log(f'  ⚠ payment screenshot err: {str(e)[:60]}')
        return None


def payment_setup_us(page: Page, user: ra.UserRow, run: ra.RunState) -> Optional[dict]:
    """Añade la tarjeta de la fila como método de pago con la sesión iniciada.
    Devuelve {'payment_added': True/False/'pending_3ds', 'card_last4': ...} o
    None si no se pudo ni intentar. TODO(US-SELECTOR): form hipotético."""
    last4 = re.sub(r'\D', '', user.card_number or '')[-4:] or None

    # 1) Localizar la gestión de métodos de pago.
    # Estrategia (evidencia: /member/payment_methods NO existe en TM.com; la home
    # de miembro enlaza "My Account" en el footer → página de cuenta → pagos):
    #   1. click "My Account" del footer (href a /myaccount o account.ticketmaster.com)
    #   2. en la página de cuenta, diag de links y click "Payment Options|…"
    #   3. URLs directas candidatas como último recurso (404 → siguiente)
    def _looks_like_payments(pg) -> bool:
        try:
            body = (pg.evaluate('()=>document.body.innerText') or '')[:1500].lower()
            if 'could not be found' in body or 'page you requested' in body:
                return False
            if re.search(r'payment|billing|wallet|card', (pg.url or '').lower()):
                return True
            return pg.locator('input[name*="card" i], input#card-number, '
                              'input[placeholder*="card" i], '
                              'text=/add (a )?(card|payment)/i').first.is_visible(timeout=1200)
        except Exception:
            return False

    found = None
    try:
        if 'ticketmaster.com' not in (page.url or ''):
            page.goto(HOME_URL, wait_until='domcontentloaded', timeout=20000)
            page.wait_for_timeout(2500)
        # (1) "My Account" del footer
        myacct = page.evaluate(r"""() => {
          const els = Array.from(document.querySelectorAll('footer a, a'))
            .filter(e => e.offsetParent !== null);
          const el = els.find(e => /^\s*my account\s*$/i.test((e.innerText || '').trim())
                 || /\/myaccount|account\.ticketmaster\.com/i.test(e.getAttribute('href') || ''));
          if (!el) return null;
          el.click(); return (el.innerText || '').trim().slice(0, 40);
        }""")
        if myacct:
            log(f'  ✓ footer "My Account" → "{myacct}"')
            page.wait_for_timeout(3500)
        # (2) link de pagos en la página de cuenta (con diag de links)
        pay_link = page.evaluate(rf"""() => {{
          const els = Array.from(document.querySelectorAll('a, button, [role=link], [role=button], [role=menuitem]'))
            .filter(e => e.offsetParent !== null && !e.disabled);
          const el = els.find(e => /{_PAYMENT_LINK_RE}/i.test(e.innerText || ''));
          if (!el) return null;
          el.click(); return (el.innerText || '').trim().slice(0, 50);
        }}""")
        if pay_link:
            log(f'  ✓ link pagos en cuenta → "{pay_link}"')
            page.wait_for_timeout(3000)
            found = pay_link
        else:
            log('  · sin link de pagos visible en la página de cuenta — links: '
                + str(page.evaluate(r"""() => Array.from(document.querySelectorAll('a'))
                    .filter(e => e.offsetParent !== null)
                    .map(e => (e.innerText || '').trim()).filter(t => t && t.length < 40)
                    .slice(0, 20)""")))
    except Exception as e:
        log(f'  ⚠ payment locate err: {str(e)[:80]}')
    # (3) URLs directas candidatas (la primera válida gana)
    if not found or not _looks_like_payments(page):
        for url in _CARD_URLS:
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=15000)
                page.wait_for_timeout(2500)
                if _looks_like_payments(page):
                    found = url
                    break
            except Exception:
                continue
    if not found:
        log('  ⚠ no se localizó la gestión de pagos — diag:')
        _dump_ui_state(page, 'payment_not_found')
        _payment_screenshot(run, page)
        run.stage_done('payment_setup_us', {'payment_added': False,
                                            'reason': 'payment_page_not_found'})
        return {'payment_added': False, 'card_last4': last4}

    # (4) Alta de tarjeta si no hay ninguna guardada. Los campos pueden vivir
    # dentro de un IFRAME de pasarela: _find_input_us ya busca en TODOS los
    # frames (incl. cross-origin, que playwright atraviesa con locator).
    add = ra.js_click(page, r'add (a )?(card|payment method)|add new card|add payment|\+ add',
                      exact=False)
    if add and add != 'navigated':
        log(f'  ✓ click alta tarjeta → {add!r}')
        page.wait_for_timeout(2000)
        try:   # la pasarela puede montar el iframe tarde
            page.wait_for_selector('iframe', timeout=5000)
            page.wait_for_timeout(1000)
        except Exception:
            pass

    # 2) Rellenar campos con tipeo humano verificado
    digits = re.sub(r'\D', '', user.card_number or '')
    fields = [
        (['input[name*="cardnumber" i]', 'input#card-number',
          'input[name*="card_number" i]', 'input[name*="cardNumber"]',
          'input[placeholder*="card number" i]', 'input[autocomplete="cc-number"]',
          'iframe input[name*="card" i]'], digits, 'card number'),
        (['input[name*="holder" i]', 'input#card-holder-name',
          'input[placeholder*="name on card" i]', 'input[autocomplete="cc-name"]',
          'input[name*="nameOnCard" i]'], user.card_holder, 'holder'),
        (['input[name*="cvv" i]', 'input#cvv', 'input[placeholder*="cvv" i]',
          'input[name*="csc" i]', 'input[autocomplete="cc-csc"]'],
         user.card_cvv, 'cvv'),
        (['input[name*="zip" i]', 'input#zip', 'input[placeholder*="zip" i]',
          'input[autocomplete="postal-code"]'], user.postal, 'zip'),
    ]
    filled = 0
    for sels, val, label in fields:
        if not val:
            continue
        inp = _find_input_us(page, sels, timeout_ms=4000)
        if inp and _human_type_verified(inp, val, f'card {label}'):
            filled += 1
    # Expiración: selects mes/año, o input único MM/AA
    exp_done = False
    for sels, val in (
        (['select[name*="month" i]', 'select#expiration-month',
          'select[autocomplete="cc-exp-month"]'], user.card_month),
        (['select[name*="year" i]', 'select#expiration-year',
          'select[autocomplete="cc-exp-year"]'], user.card_year),
    ):
        sel = None
        for s in sels:
            try:
                c = page.locator(s).first
                if c.is_visible(timeout=500):
                    sel = c; break
            except Exception:
                pass
        if sel is not None:
            ok = False
            for opt in ({'label': str(val)}, {'value': str(val)},
                        {'index': int(val) - 1 if str(val).isdigit() else 0}):
                try:
                    sel.select_option(**opt); ok = True; break
                except Exception:
                    pass
            exp_done = exp_done or ok
    if not exp_done:
        exp_inp = _find_input_us(page,
                                 ['input[name*="expir" i]', 'input[placeholder*="mm" i]',
                                  'input[autocomplete="cc-exp"]'], timeout_ms=3000)
        if exp_inp and user.card_month and user.card_year:
            exp = f'{int(user.card_month):02d}/{str(user.card_year)[-2:]}'
            exp_done = _human_type_verified(exp_inp, exp, 'card expiry')
    log(f'  · campos tarjeta: {filled}/4 + exp={"ok" if exp_done else "no"}')

    # 3) Guardar
    saved = ra.js_click(page, r'save card|save|add card|continue', exact=False)
    log(f'  save payment → {saved!r}')
    page.wait_for_timeout(6000)

    # 3DS / verificación bancaria: NO resolver — screenshot + pending_3ds
    try:
        is3ds = page.evaluate(r"""() => {
          if (document.querySelector('iframe[src*="3ds"], iframe[src*="acs"], iframe[id*="challenge"], iframe[name*="challenge"]')) return true;
          return /3-?d secure|verify with your bank|additional verification|authentication required/i.test(document.body.innerText || '');
        }""")
    except Exception:
        is3ds = False
    if is3ds:
        _payment_screenshot(run, page)
        log('  ⚠ verificación 3DS/banco detectada — NO se resuelve; payment_added=pending_3ds')
        run.stage_done('payment_setup_us', {'payment_added': 'pending_3ds',
                                            'card_last4': last4})
        return {'payment_added': 'pending_3ds', 'card_last4': last4}

    # 4) Verificar resultado: la tarjeta (últimos 4) visible en la lista
    try:
        body = (page.evaluate('()=>document.body.innerText') or '')[:4000]
        ok = bool(last4) and last4 in re.sub(r'[\s-]', '', body)
    except Exception:
        ok = False
    _payment_screenshot(run, page)
    if ok:
        log(f'  ✓ tarjeta ****{last4} visible en métodos de pago')
        run.stage_done('payment_setup_us', {'payment_added': True, 'card_last4': last4})
        return {'payment_added': True, 'card_last4': last4}
    log('  ⚠ tarjeta no confirmada en la lista — diag:')
    _dump_ui_state(page, 'payment_card_not_listed')
    run.stage_done('payment_setup_us', {'payment_added': False, 'card_last4': last4})
    return {'payment_added': False, 'card_last4': last4}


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
    acc = None
    phone_info = None
    email_verified = False
    try:
        if not ra.imap_health_check(user.contact_email, user.contact_pwd):
            raise RuntimeError('imap_unreachable')
        ctx, page, prof, port = open_profile_us(burned_acc, run)
        goto_signup_us(page, run)
        if not fill_signup_form_us(page, user, run):
            raise RuntimeError('signup_submit_failed: error de formulario visible tras submit')

        # 1) GUARDAR INMEDIATAMENTE tras el alta — status created_unverified.
        #    No esperar al OTP ni al teléfono: si el proceso muere, la cuenta existe.
        artifacts = {}
        try:
            artifacts = ra.save_artifacts(ctx, run)
        except Exception as e:
            log(f'  ⚠ save_artifacts err (no fatal): {e}')
        acc = save_account_us(user, None, run, artifacts, status='created_unverified')

        # 2) PANTALLA "ALMOST THERE / VERIFY YOUR ACCOUNT": los botones
        #    "Verify My Email" y "Add My Phone" COEXISTEN. Si verificamos el email
        #    PRIMERO, la pantalla desaparece (redirect a /member) y el paso de
        #    teléfono se queda sin botón. Por eso el orden es: PRIMERO teléfono,
        #    DESPUÉS email.
        phone_info = phone_us(page, user, run)

        # 3) Verificación email TRAS el teléfono: (a) botón "Verify My Email" si
        #    sigue visible; (b) si no, home/member buscando prompts de verificación;
        #    (c) si tampoco, email pendiente (email_verified=False; la cuenta con
        #    teléfono verificado ya es válida para compras).
        email_verified = _verify_email_after_phone(page, user, run)

        # 4) Guardado final: status success (para el orquestador) + campos reales.
        if acc:
            try:
                patch = {'status': 'success', 'email_verified': bool(email_verified),
                         'phone_verified': bool(phone_info)}
                if phone_info:
                    patch.update({
                        'phone_prefix': '+1',
                        'phone': phone_info['phone_digits'],
                        'phone_full': phone_info['phone'],
                        'phone_provider': phone_info['provider'],
                        'phone_order_id': phone_info['order_id'],
                        'phone_sms_code': phone_info['sms_code'],
                        'phone_verified_at': phone_info['verified_at'],
                        'purchase_ready': True,
                    })
                am.account_manager.update_account(acc['id'], patch)
                acc['status'] = 'success'
                log(f"  ✓ cuenta final: status=success email_verified={email_verified} "
                    f"phone_verified={bool(phone_info)}")
            except Exception as e:
                log(f'  ⚠ update final err: {e}')

        # 4b) Botón Continue/Done/Finish del interstitial (finaliza la cuenta).
        _continue_after_verified(page, run)

        # 5) FINAL INCONDICIONAL: navegar siempre a /member (el estado real de la
        #    sesión puede reflejarse solo fuera del interstitial), leer si hay
        #    sesión iniciada, screenshot DONE de ESE estado y persistir
        #    'member_accessible'.
        member_accessible = False
        try:
            page.goto('https://www.ticketmaster.com/member',
                      wait_until='domcontentloaded', timeout=20000)
        except Exception:
            try:
                page.goto(HOME_URL, wait_until='domcontentloaded', timeout=20000)
            except Exception as e2:
                log(f'  ⚠ goto member/home err (no fatal): {str(e2)[:60]}')
        page.wait_for_timeout(8000)
        try:
            body = (page.evaluate('()=>document.body.innerText') or '')[:1500]
            low = body.lower()
            signed_out = ('sign in/register' in low
                          or ('sign in' in low and 'sign out' not in low
                              and 'welcome back' not in low
                              and 'passkey' not in low))
            member_accessible = not signed_out
            _mini_diag(page, 'member_state', f'member_accessible={member_accessible}')
        except Exception as e:
            log(f'  ⚠ member state read err (no fatal): {str(e)[:60]}')

        # 5b) PASSKEY: "ADD A PASSKEY" → "Not Right Now" para completar el redirect
        #    a www.ticketmaster.com. Screenshot DONE va DESPUÉS (estado real final).
        try:
            _dismiss_passkey_us(page, run)
        except Exception as e:
            log(f'  ⚠ dismiss passkey err (no fatal): {str(e)[:60]}')

        # 6) MÉTODO DE PAGO: DESHABILITADO por orden expresa del usuario
        #    ("no quiero guardar tarjeta", 15-dic). La tarjeta se introduce en
        #    el checkout de cada compra. La función payment_setup_us se conserva
        #    en el módulo por si se reactiva, pero NO se invoca.
        payment_res = None
        if acc:
            try:
                patch = {'member_accessible': member_accessible}
                if payment_res:
                    pa = payment_res.get('payment_added')
                    if pa is True:
                        patch.update({'payment_added': True,
                                      'card_last4': payment_res.get('card_last4'),
                                      'purchase_ready': True})
                    elif pa:
                        patch.update({'payment_added': pa})
                    else:
                        patch.update({'payment_added': False})
                am.account_manager.update_account(acc['id'], patch)
            except Exception as e:
                log(f'  ⚠ update final err: {e}')
        try:
            shot_dir = os.path.join(ra.RUNS_DIR, 'screenshots')
            os.makedirs(shot_dir, exist_ok=True)
            shot_path = os.path.join(shot_dir, f'{run.run_id}_DONE.png')
            page.screenshot(path=shot_path)
            log(f'  📸 screenshot final: {shot_path}')
        except Exception as e:
            log(f'  ⚠ screenshot final err (no fatal): {str(e)[:80]}')
        usable = (bool(email_verified) and bool(phone_info)) or member_accessible
        log(f'🏁 CUENTA COMPLETA phone={(phone_info or {}).get("phone")} '
            f'email_verified={email_verified} phone_verified={bool(phone_info)} '
            f'member_accessible={member_accessible} '
            f'payment_added={(payment_res or {}).get("payment_added")} usable={usable}')
        page.wait_for_timeout(8000)

        run.final = {'account_id': acc['id'] if acc else None,
                     'status': (acc or {}).get('status'),
                     'email_verified': email_verified,
                     'phone_verified': bool(phone_info),
                     'phone': (phone_info or {}).get('phone')}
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
            ra.close_profile(run)
        except Exception as e:
            log(f'  ⚠ close_profile err: {e}')
        run.persist()
    # Línea canónica de éxito/fallo para el orquestador (_run_batch10 la busca
    # en el log del slot cuando TM_SITE=us — su verify interno es específico del
    # flujo ES y marcaba FAIL pese a cuentas guardadas con status=success).
    if run.success:
        print(f'✅ US-SUCCESS {run.email}', flush=True)
    else:
        print(f'❌ US-FAIL {run.email} {str(run.error)[:80]}', flush=True)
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
               'email_otp_us', 'phone_us', 'save_account_us', 'register_one_us',
               'payment_setup_us', '_verify_email_after_phone', '_send_code_us',
               '_dump_ui_state', '_reload_factor_verified', '_verify_factor_primary',
               '_continue_after_verified', '_click_dialog_confirm',
               '_dismiss_passkey_us', '_mini_diag'):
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
