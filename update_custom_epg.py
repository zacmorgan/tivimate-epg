#!/usr/bin/env python3
"""Build the small XMLTV guide used by the custom TiviMate playlist."""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import html
from http.client import HTTPException
import json
from pathlib import Path
import shutil
import ssl
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib

BASE_URL = "https://iptv-epg.org/files/epg-{country}.xml.gz"
CHUNK = 1024 * 1024
TRANSLATION_URL = "https://api.mymemory.translated.net/get"
MAX_TRANSLATION_CHARS = 4_500
MAX_TRANSLATION_REQUESTS = 75


def xml_language(element: ET.Element) -> str:
    return (element.get("lang") or element.get("{http://www.w3.org/XML/1998/namespace}lang") or "").split("-", 1)[0].lower()


def translate_text(text: str, source_language: str) -> str | None:
    query = urllib.parse.urlencode({
        "q": text,
        "langpair": f"{source_language}|en",
        "mt": "1",
    })
    request = urllib.request.Request(
        f"{TRANSLATION_URL}?{query}",
        headers={"User-Agent": "TiviMate-Custom-EPG/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=8, context=ssl.create_default_context()) as response:
            payload = json.load(response)
        if payload.get("responseStatus") != 200:
            return None
        translation = html.unescape((payload.get("responseData") or {}).get("translatedText") or "").strip()
        return translation or None
    except Exception:
        return None


def translate_programme_titles(
    programmes: dict[str, list[ET.Element]],
    cache_path: Path,
    now: datetime | None = None,
) -> tuple[int, int, int, int]:
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        cache = {}
    if not isinstance(cache, dict):
        raise ValueError("translation cache must be a JSON object")

    translated_count = 0
    translated_descriptions = 0
    preferred_english_titles = 0
    request_chars = 0
    request_count = 0
    dirty = False

    # These show titles were mistranslated by the public service. The English
    # names below match the titles supplied by the Mexican source guide.
    for key, correct_title in {
        "es|El novato": "The Rookie",
        "es|La ley y el orden": "Law and Order",
        "es|La ley y el orden: UVE": "Law and Order: Special Victims Unit",
        "es|Chicago Med": "Chicago Med",
        "es|FBI": "FBI",
    }.items():
        if cache.get(key) != correct_title:
            cache[key] = correct_title
            dirty = True

    def translate_field(field: ET.Element, *, reject_unchanged: bool = False) -> bool:
        nonlocal request_chars, request_count, dirty
        source_language = xml_language(field)
        original = (field.text or "").strip()
        if not original or source_language in ("", "en"):
            return False
        key = f"{source_language}|{original}"
        translation = cache.get(key)
        if not isinstance(translation, str) or not translation.strip():
            # MyMemory accepts a maximum of 500 bytes per request; the
            # anonymous tier is capped at 5,000 characters each day.
            if (
                len(original.encode("utf-8")) > 500
                or request_chars + len(original) > MAX_TRANSLATION_CHARS
                or request_count >= MAX_TRANSLATION_REQUESTS
            ):
                return False
            translation = translate_text(original, source_language)
            request_chars += len(original)
            request_count += 1
            if translation is None:
                return False
            if not reject_unchanged or translation.casefold() != original.casefold():
                cache[key] = translation
                dirty = True
        if reject_unchanged and translation.casefold() == original.casefold():
            return False
        field.text = translation
        field.set("lang", "en")
        field.attrib.pop("{http://www.w3.org/XML/1998/namespace}lang", None)
        return True

    def prefer_native_english(programme: ET.Element, tag: str) -> bool:
        nonlocal preferred_english_titles
        fields = programme.findall(tag)
        english = next((field for field in fields if xml_language(field) == "en" and (field.text or "").strip()), None)
        if english is None:
            return False
        if fields[0] is not english:
            position = list(programme).index(fields[0])
            programme.remove(english)
            programme.insert(position, english)
            if tag in ("title", "sub-title"):
                preferred_english_titles += 1
        return True

    # Mexican listings often have an official English title as well as a
    # Spanish title. Prefer the official title over machine translation.
    for channel_id, listings in programmes.items():
        for programme in listings:
            for tag in ("title", "sub-title"):
                if channel_id.endswith(".mx") and prefer_native_english(programme, tag):
                    continue
                for field in programme.findall(tag):
                    if translate_field(field, reject_unchanged=channel_id.endswith(".mx")):
                        translated_count += 1

    # Spend any remaining free-translation allowance on the closest current or
    # upcoming Mexican descriptions, interleaved by broadcast time.
    now = now or datetime.now(timezone.utc)

    def programme_time(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.strptime(value, "%Y%m%d%H%M%S %z")
        except ValueError:
            return None

    upcoming = []
    for channel_id, listings in programmes.items():
        if not channel_id.endswith(".mx"):
            continue
        for programme in listings:
            stop = programme_time(programme.get("stop"))
            if stop is not None and stop <= now:
                continue
            start = programme_time(programme.get("start")) or datetime.max.replace(tzinfo=timezone.utc)
            upcoming.append((start, channel_id, programme))
    upcoming.sort(key=lambda item: (item[0], item[1]))
    for _, _, programme in upcoming:
        if prefer_native_english(programme, "desc"):
            continue
        for field in programme.findall("desc"):
            if xml_language(field) == "es" and translate_field(field, reject_unchanged=True):
                translated_descriptions += 1

    if dirty:
        cache_path.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return translated_count, translated_descriptions, preferred_english_titles, request_chars


# A bad feed must not leak partial data into the next attempt or the output.
FEED_ERRORS = (OSError, HTTPException, EOFError, ValueError, ET.ParseError, zlib.error)


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y%m%d%H%M%S %z")
    except ValueError:
        return None


def has_future(rows, now):
    return any((stop := parse_time(row.get("stop"))) and stop > now for row in reversed(rows))


def read_feed(path: Path, wanted: set[str] | None):
    """Read through the XML end and gzip trailer, keeping only selected schedules."""
    schedules = {}
    seen = set()
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rb") as stream:
        events = ET.iterparse(stream, events=("start", "end"))
        _, root = next(events)
        if root.tag != "tv":
            raise ValueError("Expected an XMLTV document")
        for event, node in events:
            if event != "end" or node.tag not in ("channel", "programme"):
                continue
            key = node.get("channel")
            if node.tag == "programme" and key and (wanted is None or key in wanted):
                start, stop = parse_time(node.get("start")), parse_time(node.get("stop"))
                if start and stop and start < stop and node.find("title") is not None:
                    digest = hashlib.sha256(ET.tostring(node, encoding="utf-8")).digest()
                    if digest not in seen:
                        seen.add(digest)
                        schedules.setdefault(key, []).append(node)
            root.remove(node)
    if not schedules:
        raise ValueError(f"No usable selected programmes in {path.name}")
    return schedules


def download(url: str, target: Path, wanted: set[str] | None):
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "TiviMate-Custom-EPG/1.0"})
            timeout = 120 if target.suffix == ".gz" else 30
            with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context()) as response:
                with target.open("wb") as output:
                    shutil.copyfileobj(response, output, CHUNK)
            return read_feed(target, wanted)
        except FEED_ERRORS as error:
            target.unlink(missing_ok=True)
            if attempt == 2 or getattr(error, "code", None) in (404, 410):
                raise
            print(f"Retrying {target.name} after {error}", flush=True)
            time.sleep(2 ** (attempt + 1))


