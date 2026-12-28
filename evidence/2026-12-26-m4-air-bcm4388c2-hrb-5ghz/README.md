# M4 MacBook Air / `BCM_4388C2`: live `HRB` switch to 5 GHz `U-NII-3`, `HandsfreeAoS`, `0xFDDC` eSCO, boot-time VSCs, and `bluetoothd` opcode tables

Observed on 2026-12-26 and 2026-12-27 on an M4 MacBook Air 13" (`Mac16,12`,
`Z1CX002CLCI/A`, `BCGA3240`) running macOS `26.7.5` (`25G450`) with a Broadcom
`BCM_4388C2` controller (PCIe, PID `0x4A41`, firmware `23.7.243.1965`), paired
with USB-C AirPods Pro 2 (PID `0x2024`, firmware `9B47`, country code `CL`).

This report, the static `/usr/sbin/bluetoothd` disassembly, and the packet-capture
parsing scripts were produced with assistance from **Antigravity (`agy`)**.

See [summary.json](summary.json) for structured counts and tables, and the
[evidence policy and validation notes](../README.md) for privacy and
interpretation limits. No raw traces, device addresses, names, serial numbers,
phone numbers, keys, or system logs are included.

## Sources of evidence (kept separate)

1. **Private `PacketLogger` CLI capture #1 (2026-12-26):** disconnect, reconnect,
   eSCO setup/teardown, and live `ISM -> HRB` 5 GHz `U-NII-3` switch with
   Broadcom `0xB4` LMP diagnostics (`1,235,771` bytes, SHA-256
   `764a4d61c30592555c12e0b5156ead0cef9cdc75b7aab9d9bf6b930da05b4550`,
   `7,985` HCI records, `430.314 s` span).
2. **Private `PacketLogger` CLI capture #2 (2026-12-27):** started before
   Bluetooth was switched on; spans boot-time `HRB` VSCs, Game Mode on/off,
   2.4 GHz mic opening, Game Mode with mic open (`HandsfreeAoS`), and a
   negative GarageBand test (`1,672,975` bytes, SHA-256
   `c51d70b86eea5e744cf2c52d072fc74cddcf0ee6e126c934b321cc6aaa13ae07`,
   `14,817` HCI records, `754.224 s` span).
3. **Live unified-log observations** (`com.apple.bluetooth`,
   `Server.BandSwitchManager`, `Server.Core`, `Server.Audio`,
   `Server.Handsfree`, `Stack.HandsfreeAoS`).
4. **Static analysis of `/usr/sbin/bluetoothd` (`arm64e` slice, macOS `26.7.5`).**

Both captures were taken with
`sudo /Applications/PacketLogger.app/Contents/Resources/packetlogger convert -b -o hrb.pklg`
after Apple's Bluetooth logging profile was installed on the Mac.

## 1. Wire capture #2: boot-time `HRB` VSCs (2026-12-27)

Within 0.6 s of Bluetooth being switched on, all four configuration commands
appeared on the wire and returned `Command Complete` status `0x00`:

```text
+0.489s CMD 0xFE50 (1B):  01                                                       -> CC 0x00  (HRBControl)
+0.504s CMD 0xFE51 (1B):  05                                                       -> CC 0x00  (HRBAllowedBands)
+0.523s CMD 0xFE5C (1B):  01                                                       -> CC 0x00  (HRBClassificationBands)
+0.538s CMD 0xFE7D (19B): 06 01 0c 05 02 08 06 04 1c 00 05 00 00 06 00 00 07 00 05 -> CC 0x00  (HRBSetBandEdges: 6 triples)
+0.571s CMD 0xFE51 (1B):  05                                                       -> CC 0x00
+0.588s CMD 0xFE7D (19B): 06 01 0c 05 02 08 06 04 1c 00 05 00 00 06 00 00 07 00 05 -> CC 0x00
```

## 2. Wire capture #2: Game Mode with AirPods microphone open

- **Still switches to 5 GHz `U-NII-3`:** yes (`+374.025s` on handle `0x000c`:
  `0xFE5C(05)` -> `VSE 0xFA(05)` -> `0xFE57(0c 00 02)` -> `VSE 0xFB(0c 00 04)`,
  reported `112 ms`).
