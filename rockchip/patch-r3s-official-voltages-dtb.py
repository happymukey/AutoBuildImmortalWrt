#!/usr/bin/env python3
"""Sync FriendlyElec official RK3566 L0 CPU OPP & vdd_logic (950 mV) into ImmortalWrt DTB/FIT.

Matches FriendlyElec BSP kernel (`friendlyarm/kernel-rockchip@nanopi6-v6.1.y` rk356x.dtsi):
  1. /opp-table-0/opp-1416000000 opp-microvolt -> (1025000, 1025000, 1150000) [1025 mV, L0]
  2. /opp-table-0/opp-1608000000 opp-microvolt -> (1100000, 1100000, 1150000) [1100 mV, L0]
  3. /opp-table-0/opp-1800000000 opp-microvolt -> (1150000, 1150000, 1150000) [1150 mV, L0]
  4. Remove /opp-table-0/opp-1992000000 (RK3568 overclock OPP accidentally left in RK3566 DTB)
  5. /i2c@fdd40000/pmic@20/regulators/DCDC_REG1 (vdd_logic):
       regulator-min-microvolt = 950000
       regulator-max-microvolt = 950000
     (aligns with official RK3566 mbist-vmin highest safe floor; triggers apply_uV at boot)

When patching a FIT image (kernel.img), updates fdt-1 length, FIT header offsets/sizes,
and /images/fdt-1/hash-* digests (crc32/sha1/sha256) while asserting kernel-1 is untouched.

Subcommands:
  patch-dtb <input.dtb> [--output <out.dtb>]
  patch-fit <input.img> [--output <out.img>]
  verify    <path>      (supports .dtb, FIT .img/.bin, and .img.gz)
"""

import argparse
import gzip
import hashlib
import os
import struct
import sys
import zlib
from pathlib import Path

FDT_MAGIC = 0xD00DFEED
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9

OPP_TARGETS = {
    "/opp-table-0/opp-1416000000": (1416000000, (1025000, 1025000, 1150000)),
    "/opp-table-0/opp-1608000000": (1608000000, (1100000, 1100000, 1150000)),
    "/opp-table-0/opp-1800000000": (1800000000, (1150000, 1150000, 1150000)),
}
OPP_1992_PATH = "/opp-table-0/opp-1992000000"
VDD_LOGIC_PATH = "/i2c@fdd40000/pmic@20/regulators/DCDC_REG1"
VDD_LOGIC_TARGET_UV = 950000


def _parse_header(blob: bytes) -> dict:
    if len(blob) < 40:
        raise ValueError(f"Blob too small for FDT header: {len(blob)} bytes")
    fields = struct.unpack(">10I", blob[:40])
    hdr = dict(
        zip(
            (
                "magic",
                "totalsize",
                "off_dt_struct",
                "off_dt_strings",
                "off_mem_rsvmap",
                "version",
                "last_comp_version",
                "boot_cpuid_phys",
                "size_dt_strings",
                "size_dt_struct",
            ),
            fields,
        )
    )
    if hdr["magic"] != FDT_MAGIC:
        raise ValueError(f"Invalid FDT magic: 0x{hdr['magic']:08x}")
    if hdr["version"] < 17 or hdr["last_comp_version"] > 17:
        raise ValueError(f"Unsupported FDT version: {hdr['version']}/{hdr['last_comp_version']}")
    if hdr["totalsize"] > len(blob):
        raise ValueError(f"FDT totalsize ({hdr['totalsize']}) exceeds buffer ({len(blob)})")
    if hdr["off_dt_struct"] + hdr["size_dt_struct"] > hdr["totalsize"]:
        raise ValueError("FDT struct block exceeds totalsize")
    if hdr["off_dt_strings"] + hdr["size_dt_strings"] > hdr["totalsize"]:
        raise ValueError("FDT strings block exceeds totalsize")
    return hdr


