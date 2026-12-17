"""
Speed limit / speed camera zone recognition for Hyundai-Kia-Genesis CAN-FD cars.

The Korean 5W navigation head unit and the instrument cluster broadcast the
posted speed limit that is shown on the dash.  Two messages carry it:

  * CLUSTER_SPEED_LIMIT (0x1FA) - what the cluster displays, fused by the car
    from the navigation map and the traffic sign camera.  Also carries the
    school zone flag and up/down arrows (the limit changes ahead).
  * CANFD_NAVI_STATUS_380 (0x380) - the navigation head unit's own status:
    map speed limit, camera zone active bit and section (average speed) alert.

Nothing in this module talks to a car; it only decodes dictionaries of CAN
signal values, so it can be unit tested away from a vehicle.
"""

from dataclasses import dataclass, replace

CLUSTER_SPEED_LIMIT_MSG = "CLUSTER_SPEED_LIMIT"
NAVI_STATUS_MSG = "CANFD_NAVI_STATUS_380"

# The messages above are optional: not every platform/trim broadcasts them.
# They are registered with a NaN frequency so a missing message never marks
# the CAN parser as invalid.
OPTIONAL_MSG_FREQ = float("nan")

NO_LIMIT = 0.0
LIMIT_MIN_KMH = 5.0
LIMIT_MAX_KMH = 200.0

# CANFD_NAVI_STATUS_380 CAMERA_STATUS bit set while the navigation is showing
# a speed camera (fixed or section) ahead.
NAVI_CAMERA_ACTIVE_BIT = 0x40

# How long a decoded value is trusted after its message was last seen.
CLUSTER_LIMIT_TIMEOUT_NS = int(3.0e9)
NAVI_LIMIT_TIMEOUT_NS = int(5.0e9)

# CLUSTER_SPEED_LIMIT ARROW_UP / ARROW_DOWN report a limit change ahead.
LIMIT_CHANGE_NONE = 0
LIMIT_CHANGE_UP = 1
LIMIT_CHANGE_DOWN = 2


def speed_limit_enabled() -> bool:
  """
  The extra CAN messages are only requested when the user turned the feature on,
  so a stock device keeps exactly the parser set it shipped with.
  """
  try:
    from opendbc.sunnypilot.car.hyundai.nda import load_config
    return load_config().enabled
  except Exception:
    return False


def _sanitize_limit(value: float) -> float:
  """Return a plausible posted speed limit in km/h, or NO_LIMIT."""
  try:
    speed = float(value)
  except (TypeError, ValueError):
    return NO_LIMIT

  if speed < LIMIT_MIN_KMH or speed > LIMIT_MAX_KMH:
    return NO_LIMIT
  return speed


def decode_cluster_speed_limit(values: dict) -> tuple[float, bool, int]:
  """
  Decode CLUSTER_SPEED_LIMIT.

  Returns (limit_kmh, school_zone, limit_change).
  SPEED_LIMIT_1 is the primary sign, SPEED_LIMIT_2 the sign of the lane next
  to it and SPEED_LIMIT_3 the value used on motorways; the cluster shows
  SPEED_LIMIT_1 as "the" limit, so that is what is used here.
  """
  if not values:
    return NO_LIMIT, False, LIMIT_CHANGE_NONE

  limit = _sanitize_limit(values.get("SPEED_LIMIT_1", 0.0))
  if limit == NO_LIMIT:
    # Fall back to the secondary sign only when the primary one is blank.
    limit = _sanitize_limit(values.get("SPEED_LIMIT_2", 0.0))

  school_zone = bool(int(values.get("SCHOOL_ZONE", 0)))
  limit_change = LIMIT_CHANGE_NONE
  if bool(int(values.get("ARROW_DOWN", 0))):
    limit_change = LIMIT_CHANGE_DOWN
  elif bool(int(values.get("ARROW_UP", 0))):
    limit_change = LIMIT_CHANGE_UP

  return limit, school_zone, limit_change


def decode_navi_status(values: dict) -> tuple[float, bool, bool]:
  """
  Decode CANFD_NAVI_STATUS_380.

  Returns (limit_kmh, camera_zone, section_zone).
  """
  if not values:
    return NO_LIMIT, False, False

  limit = _sanitize_limit(values.get("SPEED_LIMIT", 0.0))
  camera_zone = bool(int(values.get("CAMERA_STATUS", 0)) & NAVI_CAMERA_ACTIVE_BIT)
  section_zone = bool(int(values.get("SECTION_ALERT", 0)))
  return limit, camera_zone, section_zone


@dataclass(frozen=True)
class SpeedLimitState:
  """What the car currently knows about the posted speed limit."""
  limit: float = NO_LIMIT          # km/h, best knowledge (cluster first, then nav)
  cluster_limit: float = NO_LIMIT  # km/h, from CLUSTER_SPEED_LIMIT
  nav_limit: float = NO_LIMIT      # km/h, from CANFD_NAVI_STATUS_380
  school_zone: bool = False
  camera_zone: bool = False        # speed camera ahead, per the navigation
  section_zone: bool = False       # section (average speed) camera
  limit_change: int = LIMIT_CHANGE_NONE

  @property
  def valid(self) -> bool:
    return self.limit > NO_LIMIT

  @property
  def limit_ms(self) -> float:
    """Posted limit in m/s, 0 when unknown."""
    return self.limit / 3.6


