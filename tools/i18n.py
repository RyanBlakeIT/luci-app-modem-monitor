#!/usr/bin/env python3
"""Translation tooling for luci-app-modem-monitor.

One catalog per language (po/<lang>/modem-monitor.po) covers everything the
user sees: the LuCI pages and the pages the monitor generates itself (report,
complaint summary, credit letter).

Strings are marked where they are written:
  LuCI views (JS) ........ _('text'), N_(n, 'one', 'many')
  generated pages (JS) ... _("text"), N_(n, "one", "many") inside the HTML templates
  static template HTML ... {{text}}
  Python ................. _t("text"), _nt(n, "one", "many")
  menu / ACL JSON ........ "title" and "description" values

Commands:
  tools/i18n.py scan            rewrite po/templates/modem-monitor.pot from the sources
  tools/i18n.py check           exit 1 if the .pot is out of date; report per-language coverage
  tools/i18n.py update          merge the .pot into every po/<lang>/modem-monitor.po (needs msgmerge)
  tools/i18n.py json IN.po OUT  compile one .po to the JSON table the monitor loads
"""
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POT = os.path.join(ROOT, "po", "templates", "modem-monitor.pot")

STR = r"""(?:'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*")"""
SP = r"\s*"
RE_ONE = re.compile(r"(?<![\w.$])(?:_t|_f|_)\(" + SP + "(" + STR + ")" + SP + r"[,)]")
RE_PLU_START = re.compile(r"(?<![\w.$])(?:_nt|N_|pn)\(")
RE_LIT = re.compile(r"\s*(" + STR + r")\s*$", re.S)


def plural_calls(text):
    """(pos, one, many) for each _nt(n, "one", "many") / N_(n, 'one', 'many'),
    splitting the arguments at top-level commas (the count may be any expression)."""
    for m in RE_PLU_START.finditer(text):
        i, depth, q, args, start = m.end(), 0, None, [], m.end()
        while i < len(text):
            c = text[i]
            if q:
                if c == "\\":
                    i += 1
                elif c == q:
                    q = None
            elif c in "'\"":
                q = c
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    args.append(text[start:i])
                    break
                depth -= 1
            elif c == "," and depth == 0:
                args.append(text[start:i])
                start = i + 1
            i += 1
        if len(args) == 3:
            a, b = RE_LIT.match(args[1]), RE_LIT.match(args[2])
            if a and b:
                yield m.start(), a.group(1), b.group(1)
RE_TPL = re.compile(r"\{\{(.+?)\}\}", re.S)


def unquote(lit):
    """Value of a JS/Python string literal (escapes as in JS: \\n, \\t, \\uXXXX, \\', \\", \\\\)."""
    body = lit[1:-1]
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        n = body[i + 1]
        if n == "u":
            out.append(chr(int(body[i + 2:i + 6], 16)))
            i += 6
            continue
        if n == "x":
            out.append(chr(int(body[i + 2:i + 4], 16)))
            i += 4
            continue
        out.append({"n": "\n", "t": "\t", "r": "\r", "0": "\0"}.get(n, n))
        i += 2
    return "".join(out)


def sources():
    for base, _dirs, files in os.walk(os.path.join(ROOT, "root")):
        for f in sorted(files):
            p = os.path.join(base, f)
            rel = os.path.relpath(p, ROOT)
            if f.endswith(".js") or rel == os.path.join("root", "usr", "bin", "modem-monitor"):
                yield rel, "code"
            elif f.endswith(".json") and ("menu.d" in rel or "acl.d" in rel):
                yield rel, "json"


def scan():
    """[(msgid, plural or None, [refs])] in first-seen order."""
    found, order = {}, []

    def add(msgid, plural, ref):
        if not msgid.strip():
            return
        key = (msgid, plural)
        if key not in found:
            found[key] = []
            order.append(key)
        found[key].append(ref)

    for rel, kind in sorted(sources()):
        text = open(os.path.join(ROOT, rel), encoding="utf-8").read()
        line = lambda pos: text.count("\n", 0, pos) + 1
        if kind == "json":
            def walk(o):
                if isinstance(o, dict):
                    for k, v in o.items():
                        if k in ("title", "description") and isinstance(v, str):
                            yield v
                        else:
                            yield from walk(v)
                elif isinstance(o, list):
                    for v in o:
                        yield from walk(v)
            for v in walk(json.loads(text)):
                add(v, None, rel)
            continue
        for pos, one, many in plural_calls(text):
            add(unquote(one), unquote(many), "%s:%d" % (rel, line(pos)))
        for m in RE_ONE.finditer(text):
            add(unquote(m.group(1)), None, "%s:%d" % (rel, line(m.start())))
        if rel.endswith("modem-monitor"):
            # {{...}} only in the HTML page templates (r"""<!DOCTYPE html>...""");
            # elsewhere it is other syntax, e.g. Home Assistant's {{ value_json.x }}
            for tm in re.finditer(r'r"""\s*<!DOCTYPE html>.*?"""', text, re.S):
                for m in RE_TPL.finditer(tm.group(0)):
                    add(m.group(1), None, "%s:%d" % (rel, line(tm.start() + m.start())))
    return [(k[0], k[1], found[k]) for k in order]


