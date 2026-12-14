#!/usr/bin/env python3
"""
Генератор высокоточной исторической карты 1914 года (www/map-1914.json)
для игры «Хроники Истории: Pax Sandbox».
Запускается автоматически в GitHub Actions во время сборки Android APK.
Источник: Natural Earth 10m Admin-1 + Admin-0 (nvkelso/natural-earth-vector).
"""

import json
import math
import os
import sys
import unicodedata
import urllib.request
from collections import defaultdict

import shapely
from shapely.geometry import Polygon, MultiPolygon, box, shape, mapping
from shapely.ops import transform
from shapely.validation import make_valid

ADMIN1_URLS = [
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_admin_1_states_provinces.geojson",
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson/ne_10m_admin_1_states_provinces.geojson",
]
ADMIN0_URLS = [
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_admin_0_countries.geojson",
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson/ne_10m_admin_0_countries.geojson",
]

SKIP_ADM0 = {"ATA", "ATF", "SGS", "HMD", "BVT", "UMI", "IOT", "CCK", "CXR", "NFK", "PCN", "SHN"}


def norm(s):
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.lower().strip()


def download_json(urls, label):
    last_err = None
    for url in urls:
        print(f"[map-1914] Скачивание {label}: {url}", flush=True)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "PaxSandbox-Builder/1.0"})
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = resp.read()
                print(f"[map-1914] Загружено {label}: {len(data) / (1024*1024):.1f} МБ", flush=True)
                return json.loads(data.decode("utf-8"))
        except Exception as e:
            print(f"[map-1914] Ошибка {url}: {e}", flush=True)
            last_err = e
    raise RuntimeError(f"Не удалось скачать {label}: {last_err}")


def iter_polys(g):
    if g is None or g.is_empty:
        return
    if isinstance(g, Polygon):
        if g.area > 0:
            yield g
    elif isinstance(g, MultiPolygon):
        for p in g.geoms:
            if p.area > 0:
                yield p
    elif hasattr(g, "geoms"):
        for sub in g.geoms:
            yield from iter_polys(sub)


def pack_polys(polys):
    flat = []
    for item in polys:
        for p in iter_polys(item):
            if p.is_valid and not p.is_empty and p.area > 0:
                flat.append(p)
    if not flat:
        return None
    return flat[0] if len(flat) == 1 else MultiPolygon(flat)


def clean_geom(g):
    if g is None or g.is_empty:
        return None
    try:
        if not g.is_valid:
            g = make_valid(g)
    except Exception:
        try:
            g = g.buffer(0)
        except Exception:
            return None
    if g is None or g.is_empty:
        return None
    if isinstance(g, Polygon):
        return g if g.area > 0 else None
    if isinstance(g, MultiPolygon):
        return pack_polys([g])
    return pack_polys(list(iter_polys(g)))


def safe_union(geoms):
    valid = []
    for g in geoms:
        cg = clean_geom(g)
        if cg is not None:
            valid.append(cg)
    if not valid:
        return None
    if len(valid) == 1:
        return valid[0]
    for gs in (0.0001, 0.001, 0.005):
        try:
            res = shapely.union_all(valid, grid_size=gs)
            cg = clean_geom(res)
            if cg is not None:
                return cg
        except Exception:
            pass
    try:
        fixed = [clean_geom(g.buffer(0)) for g in valid]
        fixed = [g for g in fixed if g is not None]
        res = shapely.union_all(fixed, grid_size=0.002)
        cg = clean_geom(res)
        if cg is not None:
            return cg
    except Exception:
        pass
    # Последний резерв: объединяем полигоны без краша
    return pack_polys(valid)


def safe_intersection(a, b):
    a = clean_geom(a)
    b = clean_geom(b)
    if a is None or b is None:
        return None
    for gs in (0.0001, 0.001, None):
        try:
            res = shapely.intersection(a, b, grid_size=gs) if gs else a.intersection(b)
            return clean_geom(res)
        except Exception:
            pass
    try:
        return clean_geom(shapely.intersection(a.buffer(0), b.buffer(0), grid_size=0.002))
    except Exception:
        return None


def safe_difference(a, b):
    a = clean_geom(a)
    b = clean_geom(b)
    if a is None:
        return None
    if b is None:
        return a
    for gs in (0.0001, 0.001, None):
        try:
            res = shapely.difference(a, b, grid_size=gs) if gs else a.difference(b)
            return clean_geom(res)
        except Exception:
            pass
    try:
        return clean_geom(shapely.difference(a.buffer(0), b.buffer(0), grid_size=0.002))
    except Exception:
        return a


def shift_lon(g, delta):
    return transform(lambda x, y, z=None: (x + delta, y), g)


def fix_antimeridian(g, adm0):
    """Сшивает Чукотку/о. Врангеля (RUS) и Фиджи (FJI) через +180°, а Алеуты (USA) через -180°."""
    polys = list(iter_polys(g))
    if not polys:
        return g
    out = []
    for p in polys:
        minx, _, maxx, _ = p.bounds
        if adm0 in ("RUS", "FJI") and maxx < -140.0:
            out.append(shift_lon(p, 360.0))
        elif adm0 == "USA" and minx > 140.0:
            out.append(shift_lon(p, -360.0))
        else:
            out.append(p)
    return safe_union(out)


def fill_tiny_holes(g, max_hole_area=0.015):
    polys = []
    for p in iter_polys(g):
        kept_holes = [ring for ring in p.interiors if Polygon(ring).area > max_hole_area]
        polys.append(Polygon(p.exterior, kept_holes))
    return pack_polys(polys) if polys else g


def drop_slivers(g, min_area=0.0025):
    polys = list(iter_polys(g))
    if len(polys) <= 1:
        return g
    kept = [p for p in polys if p.area >= min_area]
    if not kept:
        kept = [max(polys, key=lambda p: p.area)]
    return pack_polys(kept)


LAT_CLIP_BOX = box(-360.0, -75.0, 360.0, 82.0)


def clip_lat(g):
    return safe_intersection(g, LAT_CLIP_BOX) or g


def geom_to_rings(g, decimals=3):
    """Компактный формат: список полигонов, где каждый полигон — список колец [[x,y], ...]."""
    out = []
    for p in iter_polys(g):
        ext = [[round(x, decimals), round(max(-75.0, min(82.0, y)), decimals)] for x, y in p.exterior.coords]
        if len(ext) < 4:
            continue
        rings = [ext]
        for interior in p.interiors:
            if Polygon(interior).area >= 0.004:
                ir = [[round(x, decimals), round(max(-75.0, min(82.0, y)), decimals)] for x, y in interior.coords]
                if len(ir) >= 4:
                    rings.append(ir)
        out.append(rings)
    return out


