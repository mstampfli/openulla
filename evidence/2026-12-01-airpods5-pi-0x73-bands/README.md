# AirPods 5 over-the-air LMP 0x73, 0x74 and 0x7B exchanges on patched Pi 4B BCM4345C0

With a reversible RAM patch on the Raspberry Pi 4B's onboard `BCM4345C0` (`0x6119`, stock build `0382` loaded as `0384` and `0385`), the same bonded pair of AirPods 5 (Apple product ID `0x2030`, `AirPods3,8`, firmware `9B47`) answered Apple's link-manager feature, band-range and setup PDUs over the air. These runs answer the open non-Apple `0x73` question in [issue #5](https://github.com/mstampfli/openulla/issues/5) and extend the stock-controller baseline in [2026-11-25-airpods5-pi-ax200](../2026-11-25-airpods5-pi-ax200/README.md).

## Controller patch summary

Stock `0382` (`63,806` bytes, SHA-256 `51c45e77ddad91a19e96dc8fb75295b2087c279940df2634b23baf71b6dea42c`) exposes `VSC_SendLmpPdu` (`0xFC58`) and 63-byte Broadcom LMP vendor diagnostics, but its descriptor selector at `[0x0020256c]` (`0x000d863d`) returns `NULL` for `0x73`, `0x74` and `0x7B`. Build `0384` adds a 136-byte selector in unused Patch Code SRAM `0x000dc8d8`; build `0385` adds descriptors for `0x7B/0x15`, `0x16` and `0x1A` (13 bytes) and stamps the validated inbound ACL/LMP payload header plus `0xD5` into diagnostic bytes `30..31` so variable-length `0x7B/0x1C` packets preserve their wire triple count. Both variants stage in `/run` via `firmware_class.path` without altering `/usr/lib/firmware`. Details and reproduction tools are in [docs/pi-bcm4345c0-lmp.md](../../docs/pi-bcm4345c0-lmp.md).

## Representative runs in `runs.json`

Frame numbers below are one-based physical records in the Linux HCI monitor `btsnoop` files (`datalink 2001`). Raw captures remain private because BlueZ monitor files record pairing link keys and device addresses.

| Build and condition | `0x73` TX → peer reply | Reply latency | `0x74` schedule | Key protocol observation |
| --- | --- | ---: | --- | --- |
| `0384`, Classic `mode=0`, schedule `0x74` | #184 → #185 (`07 73`) | 74.220 ms | #190, `e8 eb 0a 07 00 45 00` | Earbuds emit `AAP 0x0052`, `0x0037 / 0`, then accept Central `TID=0` `e6 ...` with Peripheral `TID=1` `07 73`. |
| `0384`, Classic `mode=0`, omit `0x74` control | #183 → #185 (`07 73`) | 74.224 ms | None sent | Paired control holding the link after `07 73` without scheduling a switch. |
| `0384`, `0x7B` + Lite `mode=1`, schedule `0x74` | #194 → #195 (`07 73`) | 74.221 ms | #200, `e8 2b 03 0c 00 45 00` | `f6 0a 20 00 00 00` (#137) answered in 1.698 ms by `f6 0b f6 16 00 c0` (#138, word `0xc00016f6`); Lite skips `0x0052`. |
| `0384`, 5 GHz-only mask `0x06` before `AAP 0x0029` | Not reached | — | — | `f6 17 06` (#116) disconnects 14.225 ms later with peer `LMP_detach` `0f 90` (#117, HCI reason `0x90`), matching empty band intersection against default `0x01`. |
| `0384`, volunteered `0x7B/0x1A` classification | Not reached | — | — | Peer `f7 1a ...` (#105) triggers local `09 7b 19` (#106, Unknown LMP PDU) before `f6 17 02` disconnects with `0f 90` (#117). |
| `0385`, `AAP 0x0029` + `0x7B/0x15`, 2.4 GHz Classic | #309 → #311 (`07 73`) | 82.952 ms | #326, `e8 27 20 00 00 45 00` | Peer answers `0x15` (#280) with `0x16` (#281), 17-byte five-triple `0x1C` (#282) and closing `f7 17 05` (#283). |
| `0385`, two volunteered `0x7B/0x1A` maps on one ACL | #284 → #285 (`07 73`) | 59.219 ms | #300, `e8 a6 12 00 00 45 00` | Both 13-byte `0x7B/0x1A` maps (#250, #253) are admitted with zero `09 7b 19` refusal; full `0x16 → 0x1C → 0x17` cycle follows. |
| `0385`, U-NII-3-only proposal (`f6 17 04`, 5775 MHz) | #318 → #319 (`07 73`) | 24.208 ms | #334, `e8 e6 36 00 00 45 00` | After `AAP 0x0029` enables mask `0x05`, proposing U-NII-3 alone (`0x04`) is accepted with `07 73` and scheduled. |
| `0385`, U-NII-3-only proposal (`f6 17 04`, 5825 MHz) | #301 → #302 (`07 73`) | 80.458 ms | #317, `e8 65 21 00 00 45 00` | Second independent U-NII-3-only (`0x04`) acceptance and `0x74` schedule after a complete five-triple `0x1C` cycle. |

## Peer band-range tables and post-`0x74` limits

Across nine complete `0385` `0x7B/0x15 → 0x16 → 0x1C → 0x17` query cycles following `AAP 0x0029` (`04 00 04 00 29 00 06 ff 02 ff ff ff ff ff`), every cycle delivered a 13-byte `0x16` (`20 5b 00 21 01 00 2f 04 00 12 01`), a single 17-byte `0x1C` carrying five three-byte `(band, first_channel, length)` triples with no count byte (stamped RX header `0x8f 0xd5`), and a closing 3-byte `f7 17 05` (allowing 2.4 GHz slot 0 and U-NII-3 slot 2). Seven sessions reported triples `(0, 2, 2)`, `(1, 10, 10)`, `(2, 10, 10)`, `(4, 30, 0)`, `(7, 0, 10)`; two reported `(0, 2, 4)`, `(1, 7, 5)`, `(2, 6, 6)`, `(4, 28, 0)`, `(7, 0, 5)`.

Across every session that transmitted `0x74` (2.4 GHz and U-NII-3 proposals alike), zero target-earbud inbound LMP or ACL frames arrived on the monitor after the scheduled switch instant: no `AAP 0x0041` link-ready notification was received and no audio stream (`0x0038` / `0x0039`) opened. Co-board 2412 MHz Wi-Fi IQ sampling around the 2.4 GHz target instant decoded the Pi Bluetooth controller's standard BR/EDR Central `POLL` header 18.75 ms (slot `+30`) after `target_clock`, while no attributable Apple narrowband burst from the earbuds was detected. Note that host-side `HCI_Number_of_Completed_Packets` reflects host-to-controller buffer release rather than over-the-air peer acknowledgement, and matched `L2CAP Echo` probes timed out both with and without `0x74`; neither host metric establishes the earbuds' physical carrier after `target_clock`.

Holders of local Broadcom/Cypress BlueZ monitor captures (stock `0382`, `0384` or `0385`) can verify attribution, hardware TX lengths, cross-TID `07 73` responses, `0x74` schedules and `0385` range cycles offline with:

```sh
python3 tools/inspect_pi_lmp.py "$capture" --peer AA:BB:CC:DD:EE:FF
```
