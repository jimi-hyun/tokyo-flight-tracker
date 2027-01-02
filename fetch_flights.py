import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

KST = timezone(timedelta(hours=9))
DATA_PATH = Path("data/flights.json")

TRIP_CONFIG = {
    "title": "도쿄 아리아케 아레나 2박 3일",
    "outbound_date": "2027-03-27",
    "return_date": "2027-03-29",
    "currency": "KRW",
    "adults": 1,
}

# 왕복 직항 추적 노선 (1일 3회 호출)
ROUND_TRIP_ROUTES = [
    {"key": "ICN-NRT", "label": "인천–나리타", "dep": "ICN", "arr": "NRT"},
    {"key": "CJJ-NRT", "label": "청주–나리타", "dep": "CJJ", "arr": "NRT"},
    {"key": "GMP-HND", "label": "김포–하네다", "dep": "GMP", "arr": "HND"},
]

# 편도 통합 추적 (1일 2회 호출 → 총 5회/일, 월 약 155회)
ONE_WAY_KR_AIRPORTS = "ICN,GMP,CJJ"
ONE_WAY_JP_AIRPORTS = "NRT,HND"


def get_api_key() -> str:
    api_key = os.getenv("SERPAPI_API_KEY") or os.getenv("SERPAPI_KEY")
    if not api_key:
        raise RuntimeError("SERPAPI_API_KEY (또는 SERPAPI_KEY) 환경 변수가 설정되지 않았습니다.")
    return api_key


def http_get_json(url: str, params: dict) -> dict:
    full_url = f"{url}?{urlencode(params)}"
    req = Request(full_url, headers={"User-Agent": "tokyo-flight-tracker/2.0"})
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")
        try:
            parsed = json.loads(body)
            if "error" in parsed:
                return {"error": parsed["error"], "http_status": e.code}
        except json.JSONDecodeError:
            pass
        return {"error": f"HTTP {e.code}: {body[:200]}", "http_status": e.code}
    except URLError as e:
        return {"error": f"Network error: {e}"}


def fetch_quota(api_key: str) -> dict:
    # account.json 조회는 검색 쿼터를 소모하지 않음
    data = http_get_json("https://serpapi.com/account.json", {"api_key": api_key})
    if "error" in data:
        return {"error": data["error"]}
    return {
        "plan": data.get("plan_name"),
        "searches_per_month": data.get("searches_per_month"),
        "this_month_usage": data.get("this_month_usage"),
        "plan_searches_left": data.get("plan_searches_left"),
    }


def query_google_flights(
    api_key: str,
    dep: str,
    arr: str,
    outbound_date: str,
    return_date: str | None = None,
    flight_type: str = "1",
) -> tuple[list[dict], str | None]:
    params = {
        "engine": "google_flights",
        "departure_id": dep,
        "arrival_id": arr,
        "outbound_date": outbound_date,
        "type": flight_type,  # 1: 왕복, 2: 편도
        "stops": "1",         # 1: 직항만 (경유편 제외)
        "currency": TRIP_CONFIG["currency"],
        "hl": "ko",
        "gl": "kr",
        "adults": str(TRIP_CONFIG["adults"]),
        "api_key": api_key,
    }
    if flight_type == "1" and return_date:
        params["return_date"] = return_date

    raw = http_get_json("https://serpapi.com/search.json", params)
    search_url = raw.get("search_metadata", {}).get("google_flights_url")

    # 직항 노선 미오픈(예: 청주-나리타 하계 스케줄 오픈 전)은 정상 빈 결과로 처리
    if "error" in raw:
        print(f"[INFO] {dep}->{arr} (type={flight_type}): {raw['error']}")
        return [], search_url

    combined = (raw.get("best_flights") or []) + (raw.get("other_flights") or [])
    parsed_items = []
    seen = set()

    for item in combined:
        price = item.get("price")
        legs = item.get("flights") or []
        if not isinstance(price, (int, float)) or not legs:
            continue

        first_leg = legs[0]
        last_leg = legs[-1]
        dep_info = first_leg.get("departure_airport") or {}
        arr_info = last_leg.get("arrival_airport") or {}

        dep_id = dep_info.get("id", dep.split(",")[0])
        arr_id = arr_info.get("id", arr.split(",")[0])
        dep_time = dep_info.get("time", "")
        arr_time = arr_info.get("time", "")
        airline = first_leg.get("airline", "Unknown")
        flight_no = first_leg.get("flight_number", "")
        duration = item.get("total_duration") or first_leg.get("duration")

        dedup_key = (dep_id, arr_id, airline, flight_no, dep_time, int(price))
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        # Day 1 공연(3/27 16:00 개장) 안전 도착 여부 플래그 (NRT 13:00 / HND 14:00 이전)
        day1_ok = None
        if outbound_date == TRIP_CONFIG["outbound_date"] and arr_id in ("NRT", "HND"):
            arr_hm = extract_hhmm(arr_time)
            if arr_hm is not None:
                cutoff = 1400 if arr_id == "HND" else 1300
                day1_ok = arr_hm <= cutoff

        parsed_items.append(
            {
                "route": f"{dep_id}-{arr_id}",
                "departure_id": dep_id,
                "arrival_id": arr_id,
                "airline": airline,
                "flight_number": flight_no,
                "departure_time": dep_time,
                "arrival_time": arr_time,
                "duration_min": duration,
                "price": int(price),
                "day1_safe": day1_ok,
                "booking_url": search_url,
            }
        )

    parsed_items.sort(key=lambda x: x["price"])
    return parsed_items[:15], search_url


