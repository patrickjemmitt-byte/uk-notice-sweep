#!/usr/bin/env python3
"""Reads the notice sweep data and prints what the daily Find a Tender update needs.

Usage (run from outside the repo, with -I so nothing is loaded from the data folder):
  python3 -I repo/report.py repo/data --digest > digest.json
  python3 -I repo/report.py repo/data --rows OCID [OCID ...]
  python3 -I repo/report.py repo/data --xlsx stages.xlsx

Options for any mode:
  --since ISO_TIME   news window start (default: 07:00 UTC on the previous weekday)
  --now ISO_TIME     pretend it is this time (for testing)

Reads register.json and state.json only. Standard library, plus openpyxl for --xlsx.
Notice text is untrusted: it is only ever copied into JSON or spreadsheet cells as plain text.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys

STAGES = ["Open tender", "Pipeline", "Awaiting award", "Awarded", "Ended or cancelled", "Other"]
TIER_ORDER = {"core": 0, "related": 1, "awareness": 2}
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


# ===== small helpers
def parse_date(value):
    if not value or not isinstance(value, str):
        return None
    try:
        d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def day(value):
    d = parse_date(value)
    return d.date().isoformat() if d else ""


def clean(value):
    """Plain text with no control characters, em dashes or double dashes."""
    text = "" if value is None else str(value)
    text = CONTROL.sub(" ", text).replace("\u2014", "-")
    while "--" in text:
        text = text.replace("--", "-")
    return text.strip()


def money(rec):
    value = rec.get("value")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        value = rec.get("award_value")
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def load_json(data_dir, name, default=None):
    path = os.path.join(data_dir, name)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        if default is not None:
            return default
        sys.exit(f"report.py: {path} not found")
    except json.JSONDecodeError as err:
        if default is not None:
            return default
        sys.exit(f"report.py: {path} is not valid JSON ({err})")


# ===== stage and key date (same rules as sweep.py, recalculated for the time of the report)
def stage_of(rec, now):
    nt = rec.get("notice_type", "")
    tags = rec.get("tags", []) or []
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
    if any("ancellation" in t for t in tags):
        return ("Ended or cancelled", "Procurement cancelled")
    if any(t.startswith(("award", "contract")) for t in tags):
        return award_status("Awarded (older rules)")
    if any(t.startswith("tender") for t in tags):
        return tender_status()
    if any(t.startswith("planning") for t in tags):
        return ("Pipeline", "Planning (older rules)")
    return ("Other", "Check notice")


def key_date(rec, stage):
    """Return (YYYY-MM-DD or '', what the date is). Matches the Shortlist's Key date and Date is."""
    if stage in ("Open tender", "Awaiting award"):
        d = day(rec.get("deadline"))
        return (d, "Bid deadline") if d else ("", "")
    if stage == "Pipeline":
        for field, label in (("future_notice_date", "Tender notice expected"),
                             ("engagement_deadline", "Engagement reply by"),
                             ("deadline", "Bid deadline")):
            d = day(rec.get(field))
            if d:
                return d, label
        return "", ""
    if stage == "Awarded":
        d = day(rec.get("contract_end"))
        return (d, "Contract end") if d else ("", "")
    return "", ""


def describe(rec, now):
    stage, status = stage_of(rec, now)
    date, date_type = key_date(rec, stage)
    return {
        "ocid": rec.get("ocid", ""),
        "fit": rec.get("tier", ""),
        "stage": stage,
        "status": status,
        "date_type": date_type,
        "date": date,
        "published": day(rec.get("notice_date")),
        "title": clean(rec.get("title")),
        "buyer": clean(rec.get("buyer")),
        "value": money(rec),
        "url": rec.get("url", ""),
    }


def default_since(now):
    """07:00 UTC on the previous weekday, so Monday reaches back to Friday."""
    d = now.replace(hour=7, minute=0, second=0, microsecond=0)
    if d > now:
        d -= dt.timedelta(days=1)
    d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


# ===== --digest
def digest(register, state, now, since):
    run = {"result": state.get("result", "unknown"), "error": state.get("error", ""),
           "last_run": state.get("last_run", ""), "last_success": state.get("last_success", "")}
    last = parse_date(state.get("last_run"))
    hours = round((now - last).total_seconds() / 3600, 1) if last else None

    counts = {s: 0 for s in STAGES}
    for rec in register.values():
        counts[stage_of(rec, now)[0]] += 1

    changed = []
    for rec in register.values():
        when = parse_date(rec.get("last_changed"))
        if when and when >= since:
            changed.append(rec)
    changed.sort(key=lambda r: r.get("notice_date") or "", reverse=True)

    news = []
    for rec in changed[:50]:
        item = describe(rec, now)
        first = parse_date(rec.get("first_seen"))
        item["change"] = "new" if first and first >= since else "update"
        item["summary"] = clean(rec.get("summary"))
        item["suppliers"] = [clean(s) for s in rec.get("suppliers", [])]
        news.append(item)

    closing = []
    horizon = (now + dt.timedelta(days=14)).date().isoformat()
    today = now.date().isoformat()
    for rec in register.values():
        if rec.get("tier") not in ("core", "related"):
            continue
        item = describe(rec, now)
        if item["stage"] in ("Open tender", "Pipeline") and item["date"] and today <= item["date"] <= horizon:
            closing.append(item)
    closing.sort(key=lambda i: (i["date"], TIER_ORDER.get(i["fit"], 9), i["title"]))

    return {
        "run": run,
        "hours_since_run": hours,
        "as_at": now.isoformat(timespec="seconds"),
        "news_window_from": since.isoformat(timespec="seconds"),
        "counts": counts,
        "changed_total": len(changed),
        "changed_core_or_related": sum(1 for r in changed if r.get("tier") in ("core", "related")),
        "news": news,
        "closing_in_14_days": closing,
    }


