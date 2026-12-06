"""
Free post-bac alert bot for Morocco — v3 (year-aware edition).

Features:
  * Scrapes multiple Moroccan post-bac sources (9rayti concoursa, bourses, evenements).
  * YEAR FILTER: only keeps items whose title mentions the current bac cohort
    (2026, 2027, or 2028). Old concours labelled "2024-2025" or earlier are dropped.
  * Verifies each new item with Groq's free LLM (llama-3.1-8b-instant) to filter
    out irrelevant content. Falls back to alerting anyway if Groq is unavailable.
  * Sends free push notifications via ntfy.sh (and optionally Telegram).
  * Sends a weekly "still alive, no new info" notification if nothing was found
    for 7 days, so you know the bot is still working.
  * Runs for free on GitHub Actions once a day at 9pm Morocco time.

Uses only Python stdlib — no pip install needed.
"""

import datetime as dt
import html as html_lib
import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

# ====================================================================
# CONFIG  (set these as GitHub Secrets — see README)
# ====================================================================

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

# Free Groq model — openai/gpt-oss-120b is more capable for classification
# Free tier: 30 RPM, 1000 RPD, 8K TPM, 200K TPD (more than enough for ~5-20 req/day)
# Alternative cheaper model: "llama-3.1-8b-instant" (14,400 RPD, less capable)
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

STATE_FILE = Path(__file__).parent / "state.json"

# Days without any new info before sending a "still alive" notification
NO_INFO_THRESHOLD_DAYS = 7

# ====================================================================
# YEAR FILTER — only alert on items relevant to the current bac cohort
# ====================================================================
# Moroccan sites label concours by the school year they are held in:
#   "Concours 2026-2027" = held during 2026-2027 school year (Sept 2026 - June 2027)
#                        → for admission in academic year 2027-2028
#   "Concours 2027-2028" = held during 2027-2028 school year (Sept 2027 - June 2028)
#                        → for admission in academic year 2028-2029
#
# ⚠️  READ THIS TO PICK THE RIGHT YEARS ⚠️
#
# If you are in TERMINALE right now (Dec 2026) and will take BAC in June 2027:
#   → You want TARGET_YEARS = 2026,2027,2028
#   → The concours you need to apply to NOW are labelled "2026-2027"
#     (they're held this school year, for admission in Sept 2027)
#   → Filtering them out means you'll miss every current concours
#
# If you are in PREMIÈRE right now (Dec 2026) and will take BAC in June 2028:
#   → You want TARGET_YEARS = 2027,2028,2029
#   → You want concours labelled "2027-2028" (held next school year)
#   → Current "2026-2027" items are not for you
#
# Default below is for a TERMINALE student. Change via the TARGET_YEARS
# env var (GitHub repo → Settings → Secrets and variables → Actions →
# Variables → add TARGET_YEARS = "2027,2028,2029").
TARGET_YEARS = set(
    int(y.strip())
    for y in os.environ.get("TARGET_YEARS", "2026,2027,2028").split(",")
    if y.strip().isdigit()
)
# Any year older than this is considered "past" and filtered out
MIN_RELEVANT_YEAR = min(TARGET_YEARS) if TARGET_YEARS else 2026

# ====================================================================
# SOURCES — each entry: (source_name, url, link_pattern, description)
# link_pattern is a regex that captures (slug, raw_html) for each item
# ====================================================================

SOURCES = [
    {
        "name": "9rayti-concours",
        "url": "https://www.9rayti.com/concoursa",
        "pattern": r'<a[^>]+href="(/concoursa/[a-z0-9-]+)"[^>]*>(.*?)</a>',
        "kind": "concours",
    },
    {
        "name": "9rayti-concours-p2",
        "url": "https://www.9rayti.com/concoursa?page=2",
        "pattern": r'<a[^>]+href="(/concoursa/[a-z0-9-]+)"[^>]*>(.*?)</a>',
        "kind": "concours",
    },
    {
        "name": "9rayti-bourses",
        "url": "https://www.9rayti.com/bourses",
        "pattern": r'<a[^>]+href="(/bourse/[a-z0-9-]+)"[^>]*>(.*?)</a>',
        "kind": "bourse",
    },
    {
        "name": "9rayti-evenements",
        "url": "https://www.9rayti.com/evenements",
        "pattern": r'<a[^>]+href="(/article/[a-z0-9-]+)"[^>]*>(.*?)</a>',
        "kind": "evenement",
    },
]


