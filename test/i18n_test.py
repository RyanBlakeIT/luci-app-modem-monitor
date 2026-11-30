"""Translation plumbing test: compiles test/i18n/test.po, builds the report and the
complaint summary in that language from the CI data, and checks the static text,
the embedded catalog and the Python-side strings. Run after the smoke test."""
import json, os, re, subprocess, sys, tempfile
import importlib.util
from importlib.machinery import SourceFileLoader

here = os.path.dirname(os.path.abspath(__file__))
root = os.path.join(here, "..")
d = tempfile.mkdtemp()
subprocess.check_call([sys.executable, os.path.join(root, "tools", "i18n.py"), "json",
                       os.path.join(here, "i18n", "test.po"), os.path.join(d, "xx.json")])
os.environ["MODEM_MONITOR_I18N_DIR"] = d
_ld = SourceFileLoader("mm", os.path.join(root, "root", "usr", "bin", "modem-monitor"))
_sp = importlib.util.spec_from_loader("mm", _ld)
m = importlib.util.module_from_spec(_sp)
_ld.exec_module(m)
cfg = m.load_config()
cfg = dict(cfg, language="xx", web_dir=os.path.join(d, "www"))
os.makedirs(cfg["web_dir"])
m.i18n_init(cfg)
assert m._t("Packet loss") == "丢包", m._t("Packet loss")
assert m._t("not translated") == "not translated"
assert m._nt(5, "%s outage, ~%s min", "%s outages, ~%s min") == "%s 次断网，约 %s 分钟"
assert m.fmt("%2$s/%1$s %d%%", "a", "b") == "b/a a%"
page = open(m.build_report(cfg)).read()
assert "时间范围" in page and "{{" not in page, "static text not translated"
blob = re.search(r"const I18=(\{.*?\})\|\|", page).group(1)
cat = json.loads(blob)
assert cat["t"].get("Packet loss") == "丢包" and "Findings" not in cat["t"], "report catalog subset wrong"
# the page script's helpers behave like the Python ones
helpers = page[page.index("const I18="):page.index("const D=")]
js = helpers + 'console.log(JSON.stringify([_("Packet loss"),_("x"),F_(N_(3,"of %d sample","of %d samples"),3),F_("%2$s-%1$s","a","b")]))'
out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout.strip()
assert json.loads(out) == ["丢包", "x", "共 3 个样本", "b-a"], out
s = m.complaint_summary(cfg, "2000-01-01", "2100-01-01")
html = open(s if isinstance(s, str) and os.path.exists(s) else os.path.join(cfg["web_dir"], "summary.html")).read()
assert "打印 / 另存为 PDF" in html, "summary static text not translated"
print("translations: ok")
