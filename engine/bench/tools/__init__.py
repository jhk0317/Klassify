"""Code tools. Importing this package registers every tool module listed here.

To add a tool: write a module with @tool-decorated functions (see v4_read.py), add it below,
then Load → Typecheck → Register it in the dashboard's Tools tab. To change a registered tool,
add a new version (see v42_tools.py) and leave the old version's code as it is.
"""
import json
import os

_HERE = os.path.dirname(os.path.abspath(__file__))


def _catalog(filename):
    with open(os.path.join(_HERE, filename), encoding="utf-8") as f:
        return json.load(f)


_V4_LIST = _catalog("v4_tools_meta.json")
_V42_LIST = _catalog("v42_tools_meta.json")
_V43_LIST = _catalog("v43_tools_meta.json")
_V431_LIST = _catalog("v431_tools_meta.json")
_V4 = {t["name"]: t for t in _V4_LIST}
_V42 = {t["name"]: t for t in _V42_LIST}
_V43 = {t["name"]: t for t in _V43_LIST}
_V431 = {t["name"]: t for t in _V431_LIST}


def v4_meta(name):
    """Description, schemas and effects of a v4.0 tool (verbatim from tools_v4.0.json) plus its typecheck examples."""
    from .v4_examples import EXAMPLES
    t = _V4[name]
    return {"description": t["description"], "input_schema": t["parameters"],
            "output_schema": t["returns"], "effects": t["effects"], "examples": EXAMPLES[name]}


def v42_meta(name):
    """Description, schemas and effects of a v4.2 tool (verbatim from tools_v4.2.json); the v4.0 examples plus v4.2 ones."""
    from .v4_examples import EXAMPLES
    from .v42_examples import EXAMPLES as V42_EXAMPLES
    t = _V42[name]
    return {"description": t["description"], "input_schema": t["parameters"],
            "output_schema": t["returns"], "effects": t["effects"],
            "examples": EXAMPLES[name] + V42_EXAMPLES.get(name, [])}


def v43_meta(name):
    """Description, schemas and effects of a v4.3 tool (verbatim from tools_v4.3.json); the same examples as v4.2."""
    from .v4_examples import EXAMPLES
    from .v42_examples import EXAMPLES as V42_EXAMPLES
    t = _V43[name]
    return {"description": t["description"], "input_schema": t["parameters"],
            "output_schema": t["returns"], "effects": t["effects"],
            "examples": EXAMPLES[name] + V42_EXAMPLES.get(name, [])}


def v431_meta(name):
    """Description, schemas and effects of a v4.3.1 tool (verbatim from tools_v4.3.1.json); the same examples as v4.2."""
    from .v4_examples import EXAMPLES
    from .v42_examples import EXAMPLES as V42_EXAMPLES
    t = _V431[name]
    return {"description": t["description"], "input_schema": t["parameters"],
            "output_schema": t["returns"], "effects": t["effects"],
            "examples": EXAMPLES[name] + V42_EXAMPLES.get(name, [])}


from . import v4_read, v4_write, v4_send, v4_exec, v42_tools, v43_tools, v431_tools  # noqa: E402,F401  (registration side effect)

# Model-facing order of the v4.0 catalog.
V4_ORDER = [t for t in _V4]


def catalog_refs(catalog):
    """name@version for each entry of a release's tools file, in its order: the one code version whose
    description, schemas and effects equal the entry exactly."""
    from ..toolkit import VERSIONS
    refs = []
    for t in catalog:
        meta = (t["description"], t["parameters"], t["returns"], t["effects"])
        found = [v for v, s in VERSIONS.get(t["name"], {}).items()
                 if (s.description, s.input_schema, s.output_schema, s.effects) == meta]
        if len(found) != 1:
            raise ValueError(f"tool {t['name']}: {len(found)} code versions match this catalog entry")
        refs.append(f"{t['name']}@{found[0]}")
    return refs


V40_REFS = catalog_refs(_V4_LIST)
V42_REFS = catalog_refs(_V42_LIST)
V43_REFS = catalog_refs(_V43_LIST)
V431_REFS = catalog_refs(_V431_LIST)
