import asyncio
import json
import os
import re
from datetime import datetime, timezone

from aiohttp import ClientSession, ClientTimeout

# ================= НАЛАШТУВАННЯ =================
SOURCE_MODE = os.environ.get("DTEK_SOURCE", "mirror_first").strip().lower()
MIRROR_URL = os.environ.get(
    "DTEK_MIRROR_URL",
    "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json",
)
SCHEDULE_URL = "https://www.dtek-krem.com.ua/ua/shutdowns"
OUTPUT_FILE = "schedule.json"
MAX_DAY_GAP = 90000
MIRROR_MAX_AGE_HOURS = 12
DIRECT_WAIT_SEC = 20

EMERGENCY_PHRASES = (
    "екстрені відключення",
    "екстрене відключення",
    "введені екстрені",
    "запроваджено екстрені",
    "аварійні відключення",
    "графіки не діють",
    "графіки відключень не діють",
    "графіки відключень при цьому не діють",
    "графіки тимчасово не діють",
)
CANCEL_PHRASES = (
    "скасовано",
    "відмінено",
    "відновлюється робота за графіками",
    "повертаємося до графіків",
)
# ================================================


def log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def is_emergency_text(text: str) -> bool:
    t = normalize_text(text)
    if not t:
        return False
    if any(p in t for p in CANCEL_PHRASES) and "не діють" not in t:
        return False
    return any(p in t for p in EMERGENCY_PHRASES)


