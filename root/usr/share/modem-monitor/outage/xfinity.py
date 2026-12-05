# Xfinity (Comcast) status map, looked up by service address. The map returns the
# outages Xfinity lists in and around the address's ZIP code; outages in the
# address's own ZIP code (plus any extra ZIP codes set in Settings) are recorded.

NAME = "Xfinity (Comcast)"
NEEDS = "address"
EXPERIMENTAL = False

BASE = "https://api.sc.xfinity.com"


def _local_ts(s):
    # The map gives restoration times in the area's local time, without a zone
    try:
        return int(time.mktime(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError):
        return None


def lookup(ctx):
    # The status map page first opens an anonymous session; its token is returned in
    # a response header and sent as a bearer token with the lookup.
    _d, h = http(BASE + "/outagedata/session", {}, {"Origin": "https://www.xfinity.com"}, method="POST")
    tok = h.get("x-outagedataservice-token")
    if not tok:
        raise ModemError("outage map: no session token")
    q = "&".join("%s=%s" % (k, re.sub(r"[^A-Za-z0-9._~-]", lambda m: "%%%02X" % ord(m.group(0)), v))
                 for k, v in (("includeIdealOutage", "true"), ("tokenizeDateTime", "false"),
                              ("address", ctx["address"])))
    d, _h = http(BASE + "/outagedata/v3?" + q, None, {"Authorization": "Bearer " + tok,
                                                      "Origin": "https://www.xfinity.com"})
    if not isinstance(d, dict) or not d.get("serviceAddress"):
        raise ModemError("outage map: address not found (check the service address)")
    sa = d["serviceAddress"].get("address") or {}
    home = (sa.get("zipcode") or "").strip()
    want = [home] + [z for z in ctx["zips"] if z != home]
    groups = {z: [] for z in want if z}
    for o in d.get("serviceOutages") or []:
        s = o.get("summary") or {}
        z = (o.get("zip") or "").strip()
        if z not in groups or not (s.get("outageType") or s.get("customerFacingText") or s.get("maxCount")):
            continue
        what = s.get("outageType") or "Outage"
        if s.get("customerFacingText") and s["customerFacingText"] != what:
            what += ": " + s["customerFacingText"]
        if s.get("serviceName"):
            what += " (%s)" % ", ".join(s["serviceName"])
        if s.get("maxCount"):
            what += ", %s–%s customers" % (s.get("minCount") or 1, s["maxCount"])
        groups[z].append({"reason": what, "declared": int(s["earliestImpactStart"]) if s.get("earliestImpactStart") else None,
                          "etr": _local_ts(s.get("etr"))})
    return [{"zip": z, "city": "", "outages": groups[z]} for z in groups]
