"""Load secrets from ~/.config/foreman/secrets.toml."""

import tomllib
from pathlib import Path

with open(Path("~/.config/foreman/secrets.toml").expanduser(), "rb") as f:
    secrets = tomllib.load(f)
