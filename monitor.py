#!/usr/bin/env python3
"""
Pulse Monitor — Reddit monitoring tool for feature flags, experimentation,
and competitor conversations.

Built for Amplitude's Sr. PMM to track relevant Reddit discussions.
"""

import argparse
import datetime
import json
import logging
import os
import re
import sqlite3
import sys
import time
from typing import Optional

import requests

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("pulse_monitor")

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DB_PATH = os.path.join(BASE_DIR, "seen.db")

# ---------------------------------------------------------------------------
# Reddit constants
# ---------------------------------------------------------------------------
REDDIT_BASE = "https://old.reddit.com"
USER_AGENT = "PulseMonitor/1.0 (Amplitude PMM Reddit Tracker)"
REQUEST_DELAY = 3  # seconds between Reddit API calls
MAX_POST_AGE_DAYS = 90  # ignore posts older than 3 months


# ===========================================================================
# Config helpers
# ===========================================================================

def load_config() -> dict:
    """Load config.json and return its contents."""
    if not os.path.exists(CONFIG_PATH):
        log.error("config.json not found at %s", CONFIG_PATH)
        sys.exit(1)
    with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_config(cfg: dict) -> None:
    """Write config dict back to config.json."""
    with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


# ===========================================================================
# SQLite deduplication database
# ===========================================================================

def get_db() -> sqlite3.Connection:
    """Open (or create) the seen-items database and return a connection."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_items (
            item_id    TEXT PRIMARY KEY,
            first_seen TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def is_seen(conn: sqlite3.Connection, item_id: str) -> bool:
    """Return True if item_id is already in the database."""
    row = conn.execute(
        "SELECT 1 FROM seen_items WHERE item_id = ?", (item_id,)
    ).fetchone()
    return row is not None


def mark_seen(conn: sqlite3.Connection, item_id: str) -> None:
    """Insert item_id into the database with the current timestamp."""
    now = datetime.datetime.utcnow().isoformat()
    conn.execute(
        "INSERT OR IGNORE INTO seen_items (item_id, first_seen) VALUES (?, ?)",
        (item_id, now),
    )
    conn.commit()


def cleanup_old_entries(conn: sqlite3.Connection, days: int = 30) -> int:
    """Delete entries older than *days* days. Return count of deleted rows."""
    cutoff = (
        datetime.datetime.utcnow() - datetime.timedelta(days=days)
    ).isoformat()
    cur = conn.execute("DELETE FROM seen_items WHERE first_seen < ?", (cutoff,))
    conn.commit()
    return cur.rowcount


# ===========================================================================
# Reddit fetching
# ===========================================================================

def reddit_get(url: str, session: requests.Session, max_retries: int = 3) -> Optional[dict]:
    """Perform a GET against Reddit's JSON API with exponential backoff."""
    for attempt in range(max_retries):
        try:
            resp = session.get(url, timeout=30)
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", 15)) + (attempt * 10)
                log.warning("Rate-limited (attempt %d). Sleeping %d s ...", attempt + 1, wait)
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            if attempt < max_retries - 1:
                wait = 10 * (attempt + 1)
                log.warning("Request failed (attempt %d), retrying in %d s: %s", attempt + 1, wait, exc)
                time.sleep(wait)
            else:
                log.error("Request failed after %d attempts for %s: %s", max_retries, url, exc)
                return None
    return None


def fetch_subreddit_posts(subreddit: str, session: requests.Session) -> list[dict]:
    """Fetch the newest 100 posts from a subreddit. Returns raw post dicts."""
    url = f"{REDDIT_BASE}/r/{subreddit}/new.json?limit=100"
    data = reddit_get(url, session)
    if not data:
        return []
    children = data.get("data", {}).get("children", [])
    return [child["data"] for child in children if child.get("data")]


def fetch_post_comments(
    subreddit: str, post_id: str, session: requests.Session
) -> list[dict]:
    """Fetch all top-level + nested comments for a post. Returns flat list."""
    url = f"{REDDIT_BASE}/r/{subreddit}/comments/{post_id}.json"
    data = reddit_get(url, session)
    if not data or not isinstance(data, list) or len(data) < 2:
        return []

    comments: list[dict] = []
    _flatten_comments(data[1].get("data", {}).get("children", []), comments)
    return comments