def parse_fdt(blob: bytes, exact_size: bool = True) -> tuple[dict, dict, dict]:
    hdr = _parse_header(blob)
    if exact_size and hdr["totalsize"] != len(blob):
        raise ValueError(f"FDT totalsize ({hdr['totalsize']}) != buffer length ({len(blob)})")
    off_struct = hdr["off_dt_struct"]
    end_struct = off_struct + hdr["size_dt_struct"]
    off_strings = hdr["off_dt_strings"]
    sz_strings = hdr["size_dt_strings"]

    pos = off_struct
    stack: list[str] = []
    node_spans: dict[str, tuple[int, int]] = {}
    node_starts: dict[str, int] = {}
    nodes: dict[str, dict[str, tuple[int, int, int, bytes]]] = {}
    saw_end = False

    while pos < end_struct:
        if pos + 4 > end_struct:
            raise ValueError(f"Truncated FDT token at offset {pos}")
        tok = struct.unpack(">I", blob[pos : pos + 4])[0]
        tok_off = pos
        pos += 4

        if tok == FDT_BEGIN_NODE:
            nul = blob.index(b"\x00", pos, end_struct)
            name = blob[pos:nul].decode("ascii")
            pos = (nul + 4) & ~3
            path = "/" + "/".join(s for s in stack + [name] if s)
            if path in nodes:
                raise ValueError(f"Duplicate node path: {path}")
            stack.append(name)
            node_starts[path] = tok_off
            nodes[path] = {}
        elif tok == FDT_END_NODE:
            if not stack:
                raise ValueError(f"Unexpected FDT_END_NODE at {tok_off}")
            path = "/" + "/".join(s for s in stack if s)
            node_spans[path] = (node_starts[path], pos)
            stack.pop()
        elif tok == FDT_PROP:
            if pos + 8 > end_struct:
                raise ValueError(f"Truncated FDT_PROP header at {tok_off}")
            plen, nameoff = struct.unpack(">2I", blob[pos : pos + 8])
            pos += 8
            if nameoff >= sz_strings:
                raise ValueError(f"Property nameoff {nameoff} out of bounds ({sz_strings})")
            nend = blob.index(b"\x00", off_strings + nameoff, off_strings + sz_strings)
            pname = blob[off_strings + nameoff : nend].decode("ascii")
            val_off = pos
            val_end = pos + plen
            if val_end > end_struct:
                raise ValueError(f"Property {pname} exceeds struct block")
            val = blob[val_off:val_end]
            pos = (val_end + 3) & ~3
            if not stack:
                raise ValueError(f"FDT_PROP {pname} outside any node")
            path = "/" + "/".join(s for s in stack if s)
            if pname in nodes[path]:
                raise ValueError(f"Duplicate property {path}/{pname}")
            nodes[path][pname] = (plen, val_off, tok_off, val)
        elif tok == FDT_NOP:
            continue
        elif tok == FDT_END:
            saw_end = True
            break
        else:
            raise ValueError(f"Unknown FDT token 0x{tok:08x} at offset {tok_off}")

    if not saw_end or stack:
        raise ValueError("Malformed FDT structure (missing FDT_END or unclosed nodes)")
    return hdr, node_spans, nodes


def _get_compat_list(nodes: dict) -> list[str]:
    compat = nodes.get("/", {}).get("compatible")
    if not compat:
        return []
    return [c.decode("ascii", "replace") for c in compat[3].split(b"\x00") if c]


def _find_cpu_supply_max_uv(nodes: dict) -> tuple[str, int]:
    supply = nodes.get("/cpus/cpu@0", {}).get("cpu-supply")
    if not supply or supply[0] != 4:
        raise ValueError("Missing or invalid /cpus/cpu@0/cpu-supply")
    target_ph = supply[3]
    for path, props in nodes.items():
        ph = props.get("phandle")
        if ph and ph[3] == target_ph:
            mx = props.get("regulator-max-microvolt")
            if not mx or mx[0] != 4:
                raise ValueError(f"Regulator {path} missing regulator-max-microvolt")
            return path, struct.unpack(">I", mx[3])[0]
    raise ValueError("cpu-supply regulator phandle not found")


