I found the exact reasons why your app failed to code these ONE (Ocean Network
Express) manifests properly:

Root Causes in the Current Code

1.  parse_one searches the entire PDF for 5b.Port of discharge instead of
    per-page headers

      - On this ONE layout (OUTWARD FOREIGN CARGO MANIFEST), 5b.Port of
        discharge and Final destination are in the top header of each page, not
        inside each B/L row.
      - When parse_one didn't find them inside a B/L chunk, it fell back to
        searching pdf_text from Page 1—causing later B/Ls (NG-APAPA, NG-LEKKI,
        IN-KOLKATA, JP-NAGOYA, TH-LAT KRABANG, etc.) to inherit Page 1's port
        (CN-NINGBO, ZHEJIANG) or fail with "DURBAN"/"OH".

2.  Weight column (1) 164,340.00 (362,303.96 LBS)) wasn't matched

      - parse_one required KGS or MT immediately after the number (1) 3,281.80
        KGS). In this manifest, the gross weight column has 1) 164,340.00
        (362,303.96 LBS) (with ( ... LBS) instead of KGS), and B/Ls without
        TOTAL GROSS WEIGHT: in the description box (e.g.,
        pages 3, 4, 5, 8, 13, 14, 15, 18) ended up with tonnage = 0.0 and were
        silently dropped.
      - Also, GROSS WEIGHT - 56,080.00 (with a hyphen instead of :) on page 3
        wasn't matched.

3.  1.Name of ship regex failed on CHIBA C 637E and EA JERSEY 036E

      - In flattened text, 1.Name of ship 2.Port where report is mode Vessel IMO
        No. Page No. CHIBA C 637E 9492713 1 puts other header labels between
        1.Name of ship and the vessel name, and the 3-digit voyage codes (637E,
        036E) weren't stripped by \b\d{4}[A-Z]?\b.

4.  B/L chunking & multi-page B/Ls

      - parse_one required ONEY... at the very start of a line
        ((?:^|\n)\s*ONEY...), and stopped chunks at \n\s*OUTWARD, which breaks
        when columns merge on the same horizontal line or when a B/L spans
        multiple pages (e.g., ONEYTEMG01159400 across pages 4–5).

5.  Commodity & Port Mapping gaps uncovered by these two PDFs

      - MONOCRYSTALLINE SILICON WAFER (pages 4–5) matched "WAFER" in LPE
        (biscuits/wafers) instead of LME (solar/electronic components).
      - ALUMINIUM ALLOY ADC-12 (page 13, HS 7601.20) missed LAL because LAL only
        checked for "INGOT" or "WIRE".
      - PALM ACID OIL (page 10, HS 38231900) missed LCH because parse_one
        stopped extracting description before HS CODE and didn't pass hs_code to
        classify_commodity, causing "OIL" to fall into LPE.
      - PPCP REGRIND (page 11, HS 3902 1000) and POLYESTER STAPLE FIBRE (page 8)
        were missing rules in LCH / LPE.
      - resolve_port_info stripped country prefixes like IN-, JP-, MY-, TH-, CN-
        before checking PORT_MAP, discarding the country info for ports not
        listed in PORT_MAP (KOLKATA, NAGOYA, PASIR GUDANG, LAT KRABANG,
        SANSHAN).

What I Fixed in the Updated Code Below

  - Column- & page-aware ONE parser (parse_one): Uses PyMuPDF word coordinates
    (pages_words) to cleanly separate Shipper/Consignee, B/L. NO.,
    Marks/Containers, Description, and 1)Gross WGT-KGS columns without column
    bleeding, reads 1.Name of ship, 5b.Port of discharge, and Final destination
    from each page's header, and stitches multi-page B/Ls together (while
    keeping full OCR/text fallback for scanned PDFs and older ONE layouts).
  - Empty containers: Strictly ignores EMPTY CONTAINER (ONE) and .00 weight
    rows.
  - Preserved ISO port prefixes + added ports: Keeps IN-, JP-, MY-, TH-, CN-,
    etc. as a fallback in resolve_port_info, and adds KOLKATA, NAGOYA, PASIR
    GUDANG, LAT KRABANG, and SANSHAN to PORT_MAP.
  - Commodity fixes: Passes extracted HS CODE in parse_one, classifies SILICON
    WAFER/MONOCRYSTALLINE as LME, ALUMINIUM ALLOY / HS 7601 as LAL, PPCP REGRIND
    / PALM ACID OIL / HS 3902 as LCH, and POLYESTER STAPLE FIBRE as LPE.
  - Carrier router fix: Prevents Maersk manifests on slot-chartered CMA CGM
    vessels from being misrouted to parse_cma_cgm.

Complete Updated Code

Replace your existing script with this updated version:

import streamlit as st
import pandas as pd
import fitz  # PyMuPDF
from PIL import Image
import pytesseract
import re
import io
import requests
from datetime import datetime

st.set_page_config(page_title="Ghana Export Manifest Auto-Coder", layout="wide")

# ==========================================
# 0. SECURITY GATE
# ==========================================

def get_access_password() -> str:
    try:
        return st.secrets["ACCESS_PASSWORD"]
    except Exception:
        return "GsaMeta@123"

def check_password():
    if st.session_state.get("password_correct"):
        return True

    st.subheader("🔒 Manifest Coding System - Restricted Access")
    with st.form("login_form"):
        pwd = st.text_input("Enter Office Access Password:", type="password")
        submitted = st.form_submit_button("Enter", type="primary")

    if submitted:
        if pwd == get_access_password():
            st.session_state["password_correct"] = True
            st.rerun()
        else:
            st.error("❌ Incorrect password. Access denied.")
    return False

if not check_password():
    st.stop()

# ==========================================
# 1. MASTER KNOWLEDGE BASE & GEOGRAPHY MAP
# ==========================================

COUNTRY_MAP = {
    "NIGERIA": ("NG", "AF"), "TOGO": ("TG", "AF"), "BENIN": ("BN", "AF"),
    "GHANA": ("GH", "AF"), "COTE D'IVOIRE": ("IV", "AF"), "IVORY COAST": ("IV", "AF"),
    "BURKINA FASO": ("BF", "AF"), "NIGER": ("NR", "AF"), "MALI": ("ML", "AF"),
    "SENEGAL": ("SN", "AF"), "SOUTH AFRICA": ("SA", "AF"), "CAMEROON": ("CM", "AF"),
    "CONGO": ("CG", "AF"), "GABON": ("GA", "AF"), "GUINEA": ("GN", "AF"),
    "SIERRA LEONE": ("SL", "AF"), "LIBERIA": ("LB", "AF"), "MAURITANIA": ("MR", "AF"),
    "EGYPT": ("EY", "AF"), "MOROCCO": ("MC", "AF"), "ALGERIA": ("AG", "AF"),
    "TUNISIA": ("TS", "AF"), "LIBYA": ("LY", "AF"), "TANZANIA": ("TZ", "AF"),
    "KENYA": ("KY", "AF"), "ANGOLA": ("OH", "AF"), "MOZAMBIQUE": ("MZ", "AF"),
    "NAMIBIA": ("OH", "AF"), "MADAGASCAR": ("OH", "AF"), "GAMBIA": ("GM", "AF"),

    "UNITED KINGDOM": ("UK", "UK"), "UK": ("UK", "UK"), "ENGLAND": ("UK", "UK"),
    "SCOTLAND": ("UK", "UK"), "IRELAND": ("IR", "UK"),

    "NETHERLANDS": ("NL", "CT"), "HOLLAND": ("NL", "CT"), "BELGIUM": ("BG", "CT"),
    "GERMANY": ("GR", "CT"), "FRANCE": ("FR", "CT"), "POLAND": ("PL", "CT"),
    "DENMARK": ("DK", "CT"), "SWEDEN": ("SE", "CT"), "NORWAY": ("NW", "CT"),
    "FINLAND": ("FL", "CT"), "ESTONIA": ("ET", "CT"), "LATVIA": ("LV", "CT"),
    "LITHUANIA": ("LT", "CT"), "UKRAINE": ("UE", "CT"), "RUSSIA": ("RU", "CT"),
    "RUSSIAN": ("RU", "CT"),

    "SPAIN": ("SP", "ME"), "ITALY": ("IT", "ME"), "GREECE": ("GC", "ME"),
    "PORTUGAL": ("PG", "ME"), "TURKEY": ("TU", "ME"), "TURKIYE": ("TU", "ME"),
    "CYPRUS": ("CY", "ME"), "ROMANIA": ("RM", "ME"), "BULGARIA": ("BU", "ME"),
    "CANARY ISLANDS": ("CI", "ME"), "SYRIA": ("SY", "ME"),

    "INDIA": ("IN", "FE"), "CHINA": ("CH", "FE"), "JAPAN": ("JP", "FE"),
    "SOUTH KOREA": ("SK", "FE"), "KOREA": ("SK", "FE"), "VIETNAM": ("VT", "FE"),
    "MALAYSIA": ("MY", "FE"), "INDONESIA": ("ID", "FE"), "THAILAND": ("TH", "FE"),
    "SINGAPORE": ("SG", "FE"), "TAIWAN": ("TW", "FE"), "HONG KONG": ("HK", "FE"),
    "HONGKONG": ("HK", "FE"), "PAKISTAN": ("PK", "FE"), "BANGLADESH": ("BD", "FE"),
    "SRI LANKA": ("SR", "FE"), "PHILIPPINES": ("PH", "FE"),

    "UNITED STATES": ("US", "NA"), "USA": ("US", "NA"), "CANADA": ("CN", "NA"),

    "BRAZIL": ("BZ", "OH"), "ARGENTINA": ("AR", "OH"), "AUSTRALIA": ("AU", "OH"),
    "NEW ZEALAND": ("NZ", "OH"), "UNITED ARAB EMIRATES": ("AE", "OH"), "UAE": ("AE", "OH"),
    "DUBAI": ("AE", "OH"), "SAUDI ARABIA": ("SB", "OH"), "JORDAN": ("JD", "OH"),
    "ISRAEL": ("IL", "OH"), "GUYANA": ("GY", "OH")
}

PORT_MAP = {
    "LOME": ("LM", "TG", "AF"), "COTONOU": ("CU", "BN", "AF"), "ABIDJAN": ("AJ", "IV", "AF"),
    "LAGOS": ("LG", "NG", "AF"), "TINCAN": ("LG", "NG", "AF"), "APAPA": ("OH", "NG", "AF"),
    "LEKKI": ("OH", "NG", "AF"), "ONNE": ("OH", "NG", "AF"), "PORT HARCOURT": ("OH", "NG", "AF"),
    "DAKAR": ("DA", "SN", "AF"), "POINTE NOIRE": ("OH", "CG", "AF"), "POINT NOIRE": ("OH", "CG", "AF"),
    "MATADI": ("MA", "CG", "AF"), "LIBREVILLE": ("LB", "GA", "AF"), "PORT GENTIL": ("PG", "GA", "AF"),
    "DOUALA": ("DL", "CM", "AF"), "DURBAN": ("DR", "SA", "AF"), "CAPETOWN": ("CN", "SA", "AF"),
    "CAPE TOWN": ("CN", "SA", "AF"), "PORT ELIZABETH": ("PE", "SA", "AF"), "TEMA": ("TM", "GH", "AF"),
    "TAKORADI": ("TD", "GH", "AF"), "DAR ES SALAAM": ("ES", "TZ", "AF"), "CONAKRY": ("CN", "GN", "AF"),
    "FREETOWN": ("OH", "SL", "AF"), "BANJUL": ("OH", "GM", "AF"),
    "TANGER MED": ("OH", "MC", "AF"), "TANGIER": ("OH", "MC", "AF"), "TANGER": ("OH", "MC", "AF"),

    "ANTWERP": ("AT", "BG", "CT"), "ANTWERPEN": ("AT", "BG", "CT"),
    "AMSTERDAM": ("AM", "NL", "CT"), "ROTTERDAM": ("RM", "NL", "CT"),
    "HAMBURG": ("HM", "GR", "CT"), "BREMERHAVEN": ("BM", "GR", "CT"), "LE HAVRE": ("LH", "FR", "CT"),
    "DUNKERQUE": ("DK", "FR", "CT"), "DUNKIRK": ("DK", "FR", "CT"), "PORT VENDRES": ("BD", "FR", "CT"),
    "FOS SUR MER": ("OH", "FR", "CT"), "MARSEILLE": ("MS", "FR", "CT"), "ROUEN": ("RN", "FR", "CT"),
    "MONTOIR DE BRETAGNE": ("OH", "FR", "CT"), "MONTOIR-DE-BRETAGNE": ("OH", "FR", "CT"),
    "MONTOIR": ("OH", "FR", "CT"), "FREDERICIA": ("OH", "DK", "CT"),
    "GDYNIA": ("GA", "PL", "CT"), "GDANSK": ("GK", "PL", "CT"), "ZEEBRUGGE": ("ZB", "BG", "CT"),
    "TALLINN": ("OH", "ET", "CT"), "SAINT PETERSBURG": ("OH", "RU", "CT"),

    "TILBURY": ("TY", "UK", "UK"), "LIVERPOOL": ("LV", "UK", "UK"), "LONDON": ("LD", "UK", "UK"),
    "FELIXSTOWE": ("FX", "UK", "UK"), "SOUTHAMPTON": ("OH", "UK", "UK"),
    "DUBLIN": ("DU", "IR", "UK"), "BELFAST": ("BT", "IR", "UK"), "CORK": ("OH", "IR", "UK"),

    "BARCELONA": ("BC", "SP", "ME"), "VALENCIA": ("VL", "SP", "ME"), "ALGECIRAS": ("AR", "SP", "ME"),
    "GENOA": ("GE", "IT", "ME"), "LIVORNO": ("LO", "IT", "ME"), "NAPLES": ("NS", "IT", "ME"),
    "ISTANBUL": ("IL", "TU", "ME"), "IZMIT": ("OH", "TU", "ME"), "AMBARLI": ("OH", "TU", "ME"),
    "MARPORT": ("OH", "TU", "ME"), "GEBZE": ("OH", "TU", "ME"), "MERSIN": ("OH", "TU", "ME"),
    "PIRAEUS": ("PI", "GC", "ME"), "LATTAKIA": ("OH", "SY", "ME"), "ALEXANDRIA": ("OH", "EY", "AF"),

    "SHANGHAI": ("SH", "CH", "FE"), "NINGBO": ("OH", "CH", "FE"), "QINGDAO": ("OH", "CH", "FE"),
    "XIAMEN": ("OH", "CH", "FE"), "NANSHA": ("OH", "CH", "FE"), "SHEKOU": ("OH", "CH", "FE"),
    "SANSHAN": ("OH", "CH", "FE"),
    "HONGKONG": ("HK", "HK", "FE"), "HONG KONG": ("HK", "HK", "FE"),
    "BUSAN": ("BU", "SK", "FE"), "INCHEON": ("OH", "SK", "FE"),
    "SINGAPORE": ("SG", "SG", "FE"), "PORT KLANG": ("OH", "MY", "FE"), "PENANG": ("PM", "MY", "FE"),
    "PASIR GUDANG": ("OH", "MY", "FE"),
    "HO CHI MINH": ("OH", "VT", "FE"), "VUNG TAU": ("OH", "VT", "FE"),
    "LAEM CHABANG": ("OH", "TH", "FE"), "LAT KRABANG": ("OH", "TH", "FE"),
    "MUMBAI": ("BY", "IN", "FE"), "NHAVA SHEVA": ("OH", "IN", "FE"),
    "MUNDRA": ("OH", "IN", "FE"), "MANGALORE": ("OH", "IN", "FE"),
    "CHENNAI": ("MD", "IN", "FE"), "TUTICORIN": ("OH", "IN", "FE"),
    "KOLKATA": ("OH", "IN", "FE"), "CALCUTTA": ("OH", "IN", "FE"),
    "VISAKHAPATNAM": ("OH", "IN", "FE"), "YOKOHAMA": ("YK", "JP", "FE"), "TOKYO": ("TK", "JP", "FE"),
    "NAGOYA": ("OH", "JP", "FE"),
    "COLOMBO": ("OH", "SR", "FE"),

    "NEW YORK": ("NY", "US", "NA"), "SAVANNAH": ("SV", "US", "NA"), "HOUSTON": ("HO", "US", "NA"),
    "MONTREAL": ("OH", "CN", "NA"),

    "SALVADOR": ("OH", "BZ", "OH"),
    "FUJAIRAH": ("OH", "AE", "OH"), "JEBEL ALI": ("OH", "AE", "OH")
}

