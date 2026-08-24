"""
Reverse Split Screener
=======================
1) 최근 N일 이내 액면병합(reverse stock split)한 미국 상장 종목을 수집
2) 각 종목의 공매도 비율(short interest) 조회
3) 최근 거래량이 지속적으로 감소 추세인 종목만 필터링
4) 텔레그램으로 결과 전송

데이터 소스:
- 병합 목록: stockanalysis.com/actions/splits/ (무료, 로그인 불필요, 최근 ~50건 표시)
- 공매도 비율 / 거래량: yfinance (무료, Yahoo Finance)
- 차입이자율(Borrow Fee Rate): fintel.io/ss/us/{symbol} (무료, 로그인 불필요)

환경변수 (GitHub Actions Secrets 로 주입):
- TELEGRAM_BOT_TOKEN
- TELEGRAM_CHAT_ID

설정값은 config.py 에서 조정.
"""

import os
import sys
import time
import logging
from datetime import datetime, timedelta

import requests
import pandas as pd
import numpy as np
import yfinance as yf
from bs4 import BeautifulSoup

import config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("reverse_split_scanner")


# ---------------------------------------------------------------------------
# 1) 최근 액면병합 종목 수집
# ---------------------------------------------------------------------------
def fetch_recent_reverse_splits(lookback_days: int) -> pd.DataFrame:
    """stockanalysis.com 의 최근 split 목록에서 reverse split만 추출."""
    url = "https://stockanalysis.com/actions/splits/"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        )
    }
    resp = requests.get(url, headers=headers, timeout=20)
    resp.raise_for_status()

    soup = BeautifulSoup(resp.text, "html.parser")
    table = soup.find("table")
    if table is None:
        raise RuntimeError("split 테이블을 찾을 수 없습니다. 사이트 구조가 변경되었을 수 있습니다.")

    rows = []
    for tr in table.find_all("tr")[1:]:  # 첫 행은 헤더
        cells = [td.get_text(strip=True) for td in tr.find_all("td")]
        if len(cells) < 5:
            continue
        date_str, symbol, name, split_type, ratio = cells[:5]
        rows.append(
            {
                "date": date_str,
                "symbol": symbol,
                "name": name,
                "type": split_type,
                "ratio": ratio,
            }
        )

    df = pd.DataFrame(rows)
    if df.empty:
        return df

    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])

    cutoff = datetime.now() - timedelta(days=lookback_days)
    df = df[(df["type"].str.lower() == "reverse") & (df["date"] >= cutoff)]
    df = df.sort_values("date", ascending=False).reset_index(drop=True)
    return df


# ---------------------------------------------------------------------------
# 2) 공매도 비율 + 거래량 추세 조회
# ---------------------------------------------------------------------------
def get_short_interest(ticker: yf.Ticker) -> dict:
    try:
        info = ticker.get_info()
    except Exception as e:
        log.warning(f"info 조회 실패: {e}")
        return {}

    return {
        "short_percent_float": info.get("shortPercentOfFloat"),
        "short_ratio_days": info.get("shortRatio"),
        "shares_short": info.get("sharesShort"),
        "shares_short_prior": info.get("sharesShortPriorMonth"),
    }


def get_borrow_fee(symbol: str) -> dict:
    """
    fintel.io 에서 최신 차입이자율(Short Borrow Fee Rate, 연율 APR%)을 가져온다.
    'Short Borrow Fee Rates' 표의 가장 최근 행 중 'Latest' 컬럼 값을 사용.
    사이트가 Cloudflare 등으로 차단하거나 구조가 바뀌면 빈 dict 반환.
    """
    url = f"https://fintel.io/ss/us/{symbol.lower()}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
        )
    }
    try:
        resp = requests.get(url, headers=headers, timeout=20)
        resp.raise_for_status()
    except Exception as e:
        log.warning(f"{symbol} fintel 요청 실패: {e}")
        return {}

    soup = BeautifulSoup(resp.text, "html.parser")

    target_table = None
    for table in soup.find_all("table"):
        header_cells = [th.get_text(strip=True).lower() for th in table.find_all("th")]
        if not header_cells:
            first_row = table.find("tr")
            if first_row:
                header_cells = [td.get_text(strip=True).lower() for td in first_row.find_all("td")]
        if {"start", "min", "max", "latest"}.issubset(set(header_cells)):
            target_table = table
            break

    if target_table is None:
        return {}

    rows = target_table.find_all("tr")
    data_rows = rows[1:] if len(rows) > 1 else []
    if not data_rows:
        return {}

    cells = [td.get_text(strip=True) for td in data_rows[0].find_all("td")]
    if len(cells) < 5:
        return {}

    date_str, start, min_v, max_v, latest = cells[:5]

    def to_float(x):
        try:
            return float(x.replace("%", "").replace(",", ""))
        except (ValueError, AttributeError):
            return None

    return {
        "borrow_fee_date": date_str,
        "borrow_fee_latest": to_float(latest),
        "borrow_fee_min": to_float(min_v),
        "borrow_fee_max": to_float(max_v),
    }