def po_quote(s):
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\t", "\\t")
    if "\n" in s:
        parts = s.split("\n")
        lines = [p + "\\n" for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
        return '""\n' + "\n".join('"%s"' % l for l in lines)
    return '"%s"' % s


def render_pot(entries):
    out = ['msgid ""', 'msgstr "Content-Type: text/plain; charset=UTF-8\\n"', ""]
    for msgid, plural, refs in entries:
        out.append("#: " + " ".join(sorted(set(r.split(":")[0] for r in refs))))
        if re.search(r"%(\d+\$)?[sdf]", msgid):
            out.append("#, c-format")
        out.append("msgid " + po_quote(msgid))
        if plural is None:
            out.append('msgstr ""')
        else:
            out.append("msgid_plural " + po_quote(plural))
            out.append('msgstr[0] ""')
            out.append('msgstr[1] ""')
        out.append("")
    return "\n".join(out) + "\n"


def parse_po(path):
    """{(msgid, plural): msgstr | [forms]} plus header text; fuzzy entries skipped."""
    entries, header = {}, ""
    cur, field, fuzzy = {}, None, False

    def flush():
        nonlocal cur, fuzzy, header
        if "msgid" in cur:
            if cur["msgid"] == "":
                header = cur.get("msgstr", "")
            elif not fuzzy:
                if "msgid_plural" in cur:
                    forms = [cur[k] for k in sorted(k for k in cur if k.startswith("msgstr["))]
                    entries[(cur["msgid"], cur["msgid_plural"])] = forms
                else:
                    entries[(cur["msgid"], None)] = cur.get("msgstr", "")
        cur, fuzzy = {}, False

    for raw in open(path, encoding="utf-8"):
        l = raw.strip()
        if not l:
            flush()
            field = None
            continue
        if l.startswith("#,") and "fuzzy" in l:
            fuzzy = True
            continue
        if l.startswith("#"):
            continue
        m = re.match(r"(msgid_plural|msgid|msgstr(?:\[\d+\])?|msgctxt)\s+(\".*\")$", l)
        if m:
            if m.group(1) == "msgid" and "msgid" in cur:
                flush()
            field = m.group(1)
            cur[field] = unquote(m.group(2))
        elif l.startswith('"') and field:
            cur[field] += unquote(l)
    flush()
    return entries, header


def plural_rule(header):
    m = re.search(r"Plural-Forms:\s*nplurals\s*=\s*(\d+)\s*;\s*plural\s*=\s*([^;\n]+)", header)
    return (int(m.group(1)), m.group(2).strip()) if m else (2, "(n != 1)")


def to_json(po, out):
    entries, header = parse_po(po)
    n, rule = plural_rule(header)
    table = {"": {"nplurals": n, "plural": rule}}
    for (msgid, plural), v in entries.items():
        if plural is None:
            if v:
                table[msgid] = v
        elif v and all(v):
            table[msgid] = v
    with open(out, "w", encoding="utf-8") as f:
        json.dump(table, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return len(table) - 1


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "scan"
    if cmd == "json":
        n = to_json(argv[2], argv[3])
        print("%s: %d strings" % (os.path.basename(argv[3]), n))
        return 0
    entries = scan()
    pot = render_pot(entries)
    if cmd == "scan":
        os.makedirs(os.path.dirname(POT), exist_ok=True)
        open(POT, "w", encoding="utf-8").write(pot)
        print("%s: %d strings" % (os.path.relpath(POT, ROOT), len(entries)))
        return 0
    if cmd == "update":
        for lang in sorted(os.listdir(os.path.join(ROOT, "po"))):
            po = os.path.join(ROOT, "po", lang, "modem-monitor.po")
            if lang != "templates" and os.path.exists(po):
                subprocess.check_call(["msgmerge", "-q", "-U", "--backup=none", "--no-wrap", po, POT])
                print("updated", os.path.relpath(po, ROOT))
        return 0
    if cmd == "check":
        rc = 0
        if not os.path.exists(POT) or open(POT, encoding="utf-8").read() != pot:
            print("po/templates/modem-monitor.pot is out of date: run tools/i18n.py scan")
            rc = 1
        keys = {(m, p) for m, p, _ in entries}
        for lang in sorted(os.listdir(os.path.join(ROOT, "po"))):
            po = os.path.join(ROOT, "po", lang, "modem-monitor.po")
            if lang == "templates" or not os.path.exists(po):
                continue
            tr, _h = parse_po(po)
            done = sum(1 for k in keys if tr.get(k))
            stale = len([k for k in tr if k not in keys])
            print("%-8s %d of %d strings translated (%d%%)%s" % (
                lang, done, len(keys), done * 100 // max(1, len(keys)),
                ", %d no longer used" % stale if stale else ""))
        return rc
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
