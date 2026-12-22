"""Measure stage_sleep against the human scoring of public Sleep-EDF nights.

Usage:
    uv run --extra yasa python scripts/staging_accuracy.py <folder>

The folder holds nights of the Sleep Cassette part of Sleep-EDF Expanded, from
https://physionet.org/content/sleep-edfx/1.0.0/ : SC4001E0-PSG.edf, SC4001EC-Hypnogram.edf and
so on. It uses the first night of subjects 0 to 7 and prints one row per night, then the table
in docs/tools.md. CI does not run it. Nothing in the folder is changed.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from importlib import metadata
from pathlib import Path

import numpy as np

from nexus_workbench.local import api
from nexus_workbench.local.edf import EdfFile, OutSignal, write_edf

EPOCH = 30
WAKE_EACH_SIDE = 60  # epochs: 30 minutes
STAGES = {"W": "W", "1": "N1", "2": "N2", "3": "N3", "4": "N3", "R": "R"}


def human_stages(path: Path, n: int) -> np.ndarray:
    """The scoring as one stage per epoch, ``?`` where there is none."""
    import mne  # noqa: PLC0415  (comes with YASA)

    notes = mne.read_annotations(str(path))
    stages = np.full(n, "?", dtype="<U2")
    for onset, duration, text in zip(notes.onset, notes.duration, notes.description, strict=True):
        stage = STAGES.get(text.removeprefix("Sleep stage "), "?")
        stages[int(onset // EPOCH) : int((onset + duration) // EPOCH)] = stage
    return stages


def one_night(psg: Path, work: Path) -> dict[str, float]:
    name = psg.name[:6]
    scoring = next(psg.parent.glob(f"{name}*-Hypnogram.edf"))
    with EdfFile(str(psg)) as edf:
        h = edf.header
        stages = human_stages(scoring, edf.n_epochs(EPOCH))
        asleep = np.flatnonzero(~np.isin(stages, ["W", "?"]))
        first = max(0, int(asleep[0]) - WAKE_EACH_SIDE)
        last = min(len(stages), int(asleep[-1]) + 1 + WAKE_EACH_SIDE)
        signals = []
        for i in h.signal_indices:
            fs = h.fs(i)
            if fs < 100:  # the 1 Hz channels, the EMG among them
                continue
            x = h.to_physical(i, edf.read_signal(i))
            signals.append(
                OutSignal(
                    label=h.labels[i],
                    data=x[int(first * EPOCH * fs) : int(last * EPOCH * fs)],
                    fs=fs,
                    unit=h.units[i],
                    phys_min=h.phys_min[i],
                    phys_max=h.phys_max[i],
                )
            )
    night, human, machine = (str(work / f"{name}{end}") for end in (".edf", ".csv", "_yasa.csv"))
    write_edf(night, signals, record_sec=float(EPOCH))
    rows = "".join(f"{k},{stage}\n" for k, stage in enumerate(stages[first:last]))
    Path(human).write_text("epoch,stage\n" + rows, encoding="utf-8")

    staged = api.stage_sleep(night, out=machine)
    agreement = api.compare_hypnograms(human, machine)
    slept = [api.sleep_statistics(f)["totalSleepMin"] for f in (human, machine)]
    row = {"Kappa": agreement["kappa"]}
    row |= {f"F1, {stage}": v["f1"] for stage, v in agreement["perStage"].items()}
    row["Total sleep time, difference in minutes"] = slept[1] - slept[0]
    used = ", ".join(c["label"] for c in staged["channels"].values() if c)
    print(name, used, {k: round(v, 2) for k, v in row.items()}, flush=True)
    return row


def main() -> int:
    parser = argparse.ArgumentParser(description="Measure stage_sleep on public Sleep-EDF nights.")
    parser.add_argument("folder", type=Path)
    folder = parser.parse_args().folder
    nights = sorted(folder.glob("SC40[0-7]1E0-PSG.edf"))
    if len(nights) != 8:
        print(f"Found {len(nights)} of the 8 nights in {folder}.", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as work:
        rows = [one_night(psg, Path(work)) for psg in nights]
    print(f"\nYASA {metadata.version('yasa')}\n")
    print("| Against the human scoring | Mean | Lowest | Highest |\n|---|---|---|---|")
    for name in rows[0]:
        values = [r[name] for r in rows]
        digits = 0 if "minutes" in name else 2
        cells = (f"{v:.{digits}f}" for v in (np.mean(values), min(values), max(values)))
        print(f"| {name} | " + " | ".join(cells) + " |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
