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

MAX_REGISTER_STOPS = 60  # 전체 목록 등록 한도 (팀 분리 후 각 팀별 20개 이하로 최적화)
MAX_ROUTE_STOPS = 20     # TMAP 경유지 최적화 1회 호출 최대 한도

TEAM_INFO = {
    "all": {"name": "전체", "desc": "전체 등록 정류장"},
    "sw": {"name": "수정·중원팀", "desc": "수정구(5) · 중원구(6) 전담"},
    "bd": {"name": "분당팀", "desc": "분당구(7) 전담"},
}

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
if "team_overrides" not in st.session_state:
    st.session_state["team_overrides"] = {}  # {mobile: "sw" | "bd"}
if "feedback" not in st.session_state:
    st.session_state["feedback"] = None
if "split_mode" not in st.session_state:
    st.session_state["split_mode"] = False
if "selected_team" not in st.session_state:
    st.session_state["selected_team"] = None  # "sw" | "bd" | None
if "route_results" not in st.session_state:
    st.session_state["route_results"] = {}  # key: "all" | "sw" | "bd"
if "done_codes" not in st.session_state:
    st.session_state["done_codes"] = {}  # {team_key: set(mobile)}
if "last_done_code" not in st.session_state:
    st.session_state["last_done_code"] = {}  # {team_key: mobile}
if "res_gen" not in st.session_state:
    st.session_state["res_gen"] = {}  # {team_key: int} (재정렬/재계산 시 위젯 키 갱신)


def get_district(code):
    """4자리 모바일 번호 첫 자리로 권역 판별"""
    c = str(code or "").strip()
    if len(c) == 5 and c.startswith("0"):
        c = c[1:]
    if c.startswith("5"):
        return "수정구"
    if c.startswith("6"):
        return "중원구"
    if c.startswith("7"):
        return "분당구"
    return "기타"


def get_default_team_key(code):
    """4자리 모바일 번호 첫 자리 기준 기본 전담 팀 (5·6 -> sw, 7 -> bd)"""
    district = get_district(code)
    if district in ("수정구", "중원구"):
        return "sw"
    if district == "분당구":
        return "bd"
    return "other"


def get_team_key(code, overrides=None):
    """수동 이동(override)을 반영한 현재 배정 팀 반환"""
    c = str(code or "").strip()
    if len(c) == 5 and c.startswith("0"):
        c = c[1:]
    if overrides and c in overrides:
        return overrides[c]
    return get_default_team_key(c)


def split_stops_by_team(stops_list, overrides=None):
    """정류장 리스트를 수정·중원팀, 분당팀, 기타로 분리 (수동 팀 이동 반영)"""
    sw_stops = []
    bd_stops = []
    other_stops = []
    for s in stops_list:
        tk = get_team_key(s["mobile"], overrides)
        if tk == "sw":
            sw_stops.append(s)
        elif tk == "bd":
            bd_stops.append(s)
        else:
            other_stops.append(s)
    return sw_stops, bd_stops, other_stops


def clear_team_done_state(team_key, mobile=None):
    """완료 체크 상태 초기화 (mobile 지정 시 해당 정류장만 해제)"""
    done_map = st.session_state.get("done_codes", {})
    last_map = st.session_state.get("last_done_code", {})
    if mobile is None:
        done_map[team_key] = set()
        last_map.pop(team_key, None)
    else:
        if team_key in done_map:
            done_map[team_key].discard(mobile)
        if last_map.get(team_key) == mobile:
            last_map.pop(team_key, None)


