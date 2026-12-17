#!/usr/bin/env python3
"""Standard-library reference model for Vision Pro M5 / AirPods 5 Classic State-0 DMA and hops.

Implements the controller-memory structures recovered from Vision Pro M5 24M372
and AirPods3,8 9B47 across the scheduled Classic transition (`LMP 0x74`):

  - State-0 first downlink fixed template bytes for stream selectors 9 (256 bits)
    and 10 (528 bits), plus the five-descriptor zero-payload unit accounting
    (`932` units -> `ceil(932 / 4) = 233` us for selector 9; `1204` units ->
    `ceil(1204 / 8) = 151` us for selector 10).
  - The 17-byte (136-bit) source DMA header whose bytes +4..7 carry the first
    32 bits of the six-byte source address checked at 9B47 `0x891c8`.
  - The 32-byte CCM-shaped auxiliary authentication DMA input constructed
    identically by 24M372 (`0x99f40` / `0x99fc4`) and 9B47 (`0x9a30c` / `0x9a37c`).
  - The symmetric 4x4 matrix PRNG hop selector seeded from the 26-bit coarse
    `target_clock` and six-byte source address (not the `0x73` setup word).

These functions describe controller DMA inputs and arithmetic in memory order.
Over-the-air symbol mapping, bit ordering and hardware MAC/CRC transformations
remain open until matched against an RF capture of a working Apple link.
"""

from __future__ import annotations

import argparse
import json
import struct

TEMPLATE_SELECTOR_9 = bytes.fromhex(
    "6c6c6c6c6c6c6c6c 1f2a0cf2f7230c2a 3d044b5efcafccc6 0906cbaffe050e0e"
)
TEMPLATE_SELECTOR_10 = bytes.fromhex(
    "321d321d321d321d321d321d321d321d321d 06e8d6dd42d76329a80a5af275e0dde5"
    " 0a24246e9d50141199fd41eab4924197 0a87541e9317baf7c71a464290b152a8"
)

ZERO_PAYLOAD_DESCRIPTOR_UNITS = {
    9: (256, 136, 168, 368, 4),
    10: (528, 136, 168, 368, 4),
}


def first_descriptor_template(selector: int) -> bytes:
    """Return the fixed DMA buffer backing the first State-0 downlink descriptor."""
    if selector == 9:
        return TEMPLATE_SELECTOR_9
    if selector == 10:
        return TEMPLATE_SELECTOR_10
    raise ValueError("Classic source initializer accepts selector 9 or 10")