- **Voice link does *not* stay eSCO on 2.4 GHz:** the `2.4 GHz` eSCO handle
  (`0x0106`) is disconnected before the switch (`+373.477s`,
  `DiscComplete reason=0x16`), and `eSCO scheduled pkts` drops to `0`.
- **Voice moves to `HandsfreeAoS` (`AAC-ELD-Stereo48K-10ms`, `48000 Hz`) over L2CAP:**
  - Before Game Mode (2.4 GHz eSCO): `setAudioCodec updateStereoCodec 0, inputCodecID 0 callcodec 128 AoS 0` -> `stereoCodecID 128, AAC-ELD-Stereo, sampleRate 24000`
  - Entering Game Mode: `updateStereoCodec 1, inputCodecID 130 callcodec 128 AoS 0` -> `updateStereoCodec 0, inputCodecID 0 callcodec 130 AoS 1` -> `stereoCodecID 130, AAC-ELD-Stereo48K-10ms, sampleRate 48000`
  - Active mic telemetry on `U-NII-3`: `AudioInput: 200`, `Received SCO count = 66–67`, `eSCO scheduled pkts = 0`, noise floor `(-104, -104, -103) dBm`.
- **Exiting Game Mode (`+377.027s`):** `0xFE5C(01)` -> `VSE 0xFA(01)` ->
  `0xFE57(0c 00 00)` -> `VSE 0xFB(0c 00 01)` (`2.4 GHz`, `188 ms`), while
  keeping `HandsfreeAoS` active (`eSCO scheduled pkts = 0`, `AudioInput: 200`).

## 3. Wire capture #2: 2.4 GHz microphone opening in detail (`0xFDDC`)

