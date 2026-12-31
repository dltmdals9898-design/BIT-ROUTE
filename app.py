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

# --- 기본 설정 (여기만 수정하면 바로 반영됩니다) ---
# 3번째 글자를 대문자 I -> 소문자 l로 수정 (인증 오류 시 SK open API 대시보드에서 키를 직접 복사해 붙여넣으세요)
HARDCODED_TMAP_KEY = "P9lRybujnj2diDDjHtG8e4GY0y3FMsQp2p8QVQrZ"
DEFAULT_START_NAME = "탄천종합운동장(출발)"
DEFAULT_START_LAT = 37.410498   # stops.json 7361번(탄천종합운동장, 야탑1동) 기준
DEFAULT_START_LON = 127.122201  # stops.json 7361번(127.1222005) 반올림
NAVER_APP_NAME = "bit-route.streamlit.app"

MAX_STOPS = 20

DATE_PATTERN = re.compile(r"\d{2,4}\s*[.\-/]\s*\d{1,2}(?:\s*[.\-/]\s*\d{1,2})?\s*\.?")
NET_PATTERN = re.compile(r"(LTE|5G|CDMA|유선|SKT|LGU|LG\s*U\+|KT\s*\()", re.IGNORECASE)
TYPE_PATTERN = re.compile(r"^(LED|LCD)(\s*\([^)]*\))?$", re.IGNORECASE)
MOUNT_PATTERN = re.compile(r"^(거치형|독립형|지주형|벽부형|통합형|부착형)$")
MOBILE_LINE_PATTERN = re.compile(r"^0?(\d{4})$")
MNG_LINE_PATTERN = re.compile(r"^\d{1,4}$")


# --- 1. 정류장 데이터 로드 ---
@st.cache_data
def load_stops():
    with open("stops.json", "r", encoding="utf-8") as f:
        return json.load(f)


stops_db = load_stops()

# 세션 상태 초기화
if "selected_codes" not in st.session_state:
    st.session_state["selected_codes"] = []
if "stop_meta" not in st.session_state:
    st.session_state["stop_meta"] = {}
if "feedback" not in st.session_state:
    st.session_state["feedback"] = None


def safe_float(val, default=0.0):
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (ValueError, TypeError):
        return default


def sanitize_app_key(raw_key):
    """앱키 앞뒤 공백이나 복사 시 딸려온 한글('재발급' 등) 자동 제거"""
    m_key = re.search(r"[A-Za-z0-9_\-]{20,}", str(raw_key or ""))
    return m_key.group(0) if m_key else str(raw_key or "").strip()


def mask_app_key(raw_key):
    cleaned = sanitize_app_key(raw_key)
    if not cleaned:
        return "(비어 있음)"
    if len(cleaned) <= 10:
        return f"{cleaned[:2]}*** ({len(cleaned)}자)"
    return f"{cleaned[:5]}...{cleaned[-4:]} ({len(cleaned)}자)"


def haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def norm_name(text):
    return re.sub(r"[\s.\-_/()]+", "", str(text or "")).lower()


def classify_extra_fields(fields):
    """장애 내역의 부가 필드(정류장명, 통신, 유형, 설치형태, 설치일자, 제조사)를 자동 분류"""
    meta = {}
    leftovers = []
    for raw in fields:
        tok = str(raw).strip()
        if not tok:
            continue
        if DATE_PATTERN.fullmatch(tok):
            meta.setdefault("install_date", tok)
        elif NET_PATTERN.search(tok) and len(tok) <= 20:
            meta.setdefault("net", tok)
        elif TYPE_PATTERN.fullmatch(tok):
            meta.setdefault("type", tok)
        elif MOUNT_PATTERN.fullmatch(tok):
            meta.setdefault("mount", tok)
        elif MNG_LINE_PATTERN.fullmatch(tok):
            # 관리번호로 추정되는 짧은 숫자 라인은 무시
            continue
        else:
            leftovers.append(tok)

    if leftovers:
        meta["report_name"] = leftovers[0]
        if len(leftovers) >= 2:
            meta["maker"] = leftovers[-1]
    return meta


