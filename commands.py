"""Command router for Discy — a local voice-activated Discord assistant framework.

Quick Customization Points:
- Edit DISCONNECT_PHRASES and DISCONNECT_NEGATIONS below to change which spoken
  commands make the bot leave voice (or disable them with "enable_disconnect_voice": false
  in config.json).
- To add your own voice command, drop a .py module into features/ or register
  a handler with CommandRouter.register_handler(fn, priority=50) returning
  CommandResult(reply="...", action=None, payload=None) or None.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import threading
from typing import Callable

from listener import normalize_text

_schedule_lock = threading.Lock()

# --- Voice disconnect command configuration ---
DISCONNECT_PHRASES = (
    "disconnect",
    "leave",
    "leave voice",
    "leave the call",
    "leave channel",
    "hang up",
    "power down",
    "goodbye",
    "go to sleep",
    "sleep",
    "log off",
    "logoff",
)

DISCONNECT_NEGATIONS = (
    "dont",
    "do not",
    "not",
    "never",
)

DISCONNECT_REPLY = "Disconnecting."

_DISCONNECT_PATTERN = re.compile(
    r"^(?:"
    + "|".join(re.escape(p) for p in sorted(DISCONNECT_PHRASES, key=len, reverse=True))
    + r")$"
)


@dataclass(frozen=True)
class CommandResult:
    reply: str | None = None
    action: str | None = None
    payload: dict | None = None


def is_disconnect_command(command_text: str) -> bool:
    """Return True if normalized text is an anchored, non-negated disconnect phrase."""
    if _matches_any(command_text, DISCONNECT_NEGATIONS):
        return False
    return _DISCONNECT_PATTERN.fullmatch(command_text) is not None
# --- End voice disconnect configuration ---


WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

WEEKDAY_PATTERN = re.compile(
    r"\b(next\s+)?(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
)

# Month & date patterns for flexible spoken date parsing
MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_MONTH_NAMES = "|".join(sorted(MONTHS.keys(), key=len, reverse=True))

MONTH_DAY_PATTERN = re.compile(
    rf"\b({_MONTH_NAMES})\s+(?:the\s+)?(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+(\d{{4}}))?\b"
)

DAY_OF_MONTH_PATTERN = re.compile(
    rf"\b(?:the\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\s+of\s+({_MONTH_NAMES})(?:\s+(\d{{4}}))?\b"
)

NUMERIC_DATE_PATTERN = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\b")

ORDINAL_DAY_PATTERN = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b")

START_PHRASES = (
    "go to work",
    "goes to work",
    "start work",
    "starts work",
    "start time",
    "clock in",
    "clocks in",
    "go in",
    "goes in",
    "head to work",
    "shift start",
    "start",
    "open",
    "opens",
)

END_PHRASES = (
    "get off work",
    "gets off work",
    "get off",
    "gets off",
    "off work",
    "done with work",
    "done working",
    "finish work",
    "finishes work",
    "leave work",
    "leaves work",
    "end of shift",
    "closing time",
    "end time",
    "clock out",
    "clocks out",
    "close",
    "closes",
    "closing",
    "finish",
    "finishes",
    "end",
)

FULL_SCHEDULE_PHRASES = (
    "work today",
    "work tomorrow",
    "schedule today",
    "schedule tomorrow",
    "shift today",
    "shift tomorrow",
    "day off",
    "schedule",
    "shift",
    "working",
    "work",
)


def _matches_any(norm_text: str, phrases: tuple[str, ...]) -> bool:
    return any(
        re.search(rf"\b{re.escape(phrase)}\b", norm_text)
        for phrase in phrases
    )


def _is_off_value(value: str) -> bool:
    cleaned = value.strip().upper()
    return cleaned in {"OFF", "DAY OFF", "NONE", "N/A"}


def _parse_single_date(raw: str) -> str | None:
    raw = raw.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _ordinal_day(day: int) -> str:
    if 11 <= (day % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def _closest_date_for_day(day: int, today: date) -> date | None:
    if not (1 <= day <= 31):
        return None
    candidates: list[date] = []
    for month_offset in (-1, 0, 1):
        year = today.year
        month = today.month + month_offset
        if month < 1:
            month = 12
            year -= 1
        elif month > 12:
            month = 1
            year += 1
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    if not candidates:
        return None
    return min(candidates, key=lambda d: (abs((d - today).days), -d.toordinal()))


def _closest_date_for_month_day(
    month: int,
    day: int,
    today: date,
    explicit_year: int | None = None,
) -> date | None:
    if explicit_year is not None:
        try:
            return date(explicit_year, month, day)
        except ValueError:
            return None

    candidates: list[date] = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    if not candidates:
        return None
    return min(candidates, key=lambda d: (abs((d - today).days), -d.toordinal()))


def _resolve_target_date(command_text: str) -> tuple[date, bool]:
    """Return (requested_date, has_explicit_day_word)."""
    today = date.today()

    month_match = MONTH_DAY_PATTERN.search(command_text)
    if month_match:
        month = MONTHS[month_match.group(1)]
        day = int(month_match.group(2))
        year = int(month_match.group(3)) if month_match.group(3) else None
        resolved = _closest_date_for_month_day(month, day, today, year)
        if resolved is not None:
            return resolved, True

    day_of_match = DAY_OF_MONTH_PATTERN.search(command_text)
    if day_of_match:
        day = int(day_of_match.group(1))
        month = MONTHS[day_of_match.group(2)]
        year = int(day_of_match.group(3)) if day_of_match.group(3) else None
        resolved = _closest_date_for_month_day(month, day, today, year)
        if resolved is not None:
            return resolved, True

    num_match = NUMERIC_DATE_PATTERN.search(command_text)
    if num_match:
        month = int(num_match.group(1))
        day = int(num_match.group(2))
        year = int(num_match.group(3)) if num_match.group(3) else None
        if 1 <= month <= 12:
            resolved = _closest_date_for_month_day(month, day, today, year)
            if resolved is not None:
                return resolved, True

    ord_match = ORDINAL_DAY_PATTERN.search(command_text)
    if ord_match:
        day = int(ord_match.group(1))
        resolved = _closest_date_for_day(day, today)
        if resolved is not None:
            return resolved, True

    if re.search(r"\byesterday\b", command_text):
        return today - timedelta(days=1), True

    if re.search(r"\btomorrow\b", command_text):
        return today + timedelta(days=1), True

    if re.search(r"\btoday\b", command_text):
        return today, True

    match = WEEKDAY_PATTERN.search(command_text)
    if match:
        has_next = bool(match.group(1))
        target_weekday = WEEKDAYS[match.group(2)]
        days_ahead = (target_weekday - today.weekday()) % 7
        if has_next and days_ahead == 0:
            days_ahead = 7
        return today + timedelta(days=days_ahead), True

    return today, False


def _parse_shift_datetime(target_date: date, raw_time: str) -> datetime | None:
    cleaned = raw_time.strip().upper().replace(".", "")
    cleaned = re.sub(r"\s+", " ", cleaned)
    for fmt in ("%I:%M %p", "%I:%M%p", "%I %p", "%I%p", "%H:%M"):
        try:
            parsed = datetime.strptime(cleaned, fmt)
            return datetime.combine(target_date, parsed.time())
        except ValueError:
            continue
    return None


def load_schedule(schedule_path: Path) -> dict[str, dict[str, dict[str, str]]]:
    with _schedule_lock:
        if not schedule_path.exists():
            return {}
        try:
            with open(schedule_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}


def save_schedule(
    schedule_path: Path,
    data: dict[str, dict[str, dict[str, str]]],
) -> None:
    with _schedule_lock:
        tmp_path = schedule_path.with_suffix(schedule_path.suffix + ".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp_path, schedule_path)


def parse_schedule_text(
    raw_text: str,
) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Parse pasted lines like:
        2026-12-28 | 2:00 PM | 10:00 PM
        2026-12-29 | OFF
        2026-12-30, 9:00 AM, 5:00 PM
    """
    entries: dict[str, dict[str, str]] = {}
    skipped: list[str] = []

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("date"):
            continue

        if "|" in line:
            parts = [p.strip() for p in line.split("|")]
        elif "," in line:
            parts = [p.strip() for p in line.split(",")]
        else:
            skipped.append(line)
            continue

        if len(parts) < 2:
            skipped.append(line)
            continue

        iso_date = _parse_single_date(parts[0])
        if iso_date is None:
            skipped.append(line)
            continue

        if len(parts) == 2:
            second = parts[1]
            if _is_off_value(second):
                entries[iso_date] = {"start": "OFF", "end": "OFF"}
            elif "-" in second or "\u2013" in second:
                split_times = re.split(r"\s*[-\u2013]\s*", second, maxsplit=1)
                if len(split_times) == 2 and split_times[0] and split_times[1]:
                    entries[iso_date] = {
                        "start": split_times[0].strip(),
                        "end": split_times[1].strip(),
                    }
                else:
                    skipped.append(line)
            else:
                skipped.append(line)
        else:
            start_val = parts[1] or "OFF"
            end_val = parts[2] or ""
            if _is_off_value(start_val) and (not end_val or _is_off_value(end_val)):
                entries[iso_date] = {"start": "OFF", "end": "OFF"}
            else:
                entries[iso_date] = {"start": start_val, "end": end_val}

    return entries, skipped


