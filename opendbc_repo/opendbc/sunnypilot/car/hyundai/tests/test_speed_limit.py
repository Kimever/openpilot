import math

import pytest

from opendbc.sunnypilot.car.hyundai.speed_limit import (
  CLUSTER_LIMIT_TIMEOUT_NS,
  LIMIT_CHANGE_DOWN,
  LIMIT_CHANGE_NONE,
  LIMIT_CHANGE_UP,
  NO_LIMIT,
  SpeedLimitState,
  SpeedLimitTracker,
  decode_cluster_speed_limit,
  decode_navi_status,
)

S = 1_000_000_000


def test_decode_cluster_speed_limit_primary_sign():
  values = {"SPEED_LIMIT_1": 80, "SPEED_LIMIT_2": 0, "SCHOOL_ZONE": 0, "ARROW_DOWN": 0, "ARROW_UP": 0}
  limit, school_zone, change = decode_cluster_speed_limit(values)
  assert limit == 80
  assert not school_zone
  assert change == LIMIT_CHANGE_NONE


def test_decode_cluster_speed_limit_falls_back_to_secondary_sign():
  values = {"SPEED_LIMIT_1": 0, "SPEED_LIMIT_2": 60}
  limit, _, _ = decode_cluster_speed_limit(values)
  assert limit == 60


def test_decode_cluster_speed_limit_school_zone_and_arrows():
  values = {"SPEED_LIMIT_1": 30, "SCHOOL_ZONE": 1, "ARROW_DOWN": 1}
  limit, school_zone, change = decode_cluster_speed_limit(values)
  assert limit == 30
  assert school_zone
  assert change == LIMIT_CHANGE_DOWN

  values = {"SPEED_LIMIT_1": 50, "ARROW_UP": 1}
  assert decode_cluster_speed_limit(values)[2] == LIMIT_CHANGE_UP


@pytest.mark.parametrize("raw", [0, 3, 255, -5, "not a number", None])
def test_decode_cluster_speed_limit_rejects_impossible_values(raw):
  limit, _, _ = decode_cluster_speed_limit({"SPEED_LIMIT_1": raw})
  assert limit == NO_LIMIT


def test_decode_cluster_speed_limit_empty():
  assert decode_cluster_speed_limit({}) == (NO_LIMIT, False, LIMIT_CHANGE_NONE)


def test_decode_navi_status():
  values = {"SPEED_LIMIT": 70, "CAMERA_STATUS": 0x40, "SECTION_ALERT": 1}
  limit, camera_zone, section_zone = decode_navi_status(values)
  assert limit == 70
  assert camera_zone
  assert section_zone


def test_decode_navi_status_camera_bit_must_be_set():
  assert not decode_navi_status({"SPEED_LIMIT": 70, "CAMERA_STATUS": 0x3F})[1]
  assert not decode_navi_status({"CAMERA_STATUS": 0})[1]


def test_tracker_prefers_cluster_value():
  tracker = SpeedLimitTracker()
  tracker.update(0, {"SPEED_LIMIT_1": 80}, {"SPEED_LIMIT": 60}, 0, 0)
  state = tracker.update(1, {"SPEED_LIMIT_1": 80}, {"SPEED_LIMIT": 60}, 1, 1)
  assert state.limit == 80
  assert state.cluster_limit == 80
  assert state.nav_limit == 60
  assert state.valid
  assert state.limit_ms == pytest.approx(80 / 3.6)


def test_tracker_uses_nav_limit_when_cluster_is_blank():
  tracker = SpeedLimitTracker()
  state = tracker.update(2 * S, {"SPEED_LIMIT_1": 0}, {"SPEED_LIMIT": 50}, S, S)
  assert state.limit == 50
  assert state.valid


def test_tracker_holds_value_for_timeout_then_expires():
  tracker = SpeedLimitTracker()
  state = tracker.update(S, {"SPEED_LIMIT_1": 90}, None, S, 0)
  assert state.limit == 90

  state = tracker.update(S + CLUSTER_LIMIT_TIMEOUT_NS - 1, {}, None, 0, 0)
  assert state.limit == 90, "a short dropout must not clear the limit"

  state = tracker.update(S + CLUSTER_LIMIT_TIMEOUT_NS + 1, {}, None, 0, 0)
  assert state.limit == NO_LIMIT
  assert not state.valid


def test_tracker_ignores_stale_signal_timestamp():
  tracker = SpeedLimitTracker()
  # Message dict present, but the value was decoded a minute ago: not fresh.
  state = tracker.update(60 * S, {"SPEED_LIMIT_1": 100}, None, S, 0)
  assert not state.valid


def test_tracker_reports_school_zone_only_while_fresh():
  tracker = SpeedLimitTracker()
  state = tracker.update(S, {"SPEED_LIMIT_1": 30, "SCHOOL_ZONE": 1}, None, S, 0)
  assert state.school_zone

  state = tracker.update(S + 2 * CLUSTER_LIMIT_TIMEOUT_NS, {}, None, 0, 0)
  assert not state.school_zone


def test_tracker_clears_states_when_signals_are_missing():
  tracker = SpeedLimitTracker()
  tracker.update(S, {"SPEED_LIMIT_1": 80}, {"SPEED_LIMIT": 80, "CAMERA_STATUS": 0x40}, S, S)
  state = tracker.update(10 * S, None, None, 0, 0)
  assert state == SpeedLimitState()


def test_clone_is_independent():
  tracker = SpeedLimitTracker()
  tracker.update(S, {"SPEED_LIMIT_1": 80}, None, S, 0)
  clone = tracker.clone()
  clone.update(2 * S, {"SPEED_LIMIT_1": 60}, None, 2 * S, 0)
  assert tracker.state.limit == 80
  assert clone.state.limit == 60


def test_optional_message_frequency_is_nan():
  from opendbc.sunnypilot.car.hyundai.speed_limit import OPTIONAL_MSG_FREQ
  assert math.isnan(OPTIONAL_MSG_FREQ)
