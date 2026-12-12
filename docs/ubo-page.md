# AAP 0x25 and the 5 GHz UBO page

How a host gets AirPods onto a 5 GHz ACL in the Vision Pro design, what is known about the
page's channels, and a tool to test it with a full-duplex SDR. Offsets are build **9B47**
(AirPods Pro 3 / Max 2 / AirPods 5 share the same `acib`, SHA-256 `c40f76a9…`) and Vision Pro
**24M372** `bluetoothd` (`0e4efacb…`) unless stated otherwise. Refs #9.

## 1. AAP 0x25, "start 5G scan"

- Body: `addr[6] | allowedBands u8 | 1 << band u8 | key[16]` [bluetoothd `0x1000cb28c`].
- The address is **LSB-first on the wire**: `bluetoothd` byte-reverses it [`0x1002917ac`] and
  the Pro 3 `rkof` reverses it back when reading the frame [`0x3cd9a`, from the 0x25 case
  `0x79730`].
- The key is chosen by the host (`arc4random_buf(16)` in `bluetoothd`). The buds store
  `(address, key, type 4)`, run the scan setup, and answer with an empty 0x25. An all-zero key
  means "use the stored key" and asserts if none is stored: never send it.
- Measured on a stock Pro 3 from Windows: 0x25 is accepted (empty echo after 78–204 ms), the
  link stays up, and the key is stored apart from the Windows pairing key. For comparison,
  0x36 on the same host is acknowledged and the link drops after about 4.3 s.

## 2. Why 0x25 exists

Per Colorfulshadow's analysis (#9): on Vision Pro, 2.4 GHz runs on the BCM4387 and 5 GHz on a
separate controller (Durant) with its own address. 0x25 makes the buds page-scan in the 5 GHz
band, and Durant then pages them there with vendor `0xFF7B` (mode 2). A single-chip Mac (N1)
instead moves its existing ACL with `0xFF7C` and has no 0x25 builder. After the 5 GHz ACL is
up, the ULLA session still starts with LMP `0x73`/`0x74`, so **0x25 is a route onto a 5 GHz
ACL, not a bypass of 0x73/0x74**.

## 3. Channels and hopping

- Band table: 8 × 7-byte rows at `acib 0x0f52e8` (see [protocol.md](protocol.md) §6.3). UNII-1
  starts at 5150 MHz.
- `acib 0x05c4c8` clamps a UBO page or page scan to 79 channels:
  `max = min(min + 78, upper)`.
- `acib 0x07ed20` loads the Classic hop engine's even/odd register banks (`0x520e4400`,
  `0x520e4680`) with `(band << 7) | (min + ch_79)`.
- With `min = 7` (US), channel `ch_79` is at **5157 + ch_79 MHz, 5157–5235 MHz**. 5236–5245 MHz
  is not used for paging. The UNII-3 `min` is not resolved (the ROM start is 5735 MHz).
- So the page follows the standard Core hop kernel (Vol 2 Part B 2.6). The buds listen on
  f(X) (Y1 = 0, Y2 = 0) in scan phase X and reply 625 µs later on **f'(X)** (Y1 = 1, Y2 = 32),
  a different channel. Both follow from the buds' UAP and LAP. In simulation, f' never equals
  f, and 82 % of replies land more than 8 MHz away.
- The access code is the standard LAP sync word (`acib 0xe0f64`, checked by emulation).
- Scan activity after 0x25: interval 0x800, window 0x12 (1.28 s / 11.25 ms, R1), set with
  vendor `0xFF7E` [`rkof 0x5d926`].

## 4. Testing it: `tools/page_probe.py`

Needs numpy and scipy, a full-duplex AD936x SDR with separate TX and RX LOs, and **a shielded
enclosure or cabled setup**. Do not radiate in UNII-1 in the open.

```
python3 tools/page_probe.py plan --uap <UAP> --lap <LAP>
python3 tools/page_probe.py tx --uap <UAP> --lap <LAP> --window 0 w0.cf32
python3 tools/page_probe.py detect --uap <UAP> --lap <LAP> --window 0 rx.cf32
```

- `plan` groups scan phases into windows: a TX LO near f(X) and an RX LO near f'(X), both half
  a MHz off the channel grid so LO leakage falls between channels. Hold each window about 41 s
  (32 × 1.28 s).
- Use manual RX gain; AGC pumps on the host's own bursts.
- `detect` finds the host's own train in the capture and blanks it, then looks for the buds'
  ID on f'(X) 625 µs after each of ours. `--power-floor` (default 1.25 × median) gates empty
  windows; `--lag-us` gives the train start if TX is not visible in RX.
- Keep UAP, LAP and the `plan` output private; report only whether a `REPLY` appeared, its
  time, X and score. A miss is not evidence that 5 GHz paging is unsupported.

## 5. Open

- Whether the 5 GHz page has ever been answered on air: no hardware result yet.
- How the 0x25 key reaches the State-0 CCM block (`acib 0x9a31c` builds an RFC 3610
  `B_0 || B_1` with a 14-byte AAD; it is not BR/EDR Secure Connections CCM).
- Whether ULLA carries the microphone uplink.
