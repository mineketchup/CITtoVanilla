
#!/usr/bin/env python3
"""
VANILLA RESOURCE PACK MERGER
Minecraft Java 26.3
Version 1.1

Merges already-converted vanilla Minecraft resource packs.

Features:
- Supports modern min_format / max_format metadata.
- Supports legacy pack_format metadata.
- Merges assets/minecraft/items/*.json definitions.
- Combines compatible minecraft:select cases.
- Preserves vanilla fallback models.
- Merges assets/*/atlases/*.json source arrays.
- Preserves namespaces and supporting assets.
- Detects namespace and file collisions.
- Detects conflicting rename cases.
- Removes macOS metadata.
- Writes MERGE_REPORT.txt into the resulting ZIP.

Usage:
    python pack-merger.py "first.zip" "second.zip"

Optional:
    -o "Combined_Pack.zip"
    --name "Combined CIT Pack"
    --description "Combined vanilla CIT resource pack"
"""

import argparse
import copy
import json
import sys
import zipfile

from collections import defaultdict
from pathlib import Path


VERSION = "1.1"
MERGE_REPORT_NAME = "MERGE_REPORT.txt"


# ------------------------------------------------------------
# GENERAL HELPERS
# ------------------------------------------------------------

def canonical_json(value):
    """Stable JSON representation for comparisons and deduplication."""
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":")
    )


def is_macos_metadata(path):
    parts = path.split("/")
    filename = parts[-1] if parts else ""

    return (
        "__MACOSX" in parts
        or filename == ".DS_Store"
        or filename.startswith("._")
    )


def is_atlas_json(path):
    """
    Match atlas JSON files in any asset namespace.

    Examples:
        assets/minecraft/atlases/blocks.json
        assets/minecraft/atlases/items.json
        assets/example/atlases/custom.json
    """
    parts = path.split("/")

    return (
        len(parts) == 4
        and parts[0] == "assets"
        and parts[2] == "atlases"
        and parts[3].lower().endswith(".json")
    )


def is_item_definition(path):
    """Match vanilla item definition JSON files."""
    parts = path.split("/")

    return (
        len(parts) == 4
        and parts[0] == "assets"
        and parts[1] == "minecraft"
        and parts[2] == "items"
        and parts[3].lower().endswith(".json")
    )


def load_json(data, source_name, internal_path):
    try:
        return json.loads(data.decode("utf-8-sig"))
    except Exception as exc:
        raise RuntimeError(
            f"Invalid JSON in {source_name}: {internal_path}\n{exc}"
        )


def encode_json(data):
    return (
        json.dumps(
            data,
            indent=2,
            ensure_ascii=False
        ) + "\n"
    ).encode("utf-8")


# ------------------------------------------------------------
# MODERN AND LEGACY PACK FORMAT VALIDATION
# ------------------------------------------------------------

def get_format_signature(metadata, source_name):
    """
    Read the format declaration from pack.mcmeta.

    Modern format:
        min_format: [97, 1]
        max_format: [97, 1]

    Legacy format:
        pack_format: integer

    The merger does not assume that modern format numbers can
    be converted into legacy pack_format numbers.
    """

    if not isinstance(metadata, dict):
        raise RuntimeError(
            f"Invalid pack.mcmeta in {source_name}"
        )

    pack = metadata.get("pack")

    if not isinstance(pack, dict):
        raise RuntimeError(
            f"Missing 'pack' object in {source_name}/pack.mcmeta"
        )

    has_min = "min_format" in pack
    has_max = "max_format" in pack
    has_legacy = "pack_format" in pack

    if has_min != has_max:
        raise RuntimeError(
            f"Incomplete format declaration in {source_name}.\n"
            "Both min_format and max_format must be present."
        )

    if has_min and has_max:
        minimum = pack["min_format"]
        maximum = pack["max_format"]

        if (
            not isinstance(minimum, list)
            or not isinstance(maximum, list)
            or not minimum
            or not maximum
            or not all(type(value) is int for value in minimum)
            or not all(type(value) is int for value in maximum)
        ):
            raise RuntimeError(
                f"Invalid min_format or max_format in {source_name}."
            )

        if tuple(minimum) > tuple(maximum):
            raise RuntimeError(
                f"min_format is greater than max_format in {source_name}."
            )

        signature = {
            "min_format": tuple(minimum),
            "max_format": tuple(maximum)
        }

    elif has_legacy:
        legacy = pack["pack_format"]

        if type(legacy) is not int:
            raise RuntimeError(
                f"Invalid pack_format in {source_name}."
            )

        signature = {
            "pack_format": legacy
        }

    else:
        raise RuntimeError(
            f"No supported pack format declaration found in "
            f"{source_name}/pack.mcmeta.\n"
            "Expected either min_format/max_format or pack_format."
        )

    # Preserve and compare supported_formats if provided.
    if "supported_formats" in pack:
        supported = pack["supported_formats"]

        if not isinstance(supported, dict):
            raise RuntimeError(
                f"Invalid supported_formats in {source_name}."
            )

        signature["supported_formats"] = canonical_json(supported)

    return signature