# ================= СПРАВОЧНИК ДЕРЖАВ 1914 ГОДА =================
STATE_META = {
    # Великие державы и Европа
    "russian_empire":   ("Российская империя", None, "Суверенная держава", "#1b6b46", "authoritarian"),
    "tuva":             ("Урянхайский край (Тыва)", "russian_empire", "Протекторат", "#2d8a7a", "authoritarian"),
    "german_empire":    ("Германская империя", None, "Суверенная держава", "#4d576b", "authoritarian"),
    "austria_hungary":  ("Австро-Венгрия", None, "Суверенная держава", "#c99235", "authoritarian"),
    "ottoman_empire":   ("Османская империя", None, "Суверенная держава", "#b85c27", "authoritarian"),
    "uk":               ("Британская империя", None, "Суверенная держава", "#d64550", "democracy"),
    "france":           ("Франция", None, "Суверенная держава", "#3568c9", "democracy"),
    "italy":            ("Италия", None, "Суверенная держава", "#2e8b57", "authoritarian"),
    "spain":            ("Испания", None, "Суверенная держава", "#d4a62a", "authoritarian"),
    "portugal":         ("Португалия", None, "Суверенная держава", "#2a7b50", "democracy"),
    "netherlands":      ("Нидерланды", None, "Суверенная держава", "#d97724", "democracy"),
    "belgium":          ("Бельгия", None, "Суверенная держава", "#b89c2e", "democracy"),
    "switzerland":      ("Швейцария", None, "Суверенная держава", "#8b3a62", "democracy"),
    "denmark":          ("Дания", None, "Суверенная держава", "#b53636", "democracy"),
    "iceland":          ("Исландия", "denmark", "Автономия", "#b53636", "democracy"),
    "greenland":        ("Гренландия", "denmark", "Колония", "#b53636", "democracy"),
    "sweden":           ("Швеция", None, "Суверенная держава", "#3b82c4", "democracy"),
    "norway":           ("Норвегия", None, "Суверенная держава", "#9c3333", "democracy"),
    "serbia":           ("Королевство Сербия", None, "Суверенная держава", "#7c4aa8", "authoritarian"),
    "montenegro":       ("Черногория", None, "Суверенная держава", "#8c5239", "authoritarian"),
    "albania":          ("Албания", None, "Суверенная держава", "#5a8c3a", "authoritarian"),
    "greece":           ("Греция", None, "Суверенная держава", "#4b3f94", "democracy"),
    "bulgaria":         ("Царство Болгария", None, "Суверенная держава", "#96432c", "authoritarian"),
    "romania":          ("Румыния", None, "Суверенная держава", "#0e8a9c", "authoritarian"),
    "luxembourg":       ("Люксембург", None, "Суверенная держава", "#8c4a8c", "democracy"),
    "andorra":          ("Андорра", None, "Суверенная держава", "#8c6239", "authoritarian"),
    "liechtenstein":    ("Лихтенштейн", None, "Суверенная держава", "#5e6a9c", "authoritarian"),
    "monaco":           ("Монако", None, "Суверенная держава", "#9c3a52", "authoritarian"),
    "san_marino":       ("Сан-Марино", None, "Суверенная держава", "#3a8c7a", "democracy"),
    "cyprus":           ("Британский Кипр", "uk", "Колония", "#d64550", "democracy"),
    "malta":            ("Британская Мальта", "uk", "Колония", "#d64550", "democracy"),

    # Ближний Восток и Аравия
    "iran":             ("Персия", None, "Суверенная держава", "#8c3b3b", "authoritarian"),
    "afghanistan":      ("Афганистан", None, "Суверенная держава", "#36688c", "authoritarian"),
    "nejd":             ("Эмират Неджд и Хаса", None, "Суверенная держава", "#2c8a56", "authoritarian"),
    "jabal_shammar":    ("Эмират Джебель-Шаммар", "ottoman_empire", "Вассал Османской империи", "#8f5a38", "authoritarian"),
    "aden":             ("Британский Аден", "uk", "Протекторат", "#d64550", "democracy"),
    "kuwait":           ("Кувейт", "uk", "Протекторат", "#d64550", "authoritarian"),
    "bahrain":          ("Бахрейн", "uk", "Протекторат", "#d64550", "authoritarian"),
    "qatar":            ("Катар", "uk", "Протекторат", "#d64550", "authoritarian"),
    "uae":              ("Договорный Оман", "uk", "Протекторат", "#d64550", "authoritarian"),
    "oman":             ("Маскат и Оман", "uk", "Протекторат", "#d64550", "authoritarian"),

    # Азия и Океания
    "china":            ("Китайская Республика", None, "Суверенная держава", "#c99726", "authoritarian"),
    "tibet":            ("Тибет", None, "Суверенная держава", "#3b4fa8", "theocracy"),
    "mongolia":         ("Монголия", None, "Суверенная держава", "#7c3f8c", "authoritarian"),
    "japan":            ("Японская империя", None, "Суверенная держава", "#d93838", "authoritarian"),
    "british_india":    ("Британская Индия", "uk", "Британский Радж", "#d64550", "democracy"),
    "ceylon":           ("Цейлон", "uk", "Колония", "#d64550", "democracy"),
    "nepal":            ("Непал", None, "Суверенная держава", "#35539c", "authoritarian"),
    "bhutan":           ("Бутан", None, "Суверенная держава", "#558c3a", "authoritarian"),
    "thailand":         ("Сиам", None, "Суверенная держава", "#2a7c6e", "authoritarian"),
    "french_indochina": ("Французский Индокитай", "france", "Колония", "#3568c9", "democracy"),
    "british_malaya":   ("Британская Малайя", "uk", "Колония", "#d64550", "democracy"),
    "dutch_east_indies":("Голландская Ост-Индия", "netherlands", "Колония", "#d97724", "democracy"),
    "port_timor":       ("Португальский Тимор", "portugal", "Колония", "#2a7b50", "democracy"),
    "philippines":      ("Филиппины", "usa", "Протекторат", "#2b6cb0", "democracy"),
    "german_new_guinea":("Германская Новая Гвинея", "german_empire", "Колония", "#4d576b", "authoritarian"),
    "papua_territory":  ("Территория Папуа", "uk", "Колония (Австралия)", "#d64550", "democracy"),
    "australia":        ("Австралия", "uk", "Доминион", "#d64550", "democracy"),
    "new_zealand":      ("Новая Зеландия", "uk", "Доминион", "#d64550", "democracy"),
    "new_caledonia":    ("Новая Каледония", "france", "Колония", "#3568c9", "democracy"),
    "fiji":             ("Фиджи", "uk", "Колония", "#d64550", "democracy"),
    "solomon_islands":  ("Соломоновы О-ва", "uk", "Колония", "#d64550", "democracy"),
    "vanuatu":          ("Новые Гебриды", "uk", "Кондоминиум", "#d64550", "democracy"),

    # Африка 1914 (независимы: Абиссиния и Либерия)
    "ethiopia":         ("Абиссиния", None, "Суверенная держава", "#8c633a", "authoritarian"),
    "liberia":          ("Либерия", None, "Суверенная держава", "#4b7b9c", "democracy"),
    "egypt":            ("Египет", "uk", "Протекторат", "#d64550", "democracy"),
    "anglo_sudan":      ("Англо-Египетский Судан", "uk", "Кондоминиум", "#d64550", "democracy"),
    "south_africa":     ("Южно-Африканский Союз", "uk", "Доминион", "#d64550", "democracy"),
    "n_rhodesia":       ("Северная Родезия", "uk", "Протекторат", "#d64550", "democracy"),
    "s_rhodesia":       ("Южная Родезия", "uk", "Колония", "#d64550", "democracy"),
    "kenya":            ("Британская Восточная Африка", "uk", "Протекторат", "#d64550", "democracy"),
    "uganda":           ("Уганда", "uk", "Протекторат", "#d64550", "democracy"),
    "malawi":           ("Ньясаленд", "uk", "Протекторат", "#d64550", "democracy"),
    "botswana":         ("Бечуаналенд", "uk", "Протекторат", "#d64550", "democracy"),
    "nigeria":          ("Нигерия", "uk", "Колония", "#d64550", "democracy"),
    "ghana":            ("Золотой Берег", "uk", "Колония", "#d64550", "democracy"),
    "sierra_leone":     ("Сьерра-Леоне", "uk", "Колония", "#d64550", "democracy"),
    "gambia":           ("Гамбия", "uk", "Колония", "#d64550", "democracy"),
    "somaliland":       ("Британский Сомалиленд", "uk", "Протекторат", "#d64550", "democracy"),
    "french_morocco":   ("Французское Марокко", "france", "Протекторат", "#3568c9", "democracy"),
    "algeria":          ("Алжир", "france", "Колония", "#3568c9", "democracy"),
    "tunisia":          ("Тунис", "france", "Протекторат", "#3568c9", "democracy"),
    "french_wa":        ("Французская Западная Африка", "france", "Колония", "#3568c9", "democracy"),
    "french_ea":        ("Французская Экваториальная Африка", "france", "Колония", "#3568c9", "democracy"),
    "madagascar":       ("Мадагаскар", "france", "Колония", "#3568c9", "democracy"),
    "djibouti":         ("Французский берег Сомали", "france", "Колония", "#3568c9", "democracy"),
    "german_ea":        ("Германская Восточная Африка", "german_empire", "Колония", "#4d576b", "authoritarian"),
    "german_swa":       ("Германская Юго-Западная Африка", "german_empire", "Колония", "#4d576b", "authoritarian"),
    "german_cameroon":  ("Германский Камерун", "german_empire", "Колония", "#4d576b", "authoritarian"),
    "german_togo":      ("Германское Того", "german_empire", "Колония", "#4d576b", "authoritarian"),
    "belgian_congo":    ("Бельгийское Конго", "belgium", "Колония", "#b89c2e", "democracy"),
    "angola":           ("Португальская Ангола", "portugal", "Колония", "#2a7b50", "democracy"),
    "mozambique":       ("Португальский Мозамбик", "portugal", "Колония", "#2a7b50", "democracy"),
    "guinea_bissau":    ("Португальская Гвинея", "portugal", "Колония", "#2a7b50", "democracy"),
    "libya":            ("Итальянская Ливия", "italy", "Колония", "#2e8b57", "authoritarian"),
    "eritrea":          ("Итальянская Эритрея", "italy", "Колония", "#2e8b57", "authoritarian"),
    "somalia":          ("Итальянское Сомали", "italy", "Колония", "#2e8b57", "authoritarian"),
    "spanish_sahara":   ("Испанская Сахара", "spain", "Колония", "#d4a62a", "authoritarian"),
    "spanish_morocco":  ("Испанское Марокко", "spain", "Протекторат", "#d4a62a", "authoritarian"),
    "spanish_guinea":   ("Испанская Гвинея", "spain", "Колония", "#d4a62a", "authoritarian"),

    # Америка
    "usa":              ("США", None, "Суверенная держава", "#2b6cb0", "democracy"),
    "canada":           ("Канада", "uk", "Доминион", "#d64550", "democracy"),
    "mexico":           ("Мексика", None, "Суверенная держава", "#367d4f", "authoritarian"),
    "brazil":           ("Бразилия", None, "Суверенная держава", "#2c8249", "democracy"),
    "argentina":        ("Аргентина", None, "Суверенная держава", "#5b9bd5", "democracy"),
    "chile":            ("Чили", None, "Суверенная держава", "#2e8b7a", "democracy"),
    "peru":             ("Перу", None, "Суверенная держава", "#9c563a", "authoritarian"),
    "colombia":         ("Колумбия", None, "Суверенная держава", "#3a8c8c", "democracy"),
    "venezuela":        ("Венесуэла", None, "Суверенная держава", "#3a9c6e", "authoritarian"),
    "bolivia":          ("Боливия", None, "Суверенная держава", "#3a6e8c", "authoritarian"),
    "paraguay":         ("Парагвай", None, "Суверенная держава", "#8c5c3a", "authoritarian"),
    "uruguay":          ("Уругвай", None, "Суверенная держава", "#6e4b9c", "democracy"),
    "ecuador":          ("Эквадор", None, "Суверенная держава", "#9c7a3a", "authoritarian"),
    "cuba":             ("Куба", None, "Суверенная держава", "#3a7a8c", "democracy"),
    "haiti":            ("Гаити", None, "Суверенная держава", "#6e3a5c", "authoritarian"),
    "dominican_rep":    ("Доминикана", None, "Суверенная держава", "#3a5c8c", "authoritarian"),
    "guatemala":        ("Гватемала", None, "Суверенная держава", "#7a8c3a", "authoritarian"),
    "honduras":         ("Гондурас", None, "Суверенная держава", "#3a638c", "authoritarian"),
    "el_salvador":      ("Сальвадор", None, "Суверенная держава", "#8c3a5c", "authoritarian"),
    "nicaragua":        ("Никарагуа", None, "Суверенная держава", "#8c3a43", "authoritarian"),
    "costa_rica":       ("Коста-Рика", None, "Суверенная держава", "#3a7a8c", "democracy"),
    "panama":           ("Панама", None, "Суверенная держава", "#633a8c", "democracy"),
    "guyana":           ("Британская Гвиана", "uk", "Колония", "#d64550", "democracy"),
    "suriname":         ("Нидерландская Гвиана", "netherlands", "Колония", "#d97724", "democracy"),
    "fr_guiana":        ("Французская Гвиана", "france", "Колония", "#3568c9", "democracy"),
    "belize":           ("Британский Гондурас", "uk", "Колония", "#d64550", "democracy"),
    "jamaica":          ("Ямайка", "uk", "Колония", "#d64550", "democracy"),
    "bahamas":          ("Багамы", "uk", "Колония", "#d64550", "democracy"),
    "trinidad":         ("Тринидад и Тобаго", "uk", "Колония", "#d64550", "democracy"),
    "falklands":        ("Фолклендские о-ва", "uk", "Колония", "#d64550", "democracy"),
    "puerto_rico":      ("Пуэрто-Рико", "usa", "Территория", "#2b6cb0", "democracy"),
}

