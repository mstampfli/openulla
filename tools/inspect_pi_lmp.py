"""Read Broadcom/Cypress LMP diagnostics in a BlueZ monitor btsnoop, offline.

Usage: python inspect_pi_lmp.py capture.btsnoop --peer <full-Bluetooth-address>
The JSON omits addresses, link keys and raw packets. A controller TX indication
is local evidence. A matching peer response adds evidence of peer reception.
after_acceptance counts inbound records on the same connection following the
first matched acceptance of a local 0x73, including cases with no 0x74.
None of these observations measures RF. See BlueZ monitor/broadcom.c and OpenULLA
docs/protocol.md sections 5.1, 5.2, 5.3, 5.8, 5.15, 6.2 and 6.5.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
from collections import Counter
from pathlib import Path

HEADER = b"btsnoop\0" + struct.pack(">II", 1, 2001)
RECORD = struct.Struct(">IIIIQ")
BROADCOM_CYPRESS = {15, 305}
FIXED_7B_LENGTHS = {0x0A: 6, 0x0B: 6, 0x15: 13, 0x16: 13, 0x17: 3, 0x1A: 13}
RANGE_PDU_LENGTHS = (5, 8, 11, 14, 17)


def address(value):
    parts = value.replace("-", ":").split(":")
    if len(parts) != 6 or any(not re.fullmatch("[0-9a-fA-F]{2}", p) for p in parts):
        raise argparse.ArgumentTypeError("expected a six-octet Bluetooth address")
    return bytes.fromhex("".join(parts))


def records(data):
    if data[:16] != HEADER:
        raise ValueError("expected BlueZ Linux monitor btsnoop version 1, datalink 2001")
    pos, number = 16, 0
    while pos < len(data):
        number += 1
        if len(data) - pos < RECORD.size:
            raise ValueError(f"short record header at frame {number}")
        original, size, flags, drops, timestamp = RECORD.unpack_from(data, pos)
        pos += RECORD.size
        if original != size or size > len(data) - pos:
            raise ValueError(f"incomplete record at frame {number}")
        if drops:
            raise ValueError(f"capture reports dropped packets at frame {number}")
        yield number, flags >> 16, flags & 0xFFFF, timestamp, data[pos : pos + size]
        pos += size


def is_lmp_diag(body):
    return len(body) == 63 and body[0] in (0, 1)


def decode_7b_length(diag, sent, ext):
    """Determine effective PDU byte length and provenance for an escape 0x7B diagnostic."""
    if sent and 2 <= diag[29] <= 17:
        return diag[29], "tx_queue_item_29", True
    if not sent and diag[31] == 0xD5:
        if (diag[30] & 3) != 3:
            return None, "invalid_stamped_rx_header", False
        rx_len = diag[30] >> 3
        if 2 <= rx_len <= 17:
            return rx_len, "rx_payload_header_0xd5", True
        return None, "out_of_range_stamped_rx_length", False
    if ext in FIXED_7B_LENGTHS:
        return FIXED_7B_LENGTHS[ext], "fixed_opcode_format", False
    return None, "untagged_variable_length_rx", False


def build_range_cycles(events):
    """Group peer 0x7B range advertisements (`0x16 -> 0x1C -> closing 0x17`) in wire order."""
    cycles = []
    current = None
    for event in events:
        if event["direction"] != "peer_rx_at_local":
            continue
        ext = event["ext_opcode"]
        if ext == "0x16" or (ext == "0x1c" and current is None):
            current = {
                "connection_frame": event["connection_frame"],
                "reply_frame": event["frame"] if ext == "0x16" else None,
                "range_frames": [],
                "ranges": [],
                "closing_mask_frame": None,
                "allowed_band_mask": None,
                "length_verified": ext == "0x16" and event["length_verified"],
                "complete": False,
            }
            cycles.append(current)
        if current is None:
            continue
        if event["connection_frame"] != current["connection_frame"]:
            current = None
            continue
        if ext == "0x1c":
            current["range_frames"].append(event["frame"])
            current["ranges"].extend(event.get("ranges", []))
            current["length_verified"] = bool(
                current["length_verified"] and event["length_verified"] and "ranges" in event
            )
        elif ext == "0x17":
            current["closing_mask_frame"] = event["frame"]
            mask = int(event["allowed_band_mask"], 16)
            current["allowed_band_mask"] = event["allowed_band_mask"]
            slots = [r["band"] for r in current["ranges"]]
            covered = sum(1 << s for s in set(slots) if s < 8)
            ordered = slots == sorted(set(slots)) and all(0 <= s < 8 and s != 3 for s in slots)
            current["complete"] = bool(
                current["length_verified"]
                and current["range_frames"]
                and event["length_verified"]
                and ordered
                and not (mask & ~covered)
            )
            current = None
    return cycles


def inspect(path, peer):
    data = path.read_bytes()
    manufacturer, connections, pending, diagnostic_forms = {}, {}, {}, {}
    same_tid_only = {}
    directions, opcodes, coverage = Counter(), Counter(), Counter()
    setup, schedules, responses, matches, role_tid_matches = [], [], [], [], []
    features, masks, ranges, blocks, classifications, cycle_inputs = [], [], [], [], [], []
    detaches, unknown_rejections = [], []
    # Physical connection-complete frame numbers are unique across controllers and
    # handle reuse. Keep timestamps private and leave unfinished windows open.
    windows, accepted_at = {}, {}
    acl_windows, frame, eligible = 0, 0, 0

    for frame, index, op, timestamp, body in records(data):
        links = connections.setdefault(index, {})
        if op in (0, 1, 9):  # new/deleted/closed controller
            links.clear()
            if op in (0, 1):
                manufacturer.pop(index, None)
        if op == 10 and len(body) >= 8:  # Index Info
            manufacturer[index] = int.from_bytes(body[6:8], "little")
        if op == 3 and len(body) >= 2 and body[1] == len(body) - 2:
            if len(body) == 14 and body[0] == 0x0E and body[3:6] == bytes.fromhex("01 10 00"):
                manufacturer[index] = int.from_bytes(body[10:12], "little")
            if len(body) == 6 and body[0] == 0x0E and body[3:6] == bytes.fromhex("03 0c 00"):
                links.clear()
            if len(body) == 13 and body[:3] == bytes.fromhex("03 0b 00"):
                handle = int.from_bytes(body[3:5], "little")
                links.pop(handle, None)
                if body[11] == 1:  # Classic ACL
                    remote = body[5:11][::-1]
                    links[handle] = (remote, frame)
                    acl_windows += remote == peer
            if len(body) == 6 and body[:3] == bytes.fromhex("05 04 00"):
                closed = links.pop(int.from_bytes(body[3:5], "little"), None)
                if closed and closed[1] in windows:
                    opened = closed[1]
                    windows[opened].update(
                        disconnect_frame=frame,
                        disconnect_reason=f"0x{body[5]:02x}",
                        elapsed_us=timestamp - accepted_at[opened],
                    )
        if op == 5:  # BlueZ monitor ACL RX, including fragments
            if len(body) < 4 or int.from_bytes(body[2:4], "little") != len(body) - 4:
                raise ValueError(f"invalid inbound ACL length at frame {frame}")
            link = links.get(int.from_bytes(body[:2], "little") & 0x0FFF)
            if link and link[1] in windows:
                windows[link[1]]["rx_acl_records"] += 1
        if op == 3 and body[:3] == bytes.fromhex("ff 40 b4"):
            diag = body[3:]
        elif op == 11:
            diag = body
        else:
            continue
        if not is_lmp_diag(diag):
            continue
        if manufacturer.get(index) not in BROADCOM_CYPRESS:
            coverage["unverified_controller_diag"] += 1
            continue
        identity = (index, diag)
        previous = diagnostic_forms.get(identity)
        if previous and previous[0] != op and 0 <= timestamp - previous[1] <= 20000:
            diagnostic_forms.pop(identity)
            coverage["mirrored_diagnostic"] += 1
            continue
        diagnostic_forms[identity] = (op, timestamp)
        eligible += 1
        if diag[5:9] != peer[-4:]:
            continue
        candidates = [link for link in links.values() if link[0][-4:] == diag[5:9]]
        if len(candidates) != 1 or candidates[0][0] != peer:
            coverage["unattributed_suffix"] += 1
            for remote, start in candidates:
                if remote == peer and start in windows:
                    windows[start]["ambiguous_diagnostics"] += 1
            continue
        _, opened = candidates[0]
        sent = diag[0] == 0
        direction = "local_tx" if sent else "peer_rx_at_local"
        directions[direction] += 1
        pdu = diag[10 if sent else 13 :]
        opcode, tid = pdu[0] >> 1, pdu[0] & 1
        if opened in windows:
            if not sent:
                windows[opened]["rx_lmp_diagnostics"] += 1
            elif opcode == 0x74:
                windows[opened]["schedule_frames"].append(frame)
        opcodes[f"0x{opcode:02x}"] += 1
        item = dict(frame=frame, connection_frame=opened, direction=direction, tid=tid)
        key = (index, opened, tid)
        if opcode == 0x73:
            hw_len = diag[29] if sent and 1 <= diag[29] <= 17 else None
            entry = dict(
                **item,
                diagnostic_prefix_9_bytes=pdu[:9].hex(" "),
                on_air_length_verified=(hw_len == 9),
            )
            if hw_len is not None:
                entry["hw_tx_len"] = hw_len
            setup.append(entry)
            if sent:
                same_tid_only.pop(key, None)
                same_tid_only.pop((index, opened, tid ^ 1), None)
                pending.setdefault(key, []).append((frame, timestamp))
        elif opcode == 0x74:
            hw_len = diag[29] if sent and 1 <= diag[29] <= 17 else None
            target_clock, correction = struct.unpack_from("<Ih", pdu, 1)
            sched = dict(
                **item,
                diagnostic_prefix_7_bytes=pdu[:7].hex(" "),
                target_clock_26b=f"0x{target_clock & 0x03FFFFFF:07x}",
                correction_s16=correction,
                on_air_length_verified=(hw_len == 7),
            )
            if hw_len is not None:
                sched["hw_tx_len"] = hw_len
            schedules.append(sched)
        elif opcode in (3, 4) and pdu[1] == 0x73:
            item["response"] = "accepted" if opcode == 3 else "not_accepted"
            if opcode == 4:
                item["reason"] = f"0x{pdu[2]:02x}"
            responses.append(item)
            if not sent:
                matched_request = None
                requests = pending.pop(key, []) or same_tid_only.pop(key, [])
                if len(requests) == 1:
                    start, previous_time = requests[0]
                    matched_request = start
                    matches.append(
                        dict(
                            request_frame=start,
                            response_frame=frame,
                            elapsed_us=timestamp - previous_time,
                            tid=tid,
                            response=item["response"],
                        )
                    )
                elif len(requests) > 1:
                    coverage["ambiguous_repeated_requests"] += 1
                else:
                    # On AirPods 5 (9B47), Peripheral replies carry role-derived TID = 1 (`07 73`)
                    # when answering a Central TID = 0 (`e6 ...`) setup request.
                    req_tid = tid ^ 1
                    other_key = (index, opened, req_tid)
                    cross = pending.get(other_key, [])
                    if len(cross) == 1:
                        start, previous_time = cross[0]
                        pending.pop(other_key)
                        # A refusal consumes the proposal under both interpretations.
                        # After a role-TID acceptance, keep the separate same-TID
                        # observation possible until the next proposal (see tests).
                        if opcode == 3:
                            same_tid_only[other_key] = cross
                        matched_request = start
                        role_tid_matches.append(
                            dict(
                                request_frame=start,
                                response_frame=frame,
                                elapsed_us=timestamp - previous_time,
                                request_tid=req_tid,
                                response_tid=tid,
                                response=item["response"],
                            )
                        )
                if opcode == 3 and matched_request is not None and opened not in windows:
                    accepted_at[opened] = timestamp
                    windows[opened] = dict(
                        connection_frame=opened,
                        request_frame=matched_request,
                        accepted_frame=frame,
                        schedule_frames=[],
                        rx_acl_records=0,
                        rx_lmp_diagnostics=0,
                        ambiguous_diagnostics=0,
                        disconnect_frame=None,
                        disconnect_reason=None,
                        elapsed_us=None,
                    )
        elif opcode == 4 and pdu[1] == 0x7B:
            unknown_rejections.append(
                dict(**item, rejected_opcode="0x7b", reason=f"0x{pdu[2]:02x}")
            )
        elif opcode == 7:
            detaches.append(dict(**item, reason=f"0x{pdu[1]:02x}"))
        elif opcode == 0x7B:
            ext = pdu[1]
            eff_len, len_src, len_ok = decode_7b_length(diag, sent, ext)
            if ext in (0x0A, 0x0B) and eff_len == 6:
                features.append(
                    dict(
                        **item,
                        message="request" if ext == 0x0A else "reply",
                        feature_word=f"0x{int.from_bytes(pdu[2:6], 'little'):08x}",
                        length_source=len_src,
                        length_verified=len_ok,
                    )
                )
            elif ext in (0x15, 0x16) and eff_len == 13:
                blocks.append(
                    dict(
                        **item,
                        message="request" if ext == 0x15 else "reply",
                        payload_11_bytes=pdu[2:13].hex(" "),
                        length_source=len_src,
                        length_verified=len_ok,
                    )
                )
                if ext == 0x16:
                    cycle_inputs.append(
                        dict(
                            **item,
                            ext_opcode="0x16",
                            length_verified=len_ok,
                        )
                    )
            elif ext == 0x17 and eff_len == 3:
                mask_entry = dict(
                    **item,
                    allowed_band_mask=f"0x{pdu[2]:02x}",
                    allows_unii_1=bool(pdu[2] & 0x02),
                    allows_unii_3=bool(pdu[2] & 0x04),
                    length_source=len_src,
                    length_verified=len_ok,
                )
                masks.append(mask_entry)
                cycle_inputs.append(dict(**mask_entry, ext_opcode="0x17"))
            elif ext == 0x1A and eff_len == 13:
                classifications.append(
                    dict(
                        **item,
                        table_selector=pdu[2],
                        map_10_bytes=pdu[3:13].hex(" "),
                        length_source=len_src,
                        length_verified=len_ok,
                    )
                )
            elif ext == 0x1C:
                range_entry = dict(
                    **item,
                    effective_length=eff_len,
                    length_source=len_src,
                    length_verified=len_ok,
                )
                if eff_len in RANGE_PDU_LENGTHS:
                    parsed_ranges = [
                        dict(band=pdu[pos], start=pdu[pos + 1], length=pdu[pos + 2])
                        for pos in range(2, eff_len, 3)
                    ]
                    range_entry["ranges"] = parsed_ranges
                else:
                    coverage["undecoded_0x1c_length"] += 1
                ranges.append(range_entry)
                cycle_inputs.append(dict(**range_entry, ext_opcode="0x1c"))
    if directions:
        visibility = "target_lmp_diagnostics_present"
    elif eligible:
        visibility = "no_uniquely_attributed_target_lmp_diagnostics"
    else:
        visibility = "no_usable_broadcom_lmp_diagnostics"
    return dict(
        sha256=hashlib.sha256(data).hexdigest(),
        records=frame,
        captured_peer_acl_connections=acl_windows,
        visibility=visibility,
        broadcom_lmp_diagnostics=eligible,
        attributed_by_direction=dict(directions),
        attributed_opcodes=dict(sorted(opcodes.items())),
        coverage_notes=dict(coverage),
        setup_0x73=setup,
        schedules_0x74=schedules,
        responses_referencing_0x73=responses,
        matched_peer_responses_to_local_0x73=matches,
        role_tid_peer_responses_to_local_0x73=role_tid_matches,
        after_acceptance=list(windows.values()),
        apple_feature_exchange=features,
        band_block_exchange=blocks,
        advertised_band_masks=masks,
        advertised_band_ranges=ranges,
        range_advertisement_cycles=build_range_cycles(cycle_inputs),
        channel_classifications=classifications,
        unknown_0x7b_rejections=unknown_rejections,
        detach_reasons=detaches,
        lmp_length_source=(
            "local_tx uses BCM queue item[29] when non-zero; peer_rx uses 0385 0xd5 "
            "header stamp at diag[30:32] when present, else fixed opcode length"
        ),
        rf_frequency_observable=False,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--peer", required=True, type=address)
    args = parser.parse_args()
    try:
        result = inspect(args.capture, args.peer)
    except (OSError, ValueError) as exc:
        parser.exit(2, f"capture error: {exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
