#!/usr/bin/env python3
"""Daily sweep of Find a Tender (OCDS feed) for energy, metering, EV and network notices.

Standard library only. Writes everything to ./data. Contains public sector information
licensed under the Open Government Licence v3.0. Contact details are not stored.
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("FTS_BASE", "https://www.find-tender.service.gov.uk/api/1.0/ocdsReleasePackages")
DATA = "data"
PAUSE = float(os.environ.get("FTS_PAUSE", "0.5"))
BUDGET = float(os.environ.get("FTS_BUDGET_MIN", "300")) * 60  # stop cleanly before GitHub cuts the job off

# ===== what we look for
# "any": matched in title, description and lots.  "title": matched in title only (noisy words).
# "cpv": code prefixes.  tier: core, related or awareness.
CATEGORIES = {
    "Metering and data": {
        "tier": "core",
        "any": [r"meter(?:ing)? operator", r"meter operation", r"data collector", r"data aggregat",
                r"half[- ]hourly", r"smart meter", r"sub[- ]?meter", r"\bMHHS\b", r"meter reading",
                r"automat(?:ic|ed) meter", r"\bmetering\b", r"meter asset", r"unmetered",
                r"(?:electricity|energy|gas|water|heat|utility|utilities|AMR) meters?\b", r"water monitoring"],
        "title": [r"\bmeters\b"],
        "cpv": ["38550", "38551", "38552", "38553", "38554", "38421100", "655", "504111", "504112", "504113"],
    },
    "Energy data and management": {
        "tier": "core",
        "any": [r"energy (?:management|monitoring)", r"energy data", r"energy bureau", r"utility bureau",
                r"utilit(?:y|ies) (?:management|monitoring)", r"energy (?:bill|invoice) validation",
                r"energy and carbon (?:management|reporting|monitoring)"],
        "title": [],
        "cpv": ["713142"],
    },
    "EV charging": {
        "tier": "core",
        "any": [r"\bEVs? charg", r"\bEVCP", r"electric vehicle.{0,20}charg", r"charge ?points?\b",
                r"charging infrastructure", r"\bEVCI\b", r"\bLEVI\b"],
        "title": [r"electric vehicle", r"\bEV\b"],
        "cpv": ["31158", "316815"],
    },
    "Networks and connections": {
        "tier": "core",
        "any": [r"\biDNO\b", r"independent (?:distribution network|connection provider)",
                r"network adoption", r"(?:grid|electricity|electrical|power|utility) connections?\b",
                r"\bsubstations?\b", r"high[- ]voltage", r"\bHV ?/ ?LV\b", r"power (?:capacity )?upgrade"],
        "title": [r"\bHV\b", r"\bLV\b", r"\bICP\b.{0,30}connect"],
        "cpv": ["653", "453153", "453154", "453155", "453156", "45232200", "311700"],
    },
    "Solar, storage and heat": {
        "tier": "related",
        "any": [r"solar (?:PV|panel|farm|photovoltaic|car ?port)", r"photovoltaic", r"battery (?:energy )?storage",
                r"\bBESS\b", r"energy as a service", r"power purchase agreement", r"heat networks?\b",
                r"district heating", r"energy performance contract"],
        "title": [r"\bsolar\b", r"heat pumps?\b"],
        "cpv": ["0933", "09323", "45261215", "425111"],
    },
    "Net zero and energy services": {
        "tier": "related",
        "any": [r"energy efficiency (?:services|measures|works|consultancy)", r"decarbonisation (?:plan|strategy|consultancy)"],
        "title": [r"\benergy\b", r"decarboni[sz]", r"net[- ]zero", r"\butilit(?:y|ies)\b", r"carbon (?:management|reporting|reduction)"],
        "cpv": ["71314000", "713143"],
    },
    "Energy supply (awareness only)": {
        "tier": "awareness",
        "any": [r"(?:supply|purchase|procurement) of (?:electricity|natural gas|energy)",
                r"(?:electricity|gas|energy) supply (?:contract|agreement|framework)", r"flexible (?:energy )?purchasing"],
        "title": [r"(?:electricity|natural gas|energy) supply", r"supply of (?:electricity|gas)"],
        "cpv": ["09310", "09120", "09123", "654"],
    },
}
TIER_ORDER = {"core": 0, "related": 1, "awareness": 2}
CASE_SENSITIVE = {r"\bMHHS\b", r"\bEVCP", r"\bEVCI\b", r"\bLEVI\b", r"\bBESS\b", r"\bEV\b", r"\bHV\b", r"\bLV\b"}


def _rx(pattern):
    return re.compile(pattern, 0 if pattern in CASE_SENSITIVE else re.IGNORECASE)


for _c in CATEGORIES.values():
    _c["any_rx"] = [_rx(p) for p in _c["any"]]
    _c["title_rx"] = [_rx(p) for p in _c["title"]]


# ===== reading a release
def walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from walk(v)


def parse_date(value):
    if not value or not isinstance(value, str):
        return None
    try:
        d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def notice_type(release):
    """UK1..UK17 for this release. A release can also carry older documents, so pick carefully."""
    found = []
    for node in walk(release):
        code = node.get("noticeType")
        if isinstance(code, str) and code.startswith("UK"):
            found.append(node)
    if not found:
        return ""
    for node in found:
        if node.get("id") and node.get("id") == release.get("id"):
            return node["noticeType"]

    def key(node):
        digits = re.sub(r"\D", "", node["noticeType"])
        return (node.get("datePublished") or "", int(digits or 0))

    return max(found, key=key)["noticeType"]


def extract(release):
    tender = release.get("tender") or {}
    awards = release.get("awards") or []
    contracts = release.get("contracts") or []
    lots = tender.get("lots") or []

    title = tender.get("title") or ""
    for group in (awards, contracts):
        for item in group:
            title = title or item.get("title") or ""
    description = " ".join(filter(None, [tender.get("description"), release.get("description")]))
    lot_text = " ".join(f"{lot.get('title', '')} {lot.get('description', '')}" for lot in lots)

    cpv = []
    for node in walk(release):
        if node.get("scheme") == "CPV" and node.get("id") and str(node["id"]) not in cpv:
            cpv.append(str(node["id"]))

    parties = release.get("parties") or []
    buyer = (release.get("buyer") or {}).get("name") or ""
    region = ""
    for party in parties:
        if "buyer" in (party.get("roles") or []):
            buyer = buyer or party.get("name", "")
            region = (party.get("address") or {}).get("region", "") or region

    deadline = (tender.get("tenderPeriod") or {}).get("endDate") or tender.get("expressionOfInterestDeadline")
    engagement = ""
    for m in tender.get("milestones") or []:
        if m.get("type") == "engagement" and m.get("dueDate"):
            engagement = m["dueDate"]

    starts, ends = [], []
    periods = [a.get("contractPeriod") for a in awards] + [c.get("period") for c in contracts] + \
              [lot.get("contractPeriod") for lot in lots]
    for period in periods:
        if period:
            starts.append(period.get("startDate"))
            ends.append(period.get("endDate"))
    starts = sorted(filter(None, starts))
    ends = sorted(filter(None, ends))

    suppliers = []
    for award in awards:
        for s in award.get("suppliers") or []:
            if s.get("name") and s["name"] not in suppliers:
                suppliers.append(s["name"])

    value = (tender.get("value") or {}).get("amount")
    award_values = [(a.get("value") or {}).get("amount") for a in awards]
    award_values = [v for v in award_values if isinstance(v, (int, float))]
    techniques = tender.get("techniques") or {}
    notice_id = str(release.get("id") or "")
    url = ""
    if re.fullmatch(r"\d{6}-\d{4}", notice_id):
        url = f"https://www.find-tender.service.gov.uk/Notice/{notice_id}"

    return {
        "ocid": release.get("ocid") or notice_id,
        "notice_id": notice_id,
        "notice_date": release.get("date") or "",
        "notice_type": notice_type(release),
        "tags": release.get("tag") or [],
        "title": title.strip(),
        "summary": re.sub(r"\s+", " ", description or lot_text).strip()[:600],
        "buyer": buyer,
        "region": region,
        "cpv": cpv[:20],
        "value": value,
        "award_value": round(sum(award_values), 2) if award_values else None,
        "deadline": deadline or "",
        "engagement_deadline": engagement,
        "future_notice_date": (tender.get("communication") or {}).get("futureNoticeDate") or "",
        "contract_start": starts[0] if starts else "",
        "contract_end": ends[-1] if ends else "",
        "suppliers": suppliers[:15],
        "framework": bool(techniques.get("hasFrameworkAgreement")),
        "dynamic_market": bool(techniques.get("hasDynamicPurchasingSystem")),
        "url": url,
        "_title": title,
        "_body": f"{description} {lot_text}",
    }


def classify(rec):
    """Return (categories, tier, strength, matched terms)."""
    title, body = rec["_title"], rec["_body"]
    cats, terms, strong = [], [], False
    for name, rule in CATEGORIES.items():
        hit_strong, hit_mention = [], []
        for rx in rule["any_rx"]:
            m = rx.search(title)
            if m:
                hit_strong.append(m.group(0))
                continue
            m = rx.search(body)
            if m:
                hit_mention.append(m.group(0))
        for rx in rule["title_rx"]:
            m = rx.search(title)
            if m:
                hit_strong.append(m.group(0))
        for code in rec["cpv"]:
            if any(code.startswith(prefix) for prefix in rule["cpv"]):
                hit_strong.append(f"CPV {code}")
        if hit_strong or hit_mention:
            cats.append(name)
            strong = strong or bool(hit_strong)
            for t in hit_strong + hit_mention:
                t = t.strip()
                if t.lower() not in [x.lower() for x in terms]:
                    terms.append(t)
    if not cats:
        return [], "", "", []
    tier = min((CATEGORIES[c]["tier"] for c in cats), key=TIER_ORDER.get)
    return cats, tier, "title or CPV" if strong else "mentioned in text", terms[:8]


# ===== status
def status_of(rec, now):
    """Return (group, status). Recalculated every run so passed deadlines roll over."""
    nt = rec.get("notice_type", "")
    tags = rec.get("tags", [])
    deadline = parse_date(rec.get("deadline"))
    engage = parse_date(rec.get("engagement_deadline"))
    end = parse_date(rec.get("contract_end"))

    def tender_status():
        if not deadline:
            return ("Open tender", "Tender, no deadline found")
        if deadline >= now:
            return ("Open tender", "Open for bids")
        return ("Awaiting award", "Closed, awaiting award")

    def award_status(label):
        if end and end < now:
            return ("Ended or cancelled", "Contract period ended")
        return ("Awarded", label)

    if nt == "UK1":
        return ("Pipeline", "Pipeline")
    if nt == "UK2":
        due = engage or deadline
        return ("Pipeline", "Market engagement open" if due and due >= now else "Market engagement")
    if nt == "UK3":
        return ("Pipeline", "Planned procurement")
    if nt == "UK4":
        return tender_status()
    if nt == "UK5":
        return ("Awarded", "Direct award notice")
    if nt == "UK6":
        return award_status("Award announced")
    if nt in ("UK7", "UK10"):
        return award_status("Contract signed" if nt == "UK7" else "Contract changed")
    if nt in ("UK11", "UK16"):
        return ("Ended or cancelled", "Terminated or ended")
    if nt == "UK12":
        return ("Ended or cancelled", "Procurement cancelled")
    if nt == "UK13":
        return ("Pipeline", "Dynamic market coming")
    if nt in ("UK14", "UK15"):
        return ("Open tender", "Dynamic market open")
    # notices under the older rules have no UK code, so fall back to OCDS tags
    if any("ancellation" in t for t in tags):
        return ("Ended or cancelled", "Procurement cancelled")
    if any(t.startswith(("award", "contract")) for t in tags):
        return award_status("Awarded (older rules)")
    if any(t.startswith("tender") for t in tags):
        return tender_status()
    if any(t.startswith("planning") for t in tags):
        return ("Pipeline", "Planning (older rules)")
    return ("Other", "Check notice")


# ===== merge
NO_STATUS_CHANGE = {"UK9", "UK17"}
FILL = ["title", "summary", "buyer", "region", "value", "award_value", "deadline", "engagement_deadline",
        "future_notice_date", "contract_start", "contract_end", "suppliers", "cpv"]


def merge(register, rec, run_stamp):
    """Add or update one procurement. Returns 'new', 'update' or None."""
    cats, tier, strength, terms = classify(rec)
    old = register.get(rec["ocid"])
    if not old and not cats:
        return None
    rec = {k: v for k, v in rec.items() if not k.startswith("_")}
    if not old:
        rec.update(categories=cats, tier=tier, match=strength, matched=terms,
                   first_seen=run_stamp, last_changed=run_stamp,
                   history={rec["notice_id"]: [rec["notice_type"], rec["notice_date"]]})
        register[rec["ocid"]] = rec
        return "new"

    seen = rec["notice_id"] in old["history"] and old["history"][rec["notice_id"]][1] == rec["notice_date"]
    old["history"][rec["notice_id"]] = [rec["notice_type"], rec["notice_date"]]
    epoch = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    newer = (parse_date(rec["notice_date"]) or epoch) >= (parse_date(old["notice_date"]) or epoch)
    for field in FILL:
        if rec[field] not in (None, "", []) and (newer or old.get(field) in (None, "", [])):
            old[field] = rec[field]
    if newer and rec["notice_type"] not in NO_STATUS_CHANGE:
        for field in ["notice_id", "notice_date", "notice_type", "tags", "url"]:
            old[field] = rec[field]
    old["framework"] = old.get("framework") or rec["framework"]
    old["dynamic_market"] = old.get("dynamic_market") or rec["dynamic_market"]
    if cats:
        old["categories"] = [c for c in CATEGORIES if c in set(old["categories"]) | set(cats)]
        old["tier"] = min((old["tier"], tier), key=TIER_ORDER.get)
        old["matched"] = (old["matched"] + [t for t in terms if t not in old["matched"]])[:8]
        if strength == "title or CPV":
            old["match"] = strength
    if seen:
        return None
    old["last_changed"] = run_stamp
    return "update"


# ===== fetching
def get_json(url):
    for attempt in range(1, 9):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "User-Agent": "notice-sweep/1.0"})
            with urllib.request.urlopen(req, timeout=90) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            if err.code in (429, 503):
                wait = int(err.headers.get("Retry-After") or 30)
                print(f"  server asked us to wait {wait}s", flush=True)
                time.sleep(wait + 1)
                continue
            if err.code >= 500 and attempt < 5:
                time.sleep(10 * attempt)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError):
            if attempt >= 5:
                raise
            time.sleep(10 * attempt)
    raise RuntimeError("gave up after repeated retries: " + url)


def fetch(start, end):
    fmt = "%Y-%m-%dT%H:%M:%S"
    url = BASE + "?" + urllib.parse.urlencode(
        {"updatedFrom": start.strftime(fmt), "updatedTo": end.strftime(fmt), "limit": 100})
    host = urllib.parse.urlparse(BASE).netloc
    visited = set()
    while url and url not in visited:
        visited.add(url)
        package = get_json(url)
        yield package.get("releases") or []
        url = (package.get("links") or {}).get("next")
        if url and urllib.parse.urlparse(url).netloc != host:
            raise RuntimeError("next page link points somewhere unexpected: " + url)
        time.sleep(PAUSE)


# ===== outputs
def load(name, default):
    try:
        with open(os.path.join(DATA, name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(name, obj):
    tmp = os.path.join(DATA, name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True, ensure_ascii=False)
    os.replace(tmp, os.path.join(DATA, name))


def day(value):
    d = parse_date(value)
    return d.date().isoformat() if d else ""


def safe_cell(value):
    """Stop spreadsheet apps treating published text as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(("=", "+", "-", "@", "\t", "\r")) else text