def read_region(country, args, wanted, now):
    # The UK catalogue moved from gb to uk. Accept the legacy name as a backup.
    for code in (("uk", "gb") if country == "uk" else (country,)):
        source = (args.source_dir or args.work_dir) / f"epg-{code}.xml.gz"
        try:
            if args.source_dir:
                rows = read_feed(source, wanted)
            else:
                rows = download(BASE_URL.format(country=code), source, wanted)
            usable = {key: items for key, items in rows.items() if has_future(items, now)}
            if not usable:
                raise ValueError("No unexpired listings for this guide")
            print(f"Read {source.name} ({len(usable)} matching schedules)", flush=True)
            return usable
        except FEED_ERRORS as error:
            print(f"::warning::{source.name} unavailable ({error})", flush=True)
    return {}


def recover_missing(programmes, output, now):
    """Prior guide times are already adjusted. Recover only after all shifts."""
    missing = {key for key, rows in programmes.items() if not has_future(rows, now)}
    for key in missing:
        programmes[key] = []
    if len(missing) == len(programmes):
        raise ValueError("No fresh schedules available. Keeping the previous guide.")
    if missing and output.is_file():
        try:
            previous = read_feed(output, missing)
        except FEED_ERRORS as error:
            print(f"::warning::Previous schedules unavailable ({error})", flush=True)
        else:
            for key, rows in previous.items():
                programmes[key] = [row for row in rows if parse_time(row.get("stop")) > now]
    unavailable = sorted(key for key in missing if not programmes[key])
    reused = sorted(key for key in missing if programmes[key])
    if reused:
        print(f"::warning::Reused unexpired listings for {len(reused)} IDs: {', '.join(reused)}", flush=True)
    if len(unavailable) * 100 > len(programmes):
        raise ValueError(f"Below 99% schedule coverage. Keeping previous guide. Missing: {unavailable}")
    if unavailable:
        print(f"::warning::No current listings for {', '.join(unavailable)}. Keeping channel metadata.", flush=True)
    print(f"Coverage: {len(programmes) - len(missing)} fresh, {len(reused)} reused, "
          f"{len(unavailable)} unavailable", flush=True)


