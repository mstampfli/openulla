"""Tests for the Vision Pro M5 24M372 / AirPods 5 9B47 Classic State-0 baseband model."""

import json

import pytest
import verify_classic_duration
import vision_classic_baseband as bb


def test_state0_templates_and_five_descriptor_durations():
    assert len(bb.first_descriptor_template(9)) * 8 == 256
    assert len(bb.first_descriptor_template(10)) * 8 == 528
    assert bb.first_descriptor_template(9)[:8] == b"\x6c" * 8
    assert bb.first_descriptor_template(10)[:18] == b"\x32\x1d" * 9

    assert bb.state0_duration_units(9) == (932, 233)
    assert bb.state0_duration_units(10) == (1204, 151)
    assert bb.state0_duration_units(10, segment_length=240, bitmap=3) == (5460, 683)


def test_classic_media_counts_round_over_the_combined_size():
    # 9B47 ACIB 0x99960 via the header handler. One 240-byte plane distinguishes
    # the rounding from a fixed overhead per plane. Two happen to agree at k=60.
    for mask in (1, 2, 4, 8):
        assert bb.state0_duration_units(10, 240, mask) == (3348, 419)
        assert bb.state0_duration_units(10, 240, mask, divisor_k=80) == (5668, 709)
    assert bb.state0_duration_units(10, 240, 3, divisor_k=80) == (9764, 1221)
    # Either side of exact multiples of 60 and 80 before the four-byte increments.
    assert bb.state0_duration_units(10, 52, 1) == (1716, 215)
    assert bb.state0_duration_units(10, 53, 1) == (1756, 220)
    assert bb.state0_duration_units(10, 72, 1, divisor_k=80) == (2548, 319)
    assert bb.state0_duration_units(10, 73, 1, divisor_k=80) == (2924, 366)


def test_source_media_header_and_descriptor_sum():
    # 24M372 ACIB 0x98bdc, 37 bytes per selected plane, a cleared header.
    # The low halfword excludes the final expansion carried by descriptor 13.
    for mode, mask, k, variant, size, total in [
        (9, 1, 60, 0, 49, 1324),
        (10, 3, 60, 0, 98, 1988),
        (10, 3, 80, 0, 98, 2996),
        (10, 7, 60, 1, 147, 2380),
        (10, 7, 80, 1, 143, 2852),
        (10, 15, 60, 0, 192, 2740),
    ]:
        header = bb.build_dma_header(
            bytes(6), segment_length=37, bitmap=mask, divisor_k=k, variant=variant
        )
        assert int.from_bytes(header[:2], "little") == size
        assert header[2] == (k == 80) + 2 * variant
        assert bb.state0_duration_units(mode, 37, mask, divisor_k=k, variant=variant)[0] == total


def test_duration_field_limits_and_firmware_identity():
    assert bb.state0_duration_units(9, 4095, 15, divisor_k=80, variant=1) == (184852, 46213)
    for args in ({"segment_length": 4096}, {"bitmap": 16}, {"divisor_k": 61}, {"variant": 2}):
        with pytest.raises(ValueError):
            bb.state0_duration_units(10, **args)
        with pytest.raises(ValueError):
            bb.build_dma_header(bytes(6), **args)
    with pytest.raises(ValueError, match="9B47"):
        verify_classic_duration.compare(b"synthetic input")


def test_dma_header_and_ccm_shaped_auxiliary_block():
    source_le = bytes.fromhex("66 55 44 33 22 11")
    zero_hdr = bb.build_dma_header(source_le)
    assert len(zero_hdr) == 17
    assert zero_hdr[4:8] == bytes.fromhex("66 55 44 33")
    assert zero_hdr[13] == 0x04 and zero_hdr[16] == 0x00

    media_hdr = bb.build_dma_header(source_le, segment_length=240, bitmap=3)
    assert media_hdr.hex() == "1402000066554433f03000000004000000"

    aux = bb.build_auxiliary_block(
        zero_hdr,
        counter=0x08345678,
        subslot=5,
        part=0,
        context_8=bytes.fromhex("10 20 30 40 50 60 70 80"),
    )
    assert len(aux) == 32
    assert aux[:18].hex() == "49785634580010203040506070800000000e"
    assert aux[18:].hex() == "0000665544330000000000040000"


def test_hop_matrix_prng_and_stream_counter_decrement(capsys, monkeypatch):
    source_le = bytes.fromhex("66 55 44 33 22 11")
    active = list(range(10, 116))
    cold = bb.select_hop_indices(source_le, 0x2494, active, draws=4, stream_counter_5cb=0)
    warm = bb.select_hop_indices(source_le, 0x2494, active, draws=4, stream_counter_5cb=3)
    assert len(cold) == 4
    assert all(10 <= row["index"] <= 115 for row in cold)
    assert cold[1]["source_state0_index"] == cold[1]["index"]
    assert warm[1]["source_state0_index"] == cold[1]["index"] - 1

    monkeypatch.setattr(
        "sys.argv",
        ["vision_classic_baseband.py", "--source-address", "11:22:33:44:55:66"],
    )
    assert bb.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["zero_payload_units"] == 1204
    assert report["nominal_duration_us"] == 151
