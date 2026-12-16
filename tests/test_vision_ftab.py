"""Synthetic firmware tables and property lists only. No Apple inputs are needed in CI."""

import hashlib
import json
import plistlib
import struct
import zipfile

import pytest
import verify_vision_ftab as vision


def fixture(product="RealityDevice17,1"):
    path = vision.TABLES[product]
    # The first payload deliberately resembles one more table entry.
    data = {
        "rkos": struct.pack("<4sIII", b"FAKE", 0x200, 1, 0),
        "acib": b"synthetic controller",
        "phyb": b"test radio",
        "sbd1": b"test audio",
        "btpw": b"unreferenced data",
    }
    start = 0x30 + 16 * len(data)
    raw = bytearray(start)
    struct.pack_into("<8sI", raw, 0x20, b"rkosftab", len(data))
    for i, (tag, payload) in enumerate(data.items()):
        struct.pack_into("<4sIII", raw, 0x30 + 16 * i, tag.encode(), len(raw), len(payload), 0)
        raw.extend(payload)
    expected = {
        "AudioAP1,ACIBT": "acib",
        "AudioAP1,PhyBlueTooth": "phyb",
        "AudioAP1,RTKitOS": "rkos",
        "AudioAP1,SoftwareBinaryDsp1": "sbd1",
    }
    records = {
        name: {"Info": {"Path": path}, "Digest": hashlib.sha384(data[tag]).digest()}
        for name, tag in expected.items()
    }
    manifest = {
        "ProductBuildVersion": "24M372",
        "SupportedProductTypes": [product],
        "BuildIdentities": [{"Manifest": records}, {"Manifest": {}}],
    }
    return manifest, raw


@pytest.mark.parametrize("product", ["RealityDevice14,1", "RealityDevice17,1"])
def test_restore_and_directory_have_the_same_report(tmp_path, capsys, product):
    manifest, raw = fixture(product)
    names = {
        "BuildManifest.plist": plistlib.dumps(manifest),
        vision.TABLES[product]: raw,
    }
    restore = tmp_path / "synthetic.ipsw"
    with zipfile.ZipFile(restore, "w") as archive:
        for name, payload in names.items():
            archive.writestr(name, payload)
    vision.main([str(restore)])
    output = capsys.readouterr().out
    assert "synthetic controller" not in output
    assert list(tmp_path.iterdir()) == [restore]
    report = json.loads(output)
    assert report["matched_identities"] == 1
    assert len(report["entries"]) == 5
    assert report["entries"]["btpw"]["matched_manifest_key"] is None
    assert report["entries"]["acib"] == {
        "offset": 0x90,
        "size": 20,
        "sha256": hashlib.sha256(b"synthetic controller").hexdigest(),
        "matched_manifest_key": "AudioAP1,ACIBT",
    }
    for name, payload in names.items():
        dest = tmp_path / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
    assert vision.inspect_restore(tmp_path) == report


def test_each_referencing_identity_must_agree():
    manifest, raw = fixture()

    def check():
        return vision.verify(
            lambda name: plistlib.dumps(manifest) if name == "BuildManifest.plist" else raw
        )

    records = manifest["BuildIdentities"][0]["Manifest"]
    second = plistlib.loads(plistlib.dumps(records))
    manifest["BuildIdentities"].append({"Manifest": second})
    assert check()["matched_identities"] == 2
    second["AudioAP1,ACIBT"]["Digest"] = hashlib.sha384(raw).digest()
    with pytest.raises(ValueError, match="SHA-384 mismatch"):
        check()
    del second["AudioAP1,ACIBT"]
    with pytest.raises(ValueError, match="missing component"):
        check()
    second["AudioAP1,ACIBT"] = {"Info": {"Path": "other/ftab.bin"}}
    with pytest.raises(ValueError, match="unexpected table path"):
        check()
    manifest["BuildIdentities"] = [{"Manifest": {}}]
    with pytest.raises(ValueError, match="no ULLA components"):
        check()
    manifest["ProductBuildVersion"] = "unverified"
    with pytest.raises(ValueError, match="24M372"):
        check()


def test_table_bounds_and_duplicate_tags():
    _, raw = fixture()
    with pytest.raises(ValueError, match="directory"):
        vision.table_entries(raw[:0x40])
    with pytest.raises(ValueError, match="range"):
        vision.table_entries(raw[:-1])
    raw[0x40:0x44] = raw[0x30:0x34]
    with pytest.raises(ValueError, match="duplicate"):
        vision.table_entries(raw)
