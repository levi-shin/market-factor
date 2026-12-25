import os
import json
import logging
import datetime
import urllib.request
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
import re
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from zoneinfo import ZoneInfo

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

MY_PORTFOLIO_TICKERS = [
    ("NVDA", "엔비디아"),
    ("AAPL", "애플"),
    ("TSLA", "테슬라"),
    ("005930.KS", "삼성전자"),
    ("MSFT", "마이크로소프트"),
    # 2026-06-12 나스닥 상장 완료. 상장 전 임시 표기였던 "SPCX.O" 대신
    # 실제 상장 티커 "SPCX"를 사용해야 Yahoo Finance에서 정상 조회됨.
    ("SPCX", "스페이스X(SPCX)"),
    # Global X Robotics & Artificial Intelligence ETF (나스닥 상장, 티커: BOTZ)
    ("BOTZ", "로보틱스&AI ETF(BOTZ)"),
]

def clean_str(val):
    if not val:
        return ""
    return str(val).strip().strip("[]'\"` ")


# ==========================================
# 로컬 파일 저장 (GitHub 저장소 / Actions 커밋)
# ==========================================
# AWS S3 없이 저장소 안의 JSON/HTML로 관리. Actions가 실행 후 git commit/push.

def data_root():
    override = clean_str(os.environ.get("DATA_ROOT", ""))
    return Path(override) if override else Path(__file__).resolve().parent


def site_base_url():
    """대시보드/리포트 링크의 베이스 URL.

    우선순위: SITE_BASE_URL 환경변수 > 저장소의 CNAME(GitHub Pages 커스텀 도메인).
    CNAME이 있으면 별도 Secret 없이도 Slack 링크가 정상 동작한다.
    """
    env_url = clean_str(os.environ.get("SITE_BASE_URL", "")).rstrip("/")
    if env_url:
        return env_url

    cname = data_root() / "CNAME"
    try:
        host = cname.read_text(encoding="utf-8").strip().splitlines()[0].strip()
    except (OSError, IndexError):
        return ""
    if not host or "/" in host or " " in host:
        return ""
    return f"https://{host}"


def briefings_path():
    return data_root() / "briefings.json"


def legacy_briefings_path():
    return data_root() / "history.json"


def reports_index_path():
    return data_root() / "reports.json"


def dashboard_url(path=""):
    base = site_base_url()
    if not base:
        return path or "index.html"
    return f"{base}/{path.lstrip('/')}" if path else base


def _report_entry_from_key(report_key, title_word, period_label, date_range, headline):
    """reports.json에 넣을 한 줄 레코드."""
    kind = "monthly" if "monthly" in report_key or title_word == "월간" else "weekly"
    return {
        "type": kind,
        "id": period_label,
        "path": report_key,
        "title": f"{title_word} 마켓 리포트",
        "dateRange": date_range,
        "headline": headline or "",
        "generatedAt": now_kst().isoformat(),
    }


def upsert_reports_index(report_key, title_word, period_label, date_range, headline):
    """리포트 저장 후 목록 인덱스를 갱신. GitHub Pages는 디렉터리 리스팅이
    없어서, 프론트가 읽을 수 있는 reports.json을 따로 유지한다."""
    path = reports_index_path()
    try:
        entries = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        if not isinstance(entries, list):
            entries = []
    except Exception:
        entries = []

    entry = _report_entry_from_key(report_key, title_word, period_label, date_range, headline)
    entries = [e for e in entries if e.get("path") != report_key and e.get("id") != period_label]
    entries.append(entry)
    # 최신순. id가 ISO week/month라 문자열 정렬로도 대체로 맞지만 generatedAt 우선.
    entries.sort(key=lambda e: e.get("generatedAt") or e.get("id") or "", reverse=True)
    save_json_file("reports.json", entries)
    logger.info(f"reports.json 갱신: {len(entries)}건 (최신 {entry['id']})")
    return entries


def rebuild_reports_index_from_files():
    """reports/ 안의 HTML을 스캔해 reports.json을 다시 만든다.
    이미 있는 리포트에 목록만 붙일 때 사용."""
    reports_dir = data_root() / "reports"
    if not reports_dir.exists():
        save_json_file("reports.json", [])
        return []

    existing = {}
    idx_path = reports_index_path()
    if idx_path.exists():
        try:
            for e in json.loads(idx_path.read_text(encoding="utf-8")):
                if isinstance(e, dict) and e.get("path"):
                    existing[e["path"]] = e
        except Exception:
            pass

    entries = []
    for html in sorted(reports_dir.glob("*.html")):
        report_key = f"reports/{html.name}"
        stem = html.stem  # 2026-W36 or 2026-09-monthly
        if stem.endswith("-monthly"):
            title_word, period_label, kind = "월간", stem.replace("-monthly", ""), "monthly"
        else:
            title_word, period_label, kind = "주간", stem, "weekly"

        date_range, headline = "", ""
        try:
            text = html.read_text(encoding="utf-8")
            # <div class="eyebrow">주간 마켓 리포트 · 2026-08-31 ~ 2026-09-04</div>
            m = re.search(r'class="eyebrow">[^·]*·\s*([^<]+)</div>', text)
            if m:
                date_range = m.group(1).strip()
            m = re.search(r'class="headline">([^<]+)</div>', text)
            if m:
                headline = m.group(1).strip()
        except Exception:
            pass

        prev = existing.get(report_key, {})
        entries.append({
            "type": kind,
            "id": period_label if kind == "weekly" else f"{period_label}-monthly",
            "path": report_key,
            "title": f"{title_word} 마켓 리포트",
            "dateRange": date_range or prev.get("dateRange", ""),
            "headline": headline or prev.get("headline", ""),
            "generatedAt": prev.get("generatedAt") or now_kst().isoformat(),
        })

    entries.sort(key=lambda e: e.get("generatedAt") or e.get("id") or "", reverse=True)
    save_json_file("reports.json", entries)
    logger.info(f"reports.json 재구성: {len(entries)}건")
    return entries


def _atomic_write(target, content, encoding="utf-8"):
    # 같은 디렉터리에 .tmp로 쓴 뒤 os.replace로 교체한다.
    # 쓰는 도중 프로세스가 죽어도 원본이 깨지지 않음 (replace는 원자적).
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    try:
        with open(tmp, "w", encoding=encoding) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def save_json_file(rel_path, payload):
    target = data_root() / rel_path
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    # 교체 직전에 다시 파싱해서 깨진 JSON을 절대 남기지 않는다.
    json.loads(content)
    _atomic_write(target, content)
    return str(target.relative_to(data_root()))


def save_text_file(rel_path, content, encoding="utf-8"):
    target = data_root() / rel_path
    _atomic_write(target, content, encoding=encoding)
    return str(target.relative_to(data_root()))


def http_get(url, headers=None, timeout=8):
    url = clean_str(url)
    req_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read().decode('utf-8', errors='ignore')

def http_post_json(url, payload, headers=None, timeout=30):
    # NOTE: url은 clean_str()으로 정제하지 않음.
    # clean_str은 문자열 양끝의 [ ] ' " ` 를 제거하는데, 정상적인 URL 끝에
    # 우연히 그런 문자가 오는 경우는 없어야 하지만, 혹시라도 마크다운 링크
    # 형태([...](...))가 실수로 섞여 들어오면 이 정제로는 못 잡아내고
    # 오히려 문제를 숨길 수 있어 여기서는 순수 문자열 그대로 사용.
    data = json.dumps(payload).encode('utf-8')
    req_headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    if headers:
        req_headers.update(headers)

    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.read().decode('utf-8')
    except urllib.error.HTTPError as e:
        # 에러 응답 바디를 로그로 남겨야 원인(잘못된 URL, 모델명, API 키 등)을
        # 바로 파악할 수 있음. 기존 코드는 이 바디를 그냥 버렸었음.
        try:
            err_body = e.read().decode('utf-8', errors='ignore')
        except Exception:
            err_body = "(에러 바디 읽기 실패)"
        logger.error(f"HTTP {e.code} 에러 응답 (url={url}): {err_body}")
        raise

def get_weather():
    try:
        url = "https://api.open-meteo.com/v1/forecast?latitude=37.5665&longitude=126.9780&current=temperature_2m,relative_humidity_2m,apparent_temperature,precipitation&timezone=Asia%2FSeoul"
        res = json.loads(http_get(url, timeout=5))
        curr = res.get("current", {})
        temp = curr.get("temperature_2m")
        feel = curr.get("apparent_temperature")
        humidity = curr.get("relative_humidity_2m")
        precip = curr.get("precipitation", 0)
        status = "비 🌧️" if precip > 0 else "맑음/구름 🌤️"
        return f"{status} {temp}℃ (체감 {feel}℃, 습도 {humidity}%)", {"temp": temp, "humidity": humidity}
    except Exception as e:
        logger.error(f"Weather error: {e}")
        return "데이터 수집 지연", {}

def get_gasoline_prices():
    raw_data = {"gasoline": None, "premium_gasoline": None, "diesel": None}
    diff_data = {"gasoline": 0.0, "premium_gasoline": 0.0, "diesel": 0.0}
    try:
        url = "http://www.opinet.co.kr/api/avgAllPrice.do?out=xml&certkey=14nKCwjg75XwwfdWbvTqu5nssp4MRNr1y3ei1vQ2Rk"
        xml_data = http_get(url, timeout=6)
        root = ET.fromstring(xml_data)
        code_map = {"B027": "gasoline", "B034": "premium_gasoline", "D047": "diesel"}
        name_map = {"B027": "전국 평균 일반휘발유", "B034": "전국 평균 고급휘발유", "D047": "전국 평균 자동차용경유"}
        results = {}
        for oil in root.findall(".//OIL"):
            prodcd = oil.findtext("PRODCD", "").strip()
            if prodcd in code_map:
                price = float(oil.findtext("PRICE", "0").replace(",", ""))
                diff = float(oil.findtext("DIFF", "0").strip().replace("+", "").replace(",", ""))
                sign = "+" if diff > 0 else ""
                results[prodcd] = f"• {name_map[prodcd]}: {price:,.2f}원/L ({sign}{diff:,.2f}원)"
                raw_data[code_map[prodcd]] = price
                diff_data[code_map[prodcd]] = diff
        text = "\n".join([results[k] for k in ["B027", "B034", "D047"] if k in results])
        return text, raw_data, diff_data
    except Exception as e:
        logger.error(f"Opinet error: {e}")
        return "• 전국 평균 유가: 데이터 수집 지연", raw_data, diff_data

# get_market_data()와, 나중에 pct 재계산 후 텍스트를 다시 조립하는
# build_market_text()가 같은 순서/이름을 써야 하므로 모듈 상수로 분리.
MARKET_ITEMS = [
    ("KRW=X", "달러/원 환율", "usdkrw"),
    ("USFOMC=ECIX", "미국 기준금리", "us_base"),
    ("KROCRT=ECIX", "한국 기준금리", "kr_base"),
    ("^TNX", "미국 10년물 국채금리", "us10y"),
    ("KR10YT=RR", "한국 10년물 국채금리", "kr10y"),
    ("^GSPC", "S&P 500", "sp500"),
    ("^IXIC", "나스닥", "nasdaq"),
    ("^KS11", "코스피 (마감)", "kospi"),
    ("GC=F", "국제 금 (온스)", "gold_intl"),
    ("CL=F", "WTI 국제유가 (배럴)", "wti"),
    ("HG=F", "구리 (파운드)", "copper"),
]


def _parse_naver_number(val):
    if val is None:
        return None
    try:
        return float(str(val).replace(",", "").replace("%", "").replace("+", "").strip())
    except (TypeError, ValueError):
        return None


def get_naver_kr_stock(code):
    """국내 주식 실시간/당일 시세. Yahoo ^KS/.KS는 장중에 전일 종가에 멈추는 경우가 있다."""
    url = f"https://m.stock.naver.com/api/stock/{code}/basic"
    headers = {"Referer": "https://m.stock.naver.com/"}
    res = json.loads(http_get(url, headers=headers, timeout=5))
    curr = _parse_naver_number(res.get("closePrice") or res.get("tradePrice"))
    pct = _parse_naver_number(res.get("fluctuationsRatio"))
    prev_diff = _parse_naver_number(res.get("compareToPreviousClosePrice"))
    if curr is None:
        return None, None
    if pct is None and prev_diff is not None and curr - prev_diff:
        prev = curr - prev_diff
        if prev:
            pct = prev_diff / prev * 100
    return curr, (pct if pct is not None else 0.0)


def get_naver_kr_index(index_code="KOSPI"):
    """국내 지수. Yahoo ^KS11은 장중에도 전일 종가만 주는 경우가 있다 (2026-09-08 관측)."""
    url = f"https://m.stock.naver.com/api/index/{index_code}/basic"
    headers = {"Referer": "https://m.stock.naver.com/"}
    res = json.loads(http_get(url, headers=headers, timeout=5))
    curr = _parse_naver_number(res.get("closePrice") or res.get("tradePrice"))
    pct = _parse_naver_number(res.get("fluctuationsRatio"))
    prev_diff = _parse_naver_number(res.get("compareToPreviousClosePrice"))
    status = res.get("marketStatus")
    if curr is None:
        return None, None, status
    if pct is None and prev_diff is not None:
        prev = curr - prev_diff
        if prev:
            pct = prev_diff / prev * 100
    return curr, (pct if pct is not None else 0.0), status


def get_naver_bond_yield(reuters_code):
    """국채 금리(네이버 마켓인덱스). 예: KR10YT=RR(한국 10년), US10YT=RR(미국 10년)."""
    url = f"https://api.stock.naver.com/marketindex/bond/{reuters_code}"
    headers = {"Referer": "https://m.stock.naver.com/marketindex"}
    res = json.loads(http_get(url, headers=headers, timeout=5))
    curr = _parse_naver_number(res.get("closePrice"))
    pct = _parse_naver_number(res.get("fluctuationsRatio"))
    if curr is None:
        return None, None
    return curr, (pct if pct is not None else 0.0)


def get_naver_standard_interest(reuters_code="KROCRT=ECIX"):
    """각국 기준금리(네이버 standardInterest).
    한국은행=KROCRT=ECIX, 연준(미국)=USFOMC=ECIX.
    """
    url = "https://m.stock.naver.com/front-api/marketIndex/majors"
    headers = {"Referer": "https://m.stock.naver.com/marketindex"}
    res = json.loads(http_get(url, headers=headers, timeout=5))
    items = (res.get("result") or {}).get("standardInterest") or []
    for it in items:
        if it.get("reutersCode") == reuters_code:
            curr = _parse_naver_number(it.get("closePrice"))
            # 기준금리는 회의 때만 바뀌어 fluctuationsRatio가 "-"인 경우가 많음
            pct = _parse_naver_number(it.get("fluctuationsRatio"))
            if curr is None:
                return None, None
            return curr, pct
    return None, None


POLICY_RATE_KEYS = ("us_base", "kr_base")
POLICY_RATE_LABELS = {
    "us_base": "미국 기준금리",
    "kr_base": "한국 기준금리",
}


def detect_policy_rate_changes(numeric_data, prev_record=None):
    """직전 브리핑 대비 기준금리 변동 목록.
    반환: [{"key","label","prev","curr","delta_bp"}, ...]
    """
    prev_record = prev_record if prev_record is not None else get_previous_snapshot()
    prev_metrics = (prev_record or {}).get("metrics") or {}
    changes = []
    for key in POLICY_RATE_KEYS:
        curr = numeric_data.get(key)
        prev = prev_metrics.get(key)
        if curr is None or prev is None:
            continue
        if abs(float(curr) - float(prev)) < 1e-9:
            continue
        delta_bp = round((float(curr) - float(prev)) * 100)
        changes.append({
            "key": key,
            "label": POLICY_RATE_LABELS.get(key, key),
            "prev": float(prev),
            "curr": float(curr),
            "delta_bp": delta_bp,
        })
    return changes


def _policy_rate_prefix(subject, curr, prev):
    """기준금리는 매일 거래되지 않으므로 '마감/등락%' 문구 대신 동결·인상·인하로 표기."""
    if curr is None:
        return ""
    curr_s = f"{curr:.2f}%"
    if prev is None:
        return f"{subject} 현재 {curr_s}입니다. "
    if abs(float(curr) - float(prev)) < 1e-9:
        return f"{subject} {curr_s}로 유지(동결) 중입니다. "
    direction = "인상" if float(curr) > float(prev) else "인하"
    bp = abs(round((float(curr) - float(prev)) * 100))
    return (
        f"{subject} {float(prev):.2f}%에서 {curr_s}로 "
        f"{bp}bp {direction}되었습니다. "
    )


def get_stock_price_any(symbol, name):
    # 국내 지수/종목은 네이버를 먼저 본다.
    # 2026-09-08: Yahoo ^KS11·005930.KS가 전일 종가(6995.39 / 270000)에 멈춰
    # 장중 실제 시세(코스피 7074, 삼성 272750)와 어긋나 등락이 전부 0%가 됐다.
    if symbol == "^KS11" or "코스피" in name:
        try:
            curr, pct, status = get_naver_kr_index("KOSPI")
            if curr is not None:
                logger.info(f"코스피 네이버 시세: {curr} ({pct:+.2f}%) status={status}")
                return f"• {name}: {curr:,.2f} ({pct:+.2f}%)", curr, pct
        except Exception as e:
            logger.warning(f"코스피 네이버 조회 실패, Yahoo 폴백: {e}")

    if symbol.endswith(".KS"):
        code = symbol.replace(".KS", "")
        try:
            curr, pct = get_naver_kr_stock(code)
            if curr is not None:
                logger.info(f"{name} 네이버 시세: {curr} ({pct:+.2f}%)")
                return f"• {name}: {curr:,.2f} ({pct:+.2f}%)", curr, pct
        except Exception as e:
            logger.warning(f"{name} 네이버 조회 실패, Yahoo 폴백: {e}")

    # 기준금리 (한국은행 등) — 네이버 standardInterest
    if symbol.endswith("=ECIX"):
        try:
            curr, pct = get_naver_standard_interest(symbol)
            if curr is not None:
                pct_s = f" ({pct:+.2f}%)" if pct is not None else ""
                logger.info(f"{name} 네이버 기준금리: {curr}{pct_s}")
                return f"• {name}: {curr:,.2f}%{pct_s}", curr, pct
        except Exception as e:
            logger.warning(f"{name} 네이버 기준금리 조회 실패: {e}")

    # 국채 금리(한국/미국 등) — Yahoo 폴백 전에 네이버 마켓인덱스 우선
    if symbol.endswith("=RR"):
        try:
            curr, pct = get_naver_bond_yield(symbol)
            if curr is not None:
                logger.info(f"{name} 네이버 국채금리: {curr} ({pct:+.2f}%)")
                return f"• {name}: {curr:,.2f}% ({pct:+.2f}%)", curr, pct
        except Exception as e:
            logger.warning(f"{name} 네이버 국채금리 조회 실패: {e}")

    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=2d"
        data = json.loads(http_get(url, timeout=4))
        meta = data['chart']['result'][0]['meta']
        curr = meta.get('regularMarketPrice')
        prev = meta.get('chartPreviousClose') or meta.get('previousClose')
        if curr is not None and prev is not None and prev != 0:
            pct = ((curr - prev) / prev) * 100
            unit = "%" if "금리" in name else ""
            is_usd = (".KS" not in symbol and "KRW" not in symbol and "코스피" not in name and "금리" not in name)
            currency_symbol = "$" if is_usd else ""
            return f"• {name}: {currency_symbol}{curr:,.2f}{unit} ({pct:+.2f}%)", curr, pct
        elif curr is not None:
            return f"• {name}: {curr:,.2f}", curr, None
    except Exception:
        pass

    try:
        clean_sym = symbol.replace(".O", "").replace(".N", "")
        url = f"https://m.stock.naver.com/api/stock/{clean_sym}.O/integration"
        headers = {"Referer": "https://m.stock.naver.com/"}
        res = json.loads(http_get(url, headers=headers, timeout=4))
        deal_trend = res.get("dealTrendInfos", [{}])[0]
        close_price = deal_trend.get("closePrice") or res.get("totalInfos", [{}])[0].get("closePrice")
        rate = deal_trend.get("fluctuationsRatio") or res.get("totalInfos", [{}])[0].get("fluctuationsRatio")
        if close_price:
            curr = float(str(close_price).replace(",", ""))
            pct = float(str(rate).replace(",", "").replace("%", "")) if rate else None
            pct_s = f" ({pct:+.2f}%)" if pct is not None else ""
            return f"• {name}: ${curr:,.2f}{pct_s}", curr, pct
    except Exception:
        pass

    return f"• {name}: 데이터 수집 지연", None, None

def get_portfolio_data():
    # 기존: 6개 티커를 하나씩 순차 호출 (최악의 경우 티커당 최대 8초 x 6 = 48초).
    # 병렬로 바꿔서 전체 소요 시간을 "가장 느린 티커 1개" 수준으로 줄임.
    lines_map = {}
    data_map = {}
    with ThreadPoolExecutor(max_workers=len(MY_PORTFOLIO_TICKERS)) as executor:
        future_to_sym = {
            executor.submit(get_stock_price_any, sym, name): (sym, name)
            for sym, name in MY_PORTFOLIO_TICKERS
        }
        for future in as_completed(future_to_sym):
            sym, name = future_to_sym[future]
            try:
                text, val, pct = future.result()
            except Exception as e:
                logger.error(f"포트폴리오 조회 실패 ({sym}): {e}")
                text, val, pct = f"• {name}: 데이터 수집 지연", None, None
            lines_map[sym] = text
            data_map[sym] = {"name": name, "price": val, "change_rate": pct}

    # 원래 순서(MY_PORTFOLIO_TICKERS 순)를 유지해서 텍스트 조립
    lines = [lines_map[sym] for sym, _ in MY_PORTFOLIO_TICKERS]
    return "\n".join(lines), data_map

