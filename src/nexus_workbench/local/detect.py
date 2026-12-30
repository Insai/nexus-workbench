"""Sleep spindles or slow waves in one EEG channel of a local EDF, found with YASA, an add-on.

YASA (Vallat & Walker, eLife 2021, doi 10.7554/eLife.70092) sets one of its spindle thresholds from
the recording itself; its slow-wave limits are fixed, in µV. Epochs with a flat or railed signal are
kept out of that threshold, the search and the searched minutes. YASA returns ``None`` for "no
events" and for "bad amplitude" alike, so the amplitude is checked here first: a bad channel is an
error, never "0 spindles" or "0 slow waves".
"""

from __future__ import annotations

import contextlib
import math
import sys
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from . import quality as q
from .addon import (
    REINSTALL,
    RESTART,
    output_path,
    read_uv,
    reference_first,
    usable_channel,
    write_new,
)
from .edf import EdfFile
from .errors import LocalToolError
from .report import content_id, display_name, json_safe, rnd
from .staging import STAGES, UNSCORED

#: Longest epoch taken: flat and railed stretches are left out by whole epochs.
MAX_EPOCH_SEC = 60.0
#: Shortest recording searched.
MIN_SEC = 60.0
#: Below this many searched minutes a note says the threshold rests on little signal.
SHORT_MINUTES = 10.0
#: Most samples searched in one call: 10 hours at 512 Hz fit. YASA needs about 5 GB of memory then.
MAX_SAMPLES = 20_000_000
#: The spindle band must lie in this range (Hz) and be at least this wide.
BAND_RANGE = (5.0, 25.0)
MIN_BAND_HZ = 1.0
#: The stages searched when there is a hypnogram (YASA's defaults): N1, N2 and N3 for spindles, N2
#: and N3 for slow waves.
SEARCHED = (1, 2, 3)
SLOW_WAVE_SEARCHED = (2, 3)
#: The spread YASA accepts (µV): the standard deviation without the 5 % at either end.
AMPLITUDE_RANGE = (0.1, 1000.0)
#: YASA's own settings, passed to it by name so that the reply says what really ran.
SPINDLE_SETTINGS: dict[str, Any] = {
    "freq_broad": (1, 30),
    "duration": (0.5, 2),
    "min_distance": 500,
    "thresh": {"rel_pow": 0.2, "corr": 0.65, "rms": 1.5},
    "remove_outliers": False,
}
SPINDLE_SUFFIX = "_yasa_spindles.csv"
#: YASA's measures of a spindle, and their columns in the event file.
SPINDLE_COLUMNS = {
    "Peak": "peak_sec",
    "Amplitude": "amplitude_uv",
    "AmpFiltered": "amplitude_filtered_uv",
    "RMS": "rms_uv",
    "AbsPower": "abs_power_log10_uv2",
    "RelPower": "rel_power",
    "Frequency": "frequency_hz",
    "Oscillations": "oscillations",
    "Symmetry": "symmetry",
}
#: YASA's own slow-wave settings, passed by name like those above. The amplitudes are in µV.
SLOW_WAVE_SETTINGS: dict[str, Any] = {
    "freq_sw": (0.3, 1.5),
    "dur_neg": (0.3, 1.5),
    "dur_pos": (0.1, 1),
    "amp_neg": (40, 200),
    "amp_pos": (10, 150),
    "amp_ptp": (75, 350),
    "remove_outliers": False,
}
#: YASA's measures of a slow wave, in the slow-wave band, and their columns in the event file.
SLOW_WAVE_COLUMNS = {
    "NegPeak": "trough_sec",
    "MidCrossing": "mid_crossing_sec",
    "PosPeak": "peak_sec",
    "ValNegPeak": "trough_uv",
    "ValPosPeak": "peak_uv",
    "PTP": "peak_to_peak_uv",
    "Slope": "slope_uv_per_sec",
    "Frequency": "frequency_hz",
}


@dataclass(frozen=True)
class _Detector:
    """What differs between the detectors that :func:`_detect` runs."""

    tool: str
    function: str  # YASA's
    label: str  # of an event in the file
    suffix: str
    stages: tuple[int, ...]  # searched when there is a hypnogram
    settings: Mapping[str, Any]  # as YASA takes them
    shown: Mapping[str, Any]  # as the reply shows them
    summary: str  # as the file's first line shows them
    columns: Mapping[str, str]
    means: Mapping[str, tuple[str, int]]  # key in the reply: YASA's measure, decimals
    dead_left_out_of: str


