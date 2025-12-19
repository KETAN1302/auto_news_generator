#!/usr/bin/env python3
"""
Auto News Publisher – gpt-4o-mini + Auto Scheduler (Every 2 Hours)
------------------------------------------------------------------
- Auto post 1 news every 2 hours
- Uses gpt-4o-mini only
- Always uses online Breaking News Image (Shutterstock)
- Retry on OpenAI rate limit
NEWS_TONE = os.getenv("NEWS_TONE", "neutral")
- Correct Sanity schema
- Unique slug fix
"""

import os
import time
import json
import sqlite3
import hashlib
import requests
from slugify import slugify
from datetime import datetime, timezone
from dotenv import load_dotenv
from openai import OpenAI
import re
from io import BytesIO
import argparse
import urllib.parse

load_dotenv()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
NEWS_TONE = os.getenv("NEWS_TONE", "neutral")

# External API keys and defaults
NEWSDATA_API_KEY = os.getenv("NEWSDATA_API_KEY")
DEFAULT_CATEGORY_NAME = os.getenv("DEFAULT_CATEGORY_NAME", "latestnews")

# -------------------------

BREAKING_NEWS_IMAGE_URL = (
    "https://www.shutterstock.com/image-vector/breaking-news-sign-on-globe-600nw-2622724287.jpg"
)
SANITY_PROJECT = os.getenv("SANITY_PROJECT_ID")
SANITY_DATASET = os.getenv("SANITY_DATASET")
SANITY_TOKEN = os.getenv("SANITY_TOKEN")
SANITY_AUTHOR_REF = os.getenv("SANITY_AUTHOR_REF")
SANITY_CATEGORY_REF = os.getenv("SANITY_CATEGORY_REF")
def _normalize_sanity_project(raw: str | None) -> str | None:
    """Normalize a messy SANITY_PROJECT_ID value into a project id.

    Handles inputs like:
      - "l1x5hyrl"
      - "https://l1x5hyrl.api.sanity.io"
      - "https:://l1x5hyrl.api.sanity.io/"
      - "hhttps://l1x5hyrl.api.sanity.io"

    If the raw value contains "api.sanity.io" we extract the subdomain before
    that host. Otherwise we strip any scheme/path and remove stray punctuation.
    Returns lowercase project id or None.
    """
    if not raw:
        return None
    s = raw.strip()

    # If the string contains the sanity host, extract the token before it
    if 'api.sanity.io' in s:
        try:
            parsed = urllib.parse.urlsplit(s if '://' in s else ('https://' + s))
            host = parsed.netloc or parsed.path
        except Exception:
            host = s
        host = host.split(':')[0]
        if host.endswith('.api.sanity.io'):
            project = host.split('.')[0]
            project = re.sub(r'[^A-Za-z0-9_-]', '', project)
            return project.lower() if project else None

    # Otherwise, strip scheme-like patterns and take first path segment
    s = re.sub(r'^[A-Za-z]+:/*', '', s)
    s = s.split('/')[0]
    s = re.sub(r'[^A-Za-z0-9_-]', '', s)
    return s.lower() if s else None


# Normalize the SANITY_PROJECT to avoid malformed URLs
SANITY_PROJECT = _normalize_sanity_project(SANITY_PROJECT)


def _is_placeholder(val: str | None) -> bool:
    if not val:
        return True
    try:
        s = str(val).strip().lower()
    except Exception:
        return True
    return s in ("", "none", "null", "0", "false")


def has_valid_sanity() -> bool:
    """Return True when Sanity project/dataset/token look valid for network calls."""
    if _is_placeholder(SANITY_PROJECT) or _is_placeholder(SANITY_DATASET) or _is_placeholder(SANITY_TOKEN):
        return False
    return True

DB_PATH = os.getenv("POSTED_DB_PATH", "posted.db")
OPENAI_DELAY = float(os.getenv("OPENAI_DELAY", "1"))

client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

