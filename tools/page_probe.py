"""BR/EDR page-probe toolkit for the 5 GHz (UBO) page scan of AirPods Pro 3.

Status of the pieces (see docs/ubo-page.md):

* access code: the BT Core 6.3.3.1 construction. It is checked against the
  9B47 ACIB generator (Pro 3 0xe0f64, Durant 0xe0b90) by emulation in the
  tests (verified binary-level evidence).
* channels [binary]: 9B47 ACIB loads the Classic 79-channel hop engine's
  even/odd register banks (0x7ed20) with ``(band << 7) | (min_ch + ch_79)``
  after clamping the span to 79 channels (0x5c4c8). The ROM band table
  (0x0f52e8) gives UNII-1 base 5150 MHz; min_ch = 7 (US countryCodes) gives
  ``5157 + ch_79`` MHz, so 5236-5245 MHz is never used.
* hop kernel: the Core Vol 2 Part B 2.6 kernel (cross-checked against
  libbtbb). The scanner listens on f(k) (Y1 = 0, Y2 = 0) and sends its page
  response ID one slot later on f'(k) (Y1 = 1, Y2 = 32). Both follow from
  the buds' UAP/LAP and the scan phase X = CLKN16-12.
* GFSK modulator, ID packet, page train and detectors: Core-spec models.
  At 5 GHz the modulation is supported by firmware (0xFF7B forces DM1 and
  runs the Classic page state machine) but has not been observed on air.

Nothing here touches a radio. ``tx`` writes IQ that a TX-capable SDR must
only radiate inside a shielded enclosure at minimum power, or under an
experimental licence. A detector miss is never evidence that ULLA or 5 GHz
paging is unsupported.

Keep the UAP/LAP local: they are part of the earbuds' Bluetooth address, and
the channel plan printed from them leaks address bits too. Report only
whether a reply was seen, its timing and score.
"""

import argparse
import hashlib
import itertools
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

PN = 0x83848D96BBCC54FC
BCH_G = 0o260534236651  # g(D) of the (64,30) expurgated BCH code, degree 34
GIAC = 0x9E8B33
SYMBOL_RATE = 1_000_000
SLOT_US = 625
HALF_SLOT_US = 312.5
PAGE_SCAN_INTERVAL_SLOTS = 0x800  # 1.28 s; rkof 0x5d926 -> vendor 0xFF7E
PAGE_SCAN_WINDOW_SLOTS = 0x12  # 11.25 ms
TRAIN_LENGTH = 16  # IDs per page train
HOP_CHANNELS = 79
SCAN_PHASES = 32  # X = CLKN16-12 steps once per 1.28 s
WORK_RATE = 2_000_000  # detectors run at 2 MS/s after the low-pass filter

# band name: (band id, channel-0 base in MHz from ACIB 0x0f52e8, min_ch).
# min_ch is a runtime value (UBO_Set_Band_Edges / countryCodes); None means
# not resolved, and the caller must pass --min-ch.
BANDS = {
    "ism": (0, 2401, 1),  # 2402 + ch_79: the ordinary BR/EDR set
    "unii1": (1, 5150, 7),  # US: 5157 + ch_79 (5157-5235 MHz)
    "unii3": (2, 5735, None),  # base from ROM; US min_ch not resolved
}

ACIB_GENERATORS = {
    # sha256 of acib.bin: (generator entry, label)
    "c40f76a92fb0afbdeb2a77a6526e7a087ccf8b548535df73f18799a603558047": (
        0xE0F64,
        "AirPods Pro 3 / Max 2 9B47 ACIB",
    ),
}
DURANT_PN_LO_LITERAL = 0xBBCC54FC


def _parity(info30):
    """Remainder of info30(D) * D^34 mod g(D)."""
    reg = info30 << 34
    for bit in range(63, 33, -1):
        if reg >> bit & 1:
            reg ^= BCH_G << (bit - 34)
    return reg


def sync_word(lap):
    """64-bit sync word, bit i = i-th bit on air (s0 first)."""
    if not 0 <= lap < 1 << 24:
        raise ValueError("LAP must be 24 bits")
    barker = 0b101100 if not lap >> 23 & 1 else 0b010011  # a24..a29 = 001101 / 110010
    info = lap | barker << 24  # a0..a29
    x = info ^ (PN >> 34)
    codeword = x << 34 | _parity(x)
    return codeword ^ PN


