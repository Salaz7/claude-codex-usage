"""Unit tests for usage_monitor. Hermetic: no network, no real credentials.

Run:  uv run --python 3.12 python -m unittest -v
"""

import json
import os
import struct
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
from datetime import timedelta
from email.message import Message
from pathlib import Path
from unittest import mock

import usage_monitor as um

# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #

class TestParseReset(unittest.TestCase):
    def test_iso_with_offset(self):
        dt = um.parse_reset("2026-09-20T11:50:00.751472+00:00")
        self.assertIsNotNone(dt)
        self.assertEqual(dt.year, 2026)
        self.assertIsNotNone(dt.tzinfo)

    def test_iso_with_z(self):
        dt = um.parse_reset("2026-09-20T07:51:34.733Z")
        self.assertIsNotNone(dt)
        self.assertIsNotNone(dt.tzinfo)

    def test_unix_int_and_float(self):
        self.assertEqual(um.parse_reset(1790483892).year, 2026)
        self.assertIsNotNone(um.parse_reset(1790483892.5))

    def test_naive_iso_gets_utc(self):
        dt = um.parse_reset("2026-09-20T11:50:00")
        self.assertIsNotNone(dt.tzinfo)

    def test_bad_values(self):
        for v in (None, "", "not-a-date", {}, []):
            self.assertIsNone(um.parse_reset(v))


class TestCountdown(unittest.TestCase):
    def test_values(self):
        self.assertEqual(um.human_countdown(0), "now")
        self.assertEqual(um.human_countdown(-5), "now")
        self.assertEqual(um.human_countdown(45), "45s")
        self.assertEqual(um.human_countdown(70), "1m")
        self.assertEqual(um.human_countdown(4321), "1h 12m")
        self.assertEqual(um.human_countdown(90061), "1d 1h")


class TestAgo(unittest.TestCase):
    def test_none(self):
        self.assertEqual(um.human_ago(None), "never")

    def test_scales(self):
        now = um.now_utc()
        self.assertTrue(um.human_ago(now).endswith("s ago"))
        self.assertEqual(um.human_ago(now - timedelta(minutes=5)), "5m ago")
        self.assertEqual(um.human_ago(now - timedelta(hours=3)), "3h ago")
        self.assertEqual(um.human_ago(now - timedelta(days=2)), "2d ago")


class TestExpectedPct(unittest.TestCase):
    def test_none_inputs(self):
        self.assertIsNone(um.expected_pct(None, um.SEVEN_DAY_S))
        self.assertIsNone(um.expected_pct(um.now_utc(), None))

    def test_halfway(self):
        # Reset is half a 5-hour window away -> expected ~50%.
        reset = um.now_utc() + timedelta(seconds=um.FIVE_HOUR_S / 2)
        val = um.expected_pct(reset, um.FIVE_HOUR_S)
        self.assertAlmostEqual(val, 50.0, delta=1.0)

    def test_clamped(self):
        past = um.now_utc() - timedelta(hours=1)
        self.assertEqual(um.expected_pct(past, um.FIVE_HOUR_S), 100.0)
        future = um.now_utc() + timedelta(days=30)
        self.assertEqual(um.expected_pct(future, um.SEVEN_DAY_S), 0.0)


