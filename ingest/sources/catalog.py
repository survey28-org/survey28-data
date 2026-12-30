"""Discover natural-resource datasets, not observations, from public catalogues.

The DOI feeds are publisher deposits in DataCite, whose metadata is CC0:
https://support.datacite.org/docs/harvesting-datacite-doi-metadata
That waiver does *not* apply to the underlying datasets. The CKAN feeds are
restricted to reviewed open licences. No files or coordinates are imported.
"""

import html
import re
import unicodedata
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry


class _Portal(NamedTuple):
    """An official CKAN installation, its dataset route and selection filter."""

    region: str
    root: str
    route: str
    query: str


class _Repository(NamedTuple):
    """A DataCite repository and the domains of its publisher landing pages."""

    region: str
    client: str
    domains: tuple[str, ...]


# Canadian digital profiles include thousands of individual field sites. The
# other CKAN filters select publishing agencies, not full-text search results.
_FEEDS = (
    _Repository("United States", "usgs.prod", ("usgs.gov", "sciencebase.gov")),
    _Repository("Australia", "ardcx.ga", ("geoscience.gov.au", "ga.gov.au")),
    _Portal(
        "Canada", "https://open.canada.ca/data", "/en/dataset/",
        "type:dataset AND license_id:(ca-ogl-lgo OR ab-ogla OR bc-oglbc OR sk-suudl) "
        "AND topic_category:(geoscientific_information OR inland_waters) "
        "AND res_type:dataset AND -presentation_form:profile_digital",
    ),
    _Portal(
        "Australia", "https://catalogue.data.wa.gov.au", "/dataset/",
        "organization:department-of-mines-industry-regulation-and-safety AND license_id:cc-by",
    ),
    _Portal(
        "Ireland", "https://data.gov.ie", "/dataset/",
        "organization:geological-survey-of-ireland AND license_id:CC-BY-4.0",
    ),
)

# Preserve the exact multi-provider attribution required by each licence.
_CANADIAN_LICENCES = {
    "ca-ogl-lgo": "Open Government Licence – Canada",
    "ab-ogla": "Open Government Licence – Alberta",
    "bc-oglbc": "Open Government Licence – British Columbia",
    "sk-suudl": "Government of Saskatchewan Standard Unrestricted Use Data Licence (Version 2.0)",
}
_CC_BY = ("Creative Commons Attribution 4.0 International", "https://creativecommons.org/licenses/by/4.0/")
_CC0 = ("CC0 1.0 Universal", "https://creativecommons.org/publicdomain/zero/1.0/")

# Use the same title vocabulary for DataCite's coarse search and the stricter
# local word match. A terminal * denotes a stem. Earlier topics take priority.
_TERMS = {
    "Groundwater": "aquifer* hydrogeol* groundwat*",
    "Geochemistry": "geochem*",
    "Geophysics": "geophys* magnet* aeromagnet* electromagnet* seismic* resistivity gravimetr* gravity",
    "Bathymetry": "bathymetr* multibeam seabed seafloor",
    "Mining": "mineral* mining tailings copper nickel gold lithium cobalt zinc phosphate graphite bauxite",
    "Energy": "geotherm* petroleum coal hydrocarbon*",
    "Geology": "geolog* litholog* sediment* stratigraph* bedrock* tecton* volcanic* sandstone limestone shale",
    "Hydrology": "hydrolog* streamflow runoff watershed* snowpack evapotranspiration",
}
_TOPICS = {
    topic: re.compile(r"\b(?:" + "|".join(terms.split()).replace("*", r"\w*") + r")\b", re.I)
    for topic, terms in _TERMS.items()
}
_WATER = re.compile(r"\b(?:water[ -](?:quality|flow|level|balance|chemistry)|surface[ -]water|river discharge)\b", re.I)
_TITLE_QUERY = "titles.title:(" + " OR ".join(" ".join(_TERMS.values()).split()) + " OR water OR discharge)"

