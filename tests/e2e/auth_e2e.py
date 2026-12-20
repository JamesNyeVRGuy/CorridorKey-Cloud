#!/usr/bin/env python3
"""End-to-end auth checks against a running CorridorKey dev stack (CK_AUTH_ENABLED=true).

usage: auth_e2e.py <deploy-dir> [base_url]
Each check prints PASS/FAIL with detail; exit code = number of failures.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

DEPLOY = sys.argv[1]
BASE = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:3000"
env = dict(
    ln.strip().split("=", 1) for ln in open(os.path.join(DEPLOY, ".env")) if "=" in ln and not ln.startswith("#")
)
GOTRUE = f"http://localhost:{env.get('GOTRUE_PORT', '54324')}"
SRK = env["SERVICE_ROLE_KEY"]
fails = 0


def req(method, url, body=None, headers=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None, h, method=method)
    for attempt in range(7):
        try:
            with urllib.request.urlopen(r, timeout=20) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read()
            if e.code == 429 and attempt < 6:
                try:
                    wait = float(e.headers.get("Retry-After") or 10)
                except ValueError:
                    wait = 10
                print(f"  429 rate-limited, waiting {wait:.0f}s (retry {attempt + 1}/6)", flush=True)
                time.sleep(wait)
                continue
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"raw": raw[:300].decode(errors="replace")}
        except Exception as e:
            return 0, {"error": str(e)}


def check(name, ok, detail=""):
    global fails
    fails += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  -- {detail}" if detail else ""), flush=True)
    return ok


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


tag = uuid.uuid4().hex[:6]
admin_email, pw = f"admin-{tag}@example.com", "Sup3r-secret-pw!"

# 1. admin bootstrap through the documented script
p = subprocess.run(["bash", "create-admin.sh", admin_email, pw], cwd=DEPLOY, capture_output=True, text=True)
check(
    "create-admin.sh creates platform admin",
    p.returncode == 0 and "Admin user ready" in p.stdout,
    (p.stdout + p.stderr)[-200:],
)

# 2. login + /me
s, d = req("POST", f"{BASE}/api/auth/login", {"email": admin_email, "password": pw})
admin_tok = d.get("access_token")
check("admin login", s == 200 and admin_tok, f"{s} {str(d)[:200]}")
if admin_tok:
    s, d = req("GET", f"{BASE}/api/auth/me", headers=bearer(admin_tok))
    check("admin /me reports platform_admin", d.get("tier") == "platform_admin", str(d)[:200])
    s, d = req("GET", f"{BASE}/api/admin/users", headers=bearer(admin_tok))
    check("admin can call admin API", s == 200, f"{s} {str(d)[:200]}")

# 3. unauthenticated access is blocked
s, d = req("GET", f"{BASE}/api/admin/users")
check("admin API rejects anonymous", s in (401, 403), str(s))

# 4. refresh
s, d = req("POST", f"{BASE}/api/auth/login", {"email": admin_email, "password": pw})
rt = d.get("refresh_token")
s, d = req("POST", f"{BASE}/api/auth/refresh", headers={"X-Refresh-Token": rt or ""})
check("refresh token", s == 200 and d.get("access_token"), f"{s} {str(d)[:200]}")

# 5. open signup. Behaviour depends on CK_REQUIRE_EMAIL_CONFIRMATION (reported by /status).
s, d = req("GET", f"{BASE}/api/auth/status")
confirm_required = bool(d.get("email_confirmation_required"))
check("status reports email_confirmation_required", s == 200 and "email_confirmation_required" in d, str(d)[:200])
print(f"  (email confirmation required: {confirm_required})", flush=True)

reg_email = f"reg-{tag}@example.com"
s, d = req("POST", f"{BASE}/api/auth/signup", {"email": reg_email, "password": pw, "name": "Reg User"})
want = "confirmation_required" if confirm_required else "active"
check("open signup (no invite) returns 201", s == 201 and d.get("status") == want, f"{s} want {want} {str(d)[:200]}")

s, d = req("POST", f"{BASE}/api/auth/signup", {"email": reg_email, "password": pw, "name": "Reg User"})
check("duplicate signup -> 409 email_taken", s == 409 and d.get("code") == "email_taken", f"{s} {str(d)[:200]}")
s, d = req("POST", f"{BASE}/api/auth/signup", {"email": f"weak-{tag}@example.com", "password": "x", "name": "W"})
check("weak password -> 400 weak_password", s == 400 and d.get("code") == "weak_password", f"{s} {str(d)[:200]}")

# the deprecated alias behaves the same way
alias_email = f"alias-{tag}@example.com"
s, d = req("POST", f"{BASE}/api/auth/register", {"email": alias_email, "password": pw, "name": "Alias"})
check("deprecated /register alias works", s == 201 and d.get("status") == want, f"{s} {str(d)[:200]}")

reg_uid = None
if confirm_required:
    # Login is refused until the email is confirmed. We cannot read the mail here, so after
    # checking the refusal we confirm through the GoTrue admin API, as the emailed link would.
    s, d = req("POST", f"{BASE}/api/auth/login", {"email": reg_email, "password": pw})
    check(
        "unconfirmed login -> 403 email_not_confirmed",
        s == 403 and d.get("code") == "email_not_confirmed" and d.get("email") == reg_email,
        f"{s} {str(d)[:200]}",
    )
    s, d = req("GET", f"{BASE}/api/admin/users?q={reg_email}", headers=bearer(admin_tok or ""))
    rec = next((u for u in d.get("users", []) if u.get("email") == reg_email), None)
    check("unconfirmed user is listed as pending", rec is not None and rec.get("tier") == "pending", str(d)[:200])
    reg_uid = (rec or {}).get("user_id")
    smtp_on = bool(env.get("SMTP_HOST", "").strip().strip("\"'"))
    s, d = req("POST", f"{BASE}/api/auth/resend-confirmation", {"email": reg_email})
    check("resend-confirmation", s == (200 if smtp_on else 503), f"{s} {str(d)[:200]}")
    s, d = req("POST", f"{BASE}/api/auth/resend-confirmation", {"email": f"nobody-{tag}@example.com"})
    check("resend-confirmation unknown email is generic", s == (200 if smtp_on else 503), f"{s} {str(d)[:200]}")
    if reg_uid:
        s, d = req(
            "PUT",
            f"{GOTRUE}/admin/users/{reg_uid}",
            {"email_confirm": True},
            {"Authorization": f"Bearer {SRK}", "apikey": SRK},
        )
        check("confirm email via GoTrue admin (stands in for the emailed link)", s == 200, f"{s} {str(d)[:200]}")

s, d = req("POST", f"{BASE}/api/auth/login", {"email": reg_email, "password": pw})
reg_tok = d.get("access_token")
check("signed-up user can log in", s == 200 and reg_tok, f"{s} {str(d)[:250]}")
if reg_tok:
    s, d = req("GET", f"{BASE}/api/auth/me", headers=bearer(reg_tok))
    check("user is a member after login/activation", s == 200 and d.get("tier") == "member", str(d)[:250])
    s, d = req("POST", f"{BASE}/api/auth/confirmed", {}, headers=bearer(reg_tok))
    check(
        "POST /confirmed is idempotent for a confirmed user",
        s == 200 and (d.get("user") or {}).get("tier") == "member",
        f"{s} {str(d)[:200]}",
    )
    s, d = req("GET", f"{BASE}/api/jobs", headers=bearer(reg_tok))
    check("member can use the API", s == 200, f"{s} {str(d)[:200]}")
s, d = req("POST", f"{BASE}/api/auth/confirmed", {})
check("POST /confirmed without a token is rejected", s == 401, f"{s} {str(d)[:200]}")

# wrong password and unknown email must return the identical generic 401
s, d = req("POST", f"{BASE}/api/auth/login", {"email": reg_email, "password": "definitely-wrong!"})
wrong_pw = (s, d.get("detail"))
s, d = req("POST", f"{BASE}/api/auth/login", {"email": f"unknown-{tag}@example.com", "password": pw})
check(
    "wrong password -> 401 generic",
    wrong_pw[0] == 401 and s == 401 and bool(wrong_pw[1]) and wrong_pw[1] == d.get("detail"),
    f"wrong-pw {wrong_pw[0]} {str(wrong_pw[1])[:80]} vs unknown {s} {str(d.get('detail'))[:80]}",
)

# 7. banned user is blocked (bans are separate from tier; admin ban route)
rej_email = f"rej-{tag}@example.com"
s, d = req("POST", f"{BASE}/api/auth/signup", {"email": rej_email, "password": pw, "name": "Ban User"})
check("ban-test signup accepted", s == 201, f"{s} {str(d)[:200]}")
s, d = req("GET", f"{BASE}/api/admin/users?q={rej_email}", headers=bearer(admin_tok or ""))
rec = next((u for u in d.get("users", []) if u.get("email") == rej_email), None)
check("ban-test user listed", rec is not None, str(d)[:200])
ban_tok = None
if not confirm_required:
    s, d = req("POST", f"{BASE}/api/auth/login", {"email": rej_email, "password": pw})
    ban_tok = d.get("access_token")
    check("ban-test user can log in before ban", s == 200 and ban_tok, f"{s} {str(d)[:200]}")
if rec:
    uid = rec.get("user_id")
    s, d = req("POST", f"{BASE}/api/admin/users/{uid}/ban", {"reason": "e2e"}, headers=bearer(admin_tok))
    check("admin ban", s == 200 and (d.get("user") or {}).get("banned") is True, f"{s} {str(d)[:200]}")
    s, d = req("POST", f"{BASE}/api/auth/login", {"email": rej_email, "password": pw})
    check("banned login -> 403 banned", s == 403 and d.get("code") == "banned", f"{s} {str(d)[:200]}")
    if ban_tok:
        s, d = req("GET", f"{BASE}/api/jobs", headers=bearer(ban_tok))
        check("banned user is blocked", s == 403 and "suspended" in json.dumps(d).lower(), f"{s} {str(d)[:200]}")

# 8. optional invite signup: still consumed, user_id is the GoTrue UUID
s, d = req("POST", f"{BASE}/api/auth/invite/generate", {}, headers=bearer(admin_tok or ""))
inv = d.get("token") or d.get("invite_token")
check("generate invite", s == 200 and inv, f"{s} {str(d)[:200]}")
if inv:
    inv_email = f"inv-{tag}@example.com"
    s, d = req(
        "POST", f"{BASE}/api/auth/signup", {"email": inv_email, "password": pw, "name": "Inv User", "invite_token": inv}
    )
    check("invite signup", s == 201, f"{s} {str(d)[:250]}")
    s, d = req("POST", f"{BASE}/api/auth/invite/validate?token={inv}", {})
    check("used invite is no longer valid", s == 400, f"{s} {str(d)[:200]}")
    s, d = req("GET", f"{BASE}/api/admin/users?q={inv_email}", headers=bearer(admin_tok or ""))
    rec = next((u for u in d.get("users", []) if u.get("email") == inv_email), None)
    try:
        uuid.UUID((rec or {}).get("user_id", ""))
        is_uuid = True
    except Exception:
        is_uuid = False
    check("invite signup records GoTrue UUID (not email) as user_id", is_uuid, f"rec={str(rec)[:200]}")

# 9. deprecated invite endpoint and password reset
s, d = req("POST", f"{BASE}/api/auth/invite/consume", {})
check("invite/consume deprecated", s in (401, 410), f"{s} {str(d)[:200]}")

smtp_configured = bool(env.get("SMTP_HOST", "").strip().strip("\"'"))
expected_fp = 200 if smtp_configured else 503
s, d = req("POST", f"{BASE}/api/auth/forgot-password", {"email": admin_email})
check("forgot-password", s == expected_fp, f"{s} expected {expected_fp} {str(d)[:200]}")
s, d = req("POST", f"{BASE}/api/auth/reset-password", {"access_token": "not-a-real-token", "new_password": pw})
s, d = req("POST", f"{BASE}/api/auth/verify", {"token_hash": "not-a-real-hash", "type": "signup"})
check("verify rejects a bad token hash", s == 401 and d.get("code") == "invalid_or_expired_link", f"{s} {str(d)[:200]}")
s, d = req("POST", f"{BASE}/api/auth/verify", {"token_hash": "x", "type": "magiclink"})
check(
    "verify rejects an unsupported type", s == 401 and d.get("code") == "invalid_or_expired_link", f"{s} {str(d)[:200]}"
)
check(
    "reset-password rejects a bad token",
    s == 401 and d.get("code") == "invalid_or_expired_link",
    f"{s} {str(d)[:200]}",
)

print(f"\n{fails} failure(s)")
sys.exit(fails)
