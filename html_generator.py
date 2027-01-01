import base64
import contextlib
import hashlib
import json
import math
import os
import re
import unicodedata
from datetime import datetime, timedelta
from html import escape, unescape
from itertools import groupby
from pathlib import Path
from urllib.parse import urlsplit

from calendar_builder import calendar_tournament_details, format_week_label
from config import (
    CALENDAR_TERRITORY_COUNTRIES,
    CITY_CASE_FIXES,
    CONTINENT_KEYS,
    CONTINENT_LABELS,
    COUNTRY_TO_CONTINENT,
    GRAND_SLAM_START_DATE_OVERRIDES,
    MOBILE_CONTINENT_LABELS,
    NAME_LOOKUP,
    PLAYER_IDENTITIES,
    PLAYER_MAPPING,
    TOURNAMENT_NAME_OVERRIDES,
    load_player_mapping,
    player_name_only,
    resolve_player_display_name,
    resolve_player_presentation_name,
)
from entry_withdrawals import WITHDRAWALS_FILENAME, load_withdrawals, public_withdrawals
from itf_wtn import ITF_WTN_CACHE_FILENAME, saved_itf_singles_wtn, saved_wta_singles_wtn
from milestones import build_milestones_data
from pipeline_errors import DataValidationError
from planner import build_planner_data, planner_slam_deadlines
from ranking_publication import accepted_ranking_dates, load_ranking_status
from run_state import report_run_issue
from runtime_logging import get_logger
from runtime_paths import DATA_DIR as RUNTIME_DATA_DIR
from runtime_paths import SITE_ROOT as RUNTIME_SITE_ROOT
from time_utils import madrid_today, new_york_now
from utils import (
    COMPACT_TOURNAMENT_NAME_REPLACEMENTS,
    compact_tournament_name,
    compress_history_data,
    display_tournament_name,
    dumps_history_data,
    dumps_readable,
    dumps_wta_rankings_bundle,
    expand_points_distribution,
    expand_tournament_draw_sizes,
    expand_wta_calendar_cache,
    fix_encoding_keep_accents,
    format_player_name,
    get_calendar_column,
    get_surface_class,
    get_tournament_sort_order,
    load_tournament_lists,
    normalize_player_name,
    write_text_if_changed,
)
from wta import _load_wta_csv

logger = get_logger("html-generator")

_FRONTEND_SOURCE_ROOT = Path(__file__).resolve().parent / "web"
_FRONTEND_TOKEN_RE = re.compile(r"@@WTARG_([A-Z0-9_]+)@@")
_FRONTEND_ASSETS = {
    "css/app.css": "assets/app.css",
    "css/notices.css": "assets/notices.css",
    "css/order-of-play.css": "assets/order-of-play.css",
    "js/app.js": "assets/js/app.js",
    "js/player-links.js": "assets/js/player-links.js",
    "js/order-of-play.js": "assets/js/order-of-play.js",
    "order-of-play.json": "assets/order-of-play.json",
    "js/data-loader.js": "assets/js/data-loader.js",
    "js/refresh.js": "assets/js/refresh.js",
    "js/router.js": "assets/js/router.js",
    "js/tabs/draws.js": "assets/js/tabs/draws.js",
    "js/tabs/schedule.js": "assets/js/tabs/schedule.js",
    "js/tabs/calendar.js": "assets/js/tabs/calendar.js",
    "js/tabs/milestones.js": "assets/js/tabs/milestones.js",
    "js/tabs/player.js": "assets/js/tabs/player.js",
    "js/tabs/roadtogs.js": "assets/js/tabs/roadtogs.js",
    "js/tabs/ranking-projections.js": "assets/js/tabs/ranking-projections.js",
    "js/tabs/planner.js": "assets/js/tabs/planner.js",
    "js/tabs/planner-points.js": "assets/js/tabs/planner-points.js",
    "css/planner.css": "assets/planner.css",
    "css/player.css": "assets/player.css",
}
_CSP_PLACEHOLDER = "__WTARG_CSP_META__"
_CSP_META_RE = re.compile(
    r'\s*<meta\s+http-equiv=["\']Content-Security-Policy["\']\s+content=(?:"[^"]*"|\'[^\']*\')\s*/?>',
    re.IGNORECASE,
)
_CALENDAR_PRESENTATION = {
    "continents": COUNTRY_TO_CONTINENT,
    "names": TOURNAMENT_NAME_OVERRIDES,
    "cities": CITY_CASE_FIXES,
    "compactNames": COMPACT_TOURNAMENT_NAME_REPLACEMENTS,
    "territories": CALENDAR_TERRITORY_COUNTRIES,
}


def frontend_application_version():
    """Identify the code/template contract independently of changing tennis data."""
    paths = sorted(path for path in _FRONTEND_SOURCE_ROOT.rglob("*") if path.is_file())
    paths.extend(
        Path(__file__).parent / "assets" / name
        for name in ("app-shell.js", "translations.js", "language.js")
    )
    paths.append(Path(__file__))
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.relative_to(Path(__file__).parent).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    digest.update(json.dumps(_CALENDAR_PRESENTATION).encode("utf-8"))
    return digest.hexdigest()


def _bundle_integrities(data_dir):
    paths = [Path(data_dir) / name for name in ("history_data_bundle.js", "player_aliases_wta_itf_bundle.js")]
    paths.extend(sorted(Path(data_dir).glob("wta_rankings_*_bundle.js")))
    return {"data/" + path.name: "sha256-" + base64.b64encode(hashlib.sha256(path.read_bytes()).digest()).decode("ascii")
            for path in paths if path.is_file()}


def _version_frontend_urls(html, site_root, application_version, baseline_version):
    """Pin code/cache versions and let SRI reject data from a different static deployment."""
    tag_pattern = re.compile(r'<(?:script|link)\b[^>]*>', re.IGNORECASE)
    url_pattern = re.compile(r'\b(src|data-src|href)="((?:assets|data)/[^"?#]+\.(?:js|css))(?:\?[^"#]*)?"')

    def version_tag(match):
        tag = match.group(0)
        url = url_pattern.search(tag)
        if not url:
            return tag
        attribute, filename = url.group(1, 2)
        data = filename == "assets/js/generated-data.js" or filename.startswith("data/")
        version = baseline_version if data else application_version
        tag = tag[:url.start()] + f'{attribute}="{filename}?v={version}"' + tag[url.end():]
        path = Path(site_root) / filename
        if not path.is_file():
            path = Path(__file__).parent / filename
        if path.is_file():
            integrity = "sha256-" + base64.b64encode(hashlib.sha256(path.read_bytes()).digest()).decode("ascii")
            name = "data-integrity" if attribute == "data-src" else "integrity"
            ending = "/>" if tag.endswith("/>") else ">"
            tag = tag[:-len(ending)] + f' {name}="{integrity}" crossorigin="anonymous"' + ending
        return tag

    return tag_pattern.sub(version_tag, html)


def _saved_player_details(data_dir):
    """Only publish the personal fields from saved singles profiles."""
    path = Path(data_dir) / "itf_player_details.json"
    if not path.is_file():
        return {}
    profiles = json.loads(path.read_text(encoding="utf-8-sig"))
    return {
        str(row["playerId"]): {
            "year": row.get("birthYear"),
            "playHand": row.get("playHand"),
            "backHandStyle": row.get("backHandStyle"),
        }
        for row in profiles
        if isinstance(row, dict) and re.fullmatch(r"800\d{1,12}", str(row.get("playerId", "")))
        and row.get("fetchStatus") != "unavailable"
    }


def _itf_tournament_links(data_dir):
    source = Path(data_dir) / "itf_calendar_cache.json"
    if not source.is_file():
        return {}
    calendar = json.loads(source.read_text(encoding="utf-8-sig"))
    return {
        event["tournamentKey"].lower(): event["tournamentLink"]
        for event in calendar.get("items", [])
        if isinstance(event, dict)
        and isinstance(event.get("tournamentKey"), str)
        and isinstance(event.get("tournamentLink"), str)
    }


def _read_api_base():
    value = os.environ.get("WTARG_READ_API", "").strip().rstrip("/")
    if not value:
        return "/" if os.environ.get("WTARG_READ_API", "").strip() == "/" else ""
    if any(character.isspace() or ord(character) < 32 or character in "<>\"'\\" for character in value):
        raise ValueError("WTARG_READ_API must contain a valid origin without markup or whitespace.")
    parsed = urlsplit(value)
    _ = parsed.port  # Validate an explicitly configured port before writing the CSP.
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if (parsed.scheme != "https" and not (parsed.scheme == "http" and local)) or (
        not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path
    ):
        raise ValueError("WTARG_READ_API must be '/' or an HTTPS origin (HTTP loopback is allowed for preview).")
    return value


def _week_label_sort_key(label, reference_date=None):
    """Return a chronological key for labels such as ``Week of August 17``."""
    if not label:
        return datetime.max
    match = re.search(
        r"Week of\s+([A-Za-z]+)\s+(\d{1,2})(?:,?\s+(\d{4}))?",
        str(label),
        re.IGNORECASE,
    )
    if not match:
        return datetime.max
    month = match.group(1)
    day = int(match.group(2))
    year = int(match.group(3)) if match.group(3) else (reference_date or madrid_today()).year
    years = (year - 1, year, year + 1) if reference_date and not match.group(3) else (year,)
    for month_format in ("%B", "%b"):
        dates = []
        for candidate in years:
            with contextlib.suppress(ValueError):
                dates.append(datetime.strptime(f"{month} {day} {candidate}", f"{month_format} %d %Y"))
        if dates:
            return min(dates, key=lambda dt: abs(dt.date() - reference_date)) if reference_date else dates[0]
    return datetime.max


def _entry_menu_week_date(week, tournaments):
    for tournament in tournaments.values():
        with contextlib.suppress(ValueError):
            start = datetime.strptime(str(tournament.get("startDate", ""))[:10], "%Y-%m-%d").date()
            return _week_label_sort_key(week, start)
    return _week_label_sort_key(week)


def _draw_wtn_name_key(name):
    value = str(name or "").strip()
    if "," in value:
        last_name, first_name = value.split(",", 1)
        value = f"{first_name} {last_name}"
    return normalize_player_name(resolve_player_display_name("wta", name=value))


def _draw_wtn_lookups(tournament_store):
    local = {}
    global_values = {}
    for tournament_key, players in (tournament_store or {}).items():
        tournament_values = local.setdefault(tournament_key, {})
        for player in players or []:
            wtn = str(player.get("wtn") or "").strip()
            name_key = _draw_wtn_name_key(player.get("name"))
            if not name_key or wtn in {"", "-"}:
                continue
            tournament_values[name_key] = wtn
            global_values.setdefault(name_key, set()).add(wtn)
    global_unique = {
        name: next(iter(values))
        for name, values in global_values.items()
        if len(values) == 1
    }
    return local, global_unique


def _draw_info_with_wtn(tournament_key, draw_type, draw_info, local_wtn, global_wtn):
    if draw_type not in {"MDS", "QS"} or not isinstance(draw_info, dict):
        return draw_info
    tournament_wtn = local_wtn.get(tournament_key, {})
    players = []
    for player in draw_info.get("players") or []:
        name_key = _draw_wtn_name_key(player.get("name"))
        wtn = tournament_wtn.get(name_key) or global_wtn.get(name_key)
        players.append({**player, "wtn": wtn} if wtn else player)
    return {**draw_info, "players": players}


def _schedule_tournament_base_name(entry):
    """Strip Schedule position labels before looking up tournament metadata."""
    plain = unescape(re.sub(r"<[^>]+>", "", entry or "")).strip()
    return re.sub(
        r"\s*\((?:Q|ALT(?:\s+[^)]+)?)\)\s*$",
        "",
        plain,
        flags=re.IGNORECASE,
    ).strip()


def _schedule_position_suffix(entry):
    """Show qualifying and alternate status without exposing alternate order."""
    plain = unescape(re.sub(r"<[^>]+>", "", entry or "")).strip()
    match = re.search(r"\s*\((Q|ALT(?:\s+[^)]+)?)\)\s*$", plain, flags=re.IGNORECASE)
    if not match:
        return ""
    return " (Q)" if match.group(1).upper() == "Q" else " (A)"


