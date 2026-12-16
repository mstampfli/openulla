# AirPods 5 on a Pi 4B after setup acceptance

**Silence on the Bluetooth monitor cannot distinguish the two cases.** After
the earbuds accepted `0x73`, we saw no further inbound ACL data or attributable
LMP diagnostics on that connection. This also held in eight captures with no
local `0x74` schedule. The last positive peer observation in all 33 windows
was `07 73`.

| Local `0x74` TX diagnostic after acceptance | Connections | Time from acceptance to disconnect | Inbound ACL records | Inbound LMP diagnostics |
| --- | ---: | ---: | ---: | ---: |
| Present | 25 | 7.844113 to 14.727966 s | 0 | 0 |
| Absent | 8 | 2.571250 to 13.979245 s | 0 | 0 |

## How to read the comparison

The [frame index](windows.csv) covers one bonded pair of AirPods 5
(`0x2030`, `9B47`) and a Raspberry Pi 4B with
[BCM4345C0 builds 0384 and 0385](../../docs/pi-bcm4345c0-lmp.md).
The source set was 40 distinct BlueZ session captures from November 30
through December 16, 2026. Two rehearsal captures and overlapping whole-run
logs were excluded. Seven of the 40 lacked a matched acceptance and have no
row. Seven **of the 33 rows** also occur in the
[earlier nine-file index](../2026-12-01-airpods5-pi-0x73-bands/runs.json)
(six scheduled, one unscheduled). Join by SHA-256 to avoid counting them twice.

Each row starts with a local setup request and a matched inbound `07 73`.
Counting starts **after** the acceptance and stops **before** the matching
HCI Disconnection Complete (reason `0x16` throughout). This gives both groups
the same anchor. `elapsed_us` is the difference between those two monitor
timestamps. The interval includes host cleanup. It is not a measured radio
timeout. The groups include different modes, bands, host actions and observation
lengths. They do not measure a success probability or the effect of sending
`0x74`.

- Frame numbers are one-based physical records in a Linux monitor btsnoop
  (datalink 2001). `records` counts the entire file. A blank `schedule_frame`
  means no local schedule TX diagnostic. The contributor also checked the
  host command records and found no matching schedule submission in those
  eight intervals.
- ACL RX counts monitor records, including fragments, by controller and active
  handle. LMP counts use the diagnostic direction and the peer suffix matched
  to a unique open Classic link. No same-suffix ambiguity was observed inside
  the windows. The files reported no dropped records. The monitor cannot
  account for packets the controller never reports.
- A local TX indication, HCI buffer release or local disconnect cannot
  establish what mode the peer entered. The absence of inbound ACL data
  also leaves no AAP link-ready message (`0x0041`) in these intervals.

## One later run with a separate Wi-Fi sample buffer

In the December 16 capture (`c3163fc6171e…`, 207 records), the two earbuds
were worn. Times below are relative to the **local** `0x74` TX diagnostic,
which is 7.046 ms after the CSV window begins.

| Frame | Relative ms | Observation |
| ---: | ---: | --- |
| 162 | −281.146 | Host AAP start (`0x36`) |
| 164 | −246.068 | Inbound AAP `0x52` |
| 165 | −87.313 | Inbound AAP `0x37` with status zero |
| 173 | −36.250 | Local `0x73` TX diagnostic |
| 174 | −7.046 | Inbound `07 73` |
| 187 | −2.794 | Host submits `0x74` |
| 189 | 0 | Local `0x74` TX diagnostic |
| 190 | +5231.896 | Host requests AAP stop (`0x3c`) |
| 201 | +9309.458 | Local disconnect completes |

Frames 189 and 190 are adjacent. The host never sent a stream-start request.
A separate local clock on the Pi's Wi-Fi chip recorded one finite playback
gate of 153 µs. Four full template RAM readbacks matched the 24,404-byte
input (6,101 complex samples at 40 MS/s). The input was a fixed, synthetic
single-ear candidate. Its session context and counter were not derived from
this connection. The gate duration follows the configured buffer length.

These are contributor measurements of **local state**. Neither transmitted
I/Q nor a private 5 GHz reply was independently sampled. This run cannot
confirm a radiated waveform, channel alignment, successful reception or
rejection of the candidate. A matched reference from a working link remains
necessary to compare air formats.

## Checking a private capture

```sh
python3 tools/inspect_pi_lmp.py "$capture" --peer "$peer"
```

Read `after_acceptance` alongside `sha256` and `records`. The tool reports
the first matched acceptance per connection, including same-TID cases for
other captures. `schedule_frames` is a list. Every row here has zero or one
entry. A null disconnect or elapsed time means the window is incomplete.
Do not count such windows as complete negative observations.

Only the frame index is public. The hashes identify the private files and
permit overlap checks. They do not make a capture independently replayable.
The monitor files, device identifiers, firmware, radio samples and local logs
stay with the contributor.
