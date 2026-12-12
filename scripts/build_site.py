#!/usr/bin/env python3
"""Stage public, static pages and the manual-install ZIP in a new directory."""

import argparse
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

from build_release import SEMVER, SLUG, read_release_file, release_archives


PUBLIC_FILES = (
    "index.html",
    "ru/index.html",
    "styles.css",
    "demo/index.html",
    "examples/contacts.vcf",
)


def public_https_url(raw):
    parsed = urlsplit(raw)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or any(character.isspace() for character in raw)
    ):
        raise argparse.ArgumentTypeError("use a public HTTPS URL without credentials, query, or hash")
    return raw.rstrip("/")


def site_files(version, site_url, repository_url):
    files = {name: read_release_file(Path("public") / name) for name in PUBLIC_FILES}
    translated = {"en": "index.html", "ru": "ru/index.html"}
    urls = {"en": f"{site_url}/", "ru": f"{site_url}/ru/"} if site_url else {}
    for language, path in translated.items():
        metadata = []
        if urls:
            metadata.append(f'<link rel="canonical" href="{escape(urls[language])}">')
            for code, url in urls.items():
                metadata.append(f'<link rel="alternate" hreflang="{code}" href="{escape(url)}">')
            metadata.append(f'<link rel="alternate" hreflang="x-default" href="{escape(urls["en"])}">')

        repo_link = ""
        if repository_url:
            label = "Исходный код" if language == "ru" else "Source code"
            repo_link = f'<a href="{escape(repository_url)}">{label}</a>'
        files[path] = (
            files[path].decode("utf-8")
            .replace("<!-- SEARCH_METADATA -->", "\n  ".join(metadata))
            .replace("<!-- REPOSITORY_LINK -->", repo_link)
            .encode("utf-8")
        )

    if urls:
        sitemap_urls = "".join(f"  <url><loc>{escape(url)}</loc></url>\n" for url in urls.values())
        files["sitemap.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"{sitemap_urls}</urlset>\n"
        ).encode("utf-8")

    files[f"downloads/{SLUG}.zip"] = release_archives(version)[f"{SLUG}-{version}.zip"]
    files[".nojekyll"] = b""
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="Version of the included skill ZIP")
    parser.add_argument("--out", type=Path, required=True, help="New staging directory")
    parser.add_argument("--site-url", type=public_https_url, help="Deployed site base for sitemap and canonical links")
    parser.add_argument("--repository-url", type=public_https_url, help="Published source repository")
    args = parser.parse_args()
    if not SEMVER.fullmatch(args.version):
        parser.error("--version must have three numeric components, for example 0.1.0")
    if bool(args.site_url) != bool(args.repository_url):
        parser.error("provide both public URLs for deployment, or neither for a local preview")

    try:
        files = site_files(args.version, args.site_url, args.repository_url)
        args.out.mkdir(parents=True)
        for path, content in files.items():
            destination = args.out / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as stream:
                stream.write(content)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Site build failed: {error}\n")
    print(f"Staged {len(files)} public files in {args.out}")


if __name__ == "__main__":
    main()