def extract_hhmm(time_str: str) -> int | None:
    # 예: "2027-03-27 11:20" -> 1120
    if not time_str:
        return None
    parts = time_str.strip().split()
    hhmm = parts[-1] if parts else ""
    if ":" not in hhmm:
        return None
    try:
        h, m = hhmm.split(":")[:2]
        return int(h) * 100 + int(m)
    except ValueError:
        return None


def calc_route_30d_stats(history: list[dict], field: str, today_str: str, current_price: int | None) -> dict:
    today_dt = datetime.strptime(today_str, "%Y-%m-%d").date()
    cutoff_30d = today_dt - timedelta(days=30)

    past_prices = []
    window_prices = []

    for row in history:
        row_date_str = row.get("date")
        val = row.get(field)
        if not row_date_str or not isinstance(val, (int, float)) or val <= 0:
            continue
        try:
            row_dt = datetime.strptime(row_date_str, "%Y-%m-%d").date()
        except ValueError:
            continue

        if cutoff_30d <= row_dt <= today_dt:
            window_prices.append((row_dt, int(val)))
            if row_dt < today_dt:
                past_prices.append((row_dt, int(val)))

    # 직전 30일 평균(오늘 제외) 기준. 단, 첫 수집일 등 직전 데이터가 없으면 오늘 포함
    baseline_values = [p for _, p in past_prices] if past_prices else [p for _, p in window_prices]
    all_values = [p for _, p in window_prices]

    if not baseline_values or current_price is None:
        return {
            "current": current_price,
            "avg_30d": None,
            "min_30d": None,
            "max_30d": None,
            "diff_vs_avg_krw": None,
            "diff_vs_avg_pct": None,
            "prev_day_diff_krw": None,
            "sample_days": len(baseline_values),
            "is_30d_low": False,
        }

    avg_30d = round(sum(baseline_values) / len(baseline_values))
    min_30d = min(all_values)
    max_30d = max(all_values)
    diff_krw = current_price - avg_30d
    diff_pct = round((diff_krw / avg_30d) * 100, 1) if avg_30d else 0.0

    # 직전 기록 대비 변동
    prev_diff = None
    if past_prices:
        past_prices.sort(key=lambda x: x[0])
        prev_diff = current_price - past_prices[-1][1]

    return {
        "current": current_price,
        "avg_30d": avg_30d,
        "min_30d": min_30d,
        "max_30d": max_30d,
        "diff_vs_avg_krw": diff_krw,
        "diff_vs_avg_pct": diff_pct,
        "prev_day_diff_krw": prev_diff,
        "sample_days": len(baseline_values),
        "is_30d_low": len(all_values) >= 2 and current_price <= min_30d,
    }


def load_existing_history() -> list[dict]:
    if not DATA_PATH.exists():
        return []
    try:
        existing = json.loads(DATA_PATH.read_text(encoding="utf-8"))
        return existing.get("history", [])
    except Exception:
        return []