def _flatten_comments(children: list, out: list[dict]) -> None:
    """Recursively flatten the Reddit comment tree into *out*."""
    for child in children:
        if child.get("kind") != "t1":
            continue
        cdata = child.get("data", {})
        out.append(cdata)
        replies = cdata.get("replies")
        if isinstance(replies, dict):
            _flatten_comments(
                replies.get("data", {}).get("children", []), out
            )


# ===========================================================================
# Keyword matching
# ===========================================================================

def compile_patterns(keywords: list[str]) -> list[tuple[str, re.Pattern]]:
    """Compile case-insensitive regex patterns for each keyword.

    Uses a simple substring match (escaped for regex safety) so that
    'feature flag' matches 'feature flags', 'feature flagging', etc.
    """
    patterns = []
    for kw in keywords:
        escaped = re.escape(kw)
        patterns.append((kw, re.compile(escaped, re.IGNORECASE)))
    return patterns


def find_matches(text: str, patterns: list[tuple[str, re.Pattern]]) -> list[str]:
    """Return the list of keyword strings that appear in *text*."""
    if not text:
        return []
    return [kw for kw, pat in patterns if pat.search(text)]


# ===========================================================================
# Relevance scoring (co-occurrence)
# ===========================================================================

# Competitor names get a big boost — if someone mentions a competitor,
# it's almost always a relevant conversation.
COMPETITOR_KEYWORDS = {
    "launchdarkly", "statsig", "split.io", "optimizely", "flagsmith",
    "unleash", "eppo", "devcycle", "harness", "configcat", "kameleoon",
    "datadog feature flag",
}

# Signal words that indicate a tool-buying, evaluating, or comparing context.
SIGNAL_WORDS = {
    # Evaluating
    "recommend", "recommendation", "suggest", "suggestion", "alternative",
    "looking for", "searching for", "evaluate", "evaluation", "anyone use",
    "what do you use", "which tool", "which platform", "best tool",
    # Comparing
    "vs", "versus", "compared to", "comparison", "migrate", "migrating",
    "switch", "switching from", "moved from", "moving from", "replaced",
    # Buying / pricing
    "pricing", "cost", "free tier", "enterprise", "self-hosted", "open source",
    "self hosted", "open-source",
    # Pain / sentiment
    "frustrated", "hate", "love", "ditched", "dropped", "better than",
    "worse than", "rugpull", "rug pull", "breaking change",
}

# Product-category phrases in the TITLE signal a tool-buying conversation
PRODUCT_CATEGORY_TITLE_PHRASES = {
    "feature flag", "feature flags", "feature toggle", "feature management",
    "experimentation tool", "experimentation platform", "a/b test",
    "a/b testing", "ab testing", "feature experiment",
}

# Priority subreddits get a +1 boost — these are where our ICP hangs out
PRIORITY_SUBREDDITS = {"productmanagement"}

# Noise filter — posts/comments matching these patterns are discarded
NOISE_PATTERNS = [
    re.compile(r"\[hiring\]", re.IGNORECASE),
    re.compile(r"\[for hire\]", re.IGNORECASE),
    re.compile(r"\bwe.re hiring\b", re.IGNORECASE),
    re.compile(r"\bjob posting\b", re.IGNORECASE),
    re.compile(r"\bremote job\b", re.IGNORECASE),
    re.compile(r"\[F\]"),  # fiction tag (e.g. r/40kLore)
    re.compile(r"\[WP\]"),  # writing prompts
]

NOISE_SUBREDDITS = {
    "webdevjobs", "webdeveloperjobs", "forhire", "jobhuntify",
    "remotejobs", "cscareerquestions", "40klore", "writingprompts",
}

# Minimum score to include in digest
SCORE_HIGH = 4    # 🔴 HIGH priority
SCORE_MEDIUM = 2  # 🟡 MEDIUM priority
# Below SCORE_MEDIUM = filtered out


def is_noise(subreddit: str, title: str) -> bool:
    """Return True if the post should be filtered as noise."""
    if subreddit.lower() in NOISE_SUBREDDITS:
        return True
    for pat in NOISE_PATTERNS:
        if pat.search(title):
            return True
    return False


