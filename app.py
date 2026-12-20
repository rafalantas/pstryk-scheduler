#!/usr/bin/env python3
"""Weekend cheapest-hour scheduler. State is stored as atomic JSON; no database."""
from __future__ import annotations

import json
import logging
import os
import signal
import tempfile
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

WARSAW = ZoneInfo("Europe/Warsaw")
UTC = timezone.utc
API_URL = "https://api.pstryk.pl/integrations/meter-data/unified-metrics/"


def env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def required(name: str) -> str:
    value = env(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def local_day_window(day: date) -> tuple[str, str, int]:
    start = datetime.combine(day, dtime.min, tzinfo=WARSAW)
    end = datetime.combine(day + timedelta(days=1), dtime.min, tzinfo=WARSAW)
    expected_hours = int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() // 3600)
    return start.isoformat(), end.isoformat(), expected_hours


def choose_cheapest(frames: list[dict]) -> dict:
    candidates = []
    for frame in frames:
        pricing = (frame.get("metrics") or {}).get("pricing") or {}
        price = pricing.get("full_price")
        if price is None:
            continue
        try:
            numeric_price = float(price)
            start = datetime.fromisoformat(frame["start"].replace("Z", "+00:00"))
        except (TypeError, ValueError, KeyError):
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        candidates.append((numeric_price, start, frame))
    if not candidates:
        raise ValueError("Pstryk response contains no valid pricing.full_price values")
    # Earliest hour wins in case of equal prices.
    price, start, frame = min(candidates, key=lambda item: (item[0], item[1]))
    local_start = start.astimezone(WARSAW)
    return {
        "date": local_start.date().isoformat(),
        "hour": local_start.strftime("%H:%M"),
        "start_utc": start.astimezone(UTC).isoformat(),
        "price": price,
        "frame": frame,
    }


WEEKDAYS_PL = ["poniedzia\u0142ek", "wtorek", "\u015broda", "czwartek", "pi\u0105tek", "sobota", "niedziela"]
USER_AGENT = "pstryk-scheduler/1.0"


def pl(value: float, digits: int = 2) -> str:
    return f"{value:.{digits}f}".replace(".", ",")


def price_frames(frames: list[dict]) -> list[tuple[datetime, float]]:
    """Hourly (local start, full_price) pairs sorted by time; frames without a valid price are skipped."""
    result = []
    for frame in frames:
        price = ((frame.get("metrics") or {}).get("pricing") or {}).get("full_price")
        try:
            value = float(price)
            start = datetime.fromisoformat(frame["start"].replace("Z", "+00:00"))
        except (TypeError, ValueError, KeyError):
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        result.append((start.astimezone(WARSAW), value))
    return sorted(result, key=lambda item: item[0])


def best_window(prices: list[tuple[datetime, float]], hours: int = 3, expensive: bool = False):
    """Cheapest (or most expensive) run of consecutive hours: (start, end, average) or None."""
    if len(prices) < hours:
        return None
    best = None
    for index in range(len(prices) - hours + 1):
        chunk = prices[index:index + hours]
        average = sum(price for _, price in chunk) / hours
        key = -average if expensive else average
        if best is None or key < best[0]:
            best = (key, chunk[0][0], chunk[-1][0] + timedelta(hours=1), average)
    return best[1], best[2], best[3]


def summarize_prices(day: date, prices: list[tuple[datetime, float]], plan: dict | None = None) -> str:
    """Polish Discord message with tomorrow's hourly prices and the recommended cheap window."""
    cheapest = min(prices, key=lambda item: (item[1], item[0]))
    priciest = max(prices, key=lambda item: (item[1], -item[0].timestamp()))
    average = sum(price for _, price in prices) / len(prices)
    lines = [
        f"\U0001F4B0 **Ceny pr\u0105du na jutro, {WEEKDAYS_PL[day.weekday()]} {day.strftime('%d.%m.%Y')}** (z\u0142/kWh brutto)",
        f"Najtaniej {cheapest[0].strftime('%H:%M')} \u2013 {pl(cheapest[1])}, najdro\u017cej {priciest[0].strftime('%H:%M')} \u2013 {pl(priciest[1])}, \u015brednio {pl(average)}.",
    ]
    low = best_window(prices, 3)
    high = best_window(prices, 3, expensive=True)
    if low:
        lines.append(f"\U0001F7E2 Najta\u0144sze 3 godziny pod rz\u0105d: {low[0].strftime('%H:%M')}\u2013{low[1].strftime('%H:%M')} (\u015br. {pl(low[2])}). Dobry czas na pralk\u0119, bojler, \u0142adowanie.")
    if high:
        lines.append(f"\U0001F534 Szczyt cenowy: {high[0].strftime('%H:%M')}\u2013{high[1].strftime('%H:%M')} (\u015br. {pl(high[2])}).")
    if plan and plan.get("hour"):
        lines.append(f"\U0001F50C Gniazdko w\u0142\u0105czy si\u0119 o {plan['hour']} (najta\u0144sza godzina).")
    return "\n".join(lines)


class Notifier:
    """Optional Discord webhooks; every failure is logged and swallowed so scheduling is never affected."""

    def __init__(self, url: str = "", alert_url: str = ""):
        self.url = url if url.startswith("https://") else ""
        self.alert_url = alert_url if alert_url.startswith("https://") else ""

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    @staticmethod
    def _post(url: str, text: str) -> bool:
        try:
            response = requests.post(
                url, json={"content": text[:1900]}, headers={"User-Agent": USER_AGENT}, timeout=10,
            )
            return response.status_code < 300
        except Exception:
            logging.exception("Discord webhook failed")
            return False

    def send(self, text: str) -> bool:
        return self.enabled and self._post(self.url, text)

    def alert(self, text: str) -> bool:
        target = self.alert_url or self.url
        return bool(target) and self._post(target, text)


class JsonState:
    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> dict:
        if not self.path.exists():
            return {"plans": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("plans"), dict):
                raise ValueError("Unexpected state structure")
            return data
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            backup = self.path.with_suffix(self.path.suffix + ".corrupt")
            try:
                self.path.replace(backup)
            except OSError:
                pass
            logging.exception("State file invalid; moved aside where possible: %s", exc)
            return {"plans": {}}

    def save(self, data: dict) -> None:
        fd, temp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.path)
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass


