#!/usr/bin/env python3
"""cablebench — classify USB cables by their negotiated link speed (macOS).

The idea: a USB cable's wiring class is revealed the instant a device
enumerates. Plug a known-fast device (e.g. an RTL9210B 10Gbps NVMe
enclosure) into a known-fast port (front USB-C or rear TB on the M4 mini)
through the cable under test, and the negotiated link speed IS the cable:

    480 Mb/s  -> USB 2.0 wiring only ("charge/sync" cable)  ~40 MB/s
    5 Gb/s    -> USB 3.x Gen 1                              ~450 MB/s
    10 Gb/s   -> USB 3.x Gen 2                              ~900+ MB/s

Subcommands:
    scan    one-shot: list every USB device with its negotiated speed
    test    interactive cable-sorting session (plug/classify/label/unplug),
            logs results to cables.csv
    watch   live view of attach/detach/speed changes (flaky-cable hunting)
    log     print the cables.csv results table

Reads ioreg only (system_profiler SPUSBDataType is empty on this machine).
Python 3.9 stdlib only. No sudo needed.
"""

import argparse
import csv
import datetime
import fcntl
import os
import plistlib
import subprocess
import sys
import time

CSV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cables.csv")
CSV_FIELDS = [
    "timestamp", "label", "class", "negotiated", "negotiated_bps",
    "write_MBps", "read_MBps", "device", "port", "notes",
]

# 'Device Speed' enum fallback (classic IOUSB), used if UsbLinkSpeed is absent.
DEVICE_SPEED_ENUM = {
    0: 1_500_000,
    1: 12_000_000,
    2: 480_000_000,
    3: 5_000_000_000,
    4: 10_000_000_000,
    5: 20_000_000_000,
}

# (min_bps, sticker, human verdict) — checked in descending order.
SPEED_CLASSES = [
    (20_000_000_000, "20G", "USB 3.2 Gen 2x2 — 20 Gb/s (rare; Macs don't negotiate this)"),
    (10_000_000_000, "10G", "USB 3.x Gen 2 — 10 Gb/s (~900-1000 MB/s). Full speed for the NVMe enclosures."),
    (5_000_000_000, "5G", "USB 3.x Gen 1 — 5 Gb/s (~400-450 MB/s)."),
    (480_000_000, "USB2", "USB 2.0 wiring only — 480 Mb/s (~35-42 MB/s). Charge/sync-class cable."),
    (0, "1.x", "USB 1.x link (12 Mb/s or less) — adapter/HID-class link, not a storage-class result."),
]


def fmt_speed(bps):
    if bps is None:
        return "?"
    if bps >= 1_000_000_000:
        v = bps / 1_000_000_000
        return ("%g Gb/s" % v)
    return ("%g Mb/s" % (bps / 1_000_000))


def classify(bps):
    """Return (sticker, verdict) for a negotiated speed in bits/sec."""
    if bps is None:
        return ("?", "unknown link speed")
    for min_bps, sticker, verdict in SPEED_CLASSES:
        if bps >= min_bps:
            return (sticker, verdict)
    return ("?", "unknown link speed")


def _run_plist(cmd):
    out = subprocess.run(cmd, capture_output=True).stdout
    if not out.strip():
        return None
    try:
        return plistlib.loads(out)
    except Exception:
        return None


