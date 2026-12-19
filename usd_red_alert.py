"""Bản tin USD chính thức. Yêu cầu Python 3.11+ và dữ liệu múi giờ hệ thống.

Chạy trực tiếp chỉ xem trước. Workflow daily_alert.yml tách riêng bước gửi
để không cần cấp thông tin Telegram cho bước đọc lịch.
"""

import argparse
import html
import http.client
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

VN = ZoneInfo("Asia/Ho_Chi_Minh")
NY = ZoneInfo("America/New_York")
DAY = timedelta(days=1)
FRIDAY, SATURDAY, SUNDAY = 4, 5, 6
WEEK = ("THỨ 2", "THỨ 3", "THỨ 4", "THỨ 5", "THỨ 6", "THỨ 7", "CHỦ NHẬT")
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
SMT_URL = "https://showmytrades.com/api/public/calendar/v1?currency=USD&impact=high,holiday&days=30"
MAX_BYTES = 2_000_000
DIVIDER = "\n\n──────────────\n\n"
RED, GRAY, CLEAR, WARNING = "🔴", "⚪️", "✅", "⚠️"


class Unverified(Exception):
    """Lý do an toàn để hiển thị, không chứa nội dung thô của API."""


def require(ok, reason):
    if not ok:
        raise Unverified(reason)


def at(day, hour=0, tz=VN):
    return datetime.combine(day, time(hour), tz)


def day_name(day):
    return f"{WEEK[day.weekday()]} ({day:%d/%m/%Y})"


def timestamp(raw):
    stamp = datetime.fromisoformat(raw)
    require(stamp.tzinfo is not None, "Thiếu múi giờ của sự kiện.")
    return stamp.astimezone(UTC)


def clean(value):
    require(isinstance(value, str) and value.strip(), "Có trường văn bản trống hoặc sai kiểu.")
    require(not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value), "Ký tự không hợp lệ.")
    return " ".join(value.split())


def download(url):
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "Lich-thi-dau/2.0 (USD calendar)"}
    )
    with urllib.request.urlopen(request, timeout=18) as response:
        require(response.status == 200, f"HTTP {response.status}.")
        raw = response.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES, "Phản hồi quá lớn.")
    return json.loads(raw)


@dataclass(frozen=True)
class Event:
    when: datetime  # UTC
    title: str
    red: bool
    all_day: bool = False
    status: str = "scheduled"

    @property
    def day(self):
        return self.when.astimezone(NY if self.all_day else VN).date()


@dataclass
class Bulletin:
    blocks: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def message(self):
        return DIVIDER.join(self.blocks)


def sunday(day):
    return day - ((day.weekday() + 1) % 7) * DAY


def parse_ff(rows, day, report):
    """FF không có from/to. Suy ra tuần theo ngày New York của toàn bộ lịch."""
    require(isinstance(rows, list) and rows, "Lịch tuần trống hoặc sai định dạng.")
    weeks = set()
    events = []
    usd_count = 0
    for item in rows:
        stamp = timestamp(item["date"])
        weeks.add(sunday(stamp.astimezone(NY).date()))
        if clean(item["country"]).upper() != "USD":
            continue
        usd_count += 1
        kind = clean(item["impact"]).casefold()
        if kind in {"medium", "low"}:
            continue
        require(kind in {"high", "holiday", "non-economic"}, "Nhãn tác động USD chưa hỗ trợ.")
        title = clean(item["title"])
        # Giữ giờ của Non-Economic. Chỉ coi ngày lễ hoặc cờ cả ngày là All Day.
        all_day = kind != "high" and (
            kind == "holiday"
            or title.casefold() == "bank holiday"
            or item.get("all_day") is True
            or item.get("allDay") is True
        )
        events.append(Event(stamp, title, kind == "high", all_day))

    require(len(weeks) == 1, "Không xác định được một tuần nhất quán từ JSON.")
    start = weeks.pop()
    report.notes.append(
        f"Forex Factory · Tuần {start:%d/%m/%Y} – {start + 6 * DAY:%d/%m/%Y}"
        f" · {len(rows)} sự kiện, {usd_count} mục USD trước khi lọc."
    )
    require(start == sunday(day), "Ngày chạy nằm ngoài tuần mà Forex Factory trả về.")
    require(usd_count, "Không thấy bất kỳ bản ghi USD nào trong cả tuần.")
    return events


