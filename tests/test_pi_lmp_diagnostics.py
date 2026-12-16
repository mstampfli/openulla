"""Check attribution on synthetic BlueZ monitor files, including 0384/0385 diagnostics."""

import inspect_pi_lmp as diag
import pytest


def _pack_stream(messages, drop_last=False):
    data = bytearray(diag.HEADER)
    for n, (op, body) in enumerate(messages):
        drops = int(drop_last and n + 1 == len(messages))
        data.extend(diag.RECORD.pack(len(body), len(body), op, drops, n * 100))
        data.extend(body)
    return bytes(data)


def test_reply_requires_the_right_connection_and_transaction(tmp_path):
    peer = bytes(range(6))
    other = bytes((9, 8)) + peer[-4:]
    info = b"\0" * 6 + (305).to_bytes(2, "little")

    def connection(remote, handle):
        return b"\x03\x0b\x00" + bytes((handle, 0)) + remote[::-1] + b"\x01\x00"

    def diagnostic(sent, pdu):
        body = bytearray(63)
        body[0] = 0 if sent else 1
        body[5:9] = peer[-4:]
        offset = 10 if sent else 13
        body[offset : offset + len(pdu)] = pdu
        return bytes(body)

    setup = diagnostic(True, bytes.fromhex("e6 26 0d 44 af 96 00 03 01"))
    accept = diagnostic(False, bytes.fromhex("06 73"))
    messages = [
        (10, info),
        (11, setup),  # the ACL has not opened
        (3, connection(peer, 1)),
        (11, setup),
        (3, b"\xff\x40\xb4" + setup),  # mirrored record
        (11, diagnostic(False, bytes.fromhex("07 73"))),  # other TID
        (11, accept),
        (3, connection(other, 2)),
        (11, setup),  # ambiguous four-byte suffix
    ]
    path = tmp_path / "synthetic.btsnoop"
    path.write_bytes(_pack_stream(messages))
    result = diag.inspect(path, peer)
    assert [p["frame"] for p in result["setup_0x73"]] == [4]
    assert not result["setup_0x73"][0]["on_air_length_verified"]
    assert result["coverage_notes"] == {"unattributed_suffix": 2, "mirrored_diagnostic": 1}
    assert result["after_acceptance"][0]["ambiguous_diagnostics"] == 1
    assert result["matched_peer_responses_to_local_0x73"] == [
        {
            "request_frame": 4,
            "response_frame": 7,
            "elapsed_us": 300,
            "tid": 0,
            "response": "accepted",
        }
    ]


def test_0384_hw_tx_length_role_tid_reply_and_0x74_schedule(tmp_path):
    peer = bytes((0x11, 0x22, 0x33, 0x44, 0x55, 0x66))
    info = b"\0" * 6 + (305).to_bytes(2, "little")
    conn = b"\x03\x0b\x00\x0c\x00" + peer[::-1] + b"\x01\x01"

    def tx_diag(pdu):
        body = bytearray(63)
        body[0] = 0
        body[5:9] = peer[-4:]
        body[10 : 10 + len(pdu)] = pdu
        body[29] = len(pdu)
        return bytes(body)

    def rx_diag(pdu):
        body = bytearray(63)
        body[0] = 1
        body[5:9] = peer[-4:]
        body[13 : 13 + len(pdu)] = pdu
        return bytes(body)

    messages = [
        (10, info),
        (3, conn),
        (11, tx_diag(bytes.fromhex("f6 0a 20 00 00 00"))),
        (11, rx_diag(bytes.fromhex("f6 0b f6 16 00 c0"))),
        (11, rx_diag(bytes.fromhex("f7 1a 00 55 55 d5 57 55 55 55 55 55 55"))),
        (11, tx_diag(bytes.fromhex("09 7b 19"))),
        (11, tx_diag(bytes.fromhex("e6 26 0d 44 af 96 00 03 01"))),
        (11, rx_diag(bytes.fromhex("07 73"))),
        (11, tx_diag(bytes.fromhex("e8 eb 0a 07 00 45 00"))),
        (11, rx_diag(bytes.fromhex("0f 90"))),
    ]
    path = tmp_path / "live_0384.btsnoop"
    path.write_bytes(_pack_stream(messages))
    result = diag.inspect(path, peer)

    assert result["setup_0x73"][0]["on_air_length_verified"] is True
    assert result["setup_0x73"][0]["hw_tx_len"] == 9
    assert result["matched_peer_responses_to_local_0x73"] == []
    assert result["role_tid_peer_responses_to_local_0x73"] == [
        {
            "request_frame": 7,
            "response_frame": 8,
            "elapsed_us": 100,
            "request_tid": 0,
            "response_tid": 1,
            "response": "accepted",
        }
    ]
    assert result["schedules_0x74"] == [
        {
            "frame": 9,
            "connection_frame": 2,
            "direction": "local_tx",
            "tid": 0,
            "diagnostic_prefix_7_bytes": "e8 eb 0a 07 00 45 00",
            "target_clock_26b": "0x0070aeb",
            "correction_s16": 69,
            "on_air_length_verified": True,
            "hw_tx_len": 7,
        }
    ]
    assert result["apple_feature_exchange"][1]["feature_word"] == "0xc00016f6"
    assert result["unknown_0x7b_rejections"][0]["reason"] == "0x19"
    assert result["detach_reasons"][0]["reason"] == "0x90"
    (window,) = result["after_acceptance"]
    assert window["accepted_frame"] == 8
    assert window["schedule_frames"] == [9]
    assert window["rx_lmp_diagnostics"] == 1
    assert window["disconnect_frame"] is None
    assert window["elapsed_us"] is None


