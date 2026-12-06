"""CoBuilt daily fuel-drain report.

Runs once a day (Render cron job). Pulls yesterday's fuel drains per truck
from Translink (Wialon Hosting API) and posts one Amharic message to the
CoBuilt Operation Updates Telegram group.

Environment variables:
  WIALON_TOKEN       Translink/Wialon access token (read-only)
  TELEGRAM_TOKEN     Bot token of @CobuiltFleetbot
  TELEGRAM_CHAT_ID   Group chat id (e.g. -1005604325795)
  WIALON_RESOURCE_ID Resource that runs reports (default 29779667)
  WIALON_GROUP_ID    Any unit group id used as report object (default 30073458)
  DRY_RUN=1          Print the message instead of sending it
"""
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://hst-api.wialon.com/wialon/ajax.html"
ADDIS = timezone(timedelta(hours=3))
MONTHS = ["ጃንዋሪ", "ፌብሩዋሪ", "ማርች", "ኤፕሪል", "ሜይ", "ጁን",
          "ጁላይ", "ኦገስት", "ሴፕቴምበር", "ኦክቶበር", "ኖቬምበር", "ዲሴምበር"]


def wialon(svc, params, sid=None):
    data = {"svc": svc, "params": json.dumps(params)}
    if sid:
        data["sid"] = sid
    req = urllib.request.Request(API, data=urllib.parse.urlencode(data).encode())
    with urllib.request.urlopen(req, timeout=120) as r:
        res = json.loads(r.read().decode())
    if isinstance(res, dict) and res.get("error"):
        raise RuntimeError(f"Wialon {svc} error {res['error']}: {res}")
    return res


def litres(text):
    m = re.search(r"\d+(?:\.\d+)?", str(text))
    return float(m.group()) if m else 0.0


def clean_name(name):
    # drop leading emoji/status markers such as "🟢"
    return re.sub(r"^[^0-9A-Za-zሀ-፿]+", "", name).strip()


def yesterday_drains(token, resource_id, group_id):
    sid = wialon("token/login", {"token": token, "fl": 1})["eid"]
    try:
        units = wialon("core/search_items", {
            "spec": {"itemsType": "avl_unit", "propName": "sys_name",
                     "propValueMask": "*", "sortType": "sys_name"},
            "force": 1, "flags": 1, "from": 0, "to": 0}, sid)["items"]
        cols = ["thefted", "thefts_count"]
        tpl = {"id": 0, "n": "daily", "ct": "avl_unit_group", "p": "",
               "tbl": [{"n": "unit_group_generic", "l": "g",
                        "c": json.dumps(cols), "cl": json.dumps(cols),
                        "s": "", "sl": "", "p": "",
                        "sch": {"f1": 0, "f2": 0, "t1": 0, "t2": 0, "m": 0, "y": 0, "w": 0},
                        "f": 0}]}
        today = datetime.now(ADDIS).replace(hour=0, minute=0, second=0, microsecond=0)
        start = today - timedelta(days=1)
        wialon("report/cleanup_result", {}, sid)
        rep = wialon("report/exec_report", {
            "reportResourceId": resource_id, "reportTemplateId": 0,
            "reportTemplate": tpl, "reportObjectId": group_id,
            "reportObjectSecId": 0,
            "reportObjectIdList": [u["id"] for u in units],
            "interval": {"from": int(start.timestamp()),
                         "to": int(today.timestamp()) - 1, "flags": 0}}, sid)
        drains = []
        tables = rep.get("reportResult", {}).get("tables", [])
        if tables:
            rows = wialon("report/get_result_rows",
                          {"tableIndex": 0, "indexFrom": 0, "indexTo": tables[0]["rows"]}, sid)
            for row in rows:
                c = [v.get("t") if isinstance(v, dict) else v for v in row["c"]]
                vol = litres(c[1])
                if vol > 0:
                    drains.append((clean_name(c[0]), vol))
        return start, drains
    finally:
        try:
            wialon("core/logout", {}, sid)
        except Exception:
            pass


def build_message(day, drains):
    head = f"📊 የትናንት የተሽከርካሪዎች ሪፖርት ({MONTHS[day.month - 1]} {day.day})"
    head = html.escape(head)
    if not drains:
        return head + "\n\nትናንት ነዳጅ ያወረደ የለም ✅"
    rows = []
    for name, _ in drains:
        plate, _, driver = name.partition(" ")
        rows.append((plate, driver))
    pw = max(len(p) for p, _ in rows)
    dw = max(len(d) for _, d in rows)
    lines = []
    for i, ((plate, driver), (_, vol)) in enumerate(zip(rows, drains), 1):
        lines.append(f"{i}  {plate.ljust(pw)}  {driver.ljust(dw)}  {vol:6.1f} ሊትር")
    total = sum(v for _, v in drains)
    table = html.escape("\n".join(lines))
    return (f"{head}\nነዳጅ ያወረዱ\n<pre>{table}</pre>\n"
            f"ጠቅላላ  {len(drains)} ተሽከርካሪዎች  -  {total:.1f} ሊትር ያህል ወርዷል።")


