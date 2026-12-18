import importlib.metadata
import inspect
import re
from datetime import timedelta
import httpx
from fast_flights import FlightQuery, Passengers, create_query, get_flights
from src.config import now_madrid


def run_probe() -> None:
    try:
        ff_ver = importlib.metadata.version("fast-flights")
    except Exception:
        ff_ver = "unknown"
    print(f"[FlightEnv] fast-flights={ff_ver}")

    dep_d = (now_madrid().date() + timedelta(days=28)).isoformat()
    ret_d = (now_madrid().date() + timedelta(days=30)).isoformat()

    print("=== [1] 测试 language='en-US' ===")
    q = create_query(
        flights=[
            FlightQuery(date=dep_d, from_airport="MAD", to_airport="PMI", max_stops=1),
            FlightQuery(date=ret_d, from_airport="PMI", to_airport="MAD", max_stops=1),
        ],
        trip="round-trip",
        seat="economy",
        passengers=Passengers(adults=1),
        language="en-US",
        currency="EUR",
    )
    try:
        r = get_flights(q)
        fl = getattr(r, "flights", []) or []
        print(f"[Probe] en-US 返回 {len(fl)} 条")
        if fl:
            print("[Probe] 首条样例:", getattr(fl[0], "name", ""), getattr(fl[0], "price", ""))
            return
    except Exception as exc:
        print(f"[Probe] en-US 仍失败: {type(exc).__name__}: {exc}")

    print("=== [2] fetcher 源码 ===")
    try:
        import fast_flights.fetcher as ff_fetcher
        for i, line in enumerate(inspect.getsource(ff_fetcher).splitlines(), 1):
            print(f"F{i:02d}: {line}")
    except Exception as exc:
        print(f"fetcher 读取失败: {exc}")

    print("=== [3] parser 源码 ===")
    try:
        import fast_flights.parser as ff_parser
        print(inspect.getsource(ff_parser.parse))
        for i, line in enumerate(inspect.getsource(ff_parser.parse_js).splitlines()[:30], 1):
            print(f"P{i:02d}: {line}")
    except Exception as exc:
        print(f"parser 读取失败: {exc}")

    print("=== [4] 探测 Google Flights 实际返回页 ===")
    q_url = None
    for attr in ("url", "to_url", "as_url", "href"):
        val = getattr(q, attr, None)
        if callable(val):
            try:
                val = val()
            except Exception:
                val = None
        if isinstance(val, str) and val.startswith("http"):
            q_url = val
            break
    if not q_url and str(q).startswith("http"):
        q_url = str(q)

    print("Query 类型:", type(q).__name__, "方法:", [a for a in dir(q) if not a.startswith("_")][:20])
    if not q_url:
        print("未提取到 URL，str(q)[:120]:", str(q)[:120])
        return

    print("Probe URL:", q_url[:140])
    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
    }
    cookie_tests = [
        ("无Cookie", {}),
        (
            "带CONSENT",
            {
                "Cookie": "CONSENT=YES+cb.20231219-07-p0.en+FX+999; SOCS=CAISHAgBEhJnd3NfMjAyMzEyMTktMF9SQzIaAmVuIAEaBgiA_LyaBg"
            },
        ),
    ]
    for tag, extra in cookie_tests:
        try:
            with httpx.Client(follow_redirects=True, timeout=15, headers={**base_headers, **extra}) as client:
                resp = client.get(q_url)
            body = resp.text
            title_m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
            title = title_m.group(1).strip()[:80] if title_m else "NO_TITLE"
            ds_keys = sorted(set(re.findall(r"key:\s*'ds:(\d+)'", body)))
            print(
                f"[HTTP {tag}] status={resp.status_code} final={str(resp.url)[:85]} "
                f"len={len(body)} title={title!r} consent={'consent.google' in str(resp.url)} "
                f"sorry={'/sorry' in str(resp.url)} ds={ds_keys[:10]} "
                f"has_eur={'EUR' in body or '€' in body} has_iberia={'Iberia' in body}"
            )
        except Exception as exc:
            print(f"[HTTP {tag}] 异常: {exc}")


if __name__ == "__main__":
    run_probe()
