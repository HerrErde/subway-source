import os
import re
import sys
import hashlib
import argparse
import json
from bs4 import BeautifulSoup

IMPERSONATE_CANDIDATES = ("safari17_0", "safari15_5", "chrome")
_impersonate_index = 0


def create_cf_session():
    from curl_cffi.requests import Session

    return Session(impersonate=IMPERSONATE_CANDIDATES[_impersonate_index])


SESSION = create_cf_session()


def rotate_session():
    """Switch to the next TLS fingerprint. False once candidates are exhausted."""
    global SESSION, _impersonate_index
    if _impersonate_index + 1 >= len(IMPERSONATE_CANDIDATES):
        return False
    _impersonate_index += 1
    SESSION.close()
    SESSION = create_cf_session()
    return True


def fetch_page(url):
    while True:
        response = SESSION.get(url)
        challenged = (
            response.status_code == 403 and "Just a moment" in response.text[:2000]
        )
        if not (challenged and rotate_session()):
            break
    if response.status_code == 429:
        print("Rate limited", file=sys.stderr)
        sys.exit(1)
    if response.status_code == 404:
        print("App dosn't exist", file=sys.stderr)
        sys.exit(1)
    if response.status_code != 200:
        print(f"Failed to fetch {url} ({response.status_code})", file=sys.stderr)
        sys.exit(1)
    return BeautifulSoup(response.text, "html.parser")


def get_apk_download_page(soup, apk_type):
    table_divs = soup.find_all(
        "div", class_="table-cell rowheight addseparator expand pad dowrap-break-all"
    )
    if not table_divs:
        print("No download entries found.", file=sys.stderr)
        sys.exit(1)

    badge_text = "APK" if apk_type == "apk" else "BUNDLE"
    badge_class = "apkm-badge" if apk_type == "apk" else "apkm-badge success"

    for div in table_divs:
        badge = div.find(
            "span", class_=badge_class, string=lambda t: t and badge_text in t
        )
        if badge:
            a_tag = div.find("a", class_="accent_color")
            if a_tag and a_tag.get("href"):
                return a_tag["href"]

    print(f"{apk_type} download URL not found.", file=sys.stderr)
    sys.exit(1)


def get_download_links(download_page_url, apkm):
    soup = fetch_page(download_page_url)

    download_btn = soup.select_one("a.downloadButton[href]")
    if not download_btn:
        raise RuntimeError("Download link not found")

    url2 = download_btn["href"]

    safe_div = soup.select_one("#safeDownload")
    if not safe_div:
        raise RuntimeError("safeDownload modal not found")

    # Find the correct hash section header
    header_text = "APK bundle file hashes" if apkm else "APK file hashes"
    header = safe_div.find(lambda t: t.name == "h4" and header_text in t.get_text())

    if not header:
        raise RuntimeError("Hash section not found")

    # SHA-256 is the span after the line containing 'SHA-256:'
    sha256_line = header.find_next(string=lambda s: s and "SHA-256:" in s)
    sha256 = sha256_line.find_next("span", class_="wordbreak-all").get_text(strip=True)

    return url2, sha256


def sha256_verify(file_path, expected_hash):
    if not os.path.exists(file_path):
        return False
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest().lower() == expected_hash.lower()


def download_file(url, file_path, referer=None):
    while True:
        response = SESSION.get(url, stream=True)
        challenged = (
            response.status_code == 403 and "Just a moment" in response.text[:2000]
        )
        if not (challenged and rotate_session()):
            break
    if response.status_code == 403:
        print(f"Download blocked (403) for {url}", file=sys.stderr)
        sys.exit(1)
    response.raise_for_status()

    with open(file_path, "wb") as f:
        for chunk in response.iter_content(chunk_size=262144):
            if chunk:
                f.write(chunk)


def resolve_package_search(soup):
    row = soup.select_one(".listWidget .appRow h5.appRowTitle a[href]")
    if not row:
        raise RuntimeError("No app found in package search")

    return row["href"]


def resolve_latest_version(soup):
    version = extract_version_from_page(soup)
    if version:
        return version

    # find the main listWidget container
    widget = soup.select_one("div.listWidget.p-relative")
    if not widget:
        raise RuntimeError("No listWidget found on app page")

    # get the first appRow link inside this widget
    row = widget.select_one(".appRow h5.appRowTitle a[href]")
    if row:
        return row["href"]

    raise RuntimeError("No latest version found in listWidget")


