"""
NDA (Navigation-based Deceleration Assist) for Hyundai-Kia-Genesis CAN-FD cars
running with the *stock* SCC (no openpilot longitudinal control).

How it works
------------
On CAN-FD cars openpilot does not command acceleration, so the only way to slow
the car down is to change the set speed of the car's own Smart Cruise Control.
This controller watches the posted speed limit recognised from the cluster and
the navigation head unit (see speed_limit.py) and, when the limit is below the
current set speed, asks carcontroller to emulate cruise button presses:

  * SET_DECEL - lower the SCC set speed (1 km/h per press)
  * RES_ACCEL - raise it again once the low limit is gone

Safety rules, in order of importance
------------------------------------
1. Never touch the buttons unless the driver's SCC is engaged and the car is
   moving, and never while the driver is on the brake or the accelerator.
2. Any cruise button the driver presses - or any set speed change this
   controller did not ask for - hands control back immediately and latches a
   cooldown, so openpilot stops interfering with the driver's choice.
3. The set speed is only ever moved inside the band between the recognised
   limit and the value that was set when NDA started acting. It never goes
   above that value.
4. If a button press does not change the set speed (for example because the
   panda safety model blocks SET_DECEL), the controller gives up after a few
   attempts instead of hammering the bus.
5. Everything is off unless the user enabled it (see load_config()).

The state machine has no dependencies on openpilot's runtime, so it can be unit
tested with a simulated car (see tests/test_nda.py).
"""

import json
import os
import time
from dataclasses import dataclass, replace
from enum import IntEnum

DEFAULT_CONFIG_PATH = "/data/kimever/features.json"
CONFIG_PATH_ENV = "KIMEVER_FEATURES"
DEFAULT_STATUS_PATH = "/data/kimever/nda_status.json"
STATUS_PATH_ENV = "KIMEVER_NDA_STATUS"

# Set speed below which NDA will not act (km/h).
NDA_MIN_SPEED_KMH = 30.0
# How much the set speed may differ from the target band before pressing.
NDA_TOLERANCE_KMH = 1.0
# One press per this interval, so the car can react in between.
NDA_PRESS_INTERVAL_S = 0.45
# If the set speed did not move this long after a press, count it as a miss.
NDA_PRESS_OBSERVE_S = 0.8
# Give up after this many consecutive misses.
NDA_MAX_CONSECUTIVE_MISSES = 4
# Wait this long after the driver took over with a button before helping again.
NDA_DRIVER_COOLDOWN_S = 30.0
# Wait this long after the limit disappeared before restoring the set speed.
NDA_RESTORE_DELAY_S = 3.0
# Do not chase the limit further than this (protects against bad signal data).
NDA_MAX_REDUCTION_KMH = 50.0
# The limit has to be recognised for this long before acting.
NDA_LIMIT_CONFIRM_S = 1.0
# A set speed change of at least this much is a real change.
NDA_SPEED_STEP_KMH = 0.5


class NdaButton(IntEnum):
  NONE = 0
  RES_ACCEL = 1  # raise set speed by 1 km/h
  SET_DECEL = 2  # lower set speed by 1 km/h


class NdaState(IntEnum):
  DISABLED = 0     # user turned it off
  IDLE = 1         # enabled, nothing to do
  LOWERING = 2     # pressing SET_DECEL towards the limit
  HOLDING = 3      # set speed inside the target band
  RESTORING = 4    # limit gone, pressing RES_ACCEL back to the original speed
  COOLDOWN = 5     # driver took over, leave the set speed alone
  UNAVAILABLE = 6  # buttons do not work (e.g. blocked by panda safety)