def load_previous() -> dict:
    try:
        with open(OUTPUT_FILE, encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def parse_iso_age_hours(iso_str: str):
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
    except Exception:
        return None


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
        have = {
            g.get(k + "_timestamp")
            for k in ("fact", "fact_tomorrow", "fact_yesterday")
            if k in g
        }
        pg = prev_groups.get(gid, {})
        for kind in ("fact", "fact_tomorrow"):
            ts = pg.get(kind + "_timestamp")
            if kind not in g and pg.get(kind) and ts and ts not in have:
                g[kind] = pg[kind]
                g[kind + "_timestamp"] = ts
                have.add(ts)
    if not data.get("fact_update") and previous.get("fact_update"):
        data["fact_update"] = previous["fact_update"]


def normalize_dtek_payload(
    raw: dict,
    previous: dict,
    source: str,
    emergency_text: str = "",
) -> dict:
    now_iso = datetime.now(timezone.utc).isoformat()
    out = {
        "generated_at": now_iso,
        "source": source,
        "groups": {},
    }

    preset = raw.get("preset") or {}
    preset_data = preset.get("data") or {}
    if isinstance(preset_data, dict):
        for gid, group_days in preset_data.items():
            if not isinstance(group_days, dict):
                continue
            out["groups"][str(gid)] = {
                "preset": {
                    str(day_num): {
                        str(h): str(s)
                        for h, s in day_slots.items()
                    }
                    for day_num, day_slots in group_days.items()
                    if isinstance(day_slots, dict)
                }
            }

    fact = raw.get("fact") or {}
    fact_data = fact.get("data") or {}
    today_raw = fact.get("today")
    if today_raw is not None and isinstance(fact_data, dict) and fact_data:
        today_ts = str(today_raw)
        try:
            today_i = int(today_ts)
            ts_keys = []
            for k in fact_data:
                try:
                    ts_keys.append(int(k))
                except (TypeError, ValueError):
                    continue
            future = sorted(t for t in ts_keys if t > today_i)
            tomorrow_i = future[0] if future and future[0] - today_i <= MAX_DAY_GAP else None

            for ts, groups_fact in fact_data.items():
                if not isinstance(groups_fact, dict):
                    continue
                try:
                    ts_i = int(ts)
                except (TypeError, ValueError):
                    continue
                if ts_i == today_i:
                    kind = "fact"
                elif tomorrow_i is not None and ts_i == tomorrow_i:
                    kind = "fact_tomorrow"
                elif 0 < today_i - ts_i <= MAX_DAY_GAP:
                    kind = "fact_yesterday"
                else:
                    continue
                for group_id, slots in groups_fact.items():
                    if not isinstance(slots, dict):
                        continue
                    g = out["groups"].setdefault(str(group_id), {})
                    g[kind] = {str(h): str(s) for h, s in slots.items()}
                    g[kind + "_timestamp"] = str(ts)

            for group_id, g in out["groups"].items():
                if "fact_yesterday" in g:
                    continue
                hours, ts = previous_yesterday(
                    previous.get("groups", {}).get(group_id, {}),
                    today_ts,
                )
                if hours:
                    g["fact_yesterday"] = hours
                    g["fact_yesterday_timestamp"] = ts
        except (TypeError, ValueError):
            log(f"Увага: некоректний fact.today={today_raw!r}")

    out["fact_update"] = fact.get("update") or ""
    if "time_zone" in preset:
        out["time_zone"] = preset["time_zone"]
    if "sch_names" in preset:
        out["group_names"] = preset["sch_names"]
    if "days" in preset:
        out["day_names"] = preset["days"]
    if "is_active" in preset:
        out["is_active"] = preset["is_active"]

    if raw.get("updateTimestamp"):
        out["update_timestamp"] = raw["updateTimestamp"]
    elif raw.get("lastUpdated"):
        out["update_timestamp"] = raw["lastUpdated"]
    elif previous.get("update_timestamp"):
        out["update_timestamp"] = previous["update_timestamp"]

    if raw.get("lastUpdated"):
        out["mirror_last_updated"] = raw["lastUpdated"]

    # Якщо груп у новому payload немає (наприклад, лише повідомлення про екстрені), беремо старі для структури
    if not out["groups"] and previous.get("groups"):
        out["groups"] = json.loads(json.dumps(previous["groups"]))

    carry_over(out, previous)

    att_text = (emergency_text or "").strip()
    if not att_text:
        att = raw.get("attention")
        if isinstance(att, dict):
            att_text = str(att.get("text") or "").strip()
        elif isinstance(att, str):
            att_text = att.strip()

    emerg = is_emergency_text(att_text)
    out["emergency"] = emerg
    out["emergency_text"] = att_text if emerg else ""
    if emerg:
        if previous.get("emergency") and previous.get("emergency_since"):
            out["emergency_since"] = previous["emergency_since"]
        else:
            out["emergency_since"] = now_iso
    else:
        out.pop("emergency_since", None)

    return out


async def fetch_from_mirror(previous: dict) -> tuple[dict, float | None]:
    log(f"Завантажуємо дзеркало: {MIRROR_URL}")
    timeout = ClientTimeout(total=30)
    headers = {
        "User-Agent": "dtek-data-fetcher/1.0",
        "Cache-Control": "no-cache",
    }
    async with ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(MIRROR_URL) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Дзеркало повернуло HTTP {resp.status}")
            raw = await resp.json(content_type=None)

    if not isinstance(raw, dict):
        raise RuntimeError("Дзеркало повернуло некоректний JSON")

    status = raw.get("lastUpdateStatus")
    if isinstance(status, dict) and status.get("ok") is False:
        log("Попередження: дзеркало має lastUpdateStatus.ok=false")

    age_h = parse_iso_age_hours(raw.get("lastUpdated", ""))
    if age_h is not None:
        log(f"Дзеркало оновлено {age_h:.2f} год тому")

    out = normalize_dtek_payload(
        raw,
        previous,
        source="uapowerguardkit/outage-data-ua",
    )
    if not out["groups"] and not out["emergency"]:
        raise RuntimeError("У дзеркалі немає ані графіків, ані екстреного сповіщення")

    log(
        f"Дзеркало OK: груп={len(out['groups'])}, "
        f"emergency={out['emergency']}, fact_update={out['fact_update']!r}"
    )
    return out, age_h


async def fetch_direct_playwright(previous: dict) -> dict:
    from playwright.async_api import async_playwright

    STEALTH_JS = """
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        Object.defineProperty(navigator, 'languages', { get: () => ['uk-UA', 'uk', 'en-US', 'en'] });
        Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
        window.chrome = { runtime: {} };
    """

    log(f"Прямий запит через Playwright: {SCHEDULE_URL}")
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        )
        try:
            tmp_ctx = await browser.new_context()
            raw_ua = await (await tmp_ctx.new_page()).evaluate("navigator.userAgent")
            await tmp_ctx.close()
            clean_ua = raw_ua.replace("HeadlessChrome/", "Chrome/")

            context = await browser.new_context(
                user_agent=clean_ua,
                locale="uk-UA",
                timezone_id="Europe/Kyiv",
                viewport={"width": 1366, "height": 768},
            )
            await context.add_init_script(STEALTH_JS)
            page = await context.new_page()

            resp = await page.goto(SCHEDULE_URL, wait_until="domcontentloaded", timeout=35000)
            http_status = resp.status if resp else None
            log(f"HTTP статус: {http_status}")

            deadline = asyncio.get_event_loop().time() + DIRECT_WAIT_SEC
            while asyncio.get_event_loop().time() < deadline:
                try:
                    state = await page.evaluate("""() => {
                        const modalEl = document.querySelector('#modal-attention .m-attention__text')
                                     || document.querySelector('#modal-attention');
                        const modalText = modalEl ? (modalEl.innerText || modalEl.textContent || '').trim() : '';
                        const discon = window.DisconSchedule || null;
                        const hasIncapsula = !!document.querySelector('script[src*="_Incapsula_Resource"], iframe[src*="_Incapsula_Resource"]');
                        return { modalText, discon, hasIncapsula };
                    }""")
                except Exception:
                    await asyncio.sleep(1.5)
                    continue

                if state["modalText"] and is_emergency_text(state["modalText"]):
                    log("Виявлено #modal-attention з екстреними відключеннями")
                    out = json.loads(json.dumps(previous)) if previous else {"groups": {}}
                    out["generated_at"] = datetime.now(timezone.utc).isoformat()
                    out["source"] = "dtek-krem.com.ua"
                    out["emergency"] = True
                    out["emergency_text"] = state["modalText"]
                    out["emergency_since"] = (
                        previous["emergency_since"]
                        if previous.get("emergency") and previous.get("emergency_since")
                        else out["generated_at"]
                    )
                    return out

                if isinstance(state["discon"], dict) and (
                    state["discon"].get("fact") or state["discon"].get("preset")
                ):
                    log("Отримано window.DisconSchedule напряму")
                    return normalize_dtek_payload(
                        state["discon"],
                        previous,
                        source="dtek-krem.com.ua",
                        emergency_text=state["modalText"],
                    )

                if http_status == 403 and state["hasIncapsula"]:
                    cookies = [c["name"] for c in await context.cookies()]
                    raise RuntimeError(
                        f"WAF Incapsula 403 блокує IP раннера (cookies={cookies})"
                    )

                await asyncio.sleep(2.0)

            cookies = [c["name"] for c in await context.cookies()]
            raise RuntimeError(
                f"Таймаут прямого запиту: status={http_status}, cookies={cookies}"
            )
        finally:
            await browser.close()


