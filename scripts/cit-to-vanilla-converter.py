
#!/usr/bin/env python3
"""
OptiFine CIT -> Vanilla Minecraft Java 26.3 resource pack (v31).

Resource-pack-only conversion:
- No datapack
- No functions or commands
- No inventory scanning
- No custom_model_data modification

Uses Java item model definitions:
  minecraft:select
  property: minecraft:component
  component: minecraft:custom_name

Automatic aliases use the selected Minecraft language from
client.jar when possible, followed by any filename suffix.

Manual edits in CIT_NAME_ALIASES.csv are preserved.

Usage:
  python cit-to-vanilla-converter.py "CIT pack.zip" -o "CIT pack to Vanilla"

Optional:
  --client-jar "path/to/26.3/client.jar"
  --language en_us
  --external-pack "External Resource Pack.zip"  (repeatable)
  --inspect-only

Language examples: en_us, de_de, fr_fr, ja_jp, pt_br.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import shutil
import zipfile
from functools import lru_cache

from collections import defaultdict
from pathlib import Path, PurePosixPath

# Pillow is optional. It is used only to repair image files whose contents do
# not match their .png extension (for example JPEG data saved as mirror.png).
try:
    from PIL import Image
    PILLOW_AVAILABLE = True
except ImportError:
    Image = None
    PILLOW_AVAILABLE = False

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


CIT_ROOT = "assets/minecraft/optifine/cit"

# Default namespace; can be overridden with --namespace at runtime.
NAMESPACE = "cit_to_vanilla"


def normalize_namespace(namespace: str) -> str:
    """Validate a Minecraft resource namespace."""
    namespace = namespace.strip().lower()

    if not re.fullmatch(r"[a-z0-9_.-]+", namespace):
        raise SystemExit(
            f"Invalid namespace: {namespace!r}. "
            "Use only lowercase letters, numbers, underscores, "
            "hyphens and periods."
        )

    return namespace

# Java 26.3 resource pack format.
RESOURCE_FORMAT = [97, 1]


# ------------------------------------------------------------
# General helpers
# ------------------------------------------------------------

def write_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(obj, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8"
    )


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def read_source(src: Path, work: Path) -> Path:
    if src.is_dir():
        return src

    if not zipfile.is_zipfile(src):
        raise SystemExit(f"Input is not a ZIP or directory: {src}")

    dest = work / "source"
    dest.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(src) as z:
        z.extractall(dest)

    kids = list(dest.iterdir())

    if len(kids) == 1 and kids[0].is_dir():
        return kids[0]

    return dest


def read_props(path: Path) -> dict[str, str]:
    result = {}

    for raw in path.read_text(
        encoding="utf-8-sig",
        errors="replace"
    ).splitlines():

        line = raw.strip()

        if not line or line.startswith(("#", "!")):
            continue

        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        result[key.strip()] = value.strip()

    return result


def parse_match_items(cfg: dict[str, str]) -> list[str]:
    raw = cfg.get("matchItems", cfg.get("items", ""))

    result = []

    for token in re.split(r"[\s,]+", raw.strip()):
        if not token:
            continue

        # Tag expansion is not implemented.
        if token.startswith("#"):
            continue

        if ":" not in token:
            token = "minecraft:" + token

        result.append(token)

    return list(dict.fromkeys(result))


def parse_cit_name(raw: str) -> tuple[str, str]:
    value = raw.strip()

    if ":" in value:
        prefix, rest = value.split(":", 1)

        if prefix.lower() in (
            "ipattern",
            "pattern",
            "iregex",
            "regex"
        ):
            return prefix.lower(), rest

    return "exact", value


def add_cit_textures_to_atlases(
    rp: Path,
    items_atlas_texture_ids: set[str]
):
    """Register original CIT textures in blocks and isolated clones in items.

    Original CIT textures remain in the blocks atlas. Special item models
    receive per-item texture copies under cit/_items_atlas/, so they can use
    the items atlas without registering vanilla block sprites in two atlases.
    """
    texture_root = rp / "assets" / NAMESPACE / "textures" / "cit"
    blocks_ids = set()

    if texture_root.exists():
        for texture in texture_root.rglob("*.png"):
            relative = texture.relative_to(texture_root).with_suffix("")
            texture_id = f"{NAMESPACE}:cit/{relative.as_posix()}"
            if not relative.as_posix().startswith("_items_atlas/"):
                blocks_ids.add(texture_id)

    def append_single_sources(atlas_name: str, texture_ids: set[str]):
        if not texture_ids:
            return

        atlas_path = (
            rp / "assets" / "minecraft" / "atlases" / f"{atlas_name}.json"
        )
        data = read_json(atlas_path)
        if not isinstance(data, dict):
            data = {}

        sources = data.get("sources")
        if not isinstance(sources, list):
            sources = []

        existing = {
            source.get("resource")
            for source in sources
            if isinstance(source, dict)
            and source.get("type") in ("minecraft:single", "single")
        }

        for texture_id in sorted(texture_ids):
            if texture_id not in existing:
                sources.append({
                    "type": "minecraft:single",
                    "resource": texture_id
                })

        data["sources"] = sources
        write_json(atlas_path, data)

    append_single_sources("blocks", blocks_ids)
    append_single_sources("items", items_atlas_texture_ids)


def clone_special_item_model_tree(
    rp: Path,
    client_jar: Path | None,
    model_ref: str,
    item_path: str,
    items_atlas_texture_ids: set[str],
    model_cache: dict[str, str] | None = None
) -> str:
    """Clone a CIT model/parent chain and isolate its non-item textures.

    Vanilla block textures are copied from the target client JAR into unique
    CIT texture IDs. Custom CIT textures are copied too. This prevents a
    sprite such as minecraft:block/white_wool from being registered in both
    blocks and items atlases.
    """
    if model_cache is None:
        model_cache = {}
    cache_key = f"{item_path}|{model_ref}"
    if cache_key in model_cache:
        return model_cache[cache_key]

    namespace, separator, model_path = model_ref.partition(":")
    if not separator:
        namespace, model_path = "minecraft", namespace

    source_model = (
        rp / "assets" / namespace / "models" / f"{model_path}.json"
    )
    data = read_json(source_model)
    if not isinstance(data, dict):
        return model_ref

    safe_item = item_path.strip("/")
    clone_path = f"cit/_items_atlas/{safe_item}/{namespace}/{model_path}"
    clone_ref = f"{NAMESPACE}:{clone_path}"
    clone_file = (
        rp / "assets" / NAMESPACE / "models" / f"{clone_path}.json"
    )
    model_cache[cache_key] = clone_ref

    # Rewrite inherited model parents to their per-item cloned versions.
    parent = data.get("parent")
    if isinstance(parent, str) and parent:
        if parent.startswith("./"):
            parent_path = (
                PurePosixPath(model_path).parent / parent[2:]
            ).as_posix()
            parent_ref = f"{namespace}:{parent_path}"
        elif ":" in parent:
            parent_ref = parent
        else:
            parent_ref = f"minecraft:{parent}"

        parent_namespace, _, parent_model_path = parent_ref.partition(":")
        parent_file = (
            rp / "assets" / parent_namespace / "models"
            / f"{parent_model_path}.json"
        )
        if parent_file.is_file():
            data["parent"] = clone_special_item_model_tree(
                rp, client_jar, parent_ref, item_path,
                items_atlas_texture_ids, model_cache
            )

    textures = data.get("textures")
    if isinstance(textures, dict):
        for key, value in list(textures.items()):
            if not isinstance(value, str) or value.startswith("#"):
                continue

            texture_namespace, sep, texture_path = value.partition(":")
            if not sep:
                texture_namespace, texture_path = namespace, texture_namespace

            # Item-atlas vanilla textures already have the correct atlas.
            if texture_namespace == "minecraft" and texture_path.startswith("item/"):
                continue

            source_entry = (
                f"assets/{texture_namespace}/textures/{texture_path}.png"
            )
            source_file = (
                rp / "assets" / texture_namespace / "textures"
                / f"{texture_path}.png"
            )
            texture_bytes = None

            if source_file.is_file():
                texture_bytes = source_file.read_bytes()
            elif client_jar is not None:
                try:
                    with zipfile.ZipFile(client_jar) as jar:
                        texture_bytes = jar.read(source_entry)
                except (KeyError, OSError, zipfile.BadZipFile):
                    texture_bytes = None

            if texture_bytes is None:
                # Leave unresolved references visible in the model warnings;
                # do not register the original block sprite in items atlas.
                continue

            clone_texture_path = (
                f"cit/_items_atlas/{safe_item}/{texture_namespace}/{texture_path}"
            )
            clone_texture_file = (
                rp / "assets" / NAMESPACE / "textures"
                / f"{clone_texture_path}.png"
            )
            clone_texture_file.parent.mkdir(parents=True, exist_ok=True)
            clone_texture_file.write_bytes(texture_bytes)

            # Preserve animation metadata when the source pack provides it.
            source_mcmeta = Path(str(source_file) + ".mcmeta")
            if source_mcmeta.is_file():
                shutil.copy2(
                    source_mcmeta,
                    Path(str(clone_texture_file) + ".mcmeta")
                )

            clone_texture_id = f"{NAMESPACE}:{clone_texture_path}"
            textures[key] = clone_texture_id
            items_atlas_texture_ids.add(clone_texture_id)

    write_json(clone_file, data)
    return clone_ref


def contains_special_item_model(value) -> bool:
    """Return True when an item definition contains a special model branch."""
    if isinstance(value, dict):
        if value.get("type") == "minecraft:special":
            return True
        return any(
            contains_special_item_model(child)
            for child in value.values()
        )

    if isinstance(value, list):
        return any(
            contains_special_item_model(child)
            for child in value
        )

    return False


def collect_model_texture_ids(
    rp: Path,
    model_ref: str,
    visited: set[str] | None = None
) -> set[str]:
    """Collect all concrete texture IDs used by a model and its parent chain."""
    if visited is None:
        visited = set()

    if model_ref in visited:
        return set()
    visited.add(model_ref)

    namespace, separator, model_path = model_ref.partition(":")
    if not separator:
        namespace, model_path = "minecraft", namespace

    model_file = (
        rp / "assets" / namespace / "models" / f"{model_path}.json"
    )
    data = read_json(model_file)

    if not isinstance(data, dict):
        return set()

    result = set()
    textures = data.get("textures", {})

    if isinstance(textures, dict):
        for value in textures.values():
            if not isinstance(value, str) or value.startswith("#"):
                continue

            if ":" not in value:
                value = f"{namespace}:{value}"

            result.add(value)

    parent = data.get("parent")
    if isinstance(parent, str) and parent:
        if parent.startswith("./"):
            parent_path = (
                PurePosixPath(model_path).parent / parent[2:]
            ).as_posix()
            parent_ref = f"{namespace}:{parent_path}"
        elif ":" in parent:
            parent_ref = parent
        else:
            parent_ref = f"minecraft:{parent}"

        result.update(
            collect_model_texture_ids(rp, parent_ref, visited)
        )

    return result


# ------------------------------------------------------------
# Discover CIT rules
# ------------------------------------------------------------

def discover(pack: Path):
    root = pack / CIT_ROOT

    if not root.exists():
        raise SystemExit(
            f"Could not find CIT folder: {CIT_ROOT}"
        )

    rules = []
    skipped = []

    for pf in sorted(root.rglob("*.properties")):
        cfg = read_props(pf)

        if cfg.get("type", "item").lower() != "item":
            skipped.append((
                pf.relative_to(pack).as_posix(),
                "Non-item CIT type"
            ))
            continue

        items = parse_match_items(cfg)

        if not items:
            skipped.append((
                pf.relative_to(pack).as_posix(),
                "No matchItems/items"
            ))
            continue

        name_raw = cfg.get("nbt.display.Name")

        if name_raw is None:
            skipped.append((
                pf.relative_to(pack).as_posix(),
                "No nbt.display.Name condition"
            ))
            continue

        name_mode, name_pattern = parse_cit_name(name_raw)

        model_path = None
        texture_path = None

        model_value = cfg.get("model")

        if model_value:
            candidate = (
                root
                / pf.parent.relative_to(root)
                / model_value
            )

            if not candidate.suffix:
                candidate = candidate.with_suffix(".json")

            if candidate.exists():
                model_path = candidate
            else:
                skipped.append((
                    pf.relative_to(pack).as_posix(),
                    f"Model JSON not found: {model_value}"
                ))
                continue

        if not model_path and cfg.get("texture"):
            tex_value = cfg["texture"].removesuffix(".png")

            candidates = [
                root / pf.parent.relative_to(root) / (tex_value + ".png"),
                root / (tex_value + ".png")
            ]

            texture_path = next(
                (p for p in candidates if p.exists()),
                None
            )

            if texture_path is None:
                skipped.append((
                    pf.relative_to(pack).as_posix(),
                    f"Texture not found: {cfg['texture']}"
                ))
                continue

        if not model_path and not texture_path:
            skipped.append((
                pf.relative_to(pack).as_posix(),
                "No usable model= or texture="
            ))
            continue

        rules.append({
            "properties": pf.relative_to(root).as_posix(),
            "source": pf,
            "items": items,
            "name_mode": name_mode,
            "name_pattern": name_pattern,
            "model_file": model_path,
            "model_rel": (
                model_path.relative_to(root).as_posix()
                if model_path else None
            ),
            "texture_path": texture_path,
        })

    return rules, skipped


# ------------------------------------------------------------
# Language and alias CSV
# ------------------------------------------------------------

def normalize_language_code(language: str) -> str:
    """Normalize and validate a Minecraft language code."""
    language = language.strip().lower().replace("-", "_")

    if not re.fullmatch(r"[a-z]{2,3}_[a-z]{2,3}", language):
        raise SystemExit(
            f"Invalid language code: {language!r}. "
            "Use a code such as en_us, de_de, fr_fr or ja_jp."
        )

    return language


def load_translations(
    client_jar: Path | None,
    language: str = "en_us"
) -> dict[str, str]:
    """Load the selected Minecraft language file from the client JAR."""
    language = normalize_language_code(language)

    if client_jar is None:
        print(
            "No client JAR supplied; automatic aliases will use "
            "the CIT properties filenames."
        )
        return {}

    language_path = f"assets/minecraft/lang/{language}.json"

    try:
        with zipfile.ZipFile(client_jar) as jar:
            raw = jar.read(language_path)

        data = json.loads(raw.decode("utf-8"))

        if isinstance(data, dict):
            return {
                str(key): str(value)
                for key, value in data.items()
                if isinstance(value, str)
            }

        print(
            f"Warning: {language_path} does not contain a JSON object; "
            "using filename-based aliases."
        )

    except KeyError:
        print(
            f"Warning: language {language!r} was not found in the client JAR "
            f"({language_path}); using filename-based aliases."
        )

    except Exception as e:
        print(
            f"Warning: could not read {language_path} from client JAR: {e}"
        )

    return {}


def make_default_alias(rule, translations: dict[str, str]) -> str:
    """
    Match the beginning of the properties filename to a Minecraft item ID.

    Example:
      acacia_sign_tavern.properties
      minecraft:acacia_sign
      -> Acacia Sign_tavern
    """

    stem = Path(rule["properties"]).stem
    matches = []

    for item in rule.get("items", []):
        namespace, separator, item_path = item.partition(":")

        if not separator:
            namespace, item_path = "minecraft", namespace

        # The supplied vanilla client JAR only knows Minecraft's own items.
        if namespace != "minecraft":
            continue

        if stem == item_path:
            suffix = ""

        elif stem.startswith(item_path + "_"):
            suffix = stem[len(item_path):]

        else:
            continue

        # Most item-block translations use item.minecraft.*.
        # Some entries may instead be represented by block.minecraft.*.
        translation_item_path = legacy_vanilla_item_path(item_path)
        translation = (
            translations.get(f"item.minecraft.{translation_item_path}")
            or translations.get(f"block.minecraft.{translation_item_path}")
            or translations.get(f"item.minecraft.{item_path}")
            or translations.get(f"block.minecraft.{item_path}")
        )

        if translation:
            matches.append((
                len(item_path),
                translation,
                suffix
            ))

    if not matches:
        return stem

    # Prefer the longest matching item ID if several matchItems are present.
    _, translated_name, suffix = max(
        matches,
        key=lambda entry: entry[0]
    )

    return translated_name + suffix


def write_alias_template(
    out: Path,
    rules,
    translations: dict[str, str],
    language: str = "en_us"
):
    """
    Create/update automatic aliases without overwriting manual edits.

    Automatically generated aliases can change when the selected language
    changes. Manually edited aliases are preserved.
    """

    csv_path = out / "CIT_NAME_ALIASES.csv"
    existing_rows = {}

    if csv_path.exists():
        try:
            with csv_path.open(
                newline="",
                encoding="utf-8-sig"
            ) as f:

                for row in csv.DictReader(f):
                    prop = (
                        row.get("properties_file") or ""
                    ).strip()

                    if prop:
                        existing_rows[prop] = row

        except Exception as e:
            raise SystemExit(f"Could not read {csv_path}: {e}")

    rows = []

    for rule in rules:
        prop = rule["properties"]
        filename_name = Path(prop).stem

        default_name = make_default_alias(
            rule,
            translations
        )

        old = existing_rows.get(prop)

        if old is None:
            alias = default_name

            notes = (
                f"AUTO_ALIAS={alias}; "
                f"language: {language}; "
                f"original mode: {rule['name_mode']}"
            )

        else:
            alias = (
                old.get("exact_anvil_name") or ""
            ).strip()

            notes = (
                old.get("notes") or ""
            ).strip()

            # Upgrade aliases created by older versions, but only when
            # the user has not changed the original filename-derived value.
            legacy_auto = (
                notes.startswith("Default filename-derived name;")
                and alias == filename_name
            )

            # New automatic rows record their generated value in notes.
            # If the CSV alias no longer equals that value, treat it as manual.
            recorded_auto = None

            if notes.startswith("AUTO_ALIAS="):
                recorded_auto = (
                    notes.split(";", 1)[0].split("=", 1)[1]
                )

            still_automatic = (
                legacy_auto
                or (
                    recorded_auto is not None
                    and alias == recorded_auto
                )
            )

            if still_automatic and translations:
                alias = default_name

                notes = (
                    f"AUTO_ALIAS={alias}; "
                    f"language: {language}; "
                    f"original mode: {rule['name_mode']}"
                )

            elif not alias:
                alias = default_name

                notes = (
                    f"AUTO_ALIAS={alias}; "
                    f"language: {language}; "
                    f"original mode: {rule['name_mode']}"
                )

        rows.append([
            prop,
            alias,
            notes
        ])

    with csv_path.open(
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as f:

        writer = csv.writer(f)

        writer.writerow([
            "properties_file",
            "exact_anvil_name",
            "notes"
        ])

        writer.writerows(rows)

    return csv_path


def read_aliases(path: Path, rules):
    known = {
        r["properties"]: r
        for r in rules
    }

    aliases = defaultdict(list)

    if not path.exists():
        return aliases

    with path.open(
        newline="",
        encoding="utf-8-sig"
    ) as f:

        for row in csv.DictReader(f):
            prop = (
                row.get("properties_file") or ""
            ).strip()

            name = (
                row.get("exact_anvil_name") or ""
            ).strip()

            if not prop or not name:
                continue

            if prop not in known:
                continue

            if name not in aliases[prop]:
                aliases[prop].append(name)

    return aliases


# ------------------------------------------------------------
# Vanilla texture compatibility and invalid empty faces
# ------------------------------------------------------------


@lru_cache(maxsize=8)
def client_texture_entries(client_jar_path: str) -> frozenset[str]:
    """Cache the texture-entry index for a target client JAR."""
    try:
        with zipfile.ZipFile(client_jar_path) as jar:
            return frozenset(
                name for name in jar.namelist()
                if name.startswith("assets/")
                and "/textures/" in name
                and name.endswith(".png")
            )
    except (OSError, zipfile.BadZipFile):
        return frozenset()


@lru_cache(maxsize=8)
def client_texture_paths(client_jar_path: str, namespace: str = "minecraft") -> frozenset[str]:
    """Return texture IDs (without namespace or extension) in a client JAR."""
    prefix = f"assets/{namespace}/textures/"
    try:
        with zipfile.ZipFile(client_jar_path) as jar:
            return frozenset(
                name[len(prefix):-4]
                for name in jar.namelist()
                if name.startswith(prefix) and name.endswith(".png")
            )
    except (OSError, zipfile.BadZipFile):
        return frozenset()


def texture_exists_in_client_jar(
    client_jar: Path | None,
    texture_id: str
) -> bool:
    """Check whether a namespaced texture exists in the target client JAR."""
    if client_jar is None:
        return False

    namespace, separator, texture_path = texture_id.partition(":")
    if not separator:
        namespace, texture_path = "minecraft", texture_id

    texture_path = texture_path.removesuffix(".png")
    entry = f"assets/{namespace}/textures/{texture_path}.png"
    return entry in client_texture_entries(str(client_jar))

def resolve_legacy_vanilla_texture(
    texture_id: str,
    client_jar: Path | None
) -> str:
    """Resolve legacy texture paths against the selected target client JAR.

    Supports older paths outside block/ and item/, including painting and
    entity textures. A fuzzy match is used only when the target JAR provides
    exactly one unambiguous suffix/basename candidate.
    """
    if not isinstance(texture_id, str):
        return texture_id

    namespace, separator, path = texture_id.partition(":")
    if not separator:
        namespace, path = "minecraft", texture_id

    if not re.fullmatch(r"[a-z0-9_.-]+", namespace):
        return texture_id
    path = path.removesuffix(".png").lstrip("/")
    if not path or not re.fullmatch(r"[a-z0-9_./-]+", path):
        return texture_id

    normalized = f"{namespace}:{path}"
    if texture_exists_in_client_jar(client_jar, normalized):
        return normalized

    # Older packs (including Hananacraft) refer to the side texture of
    # each wool colour as <colour>_wool_side. Modern vanilla assets use a
    # single <colour>_wool texture instead. Resolve this pattern generically
    # and only accept it when the selected client JAR confirms the target.
    wool_side_match = re.fullmatch(r"block/([a-z]+(?:_[a-z]+)*)_wool_side", path)
    if wool_side_match:
        candidate = f"{namespace}:block/{wool_side_match.group(1)}_wool"
        if texture_exists_in_client_jar(client_jar, candidate):
            return candidate

    aliases = {
        "block/chain": "block/iron_chain",
        "block/cake_top_0": "block/cake_top",
        "block/cake_top_1": "block/cake_top",
        "block/cake_side_0": "block/cake_side",
        "block/cake_side_1": "block/cake_side",
        "block/cake_inner_0": "block/cake_inner",
        "block/cake_inner_1": "block/cake_inner",
        "block/red_wool_side": "block/red_wool",
        "block/green_wool_side": "block/green_wool",
        "block/double_slab/double_slab_birch": "block/birch_planks",
    }
    direct_alias = aliases.get(path)
    if direct_alias:
        candidate = f"{namespace}:{direct_alias}"
        if texture_exists_in_client_jar(client_jar, candidate):
            return candidate

    if client_jar is None or namespace != "minecraft":
        return normalized

    available = client_texture_paths(str(client_jar), namespace)
    suffix_matches = sorted(
        candidate for candidate in available
        if candidate.endswith("/" + path)
    )
    if len(suffix_matches) == 1:
        return f"{namespace}:{suffix_matches[0]}"

    basename = path.rsplit("/", 1)[-1]
    basename_matches = sorted(
        candidate for candidate in available
        if candidate.rsplit("/", 1)[-1] == basename
    )
    if len(basename_matches) == 1:
        return f"{namespace}:{basename_matches[0]}"

    candidate_path = re.sub(r"_[01]$", "", path)
    if candidate_path != path and candidate_path in available:
        return f"{namespace}:{candidate_path}"

    return normalized


def remove_empty_placeholder_faces(model_data: dict) -> int:
    """Remove invalid faces and elements that Minecraft cannot deserialize.

    Vanilla requires every model element to contain a JSON object in `faces`,
    and every face entry must itself be an object. Some older CIT models use
    null face values or placeholder-only faces. Removing the last invalid face
    but leaving its element behind produces Minecraft's
    "Missing faces, expected to find a JsonObject" error. Therefore, elements
    with no remaining valid faces are removed altogether.

    Returns the number of removed face entries plus removed elements.
    """
    removed = 0
    removed_elements = 0
    elements = model_data.get("elements", [])
    if not isinstance(elements, list):
        return removed

    valid_elements = []
    for element in elements:
        if not isinstance(element, dict):
            removed_elements += 1
            continue

        faces = element.get("faces")
        if not isinstance(faces, dict):
            # Missing, null, array, or scalar `faces` cannot be loaded by
            # vanilla's cuboid model deserializer.
            removed_elements += 1
            continue

        for face_name, face_data in list(faces.items()):
            if not isinstance(face_data, dict):
                del faces[face_name]
                removed += 1
                continue

            texture = face_data.get("texture")
            if texture in ("#missing", "null", None, ""):
                del faces[face_name]
                removed += 1

        if not faces:
            removed_elements += 1
            continue

        valid_elements.append(element)

    if removed_elements:
        model_data["elements"] = valid_elements

    return removed + removed_elements


# ------------------------------------------------------------
# Image signature checks and optional image repair
# ------------------------------------------------------------


def copy_image_asset(source: Path, destination: Path, warnings: list[str] | None = None) -> bool:
    """Copy an asset, repairing non-PNG data stored under a .png filename.

    Pillow is deliberately optional. If a .png file is actually a JPEG (or
    another image format), Pillow converts it to a real PNG when available.
    Without Pillow the malformed file is skipped and a clear warning is
    recorded, rather than writing invalid bytes into the resource pack.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    is_png_path = source.suffix.lower() == ".png"
    try:
        with source.open("rb") as handle:
            signature = handle.read(8)
    except OSError as exc:
        if warnings is not None:
            warnings.append(f"Could not read asset {source}: {exc}")
        return False

    if not is_png_path or signature == PNG_SIGNATURE:
        try:
            shutil.copy2(source, destination)
            return True
        except OSError as exc:
            if warnings is not None:
                warnings.append(f"Could not copy asset {source}: {exc}")
            return False

    if not PILLOW_AVAILABLE:
        if warnings is not None:
            warnings.append(
                f"Image needs conversion but Pillow is not installed: {source} "
                f"(install with: pip install Pillow). File was skipped."
            )
        return False

    try:
        with Image.open(source) as image:
            source_format = image.format or "unknown"
            image.load()
            image.save(destination, format="PNG")
        # Verify the output has a genuine PNG signature.
        with destination.open("rb") as handle:
            repaired_signature = handle.read(8)
        if repaired_signature != PNG_SIGNATURE:
            raise OSError("Pillow output did not have a PNG signature")
        if warnings is not None:
            warnings.append(
                f"Repaired image format: {source} ({source_format} -> PNG)"
            )
        return True
    except Exception as exc:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        if warnings is not None:
            warnings.append(f"Could not convert malformed image {source}: {exc}")
        return False


