"""Which Bluetooth scanners see a NOAH, and which of them could connect to it."""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant


@dataclass(frozen=True)
class ScannerPath:
    name: str
    rssi: int
    connectable: bool


def paths(hass: HomeAssistant, address: str) -> list[ScannerPath]:
    """All scanners currently seeing the address, strongest first."""
    found = [
        ScannerPath(d.scanner.name, d.advertisement.rssi, d.scanner.connectable)
        # connectable=False means "include passive-only scanners as well"
        for d in bluetooth.async_scanner_devices_by_address(hass, address, connectable=False)
    ]
    return sorted(found, key=lambda s: s.rssi, reverse=True)


def best_path(found: list[ScannerPath]) -> ScannerPath | None:
    """Strongest connectable scanner. Home Assistant also weighs free slots and failures."""
    return next((s for s in found if s.connectable), None)


def describe(hass: HomeAssistant, address: str) -> str:
    """Readable summary for log messages."""
    found = paths(hass, address)
    if not found:
        return "no Bluetooth scanner currently receives this NOAH"
    listing = ", ".join(f"{s.name} {s.rssi} dBm{'' if s.connectable else ' (passive only)'}" for s in found)
    if best_path(found) is None:
        return f"only passive scanners receive it, none can connect: {listing}"
    return f"seen by: {listing}"
