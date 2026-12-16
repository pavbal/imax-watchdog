"""Akceptační kritéria z briefu. Spuštění: python -m unittest discover tests

Síť se nepoužívá: místo Cinema City i Telegramu odpovídá FakeNet.
"""

import contextlib
import http.client
import io
import json
import os
import re
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import watchdog  # noqa: E402

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=watchdog.TZ)
A = ["9:00", "12:20", "15:40", "19:00", "22:20"]


def config(**extra):
    return {
        "cinema_id": 1052,
        "window_days": 180,
        "failure_limit": 8,
        "films": [
            {
                "slug": "duna-cast-treti",
                "label": "DUNA 3",
                "cc_film_id": "8105s2r",
                "attributes": ["70-mm"],
                "auditoriums": ["IMAX"],
            }
        ],
        **extra,
    }


class FakeNet:
    """Rozpis kina a schránka Telegramu v jednom."""

    def __init__(self):
        self.days = {}
        self.sent = []
        self.asked_days = []
        self.down = False  # výpadek Cinema City
        self.broken_days = set()
        self.telegram_failures = 0
        self.next_id = 100

    def add(self, day, times, film="8105s2r", attrs=("2d", "70-mm"), hall="IMAX VOLVO"):
        for t in times:
            hour, minute = map(int, t.split(":"))
            start = datetime.fromisoformat(day) + timedelta(hours=hour, minutes=minute)
            if hour < 6:
                start += timedelta(days=1)
            self.next_id += 1
            self.days.setdefault(day, []).append(
                {
                    "id": str(self.next_id),
                    "filmId": film,
                    "businessDay": day,
                    "eventDateTime": start.isoformat(),
                    "attributeIds": list(attrs),
                    "auditorium": hall,
                    "soldOut": False,
                    "availabilityRatio": 0.5,
                }
            )

    def add_range(self, first, last, times=A):
        day = date.fromisoformat(first)
        while day <= date.fromisoformat(last):
            self.add(day.isoformat(), times)
            day += timedelta(days=1)

    def urlopen(self, request, timeout=None):
        url = request.full_url
        if "api.telegram.org" in url:
            if self.telegram_failures:
                self.telegram_failures -= 1
                raise http.client.InvalidURL(f"telegram down: {url}")  # i s tokenem
            self.sent.append(json.loads(request.data)["text"])
            return io.BytesIO(b'{"ok": true}')
        if self.down:
            raise urllib.error.URLError("cinema city down")
        if "/dates/" in url:
            body = {"dates": sorted(self.days)}
        else:
            day = re.search(r"at-date/([\d-]+)", url).group(1)
            self.asked_days.append(day)
            if day in self.broken_days:
                raise urllib.error.URLError("day down")
            body = {"films": [], "events": self.days.get(day, [])}
        return io.BytesIO(json.dumps({"body": body}).encode())


