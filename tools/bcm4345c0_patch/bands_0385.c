#include <stdint.h>

/*
 * BCM4345C0 (subversion 0x6119, build 0382 -> 0385) extended band-range and
 * RX payload-header length stamping patch for Apple ULLA negotiation.
 *
 * At stock HCD 0xd6480, r1 holds the validated ACL/LMP payload header loaded
 * at 0xd6422, r5 the link pointer, and r6 the DMA buffer whose LMP bytes start
 * at +4. ROM RX queue allocation at 0x62364 synchronously copies 20 bytes from
 * +4; the 18th copied byte sits past the maximum 17-byte LMP payload.
 */
__attribute__((naked, used))
void rx_bridge(void)
{
    __asm__("mov r2,r1\n mov r1,r6\n mov r0,r5\n b annotate_rx");
}

__attribute__((used, noinline))
void annotate_rx(void *link, const uint8_t *raw, unsigned header)
{
    uint8_t copy[24] __attribute__((aligned(4)));
    unsigned length = (header >> 3) & 1023;
    if (raw[4] >> 1 == 0x7b) {
        for (unsigned i = 0; i < sizeof(copy); ++i)
            copy[i] = raw[i];
        copy[21] = (length >= 2 && length <= 17) ? (uint8_t)header : 0;
        raw = copy;
    }
    ((void (*)(void *, const uint8_t *))0x62365)(link, raw);
}

/*
 * Invoked after the LMP RX queue entry is dequeued (0x61ef2, 0x61efe).
 * The standard diagnostic logger shifts 17 payload bytes right by one at
 * 0x74748, overwriting item[29]; bytes 30 and 31 survive in the 63-byte
 * BlueZ vendor diagnostic record.
 */
static void mark_rx(void *link)
{
    (void)link;
    uint8_t *item = *(uint8_t *volatile *)0x20254c;
    item[30] = item[29];
    item[31] = 0xd5;
}

struct descriptor {
    void (*rx)(void *);
    uint8_t length;
    uint8_t mask;
    uint8_t policy;
    uint8_t flags;
};

#define D(n) { mark_rx, n, 0, 2, 0 }

static const struct descriptor six = D(6), three = D(3), eight = D(8), thirteen = D(13);
static const struct descriptor setup = { (void (*)(void *))0xd864f, 9, 0, 2, 0 };
static const struct descriptor schedule = { (void (*)(void *))0xd864f, 7, 0, 2, 0 };

__attribute__((section(".text.entry"), used))
const struct descriptor *ulla_lmp_selector(const uint8_t *pdu)
{
    switch (pdu[0] >> 1) {
    case 0x73:
        return &setup;
    case 0x74:
        return &schedule;
    case 0x7b:
        switch (pdu[1]) {
        case 0x0a:
        case 0x0b:
            return &six;
        case 0x15:
        case 0x16:
        case 0x1a:
            return &thirteen;
        case 0x17:
            return &three;
        case 0x1c:
            return &eight; /* TX contract: two triples. RX length uses stamped header. */
        }
    }
    return ((const struct descriptor *(*)(const uint8_t *))0xd863d)(pdu);
}
