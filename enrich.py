"""Turn raw Professional search results into comparable tool profiles.

If an ``OPENAI_API_KEY`` is configured, an OpenAI-compatible chat endpoint
extracts name / price / features / limitations / best-for for each tool. When
no key is available (or the call fails) the same fields are derived from the
page text with rules, so the comparison table, the summary and the
recommendations always work.
"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import urlparse

import requests

OPENAI_URL = "https://api.openai.com/v1/chat/completions"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gpt-4o-mini"
GROQ_MODEL = "llama-3.3-70b-versatile"
GEMINI_MODEL = "gemini-2.0-flash"

MARKDOWN_NOISE = re.compile(
    r"(#+\s*|\*{1,3}|_{2,}|`{1,3}|\[\d+\]|\s\|{1,2}\s|^\s*[-*•]\s*)"
)
BRACKET_CITE = re.compile(r"\[\d+(?:,\s*\d+)*\]")
# Scraped leftovers: "[...]", "[Read more]", "(Source: ...)", dangling "...".
BRACKET_JUNK = re.compile(
    r"\[\s*(?:\.\.\.|…|read more|more|source|image|photo|advertisement|ad)?\s*\]"
    r"|\(\s*(?:source|image|photo)\s*:[^)]*\)"
    r"|\bread more\b\.*",
    re.IGNORECASE,
)
ELLIPSIS_JUNK = re.compile(r"(?:\.{3,}|…)\s*(?=$|\s*[-|])")
SPACE = re.compile(r"\s+")
MISSING_SPACE = re.compile(r"(?<=[a-z])([.,;:!?])(?=[A-Z])")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")

FREE_WORDS = ("free", "open source", "open-source", "no cost", "free forever", "100% free")
PAID_WORDS = ("premium", "paid", "subscription", "pro plan", "upgrade", "per month", "/month", "license")
FREEMIUM_WORDS = ("freemium", "free tier", "free plan", "free version", "free trial", "limited free")

FEATURE_WORDS = (
    "convert", "edit", "export", "import", "merge", "compress", "sign", "annotate",
    "ocr", "template", "collaborat", "ai ", "summar", "translate", "cloud", "sync",
    "offline", "batch", "drag", "watermark", "citation", "plagiar", "presentation",
    "slide", "pdf", "ppt", "ocr", "form", "fill", "share", "api",
)
LIMIT_WORDS = (
    "but ", "however", "limit", "watermark", "requires sign", "sign-up required",
    "ads", "ad-supported", "no free", "paid only", "not free", "restricted",
    "only 3", "per day", "trial only", "no offline",
)
STUDENT_WORDS = (
    "student", "education", "school", "college", "university", "research",
    "citation", "thesis", "notes", "study", "academic", "template", "plagiarism",
)


def clean_text(text: str) -> str:
    """Strip markdown rubble (##, **, [6], pipes, bullets) from a snippet."""
    value = str(text or "")
    value = BRACKET_CITE.sub(" ", value)
    value = BRACKET_JUNK.sub(" ", value)
    value = MARKDOWN_NOISE.sub(" ", value)
    value = value.replace("&nbsp;", " ").replace("\u00a0", " ")
    value = ELLIPSIS_JUNK.sub("", value)
    value = MISSING_SPACE.sub(r"\1 ", value)  # "free.Great" -> "free. Great"
    return SPACE.sub(" ", value).strip(" -–—|¶·")


def clip_sentences(text: str, limit: int = 165) -> str:
    """Clean a snippet, cut on a sentence boundary where one fits."""
    value = clean_text(text)
    if len(value) <= limit:
        return value

    kept = ""
    for sentence in SENTENCE_END.split(value):
        candidate = f"{kept} {sentence}".strip() if kept else sentence
        if len(candidate) > limit:
            break
        kept = candidate
    if len(kept) >= max(40, limit // 3):
        return kept.rstrip(" ,;:")

    cut = value[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:")
    return (cut or value[: limit - 1]) + "…"


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+", clean_text(text))
    return [part.strip(" -–—|") for part in parts if len(part.strip()) > 25]


def price_type(title: str, content: str) -> str:
    text = f"{title} {content}".lower()
    free = any(word in text for word in FREE_WORDS)
    paid = any(word in text for word in PAID_WORDS)
    freemium = any(word in text for word in FREEMIUM_WORDS)
    if freemium or (free and paid):
        return "Freemium"
    if free:
        return "Free"
    if paid:
        return "Paid"
    return "Unknown"


def _clip(text: str, limit: int = 110) -> str:
    text = clean_text(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def features_of(title: str, content: str, limit: int = 3) -> list[str]:
    found: list[str] = []
    for sentence in _sentences(content):
        lowered = sentence.lower()
        if any(word in lowered for word in FEATURE_WORDS):
            found.append(_clip(sentence))
        if len(found) >= limit:
            break
    return found


def limitations_of(content: str, limit: int = 2) -> list[str]:
    found: list[str] = []
    for sentence in _sentences(content):
        lowered = sentence.lower()
        if any(word in lowered for word in LIMIT_WORDS):
            found.append(_clip(sentence))
        if len(found) >= limit:
            break
    return found


def best_for(query: str, price: str, title: str, content: str) -> str:
    """Audience found in the page text, or "" when the snippet says nothing.

    The old rule lines ("Students working on <query>", "Trying <query> before
    paying") repeated the query for every result and read like filler, so the
    field is now left empty unless the page names a real audience.
    """
    text = f"{title} {content}".lower()
    audience = (
        (("marketing", "content team", "copywriter"), "marketing teams"),
        (("developer", "api", "sdk"), "developers"),
        (("business", "enterprise", "team"), "business teams"),
        (("teacher", "classroom", "educator"), "teachers"),
        (("student", "college", "university", "thesis"), "students"),
        (("designer", "figma", "mockup"), "designers"),
        (("researcher", "citation", "academic", "journal"), "researchers"),
    )
    for words, label in audience:
        if any(word in text for word in words):
            return label.capitalize()
    return ""


# ---------------------------------------------------------------------------
# LLM pass (optional)
# ---------------------------------------------------------------------------

def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def llm_provider() -> tuple[str, str, str]:
    """(provider, api key, model) for the first configured provider.

    Gemini and Groq both have free tiers, which is why they are preferred over
    a paid OpenAI key; the first one present in the environment wins.
    """
    gemini = _env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY")
    if gemini:
        return "gemini", gemini, _env("GEMINI_MODEL") or GEMINI_MODEL
    groq = _env("GROQ_API_KEY")
    if groq:
        return "groq", groq, _env("GROQ_MODEL") or GROQ_MODEL
    openai_key = _env("OPENAI_API_KEY")
    if openai_key:
        return "openai", openai_key, _env("OPENAI_MODEL") or DEFAULT_MODEL
    return "", "", ""


def llm_available() -> bool:
    return bool(llm_provider()[0])


def _ask(provider: str, key: str, model: str, prompt: str, timeout: int) -> str:
    """Send ``prompt`` to the provider and return the raw JSON string."""
    if provider == "gemini":
        response = requests.post(
            GEMINI_URL.format(model=model),
            params={"key": key},
            json={
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.2,
                    "responseMimeType": "application/json",
                },
            },
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
        return payload["candidates"][0]["content"]["parts"][0]["text"]

    url = GROQ_URL if provider == "groq" else OPENAI_URL
    response = requests.post(
        url,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": "You answer with compact JSON only."},
                {"role": "user", "content": prompt},
            ],
        },
        timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    return payload["choices"][0]["message"]["content"]


def _llm_profiles(results: list[dict], query: str, timeout: int = 45) -> dict[str, dict]:
    """Ask the configured model for one structured record per tool."""
    provider, key, model = llm_provider()
    if not provider:
        return {}
    compact = [
        {
            "id": str(index),
            "title": result.get("title", ""),
            "url": result.get("url", ""),
            "snippet": clean_text(result.get("content", ""))[:600],
        }
        for index, result in enumerate(results)
    ]
    prompt = (
        "You extract structured facts about software tools from search snippets. "
        f"Topic: {query}\n"
        "For every tool return exactly these keys: id (as given), tool_name, "
        "price_type (one of Free / Freemium / Paid / Unknown), best_for (one short "
        "phrase naming the audience, or empty string), key_features (max 3 short "
        "strings), limitation (one short string, or empty string).\n"
        "Use only what the snippet supports; never invent facts, prices or "
        "audiences. No markdown, no citations, no ellipses.\n"
        'Answer with JSON only: {"tools": [{"id": "0", "tool_name": "...", '
        '"price_type": "Free", "best_for": "...", "key_features": ["..."], '
        '"limitation": "..."}]}\n'
        f"Snippets: {json.dumps(compact, ensure_ascii=False)}"
    )

    try:
        data = json.loads(_ask(provider, key, model, prompt, timeout))
    except (requests.RequestException, KeyError, IndexError, ValueError, TypeError):
        return {}

    tools = data.get("tools") if isinstance(data, dict) else None
    if not isinstance(tools, list):
        return {}

    profiles: dict[str, dict] = {}
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        try:
            index = int(tool.get("id"))
        except (TypeError, ValueError):
            continue

        name = str(tool.get("tool_name") or tool.get("name") or "").strip()
        price = str(tool.get("price_type") or tool.get("price") or "Unknown").strip().title()
        features = tool.get("key_features") or tool.get("features") or []
        if isinstance(features, str):
            features = [features]
        limitation = tool.get("limitation") or tool.get("limitations") or ""
        if isinstance(limitation, str):
            limitation = [limitation] if limitation.strip() else []

        profiles[str(index)] = {
            "name": name,
            "price": price,
            "features": [clean_text(item) for item in features if str(item).strip()][:3],
            "limitations": [clean_text(item) for item in limitation if str(item).strip()][:2],
            "best_for": clean_text(str(tool.get("best_for") or "")),
            "source": "ai",
        }
    return profiles


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def enrich(results: list[dict], query: str) -> tuple[list[dict], bool]:
    """Return (profiles, used_ai). Profiles follow the order of ``results``."""
    ai_profiles = _llm_profiles(results, query)

    profiles: list[dict] = []
    for index, result in enumerate(results):
        title = result.get("title", "")
        content = result.get("content", "")
        price = price_type(title, content)
        profile = {
            "name": clean_text(title),
            "url": result.get("url", ""),
            "price": price,
            "features": features_of(title, content),
            "limitations": limitations_of(content),
            "best_for": best_for(query, price, title, content),
            "source": "rules",
        }

        ai = ai_profiles.get(str(index))
        if ai:
            if ai.get("price") in ("Free", "Freemium", "Paid"):
                profile["price"] = ai["price"]
            if ai.get("features"):
                profile["features"] = ai["features"]
            if ai.get("limitations"):
                profile["limitations"] = ai["limitations"]
            if ai.get("best_for"):
                profile["best_for"] = ai["best_for"]
            if ai.get("name"):
                profile["name"] = ai["name"]
            profile["source"] = "ai"

        profiles.append(profile)

    return profiles, bool(ai_profiles)


def summary(profiles: list[dict], query: str, lang: str = "en") -> str:
    """One-line summary of the tool set (rule-based)."""
    if not profiles:
        return ""
    free = sum(1 for profile in profiles if profile["price"] == "Free")
    top = profiles[0]

    name = top["name"].strip()
    if len(name) > 34:
        name = name[:33].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"

    # Kept to one short line: the tools are listed right below, so the summary
    # only needs the count, the free count and the top pick.
    parts = [f"{len(profiles)} tools"]
    if free:
        parts.append(f"{free} free")
    parts.append(f"top pick: {name}")
    return " · ".join(parts)


# Review sites and listicles recommend tools; they are not the tool itself.
AGGREGATOR_HOSTS = (
    "g2.com", "capterra.com", "capterra.in", "getapp.com", "softwareadvice.com",
    "slant.co", "producthunt.com", "techradar.com", "pcmag.com", "tomsguide.com",
    "zapier.com", "trustradius.com", "saasworthy.com", "alternativeto.net",
    "wikipedia.org", "reddit.com", "quora.com", "medium.com", "youtube.com",
)
OFFICIAL_PATHS = re.compile(
    r"/(blog|blogs|article|articles|news|guide|guides|wiki|forum|forums|community|"
    r"best|top|review|reviews|compare|comparison)(/|$)",
    re.IGNORECASE,
)


def is_official(profile: dict) -> bool:
    """True when the profile points at the tool's own page, not a listicle."""
    url = str(profile.get("url") or "")
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    host = (parsed.netloc or "").lower().removeprefix("www.")
    if not host or parsed.scheme not in ("http", "https"):
        return False
    if any(host == blocked or host.endswith("." + blocked) for blocked in AGGREGATOR_HOSTS):
        return False
    if OFFICIAL_PATHS.search(parsed.path or ""):
        return False
    return (parsed.path or "").strip("/").count("/") <= 1


def recommend(profiles: list[dict]) -> dict:
    """Best free option, preferring tools on their own verified official page."""
    official = [profile for profile in profiles if is_official(profile)]
    pool = official or profiles

    def first_with(price: str) -> dict | None:
        return next((profile for profile in pool if profile["price"] == price), None)

    pick = (
        first_with("Free")
        or next((profile for profile in pool if profile["price"] == "Freemium"), None)
        or (pool[0] if pool else None)
    )

    return {"free": pick, "official": bool(official)}