class CommandRouter:
    """Text-in -> CommandResult router for Discy's voice commands.

    Handlers run in ascending priority order (lower numbers run first).
    Built-in handlers register at priority=10 (disconnect) and priority=100 (schedule).
    """

    def __init__(
        self,
        get_config: Callable[[], dict],
        schedule_path: Path,
    ):
        self.get_config = get_config
        self.schedule_path = schedule_path
        self._handler_seq = 0
        self._registered_handlers: list[tuple[int, int, Callable]] = []
        self._handlers: list[Callable] = []
        self.register_handler(self._handle_disconnect, priority=10)
        self.register_handler(self._handle_schedule_query, priority=100)

    def register_handler(
        self,
        fn: Callable[[int, str, dict], CommandResult | None],
        priority: int = 50,
    ) -> None:
        self._handler_seq += 1
        self._registered_handlers.append((int(priority), self._handler_seq, fn))
        self._registered_handlers.sort(key=lambda item: (item[0], item[1]))
        self._handlers = [item[2] for item in self._registered_handlers]

    def strip_wake_phrase(self, norm_text: str, wake_phrases: list[str]) -> str:
        sorted_phrases = sorted(
            (normalize_text(p) for p in wake_phrases if p),
            key=len,
            reverse=True,
        )
        for phrase in sorted_phrases:
            match = re.search(rf"\b{re.escape(phrase)}\b", norm_text)
            if match:
                return norm_text[match.end() :].strip()
        return norm_text

    def handle_transcript(
        self,
        user_id: int,
        raw_text: str,
        strip_wake: bool = True,
    ) -> CommandResult | None:
        config = self.get_config()
        norm_text = normalize_text(raw_text)
        if not norm_text:
            return None

        if strip_wake:
            command_text = self.strip_wake_phrase(
                norm_text,
                config.get(
                    "wake_phrases",
                    ["hey discy", "discy", "hey disky", "disky"],
                ),
            )
        else:
            command_text = norm_text

        if not command_text:
            return None

        for handler in self._handlers:
            result = handler(user_id, command_text, config)
            if result is not None:
                return result

        print(f'[Command] No matching command for: "{command_text}"')
        return None

    def _handle_disconnect(
        self,
        user_id: int,
        command_text: str,
        config: dict,
    ) -> CommandResult | None:
        if not config.get("enable_disconnect_voice", True):
            return None
        if not is_disconnect_command(command_text):
            return None
        return CommandResult(reply=DISCONNECT_REPLY, action="disconnect")

    def _resolve_person(
        self,
        command_text: str,
        config: dict,
        schedule: dict,
    ) -> str | None:
        aliases: dict[str, list[str]] = config.get("person_aliases", {})
        for person_key, names in aliases.items():
            key_lower = person_key.lower()
            candidates = [key_lower] + [normalize_text(n) for n in names]
            if any(
                c and re.search(rf"\b{re.escape(c)}\b", command_text)
                for c in candidates
            ):
                return key_lower

        for person_key in schedule.keys():
            key_norm = normalize_text(person_key)
            if key_norm and re.search(rf"\b{re.escape(key_norm)}\b", command_text):
                return person_key.lower()

        return None

    def _handle_schedule_query(
        self,
        user_id: int,
        command_text: str,
        config: dict,
    ) -> CommandResult | None:
        target_date, has_explicit_day = _resolve_target_date(command_text)
        asks_start = _matches_any(command_text, START_PHRASES)
        asks_end = _matches_any(command_text, END_PHRASES)
        asks_full = _matches_any(command_text, FULL_SCHEDULE_PHRASES) or (
            has_explicit_day and bool(re.search(r"\boff\b", command_text))
        )

        if not (asks_start or asks_end or asks_full):
            return None

        now = datetime.now()
        today = now.date()
        iso_date = target_date.strftime("%Y-%m-%d")
        day_name = target_date.strftime("%A")
        month_name = target_date.strftime("%B")
        day_ord = _ordinal_day(target_date.day)
        day_label = f"{day_name} the {day_ord}"

        schedule = load_schedule(self.schedule_path)
        person_key = self._resolve_person(command_text, config, schedule)
        if person_key is None:
            return None
        display_name = person_key.capitalize()

        person_schedule = schedule.get(person_key, {})
        entry = person_schedule.get(iso_date)
        if not entry:
            return CommandResult(
                reply=(
                    f"I don't have a schedule saved for {display_name} "
                    f"on {day_name}, {month_name} {day_ord}."
                )
            )

        start = entry.get("start", "").strip()
        end = entry.get("end", "").strip()

        day_is_past = target_date < today
        start_dt = (
            _parse_shift_datetime(target_date, start)
            if start and not _is_off_value(start)
            else None
        )
        end_dt = (
            _parse_shift_datetime(target_date, end)
            if end and not _is_off_value(end)
            else None
        )
        if start_dt is not None and end_dt is not None and end_dt <= start_dt:
            end_dt += timedelta(days=1)

        if day_is_past:
            start_is_past = True
            end_is_past = True
        elif target_date == today:
            start_is_past = start_dt is not None and now >= start_dt
            end_is_past = (now >= end_dt) if end_dt is not None else start_is_past
        else:
            start_is_past = False
            end_is_past = False

        be_verb = "was" if day_is_past else "is"
        go_verb = "went" if start_is_past else "goes"
        get_verb = "got" if end_is_past else "gets"
        work_verb = "worked" if end_is_past else "works"
        start_verb = "started" if start_is_past else "starts"

        if _is_off_value(start) and (not end or _is_off_value(end)):
            return CommandResult(reply=f"On {day_label}, {display_name} {be_verb} off work.")

        if asks_start and asks_end:
            if start and end and not _is_off_value(end):
                return CommandResult(
                    reply=(
                        f"On {day_label}, {display_name} {go_verb} to work at {start} "
                        f"and {get_verb} off at {end}."
                    )
                )
            return CommandResult(reply=f"On {day_label}, {display_name} {go_verb} to work at {start}.")

        if asks_start:
            if start and not _is_off_value(start):
                return CommandResult(reply=f"On {day_label}, {display_name} {go_verb} to work at {start}.")
            return CommandResult(reply=f"I don't have a start time saved for {display_name} on {day_label}.")

        if asks_end:
            if end and not _is_off_value(end):
                return CommandResult(reply=f"On {day_label}, {display_name} {get_verb} off work at {end}.")
            if start and not _is_off_value(start):
                return CommandResult(
                    reply=(
                        f"On {day_label}, I only have a start time of {start} "
                        f"for {display_name}, no closing time."
                    )
                )
            return CommandResult(reply=f"I don't have a closing time saved for {display_name} on {day_label}.")

        if start and end and not _is_off_value(end):
            return CommandResult(reply=f"On {day_label}, {display_name} {work_verb} from {start} to {end}.")
        if start and not _is_off_value(start):
            return CommandResult(reply=f"On {day_label}, {display_name} {start_verb} work at {start}.")
        return CommandResult(reply=f"On {day_label}, {display_name} {be_verb} off work.")
