import copy

DEFAULTS = {
    "server": {"host": "localhost", "port": 8080},
    "features": ["search"],
    "debug": False,
}


def _merge(base, layer):
    for key, value in layer.items():
        if value is None:
            base.pop(key, None)
        elif isinstance(value, dict):
            current = base.get(key)
            base[key] = _merge(current if isinstance(current, dict) else {}, value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def load(*layers):
    result = copy.deepcopy(DEFAULTS)
    for layer in layers:
        _merge(result, layer)
    return result