def _check_dtb_invariants(nodes: dict) -> tuple[str, int]:
    compats = _get_compat_list(nodes)
    if "rockchip,rk3566" not in compats:
        raise ValueError(f"DTB compatible {compats} does not contain rockchip,rk3566")
    reg_path, reg_max_uv = _find_cpu_supply_max_uv(nodes)
    max_needed = max(v[0] for _, v in OPP_TARGETS.values())
    if reg_max_uv < max_needed:
        raise ValueError(f"Regulator {reg_path} max-microvolt ({reg_max_uv}) < {max_needed}")
    for path, (hz, _) in OPP_TARGETS.items():
        if path not in nodes:
            raise ValueError(f"Missing {path} in DTB")
        hz_prop = nodes[path].get("opp-hz")
        if not hz_prop or hz_prop[0] != 8 or struct.unpack(">Q", hz_prop[3])[0] != hz:
            raise ValueError(f"Unexpected opp-hz in {path}")
        mv_prop = nodes[path].get("opp-microvolt")
        if not mv_prop or mv_prop[0] != 12:
            raise ValueError(f"Unexpected opp-microvolt length in {path}")
    if VDD_LOGIC_PATH not in nodes:
        raise ValueError(f"Missing {VDD_LOGIC_PATH} in DTB")
    logic = nodes[VDD_LOGIC_PATH]
    if logic.get("regulator-name", (0, 0, 0, b""))[3] != b"vdd_logic\x00":
        raise ValueError(f"{VDD_LOGIC_PATH} regulator-name is not vdd_logic")
    for k in ("regulator-min-microvolt", "regulator-max-microvolt"):
        prop = logic.get(k)
        if not prop or prop[0] != 4:
            raise ValueError(f"{VDD_LOGIC_PATH}/{k} missing or not u32")
    return reg_path, reg_max_uv


def _diff_parsed_nodes(orig_nodes: dict, new_nodes: dict) -> tuple[set[str], set[str], list[str]]:
    orig_paths = set(orig_nodes.keys())
    new_paths = set(new_nodes.keys())
    removed = orig_paths - new_paths
    added = new_paths - orig_paths
    changed_props: list[str] = []
    for path in sorted(orig_paths & new_paths):
        op = orig_nodes[path]
        np = new_nodes[path]
        for k in sorted(set(op.keys()) | set(np.keys())):
            if k not in op:
                changed_props.append(f"+{path}/{k}")
            elif k not in np:
                changed_props.append(f"-{path}/{k}")
            elif op[k][3] != np[k][3]:
                changed_props.append(f"~{path}/{k}")
    return removed, added, changed_props


def verify_dtb_bytes(dtb: bytes) -> dict:
    hdr, _, nodes = parse_fdt(dtb, exact_size=True)
    reg_path, reg_max_uv = _check_dtb_invariants(nodes)
    if OPP_1992_PATH in nodes:
        raise ValueError(f"DTB verification FAILED: {OPP_1992_PATH} still present")
    opps_out = {}
    for path, (_, expected) in OPP_TARGETS.items():
        mv = struct.unpack(">3I", nodes[path]["opp-microvolt"][3])
        if mv != expected:
            raise ValueError(f"DTB verify FAILED: {path}/opp-microvolt={mv}, expected {expected}")
        opps_out[path] = mv
    logic = nodes[VDD_LOGIC_PATH]
    lmin = struct.unpack(">I", logic["regulator-min-microvolt"][3])[0]
    lmax = struct.unpack(">I", logic["regulator-max-microvolt"][3])[0]
    if lmin != VDD_LOGIC_TARGET_UV or lmax != VDD_LOGIC_TARGET_UV:
        raise ValueError(
            f"DTB verify FAILED: vdd_logic min/max=({lmin}, {lmax}), expected {VDD_LOGIC_TARGET_UV}"
        )
    return {
        "totalsize": hdr["totalsize"],
        "compatible": _get_compat_list(nodes),
        "regulator": reg_path,
        "regulator_max_uv": reg_max_uv,
        "opp_uv": opps_out,
        "opp_1992_present": False,
        "vdd_logic_uv": (lmin, lmax),
    }


