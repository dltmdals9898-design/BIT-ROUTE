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

# --- TMAP App Key (하드코딩) ---
# 3번째 글자가 대문자 I인지 소문자 l인지 스크린샷상 구분이 어려우니 인증 오류 시 해당 글자만 확인하세요.
HARDCODED_TMAP_KEY = "P9IRybujnj2diDDjHtG8e4GY0y3FMsQp2p8QVQrZ"
NAVER_APP_NAME = "bit-route.streamlit.app"


# --- 1. 정류장 데이터 로드 ---
@st.cache_data
def load_stops():
    with open("stops.json", "r", encoding="utf-8") as f:
        return json.load(f)


stops_db = load_stops()

# 세션 상태 초기화
if "selected_codes" not in st.session_state:
    st.session_state["selected_codes"] = []
if "feedback" not in st.session_state:
    st.session_state["feedback"] = None


def safe_float(val, default=0.0):
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (ValueError, TypeError):
        return default


def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def wgs84_to_epsg3857(lon, lat):
    """WGS84(경도, 위도) -> 네이버지도 웹 URL용 EPSG:3857(Web Mercator) 변환"""
    r = 6378137.0
    x = lon * (r * math.pi / 180.0)
    lat_clamped = max(min(lat, 85.05112878), -85.05112878)
    y = r * math.log(math.tan(math.pi / 4.0 + math.radians(lat_clamped) / 2.0))
    return x, y


def clean_map_name(name):
    """지도 URL 구분자(, / :)가 이름에 섞여 경로가 깨지는 것을 방지"""
    cleaned = re.sub(r"[,/:]", " ", str(name)).strip()
    return re.sub(r"\s+", " ", cleaned) or "지점"


def make_tmap_deeplink(name, lon, lat):
    encoded = quote(name)
    return f"tmap://route?goalname={encoded}&goalx={lon}&goaly={lat}"


def make_kakaomap_link(name, lon, lat):
    encoded = quote(clean_map_name(name))
    return f"https://map.kakao.com/link/to/{encoded},{lat},{lon}"


def make_navermap_link(name, lon, lat):
    """네이버지도 앱 단일 목적지 자동차 길안내 (스마트폰 전용)"""
    encoded = quote(clean_map_name(name))
    return f"nmap://route/car?dlat={lat}&dlng={lon}&dname={encoded}&appname={quote(NAVER_APP_NAME)}"


def build_route_points(start_pt, ordered_stops, end_pt=None, include_end_pt=False):
    points = [
        {"label": "출발", "name": start_pt["name"], "lat": start_pt["lat"], "lon": start_pt["lon"]}
    ]
    for idx, s in enumerate(ordered_stops, start=1):
        points.append({
            "label": f"{idx}번",
            "name": f"{idx}.{s['mobile']} {s['name']}",
            "lat": s["lat"],
            "lon": s["lon"],
        })
    if include_end_pt and end_pt is not None:
        points.append({
            "label": "도착",
            "name": end_pt["name"],
            "lat": end_pt["lat"],
            "lon": end_pt["lon"],
        })
    return points


def make_kakaomap_route_links(start_pt, ordered_stops, end_pt=None, include_end_pt=False):
    """
    카카오맵 공식 웹 길찾기 URL 생성 (/link/by/car/이름,위도,경도/...)
    경유지 최대 5개(출발1 + 경유5 + 도착1 = 총 7지점)까지 지원하므로 초과 시 자동 분할.
    """
    points = build_route_points(start_pt, ordered_stops, end_pt, include_end_pt)
    if len(points) < 2:
        return []

    max_pts = 7
    links = []
    start_idx = 0
    part = 1
    while start_idx < len(points) - 1:
        end_idx = min(start_idx + max_pts - 1, len(points) - 1)
        chunk = points[start_idx : end_idx + 1]
        segments = [
            f"{quote(clean_map_name(p['name']))},{p['lat']},{p['lon']}"
            for p in chunk
        ]
        url = "https://map.kakao.com/link/by/car/" + "/".join(segments)
        links.append({
            "part": part,
            "range": f"{chunk[0]['label']} → {chunk[-1]['label']}",
            "url": url,
            "count": len(chunk),
        })
        start_idx = end_idx
        part += 1
    return links


