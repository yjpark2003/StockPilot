# -*- coding: utf-8 -*-
"""FastAPI 웹 서버"""
import os
from config.stock_files import config_path, load_config, save_yaml
from server.theme import THEME_INIT_SCRIPT, THEME_TOGGLE_SCRIPT
import asyncio
from datetime import date
from fastapi import FastAPI, Query, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from typing import Optional
from jinja2 import Environment, FileSystemLoader, select_autoescape
from server.ui import navigation
import uvicorn

app = FastAPI(title="주간 주식 분석 리포트")

REPORTS_DIR = os.path.join(os.path.dirname(__file__), "..", "reports", "weekly")
CONFIG_DIR = os.path.join(os.path.dirname(__file__), "..", "config")
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


class CacheStaticFiles(StaticFiles):
    """정적 자산에 짧은 캐시 + 재검증 헤더 부여 (테마/차트 라이브러리 재방문 로드 절감)"""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
        return response


app.mount("/static", CacheStaticFiles(directory=STATIC_DIR), name="static")


def get_config_path(filename: str) -> str:
    """설정 파일 경로 반환 (로컬 > 기본 순서)"""
    return str(config_path(filename, CONFIG_DIR))


def html_escape(value) -> str:
    """HTML 특수문자 이스케이프 (XSS 방지)"""
    return (
        str(value if value is not None else "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )

# 해외 주요 종목 한글명 별칭 (한글 검색 지원)
FOREIGN_ALIASES = {
    "애플": "AAPL", "아이폰": "AAPL", "jp모건": "JPM", "jp모건 체이스": "JPM",
    "마이크로소프트": "MSFT", "ms": "MSFT",
    "알파벳": "GOOGL", "구글": "GOOGL", "google": "GOOGL",
    "아마존": "AMZN", "앤드로이드": "GOOGL",
    "테슬라": "TSLA", "엔비디아": "NVDA", "인텔": "INTC", "amd": "AMD",
    "브로드컴": "AVGO", "tsmc": "TSM", "타이완반도체": "TSM",
    "메타": "META", "페이스북": "META", "넷플릭스": "NFLX",
    "보잉": "BA", "디즈니": "DIS", "월트디즈니": "DIS",
    "코카콜라": "KO", "존스앤존슨": "JNJ", "시모스": "SCHD",
}

# 진행률 추적
analysis_progress = {
    "is_running": False,
    "market": None,
    "with_dart": False,
    "current": 0,
    "total": 0,
    "current_stock": "",
    "status": "idle",
    "message": "",
    "period": None,
    "report_url": None,
    "stage": None,
    "stage_started_at": None,
    "stage_limit_seconds": None,
    "collection_summary": None,
}

# 종목 추가/삭제 요청 모델
class DomesticStockRequest(BaseModel):
    code: str = Field(pattern=r'^[0-9A-Z]{6}$')
    name: str = Field(min_length=1, max_length=120)
    market: str = "KOSPI"
    type: Optional[str] = None

    @field_validator('name', 'market')
    @classmethod
    def trim_text(cls, value):
        if not value.strip():
            raise ValueError('빈 값은 사용할 수 없습니다.')
        return value.strip()

class ForeignStockRequest(BaseModel):
    ticker: str = Field(pattern=r'^[A-Z0-9][A-Z0-9.\-^=]{0,19}$')
    name: str = Field(min_length=1, max_length=120)
    market: str = "NASDAQ"
    currency: str = Field(default='USD', pattern=r'^[A-Z]{3}$')
    type: Optional[str] = None

    @field_validator('ticker', 'currency', mode='before')
    @classmethod
    def uppercase(cls, value):
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator('name', 'market')
    @classmethod
    def trim_text(cls, value):
        if not value.strip():
            raise ValueError('빈 값은 사용할 수 없습니다.')
        return value.strip()


def load_stock_config():
    """종목 설정 로드 (로컬 > 기본 순서로 적용)"""
    return {
        "domestic": load_config("domestic", CONFIG_DIR).get("stocks", []),
        "foreign": load_config("foreign", CONFIG_DIR).get("foreign_stocks", []),
    }


def run_panel_options(today: date) -> dict:
    """분석 구간 지정 패널의 연/월/주차 옵션과 기본 선택값

    기본 선택은 '오늘이 포함되는 주차'다. 2026-09-01처럼 月초면 9월 1주차가
    선택되고(ISO 36주차 = 08/31~09/06), 8월 31일처럼 월 경계에 걸친 날짜는
    그 날짜를 실제로 포함하는 9월 1주차로 넘어간다.
    """
    from analyzers.period import MAX_MONTH_WEEK, month_week_for_day

    cur_year, cur_month, cur_week = month_week_for_day(today)

    years = sorted({cur_year - 2, cur_year - 1, cur_year, cur_year + 1}, reverse=True)
    year_options = "".join(
        f'<option value="{y}"{" selected" if y == cur_year else ""}>{y}년</option>' for y in years
    )
    month_options = "".join(
        f'<option value="{m}"{" selected" if m == cur_month else ""}>{m}월</option>'
        for m in range(1, 13)
    )
    week_options = "".join(
        f'<option value="{w}"{" selected" if w == cur_week else ""}>{w}주차</option>'
        for w in range(1, MAX_MONTH_WEEK + 1)
    )
    return {
        "year_options": year_options,
        "month_options": month_options,
        "week_options": week_options,
    }


@app.get("/", response_class=HTMLResponse)
async def root(y: Optional[str] = None, m: Optional[str] = None):
    if y is not None or m is not None:
        return await history(y, m)
    from server.theme import THEME_INIT_SCRIPT, THEME_TOGGLE_SCRIPT
    from server.report_calendar import CALENDAR_CSS
    environment = Environment(loader=FileSystemLoader(os.path.join(os.path.dirname(__file__), 'templates')),
                              autoescape=select_autoescape(['html']))
    return environment.get_template('overview.html').render(
        navigation=navigation('overview'), theme_init=THEME_INIT_SCRIPT, theme_script=THEME_TOGGLE_SCRIPT,
        calendar_css=CALENDAR_CSS)


@app.get('/api/report-calendar')
async def report_calendar_data(year: Optional[int] = Query(None, ge=1900, le=2200),
                               month: Optional[int] = Query(None, ge=1, le=12),
                               report_date: Optional[str] = Query(None, pattern=r'^\d{4}-\d{2}-\d{2}$')):
    from server.report_calendar import scan_reports, resolve_view, render_calendar, available_years
    entries = scan_reports(REPORTS_DIR)
    selected = next((entry for entry in entries if entry.date_str == report_date), None)
    default_entries = [selected] if selected else entries
    view_year, view_month = resolve_view(default_entries, year, month)
    return {'year': view_year, 'month': view_month,
            'years': sorted(set(available_years(entries)) | {view_year}, reverse=True),
            'total': len(entries),
            'html': render_calendar(entries, view_year, view_month, overview=True,
                                    selected_report=selected.date_str if selected else None)}


@app.get('/api/overview')
async def overview_data(report_date: Optional[str] = Query(None, regex=r'^\d{4}-\d{2}-\d{2}$')):
    from server.overview import load_overview
    data = load_overview(REPORTS_DIR, report_date, load_stock_config())
    if report_date and data is None:
        raise HTTPException(status_code=404, detail='리포트를 찾을 수 없습니다.')
    return data


@app.get("/history", response_class=HTMLResponse)
async def history(y: Optional[str] = None, m: Optional[str] = None, market: str = "all"):
    """메인 페이지 - 연도/주차 캘린더 형태의 주간 리포트 목록"""
    from server.report_calendar import (
        CALENDAR_CSS,
        render_calendar,
        render_week_list,
        render_year_options,
        resolve_view,
        scan_reports,
    )

    today = date.today()
    entries = scan_reports(REPORTS_DIR)
    view_year, view_month = resolve_view(entries, y, m, today)

    calendar_html = render_calendar(entries, view_year, view_month, today)
    year_options = render_year_options(entries, view_year, today)
    week_list_html = render_week_list(entries)
    total_reports = len(entries)
    panel = run_panel_options(today)
    empty_hint = (
        ""
        if entries
        else '<div class="no-reports"><p>아직 생성된 리포트가 없습니다.</p>'
             "<p>위 버튼을 눌러 분석을 실행하세요.</p></div>"
    )

    html = f"""<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>주간 주식 분석 리포트</title>
    <link rel="stylesheet" href="/static/theme.css?v=20261101">
    {THEME_INIT_SCRIPT}
    <link rel="stylesheet" href="/static/overview.css"><link rel="stylesheet" href="/static/history.css">
    <style>{CALENDAR_CSS}</style>
</head>
<body>
    {navigation('history')}

    <main class="container overview">
        <header class="overview-heading">
            <h1>리포트 기록</h1><a class="btn btn-primary" href="#analysis">분석 설정 열기</a>
        </header>

        <div class="cal-head">
            <h2>주간 리포트 캘린더</h2>
            <div class="cal-meta">
                <select class="year-picker" onchange="location.href='/history?y='+this.value+'&m={view_month}'" aria-label="연도 선택">
                    {year_options}
                </select>
                <span>총 {total_reports}건</span>
            </div>
        </div>

        <div class="cal-wrap">
            {calendar_html}
            <p class="cal-legend">
                <span class="swatch"></span>해당 주차 분석 리포트 있음 (좌측은 ISO 주차, 오른쪽 배지는 해당 주차 번호)
            </p>
        </div>

        {empty_hint}
        {week_list_html}
        <div class="run-panel" id="analysis">
            <h2>분석 설정</h2>
            <p class="hint">
                주가는 지정한 구간으로 정확히 조회합니다. 뉴스는 발행일이 구간 안인 기사만 담고,
                재무·공매도는 구간과 무관한 <strong>수집 시점 현재값</strong>입니다.
            </p>
            <div class="run-grid">
                <div class="run-field">
                    <label for="run-year">연도</label>
                    <select id="run-year">{panel['year_options']}</select>
                </div>
                <div class="run-field">
                    <label for="run-month">월</label>
                    <select id="run-month">{panel['month_options']}</select>
                </div>
                <div class="run-field">
                    <label for="run-week">주차</label>
                    <select id="run-week">{panel['week_options']}</select>
                </div>
                <div class="run-field">
                    <label for="run-market">시장</label>
                    <select id="run-market">
                        <option value="all">전체</option>
                        <option value="domestic"{" selected" if market == "domestic" else ""}>국내만</option>
                        <option value="foreign"{" selected" if market == "foreign" else ""}>해외만</option>
                    </select>
                </div>
            </div>
            <details id="run-custom">
                <summary>직접 날짜로 지정 (시작일 ~ 종료일)</summary>
                <div class="run-grid" style="margin-top:10px;">
                    <div class="run-field">
                        <label for="run-start">시작일</label>
                        <input type="date" id="run-start">
                    </div>
                    <div class="run-field">
                        <label for="run-end">종료일</label>
                        <input type="date" id="run-end">
                    </div>
                </div>
            </details>
            <label class="data-note" style="display:block;margin-top:12px;"><input type="checkbox" id="run-dart"> DART 공시 포함 (API 키 설정 필요)</label>
            <div class="run-actions">
                <button type="button" class="btn btn-primary" id="run-go">이 구간 분석 실행</button>
                <a href="/run-analysis?market=all" class="btn btn-secondary" id="run-default">기본 구간으로 실행</a>
                <span class="run-preview" id="run-preview" aria-live="polite">구간을 선택하세요.</span>
            </div>
        </div>


    </main>
    {THEME_TOGGLE_SCRIPT}
    <script>
    (function () {{
        var elYear = document.getElementById('run-year');
        var elMonth = document.getElementById('run-month');
        var elWeek = document.getElementById('run-week');
        var elStart = document.getElementById('run-start');
        var elEnd = document.getElementById('run-end');
        var elMarket = document.getElementById('run-market');
        var elGo = document.getElementById('run-go');
        var elDefault = document.getElementById('run-default');
        var elPreview = document.getElementById('run-preview');
        var elDart = document.getElementById('run-dart');
        var previewRequest = 0;
        if (!elYear || !elGo) return;

        // 날짜 입력이 비어 있으면 연/월/주차, 채워져 있으면 날짜 범위를 쓴다
        function params() {{
            var q = ['market=' + encodeURIComponent(elMarket.value)];
            if (elDart.checked) q.push('with_dart=true');
            if (elStart.value || elEnd.value) {{
                if (elStart.value) q.push('start=' + elStart.value);
                if (elEnd.value) q.push('end=' + elEnd.value);
            }} else {{
                q.push('year=' + elYear.value);
                q.push('month=' + elMonth.value);
                q.push('week=' + elWeek.value);
            }}
            return q.join('&');
        }}

        function render(data) {{
            if (!data) return;
            elGo.disabled = false;
            elPreview.className = 'run-preview' + (data.is_custom ? ' is-custom' : '');
            // 휴장일이 시장마다 달라 거래일 개수가 다를 수 있다(추석 등).
            // 선택한 시장의 거래일을 보여주되, 두 시장이 다르면 둘 다 알린다.
            var label;
            if (data.markets_differ && elMarket.value === 'all') {{
                label = '국내 ' + data.trading_label_domestic +
                        ' · 해외 ' + data.trading_label_foreign;
            }} else if (elMarket.value === 'domestic') {{
                label = data.trading_label_domestic;
            }} else if (elMarket.value === 'foreign') {{
                label = data.trading_label_foreign;
            }} else {{
                label = data.trading_label;
            }}
            elPreview.innerHTML = '<span class="pv-badge">' +
                (data.is_custom ? '지정 구간' : '기본 구간') + '</span><strong>' +
                data.year_week_label + '</strong> · ' + data.range_label + ' · ' + label;
        }}

        function fail(text) {{
            elGo.disabled = true;
            elPreview.className = 'run-preview';
            elPreview.textContent = text;
        }}

        function refresh() {{
            var request = ++previewRequest;
            if (elStart.value && elEnd.value && elEnd.value < elStart.value) {{
                fail('종료일은 시작일 이후로 선택해주세요.');
                return;
            }}
            fail('구간 확인 중...');
            fetch('/api/period/preview?' + params())
                .then(function (r) {{ return r.ok ? r.json() : r.json().then(function (e) {{ throw e; }}); }})
                .then(function (data) {{ if (request === previewRequest) render(data); }})
                .catch(function (e) {{
                    if (request !== previewRequest) return;
                    fail((e && e.detail) ? e.detail : '구간을 읽을 수 없습니다.');
                }});
        }}

        [elYear, elMonth, elWeek, elStart, elEnd].forEach(function (el) {{
            el.addEventListener('change', refresh);
        }});
        elMarket.addEventListener('change', function () {{
            elDefault.href = '/run-analysis?market=' + encodeURIComponent(elMarket.value);
            refresh();
        }});

        elGo.addEventListener('click', function () {{
            location.href = '/run-analysis?' + params();
        }});
        elDefault.addEventListener('click', function (e) {{
            e.preventDefault();
            location.href = '/run-analysis?market=' + encodeURIComponent(elMarket.value) + (elDart.checked ? '&with_dart=true' : '');
        }});

        refresh();
    }})();
    </script>
</body>
</html>"""
    return html


@app.get("/reports/{date}/{filename}")
async def serve_report(date: str, filename: str):
    """리포트 파일 서빙"""
    import re
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date) or not re.fullmatch(r'[\w.\-^=]+\.html', filename):
        raise HTTPException(status_code=404, detail='리포트를 찾을 수 없습니다.')
    file_path = os.path.join(REPORTS_DIR, date, filename)
    if os.path.isfile(file_path):
        with open(file_path, encoding='utf-8') as report:
            html = report.read()
        # Old HTML reports receive the same navigation without rewriting archives.
        if 'class="site-header"' not in html:
            import bs4
            soup = bs4.BeautifulSoup(html, 'html.parser')
            for item in soup.select('.floating-action, .theme-toggle'):
                item.decompose()
            if soup.body:
                soup.body.insert(0, bs4.BeautifulSoup(navigation('history'), 'html.parser'))
            html = str(soup)
        html = html.replace('/static/theme.css"', '/static/theme.css?v=20261101"')
        return HTMLResponse(html)
    return HTMLResponse("<h1>404 - 리포트를 찾을 수 없습니다</h1>", status_code=404)


@app.get("/api/progress")
async def get_progress():
    """분석 진행률 API"""
    return analysis_progress


@app.get("/api/progress/stream")
async def stream_progress():
    """SSE를 통한 실시간 진행률 스트림"""
    import json
    
    async def event_generator():
        last_status = None
        while True:
            # 현재 진행률 전송
            data = json.dumps(analysis_progress, ensure_ascii=False)
            yield f"data: {data}\n\n"
            
            # 완료 또는 오류 시 종료
            if analysis_progress["status"] in ("completed", "error"):
                break
            
            await asyncio.sleep(1)
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


def resolve_request_period(
    start: Optional[str] = None,
    end: Optional[str] = None,
    iso_year: Optional[str] = None,
    iso_week: Optional[str] = None,
    year: Optional[str] = None,
    month: Optional[str] = None,
    week: Optional[str] = None,
    market: str = "all",
):
    """HTTP 쿼리 파라미터 -> WeeklyPeriod (없으면 None)

    잘못된 지정이면 사용자에게 400 과 함께 한국어 오류 메시지를 돌려준다.
    `market` 는 구간의 기준 시장이며, 두 시장을 함께 보면 마감 시각이 늦은
    해외 장을 기준으로 구간을 자른다.
    """
    from analyzers.period import PeriodError, period_from_values
    from analyzers.market_calendar import MARKET_KR, MARKET_US

    period_market = MARKET_KR if market == "domestic" else MARKET_US
    try:
        return period_from_values(
            start=start, end=end, iso_year=iso_year, iso_week=iso_week,
            year=year, month=month, week=week, market=period_market,
        )
    except PeriodError as e:
        raise HTTPException(status_code=400, detail=f"분석 구간을 읽을 수 없습니다: {e}")


@app.get("/run-analysis")
async def run_analysis_endpoint(
    market: str = Query("all", regex="^(all|domestic|foreign)$"),
    with_dart: bool = Query(False),
    start: Optional[str] = None,
    end: Optional[str] = None,
    iso_year: Optional[str] = None,
    iso_week: Optional[str] = None,
    year: Optional[str] = None,
    month: Optional[str] = None,
    week: Optional[str] = None,
):
    """수동 분석 실행 (진행률 표시 페이지)"""
    from scripts.run_analysis import run_analysis

    period = resolve_request_period(
        start=start, end=end, iso_year=iso_year, iso_week=iso_week,
        year=year, month=month, week=week, market=market,
    )

    from analyzers.period import WeeklyPeriod, resolve_period
    from analyzers.market_calendar import MARKET_KR, MARKET_US

    if analysis_progress["is_running"]:
        return HTMLResponse(_progress_page(analysis_progress["market"], analysis_progress["with_dart"],
                                           WeeklyPeriod.from_dict(analysis_progress["period"])))

    period = period or resolve_period(market=MARKET_KR if market == "domestic" else MARKET_US)
    analysis_progress.update(market=market, with_dart=with_dart, total=0)
    # 진행률 초기화
    analysis_progress["is_running"] = True
    analysis_progress["status"] = "running"
    analysis_progress["current"] = 0
    analysis_progress["current_stock"] = ""
    analysis_progress["message"] = "분석 준비 중..."
    analysis_progress["period"] = period.to_dict()
    analysis_progress['report_url'] = None
    analysis_progress.update(stage=None, stage_started_at=None, stage_limit_seconds=None, collection_summary=None)

    async def run_background():
        try:
            configs = {"domestic": load_config("domestic", CONFIG_DIR)}
            total = len(configs["domestic"].get("stocks", [])) if market != "foreign" else 0
            if market != "domestic":
                configs["foreign"] = load_config("foreign", CONFIG_DIR)
                total += len(configs["foreign"].get("foreign_stocks", []))
            analysis_progress["total"] = total
            async def progress_callback(current, total, stock_name, status):
                analysis_progress["current"] = current
                analysis_progress["total"] = total
                analysis_progress["current_stock"] = stock_name
                analysis_progress["message"] = status

            async def stage_callback(event):
                labels = {'price': '주가 수집', 'news': '뉴스 수집', 'financial': '재무 수집',
                          'short_interest': '공매도 수집', 'benchmark': '기준지수 수집', 'report': '리포트 생성'}
                analysis_progress['stage'] = event['stage']
                analysis_progress['stage_started_at'] = None if event.get('finished') else event.get('started_at')
                analysis_progress['stage_limit_seconds'] = event.get('limit_seconds')
                prefix = analysis_progress['current_stock'] if event['stage'] not in ('benchmark', 'report') else ''
                analysis_progress['message'] = (prefix + ' · ' if prefix else '') + labels.get(event['stage'], event['stage'])
                if event.get('finished') and event.get('status') in ('timeout', 'error', 'skipped'):
                    analysis_progress['message'] += ' · ' + event.get('error', '수집 실패')
                if 'summary' in event:
                    analysis_progress['collection_summary'] = event['summary']

            # 분석 실행 (진행률 콜백 + 구간 전달)
            output_dir = await run_analysis(market, with_dart, progress_callback, period=period, stage_callback=stage_callback, configs=configs)
            analysis_progress['report_url'] = f'/reports/{os.path.basename(output_dir)}/index.html'
            analysis_progress["status"] = "completed"
            analysis_progress["message"] = "분석 완료!"
            analysis_progress["current"] = analysis_progress["total"]
            analysis_progress["current_stock"] = ""
        except Exception as e:
            analysis_progress["status"] = "error"
            analysis_progress["message"] = f"오류: {str(e)}"
        finally:
            analysis_progress["is_running"] = False
            analysis_progress['stage_started_at'] = None

    # 백그라운드에서 분석 실행
    asyncio.create_task(run_background())

    # 진행률 표시 페이지 반환
    return HTMLResponse(_progress_page(market, with_dart, period))


def _split_trading_html(period) -> str:
    """거래일 표기. 휴장일 차이로 국내/해외가 다르면 둘 다 보여준다."""
    if period.markets_differ:
        from analyzers.market_calendar import MARKET_KR, MARKET_US
        return (f'국내 {html_escape(period.trading_label_for(MARKET_KR))} · '
                f'해외 {html_escape(period.trading_label_for(MARKET_US))}')
    return html_escape(period.trading_label)


def _progress_page(market: str, with_dart: bool, period) -> str:
    """분석 진행률 표시 페이지 생성"""
    market_label = {"all": "전체", "domestic": "국내", "foreign": "해외"}[market]
    dart_text = " (DART 포함)" if with_dart else ""
    badge = "지정 구간" if period.is_custom else "기본 구간"
    period_html = (
        '<div class="run-period">'
        f'<span class="run-period-badge">{badge}</span>'
        f'<strong>{html_escape(period.year_week_label)}</strong> · '
        f'{html_escape(period.range_label)} · ' + _split_trading_html(period) + "</div>"
    )
    progress_page = """<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <title>분석 진행 중...</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <link rel="stylesheet" href="/static/theme.css?v=20261101">
    THEME_INIT
    <link rel="stylesheet" href="/static/progress.css">
</head>
<body>
    PROGRESS_NAV
    <main class="container progress-panel">
        <h1>MARKET_LABEL 종목 분석DART_TEXT</h1>
        PERIOD_HTML
        <p id="run-count"></p><a id="run-retry" href="/history#analysis" hidden>분석 설정 열기</a>
        <div class="stock-name" id="stock-name">준비 중...</div>
        <div class="progress-bar">
            <div class="progress-fill" id="progress-fill" style="width: 0%">0%</div>
        </div>
        <div class="status" id="status-row" role="status" aria-live="polite">
            <span class="status-dot" aria-hidden="true"></span>
            <span id="status">분석을 시작합니다...</span>
        </div>
        <p id="stage-timer" role="timer" style="font-size:13px;color:var(--text-secondary);"></p>
        
        <div class="complete" id="complete">
            <p style="font-size: 18px; color: var(--success);">분석 완료!</p>
            <p id="collection-summary" style="margin:12px 0;"></p>
            <a href="/" class="btn btn-primary" id="result-report">주간 리포트 보기</a>
            <a id="result-overview" href="/" class="btn btn-secondary">해당 구간 동향 보기</a>
        </div>
    </main>
    
    <script>
        let completed = false;
        let eventSource;
        
        function updateProgress(data) {
            if (completed) return;
            window.collectionStage = data;
            document.getElementById('run-count').textContent = data.current + ' / ' + data.total + '종목';
            document.getElementById('run-retry').hidden = data.status !== 'error';
            renderStageTime();
            
            const percent = data.total > 0 ? Math.round((data.current / data.total) * 100) : 0;
            document.getElementById('progress-fill').style.width = percent + '%';
            document.getElementById('progress-fill').textContent = percent + '%';
            
            if (data.current_stock) {
                document.getElementById('stock-name').textContent = data.current_stock;
            }
            
            document.getElementById('status').textContent = data.message || '분석 중...';
            
            if (data.status === 'completed' || data.status === 'error') {
                completed = true;
                if (eventSource) eventSource.close();
                var dot = document.querySelector('#status-row .status-dot');
                if (dot) dot.style.display = 'none';
                if (data.status === 'completed') {
                    const summary = data.collection_summary;
                    if (summary) document.getElementById('collection-summary').textContent = '정상 ' + summary.complete + ' · 부분 수집 ' + summary.partial + ' · 실패 ' + summary.failed + '종목 · 수집 시간 초과 ' + (summary.timeouts || 0) + '건';
                    document.getElementById('result-report').href = data.report_url || '/';
                    if (data.report_url) document.getElementById('result-overview').href = '/?report_date=' + encodeURIComponent(data.report_url.split('/')[2]);
                    document.getElementById('complete').style.display = 'block';
                    document.getElementById('stock-name').textContent = '분석 완료!';
                    document.getElementById('progress-fill').style.width = '100%';
                    document.getElementById('progress-fill').textContent = '100%';
                } else {
                    document.getElementById('status').textContent = data.message;
                    document.getElementById('status').style.color = 'var(--danger)';
                }
            }
        }
        
        function renderStageTime() {
            const data = window.collectionStage;
            document.getElementById('stage-timer').textContent = data && data.stage_started_at && data.is_running
                ? Math.max(0, Math.floor(Date.now() / 1000 - data.stage_started_at)) + '초 경과 / 제한 ' + Math.round(data.stage_limit_seconds) + '초' : '';
        }
        setInterval(renderStageTime, 1000);

        // SSE 연결 시도
        function connectSSE() {
            eventSource = new EventSource('/api/progress/stream');
            
            eventSource.onmessage = function(event) {
                try {
                    const data = JSON.parse(event.data);
                    updateProgress(data);
                } catch (e) {
                    console.log('SSE 파싱 오류:', e);
                }
            };
            
            eventSource.onerror = function() {
                console.log('SSE 연결 오류, 폴링으로 전환...');
                eventSource.close();
                if (!completed) {
                    startPolling();
                }
            };
        }
        
        // 폴링 폴백
        function startPolling() {
            const pollInterval = setInterval(async () => {
                if (completed) {
                    clearInterval(pollInterval);
                    return;
                }
                try {
                    const response = await fetch('/api/progress');
                    const data = await response.json();
                    updateProgress(data);
                } catch (e) {
                    console.log('폴링 오류:', e);
                }
            }, 1000);
        }
        
        // SSE 시작
        connectSSE();
        
        // 초기 데이터 즉시 로드
        fetch('/api/progress')
            .then(res => res.json())
            .then(data => updateProgress(data))
            .catch(e => console.log('초기 로드 오류:', e));
        
        // 3초 후 SSE가 아직 연결 안 되면 폴링 시작
        setTimeout(() => {
            if (!completed && (!eventSource || eventSource.readyState !== EventSource.OPEN)) {
                console.log('SSE 연결 실패, 폴링 시작');
                if (eventSource) eventSource.close();
                startPolling();
            }
        }, 3000);
    </script>
    THEME_SWITCH
</body>
</html>"""

    return (progress_page
            .replace('THEME_INIT', THEME_INIT_SCRIPT).replace('THEME_SWITCH', THEME_TOGGLE_SCRIPT)
            .replace('PROGRESS_NAV', navigation('history'))
            .replace("MARKET_LABEL", market_label)
            .replace("DART_TEXT", dart_text)
            .replace("PERIOD_HTML", period_html))


@app.get("/api/run")
async def api_run_analysis(
    with_dart: bool = Query(False),
    start: Optional[str] = None,
    end: Optional[str] = None,
    iso_year: Optional[str] = None,
    iso_week: Optional[str] = None,
    year: Optional[str] = None,
    month: Optional[str] = None,
    week: Optional[str] = None,
):
    """API: 전체 분석 실행"""
    from scripts.run_analysis import run_analysis
    try:
        period = resolve_request_period(
            start=start, end=end, iso_year=iso_year, iso_week=iso_week,
            year=year, month=month, week=week, market="all",
        )
        await run_analysis("all", with_dart, period=period)
        return {"status": "success", "message": "분석 완료"}
    except HTTPException:
        raise
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/api/period/preview")
async def preview_period(
    start: Optional[str] = None,
    end: Optional[str] = None,
    iso_year: Optional[str] = None,
    iso_week: Optional[str] = None,
    year: Optional[str] = None,
    month: Optional[str] = None,
    week: Optional[str] = None,
    market: str = Query("all", regex="^(all|domestic|foreign)$"),
):
    """구간 선택 미리보기 - UI가 실행 전에 실제 구간/거래일을 보여준다"""
    from analyzers.period import resolve_period
    from analyzers.market_calendar import MARKET_KR, MARKET_US

    period_market = MARKET_KR if market == "domestic" else MARKET_US
    period = resolve_request_period(
        start=start, end=end, iso_year=iso_year, iso_week=iso_week,
        year=year, month=month, week=week, market=market,
    )
    if period is None:
        period = resolve_period(market=period_market)
        return {"is_custom": False, **period.to_dict()}
    return {"is_custom": True, **period.to_dict()}


# ========== 종목 관리 API ==========

@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard():
    """종목 관리 대시보드"""
    from server.dashboard import render_dashboard
    return render_dashboard()


@app.get("/api/stocks")
async def get_stocks():
    """전체 종목 목록 조회"""
    return load_stock_config()


@app.get("/api/stocks/domestic")
async def get_domestic_stocks():
    """국내 종목 목록 조회"""
    config = load_stock_config()
    return {"stocks": config["domestic"]}


@app.post("/api/stocks/domestic")
async def add_domestic_stock(stock: DomesticStockRequest):
    """국내 종목 추가"""
    domestic_path = get_config_path("stocks.yaml")
    config = load_config("domestic", CONFIG_DIR)
    
    stocks = config.get("stocks", [])
    for s in stocks:
        if s.get("code") == stock.code:
            raise HTTPException(status_code=400, detail="이미 존재하는 종목입니다.")
    
    new_stock = {"code": stock.code, "name": stock.name, "market": stock.market}
    if stock.type:
        new_stock["type"] = stock.type
    stocks.append(new_stock)
    config["stocks"] = stocks
    
    save_yaml(domestic_path, config)
    
    return {"status": "success", "message": f"{stock.name} 종목이 추가되었습니다.", "stocks": stocks}


@app.delete("/api/stocks/domestic/{code}")
async def delete_domestic_stock(code: str):
    """국내 종목 삭제"""
    domestic_path = get_config_path("stocks.yaml")
    if not os.path.exists(domestic_path):
        raise HTTPException(status_code=404, detail="설정 파일을 찾을 수 없습니다.")
    
    config = load_config("domestic", CONFIG_DIR)
    
    stocks = config.get("stocks", [])
    new_stocks = [s for s in stocks if s.get("code") != code]
    
    if len(new_stocks) == len(stocks):
        raise HTTPException(status_code=404, detail="해당 종목을 찾을 수 없습니다.")
    
    config["stocks"] = new_stocks
    save_yaml(domestic_path, config)
    
    return {"status": "success", "message": "종목이 삭제되었습니다.", "stocks": new_stocks}


@app.put('/api/stocks/domestic/{code}')
async def update_domestic_stock(code: str, stock: DomesticStockRequest):
    if code != stock.code:
        raise HTTPException(status_code=400, detail='종목코드는 변경할 수 없습니다. 새 종목으로 추가하세요.')
    return update_stock_config('domestic', code, stock)


def update_stock_config(market, identifier, stock):
    filename, key, identifier_key = (('stocks.yaml', 'stocks', 'code') if market == 'domestic'
                                      else ('foreign_stocks.yaml', 'foreign_stocks', 'ticker'))
    path = get_config_path(filename)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail='설정 파일을 찾을 수 없습니다.')
    config = load_config(market, CONFIG_DIR)
    for current in config.get(key, []):
        if current.get(identifier_key) == identifier:
            # Preserve unrelated fields from a user's configuration.
            current.update(stock.model_dump(exclude_none=True))
            if stock.type is None:
                current.pop('type', None)
            save_yaml(path, config)
            return {'status': 'success', 'message': '종목 정보가 수정되었습니다.'}
    raise HTTPException(status_code=404, detail='해당 종목을 찾을 수 없습니다.')