def get_market_data():
    items = MARKET_ITEMS
    fx_rate = 1369.6
    try:
        fx_data = json.loads(http_get("https://query1.finance.yahoo.com/v8/finance/chart/KRW=X?interval=1d&range=1d", timeout=4))
        fx_rate = fx_data['chart']['result'][0]['meta'].get('regularMarketPrice', 1369.6)
    except Exception:
        pass

    # 8개 티커를 병렬 조회 (순차 대비 최대 8배 가까이 단축).
    fetched = {}  # key -> (text, val, pct)
    with ThreadPoolExecutor(max_workers=len(items)) as executor:
        future_to_item = {
            executor.submit(get_stock_price_any, sym, name): (sym, name, key)
            for sym, name, key in items
        }
        for future in as_completed(future_to_item):
            sym, name, key = future_to_item[future]
            try:
                text, val, pct = future.result()
            except Exception as e:
                logger.error(f"시장 지표 조회 실패 ({key}): {e}")
                text, val, pct = f"• {name}: 데이터 수집 지연", None, None
            fetched[key] = (text, val, pct)

    # 비트코인/국내 금은 위 티커 값(kospi 다음, 국제 금 다음)에 의존하므로
    # 병렬 조회 완료 후 순서대로 조립. 원래 코드의 출력 순서를 그대로 유지.
    results = []
    numeric_data = {}
    pct_data = {}
    for sym, name, key in items:
        text, val, pct = fetched[key]
        results.append(text)
        numeric_data[key] = val
        pct_data[key] = pct
        if key == "kospi":
            try:
                upbit_data = json.loads(http_get("https://api.upbit.com/v1/ticker?markets=KRW-BTC", timeout=4))
                btc_price = upbit_data[0]['trade_price']
                btc_change = upbit_data[0]['signed_change_rate'] * 100
                results.append(f"• 비트코인 (원화): {btc_price:,.2f} ({btc_change:+.2f}%)")
                numeric_data["btc"] = btc_price
                pct_data["btc"] = btc_change
            except Exception:
                pass
        elif key == "gold_intl":
            try:
                if val:
                    curr_g = (val * fx_rate) / 31.1035
                    pct_g = pct if pct is not None else 0.0
                    results.append(f"• 국제 금 원화환산 (1g): {curr_g:,.2f} ({pct_g:+.2f}%)")
                    numeric_data["gold_kr"] = round(curr_g, 2)
                    pct_data["gold_kr"] = pct_g
            except Exception:
                pass
    return "\n".join(results), numeric_data, pct_data

def get_fear_and_greed():
    """CNN Fear & Greed Index.

    예전에는 UA가 빈약해 CNN이 HTTP 418로 막고, except에서 무조건
    50점(중립)을 돌려줘서 Slack·리포트 차트가 전부 평평해졌다.
    브라우저와 비슷한 Referer/UA를 붙이고, 실패 시 가짜 50을 쓰지 않는다.
    """
    url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json,text/plain,*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://edition.cnn.com/markets/fear-and-greed",
        "Origin": "https://edition.cnn.com",
    }
    try:
        res = json.loads(http_get(url, headers=headers, timeout=8))
        score = round(float(res["fear_and_greed"]["score"]))
        rating = str(res["fear_and_greed"].get("rating") or "").lower()
        rating_kor = {
            "extreme fear": "극단적 공포 😱",
            "fear": "공포 😨",
            "neutral": "중립 😐",
            "greed": "탐욕 🤑",
            "extreme greed": "극단적 탐욕 🚀",
        }.get(rating, rating or "알 수 없음")
        logger.info(f"CNN 공포·탐욕 지수: {score} ({rating})")
        return f"{score}점 ({rating_kor})", score
    except Exception as e:
        logger.warning(f"CNN 공포·탐욕 지수 조회 실패 (가짜 50 사용 안 함): {e}")
        return "수집 실패", None

def get_news_headlines():
    # 기존: 제목 문자열만 반환.
    # 변경: evidence(근거) 저장을 위해 title 외에 url/발행시각도 같이 파싱해서
    # {"title":..., "url":..., "publishedAt":...} 형태의 딕셔너리 리스트로 반환.
    # 새로운 외부 API를 추가한 게 아니라, 이미 쓰던 한경 RSS 피드에서
    # 지금까지 버리고 있던 <link>/<pubDate> 태그를 추가로 읽는 것뿐임.
    try:
        xml_data = http_get("https://www.hankyung.com/feed/finance", timeout=6)
        root = ET.fromstring(xml_data)
        items = root.findall('.//item')[:6]
        headlines = []
        for item in items:
            title_el = item.find('title')
            if title_el is None or not title_el.text:
                continue
            link_el = item.find('link')
            pubdate_el = item.find('pubDate')
            headlines.append({
                "title": title_el.text.strip(),
                "url": clean_str(link_el.text) if link_el is not None and link_el.text else None,
                "publishedAt": pubdate_el.text.strip() if pubdate_el is not None and pubdate_el.text else None,
            })
        if headlines:
            return headlines
    except Exception as e:
        logger.error(f"뉴스 수집 오류: {e}")
    return [{"title": "글로벌 증시 및 금융 시장 주요 뉴스 수집 중", "url": None, "publishedAt": None}]

# ==========================================
# 3. Gemini 인과관계 심층 분석
# ==========================================

# ⚠️ 모델 세대교체 이력:
#   gemini-1.5-flash  -> 완전 셧다운 (404)
#   gemini-2.5-flash   -> 신규 사용자 대상 차단 (404, "no longer available to new users")
#   현재 GA(정식) 모델: gemini-3.6-flash, gemini-3.7-flash
#   generateContent API 자체는 아직 legacy로 지원되므로 엔드포인트는 그대로 두고
#   모델명만 최신으로 교체. 구글이 몇 달 간격으로 모델을 계속 갈아치우고 있어서,
#   1순위 모델이 또 막혀도 자동으로 다음 후보로 넘어가도록 폴백 리스트를 둠.
#
# 주의: os.environ.get(key, default)는 환경변수가 "아예 없을 때"만 default를
# 씀. 환경변수 GEMINI_MODEL을 빈 값("")으로 만들어두면 default가 무시되고
# 빈 문자열이 그대로 쓰여서 "models/:generateContent" 같은 깨진 URL이 됨.
# 그래서 clean_str() 결과가 빈 문자열이면 명시적으로 버리도록 처리.
_env_model = clean_str(os.environ.get("GEMINI_MODEL", ""))
# Google AI Studio(API 키) 기준 후보. 수요 폭주(503) 시 같은 모델에 붙잡지 않고
# 다음 후보로 빨리 넘기기 위해 다양하게 둠.
# 2026-09 기준 generateContent에서 살아있는 모델만 둔다.
# gemini-2.5-flash / 2.0-flash는 404(no longer available)라 제거함.
# lite를 앞에: 3.8/3.7/3.6 flash가 동시에 503일 때가 많음 (2026-10-06 장마감).
# gemini-2.5-flash-lite는 404(→ 3.5-flash-lite로 이전)라 쓰지 않음.
_DEFAULT_GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-flash-latest",
]
GEMINI_MODEL_FALLBACKS = []
for m in ([_env_model] if _env_model else []) + _DEFAULT_GEMINI_MODELS:
    if m and m not in GEMINI_MODEL_FALLBACKS:
        GEMINI_MODEL_FALLBACKS.append(m)
if not GEMINI_MODEL_FALLBACKS:
    GEMINI_MODEL_FALLBACKS = list(_DEFAULT_GEMINI_MODELS)

# ⚠️ 핵심 버그 수정: Gemini가 "실제 데이터를 봐라"는 지시문만으로는 숫자를
# 새로 지어내는 경우가 있었음 (예: 513.53 -> 507.29인데 "+0.44% 상승"이라고
# 답함 - 예시 템플릿 복사가 아니라 아예 새로운 오답을 만든 케이스).
# 그래서 Gemini에겐 "원인/영향" 서술만 맡기고, 등락 방향과 %/가격은 우리
# 코드가 직접 계산해서 각 항목 문장 맨 앞에 붙인다. 이러면 숫자가 틀릴
# 방법 자체가 없어짐 (LLM이 숫자를 아예 안 씀).

def _direction_word(pct):
    """등락 방향어. 표시 단위(+.2f%)로 0.00%면 상승/하락이 아니라 동일(보합).

    예전: `pct >= 0` → 0.0도 "상승"이 되어
    "전 거래일 대비 +0.00% 상승한 …"처럼 모순 문장이 나왔다.
    """
    if pct is None:
        return "동일"
    try:
        val = float(pct)
    except (TypeError, ValueError):
        return "동일"
    # 화면에는 +.2f%로 반올림되므로 |pct| < 0.005 → "+0.00%"/"-0.00%"
    if abs(val) < 0.005:
        return "동일"
    return "상승" if val > 0 else "하락"


def _pct_str(pct):
    if pct is None:
        return "변동 없음"
    try:
        val = float(pct)
    except (TypeError, ValueError):
        return "변동 없음"
    if abs(val) < 0.005:
        return "0.00%"
    return f"{val:+.2f}%"


def _fmt_num(value, decimals=1):
    return f"{value:,.{decimals}f}" if value is not None else "N/A"


# 미국 주식·지수 현금장 휴장일 (NYSE/Nasdaq). 관측일(observed) 포함.
# ⚠️ 매년 갱신 필요.
US_EQUITY_HOLIDAYS_2026 = {
    "2026-01-01": "신정",
    "2026-01-19": "마틴 루터 킹 데이",
    "2026-02-16": "프레지던츠 데이",
    "2026-04-03": "성금요일",
    "2026-05-25": "메모리얼 데이",
    "2026-06-19": "준틴스",
    "2026-07-03": "독립기념일(관측)",  # 7/4 토 → 7/3 금 휴장
    "2026-09-07": "노동절",
    "2026-11-26": "추수감사절",
    "2026-12-25": "크리스마스",
}

US_EQUITY_HOLIDAYS_2027 = {
    "2027-01-01": "신정",
    "2027-01-18": "마틴 루터 킹 데이",
    "2027-02-15": "프레지던츠 데이",
    "2027-04-02": "성금요일",
    "2027-05-31": "메모리얼 데이",
    "2027-06-18": "준틴스(관측)",
    "2027-07-05": "독립기념일(관측)",
    "2027-09-06": "노동절",
    "2027-11-25": "추수감사절",
    "2027-12-24": "크리스마스(관측)",
}

US_EQUITY_MACRO_KEYS = {"nasdaq", "sp500"}
US_EQUITY_STOCK_SYMS = {"NVDA", "AAPL", "TSLA", "MSFT", "SPCX", "BOTZ"}
KRX_MACRO_KEYS = {"kospi"}
KRX_STOCK_SYMS = {"005930.KS"}

KRX_HOLIDAYS_2026 = {
    "2026-01-01", "2026-02-16", "2026-02-17", "2026-02-18",
    "2026-03-02", "2026-03-03", "2026-05-05", "2026-05-24",
    "2026-06-06", "2026-08-15", "2026-09-24", "2026-09-25",
    "2026-09-26", "2026-10-03", "2026-10-05", "2026-10-09", "2026-12-25", "2026-12-31",
}
# ⚠️ 매년 갱신 필요 (한국거래소 공식 휴장일 공지 기준)


def _us_holiday_name(day):
    key = day.isoformat()
    for year_map in (US_EQUITY_HOLIDAYS_2026, US_EQUITY_HOLIDAYS_2027):
        if key in year_map:
            return year_map[key]
    return None


def is_us_equity_trading_day(day):
    if day.weekday() >= 5:
        return False
    return _us_holiday_name(day) is None


def previous_us_equity_trading_day(day):
    d = day - datetime.timedelta(days=1)
    while not is_us_equity_trading_day(d):
        d -= datetime.timedelta(days=1)
    return d


def describe_us_equity_session(now=None):
    """미국 주식·지수 현금장 상태.

    Returns dict:
      live: 정규장 중이면 True
      asof: 시세 기준일 (date)
      note: 사람용 한 줄 (휴장/미개장/종가 안내)
      short: Slack 등 짧은 표기
    """
    now = now or now_kst()
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=9)))
    et = now.astimezone(ZoneInfo("America/New_York"))
    et_date = et.date()
    minutes = et.hour * 60 + et.minute
    open_m, close_m = 9 * 60 + 30, 16 * 60

    if not is_us_equity_trading_day(et_date):
        asof = previous_us_equity_trading_day(et_date)
        holiday = _us_holiday_name(et_date)
        if et_date.weekday() >= 5:
            why = "주말 휴장"
        elif holiday:
            why = f"휴장({holiday})"
        else:
            why = "휴장"
        note = (
            f"오늘(ET {et_date.strftime('%m/%d')}) 미국 현금장 {why} — "
            f"아래 수치는 직전 거래일 {asof.strftime('%m/%d')} 종가"
        )
        short = f"미국장 {why} · {asof.strftime('%m/%d')} 종가"
        return {"live": False, "asof": asof, "note": note, "short": short, "why": why}

    if minutes < open_m:
        asof = previous_us_equity_trading_day(et_date)
        note = (
            f"미국 현금장 개장 전(ET) — "
            f"아래 수치는 직전 거래일 {asof.strftime('%m/%d')} 종가"
        )
        short = f"미국장 개장 전 · {asof.strftime('%m/%d')} 종가"
        return {"live": False, "asof": asof, "note": note, "short": short, "why": "개장 전"}

    asof = et_date
    if minutes >= close_m:
        note = f"미국 현금장 정규장 종료 — {asof.strftime('%m/%d')} 종가"
        short = f"미국장 {asof.strftime('%m/%d')} 종가"
        return {"live": False, "asof": asof, "note": note, "short": short, "why": "정규장 종료"}

    note = f"미국 현금장 정규장 중 — {asof.strftime('%m/%d')} 시세"
    short = f"미국장 {asof.strftime('%m/%d')} 장중"
    return {"live": True, "asof": asof, "note": note, "short": short, "why": "정규장"}


def is_krx_trading_day(day):
    if day.weekday() >= 5:
        return False
    return day.strftime("%Y-%m-%d") not in KRX_HOLIDAYS_2026


def previous_krx_trading_day(day):
    d = day - datetime.timedelta(days=1)
    while not is_krx_trading_day(d):
        d -= datetime.timedelta(days=1)
    return d


def describe_kr_equity_session(now=None, analysis_type="morning"):
    """국내 증시 현금장 상태 (코스피·국내 종목)."""
    now = now or now_kst()
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=9)))
    kst_date = now.date()
    minutes = now.hour * 60 + now.minute
    open_m, close_m = 9 * 60, 15 * 60 + 30

    if not is_krx_trading_day(kst_date):
        asof = previous_krx_trading_day(kst_date)
        why = "주말 휴장" if kst_date.weekday() >= 5 else "휴장(대체공휴일·공휴일)"
        note = (
            f"오늘(KST {kst_date.strftime('%m/%d')}) 국내 증시 {why} — "
            f"아래 수치는 직전 거래일 {asof.strftime('%m/%d')} 종가"
        )
        short = f"국내장 {why} · {asof.strftime('%m/%d')} 종가"
        return {
            "live": False,
            "asof": asof,
            "note": note,
            "short": short,
            "why": why,
            "holiday_closed": True,
        }

    if analysis_type == "morning" or minutes < open_m:
        asof = previous_krx_trading_day(kst_date)
        note = f"국내 증시 개장 전 — 직전 거래일 {asof.strftime('%m/%d')} 종가"
        short = f"국내장 개장 전 · {asof.strftime('%m/%d')} 종가"
        return {
            "live": False,
            "asof": asof,
            "note": note,
            "short": short,
            "why": "개장 전",
            "holiday_closed": False,
        }

    asof = kst_date
    if analysis_type == "close" and minutes >= close_m:
        note = f"국내 증시 정규장 종료 — {asof.strftime('%m/%d')} 종가"
        short = f"국내장 {asof.strftime('%m/%d')} 종가"
        return {
            "live": False,
            "asof": asof,
            "note": note,
            "short": short,
            "why": "정규장 종료",
            "holiday_closed": False,
        }

    note = f"국내 증시 정규장 중 — {asof.strftime('%m/%d')} 시세"
    short = f"국내장 {asof.strftime('%m/%d')} 장중"
    return {"live": True, "asof": asof, "note": note, "short": short, "why": "정규장", "holiday_closed": False}


def estimate_metrics_asof(analysis_type, kst_now=None):
    """항목별 시세 기준일(asof). 휴장·개장 전에는 직전 거래일을 기록."""
    kst_now = kst_now or now_kst()
    us = describe_us_equity_session(kst_now)
    kr = describe_kr_equity_session(kst_now, analysis_type=analysis_type)
    run_date = kst_now.strftime("%Y-%m-%d")
    asof = {}
    for key in US_EQUITY_MACRO_KEYS | US_EQUITY_STOCK_SYMS:
        asof[key] = us["asof"].isoformat()
    for key in KRX_MACRO_KEYS | KRX_STOCK_SYMS:
        asof[key] = kr["asof"].isoformat()
    for key in (
        "usdkrw", "btc", "wti", "gold_intl", "gold_kr", "copper",
        "us_base", "kr_base", "us10y", "kr10y",
        "gasoline", "premium_gasoline", "diesel",
    ):
        asof[key] = run_date
    return asof


def _kr_holiday_prefix(subject, pct, value_str, stale_kr_session):
    asof = stale_kr_session["asof"].strftime("%m/%d")
    dir_word = _direction_word(pct)
    pct_s = _pct_str(pct)
    return (
        f"[국내 증시 휴장] {subject} 직전 거래일({asof}) 기준 전일 대비 {pct_s} {dir_word}한 "
        f"{value_str}입니다. "
    )


def _price_prefix(subject, pct, value_str, *, stale_us_session=None, end_particle="(으)로"):
    """등락 앞머리 문장. 미국장이 안 열린 날엔 '마감' 대신 직전 거래일 종가임을 명시."""
    dir_word = _direction_word(pct)
    pct_s = _pct_str(pct)
    if stale_us_session:
        asof = stale_us_session["asof"].strftime("%m/%d")
        why = stale_us_session.get("why") or "휴장/미개장"
        return (
            f"{subject} 직전 미국 거래일({asof}) 종가 기준 전일 대비 {pct_s} {dir_word}한 "
            f"{value_str}입니다. "
            f"[오늘 브리핑 · 미국 현금장 {why} — 당일 신규 체결 없음] "
        )
    return (
        f"{subject} 전 거래일 대비 {pct_s} {dir_word}한 "
        f"{value_str}{end_particle} 마감했습니다. "
    )


def strip_ai_for_closed_markets(reasons_dict, analysis_type="morning"):
    """진짜 휴장일(주말·공휴일)에만 AI 본문을 비운다.

    ⚠️ 예전엔 미국장이 live가 아니면(개장 전·정규장 종료) 전부 지웠다.
    KST 아침/장마감은 미국장이 거의 항상 non-live라, 애플·나스닥 등
    AI 본문이 매일 접두어만 남고 사라졌다 (2026-10-07 관측).

    - 미국: 주말·공휴일 휴장일만 본문 생략 (개장 전/정규장 종료는 간밤 종가 분석 유지)
    - 국내: 대체공휴일 등 holiday_closed 만 본문 생략
    """
    if not reasons_dict:
        return reasons_dict
    out = dict(reasons_dict)
    us = describe_us_equity_session()
    why = us.get("why") or ""
    us_calendar_closed = (not us.get("live")) and (
        "주말" in why or why.startswith("휴장")
    )
    if us_calendar_closed:
        for key in US_EQUITY_MACRO_KEYS | US_EQUITY_STOCK_SYMS:
            if key in out:
                out[key] = ""
    kr = describe_kr_equity_session(analysis_type=analysis_type)
    if kr.get("holiday_closed"):
        for key in KRX_MACRO_KEYS | KRX_STOCK_SYMS:
            if key in out:
                out[key] = ""
    return out


def fetch_portfolio_news(max_items=4):
    """일간 Gemini용 보유 종목별 뉴스 (Google News RSS)."""
    out = {}
    with ThreadPoolExecutor(max_workers=len(MY_PORTFOLIO_TICKERS)) as executor:
        futures = {}
        for sym, name in MY_PORTFOLIO_TICKERS:
            search_name = _TICKER_SEARCH_NAME.get(sym, name)
            futures[executor.submit(search_stock_news, search_name, max_items=max_items)] = sym
        for future in as_completed(futures):
            sym = futures[future]
            try:
                out[sym] = future.result()
            except Exception as e:
                logger.warning(f"종목 뉴스 수집 실패 ({sym}): {e}")
                out[sym] = []
    return out