# Прямое соответствие целых современных стран (ADM0_A3) -> держава 1914
SIMPLE_ADM0_MAP = {
    # Российская империя
    "FIN": "russian_empire", "EST": "russian_empire", "LVA": "russian_empire",
    "BLR": "russian_empire", "MDA": "russian_empire", "GEO": "russian_empire",
    "ARM": "russian_empire", "AZE": "russian_empire", "KAZ": "russian_empire",
    "UZB": "russian_empire", "TKM": "russian_empire", "KGZ": "russian_empire",
    "TJK": "russian_empire", "KAB": "russian_empire",
    # Германия и Австро-Венгрия
    "DEU": "german_empire",
    "AUT": "austria_hungary", "HUN": "austria_hungary", "CZE": "austria_hungary",
    "SVK": "austria_hungary", "SVN": "austria_hungary", "HRV": "austria_hungary",
    "BIH": "austria_hungary",
    # Балканы и Западная Европа
    "KOS": "serbia", "XKX": "serbia", "MKD": "serbia",
    "MNE": "montenegro", "ALB": "albania",
    "GBR": "uk", "IRL": "uk", "GIB": "uk", "GGY": "uk", "JEY": "uk", "IMN": "uk",
    "CYP": "cyprus", "CYN": "cyprus", "CNM": "cyprus", "WSB": "cyprus", "ESB": "cyprus",
    "MLT": "malta",
    "ESP": "spain", "PRT": "portugal", "NLD": "netherlands", "BEL": "belgium",
    "CHE": "switzerland", "SWE": "sweden", "NOR": "norway",
    "FRO": "denmark", "ISL": "iceland", "GRL": "greenland",
    "LUX": "luxembourg", "AND": "andorra", "LIE": "liechtenstein",
    "MCO": "monaco", "SMR": "san_marino", "VAT": "italy",
    # Ближний Восток
    "SYR": "ottoman_empire", "LBN": "ottoman_empire", "ISR": "ottoman_empire",
    "PSE": "ottoman_empire", "PSX": "ottoman_empire", "JOR": "ottoman_empire",
    "IRQ": "ottoman_empire",
    "IRN": "iran", "AFG": "afghanistan",
    "KWT": "kuwait", "BHR": "bahrain", "QAT": "qatar", "ARE": "uae", "OMN": "oman",
    # Азия и Океания
    "MNG": "mongolia",
    "JPN": "japan", "KOR": "japan", "PRK": "japan", "TWN": "japan",
    "IND": "british_india", "PAK": "british_india", "BGD": "british_india",
    "MMR": "british_india", "KAS": "british_india",
    "LKA": "ceylon", "NPL": "nepal", "BTN": "bhutan", "THA": "thailand",
    "VNM": "french_indochina", "LAO": "french_indochina", "KHM": "french_indochina",
    "MYS": "british_malaya", "SGP": "british_malaya", "BRN": "british_malaya",
    "IDN": "dutch_east_indies", "TLS": "port_timor", "PHL": "philippines",
    "HKG": "uk", "MAC": "portugal",
    "AUS": "australia", "NZL": "new_zealand", "NCL": "new_caledonia",
    "FJI": "fiji", "SLB": "solomon_islands", "VUT": "vanuatu",
    # Африка
    "ETH": "ethiopia", "LBR": "liberia",
    "EGY": "egypt", "SDN": "anglo_sudan", "SSD": "anglo_sudan", "SDS": "anglo_sudan",
    "ZAF": "south_africa", "LSO": "south_africa", "SWZ": "south_africa",
    "ZMB": "n_rhodesia", "ZWE": "s_rhodesia", "KEN": "kenya", "UGA": "uganda",
    "MWI": "malawi", "BWA": "botswana", "NGA": "nigeria", "GHA": "ghana",
    "SLE": "sierra_leone", "GMB": "gambia", "SOL": "somaliland",
    "DZA": "algeria", "TUN": "tunisia", "MDG": "madagascar", "DJI": "djibouti",
    "MRT": "french_wa", "MLI": "french_wa", "NER": "french_wa", "SEN": "french_wa",
    "GIN": "french_wa", "CIV": "french_wa", "BFA": "french_wa", "BEN": "french_wa",
    "TCD": "french_ea", "CAF": "french_ea", "COG": "french_ea", "GAB": "french_ea",
    "TZA": "german_ea", "RWA": "german_ea", "BDI": "german_ea",
    "NAM": "german_swa", "CMR": "german_cameroon", "TGO": "german_togo",
    "COD": "belgian_congo",
    "AGO": "angola", "MOZ": "mozambique", "GNB": "guinea_bissau",
    "CPV": "portugal", "STP": "portugal",
    "LBY": "libya", "ERI": "eritrea", "SOM": "somalia",
    "ESH": "spanish_sahara", "SAH": "spanish_sahara", "GNQ": "spanish_guinea",
    # Америка
    "USA": "usa", "CAN": "canada", "MEX": "mexico", "BRA": "brazil",
    "ARG": "argentina", "CHL": "chile", "PER": "peru", "COL": "colombia",
    "VEN": "venezuela", "BOL": "bolivia", "PRY": "paraguay", "URY": "uruguay",
    "ECU": "ecuador", "CUB": "cuba", "HTI": "haiti", "DOM": "dominican_rep",
    "GTM": "guatemala", "HND": "honduras", "SLV": "el_salvador", "NIC": "nicaragua",
    "CRI": "costa_rica", "PAN": "panama",
    "GUY": "guyana", "SUR": "suriname", "GUF": "fr_guiana", "BLZ": "belize",
    "JAM": "jamaica", "BHS": "bahamas", "TTO": "trinidad", "FLK": "falklands",
    "PRI": "puerto_rico", "BRB": "uk", "LCA": "uk", "VCT": "uk", "GRD": "uk",
    "ATG": "uk", "DMA": "uk", "KNA": "uk", "CYM": "uk", "TCA": "uk", "BMU": "uk",
    "VGB": "uk", "AIA": "uk", "MSR": "uk", "VIR": "denmark",
}