def make_navermap_route_links(start_pt, ordered_stops, end_pt=None, include_end_pt=False):
    """
    네이버지도 경로 링크 생성 (앱 스킴 nmap:// + 웹 URL map.naver.com/p/directions/...)
    경유지 최대 5개(출발1 + 경유5 + 도착1 = 총 7지점)까지 지원하므로 초과 시 자동 분할.
    """
    points = build_route_points(start_pt, ordered_stops, end_pt, include_end_pt)
    if len(points) < 2:
        return []

    max_pts = 7
    links = []
    start_idx = 0
    part = 1
    while start_idx < len(points) - 1:
        end_idx = min(start_idx + max_pts - 1, len(points) - 1)
        chunk = points[start_idx : end_idx + 1]
        s_pt = chunk[0]
        e_pt = chunk[-1]
        vias = chunk[1:-1]

        # 1) 네이버지도 앱 URL 스킴 (공식, WGS84)
        app_params = [
            f"slat={s_pt['lat']}",
            f"slng={s_pt['lon']}",
            f"sname={quote(clean_map_name(s_pt['name']))}",
            f"dlat={e_pt['lat']}",
            f"dlng={e_pt['lon']}",
            f"dname={quote(clean_map_name(e_pt['name']))}",
        ]
        for vi, vp in enumerate(vias, start=1):
            app_params.extend([
                f"v{vi}lat={vp['lat']}",
                f"v{vi}lng={vp['lon']}",
                f"v{vi}name={quote(clean_map_name(vp['name']))}",
            ])
        app_params.append(f"appname={quote(NAVER_APP_NAME)}")
        app_url = "nmap://route/car?" + "&".join(app_params)

        # 2) 네이버지도 웹 URL (EPSG:3857 내부 형식)
        sx, sy = wgs84_to_epsg3857(s_pt["lon"], s_pt["lat"])
        ex, ey = wgs84_to_epsg3857(e_pt["lon"], e_pt["lat"])
        s_seg = f"{sx:.7f},{sy:.7f},{quote(clean_map_name(s_pt['name']))},,"
        e_seg = f"{ex:.7f},{ey:.7f},{quote(clean_map_name(e_pt['name']))},,"
        if vias:
            via_segs = []
            for vp in vias:
                vx, vy = wgs84_to_epsg3857(vp["lon"], vp["lat"])
                via_segs.append(f"{vx:.7f},{vy:.7f},{quote(clean_map_name(vp['name']))},,")
            via_path = ":".join(via_segs)
        else:
            via_path = "-"
        web_url = f"https://map.naver.com/p/directions/{s_seg}/{e_seg}/{via_path}/car"

        links.append({
            "part": part,
            "range": f"{s_pt['label']} → {e_pt['label']}",
            "app_url": app_url,
            "web_url": web_url,
            "count": len(chunk),
        })
        start_idx = end_idx
        part += 1
    return links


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
        "searchOption": "0",
        "viaPoints": via_points,
    }

    # 앱키 앞뒤 공백이나 복사 시 딸려온 한글('재발급' 등) 자동 제거
    m_key = re.search(r"[A-Za-z0-9_\-]{20,}", str(app_key))
    clean_key = m_key.group(0) if m_key else str(app_key).strip()
    if not clean_key.isascii():
        raise RuntimeError("TMAP App Key에 영문/숫자 외의 문자(한글 등)가 포함되어 있습니다. 키 값만 정확히 입력해 주세요.")

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "appKey": clean_key,
    }

    resp = requests.post(url, headers=headers, json=payload, timeout=20)
    if resp.status_code != 200:
        raise RuntimeError(f"TMAP API 오류 ({resp.status_code}): {resp.text}")

    data = resp.json()
    props = data.get("properties", {})
    total_distance = safe_float(props.get("totalDistance"), 0.0)
    total_time = safe_float(props.get("totalTime"), 0.0)

    ordered_stops = []
    route_coords = []
    stop_lookup = {s["mobile"]: s for s in via_stops}
    seen_codes = set()

    for feat in data.get("features", []):
        geom = feat.get("geometry", {})
        fprop = feat.get("properties", {})
        gtype = geom.get("type")

        if gtype == "Point":
            ptype = str(fprop.get("pointType", ""))
            if ptype.startswith("B"):
                vid = str(fprop.get("viaPointId", "")).strip()
                vname = str(fprop.get("viaPointName", "")).strip()
                m = re.search(r"(\d{4})", vid) or re.search(r"\[(\d{4})\]", vname)
                code = m.group(1) if m else vid
                if code in stop_lookup and code not in seen_codes:
                    seen_codes.add(code)
                    item = dict(stop_lookup[code])
                    item["arrive_time"] = fprop.get("arriveTime", "")
                    item["leg_time"] = int(safe_float(fprop.get("time"), 0.0))
                    item["leg_distance"] = int(safe_float(fprop.get("distance"), 0.0))
                    ordered_stops.append(item)
        elif gtype == "LineString":
            for coord in geom.get("coordinates", []):
                if len(coord) >= 2:
                    route_coords.append([safe_float(coord[1]), safe_float(coord[0])])

    return {
        "total_distance": total_distance,
        "total_time": total_time,
        "ordered_stops": ordered_stops,
        "route_coords": route_coords,
    }