def format_signature_text(signature):
    if "pack_format" in signature:
        return f"pack_format={signature['pack_format']}"

    minimum = list(signature["min_format"])
    maximum = list(signature["max_format"])

    return (
        f"min_format={minimum}, "
        f"max_format={maximum}"
    )


# ------------------------------------------------------------
# ATLAS MERGING
# ------------------------------------------------------------

def merge_atlas_json(base, incoming, path, report):
    """
    Merge atlas definitions by combining their sources arrays.

    Source objects are retained exactly as provided.
    All other top-level settings must be compatible.
    """

    if not isinstance(base, dict) or not isinstance(incoming, dict):
        raise RuntimeError(
            f"Atlas definition must be a JSON object: {path}"
        )

    base_sources = base.get("sources")
    incoming_sources = incoming.get("sources")

    if not isinstance(base_sources, list):
        raise RuntimeError(
            f"Atlas has no valid 'sources' array: {path}"
        )

    if not isinstance(incoming_sources, list):
        raise RuntimeError(
            f"Atlas has no valid 'sources' array: {path}"
        )

    base_settings = {
        key: value
        for key, value in base.items()
        if key != "sources"
    }

    incoming_settings = {
        key: value
        for key, value in incoming.items()
        if key != "sources"
    }

    if canonical_json(base_settings) != canonical_json(incoming_settings):
        raise RuntimeError(
            "Incompatible atlas settings detected.\n"
            f"Atlas: {path}\n"
            "The atlas files contain different settings outside "
            "their 'sources' arrays. The merger will not silently "
            "discard either configuration."
        )

    merged_sources = []
    seen = set()

    for source in base_sources + incoming_sources:
        key = canonical_json(source)

        if key in seen:
            continue

        seen.add(key)
        merged_sources.append(copy.deepcopy(source))

    added = len(merged_sources) - len(base_sources)

    report["atlas_sources_added"][path] += max(0, added)

    report["atlas_source_duplicates"][path] += (
        len(base_sources)
        + len(incoming_sources)
        - len(merged_sources)
    )

    result = copy.deepcopy(base)
    result["sources"] = merged_sources

    return result


# ------------------------------------------------------------
# ITEM DEFINITION MERGING
# ------------------------------------------------------------

