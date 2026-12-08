# Copyright 2026 Google LLC
# SPDX-License-Identifier: Apache-2.0
"""Resolve an already identified published DOI through independent scholarly sources."""
from datetime import date, datetime, timezone
import re
from urllib.parse import quote

import requests

from utils.paper_metadata import identifiers_for, identities_conflict, signed_unit_conflict


OPENALEX_WORKS = "https://api.openalex.org/works/"
CROSSREF_WORKS = "https://api.crossref.org/works/"


def _abstract_text(index):
    if not isinstance(index, dict) or not index:
        return ""
    tokens = {}
    for word, positions in index.items():
        if not word or not isinstance(positions, list) or not positions:
            return ""
        for position in positions:
            if type(position) is not int or not 0 <= position < 10000 or position in tokens:
                return ""
            tokens[position] = word
    if max(tokens) + 1 != len(tokens):
        return ""
    return " ".join(tokens[position] for position in range(len(tokens)))


def _licensed_published_version(record):
    for entry in record.get("license", []):
        if entry.get("content-version") != "vor":
            continue
        url = entry.get("URL", "")
        if not re.fullmatch(
            r"https?://creativecommons\.org/licenses/(?:by|by-sa|by-nd|by-nc|by-nc-sa|by-nc-nd)/[34]\.0/?",
            url,
        ):
            continue
        starts = entry.get("start", {}).get("date-time", "")
        try:
            active = bool(starts) and date.fromisoformat(starts[:10]) <= datetime.now(timezone.utc).date()
        except ValueError:
            active = False
        if active:
            return url.replace("http://", "https://", 1)
    return None


def _published_date(record):
    parts = (record.get("published") or {}).get("date-parts", [])
    if not parts or not 1 <= len(parts[0]) <= 3 or not all(type(v) is int for v in parts[0]):
        return None
    values = parts[0]
    try:
        date(values[0], *(values[1:] + [1] * (3 - len(values))))
    except ValueError:
        return None
    return "-".join(f"{value:04d}" if i == 0 else f"{value:02d}" for i, value in enumerate(values))


def _author_names(record):
    return [
        " ".join(filter(None, [author.get("given"), author.get("family")])).strip()
        for author in record.get("author", [])
    ]


def _key(value):
    return " ".join(value.casefold().split())


def consistent_byline(index_authors, formal_authors):
    """Allow missing slots and initials in an ordered index byline, never reordered authors."""
    def names(value):
        given, _, family = _key(value).rpartition(" ")
        return "".join(letter for letter in given if letter.isalpha()), family

    remaining = iter(map(names, formal_authors))
    for given, family in map(names, index_authors):
        if not any(formal_family == family and (given == formal_given
                   or (len(given) == 1 and formal_given.startswith(given)))
                   for formal_given, formal_family in remaining):
            return False
    return True


def _read_json(session, cache, url):
    if url not in cache:
        try:
            response = session.get(url, timeout=10, allow_redirects=False)
            data = response.json() if response.status_code == 200 else None
            status = response.status_code
        except requests.RequestException:
            data, status = None, None
        except ValueError:
            data, status = None, response.status_code
        cache[url] = (data, status)
    return cache[url]


def resolve_openalex_source(candidate, session, cache):
    """Return a same-DOI abstract backed by a compatible formal Crossref record."""
    known = identifiers_for(candidate)
    doi = known.get("doi")
    if not doi:
        return None, {"status": "missing_doi"}
    encoded = quote(doi, safe="/")
    work, status = _read_json(session, cache, OPENALEX_WORKS + "https://doi.org/" + encoded)
    event = {"provider": "openalex", "doi": doi, "openalex_http": status}
    if not isinstance(work, dict):
        return None, dict(event, status="no_results" if status == 404 else "api_error")
    found = identifiers_for(work.get("ids") or {})
    if (found.get("doi") != doi or identifiers_for(work).get("doi") != doi
            or identities_conflict(known, found)):
        return None, dict(event, status="identity_conflict")
    location = work.get("primary_location") or {}
    work_url = work.get("id", "")
    if (not re.fullmatch(r"https://openalex\.org/W[0-9]+", work_url)
            or work.get("is_retracted") or work.get("is_paratext")
            or location.get("version") != "publishedVersion"
            or location.get("is_oa") is not True
            or identifiers_for(location).get("doi") != doi):
        return None, dict(event, status="published_abstract_source_unconfirmed")
    abstract = _abstract_text(work.get("abstract_inverted_index"))
    if not abstract:
        return None, dict(event, status="no_complete_abstract")
    envelope, status = _read_json(session, cache, CROSSREF_WORKS + encoded)
    event["crossref_http"] = status
    formal = envelope.get("message") if isinstance(envelope, dict) else None
    if not isinstance(formal, dict):
        return None, dict(event, status="formal_publication_unavailable")
    if identifiers_for(formal).get("doi") != doi:
        return None, dict(event, status="identity_conflict")
    title = (formal.get("title") or [""])[0]
    online_title = work.get("title") or ""
    authors = _author_names(formal)
    source_authors = [item.get("raw_author_name") or "" for item in work.get("authorships", [])]
    if (not title or _key(title) != _key(online_title) or not authors or not all(authors)
            or [_key(name) for name in authors] != [_key(name) for name in source_authors]):
        return None, dict(event, status="formal_title_or_byline_conflict")
    candidate_names = [a.get("name", "") if isinstance(a, dict) else a for a in (candidate.get("authors") or [])]
    conflict = signed_unit_conflict(candidate.get("title"), candidate_names, title, authors)
    if conflict:
        return None, dict(event, status=conflict)

    publisher_license = _licensed_published_version(formal)
    published = _published_date(formal)
    journal = (formal.get("container-title") or [""])[0]
    if not (publisher_license and published and journal):
        return None, dict(event, status="publication_date_venue_or_license_unconfirmed")
    locator = "Exact-DOI OpenAlex abstract_inverted_index and Crossref formal record"
    source = {
        "title": title, "authors": authors, "identifiers": {"doi": doi},
        "journal": journal, "volume": formal.get("volume"),
        "pages": formal.get("page") or formal.get("article-number"),
        "year": int(published[:4]), "publication_date": published, "abstract": abstract,
        "abstract_source": {
            "source_type": "formal_abstract", "provider": "openalex", "source_url": work_url,
            "source_locator": "abstract_inverted_index",
            "provider_reported_location_version": location["version"],
            "original_publisher_url": "https://doi.org/" + doi, "license_url": publisher_license,
            "byline_source": {"provider": "crossref", "source_url": CROSSREF_WORKS + encoded},
        },
        "verification": {
            "source": True, "identifiers": True, "title": True, "authors": True,
            "publication_date": True, "evidence": {"source_url": work_url, "locator": locator},
        },
    }
    return source, dict(event, status="formal_abstract_available", source_url=work_url)
