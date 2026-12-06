"""One-off: rename the old --rm-* tokens in style.css to the new palette names."""

from pathlib import Path

PATH = Path(__file__).with_name("assets") / "style.css"
RENAMES = [
    ("--rm-line-strong", "--border-strong"),
    ("--rm-primary-hover", "--accent-hover"),
    ("--rm-shadow-sm", "--shadow-card"),
    ("--rm-bad-line", "--paid-line"),
    ("--rm-bad-bg", "--paid-bg"),
    ("--rm-bad-fg", "--paid"),
    ("--rm-ok-bg", "--free-bg"),
    ("--rm-ok-fg", "--free"),
    ("--rm-mid-bg", "--freemium-bg"),
    ("--rm-mid-fg", "--freemium"),
    ("--rm-card", "--card"),
    ("--rm-chip", "--chip"),
    ("--rm-field", "--surface"),
    ("--rm-side", "--sidebar"),
    ("--rm-page", "--bg"),
    ("--rm-line", "--border"),
    ("--rm-shadow", "--shadow-hero"),
    ("--rm-primary", "--accent"),
    ("--rm-glow", "--ring"),
    ("--rm-aura-1", "--hero-tint"),
    ("--rm-aura-2", "--hero-tint"),
    ("--rm-grid", "--grid-dot"),
    ("--rm-hero", "--hero-tint"),
    ("--rm-personal", "--personal"),
    ("--rm-professional", "--professional"),
    ("--rm-ink", "--text"),
    ("--rm-body", "--text"),
    ("--rm-muted", "--text-muted"),
    ("--rm-soft", "--text-muted"),
]

css = PATH.read_text(encoding="utf-8")
for old, new in RENAMES:
    css = css.replace(old, new)
PATH.write_text(css, encoding="utf-8")

leftover = sorted({word for word in css.split() if "--rm-" in word})
print("remaining old tokens:", leftover or "none")