# Screen the *full* metadata text before taking an excerpt. Do not republish
# restricted subject matter, named targets, access details or sensitive sites.
_OMIT = re.compile(
    r"uranium|\b(?:uranin\w*|uraniferous|uranyl|pitchblende|yellowcake|carnotite|thorium|radon|radium|plutonium|"
    r"radioactiv\w*|radionuclide\w*|radiometr\w*|nuclear|gamma[ -]?ray\w*|u3o8|uo2|"
    r"(?:23[458][ -]?)?u(?!\.s\.)|u[ -]?23[458]|military|munition\w*|weapon\w*|naval|air force|"
    r"archaeolog\w*|archeolog\w*|heritage|sacred|burial\w*|indigenous|tribal|first nations|"
    r"endangered|threatened species|nesting|habitat|protected species|sensitive sites?|"
    r"confidential|private property|access instructions|withdrawn|retracted|superseded|deprecated)\b",
    re.I,
)
# WA attaches the generic tag 'Mine' to regional geology map sheets. Screen
# for named facilities in the title and abstract rather than the tag vocabulary.
_SITE = re.compile(
    r"\b(?:mine|prospect|shaft|adit|quarry|bore[ -]?hole|drill[ -]?hole|well(?! as\b)|cave|tunnel|"
    r"wellhead\w*|intake structures?|site (?:no\.?|number|id|#)\s*\w+)\b",
    re.I,
)
_LOCATION = re.compile(
    r"[°º′″]|\b(?:latitude|longitude|lat|lon|northing|easting|utm|coordinates?)\b|"
    r"\b(?:long|[NSEW])\.?\s*[:=]?\s*\d+\.\d+|\d\.\d{3,}|"
    r"\d+\.\d+[,; ]+[-+−]?\d+\.\d+|\d+\s*(?:degrees?|[NSEW])\b|"
    r"\b\d{5,}\b|\d+\s*(?:m|km|miles?|feet)\s+(?:north|south|east|west|[nsew]{1,3})\b",
    re.I,
)
_LINK = re.compile(r"(?:\b(?:https?://|www\.|doi:|mailto:)|\S+@\S+)", re.I)
_TAG = re.compile(r"</?[a-zA-Z][^<>]*>")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def _plain(value: str | None) -> str:
    """Extract plain text from catalogue fields, never interpreting markup."""
    text = _TAG.sub(" ", html.unescape(value or ""))
    return " ".join(_CONTROL.sub("", text).split())


def _topic(title: str) -> str | None:
    """Classify by title, without counting the name of a geological survey."""
    title = re.sub(r"\bgeological survey\b", "", title.replace("_", " "), flags=re.I)
    title = re.sub(r"\bground[ -]water\b", "groundwater", title, flags=re.I)
    for topic, pattern in _TOPICS.items():
        if not pattern.search(title):
            continue
        if topic == "Mining":
            # A metal in the title can be an environmental analyte or part
            # of a place name, not a mining survey.
            if _TOPICS["Hydrology"].search(title) or _WATER.search(title):
                return "Hydrology"
            if re.search(r"\b(expos\w+|bioassay\w*|toxicity|nitrate|biota|fish|acute|chronic|"
                         r"concentrations?|histopathology)\b", title, re.I):
                return "Environmental chemistry"
        return topic
    return "Hydrology" if _WATER.search(title) else None


def _excerpt(text: str) -> str:
    """Prefer a complete introductory passage; omit inline contact and link trails."""
    link = _LINK.search(text)
    if not link and len(text) <= 640:
        return text
    head = text[:min(640, link.start() if link else len(text))].rstrip(" ([<")
    end = head.rfind(". ")
    if end >= 100:
        return head[:end + 1]
    return head.rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


