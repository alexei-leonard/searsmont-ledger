import os
import re
import time
import requests
from supabase import create_client

SUPABASE_URL = os.environ.get("SUPABASE_URL") or "https://jhisabcjarskgttboyti.supabase.co"
SUPABASE_SERVICE_KEY = (
    os.environ.get("SUPABASE_SERVICE_KEY")
    or os.environ.get("WA_SUPABASE_SERVICE_KEY")
    or os.environ.get("SUPABASE_KEY")
)
TABLE_NAME = "wa_contractor_leads"
PK_COL = "contractor_license_number"
FMCSA_API = "https://data.transportation.gov/resource/az4n-8mr2.json"

if not SUPABASE_SERVICE_KEY:
    raise RuntimeError("Missing Supabase service key in GitHub Actions secrets (set SUPABASE_SERVICE_KEY).")


def clean_dot(val) -> str:
    if val is None:
        return ""
    s = re.sub(r"\.0$", "", str(val).strip())
    return re.sub(r"\D", "", s).lstrip("0")


def to_int(val) -> int:
    try:
        return int(float(val or 0))
    except (ValueError, TypeError):
        return 0


sb = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)

print("1/3 Fetching USDOT-linked WA contractors from Supabase...")
rows, offset = [], 0
while True:
    res = (
        sb.table(TABLE_NAME)
        .select(f"{PK_COL},usdot_number,power_units,prev_power_units")
        .not_.is_("usdot_number", "null")
        .range(offset, offset + 999)
        .execute()
    )
    batch = res.data or []
    rows.extend(batch)
    if len(batch) < 1000:
        break
    offset += 1000

dot_set = {clean_dot(r.get("usdot_number")) for r in rows}
dot_list = sorted(d for d in dot_set if d)
print(f"   Found {len(rows):,} rows ({len(dot_list):,} unique USDOT numbers).")

print("2/3 Querying FMCSA Company Census (az4n-8mr2)...")
fmcsa_map = {}
req_headers = {"User-Agent": "SearsmontRisk-WeeklySync/1.1"}
socrata_token = os.environ.get("SOCRATA_APP_TOKEN")
if socrata_token:
    req_headers["X-App-Token"] = socrata_token

BATCH_SIZE = 75
failed_batches = 0
consecutive_failures = 0
for i in range(0, len(dot_list), BATCH_SIZE):
    batch_num = i // BATCH_SIZE + 1
    batch = dot_list[i:i + BATCH_SIZE]
    in_clause = ",".join(batch)
    batch_ok = False

    for attempt in range(3):
        try:
            r = requests.get(
                FMCSA_API,
                params={"$where": f"dot_number in ({in_clause})", "$limit": 5000},
                headers=req_headers,
                timeout=(10, 30),
            )
        except requests.RequestException as exc:
            wait = 5 * (attempt + 1)
            print(f"   Batch {batch_num} network/timeout error ({exc.__class__.__name__}), sleeping {wait}s...")
            time.sleep(wait)
            continue

        if r.status_code in (429, 500, 502, 503, 504):
            wait = 5 * (attempt + 1)
            print(f"   Batch {batch_num} HTTP {r.status_code}, sleeping {wait}s...")
            time.sleep(wait)
            continue

        if r.ok:
            for item in r.json():
                dot = clean_dot(item.get("dot_number"))
                if dot:
                    fmcsa_map[dot] = {
                        "units": to_int(item.get("power_units") or item.get("nbr_power_unit")),
                        "drivers": to_int(item.get("total_drivers") or item.get("driver_total") or item.get("drivers")),
                        "mileage": to_int(item.get("mcs150_mileage") or item.get("mileage")),
                    }
            batch_ok = True
        else:
            print(f"   Warning batch {batch_num}: HTTP {r.status_code} {r.text[:140]}")
        break

    if not batch_ok:
        failed_batches += 1
        consecutive_failures += 1
        print(f"   Skipping batch {batch_num} after retries (FMCSA Socrata unavailable).")
        if consecutive_failures >= 2:
            print("   Circuit breaker tripped (2 consecutive failed batches) — skipping remaining FMCSA batches.")
            break
    else:
        consecutive_failures = 0
    time.sleep(2.5)

print(f"   Matched {len(fmcsa_map):,} / {len(dot_list):,} live USDOT records (failed batches: {failed_batches}).")

print("3/3 Computing fleet deltas and upserting to Supabase...")
updates = []
growth_count = 0
for row in rows:
    pk_val = row.get(PK_COL)
    if not pk_val:
        continue
    fm = fmcsa_map.get(clean_dot(row.get("usdot_number")))
    if not fm:
        continue

    old_u = to_int(row.get("power_units"))
    prev_u = row.get("prev_power_units")
    # Preserve existing baseline so growth signals persist until you deliberately reset baselines
    base = to_int(prev_u) if prev_u is not None else old_u
    delta = fm["units"] - base
    if delta > 0:
        growth_count += 1

    updates.append({
        PK_COL: pk_val,
        "power_units": fm["units"],
        "prev_power_units": base,
        "power_units_delta": delta,
        "driver_total": fm["drivers"],
        "mcs150_mileage": fm["mileage"],
    })

for i in range(0, len(updates), 500):
    sb.table(TABLE_NAME).upsert(updates[i:i + 500], on_conflict=PK_COL).execute()

print(f"DONE! Synced {len(updates):,} fleets ({growth_count:,} showing net power-unit growth).")
print("4/4 Updating monthly WA carrier appetite snapshot...")
snap_res = sb.rpc("take_wa_carrier_snapshot").execute()
print(f"   Logged {snap_res.data:,} carrier/trade appetite buckets for current month.")
