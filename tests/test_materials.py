"""Exercise public downloads in-process, without sockets, keys or real datasets."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import devstatus as ds
import materials


class MaterialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ds.BASE, prefix=".test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "format"
        (self.folder / "versions").mkdir(parents=True)
        redirect = patch.object(materials, "ROOT", self.root)
        redirect.start()
        self.addCleanup(redirect.stop)
        self.index = {"collection": "format", "releases": []}
        self.pin = self.publish("v1", "old")

    def publish(self, version, text):
        data = {"collection": "format", "version": version, "upstream": "synthetic",
                "license": "demo", "items": [{"id": "rule", "title": "Example", "text": text}]}
        raw = json.dumps(data).encode()
        (self.folder / "versions" / (version + ".json")).write_bytes(raw)
        ref = {"version": version, "sha256": hashlib.sha256(raw).hexdigest()}
        self.index["releases"].append(ref)
        (self.folder / "index.json").write_text(json.dumps(self.index))
        return {"collection": "format", "item": "rule", **ref}

    def request(self, path, method="GET"):
        meta = []
        result = materials.application({"PATH_INFO": path, "REQUEST_METHOD": method},
                                       lambda code, headers: meta.extend([int(code[:3]), dict(headers)]))
        return (*meta, b"".join(result))

    def test_offline_download_matches_local_bytes_and_api(self):
        api = json.loads((ds.BASE / "materials.openapi.json").read_text())
        self.assertTrue(api["openapi"].startswith("3.1."))
        for path, operation in api["paths"].items():
            code, headers, data = self.request(path.format(collection="format", version="v1"))
            self.assertEqual(code, 200)
            self.assertEqual(set(operation), {"get"})
            responses = operation["get"]["responses"]
            self.assertEqual(set(responses), {"200", "404", "405", "409", "500"})
            self.assertTrue(set(responses["200"]["headers"]) <= headers.keys())
            self.assertIn("X-Content-Type-Options", responses["200"]["headers"])
            if "version}" in path:
                self.assertIn("Content-Disposition", responses["200"]["headers"])
            schema = operation["get"]["responses"]["200"]["content"]["application/json"]["schema"]
            definition = api["components"]["schemas"][schema["$ref"].split("/")[-1]]
            self.assertEqual(set(definition["required"]), set(json.loads(data)))
            if "version}" in path:
                self.assertEqual(data, (self.folder / "versions/v1.json").read_bytes())
                self.assertEqual(headers["ETag"], '"' + self.pin["sha256"] + '"')
            else:
                self.assertEqual(json.loads(data), self.index)
        self.assertEqual(len(api["paths"]), 2)

    def test_new_release_cannot_override_pin(self):
        pin2 = self.publish("v2", "updated")
        with patch.object(materials, "application", side_effect=AssertionError("API called")):
            self.assertEqual(materials.local_item(self.pin)["text"], "old")
            self.assertEqual(materials.local_item(pin2)["text"], "updated")
            with self.assertRaisesRegex(ValueError, "pinned"):
                materials.local_item({**pin2, "sha256": self.pin["sha256"]})

    def test_local_file_works_without_any_publication(self):
        (self.folder / "index.json").unlink()
        self.assertEqual(materials.local_item(self.pin)["text"], "old")
        self.assertEqual(self.request("/materials/format/versions/v1")[0], 404)
        with self.assertRaises(ValueError):
            materials.local_item({**self.pin, "collection": "../private"})

    def test_unlisted_rewritten_missing_and_duplicated_release(self):
        endpoint = "/materials/format/versions/"
        (self.folder / "versions/v2.json").write_text("{}")
        self.assertEqual(self.request(endpoint + "v2")[0], 404)
        path = self.folder / "versions/v1.json"
        path.write_text("{}")
        self.assertEqual(self.request(endpoint + "v1")[0], 409)
        path.unlink()
        self.assertEqual(self.request(endpoint + "v1")[0], 404)
        self.index["releases"] *= 2
        (self.folder / "index.json").write_text(json.dumps(self.index))
        self.assertEqual(self.request(endpoint[:-1])[0], 409)

    def test_rejects_links_paths_writes_and_unexpected_fields(self):
        for bad in ("../format", ".git", "abc/../format", "a%2fb", "X", ".."):
            self.assertEqual(self.request("/materials/" + bad + "/versions")[0], 404)
        self.assertEqual(self.request("/materials/format/versions", "POST")[0], 405)
        self.assertEqual(self.request("/materials/format/versions/v1")[0], 200)
        file = self.folder / "versions/v1.json"
        file.unlink()
        file.symlink_to(self.folder / "index.json")
        code, _, error = self.request("/materials/format/versions/v1")
        self.assertEqual((code, json.loads(error)), (409, {"error": "invalid_pack"}))
        self.index["internal"] = "not for publication"
        (self.folder / "index.json").write_text(json.dumps(self.index))
        code, _, body = self.request("/materials/format/versions")
        self.assertEqual(code, 409)
        self.assertEqual(json.loads(body), {"error": "invalid_pack"})
        self.assertNotIn(b"internal", body)


    def test_partial_withdrawal_keeps_other_versions_published(self):
        self.publish("v2", "new")
        real = materials.pack
        def withdraw(*args):
            result = real(*args)
            self.index["releases"].pop(0)
            (self.folder / "index.json").write_text(json.dumps(self.index))
            return result
        url = "/materials/format/versions/"
        with patch.object(materials, "pack", side_effect=withdraw) as operation:
            code, headers, body = self.request(url + "v1")
            operation.assert_called_once()
        self.assertEqual(code, 404)
        self.assertNotIn(b"old", body)
        self.assertNotIn("ETag", headers)
        self.assertEqual(self.request(url + "v2")[0], 200)

    def test_storage_errors_are_not_integrity_conflicts(self):
        for error in (PermissionError("private marker"), OSError("private marker")):
            with patch.object(materials, "read_file", side_effect=error) as read:
                code, headers, body = self.request("/materials/format/versions/v1")
                read.assert_called_once()
            self.assertEqual((code, json.loads(body)), (500, {"error": "io_error"}))
            self.assertNotIn("ETag", headers)

    def test_withdrawn_release_during_download_is_not_sent(self):
        real = materials.pack
        def withdraw(*args):
            result = real(*args)
            (self.folder / "index.json").unlink()
            return result
        with patch.object(materials, "pack", side_effect=withdraw) as operation:
            code, headers, raw = self.request("/materials/format/versions/v1")
            operation.assert_called_once()
        self.assertEqual(code, 404)
        self.assertNotIn("ETag", headers)
        self.assertNotIn(b"old", raw)
        self.assertEqual(materials.local_item(self.pin)["text"], "old")

    def test_changed_release_index_during_download_is_a_conflict(self):
        real = materials.pack
        def replace(*args):
            result = real(*args)
            self.index["releases"][0]["sha256"] = "a" * 64
            (self.folder / "index.json").write_text(json.dumps(self.index))
            return result
        with patch.object(materials, "pack", side_effect=replace) as operation:
            code, headers, raw = self.request("/materials/format/versions/v1")
            operation.assert_called_once()
        self.assertEqual(code, 409)
        self.assertNotIn("Content-Disposition", headers)
        self.assertNotIn(b"old", raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
