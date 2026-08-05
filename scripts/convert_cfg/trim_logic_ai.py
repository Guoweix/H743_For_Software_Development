#!/usr/bin/env python3
"""Remove logic nodes that depend on deleted AI identifiers."""

import argparse
from collections import Counter
import os
import struct
import sys
import tempfile


HEADER_MAGIC = b"\x33\x00\x00\xcc"
FOOTER_MAGIC = b"\x39\x00\x00\xc6"

TYPE_ALGORITHM = 0x00
TYPE_AND = 0x04
TYPE_OR = 0x05
TYPE_NOT = 0x06
TYPE_TIMER = 0x0C
TYPE_LINK = 0x0D
TYPE_ZERO = 0x10
TYPE_ONE = 0x11
TYPE_OUTER_INPUT = 0x1C
TYPE_OUTER_OUTPUT = 0x1D
TYPE_EVENT = 0x21
TYPE_SETTING = 0x28
TYPE_RELAY_START = 0x2C
TYPE_AI_SET = 0x33
TYPE_MODE_WORD = 0x3C

SUPPORTED_TYPES = {
    TYPE_ALGORITHM,
    TYPE_AND,
    TYPE_OR,
    TYPE_NOT,
    TYPE_TIMER,
    TYPE_LINK,
    TYPE_ZERO,
    TYPE_ONE,
    TYPE_OUTER_INPUT,
    TYPE_OUTER_OUTPUT,
    TYPE_EVENT,
    TYPE_SETTING,
    TYPE_RELAY_START,
    TYPE_AI_SET,
    TYPE_MODE_WORD,
}


def u16(data, offset=0):
    return struct.unpack_from("<H", data, offset)[0]


def u32(data, offset=0):
    return struct.unpack_from("<I", data, offset)[0]


def put_u16(data, offset, value):
    struct.pack_into("<H", data, offset, value)


