import html
import os
import re
import urllib.parse
from datetime import date, datetime, timedelta, timezone
import httpx
from src.config import get_supabase, now_madrid
from src.ai_judge import evaluate_deal_with_ai
from src.notifier import send_telegram_card

SERPAPI_ENDPOINT = "https://serpapi.com/search"
TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")


def to_int(value, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


def to_float(value, default: float) -> float:
    try:
        return float(value) if value not in (None, "") else default
    except (TypeError, ValueError):
        return default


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
    today: date,
) -> list[tuple[date, date | None]]:
    mode = (trip_mode or "custom").strip().lower()
    if mode == "fixed":
        if start <= today or end < start:
            return []
        return [(start, end)]

    cur = max(start, today + timedelta(days=1))
    if end < cur:
        return []

    lo_n = max(1, min(min_nights, max_nights))
    hi_n = max(lo_n, max(min_nights, max_nights))
    windows: list[tuple[date, date | None]] = []
    while cur <= end:
        wd = cur.weekday()
        if mode == "weekend":
            if wd == 4:
                ret = cur + timedelta(days=2)
                if ret <= end:
                    windows.append((cur, ret))
        elif mode == "extended_weekend":
            if wd in (3, 4):
                for nights in range(max(2, lo_n), hi_n + 1):
                    ret = cur + timedelta(days=nights)
                    if ret <= end and ret.weekday() in (6, 0):
                        windows.append((cur, ret))
        elif mode == "one_way":
            windows.append((cur, None))
        else:
            for nights in range(lo_n, hi_n + 1):
                ret = cur + timedelta(days=nights)
                if ret <= end:
                    windows.append((cur, ret))
        cur += timedelta(days=1)
    return windows


def resolve_explore_date_params(
    start: date,
    end: date,
    trip_mode: str,
    max_nights: int,
    today: date,
) -> dict | None:
    mode = (trip_mode or "custom").strip().lower()
    is_one_way = mode == "one_way"

    if mode == "fixed" or (is_one_way and start == end):
        if start <= today or (not is_one_way and end < start):
            return None
        params = {"outbound_date": start.isoformat()}
        if not is_one_way:
            params["return_date"] = end.isoformat()
        return params

    if end <= today:
        return None
    eff_start = max(start, today)
    months_ahead = (eff_start.year - today.year) * 12 + (eff_start.month - today.month)
    # SerpApi google_travel_explore 的 month 仅覆盖未来 6 个月，跨月或超期自动退回 0
    month_param = (
        str(eff_start.month)
        if eff_start.year == end.year and eff_start.month == end.month and 0 <= months_ahead <= 5
        else "0"
    )
    params = {"month": month_param}
    if not is_one_way:
        if mode in ("weekend", "extended_weekend") or max_nights <= 4:
            params["travel_duration"] = "1"
        elif max_nights <= 10:
            params["travel_duration"] = "2"
        else:
            params["travel_duration"] = "3"
    return params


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
    dep_lo = parse_hhmm(dep_min_str)
    dep_hi = parse_hhmm(dep_max_str)
    dep_lo = 0 if dep_lo is None else dep_lo
    dep_hi = 1439 if dep_hi is None else dep_hi
    is_one_way = ret_date is None
    stops_param = {0: 1, 1: 2, 2: 3}.get(max_stops, 0)
    pax = max(1, passengers)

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
        "adults": str(pax),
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
            print(f"[SerpApi] {origin}->{dest_param} {dep_date} ({pax}人): 无匹配航班")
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
        dep_raw = str((first_leg.get("departure_airport") or {}).get("time") or "")
        arr_raw = str((last_leg.get("arrival_airport") or {}).get("time") or "")
        dep_mins = parse_hhmm(dep_raw)
        if not (dep_lo == 0 and dep_hi >= 1439) and dep_mins is not None:
            if not (dep_lo <= dep_mins <= dep_hi):
                continue

        real_dest = str((last_leg.get("arrival_airport") or {}).get("id") or dest_param.split(",")[0]).upper()
        airlines = list(dict.fromkeys(str(l.get("airline") or "").strip() for l in legs if l.get("airline")))
        q_str = f"Flights from {origin} to {real_dest} on {dep_date}" + ("" if is_one_way else f" returning {ret_date}")

        items.append(
            {
                "origin": origin.split(",")[0],
                "destination": real_dest,
                "dep_date": dep_date.isoformat(),
                "ret_date": ret_date.isoformat() if ret_date else None,
                "dep_time_local": f"{dep_mins // 60:02d}:{dep_mins % 60:02d}" if dep_mins is not None else dep_raw[-5:],
                "ret_time_local": arr_raw[5:16] if len(arr_raw) >= 16 else arr_raw[:16],
                "airline": (" + ".join(airlines) or "Unknown")[:120],
                "stops": max(0, len(legs) - 1),
                "duration_text": format_duration(it.get("total_duration")),
                "price": float(price_raw),
                "booking_url": meta_url or f"https://www.google.com/travel/flights?q={urllib.parse.quote(q_str)}",
                "price_insights": insights,
            }
        )

    date_txt = f"{dep_date}" if is_one_way else f"{dep_date}~{ret_date}"
    print(
        f"[SerpApi] {origin}->{dest_param} {date_txt} ({pax}人): "
        f"原始={len(raw_list)} 条，筛选后={len(items)} 条，档位={insights.get('price_level', '-')}"
    )
    return sorted(items, key=lambda x: x["price"])


