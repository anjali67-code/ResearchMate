from search import SearchError, search_web

print("Welcome to ResearchMate!")
print("Your AI research assistant.\n")

# Get user's request
user_request = input("What do you want to research? ").strip()

# -------------------------------
# 1. UNDERSTAND USER REQUIREMENTS
# -------------------------------

topic = "General Topic"

topics = {
    "climate change": "Climate Change",
    "covid": "COVID-19",
    "air pollution": "Air Pollution",
    "solar energy": "Solar Energy",
    "renewable energy": "Renewable Energy",
    "enery renew": "Renewable Energy",
    "cybersecurity": "Cybersecurity",
    "artificial intelligence": "Artificial Intelligence",
    "ai": "Artificial Intelligence",
    "pdf editor": "PDF Editors",
    "pdf editors": "PDF Editors"
}

for keyword, detected_topic in topics.items():
    if keyword in user_request.lower():
        topic = detected_topic
        break

# Detect task
request_lower = user_request.lower()

if "ppt" in request_lower or "presentation" in request_lower or "slides" in request_lower:
    task = "PPT Creation"
elif "assignment" in request_lower:
    task = "Assignment"
elif "summary" in request_lower:
    task = "Summary"
elif "research" in request_lower:
    task = "Research"
else:
    task = "General Research"

# Detect budget
if "free" in request_lower or "no cost" in request_lower:
    budget = "Free Tools"
elif any(word in request_lower for word in [
    "paid", "premium", "premiuem", "premuim"
]):
    budget = "Paid Tools"
else:
    budget = "Not Specified"

# Display requirements
print("\n--- ResearchMate Requirements ---")
print("Topic:", topic)
print("Task:", task)
print("Budget:", budget)

# -------------------------------
# 2. SEARCH THE WEB
# -------------------------------

# Use the original request to avoid forcing every search
# into AI tools or another unrelated category.
search_query = user_request

print("\nSearching the web...")
try:
    results = search_web(search_query, mode="professional")
except SearchError as error:
    print(f"Search failed: {error}")
    raise SystemExit(1)

# -------------------------------
# 3. REMOVE DUPLICATE WEBSITES
# -------------------------------

unique_results = []
seen_urls = set()

for result in results:
    url = result.get("url", "").strip().rstrip("/").lower()

    if url and url not in seen_urls:
        seen_urls.add(url)
        unique_results.append(result)

results = unique_results

# -------------------------------
# 4. DISPLAY RESULTS IN BATCHES
# -------------------------------


if not results:
    print("\nNo websites found. Try another search.")

else:
    batch_size = 5
    start = 0

    while start < len(results):

        batch = results[start:start + batch_size]

        print(
            "\n--- Websites",
            start + 1,
            "to",
            start + len(batch),
            "---"
        )

        for number, result in enumerate(batch, start + 1):

            title = result.get("title", "No title")
            url = result.get("url", "No URL")
            content = " ".join(
                result.get("content", "").split()
            )

            # Create short summary
            summary = (
                content.split(". ")[0]
                if content else "No summary available."
            )

            if len(summary) > 180:
                summary = summary[:177].rsplit(" ", 1)[0] + "..."

            # Check pricing
            pricing_text = (title + " " + content).lower()

            free_words = [
                "free plan", "free version", "free to use",
                "free tier", "freemium", "free forever",
                "100% free", "completely free"
            ]

            paid_words = [
                "premium", "paid plan", "paid version",
                "subscription", "pro plan", "pricing",
                "one-time payment", "license"
            ]

            free_signals = any(
                word in pricing_text for word in free_words
            )

            paid_signals = any(
                word in pricing_text for word in paid_words
            )

            if "freemium" in pricing_text:
                pricing_status = "Freemium"

            elif free_signals and paid_signals:
                pricing_status = "Freemium"

            elif any(word in pricing_text for word in [
                "completely free", "100% free", "free forever"
            ]):
                pricing_status = "Completely Free"

            elif paid_signals and not free_signals:
                pricing_status = "Paid Only"

            else:
                pricing_status = "Pricing Unclear"

            # Display website
            print(f"\n{number}. {title}")
            print("Website:", url)
            print("Pricing:", pricing_status)
            print("Summary:", summary)

        # Move to next batch
        start += len(batch)

        if start >= len(results):
            print("\nNo more results available.")
            break

        choice = input(
            "\nType 'give me more websites' to see the next 5, "
            "or press Enter to finish: "
        ).strip().lower()

        if choice not in [
            "give me more websites",
            "more",
            "next"
        ]:
            print("\nResearch session completed.")
            break

print("\nThank you for using ResearchMate!")