def score_relevance(match: dict, comment_keyword_hits: int = 0) -> tuple[int, list[str]]:
    """Score a match for relevance. Returns (score, list_of_reasons).

    Scoring:
        +5  Amplitude mentioned alongside a competitor (head-to-head)
        +3  Competitor name matched
        +3  3+ comments in this thread matched keywords (hot conversation)
        +2  Product-category phrase in title (e.g. "experimentation tool")
        +2  2+ keywords matched in same item
        +2  Keyword + signal word co-occur
        +1  Signal word in post title (not just body/comment)
        +1  1-2 comments in this thread matched keywords
        +1  Post has 10+ upvotes
        +1  Post has 20+ comments
    """
    score = 0
    reasons: list[str] = []

    matched_kws = [kw.lower() for kw in match.get("matched_keywords", [])]
    title = match.get("title", "").lower()
    snippet = match.get("snippet", "").lower()
    full_text = f"{title} {snippet}"

    # +5 — Amplitude mentioned alongside a competitor (head-to-head comparison)
    has_amplitude = "amplitude" in full_text
    matched_competitors = [kw for kw in matched_kws if kw in COMPETITOR_KEYWORDS]
    if has_amplitude and matched_competitors:
        score += 5
        reasons.append(f"🚨 Amplitude vs {matched_competitors[0]} (head-to-head)")

    # +3 — Competitor name matched
    elif matched_competitors:
        score += 3
        reasons.append(f"competitor: {matched_competitors[0]}")

    # +3 or +1 — Comment keyword density (hot conversation signal)
    if comment_keyword_hits >= 3:
        score += 3
        reasons.append(f"{comment_keyword_hits} comments mention keywords (hot thread)")
    elif comment_keyword_hits >= 1:
        score += 1
        reasons.append(f"{comment_keyword_hits} comment(s) mention keywords")

    # +2 — Product-category phrase in title (inherently a tool discussion)
    for phrase in PRODUCT_CATEGORY_TITLE_PHRASES:
        if phrase in title:
            score += 2
            reasons.append(f"product category in title: \"{phrase}\"")
            break  # only count once

    # +2 — Multiple keywords matched
    if len(matched_kws) >= 2:
        score += 2
        reasons.append(f"{len(matched_kws)} keywords matched")

    # +2 — Keyword + signal word co-occur
    found_signals = [sw for sw in SIGNAL_WORDS if sw in full_text]
    if matched_kws and found_signals:
        score += 2
        reasons.append(f"signals: {', '.join(found_signals[:3])}")

    # +1 — Signal word specifically in the title
    title_signals = [sw for sw in SIGNAL_WORDS if sw in title]
    if title_signals:
        score += 1
        reasons.append("signal in title")

    # +1 — Priority subreddit (where our ICP hangs out)
    subreddit = match.get("subreddit", "").lower()
    if subreddit in PRIORITY_SUBREDDITS:
        score += 1
        reasons.append(f"priority sub: r/{match.get('subreddit', '')}")

    # +1 — 10+ upvotes
    if match.get("score", 0) >= 10:
        score += 1
        reasons.append(f"▲{match['score']} upvotes")

    # +1 — 20+ comments (high engagement)
    if match.get("num_comments", 0) >= 20:
        score += 1
        reasons.append(f"{match['num_comments']} comments")

    return score, reasons


def relevance_label(score: int) -> str:
    """Return a human-readable label for a relevance score."""
    if score >= SCORE_HIGH:
        return "🔴 HIGH"
    elif score >= SCORE_MEDIUM:
        return "🟡 MED"
    else:
        return "⚪ LOW"


# ===========================================================================
# Core monitor logic
# ===========================================================================