ISO_PREFIX_MAP = {
    "CN": ("CH", "FE"), "IN": ("IN", "FE"), "SG": ("SG", "FE"), "MY": ("MY", "FE"),
    "VN": ("VT", "FE"), "TH": ("TH", "FE"), "JP": ("JP", "FE"), "KR": ("SK", "FE"),
    "TW": ("TW", "FE"), "HK": ("HK", "FE"), "ID": ("ID", "FE"), "PH": ("PH", "FE"),
    "PK": ("PK", "FE"), "BD": ("BD", "FE"), "LK": ("SR", "FE"),
    "NG": ("NG", "AF"), "TG": ("TG", "AF"), "BJ": ("BN", "AF"), "CI": ("IV", "AF"),
    "SN": ("SN", "AF"), "CM": ("CM", "AF"), "CG": ("CG", "AF"), "GA": ("GA", "AF"),
    "ZA": ("SA", "AF"), "TZ": ("TZ", "AF"), "KE": ("KY", "AF"), "EG": ("EY", "AF"),
    "MA": ("MC", "AF"), "GN": ("GN", "AF"), "SL": ("SL", "AF"), "GM": ("GM", "AF"),
    "GB": ("UK", "UK"), "UK": ("UK", "UK"), "IE": ("IR", "UK"),
    "FR": ("FR", "CT"), "DE": ("GR", "CT"), "NL": ("NL", "CT"), "BE": ("BG", "CT"),
    "PL": ("PL", "CT"), "DK": ("DK", "CT"), "SE": ("SE", "CT"), "NO": ("NW", "CT"),
    "SP": ("SP", "ME"), "ES": ("SP", "ME"), "IT": ("IT", "ME"), "TR": ("TU", "ME"),
    "PT": ("PG", "ME"), "GR": ("GC", "ME"),
    "US": ("US", "NA"), "CA": ("CN", "NA"),
    "AE": ("AE", "OH"), "SA": ("SB", "OH"), "BR": ("BZ", "OH"), "AR": ("AR", "OH"),
    "AU": ("AU", "OH"), "NZ": ("NZ", "OH"), "GY": ("GY", "OH")
}

SORTED_PORTS = sorted(PORT_MAP.items(), key=lambda x: len(x[0]), reverse=True)
SORTED_COUNTRIES = sorted(COUNTRY_MAP.items(), key=lambda x: len(x[0]), reverse=True)

TRANSIT_DEST_PATTERNS = [
    ("BF", r"\b(?:BURKINA\s+FASO|BURKINA|OUAGADOUGOU|BOBO[\s\-]+DIOULASSO)\b"),
    ("ML", r"\b(?:MALI|BAMAKO|KAYES|SIKASSO)\b"),
    ("NR", r"\b(?:NIGER|NIAMEY|ZINDER|MARADI)\b"),
    ("NG", r"\b(?:NIGERIA|LAGOS|APAPA|TINCAN|LEKKI|ONNE|PORT\s+HARCOURT|ABUJA|KANO)\b"),
    ("IV", r"\b(?:IVORY\s+COAST|COTE\s*D['\s]*IVOIRE|ABIDJAN|SAN\s+PEDRO|BOUAKE)\b"),
    ("BN", r"\b(?:BENIN|COTONOU|PORTO[\s\-]+NOVO)\b"),
    ("TG", r"\b(?:TOGO|LOME|KARA)\b"),
]

# ==========================================
# 2. HELPER FUNCTIONS
# ==========================================

@st.cache_data(ttl=3600, show_spinner=False)
def fast_web_lookup(term: str) -> str:
    clean_term = term.strip().upper()
    if not clean_term:
        return ""
    try:
        url = "https://en.wikipedia.org/w/api.php"
        params = {
            "action": "query",
            "list": "search",
            "srsearch": clean_term,
            "utf8": "",
            "format": "json"
        }
        headers = {"User-Agent": "GhanaManifestBot/1.0"}
        resp = requests.get(url, params=params, headers=headers, timeout=1.5)
        if resp.status_code == 200:
            data = resp.json()
            snippets = [item.get("snippet", "") for item in data.get("query", {}).get("search", [])[:2]]
            return re.sub(r"<[^>]+>", " ", " ".join(snippets)).upper()
    except Exception:
        pass
    return ""

def resolve_port_info(pod_raw: str, full_chunk: str = "", use_web_search: bool = True) -> tuple:
    raw_upper = pod_raw.upper().strip()

    # Preserve ISO prefix (e.g. IN-KOLKATA, MY-PASIR GUDANG, TH-LAT KRABANG) before stripping it
    prefix_country = None
    pref_m = re.match(r"^([A-Z]{2})\s*-\s*", raw_upper)
    if pref_m and pref_m.group(1) != "GH":
        prefix_country = ISO_PREFIX_MAP.get(pref_m.group(1))

    clean_pod = re.sub(
        r"\b(?:CN|IN|NG|SG|GH|ZA|LK|FR|SP|ES|IT|DE|NL|BE|GB|UK|US|CA|MY|VN|TH|JP|KR|BR|AE|SA|TG|BJ|CI|SN|CM|CG|GA|TZ|KE|EG|MA|TR|PT|GR|PL|IE|AU|NZ|PH|ID|PK|BD|TW|HK|MX|AR|GY)\s*-\s*",
        "",
        raw_upper
    )
    clean_pod = re.sub(r"\bGH\b", "", clean_pod).strip()

    if re.search(r",\s*GY\b", clean_pod):
        return ("OH", "GY", "OH")
    if re.search(r",\s*IR\b", clean_pod):
        return ("OH", "IR", "UK")

    for k, v in SORTED_PORTS:
        if re.search(rf"\b{re.escape(k)}\b", clean_pod):
            return v

    for c_name, (c_code, r_code) in SORTED_COUNTRIES:
        if re.search(rf"\b{re.escape(c_name)}\b", clean_pod):
            return ("OH", c_code, r_code)

    if prefix_country:
        return ("OH", prefix_country[0], prefix_country[1])

    if use_web_search and len(clean_pod) > 2:
        res = fast_web_lookup(f"{clean_pod} seaport port city country")
        if res:
            for c_name, (c_code, r_code) in SORTED_COUNTRIES:
                if c_name == "GHANA":
                    continue
                if re.search(rf"\b{re.escape(c_name)}\b", res):
                    return ("OH", c_code, r_code)
            if "AFRICA" in res:
                return ("OH", "OH", "AF")
            if "EUROPE" in res:
                return ("OH", "OH", "CT")
            if "ASIA" in res:
                return ("OH", "OH", "FE")

    if full_chunk:
        upper_chunk = full_chunk.upper()
        for c_name, (c_code, r_code) in SORTED_COUNTRIES:
            if c_name == "GHANA":
                continue
            if re.search(rf"(?:,|\n)\s*{re.escape(c_name)}\b", upper_chunk):
                return ("OH", c_code, r_code)

    return ("OH", "OH", "AF")

def classify_transit(chunk_text: str, ctry_code: str = "", dest_hint: str = "") -> str:
    """
    Detects transit cargo and maps destination country to:
    BF, ML, NR, NG, IV, BN, TG, or OH (Others). Returns "" if not in transit.
    """
    upper_txt = re.sub(r"\s+", " ", chunk_text.upper())

    def match_earliest_transit_code(target_str: str) -> str:
        earliest_pos = None
        matched_code = ""
        for code, pat in TRANSIT_DEST_PATTERNS:
            m = re.search(pat, target_str)
            if m and (earliest_pos is None or m.start() < earliest_pos):
                earliest_pos = m.start()
                matched_code = code
        return matched_code

    transit_regexes = [
        r"(?:\bCARGO|\bGOODS|\bSHIPMENT|\bFREIGHT)?\s*\bIN\s*TRANSIT\b(?:\s+[A-Z0-9,\./-]+){0,3}?\s+(?:TO|FOR)\s*[:\-]?\s*([^\.;]+)",
        r"\bIN\s*TRANSIT\s*(?:TO|FOR|:|-)\s*([^\.;]+)",
        r"\bTRANSIT\s+(?:CARGO|GOODS)\s*(?:TO|FOR|:|-)\s*([^\.;]+)",
        r"\bTRANSIT\s+TO\s*[:\-]?\s*([^\.;]+)",
        r"\bONWARDS\s+CARRIAGE\b[^\.;]*?\bTO\s*[:\-]?\s*([^\.;]+)",
        r"\bULTIMATE\s+DESTINATION\s*[:\-]+\s*([^\.;]+)",
    ]

    found_codes = []
    saw_foreign_transit = False

    for pat in transit_regexes:
        for m in re.finditer(pat, upper_txt):
            target = m.group(1).strip()
            target_core = re.split(
                r"\b(?:AT\s+(?:CONSIGNEE|RECEIVER|MERCHANT)|CARRIER(?:'S|’S)?\s+LIABILITY|UNDER\s+CONSIGNEE|IS\s+ARRANGED|ON\s+CONSIGNEE)\b",
                target,
                maxsplit=1
            )[0].strip()
            if not target_core:
                target_core = target

            code = match_earliest_transit_code(target_core)
            if code:
                found_codes.append(code)
            elif not re.search(r"\b(?:BONDED\s+TERMINAL|TERMINAL|WAREHOUSE|CFS|PORT\s+OF\s+DISCHARGE)\b", target_core):
                if len(re.sub(r"[^A-Z]", "", target_core)) >= 3:
                    saw_foreign_transit = True

    if found_codes:
        non_pod_codes = [c for c in found_codes if c != ctry_code]
        return non_pod_codes[0] if non_pod_codes else found_codes[0]

    if saw_foreign_transit:
        return "OH"

    if re.search(r"\bIN\s*TRANSIT\b|\bTRANSIT\s+(?:CARGO|GOODS)\b", upper_txt):
        cleaned_no_origin = re.sub(r"(?:COUNTRY\s+OF\s+)?ORIGIN\s*[:\-]?\s*[A-Z ]+", "", upper_txt)
        code = match_earliest_transit_code(cleaned_no_origin)
        return code if code else "OH"

    if ctry_code in ("BF", "ML", "NR"):
        return ctry_code
    if dest_hint:
        hint_code = match_earliest_transit_code(dest_hint.upper())
        if hint_code in ("BF", "ML", "NR"):
            return hint_code

    return ""

