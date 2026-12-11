"""Read exact YAML helper declarations without evaluating templates or secrets."""

from __future__ import annotations

import posixpath
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, ScalarNode

from .managed_paths import is_managed_path, safe_config_path
from .release_activation_journal import read_optional


class ActivationDeclarationsError(ValueError):
    """A helper's YAML ownership cannot be proven with the supported layout."""


def read_helper_declarations(config_dir: Path, targets: set[str], overrides: dict[str, bytes | None]) -> set[str]:
    if not targets:
        return set()
    domains = {entity_id.split(".", 1)[0] for entity_id in targets}
    found: set[str] = set()
    files: dict[str, object] = {}
    budget = 8_192

    def invalid():
        return ActivationDeclarationsError("Cannot prove the YAML declaration of an activation helper")

    def path_for(ref: str, parent: str) -> str:
        if not ref or ref.startswith("/") or "\\" in ref or ":" in ref or "\0" in ref:
            raise invalid()
        return posixpath.normpath(posixpath.join(posixpath.dirname(parent), ref))

    def load(name: str):
        if name not in files:
            if not is_managed_path(name) or name.lower().startswith("config/") or len(files) >= 1024:
                raise invalid()
            path = safe_config_path(config_dir, name)
            raw = overrides[name] if name in overrides else read_optional(path)
            if raw is None or len(raw) > 4 * 1024 * 1024:
                raise invalid()
            try:
                files[name] = yaml.compose(raw, Loader=yaml.SafeLoader)
            except (yaml.YAMLError, RecursionError) as error:
                raise invalid() from error
        return files[name]

    def entries(node, filename, stack):
        nonlocal budget
        budget -= 1
        if budget < 0 or len(stack) >= 24:
            raise invalid()
        if node is None or (isinstance(node, ScalarNode) and node.tag == "tag:yaml.org,2002:null"):
            return []
        if isinstance(node, ScalarNode) and node.tag in {"!include", "!include_dir_named", "!include_dir_merge_named"}:
            name = path_for(node.value, filename)
            if name in stack:
                raise invalid()
            if node.tag == "!include":
                return entries(load(name), name, (*stack, name))
            if not is_managed_path(f"{name}/placeholder.yaml") or name.lower().startswith("config/"):
                raise invalid()
            directory = safe_config_path(config_dir, name, directory=True)
            matching = {p.relative_to(config_dir).as_posix() for p in directory.rglob("*.yaml")}
            if any(p.is_symlink() for p in directory.rglob("*")):
                raise invalid()
            matching.update(p for p in overrides if p.startswith(f"{name}/") and p.endswith(".yaml"))
            nodes = []
            for path in sorted(matching):
                if Path(path).name.startswith(".") or Path(path).name == "secrets.yaml" or (path in overrides and overrides[path] is None):
                    continue
                if path in stack:
                    raise invalid()
                item = load(path)
                if node.tag == "!include_dir_named":
                    nodes.append((Path(path).stem, item, path, (*stack, path)))
                else:
                    nodes.extend(entries(item, path, (*stack, path)))
            return nodes
        if not isinstance(node, MappingNode) or node.tag != "tag:yaml.org,2002:map":
            raise invalid()
        result = []
        seen = set()
        for key, value in node.value:
            if not isinstance(key, ScalarNode) or key.tag != "tag:yaml.org,2002:str" or key.value in seen:
                raise invalid()
            seen.add(key.value)
            result.append((key.value, value, filename, stack))
        return result

    def scan_components(components):
        for domain, node, filename, stack in components:
            if domain not in domains:
                if domain.split(" ", 1)[0] in domains:
                    raise invalid()
                continue
            for helper, _details, _path, _stack in entries(node, filename, stack):
                entity_id = f"{domain}.{helper}"
                if entity_id in targets:
                    if entity_id in found:
                        raise invalid()
                    found.add(entity_id)

    root = "configuration.yaml"
    components = entries(load(root), root, (root,))
    scan_components(components)
    for key, node, file, stack in components:
        if key != "homeassistant":
            continue
        for name, definition, path, path_stack in entries(node, file, stack):
            if name != "packages":
                continue
            package_names = set()
            for package, content, package_path, package_stack in entries(definition, path, path_stack):
                if package in package_names:
                    raise invalid()
                package_names.add(package)
                scan_components(entries(content, package_path, package_stack))
    return found
