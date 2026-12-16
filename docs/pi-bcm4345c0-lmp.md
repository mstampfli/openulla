# Driving the LMP setup from Raspberry Pi 4B BCM4345C0, and Classic State-0 model

Stock Raspberry Pi 4B `BCM4345C0` firmware (`0x6119`, build `0382`) can both transmit and record Apple's ULLA link-manager PDUs on standard Linux after a small RAM-only descriptor extension. Against bonded AirPods 5 (product ID `0x2030`, `AirPods3,8`, firmware `9B47`), the patched controller completed the `0x7B` capability and band-range exchanges, received over-the-air `LMP_accepted` for `0x73` in Classic (`mode=0`), Lite (`mode=1`), 2.4 GHz and U-NII-3-only sessions, and transmitted live-clock `0x74` switch schedules up to the expected physical-layer ceiling.

Sanitized per-frame records for nine representative captures are in [evidence/2026-12-01-airpods5-pi-0x73-bands](../evidence/2026-12-01-airpods5-pi-0x73-bands/README.md). This note also summarizes follow-up offline findings from Vision Pro M5 `24M372`, AirPods 5 `9B47` and macOS `26A434` that clarify what happens immediately after `0x74`.

## 1. Why stock `BCM4345C0` build `0382` drops `0x73` and refuses `0x7B`

On Raspberry Pi 4B (`/usr/lib/firmware/brcm/BCM4345C0.raspberrypi,4-model-b.hcd`, `63,806` bytes, SHA-256 `51c45e77ddad91a19e96dc8fb75295b2087c279940df2634b23baf71b6dea42c`), Broadcom vendor command `0xFC58` (`hci_HandleSendLmpdu` at ROM `0x0239ec`) takes `<H handle, B length, 17s padded_pdu>`, copies the caller's bytes into a queue item, and calls `0x0170b4 -> 0x05bddc` to look up an 8-byte LMP descriptor through the RAM function pointer at `[0x0020256c]` (initialized at HCD `0x0dc0ca..0x0dc0ce` from literal `0x0dc184`, file offset `0xf1a4`, to stock `0x000d863d`).

Each 8-byte Broadcom LMP descriptor has five fields:

