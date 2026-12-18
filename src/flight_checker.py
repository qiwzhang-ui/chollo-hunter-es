import json
import re
from datetime import timedelta
import httpx
from fast_flights import FlightQuery, Passengers, create_query
import fast_flights.parser as ff_parser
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


def test_case(label: str, flights: list[FlightQuery], trip: str) -> None:
    print(f"\n=== {label} ===")
    q = create_query(
        flights=flights,
        trip=trip,
        seat="economy",
        passengers=Passengers(adults=1),
        language="en-US",
        currency="EUR",
    )
    with httpx.Client(follow_redirects=True, timeout=20, headers=HEADERS) as client:
        resp = client.get(q.url())
    body = resp.text
    cls_ds = sorted(set(re.findall(r'class="ds:(\d+)"', body)))
    any_ds = sorted(set(re.findall(r"ds:(\d+)", body)))
    hits = [a for a in ("Iberia", "Vueling", "Ryanair", "Air Europa") if a in body]
    print(
        f"status={resp.status_code} len={len(body)} "
        f"sgsync={'sgsync' in str(resp.url)} af={body.count('AF_initDataCallback')} "
        f"cls_ds={cls_ds} any_ds={any_ds[:10]} hits={hits}"
    )

    try:
        res = ff_parser.parse(body)
        items = list(res) if isinstance(res, list) else getattr(res, "flights", [])
        print(f"[parse OK] type={type(res).__name__} count={len(items)}")
        for item in items[:2]:
            print("  sample:", repr(item)[:220])
        return
    except Exception as exc:
        print(f"[parse ERR] {type(exc).__name__}: {exc}")

    for k in any_ds[:4]:
        pat = rf"key:\s*'ds:{k}'.*?data:(.*?),\s*sideChannel:"
        m = re.search(pat, body, re.S)
        if not m:
            continue
        raw = m.group(1).strip()
        try:
            payload = json.loads(raw)
            top = len(payload) if isinstance(payload, list) else type(payload).__name__
            print(f"  [ds:{k}] JSON OK, len={top}, raw_len={len(raw)}")
            if isinstance(payload, list) and len(payload) > 3 and isinstance(payload[3], list):
                p30 = payload[3][0] if payload[3] else None
                print(f"    payload[3][0] type={type(p30).__name__} len={len(p30) if isinstance(p30, list) else None}")
        except Exception as jexc:
            print(f"  [ds:{k}] JSON ERR: {jexc} (raw_len={len(raw)})")


def run_probe() -> None:
    dep_d = (now_madrid().date() + timedelta(days=28)).isoformat()
    ret_d = (now_madrid().date() + timedelta(days=30)).isoformat()
    test_case(
        "round-trip 无max_stops",
        [
            FlightQuery(date=dep_d, from_airport="MAD", to_airport="PMI"),
            FlightQuery(date=ret_d, from_airport="PMI", to_airport="MAD"),
        ],
        "round-trip",
    )
    test_case(
        "one-way 无max_stops",
        [FlightQuery(date=dep_d, from_airport="MAD", to_airport="PMI")],
        "one-way",
    )


if __name__ == "__main__":
    run_probe()
