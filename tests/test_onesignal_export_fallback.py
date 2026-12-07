"""OneSignal subscription-export discovery must stay bounded and fall back to the segment send.

The 2026-12-04 "Astrology event alerts" run died because the export CSV download returned 404
inside a long retry loop. Discovery is only an optimisation, so a failed export has to hand the
message over to `included_segments: ["Subscribed Users"]` quickly instead of failing the push.
"""

import csv
import gzip
import importlib
import io
import sys
import threading
import time
import types
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import send_onesignal_horoscope_push as sender

EXPORT_URL = "https://onesignal.example/export.csv"


class _Clock:
    def __init__(self, start=1000.0):
        self.now = start

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _FakeResponse:
    def __init__(self, blob):
        self._blob = blob

    def read(self):
        return self._blob

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _install_clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(sender.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sender.time, "sleep", clock.sleep)
    return clock


def _install_urlopen(monkeypatch, blob=None, error=None, calls=None):
    def _open(url, timeout=None):
        if calls is not None:
            calls.append(timeout)
        if error is not None:
            raise error
        return _FakeResponse(blob)

    monkeypatch.setattr(sender.urllib.request, "urlopen", _open)


def _csv_blob(rows):
    buffer = io.StringIO()
    fieldnames = ["id", "device_type", "invalid_identifier", "notification_types"]
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return gzip.compress(buffer.getvalue().encode("utf-8"))


def test_export_file_404_is_polled_for_a_short_budget_then_gives_up(monkeypatch):
    clock = _install_clock(monkeypatch)
    calls = []
    _install_urlopen(
        monkeypatch,
        error=urllib.error.HTTPError(EXPORT_URL, 404, "Not Found", {}, None),
        calls=calls,
    )

    started = clock.now
    with pytest.raises(sender.SubscriptionExportUnavailable) as excinfo:
        sender._download_export_rows(EXPORT_URL)

    assert "404" in str(excinfo.value)
    # 5 s steps inside a 45 s budget: the push is not held for minutes any more.
    assert clock.now - started == sender.EXPORT_MAX_WAIT_SECONDS
    assert len(calls) == sender.EXPORT_MAX_WAIT_SECONDS // sender.EXPORT_POLL_INTERVAL_SECONDS
    assert sender.EXPORT_MAX_WAIT_SECONDS <= 45


def test_export_file_403_also_gives_up_within_the_same_budget(monkeypatch):
    clock = _install_clock(monkeypatch)
    _install_urlopen(
        monkeypatch,
        error=urllib.error.HTTPError(EXPORT_URL, 403, "Forbidden", {}, None),
    )

    started = clock.now
    with pytest.raises(sender.SubscriptionExportUnavailable):
        sender._download_export_rows(EXPORT_URL)
    assert clock.now - started <= 45


def test_expired_budget_does_not_start_a_download(monkeypatch):
    _install_clock(monkeypatch)
    calls = []
    _install_urlopen(monkeypatch, blob=b"id\nsub-web\n", calls=calls)

    with pytest.raises(sender.SubscriptionExportUnavailable):
        sender._download_export_rows(EXPORT_URL, max_wait_seconds=0)
    assert calls == []


def test_final_request_timeout_uses_only_remaining_budget(monkeypatch):
    clock = _install_clock(monkeypatch)
    started = clock.now
    calls = []

    def _open(url, timeout):
        calls.append((clock.now - started, timeout))
        if len(calls) == 1:
            clock.now += 38
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        clock.now += timeout
        raise TimeoutError("last request timed out")

    monkeypatch.setattr(sender.urllib.request, "urlopen", _open)
    with pytest.raises(sender.SubscriptionExportUnavailable):
        sender._download_export_rows(EXPORT_URL)

    assert calls == [(0, 45), (43, 2)]
    assert clock.now - started == 45


def test_late_success_is_not_accepted(monkeypatch):
    clock = _install_clock(monkeypatch)

    def _open(url, timeout):
        clock.now += timeout + 1
        return _FakeResponse(b"id\nsub-web\n")

    monkeypatch.setattr(sender.urllib.request, "urlopen", _open)
    with pytest.raises(sender.SubscriptionExportUnavailable):
        sender._download_export_rows(EXPORT_URL)