# --- 2. 화면 UI ---
st.title("🚌 정류장 장애처리 최적 경로")
st.caption(f"등록 가능 정류장: {len(stops_db):,}개 (쉼터·테스트 제외, 4자리 모바일 번호 기준)")

# Secrets가 있으면 우선 사용하고, 없으면 상단 HARDCODED_TMAP_KEY 자동 사용
default_key = ""
try:
    default_key = st.secrets.get("TMAP_APP_KEY", "")
except Exception:
    default_key = ""
if not default_key:
    default_key = HARDCODED_TMAP_KEY

with st.sidebar:
    st.header("⚙️ 설정")
    app_key = st.text_input(
        "TMAP App Key (기본값 자동 적용)",
        value=default_key,
        type="password",
        help="코드에 기본 키가 들어가 있어 별도 입력 없이 바로 사용할 수 있습니다.",
    )
    st.divider()
    st.subheader("출발지 좌표 (기본: 성남시청)")
    start_name = st.text_input("출발지 이름", value="성남시청(출발)")
    start_lat = st.number_input("출발 위도", value=37.4200, format="%.6f")
    start_lon = st.number_input("출발 경도", value=127.1265, format="%.6f")

    st.subheader("도착지 설정")
    end_mode = st.radio(
        "마지막 목적지",
        ["가장 먼 정류장에서 종료", "출발지로 복귀", "직접 지정"],
        index=0,
    )
    custom_end_lat = st.number_input("도착 위도", value=37.4200, format="%.6f", disabled=(end_mode != "직접 지정"))
    custom_end_lon = st.number_input("도착 경도", value=127.1265, format="%.6f", disabled=(end_mode != "직접 지정"))

# --- 3. 정류장 번호 하나씩 등록 (엔터 또는 등록 버튼) ---
with st.form("add_stop_form", clear_on_submit=True):
    col_in, col_btn = st.columns([3.5, 1.2])
    code_input = col_in.text_input(
        "모바일 번호 입력",
        placeholder="4자리 번호 입력 (예: 7253)",
        label_visibility="collapsed",
        max_chars=10,
    )
    submitted = col_btn.form_submit_button("등록", type="primary", use_container_width=True)

    if submitted:
        cleaned = code_input.strip()
        m = re.search(r"\b(\d{4})\b", cleaned)
        if not m:
            st.session_state["feedback"] = ("error", f"4자리 모바일 번호를 입력해 주세요. (입력값: '{cleaned}')")
        else:
            code = m.group(1)
            if code not in stops_db:
                st.session_state["feedback"] = ("error", f"[{code}] 목록에 없는 정류장 번호입니다.")
            elif code in st.session_state["selected_codes"]:
                stop = stops_db[code]
                st.session_state["feedback"] = ("warning", f"[{code}] {stop['name']} 은(는) 이미 등록되어 있습니다.")
            elif len(st.session_state["selected_codes"]) >= 20:
                st.session_state["feedback"] = ("warning", "한 번에 최대 20개까지만 등록할 수 있습니다.")
            else:
                st.session_state["selected_codes"].append(code)
                stop = stops_db[code]
                st.session_state["feedback"] = ("success", f"[{code}] {stop['name']} 반영되었습니다.")

