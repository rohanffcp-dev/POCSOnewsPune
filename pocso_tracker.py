import html
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import feedparser
import requests
from bs4 import BeautifulSoup

# ==============================================================================
# CONFIGURATION
# ==============================================================================

# Rename the labels on the left if you created the alerts in a different order
RSS_FEEDS = [
    ("PMC - English", "https://www.google.com/alerts/feeds/11037611264612859255/14764522260117039200"),
    ("PCMC - English", "https://www.google.com/alerts/feeds/11037611264612859255/470163005176306687"),
    ("Pune District - English", "https://www.google.com/alerts/feeds/11037611264612859255/13837447477344460221"),
    ("PMC/PCMC - Marathi", "https://www.google.com/alerts/feeds/11037611264612859255/2730887329528045325"),
    ("Pune District - Marathi", "https://www.google.com/alerts/feeds/11037611264612859255/470163005176305248"),
]

SEEN_FILE = Path("seen_links.json")
MAX_SEEN_HISTORY = 3000

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]


# ==============================================================================
# HELPERS
# ==============================================================================

def load_seen_links() -> list[str]:
    if not SEEN_FILE.exists():
        return []
    try:
        data = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_seen_links(seen_list: list[str]) -> None:
    trimmed = seen_list[-MAX_SEEN_HISTORY:]
    SEEN_FILE.write_text(
        json.dumps(trimmed, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def unwrap_google_alert_url(raw_url: str) -> str:
    """Extract the real news URL from Google Alerts redirect links."""
    parsed = urlparse(raw_url)
    if "google.com" in parsed.netloc and parsed.path == "/url":
        qs = parse_qs(parsed.query)
        if "url" in qs and qs["url"]:
            return qs["url"][0]
        if "q" in qs and qs["q"]:
            return qs["q"][0]
    return raw_url


def normalize_url(url: str) -> str:
    """Strip tracking query parameters for reliable deduplication."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/").lower()


def clean_text(raw_html: str) -> str:
    """Remove HTML tags (like <b>) from Google Alerts titles/snippets."""
    soup = BeautifulSoup(raw_html or "", "html.parser")
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()


def send_telegram_message(feed_label: str, title: str, snippet: str, url: str) -> bool:
    """Send raw news headline, snippet, and link to Telegram."""
    e = html.escape
    message = (
        f"📰 <b>[{e(feed_label)}]</b>\n"
        f"<b>{e(title)}</b>\n\n"
    )
    if snippet:
        message += f"{e(snippet)}\n\n"
    message += f"🔗 <a href=\"{e(url, quote=True)}\">Read Full News</a>"

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message[:4000],
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": False},
    }
    try:
        resp = requests.post(api_url, json=payload, timeout=15)
        if not resp.ok:
            print(f"  [Telegram error] {resp.status_code}: {resp.text}")
            return False
        return True
    except Exception as exc:
        print(f"  [Telegram exception] {exc}")
        return False


# ==============================================================================
# MAIN PIPELINE
# ==============================================================================

def main() -> None:
    seen_list = load_seen_links()
    seen_set = set(seen_list)
    alerts_sent = 0

    print(f"Starting hourly POCSO tracker at {datetime.now(timezone.utc).isoformat()}")

    for label, feed_url in RSS_FEEDS:
        print(f"Checking [{label}]...")
        feed = feedparser.parse(feed_url)

        for entry in feed.entries:
            raw_link = entry.get("link", "")
            if not raw_link:
                continue

            real_url = unwrap_google_alert_url(raw_link)
            norm_url = normalize_url(real_url)

            if norm_url in seen_set:
                continue

            title = clean_text(entry.get("title", "No Title"))
            snippet = clean_text(
                entry.get("summary", "") or entry.get("description", "")
            )

            if send_telegram_message(label, title, snippet, real_url):
                seen_set.add(norm_url)
                seen_list.append(norm_url)
                alerts_sent += 1
                print(f"  -> Sent: {title[:75]}")
                time.sleep(1)

    save_seen_links(seen_list)
    print(f"Done. Total new alerts sent: {alerts_sent}")


if __name__ == "__main__":
    main()
