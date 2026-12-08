"""Structural checks for BCM4345C0 HCD patching and the Pi session PDU plan."""

import json
import struct

import pi_bcm4345c0_patch as patcher
import pi_ulla_session as runner
import pytest

from openulla import aap, lmp


def _synthetic_stock_0382() -> bytes:
    """Build a synthetic 0382-shaped HCD with non-overlapping Write_RAM records and Launch_RAM."""
    out = bytearray()

    # Record 0: covers file offset 0x9E (`HCD_REV_OFFSET`), placing 0x7E there.
    rec0_payload = bytearray(200)
    # Record 0 starts at file offset 0; payload byte j sits at file offset 7 + j.
    rec0_payload[patcher.HCD_REV_OFFSET - 7] = 0x7E
    out.extend(struct.pack("<HBI", 0xFC4C, 4 + len(rec0_payload), 0x00219C42) + rec0_payload)

    # Record 1: covers `RX_HOOK_ADDR` (0x000D6480) with stock `mov r1, r6; mov r0, r5` + 4 bytes.
    hook_payload = patcher.RX_HOOK_ORIG + bytes.fromhex("8b f7 6e ff") + b"\x00" * 16
    hook_hdr = struct.pack("<HBI", 0xFC4C, 4 + len(hook_payload), patcher.RX_HOOK_ADDR)
    out.extend(hook_hdr + hook_payload)

    # Pad cleanly with 240-byte non-overlapping Write_RAM blocks up to before `HCD_SEL_OFFSET`.
    next_addr = 0x000C0000
    while len(out) + 7 + 240 < patcher.HCD_SEL_OFFSET:
        out.extend(struct.pack("<HBI", 0xFC4C, 4 + 240, next_addr) + b"\x00" * 240)
        next_addr += 240

    # Record covering `HCD_SEL_OFFSET` (0xF1A4) with `STOCK_SELECTOR` (0x000D863D).
    gap = patcher.HCD_SEL_OFFSET - (len(out) + 7)
    assert 0 <= gap <= 220
    sel_payload = bytearray(gap + 16)
    struct.pack_into("<I", sel_payload, gap, patcher.STOCK_SELECTOR)
    out.extend(struct.pack("<HBI", 0xFC4C, 4 + len(sel_payload), 0x000DC168) + sel_payload)

    # Trailing Launch_RAM record.
    out.extend(patcher.LAUNCH_TAIL)
    return bytes(out)


def test_apply_patch_0384_and_0385_preserve_record_framing():
    stock = _synthetic_stock_0382()

    p0384 = patcher.apply_patch(stock, "0384", check_sha256=False)
    assert p0384[patcher.HCD_REV_OFFSET] == 0x80
    assert struct.unpack_from("<I", p0384, patcher.HCD_SEL_OFFSET)[0] == (patcher.PATCH_BASE | 1)
    assert p0384[-7:] == patcher.LAUNCH_TAIL
    recs_384 = patcher.parse_hcd_records(p0384)
    assert recs_384[-2][1:] == (0xFC4C, patcher.PATCH_BASE, bytes.fromhex(patcher.PATCH_0384_HEX))

    p0385 = patcher.apply_patch(stock, "0385", check_sha256=False)
    assert p0385[patcher.HCD_REV_OFFSET] == 0x81
    assert struct.unpack_from("<I", p0385, patcher.HCD_SEL_OFFSET)[0] == (patcher.PATCH_BASE | 1)
    assert p0385[-7:] == patcher.LAUNCH_TAIL
    recs_385 = patcher.parse_hcd_records(p0385)
    hook_rec = next(payload for _, _, addr, payload in recs_385 if addr == patcher.RX_HOOK_ADDR)
    assert hook_rec[:8] == patcher.encode_thumb_bl_and_nops(
        patcher.RX_HOOK_ADDR, patcher.PATCH_0385_RX_BRIDGE
    )
    appended = b"".join(
        payload for _, _, addr, payload in recs_385 if patcher.PATCH_BASE <= addr < 0x00100000
    )
    assert appended == bytes.fromhex(patcher.PATCH_0385_HEX)


def test_apply_patch_refuses_wrong_digest_or_sram_overlap():
    stock = _synthetic_stock_0382()
    with pytest.raises(ValueError, match="stock BCM4345C0 HCD"):
        patcher.apply_patch(stock, "0384", check_sha256=True)

    overlapping = (
        stock[:-7]
        + struct.pack("<HBI", 0xFC4C, 8, patcher.PATCH_BASE)
        + b"\x00\x00\x00\x00"
        + patcher.LAUNCH_TAIL
    )
    with pytest.raises(ValueError, match="overlaps patch SRAM"):
        patcher.apply_patch(overlapping, "0384", check_sha256=False)


def test_patch_and_session_dry_runs_emit_valid_openulla_frames(capsys, monkeypatch):
    monkeypatch.setattr("sys.argv", ["pi_bcm4345c0_patch.py", "--variant", "0384", "--dry-run"])
    assert patcher.main() == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["local_hci_revision"] == 384
    assert plan["patch_sram_bytes"] == 136

    monkeypatch.setattr(
        "sys.argv",
        [
            "pi_ulla_session.py",
            "run",
            "--dry-run",
            "--send-regulatory",
            "--query-bands",
            "--band-mask",
            "0x04",
        ],
    )
    assert runner.main() == 0
    steps = json.loads(capsys.readouterr().out)
    by_step = {row["step"]: bytes.fromhex(row["hex"]) for row in steps}

    assert lmp.Features.from_bytes(by_step["0x7b/0x0a feature request"]).word == 0x20
    assert aap.parse_frame(by_step["open service 4 (versions 1,2)"]).ftype == aap.FrameType.OPEN
    reg_frame = aap.parse_frame(by_step["0x0029 eight-slot regulatory input"])
    assert aap.parse_payload(reg_frame.body) == (0x0029, runner.CN_REGULATORY_ROW)
    assert lmp.BandBlock.from_bytes(by_step["0x7b/0x15 band block query"]).reply is False
    assert lmp.AllowedBands.from_bytes(by_step["0x7b/0x17 allowed-band mask"]).mask == 0x04
    assert len(lmp.BandRanges.from_bytes(by_step["0x7b/0x1c channel ranges"]).ranges) == 2
    assert lmp.SetupRequest.from_bytes(by_step["0x73 setup request"]).radio_value == 0xAF440D26
    cfg = lmp.Configuration.from_bytes(
        by_step["0x74 timed switch schedule (after peer 06/07 73)"]
    )
    assert cfg.value32 == 0x002028 and cfg.value16 == 69
