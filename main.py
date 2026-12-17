import concurrent.futures
import gzip
import http.client
import io
import json
import re
import threading
import time
import urllib.parse
from pathlib import Path

import UnityPy
import lz4.block
import msgpack

API = "https://jp-prd-api.holo-jong.com/resource/getassetbundlehashes"
CDN = "https://jp-prd-asset-cdn-holo-jong.akamaized.net/resources"
PLATFORM = "StandaloneWindows64"
LANG = "ja"
ENVIRONMENT = "develop"
UA = "UnityPlayer/2022.3.62f1"
PREFIX = "{AasResource.ResourceUrl}"

BASE_DIR = Path(__file__).resolve().parent
DATA_OUTPUT = BASE_DIR / "data"
ASSETS_OUTPUT = BASE_DIR / "assets"

EXT_LZ4 = 99
MARKERS = (0xC7, 0xC8, 0xC9)
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
REQUEST_RETRIES = 5
MAX_WORKERS = 8

MASTER_BUNDLE_RE = re.compile(
    rf"^masters_assets_masters_masterdata_aiming_{LANG}_{ENVIRONMENT}_[0-9a-f]{{32}}\.bundle$"
)
STAMP_BUNDLE_RE = re.compile(
    r"^stamp_image_(\d+)_assets_all_[0-9a-f]{32}\.bundle$"
)
CARDILLUST_BUNDLE_RE = re.compile(
    r"^ui_textures_images_cardillust_cil_(\w+)_assets_all_[0-9a-f]{32}\.bundle$"
)

BUNDLE_TARGETS = [
    (
        2,
        "ui_textures_images_icon_accessoryicon_assets_all",
        ("ACI",),
        "AccessoryIcon",
        "Accessory Icons (ACI)",
    ),
    (
        3,
        "ui_textures_images_talentimage_certificationimage_assets_all",
        ("APC",),
        "CertificationImage",
        "Certification Images (APC)",
    ),
    (
        4,
        "ui_textures_images_cardicon_assets_all",
        ("CCI",),
        "CardIcon",
        "Card Icons (CCI)",
    ),
    (
        6,
        "ui_textures_images_talentimage_standingimage_assets_all",
        ("CSI",),
        "StandingImage",
        "Standing Images (CSI)",
    ),
    (
        7,
        "ui_textures_images_clipcutinimage_assets_all",
        ("CTI",),
        "ClipCutinImage",
        "Clip Cutin Images (CTI)",
    ),
    (
        8,
        "ui_textures_images_icon_scratchicon_assets_all",
        ("GSI",),
        "ScratchIcon",
        "Scratch Icons (GSI)",
    ),
    (
        9,
        "ui_textures_images_icon_honorbanner_assets_all",
        ("HOB",),
        "HonorBanner",
        "Honor Banner Icons (HOB)",
    ),
    (
        10,
        "ui_spriteatlas_rankicon_assets_all",
        ("Icon_3ma", "Icon_4ma", "Icon_RankNum"),
        "RankIcon",
        "Rank Icons (Icon_3ma, Icon_4ma, Icon_RankNum)",
    ),
    (
        11,
        "ui_textures_images_icon_itemicon_assets_all",
        ("ITI",),
        "ItemIcon",
        "Item Icons (ITI)",
    ),
    (
        12,
        "ui_textures_images_personhimself_charabg_assets_all",
        ("PHB",),
        "CharaBg",
        "Character Backgrounds (PHB)",
    ),
    (
        13,
        "ui_textures_images_personhimself_chara_assets_all",
        ("PHC",),
        "Chara",
        "Characters (PHC)",
    ),
    (
        14,
        "ui_textures_images_personhimself_charanemebg_assets_all",
        ("PHN", "PHC"),
        "CharaNemeBg",
        "Character Name Backgrounds (PHN)",
    ),
    (
        15,
        "ui_textures_images_personhimself_charaname_assets_all",
        ("PHT",),
        "CharaName",
        "Character Names (PHT)",
    ),
    (
        16,
        "ui_textures_images_talentimage_smallcutinimage_assets_all",
        ("SCI",),
        "SmallCutinImage",
        "Small Cutin Images (SCI)",
    ),
    (
        17,
        "ui_textures_images_standicon_assets_all",
        ("SII",),
        "StandIcon",
        "Stand Icons (SII)",
    ),
    (
        18,
        "ui_textures_images_iconframe_assets_all",
        ("UIF",),
        "IconFrame",
        "Icon Frames (UIF)",
    ),
]

