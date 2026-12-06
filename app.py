"""Webnest - a two-mode search assistant.

Personal      real shops near a city/PIN (OpenStreetMap), with distance, hours
              and directions, plus online stores as a fallback
Professional  tools and resources from Tavily, enriched into comparable
              profiles with a summary, recommendations and a comparison table

Both modes share ``search.py`` but keep separate results, filters, pagination
and styling. Local discovery lives in ``local.py``, tool enrichment in
``enrich.py`` and interface translations in ``i18n.py``.
"""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
from pathlib import Path
from urllib.parse import quote, urlparse

import streamlit as st

import enrich
import i18n
import local
from search import SearchError, is_configured, search_web

APP_DIR = Path(__file__).resolve().parent
HISTORY_FILE = APP_DIR / "search_history.json"
BOOKMARKS_FILE = APP_DIR / "bookmarks.json"
HISTORY_LIMIT = 20
HISTORY_SHOWN = 4
BOOKMARK_LIMIT = 30
PAGE_SIZE = 5
PRO_PAGE_SIZE = 3
STORE_PAGE_SIZE = 4
LOCAL_RADIUS_KM = 6

# Developer-facing details (API status, AI-vs-rules badges, fallback notices)
# only appear when WEBNEST_DEBUG is set, so they never reach a normal visitor.
DEBUG = os.getenv("WEBNEST_DEBUG", "").strip().lower() in ("1", "true", "yes", "on")

SUGGESTIONS = {
    "Personal": [
        "Customised birthday cakes",
        "Personalised photo frames",
        "Birthday gift hampers",
        "Flower delivery",
        "Customised mugs",
        "Handmade gifts",
        "Chocolate bouquets",
    ],
    "Professional": [
        "Free PDF editors",
        "Free PPT makers",
        "AI tools for students",
        "Research paper websites",
        "Free presentation templates",
        "Python learning websites",
        "Online project resources",
    ],
}


def build_modes(lang: str) -> dict:
    """Mode configuration with the interface strings for ``lang``."""
    def t(key: str) -> str:
        return i18n.t(lang, key)

    return {
        "Personal": {
            "mode": "personal",
            "icon": "👤",
            "heading": t("personal.heading"),
            "blurb": t("personal.blurb"),
            "query_label": t("personal.query_label"),
            "query_placeholder": t("personal.query_placeholder"),
            "query_error": t("personal.query_error"),
            "needs_location": True,
            "location_label": t("personal.location_label"),
            "location_placeholder": t("personal.location_placeholder"),
            "location_error": t("personal.location_error"),
            "submit": t("personal.submit"),
            "spinner": t("personal.spinner"),
            "results_heading": t("personal.results_heading"),
            "results_note": t("personal.results_note"),
            "empty": t("personal.empty"),
            "suggestions": SUGGESTIONS["Personal"],
        },
        "Professional": {
            "mode": "professional",
            "icon": "💼",
            "heading": t("professional.heading"),
            "blurb": t("professional.blurb"),
            "query_label": t("professional.query_label"),
            "query_placeholder": t("professional.query_placeholder"),
            "query_error": t("professional.query_error"),
            "needs_location": False,
            "location_label": "",
            "location_placeholder": "",
            "location_error": "",
            "submit": t("professional.submit"),
            "spinner": t("professional.spinner"),
            "results_heading": t("professional.results_heading"),
            "results_note": t("professional.results_note"),
            "empty": t("professional.empty"),
            "suggestions": SUGGESTIONS["Professional"],
        },
    }


# ---------------------------------------------------------------------------
# STYLES
# ---------------------------------------------------------------------------

ASSETS = APP_DIR / "assets"
LOGO_FILE = ASSETS / "logo.svg"
THEME_FILES = {"Night": "theme-night.css", "Day": "theme-day.css"}


