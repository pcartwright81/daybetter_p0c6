from __future__ import annotations

import pytest

from custom_components.daybetter_p0c6.protocol import (
    append_crc16,
    build_rgb_command,
    crc16_modbus,
    decode_status_dump,
    ensure_crc16,
    is_speed_template,
    scale_rgb,
    validate_raw_hex,
    verify_crc16,
)

CAPTURED_FRAMES = [
    "A0041A6666FF0102030405060708090A0B0C0D0E0F10111213144FC1",
    "A0041A9933FF0102030405060708090A0B0C0D0E0F10111213148537",
    "A0110401B121",
    "A011040070E1",
    "A0100401E0E1",
    "A009042270FF",
    "A0090428F0F8",
    "a1110401b0dd",
    "a1040401a119",
    "a109040130da",
]


@pytest.mark.parametrize("hex_frame", CAPTURED_FRAMES)
def test_captured_frames_verify_crc16_modbus(hex_frame: str) -> None:
    raw = bytes.fromhex(hex_frame)
    assert verify_crc16(raw) is True
    assert append_crc16(raw[:-2]) == raw


def test_build_rgb_command_matches_captured_samples() -> None:
    assert (
        build_rgb_command(0x66, 0x66, 0xFF)
        == "A0041A6666FF0102030405060708090A0B0C0D0E0F10111213144FC1"
    )
    assert (
        build_rgb_command(0x99, 0x33, 0xFF)
        == "A0041A9933FF0102030405060708090A0B0C0D0E0F10111213148537"
    )


def test_build_rgb_command_rejects_out_of_range() -> None:
    with pytest.raises(ValueError):
        build_rgb_command(256, 0, 0)
    with pytest.raises(ValueError):
        build_rgb_command(0, -1, 0)


def test_verify_crc16_detects_corruption() -> None:
    corrupted = bytearray(bytes.fromhex("A0110401B121"))
    corrupted[-1] ^= 0xFF
    assert verify_crc16(bytes(corrupted)) is False
    assert verify_crc16(b"\x01\x02") is False
    assert crc16_modbus(bytes.fromhex("A0110401")) == 0x21B1


def test_ensure_crc16_preserves_complete_and_pads_classic_templates() -> None:
    assert ensure_crc16("a009042270ff") == "A009042270FF"
    padded = ensure_crc16("A009082A070200")
    raw = bytes.fromhex(padded)
    assert len(raw) == 10
    assert raw[:8] == bytes.fromhex("A009082A07020032")
    assert verify_crc16(raw) is True

    fast = bytes.fromhex(ensure_crc16("A009082A070200", speed=80))
    assert fast[:8] == bytes.fromhex("A009082A07020050")
    assert verify_crc16(fast) is True


def test_ensure_crc16_rejects_empty_and_repairs_corrupted_crc_without_doubling() -> (
    None
):
    with pytest.raises(ValueError):
        ensure_crc16("   ")

    # A0 09 04 22 has expected_len=4; corrupting the trailing 2-byte CRC should
    # recalculate it in place (6 bytes total), not append a second CRC (8 bytes).
    corrupted = "A00904220000"
    repaired = ensure_crc16(corrupted)
    assert repaired == "A009042270FF"
    assert len(bytes.fromhex(repaired)) == 6


def test_is_speed_template_and_scale_rgb() -> None:
    assert is_speed_template("A009082A070200") is True
    assert is_speed_template("A009042270FF") is False
    assert is_speed_template("") is False
    assert is_speed_template("ZZZZ") is False

    assert scale_rgb((200, 100, 50), 0) == (0, 0, 0)
    assert scale_rgb((200, 100, 50), 255) == (200, 100, 50)
    assert scale_rgb((200, 100, 50), None) == (200, 100, 50)


def test_decode_status_dump_rejects_15_byte_frame_where_blue_overlaps_crc() -> None:
    # 13-byte payload + 2-byte CRC = 15 bytes -> index 13 is first byte of CRC!
    too_short_payload = bytes.fromhex("A1100D01C8006432320000FF0F")
    too_short_frame = append_crc16(too_short_payload).hex().upper()
    assert len(bytes.fromhex(too_short_frame)) == 15
    assert decode_status_dump(too_short_frame) is None

    # 14-byte payload + 2-byte CRC = 16 bytes -> valid minimum frame.
    valid_payload = bytes.fromhex("A1100E01C8006432320000FF0FE7")
    valid_frame = append_crc16(valid_payload).hex().upper()
    assert len(bytes.fromhex(valid_frame)) == 16
    status = decode_status_dump(valid_frame)
    assert status is not None
    assert status.is_on is True
    assert status.brightness == 255
    assert status.effect_speed == 50
    assert status.rgb_color == (255, 15, 231)


def test_validate_raw_hex_enforces_non_empty_valid_and_max_bytes() -> None:
    assert validate_raw_hex("a0 10 04 01 e0 e1") == "A0100401E0E1"
    with pytest.raises(ValueError):
        validate_raw_hex("   ")
    with pytest.raises(ValueError):
        validate_raw_hex("NOT_HEX")
    with pytest.raises(ValueError):
        validate_raw_hex("AA" * 513, max_bytes=512)
    with pytest.raises(ValueError, match="control whitespace"):
        validate_raw_hex("A0\n10\t0401E0E1")


def test_ensure_crc16_rejects_control_whitespace_and_mismatched_a0_lengths() -> None:
    with pytest.raises(ValueError, match="control whitespace"):
        ensure_crc16("A0\n09\t042270FF")

    # Exact expected_len payload (no CRC yet) gets CRC appended cleanly
    assert ensure_crc16("a0 09 04 22") == "A009042270FF"

    # Length header < 3 is invalid
    with pytest.raises(ValueError, match="Invalid 0xA0 frame length header"):
        ensure_crc16("A0090201")

    # expected_len=4, but 5 bytes supplied (not 4 and not 4+2=6)
    with pytest.raises(ValueError, match="does not match header length"):
        ensure_crc16("A009042200")

    # expected_len=4, but 7 bytes supplied
    with pytest.raises(ValueError, match="does not match header length"):
        ensure_crc16("A0090422001122")


def test_decode_status_dump_rejects_mismatched_length_header() -> None:
    # 14-byte payload but header raw[2] claims 0x10 (16 bytes) instead of 0x0E (14)
    bad_header_payload = bytes.fromhex("A1101001C8006432320000FF0FE7")
    bad_frame = append_crc16(bad_header_payload).hex().upper()
    assert decode_status_dump(bad_frame) is None