def run_monitor(send_email: bool = True, test_mode: bool = False) -> list[dict]:
    """Main monitoring loop: fetch, match, deduplicate, email.

    Args:
        send_email: Whether to send the digest email.
        test_mode:  If True, only scan the first subreddit and skip email.

    Returns:
        List of match dicts.
    """
    cfg = load_config()
    keywords = cfg.get("keywords", [])
    subreddits = cfg.get("subreddits", [])

    if not keywords:
        log.warning("No keywords configured. Nothing to monitor.")
        return []
    if not subreddits:
        log.warning("No subreddits configured. Nothing to monitor.")
        return []

    if test_mode:
        subreddits = subreddits[:1]
        log.info("TEST MODE — scanning only r/%s (max 10 posts)", subreddits[0])

    patterns = compile_patterns(keywords)
    conn = get_db()
    cleaned = cleanup_old_entries(conn)
    if cleaned:
        log.info("Cleaned up %d stale DB entries (>30 days).", cleaned)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    all_matches: list[dict] = []

    for idx, sub in enumerate(subreddits):
        log.info("[%d/%d] Scanning r/%s ...", idx + 1, len(subreddits), sub)

        # --- Fetch posts ------------------------------------------------
        posts = fetch_subreddit_posts(sub, session)
        if test_mode:
            posts = posts[:10]
        log.info("  Fetched %d posts from r/%s", len(posts), sub)
        time.sleep(REQUEST_DELAY)

        cutoff_ts = time.time() - (MAX_POST_AGE_DAYS * 86400)

        for post in posts:
            # Skip posts older than 3 months
            created_utc = post.get("created_utc", 0)
            if created_utc < cutoff_ts:
                continue

            post_id = post.get("id", "")
            post_fullname = post.get("name", f"t3_{post_id}")
            title = post.get("title", "")

            # Skip noise (job posts, fiction, etc.)
            if is_noise(sub, title):
                continue

            selftext = post.get("selftext", "")
            post_text = f"{title} {selftext}"

            post_url = post.get("url", "")
            permalink = post.get("permalink", "")
            if permalink:
                post_url = f"https://www.reddit.com{permalink}"

            score = post.get("score", 0)
            num_comments = post.get("num_comments", 0)

            # Match on post text
            matched_kws = find_matches(post_text, patterns)

            # Determine if we should fetch comments for this post.
            # Only fetch if: post matched a keyword, OR title contains
            # a signal/product-category word (likely relevant discussion).
            title_lower = title.lower()
            has_signal_in_title = any(sw in title_lower for sw in SIGNAL_WORDS)
            has_category_in_title = any(p in title_lower for p in PRODUCT_CATEGORY_TITLE_PHRASES)
            should_fetch_comments = bool(matched_kws) or has_signal_in_title or has_category_in_title

            # --- Fetch comments and track keyword hits per thread ------
            comment_keyword_hits = 0
            comment_matches_for_post: list[dict] = []

            if num_comments > 0 and should_fetch_comments:
                comments = fetch_post_comments(sub, post_id, session)
                time.sleep(REQUEST_DELAY)

                for comment in comments:
                    comment_fullname = comment.get("name", "")
                    if not comment_fullname:
                        continue
                    if is_seen(conn, comment_fullname):
                        continue

                    body = comment.get("body", "")
                    c_matched = find_matches(body, patterns)
                    if c_matched:
                        comment_keyword_hits += 1
                        comment_matches_for_post.append(
                            {
                                "type": "comment",
                                "subreddit": sub,
                                "title": title,
                                "url": post_url,
                                "score": comment.get("score", 0),
                                "num_comments": num_comments,
                                "matched_keywords": c_matched,
                                "snippet": body[:300],
                                "item_id": comment_fullname,
                            }
                        )
                        mark_seen(conn, comment_fullname)

            # --- Record post-level match (with comment density) --------
            if matched_kws and not is_seen(conn, post_fullname):
                all_matches.append(
                    {
                        "type": "post",
                        "subreddit": sub,
                        "title": title,
                        "url": post_url,
                        "score": score,
                        "num_comments": num_comments,
                        "matched_keywords": matched_kws,
                        "snippet": selftext[:300] if selftext else "",
                        "item_id": post_fullname,
                        "_comment_keyword_hits": comment_keyword_hits,
                    }
                )
                mark_seen(conn, post_fullname)

            # --- If post itself didn't match but comments are hot, -----
            #     create a "thread" match so we don't miss it.
            elif not matched_kws and comment_keyword_hits >= 2:
                # Collect all unique keywords from comments
                thread_kws = list({
                    kw for cm in comment_matches_for_post
                    for kw in cm["matched_keywords"]
                })
                # Pick the best comment snippet
                best_snippet = max(
                    comment_matches_for_post,
                    key=lambda c: c.get("score", 0),
                )["snippet"] if comment_matches_for_post else ""

                if not is_seen(conn, f"thread_{post_fullname}"):
                    all_matches.append(
                        {
                            "type": "thread",
                            "subreddit": sub,
                            "title": title,
                            "url": post_url,
                            "score": score,
                            "num_comments": num_comments,
                            "matched_keywords": thread_kws,
                            "snippet": best_snippet,
                            "item_id": f"thread_{post_fullname}",
                            "_comment_keyword_hits": comment_keyword_hits,
                        }
                    )
                    mark_seen(conn, f"thread_{post_fullname}")

            # Add individual comment matches
            all_matches.extend(comment_matches_for_post)

    conn.close()

    # --- Score each match for relevance --------------------------------
    for m in all_matches:
        comment_hits = m.pop("_comment_keyword_hits", 0)
        rel_score, rel_reasons = score_relevance(m, comment_keyword_hits=comment_hits)
        m["relevance_score"] = rel_score
        m["relevance_reasons"] = rel_reasons
        m["relevance_label"] = relevance_label(rel_score)

    total_before = len(all_matches)

    # Filter out low-relevance matches (below SCORE_MEDIUM)
    all_matches = [m for m in all_matches if m["relevance_score"] >= SCORE_MEDIUM]

    # Sort by relevance score first, then by upvotes
    all_matches.sort(
        key=lambda m: (m.get("relevance_score", 0), m.get("score", 0)),
        reverse=True,
    )

    log.info(
        "Total matches: %d found, %d passed relevance filter (score >= %d)",
        total_before, len(all_matches), SCORE_MEDIUM,
    )

    # Cap to top 10 by relevance for the digest
    top_matches = all_matches[:10]

    if test_mode:
        _print_matches(top_matches)
        return top_matches

    if send_email:
        _send_digest(top_matches, cfg, total_found=len(all_matches))

    return all_matches