def parse_smt(data, now, report):
    first, last = timestamp(data["from"]), timestamp(data["to"])
    generated = timestamp(data["generated_at"])
    rows = data["events"]
    require(first <= generated < last, "Khoảng thời gian không hợp lệ.")
    require(
        isinstance(rows, list) and type(data["count"]) is int and len(rows) == data["count"],
        "Danh sách không khớp với số sự kiện API công bố.",
    )
    report.notes.append(
        f"ShowMyTrades · {first.astimezone(VN):%d/%m/%Y %H:%M} – "
        f"{last.astimezone(VN):%d/%m/%Y %H:%M} (VN) · {len(rows)} mục."
    )
    # So với thời điểm tải thật, không so với ngày người dùng muốn mô phỏng.
    require(
        -timedelta(minutes=10) <= now - generated <= timedelta(hours=2),
        "Dữ liệu quá 2 giờ hoặc đồng hồ nguồn không khớp.",
    )
    require(rows, "Danh sách 30 ngày trống.")
    by_id = {}
    for item in rows:
        if clean(item["currency"]).upper() != "USD":
            continue
        kind = clean(item["impact"]).casefold()
        if kind in {"medium", "low"}:
            continue
        require(kind in {"high", "holiday"}, "Nhãn tác động USD chưa hỗ trợ.")
        status = clean(item["status"]).casefold()
        if status in {"cancelled", "canceled"}:
            continue
        require(status in {"scheduled", "tentative", "moved"}, "Trạng thái chưa hỗ trợ.")
        stamp = timestamp(item["time"])
        require(
            type(item["ts"]) is int and item["ts"] == stamp.timestamp() and first <= stamp <= last,
            "Mốc thời gian của sự kiện không khớp.",
        )
        key = clean(item["id"])
        event = Event(stamp, clean(item["title"]), kind == "high", kind == "holiday", status)
        require(key not in by_id or by_id[key] == event, "Hai sự kiện khác nhau có cùng ID.")
        by_id[key] = event
    require(by_id, "Không có bản ghi USD hợp lệ trong toàn bộ phản hồi.")
    return list(by_id.values()), first, last


def read_source(name, url, parser, report, fetch):
    """Lỗi một nguồn không làm mất nội dung từ nguồn còn lại."""
    try:
        data = fetch(url)
        return parser(data)
    except Unverified as exc:
        reason = str(exc)
    except urllib.error.HTTPError as exc:
        reason = f"HTTP {exc.code}."
    except (OSError, http.client.HTTPException):
        reason = "Lỗi kết nối hoặc hết thời gian chờ."
    except (ValueError, KeyError, IndexError, AttributeError, TypeError, OverflowError, RecursionError):
        reason = "Không đọc được cấu trúc hoặc thời gian của dữ liệu."
    report.errors.append(f"{name} · {reason}")
    return None


def group(header, rows):
    # Loại bản trùng, vẫn giữ hai tiêu đề khác nhau cùng giờ.
    seen = set()
    lines = []
    for event in sorted(rows, key=lambda e: (not e.all_day, e.when, e.title.casefold())):
        key = (event.day if event.all_day else event.when, event.title.casefold())
        if key in seen:
            continue
        seen.add(key)
        label = "All Day [USD]" if event.all_day else event.when.astimezone(VN).strftime("%H:%M")
        note = {"tentative": " (dự kiến)", "moved": " (đã đổi lịch)"}.get(event.status, "")
        lines.append(f"• <b>{label}</b> — {html.escape(event.title, quote=False)}{note}")
    return header + "\n" + "\n".join(lines) if lines else ""


@dataclass
class News:
    """None là chưa xác minh. Danh sách rỗng là đã kiểm tra và không có tin."""
    red: list[Event] | None
    gray: list[Event] | None
    saturday: list[Event] = field(default_factory=list)

    @property
    def icon(self):
        if self.red is None or self.gray is None:
            return WARNING
        if self.gray:
            return GRAY
        if self.red or self.saturday:
            return RED
        return CLEAR