def decode_text(raw):
    for encoding in ("ascii", "gb18030", "utf-8"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise ValueError(f"configuration text is not decodable: {raw.hex()}")


def read_len_bytes(data, offset):
    if offset >= len(data):
        raise ValueError("length-prefixed field exceeds record")
    size = data[offset]
    end = offset + 1 + size
    if end > len(data):
        raise ValueError("length-prefixed field is truncated")
    return bytes(data[offset + 1:end]), end


def parse_file(data):
    if len(data) < 20 or data[:4] != HEADER_MAGIC:
        raise ValueError("invalid logic.egs header")
    if data[-4:] != FOOTER_MAGIC:
        raise ValueError("invalid logic.egs footer")

    offset = 8
    _, offset = read_len_bytes(data, offset)
    offset += 2
    _, offset = read_len_bytes(data, offset)
    offset += 4
    if offset >= len(data) - len(FOOTER_MAGIC):
        raise ValueError("logic.egs top-level header is truncated")

    graph_count = data[offset]
    offset += 1
    prefix = bytearray(data[:offset])
    graphs = []
    for graph_index in range(graph_count):
        if offset + 4 > len(data) - len(FOOTER_MAGIC):
            raise ValueError(f"logic graph {graph_index} has no length")
        graph_size = u32(data, offset)
        body_start = offset + 4
        body_end = body_start + graph_size
        if body_end > len(data) - len(FOOTER_MAGIC):
            raise ValueError(f"logic graph {graph_index} is truncated")
        graphs.append(parse_graph(bytearray(data[body_start:body_end]), graph_index))
        offset = body_end

    if offset != len(data) - len(FOOTER_MAGIC):
        raise ValueError("unexpected bytes between logic graphs and footer")
    return prefix, graphs


def parse_graph(body, graph_index):
    name_raw, offset = read_len_bytes(body, 0)
    name = decode_text(name_raw)
    fixed_tail_size = 1 + 3 + 4 + 2
    if offset + fixed_tail_size > len(body):
        raise ValueError(f"logic graph {graph_index} header is truncated")
    node_count_offset = offset + 1 + 3 + 4
    node_count = u16(body, node_count_offset)
    node_data_offset = node_count_offset + 2

    records = []
    offset = node_data_offset
    for node_index in range(node_count):
        if offset + 2 > len(body):
            raise ValueError(f"logic graph {graph_index} node {node_index} has no length")
        payload_size = u16(body, offset)
        end = offset + 2 + payload_size
        if end > len(body):
            raise ValueError(f"logic graph {graph_index} node {node_index} is truncated")
        record = bytearray(body[offset + 2:end])
        if not record:
            raise ValueError(f"logic graph {graph_index} node {node_index} is empty")
        if record[0] not in SUPPORTED_TYPES:
            raise ValueError(
                f"logic graph {graph_index} node {node_index} uses unsupported "
                f"type 0x{record[0]:02x}"
            )
        records.append(record)
        offset = end

    if offset != len(body):
        raise ValueError(
            f"logic graph {graph_index} has {len(body) - offset} trailing byte(s)"
        )

    return {
        "name": name,
        "header": bytearray(body[:node_data_offset]),
        "node_count_offset": node_count_offset,
        "records": records,
    }


def algorithm_name(record):
    if record[0] != TYPE_ALGORITHM:
        return ""
    raw, _ = read_len_bytes(record, 1)
    return decode_text(raw)


def ai_set_ids(record):
    if record[0] != TYPE_AI_SET or len(record) < 6:
        raise ValueError("invalid AISET record")
    count = record[5]
    offset = 6
    identifiers = []
    for _ in range(count):
        if offset >= len(record):
            raise ValueError("AISET output is truncated")
        offset += 1
        raw, offset = read_len_bytes(record, offset)
        identifiers.append(decode_text(raw))
        offset += 4
        if offset > len(record):
            raise ValueError("AISET reserved field is truncated")
    if offset != len(record):
        raise ValueError(f"AISET record has {len(record) - offset} trailing byte(s)")
    return identifiers


def outer_input_id(record):
    if record[0] != TYPE_OUTER_INPUT or len(record) < 12:
        raise ValueError("invalid outer-input record")
    raw, end = read_len_bytes(record, 11)
    if end != len(record):
        raise ValueError(
            f"outer-input record has {len(record) - end} trailing byte(s)"
        )
    return decode_text(raw)


def input_references(record):
    """Return (source-index offset, output-index offset) pairs."""
    node_type = record[0]
    references = []

    if node_type == TYPE_ALGORITHM:
        _, offset = read_len_bytes(record, 1)
        offset += 5
        if offset >= len(record):
            raise ValueError("algorithm input count is truncated")
        input_count = record[offset]
        offset += 1
        for _ in range(input_count):
            if offset + 8 > len(record):
                raise ValueError("algorithm input is truncated")
            references.append((offset + 1, offset + 3))
            offset += 8
    elif node_type in (TYPE_AND, TYPE_OR):
        if len(record) < 6:
            raise ValueError("logic gate input count is truncated")
        input_count = record[5]
        offset = 6
        for _ in range(input_count):
            if offset + 7 > len(record):
                raise ValueError("logic gate input is truncated")
            references.append((offset, offset + 2))
            offset += 7
    elif node_type in (
        TYPE_NOT,
        TYPE_TIMER,
        TYPE_LINK,
        TYPE_RELAY_START,
        TYPE_MODE_WORD,
    ):
        if len(record) < 8:
            raise ValueError(f"node type 0x{node_type:02x} input is truncated")
        references.append((5, 7))
    elif node_type == TYPE_OUTER_OUTPUT:
        if len(record) < 9:
            raise ValueError("outer-output input is truncated")
        references.append((6, 8))
    elif node_type == TYPE_EVENT:
        if len(record) < 8:
            raise ValueError("event header is truncated")
        input_count = record[5]
        _, offset = read_len_bytes(record, 7)
        for input_index in range(input_count):
            if input_index:
                offset += 1
            if offset + 7 > len(record):
                raise ValueError("event input is truncated")
            references.append((offset, offset + 2))
            offset += 7
    elif node_type in (
        TYPE_ZERO,
        TYPE_ONE,
        TYPE_OUTER_INPUT,
        TYPE_SETTING,
        TYPE_AI_SET,
    ):
        pass
    else:
        raise ValueError(f"input parser is missing node type 0x{node_type:02x}")

    return references


def output_count(record):
    node_type = record[0]
    if node_type == TYPE_ALGORITHM:
        _, offset = read_len_bytes(record, 1)
        offset += 5
        input_count = record[offset]
        offset += 1 + input_count * 8
        if offset >= len(record):
            raise ValueError("algorithm output count is truncated")
        return record[offset]
    if node_type in (
        TYPE_AND,
        TYPE_OR,
        TYPE_NOT,
        TYPE_TIMER,
        TYPE_LINK,
        TYPE_ZERO,
        TYPE_ONE,
        TYPE_OUTER_INPUT,
        TYPE_SETTING,
    ):
        return 1
    if node_type == TYPE_AI_SET:
        if len(record) < 6:
            raise ValueError("AISET output count is truncated")
        return record[5]
    if node_type == TYPE_MODE_WORD:
        return 32
    if node_type in (TYPE_OUTER_OUTPUT, TYPE_EVENT, TYPE_RELAY_START):
        return 0
    raise ValueError(f"output parser is missing node type 0x{node_type:02x}")


def validate_references(records, graph_name):
    for node_index, record in enumerate(records):
        for source_offset, output_offset in input_references(record):
            source_index = u16(record, source_offset)
            output_index = record[output_offset]
            if source_index >= len(records):
                raise ValueError(
                    f"graph {graph_name} node {node_index} references missing "
                    f"node {source_index}"
                )
            source_outputs = output_count(records[source_index])
            if output_index >= source_outputs:
                raise ValueError(
                    f"graph {graph_name} node {node_index} references output "
                    f"{output_index} of node {source_index}, which has "
                    f"{source_outputs} output(s)"
                )


def trim_graph(graph, missing_ids):
    records = graph["records"]
    validate_references(records, graph["name"])

    roots = set()
    root_descriptions = {}
    for node_index, record in enumerate(records):
        identifiers = []
        if record[0] == TYPE_AI_SET:
            identifiers = ai_set_ids(record)
        elif record[0] == TYPE_OUTER_INPUT:
            identifiers = [outer_input_id(record)]
        invalid = sorted(set(identifiers) & missing_ids)
        if invalid:
            roots.add(node_index)
            root_descriptions[node_index] = invalid

    removed = set(roots)
    changed = True
    while changed:
        changed = False
        for node_index, record in enumerate(records):
            if node_index in removed:
                continue
            sources = [u16(record, offset) for offset, _ in input_references(record)]
            if any(source in removed for source in sources):
                removed.add(node_index)
                changed = True

    kept_indexes = [index for index in range(len(records)) if index not in removed]
    index_map = {old: new for new, old in enumerate(kept_indexes)}
    kept_records = []
    for old_index in kept_indexes:
        record = bytearray(records[old_index])
        for source_offset, _ in input_references(record):
            old_source = u16(record, source_offset)
            if old_source not in index_map:
                raise ValueError(
                    f"internal error: retained node {old_index} has removed source {old_source}"
                )
            put_u16(record, source_offset, index_map[old_source])
        kept_records.append(record)

    header = bytearray(graph["header"])
    put_u16(header, graph["node_count_offset"], len(kept_records))
    body = bytearray(header)
    for record in kept_records:
        body.extend(struct.pack("<H", len(record)))
        body.extend(record)

    result_graph = {
        "name": graph["name"],
        "header": header,
        "node_count_offset": graph["node_count_offset"],
        "records": kept_records,
    }
    validate_references(kept_records, graph["name"])
    return body, result_graph, roots, root_descriptions, removed


def rebuild(prefix, graph_bodies):
    result = bytearray(prefix)
    for body in graph_bodies:
        result.extend(struct.pack("<I", len(body)))
        result.extend(body)
    result.extend(FOOTER_MAGIC)
    return result


def write_atomically(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(prefix=".logic-", dir=directory)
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
    parser.add_argument("input", help="input logic.egs")
    parser.add_argument("output", help="output logic.egs")
    parser.add_argument(
        "--missing-ids",
        default="Uaf,Ubf,Ucf,Uxf",
        help="comma-separated AI identifiers removed from hwcfg",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    missing_ids = {value.strip() for value in args.missing_ids.split(",") if value.strip()}
    if not missing_ids:
        raise ValueError("at least one missing AI identifier is required")

    with open(args.input, "rb") as source:
        original = source.read()

    prefix, graphs = parse_file(original)
    graph_bodies = []
    reports = []
    for graph in graphs:
        body, _, roots, root_descriptions, removed = trim_graph(graph, missing_ids)
        graph_bodies.append(body)
        reports.append(
            (
                graph["name"],
                len(graph["records"]),
                len(graph["records"]) - len(removed),
                roots,
                root_descriptions,
                removed,
                graph["records"],
            )
        )

    result = rebuild(prefix, graph_bodies)

    # Parse the rebuilt file again and prove that no missing ID or dangling edge remains.
    _, checked_graphs = parse_file(result)
    for graph in checked_graphs:
        validate_references(graph["records"], graph["name"])
        for record in graph["records"]:
            identifiers = []
            if record[0] == TYPE_AI_SET:
                identifiers = ai_set_ids(record)
            elif record[0] == TYPE_OUTER_INPUT:
                identifiers = [outer_input_id(record)]
            invalid = set(identifiers) & missing_ids
            if invalid:
                raise ValueError(
                    f"graph {graph['name']} still references missing IDs: {sorted(invalid)}"
                )

    write_atomically(args.output, result)

    for name, old_count, new_count, roots, descriptions, removed, records in reports:
        print(f"graph {name}: {old_count} -> {new_count} nodes")
        if roots:
            for root in sorted(roots):
                print(
                    f"  root node {root}: type=0x{records[root][0]:02x}, "
                    f"missing={','.join(descriptions[root])}"
                )
            type_counts = Counter(records[index][0] for index in removed)
            print(f"  removed dependency closure: {len(removed)} nodes")
            print(
                "  removed types: "
                + ", ".join(
                    f"0x{node_type:02x}={count}"
                    for node_type, count in sorted(type_counts.items())
                )
            )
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
