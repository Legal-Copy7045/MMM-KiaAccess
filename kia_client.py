#!/usr/bin/env python3
"""Shared Kia/Hyundai client used by the MagicMirror bridge and (vendored) by
the Home Assistant integration.

Wraps hyundai_kia_connect_api.VehicleManager with:
  * region / brand name -> int maps
  * token.json load + save (preserving the original enrolment timestamp)
  * connect()  -> an authenticated VehicleManager (raises OtpRequired if not enrolled)
  * fetch(job) -> {"ok": True, "vehicles": [...], "meta": {...}}  (read path)
  * run_command(job) -> {"ok": True, "command": "...", ...}       (control path)

The control commands are described by core/commands.json so the HA integration,
the Lovelace card and this module all agree on names and arguments.
"""

import dataclasses
import datetime
import enum
import hashlib
import hmac
import json
import logging
import math
import os
import re
import stat
import threading
import time
import traceback
import urllib.parse

_LOGGER = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))
# Pre-v2.63 default: a single shared token.json for every account. Two
# MagicMirror module instances (or module blocks) configured with DIFFERENT
# Kia accounts both fell back to this same file -- each one's token refresh
# silently overwrote the other's, so whichever account polled last would
# leave the OTHER account authenticating with the wrong (or freshly revoked)
# token on its next cycle. See account_token_file() / DEFAULT_TOKEN_FILE's
# remaining role as a one-time migration source, below.
DEFAULT_TOKEN_FILE = os.path.join(_HERE, "token.json")


def _account_hash(region, brand, username) -> str:
    """sha256(REGION|BRAND|username), truncated -- same non-cryptographic
    identity-hashing idea node_helper.js's _idHash() uses for cache files
    (there's no Node/Python code-sharing path for this one, so it's a
    separate implementation of the same idea). Token identity is scoped to
    the ACCOUNT (region+brand+username), not a specific vehicle -- one Kia
    login's token is shared across every vehicle on that account."""
    raw = f"{str(region).upper()}|{str(brand).upper()}|{str(username).strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _job_account_hash(job) -> str:
    return _account_hash(
        job.get("region", "USA"), job.get("brand", "KIA"), job.get("username", "")
    )


# MagicMirror serves its modules folder over HTTP to anything allowed to open
# the mirror page. Private files (the token, the sign-in state) therefore live
# in a dot-folder, which its static file server refuses to serve. Files from
# before 2.128.2 are moved in on first use.
def _private_dir() -> str:
    return os.path.join(_HERE, ".data")


def _private_file(name) -> str:
    private_dir = _private_dir()
    os.makedirs(private_dir, mode=0o700, exist_ok=True)
    try:
        os.chmod(private_dir, stat.S_IRWXU)
    except OSError:
        pass
    path = os.path.join(private_dir, name)
    old = os.path.join(_HERE, name)
    if not os.path.exists(path) and os.path.exists(old):
        try:
            os.replace(old, path)
        except OSError as exc:
            _LOGGER.warning("Kia Access: could not move %s into %s: %s", name, private_dir, exc)
            return old
    return path


def account_token_file(job) -> str:
    """The token file THIS job's account owns -- distinct per (region, brand,
    username), so two differently-configured accounts never share one file."""
    return _private_file(f"token-{_job_account_hash(job)}.json")


# Where the per-account auth state goes. None: next to this file (the
# MagicMirror module folder, git-ignored). Home Assistant sets its own
# .storage folder (set_state_dir()), so nothing is written into the
# HACS-managed integration folder.
STATE_DIR = None


def set_state_dir(path) -> None:
    global STATE_DIR
    STATE_DIR = path


def _auth_state_file(job) -> str:
    """Per-account, keyed by the same account hash as the token file."""
    if STATE_DIR:
        return os.path.join(STATE_DIR, f"kia_access.authstate-{_job_account_hash(job)}.json")
    return _private_file(f"authstate-{_job_account_hash(job)}.json")


# A live token that fails to re-auth means Kia is rejecting THIS account's
# login, not "the network blipped" -- retrying it on the normal poll/retry
# schedule just repeats the same failing login call over and over, which is
# exactly the kind of pattern that gets an account rate-limited or locked
# out (a real incident: repeated failed re-logins during a setup retry loop
# preceded a user's Kia Connect account getting locked). AUTH_FAILURE_
# THRESHOLD consecutive failures within AUTH_FAILURE_WINDOW_SEC trips a
# cooldown -- connect() then refuses to even attempt check_and_refresh_
# token() again until it expires, so a broken login stops generating any
# further traffic to Kia at all instead of merely slowing down.
AUTH_FAILURE_THRESHOLD = 3
# longer than any polling interval: with a shorter window, the default 30-minute
# polls never counted as "in a row" and the pause never started
AUTH_FAILURE_WINDOW_SEC = 24 * 3600
AUTH_COOLDOWN_BASE_MIN = 30
AUTH_COOLDOWN_MAX_MIN = 240  # 4h ceiling -- still eventually retries on its own


def _load_auth_state(path) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        return state if isinstance(state, dict) else {}
    except Exception:
        return {}


def _save_auth_state(path, state) -> None:
    try:
        # owner-only, like the token file: it holds the attempt fingerprint
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        try:
            os.chmod(path, 0o600)  # a file an older version created 0644
        except OSError:
            pass
    except OSError:
        pass


_LIBRARY_VERSION = None


def _library_version() -> str:
    """The installed hyundai_kia_connect_api version ("" if unknown)."""
    global _LIBRARY_VERSION
    if _LIBRARY_VERSION is None:
        try:
            from importlib.metadata import version
            _LIBRARY_VERSION = version("hyundai_kia_connect_api")
        except Exception:  # noqa: BLE001
            _LIBRARY_VERSION = ""
    return _LIBRARY_VERSION


# PBKDF2 work factor for the attempt fingerprint below. It's checked at
# most once per poll, and only while failed logins are on record.
_ATTEMPT_KDF_ITERATIONS = 200_000


def _attempt_key(job, salt: str) -> str:
    """Fingerprint of what a login attempt is made WITH: the password, PIN
    and library version. The cooldown is about not repeating the SAME
    failing login; a corrected password or an updated library is a new
    attempt and must not wait out a cooldown the old one earned (issue #2:
    a library update that fixed the login still sat behind 30+ minutes of
    "cooling down").

    It's written to the auth state file, so it's a salted, deliberately slow
    password hash (PBKDF2-HMAC-SHA256, random per-file salt), not a plain
    digest: the file can't be used to test password guesses quickly."""
    raw = "|".join([str(job.get("password") or ""), str(job.get("pin") or ""), _library_version()])
    return hashlib.pbkdf2_hmac(
        "sha256", raw.encode("utf-8"), bytes.fromhex(salt), _ATTEMPT_KDF_ITERATIONS
    ).hex()


def _state_for_attempt(path, job) -> dict:
    """The auth state for this account -- cleared (and the file reset) when
    it was recorded for a different password / PIN / library version, or by
    an older version that stored an unsalted fingerprint."""
    state = _load_auth_state(path)
    key = state.get("attemptKey") if state else None
    if key is not None:
        salt = state.get("attemptSalt")
        try:
            same = bool(salt) and hmac.compare_digest(str(key), _attempt_key(job, str(salt)))
        except ValueError:  # a salt that isn't hex
            same = False
        if not same:
            _save_auth_state(path, {})
            return {}
    return state


# EU sign-in fingerprint gate rejections (header missing / bad signature /
# timestamp out of window): the library's app signature is out of date
_FINGERPRINT_CODES = ("9035", "9036", "9037")
_FINGERPRINT_HINT = (
    " Codes 9035-9037 mean Kia / Hyundai's European sign-in rejected the "
    "app signature: update hyundai_kia_connect_api -- in Home Assistant "
    "update Kia Access in HACS; in MagicMirror run `git pull && npm install` "
    "in the module folder -- then restart."
)


def _cooldown_remaining_sec(state, now=None) -> float:
    """0 if not currently in a cooldown window, else seconds left in it."""
    now = time.time() if now is None else now
    until = state.get("cooldownUntil")
    if until is None:
        return 0.0
    return max(0.0, until - now)


def _record_auth_failure(state, now=None) -> dict:
    """New state after one more consecutive auth failure. Escalates into
    (and lengthens) a cooldown once AUTH_FAILURE_THRESHOLD is reached
    within the window; resets the count outside the window (an isolated
    failure weeks apart from the next isn't "repeated")."""
    now = time.time() if now is None else now
    last = state.get("lastFailureAt")
    count = state.get("consecutiveFailures", 0)
    if last is None or (now - last) > AUTH_FAILURE_WINDOW_SEC:
        count = 0
    count += 1
    new_state = dict(state)
    new_state["consecutiveFailures"] = count
    new_state["lastFailureAt"] = now
    if count >= AUTH_FAILURE_THRESHOLD:
        prior = state.get("cooldownsTriggered", 0)
        minutes = min(AUTH_COOLDOWN_BASE_MIN * (2 ** prior), AUTH_COOLDOWN_MAX_MIN)
        new_state["cooldownUntil"] = now + minutes * 60
        new_state["cooldownsTriggered"] = prior + 1
        new_state["consecutiveFailures"] = 0  # this window's count is spent
    return new_state


