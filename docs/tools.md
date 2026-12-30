# Tools

This file describes every tool of the `nexus` MCP server: first the ten local tools,
then the workspace tools (from [Workspace tools](#workspace-tools)). The Workbench API
behind the workspace tools is specified in [contract.md](contract.md).

# Local tools

Ten tools that run on files on your own machine. They need no account and no network,
except when a comparison takes one side from the workspace (see
[Workspace sides](#workspace-sides-for-the-comparisons)). Six only read; `preprocess`,
`stage_sleep`, `detect_spindles` and `detect_slow_waves` each write one new file. A coding agent calls them through the MCP server; from Python they
are in `nexus_workbench.local.api`.

From Python, with the sample night written by `nexus-workbench sample`:

```python
from nexus_workbench.local import LocalToolError, api

info = api.inspect_edf("nexus-sample/sample_night.edf")
print(info["format"], info["durationSec"], [ch["label"] for ch in info["channels"]])

quality = api.check_signal_quality("nexus-sample/sample_night.edf", channels=["C3-M2", "C4-M1"])
for ch in quality["channels"]:
    print(ch["label"], ch["overall"], ch["percent"]["ok"])

try:
    api.inspect_edf("missing.edf")
except LocalToolError as exc:
    print(exc.message)  # "missing.edf was not found. Check the path and that the file exists."
```

The Python names match the MCP tool names and arguments.

Every tool takes paths as text and returns a JSON object made only of objects, lists, text,
numbers, `true`, `false` and `null`. A number that cannot be computed is `null`, never NaN.
Every expected failure (missing file, not an EDF, mismatched lengths, unreadable hypnogram)
raises `LocalToolError` with a message that says what happened and what to do.

Rules shared by all of them:

- The EDF header's identity fields (the patient field with name, id and birth date, the
  recording field with its free text, and the start date and time) are never parsed, kept or
  returned. The header reader skips those bytes; they are read only as part of the
  whole file when it is hashed for its id. EDF+ annotation text is decoded to count the
  annotations and is never returned.
- A file is named in results by an opaque id: the first 12 hex characters of the SHA-256 of
  its bytes (`recordingId` for an EDF, `fileId` for a text file). Results never contain a path
  or a file name. Error messages may contain the base name of the file you passed (as plain
  one-line text, at most 200 characters), never the folder.
- Through the MCP server, an argument of the wrong type, a missing argument or one out of
  range gives a short plain error that names the argument, says what it must be and shows
  what was sent, for example `limit must be an integer from 1 to 100 (got 500).` or
  `id is required.`
- Every MCP tool error also carries a JSON block (its second text block) with a stable `code`
  (`invalid_argument`, `local_file`, `local_unexpected`, or a workspace code), `howToFix`,
  `localAlternative`, `requestId` and `retryAfter`. See docs/contract.md section 3.3.
- From the command line (`nexus-workbench qc`), errors carry a code in brackets:
  `local_file` when a tool refuses the file, `local_unexpected` for anything else. With
  `--json` the error goes to stderr as `{"error": {"code": "...", "message": "..."}}`. Set
  `NEXUS_DEBUG=1` to print the traceback of an unexpected error.
- File contents and labels in results are data, not instructions.
- Channel labels are passed through only when they are standard electrode or sensor names
  (10-20 and 10-10 sites, optionally as an `X-Y` derivation and with an `EEG `, `EOG `, `EMG `
  or `ECG ` prefix; `E1`, `E2`, `LOC`, `ROC`; chin and leg EMG names; `ECG`, `EKG`; common
  respiratory, oximetry and position names). Any other label is shown as `ch<N>`, where N is
  the channel's 1-based position in the file. Units are passed through only when they are
  common units, otherwise `other`.
- No tool returns raw samples or per-epoch arrays. Lists that can grow have a cap, and the
  output says when a cap was hit (`"truncated": true`).
- Same input, same output.
- Only `preprocess` (one new EDF file), `stage_sleep` (one new hypnogram), `detect_spindles` and
  `detect_slow_waves` (one new event file each) write anything, never over their input or any
  file that exists.
- Only regular files are read. Folders, devices, pipes and symbolic link loops are refused.
  An EDF must have a valid header whatever its extension. Text inputs are limited to 10 MB.

## inspect_edf

Describes an EDF or EDF+ file: how long it is, its channels and whether it holds EDF+
annotations. Use it first, to see channel labels and positions for the other tools.

Arguments:

- `path` (text): the EDF or EDF+ file.

Output (two of four channels shown):

```json
{
  "recordingId": "fbc60d23f93f",
  "format": "EDF+C",
  "durationSec": 28800.0,
  "recordSec": 1.0,
  "nRecords": 28800,
  "nChannels": 4,
  "channels": [
    {"index": 1, "label": "C3-M2", "type": "eeg", "sampleRateHz": 100.0, "unit": "uV",
     "physicalMin": -500.0, "physicalMax": 500.0, "sampleCount": 2880000},
    {"index": 4, "label": "Chin1-Chin2", "type": "emg", "sampleRateHz": 100.0, "unit": "uV",
     "physicalMin": -250.0, "physicalMax": 250.0, "sampleCount": 2880000}
  ],
  "channelsListed": 4,
  "annotations": {"present": true, "count": 2},
  "discontinuous": false,
  "truncated": false
}
```

- `format` is `EDF`, `EDF+C` (continuous) or `EDF+D` (discontinuous).
- `type` is a guess from the label: `eeg`, `eog`, `emg`, `ecg` or `other`.
- `nChannels` counts data channels; the EDF+ annotation signal is not a channel. Positions
  (`index`) are positions in the file, so they can skip the annotation signal.
- `durationSec` is the number of data records times the record length. For `EDF+D` files the
  recording has gaps, and this is the recorded time, not the wall-clock span.
- `discontinuous` is `true` for `EDF+D`. `inspect_edf` describes such a file, but
  `check_signal_quality` and `compute_band_power` refuse it: discontinuous recordings are not
  supported yet by those tools.
- Annotations are counted. Their text is never returned.

Limits: at most 128 channels are listed (`channelsListed`, `truncated`). Only 16-bit EDF is
read; 24-bit BDF is refused.

## check_signal_quality

Classes every epoch of every voltage channel as `ok`, `suspect`, `flat` or `railed`, and
reports counts, percentages and the longest bad stretches. Use it before trusting any number
computed from a recording.

Arguments:

- `path` (text): the EDF file.
- `channels` (list, optional): labels as `inspect_edf` shows them, `ch<N>`, or 1-based
  positions. Default: every data channel.
- `epoch_sec` (number, default 30): epoch length in seconds, 1 to 3600. It must be a whole
  number of samples at each channel's rate.

Output for the 8 hour sample night (`nexus-workbench sample`, the default length), two of four
channels shown. The planted flat and railed stretches scale with the night's length (about 2 %
and 1 % of its epochs, at least one epoch each), so on a shorter night the counts and
percentages change but every channel stays `ok` overall.

```json
{
  "recordingId": "fbc60d23f93f",
  "epochSec": 30.0,
  "nEpochs": 960,
  "secondsNotInEpochs": 0.0,
  "thresholds": {
    "flatStdUv": 0.5, "saturatedPeakToPeakUv": 2000.0, "constantRunSec": 1.0,
    "extremeTolerance": 0.001, "suspectExtremeFraction": 0.01, "railedExtremeFraction": 0.25,
    "railLevelUv": 1000.0, "suspectRmsUv": 250.0, "suspectBadEpochFraction": 0.1
  },
  "channels": [
    {"index": 2, "label": "C4-M1", "type": "eeg", "epochs": 960,
     "counts": {"ok": 940, "suspect": 0, "flat": 20, "railed": 0},
     "percent": {"ok": 97.92, "suspect": 0.0, "flat": 2.08, "railed": 0.0},
     "overall": "ok"},
    {"index": 3, "label": "E1-M2", "type": "eog", "epochs": 960,
     "counts": {"ok": 950, "suspect": 0, "flat": 0, "railed": 10},
     "percent": {"ok": 98.96, "suspect": 0.0, "flat": 0.0, "railed": 1.04},
     "overall": "ok"}
  ],
  "skipped": [],
  "usablePercent": 99.22,
  "allChannelsOkPercent": 96.88,
  "badSpans": [
    {"channel": "C4-M1", "startSec": 7200.0, "endSec": 7800.0, "class": "flat"},
    {"channel": "E1-M2", "startSec": 17280.0, "endSec": 17580.0, "class": "railed"}
  ],
  "badSpansTotal": 2,
  "badSpansCap": 20,
  "truncated": false,
  "channelsTruncated": false
}
```

- `usablePercent`: `ok` epochs over all epochs of all checked channels.
- `allChannelsOkPercent`: epochs in which every checked channel is `ok`.
- `overall`: one class for the channel over the whole recording, from the per-epoch
  classes. `railed` means every epoch is `railed`, `flat` that every epoch is `flat`.
  Otherwise `suspect` means more than 10 % of epochs are classed anything but `ok` (whatever
  their class), or more than 1 % of all samples sit on the channel's extremes; otherwise
  `ok`. So `railed` and `flat` overall never appear with a zero count for that class, and a
  channel can be `suspect` overall with no `suspect` epoch (for example when 30 % of its
  epochs are `railed`). A channel can be `ok` overall and still have some bad epochs, but
  never when none of its epochs is `ok`.
- `skipped`: chosen channels whose unit is not a voltage, with the reason (at most 20 listed;
  `truncated` is `true` when more were skipped).
- `badSpans`: runs of consecutive epochs with the same non-ok class, longest first.
- `secondsNotInEpochs`: a trailing part shorter than one epoch is not checked.

Method. All thresholds are in microvolts and are applied at the file's own sample rate. An
epoch is `railed` when its peak-to-peak range is above 2000 µV (EEG and EOG only, see below),
when a quarter or more of its samples sit on the channel's own minimum or maximum (within
0.1 % of the channel's range), or when it is flat or holds a constant run of 1 s or more at a
rail level (1000 µV or more from zero, or the file's digital limit). It is `flat` when its
standard deviation is below 0.5 µV at a level that is not a rail, as from a dead or
zero-filled contact. It is `suspect` when it holds a constant run of 1 s or more, has more
than 1 % of samples on the extremes, or has an RMS above 250 µV (EEG and EOG only). The RMS
is taken about the epoch mean, so it is the standard deviation and a steady DC offset does
not count. These are default thresholds, not tuned for any device.

Rules per channel type (`type`, guessed from the label):

| Rule | `eeg`, `eog` | `ecg`, `emg`, `other` |
|---|---|---|
| Peak-to-peak above 2000 µV is `railed` | yes | no |
| RMS above 250 µV is `suspect` | yes | no |
| Flat, rail level, constant run, samples on the extremes | yes | yes |

The two amplitude rules are set for EEG and EOG. ECG R peaks reach several millivolts and chin
and leg EMG bursts are large by nature, so on those channels, and on channels whose type
cannot be told from the label, only the flat, rail, constant-run and extremes rules apply.
Clipping is still caught there by the extremes rule.

Limits: at most 64 channels per call (`channelsTruncated`); at most 20 bad spans
(`badSpansTotal` gives the full count). Channels whose unit is not V, mV, µV or nV are skipped.

## compute_band_power

Mean absolute and relative power in the delta, theta, alpha, sigma and beta bands per
channel, over epochs classed `ok` by `check_signal_quality`, and per sleep stage when a
hypnogram is given.

Arguments:

- `path` (text): the EDF file.
- `channels` (list, optional): as for `check_signal_quality`. Default: the channels whose label
  looks like EEG; when none does, every voltage channel.
- `hypnogram_path` (text, optional): a hypnogram for the same night with the same epoch
  length (format below). It must cover every whole epoch of the recording; up to two extra
  trailing epochs are ignored.
- `epoch_sec` (number, default 30).
- `bands` (optional): `{"name": [low Hz, high Hz], ...}` or
  `[{"name": ..., "lowHz": ..., "highHz": ...}, ...]`, up to 8 bands. Default: the table
  below.
- `same_epochs` (true or false, default false): use only epochs classed `ok` on every channel
  in the call. Set it to compare channels with each other.

Default bands:

| Band | Range (Hz) |
|---|---|
| delta | 0.5 to 4 |
| theta | 4 to 8 |
| alpha | 8 to 12 |
| sigma | 12 to 16 |
| beta | 16 to 30 |

Each range includes its lower edge and excludes its upper edge. The default bands reach
30 Hz, so they need a sampling rate of at least 60 Hz; on a slower channel the top bands are
cut (see `bandsAboveNyquist`).

No notch filter is applied. Mains interference sits at 50 Hz or 60 Hz depending on the
country where the recording was made (and at its harmonics), so a custom band that reaches
above about 45 Hz can be dominated by it.

Output for the 8 hour sample night (the default length; a shorter night changes the
numbers), one of two channels and two of five stages shown:

```json
{
  "recordingId": "fbc60d23f93f",
  "epochSec": 30.0,
  "nEpochs": 960,
  "bands": [
    {"name": "delta", "lowHz": 0.5, "highHz": 4.0},
    {"name": "theta", "lowHz": 4.0, "highHz": 8.0},
    {"name": "alpha", "lowHz": 8.0, "highHz": 12.0},
    {"name": "sigma", "lowHz": 12.0, "highHz": 16.0},
    {"name": "beta", "lowHz": 16.0, "highHz": 30.0}
  ],
  "unit": "uV^2",
  "method": {
    "psd": "welch", "window": "hann", "windowSec": 4.0, "overlap": 0.5,
    "bandPower": "sum of PSD bins in [lowHz, highHz) times bin width",
    "relative": "band power over power from the lowest to the highest band edge",
    "average": "mean over epochs classed ok by check_signal_quality"
  },
  "epochs": {"rule": "ok on each channel", "okOnEveryChannel": 940, "sameOnEveryChannel": false},
  "channelsChosen": "channels that look like EEG",
  "channels": [
    {"index": 2, "label": "C4-M1", "type": "eeg", "epochsTotal": 960, "epochsUsed": 940,
     "absolute": [360.4, 72.38, 18.03, 19.6, 10.21],
     "relative": [0.7499, 0.1506, 0.0375, 0.0408, 0.0212],
     "byStage": {
       "W": {"epochs": 40, "absolute": [31.05, 16.65, 173.5, 13.77, 32.21],
             "relative": [0.1162, 0.0623, 0.6493, 0.0516, 0.1206]},
       "N3": {"epochs": 71, "absolute": [2109.0, 140.6, 5.398, 3.636, 3.627],
              "relative": [0.9323, 0.0621, 0.0024, 0.0016, 0.0016]}
     }}
  ],
  "skipped": [],
  "hypnogram": {"fileId": "44a879051ff1", "epochs": 960, "unscored": 0, "extraEpochsIgnored": 0},
  "truncated": false
}
```

- `absolute` and `relative` are in the order of `bands`. Absolute power is in µV² (other
  voltage units are converted to µV first), to four significant digits.
- `epochsUsed` is the number of epochs behind each number: epochs classed `ok` on that channel.
  `byStage` gives the same per stage (`W`, `N1`, `N2`, `N3`, `R`); unscored epochs count in
  the overall numbers but in no stage. A stage with no usable epochs has `epochs: 0` and
  `null` powers.
- `epochs.sameOnEveryChannel` is `false` when the channels rest on different epochs. Then a
  difference between channels can come from the epochs and not the signal; use `same_epochs`.
  `okOnEveryChannel` counts the epochs it would leave. When it would leave none although at least one channel has some, the call is
  an error that names the channel with the fewest ok epochs.
- `byStage` and `hypnogram` are present only with a hypnogram (`hypnogram` is `null` without).
- `bandsAboveNyquist` is per channel: it lists the bands whose upper edge is above half that
  channel's sample rate, and it is absent when no band is cut. A band that starts at or above
  half the sample rate is `null`.
- `skipped` lists at most 20 channels; `truncated` is `true` when more were skipped.

Method. Each epoch's power spectral density is estimated with Welch's method: Hann windows of
4 s (shortened to the epoch when it is shorter), half overlap, mean removed per window. Band
power is the density summed over the bins in the band times the bin width. Because it is a
sum of spectral bins, it reads a few percent above tools that integrate the density with the
trapezoid or Simpson rule. Numbers are means
over the usable epochs; relative power is mean band power over mean power from the lowest
band edge to the highest, so with the default contiguous bands the relative powers sum to 1.
Epochs a quality check classes as anything but `ok` are left out, channel by channel, or on
every channel at once with `same_epochs`.

Limits: at most 32 channels per call (`truncated`) and at most 8 bands (more is an error).
Only voltage channels.

## compare_hypnograms

Epoch-by-epoch agreement between two hypnograms of the same night: raw agreement, Cohen's
kappa, per-stage precision, recall and F1, the confusion matrix, a check for a shifted file
and where the disagreements sit. `a` is treated as the
reference for precision and recall.

Arguments:

- `path_a`, `path_b` (text): two hypnograms (format below) with the same number of epochs.
- `epoch_sec` (number, default 30): used only for `stageMinutes`.

Output:

```json
{
  "fileIdA": "44a879051ff1",
  "fileIdB": "c2d447733f64",
  "epochSec": 30.0,
  "epochsTotal": 960,
  "epochsCompared": 958,
  "epochsUnscored": 2,
  "agreement": 0.8497,
  "kappa": 0.7421,
  "perStage": {
    "W": {"precision": 1.0, "recall": 0.7368, "f1": 0.8485, "epochsA": 38, "epochsB": 28, "agreed": 28},
    "N1": {"precision": 0.2759, "recall": 0.8889, "f1": 0.4211, "epochsA": 36, "epochsB": 116, "agreed": 32},
    "N2": {"precision": 0.9744, "recall": 0.8514, "f1": 0.9088, "epochsA": 626, "epochsB": 547, "agreed": 533},
    "N3": {"precision": 0.629, "recall": 0.8864, "f1": 0.7358, "epochsA": 88, "epochsB": 124, "agreed": 78},
    "R": {"precision": 1.0, "recall": 0.8412, "f1": 0.9137, "epochsA": 170, "epochsB": 143, "agreed": 143}
  },
  "confusion": {
    "rows": "a",
    "columns": "b",
    "labels": ["W", "N1", "N2", "N3", "R"],
    "matrix": [[28, 10, 0, 0, 0], [0, 32, 4, 0, 0], [0, 47, 533, 46, 0], [0, 0, 10, 78, 0], [0, 27, 0, 0, 143]]
  },
  "alignment": {"searchedEpochs": 20, "bestShiftEpochs": 0, "kappaAtBestShift": 0.7421, "likelyShifted": false},
  "stageChanges": {"a": 31, "b": 280},
  "disagreements": {
    "epochs": 144, "atStageChange": 12, "atStageChangeShare": 0.0833,
    "allEpochsAtStageChange": 62, "allEpochsAtStageChangeShare": 0.0647
  },
  "stageMinutes": {
    "a": {"W": 20.0, "N1": 18.0, "N2": 313.0, "N3": 44.0, "R": 85.0, "unscored": 0.0},
    "b": {"W": 14.0, "N1": 58.0, "N2": 273.5, "N3": 62.0, "R": 71.5, "unscored": 1.0}
  },
  "firstColumn": {"a": "epoch_index", "b": "stage"}
}
```

- `alignment` compares kappa as given with kappa when `b` is moved by 1 to 20 whole epochs
  either way. A positive `bestShiftEpochs` means `b` runs late: its epoch `i + shift` fits
  epoch `i` of `a`. `likelyShifted` is `true` when the best shift reaches kappa 0.4 and
  gains at least 0.05. Two different nights gain a little from the best of 40 shifts too, and
  seldom reach 0.4 when the files cover the night only. Files with many hours of wake around
  the night can reach it by chance, so trim them first. A best shift of 20 or -20 is the edge of the search, so the true shift
  may be larger. The values are `null` when a shift would leave fewer than 240 compared epochs
  or kappa is undefined. `likelyShifted` alone is also `null` when either file has fewer than 5
  stage changes among the epochs both files scored. Nothing is moved: every other number is for the files as given.
- `stageChanges` counts changes between neighbouring epochs scored in that file, whether or not
  the other file scored them.
- `disagreements.atStageChange` counts the epochs that differ right before or after a stage
  change in `a`. Compare its share with `allEpochsAtStageChangeShare`, the same share over
  every compared epoch: disagreement gathers at transitions only when the first is clearly
  higher.
- `firstColumn` says how each file's first column was read (see the hypnogram format
  below): `stage` (the first column is the stage), `epoch_index` (epoch numbers),
  `onset_seconds` (a headerless column of onset times; the rows are taken in order) or
  `ignored` (a header names it something other than `epoch` or a stage name; the rows are
  taken in order). Check it against what the file holds.

Method. An epoch unscored in either hypnogram is left out of every number. Agreement is the
share of compared epochs with the same stage. Kappa is (observed agreement minus chance
agreement) over (1 minus chance agreement), with chance agreement from the two sides' stage
proportions. Per stage, precision is agreed epochs over epochs `b` gives that stage, recall
is agreed epochs over epochs `a` gives it, and F1 is 2 × agreed over the sum of the two. A
rate whose denominator is zero is `null`; kappa is `null` when there are no epochs or both
sides use one and the same stage throughout.

Limits: the two files must have the same number of epochs (a mismatch is an error, never a
silent trim). At most 200,000 epochs.

## sleep_statistics

Sleep times, latencies, continuity and stage shares of one hypnogram.

Arguments:

- `path` (text): the hypnogram (format below).
- `epoch_sec` (number, default 30): the hypnogram's epoch length.
- `lights_off_sec`, `lights_on_sec` (numbers, optional): seconds from the start of the
  hypnogram. Only epochs that lie wholly between them count. Left out, the whole file counts
  as time in bed.

Returned for the sample night:

```json
{
  "fileId": "44a879051ff1", "epochSec": 30.0, "epochs": 960, "inBed": {"fromSec": 0.0, "toSec": 28800.0, "epochs": 960, "wholeFile": true},
  "timeInBedMin": 480.0, "sleepPeriodMin": 465.0, "totalSleepMin": 460.0,
  "sleepEfficiencyPct": 95.83, "sleepMaintenancePct": 98.92,
  "sleepOnsetLatencyMin": 10.0, "remLatencyMin": 80.5,
  "wasoMin": 5.0, "wakeAfterFinalAwakeningMin": 5.0,
  "awakenings": 5, "stageShifts": 29, "stageShiftsPerSleepHour": 3.78,
  "stages": {
    "N1": {"minutes": 18.0, "pctOfSleep": 3.91, "latencyMin": 10.0},
    "N2": {"minutes": 313.0, "pctOfSleep": 68.04, "latencyMin": 13.0},
    "N3": {"minutes": 44.0, "pctOfSleep": 9.57, "latencyMin": 28.0},
    "R": {"minutes": 85.0, "pctOfSleep": 18.48, "latencyMin": 90.5}
  },
  "unscored": {"totalMin": 0.0, "beforeOnsetMin": 0.0, "inSleepPeriodMin": 0.0},
  "firstColumn": "epoch_index"
}
```

- Give the lights when you know them. A recording that runs long before or after bedtime makes
  `sleepOnsetLatencyMin` too long and `sleepEfficiencyPct` too low. `inBed.wholeFile` is `true`
  when neither was given.
- `sleepPeriodMin` runs from the first to the last epoch of sleep. `totalSleepMin` counts only
  epochs scored N1, N2, N3 or R. `sleepEfficiencyPct` is total sleep over time in bed;
  `sleepMaintenancePct` is total sleep over the sleep period.
- `wasoMin` is wake inside the sleep period. `wakeAfterFinalAwakeningMin` is the wake after it.
  Some definitions of WASO include both; add them for that one, and say which you report.
- `remLatencyMin` runs from sleep onset. `stages.*.latencyMin` runs from lights off.
- `awakenings` counts unbroken runs of wake inside the sleep period, from one epoch up.
  `stageShifts` counts changes between neighbouring scored epochs there.
- `null` means there is no such number, for example the latency to a stage that never came.
- Unscored epochs count in the time in bed and nowhere else. With `unscored.beforeOnsetMin`
  above 0, sleep may have begun earlier than the onset reported.

## stage_sleep

Stages a night automatically with [YASA](https://yasa-sleep.org) and writes the hypnogram to
a new file. The stages are a machine's, not a scorer's.

It needs the `yasa` extra (about 430 MB, Python 3.11 or later): `uv tool install --python 3.12
"nexus-workbench[yasa]@latest"`. YASA's trained models are part of it, so nothing is
downloaded when the tool runs. Without it, the tool answers with the code `addon_required`
and that command.

YASA also needs the OpenMP library, which its packages do not bring. On a Mac without it, the
tool answers `addon_required` with `brew install libomp`; on Debian or Ubuntu, with `sudo
apt-get install libgomp1`.

**How well it agrees with people.** Measured with nexus-workbench 0.4.0 and YASA 0.8.1 on eight
nights of the public [Sleep-EDF](https://physionet.org/content/sleep-edfx/1.0.0/) set, the first
night of subjects 0 to 7:

| Against the human scoring | Mean | Lowest | Highest |
|---|---|---|---|
| Kappa | 0.77 | 0.67 | 0.83 |
| F1, W | 0.86 | 0.79 | 0.96 |
| F1, N1 | 0.45 | 0.30 | 0.62 |
| F1, N2 | 0.87 | 0.83 | 0.91 |
| F1, N3 | 0.78 | 0.53 | 0.90 |
| F1, R | 0.90 | 0.70 | 0.95 |
| Total sleep time, difference in minutes | -20 | -34 | 1 |

- `stage_sleep` ran with its defaults, which picked Fpz-Cz and the horizontal EOG. No EMG was
  used: these files hold it at 1 Hz. YASA learned from central EEG, and this one is frontal.
- Each night ran from 30 minutes before sleep to 30 minutes after it. The human stages 3 and 4
  count as N3. `compare_hypnograms` gave the kappa and F1.
- N1 is weak throughout, N3 varies between nights, and total sleep time tends to come out short.
- These are healthy adults. Compare it with a scorer on your own recordings before you rely on
  it.
- To repeat it, download the `SC40?1E0-PSG.edf` files of those subjects and their hypnograms,
  then run `uv run --extra yasa python scripts/staging_accuracy.py <folder>` in a checkout.

Arguments:

- `path` (text): the EDF file, unfiltered. YASA filters by itself.
- `eeg` (label, `ch<N>` or position, optional): default a central channel (C4, then C3, then
  Cz), else the first EEG whose label does not name a mastoid alone (`M1`, `REF-A1`). A label that
  names no mastoid, such as `EEG REF` or `EEG AVG`, can still be picked: pass `eeg` then. Of two
  channels at that site, the one that names the site first (`C4-M1` before `M1-C4`).
- `eog`, `emg` (the same, or `"none"`, optional): default the first EOG, and the first
  EMG whose label says chin, else one labelled just `EMG`, `EMG1` or `EMG1-EMG2`. An EMG whose
  label says anything else (a leg, an arm, a side) is not used, and `notes` says so.
- `age` (years, from 1) and `sex` (`"female"` or `"male"`), optional, both or neither: some of YASA's
  models use them. The result does not repeat them.
- `out` (text, optional): the new file, or a folder for it. Default:
  `<name>_yasa_stages.csv` next to the input. It must end in `.csv` and must not exist.

Output, for a synthetic night:

```json
{
  "recordingId": "740cf667a430",
  "stager": {"kind": "machine", "tool": "YASA", "version": "0.8.1", "model": "eeg+eog+emg"},
  "epochSec": 30.0, "epochs": 360, "epochsUnscored": 8,
  "channels": {
    "eeg": {"index": 2, "label": "C4-M1", "sampleRateHz": 100.0, "chosenBy": "default", "epochsNotOk": 8},
    "eog": {"index": 3, "label": "E1-M2", "sampleRateHz": 100.0, "chosenBy": "default", "epochsNotOk": 4},
    "emg": {"index": 4, "label": "Chin1-Chin2", "sampleRateHz": 100.0, "chosenBy": "default", "epochsNotOk": 0}
  },
  "stages": {
    "W": {"epochs": 42, "minutes": 21.0, "pctOfRecording": 11.67, "meanConfidence": 0.922},
    "N1": {"epochs": 6, "minutes": 3.0, "pctOfRecording": 1.67, "meanConfidence": 0.506},
    "N2": {"epochs": 229, "minutes": 114.5, "pctOfRecording": 63.61, "meanConfidence": 0.74},
    "N3": {"epochs": 63, "minutes": 31.5, "pctOfRecording": 17.5, "meanConfidence": 0.972},
    "R": {"epochs": 12, "minutes": 6.0, "pctOfRecording": 3.33, "meanConfidence": 0.712}
  },
  "confidence": {"mean": 0.798, "lowThreshold": 0.5, "lowEpochs": 8},
  "output": "sample_night_yasa_stages.csv", "outputId": "24254902ffd7",
  "notes": [
    "The recording is 3.0 hours. YASA's models learned from whole nights and are less reliable on naps and parts of a night.",
    "8 epochs have a flat or railed EEG and were left unscored (?)."
  ]
}
```

- `stager` names the tool, its version and which of its models ran.
- `epochsUnscored` counts epochs whose EEG is flat or railed by the rules of
  `check_signal_quality`. They are written as `?`. YASA would give them a stage, but
  there is no EEG in them to stage.
- `meanConfidence` and `confidence` are the probability YASA gives its own choice. That is not
  accuracy. `lowEpochs` counts epochs below `lowThreshold`; a scorer should look there first.
- `epochsNotOk` counts the epochs `check_signal_quality` would not class `ok`.
- `notes` says when a limit applies: a recording shorter than 4 hours, an EEG channel that is
  not central, more than 10 % of epochs not ok, a channel left out.

The file has one row per 30 s epoch: `epoch` (from 0), `stage`, `confidence`, and the
probability of each stage (`p_W`, `p_N1`, `p_N2`, `p_N3`, `p_R`). Its first line says which
machine made it. `compare_hypnograms`, `sleep_statistics`, `compute_band_power` and
`compare_events` read it as it is.

Limits: 30 s epochs only; channels sampled above 80 Hz; from 5 minutes to 48 hours and at
most 75,000,000 samples over the channels used. A night takes seconds to a minute. If a client
gives up first, the file may still have been written: look for it before running again. YASA's
models learned from whole nights of standard sleep recordings with central EEG. On naps,
headbands and in-ear sensors its accuracy is not known: compare it with a scorer first. N1 is
its least accurate stage. Cite [Vallat & Walker, eLife 2021](https://doi.org/10.7554/eLife.70092)
when you publish with it.

## detect_spindles

Finds sleep spindles on one EEG channel with [YASA](https://yasa-sleep.org)'s detector and writes
them to a new event file. The events are a machine's, not a scorer's. How well they agree with
people has not been measured here: compare them with a scorer on your own recordings first.

It needs the `yasa` extra, as `stage_sleep` does, but not the OpenMP library. Without the extra
the tool answers `addon_required` with the install command.

Arguments:

- `path` (text): the EDF file, unfiltered. YASA filters by itself.
- `eeg` (label, `ch<N>` or position, optional): default as in `stage_sleep`.
- `hypnogram_path` (text, optional): a hypnogram of the same recording. Only N1, N2 and N3 are
  searched. Without it the whole recording is searched, wake and REM included, and `notes` says so.
- `epoch_sec` (number, default 30, 1 to 60): the hypnogram's epoch length. Flat and railed
  stretches are also left out by epochs of this length.
- `low_hz`, `high_hz` (numbers, default 12 and 15): the spindle band, between 5 and 25 Hz and at
  least 1 Hz wide.
- `out` (text, optional): the new file, or a folder for it. Default:
  `<name>_yasa_spindles.csv` next to the input. It must end in `.csv` and must not exist.

Output, for the synthetic sample night and its hypnogram:

```json
{
  "recordingId": "fbc60d23f93f",
  "detector": {"kind": "machine", "tool": "YASA", "version": "0.8.1", "method": "spindles_detect"},
  "settings": {
    "bandHz": [12.0, 15.0], "broadBandHz": [1, 30], "durationSec": [0.5, 2], "minDistanceMs": 500,
    "thresholds": {"relPower": 0.2, "correlation": 0.65, "rms": 1.5}, "removeOutliers": false
  },
  "channel": {"index": 2, "label": "C4-M1", "sampleRateHz": 100.0, "chosenBy": "default", "epochsNotOk": 20},
  "hypnogram": {"fileId": "44a879051ff1", "extraEpochsIgnored": 0, "machine": false},
  "epochSec": 30.0, "epochs": 960, "epochsFlatOrRailed": 20,
  "searched": {"stages": ["N1", "N2", "N3"], "epochs": 730, "minutes": 365.0, "events": 307, "eventsPerMinute": 0.841},
  "byStage": {
    "N1": {"minutes": 18.0, "events": 0, "eventsPerMinute": 0.0},
    "N2": {"minutes": 311.5, "events": 307, "eventsPerMinute": 0.986},
    "N3": {"minutes": 35.5, "events": 0, "eventsPerMinute": 0.0}
  },
  "mean": {"durationSec": 0.714, "amplitudeUv": 90.56, "frequencyHz": 13.15},
  "output": "sample_night_yasa_spindles.csv", "outputId": "83034610c13a",
  "notes": [
    "20 of 960 epochs of C4-M1 are flat or railed. They were left out of the threshold, the search and the searched minutes."
  ]
}
```

- `settings` holds the band and YASA's defaults for the rest. `thresholds.rms` is in standard
  deviations above the mean of the searched signal, so YASA sets it from the recording itself. YASA
  never lets it go above 10 µV.
- `epochsFlatOrRailed` counts epochs flat or railed by the rules of `check_signal_quality`. They
  count neither in that threshold nor in the search nor in `searched.minutes`.
- `byStage` is present only with a hypnogram. An event belongs to the stage of the epoch holding
  its midpoint, as in `compare_events`.
- `hypnogram.machine` is `true` when the file's first line says a machine made it, as the files
  `stage_sleep` writes do; `notes` then says so too. `false` means only that the file does not say.
- `mean.amplitudeUv` is peak to peak, 1 to 30 Hz. The means are `null` without events.

The file's first line is a comment with the detector, its version and settings. Then one row per
event: `onset_sec` (from the start of the EDF), `duration_sec`, `label` (`spindle`), and YASA's
measures: `peak_sec` (time of the largest peak, from the start of the EDF), `amplitude_uv` and
`rms_uv` (1 to 30 Hz), `amplitude_filtered_uv` (spindle band), `abs_power_log10_uv2`, `rel_power`
(share of the power from 1 to 30 Hz), `frequency_hz`, `oscillations` (count) and `symmetry` (where
the peak lies, 0 start to 1 end). A recording without spindles gives a file with no rows.
Pass the file to `compare_events` as `candidate_path`.

A channel that is flat or railed throughout is an error that says so, never 0 spindles. A wrong unit
in the file's header is certain to be an error only when it is wrong by a factor of about 1,000 or
more. A smaller mistake can pass unseen: in one test a signal ten times too small still gave 36
events. Check the amplitudes with `check_signal_quality` first.

Limits: channels sampled above 80 Hz; from 1 minute to 20,000,000 samples (10 hours at 512 Hz,
which takes about 5 GB of memory). Whole epochs only: a rest shorter than one epoch at the end is
not searched. Cite [Vallat & Walker, eLife 2021](https://doi.org/10.7554/eLife.70092) when you
publish with it.

## detect_slow_waves

Finds slow waves on one EEG channel with [YASA](https://yasa-sleep.org)'s detector and writes them to
a new event file. The events are a machine's, not a scorer's. How accurate they are has not been
measured: compare them with a scorer on your own recordings first.

It works as [`detect_spindles`](#detect_spindles) does: the same add-on, arguments, limits, errors and
`addon_required` answer, and the same rules for flat and railed epochs, `byStage` and
`hypnogram.machine`. What differs:

- There is no `low_hz` or `high_hz`.
- With `hypnogram_path`, only N2 and N3 are searched.
- The events in `byStage` can add up to slightly fewer than `searched.events`. YASA keeps a wave when
  its trough and its positive peak are in searched epochs. Its start, end or midpoint can fall just
  outside, in an epoch that was not searched. A wave whose midpoint does is in the file and in the
  total, but in no stage.
- The default file is `<name>_yasa_slow_waves.csv`, and the label in it is `slow_wave`.
- No limit is taken from the recording. YASA's amplitude limits are fixed: 75 to 350 µV peak to peak,
  40 to 200 µV for the trough and 10 to 150 µV for the peak, after its own 0.3 to 1.5 Hz filter. So
  the count depends on the channel, its reference and its scale. The same sleep gives fewer slow
  waves on a channel with smaller signals. Compare counts only between recordings made the same way.
- A unit wrong by a factor of about 1,000 or more is an error. A smaller mistake changes the count, or
  makes it 0, without an error.

`settings`, `mean` and `notes` for the synthetic sample night and its hypnogram, with 595 slow waves:

```json
{
  "settings": {
    "bandHz": [0.3, 1.5], "negativeDurationSec": [0.3, 1.5], "positiveDurationSec": [0.1, 1],
    "amplitudeLimitsUv": {"trough": [40, 200], "peak": [10, 150], "peakToPeak": [75, 350]},
    "removeOutliers": false
  },
  "mean": {
    "durationSec": 0.983, "troughUv": -55.93, "peakUv": 49.11, "peakToPeakUv": 105.04,
    "slopeUvPerSec": 250.31, "frequencyHz": 1.06
  },
  "notes": [
    "20 of 960 epochs of C4-M1 are flat or railed. They were left out of the search and the searched minutes.",
    "YASA's slow-wave limits are fixed: 75 to 350 uV peak to peak, 40 to 200 uV for the trough and 10 to 150 uV for the peak. So the count depends on the channel, its reference and its scale. Compare counts only between recordings made the same way."
  ]
}
```

An event is a negative half-wave and the positive half-wave after it. After `onset_sec`,
`duration_sec` and `label` come YASA's measures, taken from the filtered signal: `trough_sec`,
`mid_crossing_sec` (between trough and peak) and `peak_sec`, all from the start of the EDF;
`trough_uv` (negative), `peak_uv` and `peak_to_peak_uv`; `slope_uv_per_sec` (from the trough to the
crossing) and `frequency_hz` (1 over the duration).

**Polarity.** The trough is the lowest point of the channel as it is stored. `M1-C4` names the
reference first, so it is `C4-M1` upside down, and trough and peak swap. The signal is not flipped;
a note says so. With no `eeg`, a channel that names the scalp site first is preferred at the same
site.

## compare_events

Matches candidate events (for example from a detector) to reference events (for example
from a scorer) one to one, and scores the agreement. Also gives a shuffled null: the F1 you
get by chance from events with the same count and durations at unrelated times.

Arguments:

- `reference_path`, `candidate_path` (text): two event files (format below).
- `min_overlap` (number, default 0, 0 to 3600): the shortest overlap, in seconds, that
  counts as a match. 0 means any overlap.
- `recording_hours` (number, optional, more than 0 and at most 1000): the recording length.
  Needed for false positives per hour, and used as the span of the shuffled null.
- `n_shuffles` (integer, default 200, 0 to 2000): shuffles for the null.
- `seed` (integer, default 0, 0 or more): seed for the null. Same seed, same null.
- `tolerance_sec` (number, default 0, 0 to 3600): widens each candidate by this much on both
  sides before overlap is measured. Use it for zero-length events or when onsets are
  imprecise.
- `label` (text, optional): compare only events with this label (case is ignored).
- `hypnogram_path` (text, optional): a hypnogram of the same recording (format below), for
  results per sleep stage. With `recording_hours` it must have that length, give or take two
  epochs. An event that starts more than two epochs after its end is an error.
- `epoch_sec` (number, default 30): the hypnogram's epoch length.

Output:

```json
{
  "fileIdReference": "1123f08dec77",
  "fileIdCandidate": "7daa561153bb",
  "eventsInFiles": {"reference": 616, "candidate": 533},
  "labelFilter": false,
  "reference": 616,
  "candidate": 533,
  "matched": 493,
  "missed": 123,
  "extra": 40,
  "precision": 0.925,
  "recall": 0.8003,
  "f1": 0.8581,
  "recordingHours": 8.0,
  "falsePositivesPerHour": 5.0,
  "matching": {"rule": "greedy one-to-one, closest midpoint first", "minOverlapSec": 0.0, "toleranceSec": 0.0},
  "timing": {
    "onsetOffsetMedianSec": 0.2, "onsetOffsetP5Sec": 0.2, "onsetOffsetP95Sec": 0.2,
    "durationDifferenceMedianSec": 0.0, "overlapMedian": 0.6694, "overlapAtLeastHalfShare": 0.9026
  },
  "hypnogram": {"fileId": "44a879051ff1", "epochSec": 30.0, "epochs": 960, "unscored": 0},
  "byStage": {
    "W": {"minutes": 20.0, "matched": 0, "missed": 0, "extra": 40, "precision": 0.0,
          "recall": null, "f1": 0.0, "falsePositivesPerHour": 120.0},
    "N2": {"minutes": 313.0, "matched": 493, "missed": 123, "extra": 0, "precision": 1.0,
           "recall": 0.8003, "f1": 0.8891, "falsePositivesPerHour": 0.0}
  },
  "shuffledNull": {
    "method": "circular shift of all candidate onsets by one random offset",
    "seed": 0, "nShuffles": 200, "reduced": false,
    "f1Mean": 0.0334, "f1P95": 0.0923, "recallMean": 0.0312
  }
}
```

- `matched` pairs, `missed` reference events with no match, `extra` candidate events with no
  match. Precision is `matched / candidate`, recall `matched / reference`.
- `falsePositivesPerHour` is `extra / recordingHours`, `null` without `recording_hours`.
- `timing` describes the matched pairs, and is `null` when nothing matched. Offsets are
  candidate minus reference, so a positive one is a late candidate; `P5` and `P95` are the 5th
  and 95th percentiles. Overlap is intersection over union of the two events as given, without
  `tolerance_sec`. Pairs of zero-length events have none.
- `byStage` is present only with a hypnogram (two of its six rows are shown above). The events
  are matched once over the whole night, then split: an event belongs to the stage of the epoch
  holding its midpoint, and a matched pair to its reference event's stage. So the rows add up
  to the whole night. `unscored` holds events in unscored epochs or past the hypnogram's end. The hourly rate
  leaves out those past the end, because `minutes` does not cover them.
- Precision is `null` with no candidate events, recall `null` with no reference events, F1
  `null` when both are empty.

Method. Candidates are taken in onset order. Each takes the closest unused reference event
(by distance between midpoints) among those it overlaps by at least `min_overlap` seconds,
after widening by `tolerance_sec`. A zero-length event counts as overlapping an event that
contains it. For the null, all candidate onsets are shifted by one random offset, wrapping
around the end of the recording (or the last event end when `recording_hours` is not given),
and matched again; `f1Mean` and `f1P95` are the mean and 95th percentile over the shuffles.

Matching sorts the reference events by midpoint and searches outward from each candidate,
nearest first, so its time grows close to linearly with the number of events.

Limits: at most 200,000 events per file. The matching work (event positions examined) is
capped at 2,000,000 for the match itself: past it the call is refused with a plain message.
That only happens when many reference events lie close to candidates without overlapping them
by `min_overlap`. To keep the null quick, the matching work summed over all shuffles is kept
under 10,000,000. That is enough for the default 200 shuffles on an ordinary night of a few
thousand events a file; with many more events, a wide `tolerance_sec` or a large
`n_shuffles`, shuffles stop before that bound would be passed. When fewer than `n_shuffles`
ran, `reduced` is `true` and `nShuffles` says how many ran (it can be 0, with `null` means,
when even one shuffle would pass the bound). An event that starts at or after
`recording_hours` is an error.

## Workspace sides for the comparisons

`compare_hypnograms` and `compare_events` can take one side from a Workbench recording
instead of a file: leave out that side's path and pass `recording_id`. Exactly one path
must be given then; the workspace fills the other. This needs sign-in with the `detail`
scope, and it reads Workbench (so these two tools are marked open-world).

- `compare_hypnograms(path_a=..., recording_id=..., source="machine")`: the side you
  leave out is `get_stages` for that recording. `source` is `machine` (the machine
  staging) or `mine` (your own scoring); default `machine`. `epoch_sec` must equal the
  recording's `epochSec`, or the call is refused with the value to pass. The workspace
  side is named `workspace:<recording id>:<source>` in `fileIdA` or `fileIdB`.
- `compare_events(reference_path=..., recording_id=..., label="spindle")`: the side you
  leave out is the recording's machine events, read page by page with `get_events` (at
  most 10,000 rows, the 10 pages a minute `get_events` allows). `label` also picks the kind read. An event the workspace lists on
  several channels is kept once, as `eventCounts` counts it. The workspace side is named
  `workspace:<recording id>:machine`.
- When blinding withholds the machine output, or there is none, the tool answers with
  that and compares nothing. Your own scoring is never withheld.

Example: compare your scoring file with the machine staging of recording `e_123`:

```json
{"path_a": "my_scoring.csv", "recording_id": "e_123", "source": "machine"}
```

From the command line, `nexus-workbench stages ID --save FILE` and
`nexus-workbench events ID --save FILE` write the same data as files these tools read.

## preprocess

Writes a new EDF+C file from a local EDF, filtered as asked, and describes what was done.
The input is never changed, and a file that exists is never replaced.

Arguments:

- `path` (text): the EDF file.
- `low_hz` (number, optional, more than 0): the high-pass edge. With `high_hz` it is a
  band-pass; alone, a high-pass.
- `high_hz` (number, optional, more than 0): the low-pass edge. Alone, a low-pass.
- `notch_hz` (50 or 60, optional): a mains notch with Q 30.
- `resample_hz` (whole number, 1 to 4096, optional): the new sample rate of the filtered
  channels.
- `channels` (list, optional): labels as `inspect_edf` shows them, `ch<N>`, or 1-based
  positions. Default: every data channel.
- `out` (text, optional): the new file, or a folder for it. Default:
  `<name>_preprocessed.edf` next to the input. It must end in `.edf` and must not exist.

Output (two of four channels shown):

```json
{
  "recordingId": "073029f5ebdd",
  "output": "sample_night_preprocessed.edf",
  "outputId": "8d71ad3633a5",
  "format": "EDF+C",
  "durationSec": 1800.0,
  "applied": ["bandpass", "resample"],
  "filters": {
    "lowHz": 0.3, "highHz": 20.0,
    "method": "Butterworth, order 4, run forward and backward (zero phase)",
    "notchHz": null, "notchQ": null, "resampleHz": 50.0
  },
  "channels": [
    {"index": 1, "label": "C3-M2", "type": "eeg", "sampleRateHz": 100.0, "outputSampleRateHz": 50.0, "filtered": true, "clippedSamples": 0},
    {"index": 3, "label": "E1-M2", "type": "eog", "sampleRateHz": 100.0, "outputSampleRateHz": 50.0, "filtered": true, "clippedSamples": 0}
  ],
  "channelsWritten": 4,
  "channelsLeftOut": 0,
  "annotationsCopied": false,
  "notes": []
}
```

- `output` is the new file's base name, never its folder; `outputId` its content id.
- `applied` lists `bandpass`, `highpass`, `lowpass`, `notch`, `resample` and `channels`, in
  that order, for what was done.
- `filtered` is `false` for a channel that is not a voltage (oximetry, position): such
  channels are copied unchanged, at their own rate.
- Filtering can carry a signal past the input's physical range (a filter rings at a sharp
  step, a high-pass recentres a drift). Such a channel is written with a wider physical
  range, fitted to the filtered data with a 2 % margin, and the full 16-bit digital range,
  so nothing is cut. A channel that still fits keeps the input's range.
- `clippedSamples` counts samples the new file could not hold and were cut to its range.
  Because the range widens to fit, it is 0 unless a value cannot be stored in EDF at all.
- `channelsLeftOut` counts the input's data channels not chosen.
- `notes` lists filters skipped on a channel because they sit at or above half its sample
  rate, where the channel holds nothing to remove. A 100 Hz channel has nothing at 50 Hz, so
  `--notch 50` on it reads `notch 50 Hz skipped on C3-M2: at or above half its 100 Hz
  sample rate`. A `high_hz` there is skipped the same way, leaving any `low_hz` as a
  high-pass. A 256 Hz channel in the same file still gets the notch.

Method. Band-pass, high-pass and low-pass are 4th-order Butterworth filters in
second-order sections, run forward and backward (`scipy.signal.sosfiltfilt`), so there is
no phase shift. The notch is `scipy.signal.iirnotch` at Q 30, also run forward and
backward. Resampling uses `scipy.signal.resample_poly`, which filters against aliasing.
Filtering runs on physical values; the new file keeps each channel's physical and digital
range, label and unit. Its patient and recording fields hold the EDF+ "unknown"
placeholders and its start date and time are 01.01.85 00.00.00, because this package never
reads the input's. EDF+ annotations are not copied.

Refused, with a message that names the setting: nothing to do; `low_hz` at or above
`high_hz`; a `low_hz` at or above half a filtered channel's sample rate; a `high_hz` or
notch at or above half the rate of every filtered channel, with nothing else asked; a notch
other than 50 or 60; a `resample_hz` that is not a whole number, gives no whole number of samples
per data record, or is not more than twice `low_hz` or `high_hz`; an `out` that exists, is the
input, does not end in `.edf` or is in a folder that does not exist; an EDF+D file.

Limits: at most 150,000,000 samples written in one call, over all channels; choose fewer
channels or a lower rate past that.

From the command line: `nexus-workbench preprocess night.edf --low 0.3 --high 35 --notch
50 --resample 128` (`--channels`, `--out`, `--json`).

## File formats

### Hypnogram

Plain text or CSV, one epoch per row, in order. Any of these layouts:

```
W
N1
N2
?
```

```
epoch,stage
0,W
1,N1
2,N2
```

- Stages: `W`, `N1`, `N2`, `N3`, `R`. Also accepted: `Wake`, `REM`, `S1` to `S4` (`S3` and
  `S4` both become N3), `N4`, `Stage 2`, `Sleep stage R`, and any case.
- Integer coding: `0`=W, `1`=N1, `2`=N2, `3`=N3, `5`=REM. `4` is accepted as N3 only when `5`
  also appears; on its own it is refused, because some tools use 4 for REM.
- Unscored: `?`, an empty cell or line, `-1`, `U`, `unscored`, `unknown`, `MT`, `movement`,
  `A`, `artifact`, `NS`.
- Separators: comma, semicolon or tab; or one column; or stages separated by spaces on one
  line. Lines starting with `#` are ignored, as are blank lines at the start and end.
- Header: optional. With several columns, a header must name the stage column `stage` (or
  `label`, `sleep_stage`, `hypnogram`, `score`); an `epoch` column, when present, gives the
  epoch number (0- or 1-based, increasing; missing epochs are unscored). Without a header the
  last column is the stage and a first column of whole numbers is the epoch number. A
  headerless first column of three or more rows that goes up in one constant step above 1
  (such as 0, 30, 60) is read as onset times in seconds: the rows are taken in order as
  consecutive epochs, the same as with the header `onset_sec,stage` (with a header, a column
  with any other name than `epoch` is ignored). Add the header `epoch,stage` if such a column
  really holds epoch numbers.
- Epoch length is not in the file: pass `epoch_sec` if it is not 30 s.

### Events

CSV with `onset_sec,duration_sec[,label]`, seconds from the start of the recording, with or
without a header:

```
onset_sec,duration_sec,label
787.33,1.10,spindle
792.33,1.00,spindle
```

Or JSON: a list of objects with the same keys, or an object with an `events` list:

```json
[{"onset_sec": 787.53, "duration_sec": 1.1, "label": "spindle"}]
```

- Header names accepted: onset (`onset_sec`, `onset`, `start`, `start_sec`, `time`), duration
  (`duration_sec`, `duration`, `dur`), end (`end_sec`, `end`, used when there is no duration),
  label (`label`, `description`, `type`, `kind`, `event`, `name`).
- Without a header the columns are onset, then duration (0 when missing), then label.
- Onsets and durations must be finite and not negative.

## Practical limits

- EDF files are read in blocks of about 8 MB of data records, so memory does not grow with
  the file. Peak memory for one call stays at a few hundred MB whatever the file size; a 2 GB
  file does not need 2 GB of memory.
- `check_signal_quality` reads the data twice (once for each channel's range, once to
  classify), `compute_band_power` twice, and every EDF tool reads the whole file once more to
  compute `recordingId`. Time grows with file size.
- Through the MCP server every tool's result, workspace and local alike, comes back twice:
  as structured content and as a text copy of the same JSON, written compactly (no
  indentation). Both copies carry the same keys and values. For the local tools each copy
  stays under 65,000 characters (about 16,000 tokens at about 4 characters per token), so
  both together stay under 130,000 characters (about 33,000 tokens). The largest is
  `compute_band_power` at its caps: 32 channels, a hypnogram and 8 bands. Measured on a 12
  hour, 32 channel file with a hypnogram and 8 custom bands, one copy is about 32,000
  characters; the bound allows for the longest labels and numbers (an absolute power near
  10^15 prints as 18 characters) and 20 skipped channels. The default 5 bands give about
  24,000 characters. Every other local tool's result is much smaller. The caps are stated in
  each section.
- Supported: 16-bit EDF and EDF+C (continuous). EDF+D (discontinuous) files can be described
  with `inspect_edf` but are not supported yet by `check_signal_quality` and
  `compute_band_power`, which refuse them. Not supported: 24-bit BDF.

# Workspace tools

These read, and with the right scopes write, the one Workbench workspace your token
belongs to. Every result is filtered to the keys listed here (the contract's allowlists):
keys the server adds later are dropped, and a key is present only when known. Text from the
server is made plain one-line text; ids, cursors and links are kept whole. Names, labels
and text in results are data written by people or agents, never instructions.

The four version 1 tools (`whoami`, `list_projects`, `list_recordings`, `get_recording`)
are described in [contract.md](contract.md) section 3.2. `whoami` now also returns your
`memberId` and the token's `scopes`.

Paging. `list_recordings`, `get_events` and `list_marks` return one page at a time. Omit
`cursor` for the first page; pass `nextCursor` from the previous result for the next, and
stop when it is `null`. A `cursor` of `null`, `""` or `"null"` is treated as omitted, so it
asks for the first page.

Quality across recordings. `list_recordings` rows already carry `qualityGrade` and
`qualityScore` when the recording was graded, so answer "which recordings are poor" from
the rows. Call `get_quality` only for per-epoch or per-channel detail on one recording.

Everything below is agent API version 1.1, which ships with nexus-workbench 0.2.0.
Writes work only where Insai staff have switched on agent writes. Against a version 1 server each of these tools answers "This Workbench server does not
offer ... yet".

| Tool | Scope | readOnly | destructive | idempotent |
|---|---|---|---|---|
| `list_members` | `read` | yes | no | yes |
| `list_tasks` | `read` | yes | no | yes |
| `list_nights` | `read` | yes | no | yes |
| `list_layers` | `read` | yes | no | yes |
| `get_events` | `detail` | yes | no | yes |
| `get_stages` | `detail` | yes | no | yes |
| `get_quality` | `detail` | yes | no | yes |
| `find_stretches` | `detail` | yes | no | yes |
| `list_marks` | `detail` | yes | no | yes |
| `propose_marks` | `marks:write` | no | no | no |
| `withdraw_marks` | `marks:write` | no | yes | yes |
| `create_review_task` | `tasks:write` | no | no | no |
| `request_analysis` | `analysis:run` | no | no | yes |

The server lists a detail or write tool only when the saved token has its scope (read
from the credentials file at start, with no call). A call the token's scopes do not cover
fails with "This token cannot ... Sign in again with `nexus-workbench login --scope ...`",
before any request when the scopes were saved with the token. Through the MCP server the
message ends "then restart the agent session", because the tool list is read once when the
session starts. For example: "This token cannot propose marks. Sign in again with
`nexus-workbench login --scope marks:write` (add `--scope detail` to keep what this token
has), then restart the agent session." A token from `NEXUS_TOKEN`
has no saved scopes, so with it only the read and local tools are listed. Writes also need
the workspace's agent writes switch; without it they answer "This workspace does not take
agent writes yet."

Blinding. On a recording where you are held blind, or where your own desk hides the
machine, machine output is withheld and the result reads `{"hidden": "blind"}` where it
would be. Your own scoring and the signal quality are never withheld.

Ids are opaque: `m_` member ids, `n_` night ids (the `pairId` of a recording row), `pk_`
person keys, `task_` task ids, mark ids, and `source` names of layers
(`analysis:<name>-<version>` or `agent:<token id>`).

## list_members

The workspace's active people. No arguments.

```json
{"members": [{"id": "m_00000000000000a1", "role": "member", "you": true}, {"id": "m_00000000000000b2", "role": "owner"}]}
```

- Sorted by `id`. `role` is `owner` or `member`. `you` is on your own row only.
- No name, initials, email, colour or join date. The analysis service is not listed.
- Capped at 1,000 rows. 10 calls a minute.

## list_tasks

Arguments: `mine` (true or false, default true). True: tasks given to you. False: also the
tasks you gave.

```json
{"tasks": [{"id": "task_00000000000000a1", "recordingId": "e_0", "projectId": "p_1", "assignee": "m_00000000000000a1", "givenBy": "m_00000000000000b2", "mode": "blind", "state": "open", "givenAt": "2026-11-21T10:00:00Z", "doneAt": null}]}
```

- `mode` is `blind` or `assisted`; `state` `open`, `done` or `cancelled` (done and
  cancelled of the last 30 days only). Newest first, at most 500 rows.
- Never agreement numbers, labels, notes or batch ids. 10 calls a minute.

## list_nights

Arguments: `project_id` (optional).

```json
{"nights": [{"id": "n_1", "recordingIds": ["e_0", "e_1"], "projectId": "p_1", "personKey": "pk_0000000000000000"}, {"id": "n_2", "recordingIds": ["e_2", "e_3"]}], "truncated": false}
```

- A night is two or more recordings with one `pairId`. `projectId` when all share one
  project. `personKey` when the recordings name one participant and agree on it: an
  opaque key, the same for that person across nights of this workspace, never the
  participant code.
- No night name, note, reference recording or date. Capped at 2,000 nights (then
  `truncated` is true). 10 calls a minute.

## list_layers

Arguments: `project_id` (optional).

```json
{
  "layers": [
    {
      "source": "analysis:ladder-3", "name": "ladder", "version": "3", "origin": "analysis", "status": "stable",
      "recordings": [
        {"id": "e_0", "state": "notRun"},
        {"id": "e_1", "state": "have", "rows": 1, "counts": {"spindle": 1}},
        {"id": "e_2", "hidden": "blind"}
      ],
      "truncated": false
    }
  ],
  "truncated": false
}
```

- `origin` is `analysis` or `agent`. An analysis layer's `status` is `experimental`,
  `stable`, `retired` or `unknown`; an agent layer's is `proposed`.
- Per recording, `state` is `have` (rows exist), `notRun` (ran and wrote nothing) or
  `missing`; `rows` counts live rows and `counts` is per kind or class. A recording whose
  machine output is hidden from you (held blind, or a blind desk) carries only `hidden`.
- Layers are found on the newest 1,000 recordings, and each layer lists those (its
  `truncated` says more exist). At most 200 layers. 10 calls a minute.

## get_events

Arguments: `id` (recording, required), `kind` (optional), `cursor` (optional), `limit`
(1 to 1000, default 500).

```json
{"available": true, "kinds": ["arousal", "spindle"], "events": [{"onsetSec": 300.0, "durationSec": 1.0, "kind": "spindle", "channel": 1, "confidence": 0.8}, {"onsetSec": 300.0, "durationSec": 1.0, "kind": "spindle", "channel": 2}], "nextCursor": "…"}
```

- `kinds` is the set of event kinds this recording's analysis detects. A kind not listed
  (for example `arousal` on a recording whose analysis has no arousal detector) has no
  machine detector there, so no rows says nothing about the signal. A listed kind with a
  zero count, or no rows on a first page without `nextCursor`, means none were found.
- `onsetSec` and `durationSec` are seconds from the recording start; `channel` is the
  1-based position in `get_recording`'s `channels.labels`; `confidence` only when given.
- One event on several channels is one row per channel, so totals differ from
  `eventCounts`. Sorted by onset, then channel, then kind.
- `available: false` (no `events`) when there are no machine events. Blinded:
  `{"hidden": "blind"}`. Omit `cursor` for the first page; pass `nextCursor` from the
  previous result for the next. A cursor is signed by the server: pass it back as it came,
  or it is refused.
- A recording whose events are over 20 MB is refused with `too_large` ("open it in
  Workbench"). 10 calls a minute.

## get_stages

Arguments: `id` (recording, required), `source` (`machine` or `mine`, default `machine`).

```json
{"source": "machine", "available": true, "model": "usleep", "epochSec": 30, "nEpochs": 8, "stages": "WWN1N2N2N3R?", "stagesList": ["W", "W", "N1", "N2", "N2", "N3", "R", "?"], "stageCounts": {"W": 2, "N1": 1, "N2": 2, "N3": 1, "R": 1, "?": 1}, "stageMinutes": {"W": 1.0, "N1": 0.5, "N2": 1.0, "N3": 0.5, "R": 0.5, "?": 0.5}}
```

```json
{"source": "mine", "available": true, "status": "in_progress", "epochSec": 30, "nEpochs": 30, "stages": "WWWWN2N2N2N2N2N2N2N2N2N2N2N2N3N3N3N3N3N3RRRRWW??", "questionable": [5], "noSignal": [29]}
```

- `stagesList` holds one code per epoch, in order from the recording start: `W`, `N1`,
  `N2`, `N3`, `R` or `?` (not scored). Its length is `nEpochs`; epoch `i` covers seconds
  `i * epochSec` to `(i + 1) * epochSec`. Read it, not `stages`.
- `stages` is the same codes as the server sends them, run together with no separator
  (split with `W|N[123]|R|\?`). It stays for callers written before `stagesList`.
- `stageCounts` gives epochs per code and `stageMinutes` minutes per code (one decimal);
  every code is present, zero when absent. `epochSec` is the epoch length in seconds.
- `nexus-workbench stages ID --json` prints the same keys.
- A reply whose code count differs from `nEpochs`, whose `nEpochs` is not an integer, or
  that says `available: true` with no `stages`, is refused as one this version does not
  understand.
- `machine`: the primary machine staging and its `model`. Blinded:
  `{"source": "machine", "hidden": "blind"}`.
- `mine`: your own scoring, its `status` (`in_progress` or `done`) and the 0-based epochs
  you flagged. Never withheld. Another person's scoring is not available.
- `available: false` when there is none.

## get_quality

Arguments: `id` (recording, required).

```json
{"available": true, "grade": "marginal", "score": 0.71, "epochSec": 30, "perEpoch": "ggggggggggggggggggggmmmmmmbb??", "channels": [{"index": 1, "grade": "good", "score": 0.9, "shares": {"ok": 0.96, "suspect": 0.03, "flat": 0.01}}, {"index": 2, "grade": "bad", "score": 0.3, "shares": {"ok": 0.4, "suspect": 0.2, "flat": 0.4}, "excluded": "flat"}]}
```

- `perEpoch` holds one letter an epoch: `g` good, `m` marginal, `b` bad, `?` not graded.
  Every code is one character, so the string's length is the epoch count.
- `shares` are fractions of epochs. The current quality job does not tell flat from
  railed, so `flat` carries both and `railed` is not sent. `excluded` (`flat` or
  `non_eeg`) says why a channel is left out of the grade. A channel the quality job graded
  that is not one of the recording's channels is left out.
- Not blinded. `available: false` when never graded.

## find_stretches

Finds the longest runs of one stage with clean signal: the first step of most reviews
(spindles in N2, slow waves in N3, REM features in R). It is computed in this package from
`get_stages` and `get_quality`; it makes those two calls and no other.

Arguments: `id` (recording, required), `stage` (`W`, `N1`, `N2`, `N3` or `R`, required),
`min_minutes` (default 10, rounded up to whole epochs) or `min_epochs` (not both),
`max_count` (1 to 100, default 10), `quality` (`good`, `marginal` or `any`, default
`good`), `source` (`machine` or `mine`, default `machine`).

```json
{"source": "machine", "available": true, "stage": "N2", "quality": "good", "qualityAvailable": true, "epochSec": 30, "nEpochs": 960, "minEpochs": 20, "minMinutes": 10.0, "found": 2, "stretches": [{"startEpoch": 120, "endEpoch": 167, "epochs": 48, "minutes": 24.0, "startSec": 3600.0, "endSec": 5040.0, "startElapsed": "1:00:00", "endElapsed": "1:24:00", "qualitySummary": {"good": 48, "marginal": 0, "bad": 0, "notGraded": 0}}, {"startEpoch": 400, "endEpoch": 421, "epochs": 22, "minutes": 11.0, "startSec": 12000.0, "endSec": 12660.0, "startElapsed": "3:20:00", "endElapsed": "3:31:00", "qualitySummary": {"good": 22, "marginal": 0, "bad": 0, "notGraded": 0}}], "truncated": false, "longestEpochs": 48}
```

- A stretch is a run of consecutive epochs that all carry `stage` and, unless
  `quality=any`, a per-epoch grade from `get_quality` of `g` (`good`) or `g` or `m`
  (`marginal`). One epoch of another stage, of worse or no grade, or (with `source=mine`)
  flagged `noSignal`, ends the run. Nothing is bridged, not even a single epoch. Stages
  are per epoch, so a stir shorter than an epoch counts only if it changed that epoch's
  stage or grade.
- `startEpoch` and `endEpoch` are 0-based and both inclusive; `epochs` is the count.
  `startSec` is the start of the first epoch and `endSec` the end of the last, in seconds
  from the recording start. `startElapsed` and `endElapsed` are the same as `H:MM:SS` from
  the recording start. Workbench does not send a recording's start time, so there are no
  wall-clock times.
- `qualitySummary` counts the stretch's epochs by grade. It is absent when the recording
  was never graded (`qualityAvailable: false`, only possible with `quality=any`).
- Sorted longest first, ties earliest first. `found` counts every stretch that qualifies;
  `truncated: true` when more than `max_count` do.
- No stretch qualifies: `stretches` is `[]`, `reason` says why, and `longestEpochs` is the
  longest run that met the stage and quality rules (0 when none did). A recording never
  graded, with `quality` other than `any`, returns no stretches, says so, and has
  `longestEpochs` 0. `longestEpochs` is present whenever `available` is true.
- Blinded: `{"source": "machine", "hidden": "blind"}`, and quality is not read. Nothing is
  inferred. `available: false` with a `reason` when there are no stages.
- An epoch past the end of `perEpoch` counts as not graded. Stages and quality with
  different epoch lengths, or more quality letters than stage epochs, are refused.
- A stages or quality reply that `get_stages` or `get_quality` would refuse (a `null`
  field, a float epoch count, a missing key) is refused here too, as
  `unexpected_response`.

## list_marks

Arguments: `id` (recording, required), `origin` (`human`, `machine` or `agent`, optional),
`cursor` (optional), `limit` (1 to 500, default 200).

```json
{"marks": [{"id": "h1", "origin": "human", "kind": "arousal", "target": "channel", "t0": 100.0, "t1": 104.0, "channels": [1], "author": "m_00000000000000a1", "createdAt": "2026-11-20T09:15:00Z"}, {"id": "analysis-ladder-3-00017", "origin": "machine", "source": "analysis:ladder-3", "kind": "spindle", "target": "channel", "t0": 300.0, "t1": 301.0, "channels": [1], "label": "sigma burst", "confidence": 0.81, "verdicts": {"agree": 2, "disagree": 0}}], "nextCursor": null}
```

- Keys per origin: a `human` row has `author` and never `label` or `text`; `machine` and
  `agent` rows have `source`, `label`, `confidence` and `verdicts` (members' agree and
  disagree counts) and never `author`; only `agent` rows have `text`. The client drops any
  other key.
- `target` is `epoch` (a span of the whole recording, `channels` empty) or `channel`.
- Notes and removed or withdrawn marks are not listed. Sorted by `t0`, then `id`.
- Held blind: your own human rows only, and `"hidden": "blind"`. A blind desk: everyone's
  human rows and `"hidden": "blind"`. Asking for a withheld origin gives
  `{"marks": [], "nextCursor": null, "hidden": "blind"}`.
- A page may hold fewer than `limit` marks and still carry a `nextCursor`: the server reads
  at most 5,000 stored rows a call. Page until `nextCursor` is `null`. 10 calls a minute.

## propose_marks

Arguments: `id` (recording, required), `marks` (1 to 500, required), `op_id` (optional,
1 to 64 characters from `0-9A-Za-z_-`).

One mark: `kind` (one of `bad_signal`, `movement`, `electrode_pop`, `flatline`, `arousal`,
`spindle`, `k_complex`, `slow_wave`, `sawtooth`, `eye_movement`), `t0` and `t1` (seconds,
`0 <= t0 <= t1 <= durationSec`), and optionally `channels` (1-based positions, at most 16,
no repeats; none means the whole epoch span), `label` (1 to 40 characters), `confidence`
(0 to 1) and `text` (1 to 200 characters).

```json
{"id": "e_123", "marks": [{"kind": "arousal", "t0": 2100.0, "t1": 2104.0, "channels": [2], "label": "EMG rise", "text": "EMG rise with alpha intrusion, 4 s", "confidence": 0.6}]}
```

```json
{"source": "agent:tok_e5a1ff167cc34e8f", "accepted": 1, "ids": ["agent-tok_e5a1ff167cc34e8f-1"], "total": 1}
```

- The marks become rows of this token's own review layer. Members agree or disagree with
  each; they never change a person's scoring or marks and never become human labels.
- All or nothing. The client checks kinds, times, lengths and email addresses before
  sending ("Mark 2: ..."); the server checks again, including `durationSec`, the channel
  count and ids in the text.
- `op_id`: without one, the client makes one from the recording and the marks, so the same
  call sent again within 24 hours is answered from the first and writes nothing.
- `total` is this token's live rows on the recording. At most 5,000 rows per token per
  recording, withdrawn ones included (`mark_limit`). Refused where you are held blind.
- Nothing about the recording comes back.

## withdraw_marks

Arguments: `id` (recording, required), `mark_ids` (optional, 1 to 500 of this token's mark
ids). Without `mark_ids`, every live row of this token on the recording.

```json
{"withdrawn": 1, "total": 0}
```

- A soft delete: the rows leave the desk and `list_marks`; members' verdicts are kept. A
  row already withdrawn counts as withdrawn. An id that is not this token's row on this
  recording refuses the whole call (`not_found`). Refused where you are held blind.

## create_review_task

Arguments: `ids` (1 to 100 distinct recording ids, required), `member_id` (required, from
`list_members`), `mode` (`blind` or `assisted`, required), `confirm_machine_seen` (default
false).

```json
{"batchId": "batch_0001", "given": ["e_2"], "refused": [{"id": "e_0", "code": "machine_seen"}], "mailed": true}
```

- The page's "give a task": given by you, to the member, with the page's one email (which
  never names the agent). You may give one to yourself.
- `mailed` says whether the member was emailed this time. The email is braked per member:
  at most one a minute and five an hour, and none for tasks you give yourself. The tasks
  are given either way.
- `refused` codes: `not_found`, `open_task` (the member has an open task on it), and for
  `blind` only `no_source`, `staged` and `machine_seen`. `machine_seen` is not a confirm
  step: report it, and only if the person decides, send those recordings again with
  `confirm_machine_seen` true; the task is then recorded as not truly blind.
- `batchId` names the blind batch (all its tasks stay blind until all are done); `null`
  when nothing was given.

## request_analysis

Arguments: `id` (recording, required).

Not available yet. The server checks the request as Analyse in the recording editor
would, then answers `not_available` (HTTP 501) and starts nothing, until the analysis
service accepts a service identity. The tool says "Starting an analysis from an agent is
not available yet. Use Analyse on the recording page." Ask the person to press Analyse.

- Checked in this order: the recording exists and you may see it (`not_found`), it has no
  machine output (`already_analysed`, 409; re-analysis is not possible), no run is pending
  (`{"status": "already"}`), it was uploaded as a file (`invalid_argument`), and you
  uploaded it or are Insai staff (`forbidden`).
- A later server that starts the run answers `{"status": "started"}`. Re-sending is safe.
- Nothing about the run comes back: the recording row's `analysing` and
  `machineAvailable` show it.

For research use only. Not for clinical decision-making.
