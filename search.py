"""Search layer for ResearchMate.

Both modes share one Tavily client, but they ask different questions and rank
answers differently:

* ``personal``     - local shops and online stores that sell a product near a city.
* ``professional`` - tools, websites and learning resources for study and work.

Public API
----------
``search_web(query, mode=..., location=...)``
    Returns ranked, de-duplicated result dicts (``title``, ``url``, ``content``,
    ``score``).  Raises :class:`SearchError` with a user-facing message.

``build_query(mode, query, location)``
    The effective query string sent to Tavily (also handy for debugging).
"""

from __future__ import annotations

import logging
import os
import re
from urllib.parse import urlparse

from dotenv import load_dotenv

LOGGER = logging.getLogger(__name__)

MODES = ("personal", "professional")
DEFAULT_MAX_RESULTS = 20
SEARCH_DEPTH = "advanced"

# Tokens that carry no meaning for relevance scoring.
STOPWORDS = frozenset(
    """
    a an and are as at be by for from get gets how in into is it its me my of on
    or our that the their then there these this to was were what when where which
    who why will with you your near best top new free online
    """.split()
)

# Query expansion: turn a topic into a request for a *product/tool page*.
TOOL_WORDS = (
    "editor", "editors", "maker", "makers", "generator", "tool", "tools", "app",
    "apps", "software", "converter", "compiler", "creator", "platform",
)
RESOURCE_WORDS = (
    "website", "websites", "site", "sites", "resource", "resources", "course",
    "courses", "tutorial", "tutorials", "notes", "paper", "papers", "journal",
    "journals", "book", "books", "pdf", "ppt", "slides",
)

# ---------------------------------------------------------------------------
# Relevance signals
# ---------------------------------------------------------------------------

# Never a shop and never a tool: these are platforms, not destinations.
BLOCKED_HOSTS = (
    "youtube.com", "youtu.be", "pinterest.com", "instagram.com",
    "facebook.com", "tiktok.com",
)

# Personal mode wants a shop, not a discussion or a social profile.
BLOCKED_PERSONAL_HOSTS = BLOCKED_HOSTS + (
    "quora.com", "reddit.com", "linkedin.com", "twitter.com", "x.com",
    "tumblr.com", "medium.com", "threads.net",
)

# Demoted in Professional mode, but not removed (a forum thread can still help
# research), so the penalty has to be large enough to fall below the threshold.
HOST_PENALTIES = {
    "quora.com": 6.0,
    "reddit.com": 3.0,
    "linkedin.com": 2.0,
    "medium.com": 2.5,
    "wikipedia.org": 1.5,
    "articlesfactory.com": 4.0,
    "blogspot.com": 2.5,
    "wordpress.com": 2.0,
    # Review directories and listicle farms: useful to read, wrong to recommend
    # as "the tool". Official product pages must outrank them.
    "g2.com": 5.0,
    "capterra.com": 5.0,
    "capterra.in": 5.0,
    "getapp.com": 5.0,
    "softwareadvice.com": 5.0,
    "slant.co": 5.0,
    "trustradius.com": 5.0,
    "saasworthy.com": 5.0,
    "alternativeto.net": 4.0,
    "producthunt.com": 3.0,
    "techradar.com": 3.0,
    "pcmag.com": 3.0,
    "tomsguide.com": 3.0,
    "zapier.com": 2.0,
    "toolbox.com": 3.0,
}

# "10 best ... 2026" style pages: fine to read, bad to recommend as the answer.
LISTICLE_PATTERNS = (
    (r"\bbest\b", 2.0),
    (r"\btop\s*\d*\b", 2.0),
    (r"\bultimate guide\b", 2.5),
    (r"\bbuyer'?s guide\b", 2.0),
    (r"\blist of\b", 2.0),
    (r"\bguide\b", 1.5),
    (r"\breview(s|ed)?\b", 1.0),
    (r"\bvs\.?\b", 1.5),
    (r"\bhow to\b", 1.5),
    (r"\b(19|20)\d{2}\b", 0.8),
)