class TestClaudeInterval(unittest.TestCase):
    """The adaptive 429-recovery cadence (pure policy)."""

    def _plan(self, **kw):
        kw.setdefault("base_poll", 180.0)
        kw.setdefault("prev_interval", 180.0)
        kw.setdefault("had_429", False)
        kw.setdefault("retry_after", None)
        kw.setdefault("recent_429", False)
        kw.setdefault("rng", lambda: 0.5)  # 0.5 -> no jitter
        return um.plan_claude_interval(**kw)

    def test_steady_state_is_base(self):
        self.assertEqual(self._plan(base_poll=180.0), 180.0)
        self.assertEqual(self._plan(base_poll=240.0), 240.0)

    def test_jitter_bounds(self):
        self.assertAlmostEqual(self._plan(rng=lambda: 0.0), 180.0 * 0.9)
        self.assertAlmostEqual(self._plan(rng=lambda: 1.0), 180.0 * 1.1)

    def test_first_429_floors_at_min(self):
        # No Retry-After: 180*1.5=270 would be too low, so it floors at the min.
        self.assertEqual(
            self._plan(had_429=True, prev_interval=180.0), um.POST_429_MIN_POLL
        )

    def test_429_aimd_growth(self):
        self.assertEqual(
            self._plan(had_429=True, prev_interval=360.0), 360.0 * um.POST_429_BACKOFF_MULT
        )
        # Growth is capped at the ceiling.
        self.assertEqual(
            self._plan(had_429=True, prev_interval=1500.0), um.POST_429_MAX_POLL
        )

    def test_429_retry_after_honored_with_margin(self):
        self.assertEqual(
            self._plan(had_429=True, retry_after=42), 42 + um.RETRY_AFTER_MARGIN
        )

    def test_429_retry_after_capped(self):
        self.assertEqual(self._plan(had_429=True, retry_after=9000), um.RETRY_AFTER_MAX)

    def test_recent_429_holds_floor_on_success(self):
        # A success while a 429 is still recent stays at the floor, not base.
        self.assertEqual(self._plan(recent_429=True, base_poll=180.0), um.POST_429_MIN_POLL)

    def test_recovers_to_base_after_window(self):
        self.assertEqual(self._plan(recent_429=False, base_poll=180.0), 180.0)