def invalidate_routes_for_code(code, both_teams=False):
    """정류장 추가/삭제/팀이동 시 영향받는 팀 및 전체 캐시 결과 무효화"""
    results = st.session_state.get("route_results", {})
    if both_teams:
        for tk in ("sw", "bd"):
            results.pop(tk, None)
            clear_team_done_state(tk)
    else:
        results.pop("all", None)
        clear_team_done_state("all", code)
        tk = get_team_key(code, st.session_state.get("team_overrides"))
        if tk in ("sw", "bd"):
            results.pop(tk, None)
            clear_team_done_state(tk, code)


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
                scrubbed = DATE_PATTERN.sub(" ", ln)
                for m in re.finditer(r"(?<!\d)0?(\d{4})(?!\d)", scrubbed):
                    c = m.group(1)
                    if c not in stops_dict and c not in missing:
                        raw_tok = m.group(0)
                        if raw_tok.startswith("0") or len(cols) <= 2:
                            missing.append(c)
        return matched, missing, meta_map, "tsv"

    # 2) 세로형 장애 내역 감지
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

            missing = []
            for idx, ln in enumerate(lines):
                if idx in mng_line_indices:
                    continue
                if re.fullmatch(r"0\d{4}", ln):
                    c = ln[1:]
                    if c not in stops_dict and c not in missing:
                        missing.append(c)

            return matched, missing, meta_map, "vertical"

    # 3) 일반 번호 목록
    scrubbed = DATE_PATTERN.sub(" ", raw_text)
    codes = list(dict.fromkeys(re.findall(r"(?<!\d)0?(\d{4})(?!\d)", scrubbed)))
    matched = [c for c in codes if c in stops_dict]
    missing = [c for c in codes if c not in stops_dict]
    return matched, missing, {}, "plain"


def format_meta_line(stop, meta, include_district=True, overrides=None):
    parts = []
    if include_district:
        dist = get_district(stop["mobile"])
        if overrides and stop["mobile"] in overrides:
            dist = f"{dist} (수동 이동)"
        parts.append(dist)
    parts.append(f"관리번호 {stop['mng_no']}")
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


def compute_resort_plan(stops_list, done_codes_set, anchor_mobile):
    """
    방금 끝낸 정류장(anchor_mobile)을 새 출발지로 두고,
    체크 완료된 정류장(done_codes_set)과 anchor_mobile을 제외한 남은 정류장 목록 반환.
    반환: (anchor_stop, excluded_stops, remaining_stops)
    """
    anchor_stop = None
    for s in stops_list:
        if s["mobile"] == anchor_mobile:
            anchor_stop = s
            break
    if anchor_stop is None:
        return None, [], list(stops_list)

    excluded = []
    remaining = []
    for s in stops_list:
        if s["mobile"] == anchor_mobile or s["mobile"] in done_codes_set:
            excluded.append(s)
        else:
            remaining.append(s)
    return anchor_stop, excluded, remaining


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
    """카카오맵 공식 웹 길찾기 URL 생성 (경유지 최대 5개, 총 7지점 초과 시 자동 분할)"""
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
    """네이버지도 경로 링크 생성 (앱 스킴 nmap:// + 웹 URL map.naver.com/p/directions/...)"""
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

    # 응답 features에서 누락된 경유지가 있으면 뒤에 보강
    for s in via_stops:
        if s["mobile"] not in seen_codes:
            ordered_stops.append(dict(s))

    return {
        "total_distance": total_distance,
        "total_time": total_time,
        "ordered_stops": ordered_stops,
        "route_coords": route_coords,
    }


def render_single_stop_links(stop):
    tmap_url = make_tmap_deeplink(stop["name"], stop["lon"], stop["lat"])
    kakao_url = make_kakaomap_link(stop["name"], stop["lon"], stop["lat"])
    naver_url = make_navermap_link(stop["name"], stop["lon"], stop["lat"])
    return (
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
        f'</div>'
    )


def remove_stop_action(mobile, name):
    if mobile in st.session_state["selected_codes"]:
        st.session_state["selected_codes"].remove(mobile)
    prev_tk = get_team_key(mobile, st.session_state.get("team_overrides"))
    st.session_state["stop_meta"].pop(mobile, None)
    st.session_state["team_overrides"].pop(mobile, None)
    st.session_state["feedback"] = ("warning", f"[{mobile}] {name} 제거되었습니다.")
    st.session_state["route_results"].pop("all", None)
    clear_team_done_state("all", mobile)
    if prev_tk in ("sw", "bd"):
        st.session_state["route_results"].pop(prev_tk, None)
        clear_team_done_state(prev_tk, mobile)
    st.rerun()