BLOG_PATH = re.compile(
    r"/(blog|blogs|article|articles|news|guide|guides|resource|resources|wiki|"
    r"forum|forums|community|thread|threads|topics?|tag|tags|category|categories)(/|$)",
    re.IGNORECASE,
)

# Personal mode is India-only: local.py resolves every place and PIN code through
# Nominatim with country=India, so a store priced in dollars on a foreign domain
# is not "near you" whatever Tavily thinks (it returned US dress shops for an
# Indian PIN code during testing).
#
# One list serves both signals: a domain suffix ("shop.co.uk") and the first
# folder of a plain .com storefront ("c-and-a.com/eu/...").
FOREIGN_REGIONS = (
    "us", "uk", "gb", "ca", "au", "nz", "eu", "de", "fr", "es", "it",
    "nl", "ae", "sg",
)
# Storefront folders that mean "the Indian shop", outranking any dollar sign in
# the snippet (a coupon like "$5 off" is not a US price).
INDIA_FOLDERS = ("in", "india")
INDIA_HOST = re.compile(r"(^|\.)[a-z0-9-]*india(\.[a-z0-9-]|$)", re.IGNORECASE)
FOREIGN_CURRENCY = re.compile(r"[$£€]\s?\d|\b(?:usd|gbp|eur)\b", re.IGNORECASE)
INDIAN_CURRENCY = re.compile(r"₹|\binr\b|\brupees?\b|\brs\.?\s?\d", re.IGNORECASE)

PERSONAL_INTENT = (
    "shop", "store", "buy", "order", "delivery", "deliver", "price", "book",
    "bakery", "customised", "customized", "personalised", "personalized",
    "online", "near", "florist", "bouquet", "gift",
)

PROFESSIONAL_INTENT = (
    "tool", "online", "download", "editor", "template", "templates", "pricing",
    "features", "app", "web", "free", "trial", "docs", "documentation",
)

# Score thresholds: below this a result is not worth showing.
MODE_MIN_SCORE = {"personal": 2.0, "professional": 1.0}
# Same host repeating itself crowds out better options.
MAX_PER_HOST = 2


class SearchError(RuntimeError):
    """Raised with a message that is safe to show to the user."""


# ---------------------------------------------------------------------------
# API key handling (never hardcoded, never logged)
# ---------------------------------------------------------------------------

def _api_key() -> str:
    """Read the Tavily key from the environment or Streamlit secrets."""
    load_dotenv()

    key = os.getenv("TAVILY_API_KEY", "").strip()
    if key:
        return key

    # Streamlit deployments usually keep the key in .streamlit/secrets.toml.
    try:
        import streamlit as st

        key = str(st.secrets.get("TAVILY_API_KEY", "") or "").strip()
    except Exception:  # no secrets file, or running outside Streamlit
        return ""
    return key


def is_configured() -> bool:
    """True when a Tavily API key is available."""
    return bool(_api_key())


# ---------------------------------------------------------------------------
# Query building
# ---------------------------------------------------------------------------

def _normalise_mode(mode: str) -> str:
    return mode if mode in MODES else "professional"


def _clean(text: str) -> str:
    return " ".join((text or "").split())


def build_query(mode: str, query: str, location: str = "") -> str:
    """Build the effective Tavily query for a mode.

    Tavily weights natural language, and long instruction blobs ("avoid blogs,
    prioritise product pages ...") mostly diluted the actual keywords.  Short,
    intent-carrying queries performed measurably better in testing: they
    returned real shops/tool pages instead of listicles.
    """
    mode = _normalise_mode(mode)
    base = _clean(query)
    if not base:
        return ""

    lowered = base.lower()

    if mode == "personal":
        # "near me" is useless once we know the city; the city does the work.
        base = re.sub(r"\bnear me\b", " ", base, flags=re.IGNORECASE)
        base = _clean(base)
        where = _clean(location)
        # Indian PIN codes are six digits. On their own Tavily geolocates them
        # randomly (a test with 585101 returned Adelaide florists), so the
        # country is added only for that shape of input.
        if where and "india" not in where.lower():
            where = f"{where} India"
        intent = "shop order online delivery price"
        return f"{base} {where} {intent}".strip() if where else f"{base} {intent}"

    # Professional: push towards the product/tool/resource page itself.
    if any(word in lowered for word in TOOL_WORDS):
        suffix = "online tool" if "free" in lowered else "online tool free"
    elif any(word in lowered for word in RESOURCE_WORDS):
        suffix = "official site free download"
    elif "free" in lowered:
        suffix = "official website"
    else:
        suffix = "official website free"
    return f"{base} {suffix}"


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _tokens(text: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(token) > 2 and token not in STOPWORDS
    }