def parse_fault_or_codes(raw_text, stops_dict):
    """
    세 가지 입력 형태를 모두 지원:
    1) 세로형 장애 내역 복사본 (관리번호 / 0xxxx / 정류장명 / KT(LTE) / LED / 거치형 / 설치일 / 제조사)
    2) 가로형(엑셀/표) 탭 구분 복사본
    3) 단순 번호 목록 (7253, 7080 / 05081 06195 등)
    반환: (matched_codes, missing_codes, meta_map, mode)
    """
    lines = [ln.strip() for ln in str(raw_text or "").splitlines() if ln.strip()]
    if not lines:
        return [], [], {}, "empty"

    # 1) 탭 구분(엑셀 가로 복사) 형태 감지
    has_tabs = any("\t" in ln for ln in lines)
    if has_tabs:
        matched = []
        missing = []
        meta_map = {}
        seen = set()
        for ln in lines:
            cols = [c.strip() for c in ln.split("\t") if c.strip()]
            found_idx = None
            found_code = None
            for ci, col in enumerate(cols):
                m = MOBILE_LINE_PATTERN.fullmatch(col)
                if m and m.group(1) in stops_dict:
                    found_idx = ci
                    found_code = m.group(1)
                    break
            if found_code:
                if found_code not in seen:
                    seen.add(found_code)
                    matched.append(found_code)
                    after = cols[found_idx + 1 :]
                    meta = classify_extra_fields(after)
                    if meta:
                        meta_map[found_code] = meta
            else:
                # 유효 번호를 못 찾은 행에서 날짜가 아닌 0xxxx/xxxx 미등록 코드 체크
                scrubbed = DATE_PATTERN.sub(" ", ln)
                for m in re.finditer(r"(?<!\d)0?(\d{4})(?!\d)", scrubbed):
                    c = m.group(1)
                    if c not in stops_dict and c not in missing:
                        # 5자리 0xxxx이거나 일반 숫자 입력인 경우에만 미등록 표시
                        raw_tok = m.group(0)
                        if raw_tok.startswith("0") or len(cols) <= 2:
                            missing.append(c)
        return matched, missing, meta_map, "tsv"

    # 2) 세로형 장애 내역 감지 (0xxxx 단독 줄 또는 장비/통신 키워드 포함)
    is_vertical_report = any(
        re.fullmatch(r"0\d{4}", ln)
        or NET_PATTERN.search(ln)
        or TYPE_PATTERN.fullmatch(ln)
        or MOUNT_PATTERN.fullmatch(ln)
        for ln in lines
    )

    if is_vertical_report:
        anchors = []
        for idx, ln in enumerate(lines):
            m = MOBILE_LINE_PATTERN.fullmatch(ln)
            if m and m.group(1) in stops_dict:
                anchors.append((idx, m.group(1)))

        if anchors:
            matched = []
            meta_map = {}
            seen = set()
            mng_line_indices = set()

            for pos, (line_idx, code) in enumerate(anchors):
                next_anchor_idx = anchors[pos + 1][0] if pos + 1 < len(anchors) else len(lines)
                block_end = next_anchor_idx
                # 다음 정류장 번호 바로 위 줄이 짧은 숫자면 다음 항목의 관리번호로 보고 제외
                if pos + 1 < len(anchors) and next_anchor_idx - 1 > line_idx:
                    prev_ln = lines[next_anchor_idx - 1]
                    if MNG_LINE_PATTERN.fullmatch(prev_ln):
                        block_end = next_anchor_idx - 1
                        mng_line_indices.add(next_anchor_idx - 1)
                if pos == 0 and line_idx > 0 and MNG_LINE_PATTERN.fullmatch(lines[line_idx - 1]):
                    mng_line_indices.add(line_idx - 1)

                if code not in seen:
                    seen.add(code)
                    matched.append(code)
                    extra = lines[line_idx + 1 : block_end]
                    meta = classify_extra_fields(extra)
                    if meta:
                        meta_map[code] = meta

            # 0xxxx 형태인데 stops_db에 없는 번호만 미등록 후보로 검출 (관리번호·날짜 제외)
            missing = []
            for idx, ln in enumerate(lines):
                if idx in mng_line_indices:
                    continue
                if re.fullmatch(r"0\d{4}", ln):
                    c = ln[1:]
                    if c not in stops_dict and c not in missing:
                        missing.append(c)

            return matched, missing, meta_map, "vertical"

    # 3) 일반 번호 목록 (쉼표/띄어쓰기/줄바꿈 혼용, 4자리 및 0xxxx 5자리 모두 허용)
    scrubbed = DATE_PATTERN.sub(" ", raw_text)
    codes = list(dict.fromkeys(re.findall(r"(?<!\d)0?(\d{4})(?!\d)", scrubbed)))
    matched = [c for c in codes if c in stops_dict]
    missing = [c for c in codes if c not in stops_dict]
    return matched, missing, {}, "plain"