@app.get("/api/stocks/foreign")
async def get_foreign_stocks():
    """해외 종목 목록 조회"""
    config = load_stock_config()
    return {"stocks": config["foreign"]}


@app.post("/api/stocks/foreign")
async def add_foreign_stock(stock: ForeignStockRequest):
    """해외 종목 추가"""
    foreign_path = get_config_path("foreign_stocks.yaml")
    config = load_config("foreign", CONFIG_DIR)
    
    stocks = config.get("foreign_stocks", [])
    for s in stocks:
        if s.get("ticker") == stock.ticker:
            raise HTTPException(status_code=400, detail="이미 존재하는 종목입니다.")
    
    new_stock = {"ticker": stock.ticker, "name": stock.name, "market": stock.market, "currency": stock.currency}
    if stock.type:
        new_stock["type"] = stock.type
    stocks.append(new_stock)
    config["foreign_stocks"] = stocks
    
    save_yaml(foreign_path, config)
    
    return {"status": "success", "message": f"{stock.name} 종목이 추가되었습니다.", "stocks": stocks}


@app.delete("/api/stocks/foreign/{ticker}")
async def delete_foreign_stock(ticker: str):
    """해외 종목 삭제"""
    foreign_path = get_config_path("foreign_stocks.yaml")
    if not os.path.exists(foreign_path):
        raise HTTPException(status_code=404, detail="설정 파일을 찾을 수 없습니다.")
    
    config = load_config("foreign", CONFIG_DIR)
    
    stocks = config.get("foreign_stocks", [])
    new_stocks = [s for s in stocks if s.get("ticker") != ticker]
    
    if len(new_stocks) == len(stocks):
        raise HTTPException(status_code=404, detail="해당 종목을 찾을 수 없습니다.")
    
    config["foreign_stocks"] = new_stocks
    save_yaml(foreign_path, config)
    
    return {"status": "success", "message": "종목이 삭제되었습니다.", "stocks": new_stocks}


