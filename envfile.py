"""Read the server's .env file into the environment (used by app.py, in and outside Docker).

Lines are KEY=VALUE. Blank lines and lines starting with # are skipped, an optional leading
`export ` is allowed, and one pair of surrounding quotes is removed. Nothing else is interpreted:
a `$` or `#` inside a value is kept exactly (passwords in MONGO_URI stay intact).
Variables that are already set in the environment win over the file.
"""

import os


def load_env_file(path: str = ".env") -> int:
    if not os.path.isfile(path):
        return 0
    loaded = 0
    with open(path, encoding="utf-8-sig") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            key, sep, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not sep or not key:
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if key not in os.environ:
                os.environ[key] = value
                loaded += 1
    return loaded