def format_meta_line(stop, meta):
    parts = [f"관리번호 {stop['mng_no']}"]
    if stop.get("addr"):
        parts.append(stop["addr"])
    if meta:
        hw = [meta.get(k) for k in ("type", "mount", "maker") if meta.get(k)]
        if hw:
            parts.append(" · ".join(hw))
        rep_name = meta.get("report_name", "")
        if rep_name and norm_name(rep_name) != norm_name(stop.get("name", "")):
            parts.append(f"내역명: {rep_name}")
    return " · ".join(parts)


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

    clean_key = sanitize_app_key(app_key)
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
st.caption(f"등록 가능 정류장: {len(stops_db):,}개 (쉼터·테스트 제외, 05081 / 5081 모두 입력 가능)")

secrets_key = ""
try:
    secrets_key = str(st.secrets.get("TMAP_APP_KEY", "") or "").strip()
except Exception:
    secrets_key = ""

if secrets_key:
    default_key = secrets_key
    default_key_source = "Streamlit Secrets"
else:
    default_key = HARDCODED_TMAP_KEY
    default_key_source = "코드 기본값"

with st.sidebar:
    st.header("⚙️ 설정")
    app_key = st.text_input(
        "TMAP App Key (기본값 자동 적용)",
        value=default_key,
        type="password",
        help="코드에 기본 키가 들어가 있어 별도 입력 없이 바로 사용할 수 있습니다.",
    )
    if app_key != default_key:
        active_key_source = "사이드바 직접 입력"
    else:
        active_key_source = default_key_source
    st.caption(f"적용 키: `{mask_app_key(app_key)}` · 출처: **{active_key_source}**")
    if active_key_source == "Streamlit Secrets":
        st.warning("Secrets의 TMAP_APP_KEY가 코드 기본값보다 우선 적용 중입니다. 이전/오류 키가 남아 있다면 Secrets에서 삭제하세요.")
    st.divider()
    st.subheader("출발지 좌표 (기본: 탄천종합운동장)")
    start_name = st.text_input("출발지 이름", value=DEFAULT_START_NAME)
    start_lat = st.number_input("출발 위도", value=DEFAULT_START_LAT, format="%.6f")
    start_lon = st.number_input("출발 경도", value=DEFAULT_START_LON, format="%.6f")

    st.subheader("도착지 설정")
    end_mode = st.radio(
        "마지막 목적지",
        ["가장 먼 정류장에서 종료", "출발지로 복귀", "직접 지정"],
        index=0,
    )
    custom_end_lat = st.number_input("도착 위도", value=DEFAULT_START_LAT, format="%.6f", disabled=(end_mode != "직접 지정"))
    custom_end_lon = st.number_input("도착 경도", value=DEFAULT_START_LON, format="%.6f", disabled=(end_mode != "직접 지정"))