@app.put('/api/stocks/foreign/{ticker}')
async def update_foreign_stock(ticker: str, stock: ForeignStockRequest):
    if ticker != stock.ticker:
        raise HTTPException(status_code=400, detail='티커는 변경할 수 없습니다. 새 종목으로 추가하세요.')
    return update_stock_config('foreign', ticker, stock)


def foreign_candidates(query):
    import yfinance as yf

    exchanges = {"NMS": "NASDAQ", "NGM": "NASDAQ", "NCM": "NASDAQ", "NYQ": "NYSE", "PCX": "NYSEARCA"}
    results = []
    search = yf.Search(query, max_results=10, news_count=0, lists_count=0, timeout=4)
    if "quotes" not in search.response:
        raise ValueError("해외 검색 응답을 읽을 수 없습니다.")
    for quote in search.quotes:
        if quote.get("quoteType") not in {"EQUITY", "ETF"} or not quote.get("symbol"):
            continue
        exchange = quote.get("exchange", "")
        results.append({"type": "foreign", "ticker": quote["symbol"],
                        "name": quote.get("longname") or quote.get("shortname") or quote["symbol"],
                        "market": exchanges.get(exchange, exchange),
                        "currency": quote.get("currency") or ("USD" if exchange in exchanges else ""),
                        "stock_type": "ETF" if quote["quoteType"] == "ETF" else ""})
    return results


