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
    text = str(raw).replace(",", "").strip()
    if not text:
        return None
    # Allow pure numeric strings (e.g. meta tags like "150.00")
    if re.fullmatch(r"\d+(?:\.\d{1,2})?", text):
        return float(text)
    # Match only an exact "Free" label (ignores "smoke free" / "pet free")
    if re.fullmatch(r"free", text, flags=re.IGNORECASE):
        return 0.0
    # Require a $ sign in mixed text so "PSA 9", "1st ed", or "Leap V2" are never read as prices
    m = re.search(r"\$\s*(\d+(?:\.\d{1,2})?)", text)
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

def extract_kijiji_from_next_data(data: dict, max_age_days: int) -> tuple[bool, list[dict]]:
    """Parse Kijiji's __APOLLO_STATE__ JSON. Returns (found_schema, listings)."""
    apollo = data.get("props", {}).get("pageProps", {}).get("__APOLLO_STATE__")
    if not isinstance(apollo, dict) or not apollo:
        return False, []

    raw_listings = []
    root = apollo.get("ROOT_QUERY", {})
    srp = next((v for k, v in root.items() if k.startswith("searchResultsPageByUrl") and isinstance(v, dict)), None)
    if srp and isinstance(srp.get("results"), dict):
        res_obj = srp["results"]
        main_refs = next((v for k, v in res_obj.items() if k.startswith("mainListings") and isinstance(v, list)), [])
        for ref in main_refs:
            if isinstance(ref, dict) and ref.get("__ref") in apollo:
                raw_listings.append(apollo[ref["__ref"]])

    if not raw_listings:
        for k, v in apollo.items():
            if k.startswith("StandardListing:") and isinstance(v, dict):
                raw_listings.append(v)

    results = []
    for node in raw_listings:
        if node.get("adSource") == "TOP_AD":
            continue
        flags = node.get("flags")
        if isinstance(flags, dict) and flags.get("topAd"):
            continue

        post_date = node.get("sortingDate") or node.get("activationDate")
        if not is_within_age(post_date, max_age_days):
            continue

        title = str(node.get("title") or "").strip()
        url = str(node.get("url") or node.get("seoUrl") or "").strip()
        if not title or not url:
            continue

        price_obj = node.get("price")
        price_val = None
        if isinstance(price_obj, dict):
            ptype = str(price_obj.get("type") or "").upper()
            if ptype == "FREE":
                price_val = 0.0
            elif price_obj.get("amount") is not None:
                price_val = float(price_obj["amount"]) / 100.0
            elif price_obj.get("formattedAmount"):
                price_val = parse_price(price_obj["formattedAmount"])
        else:
            price_val = parse_price(price_obj)

        img = ""
        imgs = node.get("imageUrls") or node.get("media") or []
        if isinstance(imgs, list) and imgs:
            first = imgs[0]
            if isinstance(first, str):
                img = first
            elif isinstance(first, dict):
                img = first.get("href") or first.get("url") or ""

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
            "title": title,
            "desc": str(node.get("description") or "")[:300],
            "price": price_val,
            "location": loc or "Ontario",
            "url": full_url,
            "image": img,
        })

    return True, results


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
            parsed_next_data = False
            found_here = []
            if script and script.string:
                parsed_next_data, found_here = extract_kijiji_from_next_data(json.loads(script.string), max_age_days)

            # Only fall back to HTML if __NEXT_DATA__ wasn't present (not when age filter returned 0)
            if not parsed_next_data:
                for card in soup.select('[data-testid="listing-card"], li[data-testid^="listing-card"]'):
                    a = card.select_one('a[href*="/v-"]')
                    if not a:
                        continue
                    title = a.get_text(" ", strip=True)
                    if len(title) < 4:
                        continue
                    full_url = urljoin("https://www.kijiji.ca", a.get("href", ""))
                    price_el = card.select_one('[data-testid="listing-price"]')
                    loc_el = card.select_one('[data-testid="listing-location"]')
                    img_el = card.select_one("img")
                    found_here.append({
                        "id": f"kijiji:{full_url.rstrip('/').split('/')[-1]}",
                        "source": "Kijiji",
                        "title": title,
                        "desc": "",
                        "price": parse_price(price_el.get_text(" ", strip=True)) if price_el else None,
                        "location": loc_el.get_text(" ", strip=True) if loc_el else "Ontario",
                        "url": full_url,
                        "image": (img_el.get("src") or "") if img_el else "",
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
        # Skip generic unlabeled sleepers if vision is off and price > $75 to avoid junk spam
        if tier == "sleeper" and not use_vision and (effective_price is None or effective_price > 75):
            continue

        price_str = f"${raw_price:.0f} CAD" if raw_price is not None else "Check Price"
        if item["source"] == "MaxSold" and raw_price is not None:
            price_str += f" (~${effective_price:.0f} all-in)"
        elif item["source"] == "HiBid ON" and raw_price is not None:
            price_str += " (+BP/HST)"

        # Field-guide vision screening (when enabled)
        status_tag = "TENTATIVE"
        ai_lines = []
        if use_vision and item.get("image"):
            v = vision_screen_chair(item["title"], price_str, item["image"])
            if v:
                if not v.get("is_target") or v.get("confidence") == "REJECT":
                    seen.add(item["id"])
                    continue
                status_tag = v.get("confidence", "TENTATIVE")
                if v.get("detected_model"):
                    ai_lines.append(f"Photo ID: {v['detected_model']} ({v.get('cues_seen', '')})")
                if v.get("verify_in_full_photos"):
                    ai_lines.append(f"Verify: {v['verify_in_full_photos']}")
                if v.get("condition_flags") and v["condition_flags"].lower() != "none":
                    ai_lines.append(f"Condition Red Flag: {v['condition_flags']}")
        else:
            ai_lines.append("Verify: Seller label tentative — confirm field-guide tells & damage in full photos")

        scam_tells = detect_scam_tells(item["title"], item.get("desc", ""), effective_price, cap)
        prefix = "⚠️ SCAM-SUSPECT | " if scam_tells else f"[{status_tag}] "
        geo_tag = classify_geo(item["location"], item["title"], geo_tiers)

        body_lines = [
            f"{item['title']}",
            f"Candidate: {rule['name']} (Cap: ${cap})",
            f"Price: {price_str} | Floor: {rule['floor']}",
            f"Pickup: {geo_tag} ({item['source']})",
        ]
        if aeron_note:
            body_lines.append(f"Aeron Rule: {aeron_note}")
        if scam_tells:
            body_lines.append(f"Scam Tells: {', '.join(scam_tells)} — check seller account age & ratings!")
        body_lines.extend(ai_lines)

        send_ntfy(
            title=f"{prefix}{price_str} — {rule['name']}",
            message="\n".join(body_lines),
            click_url=item["url"],
            image_url=item.get("image", ""),
            tag="warning" if scam_tells else mcfg.get("ntfy_tag", "chair"),
            priority=5 if status_tag == "FIRM" and not scam_tells else 4,
        )
        seen.add(item["id"])
        watchlist.pop(item["id"], None)
        sent += 1

    return sent


def run_reprice_watch(watchlist: dict, seen: set, geo_tiers: dict) -> int:
    """At noon & 7pm Toronto time, re-check Kijiji watched listings for drops to <= cap."""
    sent = 0
    now_ts = int(time.time())
    to_remove = []

    for wid, entry in list(watchlist.items())[:25]:
        if now_ts - entry.get("added_ts", now_ts) > 21 * 86400:
            to_remove.append(wid)
            continue
        if wid in seen or entry.get("source") != "Kijiji":
            continue

        try:
            resp = requests.get(entry["url"], headers=HEADERS, timeout=15)
            if resp.status_code == 404:
                to_remove.append(wid)
                continue
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            meta_price = soup.find("meta", {"property": "product:price:amount"})
            new_price = parse_price(meta_price.get("content")) if meta_price else None
            if new_price is None:
                m = re.search(r'"price"\s*:\s*"?(\d+(?:\.\d{1,2})?)"?', resp.text)
                new_price = float(m.group(1)) if m else None

            if new_price is not None and new_price <= entry["cap"]:
                geo_tag = classify_geo(entry["location"], entry["title"], geo_tiers)
                msg = (
                    f"{entry['title']}\n"
                    f"Dropped: ${entry['last_price']:.0f} → ${new_price:.0f} CAD (Cap: ${entry['cap']})\n"
                    f"Floor: {entry['floor']} | Pickup: {geo_tag}"
                )
                send_ntfy(
                    title=f"[REPRICE DROP] ${new_price:.0f} — {entry['model']}",
                    message=msg,
                    click_url=entry["url"],
                    image_url=entry.get("image", ""),
                    tag="chart_with_downwards_trend",
                    priority=5,
                )
                seen.add(wid)
                to_remove.append(wid)
                sent += 1
            elif new_price is not None:
                entry["last_price"] = new_price
            time.sleep(1.0)
        except Exception as exc:
            print(f"[WARN] Watchlist check failed ({wid}): {exc}")

    for wid in to_remove:
        watchlist.pop(wid, None)
    return sent


def evaluate_cards(mcfg: dict, items: list[dict], seen: set, settings: dict) -> int:
    sent = 0
    max_alerts = settings.get("max_alerts_per_run", 15)
    for item in items:
        if sent >= max_alerts:
            break
        if item["id"] in seen:
            continue
        title_l = item["title"].lower()
        if any(bad in title_l for bad in mcfg.get("exclude_keywords", [])):
            continue
        if not any(kw in title_l for kw in mcfg.get("brand_keywords", []) + mcfg.get("sleeper_keywords", [])):
            continue
        raw_price = item["price"]
        eff = (raw_price * 1.18 * 1.13) if (raw_price is not None and item["source"] == "MaxSold") else raw_price
        if eff is not None and eff > mcfg["max_price"]:
            continue

        price_str = f"${raw_price:.0f} CAD" if raw_price is not None else "Check Price"
        if item["source"] == "MaxSold" and raw_price is not None:
            price_str += f" (~${eff:.0f} all-in)"

        send_ntfy(
            title=f"[{mcfg['label']}] {price_str} - {item['source']}",
            message=f"{item['title']}\nPrice: {price_str}\nSource: {item['source']} ({item['location']})",
            click_url=item["url"],
            image_url=item.get("image", ""),
            tag=mcfg.get("ntfy_tag", "video_game"),
        )
        seen.add(item["id"])
        sent += 1
    return sent


def main() -> None:
    with open("config.yaml", "r", encoding="utf-8") as f:
        full_cfg = yaml.safe_load(f)

    settings = full_cfg["settings"]
    tz = ZoneInfo(settings.get("timezone", "America/Toronto"))
    now_local = datetime.now(tz)
    is_manual = EVENT_NAME == "workflow_dispatch"

    now_mins = now_local.hour * 60 + now_local.minute
    start_mins = settings.get("active_start_hour", 7) * 60
    end_mins = settings.get("active_end_hour", 21) * 60 + settings.get("active_end_minute", 30)
    if not is_manual and not (start_mins <= now_mins <= end_mins):
        print(f"[QUIET] {now_local.strftime('%H:%M %Z')} is outside 7:00am–9:30pm active window. Exiting.")
        return
        

    run_full_3centre = is_manual or (now_local.hour in settings.get("full_sweep_hours", [9, 17]))
    run_reprice = is_manual or (now_local.hour in settings.get("reprice_watch_hours", [12, 19]))
    print(f"[START] {now_local.strftime('%Y-%m-%d %H:%M %Z')} | 3-Centre: {run_full_3centre} | RepriceWatch: {run_reprice}")

    seen = set(load_json(SEEN_FILE, []))
    watchlist = load_json(WATCHLIST_FILE, {})
    geo_tiers = settings.get("geo_tiers", {})
    allowed_cities = (
        geo_tiers.get("hamilton_local", [])
        + geo_tiers.get("commute_corridor", [])
        + (geo_tiers.get("tough_pickup", []) if run_full_3centre else [])
    )
    max_age = settings.get("max_listing_age_days", 2)
    total_sent = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=HEADERS["User-Agent"])
        page = context.new_page()

        ccfg = full_cfg["monitors"]["office_chairs"]
        chair_items = []
        kijiji_brand_urls = list(ccfg.get("kijiji_brand_hamilton", []))
        if run_full_3centre:
            kijiji_brand_urls.extend(ccfg.get("kijiji_brand_gta", []))
        chair_items.extend(scrape_kijiji(kijiji_brand_urls, max_age))
        chair_items.extend(scrape_hibid(page, ccfg.get("hibid_brand_queries", [])))
        chair_items.extend(scrape_maxsold(page, ccfg.get("maxsold_keywords", []), allowed_cities))
        if ccfg.get("check_gcsurplus"):
            chair_items.extend(scrape_gcsurplus(page, allowed_cities))

        kijiji_generic_urls = list(ccfg.get("kijiji_generic_hamilton", []))
        if run_full_3centre:
            kijiji_generic_urls.extend(ccfg.get("kijiji_generic_gta", []))
        chair_items.extend(scrape_kijiji(kijiji_generic_urls, max_age))
        chair_items.extend(scrape_hibid(page, ccfg.get("hibid_generic_queries", [])))

        unique_chairs = list({item["id"]: item for item in chair_items}.values())
        print(f"[INFO] office_chairs: scanned {len(unique_chairs)} unique listings")
        total_sent += evaluate_chairs(ccfg, unique_chairs, seen, watchlist, settings)

        if run_reprice and watchlist:
            print(f"[INFO] reprice_watch: checking {len(watchlist)} watched over-cap chairs")
            total_sent += run_reprice_watch(watchlist, seen, geo_tiers)

        rcfg = full_cfg["monitors"]["cards_and_retro"]
        retro_items = []
        retro_items.extend(scrape_kijiji(rcfg.get("kijiji_urls", []), max_age))
        retro_items.extend(scrape_hibid(page, rcfg.get("hibid_queries", [])))
        retro_items.extend(scrape_maxsold(page, rcfg.get("maxsold_keywords", []), allowed_cities))

        unique_retro = list({item["id"]: item for item in retro_items}.values())
        print(f"[INFO] cards_and_retro: scanned {len(unique_retro)} unique listings")
        total_sent += evaluate_cards(rcfg, unique_retro, seen, settings)

        browser.close()

    save_json(SEEN_FILE, sorted(seen)[-5000:])
    save_json(WATCHLIST_FILE, watchlist)
    print(f"[DONE] Sent {total_sent} new alerts. Watchlist size: {len(watchlist)}")


if __name__ == "__main__":
    main()
