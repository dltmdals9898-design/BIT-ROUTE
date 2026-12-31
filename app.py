import json
import math
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import folium
import requests
import streamlit as st
from streamlit_folium import st_folium

st.set_page_config(
    page_title="정류장 장애처리 최적경로",
    page_icon="🚌",
    layout="centered",
)

# --- 1. 정류장 데이터 로드 ---
@st.cache_data
def load_stops():
    with open("stops.json", "r", encoding="utf-8") as f:
        return json.load(f)


stops_db = load_stops()


def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def make_tmap_deeplink(name, lon, lat):
    encoded = quote(name)
    return f"tmap://route?goalname={encoded}&goalx={lon}&goaly={lat}"


def make_kakaomap_link(name, lon, lat):
    encoded = quote(name)
    return f"https://map.kakao.com/link/to/{encoded},{lat},{lon}"


def call_tmap_optimization(app_key, start_pt, end_pt, via_stops):
    """TMAP 경유지 순서 최적화 API 호출 (10개 이하 -> 10, 11~20개 -> 20)"""
    if len(via_stops) <= 10:
        url = "https://apis.openapi.sk.com/tmap/routes/routeOptimization10?version=1"
    else:
        url = "https://apis.openapi.sk.com/tmap/routes/routeOptimization20?version=1"

    kst = timezone(timedelta(hours=9))
    start_time = datetime.now(kst).strftime("%Y%m%d%H%M")

    via_points = []
    for s in via_stops:
        via_points.append({
            "viaPointId": s["mobile"],
            "viaPointName": f"[{s['mobile']}] {s['name']}",
            "viaX": str(s["lon"]),
            "viaY": str(s["lat"]),
        })

    payload = {
        "reqCoordType": "WGS84GEO",
        "resCoordType": "WGS84GEO",
        "startName": start_pt["name"],
        "startX": str(start_pt["lon"]),
        "startY": str(start_pt["lat"]),
        "startTime": start_time,
        "endName": end_pt["name"],
        "endX": str(end_pt["lon"]),
        "endY": str(end_pt["lat"]),
        "searchOption": "0",  # 0: 교통최적+추천
        "viaPoints": via_points,
    }

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "appKey": app_key,
    }

    resp = requests.post(url, headers=headers, json=payload, timeout=20)
    if resp.status_code != 200:
        raise RuntimeError(f"TMAP API 오류 ({resp.status_code}): {resp.text}")

    data = resp.json()
    props = data.get("properties", {})
    total_distance = props.get("totalDistance", 0)
    total_time = props.get("totalTime", 0)

    # features에서 Point(방문 순서)와 LineString(경로선) 추출
    ordered_stops = []
    route_coords = []
    stop_lookup = {s["mobile"]: s for s in via_stops}

    for feat in data.get("features", []):
        geom = feat.get("geometry", {})
        fprop = feat.get("properties", {})
        gtype = geom.get("type")

        if gtype == "Point":
            ptype = fprop.get("pointType", "")
            # B1, B2, ... 가 경유지
            if ptype.startswith("B"):
                vid = str(fprop.get("viaPointId", "")).strip()
                # TMAP이 "[1] 7253" 형태로 접두어를 붙이는 경우 대비
                m = re.search(r"(\d{4})", vid)
                code = m.group(1) if m else vid
                if code in stop_lookup:
                    item = dict(stop_lookup[code])
                    item["arrive_time"] = fprop.get("arriveTime", "")
                    item["leg_time"] = int(fprop.get("time", 0))
                    item["leg_distance"] = int(fprop.get("distance", 0))
                    ordered_stops.append(item)
        elif gtype == "LineString":
            for coord in geom.get("coordinates", []):
                # GeoJSON은 [lon, lat] -> Folium은 [lat, lon]
                route_coords.append([coord[1], coord[0]])

    return {
        "total_distance": total_distance,
        "total_time": total_time,
        "ordered_stops": ordered_stops,
        "route_coords": route_coords,
    }


