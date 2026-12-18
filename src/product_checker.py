import html
import os
import re
import time
from datetime import datetime, timezone
import feedparser
import httpx
from src.config import get_settings, get_supabase, is_promo_mode, now_madrid, should_run_product_check
from src.ai_judge import evaluate_deal_with_ai
from src.notifier import send_telegram_card

PRICE_RE = re.compile(
    r"(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*€|€\s*(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
)


def parse_es_price(raw_text: str) -> float | None:
    """稳健解析西班牙格式价格：支持 '1.299,00 €' / '399,99€' / '€ 249' / '459.50€'"""
    matches = PRICE_RE.findall(raw_text)
    candidates: list[float] = []
    for g1, g2 in matches:
        token = (g1 or g2).strip()
        if "," in token and "." in token:
            if token.rfind(",") > token.rfind("."):
                token = token.replace(".", "").replace(",", ".")
            else:
                token = token.replace(",", "")
        elif "," in token:
            token = token.replace(",", ".")
        elif "." in token and re.fullmatch(r"\d+\.\d{3}", token):
            token = token.replace(".", "")
        try:
            val = float(token)
            if 1.0 <= val <= 50000.0:
                candidates.append(val)
        except ValueError:
            continue
    return min(candidates) if candidates else None


def fetch_rss_entries(url: str) -> list[dict]:
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; CholloHunterES/1.0; +https://github.com/)"
    }
    try:
        with httpx.Client(timeout=20, follow_redirects=True, headers=headers) as client:
            resp = client.get(url)
            resp.raise_for_status()
        parsed = feedparser.parse(resp.text)
        entries = []
        for e in parsed.entries:
            title = str(e.get("title", "")).strip()
            summary = re.sub(r"<[^>]+>", " ", str(e.get("summary", "")))
            price = parse_es_price(f"{title} {summary}")
            entries.append(
                {
                    "external_id": str(e.get("id") or e.get("link") or title)[:200],
                    "title": title,
                    "summary": summary[:400],
                    "url": str(e.get("link", "")),
                    "price": price,
                }
            )
        return entries
    except Exception as exc:
        print(f"[RSS] 抓取失败 {url}: {exc}")
        return []


def match_product(product: dict, entry: dict) -> bool:
    haystack = f"{entry['title']} {entry['summary']}".lower()
    keywords = [k.lower().strip() for k in product.get("keywords") or [] if k.strip()]
    excludes = [k.lower().strip() for k in product.get("exclude_keywords") or [] if k.strip()]
    if not keywords or not all(k in haystack for k in keywords):
        return False
    if any(ex in haystack for ex in excludes):
        return False
    if entry.get("price") is None:
        return False
    max_price = product.get("max_price")
    if max_price is not None and entry["price"] > float(max_price):
        return False
    return True


def is_in_cooldown(last_notified_iso: str | None, cooldown_hours: int) -> bool:
    if not last_notified_iso:
        return False
    last_dt = datetime.fromisoformat(last_notified_iso.replace("Z", "+00:00"))
    elapsed_h = (datetime.now(timezone.utc) - last_dt.astimezone(timezone.utc)).total_seconds() / 3600.0
    return elapsed_h < cooldown_hours


