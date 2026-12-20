#!/usr/bin/env python3
"""
modem-monitor - log Arris SURFboard S33 signal stats and event log on OpenWrt,
and build an HTML evidence report (signal levels, errors, T3/T4 timeouts,
reboots, outages, packet loss).

Commands:
  modem-monitor daemon   run forever (used by /etc/init.d/modem-monitor)
  modem-monitor poll     take one sample now
  modem-monitor report   rebuild the HTML report now
  modem-monitor resources [--json]   resource profile in use (full or lite) and what was detected
  modem-monitor test     log in to the modem and print what it returns
  modem-monitor test --raw   same, plus the raw HNAP responses
  modem-monitor sdr-pops [--json] [--refresh] [--appid N]   Valve SDR relay locations and addresses (for game server pings)
  modem-monitor outage-check [--json] [--save]   look up the ISP outage map for the configured ZIP code(s) now
  modem-monitor reboot-modem [--note "why"]   reboot the modem and log it
  modem-monitor mark "note" [--type T] [--time "YYYY-MM-DD HH:MM"] [--end ...]
                         add a maintenance-log entry (types: tech, modem-reboot,
                         router-change, wiring, isp-call, outage, other)
  modem-monitor maint-list [--json] | maint-edit ID [--type --time --end --note]
  modem-monitor maint-del ID | maint-confirm ID | maint-import FILE.csv
  modem-monitor update-check [--json] [--cached]   is a newer release on GitHub?
  modem-monitor update-install   download (verified) and install the newer release
  modem-monitor update-status    progress of a running install (JSON)
  modem-monitor summary [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--all]
                         one-page printable summary for a complaint (default: last 30 days);
                         disruption from planned work is left out unless --all
  modem-monitor alert-test   send a test notification to every configured alert channel
  modem-monitor trace [--status] [--json]   run a path trace now (MTR if installed), or show which tool is used
  modem-monitor weather [--fetch] [--json]   latest outdoor reading (fetch now with --fetch)
  modem-monitor credit [--month YYYY-MM] [--json]   outage totals and a credit-request letter
  modem-monitor backup   copy the data off the router now (see backup_dest)
  modem-monitor speedtest [--background] [--json]   run a speed test now (--last: recent results)
  modem-monitor digest [--day YYYY-MM-DD] [--send]   the daily summary (default: yesterday)
  modem-monitor compress gzip monthly data files older than last month (also done daily)
  modem-monitor export   bundle all data + diagnostics into one .zip
                         (MAC/public IP addresses masked; --full keeps them)

Settings live in UCI: /etc/config/modem_monitor (edit in LuCI under
Status > Cable Modem > Settings).
"""

import calendar
import csv
import glob
import gzip
import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from datetime import datetime, timedelta


def _ascii_idna_fallback():
    """OpenWrt's python3-light has no unicodedata (it is in python3-codecs, about
    1 MB), and without it Python can't look up any host name: socket and ssl
    always run names through the "idna" codec. Host names here are plain ASCII,
    for which IDNA encoding is the identity, so register an ASCII-only stand-in
    when the real codec is missing. With python3-codecs installed this does nothing."""
    import codecs
    try:
        codecs.lookup("idna")
        return
    except LookupError:
        pass

    def enc(s, errors="strict"):
        return s.encode("ascii", errors).lower(), len(s)

    def dec(b, errors="strict"):
        return bytes(b).decode("ascii", errors), len(b)

    info = codecs.CodecInfo(enc, dec, name="idna")
    codecs.register(lambda name: info if name == "idna" else None)


_ascii_idna_fallback()


# ---- translations -----------------------------------------------------------
# Catalogs are compiled from po/<lang>/modem-monitor.po at build time (see
# tools/i18n.py) into JSON tables: {msgid: text | [plural forms], "": {...}}.
# Missing strings fall back to English. Placeholders: %s / %d in order, or
# %1$s, %2$s ... so a translation can reorder them.

I18N_DIR = os.environ.get("MODEM_MONITOR_I18N_DIR", "/usr/share/modem-monitor/i18n")
_I18N = {"lang": "en", "t": {}, "plural": None}


def _plural_fn(expr):
    """Compiles a gettext Plural-Forms C expression (n % 10 == 1 && ... ? 0 : 1) safely."""
    toks = re.findall(r"\d+|n|&&|\|\||==|!=|<=|>=|[-+*/%<>!?:()]", expr)
    pos = [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def take():
        pos[0] += 1
        return toks[pos[0] - 1]

    def primary():
        t = take()
        if t == "(":
            v = ternary()
            take()
            return v
        if t == "!":
            a = primary()
            return lambda n: int(not a(n))
        if t == "-":
            a = primary()
            return lambda n: -a(n)
        if t == "n":
            return lambda n: n
        k = int(t)
        return lambda n: k

    ops = [("||",), ("&&",), ("==", "!="), ("<", ">", "<=", ">="), ("+", "-"), ("*", "/", "%")]
    impl = {"||": lambda a, b: int(bool(a or b)), "&&": lambda a, b: int(bool(a and b)),
            "==": lambda a, b: int(a == b), "!=": lambda a, b: int(a != b), "<": lambda a, b: int(a < b),
            ">": lambda a, b: int(a > b), "<=": lambda a, b: int(a <= b), ">=": lambda a, b: int(a >= b),
            "+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b,
            "/": lambda a, b: a // b if b else 0, "%": lambda a, b: a % b if b else 0}

    def level(i):
        if i == len(ops):
            return primary()
        left = level(i + 1)
        while peek() in ops[i]:
            f, right, l0 = impl[take()], level(i + 1), left
            left = (lambda f, l0, right: lambda n: f(l0(n), right(n)))(f, l0, right)
        return left

    def ternary():
        c = level(0)
        if peek() == "?":
            take()
            a = ternary()
            take()  # ':'
            b = ternary()
            return lambda n: a(n) if c(n) else b(n)
        return c

    try:
        fn = ternary()
        fn(1)
        return fn
    except Exception:
        return lambda n: int(n != 1)


def i18n_lang(cfg):
    """Language code for generated text: the "language" setting, or LuCI's language
    when that is auto. Returns e.g. "en", "zh-cn", "de"."""
    want = (cfg.get("language") or "auto").strip()
    if want == "auto":
        try:
            want = subprocess.run(["uci", "-q", "get", "luci.main.lang"], capture_output=True,
                                  text=True, timeout=5).stdout.strip() or "auto"
        except (OSError, subprocess.SubprocessError):
            want = "auto"
    lc = want.lower().replace("_", "-")
    return "en" if lc in ("", "auto", "en", "en-us") else lc


def i18n_langs():
    """Installed catalogs: {code: msgcount}."""
    out = {}
    try:
        for f in sorted(os.listdir(I18N_DIR)):
            if f.endswith(".json"):
                out[f[:-5]] = 0
    except OSError:
        pass
    return out


def i18n_init(cfg):
    lc = i18n_lang(cfg)
    if lc == _I18N["lang"] and (_I18N["t"] or lc == "en"):
        return
    table = {}
    for cand in (lc, lc.split("-")[0]):
        try:
            with open(os.path.join(I18N_DIR, cand + ".json"), encoding="utf-8") as f:
                table = json.load(f)
            break
        except (OSError, ValueError):
            continue
    meta = table.pop("", {}) if table else {}
    _I18N.update(lang=lc, t=table, rule=meta.get("plural", "(n != 1)"),
                 plural=_plural_fn(meta.get("plural", "(n != 1)")))


def fmt(s, *args):
    """%s/%d placeholders in order, or %1$s style to reorder; %% for a literal %."""
    it = iter(range(len(args)))

    def sub(m):
        if m.group(0) == "%%":
            return "%"
        i = int(m.group(1)) - 1 if m.group(1) else next(it, None)
        return "" if i is None or i >= len(args) else str(args[i])

    return re.sub(r"%(?:(\d+)\$)?[sdf%]", sub, s)


def _t(s):
    v = _I18N["t"].get(s)
    return v if isinstance(v, str) and v else s


def _nt(n, one, many):
    v = _I18N["t"].get(one)
    if isinstance(v, list) and v:
        try:
            i = int(_I18N["plural"](int(n)))
        except Exception:
            i = 0
        return v[min(max(i, 0), len(v) - 1)]
    return one if n == 1 else many


def _f(s, *args):
    return fmt(_t(s), *args)


def i18n_page(html, msgids_from=None):
    """Translates a generated page: {{text}} markers in its static HTML, the
    <html lang>, and embeds the catalog entries its script uses (/*__I18N__*/)."""
    tr = _I18N["t"]
    page = re.sub(r"\{\{(.+?)\}\}", lambda m: _t(m.group(1)), html, flags=re.S)
    if _I18N["lang"] != "en":
        page = page.replace('<html lang="en">', '<html lang="%s">' % _I18N["lang"], 1)
    src = msgids_from if msgids_from is not None else html
    sub = {k: v for k, v in tr.items() if k and k in src}
    blob = json.dumps({"t": sub, "plural": _I18N.get("rule", "(n != 1)")}, ensure_ascii=False,
                      separators=(",", ":")).replace("</", "<\\/")
    return page.replace("/*__I18N__*/null", blob)

VERSION = "1.9.7"
HNAP_NS = "http://purenetworks.com/HNAP1/"

DEFAULTS = {
    "enabled": "1",
    "host": "192.168.100.1",
    "username": "admin",
    "password": "",
    "interval": "300",
    "report_interval": "900",
    "data_dir": "/root/modem-monitor",
    "web_dir": "/tmp/modem-monitor-www",
    "ping_targets": "1.1.1.1 8.8.8.8",
    "ping_count": "5",
    "retention_days": "90",
    # Guideline ranges commonly published for DOCSIS 3.1 modems.
    # Your ISP's exact specs may differ; adjust in Settings.
    "us_power_min": "35",
    "us_power_max": "51",
    "ds_power_min": "-7",
    "ds_power_max": "7",
    "ds_snr_min": "33",
    "timeout": "15",
    "compress_old": "1",
    "nice": "10",               # CPU priority of the monitor (0 normal .. 19 lowest): routing comes first
    "resource_profile": "auto",
    "language": "auto",  # generated pages and alerts: auto (follow LuCI), en, or a language code  # auto / full / lite: how much memory to trade for speed
    "cpu_affinity": "",         # optional cores to run on, e.g. "2 3" to stay off the networking cores
    "hires_ping": "0",          # 1 ping per second for jitter / short dropouts
    "hires_target": "gateway",  # "gateway" (ISP first hop) or an address
    "hires_drop_min": "2",      # lost pings in a row that count as a dropout
    "channel_watch": "1",       # flag samples where locked channels went missing
    "daily_digest": "0",        # morning summary of yesterday via the alert channels
    "digest_hour": "8",
    "overview_tile": "1",       # tile on Status > Overview
    "alert_dropouts": "3",      # short dropouts in one sample before alerting
    "credit_enabled": "1",      # monthly outage totals + credit-request letter
    "credit_monthly_price": "", # your monthly bill, for the credit estimate
    "credit_name": "",
    "credit_account": "",
    "credit_address": "",
    "backup_enabled": "0",      # nightly copy of the data off the router
    "backup_dest": "",          # /mnt/share/modem-monitor or user@host:/path
    "backup_ssh_key": "/root/.ssh/id_dropbear",
    "backup_hour": "3",
    "speedtest_enabled": "0",   # daily speed test (uses data!)
    "speedtest_hour": "3",
    "speedtest_url": "https://speed.cloudflare.com",
    "speedtest_seconds": "10",
    "speedtest_max_mb": "250",  # per direction
    "plan_down": "",            # Mb/s you pay for (optional)
    "plan_up": "",   # gzip monthly files older than last month
    "modem_type": "auto",  # auto, s33 (HNAP: S33/S34), arris_html (SB8200/SB6183/SB6190), netgear
    "wan_device": "",  # empty = auto-detect from the 'wan' interface
    "update_check": "1",  # check GitHub for a newer release once a day
    "update_repo": "RyanBlakeIT/luci-app-modem-monitor",
    "isp_name": "",      # shown in the report, e.g. "Comcast"; empty = "your ISP"
    "report_title": "",  # custom report title; empty = "Cable modem signal report"
    "report_note": "",   # one line under the title, e.g. account / complaint reference
    # Echoed back with a reboot command (S33 Configuration page sends them);
    # read live from the modem first, these are only the fallback.
    "modem_eee": "0",
    "modem_led": "1",
    # Alerts: off until a channel is configured and alert_enabled=1
    "alert_enabled": "0",
    "alert_on": "outage reboot relock t3t4 uncorr us_power loss channels dropouts",
    "alert_ntfy_url": "",       # https://ntfy.sh/<topic>, a self-hosted URL, or just a topic name
    "alert_ntfy_token": "",
    "alert_pushover_user": "",
    "alert_pushover_token": "",
    "alert_telegram_token": "",
    "alert_telegram_chat": "",
    "alert_webhook_url": "",    # receives a JSON POST
    "alert_email_to": "",       # needs a working sendmail (e.g. msmtp)
    "alert_email_from": "",
    "alert_t3t4_count": "3",    # T3/T4 timeouts within an hour
    "alert_uncorr": "5000",     # uncorrectables in one sample
    "alert_loss": "20",         # % packet loss in one sample
    "alert_outage_polls": "2",  # failed samples in a row before "unreachable"
    "alert_cooldown_min": "60", # per alert type
    "gw_ping": "1",             # also ping the ISP gateway (first hop)
    "gw_target": "",            # empty = WAN default gateway
    "game_ping": "0",           # separate 1-second pings to a game server (e.g. a Valve SDR relay)
    "game_ping_target": "",     # IP or host name; overrides game_ping_pop
    "game_ping_appid": "730",   # Steam game whose Valve relays to use (730 = Counter-Strike 2)
    "game_ping_pop": "",        # Valve SDR point of presence (e.g. iad); its relay IPs are kept from Valve's list
    "game_ping_name": "",       # label shown on the report
    "outage_check": "0",        # look up the ISP's public outage map during packet loss
    "outage_provider": "breezeline",
    "outage_zip": "",           # ZIP code(s) to look up, comma or space separated
    "outage_address": "",       # service address, for maps that look up by address
    "outage_url": "",           # custom provider: status page URL
    "outage_phrase": "",        # custom provider: text that appears when there is no outage
    "trace_on_loss": "1",       # trace the path when packets are lost (max every 15 min): mtr, else traceroute
    "trace_rounds": "10",       # mtr probes per hop
    "weather_lat": "",          # outdoor weather from Open-Meteo; empty = off
    "weather_lon": "",
    "weather_unit": "C",        # C or F
    "prom_textfile": "",        # optional extra copy of metrics.txt (node-exporter textfile dir)
    "mqtt_host": "",            # MQTT / Home Assistant; needs mosquitto-client
    "mqtt_port": "1883",
    "mqtt_user": "",
    "mqtt_pass": "",
    "mqtt_tls": "0",
    "mqtt_topic": "modem_monitor",
    "mqtt_discovery": "1",
    "mqtt_discovery_prefix": "homeassistant",
}

LOGIN_BACKOFF_S = 1800  # after a failed login, wait 30 min (avoid modem lockout)


LOG_STDERR = "--json" in sys.argv  # keep stdout clean for machine-readable output


def log(msg):
    # stdout -> daemon.info under procd (stderr would show as daemon.err)
    out = sys.stderr if LOG_STDERR else sys.stdout
    out.write("modem-monitor: %s\n" % msg)
    out.flush()


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_config():
    cfg = _load_config()
    i18n_init(cfg)
    return cfg


def _load_config():
    cfg = dict(DEFAULTS)
    alt = os.environ.get("MODEM_MONITOR_CONF")
    if alt:  # simple key=value file, used for testing off-router
        with open(alt) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip()
        return cfg
    try:
        out = subprocess.run(["uci", "-q", "show", "modem_monitor.main"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    for line in out.splitlines():
        m = re.match(r"modem_monitor\.main\.(\w+)=(.*)$", line)
        if m:
            v = m.group(2)
            try:
                v = " ".join(shlex.split(v))  # handles 'a' and list values 'a' 'b'
            except ValueError:
                if len(v) >= 2 and v[0] == v[-1] == "'":
                    v = v[1:-1].replace("'\\''", "'")
            cfg[m.group(1)] = v
    return cfg


def fnum(cfg, key):
    """Numeric setting; empty or invalid values fall back to the default, or 0."""
    for v in (cfg.get(key), DEFAULTS.get(key)):
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return 0.0


# --------------------------------------------------------------------------
# State (session, dedup of event log, last counters)
# --------------------------------------------------------------------------

def state_path(cfg):
    return os.path.join(cfg["data_dir"], "state.json")


def load_state(cfg):
    try:
        with open(state_path(cfg)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(cfg, st):
    p = state_path(cfg)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


# --------------------------------------------------------------------------
# HNAP client for the Arris S33
# --------------------------------------------------------------------------

class ModemError(Exception):
    pass


class AuthError(ModemError):
    pass


class Unreachable(ModemError):
    pass


class S33:
    """HNAP JSON API used by the S33 web UI. Firmware differs in HMAC
    (older MD5, newer SHA-256) and http/https, so both are auto-detected
    and the working combination is remembered in state."""

    def __init__(self, cfg, st):
        self.host = cfg["host"]
        self.user = cfg["username"]
        self.password = cfg["password"]
        self.timeout = fnum(cfg, "timeout")
        self.st = st
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE

    @staticmethod
    def _hmac(key, msg, algo):
        return hmac.new(key.encode(), msg.encode(), getattr(hashlib, algo)).hexdigest().upper()

    def _auth_header(self, action, algo, pk):
        ts = str(int(time.time() * 1000) % 2000000000000)
        sig = self._hmac(pk or "withoutloginkey", ts + '"%s%s"' % (HNAP_NS, action), algo)
        return "%s %s" % (sig, ts)

    def _post(self, scheme, action, body, algo, uid=None, pk=None):
        base = "%s://%s" % (scheme, self.host)
        headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "Accept": "application/json",
            "SOAPACTION": '"%s%s"' % (HNAP_NS, action),
            "HNAP_AUTH": self._auth_header(action, algo, pk),
            "X-Requested-With": "XMLHttpRequest",
            "Referer": base + ("/Login.html" if action == "Login" else "/Cmconnectionstatus.html"),
        }
        if uid:
            headers["Cookie"] = "uid=%s; PrivateKey=%s" % (uid, pk)
        req = urllib.request.Request(base + "/HNAP1/", data=json.dumps(body).encode(),
                                     headers=headers, method="POST")
        kw = {"timeout": self.timeout}
        if scheme == "https":
            kw["context"] = self.ctx
        try:
            with urllib.request.urlopen(req, **kw) as r:
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise AuthError("HTTP %d" % e.code)
            raise ModemError("HTTP %d from modem" % e.code)
        except (urllib.error.URLError, OSError) as e:
            raise Unreachable("cannot reach modem at %s (%s)" % (base, getattr(e, "reason", e)))
        try:
            return json.loads(raw)
        except ValueError:
            raise ModemError("modem returned non-JSON (%d bytes)" % len(raw))

    def login(self):
        if not self.password:
            raise AuthError("no modem password set (Status > Cable Modem > Settings)")
        pwtag = hashlib.sha256(("%s:%s" % (self.user, self.password)).encode()).hexdigest()[:16]
        until = self.st.get("login_backoff_until", 0)
        if time.time() < until and self.st.get("login_backoff_pw") == pwtag:
            raise AuthError("login failed earlier; waiting until %s before retrying (avoids lockout)"
                            % datetime.fromtimestamp(until).strftime("%H:%M"))
        schemes = [self.st.get("scheme", "https")]
        schemes += [s for s in ("https", "http") if s not in schemes]
        algos = [self.st.get("algo", "sha256")]
        algos += [a for a in ("sha256", "md5") if a not in algos]
        last_err = None
        rejected = None
        reached = False
        for scheme in schemes:
            for algo in algos:
                got_challenge = False
                try:
                    r = self._post(scheme, "Login", {"Login": {
                        "Action": "request", "Username": self.user, "LoginPassword": "",
                        "Captcha": "", "PrivateLogin": "LoginPassword"}}, algo)
                    reached = True
                    lr = r.get("LoginResponse", {})
                    ch, pub, uid = lr.get("Challenge"), lr.get("PublicKey"), lr.get("Cookie")
                    if not (ch and pub):
                        last_err = AuthError("unexpected login challenge: %s" % json.dumps(lr)[:200])
                        continue
                    got_challenge = True
                    pk = self._hmac(pub + self.password, ch, algo)
                    lp = self._hmac(pk, ch, algo)
                    r = self._post(scheme, "Login", {"Login": {
                        "Action": "login", "Username": self.user, "LoginPassword": lp,
                        "Captcha": "", "PrivateLogin": "LoginPassword"}}, algo, uid, pk)
                    res = r.get("LoginResponse", {}).get("LoginResult")
                    if res == "OK":
                        self.st.update(scheme=scheme, algo=algo, uid=uid, private_key=pk)
                        self.st.pop("login_backoff_until", None)
                        return
                    rejected = AuthError("modem rejected login (%s)" % res)
                except Unreachable as e:
                    last_err = e
                    break  # nothing listening on this scheme; try the next one
                except ModemError as e:
                    reached = True
                    last_err = e
                    if got_challenge and not rejected:
                        rejected = AuthError("modem rejected login (%s)" % e)
        if reached:
            self.st["login_backoff_until"] = time.time() + LOGIN_BACKOFF_S
            self.st["login_backoff_pw"] = pwtag
            raise AuthError("login failed - check the modem password (%s)" % (rejected or last_err))
        raise last_err or ModemError("cannot reach modem")

    def call(self, actions):
        """GetMultipleHNAPs with session reuse; logs in again if the session expired."""
        body = {"GetMultipleHNAPs": {a: "" for a in actions}}
        for attempt in (0, 1):
            if not self.st.get("uid") or attempt == 1:
                self.login()
            try:
                r = self._post(self.st["scheme"], "GetMultipleHNAPs", body,
                               self.st["algo"], self.st["uid"], self.st["private_key"])
            except Unreachable:
                raise
            except ModemError:
                # Stale session (e.g. after a modem reboot) may come back as
                # 401/403/404/500 depending on firmware: log in again once.
                self.st.pop("uid", None)
                continue
            # Some firmware omits the GetMultipleHNAPsResponse wrapper.
            resp = r.get("GetMultipleHNAPsResponse") or r
            if any(a + "Response" in resp for a in actions) \
                    and str(resp.get("GetMultipleHNAPsResult", "OK")).upper() == "OK":
                return resp
            self.st.pop("uid", None)  # session expired / UN-AUTH
        raise AuthError("modem refused the status request after re-login")




def _s33_set(self, action, payload):
    """One HNAP Set action. Re-login only on an auth refusal, so a command is
    never sent twice."""
    for attempt in (0, 1):
        if not self.st.get("uid") or attempt == 1:
            self.login()
        try:
            return self._post(self.st["scheme"], action, {action: payload},
                              self.st["algo"], self.st["uid"], self.st["private_key"])
        except AuthError:
            self.st.pop("uid", None)
    raise AuthError("modem refused %s after re-login" % action)


S33.set = _s33_set


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def num(s):
    m = NUM_RE.search(str(s or ""))
    return float(m.group(0)) if m else None


def mhz(s):
    v = num(s)
    if v is None:
        return None
    return round(v / 1e6, 3) if v > 100000 else v


def parse_downstream(raw):
    out = []
    for e in (raw or "").split("|+|"):
        f = e.split("^")
        if len(f) < 9:
            continue
        out.append({"ch": f[3].strip() or f[0].strip(), "lock": f[1].strip(), "mod": f[2].strip(),
                    "freq": mhz(f[4]), "power": num(f[5]), "snr": num(f[6]),
                    "corr": int(num(f[7]) or 0), "uncorr": int(num(f[8]) or 0)})
    return out


def parse_upstream(raw):
    out = []
    for e in (raw or "").split("|+|"):
        f = e.split("^")
        if len(f) < 7:
            continue
        out.append({"ch": f[3].strip() or f[0].strip(), "lock": f[1].strip(), "mod": f[2].strip(),
                    "width": mhz(f[4]), "freq": mhz(f[5]), "power": num(f[6])})
    return out


UPTIME_RE = re.compile(r"(?:(\d+)\s*day[^\d]*)?(\d+)\s*h\s*:?\s*(\d+)\s*m\s*:?\s*(\d+)\s*s", re.I)


def parse_uptime(resp):
    for v in (resp or {}).values():
        m = UPTIME_RE.search(str(v))
        if m:
            d, h, mi, s = (int(x or 0) for x in m.groups())
            return d * 86400 + h * 3600 + mi * 60 + s
    return None


DATE_RE = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}$")
TIME_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")


def parse_events(resp):
    raw = ""
    for k, v in (resp or {}).items():
        if isinstance(v, str) and "^" in v and len(v) > len(raw):
            raw = v
    out = []
    for e in re.split(r"\}-\{|\|\+\|", raw):
        f = [x.strip() for x in e.strip("{} \n").split("^")]
        f = [x for x in f if x != ""]
        if not f:
            continue
        date = next((x for x in f if DATE_RE.match(x)), "")
        tm = next((x for x in f if TIME_RE.match(x)), "")
        msg = max(f, key=len)
        rest = f[1:] if len(f) >= 4 else f
        prio = next((x for x in reversed(rest) if x.isdigit() and len(x) == 1), "")
        out.append({"date": date, "time": tm, "prio": prio, "msg": msg})
    return out


def _parse_dt(ev):
    d, m, y = (int(x) for x in ev["date"].split("/"))
    if y < 100:
        y += 2000
    hh, mm, *ss = (int(x) for x in (ev["time"] or "0:0").split(":"))
    return datetime(y, m, d, hh, mm, ss[0] if ss else 0)


def boot_offset(ev):
    """Seconds since boot for entries logged before the modem set its clock
    (shown as 31/12/1969 19:00:xx or 1/1/1970 00:00:xx). None if dated."""
    try:
        t = _parse_dt(ev)
    except (ValueError, KeyError):
        return None
    if t.year >= 2020:
        return None
    # The modem shows its clock-not-set epoch either in local time
    # (31/12/1969 19:00 in US Eastern) or in UTC (1/1/1970 00:00), and can switch
    # after a reboot. Use whichever reading gives the smallest offset.
    return _boot_offset_from(t)


def _boot_offset_from(t):
    offs = [int((t - base).total_seconds()) for base in (
        datetime(1970, 1, 1, 0, 0, 0) - timedelta(seconds=_utc_offset()),  # local rendering
        datetime(1970, 1, 1, 0, 0, 0),                                      # UTC rendering
        datetime(1969, 12, 31, 19, 0, 0))]                                  # US Eastern
    offs = [o for o in offs if 0 <= o < 7 * 86400]
    return min(offs) if offs else 0


def _old_boot_offset(ev):
    """The pre-1.1.3 calculation, used to repair timestamps it produced."""
    t = _parse_dt(ev)
    for base in (datetime(1969, 12, 31, 19, 0, 0), datetime(1970, 1, 1, 0, 0, 0)):
        off = (t - base).total_seconds()
        if 0 <= off < 7 * 86400:
            return int(off)
    return 0


def _utc_offset():
    """Router's current offset from UTC in seconds (e.g. -18000 for EST)."""
    return time.localtime().tm_gmtoff or 0


MODEM_TIME_FORMATS = ("%a %b %d %H:%M:%S %Y", "%a %b %d %H:%M:%S %Z %Y", "%Y-%m-%d %H:%M:%S",
                      "%d/%m/%Y %H:%M:%S", "%m/%d/%Y %H:%M:%S", "%Y/%m/%d %H:%M:%S",
                      "%a, %d %b %Y %H:%M:%S", "%d %b %Y %H:%M:%S")


def _try_ts(ev):
    try:
        return _parse_dt(ev).timestamp()
    except (ValueError, KeyError):
        return 0


def modem_clock_offset(conninfo, now):
    """Seconds the modem's displayed clock runs ahead of the router's local
    clock (0 = local time, +18000 = UTC while the router is on EST), rounded to
    15 minutes. None if the modem doesn't report a readable time."""
    for k, v in (conninfo or {}).items():
        if not isinstance(v, str) or "time" not in k.lower() or "up" in k.lower():
            continue
        txt = " ".join(v.replace("\xa0", " ").split())
        for f in MODEM_TIME_FORMATS:
            try:
                t = datetime.strptime(txt, f)
            except ValueError:
                continue
            if t.year < 2020:
                return None  # clock not set yet
            off = time.mktime(t.timetuple()) - now
            off = int(round(off / 900.0) * 900)
            return off if abs(off) <= 14 * 3600 else None
    return None


def event_ts(ev, fallback, boot_ts=None, clock_offset=0):
    """Modem log date is D/M/YYYY in the modem's display clock, which may be
    local time or UTC (clock_offset). Entries from before the modem's clock was
    set are placed at boot time + offset (boot time comes from uptime)."""
    off = boot_offset(ev)
    if off is not None:
        return int(boot_ts + off) if boot_ts else int(fallback)
    try:
        t = _parse_dt(ev).timestamp() - (clock_offset or 0)
        return int(min(t, fallback))
    except (ValueError, KeyError):
        return int(fallback)


def event_key(ev, boot_ts, clock_offset=0, fallback=0):
    """Identify an entry by its real moment + message, so the same entry shown
    in a different clock format (local vs UTC) isn't stored twice."""
    return "%d|%s" % (event_ts(ev, fallback, boot_ts, clock_offset), ev["msg"])


def migrate_113(cfg, st, clock_offset):
    """Repair events.csv written before 1.1.3: pre-clock entries shown as
    1/1/1970 were placed hours late, and entries re-rendered in UTC after a
    modem reboot were stored twice. Re-key the seen-list by real time."""
    if st.get("migrated_113"):
        return
    path = os.path.join(cfg["data_dir"], "events.csv")
    rows = []
    if os.path.exists(path):
        with open(path, newline="") as f:
            rows = list(csv.DictReader(f))
    now = time.time()
    utc_shift = -_utc_offset()  # how far a UTC rendering runs ahead of local
    for r in rows:
        ev = {"date": r.get("modem_date", ""), "time": r.get("modem_time", ""), "msg": r.get("message", "")}
        try:
            t = _parse_dt(ev)
        except (ValueError, KeyError):
            continue
        ts = int(r["ts"])
        if t.year < 2020:
            ts = ts - _old_boot_offset(ev) + _boot_offset_from(t)
        elif ts > now + 600:
            ts -= clock_offset if clock_offset else utc_shift  # future = UTC-rendered
        r["ts"] = ts
        r["type"] = classify(ev["msg"])
    # Drop UTC re-renderings of entries already stored in local time, then exact duplicates
    have = {(int(r["ts"]), r["message"]) for r in rows}
    keep, seen = [], set()
    for r in sorted(rows, key=lambda x: int(x["ts"])):
        ts, msg = int(r["ts"]), r["message"]
        dated = not r.get("modem_date", "").endswith(("1969", "1970"))
        if dated and utc_shift and any((ts - utc_shift + d, msg) in have for d in (-2, -1, 0, 1, 2)):
            continue
        if (ts, msg) in seen:
            continue
        seen.add((ts, msg))
        r["time"] = _fmt(ts)
        keep.append(r)
    if rows:
        tmp = path + ".tmp"
        with open(tmp, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=EVENT_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(keep)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        log("repaired event log: %d entries kept, %d duplicates or mis-timed copies removed"
            % (len(keep), len(rows) - len(keep)))
    st["seen_events"] = ["%d|%s" % (int(r["ts"]), r["message"]) for r in keep][-3000:]
    st["migrated_113"] = 1


def migrate_102(cfg, st, boot_ts):
    """v1.0.1 stamped pre-clock entries with the time they were first read.
    Re-stamp them from the boot time and re-key them (current boot assumed)."""
    if st.get("migrated_102") or not boot_ts:
        return
    path = os.path.join(cfg["data_dir"], "events.csv")
    if os.path.exists(path):
        with open(path, newline="") as f:
            rows = list(csv.DictReader(f))
        changed = 0
        for r in rows:
            ev = {"date": r.get("modem_date", ""), "time": r.get("modem_time", ""), "msg": r.get("message", "")}
            if boot_offset(ev) is not None:
                ts = event_ts(ev, int(r["ts"]), boot_ts)
                r["ts"], r["time"] = ts, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
                r["type"] = classify(r["message"])
                changed += 1
            else:
                r["type"] = classify(r.get("message", ""))
        tmp = path + ".tmp"
        with open(tmp, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=EVENT_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        os.replace(tmp, path)
        log("re-stamped %d pre-clock log entries from modem boot time" % changed)
    seen = st.get("seen_events", [])
    new = []
    for k in seen:
        parts = k.split("|", 2)
        if len(parts) == 3 and not k.startswith("boot"):
            ev = {"date": parts[0], "time": parts[1], "msg": parts[2]}
            k = event_key(ev, boot_ts)
        new.append(k)
    st["seen_events"] = new
    st["migrated_102"] = 1


def classify(msg):
    m = msg.lower()
    if "t3 time" in m or "t3 timeout" in m:
        return "T3"
    if "t4 time" in m or "t4 timeout" in m:
        return "T4"
    if "dhcp failed" in m or "tftp failed" in m or "tod request" in m or "reg rsp not received" in m:
        return "PROVISION"
    if "dynamic range window" in m or "top of the drw" in m:
        return "DRW"
    if "diplexer" in m or "honoring mdd" in m:
        return "INFO"
    if "sync" in m or "mdd" in m or "lost" in m:
        return "SYNC"
    if "webgui login" in m or "login from" in m:
        return "LOGIN"
    return "OTHER"


# --------------------------------------------------------------------------
# Ping
# --------------------------------------------------------------------------

def ping(target, count):
    try:
        out = subprocess.run(["ping", "-c", str(count), "-W", "2", target],
                             capture_output=True, text=True, timeout=count * 3 + 5).stdout
    except (OSError, subprocess.SubprocessError):
        return None, None, None
    loss = re.search(r"(\d+(?:\.\d+)?)% packet loss", out)
    rtt = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)", out)
    return (float(loss.group(1)) if loss else 100.0,
            float(rtt.group(2)) if rtt else None,
            float(rtt.group(3)) if rtt else None)


# --------------------------------------------------------------------------
# Modem drivers. Every driver offers:
#   status() -> {"ds": [...], "us": [...], "uptime": s|None, "conninfo": {...}}
#   events() -> [{"date": "D/M/YYYY", "time": "HH:MM:SS", "prio": "", "msg": ""}]
#   info()   -> {"model", "firmware", "hardware"}
#   reboot(cfg) -> outcome text   (raise ModemError if unsupported)
# Channel dicts: ch, lock, mod, freq (MHz), power, snr, corr, uncorr (down);
#                ch, lock, mod, width, freq, power (up).
# --------------------------------------------------------------------------

def _s33_status(self):
    resp = self.call(["GetCustomerStatusDownstreamChannelInfo", "GetCustomerStatusUpstreamChannelInfo",
                      "GetCustomerStatusConnectionInfo"])
    conn = resp.get("GetCustomerStatusConnectionInfoResponse")
    return {"ds": parse_downstream(resp.get("GetCustomerStatusDownstreamChannelInfoResponse", {})
                                   .get("CustomerConnDownstreamChannel")),
            "us": parse_upstream(resp.get("GetCustomerStatusUpstreamChannelInfoResponse", {})
                                 .get("CustomerConnUpstreamChannel")),
            "uptime": parse_uptime(conn), "conninfo": conn}


def _s33_events(self):
    return parse_events(self.call(["GetCustomerStatusLog"]).get("GetCustomerStatusLogResponse", {}))


def _s33_info(self):
    sw = self.call(["GetCustomerStatusSoftware"]).get("GetCustomerStatusSoftwareResponse", {})
    return {"model": sw.get("StatusSoftwareModelName", ""), "firmware": sw.get("StatusSoftwareSfVer", ""),
            "hardware": sw.get("StatusSoftwareHdVer", "")}


def _s33_reboot(self, cfg):
    eee, led = cfg.get("modem_eee", "0"), cfg.get("modem_led", "1")
    try:
        info = self.call(["GetArrisConfigurationInfo"]).get("GetArrisConfigurationInfoResponse", {})
        for k, v in info.items():
            kl = k.lower()
            if isinstance(v, (str, int)) and "result" not in kl:
                if "eee" in kl:
                    eee = str(v)
                elif "led" in kl:
                    led = str(v)
    except ModemError as e:
        log("could not read current EEE/LED settings (%s); using configured %s/%s" % (e, eee, led))
    r = self.set("SetArrisConfigurationInfo", {"Action": "reboot", "SetEEEEnable": eee, "LED_Status": led})
    res = (r.get("SetArrisConfigurationInfoResponse") or {}).get("SetArrisConfigurationInfoResult", "")
    if str(res).upper() not in ("OK", "REBOOT", ""):
        raise ModemError("modem answered %r to the reboot request" % res)
    return "modem accepted the reboot (%s)" % (res or "no result field")


S33.status, S33.events, S33.info, S33.reboot = _s33_status, _s33_events, _s33_info, _s33_reboot
S33.label = "Arris/CommScope SURFboard with HNAP web UI (S33, S34)"
S33.can_reboot = True


class _Table(__import__("html.parser").parser.HTMLParser):
    """Collects every <table> as a list of rows of cell text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._stack, self._cell = [], [], None
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self._stack.append([])
        elif tag == "tr" and self._stack:
            self._stack[-1].append([])
        elif tag in ("td", "th") and self._stack:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._stack and self._stack[-1]:
            self._stack[-1][-1].append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "table" and self._stack:
            self.tables.append(self._stack.pop())

    def handle_data(self, d):
        if self._cell is not None:
            self._cell.append(d)
        self.text.append(d)


def html_tables(page):
    p = _Table()
    p.feed(page)
    return p.tables, " ".join(" ".join(p.text).split())


def _col(header, *names):
    h = [x.lower() for x in header]
    for n in names:
        for i, x in enumerate(h):
            if x == n:
                return i
    for n in names:
        for i, x in enumerate(h):
            if n in x:
                return i
    return None


def _find_table(tables, must):
    """First table with a row containing all `must` words (case-insensitive);
    returns (header_row, data_rows)."""
    for t in tables:
        for i, row in enumerate(t):
            low = [c.lower() for c in row]
            if all(any(m in c for c in low) for m in must):
                return row, [r for r in t[i + 1:] if len(r) >= len(row) - 1 and any(c.strip() for c in r)]
    return None, []


def _mdy_to_dmy(s):
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", s or "")
    if not m:
        return ""
    a, b, y = int(m.group(1)), int(m.group(2)), m.group(3)
    mo, d = (b, a) if a > 12 else (a, b)  # US pages: M/D/YYYY
    return "%d/%d/%s" % (d, mo, y)


MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def _norm_event_time(s):
    """'11/25/2026 13:06', 'Wed Nov 25 13:06:56 2026', 'Time Not Established' -> (D/M/YYYY, HH:MM:SS)."""
    s = (s or "").strip()
    m = re.search(r"(\d{1,2}/\d{1,2}/\d{2,4})\s+(\d{1,2}:\d{2}(?::\d{2})?)", s)
    if m:
        t = m.group(2) if m.group(2).count(":") == 2 else m.group(2) + ":00"
        return _mdy_to_dmy(m.group(1)), t
    m = re.search(r"([A-Za-z]{3})\s+(\d{1,2})\s+(\d{1,2}:\d{2}:\d{2})\s+(\d{4})", s)
    if m and m.group(1).lower() in MONTHS:
        return "%d/%d/%s" % (int(m.group(2)), MONTHS[m.group(1).lower()], m.group(4)), m.group(3)
    return "1/1/1970", "00:00:00"  # not established yet: placed at boot time


class _HttpModem:
    """Shared plumbing for modems with a plain HTML status page."""
    can_reboot = False

    def __init__(self, cfg, st):
        self.host = cfg["host"]
        self.user = cfg.get("username") or "admin"
        self.password = cfg.get("password") or ""
        self.timeout = fnum(cfg, "timeout")
        self.st = st
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE

    def _get(self, path, headers=None, scheme=None):
        schemes = [scheme] if scheme else [self.st.get("html_scheme") or "https", "http"]
        last = None
        for sc in dict.fromkeys(schemes):
            url = "%s://%s%s" % (sc, self.host, path)
            req = urllib.request.Request(url, headers=dict({"User-Agent": "Mozilla/5.0 modem-monitor"}, **(headers or {})))
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx if sc == "https" else None) as r:
                    self.st["html_scheme"] = sc
                    return r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise AuthError("HTTP %d on %s" % (e.code, path))
                last = ModemError("HTTP %d on %s" % (e.code, path))
                if e.code == 404:
                    raise last
            except (urllib.error.URLError, OSError) as e:
                last = Unreachable("cannot reach modem at %s (%s)" % (url, getattr(e, "reason", e)))
        raise last

    def reboot(self, cfg):
        raise ModemError("rebooting from the router isn't supported for this modem model yet; use the modem's web page")


class ArrisHTML(_HttpModem):
    """Arris/CommScope SURFboard models with HTML status pages: SB8200, SB6183,
    SB6190, SB8200v3 and similar (newer SB8200 firmware needs a login)."""
    label = "Arris/CommScope SURFboard with HTML status pages (SB8200, SB6183, SB6190)"
    PAGES = {"status": ("/cmconnectionstatus.html", "/RgConnect.asp"),
             "info": ("/cmswinfo.html", "/RgSwInfo.asp"),
             "log": ("/cmeventlog.html", "/RgEventLog.asp")}

    def _page(self, kind):
        last = None
        for p in self.PAGES[kind]:
            if self.st.get("html_pages", {}).get(kind) not in (None, p):
                continue
            try:
                body = self._authed(p)
                self.st.setdefault("html_pages", {})[kind] = p
                return body
            except ModemError as e:
                last = e
                if isinstance(e, (AuthError, Unreachable)):
                    raise
        self.st.get("html_pages", {}).pop(kind, None)
        raise last or ModemError("no %s page" % kind)

    def _authed(self, path):
        tok = self.st.get("html_token")
        if tok:
            body = self._get("%s?ct_%s" % (path, tok), {"Cookie": "credential=%s" % tok})
            if "login" not in body.lower()[:3000] or "channel" in body.lower():
                return body
            self.st.pop("html_token", None)
        try:
            body = self._get(path)
        except AuthError:
            body = ""
        low = body.lower()
        if body and not ("password" in low and "login" in low and "channel" not in low):
            return body
        if not self.password:
            raise AuthError("this modem needs its password (set it in Settings)")
        import base64
        cred = base64.b64encode(("%s:%s" % (self.user, self.password)).encode()).decode()
        tok = self._get("%s?login_%s" % (path, cred), {"Authorization": "Basic " + cred}).strip()
        if not tok or len(tok) > 200 or "<" in tok:
            raise AuthError("modem refused the login")
        self.st["html_token"] = tok
        return self._get("%s?ct_%s" % (path, tok), {"Cookie": "credential=%s" % tok})

    def status(self):
        tables, text = html_tables(self._page("status"))
        hd, rows = _find_table(tables, ["channel", "power", "uncorrect"])
        ds = []
        if hd:
            c = {k: _col(hd, *n) for k, n in {"ch": ("channel id", "channel"), "lock": ("lock status",),
                                               "mod": ("modulation",), "freq": ("frequency",), "power": ("power",),
                                               "snr": ("snr/mer", "snr"), "corr": ("corrected",),
                                               "uncorr": ("uncorrectables", "uncorrectable")}.items()}
            for r in rows:
                g = lambda k: r[c[k]] if c[k] is not None and c[k] < len(r) else ""
                if not g("freq"):
                    continue
                ds.append({"ch": g("ch"), "lock": g("lock"), "mod": g("mod"), "freq": mhz(g("freq")),
                           "power": num(g("power")), "snr": num(g("snr")), "corr": int(num(g("corr")) or 0),
                           "uncorr": int(num(g("uncorr")) or 0)})
        hu, rows = _find_table(tables, ["channel", "power", "width"])
        if not hu:
            hu, rows = _find_table(tables, ["channel", "power", "symbol"])
        us = []
        if hu:
            c = {k: _col(hu, *n) for k, n in {"ch": ("channel id",), "lock": ("lock status",),
                                               "mod": ("us channel type", "channel type", "modulation"),
                                               "freq": ("frequency",), "width": ("width",), "power": ("power",)}.items()}
            for r in rows:
                g = lambda k: r[c[k]] if c[k] is not None and c[k] < len(r) else ""
                if not g("freq"):
                    continue
                us.append({"ch": g("ch"), "lock": g("lock"), "mod": g("mod"), "width": mhz(g("width")),
                           "freq": mhz(g("freq")), "power": num(g("power"))})
        conn = {}
        m = re.search(r"Current System Time:?\s*([A-Za-z]{3} [A-Za-z]{3} +\d+ [\d:]+ \d{4})", text)
        if m:
            conn["CustomerCurSystemTime"] = m.group(1)
        up = None
        m = UPTIME_RE.search(text)
        if m:
            up = parse_uptime({"x": m.group(0)})
        else:
            try:
                up = parse_uptime({"x": html_tables(self._page("info"))[1]})
            except ModemError:
                pass
        return {"ds": ds, "us": us, "uptime": up, "conninfo": conn}

    def events(self):
        tables, _ = html_tables(self._page("log"))
        hd, rows = _find_table(tables, ["time", "description"])
        if not hd:
            return []
        ct, cl, cd = _col(hd, "date time", "time"), _col(hd, "event level", "level", "priority"), _col(hd, "description")
        out = []
        for r in rows:
            if cd is None or cd >= len(r):
                continue
            d, t = _norm_event_time(r[ct] if ct is not None and ct < len(r) else "")
            out.append({"date": d, "time": t, "prio": "".join(ch for ch in (r[cl] if cl is not None and cl < len(r) else "") if ch.isdigit())[:1],
                        "msg": r[cd]})
        return list(reversed(out)) if len(out) > 1 and _try_ts(out[0]) > _try_ts(out[-1]) else out

    def info(self):
        tables, text = html_tables(self._page("info"))
        g = lambda rx: (re.search(rx, text, re.I) or [None, ""])[1].strip()
        model = g(r"\b(SB\d{4}v?\d?|S3\dv?\d?)\b")
        if not model:
            st_tables, st_text = html_tables(self._page("status"))
            model = (re.search(r"\b(SB\d{4}v?\d?)\b", st_text) or [None, ""])[1]
        return {"model": model, "firmware": g(r"Software Version:?\s*(\S+)"),
                "hardware": g(r"Hardware Version:?\s*(\S+)")}


class NetgearCM(_HttpModem):
    """Netgear cable modems (CM500, CM600, CM700, CM1000, CM1100, CM1200, CM2000,
    CM3000). The status page embeds its tables as '|'-separated JavaScript strings."""
    label = "Netgear CM series (CM600 through CM3000)"

    def _status_page(self):
        import base64
        cred = base64.b64encode(("%s:%s" % (self.user or "admin", self.password)).encode()).decode()
        last = None
        for p in ("/DocsisStatus.htm", "/DocsisStatus.asp"):
            try:
                body = self._get(p, {"Authorization": "Basic " + cred}, scheme=self.st.get("html_scheme") or "http")
            except ModemError as e:
                last = e
                if isinstance(e, (AuthError, Unreachable)):
                    raise
                continue
            if "tagValueList" in body:
                return body
            if "login" in body.lower():
                raise AuthError("the modem shows a login form (newer Netgear firmware); not supported yet, please open an issue")
        raise last or ModemError("no Netgear status page found")

    @staticmethod
    def _lists(body):
        out = {}
        for fn, val in re.findall(r"function\s+(\w+)\s*\([^)]*\)\s*\{[^}]*?var\s+tagValueList\s*=\s*['\"]([^'\"]*)['\"]", body, re.S):
            out[fn] = [v.strip() for v in val.split("|")]
        return out

    @staticmethod
    def _rows(vals):
        if not vals or not vals[0].isdigit():
            return []
        n = int(vals[0])
        body = [v for v in vals[1:]]
        while body and body[-1] == "":
            body.pop()
        if n <= 0 or len(body) < n:
            return []
        w = len(body) // n
        return [body[i * w:(i + 1) * w] for i in range(n)]

    def status(self):
        body = self._status_page()
        L = self._lists(body)
        ds, us = [], []
        for r in self._rows(L.get("InitDsTableTagValue")):
            # num | lock | modulation | channel id | freq | power | snr | corrected | uncorrectable
            if len(r) >= 9:
                ds.append({"ch": r[3], "lock": r[1], "mod": r[2], "freq": mhz(r[4]), "power": num(r[5]),
                           "snr": num(r[6]), "corr": int(num(r[7]) or 0), "uncorr": int(num(r[8]) or 0)})
        for r in self._rows(L.get("InitDsOfdmTableTagValue")):
            # num | lock | profile | channel id | freq | power | snr | subcarriers | unerrored | corrected | uncorrectable
            if len(r) >= 11 and r[1].strip().lower() == "locked":
                ds.append({"ch": r[3], "lock": r[1], "mod": "OFDM", "freq": mhz(r[4]), "power": num(r[5]),
                           "snr": num(r[6]), "corr": int(num(r[9]) or 0), "uncorr": int(num(r[10]) or 0)})
        for r in self._rows(L.get("InitUsTableTagValue")):
            # num | lock | type | channel id | symbol rate | freq | power
            if len(r) >= 7:
                us.append({"ch": r[3], "lock": r[1], "mod": r[2], "width": None, "freq": mhz(r[5]), "power": num(r[6])})
        for r in self._rows(L.get("InitUsOfdmaTableTagValue")):
            if len(r) >= 6 and r[1].strip().lower() == "locked":
                us.append({"ch": r[3], "lock": r[1], "mod": "OFDMA", "width": None, "freq": mhz(r[4]), "power": num(r[5])})
        text = " ".join(L.get("InitTagValue", [])) + " " + re.sub(r"<[^>]+>", " ", body)
        up = None
        m = re.search(r"(\d+)\s*days?\s*(\d{1,2}):(\d{2}):(\d{2})", text) or None
        if m:
            d, h, mi, s = (int(x) for x in m.groups())
            up = d * 86400 + h * 3600 + mi * 60 + s
        else:
            up = parse_uptime({"x": text})
        conn = {}
        m = re.search(r"([A-Za-z]{3} [A-Za-z]{3} +\d+ [\d:]+ \d{4})", text)
        if m:
            conn["CustomerCurSystemTime"] = m.group(1)
        return {"ds": ds, "us": us, "uptime": up, "conninfo": conn}

    def events(self):
        raise ModemError("the event log isn't read on Netgear modems yet")

    def info(self):
        body = self._status_page()
        m = re.search(r"\b(CM\d{3,4}v?\d?)\b", body)
        fw = re.search(r"V\d+\.\d+\.\d+\.\d+[\w.]*", body)
        return {"model": "Netgear " + m.group(1) if m else "Netgear", "firmware": fw.group(0) if fw else "", "hardware": ""}


DRIVERS = {"s33": S33, "arris_html": ArrisHTML, "netgear": NetgearCM}


def make_driver(cfg, st):
    """modem_type: auto (default), s33, arris_html, netgear. Auto keeps a working
    S33 session, otherwise looks at the modem's front page once and remembers."""
    t = (cfg.get("modem_type") or "auto").strip()
    if t in DRIVERS:
        return DRIVERS[t](cfg, st)
    if st.get("driver") in DRIVERS:
        return DRIVERS[st["driver"]](cfg, st)
    if st.get("scheme") and st.get("algo"):  # a working HNAP login already exists
        st["driver"] = "s33"
        return S33(cfg, st)
    probe = _HttpModem(cfg, st)
    guess = None
    for path in ("/", "/Login.html"):
        try:
            low = probe._get(path).lower()
        except AuthError:
            continue
        except ModemError:
            continue
        if "hnap" in low or "surfboard central" in low or "soapaction" in low:
            guess = "s33"
        elif "netgear" in low:
            guess = "netgear"
        elif "cmconnectionstatus" in low or "rgconnect" in low or "sb8200" in low or "sb6183" in low or "sb6190" in low:
            guess = "arris_html"
        if guess:
            break
    st.pop("html_scheme", None)
    if guess:
        st["driver"] = guess
        log("modem type detected: %s" % DRIVERS[guess].label)
    return DRIVERS[guess or "s33"](cfg, st)

# --------------------------------------------------------------------------
# Router <-> modem Ethernet link (WAN NIC counters)
# --------------------------------------------------------------------------

LINK_COLS = ["ts", "time", "dev", "operstate", "speed", "duplex", "carrier_changes",
             "rx_errors", "tx_errors", "rx_crc_errors", "rx_frame_errors", "rx_missed",
             "rx_dropped", "align_errors", "collisions", "tx_underrun",
             "err_delta", "missed_delta", "link_drops", "speed_changed"]
# Counters whose increase means a physical/link problem (rx_dropped excluded:
# Linux counts unhandled protocols such as LLDP there).
ERR_KEYS = ("rx_errors", "tx_errors", "rx_missed", "collisions", "tx_underrun")
LINK_ERR_KEYS = ("rx_errors", "tx_errors", "collisions", "tx_underrun", "align_errors")


def wan_device(cfg):
    if cfg.get("wan_device"):
        return cfg["wan_device"]
    try:
        out = subprocess.run(["ifstatus", "wan"], capture_output=True, text=True, timeout=10).stdout
        j = json.loads(out)
        return j.get("l3_device") or j.get("device")
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        return subprocess.run(["uci", "-q", "get", "network.wan.device"], capture_output=True,
                              text=True, timeout=10).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def link_sample(cfg, st, now, stamp):
    dev = wan_device(cfg)
    if not dev or not os.path.isdir("/sys/class/net/%s" % dev):
        return None
    base = "/sys/class/net/%s/" % dev
    stats = lambda k: _int(_read(base + "statistics/" + k))
    r = {"ts": int(now), "time": stamp, "dev": dev,
         "operstate": _read(base + "operstate"),
         "speed": _int(_read(base + "speed")), "duplex": _read(base + "duplex"),
         "carrier_changes": _int(_read(base + "carrier_changes")),
         "rx_errors": stats("rx_errors"), "tx_errors": stats("tx_errors"),
         "rx_crc_errors": stats("rx_crc_errors"), "rx_frame_errors": stats("rx_frame_errors"),
         "rx_missed": stats("rx_missed_errors"), "rx_dropped": stats("rx_dropped"),
         "collisions": stats("collisions"), "align_errors": None, "tx_underrun": None}
    # NIC-specific counters (r8169: rx_missed, align_errors, tx_underrun, ...)
    try:
        out = subprocess.run(["ethtool", "-S", dev], capture_output=True, text=True, timeout=10).stdout
        e = {}
        for line in out.splitlines():
            m = re.match(r"\s*([\w.\-]+):\s*(\d+)\s*$", line)
            if m:
                e[m.group(1)] = int(m.group(2))
        if "rx_missed" in e:
            r["rx_missed"] = max(r["rx_missed"] or 0, e["rx_missed"])
        r["align_errors"] = e.get("align_errors")
        r["tx_underrun"] = e.get("tx_underrun")
        col = e.get("tx_single_collisions", 0) + e.get("tx_multi_collisions", 0)
        if col:
            r["collisions"] = max(r["collisions"] or 0, col)
    except (OSError, subprocess.SubprocessError):
        pass

    boot_id = _read("/proc/sys/kernel/random/boot_id")
    prev = st.get("link_prev") or {}
    if prev.get("dev") != dev or prev.get("boot_id") != boot_id:
        prev = {}  # new device or router rebooted: counters restarted, no deltas
    def delta(keys):
        d = 0
        for k in keys:
            cur, old = r.get(k), prev.get(k)
            if cur is None or old is None:
                continue
            d += cur - old if cur >= old else cur  # counter reset -> count from zero
        return d if prev else 0
    # Cable/port faults vs NIC receive overruns (router CPU/buffer, not the cable)
    r["err_delta"] = delta(LINK_ERR_KEYS)
    r["missed_delta"] = delta(("rx_missed",))
    cc, oc = r["carrier_changes"], prev.get("carrier_changes")
    r["link_drops"] = (cc - oc + 1) // 2 if cc is not None and oc is not None and cc >= oc else 0
    r["speed_changed"] = 1 if prev and r["speed"] != prev.get("speed") else 0
    st["link_prev"] = {k: r.get(k) for k in ("dev", "speed", "carrier_changes", "align_errors") + ERR_KEYS}
    st["link_prev"]["boot_id"] = boot_id
    return r


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

SUMMARY_COLS = ["ts", "time", "ok", "error", "uptime_s", "rebooted", "relock",
                "ds_count", "ds_locked", "ds_power_min", "ds_power_max", "ds_snr_min", "ds_snr_avg",
                "corr_total", "uncorr_total", "uncorr_delta",
                "us_count", "us_locked", "us_power_min", "us_power_max",
                "ping_loss", "ping_avg_ms", "ping_max_ms", "ds_power_avg", "us_power_avg",
                "gw_loss", "gw_avg_ms", "temp", "precip",
                "hr_sent", "hr_loss", "hr_avg", "hr_p95", "hr_max", "hr_jitter", "hr_drops", "hr_longest",
                "game_target", "game_sent", "game_loss", "game_avg", "game_p95", "game_max", "game_jitter",
                "ds_base", "us_base"]
CHANNEL_COLS = ["ts", "time", "dir", "ch", "lock", "mod", "freq_mhz", "power", "snr", "corr", "uncorr"]
EVENT_COLS = ["ts", "time", "modem_date", "modem_time", "prio", "type", "message"]


def append_csv(path, cols, rows):
    new = not os.path.exists(path)
    if not new:
        with open(path, newline="") as f:
            header = next(csv.reader(f), None)
        if header and header != cols:
            # A newer version added columns: rewrite the file once with the new header.
            with open(path, newline="") as f:
                old_rows = list(csv.DictReader(f))
            tmp = path + ".tmp"
            with open(tmp, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=cols + [c for c in header if c not in cols], extrasaction="ignore")
                w.writeheader()
                w.writerows(old_rows)
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
            cols = cols + [c for c in header if c not in cols]
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        if new:
            w.writeheader()
        for r in rows:
            w.writerow(r)


def _topen(p):
    """Open a data file as text; older months may be gzip-compressed (.gz)."""
    if p.endswith(".gz"):
        return gzip.open(p, "rt", newline="", encoding="utf-8", errors="replace")
    return open(p, newline="", encoding="utf-8", errors="replace")


def compress_old(cfg):
    """gzip monthly files older than last month (CSV compresses about 8-10x).
    Readers handle .gz transparently; the current and previous month stay plain."""
    if cfg.get("compress_old", "1") != "1":
        return 0
    t = time.localtime()
    y, m = (t.tm_year, t.tm_mon - 1) if t.tm_mon > 1 else (t.tm_year - 1, 12)
    keep_from = "%04d-%02d" % (y, m)
    n = 0
    for p in glob.glob(os.path.join(cfg["data_dir"], "*-????-??.csv")) + \
            glob.glob(os.path.join(cfg["data_dir"], "traces-????-??.log")):
        mm = re.search(r"(\d{4}-\d{2})\.(csv|log)$", p)
        if not mm or mm.group(1) >= keep_from or os.path.exists(p + ".gz"):
            continue
        try:
            with open(p, "rb") as src, gzip.open(p + ".gz.tmp", "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst)
            os.chmod(p + ".gz.tmp", 0o644)
            os.replace(p + ".gz.tmp", p + ".gz")
            os.remove(p)
            n += 1
        except OSError as e:
            log("compress %s failed: %s" % (p, e))
            try:
                os.remove(p + ".gz.tmp")
            except OSError:
                pass
    if n:
        log("compressed %d old monthly file%s" % (n, "" if n == 1 else "s"))
    return n


def month_file(cfg, kind, ts):
    return os.path.join(cfg["data_dir"], "%s-%s.csv" % (kind, time.strftime("%Y-%m", time.localtime(ts))))


def prune(cfg):
    keep = int(fnum(cfg, "retention_days"))
    cutoff = time.strftime("%Y-%m", time.localtime(time.time() - keep * 86400))
    for p in glob.glob(os.path.join(cfg["data_dir"], "*-????-??.csv*")) + \
            glob.glob(os.path.join(cfg["data_dir"], "traces-????-??.log*")):
        m = re.search(r"(\d{4}-\d{2})\.(csv|log)(\.gz)?$", p)
        if m and m.group(1) < cutoff:
            os.remove(p)
    rows = load_maint(cfg)
    keep_rows = [r for r in rows if int(r["ts"]) >= time.time() - keep * 86400]
    if len(keep_rows) != len(rows):
        save_maint(cfg, keep_rows)


# --------------------------------------------------------------------------
# Maintenance log (manual entries, backfill, and auto-suggested entries)
# --------------------------------------------------------------------------

MAINT_COLS = ["id", "ts", "time", "end_ts", "end_time", "type", "note", "source", "status"]
MAINT_TYPES = ("tech", "modem-reboot", "router-change", "wiring", "power", "isp-call", "outage", "other")


def maint_path(cfg):
    return os.path.join(cfg["data_dir"], "maintenance.csv")


def load_maint(cfg):
    try:
        with open(maint_path(cfg), newline="") as f:
            rows = list(csv.DictReader(f))
    except OSError:
        return []
    return [r for r in rows if r.get("id")]


def save_maint(cfg, rows):
    os.makedirs(cfg["data_dir"], exist_ok=True)
    rows = sorted(rows, key=lambda r: int(r["ts"]))
    tmp = maint_path(cfg) + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=MAINT_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.chmod(tmp, 0o644)
    os.replace(tmp, maint_path(cfg))


def _fmt(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts))) if ts not in (None, "") else ""


def parse_local_time(s):
    """'now', 'YYYY-MM-DD HH:MM[:SS]' or 'YYYY-MM-DDTHH:MM' (local time) -> epoch."""
    s = (s or "").strip()
    if not s or s == "now":
        return int(time.time())
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return int(time.mktime(datetime.strptime(s, f).timetuple()))
        except ValueError:
            pass
    raise ValueError("unrecognised time %r (use YYYY-MM-DD HH:MM)" % s)


def add_maint(cfg, ts, mtype, note, source="manual", status="confirmed", end_ts=None, rows=None):
    own = rows is None
    rows = load_maint(cfg) if own else rows
    if mtype not in MAINT_TYPES:
        raise ValueError("type must be one of: " + ", ".join(MAINT_TYPES))
    nid = max([int(r["id"]) for r in rows] + [0]) + 1
    row = {"id": nid, "ts": int(ts), "time": _fmt(ts), "end_ts": int(end_ts) if end_ts else "",
           "end_time": _fmt(end_ts) if end_ts else "", "type": mtype,
           "note": " ".join(str(note).split())[:500], "source": source, "status": status}
    rows.append(row)
    if own:
        save_maint(cfg, rows)
    return row


def suggest(cfg, st, ts, mtype, note, end_ts=None):
    """Auto entry, shown as 'suggested' until confirmed or edited."""
    try:
        row = add_maint(cfg, ts, mtype, note, source="auto", status="suggested", end_ts=end_ts)
        log("suggested maintenance entry #%s: %s" % (row["id"], note))
        return row
    except (OSError, ValueError) as e:
        log("could not add suggestion: %s" % e)
        return None


def extend_maint(cfg, mid, end_ts, note=None):
    rows = load_maint(cfg)
    for r in rows:
        if str(r["id"]) == str(mid):
            r["end_ts"], r["end_time"] = int(end_ts), _fmt(end_ts)
            if note:
                r["note"] = note
            save_maint(cfg, rows)
            return True
    return False


def auto_suggest(cfg, st, row, now, uptime, new_events):
    interval = int(fnum(cfg, "interval"))
    prev_ts = st.get("last_ok_ts")

    # Router reboot: detected on the first sample after the router booted, but held
    # for a while, because after a power cut the modem comes back later than the router
    boot_id = _read("/proc/sys/kernel/random/boot_id")
    if boot_id and st.get("router_boot_id") != boot_id:
        try:
            up = float(_read("/proc/uptime").split()[0])
        except (ValueError, IndexError):
            up = None
        if st.get("router_boot_id") and up is not None and up < 3600:
            st["router_boot_pending"] = int(now - up)
        st["router_boot_id"] = boot_id

    # 1. Modem reboot (uptime went backwards)
    if row.get("rebooted") == 1 and uptime is not None:
        boot = int(now - uptime)
        mine = [r for r in load_maint(cfg) if r["type"] in ("modem-reboot", "tech", "power") and r["status"] == "confirmed"
                and abs(int(r["ts"]) - boot) < 1800]
        rb = st.get("router_boot_pending") or st.get("router_boot_last")
        if mine:
            pass
        elif rb and abs(rb - boot) <= POWER_PAIR_S:
            suggest(cfg, st, min(rb, boot), "power",
                    "Power outage at home? The router (%s) and the modem (%s) both restarted. If the power stayed on, "
                    "change the type to Outage." % (time.strftime("%H:%M", time.localtime(rb)),
                                                    time.strftime("%H:%M", time.localtime(boot))))
            st.pop("router_boot_pending", None)
        else:
            suggest(cfg, st, boot, "outage",
                    "Modem rebooted on its own (uptime reset; not started from this router). If the power went out "
                    "at home, change the type to Power outage (home).")

    # 2. Loss of signal / re-registration without a reboot
    reg = [e for e in new_events if e["type"] in ("PROVISION", "T4", "SYNC")
           and prev_ts and int(e["ts"]) > prev_ts - 60]
    if reg and row.get("rebooted") != 1:
        row["relock"] = 1
    if row.get("relock") == 1:
        start = min([int(e["ts"]) for e in reg] + [prev_ts or int(now)])
        o = st.get("open_relock")
        if o and int(o["end"]) >= start - (2 * interval + 60):
            o["end"] = int(now)
            extend_maint(cfg, o["id"], now)
        else:
            r = suggest(cfg, st, start, "outage",
                        "Lost signal / re-registered (no modem reboot; uptime kept counting)", end_ts=now)
            if r:
                st["open_relock"] = {"id": r["id"], "end": int(now)}

    # 3. Level shift: median power, hour before vs hour after, >= 1.5 dB
    if row.get("ok") == 1 and row.get("ds_power_avg") not in ("", None):
        lv = st.get("levels", [])
        lv.append([int(now), row["ds_power_avg"], row.get("us_power_avg") or None])
        lv = [x for x in lv if x[0] >= now - 3 * 3600][-24:]
        st["levels"] = lv
        if len(lv) == 24 and lv[-1][0] - lv[0][0] <= 2.5 * 3600 and now - st.get("last_shift", 0) > 2 * 3600:
            med = lambda xs: sorted(xs)[len(xs) // 2]
            msgs = []
            for idx, name in ((1, "downstream"), (2, "upstream")):
                b = [x[idx] for x in lv[:12] if x[idx] is not None]
                a = [x[idx] for x in lv[12:] if x[idx] is not None]
                if len(b) >= 8 and len(a) >= 8 and abs(med(a) - med(b)) >= 1.5:
                    msgs.append("%s %+.1f dB (%.1f -> %.1f dBmV)" % (name, med(a) - med(b), med(b), med(a)))
            if msgs:
                suggest(cfg, st, lv[12][0], "other", "Signal level shift: " + "; ".join(msgs))
                st["last_shift"] = int(now)

    # 4. Router reboot on its own: no modem reboot followed within the window
    rb = st.get("router_boot_pending")
    if rb and now - rb > POWER_PAIR_S + 2 * interval:
        suggest(cfg, st, rb, "router-change", "Router rebooted")
        st.pop("router_boot_pending", None)
        st["router_boot_last"] = rb

    if row.get("ok") == 1:
        st["last_ok_ts"] = int(now)


# --------------------------------------------------------------------------
# Poll
# --------------------------------------------------------------------------

def rnd(v, n=1):
    return None if v is None else round(v, n)


def poll(cfg):
    os.makedirs(cfg["data_dir"], exist_ok=True)
    st = load_state(cfg)
    now = time.time()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    row = {"ts": int(now), "time": stamp, "ok": 0, "error": "", "rebooted": 0}

    # Ping first, so it reflects the line, not the polling itself.
    losses, avgs, maxs = [], [], []
    for t in cfg["ping_targets"].split():
        lo, av, mx = ping(t, int(fnum(cfg, "ping_count")))
        if lo is not None:
            losses.append(lo)
        if av is not None:
            avgs.append(av)
            maxs.append(mx)
    row["ping_loss"] = rnd(sum(losses) / len(losses)) if losses else ""
    row["ping_avg_ms"] = rnd(sum(avgs) / len(avgs)) if avgs else ""
    row["ping_max_ms"] = rnd(max(maxs)) if maxs else ""
    if PROBER is not None:
        row.update(probe_stats(PROBER.take(), max(1, int(fnum(cfg, "hires_drop_min")))))
        try:
            probe_health(cfg, st, row)
        except Exception as e:
            log("probe check error: %r" % e)
    if GAME_PROBER is not None:
        try:
            game_take(cfg, st, row)
        except Exception as e:
            log("game ping error: %r" % e)
    row["gw_loss"] = row["gw_avg_ms"] = ""
    if cfg.get("gw_ping", "1") == "1":
        gw = isp_gateway(cfg)
        if gw:
            lo, av, mx = ping(gw, int(fnum(cfg, "ping_count")))
            row["gw_loss"] = rnd(lo) if lo is not None else ""
            row["gw_avg_ms"] = rnd(av) if av is not None else ""
            row["gw"] = gw
    lossy = (row["ping_loss"] or 0) > 0 or (row["gw_loss"] or 0) > 0
    if lossy:
        start_trace(cfg, st, now, "%s%% loss to the internet, %s%% to the ISP gateway" %
                    (row["ping_loss"], row["gw_loss"] if row["gw_loss"] != "" else "?"))
    try:
        outage_map_due(cfg, st, now, lossy)
    except Exception as e:
        log("outage map error: %r" % e)
    try:
        t, pr = weather_now(cfg, st, now)
    except Exception as e:
        log("weather error: %r" % e)
        t, pr = None, None
    row["temp"] = t if t is not None else ""
    row["precip"] = pr if pr is not None else ""

    modem = make_driver(cfg, st)
    events_new = []
    chd, chinfo = {}, {}
    ds, us = [], []
    try:
        S = modem.status()
        ds, us, uptime = S["ds"], S["us"], S["uptime"]
        co = modem_clock_offset(S.get("conninfo"), now)
        if co is not None:
            st["clock_offset"] = co
        if not ds and not us:
            raise ModemError("modem returned no channel data")
        row["ok"] = 1
        row["uptime_s"] = uptime if uptime is not None else ""

        # Levels come from locked channels only. While the modem is losing or
        # reacquiring signal it reports placeholder values for unlocked channels
        # (an S33 shows -52 dBmV and 0 dB SNR), which would otherwise show up as
        # huge false dips in the charts and trip level alerts.
        dsl = [c for c in ds if _locked(c)]
        usl = [c for c in us if _locked(c)]
        sc = [c for c in dsl if not _is_ofdm(c["mod"])]
        dsp = [c["power"] for c in dsl if c["power"] is not None]
        snr = [c["snr"] for c in sc if c["snr"] is not None]
        usp = [c["power"] for c in usl if c["power"] is not None]
        corr = sum(c["corr"] for c in ds)
        unc = sum(c["uncorr"] for c in ds)
        row.update(ds_count=len(ds), ds_locked=sum(1 for c in ds if c["lock"].lower() == "locked"),
                   ds_power_min=rnd(min(dsp)) if dsp else "", ds_power_max=rnd(max(dsp)) if dsp else "",
                   ds_snr_min=rnd(min(snr)) if snr else "",
                   ds_snr_avg=rnd(sum(snr) / len(snr)) if snr else "",
                   corr_total=corr, uncorr_total=unc,
                   us_count=len(us), us_locked=sum(1 for c in us if c["lock"].lower() == "locked"),
                   us_power_min=rnd(min(usp)) if usp else "", us_power_max=rnd(max(usp)) if usp else "")

        row["ds_power_avg"] = rnd(sum(dsp) / len(dsp), 2) if dsp else ""
        row["us_power_avg"] = rnd(sum(usp) / len(usp), 2) if usp else ""

        # Reboot = uptime went backwards. Counters resetting while uptime keeps
        # climbing = the modem lost signal and re-registered (no reboot).
        prev_unc, prev_up = st.get("last_uncorr"), st.get("last_uptime")
        counters_reset = prev_unc is not None and unc < prev_unc
        if uptime is not None and prev_up is not None:
            rebooted = uptime + 120 < prev_up
        else:
            rebooted = counters_reset  # no uptime available: best guess
        unlocked = bool(ds) and all(c["lock"].lower() != "locked" for c in ds)
        row["rebooted"] = 1 if rebooted else 0
        row["relock"] = 1 if (not rebooted and (counters_reset or unlocked)) else 0
        if prev_unc is None:
            row["uncorr_delta"] = 0
        elif counters_reset or rebooted:
            row["uncorr_delta"] = unc
        else:
            row["uncorr_delta"] = unc - prev_unc
        st["last_uncorr"], st["last_uptime"] = unc, uptime
        if uptime is not None:
            est = int(now - uptime)
            if rebooted or abs(est - st.get("boot_ts", 0)) > 600:
                st["boot_ts"] = est
        boot_ts = st.get("boot_ts")
        migrate_102(cfg, st, boot_ts)

        if now - st.get("modem_info", {}).get("ts", 0) > 86400:
            try:
                st["modem_info"] = dict(modem.info(), ts=int(now))
            except ModemError:
                pass

        chrows = []
        for d, chans in (("down", ds), ("up", us)):
            for c in chans:
                chrows.append({"ts": int(now), "time": stamp, "dir": d, "ch": c["ch"], "lock": c["lock"],
                               "mod": c["mod"], "freq_mhz": c["freq"], "power": c["power"],
                               "snr": c.get("snr", ""), "corr": c.get("corr", ""),
                               "uncorr": c.get("uncorr", "")})
        append_csv(month_file(cfg, "channels", now), CHANNEL_COLS, chrows)
        prevch = st.get("last_ch_unc", {})
        for c in ds:
            k = str(c["ch"])
            if k in prevch and not rebooted:
                chd[k] = c["uncorr"] - prevch[k] if c["uncorr"] >= prevch[k] else c["uncorr"]
            if c["freq"]:
                chinfo[k] = {"freq": c["freq"], "ofdm": _is_ofdm(c["mod"])}
        st["last_ch_unc"] = {str(c["ch"]): c["uncorr"] for c in ds}

        # Event log (separate request; some firmware may not support it)
        try:
            evs = modem.events()
            clock = st.get("clock_offset")
            if clock is None:
                # No readable modem clock: dated entries "in the future" mean UTC display.
                fut = [e for e in evs if boot_offset(e) is None and _try_ts(e) > now + 600]
                clock = -_utc_offset() if fut else 0
            migrate_113(cfg, st, clock)
            seen = st.get("seen_events", [])
            seen_set = set(seen)
            for ev in evs:
                key = event_key(ev, boot_ts, clock, now)
                if key in seen_set:
                    continue
                seen_set.add(key)
                seen.append(key)
                ets = event_ts(ev, now, boot_ts, clock)
                cnt = st.setdefault("event_counts", {})
                cnt[classify(ev["msg"])] = cnt.get(classify(ev["msg"]), 0) + 1
                events_new.append({"ts": ets, "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ets)),
                                   "modem_date": ev["date"], "modem_time": ev["time"], "prio": ev["prio"],
                                   "type": classify(ev["msg"]), "message": ev["msg"]})
            st["seen_events"] = seen[-3000:]
        except ModemError as e:
            log("event log unavailable: %s" % e)
    except ModemError as e:
        row["error"] = str(e)[:200]
        log(str(e))

    try:
        lk = link_sample(cfg, st, now, stamp)
        if lk:
            append_csv(month_file(cfg, "link", now), LINK_COLS, [lk])
            row["link"] = {k: lk[k] for k in ("dev", "speed", "operstate", "err_delta", "missed_delta", "link_drops")}
    except Exception as e:
        log("link stats error: %r" % e)

    try:
        auto_suggest(cfg, st, row, now, row.get("uptime_s") if row.get("uptime_s") != "" else None, events_new)
    except Exception as e:
        log("auto-suggest error: %r" % e)

    try:
        row["_lost_ch"] = channel_watch(cfg, st, row, now)
    except Exception as e:
        log("channel watch error: %r" % e)
    try:
        alert_check(cfg, st, row, events_new, chd, chinfo, now)
    except Exception as e:
        log("alert error: %r" % e)

    day = time.strftime("%Y-%m-%d", time.localtime(now))
    td = st.get("today") or {}
    if td.get("day") != day:
        td = {"day": day}
    for e in events_new:
        if e["time"][:10] == day:
            td[e["type"]] = td.get(e["type"], 0) + 1
    if row.get("ok") == 1 and row.get("rebooted") != 1:
        td["uncorr"] = td.get("uncorr", 0) + int(row.get("uncorr_delta") or 0)
    td["drops"] = td.get("drops", 0) + int(row.get("hr_drops") or 0)
    st["today"] = td
    row["today"] = {k: v for k, v in td.items() if k != "day"}
    row["tile"] = cfg.get("overview_tile", "1")
    row["limits"] = {k: fnum(cfg, k) for k in ("us_power_min", "us_power_max", "ds_power_min", "ds_power_max", "ds_snr_min")}
    row["isp"] = (cfg.get("isp_name") or "").strip()
    try:
        sp = speed_rows(cfg, now - 3 * 86400)
        if sp:
            r = sp[-1]
            row["speed_last"] = {"ts": int(r["ts"]), "down": fv(r, "down_mbps"), "up": fv(r, "up_mbps"),
                                 "idle": fv(r, "idle_ms"), "loaded": fv(r, "loaded_ms"), "error": r.get("error", "")}
    except Exception:
        pass
    row["lost_ch"] = " and ".join(row.pop("_lost_ch", None) or [])
    try:
        write_metrics(cfg, st, row, ds, us)
    except Exception as e:
        log("metrics error: %r" % e)
    try:
        mqtt_update(cfg, st, row, td)
    except Exception as e:
        log("mqtt error: %r" % e)

    append_csv(month_file(cfg, "summary", now), SUMMARY_COLS, [row])
    if events_new:
        append_csv(os.path.join(cfg["data_dir"], "events.csv"), EVENT_COLS, events_new)
    save_state(cfg, st)
    write_latest(cfg, row)
    return row


def write_latest(cfg, row):
    os.makedirs(cfg["web_dir"], exist_ok=True)
    tmp = os.path.join(cfg["web_dir"], "latest.json.tmp")
    with open(tmp, "w") as f:
        json.dump(row, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(cfg["web_dir"], "latest.json"))


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

# Data files are append-only CSVs, one per month (older months gzip-compressed).
# Every reader goes through _file_rows(), which parses a file once and keeps only
# what callers use: whole rows, except downstream channel rows, which are reduced
# to their uncorrectable-codeword deltas (they are most of the data and nothing
# else reads them). With the row cache on ("full" resource profile, see
# resource_profile()) the parsed rows of this month's and last month's files stay
# in memory and only lines appended since the last read are parsed; otherwise
# each call streams the files and keeps nothing.

ROWCACHE = None  # {path: _Parsed}; None = no caching


class _Parsed(object):
    __slots__ = ("sig", "off", "hdr", "rows", "stream", "firsts", "lasts", "info")

    def __init__(self):
        self.sig, self.off, self.hdr = None, 0, None
        self.rows = []      # dict rows; for channels files (ts, ch, power) of "up" rows
        self.stream = []    # channels: (ts, ch, delta) for downstream deltas > 0 within this file
        self.firsts = {}    # channels: ch -> (ts, uncorr) of its first valid downstream row
        self.lasts = {}     # channels: ch -> uncorr of its latest valid downstream row
        self.info = {}      # channels: ch -> {"freq", "ofdm"} latest seen


def _row_dict(hdr, row):
    """Same dict csv.DictReader builds for a row."""
    d = dict(zip(hdr, row))
    lf, lr = len(hdr), len(row)
    if lf < lr:
        d[None] = row[lf:]
    elif lf > lr:
        for k in hdr[lr:]:
            d[k] = None
    return d


def _consume(e, chans, lines, since=None):
    rd = csv.reader(lines)
    iv = {}  # share repeated values ("0", "", "Locked", ...) between rows
    iv = iv.setdefault
    if e.hdr is None:
        for row in rd:
            e.hdr = row
            break
        if e.hdr is None:
            return
    hdr = e.hdr
    ix = {k: i for i, k in enumerate(hdr)}
    if not chans:
        its = ix.get("ts")
        for row in rd:
            if not row:
                continue
            if since is not None and its is not None and its < len(row):
                try:
                    if int(row[its]) < since:
                        continue
                except ValueError:
                    continue
            e.rows.append(_row_dict(hdr, [iv(v, v) if len(v) < 24 else v for v in row]))
        return
    idir = ix.get("dir")
    for row in rd:
        if not row:
            continue
        dr = row[idir] if idir is not None and idir < len(row) else None
        if dr == "up":
            r = _row_dict(hdr, row)
            try:
                ts = int(r["ts"])
            except (KeyError, ValueError):
                continue
            if since is None or ts >= since:
                e.rows.append((ts, iv(r["ch"], r["ch"]), fv(r, "power")))
        elif dr == "down":
            r = _row_dict(hdr, row)
            try:
                ts = int(r["ts"])
                u = int(float(r.get("uncorr") or 0))
            except (ValueError, KeyError, TypeError):
                continue
            ch = r.get("ch", "")
            fr = num(r.get("freq_mhz"))
            if fr:
                e.info[ch] = {"freq": fr, "ofdm": _is_ofdm(r.get("mod"))}
            pu = e.lasts.get(ch)
            e.lasts[ch] = u
            if pu is None:
                if ch not in e.firsts:
                    e.firsts[ch] = (ts, u)
                continue
            d = u - pu if u >= pu else u  # counters reset on reboot / re-registration
            if d > 0:
                e.stream.append((ts, ch, d))


def _file_sig(p, st, f, off):
    """Detects a file rewritten in place: inode plus samples of the bytes already parsed."""
    head = tail = b""
    if off:
        f.seek(0)
        head = f.read(min(off, 4096))
        f.seek(max(0, off - 256))
        tail = f.read(min(off, 256))
    return (st.st_dev, st.st_ino, hashlib.md5(head + b"|" + tail).hexdigest())


def _cacheable(p):
    """This month's and last month's files, plus the non-monthly ones (events)."""
    m = re.search(r"-(\d{4})-(\d{2})\.csv(\.gz)?$", p)
    if not m:
        return True
    lt = time.localtime()
    y, mo = (lt.tm_year, lt.tm_mon - 1) if lt.tm_mon > 1 else (lt.tm_year - 1, 12)
    return "%s-%s" % (m.group(1), m.group(2)) >= "%04d-%02d" % (y, mo)


def _file_rows(p, since=None):
    """Parsed contents of one data file (see _Parsed), or None if unreadable.
    Without the cache, rows older than since (when given) are skipped while parsing."""
    chans = os.path.basename(p).startswith("channels-")
    use = ROWCACHE is not None and _cacheable(p)
    if use:
        since = None
    try:
        st = os.stat(p)
    except OSError:
        if use:
            ROWCACHE.pop(p, None)
        return None
    if p.endswith(".gz"):
        e = ROWCACHE.get(p) if use else None
        sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime)
        if e is not None and e.sig == sig:
            return e
        e = _Parsed()
        try:
            with _topen(p) as f:
                _consume(e, chans, f, since)
        except (OSError, EOFError, zlib.error):
            return None
        e.sig = sig
        if use:
            ROWCACHE[p] = e
        return e
    e = ROWCACHE.get(p) if use else None
    try:
        with open(p, "rb") as f:
            if e is not None and (st.st_size < e.off or _file_sig(p, st, f, e.off) != e.sig):
                e = None  # rewritten: parse again from the start
            if e is None:
                e = _Parsed()
            if st.st_size > e.off:
                f.seek(e.off)
                buf = f.read(st.st_size - e.off)
                end = buf.rfind(b"\n") + 1  # a line still being written waits for the next read
                if end:
                    text = buf[:end].decode("utf-8", "replace")
                    _consume(e, chans, text.splitlines(True), since)
                    e.off += end
            if use:
                e.sig = _file_sig(p, st, f, e.off)
    except OSError:
        return None
    if use:
        ROWCACHE[p] = e
    return e


def rowcache_prune():
    """Drop cached files that no longer exist or have aged out of the cached months."""
    if ROWCACHE is None:
        return
    for p in list(ROWCACHE):
        if not _cacheable(p) or not os.path.exists(p):
            del ROWCACHE[p]


def system_resources():
    """RAM, CPU cores and free space where the data is kept."""
    ram = 0
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    ram = int(line.split()[1]) // 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    try:
        cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus = os.cpu_count() or 1
    return {"ram_mb": ram, "cpus": cpus}


FULL_MIN_RAM_MB = 512


def resource_profile(cfg):
    """("full" | "lite", detected, resources). Full keeps this and last month's
    parsed data in memory, so a report rebuild only reads the newest lines
    (roughly 5-10x faster, at the cost of tens of MB of RAM). Lite keeps nothing
    between rebuilds and builds the report in a short-lived helper process, so
    the always-running service stays small. Both produce identical reports."""
    res = system_resources()
    detected = "full" if res["ram_mb"] >= FULL_MIN_RAM_MB and res["cpus"] >= 2 else "lite"
    want = (cfg.get("resource_profile") or "auto").strip().lower()
    return (want if want in ("full", "lite") else detected), detected, res


def up_power(cfg, since):
    """Upstream channel power readings since a time: [(ts, ch, dBmV or None)], by time."""
    rows = []
    for p in files_since(cfg, "channels", since):
        e = _file_rows(p, since)
        if e is not None:
            rows.extend(r for r in e.rows if r[0] >= since)
    rows.sort(key=lambda r: r[0])
    return rows


def read_csvs(paths, since):
    rows = []
    for p in sorted(paths):
        e = _file_rows(p, since)
        if e is None:
            continue
        summary = os.path.basename(p).startswith("summary-")
        for r in e.rows:
            try:
                if int(r["ts"]) >= since:
                    r = dict(r) if ROWCACHE is not None else r
                    rows.append(scrub_levels(r) if summary else r)
            except (KeyError, ValueError):
                pass
    rows.sort(key=lambda r: int(r["ts"]))
    return rows


def files_since(cfg, kind, since):
    first = time.strftime("%Y-%m", time.localtime(since))
    return [p for p in sorted(glob.glob(os.path.join(cfg["data_dir"], kind + "-????-??.csv*")))
            if re.search(r"(\d{4}-\d{2})\.csv(\.gz)?$", p) and
            re.search(r"(\d{4}-\d{2})\.csv(\.gz)?$", p).group(1) >= first]


def _locked(c):
    """False only when the modem says the channel is not locked. Drivers whose
    pages show no lock status (or another word for it) keep every channel."""
    t = (c.get("lock") or "").strip().lower()
    return not (t.startswith("not") or "unlock" in t or t in ("no", "false"))


# A working modem never reports downstream power this low or SNR of zero; such
# values are placeholders from unlocked channels. Rows written before 1.9.1 took
# levels from every channel, so a sample taken mid-disconnect can hold them.
DS_POWER_FLOOR = -25.0
LEVEL_KEYS_DS = ("ds_power_min", "ds_power_max", "ds_power_avg", "ds_snr_min", "ds_snr_avg")


def scrub_levels(r):
    """Blank downstream levels in a summary row that come from unlocked channels.
    Counts (errors, reboots, re-registrations) are left alone."""
    snr, pmin = fv(r, "ds_snr_min"), fv(r, "ds_power_min")
    if (snr is not None and snr <= 0) or (pmin is not None and pmin < DS_POWER_FLOOR):
        for k in LEVEL_KEYS_DS:
            if r.get(k) not in ("", None):
                r[k] = ""
        r["_scrubbed"] = 1
    return r


def fv(r, k):
    try:
        v = r.get(k, "")
        return float(v) if v not in ("", None) else None
    except ValueError:
        return None


def bucketize(points, bucket, how):
    """points: list of (ts, value). Returns [(bucket_start, agg)]."""
    if bucket <= 0:
        return [(t, v) for t, v in points if v is not None]
    out, cur, vals = [], None, []
    for t, v in points:
        b = t - t % bucket
        if b != cur:
            if vals:
                out.append((cur, agg(vals, how)))
            cur, vals = b, []
        if v is not None:
            vals.append(v)
    if vals:
        out.append((cur, agg(vals, how)))
    return out


def agg(vals, how):
    if how == "max":
        return max(vals)
    if how == "min":
        return min(vals)
    if how == "sum":
        return sum(vals)
    return round(sum(vals) / len(vals), 2)


RANGES = [("24h", 86400, 0), ("7d", 7 * 86400, 1800), ("30d", 30 * 86400, 7200)]


SETUP_ERRORS = ("no modem password", "login failed", "modem rejected login")


def modem_down(r):
    """A failed sample that reflects the line/modem, not our own setup
    (missing or wrong password are excluded from outage statistics)."""
    if r.get("ok") == "1":
        return False
    err = (r.get("error") or "").lower()
    return not any(e in err for e in SETUP_ERRORS)


def build_report(cfg):
    rowcache_prune()
    now = int(time.time())
    longest = max(r[1] for r in RANGES)
    since = now - longest
    summ = read_csvs(files_since(cfg, "summary", since), since)
    chans = up_power(cfg, since)
    events = read_csvs([os.path.join(cfg["data_dir"], "events.csv")], since)
    links = read_csvs(files_since(cfg, "link", since), since)
    interval = int(fnum(cfg, "interval"))

    data = {"generated": time.strftime("%Y-%m-%d %H:%M:%S"), "now": now, "interval": interval,
            "report_interval": report_every(cfg),
            "thresholds": {k: fnum(cfg, k) for k in
                           ("us_power_min", "us_power_max", "ds_power_min", "ds_power_max", "ds_snr_min")},
            "ranges": {}}

    us_ids = sorted({r[1] for r in chans}, key=lambda x: (num(x) or 0, x))[:8]

    mark_reboots(summ)  # derived from history so old rows are classified the same way
    # Link counters: recomputed from the cumulative columns. Cable/port errors and
    # NIC receive overruns (rx_missed: router CPU/buffer) are kept apart.
    prevl = {}
    for r in links:
        pr = prevl.get(r.get("dev"))
        tot = lambda x: sum(int(fv(x, k) or 0) for k in LINK_ERR_KEYS)
        r["_err"] = max(0, tot(r) - tot(pr)) if pr else 0
        r["_missed"] = max(0, int(fv(r, "rx_missed") or 0) - int(fv(pr, "rx_missed") or 0)) if pr else 0
        prevl[r.get("dev")] = r

    for name, span, bucket in RANGES:
        lo = now - span
        s = [r for r in summ if int(r["ts"]) >= lo]
        c = [r for r in chans if r[0] >= lo]
        ev = [e for e in events if int(e["ts"]) >= lo]
        lk = [r for r in links if int(r["ts"]) >= lo]
        b = bucket
        series = {
            "us_power": [{"name": _f("Ch %s", ch), "pts": bucketize(
                [(r[0], r[2]) for r in c if r[1] == ch], b, "max")} for ch in us_ids],
            "ds_snr": [{"name": _t("Lowest channel"), "pts": bucketize([(int(r["ts"]), fv(r, "ds_snr_min")) for r in s], b, "min")},
                       {"name": _t("Average"), "pts": bucketize([(int(r["ts"]), fv(r, "ds_snr_avg")) for r in s], b, "avg")}],
            "ds_power": [{"name": _t("Highest channel"), "pts": bucketize([(int(r["ts"]), fv(r, "ds_power_max")) for r in s], b, "max")},
                         {"name": _t("Lowest channel"), "pts": bucketize([(int(r["ts"]), fv(r, "ds_power_min")) for r in s], b, "min")}],
            "uncorr": [{"name": _t("Uncorrectable codewords"), "pts": bucketize([(int(r["ts"]), fv(r, "uncorr_delta")) for r in s], b, "sum")}],
            "loss": [{"name": _t("Internet"), "pts": bucketize([(int(r["ts"]), fv(r, "ping_loss")) for r in s], b, "max")},
                     {"name": _t("ISP gateway (first hop)"), "pts": bucketize([(int(r["ts"]), fv(r, "gw_loss")) for r in s], b, "max")}],
            "latency": [{"name": _t("Internet"), "pts": bucketize([(int(r["ts"]), fv(r, "ping_avg_ms")) for r in s], b, "avg")},
                        {"name": _t("ISP gateway (first hop)"), "pts": bucketize([(int(r["ts"]), fv(r, "gw_avg_ms")) for r in s], b, "avg")}],
            "drops": [{"name": _t("Short dropouts"), "pts": bucketize([(int(r["ts"]), fv(r, "hr_drops")) for r in s], b, "sum")}],
            "game": [{"name": _t("Average"), "pts": bucketize([(int(r["ts"]), fv(r, "game_avg")) for r in s], b, "avg")},
                     {"name": _t("Worst 5% latency (p95)"), "pts": bucketize([(int(r["ts"]), fv(r, "game_p95")) for r in s], b, "max")},
                     {"name": _t("Jitter"), "pts": bucketize([(int(r["ts"]), fv(r, "game_jitter")) for r in s], b, "max")}],
            "game_loss": [{"name": _t("Packet loss"), "pts": bucketize([(int(r["ts"]), fv(r, "game_loss")) for r in s], b, "max")}],
            "jitter": [{"name": _t("Worst 5% latency (p95)"), "pts": bucketize([(int(r["ts"]), fv(r, "hr_p95")) for r in s], b, "max")},
                       {"name": _t("Jitter"), "pts": bucketize([(int(r["ts"]), fv(r, "hr_jitter")) for r in s], b, "max")}],
            "temp": [{"name": _t("Outdoor temperature"), "step": max(b, 1800),
                      "pts": bucketize([(int(r["ts"]), fv(r, "temp")) for r in s], max(b, 1800), "avg")}],
            "link_err": [{"name": _t("Link errors"), "pts": bucketize([(int(r["ts"]), r["_err"]) for r in lk], b, "sum")}],
            "missed": [{"name": _t("Missed packets"), "pts": bucketize([(int(r["ts"]), r["_missed"]) for r in lk], b, "sum")}],
        }
        failed = [r for r in s if modem_down(r)]
        reboots = [r for r in s if r["_reb"]]
        usmax = [fv(r, "us_power_max") for r in s if fv(r, "us_power_max") is not None]
        tiles = {
            "T3": sum(1 for e in ev if e["type"] == "T3"),
            "T4": sum(1 for e in ev if e["type"] == "T4"),
            "DRW": sum(1 for e in ev if e["type"] == "DRW"),
            "uncorr": int(sum(fv(r, "uncorr_delta") or 0 for r in s)),
            "us_max": max(usmax) if usmax else None,
            "reboots": len(reboots),
            "relocks": sum(1 for r in s if r["_rel"]),
            "failed": len(failed),
            "loss_polls": sum(1 for r in s if (fv(r, "ping_loss") or 0) > 0),
            "polls": len(s),
            "link_err": int(sum(r["_err"] for r in lk)),
            "missed": int(sum(r["_missed"] for r in lk)),
            "missed_flag": any(r["_missed"] > 100 for r in lk),
            "link_drops": int(sum(fv(r, "link_drops") or 0 for r in lk)),
            "link_dev": lk[-1]["dev"] if lk else "",
            "link_speed": lk[-1]["speed"] if lk else "",
            "link_on": bool(lk),
            "drops": int(sum(fv(r, "hr_drops") or 0 for r in s)),
            "longest": int(max([fv(r, "hr_longest") or 0 for r in s] + [0])),
            "lostch": sum(1 for r in s if fv(r, "ds_base") is not None and ((fv(r, "ds_locked") or 0) < fv(r, "ds_base") or (fv(r, "us_locked") or 0) < (fv(r, "us_base") or 0))),
        }
        data["ranges"][name] = {"bucket": b, "series": series, "tiles": tiles, "span": span,
                                "game_hours": game_hours(s) if any(fv(r, "game_sent") for r in s) else []}

    # Downstream errors per channel: heatmap per range + daily ingress check
    try:
        specs = {"24h": (now - 86400, 3600), "7d": (now - 7 * 86400, 4 * 3600),
                 "30d": (now - 30 * 86400, 86400)}
        chm, chinfo = channel_uncorr(cfg, specs)
        for name, (lo, size) in specs.items():
            if name in data["ranges"]:
                data["ranges"][name]["heat"] = heat_matrix(chm.get(name, {}), chinfo, lo, size, now)
        data["ingress"] = ingress_findings(chm.get("30d", {}), chinfo)
    except Exception as e:
        log("channel analysis error: %r" % e)
        data["ingress"] = []

    # Daily table (30 days)
    days = {}
    for i in range(30):
        d = time.strftime("%Y-%m-%d", time.localtime(now - i * 86400))
        days[d] = {"T3": 0, "T4": 0, "SYNC": 0, "PROVISION": 0, "DRW": 0, "uncorr": 0, "reboots": 0, "failed": 0, "loss": 0, "polls": 0, "us_max": None, "link_err": 0, "link_drops": 0, "relocks": 0, "missed": 0}
    for e in events:
        d = e["time"][:10]
        if d in days and e["type"] in ("T3", "T4", "SYNC", "PROVISION", "DRW"):
            days[d][e["type"]] += 1
    for r in summ:
        d = r["time"][:10]
        if d not in days:
            continue
        x = days[d]
        x["polls"] += 1
        x["uncorr"] += int(fv(r, "uncorr_delta") or 0)
        x["reboots"] += 1 if r["_reb"] else 0
        x["relocks"] += 1 if r["_rel"] else 0
        x["failed"] += 1 if modem_down(r) else 0
        x["loss"] += 1 if (fv(r, "ping_loss") or 0) > 0 else 0
        u = fv(r, "us_power_max")
        if u is not None:
            x["us_max"] = u if x["us_max"] is None else max(x["us_max"], u)
    for r in links:
        d = r["time"][:10]
        if d in days:
            days[d]["link_err"] += r["_err"]
            days[d]["missed"] += r["_missed"]
            days[d]["link_drops"] += int(fv(r, "link_drops") or 0)
    data["days"] = [dict(day=k, **v) for k, v in sorted(days.items(), reverse=True)]

    # Compact per-sample rows so the page can recount everything from any start
    # time (the "since maintenance entry" filter).
    daylist = sorted({r["time"][:10] for r in summ} | {e["time"][:10] for e in events}
                     | {r["time"][:10] for r in links})
    di = {d: i for i, d in enumerate(daylist)}
    data["daylist"] = daylist
    data["samples"] = [[int(r["ts"]), 1 if modem_down(r) else 0, 1 if r["_reb"] else 0, 1 if r["_rel"] else 0,
                        int(fv(r, "uncorr_delta") or 0) if r.get("ok") == "1" else 0, fv(r, "us_power_max"),
                        fv(r, "ping_loss"), di[r["time"][:10]], int(fv(r, "hr_drops") or 0),
                        1 if fv(r, "ds_base") is not None and ((fv(r, "ds_locked") or 0) < fv(r, "ds_base") or
                                                               (fv(r, "us_locked") or 0) < (fv(r, "us_base") or 0)) else 0]
                       for r in summ]
    data["evc"] = [[int(e["ts"]), e["type"], di[e["time"][:10]]] for e in events
                   if e["type"] in ("T3", "T4", "SYNC", "PROVISION", "DRW")]
    data["lk"] = [[int(r["ts"]), r["_err"], r["_missed"], int(fv(r, "link_drops") or 0), di[r["time"][:10]]]
                  for r in links]
    data["link_info"] = {"dev": links[-1].get("dev", ""), "speed": links[-1].get("speed", "")} if links else {}
    data["isp"] = cfg.get("isp_name", "").strip()
    unit = "\u00b0F" if (cfg.get("weather_unit") or "C").upper().startswith("F") else "\u00b0C"
    data["temp_unit"] = unit
    data["weather_on"] = bool((cfg.get("weather_lat") or "").strip()) or any(fv(r, "temp") is not None for r in summ)
    data["weather_notes"] = weather_text(weather_effects(summ), unit) if data["weather_on"] else []
    data["traces"] = read_traces(cfg, now - 30 * 86400)
    data["outage_map"] = outage_map_checks(cfg, now - 30 * 86400)
    data["outage_map_name"] = outage_providers().get((cfg.get("outage_provider") or "").lower(), {}).get("name", "")
    data["hires_on"] = cfg.get("hires_ping", "0") == "1" or any(fv(r, "hr_sent") for r in summ)
    data["game_on"] = cfg.get("game_ping", "0") == "1" or any(fv(r, "game_sent") for r in summ)
    if data["game_on"]:
        last = next((r.get("game_target") for r in reversed(summ) if r.get("game_target")), "")
        data["game_name"] = game_label(cfg, last)
        data["game_target"] = last
    data["probe"] = load_state(cfg).get("probe") if data["hires_on"] else None
    if data["probe"] and data["probe"].get("why"):
        # stored in English; the three reasons are in the catalog (Settings shows them too)
        data["probe"] = dict(data["probe"], why=_t(data["probe"]["why"]))
    sp = speed_rows(cfg, now - 90 * 86400)
    data["speed"] = [[int(r["ts"]), fv(r, "down_mbps"), fv(r, "up_mbps"), fv(r, "idle_ms"), fv(r, "loaded_ms"), r.get("error", "")]
                     for r in sp]
    # plan speeds are Mb/s; ignore values that can't be (e.g. kb/s typed by mistake)
    data["plan"] = [v if v and v <= 10000 else None for v in (fnum(cfg, "plan_down"), fnum(cfg, "plan_up"))]
    data["sqm"] = list(sqm_limits())
    try:
        data["credit"] = credit_months(cfg) if cfg.get("credit_enabled", "1") == "1" else None
    except Exception as e:
        log("credit summary error: %r" % e)
        data["credit"] = None
    data["backup"] = load_state(cfg).get("backup_last") if cfg.get("backup_enabled", "0") == "1" else None
    data["title"] = cfg.get("report_title", "").strip()
    data["note"] = cfg.get("report_note", "").strip()
    data.pop("days", None)  # the page builds the daily table itself (see "samples")

    # Outages: consecutive failed polls or 100% loss, grouped
    outs = group_outages(summ, interval)
    for r in summ:
        if modem_down(r) and not is_outage(r) and "password" not in (r.get("error") or ""):
            outs.append({"start": int(r["ts"]), "end": int(r["ts"]), "polls": 0,
                         "why": _f("Modem status page didn't answer, but the internet was working (%s%% ping loss): not an outage",
                                   r.get("ping_loss") or 0)})
    for r in summ:
        if r["_reb"]:
            outs.append({"start": int(r["ts"]), "end": int(r["ts"]), "polls": 0, "why": _t("Modem rebooted (uptime reset)")})
        elif r["_rel"]:
            outs.append({"start": int(r["ts"]), "end": int(r["ts"]), "polls": 0,
                         "why": _t("Modem lost signal and re-registered (no reboot; uptime kept counting)")})
    for r in summ:
        if fv(r, "ds_base") is not None and r.get("ok") == "1":
            dl, db = int(fv(r, "ds_locked") or 0), int(fv(r, "ds_base"))
            ul, ub = int(fv(r, "us_locked") or 0), int(fv(r, "us_base") or 0)
            if dl < db or ul < ub:
                outs.append({"start": int(r["ts"]), "end": int(r["ts"]), "polls": 0,
                             "why": _f("Channels missing: %d of %d downstream, %d of %d upstream locked", dl, db, ul, ub)})
        if (fv(r, "hr_drops") or 0) > 0:
            outs.append({"start": int(r["ts"]), "end": int(r["ts"]), "polls": 0,
                         "why": fmt(_nt(int(fv(r, "hr_drops")), "%d short dropout (longest %d s) in 1-second pings",
                                         "%d short dropouts (longest %d s) in 1-second pings"),
                                     int(fv(r, "hr_drops")), int(fv(r, "hr_longest") or 0))})
    for r in links:
        n = int(fv(r, "link_drops") or 0)
        if n:
            outs.append({"start": int(r["ts"]), "end": int(r["ts"]), "polls": 0,
                         "why": fmt(_nt(n, "Router-to-modem Ethernet link (%s) went down %d time",
                                         "Router-to-modem Ethernet link (%s) went down %d times"), r["dev"], n)})
        if r.get("speed_changed") == "1":
            outs.append({"start": int(r["ts"]), "end": int(r["ts"]), "polls": 0,
                         "why": _f("Link speed on %s changed to %s Mb/s", r["dev"], r.get("speed") or "?")})
        e = r["_err"]
        if e:
            outs.append({"start": int(r["ts"]), "end": int(r["ts"]), "polls": 0,
                         "why": fmt(_nt(e, "%d Ethernet error on %s (CRC/alignment/collisions)",
                                         "%d Ethernet errors on %s (CRC/alignment/collisions)"), e, r["dev"])})
        if r["_missed"] > 100:
            outs.append({"start": int(r["ts"]), "end": int(r["ts"]), "polls": 0,
                         "why": _f("%d packets missed by %s (NIC receive overrun: router CPU/buffer, not the cable)",
                                   r["_missed"], r["dev"])})
    outs.sort(key=lambda o: o["start"], reverse=True)
    data["incidents"] = [{"ts": o["start"], "start": time.strftime("%Y-%m-%d %H:%M", time.localtime(o["start"])),
                          "end": time.strftime("%Y-%m-%d %H:%M", time.localtime(o["end"])),
                          "mins": round((o["end"] - o["start"]) / 60 + (interval / 60 if o["polls"] else 0)),
                          "why": o["why"]} for o in outs[:200]]

    data["events"] = [{"ts": int(e["ts"]), "time": e["time"], "type": e["type"], "prio": e["prio"], "msg": e["message"]}
                      for e in reversed(events) if e["type"] != "LOGIN"][:300]

    last = summ[-1] if summ else {}
    data["latest"] = {k: v for k, v in last.items() if not k.startswith("_")}
    data["modem_info"] = load_state(cfg).get("modem_info", {})

    # Maintenance log + 24 h before/after summary
    def window(lo, hi):
        rows = [r for r in summ if lo <= int(r["ts"]) < hi]
        okr = [r for r in rows if r.get("ok") == "1"]
        if not okr:
            return None
        med = lambda k: (lambda v: sorted(v)[len(v) // 2] if v else None)([fv(r, k) for r in okr if fv(r, k) is not None])
        hrs = (int(rows[-1]["ts"]) - int(rows[0]["ts"]) + interval) / 3600.0
        unc = sum(int(fv(r, "uncorr_delta") or 0) for r in okr)
        ev = [e for e in events if lo <= int(e["ts"]) < hi]
        return {"ds": [med("ds_power_min"), med("ds_power_max")], "us": [med("us_power_min"), med("us_power_max")],
                "uncorr_day": round(unc * 24 / hrs) if hrs >= 1 else None, "hours": round(hrs, 1),
                "t3t4": sum(1 for e in ev if e["type"] in ("T3", "T4")),
                "drw": sum(1 for e in ev if e["type"] == "DRW")}
    def settled_after(t, mtype=""):
        """First healthy sample at/after t that is followed by another healthy one:
        modem reachable, no reboot/re-registration, no packet loss. Used as the
        start of 'show data since' for entries without an end time, so the
        disruption of the work itself (a reboot, a re-registration) is excluded.
        Searches up to an hour; falls back to t."""
        cand = [r for r in summ if t < int(r["ts"]) <= t + 3600]
        if mtype == "modem-reboot":
            # a sample taken seconds after the command can still see the old uptime:
            # start only after the sample that saw the reboot, if there is one
            hit = [i for i, r in enumerate(cand) if r["_reb"] and int(r["ts"]) <= t + 1800]
            if hit:
                cand = cand[hit[0] + 1:]
        ok = lambda r: (r.get("ok") == "1" and not r["_reb"] and not r["_rel"]
                        and (fv(r, "ping_loss") or 0) == 0)
        for i, r in enumerate(cand):
            if ok(r) and i + 1 < len(cand) and ok(cand[i + 1]):
                return int(r["ts"])
        return t
    mrows = sorted(load_maint(cfg), key=lambda r: int(r["ts"]))
    maint = []
    for i, r in enumerate(mrows, 1):
        t0 = int(r["ts"])
        t1 = int(r["end_ts"]) if r.get("end_ts") else t0
        since = t1 if t1 > t0 else settled_after(t0, r["type"])
        maint.append({"n": i, "id": r["id"], "ts": t0, "end": t1 if t1 > t0 else None, "since": since,
                      "time": r["time"][:16], "end_time": r.get("end_time", "")[:16], "type": r["type"],
                      "note": r["note"], "source": r["source"], "status": r["status"],
                      "before": window(t0 - 86400, t0), "after": window(t1, t1 + 86400)})
    data["maint"] = maint

    # Downloads: link CSVs (never state.json, which holds the session key)
    web = cfg["web_dir"]
    dl = os.path.join(web, "data")
    os.makedirs(dl, exist_ok=True)
    for d in (web, dl):
        os.chmod(d, 0o755)
    for p in glob.glob(os.path.join(cfg["data_dir"], "*.csv*")):
        os.chmod(p, 0o644)  # symlinked into the web dir for download
    for p in glob.glob(os.path.join(dl, "*.csv*")):
        os.remove(p)
    files = []
    for p in sorted(glob.glob(os.path.join(cfg["data_dir"], "*.csv")) +
                    glob.glob(os.path.join(cfg["data_dir"], "*.csv.gz")), reverse=True):
        n = os.path.basename(p)
        try:
            os.symlink(p, os.path.join(dl, n))
        except OSError:
            shutil.copy(p, os.path.join(dl, n))
        files.append({"name": n, "kb": round(os.path.getsize(p) / 1024)})
    data["files"] = files

    page = i18n_page(HTML).replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":")).replace("</", "<\\/"))
    tmp = os.path.join(web, "index.html.tmp")
    with open(tmp, "w") as f:
        f.write(page)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(web, "index.html"))
    return os.path.join(web, "index.html")


HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{Cable modem signal report}}</title>
<style>
.viz-root{color-scheme:light;--surface-0:#f4f4f2;--surface-1:#fcfcfb;--border:#e3e2de;--grid:#ecebe7;
--text-primary:#0b0b0b;--text-secondary:#52514e;--text-muted:#77766f;--band:rgba(12,163,12,.08);--band-line:rgba(12,163,12,.45);
--s1:#2a78d6;--s2:#eb6834;--s3:#1baf7a;--s4:#eda100;--s5:#e87ba4;--s6:#008300;--s7:#6250d6;--s8:#e34948;
--critical:#d03b3b;--warning:#b77d00;--good:#0a7f0a}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme=light])) .viz-root{color-scheme:dark;--surface-0:#121211;--surface-1:#1a1a19;--border:#2e2e2b;--grid:#262624;
--text-primary:#f0efec;--text-secondary:#c3c2b7;--text-muted:#8f8e86;--band:rgba(12,163,12,.12);--band-line:rgba(12,163,12,.6);
--s1:#3987e5;--s2:#d95926;--s3:#199e70;--s4:#c98500;--s5:#d55181;--s6:#0ca30c;--s7:#9085e9;--s8:#e66767;--critical:#e66767;--warning:#fab219;--good:#0ca30c}}
*{box-sizing:border-box}body{margin:0}
.viz-root{background:var(--surface-0);color:var(--text-primary);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;padding:16px;min-height:100vh}
h1{font-size:20px;margin:0 0 2px}h2{font-size:15px;margin:0 0 2px}
.sub{color:var(--text-secondary);font-size:13px}
.bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:14px 0}
.seg{display:inline-flex;border:1px solid var(--border);border-radius:8px;overflow:hidden;background:var(--surface-1)}
.seg button{border:0;background:none;color:var(--text-secondary);padding:6px 14px;font:inherit;cursor:pointer}
.seg button[aria-pressed=true]{background:var(--text-primary);color:var(--surface-1)}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin-bottom:14px}
.tile{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:10px 12px}
.tile .k{font-size:12px;color:var(--text-secondary)}.tile .v{font-size:24px;font-weight:600;font-variant-numeric:tabular-nums}
.tile .n{font-size:12px;color:var(--text-muted)}
.tile.bad .v::before{content:"\25B2 ";font-size:13px;color:var(--critical)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(460px,1fr));gap:12px}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:12px 12px 6px;position:relative}
.legend{display:flex;flex-wrap:wrap;gap:4px 12px;font-size:12px;color:var(--text-secondary);margin:4px 0 2px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
svg{display:block;width:100%;height:auto;overflow:visible}
.axis text{fill:var(--text-muted);font-size:11px}.gl{stroke:var(--grid)}
.tip{position:absolute;pointer-events:none;background:var(--surface-1);border:1px solid var(--border);border-radius:8px;padding:6px 8px;font-size:12px;box-shadow:0 2px 8px rgba(0,0,0,.15);display:none;white-space:nowrap;z-index:5}
.tip b{font-weight:600}.tip i{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:4px}
table{width:100%;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid var(--grid)}th{color:var(--text-secondary);font-weight:600;position:sticky;top:0;background:var(--surface-1)}
td.num,th.num{text-align:right}td:first-child,th:first-child{white-space:nowrap}.scroll{max-height:380px;overflow:auto}
.flag{color:var(--critical);font-weight:600}
.mk{font-size:12px;color:var(--text-secondary);margin:-4px 0 10px}
.badge{display:inline-block;font-size:11px;padding:1px 6px;border-radius:9px;border:1px solid var(--border);color:var(--text-secondary)}
#maint td:nth-child(3){white-space:nowrap}
#maint a.sl{font-size:12px;cursor:pointer;margin-left:4px;white-space:nowrap}
#maint tr.sel td{background:color-mix(in srgb,var(--s1) 10%,transparent)}
.ba{font-size:12px;color:var(--text-secondary);white-space:nowrap}
select#since{font:inherit;padding:5px 8px;border:1px solid var(--border);border-radius:8px;background:var(--surface-1);color:var(--text-primary);max-width:420px}
.since{display:none;margin:-4px 0 12px;padding:8px 12px;border:1px solid var(--border);border-left:3px solid var(--s1);border-radius:8px;background:var(--surface-1);font-size:13px}
.since a{cursor:pointer}
.stale{margin-top:8px;color:var(--critical);font-weight:600;font-size:13px}
.section{margin-top:14px}.empty{color:var(--text-muted);padding:20px 4px}
a{color:var(--s1)}
.hm-leg{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--text-secondary);margin:6px 0}
.hm-leg span.g{display:inline-block;width:120px;height:10px;border-radius:2px;background:linear-gradient(90deg,color-mix(in srgb,var(--s1) 12%,var(--surface-1)),var(--s1))}
.ing{margin:8px 0 4px;padding:8px 12px;border-radius:8px;border:1px solid var(--border);border-left:3px solid var(--critical);font-size:13px}
.ing.ok{border-left-color:var(--good)}.ing ul{margin:4px 0 0;padding-left:18px}
details summary{cursor:pointer;color:var(--text-secondary);font-size:13px;margin:4px 0}
</style></head>
<body><div class="viz-root">
<h1 id="h1">{{Cable modem signal report}}</h1>
<div class="sub" id="gen"></div>
<div class="bar"><span class="sub">{{Time range}}</span><div class="seg" id="rng"></div><span class="sub" style="margin-left:12px">{{Show data since}}</span><select id="since"></select></div>
<div class="since" id="sinceBanner"></div>
<div class="tiles" id="tiles"></div>
<div class="mk" id="mk"></div>
<div class="grid" id="charts"></div>
<div class="card section" id="ghCard" style="display:none"><h2 id="ghTitle"></h2><div class="sub" id="ghNote"></div><div id="gh"></div></div>
<div class="card section" id="heatCard"><h2>{{Downstream errors by channel}}</h2><div class="sub">{{Uncorrectable codewords per downstream channel (rows, by frequency) over time (columns). Darker = more errors. Errors confined to a few adjacent rows usually mean <b>RF ingress</b>: an outside signal leaking into the cable through a damaged line, loose connector or bad tap. Errors across every row point to wideband noise or weak signal.}}</div><div id="ingress"></div><div id="heat"></div></div>
<div class="card section"><h2>{{Maintenance log}}</h2><div class="sub">{{Repairs, calls, reboots and router changes, numbered to match the dashed markers on the charts. "Before" and "after" are the 24 hours on each side (median power range, uncorrectables per day, T3/T4 timeouts, upstream power warnings). Add or edit entries on the router's <b>Maintenance Log</b> tab or with <code>modem-monitor mark</code>.}}</div><div class="scroll"><table id="maint"></table></div></div>
<div class="card section"><h2 id="daysTitle">{{Daily summary (last 30 days)}}</h2><div class="sub">{{Counts from the modem event log and from this router's polls. Rows with trouble are marked.}}</div><div class="scroll"><table id="days"></table></div></div>
<div class="card section"><h2>{{Incidents}}</h2><div class="sub">{{Times the modem couldn't be reached, pings failed completely, or the modem rebooted.}}</div><div class="scroll"><table id="inc"></table></div></div>
<div class="card section" id="speedCard" style="display:none"><h2>{{Speed tests}}</h2><div class="sub" id="speedNote"></div><div id="speed"></div></div>
<div class="card section" id="creditCard" style="display:none"><h2>{{Outages by month}}</h2><div class="sub">{{Outages (modem unreachable or no traffic getting through) and modem re-registrations, leaving out planned work: technician visits, reboots you started, and router or wiring changes. Use <b>Credit letter</b> on the router's Cable Modem page for a request letter.}}</div><div class="scroll"><table id="credit"></table></div><div class="sub" id="backupNote" style="margin-top:6px"></div></div>
<div class="card section" id="omCard" style="display:none"><h2 id="omTitle"></h2><div class="sub">{{Looked up automatically while packets were being lost (at most every 15 minutes; retried after the connection came back if the internet was down). An outage listed for your area at the time points to a known problem in the ISP's network; none listed means the ISP had not acknowledged one.}}</div><div class=scroll><table id="om"></table></div></div>
<div class="card section" id="traceCard" style="display:none"><h2>{{Path traces during packet loss}}</h2><div class="sub">{{Saved automatically when pings lose packets (at most every 15 minutes), with MTR when the <code>mtr</code> package is installed (loss and latency per hop over several rounds), otherwise traceroute. The first hops after this router belong to the ISP. Loss that starts at one hop and carries through to the destination is real; loss at a single middle hop with clean hops after it is usually that router deprioritizing pings to itself.}}</div><div id="traces"></div></div>
<div class="card section"><h2>{{Modem event log}}</h2><div class="sub">{{New log entries collected since monitoring began. Login entries from this monitor are hidden.}}</div><div class="scroll"><table id="ev"></table></div></div>
<div class="card section"><h2>{{Raw data (CSV)}}</h2><div class="sub">{{Download these and attach them to a complaint or ticket. To get everything in one file, use <b>Download all data</b> on the router's Cable Modem page, or run <code>modem-monitor export</code>.}}</div><div id="files"></div></div>
</div>
<script>
const I18=/*__I18N__*/null||{t:{}};const _=s=>{const v=I18.t[s];return typeof v==="string"&&v?v:s};
const PLU=(()=>{try{return new Function("n","return +("+(I18.plural||"(n != 1)")+")")}catch(e){return n=>+(n!=1)}})();
const N_=(n,a,b)=>{const v=I18.t[a];return Array.isArray(v)&&v.length?v[Math.min(Math.max(PLU(n)|0,0),v.length-1)]:(n==1?a:b)};
const F_=(s,...a)=>{let i=0;return s.replace(/%(?:(\d+)\$)?[sdf%]/g,(m,p)=>m==="%%"?"%":String((p?a[p-1]:a[i++])??""))};

const D=/*__DATA__*/null;
const $=s=>document.querySelector(s),esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const T=D.thresholds;let R=localStorage&&(()=>{try{return localStorage.getItem("mm-range")}catch(e){return null}})()||"7d";
if(!D.ranges[R])R="7d";
const ls=(k,v)=>{try{if(v===undefined)return localStorage.getItem(k);localStorage.setItem(k,v)}catch(e){return null}};
const startOfEntry=m=>m.since||m.end||m.ts;
const hm=t=>new Date(t*1000).toLocaleString([], {month:"short",day:"numeric",hour:"numeric",minute:"2-digit"});
let SID=ls("mm-since-id")||"";const ENT=()=>(D.maint||[]).find(m=>String(m.id)===SID);if(!ENT())SID="";
let SINCE=ENT()?startOfEntry(ENT()):0;
{const t=D.title||(D.isp?F_(_("Cable modem signal report \u2013 %s"),D.isp):_("Cable modem signal report"));document.title=t;$("#h1").textContent=t;
 if(D.note){const n=document.createElement("div");n.className="sub";n.style.marginBottom="2px";n.textContent=D.note;$("#h1").after(n)}}
(()=>{const L=D.latest||{},mins=v=>Math.round(v/60),fmt=t=>new Date(t*1000).toLocaleString([], {month:"short",day:"numeric",hour:"numeric",minute:"2-digit"});
 const parts=[];if(L.ts){parts.push(L.ok==="1"?F_(_("Newest sample %s"),fmt(+L.ts)):F_(_("Newest sample %s (modem unreachable: %s)"),fmt(+L.ts),L.error||"?"))}else{parts.push(_("No samples yet"))}
 parts.push(F_(_("report built %s"),fmt(D.now)));
 const MI=D.modem_info||{};if(MI.model)parts.push(F_(_("%s firmware %s"),MI.model,MI.firmware||"?"));
 parts.push(D.report_interval>D.interval?F_(_("a sample every %d min, report rebuilt every %d min"),mins(D.interval),mins(D.report_interval)):F_(_("a sample every %d min"),mins(D.interval)));
 $("#gen").textContent=parts.join(" \u00b7 ");
 if(L.ts){const age=Date.now()/1000-(+L.ts),lim=Math.max(D.interval,D.report_interval)*2+120;if(age>lim){const w=document.createElement("div");w.className="stale";const ago=age<5400?F_(N_(mins(age),"%d minute","%d minutes"),mins(age)):age<172800?F_(N_(Math.round(age/3600),"%d hour","%d hours"),Math.round(age/3600)):F_(N_(Math.round(age/86400),"%d day","%d days"),Math.round(age/86400));w.textContent="\u25B2 "+F_(_("No new samples for %s. Check that the modem-monitor service is running."),ago);$("#gen").after(w)}}})();
const CH=[
 {id:"us_power",title:_("Upstream transmit power"),unit:"dBmV",band:[T.us_power_min,T.us_power_max],note:_("Per channel. Power climbing toward the top of the range usually means signal loss in the line or tap. Above the range means the modem is shouting to be heard."),how:"max"},
 {id:"ds_snr",title:_("Downstream SNR"),unit:"dB",band:[T.ds_snr_min,null],note:_("SC-QAM channels. Dips below the line indicate noise on the line."),how:"min"},
 {id:"ds_power",title:"Downstream receive power",unit:"dBmV",band:[T.ds_power_min,T.ds_power_max],note:"Highest and lowest channel.",how:""},
 {id:"uncorr",title:_("Uncorrectable codewords"),unit:_("per interval"),bars:true,note:_("Data the modem received too damaged to repair. Spikes line up with noise or ingress.")},
 {id:"loss",title:_("Packet loss"),unit:"%",bars:true,note:F_(_("Pings from this router to the internet and to %s\u2019s gateway (the first hop past the modem). Loss to the gateway too means the problem is on the local cable segment; loss only further out is beyond it."),D.isp||_("the ISP"))},
 {id:"latency",title:_("Ping latency"),unit:"ms",note:_("Average round-trip time to the internet and to the ISP gateway.")},
 {id:"link_err",title:_("Router\u2013modem Ethernet errors"),unit:_("per interval"),bars:true,note:F_(_("CRC, alignment and collision counters on the router's WAN port. Should stay at zero; errors here point to the router\u2013modem cable or ports, not %s."),D.isp||_("your ISP"))},
 {id:"missed",title:_("Router NIC missed packets"),unit:_("per interval"),bars:true,note:_("Packets the router's WAN port dropped because its receive buffer filled (router CPU/IRQ load). A router tuning issue, not a line or cable fault.")}];
if(D.hires_on){CH.push({id:"drops",title:_("Short dropouts"),unit:_("count"),bars:true,note:F_(_("From one ping per second to %s: runs of lost pings too short for the regular samples to catch (they show up in games and calls as freezes)."),D.probe?D.probe.target+" ("+D.probe.why+")":F_(_("%s\u2019s gateway"),D.isp||_("the ISP")))});
 CH.push({id:"jitter",title:_("Jitter and worst latency"),unit:"ms",note:_("From the 1-second pings: p95 is the latency the slowest 5% of pings exceeded; jitter is the average change between consecutive pings.")})}
if(D.game_on){const gn=D.game_name||D.game_target||_("game server");
 CH.push({id:"game",title:F_(_("Game server latency: %s"),gn),unit:"ms",note:F_(_("One ping per second to %s, measured separately from the other pings. Average and worst 5% (p95) round-trip time, and jitter (the average change between consecutive pings)."),D.game_target||gn)});
 CH.push({id:"game_loss",title:F_(_("Game server packet loss: %s"),gn),unit:"%",bars:true,note:_("Share of the 1-second pings to the game server that got no reply.")})}
if(D.weather_on)CH.push({id:"temp",title:_("Outdoor temperature"),unit:D.temp_unit,note:(D.weather_notes&&D.weather_notes.length?D.weather_notes.join(" "):_("From Open-Meteo for the configured location. Compare with upstream power and errors: faults in outdoor cabling often change with temperature or rain."))});
const fmtT=(t,span)=>{const d=new Date(t*1000);return span<=86400*1.2?d.toLocaleTimeString([], {hour:"numeric",minute:"2-digit"}):span<=86400*4?d.toLocaleDateString([], {month:"short",day:"numeric"})+" "+d.toLocaleTimeString([], {hour:"numeric"}):d.toLocaleDateString([], {month:"short",day:"numeric"})};
const fmtFull=t=>new Date(t*1000).toLocaleString([], {month:"short",day:"numeric",hour:"numeric",minute:"2-digit"});
function nice(lo,hi,n){if(lo===hi){lo-=1;hi+=1}const s=Math.pow(10,Math.floor(Math.log10((hi-lo)/n)));const st=[1,2,2.5,5,10].map(m=>m*s).find(x=>(hi-lo)/x<=n)||s*10;const a=Math.floor(lo/st)*st,b=Math.ceil(hi/st)*st,t=[];for(let v=a;v<=b+st/2;v+=st)t.push(+v.toFixed(6));return t}
function chart(c,rg){
 const card=document.createElement("div");card.className="card";
 const X0=Math.max(D.now-rg.span,SINCE||0);
 const ser=rg.series[c.id].map((s,i)=>({name:s.name,ci:i+1,step:s.step||0,pts:s.pts.filter(p=>p[0]>=X0)})).filter(s=>s.pts.length);
 card.innerHTML="<h2>"+esc(c.title)+" <span class=sub>("+esc(c.unit)+")</span></h2><div class=sub>"+esc(c.note)+"</div>";
 if(!ser.length){card.innerHTML+="<div class=empty>"+_("No data yet.")+"</div>";return card}
 if(ser.length>1)card.innerHTML+="<div class=legend>"+ser.map(s=>"<span><i style='background:var(--s"+s.ci+")'></i>"+esc(s.name)+"</span>").join("")+"</div>";
 const W=520,H=200,L=40,Rr=10,Tp=8,B=22,x0=X0,x1=D.now,span=x1-x0;
 let vals=ser.flatMap(s=>s.pts.map(p=>p[1]));if(c.band){c.band.forEach(v=>{if(v!=null)vals.push(v)})}
 let lo=Math.min(...vals),hi=Math.max(...vals);if(c.bars)lo=0;if(c.id==="loss")hi=Math.max(hi,10);if(c.bars&&hi===0)hi=1;
 const ticks=nice(lo,hi,4);lo=ticks[0];hi=ticks[ticks.length-1];
 const X=t=>L+(t-x0)/(x1-x0)*(W-L-Rr),Y=v=>Tp+(1-(v-lo)/(hi-lo))*(H-Tp-B);
 let g="<svg viewBox='0 0 "+W+" "+H+"' role=img aria-label='"+esc(c.title)+"'>";
 g+="<g class=axis>";ticks.forEach(v=>{g+="<line class=gl x1="+L+" x2="+(W-Rr)+" y1="+Y(v)+" y2="+Y(v)+" /><text x="+(L-6)+" y="+(Y(v)+4)+" text-anchor=end>"+v+"</text>"});
 const nx=4;for(let i=0;i<=nx;i++){const t=x0+(x1-x0)*i/nx;g+="<text x="+X(t)+" y="+(H-4)+" text-anchor="+(i===0?"start":i===nx?"end":"middle")+">"+esc(fmtT(t,span))+"</text>"}g+="</g>";
 if(c.band){const a=c.band[0]!=null?Y(Math.max(lo,Math.min(hi,c.band[0]))):Tp,b=c.band[1]!=null?Y(Math.max(lo,Math.min(hi,c.band[1]))):Tp;
  g+="<rect x="+L+" width="+(W-L-Rr)+" y="+Math.min(a,b)+" height="+Math.abs(a-b)+" fill='var(--band)'/>";
  c.band.forEach(v=>{if(v!=null&&v>=lo&&v<=hi)g+="<line x1="+L+" x2="+(W-Rr)+" y1="+Y(v)+" y2="+Y(v)+" stroke='var(--band-line)' stroke-dasharray='4 3'/>"})}
 const MK=(D.maint||[]).filter(m=>(m.end||m.ts)>=x0&&m.ts<=x1);
 MK.forEach(m=>{if(m.end){const xa=X(Math.max(m.ts,x0)),xb=X(Math.min(m.end,x1));g+="<rect x="+xa.toFixed(1)+" y="+Tp+" width="+Math.max(1,xb-xa).toFixed(1)+" height="+(H-Tp-B)+" fill='var(--text-secondary)' fill-opacity='0.08'/>"}});
 const grp=[];MK.slice().sort((a,b)=>a.ts-b.ts).forEach(m=>{const x=X(Math.max(m.ts,x0)),l=grp[grp.length-1];if(l&&x-l.x<16){l.ms.push(m)}else grp.push({x:x,ms:[m]})});
 grp.forEach(G=>{const ns=G.ms.map(m=>m.n),lab=ns.length===1?ns[0]:(ns[ns.length-1]-ns[0]===ns.length-1?ns[0]+"\u2013"+ns[ns.length-1]:ns.join(",")),op=G.ms.every(m=>m.status==="suggested")?0.45:0.9,right=G.x>W-Rr-40;
  g+="<line x1="+G.x.toFixed(1)+" x2="+G.x.toFixed(1)+" y1="+Tp+" y2="+(H-B)+" stroke='var(--text-secondary)' stroke-opacity='"+op+"' stroke-dasharray='3 3'/><text x="+(right?G.x-3:G.x+3).toFixed(1)+" y="+(Tp+10)+" font-size='10' text-anchor='"+(right?"end":"start")+"' fill='var(--text-secondary)' fill-opacity='"+op+"'>"+lab+"</text>"});
 const step=Math.max(rg.bucket||D.interval,...ser.map(s=>s.step||0)),gap=step*3;  // a series may be coarser (weather: 30 min)
 ser.forEach(s=>{const col="var(--s"+s.ci+")";
  if(c.bars){const nS=ser.length,full=Math.max(1,(W-L-Rr)*step/(x1-x0)-1),bw=Math.max(1,full/nS),off=(s.ci-1)*bw;s.pts.forEach(p=>{if(p[1]>0){const y=Y(p[1]);g+="<rect x="+(X(p[0])+off).toFixed(1)+" y="+y.toFixed(1)+" width="+bw.toFixed(1)+" height="+(Y(0)-y).toFixed(1)+" rx=1 fill='"+col+"'/>"}})}
  else{let d="",prev=null;s.pts.forEach(p=>{d+=(prev===null||p[0]-prev>gap?"M":"L")+X(p[0]).toFixed(1)+","+Y(p[1]).toFixed(1);prev=p[0]});
   g+="<path d='"+d+"' fill=none stroke='"+col+"' stroke-width=2 stroke-linejoin=round stroke-linecap=round />";
   /* a point with no neighbor close enough to join would be invisible as a line: draw it as a dot */
   s.pts.forEach((p,i)=>{const a=s.pts[i-1],z=s.pts[i+1];if((!a||p[0]-a[0]>gap)&&(!z||z[0]-p[0]>gap))g+="<circle cx="+X(p[0]).toFixed(1)+" cy="+Y(p[1]).toFixed(1)+" r=2.5 fill='"+col+"'/>"});
}});
 g+="<line class=xh x1=0 x2=0 y1="+Tp+" y2="+(H-B)+" stroke='var(--text-muted)' stroke-dasharray='2 2' style='display:none'/><rect class=hit x="+L+" y="+Tp+" width="+(W-L-Rr)+" height="+(H-Tp-B)+" fill=transparent /></svg>";
 card.insertAdjacentHTML("beforeend",g+"<div class=tip></div>");
 const svg=card.querySelector("svg"),tip=card.querySelector(".tip"),xh=card.querySelector(".xh");
 svg.addEventListener("mousemove",e=>{const r=svg.getBoundingClientRect(),sx=(e.clientX-r.left)*W/r.width;const t=x0+(sx-L)/(W-L-Rr)*(x1-x0);
  let best=null;ser.forEach(s=>s.pts.forEach(p=>{const d=Math.abs(p[0]-t);if(!best||d<best)best=d}));if(best===null||best>step*2){tip.style.display="none";xh.style.display="none";return}
  let rows=[],tt=null;ser.forEach(s=>{let q=null;s.pts.forEach(p=>{if(!q||Math.abs(p[0]-t)<Math.abs(q[0]-t))q=p});if(q&&Math.abs(q[0]-t)<=step*2){tt=tt??q[0];rows.push("<div><i style='background:var(--s"+s.ci+")'></i>"+esc(s.name)+": <b>"+q[1]+"</b> "+esc(c.unit===_("per interval")?"":c.unit)+"</div>")}});
  MK.filter(m=>Math.abs(m.ts-t)<=(x1-x0)/60||(m.end&&t>=m.ts&&t<=m.end)).forEach(m=>rows.push("<div class=sub>#"+m.n+" "+esc(m.type)+": "+esc(m.note.length>70?m.note.slice(0,70)+"\u2026":m.note)+"</div>"));
  xh.setAttribute("x1",X(tt));xh.setAttribute("x2",X(tt));xh.style.display="";
  tip.innerHTML="<div class=sub>"+fmtFull(tt)+(rg.bucket?" "+F_(_("(+%d min)"),Math.round(rg.bucket/60)):"")+"</div>"+rows.join("");tip.style.display="block";
  const cr=card.getBoundingClientRect();let lx=e.clientX-cr.left+12;if(lx+tip.offsetWidth>cr.width)lx=e.clientX-cr.left-tip.offsetWidth-12;tip.style.left=lx+"px";tip.style.top=(e.clientY-cr.top+12)+"px"});
 svg.addEventListener("mouseleave",()=>{tip.style.display="none";xh.style.display="none"});
 return card}
function count(lo){
 const t={T3:0,T4:0,DRW:0,uncorr:0,us_max:null,reboots:0,relocks:0,failed:0,loss_polls:0,polls:0,link_err:0,missed:0,missed_flag:false,link_drops:0,drops:0,lostch:0};
 (D.evc||[]).forEach(e=>{if(e[0]>=lo&&(e[1]==="T3"||e[1]==="T4"||e[1]==="DRW"))t[e[1]]++});
 (D.samples||[]).forEach(r=>{if(r[0]<lo)return;t.polls++;t.failed+=r[1];t.reboots+=r[2];t.relocks+=r[3];t.uncorr+=r[4];t.drops+=r[8]||0;t.lostch+=r[9]||0;if(r[5]!=null)t.us_max=t.us_max==null?r[5]:Math.max(t.us_max,r[5]);if((r[6]||0)>0)t.loss_polls++});
 (D.lk||[]).forEach(r=>{if(r[0]<lo)return;t.link_err+=r[1];t.missed+=r[2];t.link_drops+=r[3];if(r[2]>100)t.missed_flag=true});
 return t}
function tiles(rg){const t=count(Math.max(D.now-rg.span,SINCE||0)),u=T.us_power_max,li=D.link_info||{};
 const ofS=F_(N_(t.polls,"of %d sample","of %d samples"),t.polls);
 const items=[[_("T3 timeouts"),t.T3,_("upstream ranging failures"),t.T3>0],[_("T4 timeouts"),t.T4,_("modem lost contact, reset"),t.T4>0],[_("Upstream power warnings"),t.DRW,_("dynamic range window violations"),t.DRW>0],[_("Uncorrectable codewords"),t.uncorr.toLocaleString(),_("damaged downstream data"),t.uncorr>0],
  [_("Peak upstream power"),t.us_max==null?"\u2013":t.us_max+" dBmV",F_(_("guideline max %s"),u),t.us_max!=null&&t.us_max>u],[_("Modem reboots"),t.reboots,_("uptime reset"),t.reboots>0],[_("Re-registrations"),t.relocks,_("lost signal, no reboot"),t.relocks>0],
  [_("Modem unreachable"),t.failed,ofS,t.failed>0],[_("Samples with packet loss"),t.loss_polls,ofS,t.loss_polls>0]];
 if(D.hires_on)items.push([_("Short dropouts"),t.drops,_("from 1-second pings"),t.drops>0]);
 items.push([_("Samples with missing channels"),t.lostch,_("partial service"),t.lostch>0]);
 if((D.lk||[]).length)items.push([_("Router\u2013modem Ethernet errors"),t.link_err,F_(N_(t.link_drops,"%d link drop","%d link drops"),t.link_drops)+" \u00b7 "+(li.dev||"WAN")+(li.speed?" "+li.speed+" Mb/s":""),t.link_err>0||t.link_drops>0]);
 if((D.lk||[]).length&&t.missed)items.push([_("Router NIC missed packets"),t.missed.toLocaleString(),t.missed_flag?_("over 100 in one sample: router tuning"):_("receive-buffer overruns"),t.missed_flag]);
 $("#tiles").innerHTML=items.map(i=>"<div class='tile"+(i[3]?" bad":"")+"'><div class=k>"+esc(i[0])+"</div><div class=v>"+esc(i[1])+"</div><div class=n>"+esc(i[2])+"</div></div>").join("")}
function sinceUI(){const M=(D.maint||[]).slice().reverse();
 $("#since").innerHTML="<option value=''>"+esc(_("All data"))+"</option>"+M.map(m=>"<option value='"+esc(m.id)+"'"+(String(m.id)===SID?" selected":"")+">"+esc(F_(_("after #%d %s \u2013 %s (%s)"),m.n,m.type,m.note.length>48?m.note.slice(0,48)+"\u2026":m.note,(m.end_time||m.time).slice(5,16)))+"</option>").join("");
 const b=$("#sinceBanner"),m=ENT();
 if(m){b.style.display="block";b.innerHTML=F_(_("Showing only data after <b>#%d %s</b> (%s): %s."),m.n,esc(m.type),esc(m.end_time||m.time),esc(m.note))+" "+F_(m.end?_("Counts, charts and tables start at <b>%s</b> (when it ended)."):SINCE>m.ts?(m.type==="modem-reboot"?_("Counts, charts and tables start at <b>%s</b> (the first clean samples after it, so the reboot itself isn\u2019t counted)."):_("Counts, charts and tables start at <b>%s</b> (the first clean samples after it, so the work itself isn\u2019t counted).")):_("Counts, charts and tables start at <b>%s</b>."),hm(SINCE))+" <a id=sinceClear>"+_("Show all data")+"</a>";$("#sinceClear").onclick=()=>setSince(0)}
 else{b.style.display="none";b.innerHTML=""}}
function setSince(id){SID=String(id||"");ls("mm-since-id",SID);SINCE=ENT()?startOfEntry(ENT()):0;sinceUI();render();tables()}
function render(){const rg=D.ranges[R];$("#rng").innerHTML=Object.keys(D.ranges).map(k=>"<button aria-pressed="+(k===R)+" data-r="+k+">"+k+"</button>").join("");
 tiles(rg);const g=$("#charts");g.innerHTML="";
 const mk=(D.maint||[]).filter(m=>(m.end||m.ts)>=Math.max(D.now-rg.span,SINCE||0)).length;$("#mk").textContent=mk?F_(N_(mk,"Dashed lines on the charts mark %d maintenance log entry (numbers match the Maintenance log below). Hover a chart for details.","Dashed lines on the charts mark %d maintenance log entries (numbers match the Maintenance log below). Hover a chart for details."),mk):"";
 CH.forEach(c=>g.appendChild(chart(c,rg)));gameHours(rg);heat(rg);speed(rg);credit()}
function gameHours(rg){const H=rg.game_hours||[],card=$("#ghCard");if(!D.game_on||!H.length){card.style.display="none";return}card.style.display="";
 const gn=D.game_name||D.game_target||_("game server"),days=Math.round(rg.span/86400);
 $("#ghTitle").textContent=F_(_("Game server latency by hour of day: %s"),gn);
 $("#ghNote").textContent=F_(N_(days,"Median of each sample's average and worst 5% (p95) latency, grouped by the hour it was taken, over the last %s day. Compare evenings with late nights: if latency climbs in the busy evening hours and drops overnight, the network is congested at peak times.","Median of each sample's average and worst 5% (p95) latency, grouped by the hour it was taken, over the last %s days. Compare evenings with late nights: if latency climbs in the busy evening hours and drops overnight, the network is congested at peak times."),days);
 const W=760,Ht=230,L=44,Rm=12,T=12,B=40,pw=W-L-Rm,ph=Ht-T-B,cw=pw/24;
 const mx=Math.max(1,...H.map(h=>Math.max(h.avg||0,h.p95||0)));const step=mx>200?50:mx>100?25:mx>40?10:5,top=Math.ceil(mx/step)*step;
 const y=v=>T+ph-(v/top)*ph;let s="<svg viewBox='0 0 "+W+" "+Ht+"' role='img' aria-label='"+esc(_("Game server latency by hour of day"))+"' style='width:100%;height:auto'>";
 for(let v=0;v<=top;v+=step)s+="<line class=gl x1="+L+" x2="+(W-Rm)+" y1="+y(v)+" y2="+y(v)+"></line><text class=axis x="+(L-6)+" y="+(y(v)+4)+" text-anchor=end font-size=11 fill='var(--text-muted)'>"+v+"</text>";
 const fh=h=>new Date(2000,0,1,h).toLocaleTimeString([], {hour:"numeric"});
 for(let h=0;h<24;h+=3)s+="<text x="+(L+cw*h+cw/2)+" y="+(Ht-B+16)+" text-anchor=middle font-size=11 fill='var(--text-muted)'>"+esc(fh(h))+"</text>";
 const bw=Math.max(3,(cw-6)/2);
 H.forEach(o=>{const x0=L+cw*o.h+(cw-2*bw-2)/2,tip=esc(F_(_("%s: average %s ms, p95 %s ms, loss %s%% (%s samples)"),fh(o.h),o.avg??"–",o.p95??"–",o.loss??"–",o.n));
  s+="<g><title>"+tip+"</title><rect x="+(L+cw*o.h)+" y="+T+" width="+cw+" height="+ph+" fill=transparent></rect>";
  if(o.avg!=null)s+="<rect x="+x0+" y="+y(o.avg)+" width="+bw+" height="+Math.max(1,T+ph-y(o.avg))+" rx=2 fill='var(--s1)'></rect>";
  if(o.p95!=null)s+="<rect x="+(x0+bw+2)+" y="+y(o.p95)+" width="+bw+" height="+Math.max(1,T+ph-y(o.p95))+" rx=2 fill='var(--s2)'></rect>";
  if(o.loss)s+="<circle cx="+(L+cw*o.h+cw/2)+" cy="+(Ht-B+28)+" r=3.5 fill='var(--critical)'></circle>";
  s+="</g>"});
 s+="<text x=4 y="+(T+8)+" font-size=11 fill='var(--text-muted)'>ms</text></svg>";
 const lg="<div class=sub style='display:flex;gap:14px;flex-wrap:wrap'><span><span style='display:inline-block;width:10px;height:10px;border-radius:2px;background:var(--s1)'></span> "+esc(_("Average"))+"</span><span><span style='display:inline-block;width:10px;height:10px;border-radius:2px;background:var(--s2)'></span> "+esc(_("Worst 5% latency (p95)"))+"</span><span><span style='display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--critical)'></span> "+esc(_("Hour with packet loss"))+"</span></div>";
 $("#gh").innerHTML=lg+s}
function speed(rg){const S=(D.speed||[]),card=$("#speedCard");if(!S.length){card.style.display="none";return}card.style.display="";
 /* one bar pair per test (daily tests are far apart on a time axis); at least the last 14 tests */
 const x0=Math.max(D.now-rg.span,SINCE||0),inR=S.filter(r=>r[0]>=x0),P=(inR.length>=14?inR:S.filter(r=>r[0]>=(SINCE||0)).slice(-14)).slice(-60);
 const pd=D.plan[0],pu=D.plan[1],pct=!!(pd&&pu),last=S[S.length-1],ok=P.filter(r=>r[1]!=null||r[2]!=null);
 const med=a=>{const v=a.filter(x=>x!=null).sort((x,y)=>x-y);return v.length?v[Math.floor(v.length/2)]:null};
 const f1=v=>v==null?"–":(v>=100?Math.round(v):v),pp=(v,pl)=>v==null||!pl?"":" ("+Math.round(v/pl*100)+"%)";
 const md=med(ok.map(r=>r[1])),mu=med(ok.map(r=>r[2])),li=med(ok.map(r=>r[3])),ll=med(ok.map(r=>r[4]));
 const sq=D.sqm||[],ed=pd&&sq[0]?Math.min(pd,sq[0]):pd,eu=pu&&sq[1]?Math.min(pu,sq[1]):pu;  /* the router's own shaper caps the tests */
 const low=pct?ok.filter(r=>(r[1]!=null&&r[1]<0.8*ed)||(r[2]!=null&&r[2]<0.8*eu)).length:0,fail=P.filter(r=>r[5]).length;
 const T=[[_("Latest"),f1(last[1])+" / "+f1(last[2]),F_(_("Mb/s down / up · %s"),fmtFull(last[0])),!!last[5]],
  [F_(N_(P.length,"Median (%d test)","Median (%d tests)"),P.length),f1(md)+" / "+f1(mu),"Mb/s"+(pct?" · "+F_(_("%d%% / %d%% of plan"),Math.round(md/pd*100),Math.round(mu/pu*100)):""),false],
  [_("Latency idle → load"),f1(li)+" → "+f1(ll),_("ms (median)")+(li!=null&&ll!=null?" · "+(ll-li>30?_("bufferbloat"):_("no bufferbloat")):""),li!=null&&ll!=null&&ll-li>30],
  [pct?_("Below 80% of plan"):_("Failed tests"),pct?F_(_("%d of %d"),low,ok.length):String(fail),pct?((ed<pd||eu<pu)?_("of SQM cap where lower"):_("tests"))+(fail?" \u00b7 "+F_(_("%d failed"),fail):""):F_(_("of %d"),P.length),pct?low>0:fail>0]];
 $("#speedNote").innerHTML="<div class=tiles style='margin:8px 0 6px'>"+T.map(i=>"<div class='tile"+(i[3]?" bad":"")+"'><div class=k>"+esc(i[0])+"</div><div class=v>"+esc(i[1])+"</div><div class=n>"+esc(i[2])+"</div></div>").join("")+"</div>"+
  (sq[0]||sq[1]?F_(_("Measured from this router; the router\u2019s traffic shaping (SQM %s Mb/s) caps these results, so tests are judged against whichever is lower, the plan or the SQM limit."),(sq[0]?F_(_("%d down"),Math.round(sq[0])):"")+(sq[0]&&sq[1]?" / ":"")+(sq[1]?F_(_("%d up"),Math.round(sq[1])):"")):_("Measured from this router; traffic shaping on the router (SQM) caps these results."))+(pct?" "+F_(_("Bars show each test as a percentage of your plan (%s down / %s up Mb/s), so download and upload share one scale."),pd,pu):(pd||pu?"":" "+_("Set your plan speeds under Settings → Speed tests to compare each test with what you pay for.")))+(last[5]?" "+F_(_("Latest error: %s"),esc(last[5])):"");
 if(!P.length){$("#speed").innerHTML="<div class=empty>"+_("No tests yet.")+"</div>";return}
 const lab=r=>{const d=new Date(r[0]*1000);return (d.getMonth()+1)+"/"+d.getDate()};
 const tip=r=>esc(F_(_("%s: %s down%s / %s up%s Mb/s; latency %s ms idle, %s ms loaded"),fmtFull(r[0]),r[1]??"–",pp(r[1],pd),r[2]??"–",pp(r[2],pu),r[3]??"–",r[4]??"–"))+(r[5]?"; "+esc(r[5]):"");
 function bars(series,unit,refs,H){/* series: [[name,color,valueFn]] */
  const W=1000,L=50,Rr=56,Tp=8,B=22,n=P.length,vals=P.flatMap(r=>series.map(x=>x[2](r))).filter(v=>v!=null).concat(refs.map(x=>x[0]));
  const t=nice(0,Math.max(1,...vals),4),hi=t[t.length-1],Y=v=>Tp+(1-v/hi)*(H-Tp-B),slot=(W-L-Rr)/n,gapw=Math.min(8,slot*0.25),bw=Math.max(1.5,(slot-gapw)/series.length-1);
  let g="<svg viewBox='0 0 "+W+" "+H+"' role=img aria-label='"+esc(_("Speed tests"))+"'><g class=axis>";
  t.forEach(v=>{g+="<line class=gl x1="+L+" x2="+(W-Rr)+" y1="+Y(v)+" y2="+Y(v)+" /><text x="+(L-6)+" y="+(Y(v)+4)+" text-anchor=end>"+v+"</text>"});
  const every=Math.max(1,Math.ceil(n/12));P.forEach((r,i)=>{if(i%every===0||i===n-1)g+="<text x="+(L+slot*i+slot/2).toFixed(1)+" y="+(H-5)+" text-anchor=middle>"+lab(r)+"</text>"});g+="</g>";
  /* reference lines; their labels sit in the right margin, nudged apart so close lines stay readable */
  const lbl=refs.map(x=>({y:Y(x[0]),t:x[1]})).sort((p,q)=>p.y-q.y);for(let i=1;i<lbl.length;i++)if(lbl[i].y-lbl[i-1].y<13)lbl[i].y=lbl[i-1].y+13;
  refs.forEach(x=>{g+="<line x1="+L+" x2="+(W-Rr)+" y1="+Y(x[0])+" y2="+Y(x[0])+" stroke='var(--text-secondary)' stroke-opacity=.7 stroke-dasharray='"+x[2]+"'/>"});
  lbl.forEach(l=>{g+="<text x="+(W-Rr+6)+" y="+(l.y+4).toFixed(1)+" text-anchor=start font-size=11 fill='var(--text-secondary)'>"+l.t+"</text>"});
  P.forEach((r,i)=>{series.forEach((x,k)=>{const v=x[2](r),X=L+slot*i+gapw/2+k*(bw+1);
   if(v==null){g+="<text x="+(X+bw/2).toFixed(1)+" y="+(Y(0)-3)+" text-anchor=middle font-size=10 fill='var(--critical)'>×<title>"+tip(r)+"</title></text>";return}
   const y=Y(v);g+="<rect x="+X.toFixed(1)+" y="+y.toFixed(1)+" width="+bw.toFixed(1)+" height="+Math.max(0,Y(0)-y).toFixed(1)+" rx=2 fill='"+x[1]+"'><title>"+tip(r)+"</title></rect>"})});
  return g+"</svg>"}
 const leg=n=>"<div class=legend>"+n.map(x=>"<span><i style='background:"+x[1]+"'></i>"+x[0]+"</span>").join("")+"</div>";
 if(pct){const S2=[[_("Download % of plan"),"var(--s1)",r=>r[1]==null?null:Math.round(r[1]/pd*1000)/10],[_("Upload % of plan"),"var(--s2)",r=>r[2]==null?null:Math.round(r[2]/pu*1000)/10]];
  const R2=[[100,_("plan"),"5 4"],[80,"80%","2 4"]];
  if(sq[0]&&sq[0]<pd&&sq[1]&&sq[1]<pu&&Math.abs(sq[0]/pd-sq[1]/pu)<0.03)R2.push([Math.round(sq[0]/pd*100),"SQM","8 3 2 3"]);
  else{if(sq[0]&&sq[0]<pd)R2.push([Math.round(sq[0]/pd*100),"SQM \u2193","8 3 2 3"]);if(sq[1]&&sq[1]<pu)R2.push([Math.round(sq[1]/pu*100),"SQM \u2191","8 3 2 3"])}
  $("#speed").innerHTML=leg(S2)+bars(S2,"%",R2,220)}
 else{const D1=[[_("Download"),"var(--s1)",r=>r[1]]],U1=[[_("Upload"),"var(--s2)",r=>r[2]]];
  const rd=(pd?[[pd,_("plan"),"5 4"]]:[]).concat(sq[0]?[[Math.round(sq[0]),"SQM","8 3 2 3"]]:[]),ru=(pu?[[pu,_("plan"),"5 4"]]:[]).concat(sq[1]?[[Math.round(sq[1]),"SQM","8 3 2 3"]]:[]);
  $("#speed").innerHTML="<div><b>"+_("Download")+"</b> <span class=sub>Mb/s</span>"+bars(D1,"",rd,170)+"</div><div style='margin-top:8px'><b>"+_("Upload")+"</b> <span class=sub>Mb/s</span>"+bars(U1,"",ru,170)+"</div>"}}
function credit(){const C=D.credit,card=$("#creditCard");if(!C||!C.length){card.style.display="none";return}card.style.display="";
 const pr=C.some(m=>m.price);
 $("#credit").innerHTML="<tr><th>"+_("Month")+"</th><th class=num>"+_("Outages")+"</th><th class=num>"+_("Minutes")+"</th><th class=num>"+_("Re-registrations / reboots")+"</th>"+(D.hires_on?"<th class=num>"+_("Short dropouts")+"</th>":"")+"<th class=num>"+_("Days affected")+"</th>"+(pr?"<th class=num>"+_("Credit (prorated / per day)")+"</th>":"")+"</tr>"+
  C.map(m=>"<tr><td>"+m.month+"</td><td class=num>"+(m.outages_n??"")+"</td><td class=num>"+m.minutes+(m.logged_n?" <span class=sub title='"+esc(_("Outages you logged for times before monitoring; not measured"))+"'>"+F_(_("(+%d logged)"),m.logged_n)+"</span>":"")+"</td><td class=num>"+m.rereg+"</td>"+(D.hires_on?"<td class=num>"+m.drops+"</td>":"")+"<td class=num>"+m.days.length+"</td>"+(pr?"<td class=num>"+(m.price?"$"+m.prorated.toFixed(2)+" / $"+m.per_day.toFixed(2):"–")+"</td>":"")+"</tr>").join("");
 const b=D.backup;$("#backupNote").innerHTML=b?(b.ok?esc(F_(_("Last off-router backup: %s (%s)"),fmtFull(b.ts),b.msg)):"<span class=flag>▲ "+esc(F_(_("Off-router backup failed %s: %s"),fmtFull(b.ts),b.msg))+"</span>"):""}

function heat(rg){const H=rg.heat,el=$("#heat"),lo=Math.max(D.now-rg.span,SINCE||0);
 const ING=(D.ingress||[]).filter(i=>i.ts+86400>lo&&i.ts>=D.now-rg.span-86400);
 const nar=ING.filter(i=>i.kind==="narrow"),wid=ING.filter(i=>i.kind==="wide");
 $("#ingress").innerHTML=(!ING.length)?"<div class='ing ok'>"+_("No day in this range had 1,000+ uncorrectables, so there is no error pattern to judge.")+"</div>":
  "<div class=ing>"+(nar.length?F_(N_(nar.length,"<b>Likely ingress on %d day</b>: most errors were on 3 adjacent channels.","<b>Likely ingress on %d days</b>: most errors were on 3 adjacent channels."),nar.length)+"<ul>"+nar.slice().reverse().map(i=>"<li>"+F_(_("%s: <b>%s%%</b> of %s on %s–%s MHz (ch %s)"),i.day,i.share,i.total.toLocaleString(),i.fmin,i.fmax,i.chs.map(esc).join(", "))+(i.ofdm?"; "+F_(_("%s on OFDM"),i.ofdm.toLocaleString()):"")+"</li>").join("")+"</ul>":"")+
  (wid.length?(nar.length?"<div style='margin-top:6px'>":"<div>")+F_(_("<b>Spread across the band</b> on %s."),wid.map(i=>i.day+" ("+i.total.toLocaleString()+")").join(", "))+"</div>":"")+"</div>";
 if(!H||!H.rows.length){el.innerHTML="<div class=empty>"+_("No per-channel data yet.")+"</div>";return}
 const ci=H.cols.map((c,i)=>c+H.size>lo?i:-1).filter(i=>i>=0);if(!ci.length){el.innerHTML="<div class=empty>"+_("No data in this period.")+"</div>";return}
 const rows=H.rows,mx=Math.max(1,...H.v.flatMap(r=>ci.map(i=>r[i]))),lg=v=>v>0?Math.log10(v+1)/Math.log10(mx+1):0;
 const W=1000,Lp=118,rh=Math.max(7,Math.min(14,Math.floor(420/rows.length))),Tp=4,B=20,Hh=Tp+rows.length*rh+B,cw=(W-Lp-4)/ci.length;
 let g="<div class=hm-leg>0<span class=g></span>"+(H.size>=86400?F_(_("%s per day (log scale)"),mx.toLocaleString()):F_(_("%s per %s h (log scale)"),mx.toLocaleString(),H.size/3600))+"</div><svg viewBox='0 0 "+W+" "+Hh+"' role=img aria-label='"+esc(_("Uncorrectable codewords per channel and time"))+"'>";
 rows.forEach((r,j)=>{const y=Tp+j*rh;if(rows.length<=40||j%2===0)g+="<text class=axis x="+(Lp-6)+" y="+(y+rh-2)+" text-anchor=end font-size=10 fill='var(--text-muted)'>"+(r.ofdm?"OFDM ":"")+r.freq+" MHz"+"</text>";
  ci.forEach((i,k)=>{const v=H.v[j][i];g+="<rect x="+(Lp+k*cw).toFixed(1)+" y="+y+" width="+Math.max(1,cw-1).toFixed(1)+" height="+(rh-1)+" rx=1 fill='"+(v>0?"color-mix(in srgb,var(--s1) "+Math.round(12+88*lg(v))+"%,var(--surface-1))":"var(--grid)")+"'/>"})});
 const nx=Math.min(5,ci.length-1);for(let q=0;q<=nx;q++){const k=nx?Math.round(q*(ci.length-1)/nx):0;g+="<text x="+(Lp+k*cw+cw/2).toFixed(1)+" y="+(Hh-5)+" text-anchor=middle font-size=10 fill='var(--text-muted)'>"+esc(fmtT(H.cols[ci[k]],rg.span))+"</text>"}
 g+="<rect class=hit x="+Lp+" y="+Tp+" width="+(W-Lp-4)+" height="+(rows.length*rh)+" fill=transparent /></svg><div class=tip></div>";
 el.innerHTML=g;const svg=el.querySelector("svg"),tip=el.querySelector(".tip"),card=$("#heatCard");
 svg.addEventListener("mousemove",e=>{const b=svg.getBoundingClientRect(),sx=(e.clientX-b.left)*W/b.width,sy=(e.clientY-b.top)*Hh/b.height;const k=Math.floor((sx-Lp)/cw),j=Math.floor((sy-Tp)/rh);
  if(k<0||k>=ci.length||j<0||j>=rows.length){tip.style.display="none";return}const r=rows[j],t=H.cols[ci[k]],v=H.v[j][ci[k]];
  tip.innerHTML="<div class=sub>"+fmtFull(t)+" "+(H.size>=86400?_("(+1 day)"):F_(_("(+%s h)"),H.size/3600))+"</div><div>"+(r.ofdm?"OFDM ":F_(_("Ch %s"),esc(r.ch))+" · ")+r.freq+" MHz: "+F_(_("<b>%s</b> uncorrectables"),v.toLocaleString())+"</div>";tip.style.display="block";
  const cr=card.getBoundingClientRect();let lx=e.clientX-cr.left+12;if(lx+tip.offsetWidth>cr.width)lx=e.clientX-cr.left-tip.offsetWidth-12;tip.style.left=lx+"px";tip.style.top=(e.clientY-cr.top+12)+"px"});
 svg.addEventListener("mouseleave",()=>{tip.style.display="none"})}

$("#rng").addEventListener("click",e=>{const r=e.target.dataset.r;if(r){R=r;try{localStorage.setItem("mm-range",r)}catch(x){}render()}});
$("#since").addEventListener("change",e=>setSince(e.target.value));
sinceUI();render();
const n=v=>v==null?"\u2013":v;
function tables(){const lo=SINCE||0,DL=D.daylist||[],K=DL.map(()=>({T3:0,T4:0,SYNC:0,PROVISION:0,DRW:0,uncorr:0,us_max:null,reboots:0,relocks:0,failed:0,loss:0,link_err:0,link_drops:0,missed:0,polls:0,any:false}));
 (D.evc||[]).forEach(e=>{if(e[0]>=lo){K[e[2]][e[1]]++;K[e[2]].any=true}});
 (D.samples||[]).forEach(r=>{if(r[0]<lo)return;const x=K[r[7]];x.any=true;x.polls++;x.failed+=r[1];x.reboots+=r[2];x.relocks+=r[3];x.uncorr+=r[4];if(r[5]!=null)x.us_max=x.us_max==null?r[5]:Math.max(x.us_max,r[5]);if((r[6]||0)>0)x.loss++});
 (D.lk||[]).forEach(r=>{if(r[0]<lo)return;const x=K[r[4]];x.any=true;x.link_err+=r[1];x.missed+=r[2];x.link_drops+=r[3]});
 const rows=DL.map((d,i)=>Object.assign({day:d},K[i])).filter(x=>x.any).reverse().slice(0,30);
 $("#daysTitle").textContent=lo?_("Daily summary (since the selected entry)"):_("Daily summary (last 30 days)");
 $("#days").innerHTML=rows.length?"<tr><th>"+_("Day")+"</th><th class=num>T3</th><th class=num>T4</th><th class=num>"+_("Sync loss")+"</th><th class=num>"+_("DHCP/provisioning fail")+"</th><th class=num>"+_("Power range (DRW)")+"</th><th class=num>"+_("Uncorrectables")+"</th><th class=num>"+_("Peak US power")+"</th><th class=num>"+_("Reboots")+"</th><th class=num>"+_("Re-reg.")+"</th><th class=num>"+_("Unreachable")+"</th><th class=num>"+_("Loss samples")+"</th><th class=num>"+_("Link errors")+"</th><th class=num>"+_("Link drops")+"</th><th class=num>"+_("NIC missed")+"</th><th class=num>"+_("Samples")+"</th></tr>"+
 rows.map(d=>{const bad=d.T3||d.T4||d.PROVISION||d.link_err||d.link_drops||d.reboots||d.relocks||d.failed||(d.us_max!=null&&d.us_max>T.us_power_max);return"<tr><td"+(bad?" class=flag":"")+">"+(bad?"\u25B2 ":"")+d.day+"</td><td class=num>"+d.T3+"</td><td class=num>"+d.T4+"</td><td class=num>"+d.SYNC+"</td><td class=num>"+d.PROVISION+"</td><td class=num>"+d.DRW+"</td><td class=num>"+d.uncorr.toLocaleString()+"</td><td class=num>"+n(d.us_max)+"</td><td class=num>"+d.reboots+"</td><td class=num>"+d.relocks+"</td><td class=num>"+d.failed+"</td><td class=num>"+d.loss+"</td><td class=num>"+d.link_err+"</td><td class=num>"+d.link_drops+"</td><td class=num>"+d.missed.toLocaleString()+"</td><td class=num>"+d.polls+"</td></tr>"}).join(""):"<tr><td class=empty>"+_("No samples in this period yet.")+"</td></tr>";
 const inc=D.incidents.filter(i=>i.ts>=lo),ev=D.events.filter(e=>e.ts>=lo);
 $("#inc").innerHTML=inc.length?"<tr><th>"+_("Start")+"</th><th>"+_("End")+"</th><th class=num>"+_("About (min)")+"</th><th>"+_("What happened")+"</th></tr>"+inc.map(i=>"<tr><td>"+i.start+"</td><td>"+i.end+"</td><td class=num>"+(i.mins||"\u2013")+"</td><td>"+esc(i.why)+"</td></tr>").join(""):"<tr><td class=empty>"+(lo?_("No incidents recorded since the selected entry."):_("No incidents recorded."))+"</td></tr>";
 $("#ev").innerHTML=ev.length?"<tr><th>"+_("Time")+"</th><th>"+_("Type")+"</th><th>"+_("Message")+"</th></tr>"+ev.map(e=>"<tr><td>"+e.time+"</td><td"+((e.type==="T3"||e.type==="T4"||e.type==="PROVISION")?" class=flag":"")+">"+esc(e.type)+"</td><td>"+esc(e.msg)+"</td></tr>").join(""):"<tr><td class=empty>"+(lo?_("No event log entries since the selected entry."):_("No event log entries collected yet."))+"</td></tr>";
 const OM=(D.outage_map||[]).filter(c=>c.ts>=lo).reverse();$("#omCard").style.display=OM.length?"":"none";
 $("#omTitle").textContent=D.outage_map_name?F_(_("%s outage map during packet loss"),D.outage_map_name):_("ISP outage map during packet loss");
 $("#om").innerHTML="<tr><th>"+_("Checked")+"</th><th>"+_("Area")+"</th><th>"+_("Result")+"</th></tr>"+OM.map(c=>"<tr><td>"+esc(fmtFull(c.ts))+"</td><td>"+esc(c.zips.join(", "))+"</td><td>"+(c.error?"<span class=sub>"+esc(F_(_("Lookup failed: %s"),c.error))+"</span>":c.listed.length?c.listed.map(o=>"<span class=flag>\u25B2 "+esc(F_(_("Outage listed for %s %s"),o.zip,o.city))+"</span>: "+esc(o.reason)+" <span class=sub>("+esc(F_(_("declared %s, estimated restoration %s"),o.declared?fmtFull(o.declared):"?",o.etr?fmtFull(o.etr):"?"))+")</span>").join("<br>"):esc(_("No outage listed")))+"</td></tr>").join("");
 const TR=(D.traces||[]).filter(t=>t.ts>=lo).reverse();$("#traceCard").style.display=TR.length?"":"none";
 $("#traces").innerHTML=TR.map(t=>{const S=t.start,sum=esc(t.time)+" \u00b7 "+esc(t.why)+(S?" \u00b7 <b>"+F_(_("loss starts at hop %d (%s)"),S.hop,esc(S.host))+"</b>":t.hops?" \u00b7 "+_("no loss reached the destination"):"");
  const body=t.hops?"<div class=scroll><table><tr><th class=num>"+_("Hop")+"</th><th>"+_("Host")+"</th><th class=num>"+_("Loss")+"</th><th class=num>"+_("Sent")+"</th><th class=num>"+_("Avg ms")+"</th><th class=num>"+_("Best")+"</th><th class=num>"+_("Worst")+"</th></tr>"+t.hops.map(h=>"<tr"+(S&&h.hop>=S.hop?" style='color:var(--critical)'":"")+"><td class=num>"+h.hop+"</td><td>"+esc(h.host)+"</td><td class=num>"+h.loss+"%</td><td class=num>"+h.sent+"</td><td class=num>"+(h.avg??"\u2013")+"</td><td class=num>"+(h.best??"\u2013")+"</td><td class=num>"+(h.worst??"\u2013")+"</td></tr>").join("")+"</table></div>":"<pre style='font-size:12px;overflow:auto'>"+esc(t.out)+"</pre>";
  return "<details><summary>"+sum+"</summary>"+body+"</details>"}).join("");
 $("#maint").querySelectorAll("tr[data-s]").forEach(r=>r.classList.toggle("sel",r.dataset.s===SID))}
const ba=w=>{if(!w)return"<span class=ba>\u2013</span>";const r=a=>a&&a[0]!=null?a[0]+".."+a[1]:"?";return"<span class=ba>DS "+r(w.ds)+" \u00b7 US "+r(w.us)+" dBmV<br>"+(w.uncorr_day==null?"\u2013":w.uncorr_day.toLocaleString())+" "+_("uncorr/day")+" \u00b7 "+w.t3t4+" T3/T4 \u00b7 "+w.drw+" DRW"+(w.hours<23?" ("+F_(_("%s h"),w.hours)+")":"")+"</span>"};
$("#maint").innerHTML=(D.maint||[]).length?"<tr><th>#</th><th>"+_("When")+"</th><th>"+_("Type")+"</th><th>"+_("What happened")+"</th><th>"+_("24 h before")+"</th><th>"+_("24 h after")+"</th></tr>"+D.maint.slice().reverse().map(m=>"<tr data-s='"+esc(m.id)+"'><td class=num>"+m.n+"</td><td>"+m.time+(m.end_time?" "+F_(_("to %s"),m.end_time.slice(0,10)===m.time.slice(0,10)?m.end_time.slice(11):m.end_time):"")+"</td><td>"+esc(m.type)+(m.status==="suggested"?" <span class=badge>"+_("suggested")+"</span>":"")+"</td><td>"+esc(m.note)+" <a class=sl data-s='"+esc(m.id)+"'>"+_("show data after this")+"</a></td><td>"+ba(m.before)+"</td><td>"+ba(m.after)+"</td></tr>").join(""):"<tr><td class=empty>"+_("No maintenance entries yet.")+"</td></tr>";
$("#maint").addEventListener("click",e=>{const a=e.target.closest("a.sl");if(a){setSince(a.dataset.s);window.scrollTo({top:0,behavior:"smooth"})}});
tables();
$("#files").innerHTML=D.files.length?"<ul>"+D.files.map(f=>"<li><a href='data/"+encodeURIComponent(f.name)+"' download>"+esc(f.name)+"</a> <span class=sub>("+f.kb+" KB)</span></li>").join("")+"</ul>":"<div class=empty>"+_("No data files yet.")+"</div>";
</script></body></html>
"""


# --------------------------------------------------------------------------
# Per-channel downstream errors: heatmap and ingress detection
# --------------------------------------------------------------------------

INGRESS_MIN = 1000     # uncorrectables in a day before its pattern is judged
INGRESS_SHARE = 0.6    # share on 3 adjacent channels that counts as "concentrated"


def _is_ofdm(mod):
    m = (mod or "").lower()
    return "ofdm" in m or m == "other"  # SB8200 labels its OFDM channel "Other"


def _bstart(t, size, _c={}):
    """Start of the local-time bucket (size seconds; >= 1 day means local midnight)."""
    k = (t, size)
    if k in _c:
        return _c[k]
    lt = time.localtime(t)
    if size >= 86400:
        b = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)))
    else:
        secs = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
        b = t - secs % size
    if len(_c) > 20000:
        _c.clear()
    _c[k] = b
    return b


def channel_uncorr(cfg, specs, hi=None, skip=None):
    """Uncorrectable codewords per downstream channel, summed into time buckets.
    specs: {name: (lo, bucket_s)}. Returns ({name: {ch: {bucket_ts: n}}}, info)
    where info = {ch: {"freq": MHz, "ofdm": bool}} (latest values seen)."""
    lo_all = min(s[0] for s in specs.values())
    out = {n: {} for n in specs}
    info, prev = {}, {}

    def add(t, ch, d):
        if (hi is not None and t >= hi) or (skip and skip(t)):
            return
        for n, (lo, size) in specs.items():
            if t >= lo:
                b = _bstart(t, size)
                m = out[n].setdefault(ch, {})
                m[b] = m.get(b, 0) + d

    for p in files_since(cfg, "channels", lo_all - 86400):
        e = _file_rows(p)
        if e is None:
            continue
        # a channel's first row in this file continues from its last row in the previous one
        for ch, (t, u) in e.firsts.items():
            pu = prev.get(ch)
            if pu is not None:
                d = u - pu if u >= pu else u
                if d > 0:
                    add(t, ch, d)
        for t, ch, d in e.stream:
            add(t, ch, d)
        prev.update(e.lasts)
        info.update(e.info)
    return out, info


def concentration(vals, info):
    """vals: {ch: uncorrectables}. Finds the 3 frequency-adjacent SC-QAM channels
    with the most errors. Returns None, or {share, chs, fmin, fmax, total, ofdm}."""
    sc = sorted((c for c in info if not info[c]["ofdm"]), key=lambda c: info[c]["freq"])
    tot = sum(vals.get(c, 0) for c in sc)
    if len(sc) < 6 or tot <= 0:
        return None
    best, bi = -1, 0
    for i in range(len(sc) - 2):
        s = sum(vals.get(c, 0) for c in sc[i:i + 3])
        if s > best:
            best, bi = s, i
    chs = sc[bi:bi + 3]
    return {"share": best / float(tot), "chs": chs, "fmin": info[chs[0]]["freq"], "fmax": info[chs[-1]]["freq"],
            "total": tot, "ofdm": sum(vals.get(c, 0) for c in info if info[c]["ofdm"]), "n_sc": len(sc)}


def ingress_findings(daily, info, min_total=INGRESS_MIN):
    """daily: {ch: {day_ts: n}}. One finding per day with enough errors:
    'narrow' = concentrated on a few adjacent channels (typical of RF ingress),
    'wide' = spread across the band (wideband noise, low signal, or a CMTS/node issue)."""
    days = sorted({d for m in daily.values() for d in m})
    res = []
    for d in days:
        c = concentration({ch: m.get(d, 0) for ch, m in daily.items()}, info)
        if not c or c["total"] < min_total:
            continue
        res.append({"day": time.strftime("%Y-%m-%d", time.localtime(d)), "ts": d,
                    "kind": "narrow" if c["share"] >= INGRESS_SHARE else "wide",
                    "share": round(c["share"] * 100), "chs": c["chs"], "fmin": c["fmin"], "fmax": c["fmax"],
                    "total": c["total"], "ofdm": c["ofdm"]})
    return res


def heat_matrix(m, info, lo, size, now):
    """{ch: {bucket: n}} -> compact matrix for the page, rows sorted by frequency."""
    cols = []
    b = _bstart(lo, size)
    while b <= now:
        if b + size > lo:
            cols.append(b)
        nb = _bstart(b + size + 3600, size) if size >= 86400 else b + size
        b = nb if nb > b else b + size
    idx = {c: i for i, c in enumerate(cols)}
    rows = sorted(info, key=lambda c: (info[c]["ofdm"], info[c]["freq"]))
    v = []
    for ch in rows:
        line = [0] * len(cols)
        for bt, n in m.get(ch, {}).items():
            i = idx.get(bt)
            if i is not None:
                line[i] += n
        v.append(line)
    return {"cols": cols, "size": size,
            "rows": [{"ch": c, "freq": info[c]["freq"], "ofdm": info[c]["ofdm"]} for c in rows], "v": v}


# --------------------------------------------------------------------------
# Alerts (ntfy, Pushover, Telegram, webhook, email)
# --------------------------------------------------------------------------

ALERT_KINDS = ["outage", "reboot", "relock", "t3t4", "uncorr", "us_power", "loss", "channels", "dropouts"]


def _http_post(url, body, headers=None, timeout=15):
    """POST with certificate verification; falls back to curl if Python's SSL
    can't be used. Returns the HTTP status (raises on failure)."""
    cafile = next((c for c in CA_FILES if os.path.exists(c)), None)
    h = {"User-Agent": "luci-app-modem-monitor/" + VERSION}
    h.update(headers or {})
    data = body if isinstance(body, bytes) else body.encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        ctx = ssl.create_default_context(cafile=cafile) if url.startswith("https:") else None
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status
    except urllib.error.HTTPError as e:
        raise ModemError("HTTP %d from %s" % (e.code, url.split("?")[0]))
    except (ssl.SSLError, urllib.error.URLError, OSError) as e:
        if not shutil.which("curl"):
            raise ModemError(str(getattr(e, "reason", e)))
        cmd = ["curl", "-sS", "-f", "-m", str(timeout), "-o", "/dev/null", "-w", "%{http_code}", "--data-binary", "@-"]
        for k, v in h.items():
            cmd += ["-H", "%s: %s" % (k, v)]
        out = subprocess.run(cmd + [url], input=data, capture_output=True, timeout=timeout + 5)
        if out.returncode != 0:
            raise ModemError((out.stderr or b"curl failed").decode("utf-8", "replace").strip()[:200])
        return int(out.stdout or 0)


def _hdr(s):
    """HTTP header values must be latin-1; ntfy accepts RFC 2047 for the rest."""
    try:
        s.encode("latin-1")
        return s
    except UnicodeEncodeError:
        import base64
        return "=?UTF-8?B?%s?=" % base64.b64encode(s.encode("utf-8")).decode()


def ntfy_url(v):
    v = (v or "").strip()
    if v and "://" not in v:
        v = "https://ntfy.sh/" + v.lstrip("/")  # just a topic name
    return v


def alert_targets(cfg):
    g = lambda k: (cfg.get(k) or "").strip()
    t = []
    if g("alert_ntfy_url"):
        t.append("ntfy")
    if g("alert_pushover_user") and g("alert_pushover_token"):
        t.append("pushover")
    if g("alert_telegram_token") and g("alert_telegram_chat"):
        t.append("telegram")
    if g("alert_webhook_url"):
        t.append("webhook")
    if g("alert_email_to"):
        t.append("email")
    return t


def send_alert(cfg, title, msg, prio=3, kind="info"):
    """Send to every configured channel. Returns [(channel, ok, detail)]."""
    g = lambda k: (cfg.get(k) or "").strip()
    host = _read("/proc/sys/kernel/hostname") or "router"
    res = []
    for ch in alert_targets(cfg):
        try:
            if ch == "ntfy":
                # tags that match ntfy emoji short names show as icons
                tag = "white_check_mark" if "back online" in title.lower() else "warning" if prio >= 4 else "satellite"
                h = {"Title": _hdr(title), "Priority": str(prio), "Tags": tag}
                if g("alert_ntfy_token"):
                    h["Authorization"] = "Bearer " + g("alert_ntfy_token")
                _http_post(ntfy_url(g("alert_ntfy_url")), msg, h)
            elif ch == "pushover":
                import urllib.parse
                body = urllib.parse.urlencode({"token": g("alert_pushover_token"), "user": g("alert_pushover_user"),
                                               "title": title, "message": msg,
                                               "priority": 1 if prio >= 5 else 0})
                _http_post("https://api.pushover.net/1/messages.json", body,
                           {"Content-Type": "application/x-www-form-urlencoded"})
            elif ch == "telegram":
                body = json.dumps({"chat_id": g("alert_telegram_chat"), "text": "%s\n%s" % (title, msg),
                                   "disable_web_page_preview": True})
                _http_post("https://api.telegram.org/bot%s/sendMessage" % g("alert_telegram_token"), body,
                           {"Content-Type": "application/json"})
            elif ch == "webhook":
                body = json.dumps({"title": title, "message": msg, "kind": kind, "priority": prio,
                                   "ts": int(time.time()), "host": host, "source": "modem-monitor"})
                _http_post(g("alert_webhook_url"), body, {"Content-Type": "application/json"})
            elif ch == "email":
                sm = shutil.which("sendmail") or ("/usr/sbin/sendmail" if os.path.exists("/usr/sbin/sendmail") else None)
                if not sm:
                    raise ModemError("no sendmail found (install msmtp and set it up)")
                frm = g("alert_email_from") or "modem-monitor@%s" % host
                m = "From: %s\nTo: %s\nSubject: %s\nContent-Type: text/plain; charset=utf-8\n\n%s\n" % (
                    frm, g("alert_email_to"), title, msg)
                out = subprocess.run([sm, "-t"], input=m.encode("utf-8"), capture_output=True, timeout=30)
                if out.returncode != 0:
                    raise ModemError((out.stderr or b"sendmail failed").decode("utf-8", "replace").strip()[:200])
            res.append((ch, True, "sent"))
        except Exception as e:  # one bad channel must not stop the others
            res.append((ch, False, str(e)[:200]))
    return res


def alert_check(cfg, st, row, events_new, chd, info, now):
    """Decide what to alert on after a poll; queue, then try to send the queue.
    Alerts raised while the line is down are delivered once it is back."""
    if cfg.get("alert_enabled", "0") != "1" or not alert_targets(cfg):
        return
    on = set((cfg.get("alert_on") or " ".join(ALERT_KINDS)).split())
    A = st.setdefault("alerts", {})
    last = A.setdefault("last", {})
    queue = A.setdefault("queue", [])
    cool = max(0, int(fnum(cfg, "alert_cooldown_min"))) * 60
    hm = lambda t: time.strftime("%H:%M", time.localtime(t))
    isp = (cfg.get("isp_name") or "").strip()
    found = []  # (kind, title, message, priority, bypass_cooldown)

    if row.get("ok") != 1:
        A["down_since"] = A.get("down_since") or int(now)
        A["down_polls"] = A.get("down_polls", 0) + 1
        if A["down_polls"] == max(1, int(fnum(cfg, "alert_outage_polls"))) and "outage" in on:
            found.append(("outage", "Cable modem unreachable",
                          "No answer from the modem since %s (%s). Internet is probably down%s." %
                          (hm(A["down_since"]), row.get("error") or "?", " (%s)" % isp if isp else ""), 5, False))
            A["down_alerted"] = True
    else:
        if A.get("down_alerted"):
            mins = round((now - A.get("down_since", now)) / 60)
            found.append(("outage", "Cable modem back online",
                          "The modem is answering again after about %d minutes (unreachable from %s)." %
                          (mins, hm(A.get("down_since", now))), 3, True))
        A["down_since"], A["down_polls"], A["down_alerted"] = None, 0, False

        if row.get("rebooted") == 1 and "reboot" in on:
            mine = [r for r in load_maint(cfg) if r["type"] == "modem-reboot" and r["source"] == "router"
                    and now - int(r["ts"]) < 1800]
            if not mine:
                found.append(("reboot", "Cable modem rebooted",
                              "The modem's uptime reset (it rebooted on its own or was rebooted remotely). "
                              "Downstream %s..%s dBmV, upstream %s..%s dBmV." %
                              (row.get("ds_power_min"), row.get("ds_power_max"),
                               row.get("us_power_min"), row.get("us_power_max")), 4, False))
        if row.get("relock") == 1 and row.get("rebooted") != 1 and "relock" in on:
            found.append(("relock", "Cable modem re-registered",
                          "The modem lost signal and re-registered without rebooting.", 4, False))

        hits = A.setdefault("t34", [])
        hits += [int(e["ts"]) for e in events_new if e["type"] in ("T3", "T4")]
        hits[:] = [t for t in hits if t > now - 3600][-200:]
        new34 = [e for e in events_new if e["type"] in ("T3", "T4")]
        if new34 and len(hits) >= max(1, int(fnum(cfg, "alert_t3t4_count"))) and "t3t4" in on:
            n3 = sum(1 for e in new34 if e["type"] == "T3")
            found.append(("t3t4", "Upstream timeouts (T3/T4)",
                          "%d T3/T4 timeouts in the last hour (%d T3, %d T4 just now). Latest: %s" %
                          (len(hits), n3, len(new34) - n3, new34[-1]["message"][:160]),
                          5 if len(new34) > n3 else 4, False))

        unc = row.get("uncorr_delta") or 0
        if row.get("rebooted") != 1 and unc >= fnum(cfg, "alert_uncorr") and "uncorr" in on:
            c = concentration(chd, info) if chd else None
            where = ""
            if c and c["share"] >= INGRESS_SHARE:
                where = (" %d%% of them on channels %s (%g-%g MHz): a pattern typical of RF ingress (outside "
                         "interference leaking into the cable)." % (round(c["share"] * 100), ", ".join(c["chs"]),
                                                                     c["fmin"], c["fmax"]))
            elif c:
                where = " Spread across the band (wideband noise or weak signal)."
            found.append(("uncorr", "Downstream errors spiking",
                          "%s uncorrectable codewords in the last sample.%s" % ("{:,}".format(int(unc)), where), 4, False))

        lost = row.get("_lost_ch")
        if lost and "channels" in on:
            found.append(("channels", "Modem lost channels",
                          "Only part of the bonded channels are locked: %s missing (compared with the last 24 h). "
                          "Speeds drop and the connection is less stable until they come back." % " and ".join(lost), 4, False))
        elif A.get("ch_alerted") and not lost and "channels" in on:
            found.append(("channels", "Modem channels back", "All bonded channels are locked again.", 2, True))
        A["ch_alerted"] = bool(lost) and "channels" in on

        usm = row.get("us_power_max")
        if usm not in ("", None) and usm > fnum(cfg, "us_power_max") and "us_power" in on:
            found.append(("us_power", "Upstream power too high",
                          "Upstream transmit power is %s dBmV (limit %g). The modem is straining to reach the "
                          "node; T3 timeouts usually follow." % (usm, fnum(cfg, "us_power_max")), 4, False))

    drops = row.get("hr_drops") or 0
    if drops >= max(1, fnum(cfg, "alert_dropouts")) and "dropouts" in on:
        found.append(("dropouts", "Short connection dropouts",
                      "%d short dropouts in the last %d minutes (longest %d s, %s%% of 1-second pings lost)." %
                      (drops, round(int(fnum(cfg, "interval")) / 60), row.get("hr_longest") or 0, row.get("hr_loss")), 4, False))

    loss = row.get("ping_loss")
    if loss not in ("", None) and loss >= fnum(cfg, "alert_loss") and row.get("ok") == 1 and "loss" in on:
        found.append(("loss", "Packet loss", "%g%% packet loss to %s." % (loss, cfg.get("ping_targets", "")), 3, False))

    for kind, title, msg, prio, bypass in found:
        if not bypass and now - last.get(kind, 0) < cool:
            continue
        last[kind] = int(now)
        queue.append({"ts": int(now), "kind": kind, "title": title, "prio": prio,
                      "msg": "%s %s" % (time.strftime("%b %d %H:%M", time.localtime(now)), msg)})
        log("alert: %s: %s" % (title, msg))
        if (cfg.get("mqtt_host") or "").strip():
            mqtt_publish(cfg, (cfg.get("mqtt_topic") or "modem_monitor").strip("/") + "/alert",
                         json.dumps({"kind": kind, "title": title, "message": msg, "priority": prio, "ts": int(now)}))

    queue[:] = [q for q in queue if now - q["ts"] < 86400][-30:]
    if not queue or row.get("ok") != 1 or (loss not in ("", None) and loss >= 100):
        return  # no way out right now; keep them for later
    keep = []
    for q in queue:
        res = send_alert(cfg, q["title"], q["msg"] if now - q["ts"] < 600 else q["msg"] + " (delayed: sent once the line was back)",
                         q["prio"], q["kind"])
        if not any(ok for _, ok, _ in res):
            keep.append(q)
            log("alert not sent yet: %s" % "; ".join("%s: %s" % (c, d) for c, ok, d in res if not ok))
    queue[:] = keep


def alert_test(cfg):
    if not alert_targets(cfg):
        return [("none", False, "no alert channel configured (set an ntfy topic, Pushover, Telegram, webhook or email)")]
    return send_alert(cfg, "Test alert from the cable modem monitor",
                      "If you can read this, alerts work. Sent %s from %s." %
                      (time.strftime("%Y-%m-%d %H:%M"), _read("/proc/sys/kernel/hostname") or "the router"), 3, "test")


# --------------------------------------------------------------------------
# Network path: ISP gateway (first hop) ping and traceroute during loss
# --------------------------------------------------------------------------

TRACE_EVERY_S = 900  # at most one traceroute per 15 minutes

# ---- ISP outage map ---------------------------------------------------------
# During packet loss, look up the ISP's public outage map for the configured ZIP
# code(s) and record whether an outage was listed, so the report can show
# whether the ISP acknowledged a problem in the area at the time. At most one
# lookup per 15 minutes while the loss lasts. If the internet is down when the
# loss starts, the lookup is retried every 5 minutes for up to 3 hours: outages
# stay listed with the time they were declared, so a late lookup still counts.

OUTAGE_EVERY_S = 900
OUTAGE_RETRY_S = 300
OUTAGE_PENDING_MAX_S = 3 * 3600
OUTAGE_HDR = ["ts", "time", "provider", "zip", "city", "listed", "reason", "declared", "etr", "error", "loss_ts"]
_OUTAGE_LOCK = threading.Lock()


def _iso_ts(s):
    """ISO time from the outage map (UTC; 'Z' optional) -> epoch seconds, or None."""
    if not s:
        return None
    try:
        s = s.strip().replace("Z", "")
        return int(calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, TypeError):
        return None


def outage_http(url, body=None, headers=None, jar=None, method=None, timeout=20):
    """HTTP(S) request for outage-map modules: JSON body in/out, cookies kept in jar.
    Returns (parsed JSON or text, response headers)."""
    h = {"Accept": "application/json, text/plain, */*", "User-Agent": "luci-app-modem-monitor/" + VERSION}
    h.update(headers or {})
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    if jar:
        h["Cookie"] = "; ".join("%s=%s" % kv for kv in jar.items())
    cafile = next((c for c in CA_FILES if os.path.exists(c)), None)
    req = urllib.request.Request(url, data=data, headers=h, method=method or ("POST" if data is not None else "GET"))
    with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context(cafile=cafile)) as r:
        if jar is not None:
            for sc in r.headers.get_all("Set-Cookie") or []:
                k, _s, v = sc.split(";", 1)[0].partition("=")
                if k.strip():
                    jar[k.strip()] = v.strip()
        raw = r.read().decode("utf-8", "replace")
        try:
            return json.loads(raw), r.headers
        except ValueError:
            return raw, r.headers


def parse_address(s):
    """'123 Main St Apt 4, Springfield, VA 12345' -> {street, apt, city, state, zip} (best effort)."""
    s = re.sub(r"\s+", " ", (s or "").strip())
    out = {"street": s, "apt": "", "city": "", "state": "", "zip": ""}
    m = re.search(r"^(.*?)[,\s]+([A-Za-z][A-Za-z .'-]*?)[,\s]+([A-Za-z]{2})[,\s]+(\d{5})(?:-\d{4})?$", s)
    if m:
        street, city = m.group(1).strip(" ,"), m.group(2).strip(" ,")
        if "," in street:  # "123 Main St, Apt 4" or "123 Main St, Springfield"
            parts = [p.strip() for p in street.split(",") if p.strip()]
            street = parts[0]
            rest = parts[1:]
            if rest and not re.match(r"(?i)^(apt|apartment|unit|ste|suite|#)", rest[-1]):
                city = rest.pop() if not city else city
            if rest:
                street += " " + " ".join(rest)
        out.update(street=street, city=city, state=m.group(3).upper(), zip=m.group(4))
    a = re.search(r"(?i)[ ,]+(?:apt|apartment|unit|ste|suite|#)\.?\s*#?\s*([A-Za-z0-9-]+)$", out["street"])
    if a:
        out["apt"] = a.group(1)
        out["street"] = out["street"][:a.start()].strip(" ,")
    return out


OUTAGE_DIR = os.environ.get("MODEM_MONITOR_OUTAGE_DIR", "/usr/share/modem-monitor/outage")


def outage_providers():
    """Installed outage-map modules: {id: {"name", "needs", "experimental"}}, read from
    each module's header lines (NAME = ..., NEEDS = ..., EXPERIMENTAL = ...)."""
    out = {}
    try:
        files = sorted(os.listdir(OUTAGE_DIR))
    except OSError:
        files = []
    for f in files:
        if not f.endswith(".py") or f.startswith("_"):
            continue
        meta = {"name": f[:-3], "needs": "zip", "experimental": False}
        try:
            with open(os.path.join(OUTAGE_DIR, f), encoding="utf-8") as fh:
                for line in fh:
                    m = re.match(r'^(NAME|NEEDS|EXPERIMENTAL)\s*=\s*(.+?)\s*$', line)
                    if m:
                        v = m.group(2).strip("\"'")
                        meta[m.group(1).lower()] = (v == "True") if m.group(1) == "EXPERIMENTAL" else v
        except OSError:
            continue
        out[f[:-3]] = meta
    return out


def outage_module(pid):
    """Loads one outage-map module (only when that provider is used)."""
    if not re.match(r"^[a-z0-9_]+$", pid or ""):
        raise ModemError("bad outage map provider %r" % pid)
    p = os.path.join(OUTAGE_DIR, pid + ".py")
    try:
        src = open(p, encoding="utf-8").read()
    except OSError:
        raise ModemError("outage map %r is not installed" % pid)
    ns = {"__name__": "outage_" + pid, "http": outage_http, "iso_ts": _iso_ts, "ModemError": ModemError,
          "parse_address": parse_address,
          "VERSION": VERSION, "re": re, "json": json, "time": time}
    exec(compile(src, p, "exec"), ns)
    return ns


def outage_zips(cfg):
    return [z for z in re.split(r"[\s,;]+", cfg.get("outage_zip") or "") if re.match(r"^\d{5}$", z)][:5]


def outage_map_check(cfg, loss_ts=None, save=True):
    """Looks the configured ZIP codes up on the ISP's outage map; returns the rows saved."""
    prov = (cfg.get("outage_provider") or "breezeline").strip().lower()
    zips = outage_zips(cfg)
    meta = outage_providers().get(prov)
    if not meta:
        raise ModemError("outage map %r is not installed" % prov)
    addr = (cfg.get("outage_address") or "").strip()
    if meta["needs"] == "address" and not addr:
        raise ModemError("no service address set for the %s outage map" % meta["name"])
    if meta["needs"] == "zip" and not zips:
        raise ModemError("no ZIP code set for the outage map")
    now = int(time.time())
    base = {"ts": now, "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "provider": prov,
            "loss_ts": loss_ts or ""}
    rows = []
    try:
        for g in outage_module(prov)["lookup"]({"zips": zips, "address": addr, "url": cfg.get("outage_url") or "",
                                                 "phrase": cfg.get("outage_phrase") or ""}):
            if g["outages"]:
                for o in g["outages"]:
                    rows.append(dict(base, zip=g["zip"], city=g["city"], listed=1, reason=o["reason"],
                                     declared=o["declared"] or "", etr=o["etr"] or "", error=""))
            else:
                rows.append(dict(base, zip=g["zip"], city=g["city"], listed=0, reason="", declared="", etr="", error=""))
    except Exception as e:
        rows = [dict(base, zip=" ".join(zips) if meta["needs"] == "zip" else "", city="", listed="", reason="", declared="", etr="",
                     error=str(e)[:200] or e.__class__.__name__)]
    if save:
        append_csv(os.path.join(cfg["data_dir"], "outage_map.csv"), OUTAGE_HDR, rows)
    return rows


def outage_map_due(cfg, st, now, lossy):
    """Called each sample: starts a lookup in the background when packets are being lost."""
    if cfg.get("outage_check", "0") != "1" or not (outage_zips(cfg) or (cfg.get("outage_address") or "").strip()
                                                    or (cfg.get("outage_url") or "").strip()):
        st.pop("outage_pending", None)
        return
    if lossy and not st.get("outage_pending") and now - st.get("last_outage_check", 0) >= OUTAGE_EVERY_S:
        st["outage_pending"] = now
    pend = st.get("outage_pending")
    if not pend:
        return
    if now - pend > OUTAGE_PENDING_MAX_S:
        st.pop("outage_pending", None)
        return
    if now - st.get("last_outage_try", 0) < OUTAGE_RETRY_S or not _OUTAGE_LOCK.acquire(False):
        return
    st["last_outage_try"] = now

    def run():
        try:
            rows = outage_map_check(cfg, loss_ts=pend, save=False)
            ok = rows and not rows[0].get("error")
            if ok or now - pend + OUTAGE_RETRY_S > OUTAGE_PENDING_MAX_S:  # record failures only once retrying ends
                append_csv(os.path.join(cfg["data_dir"], "outage_map.csv"), OUTAGE_HDR, rows)
            if ok:
                st["last_outage_check"] = int(time.time())
                st.pop("outage_pending", None)
                listed = [r for r in rows if r["listed"] == 1]
                log("outage map: %s" % ("%d outage(s) listed for %s" % (len(listed), ", ".join(sorted({r["zip"] for r in listed})))
                                        if listed else "no outage listed"))
            else:
                log("outage map lookup failed (%s); will retry" % (rows[0].get("error") if rows else "?"))
        finally:
            _OUTAGE_LOCK.release()

    threading.Thread(target=run, daemon=True).start()


def fmt_ts(t):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(t)))
    except (TypeError, ValueError):
        return "?"


def outage_map_checks(cfg, lo=0, hi=None):
    """Lookups grouped per check: [{ts, provider, zips, listed: [{zip, city, reason, declared, etr}], error}]."""
    by = {}
    for r in read_outage_map(cfg, lo):
        t = int(r["ts"])
        if hi is not None and t >= hi:
            continue
        c = by.setdefault(t, {"ts": t, "provider": r.get("provider") or "", "zips": [], "listed": [], "error": ""})
        for z in (r.get("zip") or "").split():
            if z not in c["zips"]:
                c["zips"].append(z)
        if r.get("error"):
            c["error"] = r["error"]
            continue
        if r.get("listed") == "1":
            c["listed"].append({"zip": r["zip"], "city": r.get("city") or "", "reason": r.get("reason") or "",
                                "declared": int(r["declared"]) if (r.get("declared") or "").isdigit() else None,
                                "etr": int(r["etr"]) if (r.get("etr") or "").isdigit() else None})
    return [by[k] for k in sorted(by)]


def read_outage_map(cfg, since=0):
    p = os.path.join(cfg["data_dir"], "outage_map.csv")
    out = []
    try:
        with _topen(p) as f:
            for r in csv.DictReader(f):
                try:
                    if int(r["ts"]) >= since:
                        out.append(r)
                except (KeyError, ValueError, TypeError):
                    pass
    except OSError:
        pass
    return out


def isp_gateway(cfg):
    """The WAN default gateway: the ISP's router at the other end of the cable
    segment. Loss to it points at the local cable plant rather than the internet."""
    t = (cfg.get("gw_target") or "").strip()
    if t:
        return t
    try:
        j = json.loads(subprocess.run(["ifstatus", "wan"], capture_output=True, text=True, timeout=10).stdout)
        for r in j.get("route", []):
            if r.get("target") == "0.0.0.0" and r.get("nexthop") not in (None, "0.0.0.0"):
                return r["nexthop"]
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    try:
        out = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True, timeout=10).stdout
        m = re.search(r"via (\d+\.\d+\.\d+\.\d+)", out)
        return m.group(1) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


def trace_file(cfg, ts):
    return os.path.join(cfg["data_dir"], "traces-%s.log" % time.strftime("%Y-%m", time.localtime(ts)))


def trace_status():
    """Which tool path traces will use."""
    mtr, tr = shutil.which("mtr"), shutil.which("traceroute")
    pkg = ""
    if mtr:
        for name in ("mtr-json", "mtr-nojson", "mtr"):
            try:
                if subprocess.run(["apk", "info", "-e", name], capture_output=True, timeout=10).returncode == 0:
                    pkg = name
                    break
            except (OSError, subprocess.SubprocessError):
                break
    return {"mtr": mtr, "mtr_pkg": pkg, "traceroute": tr, "using": "mtr" if mtr else ("traceroute" if tr else None)}


def trace_cmd(cfg):
    """(command, label, target) for a path trace, or None if no tool is available."""
    target = (cfg.get("ping_targets") or "1.1.1.1").split()[0]
    if not re.match(r"^[\w.:-]+$", target):
        return None
    mtr, tr = shutil.which("mtr"), shutil.which("traceroute")
    rounds = max(3, min(60, int(fnum(cfg, "trace_rounds"))))
    if mtr:
        # JSON where the build supports it (mtr-json), else the text report (mtr-nojson)
        return (["/bin/sh", "-c", '"$0" -n -j -c "$1" "$2" 2>/dev/null || "$0" -n -r -w -c "$1" "$2"',
                 mtr, str(rounds), target], "mtr (%d rounds)" % rounds, target)
    if tr:
        return [tr, "-n", "-q", "2", "-w", "2", "-m", "20", target], "traceroute", target
    return None


def trace_fields(what):
    """Splits a trace title ("mtr (10 rounds) to X" / "traceroute to X") into
    {"tool", "rounds", "target"} so pages can word it in their own language."""
    m = re.match(r"^(mtr|traceroute)(?: \((\d+) rounds\))? to (.+)$", what or "")
    if not m:
        return {}
    return {"tool": m.group(1), "rounds": int(m.group(2)) if m.group(2) else None, "target": m.group(3)}


def _trace_head(now, why, label, target):
    return "### %d %s | %s | %s to %s" % (int(now), time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), why,
                                          label, target)


def start_trace(cfg, st, now, why):
    """Trace the path during packet loss, in the background so the sample
    isn't delayed, appending to the monthly traces log. Uses MTR (per-hop loss
    and latency over several rounds) when the mtr package is installed,
    otherwise traceroute."""
    if cfg.get("trace_on_loss", "1") != "1" or now - st.get("last_trace", 0) < TRACE_EVERY_S:
        return
    tc = trace_cmd(cfg)
    if not tc:
        return
    cmd, label, target = tc
    st["last_trace"] = int(now)
    path = trace_file(cfg, now)
    try:
        with open(path, "a") as f:
            f.write(_trace_head(now, why, label, target) + "\n")
        os.chmod(path, 0o644)
        out = open(path, "a")
        subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
        out.close()
    except OSError as e:
        log("path trace failed: %s" % e)


def trace_now(cfg):
    """Run a path trace now and wait for it (for the Settings button and CLI).
    It is saved with the others, marked as started by hand."""
    tc = trace_cmd(cfg)
    if not tc:
        raise ModemError("neither mtr nor traceroute is installed")
    cmd, label, target = tc
    now = time.time()
    rounds = max(3, min(60, int(fnum(cfg, "trace_rounds"))))
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=rounds * 2 + 40, stdin=subprocess.DEVNULL)
        body = (out.stdout or "") + (out.stderr or "")
    except subprocess.TimeoutExpired:
        raise ModemError("the trace took too long")
    os.makedirs(cfg["data_dir"], exist_ok=True)
    path = trace_file(cfg, now)
    with open(path, "a") as f:
        f.write(_trace_head(now, "started by hand", label, target) + "\n" + body.rstrip() + "\n")
    os.chmod(path, 0o644)
    hops = parse_hops(body)
    return {"ts": int(now), "what": "%s to %s" % (label, target), "hops": hops, "start": loss_start(hops),
            "fields": trace_fields("%s to %s" % (label, target)),
            "out": body.strip()[:4000]}


def parse_hops(body):
    """Per-hop results from MTR output (JSON or text report). Returns a list
    of {hop, host, loss, sent, avg, best, worst} or None for plain traceroute."""
    body = body.strip()
    hops = []
    if body.startswith("{"):
        try:
            for h in json.loads(body).get("report", {}).get("hubs", []):
                hops.append({"hop": int(h.get("count", 0)), "host": h.get("host", "???"), "loss": float(h.get("Loss%", 0)),
                             "sent": int(h.get("Snt", 0)), "avg": h.get("Avg"), "best": h.get("Best"), "worst": h.get("Wrst")})
        except (ValueError, AttributeError):
            return None
        return hops or None
    for line in body.splitlines():
        m = re.match(r"\s*(\d+)\.\|--\s+(\S+)\s+([\d.]+)%?\s+(\d+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)", line)
        if m:
            hops.append({"hop": int(m.group(1)), "host": m.group(2), "loss": float(m.group(3)), "sent": int(m.group(4)),
                         "avg": float(m.group(6)), "best": float(m.group(7)), "worst": float(m.group(8))})
    return hops or None


def loss_start(hops):
    """Where the loss really begins: the first hop whose loss carries through to
    the destination. Loss at a middle hop only (with clean hops after it) is
    usually a router deprioritizing pings to itself, not real loss."""
    if not hops or hops[-1]["loss"] <= 0:
        return None
    i = len(hops) - 1
    while i > 0 and hops[i - 1]["loss"] > 0:  # silent "???" hops count as passing it on
        i -= 1
    while i < len(hops) - 1 and hops[i]["host"] == "???":
        i += 1  # name the first hop that actually answered
    h = hops[i]
    return {"hop": h["hop"], "host": h["host"], "loss": h["loss"], "end_loss": hops[-1]["loss"]}


def trace_starts(cfg, lo, hi):
    """How often loss began at each hop, over MTR traces in a period."""
    c = {}
    for t in read_traces(cfg, lo, 1000):
        if t["ts"] < hi and t["start"]:
            k = "%d|%s" % (t["start"]["hop"], t["start"]["host"])
            c[k] = c.get(k, 0) + 1
    return [{"hop": int(k.split("|")[0]), "host": k.split("|", 1)[1], "n": n}
            for k, n in sorted(c.items(), key=lambda x: (-x[1], int(x[0].split("|")[0])))]


def read_traces(cfg, since, limit=30):
    res = []
    for p in sorted(glob.glob(os.path.join(cfg["data_dir"], "traces-*.log*"))):
        try:
            with _topen(p) as f:
                text = f.read()
        except OSError:
            continue
        for block in text.split("### ")[1:]:
            head, _, body = block.partition("\n")
            m = re.match(r"(\d+) (\S+ \S+) \| (.*?) \| (.*)$", head)
            if m and int(m.group(1)) >= since:
                hops = parse_hops(body)
                res.append({"ts": int(m.group(1)), "time": m.group(2), "why": m.group(3), "what": m.group(4),
                            "fields": trace_fields(m.group(4)),
                            "out": body.strip()[:3000], "hops": hops, "start": loss_start(hops)})
    return res[-limit:]


# --------------------------------------------------------------------------
# Weather (Open-Meteo, free, no key): outdoor temperature and precipitation
# --------------------------------------------------------------------------

def weather_now(cfg, st, now, force=False):
    """Current temperature/precipitation for the configured location, fetched at
    most every 30 minutes. Returns (temp, precip) or (None, None)."""
    lat, lon = (cfg.get("weather_lat") or "").strip(), (cfg.get("weather_lon") or "").strip()
    if not lat or not lon:
        return None, None
    unit = "fahrenheit" if (cfg.get("weather_unit") or "C").upper().startswith("F") else "celsius"
    w = st.get("weather") or {}
    key = "%s,%s,%s" % (lat, lon, unit)
    if not force and w.get("key") == key and now - w.get("ts", 0) < 1800:
        return w.get("temp"), w.get("precip")
    if not force and w.get("key") == key and now - w.get("fail", 0) < 600:
        return w.get("temp") if now - w.get("ts", 0) < 3 * 3600 else None, None
    try:
        url = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&current=temperature_2m,precipitation"
               "&temperature_unit=%s&precipitation_unit=%s&timezone=auto" %
               (float(lat), float(lon), unit, "inch" if unit == "fahrenheit" else "mm"))
        cur = json.loads(_https_get(url, timeout=10, accept="application/json")).get("current", {})
        if cur.get("temperature_2m") is None:
            raise ModemError("Open-Meteo returned no current temperature for %s, %s" % (lat, lon))
        w = {"key": key, "ts": int(now), "temp": cur.get("temperature_2m"), "precip": cur.get("precipitation"),
             "obs": cur.get("time", "")}
    except Exception as e:
        log("weather fetch failed: %s" % e)
        w["fail"], w["key"], w["error"] = int(now), key, str(getattr(e, "reason", e))[:200]
        st["weather"] = w
        return (w.get("temp") if now - w.get("ts", 0) < 3 * 3600 else None), None
    st["weather"] = w
    return w["temp"], w["precip"]


def pearson(pairs):
    pairs = [(a, b) for a, b in pairs if a is not None and b is not None]
    n = len(pairs)
    if n < 24:
        return None, n
    ma = sum(a for a, _ in pairs) / n
    mb = sum(b for _, b in pairs) / n
    sa = sum((a - ma) ** 2 for a, _ in pairs) ** 0.5
    sb = sum((b - mb) ** 2 for _, b in pairs) ** 0.5
    if sa == 0 or sb == 0:
        return None, n
    return round(sum((a - ma) * (b - mb) for a, b in pairs) / (sa * sb), 2), n


def weather_effects(summ):
    """Hourly correlation of outdoor temperature with upstream/downstream power and
    errors, and errors during rain vs. dry hours."""
    hrs = {}
    for r in summ:
        h = int(r["ts"]) // 3600
        x = hrs.setdefault(h, {"t": [], "us": [], "ds": [], "unc": 0, "p": 0.0, "ok": 0})
        t, us, ds, p = fv(r, "temp"), fv(r, "us_power_avg"), fv(r, "ds_power_avg"), fv(r, "precip")
        if t is not None:
            x["t"].append(t)
        if r.get("ok") == "1":
            x["ok"] += 1
            x["unc"] += int(fv(r, "uncorr_delta") or 0)
            if us is not None:
                x["us"].append(us)
            if ds is not None:
                x["ds"].append(ds)
        if p:
            x["p"] = max(x["p"], p)
    avg = lambda v: sum(v) / len(v) if v else None
    H = [x for x in hrs.values() if x["t"] and x["ok"]]
    if len(H) < 24:
        return None
    r_us, n = pearson([(avg(x["t"]), avg(x["us"])) for x in H])
    r_ds, _ = pearson([(avg(x["t"]), avg(x["ds"])) for x in H])
    r_unc, _ = pearson([(avg(x["t"]), x["unc"]) for x in H])
    wet = [x for x in H if x["p"] > 0]
    dry = [x for x in H if x["p"] == 0]
    rate = lambda xs: round(sum(x["unc"] for x in xs) / float(len(xs))) if xs else None
    ts = [v for x in H for v in x["t"]]
    return {"hours": len(H), "r_us": r_us, "r_ds": r_ds, "r_unc": r_unc, "t_min": min(ts), "t_max": max(ts),
            "wet_hours": len(wet), "unc_wet": rate(wet), "unc_dry": rate(dry)}


def weather_text(w, unit):
    """Plain-language notes; only claims a link when it is reasonably strong."""
    if not w:
        return []
    out = []
    if w["r_us"] is not None and abs(w["r_us"]) >= 0.5:
        out.append(fmt(_t("Upstream power rose as the outdoor temperature rose (correlation %s over %d hours, %s to %s %s). Levels that track temperature point to a temperature-sensitive fault outdoors, such as a corroded or loose connector or damaged cable.")
                       if w["r_us"] > 0 else
                       _t("Upstream power fell as the outdoor temperature rose (correlation %s over %d hours, %s to %s %s). Levels that track temperature point to a temperature-sensitive fault outdoors, such as a corroded or loose connector or damaged cable."),
                       "%+.2f" % w["r_us"], w["hours"], "%g" % w["t_min"], "%g" % w["t_max"], unit))
    if w["r_ds"] is not None and abs(w["r_ds"]) >= 0.5:
        out.append(fmt(_t("Downstream power rose with temperature (correlation %s).") if w["r_ds"] > 0 else
                       _t("Downstream power fell with temperature (correlation %s)."), "%+.2f" % w["r_ds"]))
    if w["wet_hours"] >= 3 and w["unc_wet"] is not None and w["unc_dry"] is not None and \
            w["unc_wet"] >= max(100, 3 * (w["unc_dry"] or 0)):
        out.append(_f("During %d hours with precipitation the modem saw %s uncorrectables per hour, against %s in dry hours, which suggests water getting into the outdoor cabling or tap.",
                      w["wet_hours"], "{:,}".format(w["unc_wet"]), "{:,}".format(w["unc_dry"])))
    return out


# --------------------------------------------------------------------------
# Integrations: Prometheus text file, MQTT / Home Assistant
# --------------------------------------------------------------------------

def _pl(v):
    return "%s" % v if v not in ("", None) else "NaN"


def write_metrics(cfg, st, row, ds, us):
    """Prometheus text format at <web_dir>/metrics.txt (http://router/modem-monitor/metrics.txt),
    plus an optional copy for a node-exporter textfile collector."""
    L = []
    def m(name, help_, typ, samples):
        L.append("# HELP modem_%s %s" % (name, help_))
        L.append("# TYPE modem_%s %s" % (name, typ))
        for labels, v in samples:
            lab = ",".join('%s="%s"' % (k, str(x).replace('"', "")) for k, x in labels.items())
            L.append("modem_%s%s %s" % (name, "{%s}" % lab if lab else "", _pl(v)))
    m("up", "1 if the modem answered the last sample", "gauge", [({}, row.get("ok", 0))])
    m("sample_timestamp_seconds", "Time of the last sample", "gauge", [({}, row.get("ts"))])
    if row.get("ok") == 1:
        m("uptime_seconds", "Modem uptime", "gauge", [({}, row.get("uptime_s"))])
        dl = lambda c: {"channel": c["ch"], "freq_mhz": c["freq"], "modulation": c["mod"]}
        m("downstream_power_dbmv", "Downstream receive power", "gauge", [(dl(c), c["power"]) for c in ds])
        m("downstream_snr_db", "Downstream SNR/MER", "gauge", [(dl(c), c["snr"]) for c in ds])
        m("downstream_corrected_total", "Corrected codewords (resets on reboot)", "counter", [(dl(c), c["corr"]) for c in ds])
        m("downstream_uncorrectable_total", "Uncorrectable codewords (resets on reboot)", "counter",
          [(dl(c), c["uncorr"]) for c in ds])
        m("upstream_power_dbmv", "Upstream transmit power", "gauge",
          [({"channel": c["ch"], "freq_mhz": c["freq"]}, c["power"]) for c in us])
        m("downstream_locked_channels", "Locked downstream channels", "gauge", [({}, row.get("ds_locked"))])
        m("upstream_locked_channels", "Locked upstream channels", "gauge", [({}, row.get("us_locked"))])
    m("events_total", "Modem event log entries by type since monitoring began", "counter",
      [({"type": k}, v) for k, v in sorted((st.get("event_counts") or {}).items())])
    m("ping_loss_percent", "Packet loss to the internet targets", "gauge", [({}, row.get("ping_loss"))])
    m("ping_rtt_ms", "Average ping to the internet targets", "gauge", [({}, row.get("ping_avg_ms"))])
    if row.get("gw_loss") not in ("", None):
        m("gateway_loss_percent", "Packet loss to the ISP gateway (first hop)", "gauge", [({}, row.get("gw_loss"))])
        m("gateway_rtt_ms", "Average ping to the ISP gateway", "gauge", [({}, row.get("gw_avg_ms"))])
    if row.get("hr_sent"):
        m("probe_loss_percent", "Loss of 1-second pings in the last sample interval", "gauge", [({}, row.get("hr_loss"))])
        m("probe_jitter_ms", "Jitter of 1-second pings", "gauge", [({}, row.get("hr_jitter"))])
        m("probe_p95_ms", "95th percentile latency of 1-second pings", "gauge", [({}, row.get("hr_p95"))])
        m("probe_dropouts", "Short dropouts in the last sample interval", "gauge", [({}, row.get("hr_drops"))])
        tot = st.setdefault("drops_total", 0) + int(row.get("hr_drops") or 0)
        st["drops_total"] = tot
        m("probe_dropouts_total", "Short dropouts since monitoring began", "counter", [({}, tot)])
    if row.get("temp") not in ("", None):
        m("outdoor_temperature", "Outdoor temperature (Open-Meteo)", "gauge", [({}, row.get("temp"))])
    text = "\n".join(L) + "\n"
    for path in [os.path.join(cfg["web_dir"], "metrics.txt"), (cfg.get("prom_textfile") or "").strip()]:
        if not path:
            continue
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + ".tmp", "w") as f:
                f.write(text)
            os.chmod(path + ".tmp", 0o644)
            os.replace(path + ".tmp", path)
        except OSError as e:
            log("metrics write failed (%s): %s" % (path, e))


HA_SENSORS = [
    # key, name, unit, device_class, icon
    ("ds_power_min", "Downstream power (lowest)", "dBmV", None, "mdi:arrow-down-bold"),
    ("ds_power_max", "Downstream power (highest)", "dBmV", None, "mdi:arrow-down-bold"),
    ("ds_snr_min", "Downstream SNR (lowest)", "dB", None, "mdi:signal"),
    ("us_power_max", "Upstream power (highest)", "dBmV", None, "mdi:arrow-up-bold"),
    ("uncorr_delta", "Uncorrectables (last sample)", None, None, "mdi:alert-circle"),
    ("uptime_s", "Modem uptime", "s", "duration", None),
    ("ping_loss", "Internet packet loss", "%", None, "mdi:lan-disconnect"),
    ("ping_avg_ms", "Internet ping", "ms", "duration", None),
    ("gw_loss", "ISP gateway packet loss", "%", None, "mdi:lan-disconnect"),
    ("gw_avg_ms", "ISP gateway ping", "ms", "duration", None),
    ("t3_today", "T3 timeouts today", None, None, "mdi:timer-alert"),
    ("hr_jitter", "Jitter", "ms", "duration", None),
    ("hr_drops", "Short dropouts (last sample)", None, None, "mdi:connection"),
    ("ds_locked", "Downstream channels locked", None, None, "mdi:numeric"),
    ("t4_today", "T4 timeouts today", None, None, "mdi:timer-alert"),
]


def mqtt_publish(cfg, topic, payload, retain=False):
    host = (cfg.get("mqtt_host") or "").strip()
    tool = shutil.which("mosquitto_pub")
    if not host or not tool:
        return False
    cmd = [tool, "-h", host, "-p", str(int(fnum(cfg, "mqtt_port")) or 1883), "-t", topic, "-s",
           "-i", "modem-monitor-%d" % os.getpid()]
    if cfg.get("mqtt_user"):
        cmd += ["-u", cfg["mqtt_user"]]
        if cfg.get("mqtt_pass"):
            cmd += ["-P", cfg["mqtt_pass"]]
    if cfg.get("mqtt_tls") == "1":
        ca = next((c for c in CA_FILES if os.path.exists(c)), None)
        if ca:
            cmd += ["--cafile", ca]
    if retain:
        cmd.append("-r")
    try:
        out = subprocess.run(cmd, input=payload.encode("utf-8"), capture_output=True, timeout=15)
        if out.returncode != 0:
            log("mqtt publish failed: %s" % (out.stderr or b"").decode("utf-8", "replace").strip()[:200])
        return out.returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        log("mqtt publish failed: %s" % e)
        return False


def mqtt_update(cfg, st, row, today):
    if not (cfg.get("mqtt_host") or "").strip():
        return
    base = (cfg.get("mqtt_topic") or "modem_monitor").strip("/")
    state = {k: row.get(k) for k, *_ in HA_SENSORS if row.get(k) not in ("", None)}
    state.update(t3_today=today.get("T3", 0), t4_today=today.get("T4", 0), online="ON" if row.get("ok") == 1 else "OFF",
                 ts=row.get("ts"), error=row.get("error") or "")
    if row.get("temp") not in ("", None):
        state["temp"] = row["temp"]
    if cfg.get("mqtt_discovery", "1") == "1" and st.get("mqtt_disc") != VERSION + base:
        pre = (cfg.get("mqtt_discovery_prefix") or "homeassistant").strip("/")
        dev = {"identifiers": ["modem_monitor_" + base], "name": "Cable modem",
               "model": (st.get("modem_info") or {}).get("model") or "Cable modem",
               "sw_version": (st.get("modem_info") or {}).get("firmware") or "", "manufacturer": "modem-monitor"}
        ok = True
        for key, name, unit, dc, icon in HA_SENSORS:
            c = {"name": name, "unique_id": "%s_%s" % (base, key), "state_topic": base + "/state",
                 "value_template": "{{ value_json.%s }}" % key, "device": dev, "state_class": "measurement"}
            if unit:
                c["unit_of_measurement"] = unit
            if dc:
                c["device_class"] = dc
            if icon:
                c["icon"] = icon
            ok &= mqtt_publish(cfg, "%s/sensor/%s/%s/config" % (pre, base, key), json.dumps(c), retain=True)
        c = {"name": "Modem online", "unique_id": base + "_online", "state_topic": base + "/state",
             "value_template": "{{ value_json.online }}", "device_class": "connectivity", "device": dev}
        ok &= mqtt_publish(cfg, "%s/binary_sensor/%s/online/config" % (pre, base), json.dumps(c), retain=True)
        if ok:
            st["mqtt_disc"] = VERSION + base
    mqtt_publish(cfg, base + "/state", json.dumps(state), retain=True)

# --------------------------------------------------------------------------
# 1-second latency probe (jitter, short dropouts) - runs inside the daemon
# --------------------------------------------------------------------------

class Prober:
    """Sends one ICMP echo per second to a target in a background thread and
    keeps (wall_time, rtt_ms or None) per probe. A probe without a reply within
    2 seconds counts as lost. Uses a raw socket (root), else an unprivileged
    ICMP datagram socket."""

    def __init__(self, target):
        import threading
        self.target = target
        self.lock = threading.Lock()
        self.records = []
        self.stop = False
        self.error = ""
        self.thread = threading.Thread(target=self._run, name="mm-probe", daemon=True)

    def start(self):
        self.thread.start()
        return self

    @staticmethod
    def _csum(b):
        if len(b) % 2:
            b += b"\0"
        s = sum((b[i] << 8) + b[i + 1] for i in range(0, len(b), 2))
        s = (s >> 16) + (s & 0xFFFF)
        s += s >> 16
        return (~s) & 0xFFFF

    def _packet(self, ident, seq):
        import struct
        payload = b"modem-monitor-probe-" + struct.pack("!d", time.time())
        hdr = struct.pack("!BBHHH", 8, 0, 0, ident, seq)
        c = self._csum(hdr + payload)
        return struct.pack("!BBHHH", 8, 0, c, ident, seq) + payload

    def _run(self):
        import select, socket, struct
        try:
            addr = socket.gethostbyname(self.target)
        except OSError as e:
            self.error = "cannot resolve %s: %s" % (self.target, e)
            log("latency probe: " + self.error)
            return
        raw = True
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
        except OSError:
            raw = False
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
            except OSError as e:
                self.error = "no ICMP socket available (%s)" % e
                log("latency probe: " + self.error)
                return
        ident = (os.getpid() * 31 + id(self)) & 0xFFFF  # distinct per probe
        seq = 0
        pending = {}
        nxt = time.monotonic()
        log("latency probe: 1 ping/s to %s" % addr)
        while not self.stop:
            now = time.monotonic()
            if now >= nxt:
                try:
                    sock.sendto(self._packet(ident, seq), (addr, 0))
                except OSError:
                    pass  # counted as lost when it times out
                pending[seq] = (now, time.time())
                seq = (seq + 1) & 0xFFFF
                nxt += 1.0
                if nxt < now - 5:  # we were suspended; don't burst to catch up
                    nxt = now + 1.0
            try:
                r, _, _ = select.select([sock], [], [], max(0.0, min(0.5, nxt - time.monotonic())))
            except (OSError, ValueError):
                r = []
            if r:
                try:
                    data, src = sock.recvfrom(2048)
                except OSError:
                    data = b""
                off = (data[0] & 0x0F) * 4 if raw and data else 0
                if len(data) >= off + 8 and data[off] == 0 and src[0] == addr:
                    _t, _c, _ck, rid, rseq = struct.unpack("!BBHHH", data[off:off + 8])
                    if (not raw or rid == ident) and rseq in pending:
                        t0, wall = pending.pop(rseq)
                        with self.lock:
                            self.records.append((wall, round((time.monotonic() - t0) * 1000, 2)))
            cutoff = time.monotonic() - 2.0
            for s in [s for s, (t0, _w) in pending.items() if t0 < cutoff]:
                _t0, wall = pending.pop(s)
                with self.lock:
                    self.records.append((wall, None))
            with self.lock:
                if len(self.records) > 7200:
                    del self.records[:len(self.records) - 7200]

    def take(self):
        with self.lock:
            recs = sorted(self.records)
            self.records = []
        return recs


def probe_stats(recs, drop_min=2):
    """Summary of one window of 1-second probes."""
    if not recs:
        return {}
    rt = [r for _, r in recs if r is not None]
    n, lost = len(recs), sum(1 for _, r in recs if r is None)
    out = {"hr_sent": n, "hr_loss": round(lost * 100.0 / n, 2)}
    if rt:
        s = sorted(rt)
        out["hr_avg"] = round(sum(rt) / len(rt), 2)
        out["hr_p95"] = round(s[min(len(s) - 1, int(len(s) * 0.95))], 2)
        out["hr_max"] = round(s[-1], 2)
        seq = [r for _, r in recs]
        d = [abs(b - a) for a, b in zip(seq, seq[1:]) if a is not None and b is not None]
        out["hr_jitter"] = round(sum(d) / len(d), 2) if d else 0.0
    drops, run, longest = 0, 0, 0
    for _, r in recs + [(0, 0.0)]:
        if r is None:
            run += 1
        else:
            if run >= drop_min:
                drops += 1
                longest = max(longest, run)
            run = 0
    out["hr_drops"], out["hr_longest"] = drops, longest
    return out


PROBER = None
GAME_PROBER = None

# ---- game server pings ------------------------------------------------------
# A second 1-second prober to a game server, kept apart from the internet and
# gateway pings, so the report can show how latency to where you actually play
# changes over the day. For Counter-Strike 2, Valve's Steam Datagram Relay (SDR)
# points of presence are a good target: they answer pings, and Valve publishes
# their relay addresses (GetSDRConfig).

SDR_URL = "https://api.steampowered.com/ISteamApps/GetSDRConfig/v1/?appid=%s"
SDR_GAMES = [("730", "Counter-Strike 2"), ("570", "Dota 2"), ("1422450", "Deadlock"), ("440", "Team Fortress 2"),
             ("252490", "Rust")]


def sdr_appid(cfg):
    a = (cfg.get("game_ping_appid") or "730").strip()
    return a if a.isdigit() else "730"
SDR_REFRESH_MIN_S = 6 * 3600  # at most this often when every relay of the location has gone quiet


def sdr_config(cfg, refresh=False):
    """Valve's SDR relay list, kept in the data directory. It is fetched once and
    then only again when every relay of the chosen location stops answering
    (or on request, sdr-pops --refresh)."""
    p = os.path.join(cfg["data_dir"], "sdr_config_%s.json" % sdr_appid(cfg))
    try:
        if not refresh:
            with open(p) as f:
                return json.load(f)
    except (OSError, ValueError):
        pass
    try:
        d = json.loads(_https_get(SDR_URL % sdr_appid(cfg)).decode("utf-8", "replace"))
        if not d.get("pops"):
            raise ValueError("no pops")
        tmp = p + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"revision": d.get("revision"), "pops": {
                k: {"desc": v.get("desc", ""), "relays": [r["ipv4"] for r in v.get("relays") or [] if r.get("ipv4")]}
                for k, v in d["pops"].items()}}, f)
        os.replace(tmp, p)
        with open(p) as f:
            return json.load(f)
    except Exception as e:
        log("SDR relay list: %r" % e)
        try:
            with open(p) as f:  # stale is better than nothing
                return json.load(f)
        except (OSError, ValueError):
            return {}


def game_targets(cfg):
    """Candidate addresses: the configured target, or the relays of the chosen SDR POP."""
    t = (cfg.get("game_ping_target") or "").strip()
    if t:
        return [t]
    pop = (cfg.get("game_ping_pop") or "").strip().lower()
    if pop:
        return ((sdr_config(cfg).get("pops") or {}).get(pop) or {}).get("relays") or []
    return []


def game_label(cfg, target=None):
    name = (cfg.get("game_ping_name") or "").strip()
    if name:
        return name
    pop = (cfg.get("game_ping_pop") or "").strip().lower()
    if pop and not (cfg.get("game_ping_target") or "").strip():
        desc = ((sdr_config(cfg).get("pops") or {}).get(pop) or {}).get("desc")
        return "Valve SDR %s%s" % (pop, " – " + desc if desc else "")
    return target or (cfg.get("game_ping_target") or "")


def game_start(cfg, st):
    global GAME_PROBER
    if cfg.get("game_ping", "0") != "1":
        return
    cands = game_targets(cfg)
    if not cands:
        log("game ping: no target (set an address or a Valve SDR location)")
        return
    tgt = st.get("game_target") if st.get("game_target") in cands else cands[0]
    st["game_target"] = tgt
    GAME_PROBER = Prober(tgt).start()


def game_take(cfg, st, row):
    """Adds this interval's game-server ping columns. After a whole interval without
    replies (while the internet itself answers) it moves to the next relay of the
    location; once every relay has gone quiet it asks Valve for the current list."""
    global GAME_PROBER
    s = probe_stats(GAME_PROBER.take())
    cur = GAME_PROBER.target
    if s.get("hr_sent"):
        row.update({"game_target": cur, "game_sent": s["hr_sent"], "game_loss": s["hr_loss"],
                    "game_avg": s.get("hr_avg", ""), "game_p95": s.get("hr_p95", ""),
                    "game_max": s.get("hr_max", ""), "game_jitter": s.get("hr_jitter", "")})
    cands = game_targets(cfg)
    dead = [d for d in st.get("game_dead", []) if d in cands]
    nxt = None
    if s.get("hr_sent") and s.get("hr_loss", 100) < 100:
        dead = []
    elif (s.get("hr_sent") and s.get("hr_loss") == 100.0 and (row.get("ping_loss") or 0) < 100
          and not (cfg.get("game_ping_target") or "").strip()):
        if cur not in dead:
            dead.append(cur)
        alive = [c for c in cands if c not in dead]
        if alive:
            nxt = alive[0]
        elif time.time() - st.get("sdr_refreshed", 0) >= SDR_REFRESH_MIN_S:
            st["sdr_refreshed"] = int(time.time())
            log("game ping: no relay of %s answers; fetching Valve's current relay list" % cfg.get("game_ping_pop"))
            sdr_config(cfg, refresh=True)
            cands, dead = game_targets(cfg), []
            nxt = cands[0] if cands else None
    st["game_dead"] = dead
    if cands and cur not in cands and not nxt:
        nxt = cands[0]
    if nxt and nxt != cur:
        log("game ping: %s -> %s" % (cur, nxt))
        GAME_PROBER.stop = True
        GAME_PROBER = Prober(nxt).start()
        st["game_target"] = nxt


def game_hours(rows):
    """Latency by hour of day (local time): [{h, n, avg, p95, loss}] for hours with samples.
    avg/p95 are medians of the per-interval values, loss the mean."""
    by = {}
    for r in rows:
        if not fv(r, "game_sent"):
            continue
        h = time.localtime(int(r["ts"])).tm_hour
        by.setdefault(h, []).append(r)

    def med(v):
        v = sorted(x for x in v if x is not None)
        return round(v[len(v) // 2], 1) if v else None

    out = []
    for h in sorted(by):
        rs = by[h]
        loss = [fv(r, "game_loss") for r in rs if fv(r, "game_loss") is not None]
        out.append({"h": h, "n": len(rs), "avg": med([fv(r, "game_avg") for r in rs]),
                    "p95": med([fv(r, "game_p95") for r in rs]),
                    "loss": round(sum(loss) / len(loss), 2) if loss else None})
    return out


def path_hops(cfg, max_hops=6):
    """First hops toward the internet (traceroute), for when the gateway
    doesn't answer pings itself."""
    tool = shutil.which("traceroute")
    target = (cfg.get("ping_targets") or "1.1.1.1").split()[0]
    if not tool:
        return []
    try:
        out = subprocess.run([tool, "-n", "-q", "1", "-w", "1", "-m", str(max_hops), target],
                             capture_output=True, text=True, timeout=max_hops * 3 + 10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    hops = []
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+\.\d+\.\d+\.\d+)", line)
        if m and m.group(2) not in hops:
            hops.append(m.group(2))
    return hops


def probe_target(cfg, st=None, exclude=()):
    """hires_target "gateway" (default) means: the ISP gateway if it answers
    pings, otherwise the next hop along the path that does, otherwise the first
    ping target. Any other value is used as given."""
    t = (cfg.get("hires_target") or "gateway").strip()
    fallback = (cfg.get("ping_targets") or "1.1.1.1").split()[0]
    if t not in ("", "gateway"):
        return t
    cands = []
    gw = isp_gateway(cfg)
    for c in ([gw] if gw else []) + path_hops(cfg):
        if c and c not in cands and c not in exclude:
            cands.append(c)
    tried = []
    for c in cands[:6]:
        loss, _avg, _mx = ping(c, 5)
        tried.append("%s %s%%" % (c, "?" if loss is None else int(loss)))
        if loss is not None and loss <= 20:
            why = "ISP gateway" if c == gw else "first hop past the gateway that answers pings"
            if st is not None:
                st["probe"] = {"target": c, "why": why, "tried": tried, "ts": int(time.time())}
            log("latency probe target: %s (%s; tried %s)" % (c, why, ", ".join(tried)))
            return c
    if st is not None:
        st["probe"] = {"target": fallback, "why": "no hop near you answers pings; using the first ping target",
                       "tried": tried, "ts": int(time.time())}
    log("latency probe target: %s (no nearby hop answered pings; tried %s)" % (fallback, ", ".join(tried) or "none"))
    return fallback


HR_KEYS = ("hr_sent", "hr_loss", "hr_avg", "hr_p95", "hr_max", "hr_jitter", "hr_drops", "hr_longest")


def probe_health(cfg, st, row):
    """If the probe target stops answering while ordinary pings to the internet
    all get through, the target (not the line) is the problem: discard that
    window and pick a new target. Partial answers (rate limiting) for three
    windows in a row also trigger a new choice."""
    global PROBER
    if PROBER is None or not row.get("hr_sent"):
        return
    net_ok = row.get("ping_loss") not in ("", None) and row["ping_loss"] == 0
    bad = net_ok and row.get("hr_loss", 0) >= 100
    flaky = net_ok and row.get("hr_loss", 0) >= 20
    st["probe_flaky"] = st.get("probe_flaky", 0) + 1 if flaky else 0
    pr = st.get("probe") or {}
    if not (bad or flaky) and pr.get("why", "").startswith(("first hop", "no hop")) and \
            time.time() - pr.get("ts", 0) > 6 * 3600:
        # every 6 h, check whether the gateway itself answers again
        st["probe"]["ts"] = int(time.time())
        new = probe_target(cfg, st)
        if new != PROBER.target:
            PROBER.stop = True
            PROBER = Prober(new).start()
        return
    if bad or st["probe_flaky"] >= 3:
        old = PROBER.target
        log("latency probe: %s %s while the internet answered normally; choosing another target" %
            (old, "stopped answering" if bad else "keeps dropping pings"))
        if bad:
            for k in HR_KEYS:
                row[k] = ""  # not a line problem: don't count it
        PROBER.stop = True
        PROBER = Prober(probe_target(cfg, st, exclude=(old,))).start()
        st["probe_flaky"] = 0


# --------------------------------------------------------------------------
# Channel watch: channels the modem had locked but lost (partial service)
# --------------------------------------------------------------------------

def channel_watch(cfg, st, row, now):
    """Baseline = most channels locked at once in the last 24 h. Fewer now means
    the modem is running on part of its channels (slower, less reliable)."""
    if cfg.get("channel_watch", "1") != "1" or row.get("ok") != 1:
        return None
    seen = [x for x in st.get("ch_seen", []) if x[0] >= now - 86400]
    dsl, usl = int(row.get("ds_locked") or 0), int(row.get("us_locked") or 0)
    base_ds = max([x[1] for x in seen] + [0])
    base_us = max([x[2] for x in seen] + [0])
    seen.append([int(now), dsl, usl])
    st["ch_seen"] = seen[-400:]
    row["ds_base"], row["us_base"] = base_ds or dsl, base_us or usl
    lost = []
    if base_ds and dsl < base_ds:
        lost.append("%d of %d downstream" % (base_ds - dsl, base_ds))
    if base_us and usl < base_us:
        lost.append("%d of %d upstream" % (base_us - usl, base_us))
    return lost


# --------------------------------------------------------------------------
# Daily digest
# --------------------------------------------------------------------------

def day_digest(cfg, day=None):
    """One-paragraph summary of a day (default yesterday) for a notification."""
    if not day:
        day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    lo = _day_ts(day)
    hi = _bstart(lo + 86400 + 7200, 86400)
    summ = [r for r in mark_reboots(read_csvs(files_since(cfg, "summary", lo - 3600), lo - 3600)) if lo <= int(r["ts"]) < hi]
    ev = [e for e in read_csvs([os.path.join(cfg["data_dir"], "events.csv")], lo) if int(e["ts"]) < hi]
    if not summ:
        return day, "No samples were recorded (monitor or router was off)."
    c = lambda t: sum(1 for e in ev if e["type"] == t)
    okr = [r for r in summ if r.get("ok") == "1"]
    rng = lambda k1, k2: (lambda a, b: "%g..%g" % (min(a), max(b)) if a and b else "?")(
        [fv(r, k1) for r in okr if fv(r, k1) is not None], [fv(r, k2) for r in okr if fv(r, k2) is not None])
    unc = sum(int(fv(r, "uncorr_delta") or 0) for r in okr)
    down = sum(1 for r in summ if modem_down(r))
    reb = sum(1 for r in summ if r["_reb"])
    rel = sum(1 for r in summ if r["_rel"])
    loss = sum(1 for r in summ if (fv(r, "ping_loss") or 0) > 0)
    drops = sum(int(fv(r, "hr_drops") or 0) for r in summ)
    longest = max([int(fv(r, "hr_longest") or 0) for r in summ] + [0])
    lostch = sum(1 for r in summ if fv(r, "ds_base") and (fv(r, "ds_locked") or 0) < fv(r, "ds_base"))
    t3, t4 = c("T3"), c("T4")
    bad = t3 or t4 or reb or rel or down or unc >= 1000 or drops or lostch
    parts = ["T3 %d, T4 %d" % (t3, t4), "uncorrectables %s" % "{:,}".format(unc),
             "downstream %s dBmV" % rng("ds_power_min", "ds_power_max"),
             "upstream %s dBmV" % rng("us_power_min", "us_power_max")]
    if reb or rel:
        parts.append("%d reboot%s, %d re-registration%s" % (reb, "" if reb == 1 else "s", rel, "" if rel == 1 else "s"))
    parts.append("unreachable in %d sample%s" % (down, "" if down == 1 else "s") if down else "no outages")
    if loss:
        parts.append("packet loss in %d sample%s" % (loss, "" if loss == 1 else "s"))
    if any(fv(r, "hr_sent") for r in summ):
        parts.append("%d short dropout%s%s" % (drops, "" if drops == 1 else "s", " (longest %d s)" % longest if drops else ""))
    if lostch:
        parts.append("channels missing in %d sample%s" % (lostch, "" if lostch == 1 else "s"))
    for r in speed_rows(cfg, lo, hi)[-1:]:
        if r.get("error") and fv(r, "down_mbps") is None and fv(r, "up_mbps") is None:
            parts.append("speed test failed (%s)" % r["error"][:60])
        else:
            parts.append("speed test %s/%s Mb/s, latency %s ms idle / %s ms loaded" % (
                r.get("down_mbps") or "-", r.get("up_mbps") or "-", r.get("idle_ms") or "-", r.get("loaded_ms") or "-"))
    try:
        ch, info = channel_uncorr(cfg, {"d": (lo, 86400)}, hi=hi)
        f = ingress_findings(ch["d"], info)
        if f and f[0]["kind"] == "narrow":
            parts.append("errors concentrated on %g-%g MHz (likely ingress)" % (f[0]["fmin"], f[0]["fmax"]))
    except Exception:
        pass
    return day, ("Problems: " if bad else "Clean day: ") + "; ".join(parts) + "."


def digest_due(cfg, st, now):
    if cfg.get("daily_digest", "0") != "1" or not alert_targets(cfg):
        return
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    if st.get("digest_day") == today or lt.tm_hour < int(fnum(cfg, "digest_hour")):
        return
    day, text = day_digest(cfg)
    res = send_alert(cfg, "Modem report for %s" % time.strftime("%a %b %d", time.strptime(day, "%Y-%m-%d")), text, 2, "digest")
    if any(ok for _, ok, _ in res):
        st["digest_day"] = today
        log("daily digest sent")
    if (cfg.get("mqtt_host") or "").strip():
        mqtt_publish(cfg, (cfg.get("mqtt_topic") or "modem_monitor").strip("/") + "/digest",
                     json.dumps({"day": day, "text": text}), retain=True)

# --------------------------------------------------------------------------
# Outage credits: monthly outage totals and a credit-request letter
# --------------------------------------------------------------------------

def month_bounds(ym):
    y, m = (int(x) for x in ym.split("-"))
    lo = int(time.mktime((y, m, 1, 0, 0, 0, 0, 0, -1)))
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    hi = int(time.mktime((ny, nm, 1, 0, 0, 0, 0, 0, -1)))
    return lo, hi


def outage_month(cfg, ym, summ_all=None, maint_all=None):
    """Outages in a month, leaving out planned work: start, minutes, cause."""
    lo, hi = month_bounds(ym)
    interval = int(fnum(cfg, "interval"))
    summ = summ_all if summ_all is not None else mark_reboots(read_csvs(files_since(cfg, "summary", lo - 86400), lo - 86400))
    summ = [r for r in summ if lo - 86400 <= int(r["ts"]) < hi]
    allm = maint_all if maint_all is not None else load_maint(cfg)
    wins = work_windows([m for m in allm if lo - 86400 <= int(m["ts"]) < hi], summ, interval)
    inw = lambda t: any(w["a"] <= t < w["b"] for w in wins)
    summ = [r for r in summ if lo <= int(r["ts"]) < hi and not inw(int(r["ts"]))]
    outs = []
    for o in group_outages(summ, interval):
        outs.append({"ts": o["start"], "start": time.strftime("%Y-%m-%d %H:%M", time.localtime(o["start"])),
                     "mins": round((o["end"] - o["start"]) / 60 + interval / 60), "why": o["why"]})
    rereg = [r for r in summ if r["_reb"] or r["_rel"]]
    drops = int(sum(fv(r, "hr_drops") or 0 for r in summ))
    mins = sum(o["mins"] for o in outs)
    days = sorted({o["start"][:10] for o in outs} | {time.strftime("%Y-%m-%d", time.localtime(int(r["ts"]))) for r in rereg})
    price = fnum(cfg, "credit_monthly_price")
    ndays = (hi - lo) / 86400.0
    # outages the user logged for times nothing was measured (before monitoring began)
    alls = [int(r["ts"]) for r in summ]
    logged = []
    for m in allm:
        a, b = int(m["ts"]), max(int(m.get("end_ts") or 0), int(m["ts"]))
        if m["type"] == "outage" and m["status"] == "confirmed" and lo <= a < hi and \
                not any(a - interval <= t <= b + interval for t in alls):
            logged.append({"start": m["time"][:16], "end": (m.get("end_time") or "")[:16], "note": m["note"]})
    return {"month": ym, "outages": outs, "logged": logged, "minutes": mins, "rereg": len(rereg), "drops": drops,
            "days": days, "samples": len(summ),
            "prorated": round(price * mins / (ndays * 1440), 2) if price else None,
            "per_day": round(price * len(days) / ndays, 2) if price else None, "price": price or None}


def credit_months(cfg, n=6):
    now = time.localtime()
    out, y, m = [], now.tm_year, now.tm_mon
    lo = month_bounds("%04d-%02d" % ((y, m - n + 1) if m - n + 1 >= 1 else (y - 1, m - n + 13)))[0]
    summ = mark_reboots(read_csvs(files_since(cfg, "summary", lo - 86400), lo - 86400))
    maint = load_maint(cfg)
    for _ in range(n):
        ym = "%04d-%02d" % (y, m)
        r = outage_month(cfg, ym, summ, maint)
        if r["samples"] or r["logged"]:
            r["outages_n"] = len(r.pop("outages"))
            r["logged_n"] = len(r.pop("logged"))
            out.append(r)
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def credit_letter(cfg, ym):
    r = outage_month(cfg, ym)
    isp = (cfg.get("isp_name") or "").strip() or "your company"
    name = (cfg.get("credit_name") or "").strip()
    acct = (cfg.get("credit_account") or "").strip()
    addr = (cfg.get("credit_address") or "").strip()
    mname = time.strftime("%B %Y", time.strptime(ym + "-01", "%Y-%m-%d"))
    data = {"isp": isp, "name": name, "acct": acct, "addr": addr, "month": mname, "r": r,
            "interval": int(fnum(cfg, "interval")), "today": time.strftime("%B %d, %Y"),
            "note": (cfg.get("report_note") or "").strip()}
    out = os.path.join(cfg["web_dir"], "credit.html")
    os.makedirs(cfg["web_dir"], exist_ok=True)
    page = i18n_page(CREDIT_HTML).replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":")).replace("</", "<\\/"))
    with open(out + ".tmp", "w") as f:
        f.write(page)
    os.chmod(out + ".tmp", 0o644)
    os.replace(out + ".tmp", out)
    return out


CREDIT_HTML = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Service credit request</title><style>
body{margin:0;background:#fff;color:#111;font:15px/1.55 Georgia,"Times New Roman",serif}.page{max-width:760px;margin:0 auto;padding:32px}
.tool{font:13px -apple-system,Segoe UI,Roboto,sans-serif;display:flex;gap:8px;justify-content:flex-end;align-items:center;margin-bottom:16px;color:#555}
.tool button{font:inherit;padding:6px 14px;border:1px solid #ccc;border-radius:6px;background:#f6f6f4;cursor:pointer}
#letter{outline:none}#letter:focus{box-shadow:0 0 0 2px #2a78d633;border-radius:4px}
table{border-collapse:collapse;margin:8px 0 14px;font-size:14px}td,th{padding:3px 12px 3px 0;text-align:left;border-bottom:1px solid #e5e5e5}th{font-weight:600}
td.n{text-align:right}
@media print{.tool{display:none}.page{padding:0}@page{margin:20mm}}
</style></head><body><div class="page">
<div class="tool"><span>{{Click the letter to edit it before printing or copying.}}</span><button id="copy">{{Copy text}}</button><button onclick="window.print()">{{Print / Save as PDF}}</button></div>
<div id="letter" contenteditable="true"></div></div><script>
const I18=/*__I18N__*/null||{t:{}};const _=s=>{const v=I18.t[s];return typeof v==="string"&&v?v:s};
const PLU=(()=>{try{return new Function("n","return +("+(I18.plural||"(n != 1)")+")")}catch(e){return n=>+(n!=1)}})();
const N_=(n,a,b)=>{const v=I18.t[a];return Array.isArray(v)&&v.length?v[Math.min(Math.max(PLU(n)|0,0),v.length-1)]:(n==1?a:b)};
const F_=(s,...a)=>{let i=0;return s.replace(/%(?:(\d+)\$)?[sdf%]/g,(m,p)=>m==="%%"?"%":String((p?a[p-1]:a[i++])??""))};

const D=/*__DATA__*/null,R=D.r,esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const pl=(n,w)=>n+" "+w+(n===1?"":"s"),money=v=>"$"+Number(v).toFixed(2);
let h="";
if(D.name)h+="<p>"+esc(D.name)+(D.addr?"<br>"+esc(D.addr).replace(/\n/g,"<br>"):"")+"</p>";
h+="<p>"+esc(D.today)+"</p><p>"+esc(D.isp)+" Customer Service</p>";
h+="<p><b>Re: Request for a service credit"+(D.acct?", account "+esc(D.acct):"")+" – "+esc(D.month)+"</b></p>";
h+="<p>Dear "+esc(D.isp)+" Customer Service,</p>";
const LG=R.logged||[],meas=R.minutes||R.rereg||R.drops;
if(meas||LG.length){
 h+="<p>I am requesting a credit on my account for interruptions to my internet service during "+esc(D.month)+".";
 if(meas){h+=" My router checks the connection and the cable modem every "+Math.round(D.interval/60)+" minutes and logs the results, and it recorded the following:</p><ul>";
  if(R.outages.length)h+="<li><b>"+pl(R.outages.length,"outage")+"</b>, about <b>"+R.minutes+" minutes</b> in total, when no traffic got through (listed below).</li>";
  if(R.rereg)h+="<li>"+pl(R.rereg,"time")+" the modem lost its connection to your network and had to re-register or restart.</li>";
  if(R.drops)h+="<li>"+pl(R.drops,"short dropout")+" of two seconds or more with no response from your network.</li>";
  h+="</ul>";
  if(R.days.length)h+="<p>Measured service was affected on "+pl(R.days.length,"day")+": "+R.days.map(d=>d.slice(5)).join(", ")+".</p>";
  if(R.outages.length)h+="<table><tr><th>Start</th><th class=n>Minutes</th><th>What was recorded</th></tr>"+R.outages.map(o=>"<tr><td>"+o.start+"</td><td class=n>"+o.mins+"</td><td>"+esc(o.why)+"</td></tr>").join("")+"</table>";
 }else h+="</p>";
 if(LG.length)h+="<p>"+(meas?"I also noted these interruptions myself, for times before my monitoring was running":"These interruptions happened before my monitoring was running; I noted them myself")+" (from my notes and the modem's own log):</p><ul>"+LG.map(l=>"<li>"+esc(l.start)+(l.end?" to "+esc(l.end.slice(0,10)===l.start.slice(0,10)?l.end.slice(11):l.end):"")+": "+esc(l.note)+"</li>").join("")+"</ul>";
 h+="<p>Interruptions caused by work I requested or carried out myself (technician visits, reboots, changes to my own equipment) or by power failures at my home are not included.</p>";
 if(R.price&&R.per_day>0)h+="<p>My monthly charge is "+money(R.price)+". Prorated for the measured time without service, that is "+money(R.prorated)+"; counting each affected day as a lost day of service, it is "+money(R.per_day)+". I am requesting a credit of <b>"+money(R.per_day)+"</b>"+(LG.length?" plus the days listed above":"")+", or the amount your outage credit policy provides if that is higher.</p>";
 else h+="<p>Please apply the credit your outage policy provides for these interruptions"+(R.price?" (my monthly charge is "+money(R.price)+")":"")+".</p>";
 h+="<p>The detailed logs are available on request."+(D.note?" Reference: "+esc(D.note)+".":"")+"</p>";
}else h+="<p>(No outages were recorded in "+esc(D.month)+", leaving out planned work. There is nothing to claim for this month.)</p>";
h+="<p>Thank you,</p><p>"+(D.name?esc(D.name):"&nbsp;")+"</p>";
document.getElementById("letter").innerHTML=h;
document.getElementById("copy").onclick=()=>{const t=document.getElementById("letter").innerText;(navigator.clipboard?navigator.clipboard.writeText(t):Promise.reject()).then(()=>{document.getElementById("copy").textContent=_("Copied")},()=>{const r=document.createRange();r.selectNodeContents(document.getElementById("letter"));getSelection().removeAllRanges();getSelection().addRange(r);document.execCommand("copy");document.getElementById("copy").textContent=_("Copied")})};
</script></body></html>
"""


# --------------------------------------------------------------------------
# Off-router backup of the data directory
# --------------------------------------------------------------------------

def backup_files(cfg):
    d = cfg["data_dir"]
    pats = ("*.csv", "*.csv.gz", "*.log", "*.log.gz")
    return sorted({p for pat in pats for p in glob.glob(os.path.join(d, pat))})


def run_backup(cfg, st=None):
    """Mirror the data files (never state.json, which holds the modem session)
    to a mounted directory or, over SSH, to user@host:/path. Nothing is deleted
    at the destination, so pruned history survives there."""
    dest = (cfg.get("backup_dest") or "").strip()
    if not dest:
        raise ModemError("no backup destination set")
    files = backup_files(cfg)
    t0 = time.time()
    remote = re.match(r"^([\w.-]+@)?[\w.-]+:(.*)$", dest) and not dest.startswith("/")
    if not remote:
        if not os.path.isdir(dest):
            raise ModemError("%s is not a directory (is the share mounted?)" % dest)
        if os.path.realpath(dest).startswith(os.path.realpath(cfg["data_dir"])):
            raise ModemError("the backup destination is inside the data directory")
        n = 0
        for p in files:
            q = os.path.join(dest, os.path.basename(p))
            try:
                s1, s2 = os.stat(p), os.stat(q) if os.path.exists(q) else None
                if s2 and s2.st_size == s1.st_size and int(s2.st_mtime) >= int(s1.st_mtime):
                    continue
                shutil.copy2(p, q + ".tmp")
                os.replace(q + ".tmp", q)
                n += 1
            except OSError as e:
                raise ModemError("copy to %s failed: %s" % (dest, e))
        msg = "copied %d changed file%s of %d to %s" % (n, "" if n == 1 else "s", len(files), dest)
    else:
        key = (cfg.get("backup_ssh_key") or "").strip()
        sshopt = ["-i", key] if key else []
        if shutil.which("rsync"):
            ssh = "ssh -y" if os.path.basename(os.path.realpath(shutil.which("ssh") or "")).startswith("dropbear") \
                else "ssh -o StrictHostKeyChecking=accept-new -o BatchMode=yes"
            cmd = ["rsync", "-a", "--timeout=60", "-e", " ".join([ssh] + sshopt)] + files + [dest.rstrip("/") + "/"]
        elif shutil.which("scp"):
            cmd = ["scp", "-q"] + sshopt + files + [dest.rstrip("/") + "/"]
        else:
            raise ModemError("no rsync or scp on the router (install rsync or openssh-client)")
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise ModemError("backup timed out after 10 minutes")
        if out.returncode != 0:
            raise ModemError((out.stderr or out.stdout or "failed").strip()[-300:])
        msg = "sent %d files to %s with %s" % (len(files), dest, cmd[0])
    msg += " (%.1f s)" % (time.time() - t0)
    return msg


def backup_due(cfg, st, now):
    if cfg.get("backup_enabled", "0") != "1":
        return
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    if st.get("backup_day") == today or lt.tm_hour < int(fnum(cfg, "backup_hour")):
        return
    if now - st.get("backup_try", 0) < 3600:
        return
    st["backup_try"] = int(now)
    try:
        msg = run_backup(cfg, st)
        st["backup_day"], st["backup_last"] = today, {"ts": int(now), "ok": True, "msg": msg}
        log("backup: " + msg)
    except ModemError as e:
        st["backup_last"] = {"ts": int(now), "ok": False, "msg": str(e)}
        log("backup failed: %s" % e)
        if cfg.get("alert_enabled") == "1" and alert_targets(cfg):
            send_alert(cfg, "Modem data backup failed", str(e), 3, "backup")


# --------------------------------------------------------------------------
# Speed tests (optional; uses data)
# --------------------------------------------------------------------------

def sqm_limits():
    """Download/upload shaper rates (Mb/s) of enabled SQM queues, if any.
    Speed tests from the router can't exceed these, so low results are judged
    against min(plan, SQM limit) rather than the plan alone."""
    try:
        out = subprocess.run(["uci", "-q", "show", "sqm"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None, None
    q = {}
    for line in out.splitlines():
        m = re.match(r"sqm\.([^.=]+)\.(enabled|download|upload)='?([^']*)'?$", line)
        if m:
            q.setdefault(m.group(1), {})[m.group(2)] = m.group(3)
    down = [float(x["download"]) / 1000 for x in q.values() if x.get("enabled") == "1" and (x.get("download") or "0") not in ("0", "")]
    up = [float(x["upload"]) / 1000 for x in q.values() if x.get("enabled") == "1" and (x.get("upload") or "0") not in ("0", "")]
    return (min(down) if down else None), (min(up) if up else None)


def speed_rows(cfg, since, hi=None):
    """Speed test history. Directions that moved under 1 MB (refused downloads
    recorded as 0 Mb/s by versions before 1.6.5) are failed tests, not speeds."""
    out = []
    for r in read_csvs([os.path.join(cfg["data_dir"], "speedtest.csv")], since):
        if hi is not None and int(r["ts"]) >= hi:
            continue
        for d in ("down", "up"):
            mb = fv(r, d + "_mb")
            if mb is not None and mb < 1:
                r[d + "_mbps"], r[d + "_mb"] = "", ""
                r["error"] = (r.get("error") or "%s failed (no data moved)" % ("download" if d == "down" else "upload"))
        out.append(r)
    return out


SPEED_COLS = ["ts", "time", "down_mbps", "up_mbps", "idle_ms", "loaded_ms", "down_mb", "up_mb", "server", "error"]


def _speed_dir(url, seconds, max_bytes, streams, upload=False):
    """One direction of the test: `streams` parallel connections for up to
    `seconds`, stopping early at `max_bytes` in total (0 = no data limit).
    Each stream repeats requests of up to 100 MB so long tests at gigabit
    speed don't depend on one huge request."""
    import http.client, threading, urllib.parse
    u = urllib.parse.urlparse(url)
    base = u.path.rstrip("/")
    total = [0]
    errs = []
    lock = threading.Lock()
    stop_at = time.monotonic() + seconds
    cafile = next((c for c in CA_FILES if os.path.exists(c)), None)
    # Cloudflare refuses single requests near 100 MB, and from some connections
    # far smaller ones: start at 25 MB and halve on a refusal (down to 1 MB).
    req = [25 * 1000000]
    reserved = [0]
    ua = "Mozilla/5.0 (compatible; luci-app-modem-monitor/%s)" % VERSION

    def room():
        """Claim the next request's size, so parallel streams can't overshoot the limit."""
        with lock:
            size = req[0] if not max_bytes else max(0, min(req[0], max_bytes - reserved[0]))
            reserved[0] += size
            return size

    def unclaim(n):
        with lock:
            reserved[0] -= n

    def refused(size):
        """Smaller requests after a 403; False once even 1 MB is refused."""
        unclaim(size)
        with lock:
            if req[0] <= 1000000:
                return False
            req[0] = max(1000000, req[0] // 2)
            return True

    def add(n):
        with lock:
            total[0] += n

    def conn():
        if u.scheme == "https":
            return http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=15,
                                               context=ssl.create_default_context(cafile=cafile))
        return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=15)

    def worker():
        try:
            c = conn()
            while time.monotonic() < stop_at:
                size = room()
                if size <= 0:
                    break
                if upload:
                    c.putrequest("POST", base + "/__up")
                    c.putheader("User-Agent", ua)
                    c.putheader("Content-Type", "application/octet-stream")
                    c.putheader("Content-Length", str(size))
                    c.endheaders()
                    chunk, sent = b"\0" * 65536, 0
                    while sent < size and time.monotonic() < stop_at:
                        n = min(len(chunk), size - sent)
                        c.send(chunk[:n])
                        sent += n
                        add(n)
                    if sent < size:
                        break  # out of time mid-request; the connection is abandoned
                    r = c.getresponse()
                    r.read()
                    if r.status == 403 and refused(size):
                        c.close()
                        c = conn()
                        continue
                    if r.status >= 400:
                        raise ModemError("upload refused: HTTP %d %s" % (r.status, r.reason))
                else:
                    c.request("GET", "%s/__down?bytes=%d" % (base, size), headers={"User-Agent": ua, "Accept": "*/*"})
                    r = c.getresponse()
                    if r.status != 200:
                        body = r.read(300).decode("utf-8", "replace")
                        if r.status == 403 and refused(size):
                            c.close()
                            c = conn()
                            continue
                        raise ModemError("download refused: HTTP %d %s %s" % (r.status, r.reason, " ".join(body.split())[:120]))
                    got = 0
                    while time.monotonic() < stop_at:
                        b = r.read(65536)
                        if not b:
                            break
                        got += len(b)
                        add(len(b))
                    if got < size:
                        unclaim(size - got)
                        break
            c.close()
        except Exception as e:
            errs.append(str(e))

    t0 = time.monotonic()
    th = [threading.Thread(target=worker, daemon=True) for _ in range(streams)]
    for t in th:
        t.start()
    for t in th:
        t.join(seconds + 20)
    el = max(0.001, min(time.monotonic(), stop_at) - t0)
    if errs and total[0] < 1000000:  # under 1 MB: the test didn't really run
        raise ModemError(errs[0][:200])
    if total[0] < 1000000:
        raise ModemError("%s: the server sent/accepted only %d bytes" % ("upload" if upload else "download", total[0]))
    return round(total[0] * 8 / el / 1e6, 1), round(total[0] / 1e6, 1)


SPEED_LOCK = "/tmp/modem-monitor-speedtest.running"


def speed_test(cfg):
    url = (cfg.get("speedtest_url") or "https://speed.cloudflare.com").rstrip("/")
    secs = max(3, int(fnum(cfg, "speedtest_seconds")))
    mb = int(fnum(cfg, "speedtest_max_mb"))
    cap = 0 if mb <= 0 else max(10, mb) * 1000000  # 0 = unlimited (time limit only)
    now = time.time()
    row = {"ts": int(now), "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), "server": url, "error": ""}
    try:
        open(SPEED_LOCK, "w").close()
    except OSError:
        pass
    tgt = (load_state(cfg).get("probe") or {}).get("target") or probe_target(cfg)
    try:
        p = Prober(tgt).start()
        time.sleep(4)
        idle = [r for _, r in p.take() if r is not None]
        row["idle_ms"] = round(sorted(idle)[len(idle) // 2], 1) if idle else ""
        errs = []
        try:
            row["down_mbps"], row["down_mb"] = _speed_dir(url, secs, cap, 4)
        except ModemError as e:
            errs.append(str(e))
        dl = [r for _, r in p.take() if r is not None]
        try:
            row["up_mbps"], row["up_mb"] = _speed_dir(url, secs, cap, 4, upload=True)
        except ModemError as e:
            errs.append(str(e))
        ul = [r for _, r in p.take() if r is not None]
        row["error"] = "; ".join(errs)
        p.stop = True
        loaded = sorted(dl + ul)
        row["loaded_ms"] = round(loaded[len(loaded) // 2], 1) if loaded else ""
    except ModemError as e:
        row["error"] = str(e)
    except Exception as e:
        row["error"] = repr(e)[:200]
    append_csv(os.path.join(cfg["data_dir"], "speedtest.csv"), SPEED_COLS, [row])
    try:
        os.remove(SPEED_LOCK)
    except OSError:
        pass
    return row


def speed_due(cfg, st, now):
    if cfg.get("speedtest_enabled", "0") != "1":
        return
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    if "speed_min" not in st:
        import random
        st["speed_min"] = random.randint(0, 50)  # spread users across the hour
    if st.get("speed_day") == today or (lt.tm_hour, lt.tm_min) < (int(fnum(cfg, "speedtest_hour")), st["speed_min"]):
        return
    st["speed_day"] = today
    r = speed_test(cfg)
    log("speed test: %s down / %s up Mb/s, latency %s ms idle, %s ms loaded%s" % (
        r.get("down_mbps"), r.get("up_mbps"), r.get("idle_ms"), r.get("loaded_ms"),
        " (error: %s)" % r["error"] if r.get("error") else ""))

# --------------------------------------------------------------------------
# Printable complaint summary for a date range
# --------------------------------------------------------------------------

def mark_reboots(summ):
    """Reboot = uptime went backwards; re-registration = counters reset (or the
    modem logged registration trouble) while uptime kept counting."""
    prev_up = None
    for r in summ:
        up = fv(r, "uptime_s")
        stored = r.get("rebooted") == "1"
        reb = (up + 120 < prev_up) if (up is not None and prev_up is not None) else stored
        r["_reb"] = reb
        r["_rel"] = (r.get("relock") == "1" or stored) and not reb
        if up is not None:
            prev_up = up
    return summ


def is_outage(r):
    """Service was down: pings failed completely, or the modem didn't answer and
    pings were failing too (or weren't measured). A modem status page that
    times out while pings get through is not an outage."""
    loss = fv(r, "ping_loss")
    return (loss or 0) >= 100 or (modem_down(r) and (loss is None or loss > 0))


def group_outages(summ, interval):
    outs, cur = [], None
    for r in summ:
        bad = is_outage(r)
        t = int(r["ts"])
        if bad:
            why = r.get("error") or _t("100% packet loss")
            if cur and t - cur["end"] <= interval * 2 + 60:
                cur["end"] = t
                cur["polls"] += 1
            else:
                cur = {"start": t, "end": t, "polls": 1, "why": why}
                outs.append(cur)
        else:
            cur = None
    return outs


def _day_ts(s):
    return int(time.mktime(time.strptime(s, "%Y-%m-%d")))


WORK_TYPES = ("tech", "modem-reboot", "router-change", "wiring", "power")
POWER_PAIR_S = 15 * 60  # router and modem restarting this close together = power cut at home


def work_windows(maint, summ, interval):
    """Time taken up by planned work, from the confirmed tech / modem-reboot /
    router-change / wiring entries: from the start until the line has settled (first two
    clean samples after the work ends, looked for up to an hour; otherwise 15
    minutes after it ends, so lasting trouble is still counted)."""
    ok = lambda r: (r.get("ok") == "1" and not r["_reb"] and not r["_rel"] and (fv(r, "ping_loss") or 0) == 0)
    wins = []
    for m in maint:
        if m["status"] != "confirmed" or m["type"] not in WORK_TYPES or \
                (m["source"] == "auto" and m["type"] != "power"):
            continue
        a = int(m["ts"])
        b = max(int(m.get("end_ts") or 0), a)
        cand = [r for r in summ if b < int(r["ts"]) <= b + 3600]
        if m["type"] == "modem-reboot":
            hit = [i for i, r in enumerate(cand) if r["_reb"] and int(r["ts"]) <= b + 1800]
            if hit:
                cand = cand[hit[0] + 1:]
        end = b + 900
        for i, r in enumerate(cand):
            if ok(r) and i + 1 < len(cand) and ok(cand[i + 1]):
                end = int(r["ts"])
                break
        wins.append({"a": a, "b": max(end, a + interval), "type": m["type"], "note": m["note"],
                     "time": m["time"][:16]})
    return wins


def complaint_summary(cfg, d_from, d_to, exclude_work=True):
    lo, hi0 = _day_ts(d_from), _day_ts(d_to)
    if hi0 < lo:
        lo, hi0 = hi0, lo
    hi = _bstart(hi0 + 86400 + 7200, 86400)  # next local midnight (DST-safe)
    interval = int(fnum(cfg, "interval"))
    summ = mark_reboots(read_csvs(files_since(cfg, "summary", lo - 86400), lo - 86400))
    summ = [r for r in summ if lo <= int(r["ts"]) < hi]
    events = [e for e in read_csvs([os.path.join(cfg["data_dir"], "events.csv")], lo) if int(e["ts"]) < hi]
    links = [r for r in read_csvs(files_since(cfg, "link", lo - 86400), lo - 86400) if int(r["ts"]) < hi]
    prevl = {}
    for r in links:
        pr = prevl.get(r.get("dev"))
        tot = lambda x: sum(int(fv(x, k) or 0) for k in LINK_ERR_KEYS)
        r["_err"] = max(0, tot(r) - tot(pr)) if pr else 0
        prevl[r.get("dev")] = r
    links = [r for r in links if int(r["ts"]) >= lo]
    allm = sorted(load_maint(cfg), key=lambda r: int(r["ts"]))
    maint = [r for r in allm if lo <= int(r["ts"]) < hi]
    planned = [(int(m["ts"]), max(int(m["end_ts"] or 0), int(m["ts"])) + 1800) for m in maint
               if m["status"] == "confirmed" and m["source"] != "auto" and m["type"] in ("modem-reboot", "tech")]
    expl = sum(1 for r in summ if r["_reb"] and any(a <= int(r["ts"]) <= b for a, b in planned))
    wins = []
    if exclude_work:
        wins = [w for w in work_windows([m for m in allm if lo - 86400 <= int(m["ts"]) < hi], summ, interval)
                if w["b"] > lo and w["a"] < hi]
        inw = lambda t: next((w for w in wins if w["a"] <= t < w["b"]), None)
        for w in wins:
            w.update(samples=0, t34=0, uncorr=0, down=0, reb=0, rel=0)
        for r in summ:
            w = inw(int(r["ts"]))
            if w:
                w["samples"] += 1
                w["uncorr"] += int(fv(r, "uncorr_delta") or 0) if r.get("ok") == "1" else 0
                w["down"] += 1 if modem_down(r) else 0
                w["reb"] += 1 if r["_reb"] else 0
                w["rel"] += 1 if r["_rel"] else 0
        for e in events:
            w = inw(int(e["ts"]))
            if w and e["type"] in ("T3", "T4"):
                w["t34"] += 1
        summ = [r for r in summ if not inw(int(r["ts"]))]
        events = [e for e in events if not inw(int(e["ts"]))]
        links = [r for r in links if not inw(int(r["ts"]))]
    ch, info = channel_uncorr(cfg, {"day": (lo, 86400)}, hi=hi,
                             skip=(lambda t: any(w["a"] <= t < w["b"] for w in wins)) if wins else None)
    ingress = ingress_findings(ch["day"], info)
    ing_by_day = {f["day"]: f for f in ingress}
    st = load_state(cfg)
    usmax_lim = fnum(cfg, "us_power_max")

    days = []
    t = lo
    while t < hi:
        days.append(time.strftime("%Y-%m-%d", time.localtime(t)))
        t = _bstart(t + 86400 + 7200, 86400)
    D = {d: {"day": d, "T3": 0, "T4": 0, "DRW": 0, "REG": 0, "uncorr": 0, "us_max": None, "us_over": 0, "reboots": 0,
             "relocks": 0, "down": 0, "loss": 0, "polls": 0, "link_err": 0} for d in days}
    for e in events:
        x = D.get(e["time"][:10])
        if not x:
            continue
        if e["type"] in ("T3", "T4", "DRW"):
            x[e["type"]] += 1
        elif e["type"] in ("SYNC", "PROVISION"):
            x["REG"] += 1
    for r in summ:
        x = D.get(r["time"][:10])
        if not x:
            continue
        x["polls"] += 1
        x["uncorr"] += int(fv(r, "uncorr_delta") or 0) if r.get("ok") == "1" else 0
        x["reboots"] += 1 if r["_reb"] else 0
        x["relocks"] += 1 if r["_rel"] else 0
        x["down"] += 1 if modem_down(r) else 0
        x["loss"] += 1 if (fv(r, "ping_loss") or 0) > 0 else 0
        u = fv(r, "us_power_max")
        if u is not None:
            x["us_max"] = u if x["us_max"] is None else max(x["us_max"], u)
            x["us_over"] += 1 if u > usmax_lim else 0
    for r in links:
        x = D.get(r["time"][:10])
        if x:
            x["link_err"] += r["_err"]
    for e in events:
        x = D.get(e["time"][:10])
        if x:
            x["logged"] = True
    rows = [D[d] for d in days]
    while len(rows) > 1 and not rows[0]["polls"] and not rows[0].get("logged"):
        rows.pop(0)  # before monitoring (or the modem's log) began
    for x in rows:
        x["bad"] = bool(x["T3"] or x["T4"] or x["REG"] or x["reboots"] or x["relocks"] or x["down"]
                        or x["us_over"] or x["uncorr"] >= INGRESS_MIN)
        x["ingress"] = ing_by_day.get(x["day"])
    mon = [x for x in rows if x["polls"] or x.get("logged")]
    S = lambda k: sum(x[k] for x in rows)
    outs = [o for o in group_outages(summ, interval)]
    down_min = sum(round((o["end"] - o["start"]) / 60 + interval / 60) for o in outs)
    usm = [x["us_max"] for x in rows if x["us_max"] is not None]
    worst = max(rows, key=lambda x: x["uncorr"]) if rows else None
    pings = [fv(r, "ping_loss") for r in summ if fv(r, "ping_loss") is not None]
    data = {
        "title": (cfg.get("report_title") or "").strip() or _t("Cable internet service problems: summary"),
        "isp": (cfg.get("isp_name") or "").strip(), "note": (cfg.get("report_note") or "").strip(),
        "from": rows[0]["day"] if rows else d_from, "asked_from": days[0] if days else d_from, "to": days[-1] if days else d_to,
        "generated": time.strftime("%Y-%m-%d %H:%M"), "interval": interval,
        "modem": st.get("modem_info", {}), "limits": {k: fnum(cfg, k) for k in
                                                      ("us_power_min", "us_power_max", "ds_power_min", "ds_power_max", "ds_snr_min")},
        "tot": {"days": len(rows), "mon_days": len(mon), "bad_days": sum(1 for x in mon if x["bad"]),
                "T3": S("T3"), "T4": S("T4"), "DRW": S("DRW"), "REG": S("REG"), "uncorr": S("uncorr"),
                "reboots": S("reboots"), "router_reboots": 0 if exclude_work else expl, "relocks": S("relocks"),
                "outages": len(outs), "down_min": down_min, "loss_polls": S("loss"), "polls": S("polls"),
                "us_peak": max(usm) if usm else None, "us_over_days": sum(1 for x in rows if x["us_over"]),
                "link_err": S("link_err"), "link_on": bool(links),
                "gw_loss_polls": sum(1 for r in summ if (fv(r, "gw_loss") or 0) > 0),
                "gw_on": any(fv(r, "gw_loss") is not None for r in summ),
                "both_loss": sum(1 for r in summ if (fv(r, "gw_loss") or 0) > 0 and (fv(r, "ping_loss") or 0) > 0),
                "traces": len(read_traces(cfg, lo, 1000)),
                "outage_map": outage_map_checks(cfg, lo, hi),
                "outage_map_name": outage_providers().get((cfg.get("outage_provider") or "").lower(), {}).get("name", ""),
                "loss_starts": trace_starts(cfg, lo, hi),
                "speed": [[fv(r, "down_mbps"), fv(r, "up_mbps")] for r in speed_rows(cfg, lo, hi)
                          if fv(r, "down_mbps") is not None or fv(r, "up_mbps") is not None],
                "plan": [fnum(cfg, "plan_down") or None, fnum(cfg, "plan_up") or None],
                "sqm": list(sqm_limits()),
                "hires_on": any(fv(r, "hr_sent") for r in summ),
                "drops": int(sum(fv(r, "hr_drops") or 0 for r in summ)),
                "drop_days": len({r["time"][:10] for r in summ if (fv(r, "hr_drops") or 0) > 0}),
                "longest": int(max([fv(r, "hr_longest") or 0 for r in summ] + [0])),
                "lostch": sum(1 for r in summ if fv(r, "ds_base") is not None and r.get("ok") == "1" and
                              ((fv(r, "ds_locked") or 0) < fv(r, "ds_base") or (fv(r, "us_locked") or 0) < (fv(r, "us_base") or 0))),
                "loss_avg": round(sum(pings) / len(pings), 2) if pings else None,
                "worst_day": worst["day"] if worst and worst["uncorr"] else None,
                "worst_unc": worst["uncorr"] if worst else 0},
        "days": rows, "ingress": ingress, "exclude_work": bool(exclude_work),
        "excluded": [{"start": time.strftime("%Y-%m-%d %H:%M", time.localtime(w["a"])),
                      "end": time.strftime("%Y-%m-%d %H:%M", time.localtime(w["b"])), "type": w["type"],
                      "note": w["note"], "samples": w["samples"], "t34": w["t34"], "uncorr": w["uncorr"],
                      "down": w["down"], "reb": w["reb"], "rel": w["rel"]} for w in wins],
        "weather": weather_text(weather_effects(summ), "\u00b0F" if (cfg.get("weather_unit") or "C").upper().startswith("F") else "\u00b0C"),
        "outages": [{"start": time.strftime("%Y-%m-%d %H:%M", time.localtime(o["start"])),
                     "mins": round((o["end"] - o["start"]) / 60 + interval / 60), "why": o["why"]} for o in outs][:60],
        "maint": [{"time": m["time"][:16], "end": (m.get("end_time") or "")[:16], "type": m["type"], "note": m["note"],
                   "status": m["status"]} for m in maint],
        "t34": [{"time": e["time"][:16], "type": e["type"], "msg": re.sub(r";?\s*CM-MAC=.*$", "", e["message"])[:200]} for e in events
                if e["type"] in ("T3", "T4")][-40:],
    }
    os.makedirs(cfg["web_dir"], exist_ok=True)
    out = os.path.join(cfg["web_dir"], "summary.html")
    page = i18n_page(SUMMARY_HTML).replace("/*__DATA__*/null", json.dumps(data, separators=(",", ":")).replace("</", "<\\/"))
    with open(out + ".tmp", "w") as f:
        f.write(page)
    os.chmod(out + ".tmp", 0o644)
    os.replace(out + ".tmp", out)
    return out


SUMMARY_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Service problem summary</title>
<style>
:root{color-scheme:light;--t1:#0b0b0b;--t2:#52514e;--t3:#77766f;--bd:#d9d8d3;--gr:#ecebe7;--bar:#2a78d6;--bad:#c42b2b}
*{box-sizing:border-box}body{margin:0;background:#fff;color:var(--t1);font:13px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.page{max-width:900px;margin:0 auto;padding:24px}
h1{font-size:21px;margin:0 0 4px}h2{font-size:15px;margin:22px 0 6px;border-bottom:1px solid var(--bd);padding-bottom:3px}
.sub{color:var(--t2)}.muted{color:var(--t3);font-size:12px}
.tool{display:flex;gap:8px;justify-content:flex-end;margin-bottom:8px}.tool button{font:inherit;padding:6px 14px;border:1px solid var(--bd);border-radius:6px;background:#f6f6f4;cursor:pointer}
.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:12px 0}
.kpi{border:1px solid var(--bd);border-radius:8px;padding:8px 10px}.kpi .v{font-size:20px;font-weight:600;font-variant-numeric:tabular-nums}.kpi .k{font-size:12px;color:var(--t2)}
.kpi.bad .v{color:var(--bad)}
ul.find{margin:6px 0;padding-left:20px}ul.find li{margin:3px 0}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums;font-size:12px}
th,td{padding:3px 6px;border-bottom:1px solid var(--gr);text-align:left;vertical-align:top}td:first-child{white-space:nowrap}th{color:var(--t2);font-weight:600}
td.n,th.n{text-align:right}tr.bad td:first-child{color:var(--bad);font-weight:600}
svg{display:block;width:100%;height:auto}svg text{fill:var(--t3);font-size:10px}
.charts{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media (max-width:700px){.kpis{grid-template-columns:repeat(2,1fr)}.charts{grid-template-columns:1fr}}
@media print{.tool{display:none}.page{padding:0;max-width:none}h2{break-after:avoid}tr{break-inside:avoid}@page{margin:14mm}}
</style></head><body><div class="page">
<div class="tool"><button onclick="window.print()">{{Print / Save as PDF}}</button></div>
<div id="root"></div>
</div>
<script>
const I18=/*__I18N__*/null||{t:{}};const _=s=>{const v=I18.t[s];return typeof v==="string"&&v?v:s};
const PLU=(()=>{try{return new Function("n","return +("+(I18.plural||"(n != 1)")+")")}catch(e){return n=>+(n!=1)}})();
const N_=(n,a,b)=>{const v=I18.t[a];return Array.isArray(v)&&v.length?v[Math.min(Math.max(PLU(n)|0,0),v.length-1)]:(n==1?a:b)};
const F_=(s,...a)=>{let i=0;return s.replace(/%(?:(\d+)\$)?[sdf%]/g,(m,p)=>m==="%%"?"%":String((p?a[p-1]:a[i++])??""))};

const D=/*__DATA__*/null;
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const f=n=>n==null?"–":Number(n).toLocaleString(),T=D.tot,L=D.limits,isp=D.isp||_("the ISP");
const pn=(n,a,b)=>F_(N_(n,a,b),f(n));
document.title=D.title+(D.isp?" – "+D.isp:"")+" ("+F_(_("%s to %s"),D.from,D.to)+")";
let h="<h1>"+esc(D.title)+(D.isp?" – "+esc(D.isp):"")+"</h1>";
if(D.note)h+="<div>"+esc(D.note)+"</div>";
const M=D.modem||{};
h+="<div class=sub>"+F_(_("Period: <b>%s</b> to <b>%s</b>"),D.from,D.to)+" · "+F_(_("%s of %s days with data"),T.mon_days,T.days)+(D.asked_from<D.from?" "+F_(_("(data begins %s)"),D.from):"")+" · "+F_(_("generated %s"),esc(D.generated))+(M.model?" · "+F_(_("modem %s firmware %s"),esc(M.model),esc(M.firmware||"?")):"")+"</div>";
const K=[[_("Days with problems"),T.bad_days+" / "+T.mon_days,T.bad_days>0],[_("T3 timeouts"),f(T.T3),T.T3>0],[_("T4 timeouts"),f(T.T4),T.T4>0],[_("Uncorrectable codewords"),f(T.uncorr),T.uncorr>0],
 [_("Unexplained modem reboots"),f(Math.max(0,T.reboots-T.router_reboots)),T.reboots-T.router_reboots>0],[_("Re-registrations"),f(T.relocks),T.relocks>0],[_("Outages"),T.outages?F_(N_(T.outages,"%s outage, ~%s min","%s outages, ~%s min"),f(T.outages),f(T.down_min)):"0",T.outages>0],
 [_("Peak upstream power"),T.us_peak==null?"–":T.us_peak+" dBmV",T.us_peak!=null&&T.us_peak>L.us_power_max]];
h+="<div class=kpis>"+K.map(k=>"<div class='kpi"+(k[2]?" bad":"")+"'><div class=v>"+k[1]+"</div><div class=k>"+esc(k[0])+"</div></div>").join("")+"</div>";
const F=[];
if(T.bad_days)F.push(F_(_("Service problems were recorded on <b>%s of the %s days</b> with data."),T.bad_days,T.mon_days));
if(T.T3||T.T4)F.push(F_(_("The modem logged <b>%s</b> and <b>%s</b>. T3 means the modem's upstream ranging requests went unanswered; T4 means the %s network stopped answering and the modem had to reset its connection. Both point to the cable plant (line, tap, node), not to the equipment in the home."),pn(T.T3,"%s T3 timeout","%s T3 timeouts"),pn(T.T4,"%s T4 timeout","%s T4 timeouts"),esc(isp)));
if(T.uncorr)F.push(T.worst_day?F_(_("<b>%s uncorrectable codewords</b>: downstream data that arrived too damaged to repair, worst on %s (%s)."),f(T.uncorr),T.worst_day,f(T.worst_unc)):F_(_("<b>%s uncorrectable codewords</b>: downstream data that arrived too damaged to repair."),f(T.uncorr)));
const NI=D.ingress.filter(i=>i.kind==="narrow");
if(NI.length)F.push(F_(_("On <b>%s</b> the errors were concentrated on a few adjacent channels (%s). Errors confined to a narrow band are typical of <b>RF ingress</b>: an outside signal leaking into the cable through a damaged line, loose connector or faulty tap."),pn(NI.length,"%s day","%s days"),NI.slice(0,4).map(i=>F_(_("%s: %s%% on %s–%s MHz"),i.day,i.share,i.fmin,i.fmax)).join("; ")+(NI.length>4?"; …":"")));
if(T.us_peak!=null&&T.us_peak>L.us_power_max)F.push(F_(_("Upstream transmit power reached <b>%s dBmV</b>, above the %s dBmV guideline, on %s: the modem had to transmit at or near its maximum to be heard, which suggests loss in the line or tap."),T.us_peak,L.us_power_max,pn(T.us_over_days,"%s day","%s days")));
{const u=Math.max(0,T.reboots-T.router_reboots),P=[];if(u)P.push(pn(u,"rebooted %s time on its own","rebooted %s times on its own"));if(T.relocks)P.push(pn(T.relocks,"lost signal and re-registered %s time without rebooting","lost signal and re-registered %s times without rebooting"));
 if(P.length)F.push(F_(P.length>1?_("The modem %s and %s."):_("The modem %s."),P[0],P[1])+(T.router_reboots?" "+pn(T.router_reboots,"(%s planned reboot listed below is not included.)","(%s planned reboots listed below are not included.)"):""))}
const TRS=n=>pn(n,"%s path trace was saved during the loss.","%s path traces were saved during the loss.");
if(T.gw_on&&T.loss_polls){if(T.both_loss>=Math.max(1,T.loss_polls/2))F.push(F_(_("In %s with packet loss, pings to %s’s own gateway (the first hop past the modem) failed too, so the loss starts on the local cable segment, not further out on the internet."),pn(T.both_loss,"%s sample","%s samples"),esc(isp))+(T.traces?" "+TRS(T.traces):""));else if(T.traces)F.push(pn(T.traces,"%s path trace was saved during packet loss.","%s path traces were saved during packet loss."))}
if(T.loss_starts&&T.loss_starts.length){const LS=T.loss_starts,tot=LS.reduce((a,x)=>a+x.n,0),top=LS[0];
 F.push(F_(_("Path traces (MTR) during packet loss: in %s of %s the loss began at <b>hop %s</b> (%s) and carried through to the destination"),top.n,pn(tot,"%s trace","%s traces"),top.hop,esc(top.host))+(top.hop<=2?"; "+F_(_("that hop is inside %s’s network, right after the modem"),esc(isp)):"")+(LS.length>1?". "+F_(_("Other starting points: %s"),LS.slice(1,4).map(x=>F_(_("hop %s (%s) ×%s"),x.hop,esc(x.host),x.n)).join(", ")):"")+".")}
{const OM=(T.outage_map||[]).filter(c=>!c.error),nm=T.outage_map_name||_("The ISP"),hit=OM.filter(c=>c.listed.length);
 if(OM.length)F.push(hit.length?F_(N_(OM.length,"%s\u2019s public outage map was checked %s time while packets were being lost and listed an outage for my area in %s of them.","%s\u2019s public outage map was checked %s times while packets were being lost and listed an outage for my area in %s of them."),esc(nm),f(OM.length),f(hit.length)):F_(N_(OM.length,"%s\u2019s public outage map was checked %s time while packets were being lost and <b>listed no outage</b> for my area, so the problem had not been acknowledged.","%s\u2019s public outage map was checked %s times while packets were being lost and <b>listed no outage</b> for my area on any of them, so the problem had not been acknowledged."),esc(nm),f(OM.length)))}
if(T.hires_on&&T.drops)F.push(F_(_("One ping per second to %s’s gateway recorded <b>%s</b> (2 or more seconds with no reply, longest %s s) on %s. Interruptions this short are missed by ordinary checks but freeze calls, video and online games."),esc(isp),pn(T.drops,"%s short dropout","%s short dropouts"),T.longest,pn(T.drop_days,"%s day","%s days")));
if(T.lostch)F.push(F_(_("In %s the modem was running on only part of its bonded channels (channels it normally holds had dropped), which lowers speed and reliability."),pn(T.lostch,"%s sample","%s samples")));
if(T.speed&&T.speed.length){const S=T.speed,md=a=>{const v=a.filter(x=>x!=null).sort((x,y)=>x-y);return v.length?v[Math.floor(v.length/2)]:null},pd=T.plan[0],pu=T.plan[1];
 const sq=T.sqm||[],ed=pd&&sq[0]?Math.min(pd,sq[0]):pd,eu=pu&&sq[1]?Math.min(pu,sq[1]):pu;
 const low=S.filter(r=>(ed&&r[0]!=null&&r[0]<0.8*ed)||(eu&&r[1]!=null&&r[1]<0.8*eu)).length;
 const plan=(pd?F_(_("%s down"),pd):"")+(pd&&pu?" / ":"")+(pu?F_(_("%s up"),pu):"");
 F.push(F_(N_(S.length,"%s speed test from the router: median %s Mb/s down and %s Mb/s up","%s speed tests from the router: median %s Mb/s down and %s Mb/s up"),f(S.length),md(S.map(r=>r[0])),md(S.map(r=>r[1])))+
  (pd||pu?"; "+((ed!==pd||eu!==pu)?F_(_("%s of them below 80%% of the plan speed (%s Mb/s, or of the router’s own traffic-shaping limit where that is lower)"),low,plan):F_(_("%s of them below 80%% of the plan speed (%s Mb/s)"),low,plan)):"")+". "+_("The router's own traffic shaping can cap these, so a low result is a lead rather than proof."))}
(D.weather||[]).forEach(w=>F.push(esc(w)));
if(T.outages)F.push(F_(N_(T.outages,"%s outage (modem unreachable or no internet), about %s minutes in total.","%s outages (modem unreachable or no internet), about %s minutes in total."),f(T.outages),f(T.down_min)));
if(T.link_on)F.push(T.link_err?F_(_("The router recorded %s Ethernet errors on its connection to the modem."),f(T.link_err)):_("The router’s Ethernet connection to the modem recorded <b>no errors</b>, which rules out the home router and the router–modem cable."));
if(!F.length)F.push(_("No problems were recorded in this period."));
h+="<h2>"+_("Findings")+"</h2><ul class=find>"+F.map(x=>"<li>"+x+"</li>").join("")+"</ul>";
function bars(title,key,unit){const R=D.days,W=420,H=130,Lp=40,B=18,mx=Math.max(1,...R.map(r=>r[key]));const tk=[0,mx/2,mx].map(v=>Math.round(v));
 const bw=(W-Lp-4)/R.length;let g="<div><b>"+esc(title)+"</b> <span class=muted>("+esc(unit)+")</span><svg viewBox='0 0 "+W+" "+H+"' role=img aria-label='"+esc(title)+"'>";
 tk.forEach(v=>{const y=4+(1-v/mx)*(H-4-B);g+="<line x1="+Lp+" x2="+W+" y1="+y+" y2="+y+" stroke='var(--gr)'/><text x="+(Lp-4)+" y="+(y+3)+" text-anchor=end>"+f(v)+"</text>"});
 R.forEach((r,i)=>{const v=r[key];if(v>0){const y=4+(1-v/mx)*(H-4-B);g+="<rect x="+(Lp+i*bw+1).toFixed(1)+" y="+y.toFixed(1)+" width="+Math.max(1,bw-2).toFixed(1)+" height="+(H-B-y).toFixed(1)+" rx=1 fill='var(--bar)'><title>"+r.day+": "+f(v)+"</title></rect>"}});
 const lab=[0,Math.floor(R.length/2),R.length-1].filter((v,i,a)=>a.indexOf(v)===i);lab.forEach(i=>{if(R[i])g+="<text x="+(Lp+i*bw+bw/2).toFixed(1)+" y="+(H-4)+" text-anchor=middle>"+R[i].day.slice(5)+"</text>"});
 return g+"</svg></div>"}
D.days.forEach(r=>r.t34=r.T3+r.T4);
h+="<h2>"+_("Day by day")+"</h2><div class=charts>"+bars(_("Uncorrectable codewords per day"),"uncorr",_("count"))+bars(_("T3 + T4 timeouts per day"),"t34",_("count"))+"</div>";
const many=D.days.length>62,DR=many?D.days.filter(r=>r.bad):D.days;
h+=(many?"<div class=muted>"+F_(_("Only days with problems are listed (%s)."),DR.length)+"</div>":"")+"<table><tr><th>"+_("Day")+"</th><th class=n>T3</th><th class=n>T4</th><th class=n>"+_("Re-reg. events")+"</th><th class=n>"+_("Uncorrectables")+"</th><th class=n>"+_("Peak US dBmV")+"</th><th class=n>"+_("Reboots")+"</th><th class=n>"+_("Re-reg.")+"</th><th class=n>"+_("Unreachable samples")+"</th><th class=n>"+_("Loss samples")+"</th><th>"+_("Pattern")+"</th></tr>"+
 DR.map(r=>"<tr"+(r.bad?" class=bad":"")+"><td>"+r.day+"</td><td class=n>"+r.T3+"</td><td class=n>"+r.T4+"</td><td class=n>"+r.REG+"</td><td class=n>"+f(r.uncorr)+"</td><td class=n>"+f(r.us_max)+"</td><td class=n>"+r.reboots+"</td><td class=n>"+r.relocks+"</td><td class=n>"+r.down+"</td><td class=n>"+r.loss+"</td><td>"+(r.ingress?(r.ingress.kind==="narrow"?F_(_("ingress? %s%% on %s–%s MHz"),r.ingress.share,r.ingress.fmin,r.ingress.fmax):_("spread across band")):(r.polls?"":(r.logged?_("modem log only"):_("no data"))))+"</td></tr>").join("")+"</table>";
if(D.maint.length)h+="<h2>"+_("Repairs, calls and changes")+"</h2><table><tr><th>"+_("When")+"</th><th>"+_("Type")+"</th><th>"+_("What happened")+"</th></tr>"+D.maint.map(m=>"<tr><td>"+esc(m.time)+(m.end?" "+F_(_("to %s"),esc(m.end.slice(0,10)===m.time.slice(0,10)?m.end.slice(11):m.end)):"")+"</td><td style='white-space:nowrap'>"+esc(m.type)+(m.status==="suggested"?" "+_("(auto-detected)"):"")+"</td><td>"+esc(m.note)+"</td></tr>").join("")+"</table>";
if(D.excluded.length){h+="<h2>"+_("Left out of the counts")+"</h2><p class=muted>"+_("Disruption caused by planned work (technician visits, reboots I started, changes to my own router or wiring) or by power failures at my home is not counted above, from the start of the work until the line settled. What those windows contained:")+"</p><table><tr><th>"+_("Window")+"</th><th>"+_("Work")+"</th><th class=n>"+_("Samples")+"</th><th class=n>"+_("T3/T4")+"</th><th class=n>"+_("Uncorrectables")+"</th><th class=n>"+_("Unreachable")+"</th><th class=n>"+_("Reboots / re-reg.")+"</th></tr>"+D.excluded.map(w=>"<tr><td>"+F_(_("%s to %s"),w.start,w.end.slice(0,10)===w.start.slice(0,10)?w.end.slice(11):w.end)+"</td><td>"+esc(w.type)+": "+esc(w.note.length>80?w.note.slice(0,80)+"\u2026":w.note)+"</td><td class=n>"+w.samples+"</td><td class=n>"+w.t34+"</td><td class=n>"+f(w.uncorr)+"</td><td class=n>"+w.down+"</td><td class=n>"+w.reb+" / "+w.rel+"</td></tr>").join("")+"</table>"}
else if(!D.exclude_work)h+="<p class=muted>"+_("All recorded data is counted, including any disruption caused by planned work.")+"</p>";
if(D.outages.length)h+="<h2>"+_("Outages")+"</h2><table><tr><th>"+_("Start")+"</th><th class=n>"+_("About (min)")+"</th><th>"+_("Detail")+"</th></tr>"+D.outages.map(o=>"<tr><td>"+o.start+"</td><td class=n>"+o.mins+"</td><td>"+esc(o.why)+"</td></tr>").join("")+"</table>";
if(D.t34.length)h+="<h2>"+(T.T3+T.T4>D.t34.length?F_(_("Timeouts logged by the modem (latest %s)"),D.t34.length):_("Timeouts logged by the modem"))+"</h2><table><tr><th>"+_("Time")+"</th><th>"+_("Type")+"</th><th>"+_("Modem log message")+"</th></tr>"+D.t34.map(e=>"<tr><td>"+e.time+"</td><td>"+e.type+"</td><td>"+esc(e.msg)+"</td></tr>").join("")+"</table>";
{const OM=(T.outage_map||[]).filter(c=>!c.error);if(OM.length){h+="<h2>"+esc(T.outage_map_name?F_(_("%s outage map during packet loss"),T.outage_map_name):_("ISP outage map during packet loss"))+"</h2><table><tr><th>"+_("Checked")+"</th><th>"+_("Area")+"</th><th>"+_("Result")+"</th></tr>"+OM.map(c=>"<tr><td>"+esc(new Date(c.ts*1000).toLocaleString())+"</td><td>"+esc(c.zips.join(", "))+"</td><td>"+(c.listed.length?c.listed.map(o=>esc(F_(_("Outage listed for %s %s"),o.zip,o.city))+": "+esc(o.reason)+" ("+esc(F_(_("declared %s, estimated restoration %s"),o.declared?new Date(o.declared*1000).toLocaleString():"?",o.etr?new Date(o.etr*1000).toLocaleString():"?"))+")").join("<br>"):esc(_("No outage listed")))+"</td></tr>").join("")+"</table>"}}
h+="<h2>"+_("How this was measured")+"</h2><p class=muted>"+F_(_("The router polled the cable modem's status page every %s minutes, recording downstream and upstream signal levels, error counters and the modem's own event log, and pinged the internet each time. Timeouts are counted from the modem's event log. Guidelines used: upstream power %s–%s dBmV, downstream power %s to +%s dBmV, SNR at least %s dB. The full raw data (CSV) is available on request. Generated by luci-app-modem-monitor."),Math.round(D.interval/60),L.us_power_min,L.us_power_max,L.ds_power_min,L.ds_power_max,L.ds_snr_min)+"</p>";
document.getElementById("root").innerHTML=h;
</script></body></html>
"""

# --------------------------------------------------------------------------
# Modem reboot and maintenance commands
# --------------------------------------------------------------------------

def reboot_modem(cfg, note="", force=False):
    st = load_state(cfg)
    now = time.time()
    last = st.get("last_reboot_issued", 0)
    if not force and now - last < 600:
        raise ModemError("a reboot was issued %d minutes ago; wait 10 minutes or use --force"
                         % ((now - last) // 60))
    m = make_driver(cfg, st)
    if not getattr(m, "can_reboot", False):
        raise ModemError("rebooting from the router isn't supported for this modem model (%s); use its web page"
                         % getattr(m, "label", "?"))
    issued_note = "Reboot issued from router" + (": " + note if note else "")
    try:
        outcome = m.reboot(cfg)
    except Unreachable:
        # The modem can drop the connection as it goes down.
        outcome = "no reply (modem probably already rebooting)"
        issued_note += " (no reply; check the uptime reset)"
    st.pop("uid", None)  # the session dies with the reboot
    st["last_reboot_issued"] = int(now)
    save_state(cfg, st)
    add_maint(cfg, now, "modem-reboot", issued_note, source="router", status="confirmed")
    return outcome


def _opts(args, flags=("--type", "--time", "--end", "--note", "--status")):
    """Tiny argv parser: returns (positional, {flag: value}, set_of_bool_flags)."""
    pos, kv, bools, i = [], {}, set(), 0
    while i < len(args):
        a = args[i]
        if a in flags and i + 1 < len(args):
            kv[a[2:]] = args[i + 1]
            i += 2
        elif a.startswith("--"):
            bools.add(a[2:])
            i += 1
        else:
            pos.append(a)
            i += 1
    return pos, kv, bools


def maint_cli(cfg, cmd, args):
    pos, kv, bools = _opts(args)
    rows = load_maint(cfg)
    if cmd == "mark":
        note = kv.get("note") or " ".join(pos)
        if not note:
            raise ValueError('usage: modem-monitor mark "note" [--type tech] [--time "YYYY-MM-DD HH:MM"] [--end ...]')
        end = parse_local_time(kv["end"]) if kv.get("end") else None
        r = add_maint(cfg, parse_local_time(kv.get("time")), kv.get("type", "other"), note, end_ts=end)
        print("added #%s %s %s: %s" % (r["id"], r["time"], r["type"], r["note"]))
    elif cmd == "maint-list":
        if "json" in bools:
            print(json.dumps(sorted(rows, key=lambda r: -int(r["ts"]))))
        else:
            for r in sorted(rows, key=lambda r: -int(r["ts"])):
                print("#%-3s %s%s  %-13s %-9s %-9s %s" % (r["id"], r["time"][:16],
                      (" - " + r["end_time"][11:16]) if r.get("end_time") else "        ",
                      r["type"], r["source"], r["status"], r["note"]))
    elif cmd in ("maint-edit", "maint-del", "maint-confirm"):
        if not pos:
            raise ValueError("usage: modem-monitor %s ID" % cmd)
        hit = [r for r in rows if str(r["id"]) == pos[0]]
        if not hit:
            raise ValueError("no maintenance entry #%s" % pos[0])
        r = hit[0]
        if cmd == "maint-del":
            rows.remove(r)
            print("deleted #%s" % r["id"])
        elif cmd == "maint-confirm":
            r["status"] = "confirmed"
            print("confirmed #%s" % r["id"])
        else:
            if "type" in kv:
                if kv["type"] not in MAINT_TYPES:
                    raise ValueError("type must be one of: " + ", ".join(MAINT_TYPES))
                r["type"] = kv["type"]
            if "time" in kv:
                r["ts"] = parse_local_time(kv["time"])
                r["time"] = _fmt(r["ts"])
            if "end" in kv:
                e = parse_local_time(kv["end"]) if kv["end"] else ""
                r["end_ts"], r["end_time"] = e, _fmt(e) if e else ""
            if "note" in kv:
                r["note"] = " ".join(kv["note"].split())[:500]
            r["status"] = kv.get("status", "confirmed")  # an edited suggestion counts as reviewed
            print("updated #%s" % r["id"])
        save_maint(cfg, rows)
    elif cmd == "maint-import":
        if not pos:
            raise ValueError("usage: modem-monitor maint-import FILE.csv  (columns: time,end_time,type,note[,source])")
        have = {(r["time"][:16], r["type"], r["note"]) for r in rows}
        n = skipped = 0
        with open(pos[0], newline="") as f:
            for x in csv.DictReader(f):
                ts = parse_local_time(x["time"])
                end = parse_local_time(x["end_time"]) if x.get("end_time") else None
                key = (_fmt(ts)[:16], x["type"], " ".join(x["note"].split()))
                if key in have:
                    skipped += 1
                    continue
                add_maint(cfg, ts, x["type"], x["note"], source=x.get("source") or "backfill",
                          status="confirmed", end_ts=end, rows=rows)
                have.add(key)
                n += 1
        save_maint(cfg, rows)
        print("imported %d entr%s (%d already present)" % (n, "y" if n == 1 else "ies", skipped))
    if cmd != "maint-list":
        try:
            build_report(cfg)
        except Exception as e:
            log("report error: %r" % e)


# --------------------------------------------------------------------------
# Updates from GitHub releases (prompted, never automatic)
# --------------------------------------------------------------------------

UPDATE_CACHE = "/tmp/modem-monitor-update.json"
UPDATE_DIR = "/tmp/modem-monitor-update"
UPDATE_LOG = "/tmp/modem-monitor-update.log"
CA_FILES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem", "/etc/ssl/certs/ca-bundle.crt")


def _vt(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0")[:4])


def _https_get(url, timeout=20, accept="application/vnd.github+json"):
    """HTTPS GET with certificate verification; falls back to OpenWrt's
    uclient-fetch (wget) if Python can't find a CA bundle."""
    cafile = next((c for c in CA_FILES if os.path.exists(c)), None)
    req = urllib.request.Request(url, headers={"User-Agent": "luci-app-modem-monitor/" + VERSION,
                                               "Accept": accept})
    try:
        ctx = ssl.create_default_context(cafile=cafile)
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.read()
    except (ssl.SSLError, urllib.error.URLError) as e:
        if isinstance(e, urllib.error.HTTPError):
            raise
        try:
            out = subprocess.run(["wget", "-q", "-T", str(timeout), "-O", "-", url],
                                 capture_output=True, timeout=timeout * 3)
        except (OSError, subprocess.SubprocessError):
            raise e
        if out.returncode != 0 or not out.stdout:
            raise
        return out.stdout


def _pkg_tool():
    if shutil.which("apk"):
        return "apk"
    if shutil.which("opkg"):
        return "opkg"
    return None


def _changelog_notes(repo, tag):
    """Fallback when a release page has no notes: that version's section of CHANGELOG.md at the tag."""
    try:
        txt = _https_get("https://raw.githubusercontent.com/%s/%s/CHANGELOG.md" % (repo, tag)).decode("utf-8", "replace")
    except Exception:
        return ""
    out, on = [], False
    for line in txt.splitlines():
        if line.startswith("## "):
            if on:
                break
            on = line[3:].strip() == tag.lstrip("v")
            continue
        if on:
            out.append(line)
    return "\n".join(out).strip()


def update_check(cfg, force=False, cached=False):
    now = time.time()
    try:
        with open(UPDATE_CACHE) as f:
            c = json.load(f)
        if c.get("current") == VERSION and c.get("repo") == cfg.get("update_repo") and not force:
            if now - c.get("checked", 0) < 6 * 3600:
                return c
    except (OSError, ValueError):
        pass
    repo = (cfg.get("update_repo") or "").strip().strip("/")
    info = {"checked": int(now), "repo": repo, "current": VERSION, "latest": "", "newer": False,
            "url": "", "asset": None, "notes": "", "error": ""}
    if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
        info["error"] = "no valid update repository set (owner/name)"
    else:
        try:
            rel = json.loads(_https_get("https://api.github.com/repos/%s/releases/latest" % repo).decode())
            tag = rel.get("tag_name", "")
            info.update(latest=tag.lstrip("v"), url=rel.get("html_url", ""),
                        notes=((rel.get("body") or "").strip() or _changelog_notes(repo, tag))[:6000])
            ext = ".ipk" if _pkg_tool() == "opkg" else ".apk"
            for a in rel.get("assets", []):
                if a.get("name", "").startswith("luci-app-modem-monitor") and a["name"].endswith(ext):
                    info["asset"] = {"name": a["name"], "url": a.get("browser_download_url", ""),
                                     "size": a.get("size", 0), "digest": a.get("digest") or ""}
                    break
            info["newer"] = _vt(info["latest"]) > _vt(VERSION)
            if info["newer"]:
                # notes for every release between the installed version and the latest,
                # newest first, so skipping versions doesn't lose context
                try:
                    allrel = json.loads(_https_get("https://api.github.com/repos/%s/releases?per_page=50" % repo).decode())
                    between = [r for r in allrel if not r.get("draft") and not r.get("prerelease")
                               and _vt(VERSION) < _vt(r.get("tag_name", "").lstrip("v")) <= _vt(info["latest"])]
                    between.sort(key=lambda r: _vt(r.get("tag_name", "").lstrip("v")), reverse=True)
                    if len(between) > 1:
                        info["releases"] = [r.get("tag_name", "") for r in between]
                        parts, used = [], 0
                        for r in between:
                            body = ((r.get("body") or "").strip()
                                    or _changelog_notes(repo, r.get("tag_name", "")) or "(no notes)")
                            chunk = "## %s\n%s" % (r.get("tag_name", ""), body)
                            if used + len(chunk) > 14000:
                                parts.append("## Older releases\nSee %s/releases" % ("https://github.com/" + repo))
                                break
                            parts.append(chunk)
                            used += len(chunk)
                        info["notes"] = "\n\n".join(parts)
                except Exception as e:
                    log("could not list releases for combined notes: %s" % e)
            if info["newer"] and not info["asset"]:
                info["error"] = "release %s has no %s file" % (tag, ext)
        except urllib.error.HTTPError as e:
            info["error"] = "GitHub answered HTTP %d" % e.code + (" (no releases yet?)" if e.code == 404 else "")
        except Exception as e:
            info["error"] = "could not reach GitHub: %s" % (getattr(e, "reason", None) or e)
    try:
        tmp = UPDATE_CACHE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(info, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, UPDATE_CACHE)
    except OSError:
        pass
    if info["newer"]:
        log("update available: %s (installed %s)" % (info["latest"], VERSION))
    return info


APK_KEY = "/etc/apk/keys/luci-app-modem-monitor.pem"


def update_install(cfg):
    info = update_check(cfg, force=True)
    if info["error"]:
        raise ModemError(info["error"])
    if not info["newer"]:
        return "Already up to date (%s)." % VERSION
    tool = _pkg_tool()
    if not tool:
        raise ModemError("neither apk nor opkg found")
    a = info["asset"]
    name = os.path.basename(a["name"])
    if not re.match(r"^luci-app-modem-monitor[\w.+-]*\.(apk|ipk)$", name):
        raise ModemError("unexpected file name %r" % name)
    if not a["url"].startswith("https://"):
        raise ModemError("refusing non-HTTPS download")
    data = _https_get(a["url"], timeout=60, accept="application/octet-stream")
    if a.get("size") and len(data) != int(a["size"]):
        raise ModemError("download size %d does not match the release (%s)" % (len(data), a["size"]))
    digest = a.get("digest", "")
    if digest.startswith("sha256:"):
        got = hashlib.sha256(data).hexdigest()
        if got != digest.split(":", 1)[1].lower():
            raise ModemError("SHA-256 mismatch: download is not the file GitHub published")
        check = "SHA-256 verified"
    else:
        check = "size verified (no checksum published)"
    os.makedirs(UPDATE_DIR, exist_ok=True)
    path = os.path.join(UPDATE_DIR, name)
    with open(path, "wb") as f:
        f.write(data)
    # Once a signed release is installed, its public key is in /etc/apk/keys and
    # every later update must carry a valid signature from the same key.
    if tool == "apk":
        trust = "" if os.path.exists(APK_KEY) else "--allow-untrusted "
        check += "; package signature required" if not trust else "; unsigned install (first signed release)"
        cmd = "apk add %s'%s'" % (trust, path)
    else:
        cmd = "opkg install '%s'" % path
    # Run detached: the upgrade restarts this service and reloads rpcd, which
    # would cut off a LuCI request waiting on it. LuCI polls update-status.
    script = ("sleep 2; echo \"$(date '+%%F %%T') installing %s\"; %s; rc=$?; "
              "rm -f /tmp/luci-indexcache* /tmp/modem-monitor-update.json; rm -rf /tmp/luci-modulecache; "
              "echo \"exit=$rc\"") % (name, cmd)
    with open(UPDATE_LOG, "w") as lf:
        lf.write("%s downloaded %s (%s)\n" % (time.strftime("%F %T"), name, check))
    lf = open(UPDATE_LOG, "a")
    subprocess.Popen(["/bin/sh", "-c", script], stdout=lf, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    return "Installing %s (%s); this takes about a minute." % (info["latest"], check)


def update_status():
    try:
        with open(UPDATE_LOG) as f:
            txt = f.read()
    except OSError:
        return {"state": "idle", "log": ""}
    m = re.search(r"^exit=(\d+)\s*$", txt, re.M)
    return {"state": "done" if m else "running", "ok": bool(m and m.group(1) == "0"),
            "log": txt[-4000:]}


# --------------------------------------------------------------------------
# Export: one zip with all data + diagnostics
# --------------------------------------------------------------------------

MAC_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def _private_ip(ip):
    try:
        a, b = (int(x) for x in ip.split(".")[:2])
    except ValueError:
        return True
    return a in (0, 10, 127) or (a == 192 and b == 168) or (a == 172 and 16 <= b <= 31) or (a == 169 and b == 254)


def redact(text):
    text = MAC_RE.sub("xx:xx:xx:xx:xx:xx", text)
    return IP_RE.sub(lambda m: m.group(0) if _private_ip(m.group(0)) else "x.x.x.x", text)


def _run(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout + r.stderr).rstrip()
    except (OSError, subprocess.SubprocessError) as e:
        return "(unavailable: %s)" % e


def system_report(cfg):
    dev = wan_device(cfg) or "?"
    st = load_state(cfg)
    safe_state = {k: v for k, v in st.items() if k not in ("uid", "private_key", "seen_events")}
    safe_state["seen_events_count"] = len(st.get("seen_events", []))
    uci = "\n".join(re.sub(r"(\.password=).*", r"\1'(removed)'", l)
                    for l in _run(["uci", "-q", "show", "modem_monitor"]).splitlines())
    logs = _run(["logread", "-e", "modem-monitor"]).splitlines()[-300:]
    nics = sorted(n for n in os.listdir("/sys/class/net") if n.startswith("eth")) if os.path.isdir("/sys/class/net") else []
    # IRQ affinity for each NIC's interrupts
    irq = []
    for line in _read("/proc/interrupts").splitlines():
        m = re.match(r"\s*(\d+):", line)
        if m and any(re.search(r"\b%s\b" % re.escape(n), line) for n in nics):
            n = m.group(1)
            irq.append("IRQ %s  smp_affinity=%s  list=%s  | %s" % (
                n, _read("/proc/irq/%s/smp_affinity" % n), _read("/proc/irq/%s/smp_affinity_list" % n),
                " ".join(line.split()[-3:])))
    rps = ["%s: %s" % (q, _read(q)) for n in nics
           for q in sorted(glob.glob("/sys/class/net/%s/queues/rx-*/rps_cpus" % n))]
    sysctl = ["%s = %s" % (k, _read("/proc/sys/net/core/" + k))
              for k in ("netdev_budget", "netdev_budget_usecs", "netdev_max_backlog", "rps_sock_flow_entries")]
    missed = []
    for n in nics:
        for line in _run(["ethtool", "-S", n]).splitlines():
            if "missed" in line or "drop" in line:
                missed.append("%s %s" % (n, line.strip()))
    # Modem access + DDNS conflict check (an alias on the WAN device can be
    # picked up by ddns-scripts using ip_source=interface)
    mode = cfg.get("modem_route") or ("off" if cfg.get("add_modem_route") == "0" else "host")
    ddns = _run(["uci", "-q", "show", "ddns"])
    warn = []
    secs = {}
    for line in ddns.splitlines():
        m = re.match(r"ddns\.([^.=]+)\.(\w+)='?([^']*)'?$", line)
        if m:
            secs.setdefault(m.group(1), {})[m.group(2)] = m.group(3)
    alias_present = cfg.get("modem_alias_ip", "192.168.100.10") in _run(["ip", "-4", "addr", "show", "dev", dev])
    for name, o in secs.items():
        if o.get("ip_source") == "interface" and o.get("ip_interface") == dev and o.get("enabled", "1") != "0":
            warn.append("WARNING: ddns section '%s' uses ip_source=interface on %s%s" % (
                name, dev, "; the modem alias address is present there and can be picked up as the WAN IP"
                if alias_present else " (no modem alias present now, so no conflict)"))
    access = "\n".join(["mode: %s" % mode, "ip route get %s: %s" % (cfg["host"], _run(["ip", "route", "get", cfg["host"]])),
                        _run(["ip", "-4", "addr", "show", "dev", dev])] + (warn or ["DDNS check: no conflict found"]))
    mi = st.get("modem_info", {})
    parts = [
        ("Generated", time.strftime("%Y-%m-%d %H:%M:%S %Z")),
        ("modem-monitor version", VERSION),
        ("ISP / report note", "%s / %s" % (cfg.get("isp_name") or "(not set)", cfg.get("report_note") or "(not set)")),
        ("OpenWrt release", _read("/etc/openwrt_release")),
        ("Uptime", _run(["uptime"])),
        ("Settings (uci, password removed)", uci),
        ("Monitor state (session keys removed)", json.dumps(safe_state, indent=1, sort_keys=True)),
        ("Modem clock", "displays %s (offset %+d s vs router)" % (
            "local time" if not st.get("clock_offset") else "UTC or another zone", st.get("clock_offset") or 0)),
        ("Modem", "model %s, firmware %s, hardware %s (read %s)" % (
            mi.get("model", "?"), mi.get("firmware", "?"), mi.get("hardware", "?"), _fmt(mi["ts"]) if mi.get("ts") else "never")),
        ("WAN device", dev),
        ("Modem access and DDNS check", access),
        ("ip -s link show " + dev, _run(["ip", "-s", "link", "show", "dev", dev])),
        ("ethtool " + dev, _run(["ethtool", dev])),
        ("ethtool -S " + dev, _run(["ethtool", "-S", dev])),
        ("NIC IRQ affinity (/proc/irq/*/smp_affinity)", "\n".join(irq) or "(none found)"),
        ("RPS (rps_cpus)", "\n".join(rps) or "(none found)"),
        ("net.core sysctls", "\n".join(sysctl)),
        ("NIC missed/drop counters (ethtool -S, all eth*)", "\n".join(missed) or "(none)"),
        ("Data directory", _run(["ls", "-l", cfg["data_dir"]])),
        ("Disk space", _run(["df", "-h", cfg["data_dir"]])),
        ("logread -e modem-monitor (last 300 lines)", "\n".join(logs)),
    ]
    return "".join("==== %s ====\n%s\n\n" % (h, b) for h, b in parts)


def export(cfg, full=False):
    web = cfg["web_dir"]
    os.makedirs(web, exist_ok=True)
    for old in glob.glob(os.path.join(web, "modem-monitor-export-*.zip")):
        os.remove(old)
    name = "modem-monitor-export-%s.zip" % time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(web, name)
    tmp = path + ".tmp"
    try:
        import zlib  # noqa: F401
        comp = zipfile.ZIP_DEFLATED
    except ImportError:
        comp = zipfile.ZIP_STORED
    clean = (lambda t: t) if full else redact
    files = sorted(glob.glob(os.path.join(cfg["data_dir"], "*.csv")) + glob.glob(os.path.join(cfg["data_dir"], "*.csv.gz"))
                   + glob.glob(os.path.join(cfg["data_dir"], "traces-*.log*")))
    with zipfile.ZipFile(tmp, "w", comp) as z:
        for p in files:
            n = os.path.basename(p)
            if n == "events.csv" or ".log" in n:
                with _topen(p) as f:
                    z.writestr("data/" + n.replace(".gz", ""), clean(f.read()))
            else:
                z.write(p, "data/" + n)
        rep = os.path.join(web, "index.html")
        if os.path.exists(rep):
            with open(rep, encoding="utf-8", errors="replace") as f:
                z.writestr("report.html", clean(f.read()))
        lat = os.path.join(web, "latest.json")
        if os.path.exists(lat):
            z.write(lat, "latest.json")
        z.writestr("system.txt", clean(system_report(cfg)))
        z.writestr("README.txt",
                   "Cable modem monitor export (modem-monitor %s), %s\n\n"
                   "data/summary-YYYY-MM.csv   one row per sample: levels, error counts, ping\n"
                   "data/channels-YYYY-MM.csv  per-channel power/SNR/error counters\n"
                   "data/events.csv            modem event log entries\n"
                   "data/link-YYYY-MM.csv      router-to-modem Ethernet counters\n"
                   "report.html                the signal report (open in a browser)\n"
                   "system.txt                 versions, settings, NIC counters, monitor log\n\n"
                   "%s\n" % (VERSION, time.strftime("%Y-%m-%d %H:%M:%S"),
                             "Addresses are NOT masked (--full)." if full else
                             "MAC addresses and public IP addresses are masked; the files on the router are unchanged."))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return path


# --------------------------------------------------------------------------
# Test command (used by the LuCI "Test connection" button)
# --------------------------------------------------------------------------

def test(cfg, raw=False):
    st = load_state(cfg) if os.path.isdir(cfg["data_dir"]) else {}
    st.pop("login_backoff_until", None)  # manual test always tries
    st.pop("uid", None)
    st.pop("html_token", None)
    if (cfg.get("modem_type") or "auto") == "auto":
        st.pop("driver", None)  # detect again
    print("Modem: %s  user: %s  type setting: %s" % (cfg["host"], cfg["username"], cfg.get("modem_type") or "auto"))
    m = make_driver(cfg, st)
    print("Driver: %s" % m.label)
    try:
        if isinstance(m, S33):
            m.login()
            print("Login OK (%s, HMAC-%s)" % (st["scheme"].upper(), st["algo"].upper()))
        S = m.status()
    except ModemError as e:
        print("FAILED: %s" % e)
        if os.path.isdir(cfg["data_dir"]):
            save_state(cfg, st)
        return 1
    try:
        for k, v in m.info().items():
            if v:
                print("%s: %s" % (k.capitalize(), v))
    except ModemError as e:
        print("Model info: unavailable (%s)" % e)
    ds, us, up = S["ds"], S["us"], S["uptime"]
    print("Uptime: %s" % (str(timedelta(seconds=up)) if up is not None else "unknown"))
    print("\nDownstream: %d channels" % len(ds))
    for c in ds:
        print("  ch %-3s %-8s %-9s %8s MHz  power %6s dBmV  SNR %5s dB  corr %s  uncorr %s"
              % (c["ch"], c["lock"], c["mod"], c["freq"], c["power"], c["snr"], c["corr"], c["uncorr"]))
    print("\nUpstream: %d channels" % len(us))
    for c in us:
        print("  ch %-3s %-8s %-9s %8s MHz  power %6s dBmV" % (c["ch"], c["lock"], c["mod"], c["freq"], c["power"]))
    try:
        evs = m.events()
        print("\nEvent log: %d entries (last 8 shown)" % len(evs))
        for e in evs[-8:]:
            print("  %s %s [%s] %s" % (e["date"], e["time"], classify(e["msg"]), e["msg"]))
    except ModemError as e:
        print("\nEvent log: unavailable (%s)" % e)
    print("\nReboot from the router: %s" % ("supported" if getattr(m, "can_reboot", False) else "not supported for this model"))
    if raw:
        print("\n--- raw ---")
        if isinstance(m, S33):
            print(json.dumps(m.call(["GetCustomerStatusDownstreamChannelInfo", "GetCustomerStatusUpstreamChannelInfo",
                                     "GetCustomerStatusConnectionInfo", "GetCustomerStatusSoftware"]), indent=1)[:20000])
            print(json.dumps(m.call(["GetCustomerStatusLog"]), indent=1)[:20000])
        else:
            print(json.dumps(S, indent=1, default=str)[:20000])
    if os.path.isdir(cfg["data_dir"]):
        save_state(cfg, st)
    return 0

# --------------------------------------------------------------------------

def set_cpu(cfg):
    """Low priority (and optionally fixed cores) for the monitor and everything
    it starts (pings, MTR, speed tests), so it never competes with routing."""
    msg = []
    try:
        n = max(0, min(19, int(fnum(cfg, "nice"))))
        if n > os.nice(0):
            os.nice(n - os.nice(0))
        if os.nice(0):
            msg.append("nice %d" % os.nice(0))
    except (OSError, ValueError) as e:
        log("could not lower priority: %s" % e)
    want = (cfg.get("cpu_affinity") or "").replace(",", " ").split()
    if want and hasattr(os, "sched_setaffinity"):
        try:
            cpus = {int(c) for c in want} & set(range(os.cpu_count() or 1))
            if cpus:
                os.sched_setaffinity(0, cpus)
                msg.append("cores %s" % ",".join(str(c) for c in sorted(cpus)))
            else:
                log("cpu_affinity %r matches no core on this router (cores 0-%d)" % (cfg["cpu_affinity"], (os.cpu_count() or 1) - 1))
        except (OSError, ValueError) as e:
            log("could not set cpu_affinity %r: %s" % (cfg.get("cpu_affinity"), e))
    return ", ".join(msg)


def report_every(cfg):
    """Seconds between report rebuilds; 0 (or anything at or below the sample
    interval) means after every sample."""
    interval = max(60, int(fnum(cfg, "interval")))
    rep = int(fnum(cfg, "report_interval"))
    return interval if rep <= interval else rep


def build_report_lite(cfg):
    """Builds the report in a separate process so its memory is returned when it
    finishes (lite profile). Falls back to building here if that fails to start."""
    try:
        r = subprocess.run([sys.executable, os.path.abspath(__file__), "report"],
                           capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        log("report helper failed to run (%r); building in the service" % e)
        return build_report(cfg)
    if r.returncode != 0:
        raise ModemError("report helper exited %d: %s" % (r.returncode, (r.stderr or "").strip()[-300:]))
    return r.stdout.strip()


def daemon(cfg):
    global ROWCACHE
    cpu = set_cpu(cfg)
    interval = max(60, int(fnum(cfg, "interval")))
    rep_every = report_every(cfg)
    prof, detected, res = resource_profile(cfg)
    if prof == "full":
        ROWCACHE = {}
    log("started v%s, polling %s every %ds%s; %s resource profile (%s; %d MB RAM, %d cores)"
        % (VERSION, cfg["host"], interval, (" (%s)" % cpu) if cpu else "", prof,
           "detected" if prof == detected and (cfg.get("resource_profile") or "auto") == "auto" else "set in Settings",
           res["ram_mb"], res["cpus"]))
    last_rep = 0
    last_prune = 0
    last_upd = time.time() - 6 * 3600 + 600  # first check ~10 min after start
    global PROBER
    if cfg.get("hires_ping", "0") == "1":
        st = load_state(cfg)
        PROBER = Prober(probe_target(cfg, st)).start()
        save_state(cfg, st)
    if cfg.get("game_ping", "0") == "1":
        st = load_state(cfg)
        try:
            game_start(cfg, st)
        except Exception as e:
            log("game ping error: %r" % e)
        save_state(cfg, st)
    while True:
        t0 = time.time()
        try:
            poll(cfg)
        except Exception as e:  # never die; procd would respawn anyway
            log("poll error: %r" % e)
        for fn in (digest_due, backup_due, speed_due):
            try:
                st = load_state(cfg)
                before = json.dumps(st, sort_keys=True)
                fn(cfg, st, time.time())
                if json.dumps(st, sort_keys=True) != before:
                    fresh = load_state(cfg)  # keep anything poll() saved meanwhile
                    fresh.update({k: v for k, v in st.items() if k.startswith(("digest", "backup", "speed"))})
                    save_state(cfg, fresh)
            except Exception as e:
                log("%s error: %r" % (fn.__name__, e))
        # Measured from the start of each cycle, with a little slack, so a report
        # interval equal to the sample interval rebuilds after every sample (it
        # used to slip to every other one by the few seconds a cycle takes).
        if t0 - last_rep >= rep_every - min(30, interval / 2):
            try:
                if prof == "full":
                    build_report(cfg)
                else:
                    build_report_lite(cfg)
            except Exception as e:
                log("report error: %r" % e)
            last_rep = t0
        if cfg.get("update_check", "1") == "1" and time.time() - last_upd >= 6 * 3600:
            try:
                update_check(cfg)
            except Exception as e:
                log("update check error: %r" % e)
            last_upd = time.time()
        if time.time() - last_prune >= 86400:
            try:
                prune(cfg)
                compress_old(cfg)
            except OSError:
                pass
            last_prune = time.time()
        time.sleep(max(5, interval - (time.time() - t0)))


def main():
    # LuCI buttons run us via rpcd, which uses umask 077. uhttpd refuses to
    # serve files that aren't world-readable, so force sane permissions.
    os.umask(0o022)
    args = sys.argv[1:]
    cmd = args[0] if args else "help"
    cfg = load_config()
    if cmd in ("poll", "daemon", "report"):
        os.makedirs(cfg["data_dir"], exist_ok=True)
        os.makedirs(cfg["web_dir"], exist_ok=True)
    if cmd == "daemon":
        daemon(cfg)
    elif cmd == "poll":
        r = poll(cfg)
        print("ok" if r["ok"] else "modem error: %s" % r["error"])
        build_report(cfg)
    elif cmd == "report":
        print(build_report(cfg))
    elif cmd in ("mark", "maint-list", "maint-edit", "maint-del", "maint-confirm", "maint-import"):
        os.makedirs(cfg["data_dir"], exist_ok=True)
        os.makedirs(cfg["web_dir"], exist_ok=True)
        try:
            maint_cli(cfg, cmd, args[1:])
        except (ValueError, OSError, KeyError) as e:
            print("error: %s" % e)
            sys.exit(2)
    elif cmd == "update-check":
        info = update_check(cfg, force="--cached" not in args, cached="--cached" in args)
        if "--json" in args:
            print(json.dumps(info))
        elif info["error"]:
            print("error: %s" % info["error"])
            sys.exit(1)
        else:
            print("installed %s, latest %s: %s" % (VERSION, info["latest"] or "?",
                  "update available (%s)" % info["url"] if info["newer"] else "up to date"))
    elif cmd == "update-install":
        try:
            print(update_install(cfg))
        except (ModemError, OSError, urllib.error.URLError) as e:
            print("error: %s" % e)
            sys.exit(1)
    elif cmd == "update-status":
        print(json.dumps(update_status()))
    elif cmd == "reboot-modem":
        pos, kv, bools = _opts(args[1:])
        try:
            print(reboot_modem(cfg, kv.get("note") or " ".join(pos), "force" in bools))
            build_report(cfg)
        except ModemError as e:
            print("error: %s" % e)
            sys.exit(1)
    elif cmd == "summary":
        pos, kv, bools = _opts(args[1:], ("--from", "--to"))
        today = time.strftime("%Y-%m-%d")
        d_to = kv.get("to") or today
        d_from = kv.get("from") or time.strftime("%Y-%m-%d", time.localtime(time.time() - 29 * 86400))
        try:
            print(complaint_summary(cfg, d_from, d_to, exclude_work="all" not in bools))
        except ValueError as e:
            print("error: dates must be YYYY-MM-DD (%s)" % e)
            sys.exit(2)
    elif cmd == "alert-test":
        res = alert_test(cfg)
        if "--json" in args:
            print(json.dumps([{"channel": c, "ok": ok, "detail": d} for c, ok, d in res]))
        else:
            for c, ok, d in res:
                print("%-9s %s  %s" % (c, "OK  " if ok else "FAIL", d))
        sys.exit(0 if any(ok for _, ok, _ in res) else 1)
    elif cmd == "export":
        p = export(cfg, "--full" in args)
        print("%s (%d KB)" % (os.path.basename(p), round(os.path.getsize(p) / 1024)))
        print(p)
    elif cmd == "test":
        sys.exit(test(cfg, "--raw" in args))
    elif cmd == "sdr-pops":
        if "--appid" in args and args.index("--appid") + 1 < len(args):
            cfg["game_ping_appid"] = args[args.index("--appid") + 1]
        d = sdr_config(cfg, refresh="--refresh" in args)
        pops = {k: v for k, v in (d.get("pops") or {}).items() if v.get("relays")}
        if "--json" in args:
            print(json.dumps(pops))
        else:
            try:
                for k in sorted(pops, key=lambda k: pops[k].get("desc") or k):
                    print("%-6s %-40s %s" % (k, pops[k].get("desc", ""), " ".join(pops[k]["relays"])))
            except BrokenPipeError:
                pass
    elif cmd == "outage-providers":
        print(json.dumps(outage_providers()))
    elif cmd == "outage-check":
        # --provider/--zip/--address/--url/--phrase override the saved settings (Settings'
        # "Look up now" tests what is typed before it is saved)
        for opt, key in (("--provider", "outage_provider"), ("--zip", "outage_zip"), ("--address", "outage_address"),
                         ("--url", "outage_url"), ("--phrase", "outage_phrase")):
            if opt in args and args.index(opt) + 1 < len(args):
                cfg[key] = args[args.index(opt) + 1]
        try:
            rows = outage_map_check(cfg, save="--save" in args)
        except ModemError as e:
            rows = [{"error": str(e), "zip": "", "city": "", "listed": "", "reason": "", "declared": "", "etr": ""}]
        if "--json" in args:
            print(json.dumps(rows))
        else:
            for r in rows:
                print(r["error"] and "error: " + r["error"] or "%s %s: %s" % (
                    r["zip"], r["city"], ("outage listed: %s (declared %s, estimated restoration %s)" % (
                        r["reason"], fmt_ts(r["declared"]), fmt_ts(r["etr"]))) if r["listed"] == 1 else "no outage listed"))
    elif cmd == "resources":
        prof, detected, res = resource_profile(cfg)
        out = dict(res, profile=prof, detected=detected, setting=cfg.get("resource_profile") or "auto",
                   full_min_ram_mb=FULL_MIN_RAM_MB, langs=sorted(i18n_langs()), lang=_I18N["lang"])
        print(json.dumps(out) if "--json" in args else
              "%s profile (%s); %d MB RAM, %d cores" % (prof, "auto-detected" if out["setting"] == "auto" else "set in Settings",
                                                         res["ram_mb"], res["cpus"]))
    elif cmd == "trace":
        if "--status" in args:
            st_ = trace_status()
            print(json.dumps(st_) if "--json" in args else
                  "path traces use: %s%s" % (st_["using"] or "nothing (install mtr-json)",
                                             (" (%s)" % st_["mtr_pkg"]) if st_["mtr_pkg"] else ""))
        else:
            set_cpu(cfg)
            try:
                r = trace_now(cfg)
            except ModemError as e:
                print(json.dumps({"error": str(e)}) if "--json" in args else "error: %s" % e)
                sys.exit(1)
            if "--json" in args:
                print(json.dumps(r))
            else:
                print(r["what"])
                if r["hops"]:
                    print("%4s  %-40s %7s %5s %8s %8s" % ("hop", "host", "loss", "sent", "avg ms", "worst"))
                    for h in r["hops"]:
                        print("%4d  %-40s %6.1f%% %5d %8s %8s" % (h["hop"], h["host"][:40], h["loss"], h["sent"], h["avg"], h["worst"]))
                    print("loss starts at hop %d (%s)" % (r["start"]["hop"], r["start"]["host"]) if r["start"] else
                          "no loss reached the destination")
                else:
                    print(r["out"])
    elif cmd == "weather":
        st = load_state(cfg)
        info = {"configured": bool((cfg.get("weather_lat") or "").strip() and (cfg.get("weather_lon") or "").strip()),
                "unit": "F" if (cfg.get("weather_unit") or "C").upper().startswith("F") else "C",
                "lat": cfg.get("weather_lat", ""), "lon": cfg.get("weather_lon", "")}
        if info["configured"] and "--fetch" in args:
            weather_now(cfg, st, time.time(), force=True)
            if os.path.isdir(cfg["data_dir"]):
                fresh = load_state(cfg)
                fresh["weather"] = st.get("weather")
                save_state(cfg, fresh)
        w = st.get("weather") or {}
        info.update(temp=w.get("temp"), precip=w.get("precip"), ts=w.get("ts"), obs=w.get("obs", ""),
                    error=w.get("error", "") if w.get("fail", 0) > w.get("ts", 0) else "",
                    gateway=isp_gateway(cfg) if "--net" in args else None, probe=st.get("probe"))
        if "--json" in args:
            print(json.dumps(info))
        elif not info["configured"]:
            print("weather: no location set (weather_lat / weather_lon)")
        else:
            print("%s\u00b0%s, precipitation %s %s, fetched %s%s" % (
                info["temp"], info["unit"], info["precip"], "in" if info["unit"] == "F" else "mm",
                time.strftime("%Y-%m-%d %H:%M", time.localtime(info["ts"])) if info["ts"] else "never",
                ("  (last attempt failed: %s)" % info["error"]) if info["error"] else ""))
    elif cmd == "credit":
        pos, kv, bools = _opts(args[1:], ("--month",))
        ym = kv.get("month") or time.strftime("%Y-%m")
        if not re.match(r"^\d{4}-\d{2}$", ym):
            print("error: --month YYYY-MM")
            sys.exit(2)
        if "json" in bools:
            print(json.dumps(outage_month(cfg, ym)))
        else:
            print(credit_letter(cfg, ym))
    elif cmd == "backup":
        st = load_state(cfg)
        try:
            msg = run_backup(cfg, st)
            st["backup_last"] = {"ts": int(time.time()), "ok": True, "msg": msg}
            print(msg)
        except ModemError as e:
            st["backup_last"] = {"ts": int(time.time()), "ok": False, "msg": str(e)}
            print("error: %s" % e)
            save_state(cfg, st)
            sys.exit(1)
        save_state(cfg, st)
    elif cmd == "speedtest" and "--last" in args:
        rows = speed_rows(cfg, 0)[-5:]
        st = load_state(cfg)
        nxt = None
        if cfg.get("speedtest_enabled", "0") == "1":
            lt = time.localtime()
            h, m = int(fnum(cfg, "speedtest_hour")), st.get("speed_min", 0)
            t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1))
            if st.get("speed_day") == time.strftime("%Y-%m-%d", lt) or t <= time.time():
                t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, h, m, 0, 0, 0, -1))
            nxt = int(t)
        running = os.path.exists(SPEED_LOCK) and time.time() - os.path.getmtime(SPEED_LOCK) < 300
        print(json.dumps({"rows": [{k: r.get(k, "") for k in SPEED_COLS} for r in reversed(rows)],
                          "next": nxt, "running": running}))
    elif cmd == "speedtest":
        set_cpu(cfg)
        if "--background" in args:
            subprocess.Popen([sys.executable, os.path.abspath(__file__), "speedtest"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            print("speed test started; results appear on the report in about %d seconds" % (2 * int(fnum(cfg, "speedtest_seconds")) + 10))
        else:
            os.makedirs(cfg["data_dir"], exist_ok=True)
            r = speed_test(cfg)
            print(json.dumps(r) if "--json" in args else
                  "download %s Mb/s, upload %s Mb/s, latency %s ms idle / %s ms under load%s" % (
                      r.get("down_mbps", "?"), r.get("up_mbps", "?"), r.get("idle_ms", "?"), r.get("loaded_ms", "?"),
                      ("  error: " + r["error"]) if r.get("error") else ""))
            try:
                build_report(cfg)
            except Exception:
                pass
    elif cmd == "digest":
        pos, kv, bools = _opts(args[1:], ("--day",))
        day, text = day_digest(cfg, kv.get("day"))
        print("%s: %s" % (day, text))
        if "send" in bools:
            for c, ok, d in send_alert(cfg, "Modem report for %s" % day, text, 2, "digest"):
                print("%-9s %s  %s" % (c, "OK  " if ok else "FAIL", d))
    elif cmd == "compress":
        print("compressed %d file(s)" % compress_old(dict(cfg, compress_old="1")))
    elif cmd in ("version", "--version"):
        print(VERSION)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