def validate_png_assets(resource_pack: Path, warnings: list[str]) -> int:
    """Check every generated .png file for the required PNG file signature."""
    invalid = 0
    for path in resource_pack.rglob("*.png"):
        try:
            with path.open("rb") as handle:
                signature = handle.read(8)
            if signature != PNG_SIGNATURE:
                invalid += 1
                warnings.append(f"Invalid PNG signature: {path.relative_to(resource_pack)}")
        except OSError as exc:
            invalid += 1
            warnings.append(f"Could not validate PNG {path}: {exc}")
    return invalid


# ------------------------------------------------------------
# Convert CIT model files and relative texture references
# ------------------------------------------------------------

def _safe_resource_path_part(value: str) -> str:
    """Return a legal, deterministic Minecraft resource-path component."""
    value = value.lower()
    value = re.sub(r"[^a-z0-9_.-]+", "_", value)
    value = value.strip("._-")
    return value or "unnamed"


def _repair_model_uvs(data: dict, model_rel: Path) -> list[str]:
    """Normalize invalid face UVs into 0..16 without flattening wrapped UVs.

    Tiny floating-point overshoots near an edge are clamped to that edge.
    Larger excursions are wrapped modulo 16, preserving the intended repeated
    texture span (for example -1.06 becomes 14.94, not 0).
    """
    clamped = 0
    wrapped = 0
    largest_wrap = 0.0
    elements = data.get("elements", [])
    if not isinstance(elements, list):
        return []

    for element in elements:
        if not isinstance(element, dict):
            continue
        faces = element.get("faces")
        if not isinstance(faces, dict):
            continue
        for face in faces.values():
            if not isinstance(face, dict):
                continue
            uv = face.get("uv")
            if not isinstance(uv, list) or len(uv) != 4:
                continue
            fixed = []
            valid = True
            for coordinate in uv:
                if not isinstance(coordinate, (int, float)) or isinstance(coordinate, bool):
                    valid = False
                    break
                value = float(coordinate)
                if not math.isfinite(value):
                    valid = False
                    break
                if value < 0.0 or value > 16.0:
                    if -0.125 <= value < 0.0:
                        value = 0.0
                        clamped += 1
                    elif 16.0 < value <= 16.125:
                        value = 16.0
                        clamped += 1
                    else:
                        original = value
                        value = value % 16.0
                        wrapped += 1
                        largest_wrap = max(largest_wrap, abs(original - value))
                fixed.append(int(value) if value.is_integer() else round(value, 6))
            if valid and fixed != uv:
                face["uv"] = fixed

    if clamped or wrapped:
        return [
            f"UV coordinates normalized in {model_rel}: "
            f"{clamped} edge overshoot(s) clamped, {wrapped} coordinate(s) "
            f"wrapped modulo 16"
        ]
    return []