def shift_xmltv_timestamp(value: str, offset_minutes: int) -> str:
    """Shift an XMLTV timestamp while preserving its original UTC offset."""
    if len(value) < 14 or not value[:14].isdigit():
        raise ValueError(f"Unrecognized XMLTV timestamp: {value!r}")
    shifted = datetime.strptime(value[:14], "%Y%m%d%H%M%S") + timedelta(minutes=offset_minutes)
    return shifted.strftime("%Y%m%d%H%M%S") + value[14:]


def restore_episode_details(programme):
    """Keep the old guide's episode line above the synopsis, outside the title."""
    numbers = []
    for node in programme.findall("episode-num"):
        if node.get("system") in ("onscreen", None):
            # Some players append even a bare episode-num to the programme title.
            # Keep its readable text only on the first line of each description.
            programme.remove(node)
            if node.text and node.text.strip() not in numbers:
                numbers.append(node.text.strip())
    subtitles = programme.findall("sub-title")
    if not numbers and not subtitles:
        return
    number = " / ".join(numbers)
    descs = programme.findall("desc")
    if not descs:
        desc = ET.Element("desc")
        first = programme.find("title")
        if first is not None and first.get("lang"):
            desc.set("lang", first.get("lang"))
        index = max((i for i, el in enumerate(programme) if el.tag in ("title", "sub-title")), default=-1)
        programme.insert(index + 1, desc)
        descs = [desc]
    for desc in descs:
        preferred = [s for s in subtitles if xml_language(s) == xml_language(desc)]
        titles = list(dict.fromkeys((s.text or "").strip() for s in preferred or subtitles))
        heading = " — ".join(x for x in dict.fromkeys([number, *titles]) if x)
        body = desc.text or ""
        first_line = body.partition("\n")[0].strip()
        if not heading or first_line == heading:
            continue
        if number and first_line.startswith(number + " — "):
            continue  # Cached listing already has both the number and the episode title.
        desc.text = heading + ("\n" + body if body else "")
    for sub in subtitles:
        programme.remove(sub)