| Offset | Size | Meaning in `BCM4345C0` ROM |
| --- | --- | --- |
| `+0` | 4 | Thumb RX callback invoked at `0x05bf7e` with `r0 = link_ptr` (`0x000d864f` is a stock `bx lr` stub) |
| `+4` | 1 | On-air LMP byte length copied at `0x01710a` into `item[0x1d]` (diagnostic byte `29` on TX) |
| `+5` | 1 | Transaction mask index (`0` = none) |
| `+6` | 1 | Role/TID policy (`2` preserves the host's TID bit and admits inbound TID `0` or `1` at `0x0d8574`) |
| `+7` | 1 | Queue and timer flags (`0x00` selects the normal queue and leaves bit `0` clear, avoiding the 30 s standard LMP response timer that `0x05bc60` cannot clear for vendor opcodes) |

When `[0x0020256c]` returns `NULL` (`0`), ROM `0x0170b4` performs no null check: `0x01710a` reads `[0x00000004] = 0xbd` (the low byte of the Cortex-M3 reset vector `0x000002bd`) into `item[0x1d]`, corrupting the DM1 LMP wire length to 189 bytes, while inbound RX (`0x05bf2c -> 0x05bf32`) answers unmapped peer opcodes such as `0x7B` with `LMP_not_accepted` reason `0x19` (`Unknown LMP PDU`).

Two reversible HCD variants in [tools/bcm4345c0_patch/](../tools/bcm4345c0_patch/) and [tools/pi_bcm4345c0_patch.py](../tools/pi_bcm4345c0_patch.py) redirect `[0x0020256c]` into unused Patch Code SRAM at `0x000dc8d8` (immediately after stock `0382`'s final `Write_RAM` block ending at `0x000dc8d8`) and fall through to `0x000d863d` for every other opcode:

- **Build `0384`** (`hci_revision = 0x0180`, 136 bytes at `0x000dc8d8`, output SHA-256 `d8a593cd4c7047b16f7db11f538d928a35d733d6a7f9744520573c11a58d8571`): adds descriptors for `0x73` (9 B), `0x74` (7 B), `0x7B/0x0A` and `0x0B` (6 B), `0x7B/0x17` (3 B) and `0x7B/0x1C` (8 B TX).
- **Build `0385`** (`hci_revision = 0x0181`, 268 bytes at `0x000dc8d8` plus an 8-byte `BL` hook at HCD `0x0d6480`, output SHA-256 `e84fcfeb76c6292761dfecc589f9051482d8eb29bffce41a36a5004c6a636589`): adds 13-byte descriptors for `0x7B/0x15`, `0x16` and `0x1A` (eliminating `0384`'s `09 7b 19` rejection when the earbuds volunteer `0x7B/0x1A`), and preserves the validated inbound ACL/LMP payload header across ROM `0x062364` and logger shift `0x074748` by writing `(header_low, 0xD5)` into diagnostic bytes `30..31` via `[0x0020254c]`. That gives `tools/inspect_pi_lmp.py` exact wire length `header_low >> 3` (`2..17`) on variable-length inbound `0x7B/0x1C` packets instead of guessing from 63-byte diagnostic padding.

Both embedded `.patch` blobs (`PATCH_0384_HEX` and `PATCH_0385_HEX` in [tools/pi_bcm4345c0_patch.py](../tools/pi_bcm4345c0_patch.py)) are compiled from [tools/bcm4345c0_patch/](../tools/bcm4345c0_patch/) with **Zig `0.13.0`** (`zig cc -target thumb-freestanding-eabi -mcpu=cortex_m3`, bundled `clang 18.1.6`; `-Os` for `0384`, `-Oz` for `0385`). CI pins `zig-linux-x86_64-0.13.0.tar.xz` (SHA-256 `d45312e61ebcc48032b77bc4cf7fd6915c11fa16e4aad116b66c9468211230ea`) and runs `--check-embedded` so the embedded hex cannot drift from the C sources without needing a stock HCD image.

```sh
# Rebuild 0384 and 0385 from C with Zig 0.13.0 and check against the embedded hex (no HCD needed)
python3 tools/pi_bcm4345c0_patch.py --check-embedded --compile-with zig

# Inspect patch layout or build 0385 locally from the Pi's stock HCD (no firmware in git)
python3 tools/pi_bcm4345c0_patch.py --dry-run
python3 tools/pi_bcm4345c0_patch.py --variant 0385 --out /tmp/BCM4345C0-ulla-0385.hcd

# Stage in /run via firmware_class.path, run one session, and restore stock 0382
sudo python3 tools/pi_ulla_session.py load --hcd /tmp/BCM4345C0-ulla-0385.hcd
sudo python3 tools/pi_ulla_session.py run --device AA:BB:CC:DD:EE:FF \
    --send-feature-req --send-regulatory --query-bands --pre-band-exchange
sudo python3 tools/pi_ulla_session.py restore
```

## 2. Live over-the-air results on AirPods 5 (`9B47`)

1. **Feature exchange (`0x7B/0x0A -> 0x0B`).** Sending `f6 0a 20 00 00 00` (`hw_tx_len = 6`) returned `f6 0b f6 16 00 c0` in `1.70 ms` (`0xc00016f6`, with bit 5 set in byte 0 and bit 6 set in both byte 0 and byte 3, satisfying `protocol.md` 5.8).
2. **Regulatory input, band-range cycles and empty-intersection detach.** Before any `AAP 0x0029` message, the earbuds' active allowed-band mask remained `0x01` (2.4 GHz only): proposing `0x01` or `0x05` reached `0x73` acceptance, whereas proposing 5 GHz-only masks (`0x02`, `0x04` or `0x06`) caused the earbuds to terminate the link with `LMP_detach` reason `0x90` (`0f 90`, `14.225 ms` after `f6 17 06`), matching `9B47` `ACIB 0x45360 -> 0x29afe` when `(own_mask & peer_mask) == 0`. Sending the eight-slot regulatory frame `04 00 04 00 29 00 06 ff 02 ff ff ff ff ff` (enabling slots 0 and 2) followed by `0x7B/0x15` (`f6 15 20 5b 00 21 01 00 2f 04 00 12 01`) produced nine complete `0385` reply cycles: `0x7B/0x16` (`13` bytes, opening with `20 5b 00`), a `17`-byte five-triple `0x7B/0x1C` with no count byte (stamped `0x8f 0xd5`), and a closing `f7 17 05` (`mask = 0x05`, 2.4 GHz + U-NII-3). Proposing U-NII-3 alone (`f6 17 04`) was then accepted twice with `07 73` and scheduled with `0x74`.
3. **Peripheral role-derived `TID = 1` (`07 73`) on `LMP_accepted(0x73)`.** Across Classic (`AAP 0x0036` mode `0`, where the earbuds volunteer `AAP 0x0052` before `0x0037 / status 0`) and Lite (`mode 1`, where `0x0037 / status 0` arrives without `0x0052`), the Pi acting as Central (`TID = 0`) transmitted `e6 26 0d 44 af 96 00 03 01` (`hw_tx_len = 9`) and the earbuds acting as Peripheral answered **`07 73`** (`LMP_accepted` for `0x73` with **`TID = 1`**). In `9B47` (`ACIB 0x3d1be -> 0x3ad68`), the response builder sets bit 0 from the responder's own link role `(link[0x0e] == 0) ? 1 : 0` rather than echoing the request's `TID`; the earlier offline synthetic harness in [airpods5-classic-replay.md](airpods5-classic-replay.md) had `link[0x0e]` zeroed on its standalone fixture and therefore emitted `06 73`.
4. **Post-`0x74` ceiling on `BCM4345C0`.** Within a few milliseconds of `07 73`, the host read `HCI_Read_Clock` (`0x1407`), computed `(coarse + 40) mod 2^26` with signed correction `+69`, and transmitted 7-byte `LMP 0x74` (`hw_tx_len = 7`). After the scheduled instant, zero target-earbud inbound LMP or ACL frames and no `AAP 0x0041` arrived on that connection; co-board 2.4 GHz Wi-Fi IQ sampling decoded the Pi Bluetooth controller's ordinary BR/EDR Central `POLL` burst at slot `+30` (`+18.75 ms`), confirming that `BCM4345C0` remains on standard BR/EDR and cannot emit Apple's proprietary ULLA physical-layer burst.

## 3. Classic State-0 baseband, hop PRNG, DSP and Apple host boundaries

Follow-up offline execution of Vision Pro M5 `24M372` (`ACIB` SHA-256 `32373dd3...`), AirPods 5 `9B47` (`ACIB` SHA-256 `c40f76a9...`, `SBD1` SHA-256 `ff7287cc...`) and static auditing of macOS 27.0.1 (`26A434`, Apple N1 `t2026macG1`) narrowed four questions adjacent to `0x74`:

- **Five-descriptor Classic State-0 downlink (`tools/vision_classic_baseband.py`).** On `24M372` (`ACIB 0x8b84c -> 0x8a8b2 -> 0x98ae4` and `0x8a962 -> 0x98bdc`), the initial zero-payload downlink queues five descriptors: a fixed preamble template selected by property `0x19f` (`256` bits starting with eight `0x6c` bytes for selector `9`, or `528` bits starting with nine `0x32 0x1d` pairs for selector `10`, both images initializing the RAM default to `10`), a `136`-bit (`17`-byte) DMA header whose bytes `+4..7` hold the first 32 bits of the source's six-byte address in controller memory order (checked by `9B47` `ACIB 0x891c8` against `stream+0x10`), a `168`-unit follow-on segment, a `368`-unit control segment and a `4`-unit end descriptor. Total counted units are `932` (`ceil(932 / 4) = 233` us at 4 Mbit/s) for selector `9` and `1204` (`ceil(1204 / 8) = 151` us at 8 Mbit/s) for selector `10`, or `5460` (`ceil(5460 / 8) = 683` us) with two 240-byte media planes (`bitmap = 3`).
- **32-byte CCM-shaped auxiliary DMA and uplink `0x73` word.** Both ends (`24M372` `ACIB 0x99f40` / `0x99fc4` and `9B47` `ACIB 0x9a30c` / `0x9a37c`) independently build the same 32-byte auxiliary authentication DMA input (`0x49`, 28-bit counter + 6-bit subslot + 3-bit part, 8-byte session context, big-endian 16-bit length from `H[1], H[0]`, `00 0e`, and `H[2:16]`). On the return path (`9B47` `ACIB 0x88aa8 -> 0x98498`, `24M372` `ACIB 0x97314 -> 0x974ca`), the earbud transmits the 48-bit `55 55` / `aa aa` + little-endian `0x73` setup word in mode 6 while the source writes the same 32-bit setup word into `0x52614014`.
- **Hop-selection matrix PRNG and `+69` fine clock offset.** Both `24M372` (`ACIB 0xc140c -> 0x9b9ac`) and `9B47` (`ACIB 0xc0c62 -> 0x9bd78`) seed a five-word PRNG from a symmetric 4x4 byte matrix placing the big-endian 26-bit coarse `target_clock` on the diagonal and the six source address bytes in the upper and lower triangles, XORed with `0x55555555` (independent of the `0x73` setup word). One warm-up draw is discarded. The original Pi model uses the second post-warm-up draw for State 0 (see section 4 for the timing dependency), with `24M372` `ACIB 0x8aa5a..0x8aa72` decrementing the index by 1 when `stream+0x5cb != 0`. On `9B47` (`ACIB 0xc0c0a..0xc0c2e`, `0x702be..0x7032e`), the signed wire halfword of `0x74` (`+69`) enters a fine clock-offset domain with `1250` fine units per `1.25 ms` coarse tick (`1` nominal microsecond per unit). Over-the-air symbol mapping, bit order and hardware CRC/whitening remain open.
- **Media DSP boundary and macOS `26A434` vs visionOS `24M372` host split.** Feeding `720` stereo blocks (`43,200` stereo pairs / `86,400` scalar samples, 16-bit PCM scaled to signed 20-bit across dual 240-byte source DMA banks) through `9B47` `ACIB 0xdad34` and `9B47` AArch64 `SBD1 0x8d218` reconstructed all `86,400` samples bit-identically in offline emulation. Separately, static cross-reference checks across macOS 27.0.1 (`26A434` `bluetoothd` and Apple N1 `t2026macG1` firmware) found zero cross-calls between `BandSwitchManager` (HRB/UBO, `0xFF77..0xFF8E`) and the ULLA message handlers, and confirmed that the N1 command table omits `0xFE4C..0xFE61`, whereas Vision Pro `24M372` routes ULLA to its dedicated `AudioAP1` (`n301w3btulla`) controller (`AAP 0x0037` -> local ACL flow-off -> `0xFE50` -> `0xFE53` / `0xFE54` / `0xFE52`).

### Counting media in the Classic downlink

The two-plane, 240-byte example above uses header bits 16 and 17 both
clear. A fixed overhead of 208 units per plane happens to give the right
answer there. For one such plane it predicts 417 µs, while the `9B47`
receiver returns **419 µs**. These are nominal controller durations.

The source formatter (`24M372` ACIB `0x98bdc`) and receiver timing routine
(`9B47` ACIB `0x89214 -> 0x99960 -> 0x97fac`) agree on the following counts.
Number bits from the low bit of the first DMA header byte. Let `n` be the
12-bit segment length and `c` the population count of the four-bit bitmap.
Round **after** combining the planes.

1. `w = (n + 8) * c`. Bit 16 selects `k = 60` when clear or `80` when set.
   The low 16 bits of the header hold `s = w + 4 * ceil(w / k)`.
2. With bit 16 clear the additional count `e` is zero. With it set,
   `e = 42 * ceil(s / 42)` for bit 17 clear or `21 * ceil(s / 63)` for bit 17 set.
3. Add `8 * (s + e)` to the empty count. Divide by four (selector 9) or eight
   (selector 10), rounding up, to obtain the nominal duration in µs.

| Selector 10, bytes per plane | Planes | Bits 16, 17 | Header size field | Total units | µs |
| ---: | ---: | --- | ---: | ---: | ---: |
| 37 | 2 | 0, 0 | 98 | 1,988 | 249 |
| 37 | 2 | 1, 0 | 98 | 2,996 | 375 |
| 37 | 3 | 1, 1 | 143 | 2,852 | 357 |
| 240 | 1 | 0, 0 | 268 | 3,348 | 419 |
| 240 | 2 | 0, 0 | 532 | 5,460 | 683 |
| 240 | 2 | 1, 0 | 524 | 9,764 | 1,221 |

In an offline source replay, 185 synthetic formatter calls reached the end
descriptor. Summing the count fields of the submitted descriptors matched
the model in all 185, including 158 with a nonempty bitmap. Two other calls
stopped before the end descriptor and are excluded. The first three rows
above are examples from the source replay. The 240-byte timings were also
observed at the receiver's header handler with synthetic input.

To check the receiver calculation independently, use the `acib` component
from the [9B47 asset](airpods5-classic-replay.md#source-material). The
[optional verifier](../tools/verify_classic_duration.py) checks its SHA-256,
then calls just the timing routine with synthetic integer arguments.

```sh
python3 -m pip install unicorn==2.1.4
python3 tools/verify_classic_duration.py /path/to/9B47/acib.bin
```

All 163,840 return values matched across two selectors, 4,096 lengths, five
plane counts and four flag combinations. The function takes the count directly,
so one bitmap per count suffices. Which combinations the sender chooses or a
receiver accepts is a separate question. These counts alone do not identify
an on-air code or a measured transmission time.

## 4. What the first scheduled packet still leaves open

The [December 16 comparison](../evidence/2026-12-16-airpods5-pi-after-acceptance/README.md)
uses Bluetooth monitor records. The checks below are separate **offline**
experiments with `24M372` and `9B47`, synthetic sessions, modeled clocks
and modeled baseband results. They explain two assumptions that a capture
of a working link could test.

### Which draw corresponds to the first transmission?

`select_hop_indices` lists candidates after the warm-up. In one single-ear
replay with target clock 15743 and active indices 10 through 115, the first
two results were 16 and 40. The first source submission used **16**.
In a separate clock-boundary control, the source scheduled 15743 while the
earbud scheduled 15744. The two sides selected 16 and 40 respectively, and
the simulation stopped before delivery. The earbud's catch-up calculation
at `9B47` ACIB `0xc1028` uses the local clock relative to the reservation.
The clock inputs in this comparison were simulated. The example rules out
assuming a fixed draw position across replay conditions. It cannot tell
which channel the physical earbuds used in any of the Pi runs.

### Why a round trip cannot identify the air format

Holding the same five source descriptors and DMA inputs fixed at selector
10 (section 3), five offline encoders produced different 1,204-bit strings.
The table reports bit differences over the whole modeled string relative
to the first row. The last two codes were deliberately constructed controls.

| Candidate bit order | Candidate outer code | Bits differing from the first row |
| --- | --- | ---: |
| LSB first | Reed–Solomon | 0 |
| LSB first | Repetition | 172 |
| MSB first | Reed–Solomon | 530 |
| LSB first | Synthetic QC-LDPC A | 166 |
| LSB first | Synthetic QC-LDPC B | 178 |

Each matching transmitter/receiver model produced a return through the
modeled I/Q path. The six directed mismatches among the first three rows
and the two between the last two rows produced no confirmed round trip.
With the assumed receive-completion result withheld, the first model
also failed to produce a return. A shared assumption can therefore pass a
loopback while leaving the actual serializer and coding unresolved.

These are contributor-reported comparisons. The private firmware inputs
and simulated waveforms are omitted. No row is an Apple reference vector.
An independent output for known inputs on this mode would discriminate
between models. A separate input should then be held back for validation.
