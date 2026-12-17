import json

import pytest

from opendbc.sunnypilot.car.hyundai.nda import (
  NdaButton,
  NdaConfig,
  NdaController,
  NdaInput,
  NdaOutput,
  NdaState,
  NdaStatusWriter,
  button_for_openpilot,
  load_config,
)

FAST = dict(press_interval_s=0.05, observe_s=0.10, driver_cooldown_s=5.0, restore_delay_s=0.2,
            limit_confirm_s=0.0, max_misses=3, min_speed_kmh=30.0)


class SimCar:
  """A car whose SCC accepts cruise button presses, unless told otherwise."""

  def __init__(self, set_speed_kmh=100.0, accepts_presses=True):
    self.t = 0.0
    self.set_speed_kmh = set_speed_kmh
    self.accepts_presses = accepts_presses
    self.presses = []

  def press(self, button: NdaButton):
    self.presses.append(button)
    if not self.accepts_presses:
      return
    if button == NdaButton.SET_DECEL:
      self.set_speed_kmh -= 1.0
    elif button == NdaButton.RES_ACCEL:
      self.set_speed_kmh += 1.0


def run(controller, car, seconds, dt=0.05, limit_kmh=80.0, limit_valid=True, cruise_enabled=True,
        driver_button_frames=(), **kwargs):
  outputs = []
  steps = int(round(seconds / dt))
  for i in range(steps):
    car.t += dt
    nda_input = NdaInput(
      now_s=car.t,
      cruise_enabled=cruise_enabled,
      set_speed_kmh=car.set_speed_kmh,
      v_ego_kmh=car.set_speed_kmh,
      limit_kmh=limit_kmh,
      limit_valid=limit_valid,
      driver_button=i in driver_button_frames,
      **kwargs,
    )
    out = controller.update(nda_input)
    outputs.append(out)
    if out.button != NdaButton.NONE:
      car.press(out.button)
  return outputs


def make(config_overrides=None, **kwargs):
  cfg = NdaConfig(enabled=True, **(FAST | (config_overrides or {})))
  return NdaController(cfg, **kwargs)


def test_disabled_controller_never_presses():
  controller = NdaController(NdaConfig(enabled=False, **FAST))
  car = SimCar()
  outputs = run(controller, car, seconds=5.0)
  assert car.presses == []
  assert all(o.state == NdaState.DISABLED for o in outputs)


def test_lowers_set_speed_to_the_limit_and_holds():
  controller = make()
  car = SimCar(set_speed_kmh=100.0)
  run(controller, car, seconds=8.0, limit_kmh=80.0)

  assert car.set_speed_kmh == pytest.approx(80.0, abs=1.0)
  assert controller.state == NdaState.HOLDING

  # Nothing further happens while the limit stays.
  presses_before = len(car.presses)
  run(controller, car, seconds=3.0, limit_kmh=80.0)
  assert len(car.presses) == presses_before


def test_restores_original_set_speed_after_limit_disappears():
  controller = make()
  car = SimCar(set_speed_kmh=100.0)
  run(controller, car, seconds=8.0, limit_kmh=80.0)
  assert car.set_speed_kmh == pytest.approx(80.0, abs=1.0)

  run(controller, car, seconds=8.0, limit_kmh=0.0, limit_valid=False)
  assert car.set_speed_kmh == pytest.approx(100.0, abs=1.0)
  assert controller.state == NdaState.IDLE


def test_never_raises_above_the_driver_set_speed():
  controller = make()
  car = SimCar(set_speed_kmh=100.0)
  run(controller, car, seconds=8.0, limit_kmh=130.0)
  assert car.set_speed_kmh == pytest.approx(100.0)
  assert NdaButton.RES_ACCEL not in car.presses


def test_driver_button_presses_hand_control_back():
  controller = make()
  car = SimCar(set_speed_kmh=100.0)
  run(controller, car, seconds=2.0, limit_kmh=80.0)
  assert car.set_speed_kmh < 100.0

  # Driver presses a cruise button at the next frame.
  outputs = run(controller, car, seconds=0.1, limit_kmh=80.0, driver_button_frames=(0,))
  assert outputs[0].state == NdaState.COOLDOWN

  presses_after_override = len(car.presses)
  run(controller, car, seconds=2.0, limit_kmh=80.0)
  assert len(car.presses) == presses_after_override, "NDA must stay quiet during the cooldown"


def test_blocked_buttons_are_detected_and_abandoned():
  controller = make()
  car = SimCar(set_speed_kmh=100.0, accepts_presses=False)
  outputs = run(controller, car, seconds=10.0, limit_kmh=80.0)

  assert controller.state == NdaState.UNAVAILABLE
  assert any(o.status == "buttons_ineffective" for o in outputs)
  presses_when_abandoned = len(car.presses)

  run(controller, car, seconds=5.0, limit_kmh=80.0)
  assert len(car.presses) == presses_when_abandoned


def test_pedal_override_stops_pressing():
  controller = make()
  car = SimCar(set_speed_kmh=100.0)
  run(controller, car, seconds=2.0, limit_kmh=80.0, brake_pressed=True)
  assert car.presses == []

  run(controller, car, seconds=2.0, limit_kmh=80.0, gas_pressed=True)
  assert car.presses == []


def test_does_nothing_when_scc_not_engaged():
  controller = make()
  car = SimCar(set_speed_kmh=100.0)
  outputs = run(controller, car, seconds=5.0, limit_kmh=80.0, cruise_enabled=False)
  assert car.presses == []
  assert all(o.state == NdaState.IDLE for o in outputs)


