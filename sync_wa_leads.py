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


# Helper: Socrata GET with retry loop (never retries permanent 400 syntax errors)
def fetch_socrata(url, params, retries=3):
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, params=params, timeout=45)
            if resp.status_code == 400:
                print(f"Socrata 400 detail: {resp.text[:200]}")
                resp.raise_for_status()
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 400:
                raise
            if attempt == retries:
                raise
            wait = attempt * 5
            print(f"API hiccup ({e}). Retrying in {wait}s...")
            time.sleep(wait)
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


def norm_ubi(val):
    digits = "".join(c for c in str(val or "") if c.isdigit())
    return digits.zfill(9) if digits else ""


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
ubi_set = set()
print(f"Enriching {len(lic_list)} contractors from General Licensing...")
for i in range(0, len(lic_list), 100):
    chunk = lic_list[i:i + 100]
    in_clause = ",".join(f"'{x}'" for x in chunk)
    for g in fetch_socrata(
        "https://data.wa.gov/resource/m8qx-ubtq.json",
        {"$where": f"contractorlicensenumber in ({in_clause})", "$limit": 1000},
    ):
        lic = g.get("contractorlicensenumber")
        gen_by_lic[lic] = g
        u = norm_ubi(g.get("ubi"))
        if u:
            ubi_set.add(u)

# 5. Endpoint 3: SURETY BONDS (bond company & amount)
bond_by_lic = {}
print("Enriching surety bond records...")
for i in range(0, len(lic_list), 100):
    chunk = lic_list[i:i + 100]
    in_clause = ",".join(f"'{x}'" for x in chunk)
    try:
        for b in fetch_socrata(
            "https://data.wa.gov/resource/bzff-4fmt.json",
            {"$where": f"contractorlicensenumber in ({in_clause})", "$limit": 1000},
        ):
            bond_by_lic[b.get("contractorlicensenumber")] = b
    except Exception as e:
        print(f"Warning: Bond batch {i // 100 + 1} skipped ({e}).")

# 6. Endpoint 4: PUBLIC WORKS (matched via prime_contractor_ubi)
pw_by_ubi = {}
print("Fetching Public Works awards in bulk...")
try:
    offset = 0
    while True:
        pw_batch = fetch_socrata(
            "https://data.wa.gov/resource/qp8s-a5uf.json",
            {
                "$select": "prime_contractor_ubi,contract_total_amt,award_date",
                "$where": "award_date >= '2021-01-01T00:00:00.000'",
                "$limit": 50000,
                "$offset": offset,
            },
        )
        if not pw_batch:
            break
        for p in pw_batch:
            u = norm_ubi(p.get("prime_contractor_ubi"))
            if not u or u not in ubi_set:
                continue
            entry = pw_by_ubi.setdefault(u, {"count": 0, "volume": 0.0, "last_award": None})
            entry["count"] += 1
            entry["volume"] += parse_num(p.get("contract_total_amt")) or 0.0
            dt = parse_date(p.get("award_date"))
            if dt and (not entry["last_award"] or dt > entry["last_award"]):
                entry["last_award"] = dt
        if len(pw_batch) < 50000:
            break
        offset += 50000
    print(f"Matched Public Works history for {len(pw_by_ubi)} contractor UBIs.")
except Exception as e:
    print(f"Warning: Public Works bulk pull skipped ({e}).")

# 6B. Endpoint 5: FMCSA / USDOT COMPANY CENSUS (Active WA Fleets)
dot_by_phone = {}
dot_by_name_zip = {}
try:
    print("Fetching active WA fleets from FMCSA Company Census...")
    dot_rows = []
    offset = 0
    while True:
        batch = fetch_socrata(
            "https://data.transportation.gov/resource/az4n-8mr2.json",
            {
                "$select": "dot_number,legal_name,dba_name,phy_zip,phone,power_units,total_drivers,crgo_bldgmat,crgo_machlrg,crgo_construct",
                "$where": "phy_state = 'WA' AND status_code = 'A'",
                "$limit": 50000,
                "$offset": offset,
            },
        )
        if not batch:
            break
        dot_rows.extend(batch)
        if len(batch) < 50000:
            break
        offset += 50000

    active_fleets = 0
    for d in dot_rows:
        try:
            units = int(float(d.get("power_units") or 0))
        except (ValueError, TypeError):
            units = 0
        if units < 1:
            continue
        active_fleets += 1

        ph = norm_phone(d.get("phone"))
        if ph and (ph not in dot_by_phone or units > int(float(dot_by_phone[ph].get("power_units") or 0))):
            dot_by_phone[ph] = d

        z5 = str(d.get("phy_zip") or "").strip()[:5]
        for raw_n in (d.get("legal_name"), d.get("dba_name")):
            nn = norm_name(raw_n)
            if nn and z5:
                key = f"{nn}|{z5}"
                if key not in dot_by_name_zip or units > int(float(dot_by_name_zip[key].get("power_units") or 0)):
                    dot_by_name_zip[key] = d

    print(f"Indexed {active_fleets} active WA USDOT carriers with 1+ power units.")
except Exception as e:
    print(f"Warning: FMCSA enrichment skipped due to API error ({e}).")

# 7. Merge and map fields to Supabase
rows = []
fleet_matches = 0
for lic, ins in ins_by_lic.items():
    gen = gen_by_lic.get(lic, {})
    bond = bond_by_lic.get(lic, {})
    u = norm_ubi(gen.get("ubi"))
    pw = pw_by_ubi.get(u, {"count": 0, "volume": 0.0, "last_award": None})

    ins_amt = parse_num(ins.get("insuranceamt"))
    tier = "LARGE ($2M+ GL)" if ins_amt and ins_amt >= 2000000 else "MID-MARKET ($1M GL)"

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
        "insurance_agency": ins.get("insuranceagencyname") or ins.get("insuranceagency"),
        "waoic_id": str(ins.get("updatedby_waoic_id") or ins.get("createdby_waoic_id") or "") or None,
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
