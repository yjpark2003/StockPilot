import asyncio
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

import server.app as server
from analyzers.period import period_for_range
from reporters.html_reporter import HtmlReporter
from reporters.results import read_results
from scripts.run_analysis import run_analysis


class RegistrationFlow(unittest.IsolatedAsyncioTestCase):
    async def test_search_register_and_analyze(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(server, "CONFIG_DIR", tmp):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as api:
                await api.post("/api/stocks/domestic", json={"code": "005930", "name": "삼성전자"})
                await api.post("/api/stocks/foreign", json={"ticker": "JEPQ", "name": "JPMorgan Nasdaq ETF"})
                results = await server.search_stocks("삼성", "domestic")
                self.assertIn("삼성SDI", [row["name"] for row in results["results"]])
                etf = (await server.search_stocks("RISE200위클리커버드콜", "domestic"))["results"][0]
                self.assertEqual((etf["code"], etf["stock_type"]), ("475720", "ETF"))
                response = await api.post("/api/stocks/domestic", json={**etf, "type": etf["stock_type"]})
                self.assertEqual(response.status_code, 200)
                jpm = {"type": "foreign", "ticker": "JPM", "name": "JPMorgan Chase", "market": "NYSE", "currency": "USD"}
                with patch.object(server, "foreign_candidates", return_value=[jpm]) as lookup:
                    for query in ["JPM", "JP모건", "JPM:NYSE", "JPMorgan"]:
                        result = await server.search_stocks(query, "foreign")
                        self.assertEqual(result["results"][0]["ticker"], "JPM")
                    self.assertEqual(lookup.call_args_list[2].args, ("JPM",))
                with patch.object(server, "foreign_candidates", side_effect=TimeoutError):
                    self.assertTrue((await server.search_stocks("unknown", "foreign"))["lookup_failed"])
                self.assertEqual((await api.post("/api/stocks/foreign", json={**jpm, "type": None})).status_code, 200)

            async def collect(rows, market, current, total):
                return [{"code": row.get("code") or row["ticker"], "name": row["name"], "error": "테스트 수집 실패"} for row in rows]

            analyzer = AsyncMock()
            analyzer.analyze_all.side_effect = collect
            analyzer.collect_benchmark.return_value = {}
            configs = {region: server.load_config(region, tmp) for region in ("domestic", "foreign")}
            with patch("scripts.run_analysis.WeeklyAnalyzer", return_value=analyzer), patch("scripts.run_analysis.HtmlReporter", return_value=HtmlReporter(tmp)):
                directory = await run_analysis(configs=configs, period=period_for_range(date(2026, 10, 26), date(2026, 11, 1)))
            codes = {row["code"] for row in read_results(Path(directory))["stocks"]}
            self.assertTrue({"475720", "JPM"} <= codes)

    async def test_invalid_config_releases_running_state(self):
        previous = dict(server.analysis_progress)
        try:
            with tempfile.TemporaryDirectory() as tmp, patch.object(server, "CONFIG_DIR", tmp):
                Path(tmp, "stocks.yaml").write_text("stocks: [")
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as api:
                    await api.get("/run-analysis?market=domestic")
                    await asyncio.sleep(0)
                    state = (await api.get("/api/progress")).json()
                    self.assertFalse(state["is_running"])
                    self.assertEqual(state["status"], "error")
        finally:
            server.analysis_progress.clear()
            server.analysis_progress.update(previous)
