#!/usr/bin/env python3
"""Trim hardware, logic, and measurement AI records in hwcfg.ehc."""

import argparse
import os
import struct
import sys
import tempfile


HEADER_MAGIC = b"\x11\x00\x00\xee"
FOOTER_MAGIC = b"\x14\x00\x00\xeb"
ITEM_HEADER_SIZE = 5


def u16(data, offset=0):
    return struct.unpack_from("<H", data, offset)[0]


def u32(data, offset=0):
    return struct.unpack_from("<I", data, offset)[0]


def put_u16(data, offset, value):
    struct.pack_into("<H", data, offset, value)


def decode_id(raw):
    for encoding in ("ascii", "gb18030", "utf-8"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    return raw.hex()


def read_len_bytes(data, offset):
    if offset >= len(data):
        raise ValueError("length-prefixed field exceeds record")
    size = data[offset]
    end = offset + 1 + size
    if end > len(data):
        raise ValueError("length-prefixed field is truncated")
    return bytes(data[offset + 1:end]), end


def record_id(record):
    raw, _ = read_len_bytes(record, 2)
    return decode_id(raw)


def split_records(body, header_size, count, section_name):
    records = []
    offset = header_size
    for index in range(count):
        if offset + 2 > len(body):
            raise ValueError(f"{section_name} record {index} has no length")
        payload_size = u16(body, offset)
        end = offset + 2 + payload_size
        if end > len(body):
            raise ValueError(f"{section_name} record {index} is truncated")
        records.append(bytearray(body[offset:end]))
        offset = end
    if offset != len(body):
        raise ValueError(
            f"{section_name} has {len(body) - offset} trailing byte(s)"
        )
    return records


def parse_items(data):
    if len(data) < 16 or data[:4] != HEADER_MAGIC:
        raise ValueError("invalid hwcfg.ehc header")
    if data[-4:] != FOOTER_MAGIC:
        raise ValueError("invalid hwcfg.ehc footer")

    item_count = data[8]
    offset = 12
    items = []
    for index in range(item_count):
        if offset + ITEM_HEADER_SIZE > len(data) - len(FOOTER_MAGIC):
            raise ValueError(f"configuration item {index} is truncated")
        item_type = data[offset]
        item_size = u32(data, offset + 1)
        body_start = offset + ITEM_HEADER_SIZE
        body_end = body_start + item_size
        if body_end > len(data) - len(FOOTER_MAGIC):
            raise ValueError(f"configuration item {index} body is truncated")
        items.append([item_type, bytearray(data[body_start:body_end])])
        offset = body_end

    if offset != len(data) - len(FOOTER_MAGIC):
        raise ValueError("unexpected data between configuration items and footer")
    return bytearray(data[:12]), items


def hardware_ai_fields(record):
    id_size = record[2]
    index_offset = 7 + id_size
    if index_offset >= len(record):
        raise ValueError("hardware AI record is too short")

    offset = 3 + id_size
    offset += 4  # abbreviation
    array_index = record[offset]
    offset += 1
    offset += 8  # maximum and minimum values

    factor_mode = record[offset]
    offset += 1
    for bit in (0x01, 0x02, 0x04):
        if factor_mode & bit:
            _, offset = read_len_bytes(record, offset)

    set_ao = record[offset]
    offset += 1
    if set_ao:
        _, offset = read_len_bytes(record, offset)

    offset += 3  # reserved, MMI display, reserved
    module_id_raw, offset = read_len_bytes(record, offset)
    module_channel = record[offset]
    offset += 1
    offset += 4  # coefficient
    unit = record[offset]
    offset += 1

    set_optical_ao = record[offset]
    offset += 1
    if set_optical_ao:
        _, offset = read_len_bytes(record, offset)
    if offset != len(record):
        raise ValueError(
            f"hardware AI {record_id(record)} was not fully decoded "
            f"({offset}/{len(record)} bytes)"
        )

    return {
        "id": record_id(record),
        "array_index": array_index,
        "array_index_offset": index_offset,
        "module_id": decode_id(module_id_raw),
        "module_channel": module_channel,
        "unit": unit,
    }


def referenced_hardware_index(record, section_type):
    offset = 3 + record[2]
    offset += 2
    if section_type == 2:
        offset += 3
        set_ao = record[offset]
        offset += 1
        if set_ao:
            _, offset = read_len_bytes(record, offset)
    elif section_type == 8:
        offset += 4
    else:
        raise ValueError(f"unsupported AI reference section {section_type}")

    if offset >= len(record):
        raise ValueError(f"AI reference in {record_id(record)} is truncated")
    return record[offset], offset


def trim_hardware_ai(body, keep_channels):
    old_count = u16(body)
    records = split_records(body, 6, old_count, "hardware AI")
    kept = []
    removed = []
    old_to_new = {}
    module_counts = {}

    decoded = [hardware_ai_fields(record) for record in records]
    seen_indexes = {entry["array_index"] for entry in decoded}
    if seen_indexes != set(range(old_count)):
        raise ValueError(
            f"hardware AI indexes are not contiguous: {sorted(seen_indexes)}"
        )

    for record, fields in zip(records, decoded):
        if fields["module_channel"] not in keep_channels:
            removed.append(fields)
            continue
        new_index = len(kept)
        old_to_new[fields["array_index"]] = new_index
        record[fields["array_index_offset"]] = new_index
        kept.append(record)
        module_counts[fields["module_id"]] = (
            module_counts.get(fields["module_id"], 0) + 1
        )

    if not kept:
        raise ValueError("AI trim would remove every hardware channel")

    result = bytearray(body[:6])
    put_u16(result, 0, len(kept))
    result.extend(b"".join(kept))
    return result, old_to_new, module_counts, decoded, removed


def trim_references(body, section_type, old_to_new):
    header_size = 6 if section_type == 2 else 7
    section_name = "logic AI" if section_type == 2 else "measurement AI"
    old_count = u16(body)
    records = split_records(body, header_size, old_count, section_name)
    kept = []
    removed = []
    old_base = body[2] if section_type == 8 else None
    new_base = None

    for old_position, record in enumerate(records):
        old_index, index_offset = referenced_hardware_index(record, section_type)
        if old_index not in old_to_new:
            removed.append((record_id(record), old_index))
            continue
        if section_type == 8 and old_position == old_base:
            new_base = len(kept)
        record[index_offset] = old_to_new[old_index]
        kept.append(record)

    result = bytearray(body[:header_size])
    put_u16(result, 0, len(kept))
    if section_type == 8:
        if kept and new_base is None:
            new_base = 0
        result[2] = new_base or 0
    result.extend(b"".join(kept))
    return result, removed, old_base, new_base


def update_resource_ai_counts(body, module_counts):
    module_count = u16(body)
    records = split_records(body, 8, module_count, "resource module")
    changes = []
    for record in records:
        module_id = record_id(record)
        if module_id not in module_counts:
            continue
        fixed_fields = 3 + record[2]
        ai_count_offset = fixed_fields + 10
        old_count = record[ai_count_offset]
        new_count = module_counts[module_id]
        record[ai_count_offset] = new_count
        if old_count != new_count:
            changes.append((module_id, old_count, new_count))
    result = bytearray(body[:8])
    result.extend(b"".join(records))
    return result, changes


def rebuild(header, items):
    result = bytearray(header)
    for item_type, body in items:
        result.append(item_type)
        result.extend(struct.pack("<I", len(body)))
        result.extend(body)
    result.extend(FOOTER_MAGIC)
    return result


def write_atomically(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(prefix=".hwcfg-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    except Exception:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="input hwcfg.ehc")
    parser.add_argument("output", help="output hwcfg.ehc")
    parser.add_argument(
        "--keep-module-channels",
        default="0,1,2,3",
        help="comma-separated ucModCh values to retain (default: 0,1,2,3)",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    keep_channels = {
        int(value, 0)
        for value in args.keep_module_channels.split(",")
        if value.strip()
    }
    with open(args.input, "rb") as source:
        original = source.read()

    header, items = parse_items(original)
    by_type = {item_type: index for index, (item_type, _) in enumerate(items)}
    for required in (0, 1, 2, 8):
        if required not in by_type:
            raise ValueError(f"required configuration item type {required} is missing")

    hw_index = by_type[1]
    trimmed_hw, index_map, module_counts, original_hw, removed_hw = (
        trim_hardware_ai(items[hw_index][1], keep_channels)
    )
    items[hw_index][1] = trimmed_hw

    logic_index = by_type[2]
    trimmed_logic, removed_logic, _, _ = trim_references(
        items[logic_index][1], 2, index_map
    )
    items[logic_index][1] = trimmed_logic

    measurement_index = by_type[8]
    trimmed_measurement, removed_measurement, old_base, new_base = trim_references(
        items[measurement_index][1], 8, index_map
    )
    items[measurement_index][1] = trimmed_measurement

    resource_index = by_type[0]
    items[resource_index][1], resource_changes = update_resource_ai_counts(
        items[resource_index][1], module_counts
    )

    result = rebuild(header, items)
    # Parse the rebuilt container and every rewritten record before replacing output.
    check_header, check_items = parse_items(result)
    del check_header
    check_by_type = {item_type: body for item_type, body in check_items}
    split_records(check_by_type[1], 6, u16(check_by_type[1]), "hardware AI")
    split_records(check_by_type[2], 6, u16(check_by_type[2]), "logic AI")
    split_records(check_by_type[8], 7, u16(check_by_type[8]), "measurement AI")
    write_atomically(args.output, result)

    kept_hw = [entry for entry in original_hw if entry not in removed_hw]
    print(f"hardware AI: {len(original_hw)} -> {len(kept_hw)}")
    print("  kept   : " + ", ".join(entry["id"] for entry in kept_hw))
    print("  removed: " + ", ".join(entry["id"] for entry in removed_hw))
    print(f"logic AI: {u16(check_by_type[2]) + len(removed_logic)} -> {u16(check_by_type[2])}")
    print("  removed: " + ", ".join(name for name, _ in removed_logic))
    print(
        f"measurement AI: "
        f"{u16(check_by_type[8]) + len(removed_measurement)} -> {u16(check_by_type[8])}"
    )
    print("  removed: " + ", ".join(name for name, _ in removed_measurement))
    print(f"measurement base: {old_base} -> {new_base if new_base is not None else 0}")
    for module_id, old_count, new_count in resource_changes:
        print(f"module {module_id} AI count: {old_count} -> {new_count}")
    print(f"file size: {len(original)} -> {len(result)} bytes")
    print(f"wrote: {args.output}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