def _window_diag(peer, tx, pdu):
    body = bytearray(63)
    body[0] = 0 if tx else 1
    body[5:9] = peer[-4:]
    offset = 10 if tx else 13
    body[offset : offset + len(pdu)] = bytes(pdu)
    return bytes(body)


def test_after_acceptance_separates_connections_and_counts_inbound_only(tmp_path):
    peer = bytes(range(6))
    info = b"\0" * 6 + (305).to_bytes(2, "little")
    conn = b"\x03\x0b\x00\x0c\x00" + peer[::-1] + b"\x01\x00"
    disconnect = b"\x05\x04\x00\x0c\x00\x16"
    acl = b"\x0c\x20\x04\x00\x00\x00\x01\x00"

    setup = _window_diag(peer, True, [0xE6])
    accept = _window_diag(peer, False, [0x06, 0x73])
    inbound = _window_diag(peer, False, [0x0F, 0x90])
    messages = [
        (10, info), (3, conn), (5, acl), (11, setup), (11, accept),
        (4, acl),  # outbound
        (5, b"\x0d" + acl[1:]),  # another handle
        (0x10005, acl), (0x10003, disconnect),  # another controller
        (5, acl), (5, b"\x0c\x10" + acl[2:]),  # includes a continuation
        (11, inbound), (3, b"\xff\x40\xb4" + inbound),  # mirrored diagnostic
        (3, disconnect), (5, acl),
        (3, conn), (11, setup), (11, accept), (3, disconnect),  # same handle reused
        (3, conn), (11, accept),  # no local request
        (11, setup), (11, _window_diag(peer, False, [0x08, 0x73, 0x19])),  # refusal
    ]
    path = tmp_path / "windows.btsnoop"
    path.write_bytes(_pack_stream(messages))
    first, second = diag.inspect(path, peer)["after_acceptance"]
    assert first == {
        "connection_frame": 2, "request_frame": 4, "accepted_frame": 5,
        "schedule_frames": [], "rx_acl_records": 2, "rx_lmp_diagnostics": 1,
        "ambiguous_diagnostics": 0, "disconnect_frame": 14,
        "disconnect_reason": "0x16", "elapsed_us": 900,
    }
    assert second["connection_frame"] == 16
    assert second["accepted_frame"] == 18
    assert second["rx_acl_records"] == second["rx_lmp_diagnostics"] == 0
    assert second["disconnect_frame"] == 19

    # A reset invalidates the old handle. Its later disconnect cannot close this window.
    reset = b"\x0e\x04\x01\x03\x0c\x00"
    path.write_bytes(_pack_stream([*messages[:5], (3, reset), (5, acl), (3, disconnect)]))
    (window,) = diag.inspect(path, peer)["after_acceptance"]
    assert window["disconnect_frame"] is None
    assert window["rx_acl_records"] == 0

    path.write_bytes(_pack_stream([*messages[:5], (5, acl[:-1])]))
    with pytest.raises(ValueError, match="inbound ACL length"):
        diag.inspect(path, peer)