def run_yasa(
    function: str, x: np.ndarray, fs: float, searched: np.ndarray, settings: Mapping[str, Any]
) -> tuple[list[dict[str, float]], str]:
    """The events one of YASA's detectors finds in ``x`` (µV), and YASA's version.

    ``searched`` marks the samples to search; YASA takes its threshold from the same ones.
    """
    # Libraries here may print or warn; stdout belongs to the MCP protocol.
    with contextlib.redirect_stdout(sys.stderr), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            import yasa  # noqa: PLC0415
        except (ImportError, OSError):
            raise LocalToolError(
                "The YASA add-on is installed but did not load. Install it again with "
                f"`{REINSTALL}`, then restart the agent session. The recording is not the problem.",
                code="addon_required",
                how_to_fix=(REINSTALL, RESTART),
            ) from None
        # A searched sample is called N2 whatever its stage: YASA only asks which to include.
        hypno = np.where(searched, 2, -2)
        found = getattr(yasa, function)(x, sf=fs, hypno=hypno, include=(2,), **settings)
        rows = [] if found is None else found.summary().to_dict("records")
    return rows, str(yasa.__version__)


def _bridge(x: np.ndarray, dead: np.ndarray, spe: int) -> np.ndarray:
    """``x`` with each dead stretch replaced by a line between the samples on either side.

    The stretch is not searched, but YASA filters the whole signal: a step to a rail and back
    would ring into the good epochs next to it.
    """
    bad = np.repeat(dead, spe)
    good = np.flatnonzero(~bad)
    out = x.copy()
    out[bad] = np.interp(np.flatnonzero(bad), good, x[good])
    return out


def _bad_channel(label: str, classes: np.ndarray) -> LocalToolError:
    """Why a channel with no usable epoch cannot be searched."""
    flat, railed = bool((classes == "flat").any()), bool((classes == "railed").any())
    what = "flat or railed" if flat and railed else "flat" if flat else "railed"
    return LocalToolError(
        f"{label} is {what} in every epoch, so it cannot be searched. Flat means it varies by "
        f"less than {q.FLAT_STD_UV:g} uV; railed means it is stuck at a limit or swings more than "
        f"{q.SATURATED_PTP_UV:g} uV. Either the electrode gave no signal or the unit in the file's "
        "header is wrong. Choose another eeg channel, or correct the unit."
    )


def _check_amplitude(x: np.ndarray, label: str, dead: np.ndarray) -> None:
    """Refuse what YASA would skip with only a log line."""
    cut = int(0.05 * x.size)
    spread = float(np.partition(x, (cut, x.size - cut - 1))[cut : x.size - cut].std(ddof=1))
    low, high = AMPLITUDE_RANGE
    if not low < spread < high:
        raise LocalToolError(
            f"{label} cannot be searched: most of it varies by {spread:.2g} uV, and YASA takes "
            f"{low:g} to {high:g} uV. {int(dead.sum())} of {dead.size} epochs are flat or railed. "
            "The channel is bad for most of the recording, it drifts, or the unit in the file's "
            "header is wrong. Choose another eeg channel."
        )


def _csv(
    head: str, label: str, rows: Sequence[Mapping[str, float]], columns: Mapping[str, str]
) -> str:
    """An event file ``compare_events`` reads, with the detector's measures after the label."""

    def cell(v: float) -> str:
        return f"{v:.3f}" if math.isfinite(v) else ""

    lines = [f"# {head}", "onset_sec,duration_sec,label," + ",".join(columns.values())]
    for r in rows:
        measures = ",".join(cell(float(r[k])) for k in columns)
        lines.append(f"{cell(r['Start'])},{cell(r['Duration'])},{label},{measures}")
    return "\n".join(lines) + "\n"


def _rate(events: int, epochs: int, epoch_sec: float) -> dict[str, Any]:
    minutes = epochs * epoch_sec / 60
    return {
        "minutes": rnd(minutes, 2),
        "events": events,
        "eventsPerMinute": rnd(events / minutes, 3) if epochs else None,
    }