# Якоря подписей (долгота, широта)
LABEL_ANCHORS = {
    "russian_empire": [62.0, 57.5],
    "tuva": [94.5, 51.6],
    "german_empire": [12.5, 51.8],
    "austria_hungary": [18.5, 47.4],
    "ottoman_empire": [36.0, 38.5],
    "uk": [-2.2, 54.0],
    "france": [2.2, 46.6],
    "italy": [12.6, 42.8],
    "spain": [-3.7, 40.3],
    "denmark": [9.6, 56.1],
    "norway": [9.5, 61.5],
    "sweden": [15.5, 62.0],
    "romania": [25.8, 45.1],
    "bulgaria": [25.3, 42.5],
    "serbia": [21.1, 43.2],
    "greece": [22.2, 39.2],
    "iran": [53.5, 32.5],
    "afghanistan": [66.0, 33.8],
    "nejd": [46.5, 23.0],
    "jabal_shammar": [41.5, 27.8],
    "aden": [48.2, 15.2],
    "china": [109.0, 34.0],
    "tibet": [88.5, 31.4],
    "mongolia": [103.5, 46.8],
    "japan": [138.2, 36.3],
    "british_india": [79.0, 22.5],
    "french_indochina": [105.0, 15.8],
    "thailand": [101.2, 15.2],
    "dutch_east_indies": [114.0, -2.5],
    "usa": [-98.5, 39.2],
    "canada": [-104.0, 56.5],
    "brazil": [-52.0, -10.5],
    "argentina": [-64.5, -35.0],
    "australia": [134.0, -25.0],
    "egypt": [29.8, 26.8],
    "anglo_sudan": [30.2, 14.5],
    "libya": [17.5, 27.2],
    "algeria": [2.8, 28.2],
    "tunisia": [9.5, 34.0],
    "french_morocco": [-6.2, 31.8],
    "spanish_sahara": [-13.2, 24.2],
    "french_wa": [-2.5, 16.5],
    "french_ea": [18.5, 8.5],
    "belgian_congo": [23.5, -2.5],
    "south_africa": [24.5, -29.0],
    "ethiopia": [39.5, 8.8],
    "german_ea": [34.5, -5.8],
    "german_swa": [17.2, -22.2],
    "german_cameroon": [12.5, 5.5],
}

