import asyncio
import json
import os
import re
from datetime import datetime, timezone

from aiohttp import ClientSession
from dtek_client import DtekClient
from dtek_client.browser_auth import get_cleared_cookies
from playwright.async_api import async_playwright

# ================= НАЛАШТУВАННЯ =================
SCHEDULE_URL = "https://www.dtek-krem.com.ua/ua/shutdowns"
AJAX_URL = "https://www.dtek-krem.com.ua/ua/ajax"
REGION = "krem"
CITY = os.environ.get("DTEK_CITY", "м. Ірпінь")
STREET = os.environ.get("DTEK_STREET", "вул. Незалежності")
OUTPUT_FILE = "schedule.json"
ATTEMPT_TIMEOUT = 90
MAX_DAY_GAP = 90000
MAX_ATTEMPTS = 2
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
EMERGENCY_KEYWORDS = (
    "екстрені відключення",
    "аварійні відключення",
    "графіки відключень при цьому не діють",
    "графіки не діють",
)
# ================================================


def log(msg: str):
    print(f"[{datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def slot_to_str(status) -> str:
    if status is None:
        return "unknown"
    if hasattr(status, "value"):
        return status.value
    return str(status)


def normalize_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ").replace("\u202f", " ")).strip()


def is_emergency_text(text: str) -> bool:
    low = normalize_text(text).lower()
    if not low:
        return False
    return any(k in low for k in EMERGENCY_KEYWORDS)


def load_previous() -> dict:
    try:
        with open(OUTPUT_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_json(data: dict):
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def save_emergency(previous: dict, emergency_text: str):
    now_iso = datetime.now(timezone.utc).isoformat()
    out = dict(previous) if isinstance(previous, dict) else {}
    out.setdefault("groups", {})
    out["generated_at"] = now_iso
    out["emergency"] = True
    out["emergency_text"] = normalize_text(emergency_text)
    if not previous.get("emergency") or not out.get("emergency_since"):
        out["emergency_since"] = now_iso
    out["is_active"] = False
    save_json(out)
    log(f"Збережено режим ЕКСТРЕНИХ відключень: {out['emergency_text'][:120]}")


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


def filter_cookies(cookies) -> dict:
    if isinstance(cookies, dict):
        reserved = {"Domain", "Path", "Expires", "SameSite", "Secure", "HttpOnly", "Max-Age"}
        return {k: v for k, v in cookies.items() if k not in reserved}
    return {c["name"]: c["value"] for c in cookies if "name" in c and "value" in c}


async def inspect_page_playwright(wait_sec: int = 40):
    """Відкриває сторінку один раз і повертає:
    (emergency_text_or_None, cookies_dict, csrf_token_or_None).
    """
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        try:
            context = await browser.new_context(
                user_agent=USER_AGENT,
                locale="uk-UA",
                viewport={"width": 1366, "height": 900},
            )
            page = await context.new_page()
            log(f"Відкриваємо {SCHEDULE_URL}...")
            await page.goto(SCHEDULE_URL, wait_until="domcontentloaded", timeout=45000)

            deadline = asyncio.get_running_loop().time() + wait_sec
            modal_text = ""
            csrf_token = None

            while asyncio.get_running_loop().time() < deadline:
                state = await page.evaluate("""() => {
                    const modal = document.querySelector('#modal-attention .m-attention__text')
                               || document.querySelector('#modal-attention');
                    const metaCsrf = document.querySelector('meta[name="csrf-token"]');
                    const inputCsrf = document.querySelector('input[name="_csrf-dtek-krem"], input[name^="_csrf"]');
                    return {
                        url: location.href,
                        title: document.title || '',
                        modalText: modal ? (modal.innerText || modal.textContent || '').trim() : '',
                        csrf: (metaCsrf && metaCsrf.content) || (inputCsrf && inputCsrf.value) || null,
                        hasForm: !!document.querySelector('#discon_form, #city, input[name="city"]')
                    };
                }""")

                modal_text = normalize_text(state.get("modalText", ""))
                csrf_token = state.get("csrf")

                if modal_text and is_emergency_text(modal_text):
                    log(f"Знайдено #modal-attention (title='{state.get('title')}')")
                    cookies = filter_cookies(await context.cookies())
                    return modal_text, cookies, csrf_token

                if csrf_token and state.get("hasForm"):
                    log(f"Знайдено форму графіка (csrf=ok, title='{state.get('title')}')")
                    cookies = filter_cookies(await context.cookies())
                    return None, cookies, csrf_token

                await asyncio.sleep(1.5)

            # Після таймауту логуємо діагностику, що саме показав сайт
            diag = await page.evaluate("""() => ({
                url: location.href,
                title: document.title || '',
                hasMetaCsrf: !!document.querySelector('meta[name="csrf-token"]'),
                hasInputCsrf: !!document.querySelector('input[name^="_csrf"]'),
                hasModal: !!document.querySelector('#modal-attention'),
                snippet: (document.body && document.body.innerText || '').slice(0, 260)
            })""")
            log(
                f"Таймаут очікування сторінки: title='{diag['title']}', url='{diag['url']}', "
                f"meta_csrf={diag['hasMetaCsrf']}, input_csrf={diag['hasInputCsrf']}, "
                f"modal={diag['hasModal']}"
            )
            if diag.get("snippet"):
                log(f"Початок тексту: {normalize_text(diag['snippet'])}")

            if modal_text and is_emergency_text(modal_text):
                cookies = filter_cookies(await context.cookies())
                return modal_text, cookies, csrf_token

            cookies = filter_cookies(await context.cookies())
            return None, cookies, csrf_token
        finally:
            await browser.close()


async def fetch_schedule_with_cookies(cookies: dict):
    async with ClientSession(cookies=cookies, headers={"User-Agent": USER_AGENT}) as session:
        async with DtekClient(REGION, ajax_url=AJAX_URL, session=session) as client:
            return await client.get_home_num(city=CITY, street=STREET)


async def attempt_fetch(previous: dict) -> str:
    emergency_text, cookies, csrf_token = await inspect_page_playwright(wait_sec=40)
    log(f"Отримано {len(cookies)} cookies, csrf={'ok' if csrf_token else 'none'}")

    if emergency_text:
        save_emergency(previous, emergency_text)
        return "emergency"

    # Спочатку пробуємо cookies з нашої ж сесії
    if cookies and csrf_token:
        result = await fetch_schedule_with_cookies(cookies)
        out = convert_schedule(result, previous)
        save_json(out)
        log(f"Збережено графік для {len(out.get('groups', {}))} груп")
        return "schedule"

    # Запасний варіант — штатний get_cleared_cookies (якщо сторінка змінилась)
    log("Пробуємо запасний get_cleared_cookies()...")
    raw_cookies, _ = await get_cleared_cookies(SCHEDULE_URL, show_browser=False)
    filtered = filter_cookies(raw_cookies)
    log(f"get_cleared_cookies повернув {len(filtered)} cookies")
    result = await fetch_schedule_with_cookies(filtered)
    out = convert_schedule(result, previous)
    save_json(out)
    log(f"Збережено графік для {len(out.get('groups', {}))} груп")
    return "schedule"


async def main():
    log(f"Починаємо отримання даних ДТЕК (city={CITY}, street={STREET})...")
    previous = load_previous()
    last_err = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            log(f"Спроба {attempt}/{MAX_ATTEMPTS}")
            status = await asyncio.wait_for(attempt_fetch(previous), timeout=ATTEMPT_TIMEOUT)
            log(f"Готово: {status}")
            return
        except Exception as e:
            last_err = e
            log(f"Спроба {attempt}/{MAX_ATTEMPTS} невдала: {type(e).__name__}: {e}")
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(3)

    raise RuntimeError(f"Усі {MAX_ATTEMPTS} спроби невдалі: {last_err}")


if __name__ == "__main__":
    asyncio.run(main())