def move_stop_team_action(mobile, name, dest_team):
    """정류장을 수정·중원팀(sw) ↔ 분당팀(bd) 사이에서 수동 이동"""
    overrides = st.session_state["team_overrides"]
    default_tk = get_default_team_key(mobile)
    if dest_team == default_tk:
        overrides.pop(mobile, None)
    else:
        overrides[mobile] = dest_team

    # 두 팀의 계산 결과 및 완료 상태 초기화 (이동된 정류장이 반영되도록)
    invalidate_routes_for_code(mobile, both_teams=True)

    # 현재 선택된 팀의 마지막 정류장을 넘겼다면 선택 해제
    cur_sel = st.session_state.get("selected_team")
    if cur_sel in ("sw", "bd"):
        rem = [
            c for c in st.session_state["selected_codes"]
            if c in stops_db and get_team_key(c, overrides) == cur_sel
        ]
        if not rem:
            st.session_state["selected_team"] = None

    dest_name = TEAM_INFO[dest_team]["name"]
    tag = "원래 팀 복귀" if dest_team == default_tk else "수동 이동"
    st.session_state["feedback"] = ("success", f"[{mobile}] {name} → **{dest_name}**으로 이동되었습니다 ({tag}).")
    st.rerun()


def on_toggle_done(team_key, mobile, chk_key, select_key, ordered_mobiles):
    """체크박스 변경 시 완료 목록과 '방금 끝낸 정류장' 기본 선택값을 갱신"""
    checked = bool(st.session_state.get(chk_key, False))
    done_set = st.session_state["done_codes"].setdefault(team_key, set())
    if checked:
        done_set.add(mobile)
        st.session_state["last_done_code"][team_key] = mobile
        st.session_state[select_key] = mobile
    else:
        done_set.discard(mobile)
        if st.session_state["last_done_code"].get(team_key) == mobile:
            remaining_checked = [c for c in ordered_mobiles if c in done_set]
            if remaining_checked:
                st.session_state["last_done_code"][team_key] = remaining_checked[-1]
                st.session_state[select_key] = remaining_checked[-1]
            else:
                st.session_state["last_done_code"].pop(team_key, None)


def run_and_store_route(
    app_key,
    active_key_source,
    team_key,
    base_start_pt,
    start_pt,
    stops_to_visit,
    end_mode,
    custom_end_lat,
    custom_end_lon,
    completed_stops=None,
    is_resort=False,
):
    """TMAP 최적화 호출(남은 1곳은 직행 처리) 후 결과 캐시에 저장"""
    team_label = TEAM_INFO[team_key]["name"]
    completed_list = list(completed_stops or [])

    if end_mode == "출발지로 복귀":
        # 재정렬하더라도 복귀 목적지는 최초 출발지(예: 탄천종합운동장) 유지
        end_pt = {
            "name": f"{base_start_pt['name'].replace('(출발)', '')}(복귀)",
            "lat": base_start_pt["lat"],
            "lon": base_start_pt["lon"],
        }
        via_list = stops_to_visit
        last_stop = None
        include_end_pt = True
    elif end_mode == "직접 지정":
        end_pt = {"name": "지정 도착지", "lat": custom_end_lat, "lon": custom_end_lon}
        via_list = stops_to_visit
        last_stop = None
        include_end_pt = True
    else:
        farthest = max(
            stops_to_visit,
            key=lambda s: haversine_km(start_pt["lat"], start_pt["lon"], s["lat"], s["lon"]),
        )
        end_pt = {"name": f"[{farthest['mobile']}] {farthest['name']}", "lat": farthest["lat"], "lon": farthest["lon"]}
        via_list = [s for s in stops_to_visit if s["mobile"] != farthest["mobile"]]
        last_stop = farthest
        include_end_pt = False

    # 남은 정류장이 1곳뿐이고 도착지 추가가 없는 경우 API 호출 없이 직행 안내
    if len(stops_to_visit) == 1 and not include_end_pt:
        only = stops_to_visit[0]
        next_gen = st.session_state["res_gen"].get(team_key, 0) + 1
        st.session_state["res_gen"][team_key] = next_gen
        st.session_state["done_codes"][team_key] = set()
        st.session_state["last_done_code"].pop(team_key, None)
        st.session_state["route_results"][team_key] = {
            "team_key": team_key,
            "team_name": team_label,
            "base_start_pt": base_start_pt,
            "start_pt": start_pt,
            "end_pt": end_pt,
            "include_end_pt": False,
            "total_distance": None,
            "total_time": None,
            "stops": [dict(only)],
            "route_coords": [[start_pt["lat"], start_pt["lon"]], [only["lat"], only["lon"]]],
            "completed_stops": completed_list,
            "is_resort": is_resort,
            "gen": next_gen,
        }
        return True

    spinner_msg = (
        f"{team_label} 방금 끝낸 정류장 기준으로 남은 {len(stops_to_visit)}곳을 다시 정렬하는 중..."
        if is_resort
        else f"{team_label} 실제 도로 기준 최적 순서를 계산하는 중..."
    )
    with st.spinner(spinner_msg):
        try:
            result = call_tmap_optimization(app_key, start_pt, end_pt, via_list)
            final_stops = list(result["ordered_stops"])
            if last_stop is not None:
                final_stops.append(last_stop)
            next_gen = st.session_state["res_gen"].get(team_key, 0) + 1
            st.session_state["res_gen"][team_key] = next_gen
            st.session_state["done_codes"][team_key] = set()
            st.session_state["last_done_code"].pop(team_key, None)
            st.session_state["route_results"][team_key] = {
                "team_key": team_key,
                "team_name": team_label,
                "base_start_pt": base_start_pt,
                "start_pt": start_pt,
                "end_pt": end_pt,
                "include_end_pt": include_end_pt,
                "total_distance": result["total_distance"],
                "total_time": result["total_time"],
                "stops": final_stops,
                "route_coords": result["route_coords"],
                "completed_stops": completed_list,
                "is_resort": is_resort,
                "gen": next_gen,
            }
            return True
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
            return False


