import html
import importlib.metadata
import inspect
import os
import random
import re
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from fast_flights import FlightQuery, Passengers, create_query, get_flights
from src.config import EXPLORE_DESTINATIONS_DEFAULT, get_supabase, now_madrid
from src.ai_judge import evaluate_deal_with_ai
from src.notifier import send_telegram_card

TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")
PRICE_NUM_RE = re.compile(r"[\d,.]+")


def parse_hhmm(value: str | None) -> int | None:
    """将 '18:30' / '06:45 PM' 等转为当天分钟数（0~1439）"""
    if not value:
        return None
    s = str(value).strip().upper()
    m = TIME_RE.search(s)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if "PM" in s and hh < 12:
        hh += 12
    elif "AM" in s and hh == 12:
        hh = 0
    return hh * 60 + mm


def parse_price_value(raw) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    m = PRICE_NUM_RE.search(str(raw).replace(" ", ""))
    if not m:
        return None
    token = m.group(0).replace(",", "") if str(raw).count(",") == 1 and "." in str(raw) else m.group(0)
    token = token.replace(".", "").replace(",", ".") if "," in token else token
    try:
        return float(token)
    except ValueError:
        return None


def generate_date_windows(
    start: date,
    end: date,
    trip_mode: str,
    min_nights: int,
    max_nights: int,
) -> list[tuple[date, date]]:
    windows: list[tuple[date, date]] = []
    cur = max(start, now_madrid().date() + timedelta(days=3))
    while cur <= end:
        wd = cur.weekday()
        if trip_mode == "weekend":
            if wd == 4:
                ret = cur + timedelta(days=2)
                if ret <= end:
                    windows.append((cur, ret))
        elif trip_mode == "extended_weekend":
            if wd in (3, 4):
                for nights in range(max(2, min_nights), max(min_nights, max_nights) + 1):
                    ret = cur + timedelta(days=nights)
                    if ret <= end and ret.weekday() in (6, 0):
                        windows.append((cur, ret))
        else:
            for nights in range(min_nights, max_nights + 1):
                ret = cur + timedelta(days=nights)
                if ret <= end:
                    windows.append((cur, ret))
        cur += timedelta(days=1)
    return windows


def _run_flight_probe() -> bool:
    import fast_flights.fetcher as ff_fetcher
    import fast_flights.parser as ff_parser
    import httpx

    dep_d = (now_madrid().date() + timedelta(days=28)).isoformat()
    ret_d = (now_madrid().date() + timedelta(days=30)).isoformat()

    print("=== [1] 先尝试 language='en-US' 是否直接修复 ===")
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
        print(f"[Probe] language='en-US' round-trip 返回 {len(fl)} 条")
        if fl:
            print("[Probe] 首条样例:", getattr(fl[0], "name", ""), getattr(fl[0], "price", ""))
            return True
    except Exception as exc:
        print(f"[Probe] language='en-US' 仍失败: {type(exc).__name__}: {exc}")

    print("=== [2] fast_flights.fetcher 源码 ===")
    try:
        for i, line in enumerate(inspect.getsource(ff_fetcher).splitlines(), 1):
            print(f"F{i:02d}: {line}")
    except Exception as exc:
        print(f"fetcher 源码读取失败: {exc}")

    print("=== [3] fast_flights.parser 核心行 ===")
    try:
        print(inspect.getsource(ff_parser.parse))
        for i, line in enumerate(inspect.getsource(ff_parser.parse_js).splitlines()[:30], 1):
            print(f"P{i:02d}: {line}")
    except Exception as exc:
        print(f"parser 源码读取失败: {exc}")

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

    print("Query 类型:", type(q).__name__, "方法/属性:", [a for a in dir(q) if not a.startswith("_")][:20])
    if not q_url:
        print("未提取到 URL，str(q)[:120]:", str(q)[:120])
        return False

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
                f"has_eur={'EUR' in body or '€' in body} has_iberia={'Iberia' in body} has_ryanair={'Ryanair' in body}"
            )
        except Exception as exc:
            print(f"[HTTP {tag}] 异常: {exc}")
    return False


