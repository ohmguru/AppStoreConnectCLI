#!/usr/bin/env python3
"""Parse openapi.oas.json and generate manifest.json for the generic CLI engine."""

from __future__ import annotations

import json
import sys
from pathlib import Path

SPEC_PATH = Path(__file__).parent / "openapi.oas.json"
OUT_PATH = Path(__file__).parent / "appstore_cli" / "manifest.json"

# Attributes that are good candidates for table display, in priority order.
DISPLAY_PREF = [
    "name", "displayName", "bundleId", "email", "firstName", "lastName",
    "versionString", "version", "state", "status", "appStoreState",
    "processingState", "betaReviewState", "certificateType", "platform",
    "profileType", "profileState", "deviceClass", "udid", "serialNumber",
    "createdDate", "uploadedDate", "expirationDate", "lastModifiedDate",
]



def pick_display_attrs(all_attrs: list[str], max_cols: int = 6) -> list[str]:
    """Pick the best 3-5 attributes for table display."""
    picked = []
    for pref in DISPLAY_PREF:
        if pref in all_attrs and pref not in picked:
            picked.append(pref)
            if len(picked) >= max_cols:
                break
    # If we got fewer than 3, pad with remaining attrs (skip large blobs)
    skip = {"certificateContent", "csrContent", "publicKey", "privateKey",
            "profileContent", "assetDeliveryState"}
    for a in all_attrs:
        if a not in picked and a not in skip:
            picked.append(a)
            if len(picked) >= max_cols:
                break
    return picked


def resolve_ref(spec: dict, ref: str) -> dict:
    """Resolve a $ref pointer like '#/components/schemas/Foo'."""
    parts = ref.lstrip("#/").split("/")
    node = spec
    for p in parts:
        node = node[p]
    return node


def extract_attr_type(prop: dict, spec: dict) -> str:
    """Return a simple type string for an attribute property."""
    if "$ref" in prop:
        resolved = resolve_ref(spec, prop["$ref"])
        if resolved.get("type") == "string" and "enum" in resolved:
            return "string"
        return resolved.get("type", "string")
    return prop.get("type", "string")


def parse_resource(spec: dict, collection_path: str, singleton_path: str | None,
                   col_methods: dict, sing_methods: dict) -> dict | None:
    """Build a manifest entry for one top-level resource."""
    # Derive type name from path: /v1/betaGroups -> betaGroups
    parts = collection_path.rstrip("/").split("/")
    resource_type = parts[-1]

    schemas = spec.get("components", {}).get("schemas", {})

    # Determine available operations
    ops = []
    if "get" in col_methods:
        ops.append("list")
    if "get" in sing_methods:
        ops.append("get")
    if "post" in col_methods:
        ops.append("create")
    if "patch" in sing_methods:
        ops.append("update")
    if "delete" in sing_methods:
        ops.append("delete")

    if not ops:
        return None

    entry: dict = {
        "path": collection_path,
        "type": resource_type,
        "operations": ops,
    }

    # --- list metadata from GET collection parameters ---
    if "list" in ops:
        get_op = col_methods["get"]
        params = get_op.get("parameters", [])
        filters, sorts, includes = [], [], []
        for p in params:
            pname = p.get("name", "")
            if pname.startswith("filter["):
                field = pname[7:-1]
                filters.append(field)
            elif pname == "sort":
                items = p.get("schema", {}).get("items", {})
                # Only keep positive sort values (strip leading -)
                raw = items.get("enum", [])
                sorts = sorted({s.lstrip("-") for s in raw})
            elif pname == "include":
                items = p.get("schema", {}).get("items", {})
                includes = items.get("enum", [])
        list_meta: dict = {}
        if filters:
            list_meta["filters"] = filters
        if sorts:
            list_meta["sorts"] = sorts
        if includes:
            list_meta["includes"] = includes
        if list_meta:
            entry["list"] = list_meta

    # --- schema attributes (from the resource schema) ---
    # Try to find the resource schema by capitalizing the type name
    # betaGroups -> BetaGroup (singular)
    schema_name_singular = resource_type[0].upper() + resource_type[1:]
    if schema_name_singular.endswith("s"):
        schema_name_singular = schema_name_singular[:-1]
    # Handle special plurals
    if schema_name_singular.endswith("ie"):
        schema_name_singular = schema_name_singular[:-2] + "y"
    elif schema_name_singular.endswith("sse"):
        schema_name_singular = schema_name_singular[:-1]  # addresses -> Address -> Addres -> no
    # Try various schema names
    candidates = [schema_name_singular]
    # Also try without removing the trailing s (for things like 'gameCenterMatchmakingQueues' -> 'GameCenterMatchmakingQueue')
    if resource_type.endswith("ses"):
        candidates.append(resource_type[0].upper() + resource_type[1:-2])
    if resource_type.endswith("ies"):
        candidates.append(resource_type[0].upper() + resource_type[1:-3] + "y")

    schema_attrs: list[str] = []
    for cand in candidates:
        if cand in schemas:
            attrs_obj = schemas[cand].get("properties", {}).get("attributes", {})
            schema_attrs = list(attrs_obj.get("properties", {}).keys())
            break

    if schema_attrs:
        entry["schema_attrs"] = schema_attrs
        entry["display_attrs"] = pick_display_attrs(schema_attrs)

    # --- create metadata ---
    if "create" in ops:
        post_op = col_methods.get("post", {})
        rb = post_op.get("requestBody", {})
        rb_schema_ref = rb.get("content", {}).get("application/json", {}).get("schema", {})
        if "$ref" in rb_schema_ref:
            create_schema = resolve_ref(spec, rb_schema_ref["$ref"])
        else:
            create_schema = rb_schema_ref

        data_props = create_schema.get("properties", {}).get("data", {}).get("properties", {})
        attrs_spec = data_props.get("attributes", {})
        rels_spec = data_props.get("relationships", {})

        create_meta: dict = {}

        # Attributes
        if attrs_spec:
            attr_props = attrs_spec.get("properties", {})
            required_attrs = set(attrs_spec.get("required", []))
            create_attrs = {}
            for aname, aprop in attr_props.items():
                atype = extract_attr_type(aprop, spec)
                create_attrs[aname] = {
                    "type": atype,
                    "required": aname in required_attrs,
                }
            if create_attrs:
                create_meta["attributes"] = create_attrs

        # Relationships
        if rels_spec:
            rel_props = rels_spec.get("properties", {})
            required_rels = set(rels_spec.get("required", []))
            create_rels = {}
            for rname, rprop in rel_props.items():
                data_node = rprop.get("properties", {}).get("data", {})
                # Determine if it's a to-one or to-many relationship
                is_many = data_node.get("type") == "array"
                if is_many:
                    rel_type_enum = data_node.get("items", {}).get("properties", {}).get("type", {}).get("enum", [])
                else:
                    rel_type_enum = data_node.get("properties", {}).get("type", {}).get("enum", [])
                rel_type = rel_type_enum[0] if rel_type_enum else rname
                rel_entry = {
                    "type": rel_type,
                    "required": rname in required_rels,
                }
                if is_many:
                    rel_entry["many"] = True
                create_rels[rname] = rel_entry
            if create_rels:
                create_meta["relationships"] = create_rels

        if create_meta:
            entry["create"] = create_meta

    # --- update metadata ---
    if "update" in ops:
        patch_op = sing_methods.get("patch", {})
        rb = patch_op.get("requestBody", {})
        rb_schema_ref = rb.get("content", {}).get("application/json", {}).get("schema", {})
        if "$ref" in rb_schema_ref:
            update_schema = resolve_ref(spec, rb_schema_ref["$ref"])
        else:
            update_schema = rb_schema_ref

        data_props = update_schema.get("properties", {}).get("data", {}).get("properties", {})
        attrs_spec = data_props.get("attributes", {})

        if attrs_spec:
            attr_props = attrs_spec.get("properties", {})
            update_attrs = {}
            for aname, aprop in attr_props.items():
                atype = extract_attr_type(aprop, spec)
                update_attrs[aname] = {"type": atype}
            if update_attrs:
                entry["update"] = {"attributes": update_attrs}

    return entry