def merge_select_nodes(base, incoming, path, report):
    """
    Merge two compatible minecraft:select nodes.

    Cases are combined using their 'when' value as the identifier.

    Identical cases are deduplicated.
    Different models for the same 'when' value are conflicts.
    """

    if base.get("property") != incoming.get("property"):
        raise RuntimeError(
            f"Incompatible select properties in {path}:\n"
            f"{base.get('property')} != {incoming.get('property')}"
        )

    if base.get("component") != incoming.get("component"):
        raise RuntimeError(
            f"Incompatible select components in {path}:\n"
            f"{base.get('component')} != {incoming.get('component')}"
        )

    base_cases = base.get("cases")
    incoming_cases = incoming.get("cases")

    if not isinstance(base_cases, list):
        raise RuntimeError(
            f"Invalid minecraft:select cases array in {path}"
        )

    if not isinstance(incoming_cases, list):
        raise RuntimeError(
            f"Invalid minecraft:select cases array in {path}"
        )

    result = copy.deepcopy(base)

    merged_cases = []
    cases_by_when = {}

    for case in base_cases + incoming_cases:
        if not isinstance(case, dict) or "when" not in case:
            raise RuntimeError(
                f"Invalid select case in {path}:\n{case!r}"
            )

        when_key = canonical_json(case["when"])
        case_key = canonical_json(case)

        if when_key in cases_by_when:
            existing = cases_by_when[when_key]

            if canonical_json(existing) == case_key:
                report["item_cases_duplicates"] += 1
                continue

            raise RuntimeError(
                "Conflicting rename case detected.\n"
                f"Item definition: {path}\n"
                f"Case 'when': {case['when']!r}\n"
                "The same rename condition points to different models.\n"
                f"First: {canonical_json(existing)}\n"
                f"Second: {case_key}\n"
                "Resolve this conflict before merging."
            )

        cases_by_when[when_key] = copy.deepcopy(case)
        merged_cases.append(copy.deepcopy(case))

    added = max(0, len(merged_cases) - len(base_cases))

    report["item_cases_added"] += added
    result["cases"] = merged_cases

    # Preserve the vanilla fallback model.
    base_fallback = base.get("fallback")
    incoming_fallback = incoming.get("fallback")

    if (
        base_fallback is not None
        and incoming_fallback is not None
        and canonical_json(base_fallback)
        != canonical_json(incoming_fallback)
    ):
        raise RuntimeError(
            "Conflicting fallback models in item definition:\n"
            f"{path}\n"
            f"First fallback: {canonical_json(base_fallback)}\n"
            f"Second fallback: {canonical_json(incoming_fallback)}"
        )

    if base_fallback is None and incoming_fallback is not None:
        result["fallback"] = copy.deepcopy(incoming_fallback)

    elif base_fallback is not None:
        result["fallback"] = copy.deepcopy(base_fallback)

    # Preserve and compare other select properties.
    special_keys = {"cases", "fallback"}

    all_keys = set(base.keys()) | set(incoming.keys())

    for key in all_keys - special_keys:
        if key not in base:
            result[key] = copy.deepcopy(incoming[key])

        elif key not in incoming:
            continue

        elif canonical_json(base[key]) != canonical_json(incoming[key]):
            raise RuntimeError(
                "Incompatible minecraft:select configuration:\n"
                f"Item definition: {path}\n"
                f"Property: {key}\n"
                f"First: {canonical_json(base[key])}\n"
                f"Second: {canonical_json(incoming[key])}"
            )

    return result


def merge_json_nodes(base, incoming, path, report):
    """
    Recursively merge item-definition JSON structures.

    Compatible minecraft:select nodes receive merged cases.
    Other structures must be compatible.
    """

    if isinstance(base, dict) and isinstance(incoming, dict):

        if (
            base.get("type") == "minecraft:select"
            and incoming.get("type") == "minecraft:select"
        ):
            return merge_select_nodes(
                base,
                incoming,
                path,
                report
            )

        result = copy.deepcopy(base)

        for key, incoming_value in incoming.items():

            if key not in result:
                result[key] = copy.deepcopy(incoming_value)
                continue

            result[key] = merge_json_nodes(
                result[key],
                incoming_value,
                f"{path} -> {key}",
                report
            )

        return result

    if isinstance(base, list) and isinstance(incoming, list):

        if canonical_json(base) == canonical_json(incoming):
            return copy.deepcopy(base)

        raise RuntimeError(
            "Incompatible JSON arrays in item definition:\n"
            f"{path}\n"
            "The merger cannot safely combine these arrays."
        )

    if canonical_json(base) == canonical_json(incoming):
        return copy.deepcopy(base)

    raise RuntimeError(
        "Incompatible item-definition values:\n"
        f"{path}\n"
        f"First: {base!r}\n"
        f"Second: {incoming!r}"
    )


def merge_item_json(base, incoming, path, report):
    result = merge_json_nodes(
        base,
        incoming,
        path,
        report
    )

    report["item_definitions_merged"] += 1

    return result


# ------------------------------------------------------------
# PACK METADATA
# ------------------------------------------------------------