def patch_dtb_bytes(dtb: bytes) -> tuple[bytes, dict]:
    hdr, spans, nodes = parse_fdt(dtb, exact_size=True)
    _check_dtb_invariants(nodes)
    orig_tail_margin = hdr["totalsize"] - (hdr["off_dt_strings"] + hdr["size_dt_strings"])
    orig_gap = hdr["off_dt_strings"] - (hdr["off_dt_struct"] + hdr["size_dt_struct"])

    buf = bytearray(dtb)
    expected_changed: set[str] = set()
    edited_ranges: list[tuple[int, int]] = []
    old_opps = {}

    for path, (_, target_mv) in OPP_TARGETS.items():
        _, val_off, _, old_raw = nodes[path]["opp-microvolt"]
        old_mv = struct.unpack(">3I", old_raw)
        old_opps[path] = old_mv
        new_raw = struct.pack(">3I", *target_mv)
        if old_raw != new_raw:
            buf[val_off : val_off + 12] = new_raw
            expected_changed.add(f"~{path}/opp-microvolt")
        edited_ranges.append((val_off, val_off + 12))

    logic = nodes[VDD_LOGIC_PATH]
    old_logic = (
        struct.unpack(">I", logic["regulator-min-microvolt"][3])[0],
        struct.unpack(">I", logic["regulator-max-microvolt"][3])[0],
    )
    target_u32 = struct.pack(">I", VDD_LOGIC_TARGET_UV)
    for k in ("regulator-min-microvolt", "regulator-max-microvolt"):
        _, val_off, _, old_raw = logic[k]
        if old_raw != target_u32:
            buf[val_off : val_off + 4] = target_u32
            expected_changed.add(f"~{VDD_LOGIC_PATH}/{k}")
        edited_ranges.append((val_off, val_off + 4))

    removed_1992 = False
    delta = 0
    if OPP_1992_PATH in nodes:
        opp1992 = nodes[OPP_1992_PATH]
        if "phandle" in opp1992:
            raise ValueError(f"Refusing to remove {OPP_1992_PATH}: has phandle")
        if any(p.startswith(OPP_1992_PATH + "/") for p in nodes):
            raise ValueError(f"Refusing to remove {OPP_1992_PATH}: has child nodes")
        unexpected = set(opp1992.keys()) - {"opp-hz", "opp-microvolt", "clock-latency-ns"}
        if unexpected:
            raise ValueError(f"Refusing to remove {OPP_1992_PATH}: unexpected props {sorted(unexpected)}")
        hz_prop = opp1992.get("opp-hz")
        if not hz_prop or hz_prop[0] != 8 or struct.unpack(">Q", hz_prop[3])[0] != 1992000000:
            raise ValueError(f"Unexpected opp-hz in {OPP_1992_PATH}")
        start, end = spans[OPP_1992_PATH]
        for rs, re in edited_ranges:
            if not (re <= start or rs >= end):
                raise ValueError("Internal error: edit range overlaps opp-1992000000 span")
        delta = end - start
        if delta <= 0 or delta % 4 != 0:
            raise ValueError(f"Unexpected node span delta: {delta}")
        buf = buf[:start] + buf[end:]
        struct.pack_into(">I", buf, 4, hdr["totalsize"] - delta)
        struct.pack_into(">I", buf, 12, hdr["off_dt_strings"] - delta)
        struct.pack_into(">I", buf, 36, hdr["size_dt_struct"] - delta)
        removed_1992 = True

    dtb_new = bytes(buf)
    new_hdr, _, new_nodes = parse_fdt(dtb_new, exact_size=True)
    if new_hdr["off_dt_strings"] - (new_hdr["off_dt_struct"] + new_hdr["size_dt_struct"]) != orig_gap:
        raise ValueError("Header struct/strings gap changed unexpectedly")
    if new_hdr["totalsize"] - (new_hdr["off_dt_strings"] + new_hdr["size_dt_strings"]) != orig_tail_margin:
        raise ValueError("Header strings/totalsize tail margin changed unexpectedly")

    removed, added, changed_props = _diff_parsed_nodes(nodes, new_nodes)
    expected_removed = {OPP_1992_PATH} if removed_1992 else set()
    if removed != expected_removed or added:
        raise ValueError(f"Unexpected node diff: removed={removed}, added={added}")
    if set(changed_props) != expected_changed:
        raise ValueError(f"Unexpected property diff: {changed_props}, expected {sorted(expected_changed)}")

    vinfo = verify_dtb_bytes(dtb_new)
    vinfo.update(
        {
            "old_totalsize": hdr["totalsize"],
            "new_totalsize": len(dtb_new),
            "delta": delta,
            "old_opp_uv": old_opps,
            "old_vdd_logic_uv": old_logic,
            "removed_1992": removed_1992,
        }
    )
    return dtb_new, vinfo


