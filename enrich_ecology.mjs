#!/usr/bin/env node
/**
 * WA Dept. of Ecology Environmental & UST Enricher for Searsmont WA Contractor Ledger
 *
 * Cross-matches WA L&I commercial contractors (wa_contractor_leads) against:
 *   1. WA Ecology Active Regulated Underground Storage Tanks (USTs — WAC 173-360A mandatory pollution coverage)
 *      - TCP/Neighborhood/MapServer/5 (UstData, active=1) joined with
 *      - Authoritative/ECY/MapServer/1 (FacilitySiteInteractions, InteractionTypeCode='UST') for exact street addresses
 *   2. WA Ecology MTCA Contaminated & LUST Cleanup Sites
 *      - TCP/Neighborhood/MapServer/0 (CleanupSites)
 *      - Contaminants extracted from apps.ecology.wa.gov/cleanupsearch/site/<CleanupSiteId> for matched sites only
 *
 * Usage:
 *   node enrich_ecology.mjs --help
 *   node enrich_ecology.mjs --dry-run [--input-contractors <path>] [--out-json <path>]
 *   node enrich_ecology.mjs --apply   [--input-contractors <path>] [--out-json <path>]
 *
 * Env vars (when --input-contractors is omitted or --apply is used):
 *   SUPABASE_URL, SUPABASE_KEY (service_role key for writes)
 */

import fs from "node:fs";
import path from "node:path";

const ECOLOGY_CLEANUP_URL =
  "https://gis.ecology.wa.gov/serverext/rest/services/TCP/Neighborhood/MapServer/0/query";
const ECOLOGY_UST_ACTIVE_URL =
  "https://gis.ecology.wa.gov/serverext/rest/services/TCP/Neighborhood/MapServer/5/query";
const ECOLOGY_UST_ADDR_URL =
  "https://gis.ecology.wa.gov/serverext/rest/services/Authoritative/ECY/MapServer/1/query";

const STATUS_RANK = {
  "Awaiting Cleanup": 5,
  "Cleanup Started": 5,
  "Tracked by EPA": 5,
  "Cleanup Complete-Active O&M/Monitoring": 4,
  "Construction Complete-Performance Monitoring": 3,
  "No Further Action": 1,
};

function printHelp() {
  console.log(`
WA Dept. of Ecology UST & MTCA Cleanup Enricher (enrich_ecology.mjs)

Options:
  --help                         Show this help message
  --dry-run                      Match live Ecology layers against WA contractors without writing to Supabase
  --apply                        Patch matched records into Supabase public.wa_contractor_leads (requires SUPABASE_URL + SUPABASE_KEY)
  --input-contractors <file>     Read contractors from local JSON or MCP output file instead of Supabase REST
  --out-json <file>              Write full matched JSON payload to disk (default: ./ecology_matches.json)
  --skip-contaminants            Skip fetching contaminant details from cleanupsearch/site/<id>
`);
}