def usb_snapshot():
    """Return {(locationID, sessionID): device-dict} for all USB devices.

    Returns None (not {}) if ioreg/plist parsing failed, so callers can tell
    "bus is empty" from "poll failed" — a failed poll must never be read as
    "everything just detached".
    """
    root = _run_plist(["ioreg", "-p", "IOUSB", "-a", "-l", "-w0"])
    if root is None:
        return None
    devices = {}

    def node_speed(node):
        bps = node.get("UsbLinkSpeed")
        if bps is None:
            bps = DEVICE_SPEED_ENUM.get(node.get("Device Speed"))
        return bps

    def walk(node, parent_speed, ext_hub_bps):
        cls = node.get("IOObjectClass", "") or ""
        is_dev = cls == "IOUSBHostDevice" or cls.endswith("USBHostDevice")
        child_parent = parent_speed
        child_ext = ext_hub_bps
        if is_dev:
            loc = node.get("locationID")
            sess = node.get("sessionID")
            bps = node_speed(node)
            bclass = node.get("bDeviceClass")
            if bclass == 9:
                kind = "hub"
            elif bclass == 17:
                kind = "billboard"
            else:
                kind = "device"
            name = node.get("USB Product Name") or node.get("IORegistryEntryName") or "?"
            if isinstance(name, bytes):
                name = name.decode("utf-8", "replace")
            vendor = node.get("USB Vendor Name") or ""
            if isinstance(vendor, bytes):
                vendor = vendor.decode("utf-8", "replace")
            devices[(loc, sess)] = {
                "name": name.strip(),
                "vendor": vendor.strip(),
                "locationID": loc,
                "sessionID": sess,
                "bps": bps,
                "kind": kind,
                "parent_bps": parent_speed,
                "ext_hub_bps": ext_hub_bps,
            }
            child_parent = bps
            # Apple's internal root-hub faces are the port itself, not an
            # external hub — a 480M link under them is the cable's own fault.
            if kind == "hub" and "apple" not in vendor.lower():
                child_ext = bps
        for ch in node.get("IORegistryEntryChildren") or []:
            if isinstance(ch, dict):
                walk(ch, child_parent, child_ext)

    walk(root, None, None)
    return devices


def hub_capped(dev):
    """True if an EXTERNAL hub upstream caps this device's negotiated speed."""
    ext = dev.get("ext_hub_bps")
    return ext is not None and dev["bps"] is not None and ext <= dev["bps"]


def fmt_loc(loc):
    if isinstance(loc, int):
        return "0x%08X" % loc
    return str(loc)


def bsd_disk_for_location(location_id):
    """Whole-disk BSD name (e.g. 'disk8') for the USB device at location_id.

    ioreg -r -c only lists TOPMOST matches; devices behind any hub (which on
    the M4 mini means every front-port device — they route through an internal
    Apple hub) only appear as nested children, so we must recurse.
    """
    entries = _run_plist(["ioreg", "-r", "-c", "IOUSBHostDevice", "-a", "-l", "-w0"])
    if not entries:
        return None
    if isinstance(entries, dict):
        entries = [entries]

    def find_dev(node):
        if (node.get("IOObjectClass") == "IOUSBHostDevice"
                and node.get("locationID") == location_id):
            return node
        for ch in node.get("IORegistryEntryChildren") or []:
            if isinstance(ch, dict):
                got = find_dev(ch)
                if got:
                    return got
        return None

    def find_media(node):
        if node.get("IOObjectClass") == "IOMedia" and node.get("Whole"):
            bsd = node.get("BSD Name")
            if isinstance(bsd, bytes):
                bsd = bsd.decode("utf-8", "replace")
            if bsd:
                return bsd
        for ch in node.get("IORegistryEntryChildren") or []:
            if isinstance(ch, dict):
                got = find_media(ch)
                if got:
                    return got
        return None

    for entry in entries:
        dev = find_dev(entry)
        if dev is not None:
            return find_media(dev)
    return None


def volumes_for_disk(bsd):
    """Mounted volume paths whose storage lives on whole-disk `bsd`."""
    vols = []
    if not bsd:
        return vols
    try:
        names = sorted(os.listdir("/Volumes"))
    except OSError:
        return vols
    for name in names:
        path = os.path.join("/Volumes", name)
        if not os.path.ismount(path):
            continue
        info = _run_plist(["diskutil", "info", "-plist", path])
        if not info:
            continue
        stores = []
        for s in info.get("APFSPhysicalStores") or []:
            if isinstance(s, dict):
                stores.append(s.get("APFSPhysicalStore", ""))
        parent = info.get("ParentWholeDisk", "")
        if parent == bsd or any(st == bsd or st.startswith(bsd + "s") for st in stores):
            vols.append(path)
    return vols


