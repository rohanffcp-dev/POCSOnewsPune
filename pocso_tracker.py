import html
import io
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlparse

import feedparser
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from pypdf import PdfReader

# ==============================================================================
# CONFIGURATION
# ==============================================================================

# Paste your 6 Google Alerts RSS feed URLs here:
RSS_FEEDS = [
    "https://www.google.com/alerts/feeds/11037611264612859255/18316440959435166557",
"https://www.google.com/alerts/feeds/11037611264612859255/8231833005063069961",
"https://www.google.com/alerts/feeds/11037611264612859255/2453468832849799426",
"https://www.google.com/alerts/feeds/11037611264612859255/2453468832849800490",
"https://www.google.com/alerts/feeds/11037611264612859255/18112946137656450406",
"https://www.google.com/alerts/feeds/11037611264612859255/4797516944980355837",
]

MODEL_ID = "gemini-3.5-flash-lite"
SEEN_FILE = Path("seen_links.json")
MAX_SEEN_HISTORY = 2500
MAX_ARTICLE_CHARS = 10000
REQUEST_TIMEOUT = 15

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

# Optional: allow passing feeds via GitHub Secret/Env as newline-separated URLs
if not RSS_FEEDS and os.environ.get("RSS_FEEDS"):
    RSS_FEEDS = [
        u.strip() for u in os.environ["RSS_FEEDS"].splitlines() if u.strip()
    ]


# ==============================================================================
# STRUCTURED OUTPUT SCHEMA FOR GEMINI
# ==============================================================================

class AlertAnalysis(BaseModel):
    is_relevant: bool = Field(
        description=(
            "True ONLY if this is a genuine POCSO case/FIR in Pune/PCMC, "
            "a Pune/Bombay HC POCSO court order, or a major Indian national "
            "POCSO judgement/policy update (SC/HC/NALSA/NCPCR/Manodhairya). "
            "False for unrelated crime, non-Indian news, spam, or empty clickbait."
        )
    )
    category: Literal[
        "URGENT INTERVENTION - PMC/PCMC",
        "PUNE COURT JUDGEMENT",
        "INDIA MAJOR POCSO UPDATE",
        "IRRELEVANT",
    ] = Field(description="Exact alert category.")
    headline: str = Field(
        description=(
            "Short, factual English headline (max 15 words). Translate if source "
            "is in Marathi. NEVER include a minor's name or identifying details."
        )
    )
    police_station_or_area: str = Field(
        description=(
            "Specific police station, PMC/PCMC locality, or jurisdiction "
            "(e.g., 'Hadapsar Police Station, PMC', 'Wakad, PCMC', 'Pan-India')."
        )
    )
    incident_or_order_summary: str = Field(
        description=(
            "2 to 4 concise factual sentences summarizing the FIR, court order, "
            "or policy update. STRICTLY ANONYMIZE the child victim: NO minor's name, "
            "parent/guardian name, school name, or exact residential address."
        )
    )
    victim_support_action: str = Field(
        description=(
            "1 to 2 sentences on immediate next steps for a Pune POCSO case worker "
            "(e.g., verify FIR with police station, coordinate CWC/DCPU for Support "
            "Person & Manodhairya compensation, or note legal precedent)."
        )
    )
    court_or_authority: str = Field(
        description=(
            "Relevant authority (e.g., 'Pune City Police / CWC Pune', "
            "'Pimpri-Chinchwad Police', 'Special POCSO Court, Shivajinagar', "
            "'Bombay High Court', 'Supreme Court of India', 'NCPCR')."
        )
    )