def _day(value: str | None) -> str | None:
    """Accept complete publisher dates only, not years, ranges or registry dates."""
    if not value or not re.fullmatch(r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d:\d\d(?:\.\d+)?Z?)?", value):
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def _dataset(*, identifier: str, title: str, abstract: str, publisher: str, region: str,
             keywords: str, source: str, licence: tuple[str, str], published: str | None,
             provenance: str) -> dict | None:
    """Return one release-ready citation, or omit an unsafe or uninformative record."""
    title = _plain(title)
    topic = _topic(title)
    if not topic or len(title) > 380 or re.search(r"\b(?:fly[ -]?through|animation|video)\b", title, re.I):
        return None
    publisher = _plain(publisher)
    abstract = _plain(abstract)
    full = unicodedata.normalize("NFKC", f"{title} {publisher} {abstract}").replace("_", " ")
    subjects = unicodedata.normalize("NFKC", _plain(keywords)).replace("_", " ")
    if not publisher or _OMIT.search(full) or _OMIT.search(subjects) or _SITE.search(full):
        return None
    description = _excerpt(abstract)
    if len(description) < 65 or description.casefold() == title.casefold():
        return None
    visible = f"{title} {publisher} {description}"
    if _LOCATION.search(visible) or _LINK.search(visible):
        return None
    return {
        "id": identifier, "title": title, "description": description,
        "publisher": publisher, "region": region, "topic": topic, "source": source,
        "license": licence[0], "license_url": licence[1], "published": published,
        "methodology": (
            f"{provenance} Catalogue metadata only. Survey 28 cleaned and excerpted the publisher's "
            "description and assigned the topic from the title. Region identifies the publishing "
            "jurisdiction, not geographic coverage. No files or observations were imported."
        ),
        "fields": {}, "rows": [],
    }


def _package(portal: _Portal, item: dict) -> dict | None:
    """Select active, licensed CKAN datasets and cite their stable UUID route."""
    uid = item["id"]
    if (item.get("private") or item["state"] != "active" or item["type"] != "dataset"
            or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", uid)
            or not any((r.get("url") or "").startswith("https://") and r.get("state") == "active"
                       for r in item["resources"])):
        return None
    licence_id = item["license_id"]
    licence_url = item.get("license_url") or ""
    if portal.region == "Canada":
        if (licence_id not in _CANADIAN_LICENCES or item.get("restrictions") != "unrestricted"
                or not licence_url.startswith("https://")):
            return None
        licence = (_CANADIAN_LICENCES[licence_id], licence_url)
        provenance = f"Contains information licensed under the {licence[0]}."
    else:
        if licence_id not in ("CC-BY-4.0", "cc-by") or licence_url != _CC_BY[1]:
            return None
        licence = _CC_BY
        provenance = f"Attribution: publisher and source linked in this record ({licence[0]})."
    keywords = (item.get("keywords") or {}).get("en") or []
    tags = [tag["name"] for tag in item.get("tags", [])]
    return _dataset(
        identifier=f"ckan-{uid}", region=portal.region, source=portal.root + portal.route + uid,
        title=(item.get("title_translated") or {}).get("en") or item.get("title"),
        abstract=(item.get("notes_translated") or {}).get("en") or item.get("notes"),
        publisher=item["organization"]["title"].split(" | ")[0], keywords=" ".join([*keywords, *tags]),
        licence=licence, published=_day(item.get("date_published") or item.get("issued")),
        provenance=provenance,
    )


def _rights(rights: list[dict]) -> tuple[str, str]:
    """Report an unambiguous dataset licence; access labels alone grant no rights."""
    if not rights:
        return "Dataset licence not supplied to DataCite", ""
    if len(rights) == 1:
        identifier = (rights[0].get("rightsIdentifier") or "").lower()
        if identifier == "cc0-1.0":
            return _CC0
        if identifier == "cc-by-4.0":
            return _CC_BY
    return "Check the publisher's dataset terms", ""


def _doi_id(doi: str) -> str:
    return "doi-" + doi.lower().replace(".", "-").replace("/", "-")


