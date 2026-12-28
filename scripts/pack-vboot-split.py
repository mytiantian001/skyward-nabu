#!/usr/bin/env python3
"""Build split boot_a (minimal dual-boot) + vendor_boot_a (self-contained Skyward + TEE + Wi-Fi + SSH/FTP)."""
import argparse
import gzip
import os
import re
import shutil
import stat
import struct
import subprocess
from pathlib import Path


def needed(elf_path: Path) -> list[str]:
    out = subprocess.check_output(["readelf", "-d", str(elf_path)], text=True)
    return re.findall(r"\(NEEDED\).*\[(.*?)\]", out)


def normalize_tree_perms(root_dir: Path):
    """Ensure non-root recovery services (system, vendor_qrtr, etc.) can traverse dirs and load libs."""
    for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
        p = Path(dirpath)
        if not p.is_symlink():
            p.chmod(0o755)
        for name in filenames:
            fp = p / name
            if fp.is_symlink():
                continue
            mode = stat.S_IMODE(fp.lstat().st_mode)
            if mode & 0o100:
                fp.chmod(mode | 0o755)
            else:
                fp.chmod(mode | 0o644)


def pack_cpio_zstd(root_dir: Path) -> bytes:
    normalize_tree_perms(root_dir)
    # Build reproducible newc cpio archive from root_dir, compressed with zstd -19
    entries = []
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames.sort()
        filenames.sort()
        rel_dir = os.path.relpath(dirpath, root_dir)
        if rel_dir != ".":
            entries.append(rel_dir)
        for name in filenames:
            entries.append(name if rel_dir == "." else os.path.join(rel_dir, name))
        # os.walk puts symlinked dirs in dirnames; include them if symlink
        for d in list(dirnames):
            full = os.path.join(dirpath, d)
            if os.path.islink(full):
                entries.append(d if rel_dir == "." else os.path.join(rel_dir, d))
                dirnames.remove(d)
    listing = "\n".join(entries).encode() + b"\n"
    cpio = subprocess.check_output(
        ["cpio", "-o", "-H", "newc", "-R", "0:0", "--quiet"],
        input=listing,
        cwd=root_dir,
    )
    zstd = subprocess.check_output(["zstd", "-19", "-T0", "-c"], input=cpio)
    return zstd


def align(val: int, page: int) -> int:
    return (val + page - 1) // page * page


def pad_to(data: bytes, page: int) -> bytes:
    rem = len(data) % page
    return data if rem == 0 else data + b"\x00" * (page - rem)


def copy_tree_no_overwrite(src: Path, dst: Path, skip_top: set[str]):
    for root, dirs, files in os.walk(src, followlinks=False):
        rel_root = Path(root).relative_to(src)
        if rel_root == Path("."):
            dirs[:] = [d for d in dirs if d not in skip_top]
        elif rel_root.parts[0] in skip_top:
            dirs[:] = []
            continue
        dst_dir = dst / rel_root
        dst_dir.mkdir(parents=True, exist_ok=True)
        for d in list(dirs):
            s = Path(root) / d
            if s.is_symlink():
                t = dst_dir / d
                if not t.exists() and not t.is_symlink():
                    os.symlink(os.readlink(s), t)
                dirs.remove(d)
        for f in files:
            if rel_root == Path(".") and f in skip_top:
                continue
            s = Path(root) / f
            t = dst_dir / f
            if t.exists() or t.is_symlink():
                continue
            if s.is_symlink():
                os.symlink(os.readlink(s), t)
            elif s.is_file():
                shutil.copy2(s, t)


def copy_tree_overwrite(src: Path, dst: Path):
    for root, dirs, files in os.walk(src, followlinks=False):
        rel_root = Path(root).relative_to(src)
        dst_dir = dst / rel_root
        dst_dir.mkdir(parents=True, exist_ok=True)
        for d in list(dirs):
            s = Path(root) / d
            if s.is_symlink():
                t = dst_dir / d
                if t.exists() or t.is_symlink():
                    t.unlink()
                os.symlink(os.readlink(s), t)
                dirs.remove(d)
        for f in files:
            s = Path(root) / f
            t = dst_dir / f
            if t.exists() or t.is_symlink():
                t.unlink()
            if s.is_symlink():
                os.symlink(os.readlink(s), t)
            elif s.is_file():
                shutil.copy2(s, t)