def classify_commodity(desc: str, hs_code: str = "", use_web_search: bool = False) -> str:
    hs_clean = re.sub(r"[^0-9]", "", str(hs_code))
    t = f"{desc} {hs_clean}".upper()

    def has_word(text_to_check, words):
        return any(re.search(rf"\b{re.escape(w)}\b", text_to_check) for w in words)

    def match_rules(text_to_check, allow_vehicle_match: bool = True):
        # 1. Dairy / Beverage blends before Cocoa/Chocolate
        if hs_clean.startswith("0402"):
            return "LPE"

        # 2. Cocoa & Cocoa Products
        if any(k in text_to_check for k in ["COCOA BEAN", "RAW COCOA", "BEANS OF COCOA"]) or hs_clean.startswith("1801"):
            return "LCB"
        if any(k in text_to_check for k in ["COCOA BUTTER", "COCOA CAKE", "COCOA POWDER", "COCOA LIQUOR", "COCOA MASS", "COCOA PASTE", "CHOCOLATE", "COCOA NIB", "COCOA PRESS CAKE"]) or hs_clean.startswith(("1803", "1804", "1805", "1806")):
            return "LCP"

        # 3. Fresh Produce & Agricultural Commodities
        if "BANANA PUREE" in text_to_check:
            return "LPE"
        if ("BANANA" in text_to_check and "CONDOM" not in text_to_check) or hs_clean.startswith("0803"):
            return "LBN"
        if any(k in text_to_check for k in ["PINEAPPLE JUICE", "CANNED PINEAPPLE", "MANGO JUICE", "JUICE DRINK"]) or hs_clean.startswith(("2008", "2009")):
            return "LPE"
        if "PINEAPPLE" in text_to_check or hs_clean.startswith("080430"):
            return "LPN"
        if has_word(text_to_check, ["YAM", "YAMS"]) or hs_clean.startswith("0714"):
            return "LYM"
        if any(k in text_to_check for k in ["CASHEW", "ANACARDE"]) or hs_clean.startswith(("080131", "080132")):
            return "LCA"
        if any(k in text_to_check for k in ["SHEA NUT", "SHEANUT", "SHEA BUTTER", "SHEABUTTER", "SHEA STEARIN", "KARITE"]) or hs_clean.startswith("1515"):
            return "LSH"

        if any(k in text_to_check for k in ["ASSORTED FOOD", "FOOD ITEMS", "FOODSTUFF", "THERAPEUTIC FOOD", "GARI", "CASSAVA DOUGH", "CASSAVA FLOUR", "CORN DOUGH", "PALM SOUP", "PALM BASE", "PALM OIL", "TOMBROWN", "TOM BROWN", "HAUSA KOKO", "TUOZAAFI", "INDOMIE", "NOODLES", "ALOMO BITTERS", "CLUB BEER", "PLANTAIN FUFU", "CERELAC", "SOYABEAN OIL"]):
            return "LPE"

        if any(k in text_to_check for k in ["TOBACCO", "GINGER", "CHILLI", "TURMERIC", "SESAME", "SEEDS", "COCONUT", "COIR", "COCOPEAT", "PEPPER", "CASHEW SHELL", "COCOA SHELL", "CHARCOAL", "TAMARIND", "SOYA BEAN", "SOYABEAN", "SOYBEAN", "SPICES"]) or hs_clean.startswith(("0813", "0904", "0910", "1201", "1207", "2401", "5305")):
            return "LNO"

        # 4. Fish & Meat
        if any(k in text_to_check for k in ["CANNED TUNA", "POUCHED TUNA", "CANNED FISH", "CANNED MACKEREL", "CANNED SARDINE", "TONNO"]) or re.search(r"\bCANS?\b.*\bTUNA\b|\bTUNA\b.*\bCANS?\b", text_to_check) or hs_clean.startswith("1604"):
            return "LFS"
        if any(k in text_to_check for k in ["TUNA", "FROZEN FISH", "FROZEN SARDINE", "FROZEN MULLET", "BLACK SEA BREAM", "SKIPJACK", "YELLOWFIN", "MACKEREL", "SARDINE", "MEAT", "POULTRY", "CHICKEN", "BUFFALO", "PRAWNS", "SEAFOOD"]) or hs_clean.startswith(("0201", "0202", "0207", "0303", "0306")):
            return "LFI"

        # 5. Timber, Lumber & Furniture
        if any(k in text_to_check for k in ["ROUND LOG", "TEAK POLE", "LOGS", "ROUGH SQUARE LOGS", "ROUGH SQUARES", "TEAK ROUGH"]) or (hs_clean.startswith("4403") and "SAWN" not in text_to_check):
            return "LLG"
        if any(k in text_to_check for k in ["LUMBER", "SAWN TIMBER", "TEAK SAWN", "TEAK IN CONTAINER", "TEAK WOOD", "TEAK TIMBER", "PLYWOOD", "CHIP BOARD", "CHIPBOARD", "MELAMINE BOARD", "FIBREBOARD", "FIBERBOARD"]) or hs_clean.startswith(("4407", "4411", "4412")):
            return "LST"
        if any(k in text_to_check for k in ["FURNITURE", "DOOR", "MOULDING", "WOODEN CHAIR", "SOFA", "WARDROBE"]) or hs_clean.startswith(("9401", "9403")):
            return "LFW"

        # 6. Metals, Scrap, Rubber & Aluminium
        if any(k in text_to_check for k in ["SCRAP", "COPPER SCRAP", "ALUMINIUM SCRAP", "STEEL SCRAP", "IRON SCRAP"]) or hs_clean.startswith(("7204", "7404", "7602")):
            return "LMS"
        if any(k in text_to_check for k in ["NATURAL RUBBER", "RAW RUBBER", "CRUMB RUBBER", "TIRE", "TYRE", "TYRES", "TIRES", "TUBES", "CONDOM"]) or (has_word(text_to_check, ["RUBBER"]) and "PLASTIC RUBBER" not in text_to_check) or hs_clean.startswith(("4011", "4014")):
            return "LRB"
        if re.search(r"\bALUMIN[I]?UM\s+(?:ALLOY\s+)?INGOT", text_to_check) or any(k in text_to_check for k in ["ALUMINIUM ALLOY", "ALUMINUM ALLOY", "ALUMINIUM WIRE ROD", "ALUMINUM WIRE"]) or hs_clean.startswith("7601"):
            return "LAL"

        # 6b. Oils/Lubricants/Resins that contain machinery words
        if any(k in text_to_check for k in ["ENGINE OIL", "MOTOR OIL", "LUBRICATING OIL", "LUBRICANT", "PALM ACID OIL"]):
            return "LCH"

        # 7. Vehicles/Cars (LVE), Trucks (LTR) & Machinery/Equipment/Solar (LME)
        if allow_vehicle_match:
            if hs_clean.startswith("8704") or any(k in text_to_check for k in ["FORKLIFT", "TRACTOR", "REFRIGERATED TRUCK", "PICKUP TRUCK"]) or (has_word(text_to_check, ["TRUCK", "TRUCKS"]) and "TIRE" not in text_to_check and "TYRE" not in text_to_check):
                return "LTR"

            is_part_or_non_car = any(k in text_to_check for k in ["CAR BATTERY", "CAR FITTING", "SPARE PART", "ACCESSOR", "MOTORCYCLE", "MOTOCYCLE", "TRICYCLE", "ENGINE", "FILTER", "BRAKE", "BICYCLE", "BABY WALKER"])
            has_vehicle_word = any(k in text_to_check for k in ["VEHICLE", "USED AUTO", "USED CAR", "USED CARS", "SECOND-HAND CAR", "SECOND-HAND CARS", "TOYOTA", "HYUNDAI", "MERCEDES", "MAZDA", "HONDA", "NISSAN", "LEXUS", "CHANGAN", "JETOUR", "AUTOS", "AUTORICKSHAW", "BAJAJ"]) or has_word(text_to_check, ["CARS"]) or hs_clean.startswith("8703")
            if has_vehicle_word and not is_part_or_non_car:
                return "LVE"

        if any(k in text_to_check for k in ["SILICON WAFER", "MONOCRYSTALLINE", "MACHINE", "ENGINE", "PUMP", "EQUIPMENT", "SPARE PARTS", "AUTO PARTS", "MOTORCYCLE", "MOTOCYCLE", "TRICYCLE", "CAR BATTERY", "CAR FITTING", "WHEEL LOADER", "CRUSHER", "SOLAR PANEL", "SOLAR SYSTEM", "SOLAR MODULE", "SOLAR STORAGE", "INVERTER", "BATTERY", "BATTERIES", "REFRIGERATOR", "FRIDGE", "CHEST FREEZER", "AIR CONDITION", "CEILING FAN", "STAND FAN", "WALL FAN", "FANS", "SPEAKER", "HOME APPLIANCE", "ELECTRONIC GOODS", "ALTERNATOR", "MOULDS", "LATHE", "INCENSE", "MATCHET", "AGRICULTURAL IMPLEMENT", "REFRIGERATING", "SHOVEL", "SPRAYER", "WRENCH", "HAND TOOLS"]) or has_word(text_to_check, ["TOOL", "TOOLS"]) or hs_clean.startswith(("84", "85", "8201", "8204", "8205", "8708", "8711", "8714", "9018")):
            return "LME"

        # 8. Chemicals, Resins, Detergents, Paints & Lubricants
        if any(k in text_to_check for k in ["CHEMICAL", "ZINC OXIDE", "CALCIUM", "RESIN", "POLYETHYLENE", "HDPE", "LLDPE", "EVA MATERIAL", "POLYETHER POLYOL", "PET FLAKES", "PET REGRIND", "PPCP", "REGRIND", "PET LUMPS", "POLYSTYRENE", "POLYMERIC BEADS", "POLYURETHANE", "POLYPROPYLENE", "PPR GRANULES", "GYPSUM", "CHLORIDE", "ETHYL ACETATE", "HEXANE", "SOLVENT", "ACETATE", "MANGANESE", "ENZYMES", "BOSTIK", "DETERGENT", "WASHING POWDER", "COCAMIDOPROPYL", "LUBRICANT", "LUBRICATING", "PIGMENT", "DYESTUFF", "ULTRAMARINE", "PHOSPHIDE", "BENZOATE", "TIRE SEALER", "KAOLINITE", "POWERFLOW", "PAINT", "PAINTS", "ADHESIVES", "BODY FILLER", "BODYFILLER", "ETHANOL", "ODORIFEROUS", "SULPHONIC ACID", "SIKAGRIND", "SLS BINDER"]) or has_word(text_to_check, ["SALT"]) or hs_clean.startswith(("2501", "2507", "2520", "2710", "28", "29", "3206", "3214", "3302", "3402", "3505", "3506", "3507", "38", "3901", "3902", "3903", "3907", "3909", "7202")):
            return "LCH"

        # 9. Foodstuffs, Beverages, Textiles, Footwear, Pharma & Personal Effects
        if any(k in text_to_check for k in ["SPAGHETTI", "MACARONI", "FOOD ITEM", "BISCUIT", "BISCUITS", "WAFER", "COOKIES", "DRINKS", "CONFECTIONERY", "SNACK PELLET", "SUGAR", "SOYABEAN OIL", "SOY SAUCE", "GHERKINS", "TOMATO PASTE", "BEVERAGE", "VODKA", "WHISKY", "COFFEE", "BLACK TEA", "GREEN TEA", "CEYLON BLACK TEA", "SOAP", "SODIUM PALMITATE", "DEODORANT", "COSMETIC", "TOOTHPASTE", "CREAM", "BEAUTY", "TEXTILE", "CLOTHING", "USED CLOTH", "SECOND HAND CLOTH", "CLOTHES", "GARMENTS", "SHIRT", "TSHIRT", "JEANS", "DRESS", "CAPS", "BED SHEET", "BEDSHEET", "CURTAIN", "SHOES", "SLIPPERS", "FOOTWEAR", "SUITCASE", "TROLLEY CASE", "BABY DIAPER", "ADULT DIAPER", "SANITARY NAPKIN", "SYNTHETIC FIBER", "SYNTHETIC MONO FILAMENT", "POLYESTER", "STAPLE FIBRE", "STAPLE FIBER", "HUMAN HAIR", "SYNTHETIC HAIR", "PARBOILED RICE", "RICE PAPER", "MEDICINE", "PHARMACEUTICAL", "MEDICAL SUPPL", "MEDICAL PRODUCT", "GAUZE SWAB", "LATEX GLOVES", "TAILORING", "POPPADOM", "FILTERATION", "YARN", "FABRIC", "NONWOVENS", "PAPERBOARD", "PAPER CUP", "PHOTOCOPY PAPER", "TISSUE", "PRINTED BOOKS", "EDUCATIONAL BOOKS", "STATIONERY", "STATIONARY", "SPORTS MATERIAL", "CATERING", "HOUSEHOLDING GOODS", "HOUSEGOODS", "HOUSEHOLD GOODS", "PERSONAL EFFECT", "COWBELL", "YUMVITA", "ONGA", "EMPTY BAGS", "HANDBAG"]) or has_word(text_to_check, ["OIL", "HAIR", "RICE", "TEA", "BEER", "WINE"]) or hs_clean.startswith(("0902", "1702", "1704", "1901", "1904", "1905", "2001", "2002", "2101", "2103", "2208", "3004", "3005", "3304", "3307", "3401", "4015", "4202", "4802", "4818", "4820", "4823", "4901", "52", "54", "55", "56", "58", "61", "62", "63", "64", "6505", "9619", "9905")):
            return "LPE"

        # 10. Building Materials / General Cargo
        if any(k in text_to_check for k in ["GRANITE", "TILES", "SANITARY WARE", "GLASS", "MANHOLE COVER", "LEAD INGOTS"]) or hs_clean.startswith(("6802", "6904", "6907", "6910", "6914", "7005", "7007", "7801")):
            return "LGC"

        return None

    result = match_rules(t, allow_vehicle_match=True)
    if result:
        return result

    if use_web_search and len(desc.strip()) > 3:
        noise_words = {"PACKAGES", "PACKAGE", "CARTONS", "CARTON", "BALES", "BALE", "PKGS", "CTNS", "PIECES", "SETS", "BOXES", "DRUMS", "ROLLS", "PALLETS", "BAGS", "SACKS", "CRATES", "UNITS", "UNIT", "GENERAL", "GOODS", "DIVERS", "VARIOUS", "ITEMS", "STUFF", "SAID", "CONTAIN", "TOTAL", "GROSS", "WEIGHT", "TRANSIT", "DAKAR", "MALI", "BAMAKO", "GAMBIA", "BANJUL", "CONAKRY", "GUINEA", "SENEGAL", "BISSAU", "CHINA", "INDIA", "PREPAID", "COLLECT", "INVOICE", "DATE", "SHIPPING", "BILL", "CODE", "NUMBER", "MARCHANDISES", "DIVERSES", "CARGO", "CONTAINER"}
        cleaned_words = [w for w in re.sub(r"[^A-Za-z]", " ", desc.upper()).split() if len(w) > 3 and w not in noise_words][:3]
        if cleaned_words:
            web_info = fast_web_lookup(" ".join(cleaned_words) + " product")
            if web_info:
                res = match_rules(web_info, allow_vehicle_match=False)
                if res:
                    return res

    return "LGC"

def normalize_container(sz_text: str) -> str:
    sz = str(sz_text).upper()
    is_reefer = any(k in sz for k in ["REEF", "RH", "RA", "RC", "RF", "HR", "R2", "R5", "20R", "40R", "45R"])
    if is_reefer:
        if "20" in sz or "R2" in sz:
            return "20R"
        return "40R"
    if any(k in sz for k in ["40", "45", "42G", "D5"]):
        return "40D"
    if any(k in sz for k in ["20", "22G", "D2"]):
        return "20D"
    return "40D"

def is_empty_equipment(text: str) -> bool:
    t = text.upper()
    empty_equipment_patterns = [
        r"\bEMPTY\s+(?:CONTAINERS?|ISO\s*TANKS?|TANKS?|CNTRS?|REEFERS?|UNITS?|EQUIPMENT)\b",
        r"\b(?:CONTAINERS?|CNTRS?|TANKS?)\s+(?:STC\s+)?EMPTY\b",
        r"\bMTY?\s+(?:CONTAINERS?|CNTRS?|UNITS?|REEFERS?|TANKS?)\b",
        r"\bEMPTY\s+REPO(?:SITIONING)?\b",
        r"\bEMPTY\s+WITH\s+RESIDUE\b",
        r"\bRESIDUE\s*\(SOC\)\b",
        r"\bEMPTY\s+SOC\b"
    ]
    return any(re.search(pat, t) for pat in empty_equipment_patterns)

def parse_num(val_str: str) -> float:
    try:
        clean = re.sub(r"\s+", "", str(val_str))
        if not clean:
            return 0.0
        if "," in clean and "." in clean:
            if clean.rfind(",") > clean.rfind("."):
                clean = clean.replace(".", "").replace(",", ".")
            else:
                clean = clean.replace(",", "")
        elif "," in clean:
            if re.search(r",\d{1,2}$", clean):
                clean = clean.replace(",", ".")
            else:
                clean = clean.replace(",", "")
        return float(clean)
    except Exception:
        return 0.0

def to_tonnes(val: float, unit_str: str = "") -> float:
    u = unit_str.upper().strip()
    if u.startswith("KG"):
        return round(val / 1000.0, 2)
    if u.startswith(("MT", "TN")):
        return round(val, 2)
    return round(val if (0.0 < val < 500.0) else val / 1000.0, 2)

def words_to_lines(words: list, y_tol: float = 4.5) -> str:
    """Reconstructs horizontal lines from PyMuPDF word tuples."""
    if not words:
        return ""
    items = [((w[1] + w[3]) / 2.0, w[0], w[4]) for w in words]
    items.sort(key=lambda x: (x[0], x[1]))

    lines = []
    cur_line = []
    cur_y = None
    for y_mid, x0, txt in items:
        if cur_y is None or abs(y_mid - cur_y) <= y_tol:
            cur_line.append((x0, txt))
            if cur_y is None:
                cur_y = y_mid
        else:
            cur_line.sort(key=lambda t: t[0])
            lines.append(" ".join(t[1] for t in cur_line))
            cur_line = [(x0, txt)]
            cur_y = y_mid
    if cur_line:
        cur_line.sort(key=lambda t: t[0])
        lines.append(" ".join(t[1] for t in cur_line))
    return "\n".join(lines)

def extract_y_sorted_lines(page, y_tol: float = 4.5) -> str:
    """Reconstructs horizontal lines from PyMuPDF word bounding boxes."""
    words = page.get_text("words")
    if not words:
        return page.get_text("text", sort=True)
    return words_to_lines(words, y_tol=y_tol)

# ==========================================
# 3. SPECIALIZED CARRIER PARSERS
# ==========================================