# --- 2. 화면 UI ---
st.title("🚌 정류장 장애처리 최적 경로")
st.caption(f"등록 정류장: {len(stops_db):,}개 (쉼터·테스트 제외, 4자리 모바일 번호 기준)")

# API 키 로드 (Streamlit Secrets 우선, 없으면 사이드바 입력)
default_key = ""
try:
    default_key = st.secrets.get("TMAP_APP_KEY", "")
except Exception:
    default_key = ""

with st.sidebar:
    st.header("⚙️ 설정")
    app_key = st.text_input(
        "TMAP App Key",
        value=default_key,
        type="password",
        help="SK open API에서 발급받은 TMAP App Key를 입력하세요.",
    )
    st.divider()
    st.subheader("출발지 좌표 (기본: 탄천종합운동장)")
    start_name = st.text_input("출발지 이름", value="탄천종합운동장(출발)")
    start_lat = st.number_input("출발 위도", value=37.411442, format="%.6f")
    start_lon = st.number_input("출발 경도", value=127.121306, format="%.6f")

    st.subheader("도착지 설정")
    end_mode = st.radio(
        "마지막 목적지",
        ["가장 먼 정류장에서 종료", "출발지로 복귀", "직접 지정"],
        index=0,
    )
    custom_end_lat = st.number_input("도착 위도", value=37.4200, format="%.6f", disabled=(end_mode != "직접 지정"))
    custom_end_lon = st.number_input("도착 경도", value=127.1265, format="%.6f", disabled=(end_mode != "직접 지정"))

# --- 3. 정류장 번호 입력 ---
raw_input = st.text_area(
    "오늘 방문할 4자리 모바일 번호 입력 (줄바꿈, 쉼표, 띄어쓰기 모두 가능)",
    placeholder="예시:\n7253, 7080, 6117\n5115 7151 7404 7367 5120",
    height=110,
)

# 4자리 숫자 자동 추출 (중복 입력 제거, 입력 순서 유지)
input_codes = list(dict.fromkeys(re.findall(r"\b\d{4}\b", raw_input)))
matched_stops = [stops_db[c] for c in input_codes if c in stops_db]
missing_codes = [c for c in input_codes if c not in stops_db]

if missing_codes:
    st.warning(f"목록에 없는 번호 ({len(missing_codes)}건): {', '.join(missing_codes)}")

if matched_stops:
    st.info(f"인식된 정류장 **{len(matched_stops)}개**: " + ", ".join([f"{s['mobile']}({s['name']})" for s in matched_stops]))

# --- 4. 최적화 실행 ---
if st.button("🚀 최적 이동 경로 계산하기", type="primary", use_container_width=True):
    if not app_key:
        st.error("왼쪽 사이드바(⚙️ 설정)에 TMAP App Key를 입력하거나 Secrets에 등록해 주세요.")
    elif len(matched_stops) < 2:
        st.error("최소 2개 이상의 정류장 번호를 입력해 주세요.")
    elif len(matched_stops) > 20:
        st.error("한 번에 최대 20개까지 최적화할 수 있습니다.")
    else:
        start_pt = {"name": start_name, "lat": start_lat, "lon": start_lon}

        # 도착지 결정
        if end_mode == "출발지로 복귀":
            end_pt = {"name": f"{start_name}(복귀)", "lat": start_lat, "lon": start_lon}
            via_list = matched_stops
            last_stop = None
        elif end_mode == "직접 지정":
            end_pt = {"name": "지정 도착지", "lat": custom_end_lat, "lon": custom_end_lon}
            via_list = matched_stops
            last_stop = None
        else:
            # 가장 먼 정류장을 도착지로 자동 설정
            farthest = max(
                matched_stops,
                key=lambda s: haversine_km(start_lat, start_lon, s["lat"], s["lon"]),
            )
            end_pt = {"name": f"[{farthest['mobile']}] {farthest['name']}", "lat": farthest["lat"], "lon": farthest["lon"]}
            via_list = [s for s in matched_stops if s["mobile"] != farthest["mobile"]]
            last_stop = farthest

        with st.spinner("실제 도로 기준 최적 순서를 계산하는 중..."):
            try:
                result = call_tmap_optimization(app_key, start_pt, end_pt, via_list)
                final_stops = list(result["ordered_stops"])
                if last_stop is not None:
                    final_stops.append(last_stop)
                st.session_state["route_result"] = {
                    "start_pt": start_pt,
                    "end_pt": end_pt,
                    "total_distance": result["total_distance"],
                    "total_time": result["total_time"],
                    "stops": final_stops,
                    "route_coords": result["route_coords"],
                }
            except Exception as e:
                st.error(f"경로 계산 실패: {e}")

