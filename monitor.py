import json
import os
import re
import time
from urllib.parse import quote_plus, urljoin

import requests
import yaml
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

SEEN_FILE = "seen_ids.json"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    ),
    "Accept-Language": "en-CA,en;q=0.9",
}


def load_seen() -> set:
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen(seen: set) -> None:
    # Keep file compact (last 5,000 seen listings)
    trimmed = sorted(seen)[-5000:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(trimmed, f, indent=2)


def parse_price(raw) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        # Kijiji Apollo cache often stores prices in cents (e.g., 7500 -> $75.00)
        return float(raw) / 100.0 if raw >= 1000 and raw % 100 == 0 else float(raw)
    text = str(raw).replace(",", "")
    if "free" in text.lower():
        return 0.0
    m = re.search(r"(\d+(?:\.\d{1,2})?)", text)
    return float(m.group(1)) if m else None


def send_ntfy(title: str, message: str, click_url: str, image_url: str = "", tag: str = "moneybag") -> None:
    if not NTFY_TOPIC:
        print(f"[DRY RUN] {title} | {message} | {click_url}")
        return

    payload = {
        "topic": NTFY_TOPIC,
        "title": title[:120],
        "message": message,
        "click": click_url,
        "tags": [tag],
        "priority": 4,
    }
    if image_url and image_url.startswith("http"):
        payload["attach"] = image_url

    try:
        resp = requests.post("https://ntfy.sh", json=payload, timeout=15)
        resp.raise_for_status()
    except Exception as exc:
        print(f"[WARN] ntfy send failed: {exc}")


def vision_screen(monitor_key: str, title: str, image_url: str) -> tuple[bool, str]:
    """Optional Gemini Vision check for vague sleeper listings."""
    if not (GEMINI_API_KEY and image_url):
        return True, ""
    try:
        from google import genai
        from google.genai import types

        img_resp = requests.get(image_url, headers=HEADERS, timeout=12)
        img_resp.raise_for_status()
        client = genai.Client(api_key=GEMINI_API_KEY)

        if monitor_key == "office_chairs":
            prompt = (
                f"Listing title: '{title}'. Look at this office chair photo. "
                "Is this likely a high-end commercial ergonomic chair (Herman Miller, Steelcase, "
                "Nightingale, Haworth, Humanscale, Allsteel, Knoll, Teknion, ErgoCentric) worth "
                "flipping for $150+ CAD? Reply ONLY with JSON: "
                '{"worth_it": true/false, "note": "short model guess"}'
            )
        else:
            prompt = (
                f"Listing title: '{title}'. Look at this photo of trading cards or video games. "
                "Does it appear to contain vintage/collectible cards (Pokemon, Yu-Gi-Oh, MTG) or "
                "retro Nintendo hardware/games rather than generic junk/sports bulk? Reply ONLY "
                'with JSON: {"worth_it": true/false, "note": "short reason"}'
            )

        res = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                types.Part.from_bytes(data=img_resp.content, mime_type="image/jpeg"),
                prompt,
            ],
        )
        raw_txt = re.sub(r"```json|```", "", (res.text or "")).strip()
        parsed = json.loads(raw_txt)
        return bool(parsed.get("worth_it", False)), str(parsed.get("note", ""))
    except Exception as exc:
        print(f"[WARN] Vision screen skipped ({exc})")
        return True, ""


def extract_kijiji_from_next_data(node, results: list) -> None:
    """Recursively locate listing objects inside Kijiji's Next.js __NEXT_DATA__ blob."""
    if isinstance(node, dict):
        url = node.get("url") or node.get("seoUrl") or ""
        title = node.get("title")
        if isinstance(title, str) and isinstance(url, str) and "/v-" in url:
            price_obj = node.get("price")
            if isinstance(price_obj, dict):
                price_val = parse_price(price_obj.get("amount") or price_obj.get("formattedAmount"))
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
                "price": price_val,
                "location": loc or "Ontario",
                "url": full_url,
                "image": img,
            })
        for v in node.values():
            extract_kijiji_from_next_data(v, results)
    elif isinstance(node, list):
        for item in node:
            extract_kijiji_from_next_data(item, results)


def scrape_kijiji(urls: list[str]) -> list[dict]:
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
                data = json.loads(script.string)
                extract_kijiji_from_next_data(data, found_here)

            # Lightweight HTML fallback if schema shifts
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
                        "price": parse_price(parent_text),
                        "location": "Ontario",
                        "url": full_url,
                        "image": "",
                    })
            items.extend(found_here)
            time.sleep(1.5)
        except Exception as exc:
            print(f"[WARN] Kijiji scrape error on {url}: {exc}")
    return items


def scrape_hibid(page, queries: list[str]) -> list[dict]:
    items = []
    for q in queries:
        url = f"https://hibid.com/ontario/lots?q={quote_plus(q)}"
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3500)
            soup = BeautifulSoup(page.content(), "html.parser")
            for a in soup.select('a[href*="/lot/"]'):
                title = a.get_text(" ", strip=True)
                href = a.get("href", "")
                if len(title) < 4:
                    continue
                lot_match = re.search(r"/lot/(\d+)", href)
                if not lot_match:
                    continue
                card = a.find_parent(["div", "article", "li"])
                card_text = card.get_text(" ", strip=True) if card else ""
                img_el = card.find("img") if card else None
                img_url = (img_el.get("src") or img_el.get("data-src") or "") if img_el else ""
                items.append({
                    "id": f"hibid:{lot_match.group(1)}",
                    "source": "HiBid ON",
                    "title": title,
                    "price": parse_price(card_text),
                    "location": "Ontario",
                    "url": urljoin("https://hibid.com", href),
                    "image": img_url,
                })
        except Exception as exc:
            print(f"[WARN] HiBid error for '{q}': {exc}")
    return items