def build_prefixed_reasons(reasons_dict, numeric_data, pct_data, portfolio_map, oil_data, oil_diff,
                           asof_now=None, prev_record=None, analysis_type="morning"):
    # reasons_dict: Gemini가 생성한 {symbol: "원인+영향 서술문"} 딕셔너리
    # 반환: 각 문장 앞에 "OOO는 전 거래일 대비 X% 상승/하락한 Y를 기록했습니다."
    #        형태의, 우리 코드가 직접 계산한 정확한 문장이 붙은 딕셔너리
    # 미국 주식·지수는 휴장/개장 전이면 '오늘 마감'처럼 보이지 않게
    # 직전 거래일 종가·휴장 사유를 앞에 붙인다.
    if not reasons_dict:
        return reasons_dict

    result = dict(reasons_dict)
    us_session = describe_us_equity_session(asof_now)
    stale_us = None if us_session.get("live") else us_session
    kr_session = describe_kr_equity_session(asof_now, analysis_type=analysis_type)
    stale_kr_holiday = kr_session if kr_session.get("holiday_closed") else None
    stale_kr_pre = (
        kr_session
        if (not kr_session.get("live") and not kr_session.get("holiday_closed"))
        else None
    )
    prev_metrics = ((prev_record if prev_record is not None else get_previous_snapshot()) or {}).get("metrics") or {}

    # (필드key, 주어, numeric_data/pct_data 키, 통화기호, 단위, 소수자리)
    macro_specs = [
        ("usdkrw", "달러/원 환율은", "usdkrw", "", "원", 1),
        ("kospi", "코스피 지수는", "kospi", "", "포인트", 1),
        ("nasdaq", "나스닥 지수는", "nasdaq", "", "포인트", 1),
        ("sp500", "S&P 500 지수는", "sp500", "", "포인트", 1),
        ("us_base", "미국 기준금리는", "us_base", "", "%", 2),
        ("kr_base", "한국 기준금리는", "kr_base", "", "%", 2),
        ("us10y", "미국 10년물 국채금리는", "us10y", "", "%", 2),
        ("kr10y", "한국 10년물 국채금리는", "kr10y", "", "%", 2),
        ("wti", "WTI유가는", "wti", "$", "", 2),
        ("gold_intl", "국제 금 가격은", "gold_intl", "$", "", 1),
        ("gold_kr", "국제 금 원화환산은", "gold_kr", "", "원/g", 1),
        ("btc", "비트코인은", "btc", "", "원", 0),
    ]
    for field_key, subject, data_key, currency, unit, decimals in macro_specs:
        if field_key not in result:
            continue
        value = numeric_data.get(data_key)
        pct = pct_data.get(data_key)
        if value is None:
            continue
        if field_key in POLICY_RATE_KEYS:
            prefix = _policy_rate_prefix(subject, value, prev_metrics.get(data_key))
        elif stale_kr_holiday and field_key in KRX_MACRO_KEYS:
            value_str = f"{currency}{_fmt_num(value, decimals)}{unit}"
            prefix = _kr_holiday_prefix(subject, pct, value_str, stale_kr_holiday)
            result[field_key] = prefix
            continue
        else:
            value_str = f"{currency}{_fmt_num(value, decimals)}{unit}"
            us_stale = stale_us if field_key in US_EQUITY_MACRO_KEYS else None
            prefix = _price_prefix(
                subject, pct, value_str,
                stale_us_session=us_stale,
                end_particle="(으)로",
            )
        result[field_key] = prefix + (result[field_key] or "")

    # gold_kr는 AI 필드가 따로 없을 수 있음 → 국제금 본문을 쓰되 원화 접두어로 덮어쓴다.
    if numeric_data.get("gold_kr") is not None:
        intl_body = (reasons_dict or {}).get("gold_intl") or result.get("gold_intl") or ""
        # 이미 붙인 달러 접두어를 떼고 본문만 남김
        if result.get("gold_intl") and intl_body.startswith(result.get("gold_intl", "")[:20]):
            # result["gold_intl"] is already prefixed; recover body from original reasons
            intl_body = (reasons_dict or {}).get("gold_intl") or ""
        value = numeric_data.get("gold_kr")
        pct = pct_data.get("gold_kr")
        value_str = f"{_fmt_num(value, 1)}원/g"
        prefix = _price_prefix("국제 금 원화환산은", pct, value_str, end_particle="(으)로")
        note = " (국제 금·환율 환산값이며 국내 금거래소 시세가 아닙니다.) "
        result["gold_kr"] = prefix + note + (intl_body or "")

    # 보유 종목 (환율/포인트 표기가 종목마다 다름 - 국내(005930.KS)는 원화, 나머지는 달러)
    stock_specs = [
        ("NVDA", "엔비디아는"), ("AAPL", "애플은"), ("TSLA", "테슬라는"),
        ("MSFT", "마이크로소프트는"), ("SPCX", "스페이스X(SPCX)는"),
        ("BOTZ", "로보틱스&AI ETF(BOTZ)는"),
        ("005930.KS", "삼성전자는"),
    ]
    for sym, subject in stock_specs:
        if sym not in result:
            continue
        info = portfolio_map.get(sym)
        if not info or info.get("price") is None:
            continue
        price = info["price"]
        pct = info.get("change_rate")
        is_domestic = sym.endswith(".KS")
        currency = "" if is_domestic else "$"
        unit = "원" if is_domestic else ""
        value_str = f"{currency}{_fmt_num(price, 2)}{unit}"
        if stale_kr_holiday and sym in KRX_STOCK_SYMS:
            prefix = _kr_holiday_prefix(subject, pct, value_str, stale_kr_holiday)
            result[sym] = prefix
            continue
        us_stale = stale_us if (not is_domestic and sym in US_EQUITY_STOCK_SYMS) else None
        prefix = _price_prefix(
            subject, pct, value_str,
            stale_us_session=us_stale,
            end_particle="에",
        )
        body = result[sym] or ""
        if stale_kr_pre and sym in KRX_STOCK_SYMS and not body.strip():
            result[sym] = prefix
        else:
            result[sym] = prefix + body

    # 국내 유가는 %가 아니라 원 단위 등락폭(diff)으로 표기하는 게 관례
    oil_specs = [
        ("gasoline", "전국 평균 일반휘발유는"),
        ("premium_gasoline", "전국 평균 고급휘발유는"),
    ]
    for field_key, subject in oil_specs:
        if field_key not in result:
            continue
        price = oil_data.get(field_key)
        diff = oil_diff.get(field_key, 0.0)
        if price is None:
            continue
        word = "상승" if diff and diff > 0 else ("하락" if diff and diff < 0 else "보합")
        prefix = f"{subject} 전일 대비 {diff:+.2f}원 {word}한 {_fmt_num(price, 1)}원/L을 기록했습니다. "
        result[field_key] = prefix + (result[field_key] or "")

    # overall 요약에도 미국장 상태를 한 줄 올려, 날짜만 보고 오늘 움직인 줄 아는 혼동을 막는다.
    if stale_us and result.get("overall"):
        result["overall"] = f"[{stale_us['note']}] " + result["overall"]

    return result


# ⚠️ 2026-09-03 실제 발생 사례: Gemini가 503("일시적으로 수요 폭주, 나중에
# 다시 시도하세요")을 반환했는데, 예전 코드는 404가 아니면 바로 포기해버려서
# 그날 하루 분석이 통째로 날아감. 503/502/500/429처럼 "일시적" 성격이 강한
# 응답은 같은 모델로 짧게 재시도하고, 그래도 안 되면 다음 후보 모델로 넘어감.
TRANSIENT_HTTP_CODES = {429, 500, 502, 503, 504}
# 503/429(수요 폭주·쿼터)는 같은 모델 재시도 없이 즉시 다음 후보로 넘김
CAPACITY_HTTP_CODES = {429, 503}
GEMINI_RETRY_DELAY_SEC = 4
GEMINI_MAX_RETRIES_PER_MODEL = 2  # 일반 일시 오류(500/502/504): 같은 모델 최대 2번
GEMINI_HTTP_TIMEOUT = 90  # 장문 한국어 JSON — Actions에서도 여유 있게

# ⚠️ 후보를 한 바퀴 다 돌고도 실패하면 "기다렸다가 처음부터 다시" 돈다.
#
# 예전엔 한 바퀴만 돌고 포기했다. 503이 나면 대기 없이 다음 모델로 넘기다 보니
# 후보 3개가 42초 만에 전부 소진되고 끝났다. (2026-09-07 장마감 실패)
# 정작 Google이 주는 메시지는 "Spikes in demand are usually temporary.
# Please try again later." 인데, 그 later를 한 번도 기다리지 않은 셈이다.
#
# 라운드 사이에 점점 길게 쉬면서 스파이크가 지나가길 기다린다.
# 최악의 경우 대기 30+90+240초 + 호출 4바퀴 ≈ 9분으로, 워크플로 timeout(25분) 안에 든다.
GEMINI_MAX_ROUNDS = int(os.environ.get("GEMINI_MAX_ROUNDS", "3"))
# 라운드 사이는 더 길게 — 같은 후보를 짧은 간격으로 두들기면 503만 쌓임
GEMINI_ROUND_DELAYS_SEC = (90, 180, 300)
GEMINI_TOTAL_BUDGET_SEC = int(os.environ.get("GEMINI_TOTAL_BUDGET_SEC", "900"))
# 같은 라운드 안에서 수요 폭주로 다음 후보로 넘어갈 때의 최소 간격.
# 세 모델이 같은 백엔드 혼잡을 공유하는 경우가 있어 곧바로 때리면 같이 막힌다.
GEMINI_CAPACITY_GAP_SEC = 12

# 일간 AI JSON에 기대하는 필드 (실패 시 가격 prefix만이라도 채울 골격)
DAILY_REASON_KEYS = [
    "overall", "usdkrw", "kospi", "nasdaq", "sp500", "us_base", "kr_base",
    "us10y", "kr10y", "wti", "gasoline", "premium_gasoline",
    "NVDA", "AAPL", "TSLA", "005930.KS", "MSFT", "SPCX", "BOTZ",
    "gold_intl", "gold_kr", "btc",
]


def empty_reasons_skeleton():
    return {k: "" for k in DAILY_REASON_KEYS}


def already_notified_ai_failure(analysis_type):
    """같은 날 같은 세션에서 AI 실패 Slack을 이미 보냈는지(metadata=failed)."""
    try:
        date_str, _ = kst_date_str()
        y, m, d = date_str.split("-")
        path = data_root() / "metadata" / "market" / y / m / d / f"{analysis_type}.json"
        if not path.exists():
            return False
        meta = json.loads(path.read_text(encoding="utf-8"))
        return meta.get("status") == "failed"
    except Exception:
        return False


def _is_transient_network_error(exc):
    # urllib timeout / 연결 끊김은 HTTP status가 아니라 URLError/TimeoutError로 옴.
    # 예전엔 Exception으로 바로 포기해서 타임아웃 1번에 분석이 통째로 날아감.
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, OSError)):
            return True
        msg = str(reason or exc).lower()
        if "timed out" in msg or "timeout" in msg or "temporarily unavailable" in msg:
            return True
    msg = str(exc).lower()
    return "timed out" in msg or "timeout" in msg


def _payload_for_model(payload, model):
    # gemini-3.x만 thinkingConfig 사용. 구세대 모델엔 빼서 400을 피함.
    body = json.loads(json.dumps(payload))  # deep copy (dict-only)
    if not str(model).startswith("gemini-3"):
        gen = body.get("generationConfig") or {}
        gen.pop("thinkingConfig", None)
        if gen:
            body["generationConfig"] = gen
        elif "generationConfig" in body:
            del body["generationConfig"]
    return body


def _extract_gemini_text(res):
    # gemini-3 thinking 응답은 parts가 여러 개일 수 있음. text만 모은다.
    try:
        parts = res["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        return ""
    chunks = []
    for part in parts:
        if isinstance(part, dict) and part.get("text"):
            chunks.append(part["text"])
    return "\n".join(chunks).strip()


def _parse_json_object(text_out):
    if not text_out:
        return None
    # 가장 바깥 { ... } 블록을 찾되, 파싱 성공할 때까지 후보를 줄여가며 시도
    start = text_out.find("{")
    end = text_out.rfind("}")
    if start < 0 or end <= start:
        return None
    candidate = text_out[start:end + 1]
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # greedy 매칭이 깨진 경우: 정규식으로 한 번 더
        m = re.search(r"\{.*\}", text_out, re.DOTALL)
        if not m:
            return None
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            return None


def _is_usable_analysis(parsed, context_label="Gemini"):
    # "JSON만 파싱되면 성공"이 아니라, 실제로 쓸 문장이 있는지만 본다.
    if not isinstance(parsed, dict) or not parsed:
        logger.warning(f"{context_label} 응답 JSON이 비어 있거나 dict가 아님: {type(parsed)}")
        return False
    overall = clean_str(parsed.get("overall", "")) if isinstance(parsed.get("overall"), str) else ""
    nonempty = 0
    for k, v in parsed.items():
        if isinstance(v, str) and len(v.strip()) >= 40:
            nonempty += 1
        elif isinstance(v, dict):
            # weekly next_period_events 등
            if any(isinstance(x, str) and len(x.strip()) >= 10 for x in v.values()):
                nonempty += 1
    if context_label.startswith("주") or context_label.startswith("달") or "간 AI" in context_label:
        # 주간/월간: issue_analysis 또는 next_period_events
        issue = clean_str(parsed.get("issue_analysis", "")) if isinstance(parsed.get("issue_analysis"), str) else ""
        events = parsed.get("next_period_events") or parsed.get("next_week_events") or {}
        ok = bool(issue) or (isinstance(events, dict) and len(events) > 0)
        if not ok:
            logger.warning(f"{context_label} 주간/월간 필수 필드 부족: keys={list(parsed.keys())}")
        return ok
    is_compact = "compact" in context_label.lower()
    min_fields = 3 if is_compact else 5
    min_overall = 20 if is_compact else 40
    if nonempty < min_fields:
        logger.warning(f"{context_label} 유효 필드 부족({nonempty}개). keys={list(parsed.keys())}")
        return False
    if not is_compact and (not overall or len(overall) < min_overall):
        logger.warning(f"{context_label} overall 부족(len={len(overall)}). keys={list(parsed.keys())}")
        return False
    return True


def _try_model_chain(payload, headers, timeout, context_label):
    """후보 모델을 순서대로 한 바퀴 시도.

    반환: (parsed, model, permanent) — permanent가 True면 재시도해도
    소용없는 실패(인증 오류 등)라 바깥 라운드 루프를 즉시 끝낸다.
    """
    for model in GEMINI_MODEL_FALLBACKS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        model_payload = _payload_for_model(payload, model)

        for attempt in range(1, GEMINI_MAX_RETRIES_PER_MODEL + 1):
            try:
                raw_res = http_post_json(url, model_payload, headers=headers, timeout=timeout)
                res = json.loads(raw_res)
                text_out = _extract_gemini_text(res)
                parsed = _parse_json_object(text_out)
                if parsed is None:
                    logger.error(f"{context_label} 응답에서 JSON을 찾지 못함 (모델: {model}, 시도: {attempt}): {text_out[:500]}")
                    if attempt < GEMINI_MAX_RETRIES_PER_MODEL:
                        time.sleep(GEMINI_RETRY_DELAY_SEC)
                        continue  # 잘린/마크다운 응답 — 같은 모델 재시도
                    break  # 이 모델 포기, 다음 모델
                if not _is_usable_analysis(parsed, context_label):
                    logger.error(f"{context_label} JSON은 왔지만 내용이 비어 있음 (모델: {model}, 시도: {attempt}). "
                                 f"미리보기: {str(parsed)[:300]}")
                    if attempt < GEMINI_MAX_RETRIES_PER_MODEL:
                        time.sleep(GEMINI_RETRY_DELAY_SEC)
                        continue
                    break  # 빈 성공 금지 — 다음 모델 시도
                nonempty = sum(1 for v in parsed.values() if isinstance(v, str) and len(v.strip()) >= 40)
                logger.info(f"✅ {context_label} 성공 (모델: {model}, 시도: {attempt}, "
                            f"필드 {len(parsed)}개/유효문장 {nonempty}개, overall {len(str(parsed.get('overall','')))}자)")
                return parsed, model, False

            except urllib.error.HTTPError as e:
                if e.code == 404:
                    logger.warning(f"모델 {model} 사용 불가(404). 다음 후보 모델로 넘어갑니다.")
                    break  # 이 모델은 재시도 의미 없음 -> 다음 모델로

                # 503/429: 수요 폭주 — 같은 모델을 곧바로 다시 때려봐야 또 막힌다.
                # 다음 후보로 넘기되, 후보들이 같은 백엔드 혼잡을 공유하는 경우가 있어
                # 최소 간격은 두고 넘어간다. 한 바퀴를 다 돌고도 안 되면 바깥 라운드
                # 루프가 더 길게 쉬었다가 처음부터 다시 시도한다.
                if e.code in CAPACITY_HTTP_CODES:
                    logger.warning(f"{context_label} 수요 폭주(HTTP {e.code}, 모델: {model}). "
                                    f"{GEMINI_CAPACITY_GAP_SEC}초 후 다음 후보로 넘어갑니다.")
                    time.sleep(GEMINI_CAPACITY_GAP_SEC)
                    break

                if e.code in TRANSIENT_HTTP_CODES and attempt < GEMINI_MAX_RETRIES_PER_MODEL:
                    logger.warning(f"{context_label} 일시적 오류(HTTP {e.code}, 모델: {model}, {attempt}번째 시도). "
                                    f"{GEMINI_RETRY_DELAY_SEC}초 후 같은 모델로 재시도합니다.")
                    time.sleep(GEMINI_RETRY_DELAY_SEC)
                    continue  # 같은 모델 재시도

                if e.code in TRANSIENT_HTTP_CODES:
                    logger.warning(f"{context_label} 일시적 오류(HTTP {e.code})가 재시도 후에도 계속됨 "
                                    f"(모델: {model}). 다음 후보 모델로 넘어갑니다.")
                    break  # 재시도 소진 -> 다음 모델로

                logger.error(f"{context_label} 호출 실패 (모델: {model}, HTTP {e.code}): {e}")
                return None, None, True  # 영구적 오류(인증 실패 등) — 기다려도 소용없음

            except Exception as e:
                if _is_transient_network_error(e) and attempt < GEMINI_MAX_RETRIES_PER_MODEL:
                    logger.warning(f"{context_label} 타임아웃/네트워크 오류(모델: {model}, {attempt}번째 시도): {e}. "
                                    f"{GEMINI_RETRY_DELAY_SEC}초 후 같은 모델로 재시도합니다.")
                    time.sleep(GEMINI_RETRY_DELAY_SEC)
                    continue
                if _is_transient_network_error(e):
                    logger.warning(f"{context_label} 타임아웃/네트워크 오류가 재시도 후에도 계속됨 "
                                    f"(모델: {model}): {e}. 다음 후보 모델로 넘어갑니다.")
                    break
                logger.error(f"{context_label} 호출 실패 (모델: {model}): {e}")
                return None, None, True

    return None, None, False


def call_gemini_json(payload, headers, timeout=None, context_label="Gemini"):
    # 후보 모델을 한 바퀴 돌고, 전부 실패하면 점점 길게 쉬었다가 처음부터 다시 돈다.
    # 수요 폭주(503)는 대개 몇 분이면 지나가므로 42초 만에 포기하지 않는 게 핵심이다.
    timeout = timeout or GEMINI_HTTP_TIMEOUT
    logger.info(f"{context_label} 모델 후보(중복 제거): {GEMINI_MODEL_FALLBACKS}")
    started = time.monotonic()

    for round_no in range(1, GEMINI_MAX_ROUNDS + 1):
        round_started = time.monotonic()
        parsed, model, permanent = _try_model_chain(payload, headers, timeout, context_label)
        round_took = time.monotonic() - round_started
        if parsed is not None:
            if round_no > 1:
                logger.info(f"{context_label}: {round_no}번째 라운드에서 성공 "
                            f"(대기 포함 {time.monotonic() - started:.0f}초 소요)")
            return parsed, model

        if permanent:
            logger.error(f"{context_label}: 재시도해도 소용없는 오류라 중단합니다.")
            return None, None

        if round_no >= GEMINI_MAX_ROUNDS:
            break

        delay = GEMINI_ROUND_DELAYS_SEC[min(round_no - 1, len(GEMINI_ROUND_DELAYS_SEC) - 1)]
        elapsed = time.monotonic() - started
        # 대기뿐 아니라 "다음 라운드도 이번만큼 걸린다"고 보고 예산을 확인한다.
        # 모델이 매번 타임아웃(90초)까지 끌면 한 라운드가 수 분이라, 대기만
        # 따지면 워크플로 timeout을 넘길 수 있다.
        if elapsed + delay + round_took >= GEMINI_TOTAL_BUDGET_SEC:
            logger.error(f"{context_label}: 시간 예산({GEMINI_TOTAL_BUDGET_SEC}초) 소진 "
                         f"({elapsed:.0f}초 경과, 라운드당 {round_took:.0f}초). 이번 실행은 포기합니다.")
            break

        logger.warning(f"{context_label}: 후보 모델 전부 실패(라운드 {round_no}/{GEMINI_MAX_ROUNDS}). "
                       f"{delay}초 쉬었다가 처음부터 다시 시도합니다.")
        time.sleep(delay)

    logger.error(f"{context_label}: 모든 후보 모델 실패 "
                 f"({time.monotonic() - started:.0f}초, 후보 {GEMINI_MODEL_FALLBACKS}). "
                 f"metadata가 failed로 남으므로 남은 슬롯이 다시 시도합니다.")
    return None, None


def get_itemized_ai_analysis(market_data_text, portfolio_text, oil_prices_text, news_list,
                              analysis_type="morning", rate_changes=None, portfolio_news=None):
    # 반환값: (reasons_dict, model_used) 튜플. 실패 시 (None, None).
    # model_used는 metadata에 "실제로 어떤 모델이 이 분석을 생성했는지" 남기기 위함.
    api_key = clean_str(os.environ.get("GEMINI_API_KEY", ""))
    openai_key = clean_str(os.environ.get("OPENAI_API_KEY", ""))
    if not api_key and not openai_key:
        logger.error("❌ ERROR: GEMINI_API_KEY / OPENAI_API_KEY 환경 변수가 없습니다.")
        return None, None

    # news_list는 이제 [{"title":..., "url":..., "publishedAt":...}, ...] 형태.
    # Gemini 프롬프트엔 지금까지처럼 제목만 넣음 (evidence 저장용 url/시각은
    # save_evidence_market()에서 별도로 사용).
    news_text = "\n".join([f"• {n['title']}" for n in news_list if n.get("title")])
    portfolio_news = portfolio_news or {}
    portfolio_news_lines = []
    for sym, name in MY_PORTFOLIO_TICKERS:
        items = portfolio_news.get(sym) or []
        if items:
            titles = "\n".join(f"  - {it.get('title')}" for it in items if it.get("title"))
            portfolio_news_lines.append(f"• {name} ({sym}):\n{titles}")
        else:
            portfolio_news_lines.append(f"• {name} ({sym}): (검색된 개별 뉴스 없음)")
    portfolio_news_text = "\n".join(portfolio_news_lines)
    if api_key:
        logger.info(f"Gemini 모델 후보 순서: {GEMINI_MODEL_FALLBACKS}")

    # 실행 시각에 따라 "지금 어느 장이 끝난 상태인지"가 달라진다.
    # 아침(07:30 KST)은 미국장 마감 직후, 장마감(16:00 KST)은 국내장 마감 직후.
    if analysis_type == "close":
        session_context = """[거래시간 맥락 - 16:00 KST 국내장 마감 시점]
- 코스피/삼성전자 등 국내 자산: 오늘 정규장이 방금 마감된 당일 종가입니다.
- 나스닥/S&P500/미국 개별주: 아직 오늘 미국장이 열리지 않았으므로 "직전 거래일 종가"입니다.
  오늘 국내장 흐름의 원인으로 미국 지수를 언급할 때는 "간밤/전일 미국장"으로 다루세요."""
    else:
        session_context = """[거래시간 맥락 - 07:30 KST 아침 시점]
- 나스닥/S&P500/미국 개별주: 간밤에 마감된 미국장 결과입니다. 가장 최신 정보입니다.
- 코스피/삼성전자 등 국내 자산: 아직 오늘 장이 열리기 전이므로 "전 거래일 종가"입니다.
  간밤 미국장 결과가 오늘 국내장에 어떤 영향을 줄지의 관점으로 서술하세요."""

    rate_change_context = ""
    if rate_changes:
        lines = []
        for ch in rate_changes:
            direction = "인상" if ch["delta_bp"] > 0 else "인하"
            lines.append(
                f"- {ch['label']}: {ch['prev']:.2f}% → {ch['curr']:.2f}% "
                f"({abs(ch['delta_bp'])}bp {direction})"
            )
        rate_change_context = (
            "\n[기준금리 변동 감지 — 이 항목은 반드시 심층 분석]\n"
            + "\n".join(lines)
            + "\n위 기준금리 변동의 배경(발표/회의·물가·고용·통화정책 경로)과 "
              "환율·채권·증시·대출 금리로의 대한 파급을 us_base/kr_base 필드에 "
              "특히 자세히 서술하세요. (숫자·상승/하락 단어는 본문에 쓰지 말 것)\n"
        )
    else:
        rate_change_context = (
            "\n[기준금리 맥락]\n"
            "- us_base/kr_base가 동결이면 유지 배경과 시장이 다음 회의에서 "
            "무엇을 보는지 짧게 서술하세요.\n"
        )

    # 출력 길이↓ → 503/타임아웃/잘린 JSON 확률↓ (2026-10-06: 장문 요청이 flash 전부 막힘)
    prompt = f"""시장 브리핑 분석가. 각 JSON 필드를 원인+파급 영향 1~2문장으로만 쓰세요.
금지: 등락%%·가격·"상승"/"하락" 단어, 매수/매도 조언, 데이터에 없는 추측.
보유 종목 뉴스 없으면 그 필드에 "뚜렷한 개별 뉴스 없음" 포함.
SPCX는 2026-06-12 나스닥 상장 완료(비상장이라 하지 말 것).

{session_context}
{rate_change_context}
[보유 종목별 뉴스]
{portfolio_news_text}

키: overall,usdkrw,kospi,nasdaq,sp500,us_base,kr_base,us10y,kr10y,wti,gasoline,premium_gasoline,NVDA,AAPL,TSLA,005930.KS,MSFT,SPCX,BOTZ,gold_intl,btc

[원시 데이터]
거시:
{market_data_text}
포트:
{portfolio_text}
유가:
{oil_prices_text}
뉴스:
{news_text}
"""
    # 일간도 GPT-6 Luna 우선. 키가 없거나 실패하면 아래 Gemini 경로로 내려간다.
    if openai_key:
        parsed, model = call_openai_json(
            [
                {"role": "system", "content": "시장 브리핑 분석가. 출력은 JSON 객체 하나만."},
                {"role": "user", "content": prompt},
            ],
            timeout=OPENAI_HTTP_TIMEOUT,
            context_label=f"Daily-GPT({analysis_type})",
        )
        if parsed:
            return parsed, model
        logger.warning("일간 GPT 실패 - Gemini 폴백 시도")

    if not api_key:
        return None, None

    gen_cfg = {
        "thinkingConfig": {"thinkingLevel": "low"},
        # fence/잘림 파싱 실패를 줄이기 위해 JSON MIME 강제
        "responseMimeType": "application/json",
        "maxOutputTokens": 8192,
    }
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": gen_cfg,
    }
    headers = {"x-goog-api-key": api_key}

    parsed, model = call_gemini_json(
        payload, headers, GEMINI_HTTP_TIMEOUT, context_label="Gemini"
    )
    if parsed:
        return parsed, model

    # 전체 실패 시 초단축 프롬프트 1회 더 (필드·문장 수 축소)
    logger.warning("Gemini 본분석 실패 — compact 프롬프트로 1회 재시도")
    compact = f"""JSON only. Each value 1 short Korean sentence (cause+impact). No %%/prices/up-down words, no advice.
Keys: overall,usdkrw,kospi,nasdaq,sp500,wti,NVDA,AAPL,TSLA,005930.KS,MSFT,SPCX,BOTZ,btc
Data:
{market_data_text}
{portfolio_text}
News: {news_text}
"""
    compact_payload = {
        "contents": [{"parts": [{"text": compact}]}],
        "generationConfig": {
            "thinkingConfig": {"thinkingLevel": "low"},
            "responseMimeType": "application/json",
            "maxOutputTokens": 4096,
        },
    }
    return call_gemini_json(
        compact_payload, headers, GEMINI_HTTP_TIMEOUT, context_label="Gemini-compact"
    )

