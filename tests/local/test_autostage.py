"""stage_sleep, detect_spindles and detect_slow_waves: what surrounds YASA, with a stand-in for it,
and YASA itself when installed."""

from __future__ import annotations

import csv
import importlib.util
import inspect
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from nexus_workbench.local import addon, api, autostage, detect
from nexus_workbench.local.edf import OutSignal, write_edf
from nexus_workbench.local.errors import LocalToolError
from nexus_workbench.local.formats import read_hypnogram
from nexus_workbench.local.sample import make_sample_night

HAS_YASA = importlib.util.find_spec("yasa") is not None


@pytest.fixture(scope="module")
def night(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return make_sample_night(str(tmp_path_factory.mktemp("night")), hours=1.0, seed=0)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Stand in for YASA: N2 everywhere, 0.6 sure; the first epoch W, 0.4 sure."""
    calls: list[dict[str, Any]] = []

    def run(signals: Any, metadata: Any) -> Any:
        calls.append({"signals": signals, "metadata": metadata})
        x, fs = signals["eeg"]
        n = round(x.size / fs / 30)
        codes = np.full(n, 2)
        proba = np.tile([0.1, 0.1, 0.6, 0.1, 0.1], (n, 1))
        codes[0], proba[0] = 0, [0.4, 0.3, 0.1, 0.1, 0.1]
        return codes, proba, "9.9.9", "+".join(signals)

    monkeypatch.setattr(autostage, "need_yasa", lambda: None)
    monkeypatch.setattr(autostage, "run_yasa", run)
    return calls


def edf_with(
    path: Path,
    labels: list[str],
    *,
    fs: int = 100,
    minutes: int = 6,
    unit: str = "uV",
    rates: list[int] | None = None,
    data: list[np.ndarray] | None = None,
    phys: float = 500.0,
) -> str:
    rng = np.random.default_rng(0)
    signals = []
    for k, label in enumerate(labels):
        rate = rates[k] if rates else fs
        x = data[k] if data else rng.standard_normal(rate * 60 * minutes) * 20
        signals.append(
            OutSignal(label=label, unit=unit, data=x, fs=rate, phys_min=-phys, phys_max=phys)
        )
    write_edf(str(path), signals, record_sec=1.0)
    return str(path)


def test_writes_a_hypnogram_the_other_tools_read(
    night: dict[str, Any], fake: list[dict[str, Any]], tmp_path: Path
) -> None:
    out = tmp_path / "stages.csv"
    r = api.stage_sleep(night["edf"], out=str(out))
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# Machine staging: YASA 9.9.9, model eeg+eog+emg")
    codes, first = read_hypnogram(text)
    assert first == "epoch_index" and codes.size == r["epochs"] == 120
    assert codes[0] == 0 and codes[1] == 2
    assert r["stager"] == {
        "kind": "machine",
        "tool": "YASA",
        "version": "9.9.9",
        "model": "eeg+eog+emg",
    }
    assert r["output"] == "stages.csv"
    assert r["confidence"]["lowEpochs"] == 1
    assert api.compare_hypnograms(night["hypnogram"], str(out))["epochsTotal"] == 120
    assert str(tmp_path) not in json.dumps(r)


def test_default_channels_and_microvolts(
    night: dict[str, Any], fake: list[dict[str, Any]], tmp_path: Path
) -> None:
    r = api.stage_sleep(night["edf"], out=str(tmp_path / "a.csv"))
    assert [r["channels"][k]["label"] for k in ("eeg", "eog", "emg")] == [
        "C4-M1",
        "E1-M2",
        "Chin1-Chin2",
    ]
    assert r["channels"]["eeg"]["chosenBy"] == "default"
    eeg, fs = fake[0]["signals"]["eeg"]
    assert fs == 100 and 5 < np.median(np.abs(eeg)) < 100  # microvolts, not volts


def test_an_epoch_without_eeg_is_unscored(
    night: dict[str, Any], fake: list[dict[str, Any]], tmp_path: Path
) -> None:
    """YASA would stage rounding noise there."""
    out = tmp_path / "a.csv"
    r = api.stage_sleep(night["edf"], out=str(out))
    codes, _ = read_hypnogram(out.read_text(encoding="utf-8"))
    spans = api.check_signal_quality(night["edf"], channels=["C4-M1"])["badSpans"]
    flat = np.zeros(120, dtype=bool)
    for s in spans:
        if s["class"] in ("flat", "railed"):
            flat[int(s["startSec"] // 30) : int(s["endSec"] // 30)] = True
    assert flat.any()
    assert np.array_equal(codes < 0, flat)
    assert r["epochsUnscored"] == flat.sum()
    assert sum(s["epochs"] for s in r["stages"].values()) == 120 - flat.sum()
    assert any("left unscored" in n for n in r["notes"])


def test_channels_can_be_named_or_left_out(
    night: dict[str, Any], fake: list[dict[str, Any]], tmp_path: Path
) -> None:
    r = api.stage_sleep(night["edf"], eeg=1, eog="none", emg="none", out=str(tmp_path / "a.csv"))
    assert r["channels"]["eeg"]["index"] == 1
    assert r["channels"]["eeg"]["chosenBy"] == "caller"
    assert r["channels"]["eog"] is None and r["channels"]["emg"] is None
    assert set(fake[0]["signals"]) == {"eeg"}
    with pytest.raises(LocalToolError, match="different channels"):
        api.stage_sleep(night["edf"], eeg=1, eog=1, out=str(tmp_path / "b.csv"))


@pytest.mark.parametrize(
    ("labels", "eeg"),
    [
        (["F3-M2", "C3-M2"], 2),
        (["C3-M2", "C4-M1"], 2),
        (["M1", "M2", "F3", "F4"], 3),
        (["EEG-F3", "EEG-C4"], 2),
        (["EEG A1", "EEG O1"], 2),
        (["M1-M2", "F3-M2"], 2),
        (["EEG A1-A2", "A1-Ref", "EEG M1:Ref", "F4"], 4),
        (["F3-M2", "A2-C4"], 2),
        (["REF-A1", "AVG-M2", "F3-M2"], 3),
        (["M1-C4", "C4-M1"], 2),
        (["C4-M1", "M1-C4"], 1),
        (["M2-F3", "O1-M2", "F3-M2"], 3),
        (["M1-C4", "C3-M2"], 1),  # another site does not count: C4 still comes first
        (["M2-F3", "F4-M1"], 1),
    ],
)
def test_the_default_eeg(
    fake: list[dict[str, Any]], tmp_path: Path, labels: list[str], eeg: int
) -> None:
    r = api.stage_sleep(edf_with(tmp_path / "n.edf", labels))
    assert r["channels"]["eeg"]["index"] == eeg
    assert r["output"] == "n_yasa_stages.csv"


@pytest.mark.parametrize(
    ("labels", "emg"),
    [
        (["EMG L", "EMG R", "Chin1-Chin2"], 4),
        (["EMG PLML", "EMG Chin"], 3),
        (["EMG1", "Chin1"], 3),
        (["EMG 1"], 2),
        (["EMG-1"], 2),
        (["EMG submental"], 2),
        (["EMG"], 2),
        (["EMG1-EMG2"], 2),
        (["EMG LLEG", "EMG1"], 3),
        (["EMG L", "EMG R"], None),
        (["EMG PLM1"], None),
        (["EMG TA-L"], None),
        (["EMG calf"], None),
        (["EMG arm"], None),
        (["EMG LLEG"], None),
        (["LAT", "RAT"], None),
    ],
)
def test_the_default_emg_is_a_chin_or_none(
    fake: list[dict[str, Any]], tmp_path: Path, labels: list[str], emg: int | None
) -> None:
    r = api.stage_sleep(edf_with(tmp_path / "n.edf", ["C3-M2", *labels]))
    row = r["channels"]["emg"]
    assert (row["index"] if row else None) == emg
    assert any("no channel is labelled as a chin" in n for n in r["notes"]) is (emg is None)


def test_a_slow_channel_is_left_out_and_said(fake: list[dict[str, Any]], tmp_path: Path) -> None:
    edf = edf_with(tmp_path / "n.edf", ["C3-M2", "E1-M2"], rates=[100, 50])
    r = api.stage_sleep(edf)
    assert r["channels"]["eog"] is None
    assert any("EOG was left out: it is sampled at 50 Hz" in n for n in r["notes"])


def test_a_slow_chin_gives_way_to_a_plain_emg(fake: list[dict[str, Any]], tmp_path: Path) -> None:
    edf = edf_with(tmp_path / "n.edf", ["C3-M2", "EMG Chin", "EMG1"], rates=[100, 50, 100])
    assert api.stage_sleep(edf)["channels"]["emg"]["index"] == 3


def test_a_reference_alone_is_never_the_default_eeg(
    fake: list[dict[str, Any]], tmp_path: Path
) -> None:
    edf = edf_with(tmp_path / "n.edf", ["REF-A1", "AVG-M2"])
    with pytest.raises(LocalToolError, match="^No EEG channel"):
        api.stage_sleep(edf)


def test_no_eeg_is_not_explained_by_another_channel(
    fake: list[dict[str, Any]], tmp_path: Path
) -> None:
    edf = edf_with(tmp_path / "n.edf", ["E1-M2", "EMG arm"])
    with pytest.raises(LocalToolError, match="^No EEG channel"):
        api.stage_sleep(edf)


def test_a_flat_default_channel_is_left_out_but_a_named_one_is_refused(
    fake: list[dict[str, Any]], tmp_path: Path
) -> None:
    n = 100 * 60 * 6
    rng = np.random.default_rng(0)
    edf = edf_with(
        tmp_path / "n.edf", ["C3-M2", "E1-M2"], data=[rng.standard_normal(n) * 20, np.zeros(n)]
    )
    r = api.stage_sleep(edf, out=str(tmp_path / "a.csv"))
    assert r["channels"]["eog"] is None
    assert any("E1-M2 was left out: it is flat" in note for note in r["notes"])
    with pytest.raises(LocalToolError, match="E1-M2 is flat for the whole recording"):
        api.stage_sleep(edf, eog="E1-M2", out=str(tmp_path / "b.csv"))


def test_an_eeg_bad_in_every_epoch_is_refused(fake: list[dict[str, Any]], tmp_path: Path) -> None:
    """Flat for one half and at the rails for the other: neither word fits the whole channel."""
    half = 100 * 60 * 3
    data = np.concatenate([np.zeros(half), np.where(np.arange(half) % 1000 < 500, 500.0, -500.0)])
    edf = edf_with(tmp_path / "n.edf", ["C3-M2"], data=[data])
    with pytest.raises(LocalToolError, match="in every epoch"):
        api.stage_sleep(edf)
    assert not fake and not (tmp_path / "n_yasa_stages.csv").exists()


def test_large_emg_bursts_do_not_make_the_emg_bad(
    fake: list[dict[str, Any]], tmp_path: Path
) -> None:
    """The amplitude rules of the quality check are for EEG and EOG."""
    n = 100 * 60 * 6
    rng = np.random.default_rng(0)
    loud = np.clip(rng.standard_normal(n) * 400, -1900, 1900)
    edf = edf_with(
        tmp_path / "n.edf", ["C3-M2", "Chin1"], data=[rng.standard_normal(n) * 20, loud], phys=2000
    )
    assert api.stage_sleep(edf)["channels"]["emg"]["epochsNotOk"] == 0


def test_a_channel_that_is_not_central_is_said(fake: list[dict[str, Any]], tmp_path: Path) -> None:
    r = api.stage_sleep(edf_with(tmp_path / "n.edf", ["my device"]), eeg=1)
    assert r["channels"]["eeg"]["label"] == "ch1"
    assert "my device" not in json.dumps(r)
    assert any("not a standard central site" in n for n in r["notes"])
    assert any("whole nights" in n for n in r["notes"])


@pytest.mark.parametrize(
    ("kwargs", "edf_kwargs", "message"),
    [
        ({}, {"fs": 64}, "No EEG channel could be picked"),
        ({"eeg": 1}, {"fs": 64}, "needs more than 80 Hz"),
        ({"eeg": 1}, {"unit": "%"}, "not a voltage channel"),
        ({}, {"minutes": 4}, "at least 5 minutes"),
        ({"age": 40}, {}, "both age and sex"),
        ({"age": 400, "sex": "male"}, {}, "under 120"),
        ({"age": 0.5, "sex": "male"}, {}, "at least 1"),
        ({"age": 40, "sex": "x"}, {}, '"female" or "male"'),
        ({"out": "x.txt"}, {}, "must end in .csv"),
    ],
)
def test_refusals(
    fake: list[dict[str, Any]],
    tmp_path: Path,
    kwargs: dict[str, Any],
    edf_kwargs: dict[str, Any],
    message: str,
) -> None:
    edf = edf_with(tmp_path / "n.edf", ["C3-M2"], **edf_kwargs)
    with pytest.raises(LocalToolError, match=message):
        api.stage_sleep(edf, **kwargs)
    assert not fake and sorted(p.name for p in tmp_path.iterdir()) == ["n.edf"]


def test_never_replaces_a_file(fake: list[dict[str, Any]], tmp_path: Path) -> None:
    edf = edf_with(tmp_path / "n.edf", ["C3-M2"])
    mine = tmp_path / "n_yasa_stages.csv"
    mine.write_text("my scoring")
    with pytest.raises(LocalToolError, match="already exists"):
        api.stage_sleep(edf)
    assert mine.read_text() == "my scoring" and not fake


def test_age_and_sex_reach_the_model(fake: list[dict[str, Any]], tmp_path: Path) -> None:
    edf = edf_with(tmp_path / "n.edf", ["C3-M2"])
    r = api.stage_sleep(edf, age=41.5, sex="female")
    assert fake[0]["metadata"] == {"age": 41, "male": 0}
    assert "41" not in json.dumps({k: v for k, v in r.items() if k not in ("outputId", "stages")})


def test_the_missing_add_on_is_one_plain_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(LocalToolError) as caught:
        api.stage_sleep(str(tmp_path / "n.edf"))
    assert caught.value.code == "addon_required"
    assert caught.value.how_to_fix[0] == addon.INSTALL
    assert addon.INSTALL in caught.value.message


@pytest.mark.parametrize(
    ("platform", "command"),
    [
        ("darwin", "brew install libomp"),
        ("linux", "sudo apt-get install libgomp1"),
        ("win32", None),
    ],
)
def test_a_missing_system_library_does_not_blame_the_recording(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str, command: str | None
) -> None:
    def broken() -> None:
        raise OSError(f"Library not loaded: @rpath/libomp.dylib, from {tmp_path}")

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(autostage, "_import_lightgbm", broken)
    monkeypatch.setattr(autostage.sys, "platform", platform)
    with pytest.raises(LocalToolError, match="recording is not the problem") as caught:
        api.stage_sleep(str(tmp_path / "n.edf"))
    assert caught.value.code == "addon_required"
    assert caught.value.how_to_fix == ((command,) if command else ()) + (autostage.RESTART,)
    assert str(tmp_path) not in caught.value.message


def test_another_lightgbm_failure_is_not_called_openmp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def broken() -> None:
        raise ImportError("No module named 'lightgbm.basic'")

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(autostage, "_import_lightgbm", broken)
    with pytest.raises(LocalToolError) as caught:
        api.stage_sleep(str(tmp_path / "n.edf"))
    assert "OpenMP" not in caught.value.message
    assert caught.value.how_to_fix == (autostage.REINSTALL, autostage.RESTART)
    assert "uv tool install --reinstall" in autostage.REINSTALL


def test_a_failed_write_leaves_nothing_behind(fake: list[dict[str, Any]], tmp_path: Path) -> None:
    out = tmp_path / "a.csv"
    with pytest.raises(UnicodeEncodeError):
        addon.write_new(str(out), "W\n" * 10_000 + "\ud800", "stage_sleep")
    assert not out.exists()
    out.write_text("mine")
    with pytest.raises(LocalToolError, match="already exists. stage_sleep never"):
        addon.write_new(str(out), "W", "stage_sleep")
    assert out.read_text() == "mine"


def test_confidence_leaves_out_the_unscored_epochs(
    night: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = np.zeros(120, dtype=bool)
    for s in api.check_signal_quality(night["edf"], channels=["C4-M1"])["badSpans"]:
        dead[int(s["startSec"] // 30) : int(s["endSec"] // 30)] = True
    proba = np.where(dead[:, None], [[0.2] * 5], [[0, 0, 0.8, 0.2, 0]])
    monkeypatch.setattr(autostage, "need_yasa", lambda: None)
    monkeypatch.setattr(autostage, "run_yasa", lambda s, m: (np.full(120, 2), proba, "9", "eeg"))
    r = api.stage_sleep(night["edf"], out=str(tmp_path / "a.csv"))
    assert dead.any() and r["confidence"] == {"mean": 0.8, "lowThreshold": 0.5, "lowEpochs": 0}


def test_a_wrong_number_of_epochs_from_yasa_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(autostage, "need_yasa", lambda: None)
    monkeypatch.setattr(
        autostage, "run_yasa", lambda s, m: (np.full(11, 2), np.full((11, 5), 0.2), "9", "eeg")
    )
    with pytest.raises(LocalToolError, match="11 epochs for a recording of 12"):
        api.stage_sleep(edf_with(tmp_path / "n.edf", ["C3-M2"]))
    assert not (tmp_path / "n_yasa_stages.csv").exists()


def test_limits_on_length_and_samples(
    fake: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    edf = edf_with(tmp_path / "n.edf", ["C3-M2"])
    monkeypatch.setattr(autostage, "MAX_EPOCHS", 11)
    with pytest.raises(LocalToolError, match="one night at a time"):
        api.stage_sleep(edf)
    monkeypatch.setattr(autostage, "MAX_EPOCHS", 12)
    monkeypatch.setattr(autostage, "MAX_SAMPLES", 35_999)
    with pytest.raises(LocalToolError, match="million samples"):
        api.stage_sleep(edf)
    assert not fake


def test_a_discontinuous_recording_is_refused(fake: list[dict[str, Any]], tmp_path: Path) -> None:
    edf = Path(edf_with(tmp_path / "n.edf", ["C3-M2"]))
    raw = bytearray(edf.read_bytes())
    raw[192:236] = b"EDF+D".ljust(44)
    edf.write_bytes(bytes(raw))
    with pytest.raises(LocalToolError, match="discontinuous"):
        api.stage_sleep(str(edf))
    assert not fake


@pytest.mark.skipif(not HAS_YASA, reason="the yasa extra is not installed")
def test_yasa_itself_on_the_synthetic_night(night: dict[str, Any], tmp_path: Path) -> None:
    """Same stages as YASA called directly, away from the epochs with no EEG."""
    import mne  # noqa: PLC0415
    import yasa  # noqa: PLC0415

    out = tmp_path / "a.csv"
    r = api.stage_sleep(night["edf"], out=str(out))
    codes, _ = read_hypnogram(out.read_text(encoding="utf-8"))
    assert r["stager"]["version"] == yasa.__version__
    raw = mne.io.read_raw_edf(night["edf"], preload=True, verbose=False)
    names = {k: raw.ch_names[v["index"] - 1] for k, v in r["channels"].items()}
    direct = yasa.SleepStaging(
        raw, names["eeg"], eog_name=names["eog"], emg_name=names["emg"]
    ).predict()
    want = np.array([("WAKE", "N1", "N2", "N3", "REM").index(str(s)) for s in direct.hypno])
    scored = codes >= 0
    assert np.mean(codes[scored] == want[scored]) >= 0.99


@pytest.mark.skipif(not HAS_YASA, reason="the yasa extra is not installed")
def test_yasa_takes_channels_at_different_rates(night: dict[str, Any]) -> None:
    rng = np.random.default_rng(0)
    signals = {
        "eeg": (rng.standard_normal(256 * 600) * 20, 256.0),
        "emg": (rng.standard_normal(200 * 600) * 5, 200.0),
    }
    codes, proba, _, model = autostage.run_yasa(signals, {"age": 40, "male": 1})
    assert codes.shape == (20,) and proba.shape == (20, 5) and model == "eeg+emg+demo"
    assert np.allclose(proba.sum(axis=1), 1, atol=1e-6)


@pytest.mark.skipif(not HAS_YASA, reason="the yasa extra is not installed")
def test_nothing_reaches_stdout(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """stdout belongs to the MCP protocol, whatever a library prints."""
    import yasa  # noqa: PLC0415

    real = yasa.SleepStaging

    def loud(*args: Any, **kwargs: Any) -> Any:
        print("a library that prints")
        return real(*args, **kwargs)

    monkeypatch.setattr(yasa, "SleepStaging", loud)
    x = np.random.default_rng(0).standard_normal(100 * 600) * 20
    autostage.run_yasa({"eeg": (x, 100.0)}, None)
    out, err = capsys.readouterr()
    assert out == "" and "a library that prints" in err


# -- detect_spindles and detect_slow_waves -------------------------------------------------

needs_yasa = pytest.mark.skipif(not HAS_YASA, reason="the yasa extra is not installed")
both = pytest.mark.parametrize("tool", [api.detect_spindles, api.detect_slow_waves])
#: Planted spindles: one second long, every 20 s, alternately at 12.5 and 14.5 Hz.
SPINDLE_UV = 60.0
#: Planted slow waves: half a second down to the trough and back, then half a second up.
TROUGH_UV, PEAK_UV = -120.0, 80.0


def waxing_sigma(minutes: int = 40) -> np.ndarray:
    """13 Hz at 100 Hz sampling whose size drifts. Only the threshold YASA takes from the recording
    itself decides where an event starts and ends, so any change of that threshold shows."""
    rng = np.random.default_rng(2)
    t = np.arange(100 * 60 * minutes) / 100
    size = np.abs(np.interp(t, np.arange(0, 60 * minutes, 0.5), rng.standard_normal(120 * minutes)))
    return 8 * size * np.sin(2 * np.pi * 13 * t) + rng.standard_normal(t.size) * 0.5


def eeg_with_spindles(fs: int = 100, minutes: int = 40, amplitude: float = SPINDLE_UV) -> Any:
    """Synthetic EEG in µV (slow waves, a little fast noise) and its spindles (onset, Hz)."""
    rng = np.random.default_rng(1)
    phases = rng.random(140)
    n = fs * 60 * minutes
    t = np.arange(n) / fs
    x = rng.standard_normal(n) * 2
    for k, phase in enumerate(phases):  # 1 to 8 Hz
        x += np.sin(2 * np.pi * ((1 + k / 20) * t + phase))
    planted = [(on + 7.3, (12.5, 14.5)[k % 2]) for k, on in enumerate(range(0, minutes * 60, 20))]
    for on, hz in planted:
        a = round(on * fs)
        shape = np.sin(2 * np.pi * hz * np.arange(fs) / fs) * np.hanning(fs)
        x[a : a + fs] += amplitude * shape
    return x, planted


def eeg_with_slow_waves(fs: int = 100, minutes: int = 12) -> tuple[np.ndarray, list[float]]:
    """A little noise in µV with a planted slow wave every 20 s, and their onsets."""
    x = np.random.default_rng(1).standard_normal(fs * 60 * minutes) * 2
    onsets = [k * 20 + 7.3 for k in range(minutes * 3)]
    wave = np.sin(2 * np.pi * np.arange(fs) / fs)
    for on in onsets:
        a = round(on * fs)
        x[a : a + fs] -= np.where(wave > 0, -TROUGH_UV, PEAK_UV) * wave
    return x, onsets


def one_channel(
    path: Path,
    x: np.ndarray,
    fs: int = 100,
    unit: str = "uV",
    scale: float = 1,
    label: str = "C4-M1",
) -> str:
    write_edf(str(path), [OutSignal(label, x * scale, fs, unit, -500 * scale, 500 * scale)])
    return str(path)


def events_in(path: Path) -> list[dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# Machine detection: YASA ") and "Not a human scoring" in lines[0]
    return list(csv.DictReader(lines[1:]))


@needs_yasa
@pytest.mark.parametrize(("unit", "scale"), [("uV", 1), ("V", 1e-6)])
@pytest.mark.parametrize("fs", [100, 256, 512])
def test_planted_spindles_are_found(tmp_path: Path, fs: int, unit: str, scale: float) -> None:
    x, planted = eeg_with_spindles(fs, minutes=12)
    out = tmp_path / "found.csv"
    r = api.detect_spindles(one_channel(tmp_path / "n.edf", x, fs, unit, scale), out=str(out))
    rows = events_in(out)
    assert len(rows) == len(planted) == r["searched"]["events"]
    for row, (on, hz) in zip(rows, planted, strict=True):
        start, length = float(row["onset_sec"]), float(row["duration_sec"])
        assert on - 0.1 < start < on + 0.5 and 0.5 < length < 1.2
        assert start + length / 2 == pytest.approx(on + 0.5, abs=0.15)
        assert float(row["frequency_hz"]) == pytest.approx(hz, abs=0.4)
        assert float(row["amplitude_filtered_uv"]) == pytest.approx(2 * SPINDLE_UV, rel=0.15)
    assert r["searched"]["minutes"] == 12 and r["searched"]["eventsPerMinute"] == 3
    assert r["mean"]["frequencyHz"] == pytest.approx(13.5, abs=0.2)
    assert r["mean"]["amplitudeUv"] == pytest.approx(2 * SPINDLE_UV, rel=0.2)


@needs_yasa
@pytest.mark.parametrize(("unit", "scale"), [("uV", 1), ("V", 1e-6)])
@pytest.mark.parametrize("fs", [100, 256, 512])
def test_planted_slow_waves_are_found(tmp_path: Path, fs: int, unit: str, scale: float) -> None:
    x, planted = eeg_with_slow_waves(fs, minutes=6)
    out = tmp_path / "found.csv"
    r = api.detect_slow_waves(one_channel(tmp_path / "n.edf", x, fs, unit, scale), out=str(out))
    rows = events_in(out)
    assert len(rows) == len(planted) == r["searched"]["events"]
    for row, on in zip(rows, planted, strict=True):
        v = {k: float(c) for k, c in row.items() if k != "label"}
        assert row["label"] == "slow_wave"
        assert v["onset_sec"] == pytest.approx(on, abs=0.1)
        assert v["trough_sec"] == pytest.approx(on + 0.25, abs=0.06)  # the negative half first
        assert v["mid_crossing_sec"] == pytest.approx(on + 0.5, abs=0.06)
        assert v["peak_sec"] == pytest.approx(on + 0.75, abs=0.06)
        assert v["trough_uv"] == pytest.approx(TROUGH_UV, rel=0.15)
        assert v["peak_uv"] == pytest.approx(PEAK_UV, rel=0.15)
        assert v["peak_to_peak_uv"] == pytest.approx(v["peak_uv"] - v["trough_uv"], abs=0.002)
        assert v["frequency_hz"] == pytest.approx(1 / v["duration_sec"], abs=0.002)
    assert r["searched"]["minutes"] == 6 and r["searched"]["eventsPerMinute"] == 3
    assert r["mean"]["troughUv"] == pytest.approx(TROUGH_UV, rel=0.15)
    assert r["settings"]["amplitudeLimitsUv"] == {
        "trough": [40, 200],
        "peak": [10, 150],
        "peakToPeak": [75, 350],
    }
    assert any("75 to 350 uV peak to peak, 40 to 200 uV for the trough" in n for n in r["notes"])
    # Six minutes is short for spindles only: no slow-wave limit comes from the recording.
    assert not any("threshold" in n or "Under" in n for n in r["notes"])


@needs_yasa
def test_a_reversed_label_is_said_and_the_signal_is_not_flipped(tmp_path: Path) -> None:
    x, _ = eeg_with_slow_waves(minutes=6)
    found = {}
    for label in ("C4-M1", "M1-C4"):
        out = tmp_path / f"{label}.csv"
        edf = one_channel(tmp_path / f"{label}.edf", x, label=label)
        for eeg in (None, label):
            r = api.detect_slow_waves(edf, eeg=eeg, out=str(out))
            said = [n for n in r["notes"] if "labelled with its reference first" in n]
            assert len(said) == (label == "M1-C4")
            found[label] = out.read_bytes()
            out.unlink()
    assert found["C4-M1"] == found["M1-C4"]


@needs_yasa
def test_slow_waves_in_dead_epochs_and_other_stages_are_left_out(tmp_path: Path) -> None:
    """20 s epochs, one slow wave in each: only N2 and N3 with a signal are searched."""
    x, _ = eeg_with_slow_waves(minutes=12)
    x[:20_000] = 0.0  # the first ten epochs
    stages = ["W", "N1", "N2", "N3", "N3", "R"] * 6
    hyp, out = tmp_path / "hyp.txt", tmp_path / "a.csv"
    hyp.write_text("\n".join(stages))
    edf = one_channel(tmp_path / "n.edf", x)
    r = api.detect_slow_waves(edf, hypnogram_path=str(hyp), epoch_sec=20, out=str(out))
    assert r["searched"]["stages"] == ["N2", "N3"]
    assert {k: v["events"] for k, v in r["byStage"].items()} == {"N2": 4, "N3": 9}
    assert {v["eventsPerMinute"] for v in r["byStage"].values()} == {3}
    where = [int(float(e["onset_sec"]) // 20) for e in events_in(out)]
    assert where == [k for k, s in enumerate(stages) if k >= 10 and s in ("N2", "N3")]
    assert any("left out of the search and the searched minutes" in n for n in r["notes"])
    hyp.write_text("N1\n" * 36)
    with pytest.raises(LocalToolError, match="no N2, N3 epoch"):
        api.detect_slow_waves(edf, hypnogram_path=str(hyp), epoch_sec=20, out=str(out) + ".csv")


def test_a_wave_whose_midpoint_was_not_searched_is_in_the_total_but_in_no_stage(
    no_yasa: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """YASA keeps a wave by its trough and positive peak; its stage here comes from its midpoint."""
    x = np.random.default_rng(1).standard_normal(100 * 30 * 6) * 20
    x[120 * 100 : 150 * 100] = 0.0  # the fifth epoch is N2 but flat, so it is not searched
    hyp, out = tmp_path / "hyp.txt", tmp_path / "a.csv"
    hyp.write_text("W\nN2\nW\nN2\nN2\nN3\n")
    # Trough after 0.15 s, positive peak after 0.55 s, midpoint after 0.65 s. The first wave has
    # its peak at 59.95 s in N2 and its midpoint at 60.05 s in W, the second the same at 120 s
    # with the flat N2 epoch after it. The third is wholly in N3.
    starts = [59.4, 119.4, 160.0]
    measures = dict.fromkeys(detect.SLOW_WAVE_COLUMNS, 1.0)
    rows = [
        {**measures, "Start": s, "NegPeak": s + 0.15, "PosPeak": s + 0.55, "Duration": 1.3}
        for s in starts
    ]
    monkeypatch.setattr(detect, "run_yasa", lambda *args: (rows, "9.9.9"))
    edf = one_channel(tmp_path / "n.edf", x)
    r = api.detect_slow_waves(edf, hypnogram_path=str(hyp), out=str(out))
    assert r["epochsFlatOrRailed"] == 1 and r["searched"]["epochs"] == 3
    assert r["searched"]["events"] == 3
    assert [float(e["onset_sec"]) for e in events_in(out)] == starts
    assert {k: v["events"] for k, v in r["byStage"].items()} == {"N2": 0, "N3": 1}


@needs_yasa
@pytest.mark.parametrize("kind", ["flat", "railed"])
def test_a_dead_stretch_changes_nothing_else(tmp_path: Path, kind: str) -> None:
    """The same events and minutes as when a hypnogram cuts that stretch out of the good file."""
    x = waxing_sigma()
    a, b = 10 * 60, 25 * 60
    broken = x.copy()
    square = np.where(np.arange((b - a) * 100) % 1000 < 500, 500.0, -500.0)
    broken[a * 100 : b * 100] = 0.0 if kind == "flat" else square
    hyp = tmp_path / "hyp.txt"
    hyp.write_text("".join("?\n" if a <= e * 30 < b else "N2\n" for e in range(80)))
    one, two = tmp_path / "one.csv", tmp_path / "two.csv"
    dead = api.detect_spindles(one_channel(tmp_path / "bad.edf", broken), out=str(one))
    cut = api.detect_spindles(
        one_channel(tmp_path / "good.edf", x), hypnogram_path=str(hyp), out=str(two)
    )

    def away(path: Path) -> np.ndarray:
        times = [(float(r["onset_sec"]), float(r["duration_sec"])) for r in events_in(path)]
        return np.array([t for t in times if not a - 5 < t[0] < b + 5])

    # Equal to one sample: the filters still see the edge of the stretch, which moves the
    # threshold by a hair. A threshold with the stretch in it changes most events.
    assert len(away(one)) == len(away(two)) > 200
    assert np.abs(away(one) - away(two)).max() < 0.011
    assert dead["searched"]["minutes"] == cut["searched"]["minutes"] == 25
    assert dead["epochsFlatOrRailed"] == 30 and cut["epochsFlatOrRailed"] == 0
    assert any("30 of 80 epochs of C4-M1 are flat or railed" in n for n in dead["notes"])


def refused(tool: Any, tmp_path: Path, x: np.ndarray, message: str, **edf: Any) -> None:
    with pytest.raises(LocalToolError, match=message) as caught:
        tool(one_channel(tmp_path / "n.edf", x, **edf))
    assert caught.value.code == "local_file"
    assert [p.name for p in tmp_path.iterdir()] == ["n.edf"]


@needs_yasa
@both
def test_a_flat_channel_is_an_error(tool: Any, tmp_path: Path) -> None:
    refused(tool, tmp_path, np.zeros(100 * 600), "C4-M1 is flat in every epoch")


@needs_yasa
@both
def test_a_railed_channel_is_an_error(tool: Any, tmp_path: Path) -> None:
    x = np.where(np.arange(100 * 600) % 1000 < 500, 500.0, -500.0)
    refused(tool, tmp_path, x, "C4-M1 is railed in every epoch")


@needs_yasa
@both
@pytest.mark.parametrize(
    ("unit", "scale", "what"),
    [("uV", 1e-3, "flat"), ("uV", 1e-6, "flat"), ("mV", 1, "railed"), ("V", 1, "railed")],
)
def test_a_wrong_unit_is_an_error(
    tool: Any, tmp_path: Path, unit: str, scale: float, what: str
) -> None:
    x = eeg_with_spindles(minutes=10)[0] + eeg_with_slow_waves(minutes=10)[0]
    refused(tool, tmp_path, x, f"{what} in every epoch.*unit in the file", unit=unit, scale=scale)


@needs_yasa
def test_dead_epochs_are_those_of_the_quality_check(tmp_path: Path) -> None:
    """Three seconds at the file's own limit make an epoch railed there, so here too."""
    x, _ = eeg_with_spindles(minutes=10)
    x[6100:6400] = 500.0
    edf = one_channel(tmp_path / "n.edf", x)
    assert api.check_signal_quality(edf)["channels"][0]["counts"]["railed"] == 1
    r = api.detect_spindles(edf)
    assert r["epochsFlatOrRailed"] == 1 and r["searched"]["minutes"] == 9.5


@needs_yasa
@both
def test_a_mostly_dead_channel_is_an_error(tool: Any, tmp_path: Path) -> None:
    """YASA would skip it and return the same as for no events."""
    x, _ = eeg_with_spindles(minutes=40)
    x[100 * 60 :] = 0.0
    refused(tool, tmp_path, x, "78 of 80 epochs are flat or railed")


@needs_yasa
@both
def test_no_events_is_zero_and_a_readable_file(
    tool: Any, tmp_path: Path, night: dict[str, Any]
) -> None:
    x, _ = eeg_with_spindles(amplitude=0)
    out = tmp_path / "none.csv"
    r = tool(one_channel(tmp_path / "n.edf", x), out=str(out))
    assert r["searched"]["events"] == 0 and r["searched"]["eventsPerMinute"] == 0
    assert {"durationSec", "frequencyHz"} < set(r["mean"]) and set(r["mean"].values()) == {None}
    assert events_in(out) == []
    assert api.compare_events(night["eventsReference"], str(out))["candidate"] == 0


@needs_yasa
@pytest.mark.parametrize("machine", [True, False])
def test_a_hypnogram_limits_the_search(tmp_path: Path, machine: bool) -> None:
    """20 s epochs, one spindle in each: only N1, N2 and N3 are searched and counted."""
    x, planted = eeg_with_spindles(minutes=20)
    stages = ["W", "N1", "N2", "N2", "N3", "R"] * 10
    hyp = tmp_path / "hyp.csv"
    first = "# Machine staging: YASA 0.8.1\n" if machine else ""
    hyp.write_text(first + "stage\n" + "\n".join(stages) + "\n")
    out = tmp_path / "a.csv"
    edf = one_channel(tmp_path / "n.edf", x)
    r = api.detect_spindles(edf, hypnogram_path=str(hyp), epoch_sec=20, out=str(out))
    assert r["searched"]["stages"] == ["N1", "N2", "N3"]
    assert r["searched"]["minutes"] == pytest.approx(40 * 20 / 60, abs=0.01)
    assert {k: v["events"] for k, v in r["byStage"].items()} == {"N1": 10, "N2": 20, "N3": 10}
    assert {v["eventsPerMinute"] for v in r["byStage"].values()} == {3}
    assert {stages[int(float(e["onset_sec"]) // 20)] for e in events_in(out)} == {"N1", "N2", "N3"}
    assert r["hypnogram"]["machine"] is machine
    assert any("a machine's, not a scorer's" in n for n in r["notes"]) is machine
    assert not any("No hypnogram" in n for n in r["notes"])
    hyp.write_text("W\n" * 60)
    with pytest.raises(LocalToolError, match="no N1, N2, N3 epoch"):
        api.detect_spindles(edf, hypnogram_path=str(hyp), epoch_sec=20, out=str(tmp_path / "b.csv"))


@needs_yasa
def test_the_reported_settings_are_yasas_defaults() -> None:
    import yasa  # noqa: PLC0415

    defaults = {k: p.default for k, p in inspect.signature(yasa.spindles_detect).parameters.items()}
    assert defaults["freq_sp"] == (12, 15) and defaults["include"] == detect.SEARCHED
    own = {k: v for k, v in detect.SPINDLE_SETTINGS.items() if k != "thresh"}
    assert own == {k: defaults[k] for k in own}
    assert str(detect.SPINDLE_SETTINGS["thresh"]) in (yasa.spindles_detect.__doc__ or "")
    for x in (waxing_sigma(10), eeg_with_spindles(minutes=10)[0]):
        everywhere = np.ones(x.size, dtype=bool)
        ours, _ = detect.run_yasa("spindles_detect", x, 100.0, everywhere, detect.SPINDLE_SETTINGS)
        plain, _ = detect.run_yasa("spindles_detect", x, 100.0, everywhere, {})
        assert ours == plain and ours


@needs_yasa
def test_the_reported_slow_wave_settings_are_yasas_defaults() -> None:
    import yasa  # noqa: PLC0415

    defaults = {k: p.default for k, p in inspect.signature(yasa.sw_detect).parameters.items()}
    assert defaults["include"] == detect.SLOW_WAVE_SEARCHED and defaults["coupling"] is False
    assert {k: defaults[k] for k in detect.SLOW_WAVE_SETTINGS} == detect.SLOW_WAVE_SETTINGS


#: A fresh interpreter in which LightGBM cannot load, nothing can connect and YASA prints.
ALONE = """
import socket, sys
from nexus_workbench.local import api, detect
assert "yasa" not in sys.modules
sys.modules["lightgbm"] = None
def refuse(*args, **kwargs): raise AssertionError("network")
socket.socket.connect = socket.getaddrinfo = refuse
import yasa
real = yasa.spindles_detect
def loud(*args, **kwargs):
    print("a library that prints")
    return real(*args, **kwargs)
yasa.spindles_detect = loud
print(api.detect_spindles(sys.argv[1], out=sys.argv[2])["searched"]["events"])
"""


@needs_yasa
def test_spindles_need_no_lightgbm_no_network_and_no_stdout(tmp_path: Path) -> None:
    x, planted = eeg_with_spindles(minutes=10)
    args = [one_channel(tmp_path / "n.edf", x), str(tmp_path / "a.csv")]
    done = subprocess.run([sys.executable, "-c", ALONE, *args], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == [str(len(planted))] and "a library that prints" in done.stderr


def test_the_base_install_never_imports_yasa() -> None:
    code = (
        "import sys; from nexus_workbench import mcp_server; "
        "from nexus_workbench.local import addon, api, autostage, detect; "
        "assert not {'yasa', 'mne', 'lightgbm'} & set(sys.modules)"
    )
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


@pytest.mark.parametrize(
    ("tool", "task"),
    [(api.detect_spindles, "Spindle"), (api.detect_slow_waves, "Slow-wave")],
)
def test_the_missing_add_on_names_the_detection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool: Any, task: str
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(LocalToolError, match=f"^{task} detection needs the YASA") as caught:
        tool(str(tmp_path / "n.edf"))
    assert caught.value.code == "addon_required"
    assert caught.value.how_to_fix == (addon.INSTALL, addon.RESTART)


@pytest.fixture
def no_yasa(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for the detector: one event with every measure 1."""
    measures = [*detect.SPINDLE_COLUMNS, *detect.SLOW_WAVE_COLUMNS]
    row = dict.fromkeys(["Start", "Duration", *measures], 1.0)
    monkeypatch.setattr(addon, "need_addon", lambda task: None)
    monkeypatch.setattr(detect, "run_yasa", lambda *args: ([row], "9.9.9"))


@pytest.mark.parametrize(
    ("kwargs", "edf_kwargs", "message"),
    [
        ({"eeg": 1}, {"fs": 64}, "needs more than 80 Hz"),
        ({"eeg": 1}, {"unit": "%"}, "not a voltage channel"),
        ({"low_hz": 15, "high_hz": 12}, {}, "at least 1 Hz above low_hz"),
        ({"high_hz": 40}, {}, "between 5 and 25 Hz"),
        ({"low_hz": "x"}, {}, "low_hz must be a number"),
        ({"epoch_sec": 600}, {}, "at most 60 here"),
        ({"out": "x.txt"}, {}, "must end in .csv"),
    ],
)
def test_spindle_refusals(
    no_yasa: None, tmp_path: Path, kwargs: Any, edf_kwargs: Any, message: str
) -> None:
    edf = edf_with(tmp_path / "n.edf", ["C3-M2"], **edf_kwargs)
    with pytest.raises(LocalToolError, match=message):
        api.detect_spindles(edf, **kwargs)
    assert [p.name for p in tmp_path.iterdir()] == ["n.edf"]


@pytest.mark.parametrize(
    ("kwargs", "edf_kwargs", "message"),
    [
        ({"eeg": 1}, {"fs": 64}, "needs more than 80 Hz"),
        ({"eeg": 1}, {"unit": "%"}, "not a voltage channel"),
        ({"epoch_sec": 600}, {}, "at most 60 here"),
        ({"out": "x.txt"}, {}, "must end in .csv"),
    ],
)
def test_slow_wave_refusals(
    no_yasa: None, tmp_path: Path, kwargs: Any, edf_kwargs: Any, message: str
) -> None:
    with pytest.raises(LocalToolError, match=message):
        api.detect_slow_waves(edf_with(tmp_path / "n.edf", ["C3-M2"], **edf_kwargs), **kwargs)
    assert [p.name for p in tmp_path.iterdir()] == ["n.edf"]


@pytest.mark.parametrize("name", ["spindles", "slow_waves"])
def test_a_detector_never_replaces_a_file_and_a_failed_write_leaves_none(
    no_yasa: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    tool = getattr(api, f"detect_{name}")
    edf = edf_with(tmp_path / "n.edf", ["F3-M2", "C3-M2"])
    before = Path(edf).read_bytes()
    r = tool(edf)
    assert r["output"] == f"n_yasa_{name}.csv" and r["channel"]["index"] == 2
    assert r["channel"]["chosenBy"] == "default" and Path(edf).read_bytes() == before
    mine = tmp_path / f"n_yasa_{name}.csv"
    mine.write_text("my marks")
    with pytest.raises(LocalToolError, match=f"already exists. detect_{name} never replaces"):
        tool(edf)
    assert mine.read_text() == "my marks"
    monkeypatch.setattr(detect, "_csv", lambda *args: "x\n" * 10_000 + "\ud800")
    with pytest.raises(UnicodeEncodeError):
        tool(edf, out=str(tmp_path / "b.csv"))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["n.edf", f"n_yasa_{name}.csv"]
