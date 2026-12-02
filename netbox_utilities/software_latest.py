"""
Newest software version according to online sources, compared with the installed versions.

Sources:
- endoflife.date (https://endoflife.date/docs/api/v1/): release cycles with their latest patch version.
- Repology (https://repology.org/api): aggregates 300+ package repositories, among them winget,
  Chocolatey and Scoop, and marks the newest known upstream version.
- Chocolatey community repository (OData search): newest package version, exact id or title only.
- Scoop buckets Main and Extras (raw manifests on GitHub): the "version" of the manifest.
- winget-pkgs (GitHub API, only with a GitHub token): highest version folder of a package identifier.

The pure helpers (name candidates, response parsing, version comparison) carry no NetBox
dependency; lookup() adds HTTP, NetBox's HTTP_PROXIES and the Django cache.
"""

import hashlib
import json
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter

SOURCES = ("endoflife", "repology", "chocolatey", "scoop", "winget")
SOURCE_LABELS = {
    "endoflife": "endoflife.date",
    "repology": "Repology",
    "chocolatey": "Chocolatey",
    "scoop": "Scoop",
    "winget": "winget",
}
SCOOP_BUCKETS = ("Main", "Extras")
ODATA = "{http://schemas.microsoft.com/ado/2007/08/dataservices}"
ODATA_META = "{http://schemas.microsoft.com/ado/2007/08/dataservices/metadata}"
ATOM = "{http://www.w3.org/2005/Atom}"
DEFAULT_CACHE_HOURS = 24
TIMEOUT = 10
# Repositories whose packages are what Windows clients actually install.
WINDOWS_REPOS = ("winget", "chocolatey", "scoop")
# Repology asks for at most one API request per second.
REPOLOGY_INTERVAL = 1.1
# Words that describe the build, not the product: "Firefox (x64 de)", "Notepad++ 64-bit".
NOISE = re.compile(
    r"\((?:[^)]*)\)|\b(?:x64|x86|amd64|arm64|win64|win32|64-bit|32-bit|64 bit|32 bit|en-us|de-de|de|en)\b",
    re.IGNORECASE,
)
VERSION_TOKEN = re.compile(r"\bv?\d+(?:\.\d+)+\w*\b")
VENDORS = {"microsoft", "mozilla", "google", "adobe", "oracle", "videolan", "the", "apache", "igor"}

# After a network error Repology is left alone for a while instead of timing out on every product.
REPOLOGY_PAUSE = 600

_repology_lock = threading.Lock()
_repology_last = 0.0
_repology_paused_until = 0.0


def clean_name(name):
    """Product name without architecture, language and version noise."""
    text = NOISE.sub(" ", str(name or ""))
    text = VERSION_TOKEN.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip(" -_,.")


def slugify(text):
    return re.sub(r"[^a-z0-9+]+", "-", text.casefold()).strip("-")


def name_candidates(name, manufacturer=""):
    """Project names to try, most specific guess first ("Mozilla Firefox (x64 de)" -> firefox, mozilla-firefox)."""
    cleaned = clean_name(name)
    words = cleaned.split()
    vendor_words = {word.casefold() for word in str(manufacturer or "").split()} | VENDORS
    without_vendor = words
    while len(without_vendor) > 1 and without_vendor[0].casefold() in vendor_words:
        without_vendor = without_vendor[1:]
    candidates = []
    for words_variant in (without_vendor, words):
        slug = slugify(" ".join(words_variant))
        for candidate in (slug, slug.replace("-", "")):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
    # Last resort: the first word ("VLC media player" -> vlc); the tooltip shows which project matched.
    if len(without_vendor) > 1 and (first := slugify(without_vendor[0])) and first not in candidates:
        candidates.append(first)
    return candidates[:5]


def package_ids(name, manufacturer=""):
    """Package ids as Chocolatey and Scoop spell them: no separators, "+" as "plus" (notepadplusplus)."""
    ids = []
    for candidate in name_candidates(name, manufacturer):
        for variant in (candidate.replace("-", ""), candidate.replace("+", "plus").replace("-", "")):
            if variant and variant not in ids:
                ids.append(variant)
    return ids[:5]