@dataclass(frozen=True)
class NdaConfig:
  enabled: bool = False
  # True once the panda firmware was rebuilt with the NDA safety patch. Without
  # it the buttons are dropped by the stock firmware, so the safety flag is only
  # announced to the panda when this is set.
  panda_patched: bool = False
  speed_offset_kmh: float = 0.0   # target = limit + offset
  min_speed_kmh: float = NDA_MIN_SPEED_KMH
  press_interval_s: float = NDA_PRESS_INTERVAL_S
  observe_s: float = NDA_PRESS_OBSERVE_S
  max_misses: int = NDA_MAX_CONSECUTIVE_MISSES
  driver_cooldown_s: float = NDA_DRIVER_COOLDOWN_S
  restore_delay_s: float = NDA_RESTORE_DELAY_S
  max_reduction_kmh: float = NDA_MAX_REDUCTION_KMH
  limit_confirm_s: float = NDA_LIMIT_CONFIRM_S
  tolerance_kmh: float = NDA_TOLERANCE_KMH


def _config_path(path: str | None = None) -> str:
  return path or os.environ.get(CONFIG_PATH_ENV, DEFAULT_CONFIG_PATH)


def load_config(path: str | None = None) -> NdaConfig:
  """
  Read the feature configuration written by tools/kimever_features.py.

  A missing or unreadable file means "everything off", which keeps a stock
  device on the old behaviour.
  """
  try:
    with open(_config_path(path), encoding="utf-8") as f:
      data = json.load(f)
  except (OSError, ValueError):
    return NdaConfig()

  if not isinstance(data, dict):
    return NdaConfig()

  def _num(key, default, low, high):
    try:
      value = float(data.get(key, default))
    except (TypeError, ValueError):
      return default
    return max(low, min(high, value))

  return NdaConfig(
    enabled=bool(data.get("nda_enabled", False)),
    panda_patched=bool(data.get("nda_panda_patched", False)),
    speed_offset_kmh=_num("nda_speed_offset_kmh", 0.0, -10.0, 20.0),
    press_interval_s=_num("nda_press_interval_s", NDA_PRESS_INTERVAL_S, 0.3, 2.0),
    driver_cooldown_s=_num("nda_driver_cooldown_s", NDA_DRIVER_COOLDOWN_S, 5.0, 300.0),
    max_reduction_kmh=_num("nda_max_reduction_kmh", NDA_MAX_REDUCTION_KMH, 0.0, 50.0),
  )


@dataclass
class NdaInput:
  now_s: float
  cruise_enabled: bool = False
  set_speed_kmh: float = 0.0
  v_ego_kmh: float = 0.0
  limit_kmh: float = 0.0
  limit_valid: bool = False
  camera_zone: bool = False
  school_zone: bool = False
  gas_pressed: bool = False
  brake_pressed: bool = False
  standstill: bool = False
  driver_button: bool = False   # a cruise button event from the driver this frame


@dataclass(frozen=True)
class NdaOutput:
  button: NdaButton = NdaButton.NONE
  state: NdaState = NdaState.IDLE
  active: bool = False
  target_speed_kmh: float = 0.0
  original_speed_kmh: float = 0.0
  status: str = ""


