#!/usr/bin/env python3
"""Build a reversible BCM4345C0 PatchRAM HCD for ULLA LMP experiments on Pi 4B.

No Broadcom firmware is distributed in this repository. Pass the stock HCD
already installed on a Raspberry Pi 4B
(`/usr/lib/firmware/brcm/BCM4345C0.raspberrypi,4-model-b.hcd`,
63,806 bytes, SHA-256 `51c45e77ddad91a19e96dc8fb75295b2087c279940df2634b23baf71b6dea42c`),
and this tool produces either:

  0384  136-byte Thumb-2 LMP descriptor selector at unused SRAM 0x000dc8d8,
        admitting 0x73 (9 B), 0x74 (7 B) and 0x7B / 0x0A, 0x0B, 0x17, 0x1C
        for VSC 0xFC58 transmission and inbound diagnostic logging.
  0385  268-byte selector + RX payload-header hook at 0x000d6480, additionally
        admitting 0x7B / 0x15, 0x16, 0x1A (13 B) and stamping the validated RX
        header length into diagnostic bytes 30..31 (`<hdr> d5`) so variable-length
        inbound 0x7B / 0x1C replies preserve their wire triple count.

The C sources live beside this script in `tools/bcm4345c0_patch/`. By default
the verified `.patch` bytes assembled from those sources are applied with the
Python standard library alone; `--compile-with` rebuilds the section from C
with `arm-none-eabi-gcc` or `zig cc`, `--check-embedded` compares those rebuilt
bytes against the embedded hex without needing a stock HCD (the embedded bytes
are reproduced by zig 0.13.0), and `--verify-rom` runs an optional Unicorn
Cortex-M3 emulation check against a locally supplied BCM4345C0 ROM.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_STOCK_HCD = Path("/usr/lib/firmware/brcm/BCM4345C0.raspberrypi,4-model-b.hcd")
STOCK_HCD_BYTES = 63806
STOCK_HCD_SHA256 = "51c45e77ddad91a19e96dc8fb75295b2087c279940df2634b23baf71b6dea42c"

PATCH_BASE = 0x000DC8D8
STOCK_SELECTOR = 0x000D863D
HCD_REV_OFFSET = 0x9E  # RAM 0x219c90: 0x7e (build 0382) -> 0x80 (0384) or 0x81 (0385)
HCD_SEL_OFFSET = 0xF1A4  # RAM 0x0dc184: literal written at 0x0dc0ce into [0x0020256c]
RX_HOOK_ADDR = 0x000D6480  # stock instructions `mov r1, r6; mov r0, r5` (31 46 28 46)
RX_HOOK_ORIG = bytes.fromhex("31 46 28 46")
LAUNCH_TAIL = bytes.fromhex("4e fc 04 ff ff ff ff")

# Assembled from tools/bcm4345c0_patch/ulla_0382_patch.c (136 bytes at 0x000dc8d8).
PATCH_0384_HEX = (
    "01784908732913d07b2907d0742902bf4cf64010c0f20d0070471ce041781729"
    "0bd01c290ed14cf65010c0f20d0070474cf63810c0f20d0070474cf64810c0f2"
    "0d00704701f0fe010a2902bf4cf65810c0f20d00704748f23d61c0f20d010847"
    "4f860d00090002004f860d00070002004f860d00030002004f860d0008000200"
    "4f860d0006000200"
)
EXPECTED_0384_SHA256 = "d8a593cd4c7047b16f7db11f538d928a35d733d6a7f9744520573c11a58d8571"

# Assembled from tools/bcm4345c0_patch/bands_0385.c (268 bytes at 0x000dc8d8, rx_bridge at +0xbe).
PATCH_0385_HEX = (
    "0178490873291ed07b290bd0742902bf4cf6bc10c0f20d00704748f23d61c0f2"
    "0d0108474278a2f11501072910d8dfe801f0050519040405041eeee74cf6cc10"
    "c0f20d0070474cf6b410c0f20d007047a2f10a0102293ebf4cf6c410c0f20d00"
    "7047dae74cf6d410c0f20d0070474cf6dc10c0f20d00704710b586b00b7903f0"
    "fe03f62b14d140f2fe3303ead20c0023ee4600bfcc5c0ef803400133182bf9d1"
    "acf102011029694628bf00228df8152042f26532c0f20602904706b010bd0a46"
    "31462846fff7d8bf42f24c50c0f220000068417f8177d521c17770474f860d00"
    "090002004f860d0007000200a1c90d0006000200a1c90d000d000200a1c90d00"
    "03000200a1c90d0008000200"
)
PATCH_0385_RX_BRIDGE = PATCH_BASE + 0xBE
EXPECTED_0385_SHA256 = "e84fcfeb76c6292761dfecc589f9051482d8eb29bffce41a36a5004c6a636589"

# The compiler that reproduces both embedded blobs byte for byte (CI pins the same release).
PINNED_COMPILER = "zig 0.13.0 (clang 18.1.6)"


def embedded_patch(variant: str) -> bytes:
    if variant not in ("0384", "0385"):
        raise ValueError("variant must be '0384' or '0385', got %r" % variant)
    return bytes.fromhex(PATCH_0384_HEX if variant == "0384" else PATCH_0385_HEX)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_hcd_records(data: bytes) -> list[tuple[int, int, int, bytes]]:
    """Return `(file_offset, opcode, target_address, payload)` for each HCD record."""
    pos = 0
    records: list[tuple[int, int, int, bytes]] = []
    while pos < len(data):
        if len(data) - pos < 7:
            raise ValueError("truncated HCD record at offset 0x%x" % pos)
        opcode, plen = struct.unpack_from("<HB", data, pos)
        if plen < 4 or pos + 3 + plen > len(data):
            raise ValueError("invalid HCD record length %d at offset 0x%x" % (plen, pos))
        body = data[pos + 3 : pos + 3 + plen]
        addr = int.from_bytes(body[:4], "little")
        records.append((pos, opcode, addr, body[4:]))
        pos += 3 + plen
    return records


def encode_thumb_bl_and_nops(source_addr: int, target_addr: int) -> bytes:
    """Encode a 32-bit Thumb-2 `BL target` followed by two 16-bit `NOP`s (8 bytes total)."""
    delta = (target_addr & ~1) - source_addr - 4
    if not (0 < delta < 0x40000) or (delta % 2) != 0:
        raise ValueError("BL displacement out of range: %d" % delta)
    upper = 0xF000 | (delta >> 12)
    lower = 0xF800 | ((delta >> 1) & 0x07FF)
    return struct.pack("<4H", upper, lower, 0xBF00, 0xBF00)


def validate_stock_hcd(stock: bytes, *, check_sha256: bool = True) -> None:
    if check_sha256:
        if len(stock) != STOCK_HCD_BYTES:
            raise ValueError(
                "expected %d-byte stock BCM4345C0 HCD, got %d bytes" % (STOCK_HCD_BYTES, len(stock))
            )
        digest = sha256_hex(stock)
        if digest != STOCK_HCD_SHA256:
            raise ValueError("stock HCD SHA-256 mismatch: %s" % digest)
    if len(stock) <= max(HCD_REV_OFFSET, HCD_SEL_OFFSET + 4) + 7:
        raise ValueError("HCD image is too short to hold the 0382 patch offsets")
    if stock[HCD_REV_OFFSET] != 0x7E:
        raise ValueError("expected revision byte 0x7e at 0x%x" % HCD_REV_OFFSET)
    if struct.unpack_from("<I", stock, HCD_SEL_OFFSET)[0] != STOCK_SELECTOR:
        raise ValueError(
            "expected stock selector 0x%08x at 0x%x" % (STOCK_SELECTOR, HCD_SEL_OFFSET)
        )
    if stock[-7:] != LAUNCH_TAIL:
        raise ValueError("expected trailing Launch_RAM (0xfc4e) record")


def apply_patch(
    stock: bytes,
    variant: str = "0385",
    *,
    patch_blob: bytes | None = None,
    rx_bridge_addr: int = PATCH_0385_RX_BRIDGE,
    check_sha256: bool = True,
) -> bytes:
    """Patch a stock 0382 HCD image in memory and return the new HCD bytes."""
    if variant not in ("0384", "0385"):
        raise ValueError("variant must be '0384' or '0385', got %r" % variant)
    validate_stock_hcd(stock, check_sha256=check_sha256)
    records = parse_hcd_records(stock)
    if not records or records[-1][1] != 0xFC4E:
        raise ValueError("final HCD record is not Launch_RAM (0xfc4e)")

    if patch_blob is None:
        patch_blob = embedded_patch(variant)
    if not (0 < len(patch_blob) <= 512):
        raise ValueError("patch section size %d is outside 1..512 bytes" % len(patch_blob))

    for _, opcode, addr, payload in records[:-1]:
        if opcode != 0xFC4C:
            raise ValueError("unexpected HCD record opcode 0x%04x" % opcode)
        end = addr + len(payload)
        if not (end <= PATCH_BASE or addr >= PATCH_BASE + len(patch_blob)):
            raise ValueError("stock Write_RAM [0x%x..0x%x) overlaps patch SRAM" % (addr, end))

    modified = bytearray(stock[:-7])
    modified[HCD_REV_OFFSET] = 0x80 if variant == "0384" else 0x81
    struct.pack_into("<I", modified, HCD_SEL_OFFSET, PATCH_BASE | 1)

    if variant == "0385":
        replacement = encode_thumb_bl_and_nops(RX_HOOK_ADDR, rx_bridge_addr)
        hooked = 0
        for pos, _, addr, payload in records[:-1]:
            if addr <= RX_HOOK_ADDR and RX_HOOK_ADDR + 8 <= addr + len(payload):
                off = pos + 7 + (RX_HOOK_ADDR - addr)
                if bytes(modified[off : off + 4]) != RX_HOOK_ORIG:
                    raise ValueError("unexpected instructions at 0x%06x" % RX_HOOK_ADDR)
                modified[off : off + 8] = replacement
                hooked += 1
        if hooked != 1:
            raise ValueError("expected exactly one Write_RAM record covering 0x%06x" % RX_HOOK_ADDR)

    chunk_limit = 240
    for off in range(0, len(patch_blob), chunk_limit):
        part = patch_blob[off : off + chunk_limit]
        modified.extend(struct.pack("<HBI", 0xFC4C, 4 + len(part), PATCH_BASE + off) + part)
    modified.extend(LAUNCH_TAIL)
    return bytes(modified)


def compile_from_source(compiler: str, variant: str) -> tuple[bytes, int]:
    """Compile the C patch with an external ARM compiler and extract `.patch` + `rx_bridge`."""
    patch_dir = Path(__file__).resolve().parent / "bcm4345c0_patch"
    source = patch_dir / ("ulla_0382_patch.c" if variant == "0384" else "bands_0385.c")
    ld_script = patch_dir / "ulla_0382_patch.ld"
    cmd_prefix = [tok.strip('"') for tok in shlex.split(compiler, posix=(os.name != "nt"))]
    is_zig = bool(cmd_prefix) and Path(cmd_prefix[0]).stem.lower() == "zig"
    target_flags = (
        ["cc", "-target", "thumb-freestanding-eabi", "-mcpu=cortex_m3"]
        if is_zig
        else ["-mcpu=cortex-m3"]
    )
    opt_flag = "-Os" if variant == "0384" else "-Oz"
    with tempfile.TemporaryDirectory() as tmp:
        elf_path = Path(tmp) / "patch.elf"
        subprocess.run(
            [
                *cmd_prefix,
                *target_flags,
                "-mthumb",
                opt_flag,
                "-g",
                "-ffreestanding",
                "-fno-builtin",
                "-nostdlib",
                "-Wl,-e,ulla_lmp_selector",
                "-Wall",
                "-Werror",
                f"-Wl,-T,{ld_script.as_posix()}",
                str(source),
                "-o",
                str(elf_path),
            ],
            check=True,
        )
        return _extract_elf_patch(elf_path.read_bytes(), need_rx_bridge=(variant == "0385"))


def _extract_elf_patch(elf: bytes, *, need_rx_bridge: bool) -> tuple[bytes, int]:
    """Minimal 32-bit little-endian ELF reader for `.patch` and `.symtab`, no dependencies."""
    if elf[:6] != b"\x7fELF\x01\x01":
        raise ValueError("expected a 32-bit little-endian ARM ELF image")
    e_shoff, _, _, _, _, e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<2I6H", elf, 32)

    def shdr(idx: int) -> tuple[int, int, int, int, int, int, int]:
        base = e_shoff + idx * e_shentsize
        sh_name, sh_type, _, sh_addr, sh_offset, sh_size, sh_link, _, _, sh_entsize = (
            struct.unpack_from("<10I", elf, base)
        )
        return sh_name, sh_type, sh_addr, sh_offset, sh_size, sh_link, sh_entsize

    str_off, str_size = shdr(e_shstrndx)[3:5]
    shstr = elf[str_off : str_off + str_size]

    def cstr(table: bytes, idx: int) -> str:
        end = table.find(b"\0", idx)
        return table[idx : (len(table) if end < 0 else end)].decode("ascii", errors="replace")

    patch_blob: bytes | None = None
    symbols: dict[str, int] = {}
    for idx in range(e_shnum):
        sh_name, sh_type, sh_addr, sh_offset, sh_size, sh_link, sh_entsize = shdr(idx)
        name = cstr(shstr, sh_name)
        if name == ".patch":
            if sh_addr != PATCH_BASE:
                raise ValueError(".patch linked at 0x%x instead of 0x%x" % (sh_addr, PATCH_BASE))
            patch_blob = elf[sh_offset : sh_offset + sh_size]
        elif sh_type == 2 and sh_entsize >= 16:  # SHT_SYMTAB
            sym_str_off, sym_str_size = shdr(sh_link)[3:5]
            symstr = elf[sym_str_off : sym_str_off + sym_str_size]
            for pos in range(sh_offset, sh_offset + sh_size, sh_entsize):
                st_name, st_value, _, _, _, _ = struct.unpack_from("<IIIBBH", elf, pos)
                symbols[cstr(symstr, st_name)] = st_value

    if not patch_blob:
        raise ValueError("compiled ELF contains no .patch section")
    if symbols.get("ulla_lmp_selector") != (PATCH_BASE | 1):
        raise ValueError("ulla_lmp_selector is not at 0x%x" % (PATCH_BASE | 1))
    rx_bridge = symbols.get("rx_bridge", PATCH_0385_RX_BRIDGE)
    if need_rx_bridge and "rx_bridge" not in symbols:
        raise ValueError("compiled 0385 ELF contains no rx_bridge symbol")
    return patch_blob, rx_bridge


def compare_with_embedded(variant: str, compiled: bytes, rx_bridge: int) -> list[str]:
    """Return human-readable differences between a compiled `.patch` and the embedded hex."""
    embedded = embedded_patch(variant)
    problems: list[str] = []
    if compiled != embedded:
        diffs = [i for i in range(min(len(compiled), len(embedded))) if compiled[i] != embedded[i]]
        if len(compiled) != len(embedded):
            problems.append(
                "%s: compiled .patch is %d bytes, embedded PATCH_%s_HEX is %d bytes"
                % (variant, len(compiled), variant, len(embedded))
            )
        if diffs:
            first = diffs[0]
            problems.append(
                "%s: %d differing byte(s), first at +0x%x (0x%06x): compiled %02x, embedded %02x"
                % (variant, len(diffs), first, PATCH_BASE + first, compiled[first], embedded[first])
            )
        problems.append("%s: compiled %s" % (variant, compiled.hex()))
        problems.append("%s: embedded %s" % (variant, embedded.hex()))
    if variant == "0385" and (rx_bridge & ~1) != (PATCH_0385_RX_BRIDGE & ~1):
        problems.append(
            "0385: compiled rx_bridge at 0x%x, embedded hook targets 0x%x"
            % (rx_bridge & ~1, PATCH_0385_RX_BRIDGE & ~1)
        )
    return problems


def check_embedded(
    compiler: str, variants: tuple[str, ...]
) -> tuple[list[dict[str, object]], list[str]]:
    """Rebuild each variant from C and compare it with the embedded hex; no HCD is read."""
    results: list[dict[str, object]] = []
    problems: list[str] = []
    for variant in variants:
        compiled, rx_bridge = compile_from_source(compiler, variant)
        found = compare_with_embedded(variant, compiled, rx_bridge)
        results.append(
            {
                "variant": variant,
                "bytes": len(compiled),
                "sha256": sha256_hex(compiled),
                "matches_embedded": not found,
            }
        )
        problems.extend(found)
    return results, problems


def verify_in_unicorn(rom: bytes, hcd: bytes, variant: str) -> dict[str, object]:
    """Emulate VSC 0xFC58 TX, pre-TX admission and RX paths against a local BCM4345C0 ROM."""
    try:
        from unicorn import UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB, Uc
        from unicorn import arm_const as reg
    except ImportError as exc:
        raise SystemExit("Install unicorn==2.1.4 to run --verify-rom.") from exc

    def load_cpu() -> Uc:
        cpu = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        cpu.mem_map(0, 0x280000)
        cpu.mem_write(0, rom)
        for _, op, addr, payload in parse_hcd_records(hcd):
            if op == 0xFC4C:
                cpu.mem_write(addr, payload)
        cfg = bytes(cpu.mem_read(0x219C42, 0x1361))
        if cfg[:8] != b"BRCMcfgD":
            raise ValueError("BRCMcfgD table missing after loading HCD")
        for idx, match in enumerate(re.finditer(b"\x10\x01\x0f", cfg)):
            pos = match.end()
            if cfg[pos] != idx:
                raise ValueError("unexpected BRCMcfgD slot index")
            target = int.from_bytes(cfg[pos + 1 : pos + 5], "little")
            cpu.mem_write(target, cfg[pos + 5 : pos + 9])
        cpu.mem_map(0x10000000, 0x20000)
        cpu.reg_write(reg.UC_ARM_REG_SP, 0x1001E000)
        cpu.emu_start(0xDC0CA | 1, 0xDC0D0, count=8)
        return cpu

    def check_tx(pdu_hex: str) -> dict[str, object]:
        pdu = bytes.fromhex(pdu_hex)
        cpu = load_cpu()
        header, event, link, item, ret = 0x10001000, 0x10002000, 0x10003000, 0x10004000, 0x1001F000
        cpu.mem_write(header + 12, struct.pack("<HB", 12, len(pdu)) + pdu.ljust(17, b"\0"))
        cpu.mem_write(item, bytes(12) + b"\xa5" * 20)
        cpu.mem_write(link, struct.pack("<I", 1))
        state: dict[str, int] = {}

        def hook(c, pc, _size, _user):
            if pc == 0x645F6:
                c.reg_write(reg.UC_ARM_REG_R0, link if c.reg_read(reg.UC_ARM_REG_R0) == 12 else 0)
                c.reg_write(reg.UC_ARM_REG_PC, c.reg_read(reg.UC_ARM_REG_LR))
            elif pc == 0x5BC84:
                c.reg_write(reg.UC_ARM_REG_R0, item)
                c.reg_write(reg.UC_ARM_REG_PC, c.reg_read(reg.UC_ARM_REG_LR))
            elif pc == 0x17108:
                state["desc"] = c.reg_read(reg.UC_ARM_REG_R0)
                if state["desc"] == 0:
                    c.emu_stop()
            elif pc == 0x17146:
                state["tx_len"] = c.mem_read(item + 0x1D, 1)[0]
                c.emu_stop()

        cpu.hook_add(UC_HOOK_CODE, hook)
        cpu.reg_write(reg.UC_ARM_REG_SP, 0x1001B000)
        cpu.reg_write(reg.UC_ARM_REG_LR, ret | 1)
        cpu.reg_write(reg.UC_ARM_REG_R0, header)
        cpu.reg_write(reg.UC_ARM_REG_R2, event)
        cpu.emu_start(0x239EC | 1, ret, count=3000)
        if state.get("tx_len") != len(pdu):
            raise ValueError("TX length mismatch for %s" % pdu_hex)
        return {"pdu": pdu_hex, "descriptor": hex(state["desc"]), "tx_len": state["tx_len"]}

    vectors = [
        "e6 26 0d 44 af 96 00 03 01",
        "e8 7e 34 12 00 45 00",
        "f6 0a 20 00 00 00",
        "f6 17 05",
        "f6 1c 00 00 04 02 00 03",
    ]
    if variant == "0385":
        vectors.extend(
            [
                "f6 15 20 5b 00 21 01 00 2f 04 00 12 01",
                "f7 1a 00 55 55 55 55 55 55 55 55 55 55",
            ]
        )
    return {"variant": variant, "verified_tx": [check_tx(v) for v in vectors]}


def describe_plan(variant: str) -> dict[str, object]:
    blob = embedded_patch(variant)
    opcodes = [
        "0x73 (9 B)",
        "0x74 (7 B)",
        "0x7b/0x0a..0x0b (6 B)",
        "0x7b/0x17 (3 B)",
        "0x7b/0x1c (8 B TX)",
    ]
    if variant == "0385":
        opcodes.extend(
            [
                "0x7b/0x15..0x16 (13 B)",
                "0x7b/0x1a (13 B)",
                "RX length tag <hdr> 0xd5 at diag[30:32]",
            ]
        )
    expected = EXPECTED_0384_SHA256 if variant == "0384" else EXPECTED_0385_SHA256
    return {
        "variant": variant,
        "local_hci_revision": 384 if variant == "0384" else 385,
        "stock_hcd_bytes": STOCK_HCD_BYTES,
        "stock_hcd_sha256": STOCK_HCD_SHA256,
        "patch_sram_base": hex(PATCH_BASE),
        "patch_sram_bytes": len(blob),
        "expected_patched_sha256": expected,
        "descriptors": opcodes,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--variant",
        choices=("0384", "0385"),
        help="patch build to generate (default: 0385; with --check-embedded, default both)",
    )
    ap.add_argument(
        "--stock-hcd",
        type=Path,
        default=DEFAULT_STOCK_HCD,
        help="path to the local stock BCM4345C0 0382 HCD image",
    )
    ap.add_argument("--out", type=Path, help="output path for the patched HCD")
    ap.add_argument(
        "--compile-with",
        help="optional ARM compiler command (`arm-none-eabi-gcc` or `zig`) to rebuild from C",
    )
    ap.add_argument(
        "--check-embedded",
        action="store_true",
        help="rebuild from C with --compile-with and exit 1 if the bytes differ from the "
        "embedded hex (no stock HCD needed; reproduced by %s)" % PINNED_COMPILER,
    )
    ap.add_argument(
        "--verify-rom",
        type=Path,
        help="optional local BCM4345C0 ROM image for Unicorn offline verification",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="print the patch layout and expected digests without reading a stock HCD",
    )
    args = ap.parse_args()

    if args.check_embedded:
        if not args.compile_with:
            ap.error("--check-embedded requires --compile-with")
        if args.dry_run or args.out or args.verify_rom:
            ap.error("--check-embedded cannot be combined with --dry-run, --out, or --verify-rom")
        variants = (args.variant,) if args.variant else ("0384", "0385")
        results, problems = check_embedded(args.compile_with, variants)
        print(json.dumps(results, indent=2))
        if problems:
            print("compiled patch differs from the embedded hex:", file=sys.stderr)
            for line in problems:
                print("  " + line, file=sys.stderr)
            return 1
        return 0

    args.variant = args.variant or "0385"
    if args.dry_run:
        print(json.dumps(describe_plan(args.variant), indent=2))
        return 0

    if not args.stock_hcd.is_file():
        raise SystemExit(
            "no stock HCD at %s; pass --stock-hcd or --dry-run" % args.stock_hcd
        )
    stock = args.stock_hcd.read_bytes()
    patch_blob: bytes | None = None
    rx_bridge = PATCH_0385_RX_BRIDGE
    if args.compile_with:
        patch_blob, rx_bridge = compile_from_source(args.compile_with, args.variant)

    patched = apply_patch(
        stock,
        args.variant,
        patch_blob=patch_blob,
        rx_bridge_addr=rx_bridge,
        check_sha256=True,
    )
    digest = sha256_hex(patched)
    expected = EXPECTED_0384_SHA256 if args.variant == "0384" else EXPECTED_0385_SHA256
    if not args.compile_with and digest != expected:
        raise SystemExit("patched HCD SHA-256 %s did not match %s" % (digest, expected))

    summary: dict[str, object] = {
        "variant": args.variant,
        "bytes": len(patched),
        "sha256": digest,
        "compiled_from_c": bool(args.compile_with),
    }
    if args.verify_rom:
        summary["unicorn"] = verify_in_unicorn(args.verify_rom.read_bytes(), patched, args.variant)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_bytes(patched)
        summary["wrote"] = str(args.out)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