def test_stalled_response_body_does_not_hold_up_fallback(monkeypatch):
    reading = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls = []

    class _StalledResponse(_FakeResponse):
        def read(self):
            reading.set()
            release.wait(timeout=5)
            return super().read()

        def __exit__(self, *exc_info):
            finished.set()
            return False

    def _open(url, timeout):
        calls.append(timeout)
        return _StalledResponse(b"id\nsub-web\n")

    monkeypatch.setattr(sender.urllib.request, "urlopen", _open)
    started = time.monotonic()
    try:
        with pytest.raises(sender.SubscriptionExportUnavailable):
            sender._download_export_rows(EXPORT_URL, max_wait_seconds=0.1)
        assert reading.is_set()
        assert not finished.is_set()
        assert len(calls) == 1
        assert time.monotonic() - started < 1
    finally:
        release.set()
        assert finished.wait(timeout=2)


def test_unexpected_export_status_stops_immediately(monkeypatch):
    clock = _install_clock(monkeypatch)
    calls = []
    _install_urlopen(
        monkeypatch,
        error=urllib.error.HTTPError(EXPORT_URL, 418, "I'm a teapot", {}, None),
        calls=calls,
    )

    started = clock.now
    with pytest.raises(sender.SubscriptionExportUnavailable):
        sender._download_export_rows(EXPORT_URL)
    assert len(calls) == 1
    assert clock.now == started


def test_export_rows_are_read_and_gzip_decoded(monkeypatch):
    blob = _csv_blob([
        {"id": "sub-web", "device_type": 5, "invalid_identifier": "f", "notification_types": 1},
        {"id": "sub-ios", "device_type": 1, "invalid_identifier": "f", "notification_types": 1},
        {"id": "sub-off", "device_type": 7, "invalid_identifier": "f", "notification_types": 0},
    ])
    _install_urlopen(monkeypatch, blob=blob)

    rows = sender._download_export_rows(EXPORT_URL)

    assert [row["id"] for row in rows] == ["sub-web", "sub-ios", "sub-off"]


def test_export_becomes_available_before_deadline(monkeypatch):
    clock = _install_clock(monkeypatch)
    started = clock.now
    calls = []

    def _open(url, timeout):
        calls.append(timeout)
        if len(calls) == 1:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return _FakeResponse(b"id\nsub-web\n")

    monkeypatch.setattr(sender.urllib.request, "urlopen", _open)
    assert sender._download_export_rows(EXPORT_URL) == [{"id": "sub-web"}]
    assert calls == [45, 40]
    assert clock.now - started == 5


def test_export_request_error_already_running_export_raises_unavailable(monkeypatch):
    monkeypatch.setattr(
        sender,
        "_request_json",
        lambda *args, **kwargs: (400, {"errors": ["already running another CSV export"]}),
    )

    with pytest.raises(sender.SubscriptionExportUnavailable) as excinfo:
        sender._active_web_subscription_ids("app-id", "api-key")
    assert "already running another CSV export" in str(excinfo.value)


def test_export_request_without_csv_url_raises_unavailable(monkeypatch):
    monkeypatch.setattr(sender, "_request_json", lambda *args, **kwargs: (200, {}))

    with pytest.raises(sender.SubscriptionExportUnavailable):
        sender._active_web_subscription_ids("app-id", "api-key")


def test_apply_audience_keeps_exactly_one_targeting_method():
    with_ids = sender._apply_audience({"app_id": "app"}, ["sub-1", " sub-2 ", ""])
    assert with_ids["include_subscription_ids"] == ["sub-1", "sub-2"]
    assert "included_segments" not in with_ids

    without_ids = sender._apply_audience({"app_id": "app", "include_subscription_ids": ["stale"]}, [])
    assert without_ids["included_segments"] == ["Subscribed Users"]
    assert "include_subscription_ids" not in without_ids


def test_horoscope_sender_falls_back_to_segment_when_export_fails(monkeypatch):
    monkeypatch.setenv("ONESIGNAL_APP_ID", "app-id")
    monkeypatch.setenv("ONESIGNAL_APP_API_KEY", "api-key")
    monkeypatch.setenv("ASTRO_PUSH_KIND", "daily")

    def _export_fails(*args, **kwargs):
        raise sender.SubscriptionExportUnavailable("Could not download OneSignal subscription export: 404")

    monkeypatch.setattr(sender, "_active_web_subscription_ids", _export_fails)
    sent = {}

    def _fake_send(api_key, payload):
        sent["payload"] = payload
        return 200, {"id": "notification-1"}

    monkeypatch.setattr(sender, "_send_payload", _fake_send)

    assert sender.main() == 0
    payload = sent["payload"]
    assert payload["included_segments"] == ["Subscribed Users"]
    assert payload["target_channel"] == "push"
    assert "include_subscription_ids" not in payload