_thread_local = threading.local()


def get_connection(key):
    """Return a thread-local HTTP(S) connection for the given (scheme, netloc)."""
    conns = getattr(_thread_local, "conns", None)
    if conns is None:
        conns = {}
        _thread_local.conns = conns
    conn = conns.get(key)
    if conn is None:
        scheme, netloc = key
        cls = (
            http.client.HTTPSConnection
            if scheme == "https"
            else http.client.HTTPConnection
        )
        conn = cls(netloc, timeout=180)
        conns[key] = conn
    return conn


def close_connection(key):
    """Close and remove the cached thread-local connection for key."""
    conns = getattr(_thread_local, "conns", None)
    if not conns:
        return
    conn = conns.pop(key, None)
    if conn is not None:
        try:
            conn.close()
        except OSError:
            pass


def fetch(url, data=None, retries=REQUEST_RETRIES):
    """Fetch URL contents with connection reuse, retries, and gzip decoding."""
    headers = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    method = "POST" if data is not None else "GET"

    for attempt in range(1, retries + 1):
        parsed = urllib.parse.urlsplit(url)
        key = (parsed.scheme, parsed.netloc)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        conn = get_connection(key)
        try:
            conn.request(method, path, body=data, headers=headers)
            res = conn.getresponse()
            body = res.read()
            status = res.status
            encoding = (res.getheader("Content-Encoding") or "").lower()
            if (res.getheader("Connection") or "").lower() == "close":
                close_connection(key)
            if status in (301, 302, 303, 307, 308) and attempt < retries:
                location = res.getheader("Location")
                if location:
                    url = urllib.parse.urljoin(url, location)
                    if status == 303:
                        method = "GET"
                        data = None
                        headers.pop("Content-Type", None)
                    continue
            if status in RETRY_STATUS_CODES and attempt < retries:
                close_connection(key)
                time.sleep(0.5 * (2 ** (attempt - 1)))
                continue
            if status >= 300:
                raise RuntimeError(f"HTTP {status} for {url}")
            if encoding == "gzip":
                body = gzip.decompress(body)
            return body
        except (OSError, http.client.HTTPException):
            close_connection(key)
            if attempt == retries:
                raise
            time.sleep(0.5 * (2 ** (attempt - 1)))


def load_json(url, data=None):
    return json.loads(fetch(url, data).decode("utf-8"))


def resolve_internal_id(raw):
    """Resolve an Addressables internal ID into a CDN-relative path."""
    if not raw.startswith(PREFIX):
        return None
    rel = raw[len(PREFIX) :].replace("\\", "/").lstrip("/")
    rel = rel.replace("{AasResource.Language}", LANG)
    rel = rel.replace("{AasResource.Platform}", PLATFORM)
    return rel


def to_jsonable(value):
    if isinstance(value, msgpack.Timestamp):
        return value.to_datetime().isoformat()
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return value


def read_ext(buf, pos):
    marker = buf[pos]
    if marker == 0xC7:
        length, code, start = buf[pos + 1], buf[pos + 2], pos + 3
    elif marker == 0xC8:
        length = int.from_bytes(buf[pos + 1 : pos + 3], "big")
        code, start = buf[pos + 3], pos + 4
    elif marker == 0xC9:
        length = int.from_bytes(buf[pos + 1 : pos + 5], "big")
        code, start = buf[pos + 5], pos + 6
    else:
        raise ValueError(f"unexpected marker 0x{marker:02x} at {pos}")
    if code >= 0x80:
        code -= 0x100
    return code, buf[start : start + length]


