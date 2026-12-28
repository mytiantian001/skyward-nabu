#!/usr/bin/env python3
"""Collect nabu firmware and missing ELF dependencies from the supplied ROM."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess


def needed(path):
    output = subprocess.check_output(["readelf", "-d", str(path)], text=True)
    return re.findall(r"\(NEEDED\).*\[(.*?)\]", output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor", required=True, type=Path)
    parser.add_argument("--vndk", required=False, type=Path, default=None, help="Optional extracted VNDK 30 APEX root")
    parser.add_argument("--base", required=True, type=Path, help="Extracted recovery ramdisk")
    parser.add_argument("--overlay", type=Path, default=Path(__file__).resolve().parent / "overlay")
    args = parser.parse_args()
    records = []

    def copy(source, destination):
        if source.is_symlink():
            raise ValueError(f"Expected a regular ROM file: {source}")
        data = source.read_bytes()
        out = args.overlay / destination
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        out.chmod(0o644)
        origin = ("vendor/" + source.relative_to(args.vendor).as_posix()
                  if source.is_relative_to(args.vendor)
                  else "vndk30/root/" + source.relative_to(args.vndk).as_posix())
        records.append({"source": origin, "destination": destination,
                        "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})

    files = sorted(p for p in (args.vendor / "firmware").iterdir()
                   if p.name.startswith(("a630_", "a640_", "ipa_fws.", "ipa_uc.")))
    if not files:
        raise ValueError("No nabu GPU/IPA firmware in vendor")
    for source in files:
        copy(source, "system/etc/firmware/" + source.name)
    wcnss_cfg = args.vendor / "etc/wifi/WCNSS_qcom_cfg.ini"
    if wcnss_cfg.is_file():
        copy(wcnss_cfg, "system/etc/firmware/wlan/qca_cld/WCNSS_qcom_cfg.ini")
    ath10k_dir = args.vendor / "firmware/ath10k"
    if ath10k_dir.is_dir():
        for source in sorted(p for p in ath10k_dir.rglob("*") if p.is_file() and not p.is_symlink()):
            copy(source, "system/etc/firmware/" + source.relative_to(args.vendor / "firmware").as_posix())
    for reg in sorted((args.vendor / "firmware").glob("regulatory.db*")):
        if reg.is_file() and not reg.is_symlink():
            copy(reg, "system/etc/firmware/" + reg.name)
    for rel in ("qcom/sm8150/xiaomi/nabu/a640_zap.mbn", "qcom/a630_sqe.fw", "qcom/a640_gmu.bin"):
        src = args.vendor / "firmware" / rel
        if src.is_file() and not src.is_symlink():
            copy(src, "system/etc/firmware/" + rel)

    # Keep the recovery's bionic/binder libraries together. Add only libraries
    # absent from that base, following the vendor's dependency graph.
    search = [args.base / "system/lib64", args.vendor / "lib64"]
    if args.vndk and (args.vndk / "lib64").is_dir():
        search.append(args.vndk / "lib64")
    candidates = (
        "bin/hw/wpa_supplicant", "bin/cnss-daemon", "bin/qrtr-ns", "bin/irsc_util",
        "bin/pd-mapper", "bin/pm-service", "bin/pm-proxy",
        "bin/rmt_storage", "bin/tftp_server",
        "bin/qseecomd", "bin/hw/android.hardware.keymaster@4.1-service-qti",
        "bin/hw/android.hardware.gatekeeper@1.0-service-qti",
        "bin/hw/android.hardware.boot-service.nabu",
        "bin/hw/android.hardware.boot-service.default",
    )
    queue = [args.vendor / p for p in candidates if (args.vendor / p).is_file()]
    seen = set()
    while queue:
        binary = queue.pop(0)
        for name in needed(binary):
            if name in seen:
                continue
            seen.add(name)
            source = next((directory / name for directory in search if (directory / name).is_file()), None)
            if source is None:
                raise ValueError(f"Unresolved dependency: {binary}: {name}")
            if source.parent != search[0]:
                copy(source, "system/lib64/" + name)
            queue.append(source)
    # Vendor-specific fallback libraries must follow the installed ROM at boot.
    runtime = [r for r in records if r["source"].startswith("vendor/")
               and (r["destination"].startswith("system/lib64/")
                    or r["source"] == "vendor/etc/wifi/WCNSS_qcom_cfg.ini")]
    runtime_file = args.overlay / "system/etc/skyward/vendor-runtime.files"
    runtime_file.parent.mkdir(parents=True, exist_ok=True)
    runtime_file.write_text("".join("/" + r["source"] + "\t/" + r["destination"] + "\n" for r in runtime))
    runtime_file.chmod(0o644)
    manifest = args.overlay.parent / "materials.json"
    manifest.write_text(json.dumps({"files": records}, ensure_ascii=False, indent=2) + "\n")
    print(f"Collected {len(records)} files; resolved {len(seen)} shared libraries")


if __name__ == "__main__":
    main()