@app.get("/api/stocks/search")
async def search_stocks(q: str = Query(..., min_length=1), market: str = Query("all")):
    from collectors import search_korean_stocks

    query = q.strip()
    if not query:
        return {"results": [], "lookup_failed": False}
    ticker = FOREIGN_ALIASES.get(query.lower(), query.split(":")[0].upper())
    candidates = []
    config = load_stock_config()
    failed = False
    for region, key in (("domestic", "code"), ("foreign", "ticker")):
        if market not in ("all", region):
            continue
        for row in config[region]:
            if query.casefold() in row["name"].casefold() or query.upper() in row[key]:
                candidates.append({**row, "type": region, "stock_type": row.get("type", "")})
        if region == "domestic":
            for row in search_korean_stocks(query):
                candidates.append({**row, "type": region, "currency": "KRW",
                                   "market": "KOSPI" if row["market"] == "ETF" else row["market"],
                                   "stock_type": "ETF" if row["market"] == "ETF" else ""})
        else:
            try:
                candidates.extend(await asyncio.wait_for(asyncio.to_thread(foreign_candidates, ticker), 6))
            except Exception:
                failed = True

    unique = {}
    for item in candidates:
        identifier = item.get("code") or item["ticker"]
        unique.setdefault((item["type"], identifier), item)
    registered = {(region, row.get("code") or row.get("ticker"))
                  for region, rows in config.items() for row in rows}

    def rank(entry):
        (_, identifier), item = entry
        return (identifier not in (query.upper(), ticker), item["name"].casefold() != query.casefold(),
                not item["name"].casefold().startswith(query.casefold()), entry[0] in registered)
    return {"results": [item for _, item in sorted(unique.items(), key=rank)[:10]], "lookup_failed": failed}


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_HOST = "127.0.0.1,tailscale"