@pytest.mark.parametrize("reply_tid", [0, 1])
def test_role_tid_refusal_requires_a_new_proposal(tmp_path, reply_tid):
    peer = bytes(range(6))
    info = b"\0" * 6 + (305).to_bytes(2, "little")
    conn = b"\x03\x0b\x00\x01\x00" + peer[::-1] + b"\x01\x00"

    setup = (11, _window_diag(peer, True, [0xE6]))
    refused = (11, _window_diag(peer, False, [0x09, 0x73, 0x19]))
    accept = (11, _window_diag(peer, False, [0x06 | reply_tid, 0x73]))
    prefix = [(10, info), (3, conn), setup, refused]
    path = tmp_path / "retry.btsnoop"
    path.write_bytes(_pack_stream([*prefix, accept]))
    result = diag.inspect(path, peer)
    assert result["after_acceptance"] == []
    assert result["matched_peer_responses_to_local_0x73"] == []
    assert len(result["role_tid_peer_responses_to_local_0x73"]) == 1

    path.write_bytes(_pack_stream([*prefix, setup, accept]))
    (window,) = diag.inspect(path, peer)["after_acceptance"]
    assert (window["request_frame"], window["accepted_frame"]) == (5, 6)

    path.write_bytes(_pack_stream([*prefix, setup, setup, accept]))
    assert diag.inspect(path, peer)["after_acceptance"] == []  # ambiguous repeats

    # A later proposal can also follow an acceptance on the same connection.
    # Keep both response pairs but only one window, anchored to the first.
    path.write_bytes(_pack_stream([*prefix, setup, accept, setup, accept]))
    result = diag.inspect(path, peer)
    (window,) = result["after_acceptance"]
    assert (window["request_frame"], window["accepted_frame"]) == (5, 6)
    pairs = (
        result["role_tid_peer_responses_to_local_0x73"]
        + result["matched_peer_responses_to_local_0x73"]
    )
    assert [(p["request_frame"], p["response_frame"]) for p in pairs] == [(3, 4), (5, 6), (7, 8)]


def test_0385_stamped_rx_ranges_and_complete_cycles(tmp_path):
    peer = bytes((0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF))
    info = b"\0" * 6 + (305).to_bytes(2, "little")
    conn = b"\x03\x0b\x00\x0c\x00" + peer[::-1] + b"\x01\x01"

    def rx_stamped(pdu, stamped=True):
        body = bytearray([0xA5] * 63)
        body[0] = 1
        body[5:9] = peer[-4:]
        body[13 : 13 + len(pdu)] = pdu
        body[30:32] = bytes((((len(pdu) << 3) | 3) & 0xFF, 0xD5)) if stamped else b"\0\0"
        return bytes(body)

    reply_16 = rx_stamped(bytes.fromhex("f6 16 20 5b 00 21 01 00 2f 04 00 12 01"))
    five_ranges = rx_stamped(
        bytes.fromhex("f7 1c 00 02 02 01 0a 0a 02 0a 0a 04 1e 00 07 00 0a")
    )
    closing_17 = rx_stamped(bytes.fromhex("f7 17 05"))
    part_a = rx_stamped(bytes.fromhex("f7 1c 00 02 04"))
    part_b = rx_stamped(bytes.fromhex("f7 1c 02 06 06"))
    untagged_1c = rx_stamped(bytes.fromhex("f7 1c 00 01 02"), stamped=False)

    messages = [
        (10, info),
        (3, conn),
        (11, reply_16),
        (11, five_ranges),
        (11, closing_17),
        (11, reply_16),
        (11, part_a),
        (11, part_b),
        (11, closing_17),
        (11, reply_16),
        (11, untagged_1c),
        (11, closing_17),
    ]
    path = tmp_path / "cycles_0385.btsnoop"
    path.write_bytes(_pack_stream(messages))
    result = diag.inspect(path, peer)

    assert len(result["advertised_band_ranges"]) == 4
    assert len(result["advertised_band_ranges"][0]["ranges"]) == 5
    assert "ranges" not in result["advertised_band_ranges"][3]
    assert result["coverage_notes"] == {"undecoded_0x1c_length": 1}

    cycles = result["range_advertisement_cycles"]
    assert len(cycles) == 3
    assert cycles[0]["complete"] is True
    assert cycles[0]["allowed_band_mask"] == "0x05"
    assert len(cycles[0]["ranges"]) == 5
    assert cycles[1]["complete"] is True
    assert cycles[1]["range_frames"] == [7, 8]
    assert cycles[2]["complete"] is False

    dropped = tmp_path / "dropped.btsnoop"
    dropped.write_bytes(_pack_stream([(10, info), (3, conn), (11, reply_16)], drop_last=True))
    with pytest.raises(ValueError, match="dropped packets"):
        diag.inspect(dropped, peer)