def get_volume_trend(ticker: yf.Ticker, lookback_days: int = 30) -> dict:
    """
    최근 거래량이 '지속적으로 감소'하는지 판단.
    기준: 5일 평균 < 10일 평균 < 20일 평균 (스무딩된 다운트렌드)
          이면서 20일 전체 구간의 선형회귀 기울기가 음수.
    """
    hist = ticker.history(period=f"{lookback_days + 10}d", interval="1d")
    if hist.empty or len(hist) < 20:
        return {"is_declining": False, "reason": "데이터 부족"}

    vol = hist["Volume"].tail(20).reset_index(drop=True)

    avg5 = vol.tail(5).mean()
    avg10 = vol.tail(10).mean()
    avg20 = vol.mean()

    x = np.arange(len(vol))
    slope = np.polyfit(x, vol.values, 1)[0]

    is_monotonic_down = avg5 < avg10 < avg20
    is_slope_down = slope < 0

    pct_change_20d = ((vol.iloc[-1] - vol.iloc[0]) / vol.iloc[0] * 100) if vol.iloc[0] else None

    return {
        "is_declining": bool(is_monotonic_down and is_slope_down),
        "avg5": avg5,
        "avg10": avg10,
        "avg20": avg20,
        "slope": slope,
        "pct_change_20d": pct_change_20d,
    }


# ---------------------------------------------------------------------------
# 3) 종목별 데이터 취합
# ---------------------------------------------------------------------------
def enrich_candidates(splits_df: pd.DataFrame) -> list[dict]:
    results = []
    for _, row in splits_df.iterrows():
        symbol = row["symbol"]
        log.info(f"조회 중: {symbol}")
        try:
            t = yf.Ticker(symbol)
            short_info = get_short_interest(t)
            vol_info = get_volume_trend(t, config.VOLUME_LOOKBACK_DAYS)
        except Exception as e:
            log.warning(f"{symbol} 처리 실패: {e}")
            continue

        borrow_info = get_borrow_fee(symbol)

        results.append(
            {
                "symbol": symbol,
                "name": row["name"],
                "split_date": row["date"].strftime("%Y-%m-%d"),
                "ratio": row["ratio"],
                "days_since_split": (datetime.now() - row["date"]).days,
                **short_info,
                **vol_info,
                **borrow_info,
            }
        )
        time.sleep(config.REQUEST_DELAY_SEC)  # yfinance / fintel rate limit 방지

    return results


# ---------------------------------------------------------------------------
# 4) 텔레그램 전송
# ---------------------------------------------------------------------------
def format_message(candidates: list[dict]) -> str:
    declining = [c for c in candidates if c.get("is_declining")]

    if not declining:
        return (
            f"📊 <b>액면병합 스크리너</b> ({datetime.now().strftime('%Y-%m-%d')})\n\n"
            f"최근 {config.SPLIT_LOOKBACK_DAYS}일 내 액면병합 종목 {len(candidates)}개 중\n"
            f"거래량 지속 감소 조건을 만족하는 종목이 없습니다."
        )

    lines = [
        f"📊 <b>액면병합 + 거래량 감소 스크리너</b> ({datetime.now().strftime('%Y-%m-%d')})",
        f"전체 병합 종목 {len(candidates)}개 중 조건 충족 {len(declining)}개\n",
    ]

    for c in sorted(declining, key=lambda x: x.get("borrow_fee_latest") or 0, reverse=True):
        short_pct = c.get("short_percent_float")
        short_pct_str = f"{short_pct * 100:.1f}%" if short_pct is not None else "N/A"
        short_ratio = c.get("short_ratio_days")
        short_ratio_str = f"{short_ratio:.1f}일" if short_ratio is not None else "N/A"
        borrow_fee = c.get("borrow_fee_latest")
        borrow_fee_str = f"{borrow_fee:.2f}%" if borrow_fee is not None else "N/A"
        pct_chg = c.get("pct_change_20d")
        pct_chg_str = f"{pct_chg:+.1f}%" if pct_chg is not None else "N/A"

        lines.append(
            f"<b>{c['symbol']}</b> - {c['name']}\n"
            f"  병합: {c['ratio']} ({c['split_date']}, {c['days_since_split']}일 전)\n"
            f"  공매도비율: {short_pct_str} | 숏레이쇼: {short_ratio_str}\n"
            f"  차입이자율(APR): {borrow_fee_str}\n"
            f"  20일 거래량 변화: {pct_chg_str}\n"
        )

    return "\n".join(lines)


def send_telegram(message: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 환경변수가 없습니다.")
        print(message)
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    # 텔레그램 메시지 길이 제한(4096자) 대응 - 필요시 분할 전송
    max_len = 4000
    chunks = [message[i : i + max_len] for i in range(0, len(message), max_len)] or [message]

    for chunk in chunks:
        resp = requests.post(
            url,
            data={"chat_id": chat_id, "text": chunk, "parse_mode": "HTML"},
            timeout=15,
        )
        if resp.status_code != 200:
            log.error(f"텔레그램 전송 실패: {resp.status_code} {resp.text}")
        time.sleep(1)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main():
    log.info("최근 액면병합 종목 수집 중...")
    splits_df = fetch_recent_reverse_splits(config.SPLIT_LOOKBACK_DAYS)
    log.info(f"{len(splits_df)}개 종목 발견")

    if splits_df.empty:
        send_telegram(
            f"📊 액면병합 스크리너 ({datetime.now().strftime('%Y-%m-%d')})\n\n"
            f"최근 {config.SPLIT_LOOKBACK_DAYS}일 내 액면병합 종목이 없습니다."
        )
        return

    candidates = enrich_candidates(splits_df)
    message = format_message(candidates)
    send_telegram(message)
    log.info("완료")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log.exception("스캔 중 오류 발생")
        # 오류 발생 시에도 텔레그램으로 알림 (선택)
        try:
            send_telegram(f"⚠️ 스캐너 오류 발생: {e}")
        except Exception:
            pass
        sys.exit(1)