def parse_cma_cgm(pages_lines: list, use_web_search: bool = True):
    """Parser for CMA CGM Cargo Manifests (PFP077B_CMA layout) using Actual Port of Discharge."""
    rows = []
    full_text = "\n".join(pages_lines)

    ship_m = re.search(
        r"\bVESSEL\s*:\s*([A-Z0-9 \.\-]+?)(?=\s+(?:FLAG|MASTER|DATE|SERVICE|VOYAGE)\b|\n|$)",
        full_text,
        re.IGNORECASE
    )
    ship = ship_m.group(1).strip().upper() if ship_m else "UNKNOWN VESSEL"

    bls = {}
    bl_order = []

    for pg_txt in pages_lines:
        if not pg_txt.strip():
            continue
        upper_pg = pg_txt.upper()
        if "CARGO MANIFEST TOTALS" in upper_pg or "TOTAL VESSEL" in upper_pg:
            continue

        bl_m = re.search(
            r"(?:^|\n)[ \t]*([A-Z]{3}[A-Z0-9]{5,12})\s+(?:\*\*\s*WAYBILL\s*\*\*\s+)?Shipped on Board:",
            pg_txt,
            re.IGNORECASE
        )
        if not bl_m:
            continue
        bl_no = bl_m.group(1).strip().upper()

        pod_raw = ""
        pod_m = re.search(
            r"Actual Port of Discharge\s+([A-Za-z0-9 ,\.\-\/]+?)(?:\s+(?:Final Port|Place of|Actual Port)\b|\n|$)",
            pg_txt,
            re.IGNORECASE
        )
        if pod_m:
            pod_raw = pod_m.group(1).strip().upper()

        final_pod_raw = ""
        final_pod_m = re.search(
            r"Final Port of Discharge\s+([A-Za-z0-9 ,\.\-\/]+?)(?:\s+(?:Place of|Actual Port)\b|\n|$)",
            pg_txt,
            re.IGNORECASE
        )
        if final_pod_m:
            final_pod_raw = final_pod_m.group(1).strip().upper()

        if not pod_raw:
            pod_raw = final_pod_raw
        if not pod_raw:
            tot_for_m = re.search(r"Totals For\s+([A-Za-z0-9 ,\.\-\/]+?)(?:\s+SHP TYPE|\n|$)", pg_txt, re.IGNORECASE)
            if tot_for_m:
                pod_raw = tot_for_m.group(1).strip().upper()
        if not pod_raw:
            pod_raw = "TANGER MED"

        body = pg_txt[bl_m.end():]
        body = re.split(
            r"(?:\n|^)[ \t]*(?:B/L TOTAL\b|Totals For\b|CMA CGM S\.A\.|Page\s+\d+\s+of\s+\d+)",
            body,
            maxsplit=1,
            flags=re.IGNORECASE
        )[0]

        bl_tot_m = re.search(
            r"B/L TOTAL[\s\S]{0,120}?\bWGT\s*:\s*([\d,\.]+)\s*(TNE|MT|MTS|KGS|KG)?",
            pg_txt,
            re.IGNORECASE
        )

        if bl_no not in bls:
            bls[bl_no] = {"pod": pod_raw, "final_pod": final_pod_raw, "bodies": [], "bl_total_t": 0.0}
            bl_order.append(bl_no)
        bls[bl_no]["bodies"].append(body)
        if bl_tot_m:
            w_val = to_tonnes(parse_num(bl_tot_m.group(1)), bl_tot_m.group(2) or "TNE")
            if w_val > 0:
                bls[bl_no]["bl_total_t"] = w_val

    for bl_no in bl_order:
        info = bls[bl_no]
        full_bl_text = "\n".join(info["bodies"])
        if not full_bl_text.strip() or is_empty_equipment(full_bl_text):
            continue

        port_info = resolve_port_info(info["pod"], full_bl_text, use_web_search)
        transit_code = classify_transit(full_bl_text, port_info[1], info.get("final_pod", ""))

        cont_counts = {}
        cont_weights = {}

        split_parts = re.split(r"(?=\bSPLIT\s*:\s*\d+\b)", full_bl_text, flags=re.IGNORECASE)
        for sp in split_parts[1:]:
            wgt_m = re.search(r"\bWGT\s*:\s*([\d,\.]+)\s*(TNE|MT|MTS|KGS|KG)?", sp, re.IGNORECASE)
            sztp_m = re.search(r"\bSZTP\s*:\s*([A-Z0-9]{2,5})\b", sp, re.IGNORECASE)
            if not wgt_m or not sztp_m:
                continue

            w_t = to_tonnes(parse_num(wgt_m.group(1)), wgt_m.group(2) or "TNE")
            ctype = normalize_container(sztp_m.group(1))

            tare_m = re.search(r"\bTARE\s*:\s*([\d,\.]+)", sp, re.IGNORECASE)
            tare_val = parse_num(tare_m.group(1)) if tare_m else 1.0
            qty = 0 if ("SHORT-SHIPPED" in sp.upper() and tare_val == 0.0) else 1

            cont_counts[ctype] = cont_counts.get(ctype, 0) + qty
            cont_weights[ctype] = cont_weights.get(ctype, 0.0) + w_t

        if not cont_weights and info["bl_total_t"] > 0:
            sztp_all = re.findall(r"\b((?:20|40|45)(?:ST|HC|RH|RA|RF|OT|FF|HF|GP|DC))\b", full_bl_text, re.IGNORECASE)
            if sztp_all:
                total_q = len(sztp_all)
                for s_code in sztp_all:
                    ctype = normalize_container(s_code)
                    cont_counts[ctype] = cont_counts.get(ctype, 0) + 1
                    cont_weights[ctype] = cont_weights.get(ctype, 0.0) + (info["bl_total_t"] / total_q)
            else:
                cont_counts = {"40D": 1}
                cont_weights = {"40D": info["bl_total_t"]}

        if not cont_weights:
            continue

        if sum(cont_counts.values()) == 0:
            first_ctype = next(iter(cont_weights))
            cont_counts[first_ctype] = 1

        hs_code = ""
        hs_m = re.search(r"\bHS(?:N)?\s*(?:CODES?|NO\.?)?\s*[:\-\.]+\s*([\d\.,\s]+)", full_bl_text, re.IGNORECASE)
        if not hs_m:
            hs_m = re.search(r"\b(\d{4,10})\s*\(HS\)", full_bl_text, re.IGNORECASE)
        if not hs_m:
            hs_m = re.search(r"\bHSN\s+([\d,]+)", full_bl_text, re.IGNORECASE)
        if hs_m:
            hs_code = re.sub(r"[^0-9]", "", hs_m.group(1))[:10]

        desc_lines = []
        noise_line_pat = re.compile(
            r"^\s*(?:SPLIT\s*:|PACK:|IN-PACK:|CTR:|SHP TYPE:|TARE:|SEAL\d:|B/L TOTAL|ITEMS:|SPLITS:|"
            r"FREIGHT\s+(?:PREPAID|COLLECT|PAYABLE)|Movement:|Quote Ref|Shipped on Board|"
            r"(?:2ND|3RD|SECOND|THIRD)?\s*NOTIFY|ALSO NOTIFY|CARGO\s+(?:CARGO\s+)?IN\s+TRANSIT|"
            r"CARRIER(?:'S|’S)?\s+LIABILITY|EMAIL|TEL\s*:|FAX\s*:|PHONE|MOBILE|CONTACT|"
            r"FORM\s+M|BA\s+NO|BA#|SB\s+NO|S/BILL|IEC\s*(?:CODE|NO)?|GST(?:IN)?|PAN\s*(?:NO)?|"
            r"ECTN|BESC|INV(?:OICE)?\s*(?:NO)?|TAX\s+ID|HAZ\s+EMERGENCY|EMERGENCY\s+CONTACT)",
            re.IGNORECASE
        )
        for ln in full_bl_text.splitlines():
            ln_s = ln.strip()
            if not ln_s or noise_line_pat.match(ln_s):
                continue
            ln_clean = re.sub(
                r"\b(?:SPLIT\s*:\s*\d+|PACK:\s*\d+\s*[A-Z]{2}|WGT:\s*[\d\.]+\s*[A-Z]+|VOL:\s*[\d\.]+\s*[A-Z]+|IN-PACK:|CTR:\s*[A-Z0-9]+|SEAL\d:\s*[A-Z0-9]*|SHP TYPE:\s*[A-Z ]+|STAT:\s*[A-Z0-9]*|TARE:\s*[\d\.]+\s*(?:TNE)?|SZTP:\s*[A-Z0-9]+)\b",
                "",
                ln_s,
                flags=re.IGNORECASE
            ).strip()
            if ln_clean:
                desc_lines.append(ln_clean)

        desc = " ".join(desc_lines).strip() or "GENERAL CARGO"
        comm = classify_commodity(desc, hs_code, use_web_search)

        for ctype, w_val in cont_weights.items():
            t_rounded = round(w_val, 2)
            if t_rounded <= 0:
                continue
            q_val = cont_counts.get(ctype, 1)
            rows.append({
                "TRANSIT": transit_code,
                "SHIP": ship, "SHIP LINE": "CMA CGM", "AGENT": "CMA CGM GH. LTD.",
                "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                "CONTYPE": ctype, "CONTQTY": q_val, "COMMODITY": comm, "TONNAGES": t_rounded
            })

    return rows

def _clean_one_ship_name(raw_name: str) -> str:
    s = re.sub(r"\s+", " ", raw_name).strip().upper()
    s = re.sub(r"\b(?:CSYD|IMO)\b.*$", "", s).strip()
    s = re.sub(r"\s+\b\d{3,4}[A-Z]?\b$", "", s).strip()
    return s or "UNKNOWN VESSEL"

def _parse_one_tabular_pages(pages_words: list, pages_vlines: list = None, use_web_search: bool = True):
    """
    Column- and page-aware parser for ONE Outward Foreign Cargo Manifests
    (handles '1.Name of ship', per-page POD/Final destination, '1)Gross WGT-KGS',
    multi-B/L pages, multi-page B/Ls, and empty containers).
    """
    rows = []
    ship = "UNKNOWN VESSEL"
    shipments = []
    current_bl = None

    for p_idx, words in enumerate(pages_words):
        if not words:
            continue

        # Locate table column header row ("B/L.", "Marks", "Description", "1)Gross")
        hdr_bl = next((w for w in words if re.match(r"^B/L\.?$", w[4], re.IGNORECASE) and w[1] < 250), None)
        hdr_desc = next((w for w in words if w[4].lower() == "description" and w[1] < 250), None)
        hdr_wgt = next((w for w in words if re.match(r"^1\)?gross", w[4], re.IGNORECASE) and w[1] < 250), None)
        if not (hdr_bl and hdr_wgt):
            continue

        table_top_y = max(hdr_bl[3], hdr_wgt[3]) + 4.0

        # Extract Ship Name from header (only once if not yet found)
        if ship == "UNKNOWN VESSEL":
            lbl_ship = next((w for w in words if re.match(r"^1\.?name$", w[4], re.IGNORECASE) and w[1] < 200), None)
            lbl_imo = next((w for w in words if w[4].upper() == "IMO" and w[1] < 200), None)
            lbl_nat = next((w for w in words if re.match(r"^3\.?nationality", w[4], re.IGNORECASE) and w[1] < 200), None)
            if lbl_ship:
                x_min = lbl_ship[0] - 8.0
                x_max = (lbl_imo[0] - 40.0) if lbl_imo else (hdr_wgt[0] - 20.0)
                y_min = lbl_ship[3] + 1.0
                y_max = (lbl_nat[1] - 2.0) if lbl_nat else (lbl_ship[3] + 35.0)
                ship_words = [
                    w for w in words
                    if x_min <= w[0] <= x_max and y_min <= ((w[1] + w[3]) / 2.0) <= y_max
                ]
                ship_txt = words_to_lines(ship_words)
                if ship_txt.strip():
                    ship = _clean_one_ship_name(ship_txt)

        # Extract per-page 5b.Port of discharge and Final destination
        lbl_5b = next((w for w in words if re.match(r"^5b\.?port", w[4], re.IGNORECASE) and w[1] < 220), None)
        lbl_fd = next((w for w in words if w[4].lower() == "final" and w[1] < 220), None)
        lbl_sail = next((w for w in words if w[4].lower() == "sailing" and w[1] < 220), None)

        page_pod = ""
        page_final_dest = ""
        if lbl_5b and lbl_fd:
            y_val_min = max(lbl_5b[3], lbl_fd[3]) + 1.0
            y_val_max = table_top_y - 18.0
            pod_words = [
                w for w in words
                if (lbl_5b[0] - 10.0) <= w[0] < (lbl_fd[0] - 8.0) and y_val_min <= ((w[1] + w[3]) / 2.0) <= y_val_max
            ]
            page_pod = re.sub(r"\s+", " ", words_to_lines(pod_words)).strip().upper()

            x_fd_max = (lbl_sail[0] - 8.0) if lbl_sail else (lbl_fd[0] + 250.0)
            fd_words = [
                w for w in words
                if (lbl_fd[0] - 10.0) <= w[0] < x_fd_max and y_val_min <= ((w[1] + w[3]) / 2.0) <= y_val_max
            ]
            page_final_dest = re.sub(r"\s+", " ", words_to_lines(fd_words)).strip().upper()

        if not page_pod and not page_final_dest:
            hdr_lines = words_to_lines([w for w in words if w[3] < table_top_y - 12.0])
            iso_ports = re.findall(
                r"\b([A-Z]{2}-[A-Z][A-Z0-9 ,.-]+?)(?=\s+[A-Z]{2}-[A-Z]|\s+\d{4}-\d{2}-\d{2}|\n|$)",
                hdr_lines
            )
            if len(iso_ports) >= 2:
                page_pod = iso_ports[1].strip().upper()
            if len(iso_ports) >= 3:
                page_final_dest = iso_ports[2].strip().upper()

        # Determine exact column dividers (snapping to PDF vertical lines if available)
        lbl_notify = next((w for w in words if w[4].upper() == "PARTY" and w[1] < 250), None)
        lbl_no_dot = next((w for w in words if w[4].upper() == "NO." and w[0] > hdr_bl[0] and w[0] < hdr_bl[0] + 60 and w[1] < 250), None)
        lbl_marks = next((w for w in words if re.match(r"^6\.?$", w[4]) and w[1] < 250), None)
        lbl_status = next((w for w in words if w[4].lower() == "status" and w[1] < 250), None)
        lbl_no_kind = next((w for w in words if w[4].lower() == "no." and w[0] > (lbl_marks[0] if lbl_marks else hdr_bl[0]) and w[1] < 250), None)
        lbl_goods = next((w for w in words if w[4].lower() == "goods" and w[1] < 250), None)
        lbl_wgt_kgs = next((w for w in words if "WGT-KGS" in w[4].upper() and w[1] < 250), None)
        lbl_freight = next((w for w in words if w[4].lower() == "freight" and w[1] < 250), None)

        x_bl_left = ((lbl_notify[2] + hdr_bl[0]) / 2.0) if lbl_notify else (hdr_bl[0] - 25.0)
        x_marks_left = (((lbl_no_dot[2] if lbl_no_dot else hdr_bl[2]) + (lbl_marks[0] if lbl_marks else hdr_bl[2] + 30.0)) / 2.0)
        x_desc_left = (((lbl_status[2] if lbl_status else x_marks_left + 120.0) + (lbl_no_kind[0] if lbl_no_kind else (hdr_desc[0] - 80.0 if hdr_desc else x_marks_left + 140.0))) / 2.0)
        x_wgt_left = (((lbl_goods[2] if lbl_goods else (hdr_desc[2] + 20.0 if hdr_desc else hdr_wgt[0] - 40.0)) + hdr_wgt[0]) / 2.0)
        x_freight_left = (((lbl_wgt_kgs[2] if lbl_wgt_kgs else hdr_wgt[2] + 40.0) + (lbl_freight[0] if lbl_freight else hdr_wgt[2] + 90.0)) / 2.0)

        if pages_vlines and p_idx < len(pages_vlines) and pages_vlines[p_idx]:
            vlines = pages_vlines[p_idx]
            def snap_vline(est_x: float) -> float:
                near = [vx for vx in vlines if abs(vx - est_x) <= 30.0]
                return min(near, key=lambda vx: abs(vx - est_x)) if near else est_x

            x_bl_left = snap_vline(x_bl_left)
            x_marks_left = snap_vline(x_marks_left)
            x_desc_left = snap_vline(x_desc_left)
            x_wgt_left = snap_vline(x_wgt_left)
            x_freight_left = snap_vline(x_freight_left)

        body_words = [w for w in words if ((w[1] + w[3]) / 2.0) > table_top_y]

        # Find B/L starts in the B/L NO. column
        bl_anchors = []
        for w in body_words:
            if x_bl_left <= w[0] < x_marks_left:
                tok = w[4].strip().upper()
                if re.match(r"^(?:ONEY[A-Z0-9]{8,15}|[A-Z]{4}\d{8,12})$", tok):
                    bl_anchors.append((w[1], tok))
        bl_anchors.sort(key=lambda item: item[0])

        def assign_words_to_bl(target_bl: dict, slice_words: list):
            for w in slice_words:
                wx = w[0]
                if wx < x_bl_left:
                    target_bl["shipper"].append(w)
                elif x_marks_left <= wx < x_desc_left:
                    target_bl["marks"].append(w)
                elif x_desc_left <= wx < x_wgt_left:
                    target_bl["desc"].append(w)
                elif x_wgt_left <= wx < x_freight_left:
                    target_bl["wgt"].append(w)

        if not bl_anchors:
            if current_bl is not None:
                assign_words_to_bl(current_bl, body_words)
            continue

        # Any rows at top of page before the first B/L anchor belong to the previous page's B/L
        first_y_split = bl_anchors[0][0] - 6.0
        pre_words = [w for w in body_words if w[1] < first_y_split]
        if pre_words and current_bl is not None:
            assign_words_to_bl(current_bl, pre_words)

        for idx, (y_bl, bl_no) in enumerate(bl_anchors):
            if current_bl is not None:
                shipments.append(current_bl)
            y_start = y_bl - 6.0
            y_end = (bl_anchors[idx + 1][0] - 6.0) if (idx + 1 < len(bl_anchors)) else 1e9
            slice_words = [w for w in body_words if y_start <= w[1] < y_end]
            current_bl = {
                "bl": bl_no,
                "pod": page_pod,
                "final_dest": page_final_dest,
                "shipper": [],
                "marks": [],
                "desc": [],
                "wgt": []
            }
            assign_words_to_bl(current_bl, slice_words)

    if current_bl is not None:
        shipments.append(current_bl)

    for s in shipments:
        shipper_txt = words_to_lines(s["shipper"])
        marks_txt = words_to_lines(s["marks"])
        desc_txt = words_to_lines(s["desc"])
        wgt_txt = words_to_lines(s["wgt"])

        if is_empty_equipment(f"{desc_txt}\n{marks_txt}"):
            continue

        # Prefer Final destination, fall back to 5b.Port of discharge
        dest_raw = s["final_dest"] or s["pod"] or "DURBAN"
        combined_chunk = f"{shipper_txt}\n{desc_txt}"
        port_info = resolve_port_info(dest_raw, combined_chunk, use_web_search)
        transit_code = classify_transit(combined_chunk, port_info[1], dest_raw)

        # Extract Gross Weight (prefer "1) <val>" in 1)Gross WGT-KGS column, fallback to desc_txt)
        tonnage = 0.0
        w_col_m = re.search(r"1\)\s*([\d,\.]+)(?:\s*(MTS|MT|KGS|KG))?", wgt_txt, re.IGNORECASE)
        if w_col_m:
            tonnage = to_tonnes(parse_num(w_col_m.group(1)), w_col_m.group(2) or "KG")
        if tonnage <= 0.0:
            w_desc_m = re.search(
                r"(?:TOTAL\s+GROSS\s+WEIGHT|GROSS\s+WEIGHT)\s*[:\-]\s*([\d \t\.,]+?)\s*(MTS|MT|KGS|KG)?(?:\s|\(|\n|$)",
                desc_txt,
                re.IGNORECASE
            )
            if w_desc_m:
                tonnage = to_tonnes(parse_num(w_desc_m.group(1)), w_desc_m.group(2) or "KG")

        if tonnage <= 0.0:
            continue

        hs_m = re.search(r"\bH\.?S\.?\s*CODE\s*[:\-\.]*\s*([\d\.\s]{4,14})", desc_txt, re.IGNORECASE)
        hs_code = re.sub(r"[^0-9]", "", hs_m.group(1))[:10] if hs_m else ""
        comm = classify_commodity(desc_txt, hs_code, use_web_search)

        container_groups = re.findall(r"(\d+)\s*X\s*(\d{2}[A-Za-z0-9]+)", desc_txt, re.IGNORECASE)
        if container_groups:
            total_containers = sum(int(q) for q, _ in container_groups if int(q) > 0)
            for q_str, sz_str in container_groups:
                q_val = int(q_str)
                if q_val <= 0:
                    continue
                c_tonnage = round(tonnage * (q_val / total_containers), 2) if total_containers > 0 else tonnage
                rows.append({
                    "TRANSIT": transit_code,
                    "SHIP": ship, "SHIP LINE": "OCEAN NETWORK EXPRESS", "AGENT": "ONE GH. LTD",
                    "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                    "CONTYPE": normalize_container(sz_str), "CONTQTY": q_val, "COMMODITY": comm, "TONNAGES": c_tonnage
                })
        else:
            cn_tags = re.findall(r"\(CN\)\s*[A-Z0-9]+-([A-Z0-9]{2})\b", marks_txt)
            if cn_tags:
                counts = {}
                for tag in cn_tags:
                    ctype = normalize_container(tag)
                    counts[ctype] = counts.get(ctype, 0) + 1
                total_c = sum(counts.values())
                for ctype, q_val in counts.items():
                    c_tonnage = round(tonnage * (q_val / total_c), 2) if len(counts) > 1 else tonnage
                    rows.append({
                        "TRANSIT": transit_code,
                        "SHIP": ship, "SHIP LINE": "OCEAN NETWORK EXPRESS", "AGENT": "ONE GH. LTD",
                        "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                        "CONTYPE": ctype, "CONTQTY": q_val, "COMMODITY": comm, "TONNAGES": c_tonnage
                    })
            else:
                cont_tags = re.findall(r"\(CN\)\s+([A-Z0-9]+)", marks_txt)
                cont_qty = len(cont_tags) if cont_tags else 1
                cont_type = "40R" if ("REEF" in desc_txt.upper() and "40" in desc_txt) else ("40D" if "40" in desc_txt else "20D")
                rows.append({
                    "TRANSIT": transit_code,
                    "SHIP": ship, "SHIP LINE": "OCEAN NETWORK EXPRESS", "AGENT": "ONE GH. LTD",
                    "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                    "CONTYPE": cont_type, "CONTQTY": cont_qty, "COMMODITY": comm, "TONNAGES": tonnage
                })

    return rows

