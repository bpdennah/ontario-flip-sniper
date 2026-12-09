import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus, urljoin
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

SEEN_FILE = "seen_ids.json"
WATCHLIST_FILE = "watchlist.json"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
EVENT_NAME = os.environ.get("GITHUB_EVENT_NAME", "manual")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    ),
    "Accept-Language": "en-CA,en;q=0.9",
}

CHAIR_FIELD_GUIDE_PROMPT = """
You are auditing a secondhand office chair listing photo for an experienced Ontario chair flipper.
Never trust the seller's title alone — seller labels are tentative until proven by photo tells.

ONLY THESE MODELS ARE TARGETS:
- Steelcase: Gesture, Leap V1, Leap V2, Amia, Think (REJECT Steelcase Series 1!)
- Herman Miller: Aeron, Mirra 1/2, Sayl, Celle, Embody, Cosm, Lino, Verus
- Nightingale: CXO 6200D only
- Haworth: Fern, Zody, Soji only (REJECT Very and X99!)
- Humanscale: Freedom high-back with headrest only (REJECT Diffrient World, Smart, Liberty!)
- Teknion/Okamura: Contessa

FIELD-GUIDE TELLS REQUIRED FOR "FIRM" ID:
- Leap: LiveBack curved spine + 4D arms / Steelcase badge
- Think: horizontal flexor wire ribs + Steelcase arms/base (TRAP: ribbed mesh alone or white frame + ribbed mesh is often Series 1 or generic!)
- Aeron: full Pellicle mesh seat & back + curved frame / PostureFit pad
- Mirra: TriFlex perforated polymer lattice back + distinctive HM arms/base (TRAP: cheap Amazon taskers mimic lattice backs, especially under $25!)
- Cosm: Y-spine visible through continuous mesh
- CXO 6200D: large scale, wide backrest, huge oval foam seat pan, rear badge, T-shaped lumbar mechanism (NOTE: seller saying "fixed-height armrests" does NOT rule out CXO)
- Zody: asymmetrical PAL lumbar adjustment pads on rear
- Contessa: polished aluminum frame/chassis + fine mesh back + paddle controls in armrests
- TRAP: perforated polymer back alone does NOT separate Embody from Mirra 1.

REJECT OUTRIGHT: budget foam taskers, flip-up-arm Amazon/Wayfair chairs, Staples Hyken/Dexley, gaming/racing bucket seats, stools, guest/meeting chairs, parts/accessories.

Listing Title: {title}
Listed Price: {price}

Reply ONLY in valid JSON:
{{
  "is_target": true/false,
  "confidence": "FIRM" | "TENTATIVE" | "REJECT",
  "detected_model": "Best model name or Unknown",
  "cues_seen": "Short visual tells seen in thumbnail",
  "verify_in_full_photos": "Exact tell to check in full-size photos (empty if FIRM)",
  "condition_flags": "Any visible damage, torn mesh, missing arms, stains, or None"
}}
"""


def load_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def parse_price(raw, is_cents: bool = False) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) / 100.0 if is_cents else float(raw)
    text = str(raw).replace(",", "")
    if "free" in text.lower():
        return 0.0
    m = re.search(r"\$?\s*(\d+(?:\.\d{1,2})?)", text)
    return float(m.group(1)) if m else None


def is_within_age(iso_date: str | None, max_days: int) -> bool:
    if not iso_date:
        return True
    try:
        dt = datetime.fromisoformat(iso_date.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - dt) <= timedelta(days=max_days)
    except Exception:
        return True


def classify_geo(location: str, title: str, geo_tiers: dict) -> str:
    hay = f"{location} {title}".lower()
    if any(c in hay for c in geo_tiers.get("hamilton_local", [])):
        return "Hamilton Local (Best)"
    if any(c in hay for c in geo_tiers.get("commute_corridor", [])):
        return "Commute Corridor (Mon/Tue/Thu)"
    if any(c in hay for c in geo_tiers.get("tough_pickup", [])):
        return "Tough Pickup"
    return location or "Ontario (Check Pickup)"


def detect_scam_tells(title: str, desc: str, price: float | None, cap: float) -> list[str]:
    text = f"{title} {desc}".lower()
    tells = []
    if any(k in text for k in ["can deliver", "free delivery", "delivery available", "delivery offered"]):
        tells.append("delivery offered")
    if any(k in text for k in ["multiple available", "several available", "many available", "in stock", "bulk available"]):
        tells.append("multi-unit claim")
    if "perfect condition" in text or "brand new" in text:
        if price is not None and cap >= 300 and price <= cap * 0.55:
            tells.append("too-good-to-be-true 'perfect/new' price")
    return tells