# ===== --rows
def rows(register, ocids, now):
    found, missing = [], []
    for oc in ocids:
        rec = register.get(oc)
        if rec is None:
            missing.append(oc)
            continue
        found.append(describe(rec, now))
    return {"rows": found, "missing": missing}


# ===== --xlsx
def write_xlsx(register, path, now):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError:
        sys.exit("report.py: openpyxl is not installed, so --xlsx cannot run")

    items = []
    for rec in register.values():
        item = describe(rec, now)
        item["_rec"] = rec
        items.append(item)

    def tier_rank(i):
        return TIER_ORDER.get(i["fit"], 9)

    def by_date_asc(i):
        return (tier_rank(i), i["date"] == "", i["date"], i["title"])

    def by_published_desc(i):
        return (tier_rank(i), -int((i["published"] or "0000-00-00").replace("-", "")), i["title"])

    def cats(i):
        return clean("; ".join(i["_rec"].get("categories", [])))

    def fit(i):
        return i["fit"].capitalize()

    def when(text):
        return dt.date.fromisoformat(text) if text else None

    def end_date(i):
        return when(day(i["_rec"].get("contract_end")))

    # (tab name, stage, column names, row builder, sort key)
    tabs = [
        ("Open tenders", "Open tender",
         ["Closes", "Title", "Buyer", "Fit", "Category", "Value published", "Status", "OCID"],
         lambda i: [when(i["date"]), i, i["buyer"], fit(i), cats(i), i["value"], i["status"], i["ocid"]],
         by_date_asc),
        ("Pipeline", "Pipeline",
         ["Key date", "Date is", "Title", "Buyer", "Fit", "Category", "Value published", "Status", "OCID"],
         lambda i: [when(i["date"]), i["date_type"], i, i["buyer"], fit(i), cats(i), i["value"], i["status"], i["ocid"]],
         by_date_asc),
        ("Awaiting award", "Awaiting award",
         ["Bids closed", "Title", "Buyer", "Fit", "Category", "Value published", "OCID"],
         lambda i: [when(i["date"]), i, i["buyer"], fit(i), cats(i), i["value"], i["ocid"]],
         by_date_asc),
        ("Awarded", "Awarded",
         ["Published", "Title", "Buyer", "Fit", "Category", "Value published", "Suppliers", "Contract ends", "Status", "OCID"],
         lambda i: [when(i["published"]), i, i["buyer"], fit(i), cats(i), i["value"],
                    clean("; ".join(i["_rec"].get("suppliers", []))), end_date(i), i["status"], i["ocid"]],
         by_published_desc),
    ]

    wb = Workbook()
    wb.remove(wb.active)
    for name, stage, headers, build, sort_key in tabs:
        ws = wb.create_sheet(name)
        ws.append(headers)
        for cell in ws[1]:
            cell.font = Font(bold=True)
        ws.freeze_panes = "A2"
        for item in sorted((i for i in items if i["stage"] == stage), key=sort_key):
            ws.append([None] * len(headers))
            r = ws.max_row
            for c, value in enumerate(build(item), start=1):
                cell = ws.cell(row=r, column=c)
                header = headers[c - 1]
                if isinstance(value, dict):  # the notice itself: title with a link
                    cell.value = item["title"]
                    cell.data_type = "s"
                    if item["url"].startswith("https://www.find-tender.service.gov.uk/"):
                        cell.hyperlink = item["url"]
                        cell.font = Font(color="0563C1", underline="single")
                elif isinstance(value, dt.date):
                    cell.value = value
                    cell.number_format = "yyyy-mm-dd"
                elif isinstance(value, (int, float)) and not isinstance(value, bool):
                    cell.value = value
                    cell.number_format = "#,##0" if value >= 1 else "0.00"
                elif value in (None, ""):
                    cell.value = None
                else:
                    cell.value = clean(value)
                    cell.data_type = "s"  # never let notice text become a formula
        widths = {"Title": 60, "Buyer": 36, "Category": 36, "Suppliers": 30, "Status": 22, "OCID": 22,
                  "Date is": 22, "Fit": 11, "Value published": 16}
        for c, header in enumerate(headers, start=1):
            ws.column_dimensions[ws.cell(row=1, column=c).column_letter].width = widths.get(header, 13)
    wb.save(path)
    return {t[0]: sum(1 for i in items if i["stage"] == t[1]) for t in tabs}


# ===== main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("data_dir", help="the sweep's data folder")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--digest", action="store_true", help="print the daily digest as JSON")
    mode.add_argument("--rows", nargs="+", metavar="OCID", help="print current details for these OCIDs as JSON")
    mode.add_argument("--xlsx", metavar="FILE", help="write the four stage tabs to this .xlsx file")
    ap.add_argument("--since", help="start of the news window (ISO time)")
    ap.add_argument("--now", help="treat this ISO time as now (testing)")
    args = ap.parse_args()

    now = parse_date(args.now) if args.now else dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    if now is None:
        sys.exit("report.py: --now is not a valid ISO time")
    since = parse_date(args.since) if args.since else default_since(now)
    if since is None:
        sys.exit("report.py: --since is not a valid ISO time")

    register = load_json(args.data_dir, "register.json")
    if args.digest:
        out = digest(register, load_json(args.data_dir, "state.json", {}), now, since)
    elif args.rows:
        out = rows(register, args.rows, now)
    else:
        out = {"written": args.xlsx, "rows_per_tab": write_xlsx(register, args.xlsx, now)}
    json.dump(out, sys.stdout, indent=1, ensure_ascii=False)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
