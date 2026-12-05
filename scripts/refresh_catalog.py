"""Refresh the bundled Korean stock and ETF catalog from the KIS market masters.

Run from the project root with python -m scripts.refresh_catalog.
"""
import io
import re
import zipfile

import requests

from config.stock_files import CONFIG_DIR, save_yaml


def read_market(archive, market):
    suffix_size = {"kospi": 227, "kosdaq": 221}[market]
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        lines = source.read(f"{market}_code.mst").decode("cp949").splitlines()
    stocks = {}
    for line in lines:
        code = line[:9].strip()
        group = line[-suffix_size:][:2]
        if group not in {"ST", "EF", "FS", "DR", "RT", "IF", "MF", "PF"} or not re.fullmatch("[0-9A-Z]{6}", code):
            continue
        name = line[21:-suffix_size].strip()
        stocks[name] = {"code": code, "market": "ETF" if group == "EF" else market.upper()}
    if len(stocks) < 500:
        raise ValueError(f"Incomplete {market} master")
    return stocks


def main():
    stocks = {}
    for market in ("kospi", "kosdaq"):
        response = requests.get(f"https://new.real.download.dws.co.kr/common/master/{market}_code.mst.zip", timeout=20)
        response.raise_for_status()
        stocks.update(read_market(response.content, market))
    save_yaml(CONFIG_DIR / "korean_stocks.yaml", {"stocks": dict(sorted(stocks.items()))})


if __name__ == "__main__":
    main()
