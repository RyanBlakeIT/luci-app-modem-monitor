#!/usr/bin/env python3
"""SB8200 login diagnostic. Run on the router: python3 sb8200_login_diag.py
Uses the installed modem-monitor's settings. Never prints the password or login token."""
import base64, http.cookiejar, importlib.machinery, re, sys, urllib.request

mm = importlib.machinery.SourceFileLoader("mm", "/usr/bin/modem-monitor").load_module()
cfg = mm.load_config()
host, user, pw = cfg["host"], cfg.get("username") or "admin", cfg.get("password") or ""
print("host %s  user %s  password set: %s (%d chars)" % (host, user, bool(pw), len(pw)))
cred = base64.b64encode(("%s:%s" % (user, pw)).encode()).decode()
ctx = mm.modem_ssl_context()
PAGE = "/cmconnectionstatus.html"


def clean(s):
    s = s.replace(cred, "<cred>").replace(pw, "<pw>") if pw else s
    return re.sub(r"\s+", " ", s)[:160]


def show(tag, r, body, tok=None):
    cookies = [c.split("=", 1)[0] for c in (r.headers.get_all("Set-Cookie") or [])]
    print("  %s: HTTP %s, %d bytes, cookies set: %s" % (tag, r.status, len(body), cookies or "none"))
    low = body.lower()
    if "downstream bonded" in low or "<td>locked</td>" in low.replace(" ", ""):
        print("    -> channel page")
    elif "<" not in body and 0 < len(body.strip()) < 200:
        print("    -> looks like a token (%d chars)" % len(body.strip()))
    else:
        if tok:
            body = body.replace(tok, "<tok>")
        print("    -> other page: %s" % clean(re.sub(r"<script.*?</script>", " ", body, flags=re.S)))


def get(url, cookie=None, extra=None):
    h = {"User-Agent": "Mozilla/5.0", "X-Requested-With": "XMLHttpRequest"}
    if cookie:
        h["Cookie"] = cookie
    h.update(extra or {})
    r = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx)).open(
        urllib.request.Request(url, headers=h), timeout=20)
    body = r.read().decode("utf-8", "replace")
    sid = None
    for c in r.headers.get_all("Set-Cookie") or []:
        m = re.match(r"\s*sessionId=([^;]*)", c)
        if m:
            sid = m.group(1)
    return r, body, sid


def attempt(name, first_visit, cookie_fmt):
    print("== %s" % name)
    try:
        sid = None
        if first_visit:
            sid = get("https://%s%s" % (host, PAGE))[2]
        r, body, s2 = get("https://%s%s?login_%s" % (host, PAGE, cred),
                          "sessionId=%s" % sid if sid else None, {"Authorization": "Basic " + cred})
        sid = s2 or sid
        show("login", r, body)
        tok = body.strip()
        if "<" in tok or not tok or len(tok) > 200:
            return
        r, body, _ = get("https://%s%s?ct_%s" % (host, PAGE, tok), cookie_fmt % {"sid": sid, "tok": tok})
        show("status", r, body, tok)
    except Exception as e:
        print("  error: %s" % clean(str(e)))


try:
    with urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx)).open(
            urllib.request.Request("https://%s%s" % (host, PAGE), headers={"User-Agent": "Mozilla/5.0"}), timeout=20) as r:
        show("no login", r, r.read().decode("utf-8", "replace"))
except Exception as e:
    print("  no-login error: %s" % clean(str(e)))
attempt("A: sessionId + credential", False, "sessionId=%(sid)s; credential=%(tok)s")
attempt("B: visit first, sessionId + credential", True, "sessionId=%(sid)s; credential=%(tok)s")
attempt("C: credential + sessionId (other order)", False, "credential=%(tok)s; sessionId=%(sid)s")
