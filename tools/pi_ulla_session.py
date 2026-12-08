#!/usr/bin/env python3
"""Load a patched BCM4345C0 HCD on Raspberry Pi 4B and drive the ULLA LMP setup.

This tool never modifies `/usr/lib/firmware`. `load` stages a patched HCD (from
`tools/pi_bcm4345c0_patch.py`) in `/run` through `/sys/module/firmware_class/parameters/path`
and rebinds `serial0-0`; `restore` clears that parameter, rebinds the stock 0382
firmware and checks its SHA-256.

`run` opens AAP service 4 on L2CAP PSM 0x1001, exchanges Apple's 0x7B capability
and band messages via Broadcom `VSC_SendLmpPdu` (0xFC58), sends `AAP 0x0036` and
`LMP 0x73`, watches the BlueZ monitor socket for the peer's `06 73` or `07 73`
acceptance (or `08/09 73 <reason>` refusal), reads the live piconet clock with
`HCI_Read_Clock` (0x1407) to send `LMP 0x74`, and listens for `AAP 0x0041`.

`--dry-run` prints the exact AAP and LMP byte sequence using `openulla/` and
`tools/vision_setup_word.py`, with no hardware and no Linux sockets required.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import hashlib
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _entry in (ROOT, ROOT / "tools"):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from pi_bcm4345c0_patch import (  # noqa: E402
    DEFAULT_STOCK_HCD,
    HCD_REV_OFFSET,
    STOCK_HCD_SHA256,
)
from vision_setup_word import WordGenerator  # noqa: E402

from openulla import aap, lmp  # noqa: E402

FW_PATH_PARAM = Path("/sys/module/firmware_class/parameters/path")
UART_DRIVER = Path("/sys/bus/serial/drivers/hci_uart_bcm")
UART_DEV = "serial0-0"
VENDOR_DIAG = Path("/sys/kernel/debug/bluetooth/hci0/vendor_diag")
STAGE_ROOT = Path("/run/openulla-bcm4345c0-stage")
MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
CN_REGULATORY_ROW = bytes.fromhex("06 ff 02 ff ff ff ff ff")
DEFAULT_BAND_BLOCK = bytes.fromhex("20 5b 00 21 01 00 2f 04 00 12 01")

SOL_HCI = 0
HCI_FILTER = 2
SOL_BLUETOOTH = 274
BT_SECURITY = 4
HCI_COMMAND_PKT = 0x01
HCI_EVENT_PKT = 0x04


def require_linux_bluetooth() -> None:
    if sys.platform != "linux" or not hasattr(socket, "AF_BLUETOOTH"):
        raise SystemExit(
            "pi_ulla_session.py needs Linux with BlueZ raw HCI/L2CAP sockets and BCM4345C0 sysfs; "
            "pass `run --dry-run` on other platforms to inspect the byte sequence."
        )


def parse_bdaddr(value: str) -> str:
    if not MAC_RE.match(value):
        raise argparse.ArgumentTypeError("not a Bluetooth address: %r" % value)
    return value.upper()


def parse_ranges(spec: str) -> tuple[lmp.BandRange, ...]:
    raw = bytes.fromhex(spec)
    if len(raw) % 3 != 0 or not (3 <= len(raw) <= 15):
        raise ValueError("band ranges must be 1 to 5 three-byte triples in hex")
    return tuple(lmp.BandRange(raw[i], raw[i + 1], raw[i + 2]) for i in range(0, len(raw), 3))


def aap_regulatory_frame(eight_slots: bytes) -> bytes:
    if len(eight_slots) != 8:
        raise ValueError("AAP 0x0029 expects eight per-band configuration bytes")
    return aap.data_frame(0x0029, eight_slots)


def planned_sequence(
    *,
    mode: int = 0,
    tid: int = 0,
    band_mask: int = 0x01,
    range_triples_hex: str = "00 02 02 02 0a 0a",
    send_regulatory: bool = True,
    query_bands: bool = True,
    seeds: tuple[int, int, int, int] = (1, 2, 3, 4),
    config_word: int = 0x0096,
    flags: int = 3,
    extra_flags: int = 1,
    sample_coarse_clock: int = 0x002000,
    lead_ticks: int = 40,
    correction: int = 69,
) -> list[dict[str, str]]:
    """Build the outbound AAP/LMP sequence using openulla's serializers for `--dry-run`."""
    steps: list[dict[str, str]] = [
        {
            "layer": "lmp",
            "step": "0x7b/0x0a feature request",
            "hex": lmp.Features(word=1 << lmp.FEATURE_BIT_BANDS, reply=False, tid=tid)
            .to_bytes()
            .hex(" "),
        },
        {
            "layer": "aap",
            "step": "open service 4 (versions 1,2)",
            "hex": aap.open_request(aap.SERVICE_ULLA, 1, 2).hex(" "),
        },
    ]
    if send_regulatory:
        steps.append(
            {
                "layer": "aap",
                "step": "0x0029 eight-slot regulatory input",
                "hex": aap_regulatory_frame(CN_REGULATORY_ROW).hex(" "),
            }
        )
    if query_bands:
        steps.append(
            {
                "layer": "lmp",
                "step": "0x7b/0x15 band block query",
                "hex": lmp.BandBlock(block=DEFAULT_BAND_BLOCK, reply=False, tid=tid)
                .to_bytes()
                .hex(" "),
            }
        )
    steps.extend(
        [
            {
                "layer": "lmp",
                "step": "0x7b/0x17 allowed-band mask",
                "hex": lmp.AllowedBands(mask=band_mask, tid=tid).to_bytes().hex(" "),
            },
            {
                "layer": "lmp",
                "step": "0x7b/0x1c channel ranges",
                "hex": lmp.BandRanges(ranges=parse_ranges(range_triples_hex), tid=tid)
                .to_bytes()
                .hex(" "),
            },
            {
                "layer": "aap",
                "step": "0x0036 start ULLA session (mode %d)" % mode,
                "hex": aap.start_session(mode).hex(" "),
            },
        ]
    )
    word = WordGenerator(*seeds).setup_word()
    steps.append(
        {
            "layer": "lmp",
            "step": "0x73 setup request",
            "hex": lmp.SetupRequest(
                radio_value=word,
                config_word=config_word,
                flags=flags,
                extra_flags=extra_flags,
                tid=tid,
            )
            .to_bytes()
            .hex(" "),
        }
    )
    target = (sample_coarse_clock + lead_ticks) & 0x03FFFFFF
    corr_u16 = correction & 0xFFFF
    steps.append(
        {
            "layer": "lmp",
            "step": "0x74 timed switch schedule (after peer 06/07 73)",
            "hex": lmp.Configuration(value32=target, value16=corr_u16, tid=tid)
            .to_bytes()
            .hex(" "),
        }
    )
    return steps