# --- 2. 화면 UI ---
st.title("🚌 정류장 장애처리 최적 경로")
st.caption(
    f"등록 가능 정류장: {len(stops_db):,}개 · "
    "5=수정구, 6=중원구, 7=분당구 (05081 / 5081 모두 입력 가능)"
)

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

# --- 3. 입력 탭 (1개씩 등록 + 장애내역 붙여넣기) ---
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
                elif len(st.session_state["selected_codes"]) >= MAX_REGISTER_STOPS:
                    st.session_state["feedback"] = ("warning", f"전체 목록은 최대 {MAX_REGISTER_STOPS}개까지 등록할 수 있습니다.")
                else:
                    st.session_state["selected_codes"].append(code)
                    invalidate_routes_for_code(code)
                    stop = stops_db[code]
                    district = get_district(code)
                    tk = get_team_key(code, st.session_state["team_overrides"])
                    team_tag = f" → {TEAM_INFO[tk]['name']}" if tk in TEAM_INFO else ""
                    st.session_state["feedback"] = ("success", f"[{code}] {stop['name']} ({district}{team_tag}) 반영되었습니다.")

with tab_bulk:
    st.caption(
        f"세로형 장애 내역, 엑셀 표 복사, 단순 번호 나열 모두 자동 인식합니다. "
        f"(전체 최대 {MAX_REGISTER_STOPS}개 등록 → 팀 나누기 후 팀별 최대 {MAX_ROUTE_STOPS}개 최적화)"
    )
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
                st.session_state["team_overrides"] = {}
                st.session_state["split_mode"] = False
                st.session_state["selected_team"] = None
                st.session_state["route_results"] = {}
                st.session_state["done_codes"] = {}
                st.session_state["last_done_code"] = {}

            added_sw = 0
            added_bd = 0
            added_count = 0
            duplicates = []
            overflow = []
            for c in matched:
                if c in st.session_state["selected_codes"]:
                    if c in meta_map:
                        st.session_state["stop_meta"][c] = meta_map[c]
                    duplicates.append(c)
                elif len(st.session_state["selected_codes"]) >= MAX_REGISTER_STOPS:
                    overflow.append(c)
                else:
                    st.session_state["selected_codes"].append(c)
                    if c in meta_map:
                        st.session_state["stop_meta"][c] = meta_map[c]
                    invalidate_routes_for_code(c)
                    added_count += 1
                    tk = get_team_key(c, st.session_state["team_overrides"])
                    if tk == "sw":
                        added_sw += 1
                    elif tk == "bd":
                        added_bd += 1

            mode_label = {
                "vertical": "장애내역(세로형)",
                "tsv": "표(엑셀형)",
                "plain": "번호목록",
            }.get(mode, "")

            if added_count:
                prefix = f"[{mode_label}] " if mode_label else ""
                msg = f"{prefix}{added_count}개 반영되었습니다 (수정·중원 {added_sw} / 분당 {added_bd})."
                if duplicates:
                    msg += f" / 중복 제외 {len(duplicates)}건"
                if missing:
                    msg += f" / 없는 번호: {', '.join(missing)}"
                if overflow:
                    msg += f" / 최대 {MAX_REGISTER_STOPS}개 초과 제외: {', '.join(overflow)}"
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