def ff_news(day, events):
    """Thứ 6 tính cả tin Đỏ đầu thứ 7 vào biểu tượng thứ nhất."""
    if events is None:
        return News(None, None), News(None, None)
    tomorrow = day + DAY
    start, midnight, end = at(day, 6), at(tomorrow), at(tomorrow, 6)
    today = News(
        [e for e in events if e.red and start <= e.when < midnight],
        [e for e in events if not e.red and e.day == day],
    )
    early = [e for e in events if e.red and midnight <= e.when < end]
    if day.weekday() == FRIDAY:
        today.saturday = early
        return today, None  # Phần thứ 2 sẽ lấy từ ShowMyTrades.
    return today, News(early, [e for e in events if not e.red and e.day == tomorrow])


def monday_news(monday, feed, report):
    """Kiểm tra riêng hai khoảng để giữ phần đã xác minh khi thiếu dữ liệu."""
    if feed is None:
        return News(None, None)
    events, first, last = feed

    def select(red, start, end, name):
        if first <= start and end <= last:
            return [e for e in events if e.red == red and start <= e.when < end]
        report.errors.append(
            f"ShowMyTrades · Không đủ dữ liệu cho {name} "
            f"({start.astimezone(VN):%d/%m %H:%M} – {end.astimezone(VN):%d/%m %H:%M} VN)."
        )
        return None

    return News(
        select(True, at(monday), at(monday, 6), "tin Đỏ USD thứ 2 (00:00–06:00)"),
        select(False, at(monday, tz=NY), at(monday + DAY, tz=NY), "ngày nghỉ USD thứ 2"),
    )


def daily_block(day, today, upcoming):
    heading = f"{today.icon}{upcoming.icon} <b>HÔM NAY – {day_name(day)}</b>"
    if today.icon == CLEAR:
        return heading + ": Hôm nay không có tin tức quan trọng nào cho đồng USD."
    if today.icon == WARNING:
        if day.weekday() == FRIDAY:
            return heading + ": Chưa xác minh được lịch USD hôm nay và 00:00–06:00 thứ 7."
        return heading + ": Chưa xác minh được lịch USD hôm nay và phần báo trước ngày mai."

    lines = [heading]
    if today.red:
        lines.append(group(f"{RED} <b>TIN ĐỎ USD</b>", today.red))
    if today.gray:
        lines.append(group(f"{GRAY} <b>TIN XÁM USD (NON-ECONOMIC)</b>", today.gray))
    if today.saturday:
        lines.append(group(
            f"{RED} <b>TIN ĐỎ USD (00:00–06:00) – {day_name(day + DAY)}</b>",
            today.saturday,
        ))
    return "\n\n".join(lines)


def upcoming_block(day, target, news):
    monday = day.weekday() in (FRIDAY, SUNDAY)
    if day.weekday() == FRIDAY:
        title = f"THỨ 2 TUẦN SAU ({target:%d/%m/%Y})"
    else:
        title = f"NGÀY MAI – {day_name(target)}"
    heading = f"{news.icon} <b>{title}</b>"
    if news.icon == CLEAR:
        # SMT chỉ bao phủ tin High đầu ngày và Holiday của thứ 2.
        return heading + ": Không có tin Đỏ USD (00:00–06:00) và không có ngày nghỉ USD."
    if news.red is None and news.gray is None:
        return heading + ": Chưa xác minh được tin Đỏ USD (00:00–06:00) và ngày nghỉ USD."

    lines = [heading]
    if news.red is None:
        lines.append(f"{WARNING} Chưa xác minh được tin Đỏ USD (00:00–06:00).")
    elif news.red:
        lines.append(group(f"{RED} <b>TIN ĐỎ USD (00:00–06:00)</b>", news.red))
    if news.gray is None:
        lines.append(f"{WARNING} Chưa xác minh được ngày nghỉ USD thứ 2.")
    elif news.gray:
        label = "HOLIDAY / ALL DAY" if monday else "TIN XÁM USD (NON-ECONOMIC)"
        lines.append(group(f"{GRAY} <b>{label}</b>", news.gray))
    return "\n\n".join(lines)


