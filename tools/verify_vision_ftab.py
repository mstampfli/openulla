"""Check the Vision Pro 24M372 ULLA components against a local IPSW's BuildManifest.

Accept a restore ZIP or its unpacked directory. Only the manifest and the Bluetooth
firmware table are read. Nothing is extracted to disk. See docs/airpods5-classic-replay.md.
"""

import argparse
import hashlib
import json
import plistlib
import struct
import zipfile
from pathlib import Path

import ftab

TABLES = {
    "RealityDevice14,1": "Firmware/n301w3btulla/ftab.bin",
    "RealityDevice17,1": "Firmware/n301aw3btulla/ftab.bin",
}
# In both restores these entries' Info.Path values name the same table.
# Each Digest is SHA-384 of the individual component, in FTAB byte order.
COMPONENTS = {
    "acib": "AudioAP1,ACIBT",
    "phyb": "AudioAP1,PhyBlueTooth",
    "rkos": "AudioAP1,RTKitOS",
    "sbd1": "AudioAP1,SoftwareBinaryDsp1",
}


def table_entries(table):
    """Use the declared directory length, even if the first payload starts with ASCII."""
    if len(table) < 0x30:
        raise ValueError("short FTAB header")
    count = struct.unpack_from("<I", table, 0x28)[0]
    end = 0x30 + 16 * count
    entries = ftab.entries(table[:end])
    if len(entries) != count:
        raise ValueError("incomplete FTAB directory")
    result = {}
    for tag, offset, size in entries:
        if tag in result:
            raise ValueError(f"duplicate FTAB tag {tag}")
        if offset < end or not size or offset + size > len(table):
            raise ValueError(f"invalid FTAB range for {tag}")
        result[tag] = (offset, table[offset : offset + size])
    return result


def verify(read):
    manifest = plistlib.loads(read("BuildManifest.plist"))
    build = manifest["ProductBuildVersion"]
    devices = manifest["SupportedProductTypes"]
    if build != "24M372" or len(devices) != 1 or devices[0] not in TABLES:
        raise ValueError("expected a Vision Pro 24M372 restore")
    path = TABLES[devices[0]]
    table = read(path)
    entries = table_entries(table)
    matched = 0
    for identity in manifest["BuildIdentities"]:
        records = identity["Manifest"]
        if not any(name in records for name in COMPONENTS.values()):
            continue  # The recovery identity does not reference these components.
        for tag, name in COMPONENTS.items():
            if tag not in entries or name not in records:
                raise ValueError(f"missing component {tag} or manifest record {name}")
            record = records[name]
            if record["Info"]["Path"] != path:
                raise ValueError(f"unexpected table path for {name}")
            if hashlib.sha384(entries[tag][1]).digest() != record["Digest"]:
                raise ValueError(f"SHA-384 mismatch for {name} ({tag})")
        matched += 1
    if not matched:
        raise ValueError("no ULLA components in the supplied build identities")
    return {
        "build": build,
        "device": devices[0],
        "table": path,
        "table_sha256": hashlib.sha256(table).hexdigest(),
        "matched_identities": matched,
        "entries": {
            tag: {
                "offset": offset,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "matched_manifest_key": COMPONENTS.get(tag),
            }
            for tag, (offset, data) in entries.items()
        },
    }


def inspect_restore(source):
    if source.is_dir():
        return verify(lambda name: (source / name).read_bytes())
    with zipfile.ZipFile(source) as archive:
        return verify(archive.read)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("restore", type=Path, help="local .ipsw or its extracted root")
    args = cli.parse_args(argv)
    try:
        report = inspect_restore(args.restore)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, plistlib.InvalidFileException) as e:
        cli.error(str(e))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
