# openmotion-bloodflow-app — Claude guide

PyQt6 + QML clinical desktop app for blood flow / volume monitoring. Consumes the `omotion` package from `openmotion-sdk` (installed editable from `../openmotion-sdk`).

Cross-repo context: [../CLAUDE.md](../CLAUDE.md). SDK details: [../openmotion-sdk/CLAUDE.md](../openmotion-sdk/CLAUDE.md).

## Run / build

```powershell
# Dev setup — SDK is installed editable from the sibling repo
pip install -r requirements.txt
pip install -e ../openmotion-sdk

python main.py                          # run the app

powershell -File scripts\build_nuitka.ps1 -Variant research   # native onefile → dist\research\Open-Motion\Open-Motion.exe (#548)
python -m PyInstaller -y openwater.spec # PyInstaller fallback → dist/Open-Motion.exe (onefile, #547)
.\build_and_zip.ps1                     # build + package all 4 artifacts (LOCAL; CI never builds both in one place, #573)

# 4 artifacts: Clinical/Research × Portable/Installer
#   Open-Motion-<ver>.zip                (Clinical portable)
#   Open-Motion-Research-<ver>.zip       (Research portable)
#   build/installer/Open-Motion-Setup-<ver>.exe          (Clinical installer)
#   build/installer/Open-Motion-Research-Setup-<ver>.exe (Research installer)
# build_and_zip.ps1 runs PyInstaller once, then scripts/package_artifacts.ps1
# loops the variants. Installers are skipped with a warning if WiX isn't found;
# scripts/package_artifacts.ps1 -SkipInstaller forces portable-only.
```

