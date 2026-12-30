"""What the tools built on YASA share: the add-on check, the choice and reading of a channel, and
writing one new file. A message names the task or the tool that was called.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import sys

import numpy as np

from ..install import INSTALL_YASA
from .edf import EdfFile
from .errors import LocalToolError
from .labels import guess_type, safe_label, to_microvolts
from .report import display_name

#: YASA needs a sample rate above this.
MIN_RATE_HZ = 80.0
INSTALL = INSTALL_YASA
REINSTALL = INSTALL.replace("install", "install --reinstall", 1)
RESTART = "Restart the agent session."
MIN_PYTHON = (3, 11)

CENTRAL = ("C4", "C3", "CZ")
_MASTOID = ("A1", "A2", "M1", "M2")
_REFERENCE = ("", "REF", "LE", "AVG", "AV", "AR")
#: Labels that say chin, then labels that say EMG and nothing about where. Any other EMG (a leg,
#: an arm, a side) is never picked: the model would take it for a chin.
_CHIN = re.compile(r"CHIN|SUBMENT|MENTALIS", re.IGNORECASE)
_PLAIN_EMG = re.compile(
    r"^(EMG[\s_]+)?EMG([\s_-]?\d)?[+-]?(\s?[-/]\s?EMG([\s_-]?\d)?[+-]?)?$", re.IGNORECASE
)


def need_addon(task: str) -> None:
    """Raise the error a person sees when YASA is not installed. ``task`` is what needs it."""
    if importlib.util.find_spec("yasa") is None:
        old = (
            f" It needs Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or later, and this copy runs on "
            f"{sys.version_info[0]}.{sys.version_info[1]}."
            if sys.version_info[:2] < MIN_PYTHON
            else ""
        )
        raise LocalToolError(
            f"{task} needs the YASA add-on, which is not installed (about 430 MB)."
            f"{old} Install it with `{INSTALL}`, then restart the agent session.",
            code="addon_required",
            how_to_fix=(INSTALL, RESTART),
        )


def _core(label: str) -> str:
    """A label without its type: ``EEG C4-M1`` gives ``C4-M1``."""
    return re.sub(r"^(EEG|EOG|EMG)[\s_:-]+", "", label.strip(), flags=re.IGNORECASE).strip()


def _sites(label: str) -> tuple[list[str], list[str]]:
    """The parts of a label in upper case, and those that name a scalp site."""
    parts = [part.strip().upper() for part in re.split(r"[-:/|]", _core(label))]
    return parts, [s for s in parts if s not in _MASTOID and s not in _REFERENCE]


def site(label: str) -> str:
    """The recording site of a label: ``EEG C4-M1`` gives ``C4``, and so does ``M1-C4``.

    A mastoid only when no scalp site is named: ``M1``, ``M1-M2``, ``A1-Ref``, ``REF-A1``.
    """
    parts, scalp = _sites(label)
    return (scalp or [s for s in parts if s in _MASTOID] or parts)[0]


def reference_first(label: str) -> bool:
    """Whether a label names its reference before its scalp site: ``M1-C4`` has the opposite
    polarity to ``C4-M1``."""
    parts, scalp = _sites(label)
    return bool(scalp and parts[0]) and parts[0] != scalp[0]


def default_channel(edf: EdfFile, kind: str) -> tuple[int | None, str | None]:
    """The channel used when none was named, and a note when one was passed over.

    A central EEG first, never a mastoid alone, and at one site a channel whose label does not name
    the reference first; the first EOG; an EMG only when its label says
    chin or says nothing about where it sits.
    """
    h = edf.header
    typed = [
        i
        for i in h.signal_indices
        if guess_type(h.labels[i]) == kind and to_microvolts(h.units[i]) is not None
    ]
    if kind == "eeg":
        typed = [i for i in typed if site(h.labels[i]) not in _MASTOID]
        typed.sort(key=lambda i: _rank(site(h.labels[i]), CENTRAL))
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
    if kind == "eeg" and fast:
        same = [i for i in fast if site(h.labels[i]) == site(h.labels[fast[0]])]
        return min(same, key=lambda i: reference_first(h.labels[i])), None
    return (fast[0] if fast else None), None


def _rank(name: str, order: tuple[str, ...]) -> int:
    return order.index(name) if name in order else len(order)


def usable_channel(edf: EdfFile, i: int) -> str:
    """The label of channel ``i``, which must be a voltage sampled fast enough for YASA."""
    h = edf.header
    label = safe_label(h.labels[i], i + 1)
    if to_microvolts(h.units[i]) is None:
        raise LocalToolError(f"{label} is not a voltage channel (its unit is not V, mV or uV).")
    if h.fs(i) <= MIN_RATE_HZ:
        raise LocalToolError(
            f"{label} is sampled at {h.fs(i):g} Hz. YASA needs more than {MIN_RATE_HZ:g} Hz."
        )
    return label


def read_uv(edf: EdfFile, i: int, epoch_sec: float) -> tuple[np.ndarray, np.ndarray]:
    """Channel ``i`` in µV over its whole epochs, and which samples sit at the file's digital
    minimum or maximum."""
    h = edf.header
    scale = to_microvolts(h.units[i]) or 1.0
    parts, limits = [], []
    for _, _, blocks in edf.iter_epoch_blocks([i], epoch_sec):
        d = blocks[i].reshape(-1)
        parts.append(h.to_physical(i, d) * scale)
        limits.append((d == h.dig_min[i]) | (d == h.dig_max[i]))
    return np.concatenate(parts).astype(np.float64), np.concatenate(limits)


def output_path(src: str, out: object, suffix: str, tool: str) -> str:
    """Where ``tool`` writes: ``out``, or the input's name with ``suffix`` next to the input."""
    default = os.path.splitext(os.path.basename(src))[0] + suffix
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
            f"{name} already exists. {tool} never replaces a file; pass another out, or "
            "move that file first."
        )
    if not os.path.isdir(os.path.dirname(os.path.abspath(target))):
        raise LocalToolError(f"The folder for {name} does not exist. Create it first.")
    return target


def write_new(target: str, text: str, tool: str) -> None:
    """Create ``target``, which must not exist. A write that fails leaves nothing behind."""
    name = display_name(target)
    failed = LocalToolError(
        f"{name} could not be written. Check the free space and the folder's permissions."
    )
    try:
        f = open(target, "x", encoding="utf-8", newline="\n")  # noqa: SIM115
    except FileExistsError:
        raise LocalToolError(f"{name} already exists. {tool} never replaces a file.") from None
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
