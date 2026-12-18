import os
from datetime import date, datetime
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv()

MADRID_TZ = ZoneInfo("Europe/Madrid")

# 当 Supabase watch_flights.destinations 为空数组 {} 时使用的西班牙出发热门欧洲短途探索池
EXPLORE_DESTINATIONS_DEFAULT = [
    "OPO", "LIS", "FCO", "MXP", "BGY", "BLQ", "NAP",
    "PMI", "TFN", "LPA", "MRS", "LYS", "NCE", "TLS",
    "BRU", "LON", "PRG", "BUD", "KRK", "WAW", "RAK",
]


def get_supabase() -> Client:
    url = os.environ["SUPABASE_URL"].strip()
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
    bad_chars = ('"' in url) or ("'" in url) or ("=" in url) or any(c.isspace() for c in url)
    print(
        f"[CHECK] url_len={len(url)} https={url.startswith('https://')} "
        f"supabase_co={url.endswith('.supabase.co')} bad_chars={bad_chars} "
        f"key_len={len(key)}"
    )
    return create_client(url, key)


def now_madrid() -> datetime:
    return datetime.now(MADRID_TZ)


def get_settings(sb: Client) -> dict:
    resp = sb.table("app_settings").select("*").eq("id", 1).single().execute()
    return resp.data


def is_promo_mode(settings: dict, today: date | None = None) -> tuple[bool, str]:
    """
    判定当前是否处于黑五 / Prime Day 高频巡检模式（10分钟/次）：
    1. 优先读 Supabase app_settings.promo_mode_override（手动开关）
    2. 其次匹配 promo_windows JSON 日历窗口
    """
    override = settings.get("promo_mode_override")
    if override is True:
        return True, "manual_override_on"
    if override is False:
        return False, "manual_override_off"

    today = today or now_madrid().date()
    for win in settings.get("promo_windows") or []:
        start = date.fromisoformat(win["start"])
        end = date.fromisoformat(win["end"])
        if start <= today <= end:
            return True, f"window:{win['name']}"
    return False, "normal_schedule"


def should_run_product_check(settings: dict, promo: bool, force: bool = False) -> tuple[bool, str]:
    if force:
        return True, "forced"
    interval_min = (
        int(settings.get("product_promo_interval_min") or 10)
        if promo
        else int(settings.get("product_normal_interval_min") or 30)
    )
    last_iso = settings.get("last_product_check_at")
    if not last_iso:
        return True, "first_run"

    last_dt = datetime.fromisoformat(last_iso.replace("Z", "+00:00"))
    elapsed_min = (now_madrid() - last_dt.astimezone(MADRID_TZ)).total_seconds() / 60.0
    required_min = max(1.0, interval_min - 2.0)
    if elapsed_min >= required_min:
        return True, f"elapsed_{elapsed_min:.1f}m_ge_{required_min:.1f}m"
    return False, f"throttled_elapsed_{elapsed_min:.1f}m_lt_{required_min:.1f}m"
