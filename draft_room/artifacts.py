"""Write local analysis artifacts without exposing partial results."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def save_json(path, data, *, indent=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp") as output:
            staged = Path(output.name)
            separators = (",", ":") if indent is None else None
            json.dump(data, output, indent=indent, separators=separators)
            output.write("\n")
        staged.replace(path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