def tailscale_ipv4() -> Optional[str]:
    """이 기기의 Tailscale IPv4 주소. Tailscale 이 없거나 꺼져 있으면 None."""
    import subprocess
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    ip = out.stdout.strip().splitlines()[0] if out.returncode == 0 and out.stdout.strip() else ""
    return ip or None


def _is_tailscale_ip(host: str) -> bool:
    import ipaddress
    try:
        return ipaddress.ip_address(host) in ipaddress.ip_network("100.64.0.0/10")
    except ValueError:
        return False


def resolve_hosts(host: str) -> list[str]:
    """쉼표로 구분된 바인드 주소를 해석한다. 'tailscale' 은 Tailscale IP 로 바뀐다."""
    hosts = []
    for item in (h.strip() for h in host.split(",")):
        if not item:
            continue
        if item.lower() == "tailscale":
            ip = tailscale_ipv4()
            if ip is None:
                print("[알림] Tailscale IP 를 찾지 못해 Tailscale 바인드를 건너뜁니다.", flush=True)
                continue
            item = ip
        if item not in hosts:
            hosts.append(item)
    return hosts or ["127.0.0.1"]


def start_server(host: str = DEFAULT_HOST, port: int = 8001):
    """서버 시작

    대시보드에는 인증이 없고 종목 등록·삭제, 수집 실행 같은 변경 API가 있으므로
    기본값은 로컬(127.0.0.1)과 Tailscale IP(본인 tailnet 기기만 접근)에만 바인드한다.
    LAN 전체 공개가 필요할 때만 명시적으로 --host 0.0.0.0 을 지정한다.
    """
    import socket

    hosts = resolve_hosts(host)
    for h in hosts:
        if h not in LOOPBACK_HOSTS and not _is_tailscale_ip(h):
            print(f"[경고] {h}:{port} 에 바인드합니다. 이 서버는 인증이 없어 같은 네트워크의 "
                  "누구나 종목 설정 변경·수집 실행을 할 수 있습니다. 신뢰할 수 있는 네트워크에서만 사용하세요.",
                  flush=True)

    if len(hosts) == 1:
        uvicorn.run(app, host=hosts[0], port=port)
        return

    sockets = []
    for h in hosts:
        family = socket.AF_INET6 if ":" in h else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((h, port))
        sock.set_inheritable(True)
        sockets.append(sock)
        print(f"INFO:     바인드: http://{'[' + h + ']' if family == socket.AF_INET6 else h}:{port}", flush=True)
    uvicorn.Server(uvicorn.Config(app, port=port)).run(sockets=sockets)


if __name__ == "__main__":
    start_server()