def read_pack_metadata(files, source_name):
    if "pack.mcmeta" not in files:
        raise RuntimeError(
            f"{source_name} does not contain pack.mcmeta"
        )

    metadata = load_json(
        files["pack.mcmeta"],
        source_name,
        "pack.mcmeta"
    )

    if not isinstance(metadata, dict):
        raise RuntimeError(
            f"Invalid pack.mcmeta in {source_name}"
        )

    return metadata


# ------------------------------------------------------------
# ZIP READING
# ------------------------------------------------------------

def read_resource_pack(zip_path):
    zip_path = Path(zip_path)

    if not zip_path.is_file():
        raise RuntimeError(
            f"Input ZIP does not exist: {zip_path}"
        )

    if not zipfile.is_zipfile(zip_path):
        raise RuntimeError(
            f"Not a valid ZIP resource pack: {zip_path}"
        )

    files = {}

    with zipfile.ZipFile(zip_path, "r") as archive:

        for info in archive.infolist():

            if info.is_dir():
                continue

            path = info.filename.replace("\\", "/").lstrip("/")

            if not path or is_macos_metadata(path):
                continue

            if path in files:
                duplicate_data = archive.read(info)

                if files[path] != duplicate_data:
                    raise RuntimeError(
                        f"Duplicate conflicting ZIP entry:\n"
                        f"{zip_path.name}: {path}"
                    )

                continue

            files[path] = archive.read(info)

    if not files:
        raise RuntimeError(
            f"No usable files found in {zip_path}"
        )

    metadata = read_pack_metadata(files, zip_path.name)
    format_signature = get_format_signature(
        metadata,
        zip_path.name
    )

    return {
        "path": zip_path,
        "name": zip_path.stem,
        "files": files,
        "metadata": metadata,
        "format_signature": format_signature
    }


# ------------------------------------------------------------
# NAMESPACE INSPECTION
# ------------------------------------------------------------

def get_asset_namespaces(files):
    namespaces = set()

    for path in files:
        parts = path.split("/")

        if len(parts) >= 2 and parts[0] == "assets":
            namespace = parts[1]

            if namespace != "minecraft":
                namespaces.add(namespace)

    return namespaces


def check_namespace_collisions(packs):
    seen = {}

    for pack in packs:
        namespaces = get_asset_namespaces(pack["files"])

        for namespace in namespaces:
            if namespace in seen:
                raise RuntimeError(
                    "Namespace collision detected.\n"
                    f"Namespace: {namespace}\n"
                    f"First pack: {seen[namespace]}\n"
                    f"Second pack: {pack['name']}\n\n"
                    "Convert each source pack using a different "
                    "--namespace value before merging."
                )

            seen[namespace] = pack["name"]


# ------------------------------------------------------------
# MERGING ENGINE
# ------------------------------------------------------------

def create_report():
    return {
        "files_added": 0,
        "identical_files_skipped": 0,
        "atlas_files_merged": 0,
        "atlas_sources_added": defaultdict(int),
        "atlas_source_duplicates": defaultdict(int),
        "item_definitions_merged": 0,
        "item_cases_added": 0,
        "item_cases_duplicates": 0,
        "item_definitions_added": 0,
        "warnings": []
    }


def merge_packs(packs, report):
    merged = {}

    # pack.png is handled separately because every resource pack normally has its own thumbnail.
    pack_icons = []

    for pack in packs:

        for path, data in pack["files"].items():
            if path == "pack.png":
                pack_icons.append(data)
                continue

            if path == "pack.mcmeta":
                continue

            if path == MERGE_REPORT_NAME:
                raise RuntimeError(
                    f"Input pack already contains {MERGE_REPORT_NAME}. "
                    "Rename or remove it before merging."
                )

            # Merge atlas source arrays.
            if is_atlas_json(path):

                incoming = load_json(
                    data,
                    pack["name"],
                    path
                )

                if path not in merged:
                    merged[path] = data
                    continue

                base = load_json(
                    merged[path],
                    "combined pack",
                    path
                )

                merged_json = merge_atlas_json(
                    base,
                    incoming,
                    path,
                    report
                )

                merged[path] = encode_json(merged_json)
                report["atlas_files_merged"] += 1
                continue

            # Merge vanilla item definitions.
            if is_item_definition(path):

                incoming = load_json(
                    data,
                    pack["name"],
                    path
                )

                if path not in merged:
                    merged[path] = data
                    report["item_definitions_added"] += 1
                    continue

                base = load_json(
                    merged[path],
                    "combined pack",
                    path
                )

                merged_json = merge_item_json(
                    base,
                    incoming,
                    path,
                    report
                )

                merged[path] = encode_json(merged_json)
                continue

            # Ordinary files must never silently overwrite each other.
            if path not in merged:
                merged[path] = data
                report["files_added"] += 1
                continue

            if merged[path] == data:
                report["identical_files_skipped"] += 1
                continue

            raise RuntimeError(
                "File collision detected.\n"
                f"File: {path}\n"
                f"Conflicting source pack: {pack['name']}\n\n"
                "The two packs contain different files at the same "
                "path. The merger will not silently overwrite either."
            )

    return merged