class Pstryk:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self._cache: dict[date, list[dict]] = {}

    def frames_for(self, day: date) -> list[dict]:
        """Hourly frames for a local day; one API call per day even if plan and summary both need it."""
        if day in self._cache:
            return self._cache[day]
        start, end, expected = local_day_window(day)
        response = requests.get(
            API_URL,
            params={
                "metrics": "pricing",
                "resolution": "hour",
                "window_start": start,
                "window_end": end,
            },
            headers={"Authorization": self.api_key},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        frames = payload.get("frames", [])
        if len(frames) != expected:
            raise ValueError(
                f"Expected {expected} hourly frames for {day} in Europe/Warsaw, got {len(frames)}"
            )
        self._cache = {day: frames}
        return frames

    def cheapest_for(self, day: date) -> dict:
        frames = self.frames_for(day)
        result = choose_cheapest(frames)
        result.pop("frame", None)
        result["frames_received"] = len(frames)
        logging.info(
            "Pstryk prices: %s frames for %s; cheapest %s at %s (Warsaw), full_price=%.6f",
            len(frames), day, result["date"], result["hour"], result["price"],
        )
        return result


class Homebridge:
    def __init__(self, base_url: str, username: str, password: str, accessory_id: str):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.accessory_id = accessory_id

    def turn_on(self) -> None:
        # A fresh UIX token is obtained immediately before the command (8-hour token lifetime).
        login = requests.post(
            f"{self.base_url}/api/auth/login",
            json={"username": self.username, "password": self.password},
            timeout=20,
        )
        login.raise_for_status()
        token = login.json().get("access_token")
        if not token:
            raise RuntimeError("Homebridge login response did not contain access_token")
        response = requests.put(
            f"{self.base_url}/api/accessories/{self.accessory_id}",
            json={"characteristicType": "On", "value": True},
            headers={"Authorization": f"Bearer {token}"},
            timeout=20,
        )
        response.raise_for_status()


def target_day_for(now: datetime) -> date | None:
    # Friday schedules Saturday; Saturday schedules Sunday. No weekday switching.
    if now.weekday() == 4:
        return now.date() + timedelta(days=1)
    if now.weekday() == 5:
        return now.date() + timedelta(days=1)
    return None


def main() -> None:
    logging.basicConfig(
        level=env("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    api_key = required("PSTRYK_API_KEY")
    hb = Homebridge(
        env("HOMEBRIDGE_URL", "http://127.0.0.1:8581"),
        required("HOMEBRIDGE_USERNAME"),
        required("HOMEBRIDGE_PASSWORD"),
        required("HOMEBRIDGE_ACCESSORY_ID"),
    )
    dry_run = env("DRY_RUN", "true").lower() in {"1", "true", "yes", "on"}
    state_store = JsonState(env("STATE_PATH", "/data/state.json"))
    poll_seconds = max(5, int(env("POLL_SECONDS", "20")))
    fetch_hour = int(env("FETCH_HOUR", "14"))
    fetch_minute = int(env("FETCH_MINUTE", "30"))
    retry_seconds = max(10, int(env("RETRY_SECONDS", "60")))
    pstryk = Pstryk(api_key)
    notifier = Notifier(env("DISCORD_WEBHOOK_URL"), env("DISCORD_ALERT_WEBHOOK_URL"))
    summary_retry_at = 0.0
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    logging.info("Pstryk Scheduler started; timezone=Europe/Warsaw; dry_run=%s; discord=%s", dry_run, notifier.enabled)

    while not stopping:
        now = datetime.now(WARSAW)
        state = state_store.load()
        plans = state.setdefault("plans", {})

        target = target_day_for(now)
        fetch_due = (
            target is not None
            and (now.hour, now.minute) >= (fetch_hour, fetch_minute)
            and target.isoformat() not in plans
        )
        if fetch_due:
            try:
                plan = pstryk.cheapest_for(target)
                plan.update({
                    "status": "pending",
                    "attempts": 0,
                    "last_error": None,
                    "created_at": now.isoformat(),
                })
                plans[target.isoformat()] = plan
                state_store.save(state)
                logging.info(
                    "Saved plan: %s at %s Warsaw, price %.6f",
                    target, plan["hour"], plan["price"],
                )
            except Exception:
                logging.exception("Could not fetch/save prices for %s; will retry", target)

        # Daily price summary for tomorrow (only when a Discord webhook is configured).
        if notifier.enabled and (now.hour, now.minute) >= (fetch_hour, fetch_minute) and time.monotonic() >= summary_retry_at:
            tomorrow = now.date() + timedelta(days=1)
            summaries = state.setdefault("summaries", {})
            if tomorrow.isoformat() not in summaries:
                try:
                    prices = price_frames(pstryk.frames_for(tomorrow))
                    if prices and notifier.send(summarize_prices(tomorrow, prices, plans.get(tomorrow.isoformat()))):
                        summaries[tomorrow.isoformat()] = now.isoformat()
                        for old in sorted(summaries)[:-14]:
                            summaries.pop(old, None)
                        state_store.save(state)
                    else:
                        summary_retry_at = time.monotonic() + retry_seconds
                except Exception:
                    logging.exception("Could not build/send the price summary for %s; will retry", tomorrow)
                    summary_retry_at = time.monotonic() + retry_seconds

        # Execute any due plan, including one recovered after a container/RPi restart.
        state = state_store.load()
        plans = state.setdefault("plans", {})
        for day_key, plan in list(plans.items()):
            if plan.get("status") != "pending":
                continue
            try:
                due = datetime.fromisoformat(plan["start_utc"])
                if due.tzinfo is None:
                    due = due.replace(tzinfo=UTC)
                if now.astimezone(UTC) < due.astimezone(UTC):
                    continue
                retry_at = plan.get("next_retry_at")
                if retry_at and now < datetime.fromisoformat(retry_at):
                    continue
                if dry_run:
                    if not plan.get("dry_run_logged"):
                        logging.warning(
                            "DRY RUN: would send Homebridge ON for %s at %s Warsaw (price %.6f); plan remains pending",
                            day_key, plan["hour"], plan["price"],
                        )
                        plan["dry_run_logged"] = True
                        state_store.save(state)
                        notifier.send(f"\U0001F9EA DRY RUN: o {plan['hour']} w\u0142\u0105czy\u0142bym gniazdko (cena {pl(plan['price'])} z\u0142/kWh). Prze\u0142\u0105czanie jest wy\u0142\u0105czone.")
                    continue
                plan["attempts"] = int(plan.get("attempts", 0)) + 1
                plan["last_attempt_at"] = now.isoformat()
                state_store.save(state)
                logging.info("Sending Homebridge ON for %s (attempt %s)", day_key, plan["attempts"])
                hb.turn_on()
                plan["status"] = "done"
                plan["completed_at"] = datetime.now(WARSAW).isoformat()
                plan["last_error"] = None
                state_store.save(state)
                logging.info("Homebridge confirmed ON command for %s", day_key)
                notifier.send(f"\U0001F50C Gniazdko w\u0142\u0105czone ({plan['hour']}, {pl(plan['price'])} z\u0142/kWh).")
            except Exception as exc:
                plan["last_error"] = str(exc)[:500]
                plan["next_retry_at"] = (datetime.now(WARSAW) + timedelta(seconds=retry_seconds)).isoformat()
                state_store.save(state)
                logging.exception("Execution failed for %s; retrying in %ss", day_key, retry_seconds)
                if int(plan.get("attempts", 0)) >= 3 and not plan.get("alerted"):
                    plan["alerted"] = True
                    state_store.save(state)
                    notifier.alert(f"\U0001F534 Nie uda\u0142o si\u0119 w\u0142\u0105czy\u0107 gniazdka na {day_key} po {plan['attempts']} pr\u00f3bach: {plan['last_error'][:300]}")

        time.sleep(poll_seconds)


if __name__ == "__main__":
    main()
