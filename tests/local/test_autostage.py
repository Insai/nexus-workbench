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
    monkeypatch.setattr(autostage.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(LocalToolError) as caught:
        api.stage_sleep(str(tmp_path / "n.edf"))
    assert caught.value.code == "addon_required"
    assert caught.value.how_to_fix[0] == autostage.INSTALL
    assert autostage.INSTALL in caught.value.message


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

    monkeypatch.setattr(autostage.importlib.util, "find_spec", lambda name: object())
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

    monkeypatch.setattr(autostage.importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(autostage, "_import_lightgbm", broken)
    with pytest.raises(LocalToolError) as caught:
        api.stage_sleep(str(tmp_path / "n.edf"))
    assert "OpenMP" not in caught.value.message
    assert caught.value.how_to_fix == (autostage.REINSTALL, autostage.RESTART)
    assert "uv tool install --reinstall" in autostage.REINSTALL


def test_a_failed_write_leaves_nothing_behind(fake: list[dict[str, Any]], tmp_path: Path) -> None:
    out = tmp_path / "a.csv"
    with pytest.raises(UnicodeEncodeError):
        autostage._write_new(str(out), "W\n" * 10_000 + "\ud800")
    assert not out.exists()
    out.write_text("mine")
    with pytest.raises(LocalToolError, match="already exists"):
        autostage._write_new(str(out), "W")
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