def dst_block(day, monday, now):
    """Ngày chuyển giờ do tzdata quyết định. Không dùng sự kiện Holiday để suy ra DST."""
    sun = monday - DAY
    before = at(sun - DAY, 12, NY).utcoffset()
    after = at(monday, 12, NY).utcoffset()
    if before == after:
        return ""
    summer = after > before
    icon, season, shift = ("☀️", "mùa hè", "sớm") if summer else ("❄️", "mùa đông", "muộn")
    # Khi chọn ngày khác, xem trước theo giờ dự kiến chạy bản tin Chủ nhật.
    instant = now if now.astimezone(VN).date() == day else at(day, 20)
    tense = "đã" if instant.astimezone(NY).utcoffset() == after else "sẽ"
    offset = int(after.total_seconds() / 3600)
    return (
        f"{icon} <b>{day_name(sun)} · Daylight Saving Time</b>\n"
        f"New York {tense} chuyển sang giờ {season} (UTC{offset:+d}).\n"
        f"🕐 Tin công bố cùng giờ New York sẽ {shift} hơn 1 tiếng theo giờ Việt Nam."
    )


def build(day, now, fetch=download):
    report = Bulletin()
    weekday = day.weekday()
    if weekday == SATURDAY:
        return report

    target = day + DAY
    if weekday != SUNDAY:
        events = read_source(
            "Forex Factory", FF_URL, lambda data: parse_ff(data, day, report), report, fetch
        )
        today, upcoming = ff_news(day, events)

    weekend_preview = weekday in (FRIDAY, SUNDAY)
    if weekend_preview:
        target = day + (7 - weekday) * DAY
        feed = read_source(
            "ShowMyTrades", SMT_URL, lambda data: parse_smt(data, now, report), report, fetch
        )
        upcoming = monday_news(target, feed, report)

    if weekday != SUNDAY:
        report.blocks.append(daily_block(day, today, upcoming))
    if weekend_preview:
        change = dst_block(day, target, now)
        if change:
            report.blocks.append(change)
    # Trong tuần, lỗi FF đã được báo chung ở phần hôm nay.
    if weekend_preview or upcoming.red or upcoming.gray:
        report.blocks.append(upcoming_block(day, target, upcoming))
    return report


def summary(text):
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            print(text, file=stream)
    else:
        print(text)


def output(key, value="yes"):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        print(f"{key}={value}", file=stream)


def due(now):
    """Chặn lịch gọi nhầm trước giờ gửi. Chấp nhận runner khởi động trễ trong cùng ngày."""
    local = now.astimezone(VN)
    if local.weekday() == SATURDAY:
        return False
    return local.hour >= (20 if local.weekday() == SUNDAY else 5)


def production_enabled():
    return (
        os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and os.getenv("GITHUB_REF") == "refs/heads/main"
        and os.getenv("GITHUB_RUN_ATTEMPT") == "1"
        and os.getenv("PREVIEW_ONLY") == "false"
    )


def payload_path():
    return Path(os.environ["RUNNER_TEMP"]) / "usd-bulletin.json"


def fits_message(text):
    plain = html.unescape(text.replace("<b>", "").replace("</b>", ""))
    return 0 < len(plain) <= 4096


def prepare(now, *, workflow=False, selected=None):
    local = now.astimezone(VN)
    day = selected or local.date()
    publish = workflow and selected is None and production_enabled()
    lines = ["## Bản tin USD", "", f"**{day_name(day)}** · {local:%H:%M %d/%m/%Y} (VN)", ""]
    if day.weekday() == SATURDAY:
        summary("\n".join(lines + ["🔕 Thứ 7. Không đọc lịch, không gửi Telegram."]))
        return 0
    if publish and not due(now):
        hour = 20 if day.weekday() == SUNDAY else 5
        summary("\n".join(lines + [f"Chưa đến {hour:02}:00 (VN). Không gửi Telegram."]))
        return 0

    report = build(day, now)
    lines.extend(f"- {note}" for note in report.notes)
    if report.errors:
        lines.extend(["", "### ⚠️ Chưa xác minh đủ dữ liệu", ""])
        lines.extend(f"- {reason}" for reason in report.errors)
        if workflow:
            output("incomplete")
    lines.extend(["", "### Nội dung Telegram", ""])
    for line in report.message.splitlines():
        safe = re.sub(r"([\\`*_\[\]~|])", r"\\\1", line)
        lines.append("> " + safe + "  ")
    lines.extend(["", "---", ""])
    if not fits_message(report.message):
        summary("\n".join(lines + ["❌ Nội dung trống hoặc quá dài cho một tin. Đã chặn gửi."]))
        return 1
    if publish:
        payload = {"day": day.isoformat(), "run": os.environ["GITHUB_RUN_ID"], "text": report.message}
        payload_path().write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        output("day", day.isoformat())
        lines.append("Đã tạo bản tin. Xem kết quả kiểm tra trùng và gửi bên dưới.")
    else:
        lines.append("Chỉ xem trước. Không gửi Telegram và không đánh dấu đã gửi.")
    summary("\n".join(lines))
    # Workflow luôn xử lý cảnh báo nguồn sau khi hoàn tất bước gửi.
    return int(bool(report.errors) and not workflow)


