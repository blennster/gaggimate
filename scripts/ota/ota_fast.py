"""Batched BLE OTA uploader based on https://github.com/fbiego/ESP32_BLE_OTA_Arduino."""

import argparse
import asyncio
import re
import struct
import sys
from pathlib import Path
from time import monotonic

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

UART_RX_CHAR_UUID = "fe590002-54ae-4a28-9f74-dfccb248601d"
UART_TX_CHAR_UUID = "fe590003-54ae-4a28-9f74-dfccb248601d"

PART_SIZE = 19000
MAX_PAYLOAD = 242  # Controller MTU 247 minus ATT (3) and OTA (2) headers
TIMEOUT = 60
REBOOT_TIMEOUT = 15


async def start_ota(address: str, firmware: bytes, *, batch_size: int):
    device = await BleakScanner.find_device_by_address(address, timeout=20)
    if device is None:
        raise RuntimeError(f"Device {address} not found")

    signals = asyncio.Queue()
    disconnected = asyncio.Event()
    fast = False

    def handle_disconnect(_):
        disconnected.set()
        signals.put_nowait(None)

    def handle_rx(_, data):
        # Fast-mode controllers also notify older senders after each part.
        if fast and data[0] == 0xF1:
            return
        signals.put_nowait(data)

    def check_signal(data, opcode=None):
        if data is None:
            raise RuntimeError("Device disconnected before confirming installation")
        if data[0] == 0x0F:
            raise RuntimeError(data[1:].decode(errors="replace"))
        if data[0] != opcode:
            raise RuntimeError(f"Unexpected OTA signal: {data.hex()}")
        return data[1:]

    async def expect(opcode):
        return check_signal(await asyncio.wait_for(signals.get(), TIMEOUT), opcode)

    async with BleakClient(device, disconnected_callback=handle_disconnect) as client:
        rx = client.services.get_characteristic(UART_RX_CHAR_UUID)
        if rx is None:
            raise RuntimeError("OTA write characteristic not found")
        await asyncio.wait_for(client.start_notify(UART_TX_CHAR_UUID, handle_rx), TIMEOUT)
        payload = min(MAX_PAYLOAD, rx.max_write_without_response_size - 2)
        # Packet indices are one byte, even on links with a small MTU.
        part_size = min(PART_SIZE, payload * 256)
        parts = (len(firmware) + part_size - 1) // part_size

        async def begin():
            await client.write_gatt_char(rx, struct.pack(">BI", 0xFE, len(firmware)), response=True)
            await client.write_gatt_char(rx, struct.pack(">BHH", 0xFF, parts, payload), response=True)
            await client.write_gatt_char(rx, b"\xfd", response=True)

        async def send_part(index, part):
            for packet, offset in enumerate(range(0, len(part), payload)):
                if not signals.empty():
                    check_signal(signals.get_nowait())
                data = bytes((0xFB, packet)) + part[offset:offset + payload]
                # Pace bursts with a write response; the part commit covers the final short burst.
                wait = batch_size > 0 and (packet + 1) % batch_size == 0
                await client.write_gatt_char(rx, data, response=wait)
            # The controller acknowledges only after flashing this part.
            await client.write_gatt_char(rx, struct.pack(">BHH", 0xFC, len(part), index), response=True)

        await asyncio.wait_for(begin(), TIMEOUT)
        mode = await expect(0xAA)
        if mode not in (b"\x00", b"\x01"):
            raise RuntimeError(f"Unknown OTA mode: {mode.hex()}")
        fast = mode == b"\x01"
        pacing = f"batch size {batch_size}" if batch_size else "part responses only"
        print(f"{len(firmware)} bytes, {'fast' if fast else 'slow'} mode, {payload} bytes/packet, {pacing}")
        started = monotonic()
        for index, offset in enumerate(range(0, len(firmware), part_size)):
            if index and not fast:
                requested = await expect(0xF1)
                if int.from_bytes(requested, "big") != index:
                    raise RuntimeError(f"Expected request for part {index}, got {requested.hex()}")

            part = firmware[offset:offset + part_size]
            await asyncio.wait_for(send_part(index, part), TIMEOUT)
            sent = offset + len(part)
            elapsed = monotonic() - started
            print(f"\rUpload: {sent / len(firmware):6.1%}  {sent / 1024 / elapsed:.1f} KiB/s  "
                  f"{elapsed:.1f}s", end="", flush=True)

        print("\nVerifying firmware...")
        await expect(0xF2)
        print("Installed. Waiting for reboot...")
        try:
            await asyncio.wait_for(disconnected.wait(), REBOOT_TIMEOUT)
        except asyncio.TimeoutError:
            raise RuntimeError("Firmware installed, but reboot disconnect timed out") from None
        print(f"Device disconnected. OTA complete in {monotonic() - started:.1f}s.")


def main():
    parser = argparse.ArgumentParser(description="Upload controller firmware over BLE")
    parser.add_argument("address", help="BLE MAC address or macOS UUID")
    parser.add_argument("firmware", type=Path)
    pacing = parser.add_mutually_exclusive_group()
    pacing.add_argument("--batch-size", type=int, default=8, metavar="N",
                        help="Request a BLE response every N packets (default: 8; 0: part commits only)")
    pacing.add_argument("--reliable", dest="batch_size", action="store_const", const=1,
                        help="Wait for a BLE response to every data packet (same as --batch-size 1)")
    args = parser.parse_args()
    if args.batch_size < 0:
        parser.error("--batch-size must be non-negative")
    mac = r"(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}"
    uuid = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
    if not re.fullmatch(f"{mac}|{uuid}", args.address, re.IGNORECASE):
        parser.error(f"Invalid BLE address: {args.address}")
    try:
        firmware = args.firmware.read_bytes()
        if not firmware:
            parser.error("Firmware file is empty")
        asyncio.run(start_ota(args.address, firmware, batch_size=args.batch_size))
    except asyncio.TimeoutError:
        print("\nOTA timed out waiting for the device", file=sys.stderr)
        return 1
    except (OSError, BleakError, RuntimeError) as error:
        print(f"\nOTA failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
