# Breezeline outage map (outage.my.breezeline.com), looked up by ZIP code.
#
# Outage-map module interface (see README "ISP outage map"):
#   NAME / NEEDS / EXPERIMENTAL header lines are read without running the file.
#   NEEDS is "zip", "address" or "url".
#   lookup(ctx) gets {"zips": [...], "address": "...", "url": "...", "phrase": "..."} and
#   returns [{"zip", "city", "outages": [{"reason", "declared", "etr"}]}], times as epoch
#   seconds or None; raise on failure. Provided: http(url, body=None, headers=None,
#   jar=None, method=None) -> (json or text, headers), iso_ts(), ModemError, re, json, time.

NAME = "Breezeline"
NEEDS = "zip"
EXPERIMENTAL = False

API = "https://outage.my.breezeline.com/api"
QUERY = ("query($zip: String!){ getOutageGroupByZip(zip:$zip){ outageDetails{ reason declaredAt etr } "
         "geometryCollection{ city zip } } }")


def _gql(query, variables, jar, token):
    # The map's own page sends a "pingSync" first; the response sets a cookie and an
    # x-csrf-token header that each following request must carry (it rotates).
    d, h = http(API, {"query": query, "variables": variables or {}}, {"x-csrf-token": token} if token else None, jar)
    return d if isinstance(d, dict) else {}, h.get("x-csrf-token") or token


def lookup(ctx):
    jar = {}
    _d, tok = _gql("query {pingSync}", None, jar, None)
    out = []
    for z in ctx["zips"]:
        d, tok = _gql(QUERY, {"zip": z}, jar, tok)
        data = d.get("data") or {}
        if "getOutageGroupByZip" not in data or (data["getOutageGroupByZip"] is None and d.get("errors")):
            raise ModemError("outage map: %s" % ("; ".join(e.get("message", "?") for e in d.get("errors") or []) or "no data"))
        g = data["getOutageGroupByZip"] or {}
        out.append({"zip": z, "city": (g.get("geometryCollection") or {}).get("city") or "",
                    "outages": [{"reason": (o.get("reason") or "").strip(), "declared": iso_ts(o.get("declaredAt")),
                                 "etr": iso_ts(o.get("etr"))} for o in (g.get("outageDetails") or [])]})
    return out