# ==========================================
# 3.5. 데이터 구조 뼈대 (raw/analysis/evidence/metadata)
# ==========================================
# ⚠️ 기존 briefings.json 저장(save_to_s3)은 대시보드(index.html)가 계속 참조함.
# (구 history.json은 읽기 폴백만 유지)
# 아래는 "이중 쓰기"로 추가되는 신규 계층(raw/analysis/...)이며, 실패해도
# 기존 흐름(Slack 알림 등)에 영향을 주지 않도록 lambda_handler에서 별도
# try/except로 감싸서 호출함. AWS S3 없이 저장소 로컬 경로에 기록.
#
# 설계 원칙(로드맵 문서 1번 참고):
#   - raw / analysis 는 절대 섞지 않는다
#   - 모든 레코드 본문에 date/domain/analysisType/version을 명시적으로 포함
#     (파일 경로만으로 식별하지 않음 - 나중에 DB 이관/API 응답으로 그대로
#     써도 자기 자신을 설명할 수 있어야 함)
#   - 분석은 append-only (버전을 올려가며 쌓임, 덮어쓰지 않음)
#   - domain 필드를 항상 넣어서 나중에 market 외 도메인이 추가돼도
#     경로 구조 자체는 안 바뀌게 함
#   - userId는 아직 없지만, 나중에 필드로 추가될 걸 배제하지 않는 형태로 둠
#     (지금은 넣지 않되, 구조상 끼워 넣기 쉬운 평평한 딕셔너리 형태 유지)

DOMAIN = "market"
ANALYSIS_VERSION = "0.1"   # 지금 쓰는 "심볼별 문단 텍스트" 분석 방식 = v0.1
PROMPT_VERSION = "market-analysis-0.1"


def now_kst():
    # timezone-aware UTC 기준 (datetime.utcnow 폐기 경고 회피)
    return datetime.datetime.now(datetime.timezone.utc).astimezone(
        datetime.timezone(datetime.timedelta(hours=9))
    )


def kst_date_str():
    kst_now = now_kst()
    return kst_now.strftime("%Y-%m-%d"), kst_now


def build_data_key(layer, domain, date_str, filename):
    # 예: raw/market/2026/09/01/morning.json
    y, m, d = date_str.split("-")
    return f"{layer}/{domain}/{y}/{m}/{d}/{filename}"


def build_s3_key(layer, domain, date_str, filename):
    # 하위 호환 별칭
    return build_data_key(layer, domain, date_str, filename)


def build_record_id(layer, domain, date_str, type_or_symbol, version=None):
    # 예: analysis-market-2026-09-01-morning-v0.1
    base = f"{layer}-{domain}-{date_str}-{type_or_symbol}"
    return f"{base}-v{version}" if version else base


def save_json_to_s3(key, payload):
    # 하위 호환 별칭 — 실제로는 로컬 파일에 저장
    return save_json_file(key, payload)


def save_json_to_repo(key, payload):
    path = save_json_file(key, payload)
    logger.info(f"JSON 저장: {path}")
    return path


def save_raw_market(date_str, analysis_type, numeric_data, pct_data, portfolio_map, oil_data, fear_score,
                    metrics_asof=None):
    # 원본 수치만 담음. AI 분석 결과는 절대 포함하지 않음.
    payload = {
        "date": date_str,
        "domain": DOMAIN,
        "analysisType": analysis_type,  # "morning" | "close"
        "metrics_asof": metrics_asof or {},
        # 공용 시장 데이터와 개인 포트폴리오 데이터를 저장 구조에서도 계속
        # 분리 (로드맵 4번 원칙 - 나중에 사용자가 늘어나도 자연 확장 가능).
        "market": {
            "numeric": numeric_data,
            "pct": pct_data,
            "oil": oil_data,
            "fearScore": fear_score,
        },
        "portfolio": portfolio_map,
    }
    key = build_data_key("raw", DOMAIN, date_str, f"{analysis_type}.json")
    save_json_to_s3(key, payload)
    logger.info(f"raw 저장 완료: {key}")


def save_evidence_market(date_str, news_list):
    # 지금은 심볼별로 나눠서 검색하는 게 아니라(로드맵 B단계 이후 과제),
    # 그날 수집된 공통 뉴스 소스 전체를 하나의 evidence 파일로 저장.
    # title/url/publishedAt을 원문 그대로 보존해서, 나중에 원본 기사가
    # 사라지거나 바뀌어도 우리 쪽 기록은 그대로 남게 함.
    sources = []
    for idx, item in enumerate(news_list):
        sources.append({
            "id": f"evidence-{idx+1:03d}",
            "title": item.get("title"),
            "url": item.get("url"),
            "publishedAt": item.get("publishedAt"),
            "source": "한국경제",
        })
    payload = {
        "date": date_str,
        "domain": DOMAIN,
        "sources": sources,
    }
    key = build_data_key("evidence", DOMAIN, date_str, "news.json")
    save_json_to_s3(key, payload)
    logger.info(f"evidence 저장 완료: {key} (기사 {len(sources)}건)")


def save_analysis_market(date_str, analysis_type, reasons_dict):
    # append-only: 같은 날짜/타입이라도 버전을 올려서 저장하고 덮어쓰지 않음.
    # 지금은 항상 ANALYSIS_VERSION("0.1")만 생성하므로 실질적으로는 하루 1개씩
    # 쌓이지만, 나중에 mode=reanalyze가 생기면 여기에 v0.2, v1.0 등이
    # 추가로 쌓이는 구조. 기존 파일이 이미 있어도 걱정 없이 덮어써도 되는
    # "같은 버전 재실행" 케이스만 지금은 발생함 (같은 날 같은 analysis_type을
    # 하루 한 번만 돌리므로).
    payload = {
        "date": date_str,
        "domain": DOMAIN,
        "analysisType": analysis_type,
        "version": ANALYSIS_VERSION,
        "promptVersion": PROMPT_VERSION,
        "reasons": reasons_dict or {},
    }
    filename = f"{analysis_type}-v{ANALYSIS_VERSION}.json"
    key = build_data_key("analysis", DOMAIN, date_str, filename)
    save_json_to_s3(key, payload)
    logger.info(f"analysis 저장 완료: {key}")


def save_metadata_market(date_str, analysis_type, generated_at_iso, model_used, status):
    payload = {
        "date": date_str,
        "domain": DOMAIN,
        "analysisType": analysis_type,
        "generatedAt": generated_at_iso,
        "analysisVersion": ANALYSIS_VERSION,
        "promptVersion": PROMPT_VERSION,
        "model": model_used,
        "status": status,  # "published" | "failed"
    }
    key = build_data_key("metadata", DOMAIN, date_str, f"{analysis_type}.json")
    save_json_to_s3(key, payload)
    logger.info(f"metadata 저장 완료: {key}")


def rebuild_series_json():
    """raw/market 전체를 스캔해 시장일(asof) 기준 중복을 줄인 장기 시계열 series.json 생성."""
    root = data_root() / "raw" / "market"
    if not root.is_dir():
        logger.info("series.json: raw/market 없음 — 건너뜀")
        return None

    snapshots = {}
    for path in sorted(root.rglob("*.json")):
        try:
            parts = path.parts
            mi = parts.index("market")
            y, m, d = parts[mi + 1], parts[mi + 2], parts[mi + 3]
            date_str = f"{y}-{m}-{d}"
            kind = path.stem
        except (ValueError, IndexError):
            continue
        if kind not in ("morning", "close"):
            continue
        priority = 2 if kind == "close" else 1
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"series.json: {path} 읽기 실패: {e}")
            continue
        prev = snapshots.get(date_str)
        if not prev or priority >= prev["priority"]:
            snapshots[date_str] = {"priority": priority, "payload": payload, "analysisType": kind}

    points = []
    for date_str in sorted(snapshots.keys()):
        rec = snapshots[date_str]["payload"]
        analysis_type = snapshots[date_str]["analysisType"]
        market = rec.get("market") or {}
        numeric = dict(market.get("numeric") or {})
        pct = dict(market.get("pct") or {})
        oil = market.get("oil") or {}
        for ok, ov in oil.items():
            if ov is not None:
                numeric[ok] = ov
        metrics_asof = rec.get("metrics_asof") or {}
        if not metrics_asof:
            try:
                y, m, d = date_str.split("-")
                fake_now = datetime.datetime(
                    int(y), int(m), int(d),
                    16 if analysis_type == "close" else 8,
                    0,
                    tzinfo=datetime.timezone(datetime.timedelta(hours=9)),
                )
                metrics_asof = estimate_metrics_asof(analysis_type, fake_now)
            except Exception:
                metrics_asof = {}
        points.append({
            "date": date_str,
            "analysisType": analysis_type,
            "metrics": numeric,
            "pct": pct,
            "asof": metrics_asof,
            "portfolio": rec.get("portfolio") or {},
        })

    out = {"updatedAt": now_kst().isoformat(), "points": points}
    save_json_file("series.json", out)
    logger.info(f"series.json 갱신: {len(points)}일")
    return out


def backfill_fake_flat_pct(briefings=None):
    """가격이 직전 브리핑과 같은데 등락만 0%인 가짜 평탄을 직전 유효 등락으로 복구.

    주말·휴장에 recompute_pct_vs_previous가 만든 0%를 고친다.
    가격이 실제로 움직였는데 pct만 0인 케이스는 건드리지 않는다.
    """
    if briefings is None:
        briefings = load_briefings()
    if not briefings:
        return briefings, 0

    macro_keys = [
        "usdkrw", "kospi", "nasdaq", "sp500", "us_base", "kr_base",
        "us10y", "kr10y", "wti", "gold_intl", "gold_kr", "btc",
    ]
    fixed = 0

    for i in range(1, len(briefings)):
        rec = briefings[i]
        prev = briefings[i - 1]
        metrics = rec.setdefault("metrics", {})
        prev_metrics = prev.get("metrics") or {}

        # 분석 타입 추정: 메타가 있으면 close 우선
        date_str = rec.get("date") or ""
        analysis_type = "close"
        try:
            y, m, d = date_str.split("-")
            close_meta = data_root() / "metadata" / "market" / y / m / d / "close.json"
            morning_meta = data_root() / "metadata" / "market" / y / m / d / "morning.json"
            if close_meta.exists():
                analysis_type = "close"
            elif morning_meta.exists():
                analysis_type = "morning"
        except Exception:
            pass

        if not rec.get("metrics_asof"):
            try:
                y, m, d = date_str.split("-")
                hour = 16 if analysis_type == "close" else 8
                fake_now = datetime.datetime(
                    int(y), int(m), int(d), hour, 0,
                    tzinfo=datetime.timezone(datetime.timedelta(hours=9)),
                )
                rec["metrics_asof"] = estimate_metrics_asof(analysis_type, fake_now)
            except Exception:
                rec["metrics_asof"] = {}

        for key in macro_keys:
            pct_key = f"{key}_pct"
            curr = metrics.get(key)
            prev_val = prev_metrics.get(key)
            pct = metrics.get(pct_key)
            if curr is None or prev_val is None:
                continue
            if abs(float(curr) - float(prev_val)) >= 1e-9:
                continue
            if pct is not None and abs(float(pct)) >= 0.005:
                continue
            donor = prev_metrics.get(pct_key)
            if donor is None:
                continue
            if abs(float(donor)) < 0.005 and i >= 2:
                # 직전도 0이면 같은 가격 체인에서 비영 등락을 더 거슬러 찾음
                for j in range(i - 1, -1, -1):
                    jm = briefings[j].get("metrics") or {}
                    jv = jm.get(key)
                    jp = jm.get(pct_key)
                    if jv is None or abs(float(jv) - float(curr)) >= 1e-9:
                        break
                    if jp is not None and abs(float(jp)) >= 0.005:
                        donor = jp
                        break
            if donor is not None and (pct is None or abs(float(pct) - float(donor)) >= 1e-12):
                if pct is None or abs(float(pct)) < 0.005:
                    metrics[pct_key] = float(donor)
                    fixed += 1

        portfolio = rec.setdefault("portfolio", {})
        prev_portfolio = prev.get("portfolio") or {}
        for sym, info in list(portfolio.items()):
            if not isinstance(info, dict):
                continue
            curr = info.get("price")
            prev_info = prev_portfolio.get(sym) or {}
            prev_val = prev_info.get("price")
            pct = info.get("change_rate")
            if curr is None or prev_val is None:
                continue
            if abs(float(curr) - float(prev_val)) >= 1e-9:
                continue
            if pct is not None and abs(float(pct)) >= 0.005:
                continue
            donor = prev_info.get("change_rate")
            if donor is None:
                continue
            if abs(float(donor)) < 0.005:
                for j in range(i - 1, -1, -1):
                    jinfo = ((briefings[j].get("portfolio") or {}).get(sym) or {})
                    jv = jinfo.get("price")
                    jp = jinfo.get("change_rate")
                    if jv is None or abs(float(jv) - float(curr)) >= 1e-9:
                        break
                    if jp is not None and abs(float(jp)) >= 0.005:
                        donor = jp
                        break
            if donor is not None and (pct is None or abs(float(pct)) < 0.005):
                info["change_rate"] = float(donor)
                fixed += 1

    return briefings, fixed


def sync_raw_pct_from_briefings(briefings):
    """백필된 briefings 등락을 같은 날짜 raw/market 파일에 반영."""
    by_date = {r.get("date"): r for r in briefings if r.get("date")}
    root = data_root() / "raw" / "market"
    if not root.is_dir():
        return 0
    updated = 0
    for path in sorted(root.rglob("*.json")):
        try:
            parts = path.parts
            mi = parts.index("market")
            date_str = f"{parts[mi+1]}-{parts[mi+2]}-{parts[mi+3]}"
        except (ValueError, IndexError):
            continue
        src = by_date.get(date_str)
        if not src:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        market = payload.setdefault("market", {})
        pct = market.setdefault("pct", {})
        metrics = src.get("metrics") or {}
        changed = False
        for key, val in metrics.items():
            if key.endswith("_pct"):
                base = key[:-4]
                if pct.get(base) != val:
                    pct[base] = val
                    changed = True
            elif key in ("gasoline", "premium_gasoline", "diesel", "fear_score"):
                continue
            else:
                numeric = market.setdefault("numeric", {})
                if numeric.get(key) != val and val is not None:
                    # 가격은 건드리지 않음 — 등락만 동기화
                    pass
        portfolio = payload.setdefault("portfolio", {})
        for sym, info in (src.get("portfolio") or {}).items():
            if not isinstance(info, dict):
                continue
            dest = portfolio.setdefault(sym, {})
            if "change_rate" in info and dest.get("change_rate") != info.get("change_rate"):
                dest["change_rate"] = info.get("change_rate")
                if "name" in info:
                    dest.setdefault("name", info["name"])
                if "price" in info and dest.get("price") is None:
                    dest["price"] = info["price"]
                changed = True
        if src.get("metrics_asof") and payload.get("metrics_asof") != src.get("metrics_asof"):
            payload["metrics_asof"] = src["metrics_asof"]
            changed = True
        if changed:
            save_json_file(str(path.relative_to(data_root())), payload)
            updated += 1
    return updated


def run_backfill_fake_flat_pct():
    briefings, fixed = backfill_fake_flat_pct()
    save_briefings(briefings)
    # history.json이 있으면 동일 내용 동기화 (구 URL 폴백)
    hist = legacy_briefings_path()
    if hist.exists():
        save_json_file("history.json", briefings)
    raw_n = sync_raw_pct_from_briefings(briefings)
    series = rebuild_series_json()
    logger.info(
        f"가짜 0% 백필 완료: briefings 필드 {fixed}건, raw {raw_n}파일, "
        f"series {(series or {}).get('points') and len(series['points'])}일"
    )
    return {"fixed_fields": fixed, "raw_files": raw_n, "series_days": len((series or {}).get("points") or [])}


def save_pre_ai_market_data(numeric_data, pct_data, portfolio_map, oil_data, fear_score,
                            news_list, analysis_type, model_used, metrics_asof):
    """Gemini 호출 전 시세·근거·메타를 먼저 저장 (AI 실패해도 당일 raw 유지)."""
    date_str, kst_now = kst_date_str()
    save_raw_market(
        date_str, analysis_type, numeric_data, pct_data, portfolio_map, oil_data, fear_score,
        metrics_asof=metrics_asof,
    )
    save_evidence_market(date_str, news_list)
    save_metadata_market(
        date_str, analysis_type, kst_now.isoformat(), model_used, "collecting"
    )


def save_post_ai_market_data(reasons_dict, analysis_type, model_used, status=None):
    date_str, kst_now = kst_date_str()
    if status is None:
        status = "published" if reasons_dict else "failed"
    save_analysis_market(date_str, analysis_type, reasons_dict)
    save_metadata_market(date_str, analysis_type, kst_now.isoformat(), model_used, status)
    try:
        rebuild_series_json()
    except Exception as e:
        logger.error(f"series.json 갱신 실패: {e}")