class TestBarColor(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(um.bar_color(10), um.COL["green"])
        self.assertEqual(um.bar_color(69.9), um.COL["green"])
        self.assertEqual(um.bar_color(70), um.COL["amber"])
        self.assertEqual(um.bar_color(89.9), um.COL["amber"])
        self.assertEqual(um.bar_color(90), um.COL["red"])
        self.assertEqual(um.bar_color(100), um.COL["red"])


class TestMeterWindow(unittest.TestCase):
    def test_prefers_weekly_over_higher_windows(self):
        wins = [
            {"name": "5-hour", "pct": 90.0},
            {"name": "Weekly", "pct": 30.0},
            {"name": "Fable", "pct": 100.0},
        ]
        chosen = um.pick_meter_window(wins)
        self.assertEqual(chosen["name"], "Weekly")
        self.assertEqual(chosen["pct"], 30.0)

    def test_falls_back_to_worst_when_no_weekly(self):
        wins = [{"name": "5-hour", "pct": 40.0}, {"name": "Daily", "pct": 75.0}]
        self.assertEqual(um.pick_meter_window(wins)["pct"], 75.0)

    def test_empty(self):
        self.assertIsNone(um.pick_meter_window([]))


class TestStartHidden(unittest.TestCase):
    def test_flags(self):
        for flag in ("--minimized", "--tray", "--hidden"):
            self.assertTrue(um.wants_start_hidden([flag], {}))

    def test_config_key(self):
        self.assertTrue(um.wants_start_hidden([], {"start_hidden": True}))
        self.assertFalse(um.wants_start_hidden([], {"start_hidden": False}))

    def test_default_and_unknown_args(self):
        self.assertFalse(um.wants_start_hidden([], {}))
        self.assertFalse(um.wants_start_hidden(["--nope"], {}))


class TestCodexLabel(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(um.codex_window_label(300), "5-hour")
        self.assertEqual(um.codex_window_label(10080), "Weekly")
        self.assertEqual(um.codex_window_label(1440), "Daily")
        self.assertEqual(um.codex_window_label(60), "60m")
        self.assertEqual(um.codex_window_label(4320), "3d")
        self.assertEqual(um.codex_window_label(120), "2h")
        self.assertEqual(um.codex_window_label(None), "Limit")


# --------------------------------------------------------------------------- #
# Claude response normalization (pure)
# --------------------------------------------------------------------------- #

class TestBuildClaudeWindows(unittest.TestCase):
    def test_full_response(self):
        raw = {
            "five_hour": {"utilization": 2, "resets_at": "2026-09-20T11:50:00+00:00"},
            "seven_day": {"utilization": 85, "resets_at": "2026-09-20T09:00:00+00:00"},
            "limits": [
                {"scope": {"model": {"display_name": "Fable"}}, "percent": 100,
                 "resets_at": "2026-09-20T09:00:00+00:00"},
            ],
        }
        w = um.build_claude_windows(raw)
        names = [x["name"] for x in w]
        self.assertEqual(names, ["5-hour", "Weekly", "Fable"])
        self.assertEqual(w[0]["pct"], 2.0)
        self.assertEqual(w[1]["window_s"], um.SEVEN_DAY_S)
        self.assertIsNotNone(w[2]["reset_dt"])

    def test_missing_pieces(self):
        self.assertEqual(um.build_claude_windows({}), [])
        w = um.build_claude_windows({"seven_day": {"utilization": 50}})
        self.assertEqual(len(w), 1)
        self.assertIsNone(w[0]["reset_dt"])

    def test_ignores_bad_limits(self):
        raw = {"limits": [
            "junk",
            {"scope": {}, "percent": 10},                       # no model
            {"scope": {"model": {"display_name": "X"}}},         # no percent
            {"scope": {"model": {"display_name": "Y"}}, "percent": 33},
        ]}
        w = um.build_claude_windows(raw)
        self.assertEqual([x["name"] for x in w], ["Y"])
        self.assertEqual(w[0]["pct"], 33.0)


# --------------------------------------------------------------------------- #
# Credential reading (temp CLAUDE_CONFIG_DIR, no real secrets)
# --------------------------------------------------------------------------- #

class TestAccounts(unittest.TestCase):
    """cswap multi-account discovery + per-account cached-usage reads (temp dirs)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._p = mock.patch.object(um, "claude_swap_backup_root", return_value=self.root)
        self._p.start()

    def tearDown(self):
        self._p.stop()
        self.tmp.cleanup()

    def _seq(self, obj):
        (self.root / "sequence.json").write_text(json.dumps(obj), encoding="utf-8")

    def test_no_cswap_is_empty(self):
        self.assertEqual(um.read_claude_accounts(), [])

    def test_bad_sequence_is_empty(self):
        (self.root / "sequence.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(um.read_claude_accounts(), [])

    def test_parses_order_and_active(self):
        self._seq({
            "activeAccountNumber": 3,
            "sequence": [1, 2, 3],
            "accounts": {
                "1": {"email": "a@x.com"},
                "2": {"email": "b@x.com"},
                "3": {"email": "c@x.com"},
            },
        })
        accts = um.read_claude_accounts()
        self.assertEqual([a["email"] for a in accts], ["a@x.com", "b@x.com", "c@x.com"])
        self.assertEqual([a["slot"] for a in accts], [1, 2, 3])
        self.assertEqual([a["active"] for a in accts], [False, False, True])

    def test_switch_and_added_account_seen_on_next_read(self):
        self._seq({"activeAccountNumber": 1, "sequence": [1, 2],
                   "accounts": {"1": {"email": "a@x.com"}, "2": {"email": "b@x.com"}}})
        before = um.read_claude_accounts()
        self.assertEqual(um.active_slot_of(before), 1)
        # cswap adds a third account and makes it active: the next read (the
        # app re-reads live) has it, so it is tracked rather than frozen out.
        self._seq({"activeAccountNumber": 3, "sequence": [1, 2, 3],
                   "accounts": {"1": {"email": "a@x.com"}, "2": {"email": "b@x.com"},
                                "3": {"email": "c@x.com"}}})
        after = um.read_claude_accounts()
        self.assertEqual([a["slot"] for a in after], [1, 2, 3])
        self.assertEqual(um.active_slot_of(after), 3)
        self.assertNotEqual(um.account_roster_key(before), um.account_roster_key(after))

    def test_active_slot_none_when_absent_or_bad(self):
        self.assertIsNone(um.active_slot_of(um.read_claude_accounts()))
        (self.root / "sequence.json").write_text("{not json", encoding="utf-8")
        self.assertIsNone(um.active_slot_of(um.read_claude_accounts()))
        # Active number pointing at no listed account: nothing is active.
        self._seq({"activeAccountNumber": 9, "sequence": [1],
                   "accounts": {"1": {"email": "a@x.com"}}})
        self.assertIsNone(um.active_slot_of(um.read_claude_accounts()))

    def test_malformed_entries_skipped_not_raised(self):
        # Re-read every couple of seconds by the worker, so bad data must never
        # raise (that would stop all polling) and must not duplicate a section.
        self._seq({"activeAccountNumber": "junk", "sequence": [1, "x", 2, 2, 3],
                   "accounts": {"1": {"email": "a@x.com"}, "x": {"email": "x@x.com"},
                                "2": {"email": "b@x.com"}, "3": "not-a-dict"}})
        accts = um.read_claude_accounts()
        self.assertEqual([a["slot"] for a in accts], [1, 2])
        self.assertEqual([a["active"] for a in accts], [False, False])

    def test_non_object_json_is_empty(self):
        (self.root / "sequence.json").write_text("[1, 2]", encoding="utf-8")
        self.assertEqual(um.read_claude_accounts(), [])

    def _cache(self, obj):
        cache = self.root / "cache"
        cache.mkdir(exist_ok=True)
        (cache / "usage.json").write_text(json.dumps(obj), encoding="utf-8")

    def test_build_windows_from_cswap(self):
        lg = {"five_hour": {"pct": 5.0},
              "seven_day": {"pct": 45.0, "resets_at": "2026-09-23T20:00:00+00:00"},
              "scoped": [{"name": "Fable", "pct": 83.0}]}
        w = um.build_windows_from_cswap(lg)
        self.assertEqual([x["name"] for x in w], ["5-hour", "Weekly", "Fable"])
        self.assertEqual(w[1]["pct"], 45.0)
        self.assertEqual(w[2]["pct"], 83.0)
        self.assertIsNotNone(w[1]["reset_dt"])

    def test_cached_usage_reads_numbers(self):
        self._cache({"schemaVersion": 2, "accounts": {"2": {
            "email": "b@x.com", "fetchedAt": 1790000000,
            "lastGood": {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 70.0},
                         "scoped": [{"name": "Fable", "pct": 64.0}]}}}})
        out = um.read_account_cached_usage({"slot": 2, "email": "b@x.com", "active": False})
        self.assertEqual([w["name"] for w in out["windows"]], ["5-hour", "Weekly", "Fable"])
        self.assertEqual(out["windows"][1]["pct"], 70.0)
        self.assertIsNotNone(out["at"])

    def test_cached_usage_missing_raises(self):
        with self.assertRaises(um.UsageError) as cm:
            um.read_account_cached_usage({"slot": 2, "email": "b@x.com", "active": False})
        self.assertEqual(cm.exception.kind, "nodata")

    def test_cached_usage_identity_mismatch(self):
        self._cache({"schemaVersion": 2, "accounts": {"2": {
            "email": "someone-else@x.com", "fetchedAt": 1790000000,
            "lastGood": {"seven_day": {"pct": 70.0}}}}})
        with self.assertRaises(um.UsageError):
            um.read_account_cached_usage({"slot": 2, "email": "b@x.com", "active": False})


class TestAccountRoster(unittest.TestCase):
    """Following cswap's account list while running (pure helpers)."""

    A = {"slot": 1, "email": "a@x.com", "active": True}
    B = {"slot": 2, "email": "b@x.com", "active": False}
    C = {"slot": 3, "email": "c@x.com", "active": False}

    def test_key_ignores_switches(self):
        switched = [dict(self.A, active=False), dict(self.B, active=True)]
        self.assertEqual(um.account_roster_key([self.A, self.B]),
                         um.account_roster_key(switched))

    def test_key_changes_on_add_remove_reorder(self):
        base = um.account_roster_key([self.A, self.B])
        self.assertNotEqual(base, um.account_roster_key([self.A, self.B, self.C]))
        self.assertNotEqual(base, um.account_roster_key([self.A]))
        self.assertNotEqual(base, um.account_roster_key([self.B, self.A]))

    def test_carry_keeps_unchanged_and_adds_fresh(self):
        sa, sb = {"data": "a"}, {"data": "b"}
        out = um.carry_slot_state([self.A, self.B], [self.A, self.B, self.C],
                                  {1: sa, 2: sb}, lambda: {"data": None})
        self.assertIs(out[1], sa)        # same object: numbers and cadence kept
        self.assertIs(out[2], sb)
        self.assertEqual(out[3], {"data": None})

    def test_carry_drops_removed(self):
        out = um.carry_slot_state([self.A, self.B], [self.A], {1: {}, 2: {}}, dict)
        self.assertEqual(list(out), [1])

    def test_carry_resets_reused_slot(self):
        # cswap re-used slot 2 for a different login: never show the old numbers.
        other = {"slot": 2, "email": "z@x.com", "active": False}
        out = um.carry_slot_state([self.B], [other], {2: {"data": "b"}},
                                  lambda: {"data": None})
        self.assertEqual(out[2], {"data": None})

    def test_carry_from_single_mode(self):
        # cswap set up while running: the synthetic slot 0 gives way to real ones.
        single = {"slot": 0, "email": None, "active": True}
        out = um.carry_slot_state([single], [self.A, self.B], {0: {"data": "s"}},
                                  lambda: {"data": None})
        self.assertEqual(sorted(out), [1, 2])


class TestReadClaudeOauth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._prev = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = self.tmp.name

    def tearDown(self):
        if self._prev is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = self._prev
        self.tmp.cleanup()

    def _write(self, text):
        Path(self.tmp.name, ".credentials.json").write_text(text, encoding="utf-8")

    def test_missing_file(self):
        with self.assertRaises(um.UsageError) as cm:
            um.read_claude_oauth()
        self.assertEqual(cm.exception.kind, "noauth")

    def test_bad_json(self):
        self._write("{not json")
        with self.assertRaises(um.UsageError) as cm:
            um.read_claude_oauth()
        self.assertEqual(cm.exception.kind, "noauth")

    def test_no_token(self):
        self._write(json.dumps({"claudeAiOauth": {"refreshToken": "x"}}))
        with self.assertRaises(um.UsageError):
            um.read_claude_oauth()

    def test_valid(self):
        self._write(json.dumps({"claudeAiOauth": {
            "accessToken": "fake-token", "subscriptionType": "max"}}))
        oauth = um.read_claude_oauth()
        self.assertEqual(oauth["accessToken"], "fake-token")
        self.assertEqual(oauth["subscriptionType"], "max")


# --------------------------------------------------------------------------- #
# Claude fetch error mapping (urlopen + read_claude_oauth mocked)
# --------------------------------------------------------------------------- #

class _FakeResp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._b


class TestFetchClaudeErrors(unittest.TestCase):
    def setUp(self):
        self._p = mock.patch.object(
            um, "read_claude_oauth",
            return_value={"accessToken": "t", "subscriptionType": "max"})
        self._p.start()

    def tearDown(self):
        self._p.stop()

    def test_success(self):
        payload = {"five_hour": {"utilization": 5}, "seven_day": {"utilization": 40}}
        with mock.patch.object(um.urllib.request, "urlopen",
                               return_value=_FakeResp(payload)):
            out = um.fetch_claude_usage()
        self.assertEqual(out["sub"], "max")
        self.assertEqual(len(out["windows"]), 2)

    def test_401_is_stale(self):
        err = urllib.error.HTTPError("u", 401, "no", Message(), None)
        with mock.patch.object(um.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(um.UsageError) as cm:
                um.fetch_claude_usage()
        self.assertEqual(cm.exception.kind, "stale")

    def test_429_backoff(self):
        hdrs = Message()
        hdrs["Retry-After"] = "42"
        err = urllib.error.HTTPError("u", 429, "slow", hdrs, None)
        with mock.patch.object(um.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(um.UsageError) as cm:
                um.fetch_claude_usage()
        self.assertEqual(cm.exception.kind, "ratelimit")
        self.assertEqual(getattr(cm.exception, "retry_after", None), 42)

    def test_network(self):
        err = urllib.error.URLError("offline")
        with mock.patch.object(um.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(um.UsageError) as cm:
                um.fetch_claude_usage()
        self.assertEqual(cm.exception.kind, "network")


# --------------------------------------------------------------------------- #
# Codex parsing (temp CODEX_HOME with synthetic rollout files)
# --------------------------------------------------------------------------- #

def _rl_line(ts, primary=None, secondary=None, plan="pro"):
    rl = {"limit_id": "codex", "primary": primary, "secondary": secondary,
          "plan_type": plan}
    return json.dumps({"timestamp": ts, "type": "event_msg",
                       "payload": {"type": "token_count", "rate_limits": rl}})


class TestCodex(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._prev = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = self.tmp.name
        self.daydir = Path(self.tmp.name, "sessions", "2026", "09", "20")
        self.daydir.mkdir(parents=True)

    def tearDown(self):
        if self._prev is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = self._prev
        self.tmp.cleanup()

    def _file(self, name, lines, mtime=None):
        p = self.daydir / name
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def test_no_sessions_dir(self):
        # Point somewhere with no sessions/ at all.
        with mock.patch.dict(os.environ, {"CODEX_HOME": tempfile.gettempdir() + "/nope_xyz"}):
            with self.assertRaises(um.UsageError) as cm:
                um.fetch_codex_usage()
            self.assertEqual(cm.exception.kind, "noauth")

    def test_no_rate_limits(self):
        self._file("rollout-a.jsonl", [json.dumps({"timestamp": "2026-09-20T10:00:00Z",
                                                    "payload": {"type": "x"}})])
        with self.assertRaises(um.UsageError) as cm:
            um.fetch_codex_usage()
        self.assertEqual(cm.exception.kind, "nodata")

    def test_weekly_only(self):
        line = _rl_line("2026-09-20T10:00:00Z",
                        primary={"used_percent": 21.0, "window_minutes": 10080,
                                 "resets_at": 1790483892},
                        secondary=None)
        self._file("rollout-a.jsonl", [line])
        out = um.fetch_codex_usage()
        self.assertEqual(out["plan"], "pro")
        self.assertEqual(len(out["windows"]), 1)
        self.assertEqual(out["windows"][0]["name"], "Weekly")
        self.assertEqual(out["windows"][0]["pct"], 21.0)

    def test_primary_and_secondary_sorted(self):
        line = _rl_line("2026-09-20T10:00:00Z",
                        primary={"used_percent": 80.0, "window_minutes": 10080,
                                 "resets_at": 1790483892},
                        secondary={"used_percent": 30.0, "window_minutes": 300,
                                   "resets_at": 1790000000})
        self._file("rollout-a.jsonl", [line])
        out = um.fetch_codex_usage()
        names = [w["name"] for w in out["windows"]]
        self.assertEqual(names, ["5-hour", "Weekly"])  # 300 min sorts before 10080

    def test_newest_timestamp_wins_across_files(self):
        older_mtime, newer_mtime = 1_000_000, 2_000_000
        # File with NEWER mtime but OLDER internal timestamp / lower percent.
        self._file("rollout-newmtime.jsonl", [
            _rl_line("2026-09-20T08:00:00Z",
                     primary={"used_percent": 10.0, "window_minutes": 10080,
                              "resets_at": 1790483892})],
            mtime=newer_mtime)
        # File with OLDER mtime but NEWER internal timestamp / higher percent.
        self._file("rollout-oldmtime.jsonl", [
            _rl_line("2026-09-20T12:00:00Z",
                     primary={"used_percent": 55.0, "window_minutes": 10080,
                              "resets_at": 1790483892})],
            mtime=older_mtime)
        out = um.fetch_codex_usage()
        self.assertEqual(out["windows"][0]["pct"], 55.0)

    def test_skips_null_used_percent(self):
        line = _rl_line("2026-09-20T10:00:00Z",
                        primary={"used_percent": None, "window_minutes": 300,
                                 "resets_at": 1790000000},
                        secondary={"used_percent": 12.0, "window_minutes": 10080,
                                   "resets_at": 1790483892})
        self._file("rollout-a.jsonl", [line])
        out = um.fetch_codex_usage()
        self.assertEqual(len(out["windows"]), 1)
        self.assertEqual(out["windows"][0]["name"], "Weekly")


# --------------------------------------------------------------------------- #
# Shared snapshot
# --------------------------------------------------------------------------- #

class TestSnapshot(unittest.TestCase):
    ACCOUNTS = [
        {"slot": 1, "email": "first.person@example.com", "active": False},
        {"slot": 2, "email": "second.person@example.com", "active": True},
    ]

    def _states(self):
        reset = um.parse_reset("2026-09-20T12:00:00Z")
        at = um.parse_reset("2026-09-20T10:00:00Z")
        claude = {
            1: {"data": {"windows": [{"name": "Weekly", "pct": 34.567, "reset_dt": reset,
                                       "window_s": um.SEVEN_DAY_S}],
                         "sub": None, "at": at}, "err": None},
            2: {"data": {"windows": [{"name": "5-hour", "pct": 62.0, "reset_dt": reset,
                                       "window_s": um.FIVE_HOUR_S}],
                         "sub": "max", "at": at},
                "err": um.UsageError("network", "Offline at C:/Users/someone key=abc")},
        }
        codex = {"data": None, "err": um.UsageError("nodata", "No Codex usage recorded yet")}
        return claude, codex

    def test_numbers_and_emails_never_messages(self):
        claude, codex = self._states()
        snap = um.build_snapshot(self.ACCOUNTS, 2, claude, codex)
        text = json.dumps(snap)
        for word in ("Offline", "someone", "key=abc", "recorded"):
            self.assertNotIn(word, text)
        self.assertEqual([a["email"] for a in snap["claude"]],
                         ["first.person@example.com", "second.person@example.com"])
        self.assertEqual(snap["format"], um.SNAPSHOT_FORMAT)
        first, second = snap["claude"]
        self.assertEqual((first["slot"], first["active"], first["plan"], first["error"]), (1, False, None, None))
        self.assertEqual((second["slot"], second["active"], second["plan"], second["error"]),
                         (2, True, "max", "network"))
        self.assertEqual(first["windows"], [{"name": "Weekly", "pct": 34.57,
                                             "resets_at": "2026-09-20T12:00:00Z",
                                             "window_s": um.SEVEN_DAY_S}])
        self.assertEqual(second["at"], "2026-09-20T10:00:00Z")
        self.assertEqual(snap["codex"], {"plan": None, "at": None, "windows": [], "error": "nodata"})

    def test_single_account_mode(self):
        snap = um.build_snapshot([{"slot": 0, "email": None, "active": True}], 0,
                                 {0: {"data": None, "err": None}}, {"data": None, "err": None})
        self.assertEqual(snap["claude"], [{"slot": 0, "active": True, "email": None, "plan": None,
                                           "at": None, "windows": [], "error": None}])

    def test_only_real_emails_are_shared(self):
        odd = ["account 3", "two@at@example.com", "a b@example.com", "x@localhost", "@example.com",
               "line\nbreak@example.com", "x" * 250 + "@example.com", None, 7]
        accounts = [{"slot": i + 1, "email": e, "active": False} for i, e in enumerate(odd)]
        snap = um.build_snapshot(accounts, None, {}, {"data": None, "err": None})
        self.assertEqual([a["email"] for a in snap["claude"]], [None] * len(odd))

    def test_write_replaces_the_whole_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sub" / "usage.json"
            self.assertTrue(um.write_snapshot(p, {"format": 1, "n": 1}))
            self.assertTrue(um.write_snapshot(p, {"format": 1, "n": 2}))
            self.assertEqual(json.loads(p.read_text(encoding="utf-8"))["n"], 2)
            self.assertEqual([x.name for x in p.parent.iterdir()], ["usage.json"])

    def test_write_failure_returns_false(self):
        with tempfile.TemporaryDirectory() as d:
            blocker = Path(d) / "a-file"
            blocker.write_text("x", encoding="utf-8")
            self.assertFalse(um.write_snapshot(blocker / "usage.json", {"format": 1}))

    def test_path_sits_next_to_config(self):
        with mock.patch.dict(os.environ, {"APPDATA": "C:/somewhere"}):
            self.assertEqual(um.snapshot_path(), um.config_path().parent / "usage.json")

    def _fake_app(self, d):
        return types.SimpleNamespace(
            lock=threading.Lock(), claude_state={0: {"data": None, "err": None}},
            codex_state={"data": None, "err": None}, active_slot=0,
            _snap_path=Path(d) / "usage.json", _snap_body=None, _snap_at=0.0, _snap_retry_at=0.0)

    def test_share_writes_on_change_and_heartbeat_only(self):
        accounts = [{"slot": 0, "email": None, "active": True}]
        writes = []
        real = um.write_snapshot

        def spy(path, snap):
            writes.append(snap)
            return real(path, snap)

        with tempfile.TemporaryDirectory() as d:
            app = self._fake_app(d)
            with mock.patch.object(um, "write_snapshot", spy), \
                    mock.patch.object(um.time, "monotonic", return_value=1000.0) as mono:
                um.App._share_snapshot(app, accounts)
                um.App._share_snapshot(app, accounts)
                self.assertEqual(len(writes), 1)          # unchanged: no second write
                app.codex_state = {"data": None, "err": um.UsageError("nodata", "x")}
                um.App._share_snapshot(app, accounts)
                self.assertEqual(len(writes), 2)          # changed: written at once
                mono.return_value = 1000.0 + um.SNAPSHOT_HEARTBEAT_S + 1
                um.App._share_snapshot(app, accounts)
                self.assertEqual(len(writes), 3)          # heartbeat
            saved = json.loads((Path(d) / "usage.json").read_text(encoding="utf-8"))
            self.assertTrue(saved["written_at"].endswith("Z"))
            self.assertEqual(saved["codex"]["error"], "nodata")

    def test_failed_write_waits_before_trying_again(self):
        accounts = [{"slot": 0, "email": None, "active": True}]
        tries = []
        with tempfile.TemporaryDirectory() as d:
            app = self._fake_app(d)
            with mock.patch.object(um, "write_snapshot", lambda p, s: tries.append(1) or False), \
                    mock.patch.object(um.time, "monotonic", return_value=500.0) as mono:
                um.App._share_snapshot(app, accounts)
                um.App._share_snapshot(app, accounts)
                self.assertEqual(len(tries), 1)
                mono.return_value = 500.0 + um.SNAPSHOT_RETRY_S + 1
                um.App._share_snapshot(app, accounts)
                self.assertEqual(len(tries), 2)


# --------------------------------------------------------------------------- #
# Tray icon generator
# --------------------------------------------------------------------------- #

class TestIco(unittest.TestCase):
    def test_valid_ico_header(self):
        data = um.make_tray_ico(32)
        reserved, typ, count = struct.unpack("<HHH", data[:6])
        self.assertEqual(reserved, 0)
        self.assertEqual(typ, 1)      # 1 = icon
        self.assertEqual(count, 1)
        # 22-byte header (6 dir + 16 entry) + 40 BIH + 32*32*4 XOR + 32*4 AND
        self.assertEqual(len(data), 22 + 40 + 32 * 32 * 4 + 32 * 4)

    def test_meter_dib_size(self):
        dib = um.meter_dib(32, [("85", (210, 153, 34)), ("24", (63, 185, 80))])
        # DIB only (no ICONDIR): 40 BIH + XOR + AND mask
        self.assertEqual(len(dib), 40 + 32 * 32 * 4 + 32 * 4)

    def test_meter_differs_from_bars(self):
        bars = um.bars_dib(32)
        meter = um.meter_dib(32, [("99", (248, 81, 73)), ("--", (110, 118, 129))])
        self.assertNotEqual(bars, meter)

    @unittest.skipUnless(sys.platform == "win32", "Win32 icon API")
    def test_hicon_creation(self):
        import ctypes
        dib = um.meter_dib(32, [("85", (210, 153, 34)), ("24", (63, 185, 80))])
        h = um._hicon_from_dib(dib)
        self.assertTrue(h, "CreateIconFromResourceEx returned NULL")
        ctypes.windll.user32.DestroyIcon(h)


if __name__ == "__main__":
    unittest.main(verbosity=2)