def prase_version(path):
    if isinstance(path, str):
        match = re.search(r"\d+(?:\.\d+)+(?:[._-]?\d+)*", path)
        if match:
            return match.group(0)

    last = path.strip("/").split("/")[-1]
    if last.endswith("-release"):
        last = last[: -len("-release")]
    parts = last.split("-")
    return ".".join(p for p in parts if p.isdigit())


def extract_version_from_page(soup):
    candidates = []

    active = soup.select_one("#breadcrumbs .active.accent_color")
    if active:
        candidates.append(active.get_text(" ", strip=True))

    for selector in [
        "#breadcrumbs .active",
        ".breadcrumbs .active",
        ".app-version",
        ".version-name",
    ]:
        node = soup.select_one(selector)
        if node:
            candidates.append(node.get_text(" ", strip=True))

    for meta in soup.select(
        'meta[property="og:title"], meta[name="twitter:title"], meta[property="og:description"]'
    ):
        content = meta.get("content", "").strip()
        if content:
            candidates.append(content)

    for script in soup.find_all("script", type="application/ld+json"):
        if not script.string:
            continue
        try:
            payload = json.loads(script.string)
        except (TypeError, ValueError):
            continue

        def walk(obj):
            if isinstance(obj, dict):
                for key, value in obj.items():
                    if key == "softwareVersion":
                        candidates.append(str(value))
                    walk(value)
            elif isinstance(obj, list):
                for item in obj:
                    walk(item)

        walk(payload)

    for value in candidates:
        if not value:
            continue
        match = re.search(r"\d+(?:\.\d+)+(?:[._-]?\d+)*", value)
        if match:
            return match.group(0)

    return None


def get_graph_item(soup, t):
    appjson = next(
        (
            json.loads(s.string)
            for s in soup.find_all("script", type="application/ld+json")
            if s.string
        ),
        None,
    )

    if not appjson:
        return None

    graph = appjson.get("@graph", [])
    return next((x for x in graph if x.get("@type") == t), None)


def detect_apk_type(soup):
    badges = [b.get_text(strip=True).upper() for b in soup.select(".apkm-badge")]

    if any("APK" in b and "BUNDLE" not in b for b in badges):
        return "apk"
    elif any("BUNDLE" in b for b in badges):
        return "bundle"
    else:
        print("No APK or bundle found on page.", file=sys.stderr)
        sys.exit(1)


def list_versions(args):
    if args.package:
        search_url = f"https://www.apkmirror.com/"
        soup = fetch_page(
            search_url,
            params={"post_type": "app_release", "searchtype": "app", "s": args.package},
        )
        app_rel = resolve_package_search(soup)
        app_url = f"https://www.apkmirror.com{app_rel}"
    elif args.org and args.app:
        app_url = f"https://www.apkmirror.com/apk/{args.org}/{args.app}/"
    else:
        print("Provide --package or --org/--app to list versions.", file=sys.stderr)
        sys.exit(1)

    soup = fetch_page(app_url)

    widget = soup.select_one("div.listWidget.p-relative")
    if not widget:
        print("No version list found on app page.", file=sys.stderr)
        sys.exit(1)

    rows = widget.select(".appRow h5.appRowTitle a[href]")
    if not rows:
        print("No versions found.", file=sys.stderr)
        sys.exit(1)

    seen = set()
    for a in rows:
        href = a.get("href", "")
        version = prase_version(href)
        if version and version not in seen:
            seen.add(version)
            print(version)