# ------------------------------------------------------------
# REPORT GENERATION
# ------------------------------------------------------------

def make_merge_report(packs, files, report):
    lines = [
        "VANILLA RESOURCE PACK MERGE REPORT",
        f"Merger version: {VERSION}",
        "",
        "INPUT PACKS",
        "-----------"
    ]

    for pack in packs:
        lines.append(f"- {pack['name']}")
        lines.append(
            "  Format: "
            + format_signature_text(pack["format_signature"])
        )

        namespaces = sorted(
            get_asset_namespaces(pack["files"])
        )

        lines.append(
            "  Namespaces: "
            + (", ".join(namespaces) if namespaces else "(none)")
        )

    lines.extend([
        "",
        "MERGE RESULTS",
        "-------------",
        f"Files in combined pack: {len(files)}",
        f"Ordinary files added: {report['files_added']}",
        (
            "Identical ordinary files skipped: "
            f"{report['identical_files_skipped']}"
        ),
        (
            "Item definitions merged: "
            f"{report['item_definitions_merged']}"
        ),
        (
            "New item definitions added: "
            f"{report['item_definitions_added']}"
        ),
        (
            "Rename cases added: "
            f"{report['item_cases_added']}"
        ),
        (
            "Duplicate rename cases skipped: "
            f"{report['item_cases_duplicates']}"
        ),
        (
            "Atlas merge operations: "
            f"{report['atlas_files_merged']}"
        ),
        "",
        "ATLAS DETAILS",
        "-------------"
    ])

    if report["atlas_sources_added"]:
        for path in sorted(report["atlas_sources_added"]):
            lines.append(
                f"{path}: "
                f"{report['atlas_sources_added'][path]} "
                "new sources added; "
                f"{report['atlas_source_duplicates'][path]} "
                "duplicate sources skipped"
            )
    else:
        lines.append("No atlas files needed merging.")

    lines.extend([
        "",
        "WARNINGS",
        "--------"
    ])

    if report["warnings"]:
        lines.extend(
            f"- {warning}"
            for warning in report["warnings"]
        )
    else:
        lines.append("None.")

    lines.extend([
        "",
        "STATUS",
        "------",
        "Merge completed successfully.",
        "",
        "NOTE:",
        "This report verifies the structural merge only. "
        "It does not replace testing the combined resource pack "
        "inside Minecraft."
    ])

    return "\n".join(lines) + "\n"


# ------------------------------------------------------------
# OUTPUT ZIP
# ------------------------------------------------------------

def write_output_zip(output_path, files, report_text):
    output_path = Path(output_path)

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    if output_path.exists():
        output_path.unlink()

    with zipfile.ZipFile(
        output_path,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9
    ) as archive:

        for path in sorted(files):
            archive.writestr(path, files[path])

        archive.writestr(
            MERGE_REPORT_NAME,
            report_text.encode("utf-8")
        )

    return output_path


