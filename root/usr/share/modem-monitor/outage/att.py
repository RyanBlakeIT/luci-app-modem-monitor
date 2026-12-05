# AT&T internet (fiber / U-verse / DSL) outage check by ZIP code, as on att.com/outages.

NAME = "AT&T"
NEEDS = "zip"
EXPERIMENTAL = False

API = "https://www.att.com/msapi/outage/v1/internet/zip"


def lookup(ctx):
    out = []
    for z in ctx["zips"]:
        d, _h = http(API, {"zipCode": z}, {"Origin": "https://www.att.com", "Referer": "https://www.att.com/outages/"})
        if not isinstance(d, dict) or "zipcodeOutage" not in d:
            raise ModemError("outage map: unexpected answer")
        inc = (d.get("zipcodeOutage") or {}).get("activeIncidentList") or []
        outs = []
        for i in inc:
            iid = i.get("incidentId") or i.get("incidentID")
            if not iid:
                continue
            what = "Internet outage (AT&T incident %s)" % iid
            if i.get("impactCategory"):
                what += ": %s" % i["impactCategory"]
            outs.append({"reason": what, "declared": None, "etr": None})
        out.append({"zip": z, "city": "", "outages": outs})
    return out