- Tested on **Python 3.13.5**; `requirements.txt` pins PyQt6 6.11.0 (Qt 6.11.2, #680), pandas, numpy, matplotlib, pyusb, libusb1, PyInstaller 6.11.1, flake8 7.1.1.
- No `pyproject.toml`; pure `requirements.txt`.
- QML does **not** hot-reload — restart the app to pick up `.qml` changes.

### macOS (.app + DMG)

```bash
brew install libusb                  # PyUSB backend; bundled from /opt/homebrew/lib
pip install --upgrade "pyinstaller>=6.13"
./build_macos.sh                     # → "dist/Open-Motion Research.app" + dist/Open-Motion-Research-<ver>-macOS.dmg
```

`APP_NAME = "Open-Motion Research"` (set in both the script and the spec
heredoc) names the `.app`, the executable inside it and the DMG volume. The DMG
file name is spelled out separately as `Open-Motion-Research-<ver>-macOS.dmg`
(#664), which `release-build.yml` globs. The name has a space, so keep every
path built from it quoted.

CI builds it too: the `build-macos` job in `release-build.yml` (macos-15, Apple
Silicon) attaches the DMG to the **same** GitHub Release as the Windows
artifacts, so every tagged release carries one.

- **`openwater_macos.spec` is generated, not authored.** `build_macos.sh` rewrites
  it from an inline heredoc on every run. Edit the heredoc — a change made only
  to the tracked `.spec` is silently discarded on the next build, and the tracked
  copy has drifted from the heredoc before.
- **The two specs are maintained separately and have diverged.** `openwater.spec`
  and the macOS heredoc bundle different resource sets; a resource added to one
  and not the other goes missing in that platform's build with no error at build
  time (issue #432 — the replay sample scan). Add bundled resources to **both**.
- **macOS is research-only.** `main.py` forces `clinicalMode` off on darwin,
  overriding both the bundled config and the `--clinical` dev flag — `clinicalMode`
  drives `require_encrypted_db`, and the SDK refuses the scan-db keystore on
  macOS, so a "clinical" macOS session cannot start at all.
- **`portableMode` does not apply.** Both variants write to
  `~/Library/Application Support/Openwater` (`utils/app_paths.py`); writing inside
  `Open-Motion Research.app` would invalidate its code signature. That is where `logs/` and
  `data/` live on a Mac.
- **PyInstaller 6.11.1 (the `requirements.txt` pin) does not work here** — it
  creates Qt framework symlinks twice and dies with `FileExistsError` on
  `Versions/Current/*`. CI overrides the pin for the macOS job only.
- **Ad-hoc signed, not notarized** (`codesign --sign -`). A *downloaded* DMG is
  quarantined by Gatekeeper: first launch needs right-click → Open, or
  `xattr -dr com.apple.quarantine "/Applications/Open-Motion Research.app"`. The `xattr -cr`
  in the build script only cleans the build machine's copy.

## Layout

| Path | What lives here |
|---|---|
| `main.py` | Entry point. PyQt app, QML engine, logging. Registers `MotionInterface` as a QML singleton. |
| `motion_connector.py` | **~6,800 lines.** Single `MotionConnector` QObject — all UI⇄hardware glue, ~64 signals / ~80 slots. State machine constants around line 252; transitions in `update_state` (~line 1947). |
| `motion_config.py` | FPGA model + laser-parameter helpers (extracted in May 2025 for reuse). |
| `headset_orientation.py` | Upside-down headset check (#809). `runContactQualityCheck`'s worker reads each sensor's accelerometer (one-shot `imu_get_accelerometer`, 5 reads averaged; the firmware inits the IMU at boot, so no `imu_on`) before the SDK check, and `assess_orientation` compares the sign of Y with `UPRIGHT_Y_SIGN` (worn normally: left ≈ −1 g, right ≈ +1 g; the modules are mirrored). It decides only on a static ~1 g reading with ≥ 0.5 g on Y and both modules agreeing, so a patient lying down never warns. Inverted → `headsetOrientationChecked` puts a banner in the CQ dialog (title "Check headset orientation"), logs at WARNING and audits `headset_orientation_inverted`; it never fails the check. Research Start skips the CQ check, so there it only runs on Check. Tests: `tests/test_headset_orientation.py`. |
| `app_updater.py` | The in-app self-updater (GitHub release check, download, Authenticode check, detached install handoff). **Compiled out of clinical builds** (#543): `motion_connector.py` imports it only when the compiled `CLINICAL_MODE` is False and `openwater.spec` excludes it from the clinical bundle; the connector keeps the `checkForUpdates` / `applyUpdate` slots and update signals in every variant as no-ops. A source run with `--clinical` still has the module (constant unchanged) and relies on the runtime `clinicalMode` guard. **Signature policy (#544):** a downloaded bundle installs only if `WinVerifyTrust` (direct ctypes call, no PowerShell) reports a valid chained Authenticode signature **and** the signer's SHA-256 thumbprint is in `ACCEPTED_SIGNER_SHA256` (the Openwater EV certificate; add the successor there before rotating). Unsigned bundles, including every dev/rc pre-release under the current signing quota policy, are refused with a message pointing at the releases page. **Portable builds never install the app (#597):** the Setup bundle would turn them into an installed copy whose data root is `%LOCALAPPDATA%`, orphaning the scans next to the exe. The offer still shows, but its button is "Download" (`openAppReleasePage` → the release page), "Update all" covers firmware only, and `apply_update` refuses a `portableMode` config. Firmware updates work as usual. |
| `mcp_server.py` / `mcp_tools.py` | The MCP server for AI assistants (#818): protocol + loopback HTTP, and the tools. **Compiled out of clinical builds** like `app_updater.py`, the service tool included. **Read and write, within bounds** (Ethan, 2026-12-21): reading tools, plus control tools (start/stop scan, contact check, subject, notes, PREFERENCE settings, export, show a scan) while `mcpControlEnabled` (PREFERENCE, default on) is set. **Out of bounds: deleting scans, anything that changes the audit log, firmware/app updates, calibration, the engineering unlock, the server's own switches and token**; `tests/test_mcp_server.py` pins both tool lists, so a new tool is a decision. Start/Stop/Check are not connector calls: `request_remote_action` emits `remoteActionRequested`, and `BloodFlow.remoteAction` emits the button panel's own signals, so a tool call runs exactly a click's path and writes a click's audit events; each control call is also audited as `mcp_action`. Handlers run on server threads: reads use cached connector values, the locked plot buffers or their own `ScanDatabase`; anything touching connector state or the UI is queued to the GUI thread (`mcp_tools._GuiThread`); never a device. Standard library only, no `mcp` package in the bundle. Off by default (`mcpServerEnabled`, PREFERENCE); the token lives in the `settings` table as `mcpToken` and is not a config key. User guide: [docs/mcp-server.md](docs/mcp-server.md). |
| `engineering_unlock.py` | The engineering-mode unlock (#706). **Compiled out of clinical builds** like `app_updater.py`: `motion_connector.py` imports it only when `CLINICAL_MODE` is False or `SERVICE_BUILD` is True, and `openwater.spec` / `scripts/build_nuitka.ps1` leave it and `components/EngineeringUnlockModal.qml` out of any other clinical bundle. `main.qml` loads that QML through a `Loader` gated on `MotionInterface.engineeringUnlockAvailable`, and the loaded prompt puts its own double-click area on the header logo (`WindowMenu.logoItem`), so a clinical exe has no unlock module, no prompt and no logo double-click handler. **Two rules:** a clinical build has no engineering toggle unless it is the service tool, and Research (plus the service tool) keeps the plaintext engineering password. The literal is defined only here, so a clinical exe doesn't carry it; `unlockEngineeringMode(password)` checks it in Python (`hmac.compare_digest`), sets `engineeringMode` and audits `engineering_mode_unlocked` / `engineering_unlock_failed`. `setConfig` / `saveConfigs` refuse `engineeringMode = True` in every build (only False, the "Disable engineering mode" button, gets through), and `runCalibration` / `runTestScan` refuse without engineering mode. A `--clinical` source run still has the module and relies on the runtime `clinicalMode` check, like the updater. |
| `pages/BloodFlow.qml` | Main scan page: patient info, sensor config, trigger. The only page `main.qml` loads. |
| `components/PlotViewer.qml` | Real-time + replay BFI/BVI plot viewer (pan/zoom DVR, autoscale). |
| `components/UpdateBanner.qml` + `components/UpdatesModal.qml` | Unified updates UX (#514): one banner for app **and** firmware offers; "Review" (or the first detection of a new item+version, deferred while a scan/check runs) raises `UpdatesModal` at z 10500 above every page modal. Per-item Update, or **Update all** → connector `startUpdateAll`, which flashes firmware sensors-first (`BATCH_FIRMWARE_ORDER` = left, right, console), stops at the first failure, then runs the app install (quits + relaunches). A flashed device drops out of the offer until its power-cycle reconnect. Research-only like both updaters. **After a console flash (#767)** the Safety EE/OPT FPGAs latch: the update resets only the STM32, the FPGAs stay powered, and the board's R176 pulls `nTRIG` low, so the trigger buffer is enabled while the MCU isn't driving it (every reset and the whole DFU session) and the floating PC6 fires real TA pulses. The bit varies from flash to flash: `RATE_LOWER_LIMIT_FAIL` (0x04) on 2026-11-19, `PULSE_WIDTH` (0x02) on 2026-11-20. The connector sets the STATE key `consolePowerCyclePending` when a console flash **starts** (DFU entry alone latches, and `update()` returns only after the console is back and has reported the latch), asks for a power cycle (sticky toast tagged `console_power_cycle`, console row text), and while it is pending treats a latch of only 0x04 and/or 0x02 as expected (`POST_FLASH_LATCH_BITS`): laser shut down and scans refused as usual, but no E-203 / "contact support". The peak bit (0x01) still raises E-203. No console firmware change is planned (Ethan, 2026-11-20). The flag clears once the interlock reads clear 10 s after the console (re)connects. **Bootloader modules (#798):** `firmware_update_errors.py` words every bootloader failure for the operator (what is wrong, whether anything was written, power-cycle / contact support) instead of the SDK's developer text, which stays in the log. Before the DFU reset `_flash_device` refuses when another module already sits in DFU, and when a module running from the bootloader slot (`get_boot_mode`) has no signed image in the download, so neither case resets a device or marks the console power cycle. |
| `components/SettingsModal.qml` | Settings overlay (opened from BloodFlow — there is no `pages/Settings.qml`). |
| `components/HistoryModal.qml` / `LogsModal.qml` | Scan history and the audit log. **Neither is password-protected in any build** (requirement, #703): Delete asks an "are you sure" confirm (`components/ConfirmModal.qml`, the generic confirm dialog; `PasswordPromptModal` is for real password checks only) and is audited (`scan_deleted`); Settings → Audit Log → View Logs opens the log directly. Don't add a password back without a requirement change. |
| `pages/scan/` | `ScanRunner.qml` plus task QMLs: `CaptureDataTask`, `ContactQualityCheckTask`, `FlashSensorsTask`, `SetTriggerTask`. Newer orchestration suite. |
| `components/` | 25 reusable QML components — `SettingsModal`, `ContactQualityModal`, `CameraDot`, `TestResultsWindow`, etc. |
| `config/app_config.py` | **Compiled** app config (#546): the ~80 flags / thresholds the JSON used to carry, same keys and order, each in one of four tiers (`CONSTANT_KEYS` / `SESSION_KEYS` / `PREFERENCE_KEYS` / `STATE_KEYS`). `CLINICAL_MODE` at the top is stamped per variant by the build, and `SERVICE_BUILD` next to it (#706) by a local clinical service-tool build only. `config/tec_params.py` holds the TEC DAC setpoints. There is no JSON config any more, shipped or writable. |
| `utils/settings_store.py` | The `settings` table in `scans.db` — where PREFERENCE/STATE keys persist (SQLCipher-encrypted + HMAC on clinical builds). Replaced `app_config.local.json`; a leftover one from an older install is ignored (nothing reads it), so preferences on that machine start from the compiled defaults. |
| `resources/sample_scan.csv` | Real exported scan (History → Export CSV / SDK `materialize_corrected_csv` per-cam wide format). Offered — never auto-loaded — into the replay viewer when a **research build** boots with **no device connected** (#314): the startup connection watchdog raises `components/SampleScanOfferModal.qml`, and only accepting it binds the sample. Clinical builds never see the offer. Swap this one file to change the sample dataset. Bundled by `openwater.spec` (targeted `datas` entry); located at runtime via `utils.resource_path.resource_path("resources", "sample_scan.csv")`. Parsed DB-free by `data_sources.load_csv_scan_buffers` → `PastScanSource(preloaded_buffers=…, scan_db=None)`; the user's real `scans.db` is never touched. |
| `openwater.spec` | PyInstaller spec, **onefile** since #547: the build output is the single `Open-Motion.exe` with every bundled byte (bytecode archive, Qt/native DLLs, QML, assets, sample scan) appended to it, so the Authenticode signature covers all of it. Custom logic mirrors the vendored libusb DLLs to `_vendor\` at the bundle root so `rthook_libusb_paths.py` finds them in the extraction directory. The spec refuses a dist directory that still holds a onedir `_internal\` tree. See "Packaging" below. |
| `utils/frozen.py` | The one answer to "built executable?" and "which exe / where are resources?" for PyInstaller **and** Nuitka (#548). Nothing else may read `sys.frozen`, `sys._MEIPASS` or `sys.executable`. |
| `scripts/build_nuitka.ps1` | Opt-in native compile (#548); same output path as the PyInstaller build. See "Native compile with Nuitka". |
| `sdk-version.txt` | The one place the release SDK is pinned (#545): rc/prod CI builds install exactly this `openmotion-sdk` release and fail if the installed version differs; the per-release SBOM asserts the same line. Dev builds and the editable local setup ignore it. |
| `vendor/sqlcipher3/` | The sqlcipher3 wheels `requirements.txt` installs on Windows (#682): 0.6.2 rebuilt against SQLCipher 4.19.0 + OpenSSL 3.5.9 by `.github/workflows/sqlcipher3-wheels.yml` from `pins.txt` and `conanfile.py`. See "Branching and releases" below and the README there. |
| `tests/` | Hardware-in-loop pytest suite, ~23 files. Markers: `@pytest.mark.dev` (~1–2 min) and `@pytest.mark.release` (~6–8 min); both are run by hand against hardware since the automated HIL workflow was retired on 2026-09-18 (#571). CI runs none of them. |

**Note:** the old `motion_singleton.py` no longer exists — connector logic was consolidated into `motion_connector.py` and registered as a QML singleton in `main.py`.

## State machine (motion_connector.py:252)

```
DISCONNECTED (0) → SENSOR_CONNECTED (1) → CONSOLE_CONNECTED (2) → READY (3) → RUNNING (4)
```

No FSM class — integer enum + conditional branches on `self._state`. Transitions in `update_state` (`motion_connector.py`, ~line 1947).

QML↔Python wiring: `main.py:256` registers the connector as a QML singleton (`qmlRegisterSingletonInstance("OpenMotion", 1, 0, "MotionInterface", connector)`). QML calls `MotionInterface.slotName()`; Python emits signals QML connects to with `onSignalNameChanged`.

## Working without hardware

There is currently **no working no-hardware mock mode** for the running app:

- `cameraFakeData` was removed with the config conversion (#546). It never enabled a hardware-free launch anyway: it only set the `DEBUG_FLAG_FAKE_DATA` bit on an already-connected sensor, and the firmware-side synthetic histograms no longer work.
- The SDK's `demo_mode` is also broken (confirmed 2026-05-28).

To exercise app logic without hardware, write unit tests that mock the hardware seams instead — see the tests marked `@pytest.mark.unit` (e.g. `tests/test_live_plot_sink.py`, `tests/test_scan_notes_db.py`). The conftest autouse fixtures short-circuit on that marker, so no app launch or UI machinery fires.

**Boot with no device → sample scan offer (#314):** nothing auto-loads in any build variant anymore. Instead, the existing startup connection watchdog (`connectionTimeoutSec`, default `12` s — same one-shot timer that raises the E-104/E-106 warning toast) also calls `_maybe_offer_sample_scan()`. In **research (non-clinical) builds only**, when no device at all is connected (`_any_device_connected()`, not merely a missing console) and nothing is already bound to the viewer, the connector emits `sampleScanOfferRequested`; `components/SampleScanOfferModal.qml` shows a "No console detected — would you like to open a sample dataset?" dialog. Only clicking "Open sample dataset" calls the `loadSampleScan()` slot, which binds `resources/sample_scan.csv` to the plot viewer as a DB-free `PastScanSource` so you can pan/zoom/scrub real BFI/BVI traces. Clinical builds get neither the auto-load nor the dialog — a clinical user is never shown fabricated traces, not even behind a prompt. Declining (or just not answering) is final for that launch; relaunch to be offered again. This is NOT a mock mode (no live capture, no CQ, no scan flow); it just gives the replay/DVR machinery real data to explore. Starting a real scan later replaces the sample source; a missing/corrupt CSV fails soft (logged, viewer stays empty). Gating + parsing are unit-tested in `tests/test_sample_scan_replay.py`.

Debug flags that are still useful when hardware **is** attached (`config/app_config.py`; the ones without a Settings toggle are compiled constants, so for a source run pass them with `--config-override '{"commVerbose": true}'`):

- `engineeringMode: true` — show per-camera CQ dots, test buttons, debug telemetry. In the running app: double-click the header logo and enter the engineering password (Research builds and the service tool only, #706).
- `commVerbose: true` + `verboseCommandHandling: true` — SDK logs all UART packets + MCU printf output.

## Environment variables — the app reads none

A packaged artifact must start identically no matter what env vars the host
machine carries, so **no app code reads `os.environ`** (enforced by
`tests/test_app_paths.py` / `tests/test_main_config_wiring.py`; grep
`os.environ|getenv` outside `tests/` before adding one). What replaced the
old knobs:

| Old env var | Now |
|---|---|
| `OPENMOTION_CLINICAL=1/0` | `python main.py --clinical` / `--research` (source runs only) |
| `OPENMOTION_PORTABLE=1` | `python main.py --portable` (source runs only) |
| `OPENWATER_DATA_ROOT` | `python main.py --data-root <dir>` (source runs only); tests set `app_paths.DATA_ROOT_OVERRIDE` (conftest's autouse `_isolate_writable_root` already routes every `unit` test at tmp_path) |
| `OPENWATER_CONFIG_DIR` | gone — there is no config file to redirect (#546); unit tests `monkeypatch.setitem(config.app_config.APP_CONFIG, key, value)` (pattern in `tests/test_main_config_wiring.py`) |
| `%LOCALAPPDATA%`, `%USERPROFILE%` / `$HOME` | `utils/app_paths.py` asks the Windows shell (`SHGetKnownFolderPath`) / the passwd db instead |

`main._parse_dev_args` strips the dev flags from argv before Qt sees it and
**drops them entirely in a frozen build** (logged at WARNING) — an
installed Research exe cannot be flipped to Clinical from a shortcut. The
Zed tasks in `../.zed/tasks.json` pass the flags, and the startup report
(#527) marks the keys they forced as `[dev-flag]`. `main._pin_qt_environment`
runs before the first `QApplication`: it removes the Qt runtime knobs a host
could inject (`QT_QPA_PLATFORM`, `QT_SCALE_FACTOR`, `QT_QUICK_CONTROLS_CONF`,
`QSG_RHI_BACKEND`, … — the list is `_QT_ENV_SCRUB`) and pins the three the
app relies on (Material style, Dark theme, font-logging rule). It leaves
`QT_PLUGIN_PATH` / `QML2_IMPORT_PATH` / `PATH` alone: PyInstaller's PyQt6
runtime hook sets those to the bundle's own Qt tree and the frozen build
needs them. Need the offscreen platform for a headless run? Pass
`-platform offscreen` on the command line — that is an explicit argument,
not ambient state, and passes through untouched.

The HIL harness's own env vars (`OPENWATER_EXE`, `OPENWATER_FROM_SOURCE`,
`OPENWATER_APP_CONFIG`, `OPENWATER_BANNER`, `TESTER_NAME`, Shelly `OW_*`)
configure pytest, not the app — they never reach app code.

## Config tiers (`config/app_config.py`, #546)

The shipped configuration is a Python module compiled into the executable; no
JSON ships and nothing writable holds config any more. Every key is in exactly
one tier (checked at import):

| Tier | Where the value lives | Runtime write | Keys |
|---|---|---|---|
| `CONSTANT` | compiled in | **refused** + `config_write_refused` audit event | build variant, masks, every threshold/duration, firmware/debug flags with no UI, updater source, SMTP, `dataDirectory` |
| `SESSION` | in-process only, reset at every launch | allowed, never persisted | `engineeringMode`, `forceLaserFail`, `debugHistoStallTest`, `histoCmp`, sensor/console debug logging, alt camera/laser settings, `writeTelemetryCsv`, `downloadBetaUpdates`, `showProfiling` |
| `PREFERENCE` | `settings` table in `scans.db` | allowed, persisted as a diff vs compiled | plot bounds/colors/window, masks, theme, `showAxisLabels`, `bviLowPassEnabled`, `writeRawCsv`, `rawCsvDurationSec`, `autoExportCsv` |
| `STATE` | `settings` table | internal | the three `alt*Dirty` restore flags |

Why session-only for the engineering/debug flags: the engineering unlock is per
session, so nothing it enables may outlive the session that authorized it.
`portableMode` is **derived**, not configured: a frozen Windows build is
"installed" when its exe lives in the directory the MSI registered at
`HKLM\Software\Openwater\<ProductName>\InstallDir`, else "portable" — so the
portable zip and the installer share one byte-identical exe per variant.
**Installer paths and keys are per variant** (#586): Clinical →
`...\Openwater\Open-Motion` + `HKLM\Software\Openwater\Open-Motion`, Research →
`...\Openwater\Open-Motion Research` + `HKLM\Software\Openwater\Open-Motion Research`
(`Program Files (x86)` / WOW6432Node: the MSI is 32-bit). `app.wxs` components
use `Guid="*"`, derived from the key path, so any folder or HKLM key shared by
the two variants gives both MSIs the same component GUID and Windows Installer
then keeps an uninstalled variant's shortcuts alive while the other is
installed. Derive every new path/key from `$(var.ProductName)`
(`tests/test_app_paths.py` guards this).

**Build variant is a compile-time stamp.** `scripts/build_common.ps1
Set-BuildVariant` rewrites `CLINICAL_MODE = True|False` before PyInstaller
runs, one build per variant into `dist\<variant>\Open-Motion`
(`Invoke-VariantBuild`); CI does the same with `sed`. The repo value is
`False` (Research) and must never be committed flipped. `SERVICE_BUILD`
(#706, repo value `False`, same rule) is stamped only at build time by
`build_nuitka.ps1 -Variant clinical -Service` / `Invoke-VariantBuild
-Service`: the **clinical service tool**, a clinical build that keeps the
engineering unlock, labelled "Open-Motion Service" with a SERVICE badge in
the header, into `dist\clinical-service\Open-Motion`. **It is never
code-signed.** In CI only the private clinical repo builds it, through the
windows-build action's `service-tool` input: that run refuses `sign` and
`codesign-thumbprint`, blanks `CODESIGN_THUMBPRINT`, checks the exe is
`NotSigned`, and packages `Open-Motion-Service-<tag>.zip` only (no
installer). The public release workflow never asks for it, and a committed
`SERVICE_BUILD = True` fails every CI build. **Source runs**
override anything with dev flags: `--clinical` / `--research`, `--portable`,
`--data-root <dir>`, and `--config-override '{"key": value, …}'` (any
compiled key, constants included). A frozen build drops all of them.

**Adding a key:** add it to `APP_CONFIG` in the JSON-like order *and* to one
tier set, or the module refuses to import. A key the code reads but nobody
declares is a `KeyError` at startup, not a silent default, which is the
point.

**HIL tests** force values with a module-level `FORCE_APP_CONFIG = {...}`;
conftest passes the merged dict to a from-source launch as
`--config-override`. A packaged exe cannot take forced config (by design):
run such modules with `--from-source` or against a build of the matching
variant. UI-driven persistence is asserted through
`hil_helpers.read_local_config_value`, which reads the settings table.

## Notable config flags (`config/app_config.py`)

| Flag | Default | Purpose |
|---|---|---|
| `engineeringMode` | `false` | Engineering UI + diagnostics: debug telemetry, per-camera CQ dots, the Engineering card (Calibrate / Test, device controls, alt camera/laser settings), Force Dismiss in the CQ modal footer on a clinical build (Research builds always show it, labelled "Hide for this scan", #709), the live log viewer, profiling HUD, and the beta update channel (firmware updates themselves are Research-only and need no engineering mode). Also gates the per-scan telemetry CSV (issue #43 — clinical users must not get it; additionally opt-in via `writeTelemetryCsv` since #471; raw CSVs are gated `!clinicalMode \|\| engineeringMode` since #234). Turned on only by `unlockEngineeringMode` with the engineering password (logo double-click → `EngineeringUnlockModal`), in Research builds and the clinical service tool; a clinical build can't turn it on at all (#706). |
| `clinicalMode` | `CLINICAL_MODE = False` (repo = Research) | Clinical build variant: hide settings, large BFI/BVI panels; window title "Open-Motion" vs "Open-Motion Research". A **compile-time stamp** (#546): `scripts/build_common.ps1 Set-BuildVariant` rewrites the constant before PyInstaller, one build per variant. For a **source run only**, `python main.py --clinical` / `--research` overrides it (a frozen build ignores the flags, and no env var is ever read). Tier CONSTANT: a runtime write is refused. **On macOS it is forced `false`** and beats even the dev flag (#430). |
| `portableMode` | derived | **Derived at launch, not configured** (#546): `true` keeps all writable state (logs, scan data/db with the settings table) next to the exe; `false` keeps it per Windows user under `%LOCALAPPDATA%\Openwater` (#581 — it was the machine-wide `%PROGRAMDATA%\Openwater` until then, which locked every account but the first out of a Clinical install: the scan-db key lives in the per-user Credential Manager, so a second account got `EncryptionKeyMissing` → E-301 at every scan start. Legacy ProgramData data is not migrated). A frozen Windows build is installed when its exe lives in the MSI-registered `HKLM\...\Open-Motion\InstallDir` (`installer/app.wxs`), portable otherwise — `utils/app_paths.py:portable_mode`. The zip and the installer therefore share one exe per variant. `python main.py --portable` only labels a source run. **Ignored on macOS** (#428). |
| `altCameraSettingsEnabled` | `false` | Engineering (#446): "Enable Alternative camera settings?" in Settings → Engineering → Camera settings. While on, `altCameraExposureUs` + `altCameraGains` are written via the SDK I2C passthrough to every scanned camera just before **each** scan start (`startCapture`, before `start_scan`) and **each** preflight signal-quality check (`runContactQualityCheck`) — one shared path, `_sync_alt_scan_settings` (#510: the preflight must evaluate contact under the registers the scan it gates will use; "sync" = apply-or-restore-or-no-op, so off-and-clean does zero hardware I/O). Exposure must be a whole 9 µs row (Tline = HTS 432 px / 48 MHz; valid 99–2196 µs). The UI dropdown offers a ~100 µs-spaced usability subset (each target snapped to the nearest row) plus the 648 µs default; a hand-edited config may hold any valid row multiple — the connector validates against the full row grid. Gains are 8 per-position analog gains (1/2/4/8/16, applied to both modules; digital gain untouched), laid out as a horizontal serpentine (top row 1→4, bottom row 8→5) matching the CQ modal's sensor diagram. Defaults mirror the sensor firmware config (648 µs = 72 rows; 16/4/2/1/1/2/4/16). Camera registers persist until camera power-off, so turning the toggle **off** restores fw defaults at the next scan start via the internal `altCameraSettingsDirty` flag. Caveat: the SDK pipeline's shot-noise correction still assumes the stock `CAMERA_GAIN_MAP`, so BFI/BVI corrections are approximate under alternative gains. Helpers in `motion_config.py`; unit tests in `tests/test_alt_camera_settings.py`. |
| `altLaserPulseWidthEnabled` | `false` | Engineering, **experiments only** (#449): separate toggle in the same "Camera & laser settings" area as #446 (deliberately not the camera toggle — camera experiments must not silently change laser emission). While on, `altLaserPulseWidthUsec` (whole µs, 20–2200; UI offers a 20 µs short-pulse entry plus 100 µs steps, default 500) is applied at every scan start **and every preflight signal-quality check** (the shared `_sync_alt_scan_settings` path, #510 — before the fix a post-restart preflight ran at the connect-time ~500 µs baseline, so a 20 µs pulse passed preflight then failed live CQ) by writing the **TA driver FPGA's `pulse_width` register** (I2C 0x41, mux 1 ch 4, offset 0, 24-bit LE, 0.32 µs/tick — `motion_config.ta_pulse_width_write`), which is what actually times the optical pulse: the TA **edge-detects** the console's laser trigger, so the trigger config's `LaserPulseWidthUsec` alone changes nothing (bench-proven 2026-08-10, 500/700/1100 µs gates → identical means). The `setTrigger` override still mirrors the width into the trigger config so scan records show it. Both writes log at WARNING. Restore: TA register persists until console power-off/reconnect (apply_laser_power re-applies `laser_params.json` [27,6,0] = 1563 ticks ≈ 500.2 µs, measured ~494 µs optical), so disabling restores the baseline once via persisted `altLaserPulseWidthDirty`. Ignored on a plain clinical build. **The register is not the emitted width:** `driver_control.v` drops the drive at `pulse_count > pulse_width - 55`, so emission runs ~54 ticks (~17.3 µs) short — 3% at 500 µs, but the 20 µs entry (62 ticks) is a **~3 µs** optical pulse. Below 55 ticks (17.6 µs) that 24-bit compare underflows and nothing else clears `pulse` — the TA drive would stay latched ON — hence the hard 20 µs floor (`LASER_PULSE_WIDTH_MIN_US`, re-clamped at the write via `TA_PULSE_MIN_TICKS`); do not lower it without re-reading the Verilog. The safety FPGAs' `PULSE_WIDTH_UL` trips and **latches** (E-202) above the unit's ceiling — 1000 µs stock, ~TA×1.1 ≈ 550 µs on a WI-15-calibrated console — so while the toggle is on the connector **raises both Safety EE/OPT ceilings to 2200 µs** (`ALT_PULSE_WIDTH_SAFETY_CEILING_US` = the dropdown max; `motion_config.safety_pulse_width_ul_writes`, I2C 0x41 mux 1 ch 6/7 offset 0x04, 32-bit LE, 0.32 µs/tick) at every scan start / preflight check *before* the TA write, and on the first run after it is turned off restores them *after* the TA restore — to the console's flash user-config value when it has one, else the stock 1000 µs — via persisted `altLaserSafetyCeilingDirty` (#483, `_apply_alt_laser_pulse_width_registers`). A failed raise skips the TA write for that scan (a wider pulse under an unmoved ceiling would latch the console); nothing is written while `forceLaserFail` is armed (it would neutralize that test, the sdk#252 class). Nobody edits the laser-safety config by hand for this any more. Seed runs CW so TA width alone bounds emission; keep camera exposure ≥ delay (100 µs) + width. **Dark-frame skip is pinned to 1800 µs app-wide** (`motion_config.DEFAULT_TRIGGER_OVERRIDES` → `MotionInterface(default_trigger_config=…)` in `main.py` — every build, clinical included; not gated on any toggle). A scheduled dark displaces the pulse to start at `LaserPulseDelayUsec + LaserPulseSkipDelayUsec` = 100+1800 = 1900 µs, so an exposure ≳ 1800 µs re-catches the displaced pulse and contaminates the dark reference (bench 2026-08-10: terminal laser-off dark clean 128 DN, scheduled darks 143-185 DN ∝ camera brightness; onset between 1700 and 1800 µs exposure). **It was briefly 2400 and was reverted on 2026-08-17** (`DARK_SKIP_HIGH_EXPOSURE_US` keeps the value): 2400 clears the whole exposure dropdown, but it cuts the post-dark inter-pulse gap to `25000 − 2400 = 22600 µs` at 40 Hz, which undercuts the `EE/OPT_RATE_LL` floor stock consoles ship with — the safety FPGAs then latch `RATE_LOWER_LIMIT_FAIL` until a power-cycle (app surfaces it as **E-202**), i.e. no laser at all on any un-provisioned unit. Buying clean darks for engineering-only high-exposure runs at the cost of breaking every scan on every console is the wrong trade. 1800 leaves a 23200 µs gap, clearing both the stock 22500 and the 23125 observed on real hardware (`DARK_RATE_LOWER_LIMIT_US` = max tolerated RATE_LL). **To run a >1700 µs exposure experiment, do both in order:** (1) lower the console's `EE/OPT_RATE_LL` to ≤ 22600 µs (raw ≤ 70625, recipe in `HANDOFF-laser-safety-ceiling-override.md`) and power-cycle to clear any latch; (2) set `DARK_SKIP_DELAY_US = DARK_SKIP_HIGH_EXPOSURE_US`. Step 2 without step 1 latches on the first dark frame. The Settings exposure dropdown shows a yellow warning whenever the selected exposure exceeds `DARK_SKIP_CLEAN_EXPOSURE_MAX_US` (1700). Wherever the pin lands it MUST ride the interface default, never a connector-side patch after resolve: `ScanWorkflow` re-sends the interface-resolved trigger config immediately before `start_trigger` (fsync-counter reset), silently reverting anything patched in later — the original alt-gated `setTrigger` pin shipped exactly that bug. |
| `warmUpEnabled` / `warmUpMinutes` | `false` / `5` | Warm-up mode (1.7, `warmup.py`), Settings → Engineering. PREFERENCE, not SESSION: the hold starts at console connect, before anyone can unlock engineering mode; a plain clinical build ignores it (the service tool keeps it). Once per app launch, the first scan or check runs `WarmUpTask` (ScanRunner: flash → **warm-up** → set trigger → check/capture): a capture with `EnableTaTrigger: false` (the console still sends FSYNC, so the cameras run as in a scan, but `nTRIG` stays high and no TA pulse fires), nothing stored, `WarmUpBanner` counting down with Cancel. While owed, `_init_console` **holds** the console: no TEC setpoint, fan 0 %, no `apply_laser_power`, and `SEED_CW_GAIN = 0` written last (after the FPGA attestation finishes and after the TEC-trip config write, because the firmware rewrites the stored seed current after both; the seed FPGA otherwise runs ~140 mA CW from reset). The end of the warm-up releases it (TEC setpoint, fan 100 %, laser load; E-103 if the load fails). Cancelled or failed: still owed and still held, and `startCapture` / `runContactQualityCheck` refuse a held console; Calibrate/Test refuse too. Switching the setting off releases at once. **The TEC cannot be held off:** the ADN8831 regulates from console power-on at the firmware's boot setpoint (0 V DAC) and the MCU has no shutdown line to it. Tests: `tests/test_warmup_mode.py`. |
| `forceLaserFail` | `false` | Debug: simulate a laser safety trip. |
| `cameraTempAlertThresholdC` | `110` | Camera over-temperature alert (°C), CONSTANT. The first light frame at or above it, per camera per scan, logs the reading, shows a warning toast ("Check the airflow…") and writes a `camera_over_temperature` audit event, in **every** build: clinical was log-only until #702. The connector has no literal fallback for the threshold; it reads the compiled value. |
| `cameraFakeData` | `false` | **Broken — do not use.** Was meant to request firmware fake histograms; see "Working without hardware". |
| `histoThrottle` | `false` | Drop histograms to reduce log spam. |
| `histoCmp` | `true` | Histogram compression (firmware `DEBUG_FLAG_HISTO_CMP`, bit `0x40` — firmware logs it as "histo compress"). Toggle live from Settings → Engineering → "Histogram compression". |
| `deferHistoSend` | `true` | Defer the per-frame histogram send out of the FSIN ISR into the firmware main loop (firmware `DEBUG_FLAG_SEND_DEFER`, bit `0x80`; sensor-fw#68). Config-only (no Settings UI); pushed to connected sensors at connect via `_compute_sensor_debug_flags`. Requires the PR-branch sensor firmware — stock firmware ignores bit 7. |
| `debugHistoStallTest` | `false` | QA/bench stall repro (firmware `DEBUG_FLAG_HISTO_STALL`, bit `0x100`; sensor-fw#75): sensors stop sending histogram frames ~45 s into a scan while USB stays alive — the deterministic #248/#174 repro. Toggle live from Settings → Engineering → "Histogram stall test" (#525); toggling re-pushes the debug-flag bitmask to every connected sensor immediately via `setSensorDebugFlag`. |
| `scanDataStallTimeoutSec` | `15` | Whole-scan data-stall watchdog (#248): abort the scan with the E-303 critical modal when NO camera delivers a frame for this long while the trigger is ON. `<= 0` disables. Per-camera dropouts (`cameraDropoutThresholdSec`, default 2 s, code-only key) stay fail-soft — only total loss aborts. |
| `minFreeDiskMb` / `scanStopFreeDiskMb` | `1024` / `100` | Low-storage checks (#506, `utils/disk_space.py`), MB free on the data drive. Under `minFreeDiskMb`: **E-107** critical modal at launch (`check_startup_storage`, deferred from `main.py` to the first event-loop turn), **E-305** critical modal when Start is pressed (`checkStorageForScan`, called by `BloodFlow.qml` before the clinical pre-scan check and again by `startCapture` as a backstop), and one sticky warning toast per running scan. Under `scanStopFreeDiskMb`: the running scan is stopped gracefully and the **E-306** critical modal says why (it replaces the warning toast; E-306 is also the `scan_ended` audit abort code). The mid-scan poll runs every 5 s in the 1 Hz dropout watchdog, before its trigger-ON gate. A failed free-space query never blocks; `<= 0` disables. Tier CONSTANT. |
| `tecTripTempC` | `40` | Console over-temp trip (°C) pushed to the console user config on connect via `motion_config.ensure_tec_trip` (read-modify-write, preserves calibration + OPT/EE keys). Validated to 1–60 °C; absent/invalid values leave the device's existing trip untouched (never writes `0`, which would disable the firmware trip). |
| `ft_min_mean_per_camera` | `[40,80,…,80,40]` | Calibration pass threshold — min pixel mean per camera (8-element array). Cameras 1 and 8 (far) get a lower bar than the middle six. |
| `calibration_scan_duration_sec` | `15` | Calibration runtime. |
| `test_scan_duration_sec` | `5` | "Test" scan runtime (feature #132). |
| `cq_dark_threshold_per_camera` | `[3.0,…]` | Contact-quality dark threshold. |
| `cq_live_activate_frames` / `cq_live_clear_frames` | `10` / `80` | Live **mid-scan** contact-quality debounce (#364), **asymmetric**: the two edges are debounced independently. RAISE (OK→poor) latches after `cq_live_activate_frames` consecutive bad light-frame evaluations — FAST (10 ≈ 0.25 s at ~40 Hz), because a late warning is a safety miss. CLEAR (poor→OK) latches after `cq_live_clear_frames` consecutive good ones — SLOW / conservative (80 ≈ 2 s), because a premature dismiss strands the operator on a still-bad camera. Both count consecutive light-frame observations at the ~40 Hz capture rate. Config-only, no Settings UI (the old single `cq_live_debounce_frames` key is retired). The dark/ambient path is deliberately undebounced — scheduled darks are ~15 s apart, which is its own debounce. Evaluation lives in the SDK (`omotion/contact_quality.py` → `ContactQualityMonitor`, `CameraLatch`), attached as a scan sink by `startCapture`; the connector is a pure signal adapter. Shares `cq_dark_threshold_per_camera` / `cq_light_threshold_per_camera` / `cq_rolling_avg_window` (shipped `5`) with the pre-scan check, so preflight and live can't disagree. A fully unlit camera (decoupled fiber, covered sensor) is detected via the pipeline's `low_light_rt` flag rather than a threshold: `DarkCorrectionStage` leaves `mean_dc_rt` NaN for those frames, so the monitor treats a NaN reading as poor contact when `low_light_rt` is set and skips it otherwise. Without that split the detection window inverts — partial degradation warns while *total* signal loss stays silent. (#364 itself was silent for a simpler reason: nothing emitted at all.) |
| `bfiClampLow` / `bfiClampHigh` | `0.0` / `10.0` | Display clamps (values outside show `--`). |
| `autoScalePerPlot` | `false` | Per-plot autoscale (#452): with `autoScale` on, each `PlotCell` fits its own camera's trace (`ScanDataSource.compute_bounds_for_cell`) instead of every cell sharing one 2/98-percentile range per metric. Set from the plot's bottom-right ⋯ popup, whose Scale switch reads `Fixed | Global | Per Plot` (autoscale off / on / on + this flag, #622), **research-only**; `PlotViewer.qml` reads the key straight from `appConfig` and forces it off in clinical. `SettingsModal` no longer mirrors it. **Fits the visible window** (#591): the per-cell bounds cover the same `[tLo, tHi]` the cells draw (`_visibleWindow()`: the last `windowSeconds` up to the live-edge snapshot when following live, else the pinned DVR window), because the whole-scan fit let slow BVI drift balloon a cell's axis 20x past the visible trace within minutes. Any pan/zoom/window-length change refits, coalesced into the 33 ms paint tick (`_requestRefit`), and the autoscale Timer evaluates every 0.5 s in per-plot mode (3 s global, unchanged, still whole-scan). **Smoothing:** the 0.5 s evaluation is noisy (2/98 percentiles of ~5 beats move ~7% of the axis per evaluation), so each cell's range follows the fresh windowed fit with an asymmetric first-order lag — 1 s time constant for a bound moving outward, 3 s inward (`_followRange`, `_perPlotTauUpSec` / `_perPlotTauDownSec`; 10 s inward read as "extremely slow" to tighten on the bench; only the Timer path lags, and only while the window is actually sliding — every window change / new source / mode flip snaps, and so does a Timer evaluation whose window has not moved since the last one, i.e. scan stopped or view paused, so nothing creeps after data stops) — applied directly at each evaluation. **No per-frame glide:** an earlier revision eased the shown range toward the target in the 33 ms paint tick, which kept every cell repainting at 30 Hz whenever the target moved (always, in per-plot mode; 30 paints/s vs 9/s in global mode) and made the whole UI sluggish on the bench — per-plot mode must not add repaints beyond the one its evaluation marks dirty (`test_per_plot_refit_applies_at_once_and_does_not_keep_painting`). Bench session 79 replay: ~3.8% of the axis per evaluation, largest move 19% (adopting every fit: 7% / 56%), tallest beats off-axis ~10% of the time. A deadband-with-persistence was tried first (2026-09-23) and gave rarer but much larger moves plus seconds of clipping; do not go back to it. The 0..1 neutral fit holds the previous target — so **a source change must drop every per-plot range** (`onScanSourceChanged` clears `_cellTargets`, #613): a scan starts with no samples, and before that fix each cell kept the previous scan's range and lagged away from it with the traces off-axis for seconds. While a live scan is younger than the window (`tLo < 0`) outward moves are adopted at once (`growNow`): the fitted set is growing, not sliding. **Cost is flat in the zoom (#614):** the fit runs 32x per evaluation and again on every pan/zoom, and at a 5-10 min zoom it made the whole UI slow. `_percentile_pair` is `np.percentile`'s linear method from one `np.partition` (np.percentile had ~100 us of fixed cost per call), and a window over a minute is subsampled to 1-2 minutes' worth (`_fit_step`, keyed on the window length so it never flips while sliding; one golden-ratio pick per stride block, because a fixed-offset stride aliased a steady pulse to a few phases and missed its peaks). One 16-cell evaluation: ~1.4 ms at 15 s, ~3.7 ms at 10 min (was 6 / 18 ms). Panned back past the in-memory ring, `LiveScanSource._cell_chunks` also reads the cached DB-tail window. |
| `plotViewMode` | `"individual"` | Research plot view (#606), from the Individual \| Average buttons at the top of the plot's bottom-right ⋯ popup (PREFERENCE, applies instantly: mid-scan and in replay). `"average"` draws the clinical layout (one plot per sensor module plus the large readout panels, which follow the BFI/BVI ↔ Mean/Contrast pair) from a per-side average of the module's recorded cameras. **Display-only:** the SDK's `reduced_mode` is NOT used (it would also make `scans.db` keep only the averages); instead research sources derive the average under `cam_id=-1` (`data_sources.derive_side_average_buffers` for past scans / the sample CSV / the live DB-tail window, `LiveScanSource`'s per-capture accumulator live), NaN-aware per `frame_id` like the SDK's `spatial_side_average`, BVI averaged raw then low-passed. Derived buffers carry `_CameraBuffer.derived` so the Individual autoscale (`compute_bounds_for_metric`) ignores them; the Average view fits with `compute_bounds_for_side_average`. Clinical builds never derive (`MotionConnector._derive_side_average`), hide the buttons and ignore the key (`PlotViewer.researchAverage` is gated on `clinicalMode`). Per-camera Connection Lost badges don't show in Average (no per-camera cells), same as clinical. Tests: `tests/test_average_view_mode.py`. |
| `showStatistics` | `false` | Research Statistics pane (#635), the **Statistics Off \| On** switch in the plot's ⋯ popup (PREFERENCE, applies instantly; same gate as View: never in a clinical build or a clinical replay). While on, `components/StatisticsPanel.qml` sits right of the plot grid, the per-cell value labels (and the Average view's side panels) are hidden, and the right-anchored plot overlays shift left by the pane (`PlotViewer._statsInsetPx`). One row per plot the current view draws (cameras / Aggregate pairs / side average), grouped LEFT / RIGHT. For each metric of the plotted pair: **Live** (value_at the live edge, like the cell label), **5 s avg** (mean of the finite samples in the last 5 s) and **Peak-to-peak** (at each sample of the last 5 s, max − min over the 5 s ending there, those ranges averaged, so it reads 10 s of data). Windows are in time, not samples; `data_sources.window_stats` (sparse-table range queries). Then **LEFT − RIGHT** per opposite pair: camera N ↔ 9 − N (the modules are rotated 180° on the body), Aggregate pair ↔ same pair (L1+8 ↔ R1+8), average ↔ average. Live / avg are display-clamped like every readout, peak-to-peak (a span) is not; differentials are of the displayed numbers. One batch slot per 100 ms refresh (`ScanDataSource.statistics_at`, ~2.6 ms for 16 cameras); rows update in place. Text scales with the pane (14–22 px: every line fits the height, pane ≤ 40% of the viewer width). Display-only. Tests: `tests/test_statistics_pane.py`. |
| `bviLowPassCutoffHz` | `20.0` | 1-pole IIR low-pass on the **displayed** BVI stream only (live PlotViewer traces + clinical side averages, applied at `LiveScanSource` ingest); `scans.db`, CSVs, DB-tail history, and replay stay raw. The cutoff is a compiled constant (tier CONSTANT); the **research-only** Settings → Realtime Plot Display "BVI low-pass filter" switch (`bviLowPassEnabled`, PREFERENCE, default `true`, #552) gates it. The connector resolves `enabled ? cutoff : off` at scan start and pushes a toggle to the running `LiveScanSource` (`set_bvi_lpf_cutoff_hz`, state re-seeds), so it applies mid-scan; a clinical build ignores the flag and always filters. Number contract: missing/invalid → 20, `<= 0` disables. alpha = dt/(RC+dt) at nominal 40 Hz (≈ 0.76 at 20 Hz). |
| `writeRawCsv` | `false` | Opt-in raw histogram CSVs (`{scan_id}_(left\|right)_mask*_raw.csv`). Settings → Data Output toggle, shown when `!clinicalMode \|\| engineeringMode` (#234 — research users get raw CSVs); the same flag gate is re-checked at scan start, so a plain clinical build never writes raw output even if the toggle was left on (#43). `rawCsvDurationSec` caps seconds written (`null` = whole scan). |
| `autoExportCsv` | `false` | Research-only scan-end export (#598): Settings → Data Output "Auto-export CSV" (hidden on clinical builds, engineering unlock included). When on, each scan's `_CompletionSink` callback writes `data/{scan_id}_{subject}_export.csv` — the same file as History → Export CSV (`materialize_corrected_csv`, `include_quality=True`) — on a worker thread, via a `.partial` temp + rename; toast on success/failure, empty scans skipped. PREFERENCE, so it persists; the scan-end gate re-checks `clinicalMode`. Unit tests: `tests/test_scan_auto_export.py`. |
| `scanhubAutoUpload` | `true` | ScanHub upload (#795), **Research builds only** (`scanhubAvailable`; a clinical export would take patient data off the machine). With engineering mode on, this switch on and an access token saved (Settings → Engineering → ScanHub), every scan is uploaded when it ends, on one daemon worker thread (`_scanhub_upload_worker`), to the lab ScanHub server's upload portal (`scanhubUploadUrl`, CONSTANT; same resumable protocol as ScanHub's `scan-push.py`, in `utils/scanhub.py`). Sent per scan, under `raw/<hostname>/<scanhubCollection>/`: a fresh History export + notes (`data/<label>_export.csv`, staged in `data/scanhub-staging/` and deleted after), every `data/<label>_*` file the scan wrote (raw / IMU / telemetry CSVs), and this launch's app log under `logs/` (ScanHub reads it for the recording computer). The app computes ScanHub's scan id itself (`scan_uid`: `<scan_id>-<sha1("<uploader>/<collection>/data")[:6]>`, mirroring `pipeline/scanhub/manifest.py`) and shows the viewer link (`scanhubViewerUrl`, CONSTANT) in the toast, in Settings and as a chip at the plot's bottom-left in engineering mode; the page fills in once ScanHub has processed the upload. "Upload all scans" re-sends every saved scan (unchanged files cost one status call). **The token is not a config key:** it lives in the settings table as `scanhubToken` (read with `_scanhub_token`, written with `setScanhubToken`, audited as `scanhub_token_changed` without its value), so it never reaches the startup report, the config audit diff or QML. A failed upload only toasts. Tests: `tests/test_scanhub_upload.py` (runs the client against an in-process copy of the portal's rules). |
| `writeImuCsv` | `false` | Per-scan IMU CSV (#779): Settings → Data Output "Save IMU CSV", same `!clinicalMode \|\| engineeringMode` gate as `writeRawCsv`, re-checked at scan start. Sets the SDK's `ScanRequest.write_imu_csv` (sdk#357), only when the installed SDK has the field. Writes `data/{scan_id}_{subject}_imu.csv`; columns and the timestamp alignment in `docs/csv-formats.md`. Sensor firmware < 1.6.2 is skipped by the SDK. |
| `motionShadingEnabled` / `motionAccel{Yellow,Red}G` / `motionGyro{Yellow,Red}Dps` | `false` / `0.015`, `0.05` / `8`, `25` | Movement shading (#783), Settings → Realtime Plot Display: a switch plus four sliders (accel 0–0.2 g, rotation 0–50 °/s; 0 = that level/channel off), shown with the raw-CSV gate (`!clinicalMode \|\| engineeringMode`). **Two levels** (Ethan, 2026-11-17): yellow for small motion such as talking, red for large motion; either channel can raise a level and red wins. **Defaults tuned on the bench 2026-11-19** (still / talking / head-moving scan, 1/8 s rolling values): still read accel 0.006 g median, 0.027 max, rotation ~1 °/s; talking 0.012 g median, 0.065 p95; head movement 0.12 g median, 39 °/s. With 0.015 / 0.05 g and 8 / 25 °/s that shades still 3% yellow / 0% red, talking 33% / 9%, movement 7% / 86%. Talking comes in bursts, so at 1/8 s only the bursts shade; a lower yellow starts shading the still phase. **Every scan records the per-frame IMU motion** in every build, whatever the switch: `startCapture` sets `ScanRequest.imu_motion` whenever the SDK has it (sdk#357). For each histogram frame the SDK averages, per side, the IMU samples received since that side's previous frame (`accel_dev_g` = mean \|a − ā\|, ā = that side's mean accel vector over the previous 2 s, so gravity and each chip's per-axis offset cancel in any pose with no calibration, ~1–3 mg at rest (the old \| \|a\| − 1 g \| read 21–29 mg still, depending on pose); `gyro_dps` = mean \|ω\|, no bias removal, ~1–2 °/s at rest; plus `n_samples`; IMU and frames are both ~40 Hz on separate clocks, so usually 1 sample, sometimes 0 or 2, and 0 means None values). It delivers them on the `"imu_frame"` sink channel (`ImuFrameMotion` → `_ImuMotionSink` → `ScanDataSource.add_motion_frames`) and stamps them onto the frames when each dark interval closes, so they land in `session_data` itself (`imu_n_samples`, `imu_accel_dev_g`, `imu_gyro_dps`, the same on every camera row of a side and frame; `get_imu_frames` reads one row per side and frame, loaded on replay). **The 1/8 s smoothing is the app's** (Ethan, 2026-11-18): each frame's trailing rolling average, `sum(v·n)/sum(n)` over `MOTION_AVG_WINDOW_S` (0.125 s, `data_sources.py`), kept incrementally with prefix sums. The thresholds apply at draw time: `motion_bands_for_window` judges each frame's rolling average, shades the time since the previous frame (at most `MOTION_FRAME_SPAN_MAX_S`, so a frame gap stays clear) and returns merged `[t_lo, t_hi, level]` spans and `PlotCell._drawMotionBands` fills them full-height under the traces in `AppTheme.motionShadeYellow` / `motionShade`, the wellness app's reject-band colours. So the switch and sliders re-shade live and replayed scans instantly. Tests: `tests/test_motion_shading.py`. |
| `writeCorrectedCsv` | `false` | Opt-in corrected per-cam CSV (`{scan_id}.csv`) — redundant now that per-cam BFI/BVI lands in `scans.db`. Config-only, no Settings UI. |
| `writeTelemetryCsv` | `false` | Opt-in per-scan telemetry CSV (`{scan_id}_{subject}_telemetry.csv`) via Settings → Engineering → "Save telemetry CSV" (#471, immediate-apply). Still hard-gated on `engineeringMode` (#43): the scan-start gate is `engineeringMode && writeTelemetryCsv`, re-checked at `startCapture`, so a stale toggle never writes on a plain clinical build. |
| `dataDirectory` | `None` | Single output root — `logs/` and `data/` (`scans.db`, calibrations) live under it. `None` = `app_paths.writable_root()`: cwd for dev runs; when frozen, exe-adjacent or the launching user's `%LOCALAPPDATA%\Openwater` per the derived `portableMode` on Windows, `~/Library/Application Support/Openwater` on macOS. Tier CONSTANT since #546 (the settings table that would persist a choice lives under it): the Settings "Output Folder" field is read-only; use `--data-root <dir>` on a source run. |

## Reading the app log

Every launch writes a timestamped log to `<dataDirectory>/logs/open-motion-<YYYYMMDD_HHMMSS>.log`. Use it as the first stop when diagnosing scan / calibration / connect failures — it captures every SDK + connector log line, including pipeline-stage exceptions that are caught and silently swallowed by `ScanRunner._safe_consume`.

```powershell
# Dev runs (dataDirectory null) log to <repo>/logs/. If dataDirectory is set
# in config/app_config.py, substitute <dataDirectory>\logs\ below.

# Latest log, full contents:
Get-ChildItem C:\Users\ethan\Projects\openmotion-bloodflow-app\logs\open-motion-*.log |
  Sort-Object LastWriteTime -Descending | Select-Object -First 1 | Get-Content

# Filter the latest log for failure-shaped lines (most common starting point):
Get-ChildItem C:\Users\ethan\Projects\openmotion-bloodflow-app\logs\open-motion-*.log |
  Sort-Object LastWriteTime -Descending | Select-Object -First 1 |
  Get-Content | Select-String -Pattern "WARNING|ERROR|raised|exception|Traceback|FAIL|aborted" -Context 0,3

# Just the calibration outcome:
Get-ChildItem C:\Users\ethan\Projects\openmotion-bloodflow-app\logs\open-motion-*.log |
  Sort-Object LastWriteTime -Descending | Select-Object -First 1 |
  Get-Content | Select-String -Pattern "Calibration phase|procedure complete|samples captured"
```

The `dataDirectory` config key controls the root (defaults to cwd if unset). When unset on a frozen build, the default is `~/Library/Application Support/Openwater` on macOS, and on Windows follows `portableMode`: next to the exe (portable zip) or the launching user's `%LOCALAPPDATA%\Openwater` (installer; per user since #581). Any of those falling through to an unwritable location lands on `~/Documents/Open-Motion` as a last resort. Two fixed children live under that root:
- `logs/` — app log files (one per launch)
- `data/` — everything else. **Scan output is DB-only by default**: everything lands in `scans.db` (per-cam BFI/BVI, sessions, notes in `sessions.session_notes`); no per-scan CSVs are written unless opted in. User-facing CSVs are export-time artifacts: History → Export CSV (`exportScanCsv`); every export path (single, bulk folder, #598 auto-export) also writes the scan's notes beside the CSV as `<csv stem>_notes.txt` (#644, empty when the scan has none). Every CSV's columns are documented in [docs/csv-formats.md](docs/csv-formats.md) — update it in the same PR as any change to a CSV writer or to the export (SDK `CsvSink`, `materialize_corrected_csv`, `_TelemetryCsvWriter`). The opt-in per-scan CSVs land directly in `data/`: telemetry CSV (`{scan_id}_{subject}_telemetry.csv`, gated on `engineeringMode && writeTelemetryCsv` — issues #43/#471), raw histogram CSVs (`(!clinicalMode \|\| engineeringMode) && writeRawCsv`, #234), corrected per-cam CSV (`writeCorrectedCsv`). `data/calibrations/` holds saved calibration JSONs plus the SDK's per-camera PASS/FAIL CSVs (`calibration-<ts>.csv` / `test-<ts>.csv`); `data/debug-bundles/` holds "Send Debug Logs" zips; `data/updates/` holds in-app-updater downloads. `*_notes.txt` files are legacy read-only fallbacks. (`data/ft-test-csvs/` was a legacy per-scan factory-test export — dead since May 2026 and retired; the Test/Calibrate flows' CSVs are its superset.)

**Important:** the runner is fail-soft. `ScanRunner._safe_consume` catches sink exceptions and logs them as `sink %r raised on channel ...` at ERROR; `pipeline.process` exceptions log as `pipeline.process raised — resetting and continuing` at ERROR. **Neither aborts the scan**, so the app may report "complete" while every interval was actually broken. Always grep for `raised|exception` even on apparent successes when something downstream looks wrong.

## Packaging (onefile, #547)

The Windows build is a **onefile** exe (Nuitka by default, PyInstaller as the
fallback; both land at) `dist\<variant>\Open-Motion\Open-Motion.exe`
and nothing else (the `Open-Motion\` folder is kept so the portable zip and the
MSI harvest keep their shape and a portable user's `logs\` / `data\` land beside
the exe). Why: every shipped byte sits under the exe's Authenticode signature,
so tampering with any bundled file is detectable by verifying that one file
(tracker V-04, V-05, R-13). What it does **not** do, stated for the security
review: at each launch the bootloader extracts the payload into a per-process,
randomly named `%TEMP%\_MEIxxxxxx` directory and deletes it on exit, and
nothing verifies those extracted copies before they are loaded. A process that
can write that directory in the interval between extraction and load is outside
what signing defends against; every self-extracting bundler shares that window,
Nuitka's onefile included (#548). Startup therefore pays the extraction
(~120 MB) every launch: a few seconds on an SSD, longer on a slow disk or under
aggressive antivirus scanning. macOS stays a onedir `.app` (research-only,
ad-hoc signed).

### Native compile with Nuitka (#548, the default since 2026-09-17)

`scripts/build_nuitka.ps1 -Variant <clinical|research>` compiles the app to
C with Nuitka (`--standalone --onefile --deployment`, PyQt6 plugin) and lands
the exe at the **same** path as the PyInstaller build
(`dist\<variant>\Open-Motion\Open-Motion.exe`), so `package_artifacts.ps1
-Compiler nuitka` zips and installs it unchanged. CI: `workflow_dispatch` with
`compiler=pyinstaller` selects the PyInstaller fallback; every push and tag
build compiles with Nuitka (MSVC on `windows-latest`, its C-compile cache
restored between runs; locally `pip install -r requirements.txt` plus
`pip install ziglang` for the compiler). `package_artifacts.ps1` and
`build_and_zip.ps1` default to Nuitka too. The clinical build passes
`--nofollow-import-to=app_updater` (Nuitka follows the conditional import
statically; the spec's `excludes=` only covered PyInstaller). macOS stays on
PyInstaller. Nuitka became the default before any Nuitka build had been
launched on the HIL rig (Ethan, 2026-09-17); the first dev tag after that is
that launch.

What Nuitka buys: no `.pyc` archive to decompile (tracker M-09 / M-14).
What it does not change: onefile still extracts to a per-process
`%TEMP%\onefile_<pid>_<time>_<random>` directory at every launch (never pass
`--onefile-tempdir-spec` with a static location), so the residual risk above
is identical. Costs: the compile takes tens of minutes per variant, the
first signed release should be submitted to Microsoft's false-positive portal
(antivirus dislikes fresh onefile bootstraps), and the runner's VC++ runtime
DLLs must be bundled (MSVC finds them; zig does not, so a local zig build
relies on the target's installed runtime).

**A killed launcher orphans its extraction folder (#727).** Onefile runs as
two `Open-Motion.exe` processes: the launcher unpacks the payload and is the
only thing that ever deletes it, after the app (its child) exits. Kill the
launcher first (End process tree, forced sign-out, power loss, the HIL
harness) and ~200 MB stays in `%TEMP%`. The app also keeps running without
it: Nuitka's child-side parent watchdog is compiled out in the DLL mode we
ship (`main.dll`). `utils/onefile_cleanup.py` handles this on the next launch,
on a background thread after the single-instance check. It removes a sibling
`onefile_<pid>_*` folder only when the folder holds our `omotion`/`pages`/
`components` dirs, that pid is gone or recycled, and its `main.dll` can be
deleted. Windows refuses to delete a loaded DLL, but it does allow renaming
the folder around it, so a rename is not a valid in-use probe. Both the
marker dirs and Nuitka's default folder name are pinned by
`tests/test_onefile_cleanup.py`.

**Only the Qt the app uses is bundled (#680).** `--include-qt-plugins=sensible,qml`
on its own ships Qt's whole QML tree (Quick 3D, PDF, Multimedia, WebSockets, every
Controls style, ...), every plugin in the sensible families, and the Qt libraries
those link. The `qt-trim` user plugin (`scripts/nuitka_qt_trim.py`) drops
everything outside two allow-lists. `QML_MODULES` holds the app's QML imports, the
Material style `main.py` pins, and their dependencies (17 modules). `QT_PLUGINS`
holds qwindows, qoffscreen, qico and qmodernwindowsstyle. The plugin reads the
installed wheel, so modules a Qt upgrade adds stay out. It stops the build when a
kept module needs one that is not kept. **Importing a new Qt QML module, loading a
new image format or an SVG, or using QtNetwork means adding it there.**
`tests/test_nuitka_qt_trim.py` fails on an unlisted import and compiles every app
QML file against a tree holding only the kept modules (`tests/qml_import_probe.py`,
fresh process). It is a plugin rather than `--noinclude-dlls` because Nuitka 4.2
still scans an excluded DLL's dependencies, so every excluded QML plugin kept its
Qt library in the bundle. On Qt 6.11.2 the trim takes 1,970 files (57 MB) out of
the standalone tree and keeps 23 of its 71 Qt libraries. PyInstaller (the
dispatch fallback and macOS) still bundles all of PyQt6 via `collect_all`.
**SDK 1.14.0 has no `dfu-util` tree** (#739): firmware updates use its
pure-Python `omotion.dfu`, which needs `cryptography` (pinned in
`requirements.txt` to the SDK's own pin) and the bootloader public keys
`omotion/dfu/keys/*.pem`, read through `importlib.resources`. Both builders ship
those keys as ordinary package data, so never add an `omotion` data exclusion
that matches them. A build can't install an SDK older than 1.14.0 any more:
`--include-raw-dir` for the old `dfu-util\win64` would fail the compile, so the
build script no longer names it.

**Runtime facts that differ from PyInstaller**, all absorbed by
`utils/frozen.py` (use it, never `sys.frozen` / `sys._MEIPASS` /
`sys.executable` directly; `tests/test_frozen.py` greps for offenders):

- Nuitka sets **no** `sys.frozen`; every compiled module has `__compiled__`.
  `is_frozen()` checks both. This matters: `main._parse_dev_args` drops the
  `--clinical` / `--data-root` flags only when frozen.
- In onefile, `sys.executable` is the *extracted* `python.exe` in the temp
  directory; the launched exe is `__compiled__.original_argv0` →
  `executable_path()`. Used by the installed-vs-portable check, the portable
  data root and the updater's relaunch.
- No `_MEIPASS`: data files sit next to the modules, i.e. the parent of
  `utils/` exactly like a source tree → `bundle_dir()`.
- No runtime hooks: `main.py` calls `utils.libusb_paths.register_vendored_libusb`
  before importing the SDK; the PyInstaller `rthook_libusb_paths.py` is now
  a shim over the same function.
- **`@pyqtSlot` methods are not compiled** (#566): Nuitka's pyqt6 plugin
  lists `pyqtSlot` as an "uncompiled decorator", so every slot is shipped as
  its unparsed source and re-created at import time by `exec` into the class
  namespace (tracebacks show `File "<string>"`, lines counted from the
  decorator). Such a function has no `__class__` cell: a zero-argument
  `super()` inside it raises `RuntimeError: super(): __class__ cell not
  found` on first call — that was the first Nuitka build's crash on Scan.
  Write `super(ClassName, self)` in slots; `tests/test_nuitka_slot_compat.py`
  fails on the zero-argument form anywhere in the app tree. Source runs and
  PyInstaller never hit this, so the guard test is the only early warning.

Consequences to remember:

- `sys._MEIPASS` is the extraction directory and the payload is **flat** there
  (no `_internal\`); `utils/resource_path.py` and `rthook_libusb_paths.py` probe
  both layouts.
- Never build into a dist directory that still holds an older onedir tree:
  `Invoke-VariantBuild` wipes it, the spec and `build_installer.ps1` refuse it.
- To inventory what ships, list the exe's embedded archive rather than a folder:
  `PyInstaller.archive.readers.CArchiveReader(exe).toc` (typecodes `b` binary,
  `x` data, `z` the PYZ, `s` scripts) and open the `z` entry with
  `ZlibArchiveReader` for the module list.
- **Nuitka blobs go in as COFF objects (#698).** `build_nuitka.ps1` sets
  `NUITKA_RESOURCE_MODE=coff_obj` for its run, which is MSVC's (CI's) default
  anyway. With zig the default was C23 `#embed`. The generated source names
  the blob relatively, so it is identical in every build directory, while
  zig's compile cache records the embedded file by absolute path. A local
  build therefore got another build directory's compiled constants
  (`main.dll`) and onefile payload back whenever that build's tree was still
  on disk: a `-KeepStandalone` run, or a build running in another worktree.
  The exe shipped the other build's constants and payload with no error,
  and the exe size stayed exactly the same. In `coff_obj` mode Nuitka writes
  the blob objects itself and no compiler cache is involved.
  `scripts/check_nuitka_blobs.py` compares the finished exe and `main.dll`
  with this build's `__payload.bin` / `__constant.bin` and fails the build
  on a mismatch. Tests: `tests/test_check_nuitka_blobs.py`.
- **Defender quarantines local Nuitka builds sometimes.** Its ML model
  (`Program:Win32/Contebrew.A!ml`) intermittently deletes the unsigned
  `main.dll` while Nuitka post-processes it. The build then fails after 5
  attempts with "Failed to add resources to file ...main.dll ... error code
  22". This hit both resource modes on 2026-10-02 and is not a build bug.
  Rerun the build. Exclusions are Defender settings and the machine owner's
  call. #579 signs `main.dll` on signed CI builds for the same reason.

## Gotchas

- **`motion_connector.py` is ~6,800 lines** — the file is doing too much. Don't add to it without considering extraction; recent precedent is `motion_config.py` (May 2025).
- **Plot trace pens stay at one device pixel** (`PlotCell._tracePenWidth`, #616). QPainter has a fast stroker only for pens of at most 1 device px; the old 1.5 px trace pen went through the general stroker and cost ~270 ms per 8-cell repaint on a 3440 px screen (vs ~6 ms), holding the plots to ~2 repaints/s and starving every other control. Canvas scales by the device pixel ratio, so the width is `0.99 / devicePixelRatio`, not `1`. The bolder 1.5 px look comes from stroking each trace twice, the second pass shifted right by half a pen width (both passes stay on the fast stroker). Don't widen the pen for looks without re-measuring at full-screen size.
- **Cross-thread signals:** 135+ signals; several (e.g. `_calibrationCompleteSignal`, `safetyTripDuringCaptureRequested`) fire from USB I/O / scanner worker threads. Use `Qt.QueuedConnection` or you'll race QML.
- **No device I/O in the state-change slot.** SDK `signal_state_changed` is a `pyqtSignal`, so `_on_handle_state_changed` runs queued on the GUI thread, not the SDK monitor thread. Connect-time device commands go in the bring-up worker (`_schedule_device_init` → `_init_console` / `_init_sensor`), which raises `deviceInitBusy` so Start/Check and Calibrate/Test wait for it. The console's sequence used to run inline and froze the app ~3.7 s per connect, delaying every queued event and timer behind it (#667, #721). Code that needs a device's current state while the GUI thread may be behind reads the SDK handle (`_sdk_state`), not the `_xxxConnected` flags.
- **PyInstaller libusb mirror** (`openwater.spec` lines 61–95): if bundled app fails USB enumeration, the runtime hook can't find vendored libusb DLLs. Check the spec's mirror step.
- **libusb ≥ 1.0.30 only (#669):** every `libusb-1.0.dll` the Windows build ships comes from the SDK's `omotion/_vendor` (for pyusb; SDKs before 1.14.0 also shipped `omotion/dfu-util/win*` for `dfu-util.exe`). Both builders keep the libusb1 wheel's own `usb1\libusb-1.0.dll` out: `usb1` is only imported by the SDK's Linux/macOS hotplug provider, and its loader would fall back to the SDK copy anyway. The spec drops **every** `libusb-1.0.dll` whose source is outside the SDK package. That filter dates from the pre-1.14.0 SDKs, when PyInstaller's dependency scan of `dfu-util.exe` / `lsusb.exe` also bundled whatever `libusb-1.0.dll` the build host's search path resolved (a 1.0.29 copy in `System32` on one dev machine) at the bundle root. Both run `scripts/check_libusb.py` on the exact payload (the spec on its Analysis TOC, `build_nuitka.ps1` on `main.dist`) and fail on an older DLL. So an rc whose `sdk-version.txt` pins an SDK release with old DLLs fails to build; release the SDK and bump the pin. The macOS spec refuses a Homebrew libusb older than 1.0.30. Tests: `tests/test_check_libusb.py`.
- **`laser_params.json` is not "tunable":** it ships inside the SDK (`omotion/data/laser_params.json`), not this repo; editing values risks laser-off, wrong pulse widths, safety failures. Treat as locked baseline.
- **SDK is editable, not pinned to a wheel here** (unlike `openmotion-test-app`). Bumping the SDK requires no action; bugs in either repo are visible immediately.
- **Don't track `docs/superpowers/`** — brainstorming specs, implementation plans, and session/status notes are local process artifacts, not repo deliverables. The directory is gitignored (#539 — it was not before, only `.superpowers/` was); keep it that way and never `git add -f` files under it into a PR.

## Branching and releases

- Default branch: `main`; daily work on `next`. PR feature → `next`, `next` → `main` for release.
- Releases triggered by semver tags (e.g. `1.1.2`, `1.1.2-dev.0`, `1.1.2-rc.1`) — see [../CLAUDE.md](../CLAUDE.md) for tag format.
- **SDK pin (#545):** rc and production tags (and main/dispatch builds) install
  exactly `openmotion-sdk==<sdk-version.txt>`; dev tags and pushes to `next`
  install `openmotion-sdk@next`. **Bump `sdk-version.txt` to the SDK release
  that is on PyPI before tagging an rc or production release** — CI fails the
  build (`scripts/check_sdk_pin.py --enforce`) if the installed SDK differs.
  The local dev setup is unaffected: it still installs the SDK editable and
  bundles whatever is installed.
- **Conda build env (#681):** the Windows composite action creates the
  `omotion` env from `conda-win-64.lock`, an explicit spec (exact URL + md5 per
  package, no solve): Python 3.12.14, OpenSSL 3.5.9, libexpat 2.8.5, SQLite
  3.53.4. It then checks the env against the lock and exposes
  `conda list --explicit --md5` as the `conda-explicit-path` output, which the
  public workflow does not publish (same policy as the SBOM). To move a pin,
  regenerate the lock with the recipe in its header. The macOS job is not
  covered: it still uses `actions/setup-python` with `3.12`.
- **sqlcipher3 is vendored, not from PyPI (#682):** `requirements.txt`
  installs `vendor/sqlcipher3/sqlcipher3-0.6.2+sqlcipher4.19.0.openssl3.5.9-*.whl`
  on Windows: sqlcipher3 0.6.2 rebuilt against SQLCipher 4.19.0 (SQLite
  3.53.4) and a static OpenSSL 3.5.9. The PyPI wheel has 4.12.0 and 3.6.0,
  and no newer wheel exists. There is one wheel each for cp312 (the release
  build) and cp313 (the dev setup); any other Windows Python gets no
  sqlcipher3 at all, and macOS never gets it. The Windows action fails the
  build unless `vendor/sqlcipher3/check_sqlcipher.py` reads exactly the
  versions in `vendor/sqlcipher3/pins.txt`. The wheels come from
  `.github/workflows/sqlcipher3-wheels.yml` (runs on a push that changes the
  pins). To bump: edit `pins.txt` (and the OpenSSL version in its
  `conanfile.py`), push, then vendor the run's wheels and `SHA256SUMS`.
  `vendor/sqlcipher3/README.md` has the steps, and
  `tests/test_sqlcipher_rebuild.py` opens a scan DB that SQLCipher 4.12.0
  wrote. A dev env set up before #682 still has the PyPI wheel; re-run
  `pip install -r requirements.txt`.
- **SBOM (#545):** each CI run generates a CycloneDX SBOM of the build
  environment (`cyclonedx-py environment` via `pipx`, then
  `scripts/stamp_sbom.py` sets the app name/tag and, on rc/prod, asserts the
  SDK line equals the pin), so the pin check still gates every rc/prod build.
  **The public workflow no longer publishes it** (#573, Ethan 2026-09-18):
  neither as a workflow artifact nor as a GitHub Release asset, Windows and
  macOS alike, so a Research build's SBOM does not outlive its runner. The
  only SBOM that is kept is the Clinical one, which the private repo
  delivers to the Drive next to the binaries (it describes the same build
  environment recipe, but a separate run). There is no tracked SBOM file.
- **What a tag publishes (#573):** this repo is **public** (release assets, workflow artifacts and Actions logs are world-readable), so `release-build.yml` builds **Research only**: dev tag → unsigned zip + installer; rc tag → **signed** zip + installer; production tag → **signed installer only** (no portable zip); macOS DMG on all three, unchanged. **Clinical is never built, uploaded or attached here.** The private `OpenwaterHealth/openmotion-desktop-app-clinical` repo checks this repo out at the tag, runs the same composite action (`.github/actions/windows-build`, `variants: clinical`) and uploads to a Google Shared Drive: `clinical-prerelease.yml` (dev/rc zip + installer, dev unsigned, rc **signed** for now; started fire-and-forget by the `notify-clinical` job via the `CLINICAL_DISPATCH_TOKEN` secret, so neither build can block the other) and `clinical-release.yml` (**manual only**, production tag on `main`, signed installer, refuses unsigned output). A production tag does nothing on the Clinical side by itself. Because that second caller runs in another repository, the action takes the tag as an **input** and must never read `GITHUB_REF` / `github.sha` (guarded in `tests/test_release_workflow.py`).
- **Code signing (#443, merged 2026-09-17):** **rc and production** tag builds Authenticode-sign the Research onefile exe and Setup bundle (Burn engine signed detached, then the reattached bundle) with the SSL.com EV cert via eSigner CKA (cloud key; `ES_*` org secrets); dev tags and branch pushes build unsigned (signings are metered: 3 per signed build per variant, so 6 per rc tag while Clinical rc builds sign too, and 3 + 3 for a production release and its manual Clinical installer). rc signing of both variants is deliberate for the first releases under #573 and Ethan expects to drop it later to conserve quota. The app MSI inside the bundle is deliberately **not** signed (#569): it never ships on its own, Burn runs it already elevated and verifies it by the hash in its signed manifest; the accepted cost is that an AppLocker / WDAC publisher rule for MSIs would block it. A `workflow_dispatch` with the `sign` input also signs — **ask Ethan before triggering one.** The driver is EV-signed separately, once per driver change, via manual dispatch of the SDK's `driver-msi.yml`, then vendored as `resources/OpenMotionDriver-x64.zip`. Everything funnels through `installer/sign.ps1` on `CODESIGN_THUMBPRINT`. **Before this merged no release build had ever been signed** (the step lived only on the PR branch; 1.5.2 shipped unsigned). The in-app updater pins the same certificate (#544). See [docs/SIGNING.md](docs/SIGNING.md).
- CI workflows: `.github/workflows/release-build.yml` (Windows runner, builds .exe + zip on tags / manual dispatch) and `hil-tests.yml`, which is **retired** (#571, 2026-09-18): the self-hosted HIL system is no longer in use, the workflow is disabled in GitHub and its `workflow_run` trigger is removed; the file is kept for reference with the steps to bring it back in its header. Nothing runs after a release build any more.

### Curating release notes (issue #348)

`release-build.yml`'s auto-generated GitHub Release body is just a raw commit
list since the *previous tag* — dev/rc noise included, and it resets on every
pre-release so it never shows the full diff since the last production
version. Treat it as a traceability appendix, not release notes. Before
announcing an rc/dev build to the test team, curate the release
(`gh release edit <tag> --notes-file <file>`) by adding two sections above
that commit list:

1. **Changelog** — plain-English feature summary since the last *production*
   release (not the last pre-release tag — diff against the last `X.Y.Z`
   with no suffix), grouped by theme. Include `openmotion-sdk` changes too:
   rc/prod tags install the exact SDK release pinned in `sdk-version.txt`
   (#545), so diff the pin at the last production tag
   (`git show <tag>:sdk-version.txt`) against the current pin, and fold in
   anything user-visible.
2. **Known Issues** — currently-open bugs a tester could hit in this build.
   Never list unimplemented/future features here. Cross-check each candidate
   against the merge log first — a ticket can still show "open" on the board
   after its fix merged, since only Varun's verification moves it to Done:
   it sits in **In review** until a `dev`/`rc` build ships it, then in
   **In QA** while he tests (see the board process in [../CLAUDE.md](../CLAUDE.md)).
   **Always confirm the candidate list with Ethan before publishing** — the
   backlog accumulates duplicates, stale hardware-specific reports, and
   test-infra-only bugs that don't belong in a test-team-facing note.

Keep the raw commit list / compare-diff link below the curated sections —
it's the audit trail, not something to delete.

### In-app "What's new" notes (issue #597)

A **Research** build shows a "What's new" modal the first time it launches
after an upgrade. **Clinical builds never show it**: the connector returns no
notes there (which also hides the Settings link), `main.py` doesn't seed the
seen key, and `openwater.spec` / `build_nuitka.ps1` leave the notes file out
of the clinical bundle. Its content is **bundled**, not fetched:
`resources/whats_new.md`, one `## X.Y.Z` section per release, newest first
(authoring rules in the file's header comment; a `- [research]` tag is
accepted and stripped for display).
**Add the section before tagging the first rc of a release** — a build
whose version has no section shows no modal at all. Pre-release suffixes
share the base section, so testers see it once across dev/rc/final. The
last dismissed version is the STATE key `whatsNewSeenVersion`; a fresh
installed copy (no `scans.db` yet) records it silently. A **portable** build
never seeds it (`whats_new.seed_on_first_run`): its data sits next to the
exe, so a new zip in a new folder always looks fresh, and its first launch
shows the running release's notes once. Only the running release's section
shows on a first run, so don't keep sections for releases that predate
the feature. Logic in `whats_new.py`,
UI in `components/WhatsNewModal.qml` (reopenable from Settings →
Application → "What's new"). The file is bundled by `openwater.spec`, the
`build_macos.sh` heredoc and `scripts/build_nuitka.ps1` (Research only) —
keep all three.

## "Start here" by task

| Task | First files |
|---|---|
| Add or change a QML page | `pages/BloodFlow.qml` → `components/` → wire to `motion_connector.py` slot. |
| Hook a new SDK feature into the UI | Add `@pyqtSlot`/`@pyqtSignal` in `motion_connector.py`; bind in the relevant QML page. |
| Modify scan orchestration | `pages/scan/ScanRunner.qml` + the task QMLs. |
| Tune a clinical threshold | `config/app_config.py` (check the tables above first — most knobs live here; thresholds are CONSTANT, so a change is a new build). |
| Reproduce a bug without hardware | Not currently possible in the running app (no working mock mode — see "Working without hardware"). Write a `unit`-marked pytest that mocks the hardware seam instead. |
| Touch laser register defaults | `omotion/data/laser_params.json` in the SDK repo — but loop in firmware/SDK owners first; this is locked baseline data. |
| Diagnose USB enumeration in the packaged exe | `openwater.spec` libusb mirror + `rthook_libusb_paths.py`. |