class RawHCI:
    """Minimal Linux `HCI_CHANNEL_RAW` socket wrapper for local version, clock and VSC 0xFC58."""

    def __init__(self, dev_id: int = 0) -> None:
        self.sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
        addr = struct.pack("=HHH", socket.AF_BLUETOOTH, dev_id, 0)
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.bind(self.sock.fileno(), addr, len(addr)) != 0:
            err = ctypes.get_errno()
            self.sock.close()
            raise OSError(err, os.strerror(err))
        flt = struct.pack("<IIIHH", 1 << HCI_EVENT_PKT, 0xFFFFFFFF, 0xFFFFFFFF, 0, 0)
        self.sock.setsockopt(SOL_HCI, HCI_FILTER, flt)
        self.sock.settimeout(2.0)
        self.lock = threading.Lock()

    def close(self) -> None:
        self.sock.close()

    def cmd(self, ogf: int, ocf: int, params: bytes = b"", timeout: float = 2.0) -> bytes:
        opcode = ((ogf & 0x3F) << 10) | (ocf & 0x03FF)
        pkt = struct.pack("<BHB", HCI_COMMAND_PKT, opcode, len(params)) + params
        with self.lock:
            self.sock.settimeout(0.0)
            while True:
                try:
                    self.sock.recv(1024)
                except BlockingIOError:
                    break
            self.sock.settimeout(timeout)
            self.sock.sendall(pkt)
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError("HCI command 0x%04x timed out" % opcode)
                self.sock.settimeout(left)
                raw = self.sock.recv(1024)
                if len(raw) < 3 or raw[0] != HCI_EVENT_PKT:
                    continue
                ev_code, plen = raw[1], raw[2]
                body = raw[3 : 3 + plen]
                if ev_code == 0x0E and len(body) >= 3:
                    if int.from_bytes(body[1:3], "little") == opcode:
                        return body[3:]
                elif ev_code == 0x0F and len(body) >= 4:
                    if int.from_bytes(body[2:4], "little") == opcode:
                        return bytes((body[0],))

    def read_local_version(self) -> dict[str, object]:
        res = self.cmd(0x04, 0x0001)
        if len(res) < 9 or res[0] != 0:
            raise RuntimeError("Read_Local_Version failed: %s" % res.hex())
        return {
            "status": res[0],
            "hci_version": res[1],
            "hci_revision": int.from_bytes(res[2:4], "little"),
            "lmp_version": res[4],
            "manufacturer": int.from_bytes(res[5:7], "little"),
            "lmp_subversion": hex(int.from_bytes(res[7:9], "little")),
        }

    def role_discovery(self, handle: int) -> int:
        res = self.cmd(0x02, 0x0009, struct.pack("<H", handle))
        if len(res) < 4 or res[0] != 0:
            raise RuntimeError("Role_Discovery failed: %s" % res.hex())
        return res[3]

    def read_piconet_clock(self, handle: int) -> tuple[int, int]:
        res = self.cmd(0x05, 0x0007, struct.pack("<HB", handle, 0x01))
        if len(res) < 9 or res[0] != 0:
            raise RuntimeError("Read_Clock failed: %s" % res.hex())
        return int.from_bytes(res[3:7], "little"), int.from_bytes(res[7:9], "little")

    def exit_sniff_mode(self, handle: int) -> int:
        return self.cmd(0x02, 0x0004, struct.pack("<H", handle))[0]

    def send_lmp_pdu(self, handle: int, pdu: bytes) -> bytes:
        if not (1 <= len(pdu) <= 17):
            raise ValueError("LMP PDU length %d outside 1..17" % len(pdu))
        payload = struct.pack("<HB", handle, len(pdu)) + pdu.ljust(17, b"\0")
        return self.cmd(0x3F, 0x0058, payload)