def parse_one(pdf_text: str, use_web_search: bool = True, pages_y_lines: list = None, pages_words: list = None, pages_vlines: list = None):
    """Universal parser for all ONE (Ocean Network Express) manifest variants."""
    # Prefer coordinate-based tabular extraction when native PDF word boxes are available
    if pages_words and any(pages_words):
        tabular_rows = _parse_one_tabular_pages(pages_words, pages_vlines, use_web_search)
        if tabular_rows:
            return tabular_rows
        # If every B/L in a valid tabular ONE manifest was empty containers, stop cleanly
        joined_words = " ".join(w[4] for pg in pages_words for w in pg).upper()
        if "EMPTY CONTAINER" in joined_words and "1.NAME OF SHIP" in joined_words:
            return []

    # Text / OCR fallback for scanned ONE PDFs and legacy ONE manifest layouts
    rows = []
    source_text = "\n".join(pages_y_lines) if pages_y_lines else pdf_text

    ship = "UNKNOWN VESSEL"
    ship_m1 = re.search(
        r"1\.Name of ship[^\n]*\n[ \t]*([A-Z0-9 \-]+?)(?:\s+\b\d{6,7}\b|\s+CSYD|\s+IMO|\n|$)",
        source_text,
        re.IGNORECASE
    )
    if ship_m1:
        ship = _clean_one_ship_name(ship_m1.group(1))
    else:
        ship_m2 = re.search(
            r"(?:1\.Name of ship|Vessel Name|Vessel)[^\n]*?(?:Page No\.|IMO No\.)?[^\n]*?[ \t]+([A-Z][A-Z0-9 ]+?\s+\d{3,4}[A-Z]?)\s+\d{6,7}\b",
            source_text,
            re.IGNORECASE
        )
        if ship_m2:
            ship = _clean_one_ship_name(ship_m2.group(1))

    # Split page-by-page when pages_y_lines is provided so page headers stay bound to each B/L
    if pages_y_lines:
        shipments = []
        current_bl = None
        for pg in pages_y_lines:
            iso_ports = re.findall(
                r"\b([A-Z]{2}-[A-Z][A-Z0-9 ,.-]+?)(?=\s+[A-Z]{2}-[A-Z]|\s+\d{4}-\d{2}-\d{2}|\n|$)",
                pg
            )
            pg_pod = iso_ports[1].strip().upper() if len(iso_ports) >= 2 else ""
            pg_fd = iso_ports[2].strip().upper() if len(iso_ports) >= 3 else ""
            pg_dest = pg_fd or pg_pod

            bl_hits = list(re.finditer(r"\b(ONEY[A-Z0-9]{8,15})\b", pg))
            if not bl_hits:
                bl_hits = list(re.finditer(r"\b([A-Z]{4}\d{8,12})\b", pg))
            if not bl_hits:
                if current_bl is not None:
                    current_bl["chunks"].append(pg)
                continue

            for idx, m in enumerate(bl_hits):
                if current_bl is not None:
                    shipments.append(current_bl)
                end_pos = bl_hits[idx + 1].start() if idx + 1 < len(bl_hits) else len(pg)
                current_bl = {
                    "bl": m.group(1),
                    "dest": pg_dest,
                    "chunks": [pg[m.start():end_pos]]
                }
        if current_bl is not None:
            shipments.append(current_bl)

        for s in shipments:
            chunk = "\n".join(s["chunks"])
            if not chunk or is_empty_equipment(chunk):
                continue

            dest_m = re.search(r"(?:Final destination|5b\.Port of discharge|Port of discharge)[ \t]*:[ \t]*([^\n]+)", chunk, re.IGNORECASE)
            pod_raw = dest_m.group(1).strip().upper() if dest_m else (s["dest"] or "DURBAN")
            port_info = resolve_port_info(pod_raw, chunk, use_web_search)
            transit_code = classify_transit(chunk, port_info[1], pod_raw)

            wgt_m = re.search(
                r"(?:TOTAL\s+GROSS\s+WEIGHT\s*[:\-]\s*|GROSS\s+WEIGHT\s*[：:\-]\s*|1\)\s*)([\d \t\.,]+?)\s*(MTS|MT|KGS|KG|(?=\([\d,\.]+\s*LBS\)))",
                chunk,
                re.IGNORECASE
            )
            if wgt_m:
                tonnage = to_tonnes(parse_num(wgt_m.group(1)), wgt_m.group(2) or "KG")
            else:
                wgt_fallback = re.search(r"(?:TOTAL\s+GROSS\s+WEIGHT|GROSS\s+WEIGHT)\s*[:\-]\s*([\d \t\.,]+)", chunk, re.IGNORECASE)
                tonnage = to_tonnes(parse_num(wgt_fallback.group(1))) if wgt_fallback else 0.0

            if tonnage <= 0.0:
                continue

            hs_m = re.search(r"\bH\.?S\.?\s*CODE\s*[:\-\.]*\s*([\d\.\s]{4,14})", chunk, re.IGNORECASE)
            hs_code = re.sub(r"[^0-9]", "", hs_m.group(1))[:10] if hs_m else ""

            container_groups = re.findall(r"(\d+)\s*X\s*(\d{2}[A-Za-z0-9]+)", chunk, re.IGNORECASE)
            desc_m = re.search(r"(?:SAID TO CONTAIN:\s*(?:STC\s+)?|\d+\s+PKGS\s+)([\s\S]+?)(?=CN>|HS CODE|FORM M|TOTAL GROSS WEIGHT|\n\s*\d+\)|\n\n|$)", chunk, re.IGNORECASE)
            desc = desc_m.group(1).strip() if desc_m else chunk
            comm = classify_commodity(desc, hs_code, use_web_search)

            if container_groups:
                total_containers = sum(int(q) for q, _ in container_groups if int(q) > 0)
                for q_str, sz_str in container_groups:
                    q_val = int(q_str)
                    if q_val <= 0:
                        continue
                    c_tonnage = round(tonnage * (q_val / total_containers), 2) if total_containers > 0 else tonnage
                    rows.append({
                        "TRANSIT": transit_code,
                        "SHIP": ship, "SHIP LINE": "OCEAN NETWORK EXPRESS", "AGENT": "ONE GH. LTD",
                        "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                        "CONTYPE": normalize_container(sz_str), "CONTQTY": q_val, "COMMODITY": comm, "TONNAGES": c_tonnage
                    })
            else:
                cont_tags = re.findall(r"\(CN\)\s+([A-Z0-9]+)", chunk)
                cont_qty = len(cont_tags) if cont_tags else 1
                cont_type = "40D" if "40" in chunk else "20D"
                rows.append({
                    "TRANSIT": transit_code,
                    "SHIP": ship, "SHIP LINE": "OCEAN NETWORK EXPRESS", "AGENT": "ONE GH. LTD",
                    "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                    "CONTYPE": cont_type, "CONTQTY": cont_qty, "COMMODITY": comm, "TONNAGES": tonnage
                })
        return rows

    # Legacy single-string fallback
    bl_numbers = list(dict.fromkeys(re.findall(r"\b(ONEY[A-Z0-9]{8,15})\b", pdf_text)))
    if not bl_numbers:
        bl_numbers = list(dict.fromkeys(re.findall(r"\b([A-Z]{4}\d{8,12})\b", pdf_text)))

    for i, bl_no in enumerate(bl_numbers):
        next_bl_lookahead = rf"{re.escape(bl_numbers[i + 1])}\b|" if i + 1 < len(bl_numbers) else ""
        pattern = rf"\b{re.escape(bl_no)}\b[\s\S]*?(?=(?:{next_bl_lookahead}\bONEY[A-Z0-9]+\b|\n\s*OUTWARD|\Z))"
        matches = re.findall(pattern, pdf_text)
        chunk = "\n".join(matches) if matches else ""

        if not chunk or is_empty_equipment(chunk):
            continue

        dest_m = re.search(
            r"(?:Final destination|5b\.Port of discharge|Port of discharge)[ \t]*:?[ \t]*([^\n]+)",
            chunk,
            re.IGNORECASE
        )
        pod_raw = dest_m.group(1).strip().upper() if dest_m else ""
        if not pod_raw:
            page_dest = re.search(r"5b\.Port of discharge[ \t:]*([^\n]+)", pdf_text, re.IGNORECASE)
            pod_raw = page_dest.group(1).strip().upper() if page_dest else "DURBAN"

        port_info = resolve_port_info(pod_raw, chunk, use_web_search)
        transit_code = classify_transit(chunk, port_info[1], pod_raw)

        wgt_m = re.search(r"(?:TOTAL GROSS WEIGHT\s*[:\-]\s*|GROSS WEIGHT\s*[：:\-]\s*|1\)\s*)([\d \t\.,]+?)\s*(MTS|MT|KGS|KG|(?=\([\d,\.]+\s*LBS\)))", chunk, re.IGNORECASE)
        if wgt_m:
            tonnage = to_tonnes(parse_num(wgt_m.group(1)), wgt_m.group(2) or "KG")
        else:
            wgt_fallback = re.search(r"(?:TOTAL GROSS WEIGHT\s*[:\-]\s*|GROSS WEIGHT\s*[：:\-]\s*)([\d \t\.,]+)", chunk, re.IGNORECASE)
            tonnage = to_tonnes(parse_num(wgt_fallback.group(1))) if wgt_fallback else 0.0

        if tonnage <= 0.0:
            continue

        hs_m = re.search(r"\bH\.?S\.?\s*CODE\s*[:\-\.]*\s*([\d\.\s]{4,14})", chunk, re.IGNORECASE)
        hs_code = re.sub(r"[^0-9]", "", hs_m.group(1))[:10] if hs_m else ""

        container_groups = re.findall(r"(\d+)\s*X\s*(\d{2}[A-Za-z0-9]+)", chunk, re.IGNORECASE)
        desc_m = re.search(r"(?:SAID TO CONTAIN:\s*(?:STC\s+)?|\d+\s+PKGS\s+)([\s\S]+?)(?=CN>|HS CODE|FORM M|TOTAL GROSS WEIGHT|\n\s*\d+\)|\n\n|$)", chunk, re.IGNORECASE)
        desc = desc_m.group(1).strip() if desc_m else "GENERAL CARGO"
        comm = classify_commodity(desc, hs_code, use_web_search)

        if container_groups:
            total_containers = sum(int(q) for q, _ in container_groups if int(q) > 0)
            for q_str, sz_str in container_groups:
                q_val = int(q_str)
                if q_val <= 0:
                    continue
                c_tonnage = round(tonnage * (q_val / total_containers), 2) if total_containers > 0 else tonnage
                rows.append({
                    "TRANSIT": transit_code,
                    "SHIP": ship, "SHIP LINE": "OCEAN NETWORK EXPRESS", "AGENT": "ONE GH. LTD",
                    "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                    "CONTYPE": normalize_container(sz_str), "CONTQTY": q_val, "COMMODITY": comm, "TONNAGES": c_tonnage
                })
        else:
            cont_tags = re.findall(r"\(CN\)\s+([A-Z0-9]+)", chunk)
            cont_qty = len(cont_tags) if cont_tags else 1
            cont_type = "40D" if "40" in chunk else "20D"
            rows.append({
                "TRANSIT": transit_code,
                "SHIP": ship, "SHIP LINE": "OCEAN NETWORK EXPRESS", "AGENT": "ONE GH. LTD",
                "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                "CONTYPE": cont_type, "CONTQTY": cont_qty, "COMMODITY": comm, "TONNAGES": tonnage
            })
    return rows

