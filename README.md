# ResearchMate 🔎

A two-mode search assistant built with **Streamlit** and the **Tavily** search API.

ResearchMate keeps two kinds of searching completely separate, because they need
different answers:

| Mode | What it is for | What you get back |
| --- | --- | --- |
| 👤 **Personal** | customised gifts, cakes, flowers, local shops, online stores | shops and stores near your city, with price indications |
| 💼 **Professional** | PDF editors, PPT makers, AI tools, research and student resources | the actual tools and resource sites, not "top 10" listicles |

Each mode has its own query builder, relevance ranking, results, pagination
state and accent colour.

## Screenshots

Personal mode - the search form:

![ResearchMate search form in Personal mode](docs/ui-home.png)

Personal mode - ranked shops for "Customised birthday cakes" in Kalaburagi:

![Ranked personal results with price indications](docs/ui-results.png)

## Features

- **Tavily web search** with mode-aware queries.
- **Relevance ranking** - results are scored, filtered and de-duplicated before
  they are shown (see below).
- **Result cards** with favicon, website link and a pricing indication (`Free`, `Freemium`, `Paid`, `Price listed`, `Not indicated`).
- **Pagination** - five results per page with previous/next navigation.
- **Search history** - the last 20 searches, tagged by mode; clicking one jumps
  to that mode and reopens the query.
- **Predefined suggestion chips** that fill the search box in one click.

## Setup

```bash
git clone <your-repo-url>
cd ResearchMate

python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```

### API key

ResearchMate reads the Tavily key from the environment - it is never hardcoded.

1. Get a free key at <https://app.tavily.com>.
2. Copy `.env.example` to `.env` and fill in your key:

```env
TAVILY_API_KEY=your_tavily_api_key_here
```

`.env` is git-ignored. For a hosted deployment you can instead put the key in
`.streamlit/secrets.toml` (also git-ignored):

```toml
TAVILY_API_KEY = "your_tavily_api_key_here"
```

### Run

```bash
streamlit run app.py
```

The app opens at <http://localhost:8501>.

## How results are chosen

`search.py` is the whole search layer:

1. **Query building** - Personal mode asks for `"<item> <city> shop order online
   delivery price"` (a bare six-digit PIN code gets `India` appended, otherwise
   the search engine geolocates it at random). Professional mode adds product/
   tool intent, e.g. `"free PDF editors online tool"`, which returns real tool
   pages instead of listicles.
2. **Scoring** - keyword overlap in title/URL/snippet, a strong locality boost
   for Personal, buying/tool intent words, a bonus for landing/product pages, and
   penalties for blog paths, "best/top 10/2026" titles, thin snippets and
   low-value hosts.
3. **Filtering** - results under a per-mode score threshold are dropped, social
   and video platforms are excluded, duplicates are removed and no single host
   may fill more than two slots.

## Project structure

```
app.py            Streamlit UI: modes, cards, pagination, history, styling
search.py         Tavily client, query building, scoring and filtering
main.py           Optional command-line version of the same search
requirements.txt  Pinned dependencies
.env.example      Template for the API key
.gitignore        Keeps secrets and search history out of git
docs/             Screenshots used in this README
```

## Privacy

Search history is stored locally in `search_history.json` next to `app.py`. That
file, `.env` and `.streamlit/secrets.toml` are all excluded by `.gitignore` - do
not commit them.

## Requirements

- Python 3.10+
- A Tavily API key