def open_monitor_socket() -> socket.socket:
    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    addr = struct.pack("=HHH", socket.AF_BLUETOOTH, 65535, 2)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.bind(sock.fileno(), addr, len(addr)) != 0:
        err = ctypes.get_errno()
        sock.close()
        raise OSError(err, os.strerror(err))
    sock.settimeout(0.1)
    return sock


def digest_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_cli(*args: str, timeout: float = 10.0) -> str:
    proc = subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError("command %r failed: %s %s" % (args, proc.stdout, proc.stderr))
    return proc.stdout.strip()


def rebind_and_wait(expected_rev: int) -> dict[str, object]:
    if (UART_DRIVER / UART_DEV).exists():
        (UART_DRIVER / "unbind").write_text(UART_DEV, encoding="utf-8")
        time.sleep(0.3)
    (UART_DRIVER / "bind").write_text(UART_DEV, encoding="utf-8")
    deadline = time.monotonic() + 25.0
    last_err = ""
    while time.monotonic() < deadline:
        try:
            subprocess.run(["hciconfig", "hci0", "up"], capture_output=True, timeout=4)
            hci = RawHCI()
            try:
                ver = hci.read_local_version()
            finally:
                hci.close()
            if ver["lmp_subversion"] == "0x6119" and ver["hci_revision"] == expected_rev:
                time.sleep(0.5)
                return ver
            last_err = "got revision %s" % ver["hci_revision"]
        except Exception as exc:
            last_err = repr(exc)
        time.sleep(0.4)
    raise RuntimeError("timed out waiting for HCI revision %d: %s" % (expected_rev, last_err))


