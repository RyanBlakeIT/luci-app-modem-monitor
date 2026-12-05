"""Outage-map modules: every installed module has valid metadata and parses the
answers its ISP gives (canned responses, no network)."""
import importlib.util, os, sys
from importlib.machinery import SourceFileLoader

here = os.path.dirname(os.path.abspath(__file__))
os.environ["MODEM_MONITOR_OUTAGE_DIR"] = os.path.join(here, "..", "root", "usr", "share", "modem-monitor", "outage")
ld = SourceFileLoader("mm", os.path.join(here, "..", "root", "usr", "bin", "modem-monitor"))
sp = importlib.util.spec_from_loader("mm", ld)
m = importlib.util.module_from_spec(sp)
ld.exec_module(m)

prov = m.outage_providers()
assert {"breezeline", "att", "xfinity", "cox", "custom"} <= set(prov), prov
for pid, meta in prov.items():
    assert meta["needs"] in ("zip", "address", "url"), (pid, meta)
    assert callable(m.outage_module(pid)["lookup"]), pid


class H(dict):
    def get(self, k, d=None):
        return dict.get(self, k.lower(), d)


def fake(answers):
    def http(url, body=None, headers=None, jar=None, method=None, timeout=20):
        for key, (d, h) in answers.items():
            if key in url + (str(body) if body else ""):
                return d, H(h)
        raise AssertionError("unexpected request " + url)
    return http


def run(pid, ctx, answers):
    mod = m.outage_module(pid)
    mod["http"] = fake(answers)
    return mod["lookup"](ctx)


r = run("breezeline", {"zips": ["11111"]}, {
    "pingSync": ({"data": {"pingSync": "x"}}, {"x-csrf-token": "t1"}),
    "getOutageGroupByZip": ({"data": {"getOutageGroupByZip": {"geometryCollection": {"city": "TOWN, VA"},
                             "outageDetails": [{"reason": "Service Interruption", "declaredAt": "2026-12-05T22:08:40",
                                                "etr": "2026-12-06T02:30:00Z"}]}}}, {})})
assert r[0]["city"] == "TOWN, VA" and r[0]["outages"][0]["declared"] == 1796508520, r

r = run("att", {"zips": ["22222", "33333"]}, {
    "22222": ({"zipcodeOutage": {"activeIncidentList": [{"incidentId": "123"}]}}, {}),
    "33333": ({"zipcodeOutage": {}}, {})})
assert len(r[0]["outages"]) == 1 and "123" in r[0]["outages"][0]["reason"] and r[1]["outages"] == [], r

r = run("xfinity", {"zips": [], "address": "1 Main St, Town, ST 44444"}, {
    "session": ({}, {"x-outagedataservice-token": "tok"}),
    "outagedata/v3": ({"serviceAddress": {"address": {"zipcode": "44444"}}, "serviceOutages": [
        {"zip": "44444", "summary": {"outageType": "Outage", "customerFacingText": "Network Damage", "serviceName": ["Internet"],
                                     "minCount": 3, "maxCount": 100, "etr": "2026-12-05T23:35:00", "earliestImpactStart": 1796477209}},
        {"zip": "55555", "summary": {"outageType": "Outage"}},
        {"zip": "44444", "summary": {"outageType": None, "maxCount": 0}}]}, {})})
assert len(r) == 1 and len(r[0]["outages"]) == 1 and "Network Damage" in r[0]["outages"][0]["reason"], r
r = run("cox", {"zips": [], "address": "1 Main St Apt 2, Town, AZ 85000"}, {
    "fetch-outage-for-address": ({"success": True, "activeAddress": True, "outageFound": True,
                                  "message": "<b>We're aware of an outage</b> in your area.<br/>"}, {})})
assert r[0]["zip"] == "85000" and "aware of an outage" in r[0]["outages"][0]["reason"], r
r = run("cox", {"zips": [], "address": "1 Main St, Town, AZ 85000"}, {
    "fetch-outage-for-address": ({"success": True, "activeAddress": True, "outageFound": False, "message": "No outage"}, {})})
assert r[0]["outages"] == [], r
for page, n in (("<html><body><h1>All Systems Operational</h1></body></html>", 0), ("<p>Partial outage in the east</p>", 1)):
    r = run("custom", {"zips": [], "url": "https://status.example.net/", "phrase": "all systems operational"},
            {"status.example.net": (page, {})})
    assert len(r[0]["outages"]) == n, (page, r)
print("outage maps: ok (%s)" % ", ".join(sorted(prov)))