def _location_tokens(location: str) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", (location or "").lower())
        if len(token) >= 3 or token.isdigit()
    }


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _url_key(url: str) -> str:
    return (url or "").strip().rstrip("/").lower().split("://")[-1].removeprefix("www.")


def _depth(url: str) -> int:
    path = urlparse(url).path.strip("/")
    return 0 if not path else path.count("/") + 1


def _folder(url: str) -> str:
    """First path folder as a market/locale code: /eu/... -> "eu", /en-in/ -> "in"."""
    first = urlparse(url).path.strip("/").split("/", 1)[0].lower()
    return first[3:] if first.startswith(("en-", "en_")) else first


def is_foreign_store(result: dict) -> bool:
    """True when a Personal-mode shop clearly sells to a non-Indian market.

    The word "India" is not proof of an Indian shop: a US dress seller listed an
    item called "India Bandage Top" with prices in USD.  The URL is the stronger
    signal, and within a plain .com only the first folder counts (a deeper /us/
    on an Indian page is not a market switch).  Prices settle the rest: dollars,
    euros or pounds with no rupee price mean the shop is not selling here.
    """
    url = result.get("url") or ""
    host = _host(url)
    folder = _folder(url)
    if host.endswith(".in") or folder in INDIA_FOLDERS or INDIA_HOST.search(host):
        return False
    if any(host.endswith("." + region) for region in FOREIGN_REGIONS):
        return True
    if folder in FOREIGN_REGIONS:
        return True
    text = f"{result.get('title') or ''} {result.get('content') or ''}"
    return not INDIAN_CURRENCY.search(text) and bool(FOREIGN_CURRENCY.search(text))