def convert_model_tree(
    pack: Path,
    rp: Path,
    client_jar: Path | None = None,
    external_packs=None
):
    root = pack / CIT_ROOT

    models_out = rp / "assets" / NAMESPACE / "models" / "cit"
    textures_out = rp / "assets" / NAMESPACE / "textures" / "cit"
    models_out.mkdir(parents=True, exist_ok=True)
    textures_out.mkdir(parents=True, exist_ok=True)

    files = sorted(root.rglob("*.json"))
    warnings = []
    image_warnings = []
    model_map = {}
    model_output_paths = {}
    used_model_destinations = {}

    # Index CIT-local textures and every namespace's normal resource textures.
    cit_texture_by_relative = {}
    cit_texture_by_name = defaultdict(list)
    asset_texture_by_key = {}
    asset_texture_by_name = defaultdict(list)

    for texture in sorted(root.rglob("*.png")):
        relative = texture.relative_to(root).as_posix()
        cit_texture_by_relative[relative] = texture
        cit_texture_by_name[texture.name.lower()].append(texture)

    assets_root = pack / "assets"
    if assets_root.is_dir():
        for namespace_dir in sorted(p for p in assets_root.iterdir() if p.is_dir()):
            namespace = namespace_dir.name
            texture_root = namespace_dir / "textures"
            if not texture_root.is_dir():
                continue
            for texture in sorted(texture_root.rglob("*.png")):
                relative = texture.relative_to(texture_root).as_posix()
                key = (namespace, relative.lower())
                # Prefer the first deterministic exact path if duplicates exist.
                asset_texture_by_key.setdefault(key, texture)
                asset_texture_by_name[(namespace, texture.name.lower())].append(texture)

    # Optional companion resource packs. Search them only after the primary
    # pack, and keep a provenance record for every texture actually used.
    external_texture_by_key = {}
    external_texture_by_name = defaultdict(list)
    external_texture_origins = {}
    for external_root in (external_packs or []):
        external_root = Path(external_root)
        pack_label = external_root.name
        ext_assets = external_root / "assets"
        if not ext_assets.is_dir():
            continue
        for namespace_dir in sorted(x for x in ext_assets.iterdir() if x.is_dir()):
            namespace = namespace_dir.name
            # Index conventional texture roots and OptiFine CIT texture roots.
            texture_roots = [namespace_dir / "textures"]
            for cit_folder in ("optifine/cit", "mcpatcher/cit", "citresewn/cit"):
                texture_roots.append(namespace_dir / cit_folder)
            for texture_root in texture_roots:
                if not texture_root.is_dir():
                    continue
                for texture in sorted(texture_root.rglob("*.png")):
                    relpath = texture.relative_to(texture_root).as_posix().lower()
                    external_texture_by_key.setdefault((namespace, relpath), texture)
                    external_texture_by_name[(namespace, texture.name.lower())].append(texture)
                    external_texture_origins[texture.resolve()] = pack_label

    used_external_textures = {}

    for src in files:
        source_rel = src.relative_to(root)
        source_key = source_rel.as_posix()

        # Minecraft resource locations cannot contain spaces or other
        # characters outside [a-z0-9/._-]. Sanitize each model path segment
        # and keep a source->destination map so parents and item definitions
        # are rewritten to exactly the same destination.
        safe_parts = [
            _safe_resource_path_part(part)
            for part in source_rel.with_suffix("").parts
        ]
        safe_rel = PurePosixPath(*safe_parts)
        safe_key = safe_rel.as_posix()

        # Avoid collisions where two source paths sanitize to the same ID.
        if safe_key in used_model_destinations and used_model_destinations[safe_key] != source_key:
            digest = hashlib.sha1(source_key.encode("utf-8")).hexdigest()[:8]
            safe_rel = safe_rel.with_name(f"{safe_rel.name}_{digest}")
            safe_key = safe_rel.as_posix()

        used_model_destinations[safe_key] = source_key
        model_map[source_key] = f"{NAMESPACE}:cit/{safe_key}"
        model_output_paths[source_key] = safe_rel.with_suffix(".json")

        if safe_key != source_rel.with_suffix("").as_posix():
            warnings.append(
                f"Model path sanitized: {source_key} -> {safe_key}.json"
            )

    # Cache external texture copies so repeated references share one output.
    external_texture_cache = {}

    def copy_external_texture(source_texture: Path, namespace: str) -> str:
        cache_key = str(source_texture.resolve())
        if cache_key in external_texture_cache:
            return external_texture_cache[cache_key]

        try:
            source_rel = source_texture.relative_to(pack).as_posix()
        except ValueError:
            source_rel = source_texture.name

        # Keep directory structure, sanitize every component, and append a
        # short source-path digest to avoid collisions after sanitization.
        source_parts = list(PurePosixPath(source_rel).parts)
        if "textures" in source_parts:
            source_parts = source_parts[source_parts.index("textures") + 1:]
        if source_parts and source_parts[-1].lower().endswith(".png"):
            source_parts[-1] = source_parts[-1][:-4]
        safe_parts = [_safe_resource_path_part(part) for part in source_parts]
        digest = hashlib.sha1(source_rel.encode("utf-8")).hexdigest()[:8]
        if not safe_parts:
            safe_parts = ["texture"]
        safe_parts[-1] = f"{safe_parts[-1]}_{digest}"
        dest_rel = PurePosixPath("_external", _safe_resource_path_part(namespace), *safe_parts).with_suffix(".png")
        dest = textures_out / Path(dest_rel.as_posix())
        dest.parent.mkdir(parents=True, exist_ok=True)
        copy_image_asset(source_texture, dest, image_warnings)
        mcmeta = Path(str(source_texture) + ".mcmeta")
        if mcmeta.is_file():
            shutil.copy2(mcmeta, Path(str(dest) + ".mcmeta"))
        texture_id = f"{NAMESPACE}:cit/{dest_rel.with_suffix('').as_posix()}"
        external_texture_cache[cache_key] = texture_id
        return texture_id

    # Textures such as paintings and chest entity skins belong to dedicated
    # vanilla atlases (paintings/chests), not the blocks atlas used by ordinary
    # CIT item models. Copy those vanilla assets into this pack's CIT texture
    # directory so the generated model can safely sample them from blocks atlas.
    client_atlas_texture_cache = {}

    def copy_client_texture_for_blocks_atlas(texture_id: str) -> str:
        if client_jar is None or not isinstance(texture_id, str):
            return texture_id

        texture_namespace, sep, texture_path = texture_id.partition(":")
        if not sep:
            texture_namespace, texture_path = "minecraft", texture_namespace
        texture_path = texture_path.removesuffix(".png").lstrip("/")

        # These paths are already included by the vanilla blocks atlas.
        if (
            texture_namespace == "minecraft"
            and (
                texture_path.startswith(("block/", "item/", "entity/conduit/"))
                or texture_path in {
                    "entity/bell/bell_body",
                    "entity/enchantment/enchanting_table_book",
                }
            )
        ):
            return texture_id

        cache_key = f"{texture_namespace}:{texture_path}"
        if cache_key in client_atlas_texture_cache:
            return client_atlas_texture_cache[cache_key]

        source_entry = (
            f"assets/{texture_namespace}/textures/{texture_path}.png"
        )
        try:
            with zipfile.ZipFile(client_jar) as jar:
                texture_bytes = jar.read(source_entry)
                mcmeta_bytes = None
                try:
                    mcmeta_bytes = jar.read(source_entry + ".mcmeta")
                except KeyError:
                    pass
        except (KeyError, OSError, zipfile.BadZipFile):
            return texture_id

        safe_parts = [
            _safe_resource_path_part(part)
            for part in PurePosixPath(texture_path).parts
        ]
        digest = hashlib.sha1(cache_key.encode("utf-8")).hexdigest()[:8]
        safe_parts[-1] = f"{safe_parts[-1]}_{digest}"
        dest_rel = PurePosixPath(
            "_vanilla_atlas",
            _safe_resource_path_part(texture_namespace),
            *safe_parts
        )
        dest = textures_out / Path(dest_rel.as_posix() + ".png")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(texture_bytes)
        if mcmeta_bytes is not None:
            Path(str(dest) + ".mcmeta").write_bytes(mcmeta_bytes)

        converted_id = (
            f"{NAMESPACE}:cit/{dest_rel.as_posix()}"
        )
        client_atlas_texture_cache[cache_key] = converted_id
        return converted_id

    def find_external_texture(texture_value: str):
        raw = texture_value.replace("\\", "/")
        namespace = "minecraft"
        path_value = raw
        if ":" in raw:
            namespace, path_value = raw.split(":", 1)
        path_value = path_value.removeprefix("./").lstrip("/")
        if path_value.lower().endswith(".png"):
            path_value = path_value[:-4]
        # Exact namespace/path lookup first. This supports references such as
        # minecraft:optifine/cit/oak_sapling_4 from companion CIT packs.
        found = external_texture_by_key.get((namespace, (path_value + ".png").lower()))
        if found is None and path_value.startswith("optifine/cit/"):
            found = external_texture_by_key.get((namespace, path_value[len("optifine/cit/"):].lower() + ".png"))
        if found is None and path_value.startswith("mcpatcher/cit/"):
            found = external_texture_by_key.get((namespace, path_value[len("mcpatcher/cit/"):].lower() + ".png"))
        if found is None:
            matches = external_texture_by_name.get((namespace, Path(path_value).name.lower() + ("" if path_value.lower().endswith(".png") else ".png")), [])
            # A basename fallback is safe only when unique across supplied packs.
            unique = {x.resolve(): x for x in matches}
            if len(unique) == 1:
                found = next(iter(unique.values()))
        if found is not None:
            used_external_textures[found.resolve()] = external_texture_origins.get(found.resolve(), "external pack")
        return found, namespace

    def find_source_texture(texture_value: str, model_rel: Path):
        """Resolve CIT-relative or assets/<namespace>/textures references."""
        raw = texture_value.replace("\\", "/")
        namespace = "minecraft"
        path_value = raw
        if ":" in raw:
            namespace, path_value = raw.split(":", 1)

        if path_value.startswith("./"):
            path_value = path_value[2:]
        if path_value.lower().endswith(".png"):
            path_value = path_value[:-4]
        path_value = path_value.lstrip("/")
        png_path = path_value + ".png"

        # First resolve explicit namespace texture IDs, including malformed
        # IDs with spaces which vanilla cannot parse.
        if (namespace, png_path.lower()) in asset_texture_by_key:
            return asset_texture_by_key[(namespace, png_path.lower())], namespace

        # OptiFine model texture paths like block/foo are relative to the
        # namespace's textures directory, not to the CIT model directory.
        if path_value.startswith(("block/", "item/", "entity/", "environment/", "gui/", "particle/")):
            found = asset_texture_by_key.get((namespace, png_path.lower()))
            if found is not None:
                return found, namespace

        # CIT pack-local texture lookup (model-relative, then CIT root).
        for candidate in ((model_rel.parent / png_path).as_posix(), png_path):
            found = cit_texture_by_relative.get(candidate)
            if found is not None:
                return found, NAMESPACE

        # If the namespace is explicit and the filename exists uniquely in
        # that namespace, use it; this also handles unusual folder naming.
        named = asset_texture_by_name.get((namespace, Path(png_path).name.lower()), [])
        if len(named) == 1:
            return named[0], namespace

        # Last fallback: unique basename in CIT tree.
        named_cit = cit_texture_by_name.get(Path(png_path).name.lower(), [])
        if len(named_cit) == 1:
            return named_cit[0], NAMESPACE

        # For a relative non-standard path, search all namespace texture roots
        # by exact relative path, then by unique basename.
        if ":" not in raw:
            exact = [
                path for (ns, relpath), path in asset_texture_by_key.items()
                if relpath == png_path.lower()
            ]
            if len(exact) == 1:
                return exact[0], exact[0].parents[2].name
            all_named = [
                path for (ns, filename), paths in asset_texture_by_name.items()
                if filename == Path(png_path).name.lower()
                for path in paths
            ]
            if len(all_named) == 1:
                return all_named[0], all_named[0].parents[2].name

        external_found, external_namespace = find_external_texture(texture_value)
        if external_found is not None:
            return external_found, external_namespace

        return None, namespace

    for src in files:
        rel = src.relative_to(root)
        data = read_json(src)
        if not isinstance(data, dict):
            warnings.append(f"Invalid model JSON: {rel}")
            continue

        parent = data.get("parent")
        if isinstance(parent, str):
            parent_path = None

            # OptiFine CIT packs sometimes use a bare sibling model name
            # (for example "breadbasket1") instead of a namespaced model ID.
            # Vanilla interprets that as minecraft:<name>, not as a sibling
            # of the current CIT model. Resolve it against this CIT folder.
            if parent.startswith("./") or parent.startswith("../"):
                parent_path = (rel.parent / (parent + ".json")).as_posix()
                parent_path = str(PurePosixPath(parent_path))
            elif (
                ":" not in parent
                and "/" not in parent
                and re.fullmatch(r"[a-zA-Z0-9_.-]+", parent)
            ):
                parent_path = (rel.parent / (parent + ".json")).as_posix()

            if parent_path in model_map:
                # A model that names itself as its parent is an invalid
                # circular reference. Its own elements/textures are complete,
                # so simply remove the parent instead of leaving a bad link.
                if parent_path == rel.as_posix():
                    data.pop("parent", None)
                else:
                    data["parent"] = model_map[parent_path]
            elif parent_path is not None and (
                parent.startswith("./") or parent.startswith("../")
            ):
                # A missing relative CIT parent must not remain as minecraft:./...
                data.pop("parent", None)
                warnings.append(
                    f"Missing relative parent removed in {rel}: {parent}"
                )

        textures = data.get("textures", {})
        if isinstance(textures, dict):
            for key, value in list(textures.items()):
                if not isinstance(value, str) or value.startswith("#"):
                    continue

                original_value = value
                # Leave valid namespaced vanilla or already-converted IDs alone.
                if ":" in value:
                    namespace, texture_path = value.split(":", 1)
                    valid_resource = (
                        re.fullmatch(r"[a-z0-9_.-]+", namespace) is not None
                        and re.fullmatch(r"[a-z0-9_./-]+", texture_path) is not None
                    )
                    if valid_resource:
                        # Companion packs may intentionally supply a texture
                        # under a vanilla-looking namespace/path (common with
                        # cross-pack CIT dependencies). Prefer a supplied exact
                        # match before treating it as a vanilla client asset.
                        companion_texture, companion_namespace = find_external_texture(value)
                        if companion_texture is not None:
                            data["textures"][key] = copy_external_texture(
                                companion_texture, companion_namespace
                            )
                            continue
                        # Otherwise resolve known legacy vanilla aliases.
                        data["textures"][key] = resolve_legacy_vanilla_texture(
                            value,
                            client_jar
                        )
                        continue

                source_texture, source_namespace = find_source_texture(value, rel)
                if source_texture is not None:
                    # Textures inside the CIT tree retain their relative names
                    # when legal; external assets always receive safe IDs.
                    if source_texture.is_relative_to(root):
                        dest_rel = PurePosixPath(source_texture.relative_to(root).as_posix())
                        if dest_rel.parts and dest_rel.parts[0] == "cit":
                            dest_rel = PurePosixPath(*dest_rel.parts[1:])
                        # CIT texture paths also need legal resource IDs.
                        if any(re.fullmatch(r"[a-z0-9_.-]+", part) is None for part in dest_rel.parts):
                            texture_id = copy_external_texture(source_texture, NAMESPACE)
                        else:
                            dest = textures_out / Path(dest_rel.as_posix())
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            copy_image_asset(source_texture, dest, image_warnings)
                            mcmeta = Path(str(source_texture) + ".mcmeta")
                            if mcmeta.is_file():
                                shutil.copy2(mcmeta, Path(str(dest) + ".mcmeta"))
                            texture_id = f"{NAMESPACE}:cit/{dest_rel.with_suffix('').as_posix()}"
                    else:
                        texture_id = copy_external_texture(source_texture, source_namespace)
                    data["textures"][key] = texture_id
                else:
                    # Vanilla references without a local source stay vanilla,
                    # but malformed paths cannot be represented as resource IDs.
                    if ":" not in value and re.fullmatch(r"[a-z0-9_./-]+", value):
                        data["textures"][key] = resolve_legacy_vanilla_texture(
                            "minecraft:" + value,
                            client_jar
                        )
                    elif ":" in value and re.fullmatch(r"[a-z0-9_.-]+:[a-z0-9_./-]+", value):
                        if value.startswith("minecraft:"):
                            data["textures"][key] = resolve_legacy_vanilla_texture(
                                value, client_jar
                            )
                        continue
                    else:
                        warnings.append(f"Missing or invalid local texture in {rel}: {original_value}")

        # Repair malformed or unavailable particle texture references.
        # CIT packs commonly contain legacy typos such as "block/block/foo",
        # bare names such as "white_wool", or particle names for a texture
        # variant that was never included (for example *_up when only *_top
        # and *_side exist). The particle texture is only the model's fallback
        # sprite, so when its explicit reference is invalid, point it at the
        # first real texture already used by the model.
        textures = data.get("textures", {})
        if isinstance(textures, dict):
            particle_value = textures.get("particle")
            if isinstance(particle_value, str) and not particle_value.startswith("#"):
                raw_particle = particle_value.replace("\\\\", "/")
                particle_namespace = "minecraft"
                particle_path = raw_particle
                if ":" in raw_particle:
                    particle_namespace, particle_path = raw_particle.split(":", 1)

                particle_missing = False

                # A duplicated directory component is never a valid intended
                # Minecraft block texture path.
                if particle_path.startswith("block/block/"):
                    collapsed = "block/" + particle_path[len("block/block/"):]
                    collapsed_id = f"{particle_namespace}:{collapsed}"
                    if texture_exists_in_client_jar(client_jar, collapsed_id):
                        textures["particle"] = collapsed_id
                    else:
                        particle_missing = True

                # Old CIT models sometimes omit the conventional block/
                # prefix for a particle texture. Prefer the actual vanilla
                # block texture when the selected client JAR confirms it.
                elif ":" not in raw_particle and "/" not in particle_path:
                    inferred_id = f"minecraft:block/{particle_path}"
                    if texture_exists_in_client_jar(client_jar, inferred_id):
                        textures["particle"] = inferred_id
                    else:
                        particle_missing = True

                # A custom Hananacraft-style particle reference may name a
                # texture that is not present in the pack. Check the source
                # assets before falling back to the model's primary texture.
                elif (
                    particle_path.startswith(("block/hc_", "blocks/hc_"))
                    and find_source_texture(particle_value, rel)[0] is None
                ):
                    particle_missing = True

                # When a client JAR is supplied, validate all remaining
                # explicit vanilla particle IDs against that exact version.
                elif (
                    particle_namespace == "minecraft"
                    and ":" in raw_particle
                    and client_jar is not None
                    and not texture_exists_in_client_jar(client_jar, particle_value)
                ):
                    particle_missing = True

                if particle_missing:
                    fallback_key = next(
                        (
                            key for key in ("0", "layer0", "1")
                            if key in textures
                            and isinstance(textures.get(key), str)
                            and textures[key] != particle_value
                        ),
                        None
                    )
                    if fallback_key is None:
                        fallback_key = next(
                            (
                                key for key, value in textures.items()
                                if key != "particle"
                                and isinstance(value, str)
                                and not value.startswith("#missing")
                            ),
                            None
                        )
                    if fallback_key is not None:
                        # The generic texture resolver may already have
                        # recorded this exact particle value as missing. It is
                        # intentionally repaired here, so do not leave a
                        # misleading warning in the final build report.
                        missing_message = (
                            f"Missing or invalid local texture in {rel}: "
                            f"{particle_value}"
                        )
                        if missing_message in warnings:
                            warnings.remove(missing_message)

                        textures["particle"] = f"#{fallback_key}"
                        warnings.append(
                            f"Particle texture repaired in {rel}: "
                            f"{particle_value} -> #{fallback_key}"
                        )

        # Minecraft's model baker can fail when UVs sample outside the 16x16
        # texture. Normalize only UV coordinates; preserve all element geometry.
        warnings.extend(_repair_model_uvs(data, rel))

        invalid_face_cleanup = remove_empty_placeholder_faces(data)
        if invalid_face_cleanup:
            warnings.append(
                f"Invalid model faces/elements removed in {rel}: "
                f"{invalid_face_cleanup} invalid face/element record(s)"
            )

        textures = data.get("textures", {})
        if isinstance(textures, dict) and "particle" not in textures:
            preferred_keys = ["layer0", "0", "1"]
            candidate_keys = preferred_keys + [
                key for key in textures if key not in preferred_keys and key != "particle"
            ]
            for texture_key in candidate_keys:
                texture_value = textures.get(texture_key)
                seen_keys = set()
                while isinstance(texture_value, str) and texture_value.startswith("#"):
                    alias_key = texture_value[1:]
                    if alias_key in seen_keys or alias_key not in textures:
                        texture_value = None
                        break
                    seen_keys.add(alias_key)
                    texture_value = textures[alias_key]
                if isinstance(texture_value, str) and texture_value:
                    textures["particle"] = texture_value
                    break

        # Move vanilla textures from dedicated atlases (for example
        # painting and chest textures) into this pack's blocks-atlas namespace.
        # Ordinary item-model geometry cannot directly sample those separate
        # vanilla atlases, even though the PNGs exist in the client JAR.
        textures = data.get("textures", {})
        if isinstance(textures, dict):
            for texture_key, texture_value in list(textures.items()):
                if not isinstance(texture_value, str) or texture_value.startswith("#"):
                    continue
                if ":" not in texture_value:
                    texture_value = "minecraft:" + texture_value
                texture_namespace, _, texture_path = texture_value.partition(":")
                if texture_namespace == "minecraft":
                    converted_texture = copy_client_texture_for_blocks_atlas(
                        texture_value
                    )
                    textures[texture_key] = converted_texture

        source_key = rel.as_posix()
        output_rel = model_output_paths.get(
            source_key,
            PurePosixPath(*[
                _safe_resource_path_part(part)
                for part in rel.with_suffix("").parts
            ]).with_suffix(".json")
        )
        write_json(models_out / Path(output_rel.as_posix()), data)

    warnings.extend(image_warnings)
    if used_external_textures:
        warnings.extend(
            f"External texture used: {texture.name} | supplied by {origin}"
            for texture, origin in sorted(
                ((Path(k), v) for k, v in used_external_textures.items()),
                key=lambda item: (item[1].lower(), item[0].name.lower())
            )
        )

    return model_map, warnings


