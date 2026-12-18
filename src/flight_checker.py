import html
import os
import re
from datetime import date, datetime, timedelta, timezone
import httpx
from src.config import EXPLORE_DESTINATIONS_DEFAULT, get_supabase, now_madrid
from src.ai_judge import evaluate_deal_with_ai
from src.notifier import send_telegram_card

SERPAPI_ENDPOINT = "https://serpapi.com/search"
TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")


def parse_hhmm(value: str | None) -> int | None:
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


def format_duration(minutes) -> str:
    if not isinstance(minutes, (int, float)) or minutes <= 0:
        return ""
    total = int(minutes)
    return f"{total // 60}h {total % 60:02d}m"


def generate_date_windows(
    start: date,
    end: date,
    trip_mode: str,
    min_nights: int,
    max_nights: int,
) -> list[tuple[date, date | None]]:
    windows: list[tuple[date, date | None]] = []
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
        elif trip_mode == "one_way":
            windows.append((cur, None))
        else:
            for nights in range(max(1, min_nights), max(1, min_nights, max_nights) + 1):
                ret = cur + timedelta(days=nights)
                if ret <= end:
                    windows.append((cur, ret))
        cur += timedelta(days=1)
    return windows


def pick_spread_windows(
    all_windows: list[tuple[date, date | None]], cap: int, now_es: datetime
) -> list[tuple[date, date | None]]:
    if cap <= 0 or not all_windows:
        return []
    if len(all_windows) <= cap:
        return all_windows
    offset = (now_es.timetuple().tm_yday * 2 + (0 if now_es.hour < 12 else 1)) % len(all_windows)
    chosen: list[tuple[date, date | None]] = []
    seen: set[int] = set()
    for i in range(cap):
        idx = (offset + (i * len(all_windows)) // cap) % len(all_windows)
        if idx not in seen:
            seen.add(idx)
            chosen.append(all_windows[idx])
    return chosen


def search_serpapi_flights(
    api_key: str,
    origin: str,
    dest_param: str,
    dep_date: date,
    ret_date: date | None,
    dep_min_str: str,
    dep_max_str: str,
    max_stops: int,
    passengers: int,
) -> list[dict]:
    dep_lo = parse_hhmm(dep_min_str) or 0
    dep_hi = parse_hhmm(dep_max_str) or 1439
    is_one_way = ret_date is None

    # SerpApi stops: 0=不限, 1=仅直飞, 2=最多1次中转, 3=最多2次中转
    stops_param = {0: 1, 1: 2, 2: 3}.get(max_stops, 0)
    params = {
        "engine": "google_flights",
        "api_key": api_key,
        "departure_id": origin,
        "arrival_id": dest_param,
        "outbound_date": dep_date.isoformat(),
        "type": "2" if is_one_way else "1",
        "currency": "EUR",
        "hl": "en",
        "gl": "es",
        "adults": str(max(1, passengers)),
        "sort_by": "2",
    }
    if not is_one_way:
        params["return_date"] = ret_date.isoformat()
    if stops_param > 0:
        params["stops"] = str(stops_param)

    with httpx.Client(timeout=30) as client:
        resp = client.get(SERPAPI_ENDPOINT, params=params)
    data = resp.json() if resp.content else {}

    if resp.status_code != 200 or "error" in data:
        err = str(data.get("error") or f"HTTP {resp.status_code}")
        if "hasn't returned any results" in err.lower():
            print(f"[SerpApi] {origin}->{dest_param} {dep_date}: 无匹配航班")
            return []
        raise RuntimeError(err)

    raw_list = (data.get("best_flights") or []) + (data.get("other_flights") or [])
    insights = data.get("price_insights") or {}
    meta_url = (data.get("search_metadata") or {}).get("google_flights_url")
    items: list[dict] = []

    for it in raw_list:
        price_raw = it.get("price")
        if not isinstance(price_raw, (int, float)) or price_raw <= 0:
            continue
        legs = it.get("flights") or []
        if not legs:
            continue

        first_leg, last_leg = legs[0], legs[-1]
        dep_info = first_leg.get("departure_airport") or {}
        arr_info = last_leg.get("arrival_airport") or {}
        dep_raw = str(dep_info.get("time") or "")
        arr_raw = str(arr_info.get("time") or "")
        dep_mins = parse_hhmm(dep_raw)

        if not (dep_lo == 0 and dep_hi >= 1439) and dep_mins is not None:
            if not (dep_lo <= dep_mins <= dep_hi):
                continue

        real_dest = str(arr_info.get("id") or dest_param.split(",")[0]).upper()
        airlines = list(dict.fromkeys(str(l.get("airline") or "").strip() for l in legs if l.get("airline")))
        airline_str = (" + ".join(airlines) or "Unknown")[:120]
        stops = max(0, len(legs) - 1)
        fallback_url = (
            f"https://www.google.com/travel/flights?q=Flights+from+{origin}+to+{real_dest}+on+{dep_date}"
            + ("" if is_one_way else f"+returning+{ret_date}")
        )

        items.append(
            {
                "origin": origin.split(",")[0],
                "destination": real_dest,
                "dep_date": dep_date.isoformat(),
                "ret_date": ret_date.isoformat() if ret_date else None,
                "dep_time_local": f"{dep_mins // 60:02d}:{dep_mins % 60:02d}" if dep_mins is not None else dep_raw[-5:],
                "ret_time_local": arr_raw[5:16] if len(arr_raw) >= 16 else arr_raw[:16],
                "airline": airline_str,
                "stops": stops,
                "duration_text": format_duration(it.get("total_duration")),
                "price": float(price_raw),
                "booking_url": meta_url or fallback_url,
                "price_insights": insights,
            }
        )

    date_tag = f"{dep_date}" if is_one_way else f"{dep_date}~{ret_date}"
    print(
        f"[SerpApi] {origin}->{dest_param} {date_tag}: "
        f"原始={len(raw_list)} 条，时刻筛选后={len(items)} 条，档位={insights.get('price_level', '-')}"
    )
    return sorted(items, key=lambda x: x["price"])


def run_flight_monitor() -> None:
    now_es = now_madrid()
    force = os.environ.get("FORCE_RUN", "0") == "1"

    if not force and now_es.hour not in (8, 20):
        print(f"[FlightMonitor] 当前西班牙时间 {now_es.strftime('%Y-%m-%d %H:%M %Z')}，非 08:00/20:00 巡检窗，跳过。")
        return

    api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少 SERPAPI_API_KEY 环境变量，请先在 GitHub Secrets 和 check_flights.yml 中配置。")

    max_calls = int(os.environ.get("SERPAPI_MAX_CALLS_PER_RUN") or "4")
    sb = get_supabase()
    started_at = datetime.now(timezone.utc).isoformat()
    flights = sb.table("watch_flights").select("*").eq("active", True).execute().data or []
    print(f"[FlightMonitor] 开始巡检 {len(flights)} 个机票任务，本轮额度上限={max_calls} 次 ({now_es.strftime('%Y-%m-%d %H:%M %Z')})")

    calls_made = 0
    prices_saved = 0
    ai_calls = 0
    alerts_sent = 0
    errors: list[str] = []

    for task in flights:
        remaining = max_calls - calls_made
        if remaining <= 0:
            print("[FlightMonitor] 已达本轮 SerpApi 调用上限，剩余任务顺延至下轮")
            break

        fid = task["id"]
        origin = ",".join(p.strip().upper() for p in task["origin"].split(",") if p.strip())
        # 支持把 "PVG,SHA,PEK,PKX" 作为单个元素，合并查询省 4 倍额度
        dest_list = [",".join(p.strip().upper() for p in d.split(",") if p.strip()) for d in (task.get("destinations") or []) if d]
        is_explore = len(dest_list) == 0

        all_windows = generate_date_windows(
            start=date.fromisoformat(task["window_start"]),
            end=date.fromisoformat(task["window_end"]),
            trip_mode=task["trip_mode"],
            min_nights=int(task["min_nights"]),
            max_nights=int(task["max_nights"]),
        )
        task_cap = min(int(task.get("max_windows_per_run") or 2), remaining)

        if is_explore:
            pool_idx = (now_es.timetuple().tm_yday * 2 + (0 if now_es.hour < 12 else 1)) % len(EXPLORE_DESTINATIONS_DEFAULT)
            active_dests = [EXPLORE_DESTINATIONS_DEFAULT[pool_idx]]
            chosen_windows = pick_spread_windows(all_windows, min(task_cap, 1), now_es)
        else:
            active_dests = dest_list
            per_dest_cap = max(1, task_cap // max(1, len(active_dests)))
            chosen_windows = pick_spread_windows(all_windows, per_dest_cap, now_es)

        task_candidates: list[dict] = []
        for dest in active_dests:
            for dep_d, ret_d in chosen_windows:
                if calls_made >= max_calls:
                    break
                calls_made += 1
                try:
                    found = search_serpapi_flights(
                        api_key=api_key,
                        origin=origin,
                        dest_param=dest,
                        dep_date=dep_d,
                        ret_date=ret_d,
                        dep_min_str=str(task["dep_earliest"]),
                        dep_max_str=str(task["dep_latest"]),
                        max_stops=int(task["max_stops"]),
                        passengers=int(task["passengers"]),
                    )
                    if found:
                        best = found[0]
                        sb.table("flight_prices").insert(
                            {
                                "flight_id": fid,
                                "origin": best["origin"],
                                "destination": best["destination"],
                                "dep_date": best["dep_date"],
                                "ret_date": best["ret_date"],
                                "dep_time_local": best["dep_time_local"],
                                "ret_time_local": best["ret_time_local"],
                                "airline": best["airline"],
                                "stops": best["stops"],
                                "duration_text": best["duration_text"],
                                "price": best["price"],
                                "currency": "EUR",
                                "booking_url": best["booking_url"],
                            }
                        ).execute()
                        prices_saved += 1
                        task_candidates.append(best)
                except Exception as exc:
                    err_msg = f"{origin}->{dest} {dep_d}: {exc}"
                    print(f"[FlightError] {err_msg}")
                    errors.append(err_msg)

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
        insights = winner.get("price_insights") or {}

        if winner["price"] <= budget * 1.05:
            try:
                trip_label = f"{winner['dep_date']}" if not winner["ret_date"] else f"{winner['dep_date']} ~ {winner['ret_date']}"
                verdict, model_used = evaluate_deal_with_ai(
                    item_type="flight",
                    title=f"{winner['origin']} ⇄ {winner['destination']} ({trip_label})",
                    current_price=winner["price"],
                    target_price=budget,
                    stats_90d=stats,
                    extra_context={
                        "top3": [{k: v for k, v in c.items() if k != "price_insights"} for c in top3],
                        "trip_mode": task["trip_mode"],
                        "price_insights": insights,
                    },
                )
                ai_calls += 1

                notified = False
                if verdict.verdict == "BUY_NOW" and verdict.score >= 80:
                    lines = [f"<b>AI 判断：</b>{html.escape(verdict.summary)}（{verdict.score}/100）"]
                    if insights.get("typical_price_range"):
                        lo, hi = insights["typical_price_range"]
                        lines.append(f"<b>Google 参考区间：</b>€{lo}–€{hi}（{insights.get('price_level', '-')}）")
                    lines.append("")
                    for i, c in enumerate(top3, 1):
                        stop_txt = "直飞" if c["stops"] == 0 else f"{c['stops']}次中转"
                        ret_txt = f" → {c['ret_date']}" if c["ret_date"] else "（单程）"
                        lines.append(
                            f"{i}. <b>{c['origin']}→{c['destination']}</b> €{c['price']:.0f} · "
                            f"{c['dep_date']} {c['dep_time_local']}{ret_txt} · {stop_txt} · "
                            f"{c['duration_text']} · {html.escape(c['airline'])}"
                        )
                    lines.append(f"\n<i>{html.escape(verdict.reasoning)}</i>")
                    notified = send_telegram_card(
                        title=f"✈️ 低价机票提醒 · {task['label']}",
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
                        "item_title": f"{winner['origin']}->{winner['destination']} {trip_label}",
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
                        "raw_json": {"verdict": verdict.model_dump(), "price_insights": insights},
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
            "note": "; ".join(errors)[:500] if errors else f"serpapi_calls={calls_made} madrid_hour={now_es.hour}",
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
    ).execute()


if __name__ == "__main__":
    run_flight_monitor()
