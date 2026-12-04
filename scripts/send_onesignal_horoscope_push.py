import csv
import gzip
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from queue import Empty, Queue
from threading import Thread
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ONESIGNAL_ENDPOINT = "https://api.onesignal.com/notifications?c=push"
ONESIGNAL_EXPORT_ENDPOINT = "https://api.onesignal.com/players/csv_export"
LAUNCHER_URL = "https://astro-app-web-ten.vercel.app/"
WEB_PUSH_DEVICE_TYPES = {5, 7, 17}  # ChromePush / SafariPush variants
VALID_KINDS = {"daily", "weekly", "monthly"}

# Subscription-export discovery is best effort. When the export cannot be read we still send
# the message through the default OneSignal segment so the push goes out without a long wait.
FALLBACK_SEGMENT = "Subscribed Users"
EXPORT_MAX_WAIT_SECONDS = 45
EXPORT_POLL_INTERVAL_SECONDS = 5
# 404/403 usually mean the freshly requested export file is not published yet, 400 means another
# export is still running, 429/5xx are upstream hiccups: all worth a short bounded wait.
EXPORT_RETRYABLE_STATUS = {400, 403, 404, 409, 425, 429, 500, 502, 503, 504}


class SubscriptionExportUnavailable(RuntimeError):
    """Subscription discovery failed; callers should fall back to FALLBACK_SEGMENT."""

SCHEDULE_TO_KIND = {
    "0 23 * * *": "daily",   # 08:00 KST
    "0 12 * * 0": "weekly",  # Sunday 21:00 KST
    "0 11 * * *": "monthly", # 20:00 KST; scheduled month-end guard below
}


def next_month(year: int, month: int):
    return (year + 1, 1) if month == 12 else (year, month + 1)


def next_monday(day_value):
    days_ahead = (7 - day_value.weekday()) % 7
    return day_value + timedelta(days=days_ahead)


def explicit_kind():
    value = (os.getenv("ASTRO_PUSH_KIND") or "").strip().lower()
    return value if value in VALID_KINDS else ""


def resolve_kind():
    explicit = explicit_kind()
    if explicit:
        return explicit
    schedule = (os.getenv("GITHUB_EVENT_SCHEDULE") or "").strip()
    return SCHEDULE_TO_KIND.get(schedule, "")


def build_message(kind: str, now_kst: datetime, manual: bool = False):
    params = {"from": "push", "kind": kind}
    if kind == "daily":
        target_date = now_kst.date()
        params["date"] = target_date.isoformat()
        title = "🌙 오늘의 별빛 운세"
        body = "오늘의 정밀 일일운세와 AI 해설을 확인해봐."
        name = f"astro-daily-{target_date:%Y-%m-%d}"
    elif kind == "weekly":
        target_date = next_monday(now_kst.date())
        params["date"] = target_date.isoformat()
        title = "📅 다음 주 별빛 운세"
        body = "월요일부터 7일 흐름과 분야별 주간 AI 해설을 확인할 시간이야."
        name = f"astro-weekly-{target_date:%Y-%m-%d}"
    elif kind == "monthly":
        tomorrow = now_kst.date() + timedelta(days=1)
        # Scheduled sender only fires a real monthly push at month-end. Manual testing
        # is allowed on any day and points at the coming calendar month.
        if not manual and tomorrow.month == now_kst.month:
            return None
        year, month = next_month(now_kst.year, now_kst.month)
        params.update({"year": str(year), "month": str(month)})
        title = f"🌕 {month}월 별빛 운세"
        body = "새달의 월간 흐름과 분야별 AI 해설을 미리 확인해봐."
        name = f"astro-monthly-{year:04d}-{month:02d}"
    else:
        raise ValueError(f"Unknown push kind: {kind}")

    return {
        "title": title,
        "body": body,
        "name": name,
        "url": LAUNCHER_URL + "?" + urlencode(params),
    }


