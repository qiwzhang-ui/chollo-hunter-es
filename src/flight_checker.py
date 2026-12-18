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

    # 移除传给 Google Flights 的时刻窗和最高价限制，改在下方 Python 本地筛选，避免空结果页触发解析崩溃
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
    try:
        print(
            f"[FlightEnv] fast-flights={ff_ver} | FlightQuery={inspect.signature(FlightQuery)} "
            f"| create_query={inspect.signature(create_query)} | get_flights={inspect.signature(get_flights)}"
        )
    except Exception as exc:
        print(f"[FlightEnv] fast-flights={ff_ver} (签名读取失败: {exc})")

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
                        print("[FlightMonitor] 连续 5 次失败且无有效数据，提前终止本轮避免触发更多限流")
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
                        "model_used": model_used,
                        "raw_json": {"verdict": verdict.model_dump(), "top3": top3},
                        "notified": notified,
                    }
                ).execute()
            except Exception as exc:
                errors.append(f"AI flight judge: {exc}")

    sb.table("app_settings").update(
        {"last_flight_check_at": datetime.now(timezone.utc).isoformat()}
    ).eq("id", 1).execute()
    sb.table("check_runs").insert(
        {
            "job_type": "flight",
            "promo_mode": False,
            "status": "partial_error" if errors else "ok",
            "items_checked": len(flights),
            "prices_saved": prices_saved,
            "ai_calls": ai_calls,
            "alerts_sent": alerts_sent,
            "note": "; ".join(errors)[:500] if errors else f"madrid_hour={now_es.hour}",
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
    ).execute()


if __name__ == "__main__":
    run_flight_monitor()