def decode_table(buf, pos, size):
    if buf[pos] in MARKERS:
        code, payload = read_ext(buf, pos)
        if code != EXT_LZ4:
            raise ValueError(f"unexpected ext type {code}")
        if payload[0] != 0xD2:
            raise ValueError(f"unexpected length marker 0x{payload[0]:02x}")
        size = int.from_bytes(payload[1:5], "big")
        raw = lz4.block.decompress(payload[5:], uncompressed_size=size)
        return msgpack.unpackb(raw, raw=False, strict_map_key=False)
    return msgpack.unpackb(buf[pos : pos + size], raw=False, strict_map_key=False)


def parse_master_data(buf):
    unpacker = msgpack.Unpacker(raw=False, strict_map_key=False)
    unpacker.feed(buf)
    index = next(unpacker)
    data_start = unpacker.tell()

    tables = {}
    for name, (offset, size) in index.items():
        pos = data_start + offset
        tables[name] = decode_table(buf, pos, size)
    return tables


def extract_text_asset(bundle_bytes):
    env = UnityPy.load(io.BytesIO(bundle_bytes))
    assets = []
    for obj in env.objects:
        if obj.type.name != "TextAsset":
            continue
        data = obj.read()
        raw = getattr(data, "m_Script", None)
        if raw is None:
            continue
        if isinstance(raw, str):
            raw = raw.encode("utf-8", "surrogateescape")
        name = str(getattr(data, "m_Name", "") or "")
        assets.append((name, raw))
    named = [a for a in assets if a[0].startswith("MasterData")]
    return max(named or assets, key=lambda a: len(a[1]))


def find_master_bundle(ids):
    for raw in ids:
        rel = resolve_internal_id(raw)
        if not rel:
            continue
        if MASTER_BUNDLE_RE.match(rel.rsplit("/", 1)[-1]):
            return rel
    raise LookupError("master bundle not found")


def update_master_data(catalog):
    """Download, parse, and write MasterData JSON tables to DATA_OUTPUT."""
    rel = find_master_bundle(catalog["m_InternalIds"])
    print(f"bundle {rel}")

    bundle_bytes = fetch(f"{CDN}/{rel}")
    name, text = extract_text_asset(bundle_bytes)
    print(f"text_asset {name} {len(text)}")

    tables = parse_master_data(text)
    rows = sum(len(v) for v in tables.values())
    print(f"tables {len(tables)} rows {rows}")

    DATA_OUTPUT.mkdir(parents=True, exist_ok=True)
    for stale in {p.stem for p in DATA_OUTPUT.glob("*.json")} - set(tables):
        (DATA_OUTPUT / f"{stale}.json").unlink()

    for table, value in tables.items():
        text_out = json.dumps(to_jsonable(value), ensure_ascii=False, indent=2)
        (DATA_OUTPUT / f"{table}.json").write_text(
            text_out + "\n", encoding="utf-8", newline="\n"
        )

    print(f"written {len(tables)}")


def get_asset_name(data):
    return str(getattr(data, "m_Name", "") or getattr(data, "name", "") or "")


def find_matching_bundles(ids, pattern):
    bundles = []
    for raw in ids:
        rel = resolve_internal_id(raw)
        if not rel:
            continue
        filename = rel.rsplit("/", 1)[-1]
        m = pattern.match(filename)
        if m:
            bundles.append((m.group(1), rel))
    return bundles


def find_single_bundle(ids, bundle_name):
    pattern = re.compile(rf"^{re.escape(bundle_name)}_[0-9a-f]{{32}}\.bundle$")
    for raw in ids:
        rel = resolve_internal_id(raw)
        if not rel:
            continue
        filename = rel.rsplit("/", 1)[-1]
        if pattern.match(filename):
            return rel
    return None


def extract_first_image(bundle_bytes):
    env = UnityPy.load(io.BytesIO(bundle_bytes))
    for asset_type in ("Sprite", "Texture2D"):
        for obj in env.objects:
            if obj.type.name != asset_type:
                continue
            data = obj.read()
            image = getattr(data, "image", None)
            if image is not None:
                return get_asset_name(data), image
    return None, None


def download_and_extract_asset(key, rel_path, output_dir, fallback_prefix):
    bundle_bytes = fetch(f"{CDN}/{rel_path}")
    name, image = extract_first_image(bundle_bytes)
    if image is None:
        return key, False, "No Sprite/Texture2D found", None

    file_name = f"{name or (fallback_prefix + key)}.png"
    image.save(output_dir / file_name)
    return key, True, f"{file_name} ({image.width}x{image.height})", file_name