# --- 4. 등록된 정류장 목록 & 권역별 2개 팀 분리 (수동 팀 넘기기 지원) ---
overrides = st.session_state["team_overrides"]
selected_codes = st.session_state["selected_codes"]
matched_stops = [stops_db[c] for c in selected_codes if c in stops_db]
sw_stops, bd_stops, other_stops = split_stops_by_team(matched_stops, overrides)

sw_5 = sum(1 for s in sw_stops if get_district(s["mobile"]) == "수정구")
sw_6 = sum(1 for s in sw_stops if get_district(s["mobile"]) == "중원구")
sw_moved = sum(1 for s in sw_stops if s["mobile"] in overrides)
bd_moved = sum(1 for s in bd_stops if s["mobile"] in overrides)

active_team_key = "all"
target_stops = matched_stops

if matched_stops:
    st.divider()
    h_col, clr_col = st.columns([3.5, 1.2])
    if not st.session_state["split_mode"]:
        h_col.subheader(f"📝 등록된 정류장 ({len(matched_stops)}개)")
    else:
        h_col.subheader(f"🔀 팀별 분리 목록 (총 {len(matched_stops)}개)")

    if clr_col.button("전체 삭제", use_container_width=True):
        st.session_state["selected_codes"] = []
        st.session_state["stop_meta"] = {}
        st.session_state["team_overrides"] = {}
        st.session_state["split_mode"] = False
        st.session_state["selected_team"] = None
        st.session_state["route_results"] = {}
        st.session_state["done_codes"] = {}
        st.session_state["last_done_code"] = {}
        st.session_state["feedback"] = ("warning", "등록된 정류장을 모두 삭제했습니다.")
        st.rerun()

    if not st.session_state["split_mode"]:
        if st.button(
            f"🔀 권역별 2개 팀으로 나누기 (수정·중원 {len(sw_stops)}개 / 분당 {len(bd_stops)}개)",
            type="secondary",
            use_container_width=True,
        ):
            st.session_state["split_mode"] = True
            if sw_stops and not bd_stops:
                st.session_state["selected_team"] = "sw"
            elif bd_stops and not sw_stops:
                st.session_state["selected_team"] = "bd"
            else:
                st.session_state["selected_team"] = None
            st.rerun()

        tot_5 = sum(1 for s in matched_stops if get_district(s["mobile"]) == "수정구")
        tot_6 = sum(1 for s in matched_stops if get_district(s["mobile"]) == "중원구")
        tot_7 = sum(1 for s in matched_stops if get_district(s["mobile"]) == "분당구")
        moved_total = sw_moved + bd_moved
        st.caption(
            f"권역 요약: 수정구(5) **{tot_5}개** · 중원구(6) **{tot_6}개** · 분당구(7) **{tot_7}개**"
            + (f" (수동 이동 {moved_total}건 반영)" if moved_total else "")
        )
        for idx, s in enumerate(matched_stops, start=1):
            with st.container(border=True):
                c_info, c_del = st.columns([4.2, 1.0])
                meta = st.session_state["stop_meta"].get(s["mobile"], {})
                detail = format_meta_line(s, meta, include_district=True, overrides=overrides)
                c_info.markdown(
                    f"**{idx}. [{s['mobile']}] {s['name']}**  \n<small>{detail}</small>",
                    unsafe_allow_html=True,
                )
                if c_del.button("제거", key=f"remove_all_{s['mobile']}", use_container_width=True):
                    remove_stop_action(s["mobile"], s["name"])
    else:
        top_c1, top_c2 = st.columns([3.4, 1.4])
        if top_c1.button("📋 전체 통합 목록으로 돌아가기", use_container_width=True):
            st.session_state["split_mode"] = False
            st.session_state["selected_team"] = None
            st.rerun()
        if top_c2.button(
            "↩ 팀 배정 초기화",
            use_container_width=True,
            disabled=(len(overrides) == 0),
            help="수동으로 넘긴 정류장을 원래 권역 번호(5·6 / 7) 기준으로 되돌립니다.",
        ):
            st.session_state["team_overrides"] = {}
            st.session_state["route_results"].pop("sw", None)
            st.session_state["route_results"].pop("bd", None)
            clear_team_done_state("sw")
            clear_team_done_state("bd")
            st.session_state["feedback"] = ("warning", "수동 이동한 정류장을 모두 원래 권역 팀으로 되돌렸습니다.")
            st.rerun()

        col_sw, col_bd = st.columns(2)
        cur_sel = st.session_state["selected_team"]

        # 왼쪽: 수정·중원팀
        with col_sw:
            with st.container(border=True):
                is_sw = cur_sel == "sw"
                badge = " · ✅ 선택됨" if is_sw else ""
                st.markdown(f"#### 수정·중원팀 ({len(sw_stops)}개){badge}")
                sw_cap = f"수정구(5): {sw_5}개 · 중원구(6): {sw_6}개"
                if sw_moved:
                    sw_cap += f" · 수동 이동: {sw_moved}개"
                st.caption(sw_cap)
                if st.button(
                    "✔ 수정·중원팀 선택됨" if is_sw else "이 팀으로 경로 짜기",
                    key="pick_team_sw",
                    type="primary" if is_sw else "secondary",
                    use_container_width=True,
                    disabled=(len(sw_stops) == 0),
                ):
                    st.session_state["selected_team"] = "sw"
                    st.rerun()

                if not sw_stops:
                    st.caption("배정된 정류장이 없습니다.")
                else:
                    for idx, s in enumerate(sw_stops, start=1):
                        with st.container(border=True):
                            meta = st.session_state["stop_meta"].get(s["mobile"], {})
                            detail = format_meta_line(s, meta, include_district=True, overrides=overrides)
                            st.markdown(
                                f"**{idx}. [{s['mobile']}] {s['name']}**  \n<small>{detail}</small>",
                                unsafe_allow_html=True,
                            )
                            b_move, b_del = st.columns([2.2, 1.0])
                            if b_move.button("→ 분당팀으로", key=f"move_to_bd_{s['mobile']}", use_container_width=True):
                                move_stop_team_action(s["mobile"], s["name"], "bd")
                            if b_del.button("제거", key=f"remove_sw_{s['mobile']}", use_container_width=True):
                                remove_stop_action(s["mobile"], s["name"])

        # 오른쪽: 분당팀
        with col_bd:
            with st.container(border=True):
                is_bd = cur_sel == "bd"
                badge = " · ✅ 선택됨" if is_bd else ""
                st.markdown(f"#### 분당팀 ({len(bd_stops)}개){badge}")
                bd_cap = f"분당구(7): {len(bd_stops) - bd_moved}개"
                if bd_moved:
                    bd_cap += f" · 수동 이동: {bd_moved}개"
                st.caption(bd_cap)
                if st.button(
                    "✔ 분당팀 선택됨" if is_bd else "이 팀으로 경로 짜기",
                    key="pick_team_bd",
                    type="primary" if is_bd else "secondary",
                    use_container_width=True,
                    disabled=(len(bd_stops) == 0),
                ):
                    st.session_state["selected_team"] = "bd"
                    st.rerun()

                if not bd_stops:
                    st.caption("배정된 정류장이 없습니다.")
                else:
                    for idx, s in enumerate(bd_stops, start=1):
                        with st.container(border=True):
                            meta = st.session_state["stop_meta"].get(s["mobile"], {})
                            detail = format_meta_line(s, meta, include_district=True, overrides=overrides)
                            st.markdown(
                                f"**{idx}. [{s['mobile']}] {s['name']}**  \n<small>{detail}</small>",
                                unsafe_allow_html=True,
                            )
                            b_move, b_del = st.columns([2.2, 1.0])
                            if b_move.button("← 수정·중원팀으로", key=f"move_to_sw_{s['mobile']}", use_container_width=True):
                                move_stop_team_action(s["mobile"], s["name"], "sw")
                            if b_del.button("제거", key=f"remove_bd_{s['mobile']}", use_container_width=True):
                                remove_stop_action(s["mobile"], s["name"])

        if other_stops:
            st.warning(
                "5·6·7로 시작하지 않는 기타 번호가 있습니다: "
                + ", ".join([f"{s['mobile']}({s['name']})" for s in other_stops])
            )

        if cur_sel == "sw":
            active_team_key = "sw"
            target_stops = sw_stops
        elif cur_sel == "bd":
            active_team_key = "bd"
            target_stops = bd_stops
        else:
            active_team_key = None
            target_stops = []