def scrape_maxsold(page, keywords: list[str], pickup_zones: list[str]) -> list[dict]:
    items = []
    try:
        page.goto("https://maxsold.com/canada/ontario", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(4000)
        soup = BeautifulSoup(page.content(), "html.parser")

        # Grab active Ontario auction links matching pickup zones
        auction_links = []
        for a in soup.select('a[href*="/auction/"]'):
            txt = a.get_text(" ", strip=True).lower()
            href = urljoin("https://maxsold.com", a.get("href", ""))
            if any(z in txt for z in pickup_zones) and href not in auction_links:
                auction_links.append(href)

        for a_url in auction_links[:8]:
            try:
                page.goto(a_url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(2500)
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
                        "price": parse_price(card_text),
                        "location": "Ontario Pickup",
                        "url": href,
                        "image": (img_el.get("src") or "") if img_el else "",
                    })
            except Exception as exc:
                print(f"[WARN] MaxSold auction scan skipped ({a_url}): {exc}")
    except Exception as exc:
        print(f"[WARN] MaxSold index error: {exc}")
    return items


def scrape_gcsurplus(page, pickup_zones: list[str]) -> list[dict]:
    items = []
    url = "https://gcsurplus.ca/mn-eng.cfm?snc=wfsav&vndsld=0"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(4000)
        # Click into Commodity 7100: Office furniture and equipment
        furniture_link = page.locator("a", has_text="Office furniture and equipment").first
        if furniture_link.count() > 0:
            furniture_link.click()
            page.wait_for_timeout(4000)
            soup = BeautifulSoup(page.content(), "html.parser")
            for a in soup.select('a[href*="lci="]'):
                title = a.get_text(" ", strip=True)
                parent_txt = a.find_parent(["tr", "div", "li"]).get_text(" ", strip=True) if a.find_parent(["tr", "div", "li"]) else title
                lower_txt = parent_txt.lower()
                if "on" not in lower_txt and not any(z in lower_txt for z in pickup_zones):
                    continue
                href = urljoin("https://gcsurplus.ca/", a.get("href", ""))
                lci = re.search(r"lci=([A-Za-z0-9]+)", href)
                items.append({
                    "id": f"gcsurplus:{lci.group(1) if lci else href}",
                    "source": "GCSurplus ON",
                    "title": title or "GCSurplus Office Furniture Lot",
                    "price": parse_price(parent_txt),
                    "location": "Ontario (Federal Surplus)",
                    "url": href,
                    "image": "",
                })
    except Exception as exc:
        print(f"[WARN] GCSurplus error: {exc}")
    return items


def evaluate_and_alert(monitor_key: str, cfg: dict, items: list[dict], seen: set, settings: dict) -> int:
    sent = 0
    max_alerts = settings.get("max_alerts_per_run", 15)
    use_vision = settings.get("enable_vision_filter", False)

    for item in items:
        if sent >= max_alerts:
            break
        if item["id"] in seen:
            continue

        title_l = item["title"].lower()
        if any(bad in title_l for bad in cfg.get("exclude_keywords", [])):
            continue

        is_brand = any(kw in title_l for kw in cfg.get("brand_keywords", []))
        is_sleeper = any(kw in title_l for kw in cfg.get("sleeper_keywords", []))
        if not (is_brand or is_sleeper):
            continue

        price = item["price"]
        limit = cfg["max_price"] if is_brand else cfg.get("sleeper_max_price", cfg["max_price"])
        if price is not None and price > limit:
            continue

        ai_note = ""
        if is_sleeper and not is_brand and use_vision:
            worth_it, ai_note = vision_screen(monitor_key, item["title"], item.get("image", ""))
            if not worth_it:
                seen.add(item["id"])
                continue

        price_str = f"${price:.0f} CAD" if price is not None else "Check Price"
        if item["source"] == "MaxSold" and price is not None:
            all_in = price * 1.18 * 1.13
            price_str += f" (~${all_in:.0f} all-in w/ fees+HST)"

        body = f"{item['title']}\nPrice: {price_str}\nSource: {item['source']} ({item['location']})"
        if ai_note:
            body += f"\nAI Note: {ai_note}"

        send_ntfy(
            title=f"[{cfg['label']}] {price_str} - {item['source']}",
            message=body,
            click_url=item["url"],
            image_url=item.get("image", ""),
            tag=cfg.get("ntfy_tag", "moneybag"),
        )
        seen.add(item["id"])
        sent += 1
    return sent


def main() -> None:
    with open("config.yaml", "r", encoding="utf-8") as f:
        full_cfg = yaml.safe_load(f)

    settings = full_cfg["settings"]
    pickup_zones = [z.lower() for z in settings.get("ontario_pickup_zones", [])]
    seen = load_seen()
    total_sent = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=HEADERS["User-Agent"])
        page = context.new_page()

        for key, mcfg in full_cfg["monitors"].items():
            found = []
            found.extend(scrape_kijiji(mcfg.get("kijiji_urls", [])))
            found.extend(scrape_hibid(page, mcfg.get("hibid_queries", [])))
            found.extend(scrape_maxsold(page, mcfg.get("maxsold_keywords", []), pickup_zones))
            if mcfg.get("check_gcsurplus"):
                found.extend(scrape_gcsurplus(page, pickup_zones))

            # Deduplicate within current run
            unique_found = list({item["id"]: item for item in found}.values())
            print(f"[INFO] {key}: scanned {len(unique_found)} unique listings")
            total_sent += evaluate_and_alert(key, mcfg, unique_found, seen, settings)

        browser.close()

    save_seen(seen)
    print(f"[DONE] Sent {total_sent} new alerts.")


if __name__ == "__main__":
    main()