def main():
    api_key = get_api_key()
    now_kst = datetime.now(KST)
    today_str = now_kst.strftime("%Y-%m-%d")

    # 1. 왕복 직항 수집 (ICN-NRT, CJJ-NRT, GMP-HND)
    round_trips = {}
    search_urls = {}
    for route in ROUND_TRIP_ROUTES:
        flights, url = query_google_flights(
            api_key=api_key,
            dep=route["dep"],
            arr=route["arr"],
            outbound_date=TRIP_CONFIG["outbound_date"],
            return_date=TRIP_CONFIG["return_date"],
            flight_type="1",
        )
        round_trips[route["key"]] = flights
        search_urls[route["key"]] = url

    # 2. 편도 출국/귀국 통합 수집 (ICN, GMP, CJJ <-> NRT, HND)
    one_way_outbound, out_url = query_google_flights(
        api_key=api_key,
        dep=ONE_WAY_KR_AIRPORTS,
        arr=ONE_WAY_JP_AIRPORTS,
        outbound_date=TRIP_CONFIG["outbound_date"],
        flight_type="2",
    )
    one_way_inbound, in_url = query_google_flights(
        api_key=api_key,
        dep=ONE_WAY_JP_AIRPORTS,
        arr=ONE_WAY_KR_AIRPORTS,
        outbound_date=TRIP_CONFIG["return_date"],
        flight_type="2",
    )
    search_urls["ONE_WAY_OUT"] = out_url
    search_urls["ONE_WAY_IN"] = in_url

    # 3. 최저가 산출
    icn_nrt_min = round_trips["ICN-NRT"][0]["price"] if round_trips["ICN-NRT"] else None
    cjj_nrt_min = round_trips["CJJ-NRT"][0]["price"] if round_trips["CJJ-NRT"] else None
    gmp_hnd_min = round_trips["GMP-HND"][0]["price"] if round_trips["GMP-HND"] else None

    one_way_combo = None
    one_way_combo_min = None
    if one_way_outbound and one_way_inbound:
        best_out = one_way_outbound[0]
        best_in = one_way_inbound[0]
        one_way_combo_min = best_out["price"] + best_in["price"]
        one_way_combo = {
            "total_price": one_way_combo_min,
            "outbound": best_out,
            "inbound": best_in,
            "same_kr_airport": best_out["departure_id"] == best_in["arrival_id"],
        }

    candidates = [p for p in (icn_nrt_min, cjj_nrt_min, gmp_hnd_min, one_way_combo_min) if p is not None]
    overall_min = min(candidates) if candidates else None

    # 4. 기존 히스토리 병합 (오늘 날짜 덮어쓰기)
    history = load_existing_history()
    today_snapshot = {
        "date": today_str,
        "icn_nrt_rt_min": icn_nrt_min,
        "cjj_nrt_rt_min": cjj_nrt_min,
        "gmp_hnd_rt_min": gmp_hnd_min,
        "one_way_combo_min": one_way_combo_min,
        "overall_min": overall_min,
    }

    history = [row for row in history if row.get("date") != today_str]
    history.append(today_snapshot)
    history.sort(key=lambda x: x.get("date", ""))

    # 기존 행에 overall_min이 비어있다면 자동 보정
    for row in history:
        if row.get("overall_min") is None:
            vals = [
                row.get(k)
                for k in ("icn_nrt_rt_min", "cjj_nrt_rt_min", "gmp_hnd_rt_min", "one_way_combo_min")
                if isinstance(row.get(k), (int, float)) and row.get(k) > 0
            ]
            row["overall_min"] = min(vals) if vals else None

    # 5. 지난 1개월(30일) 평균 대비 통계 사전 계산
    analytics_30d = {
        "overall": calc_route_30d_stats(history, "overall_min", today_str, overall_min),
        "ICN-NRT": calc_route_30d_stats(history, "icn_nrt_rt_min", today_str, icn_nrt_min),
        "CJJ-NRT": calc_route_30d_stats(history, "cjj_nrt_rt_min", today_str, cjj_nrt_min),
        "GMP-HND": calc_route_30d_stats(history, "gmp_hnd_rt_min", today_str, gmp_hnd_min),
        "ONE-WAY": calc_route_30d_stats(history, "one_way_combo_min", today_str, one_way_combo_min),
    }

    # 6. 쿼터 조회 및 JSON 저장
    quota = fetch_quota(api_key)
    payload = {
        "trip": TRIP_CONFIG,
        "updated_at_kst": now_kst.strftime("%Y-%m-%d %H:%M:%S KST"),
        "serpapi_quota": quota,
        "search_urls": search_urls,
        "round_trips": round_trips,
        "one_way_outbound": one_way_outbound,
        "one_way_inbound": one_way_inbound,
        "one_way_combo": one_way_combo,
        "analytics_30d": analytics_30d,
        "history": history,
    }

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    DATA_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[DONE] Updated {DATA_PATH} | ICN={icn_nrt_min}, CJJ={cjj_nrt_min}, GMP={gmp_hnd_min}, OW={one_way_combo_min}")


if __name__ == "__main__":
    main()
