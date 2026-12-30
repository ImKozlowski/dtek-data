import asyncio
import json
import os
import re
from datetime import datetime, timezone

from aiohttp import ClientSession
from dtek_client import DtekClient
from dtek_client.browser_auth import get_cleared_cookies

# ================= НАЛАШТУВАННЯ =================
SCHEDULE_URL = "https://www.dtek-krem.com.ua/ua/shutdowns"
AJAX_URL = "https://www.dtek-krem.com.ua/ua/ajax"
REGION = "krem"
CITY = os.environ.get("DTEK_CITY", "м. Ірпінь")
STREET = os.environ.get("DTEK_STREET", "вул. Незалежності")
OUTPUT_FILE = "schedule.json"
ATTEMPT_TIMEOUT = 150
MAX_DAY_GAP = 90000
EMERGENCY_KEYWORDS = (
    "екстрені відключення",
    "аварійні відключення",
    "графіки відключень при цьому не діють",
    "графіки не діють",
)
# ================================================


def slot_to_str(status) -> str:
    if status is None:
        return "unknown"
    if hasattr(status, "value"):
        return status.value
    return str(status)


def load_previous() -> dict:
    try:
        with open(OUTPUT_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def previous_yesterday(prev_group: dict, today_ts: str):
    ts, hours = prev_group.get("fact_timestamp"), prev_group.get("fact")
    if ts and hours and 0 < int(today_ts) - int(ts) <= MAX_DAY_GAP:
        return hours, ts
    ts, hours = prev_group.get("fact_yesterday_timestamp"), prev_group.get("fact_yesterday")
    if ts and hours and 0 < int(today_ts) - int(ts) <= MAX_DAY_GAP:
        return hours, ts
    return None, None


def carry_over(data: dict, previous: dict):
    prev_groups = previous.get("groups", {})
    for gid, g in data["groups"].items():
        for kind in ("fact", "fact_tomorrow"):
            if not g.get(kind):
                g.pop(kind, None)
                g.pop(kind + "_timestamp", None)
        have = {g.get(k + "_timestamp") for k in ("fact", "fact_tomorrow", "fact_yesterday") if k in g}
        pg = prev_groups.get(gid, {})
        for kind in ("fact", "fact_tomorrow"):
            ts = pg.get(kind + "_timestamp")
            if kind not in g and pg.get(kind) and ts and ts not in have:
                g[kind] = pg[kind]
                g[kind + "_timestamp"] = ts
                have.add(ts)
    if not data.get("fact_update") and previous.get("fact_update"):
        data["fact_update"] = previous["fact_update"]


def convert_schedule(result, previous: dict) -> dict:
    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "emergency": False,
        "emergency_text": "",
        "emergency_since": None,
        "groups": {},
    }

    if result.preset and hasattr(result.preset, "groups"):
        for group_id, group_week in result.preset.groups.items():
            days_out = {}
            for day_num, day_schedule in group_week.days.items():
                days_out[str(day_num)] = {
                    str(h): slot_to_str(s) for h, s in day_schedule.slots.items()
                }
            out["groups"][group_id] = {"preset": days_out}

    if result.fact and hasattr(result.fact, "days"):
        today_ts = str(result.fact.today_ts)
        today_i = int(today_ts)

        future = sorted(int(t) for t in result.fact.days if int(t) > today_i)
        tomorrow_i = future[0] if future and future[0] - today_i <= MAX_DAY_GAP else None

        for ts, groups_fact in result.fact.days.items():
            ts_i = int(ts)
            if ts_i == today_i:
                kind = "fact"
            elif tomorrow_i is not None and ts_i == tomorrow_i:
                kind = "fact_tomorrow"
            elif 0 < today_i - ts_i <= MAX_DAY_GAP:
                kind = "fact_yesterday"
            else:
                continue
            for group_id, slots in groups_fact.items():
                g = out["groups"].setdefault(group_id, {})
                g[kind] = {str(h): slot_to_str(s) for h, s in slots.items()}
                g[kind + "_timestamp"] = str(ts)

        for group_id, g in out["groups"].items():
            if "fact_yesterday" in g:
                continue
            hours, ts = previous_yesterday(previous.get("groups", {}).get(group_id, {}), today_ts)
            if hours:
                g["fact_yesterday"] = hours
                g["fact_yesterday_timestamp"] = ts

        out["fact_update"] = getattr(result.fact, "update", "")

    if result.preset:
        if hasattr(result.preset, "time_zone"):
            out["time_zone"] = result.preset.time_zone
        if hasattr(result.preset, "sch_names"):
            out["group_names"] = result.preset.sch_names
        if hasattr(result.preset, "days"):
            out["day_names"] = result.preset.days
        if hasattr(result.preset, "is_active"):
            out["is_active"] = result.preset.is_active

    if hasattr(result, "update_timestamp"):
        out["update_timestamp"] = result.update_timestamp

    carry_over(out, previous)
    return out