def _migrate_legacy_token(token_file, account_hash) -> None:
    """One-time migration off the old shared token.json, mirroring
    node_helper.js's migrateLegacyCache(): adopt (rename) the legacy file
    ONLY if it's never been tagged with an account's identity (a fresh
    upgrade from a pre-v2.63, single-account-only install) -- a legacy file
    already tagged for a DIFFERENT account must never be adopted here, or a
    second account set up after the first already migrated would silently
    steal the first account's still-in-use token."""
    # node_helper.js moves an old token.json into the private folder at start
    legacy = next((p for p in (DEFAULT_TOKEN_FILE, os.path.join(_private_dir(), "token.json"))
                   if os.path.exists(p)), None)
    if legacy is None or os.path.exists(token_file):
        return
    try:
        with open(legacy, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:
        return  # unreadable/corrupt -- not a safe migration candidate
    if not (isinstance(raw, dict) and not raw.get("_kiaAccessAccountHash")):
        return  # already tagged (for this or another account) -- never adopt
    try:
        os.rename(legacy, token_file)
    except OSError:
        pass
# repo layout: <root>/core/commands.json ; HA vendored copy: alongside this file
COMMANDS_FILE = next(
    (p for p in (
        os.path.join(_HERE, "core", "commands.json"),
        os.path.join(_HERE, "commands.json"),
    ) if os.path.exists(p)),
    os.path.join(_HERE, "core", "commands.json"),
)

ENROLL_HINT = (
    "OTP enrollment required. Run once on the mirror: "
    "echo '<same JSON>' | venv/bin/python3 enroll.py  (see README)"
)

REGION_INT = {
    "EU": 1, "EUROPE": 1,
    "CA": 2, "CANADA": 2,
    "US": 3, "USA": 3,
    "CN": 4, "CHINA": 4,
    "AU": 5, "AUSTRALIA": 5,
    # must match hyundai_kia_connect_api.const.REGIONS -- 6 India, 7 New
    # Zealand, 8 Brazil (9 is Europe CCI, which this project doesn't offer).
    # These were once off by one, sending India accounts to the NZ API, NZ
    # to Brazil's and Brazil to Europe CCI's; test/region_map_test.py pins
    # them to the installed library now.
    "IN": 6, "INDIA": 6,
    "NZ": 7,
    "BR": 8, "BRAZIL": 8,
    # Europe's newer CCI / GSPA platform (the Kia / Hyundai / Genesis
    # OneApp sign-in; kia_uvo calls it "Europe (Beta)"). Genesis since
    # hyundai_kia_connect_api 4.48.
    "EU-CCI": 9, "EU_CCI": 9, "EUCCI": 9,
}
BRAND_INT = {"KIA": 1, "HYUNDAI": 2, "GENESIS": 3}


def command_allowed(spec, region):
    """A commands.json entry with a `regions` list runs only for those
    regions (aliases like "Europe" count, via REGION_INT). The one check
    shared by run_command() and the HA buttons."""
    regions = spec.get("regions")
    if not regions:
        return True
    want = REGION_INT.get(str(region or "USA").strip().upper())
    return want is not None and want in {REGION_INT.get(str(r).upper()) for r in regions}


class OtpRequired(Exception):
    """The saved token is missing/expired and interactive OTP enrollment is needed."""


class ClientError(Exception):
    """Any other failure worth reporting to the caller verbatim."""


class CommandUnconfirmed(ClientError):
    """A control command's HTTP request timed out (or the car itself never
    answered) -- Kia's own protocol gives no ID-less way to ask afterward
    "did anything get queued for this vehicle?", so whether the command
    actually landed is genuinely unknown, not "failed". A subclass of
    ClientError so existing `except ClientError` callers keep working
    unchanged; callers that care about the distinction can catch this
    specifically to avoid treating a blind retry as safe."""


# ---------------------------------------------------------------------------
# JSON helpers (shared with the bridge's vehicle dump)
# ---------------------------------------------------------------------------
def error_text(exc, job=None) -> str:
    """An exception as text that is safe to log or show: a failed request
    names its whole URL, and the address lookup's query string holds the
    car's coordinates, while some Kia / Hyundai URLs hold the login email."""
    text = str(exc) if isinstance(exc, ClientError) else f"{type(exc).__name__}: {exc}"
    text = re.sub(r"((?:https?://|url: ?/)[^\s?'\")]*)\?[^\s'\")]*", r"\1?...", text)
    user = str((job or {}).get("username") or "").strip()
    if len(user) > 3:
        for form in {user, urllib.parse.quote(user), urllib.parse.quote_plus(user)}:
            text = re.sub(re.escape(form), "(account)", text, flags=re.IGNORECASE)
    return text


def jsonable(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None  # NaN / infinity: not valid JSON, and no reading
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, datetime.timezone):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    # hyundai_kia_connect_api sets several Vehicle fields (engine_type, most
    # notably) to a plain `Enum` member, not the `.value` string the field's
    # own type annotation claims -- Python's plain Enum.__str__ renders as
    # "ENGINE_TYPES.EV", not "EV", so falling through to the generic
    # str(value) below would silently serialize engine_type as the literal,
    # useless string "ENGINE_TYPES.EV" instead of "EV". Every consumer
    # matching on this field (e.g. a car-diagram powertrain picker mapping
    # "ICE"/"PHEV"/"HEV"/"EV" to gas/hybrid/ev) would then just never match
    # anything and silently fall back to its default.
    if isinstance(value, enum.Enum):
        return jsonable(value.value)
    # library dataclasses (month_trip_info, day_trip_info, ...) as plain
    # dicts, not their repr() -- "DailyDrivingStats(date=datetime..." strings
    # used to leak into the payload, MQTT and the MM table
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return jsonable(dataclasses.asdict(value))
    return str(value)


# the newest records kept per fetch -- EU sends ~30 days, CA / US Hyundai a
# trip list; analytics' own merged log holds the longer history
_ENERGY_LOG_MAX = 120


def _energy_log(vehicle, imperial):
    """vehicle.daily_stats (DailyDrivingStats: Wh, distance in its own unit)
    -> [{at, date, kwh, drivingKwh, climateKwh, electronicsKwh,
    batteryCareKwh, regenKwh, distanceKm}], oldest first. [] when the
    region doesn't report it (Kia USA)."""
    rows = []
    for d in getattr(vehicle, "daily_stats", None) or []:
        when = getattr(d, "date", None)
        if not isinstance(when, datetime.datetime):
            continue

        def kwh(attr):
            v = getattr(d, attr, None)
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
                return None
            return round(v / 1000.0, 3)

        dist = getattr(d, "distance", None)
        if isinstance(dist, (int, float)) and not isinstance(dist, bool) and math.isfinite(dist):
            unit = str(getattr(d, "distance_unit", None) or "").strip().upper()
            if unit in ("MI", "MILES", "MILE") or (not unit and imperial):
                dist = dist * 1.609344
            dist = round(dist, 2)
        else:
            dist = None
        rows.append({
            "at": when.replace(microsecond=0).isoformat(),
            "date": when.date().isoformat(),
            "kwh": kwh("total_consumed"),
            "drivingKwh": kwh("engine_consumption"),
            "climateKwh": kwh("climate_consumption"),
            "electronicsKwh": kwh("onboard_electronics_consumption"),
            "batteryCareKwh": kwh("battery_care_consumption"),
            "regenKwh": kwh("regenerated_energy"),
            "distanceKm": dist,
        })
    rows.sort(key=lambda r: r["at"])
    return rows[-_ENERGY_LOG_MAX:]


def _flatten_scalar_seq(val):
    if isinstance(val, (list, tuple)):
        parts = [str(x.value if isinstance(x, enum.Enum) else x)
                 for x in val if x is not None and x != ""]
        return ", ".join(parts) if parts else None
    return val


# Regions whose Kia API reports distances in miles and temperatures in °F.
# Used only when a poll's payload leaves the unit out (see dump_vehicle()).
_IMPERIAL_REGIONS = {"USA", "US"}


# hyundai_kia_connect_api 4.48 moved these flat flags into vehicle.supports
# (a VehicleSupports dataclass); the old names remain as properties that
# raise a DeprecationWarning on every read. dump_vehicle() skips them in its
# generic copy and rebuilds the same keys from vehicle.supports, so every
# consumer (commands.json `capability`, the card, MQTT) keeps reading
# supports_valet_mode etc. unchanged.
_SUPPORTS_ALIASES = {
    "supports_window_control": "window_control",
    "supports_valet_mode": "valet_mode",
    "supports_svm": "svm",
}


def dump_vehicle(vehicle, region=None):
    """Every readable public attribute + property off the Vehicle object.

    `region` (the job's region string) only matters when a reading arrives
    without its unit -- see the normalisation block below.
    """
    out = {}
    supports = getattr(vehicle, "supports", None)
    for attr in dir(vehicle):
        if attr.startswith("_"):
            continue
        if supports is not None and attr in _SUPPORTS_ALIASES:
            out[attr] = getattr(supports, _SUPPORTS_ALIASES[attr], None)
            continue
        try:
            val = getattr(vehicle, attr)
        except Exception:
            continue
        if callable(val):
            continue
        if isinstance(val, (list, tuple)) and all(
            not isinstance(x, (list, tuple, dict)) for x in val
        ):
            val = _flatten_scalar_seq(val)
        try:
            out[attr] = jsonable(val)
        except Exception:
            out[attr] = repr(val)
    try:
        out["data"] = jsonable(getattr(vehicle, "data", {}) or {})
    except Exception:
        pass

    # The library pairs each temperature / distance with the account's local
    # unit (°F + miles for USA; Canada is metric) but stores the raw value — while every
    # downstream formatter (state.js, visuals.js, the HA sensors' device classes)
    # assumes °C / km. Normalise here, the one place both surfaces share.
    #
    # The library takes the range units from a code in each payload and, when
    # that code is missing, sets the value but leaves the unit None. We build
    # a fresh VehicleManager every poll, so there's no earlier unit to fall
    # back on either -- a USA range in miles would pass through as "km",
    # about 38% low, into every stat, trip and alert. A missing unit
    # therefore means the region's own unit.
    imperial = str(region or "").strip().upper() in _IMPERIAL_REGIONS
    _F = ("F", "°F", "FAHRENHEIT")
    _MI = ("MI", "MILES", "MILE")

    def _unit(base, imperial_unit):
        unit = getattr(vehicle, "_" + base + "_unit", None)
        if (unit is None or str(unit).strip() == "") and imperial:
            return imperial_unit
        return str(unit).strip().upper()

    for base in ("air_temperature", "outside_temperature",
                 "ev_battery_temperature_min", "ev_battery_temperature_max"):
        val = out.get(base)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and \
                _unit(base, "F") in _F:
            out[base] = round((val - 32) * 5.0 / 9.0, 1)
    for base in (
        "odometer", "ev_driving_range", "total_driving_range",
        "fuel_driving_range", "next_service_distance", "last_service_distance",
        "ev_target_range_charge_AC", "ev_target_range_charge_DC",
    ):
        val = out.get(base)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and \
                _unit(base, "MI") in _MI:
            out[base] = round(val * 1.609344, 1)
            if base + "_unit" in out:
                out[base + "_unit"] = "km"

    # Tyre pressures come in the car's own display unit (psi / kPa / bar,
    # user-selectable on the car) -- normalise to kPa so the HA sensors can
    # carry one fixed unit and let HA convert for display.
    _TO_KPA = {"PSI": 6.894757, "KPA": 1.0, "BAR": 100.0}
    for pos in ("front_left", "front_right", "rear_left", "rear_right"):
        base = "tire_pressure_" + pos
        val = out.get(base)
        unit = str(out.get(base + "_unit") or "").strip().upper()
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if unit in _TO_KPA:
                out[base] = round(val * _TO_KPA[unit], 1)
                out[base + "_unit"] = "kPa"
            else:
                # no unit = can't tell psi from kPa -- better no reading
                out[base] = None

    # The car's own energy log (EU-style regions, Canada, US Hyundai): one
    # record per day (EU) or per trip (CA / US Hyundai), in kWh and km.
    # Replaces whatever the generic copy above made of the library's list.
    out["daily_stats"] = _energy_log(vehicle, imperial)

    # charging-connector lock (EU CCS2): the enum's name, not its number
    lock_state = getattr(vehicle, "ev_connector_lock_state", None)
    out["ev_connector_lock_state"] = (
        lock_state.name.lower() if isinstance(lock_state, enum.Enum) else None
    )

    # EU-CCI charge-complete alarm: the library reports four preset flags
    # (exactly one set, like a radio button); expose the active one
    for flag, label in (("ev_charge_complete_alarm_before_10min", "10 min before"),
                        ("ev_charge_complete_alarm_before_20min", "20 min before"),
                        ("ev_charge_complete_alarm_before_30min", "30 min before"),
                        ("ev_charge_complete_alarm_off", "off")):
        if out.get(flag) is True:
            out["ev_charge_complete_alarm"] = label
            break
    else:
        out["ev_charge_complete_alarm"] = None

    # Domain-range guard: NaN/Infinity/coordinate-range hardening already
    # exists throughout the HA coordinator (_haversine_km, _zone_radius_m,
    # _valid_ll) for GPS specifically -- this is the equivalent for the
    # vehicle's own percentage/range readings, at the one place both MM and
    # HA share (dump_vehicle() is this shared function's whole job). A
    # structurally-valid-looking but semantically impossible reading (Kia's
    # API has been seen, rarely, to report a battery percentage outside
    # 0-100 mid-sync) becomes None ("no data this poll") rather than a fake
    # but plausible-looking number -- clamping to a boundary instead could
    # read as a genuine "fully charged"/"empty" and trigger a false alert,
    # where None just means the next poll's real value is awaited, the same
    # as any other momentarily-missing field.
    for key in ("ev_battery_percentage", "ev_battery_soh_percentage",
                "car_battery_percentage", "fuel_level"):
        val = out.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if not math.isfinite(val) or val < 0 or val > 100:
                out[key] = None
    for key in ("odometer", "ev_driving_range", "total_driving_range",
                "fuel_driving_range"):
        val = out.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if not math.isfinite(val) or val < 0:
                out[key] = None

    return out


_COMMANDS_CACHE = None


def load_commands():
    """The command catalogue, read from disk once -- it ships with the code
    and can't change while it runs (run_command() used to re-read and
    re-parse it, blocking file I/O on HA's executor, on every command)."""
    global _COMMANDS_CACHE
    if _COMMANDS_CACHE is None:
        with open(COMMANDS_FILE, encoding="utf-8") as fh:
            _COMMANDS_CACHE = json.load(fh).get("commands", [])
    return _COMMANDS_CACHE


# ---------------------------------------------------------------------------
# token.json
# ---------------------------------------------------------------------------
def _load_token(token_file, Token, token_dict=None):
    """Prefer an inline token dict (HA config entry); fall back to token.json."""
    raw = None
    if isinstance(token_dict, dict) and token_dict:
        raw = token_dict
    elif token_file and os.path.exists(token_file):
        try:
            with open(token_file, encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception:
            raw = None
    if not raw:
        return None, None
    try:
        return Token.from_dict(raw), raw.get("enrolled_at")
    except Exception:
        return None, None


def token_dict(vm, enrolled_at=None):
    """Serialise vm.token for storage, keeping the original enrolment time."""
    if vm.token is None:
        return None
    tok = vm.token.to_dict()
    tok["enrolled_at"] = enrolled_at or datetime.datetime.now(
        datetime.timezone.utc
    ).isoformat()
    return tok


def login_tag(job, salt=None) -> dict:
    """Which password and PIN a saved token belongs to: a salted, slow hash,
    like the attempt fingerprint. A valid saved token answers whatever password
    the job carries, so this is what tells MagicMirror's helper that a fetch
    came with the account's own credentials."""
    salt = salt or os.urandom(16).hex()
    raw = json.dumps([str(job.get("password") or ""), str(job.get("pin") or "")])
    return {"salt": salt, "hash": hashlib.pbkdf2_hmac(
        "sha256", raw.encode("utf-8"), bytes.fromhex(salt), _ATTEMPT_KDF_ITERATIONS).hex()}


def _login_check(token_file, job):
    """(does the job's login match the saved token's, the tag to keep). A token
    from before the tag existed counts as this job's, once."""
    try:
        with open(token_file, encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:  # noqa: BLE001 -- no saved token: the sign-in proves it
        return True, None
    tag = raw.get("_kiaAccessLogin") if isinstance(raw, dict) else None
    try:
        if isinstance(tag, dict):
            return hmac.compare_digest(str(tag["hash"]), login_tag(job, str(tag["salt"]))["hash"]), tag
    except (KeyError, ValueError):
        pass
    return True, None


def _watch_login(vm, job) -> list:
    """Collects one item when the library signs in with the job's own password."""
    seen: list = []
    api = getattr(vm, "api", None)
    login = getattr(api, "login", None)
    if callable(login):
        def watched(*args, **kwargs):
            result = login(*args, **kwargs)
            if job.get("password") and job["password"] in (*args, *kwargs.values()):
                seen.append(True)
            return result
        api.login = watched
    return seen


def _save_token(token_file, vm, enrolled_at, account_hash=None, login=None):
    if vm.token is None:
        return
    # Write-then-rename (same pattern node_helper.js's persist() uses for the
    # vehicle cache): a catastrophic interruption -- power loss, the process
    # killed -- mid-write used to be able to leave token_file itself
    # truncated/corrupt, since the write truncated it in place. Writing to a
    # sibling .tmp file first and only replacing the real file with an
    # atomic os.replace() means the real file is always either the old
    # complete token or the new complete one, never a partial write.
    # A per-process name, so two bridges for the same account (two module
    # blocks, one per car) can't truncate or rename each other's file.
    tmp = f"{token_file}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    try:
        tok = vm.token.to_dict()
        tok["enrolled_at"] = enrolled_at or datetime.datetime.now(
            datetime.timezone.utc
        ).isoformat()
        # Identity tag -- see _migrate_legacy_token()'s comment for why this
        # exists: it's what stops a SECOND account's setup from ever being
        # able to adopt an already-tagged file belonging to a DIFFERENT
        # account during the legacy-token.json migration.
        if account_hash:
            tok["_kiaAccessAccountHash"] = account_hash
        if login:
            tok["_kiaAccessLogin"] = login
        # Create already owner-only rather than open()-then-chmod(): the
        # latter briefly leaves the refresh token world/group-readable
        # (whatever the umask allows) between the write and the chmod call --
        # a real window on every token rotation, not just at enrollment.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(tok, fh, indent=2, default=str)
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp, token_file)  # atomic on both POSIX and Windows
    except Exception as exc:  # noqa: BLE001
        # non-fatal (the caller already has a good fetch to hand back this
        # cycle) but must NOT be silent -- a failed rotation here means the
        # next run authenticates with a stale token and fails for a reason
        # that's invisible without this line.
        _LOGGER.warning("Kia Access: could not persist rotated token to %s: %s",
                         token_file, exc)
        try:
            os.unlink(tmp)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# connect
# ---------------------------------------------------------------------------
# --- the library's log lines hold nothing private ---------------------------
_PRIVATE_KEYS = (
    "lat|lon|lng|latitude|longitude|vin|vin_?key|vehicle_?id|vehicle_?identifier|vehicle_?key|ccid|regid|registration_?id|sid|"
    "session_?id|\\w*token|\\w*cookie|set-cookie|authorization|password|pin|pauth|otp|"
    "otpkey|xid|email|e_?mail|phone|user_?id|user_?name|login_?id|first_?name|last_?name|nick_?name|address|"
    "(?:ccsp-)?device[_-]?id")
_PRIVATE_RES = [
    # "lat": 12.3 / 'vin': 'X' (JSON or a Python dict in a log line, escaped or not)
    (re.compile(r"""(\\?["'](?:%s)\\?["']\s*:\s*)(\\?"[^"]*"|\\?'[^']*'|[^\s,}\]"'{\[]+)""" % _PRIVATE_KEYS, re.I),
     r"\1**"),
    (re.compile(r"(\b\w*(?:token|password|cookie|sid)=)[^\s&;,'\")]+", re.I), r"\1**"),
    (re.compile(r"(session id\s+)\S+", re.I), r"\1**"),
    (re.compile(r"(Bearer\s+)[\w.~+/=-]+", re.I), r"\1**"),
    (re.compile(r"(/vehicles?/)[^/\s?'\"]{8,}", re.I), r"\1**"),
    (re.compile(r"[\w.+-]+(?:@|%40)[\w-]+(?:\.[\w-]+)+"), "**"),
    (re.compile(r"\b(?=[A-HJ-NPR-Z0-9]*\d)(?=[A-HJ-NPR-Z0-9]*[A-HJ-NPR-Z])[A-HJ-NPR-Z0-9]{17}\b"), "**"),
]


def scrub(text) -> str:
    """``text`` without sign-in details, positions, VINs or email addresses."""
    text = str(text)
    for pattern, new in _PRIVATE_RES:
        text = pattern.sub(new, text)
    return text


class _LibraryLogFilter(logging.Filter):
    """The Kia/Hyundai library logs whole responses: at debug level everywhere,
    and at ERROR for India (the car's position on every update)."""

    def filter(self, record):
        try:
            record.msg, record.args = scrub(record.getMessage()), ()
            if record.exc_info:  # the handler would print the exception's own text
                record.exc_text = scrub("".join(traceback.format_exception(*record.exc_info)).rstrip())
                record.exc_info = None
            if record.stack_info:
                record.stack_info = scrub(record.stack_info)
        except Exception:  # noqa: BLE001
            record.msg, record.args = "(message left out: it could not be checked)", ()
            record.exc_info = record.exc_text = record.stack_info = None
        return True


_LIBRARY_LOG_FILTER = _LibraryLogFilter()


def _filter_library_logs() -> None:
    """A filter on a parent logger isn't applied to its children, so each of
    the library's module loggers gets it (again after a lazy import)."""
    for name in list(logging.root.manager.loggerDict):
        if name.split(".")[0] == "hyundai_kia_connect_api":
            logging.getLogger(name).addFilter(_LIBRARY_LOG_FILTER)


def _region_brand(job):
    region = REGION_INT.get(str(job.get("region", "USA")).upper())
    brand = BRAND_INT.get(str(job.get("brand", "KIA")).upper())
    if region is None:
        raise ClientError(f"unknown region {job.get('region')!r}")
    if brand is None:
        raise ClientError(f"unknown brand {job.get('brand')!r}")
    return region, brand


# Regions whose vehicle profile a command uses: the shared EU-style API (which
# side the driver sits on, which seats remote climate can heat). Canada's
# profile only says whether the car has surround view, which Kia Access
# doesn't use. Europe CCI's registers one more device with Kia on every read
# and refuses commands from flags worked out for the app, so neither is read.
_PROFILE_REGIONS = {1, 4, 5, 6, 7}


def _skip_profile_read(vm):
    """Stop the library reading every car's profile on this manager.

    hyundai_kia_connect_api >= 5.6 reads it in initialize_vehicles(), meant
    to run once per start. Kia Access builds a new manager for each poll, so
    it would be one to three extra requests per car per poll against the
    account's daily limit, for values a poll doesn't need: without them the
    library keeps its own defaults, as before 5.6."""
    api = getattr(vm, "api", None)
    if hasattr(api, "update_vehicle_profile"):
        api.update_vehicle_profile = lambda token, vehicle: None


def _soft_geocoding(vm):
    """A failed address lookup (OpenStreetMap down, no connection) leaves the
    address out instead of failing the whole fetch."""
    api = getattr(vm, "api", None)
    lookup = getattr(api, "update_geocoded_location", None)
    if lookup is None:
        return

    def update_geocoded_location(*args, **kwargs):
        try:
            lookup(*args, **kwargs)
        except Exception:  # noqa: BLE001 -- its text holds the car's position
            pass

    api.update_geocoded_location = update_geocoded_location


def make_manager(job, saved_token=None):
    """Build a VehicleManager without logging in (used by the HA OTP flow)."""
    try:
        from hyundai_kia_connect_api import VehicleManager
        _filter_library_logs()
    except Exception as exc:
        raise ClientError(
            "hyundai_kia_connect_api is not installed."
        ) from exc
    region, brand = _region_brand(job)
    geocode = bool(job.get("geocode", False))
    vm = VehicleManager(
        region=region,
        brand=brand,
        username=job["username"],
        password=job["password"],
        pin=str(job.get("pin", "")),
        token=saved_token,
        geocode_api_enable=geocode,
        geocode_api_use_email=False,
    )
    _skip_profile_read(vm)
    _soft_geocoding(vm)
    return vm


def _note_auth_failure(job, exc):
    """Record one more authentication failure for this account. Returns the
    "cooling down" ClientError to raise once the breaker has tripped, else
    None (a sub-threshold failure -- the caller re-raises the original)."""
    path = _auth_state_file(job)
    new_state = _record_auth_failure(_state_for_attempt(path, job))
    salt = new_state.get("attemptSalt") or os.urandom(16).hex()
    new_state["attemptSalt"] = salt
    new_state["attemptKey"] = _attempt_key(job, salt)
    _save_auth_state(path, new_state)
    # remaining > 0, not merely "cooldownUntil is set": a cooldown that has
    # already EXPIRED leaves its old cooldownUntil in the state file, and
    # the first sub-threshold failure after it would otherwise be mistaken
    # for a fresh cooldown ("cooling down for ~-29 min").
    remaining = _cooldown_remaining_sec(new_state)
    if remaining <= 0:
        return None
    mins = int(remaining // 60) + 1
    hint = _FINGERPRINT_HINT if any(c in str(exc) for c in _FINGERPRINT_CODES) else ""
    return ClientError(
        f"authentication failed {AUTH_FAILURE_THRESHOLD} times in a "
        f"row ({exc}) -- cooling down for ~{mins} min instead of "
        "continuing to retry, to avoid making a likely account "
        "lockout worse. This will clear and retry normally on its own, "
        "or straight away once the password or library changes." + hint
    )


def _refresh_cached_state(vm, job):
    """Read Kia's cached state for the job's vehicle(s) -- all of them for an
    allVehicles / no-VIN job, just the one for a VIN job -- behind the same
    auth-failure circuit breaker connect() applies to check_and_refresh_token().

    Per vehicle, not vm.update_all_vehicles_with_cached_state(): that one
    stops at the first vehicle that raises, so one car the backend no longer
    serves (sold but still on the account, resCode 5031) used to fail the
    fetch for every car on it. Now a vehicle-scoped failure (APIError, or an
    AuthenticationError on that car's own call) is returned for just that
    vehicle -- {vehicle key: message} -- and only raised when EVERY targeted
    vehicle failed, which is the old behaviour for a single-car account. A
    rate limit stays account-wide and raises at once.

    The update call is where hyundai_kia_connect_api's _retry_on_auth_error
    wrapper re-logs-in when the server rejects a session -- and it turns ANY
    failure of that re-login (including an outright crash, e.g. upstream
    issue Hyundai-Kia-Connect/hyundai_kia_connect_api#1313) into
    AuthenticationError("Re-login failed: ..."). connect() had already
    succeeded by then, so that failure used to bypass the breaker entirely:
    every poll re-tried the failing login on the normal schedule, the exact
    pattern that gets an account rate-limited or locked out. Only
    AuthenticationError counts -- a timeout or bad payload is not a rejected
    login. An OTP-required response is not a rejection either: it maps to
    OtpRequired exactly as in connect(). Success clears the failure history,
    which is why connect() no longer does: only a completed API call proves
    the login is actually healthy."""
    targets = _select_vehicles(vm, job.get("vin", ""))  # all of them when no VIN
    try:
        from hyundai_kia_connect_api.exceptions import (
            APIError,
            AuthenticationError,
            AuthenticationOTPRequired,
            RateLimitingError,
        )
    except Exception:  # library stubbed/absent: nothing to classify against
        for v in targets:
            vm.update_vehicle_with_cached_state(v.id)
        return {}

    failed = {}
    first_exc = None
    for v in targets:
        try:
            vm.update_vehicle_with_cached_state(v.id)
        except AuthenticationOTPRequired as exc:
            raise OtpRequired(ENROLL_HINT) from exc
        except RateLimitingError:
            raise
        except (AuthenticationError, APIError) as exc:
            failed[_vehicle_key(v)] = error_text(exc, job)
            first_exc = first_exc or exc
    if targets and len(failed) == len(targets):
        if isinstance(first_exc, AuthenticationError):
            cooldown = _note_auth_failure(job, first_exc)
            if cooldown is not None:
                raise cooldown from first_exc
        raise first_exc
    path = _auth_state_file(job)
    if _load_auth_state(path):  # only touch disk when there's something to clear
        _save_auth_state(path, {})
    return failed


def connect(job, token_file=None, read_profile=False):
    """Return (vm, enrolled_at). Raises OtpRequired / ClientError.

    read_profile: also read each car's profile (a command wants it, a poll
    doesn't -- see _skip_profile_read())."""
    account_hash = _job_account_hash(job)
    # Home Assistant passes the token in the job and never uses a token file,
    # so nothing is created in its integration folder.
    token_file = (token_file or job.get("tokenFile")
                  or (os.path.join(_private_dir(), f"token-{account_hash}.json") if "token" in job
                      else account_token_file(job)))
    _migrate_legacy_token(token_file, account_hash)
    try:
        from hyundai_kia_connect_api import VehicleManager
        _filter_library_logs()
        from hyundai_kia_connect_api.Token import Token
    except Exception as exc:
        raise ClientError(
            "hyundai_kia_connect_api is not installed. Run: "
            "pip3 install hyundai_kia_connect_api"
        ) from exc

    try:
        from hyundai_kia_connect_api.exceptions import AuthenticationOTPRequired
    except Exception:
        class AuthenticationOTPRequired(Exception):
            pass

    region, brand = _region_brand(job)

    saved_token, enrolled_at = _load_token(token_file, Token, job.get("token"))
    geocode = bool(job.get("geocode", False))
    vm = VehicleManager(
        region=region,
        brand=brand,
        username=job["username"],
        password=job["password"],
        pin=str(job.get("pin", "")),
        token=saved_token,
        geocode_api_enable=geocode,
        geocode_api_use_email=False,
    )
    if not read_profile or region not in _PROFILE_REGIONS:
        _skip_profile_read(vm)
    _soft_geocoding(vm)

    remaining = _cooldown_remaining_sec(_state_for_attempt(_auth_state_file(job), job))
    if remaining > 0:
        mins = int(remaining // 60) + 1
        # Refuses even the attempt -- no call to Kia's servers happens at
        # all while cooling down, not just a slower retry.
        raise ClientError(
            f"cooling down after {AUTH_FAILURE_THRESHOLD} repeated "
            f"authentication failures -- not contacting Kia's servers again "
            f"for ~{mins} more min. This is deliberate: retrying a broken "
            "login on the normal schedule is what can get an account "
            "rate-limited or locked out in the first place."
        )

    # Transient failures -- the network (requests' errors are OSErrors), a
    # timeout, a rate limit, the server being temporarily unavailable -- are
    # re-raised without being recorded, so a long outage can't start or
    # escalate the pause. Every other failure here counts as a rejected login:
    # the library reports some of those as AuthenticationError, but Hyundai
    # and Genesis USA (and Kia USA for most codes) reject a bad password with
    # a plain APIError, so narrowing this to AuthenticationError would let a
    # broken login retry forever -- the lockout this breaker exists to stop.
    transient = [OSError]
    try:
        from hyundai_kia_connect_api import exceptions as _exc
        for name in ("RateLimitingError", "ServiceTemporaryUnavailable", "RequestTimeoutError"):
            if hasattr(_exc, name):
                transient.append(getattr(_exc, name))
    except Exception:  # library stubbed/absent
        pass
    transient = tuple(transient)

    file_based = "token" not in job
    login_ok, tag = _login_check(token_file, job) if file_based else (True, None)
    signed_in = _watch_login(vm, job) if file_based else []
    try:
        vm.check_and_refresh_token()
    except AuthenticationOTPRequired as exc:
        raise OtpRequired(ENROLL_HINT) from exc
    except transient:
        raise
    except Exception as exc:
        cooldown = _note_auth_failure(job, exc)
        if cooldown is not None:
            raise cooldown from exc
        raise

    # NOT cleared here: check_and_refresh_token() succeeding only proves the
    # LOCAL token was usable, not that the server will accept the next real
    # request. The failure history is cleared by _refresh_cached_state()
    # once an actual API call has also gone through -- see its docstring.

    # Persist the rotated token to token.json only for the file-based caller
    # (the MagicMirror bridge, which never puts a "token" key in the job). When
    # the caller manages the token itself (Home Assistant passes it in the job
    # and reads it back from fetch()'s meta["token"]), don't write anything into
    # the HACS-managed integration folder.
    if file_based:
        if signed_in and not login_ok:
            login_ok, tag = True, None  # Kia has just accepted this password
        _save_token(token_file, vm, enrolled_at, account_hash, tag or login_tag(job))
        vm.kia_access_login_ok = login_ok
    return vm, enrolled_at


def _vehicle_key(vehicle) -> str:
    """The stable per-vehicle identifier used for VIN-based selection/config:
    the real VIN when the connected region's API implementation actually
    reports one, falling back to the vehicle's own account-issued `id`
    (vehicleIdentifier) when it doesn't.

    As of the installed hyundai_kia_connect_api version (checked against its
    latest upstream source too -- this isn't fixed even on main),
    KiaUvoApiUSA.get_vehicles() -- Kia brand, USA region -- never sets
    Vehicle.VIN at all; every other region/brand implementation
    (KiaUvoApiCA/CN/IN, GspaApiEU, HyundaiBlueLinkApiUSA/BR, ApiImplType1)
    does. A single-vehicle account never notices (nothing filters on VIN
    when it's blank), but VIN-based vehicle SELECTION -- the "choose a
    vehicle" step, the Configure VIN picker, kia_client.fetch()'s own VIN
    matching -- silently matched nothing for every Kia USA multi-vehicle
    account before this fallback existed. `.id` is just as stable/unique
    per vehicle for this purpose (picking ONE vehicle out of an account),
    even though it isn't literally the car's VIN."""
    vin = str(getattr(vehicle, "VIN", "") or "").strip().upper()
    if vin:
        return vin
    return str(getattr(vehicle, "id", "") or "").strip().upper()


def _vehicle_key_dict(v: dict) -> str:
    """Same as _vehicle_key() but for an already-dumped vehicle dict (e.g.
    dump_vehicle()'s output, or fetch()'s "vehicles" list) rather than a
    live Vehicle object."""
    vin = str(v.get("VIN") or "").strip().upper()
    if vin:
        return vin
    return str(v.get("id") or "").strip().upper()


def mask_vin(vin) -> str:
    """A VIN for messages and logs: only its last 4 characters ("…0001"), enough to tell cars apart without
    putting the whole VIN in log files people paste into bug reports. Anything that isn't VIN-shaped (17
    letters and digits) -- a Kia USA vehicle id, a placeholder -- is returned as is."""
    vin = str(vin or "").strip()
    return "…" + vin[-4:] if len(vin) == 17 and vin.isalnum() else vin


def _select_vehicles(vm, vin):
    vin = str(vin or "").strip().upper()
    out = []
    for vehicle in vm.vehicles.values():
        if vin and _vehicle_key(vehicle) != vin:
            continue
        out.append(vehicle)
    return out


def _no_match_error(vm, vin) -> "ClientError":
    """A "no matching vehicles" ClientError that actually says something --
    plain "no matching vehicles on the account" told a real multi-vehicle
    account user nothing (not even whether it was a configured VIN
    mismatch or the account genuinely returning zero vehicles that poll),
    which is exactly why there was nothing useful to find in the logs
    when this fired."""
    vin = str(vin or "").strip().upper()
    seen = sorted({_vehicle_key(v) for v in vm.vehicles.values()} - {""})
    if not vin:
        return ClientError(
            "no matching vehicles on the account (the account API returned "
            "0 vehicles this poll -- if this persists, check the Kia/Hyundai "
            "app itself shows the car, and that the account has cloud/remote "
            "access, not just Bluetooth-only connectivity)"
        )
    if not seen:
        return ClientError(
            f"no vehicle on the account matches the configured VIN {mask_vin(vin)!r} -- "
            "the account API returned 0 vehicles this poll (a transient gap, "
            "or the account temporarily has no cloud-connected vehicle)"
        )
    return ClientError(
        f"no vehicle on the account matches the configured VIN {mask_vin(vin)!r} -- "
        f"the account currently has: {', '.join(mask_vin(v) for v in seen)}. If the car's real VIN "
        "isn't in that list, remove and re-add the integration to pick it up "
        "fresh; if it IS in that list, the config's stored VIN doesn't match "
        "it (re-run Configure and re-select the vehicle)."
    )


# ---------------------------------------------------------------------------
# read path
# ---------------------------------------------------------------------------
def fetch(job, token_file=None):
    vm, enrolled_at = connect(job, token_file)

    meta_note = None
    _raw_to = job.get("forceRefreshTimeout", 45)
    timeout = float(_raw_to) if _raw_to is not None else 45.0
    # refresh:false (MM) or a zero/negative wake-up timeout (HA "Live wake-up
    # timeout = 0") both mean: don't wake the car, just read Kia's server cache.
    # Nor for a job whose password isn't the one the saved token belongs to.
    login_ok = getattr(vm, "kia_access_login_ok", True) is not False
    if job.get("refresh", True) and timeout > 0 and login_ok:
        err = {}

        # wakeVin: wake only that vehicle even though every vehicle is read
        # back (HA's AccountPoller reads the whole account in one call, but
        # one car's "poll directly" must not wake a sibling car that's in
        # its own quiet hours / wake interval)
        # with no wakeVin: wake only the configured car (`vin`), or in
        # MagicMirror's rotate mode only the listed ones (`wakeVins`) -- never
        # every car on the account just because allVehicles reads them all
        wake_vin = str(job.get("wakeVin") or job.get("vin") or "")
        wake_list = {str(x).strip().upper() for x in (job.get("wakeVins") or []) if str(x).strip()}

        def _do_refresh():
            # one car at a time (force_refresh_all_vehicles_states() stops at
            # the first failing car): the others still wake
            rotate = job.get("wakeVins") is not None and not job.get("wakeVin")
            # rotate mode wakes only the listed cars: a list with no VINs wakes none
            targets = ([v for v in vm.vehicles.values() if _vehicle_key(v) in wake_list]
                       if rotate else _select_vehicles(vm, wake_vin))
            for v in targets:  # every car only when neither wakeVin, vin nor wakeVins is set
                try:
                    vm.force_refresh_vehicle_state(v.id)
                except Exception as exc:  # noqa: BLE001
                    err.setdefault("e", exc)

        th = threading.Thread(target=_do_refresh, daemon=True)
        th.start()
        th.join(timeout)
        if th.is_alive():
            # The background thread is still inside force_refresh_all_vehicles_
            # states(), which mutates `vm`'s vehicle objects in place -- reading
            # them now (update_all_vehicles_with_cached_state() + dump_vehicle()
            # below) would race an unsynchronized write from another thread on
            # the very same objects, up to and including a mid-iteration
            # RuntimeError. Fail this fetch cleanly instead: the caller
            # (coordinator.py / node_helper.js) already has a "keep serving the
            # last known good state" fallback for exactly this case, which is a
            # strictly better outcome than a torn/corrupted live read. The
            # orphaned thread finishes on its own (it's daemonized) against a
            # `vm` nothing else will ever touch again.
            raise ClientError(
                f"live wake-up timed out after {int(timeout)}s — will retry next cycle"
            )
        elif "e" in err:
            meta_note = f"live wake-up failed: {error_text(err['e'], job)}"
    failed = _refresh_cached_state(vm, job)

    selected = _select_vehicles(vm, job.get("vin", ""))
    if not selected:
        raise _no_match_error(vm, job.get("vin", ""))
    if not job.get("vin") and not job.get("allVehicles") and len(selected) > 1:
        # Reads used to silently fall back to "vehicle 1" here, same as the
        # control path used to before it was locked down (see run_command()).
        # Without an explicit VIN, which physical car that is can change
        # between polls (the account API's own vehicle order isn't
        # guaranteed stable) -- silently mixing two cars' data into one set
        # of entities/history/sessions/trips/alerts is worse than a clear,
        # one-time setup error asking for a VIN. Fail loudly instead of
        # guessing, for both callers of this shared function (MM and HA).
        #
        # allVehicles is the one deliberate opt-in bypass: MM's rotate-
        # within-one-module feature WANTS every vehicle back in one call, and
        # keeps them apart itself (one cache/history/session id per VIN --
        # see node_helper.js's handleFetch()), so there's no ambiguity here,
        # just an explicit "give me all of them."
        raise ClientError(
            f"{len(selected)} vehicles on this account — set a VIN in the "
            "config to pick one (reads need an explicit target, same as "
            "control commands)"
        )
    # a vehicle whose own refresh failed is left out (its data is unknown)
    # and named in meta.vehicleErrors, so its consumer fails just that one
    vehicles = [dump_vehicle(v, job.get("region", "USA"))
                for v in selected if _vehicle_key(v) not in failed]

    meta = {} if login_ok else {"loginDiffers": True}
    if failed:
        meta["vehicleErrors"] = failed
    if meta_note:
        meta["note"] = meta_note
    if enrolled_at:
        meta["tokenEnrolledAt"] = enrolled_at
    # hand back the (possibly rotated) token so an in-process caller (HA) can
    # persist it; the MM bridge ignores this and relies on token.json
    tok = token_dict(vm, enrolled_at)
    if tok:
        meta["token"] = tok
    # judged per vehicle: with allVehicles this one meta goes to every
    # vehicle's consumer, so it must name which car(s) came back empty
    empty = [v for v in vehicles
             if not v.get("last_updated_at") and not (v.get("data") or {})]
    if empty:
        which = (
            "this vehicle" if len(vehicles) == 1
            else ", ".join(mask_vin(v.get("VIN") or v.get("id") or "?") for v in empty)
        )
        meta["warning"] = (
            f"Kia returned an empty state for {which}. Open the Kia app "
            "once to force a sync, or try again shortly."
        )
        meta["emptyVehicles"] = [str(v.get("VIN") or v.get("id") or "") for v in empty]
    return {"ok": True, "vehicles": vehicles, "meta": meta}


# ---------------------------------------------------------------------------
# control path
# ---------------------------------------------------------------------------
# --- Live (push) updates: Europe CCI only -------------------------------
#
# The library keeps an MQTT connection open and calls back when a car
# reports new status; the caller then reads Kia's server cache (no wake-up),
# which the car has just updated. The push manager never refreshes the
# sign-in token itself: the regular fetches own that (and save it), and
# hand each new token over with set_push_token(), so there is only ever one
# token lineage. If the token runs out between fetches, the library's
# reconnect loop backs off and retries until the next fetch renews it.

PUSH_REGIONS = {9}  # hyundai_kia_connect_api's "Europe (CCI/GSPA)"


def push_supported(job):
    return REGION_INT.get(str(job.get("region", "USA")).strip().upper()) in PUSH_REGIONS


def start_push(job, on_status, on_connection=None):
    """Open the push connection for every car on the account. Returns the
    manager to pass to set_push_token() / stop_push(), or None when push
    isn't available (another region, no saved token, sign-in paused, or the
    account refuses push). on_status(vehicle_id, topic) and
    on_connection(connected) are called from the library's own thread."""
    if not push_supported(job):
        return None
    try:
        from hyundai_kia_connect_api import VehicleManager
        _filter_library_logs()
        from hyundai_kia_connect_api.Token import Token
    except Exception:  # noqa: BLE001
        return None
    token, _ = _load_token(None, Token, job.get("token"))
    if token is None:
        return None
    if _cooldown_remaining_sec(_state_for_attempt(_auth_state_file(job), job)) > 0:
        return None
    region, brand = _region_brand(job)
    vm = VehicleManager(region=region, brand=brand, username=job["username"],
                        password=job["password"], pin=str(job.get("pin", "")),
                        token=token)
    # one token lineage: the push side never refreshes or logs in itself
    vm.check_and_refresh_token = lambda: False
    _skip_profile_read(vm)
    vm.set_push_status_callback(on_status)
    vm.set_push_connection_change_callback(on_connection)
    started = False
    try:
        vm.initialize_vehicles()
        for vehicle_id in list(vm.vehicles):
            try:
                started = bool(vm.start_push(vehicle_id)) or started
            except NotImplementedError:
                break
    except Exception:
        # never leave a connection already opened for an earlier car behind
        stop_push(vm)
        raise
    if not started:
        stop_push(vm)
        return None
    return vm


def set_push_token(vm, token):
    """Hand the push manager the token the latest fetch used (a dict)."""
    if vm is None or not isinstance(token, dict) or not token:
        return
    try:
        from hyundai_kia_connect_api.Token import Token
        vm.token = Token.from_dict(token)
    except Exception:  # noqa: BLE001
        pass


def stop_push(vm):
    if vm is None:
        return
    try:
        vm.set_push_status_callback(None)
        vm.set_push_connection_change_callback(None)
        vm.stop_push()
    except Exception:  # noqa: BLE001
        pass


def push_connected(vm):
    try:
        return bool(vm is not None and vm.is_push_connected)
    except Exception:  # noqa: BLE001
        return False


def run_command(job, token_file=None):
    name = job.get("command")
    spec = next((c for c in load_commands() if c["key"] == name), None)
    if spec is None:
        raise ClientError(f"unknown command {name!r}")
    if not command_allowed(spec, job.get("region", "USA")):
        raise ClientError(
            f"'{name}' isn't available for {job.get('region', 'USA')} vehicles "
            f"(only {', '.join(spec['regions'])})"
        )

    vm, enrolled_at = connect(job, token_file, read_profile=True)
    _refresh_cached_state(vm, job)
    selected = _select_vehicles(vm, job.get("vin", ""))
    if not selected:
        raise _no_match_error(vm, job.get("vin", ""))
    if not job.get("vin") and len(selected) > 1:
        # Reads can reasonably default to "vehicle 1" (see fetch()) -- a
        # remote command cannot. Without an explicit VIN, `selected[0]` is
        # whichever vehicle the account API happened to list first THIS
        # call, which is not guaranteed stable; sending lock/unlock/climate/
        # charge to an arbitrary, possibly-wrong physical vehicle is a real
        # safety issue, not just a data-quality one.
        raise ClientError(
            f"{len(selected)} vehicles on this account — set a VIN before "
            f"running '{name}' (control commands need an explicit target)"
        )
    vehicle_id = selected[0].id

    method = getattr(vm, spec["method"], None)
    if method is None:
        raise ClientError(
            f"hyundai_kia_connect_api has no '{spec['method']}' — library too old?"
        )

    # a preset (close_windows / vent_windows) fills fixed options for a
    # one-tap variant of a parameterised call
    opts = {**(spec.get("preset") or {}), **(job.get("options") or {})}
    opt_specs = spec.get("options") or {}
    call = spec.get("call", "bare")
    # options like start_climate's set_temp carry a region-specific "metric"
    # variant of default/min/max (see core/commands.json's $comment) --
    # everything else about the catalogue is region-agnostic, so only the
    # DEFAULT substitution needs this; an explicitly-passed value (e.g. from
    # the HA climate entity, which already converts correctly) is trusted
    # as-is and never reinterpreted here.
    #
    # USA only, NOT Canada: hyundai_kia_connect_api's KiaUvoApiCA.start_climate
    # takes set_temp in CELSIUS (self.temperature_range_c_new, 14.0-31.5 in
    # 0.5 steps -- KiaUvoApiCA.py) and does a hard `.index(options.set_temp)`
    # lookup into that tuple; only KiaUvoApiUSA actually wants Fahrenheit.
    # Treating CA as a Fahrenheit region (as this project did through v2.87.x)
    # sends a 62-82 value that is never in that tuple, so start_climate
    # raises an unhandled ValueError on every single call for a Canadian
    # account -- confirmed against the installed library source, not assumed.
    fahrenheit = str(job.get("region", "USA")).upper() == "USA"

    def _with_default(key):
        spec_for_key = opt_specs.get(key) or {}
        metric = spec_for_key.get("metric")
        if key in opts:
            val = opts[key]
            # Defense in depth for a region-ambiguous option (currently just
            # set_temp): the HA service schema's min/max is a UNION of both
            # regions' ranges (it can't be region-scoped, see core/commands.
            # json's $comment), so schema validation alone lets a Fahrenheit
            # value through to a metric vehicle and vice versa. The native
            # climate entity's build_climate_options() always sends an
            # already-correctly-converted value for THIS vehicle's region,
            # so it will never trip this; a raw/automation service call
            # sending the wrong region's value now gets a clear error
            # instead of silently reaching the vehicle wrong.
            if metric and isinstance(val, (int, float)) and not isinstance(val, bool):
                bounds = spec_for_key if fahrenheit else metric
                lo, hi = bounds.get("min"), bounds.get("max")
                if (lo is not None and val < lo) or (hi is not None and val > hi):
                    unit = bounds.get("unit") or ""
                    raise ClientError(
                        f"{key}={val!r} is outside the valid range for this "
                        f"vehicle's region ({lo}-{hi}{' ' + unit if unit else ''})"
                        " -- omit it to use the region's default"
                    )
            return val
        if not fahrenheit and metric:
            return metric.get("default")
        if spec_for_key.get("required"):
            raise ClientError(f"'{name}' needs {key}")
        return spec_for_key.get("default")

    def _option(key):
        """_with_default() plus the select / time / days conversions."""
        val = _with_default(key)
        if val is None:
            return None
        typ = (opt_specs.get(key) or {}).get("type")
        if typ == "select":
            choices = opt_specs[key].get("choices") or []
            val = str(val)
            if choices and val not in choices:
                raise ClientError(f"{key} must be one of {', '.join(choices)}")
            return (opt_specs[key].get("map") or {}).get(val, val)
        if typ == "time":
            return _parse_time(key, val)
        if typ == "days":
            return parse_days(key, val)
        step = (opt_specs.get(key) or {}).get("step")
        if typ == "int" and isinstance(step, int) and step > 1:
            lo = (opt_specs.get(key) or {}).get("min") or 0
            if (int(val) - lo) % step:
                raise ClientError(f"{key} must be a multiple of {step} from {lo}")
        return val

    action_id = None
    try:
        # VehicleManager's control methods (lock/unlock/start_climate/...)
        # each return Kia's own server-issued job id ("Xid") for the
        # request -- previously discarded here. check_action_status(vehicle_
        # id, action_id) can later poll whether it actually completed; that
        # polling isn't wired up yet (Kia USA's implementation of it is a
        # weak one-shot check, not worth building on without more research),
        # but surfacing the id now means it's at least available for a
        # caller/log line to reference, rather than lost the moment this
        # function returns.
        if call == "climate_options":
            try:
                from hyundai_kia_connect_api.ApiImpl import ClimateRequestOptions
            except Exception as exc:  # noqa: BLE001
                raise ClientError(
                    "this hyundai_kia_connect_api version has no ClimateRequestOptions"
                ) from exc
            co = ClimateRequestOptions()
            for key in opt_specs:
                val = _with_default(key)
                if val is not None and hasattr(co, key):
                    setattr(co, key, val)
            action_id = method(vehicle_id, co)
        elif call == "positional":
            args = [_option(a) for a in spec.get("args", [])]
            action_id = method(vehicle_id, *args)
        elif call == "windows":
            action_id = method(vehicle_id, _window_options(opts))
        elif call == "schedule":
            req = _schedule_options(_option, opt_specs)
            if REGION_INT.get(str(job.get("region", "USA")).strip().upper()) == 2:
                _check_canada_schedule(req, selected[0])
            action_id = method(vehicle_id, req)
        elif call == "poi":
            action_id = method(vehicle_id, [_build_poi(opts)])
        else:
            action_id = method(vehicle_id)
    except ClientError:
        raise
    except NotImplementedError as exc:
        raise ClientError(
            f"'{name}' isn't available for this region yet "
            "(waiting on a hyundai_kia_connect_api implementation)"
        ) from exc
    except Exception as exc:  # noqa: BLE001
        # A request timeout (the HTTP call itself, or "the server fails to
        # establish a connection with the car" -- see the library's own
        # ApiImplSession, which wraps requests.exceptions.Timeout into
        # exactly this) means we genuinely don't know whether the command
        # reached the vehicle -- Kia's protocol has no ID-less way to check
        # afterward. That's categorically different from a clear rejection
        # (bad PIN, unsupported command, etc.), so it needs its own
        # exception type rather than a flat "failed", so a caller can avoid
        # treating an immediate blind retry as obviously safe.
        try:
            from hyundai_kia_connect_api.exceptions import RequestTimeoutError
        except Exception:  # noqa: BLE001
            RequestTimeoutError = ()  # noqa: N806 -- library too old to have it
        if RequestTimeoutError and isinstance(exc, RequestTimeoutError):
            raise CommandUnconfirmed(
                f"'{name}' request timed out -- Kia's servers may or may not "
                "have received it; the vehicle's actual state is unknown "
                "until its next status refresh"
            ) from exc
        raise ClientError(f"{spec['method']} failed: {error_text(exc, job)}") from exc

    result = {"ok": True, "command": name, "vehicleId": vehicle_id, "actionId": action_id}
    # a caller that keeps the token itself (Home Assistant) gets back one that
    # connect() renewed, or the next poll would sign in again with the old one
    if isinstance(job.get("token"), dict):
        tok = token_dict(vm, enrolled_at)
        if tok and any(tok.get(k) != job["token"].get(k) for k in ("access_token", "refresh_token")):
            result["token"] = tok
    return result


_WINDOW_STATES = {"closed": 0, "open": 1, "vent": 2}
_DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")


def _parse_time(key, val):
    """'HH:MM' / 'HH:MM:SS' (what HA's time selector sends) -> datetime.time."""
    if isinstance(val, datetime.time):
        return val
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.datetime.strptime(str(val).strip(), fmt).time()
        except ValueError:
            continue
    raise ClientError(f"{key} must be a time like 07:30, got {val!r}")


def parse_days(key, val):
    """['mon', 'tue'] / 'mon,tue' / [1, 2] -> library day numbers (Sun=0)."""
    items = val if isinstance(val, (list, tuple)) else str(val).split(",")
    out = []
    for item in items:
        text = str(item).strip().lower()[:3]
        if text.isdigit() and 0 <= int(text) <= 6:
            out.append(int(text))
        elif text in _DAYS:
            out.append(_DAYS.index(text))
        elif text:
            raise ClientError(f"{key}: unknown day {item!r} (use sun..sat)")
    return sorted(set(out))


def _window_options(opts):
    """{front_left: 'closed'|'open'|'vent', ...} -> WindowRequestOptions;
    a window left out stays as it is."""
    try:
        from hyundai_kia_connect_api.ApiImpl import WindowRequestOptions
    except Exception as exc:  # noqa: BLE001
        raise ClientError(
            "this hyundai_kia_connect_api version has no WindowRequestOptions"
        ) from exc
    states = {}
    for pos in ("front_left", "front_right", "back_left", "back_right"):
        val = opts.get(pos)
        if val is None or val == "":
            continue
        if str(val) not in _WINDOW_STATES:
            raise ClientError(f"{pos} must be closed, open or vent")
        states[pos] = _WINDOW_STATES[str(val)]
    if not states:
        raise ClientError("set at least one window (closed, open or vent)")
    return WindowRequestOptions(**states)


def _schedule_options(option, opt_specs):
    """The schedule commands' options -> ScheduleChargingClimateRequestOptions.
    Every field left out stays None, which the library reads as "keep the
    car's current setting"."""
    try:
        from hyundai_kia_connect_api.ApiImpl import ScheduleChargingClimateRequestOptions
    except Exception as exc:  # noqa: BLE001
        raise ClientError(
            "this hyundai_kia_connect_api version has no "
            "ScheduleChargingClimateRequestOptions"
        ) from exc
    req = ScheduleChargingClimateRequestOptions()
    for n in ("first", "second"):
        fields = {
            "enabled": option(f"{n}_departure_enabled") if f"{n}_departure_enabled" in opt_specs else None,
            "time": option(f"{n}_departure_time") if f"{n}_departure_time" in opt_specs else None,
            "days": option(f"{n}_departure_days") if f"{n}_departure_days" in opt_specs else None,
        }
        if any(v is not None for v in fields.values()):
            setattr(req, f"{n}_departure",
                    ScheduleChargingClimateRequestOptions.DepartureOptions(**fields))
    for key in ("charging_enabled", "off_peak_start_time", "off_peak_end_time",
                "off_peak_charge_only_enabled", "climate_enabled", "temperature",
                "defrost"):
        if key in opt_specs:
            val = option(key)
            if val is not None:
                setattr(req, key, val)
    if "mode" in opt_specs:
        mode = option("mode")
        if mode == "off":
            req.charging_enabled = False
        elif mode == "time":
            req.charging_enabled = True
            req.off_peak_charge_only_enabled = True
        elif mode == "target":
            req.charging_enabled = True
            req.off_peak_charge_only_enabled = False
    return req


def _check_canada_schedule(req, vehicle):
    """Canadian cars take only the charge window (KiaUvoApiCA's reschargeset):
    on/off, off-peak only or not, start and end. Say so plainly instead of
    letting the library raise NotImplementedError or an AssertionError."""
    if (req.first_departure is not None or req.second_departure is not None
            or any(getattr(req, k, None) is not None
                   for k in ("climate_enabled", "temperature", "defrost"))):
        raise ClientError(
            "Canadian cars only take a charge window (charging on/off, off-peak "
            "only, start and end time); departure and climate schedules aren't "
            "available there")
    if req.charging_enabled is None and req.off_peak_charge_only_enabled is None \
            and req.off_peak_start_time is None and req.off_peak_end_time is None:
        raise ClientError("set at least one charge-window option")
    # The library fills what's left out from the car's last report, and sends an
    # unknown as "off": changing only the times would switch scheduled charging
    # off on a car that hasn't reported its schedule yet.
    if req.charging_enabled is None and getattr(vehicle, "ev_schedule_charge_enabled", None) is None:
        raise ClientError(
            "the car hasn't reported whether scheduled charging is on: say whether "
            "to turn it on or off as well (or refresh the car first)")
    if (req.charging_enabled is not False and req.off_peak_charge_only_enabled is None
            and getattr(vehicle, "ev_off_peak_charge_only_enabled", None) is None):
        raise ClientError(
            "the car hasn't reported whether it charges off-peak only: set "
            "off_peak_charge_only_enabled as well (or refresh the car first)")
    for key in ("off_peak_start_time", "off_peak_end_time"):
        if getattr(req, key, None) is None and getattr(vehicle, f"ev_{key}", None) is None:
            raise ClientError(
                f"the car hasn't reported its charge window yet: set {key} "
                "as well (or refresh the car first)")


def _geocode(address):
    """address string -> (lat, lon, display_name) via OpenStreetMap Nominatim."""
    import json as _json
    import urllib.parse
    import urllib.request

    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": address, "format": "json", "limit": 1}
    )
    req = urllib.request.Request(url, headers={"User-Agent": "MMM-KiaAccess (kia_client)"})
    try:
        # nosec B310: the URL is the fixed https:// Nominatim endpoint above
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310
            rows = _json.load(resp)
    except Exception as exc:  # noqa: BLE001
        raise ClientError(f"geocoding failed: {exc}") from exc
    if not rows:
        raise ClientError("could not find a location for that address")
    row = rows[0]
    return float(row["lat"]), float(row["lon"]), row.get("display_name") or address


def _build_poi(opts):
    """opts {name, address?, latitude?, longitude?} -> a POIInfo (geocoding the
    address when no explicit lat/lon is given)."""
    try:
        from hyundai_kia_connect_api.ApiImpl import POICoord, POIInfo
    except Exception as exc:  # noqa: BLE001
        raise ClientError(
            "this hyundai_kia_connect_api version has no POIInfo (send-to-car)"
        ) from exc

    lat = opts.get("latitude")
    lon = opts.get("longitude")
    addr = (opts.get("address") or "").strip()
    if lat is None or lon is None:
        if not addr:
            raise ClientError("send-to-car needs latitude + longitude, or an address")
        lat, lon, resolved = _geocode(addr)
        addr = addr or resolved
    return POIInfo(
        name=(opts.get("name") or "").strip() or addr or "Destination",
        addr=addr,
        coord=POICoord(lat=float(lat), lon=float(lon)),
    )