def cmd_status(stock_hcd: Path) -> dict[str, object]:
    hci = RawHCI()
    try:
        ver = hci.read_local_version()
    finally:
        hci.close()
    stock_sha = digest_file(stock_hcd) if stock_hcd.is_file() else None
    fw_param = FW_PATH_PARAM.read_bytes().hex() if FW_PATH_PARAM.exists() else None
    vdiag = VENDOR_DIAG.read_text(encoding="utf-8").strip() if VENDOR_DIAG.exists() else None
    return {
        "time": datetime.datetime.now(datetime.UTC).isoformat(),
        "version": ver,
        "stock_hcd_intact": stock_sha == STOCK_HCD_SHA256,
        "firmware_path_param_hex": fw_param,
        "vendor_diag": vdiag,
    }


def cmd_load(hcd_file: Path, stock_hcd: Path, expected_rev: int | None) -> dict[str, object]:
    if digest_file(stock_hcd) != STOCK_HCD_SHA256:
        raise RuntimeError("stock HCD SHA-256 mismatch at %s" % stock_hcd)
    data = hcd_file.read_bytes()
    rev = expected_rev if expected_rev is not None else (0x0100 | data[HCD_REV_OFFSET])
    target = STAGE_ROOT / "brcm" / DEFAULT_STOCK_HCD.name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    FW_PATH_PARAM.write_text(str(STAGE_ROOT), encoding="utf-8")
    ver = rebind_and_wait(rev)
    return {
        "action": "load",
        "staged_sha256": hashlib.sha256(data).hexdigest(),
        "version_after_load": ver,
        "stock_hcd_intact": digest_file(stock_hcd) == STOCK_HCD_SHA256,
    }


def cmd_restore(stock_hcd: Path) -> dict[str, object]:
    FW_PATH_PARAM.write_bytes(b"\x00")
    ver = rebind_and_wait(382)
    if digest_file(stock_hcd) != STOCK_HCD_SHA256:
        raise RuntimeError("stock HCD SHA-256 mismatch after restore")
    return {
        "action": "restore",
        "version_after_restore": ver,
        "stock_hcd_intact": True,
    }