SYSTEM_INSTRUCTION = """You are a legal and child-protection intelligence assistant for a certified POCSO Case Worker operating in Pune Municipal Corporation (PMC) and Pimpri-Chinchwad Municipal Corporation (PCMC), Maharashtra, India.

Your task is to filter news/legal updates and produce structured, strictly anonymized summaries for child protection intervention and legal tracking.

CLASSIFICATION RULES:
1. "URGENT INTERVENTION - PMC/PCMC": Newly reported POCSO FIRs, arrests, child sexual abuse cases, or CWC/DCPU emergencies anywhere in PMC (Pune City Police) or PCMC (Pimpri-Chinchwad Police) jurisdictions.
2. "PUNE COURT JUDGEMENT": Convictions, acquittals, sentencing, bail orders, or trial orders from Pune Special POCSO Courts (Shivajinagar/District Court) or Bombay High Court rulings directly affecting Pune/Maharashtra POCSO cases.
3. "INDIA MAJOR POCSO UPDATE": Landmark Supreme Court / High Court POCSO rulings, or policy/scheme updates from NALSA, NCPCR, Maharashtra WCD (Manodhairya scheme), Support Person guidelines, or juvenile/child protection laws.
4. "IRRELEVANT": Non-POCSO crimes, routine out-of-state FIRs with no landmark legal ruling, duplicate fluff, movie/TV news, or non-Indian news. Set is_relevant=false.

PRIVACY & LEGAL COMPLIANCE (POCSO ACT SECTION 23):
- NEVER output the minor victim's name, initials, parents' names, school name, exact address, or any detail that could identify the child.
- Refer to the victim strictly as "the minor" or "the child survivor" (with general age group only if mentioned, e.g., "a minor girl").
- If the source article is in Marathi, read it carefully and output the structured summary in clear English.
"""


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
    """Extract the real destination URL from Google Alerts redirect links."""
    parsed = urlparse(raw_url)
    if "google.com" in parsed.netloc and parsed.path == "/url":
        qs = parse_qs(parsed.query)
        if "url" in qs and qs["url"]:
            return qs["url"][0]
        if "q" in qs and qs["q"]:
            return qs["q"][0]
    return raw_url


def normalize_url(url: str) -> str:
    """Strip common tracking query parameters for reliable deduplication."""
    parsed = urlparse(url)
    clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
    return clean.lower()


def clean_html_text(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html or "", "html.parser")
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()


def fetch_article_text(url: str, fallback_summary: str) -> str:
    """Fetch full webpage or PDF text; fall back to RSS summary if blocked."""
    try:
        resp = requests.get(
            url, headers=HEADERS, timeout=REQUEST_TIMEOUT, allow_redirects=True
        )
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "").lower()

        # Handle PDF court orders / circulars
        if "application/pdf" in content_type or url.lower().endswith(".pdf"):
            reader = PdfReader(io.BytesIO(resp.content))
            pages_text = [page.extract_text() or "" for page in reader.pages[:10]]
            pdf_text = re.sub(r"\s+", " ", " ".join(pages_text)).strip()
            if len(pdf_text) > 150:
                return pdf_text[:MAX_ARTICLE_CHARS]

        # Handle HTML news articles
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside"]):
            tag.decompose()

        article = soup.find("article")
        container = article if article else soup
        paragraphs = [
            p.get_text(" ", strip=True)
            for p in container.find_all("p")
            if len(p.get_text(strip=True)) > 30
        ]
        extracted = re.sub(r"\s+", " ", "\n".join(paragraphs)).strip()
        if len(extracted) > 200:
            return extracted[:MAX_ARTICLE_CHARS]

    except Exception as exc:
        print(f"  [Fetch fallback] Could not extract full text ({exc})")

    return fallback_summary


def analyze_with_gemini(
    client: genai.Client, title: str, url: str, content: str
) -> AlertAnalysis | None:
    """Filter, categorize, and summarize using Gemini 3.5 Flash-Lite."""
    prompt = (
        f"Article Title: {title}\n"
        f"Source URL: {url}\n\n"
        f"Article Content:\n{content}\n"
    )
    try:
        response = client.models.generate_content(
            model=MODEL_ID,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                response_mime_type="application/json",
                response_schema=AlertAnalysis,
                temperature=0.1,
            ),
        )
        if not response.text:
            return None
        return AlertAnalysis.model_validate_json(response.text)
    except Exception as exc:
        print(f"  [Gemini error] {exc}")
        return None


