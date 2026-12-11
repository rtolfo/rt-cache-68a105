#!/usr/bin/env python3
import datetime as dt
import bisect
import difflib
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
CHANNELS_FILE = ROOT / "config" / "channels.json"
OUT_FILE = ROOT / "data" / "payload.xml"
CLARO_MEUGUIA_OUT_FILE = ROOT / "data" / "payload-claro-meuguia.xml"
VIVO_OUT_FILE = ROOT / "data" / "payload-vivo.xml"
VIVO_SOURCE_FILE = Path(os.environ.get("VIVO_SOURCE_FILE", "/tmp/vivo-source.json"))

MEUGUIA_BASE = "https://meuguia.tv/programacao/canal/"
CLARO_XML = "https://raw.githubusercontent.com/limaalef/BrazilTVEPG/refs/heads/main/claro.xml"
UA = "Mozilla/5.0 (APSKY Data Builder)"
TZ = "-0300"

VIVO_CALL_LETTER_ALIASES = {
    "GLOBO SP": "HDGLO",
    "GLOBO": "HDGLO",
    "TELECINE PREMIUM": "HDTPR",
    "DISCOVERY CHANNEL": "HDDIC",
    "INVESTIGACAO DISCOVERY": "HDID",
    "CNN INTERNACIONAL": "CNNID",
    "PREMIERE CLUBES": "HDPR1",
    **{f"PREMIERE {number}": f"HDPR{number}" for number in range(2, 9)},
    "ESPN 1": "ESPN",
    "SONY CHANNEL": "HDSNY",
    "WARNER CHANNEL": "HDWAR",
    "HISTORY CHANNEL": "HDHIS",
    "HISTORY CHANNEL 2": "HDH2",
    "UNIVERSAL CHANNEL": "HDUNV",
    "TV CULTURA": "HDCLT2",
    "TV GAZETA SP": "HDGAZSP",
    "PRIME BOX BRASIL": "HDPBB",
    "MUSIC BOX BRASIL": "HDMBB",
    "SABOR E ARTE": "HDSEA",
}


