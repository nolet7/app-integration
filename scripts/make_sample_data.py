"""Generate the synthetic marketing exports in sample_data/ (deterministic).

Day 1 is the first export: mostly clean, with the data problems found in
discovery planted on purpose (duplicates, invalid rows, unknown sources,
fields nobody mapped). Day 2 is the next export: some phones and titles
changed, three new contacts, everything else unchanged.

    python scripts/make_sample_data.py
"""
from __future__ import annotations

import json
import random
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "sample_data"
FIRST = ["Ada", "Ben", "Chloe", "Dev", "Elena", "Femi", "Grace", "Hiro", "Ines", "Jonah", "Kira", "Luis",
         "Maya", "Noah", "Omar", "Priya", "Quinn", "Rosa", "Sam", "Tara", "Uma", "Victor", "Wen", "Yusuf"]
LAST = ["Abara", "Bianchi", "Cruz", "Dumont", "Eriksen", "Farah", "Gupta", "Holm", "Ito", "Jansen",
        "Kaur", "Larsen", "Mbeki", "Nguyen", "Ortega", "Petrov", "Quist", "Rossi", "Sato", "Toure"]
COMPANIES = ["Northwind Health", "Bluepeak Energy", "Granite Ridge Manufacturing", "Harborline Logistics",
             "Cedarpoint Retail", "Lumenfield Analytics", "Atlasworks Engineering", "Keystone Financial",
             "Tidalview Hospitality", "Quartzstone Telecom", "Orchid Biotech", "Pioneer Freight"]
TITLES = ["VP Operations", "Director of IT", "Head of RevOps", "Procurement Manager", "COO", "Sales Ops Analyst"]
SOURCES = ["web-form", "webinar", "tradeshow", "partner", "inbound-call", "list-import"]


def contact(rng: random.Random, n: int, updated: str) -> dict:
    first, last = rng.choice(FIRST), rng.choice(LAST)
    c = {
        "contact_id": str(n),
        "email": f"{first.lower()}.{last.lower()}.{n}@example.com",
        "company_name": rng.choice(COMPANIES),
        "phone": f"(415) 555-{n % 100:04d}".replace("-00", "-01"),
        "job_title": rng.choice(TITLES),
        "source": rng.choice(SOURCES),
        "updated_at": updated,
        "utm_campaign": rng.choice(["q4-webinar-series", "fall-tradeshow", "partner-co-marketing", "organic"]),
        "lifecycle_stage": rng.choice(["subscriber", "mql", "sql"]),
    }
    if n % 3 == 0:
        c["full_name"] = f"{first} {last}"
    else:
        c["first_name"], c["last_name"] = first, last
    return c


def main() -> None:
    rng = random.Random(31)
    day1 = [contact(rng, n, f"2026-12-14T{8 + n % 9:02d}:15:00Z") for n in range(1001, 1027)]
    by_id = {c["contact_id"]: c for c in day1}
    by_id["1005"]["source"] = "linkedin-ad"     # unmapped source value
    by_id["1017"]["source"] = "linkedin-ad"
    by_id["1021"]["source"] = "podcast"
    by_id["1008"]["consent_marketing"] = True    # unmapped field

    # Planted data-quality problems
    day1.append({**contact(rng, 1027, "2026-12-14T10:00:00Z"), "company_name": ""})          # missing company
    day1.append({**contact(rng, 1028, "2026-12-14T10:05:00Z"), "email": "ben.at.example.com"})  # bad email
    bad = contact(rng, 1029, "2026-12-14T10:10:00Z")
    for k in ("first_name", "last_name", "full_name"):
        bad.pop(k, None)
    day1.append(bad)                                                                           # no name
    # Duplicates: same person exported twice under a different contact id
    dup_newer = {**by_id["1003"], "contact_id": "1030", "email": by_id["1003"]["email"].upper(),
                 "phone": "(415) 555-0930", "updated_at": "2026-12-14T23:00:00Z"}
    dup_older = {**by_id["1010"], "contact_id": "1031", "updated_at": "2026-12-01T09:00:00Z"}
    day1 += [dup_newer, dup_older]

    # Day 2: marketing updates a few contacts and adds three new ones
    day2 = json.loads(json.dumps(day1))
    d2 = {c["contact_id"]: c for c in day2}
    for cid, phone in {"1004": "(415) 555-1404", "1012": "(415) 555-1412", "1015": "(415) 555-1415",
                       "1020": "(415) 555-1420", "1022": "(415) 555-1422"}.items():
        d2[cid]["phone"] = phone
        d2[cid]["updated_at"] = "2026-12-15T09:30:00Z"
    d2["1006"]["job_title"] = "Chief Operating Officer"
    d2["1018"]["job_title"] = "VP Revenue Operations"
    for cid in ("1006", "1018"):
        d2[cid]["updated_at"] = "2026-12-15T09:45:00Z"
    day2 += [contact(rng, n, "2026-12-15T11:00:00Z") for n in (1032, 1033, 1034)]
    # Consent: an existing contact unsubscribes; a new contact arrives without consent
    d2["1009"]["consent_marketing"] = False
    d2["1009"]["updated_at"] = "2026-12-15T10:00:00Z"
    day2.append({**contact(rng, 1035, "2026-12-15T11:05:00Z"), "consent_marketing": False})

    OUT.mkdir(exist_ok=True)
    (OUT / "marketing_leads_day1.json").write_text(json.dumps(day1, indent=2) + "\n")
    (OUT / "marketing_leads_day2.json").write_text(json.dumps(day2, indent=2) + "\n")
    print(f"day1: {len(day1)} contacts, day2: {len(day2)} contacts -> {OUT}")


if __name__ == "__main__":
    main()