def build_boot_v3(kernel: bytes, ramdisk: bytes, os_version: int, cmdline: str = "") -> bytes:
    page = 4096
    hdr = bytearray(page)
    hdr[0:8] = b"ANDROID!"
    struct.pack_into("<IIII", hdr, 8, len(kernel), len(ramdisk), os_version, 1580)
    struct.pack_into("<I", hdr, 40, 3)  # header_version = 3 at offset 40
    cmd_bytes = cmdline.encode("utf-8")[:1535]
    hdr[44 : 44 + len(cmd_bytes)] = cmd_bytes
    return bytes(hdr) + pad_to(kernel, page) + pad_to(ramdisk, page)


def rebuild_vendor_boot_v3(orig_vb: bytes, new_vr: bytes) -> bytes:
    ver, page_size, k_addr, r_addr, old_vr_size = struct.unpack_from("<IIIII", orig_vb, 8)
    assert orig_vb[:8] == b"VNDRBOOT" and ver == 3, f"Unsupported vendor_boot v{ver}"
    header_size, dtb_size = struct.unpack_from("<II", orig_vb, 2096)
    hdr_pages = align(header_size, page_size)
    old_vr_off = hdr_pages
    old_dtb_off = old_vr_off + align(old_vr_size, page_size)
    dtb = orig_vb[old_dtb_off : old_dtb_off + dtb_size]
    hdr = bytearray(orig_vb[:hdr_pages])
    struct.pack_into("<I", hdr, 24, len(new_vr))
    # nabu/Qualcomm standard bootconfig: fstab.qcom + qcom/msmnile hardware glue
    cmd = hdr[28 : 28 + 2048].split(b"\0", 1)[0].decode("ascii", "ignore")
    cmd = cmd.replace("androidboot.hardware=android-desktop", "androidboot.hardware=qcom")
    cmd = cmd.replace("androidboot.hardware.platform=android-desktop", "androidboot.hardware.platform=msmnile")
    cmd_bytes = cmd.encode("ascii")
    assert len(cmd_bytes) < 2048
    hdr[28 : 28 + 2048] = cmd_bytes + b"\0" * (2048 - len(cmd_bytes))
    print(f"[vendor_boot] preserved dtb={dtb_size} bytes (hdr={header_size}); hardware=qcom platform=msmnile")
    return bytes(hdr) + pad_to(new_vr, page_size) + pad_to(dtb, page_size)