async def fetch_emergency_notice() -> str:
    """Перевіряє, чи на сторінці ДТЕК замість графіків показано модалку екстрених відключень."""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.goto(SCHEDULE_URL, wait_until="domcontentloaded", timeout=45000)
            try:
                await page.wait_for_selector("#modal-attention .m-attention__text", state="attached", timeout=20000)
            except Exception:
                await page.wait_for_timeout(4000)
            text = await page.evaluate(
                """() => {
                    const el = document.querySelector('#modal-attention .m-attention__text');
                    return el ? (el.textContent || '') : '';
                }"""
            )
            cleaned = re.sub(r"\s+", " ", text or "").strip()
            return cleaned
        finally:
            await browser.close()


def is_emergency_text(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in EMERGENCY_KEYWORDS)


def save_emergency(previous: dict, text: str):
    if not previous.get("groups"):
        raise RuntimeError("Немає попередніх груп, а сайт показує екстрені відключення")
    now_iso = datetime.now(timezone.utc).isoformat()
    data = dict(previous)
    data["generated_at"] = now_iso
    data["emergency"] = True
    data["emergency_text"] = text
    data["emergency_since"] = previous.get("emergency_since") if previous.get("emergency") else now_iso
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"🚨 Виявлено екстрені відключення: {text}")


async def fetch_result():
    cookies, csrf_token = await get_cleared_cookies(SCHEDULE_URL, show_browser=False)
    print(f"Отримано {len(cookies)} cookies, csrf={'ok' if csrf_token else 'none'}")

    if isinstance(cookies, dict):
        reserved = {"Domain", "Path", "Expires", "SameSite", "Secure", "HttpOnly", "Max-Age"}
        filtered_cookies = {k: v for k, v in cookies.items() if k not in reserved}
    else:
        filtered_cookies = {c["name"]: c["value"] for c in cookies if "name" in c and "value" in c}

    async with ClientSession(cookies=filtered_cookies) as session:
        async with DtekClient(REGION, ajax_url=AJAX_URL, session=session) as client:
            return await client.get_home_num(city=CITY, street=STREET)


async def main():
    print(f"[{datetime.now(timezone.utc)}] Починаємо отримання даних ДТЕК...")
    print(f"Використовуємо: city={CITY}, street={STREET}")
    previous = load_previous()

    # Швидка перевірка на екстрені відключення після першої невдачі (щоб не чекати 3 таймаути)
    result = None
    for attempt in range(1, 4):
        try:
            result = await asyncio.wait_for(fetch_result(), timeout=ATTEMPT_TIMEOUT)
            break
        except ImportError:
            raise
        except Exception as e:
            print(f"Спроба {attempt}/3 невдала: {e!r}")
            try:
                notice = await asyncio.wait_for(fetch_emergency_notice(), timeout=60)
                if is_emergency_text(notice):
                    save_emergency(previous, notice)
                    return
                if notice:
                    print(f"Знайдено #modal-attention (не екстрені): {notice[:200]}")
            except Exception as e2:
                print(f"Не вдалося перевірити #modal-attention: {e2!r}")

            if attempt == 3:
                raise
            await asyncio.sleep(20 * attempt)

    data = convert_schedule(result, previous)
    if not data["groups"]:
        notice = await asyncio.wait_for(fetch_emergency_notice(), timeout=60)
        if is_emergency_text(notice):
            save_emergency(previous, notice)
            return
        raise RuntimeError("Порожня відповідь: schedule.json не перезаписано")

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"Успішно записано у {OUTPUT_FILE}, груп: {len(data['groups'])}")


if __name__ == "__main__":
    asyncio.run(main())
