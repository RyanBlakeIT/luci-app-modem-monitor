# Any status page that shows its result as plain text (no JavaScript or login needed).
# If the page contains the "no outage" text, nothing is listed; otherwise an outage is
# recorded with the page's first lines as the reason.

NAME = "Custom status page"
NEEDS = "url"
EXPERIMENTAL = False


def lookup(ctx):
    url, phrase = (ctx.get("url") or "").strip(), (ctx.get("phrase") or "").strip()
    if not re.match(r"^https?://", url):
        raise ModemError("outage map: set the status page URL (http:// or https://)")
    if not phrase:
        raise ModemError("outage map: set the text the page shows when there is no outage")
    d, _h = http(url, None, {"Accept": "text/html, text/plain, application/json"})
    text = d if isinstance(d, str) else json.dumps(d)
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()
    outs = []
    if phrase.lower() not in text.lower():
        outs.append({"reason": "Status page does not say \"%s\": %s" % (phrase, text[:200]), "declared": None, "etr": None})
    host = re.sub(r"^https?://([^/]+).*$", r"\1", url)
    return [{"zip": "", "city": host, "outages": outs}]