def download(args):
    if args.org and args.app and args.version:
        version_url = (
            f"https://www.apkmirror.com/apk/{args.org}/{args.app}/"
            f"{args.app}-{args.version}-release"
        )

    elif args.package:
        search_url = f"https://www.apkmirror.com/"
        soup = fetch_page(
            search_url,
            params={"post_type": "app_release", "searchtype": "app", "s": args.package},
        )

        app_rel = resolve_package_search(soup)
        app_url = f"https://www.apkmirror.com{app_rel}"

        app_soup = fetch_page(app_url)

        """
        items = (get_graph_item(soup, "BreadcrumbList") or {}).get(
            "itemListElement", []
        )
        app_name = items[3]["name"] if len(items) > 3 else None
        """
        latest_rel = resolve_latest_version(app_soup)
        version = prase_version(latest_rel)
        # prints the version name
        print(f"Found Version: {version}")

        if args.version:
            # print(f"Found: {app_name} Version: {args.version}")
            parts = latest_rel.rstrip("/").split("/")
            last = parts[-1].split("-")

            prefix = "-".join(last[:-4])

            new_last = f"{prefix}-{args.version}-release"
            parts[-1] = new_last
            version_url = "https://www.apkmirror.com" + "/".join(parts) + "/"
        else:
            # print(f"Found: {app_name} Version: {version}")
            if isinstance(latest_rel, str) and latest_rel.startswith("/"):
                version_url = f"https://www.apkmirror.com{latest_rel}"
            else:
                version_url = f"https://www.apkmirror.com/apk/{args.org}/{args.app}/{args.app}-{version}-release/"

    soup = fetch_page(version_url)

    if args.apkm:
        apktype = "bundle"
    else:
        apktype = detect_apk_type(soup)

    print(f"Found type: {apktype}")

    url1 = get_apk_download_page(soup, apktype)
    download_page_url = f"https://www.apkmirror.com{url1}"

    apkm = True if args.apkm or apktype == "bundle" else False

    url2, sha256 = get_download_links(download_page_url, apkm)
    final_download_page = f"https://www.apkmirror.com{url2}"

    soup = fetch_page(final_download_page)
    link_tag = soup.select_one("#download-link")
    if not link_tag or not link_tag.get("href"):
        print("Final download link not found.", file=sys.stderr)
        sys.exit(1)
    apk_url = f"https://www.apkmirror.com{link_tag['href']}"

    if args.output:
        file_path = args.output
    else:
        last_component = version_url.rstrip("/").split("/")[-1]
        if last_component.endswith("-release"):
            last_component = last_component[: -len("-release")]
        ext = ".apkm" if apktype == "bundle" else ".apk"
        file_path = f"{last_component}{ext}"

    if sha256_verify(file_path, sha256) and not args.force:
        print(f"File '{file_path}' already exists and SHA-256 verified.")
        return

    print("Downloading...")
    download_file(apk_url, file_path, referer=final_download_page)

    if not sha256_verify(file_path, sha256):
        print("SHA-256 mismatch! File may be corrupt or tampered.", file=sys.stderr)
        sys.exit(1)

    print(f"Download completed successfully: {file_path}")


def main():
    parser = argparse.ArgumentParser(
        description="Download APK or bundle from APKMirror"
    )
    parser.add_argument("-p", "--package", help="The app package name")
    parser.add_argument("--org", help="Organization (e.g., sybo-games)")
    parser.add_argument("--app", help="App name (e.g., subway-surfers)")
    parser.add_argument("-v", "--version", default=None, help="Version (X-Y-Z)")
    parser.add_argument("-o", "--output", help="Output file path")
    parser.add_argument("--apkm", action="store_true", help="Download the Apkm file")
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Force downloading file, even when it already exists",
    )
    parser.add_argument(
        "-l",
        "--list",
        action="store_true",
        help="List available versions for the app",
    )
    args = parser.parse_args()

    if args.list:
        if not args.package and not (args.org and args.app):
            print(
                "List requires --package or --org/--app.",
                file=sys.stderr,
            )
            sys.exit(1)
        try:
            list_versions(args)
        except KeyboardInterrupt:
            print("Script terminated by user.", file=sys.stderr)
            sys.exit(1)
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        return

    if args.version and not re.match(r"^\d{1,2}-\d{1,2}-\d{1,2}$", args.version):
        print("Invalid version format. Use X-Y-Z (e.g., 3-57-0).", file=sys.stderr)
        sys.exit(1)

    if args.package:
        pass
    elif args.org and args.app and args.version:
        pass
    else:
        print(
            "Invalid arguments. Use either:\n"
            "  --package <package.name> --version X-Y-Z\n"
            "or:\n"
            "  --org <org> --app <app> --version X-Y-Z",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        download(args)
    except KeyboardInterrupt:
        print("Script terminated by user.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