# ------------------------------------------------------------
# Vanilla item ID compatibility
# ------------------------------------------------------------

# Legacy CIT packs may target item IDs that were renamed in newer releases.
# Keep this table small and evidence-based; candidates are only used when the
# selected client JAR actually contains the replacement item definition.
LEGACY_VANILLA_ITEM_IDS = {
    "grass": "short_grass",
}


def legacy_vanilla_item_path(item_path: str) -> str:
    return LEGACY_VANILLA_ITEM_IDS.get(item_path, item_path)


def resolve_legacy_vanilla_item(
    item_id: str,
    client_jar: Path | None
) -> str:
    if not isinstance(item_id, str) or ":" not in item_id:
        return item_id
    namespace, item_path = item_id.split(":", 1)
    if namespace != "minecraft" or client_jar is None:
        return item_id

    candidate_path = legacy_vanilla_item_path(item_path)
    if candidate_path == item_path:
        return item_id

    candidate_entry = f"assets/minecraft/items/{candidate_path}.json"
    try:
        with zipfile.ZipFile(client_jar) as jar:
            if candidate_entry in jar.namelist():
                return f"minecraft:{candidate_path}"
    except (OSError, zipfile.BadZipFile):
        pass
    return item_id


# ------------------------------------------------------------
# Vanilla item definition fallback
# ------------------------------------------------------------

