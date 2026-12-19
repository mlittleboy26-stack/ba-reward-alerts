import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ba_alerts as ba  # noqa: E402

TODAY = dt.date(2026, 12, 19)


def row(id_, date, o="LHR", d="HND", source="american", **cabins):
    r = {"ID": id_, "Date": date, "Source": source,
         "Route": {"OriginAirport": o, "DestinationAirport": d}}
    for p in "YWJF":
        r[f"{p}Available"] = False
    r.update(cabins)
    return r


def write_cfg(text):
    f = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
    f.write(text)
    f.close()
    return Path(f.name)


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class ConfigTests(unittest.TestCase):
    def test_groups_default_origin_and_release_window(self):
        p = write_cfg('[settings.groups]\nJAPAN=["HND","NRT"]\n'
                      '[[watch]]\ndestinations=["japan","KIX"]\nend_date="release"\n')
        cfg = ba.load_config(p, today=TODAY)
        w = cfg["watches"][0]
        self.assertEqual(w.origins, ["LHR", "LGW", "LCY"])
        self.assertEqual(w.destinations, ["HND", "NRT", "KIX"])
        self.assertEqual(w.end_date, TODAY + dt.timedelta(days=360))
        self.assertEqual(w.cabins, ["business"])

    def test_bad_cabin_rejected(self):
        p = write_cfg('[[watch]]\ndestinations=["JFK"]\ncabins=["luxury"]\n')
        with self.assertRaises(ValueError):
            ba.load_config(p, today=TODAY)

    def test_example_config_loads(self):
        cfg = ba.load_config(Path(__file__).resolve().parent.parent / "config.toml", today=TODAY)
        self.assertEqual(len(cfg["watches"]), 3)


class ExtractTests(unittest.TestCase):
    def setUp(self):
        self.w = ba.Watch("t", ["LHR"], ["HND"], ["business"], TODAY, dt.date(2027, 12, 1),
                          min_seats=2)

    def test_filters_carrier_seats_dates_and_merges_sources(self):
        items = [
            row("1", "2027-03-01", JAvailable=True, JAirlines="BA", JRemainingSeats=2, JDirect=True),
            row("2", "2027-03-01", source="qantas", JAvailable=True, JAirlines="BA",
                JRemainingSeats=4, JDirect=True),
            row("3", "2027-03-02", JAvailable=True, JAirlines="JL", JRemainingSeats=4),
            row("4", "2027-03-03", JAvailable=True, JAirlines="BA", JRemainingSeats=1),
            row("5", "2028-01-01", JAvailable=True, JAirlines="BA", JRemainingSeats=4),
            row("6", "2027-03-04", YAvailable=True, YAirlines="BA", YRemainingSeats=9),
            row("7", "2027-03-05", JAvailable=True, JAirlines="BA", JRemainingSeats=0),
        ]
        got = ba.extract_seats(items, self.w, "BA")
        self.assertEqual(sorted(got), ["2027-03-01|LHR|HND|J", "2027-03-05|LHR|HND|J"])
        merged = got["2027-03-01|LHR|HND|J"]
        self.assertEqual(merged["seats"], 4)
        self.assertEqual(merged["sources"], ["american", "qantas"])

    def test_weekday_filter(self):
        self.w.weekdays = [4]  # Friday
        items = [row("1", "2027-03-05", JAvailable=True, JAirlines="BA"),   # Fri
                 row("2", "2027-03-06", JAvailable=True, JAirlines="BA")]   # Sat
        self.assertEqual(list(ba.extract_seats(items, self.w, "BA")), ["2027-03-05|LHR|HND|J"])


class DiffTests(unittest.TestCase):
    def test_new_and_increased(self):
        prev = {"a": {"date": "2027-01-01", "seats": 2}, "b": {"date": "2027-01-02", "seats": 2}}
        cur = {"a": {"date": "2027-01-01", "seats": 2, "origin": "LHR", "destination": "HND", "cabin": "Business"},
               "b": {"date": "2027-01-02", "seats": 4, "origin": "LHR", "destination": "HND", "cabin": "Business"},
               "c": {"date": "2027-01-03", "seats": 1, "origin": "LHR", "destination": "HND", "cabin": "Business"}}
        new = ba.diff_new(cur, prev)
        self.assertEqual([(n["date"], n["change"]) for n in new],
                         [("2027-01-02", "up from 2"), ("2027-01-03", "new")])


class RunTests(unittest.TestCase):
    def test_first_run_silent_then_alerts_on_release(self):
        tmp = Path(tempfile.mkdtemp())
        cfg_path = tmp / "config.toml"
        cfg_path.write_text('[settings]\nnotifiers=["console"]\n'
                            '[[watch]]\norigins=["LHR"]\ndestinations=["HND"]\n')
        cfg = ba.load_config(cfg_path, today=TODAY)
        pages = [
            {"data": [row("1", "2027-02-01", JAvailable=True, JAirlines="BA", JRemainingSeats=2)],
             "hasMore": False},
            {"data": [row("1", "2027-02-01", JAvailable=True, JAirlines="BA", JRemainingSeats=2),
                      row("2", "2027-12-13", JAvailable=True, JAirlines="BA", JRemainingSeats=4)],
             "hasMore": False},
        ]
        requested = []

        def opener(req, timeout):
            requested.append(req)
            return FakeResp(json.dumps(pages.pop(0)).encode())

        state = tmp / "state.json"
        with mock.patch.object(ba, "send_alert", return_value=[]) as send:
            ba.run_once(cfg, ba.SeatsAeroClient("k", opener), state, today=TODAY)
            send.assert_not_called()
            new = ba.run_once(cfg, ba.SeatsAeroClient("k", opener), state, today=TODAY)
            send.assert_called_once()
            self.assertIn("LHR-HND Mon 13 Dec 2027 Business: 4 seats", send.call_args[0][2])
        self.assertEqual([n["date"] for n in new], ["2027-12-13"])
        self.assertEqual(requested[0].get_header("Partner-authorization"), "k")
        self.assertIn("carriers=BA", requested[0].full_url)

    def test_pagination_follows_more_url_and_dedupes(self):
        pages = [{"data": [row("1", "2027-02-01")], "hasMore": True, "moreURL": "/partnerapi/search?cursor=1&skip=1"},
                 {"data": [row("1", "2027-02-01"), row("2", "2027-02-02")], "hasMore": False}]
        urls = []

        def opener(req, timeout):
            urls.append(req.full_url)
            return FakeResp(json.dumps(pages.pop(0)).encode())

        res = ba.SeatsAeroClient("k", opener).search(["LHR"], ["HND"], TODAY, TODAY, ["american"],
                                                     "BA", ["business"], True)
        self.assertEqual([r["ID"] for r in res], ["1", "2"])
        self.assertEqual(urls[1], "https://seats.aero/partnerapi/search?cursor=1&skip=1")


if __name__ == "__main__":
    unittest.main()