def parse_pil(pdf_text: str, use_web_search: bool = True):
    rows = []
    ship_m = re.search(r"Name of ship[^\n]*\n[ \t]*([A-Z0-9 ]+?)(?:CSYD|\b\d{4}|\n)", pdf_text, re.IGNORECASE)
    ship = ship_m.group(1).strip().upper() if ship_m else "UNKNOWN VESSEL"

    sections = re.split(r"(?:\n|^)[ \t]*(?=OUTWARD)", pdf_text)
    for sec in sections:
        pod_m = re.search(r"5b\.Port of discharge[ \t:]*([^\n]+)", sec, re.IGNORECASE)
        pod_raw = pod_m.group(1).strip().upper() if pod_m else "NANSHA"
        port_info = resolve_port_info(pod_raw, sec, use_web_search)

        bl_chunks = re.split(r"(?:\n|^)[ \t]*(?=N/A\s+[A-Z0-9]{8,15})", sec)
        for chunk in bl_chunks:
            if is_empty_equipment(chunk):
                continue

            wgt_m = re.search(r"1\)\s*([\d \t\.,]+)\s*(KGS|KG|MTS|MT)", chunk, re.IGNORECASE)
            raw_w = parse_num(wgt_m.group(1)) if wgt_m else 0.0
            if raw_w <= 0.0:
                continue
            tonnage = to_tonnes(raw_w, wgt_m.group(2))
            transit_code = classify_transit(chunk, port_info[1], pod_raw)

            cont_types = re.findall(r"\((?:CY/CY|FCL/FCL)\)\s*-\s*([A-Z0-9]+)", chunk)
            if cont_types:
                cont_type = normalize_container(cont_types[0])
                cont_qty = len(cont_types)
            else:
                qty_m = re.search(r"(\d+)\s*X\s*(\d{2}[A-Z]*)", chunk)
                cont_qty = int(qty_m.group(1)) if qty_m else 1
                cont_type = normalize_container(qty_m.group(2)) if qty_m else "20D"

            desc_m = re.search(r"(?:SAID TO CONTAIN:|CONTAINER\(S\)\s+SAID\s+TO\s+CONTAIN:)\s*([^\n]+(?:\n[^\n]+)?)", chunk, re.IGNORECASE)
            desc = desc_m.group(1).strip() if desc_m else "GENERAL CARGO"
            comm = classify_commodity(desc, use_web_search=use_web_search)

            rows.append({
                "TRANSIT": transit_code,
                "SHIP": ship, "SHIP LINE": "PACIFIC INTERNATIONAL LINES", "AGENT": "PIL GH. LTD",
                "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                "CONTYPE": cont_type, "CONTQTY": cont_qty, "COMMODITY": comm, "TONNAGES": tonnage
            })
    return rows

def parse_goldstar(pdf_text: str, use_web_search: bool = True):
    rows = []
    ship_m = re.search(r"([A-Z0-9 ]+?)\s+\d{3}/[EWNS]", pdf_text, re.IGNORECASE)
    ship = ship_m.group(1).strip().upper() if ship_m else "UNKNOWN VESSEL"

    global_to_m = re.search(r"To\s*:\s*([^\n]+)", pdf_text, re.IGNORECASE)
    default_pod = global_to_m.group(1).strip().upper() if global_to_m else "ABIDJAN"

    bl_chunks = re.split(r"(?:\n|^)[ \t]*(?=Bill type:)", pdf_text, flags=re.IGNORECASE)
    for chunk in bl_chunks[1:]:
        if is_empty_equipment(chunk):
            continue

        to_m = re.search(r"To\s*:\s*([^\n]+)", chunk, re.IGNORECASE)
        pod_raw = to_m.group(1).strip().upper() if to_m else default_pod
        port_info = resolve_port_info(pod_raw, chunk, use_web_search)
        transit_code = classify_transit(chunk, port_info[1], pod_raw)

        qty_m = re.search(r"(\d+)\s*cont\s*([A-Z0-9]+)\s+([\d \t\.,]+)", chunk, re.IGNORECASE)
        if qty_m:
            cont_qty = int(qty_m.group(1))
            cont_type = normalize_container(qty_m.group(2))
            tonnage = to_tonnes(parse_num(qty_m.group(3)), "KG")
        else:
            continue

        if tonnage <= 0.0:
            continue

        desc_m = re.search(r"CONTAINERS S\.L\.A\.C\.\s*\n[ \t]*([A-Za-z0-9 \t\.,-]+)", chunk)
        desc = desc_m.group(1).strip() if desc_m else "GENERAL CARGO"
        comm = classify_commodity(desc, use_web_search=use_web_search)

        rows.append({
            "TRANSIT": transit_code,
            "SHIP": ship, "SHIP LINE": "GOLD STAR LINE", "AGENT": "ISAG GH. LTD",
            "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
            "CONTYPE": cont_type, "CONTQTY": cont_qty, "COMMODITY": comm, "TONNAGES": tonnage
        })
    return rows

def parse_arkas(pdf_text: str, use_web_search: bool = True):
    rows = []
    ship_m = re.search(r"Vessel\s*\n?[ \t]*([A-Z0-9 \-]+?)(?:\s+[A-Z0-9]{4,}|\n|$)", pdf_text, re.IGNORECASE)
    ship = ship_m.group(1).strip().upper() if ship_m else "UNKNOWN VESSEL"

    bl_chunks = re.split(r"(?:\n|^)[ \t]*(?=B/L#:)", pdf_text, flags=re.IGNORECASE)
    for chunk in bl_chunks[1:]:
        if is_empty_equipment(chunk):
            continue

        pod_m = re.search(r"Port Of Discharge\s*\n?[ \t]*([A-Z ,.-]+?)(?:Terminal|\n|$)", chunk, re.IGNORECASE)
        pod_raw = pod_m.group(1).strip().upper() if pod_m else "GENOA"
        port_info = resolve_port_info(pod_raw, chunk, use_web_search)
        transit_code = classify_transit(chunk, port_info[1], pod_raw)

        wgt_m = re.search(r"BL GROSS WEIGHT\s*:\s*([\d \t\.,]+)\s*(MTS|MT|KGS|KG)?", chunk, re.IGNORECASE)
        tonnage = to_tonnes(parse_num(wgt_m.group(1)), wgt_m.group(2) or "KG") if wgt_m else 0.0
        if tonnage <= 0.0:
            continue

        c_match = re.search(r"BL TOTAL CONTAINERS:\s*(\d+)\s*\n\s*\d+\*(\d{2}[ \t]*[A-Z]+)", chunk)
        if c_match:
            cont_qty = int(c_match.group(1))
            cont_type = normalize_container(c_match.group(2))
        else:
            cont_qty = 1
            cont_type = "40D"

        desc_m = re.search(r"\d+\s+(?:CARTONS|BAGS|PACKAGES)\s*\n[ \t]*([A-Za-z \t]+?)(?:NET WEIGHT|HS CODE|\n)", chunk, re.IGNORECASE)
        desc = desc_m.group(1).strip() if desc_m else "GENERAL CARGO"
        comm = classify_commodity(desc, use_web_search=use_web_search)

        rows.append({
            "TRANSIT": transit_code,
            "SHIP": ship, "SHIP LINE": "ARKAS LINES", "AGENT": "ARKAS GH. LTD",
            "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
            "CONTYPE": cont_type, "CONTQTY": cont_qty, "COMMODITY": comm, "TONNAGES": tonnage
        })
    return rows

def parse_cosco(pdf_text: str, use_web_search: bool = True):
    rows = []
    ship_m = re.search(r"VESSEL\s*:\s*(?:\([A-Z]+\))?[ \t]*([A-Z0-9 ]+?)(?:SHIP FLAG|Voy|\n)", pdf_text, re.IGNORECASE)
    ship = ship_m.group(1).strip().upper() if ship_m else "UNKNOWN VESSEL"

    if "B/LNUMBER:" in pdf_text:
        bl_chunks = re.split(r"(?:\n|^)[ \t]*(?=B/LNUMBER:)", pdf_text)
        for chunk in bl_chunks[1:]:
            if is_empty_equipment(chunk):
                continue

            pod_m = re.search(r"(?:PORT OF DISCHARGE|PLACE OF DELIVERY)\s*:[ \t]*([A-Z ,.-]+)", chunk, re.IGNORECASE)
            pod_raw = pod_m.group(1).strip().upper() if pod_m else "APAPA"
            port_info = resolve_port_info(pod_raw, chunk, use_web_search)
            transit_code = classify_transit(chunk, port_info[1], pod_raw)

            wgt_m = re.search(r"GROSS WEIGHT\s*[：:]\s*([\d \t\.,]+)\s*(KGS|KG|MTS|MT)", chunk, re.IGNORECASE)
            tonnage = to_tonnes(parse_num(wgt_m.group(1)), wgt_m.group(2)) if wgt_m else 0.0
            if tonnage <= 0.0:
                continue

            cont_lines = re.findall(r"\b([0-9]{2}[A-Z]{2})\b[^\n]*\b(?:FCL/FCL|CY/CY)\b", chunk)
            cont_qty = len(cont_lines) if cont_lines else 1
            cont_type = normalize_container(cont_lines[0]) if cont_lines else "20D"

            desc_m = re.search(r"DESCRIPTION OF GOODS\s*\n\s*([A-Z0-9 \t\(\)\.,-]+?)(?:GROSS WEIGHT|FORM M|HS CODE|\n\n)", chunk, re.IGNORECASE)
            desc = desc_m.group(1).strip() if desc_m else "GENERAL CARGO"
            comm = classify_commodity(desc, use_web_search=use_web_search)

            rows.append({
                "TRANSIT": transit_code,
                "SHIP": ship, "SHIP LINE": "COSCO SHIPPING LINE", "AGENT": "COSCO GH. LTD",
                "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                "CONTYPE": cont_type, "CONTQTY": cont_qty, "COMMODITY": comm, "TONNAGES": tonnage
            })
    else:
        bl_chunks = re.split(r"(?:\n|^)[ \t]*(?=Item No\.)", pdf_text)
        for chunk in bl_chunks[1:]:
            if is_empty_equipment(chunk):
                continue

            pod_m = re.search(r"B/L Port of Discharge\s*\n?[ \t]*([A-Z ,.-]+?)\s*B/L Place", chunk, re.IGNORECASE)
            pod_raw = pod_m.group(1).strip().upper() if pod_m else "XIAMEN"
            port_info = resolve_port_info(pod_raw, chunk, use_web_search)
            transit_code = classify_transit(chunk, port_info[1], pod_raw)

            wgt_m = re.search(r"(?:GROSS WEIGHT|TOTAL WEIGHT)\s*[:\s]*([\d,\.]+\d)\s*(KGS|KG|MTS|MT)", chunk, re.IGNORECASE)
            if not wgt_m:
                wgt_m = re.search(r"([\d,\.]+\d)\s*(KGS|KG|MTS|MT)", chunk, re.IGNORECASE)
            tonnage = to_tonnes(parse_num(wgt_m.group(1)), wgt_m.group(2)) if wgt_m else 0.0
            if tonnage <= 0.0:
                continue

            c_match = re.search(r"(\d+)\s*CONTAINER\(S\)", chunk, re.IGNORECASE)
            cont_qty = int(c_match.group(1)) if c_match else 1
            sz_match = re.search(r"\b(20|40|45)\s*(?:FT|'|HC|HQ|GP|DC|RF|RH)\b", chunk, re.IGNORECASE)
            cont_type = normalize_container(sz_match.group(0)) if sz_match else "40D"

            desc_m = re.search(r"Number and Kinds of Package/Description of Goods\s*\n[\s\S]*?\d+\s+(?:BAGS|CARTONS|PACKAGES|PKGS|PALLETS|DRUMS|CASES)\s*\n[\s\S]*?\n[ \t]*([A-Za-z \t]+?)\n", chunk, re.IGNORECASE)
            desc = desc_m.group(1).strip() if desc_m else "GENERAL CARGO"
            comm = classify_commodity(desc, use_web_search=use_web_search)

            rows.append({
                "TRANSIT": transit_code,
                "SHIP": ship, "SHIP LINE": "COSCO SHIPPING LINE", "AGENT": "COSCO GH. LTD",
                "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                "CONTYPE": cont_type, "CONTQTY": cont_qty, "COMMODITY": comm, "TONNAGES": tonnage
            })
    return rows

