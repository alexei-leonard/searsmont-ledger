import os
import re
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


def norm_phone(val):
    digits = "".join(c for c in str(val or "") if c.isdigit())
    return digits[-10:] if len(digits) >= 10 else ""


def norm_name(val):
    s = re.sub(r"[^A-Z0-9 ]", "", str(val or "").upper())
    for suffix in (" LLC", " INC", " CORP", " CO", " LTD", " LP", " LLP"):
        if s.endswith(suffix):
            s = s[: -len(suffix)].strip()
    return " ".join(s.split())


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

# 6. Endpoint 4: PUBLIC WORKS (job count, total dollar volume, last award date)
pw_stats = {}
print("Aggregating Public Works contract volume...")
for i in range(0, len(lic_list), 50):
    chunk = lic_list[i:i + 50]
    in_clause = ",".join(f"'{x}'" for x in chunk)
    try:
        pw_rows = fetch_socrata(
            "https://data.wa.gov/resource/qp8s-a5uf.json",
            {
                "$select": "contractorlicensenumber,awardamount,awarddate",
                "$where": f"contractorlicensenumber in ({in_clause})",
                "$limit": 5000,
            },
        )
        for p in pw_rows:
            lic = p.get("contractorlicensenumber")
            if not lic:
                continue
            entry = pw_stats.setdefault(lic, {"count": 0, "volume": 0.0, "last_award": None})
            entry["count"] += 1
            entry["volume"] += parse_num(p.get("awardamount")) or 0.0
            dt = parse_date(p.get("awarddate"))
            if dt and (not entry["last_award"] or dt > entry["last_award"]):
                entry["last_award"] = dt
    except Exception as e:
        print(f"Warning: Public Works batch {i // 50 + 1} skipped ({e}).")

# 6B. Endpoint 5: FMCSA / USDOT COMPANY CENSUS (Active WA Fleets)
dot_by_phone = {}
dot_by_name_zip = {}
try:
    print("Fetching active WA fleets from FMCSA Company Census...")
    dot_rows = fetch_socrata(
        "https://data.transportation.gov/resource/az4n-8mr2.json",
        {
            "$select": "dot_number,legal_name,dba_name,phy_zip,telephone,power_units,total_drivers,crgo_bldgmat,crgo_machlrg,crgo_construct",
            "$where": "phy_state = 'WA' AND power_units > '0'",
            "$limit": 50000,
        },
    )
    for d in dot_rows:
        try:
            units = int(float(d.get("power_units") or 0))
        except (ValueError, TypeError):
            units = 0
        if units < 1:
            continue

        ph = norm_phone(d.get("telephone"))
        if ph and (ph not in dot_by_phone or units > int(float(dot_by_phone[ph].get("power_units") or 0))):
            dot_by_phone[ph] = d

        z5 = str(d.get("phy_zip") or "").strip()[:5]
        for raw_n in (d.get("legal_name"), d.get("dba_name")):
            nn = norm_name(raw_n)
            if nn and z5:
                key = f"{nn}|{z5}"
                if key not in dot_by_name_zip or units > int(float(dot_by_name_zip[key].get("power_units") or 0)):
                    dot_by_name_zip[key] = d

    print(f"Indexed {len(dot_rows)} active WA USDOT carriers.")
except Exception as e:
    print(f"Warning: FMCSA enrichment skipped due to API error ({e}). Continuing with WA data...")

# 7. Merge and map fields to Supabase
rows = []
fleet_matches = 0
for lic, ins in ins_by_lic.items():
    gen = gen_by_lic.get(lic, {})
    bond = bond_by_lic.get(lic, {})
    pw = pw_stats.get(lic, {"count": 0, "volume": 0.0, "last_award": None})

    ins_amt = parse_num(ins.get("insuranceamt"))
    tier = "LARGE ($2M+ GL)" if ins_amt and ins_amt >= 2000000 else "MID-MARKET ($1M GL)"

    # Match FMCSA fleet by 10-digit phone or normalized business name + 5-digit ZIP
    biz_name = ins.get("businessname") or gen.get("businessname")
    c_phone = norm_phone(gen.get("phonenumber"))
    c_zip = str(gen.get("zip") or "").strip()[:5]
    c_name = norm_name(biz_name)
    dot_hit = dot_by_phone.get(c_phone) or dot_by_name_zip.get(f"{c_name}|{c_zip}")

    usdot_num = str(dot_hit.get("dot_number")) if dot_hit else None
    power_units = int(float(dot_hit.get("power_units") or 0)) if dot_hit else 0
    total_drivers = int(float(dot_hit.get("total_drivers") or 0)) if dot_hit else 0

    cargo_tags = []
    if dot_hit:
        fleet_matches += 1
        if dot_hit.get("crgo_construct") == "X":
            cargo_tags.append("Construction")
        if dot_hit.get("crgo_machlrg") == "X":
            cargo_tags.append("Heavy Machinery")
        if dot_hit.get("crgo_bldgmat") == "X":
            cargo_tags.append("Building Materials")
    fleet_cargo = ", ".join(cargo_tags) if cargo_tags else None

    rows.append({
        "contractor_license_number": lic,
        "business_name": biz_name,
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
        "usdot_number": usdot_num,
        "power_units": power_units,
        "total_drivers": total_drivers,
        "fleet_cargo": fleet_cargo,
    })

print(f"Matched {fleet_matches} contractors with active USDOT/FMCSA fleets.")

# 8. Upsert into Supabase in batches of 500
print(f"Upserting {len(rows)} enriched leads into Supabase...")
for i in range(0, len(rows), 500):
    batch = rows[i:i + 500]
    supabase.table("wa_contractor_leads").upsert(batch).execute()
    print(f"Upserted batch {i // 500 + 1} ({len(batch)} rows)...")

print("Done! WA Renewal Ledger sync complete.")