# --- 3. 입력 탭 (기존 1개씩 등록 + 장애내역 붙여넣기) ---
tab_single, tab_bulk = st.tabs(["🔢 번호 1개씩 등록", "📋 장애내역 · 여러 번호 붙여넣기"])

with tab_single:
    with st.form("add_stop_form", clear_on_submit=True):
        col_in, col_btn = st.columns([3.5, 1.2])
        code_input = col_in.text_input(
            "모바일 번호 입력",
            placeholder="번호 입력 (예: 7253 또는 05081)",
            label_visibility="collapsed",
            max_chars=10,
        )
        submitted = col_btn.form_submit_button("등록", type="primary", use_container_width=True)

        if submitted:
            cleaned = code_input.strip()
            m = re.search(r"(?<!\d)0?(\d{4})(?!\d)", cleaned)
            if not m:
                st.session_state["feedback"] = ("error", f"4자리(또는 앞 0 포함 5자리) 모바일 번호를 입력해 주세요. (입력값: '{cleaned}')")
            else:
                code = m.group(1)
                if code not in stops_db:
                    st.session_state["feedback"] = ("error", f"[{code}] 목록에 없는 정류장 번호입니다.")
                elif code in st.session_state["selected_codes"]:
                    stop = stops_db[code]
                    st.session_state["feedback"] = ("warning", f"[{code}] {stop['name']} 은(는) 이미 등록되어 있습니다.")
                elif len(st.session_state["selected_codes"]) >= MAX_STOPS:
                    st.session_state["feedback"] = ("warning", f"한 번에 최대 {MAX_STOPS}개까지만 등록할 수 있습니다.")
                else:
                    st.session_state["selected_codes"].append(code)
                    stop = stops_db[code]
                    st.session_state["feedback"] = ("success", f"[{code}] {stop['name']} 반영되었습니다.")