def get_base_item_definition(
    pack: Path,
    client_jar: Path | None,
    namespace: str,
    item_path: str
):
    """
    Priority:
      1. Item definition supplied by the source resource pack.
      2. Vanilla item definition from the supplied client JAR.
      3. Simple minecraft:item/<path> fallback.
    """

    source_definition = (
        pack
        / "assets"
        / namespace
        / "items"
        / f"{item_path}.json"
    )

    if source_definition.exists():
        data = read_json(source_definition)

        if isinstance(data, dict):
            return data

    if client_jar and namespace == "minecraft":
        resolved_item_path = legacy_vanilla_item_path(item_path)
        internal = (
            f"assets/minecraft/items/{resolved_item_path}.json"
        )

        try:
            with zipfile.ZipFile(client_jar) as jar:
                raw = jar.read(internal)

            data = json.loads(raw.decode("utf-8"))

            if isinstance(data, dict):
                return data

        except KeyError:
            pass

        except Exception as e:
            print(
                f"Warning: could not read vanilla definition "
                f"{internal}: {e}"
            )

    fallback_item_path = item_path
    if namespace == "minecraft" and client_jar is not None:
        resolved_id = resolve_legacy_vanilla_item(
            f"minecraft:{item_path}", client_jar
        )
        fallback_item_path = resolved_id.split(":", 1)[1]

    return {
        "model": {
            "type": "minecraft:model",
            "model": f"{namespace}:item/{fallback_item_path}"
        }
    }