def _print_matches(matches: list[dict]) -> None:
    """Pretty-print matches to stdout (for test mode)."""
    if not matches:
        print("\nNo matches passed the relevance filter.")
        return
    print(f"\n{'='*60}")
    print(f"  Found {len(matches)} relevant match(es)")
    print(f"{'='*60}")
    for m in matches:
        kind = {"post": "POST", "comment": "COMMENT", "thread": "🔥 THREAD"}.get(m["type"], m["type"].upper())
        label = m.get("relevance_label", "")
        rel_score = m.get("relevance_score", 0)
        reasons = m.get("relevance_reasons", [])

        print(f"\n{label}  [{kind}] r/{m['subreddit']}  (▲{m['score']}  |  relevance: {rel_score})")
        print(f"  Title:    {m['title']}")
        print(f"  URL:      {m['url']}")
        print(f"  Keywords: {', '.join(m['matched_keywords'])}")
        if reasons:
            print(f"  Why:      {', '.join(reasons)}")
        if m["snippet"]:
            snippet = m["snippet"].replace("\n", " ")[:200]
            print(f"  Snippet:  {snippet}...")
    print()


# ===========================================================================
# Email digest via SendGrid
# ===========================================================================

def _get_recipients(cfg: dict) -> list[str]:
    """Merge recipients from env var and config.json, deduplicated."""
    recipients: set[str] = set()

    env_recip = os.environ.get("ALERT_RECIPIENTS", "")
    if env_recip:
        for addr in env_recip.split(","):
            addr = addr.strip()
            if addr:
                recipients.add(addr)

    for addr in cfg.get("recipients", []):
        addr = addr.strip()
        if addr:
            recipients.add(addr)

    return sorted(recipients)