def test_reduction_is_clamped_and_offset_is_applied():
  controller = make({"speed_offset_kmh": 5.0, "max_reduction_kmh": 10.0})
  car = SimCar(set_speed_kmh=100.0)
  run(controller, car, seconds=10.0, limit_kmh=60.0)
  # offset would be 65, but the reduction clamp stops at 90.
  assert car.set_speed_kmh == pytest.approx(90.0, abs=1.0)


def test_limit_must_be_confirmed_before_acting():
  controller = make({"limit_confirm_s": 1.0})
  car = SimCar(set_speed_kmh=100.0)
  run(controller, car, seconds=0.5, limit_kmh=80.0)
  assert car.presses == []
  run(controller, car, seconds=3.0, limit_kmh=80.0)
  assert car.presses != []


def test_button_mapping_matches_opendbc_buttons():
  assert button_for_openpilot(NdaButton.NONE) == 0
  assert button_for_openpilot(NdaButton.RES_ACCEL) == 1
  assert button_for_openpilot(NdaButton.SET_DECEL) == 2


def test_load_config_reads_features_file(tmp_path):
  path = tmp_path / "features.json"
  path.write_text(json.dumps({"nda_enabled": True, "nda_speed_offset_kmh": 3,
                              "nda_speed_offset_unused": 1}), encoding="utf-8")
  cfg = load_config(str(path))
  assert cfg.enabled
  assert cfg.speed_offset_kmh == pytest.approx(3.0)


def test_load_config_missing_or_broken_file_is_off(tmp_path):
  assert not load_config(str(tmp_path / "missing.json")).enabled
  broken = tmp_path / "broken.json"
  broken.write_text("not json", encoding="utf-8")
  assert not load_config(str(broken)).enabled


# --------------------------------------------------------------------------- status file
# carcontroller publishes its decision for tools/kimever_web_ui.py; the file is
# written from the 100 Hz control loop, so it must be cheap and must never raise.


def _status_input(limit_kmh=80.0, set_speed_kmh=100.0, now_s=1.0):
  return NdaInput(now_s=now_s, cruise_enabled=True, set_speed_kmh=set_speed_kmh, v_ego_kmh=95.0,
                  limit_kmh=limit_kmh, limit_valid=limit_kmh > 0, brake_pressed=False)


def _status_output(state=NdaState.LOWERING, status="pressing"):
  return NdaOutput(button=NdaButton.SET_DECEL, state=state, active=True,
                   target_speed_kmh=80.0, original_speed_kmh=100.0, status=status)


def test_status_writer_publishes_the_decision(tmp_path):
  path = tmp_path / "nda_status.json"
  writer = NdaStatusWriter(str(path), min_interval_s=0.0, heartbeat_s=0.0)
  inp = _status_input()
  cfg = NdaConfig(enabled=True, panda_patched=True, speed_offset_kmh=3.0)

  assert writer.update(inp.now_s, inp, _status_output(), cfg) is True
  data = json.loads(path.read_text(encoding="utf-8"))
  assert data["state"] == "LOWERING"
  assert data["status"] == "pressing"
  assert data["button"] == "SET_DECEL"
  assert data["limit_kmh"] == pytest.approx(80.0)
  assert data["set_speed_kmh"] == pytest.approx(100.0)
  assert data["target_kmh"] == pytest.approx(80.0)
  assert data["offset_kmh"] == pytest.approx(3.0)
  assert data["panda_patched"] is True
  assert data["cruise_enabled"] is True


def test_status_writer_throttles_repeated_frames(tmp_path):
  path = tmp_path / "nda_status.json"
  writer = NdaStatusWriter(str(path), min_interval_s=1.0, heartbeat_s=5.0)
  inp = _status_input()
  cfg = NdaConfig(enabled=True)

  assert writer.update(0.0, inp, _status_output(), cfg) is True
  first = path.read_text(encoding="utf-8")

  # Same decision 0.5 s later: nothing is rewritten (carcontroller calls 100x/s).
  assert writer.update(0.5, inp, _status_output(), cfg) is False
  assert path.read_text(encoding="utf-8") == first

  # A change after the minimum interval is written straight away.
  assert writer.update(1.5, inp, _status_output(NdaState.HOLDING, "holding"), cfg) is True
  assert json.loads(path.read_text(encoding="utf-8"))["state"] == "HOLDING"


def test_status_writer_heartbeats_when_nothing_changes(tmp_path):
  path = tmp_path / "nda_status.json"
  writer = NdaStatusWriter(str(path), min_interval_s=1.0, heartbeat_s=5.0)
  inp = _status_input()
  cfg = NdaConfig(enabled=True)

  assert writer.update(0.0, inp, _status_output(), cfg) is True
  assert writer.update(5.1, inp, _status_output(), cfg) is True
  assert writer.update(5.5, inp, _status_output(), cfg) is False


def test_status_writer_never_raises_on_a_bad_path(tmp_path):
  blocker = tmp_path / "blocker"
  blocker.write_text("not a directory", encoding="utf-8")
  writer = NdaStatusWriter(str(blocker / "nda_status.json"), min_interval_s=0.0, heartbeat_s=0.0)

  # No exception, just a False result: driving code must not care.
  assert writer.update(1.0, _status_input(), _status_output(), NdaConfig(enabled=True)) is False