def search_serpapi_explore(
    api_key: str,
    origin: str,
    area_id: str | None,
    start_date: date,
    end_date: date,
    trip_mode: str,
    max_nights: int,
    max_stops: int,
    passengers: int,
    budget_max: float,
    today: date,
) -> list[dict]:
    date_params = resolve_explore_date_params(start_date, end_date, trip_mode, max_nights, today)
    if not date_params:
        print(f"[Explore] {origin}->{area_id or 'WORLD'}: 日期窗 {start_date}~{end_date} 已过期或无效，跳过。")
        return []

    is_one_way = (trip_mode or "").strip().lower() == "one_way"
    is_fixed = "outbound_date" in date_params
    stops_param = {0: 1, 1: 2, 2: 3}.get(max_stops, 0)
    pax = max(1, passengers)

    params = {
        "engine": "google_travel_explore",
        "api_key": api_key,
        "departure_id": origin,
        "type": "2" if is_one_way else "1",
        "adults": str(pax),
        "currency": "EUR",
        "hl": "en",
        "gl": "es",
        **date_params,
    }
    if area_id:
        params["arrival_area_id"] = area_id
    if stops_param > 0:
        params["stops"] = str(stops_param)

    with httpx.Client(timeout=30) as client:
        resp = client.get(SERPAPI_ENDPOINT, params=params)
    data = resp.json() if resp.content else {}
    if resp.status_code != 200 or "error" in data:
        raise RuntimeError(str(data.get("error") or f"HTTP {resp.status_code}"))

    raw_dests = data.get("destinations") or []
    all_items: list[dict] = []
    for d in raw_dests:
        price = d.get("flight_price")
        if not isinstance(price, (int, float)) or price <= 0:
            continue
        stops_val = d.get("number_of_stops")
        stops = int(stops_val) if isinstance(stops_val, (int, float)) else 0
        if stops > max_stops:
            continue

        name = str(d.get("name") or "").strip()
        country = str(d.get("country") or "").strip()
        s_date = str(d.get("start_date") or date_params.get("outbound_date") or "")
        e_date = None if is_one_way else (str(d.get("end_date") or date_params.get("return_date") or "") or None)
        if not name or not s_date:
            continue
        label_dest = f"{name}({country})"[:40] if country else name[:40]
        q_str = f"Flights from {origin} to {name} {country} on {s_date}" + (f" returning {e_date}" if e_date else "")
        link = d.get("google_flights_link") or d.get("link") or f"https://www.google.com/travel/flights?q={urllib.parse.quote(q_str)}"

        all_items.append(
            {
                "origin": origin.split(",")[0],
                "destination": label_dest,
                "dep_date": s_date,
                "ret_date": e_date,
                "dep_time_local": "固定" if is_fixed else "灵活",
                "ret_time_local": "",
                "airline": str(d.get("airline") or "Unknown")[:120],
                "stops": stops,
                "duration_text": format_duration(d.get("flight_duration")),
                "price": float(price),
                "booking_url": link,
                "price_insights": {},
            }
        )

    if is_fixed:
        items = all_items
    else:
        items = [x for x in all_items if start_date.isoformat() <= x["dep_date"] <= end_date.isoformat()]
        if all_items and not items:
            dates = sorted(x["dep_date"] for x in all_items)
            print(
                f"[Explore] 提示：表内日期窗 {start_date}~{end_date} 内无匹配，"
                f"Google 实际返回出发范围 {dates[0]}~{dates[-1]}（Explore 弹性模式仅覆盖未来约 6 个月）"
            )

    items.sort(key=lambda x: x["price"])
    under = [x for x in items if x["price"] <= budget_max * 1.05]
    top_preview = ", ".join(f"{x['destination']}€{x['price']:.0f}" for x in items[:5])
    print(
        f"[Explore] {origin}->{area_id or 'WORLD'} ({pax}人, params={date_params}): "
        f"返回={len(raw_dests)} 城，落窗合中转={len(items)}，预算达标={len(under)} | Top5: {top_preview}"
    )
    return items