def main():
    if not SPEC_PATH.exists():
        print(f"Error: {SPEC_PATH} not found.", file=sys.stderr)
        print("Download it from https://developer.apple.com/sample-code/app-store-connect/app-store-connect-openapi-specification.zip", file=sys.stderr)
        sys.exit(1)

    with open(SPEC_PATH) as f:
        spec = json.load(f)

    paths = spec.get("paths", {})

    # Identify top-level collections: /v1/resourceName (or /v2/...)
    # and their singleton counterparts: /v1/resourceName/{id}
    collections: dict[str, dict] = {}  # path -> {col_methods, sing_path, sing_methods}

    for path_str, path_obj in paths.items():
        # path_obj may contain 'parameters' as a key alongside methods - filter those
        methods = {k: v for k, v in path_obj.items()
                   if k in ("get", "post", "put", "patch", "delete")}

        parts = path_str.rstrip("/").split("/")

        # Skip relationship paths
        if "/relationships/" in path_str:
            continue
        # Skip sub-resource paths (more than 3 segments with {id} in middle)
        if len(parts) > 3 and any(p.startswith("{") for p in parts[2:-1]):
            continue

        # Collection: /v1/resourceName (3 segments, last is not {param})
        if len(parts) == 3 and not parts[-1].startswith("{"):
            if path_str not in collections:
                collections[path_str] = {"col_methods": {}, "sing_methods": {}}
            collections[path_str]["col_methods"] = methods

        # Singleton: /v1/resourceName/{id} (4 segments, last is {param})
        elif len(parts) == 4 and parts[-1].startswith("{"):
            col_path = "/".join(parts[:3])
            if col_path not in collections:
                collections[col_path] = {"col_methods": {}, "sing_methods": {}}
            collections[col_path]["sing_methods"] = methods

    resources = []
    for col_path in sorted(collections):
        info = collections[col_path]
        entry = parse_resource(
            spec, col_path,
            col_path + "/{id}",
            info["col_methods"],
            info["sing_methods"],
        )
        if entry:
            resources.append(entry)

    manifest = {
        "version": spec.get("info", {}).get("version", "unknown"),
        "generated_from": "openapi.oas.json",
        "resource_count": len(resources),
        "resources": resources,
    }

    with open(OUT_PATH, "w") as f:
        json.dump(manifest, f, indent=2)

    print(f"Generated {OUT_PATH} with {len(resources)} resources (spec version {manifest['version']})")

    # Print summary
    ops_count = {"list": 0, "get": 0, "create": 0, "update": 0, "delete": 0}
    for r in resources:
        for op in r["operations"]:
            ops_count[op] += 1
    print(f"Operations: {ops_count}")


if __name__ == "__main__":
    main()