# 여러 번호 한 번에 붙여넣기 (보조 기능)
with st.expander("📋 여러 번호 한 번에 붙여넣기"):
    with st.form("bulk_add_form", clear_on_submit=True):
        bulk_text = st.text_area(
            "번호 여러 개 입력",
            placeholder="7253, 7080, 6117 처럼 복사해서 붙여넣기",
            height=80,
            label_visibility="collapsed",
        )
        bulk_submit = st.form_submit_button("일괄 등록", use_container_width=True)
        if bulk_submit:
            codes = list(dict.fromkeys(re.findall(r"\b\d{4}\b", bulk_text)))
            added = []
            missing = []
            for c in codes:
                if c not in stops_db:
                    missing.append(c)
                elif c not in st.session_state["selected_codes"] and len(st.session_state["selected_codes"]) < 20:
                    st.session_state["selected_codes"].append(c)
                    added.append(f"{c}({stops_db[c]['name']})")
            if added:
                msg = f"{len(added)}개 반영되었습니다: " + ", ".join(added)
                if missing:
                    msg += f" / 없는 번호: {', '.join(missing)}"
                st.session_state["feedback"] = ("success", msg)
            elif missing:
                st.session_state["feedback"] = ("error", f"목록에 없는 번호입니다: {', '.join(missing)}")
            else:
                st.session_state["feedback"] = ("warning", "새로 추가할 번호가 없습니다.")

# 반영/오류 알림 표시
if st.session_state["feedback"]:
    level, msg = st.session_state["feedback"]
    if level == "success":
        st.success(f"✅ {msg}")
    elif level == "warning":
        st.warning(f"⚠️ {msg}")
    else:
        st.error(f"❌ {msg}")

# --- 4. 등록된 정류장 목록 (개별 제거 / 전체 삭제) ---
selected_codes = st.session_state["selected_codes"]
matched_stops = [stops_db[c] for c in selected_codes if c in stops_db]

if matched_stops:
    h_col, clr_col = st.columns([3.5, 1.2])
    h_col.subheader(f"📝 등록된 정류장 ({len(matched_stops)}개)")
    if clr_col.button("전체 삭제", use_container_width=True):
        st.session_state["selected_codes"] = []
        st.session_state["feedback"] = ("warning", "등록된 정류장을 모두 삭제했습니다.")
        st.session_state.pop("route_result", None)
        st.rerun()

    for idx, s in enumerate(matched_stops, start=1):
        with st.container(border=True):
            c_info, c_del = st.columns([4.2, 1.0])
            addr_txt = f" · {s['addr']}" if s["addr"] else ""
            c_info.markdown(f"**{idx}. [{s['mobile']}] {s['name']}**{addr_txt}")
            if c_del.button("제거", key=f"remove_{s['mobile']}", use_container_width=True):
                st.session_state["selected_codes"].remove(s["mobile"])
                st.session_state["feedback"] = ("warning", f"[{s['mobile']}] {s['name']} 제거되었습니다.")
                st.session_state.pop("route_result", None)
                st.rerun()

