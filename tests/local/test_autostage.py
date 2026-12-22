"""stage_sleep: what surrounds YASA, with a stand-in for it, and YASA itself when installed."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from nexus_workbench.local import api, autostage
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


def edf_with(path: Path, labels: list[str], fs: int = 100, minutes: int = 6, **kw: Any) -> str:
    rng = np.random.default_rng(0)
    unit = kw.get("unit", "uV")
    signals = [
        OutSignal(
            label=label,
            unit=unit,
            data=rng.standard_normal(fs * 60 * minutes) * 20,
            fs=fs,
            phys_min=-500.0,
            phys_max=500.0,
        )
        for label in labels
    ]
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
    """YASA stages rounding noise there: two runs that differ by 1e-13 µV gave other answers."""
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


def test_never_picks_a_leg_or_a_frontal_channel_over_a_central_one(
    fake: list[dict[str, Any]], tmp_path: Path
) -> None:
    edf = edf_with(tmp_path / "n.edf", ["F3-M2", "EMG LLEG", "C3-M2", "LAT"])
    r = api.stage_sleep(edf)
    assert r["channels"]["eeg"]["index"] == 3 and r["channels"]["emg"] is None
    assert r["output"] == "n_yasa_stages.csv"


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
        ({"age": 400, "sex": "male"}, {}, "between 0 and 120"),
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
    monkeypatch.setattr(autostage.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(LocalToolError) as caught:
        api.stage_sleep(str(tmp_path / "n.edf"))
    assert caught.value.code == "addon_required"
    assert caught.value.how_to_fix[0] == autostage.INSTALL
    assert autostage.INSTALL in caught.value.message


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