# ====================================================================
# NETWORK HELPERS
# ====================================================================

def fetch(url, timeout=30):
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (postbac-alert-bot-v2)"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def post_json(url, payload, headers=None, timeout=30):
    data = json.dumps(payload).encode("utf-8")
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, method="POST", headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="ignore"))


# ====================================================================
# SCRAPER
# ====================================================================

def extract_items(source, html_text):
    """Extract unique (slug, title) pairs from a source page."""
    items = {}
    for href, raw_text in re.findall(source["pattern"], html_text, re.DOTALL):
        text = re.sub(r"<[^>]+>", "", raw_text)
        text = html_lib.unescape(text)
        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"\s*(Lire l'article|اقرأ المقال)\s*$", "", text)
        if text and len(text) > 10:
            # Keep the longer (more descriptive) version of each slug
            if href not in items or len(text) > len(items[href]):
                items[href] = text
    return items


# ====================================================================
# YEAR FILTER
# ====================================================================

def extract_years(text):
    """
    Pull all 4-digit years (20XX) from text.
    Returns a set of integers, e.g. {2026, 2027}.
    """
    return set(int(m) for m in re.findall(r"\b(20\d{2})\b", text))


def extract_year_ranges(text):
    """
    Find year ranges like "2025-2026", "2025/2026", "2025 2026".
    Returns a list of (start_year, end_year) tuples (integers).
    Handles Arabic right-to-left ordering by taking the min as start.
    """
    ranges = []
    # Match YYYY-YYYY, YYYY/YYYY, YYYY YYYY (with optional spaces around separator)
    for m in re.findall(r"\b(20\d{2})\s*[-/]\s*(20\d{2})\b", text):
        y1, y2 = int(m[0]), int(m[1])
        # Handle RTL Arabic where "2027-2026" actually means "2026-2027"
        start, end = min(y1, y2), max(y1, y2)
        ranges.append((start, end))
    return ranges


def is_relevant_year(title):
    """
    Decide if a title is for the current bac cohort.

    Logic (stricter v4 — only keep items whose year range STARTS in TARGET_YEARS):
      1. Find year ranges like "2026-2027", "2027/2028", "2027-2026" (Arabic RTL).
         A range is relevant if its START year (smaller one) is in TARGET_YEARS.
         So with TARGET_YEARS={2027,2028,2029}:
           - "2027-2028" → start=2027 → RELEVANT
           - "2026-2027" → start=2026 → NOT relevant (filtered out)
      2. If title has any year range AND none start in TARGET_YEARS → DROP,
         even if it also mentions a current standalone year.
      3. If no ranges, check standalone years against TARGET_YEARS.
      4. If no ranges and no standalone years → keep (let Groq decide).
      5. If only standalone years not in TARGET_YEARS → drop.
    """
    ranges = extract_year_ranges(title)

    if ranges:
        # If any range starts in TARGET_YEARS, keep
        for start, _end in ranges:
            if start in TARGET_YEARS:
                return True
        # All ranges start outside TARGET_YEARS — drop
        return False

    # No ranges — check standalone years
    standalone_years = extract_years(title)
    if not standalone_years:
        return True  # no year mentioned, keep (let Groq decide)

    if standalone_years & TARGET_YEARS:
        return True

    return False


# ====================================================================
# GROQ AI VERIFICATION
# ====================================================================