# ------------------------------------------------------------
# Copy normal resource-pack assets
# ------------------------------------------------------------

def _ignore_pack_asset_entries(directory, names):
    """Skip junk, invalid resource path segments, and source CIT rule trees."""
    ignored = set()
    current = Path(directory)
    parent_name = current.name.lower()

    for name in names:
        lowered = name.lower()

        # Finder metadata is never part of a resource pack.
        if name in (".DS_Store", "__MACOSX") or name.startswith("._"):
            ignored.add(name)
            continue

        # OptiFine/CIT Resewn/MCPatcher rule folders are inputs to the
        # converter, not assets that belong in the vanilla output. The
        # converted models and any textures they need are copied separately
        # into the generated namespace by convert_model_tree().
        if current.is_dir() and parent_name in {
            "optifine", "mcpatcher", "citresewn"
        } and lowered == "cit":
            ignored.add(name)
            continue

        # Minecraft resource-location path segments must be lowercase and
        # use only this character set. Keep the existing safety behaviour.
        if re.fullmatch(r"[a-z0-9_.-]+", name) is None:
            ignored.add(name)

    return ignored


def _remove_empty_directories(root: Path):
    """Remove empty directories left after source-only folders are excluded."""
    if not root.is_dir():
        return
    for directory in sorted(
        (p for p in root.rglob("*") if p.is_dir()),
        key=lambda p: len(p.parts),
        reverse=True
    ):
        try:
            directory.rmdir()
        except OSError:
            pass