# 18 исторических губерний / краёв Российской империи
GOV_NAMES = {
    "g_fin": "Великое княжество Финляндское",
    "g_pol": "Привислинский край",
    "g_bal": "Остзейские губернии",
    "g_nw":  "Северо-Западный край",
    "g_mal": "Малороссийские губернии",
    "g_nov": "Новороссия и Бессарабия",
    "g_cau": "Кавказское наместничество",
    "g_spb": "С.-Петербургская и Северные губ.",
    "g_msk": "Московская и Центральные губ.",
    "g_vol": "Поволжье",
    "g_url": "Уральские губернии",
    "g_stp": "Степной край",
    "g_trk": "Туркестанский край",
    "g_wsb": "Западная Сибирь",
    "g_irk": "Енисейская и Иркутская губ.",
    "g_yak": "Якутская область",
    "g_pri": "Забайкалье и Приамурский край",
    "g_kam": "Камчатская область",
}


# ================= ТОЧНЫЕ ПРАВИЛА РАЗДЕЛА СПОРНЫХ СТРАН В 1914 =================

POL_GER_ISO = {"PL-ZP", "PL-PM", "PL-WN", "PL-LB", "PL-WP", "PL-KP", "PL-DS", "PL-OP"}
POL_GER_KW = ("zachodniopomorsk", "west pomeranian", "pomorsk", "pomeranian", "warminsk", "warmian",
              "lubusk", "lubusz", "wielkopolsk", "greater poland", "kujawsk", "kuyavian",
              "dolnoslask", "lower siles", "opolsk", "opole")
POL_AH_ISO = {"PL-MA", "PL-PK"}
POL_AH_KW = ("malopolsk", "lesser poland", "podkarpack", "subcarpath")
POL_RU_ISO = {"PL-PD", "PL-MZ", "PL-LD", "PL-LU", "PL-SK"}
POL_RU_KW = ("podlask", "mazowieck", "masovian", "lodzk", "lodz", "lubelsk", "lublin", "swietokrzysk")

UKR_AH_ISO = {"UA-46", "UA-26", "UA-61", "UA-77", "UA-21"}
UKR_AH_KW = ("lviv", "l'viv", "ivano", "ternopil", "chernivts", "zakarpatt", "transcarpath")
UKR_NOV_ISO = {"UA-51", "UA-48", "UA-65", "UA-23", "UA-12", "UA-14", "UA-09", "UA-43", "UA-40"}
UKR_NOV_KW = ("odess", "odesa", "mykola", "nikolay", "kherson", "zaporizh", "dnipropetr",
              "donets", "luhans", "crimea", "krym", "sevastopol")

ROU_AH_ISO = {"RO-AB", "RO-AR", "RO-BH", "RO-BN", "RO-BV", "RO-CS", "RO-CJ", "RO-CV",
              "RO-HR", "RO-HD", "RO-MM", "RO-MS", "RO-SJ", "RO-SM", "RO-SB", "RO-TM", "RO-SV"}
ROU_AH_KW = ("alba", "arad", "bihor", "bistrita", "brasov", "caras", "cluj", "covasna",
             "harghita", "hunedoara", "maramures", "mures", "salaj", "satu mare", "sibiu", "timis", "suceava")

SRB_AH_ISO = {"RS-01", "RS-02", "RS-03", "RS-04", "RS-05", "RS-06", "RS-07"}
SRB_AH_KW = ("back", "banat", "srem", "vojvod")

ITA_AH_ISO = {"IT-BZ", "IT-TN", "IT-TS", "IT-GO"}
ITA_AH_KW = ("bolzano", "bozen", "sudtirol", "alto adige", "trento", "trentin", "trieste", "gorizia")

TUR_RU_ISO = {"TR-36", "TR-75", "TR-08", "TR-76"}
TUR_RU_KW = ("kars", "ardahan", "artvin", "igdir")

SAU_OTT_ISO = {"SA-07", "SA-03", "SA-02", "SA-11", "SA-14", "SA-09"}
SAU_OTT_KW = ("tabuk", "madinah", "medina", "makkah", "mecca", "bahah", "baha", "asir", "jizan", "jazan")
SAU_JAB_ISO = {"SA-12", "SA-08", "SA-06"}
SAU_JAB_KW = ("jawf", "jouf", "hudud", "northern borders", "hail", "ha'il")

YEM_ADEN_ISO = {"YE-AD", "YE-LA", "YE-AB", "YE-SH", "YE-HD", "YE-MR", "YE-SU"}
YEM_ADEN_KW = ("adan", "aden", "lahij", "lahj", "abyan", "shabw", "hadram", "hadhram", "mahra", "socotra", "suqutra")

# Маски для редких случаев, когда в 1914 году резалась сама современная область
MASK_NORTH_SCHLESWIG = Polygon([
    (7.8, 54.70), (10.15, 54.70), (10.15, 55.02), (9.78, 55.28),
    (9.45, 55.44), (8.92, 55.38), (8.55, 55.28), (7.8, 55.28), (7.8, 54.70)
])
MASK_MEMEL = Polygon([
    (20.4, 55.00), (22.65, 55.00), (22.65, 55.25), (21.62, 55.55),
    (21.25, 55.92), (20.4, 55.92), (20.4, 55.00)
])
MASK_WEST_THRACE = Polygon([
    (24.72, 40.70), (26.75, 40.70), (26.75, 41.85), (24.55, 41.85),
    (24.78, 41.25), (24.72, 40.70)
])
MASK_DODECANESE = box(26.18, 35.20, 28.50, 37.65)
MASK_GERMAN_NG = Polygon([
    (140.5, 1.0), (160.0, 1.0), (160.0, -7.2), (148.0, -8.0),
    (147.0, -8.0), (144.0, -6.0), (141.0, -5.0), (140.5, -5.0), (140.5, 1.0)
])
MASK_SPANISH_MOROCCO = Polygon([
    (-6.3, 35.02), (-2.2, 35.02), (-2.2, 36.1), (-6.3, 36.1), (-6.3, 35.02)
])
MASK_SOUTH_SAKH = box(140.5, 44.0, 145.6, 50.0)
MASK_KURILS = box(145.6, 43.0, 158.0, 52.0)