class NdaController:
  """Frame by frame NDA decision maker. Call update() at carcontroller rate."""

  def __init__(self, config: NdaConfig | None = None, min_speed_kmh: float | None = None):
    self.config = config or NdaConfig()
    if min_speed_kmh is not None:
      self.config = replace(self.config, min_speed_kmh=min_speed_kmh)

    self.state = NdaState.IDLE if self.config.enabled else NdaState.DISABLED
    self.output = NdaOutput(state=self.state, status="init")

    self._original_speed = 0.0     # set speed when this cycle started (0 = no cycle)
    self._target_speed = 0.0
    self._last_press_s = -1e9
    self._press_pending_since = -1e9
    self._speed_at_press = 0.0
    self._misses = 0
    self._limit_since_s = -1e9
    self._limit_lost_since_s = -1e9
    self._cooldown_until_s = -1e9

  # ------------------------------------------------------------------ helpers
  def _reset_cycle(self) -> None:
    self._original_speed = 0.0
    self._target_speed = 0.0
    self._press_pending_since = -1e9
    self._misses = 0

  def _enter(self, state: NdaState) -> None:
    self.state = state

  def _result(self, status: str, button: NdaButton = NdaButton.NONE, active: bool = False) -> NdaOutput:
    self.output = NdaOutput(button=button, state=self.state, active=active,
                            target_speed_kmh=self._target_speed,
                            original_speed_kmh=self._original_speed, status=status)
    return self.output

  def _driver_takeover(self, now_s: float, status: str) -> NdaOutput:
    """The driver has the wheel: stop, and forget the cycle we were running."""
    self._enter(NdaState.COOLDOWN if self.config.enabled else NdaState.DISABLED)
    self._cooldown_until_s = now_s + self.config.driver_cooldown_s
    self._reset_cycle()
    return self._result(status)

  def _press(self, now_s: float, set_speed_kmh: float, button: NdaButton) -> NdaOutput:
    self._last_press_s = now_s
    self._press_pending_since = now_s
    self._speed_at_press = set_speed_kmh
    return self._result("pressing", button= button, active=True)

  # ------------------------------------------------------------------- update
  def update(self, nda_input: NdaInput) -> NdaOutput:
    cfg = self.config
    now = nda_input.now_s

    if not cfg.enabled:
      self._enter(NdaState.DISABLED)
      self._reset_cycle()
      return self._result("disabled")

    # 1. The driver always wins.
    if nda_input.driver_button:
      return self._driver_takeover(now, "driver_button")

    if self.state == NdaState.COOLDOWN:
      if now < self._cooldown_until_s:
        return self._result("cooldown")
      self._enter(NdaState.IDLE)

    if self.state == NdaState.UNAVAILABLE:
      # Stays off until the driver disengages and engages again.
      if not nda_input.cruise_enabled:
        self._enter(NdaState.IDLE)
      else:
        return self._result("buttons_ineffective")

    # 2. Only while the car's own SCC is doing the driving.
    if not nda_input.cruise_enabled or nda_input.standstill or nda_input.v_ego_kmh < cfg.min_speed_kmh:
      self._enter(NdaState.IDLE)
      self._reset_cycle()
      return self._result("not_active")

    # 3. Driver on the pedals: freeze, do not fight.
    if nda_input.gas_pressed or nda_input.brake_pressed:
      return self._result("pedal_override")

    # 4. Track how long the limit has been recognised / missing.
    if nda_input.limit_valid:
      if self._limit_since_s < 0:
        self._limit_since_s = now
      self._limit_lost_since_s = -1e9
    else:
      self._limit_since_s = -1e9
      if self._limit_lost_since_s < 0:
        self._limit_lost_since_s = now

    # 5. Check what the last press did to the set speed.
    if self._press_pending_since > 0 and (now - self._press_pending_since) >= cfg.observe_s:
      if abs(nda_input.set_speed_kmh - self._speed_at_press) >= NDA_SPEED_STEP_KMH:
        self._misses = 0
      else:
        self._misses += 1
      self._press_pending_since = -1e9
      if self._misses >= cfg.max_misses:
        self._enter(NdaState.UNAVAILABLE)
        self._reset_cycle()
        return self._result("buttons_ineffective")

    # 6. Work out the band the set speed may live in.
    limit_confirmed = nda_input.limit_valid and (now - self._limit_since_s) >= cfg.limit_confirm_s
    limit_gone = (not nda_input.limit_valid and self._limit_lost_since_s >= 0 and
                  (now - self._limit_lost_since_s) >= cfg.restore_delay_s)

    if self._original_speed <= 0:
      if not limit_confirmed:
        return self._result("waiting_for_limit")
      self._original_speed = nda_input.set_speed_kmh

    if nda_input.limit_valid:
      raw_target = nda_input.limit_kmh + cfg.speed_offset_kmh
    else:
      raw_target = self._original_speed

    low = max(nda_input.limit_kmh + cfg.speed_offset_kmh if nda_input.limit_valid else 0.0,
              self._original_speed - cfg.max_reduction_kmh)
    self._target_speed = min(max(raw_target, low), self._original_speed)

    # The limit just disappeared: keep the set speed where it is for a moment, so
    # a single dropped navigation frame does not send the car back to full speed.
    if not nda_input.limit_valid and not limit_gone:
      return self._result("waiting_for_restore", active=True)

    # 7. Move the set speed towards the target, one press at a time.
    error = nda_input.set_speed_kmh - self._target_speed

    if error > cfg.tolerance_kmh:
      self._enter(NdaState.LOWERING)
      button = NdaButton.SET_DECEL
    elif error < -cfg.tolerance_kmh:
      self._enter(NdaState.RESTORING)
      button = NdaButton.RES_ACCEL
    else:
      if nda_input.limit_valid:
        self._enter(NdaState.HOLDING)
        return self._result("holding", active=True)
      # Back at the speed the driver had set: the cycle is finished.
      self._enter(NdaState.IDLE)
      self._reset_cycle()
      return self._result("restored")

    # Wait for both the press interval and the observation of the last press,
    # otherwise a miss could be overwritten before it is ever counted.
    observing = self._press_pending_since > 0 and (now - self._press_pending_since) < cfg.observe_s
    if observing or (now - self._last_press_s) < cfg.press_interval_s:
      return self._result("waiting_to_press", active=True)

    return self._press(now, nda_input.set_speed_kmh, button)


