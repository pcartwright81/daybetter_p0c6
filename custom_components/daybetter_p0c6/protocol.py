from __future__ import annotations

from dataclasses import dataclass

from .const import MAX_RAW_HEX_BYTES, RGB_FRAME_HEADER, RGB_FRAME_SEGMENTS


@dataclass(frozen=True, slots=True)
class DeviceStatus:
    """Decoded status snapshot from an A110 status dump frame."""

    is_on: bool
    brightness: int
    effect_speed: int | None
    rgb_color: tuple[int, int, int]


def crc16_modbus(data: bytes) -> int:
    """Calculate CRC-16/Modbus (poly 0xA001, init 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def append_crc16(payload: bytes) -> bytes:
    """Append 2-byte little-endian CRC-16/Modbus to a payload."""
    return payload + crc16_modbus(payload).to_bytes(2, "little")


def verify_crc16(frame: bytes) -> bool:
    """Verify trailing 2-byte little-endian CRC-16/Modbus on a frame."""
    if len(frame) < 3:
        return False
    expected = crc16_modbus(frame[:-2]).to_bytes(2, "little")
    return frame[-2:] == expected


def is_speed_template(hex_command: str) -> bool:
    """Return True if the hex command is an 0xA0 template requiring a speed byte."""
    cleaned = hex_command.strip().replace(" ", "").upper()
    if not cleaned:
        return False
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError:
        return False
    return len(raw) >= 3 and raw[0] == 0xA0 and len(raw) < raw[2]


def ensure_crc16(hex_command: str, speed: int = 50) -> str:
    """Ensure a hex command frame has expected payload length and valid CRC-16/Modbus."""
    cleaned = hex_command.strip().replace(" ", "").upper()
    if not cleaned:
        raise ValueError("Hex command cannot be empty")
    raw = bytes.fromhex(cleaned)
    if len(raw) >= 3 and raw[0] == 0xA0:
        expected_len = raw[2]
        if len(raw) == expected_len + 2:
            if verify_crc16(raw):
                return cleaned
            return append_crc16(raw[:-2]).hex().upper()
        if len(raw) < expected_len:
            missing = expected_len - len(raw)
            speed_byte = max(1, min(100, speed))
            pad = bytes([speed_byte] + [0x00] * (missing - 1))
            raw = raw + pad
        return append_crc16(raw).hex().upper()
    if len(raw) >= 3 and verify_crc16(raw):
        return cleaned
    return append_crc16(raw).hex().upper()


def build_rgb_command(red: int, green: int, blue: int) -> str:
    """Build an uppercase solid-RGB hex command with CRC-16/Modbus."""
    for channel in (red, green, blue):
        if not 0 <= channel <= 255:
            raise ValueError(f"RGB channel out of range: {channel}")
    payload = RGB_FRAME_HEADER + bytes((red, green, blue)) + RGB_FRAME_SEGMENTS
    return append_crc16(payload).hex().upper()


def scale_rgb(
    rgb_color: tuple[int, int, int], brightness: int | None
) -> tuple[int, int, int]:
    """Scale an RGB color tuple by Home Assistant brightness (0-255)."""
    if brightness is None or brightness >= 255:
        return rgb_color
    factor = max(0, min(255, brightness)) / 255.0
    return (
        round(rgb_color[0] * factor),
        round(rgb_color[1] * factor),
        round(rgb_color[2] * factor),
    )


def decode_status_dump(hex_frame: str) -> DeviceStatus | None:
    """Decode an A110 status dump frame, validating minimum length and CRC-16."""
    cleaned = hex_frame.strip().upper()
    if not cleaned.startswith("A110"):
        return None
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError:
        return None
    # Minimum 14 payload bytes (indices 0..13 including RGB at 11..13) + 2 CRC bytes.
    if len(raw) < 16 or not verify_crc16(raw):
        return None
    bri_pct = max(0, min(100, raw[6]))
    effect_speed = raw[7] if 1 <= raw[7] <= 100 else None
    return DeviceStatus(
        is_on=raw[3] == 1,
        brightness=round(bri_pct * 255 / 100),
        effect_speed=effect_speed,
        rgb_color=(raw[11], raw[12], raw[13]),
    )


def validate_raw_hex(hex_data: str, max_bytes: int = MAX_RAW_HEX_BYTES) -> str:
    """Validate and normalize a raw hexadecimal command payload."""
    cleaned = hex_data.strip().replace(" ", "").upper()
    if not cleaned:
        raise ValueError("Hex payload cannot be empty")
    raw = bytes.fromhex(cleaned)
    if len(raw) > max_bytes:
        raise ValueError(f"Hex payload exceeds maximum length of {max_bytes} bytes")
    return cleaned