# --- 5. 최적화 실행 (최초 출발지 기준 전체 계산) ---
if st.session_state["split_mode"] and matched_stops:
    if active_team_key is None:
        st.info("위에서 **수정·중원팀** 또는 **분당팀** 중 하나를 선택해 주세요.")
        calc_clicked = False
    else:
        t_name = TEAM_INFO[active_team_key]["name"]
        calc_label = f"🚀 {t_name} 최적 이동 경로 계산하기 ({len(target_stops)}곳)"
        calc_clicked = st.button(calc_label, type="primary", use_container_width=True)
else:
    calc_label = (
        f"🚀 전체 최적 이동 경로 계산하기 ({len(target_stops)}곳)"
        if matched_stops
        else "🚀 최적 이동 경로 계산하기"
    )
    calc_clicked = st.button(calc_label, type="primary", use_container_width=True)

if calc_clicked:
    if not app_key:
        st.error("TMAP App Key가 비어 있습니다. 코드 상단 HARDCODED_TMAP_KEY 또는 사이드바 설정을 확인해 주세요.")
    elif len(target_stops) == 1:
        only = target_stops[0]
        st.warning(f"정류장이 1곳([{only['mobile']}] {only['name']})뿐이라 순서 최적화 없이 바로 길안내를 열어 주세요.")
        st.markdown(render_single_stop_links(only), unsafe_allow_html=True)
    elif len(target_stops) < 2:
        st.error("최소 2개 이상의 정류장을 등록해 주세요.")
    elif len(target_stops) > MAX_ROUTE_STOPS:
        if not st.session_state["split_mode"] and (sw_stops and bd_stops):
            st.error(
                f"한 번에 최대 {MAX_ROUTE_STOPS}개까지 최적화할 수 있습니다. "
                f"위의 **'🔀 권역별 2개 팀으로 나누기'** 버튼을 눌러 팀별로 나눠 계산해 주세요."
            )
        else:
            st.error(f"한 번에 최대 {MAX_ROUTE_STOPS}개까지 최적화할 수 있습니다. (현재 {len(target_stops)}개)")
    else:
        base_start_pt = {"name": start_name, "lat": start_lat, "lon": start_lon}
        ok = run_and_store_route(
            app_key=app_key,
            active_key_source=active_key_source,
            team_key=active_team_key,
            base_start_pt=base_start_pt,
            start_pt=base_start_pt,
            stops_to_visit=target_stops,
            end_mode=end_mode,
            custom_end_lat=custom_end_lat,
            custom_end_lon=custom_end_lon,
            completed_stops=[],
            is_resort=False,
        )
        if ok:
            st.rerun()