def run_flight_monitor() -> None:
    now_es = now_madrid()
    today = now_es.date()
    force = os.environ.get("FORCE_RUN", "0") == "1"
    if not force and now_es.hour not in (8, 20):
        print(f"[FlightMonitor] 当前西班牙时间 {now_es.strftime('%Y-%m-%d %H:%M %Z')}，非 08:00/20:00 巡检窗，跳过。")
        return

    api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("缺少 SERPAPI_API_KEY 环境变量，请先在 GitHub Secrets 和 check_flights.yml 中配置。")

    max_calls = to_int(os.environ.get("SERPAPI_MAX_CALLS_PER_RUN"), 4)
    sb = get_supabase()
    started_at = datetime.now(timezone.utc).isoformat()
    flights = sb.table("watch_flights").select("*").eq("active", True).execute().data or []
    print(f"[FlightMonitor] 开始巡检 {len(flights)} 个任务，上限={max_calls} 次 ({now_es.strftime('%Y-%m-%d %H:%M %Z')})")

    calls_made = 0
    prices_saved = 0
    ai_calls = 0
    alerts_sent = 0
    errors: list[str] = []

    for task in flights:
        if calls_made >= max_calls:
            print("[FlightMonitor] 已达本轮 SerpApi 调用上限，剩余任务顺延下轮")
            break
        label = str(task.get("label") or "")
        if not force and now_es.hour == 20 and "[早间]" in label:
            print(f"[FlightMonitor] 跳过仅早间任务: {label}")
            continue

        fid = task["id"]
        origin = ",".join(p.strip().upper() for p in str(task.get("origin") or "MAD").split(",") if p.strip())
        dest_list = [p.strip() for p in (task.get("destinations") or []) if p and str(p).strip()]
        is_explore = len(dest_list) == 0 or (len(dest_list) == 1 and dest_list[0].upper().startswith("AREA:"))

        start_d = date.fromisoformat(str(task["window_start"]))
        end_d = date.fromisoformat(str(task["window_end"]))
        trip_mode = str(task.get("trip_mode") or "custom").strip()
        min_nights = to_int(task.get("min_nights"), 7)
        max_nights = to_int(task.get("max_nights"), min_nights)
        max_stops = to_int(task.get("max_stops"), 1)
        passengers = max(1, to_int(task.get("passengers"), 1))
        budget = to_float(task.get("budget_max"), 9999.0)
        dep_earliest = str(task.get("dep_earliest") or "00:00")
        dep_latest = str(task.get("dep_latest") or "23:59")
        task_candidates: list[dict] = []

        if is_explore:
            area_id = None if not dest_list else dest_list[0].split(":", 1)[1].strip()
            calls_made += 1
            try:
                found = search_serpapi_explore(
                    api_key=api_key,
                    origin=origin,
                    area_id=area_id,
                    start_date=start_d,
                    end_date=end_d,
                    trip_mode=trip_mode,
                    max_nights=max_nights,
                    max_stops=max_stops,
                    passengers=passengers,
                    budget_max=budget,
                    today=today,
                )
                for best in found[:3]:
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
                err_msg = f"Explore {origin}->{area_id or 'WORLD'}: {exc}"
                print(f"[FlightError] {err_msg}")
                errors.append(err_msg)
        else:
            all_windows = generate_date_windows(start_d, end_d, trip_mode, min_nights, max_nights, today)
            if not all_windows:
                print(f"[FlightMonitor] 任务「{label}」日期窗 {start_d}~{end_d} 无可用未来日期，跳过。")
                continue
            task_cap = min(max(1, to_int(task.get("max_windows_per_run"), 1)), max_calls - calls_made)
            per_dest_cap = max(1, task_cap // max(1, len(dest_list)))
            chosen_windows = pick_spread_windows(all_windows, per_dest_cap, now_es)

            for raw_dest in dest_list:
                dest_param = ",".join(p.strip().upper() for p in raw_dest.split(",") if p.strip())
                for dep_d, ret_d in chosen_windows:
                    if calls_made >= max_calls:
                        break
                    calls_made += 1
                    try:
                        found = search_serpapi_flights(
                            api_key=api_key,
                            origin=origin,
                            dest_param=dest_param,
                            dep_date=dep_d,
                            ret_date=ret_d,
                            dep_min_str=dep_earliest,
                            dep_max_str=dep_latest,
                            max_stops=max_stops,
                            passengers=passengers,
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
                        err_msg = f"{origin}->{dest_param} {dep_d}: {exc}"
                        print(f"[FlightError] {err_msg}")
                        errors.append(err_msg)

        sb.table("watch_flights").update({"last_checked_at": datetime.now(timezone.utc).isoformat()}).eq("id", fid).execute()
        if not task_candidates:
            continue

        top3 = sorted(task_candidates, key=lambda x: x["price"])[:3]
        winner = top3[0]
        stats_resp = sb.rpc("get_flight_stats_90d", {"p_flight_id": fid, "p_destination": winner["destination"]}).execute()
        stats = (stats_resp.data or [{}])[0] if stats_resp.data else {}
        insights = winner.get("price_insights") or {}

        if winner["price"] <= budget * 1.05:
            try:
                trip_label = winner["dep_date"] if not winner["ret_date"] else f"{winner['dep_date']} ~ {winner['ret_date']}"
                pax_tag = f" ({passengers}人)" if passengers > 1 else ""
                verdict, model_used = evaluate_deal_with_ai(
                    item_type="flight",
                    title=f"{winner['origin']} ⇄ {winner['destination']} ({trip_label}){pax_tag}",
                    current_price=winner["price"],
                    target_price=budget,
                    stats_90d=stats,
                    extra_context={
                        "top3": [{k: v for k, v in c.items() if k != "price_insights"} for c in top3],
                        "trip_mode": trip_mode,
                        "passengers": passengers,
                        "budget_is_total_for_passengers": True,
                        "price_insights": insights,
                    },
                )
                ai_calls += 1
                notified = False
                if verdict.verdict == "BUY_NOW" and verdict.score >= 80:
                    lines = [f"<b>AI 判断：</b>{html.escape(verdict.summary)}（{verdict.score}/100）"]
                    if passengers > 1:
                        lines.append(f"<b>人数与预算：</b>{passengers} 位成人 · 总预算 €{budget:.0f}（人均 €{budget / passengers:.0f}）")
                    if insights.get("typical_price_range"):
                        lo, hi = insights["typical_price_range"]
                        lines.append(f"<b>Google 参考区间：</b>€{lo}–€{hi}（{insights.get('price_level', '-')}）")
                    lines.append("")
                    for i, c in enumerate(top3, 1):
                        stop_txt = "直飞" if c["stops"] == 0 else f"{c['stops']}次中转"
                        ret_txt = f" → {c['ret_date']}" if c["ret_date"] else "（单程）"
                        price_txt = (
                            f"€{c['price']:.0f}（约€{c['price'] / passengers:.0f}/人）"
                            if passengers > 1
                            else f"€{c['price']:.0f}"
                        )
                        lines.append(
                            f"{i}. <b>{c['origin']}→{html.escape(c['destination'])}</b> {price_txt} · "
                            f"{c['dep_date']}{ret_txt} · {stop_txt} · {c['duration_text']} · {html.escape(c['airline'])}"
                        )
                    lines.append(f"\n<i>{html.escape(verdict.reasoning)}</i>")
                    notified = send_telegram_card(
                        title=f"✈️ 低价机票提醒 · {label}",
                        body_lines=lines,
                        button_url=winner["booking_url"],
                        button_text="在 Google Flights 查看并锁价",
                    )
                    if notified:
                        alerts_sent += 1
                        sb.table("watch_flights").update({"last_notified_at": datetime.now(timezone.utc).isoformat()}).eq("id", fid).execute()

                sb.table("ai_decisions").insert(
                    {
                        "item_type": "flight",
                        "item_id": fid,
                        "item_title": f"{winner['origin']}->{winner['destination']} {trip_label}{pax_tag}",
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
                        "raw_json": {"verdict": verdict.model_dump(), "price_insights": insights, "passengers": passengers},
                        "notified": notified,
                    }
                ).execute()
            except Exception as exc:
                errors.append(f"AI flight judge: {exc}")

    sb.table("app_settings").update({"last_flight_check_at": datetime.now(timezone.utc).isoformat()}).eq("id", 1).execute()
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
