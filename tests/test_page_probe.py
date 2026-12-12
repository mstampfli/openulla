"""5 GHz UBO page probe: access code, hop kernel and the f/f' plan (standard library only)."""

import random

import page_probe as pp
import pytest

LAP = 0x5A1C3E  # arbitrary test address, not a real device
UAP = 0x47


def test_known_sync_words():
    # LAP 0 gives the well-known default codeword (bit i = i-th bit on air).
    assert pp.sync_word(0) == 0xB0000002C7820E7E
    assert pp.sync_word(pp.GIAC) == 0x4E7A2CCE331A3AE2
    # Every sync word is a valid codeword: parity of the info part.
    for lap in (0, pp.GIAC, 0xFFFFFF, LAP):
        s = pp.sync_word(lap) ^ pp.PN
        assert pp._parity(s >> 34) == s & ((1 << 34) - 1)


def test_id_packet_layout():
    bits = pp.id_packet_bits(LAP)
    assert len(bits) == 68
    sync = pp.sync_word(LAP)
    assert bits[4:] == [sync >> i & 1 for i in range(64)]
    assert bits[3] != bits[4]  # preamble alternates into the sync word


# ---------------------------------------------------------------- hop kernel


def test_perm5_is_a_permutation_and_identity_without_control():
    for p_high in (0, 0x1F, 0x0A):
        for p_low in (0, 0x1FF, 0x155):
            assert sorted(pp.perm5(z, p_high, p_low) for z in range(32)) == list(range(32))
    assert all(pp.perm5(z, 0, 0) == z for z in range(32))
    # One butterfly: P13 swaps Z1 and Z2.
    assert pp.perm5(0b00010, 0b10000, 0) == 0b00100


def test_page_scan_hops_for_address_zero():
    # With all address bits zero the kernel reduces to X -> 2X (even bank),
    # the Core sample-data page-scan sequence 0, 2, 4, ... 62.
    assert [pp.page_scan_channel(x, 0, 0) for x in range(32)] == list(range(0, 64, 2))
    # The response (Y1 = 1, Y2 = 32) lands elsewhere: X = 0 -> k = 32 -> ch 64.
    assert pp.page_response_channel(0, 0, 0) == 64


def test_response_is_never_on_the_scan_channel():
    rng = random.Random(7)
    far = same = n = 0
    for _ in range(300):
        uap, lap = rng.randrange(256), rng.randrange(1 << 24)
        for x in range(32):
            f = pp.page_scan_channel(x, uap, lap)
            g = pp.page_response_channel(x, uap, lap)
            assert 0 <= f < 79 and 0 <= g < 79
            same += f == g
            far += abs(f - g) > 8
            n += 1
    assert same == 0
    assert 0.75 < far / n < 0.88  # "roughly 80 % outside 16 MHz around f(k)"


def test_ubo_raster_unii1():
    assert pp.ubo_mhz("unii1", 0) == 5157
    assert pp.ubo_mhz("unii1", 78) == 5235  # 5236-5245 never used
    assert pp.ubo_mhz("ism", 0) == 2402 and pp.ubo_mhz("ism", 78) == 2480
    with pytest.raises(ValueError):
        pp.ubo_mhz("unii3", 0)  # min_ch not resolved
    assert pp.ubo_mhz("unii3", 0, min_ch=6) == 5741
    with pytest.raises(ValueError):
        pp.ubo_mhz("unii1", 79)


def test_plan_covers_all_phases_with_both_channels_in_band():
    for seed in range(5):
        rng = random.Random(seed)
        uap, lap = rng.randrange(256), rng.randrange(1 << 24)
        plan = pp.page_plan(uap, lap)
        xs = sorted(x for w in plan for x in w.xs)
        assert xs == list(range(32))
        for w in plan:
            assert len(w.xs) <= pp.TRAIN_LENGTH
            assert w.dwell_s >= 32 * 1.28
            for lo in (w.tx_center_mhz, w.rx_center_mhz):
                assert lo % 1 == 0.5  # no channel on the LO
            assert all(abs(o) <= 8 for o in w.page_offsets())
            assert all(abs(o) <= 8 for o in w.reply_offsets())
            for x, f, g in zip(w.xs, w.page_mhz, w.reply_mhz, strict=True):
                assert f == pp.ubo_mhz("unii1", pp.page_scan_channel(x, uap, lap))
                assert g == pp.ubo_mhz("unii1", pp.page_response_channel(x, uap, lap))
    # one train must fit inside the 11.25 ms scan window
    w = pp.page_plan(UAP, LAP)[0]
    assert pp.train_period_us(w) <= pp.PAGE_SCAN_WINDOW_SLOTS * pp.SLOT_US
