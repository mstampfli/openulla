"""5 GHz UBO page probe: IQ round trips, full-duplex leakage and the detectors.

Needs numpy and scipy; skipped without them.
"""

import page_probe as pp
import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("scipy")

FS = 20_000_000
LAP = 0x5A1C3E  # arbitrary test address, not a real device
UAP = 0x47


def _noise(rng, n, snr_db):
    """Complex noise for a unit-amplitude burst at ``snr_db`` in 1 MHz (20 MS/s)."""
    noise_power = 10 ** (-snr_db / 10) * FS / 1e6
    v = rng.normal(scale=np.sqrt(noise_power / 2), size=(n, 2))
    return (v[:, 0] + 1j * v[:, 1]).astype(np.complex64)


def _reply(n_total, at, off_mhz, cfo_hz=40e3):
    burst = pp.gfsk(pp.id_packet_bits(LAP), FS)
    out = np.zeros(n_total, np.complex64)
    n = np.arange(len(burst))
    out[at : at + len(burst)] = burst * np.exp(
        2j * np.pi * (off_mhz * 1e6 + cfo_hz) * (at + n) / FS
    )
    return out


def _shared_lo_window():
    w = next(w for w in pp.page_plan(UAP, LAP) if w.tx_center_mhz == w.rx_center_mhz)
    assert len(w.xs) >= 3
    return w


def test_full_duplex_round_trip_with_tx_leakage():
    """Own TX leaks 60 dB above a 3 dB-SNR reply; blanking keeps the reply."""
    rng = np.random.default_rng(11)
    w = _shared_lo_window()
    train = pp.tx_buffer(LAP, w, FS, 1)
    period = len(train)
    lag = 3_217  # capture starts mid-stream
    reps = 6
    tx = np.roll(np.tile(train, reps), lag)
    leak = 1000 * tx  # +60 dB
    exp = pp.expected_replies(w, FS, reps, lag)
    at, off, x = exp[2 * len(w.xs) + 2]  # third ID of the third train answers
    rx = leak + _reply(len(tx), at, off) + _noise(rng, len(tx), 3)
    found_lag = pp.align_tx(rx, train, FS)
    assert found_lag is not None and abs(found_lag - lag) <= 20
    blank = pp.tx_mask(len(rx), train, found_lag, FS)
    assert not blank[at : at + 1360].any()  # the reply slot is never blanked
    hits = pp.detect_id_coherent(rx, FS, LAP, sorted(set(w.reply_offsets())), blank=blank)
    found = pp.replies(hits, pp.expected_replies(w, FS, reps + 1, found_lag - period), FS)
    assert [fx for _, fx in found] == [x]
    assert abs(found[0][0].sample - at) <= 3 * FS // 1_000_000


def test_leakage_without_blanking_is_not_a_reply():
    # Our own IDs on f(X) never sit on a reply channel f'(X) at reply time.
    rng = np.random.default_rng(4)
    w = _shared_lo_window()
    train = pp.tx_buffer(LAP, w, FS, 1)
    rx = np.tile(train, 3) * 1000 + _noise(rng, 3 * len(train), 0)
    hits = pp.detect_id_coherent(rx, FS, LAP, sorted(set(w.reply_offsets())))
    assert pp.replies(hits, pp.expected_replies(w, FS, 3), FS) == []


def test_align_returns_none_when_tx_not_in_rx():
    rng = np.random.default_rng(2)
    w = _shared_lo_window()
    train = pp.tx_buffer(LAP, w, FS, 1)
    assert pp.align_tx(_noise(rng, 4 * len(train), 0), train, FS) is None


def test_coherent_detector_at_0db_with_default_power_floor():
    rng = np.random.default_rng(21)
    burst = pp.gfsk(pp.id_packet_bits(LAP), FS, h=0.30)
    found = 0
    for _ in range(10):
        sig = np.zeros(20_000, np.complex64)
        cfo = rng.uniform(-100e3, 100e3)
        sig[8000 : 8000 + len(burst)] = burst * np.exp(
            2j * np.pi * cfo * np.arange(len(burst)) / FS
        )
        rx = sig + _noise(rng, len(sig), 0)
        hits = pp.detect_id_coherent(rx, FS, LAP, [0.5 - 0.5])
        assert all(abs(h.sample - 8000) < 40 for h in hits)
        found += bool(hits)
    assert found >= 9


def test_old_power_floor_cut_weak_replies():
    # The previous default (4.0) blanks a 0 dB reply; the new default keeps it.
    rng = np.random.default_rng(8)
    sig = _reply(20_000, 8000, 0.0, cfo_hz=0)
    rx = sig + _noise(rng, len(sig), 0)
    assert pp.detect_id_coherent(rx, FS, LAP, [0.0], power_floor=4.0) == []
    assert pp.detect_id_coherent(rx, FS, LAP, [0.0])


def test_fast_detector_at_10db_offset_channel():
    rng = np.random.default_rng(13)
    sig = _reply(30_000, 12_000, -3.5)
    rx = sig + _noise(rng, len(sig), 10)
    hits = pp.detect_id(rx, FS, LAP, [-3.5, 2.5])
    assert [h.channel_offset_mhz for h in hits] == [-3.5]
    assert abs(hits[0].sample - 12_000) < 3 * FS // 1_000_000