BRAKE_G = 0.60   # harsh braking threshold (g) - calibrated on real tracker data
ACCEL_G = 0.70   # harsh acceleration threshold (g)
MIN_SPEED = 10   # ignore bumps while stopped/crawling (km/h)


def count_events(msgs, param, threshold):
    """Count separate episodes where param >= threshold (consecutive messages = one event)."""
    events, above, seen = 0, False, False
    for m in msgs:
        v = (m.get("p") or {}).get(param)
        if v is None:
            continue
        seen = True
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        speed = ((m.get("pos") or {}).get("s")) or 0
        hit = v >= threshold and speed >= MIN_SPEED
        if hit and not above:
            events += 1
        above = hit
    return events if seen else None


def yesterday_harsh(token):
    sid = wialon("token/login", {"token": token, "fl": 1})["eid"]
    try:
        units = wialon("core/search_items", {
            "spec": {"itemsType": "avl_unit", "propName": "sys_name",
                     "propValueMask": "*", "sortType": "sys_name"},
            "force": 1, "flags": 1, "from": 0, "to": 0}, sid)["items"]
        today = datetime.now(ADDIS).replace(hour=0, minute=0, second=0, microsecond=0)
        start = today - timedelta(days=1)
        result = []
        for u in units:
            res = wialon("messages/load_interval", {
                "itemId": u["id"], "timeFrom": int(start.timestamp()),
                "timeTo": int(today.timestamp()) - 1,
                "flags": 0, "flagsMask": 0xFF00, "loadCount": 0xFFFFFFFF}, sid)
            msgs = sorted(res.get("messages", []), key=lambda m: m.get("t", 0))
            wialon("messages/unload", {}, sid)
            brk = count_events(msgs, "wln_brk_max", BRAKE_G)
            acc = count_events(msgs, "wln_accel_max", ACCEL_G)
            if brk is None and acc is None:
                continue  # tracker doesn't report these readings
            result.append((clean_name(u["nm"]), brk or 0, acc or 0))
        return start, result
    finally:
        try:
            wialon("core/logout", {}, sid)
        except Exception:
            pass


def build_harsh_message(day, rows):
    head = html.escape(f"📊 የትናንት የአሽከርካሪዎች ሪፖርት ({MONTHS[day.month - 1]} {day.day})")
    sub = "ድንገተኛ ፍሬን መያዝ እና ድንገተኛ ፍጥነት መጨመር"
    if not rows:
        return head + "\n" + sub + "\n\nመረጃ አልተገኘም።"
    rows = sorted(rows, key=lambda r: -(r[1] + r[2]))
    split = [(n.partition(" ")[0], n.partition(" ")[2], b, a) for n, b, a in rows]
    pw = max(len(p) for p, *_ in split)
    dw = max(len(d) for _, d, *_ in split)
    lines = []
    for i, (plate, driver, b, a) in enumerate(split, 1):
        flag = " ⚠️" if b + a > 0 else ""
        lines.append(f"{i}  {plate.ljust(pw)}  {driver.ljust(dw)}  ፍሬን {b:>2}  ፍጥነት {a:>2}{flag}")
    tb = sum(r[2] for r in split)
    ta = sum(r[3] for r in split)
    clean = sum(1 for r in split if r[2] + r[3] == 0)
    table = html.escape("\n".join(lines))
    return (f"{head}\n{sub}\n<pre>{table}</pre>\n"
            f"ጠቅላላ: ድንገተኛ ፍሬን {tb} ጊዜ  |  ድንገተኛ ፍጥነት መጨመር {ta} ጊዜ\n"
            f"✅ ምንም ያልተመዘገበባቸው: {clean} ተሽከርካሪዎች")


WARN_AT = 3      # warn a driver once per day when a count reaches this
SLOT_MIN = 30    # watch runs every 30 minutes


def watch_warnings(token, slot_end):
    """Return warning texts for trucks whose count today crossed WARN_AT in the last slot."""
    day_start = slot_end.replace(hour=0, minute=0, second=0, microsecond=0)
    slot_start = slot_end - timedelta(minutes=SLOT_MIN)
    if slot_start < day_start:
        return []
    sid = wialon("token/login", {"token": token, "fl": 1})["eid"]
    warnings = []
    try:
        units = wialon("core/search_items", {
            "spec": {"itemsType": "avl_unit", "propName": "sys_name",
                     "propValueMask": "*", "sortType": "sys_name"},
            "force": 1, "flags": 1, "from": 0, "to": 0}, sid)["items"]
        for u in units:
            res = wialon("messages/load_interval", {
                "itemId": u["id"], "timeFrom": int(day_start.timestamp()),
                "timeTo": int(slot_end.timestamp()) - 1,
                "flags": 0, "flagsMask": 0xFF00, "loadCount": 0xFFFFFFFF}, sid)
            msgs = sorted(res.get("messages", []), key=lambda m: m.get("t", 0))
            wialon("messages/unload", {}, sid)
            before = [m for m in msgs if m.get("t", 0) < slot_start.timestamp()]
            name = clean_name(u["nm"])
            for param, th, what in (
                    ("wln_brk_max", BRAKE_G, "ፍሬን አያያዝ"),
                    ("wln_accel_max", ACCEL_G, "የፍጥነት አጨማመር")):
                now_n = count_events(msgs, param, th) or 0
                prev_n = count_events(before, param, th) or 0
                if prev_n < WARN_AT <= now_n:
                    warnings.append(
                        f"{name} ዛሬ {now_n} ግዜ ያክል ትክክል ያለሆነ {what} ተጠቅመሃል። "
                        f"እባክህ ተጠንቅቀህ አሽከርክር!")
        return warnings
    finally:
        try:
            wialon("core/logout", {}, sid)
        except Exception:
            pass