def save_new_data_structure(numeric_data, pct_data, portfolio_map, oil_data, fear_score,
                             news_list, reasons_dict, analysis_type, model_used, metrics_asof=None):
    # 하위 호환: 한 번에 저장 (재분석 등). 일반 일간 실행은 pre/post 분리 호출.
    metrics_asof = metrics_asof or estimate_metrics_asof(analysis_type)
    save_pre_ai_market_data(
        numeric_data, pct_data, portfolio_map, oil_data, fear_score,
        news_list, analysis_type, model_used, metrics_asof,
    )
    save_post_ai_market_data(reasons_dict, analysis_type, model_used)


# ==========================================
# 3.7. pct(등락률) 재계산 - "직전 실행 대비"로 통일
# ==========================================
# ⚠️ 버그 배경: Yahoo Finance의 previousClose는 환율(KRW=X)·금(GC=F)·
# WTI(CL=F)·구리(HG=F)처럼 24시간 가까이 거래되는 자산에 대해, 우리가
# 매일 KST 기준으로 스냅샷 찍는 시점과 다른 기준점(예: 뉴욕 세션 마감)을
# 쓸 수 있음. 그 결과 Yahoo가 주는 pct와 "우리가 어제 실제로 기록했던
# 값 대비 오늘 값"이 서로 다른(심지어 부호가 반대인) 경우가 발생함.
#
# 해결: Yahoo의 pct를 그대로 믿지 않고, briefings.json의 "가장 최근
# 기록(=직전 실행 결과, 07:30 아니면 16:00)"과 직접 비교해서 우리가
# 등락률을 다시 계산한다. 하루 2번 도는 스케줄과 맞물려서, 이러면 항상
# "지난 브리핑 이후 얼마나 움직였는지"라는 명확한 기준이 생김.


def load_briefings(bucket_name=None):
    """briefings.json을 읽고, 없으면 구 history.json을 폴백으로 읽음."""
    for path in (briefings_path(), legacy_briefings_path()):
        try:
            if not path.exists():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if path == legacy_briefings_path():
                logger.info(f"구 파일 {path.name}에서 브리핑 데이터를 읽었습니다 (마이그레이션 대상)")
            return data if isinstance(data, list) else []
        except Exception as e:
            if path == briefings_path():
                logger.warning(f"{path.name} 조회 실패, 폴백 시도: {e}")
                continue
            raise
    return []


def save_briefings(bucket_name=None, briefings=None):
    # 호출 호환: save_briefings(briefings) 또는 save_briefings(None, briefings)
    if briefings is None and bucket_name is not None and not isinstance(bucket_name, str):
        briefings = bucket_name
    path = save_json_file("briefings.json", briefings or [])
    logger.info(f"브리핑 저장: {path}")
    return path


def get_previous_snapshot():
    """등락률 계산의 기준이 되는 직전 거래일 스냅샷.

    ⚠️ 오늘 레코드는 건너뛴다. briefings.json은 하루에 한 레코드라
    아침·장마감이 같은 레코드를 덮어쓰는데, 마지막 레코드를 그냥 쓰면
    같은 날 두 번째 실행부터 자기 자신과 비교해서 등락이 0%가 된다.

    2026-09-07 관측: 장마감이 두 번 돌면서(16:40 AI 실패 → 18:12 성공)
    삼성전자가 255,500 → 270,000인데 "+0.00% 상승"으로 기록됐다.
    두 번째 실행이 첫 번째 실행이 저장해 둔 270,000과 비교한 탓이다.

    브리핑 문구도 "전 거래일 대비"라고 말하므로 기준은 전날이 맞다.
    """
    try:
        briefings = load_briefings()
    except Exception as e:
        logger.warning(f"이전 스냅샷 조회 실패 (최초 실행이거나 기록 없음): {e}")
        return None

    today_str, _ = kst_date_str()
    for record in reversed(briefings or []):
        if record.get("date") != today_str:
            return record
    return None


def _preserve_source_pct_if_fake_flat(curr_val, prev_val, source_pct, recomputed_pct):
    """브리핑 간 가격이 같아 0%가 되지만, 소스는 전 거래일 등락을 준 경우 소스 pct 유지."""
    if source_pct is None:
        return recomputed_pct
    try:
        src = float(source_pct)
    except (TypeError, ValueError):
        return recomputed_pct
    if curr_val is None or prev_val is None:
        return recomputed_pct
    if abs(float(curr_val) - float(prev_val)) >= 1e-9:
        return recomputed_pct
    if abs(src) < 0.005:
        return recomputed_pct
    return src


def recompute_pct_vs_previous(numeric_data, pct_data, portfolio_map, oil_data=None, oil_diff=None):
    """등락을 직전 브리핑(오늘 제외) 기준으로 다시 계산.

    Yahoo/Opinet이 주는 자체 등락은 '직전 캘린더 거래일' 기준이라,
    주말·공휴일을 건너뛴 우리 브리핑 간격과 어긋날 수 있다.
    대시보드 차트는 briefings.json 시계열을 그대로 보여주므로,
    문장 앞머리의 등락도 같은 기준으로 맞춰야 차트와 글이 일치한다.

    2026-09-07 관측: 일반휘발유 1859.27(09-05) → 1859.31(+0.04)인데
    Opinet DIFF=-0.02를 그대로 써서 "하락"이라고 적었다.
    Opinet은 우리가 없는 중간일(추정 1859.33) 대비 등락이다.
    """
    prev = get_previous_snapshot()
    if not prev:
        logger.info("이전 스냅샷 없음 - 이번 1회만 Yahoo/Opinet 자체 등락을 그대로 사용")
        return pct_data, portfolio_map, (oil_diff or {})
    logger.info(f"등락률 기준일: {prev.get('date')} (오늘 레코드는 제외)")

    prev_metrics = prev.get("metrics", {})
    new_pct_data = dict(pct_data)
    for key in list(pct_data.keys()):
        curr_val = numeric_data.get(key)
        prev_val = prev_metrics.get(key)
        source_pct = pct_data.get(key)
        if curr_val is not None and prev_val is not None and prev_val != 0:
            recomputed = (curr_val - prev_val) / prev_val * 100
            new_pct_data[key] = _preserve_source_pct_if_fake_flat(
                curr_val, prev_val, source_pct, recomputed
            )
        # else: 이전 기록에 없는 키(신규 지표 등)는 Yahoo 자체 pct를 그대로 둠

    prev_portfolio = prev.get("portfolio", {})
    new_portfolio_map = {}
    for sym, info in portfolio_map.items():
        new_info = dict(info)
        curr_val = info.get("price")
        prev_info = prev_portfolio.get(sym)
        prev_val = prev_info.get("price") if prev_info else None
        source_pct = info.get("change_rate")
        if curr_val is not None and prev_val is not None and prev_val != 0:
            recomputed = (curr_val - prev_val) / prev_val * 100
            new_info["change_rate"] = _preserve_source_pct_if_fake_flat(
                curr_val, prev_val, source_pct, recomputed
            )
        # else: 이전 기록에 없는 종목(예: 방금 추가한 BOTZ 최초 실행)은
        # get_stock_price_any가 계산한 값을 그대로 둠
        new_portfolio_map[sym] = new_info

    new_oil_diff = dict(oil_diff or {})
    if oil_data:
        for key in ("gasoline", "premium_gasoline", "diesel"):
            curr_val = oil_data.get(key)
            prev_val = prev_metrics.get(key)
            if curr_val is not None and prev_val is not None:
                new_oil_diff[key] = curr_val - prev_val

    return new_pct_data, new_portfolio_map, new_oil_diff


def build_oil_text(oil_data, oil_diff):
    """재계산된 oil_diff 기준으로 Gemini/로그용 유가 텍스트를 다시 조립."""
    labels = {
        "gasoline": "전국 평균 일반휘발유",
        "premium_gasoline": "전국 평균 고급휘발유",
        "diesel": "전국 평균 자동차용경유",
    }
    lines = []
    for key, label in labels.items():
        price = (oil_data or {}).get(key)
        if price is None:
            continue
        diff = (oil_diff or {}).get(key, 0.0) or 0.0
        lines.append(f"• {label}: {price:,.2f}원/L ({diff:+.2f}원)")
    return "\n".join(lines) if lines else "• 전국 평균 유가: 데이터 수집 지연"


def build_market_text(numeric_data, pct_data):
    # recompute_pct_vs_previous() 이후 pct_data가 바뀌었으므로, Gemini에게
    # 넘길 텍스트도 이 최신 pct 기준으로 다시 조립함 (원래 get_market_data가
    # 만든 텍스트는 Yahoo 자체 pct가 이미 박혀 있어서 재사용 불가).
    lines = []
    for sym, name, key in MARKET_ITEMS:
        val = numeric_data.get(key)
        pct = pct_data.get(key)
        if val is None:
            lines.append(f"• {name}: 데이터 수집 지연")
            continue
        unit = "%" if "금리" in name else ""
        is_usd = (".KS" not in sym and "KRW" not in sym and "코스피" not in name and "금리" not in name)
        currency_symbol = "$" if is_usd else ""
        pct_str = f" ({pct:+.2f}%)" if pct is not None else ""
        lines.append(f"• {name}: {currency_symbol}{val:,.2f}{unit}{pct_str}")
        if key == "kospi" and numeric_data.get("btc") is not None:
            lines.append(f"• 비트코인 (원화): {numeric_data['btc']:,.2f} ({pct_data.get('btc', 0):+.2f}%)")
        elif key == "gold_intl" and numeric_data.get("gold_kr") is not None:
            gkp = pct_data.get("gold_kr")
            gkp_s = f" ({gkp:+.2f}%)" if gkp is not None else ""
            lines.append(f"• 국제 금 원화환산 (1g): {numeric_data['gold_kr']:,.2f}{gkp_s}")
    return "\n".join(lines)


def build_portfolio_text(portfolio_map):
    lines = []
    for sym, name in MY_PORTFOLIO_TICKERS:
        info = portfolio_map.get(sym)
        if not info or info.get("price") is None:
            lines.append(f"• {name}: 데이터 수집 지연")
            continue
        price = info["price"]
        pct = info.get("change_rate", 0.0) or 0.0
        is_domestic = sym.endswith(".KS")
        currency_symbol = "" if is_domestic else "$"
        lines.append(f"• {name}: {currency_symbol}{price:,.2f} ({pct:+.2f}%)")
    return "\n".join(lines)


# ==========================================
# 4. 로컬 누적 저장 (briefings.json — 구 history.json에서 개명)
# ==========================================

def save_to_s3(numeric_data, pct_data, portfolio_map, oil_data, fear_score, news_list, reasons_dict,
               metrics_asof=None):
    # 하위 호환 함수명 — 실제로는 저장소의 briefings.json에 기록
    briefings = load_briefings()

    kst_now = now_kst()
    today_str = kst_now.strftime("%Y-%m-%d")

    # ⚠️ 핵심 버그 수정: 이번 실행의 Gemini 분석이 실패해서 reasons_dict가
    # 비어있는데, 오늘 이미 다른 실행(예: 아침 07:30)이 멀쩡한 분석을
    # 저장해뒀다면, 그 멀쩡한 걸 빈 값으로 덮어쓰지 않고 그대로 보존한다.
    # (예전엔 07:30에 성공해도 16:00이 실패하면 하루치가 통째로 날아갔음)
    used_fallback_reasons = False
    if not reasons_dict:
        existing_today = next((h for h in briefings if h.get("date") == today_str), None)
        if existing_today and existing_today.get("reasons"):
            logger.warning("이번 실행 Gemini 분석 실패 - 오늘 기존에 저장된 분석 결과를 유지합니다.")
            reasons_dict = existing_today["reasons"]
            used_fallback_reasons = True

    record = {
        "date": today_str,
        # 대시보드 Live 뱃지/마지막 업데이트 표시용 (KST ISO)
        "updatedAt": kst_now.isoformat(),
        "metrics_asof": metrics_asof or {},
        "metrics": {
            "usdkrw": numeric_data.get("usdkrw"),
            "usdkrw_pct": pct_data.get("usdkrw"),
            "kospi": numeric_data.get("kospi"),
            "kospi_pct": pct_data.get("kospi"),
            "nasdaq": numeric_data.get("nasdaq"),
            "nasdaq_pct": pct_data.get("nasdaq"),
            "sp500": numeric_data.get("sp500"),
            "sp500_pct": pct_data.get("sp500"),
            "us_base": numeric_data.get("us_base"),
            "us_base_pct": pct_data.get("us_base"),
            "kr_base": numeric_data.get("kr_base"),
            "kr_base_pct": pct_data.get("kr_base"),
            "us10y": numeric_data.get("us10y"),
            "us10y_pct": pct_data.get("us10y"),
            "kr10y": numeric_data.get("kr10y"),
            "kr10y_pct": pct_data.get("kr10y"),
            "wti": numeric_data.get("wti"),
            "wti_pct": pct_data.get("wti"),
            "gold_intl": numeric_data.get("gold_intl"),
            "gold_intl_pct": pct_data.get("gold_intl"),
            "gold_kr": numeric_data.get("gold_kr"),
            "gold_kr_pct": pct_data.get("gold_kr"),
            "btc": numeric_data.get("btc"),
            "btc_pct": pct_data.get("btc"),
            "gasoline": oil_data.get("gasoline"),
            "premium_gasoline": oil_data.get("premium_gasoline"),
            "diesel": oil_data.get("diesel"),
            "fear_score": fear_score
        },
        "portfolio": portfolio_map,
        "news": news_list,
        "reasons": reasons_dict or {},
        "reason": (reasons_dict or {}).get("overall", "시장 동향 분석 중")
    }

    briefings = [h for h in briefings if h.get("date") != today_str]
    briefings.append(record)
    # 장기 차트는 series.json이 담당. briefings는 일별 브리핑 본문이므로
    # 개수 상한(예: 180)으로 잘라내지 않는다.

    save_briefings(briefings)
    logger.info("briefings.json 저장 완료")
    return used_fallback_reasons

def send_slack(text):
    webhook_url = clean_str(os.environ.get("SLACK_WEBHOOK_URL", ""))
    if not webhook_url:
        raise ValueError("SLACK_WEBHOOK_URL이 없습니다.")
    http_post_json(webhook_url, {"text": text}, timeout=10)


# ==========================================
# 5. 주간 리포트 (토요일 07:30 KST)
# ==========================================
# 주말엔 국내/미국 장이 다 안 열리므로, 토요일 아침 시점에 이미 그 주(월~금)
# 데이터가 완결되어 있음. 새로운 시세 수집은 하지 않고 briefings.json에 이미
# 쌓인 일별 기록을 집계만 함. 숫자는 전부 코드가 계산하고, Gemini는 "원인
# 서술"과 "차주 예정 이벤트 사실 나열"만 맡음 (일간 브리핑과 동일한 원칙).


# 주간 집계 대상 키 (macro numeric_data 키 -> 표시용 라벨/통화/단위)
WEEKLY_MACRO_SPECS = [
    ("wti", "WTI", "$", "", 2),
    ("gold_intl", "국제 금", "$", "", 1),
    ("kospi", "코스피", "", "", 1),
    ("nasdaq", "나스닥", "", "", 1),
    ("us_base", "미국 기준금리", "", "%", 2),
    ("kr_base", "한국 기준금리", "", "%", 2),
    ("us10y", "미 국채금리(10Y)", "", "%", 2),
    ("kr10y", "한국 국채금리(10Y)", "", "%", 2),
]


def get_full_briefings():
    try:
        return load_briefings()
    except Exception as e:
        logger.error(f"briefings.json 조회 실패: {e}")
        return []


# 하위 호환 별칭
def get_full_history():
    return get_full_briefings()


def get_weekday_records(count=10):
    # 토/일 기록(있다면)은 제외하고, 월~금 평일 기록만 최근 순으로 최대
    # count개 반환. 이번 주 5개 + 전주 5개를 한 번에 가져오는 용도.
    history = get_full_history()
    weekday_records = []
    for h in history:
        try:
            d = datetime.datetime.strptime(h["date"], "%Y-%m-%d")
        except Exception:
            continue
        if d.weekday() < 5:  # 0=월 ... 4=금
            weekday_records.append(h)
    weekday_records.sort(key=lambda h: h["date"])
    return weekday_records[-count:]


def compute_weekly_change(this_week, last_week, get_value_fn):
    # this_week/last_week: 레코드 리스트. get_value_fn(record) -> 숫자|None
    if not this_week:
        return None
    start_val = get_value_fn(this_week[0])
    end_val = get_value_fn(this_week[-1])
    if start_val is None or end_val is None or start_val == 0:
        return {"start": start_val, "end": end_val, "pct_this_week": None, "pct_vs_last_week": None}

    pct_this_week = (end_val - start_val) / start_val * 100

    pct_vs_last_week = None
    if last_week:
        last_week_end = get_value_fn(last_week[-1])
        if last_week_end:
            pct_vs_last_week = (end_val - last_week_end) / last_week_end * 100

    return {"start": start_val, "end": end_val, "pct_this_week": pct_this_week, "pct_vs_last_week": pct_vs_last_week}


def compute_weekly_metrics(this_week, last_week):
    macro = {}
    for key, label, currency, unit, decimals in WEEKLY_MACRO_SPECS:
        macro[key] = compute_weekly_change(this_week, last_week, lambda h, k=key: h.get("metrics", {}).get(k))

    portfolio = {}
    for sym, name in MY_PORTFOLIO_TICKERS:
        portfolio[sym] = compute_weekly_change(
            this_week, last_week,
            lambda h, s=sym: (h.get("portfolio", {}).get(s) or {}).get("price")
        )

    fear_scores = []
    for h in this_week:
        score = h.get("metrics", {}).get("fear_score")
        try:
            d = datetime.datetime.strptime(h["date"], "%Y-%m-%d")
            day_label = ["월", "화", "수", "목", "금"][d.weekday()]
        except Exception:
            day_label = "?"
        fear_scores.append((day_label, score))

    return macro, portfolio, fear_scores


def find_biggest_mover(portfolio_metrics):
    # 이번 주 등락률(절대값) 기준으로 가장 크게 움직인 종목 (히어로용)
    best_sym, best_change = None, None
    for sym, name in MY_PORTFOLIO_TICKERS:
        m = portfolio_metrics.get(sym)
        if not m or m.get("pct_this_week") is None:
            continue
        if best_change is None or abs(m["pct_this_week"]) > abs(best_change):
            best_sym, best_change = sym, m["pct_this_week"]
    return best_sym, best_change


def search_stock_news(query, max_items=5):
    # Google News RSS 키워드 검색 - API 키 발급 없이 바로 사용 가능.
    # 우리가 지정한 종목명으로 직접 검색하는 것이므로, "AI가 알아서 검색"이
    # 아니라 "우리가 지정한 소스에서 가져온다"는 원칙에 부합함.
    try:
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=ko&gl=KR&ceid=KR:ko"
        xml_data = http_get(url, timeout=6)
        root = ET.fromstring(xml_data)
        items = root.findall('.//item')[:max_items]
        results = []
        for item in items:
            title_el = item.find('title')
            pubdate_el = item.find('pubDate')
            if title_el is not None and title_el.text:
                results.append({
                    "title": title_el.text.strip(),
                    "publishedAt": pubdate_el.text.strip() if pubdate_el is not None and pubdate_el.text else None,
                })
        return results
    except Exception as e:
        logger.warning(f"'{query}' 뉴스 검색 실패: {e}")
        return []


# 주간/월간 "차주·차월 체크"용. 종목명만 치면 주가·제품 기사가 대부분이라
# 발표·시위 같은 일정 뉴스가 묻힌다. (2026-09-05 주간: 아이폰18 발표·삼성
# 동행노조 시위가 언론에 있는데도 전부 '없음'으로 나옴)
_EVENT_QUERY_TEMPLATES = [
    "{name} (발표 OR 공개 OR 출시 OR 이벤트) when:{when}",
    "{name} (파업 OR 시위 OR 노조 OR 집회 OR 실적) when:{when}",
]
_TICKER_EVENT_EXTRA = {
    "AAPL": ["아이폰 (발표 OR 공개 OR 이벤트 OR 예약) when:{when}"],
    "005930.KS": ["삼성전자 (동행노조 OR 시위 OR 집회 OR 파업) when:{when}"],
    "BOTZ": ["BOTZ ETF (실적 OR 편입 OR 리밸런싱) when:{when}", "로봇 ETF (출시 OR 실적) when:{when}"],
    "SPCX": ["스페이스X (상장 OR 락업 OR 발사 OR 공모) when:{when}", "SPCX (락업 OR 해제 OR 실적) when:{when}"],
    "NVDA": ["엔비디아 (실적 OR 발표 OR 출시 OR GTC) when:{when}"],
    "TSLA": ["테슬라 (공개 OR 출시 OR 실적 OR 로보택시 OR 사이버캡) when:{when}"],
    "MSFT": ["마이크로소프트 (실적 OR 공개 OR 빌드 OR Azure) when:{when}"],
}

# 일정 검색용 짧은 이름. 표시명에 괄호·ETF가 섞이면 검색이 깨진다.
_TICKER_SEARCH_NAME = {
    "NVDA": "엔비디아",
    "AAPL": "애플",
    "TSLA": "테슬라",
    "005930.KS": "삼성전자",
    "MSFT": "마이크로소프트",
    "SPCX": "스페이스X",
    "BOTZ": "BOTZ",
}

# 주간=최근 3주, 월간=차월까지 커버하려고 더 길게.
_PERIOD_NEWS_WHEN = {
    "주": "21d",
    "달": "60d",
}


def _dedupe_news(items, limit):
    seen, out = set(), []
    for it in items:
        title = (it or {}).get("title") or ""
        key = re.sub(r"\s+", "", title)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(it)
        if len(out) >= limit:
            break
    return out


_EVENT_TITLE_HINT = re.compile(
    r"발표|공개|출시|이벤트|파업|시위|집회|노조|실적|예약|임박|예고|체크|일정"
)


