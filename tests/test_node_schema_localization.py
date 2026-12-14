"""Keep built-in schema presentation covered when new node fields are added."""
import ast
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOCALES = ROOT / "webui/src/i18n/locales"


def _catalog(name: str) -> dict:
    source = (LOCALES / f"{name}.ts").read_text(encoding="utf-8")
    body = source.split(" = ", 1)[1].split(" as const", 1)[0]
    return json.loads(body.replace(",\n}", "\n}"))


def test_builtin_node_field_labels_and_descriptions_have_both_locales():
    labels = {**_catalog("nodeSchemaLabels"), **_catalog("nodeSchemaAudio")}
    descriptions = _catalog("nodeSchemaDescriptions")
    paths = [*ROOT.joinpath("nodes").rglob("*.py"),
             ROOT / "src/harness/config.py", ROOT / "src/provider_selection_schema.py"]
    missing = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            fields = {key.value: value for key, value in zip(node.keys, node.values)
                      if isinstance(key, ast.Constant)}
            if "type" not in fields:
                continue
            for name, catalog in (("label", labels), ("description", descriptions)):
                value = fields.get(name)
                if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                    continue
                pair = catalog.get(value.value)
                if not pair or len(pair) != 2 or not all(pair):
                    missing.append(f"{path.relative_to(ROOT)}:{node.lineno} {name}: {value.value}")
    assert not missing, "Missing node schema translations:\n" + "\n".join(missing)


def test_seedream_dynamic_hints_expose_parameters_without_changing_constraints():
    from nodes.agent_image_generation_schema import IMAGE_CONFIG_SCHEMA, materialize_image_generation_schema

    schema = materialize_image_generation_schema(IMAGE_CONFIG_SCHEMA, {
        "type": "doubao", "model": "doubao-seedream-4-0-250828",
    })
    size = schema["image_size"]
    message = size["description_i18n"]
    assert message["key"] == "nodeUi.imageLimits"
    assert message["parameters"]["min"] == size["min_pixels"]
    assert message["parameters"]["max"] == size["max_pixels"]
    assert schema["image_references"]["description_i18n"]["parameters"]["count"] > 0