def preamble_bits(sync):
    """Four-bit preamble chosen by the first sync bit (1010 or 0101 on air)."""
    return [1, 0, 1, 0] if sync & 1 else [0, 1, 0, 1]


def id_packet_bits(lap):
    """68-bit ID packet: preamble + sync word, in transmission order."""
    sync = sync_word(lap)
    return preamble_bits(sync) + [sync >> i & 1 for i in range(64)]


class FirmwareGenerator:
    """The ACIB access-code generator run under Unicorn (one emulator per image).

    The generator writes the low (parity) and high words separately. The
    halves are combined the same way ``sync_word`` numbers its bits.
    """

    RAM, STOP = 0x20000000, 0x28000000

    def __init__(self, acib, entry=None):
        from unicorn import UC_ARCH_ARM, UC_MODE_THUMB, Uc

        self.entry = find_generator(acib) if entry is None else entry
        self.uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB)
        self.uc.mem_map(0, (len(acib) + 0xFFFF) & ~0xFFFF)
        self.uc.mem_write(0, acib)
        self.uc.mem_map(self.RAM, 0x1000)
        self.uc.mem_map(self.STOP, 0x1000)

    def __call__(self, lap):
        from unicorn.arm_const import (
            UC_ARM_REG_LR,
            UC_ARM_REG_PC,
            UC_ARM_REG_R0,
            UC_ARM_REG_R1,
            UC_ARM_REG_R2,
            UC_ARM_REG_SP,
        )

        ram, stop = self.RAM, self.STOP
        for reg, val in (
            (UC_ARM_REG_R0, lap),
            (UC_ARM_REG_R1, ram + 0x10),
            (UC_ARM_REG_R2, ram + 0x14),
            (UC_ARM_REG_SP, ram + 0xF00),
            (UC_ARM_REG_LR, stop | 1),
        ):
            self.uc.reg_write(reg, val)
        self.uc.emu_start(self.entry | 1, stop, count=10_000)
        if self.uc.reg_read(UC_ARM_REG_PC) != stop:
            raise RuntimeError("generator did not return")
        lo, hi = struct.unpack("<II", self.uc.mem_read(ram + 0x10, 8))
        return hi << 32 | lo


def firmware_sync_word(acib, lap, entry=None):
    """One-shot convenience wrapper around ``FirmwareGenerator``."""
    return FirmwareGenerator(acib, entry)(lap)


def find_generator(acib):
    """Locate the generator: known hash first, else by its literal pool."""
    known = ACIB_GENERATORS.get(hashlib.sha256(acib).hexdigest())
    if known:
        return known[0]
    pool = acib.find(struct.pack("<II", DURANT_PN_LO_LITERAL, 0x85713DA9))
    if pool < 0:
        raise ValueError("no access-code generator literal pool found")
    # Same code layout as the Pro 3 copy: entry = pool - 0x90.
    return pool - (0xE0FF4 - 0xE0F64)


# ---------------------------------------------------------------- hop kernel

_PERM_A = (0, 2, 1, 3, 0, 1, 0, 3, 1, 0, 2, 1, 0, 1)
_PERM_B = (1, 3, 2, 4, 4, 3, 2, 4, 4, 3, 4, 3, 3, 2)


def perm5(z, p_high, p_low):
    """Core 2.6.2 PERM5: 14 butterflies, control bit P13 first, P0 last."""
    p = p_low & 0x1FF | (p_high & 0x1F) << 9
    bits = [z >> i & 1 for i in range(5)]
    for i in range(13, -1, -1):
        if p >> i & 1:
            a, b = _PERM_A[i], _PERM_B[i]
            bits[a], bits[b] = bits[b], bits[a]
    return sum(bit << i for i, bit in enumerate(bits))


def hop_address(uap, lap):
    """A27..A0 of the kernel: UAP3..0 above the 24-bit LAP."""
    if not 0 <= uap < 256 or not 0 <= lap < 1 << 24:
        raise ValueError("UAP is 8 bits, LAP 24 bits")
    return (uap & 0xF) << 24 | lap