def copy_pack_assets(pack: Path, rp: Path):
    """Copy reusable pack assets, excluding source CIT rules and junk."""
    image_warnings = []

    def copy_function(source, destination):
        copy_image_asset(Path(source), Path(destination), image_warnings)
        return destination

    for child in pack.iterdir():
        if child.name == "pack.mcmeta":
            continue

        if child.name == "assets":
            shutil.copytree(
                child,
                rp / "assets",
                dirs_exist_ok=True,
                ignore=_ignore_pack_asset_entries,
                copy_function=copy_function
            )

        elif child.is_file():
            copy_image_asset(child, rp / child.name, image_warnings)

        elif child.is_dir() and child.name.lower() not in (
            "optifine",
            "mcpatcher",
            "citresewn",
            "__macosx"
        ):
            shutil.copytree(
                child,
                rp / child.name,
                dirs_exist_ok=True,
                ignore=_ignore_pack_asset_entries,
                copy_function=copy_function
            )

    # Do not leave empty optifine/mcpatcher/citresewn directory shells in the
    # generated pack after their CIT rule folders have been removed.
    _remove_empty_directories(rp / "assets")
    return image_warnings


def make_pack_meta():
    return {
        "pack": {
            "description": (
                "CIT converted for Minecraft Java 26.3"
            ),
            "min_format": RESOURCE_FORMAT,
            "max_format": RESOURCE_FORMAT
        }
    }


# ------------------------------------------------------------
# Build resource pack
# ------------------------------------------------------------