def _compute_hash(algo: str, data: bytes) -> bytes:
    if algo == "crc32":
        return struct.pack(">I", zlib.crc32(data) & 0xFFFFFFFF)
    if algo == "sha1":
        return hashlib.sha1(data).digest()
    if algo == "sha256":
        return hashlib.sha256(data).digest()
    raise ValueError(f"Unsupported FIT hash algo: {algo!r}")


def _verify_node_hashes(nodes: dict, img_path: str, img_data: bytes) -> dict[str, str]:
    prefix = img_path + "/hash-"
    checked: dict[str, str] = {}
    for p, props in sorted(nodes.items()):
        if not p.startswith(prefix) or "/" in p[len(prefix) :]:
            continue
        algo = props["algo"][3].rstrip(b"\x00").decode("ascii")
        expected = _compute_hash(algo, img_data)
        if props["value"][3] != expected:
            raise ValueError(
                f"FIT hash mismatch in {p} ({algo}): got {props['value'][3].hex()}, expected {expected.hex()}"
            )
        checked[algo] = expected.hex()
    return checked


def verify_fit_bytes(fit: bytes) -> dict:
    hdr, _, nodes = parse_fdt(fit, exact_size=True)
    if "/images/fdt-1" not in nodes or "/images/kernel-1" not in nodes:
        raise ValueError("FIT image missing /images/fdt-1 or /images/kernel-1")
    fdt_props = nodes["/images/fdt-1"]
    if fdt_props.get("type", (0, 0, 0, b""))[3] != b"flat_dt\x00":
        raise ValueError("FIT fdt-1 type is not flat_dt")
    if fdt_props.get("compression", (0, 0, 0, b""))[3] != b"none\x00":
        raise ValueError("FIT fdt-1 compression is not none")
    k_data = nodes["/images/kernel-1"]["data"][3]
    k_hashes = _verify_node_hashes(nodes, "/images/kernel-1", k_data)
    dtb = fdt_props["data"][3]
    f_hashes = _verify_node_hashes(nodes, "/images/fdt-1", dtb)
    return {
        "fit_size": hdr["totalsize"],
        "kernel_size": len(k_data),
        "kernel_sha256": hashlib.sha256(k_data).hexdigest(),
        "kernel_hashes": k_hashes,
        "fdt_size": len(dtb),
        "fdt_hashes": f_hashes,
        "dtb": verify_dtb_bytes(dtb),
    }