def prepend_history(programmes, source, now):
    """Only prepend finished programmes missing before the earliest newer listing."""
    if not source or not source.is_file():
        return 0
    cutoff = now - timedelta(days=3)
    edges = {key: min(now, min(parse_time(p.get("start")) for p in rows))
             for key, rows in programmes.items() if rows}
    wanted = {key for key, edge in edges.items() if edge > cutoff}
    if not wanted:
        return 0
    try:
        prior = read_feed(source, wanted)
    except FEED_ERRORS as error:
        print(f"::warning::Could not extend the guide from {source.name} ({error})", flush=True)
        return 0
    added = 0
    for key, rows in prior.items():
        end = edges[key]
        earlier = []
        for row in sorted(rows, key=lambda p: parse_time(p.get("start")), reverse=True):
            stop = parse_time(row.get("stop"))
            if cutoff < stop <= end:
                earlier.append(row)
                end = parse_time(row.get("start"))
        programmes[key][:0] = reversed(earlier)
        added += len(earlier)
    return added


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("custom-channels.json"))
    parser.add_argument("--output", type=Path, default=Path("all-channels-epg.xml.gz"))
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--source-dir", type=Path, help="Use existing epg-XX.xml.gz files for local testing")
    parser.add_argument("--translation-cache", type=Path, default=Path("translation-cache.json"))
    parser.add_argument("--history", type=Path, help="Optional earlier XMLTV guide for a longer catch-up window")
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    channels = config["channels"]
    ids = {channel["id"] for channel in channels}
    if len(ids) != len(channels):
        raise ValueError("custom-channels.json contains duplicate IDs")
    args.work_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc)
    alternate_ids = {ch["regional_alias"] for ch in channels if ch.get("regional_alias")}
    wanted = ids | alternate_ids
    regional_programmes = {}
    for country in config["countries"]:
        for key, rows in read_region(country, args, wanted, now).items():
            regional_programmes.setdefault(key, rows)

    # Preserve the published IDs, even when the regional source renames one.
    programmes = {channel["id"]: regional_programmes.get(channel["id"], []) for channel in channels}
    for channel in channels:
        channel_id = channel["id"]
        if programmes[channel_id]:
            continue
        alias = channel.get("regional_alias")
        if alias and regional_programmes.get(alias):
            listings = regional_programmes[alias]
            print(f"Using regional guide {alias} for {channel_id}", flush=True)
        elif channel.get("fallback_xml_url") and not args.source_dir:
            try:
                dedicated = download(channel["fallback_xml_url"], args.work_dir / "fallback.xml", None)
                if len(dedicated) != 1:
                    raise ValueError("Expected exactly one dedicated channel")
                listings = next(iter(dedicated.values()))
                print(f"Read fallback guide for {channel_id}", flush=True)
            except FEED_ERRORS as error:
                print(f"::warning::Fallback for {channel_id} unavailable ({error})", flush=True)
                continue
        else:
            continue
        for programme in listings:
            copied = copy.deepcopy(programme)
            copied.set("channel", channel_id)
            programmes[channel_id].append(copied)

    # When no dedicated West listings are available, time-shift the matching
    # East feed by three hours. Keep separate XMLTV IDs for East and West.
    for channel in channels:
        channel_id = channel["id"]
        source_id = channel.get("copy_programmes_from")
        if not source_id or programmes[channel_id]:
            continue  # Prefer a real West feed if the upstream guide has one.
        if source_id not in programmes or not programmes[source_id]:
            continue  # Try the prior West listings without shifting them again.
        offset_minutes = int(channel.get("offset_minutes", 0))
        for source_programme in programmes[source_id]:
            copied = copy.deepcopy(source_programme)
            copied.set("channel", channel_id)
            for time_attr in ("start", "stop"):
                value = copied.get(time_attr)
                if value:
                    copied.set(time_attr, shift_xmltv_timestamp(value, offset_minutes))
            programmes[channel_id].append(copied)
        print(f"Built {channel_id} from {source_id} with {offset_minutes:+} minute shift", flush=True)

    # Align Warner Mexico's guide with the observed CAR-AMP stream.
    for programme in programmes.get("WarnerChannel.mx", []):
        for time_attr in ("start", "stop"):
            value = programme.get(time_attr)
            if value:
                programme.set(time_attr, shift_xmltv_timestamp(value, -51))
    print("Shifted WarnerChannel.mx listings by -51 minutes", flush=True)

    recover_missing(programmes, args.output, now)
    title_count, description_count, preferred_titles, translation_chars = translate_programme_titles(programmes, args.translation_cache, now)
    print(
        f"Translated {title_count} title fields and {description_count} Mexican descriptions; "
        f"preferred {preferred_titles} existing English titles "
        f"({translation_chars} new request characters)",
        flush=True,
    )

    # Prior files already include the time corrections and translated descriptions.
    added = prepend_history(programmes, args.output, now)
    added += prepend_history(programmes, args.history, now)
    print(f"Recovered {added} earlier programmes for catch-up", flush=True)

    root = ET.Element("tv", {
        "generator-info-name": "TiviMate custom playlist guide",
        "source-info-name": "IPTV-EPG.org",
        "source-info-url": "https://iptv-epg.org/guides",
    })
    for channel in channels:
        node = ET.SubElement(root, "channel", {"id": channel["id"]})
        ET.SubElement(node, "display-name").text = channel["name"]
        if channel.get("logo"):
            ET.SubElement(node, "icon", {"src": channel["logo"]})
    for channel in channels:
        for programme in programmes[channel["id"]]:
            restore_episode_details(programme)
            root.append(programme)
    ET.indent(root, space="  ")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=args.output.parent, prefix=args.output.name + ".", suffix=".tmp", delete=False) as raw:
        pending = Path(raw.name)
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=9, mtime=0) as zipped:
            ET.ElementTree(root).write(zipped, encoding="utf-8", xml_declaration=True)
    try:
        # Parse the complete pending output before replacing the working guide.
        with gzip.open(pending, "rb") as stream:
            parsed = ET.parse(stream).getroot()
        if [node.get("id") for node in parsed.findall("channel")] != [c["id"] for c in channels]:
            raise ValueError("output channel validation failed")
        rows = parsed.findall("programme")
        if (parsed.find("programme/sub-title") is not None or
                any(node.get("system") in ("onscreen", None)
                    for node in parsed.iterfind("programme/episode-num"))):
            raise ValueError("episode information must be displayed in descriptions")
        expected = {key for key, items in programmes.items() if items}
        actual = {row.get("channel") for row in rows if parse_time(row.get("stop")) > now}
        if actual != expected or len(rows) != sum(map(len, programmes.values())):
            raise ValueError("output programme validation failed")
        print(f"Validated {len(actual)}/{len(channels)} schedules with unexpired listings", flush=True)
        pending.replace(args.output)
    finally:
        pending.unlink(missing_ok=True)

    print(f"Wrote {len(channels)} channels and {sum(map(len, programmes.values()))} programmes to {args.output}")


if __name__ == "__main__":
    main()