GROQ_SYSTEM_PROMPT = """You are a filter for a Moroccan post-bac alert bot.
You receive a TITLE (in Arabic, French, or both) of an article from a Moroccan
education website (9rayti.com).

Decide if this title is about any of these topics for MOROCCAN students:
  (a) A post-bac school/university inscription opening
  (b) A concours (competitive entrance exam) for Moroccan higher education
      (e.g. ENSA, ENCG, ISCAE, CPGE, FST, EST, FMP, FMD, ENS, medical schools)
  (c) A scholarship (bourse) for Moroccan students
  (d) An open house / orientation day (journée portes ouvertes) at a Moroccan
      school or university

IMPORTANT — year relevance:
  The user is a TERMINALE student in the 2026-2027 school year, will take the
  BAC in June 2027, and is applying to start university in September 2027
  (academic year 2027-2028). Moroccan sites label concours by the school year
  they are held in, so:
    - "Concours 2026-2027" = held during this school year = RELEVANT
    - "Concours 2027-2028" = for next admission cycle = RELEVANT
    - "Concours 2025-2026" or older = PAST, NOT relevant
    - "Résultats 2026" of a concours = current year, RELEVANT
  Answer relevant=false if the title is clearly about an OLD/past concours
  (e.g. 2024-2025, 2023-2024, or results from a previous year).

Reply with valid JSON ONLY, no markdown, no explanation:
  {"relevant": true, "reason": "short reason in English"}
  {"relevant": false, "reason": "short reason in English"}

Be permissive: if uncertain, answer true. Only answer false for clearly
unrelated content (e.g. sports news, celebrity gossip, primary school news,
articles about foreign countries only, or clearly past-year concours)."""