def send_prepared(now):
    """Chỉ một lần POST. Không ghi URL có token hoặc phản hồi chứa thông tin chat vào log."""
    if not production_enabled() or not due(now):
        summary("❌ Không đủ điều kiện gửi bản tin chính thức.")
        return 1
    token = os.getenv("BOT_TOKEN", "").strip()
    chat = os.getenv("CHAT_ID", "").strip()
    if not token or not chat:
        summary("❌ Thiếu BOT_TOKEN hoặc CHAT_ID trong GitHub Secrets.")
        return 1

    day = now.astimezone(VN).date().isoformat()
    try:
        path = payload_path()
        payload = json.loads(path.read_text(encoding="utf-8"))
        path.unlink()
        text = payload["text"]
        if (
            payload["day"] != day
            or payload["run"] != os.environ["GITHUB_RUN_ID"]
            or not isinstance(text, str)
            or not fits_message(text)
        ):
            raise ValueError
    except (OSError, KeyError, TypeError, ValueError):
        summary("❌ Bản tin thiếu, khác ngày Việt Nam hoặc khác lần chạy. Đã chặn gửi.")
        return 1

    body = json.dumps({"chat_id": chat, "text": text, "parse_mode": "HTML"}).encode("utf-8")
    try:
        conn = http.client.HTTPSConnection("api.telegram.org", timeout=15)
        try:
            conn.request("POST", f"/bot{token}/sendMessage", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            status = response.status
            result = json.loads(response.read(MAX_BYTES))
        finally:
            conn.close()
    except Exception:
        # Telegram có thể đã nhận dù runner mất kết nối. Ưu tiên tránh gửi lặp.
        status, result = None, None

    if isinstance(result, dict) and result.get("ok") is False:
        summary(f"❌ Telegram từ chối tin (HTTP {status}). Chưa đánh dấu đã gửi.")
        return 1
    sent = status == 200 and isinstance(result, dict) and result.get("ok") is True
    # Chỉ lưu ngày vào cache. Không lưu nội dung, ID chat hay token.
    Path(".usd-delivery-day").write_text(day + "\n", encoding="utf-8")
    output("record")
    if not sent:
        summary("⚠️ Telegram chưa xác nhận. Chặn gửi lại trong ngày. Kiểm tra chat trước khi xử lý.")
        return 1
    summary("✅ Telegram đã nhận bản tin.")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Xem trước bản tin USD theo ngày Việt Nam")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--date", help="Ngày xem trước YYYY-MM-DD, mặc định hôm nay")
    group.add_argument("--prepare", action="store_true", help=argparse.SUPPRESS)
    group.add_argument("--send-prepared", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    now = datetime.now(VN)
    if args.send_prepared:
        return send_prepared(now)
    if args.prepare:
        return prepare(now, workflow=True)
    raw = (args.date or "").strip()
    try:
        day = date.fromisoformat(raw) if raw else now.date()
        if (raw and day.isoformat() != raw) or not 1 < day.year < 9999:
            raise ValueError
    except ValueError:
        summary("❌ Ngày không hợp lệ. Nhập YYYY-MM-DD hoặc để trống.")
        return 1
    return prepare(now, selected=day)


if __name__ == "__main__":
    raise SystemExit(main())