def patch_fit_bytes(fit: bytes) -> tuple[bytes, dict]:
    hdr, _, nodes = parse_fdt(fit, exact_size=True)
    if "/images/fdt-1" not in nodes or "/images/kernel-1" not in nodes:
        raise ValueError("FIT image missing /images/fdt-1 or /images/kernel-1")
    fdt_props = nodes["/images/fdt-1"]
    if fdt_props.get("type", (0, 0, 0, b""))[3] != b"flat_dt\x00":
        raise ValueError("FIT fdt-1 type is not flat_dt")
    if fdt_props.get("compression", (0, 0, 0, b""))[3] != b"none\x00":
        raise ValueError("FIT fdt-1 compression is not none")

    k_data_orig = nodes["/images/kernel-1"]["data"][3]
    k_sha256_orig = hashlib.sha256(k_data_orig).hexdigest()
    k_hashes_orig = _verify_node_hashes(nodes, "/images/kernel-1", k_data_orig)

    old_len, val_off, prop_hdr_off, dtb_orig = fdt_props["data"]
    _verify_node_hashes(nodes, "/images/fdt-1", dtb_orig)

    dtb_new, dtb_info = patch_dtb_bytes(dtb_orig)
    new_len = len(dtb_new)
    old_pad_len = (old_len + 3) & ~3
    new_pad_len = (new_len + 3) & ~3
    delta = old_pad_len - new_pad_len
    if delta % 4 != 0:
        raise ValueError(f"Non-aligned FIT delta: {delta}")

    padded_dtb = dtb_new + b"\x00" * (new_pad_len - new_len)
    buf = bytearray(fit)
    struct.pack_into(">I", buf, prop_hdr_off + 4, new_len)
    buf = buf[:val_off] + bytearray(padded_dtb) + buf[val_off + old_pad_len :]
    struct.pack_into(">I", buf, 4, hdr["totalsize"] - delta)
    struct.pack_into(">I", buf, 12, hdr["off_dt_strings"] - delta)
    struct.pack_into(">I", buf, 36, hdr["size_dt_struct"] - delta)

    _, _, mid_nodes = parse_fdt(bytes(buf), exact_size=True)
    prefix = "/images/fdt-1/hash-"
    updated_hash_props: set[str] = set()
    for p, props in sorted(mid_nodes.items()):
        if not p.startswith(prefix) or "/" in p[len(prefix) :]:
            continue
        algo = props["algo"][3].rstrip(b"\x00").decode("ascii")
        expected = _compute_hash(algo, dtb_new)
        vlen, voff, _, _ = props["value"]
        if vlen != len(expected):
            raise ValueError(f"Hash length mismatch in {p}: {vlen} != {len(expected)}")
        buf[voff : voff + vlen] = expected
        updated_hash_props.add(f"~{p}/value")

    fit_new = bytes(buf)
    _, _, final_nodes = parse_fdt(fit_new, exact_size=True)
    removed, added, changed_props = _diff_parsed_nodes(nodes, final_nodes)
    if removed or added:
        raise ValueError(f"Unexpected FIT node diff: removed={removed}, added={added}")
    allowed_changed = {"~/images/fdt-1/data"} | updated_hash_props
    if not set(changed_props).issubset(allowed_changed):
        raise ValueError(f"Unexpected FIT property diff: {changed_props}")

    vinfo = verify_fit_bytes(fit_new)
    if vinfo["kernel_sha256"] != k_sha256_orig or vinfo["kernel_hashes"] != k_hashes_orig:
        raise ValueError("Kernel payload or hashes changed!")
    vinfo["old_fit_size"] = len(fit)
    vinfo["fit_delta"] = delta
    vinfo["dtb"] = dtb_info
    return fit_new, vinfo


def _is_fit_blob(blob: bytes) -> bool:
    try:
        hdr, _, nodes = parse_fdt(blob, exact_size=True)
    except ValueError:
        return False
    return "/images/fdt-1" in nodes and "/images/kernel-1" in nodes and hdr["totalsize"] == len(blob)