def fetch_text(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.read().decode("utf-8", "replace")


def normalize(value):
    value = unicodedata.normalize("NFD", value or "")
    value = "".join(ch for ch in value if unicodedata.category(ch) != "Mn")
    value = re.sub(r"\[[^\]]*(FHD|HD|SD|H265|LEG)[^\]]*\]", " ", value, flags=re.I)
    value = re.sub(r"\b(FHD|HD|SD|H265|LEG|LEGENDADO|DUBLADO)\b", " ", value, flags=re.I)
    return re.sub(r"[^a-zA-Z0-9]+", "", value).lower()


def clean_text(value):
    value = html.unescape(value or "")
    value = re.sub(r"<[^>]+>", " ", value)
    value = re.sub(r"\[[^\]]*(FHD|HD|SD|H265|LEG)[^\]]*\]", " ", value, flags=re.I)
    value = re.sub(r"\b(FHD|HD|SD|H265|LEG)\b", " ", value, flags=re.I)
    return re.sub(r"\s+", " ", value).strip()


def parse_br_day(label):
    match = re.search(r"(\d{1,2})/(\d{1,2})", label or "")
    if not match:
        return None
    day, month = int(match.group(1)), int(match.group(2))
    today = dt.datetime.now().date()
    year = today.year
    candidate = dt.date(year, month, day)
    if candidate < today - dt.timedelta(days=180):
        candidate = dt.date(year + 1, month, day)
    return candidate


def parse_meuguia_channel(channel):
    page = fetch_text(MEUGUIA_BASE + channel["meuguia_id"], timeout=35)
    headers = []
    for match in re.finditer(r"<li[^>]*class=['\"][^'\"]*subheader[^'\"]*['\"][^>]*>(.*?)</li>", page, flags=re.S | re.I):
        parsed = parse_br_day(clean_text(match.group(1)))
        if parsed:
            headers.append((match.start(), parsed))
    header_positions = [item[0] for item in headers]

    items = []
    program_re = re.compile(
        r"<div[^>]+class=['\"]lileft time['\"][^>]*>\s*(\d{1,2}:\d{2})\s*</div>.*?"
        r"<h2[^>]*>(.*?)</h2>(?:.*?<h3[^>]*>(.*?)</h3>)?",
        flags=re.S | re.I,
    )
    for match in program_re.finditer(page):
        header_idx = bisect.bisect_right(header_positions, match.start()) - 1
        if header_idx < 0:
            continue
        current_date = headers[header_idx][1]
        hour, minute = [int(x) for x in match.group(1).split(":")]
        title = clean_text(match.group(2))
        if not title:
            continue
        start = dt.datetime(current_date.year, current_date.month, current_date.day, hour, minute)
        items.append({
            "channel": channel["name"],
            "meuguia_id": channel["meuguia_id"],
            "start": start,
            "title": title,
            "category": clean_text(match.group(3) or ""),
            "desc": "",
            "rating": "",
        })

    items.sort(key=lambda item: item["start"])
    for idx, item in enumerate(items):
        if idx + 1 < len(items):
            stop = items[idx + 1]["start"]
            if stop <= item["start"]:
                stop = item["start"] + dt.timedelta(minutes=60)
        else:
            stop = item["start"] + dt.timedelta(minutes=60)
        item["stop"] = stop
    return items


def parse_xmltv_time(value):
    match = re.match(r"(\d{14})\s*([+-]\d{4})?", value or "")
    if not match:
        return None
    stamp = match.group(1)
    return dt.datetime.strptime(stamp, "%Y%m%d%H%M%S")


def load_claro_programs():
    try:
        data = fetch_text(CLARO_XML, timeout=60)
    except Exception as exc:
        print(f"aviso: nao consegui baixar claro.xml: {exc}", file=sys.stderr)
        return []

    root = ET.fromstring(data)
    programs = []
    for node in root.findall("programme"):
        title_node = node.find("title")
        desc_node = node.find("desc")
        rating_node = node.find("./rating/value")
        title = clean_text(title_node.text if title_node is not None else "")
        if not title:
            continue
        programs.append({
            "channel": node.attrib.get("channel", ""),
            "channel_key": normalize(node.attrib.get("channel", "")),
            "title": title,
            "title_key": normalize(title),
            "start": parse_xmltv_time(node.attrib.get("start", "")),
            "stop": parse_xmltv_time(node.attrib.get("stop", "")),
            "desc": clean_text(desc_node.text if desc_node is not None else ""),
            "rating": clean_text(rating_node.text if rating_node is not None else "").replace("[", "").replace("]", ""),
        })
    return programs


def clone_claro_channel(channel, claro_programs):
    source_key = normalize(channel.get("claro_id") or channel.get("name"))
    shift = dt.timedelta(minutes=int(channel.get("time_shift_minutes", 0)))
    items = []
    for program in claro_programs:
        if program["channel_key"] != source_key:
            continue
        if not program["start"] or not program["stop"] or program["stop"] <= program["start"]:
            continue
        items.append({
            "channel": channel["name"],
            "start": program["start"] + shift,
            "stop": program["stop"] + shift,
            "title": program["title"],
            "category": "",
            "desc": program["desc"],
            "rating": program["rating"],
        })
    return items


def clone_meuguia_items(channel, page_cache):
    if not channel.get("meuguia_id"):
        return []
    source_id = channel["meuguia_id"]
    if source_id not in page_cache:
        page_cache[source_id] = parse_meuguia_channel(channel)
        time.sleep(0.35)
    items = []
    for item in page_cache[source_id]:
        clone = dict(item)
        clone["channel"] = channel["name"]
        clone["meuguia_id"] = source_id
        items.append(clone)
    return items


def vivo_program_image(url):
    if not url:
        return ""
    return (
        "https://spotlight-br.cdn.telefonica.com/customer/v1/source?image="
        + quote(url, safe="")
        + "&width=455&height=256&resize=CROP&format=WEBP"
    )


def load_vivo_channels():
    if not VIVO_SOURCE_FILE.exists():
        print(f"aviso: fonte Vivo ausente: {VIVO_SOURCE_FILE}", file=sys.stderr)
        return []
    try:
        data = json.loads(VIVO_SOURCE_FILE.read_text(encoding="utf-8"))
        return data.get("channels", [])
    except Exception as exc:
        print(f"aviso: nao consegui ler fonte Vivo: {exc}", file=sys.stderr)
        return []


def load_existing_vivo_images():
    if not VIVO_OUT_FILE.exists():
        return {}
    try:
        root = ET.parse(VIVO_OUT_FILE).getroot()
    except Exception as exc:
        print(f"aviso: nao consegui preservar imagens Vivo: {exc}", file=sys.stderr)
        return {}

    images = {}
    for node in root.findall("programme"):
        title_node = node.find("title")
        icon_node = node.find("icon")
        channel = normalize(node.attrib.get("channel", ""))
        title = normalize(title_node.text if title_node is not None else "")
        icon = icon_node.attrib.get("src", "") if icon_node is not None else ""
        if channel and title and icon:
            images[(channel, title)] = icon
    return images


def preserve_vivo_images(items, existing_images):
    preserved = 0
    images_by_channel = {}
    for (channel, title), icon in existing_images.items():
        images_by_channel.setdefault(channel, []).append((title, icon))
    for item in items:
        if item.get("icon"):
            continue
        channel = normalize(item.get("channel", ""))
        title = normalize(item.get("title", ""))
        key = (channel, title)
        icon = existing_images.get(key)
        if not icon and len(title) >= 8:
            for previous_title, previous_icon in images_by_channel.get(channel, []):
                if title in previous_title or previous_title in title:
                    icon = previous_icon
                    break
        if icon:
            item["icon"] = icon
            preserved += 1
    if preserved:
        print(f"Vivo: {preserved} imagens anteriores preservadas por canal e programa")


def vivo_channel_title(channel):
    contents = channel.get("contents") or []
    if contents:
        return (contents[0].get("liveChannel") or {}).get("title") or ""
    return channel.get("title") or ""


def vivo_datetime(timestamp):
    if not timestamp:
        return None
    return dt.datetime.fromtimestamp(
        int(timestamp), tz=dt.timezone.utc
    ).astimezone(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)


def build_vivo_items(channels, vivo_channels):
    by_call = {str(item.get("callLetter", "")).upper(): item for item in vivo_channels}
    by_title = {}
    for item in vivo_channels:
        key = normalize(vivo_channel_title(item))
        if key:
            by_title.setdefault(key, []).append(item)
        if key.startswith("globo") and not any(blocked in key for blocked in ("globonews", "globoplay", "globoportugal")):
            image_count = sum(1 for program in item.get("contents") or [] if (program.get("image") or {}).get("url"))
            print(f'Vivo Globo candidata: {item.get("callLetter", "")} | {vivo_channel_title(item)} | {image_count} imagens')

    output = []
    matched = 0
    for channel in channels:
        name = channel["name"]
        vivo = None
        call_letter = channel.get("vivo_call_letter") or VIVO_CALL_LETTER_ALIASES.get(name)
        if call_letter:
            vivo = by_call.get(call_letter.upper())
        if not vivo and name != "TELECINE PREMIUM" and not re.fullmatch(r"PREMIERE (?:CLUBES|[2-8])", name):
            if name in ("GLOBO SP", "GLOBO"):
                regional = []
                for key, values in by_title.items():
                    if key.startswith("globo") and not any(blocked in key for blocked in ("globonews", "globoplay", "globoportugal")):
                        regional.extend(values)
                if regional:
                    vivo = regional[0]
            else:
                candidates = by_title.get(normalize(name), [])
                if len(candidates) == 1:
                    vivo = candidates[0]

        converted = []
        if vivo:
            for program in vivo.get("contents") or []:
                emission = program.get("emissionDate") or {}
                start = vivo_datetime(emission.get("start"))
                stop = vivo_datetime(emission.get("end"))
                title = clean_text(program.get("title") or "")
                if not title or not start or not stop or stop <= start:
                    continue
                if re.fullmatch(r"PREMIERE [2-8]", name) and re.fullmatch(r"Premiere\s+[2-9]", title, flags=re.I):
                    title = name.title()
                rating = (program.get("ageRating") or {}).get("code") or ""
                image = (program.get("image") or {}).get("url") or ""
                converted.append({
                    "channel": name,
                    "start": start,
                    "stop": stop,
                    "title": title,
                    "category": clean_text(", ".join(program.get("genres") or [])),
                    "desc": clean_text(program.get("description") or program.get("shortDescription") or ""),
                    "rating": clean_text(str(rating)),
                    "icon": vivo_program_image(image),
                })
        if converted:
            matched += 1
            output.extend(converted)
    print(f"Vivo: {matched}/{len(channels)} canais com correspondencia exata")
    return output


def title_matches(left, right):
    left_key = normalize(left)
    right_key = normalize(right)
    if not left_key or not right_key:
        return False
    if left_key == right_key:
        return True
    return difflib.SequenceMatcher(None, left_key, right_key).ratio() >= 0.86


def overlap_seconds(left, right):
    start = max(left["start"], right["start"])
    stop = min(left["stop"], right["stop"])
    return max(0, int((stop - start).total_seconds()))


def overlay_meuguia_divergences(claro_items, meuguia_items):
    if not claro_items:
        return list(meuguia_items)
    if not meuguia_items:
        return list(claro_items)

    output = list(claro_items)
    for meuguia_item in meuguia_items:
        overlaps = []
        for idx, claro_item in enumerate(output):
            seconds = overlap_seconds(meuguia_item, claro_item)
            if seconds > 0:
                overlaps.append((idx, claro_item, seconds))
        if not overlaps:
            output.append(meuguia_item)
            continue

        best_idx, best_item, best_seconds = max(overlaps, key=lambda item: item[2])
        if title_matches(best_item["title"], meuguia_item["title"]):
            continue

        # Se a Claro e o MeuGuia discordam no mesmo horario, o MeuGuia corrige aquele bloco.
        remove = {
            idx for idx, claro_item, seconds in overlaps
            if seconds >= 60 or idx == best_idx
        }
        output = [item for idx, item in enumerate(output) if idx not in remove]
        output.append(meuguia_item)

    output.sort(key=lambda item: item["start"])
    return output


def build_hybrid_items(channels, claro_programs):
    all_items = []
    page_cache = {}
    for idx, channel in enumerate(channels, 1):
        source = channel.get("meuguia_id") or channel.get("claro_id") or ""
        print(f"({idx}/{len(channels)}) {channel['name']} <- {source}")
        try:
            if channel.get("claro_id"):
                all_items.extend(clone_claro_channel(channel, claro_programs))
            else:
                all_items.extend(clone_meuguia_items(channel, page_cache))
        except Exception as exc:
            print(f"aviso: falhou {channel['name']}: {exc}", file=sys.stderr)
    enrich_from_claro(all_items, claro_programs)
    return all_items


def build_claro_meuguia_items(channels, claro_programs):
    all_items = []
    page_cache = {}
    for idx, channel in enumerate(channels, 1):
        source = channel.get("claro_id") or channel.get("name")
        if channel.get("meuguia_id"):
            source += f" + {channel['meuguia_id']}"
        print(f"claro+meuguia ({idx}/{len(channels)}) {channel['name']} <- {source}")
        try:
            claro_items = clone_claro_channel(channel, claro_programs)
            meuguia_items = clone_meuguia_items(channel, page_cache)
            merged = overlay_meuguia_divergences(claro_items, meuguia_items)
            all_items.extend(merged)
        except Exception as exc:
            print(f"aviso: falhou claro+meuguia {channel['name']}: {exc}", file=sys.stderr)
    enrich_from_claro(all_items, claro_programs)
    return all_items


def enrich_from_claro(items, claro_programs):
    by_title = {}
    for program in claro_programs:
        if not program["desc"]:
            continue
        by_title.setdefault(program["title_key"], []).append(program)

    for item in items:
        title_key = normalize(item["title"])
        candidates = list(by_title.get(title_key, []))
        if not candidates:
            # Fuzzy only among exact-ish first letters to keep it cheap and conservative.
            prefix = title_key[:4]
            for key, values in by_title.items():
                if prefix and not key.startswith(prefix):
                    continue
                if difflib.SequenceMatcher(None, title_key, key).ratio() >= 0.91:
                    candidates.extend(values)
        best = None
        best_score = 0
        item_channel = normalize(item["channel"])
        for cand in candidates[:80]:
            score = difflib.SequenceMatcher(None, title_key, cand["title_key"]).ratio()
            if cand["channel_key"] and item_channel and (cand["channel_key"] in item_channel or item_channel in cand["channel_key"]):
                score += 0.08
            if cand["start"] and abs((cand["start"] - item["start"]).total_seconds()) <= 45 * 60:
                score += 0.08
            if score > best_score:
                best = cand
                best_score = score
        if best and best_score >= 0.91:
            item["desc"] = best["desc"]
            item["rating"] = best["rating"]


def xml_escape(value):
    return html.escape(value or "", quote=True)


def xml_time(value):
    return value.strftime("%Y%m%d%H%M%S ") + TZ


def write_xml(channels, items, out_file=OUT_FILE):
    out_file.parent.mkdir(parents=True, exist_ok=True)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>']
    lines.append('<tv generator-info-name="APSKY Data">')
    for channel in channels:
        name = channel["name"].upper()
        lines.append(f'  <channel id="{xml_escape(name)}">')
        lines.append(f'    <display-name lang="pt">{xml_escape(name)}</display-name>')
        if out_file == VIVO_OUT_FILE and name == "PREMIERE CLUBES":
            lines.append('    <display-name lang="pt">PREMIERE 1</display-name>')
            lines.append('    <display-name lang="pt">PREMIERE</display-name>')
        elif out_file == VIVO_OUT_FILE:
            aliases = {
                "DISCOVERY CHANNEL": ("DISCOVERY HD",),
                "INVESTIGACAO DISCOVERY": ("ID", "INVESTIGATION DISCOVERY", "INVESTIGACAO DISCOVERY ID"),
                "CNN INTERNACIONAL": ("CNN INTERNATIONAL", "CNNI"),
            }
            for alias in aliases.get(name, ()):
                lines.append(f'    <display-name lang="pt">{xml_escape(alias)}</display-name>')
        lines.append("  </channel>")
    for item in sorted(items, key=lambda x: (x["channel"], x["start"])):
        channel = item["channel"].upper()
        lines.append(f'  <programme start="{xml_time(item["start"])}" stop="{xml_time(item["stop"])}" channel="{xml_escape(channel)}">')
        lines.append(f'    <title lang="pt">{xml_escape(item["title"])}</title>')
        if item.get("category"):
            lines.append(f'    <category lang="pt">{xml_escape(item["category"])}</category>')
        if item.get("desc"):
            lines.append(f'    <desc lang="pt">{xml_escape(item["desc"])}</desc>')
        if item.get("rating"):
            lines.append('    <rating system="Brazil">')
            lines.append(f'      <value>{xml_escape(item["rating"])}</value>')
            lines.append("    </rating>")
        if item.get("icon"):
            lines.append(f'    <icon src="{xml_escape(item["icon"])}"/>')
        lines.append("  </programme>")
    lines.append("</tv>")
    out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def update_vivo(channels):
    items = build_vivo_items(channels, load_vivo_channels())
    now = dt.datetime.now(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)
    if not any(item["channel"] == "DOG TV" and item["start"] <= now < item["stop"] for item in items):
        dog = next((channel for channel in channels if channel["name"] == "DOG TV"), None)
        if dog:
            fallback = [p for p in clone_claro_channel(dog, load_claro_programs()) if p["stop"] > now]
            if fallback:
                items = [p for p in items if p["channel"] != "DOG TV"] + fallback
    for hours in (0, 12, 24, 36):
        at = now + dt.timedelta(hours=hours)
        covered = {item["channel"] for item in items if item["start"] <= at < item["stop"]}
        print(f"Vivo: {len(covered)} canais com grade em +{hours}h")
        if len(covered) < 80 or not {"GLOBO SP", "GLOBO NEWS", "PREMIERE CLUBES", "TELECINE PREMIUM"}.issubset(covered):
            raise RuntimeError(f"Cobertura Vivo insuficiente em +{hours}h; mantendo o XML publicado")
    preserve_vivo_images(items, load_existing_vivo_images())
    write_xml(channels, items, VIVO_OUT_FILE)
    print(f"ok Vivo: {len(items)} programas")


def main():
    config = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    channels = config["channels"]
    if sys.argv[1:] == ["--vivo-only"]:
        update_vivo(channels)
        return
    claro_programs = load_claro_programs()
    all_items = build_hybrid_items(channels, claro_programs)
    write_xml(channels, all_items)
    with_desc = sum(1 for item in all_items if item.get("desc"))
    print(f"ok: {len(channels)} canais, {len(all_items)} programas, {with_desc} com sinopse")
    print(OUT_FILE)

    claro_meuguia_items = build_claro_meuguia_items(channels, claro_programs)
    write_xml(channels, claro_meuguia_items, CLARO_MEUGUIA_OUT_FILE)
    with_desc = sum(1 for item in claro_meuguia_items if item.get("desc"))
    print(f"ok claro+meuguia: {len(channels)} canais, {len(claro_meuguia_items)} programas, {with_desc} com sinopse")
    print(CLARO_MEUGUIA_OUT_FILE)



if __name__ == "__main__":
    main()