def _auth_headers(api_key: str):
    return {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Key {api_key}",
    }


def _request_json(url: str, api_key: str, method="GET", payload=None, timeout=45):
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers=_auth_headers(api_key))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except Exception:
                parsed = {"raw": raw}
            return response.status, parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"raw": raw}
        return exc.code, parsed


def _notification_succeeded(status: int, data) -> bool:
    if not (200 <= status < 300) or not isinstance(data, dict):
        return False
    if data.get("errors"):
        return False
    return bool(str(data.get("id") or "").strip())


def _export_rows_before_deadline(csv_url: str, deadline: float):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SubscriptionExportUnavailable("OneSignal export download deadline reached")
    outcome = Queue(maxsize=1)

    def read_export():
        try:
            request_timeout = min(45.0, deadline - time.monotonic())
            if request_timeout <= 0:
                raise SubscriptionExportUnavailable("OneSignal export download deadline reached")
            with urllib.request.urlopen(csv_url, timeout=request_timeout) as response:
                blob = response.read()
            try:
                text = gzip.decompress(blob).decode("utf-8-sig", errors="replace")
            except OSError:
                text = blob.decode("utf-8-sig", errors="replace")
            outcome.put((True, list(csv.DictReader(io.StringIO(text)))))
        except Exception as exc:
            outcome.put((False, exc))

    # urllib's timeout limits individual socket operations, not the complete read.
    # A daemon lets the sender fall back even if DNS, a slow body, or parsing stalls.
    # This worker only reads the export; it never sends notifications.
    Thread(target=read_export, daemon=True).start()
    try:
        succeeded, result = outcome.get(timeout=max(0.0, deadline - time.monotonic()))
    except Empty:
        raise SubscriptionExportUnavailable("OneSignal export download deadline reached") from None
    if not succeeded:
        raise result
    if time.monotonic() >= deadline:
        raise SubscriptionExportUnavailable("OneSignal export download deadline reached")
    return result


def _download_export_rows(csv_url: str, max_wait_seconds: float = EXPORT_MAX_WAIT_SECONDS):
    # This budget covers the CSV download and parsing, after the export-creation request.
    deadline = time.monotonic() + max(0.0, float(max_wait_seconds))
    last_error = "download deadline reached"
    attempts = 0
    while True:
        if time.monotonic() >= deadline:
            break
        attempts += 1
        try:
            return _export_rows_before_deadline(csv_url, deadline)
        except SubscriptionExportUnavailable:
            raise
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP Error {exc.code}: {exc.reason}"
            retryable = exc.code in EXPORT_RETRYABLE_STATUS
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            retryable = True

        remaining = deadline - time.monotonic()
        if not retryable or remaining <= 0:
            break
        time.sleep(min(EXPORT_POLL_INTERVAL_SECONDS, remaining))
    raise SubscriptionExportUnavailable(
        f"Could not download OneSignal subscription export in {attempts} attempt(s): {last_error}"
    )


def _active_web_subscription_ids(app_id: str, api_key: str):
    # Device-level IDs remain private: discover active Web Push subscriptions at
    # send time and never persist or print them. This also survives PWA reinstalls.
    query = urlencode({"app_id": app_id})
    status, data = _request_json(
        ONESIGNAL_EXPORT_ENDPOINT + "?" + query,
        api_key,
        method="POST",
        payload={"extra_fields": ["notification_types"]},
        timeout=30,
    )
    if not (200 <= status < 300) or not isinstance(data, dict) or not data.get("csv_file_url"):
        detail = ""
        if isinstance(data, dict):
            reason = data.get("errors") or data.get("error") or data.get("raw")
            if reason:
                detail = ": " + str(reason)[:200]
        # Includes `400 already running another CSV export` and any auth/plan refusal.
        raise SubscriptionExportUnavailable(f"OneSignal subscription export request failed (HTTP {status}){detail}")

    rows = _download_export_rows(str(data["csv_file_url"]))
    active = []
    for row in rows:
        try:
            device_type = int(str(row.get("device_type", "")).strip())
        except Exception:
            continue
        if device_type not in WEB_PUSH_DEVICE_TYPES:
            continue

        invalid = str(row.get("invalid_identifier", "")).strip().lower()
        if invalid in {"t", "true", "1", "yes"}:
            continue

        raw_types = str(row.get("notification_types", "")).strip()
        if raw_types:
            try:
                if int(float(raw_types)) <= 0:
                    continue
            except Exception:
                pass

        subscription_id = str(row.get("id") or row.get("subscription_id") or "").strip()
        if subscription_id:
            active.append(subscription_id)
    return list(dict.fromkeys(active))