def _build_html(matches: list[dict], total_found: int = 0) -> str:
    """Build an HTML email body for the digest."""
    now = datetime.datetime.utcnow()
    date_str = now.strftime("%B %d, %Y")

    if not matches:
        return f"""
        <html><body style="font-family:Arial,sans-serif;max-width:700px;margin:auto;">
        <h2>Pulse Monitor Digest &mdash; {date_str}</h2>
        <p style="color:#666;">No new matches were found in this scan.
        The monitor is running normally.</p>
        </body></html>
        """

    subreddit_set = {m["subreddit"] for m in matches}

    cards_html = ""
    for m in matches:
        if m["type"] == "thread":
            kind_badge = (
                '<span style="background:#fce7f3;color:#9d174d;padding:2px 8px;'
                'border-radius:4px;font-size:12px;font-weight:bold;">🔥 HOT THREAD</span>'
            )
        elif m["type"] == "post":
            kind_badge = (
                '<span style="background:#e0e7ff;color:#3730a3;padding:2px 8px;'
                'border-radius:4px;font-size:12px;">POST</span>'
            )
        else:
            kind_badge = (
                '<span style="background:#fef3c7;color:#92400e;padding:2px 8px;'
                'border-radius:4px;font-size:12px;">COMMENT</span>'
            )

        # Relevance badge
        rel_score = m.get("relevance_score", 0)
        reasons = m.get("relevance_reasons", [])
        if rel_score >= SCORE_HIGH:
            rel_badge = (
                '<span style="background:#fee2e2;color:#991b1b;padding:2px 8px;'
                'border-radius:4px;font-size:12px;font-weight:bold;">🔴 HIGH</span>'
            )
            border_color = "#f87171"
        else:
            rel_badge = (
                '<span style="background:#fef9c3;color:#854d0e;padding:2px 8px;'
                'border-radius:4px;font-size:12px;font-weight:bold;">🟡 MED</span>'
            )
            border_color = "#e5e7eb"

        kw_badges = " ".join(
            f'<span style="background:#dbeafe;color:#1e40af;padding:2px 6px;'
            f'border-radius:3px;font-size:11px;margin-right:4px;">{_html_escape(kw)}</span>'
            for kw in m["matched_keywords"]
        )

        snippet_html = ""
        if m["snippet"]:
            snippet_text = _html_escape(m["snippet"].replace("\n", " ")[:250])
            snippet_html = (
                f'<p style="color:#555;font-size:13px;margin:8px 0 0 0;">'
                f'"{snippet_text}..."</p>'
            )

        reasons_html = ""
        if reasons:
            reasons_text = _html_escape(", ".join(reasons))
            reasons_html = (
                f'<p style="color:#6b7280;font-size:11px;margin:4px 0 0 0;'
                f'font-style:italic;">Why: {reasons_text}</p>'
            )

        cards_html += f"""
        <div style="border:1px solid {border_color};border-left:4px solid {border_color};
                    border-radius:8px;padding:16px;margin-bottom:12px;background:#fafafa;">
            <div style="display:flex;justify-content:space-between;align-items:center;">
                <span style="font-weight:bold;color:#6366f1;">r/{_html_escape(m['subreddit'])}</span>
                <span>{rel_badge} {kind_badge}</span>
            </div>
            <p style="margin:8px 0 4px 0;">
                <a href="{m['url']}" style="color:#4f46e5;text-decoration:underline;
                   font-size:15px;font-weight:600;">{_html_escape(m['title'])}</a>
            </p>
            <p style="color:#888;font-size:12px;margin:0;">
                ▲ {m['score']} &middot; {m['num_comments']} comments &middot; relevance: {rel_score}
            </p>
            <p style="margin:6px 0 0 0;">
                <a href="{m['url']}" style="color:#4f46e5;font-size:13px;font-weight:600;">View on Reddit →</a>
            </p>
            <div style="margin-top:8px;">{kw_badges}</div>
            {reasons_html}
            {snippet_html}
        </div>
        """

    html = f"""
    <html><body style="font-family:Arial,sans-serif;max-width:700px;margin:auto;
                       padding:20px;color:#111;">
    <h2 style="color:#4f46e5;">Pulse Monitor Digest &mdash; {date_str}</h2>
    <p style="background:#eef2ff;padding:12px;border-radius:6px;">
        Showing top <strong>{len(matches)}</strong> of <strong>{total_found}</strong> relevant match(es) across
        <strong>{len(subreddit_set)}</strong> subreddit(s).
    </p>
    {cards_html}
    <hr style="border:none;border-top:1px solid #e5e7eb;margin-top:24px;">
    <p style="color:#aaa;font-size:11px;">
        Sent by Pulse Monitor &middot; Amplitude PMM Reddit Tracker
    </p>
    </body></html>
    """
    return html


