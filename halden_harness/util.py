from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

CENT = Decimal("0.01")


def D(value: Any) -> Decimal:
    """Convert a money-ish value to Decimal without binary-float surprises."""
    if isinstance(value, Decimal):
        return value
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, bool):
        return Decimal(int(value))
    return Decimal(str(value).strip().replace("$", "").replace(",", ""))


def money(value: Any) -> Decimal:
    return D(value).quantize(CENT, rounding=ROUND_HALF_UP)


def fmt_money(value: Any) -> str:
    return f"${money(value):.2f}"


_CURRENCY_SYMBOLS = {"USD": "$", "EUR": "\u20ac", "GBP": "\u00a3"}


def fmt_amount(value: Any, currency: str | None) -> str:
    """Format an amount with its currency.

    An unknown or missing currency is shown as a bare amount - it must never
    silently default to '$' for a client-rule financial action.
    """
    code = (currency or "").strip().upper()
    return f"{_CURRENCY_SYMBOLS.get(code, '')}{money(value):.2f}"


def parse_dt(value: Any) -> datetime:
    """Parse an ISO timestamp/date into an aware UTC datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        # Date-only fallback
        d = date.fromisoformat(s[:10])
        dt = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_date(value: Any) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return parse_dt(value).date()


def virtual_date(virtual_now: Any) -> date:
    return parse_dt(virtual_now).date()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return format(obj, "f")
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, set):
        return sorted(obj)
    return str(obj)


def json_dumps(obj: Any, **kwargs: Any) -> str:
    kwargs.setdefault("ensure_ascii", False)
    kwargs.setdefault("default", json_default)
    return json.dumps(obj, **kwargs)


def load_dotenv(path: Path | str = ".env") -> None:
    """Small .env loader; does not overwrite existing environment variables."""
    p = Path(path)
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def redact(text: str, secrets: list[str]) -> str:
    out = str(text)
    for s in secrets:
        if s and len(s) >= 4:
            out = out.replace(s, "***REDACTED***")
    return out


def stable_key(*parts: Any) -> str:
    """Deterministic idempotency key from stable identity fields."""
    cleaned = []
    for p in parts:
        s = str(p if p is not None else "")
        s = "".join(c if c.isalnum() or c in "-_.:" else "_" for c in s)
        cleaned.append(s)
    return "|".join(cleaned)


def retry_backoff(attempt: int, base: float = 0.35, cap: float = 4.0) -> float:
    return min(cap, base * (2 ** max(0, attempt - 1)))


def sleep(seconds: float) -> None:
    time.sleep(max(0.0, seconds))
