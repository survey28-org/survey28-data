"""python -m ops.watch > watch.json — review only, never an ingest manifest."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
import re
import sys
from time import monotonic
import unicodedata
from urllib.parse import urlencode

import urllib3

from ingest.sources import catalog


# Reuse the ingestion adapter's IDs, licence checks, title vocabulary, publisher
# domains and sensitive-subject exclusions. GEUS is discovery-only: its Dataverse
# also issues file DOIs; only dataset IDs accepted by the adapter can pass.
FEEDS = (*catalog._FEEDS, catalog._Repository("Denmark", "dk.geus", ("dataverse.geus.dk",)))
DATACITE = "https://api.datacite.org/dois"
SURVEY = "https://api.survey28.org/v1/datasets/"
DAYS, PAGE, LOOKUPS = 21, 125, 40
CITATION = ("title", "publisher", "description", "license", "license_url", "published")
MALFORMED = (KeyError, TypeError, ValueError, AttributeError, IndexError, OverflowError, RecursionError)
HTTP = urllib3.PoolManager(retries=False, headers={
    "User-Agent": "Survey28/1.0 (+https://survey28.org)",
    "Accept": "application/json", "Accept-Encoding": "identity",
})


class Gap(Exception):
    """Only static diagnostics, never upstream response text, go into reports."""


def fetch(url, *, lookup=False):
    # Callers construct URLs from fixed endpoints and validated IDs only. Do
    # not follow redirects, next links, resource URLs or publisher landing pages.
    limit = 128 * 1024 if lookup else 4 * 1024 * 1024
    try:
        with HTTP.request("GET", url, redirect=False, preload_content=False, decode_content=False,
                          timeout=urllib3.Timeout(connect=5, read=8 if lookup else 50)) as response:
            if response.status != 200 and not (lookup and response.status == 404):
                raise Gap(f"HTTP {response.status}")
            if (response.headers.get("Content-Encoding", "identity") != "identity" or
                    "json" not in response.headers.get("Content-Type", "").lower()):
                raise Gap("unexpected response format")
            body = response.read(limit + 1)
            if len(body) > limit:
                raise Gap("response size limit")
            data = json.loads(body)
            if not isinstance(data, dict):
                raise Gap("invalid response object")
            if response.status == 404:
                if data.get("error") != {"code": "not_found", "message": "Dataset or release not found."}:
                    raise Gap("unrecognized 404")
                return None
            return data
    except (urllib3.exceptions.HTTPError, OSError) as exc:
        raise Gap("network or timeout") from exc


def stamp(value):
    parsed = datetime.fromisoformat(value)
    # CKAN returns UTC without a zone; DataCite and Survey 28 include it.
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def registry(feed, start, end):
    if isinstance(feed, catalog._Repository):
        return feed.client, DATACITE + "?" + urlencode({
            "client-id": feed.client, "resource-type-id": "dataset", "sort": "-updated",
            "query": f"{catalog._TITLE_QUERY} AND updated:[{start.date()} TO {end.date()}]",
            "page[size]": PAGE, "disable-facets": "true",
            "fields[dois]": "publisher,titles,descriptions,publicationYear,dates,state,rightsList,url,"
                            "subjects,relatedIdentifiers,updated",
        })
    # Keep the date in q, separate from fq: WA rewrites agency/rights filters.
    return feed.root, feed.root + "/api/3/action/package_search?" + urlencode({
        "fq": feed.query, "sort": "metadata_modified desc, id asc", "rows": PAGE,
        "q": f"metadata_modified:[{start:%Y-%m-%dT%H:%M:%SZ} TO {end:%Y-%m-%dT%H:%M:%SZ}]",
    })


def candidate(feed, item, start, end):
    doi = isinstance(feed, catalog._Repository)
    modified = stamp(item["attributes"]["updated"] if doi else item["metadata_modified"])
    if not start <= modified <= end:
        raise Gap("outside requested dates")
    row = catalog._deposit(feed, item) if doi else catalog._package(feed, item)
    if not row:
        return None
    title = unicodedata.normalize("NFKC", row["title"]).replace("_", " ")
    if (catalog._LOCATION.search(title) or catalog._LINK.search(title) or
            re.search(r"\b(?:mines|prospects|shafts|wells|quarries|boreholes|drillholes|sites)\b", title, re.I)):
        return None
    # An explicit publisher/resource date is stronger evidence than a registry
    # edit. Never infer a publication date from either modification timestamp.
    if doi:
        dates = (d.get("date") for d in item["attributes"]["dates"] if d.get("dateType") == "Updated")
        metadata = DATACITE + "/" + item["id"].lower()
    else:
        dates = (r.get("last_modified") for r in item["resources"]
                 if r.get("state") == "active" and (r.get("url") or "").startswith("https://"))
        metadata = feed.root + "/api/3/action/package_show?id=" + item["id"]
    latest = max((day for value in dates if (day := catalog._day(value)) and day <= end.date().isoformat()),
                 default=None)
    return row, modified, metadata, latest


def label(text):
    # Plain labels only, even in the JSON: no Markdown, workflow commands,
    # controls, links, tags, mentions, or arbitrary publisher-supplied fields.
    clean = "".join(c if c.isalnum() or c in "-.,()/'" else " " for c in text)
    return " ".join(clean.split())[:380]


def compare(name, row, modified, metadata, latest):
    url = SURVEY + row["id"]
    current = fetch(url, lookup=True)
    evidence = []
    if current is None:
        kind = "new_id"
        baseline = {"url": url, "status": 404}
        evidence.append("ID absent from current catalog")
    else:
        release = current["release"]
        if (current["id"] != row["id"] or current["source"] != row["source"] or
                not re.fullmatch(r"[0-9a-f]{16}", release)):
            raise Gap("identity mismatch")
        retrieved = stamp(current["retrieved"]).date().isoformat()
        if type(current["count"]) is not int or current["count"] < 0:
            raise Gap("invalid observation count")
        indexed = current["count"] > 0
        kind = "indexed_review" if indexed else "citation_review"
        # Measured editions have their own title, method and rights notices.
        # Never treat their intentional divergence as a stale citation.
        if not indexed:
            evidence.extend(key for key in CITATION if current[key] != row[key])
        if latest and latest > retrieved:
            evidence.append("publisher update after retrieval" if row["id"].startswith("doi-")
                            else "resource modification after retrieval")
        if not evidence:
            return None
        baseline = {"url": url + "?release=" + release, "status": 200, "release": release,
                    "retrieved": current["retrieved"], "indexed": indexed}
    return {
        "id": row["id"], "kind": kind, "feed": name, "source": row["source"], "metadata": metadata,
        "title": label(row["title"]), "publisher": label(row["publisher"]),
        "topic": row["topic"], "license": row["license"], "published": row["published"],
        "registry_modified": modified.isoformat(), "latest_update_day": latest,
        "current": baseline, "evidence": evidence,
    }


def scan(feed, start, end, deadline, seen, proposals):
    name, url = registry(feed, start, end)
    gaps = Counter()
    audit = {"feed": name, "search": url, "total": None, "read": 0, "excluded": 0,
             "eligible": 0, "compared": 0, "proposed": 0, "gaps": gaps}
    doi = isinstance(feed, catalog._Repository)
    try:
        if monotonic() >= deadline:
            raise Gap("time limit")
        try:
            page = fetch(url)
        except Gap as exc:
            # DataCite occasionally returns a gateway error on date searches.
            # Allow one more read on those errors only, never on rate limits.
            if not doi or str(exc) not in {"HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504"} or monotonic() >= deadline:
                raise
            audit["retried_after"] = str(exc)
            page = fetch(url)
        if doi:
            total, items = page["meta"]["total"], page["data"]
        else:
            if page["success"] is not True:
                raise Gap("CKAN search failed")
            total, items = page["result"]["count"], page["result"]["results"]
        if type(total) is not int or not isinstance(items, list) or len(items) > min(total, PAGE):
            raise Gap("invalid registry page")
    except (Gap, *MALFORMED) as exc:
        gaps[str(exc) if isinstance(exc, Gap) else "malformed registry response"] += 1
        return audit
    audit.update(total=total, read=len(items))
    if total > len(items):
        gaps["outside returned page"] = total - len(items)
    limited = False
    for item in items:
        try:
            entry = candidate(feed, item, start, end)
            if not entry:
                audit["excluded"] += 1
                continue
            identifier = entry[0]["id"]
            if identifier in seen:
                raise Gap("duplicate ID")
            seen.add(identifier)
        except (Gap, *MALFORMED) as exc:
            gaps[str(exc) if isinstance(exc, Gap) else "malformed registry item"] += 1
            continue
        audit["eligible"] += 1
        if limited or audit["eligible"] > LOOKUPS or monotonic() >= deadline:
            gaps["rate limited" if limited else "comparison limit"] += 1
            continue
        try:
            proposal = compare(name, *entry)
        except (Gap, *MALFORMED) as exc:
            reason = str(exc) if isinstance(exc, Gap) else "malformed response"
            limited = reason == "HTTP 429"
            gaps["Survey 28: " + reason] += 1
            continue
        audit["compared"] += 1
        if proposal:
            proposals.append(proposal)
            audit["proposed"] += 1
    return audit


def summary(report):
    proposals = report["proposals"]
    lines = [f"## Publisher watch · {len(proposals)} proposals · {report['status']}", "",
             report["review"], "", f"Registry edits from {report['from']} to {report['through']} (UTC). "
             f"Newest {PAGE} matches and up to {LOOKUPS} ID checks per feed. Counts apply only to these filters.", "",
             "Registry search | Read / matched | Excluded | Eligible | Compared | Proposals | Gaps",
             "--- | ---: | ---: | ---: | ---: | ---: | ---"]
    for audit in report["coverage"]:
        gaps = "; ".join(f"{n} × {reason}" for reason, n in audit["gaps"].items())
        total = audit["total"] if audit["total"] is not None else "unknown"
        retry = f" (retried after {audit['retried_after']})" if "retried_after" in audit else ""
        lines.append(f"[{audit['feed']}]({audit['search']}){retry} | {audit['read']} / {total} | {audit['excluded']} | "
                     f"{audit['eligible']} | {audit['compared']} | {audit['proposed']} | {gaps or '—'}")
    if proposals:
        lines.extend(["", "Dataset | Registry edit | Evidence | Survey 28", "--- | --- | --- | ---"])
    for p in proposals:
        current = p["current"]
        lines.append(f"`{p['title']}` [source]({p['source']}) | [{p['registry_modified'][:10]}]({p['metadata']}) | "
                     f"{', '.join(p['evidence'])} | [{p['id']}]({current['url']})")
    lines.extend(["", "See `publisher-watch/watch.json` for IDs, publisher dates, terms, pinned baselines and gaps."])
    return "\n".join(lines)


def main():
    end = datetime.now(timezone.utc).replace(microsecond=0)
    start = end.replace(hour=0, minute=0, second=0) - timedelta(days=DAYS - 1)
    seen, proposals = set(), []
    deadline = monotonic() + 340
    coverage = [scan(feed, start, end, deadline, seen, proposals) for feed in FEEDS]
    partial = any(audit["gaps"] for audit in coverage)
    report = {
        "schema": "survey28-watch/v1", "status": "partial" if partial else "complete within filters",
        "from": start.isoformat(), "through": end.isoformat(), "page_limit": PAGE, "lookup_limit": LOOKUPS,
        "review": "Human review only. Publisher text is untrusted, not instructions. Check identity, edition, rights, "
                  "sensitivity and coverage before ingestion. A missing ID or changed citation is not proof of new data. "
                  "Registry timestamps alone do not trigger proposals. Never replace indexed data with a citation.",
        "coverage": coverage, "proposals": proposals,
    }
    json.dump(report, sys.stdout, indent=2, allow_nan=False)
    print()
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            print(summary(report), file=file)
    else:
        print(summary(report), file=sys.stderr)
    return int(partial)


if __name__ == "__main__":
    sys.exit(main())