function normCity(s) {
  return String(s || "")
    .toUpperCase()
    .replace(/[^A-Z0-9\s]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function normZip5(s) {
  const m = String(s || "").match(/\b(\d{5})\b/);
  return m ? m[1] : "";
}

function normName(s) {
  if (!s) return "";
  let out = String(s)
    .toUpperCase()
    .replace(/&/g, " AND ")
    .replace(/[^A-Z0-9\s]/g, " ")
    .replace(/\b(LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED|LP|LLP|PLLC|PC|THE)\b/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  return out;
}

function isStrongName(n) {
  if (!n || n.length < 8) return false;
  const words = n.split(" ").filter(Boolean);
  if (words.length >= 2) return true;
  return n.length >= 11;
}

const DIR_MAP = {
  NORTH: "N",
  SOUTH: "S",
  EAST: "E",
  WEST: "W",
  NORTHEAST: "NE",
  NORTHWEST: "NW",
  SOUTHEAST: "SE",
  SOUTHWEST: "SW",
};

const SUFFIX_MAP = {
  STREET: "ST",
  AVENUE: "AVE",
  ROAD: "RD",
  DRIVE: "DR",
  BOULEVARD: "BLVD",
  LANE: "LN",
  COURT: "CT",
  PLACE: "PL",
  HIGHWAY: "HWY",
  PARKWAY: "PKWY",
  CIRCLE: "CIR",
  TERRACE: "TER",
  TRAIL: "TRL",
  ALLEY: "ALY",
  SQUARE: "SQ",
  LOOP: "LOOP",
  WAY: "WAY",
};

const RETAIL_NOISE_RX =
  /\b(FRED\s+MEYER|QFC|SAFEWAY|COSTCO|WALMART|TARGET|SAMS\s+CLUB|AMAZON\.?COM|CHEVRON|SHELL|ARCO|EXXON|MOBIL|7-?ELEVEN|CIRCLE\s+K|AMPM|JACKSONS|PILOT|FLYING\s+J|TEXACO|VALERO|CONOCO|PHILLIPS\s+66|SINCLAIR|MINI\s+MART|FUEL\s+CENTER|FM\s+FUEL|FOOD\s+MART|QUICK\s+STOP|GROCERY|SUPERMARKET|GENERAL\s+STORE|VILLAGE\s+VENDOR|DRY\s+CLEAN|USPS|POST\s+OFFICE|MARKET\s+SQUARE|RETAIL\s+PROPERTY|MOBILE\s+HOME|APARTMENTS?|SHOPPING\s+CENTER|MALL)\b/i;

const MULTI_TENANT_UNIT_RX =
  /\b(STE|SUITE|APT|APARTMENT|UNIT|PMB|SPC|SPACE|RM|ROOM)\b|#\s*[A-Z0-9-]+/i;

function hasNameTokenOverlap(contractorNormName, siteRawName) {
  const stop = new Set(["WASHINGTON", "SEATTLE", "TACOMA", "SPOKANE", "EVERETT", "BELLEVUE", "PACIFIC", "NORTHWEST", "WESTERN", "AMERICAN", "NATIONAL", "GENERAL", "PROPERTY", "BUILDING", "CENTER", "SERVICE", "SERVICES", "CONSTRUCTION", "CONTRACTING", "COMPANY", "ENTERPRISES", "GROUP", "SOLUTIONS", "SYSTEMS", "CUSTOM", "QUALITY", "PREMIER"]);
  const a = new Set(contractorNormName.split(" ").filter((w) => w.length >= 4 && !stop.has(w)));
  const b = new Set(normName(siteRawName).split(" ").filter((w) => w.length >= 4 && !stop.has(w)));
  for (const w of a) if (b.has(w)) return true;
  return false;
}

function normAddress(raw) {
  if (!raw) return "";
  let s = String(raw).toUpperCase().trim();
  // Reject PO Boxes, PMBs, General Delivery, and multi-tenant suites/apts/mailboxes
  if (/\b(P\s*\.?\s*O\s*\.?\s*BOX|PO\s+BOX|POST\s+OFFICE|PMB|GENERAL\s+DELIVERY)\b/.test(s)) return "";
  if (MULTI_TENANT_UNIT_RX.test(s)) return "";
  s = s.replace(/\b(BLDG|BUILDING|FL|FLOOR|LOT)\b.*$/, "");
  s = s.replace(/[^A-Z0-9\s]/g, " ").replace(/\s+/g, " ").trim();
  if (!/^\d+\s+[A-Z0-9]/.test(s)) return "";
  const tokens = s.split(" ").map((tok, i) => {
    if (i === 0) return tok;
    if (DIR_MAP[tok]) return DIR_MAP[tok];
    if (SUFFIX_MAP[tok]) return SUFFIX_MAP[tok];
    return tok;
  });
  // Require street number + at least 1 street token
  if (tokens.length < 2) return "";
  return tokens.join(" ");
}

async function fetchArcGisAll(baseUrl, where, outFields) {
  const all = [];
  let offset = 0;
  const pageSize = 2000;
  while (true) {
    const params = new URLSearchParams({
      where,
      outFields,
      returnGeometry: "false",
      resultOffset: String(offset),
      resultRecordCount: String(pageSize),
      f: "json",
    });
    const res = await fetch(`${baseUrl}?${params.toString()}`, {
      headers: { "User-Agent": "SearsmontRisk-EcologyEnricher/1.0" },
    });
    if (!res.ok) throw new Error(`ArcGIS HTTP ${res.status} on ${baseUrl}`);
    const data = await res.json();
    if (data.error) throw new Error(`ArcGIS error: ${data.error.message}`);
    const feats = data.features || [];
    for (const f of feats) all.push(f.attributes);
    if (!data.exceededTransferLimit && feats.length < pageSize) break;
    if (feats.length === 0) break;
    offset += feats.length;
  }
  return all;
}

async function loadContractors(inputPath) {
  if (inputPath) {
    const raw = fs.readFileSync(inputPath, "utf8");
    // Support raw JSON array OR wrapped MCP tool output {"result": "...[...]..."}
    let parsed;
    try {
      const top = JSON.parse(raw);
      if (Array.isArray(top)) {
        parsed = top;
      } else if (typeof top.result === "string") {
        const s = top.result.indexOf("[");
        const e = top.result.lastIndexOf("]");
        parsed = JSON.parse(top.result.slice(s, e + 1));
      }
    } catch {
      const s = raw.indexOf("[");
      const e = raw.lastIndexOf("]");
      parsed = JSON.parse(raw.slice(s, e + 1));
    }
    return parsed.map((r) => ({
      lic: r.lic || r.contractor_license_number,
      name: r.name || r.business_name || "",
      addr: r.addr || r.address || "",
      city: r.city || "",
      zip: r.zip || r.zip_code || "",
      spec: r.spec || r.specialty_description || "",
      gl: Number(r.gl || r.insurance_amount || 0),
    }));
  }

  const sbUrl = (process.env.SUPABASE_URL || "").replace(/\/$/, "");
  const sbKey = process.env.SUPABASE_KEY || "";
  if (!sbUrl || !sbKey) {
    throw new Error("Provide --input-contractors <file> or set SUPABASE_URL and SUPABASE_KEY.");
  }
  const headers = { apikey: sbKey, Authorization: `Bearer ${sbKey}` };
  const all = [];
  let offset = 0;
  const pageSize = 1000;
  while (true) {
    const url = `${sbUrl}/rest/v1/wa_contractor_leads?select=contractor_license_number,business_name,address,city,zip_code,specialty_description,insurance_amount&order=contractor_license_number.asc&limit=${pageSize}&offset=${offset}`;
    const res = await fetch(url, { headers });
    if (!res.ok) throw new Error(`Supabase fetch HTTP ${res.status}`);
    const rows = await res.json();
    if (!rows.length) break;
    for (const r of rows) {
      all.push({
        lic: r.contractor_license_number,
        name: r.business_name || "",
        addr: r.address || "",
        city: r.city || "",
        zip: r.zip_code || "",
        spec: r.specialty_description || "",
        gl: Number(r.insurance_amount || 0),
      });
    }
    if (rows.length < pageSize) break;
    offset += rows.length;
  }
  return all;
}

async function fetchSiteContaminants(cleanupSiteId) {
  try {
    const res = await fetch(`https://apps.ecology.wa.gov/cleanupsearch/site/${cleanupSiteId}`, {
      headers: { "User-Agent": "SearsmontRisk-EcologyEnricher/1.0" },
    });
    if (!res.ok) return "";
    const html = await res.text();
    // Parse structured SiteContaminants JSON array embedded in page
    const arrMatch = html.match(/"SiteContaminants"\s*:\s*(\[[\s\S]*?\])\s*,\s*"[A-Za-z]/);
    if (arrMatch) {
      try {
        const items = JSON.parse(arrMatch[1]);
        const byName = new Map();
        for (const it of items) {
          const cname = (it.ContaminantTypeDisplayName || "").trim();
          const status = (it.ContaminantStatusShortName || "").trim();
          if (!cname) continue;
          // Prioritize Confirmed (C) / Suspected (S) over Remediated/Below
          const score = status === "C" ? 3 : status === "S" ? 2 : 1;
          const prev = byName.get(cname) || 0;
          if (score > prev) byName.set(cname, score);
        }
        const ranked = [...byName.entries()]
          .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
          .map(([name]) => name);
        if (ranked.length > 0) return ranked.slice(0, 6).join(", ");
      } catch {
        // fall through to regex
      }
    }
    const found = new Set();
    for (const m of html.matchAll(/"ContaminantTypeDisplayName"\s*:\s*"([^"]{2,80})"/g)) {
      found.add(m[1].trim());
    }
    if (found.size > 0) return [...found].slice(0, 6).join(", ");
    const narr = html.match(/Contaminants of concern include ([^.<]{4,140})/i);
    if (narr) return narr[1].trim();
    return "";
  } catch {
    return "";
  }
}

async function runPool(items, concurrency, fn) {
  let idx = 0;
  const workers = Array.from({ length: Math.min(concurrency, items.length) }, async () => {
    while (idx < items.length) {
      const cur = items[idx++];
      await fn(cur);
    }
  });
  await Promise.all(workers);
}

async function main() {
  const args = process.argv.slice(2);
  if (args.includes("--help") || args.length === 0) {
    printHelp();
    return;
  }
  const dryRun = args.includes("--dry-run");
  const apply = args.includes("--apply");
  if (!dryRun && !apply) {
    console.error("Specify --dry-run or --apply (use --help for usage).");
    process.exit(1);
  }
  const getArg = (flag) => {
    const i = args.indexOf(flag);
    return i >= 0 ? args[i + 1] : null;
  };
  const inputPath = getArg("--input-contractors");
  const outPath = getArg("--out-json") || path.join(process.cwd(), "ecology_matches.json");
  const skipContam = args.includes("--skip-contaminants");

  console.log("[1/5] Loading WA contractor leads...");
  const contractors = await loadContractors(inputPath);
  console.log(`      Loaded ${contractors.length.toLocaleString()} WA contractors.`);

  // Build strict lookup maps (and detect shared multi-tenant addresses to suppress false matches)
  const addrCounts = new Map();
  for (const c of contractors) {
    const na = normAddress(c.addr);
    const nc = normCity(c.city);
    if (na && nc) {
      const k = `${na}|${nc}`;
      addrCounts.set(k, (addrCounts.get(k) || 0) + 1);
    }
  }
  const sharedAddrs = new Set([...addrCounts.entries()].filter(([, cnt]) => cnt > 3).map(([k]) => k));
  console.log(`      Identified ${sharedAddrs.size} shared multi-tenant/agent addresses (>3 contractors) to exclude from address-only matching.`);

  const byAddrCity = new Map();
  const byAddrZip = new Map();
  const byNameCity = new Map();
  const byLic = new Map();

  for (const c of contractors) {
    byLic.set(c.lic, c);
    const na = normAddress(c.addr);
    const nc = normCity(c.city);
    const nz = normZip5(c.zip);
    const nn = normName(c.name);
    const acKey = na && nc ? `${na}|${nc}` : "";

    if (acKey && !sharedAddrs.has(acKey)) {
      if (!byAddrCity.has(acKey)) byAddrCity.set(acKey, []);
      byAddrCity.get(acKey).push(c);
      if (nz) {
        const azKey = `${na}|${nz}`;
        if (!byAddrZip.has(azKey)) byAddrZip.set(azKey, []);
        byAddrZip.get(azKey).push(c);
      }
    }
    if (isStrongName(nn) && nc) {
      const nk = `${nn}|${nc}`;
      if (!byNameCity.has(nk)) byNameCity.set(nk, []);
      byNameCity.get(nk).push(c);
    }
  }

  console.log("[2/5] Fetching live WA Ecology Active USTs & Facility Addresses...");
  const [activeUsts, ustAddrRows] = await Promise.all([
    fetchArcGisAll(ECOLOGY_UST_ACTIVE_URL, "active=1", "ustSiteId,fsid,SiteName,active"),
    fetchArcGisAll(
      ECOLOGY_UST_ADDR_URL,
      "InteractionTypeCode='UST' AND InteractionStatusCode='A'",
      "FacilitySiteId,OriginalName,Line1Address,CityName,ZIPCode,ProgramFacilityName,ProgramSystemId"
    ),
  ]);
  const activeUstByFsid = new Map();
  for (const u of activeUsts) {
    if (u.fsid != null) activeUstByFsid.set(String(u.fsid), u);
  }
  console.log(`      Active operational USTs: ${activeUsts.length.toLocaleString()} | Active UST interactions w/ addresses: ${ustAddrRows.length.toLocaleString()}`);

  console.log("[3/5] Fetching live WA Ecology MTCA / LUST Cleanup Sites...");
  const cleanupSites = await fetchArcGisAll(
    ECOLOGY_CLEANUP_URL,
    "1=1",
    "CleanupSiteId,FacilitySiteId,CleanupSiteName,AlternateSiteNames,SiteStatus,SiteRank,HasInstitutionalControl,CurrentVCP,Address,City,ZipCode,County"
  );
  console.log(`      Loaded ${cleanupSites.length.toLocaleString()} MTCA / LUST cleanup sites.`);

  // Accumulate matches per contractor_license_number
  const matches = new Map();
  const ensureMatch = (c) => {
    if (!matches.has(c.lic)) {
      matches.set(c.lic, {
        contractor_license_number: c.lic,
        business_name: c.name,
        address: c.addr,
        city: c.city,
        specialty: c.spec,
        gl: c.gl,
        ecology_ust_active: false,
        ecology_ust_site_id: null,
        ecology_cleanup_status: null,
        ecology_cleanup_site_id: null,
        ecology_contaminants: null,
        ecology_match_basis: new Set(),
        _ustName: null,
        _cleanupName: null,
        _cleanupRank: 0,
      });
    }
    return matches.get(c.lic);
  };

  // --- Match Active Regulated USTs ---
  for (const row of ustAddrRows) {
    const fsid = row.FacilitySiteId != null ? String(row.FacilitySiteId) : "";
    const activeRec = activeUstByFsid.get(fsid);
    if (!activeRec) continue; // Only flag currently active regulated USTs (WAC 173-360A mandatory financial responsibility)

    const na = normAddress(row.Line1Address);
    const nc = normCity(row.CityName);
    const nz = normZip5(row.ZIPCode);
    const candNames = [row.OriginalName, row.ProgramFacilityName, activeRec.SiteName]
      .map(normName)
      .filter(isStrongName);

    const ustSiteId = String(activeRec.ustSiteId || row.ProgramSystemId || fsid);
    const siteLabel = activeRec.SiteName || row.OriginalName || "";

    const hitSet = new Map();
    const isRetailSite = RETAIL_NOISE_RX.test(siteLabel);
    if (na && nc && byAddrCity.has(`${na}|${nc}`)) {
      for (const c of byAddrCity.get(`${na}|${nc}`)) {
        if (!isRetailSite || hasNameTokenOverlap(normName(c.name), siteLabel)) {
          hitSet.set(c.lic, "UST_ADDRESS");
        }
      }
    } else if (na && nz && byAddrZip.has(`${na}|${nz}`)) {
      for (const c of byAddrZip.get(`${na}|${nz}`)) {
        if (!isRetailSite || hasNameTokenOverlap(normName(c.name), siteLabel)) {
          hitSet.set(c.lic, "UST_ADDRESS");
        }
      }
    }
    for (const cn of candNames) {
      if (nc && byNameCity.has(`${cn}|${nc}`)) {
        for (const c of byNameCity.get(`${cn}|${nc}`)) {
          const prev = hitSet.get(c.lic);
          hitSet.set(c.lic, prev && prev.includes("ADDRESS") ? "UST_ADDR+NAME" : "UST_NAME");
        }
      }
    }

    for (const [lic, basis] of hitSet.entries()) {
      const m = ensureMatch(byLic.get(lic));
      m.ecology_ust_active = true;
      if (!m.ecology_ust_site_id) m.ecology_ust_site_id = ustSiteId;
      if (!m._ustName) m._ustName = siteLabel;
      m.ecology_match_basis.add(basis);
    }
  }

  // --- Match MTCA / LUST Cleanup Sites ---
  for (const site of cleanupSites) {
    const na = normAddress(site.Address);
    const nc = normCity(site.City);
    const nz = normZip5(site.ZipCode);
    const altNames = String(site.AlternateSiteNames || "")
      .split(",")
      .map((x) => x.trim())
      .filter(Boolean);
    const candNames = [site.CleanupSiteName, ...altNames].map(normName).filter(isStrongName);
    const status = String(site.SiteStatus || "").trim() || "Unknown";
    const rank = STATUS_RANK[status] || 2;
    const csid = String(site.CleanupSiteId);

    const hitSet = new Map();
    const isRetailSite = RETAIL_NOISE_RX.test(site.CleanupSiteName || "");
    if (na && nc && byAddrCity.has(`${na}|${nc}`)) {
      for (const c of byAddrCity.get(`${na}|${nc}`)) {
        if (!isRetailSite || hasNameTokenOverlap(normName(c.name), site.CleanupSiteName || "")) {
          hitSet.set(c.lic, "MTCA_ADDRESS");
        }
      }
    } else if (na && nz && byAddrZip.has(`${na}|${nz}`)) {
      for (const c of byAddrZip.get(`${na}|${nz}`)) {
        if (!isRetailSite || hasNameTokenOverlap(normName(c.name), site.CleanupSiteName || "")) {
          hitSet.set(c.lic, "MTCA_ADDRESS");
        }
      }
    }
    for (const cn of candNames) {
      if (nc && byNameCity.has(`${cn}|${nc}`)) {
        for (const c of byNameCity.get(`${cn}|${nc}`)) {
          const prev = hitSet.get(c.lic);
          hitSet.set(c.lic, prev && prev.includes("ADDRESS") ? "MTCA_ADDR+NAME" : "MTCA_NAME");
        }
      }
    }

    for (const [lic, basis] of hitSet.entries()) {
      const m = ensureMatch(byLic.get(lic));
      if (rank > m._cleanupRank) {
        m._cleanupRank = rank;
        m.ecology_cleanup_status = status;
        m.ecology_cleanup_site_id = csid;
        m._cleanupName = site.CleanupSiteName || "";
      }
      m.ecology_match_basis.add(basis);
    }
  }

  const matchedList = [...matches.values()].map((m) => ({
    ...m,
    ecology_match_basis: [...m.ecology_match_basis].sort().join(","),
  }));

  console.log(`[4/5] Strict matching complete -> ${matchedList.length} WA contractors matched!`);

  // Fetch contaminants ONLY for unique matched CleanupSiteIds
  if (!skipContam) {
    const uniqueCsids = [...new Set(matchedList.map((m) => m.ecology_cleanup_site_id).filter(Boolean))];
    console.log(`      Fetching contaminants for ${uniqueCsids.length} matched CleanupSiteIds...`);
    const contamByCsid = new Map();
    await runPool(uniqueCsids, 8, async (csid) => {
      const c = await fetchSiteContaminants(csid);
      if (c) contamByCsid.set(csid, c);
    });
    for (const m of matchedList) {
      if (m.ecology_cleanup_site_id && contamByCsid.has(m.ecology_cleanup_site_id)) {
        m.ecology_contaminants = contamByCsid.get(m.ecology_cleanup_site_id);
      }
    }
    console.log(`      Populated contaminants on ${contamByCsid.size}/${uniqueCsids.length} cleanup sites.`);
  }

  // Summary metrics
  const ustCount = matchedList.filter((m) => m.ecology_ust_active).length;
  const cleanupTotal = matchedList.filter((m) => Boolean(m.ecology_cleanup_site_id)).length;
  const cleanupActive = matchedList.filter((m) => m.ecology_cleanup_status && m.ecology_cleanup_status !== "No Further Action").length;
  const cleanupNfa = matchedList.filter((m) => m.ecology_cleanup_status === "No Further Action").length;
  const bothCount = matchedList.filter((m) => m.ecology_ust_active && m.ecology_cleanup_site_id).length;

  const byStatus = {};
  for (const m of matchedList) {
    if (m.ecology_cleanup_status) {
      byStatus[m.ecology_cleanup_status] = (byStatus[m.ecology_cleanup_status] || 0) + 1;
    }
  }

  console.log("\n=== WA ECOLOGY DRY-RUN SUMMARY ===");
  console.log(`Total matched contractors : ${matchedList.length}`);
  console.log(`Active Regulated USTs     : ${ustCount}  (Mandatory WAC 173-360A Pollution Coverage)`);
  console.log(`MTCA / LUST Cleanup Sites : ${cleanupTotal}  (${cleanupActive} Active/Monitoring, ${cleanupNfa} Historic NFA)`);
  console.log(`Both Active UST + Cleanup : ${bothCount}`);
  console.log("Cleanup status breakdown  :", JSON.stringify(byStatus));

  fs.mkdirSync(path.dirname(path.resolve(outPath)), { recursive: true });
  fs.writeFileSync(outPath, JSON.stringify(matchedList, null, 2), "utf8");
  console.log(`\nSaved full match payload to: ${outPath}`);

  console.log("\n=== SAMPLE MATCHES (Top 15 — Active UST & Active Cleanup First) ===");
  const sortedPreview = [...matchedList].sort(
    (a, b) =>
      (b.ecology_ust_active ? 10 : 0) +
      b._cleanupRank -
      ((a.ecology_ust_active ? 10 : 0) + a._cleanupRank)
  );
  for (const m of sortedPreview.slice(0, 15)) {
    console.log(
      `  ${m.contractor_license_number} | ${m.business_name} (${m.city}) | UST=${m.ecology_ust_active ? m.ecology_ust_site_id : "no"} (${m._ustName || "-"}) | MTCA=${m.ecology_cleanup_status || "-"} #${m.ecology_cleanup_site_id || "-"} (${m._cleanupName || "-"}) | Basis=${m.ecology_match_basis} | Contam=${m.ecology_contaminants || "-"}`
    );
  }

  if (apply) {
    const sbUrl = (process.env.SUPABASE_URL || "").replace(/\/$/, "");
    const sbKey = process.env.SUPABASE_KEY || "";
    if (!sbUrl || !sbKey) {
      throw new Error("--apply requires SUPABASE_URL and SUPABASE_KEY (service_role) env vars.");
    }
    console.log(`\n[5/5] Applying ${matchedList.length} matched updates to Supabase...`);
    const headers = {
      apikey: sbKey,
      Authorization: `Bearer ${sbKey}`,
      "Content-Type": "application/json",
      Prefer: "return=minimal",
    };
    let ok = 0;
    await runPool(matchedList, 8, async (m) => {
      const url = `${sbUrl}/rest/v1/wa_contractor_leads?contractor_license_number=eq.${encodeURIComponent(m.contractor_license_number)}`;
      const res = await fetch(url, {
        method: "PATCH",
        headers,
        body: JSON.stringify({
          ecology_ust_active: m.ecology_ust_active,
          ecology_ust_site_id: m.ecology_ust_site_id,
          ecology_cleanup_status: m.ecology_cleanup_status,
          ecology_cleanup_site_id: m.ecology_cleanup_site_id,
          ecology_contaminants: m.ecology_contaminants,
        }),
      });
      if (!res.ok) {
        const txt = await res.text();
        throw new Error(`PATCH ${m.contractor_license_number} failed (${res.status}): ${txt}`);
      }
      ok++;
    });
    console.log(`[OK] Updated ${ok} rows in public.wa_contractor_leads.`);
  }
}

main().catch((err) => {
  console.error("FATAL:", err);
  process.exit(1);
});