# --- 5. 최적화 실행 ---
if st.button("🚀 최적 이동 경로 계산하기", type="primary", use_container_width=True):
    if not app_key:
        st.error("TMAP App Key가 비어 있습니다. 코드 상단 HARDCODED_TMAP_KEY 또는 사이드바 설정을 확인해 주세요.")
    elif len(matched_stops) < 2:
        st.error("최소 2개 이상의 정류장을 등록해 주세요.")
    elif len(matched_stops) > 20:
        st.error("한 번에 최대 20개까지 최적화할 수 있습니다.")
    else:
        start_pt = {"name": start_name, "lat": start_lat, "lon": start_lon}

        if end_mode == "출발지로 복귀":
            end_pt = {"name": f"{start_name}(복귀)", "lat": start_lat, "lon": start_lon}
            via_list = matched_stops
            last_stop = None
            include_end_pt = True
        elif end_mode == "직접 지정":
            end_pt = {"name": "지정 도착지", "lat": custom_end_lat, "lon": custom_end_lon}
            via_list = matched_stops
            last_stop = None
            include_end_pt = True
        else:
            farthest = max(
                matched_stops,
                key=lambda s: haversine_km(start_lat, start_lon, s["lat"], s["lon"]),
            )
            end_pt = {"name": f"[{farthest['mobile']}] {farthest['name']}", "lat": farthest["lat"], "lon": farthest["lon"]}
            via_list = [s for s in matched_stops if s["mobile"] != farthest["mobile"]]
            last_stop = farthest
            include_end_pt = False

        with st.spinner("실제 도로 기준 최적 순서를 계산하는 중..."):
            try:
                result = call_tmap_optimization(app_key, start_pt, end_pt, via_list)
                final_stops = list(result["ordered_stops"])
                if last_stop is not None:
                    final_stops.append(last_stop)
                st.session_state["route_result"] = {
                    "start_pt": start_pt,
                    "end_pt": end_pt,
                    "include_end_pt": include_end_pt,
                    "total_distance": result["total_distance"],
                    "total_time": result["total_time"],
                    "stops": final_stops,
                    "route_coords": result["route_coords"],
                }
            except Exception as e:
                st.error(f"경로 계산 실패: {e}")