# --- 5. 결과 표시 (요약 + 지도 + 체크리스트 + 티맵 바로가기) ---
if "route_result" in st.session_state:
    res = st.session_state["route_result"]
    total_km = float(res["total_distance"] or 0) / 1000
    total_min = round(float(res["total_time"] or 0) / 60)

    c1, c2, c3 = st.columns(3)
    c1.metric("방문 지점", f"{len(res['stops'])}곳")
    c2.metric("총 이동거리", f"{total_km:.1f} km")
    c3.metric("예상 소요시간", f"약 {total_min}분")

    # 지도 표시
    center_lat = sum(s["lat"] for s in res["stops"]) / len(res["stops"])
    center_lon = sum(s["lon"] for s in res["stops"]) / len(res["stops"])
    m = folium.Map(location=[center_lat, center_lon], zoom_start=13)

    # 출발지 마커
    folium.Marker(
        [res["start_pt"]["lat"], res["start_pt"]["lon"]],
        popup=res["start_pt"]["name"],
        tooltip="출발",
        icon=folium.Icon(color="green", icon="play"),
    ).add_to(m)

    # 경로선
    if res["route_coords"]:
        folium.PolyLine(res["route_coords"], color="#2563EB", weight=4, opacity=0.8).add_to(m)

    # 번호 마커
    for idx, s in enumerate(res["stops"], start=1):
        folium.Marker(
            [s["lat"], s["lon"]],
            popup=f"{idx}. [{s['mobile']}] {s['name']}",
            tooltip=f"{idx}번: {s['mobile']} {s['name']}",
            icon=folium.DivIcon(
                html=f"""
                <div style="background:#EF4444;color:white;border-radius:50%;
                width:26px;height:26px;text-align:center;line-height:26px;
                font-weight:bold;font-size:13px;border:2px solid white;
                box-shadow:0 1px 4px rgba(0,0,0,0.4);">{idx}</div>
                """
            ),
        ).add_to(m)

    st_folium(m, width=None, height=380, returned_objects=[])

    # 방문 순서 카드 + 원터치 내비 버튼
    st.subheader("📍 최적 방문 순서")
    for idx, s in enumerate(res["stops"], start=1):
        with st.container(border=True):
            col_chk, col_info, col_btn = st.columns([0.6, 3.4, 2.0])
            done = col_chk.checkbox("", key=f"done_{idx}_{s['mobile']}")
            title = f"**{idx}. [{s['mobile']}] {s['name']}**"
            if done:
                title = f"~~{idx}. [{s['mobile']}] {s['name']}~~"
            addr_txt = f" · {s['addr']}" if s["addr"] else ""
            col_info.markdown(f"{title}  \n<small>관리번호 {s['mng_no']}{addr_txt}</small>", unsafe_allow_html=True)

            tmap_url = make_tmap_deeplink(s["name"], s["lon"], s["lat"])
            kakao_url = make_kakaomap_link(s["name"], s["lon"], s["lat"])
            col_btn.markdown(
                f'<a href="{tmap_url}" style="display:inline-block;padding:6px 10px;'
                f'background:#2563EB;color:white;border-radius:6px;text-decoration:none;'
                f'font-size:13px;font-weight:600;margin-right:4px;">티맵</a>'
                f'<a href="{kakao_url}" target="_blank" style="display:inline-block;padding:6px 10px;'
                f'background:#FEE500;color:#191919;border-radius:6px;text-decoration:none;'
                f'font-size:13px;font-weight:600;">카카오</a>',
                unsafe_allow_html=True,
            )
