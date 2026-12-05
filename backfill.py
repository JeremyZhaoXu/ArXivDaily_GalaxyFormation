"""Reconstruct missing daily arXiv archives from the official Atom API.

Historical daily /new snapshots are not exposed by the API. Dates here are
estimated from v1 submission timestamps and the standard 14:00 US/Eastern
cutoff. The original daily snapshots, README, and GitHub Issues are untouched.
Moderation delays, revisions and later cross-lists cannot be recovered exactly.
"""
import argparse
import datetime as dt
import json
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from zoneinfo import ZoneInfo

from config import KEYWORD_LIST, KEYWORD_EX_LIST

UTC = dt.timezone.utc
EASTERN = ZoneInfo("America/New_York")
DAY = dt.timedelta(days=1)
# Official US Eastern announcement deferrals in the requested interval.
# A Sunday-Thursday evening announcement corresponds to the following
# Monday-Friday listing date in UTC. Extend this set for future holidays.
DEFERRED_EVENINGS = {dt.date(2026, 11, 11), dt.date(2026, 11, 26),
                     dt.date(2026, 12, 25)}
CATEGORIES = ("astro-ph.CO", "astro-ph.EP", "astro-ph.GA",
              "astro-ph.HE", "astro-ph.IM", "astro-ph.SR")
RAW_CATS = ("astro-ph.GA", "astro-ph.CO")
NS = {"a": "http://www.w3.org/2005/Atom",
      "arxiv": "http://arxiv.org/schemas/atom",
      "os": "http://a9.com/-/spec/opensearch/1.1/"}
API = "https://export.arxiv.org/api/query"
AGENT = "ArXivDaily_GalaxyFormation historical archive (github.com/JeremyZhaoXu/ArXivDaily_GalaxyFormation)"
PAGE_SIZE = 250
DATE_NOTE = ("Reconstructed from arXiv API v1 submission timestamps using "
             "the standard 14:00 America/New_York cutoff and known holiday "
             "deferrals; listing dates are estimates, not archived daily snapshots. "
             "Metadata may reflect later revisions; cross-lists/replacements "
             "and moderation delays are not reconstructed.")


def listing_day(day):
    return day.weekday() < 5 and day - DAY not in DEFERRED_EVENINGS


def cutoff(day):
    # Monday's UTC listing was announced Sunday evening ET with Friday cutoff.
    prev = day - DAY
    while prev.weekday() >= 5:
        prev -= DAY
    return dt.datetime.combine(prev, dt.time(14), EASTERN).astimezone(UTC)


def previous_listing(day):
    prev = day - DAY
    while not listing_day(prev):
        prev -= DAY
    return prev


def windows(start, end):
    day = start
    out = []
    while day <= end:
        if listing_day(day):
            out.append((day, cutoff(previous_listing(day)), cutoff(day)))
        day += DAY
    return out


def clean(value):
    return " ".join((value or "").split())


def parse_page(data):
    root = ET.fromstring(data)
    total_text = root.findtext("os:totalResults", namespaces=NS)
    if total_text is None:
        raise ValueError("Missing arXiv API totalResults")
    total = int(total_text)
    papers = []
    for entry in root.findall("a:entry", NS):
        def t(name):
            return clean(entry.findtext(name, namespaces=NS))
        link = t("a:id")
        match = re.search(r"/abs/(\d{4}\.\d{4,5})(?:v\d+)?$", link)
        primary = entry.find("arxiv:primary_category", NS)
        if not match or primary is None:
            raise ValueError("Unexpected or error entry from arXiv API: " + link)
        categories = [e.attrib["term"] for e in entry.findall("a:category", NS)]
        category = primary.attrib["term"]
        published = dt.datetime.fromisoformat(t("a:published").replace("Z", "+00:00"))
        title, abstract = t("a:title"), t("a:summary")
        if not title or not abstract:
            raise ValueError("Incomplete title/abstract for " + match.group(1))
        authors = ", ".join(clean(e.findtext("a:name", namespaces=NS))
                            for e in entry.findall("a:author", NS))
        ordered = [category] + [c for c in categories if c != category]
        papers.append((published, category, {
            "id": match.group(1), "title": title, "authors": authors,
            "subjects": "; ".join(ordered), "abstract": abstract,
            "submitted_utc": published.astimezone(UTC).isoformat(),
        }))
    return total, papers


def get_page(params):
    url = API + "?" + urllib.parse.urlencode(params)
    for attempt in range(5):
        # Follow arXiv's request spacing recommendations.
        time.sleep(4 if attempt == 0 else min(60, 10 * 2 ** attempt))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": AGENT})
            with urllib.request.urlopen(req, timeout=90) as response:
                return parse_page(response.read())
        except (OSError, ValueError, ET.ParseError) as exc:
            print("arXiv API request failed:", repr(exc), flush=True)
            if attempt == 4:
                raise


def fetch_range(lo, hi):
    # API date ranges have minute precision and inclusive endpoints.
    date_range = lo.strftime("%Y%m%d%H%M") + " TO " + (hi - dt.timedelta(minutes=1)).strftime("%Y%m%d%H%M")
    query = "(" + " OR ".join("cat:" + cat for cat in CATEGORIES) + ") AND submittedDate:[" + date_range + "]"
    result, expected, offset = {}, None, 0
    while expected is None or offset < expected:
        total, batch = get_page({
            "search_query": query, "start": offset, "max_results": PAGE_SIZE,
            "sortBy": "submittedDate", "sortOrder": "ascending",
        })
        if expected is None:
            expected = total
        elif total != expected:
            raise RuntimeError("API result count changed during pagination; retry")
        if not batch and offset < expected:
            raise RuntimeError("Incomplete arXiv API pagination")
        for item in batch:
            ident = item[2]["id"]
            if ident in result:
                raise RuntimeError("Duplicate API entry during pagination: " + ident)
            result[ident] = item
        offset += len(batch)
        print(f"Fetched {offset}/{expected} API records", flush=True)
    if len(result) != expected or not result:
        raise RuntimeError("Unexpected empty or incomplete API result")
    return list(result.values())