def _html_escape(text: str) -> str:
    """Minimal HTML escaping."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _send_digest(matches: list[dict], cfg: dict, total_found: int = 0) -> None:
    """Send the digest email via SendGrid."""
    api_key = os.environ.get("SENDGRID_API_KEY", "")
    from_email = os.environ.get("SENDGRID_FROM_EMAIL", "")
    recipients = _get_recipients(cfg)

    if not api_key:
        log.warning("SENDGRID_API_KEY not set. Skipping email.")
        return
    if not from_email:
        log.warning("SENDGRID_FROM_EMAIL not set. Skipping email.")
        return
    if not recipients:
        log.warning("No recipients configured. Skipping email.")
        return

    try:
        from sendgrid import SendGridAPIClient
        from sendgrid.helpers.mail import Mail, To
    except ImportError:
        log.error("sendgrid package not installed. Run: pip install sendgrid")
        return

    now = datetime.datetime.utcnow()
    date_str = now.strftime("%b %d, %Y")
    subject = f"Pulse Monitor Digest \u2014 {date_str}"

    html_body = _build_html(matches, total_found=total_found)

    to_list = [To(addr) for addr in recipients]

    message = Mail(
        from_email=from_email,
        to_emails=to_list,
        subject=subject,
        html_content=html_body,
    )

    try:
        sg = SendGridAPIClient(api_key)
        response = sg.send(message)
        log.info(
            "Email sent. Status: %s, Recipients: %s",
            response.status_code,
            ", ".join(recipients),
        )
    except Exception as exc:
        log.error("Failed to send email: %s", exc)


# ===========================================================================
# CLI
# ===========================================================================

def cli_keywords(args: argparse.Namespace) -> None:
    """Handle keywords sub-commands."""
    cfg = load_config()
    keywords = cfg.get("keywords", [])

    if args.action == "list":
        if not keywords:
            print("No keywords configured.")
        else:
            print(f"Keywords ({len(keywords)}):")
            for kw in keywords:
                print(f"  - {kw}")
    elif args.action == "add":
        value = args.value
        if value in keywords:
            print(f'Keyword already exists: "{value}"')
        else:
            keywords.append(value)
            cfg["keywords"] = keywords
            save_config(cfg)
            print(f'Added keyword: "{value}"')
    elif args.action == "remove":
        value = args.value
        if value not in keywords:
            print(f'Keyword not found: "{value}"')
        else:
            keywords.remove(value)
            cfg["keywords"] = keywords
            save_config(cfg)
            print(f'Removed keyword: "{value}"')


def cli_subreddits(args: argparse.Namespace) -> None:
    """Handle subreddits sub-commands."""
    cfg = load_config()
    subreddits = cfg.get("subreddits", [])

    if args.action == "list":
        if not subreddits:
            print("No subreddits configured.")
        else:
            print(f"Subreddits ({len(subreddits)}):")
            for sub in subreddits:
                print(f"  - r/{sub}")
    elif args.action == "add":
        value = args.value.lstrip("r/")
        if value in subreddits:
            print(f"Subreddit already exists: r/{value}")
        else:
            subreddits.append(value)
            cfg["subreddits"] = subreddits
            save_config(cfg)
            print(f"Added subreddit: r/{value}")
    elif args.action == "remove":
        value = args.value.lstrip("r/")
        if value not in subreddits:
            print(f"Subreddit not found: r/{value}")
        else:
            subreddits.remove(value)
            cfg["subreddits"] = subreddits
            save_config(cfg)
            print(f"Removed subreddit: r/{value}")


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for the CLI."""
    parser = argparse.ArgumentParser(
        prog="monitor.py",
        description="Pulse Monitor — Reddit monitoring for feature flags & competitors",
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # run
    subparsers.add_parser("run", help="Run the full monitor (fetch, match, email)")

    # test
    subparsers.add_parser(
        "test", help="Quick test: scan one subreddit, print matches, no email"
    )

    # keywords
    kw_parser = subparsers.add_parser("keywords", help="Manage tracked keywords")
    kw_parser.add_argument(
        "action", choices=["list", "add", "remove"], help="Action to perform"
    )
    kw_parser.add_argument(
        "value", nargs="?", default=None, help="Keyword to add or remove"
    )

    # subreddits
    sub_parser = subparsers.add_parser("subreddits", help="Manage tracked subreddits")
    sub_parser.add_argument(
        "action", choices=["list", "add", "remove"], help="Action to perform"
    )
    sub_parser.add_argument(
        "value", nargs="?", default=None, help="Subreddit to add or remove"
    )

    return parser


def main() -> None:
    """Entry point."""
    parser = build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    if args.command == "run":
        log.info("Starting Pulse Monitor full run ...")
        matches = run_monitor(send_email=True, test_mode=False)
        log.info("Done. %d new match(es) processed.", len(matches))

    elif args.command == "test":
        log.info("Starting Pulse Monitor in test mode ...")
        run_monitor(send_email=False, test_mode=True)

    elif args.command == "keywords":
        if args.action in ("add", "remove") and not args.value:
            print(f"Error: 'keywords {args.action}' requires a value argument.")
            sys.exit(1)
        cli_keywords(args)

    elif args.command == "subreddits":
        if args.action in ("add", "remove") and not args.value:
            print(f"Error: 'subreddits {args.action}' requires a value argument.")
            sys.exit(1)
        cli_subreddits(args)


if __name__ == "__main__":
    main()