def parse_maersk(pdf_text: str, use_web_search: bool = True):
    rows = []

    ship_m = re.search(r"(?:^|\n)[ \t]*Vessel[ \t]*\n[ \t]*([A-Z0-9 \-]+?)(?:[ \t]+Page|\n|$)", pdf_text, re.IGNORECASE)
    ship = ship_m.group(1).strip().upper() if ship_m else "UNKNOWN VESSEL"

    carrier, agent = ("CMA CGM", "CMA CGM GH. LTD.") if "CMA CGM" in ship else ("MAERSK LINE", "MAERSK GH. LTD.")

    clean_text = re.sub(
        r"(?:ML Export Manifest\s*\n)?Voyage No\b[^\n]*(?:\n(?!(?:MAEU|WAYBILL)\b)[^\n]*){0,15}?\nRate\s+Currency\s+Prepaid\s+Collect\s*\n",
        "\n",
        pdf_text,
        flags=re.IGNORECASE
    )
    clean_text = re.sub(r"\n[ \t]*ML Export Manifest[ \t]*(?=\n|$)", "\n", clean_text, flags=re.IGNORECASE)

    bl_chunks = re.split(
        r"(?:^|\n)[ \t]*(?=(?:[A-Z0-9]{7,12}(?:\s*\n\s*[0-9]{1,4})?\s*\n\s*(?:MAEU|WAYBILL)\b|\d{8,12}\s+\d+\s*X\s*\d{2}\s*(?:DRY|REEF|OPEN|HC|HR)\b))",
        clean_text
    )

    for chunk in bl_chunks:
        if not ("MAEU" in chunk or "WAYBILL" in chunk):
            continue
        if is_empty_equipment(chunk):
            continue

        pod_m = re.search(r"(?:Final Disch|Vessel Disch|Del):\s*([^,\n]+(?:,[^,\n]+)?)", chunk, re.IGNORECASE)
        pod_raw = pod_m.group(1).strip().upper() if pod_m else "LOME"
        port_info = resolve_port_info(pod_raw, chunk, use_web_search)
        transit_code = classify_transit(chunk, port_info[1], pod_raw)

        cont_summary_m = re.search(
            r"(?:^|\n)[ \t]*([^\n]*\d+\s*X\s*\d{2}\s*(?:DRY|REEF|OPEN|HC|HR)[^\n]*)\n[ \t]*(?:CY|SD|FCL)/(?:CY|SD|FCL)\b",
            chunk,
            re.IGNORECASE
        )
        if cont_summary_m:
            cont_matches = re.findall(r"(\d+)\s*X\s*(\d{2}\s*(?:DRY|REEF|OPEN|HC|HR)[^\n,]*)", cont_summary_m.group(1), re.IGNORECASE)
        else:
            first_line_m = re.search(r"([^\n]*\d+\s*X\s*\d{2}\s*(?:DRY|REEF|OPEN|HC|HR)[^\n]*)", chunk, re.IGNORECASE)
            cont_matches = re.findall(r"(\d+)\s*X\s*(\d{2}\s*(?:DRY|REEF|OPEN|HC|HR)[^\n,]*)", first_line_m.group(1), re.IGNORECASE) if first_line_m else []

        if not cont_matches:
            cont_matches = [("1", "40 DRY")]

        total_cont_qty = sum(int(q) for q, _ in cont_matches if int(q) > 0) or 1

        cleaned_wgt = re.sub(r"Tare(?:\s*Weight)?\s*:\s*[\d\.,\s]+(?:KGS|KG)", "", chunk, flags=re.IGNORECASE)
        tonnage = 0.0

        explicit_totals = re.findall(
            r"(?:TOTAL\s+GROSS\s+WEIGHT|TOTAL\s+GROSS\s+WT|TOTAL\s+GR\.?\s*WT\.?|TOTAL\s+GRS\.?\s*WT\.?|TOTAL\s+G\.?W\.?|TOTAL\s+CARGO\s+GROSS\s+WEIGHT)\s*[:\.\-]*\s*([\d \t\.,]+)\s*(KGS|KG|MTS|MT)",
            cleaned_wgt,
            re.IGNORECASE
        )
        if explicit_totals:
            val_str, unit_str = explicit_totals[0]
            tonnage = to_tonnes(parse_num(val_str), unit_str)
        else:
            col_totals = re.findall(
                r"(?:^|\n)[ \t]*([\d\.,]+)\s*KGS\s*\n\s*(?:Basic Ocean|Additional Import|Additional Export|Container Protect|Inland Haulage|Additional|Storage Export|Inspection Fee|Demurrage|Detention|Electronic Cargo|Terminal Handling|Port Additionals|Import Service|Documentation fee|Document Stamp|Verified Gross Mass|Rollable Compensation|Late Payment|Transport Document|DMR Free|Change of Destination|Consignee FT|Spot Booking|3rd Party)",
                cleaned_wgt,
                re.IGNORECASE
            )
            if col_totals:
                tonnage = to_tonnes(parse_num(col_totals[0]), "KG")
            else:
                standalone_kgs = re.findall(r"(?:^|\n)[ \t]*([\d\.,]+)\s*KGS(?:[ \t]+[\d\.,]+[ \t]*CBM)?[ \t]*(?:\n|$)", cleaned_wgt, re.IGNORECASE)
                valid_standalone = [parse_num(w) for w in standalone_kgs if parse_num(w) > 0]
                if valid_standalone:
                    tonnage = to_tonnes(max(valid_standalone), "KG")
                else:
                    item_matches = re.findall(
                        r"(?:BALES|BAGS|PACKAGES|CARTONS|UNITS|PIECES|COLIS|PKGS|PACKAGE|SACKS|CARTON|BALE|PLTS|PALLET|PALLETS|CTNS|BOXES|ROLLS|DRUMS|DRUM|CRATES|SETS|IBCS)\s+([\d \t\.,]+)\s*KGS",
                        cleaned_wgt,
                        re.IGNORECASE
                    )
                    valid_nums = [parse_num(w) for w in item_matches if parse_num(w) > 0]
                    if valid_nums:
                        raw_kg = sum(valid_nums) if (total_cont_qty > 1 and len(valid_nums) > 1) else max(valid_nums)
                        tonnage = to_tonnes(raw_kg, "KG")

        if tonnage <= 0:
            continue

        hs_m = re.search(r"Shipper Provided HS Code\s*[:\-\.]*\s*(\d{4,10})", chunk, re.IGNORECASE)
        if not hs_m:
            hs_m = re.search(r"\bH\.?S\.?N?(?:\s*CODE)?(?:\s*NO\.?)?\s*[:\-\.]+\s*(\d{4,10})", chunk, re.IGNORECASE)
        hs = hs_m.group(1) if hs_m else ""

        desc_parts = []
        d1 = re.search(
            r"(?:CY|SD|FCL)/(?:CY|SD|FCL)\s*\n([\s\S]+?)(?=\n(?:Basic Ocean Freight|Additional Import Service|Additional Export Service|Documentation fee|Document Stamp Tax|Late Payment Fee|Electronic Cargo Release|Rollable Compensation|Transport Document|Detention Fee|Demurrage Fee|DMR Free|Change of Destination|Consignee FT|Final Disch:|Shipper:|Consignee:|$))",
            chunk,
            re.IGNORECASE
        )
        if d1:
            desc_parts.append(d1.group(1))

        for d2 in re.finditer(
            r"\nML-[A-Z0-9]+\s*\n(?:(?:Customs Seal|Shipper Seal)\s*\n\s*[A-Z0-9]+\s*\n)?(?!(?:27|26|28)\d{7}\b)([\s\S]+?)(?=\n(?:Basic Ocean Freight|Additional Import Service|Additional Export Service|Documentation fee|Document Stamp Tax|Late Payment Fee|Electronic Cargo Release|Rollable Compensation|Transport Document|Detention Fee|Demurrage Fee|Export Service|3rd Party Fine|Operational Cost|Terminal Handling|Port Additionals|Recovery for Handling|Value Protect|$))",
            chunk,
            re.IGNORECASE
        ):
            block_txt = d2.group(1).strip()
            if block_txt and not re.match(r"^(?:CY|SD|FCL)/(?:CY|SD|FCL)\b", block_txt, re.IGNORECASE):
                desc_parts.append(block_txt)

        raw_desc = "\n".join(desc_parts)
        raw_desc = re.sub(r"(?:Shipper Provided HS Code|Notify|Second Notify|Third Notify|Fourth Notify|Fifth Notify|2nd Notify|3rd Notify|4th Notify|5th Notify|ALSO NOTIFY|DESTINATION AGENT ADDRESS|Tare:)[^\n]*", "", raw_desc, flags=re.IGNORECASE)
        desc = raw_desc.strip()

        comm = classify_commodity(desc, hs, use_web_search)

        for q_str, sz_str in cont_matches:
            q_val = int(q_str)
            if q_val <= 0:
                continue
            c_tonnage = round(tonnage * (q_val / total_cont_qty), 2) if len(cont_matches) > 1 else tonnage
            rows.append({
                "TRANSIT": transit_code,
                "SHIP": ship, "SHIP LINE": carrier, "AGENT": agent,
                "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                "CONTYPE": normalize_container(sz_str), "CONTQTY": q_val, "COMMODITY": comm, "TONNAGES": c_tonnage
            })
    return rows

def parse_msc(pages_text: list, use_web_search: bool = True):
    """Parser for Mediterranean Shipping Company (MSC) Cargo Manifests."""
    rows = []
    full_text = "\n".join(pages_text)

    ship_m = re.search(r"Vessel\s*:\s*([A-Z0-9 \-]+?)(?:\s*\(\d+\)|\n|$)", full_text, re.IGNORECASE)
    if not ship_m:
        ship_m = re.search(r"\b(MSC\s+[A-Z0-9 \-]+?)\s*\(\d{4,6}\)", full_text, re.IGNORECASE)
    if not ship_m:
        ship_m = re.search(r"\b([A-Z0-9 \-]+?)\s*\(\d{4,6}\)\s+[A-Z0-9]{4,8}\b", full_text)
    ship = ship_m.group(1).strip().upper() if ship_m else "UNKNOWN VESSEL"

    shipments = []
    current_bl = None

    for page_txt in pages_text:
        if not page_txt.strip():
            continue
        upper_pg = page_txt.upper()
        if "SUMMARY" in upper_pg and ("EQUIPMENT TYPE" in upper_pg or "GRAND TOTAL" in upper_pg):
            continue

        pod_raw = ""
        hdr_slice_m = re.search(
            r"(?:BILL ISSUANCE|5b\.\s*PORT OF DISCHARGE)([\s\S]+?)(?=SHIPPER\s*\(SH\)|B/L NR\.|MEDU[A-Z]{1,3}\d|MSCU[A-Z]{1,3}\d|$)",
            page_txt,
            re.IGNORECASE
        )
        if hdr_slice_m:
            hdr_clean = hdr_slice_m.group(1)
            hdr_clean = re.sub(r"Transshipment:[^\n]*", "", hdr_clean, flags=re.IGNORECASE)
            hdr_clean = re.sub(
                r"\b(?:MSC\s+TEMA|TEMA|TAKORADI|ACCRA|KUMASI|GHANA|Panama|Liberia|Marshall\s+Islands|Malta|Cyprus|Portugal|Antigua|Madeira|PLACE OF RECEIPT|FINAL DESTINATION|5a\.\s*PORT OF LOADING|5b\.\s*PORT OF DISCHARGE|3\.-\s*NATIONALITY OF SHIP|\(not required in U\.S\.\)|BILL ISSUANCE)\b",
                "",
                hdr_clean,
                flags=re.IGNORECASE
            )
            pod_raw = re.sub(r"\s+", " ", hdr_clean).strip().upper()

        if not pod_raw:
            pod_raw = "ANTWERP"

        body = page_txt
        tbl_hdr_m = re.search(r"(?:Service Contract|9\s*-\s*MEASURMENT|DESCRIPTION OF GOODS)[^\n]*\n", page_txt, re.IGNORECASE)
        if tbl_hdr_m:
            after_hdr = page_txt[tbl_hdr_m.end():]
            if re.search(r"\b(?:MEDU|MSCU)[A-Z]{1,3}\d{5,9}\b", after_hdr) or not re.search(r"\b(?:MEDU|MSCU)[A-Z]{1,3}\d{5,9}\b", page_txt):
                body = after_hdr

        bl_matches = list(re.finditer(r"(?<!CN:\s)\b((?:MEDU|MSCU)[A-Z]{1,3}\d{5,9})\b", body))
        if bl_matches:
            pre_text = body[:bl_matches[0].start()].strip()
            if pre_text and current_bl is not None:
                current_bl["chunks"].append(pre_text)

            for idx, m in enumerate(bl_matches):
                if current_bl is not None:
                    shipments.append(current_bl)
                end_pos = bl_matches[idx + 1].start() if idx + 1 < len(bl_matches) else len(body)
                current_bl = {
                    "bl": m.group(1),
                    "pod": pod_raw,
                    "chunks": [body[m.start():end_pos]]
                }
        else:
            if current_bl is not None:
                current_bl["chunks"].append(body)

    if current_bl is not None:
        shipments.append(current_bl)

    for s in shipments:
        chunk = "\n".join(s["chunks"])
        if is_empty_equipment(chunk):
            continue

        port_info = resolve_port_info(s["pod"], chunk, use_web_search)
        transit_code = classify_transit(chunk, port_info[1], s["pod"])

        cont_counts = {}
        tot_cont_m = re.search(r"Total No\. of containers:\s*([^\n]+)", chunk, re.IGNORECASE)
        if tot_cont_m:
            for q_str, sz_str in re.findall(r"(\d+)\s*x\s*((?:20|40|45)['\s]*[^\n,]+)", tot_cont_m.group(1), re.IGNORECASE):
                q_val = int(q_str)
                if q_val > 0:
                    ctype = normalize_container(sz_str)
                    cont_counts[ctype] = cont_counts.get(ctype, 0) + q_val

        if not cont_counts:
            cn_list = re.findall(r"\bCN:\s*[A-Z]{4}\d{7}\b", chunk)
            qty_fb = len(cn_list) if cn_list else 1
            sz_fb = "40R" if "REEF" in chunk.upper() and "40" in chunk else ("40D" if "40'" in chunk or "40 HIGH" in chunk.upper() else "20D")
            cont_counts = {sz_fb: qty_fb}

        total_cont_qty = sum(cont_counts.values()) or 1

        total_kg = 0.0
        tot_line_m = re.search(r"Total on this bill of lading:([^\n]+)", chunk, re.IGNORECASE)
        if tot_line_m:
            kgs_m = re.search(r"\b(\d[\d,]*\.\d{2})\s*kgs\.?", tot_line_m.group(1), re.IGNORECASE)
            if kgs_m:
                total_kg = parse_num(kgs_m.group(1))
            else:
                tot_line_clean = re.sub(r"[\d,\.]+\s*(?:cu\.\s*m\.?|lbs\.?)", "", tot_line_m.group(1), flags=re.IGNORECASE)
                tot_nums = re.findall(r"\b(\d[\d,]*\.\d{2})\b", tot_line_clean)
                if tot_nums:
                    total_kg = parse_num(tot_nums[-1])

        body_no_tot = re.split(r"Total No\. of containers:", chunk, flags=re.IGNORECASE)[0]
        body_no_net = re.sub(r"(?:NET\s*WEIGHT|Tare\s*Weight)[^\n]*", "", body_no_tot, flags=re.IGNORECASE)
        if total_kg <= 0.0:
            wgt_matches = re.findall(r"\b(\d[\d,]*\.\d{2})\s*kgs\.", body_no_net, re.IGNORECASE)
            total_kg = sum(parse_num(w) for w in wgt_matches)

        tonnage = round(total_kg / 1000.0, 2)
        if tonnage <= 0.0:
            continue

        hs_m = re.search(r"(?:HS\s*CODE|Harmonized\s*Code)\s*[:\.]*\s*([\d\.\s]{4,14})", chunk, re.IGNORECASE)
        hs = re.sub(r"[^0-9]", "", hs_m.group(1))[:10] if hs_m else ""

        desc_clean = re.sub(r"(?:^|\n)\s*(?:SH|CO|NF|CN|SN|MN|Tare Weight|Service Contract|EXPRESS RELEASE|Total No\. of containers|Total on this bill)[^\n]*", "", body_no_net, flags=re.IGNORECASE)
        desc_clean = re.sub(r"\b\d[\d,]*\.\d{2}(?:kgs|lbs|cu\.\s*m|cu\.ft)\.?", "", desc_clean, flags=re.IGNORECASE)
        comm = classify_commodity(desc_clean, hs, use_web_search)

        for ctype, q_val in cont_counts.items():
            c_tonnage = round(tonnage * (q_val / total_cont_qty), 2) if len(cont_counts) > 1 else tonnage
            rows.append({
                "TRANSIT": transit_code,
                "SHIP": ship, "SHIP LINE": "MEDITERRANEAN SHIPPING COMPANY", "AGENT": "MSC GH. LTD",
                "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                "CONTYPE": ctype, "CONTQTY": q_val, "COMMODITY": comm, "TONNAGES": c_tonnage
            })

    return rows