def winget_ids(name, manufacturer=""):
    """Guessed winget identifiers ("Mozilla Firefox", "Mozilla" -> Mozilla.Firefox); case matters on GitHub."""
    words = clean_name(name).split()
    vendor = (str(manufacturer or "").split() or words[:1] or [""])[0]
    rest = words[1:] if words and words[0].casefold() == vendor.casefold() else words
    product = "".join(re.sub(r"[^\w+]", "", word) for word in rest)
    return [f"{vendor}.{product}"] if vendor and product else []


def numbers(version):
    return tuple(int(part) for part in re.findall(r"\d+", str(version or "")))


def compare(installed, latest):
    """
    "current", "outdated" or "unknown".

    Only the precision of the online version counts: an installed "128.0.3.8945" is current
    against "128.0.3", "127.0" is outdated against "128.0.3".
    """
    have, want = numbers(installed), numbers(latest)
    if not have or not want:
        return "unknown"
    have = (have + (0,) * len(want))[: len(want)]
    return "current" if have >= want else "outdated"


def significant(version):
    """Numbers without trailing zeros: 161.0.0 and 161.0 are the same version."""
    parts = numbers(version)
    while parts and parts[-1] == 0:
        parts = parts[:-1]
    return parts


def newest(versions):
    """Highest version; of equal ones the shortest spelling (161.0 rather than 161.0.0)."""
    versions = [version for version in versions if version]
    return max(versions, key=lambda version: (significant(version), -len(version))) if versions else None


def parse_endoflife(payload):
    """Latest patch version of a non-EOL release cycle (or of any cycle) from an /api/v1/products/<p> answer."""
    result = (payload or {}).get("result") or {}
    releases = result.get("releases") or []
    names = [(release.get("latest") or {}).get("name") for release in releases if not release.get("isEol")]
    return newest(names) or newest((release.get("latest") or {}).get("name") for release in releases)


def parse_repology(packages):
    """Newest version of a Repology project, preferring what the Windows repositories ship."""
    newest_packages = [package for package in packages or () if package.get("status") == "newest"]
    if not newest_packages:
        return None
    windows = [package for package in newest_packages if package.get("repo") in WINDOWS_REPOS]
    counts = Counter(package.get("version") for package in (windows or newest_packages) if package.get("version"))
    if not counts:
        return None
    top = max(counts.values())
    return newest(version for version, count in counts.items() if count == top)