def inject_styles(theme: str) -> None:
    """Load the palette for ``theme`` plus the shared stylesheet."""
    palette = ASSETS / THEME_FILES.get(theme, THEME_FILES["Night"])
    css = palette.read_text(encoding="utf-8") + (ASSETS / "style.css").read_text(encoding="utf-8")
    st.markdown(f"<style>\n{css}\n</style>", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# THEME + LANGUAGE PERSISTENCE
# ---------------------------------------------------------------------------

THEME_KEY = "theme"
DEFAULT_THEME = "Night"
THEMES = ("Night", "Day")
LANG_NAME_KEY = "lang_name"


def theme_from_url() -> str:
    """The normalised ``?theme=`` value, or "" when absent or unknown."""
    try:
        value = st.query_params.get(THEME_KEY, "")
    except Exception:
        return ""
    if isinstance(value, (list, tuple)):
        value = value[-1] if value else ""
    name = str(value).strip().capitalize()
    return name if name in THEMES else ""


def init_theme() -> None:
    """A reload starts a fresh session, so restore the choice from the URL."""
    if THEME_KEY not in st.session_state:
        st.session_state[THEME_KEY] = theme_from_url() or DEFAULT_THEME


def sync_theme_url() -> None:
    """Mirror the switch into ``?theme=`` so a refresh keeps the same palette."""
    current = theme_from_url()
    chosen = st.session_state.get(THEME_KEY, DEFAULT_THEME)
    if current == chosen:
        return
    if not current and chosen == DEFAULT_THEME:
        return  # no need to write the default into the URL
    st.query_params[THEME_KEY] = chosen.lower()


def current_lang() -> str:
    """Language code for this run, taken from the sidebar switch."""
    name = st.session_state.get(LANG_NAME_KEY, "English")
    return i18n.LANGUAGES.get(name, i18n.DEFAULT_LANG)


# ---------------------------------------------------------------------------
# LOCAL FILES: HISTORY AND BOOKMARKS
# ---------------------------------------------------------------------------

def _read_json(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as file:
            return json.load(file)
    except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
        return None


def _write_json(path: Path, data) -> bool:
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(temp_path, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=4, ensure_ascii=False)
        os.replace(temp_path, path)
        return True
    except OSError:
        return False


def load_history() -> list[dict]:
    data = _read_json(HISTORY_FILE)
    if not isinstance(data, list):
        return []
    history = []
    for item in data:
        if not isinstance(item, dict):
            continue
        query = str(item.get("query", "")).strip()
        mode = item.get("mode")
        if query and mode in ("Personal", "Professional"):
            history.append({"query": query, "mode": mode})
    return history[:HISTORY_LIMIT]


def save_history(history: list[dict]) -> None:
    if not _write_json(HISTORY_FILE, history[:HISTORY_LIMIT]):
        st.session_state["history_error"] = "Could not save search history."


def add_history(query: str, mode: str) -> None:
    history = [
        item
        for item in load_history()
        if not (item["query"].lower() == query.lower() and item["mode"] == mode)
    ]
    history.insert(0, {"query": query, "mode": mode})
    save_history(history)


def clear_history() -> None:
    save_history([])


def load_bookmarks() -> list[dict]:
    data = _read_json(BOOKMARKS_FILE)
    if not isinstance(data, list):
        return []
    marks = []
    for item in data:
        if isinstance(item, dict) and str(item.get("url", "")).startswith("http"):
            marks.append(
                {
                    "title": str(item.get("title") or item["url"]),
                    "url": str(item["url"]),
                    "mode": str(item.get("mode") or "Personal"),
                }
            )
    return marks[:BOOKMARK_LIMIT]


def save_bookmarks(marks: list[dict]) -> None:
    if not _write_json(BOOKMARKS_FILE, marks[:BOOKMARK_LIMIT]):
        st.session_state["bookmark_error"] = "Could not save that bookmark."


def is_bookmarked(url: str) -> bool:
    return any(mark["url"] == url for mark in load_bookmarks())


def toggle_bookmark(title: str, url: str, mode: str) -> None:
    marks = load_bookmarks()
    if any(mark["url"] == url for mark in marks):
        marks = [mark for mark in marks if mark["url"] != url]
    else:
        marks.insert(0, {"title": title[:120], "url": url, "mode": mode})
    save_bookmarks(marks)


def clear_bookmarks() -> None:
    save_bookmarks([])


# ---------------------------------------------------------------------------
# MODE / HISTORY CALLBACKS
# ---------------------------------------------------------------------------

def select_history(mode: str, query: str) -> None:
    """Jump to the history item's own mode and prefill its search box.

    The mode switch is deferred through ``pending_mode`` so the radio, the
    active section and the visible card can never disagree for a run.
    """
    st.session_state["pending_mode"] = mode
    st.session_state[f"{i18n_mode(mode)}_query"] = query


def i18n_mode(mode: str) -> str:
    return "personal" if mode == "Personal" else "professional"


def select_suggestion(mode: str, suggestion: str) -> None:
    st.session_state[f"{i18n_mode(mode)}_query"] = suggestion


# ---------------------------------------------------------------------------
# FORMATTING HELPERS
# ---------------------------------------------------------------------------

def esc(value) -> str:
    return html.escape(str(value or ""), quote=True)


def shorten(text: str, limit: int = 165) -> str:
    """Clean a snippet and cut it on a sentence boundary where possible."""
    return enrich.clip_sentences(text, limit)


def safe_url(url: str) -> str:
    url = (url or "").strip()
    if urlparse(url).scheme not in ("http", "https"):
        return ""
    return url


def host_of(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def url_key(url: str) -> str:
    return hashlib.md5((url or "").encode("utf-8")).hexdigest()[:10]


VERY_FREE = (
    "free forever", "100% free", "completely free", "always free", "totally free",
    "free of cost", "no cost", "open source", "open-source", "no signup", "no sign up",
)
FREE_HINT = (
    "free plan", "free tier", "free version", "free to use", "free trial",
    "free account", "free download", "free online",
)
PAID_HINT = (
    "premium", "paid plan", "paid version", "pro plan", "subscription",
    "per month", "/month", "one-time payment", "license key", "pricing starts",
    "upgrade to", "starting at",
)
MONEY = re.compile(r"(?:[₹$€£]\s?\d[\d,]*)|(?:\b\d[\d,]*\s?(?:rs|rupees|inr)\b)", re.IGNORECASE)

PRICE_STYLES = {
    "Free": "rm-badge-free",
    "Freemium": "rm-badge-mid",
    "Paid": "rm-badge-paid",
    "Price listed": "rm-badge-mid",
    "Not indicated": "",
}


def pricing_label(title: str, content: str, mode: str) -> str:
    """Best-effort pricing indication from the title and snippet."""
    text = f"{title} {content}".lower()
    very_free = any(word in text for word in VERY_FREE)
    free_hint = any(word in text for word in FREE_HINT)
    paid = any(word in text for word in PAID_HINT)
    money = bool(MONEY.search(text))

    if "freemium" in text or (very_free and paid) or (free_hint and paid):
        return "Freemium"
    if very_free or free_hint:
        return "Free"
    if paid:
        return "Paid"
    if money and mode == "personal":
        return "Price listed"
    return "Not indicated"


def price_phrase(price: str) -> str:
    return {
        "Free": "free to use",
        "Freemium": "free tier available",
        "Paid": "paid tool",
        "Price listed": "price listed",
    }.get(price, "")


def why_line(result: dict, price: str, mode: str) -> str:
    """One short, honest line about why this result is shown."""
    bits = []
    if mode == "personal":
        bits.append("online store")
        if result.get("delivery_note"):
            bits.append(result["delivery_note"])
    else:
        phrase = price_phrase(price)
        if phrase:
            bits.append(phrase)
        if not urlparse(result.get("url", "")).path.strip("/"):
            bits.append("official homepage")
        if result.get("score"):
            bits.append(f"match {result['score']}")
    return " · ".join(bits)


def distance_text(km: float) -> str:
    if km < 1:
        return f"{max(50, round(km * 1000 / 50) * 50)} m"
    if km < 10:
        return f"{km:.1f} km"
    return f"{km:.0f} km"


CITY_LIST = (
    "chandigarh", "mumbai", "delhi", "new delhi", "bengaluru", "bangalore",
    "hyderabad", "chennai", "kolkata", "pune", "jaipur", "lucknow", "ahmedabad",
    "surat", "indore", "bhopal", "nagpur", "kochi", "cochin", "coimbatore",
    "mysore", "mysuru", "hubli", "belgaum", "belagavi", "kalaburagi", "gulbarga",
    "aurangabad", "nashik", "patna", "ranchi", "guwahati", "ludhiana",
    "amritsar", "varanasi", "agra", "meerut", "rajkot", "vadodara", "thane",
    "gurgaon", "gurugram", "noida", "faridabad", "dehradun", "jodhpur",
    "udaipur", "raipur", "bhubaneswar", "visakhapatnam", "vijayawada",
    "madurai", "thiruvananthapuram", "trivandrum", "kozhikode", "salem",
    "warangal", "guntur", "nellore", "jabalpur", "gwalior", "kota", "ajmer",
    "bareilly", "aligarh", "moradabad", "jalandhar", "shimla", "jammu",
    "srinagar", "kolhapur", "solapur", "akola", "amravati", "bilaspur",
)


def foreign_city(text: str, city: str) -> str:
    """A different Indian city named in the text, or "" when none/in the city."""
    lowered = (text or "").lower()
    own = (city or "").lower()
    for name in CITY_LIST:
        if name in lowered and name not in own and (not own or own not in name):
            return name.title()
    return ""


DELIVERY_CLAIM = re.compile(r"\b(deliver|delivery|shipping|ship|courier|dispatch)\w*\b", re.IGNORECASE)


def flag_stores(results: list[dict], city: str) -> list[dict]:
    """Label online stores: wrong-city pages and unverified delivery.

    "Delivery unverified" is only worth showing when the page actually promises
    delivery; a page that never mentions it needs no warning.
    """
    flagged = []
    for result in results:
        item = dict(result)
        text = f"{item.get('title', '')} {item.get('content', '')}"
        other = foreign_city(text, city)
        if other:
            item["delivery_note"] = f"outside {city}" if city else f"near {other}"
            item["wrong_city"] = other
        elif DELIVERY_CLAIM.search(text):
            item["delivery_note"] = "delivery unverified"
        flagged.append(item)
    flagged.sort(key=lambda item: bool(item.get("wrong_city")))
    return flagged


# ---------------------------------------------------------------------------
# RENDERING: SHARED
# ---------------------------------------------------------------------------

def logo_markup() -> str:
    try:
        return LOGO_FILE.read_text(encoding="utf-8")
    except OSError:
        return ""


SKELETON_HTML = """
<div class="rm-skel">
  <div class="rm-skel-rank"></div>
  <div class="rm-skel-body">
    <div class="rm-skel-line w60"></div>
    <div class="rm-skel-line w30"></div>
    <div class="rm-skel-line w90"></div>
    <div class="rm-skel-line w70"></div>
  </div>
</div>
"""

COPY_SCRIPT = """
<script>
(function () {
  var doc = window.parent.document;
  if (doc.__webnestCopyBound) { return; }
  doc.__webnestCopyBound = true;
  doc.addEventListener('click', function (event) {
    var button = event.target.closest('[data-copy]');
    if (!button) { return; }
    event.preventDefault();
    var value = button.getAttribute('data-copy');
    var label = button.getAttribute('data-label') || button.textContent;
    var done = function () {
      button.textContent = '\u2713';
      setTimeout(function () { button.textContent = label; }, 1400);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(value).then(done, done);
    } else { done(); }
  }, true);
})();
</script>
"""


def render_skeleton(count: int = 3) -> str:
    return SKELETON_HTML * count


def share_markup(url: str, title: str, lang: str) -> str:
    if not url:
        return ""
    whatsapp = "https://wa.me/?text=" + quote(f"{title} - {url}")
    return (
        f'<span class="rm-share">'
        f'<a class="rm-share-btn" href="{esc(whatsapp)}" target="_blank" '
        f'rel="noopener noreferrer">{esc(i18n.t(lang, "ui.whatsapp"))}</a>'
        f'<button type="button" class="rm-share-btn rm-copy" '
        f'data-copy="{esc(url)}" data-label="{esc(i18n.t(lang, "ui.copy_link"))}">'
        f'{esc(i18n.t(lang, "ui.copy_link"))}</button>'
        f"</span>"
    )


def render_header() -> None:
    st.markdown(
        f"""
<div class="rm-header">
  <div class="rm-logo">{logo_markup()}</div>
  <div class="rm-brand">
    <div class="rm-brand-top">
      <h1>Webnest</h1>
      <span class="rm-tag">Personal &amp; Professional</span>
    </div>
    <p>Personal finds real shops near you, or professional tools compared side by side.</p>
  </div>
</div>
""",
        unsafe_allow_html=True,
    )


def render_banner(cfg: dict) -> None:
    st.markdown(
        f"""
<div class="rm-banner rm-{cfg['mode']}">
  <div class="rm-banner-text">
    <h2>{esc(cfg['heading'])}</h2>
    <p>{esc(cfg['blurb'])}</p>
  </div>
</div>
""",
        unsafe_allow_html=True,
    )


def render_settings_bar(lang: str) -> None:
    """Compact settings block (appearance only) at the bottom of the sidebar."""
    t = lambda key: i18n.t(lang, key)

    with st.container(key="rm_settings"):
        st.markdown(
            f'<div class="rm-settings-label">\u2699 {esc(t("ui.settings"))}</div>',
            unsafe_allow_html=True,
        )
        st.radio(t("ui.appearance"), THEMES, key=THEME_KEY, horizontal=True)
        sync_theme_url()


def render_sidebar(lang: str) -> None:
    t = lambda key, **fmt: i18n.t(lang, key, **fmt)

    with st.sidebar:
        st.markdown(f'<div class="rm-side-title">{esc(t("ui.history"))}</div>', unsafe_allow_html=True)

        history = load_history()
        if st.session_state.get("history_error"):
            st.warning(st.session_state.pop("history_error"))

        if history:
            shown_history = history[:HISTORY_SHOWN]
            with st.container(key="rm_history"):
                for index, item in enumerate(shown_history):
                    icon = "\U0001F464" if item["mode"] == "Personal" else "\U0001F4BC"
                    st.button(
                        f"{icon} {shorten(item['query'], 22)}",
                        key=f"history_{index}",
                        on_click=select_history,
                        args=(item["mode"], item["query"]),
                        help=item["query"],
                    )
            st.caption(t("ui.history_count", n=len(shown_history), limit=HISTORY_LIMIT))
            st.button(t("ui.clear_history"), key="clear_history", on_click=clear_history)
        else:
            st.caption(t("ui.history_empty"))

        st.divider()
        st.markdown(f'<div class="rm-side-title">{esc(t("ui.bookmarks"))}</div>', unsafe_allow_html=True)

        marks = load_bookmarks()
        if st.session_state.get("bookmark_error"):
            st.warning(st.session_state.pop("bookmark_error"))

        if marks:
            for index, mark in enumerate(marks[:8]):
                st.markdown(
                    f'<a class="rm-bm" href="{esc(mark["url"])}" target="_blank" '
                    f'rel="noopener noreferrer">{esc(mark["title"][:70])}</a>',
                    unsafe_allow_html=True,
                )
            st.button(t("ui.clear_bookmarks"), key="clear_bookmarks", on_click=clear_bookmarks)
        else:
            st.caption(t("ui.bookmarks_empty"))

        st.divider()
        render_settings_bar(lang)

        if DEBUG:
            st.divider()
            st.caption(t("ui.api_ok") if is_configured() else t("ui.api_missing"))
            st.caption(t("ui.local_ok"))
            provider = enrich.llm_provider()[0]
            st.caption(f"AI profiles: {provider or 'off'}")


def render_suggestions(cfg: dict, lang: str) -> None:
    matches = cfg["suggestions"][:4]
    if not matches:
        return

    st.caption(i18n.t(lang, "ui.try_one"))
    with st.container(key="rm_suggestions"):
        columns = st.columns(len(matches))
        for index, suggestion in enumerate(matches):
            with columns[index]:
                st.button(
                    suggestion,
                    key=f"{cfg['mode']}_suggestion_{index}",
                    on_click=select_suggestion,
                    args=("Personal" if cfg["mode"] == "personal" else "Professional", suggestion),
                )


# ---------------------------------------------------------------------------
# RENDERING: CARDS
# ---------------------------------------------------------------------------

def card_badge(price: str) -> str:
    style = PRICE_STYLES.get(price, "")
    if not style:  # no price data: no badge at all
        return ""
    return f'<span class="rm-badge {style}">{esc(price)}</span>'


def render_card(number: int, result: dict, cfg: dict, lang: str) -> None:
    """One web result card (used for online stores and professional tools)."""
    mode = cfg["mode"]
    url = safe_url(result.get("url", ""))
    host = host_of(url)
    title = esc(enrich.clean_text(result.get("title")) or host or "Untitled result")
    price = result.get("price") or pricing_label(
        result.get("title", ""), result.get("content", ""), mode
    )
    badge = card_badge(price)

    title_html = (
        f'<a class="rm-card-title" href="{esc(url)}" target="_blank" rel="noopener noreferrer">{title}</a>'
        if url
        else f'<span class="rm-card-title">{title}</span>'
    )

    snippet = shorten(result.get("content", ""), 240)
    snippet_html = f'<p class="rm-snippet">{esc(snippet)}</p>' if snippet else ""

    favicon = ""
    if host:
        favicon = (
            f'<img class="rm-fav" alt="" src="https://www.google.com/s2/favicons?domain={quote(host)}&sz=64" '
            f"onerror=\"this.style.display='none'\">"
        )

    chips = ""
    if result.get("wrong_city"):
        chips = (
            f'<span class="rm-chip rm-chip-warn">'
            f'{esc(i18n.t(lang, "ui.outside_city", city=result["wrong_city"]))}</span>'
        )
    elif mode == "personal" and result.get("delivery_note"):
        chips = f'<span class="rm-chip">{esc(i18n.t(lang, "ui.delivery_unverified"))}</span>'

    footer_links = (
        f'<a class="rm-open" href="{esc(url)}" target="_blank" rel="noopener noreferrer">'
        f'{esc(i18n.t(lang, "ui.website"))} ↗</a>'
        if url
        else ""
    )
    why = why_line(result, price, mode)

    # One unbroken markup string: indented or blank interpolated lines make
    # markdown parse the rest as a code block, which leaked raw tags on screen.
    card = (
        f'<div class="rm-card rm-{mode}"><div class="rm-card-top">'
        f'<div class="rm-rank">{number:02d}</div>'
        f'<div class="rm-card-text">{title_html}'
        f'<div class="rm-host">{favicon}<span>{esc(host) or "website"}</span></div>'
        f'{snippet_html}<div class="rm-chips">{chips}</div></div>'
        f'{badge}</div>'
        f'<div class="rm-why"><span>{esc(i18n.t(lang, "ui.why"))}</span> {esc(why)}</div>'
        f'<div class="rm-card-foot">{footer_links}'
        f'{share_markup(url, enrich.clean_text(result.get("title", "")), lang)}</div></div>'
    )
    st.markdown(card, unsafe_allow_html=True)


def render_shop_card(number: int, shop: dict, place: dict, lang: str) -> None:
    """One real shop from OpenStreetMap: distance, rating, hours, phone, map."""
    t = lambda key, **fmt: i18n.t(lang, key, **fmt)
    maps = f"https://www.google.com/maps/dir/?api=1&destination={shop['lat']},{shop['lon']}"
    website = safe_url(shop.get("website", ""))
    link = website or maps
    title = esc(shop["name"])
    address = esc(shop.get("address") or t("ui.address_unknown"))
    phone = shop.get("phone") or ""

    chips = [f'<span class="rm-chip">{esc(t("ui.distance", km=distance_text(shop["distance_km"])))}</span>']
    chips.append(f'<span class="rm-chip">{esc(t("ui.in_city", city=place.get("city") or place.get("label") or ""))}</span>')

    if shop.get("rating"):
        count = shop.get("rating_count") or 0
        label = t("ui.rating", rating=f"{shop['rating']:.1f}")
        chips.append(f'<span class="rm-chip rm-chip-star">★ {esc(label)}' + (f" ({count})" if count else "") + "</span>")

    state = shop.get("open_now") or shop.get("hours_state") or ""
    if state == "Open":
        chips.append(f'<span class="rm-chip rm-chip-open">{esc(t("ui.open_now"))}</span>')
    elif state == "Closed":
        chips.append(f'<span class="rm-chip rm-chip-closed">{esc(t("ui.closed"))}</span>')

    meta_rows = [f'<div class="rm-shop-row"><span>📍</span>{address}</div>']
    if phone:
        digits = re.sub(r"[^\d+]", "", phone)
        meta_rows.append(
            f'<div class="rm-shop-row"><span>☎</span>'
            f'<a href="tel:{esc(digits)}">{esc(phone)}</a></div>'
        )
    else:
        meta_rows.append(
            f'<div class="rm-shop-row rm-dim"><span>☎</span>{esc(t("ui.phone_unlisted"))}</div>'
        )
    hours = shop.get("hours") or ""
    meta_rows.append(
        f'<div class="rm-shop-row{" rm-dim" if not hours else ""}"><span>🕒</span>'
        f'{esc(t("ui.hours", hours=hours) if hours else t("ui.hours_unknown"))}</div>'
    )

    why_bits = [t("ui.distance", km=distance_text(shop["distance_km"]))]
    if shop.get("rating"):
        why_bits.append(t("ui.rating", rating=f"{shop['rating']:.1f}"))
    if state:
        why_bits.append(t("ui.open_now") if state == "Open" else t("ui.closed"))

    st.markdown(
        f"""
<div class="rm-card rm-personal rm-shop">
  <div class="rm-card-top">
    <div class="rm-rank">{number:02d}</div>
    <div class="rm-card-text">
      <a class="rm-card-title" href="{esc(link)}" target="_blank" rel="noopener noreferrer">{title}</a>
      <div class="rm-chips">{''.join(chips)}</div>
      <div class="rm-shop-meta">{''.join(meta_rows)}</div>
    </div>
  </div>
  <div class="rm-why"><span>{esc(t("ui.why"))}</span> {esc(" · ".join(why_bits))}</div>
  <div class="rm-card-foot">
    <a class="rm-open" href="{esc(maps)}" target="_blank" rel="noopener noreferrer">{esc(t("ui.directions"))} ↗</a>
    {share_markup(maps, shop["name"], lang)}
  </div>
</div>
""",
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------------------
# RENDERING: PROFESSIONAL EXTRAS
# ---------------------------------------------------------------------------

def comparison_table(profiles: list[dict], lang: str, expanded: bool = False) -> str:
    """Collapsible price/feature table; three bullet features per site."""
    t = lambda key: i18n.t(lang, key)

    def price_cell(profile: dict) -> str:
        price = profile.get("price") or "Unknown"
        return card_badge(price) or f"<span class='rm-cmp-plain'>{esc(price)}</span>"

    def features_cell(profile: dict) -> str:
        points = [shorten(item, 44) for item in (profile.get("features") or [])]
        points = [point for point in points if point][:2]
        if not points:
            return "—"
        items = "".join(f"<li>{esc(point)}</li>" for point in points)
        return f"<ul class='rm-cmp-points'>{items}</ul>"

    rows = "".join(
        f"<tr><td class='rm-cmp-name'>{esc(profile['name'])}</td>"
        f"<td>{price_cell(profile)}</td>"
        f"<td>{esc(shorten(profile.get('best_for') or '', 46) or '—')}</td>"
        f"<td>{features_cell(profile)}</td>"
        f"<td>{esc(shorten('; '.join(profile.get('limitations') or []), 58) or '—')}</td></tr>"
        for profile in profiles
    )
    return (
        '<details class="rm-cmp-drop"' + (" open" if expanded else "") + ">"
        f'<summary>{esc(t("ui.compare_table"))}'
        f'<span class="rm-cmp-count">{len(profiles)}</span></summary>'
        '<div class="rm-table-wrap"><table class="rm-compare"><thead><tr>'
        f"<th>{esc(t('ui.tool'))}</th><th>{esc(t('ui.price_type'))}</th>"
        f"<th>{esc(t('ui.best_for'))}</th><th>{esc(t('ui.features'))}</th>"
        f"<th>{esc(t('ui.limits'))}</th>"
        f"</tr></thead><tbody>{rows}</tbody></table></div></details>"
    )


def render_pro_card(number: int, result: dict, profile: dict, cfg: dict, lang: str) -> None:
    url = safe_url(result.get("url", ""))
    host = host_of(url)
    price = profile.get("price") or "Unknown"
    badge = card_badge(price) if price in PRICE_STYLES else ""

    # One short line per site: the card carries the summary and the link only.
    snippet = shorten(result.get("content", ""), 120)
    snippet_html = f'<p class="rm-snippet">{esc(snippet)}</p>' if snippet else ""

    title_html = (
        f'<a class="rm-card-title" href="{esc(url)}" target="_blank" rel="noopener noreferrer">'
        f'{esc(profile["name"])}</a>'
        if url
        else f'<span class="rm-card-title">{esc(profile["name"])}</span>'
    )

    card = (
        f'<div class="rm-card rm-professional"><div class="rm-card-top">'
        f'<div class="rm-rank">{number:02d}</div>'
        f'<div class="rm-card-text">{title_html}'
        f'<div class="rm-host"><span>{esc(host) or "website"}</span></div>'
        f'{snippet_html}</div>'
        f'{badge}</div>'
        f'<div class="rm-why"><span>{esc(i18n.t(lang, "ui.why"))}</span> '
        f'{esc(why_line(result, price, "professional"))}</div>'
        f'<div class="rm-card-foot">'
        f'<a class="rm-open" href="{esc(url)}" target="_blank" rel="noopener noreferrer">'
        f'{esc(i18n.t(lang, "ui.website"))} ↗</a>'
        f'{share_markup(url, profile["name"], lang)}</div></div>'
    )
    st.markdown(card, unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# SEARCH EXECUTION
# ---------------------------------------------------------------------------

# Bump this whenever search.py's query building or ranking changes: the cached
# result sets are otherwise served for 30 minutes and hide the fix.
SEARCH_CACHE_VERSION = 3


@st.cache_data(ttl=1800, show_spinner=False)
def cached_search(query: str, mode: str, location: str, version: int = SEARCH_CACHE_VERSION) -> list[dict]:
    """Repeat searches are served from memory for 30 minutes."""
    return search_web(query, mode=mode, location=location)


@st.cache_data(ttl=1800, show_spinner=False)
def cached_local(item: str, location: str, radius_km: int):
    return local.search_local(item, location, radius_km)


@st.cache_data(ttl=1800, show_spinner=False)
def cached_enrich(query: str, results: list[dict]):
    return enrich.enrich(results, query)


def run_personal(cfg: dict, query: str, location: str) -> None:
    problem = local.validate_location(location)
    if problem:
        st.error(problem)
        return

    placeholder = st.empty()
    placeholder.markdown(render_skeleton(3), unsafe_allow_html=True)

    try:
        place, shops = cached_local(query, location, LOCAL_RADIUS_KM)
    except local.LocalError as exc:
        placeholder.empty()
        st.error(str(exc))
        return
    except Exception as exc:  # never crash the page for one search
        placeholder.empty()
        st.error(f"Local search failed unexpectedly: {exc}")
        return

    stores: list[dict] = []
    try:
        stores = cached_search(query, mode="personal", location=place.get("city") or location)
    except Exception:
        stores = []  # the map result is still useful without the web fallback

    placeholder.empty()

    st.session_state["personal_bundle"] = {
        "place": place,
        "shops": shops,
        "stores": flag_stores(stores[:10], place.get("city") or ""),
        "radius_km": place.get("radius_km") or LOCAL_RADIUS_KM,
        "query": query,
        "location": location,
    }
    st.session_state["personal_results"] = stores

    # Fresh search: reset the filters to values that always fit this result set.
    max_km = max(1, math.ceil(max((shop["distance_km"] for shop in shops), default=1)))
    st.session_state["personal_max_km"] = max_km
    st.session_state["personal_min_rating"] = 0.0
    st.session_state["personal_price"] = []
    st.session_state["personal_shops_page"] = 0
    st.session_state["personal_stores_page"] = 0

    add_history(query, "Personal")


def run_professional(cfg: dict, query: str) -> None:
    placeholder = st.empty()
    placeholder.markdown(render_skeleton(3), unsafe_allow_html=True)

    with st.spinner(cfg["spinner"]):
        try:
            results = cached_search(query, mode="professional", location="")
        except SearchError as exc:
            placeholder.empty()
            st.error(str(exc))
            return
        except Exception as exc:
            placeholder.empty()
            st.error(f"Search failed unexpectedly: {exc}")
            return
        profiles, used_ai = cached_enrich(query, results)

    placeholder.empty()

    st.session_state["professional_results"] = results
    st.session_state["professional_profiles"] = profiles
    st.session_state["professional_ai"] = used_ai
    # Never write to the widget key: the form's text_input already owns it in
    # this run, and Streamlit refuses to change a keyed widget after creation.
    st.session_state["professional_query_used"] = query
    st.session_state["professional_page"] = 0
    st.session_state["compare_show"] = False
    st.session_state["professional_price"] = []

    add_history(query, "Professional")


# ---------------------------------------------------------------------------
# RENDERING: RESULTS
# ---------------------------------------------------------------------------

def render_personal_results(cfg: dict, lang: str) -> None:
    t = lambda key, **fmt: i18n.t(lang, key, **fmt)
    bundle = st.session_state.get("personal_bundle")
    if not bundle:
        return

    place = bundle["place"]
    shops = bundle.get("shops") or []
    stores = bundle.get("stores") or []
    city = place.get("city") or place.get("label") or ""

    if shops:
        distances = [shop["distance_km"] for shop in shops]
        cap = max(1, math.ceil(max(distances)))
        if st.session_state.get("personal_max_km") is None:
            st.session_state["personal_max_km"] = cap

        with st.expander(t("ui.filters"), expanded=False):
            columns = st.columns(3)
            with columns[0]:
                max_km = st.slider(t("ui.max_distance") + " (km)", 1, cap, key="personal_max_km")
            ratings = [shop["rating"] for shop in shops if shop.get("rating")]
            min_rating = 0.0
            if ratings:
                with columns[1]:
                    min_rating = st.slider(t("ui.min_rating"), 0.0, 5.0, step=0.5, key="personal_min_rating")
            price_choice: list[str] = []
            if stores:
                known = sorted({shop_price for shop_price in (
                    pricing_label(item.get("title", ""), item.get("content", ""), "personal")
                    for item in stores
                )})
                with columns[2]:
                    price_choice = st.multiselect(
                        t("ui.price"), known, key="personal_price", placeholder=t("ui.all_prices")
                    )

        visible = [
            shop
            for shop in shops
            if shop["distance_km"] <= max_km
            and (not ratings or not shop.get("rating") or shop["rating"] >= min_rating)
        ]

        meta = f"{len(visible)} {t('ui.results')} · {t('personal.results_note')} · {city}"
        st.markdown(
            f"""
<div class="rm-results-head">
  <span class="rm-results-title">{esc(t('ui.local_source'))}</span>
  <span class="rm-results-meta">{esc(meta)}</span>
</div>
""",
            unsafe_allow_html=True,
        )

        if visible:
            pages = max(1, math.ceil(len(visible) / PAGE_SIZE))
            page = min(max(0, int(st.session_state.get("personal_shops_page", 0))), pages - 1)
            st.session_state["personal_shops_page"] = page
            start = page * PAGE_SIZE
            shown_shops = visible[start:start + PAGE_SIZE]
            for offset, shop in enumerate(shown_shops):
                render_shop_card(start + offset + 1, shop, place, lang)
            render_page_nav(
                "shops", "personal_shops_page", page, pages,
                start + 1, start + len(shown_shops), len(visible), lang,
            )
    if stores:
        price_choice = st.session_state.get("personal_price") or []
        shown = [
            item
            for item in stores
            if not price_choice
            or pricing_label(item.get("title", ""), item.get("content", ""), "personal") in price_choice
        ]
        pages = max(1, math.ceil(len(shown) / STORE_PAGE_SIZE))
        page = min(max(0, int(st.session_state.get("personal_stores_page", 0))), pages - 1)
        st.session_state["personal_stores_page"] = page
        start = page * STORE_PAGE_SIZE
        page_items = shown[start:start + STORE_PAGE_SIZE]
        with st.expander(f"{t('ui.online_stores')} ({len(shown)})", expanded=not shops):
            st.caption(t("ui.online_note"))
            for offset, item in enumerate(page_items):
                render_card(start + offset + 1, item, cfg, lang)
            render_page_nav(
                "stores", "personal_stores_page", page, pages,
                start + 1, start + len(page_items), len(shown), lang,
            )


def render_professional_results(cfg: dict, lang: str) -> None:
    t = lambda key, **fmt: i18n.t(lang, key, **fmt)
    results = st.session_state.get("professional_results")
    if results is None:
        return

    profiles = st.session_state.get("professional_profiles") or []

    if not results:
        st.info(cfg["empty"])
        return

    pairs = list(zip(results, profiles))

    st.markdown(
        f'<div class="rm-subhead">{esc(t("ui.top_tools", n=min(PRO_PAGE_SIZE, len(pairs))))}</div>',
        unsafe_allow_html=True,
    )
    st.markdown(comparison_table(profiles[:PRO_PAGE_SIZE], lang), unsafe_allow_html=True)

    prices = [profile["price"] for profile in profiles]
    options = [name for name in ("Free", "Freemium", "Paid", "Unknown") if name in prices]
    chosen_prices = st.multiselect(
        t("ui.price"), options, key="professional_price", placeholder=t("ui.all_prices")
    )
    filtered = [
        pair for pair in pairs if not chosen_prices or pair[1]["price"] in chosen_prices
    ]

    meta = f"{len(filtered)} {t('ui.results')} · {cfg['results_note']}"
    st.markdown(
        f"""
<div class="rm-results-head">
  <span class="rm-results-title">{esc(cfg['results_heading'])}</span>
  <span class="rm-results-meta">{esc(meta)}</span>
</div>
""",
        unsafe_allow_html=True,
    )

    pages = max(1, math.ceil(len(filtered) / PRO_PAGE_SIZE))
    page = min(max(0, int(st.session_state.get("professional_page", 0))), pages - 1)
    st.session_state["professional_page"] = page
    start = page * PRO_PAGE_SIZE
    visible = filtered[start:start + PRO_PAGE_SIZE]

    checked_profiles: list[dict] = []
    for offset, (result, profile) in enumerate(visible):
        number = start + offset + 1
        # Full-width card; its controls sit in one short row underneath.
        render_pro_card(number, result, profile, cfg, lang)
        url = safe_url(result.get("url", ""))
        saved = is_bookmarked(url) if url else False
        compare_column, save_column, _ = st.columns([1.2, 1, 4.8], gap="small")
        with compare_column:
            checked = st.checkbox(
                t("ui.compare"),
                key=f"cmp_{url_key(result.get('url', ''))}",
                help=t("ui.compare"),
            )
        with save_column:
            if url:
                st.button(
                    "★" if saved else "☆",
                    key=f"bm_{url_key(url)}",
                    on_click=toggle_bookmark,
                    args=(profile["name"], url, "Professional"),
                    help=t("ui.saved") if saved else t("ui.save"),
                )
        if checked:
            checked_profiles.append(profile)

    render_page_nav(
        "professional", "professional_page", page, pages,
        start + 1, start + len(visible), len(filtered), lang,
    )

    if st.button(t("ui.compare_selected"), key="compare_button"):
        st.session_state["compare_show"] = True

    if st.session_state.get("compare_show"):
        if len(checked_profiles) < 2:
            st.warning(t("ui.compare_too_few"))
        else:
            st.markdown(
                f'<div class="rm-subhead">{esc(t("ui.compare_title"))}</div>',
                unsafe_allow_html=True,
            )
            st.markdown(comparison_table(checked_profiles, lang), unsafe_allow_html=True)


def shift_page(key: str, delta: int) -> None:
    st.session_state[key] = max(0, st.session_state.get(key, 0) + delta)


def render_page_nav(prefix: str, key: str, page: int, pages: int,
                    first: int, last: int, total: int, lang: str) -> None:
    """The shared < Previous | Page x of y · results a-b of n | Next > row."""
    if pages <= 1:
        return
    previous, middle, following = st.columns([1, 3, 1])
    with previous:
        st.button(
            i18n.t(lang, "ui.prev"), key=f"{prefix}_prev", on_click=shift_page,
            args=(key, -1), disabled=page == 0,
        )
    with middle:
        st.markdown(
            f'<div class="rm-pageinfo">'
            f'{esc(i18n.t(lang, "ui.page", page=page + 1, pages=pages, first=first, last=last, total=total))}'
            f"</div>",
            unsafe_allow_html=True,
        )
    with following:
        st.button(
            i18n.t(lang, "ui.next"), key=f"{prefix}_next", on_click=shift_page,
            args=(key, 1), disabled=page >= pages - 1,
        )


# ---------------------------------------------------------------------------
# MODE SHELL
# ---------------------------------------------------------------------------

def render_mode(cfg: dict, lang: str) -> None:
    mode = cfg["mode"]
    render_banner(cfg)
    render_suggestions(cfg, lang)

    with st.form(key=f"{mode}_form", border=False):
        if cfg["needs_location"]:
            query_column, location_column = st.columns([1.7, 1])
            with query_column:
                query = st.text_input(
                    cfg["query_label"], key=f"{mode}_query", placeholder=cfg["query_placeholder"]
                )
            with location_column:
                location = st.text_input(
                    cfg["location_label"], key=f"{mode}_location",
                    placeholder=cfg["location_placeholder"],
                )
        else:
            query = st.text_input(
                cfg["query_label"], key=f"{mode}_query", placeholder=cfg["query_placeholder"]
            )
            location = ""

        submitted = st.form_submit_button(
            cfg["submit"], type="primary", disabled=not is_configured()
        )

    if submitted:
        if not (query or "").strip():
            st.warning(cfg["query_error"])
        elif cfg["needs_location"] and not (location or "").strip():
            st.warning(cfg["location_error"])
        elif cfg["needs_location"]:
            run_personal(cfg, query.strip(), location.strip())
        else:
            run_professional(cfg, query.strip())

    if mode == "personal":
        render_personal_results(cfg, lang)
    else:
        render_professional_results(cfg, lang)


# ---------------------------------------------------------------------------
# PAGE
# ---------------------------------------------------------------------------

st.set_page_config(
    page_title="Webnest",
    page_icon=str(LOGO_FILE) if LOGO_FILE.is_file() else "🔎",
    layout="wide",
    initial_sidebar_state="expanded",
)

init_theme()
inject_styles(st.session_state.get(THEME_KEY, DEFAULT_THEME))
st.iframe(COPY_SCRIPT, height=1)

LANG = current_lang()
MODES = build_modes(LANG)
render_header()

if not is_configured():
    st.error(
        "Tavily API key not found. Create a `.env` file next to `app.py` with "
        "`TAVILY_API_KEY=your_key`, or put the key in `.streamlit/secrets.toml`, "
        "then restart the app. See `.env.example`."
    )

# One source of truth for the section: history clicks set pending_mode, which is
# applied before the radio exists, and the rendered section always reads back
# session state instead of the widget's return value.
if st.session_state.get("mode") not in MODES:
    st.session_state["mode"] = "Personal"
pending_mode = st.session_state.pop("pending_mode", None)
if pending_mode in MODES:
    st.session_state["mode"] = pending_mode

st.radio(
    "Choose a section",
    list(MODES.keys()),
    horizontal=True,
    label_visibility="collapsed",
    key="mode",
)
ACTIVE_MODE = st.session_state.get("mode", "Personal")
if ACTIVE_MODE not in MODES:
    ACTIVE_MODE = "Personal"

render_sidebar(LANG)
render_mode(MODES[ACTIVE_MODE], LANG)
