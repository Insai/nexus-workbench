"""Automatic sleep staging of a local EDF with YASA, an optional add-on.

YASA (Vallat & Walker, eLife 2021, doi 10.7554/eLife.70092) and its trained models are
installed with ``nexus-workbench[yasa]``. Nothing is downloaded when the tool runs. The
result is a machine's hypnogram: the file and the reply both say which tool, version and model
made it.
"""

from __future__ import annotations

import contextlib
import math
import re
import sys
import warnings
from typing import Any

import numpy as np

from . import quality as q
from .addon import (
    CENTRAL,
    REINSTALL,
    RESTART,
    need_addon,
    output_path,
    read_uv,
    site,
    usable_channel,
    write_new,
)
from .edf import EdfFile
from .errors import LocalToolError
from .labels import safe_label
from .report import content_id, display_name, json_safe, pct, rnd
from .staging import STAGES, UNSCORED

#: YASA stages 30 s epochs only.
EPOCH_SEC = 30.0
#: The rate YASA works at.
YASA_RATE_HZ = 100.0
#: YASA's own minimum for a result it calls reliable.
MIN_EPOCHS = 10
#: Below this a recording is called short: the models learned from whole nights.
SHORT_EPOCHS = 480
#: Longest recording staged in one call.
MAX_EPOCHS = 5760
#: An epoch whose most likely stage is less probable than this counts as low confidence.
LOW_CONFIDENCE = 0.5
DEFAULT_SUFFIX = "_yasa_stages.csv"

#: Most samples read in one call, over all channels (a night of 3 channels at 512 Hz fits).
MAX_SAMPLES = 75_000_000

#: Stage names as YASA writes them, in the order of ``STAGES``.
_YASA_STAGES = ("WAKE", "N1", "N2", "N3", "REM")
_OPENMP = re.compile(r"lib(g|i)?omp", re.IGNORECASE)


def need_yasa() -> None:
    """Raise the one error a person sees when the add-on is missing or cannot start."""
    need_addon("Automatic staging")
    # YASA loads LightGBM only when it stages, and LightGBM needs a system library that its
    # package does not bring. Without this check the failure would look like a bad recording.
    try:
        _import_lightgbm()
    except (ImportError, OSError) as exc:
        broken = (
            "The YASA add-on is installed but cannot start: LightGBM, which it uses, did not load"
        )
        end = ", then restart the agent session. The recording is not the problem."
        if not _OPENMP.search(str(exc)):
            raise LocalToolError(
                f"{broken}. Install the add-on again with `{REINSTALL}`{end}",
                code="addon_required",
                how_to_fix=(REINSTALL, RESTART),
            ) from None
        fix = {
            "darwin": "brew install libomp",
            "linux": "sudo apt-get install libgomp1",
        }.get(sys.platform)
        raise LocalToolError(
            f"{broken}, because this computer lacks the OpenMP library. "
            + (f"Install it with `{fix}`" if fix else "Install OpenMP for this system")
            + end,
            code="addon_required",
            how_to_fix=(fix, RESTART) if fix else (RESTART,),
        ) from None


def _import_lightgbm() -> None:
    with contextlib.redirect_stdout(sys.stderr):
        import lightgbm  # noqa: F401, PLC0415


def _metadata(age: object, sex: object) -> dict[str, int] | None:
    """YASA's optional participant data. Its models take both or neither."""
    if age is None and sex is None:
        return None
    if age is None or sex is None:
        raise LocalToolError("Give both age and sex, or neither: YASA's models use them together.")
    try:
        years = math.nan if isinstance(age, bool) else float(age)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        years = math.nan
    if not 1 <= years < 120:
        raise LocalToolError("age must be a number of years, at least 1 and under 120.")
    if sex not in ("female", "male"):
        raise LocalToolError('sex must be "female" or "male".')
    return {"age": int(years), "male": int(sex == "male")}