def io_test(volume, size_mib=512):
    """fsync-write then uncached-read a temp file. Returns (write_MBps, read_MBps)."""
    path = os.path.join(volume, ".cablebench-io-test.tmp")
    chunk = os.urandom(8 * 1024 * 1024)
    n_chunks = max(1, int(size_mib) // 8)
    try:
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            # F_NOCACHE on the write too — otherwise the read pass below is
            # served from the unified buffer cache and measures RAM, not disk.
            fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)
            written = 0
            t0 = time.monotonic()
            for _ in range(n_chunks):
                mv = memoryview(chunk)
                while mv:
                    n = os.write(fd, mv)
                    written += n
                    mv = mv[n:]
            os.fsync(fd)
            w_elapsed = max(time.monotonic() - t0, 1e-6)
        finally:
            os.close(fd)

        fd = os.open(path, os.O_RDONLY)
        try:
            fcntl.fcntl(fd, fcntl.F_NOCACHE, 1)
            read_bytes = 0
            t0 = time.monotonic()
            while True:
                got = os.read(fd, 8 * 1024 * 1024)
                if not got:
                    break
                read_bytes += len(got)
            r_elapsed = max(time.monotonic() - t0, 1e-6)
        finally:
            os.close(fd)
        return (written / 1_000_000 / w_elapsed, read_bytes / 1_000_000 / r_elapsed)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def print_device_line(dev, prefix="  "):
    sticker, _ = classify(dev["bps"])
    kind = "" if dev["kind"] == "device" else " [%s]" % dev["kind"]
    warn = ""
    if hub_capped(dev):
        warn = "  << capped by an external hub (%s uplink), not the cable" % fmt_speed(dev["ext_hub_bps"])
    print("%s%-34s %-9s %-6s %s%s%s" % (
        prefix, (dev["name"] or "?")[:34], fmt_speed(dev["bps"]), sticker,
        fmt_loc(dev["locationID"]), kind, warn))


def cmd_scan(_args):
    devices = usb_snapshot()
    if devices is None:
        print("ioreg parse failed — could not read the USB bus.")
        return 1
    if not devices:
        print("No USB devices found.")
        return 1
    print("%-34s %-9s %-6s %s" % ("device", "link", "class", "port"))
    print("-" * 78)
    for dev in sorted(devices.values(), key=lambda d: (d["locationID"] or 0)):
        print_device_line(dev, prefix="")
    print()
    print("Ceilings: front USB-C ports = 10 Gb/s; rear TB4 = 10 Gb/s for USB3 devices;")
    print("anything behind the VIA USB2 hub is capped at 480 Mb/s regardless of cable.")
    return 0


def next_label():
    n = 0
    if os.path.exists(CSV_PATH):
        try:
            with open(CSV_PATH, newline="") as f:
                for row in csv.DictReader(f):
                    lab = (row.get("label") or "").strip()
                    if lab.upper().startswith("C") and lab[1:].isdigit():
                        n = max(n, int(lab[1:]))
        except Exception:
            pass
    return "C%02d" % (n + 1)