class WatchdogTest(unittest.TestCase):
    def setUp(self):
        self.net = FakeNet()
        self.config = config()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_path = Path(tmp.name) / "state.json"
        env = {"TELEGRAM_BOT_TOKEN": "tajny-token", "TELEGRAM_CHAT_ID": "1"}
        for patch in (
            mock.patch("urllib.request.urlopen", self.net.urlopen),
            mock.patch("time.sleep"),
            mock.patch.dict(os.environ, env),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.net.add_range("2026-12-17", "2026-12-30")
        self.net.add("2027-03-09", ["18:00"], film="opera", attrs=["2d"], hall="Sál 03")

    def check(self, now=NOW, dry_run=False):
        """Jedna kontrola; vrátí zprávy odeslané právě v ní."""
        before = len(self.net.sent)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                watchdog.run_check(self.config, self.state_path, dry_run, now)
            finally:
                self.log = out.getvalue()
        return self.net.sent[before:]

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def known(self):
        return self.state()["films"]["duna-cast-treti"]

    # 1. Simulace vlny
    def test_deleted_week_is_reported_once(self):
        self.check()
        state = self.state()
        dates = state["films"]["duna-cast-treti"]["dates"]
        for day in range(24, 31):
            del dates[f"2026-12-{day}"]
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

        sent = self.check()
        self.assertEqual(len(sent), 1)
        text = re.sub(r"<[^>]+>", "", sent[0])
        self.assertIn("DUNA 3 — nová vlna IMAX termínů!", text)
        self.assertIn("Nově vypsáno: 24. 12.–30. 12., 35 projekcí", text)
        self.assertIn("čt 24. 12.: 9:00, 12:20, 15:40, 19:00, 22:20", text)
        self.assertIn("st 30. 12.: ", text)
        self.assertNotIn("23. 12.", text)
        self.assertIn("https://www.cinemacity.cz/films/duna-cast-treti/8105s2r", text)
        self.assertEqual(self.check(), [])

    # 2. Seed
    def test_empty_state_seeds_silently(self):
        self.assertEqual(self.check(), [])
        self.assertEqual(len(self.known()["dates"]), 14)
        self.assertEqual(self.known()["horizon"], "2026-12-30")
        self.assertEqual(self.check(), [])

    def test_seed_waits_for_complete_data(self):
        self.net.broken_days = {"2026-12-30"}
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state()["films"], {})
        self.net.broken_days = set()
        self.assertEqual(self.check(), [])
        self.assertIn("2026-12-30", self.known()["dates"])

    def test_film_without_screenings_reports_its_first_wave(self):
        self.config["films"].append(
            {"slug": "prestige", "label": "PRESTIGE", "cc_film_id": "x1", "auditoriums": ["IMAX"]}
        )
        self.assertEqual(self.check(), [])
        self.net.add("2027-02-19", ["20:00"], film="X1", attrs=["2d"])
        sent = self.check()
        self.assertEqual(len(sent), 1)
        self.assertIn("PRESTIGE — nová vlna", sent[0])
        self.assertIn("Nově vypsáno: 19. 2., 1 projekce", sent[0])

    # 3. Šum
    def test_vanished_and_returned_screening_is_silent(self):
        self.check()
        removed = self.net.days["2026-12-21"].pop(3)
        self.assertEqual(self.check(), [])
        self.assertIn("19:00", self.known()["dates"]["2026-12-21"])
        self.net.days["2026-12-21"].append({**removed, "id": "999"})  # vrátí se i s jiným id
        self.assertEqual(self.check(), [])

    def test_vanished_and_returned_day_is_silent(self):
        self.check()
        removed = self.net.days.pop("2026-12-21")
        self.assertEqual(self.check(), [])
        self.net.days["2026-12-21"] = removed
        self.assertEqual(self.check(), [])

    def test_ordinary_halls_are_ignored(self):
        self.check()
        self.net.add("2026-12-31", A, attrs=["2d"], hall="Sál 08")
        self.assertEqual(self.check(), [])

    def test_imax_hall_counts_even_without_70mm_attribute(self):
        self.check()
        self.net.add("2026-12-31", ["9:00"], attrs=["2d"])
        self.assertEqual(len(self.check()), 1)

    def test_after_midnight_screening_is_not_a_new_day(self):
        self.check()
        self.net.add("2026-12-30", ["0:01"])  # začíná 31. 12. v 0:01
        self.assertEqual(self.check(), [])
        self.assertNotIn("2026-12-31", self.known()["dates"])
        self.net.add_range("2026-12-31", "2027-01-06", ["9:00", "0:01"])
        text = re.sub(r"<[^>]+>", "", self.check()[0])
        self.assertIn("Nově vypsáno: 31. 12.–6. 1., 14 projekcí", text)
        self.assertIn("čt 31. 12.: 9:00, 0:01 (po půlnoci)", text)

    def test_missing_business_day_falls_back_to_queried_day(self):
        self.check()
        self.net.add("2026-12-30", ["0:01"])
        del self.net.days["2026-12-30"][-1]["businessDay"]
        self.assertEqual(self.check(), [])

    # Nové časy a uvolněná místa jsou jen na přání
    def test_new_time_is_stored_but_reported_only_with_flag(self):
        self.check()
        self.net.add("2026-12-24", ["10:40"])
        self.assertEqual(self.check(), [])
        self.assertIn("10:40", self.known()["dates"]["2026-12-24"])
        self.config["notify_new_times"] = True
        self.assertEqual(self.check(), [])
        self.net.add("2026-12-24", ["14:00"])
        sent = self.check()
        self.assertEqual(len(sent), 1)
        self.assertIn(">14:00</a>", sent[0])
        self.assertNotIn(">10:40</a>", sent[0])

    def test_freed_seats_only_with_flag(self):
        event = self.net.days["2026-12-24"][0]
        for enabled in (False, True):
            self.config["notify_freed_seats"] = enabled
            event["soldOut"] = True
            self.assertEqual(self.check(), [])
            event["soldOut"] = False
            self.assertEqual(len(self.check()), int(enabled))
            self.assertEqual(self.check(), [])

    # 4. Výpadek zdroje
    def test_outage_sends_one_service_message(self):
        self.check()
        self.net.down = True
        sent = [len(self.check()) for _ in range(20)]
        self.assertEqual(sent, [0] * 7 + [1] + [0] * 12)
        self.assertIn("nevidí data", self.net.sent[0])
        self.assertEqual(self.state()["failures"], 8)
        self.net.down = False
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state()["failures"], 0)
        self.net.down = True  # další výpadek se zase ohlásí
        self.assertEqual(sum(len(self.check()) for _ in range(8)), 1)

    def test_short_outage_is_silent_and_wave_after_it_is_reported(self):
        self.check()
        self.net.down = True
        for _ in range(7):
            self.assertEqual(self.check(), [])
        self.net.down = False
        self.net.add_range("2026-12-31", "2027-01-06")
        self.assertEqual(len(self.check()), 1)
        self.assertEqual(self.state()["failures"], 0)

    def test_all_screenings_gone_counts_as_outage(self):
        self.check()
        for events in self.net.days.values():
            for event in events:
                event["filmId"] = "prejmenovano"
        self.assertEqual(sum(len(self.check()) for _ in range(10)), 1)
        self.assertEqual(len(self.known()["dates"]), 14)

    def test_changed_api_shape_counts_as_failure(self):
        self.check()
        for events in self.net.days.values():
            for event in events:
                del event["attributeIds"]
        self.assertEqual(self.check(), [])
        self.assertEqual(self.state()["failures"], 1)

    def test_one_broken_day_does_not_hide_wave(self):
        self.check()
        self.net.broken_days = {"2027-03-09"}
        self.net.add("2026-12-31", A)
        self.assertEqual(len(self.check()), 1)
        self.assertEqual(self.state()["failures"], 1)

    def test_broken_known_days_do_not_block_new_wave(self):
        self.check()
        self.net.broken_days = {f"2026-12-{d}" for d in range(17, 31)}
        self.net.add_range("2026-12-31", "2027-01-06")
        self.net.asked_days.clear()
        self.assertEqual(len(self.check()), 1)
        self.assertEqual(self.net.asked_days[0], "2026-12-31")

    def test_one_malformed_event_does_not_hide_the_day(self):
        self.check()
        self.net.add("2026-12-31", ["8:00"], film="jiny")
        self.net.days["2026-12-31"][0]["attributeIds"] = None
        self.net.add("2026-12-31", A)
        self.assertIn("Nově vypsáno: 31. 12., 5 projekcí", self.check()[0])
        self.assertEqual(self.state()["failures"], 1)

    def test_broken_unknown_days_are_retried_only_after_the_rest(self):
        self.check()
        bad = {"2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03"}
        self.net.broken_days = bad
        self.net.add_range("2026-12-31", "2027-01-06")
        self.net.asked_days.clear()
        sent = self.check()
        self.assertIn("Nově vypsáno: 4. 1.–6. 1., 15 projekcí", sent[0])
        self.assertEqual(self.net.asked_days.count("2026-12-31"), 3)
        self.assertEqual(self.net.asked_days.count("2027-01-04"), 1)
        self.net.broken_days = set()  # zbytek dorazí, jakmile se dny opraví
        self.assertIn("Nově vypsáno: 31. 12.–3. 1., 20 projekcí", self.check()[0])

    def test_day_that_recovers_on_retry_is_not_a_failure(self):
        self.check()
        self.net.broken_days = {"2026-12-20"}
        with mock.patch("time.sleep", lambda s: s >= 5 and self.net.broken_days.clear()):
            self.assertEqual(self.check(), [])
        self.assertEqual(self.state()["failures"], 0)

    def test_slow_source_stops_within_budget_and_counts_as_failure(self):
        self.check()
        self.net.add("2026-12-31", A)
        clock = iter(range(0, 100000, 100))  # každý dotaz na čas = 100 s
        with mock.patch("time.monotonic", lambda: next(clock)):
            self.assertEqual(len(self.check()), 1)
        self.assertEqual(self.state()["failures"], 1)

    # Doručení
    def test_failed_delivery_is_retried_next_run(self):
        self.check()
        self.net.add("2026-12-31", A)
        self.net.telegram_failures = 2
        with self.assertRaises(watchdog.NotifyError):
            self.check()
        self.assertNotIn("2026-12-31", self.known()["dates"])
        self.assertNotIn("tajny-token", self.log)
        self.net.telegram_failures = 1  # první pokus selže, druhý projde
        self.assertEqual(len(self.check()), 1)
        self.assertEqual(self.check(), [])

    def test_dry_run_sends_and_saves_nothing(self):
        self.check()
        before = self.state_path.read_bytes()
        self.net.add("2026-12-31", A)
        self.assertEqual(self.check(dry_run=True), [])
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertIn("nová vlna", self.log)

    # Stav
    def test_state_file_changes_only_when_needed(self):
        self.check()
        before = self.state_path.read_bytes()
        self.check(NOW + timedelta(hours=3))
        self.assertEqual(self.state_path.read_bytes(), before)
        self.check(NOW + timedelta(days=12))  # pořád prosinec
        self.assertEqual(self.state_path.read_bytes(), before)

    def test_corrupt_state_is_an_error_not_a_seed(self):
        self.state_path.write_text("{rozbito", encoding="utf-8")
        with self.assertRaises(watchdog.ConfigError):
            self.check()

    def test_long_message_fits_telegram_limits(self):
        self.config["films"].append(
            {"slug": "nove", "label": "NOVÉ <&>", "cc_film_id": "n1", "auditoriums": ["IMAX"]}
        )
        self.check()
        for i in range(90):
            day = (date(2027, 1, 10) + timedelta(days=i)).isoformat()
            self.net.add(day, A, film="n1")
        sent = self.check()
        self.assertEqual(len(sent), 1)
        self.assertIn("NOVÉ &lt;&amp;&gt;", sent[0])
        self.assertLessEqual(sent[0].count("<a "), 90)
        self.assertLess(len(re.sub(r"<[^>]+>", "", sent[0])), 4096)

    def test_several_big_waves_are_shortened_not_rejected(self):
        for i in range(4):
            self.config["films"].append(
                {"slug": f"f{i}", "label": f"F{i}", "cc_film_id": f"f{i}", "attributes": ["70-mm"]}
            )
        self.check()
        for i in range(4):
            for offset in range(40):
                day = (date(2027, 1, 10) + timedelta(days=offset)).isoformat()
                self.net.add(day, A, film=f"f{i}")
        sent = self.check()
        self.assertEqual(len(sent), 1)
        self.assertLess(len(re.sub(r"<[^>]+>", "", sent[0])), 4096)
        self.assertEqual(sent[0].count("<a "), sent[0].count("</a>"))
        self.assertIn("zkráceno", sent[0])
        for i in range(4):  # žádný film ze zprávy nevypadne
            self.assertIn(f"F{i} — nová vlna", sent[0])
        self.assertEqual(sent[0].count("Nově vypsáno: 10. 1.–18. 2., 200 projekcí"), 4)

    def test_config_and_state_types(self):
        root = Path(watchdog.__file__).parent
        text = (root / "config.yaml").read_text(encoding="utf-8")
        path = self.state_path.with_name("config.yaml")
        path.write_text(text.replace("failure_limit: 8", 'failure_limit: "8"'), encoding="utf-8")
        self.assertEqual(watchdog.load_config(path)["failure_limit"], 8)
        path.write_text(text.replace('["IMAX"]', '[""]'), encoding="utf-8")
        with self.assertRaises(watchdog.ConfigError):
            watchdog.load_config(path)
        self.state_path.write_text('{"failures": "3", "outage_notified": false, "films": {}}')
        with self.assertRaises(watchdog.ConfigError):
            watchdog.load_state(self.state_path)

    def test_shipped_config_is_valid(self):
        root = Path(watchdog.__file__).parent
        loaded = watchdog.load_config(root / "config.yaml")
        self.assertFalse(loaded["notify_new_times"])
        self.assertFalse(loaded["notify_freed_seats"])
        watchdog.load_state(root / "state.json")


if __name__ == "__main__":
    unittest.main()