def hop_kernel(x, y1, y2, address, f=0):
    """Core 2.6 79-hop kernel with the page-state inputs (no clock in A-D).

    Returns the Core channel index ch_79 (0..78), i.e. after the register
    bank that lists even channels first, then odd ones.
    """
    a = address >> 23 & 0x1F
    b = address >> 19 & 0x0F
    c = sum((address >> (2 * i) & 1) << i for i in range(5))  # A8,6,4,2,0
    d = address >> 10 & 0x1FF
    e = sum((address >> (2 * i + 1) & 1) << i for i in range(7))  # A13,11,..,1
    z = ((x + a) % 32) ^ b
    k = (perm5(z, c ^ (0x1F if y1 else 0), d) + e + f + y2) % HOP_CHANNELS
    return 2 * k if k < 40 else 2 * k - HOP_CHANNELS


def page_scan_channel(x, uap, lap):
    """f(k): where the scanner listens in scan phase X (Y1 = 0, Y2 = 0)."""
    return hop_kernel(x, 0, 0, hop_address(uap, lap))


def page_response_channel(x, uap, lap):
    """f'(k): the scanner's response ID, 625 us later (Y1 = 1, Y2 = 32)."""
    return hop_kernel(x, 1, 32, hop_address(uap, lap))


def band_min_ch(band, min_ch=None):
    _, _, default = BANDS[band]
    value = default if min_ch is None else min_ch
    if value is None:
        raise ValueError(f"{band}: min_ch is not resolved; pass it explicitly")
    return value


def ubo_mhz(band, ch79, min_ch=None):
    """RF centre of a Core channel index on the UBO raster (ACIB 0x7ed20)."""
    if not 0 <= ch79 < HOP_CHANNELS:
        raise ValueError("ch_79 outside 0..78")
    _, base, _ = BANDS[band]
    return base + band_min_ch(band, min_ch) + ch79


def page_pairs(uap, lap, band="unii1", min_ch=None):
    """[(X, f_MHz, f'_MHz)] for the 32 scan phases."""
    return [
        (
            x,
            ubo_mhz(band, page_scan_channel(x, uap, lap), min_ch),
            ubo_mhz(band, page_response_channel(x, uap, lap), min_ch),
        )
        for x in range(SCAN_PHASES)
    ]


# ---------------------------------------------------------------- waveform


def gaussian_taps(sps, bt=0.5, span=3):
    import numpy as np

    t = np.arange(-span * sps, span * sps + 1) / sps
    sigma = np.sqrt(np.log(2)) / (2 * np.pi * bt)
    taps = np.exp(-(t**2) / (2 * sigma**2))
    return taps / taps.sum()


def gfsk(bits, sample_rate, h=0.32, bt=0.5):
    """Complex baseband GFSK, 1 Msym/s; bit 1 = positive deviation."""
    import numpy as np

    sps, rem = divmod(sample_rate, SYMBOL_RATE)
    if rem or sps < 2:
        raise ValueError("sample rate must be an integer multiple of 1 MHz, >= 2x")
    nrz = np.repeat(2 * np.asarray(bits, dtype=float) - 1, sps)
    freq = np.convolve(nrz, gaussian_taps(sps, bt), mode="same")
    phase = np.pi * h * np.cumsum(freq) / sps
    return np.exp(1j * phase).astype(np.complex64)


# ---------------------------------------------------------------- probe plan


@dataclass(frozen=True)
class Window:
    """One SDR tuning: TX LO near f(X), RX LO near f'(X), for a set of phases X.

    AD936x boards have separate TX and RX LOs; f and f' of one phase are
    usually more than 16 MHz apart, so one shared LO rarely holds both.
    """

    tx_center_mhz: float  # half a MHz off every channel centre
    rx_center_mhz: float
    xs: tuple  # scan phases X paged in this window
    page_mhz: tuple  # f(X), where our IDs go
    reply_mhz: tuple  # f'(X), where a reply comes back
    dwell_s: float

    def page_offsets(self):
        return tuple(f - self.tx_center_mhz for f in self.page_mhz)

    def reply_offsets(self):
        return tuple(f - self.rx_center_mhz for f in self.reply_mhz)


