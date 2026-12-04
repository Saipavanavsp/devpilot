DEFAULTS = {
    "server": {"host": "localhost", "port": 8080},
    "features": ["search"],
    "debug": False,
}


def load(*layers):
    result = DEFAULTS
    for layer in layers:
        result.update(layer)
    return result
