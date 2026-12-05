"""Shared watchlist configuration for the CLI and dashboard."""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

CONFIG_DIR = Path(__file__).resolve().parent


def config_path(filename, directory=CONFIG_DIR):
    local = Path(directory) / "local" / filename
    return local if local.exists() else Path(directory) / filename


def load_config(market="domestic", directory=CONFIG_DIR):
    domestic = market == "domestic"
    path = config_path("stocks.yaml" if domestic else "foreign_stocks.yaml", directory)
    if not path.exists():
        return {}
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for stock in config.get("stocks" if domestic else "foreign_stocks", []):
        if domestic:
            stock["code"] = str(stock["code"]).zfill(6)
        else:
            stock["ticker"] = stock["ticker"].strip().upper()
    return config


def save_yaml(path, data):
    path = Path(path)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
        temporary = Path(stream.name)
        try:
            yaml.safe_dump(data, stream, allow_unicode=True, sort_keys=False)
            stream.flush()
            if path.exists():
                os.chmod(temporary, path.stat().st_mode & 0o777)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
