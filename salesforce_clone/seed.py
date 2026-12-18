"""Deterministic synthetic seed data for Forcefield CRM.

All companies, people, emails and phone numbers are invented. Emails use the
reserved example.com / example.org domains and phone numbers the 555-01xx range.

    python -m salesforce_clone.seed --reset
"""
from __future__ import annotations

import argparse
import os
import random
from datetime import date, timedelta

from .schema import STAGE_PROBABILITY
from .store import Store

PREFIX = ["North", "Blue", "Granite", "Summit", "Harbor", "Cedar", "Iron", "Silver", "Prairie", "Lumen",
          "Crescent", "Atlas", "Redwood", "Beacon", "Keystone", "Orchid", "Pioneer", "Quartz", "Tidal", "Vertex"]
SUFFIX = ["wind Health", "line Logistics", "Ridge Manufacturing", "Peak Energy", "point Retail",
          "field Analytics", "works Engineering", "gate Financial", "stone Telecom", "view Hospitality"]
INDUSTRY_BY_SUFFIX = {
    "wind Health": "Healthcare", "line Logistics": "Transportation", "Ridge Manufacturing": "Manufacturing",
    "Peak Energy": "Energy", "point Retail": "Retail", "field Analytics": "Technology",
    "works Engineering": "Engineering", "gate Financial": "Finance", "stone Telecom": "Telecommunications",
    "view Hospitality": "Hospitality",
}
CITIES = [("Boston", "United States"), ("Austin", "United States"), ("Toronto", "Canada"),
          ("Chicago", "United States"), ("Denver", "United States"), ("London", "United Kingdom"),
          ("Atlanta", "United States"), ("Seattle", "United States")]
FIRST = ["Ada", "Ben", "Chloe", "Dev", "Elena", "Femi", "Grace", "Hiro", "Ines", "Jonah", "Kira", "Luis",
         "Maya", "Noah", "Omar", "Priya", "Quinn", "Rosa", "Sam", "Tara"]
LAST = ["Park", "Okafor", "Lindqvist", "Patel", "Moreau", "Adeyemi", "Chen", "Tanaka", "Silva", "Brooks",
        "Nakamura", "Reyes", "Kowalski", "Haddad", "Novak", "Iyer", "Walsh", "Costa", "Fischer", "Mensah"]
TITLES = ["VP Operations", "Director of Sales Ops", "Head of RevOps", "IT Manager", "CFO", "Procurement Lead"]


def seed(store: Store, rng_seed: int = 31) -> dict[str, int]:
    rng = random.Random(rng_seed)
    names = rng.sample([p + s for p in PREFIX for s in SUFFIX], 24)
    accounts = []
    for i, name in enumerate(names):
        suffix = next(s for s in SUFFIX if name.endswith(s))
        city, country = rng.choice(CITIES)
        accounts.append(store.insert("Account", {
            "Name": name,
            "Industry": INDUSTRY_BY_SUFFIX[suffix],
            "Type": rng.choice(["Prospect", "Customer - Direct", "Customer - Direct", "Customer - Channel", "Partner"]),
            "Website": "www." + name.lower().replace(" ", "") + ".example.com",
            "Phone": f"+1 617 555 01{i:02d}",
            "BillingCity": city,
            "BillingCountry": country,
            "AnnualRevenue": rng.choice([2, 5, 12, 25, 40, 75, 120]) * 1_000_000,
            "NumberOfEmployees": rng.choice([45, 120, 300, 800, 1500, 4200]),
            "External_Id__c": f"ERP-{1000 + i}",
        }))

    stages = list(STAGE_PROBABILITY)
    today = date(2026, 12, 1)
    for i in range(40):
        acct = rng.choice(accounts)
        stage = rng.choices(stages, weights=[6, 6, 5, 5, 4, 3, 4, 3, 5, 3])[0]
        store.insert("Opportunity", {
            "Name": f"{acct['Name']} - {rng.choice(['Platform', 'Expansion', 'Renewal', 'Pilot', 'Services'])}",
            "AccountId": acct["Id"],
            "StageName": stage,
            "Amount": rng.choice([12, 18, 25, 40, 60, 85, 120, 250]) * 1000,
            "CloseDate": (today + timedelta(days=rng.randint(-60, 120))).isoformat(),
            "Type": rng.choice(["New Business", "Existing Business - Upgrade", "Existing Business - Renewal"]),
            "LeadSource": rng.choice(["Web", "Partner Referral", "Trade Show", "Webinar", "Phone Inquiry"]),
            "NextStep": rng.choice(["Send proposal", "Security review", "Exec sponsor call", "Pricing approval", None]),
            "External_Id__c": f"OPP-{5000 + i}",
        })

    for i in range(30):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        company = rng.choice(names) if rng.random() < 0.3 else rng.choice(PREFIX) + rng.choice(SUFFIX)
        store.insert("Lead", {
            "FirstName": first, "LastName": last, "Company": company,
            "Title": rng.choice(TITLES),
            "Email": f"{first.lower()}.{last.lower()}{i}@example.org",
            "Phone": f"+1 512 555 01{i:02d}",
            "Status": rng.choice(["Open - Not Contacted", "Open - Not Contacted", "Working - Contacted",
                                  "Closed - Not Converted"]),
            "LeadSource": rng.choice(["Web", "Purchased List", "Trade Show", "Phone Inquiry"]),
            "Rating": rng.choice(["Hot", "Warm", "Cold", None]),
        })
    return store.counts()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Seed Forcefield CRM with synthetic data")
    ap.add_argument("--db", default=os.getenv("FORCEFIELD_DB_PATH", "./data/forcefield.db"))
    ap.add_argument("--reset", action="store_true", help="delete existing records first")
    args = ap.parse_args()
    s = Store(args.db)
    if args.reset:
        s.reset()
    print(seed(s))