def _matches_host(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _host_penalty(host: str) -> float:
    for domain, penalty in HOST_PENALTIES.items():
        if _matches_host(host, domain):
            return penalty
    return 0.0


def score_result(
    result: dict,
    *,
    query_tokens: set[str],
    location_tokens: set[str],
    mode: str,
) -> float:
    """Score one Tavily result. Higher is better; negatives are demoted."""
    title = result.get("title") or ""
    url = result.get("url") or ""
    content = result.get("content") or ""
    title_l, url_l, content_l = title.lower(), url.lower(), content.lower()

    score = 0.0

    # 1. Does it talk about what was asked for?
    for token in query_tokens:
        if token in title_l or token in url_l:
            score += 2.0
        elif token in content_l:
            score += 0.75

    # 2. Is it local? (only meaningful for Personal)
    if location_tokens:
        if any(token in title_l or token in url_l for token in location_tokens):
            score += 6.0
        elif any(token in content_l for token in location_tokens):
            score += 2.0
        elif mode == "personal":
            score -= 2.5  # local mode, but this page mentions nowhere near you

    # 3. Buying/tool intent words.
    intent = PERSONAL_INTENT if mode == "personal" else PROFESSIONAL_INTENT
    intent_hits = sum(1 for word in intent if word in title_l or word in url_l)
    score += min(intent_hits * 0.6, 3.0)

    # 4. Landing/product pages beat deep blog posts.
    depth = _depth(url)
    if depth == 0:
        score += 2.0
    elif depth == 1:
        score += 1.0
    if BLOG_PATH.search(urlparse(url).path or ""):
        score -= 2.0

    # 5. Listicle/"best of" titles.
    penalty = sum(
        weight for pattern, weight in LISTICLE_PATTERNS if re.search(pattern, title_l)
    )
    score -= min(penalty, 4.0)

    # 5b. The tool's own page is the answer; a page that says "official" is
    # usually the vendor itself.
    if "official" in title_l or "official" in url_l:
        score += 1.5

    # 6. Host quality.
    score -= _host_penalty(_host(url))

    # 7. Very thin snippets are rarely useful.
    if len(content) < 80:
        score -= 2.0

    return score


def rank_results(
    results: list[dict],
    *,
    query: str,
    mode: str,
    location: str = "",
    max_results: int = DEFAULT_MAX_RESULTS,
) -> list[dict]:
    """Filter, de-duplicate and rank raw Tavily results for a mode."""
    mode = _normalise_mode(mode)
    query_tokens = _tokens(query)
    location_tokens = _location_tokens(location)
    min_score = MODE_MIN_SCORE[mode]

    seen: set[str] = set()
    per_host: dict[str, int] = {}
    ranked: list[tuple[float, dict]] = []

    for result in results or []:
        url = (result.get("url") or "").strip()
        if not url:
            continue

        key = _url_key(url)
        if not key or key in seen:
            continue

        host = _host(url)
        blocked_hosts = BLOCKED_PERSONAL_HOSTS if mode == "personal" else BLOCKED_HOSTS
        if any(_matches_host(host, blocked) for blocked in blocked_hosts):
            continue

        if per_host.get(host, 0) >= MAX_PER_HOST:
            continue

        # Personal mode: drop shops that only sell to another country.
        if mode == "personal" and is_foreign_store(result):
            LOGGER.info("dropped foreign store: %s", url)
            continue

        # Drop results that never mention the topic at all (search engines
        # sometimes pad with unrelated popular pages).
        if query_tokens and not query_tokens & _tokens(
            f"{result.get('title') or ''} {result.get('content') or ''}"
        ):
            continue

        result_score = score_result(
            result,
            query_tokens=query_tokens,
            location_tokens=location_tokens,
            mode=mode,
        )
        if result_score < min_score:
            continue

        seen.add(key)
        per_host[host] = per_host.get(host, 0) + 1
        ranked.append((result_score, result))

    ranked.sort(key=lambda item: (-item[0], (item[1].get("title") or "").lower()))

    return [
        {**result, "score": round(result_score, 2)}
        for result_score, result in ranked[:max_results]
    ]


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def search_web(
    query: str,
    mode: str = "professional",
    location: str = "",
    max_results: int = DEFAULT_MAX_RESULTS,
) -> list[dict]:
    """Search the web for a mode and return ranked results.

    Raises :class:`SearchError` when the key is missing or Tavily fails, so the
    UI can show something actionable instead of an empty list.
    """
    base_query = _clean(query)
    if not base_query:
        return []

    mode = _normalise_mode(mode)

    api_key = _api_key()
    if not api_key:
        raise SearchError(
            "Tavily API key not found. Add TAVILY_API_KEY to your .env file "
            "(or to .streamlit/secrets.toml) and restart the app."
        )

    try:
        from tavily import TavilyClient
    except ImportError as exc:  # pragma: no cover - dependency guard
        raise SearchError(
            "The tavily-python package is not installed. Run: pip install -r requirements.txt"
        ) from exc

    effective_query = build_query(mode, base_query, location)

    try:
        client = TavilyClient(api_key=api_key)
        response = client.search(
            query=effective_query,
            max_results=max_results,
            search_depth=SEARCH_DEPTH,
        )
    except Exception as exc:
        LOGGER.warning("Tavily search failed: %s", exc)
        raise SearchError(
            "The search service could not be reached. Check your connection "
            "and your Tavily API key, then try again."
        ) from exc

    raw_results = (response or {}).get("results") or []
    ranked = rank_results(
        raw_results,
        query=base_query,
        mode=mode,
        location=location,
        max_results=max_results,
    )

    LOGGER.info(
        "search mode=%s raw=%d ranked=%d", mode, len(raw_results), len(ranked)
    )
    return ranked