def log_row(row):
    new = not os.path.exists(CSV_PATH) or os.path.getsize(CSV_PATH) == 0
    with open(CSV_PATH, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


def wait_for(condition, timeout, poll=1.0, dots=True):
    """Poll usb_snapshot() until condition(snapshot) returns truthy or timeout.

    Failed polls (snapshot None) are skipped — never fed to the condition.
    """
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        snap = usb_snapshot()
        if snap is not None:
            got = condition(snap)
            if got:
                return got
        if dots:
            sys.stdout.write(".")
            sys.stdout.flush()
        time.sleep(poll)
    return None


def cmd_test(args):
    print("cablebench — cable sorting session")
    print("Test device: use a 10 Gb/s-capable device (RTL9210B NVMe enclosure).")
    print("Port: front USB-C or rear TB port, NEVER the external hub.")
    print("Log: %s" % CSV_PATH)
    print()
    while True:
        default = next_label()
        # Baseline BEFORE the prompt: if the device gets plugged in while the
        # user is typing the label, it still counts as freshly attached.
        baseline_snap = usb_snapshot()
        try:
            label = input("Cable label [%s] (q to quit): " % default).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if label.lower() == "q":
            break
        label = label or default
        if baseline_snap is None:
            baseline_snap = usb_snapshot() or {}
        baseline = set(baseline_snap.keys())

        try:
            print("-> Plug the test device in NOW using cable %s " % label, end="", flush=True)

            def new_nonhub(snap):
                fresh = [d for k, d in snap.items() if k not in baseline and d["kind"] != "hub"]
                return fresh or None

            fresh = wait_for(new_nonhub, timeout=args.timeout)
            print()

            row = {
                "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                "label": label,
                "write_MBps": "", "read_MBps": "", "notes": "",
                "device": "", "port": "",
            }

            if not fresh:
                row["class"] = "DEAD"
                row["negotiated"] = "none"
                row["negotiated_bps"] = 0
                row["notes"] = "no enumeration in %ds: charge-only or broken cable" % args.timeout
                print("   NOTHING enumerated in %ds." % args.timeout)
                print("   VERDICT: charge-only or dead cable. Sticker: <<%s - PWR ONLY>>" % label)
                log_row(row)
                continue

            # Give the link a moment to settle (some devices retrain), then re-read.
            time.sleep(2.0)
            snap = usb_snapshot()
            if snap is not None:
                fresh = [d for k, d in snap.items() if k not in baseline and d["kind"] != "hub"] or fresh

            # Prefer a real device over a billboard if both appeared.
            fresh.sort(key=lambda d: (d["kind"] != "device", -(d["bps"] or 0)))
            dev = fresh[0]
            sticker, verdict = classify(dev["bps"])
            row["device"] = dev["name"]
            row["port"] = fmt_loc(dev["locationID"])
            row["negotiated"] = fmt_speed(dev["bps"])
            row["negotiated_bps"] = dev["bps"] or 0
            row["class"] = sticker

            print("   detected: %s @ %s — negotiated %s" % (dev["name"], fmt_loc(dev["locationID"]), fmt_speed(dev["bps"])))
            if dev["kind"] == "billboard" and len(fresh) == 1:
                row["class"] = "USB2*"
                row["notes"] = "only a billboard device appeared: data pairs likely dead"
                print("   Only an alt-mode billboard appeared — SuperSpeed data pairs likely dead.")
            if hub_capped(dev):
                row["notes"] = (row["notes"] + "; " if row["notes"] else "") + "capped by external hub - retest on a direct port"
                print("   !! Device is behind an external hub (%s uplink) — the hub caps this test."
                      % fmt_speed(dev["ext_hub_bps"]))
                print("      Retest on a front or rear port plugged directly into the Mac.")
            print("   VERDICT: %s" % verdict)
            print("   Sticker: <<%s - %s>>" % (label, row["class"]))

            bsd = bsd_disk_for_location(dev["locationID"])
            if args.io != "off" and bsd:
                vols = wait_for(lambda _s: volumes_for_disk(bsd), timeout=15, dots=False) or []
                if vols:
                    vol = vols[0]
                    print("   IO test on %s (%d MiB)..." % (vol, args.size), end="", flush=True)
                    try:
                        w_mbps, r_mbps = io_test(vol, args.size)
                        row["write_MBps"] = "%.0f" % w_mbps
                        row["read_MBps"] = "%.0f" % r_mbps
                        print(" write %.0f MB/s, read %.0f MB/s" % (w_mbps, r_mbps))
                    except OSError as e:
                        print(" unavailable (%s) — link class above is still valid" % e)
                else:
                    print("   (no mounted volume appeared for %s; skipping IO test)" % bsd)

            # Log now — nothing below changes the row, and a Ctrl-C during the
            # unplug wait must not throw away a finished measurement.
            log_row(row)
            print("   logged %s as %s" % (label, row["class"]))

            if bsd:
                r = subprocess.run(["diskutil", "unmountDisk", bsd], capture_output=True, text=True)
                if r.returncode == 0:
                    print("   %s unmounted — safe to unplug." % bsd)
                else:
                    print("   !! Could not unmount %s (%s). Eject manually before unplugging!"
                          % (bsd, (r.stderr or r.stdout).strip()))
            else:
                print("   !! Could not locate this device's disk — if it has a mounted volume,")
                print("      eject it in Finder before unplugging!")

            print("-> Unplug the cable now ", end="", flush=True)
            gone_key = (dev["locationID"], dev["sessionID"])
            gone = wait_for(lambda snap: None if gone_key in snap else True, timeout=120)
            print(" gone." if gone else " still attached after 120s — continuing anyway.")
            print()
        except KeyboardInterrupt:
            print("\ninterrupted — ending session")
            break

    # Session summary
    if os.path.exists(CSV_PATH):
        print("\nSession log so far:")
        cmd_log(None)
    return 0


def cmd_watch(_args):
    print("Watching the USB bus (Ctrl-C to stop). Plug/unplug events and link speeds:")
    prev = usb_snapshot() or {}
    try:
        while True:
            time.sleep(1.0)
            cur = usb_snapshot()
            if cur is None:
                continue
            for key, dev in cur.items():
                if key not in prev:
                    ts = datetime.datetime.now().strftime("%H:%M:%S")
                    print("[%s] + attached:" % ts)
                    print_device_line(dev)
            for key, dev in prev.items():
                if key not in cur:
                    ts = datetime.datetime.now().strftime("%H:%M:%S")
                    print("[%s] - detached: %s (%s, was %s)" % (
                        ts, dev["name"], fmt_loc(dev["locationID"]), fmt_speed(dev["bps"])))
            prev = cur
    except KeyboardInterrupt:
        print()
    return 0


def cmd_log(_args):
    if not os.path.exists(CSV_PATH):
        print("No results yet (%s does not exist). Run: cablebench.py test" % CSV_PATH)
        return 1
    with open(CSV_PATH, newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        print("cables.csv is empty.")
        return 1
    print("%-6s %-6s %-10s %-8s %-8s %-20s %s" % (
        "label", "class", "link", "write", "read", "when", "notes"))
    print("-" * 90)
    for r in rows:
        print("%-6s %-6s %-10s %-8s %-8s %-20s %s" % (
            r.get("label", ""), r.get("class", ""), r.get("negotiated", ""),
            (r.get("write_MBps") or "-"), (r.get("read_MBps") or "-"),
            r.get("timestamp", ""), r.get("notes", "")))
    return 0


def main():
    p = argparse.ArgumentParser(description="Classify USB cables by negotiated link speed.")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("scan", help="list current USB devices with negotiated speeds")
    t = sub.add_parser("test", help="interactive cable-sorting session")
    t.add_argument("--timeout", type=int, default=45, help="seconds to wait for enumeration (default 45)")
    t.add_argument("--io", choices=["auto", "off"], default="off",
                   help="also run a disk throughput test on the device's volume (default off)")
    t.add_argument("--size", type=int, default=512, help="IO test size in MiB (default 512)")
    sub.add_parser("watch", help="live attach/detach monitor (flaky-cable hunting)")
    sub.add_parser("log", help="print the results table")
    args = p.parse_args()
    if args.cmd == "scan":
        return cmd_scan(args)
    if args.cmd == "test":
        return cmd_test(args)
    if args.cmd == "watch":
        return cmd_watch(args)
    if args.cmd == "log":
        return cmd_log(args)
    p.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