def _media_sizes(segment_length: int, bitmap: int, divisor_k: int, variant: int) -> tuple[int, int]:
    """Return the size stored in the header and the extra bytes counted only for timing.

    24M372 ACIB 0x98bdc (source) and 9B47 ACIB 0x99960 (receiver).
    Use the selected header fields, without guessing the sender's selection policy.
    """
    if not (0 <= segment_length <= 0x0FFF) or not (0 <= bitmap <= 0x0F):
        raise ValueError("segment_length is 12 bits and bitmap is 4 bits")
    if divisor_k not in (60, 80) or variant not in (0, 1):
        raise ValueError("divisor_k must be 60 or 80 and variant must be 0 or 1")
    # Round once over the combined length of the selected planes.
    work = (segment_length + 8) * bitmap.bit_count()
    size = work + 4 * ((work + divisor_k - 1) // divisor_k)
    if divisor_k == 60:
        return size, 0
    block, extra = (63, 21) if variant else (42, 42)
    return size, extra * ((size + block - 1) // block)


def state0_duration_units(
    selector: int,
    segment_length: int = 0,
    bitmap: int = 0,
    *,
    divisor_k: int = 60,
    variant: int = 0,
) -> tuple[int, int]:
    """Return (counted_units, nominal_duration_us) per 9B47 0x99960 -> 0x97fac.

    Header bit 16 selects divisor_k (0: 60, 1: 80), bit 17 gives variant.
    This computes a duration only. It does not decide which headers are accepted.
    """
    if selector not in (9, 10):
        raise ValueError("selector must be 9 or 10")
    size, extra = _media_sizes(segment_length, bitmap, divisor_k, variant)
    base_units = sum(ZERO_PAYLOAD_DESCRIPTOR_UNITS[selector])
    total = base_units + 8 * (size + extra)
    divisor = 4 if selector == 9 else 8
    return total, (total + divisor - 1) // divisor


def build_dma_header(
    source_address_le: bytes,
    *,
    segment_length: int = 0,
    bitmap: int = 0,
    divisor_k: int = 60,
    variant: int = 0,
) -> bytes:
    """Construct a zero-initialized Classic source DMA header (24M372 +0x98c68..0x98da0)."""
    if len(source_address_le) != 6:
        raise ValueError("expected six source address bytes in controller memory order")
    size, _ = _media_sizes(segment_length, bitmap, divisor_k, variant)
    flags = (int(divisor_k == 80) << 16) | (variant << 17)
    return struct.pack(
        "<I4sI",
        size | flags,
        source_address_le[:4],
        segment_length | (bitmap << 12),
    ) + bytes((0x00, 0x04, 0x00, 0x00, 0x00))


def build_auxiliary_block(
    header_17: bytes,
    *,
    counter: int = 0,
    subslot: int = 0,
    part: int = 0,
    context_8: bytes = b"\x00" * 8,
) -> bytes:
    """Construct one 32-byte auxiliary authentication DMA block (`+0x99f40` / `+0x9a30c`)."""
    if len(header_17) != 17:
        raise ValueError("expected a 17-byte DMA header")
    if len(context_8) != 8:
        raise ValueError("expected an 8-byte session context")
    if not (0 <= counter < (1 << 28)) or not (0 <= subslot < 64) or not (0 <= part < 8):
        raise ValueError("counter (28b), subslot (6b) or part (3b) out of range")
    out = bytearray(32)
    out[0] = 0x49
    out[1:4] = (counter & 0xFFFFFF).to_bytes(3, "little")
    packed = ((counter >> 24) & 0x0F) | ((subslot & 0x3F) << 4) | ((part & 0x07) << 10)
    struct.pack_into("<H", out, 4, packed)
    out[6:14] = context_8
    out[14:16] = bytes((header_17[1], header_17[0]))
    out[16:18] = b"\x00\x0e"
    out[18:32] = header_17[2:16]
    return bytes(out)


def seed_hop_matrix(source_address_le: bytes, coarse_target: int) -> list[int]:
    """Initialize the five-word hop PRNG state from a 4x4 symmetric matrix."""
    if len(source_address_le) != 6 or not (0 <= coarse_target < (1 << 26)):
        raise ValueError("expected six address bytes and a 26-bit coarse clock target")
    diag = coarse_target.to_bytes(4, "big")
    a, b, c, d, e, f = source_address_le
    matrix = bytes((diag[0], a, b, c, a, diag[1], d, e, b, d, diag[2], f, c, e, f, diag[3]))
    return [word ^ 0x55555555 for word in struct.unpack("<4I", matrix)] + [0]


def advance_hop_prng(state: list[int]) -> int:
    """Advance the hop PRNG by one step and return the 32-bit draw."""
    a, b, c, d, carry = state
    a = (a + 0x542023AB) & 0xFFFFFFFF
    b ^= (b << 5) & 0xFFFFFFFF
    b ^= b >> 7
    b ^= (b << 22) & 0xFFFFFFFF
    total = (c + d + carry) & 0xFFFFFFFF
    new_d = total & 0x7FFFFFFF
    state[:] = [a, b, d, new_d, total >> 31]
    return (a + b + new_d) & 0xFFFFFFFF


def select_hop_indices(
    source_address_le: bytes,
    coarse_target: int,
    active_indices: list[int] | tuple[int, ...],
    *,
    draws: int = 4,
    stream_counter_5cb: int = 0,
) -> list[dict[str, int]]:
    """List post-warm-up draws. Which one goes on air depends on scheduling.

    The source_state0_index adjustment models the original second-draw
    experiment only. See docs/pi-bcm4345c0-lmp.md section 4.
    """
    ordered = list(active_indices)
    if not ordered:
        raise ValueError("active_indices must not be empty")
    state = seed_hop_matrix(source_address_le, coarse_target)
    advance_hop_prng(state)  # Both constructors discard one warm-up draw.
    limit = (0xFFFFFFFF // len(ordered)) * len(ordered)
    rows: list[dict[str, int]] = []
    for step in range(1, draws + 1):
        value = advance_hop_prng(state)
        while value >= limit:
            value = advance_hop_prng(state)
        rank = value % len(ordered)
        index = ordered[rank]
        adjusted = index
        if step == 2 and stream_counter_5cb != 0:
            adjusted = 1 if index == 0 else index - 1
        rows.append({"draw": step, "rank": rank, "index": index, "source_state0_index": adjusted})
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--selector", type=int, choices=(9, 10), default=10)
    ap.add_argument(
        "--source-address",
        default="11:22:33:44:55:66",
        help="six-octet source BD_ADDR (converted to little-endian controller memory order)",
    )
    ap.add_argument("--target-clock", type=lambda s: int(s, 0), default=0x2494)
    ap.add_argument("--counter", type=lambda s: int(s, 0), default=0x08345678)
    ap.add_argument("--subslot", type=int, default=5)
    args = ap.parse_args()

    octets_be = bytes.fromhex(args.source_address.replace(":", ""))
    if len(octets_be) != 6:
        raise SystemExit("expected a six-octet Bluetooth address")
    source_le = octets_be[::-1]

    hdr = build_dma_header(source_le)
    aux = build_auxiliary_block(
        hdr,
        counter=args.counter,
        subslot=args.subslot,
        part=0,
        context_8=bytes.fromhex("1020304050607080"),
    )
    units, duration_us = state0_duration_units(args.selector)
    # Default U-NII-3 trimmed working map (`0a / 0a` trims 10 channels off each end -> 10..115).
    unii3_active = list(range(10, 116))
    hops = select_hop_indices(source_le, args.target_clock, unii3_active, draws=4)
    report = {
        "selector": args.selector,
        "template_bits": len(first_descriptor_template(args.selector)) * 8,
        "template_prefix_hex": first_descriptor_template(args.selector)[:18].hex(),
        "zero_payload_units": units,
        "nominal_duration_us": duration_us,
        "dma_header_17b_hex": hdr.hex(),
        "auxiliary_block_32b_hex": aux.hex(),
        "unii3_hop_draws": hops,
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