def rus_governorate(iso, name_n, cx, cy):
    if any(k in name_n for k in ("crimea", "krym", "sevastopol")):
        return "g_nov"
    if iso in ("RU-SMO", "RU-PSK") or any(k in name_n for k in ("smolensk", "pskov")):
        return "g_nw"
    if iso in ("RU-LEN", "RU-SPE", "RU-NGR", "RU-KR", "RU-MUR", "RU-ARK", "RU-VLG", "RU-KO", "RU-NEN") or any(
        k in name_n for k in ("leningrad", "petersburg", "novgorod", "karelia", "murmansk", "arkhangel", "vologda", "komi", "nenets")
    ):
        if "nizhny" not in name_n and "nizhegorod" not in name_n:
            return "g_spb"
    if iso in ("RU-KDA", "RU-STA", "RU-AD", "RU-KC", "RU-KB", "RU-SE", "RU-IN", "RU-CE", "RU-DA") or any(
        k in name_n for k in ("krasnodar", "stavropol", "adyge", "karachay", "kabardin", "ossetia", "ingush", "chech", "dagestan")
    ):
        return "g_cau"
    if iso in ("RU-PER", "RU-SVE", "RU-CHE", "RU-KGN", "RU-BA", "RU-UD", "RU-ORE") or any(
        k in name_n for k in ("perm", "sverdlovsk", "chelyabinsk", "kurgan", "bashkort", "udmurt", "orenburg")
    ):
        return "g_url"
    if iso in ("RU-KIR", "RU-ME", "RU-CU", "RU-TA", "RU-ULY", "RU-PNZ", "RU-SAM", "RU-SAR", "RU-VGG", "RU-AST", "RU-KL", "RU-ROS") or any(
        k in name_n for k in ("kirov", "mariy", "mari el", "chuvash", "tatarstan", "ulyanovsk", "penza", "samara", "saratov", "volgograd", "astrakhan", "kalmyk", "rostov")
    ):
        return "g_vol"
    if iso in ("RU-TYU", "RU-KHM", "RU-YAN", "RU-OMS", "RU-TOM", "RU-NVS", "RU-KEM", "RU-ALT", "RU-AL") or any(
        k in name_n for k in ("tyumen", "khanty", "yamal", "omsk", "tomsk", "novosibirsk", "kemerovo", "altay", "altai")
    ):
        return "g_wsb"
    if iso in ("RU-KYA", "RU-KK", "RU-IRK") or any(k in name_n for k in ("krasnoyarsk", "khakass", "irkutsk")):
        return "g_irk"
    if iso == "RU-SA" or any(k in name_n for k in ("sakha", "yakut")):
        return "g_yak"
    if iso in ("RU-BU", "RU-ZAB", "RU-AMU", "RU-YEV", "RU-KHA", "RU-PRI", "RU-SAK") or any(
        k in name_n for k in ("buryat", "zabaykal", "chita", "amur", "jewish", "yevrey", "khabarovsk", "primor", "sakhalin")
    ):
        return "g_pri"
    if iso in ("RU-KAM", "RU-MAG", "RU-CHU") or any(k in name_n for k in ("kamchat", "magadan", "chukot")):
        return "g_kam"
    if cx < 44.0:
        return "g_msk"
    if cx < 54.0:
        return "g_vol"
    if cx < 64.0:
        return "g_url"
    if cx < 88.0:
        return "g_wsb"
    if cx < 114.0:
        return "g_irk"
    if cy > 58.0 and cx < 148.0:
        return "g_yak"
    if cx >= 148.0:
        return "g_kam"
    return "g_pri"