def search_round_trip(
    origin: str,
    dest: str,
    dep_date: date,
    ret_date: date,
    dep_min_str: str,
    dep_max_str: str,
    ret_min_str: str,
    ret_max_str: str,
    max_stops: int,
    passengers: int,
    budget_max: float,
) -> list[dict]:
    dep_lo = parse_hhmm(dep_min_str) or 0
    dep_hi = parse_hhmm(dep_max_str) or 1439

    outbound = FlightQuery(
        date=dep_date.isoformat(),
        from_airport=origin,
        to_airport=dest,
        max_stops=max_stops,
    )
    inbound = FlightQuery(
        date=ret_date.isoformat(),
        from_airport=dest,
        to_airport=origin,
        max_stops=max_stops,
    )
    query = create_query(
        flights=[outbound, inbound],
        trip="round-trip",
        seat="economy",
        passengers=Passengers(adults=passengers),
        language="en-US",
        currency="EUR",
    )
    res = get_flights(query)
    raw_flights = getattr(res, "flights", []) or []
    items: list[dict] = []

    for f in raw_flights:
        price = parse_price_value(getattr(f, "price", None))
        if price is None or price <= 0:
            continue
        dep_raw = str(getattr(f, "departure", ""))
        dep_mins = parse_hhmm(dep_raw)
        if dep_mins is not None and not (dep_lo <= dep_mins <= dep_hi):
            continue
        items.append(
            {
                "origin": origin,
                "destination": dest,
                "dep_date": dep_date.isoformat(),
                "ret_date": ret_date.isoformat(),
                "dep_time_local": f"{dep_mins // 60:02d}:{dep_mins % 60:02d}" if dep_mins is not None else dep_raw[:16],
                "ret_time_local": str(getattr(f, "arrival", ""))[:16],
                "airline": str(getattr(f, "name", "Unknown")),
                "stops": int(getattr(f, "stops", 0)) if str(getattr(f, "stops", "0")).isdigit() else max_stops,
                "duration_text": str(getattr(f, "duration", "")),
                "price": price,
                "booking_url": f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{dest}+on+{dep_date}+returning+{ret_date}",
            }
        )
    print(f"[FlightDebug] {origin}->{dest} {dep_date}~{ret_date}: 原始={len(raw_flights)} 条，时刻筛选后={len(items)} 条")
    return sorted(items, key=lambda x: x["price"])