def build_resource_pack(
    pack: Path,
    out: Path,
    rules,
    aliases,
    client_jar: Path | None,
    output_name: str,
    discovery_skipped=None,
    external_packs=None
):
    rp = out / f"{output_name}_Vanilla_26.3_RP"

    if rp.exists():
        shutil.rmtree(rp)

    rp.mkdir(parents=True)

    asset_warnings = copy_pack_assets(pack, rp)
    texture_copy_warnings = []

    write_json(
        rp / "pack.mcmeta",
        make_pack_meta()
    )

    model_map, model_messages = convert_model_tree(
        pack,
        rp,
        client_jar,
        external_packs
    )
    model_adjustments = [
        message for message in model_messages
        if message.startswith("UV coordinates normalized in ")
        or message.startswith("Particle texture repaired in ")
        or message.startswith("Model path sanitized: ")
        or message.startswith("External texture used: ")
    ]
    image_repairs = [
        message for message in model_messages + asset_warnings
        if message.startswith("Repaired image format:")
    ]
    model_warnings = [
        message for message in model_messages
        if message not in model_adjustments
        and not message.startswith("Repaired image format:")
    ]
    model_warnings.extend(
        message for message in asset_warnings
        if not message.startswith("Repaired image format:")
    )

    active_rules = [
        r for r in rules
        if aliases.get(r["properties"])
    ]

    if not active_rules:
        raise SystemExit(
            "No active rules found. Check CIT_NAME_ALIASES.csv."
        )

    # Create a unique model for each active CIT rule.
    for index, rule in enumerate(active_rules, 1):
        rule["index"] = index

        if rule["model_rel"]:
            source_model_key = Path(rule["model_rel"]).as_posix()
            rule["model_ref"] = model_map.get(
                source_model_key,
                f"{NAMESPACE}:cit/{PurePosixPath(source_model_key).with_suffix('').as_posix()}"
            )

        else:
            source_texture = rule["texture_path"]

            texture_name = f"texture_only_{index}.png"

            dest_texture = (
                rp
                / "assets"
                / NAMESPACE
                / "textures"
                / "cit"
                / texture_name
            )

            dest_texture.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            copy_image_asset(
                source_texture,
                dest_texture,
                texture_copy_warnings
            )

            generated_model = (
                rp
                / "assets"
                / NAMESPACE
                / "models"
                / "cit"
                / f"texture_only_{index}.json"
            )

            write_json(
                generated_model,
                {
                    "parent": "minecraft:item/generated",
                    "textures": {
                        "layer0": (
                            f"{NAMESPACE}:cit/"
                            f"texture_only_{index}"
                        )
                    }
                }
            )

            rule["model_ref"] = (
                f"{NAMESPACE}:cit/texture_only_{index}"
            )

    image_repairs.extend(
        message for message in texture_copy_warnings
        if message.startswith("Repaired image format:")
    )
    model_warnings.extend(
        message for message in texture_copy_warnings
        if not message.startswith("Repaired image format:")
    )

    # Collect rules by base item.
    by_item = defaultdict(list)

    for rule in active_rules:
        for original_item in rule["items"]:
            if not re.fullmatch(
                r"[a-z0-9_.-]+:[a-z0-9_./-]+",
                original_item
            ):
                continue

            item = resolve_legacy_vanilla_item(
                original_item, client_jar
            )
            by_item[item].append(rule)

    # Special item branches are cloned with isolated texture IDs. This keeps
    # vanilla block sprites in the blocks atlas and avoids duplicate sprites.
    items_atlas_texture_ids = set()
    special_model_refs = {}
    model_clone_cache = {}

    for item, item_rules in by_item.items():
        namespace, item_path = item.split(":", 1)
        base_definition = get_base_item_definition(
            pack, client_jar, namespace, item_path
        )

        if contains_special_item_model(base_definition):
            for rule in item_rules:
                special_model_refs[(item, id(rule))] = clone_special_item_model_tree(
                    rp,
                    client_jar,
                    rule["model_ref"],
                    item_path,
                    items_atlas_texture_ids,
                    model_clone_cache
                )

    add_cit_textures_to_atlases(rp, items_atlas_texture_ids)

    conflicts = []

    for item, item_rules in by_item.items():
        namespace, item_path = item.split(":", 1)

        item_definition_path = (
            rp
            / "assets"
            / namespace
            / "items"
            / f"{item_path}.json"
        )

        item_definition_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        base_definition = get_base_item_definition(
            pack,
            client_jar,
            namespace,
            item_path
        )

        # Preserve other root-level item-definition settings.
        output_definition = dict(base_definition)

        fallback = base_definition.get("model")

        if not isinstance(fallback, dict):
            fallback = {
                "type": "minecraft:model",
                "model": f"{namespace}:item/{item_path}"
            }

        cases = []
        used_names = {}

        for rule in item_rules:
            for exact_name in aliases[rule["properties"]]:
                if exact_name in used_names:
                    conflicts.append(
                        f"{item}: duplicate name '{exact_name}' "
                        f"from {rule['properties']} and "
                        f"{used_names[exact_name]}"
                    )
                    continue

                used_names[exact_name] = rule["properties"]

                cases.append({
                    "when": exact_name,
                    "model": {
                        "type": "minecraft:model",
                        "model": special_model_refs.get(
                            (item, id(rule)), rule["model_ref"]
                        )
                    }
                })

        output_definition["model"] = {
            "type": "minecraft:select",
            "property": "minecraft:component",
            "component": "minecraft:custom_name",
            "cases": cases,
            "fallback": fallback
        }

        write_json(
            item_definition_path,
            output_definition
        )

    # Create ZIP with pack files at ZIP root.
    # Final safety check: no malformed .png files should enter the archive.
    validate_png_assets(rp, model_warnings)

    zip_path = out / f"{output_name}_Vanilla_26.3_RP.zip"

    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(
        zip_path,
        "w",
        zipfile.ZIP_DEFLATED
    ) as z:

        for file in rp.rglob("*"):
            if not file.is_file():
                continue

            # Ignore macOS and AppleDouble metadata.
            if file.name == ".DS_Store":
                continue

            if file.name.startswith("._"):
                continue

            if "__MACOSX" in file.parts:
                continue

            z.write(
                file,
                file.relative_to(rp).as_posix()
            )

    # Build report.
    skipped = discovery_skipped or []
    report = [
        "CIT -> VANILLA JAVA 26.3",
        f"Generated namespace: {NAMESPACE}",
        "",
        f"CIT property files scanned: {len(rules) + len(skipped)}",
        f"CIT item rules found: {len(rules)}",
        f"Rules built: {len(active_rules)}",
        f"Rules skipped: {len(skipped) + len(rules) - len(active_rules)}",
        f"  Skipped during discovery: {len(skipped)}",
        f"  Skipped after discovery: {len(rules) - len(active_rules)}",
        f"Base items converted: {len(by_item)}",
        f"Model warnings: {len(model_warnings)}",
        f"Model adjustments: {len(model_adjustments)}",
        f"Name conflicts: {len(conflicts)}",
        f"Pillow available: {'Yes' if PILLOW_AVAILABLE else 'No (optional)'}",
        f"Images repaired: {len(image_repairs)}",
        f"External textures imported: {sum(1 for x in model_adjustments if x.startswith('External texture used: '))}",
        "",
        "EXTERNAL TEXTURES IMPORTED:"
    ]

    report.extend(
        image_repairs if image_repairs else ["None"]
    )

    report.extend(
        [x for x in model_adjustments if x.startswith("External texture used: ")]
        or ["None"]
    )

    report.extend([
        "",
        "SKIPPED RULES:"
    ])
    report.extend(
        [f"{path} | {reason}" for path, reason in skipped]
        if skipped else ["None"]
    )

    report.extend([
        "",
        "MODEL ADJUSTMENTS:"
    ])

    report.extend(
        model_adjustments if model_adjustments else ["None"]
    )

    report.extend([
        "",
        "MODEL WARNINGS:"
    ])

    report.extend(
        model_warnings if model_warnings else ["None"]
    )

    report.extend([
        "",
        "NAME CONFLICTS:"
    ])

    report.extend(
        conflicts if conflicts else ["None"]
    )

    (out / "BUILD_REPORT.txt").write_text(
        "\n".join(report) + "\n",
        encoding="utf-8"
    )

    return rp, zip_path, active_rules, model_warnings, conflicts


# ------------------------------------------------------------
# Main
# ------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description=(
            "Convert OptiFine CIT into a vanilla Java 26.3 "
            "resource pack. No datapack required."
        )
    )

    parser.add_argument(
        "input",
        type=Path,
        help="Input CIT ZIP or extracted resource-pack folder"
    )

    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True
    )

    parser.add_argument(
        "--client-jar",
        type=Path,
        default=None,
        help="Optional Minecraft Java 26.3 client.jar"
    )

    parser.add_argument(
        "--external-pack",
        type=Path,
        action="append",
        default=[],
        help=(
            "Optional companion resource pack ZIP or folder. Can be used "
            "multiple times; searched after the primary pack."
        )
    )

    parser.add_argument(
        "--language",
        type=str,
        default="en_us",
        help=(
            "Language for automatic aliases (default: en_us). "
            "Examples: en_us, de_de, fr_fr, ja_jp, pt_br"
        )
    )

    parser.add_argument(
        "--inspect-only",
        action="store_true",
        help="Only inspect the CIT and create the alias CSV"
    )

    parser.add_argument(
        "--namespace",
        type=str,
        default="cit_to_vanilla",
        help=(
            "Generated resource namespace for this pack "
            "(default: cit_to_vanilla). "
            "Use a different namespace for every converted pack."
        )
    )

    args = parser.parse_args()

    global NAMESPACE
    NAMESPACE = normalize_namespace(args.namespace)

    print(f"Generated namespace: {NAMESPACE}")

    print(f"Pillow image repair: {'available' if PILLOW_AVAILABLE else 'not installed (optional)'}")

    source = args.input.resolve()
    out = args.output.resolve()

    # Derive the generated pack name from the input ZIP or folder.
    source_name = source.stem if source.is_file() else source.name

    source_name = re.sub(
        r'[<>:"/\\|?*\x00-\x1f]',
        "_",
        source_name
    )

    source_name = source_name.strip().rstrip(".") or "Converted_Pack"

    if not source.exists():
        raise SystemExit(
            f"Input does not exist: {source}"
        )

    if args.client_jar:
        args.client_jar = args.client_jar.resolve()

        if not args.client_jar.is_file():
            raise SystemExit(
                f"Client JAR not found: {args.client_jar}"
            )

    out.mkdir(parents=True, exist_ok=True)

    work = out / "_work"

    if work.exists():
        shutil.rmtree(work)

    work.mkdir(parents=True)

    pack = read_source(source, work)

    external_pack_roots = []
    for index, external_source in enumerate(args.external_pack, 1):
        external_source = external_source.resolve()
        if not external_source.exists():
            raise SystemExit(f"External resource pack not found: {external_source}")
        external_work = work / f"external_{index}"
        external_work.mkdir(parents=True, exist_ok=True)
        external_pack_roots.append(read_source(external_source, external_work))

    rules, skipped = discover(pack)

    print(f"Found {len(rules)} CIT item rules.")
    print(f"Skipped {len(skipped)} rules.")

    language = normalize_language_code(args.language)

    translations = load_translations(
        args.client_jar,
        language
    )

    alias_csv = write_alias_template(
        out,
        rules,
        translations,
        language
    )

    print(f"Alias file: {alias_csv}")
    print(f"Alias language: {language}")

    if args.inspect_only:
        report = [
            "CIT INSPECTION REPORT",
            "",
            f"Rules found: {len(rules)}",
            f"Rules skipped: {len(skipped)}",
            "",
            "DISCOVERED RULES:"
        ]

        for rule in rules:
            report.append(
                f"{rule['properties']} | "
                f"{rule['name_mode']}:{rule['name_pattern']} | "
                f"{', '.join(rule['items'])}"
            )

        report.extend([
            "",
            "SKIPPED RULES:"
        ])

        report.extend(
            [
                f"{path} | {reason}"
                for path, reason in skipped
            ] if skipped else ["None"]
        )

        (out / "INSPECTION_REPORT.txt").write_text(
            "\n".join(report) + "\n",
            encoding="utf-8"
        )

        shutil.rmtree(work, ignore_errors=True)

        print("Inspection complete.")
        return

    aliases = read_aliases(alias_csv, rules)

    rp, zip_path, active_rules, warnings, conflicts = (
        build_resource_pack(
            pack,
            out,
            rules,
            aliases,
            args.client_jar,
            source_name,
            skipped,
            external_pack_roots
        )
    )

    shutil.rmtree(work, ignore_errors=True)

    print()
    print("Conversion complete.")
    print(f"Rules built: {len(active_rules)}")
    print(f"Resource pack folder: {rp}")
    print(f"Resource pack ZIP: {zip_path}")
    print(f"Report: {out / 'BUILD_REPORT.txt'}")
    print()
    print("No datapack was created.")


if __name__ == "__main__":
    main()