def parse_chocolatey(xml_text, ids, titles):
    """Newest version of a search hit whose id is one of ids or whose title (without "(Install)") is in titles."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None, None
    ids = {value.casefold() for value in ids}
    titles = {value.casefold() for value in titles}
    hits = []
    for entry in root.iter(f"{ATOM}entry"):
        package_id = (entry.findtext(f"{ATOM}title") or "").casefold()
        properties = entry.find(f"{ODATA_META}properties")
        if properties is None:
            continue
        title = re.sub(
            r"\s*\((?:install|portable)\)$", "", properties.findtext(f"{ODATA}Title") or "", flags=re.IGNORECASE
        )
        base_id = re.sub(r"\.(install|portable)$", "", package_id)
        if base_id in ids or title.casefold() in titles:
            hits.append((package_id, properties.findtext(f"{ODATA}Version")))
    return newest(version for _, version in hits), (hits[0][0] if hits else None)


def parse_winget(listing):
    """Highest version folder of a winget-pkgs package directory (sub-packages like "ESR" are skipped)."""
    return newest(
        item.get("name")
        for item in listing or ()
        if item.get("type") == "dir" and re.match(r"^\d+(\.\d+)*", item.get("name") or "")
    )


def combine(found):
    """found: list of {"source", "version", ...}; returns the overall newest version."""
    return newest(entry["version"] for entry in found)


#
# Configuration
#


def plugin_setting(name, default):
    try:
        from netbox.plugins import get_plugin_config

        value = get_plugin_config("netbox_utilities", name)
    except Exception:  # noqa: BLE001 - outside NetBox (tests)
        value = None
    return default if value is None else value


def lookup_enabled():
    return bool(plugin_setting("software_latest_enabled", True))


def configured_sources():
    return [source for source in plugin_setting("software_latest_sources", list(SOURCES)) if source in SOURCES]


def mapping_for(name, mapping=None):
    """
    Manual project names per product, e.g. {"Mozilla Firefox": {"endoflife": "firefox", "repology": "firefox"}}.

    Keys match the product name case-insensitively; False/None as value disables the lookup.
    """
    mapping = plugin_setting("software_latest_mapping", {}) if mapping is None else mapping
    for key, value in (mapping or {}).items():
        if str(key).casefold() == str(name).casefold():
            return value if value else False
    return None


#
# HTTP
#


def user_agent():
    from . import __version__

    return f"netbox-utilities/{__version__} (software version check)"


def ssl_context():
    """
    Certificates are verified against the system CA store, like curl and requests do.

    Python 3.13 turned on VERIFY_X509_STRICT, which rejects CA certificates of many TLS-inspecting
    firewalls ("Basic Constraints of CA cert not marked critical") that the rest of the system accepts.
    """
    context = ssl.create_default_context()
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return context


def opener():
    handlers = [urllib.request.HTTPSHandler(context=ssl_context())]
    try:
        from django.conf import settings

        proxies = getattr(settings, "HTTP_PROXIES", None)
    except Exception:  # noqa: BLE001
        proxies = None
    if proxies:
        handlers.append(urllib.request.ProxyHandler(proxies))
    return urllib.request.build_opener(*handlers)


def fetch_json(url, text=False, headers=None):
    """Parsed JSON (or the text with text=True), None for 404. Other failures raise."""
    request = urllib.request.Request(
        url, headers={"User-Agent": user_agent(), "Accept": "*/*" if text else "application/json", **(headers or {})}
    )
    try:
        with opener().open(request, timeout=TIMEOUT) as response:
            body = response.read().decode("utf-8")
            return body if text else json.loads(body)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def query_endoflife(project, fetch=fetch_json):
    payload = fetch(f"https://endoflife.date/api/v1/products/{urllib.parse.quote(project)}/")
    version = parse_endoflife(payload) if payload else None
    return {"version": version, "url": f"https://endoflife.date/{project}"} if version else None


def query_repology(project, fetch=fetch_json):
    global _repology_last, _repology_paused_until
    with _repology_lock:
        if time.monotonic() < _repology_paused_until:
            raise RuntimeError("pausiert nach einem Netzwerkfehler, nächster Versuch in einigen Minuten")
        wait = _repology_last + REPOLOGY_INTERVAL - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            packages = fetch(f"https://repology.org/api/v1/project/{urllib.parse.quote(project, safe='+')}")
        except Exception:
            _repology_paused_until = time.monotonic() + REPOLOGY_PAUSE
            raise
        finally:
            _repology_last = time.monotonic()
    version = parse_repology(packages) if packages else None
    return {"version": version, "url": f"https://repology.org/project/{project}/versions"} if version else None


def query_chocolatey(name, manufacturer, project=None, fetch=fetch_json):
    """Search by the cleaned name (or the mapped id) and accept exact id or title matches only."""
    ids = [project] if project else package_ids(name, manufacturer)
    cleaned = clean_name(name)
    titles = set() if project else {cleaned, " ".join(cleaned.split()[1:])} - {""}
    term = project or cleaned
    url = (
        "https://community.chocolatey.org/api/v2/Search()?searchTerm="
        + urllib.parse.quote(f"'{term}'")
        + "&targetFramework=''&includePrerelease=false&$filter=IsLatestVersion&$top=20"
    )
    xml_text = fetch(url, text=True)
    version, package_id = parse_chocolatey(xml_text, ids, titles) if xml_text else (None, None)
    if not version:
        return None
    return {"version": version, "project": package_id, "url": f"https://community.chocolatey.org/packages/{package_id}"}


def query_scoop(name, manufacturer, project=None, fetch=fetch_json):
    for package in [project] if project else package_ids(name, manufacturer):
        for bucket in SCOOP_BUCKETS:
            manifest = fetch(
                f"https://raw.githubusercontent.com/ScoopInstaller/{bucket}/master/bucket/{urllib.parse.quote(package)}.json"
            )
            if manifest and manifest.get("version"):
                return {
                    "version": str(manifest["version"]),
                    "project": f"{bucket.lower()}/{package}",
                    "url": f"https://github.com/ScoopInstaller/{bucket}/blob/master/bucket/{package}.json",
                }
    return None


def github_token():
    return plugin_setting("software_latest_github_token", "") or ""


def query_winget(name, manufacturer, project=None, fetch=fetch_json, token=None):
    """Needs a GitHub token: without one GitHub allows only 60 API requests per hour."""
    token = github_token() if token is None else token
    if not token:
        return None
    for identifier in [project] if project else winget_ids(name, manufacturer):
        publisher, _, package = identifier.partition(".")
        if not package:
            continue
        path = f"manifests/{publisher[0].lower()}/{publisher}/{package.replace('.', '/')}"
        listing = fetch(
            f"https://api.github.com/repos/microsoft/winget-pkgs/contents/{urllib.parse.quote(path)}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        )
        version = parse_winget(listing) if isinstance(listing, list) else None
        if version:
            return {
                "version": version,
                "project": identifier,
                "url": f"https://github.com/microsoft/winget-pkgs/tree/master/{path}",
            }
    return None


# Sources asked once per guessed project name ...
QUERIES = {"endoflife": query_endoflife, "repology": query_repology}
# ... and sources that derive their own ids from product name and manufacturer.
PRODUCT_QUERIES = {"chocolatey": query_chocolatey, "scoop": query_scoop, "winget": query_winget}


def find_latest(name, manufacturer="", sources=None, mapping=None, fetch=fetch_json):
    """
    Ask every source for the product; returns {"latest", "found": [...], "errors": [...], "unreachable"}.

    "unreachable" means no source answered at all; a source that answered "unknown" counts as answered.
    Without a manual mapping the guessed names are tried one after another until a source knows one.
    """
    sources = configured_sources() if sources is None else sources
    manual = mapping_for(name, mapping)
    found, errors, answered = [], [], 0
    if manual is False:
        return {"latest": None, "found": [], "errors": [], "disabled": True}
    for source in sources:
        if isinstance(manual, dict) and not manual.get(source):
            continue
        mapped = manual[source] if isinstance(manual, dict) else None
        if source == "winget" and not github_token():
            continue
        if source in PRODUCT_QUERIES:
            try:
                hit = PRODUCT_QUERIES[source](name, manufacturer, project=mapped, fetch=fetch)
            except Exception as error:  # noqa: BLE001 - network problems must not break the page
                errors.append(f"{SOURCE_LABELS[source]}: {error}")
                continue
            answered += 1
            if hit:
                found.append({"source": source, "label": SOURCE_LABELS[source], **hit})
            continue
        for project in [mapped] if mapped else name_candidates(name, manufacturer):
            try:
                hit = QUERIES[source](project, fetch=fetch)
            except Exception as error:  # noqa: BLE001 - network problems must not break the page
                errors.append(f"{SOURCE_LABELS[source]}: {error}")
                break
            if hit:
                found.append({"source": source, "label": SOURCE_LABELS[source], "project": project, **hit})
                answered += 1
                break
        else:
            answered += 1
    return {
        "latest": combine(found),
        "found": found,
        "errors": errors,
        "unreachable": bool(errors) and not answered,
    }


def cache_key(name, manufacturer):
    digest = hashlib.sha1(f"{name}|{manufacturer}".casefold().encode()).hexdigest()
    return f"netbox_utilities:software_latest:{digest}"


def lookup(name, manufacturer="", refresh=False):
    """find_latest() with the Django cache; lookups with errors are cached for one hour only."""
    from django.core.cache import cache
    from django.utils import timezone

    key = cache_key(name, manufacturer)
    if not refresh and (cached := cache.get(key)) is not None:
        return {**cached, "cached": True}
    result = find_latest(name, manufacturer)
    result["checked"] = timezone.now().isoformat(timespec="minutes")
    hours = float(plugin_setting("software_latest_cache_hours", DEFAULT_CACHE_HOURS))
    cache.set(key, result, int(3600 if result["errors"] else hours * 3600))
    return {**result, "cached": False}
