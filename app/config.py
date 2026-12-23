"""Shop configuration: one YAML file per shop, validated when the server starts."""
from __future__ import annotations

import os
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

ROOT = Path(__file__).resolve().parent.parent
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
E164 = r"^\+[1-9]\d{7,14}$"


def say_time(t: time) -> str:
    text = f"{t.hour % 12 or 12}"
    if t.minute:
        text += f":{t.minute:02d}"
    return f"{text} {'AM' if t.hour < 12 else 'PM'}"


class FAQ(BaseModel):
    model_config = ConfigDict(extra="forbid")
    q: str
    a: str


class Shop(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a typo in a shop file is an error

    id: str
    name: str
    timezone: str
    address: str
    phone: str = Field(pattern=E164)
    transfer_number: str = Field(pattern=E164)
    transfer_after_hours: bool = False
    staff_emails: list[str] = Field(min_length=1)
    retention_days: int = Field(default=90, ge=1, le=730)
    hours: dict[str, tuple[time, time]]
    closed_dates: list[date] = []
    services: list[str] = Field(min_length=1)
    not_offered: list[str] = []
    faqs: list[FAQ] = []

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, v: str) -> str:
        ZoneInfo(v)
        return v

    @field_validator("hours")
    @classmethod
    def _hours(cls, v):
        for day, (start, end) in v.items():
            if day not in DAYS:
                raise ValueError(f"unknown day {day!r}; use {', '.join(DAYS)}")
            if start >= end:
                raise ValueError(f"{day}: opening time must be before closing time")
        return v

    def _span(self, d: date):
        return None if d in self.closed_dates else self.hours.get(DAYS[d.weekday()])

    def status(self, now: datetime | None = None) -> dict:
        """Open or closed right now, worked out here so the model never has to."""
        tz = ZoneInfo(self.timezone)
        now = now.astimezone(tz) if now else datetime.now(tz)
        span = self._span(now.date())
        is_open = bool(span and span[0] <= now.time().replace(tzinfo=None) < span[1])
        next_open = None
        for i in range(0, 31):
            d = now.date() + timedelta(days=i)
            s = self._span(d)
            if s and datetime.combine(d, s[0], tz) > now:
                day = "today" if i == 0 else "tomorrow" if i == 1 else f"{DAY_NAMES[d.weekday()]}, {d:%B} {d.day}"
                next_open = f"{day} at {say_time(s[0])}"
                break
        return {
            "local_time": f"{DAY_NAMES[now.weekday()]}, {now:%B} {now.day}, {say_time(now.time())}",
            "is_open": is_open,
            "closes_at": say_time(span[1]) if is_open else None,
            "next_open": next_open,
            "transfer_allowed": is_open or self.transfer_after_hours,
        }

    def hours_text(self) -> str:
        lines = []
        for key, name in zip(DAYS, DAY_NAMES):
            s = self.hours.get(key)
            lines.append(f"- {name}: " + (f"{say_time(s[0])} to {say_time(s[1])}" if s else "closed"))
        if self.closed_dates:
            lines.append("- Also closed: " + ", ".join(f"{d:%B} {d.day}, {d.year}" for d in self.closed_dates))
        return "\n".join(lines)


@lru_cache
def load_shops() -> dict[str, Shop]:
    shops = {}
    for path in sorted((ROOT / "shops").glob("*.yaml")):
        shops[path.stem] = Shop(id=path.stem, **yaml.safe_load(path.read_text(encoding="utf-8")))
    if not shops:
        raise RuntimeError("no shop files found in shops/")
    return shops


def env(name: str, default: str = "") -> str:
    return os.environ.get(name) or default


def data_dir() -> Path:
    p = Path(env("DATA_DIR", "data"))
    p = p if p.is_absolute() else ROOT / p
    p.mkdir(parents=True, exist_ok=True)
    return p
