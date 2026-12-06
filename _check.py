"""Headless smoke test for the colour pass and the professional result layout."""

import sys

import enrich
import local
import search

at = __import__("streamlit.testing.v1", fromlist=["AppTest"]).AppTest.from_file("app.py")
at.run(timeout=45)
print("exceptions:", [str(e.value)[:120] for e in at.exception])

# Palette files parse into the expected token names.
from pathlib import Path

for name in ("theme-night.css", "theme-day.css"):
    css = Path("assets/style.css")
    palette = Path("assets") / name
    text = palette.read_text(encoding="utf-8")
    required = [
        "--bg", "--sidebar", "--surface", "--card", "--card-hover", "--chip",
        "--border", "--border-strong", "--text", "--text-muted", "--accent",
        "--accent-text", "--accent-2", "--free", "--freemium", "--paid",
        "--shadow-hero", "--shadow-card", "--shadow-hover",
    ]
    missing = [token for token in required if f"{token}:" not in text]
    print(name, "missing:", missing or "none")

# Snippet cleaning
print("clean:", enrich.clean_text("Best editors.[...]  Read more  Use it.Free forever."))
print("clip:", enrich.clip_sentences("One short sentence here. " * 8, 80))

# Structured LLM parsing without a key must fall back to rules, not crash.
print("profiles:", len(enrich.enrich([{"title": "Canva", "url": "https://www.canva.com/", "content": "Free plan with templates."}], "design tools")[0]))

# Personal tag mapping for vague queries
for term in ("photo frames", "photo studio", "printing", "stationery"):
    print(term, "->", local.tags_for(term)[:4])

# Ranking drops aggregators below official pages
rows = [
    {"title": "12 Best Free PDF Editors 2026", "url": "https://www.g2.com/categories/pdf-editors", "content": "best free pdf editors list"},
    {"title": "PDF24 - official free PDF editor", "url": "https://www.pdf24.org/", "content": "free pdf editor online tools"},
]
ranked = search.rank_results(rows, query="free pdf editors", mode="professional")
print("ranked:", [r["url"] for r in ranked])

# Recommendation prefers an official page
profiles = enrich.enrich(
    [
        {"title": "Top 10 AI tools", "url": "https://www.capterra.com/ai-tools/", "content": "free ai tools"},
        {"title": "Khanmigo", "url": "https://www.khanmigo.ai/", "content": "free ai tutor for students"},
    ],
    "ai tools for students",
)[0]
print("best free:", enrich.recommend(profiles)["free"]["url"])

sys.exit(1 if any(True for _ in at.exception) else 0)