# --- 6. 결과 표시 (요약 + 카카오맵/네이버지도 경로 열기 + 지도 + 체크리스트) ---
if "route_result" in st.session_state:
    res = st.session_state["route_result"]
    total_km = safe_float(res.get("total_distance"), 0.0) / 1000
    total_min = round(safe_float(res.get("total_time"), 0.0) / 60)

    st.divider()
    c1, c2, c3 = st.columns(3)
    c1.metric("방문 지점", f"{len(res['stops'])}곳")
    c2.metric("총 이동거리", f"{total_km:.1f} km")
    c3.metric("예상 소요시간", f"약 {total_min}분")

    kakao_links = make_kakaomap_route_links(
        res["start_pt"],
        res["stops"],
        end_pt=res.get("end_pt"),
        include_end_pt=res.get("include_end_pt", False),
    )
    naver_links = make_navermap_route_links(
        res["start_pt"],
        res["stops"],
        end_pt=res.get("end_pt"),
        include_end_pt=res.get("include_end_pt", False),
    )

    if len(kakao_links) > 1 or len(naver_links) > 1:
        st.caption("ℹ️ 카카오맵·네이버지도 모두 한 번에 경유지 5개(총 7지점)까지 지원해 구간별로 자동 분할됩니다.")

    # 카카오맵 전체 경로 (웹)
    if len(kakao_links) == 1:
        st.link_button(
            f"🟡 카카오맵 웹 경로 열기 ({kakao_links[0]['range']})",
            kakao_links[0]["url"],
            use_container_width=True,
        )
    elif len(kakao_links) > 1:
        k_cols = st.columns(len(kakao_links))
        for col, lk in zip(k_cols, kakao_links):
            col.link_button(
                f"🟡 카카오맵 구간 {lk['part']} ({lk['range']})",
                lk["url"],
                use_container_width=True,
            )

    # 네이버지도 전체 경로 (웹)
    if len(naver_links) == 1:
        st.link_button(
            f"🟢 네이버지도 웹 경로 열기 ({naver_links[0]['range']})",
            naver_links[0]["web_url"],
            use_container_width=True,
        )
    elif len(naver_links) > 1:
        nw_cols = st.columns(len(naver_links))
        for col, lk in zip(nw_cols, naver_links):
            col.link_button(
                f"🟢 네이버 웹 구간 {lk['part']} ({lk['range']})",
                lk["web_url"],
                use_container_width=True,
            )

    # 네이버지도 앱 전용 경로 (스마트폰용 nmap:// 스킴)
    if naver_links:
        btn_items = []
        for lk in naver_links:
            lbl = (
                f"네이버 앱으로 바로 열기 ({lk['range']})"
                if len(naver_links) == 1
                else f"네이버 앱 구간 {lk['part']} ({lk['range']})"
            )
            btn_items.append(
                f'<a href="{lk["app_url"]}" style="flex:1;min-width:160px;text-align:center;'
                f'padding:9px 12px;background:#03C75A;color:white;border-radius:8px;'
                f'text-decoration:none;font-size:14px;font-weight:600;">📱 {lbl}</a>'
            )
        st.markdown(
            f'<div style="display:flex;gap:8px;flex-wrap:wrap;margin:6px 0 12px 0;">{"".join(btn_items)}</div>',
            unsafe_allow_html=True,
        )

    if res["stops"]:
        center_lat = sum(s["lat"] for s in res["stops"]) / len(res["stops"])
        center_lon = sum(s["lon"] for s in res["stops"]) / len(res["stops"])
    else:
        center_lat = res["start_pt"]["lat"]
        center_lon = res["start_pt"]["lon"]

    m = folium.Map(location=[center_lat, center_lon], zoom_start=13)

    folium.Marker(
        [res["start_pt"]["lat"], res["start_pt"]["lon"]],
        popup=res["start_pt"]["name"],
        tooltip="출발",
        icon=folium.Icon(color="green", icon="play"),
    ).add_to(m)

    if res["route_coords"]:
        folium.PolyLine(res["route_coords"], color="#2563EB", weight=4, opacity=0.8).add_to(m)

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

    st.subheader("📍 최적 방문 순서")
    for idx, s in enumerate(res["stops"], start=1):
        with st.container(border=True):
            col_chk, col_info, col_btn = st.columns([0.5, 3.0, 2.5])
            done = col_chk.checkbox("", key=f"done_{idx}_{s['mobile']}")
            title = f"**{idx}. [{s['mobile']}] {s['name']}**"
            if done:
                title = f"~~{idx}. [{s['mobile']}] {s['name']}~~"
            addr_txt = f" · {s['addr']}" if s["addr"] else ""
            col_info.markdown(f"{title}  \n<small>관리번호 {s['mng_no']}{addr_txt}</small>", unsafe_allow_html=True)

            tmap_url = make_tmap_deeplink(s["name"], s["lon"], s["lat"])
            kakao_url = make_kakaomap_link(s["name"], s["lon"], s["lat"])
            naver_url = make_navermap_link(s["name"], s["lon"], s["lat"])
            col_btn.markdown(
                f'<div style="display:flex;gap:4px;flex-wrap:wrap;justify-content:flex-end;">'
                f'<a href="{tmap_url}" style="display:inline-block;padding:6px 9px;'
                f'background:#2563EB;color:white;border-radius:6px;text-decoration:none;'
                f'font-size:12px;font-weight:600;">티맵</a>'
                f'<a href="{kakao_url}" target="_blank" style="display:inline-block;padding:6px 9px;'
                f'background:#FEE500;color:#191919;border-radius:6px;text-decoration:none;'
                f'font-size:12px;font-weight:600;">카카오</a>'
                f'<a href="{naver_url}" style="display:inline-block;padding:6px 9px;'
                f'background:#03C75A;color:white;border-radius:6px;text-decoration:none;'
                f'font-size:12px;font-weight:600;">네이버</a>'
                f'</div>',
                unsafe_allow_html=True,
            )
