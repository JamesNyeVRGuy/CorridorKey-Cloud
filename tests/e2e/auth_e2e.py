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

# 5. open registration -> confirmed user, can log in immediately as "pending"
reg_email = f"reg-{tag}@example.com"
s, d = req("POST", f"{BASE}/api/auth/register", {"email": reg_email, "password": pw, "name": "Reg User"})
check("open register accepted", s == 200, f"{s} {str(d)[:200]}")
s, d = req("POST", f"{BASE}/api/auth/login", {"email": reg_email, "password": pw})
reg_tok = d.get("access_token")
check("registered user can log in immediately", s == 200 and reg_tok, f"{s} {str(d)[:250]}")
if reg_tok:
    s, d = req("GET", f"{BASE}/api/auth/me", headers=bearer(reg_tok))
    check(
        "register leaves user pending with a queue position",
        s == 200 and d.get("tier") == "pending" and (d.get("queue_position") or 0) >= 1,
        str(d)[:250],
    )

# wrong password and unknown email must return the identical generic 401
s, d = req("POST", f"{BASE}/api/auth/login", {"email": reg_email, "password": "definitely-wrong!"})
wrong_pw = (s, d.get("detail"))
s, d = req("POST", f"{BASE}/api/auth/login", {"email": f"unknown-{tag}@example.com", "password": pw})
check(
    "wrong password -> 401 generic",
    wrong_pw[0] == 401 and s == 401 and bool(wrong_pw[1]) and wrong_pw[1] == d.get("detail"),
    f"wrong-pw {wrong_pw[0]} {str(wrong_pw[1])[:80]} vs unknown {s} {str(d.get('detail'))[:80]}",
)

# 6. approval flow: admin approves -> new logins carry the member tier
s, d = req("GET", f"{BASE}/api/admin/users/pending", headers=bearer(admin_tok or ""))
pend = d.get("users", d if isinstance(d, list) else [])
rec = next((u for u in pend if u.get("email") == reg_email), None)
check("registered user appears in pending list", rec is not None, str(d)[:200])
if rec:
    uid = rec.get("user_id") or rec.get("id")
    s, d = req("POST", f"{BASE}/api/admin/users/{uid}/approve", {}, headers=bearer(admin_tok))
    check("admin approve", s == 200, f"{s} {str(d)[:200]}")
    if reg_tok:
        s, d = req("GET", f"{BASE}/api/auth/me", headers=bearer(reg_tok))
        check("approved user /me shows member without re-login", d.get("tier") not in (None, "pending"), str(d)[:200])
        s, d = req("GET", f"{BASE}/api/jobs", headers=bearer(reg_tok))
        check("approved user can use API with existing token", s == 200, f"{s} {str(d)[:200]}")
s, d = req("POST", f"{BASE}/api/auth/login", {"email": reg_email, "password": pw})
tier = ((d.get("user") or {}).get("app_metadata") or {}).get("tier")
check("fresh login after approval carries member tier", tier == "member", f"{s} tier={tier!r} {str(d)[:200]}")

# 7. rejected user is blocked
rej_email = f"rej-{tag}@example.com"
s, d = req("POST", f"{BASE}/api/auth/register", {"email": rej_email, "password": pw, "name": "Reject User"})
check("second registration accepted", s == 200, f"{s} {str(d)[:200]}")
s, d = req("POST", f"{BASE}/api/auth/login", {"email": rej_email, "password": pw})
rej_tok = d.get("access_token")
check("second user can log in before rejection", s == 200 and rej_tok, f"{s} {str(d)[:200]}")
s, d = req("GET", f"{BASE}/api/admin/users/pending", headers=bearer(admin_tok or ""))
pend = d.get("users", d if isinstance(d, list) else [])
rec = next((u for u in pend if u.get("email") == rej_email), None)
check("second user appears in pending list", rec is not None, str(d)[:200])
if rec:
    uid = rec.get("user_id") or rec.get("id")
    s, d = req("POST", f"{BASE}/api/admin/users/{uid}/reject", headers=bearer(admin_tok))
    check("admin reject", s == 200, f"{s} {str(d)[:200]}")
if rej_tok:
    s, d = req("GET", f"{BASE}/api/jobs", headers=bearer(rej_tok))
    check("rejected user is blocked", s == 403 and "rejected" in json.dumps(d).lower(), f"{s} {str(d)[:200]}")

# 8. invite signup: is the local record keyed by the GoTrue user id?
s, d = req("POST", f"{BASE}/api/auth/invite/generate", {}, headers=bearer(admin_tok or ""))
inv = d.get("token") or d.get("invite_token")
check("generate invite", s == 200 and inv, f"{s} {str(d)[:200]}")
if inv:
    inv_email = f"inv-{tag}@example.com"
    s, d = req(
        "POST", f"{BASE}/api/auth/signup", {"email": inv_email, "password": pw, "name": "Inv User", "invite_token": inv}
    )
    check("invite signup", s == 200, f"{s} {str(d)[:250]}")
    if s == 200:
        uid = d.get("user_id", "")
        try:
            uuid.UUID(uid)
            is_uuid = True
        except Exception:
            is_uuid = False
        check("invite signup records GoTrue UUID (not email) as user_id", is_uuid, f"user_id={uid!r}")
    s, d = req("POST", f"{BASE}/api/auth/login", {"email": inv_email, "password": pw})
    check("invite user can log in", s == 200 and d.get("access_token"), f"{s} {str(d)[:200]}")

# 9. deprecated invite endpoint and password reset
s, d = req("POST", f"{BASE}/api/auth/invite/consume", {})
check("invite/consume deprecated", s in (401, 410), f"{s} {str(d)[:200]}")

smtp_configured = bool(env.get("SMTP_HOST", "").strip().strip("\"'"))
expected_fp = 200 if smtp_configured else 503
s, d = req("POST", f"{BASE}/api/auth/forgot-password", {"email": admin_email})
check("forgot-password", s == expected_fp, f"{s} expected {expected_fp} {str(d)[:200]}")

print(f"\n{fails} failure(s)")
sys.exit(fails)
