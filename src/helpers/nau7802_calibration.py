"""
Per-device persistent calibration storage and resolution for the NAU7802 load cell.

Lookup precedence:
1. On-device persistent file ``<data_dir>/calibration/nau7802.json``.
2. Per-device OpenBalena environment variable backup
   (``NAU7802_CALIBRATION_FACTOR``, ``NAU7802_ZERO_OFFSET``, optional
   ``NAU7802_GAIN``, ``NAU7802_LDO_VOLTS``, ``NAU7802_SAMPLE_RATE_SPS``),
   persisted locally when valid.
3. Fallback factor (explicit caller override or legacy ``CalibrationDetails.json``),
   paired with ``LEGACY_FALLBACK_GAIN = 16`` unless ``NAU7802_GAIN`` is specified.

Because ``calibration_factor`` scales linearly with PGA gain, ``gain`` is always
stored alongside ``calibration_factor`` and ``zero_offset``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
import logging
import math
import os
import tempfile
from typing import Any, Mapping

from drivers.sensors.nau7802_chip import (
    GAIN_TO_BITS,
    LDO_VOLTS_TO_BITS,
    SPS_TO_BITS,
)

CALIBRATION_DIRNAME = "calibration"
CALIBRATION_FILENAME = "nau7802.json"
CALIBRATION_SCHEMA_VERSION = 1

DEFAULT_GAIN = 64
LEGACY_FALLBACK_GAIN = 16
DEFAULT_LDO_VOLTS = 3.0
DEFAULT_SAMPLE_RATE_SPS = 10

ENV_CALIBRATION_FACTOR = "NAU7802_CALIBRATION_FACTOR"
ENV_ZERO_OFFSET = "NAU7802_ZERO_OFFSET"
ENV_GAIN = "NAU7802_GAIN"
ENV_LDO_VOLTS = "NAU7802_LDO_VOLTS"
ENV_SAMPLE_RATE_SPS = "NAU7802_SAMPLE_RATE_SPS"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_finite_float(value: Any, name: str, *, allow_zero: bool = True) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number, not bool")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_zero and parsed == 0.0:
        raise ValueError(f"{name} must be non-zero")
    return parsed


def _parse_gain(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("gain must be an integer, not bool")
    parsed = int(value)
    if parsed not in GAIN_TO_BITS:
        raise ValueError(f"Unsupported NAU7802 gain {parsed!r}")
    return parsed


def _parse_ldo(value: Any) -> float:
    parsed = round(_parse_finite_float(value, "ldo_volts", allow_zero=False), 1)
    if parsed not in LDO_VOLTS_TO_BITS:
        raise ValueError(f"Unsupported NAU7802 LDO voltage {parsed!r}")
    return parsed


def _parse_sps(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("sample_rate_sps must be an integer, not bool")
    parsed = int(value)
    if parsed not in SPS_TO_BITS:
        raise ValueError(f"Unsupported NAU7802 sample rate {parsed!r}")
    return parsed


@dataclass(frozen=True)
class NAU7802Calibration:
    """Validated calibration record for one NAU7802 + load-cell assembly."""

    calibration_factor: float
    zero_offset: float
    gain: int = DEFAULT_GAIN
    ldo_volts: float = DEFAULT_LDO_VOLTS
    sample_rate_sps: int = DEFAULT_SAMPLE_RATE_SPS
    unit: str = "g"
    calibration_mass_g: float | None = None
    calibrated_at_utc: str | None = None
    tared_at_utc: str | None = None
    source: str = "fallback"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "calibration_factor",
            _parse_finite_float(
                self.calibration_factor, "calibration_factor", allow_zero=False
            ),
        )
        object.__setattr__(
            self,
            "zero_offset",
            _parse_finite_float(self.zero_offset, "zero_offset", allow_zero=True),
        )
        object.__setattr__(self, "gain", _parse_gain(self.gain))
        object.__setattr__(self, "ldo_volts", _parse_ldo(self.ldo_volts))
        object.__setattr__(
            self, "sample_rate_sps", _parse_sps(self.sample_rate_sps)
        )
        if self.calibration_mass_g is not None:
            mass = _parse_finite_float(
                self.calibration_mass_g, "calibration_mass_g", allow_zero=False
            )
            if mass <= 0.0:
                raise ValueError("calibration_mass_g must be positive")
            object.__setattr__(self, "calibration_mass_g", mass)

    @property
    def is_zero_calibrated(self) -> bool:
        return self.source != "fallback"

    def raw_to_grams(self, raw_counts: float) -> float:
        return (float(raw_counts) - self.zero_offset) / self.calibration_factor

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": CALIBRATION_SCHEMA_VERSION,
            "unit": self.unit,
            "calibration_factor": self.calibration_factor,
            "zero_offset": self.zero_offset,
            "gain": self.gain,
            "ldo_volts": self.ldo_volts,
            "sample_rate_sps": self.sample_rate_sps,
            "source": self.source,
        }
        if self.calibration_mass_g is not None:
            payload["calibration_mass_g"] = self.calibration_mass_g
        if self.calibrated_at_utc is not None:
            payload["calibrated_at_utc"] = self.calibrated_at_utc
        if self.tared_at_utc is not None:
            payload["tared_at_utc"] = self.tared_at_utc
        return payload

    @classmethod
    def from_dict(
        cls, payload: Mapping[str, Any], *, default_source: str = "file"
    ) -> NAU7802Calibration:
        if not isinstance(payload, Mapping):
            raise ValueError("NAU7802 calibration JSON must be an object")
        if "calibration_factor" not in payload or "zero_offset" not in payload:
            raise ValueError(
                "NAU7802 calibration JSON requires 'calibration_factor' and 'zero_offset'"
            )
        if "gain" not in payload:
            raise ValueError(
                "NAU7802 calibration JSON requires explicit 'gain' to prevent scale mismatch"
            )
        return cls(
            calibration_factor=payload["calibration_factor"],
            zero_offset=payload["zero_offset"],
            gain=payload["gain"],
            ldo_volts=payload.get("ldo_volts", DEFAULT_LDO_VOLTS),
            sample_rate_sps=payload.get("sample_rate_sps", DEFAULT_SAMPLE_RATE_SPS),
            unit=str(payload.get("unit", "g")),
            calibration_mass_g=payload.get("calibration_mass_g"),
            calibrated_at_utc=payload.get("calibrated_at_utc"),
            tared_at_utc=payload.get("tared_at_utc"),
            source=str(payload.get("source") or default_source),
        )


def calibration_file_path(data_dir: str = "../data") -> str:
    return os.path.join(data_dir, CALIBRATION_DIRNAME, CALIBRATION_FILENAME)


def _fsync_directory(dir_path: str) -> None:
    try:
        dir_fd = os.open(dir_path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def save_calibration(
    calibration: NAU7802Calibration, *, data_dir: str = "../data"
) -> str:
    """Persist ``calibration`` atomically to ``<data_dir>/calibration/nau7802.json``."""
    target_path = calibration_file_path(data_dir)
    cal_dir = os.path.dirname(target_path)
    os.makedirs(cal_dir, exist_ok=True)

    fd, temp_path = tempfile.mkstemp(
        prefix=".nau7802.", suffix=".tmp", dir=cal_dir
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(calibration.to_dict(), handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target_path)
        _fsync_directory(cal_dir)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return target_path


def load_calibration_file(data_dir: str = "../data") -> NAU7802Calibration | None:
    """Load persisted NAU7802 calibration JSON, or return None if absent/invalid."""
    path = calibration_file_path(data_dir)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return NAU7802Calibration.from_dict(payload, default_source="file")
    except (OSError, ValueError, TypeError) as exc:
        logging.warning(
            "Unable to load persisted NAU7802 calibration at %s: %s",
            path,
            exc,
        )
        return None


def load_calibration_from_env(
    environ: Mapping[str, str] | None = None,
) -> NAU7802Calibration | None:
    """Parse OpenBalena backup env vars when factor and zero offset are set."""
    env = os.environ if environ is None else environ
    raw_factor = (env.get(ENV_CALIBRATION_FACTOR) or "").strip()
    raw_zero = (env.get(ENV_ZERO_OFFSET) or "").strip()
    if not raw_factor and not raw_zero:
        return None
    if not raw_factor or not raw_zero:
        logging.warning(
            "Ignoring incomplete NAU7802 environment calibration: both %s and %s are required.",
            ENV_CALIBRATION_FACTOR,
            ENV_ZERO_OFFSET,
        )
        return None

    raw_gain = (env.get(ENV_GAIN) or "").strip()
    raw_ldo = (env.get(ENV_LDO_VOLTS) or "").strip()
    raw_sps = (env.get(ENV_SAMPLE_RATE_SPS) or "").strip()
    try:
        return NAU7802Calibration(
            calibration_factor=raw_factor,
            zero_offset=raw_zero,
            gain=int(raw_gain) if raw_gain else DEFAULT_GAIN,
            ldo_volts=float(raw_ldo) if raw_ldo else DEFAULT_LDO_VOLTS,
            sample_rate_sps=int(raw_sps) if raw_sps else DEFAULT_SAMPLE_RATE_SPS,
            source="env",
        )
    except (ValueError, TypeError) as exc:
        logging.warning("Ignoring invalid NAU7802 environment calibration: %s", exc)
        return None


def _load_legacy_fallback_file(
    fallback_file: str,
) -> tuple[float | None, int | None]:
    if not fallback_file or not os.path.isfile(fallback_file):
        return None, None
    try:
        with open(fallback_file, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, Mapping):
            return None, None
        raw_factor = payload.get("NAU7802_CALIBRATION_FACTOR")
        raw_gain = payload.get("NAU7802_GAIN")
        factor = (
            _parse_finite_float(raw_factor, "NAU7802_CALIBRATION_FACTOR", allow_zero=False)
            if raw_factor is not None
            else None
        )
        gain = _parse_gain(raw_gain) if raw_gain is not None else None
        return factor, gain
    except (OSError, ValueError, TypeError) as exc:
        logging.warning(
            "Unable to load fallback NAU7802 calibration from %s: %s",
            fallback_file,
            exc,
        )
        return None, None


def resolve_calibration(
    *,
    data_dir: str = "../data",
    fallback_factor: float | None = None,
    fallback_gain: int | None = None,
    fallback_file: str | None = "CalibrationDetails.json",
    environ: Mapping[str, str] | None = None,
    persist_env_backup: bool = True,
) -> NAU7802Calibration:
    """Resolve NAU7802 calibration using file -> env backup -> fallback order."""
    persisted = load_calibration_file(data_dir)
    if persisted is not None:
        return persisted

    from_env = load_calibration_from_env(environ)
    if from_env is not None:
        if persist_env_backup:
            try:
                save_calibration(from_env, data_dir=data_dir)
            except OSError as exc:
                logging.warning(
                    "Loaded NAU7802 calibration from environment but failed to persist locally: %s",
                    exc,
                )
        return from_env

    resolved_factor: float | None = None
    resolved_gain: int | None = fallback_gain
    if fallback_factor is not None:
        try:
            resolved_factor = _parse_finite_float(
                fallback_factor, "fallback_factor", allow_zero=False
            )
        except (ValueError, TypeError) as exc:
            logging.warning("Ignoring invalid fallback calibration factor: %s", exc)

    if resolved_factor is None and fallback_file:
        file_factor, file_gain = _load_legacy_fallback_file(fallback_file)
        if file_factor is not None:
            resolved_factor = file_factor
        if resolved_gain is None and file_gain is not None:
            resolved_gain = file_gain

    if resolved_factor is None:
        raise ValueError(
            "No valid NAU7802 calibration found in persistent file, environment, "
            "or fallback configuration."
        )

    final_gain = resolved_gain if resolved_gain is not None else LEGACY_FALLBACK_GAIN
    logging.warning(
        "No per-device NAU7802 calibration file found; falling back to factor=%s "
        "(gain=%d, zero_offset=0.0). Run bench calibration to persist zero_offset.",
        resolved_factor,
        final_gain,
    )
    return NAU7802Calibration(
        calibration_factor=resolved_factor,
        zero_offset=0.0,
        gain=final_gain,
        ldo_volts=DEFAULT_LDO_VOLTS,
        sample_rate_sps=DEFAULT_SAMPLE_RATE_SPS,
        source="fallback",
    )


def update_zero_offset(
    calibration: NAU7802Calibration,
    new_zero_offset: float,
    *,
    data_dir: str = "../data",
    persist: bool = True,
) -> NAU7802Calibration:
    """Return updated calibration with a new empty-bin zero_offset, preserving span."""
    updated = replace(
        calibration,
        zero_offset=_parse_finite_float(new_zero_offset, "zero_offset", allow_zero=True),
        tared_at_utc=_utc_now_iso(),
        source="tare_only" if calibration.source == "fallback" else calibration.source,
    )
    if persist:
        save_calibration(updated, data_dir=data_dir)
    return updated