def parse_grimaldi(pdf_text: str, use_web_search: bool = True):
    """Parser for Grimaldi Deep Sea S.p.A. / Grimaldi Lines Cargo Manifests."""
    rows = []

    ship_m = re.search(r"Name Of Ship And Voyage No\.[^\n]*\n[ \t]*\|?[ \t]*([A-Z0-9 \-]+?)[ \t]*:", pdf_text, re.IGNORECASE)
    ship = ship_m.group(1).strip().upper() if ship_m else "UNKNOWN VESSEL"

    pages = re.split(r"Page\s+\d+\s+of\s+\d+", pdf_text, flags=re.IGNORECASE)
    shipments = []
    current_bl = None

    for page_txt in pages:
        if not page_txt.strip():
            continue
        if any(skip in page_txt for skip in ["Parameter Information:", "Header Page", "Totals For :", "Grand Totals :", "Summary Totals :"]):
            continue
        if "B/L No." not in page_txt:
            continue

        pod_val = ""
        del_val = ""
        hdr_m = re.search(r"\|[^\n]*Port Of Discharge[^\n]*\n(\|[^\n]+)", page_txt, re.IGNORECASE)
        if hdr_m:
            cols = [c.strip() for c in hdr_m.group(1).split("|")]
            if len(cols) >= 7:
                pod_val = cols[5].upper()
                del_val = cols[6].upper()
            elif len(cols) >= 6:
                pod_val = cols[-2].upper()
        if not pod_val:
            pod_fb = re.search(r"Port Of Discharge\s*\n[ \t]*\|?[ \t]*([A-Z0-9 \-,]+)", page_txt, re.IGNORECASE)
            pod_val = pod_fb.group(1).strip().upper() if pod_fb else "ANTWERP"

        page_dest = del_val if (del_val and del_val != "XXX") else pod_val

        body_m = re.search(r"\|B/L No\.[^\n]*\n\|[-]+\|[ \t]*\n([\s\S]*)", page_txt, re.IGNORECASE)
        body = body_m.group(1) if body_m else page_txt

        for line in body.splitlines():
            if re.match(r"^\s*\|?[-]{5,}\|?\s*$", line):
                continue
            bl_m = re.match(r"^\s*\|?\s*(\[?[A-Z]\d{8,12}(?:\[[A-Z0-9]+\])?\]?)\s*\|", line)
            if bl_m:
                if current_bl:
                    shipments.append(current_bl)
                current_bl = {"bl": bl_m.group(1), "pod": page_dest, "lines": [line]}
            elif current_bl is not None:
                current_bl["lines"].append(line)

    if current_bl:
        shipments.append(current_bl)

    for s in shipments:
        chunk = "\n".join(s["lines"])
        if is_empty_equipment(chunk) or s["pod"] == "XXX":
            continue

        port_info = resolve_port_info(s["pod"], chunk, use_web_search)
        transit_code = classify_transit(chunk, port_info[1], s["pod"])

        cont_matches = re.findall(r"\b(\d+)\s*-\s*((?:20|40)\s*ft\.?[^\n\|]*)", chunk, re.IGNORECASE)
        cont_counts = {}
        for q_str, desc_sz in cont_matches:
            q_val = int(q_str)
            if q_val <= 0:
                continue
            ctype = normalize_container(desc_sz)
            cont_counts[ctype] = cont_counts.get(ctype, 0) + q_val

        if not cont_counts:
            cont_counts = {"20D": 1}

        total_cont_qty = sum(cont_counts.values()) or 1

        cn_weights = re.findall(r"CN\s*:\s*[A-Z0-9]+[^\n]*?\|\s*([\d,]+\.\d{2})\s*\|", chunk)
        if not cn_weights:
            no_tare = re.sub(r"[^\n]*\bTARE\b[^\n]*", "", chunk, flags=re.IGNORECASE)
            no_tare = re.sub(r"[^\n]*Freight payable[^\n]*", "", no_tare, flags=re.IGNORECASE)
            cn_weights = re.findall(r"(?:^|\||\s)([\d,]+\.\d{2})\s*(?:\||$)", no_tare)

        total_kg = sum(parse_num(w) for w in cn_weights)
        tonnage = round(total_kg / 1000.0, 2)
        if tonnage <= 0.0:
            continue

        desc_lines = []
        for line in s["lines"]:
            cols = line.split("|")
            if len(cols) >= 6:
                cell = cols[4].strip()
                if cell and not re.match(r"^(?:TARE|\d+-(?:20|40)\s*ft\.|CONTAINER\(S\)|Freight payable|Continue On Next Page)", cell, re.IGNORECASE):
                    desc_lines.append(cell)

        if not desc_lines:
            d_fb = re.search(r"CONTAINER\(S\)\s*SAID\s+TO\s+CONTAIN\s*([\s\S]+?)(?:Freight payable|CN\s*:|$)", chunk, re.IGNORECASE)
            if d_fb:
                desc_lines.append(d_fb.group(1))

        desc = " ".join(desc_lines).strip()
        comm = classify_commodity(desc, use_web_search=use_web_search)

        for ctype, q_val in cont_counts.items():
            c_tonnage = round(tonnage * (q_val / total_cont_qty), 2) if len(cont_counts) > 1 else tonnage
            rows.append({
                "TRANSIT": transit_code,
                "SHIP": ship, "SHIP LINE": "GRIMALDI LINES", "AGENT": "GRIMALDI GHANA LTD",
                "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                "CONTYPE": ctype, "CONTQTY": q_val, "COMMODITY": comm, "TONNAGES": c_tonnage
            })

    return rows

def parse_ael(pdf_text: str, use_web_search: bool = True):
    rows = []
    ship_m = re.search(r"Name of ship:\s*([^\n]+)", pdf_text, re.IGNORECASE)
    ship = ship_m.group(1).strip().upper() if ship_m else "UNKNOWN VESSEL"

    last_pod = "PORT VENDRES"
    bl_chunks = re.split(r"(?:\n|^)[ \t]*(?=TEMPOV\w+|TEMDKR\w+|TAKPOV\w+|TAKDKR\w+)", pdf_text)
    if bl_chunks:
        hdr_pod = re.search(r"Port of Discharge:\s*([^\n]+)", bl_chunks[0], re.IGNORECASE)
        if hdr_pod:
            last_pod = hdr_pod.group(1).strip().upper()

    for chunk in bl_chunks[1:]:
        pod_m = re.search(r"Port of Discharge:\s*([^\n]+)", chunk, re.IGNORECASE)
        if pod_m:
            last_pod = pod_m.group(1).strip().upper()

        if is_empty_equipment(chunk):
            continue

        port_info = resolve_port_info(last_pod, chunk, use_web_search)
        transit_code = classify_transit(chunk, port_info[1], last_pod)

        is_breakbulk = "PALLETS IN HOLD" in chunk.upper()
        if is_breakbulk:
            cont_type = ""
            cont_qty = None
        else:
            cont_m = re.search(r"(\d+)\s*X\s*40['\s]*hc reefer", chunk, re.IGNORECASE)
            cont_qty = int(cont_m.group(1)) if cont_m else 1
            cont_type = "40R"

        wgt_m = re.search(r"TOTAL GROSS WEIGHT\s*:\s*([\d \t\.,]+)\s*(KGS|KG|MTS|MT)", chunk, re.IGNORECASE)
        tonnage = to_tonnes(parse_num(wgt_m.group(1)), wgt_m.group(2)) if wgt_m else 0.0

        upper_chunk = chunk.upper()
        if re.search(r"\bYAMS?\b", upper_chunk):
            comm = "LYM"
        elif "BANANA" in upper_chunk:
            comm = "LBN"
        else:
            comm = "LPN"

        if tonnage > 0:
            rows.append({
                "TRANSIT": transit_code,
                "SHIP": ship, "SHIP LINE": "AFRICA EXPRESS LINE", "AGENT": "EOLIS GH. LTD",
                "PORT": port_info[0], "CTRY": port_info[1], "RANGE": port_info[2],
                "CONTYPE": cont_type, "CONTQTY": cont_qty, "COMMODITY": comm, "TONNAGES": tonnage
            })
    return rows

# ==========================================
# 4. USER INTERFACE & ROUTING
# ==========================================

st.title("🚢 Ghana Ports Export Manifest Auto-Coder")
st.markdown("Universal Manifest Coding System (CMA CGM, Maersk, MSC, Grimaldi, PIL, ONE, Arkas, Cosco, Gold Star, AEL).")

col1, col2, col3 = st.columns([1, 1, 1])

with col1:
    month_selected = st.selectbox("Select Operating Month", [
        "JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE",
        "JULY", "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"
    ], index=datetime.now().month - 1)

with col2:
    rotation_option = st.selectbox("Document Orientation / Rotation", [
        "0° (Normal / Upright)",
        "90° Clockwise (Sideways / Landscape)",
        "180° (Upside Down)",
        "270° (Counter-Clockwise)"
    ], index=0)

    rotation_degrees = {
        "0° (Normal / Upright)": 0,
        "90° Clockwise (Sideways / Landscape)": 90,
        "180° (Upside Down)": 180,
        "270° (Counter-Clockwise)": 270
    }[rotation_option]

with col3:
    enable_web_search = st.checkbox("🌐 Enable Web Search (Ports & Commodities)", value=True)
    show_debug_text = st.checkbox("Show Raw Text Preview (Diagnostics)", value=False)

uploaded_files = st.file_uploader("Upload Manifest PDFs", type=["pdf"], accept_multiple_files=True)

if uploaded_files:
    start_btn = st.button("🚀 Process & Code Manifest", type="primary", use_container_width=True)

    if start_btn:
        all_extracted_rows = []
        debug_previews = []
        ocr_warnings = []
        progress_bar = st.progress(0)
        status_text = st.empty()

        for idx, uploaded_file in enumerate(uploaded_files):
            file_bytes = uploaded_file.getvalue()
            pages_text = []
            pages_text_sorted = []
            pages_y_lines = []
            pages_words = []
            pages_vlines = []

            with fitz.open(stream=file_bytes, filetype="pdf") as doc:
                total_pages = len(doc)
                for p_idx in range(total_pages):
                    status_text.text(f"Reading page {p_idx + 1} of {total_pages} ({uploaded_file.name})...")
                    page = doc[p_idx]
                    if rotation_degrees != 0:
                        page.set_rotation((page.rotation + rotation_degrees) % 360)

                    txt = page.get_text("text")
                    txt_sorted = page.get_text("text", sort=True)
                    words = page.get_text("words") or []
                    y_lines = words_to_lines(words) if words else txt_sorted

                    vlines = []
                    try:
                        for d in page.get_drawings():
                            for item in d.get("items", []):
                                if item[0] == "l":
                                    p1, p2 = item[1], item[2]
                                    if abs(p1.x - p2.x) < 2.0 and abs(p2.y - p1.y) > 80.0:
                                        vlines.append((p1.x + p2.x) / 2.0)
                                elif item[0] == "re":
                                    r = item[1]
                                    if r.height > 80.0:
                                        vlines.extend([r.x0, r.x1])
                    except Exception:
                        pass

                    if len(txt.strip()) < 30 and len(page.get_images()) > 0:
                        pix = page.get_pixmap(dpi=250)
                        img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                        try:
                            txt = pytesseract.image_to_string(img)
                            txt_sorted = txt
                            y_lines = txt
                            words = []
                            vlines = []
                        except Exception as e:
                            ocr_warnings.append(f"{uploaded_file.name} p.{p_idx + 1}: {e}")

                    pages_text.append(txt)
                    pages_text_sorted.append(txt_sorted)
                    pages_y_lines.append(y_lines)
                    pages_words.append(words)
                    pages_vlines.append(vlines)

            full_text = "\n".join(pages_text)
            upper_text = full_text.upper()

            status_text.text("Detecting shipping carrier and extracting cargo rows...")

            parsed = []
            carrier_detected = "MAERSK (FALLBACK)"
            is_maersk = "ML EXPORT MANIFEST" in upper_text or "MAERSK LINE" in upper_text or bool(re.search(r"\bMAEU\b", upper_text))
            is_cma_cgm = (
                "CMA\\CGM" in upper_text
                or "CMA/CGM" in upper_text
                or "PFP077B_CMA" in upper_text
                or ("CMA CGM" in upper_text and not is_maersk)
            )

            if is_cma_cgm:
                carrier_detected = "CMA CGM"
                parsed = parse_cma_cgm(pages_y_lines, enable_web_search)
            elif is_maersk:
                carrier_detected = "MAERSK"
                parsed = parse_maersk(full_text, enable_web_search)
            elif re.search(r"MEDITERRANEAN\s+SHIPPING", upper_text) or re.search(r"\b(?:MEDU|MSCU)[A-Z]{1,3}\d{5,9}\b", upper_text):
                carrier_detected = "MSC"
                parsed = parse_msc(pages_text_sorted, enable_web_search)
            elif "GRIMALDI DEEP SEA" in upper_text or "GRIMALDI LINES" in upper_text or "GRIMALDI GHANA" in upper_text:
                carrier_detected = "GRIMALDI"
                parsed = parse_grimaldi(full_text, enable_web_search)
            elif "OCEAN NETWORK EXPRESS" in upper_text or re.search(r"\bONEY[A-Z0-9]{6,}\b", upper_text) or "DAMMAM EXPRESS" in upper_text:
                carrier_detected = "ONE"
                parsed = parse_one(
                    full_text,
                    enable_web_search,
                    pages_y_lines=pages_y_lines,
                    pages_words=pages_words,
                    pages_vlines=pages_vlines
                )
            elif "PACIFIC INTERNATIONAL" in upper_text or "KOTA SYDNEY" in upper_text or (re.search(r"\bPIL\b", upper_text) and ("OUTWARD" in upper_text or "5B.PORT OF DISCHARGE" in upper_text)):
                carrier_detected = "PIL"
                parsed = parse_pil(full_text, enable_web_search)
          elif "GOLD STAR" in upper_text or "GOSUTEM" in upper_text or "GOSUTAK" in upper_text or "CONDOR 630/E" in upper_text:
                carrier_detected = "GOLD STAR"
                parsed = parse_goldstar(full_text, enable_web_search)
            elif "ARKAS" in upper_text or re.search(r"\bARKU\d{5,}\b", upper_text) or "MICHEL A" in upper_text:
                carrier_detected = "ARKAS"
                parsed = parse_arkas(full_text, enable_web_search)
            elif "COSCO SHIPPING" in upper_text or re.search(r"\bCOSU\d{5,}\b", upper_text) or "EXPORT REPORT MANIFEST" in upper_text:
                carrier_detected = "COSCO"
                parsed = parse_cosco(full_text, enable_web_search)
            elif "EOLIS" in upper_text or "CAMEROUN EXPRESS" in upper_text or "AFRICA EXPRESS" in upper_text or re.search(r"\b(?:TEMPOV|TEMDKR|TAKPOV|TAKDKR)\w+\b", upper_text):
                carrier_detected = "AEL"
                parsed = parse_ael(full_text, enable_web_search)
            else:
                parsed = parse_maersk(full_text, enable_web_search)

            if carrier_detected in ("CMA CGM", "ONE"):
                preview_src = "\n".join(pages_y_lines)
            elif carrier_detected == "MSC":
                preview_src = "\n".join(pages_text_sorted)
            else:
                preview_src = full_text
            debug_previews.append((uploaded_file.name, carrier_detected, preview_src[:2000]))

            for r in parsed:
                r["MONTH"] = month_selected
                r.setdefault("TRANSIT", "")
                all_extracted_rows.append(r)

            progress_bar.progress((idx + 1) / len(uploaded_files))

        status_text.empty()
        progress_bar.empty()

        if ocr_warnings:
            st.warning(f"OCR could not run on {len(ocr_warnings)} page(s) (check Tesseract installation): {ocr_warnings[0]}")

        st.session_state["debug_previews"] = debug_previews
        st.session_state["coded_month"] = month_selected

        if all_extracted_rows:
            df = pd.DataFrame(all_extracted_rows)
            col_order = ["MONTH", "TRANSIT", "SHIP", "SHIP LINE", "AGENT", "PORT", "CTRY", "RANGE", "CONTYPE", "CONTQTY", "COMMODITY", "TONNAGES"]
            df = df.reindex(columns=col_order)
            df["CONTQTY"] = pd.to_numeric(df["CONTQTY"], errors="coerce").astype("Int64")
            df["TONNAGES"] = pd.to_numeric(df["TONNAGES"], errors="coerce")
            st.session_state["coded_df"] = df
        else:
            st.session_state["coded_df"] = None
            st.error("No valid cargo rows were found. Tip: Check 'Show Raw Text Preview' to inspect the extracted text.")

if show_debug_text and st.session_state.get("debug_previews"):
    for fname, carrier_det, preview_txt in st.session_state["debug_previews"]:
        with st.expander(f"🔍 Raw Text Preview ({fname} — Detected: {carrier_det})"):
            st.text(preview_txt if preview_txt else "[NO TEXT EXTRACTED]")

if st.session_state.get("coded_df") is not None:
    df_display = st.session_state["coded_df"]
    col_order = ["MONTH", "TRANSIT", "SHIP", "SHIP LINE", "AGENT", "PORT", "CTRY", "RANGE", "CONTYPE", "CONTQTY", "COMMODITY", "TONNAGES"]

    st.success(f"Successfully processed and coded {len(df_display)} manifest rows!")
    st.subheader("Interactive Review Screen (Edit if needed)")
    edited_df = st.data_editor(
        df_display,
        use_container_width=True,
        num_rows="dynamic",
        column_config={
            "TONNAGES": st.column_config.NumberColumn("TONNAGES", format="%.2f")
        }
    )

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        edited_df.to_excel(writer, index=False, sheet_name="CODED MANIFEST")
        ws = writer.sheets["CODED MANIFEST"]
        tonnages_col_idx = col_order.index("TONNAGES") + 1
        for r_idx in range(2, len(edited_df) + 2):
            cell = ws.cell(row=r_idx, column=tonnages_col_idx)
            if cell.value is not None and pd.notna(cell.value):
                try:
                    cell.value = float(cell.value)
                    cell.number_format = "0.00"
                except (ValueError, TypeError):
                    pass

    export_month = st.session_state.get("coded_month", month_selected)
    current_year = datetime.now().year
    st.download_button(
        label="📥 Download Coded Excel Sheet (.xlsx)",
        data=buffer.getvalue(),
        file_name=f"{export_month} {current_year} CODING.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
                