def _base_payload(app_id: str, message, kind: str):
    return {
        "app_id": app_id,
        "target_channel": "push",
        "name": message["name"],
        "headings": {"en": message["title"]},
        "contents": {"en": message["body"]},
        "url": message["url"],
        "data": {"astro_kind": kind},
    }


def _apply_audience(payload, subscription_ids):
    # OneSignal accepts exactly one targeting method per request: include_subscription_ids and
    # included_segments are mutually exclusive, so the fallback segment replaces the ids.
    ids = [str(value).strip() for value in (subscription_ids or []) if str(value).strip()]
    if ids:
        payload.pop("included_segments", None)
        payload["include_subscription_ids"] = ids
    else:
        payload.pop("include_subscription_ids", None)
        payload["included_segments"] = [FALLBACK_SEGMENT]
    return payload


def _send_payload(api_key: str, payload):
    status, data = _request_json(
        ONESIGNAL_ENDPOINT,
        api_key,
        method="POST",
        payload=payload,
        timeout=45,
    )
    safe = dict(data) if isinstance(data, dict) else {"response": str(data)}
    safe.pop("recipients", None)
    print(f"OneSignal HTTP {status}: {json.dumps(safe, ensure_ascii=False)}")
    return status, data


def main():
    app_id = (os.getenv("ONESIGNAL_APP_ID") or "").strip()
    api_key = (os.getenv("ONESIGNAL_APP_API_KEY") or "").strip()
    if not app_id or not api_key:
        print("OneSignal secrets are not configured yet; skipping push without failing the workflow.")
        return 0

    manual = bool(explicit_kind())
    kind = resolve_kind()
    if not kind:
        print("Could not resolve push kind; skipping.")
        return 0

    now_kst = datetime.now(KST)
    message = build_message(kind, now_kst, manual=manual)
    if message is None:
        print("Monthly scheduled sender fired on a non-last day; skipping.")
        return 0

    try:
        subscription_ids = _active_web_subscription_ids(app_id, api_key)
    except Exception as exc:
        # Discovery is only an optimisation: send now through the default segment instead of
        # holding the scheduled push back (or failing the workflow) while the export is unreadable.
        subscription_ids = []
        print(
            f"OneSignal subscription discovery unavailable ({type(exc).__name__}: {exc}); "
            f"falling back to the '{FALLBACK_SEGMENT}' segment.",
            file=sys.stderr,
        )
    else:
        print(f"Active OneSignal web push subscriptions discovered: {len(subscription_ids)}")
        if not subscription_ids:
            print(
                f"No active web push subscription was discovered; using the '{FALLBACK_SEGMENT}' segment.",
                file=sys.stderr,
            )

    payload = _apply_audience(_base_payload(app_id, message, kind), subscription_ids)
    status, data = _send_payload(api_key, payload)
    if not _notification_succeeded(status, data):
        print("OneSignal push was not accepted as deliverable.", file=sys.stderr)
        return 1

    if subscription_ids:
        print(f"OneSignal push accepted for {len(subscription_ids)} active web subscription(s).")
    else:
        print(f"OneSignal push accepted for the '{FALLBACK_SEGMENT}' segment.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