def page_plan(
    uap,
    lap,
    band="unii1",
    sdr_bandwidth_mhz=20,
    guard_mhz=2,
    min_ch=None,
    lo_offset_mhz=0.5,
):
    """Cover the 32 scan phases with (TX LO, RX LO) windows.

    Greedy set cover: each window holds the phases whose f(X) fits the TX
    span and whose f'(X) fits the RX span. LOs sit on the half-MHz grid, so
    no channel lands on 0 Hz where AD936x LO leakage sits. A shared LO is
    preferred when it covers as many phases. Each window holds at most
    ``TRAIN_LENGTH`` phases so one train (<= 10 ms) fits the 11.25 ms scan
    window. The scanner's X advances once per 1.28 s, so holding a window
    for all 32 phases (about 41 s) guarantees the scanner passes one of its
    X values; a shorter hold gives a proportional chance.
    """
    pairs = page_pairs(uap, lap, band, min_ch)
    half = sdr_bandwidth_mhz / 2 - guard_mhz
    by_x = {x: (f, g) for x, f, g in pairs}

    def centres(freqs):
        lo, hi = min(freqs), max(freqs)
        return [lo - half + lo_offset_mhz + i for i in range(int(hi - lo + 2 * half))]

    def covered(c, which):
        return {x for x, fg in by_x.items() if abs(fg[which] - c) <= half}

    tx_sets = {c: covered(c, 0) for c in centres([f for _, f, _ in pairs])}
    rx_sets = {c: covered(c, 1) for c in centres([g for _, _, g in pairs])}
    dwell = SCAN_PHASES * PAGE_SCAN_INTERVAL_SLOTS * SLOT_US / 1e6
    left = set(by_x)
    plan = []
    while left:
        best = max(
            ((t, r) for t in tx_sets for r in rx_sets),
            key=lambda tr: (
                min(len(tx_sets[tr[0]] & rx_sets[tr[1]] & left), TRAIN_LENGTH),
                tr[0] == tr[1],
                -abs(tr[0] - tr[1]),
            ),
        )
        xs = sorted(tx_sets[best[0]] & rx_sets[best[1]] & left)
        if not xs:
            raise ValueError("no window holds the remaining phases")
        chunk = tuple(xs[:TRAIN_LENGTH])
        plan.append(
            Window(
                best[0],
                best[1],
                chunk,
                tuple(by_x[x][0] for x in chunk),
                tuple(by_x[x][1] for x in chunk),
                dwell,
            )
        )
        left -= set(chunk)
    return plan


def train_schedule(window):
    """Page train: two IDs per TX slot (0 and 312.5 us), then an RX slot.

    Returns [(time_us, X, f_MHz, f'_MHz)] for one train. A scanner in phase
    X that hears the ID at t answers at t + 625 us on f'(X).
    """
    sched = []
    for k, (x, f, g) in enumerate(zip(window.xs, window.page_mhz, window.reply_mhz, strict=True)):
        pair, second = divmod(k, 2)
        sched.append((pair * 2 * SLOT_US + second * HALF_SLOT_US, x, f, g))
    return sched


def train_period_us(window):
    return ((len(window.xs) + 1) // 2) * 2 * SLOT_US


def tx_buffer(lap, window, sample_rate, repeats=1, h=0.32):
    """IQ for ``repeats`` page trains, each ID digitally offset to its f(X)."""
    import numpy as np

    burst = gfsk(id_packet_bits(lap), sample_rate, h=h)
    period = round(train_period_us(window) * 1e-6 * sample_rate)
    out = np.zeros(period * repeats, dtype=np.complex64)
    n = np.arange(len(burst))
    for r in range(repeats):
        for t_us, _, f, _ in train_schedule(window):
            start = r * period + round(t_us * 1e-6 * sample_rate)
            offset_hz = (f - window.tx_center_mhz) * 1e6
            out[start : start + len(burst)] += burst * np.exp(
                2j * np.pi * offset_hz * (start + n) / sample_rate
            ).astype(np.complex64)
    return out


def expected_replies(window, sample_rate, repeats=1, lag=0):
    """[(sample, f'_offset_MHz, X)] where a reply to each of our IDs would start."""
    period = round(train_period_us(window) * 1e-6 * sample_rate)
    out = []
    for r in range(repeats):
        for t_us, x, _, g in train_schedule(window):
            s = lag + r * period + round((t_us + SLOT_US) * 1e-6 * sample_rate)
            out.append((s, g - window.rx_center_mhz, x))
    return out


# ---------------------------------------------------------------- full duplex


def _envelope(iq, block):
    import numpy as np

    n = len(iq) // block * block
    return (np.abs(iq[:n]) ** 2).reshape(-1, block).mean(axis=1)


def _bursts(on):
    """[(start, stop)] of the True runs in a boolean array."""
    import numpy as np

    edges = np.flatnonzero(np.diff(np.r_[0, on.astype(np.int8), 0]))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist(), strict=True))


