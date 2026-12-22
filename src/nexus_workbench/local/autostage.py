"""Automatic sleep staging of a local EDF with YASA, an optional add-on.

YASA (Vallat & Walker, eLife 2021, doi 10.7554/eLife.70092) and its trained models are
installed with ``nexus-workbench[yasa]``. Nothing is downloaded when the tool runs. The
result is a machine's hypnogram: the file and the reply both say which tool, version and model
made it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import math
import os
import re
import sys
import warnings
from typing import Any

import numpy as np

from ..install import INSTALL_YASA
from . import quality as q
from .edf import EdfFile
from .errors import LocalToolError
from .labels import guess_type, safe_label, to_microvolts
from .report import content_id, display_name, json_safe, pct, rnd
from .staging import STAGES, UNSCORED

#: YASA stages 30 s epochs only.
EPOCH_SEC = 30.0
#: YASA needs a sample rate above this.
MIN_RATE_HZ = 80.0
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

INSTALL = INSTALL_YASA
REINSTALL = INSTALL.replace("install", "install --reinstall", 1)
RESTART = "Restart the agent session."
MIN_PYTHON = (3, 11)

#: Stage names as YASA writes them, in the order of ``STAGES``.
_YASA_STAGES = ("WAKE", "N1", "N2", "N3", "REM")
_CENTRAL = ("C4", "C3", "CZ")
_MASTOID = ("A1", "A2", "M1", "M2")
_REFERENCE = ("", "REF", "LE", "AVG", "AV", "AR")
#: Labels that say chin, then labels that say EMG and nothing about where. Any other EMG (a leg,
#: an arm, a side) is never picked: the model would take it for a chin.
_CHIN = re.compile(r"CHIN|SUBMENT|MENTALIS", re.IGNORECASE)
_PLAIN_EMG = re.compile(
    r"^(EMG[\s_]+)?EMG([\s_-]?\d)?[+-]?(\s?[-/]\s?EMG([\s_-]?\d)?[+-]?)?$", re.IGNORECASE
)
_OPENMP = re.compile(r"lib(g|i)?omp", re.IGNORECASE)


def need_yasa() -> None:
    """Raise the one error a person sees when the add-on is missing or cannot start."""
    if importlib.util.find_spec("yasa") is None:
        old = (
            f" It needs Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or later, and this copy runs on "
            f"{sys.version_info[0]}.{sys.version_info[1]}."
            if sys.version_info[:2] < MIN_PYTHON
            else ""
        )
        raise LocalToolError(
            "Automatic staging needs the YASA add-on, which is not installed (about 430 MB)."
            f"{old} Install it with `{INSTALL}`, then restart the agent session.",
            code="addon_required",
            how_to_fix=(INSTALL, RESTART),
        )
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


def _core(label: str) -> str:
    """A label without its type: ``EEG C4-M1`` gives ``C4-M1``."""
    return re.sub(r"^(EEG|EOG|EMG)[\s_:-]+", "", label.strip(), flags=re.IGNORECASE).strip()


def _site(label: str) -> str:
    """The recording site of a label: ``EEG C4-M1`` gives ``C4``, and so does ``M1-C4``.

    A mastoid only when no scalp site is named: ``M1``, ``M1-M2``, ``A1-Ref``.
    """
    sites = [part.strip().upper() for part in re.split(r"[-:/|]", _core(label))]
    scalp = [s for s in sites if s not in _MASTOID and s not in _REFERENCE]
    return (scalp or sites)[0]


def default_channel(edf: EdfFile, kind: str) -> tuple[int | None, str | None]:
    """The channel used when none was named, and a note when one was passed over.

    A central EEG first, never a mastoid alone; the first EOG; an EMG only when its label says
    chin or says nothing about where it sits.
    """
    h = edf.header
    typed = [
        i
        for i in h.signal_indices
        if guess_type(h.labels[i]) == kind and to_microvolts(h.units[i]) is not None
    ]
    if kind == "eeg":
        typed = [i for i in typed if _site(h.labels[i]) not in _MASTOID]
        typed.sort(key=lambda i: _rank(_site(h.labels[i]), _CENTRAL))
    elif kind == "emg":
        chin = [i for i in typed if _CHIN.search(h.labels[i])]
        plain = [i for i in typed if _PLAIN_EMG.match(h.labels[i].strip())]
        if typed and not (chin or plain):
            return None, (
                "The EMG was left out: no channel is labelled as a chin EMG. If one is, pass it "
                "as emg."
            )
        typed = chin + plain
    fast = [i for i in typed if h.fs(i) > MIN_RATE_HZ]
    if typed and not fast:
        return None, (
            f"The {kind.upper()} was left out: it is sampled at {h.fs(typed[0]):g} Hz, and YASA "
            f"needs more than {MIN_RATE_HZ:g} Hz."
        )
    return (fast[0] if fast else None), None


def _rank(site: str, order: tuple[str, ...]) -> int:
    return order.index(site) if site in order else len(order)


def _read_uv(edf: EdfFile, i: int) -> np.ndarray:
    """Channel ``i`` in µV over its whole epochs."""
    scale = to_microvolts(edf.header.units[i]) or 1.0
    parts = [
        edf.header.to_physical(i, blocks[i]).reshape(-1) * scale
        for _, _, blocks in edf.iter_epoch_blocks([i], EPOCH_SEC)
    ]
    return np.concatenate(parts).astype(np.float64)


def _output_path(src: str, out: object) -> str:
    """Where to write: ``out``, or ``<name>_yasa_stages.csv`` next to the input."""
    default = os.path.splitext(os.path.basename(src))[0] + DEFAULT_SUFFIX
    if out is None:
        target = os.path.join(os.path.dirname(src), default)
    elif isinstance(out, str) and out.strip():
        target = os.path.expanduser(out.strip())
        if os.path.isdir(target):
            target = os.path.join(target, default)
    else:
        raise LocalToolError("out must be a path to a new .csv file, or left out.")
    name = display_name(target)
    if not target.lower().endswith(".csv"):
        raise LocalToolError(f"{name} must end in .csv.")
    if os.path.lexists(target):
        raise LocalToolError(
            f"{name} already exists. stage_sleep never replaces a file; pass another out, or "
            "move that file first."
        )
    if not os.path.isdir(os.path.dirname(os.path.abspath(target))):
        raise LocalToolError(f"The folder for {name} does not exist. Create it first.")
    return target


def _write_new(target: str, text: str) -> None:
    """Create ``target``, which must not exist. A write that fails leaves nothing behind."""
    name = display_name(target)
    failed = LocalToolError(
        f"{name} could not be written. Check the free space and the folder's permissions."
    )
    try:
        f = open(target, "x", encoding="utf-8", newline="\n")  # noqa: SIM115
    except FileExistsError:
        raise LocalToolError(f"{name} already exists. stage_sleep never replaces a file.") from None
    except OSError:
        raise failed from None
    try:
        with f:
            f.write(text)
    except BaseException as exc:
        with contextlib.suppress(OSError):
            os.unlink(target)
        if isinstance(exc, OSError):
            raise failed from None
        raise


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
    target = _output_path(edf.path, out)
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
        label = safe_label(h.labels[i], i + 1)
        if to_microvolts(h.units[i]) is None:
            raise LocalToolError(f"{label} is not a voltage channel (its unit is not V, mV or uV).")
        if h.fs(i) <= MIN_RATE_HZ:
            raise LocalToolError(
                f"{label} is sampled at {h.fs(i):g} Hz. YASA needs more than {MIN_RATE_HZ:g} Hz."
            )
        x = _read_uv(edf, i)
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
    if eeg is not None and _site(h.labels[eeg]) not in _CENTRAL:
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
    _write_new(target, _csv(codes, proba, version, model))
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