def verify_path(path: Path) -> dict:
    if path.name.endswith(".gz"):
        magic_bytes = struct.pack(">I", FDT_MAGIC)
        found = 0
        last_info = None
        buf = bytearray()
        base_offset = 0
        max_scan = 256 * 1024 * 1024
        with gzip.open(path, "rb") as gf:
            while base_offset < max_scan:
                chunk = gf.read(1024 * 1024)
                if not chunk:
                    break
                buf.extend(chunk)
                search_pos = 0
                while True:
                    idx = buf.find(magic_bytes, search_pos)
                    if idx == -1 or idx + 40 > len(buf):
                        break
                    totalsize = struct.unpack(">I", buf[idx + 4 : idx + 8])[0]
                    ver = struct.unpack(">I", buf[idx + 20 : idx + 24])[0]
                    if 1 * 1024 * 1024 <= totalsize <= 64 * 1024 * 1024 and ver == 17:
                        if idx + totalsize > len(buf):
                            break
                        cand = bytes(buf[idx : idx + totalsize])
                        if b"ARM64 OpenWrt FIT" in cand[:512] and b"friendlyarm_nanopi-r3s" in cand[-131072:]:
                            last_info = verify_fit_bytes(cand)
                            last_info["image_offset"] = base_offset + idx
                            found += 1
                            search_pos = idx + totalsize
                            continue
                    search_pos = idx + 4
                keep_from = min(search_pos, len(buf))
                if len(buf) - keep_from > 65 * 1024 * 1024:
                    keep_from = len(buf) - 65 * 1024 * 1024
                if keep_from > 0:
                    del buf[:keep_from]
                    base_offset += keep_from
        if found == 0:
            raise ValueError(f"No ARM64 OpenWrt friendlyarm_nanopi-r3s FIT found in {path}")
        return {"kind": "img.gz", "matches": found, "fit": last_info}

    data = path.read_bytes()
    if _is_fit_blob(data):
        return {"kind": "fit", "fit": verify_fit_bytes(data)}
    return {"kind": "dtb", "dtb": verify_dtb_bytes(data)}


def _atomic_write(dest: Path, data: bytes) -> None:
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def main() -> int:
    parser = argparse.ArgumentParser(description="Patch/verify NanoPi R3S official L0 + vdd_logic 950mV DTB/FIT")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for cmd_name in ("patch-dtb", "patch-fit", "verify"):
        p = sub.add_parser(cmd_name)
        p.add_argument("path", type=Path)
        if cmd_name != "verify":
            p.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()

    if args.cmd == "patch-dtb":
        out_bytes, info = patch_dtb_bytes(args.path.read_bytes())
        dest = args.output or args.path
        _atomic_write(dest, out_bytes)
        print(
            f"OK patch-dtb: {dest} ({info['old_totalsize']} -> {info['new_totalsize']} B, "
            f"removed_1992={info['removed_1992']}, vdd_logic={info['old_vdd_logic_uv']}->{info['vdd_logic_uv']}, "
            f"opp_uv={info['opp_uv']})"
        )
        return 0
    if args.cmd == "patch-fit":
        out_bytes, info = patch_fit_bytes(args.path.read_bytes())
        dest = args.output or args.path
        _atomic_write(dest, out_bytes)
        d = info["dtb"]
        print(
            f"OK patch-fit: {dest} ({info['old_fit_size']} -> {info['fit_size']} B, fit_delta={info['fit_delta']}, "
            f"kernel_sha256={info['kernel_sha256']}, fdt_hashes={info['fdt_hashes']}, "
            f"removed_1992={d['removed_1992']}, vdd_logic={d['old_vdd_logic_uv']}->{d['vdd_logic_uv']}, "
            f"opp_uv={d['opp_uv']})"
        )
        return 0
    if args.cmd == "verify":
        info = verify_path(args.path)
        print(f"OK verify ({info['kind']}): {args.path} -> {info}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