# ------------------------------------------------------------
# MAIN
# ------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description=(
            "Merge multiple already-converted vanilla "
            "Minecraft resource packs."
        )
    )

    parser.add_argument(
        "inputs",
        nargs="+",
        help="Input converted resource-pack ZIP files."
    )

    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output ZIP filename."
    )

    parser.add_argument(
        "--name",
        default=None,
        help="Combined resource pack display name."
    )

    parser.add_argument(
        "--description",
        default=None,
        help="Combined resource pack description."
    )

    parser.add_argument(
        "--pack-icon",
        default=None,
        help=(
            "Optional PNG image to use as the combined resource pack icon. "
            "If omitted, the first input pack's pack.png is used."
        )
    )

    args = parser.parse_args()

    if len(args.inputs) < 2:
        parser.error(
            "Provide at least two converted resource packs."
        )

    print()
    print("=" * 60)
    print("VANILLA RESOURCE PACK MERGER")
    print(f"Version {VERSION}")
    print("=" * 60)
    print()

    packs = []

    for input_path in args.inputs:
        print(f"Reading: {input_path}")

        pack = read_resource_pack(input_path)
        packs.append(pack)

        print(f"  Files: {len(pack['files'])}")
        print(
            "  Format: "
            + format_signature_text(pack["format_signature"])
        )

        namespaces = sorted(
            get_asset_namespaces(pack["files"])
        )

        print(
            "  Namespaces: "
            + (", ".join(namespaces) if namespaces else "(none)")
        )

    # All packs must declare the same format range.
    signatures = {
        canonical_json(pack["format_signature"])
        for pack in packs
    }

    if len(signatures) != 1:
        details = "\n".join(
            f"- {pack['name']}: "
            f"{format_signature_text(pack['format_signature'])}"
            for pack in packs
        )

        raise RuntimeError(
            "The input packs use different resource-pack format "
            "declarations.\n"
            f"{details}"
        )

    # Unique generated namespaces are important.
    check_namespace_collisions(packs)

    report = create_report()

    print()
    print("Merging files...")
    print()

    merged_files = merge_packs(
        packs,
        report
    )


    # Choose the combined resource pack icon.
    if args.pack_icon:
        icon_path = Path(args.pack_icon)

        if not icon_path.is_file():
            raise RuntimeError(
                f"Specified pack icon does not exist: {icon_path}"
            )

        merged_files["pack.png"] = icon_path.read_bytes()

    elif "pack.png" in packs[0]["files"]:
        merged_files["pack.png"] = packs[0]["files"]["pack.png"]


    # Keep the first pack's metadata and its format declarations.
    metadata = copy.deepcopy(packs[0]["metadata"])

    if "pack" not in metadata:
        metadata["pack"] = {}

    if args.description:
        metadata["pack"]["description"] = args.description

    elif args.name:
        metadata["pack"]["description"] = args.name

    merged_files["pack.mcmeta"] = encode_json(metadata)

    # Choose output filename.
    if args.output:
        output_path = Path(args.output)

        if output_path.suffix.lower() != ".zip":
            output_path = output_path.with_suffix(".zip")

    else:
        output_path = Path(
            "Combined_" + "_".join(
                pack["name"] for pack in packs
            ) + ".zip"
        )

    # Prevent overwriting one of the inputs.
    input_resolved = {
        Path(pack["path"]).resolve()
        for pack in packs
    }

    if output_path.resolve() in input_resolved:
        raise RuntimeError(
            "Output path matches one of the input ZIP files. "
            "Choose a different output filename."
        )

    report_text = make_merge_report(
        packs,
        merged_files,
        report
    )

    print("Writing combined ZIP...")

    write_output_zip(
        output_path,
        merged_files,
        report_text
    )

    print()
    print("=" * 60)
    print("MERGE COMPLETED")
    print("=" * 60)
    print()
    print(f"Output: {output_path.resolve()}")
    print(f"Files: {len(merged_files)}")
    print(
        f"Item definitions merged: "
        f"{report['item_definitions_merged']}"
    )
    print(
        f"Rename cases added: "
        f"{report['item_cases_added']}"
    )
    print(
        f"Atlas merge operations: "
        f"{report['atlas_files_merged']}"
    )
    print()
    print(f"Full report: {MERGE_REPORT_NAME}")
    print()


if __name__ == "__main__":
    try:
        main()

    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(1)

    except Exception as exc:
        print()
        print("=" * 60)
        print("MERGE FAILED")
        print("=" * 60)
        print(str(exc))
        print()
        sys.exit(1)
