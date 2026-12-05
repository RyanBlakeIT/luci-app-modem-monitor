# Cox outage check by service address, as on cox.com/residential/support/outages.
# Cox answers whether an outage is affecting that address and describes it.

NAME = "Cox"
NEEDS = "address"
EXPERIMENTAL = True

API = "https://www.cox.com/webapi-wafr3/aem/fetch-outage-for-address"


def lookup(ctx):
    a = parse_address(ctx["address"])
    if not (a["zip"] and a["city"] and a["state"]):
        raise ModemError("outage map: enter the address as \"street, city, ST 12345\"")
    d, _h = http(API, {"address": a["street"], "apt": a["apt"], "zipCode": a["zip"], "city": a["city"],
                       "state": a["state"]},
                 {"Origin": "https://www.cox.com", "Referer": "https://www.cox.com/residential/support/outages.html"})
    if not isinstance(d, dict):
        raise ModemError("outage map: unexpected answer")
    if d.get("multiAddress"):
        raise ModemError("outage map: the address matches several units; add the apartment or unit number")
    if not (d.get("success") and d.get("activeAddress")):
        code = re.sub(r"^.*Error code\s*:\s*", "", d.get("errorMessage") or "") or "address not found"
        raise ModemError("outage map: %s (check the service address)" % code)
    outs = []
    if d.get("outageFound"):
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", d.get("message") or "")).strip()
        outs.append({"reason": text or "Outage", "declared": None, "etr": None})
    return [{"zip": a["zip"], "city": a["city"], "outages": outs}]
