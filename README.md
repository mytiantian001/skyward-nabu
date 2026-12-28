# Skyward Recovery device configuration for Xiaomi Pad 5 (nabu)

Unofficial **Skyward v0.6.1+** port for **Xiaomi Pad 5 (`nabu`)** running **HyperOS 4 / Android 17** on **ACK 6.18.39**, maintained by **mytiantian001**.

[Releases](https://github.com/mytiantian001/android_device_xiaomi_nabu_skyward/releases) · [GitHub](https://github.com/mytiantian001/) · [Coolapk](https://www.coolapk.com/u/4430874) · [Skyward upstream](https://github.com/kirklin/skyward)

## Device

| Item | Configuration |
| --- | --- |
| Device | Xiaomi Pad 5 (`nabu` / `21051182C`) |
| SoC | Qualcomm Snapdragon 860 (SM8150) |
| Display | 1600 × 2560 LCD, 360 dpi, 11.0" (Pad UI + SLPI auto-rotation `0°/90°/270°`) |
| Layout | A/B, split `boot_a` (dual-boot init) + self-contained `vendor_boot_a` |
| Kernel | ACK `6.18.39` (`qseecom.ko` with CE0 ICC + PRNG AHB clock voting) |
| Tested ROM | HyperOS 4 Beta 1 (`OS4.0.4.0.XNXCNXM`, Android 17 / SDK 37, SELinux Enforcing) |
| Maintainer | mytiantian001 — [GitHub](https://github.com/mytiantian001/), [Coolapk](https://www.coolapk.com/u/4430874) |

## Verified Features

- **Dual-Boot Split Layout (`boot_a` + `vendor_boot_a`)**:
  - `skyward-nabu-boot-vboot-split.img` (`47.02 MiB`, `boot_rd = 2.28 MiB`): minimal dual-boot init chain (`init.real` routing normal boot to `/init.google` and recovery to `/system/bin/init`).
  - `skyward-nabu-vendor_boot.img` (`33.26 MiB`, `vendor_rd = 33.11 MiB`, DTB with `cam-req-mgr`): combined ramdisk **`35.39 MiB`**, safely under SM8150 ABL's ~40 MiB limit.
- **Self-Contained FBE `/data` Decryption (No `/vendor` Required)**:
  - Bundles `qseecomd`, `android.hardware.keymaster@4.1-service-qti`, `android.hardware.gatekeeper@1.0-service-qti`, `libtee_compat.so`, all 49 non-bionic shared libraries, `qseecom.ko` (CE0 ICC + PRNG AHB clock voting, zero RCU stalls), and UFS RPMB device permissions (`/dev/0:0:0:49476`, `/dev/ufs-bsg*`) inside `vendor_boot` (`/system/tee/`).
  - Verified bidirectional `/data` decryption (both unencrypted/default and **lockscreen password-protected** FBE userdata) between HyperOS 4 and Skyward Recovery without disturbing existing data.
- **Self-Contained Wi-Fi (`ath10k_snoc` + `wpa_supplicant v2.11`)**:
  - Bundles `modem.mbn`, `wlanmdsp.mbn`, `ath10k/WCN3990/hw1.0/*`, `irsc_util`, `pd-mapper`, `pm-service`, `pm-proxy`, `cnss-daemon`, `tqftpserv`, `rmtfs`, and patched `wpa_supplicant` inside `vendor_boot` so Wi-Fi works even if `super`/`vendor` is wiped or damaged.
- **Tablet Experience**:
  - Pad split-pane UI + SLPI hardware accelerometer auto-rotation (`0°/90°/270°` via bundled `slpi.mbn`, `hexagonrpcd`, `nabu-ssc`).
  - 15-language About page, status bar layout fixes, vibration motor disabled (nabu has no vibrator).
  - Bundled Dropbear SSH (`start-ssh` / `stop-ssh`) and BusyBox FTP (`start-ftp` / `stop-ftp`).

## Source Layout

```text
nabu.toml                     Device, display, service and maintainer configuration
upstream.json                 Pinned Skyward upstream commit (0fce28de) and toolchain
patches/                      Skyward source patches relative to upstream commit
recovery/root/                Recovery init, QCOM and USB configuration
helpers/                      Keymaster, servicemanager and browser launchers
scripts/pack-vboot-split.py   Split boot_a + self-contained vendor_boot_a packer
scripts/                      ROM extraction, dependency collection and verification
browser/                      WPE WebKit bridge and optional browser runtime build
docs/                         Porting notes and hardware validation logs
kernel/nabu.config            Reference kernel configuration
```

## Flashing (Split Dual-Boot Images)

From Fastboot on an unlocked `nabu` running the matching ACK 6.18.39 HyperOS 4 build:

```bash
fastboot flash boot_a skyward-nabu-boot-vboot-split.img
fastboot flash vendor_boot_a skyward-nabu-vendor_boot.img
fastboot reboot
```

- Normal boot launches **HyperOS 4**.
- `adb reboot recovery` or holding **Volume Up + Power** launches **Skyward Recovery**.

## Build

Requires Linux with Git, Python 3.11+, `zstd`, `cpio`, `patchelf`, `llvm-strip`, Rust **1.100.0** (`aarch64-linux-android`), **Android NDK r29**, and `cargo-ndk`.

```bash
git clone https://github.com/mytiantian001/android_device_xiaomi_nabu_skyward.git
cd android_device_xiaomi_nabu_skyward

python3 bootstrap.py
./build.sh
python3 scripts/pack-vboot-split.py
```

## Credits and License

- Current maintainer & HyperOS 4 / ACK 6.18.39 / v0.6.1+ port: **mytiantian001** ([GitHub](https://github.com/mytiantian001/), [Coolapk](https://www.coolapk.com/u/4430874))
- Original `nabu` Skyward 0.3.1 device adaptation: **Seimo**
- Upstream Skyward Recovery: **kirklin and Skyward contributors** ([github.com/kirklin/skyward](https://github.com/kirklin/skyward))

Adaptation sources and patches are licensed under **GPL-3.0**; extracted ROM components retain their original licenses. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