with tab_bulk:
    st.caption("세로형 장애 내역(관리번호·0xxxx·정류장명·KT(LTE)·LED·거치형·설치일·제조사), 엑셀 표 복사, 단순 번호 나열 모두 자동 인식합니다.")
    with st.form("bulk_add_form", clear_on_submit=True):
        bulk_text = st.text_area(
            "장애 내역 또는 번호 여러 개 붙여넣기",
            placeholder="예시 1 (장애 내역 그대로 붙여넣기):\n678\n05081\n래미안위례.위례고운초등학교앞\nKT(LTE)\nLED\n거치형\n2025.12.31.\n솔루파인\n\n예시 2 (번호만):\n7253, 7080, 06195",
            height=170,
            label_visibility="collapsed",
        )
        col_opt, col_bsub = st.columns([2.8, 1.4])
        replace_mode = col_opt.checkbox("기존 목록 비우고 새로 반영", value=False)
        bulk_submit = col_bsub.form_submit_button("자동 분석 · 등록", type="primary", use_container_width=True)

        if bulk_submit:
            matched, missing, meta_map, mode = parse_fault_or_codes(bulk_text, stops_db)
            if replace_mode and (matched or missing):
                st.session_state["selected_codes"] = []
                st.session_state["stop_meta"] = {}
                st.session_state.pop("route_result", None)

            added = []
            duplicates = []
            overflow = []
            for c in matched:
                if c in st.session_state["selected_codes"]:
                    if c in meta_map:
                        st.session_state["stop_meta"][c] = meta_map[c]
                    duplicates.append(c)
                elif len(st.session_state["selected_codes"]) >= MAX_STOPS:
                    overflow.append(c)
                else:
                    st.session_state["selected_codes"].append(c)
                    if c in meta_map:
                        st.session_state["stop_meta"][c] = meta_map[c]
                    added.append(f"{c}({stops_db[c]['name']})")

            mode_label = {
                "vertical": "장애내역(세로형)",
                "tsv": "표(엑셀형)",
                "plain": "번호목록",
            }.get(mode, "")

            if added:
                prefix = f"[{mode_label}] " if mode_label else ""
                msg = f"{prefix}{len(added)}개 반영되었습니다."
                if duplicates:
                    msg += f" / 중복 제외 {len(duplicates)}건"
                if missing:
                    msg += f" / 없는 번호: {', '.join(missing)}"
                if overflow:
                    msg += f" / 최대 {MAX_STOPS}개 초과 제외: {', '.join(overflow)}"
                st.session_state["feedback"] = ("success", msg)
            elif missing:
                st.session_state["feedback"] = ("error", f"목록에 없는 번호입니다: {', '.join(missing)}")
            elif duplicates:
                st.session_state["feedback"] = ("warning", f"이미 등록된 번호입니다 ({len(duplicates)}건): {', '.join(duplicates)}")
            else:
                st.session_state["feedback"] = ("warning", "인식된 정류장 번호가 없습니다.")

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
        st.session_state["stop_meta"] = {}
        st.session_state["feedback"] = ("warning", "등록된 정류장을 모두 삭제했습니다.")
        st.session_state.pop("route_result", None)
        st.rerun()

    for idx, s in enumerate(matched_stops, start=1):
        with st.container(border=True):
            c_info, c_del = st.columns([4.2, 1.0])
            meta = st.session_state["stop_meta"].get(s["mobile"], {})
            detail = format_meta_line(s, meta)
            c_info.markdown(
                f"**{idx}. [{s['mobile']}] {s['name']}**  \n<small>{detail}</small>",
                unsafe_allow_html=True,
            )
            if c_del.button("제거", key=f"remove_{s['mobile']}", use_container_width=True):
                st.session_state["selected_codes"].remove(s["mobile"])
                st.session_state["stop_meta"].pop(s["mobile"], None)
                st.session_state["feedback"] = ("warning", f"[{s['mobile']}] {s['name']} 제거되었습니다.")
                st.session_state.pop("route_result", None)
                st.rerun()

# --- 5. 최적화 실행 ---
if st.button("🚀 최적 이동 경로 계산하기", type="primary", use_container_width=True):
    if not app_key:
        st.error("TMAP App Key가 비어 있습니다. 코드 상단 HARDCODED_TMAP_KEY 또는 사이드바 설정을 확인해 주세요.")
    elif len(matched_stops) < 2:
        st.error("최소 2개 이상의 정류장을 등록해 주세요.")
    elif len(matched_stops) > MAX_STOPS:
        st.error(f"한 번에 최대 {MAX_STOPS}개까지 최적화할 수 있습니다.")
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
                err_msg = str(e)
                st.error(f"경로 계산 실패: {err_msg}")
                if "INVALID_API_KEY" in err_msg or "(403)" in err_msg:
                    st.info(
                        f"**확인 사항** (현재 전송 키: `{mask_app_key(app_key)}` / 출처: **{active_key_source}**)\n"
                        "1. SK open API `대시보드 → 앱 → BIS 최적동선 → 앱키(appKey)`의 실제 값과 3번째 글자(`I` vs `l`) 등 오타 여부를 확인하세요.\n"
                        "2. `재발급`을 누른 적이 있다면 새 앱키를 `HARDCODED_TMAP_KEY`에 직접 복사해 붙여넣으세요.\n"
                        "3. `상품 관리` 탭에서 **TMAP** 상품이 켜져(ON) 있는지 확인하세요.\n"
                        "4. 출처가 `Streamlit Secrets`로 뜨면 Secrets에 남은 이전 키를 삭제하세요."
                    )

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
            meta = st.session_state["stop_meta"].get(s["mobile"], {})
            detail = format_meta_line(s, meta)
            col_info.markdown(f"{title}  \n<small>{detail}</small>", unsafe_allow_html=True)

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