def run_product_monitor() -> None:
    sb = get_supabase()
    settings = get_settings(sb)
    force = os.environ.get("FORCE_RUN", "0") == "1"
    promo, promo_reason = is_promo_mode(settings)
    should_run, gate_reason = should_run_product_check(settings, promo, force=force)

    started_at = datetime.now(timezone.utc).isoformat()
    if not should_run:
        print(f"[ProductMonitor] 跳过本轮巡检: promo={promo}({promo_reason}), gate={gate_reason}")
        return

    print(
        f"[ProductMonitor] 开始巡检: promo={promo}({promo_reason}), gate={gate_reason}, madrid={now_madrid().isoformat()}"
    )

    rss_urls_raw = os.environ.get("CHOLLOMETRO_RSS_URLS") or "https://www.chollometro.com/rss/todas"
    rss_urls = [u.strip() for u in rss_urls_raw.split(",") if u.strip()]

    chollo_entries: list[dict] = []
    for u in rss_urls:
        chollo_entries.extend(fetch_rss_entries(u))
    print(f"[ProductMonitor] Chollometro RSS 共获取 {len(chollo_entries)} 条最新优惠")

    products = sb.table("watch_products").select("*").eq("active", True).execute().data or []
    prices_saved = 0
    ai_calls = 0
    alerts_sent = 0
    errors: list[str] = []

    for prod in products:
        pid = prod["id"]
        target = float(prod["target_price"])
        matched_rows: list[dict] = []

        for e in chollo_entries:
            if match_product(prod, e):
                matched_rows.append({"source": "chollometro", "merchant": "Chollometro ES", **e})

        camel_url = prod.get("camel_rss_url")
        if camel_url:
            for e in fetch_rss_entries(camel_url):
                if e.get("price") is not None:
                    matched_rows.append({"source": "camelcamelcamel", "merchant": "Amazon.es", **e})
            time.sleep(0.8)

        for row in matched_rows:
            try:
                sb.table("product_prices").upsert(
                    {
                        "product_id": pid,
                        "source": row["source"],
                        "merchant": row["merchant"],
                        "title": row["title"][:280],
                        "price": row["price"],
                        "currency": "EUR",
                        "url": row["url"],
                        "external_id": row["external_id"],
                    },
                    on_conflict="product_id,source,external_id",
                    ignore_duplicates=True,
                ).execute()
                prices_saved += 1
            except Exception as exc:
                errors.append(f"{prod['name']}: upsert失败 {exc}")

        sb.table("watch_products").update(
            {"last_checked_at": datetime.now(timezone.utc).isoformat()}
        ).eq("id", pid).execute()

        if not matched_rows:
            continue

        best = min(matched_rows, key=lambda x: x["price"])
        cur_price = float(best["price"])

        stats_resp = sb.rpc("get_product_stats_90d", {"p_product_id": pid}).execute()
        stats = (stats_resp.data or [{}])[0] if stats_resp.data else {}
        p25 = float(stats["p25_90d"]) if stats.get("p25_90d") is not None else None

        is_interesting = cur_price <= target * 1.08 or (p25 is not None and cur_price <= p25)
        if not is_interesting:
            continue

        try:
            verdict, model_used = evaluate_deal_with_ai(
                item_type="product",
                title=best["title"],
                current_price=cur_price,
                target_price=target,
                stats_90d=stats,
                extra_context={"merchant": best["merchant"], "source": best["source"], "promo_mode": promo},
            )
            ai_calls += 1

            notified = False
            if (
                verdict.verdict == "BUY_NOW"
                and verdict.score >= 80
                and not is_in_cooldown(prod.get("last_notified_at"), int(prod.get("cooldown_hours") or 12))
            ):
                badge = "🔥 大促必买" if promo else "🛒 击穿低价"
                ok = send_telegram_card(
                    title=f"{badge} · {prod['name']} €{cur_price:.2f}",
                    body_lines=[
                        f"<b>AI 评分：</b>{verdict.score}/100 ({verdict.verdict})",
                        f"<b>目标价：</b>€{target:.2f} | <b>90天史低：</b>{stats.get('min_90d', '积累中')}€ | <b>P15：</b>{stats.get('p15_90d', '积累中')}€",
                        f"<b>来源：</b>{html.escape(best['merchant'])} — {html.escape(best['title'][:100])}",
                        f"<b>AI 判断：</b>{html.escape(verdict.reasoning)}",
                        *(
                            [f"⚠️ <b>提醒：</b>{html.escape('；'.join(verdict.risk_flags))}"]
                            if verdict.risk_flags
                            else []
                        ),
                    ],
                    button_url=best["url"],
                    button_text="前往西班牙站抢购",
                )
                notified = ok
                if ok:
                    alerts_sent += 1
                    sb.table("watch_products").update(
                        {"last_notified_at": datetime.now(timezone.utc).isoformat()}
                    ).eq("id", pid).execute()

            sb.table("ai_decisions").insert(
                {
                    "item_type": "product",
                    "item_id": pid,
                    "item_title": best["title"][:280],
                    "current_price": cur_price,
                    "min_90d": stats.get("min_90d"),
                    "p15_90d": stats.get("p15_90d"),
                    "avg_90d": stats.get("avg_90d"),
                    "verdict": verdict.verdict,
                    "score": verdict.score,
                    "summary": verdict.summary,
                    "reasoning": verdict.reasoning,
                    "risk_flags": verdict.risk_flags,
                    "model_used": model_used,
                    "raw_json": verdict.model_dump(),
                    "notified": notified,
                }
            ).execute()
        except Exception as exc:
            errors.append(f"{prod['name']}: AI/推送异常 {exc}")

    sb.table("app_settings").update(
        {
            "last_product_check_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    ).eq("id", 1).execute()

    if now_madrid().hour == 4 and now_madrid().minute < 15:
        try:
            deleted = sb.rpc("prune_old_history", {"p_keep_days": 120}).execute()
            print(f"[Prune] 已归档并清理超过120天的历史记录: {deleted.data} 行")
        except Exception as exc:
            print(f"[Prune] 清理跳过: {exc}")

    sb.table("check_runs").insert(
        {
            "job_type": "product",
            "promo_mode": promo,
            "status": "partial_error" if errors else "ok",
            "items_checked": len(products),
            "prices_saved": prices_saved,
            "ai_calls": ai_calls,
            "alerts_sent": alerts_sent,
            "note": "; ".join(errors)[:500] if errors else promo_reason,
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
        }
    ).execute()


if __name__ == "__main__":
    run_product_monitor()
