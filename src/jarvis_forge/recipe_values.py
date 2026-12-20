"""Strict YAML keys and explicit recipe variable expansion."""

import re
import yaml

from .storage import ForgeError


class UniqueLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node)
        if not isinstance(key, str) or key in result:
            raise ForgeError(f"Duplicate or non-string YAML key: {key!r}.")
        result[key] = loader.construct_object(value_node)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def expand(text: str, bindings: dict[str, str]) -> str:
    def replace(match):
        key = match.group(1)
        if key not in bindings:
            raise ForgeError(f"Unknown placeholder: ${{{key}}}")
        return bindings[key]
    return re.sub(r"\$\{([^}]+)\}", replace, text)
