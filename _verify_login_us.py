"""_verify_login_us.py — Verificación REAL de login de cuentas US en ticketmaster.com.

Solo lectura de datos + navegación: NO compra entradas, NO compra números,
NO registra nada. Hace login real (email+password desde plantilla_tm.csv)
en ticketmaster.com vía perfil Silent arrancado con silent_engine.

Uso: python _verify_login_us.py
Entrega por cuenta: login_ok | requiere_verificacion | fallo+motivo,
screenshot en datos/buy/runs/screenshots/login_check_<email>.png
"""
import csv
import json
import os
import re
import sys
import time
import traceback

os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import requests
from playwright.sync_api import sync_playwright

import silent_engine as se

TARGETS = [
    "grays_glade.03@icloud.com",
    "oafs_gimlets.7s@icloud.com",
    "cacti.barbels-4c@icloud.com",
]

SHOT_DIR = os.path.join("datos", "buy", "runs", "screenshots")
os.makedirs(SHOT_DIR, exist_ok=True)

RESULTS = []


def load_credentials():
    creds = {}
    with open("plantilla_tm.csv", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            em = (row.get("Email_TM") or "").strip()
            pw = (row.get("Password_TM") or "").strip()
            if em:
                creds[em] = pw
    return creds


def pw_connect(pw, handle):
    """Réplica mínima de register_account._pw_connect (sin _inject_cdp_stealth
    para no mutar el navegador: es una sesión de solo login/verificación)."""
    if isinstance(handle, int):
        v = requests.get(f"http://127.0.0.1:{handle}/json/version", timeout=8).json()
        return pw.chromium.connect_over_cdp(v["webSocketDebuggerUrl"])
    return pw.firefox.connect(handle)


def safe_shot(page, path):
    try:
        page.screenshot(path=path, timeout=15000)
        return True
    except Exception as e:
        print(f"    ⚠ screenshot falló: {e}")
        return False


def body_text(page) -> str:
    try:
        return page.evaluate("() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        return ""


USED_PROFILES: set = set()


def attempt_login(pw, email, password):
    """Un intento de login completo. Devuelve dict(resultado, detalle, shot)."""
    prof = se._pick_fresh_profile(country_code="US", quemados=set(USED_PROFILES))
    if not prof:
        return {"resultado": "fallo", "motivo": "no_hay_perfil_idle", "shot": None}
    label, env_id = prof["profile"], prof["env_id"]
    USED_PROFILES.add(label)
    page = None
    shot = os.path.join(SHOT_DIR, f"login_check_{email}.png")
    handle = None
    try:
        handle = se._start_profile(env_id)
        if not handle:
            return {"resultado": "fallo", "motivo": f"start_profile devolvió None ({label})",
                    "shot": None}
        print(f"  perfil {label} handle={handle if isinstance(handle,str) else 'cdp:'+str(handle)}")
        browser = pw_connect(pw, handle)
        try:
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(30000)

            shot = os.path.join(SHOT_DIR, f"login_check_{email}.png")
            diag = {"email": email, "profile": label, "steps": []}

            # 1. Home TM US
            page.goto("https://www.ticketmaster.com/", timeout=60000,
                      wait_until="domcontentloaded")
            page.wait_for_timeout(4000)
            url0 = page.url
            diag["steps"].append({"step": "home", "url": url0})
            safe_shot(page, shot.replace(".png", "_1_home.png"))

            # 2. Sign In (dismiss cookie banner primero)
            for txt in ("Accept All",):
                try:
                    el = page.get_by_role("button", name=txt).first
                    if el.is_visible(timeout=2000):
                        el.click(); page.wait_for_timeout(1500); break
                except Exception:
                    pass
            try:
                page.click('button[data-testid="accountLink"]', timeout=15000)
                page.wait_for_timeout(1500)
                # el botón abre menú desplegable: click "Sign In" dentro
                try:
                    page.click('button[data-testid="signin-test" i], '
                               'a[data-testid="signin-test" i], '
                               'role=button[name=/sign in/i]', timeout=4000)
                except Exception:
                    pass
            except Exception:
                # alternativas comunes
                clicked = False
                for sel in ('a[href*="signin"]', 'a[href*="/user/signin"]',
                            'role=link[name=/sign in/i]', 'text=/sign in/i'):
                    try:
                        page.click(sel, timeout=5000)
                        clicked = True
                        break
                    except Exception:
                        continue
                if not clicked:
                    print("    ⚠ no hubo click en Sign In; navegando a identity login")
                    try:
                        page.goto("https://identity.ticketmaster.com/login",
                                  timeout=30000)
                    except Exception:
                        pass
            page.wait_for_timeout(3000)

            # ¿Nos llevó a auth/identity? Si no, identity.ticketmaster.com/login directo.
            if not any(k in page.url for k in ("auth.ticketmaster.com",
                                               "identity.ticketmaster.com")):
                try:
                    page.goto("https://identity.ticketmaster.com/login",
                              timeout=30000)
                except Exception:
                    pass
                page.wait_for_timeout(3000)

            # 3. Email
            email_sel = None
            for sel in ('#email-input', 'input[name="email"]',
                        'input[type="email"]', 'input[autocomplete="username"]'):
                try:
                    page.wait_for_selector(sel, timeout=25000)
                    email_sel = sel
                    break
                except Exception:
                    continue
            if not email_sel:
                # puede que ya pida password directamente
                if page.locator('input[type="password"]').count() == 0:
                    raise RuntimeError(
                        "auth no mostró input de email; url=" + page.url)
            else:
                page.fill(email_sel, email)
            page.wait_for_timeout(800)
            safe_shot(page, shot.replace(".png", "_2_email.png"))
            try:
                page.click('button[data-testid=" CONTINUE-button" i], '
                           'button:has-text("Continue"), #login-submit, '
                           'button[type="submit"]', timeout=8000)
            except Exception:
                page.keyboard.press("Enter")
            page.wait_for_timeout(4000)
            diag["steps"].append({"step": "email_submitted", "url": page.url})

            # 4. Password
            page.wait_for_selector('input[type="password"]', timeout=20000)
            page.fill('input[type="password"]', password)
            page.wait_for_timeout(800)
            safe_shot(page, shot.replace(".png", "_3_password.png"))
            # si la pantalla es SIGN UP (no existe la cuenta), no enviar password
            if page.locator('text=/^SIGN UP$/i').count() > 0 or \
               page.locator('text=/First Name/i').count() > 0:
                diag.update({"final_url": page.url,
                             "resultado": "cuenta_no_registrada",
                             "motivo": "TM muestra formulario SIGN UP: el email no tiene cuenta en ticketmaster.com US"})
                with open(shot.replace(".png", "_diag.json"), "w", encoding="utf-8") as f:
                    json.dump(diag, f, ensure_ascii=False, indent=1)
                return {"resultado": "cuenta_no_registrada",
                        "motivo": "TM ofrece SIGN UP con ese email (cuenta inexistente en TM US)",
                        "shot": shot}
            try:
                page.click('button[data-testid="sign-in-button" i], '
                           'button:has-text("Sign In"), #login-submit, '
                           'button[type="submit"]', timeout=8000)
            except Exception:
                page.keyboard.press("Enter")
            # esperar navegación fuera de auth
            try:
                page.wait_for_url(lambda u: "auth.ticketmaster.com" not in u,
                                  timeout=30000)
            except Exception:
                pass
            page.wait_for_timeout(5000)

            # Pantalla de consentimiento post-login (checkbox email marketing)
            if page.locator('[data-bdd="consent-screen-email-checkbox"]').count() > 0:
                print("    ℹ pantalla de consentimiento post-login")
                try:
                    cb = page.locator('[data-bdd="consent-screen-email-checkbox"]')
                    if cb.is_checked():
                        cb.uncheck()
                    page.wait_for_timeout(500)
                except Exception:
                    pass
                safe_shot(page, shot.replace(".png", "_4b_consent.png"))
                try:
                    page.click('button:has-text("Continue"), '
                               'button:has-text("Submit"), '
                               'button[type="submit"]', timeout=8000)
                except Exception:
                    page.keyboard.press("Enter")
                try:
                    page.wait_for_url(lambda u: "auth.ticketmaster.com" not in u
                                      and "identity.ticketmaster.com" not in u,
                                      timeout=30000)
                except Exception:
                    pass
                page.wait_for_timeout(4000)
            diag["steps"].append({"step": "password_submitted", "url": page.url})

            final_url = page.url
            txt = body_text(page)
            safe_shot(page, shot.replace(".png", "_4_after_login.png"))

            # Post-password: TM puede quedarse en auth mostrando "WELCOME BACK
            # / ADD A PASSKEY" — sección post-login. Aceptar "Not Right Now"
            # para completar el intercambio de código y volver a www.
            if re.search(r"add a passkey|welcome back", txt, re.I):
                print("    ℹ post-login: pantalla ADD A PASSKEY — 'Not Right Now'")
                safe_shot(page, shot.replace(".png", "_5_passkey.png"))
                try:
                    page.click('button:has-text("Not Right Now")', timeout=8000)
                except Exception:
                    pass
                try:
                    page.wait_for_url(lambda u: "auth.ticketmaster.com" not in u,
                                      timeout=30000)
                except Exception:
                    pass
                page.wait_for_timeout(5000)
                final_url = page.url
                txt = body_text(page)
                safe_shot(page, shot.replace(".png", "_6_final.png"))

            result, motivo = classify(final_url, txt, email)
            diag.update({"final_url": final_url, "resultado": result, "motivo": motivo})
            with open(shot.replace(".png", "_diag.json"), "w", encoding="utf-8") as f:
                json.dump(diag, f, ensure_ascii=False, indent=1)
            return {"resultado": result, "motivo": motivo, "shot": shot}
        finally:
            try:
                browser.close()
            except Exception:
                pass
    except Exception as e:
        fail_shot = None
        if page is not None:
            fail_shot = shot.replace(".png", "_FAIL.png")
            safe_shot(page, fail_shot)
        return {"resultado": "fallo", "motivo": f"{type(e).__name__}: {e}",
                "shot": fail_shot, "trace": traceback.format_exc()[-800:]}
    finally:
        try:
            se._close_profile_clean(env_id, handle, label)
        except Exception:
            pass


def classify(url, txt, email):
    low = (url + " " + txt).lower()
    if re.search(r"add a passkey|welcome back", low):
        return "login_ok", "contraseña aceptada (pantalla post-login 'Welcome back / Add a passkey')"
    if re.search(r"verify your|verification code|code sent to|enter.*code|verif", low) and \
       re.search(r"email|phone|correo|teléfono", low):
        return "requiere_verificacion", "flujo pide verificación adicional (email/phone)"
    if "auth.ticketmaster.com" not in url:
        # sesión establecida en www.ticketmaster.com
        if re.search(r"incorrect|invalid|wrong|no coinciden|doesn't match", low):
            return "fallo", "TM redirigió fuera de auth pero con mensaje de credencial inválida"
        return "login_ok", f"sale de auth.ticketmaster.com → {url[:90]}"
    # seguimos en auth
    if re.search(r"incorrect|invalid|wrong password|account not found|no encontramos|doesn't match", low):
        return "fallo", "credencial inválida según TM"
    return "fallo", f"sigue en auth.ticketmaster.com sin sesión: {url[:90]}"


def main():
    creds = load_credentials()
    with sync_playwright() as pw:
        for email in TARGETS:
            password = creds.get(email)
            print(f"\n=== {email} ===")
            if not password:
                print("  ✗ no está en plantilla_tm.csv")
                RESULTS.append({"email": email, "resultado": "fallo",
                                "motivo": "no encontrado en plantilla_tm.csv", "shot": None})
                continue
            t0 = time.time()
            r = attempt_login(pw, email, password)
            if r["resultado"] == "fallo":
                print(f"  ⚠ reintento tras pausa (throttle TM?)…")
                time.sleep(20)
                r = attempt_login(pw, email, password)
                r["retry"] = True
            r["email"] = email
            r["duracion_s"] = round(time.time() - t0, 1)
            RESULTS.append(r)
            print(f"  → {r['resultado']}: {r['motivo']} ({r['duracion_s']}s)")
            time.sleep(3)

    print("\n===== RESUMEN =====")
    for r in RESULTS:
        print(f"{r['email']}\t{r['resultado']}\t{r['motivo']}\t{r.get('shot') or '-'}")
    with open(os.path.join(SHOT_DIR, "login_check_summary.json"), "w",
              encoding="utf-8") as f:
        json.dump(RESULTS, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
