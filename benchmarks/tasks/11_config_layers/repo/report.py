from settings import load


def describe(config=None):
    merged = load(config or {})
    server = merged["server"]
    return f"{server['host']}:{server['port']} debug={merged['debug']}"
