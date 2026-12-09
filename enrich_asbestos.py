import os
import re
from datetime import datetime
from urllib.parse import unquote
import requests
from bs4 import BeautifulSoup

LNI_URL = "https://www.lni.wa.gov/licensing-permits/other-licenses-permits/asbestos-certification"
SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"]

HEADERS = {
    "apikey": SUPABASE_KEY,
    "Content-Type": "application/json",
    "Prefer": "return=minimal",
}
if SUPABASE_KEY.startswith("eyJ"):
    HEADERS["Authorization"] = f"Bearer {SUPABASE_KEY}"


def norm_name(name):
    if not name:
        return ""
    s = name.upper()
    s = re.sub(r"[^A-Z0-9\s]", " ", s)
    s = re.sub(r"\b(LLC|INC|INCORPORATED|CORP|CORPORATION|CO|LTD|LP|LLP|THE)\b", "", s)
    return " ".join(s.split())


def norm_phone(phone):
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    return digits[-10:] if len(digits) >= 10 else ""


def load_supabase_lookup():
    existing_lics = set()
    by_name = {}
    by_phone = {}
    offset = 0
    page_size = 1000

    while True:
        url = (
            f"{SUPABASE_URL}/rest/v1/wa_contractor_leads"
            f"?select=contractor_license_number,business_name,phone_number"
            f"&limit={page_size}&offset={offset}"
        )
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        rows = r.json()
        if not rows:
            break

        for row in rows:
            lic = row["contractor_license_number"].upper()
            existing_lics.add(lic)
            n = norm_name(row.get("business_name"))
            p = norm_phone(row.get("phone_number"))
            if n:
                by_name.setdefault(n, []).append(lic)
            if p:
                by_phone.setdefault(p, []).append(lic)

        if len(rows) < page_size:
            break
        offset += page_size

    return existing_lics, by_name, by_phone


def parse_city_state_zip(line):
    m = re.match(r"^(.+?),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)$", line.strip())
    if m:
        return m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
    return None, "WA", None


def fetch_asbestos_contractors():
    resp = requests.get(LNI_URL, timeout=30, headers={"User-Agent": "Mozilla/5.0"})
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    records = {}
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 3:
            continue

        text = " ".join(tr.get_text(" ", strip=True).split())
        cert_match = re.search(r"\b(ABCN\d+)\b", text)
        if not cert_match:
            continue

        cert_num = cert_match.group(1)

        # Grab LIC= from Verify link if present
        lic = None
        for a in tr.find_all("a", href=True):
            m = re.search(r"LIC=([^&\"']+)", a["href"], re.IGNORECASE)
            if m and m.group(1).strip():
                lic = unquote(m.group(1)).strip().upper()
                break

        # Parse td[0]: Business Name, Street Address, City/State/Zip
        col0_lines = [ln.strip() for ln in tds[0].get_text("\n", strip=True).splitlines() if ln.strip()]
        business_name = col0_lines[0] if col0_lines else None
        addr_lines = [ln for ln in col0_lines[1:] if not ln.upper().startswith("UBI") and not re.fullmatch(r"\d{9}", ln)]
        address = addr_lines[0] if len(addr_lines) >= 1 else None
        city, state, zip_code = parse_city_state_zip(addr_lines[-1]) if len(addr_lines) >= 2 else (None, "WA", None)

        # Parse td[1]: Contact Name, Phone, Email
        col1_lines = [ln.strip() for ln in tds[1].get_text("\n", strip=True).splitlines() if ln.strip()]
        principal_name = col1_lines[0] if col1_lines and not re.search(r"\d{3}-\d{3}-\d{4}", col1_lines[0]) else None
        phone_match = re.search(r"\b(\d{3}-\d{3}-\d{4})\b", tds[1].get_text(" ", strip=True))
        phone = phone_match.group(1) if phone_match else None

        email = None
        mailto = tds[1].find("a", href=re.compile(r"^mailto:", re.IGNORECASE))
        if mailto:
            email = mailto["href"].replace("mailto:", "").strip().lower()

        # Parse td[2]: Expiration date
        exp_date = None
        date_match = re.search(r"\b(\d{2}/\d{2}/\d{4})\b", tds[2].get_text(" ", strip=True))
        if date_match:
            try:
                exp_date = datetime.strptime(date_match.group(1), "%m/%d/%Y").strftime("%Y-%m-%d")
            except ValueError:
                pass

        records[cert_num] = {
            "lic": lic,
            "norm_name": norm_name(business_name),
            "norm_phone": norm_phone(phone),
            "asbestos_only": {
                "is_asbestos_certified": True,
                "asbestos_cert_num": cert_num,
                "asbestos_exp_date": exp_date,
                "asbestos_contact_email": email,
            },
            "full_row": {
                "contractor_license_number": lic or cert_num,
                "business_name": business_name,
                "principal_name": principal_name,
                "phone_number": phone,
                "address": address,
                "city": city,
                "state": state,
                "zip_code": zip_code,
                "license_status": "Active",
                "specialty_description": "ASBESTOS ABATEMENT CONTRACTOR",
                "is_asbestos_certified": True,
                "asbestos_cert_num": cert_num,
                "asbestos_exp_date": exp_date,
                "asbestos_contact_email": email,
            },
        }

    return records


def sync_to_supabase(records, existing_lics, by_name, by_phone):
    updated = 0
    new_rows = []
    seen_new_keys = set()

    for cert_num, data in records.items():
        matched_lics = []
        if data["lic"] and data["lic"] in existing_lics:
            matched_lics = [data["lic"]]
        elif data["norm_name"] and data["norm_name"] in by_name:
            matched_lics = by_name[data["norm_name"]]
        elif data["norm_phone"] and data["norm_phone"] in by_phone:
            matched_lics = by_phone[data["norm_phone"]]

        if matched_lics:
            for lic in matched_lics:
                url = f"{SUPABASE_URL}/rest/v1/wa_contractor_leads?contractor_license_number=eq.{lic}"
                r = requests.patch(url, headers=HEADERS, json=data["asbestos_only"], timeout=15)
                if r.status_code in (200, 204):
                    updated += 1
                else:
                    print(f"[WARN] Patch {lic} failed ({r.status_code}): {r.text[:150]}")
        else:
            key = data["full_row"]["contractor_license_number"]
            if key not in seen_new_keys:
                seen_new_keys.add(key)
                new_rows.append(data["full_row"])

    inserted = 0
    if new_rows:
        upsert_headers = {**HEADERS, "Prefer": "resolution=merge-duplicates,return=minimal"}
        url = f"{SUPABASE_URL}/rest/v1/wa_contractor_leads?on_conflict=contractor_license_number"
        r = requests.post(url, headers=upsert_headers, json=new_rows, timeout=30)
        if r.status_code in (200, 201, 204):
            inserted = len(new_rows)
        else:
            print(f"[WARN] Bulk insert failed ({r.status_code}): {r.text[:250]}")

    print(f"Done. Parsed {len(records)} L&I asbestos contractors -> Updated {updated} existing | Inserted {inserted} new.")


if __name__ == "__main__":
    existing_lics, by_name, by_phone = load_supabase_lookup()
    print(f"Loaded {len(existing_lics)} existing license numbers from Supabase.")
    contractors = fetch_asbestos_contractors()
    print(f"Found {len(contractors)} certified asbestos contractors on L&I.")
    sync_to_supabase(contractors, existing_lics, by_name, by_phone)
