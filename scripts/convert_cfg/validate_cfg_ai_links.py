#!/usr/bin/env python3
"""Validate AI-related links across hwcfg.ehc, swcfg.esc, and logic.egs."""

import argparse
import sys

import trim_hwcfg_ai as hw
import trim_logic_ai as logic
import trim_swcfg_ai as sw


REMOVED_SW_IDS = {
    item_id
    for expected in sw.EXPECTED_REMOVALS.values()
    for item_id in expected
}
REMOVED_LOGIC_AI_IDS = {"Uaf", "Ubf", "Ucf", "Uxf"}


def read_len_text(data, offset):
    raw, end = logic.read_len_bytes(data, offset)
    return logic.decode_text(raw), end


def generic_ids(body, header_size, section_name):
    return {
        sw.record_id(record)
        for record in sw.split_records(body, header_size, section_name)
    }


def parse_hwcfg(path):
    with open(path, "rb") as source:
        data = source.read()
    _, items = hw.parse_items(data)
    by_type = {item_type: body for item_type, body in items}
    if len(by_type) != len(items):
        raise ValueError("hwcfg contains duplicate item types")
    for required in (1, 2, 3, 4, 5, 8):
        if required not in by_type:
            raise ValueError(f"hwcfg is missing item type {required}")

    hardware_records = hw.split_records(
        by_type[1], 6, hw.u16(by_type[1]), "hardware AI"
    )
    hardware_count = len(hardware_records)

    logic_ai_ids = set()
    recording_ids = set()
    telemetry_ids = set()
    logic_records = hw.split_records(
        by_type[2], 6, hw.u16(by_type[2]), "logic AI"
    )
    for record in logic_records:
        item_id = hw.record_id(record)
        logic_ai_ids.add(item_id)
        offset = 3 + record[2]
        offset += 2
        offset += 3
        set_ao = record[offset]
        offset += 1
        if set_ao:
            _, offset = read_len_text(record, offset)
        if offset + 3 > len(record):
            raise ValueError(f"logic AI {item_id} fixed fields are truncated")
        hardware_index = record[offset]
        if hardware_index >= hardware_count:
            raise ValueError(
                f"logic AI {item_id} references hardware AI {hardware_index}, "
                f"but only {hardware_count} exist"
            )
        offset += 3
        for destination in (recording_ids, None, telemetry_ids):
            if offset >= len(record):
                raise ValueError(f"logic AI {item_id} output flags are truncated")
            enabled = record[offset]
            offset += 1
            if enabled:
                destination_id, offset = read_len_text(record, offset)
                if destination is not None:
                    destination.add(destination_id)
        if offset != len(record):
            raise ValueError(
                f"logic AI {item_id} has {len(record) - offset} trailing byte(s)"
            )

    measurement_ai_ids = set()
    measurement_value_ids = set()
    measurement_records = hw.split_records(
        by_type[8], 7, hw.u16(by_type[8]), "measurement AI"
    )
    for record in measurement_records:
        item_id = hw.record_id(record)
        measurement_ai_ids.add(item_id)
        offset = 3 + record[2]
        offset += 2
        offset += 4
        if offset + 4 > len(record):
            raise ValueError(f"measurement AI {item_id} fixed fields are truncated")
        hardware_index = record[offset]
        if hardware_index >= hardware_count:
            raise ValueError(
                f"measurement AI {item_id} references hardware AI {hardware_index}, "
                f"but only {hardware_count} exist"
            )
        offset += 3
        enabled = record[offset]
        offset += 1
        if enabled:
            flag_id, offset = read_len_text(record, offset)
            measurement_value_ids.add(flag_id)
        if offset != len(record):
            raise ValueError(
                f"measurement AI {item_id} has {len(record) - offset} trailing byte(s)"
            )

    return {
        "hardware_count": hardware_count,
        "logic_ai_ids": logic_ai_ids,
        "recording_ids": recording_ids,
        "telemetry_ids": telemetry_ids,
        "measurement_ai_ids": measurement_ai_ids,
        "measurement_value_ids": measurement_value_ids,
        "di_ids": generic_ids(by_type[3], 6, "DI"),
        "do_ids": generic_ids(by_type[4], 6, "DO"),
        "led_ids": generic_ids(by_type[5], 6, "LED"),
    }


def parse_swcfg(path):
    with open(path, "rb") as source:
        data = source.read()
    _, items = sw.parse_items(data)
    by_type = {item_type: body for item_type, body in items}
    if len(by_type) != len(items):
        raise ValueError("swcfg contains duplicate item types")
    for required in (6, 8, 10):
        if required not in by_type:
            raise ValueError(f"swcfg is missing item type {required}")
    return {
        "recording_ids": generic_ids(by_type[6], 6, "recording AI"),
        "telemetry_ids": generic_ids(by_type[8], 6, "telemetry AI"),
        "measurement_ids": generic_ids(by_type[10], 6, "measurement value"),
    }