# --- 6. 결과 표시 (선택된 팀 또는 전체 결과) ---
res = st.session_state["route_results"].get(active_team_key) if active_team_key else None
if res:
    rk = res["team_key"]
    r_gen = res.get("gen", 0)
    done_set = st.session_state["done_codes"].setdefault(rk, set())
    ordered_mobiles = [s["mobile"] for s in res["stops"]]
    completed_stops = res.get("completed_stops", [])

    st.divider()
    header_suffix = " (남은 지점 재정렬)" if res.get("is_resort") else ""
    st.subheader(f"📍 최적 방문 순서 — {res['team_name']}{header_suffix}")
    st.caption(
        f"출발지: **{res['start_pt']['name']}**"
        + (f" · 이전 완료 제외: **{len(completed_stops)}곳**" if completed_stops else "")
    )

    c1, c2, c3 = st.columns(3)
    c1.metric("남은 방문 지점", f"{len(res['stops'])}곳")
    if res.get("total_distance") is None or res.get("total_time") is None:
        c2.metric("총 이동거리", "1곳 직행")
        c3.metric("예상 소요시간", "길안내 확인")
    else:
        total_km = safe_float(res.get("total_distance"), 0.0) / 1000
        total_min = round(safe_float(res.get("total_time"), 0.0) / 60)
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

    # 방금 끝낸 정류장 기준 남은 지점 재정렬 패널
    select_key = f"resort_anchor_{rk}_{r_gen}"
    if ordered_mobiles:
        if select_key not in st.session_state or st.session_state[select_key] not in ordered_mobiles:
            last_done = st.session_state["last_done_code"].get(rk)
            if last_done in ordered_mobiles:
                st.session_state[select_key] = last_done
            else:
                checked_in_order = [c for c in ordered_mobiles if c in done_set]
                st.session_state[select_key] = checked_in_order[-1] if checked_in_order else ordered_mobiles[0]

        label_lookup = {
            s["mobile"]: f"{idx}. [{s['mobile']}] {s['name']}"
            for idx, s in enumerate(res["stops"], start=1)
        }

        with st.container(border=True):
            st.markdown("##### 🔄 방금 끝낸 정류장 기준 남은 지점 재정렬")
            r_col1, r_col2 = st.columns([3.0, 1.8])
            anchor_code = r_col1.selectbox(
                "방금 끝낸 정류장 (새 출발지)",
                options=ordered_mobiles,
                format_func=lambda c: label_lookup.get(c, c),
                key=select_key,
                label_visibility="collapsed",
            )
            anchor_stop, newly_excluded, remaining_stops = compute_resort_plan(
                res["stops"], done_set, anchor_code
            )
            resort_clicked = r_col2.button(
                f"여기서 재정렬 ({len(remaining_stops)}곳)",
                key=f"resort_btn_{rk}_{r_gen}",
                type="secondary",
                use_container_width=True,
                disabled=(len(remaining_stops) == 0),
            )
            if remaining_stops:
                st.caption(
                    f"새 출발지: **[{anchor_stop['mobile']}] {anchor_stop['name']}** · "
                    f"제외(완료): **{len(newly_excluded)}곳** · 남음: **{len(remaining_stops)}곳** "
                    "(체크한 곳은 함께 완료 처리됩니다)"
                )
            else:
                st.caption("모든 정류장을 완료했습니다. 더 재정렬할 남은 지점이 없습니다.")

            if resort_clicked:
                if not app_key and len(remaining_stops) >= 2:
                    st.error("TMAP App Key가 비어 있습니다. 코드 상단 HARDCODED_TMAP_KEY 또는 사이드바 설정을 확인해 주세요.")
                else:
                    merged_completed = list(completed_stops)
                    seen_comp = {s["mobile"] for s in merged_completed}
                    for ex in newly_excluded:
                        if ex["mobile"] not in seen_comp:
                            merged_completed.append(ex)
                            seen_comp.add(ex["mobile"])

                    new_start_pt = {
                        "name": f"[{anchor_stop['mobile']}] {anchor_stop['name']}(재출발)",
                        "lat": anchor_stop["lat"],
                        "lon": anchor_stop["lon"],
                    }
                    base_pt = res.get("base_start_pt") or {"name": start_name, "lat": start_lat, "lon": start_lon}
                    ok = run_and_store_route(
                        app_key=app_key,
                        active_key_source=active_key_source,
                        team_key=rk,
                        base_start_pt=base_pt,
                        start_pt=new_start_pt,
                        stops_to_visit=remaining_stops,
                        end_mode=end_mode,
                        custom_end_lat=custom_end_lat,
                        custom_end_lon=custom_end_lon,
                        completed_stops=merged_completed,
                        is_resort=True,
                    )
                    if ok:
                        st.rerun()

    # 개별 정류장 순서 리스트 (완료 체크박스)
    for idx, s in enumerate(res["stops"], start=1):
        with st.container(border=True):
            col_chk, col_info, col_btn = st.columns([0.5, 3.0, 2.5])
            chk_key = f"done_chk_{rk}_{r_gen}_{s['mobile']}"
            is_done = s["mobile"] in done_set
            col_chk.checkbox(
                f"{s['mobile']} 완료",
                value=is_done,
                key=chk_key,
                label_visibility="collapsed",
                on_change=on_toggle_done,
                args=(rk, s["mobile"], chk_key, select_key, ordered_mobiles),
            )
            title = f"**{idx}. [{s['mobile']}] {s['name']}**"
            if is_done:
                title = f"~~{idx}. [{s['mobile']}] {s['name']}~~"
            meta = st.session_state["stop_meta"].get(s["mobile"], {})
            detail = format_meta_line(s, meta, include_district=True, overrides=overrides)
            col_info.markdown(f"{title}  \n<small>{detail}</small>", unsafe_allow_html=True)
            col_btn.markdown(render_single_stop_links(s), unsafe_allow_html=True)

    # 재정렬로 완료 처리된 정류장 접힘 영역
    if completed_stops:
        with st.expander(f"✅ 완료되어 제외된 정류장 ({len(completed_stops)}곳)"):
            for idx, s in enumerate(completed_stops, start=1):
                st.caption(f"{idx}. ~~[{s['mobile']}] {s['name']}~~ ({get_district(s['mobile'])})")
