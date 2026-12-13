ENTRY(ulla_lmp_selector)

SECTIONS
{
    .patch 0x000dc8d8 :
    {
        KEEP(*(.text.entry))
        KEEP(*(.text*))
        . = ALIGN(4);
        *(.rodata*)
        . = ALIGN(4);
    }
    /DISCARD/ :
    {
        *(.ARM.attributes)
        *(.comment)
        *(.note*)
    }
}

ASSERT(ADDR(.patch) == 0x000dc8d8, "Patch must start at 0x000dc8d8")
ASSERT(SIZEOF(.patch) <= 512, "Patch must fit in unused Patch Code SRAM")