def test_noise_and_wrong_lap_give_nothing():
    rng = np.random.default_rng(3)
    noise = _noise(rng, 200_000, 0)
    assert pp.detect_id(noise, FS, LAP, [-7.5, -0.5, 0.5, 7.5]) == []
    pad = np.zeros(20_000, np.complex64)
    other = np.r_[pad, pp.gfsk(pp.id_packet_bits(LAP ^ 0x000100), FS), pad]
    other = other + _noise(rng, len(other), 10)
    assert pp.detect_id(other, FS, LAP, [0]) == []
    # The coherent detector is built for sensitivity: at +10 dB a wrong LAP
    # can pass its 0.5 threshold (about 0.58 worst case, old and new code
    # alike), so a reply is accepted only on f'(X) at +625 us (``replies``).
    # It must still rank the right LAP clearly above a wrong one.
    right = np.r_[pad, pp.gfsk(pp.id_packet_bits(LAP), FS), pad]
    right = right + _noise(rng, len(right), 10)

    def best(rx):
        hits = pp.detect_id_coherent(rx, FS, LAP, [0], threshold=0.0)
        return max((h.score for h in hits), default=0.0)

    assert best(right) > best(other) + 0.2


def test_cli_plan_and_detect_round_trip(tmp_path, capsys):
    rng = np.random.default_rng(17)
    plan = pp.page_plan(UAP, LAP)
    idx = next(i for i, w in enumerate(plan) if w.tx_center_mhz == w.rx_center_mhz)
    w = plan[idx]
    addr = ["--uap", f"{UAP:02x}", "--lap", f"{LAP:06x}"]
    out = tmp_path / "w.cf32"
    assert pp.main(["tx", *addr, "--window", str(idx), "--repeats", "4", str(out)]) == 0
    train = pp.tx_buffer(LAP, w, FS, 1)
    tx = np.fromfile(out, dtype=np.complex64)
    assert len(tx) == 4 * len(train)
    at, off, x = pp.expected_replies(w, FS, 4)[len(w.xs) + 1]
    rx = 300 * tx + _reply(len(tx), at, off) + _noise(rng, len(tx), 6)
    cap = tmp_path / "rx.cf32"
    rx.astype(np.complex64).tofile(cap)
    capsys.readouterr()
    assert pp.main(["detect", *addr, "--window", str(idx), str(cap)]) == 0
    text = capsys.readouterr().out
    assert f"X={x}" in text and "REPLY" in text
    assert f"{LAP:06x}" not in text.lower()


# ---------------------------------------------------------------- review fixes


@pytest.mark.parametrize("pair_index", [0, 1])
def test_align_resolves_the_hop_pair_phase(pair_index):
    # The burst envelope repeats every 1250 us inside a train; the complex
    # step must still pick the true lag (160 us vs 1410 us for window 0).
    w = pp.page_plan(UAP, LAP)[0]
    assert len(w.xs) >= 4
    train = pp.tx_buffer(LAP, w, FS, 1)
    lag = (160 + 1250 * pair_index) * 20
    rx = np.tile(np.roll(train, lag), 4) * 100 + _noise(np.random.default_rng(1), 4 * len(train), 0)
    assert abs(pp.align_tx(rx, train, FS) - lag) <= 20


def test_align_with_separate_tx_and_rx_los():
    w = next(w for w in pp.page_plan(UAP, LAP) if w.tx_center_mhz != w.rx_center_mhz)
    train = pp.tx_buffer(LAP, w, FS, 1)
    shift = w.tx_center_mhz - w.rx_center_mhz
    lag = 1250 * 20 + 777
    leak = np.tile(np.roll(train, lag), 4)
    n = np.arange(len(leak))
    leak = leak * np.exp(2j * np.pi * shift * 1e6 * n / FS)  # TX seen from the RX LO
    rx = 100 * leak + _noise(np.random.default_rng(2), len(leak), 0)
    found = pp.align_tx(rx, train, FS, lo_shift_mhz=shift)
    assert found is not None and abs(found - lag) <= 20


def test_tx_mask_covers_every_burst_at_20msps():
    w = _shared_lo_window()
    train = pp.tx_buffer(LAP, w, FS, 1)
    on = np.abs(train) > 0
    mask = pp.tx_mask(len(train), train, 0, FS)
    assert mask[on].all()  # was ~19 % with the int8 dilation
    g = 10 * 20
    for a, b in pp._bursts(on):
        assert mask[max(0, a - g) : b + g].all()
    for at, _, _ in pp.expected_replies(w, FS, 1):
        if at + 1360 <= len(mask):
            assert not mask[at : at + 1360].any()
    # chunked masks agree with the whole-capture mask
    whole = pp.tx_mask(3 * len(train), train, 123, FS)
    parts = np.concatenate(
        [pp.tx_mask(1000, train, 123, FS, start=s) for s in range(0, 3 * len(train), 1000)]
    )[: len(whole)]
    assert (whole == parts).all()


def test_chunked_detection_matches_whole_capture():
    rng = np.random.default_rng(31)
    n = 60_000
    sig = _reply(n, 19_950, 1.5) + _reply(n, 40_000, -2.5)  # first one straddles 20_000
    rx = sig + _noise(rng, n, 3)
    whole = pp.detect_id_coherent(rx, FS, LAP, [1.5, -2.5])
    chunked = pp.detect_capture(rx, FS, LAP, [1.5, -2.5], chunk_s=0.001)
    assert [(h.sample, h.channel_offset_mhz) for h in chunked] == [
        (h.sample, h.channel_offset_mhz) for h in whole
    ]
    assert len(chunked) == 2


def test_replies_match_modulo_the_train_period():
    w = _shared_lo_window()
    period = len(pp.tx_buffer(LAP, w, FS, 1))
    expected = pp.expected_replies(w, FS, 1, 500)
    s, off, x = expected[1]
    hit = pp.Hit(s + 1000 * period + 3, off, 0.9)
    assert pp.replies([hit], expected, FS, period=period) == [(hit, x)]
    assert pp.replies([hit], expected, FS) == []