def outer_output_id(record):
    if record[0] != logic.TYPE_OUTER_OUTPUT or len(record) < 19:
        raise ValueError("invalid outer-output record")
    item_id, end = read_len_text(record, 18)
    if end + 4 != len(record):
        raise ValueError("outer-output trailing field has an unexpected size")
    return item_id


def validate_logic(path, hardware):
    with open(path, "rb") as source:
        data = source.read()
    _, graphs = logic.parse_file(data)

    counts = {"graphs": len(graphs), "nodes": 0, "ai_inputs": 0, "di_inputs": 0,
              "do_outputs": 0, "led_outputs": 0}
    for graph in graphs:
        records = graph["records"]
        counts["nodes"] += len(records)
        logic.validate_references(records, graph["name"])
        for node_index, record in enumerate(records):
            if record[0] == logic.TYPE_AI_SET:
                for item_id in logic.ai_set_ids(record):
                    counts["ai_inputs"] += 1
                    if item_id not in hardware["logic_ai_ids"]:
                        raise ValueError(
                            f"graph {graph['name']} node {node_index} AISET input "
                            f"{item_id} is absent from hwcfg"
                        )
            elif record[0] == logic.TYPE_OUTER_INPUT:
                item_id = logic.outer_input_id(record)
                source_type = record[6]
                if source_type == 0:
                    counts["ai_inputs"] += 1
                    if item_id not in hardware["logic_ai_ids"]:
                        raise ValueError(
                            f"graph {graph['name']} node {node_index} AI input "
                            f"{item_id} is absent from hwcfg"
                        )
                elif source_type == 1:
                    counts["di_inputs"] += 1
                    if item_id not in hardware["di_ids"]:
                        raise ValueError(
                            f"graph {graph['name']} node {node_index} DI input "
                            f"{item_id} is absent from hwcfg"
                        )
                elif source_type == 11:
                    counts["ai_inputs"] += 1
                    if item_id not in hardware["measurement_ai_ids"]:
                        raise ValueError(
                            f"graph {graph['name']} node {node_index} measurement AI "
                            f"input {item_id} is absent from hwcfg"
                        )
            elif record[0] == logic.TYPE_OUTER_OUTPUT:
                item_id = outer_output_id(record)
                destination_type = record[13]
                if destination_type == 0:
                    counts["do_outputs"] += 1
                    if item_id not in hardware["do_ids"]:
                        raise ValueError(
                            f"graph {graph['name']} node {node_index} DO output "
                            f"{item_id} is absent from hwcfg"
                        )
                elif destination_type == 2:
                    counts["led_outputs"] += 1
                    if item_id not in hardware["led_ids"]:
                        raise ValueError(
                            f"graph {graph['name']} node {node_index} LED output "
                            f"{item_id} is absent from hwcfg"
                        )
    return counts


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("hwcfg", help="path to hwcfg.ehc")
    parser.add_argument("swcfg", help="path to swcfg.esc")
    parser.add_argument("logic", help="path to logic.egs")
    return parser.parse_args()


def main():
    args = parse_args()
    hardware = parse_hwcfg(args.hwcfg)
    software = parse_swcfg(args.swcfg)
    logic_counts = validate_logic(args.logic, hardware)

    remaining_removed_sw = (
        software["recording_ids"]
        | software["telemetry_ids"]
        | software["measurement_ids"]
    ) & REMOVED_SW_IDS
    if remaining_removed_sw:
        raise ValueError(
            f"swcfg still contains removed records: {sorted(remaining_removed_sw)}"
        )
    remaining_removed_logic = hardware["logic_ai_ids"] & REMOVED_LOGIC_AI_IDS
    if remaining_removed_logic:
        raise ValueError(
            f"hwcfg still contains removed logic AI IDs: {sorted(remaining_removed_logic)}"
        )

    direct_recording = software["recording_ids"] & hardware["recording_ids"]
    direct_telemetry = software["telemetry_ids"] & hardware["telemetry_ids"]
    direct_measurement = software["measurement_ids"] & hardware["measurement_value_ids"]
    software_recording = software["recording_ids"] - direct_recording
    software_telemetry = software["telemetry_ids"] - direct_telemetry
    software_measurement = software["measurement_ids"] - direct_measurement

    print(
        f"hwcfg: hardware AI={hardware['hardware_count']}, "
        f"logic AI={len(hardware['logic_ai_ids'])}, "
        f"measurement AI={len(hardware['measurement_ai_ids'])}"
    )
    print(
        f"swcfg direct mappings: recording={len(direct_recording)}, "
        f"telemetry={len(direct_telemetry)}, measurement={len(direct_measurement)}"
    )
    print(
        "swcfg software/intermediate IDs: recording="
        + ",".join(sorted(software_recording))
    )
    print("  telemetry=" + ",".join(sorted(software_telemetry)))
    print("  measurement=" + ",".join(sorted(software_measurement)))
    print(
        "logic: "
        + ", ".join(f"{key}={value}" for key, value in logic_counts.items())
    )
    print("validation passed")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