def cmd_run(args: argparse.Namespace) -> dict[str, object]:
    peer_str = args.device
    peer_bytes = bytes.fromhex(peer_str.replace(":", ""))
    peer_suffix = peer_bytes[-4:]

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    events_path = out_dir / "events.jsonl"
    snoop_path = out_dir / "capture.btsnoop"

    t0 = time.monotonic()
    ev_lock = threading.Lock()

    def log_ev(kind: str, **fields: object) -> None:
        rec = {"t_s": round(time.monotonic() - t0, 6), "event": kind, **fields}
        with ev_lock, events_path.open("a", encoding="utf-8") as handle_f:
            handle_f.write(json.dumps(rec) + "\n")

    adapter = run_cli("hciconfig", "hci0")
    match_bd = re.search(r"BD Address:\s+([0-9A-F:]{17})", adapter, re.I)
    if not match_bd:
        raise RuntimeError("could not read local hci0 address")
    local_bd = match_bd.group(1)

    hci = RawHCI()
    ver = hci.read_local_version()
    if args.expect_rev and ver["hci_revision"] != args.expect_rev:
        hci.close()
        raise RuntimeError(
            "expected HCI revision %d, got %s" % (args.expect_rev, ver["hci_revision"])
        )

    live: dict[str, object] = {
        "handle": None,
        "mode": 0,
        "disconnected": None,
        "rx_73_verdict": [],
    }
    verdict_ready = threading.Event()
    stop_mon = threading.Event()
    mon_sock = open_monitor_socket()

    def mon_loop() -> None:
        seen_diag: dict[bytes, tuple[int, float]] = {}
        while not stop_mon.is_set():
            try:
                msg = mon_sock.recv(65541)
            except TimeoutError:
                continue
            except OSError:
                break
            if len(msg) < 6:
                continue
            op, index, size = struct.unpack_from("<HHH", msg)
            if index != 0:
                continue
            body = msg[6 : 6 + size]
            now = time.monotonic()
            if op == 3 and len(body) >= 2:
                ev_code = body[0]
                if ev_code == 0x03 and len(body) >= 13 and body[2] == 0 and body[11] == 1:
                    if body[5:11][::-1] == peer_bytes:
                        live["handle"] = int.from_bytes(body[3:5], "little")
                elif ev_code == 0x14 and len(body) >= 8 and body[2] == 0:
                    if int.from_bytes(body[3:5], "little") == live["handle"]:
                        live["mode"] = body[5]
                elif ev_code == 0x05 and len(body) >= 6 and body[2] == 0:
                    if int.from_bytes(body[3:5], "little") == live["handle"]:
                        live["disconnected"] = body[5]
                        verdict_ready.set()
            diag = None
            if op == 11 and len(body) == 63 and body[0] in (0, 1):
                diag = body
            elif op == 3 and len(body) == 66 and body[:3] == b"\xff\x40\xb4" and body[3] in (0, 1):
                diag = body[3:]
            if diag is None or diag[5:9] != peer_suffix:
                continue
            prev = seen_diag.get(diag)
            if prev and prev[0] != op and (now - prev[1]) < 0.025:
                seen_diag.pop(diag, None)
                continue
            seen_diag[diag] = (op, now)
            sent = diag[0] == 0
            pdu = diag[10:] if sent else diag[13:]
            lmp_op, tid = pdu[0] >> 1, pdu[0] & 1
            if not sent and lmp_op in (0x03, 0x04) and pdu[1] == 0x73:
                verdict = {
                    "t_s": round(now - t0, 6),
                    "verdict": "accepted" if lmp_op == 0x03 else "not_accepted",
                    "tid": tid,
                    "reason": hex(pdu[2]) if lmp_op == 0x04 else None,
                    "pdu": pdu[: (2 if lmp_op == 0x03 else 3)].hex(" "),
                }
                log_ev("lmp_0x73_verdict", **verdict)
                verdicts = live["rx_73_verdict"]
                assert isinstance(verdicts, list)
                verdicts.append(verdict)
                verdict_ready.set()

    orig_diag = VENDOR_DIAG.read_text(encoding="utf-8").strip()
    mon_thread = threading.Thread(target=mon_loop, daemon=True)
    mon_thread.start()
    btmon = subprocess.Popen(
        ["btmon", "-i", "hci0", "-w", str(snoop_path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    summary: dict[str, object] = {"hci_revision": ver["hci_revision"], "outcome": "incomplete"}
    try:
        for _ in range(100):
            if snoop_path.exists() and snoop_path.stat().st_size >= 16:
                break
            time.sleep(0.05)
        VENDOR_DIAG.write_text("Y\n", encoding="utf-8")
        l2_proto = socket.BTPROTO_L2CAP
        with socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, l2_proto) as sock:
            sock.settimeout(15.0)
            sock.bind((local_bd, 0))
            sock.setsockopt(SOL_BLUETOOTH, BT_SECURITY, bytes((2, 0)))
            sock.connect((peer_str, aap.PSM))
            handle = live["handle"]
            if not isinstance(handle, int):
                con_txt = run_cli("hcitool", "-i", "hci0", "con")
                pattern = r"ACL\s+" + re.escape(peer_str) + r"\s+handle\s+(\d+)"
                match_h = re.search(pattern, con_txt, re.I)
                if not match_h:
                    raise RuntimeError("could not resolve active ACL handle")
                handle = int(match_h.group(1))
                live["handle"] = handle

            role = hci.role_discovery(handle)
            tid = 0 if role == 0 else 1
            if args.send_feature_req:
                feat = lmp.Features(
                    word=1 << lmp.FEATURE_BIT_BANDS,
                    reply=False,
                    tid=tid,
                ).to_bytes()
                hci.send_lmp_pdu(handle, feat)
                time.sleep(0.08)

            sock.sendall(aap.open_request(aap.SERVICE_ULLA, 1, 2))
            end_open = time.monotonic() + 2.0
            opened = False
            while (left := end_open - time.monotonic()) > 0:
                sock.settimeout(left)
                try:
                    sdu = sock.recv(65535)
                except TimeoutError:
                    break
                if len(sdu) >= 10 and sdu[:4] == b"\x01\x00\x04\x00" and sdu[4] == 0:
                    opened = True
            if not opened:
                raise RuntimeError("AAP service 4 did not open with status 0")

            if args.send_regulatory:
                sock.sendall(aap_regulatory_frame(CN_REGULATORY_ROW))
                time.sleep(0.1)
            if args.query_bands:
                q15 = lmp.BandBlock(block=DEFAULT_BAND_BLOCK, reply=False, tid=tid).to_bytes()
                hci.send_lmp_pdu(handle, q15)
                time.sleep(0.1)
            if args.pre_band_exchange:
                hci.send_lmp_pdu(handle, lmp.AllowedBands(mask=args.band_mask, tid=tid).to_bytes())
                hci.send_lmp_pdu(
                    handle,
                    lmp.BandRanges(ranges=parse_ranges(args.band_ranges), tid=tid).to_bytes(),
                )
                time.sleep(0.1)

            sock.sendall(aap.start_session(args.mode))
            got_37 = False
            deadline = time.monotonic() + 5.0
            while (left := deadline - time.monotonic()) > 0:
                sock.settimeout(left)
                try:
                    sdu = sock.recv(65535)
                except TimeoutError:
                    break
                if len(sdu) == 10 and sdu[:6] == b"\x04\x00\x04\x00\x37\x00":
                    got_37 = int.from_bytes(sdu[6:10], "little") == 0
                    break
            if not got_37:
                summary["outcome"] = "no_0x37_status_0"
                return summary

            if live["mode"] == 2:
                hci.exit_sniff_mode(handle)
                time.sleep(0.15)
            role = hci.role_discovery(handle)
            tid = 0 if role == 0 else 1
            word = WordGenerator(*args.seeds).setup_word()
            pdu_73 = lmp.SetupRequest(word, 0x0096, 3, 1, tid=tid).to_bytes()
            hci.send_lmp_pdu(handle, pdu_73)
            log_ev("lmp_0x73_submitted", tid=tid, pdu=pdu_73.hex(" "))

            verdict_ready.wait(timeout=5.0)
            verdicts = live["rx_73_verdict"]
            assert isinstance(verdicts, list)
            if verdicts:
                first = verdicts[0]
                summary["verdict_0x73"] = first
                if first["verdict"] == "accepted" and not args.skip_0x74:
                    bt_clk, _ = hci.read_piconet_clock(handle)
                    coarse = (bt_clk >> 2) & 0x03FFFFFF
                    fine_us = (bt_clk & 3) * 312
                    target = (coarse + (fine_us // 1250) + args.lead_ticks) & 0x03FFFFFF
                    pdu_74 = lmp.Configuration(target, args.correction & 0xFFFF, tid=tid).to_bytes()
                    hci.send_lmp_pdu(handle, pdu_74)
                    log_ev("lmp_0x74_submitted", target_clock=hex(target), pdu=pdu_74.hex(" "))
                    summary["submitted_0x74"] = pdu_74.hex(" ")
                    summary["outcome"] = "accepted_0x73_sent_0x74"
                elif first["verdict"] == "accepted":
                    summary["outcome"] = "accepted_0x73_control_no_0x74"
                else:
                    summary["outcome"] = "rejected_0x73"
            else:
                summary["outcome"] = "no_peer_verdict"
            if live["disconnected"] is None:
                sock.sendall(aap.stop_session(0))
    finally:
        stop_mon.set()
        if VENDOR_DIAG.exists():
            VENDOR_DIAG.write_text(orig_diag + "\n", encoding="utf-8")
        btmon.terminate()
        btmon.wait(timeout=5)
        mon_sock.close()
        hci.close()
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command")

    p_status = sub.add_parser("status", help="read local HCI version and stock HCD status")
    p_status.add_argument("--stock-hcd", type=Path, default=DEFAULT_STOCK_HCD)

    p_load = sub.add_parser("load", help="stage a patched HCD in /run and rebind serial0-0")
    p_load.add_argument("--hcd", type=Path, required=True, help="patched 0384 or 0385 HCD path")
    p_load.add_argument("--stock-hcd", type=Path, default=DEFAULT_STOCK_HCD)
    p_load.add_argument("--expect-rev", type=int, help="expected HCI revision after load")

    p_restore = sub.add_parser("restore", help="clear firmware_class.path and rebind stock 0382")
    p_restore.add_argument("--stock-hcd", type=Path, default=DEFAULT_STOCK_HCD)

    p_run = sub.add_parser("run", help="drive AAP + LMP 0x7B/0x73/0x74 against paired earbuds")
    p_run.add_argument(
        "--device",
        type=parse_bdaddr,
        help="paired AirPods address, AA:BB:CC:DD:EE:FF",
    )
    p_run.add_argument(
        "--out-dir",
        default="/run/openulla-session",
        help="capture output directory",
    )
    p_run.add_argument("--mode", type=int, choices=(0, 1), default=0, help="0 Classic, 1 Lite")
    p_run.add_argument("--band-mask", type=lambda s: int(s, 0), default=0x01)
    p_run.add_argument("--band-ranges", default="00 02 02 02 0a 0a")
    p_run.add_argument("--send-feature-req", action="store_true")
    p_run.add_argument("--send-regulatory", action="store_true")
    p_run.add_argument("--query-bands", action="store_true")
    p_run.add_argument("--pre-band-exchange", action="store_true")
    p_run.add_argument("--skip-0x74", action="store_true")
    p_run.add_argument("--lead-ticks", type=int, default=40)
    p_run.add_argument("--correction", type=int, default=69)
    p_run.add_argument("--seeds", type=int, nargs=4, default=[1, 2, 3, 4])
    p_run.add_argument("--expect-rev", type=int)
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="print the planned AAP and LMP PDUs without opening Bluetooth sockets",
    )

    args = ap.parse_args()
    if args.command is None:
        ap.print_help()
        return 0
    if args.command == "run" and args.dry_run:
        rows = planned_sequence(
            mode=args.mode,
            band_mask=args.band_mask,
            range_triples_hex=args.band_ranges,
            send_regulatory=args.send_regulatory,
            query_bands=args.query_bands,
            seeds=tuple(args.seeds),
            lead_ticks=args.lead_ticks,
            correction=args.correction,
        )
        print(json.dumps(rows, indent=2))
        return 0

    require_linux_bluetooth()
    if args.command == "status":
        print(json.dumps(cmd_status(args.stock_hcd), indent=2))
    elif args.command == "load":
        print(json.dumps(cmd_load(args.hcd, args.stock_hcd, args.expect_rev), indent=2))
    elif args.command == "restore":
        print(json.dumps(cmd_restore(args.stock_hcd), indent=2))
    elif args.command == "run":
        if not args.device:
            raise SystemExit("--device is required unless --dry-run is given")
        print(json.dumps(cmd_run(args), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
