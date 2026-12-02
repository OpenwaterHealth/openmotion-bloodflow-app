"""Plain-language messages for firmware updates on bootloader modules (#798).

The SDK's ``FirmwareUpdater`` handles units with the Openwater bootloader, but
its refusals are written for developers: they name ``update()`` arguments
(``acknowledge_irreversible=True``, ``handle=None``), image file names and SWD.
The Updates modal used to show that text verbatim. This module turns the
bootloader cases into a sentence an operator can act on: what is wrong,
whether anything was written, and what to do next. The SDK's own text stays
in the log.

Two checks run before the device is asked to enter DFU, so the common
bootloader failures never reset anything:

* another module already sitting in DFU (bootloader mode), which the SDK
  refuses as ambiguous only after the update has started, and
* a module running from the bootloader's slot when the downloaded release has
  no signed image for it.

Everything here is best effort and never raises: a check that cannot run
returns "no problem found" and the SDK's own gate still applies.
"""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger("openmotion.bloodflow-app.firmware")

# The SDK names for the two boot modes (omotion.boot_mode.BootMode values).
BOOTLOADER = "bootloader"
BARE_METAL = "bare_metal"


class FirmwareUpdateRefused(RuntimeError):
    """A pre-flight check refused the update before anything was touched.
    Its text is already the user-facing message."""


def _mode_value(mode) -> str | None:
    """``BootMode`` (or its string value) -> the value string, else None."""
    if mode is None:
        return None
    return str(getattr(mode, "value", mode))


def _lower(label: str) -> str:
    return label[:1].lower() + label[1:] if label else label


def read_boot_mode(handle) -> str | None:
    """``"bootloader"`` / ``"bare_metal"`` for a running module, else None.

    Asks the application over its normal command link (OW_CMD_BOOT_INFO), so
    no DFU cycle. Firmware without the command, and SDKs without the call,
    give None."""
    getter = getattr(handle, "get_boot_mode", None)
    if getter is None:
        return None
    try:
        value = _mode_value(getter())
    except Exception:                               # noqa: BLE001 - best effort
        logger.debug("get_boot_mode failed", exc_info=True)
        return None
    return value if value in (BOOTLOADER, BARE_METAL) else None


def dfu_devices_present() -> int:
    """How many STM32 DFU devices (0483:df11) are on USB right now; 0 when the
    SDK's DFU class can't be loaded or USB can't be enumerated."""
    try:
        from omotion.dfu.stm32dfu import STM32DFU
        return len(STM32DFU.list_devices())
    except Exception:                               # noqa: BLE001 - best effort
        logger.debug("DFU enumeration failed", exc_info=True)
        return 0


def dfu_already_attached_message(label: str) -> str:
    return (f"{label} was not updated: another module is already in bootloader "
            "(firmware update) mode, so Open-Motion can't tell which unit to "
            "flash. Nothing was written. Power-cycle the devices so they "
            "restart normally, then try again.")


def check_before_dfu(device_key: str, label: str, handle, bin_path,
                     boot_mode: str | None) -> None:
    """Raise :class:`FirmwareUpdateRefused` when the update cannot work, before
    the device is reset into DFU."""
    if dfu_devices_present():
        raise FirmwareUpdateRefused(dfu_already_attached_message(label))
    if boot_mode == BOOTLOADER and not _has_signed_image(device_key, bin_path):
        raise FirmwareUpdateRefused(_no_signed_image_message(label))


def _has_signed_image(device_key: str, bin_path) -> bool:
    """Is a signed (bootloader slot) image for this kind next to ``bin_path``?

    The download directory holds every candidate asset of the release
    (``download_firmware``), but it is shared across releases, so a leftover
    from another release can make this say True. That only skips the early
    refusal: the SDK still picks the image from this release's downloads and
    refuses on its own, and :func:`describe_failure` words that refusal."""
    try:
        from omotion.boot_mode import BootMode
        from omotion.firmware_update import (
            FirmwareKind, UnsupportedReleaseError, resolve_asset,
        )
    except Exception:                               # noqa: BLE001 - old SDK
        return True
    kind = FirmwareKind.CONSOLE if device_key == "console" else FirmwareKind.SENSOR
    try:
        names = [p.name for p in Path(bin_path).parent.iterdir() if p.is_file()]
        resolve_asset(kind, BootMode.BOOTLOADER, names)
    except UnsupportedReleaseError:
        return False
    except Exception:                               # noqa: BLE001 - best effort
        return True
    return True


def _no_signed_image_message(label: str) -> str:
    return (f"{label} was not updated: it has the Openwater bootloader, which "
            "only accepts signed firmware, and this firmware release has no "
            "signed image for it. Nothing was written. Contact Openwater "
            "support for a signed release.")


def describe_failure(exc: BaseException, label: str, *,
                     boot_mode: str | None = None,
                     bootloader_version: str | None = None) -> str | None:
    """The user-facing message for an update failure that involves the
    bootloader, or None to keep the caller's default.

    ``boot_mode`` / ``bootloader_version`` are what the SDK's updater saw in
    DFU (``FirmwareUpdater.last_boot_mode`` / ``last_bootloader_version``),
    falling back to what the running module reported before the update."""
    if isinstance(exc, FirmwareUpdateRefused):
        return str(exc)

    try:
        from omotion import firmware_update as fwu
    except Exception:                               # noqa: BLE001 - old SDK
        fwu = None

    def _is(name: str) -> bool:
        cls = getattr(fwu, name, None) if fwu is not None else None
        return isinstance(cls, type) and isinstance(exc, cls)

    text = str(exc)
    lower = _lower(label)
    mode = _mode_value(getattr(exc, "boot_mode", None)) or _mode_value(boot_mode)
    if mode not in (BOOTLOADER, BARE_METAL):
        mode = None
    version = getattr(exc, "bootloader_version", None) or bootloader_version
    if not isinstance(version, str):
        version = None

    if _is("BootloaderChangeRequired"):
        if mode == BARE_METAL:
            return (f"{label} was not updated: this firmware is built for modules "
                    f"with the Openwater bootloader, and this {lower} doesn't have "
                    "one. Nothing was written.")
        which = f" ({version})" if version else ""
        return (f"{label} was not updated: it has an older Openwater "
                f"bootloader{which} that can't accept this firmware, and "
                "replacing a bootloader can't be done from Open-Motion. Nothing "
                f"was written. Power-cycle the {lower} to return it to normal "
                "use, and contact Openwater support to upgrade its bootloader.")

    if _is("UnsupportedReleaseError"):
        if mode == BOOTLOADER or "bootloader is active" in text:
            return _no_signed_image_message(label)
        return None

    if _is("UpdaterRefusedError"):
        return (f"{label} was not updated: its bootloader could not be "
                "replaced. It still runs its current firmware. Contact "
                "Openwater support.")

    if "a DFU device is already attached" in text:
        return dfu_already_attached_message(label)

    if "could not tell whether this device has the bootloader" in text:
        return (f"{label} was not updated: Open-Motion couldn't tell which "
                "bootloader the module has, and flashing it to the wrong place "
                f"would break it. Nothing was written. Power-cycle the {lower} "
                "and try again.")

    if mode == BOOTLOADER:
        if _is("ImageRejectedError"):
            return (f"{label} was not updated: its bootloader rejected this "
                    "firmware image (signature or version check). If the "
                    f"{lower} doesn't reconnect on its own, power-cycle it. "
                    "Details are in the app log.")
        return (f"{label} update failed while the module was in its "
                f"bootloader. If the {lower} doesn't reconnect on its own, "
                "power-cycle it. Details are in the app log.")
    return None