def run_yasa(
    signals: dict[str, tuple[np.ndarray, float]], metadata: dict[str, int] | None
) -> tuple[np.ndarray, np.ndarray, str, str]:
    """Stage codes, probabilities ``(epochs, stages)``, YASA's version and the model's name.

    ``signals`` maps ``eeg``, ``eog`` and ``emg`` to samples in µV and their rate.
    """
    # Libraries here may print or warn; stdout belongs to the MCP protocol.
    with contextlib.redirect_stdout(sys.stderr), warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import mne  # noqa: PLC0415
        import yasa  # noqa: PLC0415

        rates = {fs for _, fs in signals.values()}
        data = {k: x for k, (x, _) in signals.items()}
        rate = rates.pop() if len(rates) == 1 else YASA_RATE_HZ
        if rates:  # one Raw has one rate; resample as YASA itself does
            for k, (x, fs) in signals.items():
                if fs != rate:
                    data[k] = mne.filter.resample(x, up=rate, down=fs, npad="auto", verbose=False)
            shortest = min(x.size for x in data.values())
            data = {k: x[:shortest] for k, x in data.items()}
        kinds = list(data)
        info = mne.create_info(kinds, rate, ch_types=kinds, verbose=False)
        raw = mne.io.RawArray(np.stack([data[k] for k in kinds]) * 1e-6, info, verbose=False)
        staging = yasa.SleepStaging(
            raw,
            eeg_name="eeg",
            eog_name="eog" if "eog" in data else None,
            emg_name="emg" if "emg" in data else None,
            metadata=metadata,
        )
        hyp = staging.predict()
        proba = hyp.proba[list(_YASA_STAGES)].to_numpy(dtype=float)
        codes = np.array([_YASA_STAGES.index(str(s)) for s in hyp.hypno], dtype=int)
    model = "+".join(
        ["eeg", *[k for k in ("eog", "emg") if k in data], *(["demo"] * bool(metadata))]
    )
    return codes, proba, str(yasa.__version__), model


def _csv(codes: np.ndarray, proba: np.ndarray, version: str, model: str) -> str:
    lines = [
        f"# Machine staging: YASA {version}, model {model}, 30 s epochs. Not a human scoring.",
        "epoch,stage,confidence," + ",".join(f"p_{s}" for s in STAGES),
    ]
    for e, (c, p) in enumerate(zip(codes, proba, strict=True)):
        if c == UNSCORED:
            lines.append(f"{e},?," + "," * len(STAGES))
        else:
            lines.append(f"{e},{STAGES[c]},{p.max():.3f}," + ",".join(f"{v:.3f}" for v in p))
    return "\n".join(lines) + "\n"


