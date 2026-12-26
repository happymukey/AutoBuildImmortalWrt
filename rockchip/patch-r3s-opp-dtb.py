#!/usr/bin/env python3
"""Patch FriendlyElec NanoPi R3S (RK3566) DTB / FIT kernel.img OPP table.

Actions performed safely with structural FDT parsing and full diff verification:
  1. Raise /opp-table-0/opp-1800000000 opp-microvolt from 1050 mV to target_uv (default 1150 mV).
  2. Remove /opp-table-0/opp-1992000000 (RK3568 overclock OPP accidentally left in RK3566 DTB).
  3. When patching a FIT image (kernel.img), update fdt-1 data length, FIT header offsets/sizes,
     and all /images/fdt-1/hash-* digests (crc32/sha1/sha256).

Subcommands:
  patch-dtb <input.dtb> [--output <out.dtb>] [--target-uv 1150000]
  patch-fit <input.img> [--output <out.img>] [--target-uv 1150000]
  verify    <path>      [--target-uv 1150000]   (supports .dtb, FIT .img/.bin, and .img.gz)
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

OPP_1800_PATH = "/opp-table-0/opp-1800000000"
OPP_1992_PATH = "/opp-table-0/opp-1992000000"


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
        raise ValueError(
            f"Unsupported FDT version: {hdr['version']}/{hdr['last_comp_version']}"
        )
    if hdr["totalsize"] > len(blob):
        raise ValueError(
            f"FDT totalsize ({hdr['totalsize']}) exceeds buffer length ({len(blob)})"
        )
    if hdr["off_dt_struct"] + hdr["size_dt_struct"] > hdr["totalsize"]:
        raise ValueError("FDT struct block exceeds totalsize")
    if hdr["off_dt_strings"] + hdr["size_dt_strings"] > hdr["totalsize"]:
        raise ValueError("FDT strings block exceeds totalsize")
    return hdr


def parse_fdt(blob: bytes, exact_size: bool = True) -> tuple[dict, dict, dict]:
    hdr = _parse_header(blob)
    if exact_size and hdr["totalsize"] != len(blob):
        raise ValueError(
            f"FDT totalsize ({hdr['totalsize']}) != buffer length ({len(blob)})"
        )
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
            try:
                nul = blob.index(b"\x00", pos, end_struct)
            except ValueError as exc:
                raise ValueError(f"Unterminated node name at {pos}") from exc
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
            try:
                nend = blob.index(b"\x00", off_strings + nameoff, off_strings + sz_strings)
            except ValueError as exc:
                raise ValueError(f"Unterminated property name at {nameoff}") from exc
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

    if not saw_end:
        raise ValueError("Missing FDT_END token")
    if stack:
        raise ValueError(f"Unclosed FDT nodes: {stack}")
    return hdr, node_spans, nodes


def _get_compat_list(nodes: dict) -> list[str]:
    compat = nodes.get("/", {}).get("compatible")
    if not compat:
        return []
    return [c.decode("ascii", "replace") for c in compat[3].split(b"\x00") if c]


def _find_cpu_supply_max_uv(nodes: dict) -> tuple[str, int]:
    cpu0 = nodes.get("/cpus/cpu@0", {})
    supply = cpu0.get("cpu-supply")
    if not supply or supply[0] != 4:
        raise ValueError("Missing or invalid /cpus/cpu@0/cpu-supply phandle")
    target_phandle = supply[3]
    for path, props in nodes.items():
        ph = props.get("phandle")
        if ph and ph[3] == target_phandle:
            max_prop = props.get("regulator-max-microvolt")
            if not max_prop or max_prop[0] != 4:
                raise ValueError(f"Regulator {path} missing valid regulator-max-microvolt")
            return path, struct.unpack(">I", max_prop[3])[0]
    raise ValueError("Could not find cpu-supply regulator node matching phandle")


def _check_dtb_invariants(nodes: dict, target_uv: int) -> tuple[str, int]:
    compats = _get_compat_list(nodes)
    if "rockchip,rk3566" not in compats:
        raise ValueError(f"DTB compatible {compats} does not contain rockchip,rk3566")
    reg_path, reg_max_uv = _find_cpu_supply_max_uv(nodes)
    if reg_max_uv < target_uv:
        raise ValueError(
            f"Regulator {reg_path} max-microvolt ({reg_max_uv}) < target_uv ({target_uv})"
        )
    if OPP_1800_PATH not in nodes:
        raise ValueError(f"Missing {OPP_1800_PATH} in DTB")
    opp1800 = nodes[OPP_1800_PATH]
    hz_prop = opp1800.get("opp-hz")
    if not hz_prop or hz_prop[0] != 8 or struct.unpack(">Q", hz_prop[3])[0] != 1800000000:
        raise ValueError(f"Unexpected opp-hz in {OPP_1800_PATH}")
    mv_prop = opp1800.get("opp-microvolt")
    if not mv_prop or mv_prop[0] != 12:
        raise ValueError(f"Unexpected opp-microvolt length in {OPP_1800_PATH}")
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


def verify_dtb_bytes(dtb: bytes, target_uv: int = 1150000) -> dict:
    hdr, _, nodes = parse_fdt(dtb, exact_size=True)
    reg_path, reg_max_uv = _check_dtb_invariants(nodes, target_uv)
    if OPP_1992_PATH in nodes:
        raise ValueError(f"DTB verification FAILED: {OPP_1992_PATH} still present")
    mv = struct.unpack(">3I", nodes[OPP_1800_PATH]["opp-microvolt"][3])
    expected = (target_uv, target_uv, target_uv)
    if mv != expected:
        raise ValueError(
            f"DTB verification FAILED: {OPP_1800_PATH}/opp-microvolt={mv}, expected {expected}"
        )
    return {
        "totalsize": hdr["totalsize"],
        "compatible": _get_compat_list(nodes),
        "regulator": reg_path,
        "regulator_max_uv": reg_max_uv,
        "opp_1800_uv": mv,
        "opp_1992_present": False,
        "opp_nodes": sorted(
            p for p in nodes if p.startswith("/opp-table-0/opp-")
        ),
    }


def patch_dtb_bytes(dtb: bytes, target_uv: int = 1150000) -> tuple[bytes, dict]:
    hdr, spans, nodes = parse_fdt(dtb, exact_size=True)
    reg_path, reg_max_uv = _check_dtb_invariants(nodes, target_uv)
    orig_tail_margin = hdr["totalsize"] - (hdr["off_dt_strings"] + hdr["size_dt_strings"])
    orig_struct_strings_gap = hdr["off_dt_strings"] - (hdr["off_dt_struct"] + hdr["size_dt_struct"])

    mv_plen, mv_val_off, _, mv_old_raw = nodes[OPP_1800_PATH]["opp-microvolt"]
    old_mv = struct.unpack(">3I", mv_old_raw)
    new_mv_raw = struct.pack(">3I", target_uv, target_uv, target_uv)

    buf = bytearray(dtb)
    buf[mv_val_off : mv_val_off + 12] = new_mv_raw

    removed_1992 = False
    delta = 0
    if OPP_1992_PATH in nodes:
        opp1992 = nodes[OPP_1992_PATH]
        if "phandle" in opp1992:
            raise ValueError(f"Refusing to remove {OPP_1992_PATH}: has phandle")
        child_prefix = OPP_1992_PATH + "/"
        children = [p for p in nodes if p.startswith(child_prefix)]
        if children:
            raise ValueError(f"Refusing to remove {OPP_1992_PATH}: has child nodes {children}")
        unexpected_props = set(opp1992.keys()) - {"opp-hz", "opp-microvolt"}
        if unexpected_props:
            raise ValueError(
                f"Refusing to remove {OPP_1992_PATH}: unexpected props {sorted(unexpected_props)}"
            )
        hz_prop = opp1992.get("opp-hz")
        if not hz_prop or hz_prop[0] != 8 or struct.unpack(">Q", hz_prop[3])[0] != 1992000000:
            raise ValueError(f"Unexpected opp-hz in {OPP_1992_PATH}")
        start, end = spans[OPP_1992_PATH]
        if not (mv_val_off + 12 <= start or mv_val_off >= end):
            raise ValueError("Internal error: opp-1800 and opp-1992 byte spans overlap")
        delta = end - start
        if delta <= 0 or delta % 4 != 0:
            raise ValueError(f"Unexpected node span delta: {delta}")
        buf = buf[:start] + buf[end:]
        new_totalsize = hdr["totalsize"] - delta
        new_off_strings = hdr["off_dt_strings"] - delta
        new_size_struct = hdr["size_dt_struct"] - delta
        struct.pack_into(">I", buf, 4, new_totalsize)
        struct.pack_into(">I", buf, 12, new_off_strings)
        struct.pack_into(">I", buf, 36, new_size_struct)
        removed_1992 = True

    dtb_new = bytes(buf)
    new_hdr, _, new_nodes = parse_fdt(dtb_new, exact_size=True)
    if new_hdr["off_dt_strings"] - (new_hdr["off_dt_struct"] + new_hdr["size_dt_struct"]) != orig_struct_strings_gap:
        raise ValueError("Header struct/strings gap changed unexpectedly")
    if new_hdr["totalsize"] - (new_hdr["off_dt_strings"] + new_hdr["size_dt_strings"]) != orig_tail_margin:
        raise ValueError("Header strings/totalsize tail margin changed unexpectedly")

    removed, added, changed_props = _diff_parsed_nodes(nodes, new_nodes)
    expected_removed = {OPP_1992_PATH} if removed_1992 else set()
    if removed != expected_removed or added:
        raise ValueError(f"Unexpected node diff: removed={removed}, added={added}")
    allowed_changed = (
        {f"~{OPP_1800_PATH}/opp-microvolt"}
        if old_mv != (target_uv, target_uv, target_uv)
        else set()
    )
    if set(changed_props) != allowed_changed:
        raise ValueError(f"Unexpected property diff: {changed_props}, expected {allowed_changed}")

    verify_info = verify_dtb_bytes(dtb_new, target_uv)
    verify_info.update(
        {
            "old_totalsize": hdr["totalsize"],
            "new_totalsize": len(dtb_new),
            "delta": delta,
            "old_opp_1800_uv": old_mv,
            "removed_1992": removed_1992,
        }
    )
    return dtb_new, verify_info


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
        algo_prop = props.get("algo")
        val_prop = props.get("value")
        if not algo_prop or not val_prop:
            raise ValueError(f"Malformed hash node {p}")
        algo = algo_prop[3].rstrip(b"\x00").decode("ascii")
        expected = _compute_hash(algo, img_data)
        if val_prop[3] != expected:
            raise ValueError(
                f"FIT hash mismatch in {p} ({algo}): got {val_prop[3].hex()}, expected {expected.hex()}"
            )
        checked[algo] = expected.hex()
    return checked


def verify_fit_bytes(fit: bytes, target_uv: int = 1150000) -> dict:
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
    dtb_info = verify_dtb_bytes(dtb, target_uv)

    return {
        "fit_size": hdr["totalsize"],
        "kernel_size": len(k_data),
        "kernel_sha256": hashlib.sha256(k_data).hexdigest(),
        "kernel_hashes": k_hashes,
        "fdt_size": len(dtb),
        "fdt_hashes": f_hashes,
        "dtb": dtb_info,
    }


def patch_fit_bytes(fit: bytes, target_uv: int = 1150000) -> tuple[bytes, dict]:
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

    dtb_new, dtb_info = patch_dtb_bytes(dtb_orig, target_uv)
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

    # Re-parse to locate fdt-1 hash nodes dynamically and update values in place.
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

    vinfo = verify_fit_bytes(fit_new, target_uv)
    if vinfo["kernel_sha256"] != k_sha256_orig:
        raise ValueError("Kernel payload SHA-256 changed!")
    if vinfo["kernel_hashes"] != k_hashes_orig:
        raise ValueError("Kernel FIT hashes changed!")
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


def verify_path(path: Path, target_uv: int = 1150000) -> dict:
    name = path.name
    if name.endswith(".gz"):
        magic_bytes = struct.pack(">I", FDT_MAGIC)
        found = 0
        last_info = None
        buf = bytearray()
        base_offset = 0
        max_scan = 256 * 1024 * 1024  # stop scanning after 256 MiB decompressed
        with gzip.open(path, "rb") as gf:
            while base_offset < max_scan:
                chunk = gf.read(1024 * 1024)
                if not chunk:
                    break
                buf.extend(chunk)
                search_pos = 0
                while True:
                    idx = buf.find(magic_bytes, search_pos)
                    if idx == -1:
                        break
                    if idx + 40 > len(buf):
                        break
                    totalsize = struct.unpack(">I", buf[idx + 4 : idx + 8])[0]
                    ver = struct.unpack(">I", buf[idx + 20 : idx + 24])[0]
                    if 1 * 1024 * 1024 <= totalsize <= 64 * 1024 * 1024 and ver == 17:
                        if idx + totalsize > len(buf):
                            # Need more data from stream before deciding.
                            break
                        cand = bytes(buf[idx : idx + totalsize])
                        if (
                            b"ARM64 OpenWrt FIT" in cand[:512]
                            and b"friendlyarm_nanopi-r3s" in cand[-131072:]
                        ):
                            last_info = verify_fit_bytes(cand, target_uv)
                            last_info["image_offset"] = base_offset + idx
                            found += 1
                            search_pos = idx + totalsize
                            continue
                    search_pos = idx + 4
                # Retain only data needed if a candidate header/body spans chunk boundary.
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
        return {"kind": "fit", "fit": verify_fit_bytes(data, target_uv)}
    return {"kind": "dtb", "dtb": verify_dtb_bytes(data, target_uv)}


def _atomic_write(dest: Path, data: bytes) -> None:
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def main() -> int:
    parser = argparse.ArgumentParser(description="Patch/verify NanoPi R3S RK3566 OPP DTB or FIT image")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for cmd_name in ("patch-dtb", "patch-fit", "verify"):
        p = sub.add_parser(cmd_name)
        p.add_argument("path", type=Path)
        if cmd_name != "verify":
            p.add_argument("--output", type=Path, default=None)
        p.add_argument("--target-uv", type=int, default=1150000)

    args = parser.parse_args()
    if args.cmd == "patch-dtb":
        src = args.path.read_bytes()
        out_bytes, info = patch_dtb_bytes(src, args.target_uv)
        dest = args.output or args.path
        _atomic_write(dest, out_bytes)
        print(
            f"OK patch-dtb: {dest} "
            f"({info['old_totalsize']} -> {info['new_totalsize']} B, delta={info['delta']}, "
            f"opp-1800000000={info['old_opp_1800_uv']}->{info['opp_1800_uv']}, "
            f"removed_1992={info['removed_1992']}, regulator={info['regulator']}<={info['regulator_max_uv']})"
        )
        return 0

    if args.cmd == "patch-fit":
        src = args.path.read_bytes()
        out_bytes, info = patch_fit_bytes(src, args.target_uv)
        dest = args.output or args.path
        _atomic_write(dest, out_bytes)
        d = info["dtb"]
        print(
            f"OK patch-fit: {dest} "
            f"({info['old_fit_size']} -> {info['fit_size']} B, fit_delta={info['fit_delta']}, "
            f"kernel_sha256={info['kernel_sha256']}, "
            f"fdt_hashes={info['fdt_hashes']}, "
            f"opp-1800000000={d['old_opp_1800_uv']}->{d['opp_1800_uv']}, "
            f"removed_1992={d['removed_1992']})"
        )
        return 0

    if args.cmd == "verify":
        info = verify_path(args.path, args.target_uv)
        print(f"OK verify ({info['kind']}): {args.path} -> {info}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