def remove_stale_pngs(output_dir, expected_files):
    for path in output_dir.glob("*.png"):
        if path.name not in expected_files:
            path.unlink()


def extract_multi_bundles(
    catalog, index, pattern, output_name, label, fallback_prefix=""
):
    """Extract a multi-bundle asset category into ASSETS_OUTPUT / output_name."""
    print(f"\n--- [{index}] Extracting {label} ---")
    bundles = find_matching_bundles(catalog["m_InternalIds"], pattern)
    print(f"Found {len(bundles)} bundles.")
    output_dir = ASSETS_OUTPUT / output_name
    output_dir.mkdir(parents=True, exist_ok=True)

    saved_files = set()
    success_count = 0
    failed = False

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(
                download_and_extract_asset, key, rel, output_dir, fallback_prefix
            ): key
            for key, rel in bundles
        }
        for future in concurrent.futures.as_completed(futures):
            key = futures[future]
            try:
                _, ok, detail, file_name = future.result()
                if ok:
                    success_count += 1
                    saved_files.add(file_name)
                else:
                    failed = True
                    print(f"Failed [{key}]: {detail}")
            except Exception as e:
                failed = True
                print(f"Error [{key}]: {e}")

    if not failed:
        remove_stale_pngs(output_dir, saved_files)

    print(f"Saved {success_count}/{len(bundles)} images to {output_dir.resolve()}")


def extract_bundle_images(
    catalog, index, bundle_name, prefixes, output_name, label
):
    """Extract a single-bundle asset category into ASSETS_OUTPUT / output_name."""
    print(f"\n--- [{index}] Extracting {label} ---")
    rel_path = find_single_bundle(catalog["m_InternalIds"], bundle_name)
    if not rel_path:
        print(f"Error: bundle {bundle_name} not found in catalog.")
        return

    print(f"Downloading bundle: {rel_path.rsplit('/', 1)[-1]}")
    bundle_bytes = fetch(f"{CDN}/{rel_path}")
    env = UnityPy.load(io.BytesIO(bundle_bytes))

    output_dir = ASSETS_OUTPUT / output_name
    output_dir.mkdir(parents=True, exist_ok=True)

    saved_names = set()
    for asset_type in ("Sprite", "Texture2D"):
        for obj in env.objects:
            if obj.type.name != asset_type:
                continue
            data = obj.read()
            name = get_asset_name(data)
            if not name.startswith(prefixes) or name in saved_names:
                continue
            image = getattr(data, "image", None)
            if image is None:
                continue
            image.save(output_dir / f"{name}.png")
            saved_names.add(name)

    remove_stale_pngs(output_dir, {f"{name}.png" for name in saved_names})

    prefix_str = ", ".join(prefixes)
    print(f"Saved {len(saved_names)} {prefix_str} images to {output_dir.resolve()}")


def update_assets(catalog):
    """Download and extract all configured asset categories into ASSETS_OUTPUT."""
    extract_multi_bundles(
        catalog, 1, STAMP_BUNDLE_RE, "StampImage", "Stamp Images"
    )
    extract_multi_bundles(
        catalog,
        5,
        CARDILLUST_BUNDLE_RE,
        "CardIllust",
        "Card Illustrations (CIL)",
        fallback_prefix="CIL_",
    )
    for index, bundle_name, prefixes, output_name, label in BUNDLE_TARGETS:
        extract_bundle_images(
            catalog, index, bundle_name, prefixes, output_name, label
        )


def main():
    catalog_hash = load_json(API, b"{}")["latestAssetBundleHashes"][
        f"{PLATFORM}_{LANG}"
    ]
    print(f"catalog_hash {catalog_hash}")

    catalog = load_json(
        f"{CDN}/assetbundles/catalogs/{PLATFORM}_{LANG}/{catalog_hash}/catalog_0.0.0.json"
    )

    update_master_data(catalog)
    update_assets(catalog)
    print("\nAll tasks completed successfully!")


if __name__ == "__main__":
    main()