def send_telegram_html(message_html: str) -> bool:
    """Send an HTML-formatted message to Telegram safely."""
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message_html[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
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


def format_alert_message(analysis: AlertAnalysis, source_url: str) -> str:
    icons = {
        "URGENT INTERVENTION - PMC/PCMC": "🚨",
        "PUNE COURT JUDGEMENT": "⚖️",
        "INDIA MAJOR POCSO UPDATE": "🇮🇳",
    }
    icon = icons.get(analysis.category, "📌")
    e = html.escape

    return (
        f"{icon} <b>[{e(analysis.category)}]</b>\n"
        f"<b>{e(analysis.headline)}</b>\n\n"
        f"<b>📍 Police Station / Area:</b> {e(analysis.police_station_or_area)}\n"
        f"<b>🏛️ Court / Authority:</b> {e(analysis.court_or_authority)}\n\n"
        f"<b>📝 Summary:</b>\n{e(analysis.incident_or_order_summary)}\n\n"
        f"<b>🤝 Victim Support / Action Needed:</b>\n{e(analysis.victim_support_action)}\n\n"
        f"🔗 <a href=\"{e(source_url, quote=True)}\">Read Source Article</a>"
    )


def format_manual_review_message(title: str, source_url: str) -> str:
    e = html.escape
    return (
        f"⚠️ <b>[MANUAL REVIEW NEEDED]</b>\n"
        f"<b>{e(title)}</b>\n\n"
        f"Automated AI summary was skipped (safety filter or temporary API error). "
        f"Please check the source directly to verify if urgent intervention is needed.\n\n"
        f"🔗 <a href=\"{e(source_url, quote=True)}\">Open Source Link</a>"
    )


# ==============================================================================
# MAIN PIPELINE
# ==============================================================================

def main() -> None:
    if not RSS_FEEDS:
        print("No RSS feeds configured. Add URLs to RSS_FEEDS in pocso_tracker.py.")
        return

    seen_list = load_seen_links()
    seen_set = set(seen_list)
    client = genai.Client(api_key=GEMINI_API_KEY)

    new_entries_processed = 0
    alerts_sent = 0

    print(f"Starting POCSO Tracker run at {datetime.now(timezone.utc).isoformat()}")

    for feed_url in RSS_FEEDS:
        print(f"\nChecking feed: {feed_url[:65]}...")
        feed = feedparser.parse(feed_url)

        for entry in feed.entries:
            raw_link = entry.get("link", "")
            if not raw_link:
                continue

            real_url = unwrap_google_alert_url(raw_link)
            norm_url = normalize_url(real_url)

            if norm_url in seen_set:
                continue

            title = clean_html_text(entry.get("title", "Untitled Alert"))
            rss_summary = clean_html_text(
                entry.get("summary", "") or entry.get("description", "")
            )

            print(f"Processing new item: {title[:80]}")
            article_text = fetch_article_text(real_url, rss_summary)
            analysis = analyze_with_gemini(client, title, real_url, article_text)

            # Mark as seen regardless of relevance so we never reprocess it
            seen_set.add(norm_url)
            seen_list.append(norm_url)
            new_entries_processed += 1

            if analysis is None:
                # Safety-filter or API fallback so urgent cases are never silently lost
                if send_telegram_html(format_manual_review_message(title, real_url)):
                    alerts_sent += 1
            elif analysis.is_relevant and analysis.category != "IRRELEVANT":
                msg = format_alert_message(analysis, real_url)
                if send_telegram_html(msg):
                    alerts_sent += 1
                    print(f"  -> Sent [{analysis.category}]")
            else:
                print("  -> Filtered out as irrelevant.")

            # Gentle pacing for Gemini free-tier rate limits
            time.sleep(3)

    save_seen_links(seen_list)
    client.close()
    print(
        f"\nRun complete. New items processed: {new_entries_processed} | "
        f"Telegram alerts sent: {alerts_sent}"
    )


if __name__ == "__main__":
    main()