def route_feature_1914(geom, adm0, iso, name_n, region_n):
    """Возвращает список (state_id, gov_id_or_None, geometry)."""
    pt = geom.representative_point()
    cx, cy = pt.x, pt.y

    # 1. РОССИЯ (Калининград -> Германия, Тыва -> Урянхайский край, Юж. Сахалин + Курилы -> Япония)
    if adm0 == "RUS":
        if iso == "RU-KGD" or "kaliningrad" in name_n:
            return [("german_empire", None, geom)]
        if (iso == "RU-TY" or (("tuva" in name_n or "tyva" in name_n) and "tyumen" not in name_n)) and cx > 86.0 and cy < 55.0:
            return [("tuva", None, geom)]
        if iso == "RU-SAK" or "sakhalin" in name_n:
            res = []
            jp_part = safe_intersection(geom, safe_union([MASK_SOUTH_SAKH, MASK_KURILS]))
            ru_part = safe_difference(geom, safe_union([MASK_SOUTH_SAKH, MASK_KURILS]))
            if jp_part:
                res.append(("japan", None, jp_part))
            if ru_part:
                res.append(("russian_empire", "g_pri", ru_part))
            return res
        return [("russian_empire", rus_governorate(iso, name_n, cx, cy), geom)]

    # 2. ПОЛЬША (3-сторонний раздел: Германия, Австро-Венгрия, Царство Польское)
    if adm0 == "POL":
        is_sl = (iso == "PL-SL") or (("slask" in name_n or "siles" in name_n) and "dolno" not in name_n and "lower" not in name_n)
        if is_sl:
            res = []
            ah_part = safe_intersection(geom, box(17.5, 49.0, 20.5, 49.88))
            rem = safe_difference(geom, box(17.5, 49.0, 20.5, 49.88))
            if ah_part:
                res.append(("austria_hungary", None, ah_part))
            if rem:
                ger_part = safe_intersection(rem, box(17.5, 49.88, 19.05, 51.5))
                ru_part = safe_difference(rem, box(17.5, 49.88, 19.05, 51.5))
                if ger_part:
                    res.append(("german_empire", None, ger_part))
                if ru_part:
                    res.append(("russian_empire", "g_pol", ru_part))
            return res
        if iso in POL_GER_ISO or any(k in name_n for k in POL_GER_KW):
            return [("german_empire", None, geom)]
        if iso in POL_AH_ISO or any(k in name_n for k in POL_AH_KW):
            return [("austria_hungary", None, geom)]
        if iso in POL_RU_ISO or any(k in name_n for k in POL_RU_KW):
            return [("russian_empire", "g_pol", geom)]
        if cy < 50.3 and cx > 19.0:
            return [("austria_hungary", None, geom)]
        if cx < 18.6:
            return [("german_empire", None, geom)]
        return [("russian_empire", "g_pol", geom)]

    # 3. ЛИТВА (Мемель -> Германия, остальная Литва -> Россия)
    if adm0 == "LTU":
        res = []
        mem = safe_intersection(geom, MASK_MEMEL)
        ru = safe_difference(geom, MASK_MEMEL)
        if mem:
            res.append(("german_empire", None, mem))
        if ru:
            res.append(("russian_empire", "g_bal", ru))
        return res

    # 4. УКРАИНА (Галиция, Буковина, Закарпатье -> Австро-Венгрия; остальное -> Россия)
    if adm0 == "UKR":
        if iso in UKR_AH_ISO or any(k in name_n for k in UKR_AH_KW) or (cx < 26.2 and cy < 50.25):
            return [("austria_hungary", None, geom)]
        gov = "g_nov" if (iso in UKR_NOV_ISO or any(k in name_n for k in UKR_NOV_KW) or cy < 48.2) else "g_mal"
        return [("russian_empire", gov, geom)]

    # 5. РУМЫНИЯ (Трансильвания, Банат, Буковина -> Австро-Венгрия; Валахия и Молдова -> Румыния; Бессарабия в MDA -> Россия!)
    if adm0 == "ROU":
        if iso in ROU_AH_ISO or any(k in name_n for k in ROU_AH_KW):
            return [("austria_hungary", None, geom)]
        return [("romania", None, geom)]

    # 6. БОЛГАРИЯ (Южная Добруджа -> Румыния по Бухарестскому миру 1913; остальное -> Болгария)
    if adm0 == "BGR":
        if iso in ("BG-08", "BG-19") or any(k in name_n for k in ("dobrich", "silistra")):
            return [("romania", None, geom)]
        return [("bulgaria", None, geom)]

    # 7. СЕРБИЯ (Воеводина -> Австро-Венгрия; остальное -> Сербия)
    if adm0 == "SRB":
        if iso in SRB_AH_ISO or any(k in name_n for k in SRB_AH_KW) or cy > 44.88:
            return [("austria_hungary", None, geom)]
        return [("serbia", None, geom)]

    # 8. ИТАЛИЯ (Южный Тироль/Трентино, Триест, Гориция -> Австро-Венгрия)
    if adm0 == "ITA":
        if iso in ITA_AH_ISO or any(k in name_n for k in ITA_AH_KW):
            return [("austria_hungary", None, geom)]
        return [("italy", None, geom)]

    # 9. ФРАНЦИЯ (Эльзас-Лотарингия -> Германия; Гвиана отдельно)
    if adm0 == "FRA":
        if cx < -20.0 and cy < 10.0:
            return [("fr_guiana", None, geom)]
        if "meurthe" in name_n or iso == "FR-54":
            return [("france", None, geom)]
        if iso in ("FR-67", "FR-68", "FR-57") or any(k in name_n for k in ("bas-rhin", "haut-rhin", "moselle")):
            return [("german_empire", None, geom)]
        return [("france", None, geom)]

    # 10. ДАНИЯ (Северный Шлезвиг -> Германия; остальная Дания и Фюн -> Дания)
    if adm0 == "DNK":
        res = []
        ger = safe_intersection(geom, MASK_NORTH_SCHLESWIG)
        dnk = safe_difference(geom, MASK_NORTH_SCHLESWIG)
        if ger:
            res.append(("german_empire", None, ger))
        if dnk:
            res.append(("denmark", None, dnk))
        return res

    # 11. ГРЕЦИЯ (Западная Фракия -> Болгария; Додеканес -> Италия; остальное -> Греция)
    if adm0 == "GRC":
        res = []
        bg = safe_intersection(geom, MASK_WEST_THRACE)
        rem = safe_difference(geom, MASK_WEST_THRACE)
        if bg:
            res.append(("bulgaria", None, bg))
        if rem:
            it = safe_intersection(rem, MASK_DODECANESE)
            gr = safe_difference(rem, MASK_DODECANESE)
            if it:
                res.append(("italy", None, it))
            if gr:
                res.append(("greece", None, gr))
        return res

    # 12. ТУРЦИЯ (Карс, Ардаган, Артвин, Ыгдыр -> Россия; Стамбул и Вост. Фракия -> строго Османская империя!)
    if adm0 == "TUR":
        if iso in TUR_RU_ISO or any(k in name_n for k in TUR_RU_KW):
            return [("russian_empire", "g_cau", geom)]
        return [("ottoman_empire", None, geom)]

    # 13. САУДОВСКАЯ АРАВИЯ (Хиджаз/Асир -> Османы; Джебель-Шаммар; Неджд)
    if adm0 == "SAU":
        if iso in SAU_OTT_ISO or any(k in name_n for k in SAU_OTT_KW):
            return [("ottoman_empire", None, geom)]
        if iso in SAU_JAB_ISO or any(k in name_n for k in SAU_JAB_KW):
            return [("jabal_shammar", None, geom)]
        if cx < 42.5 and cy < 29.5:
            return [("ottoman_empire", None, geom)]
        if cy >= 26.8 and cx < 44.5:
            return [("jabal_shammar", None, geom)]
        return [("nejd", None, geom)]

    # 14. ЙЕМЕН (Южный Йемен -> Британский Аден; Северный Йемен -> Османы)
    if adm0 == "YEM":
        if iso in YEM_ADEN_ISO or any(k in name_n for k in YEM_ADEN_KW) or cx > 45.3 or (cy < 13.45 and cx > 44.3):
            return [("aden", None, geom)]
        return [("ottoman_empire", None, geom)]

    # 15. КИТАЙ (Тибет Xizang -> Тибет; остальное -> Китайская Республика)
    if adm0 == "CHN":
        if iso in ("CN-54", "CN-XZ") or "xizang" in name_n or "tibet" in name_n:
            return [("tibet", None, geom)]
        return [("china", None, geom)]

    # 16. ПАПУА — НОВАЯ ГВИНЕЯ (Германская Новая Гвинея / Территория Папуа)
    if adm0 == "PNG":
        res = []
        ger = safe_intersection(geom, MASK_GERMAN_NG)
        ukp = safe_difference(geom, MASK_GERMAN_NG)
        if ger:
            res.append(("german_new_guinea", None, ger))
        if ukp:
            res.append(("papua_territory", None, ukp))
        return res

    # 17. МАРОККО (Испанская Сахара < 27.67°N; Испанское Марокко на севере; Французское Марокко)
    if adm0 == "MAR":
        res = []
        sah_box = box(-20.0, 20.0, -7.0, 27.67)
        sah = safe_intersection(geom, sah_box)
        rem = safe_difference(geom, sah_box)
        if sah:
            res.append(("spanish_sahara", None, sah))
        if rem:
            sm = safe_intersection(rem, MASK_SPANISH_MOROCCO)
            fm = safe_difference(rem, MASK_SPANISH_MOROCCO)
            if sm:
                res.append(("spanish_morocco", None, sm))
            if fm:
                res.append(("french_morocco", None, fm))
        return res

    # 18. ВСЕ ОСТАЛЬНЫЕ СТРАНЫ (целиком)
    st = SIMPLE_ADM0_MAP.get(adm0)
    if st:
        gov = None
        if st == "russian_empire":
            if adm0 == "FIN":
                gov = "g_fin"
            elif adm0 in ("EST", "LVA"):
                gov = "g_bal"
            elif adm0 == "BLR":
                gov = "g_nw"
            elif adm0 == "MDA":
                gov = "g_nov"
            elif adm0 in ("GEO", "ARM", "AZE"):
                gov = "g_cau"
            elif adm0 in ("KAZ", "KAB"):
                gov = "g_stp"
            elif adm0 in ("UZB", "TKM", "KGZ", "TJK"):
                gov = "g_trk"
        return [(st, gov, geom)]
    return []