def _deposit(repository: _Repository, item: dict) -> dict | None:
    """Cite a findable DOI resolving to the depositing agency, not its mutable URL."""
    data = item["attributes"]
    doi = item["id"].lower()
    if (data["state"] != "findable" or len(doi) > 92
            or not re.fullmatch(r"10\.\d{4,6}/[a-z0-9]+(?:/[a-z0-9]+)?", doi)):
        return None
    target = urlsplit(data.get("url") or "")
    if target.scheme not in ("http", "https") or not any(
        target.netloc == domain or target.netloc.endswith("." + domain) for domain in repository.domains
    ):
        return None
    if any(link.get("relationType") in {"IsPreviousVersionOf", "IsObsoletedBy", "IsReplacedBy"}
           for link in data["relatedIdentifiers"]):
        return None
    title = next((t["title"] for t in data["titles"] if not t.get("titleType")), "")
    abstract = next((d["description"] for d in data["descriptions"] if d.get("descriptionType") == "Abstract"), "")
    issued = next((d.get("date") for d in data["dates"] if d.get("dateType") == "Issued"), None)
    publisher = data["publisher"]
    year = data.get("publicationYear")
    provenance = "DataCite DOI metadata (CC0); licence field refers to the dataset."
    if year and re.fullmatch(r"[12]\d{3}", str(year)):
        provenance += f" Publisher-reported publication year: {year}."
    return _dataset(
        identifier=_doi_id(doi),
        region=repository.region, source=f"https://doi.org/{doi}", title=title, abstract=abstract,
        publisher=publisher["name"] if isinstance(publisher, dict) else publisher,
        keywords=" ".join(s.get("subject") or "" for s in data["subjects"]),
        licence=_rights(data["rightsList"]), published=_day(issued), provenance=provenance,
    )


def _packages(session: requests.Session, portal: _Portal, size: int = 200) -> Iterator[dict]:
    """Page in UUID order, advancing by the actual count even if CKAN caps rows."""
    offset = 0
    while True:
        response = session.get(portal.root + "/api/3/action/package_search", params={
            "fq": portal.query, "sort": "id asc", "start": offset, "rows": size,
        }, timeout=(8, 40))
        response.raise_for_status()
        result = response.json()["result"]
        items = result["results"]
        yield from items
        offset += len(items)
        if offset >= result["count"]:
            return
        if not items:
            raise RuntimeError(f"Incomplete CKAN page from {portal.root}")


def _deposits(session: requests.Session, repository: _Repository, size: int = 1000) -> Iterator[dict]:
    """Follow DataCite's opaque cursor past the offset limit on a fixed API host."""
    params = {
        "client-id": repository.client, "resource-type-id": "dataset", "query": _TITLE_QUERY,
        "page[size]": size, "page[cursor]": "1", "disable-facets": "true",
        "fields[dois]": "publisher,titles,descriptions,publicationYear,dates,state,rightsList,url,subjects,relatedIdentifiers",
    }
    cursors = set()
    while True:
        response = session.get("https://api.datacite.org/dois", params=params, timeout=(8, 45))
        response.raise_for_status()
        page = response.json()
        yield from page["data"]
        following = page["links"].get("next")
        if not following:
            return
        cursor = parse_qs(urlsplit(following).query)["page[cursor]"][0]
        if cursor in cursors:
            raise RuntimeError(f"Repeated DataCite cursor for {repository.client}")
        cursors.add(cursor)
        params["page[cursor]"] = cursor


def _harvest(feed: _Repository | _Portal) -> list[dict]:
    """Stage one complete catalogue in memory; never publish a failed page prefix."""
    with requests.Session() as session:
        session.headers["User-Agent"] = "Survey28/1.0 (+https://survey28.org)"
        retries = Retry(total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
        session.mount("https://", HTTPAdapter(max_retries=retries))
        name = feed.root if isinstance(feed, _Portal) else feed.client
        # Only a complete snapshot may retire previous records. A failed
        # provider keeps the whole prior snapshot active until the next run.
        if isinstance(feed, _Portal):
            records = [record for item in _packages(session, feed) if (record := _package(feed, item))]
        else:
            records = [record for item in _deposits(session, feed) if (record := _deposit(feed, item))]
        if not records:
            raise RuntimeError(f"No eligible catalogue records from {name}")
        return records


def build(work: Path) -> Iterator[dict]:
    """Yield distinct metadata-only releases; no archives are written to work.

    Fetch independent catalogues concurrently but merge in fixed priority order.
    A DOI takes precedence over a portal mirror of the same regional title.
    """
    ids: set[str] = set()
    titles: set[tuple[str, str]] = set()
    with ThreadPoolExecutor(max_workers=4) as pool:
        for records in pool.map(_harvest, _FEEDS):
            for record in records:
                key = record["region"], re.sub(r"[\W_]+", " ", record["title"].casefold()).strip()
                if record["id"] in ids or key in titles:
                    continue
                ids.add(record["id"])
                titles.add(key)
                yield record
    if not ids:
        raise RuntimeError("No public catalogue datasets retrieved")
