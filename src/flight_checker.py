import re
from datetime import timedelta
import httpx
from fast_flights import FlightQuery, Passengers, create_query
from src.config import now_madrid

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": (
        "CONSENT=YES+cb.20231219-07-p0.en+FX+999; "
        "SOCS=CAISHAgBEhJnd3NfMjAyMzEyMTktMF9SQzIaAmVuIAEaBgiA_LyaBg"
    ),
}


def run_probe() -> None:
    dep_d = (now_madrid().date() + timedelta(days=28)).isoformat()
    ret_d = (now_madrid().date() + timedelta(days=30)).isoformat()
    q = create_query(
        flights=[
            FlightQuery(date=dep_d, from_airport="MAD", to_airport="PMI"),
            FlightQuery(date=ret_d, from_airport="PMI", to_airport="MAD"),
        ],
        trip="round-trip",
        seat="economy",
        passengers=Passengers(adults=1),
        language="en-US",
        currency="EUR",
    )
    with httpx.Client(follow_redirects=True, timeout=20, headers=HEADERS) as client:
        resp = client.get(q.url())
    body = resp.text
    print(f"status={resp.status_code} len={len(body)} url={str(resp.url)[:90]}")
    for k in range(10):
        m = re.search(rf"key:\s*'ds:{k}'.*?data:(.*?),\s*sideChannel:", body, re.S)
        if not m:
            continue
        raw = m.group(1).strip()
        preview = raw[:300].replace("\n", " ")
        print(f"[ds:{k}] raw_len={len(raw)} preview={preview}")
    for word in ("PMI", "MAD", "Palma", "nonstop", "Error", "unusual traffic", "robot"):
        print(f"has_{word}={word in body}")


if __name__ == "__main__":
    run_probe()