def main():
    os.umask(0o022)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--work", type=Path, default=Path("hyperos4/skyward-nabu/work/vboot-split-work"))
    p.add_argument("--out", type=Path, default=Path("hyperos4/skyward-nabu/out"))
    p.add_argument("--vendor", type=Path, default=Path("hyperos4/work-main/vendor"))
    p.add_argument("--odm", type=Path, default=Path("hyperos4/work-main/odm"))
    p.add_argument("--wpa", type=Path, default=Path("hyperos4/skyward-nabu/work/wpa-build/wpa_supplicant"))
    p.add_argument("--qseecom-ko", type=Path, default=Path("/home/mytiantian/kernels/ack-6.18-nabu/out/drivers/misc/qseecom.ko"))
    p.add_argument("--staging", type=Path, default=Path("/home/mytiantian/kernels/ack-6.18-nabu/out/staging"))
    p.add_argument("--system-ext", type=Path, default=Path("hyperos4/work-main/system_ext"))
    p.add_argument("--system", type=Path, default=Path("hyperos4/work-main/system/system"))
    p.add_argument("--source-root", type=Path, default=Path("hyperos4/skyward-nabu/out/nabu/source-root"))
    p.add_argument("--packed-boot", type=Path, default=Path("hyperos4/skyward-nabu/out/skyward-nabu-boot.img"))
    p.add_argument("--kernel", type=Path, default=Path("hyperos4/skyward-nabu/out/nabu/kernel"))
    p.add_argument("--orig-vboot", type=Path, default=Path("hyperos4/out-main/vendor_boot_618_isp_npu.img"))
    p.add_argument("--font", type=Path, default=Path("hyperos4/skyward-nabu/out/MiSans-Regular-Subset.ttf"))
    p.add_argument("--ksu", type=Path, default=Path("hyperos4/twrp-work/merged_rd/kernelsu.ko"))
    p.add_argument("--dropbear", type=Path, default=Path("/tmp/vboot-tools/dropbearmulti"))
    p.add_argument("--busybox", type=Path, default=Path("/tmp/vboot-tools/busybox-aarch64"))
    p.add_argument("--recovery-bin", type=Path, default=Path("hyperos4/skyward-nabu/work/skyward-v061/target/aarch64-linux-android/release/skyward"))
    p.add_argument("--usb-rc", type=Path, default=Path("hyperos4/skyward-nabu/recovery/root/init.recovery.usb.rc"))
    p.add_argument("--force-recovery", action="store_true", help="Set twrpfastboot=1 on boot.img for one-shot testing")
    args = p.parse_args()

    if args.work.exists():
        shutil.rmtree(args.work)
    packed_rd = args.work / "packed_rd"
    boot_rd = args.work / "boot_rd"
    vboot_rd = args.work / "vboot_rd"
    packed_rd.mkdir(parents=True)
    boot_rd.mkdir(parents=True)
    vboot_rd.mkdir(parents=True)

    # 0. Extract skyward-pack's output ramdisk (contains exact /skyward/*, skyward-mtp.rc, recovery, overlay)
    pboot = args.packed_boot.read_bytes()
    pksize, prsize, os_ver = struct.unpack_from("<III", pboot, 8)
    prd_off = 4096 + align(pksize, 4096)
    prd_raw = pboot[prd_off : prd_off + prsize]
    if prd_raw[:2] == b"\x1f\x8b":
        prd_cpio = gzip.decompress(prd_raw)
    elif prd_raw[:4] == b"\x28\xb5\x2f\xfd":
        prd_cpio = subprocess.check_output(["zstd", "-dc"], input=prd_raw)
    else:
        raise ValueError(f"Unknown packed boot ramdisk compression: {prd_raw[:4].hex()}")
    subprocess.run(["cpio", "-id", "--quiet"], input=prd_cpio, cwd=packed_rd, check=True)

    # 1. Build minimal dual-boot boot_rd (only init chain + ksu + gbos/busybox + early lib/modules)
    for item in ("init", "init.real", "init.google", "gbos", "lib"):
        src = packed_rd / item
        dst = boot_rd / item
        if src.is_dir() and not src.is_symlink():
            shutil.copytree(src, dst, symlinks=True)
        elif src.is_symlink():
            os.symlink(os.readlink(src), dst)
        elif src.is_file():
            shutil.copy2(src, dst)
    shutil.copy2(args.ksu, boot_rd / "kernelsu.ko")
    for d in ("proc", "sys", "dev"):
        (boot_rd / d).mkdir(exist_ok=True)

    boot_rd_zstd = pack_cpio_zstd(boot_rd)
    kernel_bytes = args.kernel.read_bytes()
    cmdline = "twrpfastboot=1" if args.force_recovery else ""
    boot_img = build_boot_v3(kernel_bytes, boot_rd_zstd, os_ver, cmdline)
    boot_out = args.out / ("skyward-nabu-boot-vboot-test.img" if args.force_recovery else "skyward-nabu-boot-vboot-split.img")
    boot_out.write_bytes(boot_img)
    print(f"[boot] {boot_out.name}: kernel={len(kernel_bytes)/1048576:.2f} MiB + rd={len(boot_rd_zstd)/1048576:.2f} MiB = {len(boot_img)/1048576:.2f} MiB")

    # 2. Extract original vendor_boot_618.img into vboot_rd
    orig_vb = args.orig_vboot.read_bytes()
    ver, page_size, _, _, vr_size = struct.unpack_from("<IIIII", orig_vb, 8)
    vr_off = align(2112, page_size)
    vr_raw = orig_vb[vr_off : vr_off + vr_size]
    if vr_raw[:2] == b"\x1f\x8b":
        vr_cpio = gzip.decompress(vr_raw)
    elif vr_raw[:4] == b"\x28\xb5\x2f\xfd":
        vr_cpio = subprocess.check_output(["zstd", "-dc"], input=vr_raw)
    else:
        raise ValueError(f"Unknown vendor_ramdisk compression: {vr_raw[:4].hex()}")
    subprocess.run(["cpio", "-id", "--quiet"], input=vr_cpio, cwd=vboot_rd, check=True)

    # nabu/Qualcomm standard first-stage fstab name
    old_fs = vboot_rd / "first_stage_ramdisk/fstab.android-desktop"
    new_fs = vboot_rd / "first_stage_ramdisk/fstab.qcom"
    if old_fs.is_file():
        if new_fs.exists():
            new_fs.unlink()
        old_fs.rename(new_fs)
        print("[fstab] first_stage_ramdisk/fstab.android-desktop -> fstab.qcom")

    # 3. Merge skyward-pack's recovery rootfs into vboot_rd (keeping vendor_boot's first_stage_ramdisk/lib & boot_rd's init)
    skip_top = {"init", "init.real", "init.google", "kernelsu.ko", "gbos", "lib", "first_stage_ramdisk"}
    copy_tree_no_overwrite(packed_rd, vboot_rd, skip_top)

    # Always overlay the latest built skyward recovery binary and ACK 6.18 USB config
    if args.recovery_bin.is_file():
        dst_rec = vboot_rd / "system/bin/recovery"
        shutil.copy2(args.recovery_bin, dst_rec)
        dst_rec.chmod(0o755)
        print(f"[recovery] updated {dst_rec.name} ({dst_rec.stat().st_size} B)")
    if args.usb_rc.is_file():
        dst_usb = vboot_rd / "init.recovery.usb.rc"
        shutil.copy2(args.usb_rc, dst_usb)
        dst_usb.chmod(0o644)
        print(f"[usb] updated {dst_usb.name}")
    qcom_rc_src = args.usb_rc.parent / "init.recovery.qcom.rc"
    if qcom_rc_src.is_file():
        dst_qcom = vboot_rd / "init.recovery.qcom.rc"
        shutil.copy2(qcom_rc_src, dst_qcom)
        dst_qcom.chmod(0o644)
        print(f"[recovery] updated {dst_qcom.name}")
    old_ad_rc = vboot_rd / "init.recovery.android-desktop.rc"
    if old_ad_rc.exists() or old_ad_rc.is_symlink():
        old_ad_rc.unlink()
        print(f"[recovery] removed legacy {old_ad_rc.name}")

    # Fastbootd asks hwservicemanager for android.hardware.boot@1.0::IBootControl.
    # The base ramdisk ships the QTI impl (1.1) under /vendor/lib64/hw, which is
    # hidden once Skyward mounts the slot's real vendor partition, and its 1.2
    # service rejects a 1.1 implementation. Keep the impl visible under /system
    # and lazily start the matching 1.1 service instead.
    hw_src = vboot_rd / "vendor/lib64/hw"
    hw_dst = vboot_rd / "system/lib64/hw"
    hw_dst.mkdir(parents=True, exist_ok=True)
    for name in ("android.hardware.boot@1.0-impl-1.1-qti.so", "bootctrl.msmnile.so"):
        src = hw_src / name
        if not src.is_file():
            raise FileNotFoundError(f"Missing boot HAL library: {src}")
        shutil.copy2(src, hw_dst / name)
        (hw_dst / name).chmod(0o644)
    for link_dir in (hw_dst, hw_src):
        old_link = link_dir / "bootctrl.android-desktop.so"
        if old_link.exists() or old_link.is_symlink():
            old_link.unlink()
        for name in ("bootctrl.default.so", "bootctrl.qcom.so"):
            link = link_dir / name
            if link.exists() or link.is_symlink():
                link.unlink()
            os.symlink("bootctrl.msmnile.so", link)
    init_dir = vboot_rd / "system/etc/init"
    boot11 = init_dir / "android.hardware.boot@1.1-service.rc"
    boot11.write_text(
        "service boot-hal-1-1 /system/bin/android.hardware.boot@1.1-service\n"
        "    interface android.hardware.boot@1.0::IBootControl default\n"
        "    interface android.hardware.boot@1.1::IBootControl default\n"
        "    interface android.hardware.boot@1.2::IBootControl default\n"
        "    user root\n"
        "    group root\n"
        "    setenv LD_LIBRARY_PATH /system/lib64:/vendor/lib64:/vendor/lib:/system/lib:/sbin\n"
        "    disabled\n"
        "    seclabel u:r:recovery:s0\n"
    )
    boot11.chmod(0o644)
    boot12 = init_dir / "android.hardware.boot@1.2-service.rc"
    boot12.write_text("# nabu ships only the QTI boot HAL 1.1 impl; boot-hal-1-1 serves it.\n")
    boot12.chmod(0o644)
    print("[boot-hal] staged QTI boot HAL 1.1 impl in /system/lib64/hw and enabled lazy boot-hal-1-1")

    # Replace stale vendor_boot_618 qseecom.ko with the CE0 interconnect + PRNG AHB clock voting build
    if args.qseecom_ko.is_file() and (vboot_rd / "lib/modules/qseecom.ko").is_file():
        dst_qsee = vboot_rd / "lib/modules/qseecom.ko"
        shutil.copy2(args.qseecom_ko, dst_qsee)
        subprocess.run(["llvm-strip", "--strip-debug", str(dst_qsee)], check=True)
        dst_qsee.chmod(0o644)
        print(f"[qseecom] updated {dst_qsee.name} ({dst_qsee.stat().st_size} B, with CE0 ICC + PRNG AHB voting)")

    # Normalize the recovery product identity (TWRP base props use twrp_nabu).
    for prop_name in ("prop.default", "default.prop"):
        prop_path = vboot_rd / prop_name
        if prop_path.is_file():
            prop_path.write_bytes(
                prop_path.read_bytes().replace(b"twrp_nabu", b"skyward_nabu")
            )

    # Drop optional kheaders.ko (~4.43 MiB compressed, not in modules.load) so Wi-Fi/modem firmware
    # can also live self-contained inside vendor_boot while staying well under ABL's 40 MiB limit.
    kheaders = vboot_rd / "lib/modules/kheaders.ko"
    if kheaders.is_file():
        kheaders.unlink()
    mdep = vboot_rd / "lib/modules/modules.dep"
    if mdep.is_file():
        mdep.write_text(
            "".join(l for l in mdep.read_text().splitlines(keepends=True) if "kheaders.ko" not in l)
        )
    # Do NOT load hci_uart.ko in first-stage vendor_boot modules.load: WCN3990/WCN3991
    # BT powers off after 2s HCI_AUTO_OFF and cannot power back on until reboot.
    # Keep bluetooth/btbcm/btqca in modules.load; nabu-btbridge loads hci_uart.ko
    # on demand right before binding HCI_CHANNEL_USER.
    mload = vboot_rd / "lib/modules/modules.load"
    if mload.is_file():
        mload.write_text(
            "".join(l for l in mload.read_text().splitlines(keepends=True) if l.strip() != "hci_uart.ko")
        )

    # Refresh the ramdisk modules from the same kernel build as the Image and
    # super *_dlkm images, keeping the existing module set/dep metadata layout.
    mods_dir = vboot_rd / "lib/modules"
    staging_mods_root = args.staging / "lib/modules"
    staging_dirs = [d for d in staging_mods_root.iterdir() if d.is_dir() and (d / "modules.dep").is_file()] if staging_mods_root.is_dir() else []
    if not staging_dirs:
        raise FileNotFoundError(f"Missing staging kernel modules under {staging_mods_root}")
    staging_mods = staging_dirs[0]
    ko_map = {}
    for root, dirs, files in os.walk(staging_mods):
        dirs[:] = [d for d in dirs if d != "build" and not (Path(root) / d).is_symlink()]
        for name in files:
            if name.endswith(".ko"):
                ko_map[name] = Path(root) / name
    present = {p.name for p in mods_dir.glob("*.ko")}
    for name in sorted(present):
        src = ko_map.get(name)
        if src is None:
            raise FileNotFoundError(f"Staging modules have no {name}")
        dst = mods_dir / name
        shutil.copy2(src, dst)
        dst.chmod(0o644)
    dep_map = {}
    for line in (staging_mods / "modules.dep").read_text().splitlines():
        if not line.strip() or ":" not in line:
            continue
        left, right = line.split(":", 1)
        dep_map[os.path.basename(left.strip())] = [os.path.basename(x) for x in right.split()]
    dep_lines = []
    for name in sorted(present):
        deps = [d for d in dep_map.get(name, []) if d in present]
        suffix = "" if not deps else " " + " ".join(f"/lib/modules/{d}" for d in deps)
        dep_lines.append(f"/lib/modules/{name}:{suffix}")
    (mods_dir / "modules.dep").write_text("\n".join(dep_lines) + "\n")
    (mods_dir / "modules.dep").chmod(0o644)
    vendor_mods = vboot_rd / "vendor/lib/modules"
    for name in ("nt36523_ts.ko", "spi-geni-qcom.ko"):
        dst = vendor_mods / name
        if dst.is_file():
            src = ko_map.get(name)
            if src is None:
                raise FileNotFoundError(f"Staging modules have no {name}")
            shutil.copy2(src, dst)
            dst.chmod(0o644)
    print(f"[modules] refreshed {len(present)} /lib/modules/*.ko + vendor touch/SPI modules from {staging_mods.name}")

    # Remove a640_zap.mbn, boot-installer.zip, and dead TWRP-only bins/libs (keeps vendor_boot compact)
    zap = vboot_rd / "system/etc/firmware/qcom"
    if zap.exists():
        shutil.rmtree(zap)
    for dead in (
        "system/etc/skyward/boot-installer.zip",
        "system/bin/magiskboot", "system/bin/bash", "system/bin/nano",
        "system/lib64/libchrome.so", "system/lib64/libsqlite.so",
        "system/lib64/libaosprecovery.so", "system/lib64/libssh.so",
        "system/lib64/libft2.so", "system/lib64/libtwadbbu.so",
        "system/lib64/libtar.so",
    ):
        dp = vboot_rd / dead
        if dp.exists() or dp.is_symlink():
            dp.unlink()
    # Replace 19 MiB variable MiSansVF.ttf with 1.82 MiB subset MiSans (keep full UI crisp & fast)
    font_dst = vboot_rd / "skyward/MiSansVF.ttf"
    if font_dst.parent.is_dir() and args.font.is_file():
        shutil.copy2(args.font, font_dst)
        font_dst.chmod(0o644)

    # 4. Build self-contained /system/tee/ bundle (TEE decryption + Wi-Fi services + ALL libs)
    tee_root = vboot_rd / "system/tee"
    tee_bin = tee_root / "bin"
    tee_lib = tee_root / "lib64"
    tee_etc = tee_root / "etc"
    for d in (tee_root, tee_bin, tee_lib, tee_etc):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o755)

    tee_programs = [
        args.vendor / "bin/qseecomd",
        args.vendor / "bin/hw/android.hardware.keymaster@4.1-service-qti",
        args.vendor / "bin/hw/android.hardware.gatekeeper@1.0-service-qti",
        args.wpa,
        args.vendor / "bin/irsc_util",
        args.vendor / "bin/pd-mapper",
        args.vendor / "bin/pm-service",
        args.vendor / "bin/pm-proxy",
        args.vendor / "bin/cnss-daemon",
        args.vendor / "bin/tqftpserv",
        args.vendor / "bin/rmtfs",
    ]
    copied_bins = []
    for prog in tee_programs:
        if not prog.is_file():
            raise FileNotFoundError(f"Missing TEE/WLAN program: {prog}")
        dst = tee_bin / prog.name
        shutil.copy2(prog, dst)
        dst.chmod(0o755)
        copied_bins.append(dst)

    sec_cfg = args.vendor / "etc/sec_config"
    if sec_cfg.is_file():
        shutil.copy2(sec_cfg, tee_etc / "sec_config")
        (tee_etc / "sec_config").chmod(0o644)

    # 4b. Bundle SLPI sensor + Wi-Fi/Modem firmware + static hexagonrpcd/nabu-ssc
    # All decryption, SLPI auto-rotation, and Wi-Fi (ath10k_snoc + modem/wlanmdsp) are self-contained
    # inside vendor_boot so recovery works even if super/vendor is wiped or corrupted, while keeping
    # combined (boot_rd + vendor_ramdisk) safely < 37 MiB for SM8150 ABL.
    for rel_fw in (
        "qcom/sm8150/xiaomi/nabu/slpi.mbn",
        "qcom/sm8150/xiaomi/nabu/modem.mbn",
        "qcom/sm8150/xiaomi/nabu/wlanmdsp.mbn",
        "ath10k/WCN3990/hw1.0/board-2.bin",
        "ath10k/WCN3990/hw1.0/firmware-5.bin",
    ):
        src_fw = args.vendor / "firmware" / rel_fw
        if src_fw.is_file():
            fw_dst = vboot_rd / "vendor/firmware" / rel_fw
            fw_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_fw, fw_dst)
            fw_dst.chmod(0o644)
    wifi_modem_sh = tee_bin / "start-wifi-modem"
    wifi_modem_sh.write_text(
        "#!/system/bin/sh\n"
        "mkdir -p /data/vendor/tmp/tqftpserv\n"
        "sleep 1\n"
        "for r in /sys/class/remoteproc/remoteproc*; do\n"
        "  if [ \"$(cat \"$r/name\" 2>/dev/null)\" = \"modem\" ]; then\n"
        "    [ \"$(cat \"$r/state\" 2>/dev/null)\" = \"offline\" ] && echo start > \"$r/state\"\n"
        "    break\n"
        "  fi\n"
        "done\n"
    )
    wifi_modem_sh.chmod(0o755)
    for static_tool in ("hexagonrpcd", "nabu-ssc"):
        src_tool = args.vendor / "bin" / static_tool
        if src_tool.is_file():
            dst_tool = tee_bin / static_tool
            shutil.copy2(src_tool, dst_tool)
            dst_tool.chmod(0o755)
    hex_root = tee_etc / "hexagonrpcd-root"
    (hex_root / "dsp").mkdir(parents=True, exist_ok=True)
    (hex_root / "sensors/config").mkdir(parents=True, exist_ok=True)
    sns_reg = args.vendor / "etc/hexagonrpcd-root/sensors/sns_reg.conf"
    if sns_reg.is_file():
        shutil.copy2(sns_reg, hex_root / "sensors/sns_reg.conf")
    for link_path, target in (
        (hex_root / "socinfo", "/sys/devices/soc0"),
        (hex_root / "sensors/registry", "/mnt/vendor/persist/sensors/registry/registry"),
    ):
        if link_path.exists() or link_path.is_symlink():
            link_path.unlink()
        os.symlink(target, link_path)

    # Resolve ALL non-bionic DT_NEEDED shared libraries from HyperOS 4 into /system/tee/lib64
    # so Android 17 TEE/WLAN binaries (hwservicemanager, pd-mapper, pm-service, wpa_supplicant,
    # keymaster, gatekeeper) never mix with the older recovery /system/lib64/libc++.so.
    # Keep bionic (libc.so, libm.so, libdl.so) from recovery /system/lib64 to match /system/bin/linker64.
    # Android 17 libbinder.so references C23 memset_explicit, satisfied via libtee_compat.so below.
    bionic = {"libc.so", "libm.so", "libdl.so", "ld-android.so"}
    sys_lib = vboot_rd / "system/lib64"
    for icu in ("libandroidicu.so", "libicuuc.so", "libicui18n.so"):
        src_icu = args.source_root / "system/lib64" / icu
        if src_icu.is_file() and not (sys_lib / icu).exists():
            shutil.copy2(src_icu, sys_lib / icu)

    search_dirs = [
        args.odm / "lib64",
        args.vendor / "lib64",
        args.vendor / "lib64/hw",
        args.system_ext / "lib64",
        args.system / "lib64",
        args.system / "lib64/bootstrap",
        sys_lib,
    ]
    queue = list(copied_bins)
    # Also seed dlopen'd QTI/TEE libs (qseecomd listeners + ODM Keymaster 4.1)
    for extra_lib in (
        "libQSEEComAPI.so", "libqtikeymaster4.so", "libkeymasterutils.so",
        "libkeymasterdeviceutils.so", "libkeymasterprovision.so", "libspcom.so",
        "librpmb.so", "libssd.so", "libdrmtime.so", "libdrmfs.so",
        "libqisl.so", "libspl.so", "libops.so",
    ):
        found = next((d / extra_lib for d in search_dirs if (d / extra_lib).is_file()), None)
        if found:
            dst = tee_lib / extra_lib
            shutil.copy2(found, dst)
            dst.chmod(0o644)
            queue.append(dst)

    seen = set()
    missing = []
    while queue:
        cur = queue.pop(0)
        for dep in needed(cur):
            if dep in seen or dep in bionic:
                continue
            seen.add(dep)
            found = next((d / dep for d in search_dirs if (d / dep).is_file()), None)
            if found is None:
                missing.append((cur.name, dep))
                continue
            dst = tee_lib / dep
            if not dst.exists():
                shutil.copy2(found, dst)
                dst.chmod(0o644)
            queue.append(dst)
    if missing:
        raise RuntimeError(f"Unresolved TEE/WLAN libraries: {missing}")
    compat_so = Path("hyperos4/skyward-nabu/work/tee-compat/libtee_compat.so")
    if compat_so.is_file():
        shutil.copy2(compat_so, tee_lib / "libtee_compat.so")
        (tee_lib / "libtee_compat.so").chmod(0o644)
        if (tee_lib / "libbinder.so").is_file():
            subprocess.run(
                ["patchelf", "--add-needed", "libtee_compat.so", str(tee_lib / "libbinder.so")],
                check=True,
            )
    print(f"[tee] Bundled {len(copied_bins)} binaries + {len(list(tee_lib.glob('*.so')))} libs in /system/tee/ (0 missing deps)")

    # Ensure ueventd grants system/qseecomd access to QSEECom, DMA heaps, and UFS RPMB sg* nodes
    ueventd_rc = vboot_rd / "system/etc/ueventd.rc"
    if ueventd_rc.is_file():
        ue_txt = ueventd_rc.read_text()
        qsee_rules = (
            "\n# QTI TEE / QSEECom / UFS RPMB for qseecomd (runs as system)\n"
            "/dev/qseecom                0666   system     drmrpc\n"
            "/dev/dma_heap/qcom,qseecom  0666   system     system\n"
            "/dev/dma_heap/qcom,qseecom-ta 0666 system     system\n"
            "/dev/sg*                    0666   system     system\n"
            "/dev/0:0:0:49476            0666   system     system\n"
            "/dev/ufs-bsg*               0666   system     system\n"
        )
        if "/dev/qseecom" not in ue_txt:
            ueventd_rc.write_text(ue_txt + qsee_rules)

    # 5. Install Dropbear SSH + BusyBox FTP + helper scripts
    sys_bin = vboot_rd / "system/bin"
    shutil.copy2(args.dropbear, sys_bin / "dropbearmulti")
    (sys_bin / "dropbearmulti").chmod(0o755)
    for link in ("dropbear", "dropbearkey", "scp"):
        lp = sys_bin / link
        if lp.exists() or lp.is_symlink():
            lp.unlink()
        os.symlink("dropbearmulti", lp)

    shutil.copy2(args.busybox, sys_bin / "busybox")
    (sys_bin / "busybox").chmod(0o755)

    # Ensure /system/etc/passwd has root with empty password for recovery Dropbear -B
    passwd_path = vboot_rd / "system/etc/passwd"
    passwd_path.parent.mkdir(parents=True, exist_ok=True)
    if not passwd_path.exists():
        passwd_path.write_text("root::0:0:root:/:/system/bin/sh\n")
        passwd_path.chmod(0o644)
    # Also symlink /etc/passwd if /etc is a dir and lacks passwd
    etc_passwd = vboot_rd / "etc/passwd"
    if (vboot_rd / "etc").is_dir() and not (vboot_rd / "etc").is_symlink() and not etc_passwd.exists():
        etc_passwd.write_text("root::0:0:root:/:/system/bin/sh\n")
        etc_passwd.chmod(0o644)

    scripts = {
        "start-ssh": """#!/system/bin/sh
PORT="${1:-2222}"
mkdir -p /tmp/dropbear /root/.ssh
if [ ! -f /tmp/dropbear/dropbear_ed25519_host_key ]; then
    /system/bin/dropbearkey -t ed25519 -f /tmp/dropbear/dropbear_ed25519_host_key >/dev/null 2>&1
fi
pkill -x dropbear 2>/dev/null || true
/system/bin/dropbear -r /tmp/dropbear/dropbear_ed25519_host_key -B -p "$PORT" -P /tmp/dropbear/dropbear.pid
IP=$(/system/bin/busybox ip -4 addr show wlan0 2>/dev/null | /system/bin/busybox awk '/inet /{print $2}' | cut -d/ -f1 | head -n 1)
echo "SSH started on port $PORT (empty root password or authorized_keys)"
[ -n "$IP" ] && echo "Connect: ssh -p $PORT root@$IP" || echo "WLAN IP not ready yet (enable WLAN first)"
""",
        "stop-ssh": """#!/system/bin/sh
pkill -x dropbear 2>/dev/null && echo "SSH stopped" || echo "SSH not running"
""",
        "start-ftp": """#!/system/bin/sh
PORT="${1:-2121}"
ROOT="${2:-/}"
pkill -f "busybox ftpd" 2>/dev/null || true
pkill -f "tcpsvd.*$PORT" 2>/dev/null || true
/system/bin/busybox tcpsvd -E 0.0.0.0 "$PORT" /system/bin/busybox ftpd -w "$ROOT" >/tmp/ftpd.log 2>&1 &
echo $! > /tmp/ftpd.pid
IP=$(/system/bin/busybox ip -4 addr show wlan0 2>/dev/null | /system/bin/busybox awk '/inet /{print $2}' | cut -d/ -f1 | head -n 1)
echo "FTP started on port $PORT (root=$ROOT, read-write)"
[ -n "$IP" ] && echo "Connect: ftp://$IP:$PORT" || echo "WLAN IP not ready yet (enable WLAN first)"
""",
        "stop-ftp": """#!/system/bin/sh
if [ -f /tmp/ftpd.pid ]; then kill $(cat /tmp/ftpd.pid) 2>/dev/null; rm -f /tmp/ftpd.pid; fi
pkill -f "tcpsvd.*ftpd" 2>/dev/null || true
echo "FTP stopped"
""",
    }
    for name, body in scripts.items():
        sp = sys_bin / name
        sp.write_text(body)
        sp.chmod(0o755)

    # 6. Repack vendor_boot_a with zstd -19
    vboot_vr_zstd = pack_cpio_zstd(vboot_rd)
    vboot_img = rebuild_vendor_boot_v3(orig_vb, vboot_vr_zstd)
    vboot_out = args.out / "skyward-nabu-vendor_boot.img"
    vboot_out.write_bytes(vboot_img)
    print(f"[vendor_boot] {vboot_out.name}: vr={len(vboot_vr_zstd)/1048576:.2f} MiB, total={len(vboot_img)/1048576:.2f} MiB (limit 96.00 MiB)")


if __name__ == "__main__":
    main()
