#!/usr/bin/env python3
"""Remove software configuration records backed by deleted AI channels."""

import argparse
from collections import Counter
import os
import struct
import sys
import tempfile


HEADER_MAGIC = b"\x22\x00\x00\xdd"
FOOTER_MAGIC = b"\x28\x00\x00\xd7"
CONTAINER_HEADER_SIZE = 12
ITEM_HEADER_SIZE = 5

EXPECTED_REMOVALS = {
    6: Counter({
        "LB_Uas": 1,
        "LB_Ubs": 1,
        "LB_Ucs": 1,
        "LB_Uxs": 1,
    }),
    8: Counter({
        "YC_Uaf": 2,
        "YC_Ubf": 2,
        "YC_Ucf": 2,
        "YC_Uxf": 2,
        "YC_Uaff": 1,
    }),
    10: Counter({
        "CL_Uam": 1,
        "CL_Uam2": 1,
        "CL_Ubm": 1,
        "CL_Ubm2": 1,
        "CL_Ucm": 1,
        "CL_Ucm2": 1,
        "CL_Iam": 1,
        "CL_Iam2": 1,
        "CL_Ibm": 1,
        "CL_Ibm2": 1,
        "CL_Icm": 1,
        "CL_Icm2": 1,
    }),
}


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
    raise ValueError(f"configuration ID is not decodable: {raw.hex()}")


def record_id(record):
    if len(record) < 3:
        raise ValueError("record is too short to contain an ID")
    size = record[2]
    end = 3 + size
    if end > len(record):
        raise ValueError("record ID is truncated")
    return decode_id(record[3:end])


def split_records(body, header_size, section_name):
    if len(body) < header_size:
        raise ValueError(f"{section_name} section header is truncated")

    count = u16(body)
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
    if len(data) < CONTAINER_HEADER_SIZE + len(FOOTER_MAGIC):
        raise ValueError("swcfg.esc is too short")
    if data[:4] != HEADER_MAGIC:
        raise ValueError("invalid swcfg.esc header")
    if data[-4:] != FOOTER_MAGIC:
        raise ValueError("invalid swcfg.esc footer")

    item_count = data[8]
    offset = CONTAINER_HEADER_SIZE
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
        raise ValueError("unexpected bytes between configuration items and footer")
    return bytearray(data[:CONTAINER_HEADER_SIZE]), items


def trim_section(body, item_type, expected):
    section_name = {6: "recording AI", 8: "telemetry AI", 10: "measurement"}[item_type]
    records = split_records(body, 6, section_name)
    target_ids = set(expected)
    found = Counter(record_id(record) for record in records if record_id(record) in target_ids)

    if found and found != expected:
        raise ValueError(
            f"{section_name} is partially trimmed: expected {dict(expected)}, "
            f"found {dict(found)}"
        )

    kept = [record for record in records if record_id(record) not in target_ids]
    result = bytearray(body[:6])
    put_u16(result, 0, len(kept))
    result.extend(b"".join(kept))
    return result, records, kept, found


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
    fd, temporary = tempfile.mkstemp(prefix=".swcfg-", dir=directory)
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
    parser.add_argument("input", help="input swcfg.esc")
    parser.add_argument("output", help="output swcfg.esc")
    return parser.parse_args()


def main():
    args = parse_args()
    with open(args.input, "rb") as source:
        original = source.read()

    header, items = parse_items(original)
    positions = {}
    for index, (item_type, _) in enumerate(items):
        if item_type in positions:
            raise ValueError(f"duplicate software configuration item type {item_type}")
        positions[item_type] = index

    missing_sections = sorted(set(EXPECTED_REMOVALS) - set(positions))
    if missing_sections:
        raise ValueError(f"missing software configuration sections: {missing_sections}")

    reports = []
    for item_type, expected in EXPECTED_REMOVALS.items():
        item_index = positions[item_type]
        new_body, records, kept, found = trim_section(
            items[item_index][1], item_type, expected
        )
        items[item_index][1] = new_body
        reports.append((item_type, len(records), len(kept), found))

    result = rebuild(header, items)

    # Reparse every rewritten section and require all deleted IDs to be absent.
    _, checked_items = parse_items(result)
    checked_by_type = {item_type: body for item_type, body in checked_items}
    for item_type, expected in EXPECTED_REMOVALS.items():
        records = split_records(
            checked_by_type[item_type],
            6,
            {6: "recording AI", 8: "telemetry AI", 10: "measurement"}[item_type],
        )
        remaining = set(record_id(record) for record in records) & set(expected)
        if remaining:
            raise ValueError(f"type {item_type} still contains deleted IDs: {sorted(remaining)}")

    write_atomically(args.output, result)

    for item_type, old_count, new_count, found in reports:
        removed = sum(found.values())
        print(f"type {item_type}: {old_count} -> {new_count} (removed {removed})")
        if found:
            print("  removed: " + ", ".join(sorted(found.elements())))
        else:
            print("  already trimmed")
    print(f"file size: {len(original)} -> {len(result)} bytes")
    print(f"wrote: {args.output}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