def search_stock_event_news(symbol, name, max_items=6, period_word="주"):
    """예정 일정(발표·출시·시위 등)에 가까운 헤드라인만 모은다.

    period_word가 "달"이면 when:60d로 차월 일정을 더 넓게 커버한다.
    """
    when = _PERIOD_NEWS_WHEN.get(period_word, "21d")
    search_name = _TICKER_SEARCH_NAME.get(symbol, name)
    queries = [t.format(name=search_name, when=when) for t in _TICKER_EVENT_EXTRA.get(symbol, [])]
    queries.extend(t.format(name=search_name, when=when) for t in _EVENT_QUERY_TEMPLATES)
    collected = []
    for q in queries:
        collected.extend(search_stock_news(q, max_items=4))
    deduped = _dedupe_news(collected, limit=max_items * 3)
    hinted = [it for it in deduped if _EVENT_TITLE_HINT.search(it.get("title") or "")]
    rest = [it for it in deduped if it not in hinted]
    return (hinted + rest)[:max_items]


# 애플은 공홈에 이벤트 ICS를 올려 둔다. 뉴스 검색보다 이게 1순위.
# https://www.apple.com/kr/apple-events/home/assets/event/event.ics
APPLE_EVENT_ICS_URLS = [
    "https://www.apple.com/kr/apple-events/home/assets/event/event.ics",
]


def _unfold_ics(text):
    # RFC 5545: 긴 줄은 CRLF + 공백/탭으로 접힌다.
    return re.sub(r"\r?\n[ \t]", "", text)


def _parse_ics_dt(prop_key, prop_val):
    """ICS DTSTART/DTEND → timezone-aware datetime (가능하면)."""
    # DTSTART;TZID=America/Los_Angeles:20260909T100000
    # DTSTART:20260909T170000Z
    tz_name = None
    m = re.search(r"TZID=([^;:]+)", prop_key or "")
    if m:
        tz_name = m.group(1)
    raw = (prop_val or "").strip()
    if raw.endswith("Z"):
        return datetime.datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=datetime.timezone.utc)
    if "T" in raw:
        dt = datetime.datetime.strptime(raw, "%Y%m%dT%H%M%S")
    else:
        dt = datetime.datetime.strptime(raw, "%Y%m%d")
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            return dt.replace(tzinfo=ZoneInfo(tz_name))
        except Exception:
            pass
    return dt.replace(tzinfo=datetime.timezone.utc)


def parse_ics_events(ics_text):
    text = _unfold_ics(ics_text or "")
    events = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S | re.I):
        fields = {}
        for line in block.splitlines():
            line = line.strip()
            if not line or ":" not in line:
                continue
            key, val = line.split(":", 1)
            name = key.split(";")[0].upper()
            fields[name] = (key, val)
        if "DTSTART" not in fields:
            continue
        start = _parse_ics_dt(*fields["DTSTART"])
        end = _parse_ics_dt(*fields["DTEND"]) if "DTEND" in fields else None
        summary = fields.get("SUMMARY", ("", ""))[1].strip() or "Apple 이벤트"
        desc = fields.get("DESCRIPTION", ("", ""))[1].strip()
        location = fields.get("LOCATION", ("", ""))[1].strip()
        events.append({
            "summary": summary,
            "description": desc,
            "location": location,
            "start": start,
            "end": end,
        })
    return events


def fetch_apple_official_events():
    """애플 공홈 ICS에서 공식 이벤트 일정을 읽는다."""
    for url in APPLE_EVENT_ICS_URLS:
        try:
            raw = http_get(url, timeout=8)
            # 404 HTML이 오면 ICS가 아님
            if "BEGIN:VCALENDAR" not in raw:
                logger.warning(f"Apple ICS가 캘린더가 아님: {url}")
                continue
            events = parse_ics_events(raw)
            logger.info(f"Apple 공식 ICS {len(events)}건 ({url})")
            return events
        except Exception as e:
            logger.warning(f"Apple ICS 조회 실패 ({url}): {e}")
    return []


def next_period_date_window(period_word, now=None):
    """차주/차월로 볼 날짜 구간 (KST date)."""
    now = now or now_kst()
    today = now.date()
    if period_word == "달":
        if today.month == 12:
            start = datetime.date(today.year + 1, 1, 1)
            end = datetime.date(today.year + 1, 1, 31)
        else:
            start = datetime.date(today.year, today.month + 1, 1)
            # 다음달 말일
            if today.month + 1 == 12:
                end = datetime.date(today.year, 12, 31)
            else:
                end = datetime.date(today.year, today.month + 2, 1) - datetime.timedelta(days=1)
        return start, end
    # 차주: 내일부터 14일 (토요 실행이면 월~금+α를 넉넉히 커버)
    start = today + datetime.timedelta(days=1)
    end = today + datetime.timedelta(days=14)
    return start, end


def apple_events_as_news_items(events, window_start, window_end):
    """공식 이벤트를 AI 프롬프트용 '뉴스' 항목으로 바꾼다. 창 안의 것만."""
    items = []
    kst = datetime.timezone(datetime.timedelta(hours=9))
    for ev in events or []:
        start = ev.get("start")
        if start is None:
            continue
        start_kst = start.astimezone(kst) if start.tzinfo else start.replace(tzinfo=kst)
        d = start_kst.date()
        if d < window_start or d > window_end:
            continue
        when = start_kst.strftime("%Y-%m-%d %H:%M KST")
        title = f"[공식 캘린더] {ev.get('summary') or 'Apple 이벤트'} — {when}"
        if ev.get("description"):
            title = f"{title} · {ev['description'][:80]}"
        items.append({
            "title": title,
            "publishedAt": when,
            "official": True,
            "start_kst": start_kst,
            "summary": ev.get("summary") or "Apple 이벤트",
        })
    return items


def format_apple_official_event_line(item):
    when = item["start_kst"].strftime("%m/%d %H:%M KST")
    return (
        f"{item['summary']} 공식 일정({when}). "
        f"신제품·서비스 공개를 앞두고 기대가 주가에 선반영되기 쉽고, "
        f"당일·익일에는 발표 내용(가격·스펙·출시 일정)과 시장 눈높이의 간격에 따라 "
        f"변동성이 커지며 공급망·경쟁 스마트폰 종목으로 파급될 수 있습니다."
    )

# ==========================================
# 3.7. OpenAI (주간/월간 리포트 전용)
# ==========================================
# 일간 브리핑은 Gemini, 주간·월간만 GPT-6 Luna.
# 단가 참고(2026-09): Luna 입력 $0.10 / 출력 $0.50 per 1M → 월 수 회면 $3 한도 여유.
OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"
OPENAI_HTTP_TIMEOUT = int(os.environ.get("OPENAI_HTTP_TIMEOUT", "120"))
OPENAI_MAX_RETRIES = int(os.environ.get("OPENAI_MAX_RETRIES", "3"))
OPENAI_RETRY_DELAY_SEC = 5
_openai_model_env = clean_str(os.environ.get("OPENAI_MODEL", ""))
OPENAI_MODEL = _openai_model_env or "gpt-6-luna"
_openai_effort_env = clean_str(os.environ.get("OPENAI_REASONING_EFFORT", ""))
OPENAI_REASONING_EFFORT = _openai_effort_env or "medium"


def call_openai_json(messages, timeout=None, context_label="OpenAI"):
    """Chat Completions + JSON object. 반환: (parsed_dict, model_name) 또는 (None, None)."""
    api_key = clean_str(os.environ.get("OPENAI_API_KEY", ""))
    if not api_key:
        logger.error(f"❌ OPENAI_API_KEY 없음 - {context_label} 생략")
        return None, None

    timeout = timeout or OPENAI_HTTP_TIMEOUT
    model = OPENAI_MODEL
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": messages,
        "response_format": {"type": "json_object"},
        "max_completion_tokens": 8192,
        # gpt-6-luna 등 reasoning 모델: 주·월 리포트는 medium으로 디테일 확보
        "reasoning_effort": OPENAI_REASONING_EFFORT,
    }
    logger.info(
        f"{context_label}: model={model}, reasoning_effort={OPENAI_REASONING_EFFORT}"
    )

    for attempt in range(1, OPENAI_MAX_RETRIES + 1):
        try:
            raw = http_post_json(OPENAI_API_URL, payload, headers=headers, timeout=timeout)
            res = json.loads(raw)
            choices = res.get("choices") or []
            if not choices:
                logger.error(f"{context_label} choices 비어 있음 (시도 {attempt}): {str(res)[:400]}")
                if attempt < OPENAI_MAX_RETRIES:
                    time.sleep(OPENAI_RETRY_DELAY_SEC)
                    continue
                return None, None
            message = (choices[0] or {}).get("message") or {}
            text_out = message.get("content") or ""
            if isinstance(text_out, list):
                # 일부 응답이 content parts 배열일 수 있음
                text_out = "\n".join(
                    p.get("text", "") for p in text_out if isinstance(p, dict)
                )
            parsed = _parse_json_object(text_out)
            if parsed is None:
                logger.error(
                    f"{context_label} JSON 파싱 실패 (시도 {attempt}): {str(text_out)[:500]}"
                )
                if attempt < OPENAI_MAX_RETRIES:
                    time.sleep(OPENAI_RETRY_DELAY_SEC)
                    continue
                return None, None
            if not _is_usable_analysis(parsed, context_label):
                logger.error(
                    f"{context_label} 내용 부족 (시도 {attempt}): {str(parsed)[:300]}"
                )
                if attempt < OPENAI_MAX_RETRIES:
                    time.sleep(OPENAI_RETRY_DELAY_SEC)
                    continue
                return None, None
            logger.info(f"✅ {context_label} 성공 (모델: {model}, 시도: {attempt})")
            return parsed, model
        except urllib.error.HTTPError as e:
            if e.code in CAPACITY_HTTP_CODES or e.code in TRANSIENT_HTTP_CODES:
                logger.warning(
                    f"{context_label} HTTP {e.code} (시도 {attempt}/{OPENAI_MAX_RETRIES})"
                )
                if attempt < OPENAI_MAX_RETRIES:
                    time.sleep(OPENAI_RETRY_DELAY_SEC * attempt)
                    continue
            logger.error(f"{context_label} HTTP 실패 (모델: {model}): {e}")
            return None, None
        except Exception as e:
            if _is_transient_network_error(e) and attempt < OPENAI_MAX_RETRIES:
                logger.warning(f"{context_label} 네트워크/타임아웃 (시도 {attempt}): {e}")
                time.sleep(OPENAI_RETRY_DELAY_SEC)
                continue
            logger.error(f"{context_label} 호출 실패: {e}")
            return None, None
    return None, None


def get_period_ai_analysis(macro_metrics, portfolio_metrics, period_news_titles, per_symbol_news,
                            period_word="주", next_period_word="차주", per_symbol_event_news=None):
    # period_word: "주" 또는 "달" / next_period_word: "차주" 또는 "차월"
    # 주간·월간은 GPT(OpenAI) 우선. 키 없거나 실패 시에만 Gemini 폴백.
    # 등락률 요약 텍스트는 전부 코드가 계산한 값만 사용 (숫자 할루시네이션 방지)

    macro_lines = []
    for key, label, currency, unit, decimals in WEEKLY_MACRO_SPECS:
        m = macro_metrics.get(key)
        if m and m.get("pct_this_week") is not None:
            macro_lines.append(
                f"• {label}: {_fmt_num(m['start'], decimals)}{unit} → "
                f"{_fmt_num(m['end'], decimals)}{unit} (이번 {period_word} {_pct_str(m['pct_this_week'])})"
            )
    macro_text = "\n".join(macro_lines)

    portfolio_lines = []
    for sym, name in MY_PORTFOLIO_TICKERS:
        m = portfolio_metrics.get(sym)
        if m and m.get("pct_this_week") is not None:
            portfolio_lines.append(
                f"• {name}: {_fmt_num(m['start'], 2)} → {_fmt_num(m['end'], 2)} "
                f"(이번 {period_word} {_pct_str(m['pct_this_week'])})"
            )
    portfolio_text = "\n".join(portfolio_lines)

    news_text = "\n".join([f"• {t}" for t in period_news_titles])

    def _fmt_symbol_news(bucket):
        parts = []
        for sym, name in MY_PORTFOLIO_TICKERS:
            items = (bucket or {}).get(sym, [])
            if not items:
                continue
            lines = "\n".join(
                [f"  - {it['title']} ({it.get('publishedAt', '날짜 미상')})" for it in items]
            )
            parts.append(f"[{name}]\n{lines}")
        return "\n\n".join(parts) if parts else "(수집된 뉴스 없음)"

    per_symbol_news_text = _fmt_symbol_news(per_symbol_news)
    per_symbol_event_text = _fmt_symbol_news(per_symbol_event_news)

    system_prompt = (
        f"당신은 여의도 수석 스트래티지스트입니다. "
        f"주간·월간 마켓 리포트를 디테일하고 명확한 한국어로 작성합니다. "
        f"출력은 반드시 JSON 객체 하나만."
    )

    user_prompt = f"""아래는 이번 {period_word}(평일 기준) 시장 데이터와 뉴스입니다.
풍부하고 구체적인 분석으로 작성하세요. 모호한 문장("흐름이 있다", "관심이 모인다")만으로 끝내지 마세요.

[매우 중요 - 숫자 금지]
- 등락률/가격은 데이터에 이미 있습니다. 본문에 새 숫자를 만들지 말고, 원인·경로·해석만 쓰세요.
- "상승/하락한다"처럼 단정 방향·목표가·매수/매도 조언 금지.

[issue_analysis — 이번 {period_word} 이슈, 길게·명확하게]
- 임팩트 큰 이슈를 **2~3개** 고르세요.
- 이슈마다 다음을 빠짐없이: (1) 무엇이 있었는지 사실 (2) 왜 시장이 반응했는지 원인
  (3) 거시·환율·금리·섹터 중 어디에 닿는지 (4) 보유 종목/관심 자산과의 연결
- 전체 **8~12문장** 분량. 이슈 사이에 문단을 나누듯 서술해도 됩니다(한 문자열).

[next_period_events — {next_period_word} 체크]
- [종목별 예정 일정 뉴스] 우선, 없으면 [종목별 일반 뉴스] 보조.
- "[공식 캘린더]" 제목은 회사 공식 → 최우선 반영.
- 발표·공개·출시·실적·파업·시위 등 **일정 신호**가 있으면 채우세요.
- 없으면 반드시 "확인된 예정 이벤트 없음". 없는 일정을 지어내지 마세요.
- 일정이 있으면 **3~4문장**: 언제·무엇 / 주가에 닿는 경로 / 시장이 보는 해석 축 /
  변동성·수급·섹터 파급 중 하나 이상.

JSON 포맷:
{{
  "issue_analysis": "이번 {period_word} 이슈 2~3개 · 원인·파급·포트 연결 · 8~12문장",
  "next_period_events": {{
    "NVDA": "일정+영향 경로 3~4문장 또는 '확인된 예정 이벤트 없음'",
    "AAPL": "...",
    "TSLA": "...",
    "005930.KS": "...",
    "MSFT": "...",
    "SPCX": "...",
    "BOTZ": "..."
  }}
}}

[이번 {period_word} 거시/자원 지표]
{macro_text}

[이번 {period_word} 보유·관심 종목]
{portfolio_text}

[이번 {period_word} 수집된 일반 뉴스 헤드라인]
{news_text}

[종목별 예정 일정 뉴스]  ← next_period_events 1순위
{per_symbol_event_text}

[종목별 일반 뉴스]
{per_symbol_news_text}
"""

    context_label = f"{period_word}간 AI 분석(GPT)"
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    parsed, model = call_openai_json(
        messages, timeout=OPENAI_HTTP_TIMEOUT, context_label=context_label
    )
    if parsed:
        return parsed, model

    # GPT 실패/키 없음 → Gemini 폴백 (리포트가 빈 이슈로 나가지 않게)
    gemini_key = clean_str(os.environ.get("GEMINI_API_KEY", ""))
    if not gemini_key:
        logger.error(f"{period_word}간 AI: OpenAI 실패·폴백 Gemini 키도 없음")
        return None, None

    logger.warning(f"{period_word}간 AI: OpenAI 실패 — Gemini 폴백 시도")
    gemini_payload = {
        "contents": [{"parts": [{"text": system_prompt + "\n\n" + user_prompt}]}],
        "generationConfig": {
            "thinkingConfig": {"thinkingLevel": "medium"},
            "responseMimeType": "application/json",
            "maxOutputTokens": 8192,
        },
    }
    return call_gemini_json(
        gemini_payload,
        {"x-goog-api-key": gemini_key},
        timeout=GEMINI_HTTP_TIMEOUT,
        context_label=f"{period_word}간 AI 분석(Gemini폴백)",
    )


# 하위 호환용 별칭 (기존 코드에서 get_weekly_ai_analysis로 호출하던 부분)
def get_weekly_ai_analysis(macro_metrics, portfolio_metrics, weekly_news_titles, per_symbol_news):
    result, model = get_period_ai_analysis(macro_metrics, portfolio_metrics, weekly_news_titles, per_symbol_news,
                                            period_word="주", next_period_word="차주")
    if result and "next_period_events" in result:
        result["next_week_events"] = result.pop("next_period_events")
    return result, model


def get_korean_holidays_next_week():
    # 다음 주 국내 증시 휴장일 - 사실(고정 달력) 기반
    kst_now = now_kst()
    next_monday = kst_now + datetime.timedelta(days=(7 - kst_now.weekday()))
    holidays = []
    for i in range(5):
        d = next_monday + datetime.timedelta(days=i)
        if d.strftime("%Y-%m-%d") in KRX_HOLIDAYS_2026:
            holidays.append(d.strftime("%m/%d(") + ["월", "화", "수", "목", "금"][i] + ")")
    return holidays


def get_korean_holidays_in_month(year, month):
    # 특정 월 전체의 국내 증시 휴장일 (월간 리포트의 "차월 체크"용)
    holidays = []
    d = datetime.date(year, month, 1)
    while d.month == month:
        if d.strftime("%Y-%m-%d") in KRX_HOLIDAYS_2026:
            weekday_kr = ["월", "화", "수", "목", "금", "토", "일"][d.weekday()]
            holidays.append(d.strftime(f"%m/%d({weekday_kr})"))
        d += datetime.timedelta(days=1)
    return holidays