def verify_with_groq(items):
    """
    Send a batch of titles to Groq for verification.
    Returns dict {slug: {"relevant": bool, "reason": str}}.
    If Groq fails entirely, returns {} and caller should alert on all items.
    """
    if not GROQ_API_KEY:
        print("[groq] No GROQ_API_KEY — skipping AI verification, alerting on all items.")
        return None

    if not items:
        return {}

    # Build a numbered list of titles for the AI
    slugs = list(items.keys())
    titles = [items[s] for s in slugs]
    numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(titles))

    user_msg = (
        f"Classify each of these {len(titles)} Moroccan article titles. "
        f"Reply with a JSON object: {{\"results\": [{{\"id\": 1, \"relevant\": true, \"reason\": \"...\"}}, ...]}}.\n\n"
        f"TITLES:\n{numbered}"
    )

    try:
        resp = post_json(
            GROQ_URL,
            {
                "model": GROQ_MODEL,
                "messages": [
                    {"role": "system", "content": GROQ_SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
                "temperature": 0.0,
                "max_tokens": 1500,
                # gpt-oss-120b supports structured outputs — force JSON mode
                "response_format": {"type": "json_object"},
            },
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=45,
        )
        content = resp["choices"][0]["message"]["content"].strip()
        # Strip markdown fences if present
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.MULTILINE).strip()
        parsed = json.loads(content)
        results_list = parsed.get("results", parsed) if isinstance(parsed, dict) else parsed

        out = {}
        for entry in results_list:
            idx = entry.get("id") - 1
            if 0 <= idx < len(slugs):
                out[slugs[idx]] = {
                    "relevant": bool(entry.get("relevant", True)),
                    "reason": entry.get("reason", "")[:200],
                }
        print(f"[groq] verified {len(out)}/{len(slugs)} items using {GROQ_MODEL}")
        return out
    except Exception as e:
        print(f"[groq] verification failed ({e}); alerting on all items as fallback.")
        return None


# ====================================================================
# STATE MANAGEMENT
# ====================================================================

def load_state():
    """Load state, migrating from old format if needed."""
    default = {
        "seen": [],
        "last_alert_date": None,
        "last_no_info_alert_date": None,
    }
    if not STATE_FILE.exists():
        return default
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        # Migrate old format (just a list of slugs)
        if isinstance(data, list):
            return {**default, "seen": data}
        return {**default, **data}
    except Exception:
        return default


def save_state(state):
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ====================================================================
# NOTIFICATIONS
# ====================================================================

# When more than this many items are new in one run, send a single summary
# notification instead of one-per-item (to avoid spamming the user).
MAX_INDIVIDUAL_NOTIFICATIONS = 5

# Emoji + label per kind
KIND_META = {
    "concours":   {"emoji": "🏆", "label": "Concours",   "tag": "trophy"},
    "bourse":     {"emoji": "💰", "label": "Bourse",     "tag": "moneybag"},
    "evenement":  {"emoji": "📅", "label": "Événement",  "tag": "calendar"},
}


def send_ntfy(title, body, priority="high", tags="tada,morocco", click_url=None):
    """Send a push notification via ntfy.sh. If click_url is set, tapping the
    notification on the phone opens that URL."""
    if not NTFY_TOPIC:
        print("[ntfy] NTFY_TOPIC not set — skipping (fine for local test).")
        return False
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    headers = {
        "Title": title.encode("utf-8"),
        "Priority": priority,
        "Tags": tags,
    }
    if click_url:
        headers["Click"] = click_url
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        urllib.request.urlopen(req, timeout=15)
        return True
    except Exception as e:
        print(f"[ntfy] failed: {e}")
        return False


def send_telegram(title, body):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        post_json(
            url,
            {
                "chat_id": TELEGRAM_CHAT_ID,
                "text": f"*{title}*\n\n{body}",
                "parse_mode": "Markdown",
            },
            timeout=15,
        )
        print(f"[telegram] sent -> {title}")
    except Exception as e:
        print(f"[telegram] failed: {e}")


def notify(title, body, priority="high", tags="tada,morocco", click_url=None):
    """Send a notification through all configured channels."""
    ok = send_ntfy(title, body, priority=priority, tags=tags, click_url=click_url)
    send_telegram(title, body)
    return ok


def notify_item(item, ai_reason=None):
    """Send a single nice notification for one item.

    Format:
      Title:  🏆 Concours: <short title>
      Body:   <full title>
              🔗 https://...
              🤖 AI: <reason>
      Tap action: opens the article URL
    """
    kind = item.get("kind", "info")
    meta = KIND_META.get(kind, {"emoji": "ℹ️", "label": "Info", "tag": "information_source"})
    emoji = meta["emoji"]
    label = meta["label"]

    # Short title for the notification title bar (truncate at ~80 chars)
    short_title = item["title"][:80]
    if len(item["title"]) > 80:
        short_title = short_title.rstrip() + "…"

    title = f"{emoji} {label}: {short_title}"

    # Build body
    body_lines = [item["title"]]
    if ai_reason:
        body_lines.append("")
        body_lines.append(f"🤖 AI: {ai_reason}")
    body = "\n".join(body_lines)

    tags = f"{meta['tag']},morocco"
    ok = notify(title, body, priority="high", tags=tags, click_url=item["url"])
    if ok:
        print(f"[ntfy] sent: {title[:70]}")
    return ok


def notify_summary(items, ai_used):
    """Send a single summary notification when there are too many new items
    to send individually. Used for the first run / bulk discovery."""
    n = len(items)
    title = f"📊 {n} nouveaux post-bac détectés"
    body_lines = [
        f"{n} nouveaux éléments trouvés dans cette exécution.",
        f"Pour éviter le spam, seuls les {MAX_INDIVIDUAL_NOTIFICATIONS} premiers sont listés ici.",
        f"Les prochaines exécutions enverront une notification par élément (avec lien cliquable).",
        "",
    ]
    if ai_used:
        body_lines.append("🤖 Vérification IA: activée")
    else:
        body_lines.append("⚠️ Vérification IA: désactivée (configurez GROQ_API_KEY)")
    body_lines.append("")
    body_lines.append("── Premiers éléments ──")
    for item in items[:MAX_INDIVIDUAL_NOTIFICATIONS]:
        meta = KIND_META.get(item["kind"], {"emoji": "ℹ️"})
        body_lines.append(f"{meta['emoji']} {item['title'][:90]}")
    if n > MAX_INDIVIDUAL_NOTIFICATIONS:
        body_lines.append(f"… et {n - MAX_INDIVIDUAL_NOTIFICATIONS} autres")
    body = "\n".join(body_lines)
    ok = notify(title, body, priority="default", tags="bar_chart,morocco")
    if ok:
        print(f"[ntfy] sent summary: {title}")
    return ok


# ====================================================================
# MAIN
# ====================================================================

def today_iso():
    return dt.date.today().isoformat()


def days_since(iso_date):
    if not iso_date:
        return None
    try:
        return (dt.date.today() - dt.date.fromisoformat(iso_date)).days
    except Exception:
        return None


def main():
    state = load_state()
    seen = set(state.get("seen", []))
    all_new = {}  # slug -> {title, source, kind}

    print(f"=== Post-bac alert run — {dt.datetime.now()} ===")
    print(f"State: {len(seen)} items already tracked")
    print(f"Target years: {sorted(TARGET_YEARS)} (filtering out anything before {MIN_RELEVANT_YEAR})")

    # 1. Scrape all sources
    for source in SOURCES:
        try:
            html_text = fetch(source["url"])
            items = extract_items(source, html_text)
            print(f"[{source['name']}] {len(items)} entries found")
            for slug, title in items.items():
                if slug not in seen:
                    # Year filter — drop items clearly about past years
                    if not is_relevant_year(title):
                        print(f"  [year SKIP] {title[:70]} (not in {sorted(TARGET_YEARS)})")
                        seen.add(slug)  # mark as seen so we don't re-check
                        continue
                    all_new[slug] = {
                        "title": title,
                        "source": source["name"],
                        "kind": source["kind"],
                        "url": f"https://www.9rayti.com{slug}",
                    }
                    seen.add(slug)
        except Exception as e:
            print(f"[{source['name']}] fetch FAILED: {e}")

    # 2. Verify new items with Groq (if available)
    ai_used = False
    if all_new:
        titles_for_ai = {s: all_new[s]["title"] for s in all_new}
        verifications = verify_with_groq(titles_for_ai)

        if verifications is not None:
            ai_used = True
            # Filter — keep only items Groq marked as relevant
            filtered = {}
            for slug, info in all_new.items():
                v = verifications.get(slug, {"relevant": True, "reason": "unverified"})
                if v["relevant"]:
                    info["ai_reason"] = v["reason"]
                    verdict = "✓" if v["reason"] != "unverified" else "?"
                    print(f"  [AI {verdict}] {info['title'][:60]} — {v['reason'][:50]}")
                    filtered[slug] = info
                else:
                    print(f"  [AI ✗ FILTERED] {info['title'][:60]} — {v['reason'][:50]}")
            all_new = filtered
        else:
            print("[groq] AI verification skipped — alerting on all year-filtered items")

    # 3. Send alerts for new items
    alert_sent = False
    if all_new:
        n = len(all_new)
        print(f"\n>>> {n} NEW relevant item(s) found — sending alert(s)")
        print(f">>> AI verification: {'ENABLED' if ai_used else 'DISABLED (no GROQ_API_KEY)'}")

        if n > MAX_INDIVIDUAL_NOTIFICATIONS:
            # Too many new items — send a single summary notification
            print(f">>> {n} > {MAX_INDIVIDUAL_NOTIFICATIONS} — sending summary notification")
            alert_sent = notify_summary(list(all_new.values()), ai_used=ai_used)
        else:
            # Send one nice notification per item
            for i, (slug, info) in enumerate(all_new.items()):
                print(f"  [{i+1}/{n}] notifying: {info['title'][:60]}")
                notify_item(info, ai_reason=info.get("ai_reason"))
                if i < n - 1:
                    time.sleep(1.5)  # small delay so notifications don't all arrive at once
            alert_sent = True

        if alert_sent:
            state["last_alert_date"] = today_iso()
    else:
        print("\n>>> No new relevant items found this run.")

    # 4. Weekly "still alive" notification
    days_since_last_alert = days_since(state.get("last_alert_date"))
    days_since_last_no_info = days_since(state.get("last_no_info_alert_date"))

    if (
        days_since_last_alert is not None
        and days_since_last_alert >= NO_INFO_THRESHOLD_DAYS
        and (days_since_last_no_info is None or days_since_last_no_info >= NO_INFO_THRESHOLD_DAYS)
    ):
        print(f"\n>>> No alerts for {days_since_last_alert} days — sending 'still alive' notification")
        title = "✅ Bot toujours actif — aucune nouvelle cette semaine"
        body = (
            f"Le bot post-bac fonctionne toujours.\n\n"
            f"Aucun nouveau concours / inscription / bourse détecté depuis "
            f"{days_since_last_alert} jours.\n\n"
            f"Dernière alerte: {state.get('last_alert_date', 'jamais')}\n"
            f"Total éléments suivis: {len(seen)}\n\n"
            f"Si vous pensez qu'il y a un problème, lancez le diagnostic local."
        )
        if notify(title, body, priority="low", tags="heartbeat,green_circle"):
            state["last_no_info_alert_date"] = today_iso()

    # 5. Save state
    state["seen"] = sorted(seen)
    save_state(state)
    print(f"\nState saved: {len(seen)} items tracked")
    print("=== Run complete ===")


if __name__ == "__main__":
    main()