def stage_sleep(
    edf: EdfFile,
    chosen: dict[str, int | None],
    named: dict[str, bool],
    notes: list[str],
    *,
    age: object,
    sex: object,
    out: object,
) -> dict[str, Any]:
    """Stage an open EDF. ``chosen`` maps each kind to a channel index or ``None``."""
    h = edf.header
    meta = _metadata(age, sex)
    target = output_path(edf.path, out, DEFAULT_SUFFIX, "stage_sleep")
    n = edf.n_epochs(EPOCH_SEC)
    if n < MIN_EPOCHS:
        raise LocalToolError(
            f"{edf.name} is {h.duration_sec / 60:g} minutes long. YASA needs at least "
            f"{MIN_EPOCHS * EPOCH_SEC / 60:g} minutes, and its models learned from whole nights."
        )
    if n > MAX_EPOCHS:
        raise LocalToolError(
            f"{edf.name} is longer than {MAX_EPOCHS * EPOCH_SEC / 3600:g} hours. Stage one night "
            "at a time."
        )
    samples = sum(int(h.fs(i) * EPOCH_SEC) * n for i in chosen.values() if i is not None)
    if samples > MAX_SAMPLES:
        raise LocalToolError(
            f"These channels hold {samples / 1e6:.0f} million samples; one call takes at most "
            f"{MAX_SAMPLES / 1e6:.0f} million. Leave out the EOG or EMG, or stage a copy made "
            "with preprocess and resample_hz alone (no filter)."
        )
    dead = np.zeros(n, dtype=bool)
    signals: dict[str, tuple[np.ndarray, float]] = {}
    rows: dict[str, dict[str, Any] | None] = {"eeg": None, "eog": None, "emg": None}
    for kind, i in chosen.items():
        if i is None:
            continue
        label = usable_channel(edf, i)
        x, _ = read_uv(edf, i, EPOCH_SEC)
        good = q.assess(x, h.fs(i), EPOCH_SEC, amplitude_rules=kind != "emg")
        if good["overall"] in ("flat", "railed"):
            if named[kind] or kind == "eeg":
                raise LocalToolError(
                    f"{label} is {good['overall']} for the whole recording, so it cannot be "
                    f"staged from. Choose another {kind} channel."
                )
            notes.append(f"{label} was left out: it is {good['overall']} for the whole recording.")
            continue
        if kind == "eeg":
            dead = np.isin(good["classes"], ("flat", "railed"))
        bad = n - good["counts"]["ok"]
        signals[kind] = (x, h.fs(i))
        rows[kind] = {
            "index": i + 1,
            "label": label,
            "sampleRateHz": rnd(h.fs(i), 4),
            "chosenBy": "caller" if named[kind] else "default",
            "epochsNotOk": bad,
        }
        if bad / n > 0.1:
            notes.append(
                f"{bad} of {n} epochs of {label} are not ok (check_signal_quality says which); "
                "stages there are less reliable."
            )
    eeg = chosen["eeg"]
    if eeg is not None and site(h.labels[eeg]) not in CENTRAL:
        notes.append(
            "The EEG channel is not a standard central site (C4, C3 or Cz). YASA's models learned "
            "from central channels, so check the stages against a scorer first."
        )
    if n < SHORT_EPOCHS:
        notes.append(
            f"The recording is {n * EPOCH_SEC / 3600:.1f} hours. YASA's models learned from whole "
            "nights and are less reliable on naps and parts of a night."
        )

    if dead.all():
        raise LocalToolError(
            f"{safe_label(h.labels[eeg], eeg + 1) if eeg is not None else 'The EEG'} is flat or "
            "railed in every epoch, so it cannot be staged from. Choose another eeg channel."
        )

    codes, proba, version, model = run_yasa(signals, meta)
    if codes.size != n:
        raise LocalToolError(f"YASA returned {codes.size} epochs for a recording of {n}.")
    # With no EEG in an epoch, YASA would stage rounding noise. Say so rather than guess.
    codes = np.where(dead, UNSCORED, codes)
    if dead.any():
        notes.append(
            f"{int(dead.sum())} epochs have a flat or railed EEG and were left unscored (?)."
        )
    confidence = proba.max(axis=1)
    scored = confidence[~dead]
    write_new(target, _csv(codes, proba, version, model), "stage_sleep")
    return json_safe(
        {
            "recordingId": content_id(edf.path),
            "stager": {"kind": "machine", "tool": "YASA", "version": version, "model": model},
            "epochSec": EPOCH_SEC,
            "epochs": n,
            "epochsUnscored": int(dead.sum()),
            "channels": rows,
            "stages": {
                name: {
                    "epochs": int((codes == c).sum()),
                    "minutes": rnd(float((codes == c).sum()) * EPOCH_SEC / 60, 2),
                    "pctOfRecording": pct(int((codes == c).sum()), n),
                    "meanConfidence": (
                        rnd(float(confidence[codes == c].mean()), 3) if (codes == c).any() else None
                    ),
                }
                for c, name in enumerate(STAGES)
            },
            "confidence": {
                "mean": rnd(float(scored.mean()), 3),
                "lowThreshold": LOW_CONFIDENCE,
                "lowEpochs": int((scored < LOW_CONFIDENCE).sum()),
            },
            "output": display_name(target),
            "outputId": content_id(target),
            "notes": notes,
        }
    )