def build_period_report_html(period_label, date_range, macro_metrics, portfolio_metrics,
                              fear_scores, issue_analysis, next_period_events, biggest_mover_text,
                              holiday_text, title_word="주간", period_word="주", next_period_word="차주"):
    # period_label: "2026-W36" 또는 "2026-09" 같은 리포트 식별자 (S3 키/타이틀용)
    # title_word: "주간"/"월간", period_word: "주"/"달", next_period_word: "차주"/"차월"
    def row(label, m, currency="", unit="", decimals=1):
        if not m or m.get("pct_this_week") is None:
            return f'<tr><td class="label">{label}</td><td colspan="2" class="muted">데이터 부족</td></tr>'
        this_cls = "flat" if abs(m["pct_this_week"]) < 0.005 else ("up" if m["pct_this_week"] > 0 else "down")
        vs_html = "N/A"
        vs_cls = "muted"
        if m.get("pct_vs_last_week") is not None:
            vs = m["pct_vs_last_week"]
            vs_cls = "flat" if abs(vs) < 0.005 else ("up" if vs > 0 else "down")
            vs_html = f'{vs:+.2f}{"%p" if unit == "%" else "%"}'
        return f'''<tr>
          <td class="label">{label}</td>
          <td class="num">{currency}{_fmt_num(m["start"], decimals)}{unit} → {currency}{_fmt_num(m["end"], decimals)}{unit}
            <span class="{this_cls}">({m["pct_this_week"]:+.2f}{"%p" if unit == "%" else "%"})</span></td>
          <td class="num {vs_cls}">{vs_html}</td>
        </tr>'''

    macro_rows = "".join([row(label, macro_metrics.get(key), currency, unit, decimals)
                           for key, label, currency, unit, decimals in WEEKLY_MACRO_SPECS])

    portfolio_rows_parts = []
    for sym, name in MY_PORTFOLIO_TICKERS:
        is_domestic = sym.endswith(".KS")
        currency = "" if is_domestic else "$"
        unit = "원" if is_domestic else ""
        portfolio_rows_parts.append(row(name, portfolio_metrics.get(sym), currency, unit, 2))
    portfolio_rows = "".join(portfolio_rows_parts)

    fear_avg = None
    valid_scores = [s for _, s in fear_scores if s is not None]
    if valid_scores:
        fear_avg = sum(valid_scores) / len(valid_scores)
    fear_labels = json.dumps([d for d, _ in fear_scores], ensure_ascii=False)
    fear_values = json.dumps([s for _, s in fear_scores])

    events_html_parts = []
    for sym, name in MY_PORTFOLIO_TICKERS:
        text = (next_period_events or {}).get(sym, "확인된 예정 이벤트 없음")
        is_none = "없음" in text
        name_style = 'style="color:#475569;"' if is_none else ''
        impact_cls = "impact empty" if is_none else "impact"
        events_html_parts.append(f'''
        <div class="event">
          <div class="name" {name_style}>{name}</div>
          <div class="{impact_cls}">{text}</div>
        </div>''')
    events_html = "".join(events_html_parts)

    prev_period_word = "전주" if period_word == "주" else "전월"

    return f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title_word} 마켓 리포트 · {date_range}</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin:0; background:#0b1120; color:#e2e8f0; font-family:'Pretendard',-apple-system,'Malgun Gothic',sans-serif; -webkit-font-smoothing:antialiased; }}
  .num {{ font-variant-numeric: tabular-nums; }}
  .wrap {{ max-width:720px; margin:0 auto; padding:0 20px 60px; }}
  .hero {{ padding:56px 0 40px; border-bottom:1px solid #1e293b; }}
  .hero .eyebrow {{ color:#64748b; font-size:13px; margin-bottom:10px; }}
  .hero .headline {{ font-size:34px; font-weight:800; line-height:1.3; letter-spacing:-0.5px; color:#f8fafc; }}
  section {{ padding:36px 0; border-bottom:1px solid #1e293b; }}
  section:last-of-type {{ border-bottom:none; }}
  h2 {{ font-size:15px; font-weight:700; color:#f1f5f9; margin:0 0 20px; }}
  h3 {{ font-size:12px; font-weight:600; color:#64748b; margin:24px 0 10px; }}
  h3:first-of-type {{ margin-top:0; }}
  table {{ width:100%; border-collapse:collapse; font-size:13.5px; }}
  th {{ text-align:right; color:#475569; font-weight:500; font-size:11px; padding:0 0 8px; }}
  th:first-child {{ text-align:left; }}
  td {{ padding:9px 0; border-top:1px solid #1e293b; }}
  td:not(:first-child) {{ text-align:right; }}
  .label {{ color:#cbd5e1; }}
  .up {{ color:#4ade80; }} .down {{ color:#f87171; }} .flat {{ color:#94a3b8; }} .muted {{ color:#64748b; }}
  .issue p {{ font-size:14.5px; line-height:1.85; color:#cbd5e1; margin:0; white-space:pre-line; }}
  .event {{ padding:14px 0; border-top:1px solid #1e293b; }}
  .event:first-of-type {{ border-top:none; }}
  .event .name {{ font-size:14px; color:#f1f5f9; font-weight:600; }}
  .event .impact {{ font-size:13.5px; color:#cbd5e1; margin-top:6px; line-height:1.7; }}
  .event .impact.empty {{ color:#475569; font-size:12.5px; }}
  .holiday-note {{ background:#131b2e; border:1px solid #1e293b; border-radius:10px; padding:12px 16px; font-size:13px; color:#cbd5e1; margin-bottom:22px; }}
  .chart-box {{ height:180px; margin-top:4px; }}
  footer {{ padding:28px 0 8px; }}
  footer p {{ font-size:11.5px; color:#475569; line-height:1.6; margin:0 0 14px; }}
  footer a {{ color:#38bdf8; text-decoration:none; font-size:13px; }}
</style></head>
<body><div class="wrap">
  <div class="hero">
    <div class="eyebrow">{title_word} 마켓 리포트 · {date_range}</div>
    <div class="headline">{biggest_mover_text}</div>
  </div>
  <section>
    <h2>📈 이번 {period_word} 흐름</h2>
    <h3>거시 · 자원 · 금리</h3>
    <table><tr><th>지표</th><th>이번 {period_word}</th><th>{prev_period_word} 대비</th></tr>{macro_rows}</table>
    <h3>보유 · 관심 종목</h3>
    <table><tr><th>종목</th><th>이번 {period_word}</th><th>{prev_period_word} 대비</th></tr>{portfolio_rows}</table>
    <h3>심리지수 (공포·탐욕)</h3>
    <div class="chart-box"><canvas id="fearGreedChart"></canvas></div>
    <p style="font-size:13px; color:#cbd5e1; margin-top:12px;">
      이번 {period_word} 평균 <strong style="color:#f1f5f9;">{f"{fear_avg:.0f}점" if fear_avg is not None else "N/A"}</strong>
    </p>
  </section>
  <section class="issue">
    <h2>🔍 이번 {period_word} 이슈 분석</h2>
    <p>{issue_analysis or "분석 데이터를 생성하지 못했습니다."}</p>
  </section>
  <section>
    <h2>📆 {next_period_word} 체크</h2>
    <div class="holiday-note">🗓️ {next_period_word} 국내 증시 휴장일: <strong>{holiday_text}</strong></div>
    {events_html}
  </section>
  <footer>
    <p>※ {next_period_word} 체크는 수집된 뉴스·공식 캘린더 기준의 일정과, 그 일정이 주가에 닿는 경로(선반영·변동성·수급·섹터 파급 등)를 함께 적습니다. 매수·매도 조언은 포함하지 않습니다.</p>
    <p><a href="../">← 마켓 팩터 대시보드</a></p>
  </footer>
</div>
<script>
  const ctx = document.getElementById('fearGreedChart').getContext('2d');
  new Chart(ctx, {{
    type: 'line',
    data: {{ labels: {fear_labels}, datasets: [{{
      data: {fear_values}, borderColor: '#38bdf8', backgroundColor: '#38bdf822',
      borderWidth: 2.5, fill: true, tension: 0.3, pointRadius: 4,
      pointBackgroundColor: (c) => {{ const v = c.raw; if (v>=75) return '#22c55e'; if (v>=55) return '#4ade80'; if (v>=45) return '#eab308'; if (v>=25) return '#f97316'; return '#ef4444'; }},
      pointBorderColor: '#0b1120', pointBorderWidth: 2
    }}]}},
    options: {{ responsive:true, maintainAspectRatio:false, plugins:{{legend:{{display:false}}}},
      scales: {{ y: {{min:0,max:100,grid:{{color:'#1e293b'}},ticks:{{color:'#64748b',stepSize:25}}}}, x:{{grid:{{display:false}},ticks:{{color:'#64748b'}}}} }} }}
  }});
</script>
</body></html>"""


# 하위 호환용 별칭
def build_weekly_report_html(week_label, date_range, macro_metrics, portfolio_metrics,
                              fear_scores, issue_analysis, next_week_events, biggest_mover_text):
    holidays = get_korean_holidays_next_week()
    holiday_text = ", ".join(holidays) if holidays else "없음 (정상 5거래일)"
    return build_period_report_html(week_label, date_range, macro_metrics, portfolio_metrics,
                                     fear_scores, issue_analysis, next_week_events, biggest_mover_text,
                                     holiday_text, title_word="주간", period_word="주", next_period_word="차주")


def build_period_slack_message(title_word, period_word, next_period_word, date_range, report_url,
                                biggest_mover_text, fear_avg, macro_metrics, next_period_events_preview):
    kospi = macro_metrics.get("kospi") or {}
    nasdaq = macro_metrics.get("nasdaq") or {}
    kospi_pct = kospi.get("pct_this_week")
    nasdaq_pct = nasdaq.get("pct_this_week")

    fear_line = f"{fear_avg:.0f}점" if fear_avg is not None else "N/A"
    kospi_line = f"{kospi_pct:+.2f}%" if kospi_pct is not None else "N/A"
    nasdaq_line = f"{nasdaq_pct:+.2f}%" if nasdaq_pct is not None else "N/A"

    preview_lines = [f"• {text}" for _, text in next_period_events_preview[:2]]
    remaining = len(next_period_events_preview) - 2
    if remaining > 0:
        preview_lines.append(f"_외 {remaining}건 · 전체 리포트에서 확인_")
    preview_text = "\n".join(preview_lines) if preview_lines else "확인된 예정 이벤트 없음"

    return f"""📅 *{title_word} 마켓 리포트* ({date_range})

💡 {biggest_mover_text}

📊 *핵심 지표*
• 😐 심리지수 평균: {fear_line}
• 📈 코스피: {kospi_line}
• 📉 나스닥: {nasdaq_line}

📆 *{next_period_word} 체크*
{preview_text}

🔗 <{report_url}|전체 리포트 보기 (차트·상세 흐름·이슈 분석)>"""


# 하위 호환용 별칭
def build_weekly_slack_message(date_range, report_url, biggest_mover_text,
                                fear_avg, macro_metrics, next_week_events_preview):
    return build_period_slack_message("주간", "주", "차주", date_range, report_url,
                                       biggest_mover_text, fear_avg, macro_metrics, next_week_events_preview)



def is_period_report_published(report_key):
    """주간/월간 리포트가 이미 만들어졌는지 (파일 존재 여부).

    일간과 달리 리포트는 결과물 HTML 자체가 완료 표식이 된다.
    """
    return (data_root() / report_key).exists()


def run_period_report(this_period, last_period, period_label, report_key, holiday_text,
                       title_word="주간", period_word="주", next_period_word="차주"):
    # 주간/월간 리포트가 공유하는 핵심 로직. this_period/last_period는 각각
    # "이번 기간"/"직전 기간"에 해당하는 briefings.json 레코드 리스트.
    macro_metrics, portfolio_metrics, fear_scores = compute_weekly_metrics(this_period, last_period)
    biggest_sym, biggest_pct = find_biggest_mover(portfolio_metrics)
    biggest_name = dict(MY_PORTFOLIO_TICKERS).get(biggest_sym, biggest_sym) if biggest_sym else "종목"
    period_particle = "는" if period_word == "주" else "은"  # "이번 주는" / "이번 달은"
    biggest_mover_text = (
        f"이번 {period_word}{period_particle} {biggest_name}가 {biggest_pct:+.2f}%로 가장 크게 흔들렸습니다"
        if biggest_sym else f"이번 {period_word}{period_particle} 데이터를 집계했습니다"
    )

    period_news_titles = []
    for h in this_period:
        for n in h.get("news", []):
            title = n.get("title") if isinstance(n, dict) else n
            if title:
                period_news_titles.append(title)

    per_symbol_news = {}
    per_symbol_event_news = {}
    window_start, window_end = next_period_date_window(period_word)
    apple_official_items = []
    try:
        apple_official_items = apple_events_as_news_items(
            fetch_apple_official_events(), window_start, window_end
        )
    except Exception as e:
        logger.warning(f"Apple 공식 일정 처리 실패(무시): {e}")

    for sym, name in MY_PORTFOLIO_TICKERS:
        search_name = _TICKER_SEARCH_NAME.get(sym, name)
        per_symbol_news[sym] = search_stock_news(search_name)
        events = search_stock_event_news(sym, name, period_word=period_word)
        if sym == "AAPL" and apple_official_items:
            # 공식 ICS를 맨 앞에 붙인다. AI가 놓쳐도 아래에서 보강한다.
            events = apple_official_items + events
        per_symbol_event_news[sym] = events
        logger.info(f"{name} 뉴스 {len(per_symbol_news[sym])}건 / 일정 뉴스 {len(per_symbol_event_news[sym])}건")

    ai_result, model_used = get_period_ai_analysis(
        macro_metrics, portfolio_metrics, period_news_titles, per_symbol_news,
        period_word=period_word, next_period_word=next_period_word,
        per_symbol_event_news=per_symbol_event_news,
    )
    issue_analysis = (ai_result or {}).get("issue_analysis", f"이슈 분석 데이터를 생성하지 못했습니다.")
    next_period_events = dict((ai_result or {}).get("next_period_events", {}) or {})

    # 공식 캘린더가 있는데 AI가 '없음'으로 비우면 덮어쓴다.
    if apple_official_items:
        current = next_period_events.get("AAPL") or ""
        if (not current) or ("없음" in current):
            next_period_events["AAPL"] = format_apple_official_event_line(apple_official_items[0])
            logger.info(f"AAPL 차기 일정: 공식 ICS로 보강 → {next_period_events['AAPL']}")

    date_range = f"{this_period[0]['date']} ~ {this_period[-1]['date']}"

    report_html = build_period_report_html(
        period_label, date_range, macro_metrics, portfolio_metrics,
        fear_scores, issue_analysis, next_period_events, biggest_mover_text,
        holiday_text, title_word=title_word, period_word=period_word, next_period_word=next_period_word
    )

    saved = save_text_file(report_key, report_html)
    report_url = dashboard_url(report_key)
    logger.info(f"{title_word} 리포트 저장 완료: {saved} ({report_url})")

    try:
        upsert_reports_index(report_key, title_word, period_label, date_range, biggest_mover_text)
    except Exception as e:
        logger.warning(f"reports.json 갱신 실패(무시): {e}")

    fear_avg = None
    valid_scores = [s for _, s in fear_scores if s is not None]
    if valid_scores:
        fear_avg = sum(valid_scores) / len(valid_scores)

    events_preview = [(sym, f"{dict(MY_PORTFOLIO_TICKERS).get(sym, sym)} — {text}")
                       for sym, text in next_period_events.items() if "없음" not in text]

    slack_message = build_period_slack_message(
        title_word, period_word, next_period_word, date_range, report_url,
        biggest_mover_text, fear_avg, macro_metrics, events_preview
    )

    try:
        send_slack(slack_message)
        logger.info(f"{title_word} 리포트 Slack 발송 완료")
    except Exception as e:
        logger.error(f"{title_word} 리포트 Slack 발송 실패: {e}")
        raise


def run_weekly_report(skip_if_done=False):
    logger.info("주간 리포트 생성 시작")
    kst_now = now_kst()
    week_label = f"{kst_now.year}-W{kst_now.isocalendar()[1]:02d}"
    report_key = f"reports/{week_label}.html"

    if skip_if_done and is_period_report_published(report_key):
        logger.info(f"주간 리포트 {week_label} 이미 생성됨 - 건너뜁니다.")
        return

    records = get_weekday_records(count=10)
    if len(records) < 2:
        logger.warning("주간 리포트: 데이터가 부족해서 생략 (최소 며칠치 필요)")
        return

    this_week = records[-5:] if len(records) >= 5 else records
    last_week = records[:-5] if len(records) > 5 else []

    holidays = get_korean_holidays_next_week()
    holiday_text = ", ".join(holidays) if holidays else "없음 (정상 5거래일)"

    run_period_report(this_week, last_week, week_label, report_key, holiday_text,
                       title_word="주간", period_word="주", next_period_word="차주")


def get_month_records(year, month):
    # 특정 연/월에 속하는 평일(월~금) 기록만 날짜순으로 반환
    history = get_full_history()
    records = []
    for h in history:
        try:
            d = datetime.datetime.strptime(h["date"], "%Y-%m-%d")
        except Exception:
            continue
        if d.year == year and d.month == month and d.weekday() < 5:
            records.append(h)
    records.sort(key=lambda h: h["date"])
    return records


def run_monthly_report(skip_if_done=False):
    # 매달 1일 07:30 KST에 실행된다고 가정 - 대상은 "지난달" 전체.
    logger.info("월간 리포트 생성 시작")
    kst_now = now_kst()
    first_of_this_month = kst_now.replace(day=1)
    last_month_end = first_of_this_month - datetime.timedelta(days=1)
    target_year, target_month = last_month_end.year, last_month_end.month

    month_label = f"{target_year}-{target_month:02d}"
    report_key = f"reports/{month_label}-monthly.html"

    if skip_if_done and is_period_report_published(report_key):
        logger.info(f"월간 리포트 {month_label} 이미 생성됨 - 건너뜁니다.")
        return

    if target_month == 1:
        prev_year, prev_month = target_year - 1, 12
    else:
        prev_year, prev_month = target_year, target_month - 1

    this_month = get_month_records(target_year, target_month)
    last_month = get_month_records(prev_year, prev_month)

    if len(this_month) < 2:
        logger.warning("월간 리포트: 지난달 데이터가 부족해서 생략")
        return
    # 차월(target_month의 다음 달) 휴장일을 봐야 하므로 연도 넘어가는 경우도 처리
    next_month_year = target_year if target_month < 12 else target_year + 1
    next_month = target_month + 1 if target_month < 12 else 1
    holidays = get_korean_holidays_in_month(next_month_year, next_month)
    holiday_text = ", ".join(holidays) if holidays else "없음"

    run_period_report(this_month, last_month, f"{month_label}-monthly", report_key,
                       holiday_text, title_word="월간", period_word="달", next_period_word="차월")




def is_analysis_already_published(analysis_type):
    """오늘(KST) 같은 타입 실행이 이미 성공 저장됐는지.

    metadata는 AI 분석까지 성공해야 기록되므로, 실패한 실행은 여기서
    False가 되어 뒤따르는 보충(catch-up) 슬롯이 다시 시도한다.
    """
    date_str, _ = kst_date_str()
    key = build_data_key("metadata", DOMAIN, date_str, f"{analysis_type}.json")
    path = data_root() / key
    if not path.exists():
        return False
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return False
    return meta.get("status") == "published"


def is_published_morning_kr_stale():
    """이미 published된 아침 시세가 Yahoo 정체로 전일과 같고, 네이버 실시간이 다르면 True.

    2026-09-08: 아침이 전일 종가(코스피 6995.39)로 published된 뒤 창 안 슬롯이
    전부 skip되어, 네이버 수정이 main에 올라와도 장중 데이터가 하루 종일 0%로
    남았다. published여도 국내 지수가 이 패턴이면 재수집한다.
    """
    try:
        briefings = load_briefings()
    except Exception:
        return False

    today_str, _ = kst_date_str()
    today = next((r for r in reversed(briefings or []) if r.get("date") == today_str), None)
    prev = next((r for r in reversed(briefings or []) if r.get("date") != today_str), None)
    if not today or not prev:
        return False

    today_kospi = (today.get("metrics") or {}).get("kospi")
    prev_kospi = (prev.get("metrics") or {}).get("kospi")
    if today_kospi is None or prev_kospi is None:
        return False
    # 저장된 아침 코스피가 직전 브리핑과 사실상 동일할 때만 의심
    if abs(float(today_kospi) - float(prev_kospi)) > 0.05:
        return False

    try:
        live, _, status = get_naver_kr_index("KOSPI")
    except Exception as e:
        logger.warning(f"아침 시세 stale 판정용 네이버 조회 실패: {e}")
        return False
    if live is None:
        return False

    gap_pct = abs(live - float(today_kospi)) / float(today_kospi) * 100
    if gap_pct < 0.15:
        return False

    logger.warning(
        f"아침 국내 시세 stale 의심: 저장={today_kospi}, 직전={prev_kospi}, "
        f"네이버={live} (gap={gap_pct:.2f}%, status={status}) → 재수집"
    )
    return True


# 아침/장마감 각각 "이 시간대 안이면 아직 늦지 않았다"고 보는 창(KST).
# GitHub schedule이 정시를 흘려도 창 안의 아무 슬롯이나 걸리면 그날 실행이 채워진다.
AUTO_SESSION_WINDOWS = {
    # (시작분, 종료분, 허용 요일) — 요일은 0=월 ... 6=일
    # 아침 종료를 16:00 직전까지 늘림.
    # 2026-10-13: GitHub가 07:30~12:00 UTC 슬롯을 통째로 흘려 아침 미실행·Slack 미발송.
    # 12:08/12:37 KST 실행은 창 밖이라 Nothing to do만 찍히고 끝남.
    "morning": (7 * 60 + 30, 16 * 60, {0, 1, 2, 3, 4, 5}),   # 07:30~16:00, 월~토
    "close": (16 * 60, 22 * 60, {0, 1, 2, 3, 4}),            # 16:00~22:00, 월~금
}


def run_rescue_morning():
    """스케줄 누락 대비: 오늘 아침이 아직 published가 아니면 Slack 경고 후 실행.

    GitHub Actions `schedule`이 하루 종일 안 돌 때(2026-12-14 관측)를 위한
    구조 진입점. 이미 published면 아무 것도 하지 않는다.
    """
    if is_analysis_already_published("morning"):
        logger.info("구조: 오늘 아침 이미 published — 생략")
        return {"statusCode": 200, "body": "Morning already published"}

    logger.warning("구조: 오늘 아침 unpublished — Slack 경고 후 아침 브리핑 실행")
    try:
        send_slack(
            "⚠️ 아침 브리핑이 스케줄에서 누락된 것 같아 *지금 구조 실행*합니다.\n"
            "(GitHub Actions schedule 미발화 시 외부 크론/수동 구조용)"
        )
    except Exception as e:
        logger.warning(f"구조 경고 Slack 실패(본실행은 계속): {e}")

    return lambda_handler({"send_notification": True}, None)


def resolve_auto_session(now=None):
    """지금 실행해야 할 세션을 반환. 없으면 (None, False).

    반환: (session, send_notification)
    - 창 안이면서 아직 그날 성공 기록이 없는 세션만 고른다.
    - 아침과 장마감 창은 겹치지 않으므로 하나만 선택된다.
    - 예외: 아침이 published여도 국내 시세가 전일 복제·네이버와 괴리면
      재수집한다. 이 경우 Slack은 이미 보냈으므로 send_notification=False.
      (2026-12-03: 07:37 첫 알림 후 09:16 stale 재실행이 Slack을 또 보냄)
    """
    now = now or now_kst()
    weekday = now.weekday()
    minutes = now.hour * 60 + now.minute

    for session in ("morning", "close"):
        start, end, weekdays = AUTO_SESSION_WINDOWS[session]
        if weekday not in weekdays or not (start <= minutes < end):
            continue
        if is_analysis_already_published(session):
            if session == "morning" and is_published_morning_kr_stale():
                logger.info(
                    "아침 published지만 국내 시세 stale → 재수집만 수행 (Slack 생략)"
                )
                return session, False
            logger.info(f"{session} 세션은 오늘 이미 완료됨")
            continue
        # 아침만 Slack. 장마감은 데이터 갱신만.
        return session, (session == "morning")
    return None, False


def _texts_from_briefing_record(record):
    """저장된 briefings 레코드에서 Gemini 프롬프트용 텍스트/맵을 재구성."""
    metrics = record.get("metrics") or {}
    portfolio_map = record.get("portfolio") or {}
    news_list = record.get("news") or []

    numeric_data = {}
    pct_data = {}
    for key in ("usdkrw", "kospi", "nasdaq", "sp500", "us_base", "kr_base", "us10y", "kr10y", "wti", "gold_intl", "gold_kr", "btc", "copper"):
        if key in metrics:
            numeric_data[key] = metrics.get(key)
        pct_key = f"{key}_pct"
        if pct_key in metrics:
            pct_data[key] = metrics.get(pct_key)

    oil_data = {
        "gasoline": metrics.get("gasoline"),
        "premium_gasoline": metrics.get("premium_gasoline"),
        "diesel": metrics.get("diesel"),
    }
    # 유가 등락은 저장하지 않으므로, 직전 브리핑 가격과의 차로 다시 만든다.
    # (Opinet DIFF를 쓰면 차트와 문장이 어긋날 수 있음)
    oil_diff = {"gasoline": 0.0, "premium_gasoline": 0.0, "diesel": 0.0}
    prev = get_previous_snapshot()
    if prev:
        prev_metrics = prev.get("metrics") or {}
        for key in oil_diff:
            curr = oil_data.get(key)
            prev_val = prev_metrics.get(key)
            if curr is not None and prev_val is not None:
                oil_diff[key] = curr - prev_val
    fear_score = metrics.get("fear_score")  # 없으면 None (가짜 50 금지)

    market_text = build_market_text(numeric_data, pct_data)
    portfolio_text = build_portfolio_text(portfolio_map)
    oil_text = build_oil_text(oil_data, oil_diff)

    # news가 문자열 리스트인 구포맷 호환
    norm_news = []
    for n in news_list:
        if isinstance(n, dict):
            norm_news.append(n)
        elif isinstance(n, str):
            norm_news.append({"title": n, "url": None, "publishedAt": None})
    if not norm_news:
        norm_news = [{"title": "뉴스 없음", "url": None, "publishedAt": None}]

    return market_text, portfolio_text, oil_text, norm_news, numeric_data, pct_data, portfolio_map, oil_data, oil_diff, fear_score


def run_reanalyze_today():
    # 시세 재수집 없이, 오늘(또는 마지막) briefings 레코드의 AI reasons만 다시 생성.
    # 무료 쿼터를 아껴서 "시장 동향 분석 중"만 고쳐야 할 때 사용.
    logger.info("재분석 모드 시작 (시세 수집 생략, Gemini reasons만 갱신)")
    briefings = load_briefings()
    if not briefings:
        raise RuntimeError("briefings.json이 비어 있어 재분석할 수 없습니다.")

    date_str, _ = kst_date_str()
    idx = next((i for i, h in enumerate(briefings) if h.get("date") == date_str), None)
    if idx is None:
        idx = len(briefings) - 1
        date_str = briefings[idx].get("date")
        logger.warning(f"오늘({kst_date_str()[0]}) 레코드 없음 — 마지막 날짜 {date_str}를 재분석합니다.")

    record = briefings[idx]
    (market_text, portfolio_text, oil_text, news_list,
     numeric_data, pct_data, portfolio_map, oil_data, oil_diff, fear_score) = _texts_from_briefing_record(record)

    prev_record = briefings[idx - 1] if idx > 0 else None
    rate_changes = detect_policy_rate_changes(numeric_data, prev_record=prev_record)
    portfolio_news = fetch_portfolio_news(max_items=4)
    reasons_dict, model_used = get_itemized_ai_analysis(
        market_text, portfolio_text, oil_text, news_list,
        analysis_type="close", rate_changes=rate_changes,
        portfolio_news=portfolio_news,
    )
    if reasons_dict:
        reasons_dict = strip_ai_for_closed_markets(reasons_dict, analysis_type="close")
    reasons_dict = build_prefixed_reasons(
        reasons_dict, numeric_data, pct_data, portfolio_map, oil_data, oil_diff,
        prev_record=prev_record, analysis_type="close",
    )
    if not reasons_dict:
        raise RuntimeError(f"재분석 실패: Gemini reasons 비어 있음 (model={model_used})")

    # 같은 날짜 레코드의 reasons만 교체 저장
    record = dict(record)
    record["reasons"] = reasons_dict
    record["reason"] = reasons_dict.get("overall", record.get("reason", "시장 동향 분석 중"))
    record["updatedAt"] = now_kst().isoformat()
    briefings[idx] = record
    save_briefings(briefings)

    # history.json도 동기화 (대시보드 폴백용)
    try:
        save_json_file("history.json", briefings)
    except Exception as e:
        logger.warning(f"history.json 동기화 실패: {e}")

    try:
        save_new_data_structure(
            numeric_data, pct_data, portfolio_map, oil_data, fear_score,
            news_list, reasons_dict, "close", model_used
        )
    except Exception as e:
        logger.warning(f"계층 저장 실패(무시): {e}")

    logger.info(f"재분석 완료: date={date_str}, model={model_used}, fields={len(reasons_dict)}")
    return {"statusCode": 200, "body": f"Reanalyzed {date_str} with {model_used}"}


def lambda_handler(event, context):
    # ▼ GitHub Actions 스케줄 (Asia/Seoul, cron은 UTC):
    #   아침(월~토 07:30 KST): {"send_notification": true}
    #   장마감(월~금 16:00 KST): {"send_notification": false}
    #   주간(토요일 07:30 KST): {"mode": "weekly"}
    #   월간(매달 1일 07:30 KST): {"mode": "monthly"}
    #
    #   event가 None이거나 키가 없을 때(수동 테스트 등)는 기존 동작과 동일하게
    #   알림을 보내는 쪽을 기본값으로 둠 (안전한 기본값).
    event = event or {}

    # ▼ 재분석 모드: 시세 수집 없이 오늘 reasons만 다시 생성
    #   {"mode": "reanalyze"} 또는 CLI --mode reanalyze
    if event.get("mode") == "reanalyze":
        return run_reanalyze_today()

    if event.get("mode") == "backfill-pct":
        return {"statusCode": 200, "body": run_backfill_fake_flat_pct()}

    # ▼ 주간 리포트 모드: 토요일 07:30 KST GitHub Actions workflow가
    #   {"mode": "weekly"}로 호출. 일간 브리핑(데이터 수집/알림)과 완전히
    #   분리된 별도 실행 경로 - 새 시세 수집 없이 briefings.json만 집계함.
    if event.get("mode") == "weekly":
        try:
            run_weekly_report(skip_if_done=bool(event.get("skip_if_done")))
            return {"statusCode": 200, "body": "Weekly report sent"}
        except Exception as e:
            logger.error(f"주간 리포트 실행 실패: {e}")
            try:
                send_slack(f"⚠️ 주간 리포트 실행 실패:\n```{str(e)}```")
            except Exception:
                pass
            raise e

    # ▼ 월간 리포트 모드: 매달 1일 07:30 KST GitHub Actions workflow가
    #   {"mode": "monthly"}로 호출. 지난달 전체(월~금)를 집계함.
    if event.get("mode") == "monthly":
        try:
            run_monthly_report(skip_if_done=bool(event.get("skip_if_done")))
            return {"statusCode": 200, "body": "Monthly report sent"}
        except Exception as e:
            logger.error(f"월간 리포트 실행 실패: {e}")
            try:
                send_slack(f"⚠️ 월간 리포트 실행 실패:\n```{str(e)}```")
            except Exception:
                pass
            raise e

    # ▼ 일간 브리핑 (GitHub Actions):
    #   아침(월~토 07:30 KST): {"send_notification": true}
    #   장마감(월~금 16:00 KST): {"send_notification": false}
    send_notification = bool(event.get("send_notification", True))

    logger.info(f"모닝 통합 브리핑 시작 (알림 발송: {send_notification})")
    try:
        # 날씨/시장지표/포트폴리오/공포지수/유가/뉴스 - 서로 의존관계가 없으므로
        # 순차 호출 대신 병렬로 돌려서 전체 대기시간을 크게 줄임.
        # (market_data와 portfolio_data는 내부적으로도 이미 병렬화되어 있음)
        with ThreadPoolExecutor(max_workers=6) as executor:
            f_weather = executor.submit(get_weather)
            f_market = executor.submit(get_market_data)
            f_portfolio = executor.submit(get_portfolio_data)
            f_fear = executor.submit(get_fear_and_greed)
            f_oil = executor.submit(get_gasoline_prices)
            f_news = executor.submit(get_news_headlines)

            weather_text, _ = f_weather.result()
            market_text, numeric_data, pct_data = f_market.result()
            portfolio_text, portfolio_map = f_portfolio.result()
            fear_text, fear_score = f_fear.result()
            oil_text, oil_data, oil_diff = f_oil.result()
            news_list = f_news.result()

        # ⚠️ 등락 재계산: Yahoo/Opinet이 주는 자체 등락 대신, briefings.json의
        # "직전 브리핑(오늘 제외)"과 직접 비교한다. 주말·공휴일을 건너뛴 우리
        # 브리핑 간격과 소스의 캘린더 거래일이 어긋나면 차트(시계열)와 문장
        # 앞머리의 등락이 반대로 나온다.
        # (2026-09-07: 일반유 차트는 올랐는데 Opinet DIFF로 "하락"이라고 기록)
        pct_data, portfolio_map, oil_diff = recompute_pct_vs_previous(
            numeric_data, pct_data, portfolio_map, oil_data, oil_diff
        )
        market_text = build_market_text(numeric_data, pct_data)
        portfolio_text = build_portfolio_text(portfolio_map)
        oil_text = build_oil_text(oil_data, oil_diff)

        prev_record = get_previous_snapshot()
        rate_changes = detect_policy_rate_changes(numeric_data, prev_record=prev_record)
        if rate_changes:
            logger.info(f"기준금리 변동 감지: {rate_changes}")

        analysis_type = "morning" if send_notification else "close"
        metrics_asof = estimate_metrics_asof(analysis_type)
        # pre_ai가 metadata를 collecting으로 덮기 전에, 이미 실패 알림을 보냈는지 기억
        ai_fail_slack_already = already_notified_ai_failure(analysis_type)

        # AI 호출 전 raw·evidence·메타(collecting) 저장 — Gemini 실패해도 시세 유지
        try:
            save_pre_ai_market_data(
                numeric_data, pct_data, portfolio_map, oil_data, fear_score,
                news_list, analysis_type, None, metrics_asof,
            )
        except Exception as pre_save_err:
            logger.error(f"AI 전 raw 저장 실패: {pre_save_err}")

        # 종목 뉴스는 프롬프트를 키우므로 2건만 (503 혼잡 시 불리)
        try:
            portfolio_news = fetch_portfolio_news(max_items=2)
        except Exception as news_err:
            logger.warning(f"종목 뉴스 수집 실패(분석은 계속): {news_err}")
            portfolio_news = {}

        # Gemini AI 분석 호출 (알림을 안 보내는 실행이라도 대시보드용 데이터는
        # 최신으로 갱신되어야 하므로 동일하게 수행)
        reasons_dict, model_used = get_itemized_ai_analysis(
            market_text, portfolio_text, oil_text, news_list,
            analysis_type=analysis_type, rate_changes=rate_changes,
            portfolio_news=portfolio_news,
        )
        ai_failed = not reasons_dict

        if reasons_dict:
            reasons_dict = strip_ai_for_closed_markets(reasons_dict, analysis_type=analysis_type)
        else:
            # AI 본문 없이도 가격·등락 prefix는 대시보드에 남긴다
            reasons_dict = empty_reasons_skeleton()

        # Gemini는 "원인/영향"만 서술했고, 등락 방향·%·가격은 우리 코드가
        # 직접 계산해서 각 항목 문장 앞에 붙임 (숫자 할루시네이션 원천 차단).
        reasons_dict = build_prefixed_reasons(
            reasons_dict, numeric_data, pct_data, portfolio_map, oil_data, oil_diff,
            prev_record=prev_record, analysis_type=analysis_type,
        )
        if ai_failed and reasons_dict:
            # overall이 비면 한 줄이라도
            if not (reasons_dict.get("overall") or "").strip():
                reasons_dict["overall"] = (
                    "시세는 저장됐으나 Gemini 분석이 일시 실패했습니다. "
                    "장마감 재시도 또는 reanalyze로 본문을 채울 수 있습니다."
                )

        # briefings.json 저장 - 두 실행 모두 동일하게 수행. 같은 날짜(date) 레코드는
        # save_to_s3 내부에서 덮어쓰기 처리되므로, 장마감 후 실행이 그날의
        # 최종 데이터를 한 번 더 정확하게 갱신해주는 효과가 있음.
        used_fallback_reasons = False
        try:
            used_fallback_reasons = save_to_s3(
                numeric_data, pct_data, portfolio_map, oil_data, fear_score, news_list, reasons_dict,
                metrics_asof=metrics_asof,
            )
        except Exception as save_err:
            logger.error(f"briefings.json 저장 실패: {save_err}")

        # 메타/analysis/series는 AI 성공·실패 모두 기록 (collecting에 방치 금지)
        post_status = "failed" if (ai_failed and not used_fallback_reasons) else (
            "published" if reasons_dict else "failed"
        )
        if used_fallback_reasons:
            post_status = "published"
        try:
            save_post_ai_market_data(
                reasons_dict, analysis_type, model_used, status=post_status,
            )
        except Exception as new_struct_err:
            logger.error(f"analysis/series 저장 실패 (기존 흐름엔 영향 없음): {new_struct_err}")

        # ⚠️ Gemini 실패는 Slack 알림. 시세·prefix는 이미 저장됐으므로
        # RuntimeError로 워크플로를 빨갛게 만들지 않는다.
        # (빨개지면 같은 창의 다음 슬롯이 concurrency에 막히거나 재시도 타이밍을 놓침)
        if used_fallback_reasons:
            try:
                send_slack(
                    f"⚠️ {'아침' if send_notification else '장마감'} 실행: 시세는 최신화됐지만 "
                    f"AI 분석은 실패해서 기존 분석을 유지했습니다. (모델: {model_used or '알 수 없음'})"
                )
            except Exception:
                pass
        elif ai_failed:
            # 같은 세션 AI 실패 Slack은 하루 1번만 (슬롯마다 도배 방지)
            if ai_fail_slack_already:
                logger.warning(
                    f"AI 재실패({analysis_type}) — Slack 생략(이미 failed 알림 발송됨), soft-fail"
                )
            else:
                try:
                    send_slack(
                        f"⚠️ {'아침' if send_notification else '장마감'} 실행: 시세·등락 문구는 저장됐지만 "
                        f"AI 본문 분석이 비어 있습니다 (Gemini 503/파싱 실패 가능). "
                        f"이후 슬롯이 조용히 재시도합니다. 계속 비면 Reanalyze Today를 실행하세요. "
                        f"(모델: {model_used or '알 수 없음'})"
                    )
                except Exception:
                    pass
            logger.error(
                f"AI 분석 결과 비어 있음 (model={model_used or 'none'}) — "
                f"시세는 저장, status=failed로 soft-fail 종료"
            )
            return {
                "statusCode": 200,
                "body": "Partial success (quotes saved, AI failed)",
            }

        if not send_notification:
            logger.info("send_notification=false: 데이터 갱신만 수행하고 Slack 알림은 생략합니다.")
            return {"statusCode": 200, "body": "Success (silent update, no notification)"}

        # Slack 지표 추출
        usdkrw = numeric_data.get('usdkrw', 0)
        usdkrw_p = pct_data.get('usdkrw', 0)
        kospi = numeric_data.get('kospi', 0)
        kospi_p = pct_data.get('kospi', 0)
        nasdaq = numeric_data.get('nasdaq', 0)
        nasdaq_p = pct_data.get('nasdaq', 0)
        sp500 = numeric_data.get('sp500', 0)
        sp500_p = pct_data.get('sp500', 0)
        us_base = numeric_data.get('us_base') or 0
        us_base_p = pct_data.get('us_base')
        kr_base = numeric_data.get('kr_base') or 0
        kr_base_p = pct_data.get('kr_base')
        us10y = numeric_data.get('us10y') or 0
        us10y_p = pct_data.get('us10y') or 0
        kr10y = numeric_data.get('kr10y') or 0
        kr10y_p = pct_data.get('kr10y') or 0
        btc = numeric_data.get('btc', 0)
        btc_p = pct_data.get('btc', 0)
        gold_intl = numeric_data.get('gold_intl', 0)
        gold_intl_p = pct_data.get('gold_intl', 0)
        gold_kr = numeric_data.get('gold_kr', 0)
        gold_kr_p = pct_data.get('gold_kr', 0)

        prem_price = oil_data.get('premium_gasoline') or 0.0
        prem_diff = oil_diff.get('premium_gasoline', 0.0)
        gas_price = oil_data.get('gasoline') or 0.0
        gas_diff = oil_diff.get('gasoline', 0.0)

        prem_sign = "+" if prem_diff > 0 else ""
        gas_sign = "+" if gas_diff > 0 else ""

        overall_summary = (reasons_dict or {}).get("overall", "시장 동향 분석 중입니다.")
        us_session = describe_us_equity_session()
        us_line = ""
        if not us_session.get("live"):
            us_line = f"\n🗓️ *미국 현금장:* {us_session['short']}\n"
        dash = site_base_url()
        dash_line = (
            f"🔗 <{dashboard_url()}|👉 항목별 개별 심층 사유 대시보드 열기>"
            if dash else
            "🔗 대시보드 주소를 확인하지 못했습니다 (CNAME 또는 SITE_BASE_URL 확인 필요)"
        )

        def _base_pct_s(p):
            return f" ({p:+.2f}%)" if p is not None else ""

        rate_alert_block = ""
        if rate_changes:
            alert_lines = ["📢 *기준금리 변동*"]
            for ch in rate_changes:
                direction = "인상" if ch["delta_bp"] > 0 else "인하"
                alert_lines.append(
                    f"• {ch['label']}: {ch['prev']:.2f}% → {ch['curr']:.2f}% "
                    f"({abs(ch['delta_bp'])}bp {direction})"
                )
                reason = (reasons_dict or {}).get(ch["key"])
                if reason:
                    alert_lines.append(reason)
            rate_alert_block = "\n" + "\n".join(alert_lines) + "\n"

        compact_briefing = f"""☀️ *모닝 퀵 브리핑* ({weather_text})
{us_line}
💡 *AI 핵심 시장 요약*
{overall_summary}
{rate_alert_block}
📊 *주요 지표 요약*
• 달러/원: {usdkrw:,.1f}원 ({usdkrw_p:+.2f}%) | 코스피: {kospi:,.1f} ({kospi_p:+.2f}%)
• 나스닥: {nasdaq:,.1f} ({nasdaq_p:+.2f}%) | S&P500: {sp500:,.1f} ({sp500_p:+.2f}%)
• 미국 기준금리: {us_base:.2f}%{_base_pct_s(us_base_p)} | 한국 기준금리: {kr_base:.2f}%{_base_pct_s(kr_base_p)}
• 미 국채(10Y): {us10y:.2f}% ({us10y_p:+.2f}%) | 한국 국채(10Y): {kr10y:.2f}% ({kr10y_p:+.2f}%)
• 비트코인: {btc/100000000:,.2f}억 ({btc_p:+.2f}%)
• 🪙 국제 금 원화환산(1g): {gold_kr:,.1f}원 ({gold_kr_p:+.2f}%) | 국제 금: ${gold_intl:,.1f} ({gold_intl_p:+.2f}%)
• ⛽ 고급유: {prem_price:,.1f}원 ({prem_sign}{prem_diff:,.2f}원) | 일반유: {gas_price:,.1f}원 ({gas_sign}{gas_diff:,.2f}원)
• 심리지수: {fear_text}

{dash_line}"""

        send_slack(compact_briefing)
        return {"statusCode": 200, "body": "Success"}
    except Exception as e:
        logger.error(f"실행 실패: {e}")
        # 에러 알림은 silent 모드 여부와 무관하게 항상 보냄
        # (조용히 도는 실행이 실패했는데 아무도 모르면 더 위험하므로).
        try:
            send_slack(f"⚠️ 모닝 브리핑 실행 실패 (send_notification={send_notification}):\n```{str(e)}```")
        except Exception:
            pass
        raise e


# ==========================================
# GitHub Actions / 로컬 CLI 진입점
# ==========================================
# Lambda 대신 GitHub Actions에서 직접 실행할 때 사용.
#   python lambda_function.py --mode daily --send-notification true
#   python lambda_function.py --mode daily --send-notification false
#   python lambda_function.py --mode weekly
#   python lambda_function.py --mode monthly


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Market briefing runner (GitHub Actions)")
    parser.add_argument(
        "--mode",
        choices=[
            "auto", "daily", "weekly", "monthly",
            "reanalyze", "backfill-pct", "rescue-morning",
        ],
        default="daily",
        help="auto=KST 시각으로 세션 자동 판별, daily=아침/장마감, "
             "weekly=주간, monthly=월간, reanalyze=오늘 AI만 재생성, "
             "backfill-pct=과거 가짜 0% 등락 복구, "
             "rescue-morning=아침 미실행 시 Slack 경고 후 재실행",
    )
    parser.add_argument(
        "--send-notification",
        choices=["true", "false"],
        default="true",
        help="daily 모드에서만 사용. false면 데이터 갱신만(장마감)",
    )
    parser.add_argument(
        "--skip-if-done",
        action="store_true",
        help="오늘 같은 타입 실행이 이미 성공했으면 건너뜀 (놓친 스케줄 보충용)",
    )
    args = parser.parse_args()

    if args.mode == "auto":
        # auto는 중복 방지가 기본 동작이라 --skip-if-done이 필요 없다.
        session, notify = resolve_auto_session()
        if session is None:
            logger.info("지금 실행할 세션이 없습니다 (시간대 밖이거나 오늘 이미 완료).")
            return {"statusCode": 200, "body": "Nothing to do"}
        logger.info(f"auto 판별 결과: {session} 세션 실행 (알림={notify})")
        result = lambda_handler({"send_notification": notify}, None)
        logger.info(f"실행 완료: {result}")
        return result

    if args.skip_if_done and args.mode == "daily":
        analysis_type = "morning" if args.send_notification == "true" else "close"
        if is_analysis_already_published(analysis_type):
            logger.info(f"오늘 {analysis_type} 실행이 이미 완료됨 - 건너뜁니다.")
            return {"statusCode": 200, "body": "Skipped (already done today)"}

    if args.mode == "backfill-pct":
        result = run_backfill_fake_flat_pct()
        logger.info(f"실행 완료: {result}")
        return result

    if args.mode == "rescue-morning":
        result = run_rescue_morning()
        logger.info(f"실행 완료: {result}")
        return result

    if args.mode == "weekly":
        event = {"mode": "weekly", "skip_if_done": args.skip_if_done}
    elif args.mode == "monthly":
        event = {"mode": "monthly", "skip_if_done": args.skip_if_done}
    elif args.mode == "reanalyze":
        event = {"mode": "reanalyze"}
    else:
        event = {"send_notification": args.send_notification == "true"}

    result = lambda_handler(event, None)
    logger.info(f"실행 완료: {result}")
    return result


if __name__ == "__main__":
    main()