def run_flight_monitor() -> None:
    now_es = now_madrid()
    force = os.environ.get("FORCE_RUN", "0") == "1"

    if not force and now_es.hour not in (8, 20):
        print(f"[FlightMonitor] 当前西班牙时间 {now_es.strftime('%Y-%m-%d %H:%M %Z')}，非 08:00/20:00 巡检窗，跳过。")
        return

    try:
        ff_ver = importlib.metadata.version("fast-flights")
    except Exception:
        ff_ver = "unknown"
    print(f"[FlightEnv] fast-flights={ff_ver}")

    if not _run_flight_probe():
        print("[Probe] 诊断完毕（未写入 Supabase），请把上方 [1]-[4] 输出发给助手定位修复方案。")
        return

    sb = get_supabase()
    started_at = datetime.now(timezone.utc).isoformat()
    flights = sb.table("watch_flights").select("*").eq("active", True).execute().data or []
    print(f"[FlightMonitor] 开始巡检 {len(flights)} 个机票任务 ({now_es.strftime('%Y-%m-%d %H:%M %Z')})")

    prices_saved = 0
    ai_calls = 0
    alerts_sent = 0
    errors: list[str] = []

    for task in flights:
        fid = task["id"]
        origin = task["origin"].upper()
        dest_list = [d.upper() for d in (task.get("destinations") or []) if d]
        is_explore = len(dest_list) == 0
        active_dests = (
            random.sample(EXPLORE_DESTINATIONS_DEFAULT, min(6, len(EXPLORE_DESTINATIONS_DEFAULT)))
            if is_explore
            else dest_list
        )

        all_windows = generate_date_windows(
            start=date.fromisoformat(task["window_start"]),
            end=date.fromisoformat(task["window_end"]),
            trip_mode=task["trip_mode"],
            min_nights=int(task["min_nights"]),
            max_nights=int(task["max_nights"]),
        )
        cap = int(task.get("max_windows_per_run") or 10)
        if len(all_windows) > cap:
            offset = (now_es.timetuple().tm_yday * 2 + (0 if now_es.hour < 12 else 1)) % len(all_windows)
            rotated = all_windows[offset:] + all_windows[:offset]
            chosen_windows = rotated[:cap]
        else:
            chosen_windows = all_windows

        per_dest_windows = chosen_windows[:2] if is_explore else chosen_windows
        task_candidates: list[dict] = []
        abort_task = False

        for dest in active_dests:
            if abort_task:
                break
            for dep_d, ret_d in per_dest_windows:
                try:
                    found = search_round_trip(
                        origin=origin,
                        dest=dest,
                        dep_date=dep_d,
                        ret_date=ret_d,
                        dep_min_str=str(task["dep_earliest"]),
                        dep_max_str=str(task["dep_latest"]),
                        ret_min_str=str(task["ret_earliest"]),
                        ret_max_str=str(task["ret_latest"]),
                        max_stops=int(task["max_stops"]),
                        passengers=int(task["passengers"]),
                        budget_max=float(task["budget_max"]),
                    )
                    if found:
                        best_leg = found[0]
                        sb.table("flight_prices").insert(
                            {
                                "flight_id": fid,
                                "origin": best_leg["origin"],
                                "destination": best_leg["destination"],
                                "dep_date": best_leg["dep_date"],
                                "ret_date": best_leg["ret_date"],
                                "dep_time_local": best_leg["dep_time_local"],
                                "ret_time_local": best_leg["ret_time_local"],
                                "airline": best_leg["airline"][:120],
                                "stops": best_leg["stops"],
                                "duration_text": best_leg["duration_text"],
                                "price": best_leg["price"],
                                "currency": "EUR",
                                "booking_url": best_leg["booking_url"],
                            }
                        ).execute()
                        prices_saved += 1
                        task_candidates.append(best_leg)
                except Exception as exc:
                    err_msg = f"{origin}->{dest} {dep_d}: {exc}"
                    errors.append(err_msg)
                    if len(errors) <= 2:
                        print(f"[FlightError] {err_msg}")
                        traceback.print_exc()
                    if len(errors) >= 5 and prices_saved == 0:
                        print("[FlightMonitor] 连续 5 次失败且无有效数据，提前终止本轮")
                        abort_task = True
                        break
                time.sleep(random.uniform(2.5, 4.5))

        sb.table("watch_flights").update(
            {"last_checked_at": datetime.now(timezone.utc).isoformat()}
        ).eq("id", fid).execute()
        if not task_candidates:
            continue

        top3 = sorted(task_candidates, key=lambda x: x["price"])[:3]
        winner = top3[0]
        budget = float(task["budget_max"])

        stats_resp = sb.rpc(
            "get_flight_stats_90d", {"p_flight_id": fid, "p_destination": winner["destination"]}
        ).execute()
        stats = (stats_resp.data or [{}])[0] if stats_resp.data else {}

        if winner["price"] <= budget * 1.05:
            try:
                verdict, model_used = evaluate_deal_with_ai(
                    item_type="flight",
                    title=f"{winner['origin']} ⇄ {winner['destination']} ({winner['dep_date']} ~ {winner['ret_date']})",
                    current_price=winner["price"],
                    target_price=budget,
                    stats_90d=stats,
                    extra_context={"top3": top3, "trip_mode": task["trip_mode"], "dep_earliest": str(task["dep_earliest"])},
                )
                ai_calls += 1

                notified = False
                if verdict.verdict == "BUY_NOW" and verdict.score >= 80:
                    lines = [f"<b>AI 判断：</b>{html.escape(verdict.summary)}（{verdict.score}/100）", ""]
                    for i, c in enumerate(top3, 1):
                        lines.append(
                            f"{i}. <b>{c['origin']}⇄{c['destination']}</b> €{c['price']:.0f} · "
                            f"{c['dep_date']}({c['dep_time_local']}) → {c['ret_date']} · {html.escape(c['airline'])}"
                        )
                    lines.append(f"\n<i>{html.escape(verdict.reasoning)}</i>")
                    notified = send_telegram_card(
                        title=f"✈️ 弹性低价机票 · {task['label']}",
                        body_lines=lines,
                        button_url=winner["booking_url"],
                        button_text="在 Google Flights 查看并锁价",
                    )
                    if notified:
                        alerts_sent += 1
                        sb.table("watch_flights").update(
                            {"last_notified_at": datetime.now(timezone.utc).isoformat()}
                        ).eq("id", fid).execute()

                sb.table("ai_decisions").insert(
                    {
                        "item_type": "flight",
                        "item_id": fid,
                        "item_title": f"{winner['origin']}->{winner['destination']} {winner['dep_date']}~{winner['ret_date']}",
                        "current_price": winner["price"],
                        "min_90d": stats.get("min_90d"),
                        "p15_90d": stats.get("p15_90d"),
                        "avg_90d": stats.get("avg_90d"),
                        "verdict": verdict.verdict,
                        "score": verdict.score,
                        "summary": verdict.summary,
                        "reasoning": verdict.reasoning,
                        "risk_flags": verdict.risk_flags,
                        "model_used": model