def matches(p):
    text = (p["title"] + " " + p["abstract"]).lower()
    return (any(k.lower() in text for k in KEYWORD_LIST)
            and not any(k.lower() in p["abstract"].lower() for k in KEYWORD_EX_LIST))


def existing_outside(start, end):
    # Boundary listings may have been captured under a later fetch date.
    # Avoid repeating known IDs in the same archive type.
    raw_ids = {cat: set() for cat in RAW_CATS}
    md_ids = set()
    for cat in RAW_CATS:
        for file in Path("raw").glob("*-" + cat.split(".")[-1] + ".json"):
            day = dt.date.fromisoformat(file.name[:10])
            if not start <= day <= end:
                raw_ids[cat].update(p["id"] for p in json.loads(file.read_text(encoding="utf-8"))["papers"])
    for file in Path("Arxiv_Daily_Notice").glob("????-??-??-Arxiv-Daily-Paper.md"):
        day = dt.date.fromisoformat(file.name[:10])
        if not start <= day <= end:
            md_ids.update(re.findall(r"arxiv\.org/abs/(\d{4}\.\d{4,5})", file.read_text(encoding="utf-8")))
    return raw_ids, md_ids


def write_new(path, content):
    if path.exists():
        print("Preserving", path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as file:
        file.write(content)
    print("Created", path)


def backfill(start, end):
    if start > end or (end - start).days > 62:
        raise ValueError("Choose an ordered range of at most 63 calendar days")
    if end >= dt.datetime.now(UTC).date():
        raise ValueError("End date must be earlier than today UTC")
    days = windows(start, end)
    if not days:
        print("No regular announcement days in range")
        return
    raw_ids, md_ids = existing_outside(start, end)
    records = fetch_range(days[0][1], days[-1][2])
    groups = {day: [] for day, _, _ in days}
    for submitted, category, paper in records:
        if category not in CATEGORIES:
            continue
        for day, lo, hi in days:
            if lo <= submitted < hi:
                # Identifier month is the announcement month. Detect and
                # retain out-of-month estimates as explicit uncertain metadata.
                paper["estimated_listing_date"] = day.isoformat()
                if paper["id"][:4] != day.strftime("%y%m"):
                    paper["date_warning"] = "Identifier month differs from estimated listing month; verify announcement date."
                groups[day].append((category, paper))
                break
    fetched = dt.datetime.now(UTC).isoformat()
    pending = []
    for day, _, _ in days:
        batch = groups[day]
        if not batch:
            raise RuntimeError(f"No astro-ph primary records for expected listing {day}; refusing to write incomplete backfill.")
        batch.sort(key=lambda item: item[1]["id"])
        header = f"Reconstructed listing for {day:%A, %d %B %Y} (estimated)"
        for category in RAW_CATS:
            papers = [p for cat, p in batch if cat == category and p["id"] not in raw_ids[category]]
            payload = {"category": category, "fetched_utc": fetched,
                       "listing_header": header, "n_new": len(papers), "papers": papers,
                       "backfilled": True, "estimated_listing_date": day.isoformat(),
                       "source": API, "date_method": DATE_NOTE}
            pending.append((Path("raw") / f"{day}-{category.split('.')[-1]}.json",
                            json.dumps(payload, ensure_ascii=False, indent=1) + "\n"))
        selected = [p for _, p in batch if p["id"] not in md_ids and matches(p)]
        parts = [f"# {header}", "", "> " + DATE_NOTE, "",
                 "Keyword list: " + str(KEYWORD_LIST), "",
                 "Excluded: " + str(KEYWORD_EX_LIST), "",
                 f"### Today: {len(selected)} papers", ""]
        if not selected:
            parts.append("There is no result")
        for p in selected:
            parts.extend([f"#### {p['title']}", f" - **Authors:** {p['authors']}",
                          f" - **Subjects:** {p['subjects']}",
                          f" - **Arxiv link:** https://arxiv.org/abs/{p['id']}",
                          f" - **Pdf link:** https://arxiv.org/pdf/{p['id']}",
                          " - **Abstract**", p["abstract"], ""])
        pending.append((Path("Arxiv_Daily_Notice") / f"{day}-Arxiv-Daily-Paper.md",
                        "\n".join(parts) + "\n"))
        print(f"{day}: {len(batch)} astro-ph primary entries, {len(selected)} keyword matches", flush=True)
    for path, content in pending:
        write_new(path, content)


def self_test():
    D = dt.date.fromisoformat
    assert cutoff(D("2026-11-02")).isoformat() == "2026-10-30T18:00:00+00:00"
    assert previous_listing(D("2026-11-13")) == D("2026-11-11")
    assert previous_listing(D("2026-11-30")) == D("2026-11-26")
    assert not listing_day(D("2026-11-12"))
    assert not listing_day(D("2026-11-27"))
    assert len(windows(D("2026-11-02"), D("2026-12-03"))) == 22
    assert matches({"title": "A COLIBRE study", "abstract": "Galaxy evolution"})
    assert not matches({"title": "A COLIBRE study", "abstract": "An exoplanet"})
    print("Backfill self-test passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=dt.date.fromisoformat)
    parser.add_argument("--end", type=dt.date.fromisoformat)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
    else:
        if args.start is None or args.end is None:
            parser.error("--start and --end are required")
        backfill(args.start, args.end)