def align_tx(rx, tx_period, sample_rate, min_contrast_db=6, lo_shift_mhz=0.0, max_periods=64):
    """Lag (samples, modulo the train period) of our own TX leaking into RX.

    Step 1 folds the RX power envelope onto one train period and circularly
    correlates it with the TX envelope (1 us resolution). Returns None when
    the folded envelope at that lag is not ``min_contrast_db`` above the
    rest, i.e. our TX is not visible in the RX band.

    Step 2: the burst pattern repeats every TX/RX slot pair (1250 us) inside
    a train, so the envelope only fixes the lag modulo one pair. Each pair
    phase is scored by correlating the complex train burst by burst
    (noncoherently across bursts); the IDs sit on different hop frequencies,
    so only the true phase lines up. ``lo_shift_mhz`` is TX LO minus RX LO.
    Only the first ``max_periods`` train periods are read.
    """
    import numpy as np

    period = len(tx_period)
    rx = np.asarray(rx[: period * max_periods])
    block = max(1, sample_rate // 1_000_000)
    if period % block:
        raise ValueError("train period must be a whole number of microseconds")
    p_tx = _envelope(tx_period, block)
    p_rx = _envelope(rx, block)
    m = len(p_tx)
    whole = len(p_rx) // m * m
    if whole == 0:
        raise ValueError("capture shorter than one train period")
    folded = p_rx[:whole].reshape(-1, m).sum(axis=0)
    corr = np.fft.ifft(np.fft.fft(folded - folded.mean()) * np.conj(np.fft.fft(p_tx - p_tx.mean())))
    shift = int(np.argmax(corr.real))
    on = np.roll(p_tx > 0, shift)
    if on.all() or not on.any():
        return None
    contrast = folded[on].mean() / max(folded[~on].mean(), 1e-30)
    if 10 * np.log10(max(contrast, 1e-30)) < min_contrast_db:
        return None

    coarse = shift * block
    pair = round(2 * SLOT_US * 1e-6 * sample_rate)
    n = np.arange(period)
    ref = tx_period * np.exp(2j * np.pi * lo_shift_mhz * 1e6 * n / sample_rate)
    bursts = _bursts(np.abs(tx_period) > 0)
    best, best_score = coarse, -1.0
    for cand in range(coarse % pair, period, pair):
        score = 0.0
        for r in range(4):
            start = cand + r * period
            if start + period > len(rx):
                break
            seg = rx[start : start + period]
            score += sum(abs(np.vdot(ref[a:b], seg[a:b])) for a, b in bursts)
        if score > best_score:
            best, best_score = cand, score
    return best


def tx_mask(length, tx_period, lag, sample_rate, guard_us=10, start=0):
    """True where our own TX (tiled from ``lag``) is on, widened by ``guard_us``.

    Covers capture samples ``start .. start + length``, so a long capture can
    be blanked chunk by chunk.
    """
    import numpy as np

    on = np.abs(tx_period) > 0
    period = len(on)
    g = round(guard_us * 1e-6 * sample_rate)
    idx = (np.arange(start - g, start + length + g) - lag) % period
    mask = on[idx].astype(np.int32)
    if g:
        mask = np.convolve(mask, np.ones(2 * g + 1, np.int32), "same")
    return mask[g : g + length] > 0


# ---------------------------------------------------------------- detection


@dataclass(frozen=True)
class Hit:
    sample: int  # at the capture's sample rate
    channel_offset_mhz: float
    score: float


def _decimation(sample_rate):
    dec, rem = divmod(sample_rate, WORK_RATE)
    return dec if not rem and dec >= 1 else 1


def _baseband(iq, sample_rate, off_mhz, dec):
    """Mix ``off_mhz`` to 0 Hz, low-pass to 0.8 MHz, decimate to 2 MS/s."""
    import numpy as np
    from scipy.signal import fftconvolve, firwin

    n = np.arange(len(iq))
    lp = firwin(129, 0.8e6, fs=sample_rate)
    bb = fftconvolve(iq * np.exp(-2j * np.pi * off_mhz * 1e6 * n / sample_rate), lp, "same")
    return bb[::dec]


def _quiet(power, power_floor):
    """Windows whose energy is below ``power_floor`` x the median of live windows.

    Blanked (zeroed) stretches are excluded from the median, and nothing is
    scaled against the capture maximum, so own-TX leakage cannot hide a reply.
    """
    import numpy as np

    live = power[power > 0]
    ref = np.median(live) if len(live) else 0.0
    return power <= power_floor * ref


def detect_id(
    iq,
    sample_rate,
    lap,
    offsets_mhz,
    threshold=0.6,
    h=0.32,
    power_floor=1.25,
    blank=None,
):
    """Find ID packets for ``lap`` at the given offsets (MHz) from the LO.

    FM-discriminator search (needs about +9 dB in 1 MHz). Mixes each offset
    to baseband, low-pass filters, decimates to 2 MS/s, and takes the
    Pearson correlation of the instantaneous frequency with the ideal ID
    frequency track. ``blank`` is a boolean mask of samples to zero first
    (own TX in a full-duplex capture).
    """
    import numpy as np
    from scipy.signal import fftconvolve

    dec = _decimation(sample_rate)
    work = sample_rate // dec
    if blank is not None:
        iq = np.where(blank, 0, iq)
    ref_iq = gfsk(id_packet_bits(lap), work, h=h)
    ref = np.angle(ref_iq[1:] * np.conj(ref_iq[:-1]))
    ref = ref - ref.mean()
    ref /= np.linalg.norm(ref)
    m = len(ref)
    ones = np.ones(m)
    hits = []
    for off in offsets_mhz:
        bb = _baseband(iq, sample_rate, off, dec)
        f = np.angle(bb[1:] * np.conj(bb[:-1]))
        s1 = np.convolve(f, ones, mode="valid")
        s2 = np.convolve(f * f, ones, mode="valid")
        var = np.maximum(s2 - s1 * s1 / m, 1e-12)
        corr = fftconvolve(f, ref[::-1], mode="valid")
        score = corr / np.sqrt(var)
        power = np.convolve(np.abs(bb[1:]) ** 2, ones, mode="valid")
        score[_quiet(power, power_floor)] = 0
        hits += _peaks(score, threshold, m, off, dec)
    return sorted(hits, key=lambda x: x.sample)


def detect_id_coherent(
    iq,
    sample_rate,
    lap,
    offsets_mhz,
    threshold=0.5,
    h=0.32,
    segments=4,
    cfo_hz=(-150e3, 150e3, 20e3),
    power_floor=1.25,
    blank=None,
):
    """More sensitive ID search: segment-coherent correlation over a CFO grid.

    Works at 2 MS/s after the low-pass filter. The 68 us reference is cut
    into ``segments`` pieces, each correlated coherently; magnitudes are
    summed, so residual carrier offset only has to be within about
    +-10 kHz of a grid point. The score is 1 for a clean matching ID.
    """
    import numpy as np
    from scipy.signal import fftconvolve

    dec = _decimation(sample_rate)
    work = sample_rate // dec
    if blank is not None:
        iq = np.where(blank, 0, iq)
    ref = gfsk(id_packet_bits(lap), work, h=h)
    m = len(ref)
    cuts = np.linspace(0, m, segments + 1).astype(int)
    lo, hi, step = cfo_hz
    grid = np.arange(lo, hi + step / 2, step)
    hits = []
    for off in offsets_mhz:
        bb = _baseband(iq, sample_rate, off, dec)
        power = np.convolve(np.abs(bb) ** 2, np.ones(m), mode="valid")
        valid = len(power)
        best = np.zeros(valid)
        for cfo in grid:
            r = ref * np.exp(2j * np.pi * cfo * np.arange(m) / work)
            acc = np.zeros(valid)
            for a, b in itertools.pairwise(cuts):
                seg = np.conj(r[a:b][::-1])
                c = fftconvolve(bb, seg, mode="valid")[a : a + valid]
                acc += np.abs(c)
            best = np.maximum(best, acc)
        score = best / np.sqrt(m * np.maximum(power, 1e-30))
        score[_quiet(power, power_floor)] = 0
        hits += _peaks(score, threshold, m, off, dec)
    return sorted(hits, key=lambda x: x.sample)


def _peaks(score, threshold, spacing, off, dec=1):
    """Local maxima above threshold, at least ``spacing`` samples apart."""
    import numpy as np

    out = []
    for i in np.flatnonzero(score > threshold):
        s = int(i) * dec
        if out and s - out[-1].sample < spacing * dec:
            if score[i] > out[-1].score:
                out[-1] = Hit(s, off, float(score[i]))
            continue
        out.append(Hit(s, off, float(score[i])))
    return out


def replies(hits, expected, sample_rate, tolerance_us=12, period=None):
    """Hits on f'(X) about 625 us after one of our IDs on f(X).

    ``expected`` is ``expected_replies(...)`` output: (sample, offset, X).
    With ``period`` (samples), ``expected`` need only cover one train and
    hits are matched modulo the train period. Returns [(hit, X)].
    """
    tol = tolerance_us * 1e-6 * sample_rate
    out = []
    for hit in hits:
        for s, off, x in expected:
            d = hit.sample - s
            if period:
                d = (d + period // 2) % period - period // 2
            if abs(hit.channel_offset_mhz - off) < 0.25 and abs(d) <= tol:
                out.append((hit, x))
                break
    return out


def detect_capture(
    iq, sample_rate, lap, offsets_mhz, search=None, chunk_s=0.1, blank_fn=None, **kw
):
    """Run a detector over a long capture (e.g. a ``numpy.memmap``) in chunks.

    A 41 s window at 20 MS/s is 819 M samples; mixing it in one piece needs
    tens of GiB. Each chunk is ``chunk_s`` long plus a 200 us margin on both
    sides (more than one ID, the filter and the guard), and only hits that
    start inside the chunk's own span are kept. ``blank_fn(start, length)``
    returns the blanking mask for a chunk.
    """
    import numpy as np

    search = search or detect_id_coherent
    n = len(iq)
    step = max(1, round(chunk_s * sample_rate))
    margin = round(200e-6 * sample_rate)
    hits = []
    for start in range(0, n, step):
        lo = max(0, start - margin)
        hi = min(n, start + step + margin)
        chunk = np.asarray(iq[lo:hi])
        if blank_fn is not None:
            kw["blank"] = blank_fn(lo, len(chunk))
        for h in search(chunk, sample_rate, lap, offsets_mhz, **kw):
            g = h.sample + lo
            if start <= g < start + step:
                hits.append(Hit(g, h.channel_offset_mhz, h.score))
    return sorted(hits, key=lambda x: x.sample)


# ---------------------------------------------------------------- CLI


def _lap(text):
    value = int(text, 16)
    if not 0 <= value < 1 << 24:
        raise argparse.ArgumentTypeError("LAP is 6 hex digits")
    return value


def _uap(text):
    value = int(text, 16)
    if not 0 <= value < 256:
        raise argparse.ArgumentTypeError("UAP is 2 hex digits")
    return value


def _address_args(p):
    p.add_argument("--uap", type=_uap, required=True, help="2 hex digits; keep private")
    p.add_argument("--lap", type=_lap, required=True, help="6 hex digits; keep private")
    p.add_argument("--band", choices=sorted(BANDS), default="unii1")
    p.add_argument("--min-ch", type=int, help="override the band's min_ch")
    p.add_argument("--sdr-bandwidth", type=float, default=20)


def _plan(args):
    return page_plan(args.uap, args.lap, args.band, args.sdr_bandwidth, min_ch=args.min_ch)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("verify", help="compare spec sync word with ACIB emulation")
    v.add_argument("acib", type=Path, nargs="+")
    p = sub.add_parser("plan", help="print the f/f' window plan (do not publish it)")
    _address_args(p)
    t = sub.add_parser("tx", help="write one window's page-train IQ (cf32)")
    _address_args(t)
    t.add_argument("--window", type=int, default=0)
    t.add_argument("--rate", type=int, default=20_000_000)
    t.add_argument("--repeats", type=int, default=256)
    t.add_argument("out", type=Path)
    d = sub.add_parser("detect", help="search a cf32 capture for replies on f'(X)")
    _address_args(d)
    d.add_argument("--window", type=int, default=0)
    d.add_argument("--rate", type=int, default=20_000_000)
    d.add_argument(
        "--power-floor",
        type=float,
        default=1.25,
        help="skip windows below this x median power (0 disables; 4.0 needs ~+7 dB)",
    )
    d.add_argument(
        "--no-blank",
        action="store_true",
        help="do not blank our own TX (only for RX-only captures)",
    )
    d.add_argument(
        "--lag-us",
        type=float,
        help="start of our first train in the capture, if TX is not visible in RX",
    )
    d.add_argument("--threshold", type=float)
    d.add_argument("--fast", action="store_true", help="FM-discriminator search (needs ~+9 dB)")
    d.add_argument("capture", type=Path)
    args = ap.parse_args(argv)

    if args.cmd == "verify":
        laps = [GIAC, 0x9E8B00, 0, 0xFFFFFF, 0x123456, 0x800000, 0x7FFFFF]
        ok = True
        for path in args.acib:
            gen = FirmwareGenerator(path.read_bytes())
            bad = [hex(lap) for lap in laps if gen(lap) != sync_word(lap)]
            ok &= not bad
            print(f"{path.name}: generator {gen.entry:#x}: {'match' if not bad else bad}")
        return 0 if ok else 1
    if args.cmd == "plan":
        for i, w in enumerate(_plan(args)):
            print(
                f"window {i}: TX LO {w.tx_center_mhz:.1f} MHz, RX LO "
                f"{w.rx_center_mhz:.1f} MHz, {len(w.xs)} phases, hold {w.dwell_s:.0f} s"
            )
            for x, f, g in zip(w.xs, w.page_mhz, w.reply_mhz, strict=True):
                print(f"  X={x:2d}  page f={f} MHz  reply f'={g} MHz")
        print("RX: manual gain (no slow_attack AGC); TX at minimum power, shielded.")
        return 0
    if args.cmd == "tx":
        import numpy as np

        w = _plan(args)[args.window]
        buf = tx_buffer(args.lap, w, args.rate, args.repeats)
        buf.astype(np.complex64).tofile(args.out)
        print(
            f"wrote {len(buf)} samples; TX LO {w.tx_center_mhz:.1f} MHz, "
            f"RX LO {w.rx_center_mhz:.1f} MHz"
        )
        print("Radiate only in a shielded enclosure at minimum power.")
        return 0
    if args.cmd == "detect":
        import numpy as np

        w = _plan(args)[args.window]
        iq = np.memmap(args.capture, dtype=np.complex64, mode="r")
        period = tx_buffer(args.lap, w, args.rate, 1)
        if args.lag_us is not None:
            lag = round(args.lag_us * 1e-6 * args.rate)
        else:
            shift = w.tx_center_mhz - w.rx_center_mhz
            lag = align_tx(iq, period, args.rate, lo_shift_mhz=shift)
        blank_fn = None
        if lag is not None and not args.no_blank:

            def blank_fn(start, length):
                return tx_mask(length, period, lag, args.rate, start=start)

        search = detect_id if args.fast else detect_id_coherent
        kw = {"power_floor": args.power_floor}
        if args.threshold is not None:
            kw["threshold"] = args.threshold
        offsets = sorted(set(w.reply_offsets()))
        hits = detect_capture(iq, args.rate, args.lap, offsets, search, blank_fn=blank_fn, **kw)
        if lag is None:
            print("own TX not visible in RX and no --lag-us: hits on f' only, no timing check")
            for hit in hits:
                print(f"ID on f' {hit.sample / args.rate * 1e3:10.3f} ms  score {hit.score:.2f}")
            return 0
        expected = expected_replies(w, args.rate, 1, lag)
        found = replies(hits, expected, args.rate, period=len(period))
        print(f"own-TX lag {lag / args.rate * 1e6:.0f} us; {len(hits)} ID hits on f'")
        for hit, x in found:
            print(f"REPLY {hit.sample / args.rate * 1e3:10.3f} ms  X={x}  score {hit.score:.2f}")
        if not found:
            print("no reply (not evidence that 5 GHz paging is unsupported)")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