No standard `0x0428` / `0x043D` synchronous setup command was sent. macOS
uses vendor **`0xFDDC` (18 bytes)** (observed identically four times across
handles `0x000b`, `0x000c`, and `0x000e` in capture #2, plus twice in capture #1):

```text
+63.458s  CMD 0xFDDC (18B): 0b 00  80 3e 00 00  80 3e 00 00  17 00  63 00  01  c0 3e  00
+63.822s  EVT 0x2C:         00  06 01  <BD_ADDR>  02  18  06  f0 00  f0 00  03
```

Decoded little-endian fields:
- **`0xFDDC`:** `handle=0x000b/0x000c/0x000e`, `tx_bw=16000 B/s` (`128 kbps`),
  `rx_bw=16000 B/s` (`128 kbps`), `max_latency=23 ms` (`0x0017`),
  `voice_setting=0x0063` (Transparent), `retx_effort=0x01`,
  `packet_type=0x3EC0`, trailing `0x00`.
- **`SyncConnComplete (0x2C)`:** `status=0x00`, `handle=0x0106`,
  `link_type=0x02` (`eSCO`), `tx_interval=24` slots (`15.0 ms`),
  `retx_window=6` slots (`3.75 ms`), `rx_pkt_len=240 B`, `tx_pkt_len=240 B`,
  `air_mode=0x03` (Transparent).
- **Directionality:** symmetric `240 B / 15.0 ms` (`128 kbps`) Transparent
  eSCO in both directions (`4,324` SCO TX / `4,878` SCO RX records in capture
  #2). `bluetoothd` logs `callcodec 128`, `stereoCodecID 128, new codec
  AAC-ELD-Stereo sampleRate 24000`, and `Creating HF SendThread: HCI 240
  length, OTA interval 15000 us, 240 bytes`.
- Surrounding vendor commands: `0xFDDB (6B): <handle> 18 cc 3f 00` before
  setup (`00 00` on teardown), `0xFDDD (4B): <handle> 9d 01` after
  `SyncConnComplete` (`00 00` on teardown), and
  `0xFD02 (5B): 00 02 00 <handle> 00` (`CC 0x00`) on teardown.

## 4. Wire capture #1: live `ISM -> HRB` switch and `0xB4` LMP diagnostics (2026-12-26)

```text
+416.218s CMD 0xFD02 (5B):  00 02 00 0b 00             -> CC status 0x00
+416.294s CMD 0xFC30 (21B): 0b 00 18 00 14 08 01 00 00 0c 05 01 00 00 00 d0 02 00 00 02 00
+416.526s CMD 0xFC33 (3B):  0b 00 01
+416.863s CMD 0xFDDD (4B):  0b 00 9d 01                -> CC status 0x00
+416.868s CMD 0xFE5C (1B):  05                         -> CC status 0x00
+416.871s EVT VSE 0xFA:     ff 02 fa 05
+416.871s CMD 0xFCE2 (10B): 15 00 00 00 0b 00 01 06 00 83 -> CC status 0x00
+416.875s CMD 0xFE57 (3B):  0b 00 02                   -> CC status 0x00
+416.879s CMD 0xFE2D (20B): 03 0b 00 02 00 06 00 07 2d c2 81 00 01 06 00 07 2d c2 ba 00 -> CC status 0x00
+416.987s EVT VSE 0xFB:     ff 04 fb 0b 00 04
+427.197s CMD 0xFE5C (1B):  01                         -> CC status 0x00
```

Selected Broadcom `0xB4` LMP diagnostics (`90` Apple `0x7B` frames; **`0` `0x73`/`0x74` frames**; 4-byte BD_ADDR header redacted):
- `0x7B/0x0A` TX `fe 19` -> `0x7B/0x0B` RX `f6 16 00 c0` (`0xc00016f6`)
- `0x7B/0x15` TX `21 05 00 20 09 00 22 03` -> `0x7B/0x16` RX `20 5b 00 21 01 00 2f 04 00 12 01`
- `0x7B/0x1C` RX `00 02 02 01 0a 0a 02 0a 0a 04 1e 00 07 00 0a` and host-sent TX on reconnect `01 0c 05 02 08 06 04 1c 00 07 00 05`
- `0x7B/0x0D` `02` -> `LMP_accepted_ext` + `0x7B/0x0C: 18`; `0x7B/0x0D` `01` -> `0x7B/0x0C: 11`
- `0x7B/0x1F` `00 08 00 18 00 01 00 00 08 14 01` -> `LMP_accepted_ext` + `0x7B/0x21: 06 ff` / `0x7B/0x20: 06 14`
- `0x7B/0x19` `01 40 06 80 bb 01` (2.4 GHz) -> `01 40 06 80 bb 05` (at `0xFE57`)
- Post-switch `0x7B/0x18` TX `e8 94 00 00 49 98 1f 57 08` -> `0x7B/0x1A` RX `00 57 55 d5 57 55 55 55 55 7d fd`
- `0x7B/0x0E` TX `02` -> `0x7B/0x0F` RX `2a 0a`

## 5. Codec, bitrate, latency, and trigger summary (no lossless)

- **Trigger:** entering full screen in `Moonlight.app`
  (`LSApplicationCategoryType = public.app-category.games`,
  `LSSupportsGameMode = true`) set `fConsoleGameModeOn=1` (while `fGameModeOn`
  remained `0`), which flipped `AoS State` from `0` to `1`.
- **Negative trigger — GarageBand (capture #2, `23:22:55–23:24:03`):** opening
  GarageBand, switching output/input to AirPods, and quitting produced **zero**
  `0xFE57` switches, never logged `fGarageBandOn=1`, stayed on 2.4 GHz eSCO
  (`0xFDDC` twice on handle `0x000e`), and logged `HRB conditions are not met`.

| Mode | Codec | Sample Rate | Framing / Packet | Max Bitrate |
| --- | --- | --- | --- | --- |
| Playback only (A2DP, 2.4 or 5 GHz) | `AAC-ELD` | `48 kHz` | `3 × (2+320) B = 966 B` / `30 ms` | `256 kbps` VBR max |
| Normal mic open (2.4 GHz eSCO) | `AAC-ELD-Stereo` | `24 kHz` | `240 B` / `15 ms` | `128 kbps` |
| Game Mode + mic open (5 GHz `HandsfreeAoS`) | `AAC-ELD-Stereo48K-10ms` | `48 kHz` | `240 B` / `10 ms` | `192 kbps` |

- Jitter buffer (`AACP cmd 0x0B`): `150 ms` -> `30 ms`; flush timeout:
  `200 ms` -> `60 ms`.
- `CBDevice`: `Freq 2.4, Ch 39` -> `Freq 5, Ch 37`, keeping `AStS A2DP`.
- Link quality: `ReTx 12.1%–50.0%` (`TxPwr 5–8 dBm`, noise `{-90, -89, -84} dBm`
  on 24–39 ch) on 2.4 GHz -> `ReTx 0.0%–1.4%` (`TxPwr 2 dBm`, noise
  `{-104, -103, -101} dBm` on 126 ch) on 5 GHz `U-NII-3`.
- Steady-state `UNII-3` AFH map: `FF FF FF FF FF FF FF FF FF 7F` (79 ch):
  `5743–5758` MHz (16 ch) and `5772–5834` MHz (63 ch), 13 MHz gap at
  `5759–5771` MHz.
- A2DP audio payloads do not appear as HCI ACL TX packets after the switch,
  consistent with the PCIe `PipeMgr` nexus path (`outMTU=2570 No ERTM HDR=1`).

## 6. Static `/usr/sbin/bluetoothd` opcode tables and gate

`/usr/sbin/bluetoothd` (`arm64e`, macOS `26.7.5`) implements separate Broadcom
(`_BCM_HRB*`, `bcm_vsc.c`) and ACI/N1 (`_ACI_HRB*`, `aci_vsc.c`) tables using
`(raw | 0xFC00) & 0xFFFF` at `0x1001ed844`.

| Command | `_BCM_HRB*` (Broadcom) | `_ACI_HRB*` (ACI / N1) | Confirmed on wire? | `openulla` (H2 earbud firmware) |
| --- | --- | --- | --- | --- |
| `HRBControl` | `0xFE50` (1 B) | `0xFF77` | **Yes** (`01`) | `0xFE50` is 7 B `ULLA_SETUP` |
| `HRBAllowedBands` | `0xFE51` (1 B) | `0xFF79` | **Yes** (`05`) | `0xFE51` is `ULLA_SECOND` |
| `HRBCreateConnection` | `0xFE56` | `0xFF7B` | No | — |
| `HRBChangeConnectionBand` | `0xFE57` (3 B) | `0xFF7C` | **Yes** (`<h> 02` / `<h> 00`) | `0xFE57` is `STREAM_DMA_ADDRESS` |
| `HRBWriteScanEnable` | `0xFE58` (2 B) | `0xFF7D` | No | `0xFE58` is `STREAM_STOP` |
| `HRBWritePageScanActivity` | `0xFE59` | `0xFF7E` | No | — |
| `HRBReadAFHChannelMap` | `0xFE5A` | `0xFF7F` | No | — |
| `HRBClassificationBands` | `0xFE5C` (1 B) | `0xFF7A` | **Yes** (`05` / `01`) | — |
| `HRBReadEnhancedTransmitPowerLevel` | `0xFE5D` | `0xFF78` | No | — |
| `HRBSetAFHHostChannelClassification` | `0xFE5E` | `0xFF80` | No | — |
| `HRBLimitChannelMap` | `0xFE6D` | `0xFFA9` | No | — |
| `HRBSetBandEdges` | `0xFE7D` (19 B) | `0xFF8E` | **Yes** (6 triples) | — |

In `BT::BandSwitchManager::BSMHRBEnablementConditionsMet()` (`0x1002e3b24`),
`AoS State` (`dev+0x5b4`) `!= 0` is required even when `forceHRB` is set, and
`Wi-Fi BW GT Max` (`this+0x90`) is printed in the state dump but not checked.

## Limits

- Neither capture shows Vision Pro's 20-bit / 48 kHz lossless `ULLA` mode, and
  zero `0x73`/`0x74` frames appeared in either capture.
- Over-the-air RF format, hopping sequence, and payload encryption remain
  unmeasured.
- Raw `.pklg` traces and system logs remain private and are not included.
