# SNIRF export

Research builds can export a scan as a [SNIRF](https://github.com/fNIRS/snirf)
file (version 1.1), the HDF5-based format most fNIRS tools read.

**How to get it:** open **History**, tick one or more scans, and click
**Export SNIRF**. One scan opens a save dialog suggesting `<label>.snirf`;
several scans go to a folder you pick, one `<label>.snirf` each. Interrupted
scans and scans recorded on a Clinical build can't be exported.

The file is built from the scan database and has the same rows and values as
the [exported scan CSV](csv-formats.md#exported-scan-csv): one row per frame
that has at least one value, final dark-corrected values. A missing value is
`NaN`.

> **Placeholder geometry.** The optode positions and the wavelength in
> `/nirs/probe` are a schematic placeholder, not measurements. Every file says
> so in `/nirs/metaDataTags/ProbeGeometryStatus` (`placeholder`) and in
> `/nirs/probe/coordinateSystemDescription`.

## Contents

| Location | Content |
|---|---|
| `/formatVersion` | `1.1` |
| `/nirs/metaDataTags` | `SubjectID`, `MeasurementDate` and `MeasurementTime` (scan start, UTC), `LengthUnit` `mm`, `TimeUnit` `s`, `FrequencyUnit` `Hz`, plus `ManufacturerName`, `Model`, `AppVersion`, `SdkVersion`, `ScanID`, `SessionLabel`, `Operator`, `LeftCameraMask`, `RightCameraMask`, `ScanNotes`, `DataDescription`, `AuxCameraTemperatureColumns`, `ProbeGeometryStatus`. |
| `/nirs/data1` | Dark-subtracted mean intensity per camera, in DN. `dataType` 1 (continuous-wave amplitude). |
| `/nirs/data2` | Processed values, `dataType` 99999. Three blocks of channels in the same camera order: `BFi` (Blood Flow Index), `BVi` (Blood Volume Index) and `contrast` (speckle contrast). `BVi` and `contrast` are this app's labels; the SNIRF specification defines none for them. |
| `/nirs/data*/time` | Seconds since scan start, one value per row: the earliest camera timestamp of the frame. |
| `/nirs/probe` | Two sources (`SL`, `SR`: one laser per module) and sixteen detectors (`L1`…`L8`, `R1`…`R8`: the cameras), with 2D and 3D positions in mm. |
| `/nirs/aux*` | `frame_id`; `dark_frame` (1 on a dark-frame row, whose values are interpolated); `camera_temperature` in °C, 16 columns `L1`…`R8`; and, when the scan recorded it, `imu_accel_dev` (g) and `imu_gyro` (°/s), columns left then right module. |

Only cameras that delivered data get a channel. Each channel's
`measurementList` entry names its camera with `detectorIndex` (1–16, `L1` = 1,
`R1` = 9) and its module's laser with `sourceIndex`.

BFI and BVI are the device's calibrated indices, nominally 0 to 10 and not
clamped; see [What the values mean](csv-formats.md#what-the-values-mean). They
are not diffuse-correlation flow coefficients.

Not in the file: the `quality` column, raw histograms, console telemetry and
stimulus markers (the app records none).