def _detect(
    d: _Detector,
    edf: EdfFile,
    channel: int,
    named: bool,
    hypnogram: tuple[np.ndarray, str, int, bool] | None,
    epoch_sec: float,
    out: object,
) -> dict[str, Any]:
    """Search one channel of an open EDF. ``hypnogram`` holds the stages, the file's id, the epochs
    past the recording's end and whether a machine made it."""
    target = output_path(edf.path, out, d.suffix, d.tool)
    label = usable_channel(edf, channel)
    fs, n = edf.header.fs(channel), edf.n_epochs(epoch_sec)
    spe = edf.samples_per_epoch(channel, epoch_sec)
    if n * epoch_sec < MIN_SEC:
        raise LocalToolError(f"{edf.name} is too short: at least {MIN_SEC:g} seconds are needed.")
    if n * spe > MAX_SAMPLES:
        raise LocalToolError(
            f"{label} holds {n * spe / 1e6:.0f} million samples; one call takes at most "
            f"{MAX_SAMPLES / 1e6:.0f} million. Search one night at a time, or a copy made with "
            "preprocess and resample_hz alone (no filter)."
        )

    x, at_limit = read_uv(edf, channel, epoch_sec)
    good = q.assess(x, fs, epoch_sec, at_limit=at_limit)
    classes = np.asarray(good["classes"])
    dead = np.isin(classes, ("flat", "railed"))
    if dead.all():
        raise _bad_channel(label, classes)
    stages = None if hypnogram is None else hypnogram[0]
    wanted = np.ones(n, dtype=bool) if stages is None else np.isin(stages, d.stages)
    searched = wanted & ~dead
    names = ", ".join(STAGES[k] for k in d.stages)
    if not searched.any():
        raise LocalToolError(
            f"There is nothing to search: {label} is flat or railed in every {names} epoch."
            if wanted.any()
            else f"There is nothing to search: the hypnogram has no {names} epoch."
        )
    x = _bridge(x, dead, spe)
    _check_amplitude(x, label, dead)

    rows, version = run_yasa(d.function, x, fs, np.repeat(searched, spe), d.settings)

    notes = []
    if hypnogram is None:
        notes.append(
            "No hypnogram was given, so the whole recording was searched, wake and REM included. "
            f"Pass hypnogram_path to search only {names}."
        )
    elif hypnogram[3]:
        notes.append("The hypnogram is a machine's, not a scorer's: its first line says so.")
    if dead.any():
        notes.append(
            f"{int(dead.sum())} of {n} epochs of {label} are flat or railed. They were left out of "
            f"{d.dead_left_out_of}."
        )
    suspect = int((searched & (classes == "suspect")).sum())
    if suspect > 0.1 * searched.sum():
        notes.append(
            f"{suspect} of the {int(searched.sum())} searched epochs are suspect "
            "(check_signal_quality says which); events there are less reliable."
        )

    where = "the whole recording" if stages is None else names
    head = (
        f"Machine detection: YASA {version} {d.function}, {d.summary}, outliers kept, searched "
        f"{where}. Not a human scoring."
    )
    result: dict[str, Any] = {
        "recordingId": content_id(edf.path),
        "detector": {
            "kind": "machine",
            "tool": "YASA",
            "version": version,
            "method": d.function,
        },
        "settings": dict(d.shown),
        "channel": {
            "index": channel + 1,
            "label": label,
            "sampleRateHz": rnd(fs, 4),
            "chosenBy": "caller" if named else "default",
            "epochsNotOk": n - good["counts"]["ok"],
        },
        "hypnogram": None,
        "epochSec": epoch_sec,
        "epochs": n,
        "epochsFlatOrRailed": int(dead.sum()),
        "searched": {
            "stages": None if stages is None else [STAGES[k] for k in d.stages],
            "epochs": int(searched.sum()),
            **_rate(len(rows), int(searched.sum()), epoch_sec),
        },
    }
    if hypnogram is not None and stages is not None:
        result["hypnogram"] = {
            "fileId": hypnogram[1],
            "extraEpochsIgnored": hypnogram[2],
            "machine": hypnogram[3],
        }
        # The epoch holding an event's midpoint gives its stage, as in compare_events.
        middle = [int((r["Start"] + r["Duration"] / 2) // epoch_sec) for r in rows]
        at = np.where(searched, stages, UNSCORED)[middle] if rows else np.zeros(0, dtype=int)
        result["byStage"] = {
            STAGES[k]: _rate(int((at == k).sum()), int((searched & (stages == k)).sum()), epoch_sec)
            for k in d.stages
        }

    def mean(measure: str, places: int) -> float | None:
        return rnd(float(np.mean([r[measure] for r in rows])), places) if rows else None

    result["mean"] = {key: mean(*measure) for key, measure in d.means.items()}
    write_new(target, _csv(head, d.label, rows, d.columns), d.tool)
    result.update(output=display_name(target), outputId=content_id(target), notes=notes)
    return json_safe(result)


def detect_spindles(
    edf: EdfFile,
    channel: int,
    named: bool,
    hypnogram: tuple[np.ndarray, str, int, bool] | None,
    *,
    epoch_sec: float,
    band: tuple[float, float],
    out: object,
) -> dict[str, Any]:
    """Search one channel of an open EDF for spindles (arguments as in :func:`_detect`)."""
    low, high = band
    if not (BAND_RANGE[0] <= low and high <= BAND_RANGE[1] and high - low >= MIN_BAND_HZ):
        raise LocalToolError(
            f"low_hz and high_hz must lie between {BAND_RANGE[0]:g} and {BAND_RANGE[1]:g} Hz, "
            f"with high_hz at least {MIN_BAND_HZ:g} Hz above low_hz. Default: 12 and 15."
        )
    s = SPINDLE_SETTINGS
    broad, duration, gap, thresh = (
        s[k] for k in ("freq_broad", "duration", "min_distance", "thresh")
    )
    spindles = _Detector(
        tool="detect_spindles",
        function="spindles_detect",
        label="spindle",
        suffix=SPINDLE_SUFFIX,
        stages=SEARCHED,
        settings={"freq_sp": band, **s},
        shown={
            "bandHz": list(band),
            "broadBandHz": list(broad),
            "durationSec": list(duration),
            "minDistanceMs": gap,
            "thresholds": {
                "relPower": thresh["rel_pow"],
                "correlation": thresh["corr"],
                "rms": thresh["rms"],
            },
            "removeOutliers": s["remove_outliers"],
        },
        summary=(
            f"{low:g}-{high:g} Hz, broad band {broad[0]}-{broad[1]} Hz, duration "
            f"{duration[0]}-{duration[1]} s, min distance {gap} ms, thresholds rel_pow "
            f"{thresh['rel_pow']} corr {thresh['corr']} rms {thresh['rms']}"
        ),
        columns=SPINDLE_COLUMNS,
        means={
            "durationSec": ("Duration", 3),
            "amplitudeUv": ("Amplitude", 2),
            "frequencyHz": ("Frequency", 2),
        },
        dead_left_out_of="the threshold, the search and the searched minutes",
    )
    result = _detect(spindles, edf, channel, named, hypnogram, epoch_sec, out)
    if result["searched"]["epochs"] * epoch_sec / 60 < SHORT_MINUTES:
        result["notes"].append(
            f"Under {SHORT_MINUTES:g} minutes were searched. YASA sets a threshold from the "
            "searched signal itself, so it rests on little here."
        )
    return result


def detect_slow_waves(
    edf: EdfFile,
    channel: int,
    named: bool,
    hypnogram: tuple[np.ndarray, str, int, bool] | None,
    *,
    epoch_sec: float,
    out: object,
) -> dict[str, Any]:
    """Search one channel of an open EDF for slow waves (arguments as in :func:`_detect`)."""
    s = SLOW_WAVE_SETTINGS
    band, negative, positive, trough, peak, ptp = (
        list(s[k]) for k in ("freq_sw", "dur_neg", "dur_pos", "amp_neg", "amp_pos", "amp_ptp")
    )
    slow_waves = _Detector(
        tool="detect_slow_waves",
        function="sw_detect",
        label="slow_wave",
        suffix="_yasa_slow_waves.csv",
        stages=SLOW_WAVE_SEARCHED,
        settings=s,
        shown={
            "bandHz": band,
            "negativeDurationSec": negative,
            "positiveDurationSec": positive,
            "amplitudeLimitsUv": {"trough": trough, "peak": peak, "peakToPeak": ptp},
            "removeOutliers": s["remove_outliers"],
        },
        summary=(
            f"{band[0]}-{band[1]} Hz, negative half-wave {negative[0]}-{negative[1]} s, positive "
            f"half-wave {positive[0]}-{positive[1]} s, trough {trough[0]}-{trough[1]} uV, peak "
            f"{peak[0]}-{peak[1]} uV, peak to peak {ptp[0]}-{ptp[1]} uV"
        ),
        columns=SLOW_WAVE_COLUMNS,
        means={
            "durationSec": ("Duration", 3),
            "troughUv": ("ValNegPeak", 2),
            "peakUv": ("ValPosPeak", 2),
            "peakToPeakUv": ("PTP", 2),
            "slopeUvPerSec": ("Slope", 2),
            "frequencyHz": ("Frequency", 2),
        },
        dead_left_out_of="the search and the searched minutes",
    )
    result = _detect(slow_waves, edf, channel, named, hypnogram, epoch_sec, out)
    result["notes"].append(
        f"YASA's slow-wave limits are fixed: {ptp[0]} to {ptp[1]} uV peak to peak, {trough[0]} to "
        f"{trough[1]} uV for the trough and {peak[0]} to {peak[1]} uV for the peak. So the count "
        "depends on the channel, its reference and its scale. Compare counts only between "
        "recordings made the same way."
    )
    if reference_first(edf.header.labels[channel]):
        result["notes"].append(
            f"{result['channel']['label']} is labelled with its reference first, so its polarity "
            "is the opposite of the usual one: a trough here is a positive half-wave at the scalp. "
            "The signal was not flipped. Choose a channel with the scalp site first if there is "
            "one."
        )
    return result
