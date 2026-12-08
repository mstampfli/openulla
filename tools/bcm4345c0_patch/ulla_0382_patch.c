#include <stdint.h>

/*
 * BCM4345C0 (subversion 0x6119, build 0382 -> 0384) LMP descriptor extension
 * for Apple ULLA negotiation on Raspberry Pi 4B.
 *
 * Linked at unused Patch Code SRAM 0x000dc8d8 (immediately after stock 0382's
 * final 0xfc4c segment 0x000d0200..0x000dc8d8) and installed via the existing
 * HCD init pointer literal at 0x000dc184 (file offset 0xf1a4) -> [0x0020256c].
 *
 * 8-byte Broadcom LMP descriptor layout (verified against BCM4345C0 ROM):
 *   +0..3 : Thumb RX callback (invoked at 0x05bf7e with r0 = link_ptr)
 *   +4    : On-air LMP PDU byte length (read at 0x01710a -> item[0x1d])
 *   +5    : Transaction mask index (0 = none)
 *   +6    : Role/TID policy (2 = preserve host TID bit on role switch; admit TID 0/1)
 *   +7    : Queue and timer flags (0x00 = normal queue r6+8; bit 0 = 0 avoids starting
 *           the 30 s standard LMP response timer which base_lookup 0x05bc60 cannot clear)
 */

struct bcm_lmp_descriptor {
    uint32_t rx_handler;
    uint8_t length;
    uint8_t tid_mask_idx;
    uint8_t tid_policy;
    uint8_t flags;
};

#define STOCK_SELECTOR_ADDR 0x000d863du
#define STOCK_NOOP_RX_ADDR  0x000d864fu /* `bx lr` in stock 0382 Patch RAM */

typedef const struct bcm_lmp_descriptor *(*selector_fn)(const uint8_t *pdu);

static const struct bcm_lmp_descriptor desc_73    = { STOCK_NOOP_RX_ADDR, 9, 0, 2, 0x00 };
static const struct bcm_lmp_descriptor desc_74    = { STOCK_NOOP_RX_ADDR, 7, 0, 2, 0x00 };
static const struct bcm_lmp_descriptor desc_7b_06 = { STOCK_NOOP_RX_ADDR, 6, 0, 2, 0x00 };
static const struct bcm_lmp_descriptor desc_7b_17 = { STOCK_NOOP_RX_ADDR, 3, 0, 2, 0x00 };
static const struct bcm_lmp_descriptor desc_7b_1c = { STOCK_NOOP_RX_ADDR, 8, 0, 2, 0x00 };

__attribute__((section(".text.entry"), used))
const struct bcm_lmp_descriptor *ulla_lmp_selector(const uint8_t *pdu)
{
    uint8_t op = pdu[0] >> 1;
    if (op == 0x73)
        return &desc_73;
    if (op == 0x74)
        return &desc_74;
    if (op == 0x7b) {
        uint8_t ext = pdu[1];
        if (ext == 0x17)
            return &desc_7b_17;
        if (ext == 0x1c)
            return &desc_7b_1c;
        if (ext == 0x0a || ext == 0x0b)
            return &desc_7b_06;
    }
    return ((selector_fn)STOCK_SELECTOR_ADDR)(pdu);
}