def send_ntfy(title: str, message: str, click_url: str, image_url: str = "", tag: str = "moneybag", priority: int = 4) -> None:
    if not NTFY_TOPIC:
        print(f"[DRY RUN] {title}\n{message}\n{click_url}\n")
        return

    payload = {
        "topic": NTFY_TOPIC,
        "title": title[:120],
        "message": message,
        "click": click_url,
        "tags": [tag],
        "priority": priority,
    }
    if image_url and image_url.startswith("http"):
        payload["attach"] = image_url

    try:
        resp = requests.post("https://ntfy.sh", json=payload, timeout=15)
        resp.raise_for_status()
    except Exception as exc:
        print(f"[WARN] ntfy send failed: {exc}")


def vision_screen_chair(title: str, price_str: str, image_url: str) -> dict | None:
    if not (GEMINI_API_KEY and image_url):
        return None
    try:
        from google import genai
        from google.genai import types

        img_resp = requests.get(image_url, headers=HEADERS, timeout=12)
        img_resp.raise_for_status()
        client = genai.Client(api_key=GEMINI_API_KEY)
        prompt = CHAIR_FIELD_GUIDE_PROMPT.format(title=title, price=price_str)

        res = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                types.Part.from_bytes(data=img_resp.content, mime_type="image/jpeg"),
                prompt,
            ],
        )
        raw_txt = re.sub(r"```json|```", "", (res.text or "")).strip()
        return json.loads(raw_txt)
    except Exception as exc:
        print(f"[WARN] Chair vision skipped: {exc}")
        return None


def extract_kijiji_from_next_data(node, results: list, max_age_days: int) -> None:
    if isinstance(node, dict):
        url = node.get("url") or node.get("seoUrl") or ""
        title = node.get("title")
        if isinstance(title, str) and isinstance(url, str) and "/v-" in url:
            if not is_within_age(node.get("activationDate"), max_age_days):
                return

            price_obj = node.get("price")
            if isinstance(price_obj, dict):
                if price_obj.get("formattedAmount"):
                    price_val = parse_price(price_obj.get("formattedAmount"))
                else:
                    price_val = parse_price(price_obj.get("amount"), is_cents=True)
            else:
                price_val = parse_price(price_obj)

            img = ""
            imgs = node.get("imageUrls") or node.get("media") or []
            if isinstance(imgs, list) and imgs:
                first = imgs[0]
                img = first if isinstance(first, str) else first.get("href", "") if isinstance(first, dict) else ""

            loc = ""
            loc_obj = node.get("location")
            if isinstance(loc_obj, dict):
                loc = loc_obj.get("name", "")
            elif isinstance(loc_obj, str):
                loc = loc_obj

            full_url = url if url.startswith("http") else urljoin("https://www.kijiji.ca", url)
            ad_id = str(node.get("id") or full_url.rstrip("/").split("/")[-1])
            results.append({
                "id": f"kijiji:{ad_id}",
                "source": "Kijiji",
                "title": title.strip(),
                "desc": str(node.get("description") or "")[:300],
                "price": price_val,
                "location": loc or "Ontario",
                "url": full_url,
                "image": img,
            })
        for v in node.values():
            extract_kijiji_from_next_data(v, results, max_age_days)
    elif isinstance(node, list):
        for item in node:
            extract_kijiji_from_next_data(item, results, max_age_days)


def scrape_kijiji(urls: list[str], max_age_days: int) -> list[dict]:
    items = []
    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            if resp.status_code != 200:
                print(f"[WARN] Kijiji HTTP {resp.status_code} on {url}")
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            script = soup.find("script", id="__NEXT_DATA__")
            found_here = []
            if script and script.string:
                extract_kijiji_from_next_data(json.loads(script.string), found_here, max_age_days)
            if not found_here:
                for a in soup.select('a[href*="/v-"]'):
                    title = a.get_text(" ", strip=True)
                    href = a.get("href", "")
                    if len(title) < 4:
                        continue
                    full_url = urljoin("https://www.kijiji.ca", href)
                    parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
                    found_here.append({
                        "id": f"kijiji:{full_url.rstrip('/').split('/')[-1]}",
                        "source": "Kijiji",
                        "title": title,
                        "desc": "",
                        "price": parse_price(parent_text),
                        "location": "Ontario",
                        "url": full_url,
                        "image": "",
                    })
            items.extend(found_here)
            time.sleep(1.2)
        except Exception as exc:
            print(f"[WARN] Kijiji error on {url}: {exc}")
    return items


