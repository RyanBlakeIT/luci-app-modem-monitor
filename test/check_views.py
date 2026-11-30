"""LuCI only honours 'require x' lines at the top of a view: its loader reads
quoted strings from the start of the file and stops at the first one that is
not 'use strict' or a require. A require placed after any code (e.g. after a
helper function containing a string) is silently ignored and the view fails
with "x is not defined". This replays that scan and checks every require
in each view is seen."""
import glob, re, sys

REQ = re.compile(r"^require[ \t]+(\S+)(?:[ \t]+as[ \t]+([a-zA-Z_]\S*))?$")


def luci_requires(src):
    found, i, off, quote, comment, prev, esc = [], 0, -1, -1, None, "", False
    while i < len(src):
        c = src[i]
        if esc:
            esc = False
        elif comment:
            if (comment == "/" and c == "\n") or (comment == "*" and prev == "*" and c == "/"):
                comment = None
        elif c in "*/" and prev == "/":
            comment = c
        elif c == "\\":
            esc = True
        elif quote != -1 and c == quote:
            s = src[off:i]
            m = REQ.match(s)
            if m:
                found.append(m.group(1))
            elif not re.match(r"^use[ \t]+strict$", s):
                break
            off, quote = -1, -1
        elif quote == -1 and c in "'\"":
            off, quote = i + 1, c
        prev = c
        i += 1
    return found


bad = 0
for f in sorted(glob.glob("root/www/luci-static/resources/view/**/*.js", recursive=True)):
    src = open(f, encoding="utf-8").read()
    declared = re.findall(r"^\s*['\"]require[ \t]+(\S+?)(?:[ \t]+as[ \t]+\S+)?['\"];?\s*$", src, re.M)
    seen = luci_requires(src)
    missing = [d for d in declared if d not in seen]
    if missing:
        bad += 1
        print("%s: LuCI would ignore 'require %s' (move it above any code)" % (f, "', '".join(missing)))
sys.exit(1 if bad else 0)
