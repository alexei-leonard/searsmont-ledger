import os
import time
import requests
from datetime import datetime, timedelta
from supabase import create_client

# 1. Connect to Supabase using GitHub Secrets
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


# Helper: Socrata GET with 3-attempt retry loop
def fetch_socrata(url, params, retries=3):
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, params=params, timeout=45)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            if attempt == retries:
                raise
            wait = attempt * 5
            print(f"API hiccup ({e}). Retrying in {wait}s...")
            time.sleep(wait)


def parse_date(val):
    return str(val)[:10] if val else None


def parse_num(val):
    try:
        return float(val) if val not in (None, "") else None
    except (ValueError, TypeError):
        return None


# 2. Calculate 90 to 120 days from today (complex/E&S renewal window)
today = datetime.now()
start_date = (today + timedelta(days=90)).strftime("%Y-%m-%dT00:00:00.000")
end_date = (today + timedelta(days=120)).strftime("%Y-%m-%dT23:59:59.000")

# 3. Endpoint 1: INSURANCE ($1M+ GL expiring in 90-120 days)
print(f"Fetching $1M+ WA policies expiring {start_date[:10]} to {end_date[:10]}...")
ins_data = fetch_socrata(
    "https://data.wa.gov/resource/ciwg-agsx.json",
    {
        "$where": (
            f"insuranceamt >= 1000000 "
            f"AND expirationdate >= '{start_date}' "
            f"AND expirationdate <= '{end_date}' "
            f"AND canceldate IS NULL"
        ),
        "$limit": 15000,
    },
)
print(f"Found {len(ins_data)} matching $1M+ insurance policies.")

ins_by_lic = {}
for r in ins_data:
    lic = r.get("contractorlicensenumber")
    if lic:
        ins_by_lic[lic] = r

lic_list = list(ins_by_lic.keys())

# 4. Endpoint 2: GENERAL LICENSING (contact, trade, license effective date, UBI)
gen_by_lic = {}
print(f"Enriching {len(lic_list)} contractors from General Licensing...")
for i in range(0, len(lic_list), 100):
    chunk = lic_list[i:i + 100]
    in_clause = ",".join(f"'{x}'" for x in chunk)
    for g in fetch_socrata(
        "https://data.wa.gov/resource/m8qx-ubtq.json",
        {"$where": f"contractorlicensenumber in ({in_clause})", "$limit": 1000},
    ):
        gen_by_lic[g.get("contractorlicensenumber")] = g

# 5. Endpoint 3: SURETY BONDS (bond company & amount)
bond_by_lic = {}
print("Enriching surety bond records...")
for i in range(0, len(lic_list), 100):
    chunk = lic_list[i:i + 100]
    in_clause = ",".join(f"'{x}'" for x in chunk)
    for b in fetch_socrata(
        "https://data.wa.gov/resource/bzff-4fmt.json",
        {"$where": f"contractorlicensenumber in ({in_clause})", "$limit": 1000},
    ):
        bond_by_lic[b.get("contractorlicensenumber")] = b

# 6. Endpoint 4: PUBLIC WORKS (joined by UBI)
ubi_by_lic = {}
for lic, gen in gen_by_lic.items():
    raw_ubi = str(gen.get("ubi") or "").strip()
    digits = "".join(c for c in raw_ubi if c.isdigit())
    if digits:
        ubi_by_lic[lic] = str(int(digits))

ubi_list = list(set(ubi_by_lic.values()))
pw_stats = {}
print(f"Aggregating Public Works contract volume for {len(ubi_list)} UBIs...")
for i in range(0, len(ubi_list), 50):
    chunk = ubi_list[i:i + 50]
    in_clause = ",".join(chunk)
    pw_rows = fetch_socrata(
        "https://data.wa.gov/resource/qp8s-a5uf.json",
        {
            "$select": "prime_contractor_ubi, count(*) as pw_count, sum(contract_total_amt) as pw_vol, max(award_date) as last_award",
            "$where": f"prime_contractor_ubi in ({in_clause})",
            "$group": "prime_contractor_ubi",
            "$limit": 1000,
        },
    )
    for p in pw_rows:
        u = p.get("prime_contractor_ubi")
        if u is not None:
            pw_stats[str(int(float(u)))] = {
                "count": int(float(p.get("pw_count") or 0)),
                "volume": float(p.get("pw_vol") or 0),
                "last_award": parse_date(p.get("last_award")),
            }

# 7. Merge and map fields to Supabase
rows = []
for lic, ins in ins_by_lic.items():
    gen = gen_by_lic.get(lic, {})
    bond = bond_by_lic.get(lic, {})
    pw = pw_stats.get(ubi_by_lic.get(lic), {"count": 0, "volume": 0.0, "last_award": None})

    ins_amt = parse_num(ins.get("insuranceamt"))
    tier = "LARGE ($2M+ GL)" if ins_amt and ins_amt >= 2000000 else "MID-MARKET ($1M GL)"

    rows.append({
        "contractor_license_number": lic,
        "business_name": ins.get("businessname") or gen.get("businessname"),
        "principal_name": gen.get("primaryprincipalname"),
        "specialty_code": gen.get("specialtycode1"),
        "specialty_description": gen.get("specialtycode1desc"),
        "phone_number": gen.get("phonenumber"),
        "address": gen.get("address1"),
        "city": gen.get("city"),
        "state": gen.get("state", "WA"),
        "zip_code": gen.get("zip"),
        "license_status": ins.get("licensestatusdesc") or ins.get("licensestatus"),
        "license_effective_date": parse_date(gen.get("contractorlicenseeffectivedate") or gen.get("effectivedate")),
        "insurance_carrier": ins.get("insurancecompany"),
        "insurance_agency": ins.get("insuranceagency") or ins.get("agencyname"),
        "insurance_amount": ins_amt,
        "insurance_effective_date": parse_date(ins.get("effectivedate")),
        "insurance_expiration_date": parse_date(ins.get("expirationdate")),
        "bond_company": bond.get("bondcompany") or bond.get("bondcompanyname"),
        "bond_amount": parse_num(bond.get("bondamt") or bond.get("bondamount")),
        "public_works_count": pw["count"],
        "public_works_total_volume": pw["volume"],
        "last_award_date": pw["last_award"],
        "target_tier": tier,
    })

# 8. Upsert into Supabase in batches of 500
print(f"Upserting {len(rows)} enriched leads into Supabase...")
for i in range(0, len(rows), 500):
    batch = rows[i:i + 500]
    supabase.table("wa_contractor_leads").upsert(batch).execute()
    print(f"Upserted batch {i // 500 + 1} ({len(batch)} rows)...")

print("Done! WA Renewal Ledger sync complete.")
