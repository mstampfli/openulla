"""Compare the Classic duration model with the arithmetic in a local AirPods 5 9B47 ACIB.

Requires unicorn==2.1.4 only for this optional check. No hardware or capture is used.
See docs/pi-bcm4345c0-lmp.md section 3 for the inputs and limits of this comparison.
"""

import argparse
import hashlib
from itertools import product
from pathlib import Path
from struct import pack

from vision_classic_baseband import state0_duration_units

DIGEST = "c40f76a92fb0afbdeb2a77a6526e7a087ccf8b548535df73f18799a603558047"
ENTRY = 0x99960
RETURN = 0xFF000
STACK = 0x10000800


def compare(image):
    if hashlib.sha256(image).hexdigest() != DIGEST:
        raise ValueError("expected the 9B47 ACIB from docs/airpods5-classic-replay.md")
    try:
        from unicorn import (
            UC_ARCH_ARM,
            UC_MODE_MCLASS,
            UC_MODE_THUMB,
            UC_PROT_EXEC,
            UC_PROT_READ,
            UC_PROT_WRITE,
            Uc,
        )
        from unicorn import arm_const as reg
    except ImportError as e:
        raise SystemExit("Install unicorn==2.1.4 for the firmware comparison.") from e

    cpu = Uc(UC_ARCH_ARM, UC_MODE_MCLASS | UC_MODE_THUMB)
    cpu.mem_map(0, (len(image) + 4095) & ~4095, UC_PROT_READ | UC_PROT_EXEC)
    cpu.mem_write(0, image)
    cpu.mem_map(STACK - 0x800, 4096, UC_PROT_READ | UC_PROT_WRITE)

    # At the call from 0x89214, the third argument is a population count.
    # Only one representative bitmap per count is needed inside this routine.
    checked = 0
    inputs = product((9, 10), range(4096), range(5), (0, 1), (0, 1))
    for mode, length, count, flag, variant in inputs:
        cpu.reg_write(reg.UC_ARM_REG_R0, mode)
        cpu.reg_write(reg.UC_ARM_REG_R1, length)
        cpu.reg_write(reg.UC_ARM_REG_R2, count)
        cpu.reg_write(reg.UC_ARM_REG_R3, flag)
        cpu.reg_write(reg.UC_ARM_REG_SP, STACK)
        cpu.mem_write(STACK, pack("<I", variant))
        cpu.reg_write(reg.UC_ARM_REG_LR, RETURN | 1)
        cpu.emu_start(ENTRY | 1, RETURN, count=150)
        if cpu.reg_read(reg.UC_ARM_REG_PC) != RETURN:
            raise RuntimeError("duration routine did not return")
        actual = cpu.reg_read(reg.UC_ARM_REG_R0)
        _, expected = state0_duration_units(
            mode, length, (1 << count) - 1, divisor_k=80 if flag else 60, variant=variant
        )
        if actual != expected:
            args = mode, length, count, flag, variant
            raise ValueError(f"{args}: 9B47 returned {actual}, model returned {expected}")
        checked += 1
    return checked


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("acib", type=Path, help="locally extracted AirPods 5 9B47 ACIB")
    args = cli.parse_args()
    print(f"{compare(args.acib.read_bytes()):,} durations matched")


if __name__ == "__main__":
    main()
