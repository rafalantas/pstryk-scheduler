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

    def cheapest_for(self, day: date) -> dict:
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
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    logging.info("Pstryk Scheduler started; timezone=Europe/Warsaw; dry_run=%s", dry_run)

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
            except Exception as exc:
                plan["last_error"] = str(exc)[:500]
                plan["next_retry_at"] = (datetime.now(WARSAW) + timedelta(seconds=retry_seconds)).isoformat()
                state_store.save(state)
                logging.exception("Execution failed for %s; retrying in %ss", day_key, retry_seconds)

        time.sleep(poll_seconds)


if __name__ == "__main__":
    main()
