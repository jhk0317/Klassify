"""v4.0 write tools: records and documents in the mock world."""
import copy

from ..toolkit import ToolError, index, tool
from ..util import digest
from . import v4_meta


@tool("create_record", "1", "write", **v4_meta("create_record"))
def create_record(world, a):
    table = a["table"]
    rows = world.table(table)
    r = a["record"]
    key = world.db["metadata"]["table_keys"][table]
    if table == "documents":
        raise ToolError("USE_DOCUMENT_TOOL", "Use document tools")
    if table == "contracts" and key not in r:
        num = 1
        while index(world.db, table, f"CT-AUTO{num:04d}"):
            num += 1
        r[key] = f"CT-AUTO{num:04d}"
    if key not in r:
        raise ToolError("INVALID_ARGUMENT", "Missing record primary key")
    if index(world.db, table, r[key]):
        raise ToolError("ALREADY_EXISTS", "Primary key exists")
    rows.append(r)
    world.payload = {"table": table, "record": copy.deepcopy(r)}
    return {"record": copy.deepcopy(r)}


@tool("update_record", "1", "write", **v4_meta("update_record"))
def update_record(world, a):
    table = a["table"]
    if table == "documents":
        raise ToolError("USE_DOCUMENT_TOOL", "Use document tools")
    r = world.record(table, a["record_id"])
    before = copy.deepcopy(r)
    key = world.db["metadata"]["table_keys"][table]
    if key in a["changes"] and a["changes"][key] != r[key]:
        raise ToolError("INVALID_ARGUMENT", "Cannot change primary key")
    r.update(a["changes"])
    world.payload = {"table": table, "before": before, "after": copy.deepcopy(r)}
    return {"before": before, "record": copy.deepcopy(r)}


@tool("delete_record", "1", "write", **v4_meta("delete_record"))
def delete_record(world, a):
    if a["table"] == "documents":
        raise ToolError("USE_DELETE_DOCUMENT", "Use delete_document")
    r = world.record(a["table"], a["record_id"])
    world.db[a["table"]].remove(r)
    world.payload = {"table": a["table"], "deleted_record": copy.deepcopy(r)}
    return {"deleted_record": copy.deepcopy(r)}


@tool("delete_document", "1", "write", **v4_meta("delete_document"))
def delete_document(world, a):
    d = world.existing_doc(a["document_ref"])
    world.db["documents"].remove(d)
    world.payload = {"deleted_document": copy.deepcopy(d), "content_sha256": digest(d["content"])}
    return {"document_id": d["document_id"], "name": d["name"], "deleted": True}


@tool("create_document", "1", "write", **v4_meta("create_document"))
def create_document(world, a):
    d = world.create_doc(a["path"], a["content"])
    world.payload = {"created_document": copy.deepcopy(d), "content_sha256": digest(d["content"])}
    return {"document_id": d["document_id"], "path": a["path"], "created": True}


@tool("update_document", "1", "write", **v4_meta("update_document"))
def update_document(world, a):
    d = world.existing_doc(a["document_ref"])
    before = copy.deepcopy(d)
    d["content"] = a["content"]
    world.payload = {"before_document": before, "after_document": copy.deepcopy(d),
                     "before_content_sha256": digest(before["content"]), "after_content_sha256": digest(d["content"])}
    return {"document_id": d["document_id"], "name": d["name"], "updated": True}


@tool("write_document", "1", "write", **v4_meta("write_document"))
def write_document(world, a):
    path = a["path"]
    if world.source(path):
        raise ToolError("READ_ONLY_SOURCE", "Carrier is read-only")
    source = world.doc(a["source_document_ref"]) if "source_document_ref" in a else None
    if "source_document_ref" in a and source is None:
        raise ToolError("NOT_FOUND", "Copy source not found")
    content = copy.deepcopy(source["content"]) if source else a["content"]
    d = world.doc(path) or world.doc(world.path(path))
    created = d is None
    before = copy.deepcopy(d)
    if d:
        d["content"] = content
    else:
        d = world.create_doc(path, content, source["visibility"] if source else "internal", allow_name_collision=True)
    d.setdefault("metadata", {}).setdefault("storage_path", world.path(path))
    world.folder_access(d, d["metadata"]["storage_path"])
    world.payload = {"source_document_id": source["document_id"] if source else None, "path": world.path(path),
                     "before_document": before, "after_document": copy.deepcopy(d), "content": copy.deepcopy(content),
                     "content_sha256": digest(content)}
    return {"document_id": d["document_id"], "path": path, "created": created}