class SpeedLimitTracker:
  """
  Fuses the two messages and holds the last value briefly so a single dropped
  frame does not make the limit flicker to "unknown".
  """

  def __init__(self, cluster_timeout_ns: int = CLUSTER_LIMIT_TIMEOUT_NS,
               navi_timeout_ns: int = NAVI_LIMIT_TIMEOUT_NS):
    self.cluster_timeout_ns = cluster_timeout_ns
    self.navi_timeout_ns = navi_timeout_ns
    self.state = SpeedLimitState()

    self._cluster_limit = NO_LIMIT
    self._cluster_ts = 0
    self._cluster_school = False
    self._cluster_change = LIMIT_CHANGE_NONE

    self._nav_limit = NO_LIMIT
    self._nav_ts = 0
    self._camera_zone = False
    self._section_zone = False

  @staticmethod
  def _fresh(now_ns: int, ts_ns: int, timeout_ns: int) -> bool:
    return ts_ns > 0 and 0 <= now_ns - ts_ns <= timeout_ns

  def update(self, now_ns: int, cluster_values: dict | None, navi_values: dict | None,
             cluster_ts_ns: int = 0, navi_ts_ns: int = 0) -> SpeedLimitState:
    """Update the tracker once per carState frame and return the new state."""
    if cluster_values:
      limit, school_zone, limit_change = decode_cluster_speed_limit(cluster_values)
      if limit > NO_LIMIT:
        self._cluster_limit = limit
        self._cluster_ts = cluster_ts_ns
      self._cluster_school = school_zone
      self._cluster_change = limit_change

    if navi_values:
      limit, camera_zone, section_zone = decode_navi_status(navi_values)
      if limit > NO_LIMIT:
        self._nav_limit = limit
        self._nav_ts = navi_ts_ns
      self._camera_zone = camera_zone
      self._section_zone = section_zone

    cluster_fresh = self._fresh(now_ns, self._cluster_ts, self.cluster_timeout_ns)
    navi_fresh = self._fresh(now_ns, self._nav_ts, self.navi_timeout_ns)

    cluster_limit = self._cluster_limit if cluster_fresh else NO_LIMIT
    nav_limit = self._nav_limit if navi_fresh else NO_LIMIT

    # The cluster value is what the driver sees, so it wins when present.
    limit = cluster_limit if cluster_limit > NO_LIMIT else nav_limit

    self.state = SpeedLimitState(
      limit=limit,
      cluster_limit=cluster_limit,
      nav_limit=nav_limit,
      school_zone=bool(self._cluster_school) if cluster_fresh else False,
      camera_zone=bool(self._camera_zone) if navi_fresh else False,
      section_zone=bool(self._section_zone) if navi_fresh else False,
      limit_change=self._cluster_change if cluster_fresh else LIMIT_CHANGE_NONE,
    )
    return self.state

  def clone(self) -> "SpeedLimitTracker":
    other = SpeedLimitTracker(self.cluster_timeout_ns, self.navi_timeout_ns)
    other.state = replace(self.state)
    other._cluster_limit = self._cluster_limit
    other._cluster_ts = self._cluster_ts
    other._cluster_school = self._cluster_school
    other._cluster_change = self._cluster_change
    other._nav_limit = self._nav_limit
    other._nav_ts = self._nav_ts
    other._camera_zone = self._camera_zone
    other._section_zone = self._section_zone
    return other


class SpeedLimitCarState:
  """
  Mixin for the Hyundai CarState.

  Keeps `speed_limit_state` on the CarState object so other openpilot pieces
  (and the NDA controller) can read the recognised limit without passing a new
  CAN message or a new cereal field around.
  """

  def __init__(self):
    self.speed_limit_tracker = SpeedLimitTracker()
    self.speed_limit_state = SpeedLimitState()

  def update_speed_limit_canfd(self, now_ns: int, can_parsers) -> None:
    from opendbc.car import Bus

    cp_cam = can_parsers.get(Bus.cam)
    cp_alt = can_parsers.get(Bus.alt)

    cluster_values = None
    cluster_ts_ns = 0
    if cp_cam is not None and CLUSTER_SPEED_LIMIT_MSG in cp_cam.vl:
      cluster_values = cp_cam.vl[CLUSTER_SPEED_LIMIT_MSG]
      cluster_ts_ns = self._msg_ts_ns(cp_cam, CLUSTER_SPEED_LIMIT_MSG, "SPEED_LIMIT_1")

    navi_values = None
    navi_ts_ns = 0
    if cp_alt is not None and NAVI_STATUS_MSG in cp_alt.vl:
      navi_values = cp_alt.vl[NAVI_STATUS_MSG]
      navi_ts_ns = self._msg_ts_ns(cp_alt, NAVI_STATUS_MSG, "SPEED_LIMIT")

    self.speed_limit_state = self.speed_limit_tracker.update(now_ns, cluster_values, navi_values,
                                                             cluster_ts_ns, navi_ts_ns)

  @staticmethod
  def _msg_ts_ns(parser, msg: str, signal: str) -> int:
    try:
      return int(parser.ts_nanos.get(msg, {}).get(signal, 0))
    except (AttributeError, TypeError):
      return 0