def button_for_openpilot(button: NdaButton) -> int:
  """
  Map to the values of opendbc.car.hyundai.values.Buttons.

  Kept as plain numbers so this module stays importable without opendbc.
  """
  return {
    NdaButton.NONE: 0,
    NdaButton.RES_ACCEL: 1,
    NdaButton.SET_DECEL: 2,
  }[button]


class NdaStatusWriter:
  """
  Publish the latest NDA decision so the phone can show it.

  carcontroller runs at 100 Hz, so writing every frame would be silly: the file
  is rewritten when one of the visible values changes (at most once a second)
  and as a heartbeat every few seconds so the reader can tell "not driving"
  from "this file is from yesterday". Every error is swallowed on purpose - a
  status file must never be able to disturb the driving path.
  """

  def __init__(self, path: str | None = None, min_interval_s: float = 1.0, heartbeat_s: float = 5.0):
    self.path = path or os.environ.get(STATUS_PATH_ENV, DEFAULT_STATUS_PATH)
    self.min_interval_s = min_interval_s
    self.heartbeat_s = heartbeat_s
    self._last_write_s = -1e9
    self._last_key: tuple | None = None
    self.writes = 0

  def _should_write(self, now_s: float, key: tuple) -> bool:
    since = now_s - self._last_write_s
    if since >= self.heartbeat_s:
      return True
    if since < self.min_interval_s:
      return False
    return key != self._last_key

  def _write(self, payload: dict) -> bool:
    try:
      directory = os.path.dirname(self.path)
      if directory:
        os.makedirs(directory, exist_ok=True)
      tmp = f"{self.path}.tmp"
      with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
      os.replace(tmp, self.path)
      self.writes += 1
      return True
    except (OSError, TypeError, ValueError):
      return False

  def update(self, now_s: float, nda_input: "NdaInput", nda_output: "NdaOutput", config: "NdaConfig") -> bool:
    """Write the status if it changed; returns True when the file was written."""
    payload = {
      "state": nda_output.state.name,
      "status": nda_output.status,
      "button": nda_output.button.name,
      "active": bool(nda_output.active),
      "target_kmh": round(float(nda_output.target_speed_kmh), 1),
      "original_kmh": round(float(nda_output.original_speed_kmh), 1),
      "set_speed_kmh": round(float(nda_input.set_speed_kmh), 1),
      "limit_kmh": round(float(nda_input.limit_kmh), 1),
      "limit_valid": bool(nda_input.limit_valid),
      "camera_zone": bool(nda_input.camera_zone),
      "school_zone": bool(nda_input.school_zone),
      "v_ego_kmh": round(float(nda_input.v_ego_kmh), 1),
      "cruise_enabled": bool(nda_input.cruise_enabled),
      "offset_kmh": float(config.speed_offset_kmh),
      "panda_patched": bool(config.panda_patched),
      "now_s": round(float(now_s), 2),
      "ts": round(time.time(), 2),
    }

    key = tuple(v for k, v in payload.items() if k not in ("now_s", "ts"))
    if not self._should_write(now_s, key):
      return False

    self._last_key = key
    self._last_write_s = now_s
    return self._write(payload)