def test_horoscope_sender_uses_subscription_ids_when_discovery_works(monkeypatch):
    monkeypatch.setenv("ONESIGNAL_APP_ID", "app-id")
    monkeypatch.setenv("ONESIGNAL_APP_API_KEY", "api-key")
    monkeypatch.setenv("ASTRO_PUSH_KIND", "daily")
    monkeypatch.setattr(sender, "_active_web_subscription_ids", lambda *args: ["sub-1", "sub-2"])
    sent = {}
    monkeypatch.setattr(
        sender,
        "_send_payload",
        lambda api_key, payload: (sent.update(payload=payload) or (200, {"id": "notification-2"})),
    )

    assert sender.main() == 0
    payload = sent["payload"]
    assert payload["include_subscription_ids"] == ["sub-1", "sub-2"]
    assert "included_segments" not in payload


def _stub_module(name, **attributes):
    module = types.ModuleType(name)
    module.__getattr__ = lambda attribute: 0
    for key, value in attributes.items():
        setattr(module, key, value)
    return module


@pytest.fixture()
def alert_module(monkeypatch):
    sync_api = _stub_module("playwright.sync_api", sync_playwright=lambda: None, TimeoutError=TimeoutError)
    monkeypatch.setitem(sys.modules, "playwright", _stub_module("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    monkeypatch.setitem(sys.modules, "swisseph", _stub_module("swisseph"))
    monkeypatch.setitem(
        sys.modules,
        "prewarm_streamlit_horoscope",
        _stub_module(
            "prewarm_streamlit_horoscope",
            APP_URL="https://example.invalid/",
            all_scopes=lambda page: [],
            body_text=lambda scope, timeout=0: "",
            login_if_needed=lambda page, pin: None,
            maybe_wake_streamlit=lambda page: None,
        ),
    )
    sys.modules.pop("astro_event_alerts", None)
    module = importlib.import_module("astro_event_alerts")
    yield module
    sys.modules.pop("astro_event_alerts", None)


def test_alert_sender_uses_segment_when_subscriptions_are_unavailable(alert_module, monkeypatch):
    sent = {}
    monkeypatch.setattr(
        alert_module,
        "_send_payload",
        lambda api_key, payload: (sent.update(payload=payload) or (200, {"id": "alert-1"})),
    )

    alert_module.send_notification(
        "app-id", "api-key", [], "🌙 오늘의 별빛 운세", "본문", "score:2026-12-04", "daily"
    )

    payload = sent["payload"]
    assert payload["included_segments"] == ["Subscribed Users"]
    assert payload["target_channel"] == "push"
    assert "include_subscription_ids" not in payload
    assert payload["idempotency_key"]


def test_alert_sender_uses_subscription_ids_when_available(alert_module, monkeypatch):
    sent = {}
    monkeypatch.setattr(
        alert_module,
        "_send_payload",
        lambda api_key, payload: (sent.update(payload=payload) or (200, {"id": "alert-2"})),
    )

    alert_module.send_notification(
        "app-id", "api-key", ["sub-1"], "🪐 천체 이벤트", "본문", "celestial:x", "precision"
    )

    payload = sent["payload"]
    assert payload["include_subscription_ids"] == ["sub-1"]
    assert "included_segments" not in payload


def test_alert_script_falls_back_instead_of_exiting_when_export_fails(alert_module, monkeypatch, capsys):
    monkeypatch.setenv("ONESIGNAL_APP_ID", "app-id")
    monkeypatch.setenv("ONESIGNAL_APP_API_KEY", "api-key")
    monkeypatch.setenv("ASTRO_APP_PIN", "0000")
    monkeypatch.delenv("ASTRO_ALERT_MODE", raising=False)
    monkeypatch.delenv("ASTRO_ALERT_DRY_RUN", raising=False)
    monkeypatch.setattr(alert_module, "detect_celestial_events", lambda now: [])
    monkeypatch.setattr(
        alert_module,
        "fetch_personal_probe",
        lambda pin: {
            "probe_version": "v1",
            "personal_events": [],
            "score_alerts": [{"label": "집중력", "score": 82, "avg30": 61, "when": "today", "direction": "high"}],
        },
    )
    monkeypatch.setattr(
        alert_module,
        "_active_web_subscription_ids",
        lambda *args: (_ for _ in ()).throw(sender.SubscriptionExportUnavailable("HTTP 404")),
    )
    sent = []
    monkeypatch.setattr(
        alert_module,
        "_send_payload",
        lambda api_key, payload: (sent.append(payload) or (200, {"id": "alert-3"})),
    )

    assert alert_module.main() == 0
    assert len(sent) == 1
    assert sent[0]["included_segments"] == ["Subscribed Users"]
    assert "include_subscription_ids" not in sent[0]
    stderr = capsys.readouterr().err
    assert "SubscriptionExportUnavailable: HTTP 404" in stderr
    assert "AttributeError" not in stderr

