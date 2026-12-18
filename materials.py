"""Read-only public material packs. No server startup, remote requests or project data."""
import hashlib
import json
import re

import devstatus as ds

ROOT = ds.BASE / ".local" / "public-materials"
NAME = r"[a-z0-9][a-z0-9._-]{0,79}"


def slug(value):
    ds.require(isinstance(value, str) and re.fullmatch(NAME, value), "invalid material identifier")
    return value


def read_file(path):
    with ds.reader(path, ds.local_path) as (stream, _):
        raw = stream.read()
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=ds.unique)
    ds.require(isinstance(obj, dict), "invalid material file")
    return raw, obj


def listing(collection):
    raw, row = read_file(ROOT / slug(collection) / "index.json")
    ds.require(set(row) == {"collection", "releases"} and row["collection"] == collection
               and isinstance(row["releases"], list) and row["releases"], "invalid release list")
    versions = {}
    for release in row["releases"]:
        ds.require(isinstance(release, dict) and set(release) == {"version", "sha256"},
                   "invalid release")
        version = slug(release["version"])
        ds.require(version not in versions, "duplicate release")
        versions[version] = ds.sha(release["sha256"])
    return raw, versions


def pack(collection, version, expected):
    """Check the original bytes against either a project pin or a published digest."""
    slug(collection)
    slug(version)
    ds.sha(expected)
    raw, row = read_file(ROOT / collection / "versions" / (version + ".json"))
    digest = hashlib.sha256(raw).hexdigest()
    ds.require(digest == expected, "pinned pack changed")
    ds.require(set(row) == {"collection", "version", "upstream", "license", "items"}
               and row["collection"] == collection and row["version"] == version
               and isinstance(row["items"], list) and row["items"], "wrong material pack")
    ds.text(row["license"])
    ds.text(row["upstream"])
    ids = set()
    for item in row["items"]:
        ds.require(isinstance(item, dict) and set(item) == {"id", "title", "text"}
                   and slug(item["id"]) not in ids, "invalid or duplicate item")
        ds.text(item["title"])
        ds.text(item["text"])
        ids.add(item["id"])
    return raw, row, digest


def local_item(reference):
    ds.require(isinstance(reference, dict) and
               set(reference) == {"collection", "version", "item", "sha256"}, "invalid pack pin")
    _, data, _ = pack(reference["collection"], reference["version"], reference["sha256"])
    key = slug(reference["item"])
    for row in data["items"]:
        if row["id"] == key:
            return {**row, "license": data["license"], "upstream": data["upstream"]}
    raise FileNotFoundError("material item missing")


def application(environ, start_response):
    """Optional WSGI download surface. Only explicitly listed public versions are served."""
    path = environ.get("PATH_INFO", "")
    match = re.fullmatch(r"/materials/(" + NAME + r")/versions(?:/(" + NAME + r"))?", path)
    headers = [("Content-Type", "application/json"), ("X-Content-Type-Options", "nosniff")]
    if environ.get("REQUEST_METHOD") != "GET":
        status, body = "405 Method Not Allowed", b'{"error":"read_only"}'
        headers.append(("Allow", "GET"))
    elif not match:
        status, body = "404 Not Found", b'{"error":"unknown_path"}'
    else:
        collection, version = match.groups()
        try:
            index, releases = listing(collection)
            body = index
            if version:
                if version not in releases:
                    raise FileNotFoundError("unlisted material version")
                body, _, sha = pack(collection, version, releases[version])
                current, published = listing(collection)
                if version not in published:
                    raise FileNotFoundError("release withdrawn")
                ds.require(current == index, "publication changed during download")
                headers.extend([("ETag", '"' + sha + '"'),
                                ("Content-Disposition", f'attachment; filename="{collection}-{version}.json"')])
            status = "200 OK"
        except FileNotFoundError:
            status, body = "404 Not Found", b'{"error":"missing"}'
        except (ValueError, TypeError, KeyError, IsADirectoryError, NotADirectoryError, RecursionError):
            status, body = "409 Conflict", b'{"error":"invalid_pack"}'
        except OSError:
            status, body = "500 Internal Server Error", b'{"error":"io_error"}'
    start_response(status, headers + [("Content-Length", str(len(body)))])
    return [body]