# =============================================================
# DATABASE
# =============================================================
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS posted (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title_hash TEXT UNIQUE,
            slug TEXT,
            posted_at TEXT
        );
    """)
    conn.commit()
    conn.close()


def has_been_posted(title: str) -> bool:
    title_hash = hashlib.sha256(title.encode()).hexdigest()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM posted WHERE title_hash=?", (title_hash,))
    found = cur.fetchone()
    conn.close()
    return found is not None


def mark_as_posted(title: str, slug: str):
    title_hash = hashlib.sha256(title.encode()).hexdigest()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT OR IGNORE INTO posted (title_hash, slug, posted_at) VALUES (?, ?, ?)",
        (title_hash, slug, datetime.now(timezone.utc).isoformat())
    )
    conn.commit()
    conn.close()


init_db()

# =============================================================
# FETCH NEWS
# =============================================================
def fetch_single_news():
    url = f"https://newsdata.io/api/1/news?apikey={NEWSDATA_API_KEY}&country=in&language=en"

    try:
        res = requests.get(url, timeout=20)
        items = res.json().get("results", [])
        return items[:1]  # Only 1 news per 2 hours
    except Exception as e:
        print("⚠️ Error fetching newsdata:", e)
        return []


def extract_image_url_from_item(item: dict) -> str | None:
    """Try several common fields for an image URL in the news item.

    Returns the first plausible URL string or None.
    """
    if not item or not isinstance(item, dict):
        return None

    # Common fields used by various news APIs
    candidates = [
        item.get("image"),
        item.get("image_url"),
        item.get("thumbnail"),
        item.get("thumbnail_url"),
        item.get("media"),
        item.get("enclosure", {}).get("url") if isinstance(item.get("enclosure"), dict) else None,
        item.get("urlToImage"),
    ]

    for c in candidates:
        if not c:
            continue
        if isinstance(c, str) and c.startswith("http"):
            return c

    # If the item contains a nested media list
    media = item.get("media")
    if isinstance(media, list) and media:
        for m in media:
            if isinstance(m, dict):
                url = m.get("url") or m.get("src")
                if isinstance(url, str) and url.startswith("http"):
                    return url

    return None


def is_india_news(item: dict) -> bool:
    """Return True if the news `item` appears to be about India.

    Heuristics used (in order):
    - `country` field equals 'in' or contains 'india'
    - common location fields contain 'india'
    - page/url contains '/india' or domain endswith '.in'
    - title/description mention 'India' or 'Indian'
    This is intentionally conservative to avoid publishing non-India items.
    """
    if not item or not isinstance(item, dict):
        return False

    def _contains_india(v):
        try:
            s = str(v).lower()
        except Exception:
            return False
        return 'india' in s or s == 'in' or 'indian' in s

    # 1) explicit country field
    c = item.get('country')
    if c:
        if isinstance(c, list):
            for x in c:
                if _contains_india(x):
                    return True
        else:
            if _contains_india(c):
                return True

    # 2) common location-like fields
    for fld in ('location', 'city', 'region', 'place', 'pubLocation', 'source'):
        v = item.get(fld)
        if v and _contains_india(v):
            return True

    # 3) url/domain heuristics
    for key in ('link', 'url', 'source_url', 'sourceUrl'):
        u = item.get(key) or item.get('guid')
        if u and isinstance(u, str):
            lu = u.lower()
            if '/india' in lu or '.in/' in lu or lu.endswith('.in'):
                return True

    # 4) textual mention in title/description
    txt = ' '.join(filter(None, [item.get('title') or '', item.get('description') or '']))
    if txt and _contains_india(txt):
        return True

    return False


def extract_location_from_item(item: dict) -> str:
    """Extract a location string from the news item.

    Checks common fields first; if none found and OpenAI is available, asks the model
    to extract the most specific location from title+description. Falls back to 'India'.
    """
    if not item or not isinstance(item, dict):
        return "India"

    # Common location-like fields - prefer a single concise value
    keys = ["location", "city", "region", "country", "place", "pubLocation", "source"]
    for k in keys:
        v = item.get(k)
        if not v:
            continue
        # If list, pick the first non-empty element
        if isinstance(v, list) and v:
            for x in v:
                if x and isinstance(x, str) and x.strip():
                    return x.strip()
                if x:
                    return str(x).strip()
            continue

        # If string, return the first segment (before comma/semicolon/and)
        if isinstance(v, str) and v.strip():
            seg = re.split(r'[;,\n]|\band\b', v, flags=re.IGNORECASE)[0]
            return seg.strip()

    # Use 'country' fallback if present
    c = item.get("country")
    if c:
        if isinstance(c, list) and c:
            # pick first country value
            first = c[0]
            return first.strip() if isinstance(first, str) else str(first).strip()
        if isinstance(c, str) and c.strip():
            return re.split(r'[;,\n]|\band\b', c, flags=re.IGNORECASE)[0].strip()

    # As a last resort, try to extract from title+description via OpenAI
    title = item.get("title", "") or ""
    desc = item.get("description", "") or ""
    text = (title + "\n\n" + desc).strip()
    if not text:
        return "India"

    if not client:
        return "India"

    prompt = (
        "Extract the most specific location (city, state or country) mentioned in the text below. "
        "If no location is mentioned, return 'India'. Respond with only the location name.\n\n" + text
    )
    try:
        loc = openai_safe(prompt)
        # take first non-empty line and then first segment before separators
        loc_line = (loc.splitlines()[0] if loc else "").strip()
        if not loc_line:
            return "India"
        loc_seg = re.split(r'[;,\n]|\band\b', loc_line, flags=re.IGNORECASE)[0].strip()
        return loc_seg if loc_seg else "India"
    except Exception:
        return "India"

# =============================================================
# OPENAI HELPERS — gpt-4o-mini
# =============================================================
def openai_safe(prompt: str) -> str:
    if not client:
        return prompt

    for attempt in range(5):
        try:
            r = client.responses.create(
                model="gpt-4o-mini",
                input=prompt
            )
            return r.output_text.strip()

        except Exception as e:
            err = str(e)

            if "429" in err.lower():
                wait = 8 + attempt * 3
                print(f"⚠️ OpenAI Rate Limit. Retrying in {wait}s")
                time.sleep(wait)
                continue

            if "insufficient_quota" in err.lower():
                print("❌ OPENAI QUOTA FINISHED — Using original text")
                return prompt

            print("⚠️ OpenAI error:", err)
            return prompt

    return prompt


def rewrite_title(t):
    prompt = (
        "Rewrite this headline into a clear, concise and engaging news headline suitable for an Indian English news site. "
        "Keep it under 96 characters and preserve facts.\n\n" + t
    )
    return openai_safe(prompt)


def trim_summary(t, maxw=50):
    return " ".join(t.split()[:maxw])


def ai_summary(desc):
    prompt = (
        "Write a concise, neutral 3-4 sentence summary for the following news item aimed at general readers in India. "
        "Keep it factual and avoid opinion.\n\n" + desc
    )
    return trim_summary(openai_safe(prompt), maxw=50)


def generate_long_content(title, summary):
    prompt = (
        "Write a creative, well-structured 400-600 word Indian news article based on the title and summary below. "
        "Use a neutral news tone, include a short lead paragraph, 3-6 body paragraphs, and a concluding sentence. "
        "Include one short quote (fictional) for color and mention the most relevant location. "
        "Do NOT add headings or list markers. Return plain text with paragraph breaks.\n\n"
        f"Title: {title}\nSummary: {summary}\n"
    )
    return openai_safe(prompt)


def parse_text_to_blocks(text: str, keywords: list | None = None):
    """Convert plain text into Sanity portable text blocks.

    If `keywords` is provided, occurrences of those words (case-insensitive)
    will be marked with a `strong` mark so they render as bold in Sanity.
    """
    if not text:
        return []

    # Normalize keyword set for quick lookup (single-word keywords)
    kw_set = set()
    if keywords:
        for k in keywords:
            if not k:
                continue
            # only consider short keyword tokens (single words) for reliable matching
            kt = k.strip().lower()
            if not kt:
                continue
            kw_set.add(kt)

    paragraphs = [p.strip() for p in text.split('\n\n') if p.strip()]
    blocks = []
    # Tokenize paragraph preserving punctuation/whitespace so we can create spans
    token_re = re.compile(r"\w+|\W+")

    for p in paragraphs:
        children = []
        for m in token_re.finditer(p):
            token = m.group(0)
            if not token:
                continue
            is_word = bool(re.match(r"^\w+$", token))
            token_text = token
            marks = []
            if is_word and kw_set:
                if token_text.lower() in kw_set:
                    marks = ["strong"]

            span = {"_type": "span", "text": token_text, "marks": marks}
            children.append(span)

        blocks.append({
            "_type": "block",
            "style": "normal",
            "markDefs": [],
            "children": children
        })

    return blocks


def generate_tags(title, summary, max_tags=5):
    prompt = (
        "Suggest up to {n} short tags (comma-separated) relevant to this article for SEO and categorization. "
        "Keep tags lowercase and single words where possible.\n\n"
    ).format(n=max_tags) + f"Title: {title}\nSummary: {summary}\n"
    resp = openai_safe(prompt)
    # parse comma-separated tags
    tags = []
    for part in resp.replace('\n', ',').split(','):
        t = part.strip().lower()
        if not t:
            continue
        # keep single words and short phrases
        if len(t) > 40:
            continue
        tags.append(t)
        if len(tags) >= max_tags:
            break
    return tags


def estimate_read_time(text: str, wpm: int = 200) -> int:
    words = len(text.split()) if text else 0
    minutes = max(1, int(words / wpm) + (1 if words % wpm else 0))
    return minutes

# =============================================================
# IMAGE — ONLINE
# =============================================================
# NOTE: We no longer download/upload breaking news images. Use external URLs.

def validate_image_url(url: str) -> bool:
    """Return True if the given URL appears to be an image (by Content-Type).

    Tries a HEAD request first, then falls back to a streaming GET if needed.
    """
    if not url or not isinstance(url, str):
        return False

    try:
        # Try HEAD first (lightweight)
        r = requests.head(url, allow_redirects=True, timeout=8)
        ctype = r.headers.get("Content-Type", "")
        if ctype and ctype.startswith("image"):
            return True
        # Some servers don't support HEAD; try GET with stream
        r = requests.get(url, stream=True, timeout=10)
        ctype = r.headers.get("Content-Type", "")
        if ctype and ctype.startswith("image"):
            return True
        return False
    except Exception:
        return False


def get_hd_image_url(url: str | None) -> str | None:
    """Try simple heuristics to derive a higher-resolution image URL.

    Returns the first candidate that validates as an image (via HEAD).
    If none succeed, returns the original URL when valid, else None.
    Heuristics include: strip query params, unsplash params, googleusercontent sizing,
    replace common 'thumb' tokens with 'large'/'original', and remove width params.
    """
    if not url or not isinstance(url, str):
        return None

    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return url

    candidates = []
    # 1) Original
    candidates.append(url)

    # 2) Strip query params
    try:
        no_q = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '', ''))
        if no_q != url:
            candidates.append(no_q)
    except Exception:
        pass

    # 3) Unsplash: request larger size
    if 'images.unsplash.com' in url:
        candidates.append(url + '?auto=format&fit=max&w=1600&q=80')

    # 4) googleusercontent: try =s0 or larger size
    if 'googleusercontent.com' in url and '=' not in url.split('/')[-1]:
        candidates.append(url + '=s0')
        candidates.append(url + '=s1600')

    # 5) ImgUr small -> large (replace size suffixes like s, m, l)
    if 'i.imgur.com' in url or 'imgur.com' in url:
        base = url.split('?')[0]
        # remove trailing single-character size tokens before extension
        base_no_suffix = re.sub(r'([a-zA-Z])(?=\.[a-zA-Z]{2,4}$)', '', base)
        candidates.append(base_no_suffix)

    # 6) replace common tokens
    for token, repl in (('thumbnail', 'large'), ('thumb', 'original'), ('_thumb', ''), ('-thumb', '-original'), ('-small', '-large')):
        if token in url:
            candidates.append(url.replace(token, repl))

    # 7) remove common width/height query params
    if parsed.query:
        qs = urllib.parse.parse_qs(parsed.query)
        for k in ('w', 'width', 'h', 'height', 'size'):
            if k in qs:
                new_q = {kk: vv for kk, vv in qs.items() if kk not in (k,)}
                new_qs = urllib.parse.urlencode(new_q, doseq=True)
                try:
                    candidate = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_qs, parsed.fragment))
                    candidates.append(candidate)
                except Exception:
                    pass

    # De-dup while preserving order
    seen = set()
    uniq = []
    for c in candidates:
        if not c or c in seen:
            continue
        seen.add(c)
        uniq.append(c)

    # Validate each candidate with a HEAD request (fallback to GET for servers that block HEAD)
    for c in uniq:
        try:
            r = requests.head(c, allow_redirects=True, timeout=8)
            ctype = r.headers.get('Content-Type', '')
            clen = r.headers.get('Content-Length')
            if ctype and ctype.startswith('image'):
                # prefer images with some reasonable size when available
                try:
                    if clen and int(clen) > 30_000:
                        return c
                except Exception:
                    return c
            # fallback: try GET with small stream
            r = requests.get(c, stream=True, timeout=10)
            ctype = r.headers.get('Content-Type', '')
            if ctype and ctype.startswith('image'):
                try:
                    clen = r.headers.get('Content-Length')
                    if clen and int(clen) > 30_000:
                        return c
                except Exception:
                    return c
        except Exception:
            continue

    # If none passed the size heuristic, return the first that is an image (even small), else None
    for c in uniq:
        try:
            r = requests.head(c, allow_redirects=True, timeout=8)
            ctype = r.headers.get('Content-Type', '')
            if ctype and ctype.startswith('image'):
                return c
        except Exception:
            continue

    return None

# =============================================================
# SANITY HELPERS
# =============================================================
def sanity_slug_exists(slug):
    if not has_valid_sanity():
        # Sanity not configured — treat slug as non-existent so we don't block local runs
        return False

    try:
        query = f'*[_type == "loksangharshPost" && slug.current == "{slug}"][0]'
        url = f"https://{SANITY_PROJECT}.api.sanity.io/v2023-10-20/data/query/{SANITY_DATASET}"
        r = requests.get(url, params={"query": query},
                         headers={"Authorization": f"Bearer {SANITY_TOKEN}"}, timeout=15)
        r.raise_for_status()
        return r.json().get("result") is not None
    except Exception as e:
        print("⚠️ Error checking slug existence on Sanity:", e)
        return False


def _safe_groq_str(s: str) -> str:
    """Escape quotes/backslashes for inclusion in a GROQ string literal."""
    if not isinstance(s, str):
        return ""
    return s.replace('\\', '\\\\').replace('"', '\\"')


def normalize_category_name(name: str) -> str:
    """Normalize category to lower-case, no spaces (convert non-alnum to hyphen).

    Matches the schema guidance: small letter with no space. We return a
    simplified slug-like string.
    """
    if not name:
        return "general"
    n = name.strip().lower()
    # replace any sequence of non-alphanumeric with single hyphen
    n = re.sub(r'[^a-z0-9]+', '-', n)
    n = n.strip('-')
    return n or 'general'


def sanity_find_category(title: str) -> str | None:
    """Return the Sanity document _id for a category with given title (normalized), or None."""
    if not has_valid_sanity():
        return None

    try:
        title_norm = normalize_category_name(title)
        q = f'*[_type == "loksangharshCategory" && title == "{_safe_groq_str(title_norm)}"][0]{{"_id": _id}}'
        url = f"https://{SANITY_PROJECT}.api.sanity.io/v2023-10-20/data/query/{SANITY_DATASET}"
        r = requests.get(url, params={"query": q}, headers={"Authorization": f"Bearer {SANITY_TOKEN}"}, timeout=15)
        r.raise_for_status()
        res = r.json().get('result')
        if isinstance(res, dict) and res.get('_id'):
            return res.get('_id')
        return None
    except Exception as e:
        print("⚠️ Error finding category on Sanity:", e)
        return None


def sanity_create_category(title: str) -> str | None:
    """Create a category document in Sanity with normalized title and return its _id."""
    resp_text = None
    if not has_valid_sanity():
        # Not configured — return a generated id string so local flows can proceed
        title_norm = normalize_category_name(title)
        return f"loksangharshCategory-{title_norm}"

    try:
        title_norm = normalize_category_name(title)
        doc_id = f"loksangharshCategory-{title_norm}"
        payload = {"mutations": [{"create": {"_id": doc_id, "_type": "loksangharshCategory", "title": title_norm}}]}
        url = f"https://{SANITY_PROJECT}.api.sanity.io/v2023-10-20/data/mutate/{SANITY_DATASET}"
        r = requests.post(url, data=json.dumps(payload), headers={"Authorization": f"Bearer {SANITY_TOKEN}", "Content-Type": "application/json"}, timeout=15)
        resp_text = getattr(r, 'text', None)
        r.raise_for_status()
        # On success, return created id
        return doc_id
    except Exception as e:
        print("⚠️ Error creating category on Sanity:", e)
        try:
            if resp_text:
                print("Sanity create response:", resp_text)
        except Exception:
            pass
        return None


def ensure_category(title: str) -> str | None:
    """Ensure a category exists in Sanity; return the document _id or None."""
    if not title:
        return None
    # Try to find existing
    found = sanity_find_category(title)
    if found:
        return found
    # Create
    created = sanity_create_category(title)
    return created


def generate_category_via_ai(title: str, summary: str) -> str | None:
    """Ask the AI to suggest a single-word category (lowercase, no spaces).

    Returns the normalized category name or None.
    """
    if not client:
        return None
    prompt = (
        "Suggest a single short category name (one word, lowercase, no spaces) "
        "that best fits this article. Respond with only the category name.\n\n"
        f"Title: {title}\nSummary: {summary}\n"
    )
    try:
        resp = openai_safe(prompt)
        # take first token and normalize
        if not resp:
            return None
        token = resp.splitlines()[0].strip().split()[0]
        return normalize_category_name(token)
    except Exception as e:
        print("⚠️ Error generating category via AI:", e)
        return None


def generate_categories_via_ai(title: str, summary: str, n: int = 3) -> list:
    """Ask the AI to suggest up to `n` single-word categories (lowercase, no spaces).

    Returns a list of normalized category names (unique, up to `n`).
    """
    if not client or n <= 0:
        return []
    prompt = (
        f"Suggest up to {n} short category names (each one word, lowercase, no spaces). "
        "Return them as a comma-separated list or one per line. Respond ONLY with the names.\n\n"
        f"Title: {title}\nSummary: {summary}\n"
    )
    try:
        resp = openai_safe(prompt)
        if not resp:
            return []
        # Split by newlines and commas, normalize and dedupe while preserving order
        parts = []
        for line in resp.splitlines():
            for part in line.split(','):
                p = part.strip().split()[0] if part.strip() else ''
                if p:
                    parts.append(p)

        normalized = []
        seen = set()
        for p in parts:
            nrm = normalize_category_name(p)
            if nrm and nrm not in seen:
                normalized.append(nrm)
                seen.add(nrm)
            if len(normalized) >= n:
                break
        return normalized
    except Exception as e:
        print("⚠️ Error generating categories via AI:", e)
        return []


def make_unique_slug(base):
    slug = base
    n = 1
    while sanity_slug_exists(slug):
        slug = f"{base}-{n}"
        n += 1
    return slug


def upload_image(image_bytes, filename, content_type):
    # Left for backward compatibility but not used in current flow.
    resp_text = None
    def _post(buf_bytes, name, ctype):
        url = f"https://{SANITY_PROJECT}.api.sanity.io/v1/assets/images/{SANITY_DATASET}"
        files = {"file": (name, buf_bytes, ctype)}
        r = requests.post(url, files=files, headers={"Authorization": f"Bearer {SANITY_TOKEN}"}, timeout=30)
        # If Sanity returns an error, print the response body for debugging then raise
        if r.status_code >= 400:
            try:
                print(f"Sanity _post error status={r.status_code} response=", r.text[:4000])
            except Exception:
                pass
            r.raise_for_status()
        return r.json()

    try:
        # Sanity expects a proper image buffer and content-type. Try initial upload.
        try:
            data = _post(image_bytes, filename, content_type)
            doc = data.get("document") or {}
            asset_id = doc.get("_id") or (doc.get("asset") or {}).get("_ref")
            asset_url = doc.get("url") or (doc.get("asset") or {}).get("url")
            if not asset_url:
                # Debug: print a snippet of the full response for troubleshooting
                try:
                    print("Sanity upload response (no url):", json.dumps(data, indent=2)[:2000])
                except Exception:
                    pass
            return {"_id": asset_id, "url": asset_url}
        except requests.exceptions.HTTPError as he:
            msg = str(he)
            resp_text = getattr(getattr(he, 'response', None), 'text', None)
            # If Sanity reports invalid image metadata, attempt a conversion to JPEG and retry
            if "Invalid image" in msg or (hasattr(he, 'response') and he.response is not None and he.response.status_code == 400):
                print("⚠️ Sanity rejected image — attempting conversion to JPEG and retrying upload")
                # Try to convert using Pillow if available
                try:
                    from PIL import Image
                except Exception:
                    print("⚠️ Pillow not installed — install with: pip install pillow")
                    raise

                try:
                    img = Image.open(BytesIO(image_bytes))
                    # Convert to RGB to ensure JPEG-compatible
                    if img.mode in ("RGBA", "LA"):
                        bg = Image.new("RGB", img.size, (255, 255, 255))
                        bg.paste(img, mask=img.split()[3])
                        img = bg
                    else:
                        img = img.convert("RGB")

                    out = BytesIO()
                    img.save(out, format="JPEG", quality=85)
                    out.seek(0)
                    jpg_name = os.path.splitext(filename)[0] + ".jpg"
                    data = _post(out.read(), jpg_name, "image/jpeg")
                    doc = data.get("document") or {}
                    asset_id = doc.get("_id") or (doc.get("asset") or {}).get("_ref")
                    asset_url = doc.get("url") or (doc.get("asset") or {}).get("url")
                    return {"_id": asset_id, "url": asset_url}
                except Exception as conv_e:
                    print("⚠️ Image conversion/upload retry failed:", conv_e)
                    # capture any response text on conversion failure
                    try:
                        resp_text = getattr(conv_e, 'response', None) and getattr(conv_e.response, 'text', None)
                    except Exception:
                        pass
                    raise
            else:
                raise

    except Exception as e:
        print("⚠️ Error uploading image to Sanity:", e)
        try:
            if resp_text:
                print("Sanity upload response:", resp_text)
        except Exception:
            pass
        return None

# =============================================================
# PUBLISH TO SANITY
# =============================================================
def publish(title, summary, long_content, location, image_url: str | None = None):
    rewritten = rewrite_title(title)
    base_slug = slugify(rewritten)[:96]
    slug = make_unique_slug(base_slug)
    # If Sanity is not configured, avoid network calls and return a local slug
    if not has_valid_sanity():
        print("⚠️ Sanity not configured — skipping remote publish and returning local slug:", slug)
        return slug
    # Use the provided per-news image URL if available: derive/validate an HD candidate,
    # prefer it for `mainImageUrl`, and attempt Sanity upload of that HD URL only when
    # a Sanity token is configured. If upload fails we still keep the HD/news URL.
    image_ref = None
    if image_url:
        # Try to derive a higher-resolution image URL from the news image
        hd_candidate = get_hd_image_url(image_url) or image_url
        # Prefer HD candidate when it validates as an image; otherwise keep original
        main_image_url = hd_candidate if validate_image_url(hd_candidate) else image_url
        # Do NOT upload images to Sanity — use only the image URL field (`mainImageUrl`).
        image_ref = None
    else:
        # No news-provided image — fallback to configured breaking-news image
        main_image_url = BREAKING_NEWS_IMAGE_URL

    # Normalize location: make first letter uppercase (keep rest as-is)
    try:
        if isinstance(location, str) and location:
            location = location.strip()
            # Take only the first segment if multiple were returned and title-case
            location = re.split(r'[;,\n]|\band\b', location, flags=re.IGNORECASE)[0].strip()
            # Title-case each word for nicer formatting (e.g., 'new delhi' -> 'New Delhi')
            location = location.title()
    except Exception:
        pass

    # Generate tags and read time
    tags = generate_tags(title, summary)
    read_time = estimate_read_time(long_content)

    # Decide category: try AI suggestion, ensure it exists in Sanity, fallback to env ref
    # Generate up to 3 categories via AI, ensure they exist in Sanity, and collect refs
    try:
        ai_cats = generate_categories_via_ai(rewritten, summary, n=3)
    except Exception:
        ai_cats = []

    cat_refs = []
    for c in ai_cats:
        try:
            doc_id = ensure_category(c)
            if doc_id:
                cat_refs.append({"_type": "reference", "_ref": doc_id})
        except Exception:
            continue
    # Ensure default category document exists (we'll prefer it for "latest" posts)
    try:
        default_doc = ensure_category(DEFAULT_CATEGORY_NAME)
    except Exception:
        default_doc = None

    # Detect if this item looks like a "latest" / "breaking" news item
    try:
        combined_text = (rewritten or "") + " " + (summary or "")
        is_latest = bool(re.search(r"\b(latest|breaking|just in|now|breaking:\b)\b", combined_text, flags=re.IGNORECASE))
    except Exception:
        is_latest = False

    # If it's latest/breaking, prefer the default category only
    if is_latest:
        if default_doc:
            categories_field = [{"_type": "reference", "_ref": default_doc}]
        elif SANITY_CATEGORY_REF:
            categories_field = [{"_type": "reference", "_ref": SANITY_CATEGORY_REF}]
        else:
            categories_field = []
    else:
        # For non-latest, keep AI categories but ensure the default category is present as primary
        if default_doc:
            # if default not already present, insert at front
            if not any(ref.get("_ref") == default_doc for ref in cat_refs):
                cat_refs.insert(0, {"_type": "reference", "_ref": default_doc})

        # If still no categories, fallback to SANITY_CATEGORY_REF
        if not cat_refs and SANITY_CATEGORY_REF:
            cat_refs = [{"_type": "reference", "_ref": SANITY_CATEGORY_REF}]

        # Limit to maximum 3 categories (safety)
        categories_field = cat_refs[:3]

    # Convert long text into multiple portable text blocks and highlight keywords
    content_pt = parse_text_to_blocks(long_content, keywords=tags)

    payload = {
        "mutations": [{
            "createOrReplace": {
                "_id": f"loksangharshPost-{slug}",
                "_type": "loksangharshPost",
                "title": rewritten,
                "slug": {"_type": "slug", "current": slug},
                "summary": summary,
                "content": content_pt,
                "mainImage": image_ref,
                "mainImageUrl": main_image_url,
                "tags": tags,
                "readTime": read_time,
                "photoGallery": None,
                "author": {"_type": "reference", "_ref": SANITY_AUTHOR_REF},
                "categories": categories_field,
                "location": location,
                "enabled": True,
                "deletePolicy": "never",
                "publishedAt": datetime.now(timezone.utc).isoformat(),
                "updatedAt": datetime.now(timezone.utc).isoformat()
            }
        }]
    }

    url = f"https://{SANITY_PROJECT}.api.sanity.io/v2023-10-20/data/mutate/{SANITY_DATASET}"
    resp_text = None
    try:
        r = requests.post(url, data=json.dumps(payload),
                          headers={"Authorization": f"Bearer {SANITY_TOKEN}",
                                   "Content-Type": "application/json"}, timeout=20)
        resp_text = getattr(r, 'text', None)
        r.raise_for_status()
        print("Sanity:", resp_text)
        return slug
    except Exception as e:
        print("⚠️ Error publishing to Sanity:", e)
        try:
            if resp_text:
                print("Sanity response:", resp_text)
        except Exception:
            pass
        return None

# =============================================================
# MAIN AUTO LOOP (Every 2 Hours)
# =============================================================
def run_loop():
    print("🚀 Auto News Scheduler Started (Post every 2 Hours)")

    while True:
        print("\n⏳ Checking for new news:", datetime.now(timezone.utc).isoformat())

        news = fetch_single_news()
        if not news:
            print("❌ No news fetched")
        else:
            item = news[0]
            # Some news APIs return explicit null/None for fields even when the
            # key exists. Use `or ""` to coalesce None -> empty string before
            # calling `.strip()` to avoid AttributeError.
            title = (item.get("title") or "").strip()
            desc = (item.get("description") or "").strip()
            # Extract location from the news item (fields or AI)
            location = extract_location_from_item(item)

            if title and not has_been_posted(title):
                        if not is_india_news(item):
                            print("❌ Skipping — not India news")
                        else:
                            summary = ai_summary(desc or title)
                            long_text = generate_long_content(title, summary)

                            image_url = extract_image_url_from_item(item)
                            slug = publish(title, summary, long_text, location, image_url)
                            if slug:
                                mark_as_posted(title, slug)
                                print(f"✅ Posted: {slug}")

        print("⏲ Waiting 2 hours...\n")
        time.sleep(2 * 60 * 60)  # 2 hours


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Auto News Publisher")
    parser.add_argument("--once", action="store_true", help="Run a single fetch/publish cycle and exit")
    args = parser.parse_args()

    if args.once:
        def run_once():
            print("🚀 Running single fetch/publish cycle")
            print("\n⏳ Checking for new news:", datetime.now(timezone.utc).isoformat())
            news = fetch_single_news()
            if not news:
                print("❌ No news fetched")
                return
            item = news[0]
            title = (item.get("title") or "").strip()
            desc = (item.get("description") or "").strip()
            location = extract_location_from_item(item)

            if title and not has_been_posted(title):
                if not is_india_news(item):
                    print("❌ Title missing or already posted or not India news")
                    print("❌ Skipping non-India news")
                    return

                summary = ai_summary(desc or title)
                long_text = generate_long_content(title, summary)

                image_url = extract_image_url_from_item(item)
                slug = publish(title, summary, long_text, location, image_url)
                if slug:
                    mark_as_posted(title, slug)
                    print(f"✅ Posted: {slug}")
                else:
                    print("❌ Publish failed")
            else:
                print("❌ Title missing or already posted")

        run_once()
    else:
        run_loop()