def save_output(data: dict):
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log(
        f"Збережено {OUTPUT_FILE}: source={data.get('source')}, "
        f"emergency={data.get('emergency')}, groups={len(data.get('groups', {}))}"
    )


async def main():
    previous = load_previous()
    log(f"Режим джерела: {SOURCE_MODE}")

    mirror_data = None
    mirror_err = None
    direct_err = None

    if SOURCE_MODE in ("mirror_first", "mirror_only"):
        try:
            mirror_data, age_h = await fetch_from_mirror(previous)
            if SOURCE_MODE == "mirror_only" or age_h is None or age_h <= MIRROR_MAX_AGE_HOURS:
                save_output(mirror_data)
                return
            log(f"Дзеркало старіше за {MIRROR_MAX_AGE_HOURS} год — пробуємо прямий запит")
        except Exception as e:
            mirror_err = e
            log(f"Дзеркало недоступне: {e}")
            if SOURCE_MODE == "mirror_only":
                raise

    if SOURCE_MODE in ("mirror_first", "direct_only"):
        try:
            direct_data = await fetch_direct_playwright(previous)
            save_output(direct_data)
            return
        except Exception as e:
            direct_err = e
            log(f"Прямий запит не вдався: {e}")

    if mirror_data is not None:
        log("Використовуємо дані з дзеркала попри вік, бо прямий запит заблоковано")
        save_output(mirror_data)
        return

    raise RuntimeError(
        f"Не вдалося оновити дані. mirror={mirror_err!r}, direct={direct_err!r}"
    )


if __name__ == "__main__":
    asyncio.run(main())
