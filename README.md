# Reverse Split Scanner

최근 액면병합(reverse stock split)한 미국 상장 종목을 찾아서,
공매도 비율을 함께 보여주고, 그 중 **거래량이 지속적으로 감소 추세**인
종목만 걸러서 매일 텔레그램으로 알려주는 스캐너입니다.

## 동작 원리

1. `stockanalysis.com/actions/splits/` 에서 최근 병합 종목 목록 수집
2. `SPLIT_LOOKBACK_DAYS`(기본 90일) 이내 & Type=Reverse 인 것만 필터
3. 각 종목을 조회해서
   - yfinance: 공매도 비율(shortPercentOfFloat), 숏레이쇼(shortRatio)
   - fintel.io: 차입이자율(Short Borrow Fee Rate, 연율 APR%)
   - yfinance: 최근 20거래일 거래량이 "5일평균 < 10일평균 < 20일평균" 이면서
     선형회귀 기울기가 음수 → 지속 감소로 판단
4. 조건을 만족하는 종목만 골라서, 차입이자율 높은 순으로 정렬해 텔레그램 메시지로 전송

## 로컬 테스트

```bash
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN="본인의_봇_토큰"
export TELEGRAM_CHAT_ID="본인의_챗_아이디"
python scanner.py
```

## GitHub Actions 자동화 설정

1. 이 폴더를 GitHub 저장소로 push
2. 저장소 Settings → Secrets and variables → Actions 에서 다음 등록:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
3. `.github/workflows/scan.yml` 의 cron 스케줄은 기본적으로
   평일 KST 오전 6:30 (미국 장마감 직후)에 실행되도록 설정되어 있습니다.
   원하는 시간으로 `cron` 값을 수정하세요.
4. Actions 탭에서 "Run workflow" 버튼으로 수동 테스트 가능

## 조건 커스터마이징

`config.py` 에서 조정:

```python
SPLIT_LOOKBACK_DAYS = 90     # 병합 후 며칠까지 대상으로 볼지
VOLUME_LOOKBACK_DAYS = 30    # 거래량 추세 판단 기간
REQUEST_DELAY_SEC = 1.0      # yfinance 호출 간 딜레이
```

거래량 "지속 감소" 판단 기준을 바꾸고 싶으면 `scanner.py` 의
`get_volume_trend()` 함수를 수정하면 됩니다.

## 알아두실 점 (한계)

- **데이터 소스**: stockanalysis.com은 무료로 최근 ~50건 정도의 병합
  목록만 보여줍니다. 병합이 아주 많이 발생하는 시기엔 90일치가 다
  안 잡힐 수 있어요. 더 안정적인 데이터가 필요하면 유료 API
  (예: Nasdaq Data Link, Polygon.io)로 교체 권장.
- **공매도 데이터**: yfinance의 숏 데이터는 FINRA 정산 주기(약
  격주)에 맞춰 갱신되므로 매일 값이 바뀌진 않습니다. 참고용으로만
  쓰세요.
- **차입이자율(Borrow Fee)**: fintel.io를 무료로 스크래핑합니다.
  로그인 없이 볼 수 있는 공개 데이터지만, Cloudflare 등으로 요청이
  차단되거나 페이지 구조가 바뀌면 값이 비어(N/A) 나올 수 있습니다.
  이 경우 `get_borrow_fee()` 함수만 다시 손보면 됩니다. 정확한
  실시간 차입이자율이 꼭 필요하면 사용 중인 브로커(예: IBKR)의
  Short Sale Calculator를 참고하는 게 더 정확합니다.
- **사이트 구조 변경 리스크**: stockanalysis.com이 HTML 구조를
  바꾸면 파싱이 깨질 수 있습니다. 이 경우 `fetch_recent_reverse_splits()`
  함수만 다시 손보면 됩니다.
- yfinance는 비공식 API라 과도한 요청 시 일시적으로 차단될 수
  있어 `REQUEST_DELAY_SEC` 로 딜레이를 주고 있습니다.