WARN_OVER = 3  # send a personal warning when a driver has MORE than this many events


def build_driver_warnings(rows):
    """One warning message per truck whose braking or acceleration count is > WARN_OVER."""
    msgs = []
    for name, brk, acc in rows:
        parts = []
        if brk > WARN_OVER:
            parts.append(f"ትላንት ({brk}) ግዜ ያክል ትክክል ያለሆነ ፍሬን አያያዝ ተጠቅመሃል።")
        if acc > WARN_OVER:
            prefix = "እንዲሁም " if parts else "ትላንት "
            parts.append(f"{prefix}({acc}) ግዜ ያክል ትክክል ያለሆነ የፍጥነት አጨማመር ተጠቅመሃል።")
        if parts:
            msgs.append(html.escape(f"{name} " + " ".join(parts)
                                    + " እባክህ ተጠንቅቀህ አሽከርክር!\nCoBuilt Concrete, Fleet Managment"))
    return msgs


def send_telegram(token, chat_id, text):
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text,
                                   "parse_mode": "HTML"}).encode()
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=60) as r:
        res = json.loads(r.read().decode())
    if not res.get("ok"):
        raise RuntimeError(f"Telegram error: {res}")


def main():
    wtoken = re.sub(r"[\s\"']", "", os.environ.get("WIALON_TOKEN", ""))
    if len(wtoken) != 72:
        raise RuntimeError(f"WIALON_TOKEN should be 72 characters, got {len(wtoken)}")
    only = os.environ.get("ONLY", "").strip().lower()
    dry = os.environ.get("DRY_RUN") == "1"
    errors = []

    # The job runs every 30 minutes. Daily reports only go out in the 08:00 slot;
    # the harsh-driving watch runs every time.
    now = datetime.now(ADDIS)
    slot_end = now.replace(minute=(now.minute // SLOT_MIN) * SLOT_MIN, second=0, microsecond=0)
    daily_slot = os.environ.get("DAILY_HOUR", "8")
    is_daily = slot_end.hour == int(daily_slot) and slot_end.minute == 0
    if only in ("", "all") and not is_daily:
        only = "watch"
    drivers_chat = os.environ.get("DRIVERS_CHAT_ID")

    if only in ("", "all", "watch") and drivers_chat:
        try:
            for w in watch_warnings(wtoken, slot_end):
                print(w)
                if not dry:
                    send_telegram(os.environ["TELEGRAM_TOKEN"], drivers_chat, html.escape(w))
        except Exception as e:
            errors.append(f"watch: {e}")
        if only == "watch":
            if errors:
                raise RuntimeError("; ".join(errors))
            return

    if only in ("", "all", "fuel"):
        try:
            day, drains = yesterday_drains(
                wtoken,
                int(os.environ.get("WIALON_RESOURCE_ID", "29779667")),
                int(os.environ.get("WIALON_GROUP_ID", "30073458")))
            msg = build_message(day, drains)
            print(msg)
            if not dry:
                send_telegram(os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"], msg)
                print("Fuel report sent.")
        except Exception as e:
            errors.append(f"fuel: {e}")

    drivers_chat = os.environ.get("DRIVERS_CHAT_ID")
    if only in ("", "all", "harsh") and drivers_chat:
        try:
            day, rows = yesterday_harsh(wtoken)
            msg = build_harsh_message(day, rows)
            print(msg)
            warnings = build_driver_warnings(rows)
            for w in warnings:
                print("---\n" + w)
            if not dry:
                send_telegram(os.environ["TELEGRAM_TOKEN"], drivers_chat, msg)
                print("Harsh driving report sent.")
                for w in warnings:
                    send_telegram(os.environ["TELEGRAM_TOKEN"], drivers_chat, w)
                print(f"{len(warnings)} driver warnings sent.")
        except Exception as e:
            errors.append(f"harsh: {e}")

    if errors:
        raise RuntimeError("; ".join(errors))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"FAILED: {e}", file=sys.stderr)
        sys.exit(1)