def row(rec, now):
    group, status = status_of(rec, now)
    return {
        "Stage": group, "Status": status, "Deadline": day(rec["deadline"] or rec["engagement_deadline"]),
        "Title": rec["title"], "Buyer": rec["buyer"], "Fit tier": rec["tier"],
        "Categories": "; ".join(rec["categories"]), "Match": rec["match"],
        "Value (published)": rec["value"] if rec["value"] is not None else rec["award_value"],
        "Framework": "Yes" if rec["framework"] else "", "Dynamic market": "Yes" if rec["dynamic_market"] else "",
        "Contract end": day(rec["contract_end"]), "Suppliers": "; ".join(rec["suppliers"]),
        "Notice type": rec["notice_type"], "Notice date": day(rec["notice_date"]),
        "Link": rec["url"], "OCID": rec["ocid"],
    }


COLUMNS = ["Stage", "Status", "Deadline", "Title", "Buyer", "Fit tier", "Categories", "Match",
           "Value (published)", "Framework", "Dynamic market", "Contract end", "Suppliers",
           "Notice type", "Notice date", "Link", "OCID"]
STAGES = ["Open tender", "Pipeline", "Awaiting award", "Awarded", "Ended or cancelled", "Other"]


def write_csv(name, rows):
    with open(os.path.join(DATA, name), "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: safe_cell(v) for k, v in r.items()})


def outputs(register, changes, state, now):
    rows = [row(r, now) for r in register.values()]
    rows.sort(key=lambda r: (STAGES.index(r["Stage"]), TIER_ORDER[r["Fit tier"]],
                             r["Deadline"] or "9999", r["Title"]))
    write_csv("register.csv", rows)
    write_csv("live.csv", [r for r in rows if r["Stage"] != "Ended or cancelled"])
    new = []
    for ocid, kind in changes.items():
        r = register[ocid]
        item = {k: v for k, v in r.items() if k != "history"}
        item["change"] = kind
        item["stage"], item["status"] = status_of(r, now)
        new.append(item)
    new.sort(key=lambda r: (TIER_ORDER[r["tier"]], r["match"] != "title or CPV", r["deadline"] or "9999"))
    save("new.json", new)
    state["counts_by_stage"] = {s: sum(1 for r in rows if r["Stage"] == s) for s in STAGES}
    state["tracked_total"] = len(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=0, help="backfill this many days; 0 means since last good run")
    args = ap.parse_args()
    os.makedirs(DATA, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    stamp = now.isoformat()
    register = load("register.json", {})
    state = load("state.json", {})

    last = parse_date(state.get("last_success"))
    if args.days > 0:
        start = now - dt.timedelta(days=args.days)
    elif last:
        start = last - dt.timedelta(days=2)  # overlap so nothing slips through
    else:
        start = now - dt.timedelta(days=7)

    changes, seen, pages = {}, 0, 0
    began = time.monotonic()
    state.update(last_run=stamp, window_from=start.isoformat(), result="running", error="")
    try:
        cursor = start
        while cursor < now:  # a week at a time, oldest first, saved as we go
            upper = min(cursor + dt.timedelta(days=7), now)
            for releases in fetch(cursor, upper):
                pages += 1
                if time.monotonic() - began > BUDGET:
                    raise RuntimeError(f"ran out of time while reading the week from {cursor.date()}")
                for release in sorted(releases, key=lambda r: r.get("date") or ""):
                    seen += 1
                    rec = extract(release)
                    kind = merge(register, rec, stamp)
                    if kind and changes.get(rec["ocid"]) != "new":
                        changes[rec["ocid"]] = kind
            save("register.json", register)
            print(f"{cursor.date()} to {upper.date()}: {seen} releases read, {len(register)} tracked", flush=True)
            cursor = upper
        if seen == 0 and (now - start).days >= 3:
            raise RuntimeError("the feed returned no releases at all, which is not believable")
        state.update(result="ok", last_success=stamp)
    except Exception as err:  # record the failure so the daily brief can say so
        state.update(result="failed", error=f"{type(err).__name__}: {err}"[:500])
    state.update(releases_read=seen, pages=pages, changes=len(changes))
    save("register.json", register)
    outputs(register, changes, state, now)
    save("state.json", state)
    print(json.dumps(state, indent=1))
    return 0 if state["result"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