def build_1914_from_collections(adm1_fc, adm0_fc, out_path="www/map-1914.json"):
    state_geoms = defaultdict(list)
    gov_geoms = defaultdict(list)
    seen_adm0 = set()

    for feat in adm1_fc.get("features", []):
        props = feat.get("properties") or {}
        adm0 = (props.get("adm0_a3") or props.get("ADM0_A3") or "").upper().strip()
        if not adm0 or adm0 in SKIP_ADM0:
            continue
        seen_adm0.add(adm0)
        g = clean_geom(shape(feat["geometry"])) if feat.get("geometry") else None
        if g is None:
            continue
        g = fix_antimeridian(g, adm0)
        iso = (props.get("iso_3166_2") or "").upper().strip()
        name_n = norm(props.get("name") or props.get("name_en") or "")
        region_n = norm(props.get("region") or "")
        for st_id, gov_id, sg in route_feature_1914(g, adm0, iso, name_n, region_n):
            if sg is not None and not sg.is_empty:
                state_geoms[st_id].append(sg)
                if gov_id:
                    gov_geoms[gov_id].append(sg)

    # Добираем из Admin-0 микрогосударства и страны, отсутствующие в Admin-1
    added_from_adm0 = set()
    for feat in adm0_fc.get("features", []):
        props = feat.get("properties") or {}
        adm0 = (props.get("ADM0_A3") or props.get("adm0_a3") or props.get("ISO_A3") or "").upper().strip()
        if not adm0 or adm0 in SKIP_ADM0 or adm0 in seen_adm0:
            continue
        g = clean_geom(shape(feat["geometry"])) if feat.get("geometry") else None
        if g is None:
            continue
        g = fix_antimeridian(g, adm0)
        routed = route_feature_1914(g, adm0, "", norm(props.get("ADMIN") or props.get("NAME") or ""), "")
        if routed:
            added_from_adm0.add(adm0)
            for st_id, gov_id, sg in routed:
                if sg is not None and not sg.is_empty:
                    state_geoms[st_id].append(sg)
                    if gov_id:
                        gov_geoms[gov_id].append(sg)

    print(f"[map-1914] Admin-1 стран: {len(seen_adm0)}, добрано из Admin-0: {len(added_from_adm0)}", flush=True)

    states_out = []
    for st_id, g_list in sorted(state_geoms.items()):
        meta = STATE_META.get(st_id)
        if not meta:
            continue
        name_ru, overlord, status, color, ideology = meta
        merged = clean_geom(safe_union(g_list))
        if merged is None:
            continue
        merged = clip_lat(merged)
        merged = fill_tiny_holes(merged, 0.015)
        merged = drop_slivers(merged, 0.0025)
        # Упрощаем с сохранением топологии — быстро, гладко и без чёрных дыр
        tol = 0.025 if merged.area > 2.0 else 0.010
        merged = clean_geom(merged.simplify(tol, preserve_topology=True))
        if merged is None:
            continue
        rings = geom_to_rings(merged, decimals=3)
        if not rings:
            continue
        area = round(merged.area, 3)
        if st_id in LABEL_ANCHORS:
            lx, ly = LABEL_ANCHORS[st_id]
        else:
            main_poly = max(iter_polys(merged), key=lambda p: p.area)
            rp = main_poly.representative_point()
            lx, ly = round(rp.x, 3), round(rp.y, 3)
        minx, miny, maxx, maxy = merged.bounds
        states_out.append({
            "id": st_id,
            "name": name_ru,
            "overlord": overlord,
            "status": status,
            "color": color,
            "ideology": ideology,
            "area": area,
            "label": [lx, ly],
            "bbox": [round(minx, 2), round(miny, 2), round(maxx, 2), round(maxy, 2)],
            "polys": rings,
        })

    govs_out = []
    for gov_id, g_list in sorted(gov_geoms.items()):
        merged = clean_geom(safe_union(g_list))
        if merged is None:
            continue
        merged = clip_lat(merged)
        merged = fill_tiny_holes(merged, 0.02)
        merged = drop_slivers(merged, 0.01)
        merged = clean_geom(merged.simplify(0.035, preserve_topology=True))
        if merged is None:
            continue
        rings = geom_to_rings(merged, decimals=2)
        if not rings:
            continue
        main_poly = max(iter_polys(merged), key=lambda p: p.area)
        rp = main_poly.representative_point()
        minx, miny, maxx, maxy = merged.bounds
        govs_out.append({
            "id": gov_id,
            "name": GOV_NAMES.get(gov_id, gov_id),
            "label": [round(rp.x, 2), round(rp.y, 2)],
            "bbox": [round(minx, 2), round(miny, 2), round(maxx, 2), round(maxy, 2)],
            "polys": rings,
        })

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    payload = {
        "era": "1914",
        "title": "1914 — Канун Великой войны",
        "states": states_out,
        "govs": govs_out,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    size_kb = os.path.getsize(out_path) / 1024.0
    print(f"[map-1914] Готово! Держав: {len(states_out)}, губерний РИ: {len(govs_out)}, файл: {out_path} ({size_kb:.1f} КБ)", flush=True)

    # Контрольная проверка ключевых империй
    present = {s["id"] for s in states_out}
    required = {"russian_empire", "german_empire", "austria_hungary", "ottoman_empire", "uk", "france",
                "italy", "romania", "bulgaria", "serbia", "greece", "tibet", "tuva", "china", "japan", "usa"}
    missing = required - present
    if missing:
        raise RuntimeError(f"Отсутствуют ключевые державы 1914: {missing}")
    return payload


def main():
    out_path = sys.argv[1] if len(sys.argv) > 1 else "www/map-1914.json"
    adm1 = download_json(ADMIN1_URLS, "Natural Earth 10m Admin-1")
    adm0 = download_json(ADMIN0_URLS, "Natural Earth 10m Admin-0")
    build_1914_from_collections(adm1, adm0, out_path)


if __name__ == "__main__":
    main()