def scrape_hibid(page, queries: list[str]) -> list[dict]:
    items = []
    for q in queries:
        url = f"https://hibid.com/ontario/lots?q={quote_plus(q)}"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3000)
            soup = BeautifulSoup(page.content(), "html.parser")
            for a in soup.select('a[href*="/lot/"]'):
                title = a.get_text(" ", strip=True)
                href = a.get("href", "")
                lot_match = re.search(r"/lot/(\d+)", href)
                if len(title) < 4 or not lot_match:
                    continue
                card = a.find_parent(["div", "article", "li"])
                card_text = card.get_text(" ", strip=True) if card else ""
                img_el = card.find("img") if card else None
                items.append({
                    "id": f"hibid:{lot_match.group(1)}",
                    "source": "HiBid ON",
                    "title": title,
                    "desc": card_text[:250],
                    "price": parse_price(card_text),
                    "location": "Ontario",
                    "url": urljoin("https://hibid.com", href),
                    "image": (img_el.get("src") or img_el.get("data-src") or "") if img_el else "",
                })
        except Exception as exc:
            print(f"[WARN] HiBid error for '{q}': {exc}")
    return items


def scrape_maxsold(page, keywords: list[str], allowed_cities: list[str]) -> list[dict]:
    items = []
    try:
        page.goto("https://maxsold.com/canada/ontario", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3500)
        soup = BeautifulSoup(page.content(), "html.parser")

        auction_links = []
        for a in soup.select('a[href*="/auction/"]'):
            txt = a.get_text(" ", strip=True)
            href = urljoin("https://maxsold.com", a.get("href", ""))
            if any(z in txt.lower() for z in allowed_cities) and href not in [x[0] for x in auction_links]:
                auction_links.append((href, txt))

        for a_url, a_loc in auction_links[:10]:
            try:
                page.goto(a_url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(2200)
                a_soup = BeautifulSoup(page.content(), "html.parser")
                for link in a_soup.select('a[href*="/listing/"]'):
                    title = link.get_text(" ", strip=True)
                    if not any(kw in title.lower() for kw in keywords):
                        continue
                    href = urljoin("https://maxsold.com", link.get("href", ""))
                    lid = re.search(r"/listing/(\d+)", href)
                    card = link.find_parent(["div", "article", "li"])
                    card_text = card.get_text(" ", strip=True) if card else ""
                    img_el = card.find("img") if card else None
                    items.append({
                        "id": f"maxsold:{lid.group(1) if lid else href}",
                        "source": "MaxSold",
                        "title": title,
                        "desc": card_text[:250],
                        "price": parse_price(card_text),
                        "location": a_loc[:50],
                        "url": href,
                        "image": (img_el.get("src") or "") if img_el else "",
                    })
            except Exception as exc:
                print(f"[WARN] MaxSold auction skipped ({a_url}): {exc}")
    except Exception as exc:
        print(f"[WARN] MaxSold index error: {exc}")
    return items


def scrape_gcsurplus(page, allowed_cities: list[str]) -> list[dict]:
    items = []
    try:
        page.goto("https://gcsurplus.ca/mn-eng.cfm?snc=wfsav&vndsld=0", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3500)
        link = page.locator("a", has_text="Office furniture and equipment").first
        if link.count() > 0:
            link.click()
            page.wait_for_timeout(3500)
            soup = BeautifulSoup(page.content(), "html.parser")
            for a in soup.select('a[href*="lci="]'):
                title = a.get_text(" ", strip=True)
                parent = a.find_parent(["tr", "div", "li"])
                ptxt = parent.get_text(" ", strip=True) if parent else title
                if "on" not in ptxt.lower() and not any(z in ptxt.lower() for z in allowed_cities):
                    continue
                href = urljoin("https://gcsurplus.ca/", a.get("href", ""))
                lci = re.search(r"lci=([A-Za-z0-9]+)", href)
                items.append({
                    "id": f"gcsurplus:{lci.group(1) if lci else href}",
                    "source": "GCSurplus ON",
                    "title": title or "GCSurplus Office Furniture Lot",
                    "desc": ptxt[:250],
                    "price": parse_price(ptxt),
                    "location": "Ontario (Federal Surplus)",
                    "url": href,
                    "image": "",
                })
    except Exception as exc:
        print(f"[WARN] GCSurplus error: {exc}")
    return items


def match_chair_model(text_l: str, mcfg: dict) -> tuple[str, dict | None]:
    for rule in mcfg.get("model_rules", []):
        if any(alias in text_l for alias in rule["aliases"]):
            return "brand", rule
    if any(k in text_l for k in mcfg.get("combo_keywords", [])):
        return "combo", {"name": "Desk + Chair Combo (Tier 3)", "cap": mcfg["combo_max_price"], "floor": "Check chair model in combo"}
    if any(k in text_l for k in mcfg.get("sleeper_keywords", [])):
        return "sleeper", {"name": "Unlabeled Sleeper (Tier 1)", "cap": mcfg["sleeper_max_price"], "floor": "Verify brand/model in photos"}
    return "none", None


def passes_aeron_size_rule(title: str, desc: str, effective_price: float) -> tuple[bool, str]:
    """$350 is ONLY a buy at Size C; A/B or unstated size must be strictly under $350."""
    text = f"{title} {desc}".lower()
    is_size_c = bool(re.search(r"\bsize\s*c\b|\btype\s*c\b|\baeron\s*c\b", text))
    is_size_ab = bool(re.search(r"\bsize\s*[ab]\b|\btype\s*[ab]\b|\baeron\s*[ab]\b", text))
    if effective_price >= 350:
        if is_size_c:
            return True, "Size C stated (Try-It buy at $350 cap)"
        return False, "Aeron >= $350 without Size C stated (watched for drop)"
    if is_size_c:
        return True, "Size C under $350"
    if is_size_ab:
        return True, "Size A/B under $350 (flip margin check)"
    return True, "Size unstated (verify A/B/C dot count under rim)"


def evaluate_chairs(mcfg: dict, items: list[dict], seen: set, watchlist: dict, settings: dict) -> int:
    sent = 0
    max_alerts = settings.get("max_alerts_per_run", 15)
    use_vision = settings.get("enable_vision_filter", False)
    geo_tiers = settings.get("geo_tiers", {})

    for item in items:
        if sent >= max_alerts:
            break
        if item["id"] in seen:
            continue

        title_l = item["title"].lower()
        desc_l = item.get("desc", "").lower()
        if any(bad in title_l for bad in mcfg.get("exclude_keywords", [])):
            continue

        tier, rule = match_chair_model(f"{title_l} {desc_l}", mcfg)
        if tier == "none" or not rule:
            continue

        raw_price = item["price"]
        # Bake MaxSold 18% buyer's premium + 13% HST directly into cap enforcement
        effective_price = (raw_price * 1.18 * 1.13) if (raw_price is not None and item["source"] == "MaxSold") else raw_price
        cap = rule["cap"]

        # Handle over-cap targets -> add silently to Reprice Watch instead of alerting
        if effective_price is not None:
            if effective_price > cap:
                if tier == "brand" and effective_price <= cap * mcfg.get("watchlist_max_multiplier", 1.8):
                    watchlist[item["id"]] = {
                        "id": item["id"],
                        "source": item["source"],
                        "title": item["title"],
                        "url": item["url"],
                        "image": item.get("image", ""),
                        "location": item["location"],
                        "model": rule["name"],
                        "cap": cap,
                        "floor": rule["floor"],
                        "last_price": round(effective_price, 2),
                        "added_ts": int(time.time()),
                    }
                continue

            # Enforce Aeron Size C rule
            aeron_note = ""
            if "aeron" in rule["name"].lower():
                ok, aeron_note = passes_aeron_size_rule(item["title"], item.get("desc", ""), effective_price)
                if not ok:
                    watchlist[item["id"]] = {
                        "id": item["id"],
                        "source": item["source"],
                        "title": item["title"],
                        "url": item["url"],
                        "image": item.get("image", ""),
                        "location": item["location"],
                        "model": rule["name"],
                        "cap": 349,  # Needs to drop under $350 unless Size C
                        "floor": rule["floor"],
                        "last_price": round(effective_price, 2),
                        "added_ts": int(time.time()),
                    }
                    continue
        else:
            aeron_note = ""

        # Skip generic unlabeled sleepers if visio