_INLINE_SCRIPT_RE = re.compile(
    r"<script\b(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"<[^<>]+>", re.DOTALL)
_EVENT_HANDLER_ATTR_RE = re.compile(
    r"\s(on[a-z][\w:-]*)\s*=\s*(?P<quote>['\"])(?P<value>.*?)(?P=quote)",
    re.IGNORECASE | re.DOTALL,
)


def _csp_hash(value):
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    digest = hashlib.sha256(value.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


def _script_safe_json(payload, **options):
    """Serialize data for an inline script without allowing a closing tag."""

    serialized = json.dumps(payload, **options)
    return (
        serialized.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _roll_forward_passed_gs_cutoffs(gs_data, today):
    """Advance a Slam only after its qualifying cutoff date has passed."""

    today_str = today.isoformat()
    for gs in gs_data:
        q_cutoff = gs.get("qCutoff")
        if q_cutoff in ("N/A", "") or q_cutoff >= today_str:
            continue
        gs["qCutoff"] = (datetime.strptime(q_cutoff, "%Y-%m-%d") + timedelta(weeks=52)).strftime("%Y-%m-%d")
        gs["mdCutoff"] = (datetime.strptime(gs["mdCutoff"], "%Y-%m-%d") + timedelta(weeks=52)).strftime("%Y-%m-%d")
        if isinstance(gs.get("year"), int):
            gs["year"] += 1


def _apply_gs_start_date_overrides(gs_data):
    """Use published future Slam dates when calendar projection is stale."""

    for gs in gs_data:
        start_date = GRAND_SLAM_START_DATE_OVERRIDES.get((gs.get("name"), gs.get("year")))
        if not start_date:
            continue
        gs_dt = datetime.strptime(start_date, "%Y-%m-%d")
        gs["mdCutoff"] = (gs_dt - timedelta(weeks=6)).strftime("%Y-%m-%d")
        gs["qCutoff"] = (gs_dt - timedelta(weeks=4)).strftime("%Y-%m-%d")


def _apply_special_gs_cutoff_overrides(gs_name, gs_year, q_cutoff, md_cutoff):
    """Keep the Australian Open fixed at the Nov 16 entry cutoff."""

    if gs_name == "Australian Open" and isinstance(gs_year, int):
        fixed_cutoff = datetime(gs_year - 1, 11, 16).strftime("%Y-%m-%d")
        return fixed_cutoff, fixed_cutoff
    return q_cutoff, md_cutoff


def _calendar_week_label_for_date(date_value):
    """Return the visible calendar week label for a cutoff date."""
    if date_value in (None, "", "N/A"):
        return ""
    dt = datetime.strptime(str(date_value)[:10], "%Y-%m-%d")
    week_start = dt - timedelta(days=dt.weekday())
    return format_week_label(week_start)


def _register_cutoff_box(boxes, date_value, sort_key, label):
    """Store a cutoff box under date, Monday, and visible week-label keys."""
    if date_value in (None, "", "N/A"):
        return

    iso_key = str(date_value)[:10]
    cutoff_dt = datetime.strptime(iso_key, "%Y-%m-%d")
    monday_key = (cutoff_dt - timedelta(days=cutoff_dt.weekday())).strftime("%Y-%m-%d")
    label_key = _calendar_week_label_for_date(iso_key)
    for key in {iso_key, monday_key, label_key}:
        if key:
            boxes.setdefault(key, []).append((sort_key, label))


def _build_gs_cutoff_boxes(gs_data, frozen_mondays):
    """Summarize calendar cutoff labels for each GS by last valid points week."""

    boxes = {}
    for gi, gs in enumerate(gs_data):
        if gs.get("mdCutoff") in ("N/A", "") and gs.get("name") != "Australian Open":
            continue

        gs_label = {"Australian Open": "AO", "Roland Garros": "RG", "Wimbledon": "WMB", "US Open": "USO"}.get(
            gs.get("name"), gs.get("name")
        )

        if gs.get("name") == "Australian Open":
            default_year = gs.get("year") or madrid_today().year
            ao_dt = datetime.strptime(f"{default_year - 1}-11-09", "%Y-%m-%d")
            _register_cutoff_box(boxes, (ao_dt - timedelta(weeks=1)).strftime("%Y-%m-%d"), gi * 3, "Last week for AO in W15/35")
            _register_cutoff_box(boxes, ao_dt.strftime("%Y-%m-%d"), gi * 3, "Last week for AO in W50+")
            continue

        start_dt = datetime.strptime(gs["mdCutoff"], "%Y-%m-%d") + timedelta(weeks=6)
        for di, (draw_type, wks) in enumerate([("MD", 6), ("Q", 4)]):
            cutoff_dt = start_dt - timedelta(weeks=wks)
            cutoff_str = cutoff_dt.strftime("%Y-%m-%d")
            last_dt = (
                (cutoff_dt - timedelta(weeks=2))
                if cutoff_str in frozen_mondays
                else (cutoff_dt - timedelta(weeks=1))
            )
            _register_cutoff_box(
                boxes,
                last_dt.strftime("%Y-%m-%d"),
                gi * 3 + di * 2,
                f"Last week for {gs_label} {draw_type}{' in W50+' if draw_type == 'Q' else ''}",
            )
            if draw_type == "Q":
                w1535_dt = last_dt - timedelta(weeks=1)
                _register_cutoff_box(
                    boxes,
                    w1535_dt.strftime("%Y-%m-%d"),
                    gi * 3 + di * 2 + 1,
                    f"Last week for {gs_label} Q in W15/W35",
                )
    return boxes


def _html_for_csp_hashing(html_text):
    html_text = _CSP_META_RE.sub("", html_text)
    return html_text.replace(_CSP_PLACEHOLDER, "")


def _script_hash_sources(html_text):
    html_text = _html_for_csp_hashing(html_text)
    hashes = set()
    for match in _INLINE_SCRIPT_RE.finditer(html_text):
        script_text = match.group(1)
        if script_text.strip():
            hashes.add(_csp_hash(script_text))

    for tag in _HTML_TAG_RE.finditer(html_text):
        for attr in _EVENT_HANDLER_ATTR_RE.finditer(tag.group(0)):
            handler_text = unescape(attr.group("value")).strip()
            if handler_text:
                hashes.add(_csp_hash(handler_text))

    return sorted(hashes)


def _content_security_policy_meta(trusted_html):
    script_sources = " ".join(_script_hash_sources(trusted_html))
    script_src = "'self' 'unsafe-hashes'"
    if script_sources:
        script_src = f"{script_src} {script_sources}"
    read_api = _read_api_base()
    api_origin = f" {read_api}" if read_api and read_api != "/" else ""
    policy = (
        "default-src 'self'; "
        f"script-src {script_src}; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https://purecatamphetamine.github.io; "
        "font-src 'self' data:; "
        "connect-src 'self' https://script.google.com https://script.googleusercontent.com "
        f"https://api.country.is{api_origin}; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "manifest-src 'self';"
    )
    return f'<meta http-equiv="Content-Security-Policy" content="{escape(policy, quote=True)}">'


def _apply_content_security_policy(html_text, *, trusted_html):
    """Allow inline code from developer-owned source, never rendered data."""
    html_text = _CSP_META_RE.sub("", html_text)
    if _CSP_PLACEHOLDER not in html_text:
        return html_text
    return html_text.replace(
        _CSP_PLACEHOLDER,
        _content_security_policy_meta(trusted_html),
        1,
    )


def _frontend_source_path(relative_path):
    source_path = (_FRONTEND_SOURCE_ROOT / relative_path).resolve()
    try:
        source_path.relative_to(_FRONTEND_SOURCE_ROOT.resolve())
    except ValueError as exc:
        raise DataValidationError(
            component="html-generator",
            operation="resolve frontend source",
            message="frontend source path escapes the web directory",
            context={"path": str(relative_path)},
        ) from exc
    return source_path


def _read_frontend_source(relative_path):
    source_path = _frontend_source_path(relative_path)
    try:
        return source_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise DataValidationError(
            component="html-generator",
            operation="read frontend source",
            message="required frontend source is unavailable",
            context={"path": str(source_path)},
        ) from exc


def _render_frontend_source(relative_path, context, *, source):
    required = set(_FRONTEND_TOKEN_RE.findall(source))
    missing = sorted(required.difference(context))
    if missing:
        raise DataValidationError(
            component="html-generator",
            operation="render frontend template",
            message="frontend template context is incomplete",
            context={"path": relative_path, "missing": missing},
        )
    return _FRONTEND_TOKEN_RE.sub(
        lambda match: str(context[match.group(1)]),
        source,
    )


def _write_frontend_assets(site_root, frontend_data):
    site_root = Path(site_root)
    for source_name, output_name in _FRONTEND_ASSETS.items():
        destination = site_root / output_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        write_text_if_changed(
            str(destination),
            _read_frontend_source(source_name),
            encoding="utf-8",
        )

    data_destination = site_root / "assets/js/generated-data.js"
    data_destination.parent.mkdir(parents=True, exist_ok=True)
    serialized = _script_safe_json(
        frontend_data,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    write_text_if_changed(
        str(data_destination),
        f"window.__WTARG_GENERATED_DATA__ = {serialized};\n",
        encoding="utf-8",
    )


def _wtn_tstrength_rows(archive, metadata=None):
    metadata = metadata or {}
    region_names = {
        "south_america": "South America", "north_central_america": "North America",
        "europe": "Europe", "africa": "Africa", "asia": "Asia", "oceania": "Oceania",
    }
    rows = []
    for key, entry in archive.items():
        gm = entry.get("wtn_gm")
        if not isinstance(gm, (int, float)) or not math.isfinite(gm) or gm <= 0:
            continue
        wta_match = re.search(r"/tournaments/(\d+)/[^/]+/(\d{4})/", key)
        lookup_key = f"wta:{wta_match[1]}:{wta_match[2]}" if wta_match else f"itf:{key.lower()}"
        details = metadata.get(lookup_key, {})
        country = details.get("country") or (key.split("-")[2].upper() if key.startswith("w-itf-") else "")
        region = details.get("region") or region_names.get(COUNTRY_TO_CONTINENT.get(country.upper(), ""), "")
        rows.append({
            "key": key,
            "name": display_tournament_name(entry.get("name", key)),
            "level": entry.get("level", ""),
            "startDate": str(entry.get("startDate", ""))[:10],
            "year": str(entry.get("startDate", ""))[:4],
            "draw": "Q" if entry.get("draw") == "QS" else "MD",
            "gm": gm,
            "surface": details.get("surface", ""),
            "region": region,
            "playerCount": entry.get("playerCount", 0),
            "wtnPlayerCount": entry.get("wtnPlayerCount", 0),
            "status": entry.get("status", "pending"),
        })
    return rows


IOC_TO_ISO2 = {
    "AFG": "af",
    "ALB": "al",
    "ALG": "dz",
    "AND": "ad",
    "ANG": "ao",
    "ARG": "ar",
    "ARM": "am",
    "ASA": "as",
    "AUS": "au",
    "AUT": "at",
    "AZE": "az",
    "BAH": "bs",
    "BAR": "bb",
    "BDI": "bi",
    "BEL": "be",
    "BEN": "bj",
    "BGR": "bg",
    "BIH": "ba",
    "BLR": "by",
    "BOL": "bo",
    "BOT": "bw",
    "BRA": "br",
    "BUL": "bg",
    "CAL": "nc",
    "CAM": "kh",
    "CAN": "ca",
    "CHE": "ch",
    "CHI": "cl",
    "CHL": "cl",
    "CHN": "cn",
    "CIV": "ci",
    "CMR": "cm",
    "COD": "cd",
    "COL": "co",
    "CRC": "cr",
    "CRO": "hr",
    "CUB": "cu",
    "CUW": "cw",
    "CYP": "cy",
    "CZE": "cz",
    "CZS": "cz",
    "DEN": "dk",
    "DEU": "de",
    "DNK": "dk",
    "DOM": "do",
    "DZA": "dz",
    "ECU": "ec",
    "EGY": "eg",
    "ERI": "er",
    "ESA": "sv",
    "ESP": "es",
    "EST": "ee",
    "FIJ": "fj",
    "FIN": "fi",
    "FRA": "fr",
    "FRG": "de",
    "GAB": "ga",
    "GBR": "gb",
    "GEO": "ge",
    "GER": "de",
    "GHA": "gh",
    "GLP": "gp",
    "GRB": "gb",
    "GRE": "gr",
    "GRC": "gr",
    "GUA": "gt",
    "GUF": "gf",
    "HAI": "ht",
    "HKG": "hk",
    "HON": "hn",
    "HRV": "hr",
    "HUN": "hu",
    "IDN": "id",
    "INA": "id",
    "IND": "in",
    "IRI": "ir",
    "IRL": "ie",
    "IRN": "ir",
    "ISR": "il",
    "ITA": "it",
    "JAM": "jm",
    "JOR": "jo",
    "JPN": "jp",
    "KAZ": "kz",
    "KEN": "ke",
    "KGZ": "kg",
    "KHM": "kh",
    "KOR": "kr",
    "KOS": "xk",
    "KSA": "sa",
    "LAO": "la",
    "LAT": "lv",
    "LIE": "li",
    "LTU": "lt",
    "LUX": "lu",
    "LVA": "lv",
    "MAD": "mg",
    "MAR": "ma",
    "MAS": "my",
    "MDA": "md",
    "MEX": "mx",
    "MGL": "mn",
    "MKD": "mk",
    "MLI": "ml",
    "MLT": "mt",
    "MNE": "me",
    "MON": "mc",
    "MRI": "mu",
    "MTQ": "mq",
    "MOZ": "mz",
    "NAM": "na",
    "NCA": "ni",
    "NCD": "nc",
    "NED": "nl",
    "NEP": "np",
    "NET": "nl",
    "NGA": "ng",
    "NGR": "ng",
    "NLD": "nl",
    "NOR": "no",
    "NZL": "nz",
    "OMA": "om",
    "OMN": "om",
    "PAK": "pk",
    "PAN": "pa",
    "PAR": "py",
    "PER": "pe",
    "PHI": "ph",
    "PHL": "ph",
    "PLE": "ps",
    "PNG": "pg",
    "POL": "pl",
    "POR": "pt",
    "PRT": "pt",
    "PRY": "py",
    "PUR": "pr",
    "PYF": "pf",
    "QAT": "qa",
    "ROC": "ru",
    "ROM": "ro",
    "ROU": "ro",
    "RSA": "za",
    "RUS": "ru",
    "SAF": "za",
    "SAM": "ws",
    "SEN": "sn",
    "SGP": "sg",
    "SIN": "sg",
    "SLO": "si",
    "SMR": "sm",
    "SRB": "rs",
    "SRI": "lk",
    "SUI": "ch",
    "SVK": "sk",
    "SVN": "si",
    "SWE": "se",
    "SYR": "sy",
    "TCH": "cz",
    "THA": "th",
    "TKM": "tm",
    "TOG": "tg",
    "TPE": "tw",
    "TRI": "tt",
    "TTO": "tt",
    "TUN": "tn",
    "TUR": "tr",
    "UAE": "ae",
    "UKR": "ua",
    "URU": "uy",
    "USA": "us",
    "UZB": "uz",
    "VEN": "ve",
    "VIE": "vn",
    "XKX": "xk",
    "ZAM": "zm",
    "ZIM": "zw",
}

# Historical tournament hosts and national team opponents can be names or IOC codes.
_COUNTRY_CODES = {
    name.casefold(): code
    for name, code in {
        "Algeria": "ALG",
        "Argentina": "ARG",
        "Armenia": "ARM",
        "Australia": "AUS",
        "Austria": "AUT",
        "Belgium": "BEL",
        "Bolivia": "BOL",
        "Bosnia and Herzegovina": "BIH",
        "Brazil": "BRA",
        "Bulgaria": "BUL",
        "Canada": "CAN",
        "Chile": "CHI",
        "China": "CHN",
        "China, P.R.": "CHN",
        "Colombia": "COL",
        "Croatia": "CRO",
        "Cuba": "CUB",
        "Cyprus": "CYP",
        "Czech Republic": "CZE",
        "Czechia": "CZE",
        "Denmark": "DEN",
        "Dominican Republic": "DOM",
        "Ecuador": "ECU",
        "Egypt": "EGY",
        "El Salvador": "ESA",
        "Estonia": "EST",
        "Finland": "FIN",
        "France": "FRA",
        "Georgia": "GEO",
        "Germany": "GER",
        "Germany F.R.": "FRG",
        "West Germany": "FRG",
        "East Germany": "GER",
        "Great Britain": "GBR",
        "Greece": "GRE",
        "Guadeloupe": "GLP",
        "Guatemala": "GUA",
        "Hong-Kong, China": "HKG",
        "Hungary": "HUN",
        "India": "IND",
        "Indonesia": "INA",
        "Ireland": "IRL",
        "Israel": "ISR",
        "Italy": "ITA",
        "Jamaica": "JAM",
        "Japan": "JPN",
        "Korea": "KOR",
        "Korea, Rep.": "KOR",
        "Latvia": "LAT",
        "Lebanon": "LBN",
        "Liechtenstein": "LIE",
        "Luxembourg": "LUX",
        "Malaysia": "MAS",
        "Madrid": "ESP",
        "Malta": "MLT",
        "Mexico": "MEX",
        "Moldova": "MDA",
        "Montenegro": "MNE",
        "Morocco": "MAR",
        "Moscow": "RUS",
        "Netherlands": "NED",
        "New Zealand": "NZL",
        "Nicaragua": "NCA",
        "Nigeria": "NGR",
        "North Macedonia": "MKD",
        "Norway": "NOR",
        "Paraguay": "PAR",
        "Peru": "PER",
        "Philippines": "PHI",
        "Poland": "POL",
        "Portugal": "POR",
        "Puerto Rico": "PUR",
        "Qatar": "QAT",
        "Romania": "ROU",
        "Russia": "RUS",
        "San Marino": "SMR",
        "Serbia": "SRB",
        "Singapore": "SGP",
        "Slovakia": "SVK",
        "Slovenia": "SLO",
        "South Africa": "RSA",
        "Soviet Union": "URS",
        "Spain": "ESP",
        "Sweden": "SWE",
        "Switzerland": "SUI",
        "Syria": "SYR",
        "Taiwan": "TPE",
        "Thailand": "THA",
        "Tunisia": "TUN",
        "Turkey": "TUR",
        "Turkiye": "TUR",
        "Ukraine": "UKR",
        "United Arab Emirates": "UAE",
        "United States": "USA",
        "Uruguay": "URU",
        "USA": "USA",
        "Uzbekistan": "UZB",
        "Venezuela": "VEN",
        "Vietnam": "VIE",
        "Yugoslavia": "YUG",
    }.items()
}

# Local SVG flags, including Guadeloupe's regional flag instead of the French tricolour.
LOCAL_FLAGS = {"AHO", "YUG", "SCG", "CIS", "URS", "GLP"}

FLAG_STYLE = "display:inline-block;box-sizing:border-box;vertical-align:middle;margin-right:3px;width:18px;height:13px;border:0.5px solid #000;transform:translateY(-1px)"

# Road-to-GS thresholds â€” single source of truth shared between JS logic and the
# user-facing legend text so the displayed numbers can't drift from the calculation.
GS_THRESHOLD_Q = 330
GS_THRESHOLD_MD = 780


def country_flag_html(code, show_code=True):
    if not code or code == "-":
        return escape(str(code or ""))
    code = str(code)
    upper = code.upper()
    if upper == "GRC":
        upper = "GRE"
        code = "GRE"
    safe_code = escape(code, quote=True)
    if upper in LOCAL_FLAGS:
        img = f'<img src="data/flags/{upper.lower()}.svg" alt="{safe_code}" title="{safe_code}" style="{FLAG_STYLE}">'
        return f"{img}{safe_code}" if show_code else img
    iso = IOC_TO_ISO2.get(upper)
    if not iso:
        return safe_code
    img = f'<img src="https://purecatamphetamine.github.io/country-flag-icons/3x2/{iso.upper()}.svg" alt="{safe_code}" title="{safe_code}" style="{FLAG_STYLE}">'
    return f"{img}{safe_code}" if show_code else img


def _render_calendar_changes(change_history):
    sections = []
    for change_group in change_history or []:
        if not isinstance(change_group, dict):
            continue
        date_text = str(change_group.get("date") or "").strip()[:10]
        changes = [change for change in (change_group.get("changes") or []) if isinstance(change, dict)]
        if not date_text or not changes:
            continue

        items = []
        for change in changes:
            summary = str(change.get("summary") or "").strip()
            if summary:
                items.append(f'<li class="calendar-change-item"><span>{escape(summary)}</span></li>')
                continue
            actions = "; ".join(
                f'<span class="calendar-change-action">{escape(display_tournament_name(action))}</span>'
                for action in (change.get("actions") or []) if str(action).strip()
            )
            if not actions:
                continue
            country = str(change.get("country") or "").strip().upper()
            flag = country_flag_html(country, show_code=False) if country else ""
            flag_html = f'<span class="calendar-change-flag">{flag}</span>' if flag else ""
            name = escape(display_tournament_name(change.get("name")))
            start_date = escape(str(change.get("startDate") or "").strip()[:10])
            date_html = f' <span class="calendar-change-start">({start_date})</span>' if start_date else ""
            items.append(
                f'<li class="calendar-change-item">{flag_html}'
                f'<span><strong>{name}</strong>{date_html} '
                f'<span class="calendar-change-arrow">&rarr;</span> {actions}</span></li>'
            )
        if items:
            sections.append(
                '<section class="calendar-change-group">'
                f'<h3 class="calendar-change-date">{escape(date_text)}</h3>'
                f'<ul>{"".join(items)}</ul></section>'
            )

    return "".join(sections) or '<p class="calendar-change-empty">No calendar changes in the last 3 days.</p>'


def _country_code(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    upper = raw.upper()
    if upper in IOC_TO_ISO2 or upper in LOCAL_FLAGS:
        return upper
    if "UNITED STATES" in upper or upper.startswith("USA,"):
        return "USA"
    return _COUNTRY_CODES.get(raw.casefold(), "")


def _player_display_name(raw_name):
    name = fix_encoding_keep_accents(str(raw_name or "")).strip()
    if not name:
        return ""
    mapped = NAME_LOOKUP.get(name.upper(), name)
    return format_player_name(mapped)


def _milestone_active_names(history, tournament_store, draws_data, today):
    names = []

    cutoff = (today - timedelta(weeks=52)).isoformat()
    for match in history:
        match_date = str(match.get("DATE", ""))[:10]
        score = str(match.get("SCORE", "")).strip().upper()
        if not cutoff <= match_date <= today.isoformat() or score in {"", "-", "BYE", "W/O", "WO"}:
            continue
        for side in ("winner", "loser"):
            name = str(match.get(f"_{side}Name", "")).strip()
            if str(match.get(f"_{side}Country", "")).upper() == "ARG" and name and "/" not in name:
                names.append(name)

    for players in (tournament_store or {}).values():
        for player in players or []:
            if isinstance(player, dict) and str(player.get("country", "")).upper() == "ARG":
                name = str(player.get("name", "")).strip()
                if name and "/" not in name:
                    names.append(_player_display_name(resolve_player_display_name("itf", player_id=player.get("player_id"), name=name)))

    for tournament in (draws_data or {}).values():
        end_date = str(tournament.get("endDate", ""))[:10]
        if end_date and end_date < today.isoformat():
            continue
        for draw_type, draw in (tournament.get("draws") or {}).items():
            if draw_type not in {"MDS", "QS"} or not isinstance(draw, dict):
                continue
            for player in draw.get("players") or []:
                if not isinstance(player, dict) or str(player.get("country", "")).upper() != "ARG":
                    continue
                name = str(player.get("name", "")).strip()
                if "," in name:
                    surname, given = name.split(",", 1)
                    name = f"{given.strip()} {surname.strip()}"
                if name and "/" not in name:
                    names.append(_player_display_name(resolve_player_display_name("itf", player_id=player.get("itf_id"), name=name)))
    return names


# The first tie of each stint, including returns during the same season.
# Use the edition and opponent, since the archive can gain older ties.
_BJKC_CAPTAIN_STARTS = {
    "W-FC-1964-WG-M-BEL-ARG-01": "Norma Baylon",
    "W-FC-1971-WG-M-ARG-NZL-01": "Raquel Giscafré",
    "W-FC-1976-WG-M-ARG-NZL-01": "Beatriz Araujo",
    "W-FC-1979-WG-M-ARG-NED-01": "Daniel Madruga",
    "W-FC-1982-WG-M-PER-ARG-01": "Raquel Giscafré",
    "W-FC-1983-WG-M-ARG-FRA-01": "Susana Villaverde",
    "W-FC-1984-WG-M-ARG-AUS-01": "Adriana Korn",
    "W-FC-1988-WG-M-ARG-GRE-01": "Alejandro Cerúndolo",
    "W-FC-1990-WG-M-GER-ARG-01": "Gerardo Wortelboer",
    "W-FC-1992-WG-M-ARG-MEX-01": "Jorge Todero",
    "W-FC-1994-WG-M-CUB-ARG-01": "Enrique Caviglia",
    "W-FC-1995-WG2-M-ARG-INA-01": "Ricardo Rivera",
    "W-FC-1995-WG1-PO-ARG-AUS-01": "Jorge Todero",
    "W-FC-1997-WG2-M-ARG-KOR-01": "Martín Jaite",
    "W-FC-1998-WG2-PO-AUS-ARG-01": "Franco Davin",
    "W-FC-1999-G1-AM-A-M-ARG-MEX-01": "Ricardo Rivera",
    "W-FC-2010-WG2-M-EST-ARG-01": "Modesto Vázquez",
    "W-FC-2010-WG2-PO-ARG-CAN-01": "Ricardo Rivera",
    "W-FC-2011-G1-AM-A-M-ARG-BOL-01": "Bettina Fulco",
    "W-FC-2014-WG2-M-ARG-JPN-01": "María José Gaidano",
    "W-FC-2016-G1-AM-B-M-ARG-ECU-01": "Marcelo Gómez",
    "W-FC-2016-WG2-PO-ARG-UKR-01": "María José Gaidano",
    "W-FC-2017-G1-AM-B-M-ARG-CHI-01": "Marcelo Gómez",
    "W-FC-2019-G1-AM-B-M-ARG-PUR-01": "Mercedes Paz",
    "W-FC-2026-G1-AM-M-A-ARG-PER-01": "Paola Suárez",
}

# All four pool ties have the same date in the match export.
_BJKC_2017_ORDER = (
    "W-FC-2017-G1-AM-B-M-ARG-CHI-01",
    "W-FC-2017-G1-AM-B-M-ARG-COL-01",
    "W-FC-2017-G1-AM-B-M-ARG-MEX-01",
    "W-FC-2017-G1-AM-B-M-ARG-BRA-01",
    "W-FC-2017-G1-AM-PP3-4-PAR-ARG-01",
)

# Walkovers are tie results without any individual matches. The source dates
# for these editions are the closing dates of the tournaments.
_BJKC_WALKOVERS = {
    "W-FC-1975-WG-CR-ARG-ISR-01": ("1975-05-11", "ISR", True),
    "W-FC-1975-WG-CR-ARG-NED-01": ("1975-05-11", "NED", False),
    "W-FC-1984-WG-CR-JPN-ARG-01": ("1984-07-22", "JPN", False),
}


def _bjkc_captain_options(captains_data):
    """Use each captain's first number, skipping unnumbered returns."""
    numbers = {
        int(row["N"]): _bjkc_player_display_name(row["Captain"])
        for row in captains_data or []
        if str(row.get("N", "")).isdigit() and row.get("Captain")
    }
    if not numbers:
        # Older saved releases only have the table, so use the first appointments.
        names = dict.fromkeys(_BJKC_CAPTAIN_STARTS.values())
        numbers = dict(enumerate(names, 1))
    return "".join(
        f'<option value="{escape(name)}" translate="no">#{number:02d} {escape(name)}</option>'
        for number, name in sorted(numbers.items())
    )


def _upgrade_bjkc_captain_filters(fragments):
    """Keep archived site releases filterable when rebuilding with the new template."""
    fragments.pop("CAPTAINS_HEADER_HTML", None)
    fragments.pop("CAPTAINS_ROWS")
    fragments["CAPTAINS_OPTIONS"] = _bjkc_captain_options(None)
    series = fragments["BJKC_SERIES_HTML"]
    if "data-captain=" in series:
        return
    pattern = r'data-tie-key="([^"]+)"'
    ties = _bjkc_ties_in_order(re.findall(pattern, series))
    captains = {key: name for key, name, _ in ties}
    fragments["BJKC_SERIES_HTML"] = re.sub(
        pattern, lambda match: f'{match[0]} data-captain="{escape(captains[match[1]])}"', series
    )


def _bjkc_ties_in_order(tie_ids):
    """Number played ties and assign captains chronologically, then show the newest editions first."""
    editions = []
    captain = ""
    number = 0
    for edition, keys in groupby(reversed(tie_ids), key=lambda key: key[:9]):
        keys = list(keys)
        # The walkovers followed the played ties in their respective editions.
        keys.extend(key for key in _BJKC_WALKOVERS if key.startswith(edition) and key not in keys)
        if edition == "W-FC-2017":
            keys.sort(key=lambda key: _BJKC_2017_ORDER.index(key) if key in _BJKC_2017_ORDER else len(_BJKC_2017_ORDER))
        ties = []
        for key in keys:
            captain = _BJKC_CAPTAIN_STARTS.get(key, captain)
            if key in _BJKC_WALKOVERS:
                ties.append((key, captain, None))
                continue
            number += 1
            ties.append((key, captain, number))
        editions.append(ties if edition == "W-FC-2017" else ties[::-1])
    return [tie for edition in reversed(editions) for tie in edition]


def _bjkc_header(number, date, title, flag, score, won, court):
    background, color = ("#bbf7d0", "#166534") if won else ("#fecaca", "#991b1b")
    number_label = f"#{number:03d}" if number is not None else "#---"
    arrow = '<span class="bjkc-header-arrow" aria-hidden="true"></span>' if number is not None else ""
    result = "Win" if won else "Loss"
    tie_result = ("W" if won else "L") if number is not None else ""
    surface = escape(str(court["surface"]))
    setting = escape(str(court["inOrOutdoor"]))
    return f"""
        <span class="bjkc-header-meta" data-surface="{surface}" data-in-or-outdoor="{setting}">
            <span class="bjkc-tie-number">{number_label}</span>
            <span class="bjkc-header-date">{escape(date)}</span>
        </span>
        <span class="bjkc-header-title">{escape(title)} {flag}</span>
        <span class="bjkc-header-side">
            <span class="bjkc-tie-score" data-tie-result="{tie_result}" title="{result}"
                  style="background:{background};color:{color};">{score}</span>
        </span>
        {arrow}"""


def _bjkc_player_display_name(raw_name):
    """Resolve one BJK Cup player or a slash-separated doubles team for display."""
    names = re.split(r"\s*/\s*", fix_encoding_keep_accents(str(raw_name or "")).strip())
    return " / ".join(
        format_player_name(resolve_player_display_name("bjkc", name=name))
        for name in names
        if name
    )


def _write_js_bundle_file(bundle_path, global_name, data, formatter=None):
    """Write a simple classic-script bundle that assigns data to a window global."""
    os.makedirs(os.path.dirname(bundle_path), exist_ok=True)
    dump_func = formatter or dumps_readable
    payload = dump_func(data, ensure_ascii=False)
    write_text_if_changed(bundle_path, f"window.{global_name} = {payload};\n", encoding="utf-8")


_LEGACY_WTA_RANKING_BUNDLES = {
    "wta_rankings_20_29_bundle.js",
    "wta_rankings_10_19_bundle.js",
    "wta_rankings_00_09_bundle.js",
    "wta_rankings_83_99_bundle.js",
}
_YEAR_WTA_RANKING_BUNDLE_RE = re.compile(r"^wta_rankings_\d{4}_bundle\.js$")


def _ranking_display_name(player):
    """Resolve a ranking identity to its explicitly configured public name.

    The canonical ``Player`` value remains differentiated for matching, while
    ``presentation_name`` metadata controls display without parsing suffixes.
    """
    raw_name = str(player.get("Player", "") or "")
    resolved = resolve_player_presentation_name(
        "wta",
        player_id=player.get("Id", ""),
        name=raw_name,
    )
    return resolved.upper() if raw_name.isupper() else resolved


def _ranking_bundle_rows(players):
    rows = []
    identity_indexes = {}
    for player in players or []:
        row = {
            "r": player.get("Rank") if player.get("Rank") is not None else None,
            "pts": player.get("Points", 0),
            "n": _ranking_display_name(player),
            "c": player.get("Country", ""),
            "d": str(player.get("DOB", "") or "").replace("\r", "").strip(),
        }
        identity = (
            row["n"].casefold(),
            row["d"] or row["c"].casefold(),
        )
        existing_index = identity_indexes.get(identity)
        if existing_index is None:
            identity_indexes[identity] = len(rows)
            rows.append(row)
            continue

        existing = rows[existing_index]
        existing_rank = existing["r"] if isinstance(existing["r"], int) else math.inf
        candidate_rank = row["r"] if isinstance(row["r"], int) else math.inf
        if (candidate_rank, -int(row["pts"] or 0)) < (
            existing_rank,
            -int(existing["pts"] or 0),
        ):
            rows[existing_index] = row
    return rows


def ranking_career_highs(weeks):
    if "p" in weeks:
        players = weeks["p"]
        rows = ({"r": rank, "n": players[slot][0], "c": players[slot][1], "d": players[slot][2]}
                for week in weeks["d"].values() for rank, _, slot in week)
    else:
        rows = (row for week in weeks.values() for row in week)
    highs = {}
    for row in rows:
        rank = row["r"]
        if not isinstance(rank, int) or rank < 1:
            continue
        key = row["n"].lower() + "|" + (row["d"][:10] or row["c"].upper())
        highs[key] = min(highs.get(key, rank), rank)
    return highs


def write_ranking_career_highs(data_dir, summaries):
    highs = {}
    for summary in summaries:
        for key, rank in summary.items():
            highs[key] = min(highs.get(key, rank), rank)
    notes_path = Path(__file__).with_name("data") / "points_archive_corrections.json"
    notes = json.loads(notes_path.read_bytes())["rankingNotes"]
    adjustments = {key: dict(zip(note["events"], note["projectionPoints"], strict=True))
                   for key, note in notes.items() if "projectionPoints" in note}
    write_text_if_changed(
        str(Path(data_dir) / "wta-ranking-highs.json"),
        json.dumps({"highs": highs, "adjustments": adjustments}, ensure_ascii=False,
                   separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )


def _write_wta_ranking_bundles(rankings_by_date, data_dir, dates=None):
    """Write one lazy-load bundle per year plus a tiny latest-week bundle."""

    all_dates = sorted(dates if dates is not None else rankings_by_date.keys())
    dates_by_year = {}
    for date_str in all_dates:
        try:
            year = int(date_str[:4])
        except (TypeError, ValueError):
            continue
        dates_by_year.setdefault(year, []).append(date_str)

    expected_files = {"wta_rankings_latest_bundle.js"}
    career_summaries = []
    for year, year_dates in sorted(dates_by_year.items()):
        filename = f"wta_rankings_{year}_bundle.js"
        payload = {date_str: _ranking_bundle_rows(rankings_by_date.get(date_str) or []) for date_str in year_dates}
        career_summaries.append(ranking_career_highs(payload))
        _write_js_bundle_file(
            os.path.join(data_dir, filename),
            f"__WTA_RANKINGS_{year}__",
            payload,
            formatter=dumps_wta_rankings_bundle,
        )
        expected_files.add(filename)

    latest_date = all_dates[-1] if all_dates else ""
    latest_payload = {latest_date: _ranking_bundle_rows(rankings_by_date.get(latest_date) or [])} if latest_date else {}
    write_ranking_career_highs(data_dir, career_summaries)
    _write_js_bundle_file(
        os.path.join(data_dir, "wta_rankings_latest_bundle.js"),
        "__WTA_RANKINGS_LATEST__",
        latest_payload,
        formatter=dumps_wta_rankings_bundle,
    )

    for filename in os.listdir(data_dir):
        if filename in _LEGACY_WTA_RANKING_BUNDLES or (
            _YEAR_WTA_RANKING_BUNDLE_RE.fullmatch(filename) and filename not in expected_files
        ):
            os.remove(os.path.join(data_dir, filename))
    return latest_date, expected_files


_ORDINAL_ROUND_TO_DEPTH = {
    "1st Round": 1,
    "2nd Round": 2,
    "3rd Round": 3,
    "4th Round": 4,
    "5th Round": 5,
}


def _history_draw_slot_size(max_ordinal_depth, seed_implies_128):
    if max_ordinal_depth >= 5:
        return 256
    if max_ordinal_depth >= 4 or seed_implies_128:
        return 128
    if max_ordinal_depth >= 3:
        return 64
    return None


def _history_draw_keys(tournament_id, date_value, tournament_name):
    year = str(date_value or "")[:4]
    if not year:
        return []
    keys = []
    norm_id = str(tournament_id or "").strip()
    if norm_id:
        with contextlib.suppress(ValueError):
            norm_id = str(int(norm_id))
        keys.append(f"id|{norm_id}|{year}")
    norm_name = str(tournament_name or "").strip().upper()
    if norm_name:
        keys.append(f"name|{norm_name}|{year}")
    return keys


def _build_history_draw_slot_lookup(cleaned_history):
    """Infer historical bracket slots from observed ordinal round depth.

    Older WTA and ITF rows (for example 56- and 48-player draws) are not always
    present in the modern draw-size cache. When a tournament reaches a 3rd Round
    before QF, its first round should display as the 64-slot round (R64), not as
    a 32 draw.
    """
    event_state = {}
    for row in cleaned_history or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("DRAW") or row.get("draw") or "").strip().upper() != "M":
            continue
        match_type = str(row.get("MATCH_TYPE") or row.get("matchType") or "").strip().upper()
        if match_type not in {"WTA", "ITF"}:
            continue
        round_name = str(row.get("ROUND") or row.get("roundName") or "").strip()
        depth = _ORDINAL_ROUND_TO_DEPTH.get(round_name, 0)
        seed_values = []
        for seed_field in ("_winnerSeed", "_loserSeed", "winnerSeed", "loserSeed"):
            seed = str(row.get(seed_field) or "").strip()
            if seed.isdigit():
                seed_values.append(int(seed))
        max_seed = max(seed_values, default=0)
        category = str(row.get("CATEGORY") or row.get("tournamentCategory") or "").strip().upper()
        seed_implies_128 = max_seed > 16 and category in {"WTA 1000", "PREMIER MANDATORY"}
        if not depth and not max_seed:
            continue
        tournament_id = row.get("TOURNAMENT_ID") or row.get("tournamentId") or ""
        date_value = row.get("DATE") or row.get("date") or ""
        tournament_name = row.get("TOURNAMENT") or row.get("tournamentName") or ""
        for key in _history_draw_keys(tournament_id, date_value, tournament_name):
            state = event_state.setdefault(key, {"depth": 0, "seed_implies_128": False})
            state["depth"] = max(state["depth"], depth)
            state["seed_implies_128"] = state["seed_implies_128"] or seed_implies_128

    return {
        key: slot_size
        for key, state in event_state.items()
        for slot_size in [_history_draw_slot_size(state["depth"], state["seed_implies_128"])]
        if slot_size
    }


def generate_html(
    tournament_groups,
    tournament_store,
    players_data,
    schedule_map,
    cleaned_history,
    calendar_data,
    match_history_data,
    wta_rankings=None,
    national_team_data=None,
    captains_data=None,
    draws_data=None,
    calendar_changes=None,
    tstrength_data=None,
    monday_map=None,
    entry_list_hidden_keys=None,
    *,
    schedule=None,
    data_dir=None,
    site_root=None,
):
    """Generate the full app page (app.html) + a lightweight launcher (index.html)."""

    source_data_dir = os.fspath(data_dir or RUNTIME_DATA_DIR)
    output_site_root = os.fspath(site_root or RUNTIME_SITE_ROOT)
    output_data_dir = os.path.join(output_site_root, "data")
    os.makedirs(output_data_dir, exist_ok=True)

    # Load points distribution
    points_dist_path = os.path.join(source_data_dir, "points_distribution.json")
    with open(points_dist_path, encoding="utf-8") as f:
        points_distribution = expand_points_distribution(json.load(f))

    def _history_identity_source(match_type):
        value = str(match_type or "").strip().upper()
        if value == "ITF":
            return "itf"
        if value in {"WTA", "GS", "OG", "UNITED CUP"}:
            return "wta"
        if "BJK" in value or "FED CUP" in value:
            return "bjkc"
        return value.casefold()

    def _normalize_history_player_name(raw_name, *, player_id="", source=""):
        name = fix_encoding_keep_accents(str(raw_name or "")).strip()
        if not name:
            return name
        if "/" in name:
            return " / ".join(
                _normalize_history_player_name(part, source=source) if part.strip() else part.strip()
                for part in name.split("/")
            )
        mapped = resolve_player_display_name(source, player_id=player_id, name=name)
        return format_player_name(mapped)

    def _normalize_history_row(row):
        if not isinstance(row, dict):
            return row
        normalized = dict(row)
        if "TOURNAMENT_COUNTRY" in normalized:
            normalized["TOURNAMENT_COUNTRY"] = _country_code(normalized["TOURNAMENT_COUNTRY"])
        for field in ("TOURNAMENT", "tournamentName", "tournament_name", "TournamentName"):
            if field in normalized:
                normalized[field] = display_tournament_name(normalized.get(field))
        source = _history_identity_source(normalized.get("MATCH_TYPE"))
        for field in (
            "_winnerName",
            "_loserName",
            "winnerName",
            "loserName",
            "winner_name",
            "loser_name",
            "PLAYER",
            "OPPONENT",
            "RIVAL",
            "player",
            "opponent",
            "rival",
        ):
            value = normalized.get(field)
            if isinstance(value, str) and value.strip() and "/" not in value:
                side = "winner" if "winner" in field.lower() else "loser" if "loser" in field.lower() else ""
                player_id = normalized.get(f"_{side}Id") if side else ""
                normalized[field] = _normalize_history_player_name(value, player_id=player_id, source=source)
        return normalized

    cleaned_history = [_normalize_history_row(row) for row in (cleaned_history or [])]
    historical_draw_slots = _build_history_draw_slot_lookup(cleaned_history)
    compact_history = compress_history_data(cleaned_history or [])

    # The browser lazy-loads this classic-script bundle. Do not also persist an
    # identical JSON copy: it doubled the 14.5 MB payload without any consumer.
    history_bundle_path = os.path.join(output_data_dir, "history_data_bundle.js")
    try:
        _write_js_bundle_file(
            history_bundle_path, "__WTA_HISTORY_DATA__", compact_history, formatter=dumps_history_data
        )
    except (OSError, TypeError, ValueError) as e:
        raise DataValidationError(
            component="html_generator",
            operation="write history bundle",
            message="could not write the browser history bundle",
            context={"cause": str(e), "path": history_bundle_path},
        ) from e
    redundant_history_path = os.path.join(output_data_dir, "history_data.json")
    if os.path.exists(redundant_history_path):
        os.remove(redundant_history_path)

    player_aliases_bundle_path = os.path.join(output_data_dir, "player_aliases_wta_itf_bundle.js")
    try:
        # The ranking preflight may add newly seen WTA IDs in a subprocess, so
        # reload from disk instead of relying on this process's import-time copy.
        identities_path = os.path.join(source_data_dir, "player_aliases_wta_itf.json")
        player_mapping_bundle = None
        try:
            with open(identities_path, encoding="utf-8-sig") as identities_file:
                candidate = json.load(identities_file)
            if isinstance(candidate, list):
                player_mapping_bundle = candidate
        except (OSError, json.JSONDecodeError):
            pass
        if not player_mapping_bundle:
            player_mapping_bundle = PLAYER_IDENTITIES or load_player_mapping() or PLAYER_MAPPING
        if isinstance(player_mapping_bundle, list):
            player_mapping_bundle = [
                {
                    **identity,
                    "display_name": player_name_only(identity.get("display_name")),
                }
                if isinstance(identity, dict)
                else identity
                for identity in player_mapping_bundle
            ]
        _write_js_bundle_file(player_aliases_bundle_path, "__WTA_PLAYER_MAPPING__", player_mapping_bundle)
    except (OSError, TypeError, ValueError) as e:
        logger.warning(f"[warn] could not write player_aliases_wta_itf_bundle.js: {e}")

    # Load tournament draw sizes (combined WTA + ITF)
    draw_sizes_path = os.path.join(source_data_dir, "tournament_draw_sizes.json")
    try:
        with open(draw_sizes_path, encoding="utf-8") as f:
            all_draw_sizes = expand_tournament_draw_sizes(json.load(f))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"[warn] could not load tournament_draw_sizes.json: {e}")
        all_draw_sizes = []
    all_draw_sizes = [
        {
            **t,
            "tournamentName": display_tournament_name(t.get("tournamentName")),
        }
        if isinstance(t, dict) and "tournamentName" in t
        else t
        for t in all_draw_sizes
    ]
    itf_draw_sizes = [t for t in all_draw_sizes if t.get("source") == "ITF"]
    wta_draw_sizes = [t for t in all_draw_sizes if t.get("source") == "WTA"]

    # Build tournament name â†’ surface lookup (used by Schedule and Entry Lists)
    _name_to_surface = {}
    entry_calendar_surfaces = {}

    def _normalize_surface_key(surface_value):
        match = re.search(r"\b(hard|clay|grass|carpet)\b", str(surface_value or ""), re.IGNORECASE)
        return match[0].lower() if match else ""

    def _register_surface(name_value, surface_value):
        _n = (name_value or "").strip()
        _s = (surface_value or "").strip()
        if not _n or not _s:
            return
        _name_to_surface[_n.lower()] = _s
        # Schedule labels use compact names (and remove relocation notes), so
        # register the same canonical form used by _schedule_tournament_base_name.
        _compact_n = compact_tournament_name(_n)
        if _compact_n:
            _name_to_surface.setdefault(_compact_n.lower(), _s)
        _base_n = re.sub(r"\s+\d+$", "", _n).strip()
        if _base_n != _n:
            _name_to_surface.setdefault(_base_n.lower(), _s)

    for _cw in calendar_data or []:
        for _ck in ["gs", "wta_tour", "wta_125", "itf"]:
            for _ct in _cw.get("columns", {}).get(_ck, {}).values():
                for _t in _ct:
                    _register_surface(_t.get("name", ""), _t.get("surface", ""))
                    _surface = _normalize_surface_key(_t.get("surface"))
                    if _surface and _t.get("calendarKey"):
                        entry_calendar_surfaces[_t["calendarKey"].removesuffix("|qualifying")] = _surface

    for _week_tourneys in (tournament_groups or {}).values():
        for _t_info in _week_tourneys.values():
            _register_surface(_t_info.get("name", ""), _t_info.get("surface", ""))

    def _normalize_entry_country(code):
        upper = str(code or "").strip().upper()
        if not upper:
            return ""
        if upper in {"GREAT BRITAIN", "UNITED KINGDOM"}:
            return "GBR"
        return upper

    wta_country_map = {}
    wta_cache_path = os.path.join(source_data_dir, "wta_full_calendar_cache.json")
    try:
        with open(wta_cache_path, encoding="utf-8") as f:
            wta_cache = json.load(f)
        wta_cache = expand_wta_calendar_cache(wta_cache)
        wta_items = wta_cache.get("items", wta_cache) if isinstance(wta_cache, dict) else wta_cache
        if isinstance(wta_items, list):
            for _t in wta_items:
                try:
                    _id = str((_t.get("tournamentGroup") or {}).get("id") or "")
                except Exception:
                    _id = ""
                _country = _normalize_entry_country(_t.get("country", ""))
                if _id and _country:
                    wta_country_map[_id] = _country
                _surface = _normalize_surface_key(_t.get("surface"))
                if _id and _t.get("year") and _surface:
                    entry_calendar_surfaces.setdefault(f'wta:{_id}:{_t["year"]}', _surface)
    except Exception:
        wta_country_map = {}

    def _entry_country_from_key(t_key, t_info):
        country = _normalize_entry_country(
            (t_info or {}).get("country", "") or (t_info or {}).get("countryCode", "") or ""
        )
        if country:
            return country
        key = str(t_key or "")
        if "wimbledon/2026/player-list#qual" in key:
            return "GBR"
        if key.startswith("http"):
            m = re.search(r"/tournaments/(\d+)/", key)
            if m:
                return _normalize_entry_country(wta_country_map.get(m.group(1), ""))
        parts = key.split("-")
        if len(parts) >= 4 and parts[0] == "w" and parts[1] == "itf":
            return _normalize_entry_country(parts[2])
        return ""

    schedule_meta_by_week = {}
    for week, tourneys in (tournament_groups or {}).items():
        for t_key, t_info in tourneys.items():
            name = str(t_info.get("name", "") or "").strip()
            if str(t_key).endswith("#qual"):
                name = re.sub(r"\s+Qualifying\s*$", "", name, flags=re.IGNORECASE)
            name = compact_tournament_name(name).replace("Sharm ElSheikh", "Sharm ES")
            country = _entry_country_from_key(t_key, t_info)
            if name:
                schedule_meta_by_week[(week, name.casefold())] = (
                    country,
                    t_info.get("surface", ""),
                    t_info.get("level", ""),
                )

    hidden_entry_list_keys = {str(key) for key in (entry_list_hidden_keys or ())}

    def _hide_entry_list_menu_key(t_key):
        key = str(t_key or "")
        return key in hidden_entry_list_keys or "wimbledon/2026/player-list#qual" in key

    def _entry_surface_dot(key, tournament):
        edition = re.search(r"/tournaments/(\d+)/[^/]+/(\d{4})/player-list", key)
        calendar_key = f"wta:{edition[1]}:{edition[2]}" if edition else f'itf:{key.removesuffix("#qual")}'
        surface = _normalize_surface_key(tournament.get("surface")) or entry_calendar_surfaces.get(calendar_key, "")
        label = f"{surface.title()} court" if surface else "Surface unconfirmed"
        return (
            f'<span class="tournament-surface-dot entry-menu-dot" data-surface="{surface}" '
            f'role="img" title="{label}" aria-label="{label}"></span>'
        )

    # Build tournament side menu HTML for Entry Lists
    entry_menu_html = ""
    first_key = None
    legend_html = '<div class="entry-menu-legend"><span class="entry-menu-gm-sample">9.9</span> Draw quality measured by player\'s WTN.</div>'
    for week, tourneys in sorted(tournament_groups.items(), key=lambda item: _entry_menu_week_date(*item)):
        week_has_data = False
        for t_key in tourneys:
            if (
                not _hide_entry_list_menu_key(t_key)
                and t_key in tournament_store
                and tournament_store[t_key]
            ):
                week_has_data = True
                break
        if not week_has_data:
            continue

        sorted_tourneys = sorted(tourneys.items(), key=lambda x: get_tournament_sort_order(x[1]["level"]))
        visible_tourneys = [
            (t_key, t_info)
            for t_key, t_info in sorted_tourneys
            if not _hide_entry_list_menu_key(t_key)
            and t_key in tournament_store
            and tournament_store[t_key]
        ]
        entry_week_heading = re.sub(r"^Week of\s+", "", week, flags=re.IGNORECASE)
        week_date = _entry_menu_week_date(week, tourneys).date().isoformat()
        entry_menu_html += (
            f'<div class="entry-menu-week" data-entry-week="{week_date}">{escape(entry_week_heading.upper())}</div>'
        )

        def _entry_menu_balance_class(index, count):
            remainder = count % 4
            if remainder == 1 and count >= 5:
                if index < 2:
                    return " entry-row-size-2"
                if index < 5:
                    return " entry-row-size-3"
            elif remainder and index < remainder:
                return f" entry-row-size-{remainder}"
            return ""

        for index, (t_key, t_info) in enumerate(visible_tourneys):
            t_source_name, t_country = calendar_tournament_details(t_info["name"], _entry_country_from_key(t_key, t_info))
            t_name = compact_tournament_name(t_source_name)
            t_level = escape(str(t_info.get("level", "") or ""))
            t_flag = country_flag_html(t_country, show_code=False) if t_country else ""
            t_flag_html = f'<span class="entry-menu-flag">{t_flag}</span>' if t_flag else ""
            t_dot = _entry_surface_dot(t_key, t_info)
            active = " active" if first_key is None else ""
            balance = _entry_menu_balance_class(index, len(visible_tourneys))
            if first_key is None:
                first_key = t_key
            entry_menu_html += (
                f'<div class="entry-menu-item{active}{balance}" data-key="{escape(t_key, quote=True)}" '
                f'data-country="{escape(t_country)}" data-level="{t_level}">'
                f'<div class="entry-menu-top">{t_dot}<span class="entry-menu-level">{t_level}</span>'
                f"{t_flag_html}"
                f'<span class="entry-menu-gm"><span class="entry-menu-gm-value">-</span></span>'
                f"</div>"
                f'<div class="entry-menu-name">{escape(t_name)}</div></div>'
            )

    if entry_menu_html:
        entry_menu_html = legend_html + entry_menu_html

    # Build draws dropdown and data
    if draws_data is None:
        draws_data = {}
    draws_dropdown_html = ""
    first_draw_tkey = None
    draws_by_week = {}
    for t_key, tdata in draws_data.items():
        week = tdata.get("week", "")
        if week not in draws_by_week:
            draws_by_week[week] = []
        draws_by_week[week].append((t_key, tdata))
    for week in sorted(draws_by_week.keys(), key=_week_label_sort_key):
        items = draws_by_week[week]
        items.sort(key=lambda x: get_tournament_sort_order(x[1].get("level", "")))
        draws_dropdown_html += f'<optgroup label="{escape(week.upper(), quote=True)}">'
        for t_key, tdata in items:
            t_name = compact_tournament_name(tdata["name"])
            t_country = _entry_country_from_key(t_key, tdata)
            selected = ""
            if first_draw_tkey is None:
                first_draw_tkey = t_key
                selected = " selected"
            draws_dropdown_html += (
                f'<option value="{escape(t_key, quote=True)}" '
                f'data-level="{escape(tdata.get("level") or "", quote=True)}" '
                f'data-country="{escape(t_country, quote=True)}"{selected}>'
                f"{escape(t_name)}</option>"
            )
        draws_dropdown_html += "</optgroup>"

    draws_tournament_info = {}
    for t_key, tdata in draws_data.items():
        draw_types = [dt for dt, di in tdata.get("draws", {}).items() if isinstance(di, dict) and di.get("players")]
        # Fixed order: Qualifying, Main Draw, Doubles
        order = {"QS": 0, "MDS": 1, "MDD": 2}
        draw_types.sort(key=lambda dt: order.get(dt, 99))
        draws_tournament_info[t_key] = {
            "name": display_tournament_name(tdata["name"]),
            "types": draw_types,
        }

    local_draw_wtn, global_draw_wtn = _draw_wtn_lookups(tournament_store)
    draws_js_data = {}
    for t_key, tdata in draws_data.items():
        for dtype_code, draw_info in tdata.get("draws", {}).items():
            js_key = f"{t_key}|{dtype_code}"
            draws_js_data[js_key] = _draw_info_with_wtn(
                t_key, dtype_code, draw_info, local_draw_wtn, global_draw_wtn
            )

    # Build table rows
    table_rows = ""
    schedule_players = []
    week_keys = list(monday_map.values()) if monday_map else list(tournament_groups.keys())
    schedule_week_headers = "".join(
        f'<th class="col-week">{escape(week_label)}</th>'
        for week_label in (re.sub(r"^Week of\s+", "", week, flags=re.IGNORECASE) for week in week_keys)
    )

    def get_sort_key(player_name):
        p = next(item for item in players_data if item["Player"] == player_name)
        rank = p["Rank"]
        if str(rank).isdigit():
            return (0, int(rank))
        return (1, 999999)

    for p_name in sorted([p["Player"] for p in players_data], key=get_sort_key):
        p = next(item for item in players_data if item["Player"] == p_name)
        player_display = _player_display_name(p["Player"])
        schedule_players.append({"key": p["Key"], "name": player_display, "ranked": str(p["Rank"]).isdigit()})
        row = f'<tr data-name="{escape(player_display.lower(), quote=True)}">'
        mobile_name = "<br>".join(escape(part) for part in player_display.split())
        row += f'<td class="sticky-col col-name"><span class="desktop-only">{escape(player_display)}</span><span class="mobile-only">{mobile_name}</span></td>'
        for week in week_keys:
            val = schedule_map.get(p["Key"], {}).get(week, "\u2014")
            val = val.replace("Sharm ElSheikh", "Sharm ES")
            val = re.sub(r"</div>\s*<div[^>]*>", "<br>", val, flags=re.IGNORECASE)
            val = re.sub(r"^<div[^>]*>\s*", "", val, flags=re.IGNORECASE)
            val = re.sub(r"\s*</div>$", "", val, flags=re.IGNORECASE)
            parts = [part for part in val.split("<br>") if part]
            rendered_parts = []
            for entry in parts:
                plain = re.sub(r"<[^>]+>", "", entry).strip()
                if plain == "\u2014":
                    rendered_parts.append(entry)
                    continue
                base = _schedule_tournament_base_name(entry)
                country, surface, level = schedule_meta_by_week.get(
                    (week, base.casefold()), ("", _name_to_surface.get(base.lower(), ""), "")
                )
                column_key = get_calendar_column(str(level or ""))
                classes = get_surface_class(surface or _name_to_surface.get(base.lower(), ""))
                if column_key in {"gs", "wta_tour", "wta_125"}:
                    classes += " cal-tournament-bold"
                if column_key in {"wta_tour", "wta_125"}:
                    classes += " cal-tournament-wta"
                flag = country_flag_html(country, show_code=False) if country else ""
                flag_prefix = f"{flag} " if flag else ""
                suffix = _schedule_position_suffix(entry)
                category_match = re.match(r"^(WTA\s+(?:\d+|Finals)|W\d+|Grand Slam)\s+(.+)$", base, re.I)
                label = f"{flag_prefix}{escape(base)}{suffix}"
                if category_match:
                    category, name = category_match.groups()
                    classes += " schedule-tournament-split"
                    status_html = (
                        f'<span class="schedule-tournament-status">{suffix}</span>' if suffix else ""
                    )
                    label = (
                        f'<span class="schedule-tournament-heading">{flag_prefix}{escape(category)}</span>'
                        f'<span class="schedule-tournament-name"> {escape(name)}</span>'
                        f'{status_html}'
                    )
                rendered_parts.append(
                    f'<span class="calendar-tournament {classes}">'
                    f'{label}</span>'
                )
            rendered = "".join(rendered_parts)
            row += f'<td class="col-week">{rendered}</td>'
        table_rows += row + "</tr>"

    # Compute GS cutoff dates
    current_year = str(madrid_today().year)
    gs_list_raw = [
        ("Australian Open", "#0066B3", "AO"),
        ("Roland Garros", "#C8602A", "RG"),
        ("Wimbledon", "#3D7A3D", "WIM"),
        ("US Open", "#003087", "USO"),
    ]
    gs_data = []
    for gs_name, gs_color, gs_id in gs_list_raw:
        monday_date = None
        gs_year = None
        for week in calendar_data:
            for col_key in ["gs", "wta_tour", "wta_125", "itf"]:
                for tournaments in week.get("columns", {}).get(col_key, {}).values():
                    if any(t["name"] == gs_name for t in tournaments):
                        monday_date = week.get("monday_date")
                        break
                if monday_date:
                    break
            if monday_date:
                break
        if monday_date:
            gs_dt = datetime.strptime(monday_date, "%Y-%m-%d")
            gs_year = gs_dt.year
            md_cutoff = (gs_dt - timedelta(weeks=6)).strftime("%Y-%m-%d")
            q_cutoff = (gs_dt - timedelta(weeks=4)).strftime("%Y-%m-%d")
        else:
            gs_upper = gs_name.upper()
            year_rows = [
                r
                for r in cleaned_history
                if gs_upper in (r.get("TOURNAMENT") or "").upper() and (r.get("DATE") or "").startswith(current_year)
            ]
            # Use the first main-draw week, not qualifying, when we have to
            # project the next season from current-year history.
            ref_rows = [r for r in year_rows if (r.get("DRAW") or "").strip().upper() != "Q"] or year_rows
            if ref_rows:
                earliest = min(r["DATE"] for r in ref_rows if r.get("DATE"))
                gs_dt = datetime.strptime(earliest, "%Y-%m-%d")
                gs_dt -= timedelta(days=gs_dt.weekday())
                gs_dt += timedelta(weeks=52)
                gs_year = gs_dt.year
                md_cutoff = (gs_dt - timedelta(weeks=6)).strftime("%Y-%m-%d")
                q_cutoff = (gs_dt - timedelta(weeks=4)).strftime("%Y-%m-%d")
            else:
                md_cutoff = "N/A"
                q_cutoff = "N/A"
        q_cutoff, md_cutoff = _apply_special_gs_cutoff_overrides(gs_name, gs_year, q_cutoff, md_cutoff)
        gs_data.append(
            {
                "id": gs_id,
                "name": gs_name,
                "color": gs_color,
                "qCutoff": q_cutoff,
                "mdCutoff": md_cutoff,
                "year": gs_year,
            }
        )

    # Keep the current edition visible through its qualifying cutoff date.
    _roll_forward_passed_gs_cutoffs(gs_data, madrid_today())
    _apply_gs_start_date_overrides(gs_data)

    # Sort: soonest upcoming GS first (by qCutoff ascending); N/A last
    gs_data.sort(key=lambda g: g["qCutoff"] if g["qCutoff"] != "N/A" else "9999-99-99")

    def _format_cutoff_display(cutoff_value):
        if cutoff_value in ("N/A", ""):
            return cutoff_value or "N/A"
        try:
            cutoff_dt = datetime.strptime(cutoff_value, "%Y-%m-%d")
        except ValueError:
            return cutoff_value
        return f"{cutoff_dt.strftime('%b')} {cutoff_dt.day}"

    gs_tables_html = ""
    gs_cutoff_options_html = '<option value="live">Live</option>'
    for gs in gs_data:
        gs_id = gs["id"]
        gs_name = gs["name"]
        gs_color = gs["color"]
        q_cutoff = gs["qCutoff"]
        md_cutoff = gs["mdCutoff"]
        gs_year = gs.get("year")
        table_title = f"{gs_name.upper()} {gs_year}" if gs_year else gs_name.upper()
        q_cutoff_display = _format_cutoff_display(q_cutoff)
        md_cutoff_display = _format_cutoff_display(md_cutoff)
        gs_tables_html += (
            f'<table class="gs-cutoff-table">'
            f"<colgroup>"
            f'<col class="gs-col-d"><col class="gs-col-cutoff"><col class="gs-col-acc"><col class="gs-col-est">'
            f"</colgroup>"
            f"<thead>"
            f'<tr><th colspan="4" style="background:{gs_color} !important;color:white !important;">{table_title}</th></tr>'
            f"<tr><th>D</th><th>Cut Off</th><th>Acc. Pts</th><th>Est. Need</th></tr>"
            f"</thead>"
            f"<tbody>"
            f'<tr><td>Q</td><td class="gs-cutoff-date">{q_cutoff_display}</td><td id="gs-acc-q-{gs_id}">-</td><td id="gs-est-q-{gs_id}">-</td></tr>'
            f'<tr><td>MD</td><td class="gs-cutoff-date">{md_cutoff_display}</td><td id="gs-acc-md-{gs_id}">-</td><td id="gs-est-md-{gs_id}">-</td></tr>'
            f"</tbody>"
            f"</table>"
        )
        for draw_type, draw_label in (("md", "MD"), ("q", "Q")):
            cutoff_value = md_cutoff if draw_type == "md" else q_cutoff
            if cutoff_value == "N/A":
                continue
            option_value = escape(f"{gs_id.lower()}-{draw_type}", quote=True)
            option_label = escape(f"{gs_name} {draw_label}")
            gs_cutoff_options_html += f'<option value="{option_value}">{option_label}</option>'

    # Build GS "last week to get points" boxes for the calendar GS row
    _GS_DISPLAY = {"Australian Open": "AO", "Roland Garros": "RG", "Wimbledon": "WMB", "US Open": "USO"}

    # Find frozen weeks: second calendar week of 2-week main-draw tournaments (GS & WTA1000)
    _frozen_mondays = set()
    _tourn_weeks = {}
    for _w in calendar_data:
        _wmon = _w["monday_date"]
        for _ck in ("gs", "wta_tour"):
            for _cl in _w.get("columns", {}).get(_ck, {}).values():
                for _t in _cl or []:
                    _tlv = (_t.get("level") or "").lower().replace(" ", "")
                    if _tlv in ("grandslam", "wta1000") and "qualifying" not in _t["name"].lower():
                        _tourn_weeks.setdefault(_t["name"], []).append(_wmon)
    for _mons in _tourn_weeks.values():
        if len(_mons) >= 2:
            _frozen_mondays.add(sorted(_mons)[1])

    # Map each monday_date -> list of (sort_key, label) cutoff boxes
    _gs_cutoff_boxes = _build_gs_cutoff_boxes(gs_data, _frozen_mondays)

    # Build calendar HTML
    calendar_changes_html = _render_calendar_changes(calendar_changes)

    def get_calendar_filter_key(level):
        lvl = (level or "").strip().lower().replace(" ", "")
        if lvl == "grandslam":
            return "gs"
        if "wta125" in lvl or lvl == "125" or lvl.endswith("wta125"):
            return "wta125"
        if lvl in {"finals", "wtafinals"}:
            return "wta_tour"
        if lvl.startswith("wta"):
            if "125" in lvl:
                return "wta125"
            if any(x in lvl for x in ["250", "500", "1000", "wtafinals", "finals"]):
                return "wta_tour"
            return "wta_tour"
        if lvl in {"w15", "w35", "w50", "w75", "w100"}:
            return lvl
        if lvl.startswith("w") and lvl[1:].isdigit():
            return "itf_other"
        return "other"

    def get_calendar_surface_key(surface: str) -> str:
        s = (surface or "").lower()
        if "clay" in s:
            return "clay"
        if "carpet" in s:
            return "carpet"
        if "grass" in s:
            return "grass"
        return "hard"

    calendar_column_keys = ("gs", "wta_tour", "wta_125", "itf")
    calendar_column_order = {key: index for index, key in enumerate(calendar_column_keys)}
    bold_calendar_keys = {"gs", "wta_tour", "wta_125"}
    cont_labels = CONTINENT_LABELS
    mobile_cont_labels = MOBILE_CONTINENT_LABELS

    calendar_html = '<table class="calendar-table"><thead><tr>'
    calendar_html += '<th class="cal-cont-header"></th>'
    for week in calendar_data:
        week_heading = re.sub(r"^Week of\s+", "", week["week_label"], flags=re.IGNORECASE)
        monday = escape(week["monday_date"], quote=True)
        calendar_html += f'<th class="cal-week-header" data-cal-week="{monday}">{escape(week_heading)}</th>'
    calendar_html += "</tr></thead><tbody>"

    calendar_html += '<tr class="cal-cutoff-row"><td class="cal-cont-label"></td>'
    for week in calendar_data:
        calendar_html += '<td class="cal-cell">'
        week_cutoff_boxes = _gs_cutoff_boxes.get(week["week_label"], [])
        if not week_cutoff_boxes:
            week_cutoff_boxes = _gs_cutoff_boxes.get(week["monday_date"], [])
        for _, box_label in sorted(week_cutoff_boxes):
            calendar_html += f'<span class="cal-cutoff-box">{box_label}</span>'
        calendar_html += "</td>"
    calendar_html += "</tr>"

    for cont in CONTINENT_KEYS:
        calendar_html += f'<tr data-cal-row-continent="{cont}">'
        calendar_html += (
            '<td class="cal-cont-label">'
            f'<span class="cal-cont-label-desktop">{cont_labels[cont]}</span>'
            f'<span class="cal-cont-label-mobile">{mobile_cont_labels[cont]}</span>'
            "</td>"
        )
        for week in calendar_data:
            calendar_html += '<td class="cal-cell">'
            tournaments = []
            for column_key in calendar_column_keys:
                tournaments.extend(
                    (t, column_key)
                    for t in week.get("columns", {}).get(column_key, {}).get(cont, []) or []
                )
            tournaments.sort(
                key=lambda item: (
                    calendar_column_order[item[1]],
                    get_tournament_sort_order(item[0].get("level", "")),
                )
            )
            for t, column_key in tournaments:
                sc = get_surface_class(t.get("surface", ""))
                fk = get_calendar_filter_key(t.get("level", ""))
                sk = get_calendar_surface_key(t.get("surface", ""))
                flag = country_flag_html(t.get("country", ""), show_code=False)
                flag_prefix = f"{flag} " if flag else ""
                weight_class = " cal-tournament-bold" if column_key in bold_calendar_keys else ""
                wta_class = " cal-tournament-wta" if column_key in bold_calendar_keys else ""
                display_name = escape(compact_tournament_name(t["name"]))
                key = escape(str(t.get("calendarKey", "")), quote=True)
                start = escape(str(t.get("startDate", "")), quote=True)
                country = escape(str(t.get("country", "")), quote=True)
                calendar_html += (
                    f'<span class="calendar-tournament {sc}{weight_class}{wta_class}" data-cal-filter="{fk}" '
                    f'data-cal-continent="{cont}" data-cal-surface="{sk}" data-cal-key="{key}" '
                    f'data-cal-start="{start}" data-cal-country="{country}">{flag_prefix}{display_name}</span>'
                )
            calendar_html += "</td>"
        calendar_html += "</tr>"

    calendar_html += "</tbody></table>"

    # Build cascading year/month/day selects for ranking week picker
    _all_csv = _load_wta_csv(source_data_dir)
    _all_dates = sorted(accepted_ranking_dates(_all_csv, new_york_now(), load_ranking_status(source_data_dir)))
    _latest_date = _all_dates[-1] if _all_dates else ""

    _milestone_rankings = {
        week: [
            {
                **player,
                "Player": _player_display_name(_ranking_display_name(player)),
            }
            for player in _all_csv[week]
        ]
        for week in _all_dates
    }
    _today = madrid_today()
    _active_milestone_names = _milestone_active_names(cleaned_history, tournament_store, draws_data, _today)
    milestones_data = build_milestones_data(
        history=cleaned_history,
        ranking_weeks=_milestone_rankings,
        active_names=_active_milestone_names,
        draw_sizes=all_draw_sizes,
        data_dir=source_data_dir,
        today=_today,
    )

    # Build nested date index: year(str) -> month(int) -> [day(int), ...]
    _date_index = {}
    for _d in _all_dates:
        try:
            _dt = datetime.strptime(_d, "%Y-%m-%d")
            _y = str(_dt.year)
            if _y not in _date_index:
                _date_index[_y] = {}
            _m = _dt.month
            if _m not in _date_index[_y]:
                _date_index[_y][_m] = []
            _date_index[_y][_m].append(_dt.day)
        except ValueError:
            pass  # malformed date string in rankings_dates_index â€” skip silently, common for older data

    _latest_year = _latest_month_int = _latest_day_int = 0
    _latest_year_str = ""
    if _latest_date:
        try:
            _ldt = datetime.strptime(_latest_date, "%Y-%m-%d")
            _latest_year_str = str(_ldt.year)
            _latest_year = _ldt.year
            _latest_month_int = _ldt.month
            _latest_day_int = _ldt.day
        except ValueError as exc:
            raise DataValidationError(
                component="html_generator",
                operation="parse latest rankings date",
                message=f"invalid latest rankings date: {_latest_date}",
                context={"value": _latest_date},
            ) from exc

    _all_years = sorted(_date_index.keys(), reverse=True)
    rankings_year_options = ""
    for _y in _all_years:
        _sel = " selected" if _y == _latest_year_str else ""
        rankings_year_options += f'<option value="{_y}"{_sel}>{_y}</option>'

    rankings_latest_month = _latest_month_int
    rankings_latest_day = _latest_day_int

    try:
        _write_wta_ranking_bundles(_all_csv, output_data_dir, _all_dates)
    except (OSError, TypeError, ValueError) as e:
        raise DataValidationError(
            component="html_generator",
            operation="write ranking bundles",
            message="could not write lazy WTA ranking bundles",
            context={"cause": str(e), "data_dir": str(output_data_dir)},
        ) from e

    # Build rankings table rows (initial: latest week)
    rankings_rows = ""
    for p in wta_rankings or []:
        dob = p.get("DOB", "")
        if dob and "T" in dob:
            dob = dob.split("T")[0]
        name = escape(format_player_name(_ranking_display_name(p)))
        country_code = str(p.get("Country") or "")
        rank = p.get("Rank")
        points = p.get("Points")
        player = (f'<td class="ranking-player">{country_flag_html(country_code, show_code=False)} {name}</td>'
                  if name else '<td class="rankings-empty">-</td>')
        rankings_rows += (
            f'<tr data-country="{escape(country_code.upper(), quote=True)}">'
            f'<td>{escape(str(rank if rank is not None else "-"))}</td>'
            f'{player}<td>{escape(str(points if points is not None else "-"))}</td>'
            f'<td>{escape(str(dob or "-"))}</td></tr>'
        )

    default_national_columns = ["N", "Player", "Date", "Event", "Partner", "Opponent", "Score"]
    source_national_columns = list(national_team_data[0]) if national_team_data else default_national_columns
    national_columns = [col for col in source_national_columns if col not in ("Tie", "Result", "Round")]

    header_label_map = {"N": "#"}
    national_header_html = "".join(
        f"<th>{escape(header_label_map.get(col, col.upper()))}</th>" for col in national_columns
    )

    national_rows = ""
    for row in national_team_data or []:
        national_rows += "<tr>"
        opponent_country = _country_code(row.get("Tie", ""))
        opponent_flag = country_flag_html(opponent_country, show_code=False)
        for col in national_columns:
            value = str(row.get(col, "") or "")
            if col in {"Player", "Partner", "Opponent"}:
                value = _bjkc_player_display_name(value)
            if col == "Event":
                value = "G1 Am" if value == "G1 Americas" else value
            cell_style = ""
            cell_class = ""

            if col == "Player":
                value = format_player_name(value)
                cell_style = ' style="font-weight:bold;"'
            if col == "Score":
                result = str(row.get("Result", "") or "").upper()
                if result == "W":
                    cell_class = ' class="score-win"'
                elif result == "L":
                    cell_class = ' class="score-loss"'
                display_value = f'<span class="score-badge">{escape(value)}</span>'
            elif col == "Player":
                desktop_value = escape(value)
                mobile_value = escape(value)
                display_value = (
                    f'<span class="desktop-only">{desktop_value}</span><span class="mobile-only">{mobile_value}</span>'
                )
            elif col == "Partner":
                desktop_value = escape(value)
                mobile_value = "<br>".join(escape(value).split())
                display_value = (
                    f'<span class="desktop-only">{desktop_value}</span><span class="mobile-only">{mobile_value}</span>'
                )
            elif col == "Opponent":
                cell_class = ' class="national-opponent-cell"'
                opponent_flag_cell = f'<span class="national-opponent-flag">{opponent_flag}</span>'
                desktop_value = (
                    '<span class="national-opponent-content">'
                    f'{opponent_flag_cell}<span class="national-opponent-name">{escape(value)}</span>'
                    "</span>"
                )
                parts = value.split("/")
                mobile_players = [
                    f'<span class="national-opponent-player">{escape(part.strip())}</span>' for part in parts
                ]
                opponent_mobile_name = "".join(mobile_players)
                mobile_value = (
                    '<span class="national-opponent-content">'
                    f'{opponent_flag_cell}<span class="national-opponent-name">{opponent_mobile_name}</span>'
                    "</span>"
                )
                display_value = (
                    f'<span class="desktop-only">{desktop_value}</span><span class="mobile-only">{mobile_value}</span>'
                )
            else:
                display_value = escape(value)
            translation_guard = ' translate="no"' if col in {"Player", "Partner", "Opponent", "Event"} else ""
            national_rows += f"<td{translation_guard}{cell_class}{cell_style}>{display_value}</td>"
        national_rows += "</tr>"

    # Build BJK Cup Series HTML
    _bjkc_iso_to_name = {
        "ARG": "Argentina",
        "AUS": "Australia",
        "AUT": "Austria",
        "BAH": "Bahamas",
        "BEL": "Belgium",
        "BOL": "Bolivia",
        "BRA": "Brazil",
        "BUL": "Bulgaria",
        "CAN": "Canada",
        "CHI": "Chile",
        "CHN": "China",
        "COL": "Colombia",
        "CRO": "Croatia",
        "CUB": "Cuba",
        "CZE": "Czechia",
        "DEN": "Denmark",
        "DOM": "Dominican Republic",
        "ECU": "Ecuador",
        "ESP": "Spain",
        "EST": "Estonia",
        "FIN": "Finland",
        "FRA": "France",
        "FRG": "West Germany",
        "GBR": "Great Britain",
        "GER": "Germany",
        "GRE": "Greece",
        "GUA": "Guatemala",
        "HUN": "Hungary",
        "INA": "Indonesia",
        "ISR": "Israel",
        "JPN": "Japan",
        "KAZ": "Kazakhstan",
        "KOR": "South Korea",
        "MEX": "Mexico",
        "NED": "Netherlands",
        "NOR": "Norway",
        "NZL": "New Zealand",
        "PAR": "Paraguay",
        "PER": "Peru",
        "PHI": "Philippines",
        "POL": "Poland",
        "PUR": "Puerto Rico",
        "ROU": "Romania",
        "RUS": "Russia",
        "SEN": "Senegal",
        "SLO": "Slovenia",
        "SUI": "Switzerland",
        "SVK": "Slovakia",
        "SWE": "Sweden",
        "TCH": "Czechoslovakia",
        "TPE": "Chinese Taipei",
        "UKR": "Ukraine",
        "URU": "Uruguay",
        "USA": "USA",
        "VEN": "Venezuela",
        "YUG": "Yugoslavia",
    }

    def _bjkc_tie_attrs(key, captain, opponent):
        country_name = _bjkc_iso_to_name.get(opponent, opponent)
        return (
            f'data-tie-key="{escape(str(key))}" data-captain="{escape(captain)}" '
            f'data-opponent="{escape(opponent)}" data-opponent-name="{escape(country_name)}"'
        )

    def _bjkc_flip_score(s):
        if not s:
            return ""
        out = []
        for part in s.split():
            tb = ""
            if "(" in part:
                tb = part[part.index("(") :]
                part = part[: part.index("(")]
            ab = part.split("-")
            out.append(f"{ab[1]}-{ab[0]}{tb}" if len(ab) == 2 else part + tb)
        return " ".join(out)

    bjkc_series_html = ""
    _arg_flag = country_flag_html("ARG", show_code=False)
    _all_bjkc_players = set()
    try:
        import pandas as _pd

        _bjkc_path = os.path.join(source_data_dir, "bjkc_matches_arg.csv")
        _bjkc_df = _pd.read_csv(_bjkc_path)
        _manual_path = os.path.join(source_data_dir, "manually_added_matches.csv")
        _manual_df = _pd.read_csv(_manual_path)
        if "matchType" in _manual_df.columns:
            _manual_bjkc = _manual_df[_manual_df["matchType"].astype(str).str.strip().str.lower() == "fed/bjk cup"]
            if not _manual_bjkc.empty:
                _bjkc_df = _pd.concat([_bjkc_df, _manual_bjkc], ignore_index=True)

        def _apply_alias(name_str):
            """Apply canonical display names to singles and doubles entries."""
            return _bjkc_player_display_name(name_str)

        def _fmt_name(name_str):
            """Format player name; doubles get a desktop slash + mobile line-break."""
            if " / " in name_str:
                p = name_str.split(" / ", 1)
                return escape(p[0]) + '<span class="doubles-slash"> / </span><br class="doubles-br">' + escape(p[1])
            return escape(name_str)

        # Sort ties by earliest date (newest first), then by best round (best first).
        _tie_round_order = {
            "Round Robin": 1,
            "Last 128": 2,
            "Last 64": 3,
            "Last 32": 4,
            "Last 16": 5,
            "Quarter Finals": 6,
            "Semi Finals": 7,
            "Final": 8,
        }
        _tie_draw_order = {
            "Main Draw": 1,
            "Consolation Round": 2,
        }

        def _round_rank(v):
            return _tie_round_order.get(str(v or "").strip(), 0)

        def _draw_rank(v):
            return _tie_draw_order.get(str(v or "").strip(), 0)

        _tie_meta = _bjkc_df.groupby("tournamentId", as_index=False).agg(
            tieDate=("date", "min"),
            roundRank=("roundName", lambda s: max((_round_rank(x) for x in s), default=0)),
            drawRank=("draw", lambda s: max((_draw_rank(x) for x in s), default=0)),
        )
        _tie_meta["tieDateDt"] = _pd.to_datetime(_tie_meta["tieDate"], errors="coerce")
        _tie_meta = _tie_meta.sort_values(
            by=["tieDateDt", "drawRank", "roundRank", "tournamentId"], ascending=[False, False, False, True]
        )

        _ties = _bjkc_ties_in_order(_tie_meta["tournamentId"].tolist())
        for _tie_index, (_tid, _captain, _number) in enumerate(_ties):
            if _tid in _BJKC_WALKOVERS:
                _tie_date, _opp_iso, _won = _BJKC_WALKOVERS[_tid]
                _tie_attrs = _bjkc_tie_attrs(_tid, _captain, _opp_iso)
                _opp_flag = country_flag_html(_opp_iso, show_code=False)
                _header_text = f"World Group vs {_bjkc_iso_to_name[_opp_iso]}"
                # The walkovers share the venue of the other ties in their edition.
                _court = _bjkc_df.loc[_bjkc_df["tournamentId"].str.startswith(_tid[:9])].iloc[0]
                _header = _bjkc_header(_number, _tie_date, _header_text, _opp_flag, "W/O", _won, _court)
                bjkc_series_html += f"""
                    <div class="bjkc-series-block bjkc-walkover" {_tie_attrs}>
                        <div class="bjkc-series-header">
                            {_header}
                        </div>
                    </div>"""
                continue

            _grp = _bjkc_df[_bjkc_df["tournamentId"] == _tid].copy()
            _first = _grp.iloc[0]

            # Determine opponent ISO -> name
            _opp_iso = None
            for _, _mr in _grp.iterrows():
                if str(_mr.get("winnerCountry", "")) != "ARG":
                    _opp_iso = str(_mr["winnerCountry"])
                    break
                if str(_mr.get("loserCountry", "")) != "ARG":
                    _opp_iso = str(_mr["loserCountry"])
                    break
            _opp_name = _bjkc_iso_to_name.get(_opp_iso or "", _opp_iso or "?")
            _tie_attrs = _bjkc_tie_attrs(_tid, _captain, _opp_iso or "")

            _t_name = display_tournament_name(_first.get("tournamentName", ""))
            _opp_flag = country_flag_html(_opp_iso or "", show_code=False)
            _header_text = _t_name if " vs " in _t_name.lower() else f"{_t_name} vs {_opp_name}"

            # Overall tie result: only count played matches
            _arg_wins = 0
            _arg_losses = 0
            for _, _mr in _grp.iterrows():
                _r = str(_mr.get("result", "") or "")
                if not _r or _r.lower() == "nan":
                    continue
                if str(_mr.get("winnerCountry", "")) == "ARG":
                    _arg_wins += 1
                else:
                    _arg_losses += 1
            _tie_res_label = f"{_arg_wins}-{_arg_losses}"

            _tie_date = str(_grp["date"].dropna().min()) if not _grp["date"].dropna().empty else ""
            _header = _bjkc_header(
                _number, _tie_date, _header_text, _opp_flag, _tie_res_label, _arg_wins > _arg_losses, _first
            )

            _rows_html = ""

            def _sort_key(row):
                mo = row.get("matchOrder")
                try:
                    if mo is None or (isinstance(mo, float) and math.isnan(mo)):
                        raise ValueError
                    return int(mo)
                except (ValueError, TypeError):
                    is_d = " / " in str(row.get("winnerName", "")) or " / " in str(row.get("loserName", ""))
                    return 999 if is_d else 998

            _grp_sorted = _grp.copy()
            _grp_sorted["_sk"] = _grp_sorted.apply(_sort_key, axis=1)
            _grp_sorted = _grp_sorted.sort_values("_sk").drop(columns=["_sk"])
            for _, _mr in _grp_sorted.iterrows():
                _result_raw = str(_mr.get("result", "") or "")
                _has_result = bool(_result_raw) and _result_raw.lower() != "nan"
                _arg_won = str(_mr.get("winnerCountry", "")) == "ARG"

                _arg_player = _apply_alias(str(_mr["winnerName"] if _arg_won else _mr["loserName"]))
                _opp_player = _apply_alias(str(_mr["loserName"] if _arg_won else _mr["winnerName"]))

                if not _has_result:
                    _score_display = '<em class="text-muted">Not Played</em>'
                    _score_class = ""
                else:
                    _score = _result_raw if _arg_won else _bjkc_flip_score(_result_raw)
                    _status = str(_mr.get("resultStatusDesc", "") or "")
                    _status_display = ""
                    if _status and _status.lower() != "nan":
                        _status_display = (
                            f' <span class="bjkc-score-status">({escape(_status)})</span>'
                        )
                    _score_display = (
                        f'<span class="score-badge">{escape(_score)}{_status_display}</span>'
                    )
                    _score_class = "score-win" if _arg_won else "score-loss"

                _is_doubles = " / " in _arg_player
                _data_type = "D" if _is_doubles else "S"
                if _is_doubles:
                    _player_parts = [p.strip() for p in _arg_player.split(" / ", 1)]
                    _data_player = "|".join(_player_parts)
                    for _pp in _player_parts:
                        if _pp:
                            _all_bjkc_players.add(_pp)
                else:
                    _data_player = _arg_player.strip()
                    if _data_player:
                        _all_bjkc_players.add(_data_player)
                _data_result = ("W" if _arg_won else "L") if _has_result else ""

                _match_key = escape(str(_mr.get("matchId") or ""), quote=True)
                _rows_html += f"""<tr data-player="{escape(_data_player)}" data-type="{_data_type}"
                        data-result="{_data_result}" data-match-id="{_match_key}">
                        <td style="font-weight:bold;white-space:nowrap;">{_fmt_name(_arg_player)}</td>
                        <td class="{_score_class}" style="white-space:nowrap;">{_score_display}</td>
                        <td style="white-space:nowrap;">{_fmt_name(_opp_player)}</td>
                    </tr>"""

            _open_attr = " open" if _tie_index == 0 else ""
            _captain_row = ""
            if _captain:
                _captain_row = (
                    '<tfoot><tr><td colspan="3"><span>Captain:</span> '
                    f'<span translate="no">{escape(_captain)}</span></td></tr></tfoot>'
                )
            bjkc_series_html += f"""<details class="bjkc-series-block" {_tie_attrs}{_open_attr}>
                <summary class="bjkc-series-header">
                    {_header}
                </summary>
                <div class="content-card">
                    <div class="table-wrapper">
                        <table class="bjkc-series-table">
                            <thead><tr>
                                <th>{_arg_flag} Argentina</th><th>SCORE</th><th>{_opp_flag} {escape(_opp_name)}</th>
                            </tr></thead>
                            <tbody>{_rows_html}</tbody>
                            {_captain_row}
                        </table>
                    </div>
                </div>
            </details>"""
    except Exception as _e:
        report_run_issue("html_generator", "render BJK Cup section", _e, severity="partial")
        bjkc_series_html = f'<p style="color:red;">Error loading BJK Cup data: {escape(str(_e))}</p>'

    # Build T-Strength data as JSON for JS rendering
    if tstrength_data is None:
        tstrength_data = []
    tstrength_json_list = [
        {**t, "name": display_tournament_name(t.get("name"))}
        for t in tstrength_data
        if t.get("gm", 0) > 0
    ]
    wtn_tstrength_json_list = []
    wtn_archive_path = os.path.join(source_data_dir, "main_draw_wtn_gm.json")
    if os.path.exists(wtn_archive_path):
        with open(wtn_archive_path, encoding="utf-8") as source:
            wtn_archive = json.load(source)
        wtn_metadata = {}
        itf_calendar_path = os.path.join(source_data_dir, "itf_calendar_cache.json")
        if os.path.exists(itf_calendar_path):
            with open(itf_calendar_path, encoding="utf-8") as source:
                for tournament in json.load(source).get("items", []):
                    key = str(tournament.get("tournamentKey", "")).lower()
                    if key:
                        wtn_metadata[f"itf:{key}"] = {
                            "country": tournament.get("hostNationCode", ""),
                            "surface": tournament.get("surfaceDesc", ""),
                        }
        wta_calendar_path = os.path.join(source_data_dir, "wta_full_calendar_cache.json")
        if os.path.exists(wta_calendar_path):
            with open(wta_calendar_path, encoding="utf-8") as source:
                for tournament in json.load(source).get("items", []):
                    tournament_id = (tournament.get("tournamentGroup") or {}).get("id")
                    year = tournament.get("year") or str(tournament.get("startDate", ""))[:4]
                    if tournament_id and year:
                        wtn_metadata[f"wta:{tournament_id}:{year}"] = {
                            "country": tournament.get("country", ""),
                            "surface": tournament.get("surface", ""),
                        }
        for tournament in tstrength_data:
            key = f"wta:{tournament.get('id')}:{tournament.get('year')}"
            if key in wtn_metadata or tournament.get("region"):
                wtn_metadata.setdefault(key, {}).update({
                    "region": tournament.get("region", ""),
                    "surface": tournament.get("surface", ""),
                })
        wtn_tstrength_json_list = _wtn_tstrength_rows(wtn_archive, wtn_metadata)

    # Generate the full HTML template
    frontend_context = {
        "SCHEDULE_WEEK_HEADERS": schedule_week_headers,
        "TABLE_ROWS": table_rows,
        "ENTRY_MENU_HTML": entry_menu_html,
        "RANKINGS_YEAR_OPTIONS": rankings_year_options,
        "RANKINGS_ROWS": rankings_rows,
        "NATIONAL_HEADER_HTML": national_header_html,
        "NATIONAL_ROWS": national_rows,
        "CAPTAINS_OPTIONS": _bjkc_captain_options(captains_data),
        "BJKC_SERIES_HTML": bjkc_series_html,
        "CALENDAR_HTML": calendar_html,
        "CALENDAR_CHANGES_HTML": calendar_changes_html,
        "GS_TABLES_HTML": gs_tables_html,
        "ROADTOGS_CUTOFF_OPTIONS": gs_cutoff_options_html,
        "GS_THRESHOLD_Q": GS_THRESHOLD_Q,
        "GS_THRESHOLD_MD": GS_THRESHOLD_MD,
        "DRAWS_DROPDOWN_HTML": draws_dropdown_html,
    }
    planner_cutoff_names = {}
    planner_cutoff_draws = {}
    for key, boxes in _gs_cutoff_boxes.items():
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", key):
            continue
        # Calendar sort keys group each Slam's cutoff labels in blocks of three.
        names = sorted({gs_data[order // 3]["name"] for order, label in boxes if "W50+" in label})
        if names:
            planner_cutoff_names[key] = names
            planner_cutoff_draws[key] = []
            for order, label in boxes:
                if "W50+" not in label:
                    continue
                draw = re.search(r"\b(MD|Q)\b", label)
                planner_cutoff_draws[key].append({"name": gs_data[order // 3]["name"],
                                                 "draw": draw.group(1) if draw else ""})
    wtn_cache_path = Path(source_data_dir) / ITF_WTN_CACHE_FILENAME
    itf_ratings = saved_itf_singles_wtn(wtn_cache_path)
    frontend_data = {
        "schemaVersion": 1,
        "calendarPresentation": _CALENDAR_PRESENTATION,
        "schedule": {
            **(schedule or {}),
            "events": {
                key: {**event, "country": _entry_country_from_key(key, event)}
                for key, event in (schedule or {}).get("events", {}).items()
            },
            "players": schedule_players,
        },
        "planner": {
            **build_planner_data(source_data_dir),
            "gsDeadlines": planner_slam_deadlines(gs_data),
            "w50CutoffWeeks": sorted(planner_cutoff_names),
            "w50CutoffNames": planner_cutoff_names,
            "w50CutoffDraws": planner_cutoff_draws,
            "regions": {
                key: {"label": CONTINENT_LABELS[key], "mobileLabel": MOBILE_CONTINENT_LABELS[key]}
                for key in CONTINENT_KEYS
            },
        },
        "tstrength": tstrength_json_list,
        "wtnTournamentGm": wtn_tstrength_json_list,
        "itfSinglesWtn": itf_ratings,
        "wtaSinglesWtn": saved_wta_singles_wtn(wtn_cache_path, itf_ratings=itf_ratings),
        "playerDetails": _saved_player_details(source_data_dir),
        "tournaments": tournament_store,
        "entryCalendarSurfaces": entry_calendar_surfaces,
        "entryWithdrawals": public_withdrawals(
            load_withdrawals(os.path.join(source_data_dir, WITHDRAWALS_FILENAME)), tournament_groups,
        ),
        "pointsDistribution": points_distribution,
        "itfDrawSizes": itf_draw_sizes,
        "wtaDrawSizes": wta_draw_sizes,
        "historicalDrawSlots": historical_draw_slots,
        "gsCutoffs": gs_data,
        "draws": draws_js_data,
        "drawsTournamentInfo": draws_tournament_info,
        "itfTournamentLinks": _itf_tournament_links(source_data_dir),
        "bjkcPlayers": sorted(_all_bjkc_players),
        "rankingsLatestDate": _latest_date,
        "rankingsDatesIndex": _date_index,
        "rankingsLatestYear": _latest_year_str,
        "rankingsLatestMonth": rankings_latest_month,
        "rankingsLatestDay": rankings_latest_day,
        "gsThresholdQ": GS_THRESHOLD_Q,
        "gsThresholdMd": GS_THRESHOLD_MD,
        "milestones": milestones_data,
    }
    write_frontend_site(output_site_root, frontend_data, frontend_context)


def _write_player_routes(site_root, route_html):
    """Give each WTA profile a real Pages entry point, using the same identities as the browser."""
    bundle = Path(site_root) / "data" / "player_aliases_wta_itf_bundle.js"
    if not bundle.is_file():
        return
    content = bundle.read_text(encoding="utf-8-sig").strip()
    players = json.loads(content.removeprefix("window.__WTA_PLAYER_MAPPING__ = ").removesuffix(";"))
    if not isinstance(players, list):
        return
    for player in players:
        wta_id = str(player.get("wta_id") or "")
        if not re.fullmatch(r"[0-9]+", wta_id):
            continue
        name = player.get("presentation_name") or player.get("display_name") or ""
        letters = unicodedata.normalize("NFD", name).lower().replace("ø", "o")
        letters = "".join(c for c in letters if not unicodedata.category(c).startswith("M"))
        slug = re.sub(r"[^a-z0-9]+", "-", letters).strip("-")
        if slug:
            path = Path(site_root) / "player" / f"{slug}-{wta_id}" / "index.html"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(route_html, encoding="utf-8", newline="\n")


def write_frontend_site(site_root, frontend_data, frontend_context):
    """Render the browser assets and templates from the public site data."""
    from cloudflare.draw_archive import install_archive

    install_archive(site_root)
    # Saved releases can still contain the retired standalone player selectors.
    frontend_context = dict(frontend_context)
    for key in ("MILESTONES_ACTIVE_PLAYER_OPTIONS", "HISTORY_PLAYER_OPTIONS", "ROADTOGS_PLAYER_OPTIONS"):
        frontend_context.pop(key, None)
    if "CAPTAINS_ROWS" in frontend_context:
        _upgrade_bjkc_captain_filters(frontend_context)
    output_data_dir = os.path.join(site_root, "data")
    application_version = frontend_application_version()
    frontend_data["manualTournaments"] = load_tournament_lists()
    frontend_data["baselineBundles"] = _bundle_integrities(output_data_dir)
    baseline_version = hashlib.sha256(json.dumps(
        [application_version, frontend_data, frontend_context], ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    bootstrap_text = json.dumps(
        {"schemaVersion": 1, "applicationVersion": application_version, "data": frontend_data,
         "fragments": {key: str(value) for key, value in frontend_context.items()}},
        ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )
    _write_frontend_assets(site_root, frontend_data)
    write_text_if_changed(
        os.path.join(output_data_dir, "read-bootstrap.json"),
        bootstrap_text,
        encoding="utf-8",
    )
    trusted_app_template = _read_frontend_source("templates/app.html")
    html_template = _render_frontend_source(
        "templates/app.html", frontend_context, source=trusted_app_template
    )
    html_template = html_template.replace("__WTARG_READ_API_BASE__", escape(_read_api_base(), quote=True))
    html_template = html_template.replace("__WTARG_APPLICATION_VERSION__", application_version)
    html_template = html_template.replace("__WTARG_BASELINE_VERSION__", baseline_version)
    html_template = html_template.replace("__WTARG_BOOTSTRAP_SHA256__", hashlib.sha256(bootstrap_text.encode()).hexdigest())
    html_template = _version_frontend_urls(html_template, site_root, application_version, baseline_version)
    html_template = _apply_content_security_policy(
        html_template,
        trusted_html=trusted_app_template,
    ).rstrip() + "\n"
    # Always write generated site files beside this module.  main.py may be
    # launched with a different working directory (for example from an IDE),
    # but build_deploy_site.py and the local file URL use the project root.
    write_text_if_changed(os.path.join(site_root, "app.html"), html_template, encoding="utf-8-sig")

    launcher_template = _read_frontend_source("templates/index.html")
    launcher_template = _version_frontend_urls(launcher_template, site_root, application_version, baseline_version)
    launcher_template = _apply_content_security_policy(
        launcher_template, trusted_html=launcher_template
    ).rstrip() + "\n"
    write_text_if_changed(os.path.join(site_root, "index.html"), launcher_template, encoding="utf-8-sig")

    schedule_template = _read_frontend_source("templates/order-of-play.html")
    schedule_html = _apply_content_security_policy(schedule_template, trusted_html=schedule_template)
    schedule_path = Path(site_root) / "order-of-play" / "index.html"
    schedule_path.parent.mkdir(exist_ok=True)
    write_text_if_changed(str(schedule_path), schedule_html, encoding="utf-8")

    # A renamed player can still be reached through an old slug served by the Pages fallback.
    not_found_template = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="googlebot" content="noindex">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  __WTARG_CSP_META__
  <title>WTARG</title>
  <link rel="apple-touch-icon" sizes="180x180" href="/assets/apple-touch-icon.png?v=20260709">
  <link rel="manifest" href="/site.webmanifest">
  <link rel="icon" type="image/png" sizes="192x192" href="/assets/favicon-192.png">
  <link rel="icon" type="image/png" sizes="32x32" href="/assets/favicon-32.png">
  <link rel="icon" type="image/png" sizes="16x16" href="/assets/favicon-16.png">
  <script>
    (function() {
      const match = location.pathname.match(/^\/player\/([a-z0-9-]+)-(\d+)\/?(?:index\.html)?$/i);
      if (!match) {
        location.replace('/');
        return;
      }
      const params = new URLSearchParams(location.search);
      params.set('id', 'wta:' + match[2]);
      params.set('name', match[1].replace(/-/g, ' '));
      location.replace('/app.html?' + params + '#player');
    })();
  </script>
</head>
<body></body>
</html>
"""
    not_found_template = _apply_content_security_policy(
        not_found_template, trusted_html=not_found_template
    ).rstrip() + "\n"
    write_text_if_changed(os.path.join(site_root, "404.html"), not_found_template, encoding="utf-8-sig")
    _write_player_routes(site_root, not_found_template)

    route_template = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="googlebot" content="noindex">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
  __WTARG_CSP_META__
  <title>WTARG</title>
  <link rel="apple-touch-icon" sizes="180x180" href="../assets/apple-touch-icon.png?v=20260709">
  <link rel="manifest" href="../site.webmanifest">
  <link rel="icon" type="image/png" sizes="192x192" href="../assets/favicon-192.png">
  <link rel="icon" type="image/png" sizes="32x32" href="../assets/favicon-32.png">
  <link rel="icon" type="image/png" sizes="16x16" href="../assets/favicon-16.png">
  <script>
    (function() {{
      location.replace({target});
    }})();
  </script>
</head>
<body></body>
</html>
"""

    route_tabs = [
        "planner",
        "upcoming",
        "entrylists",
        "tournaments",
        "calendar",
        "rankings",
        "player",
        "fedbcup",
    ]
    redirects = {tab: f"'../app.html' + (location.search || '') + '#{tab}'" for tab in route_tabs}
    # Keep old draw links and route saved strength filters to the tournament archive.
    redirects["draws"] = redirects["tournaments"]
    for tab in ("history", "roadtogs", "tstrength"):
        redirects[tab] = f"'../app.html' + (location.search || '') + '#{tab}'"
    redirects["information"] = "'../app.html?id=all&view=firsts#player'"
    for tab, target in redirects.items():
        folder = os.path.join(site_root, tab)
        os.makedirs(folder, exist_ok=True)
        route_html = route_template.format(target=target)
        route_html = _apply_content_security_policy(
            route_html, trusted_html=route_html
        ).rstrip() + "\n"
        write_text_if_changed(os.path.join(folder, "index.html"), route_html, encoding="utf-8")
