"""Regression checks for base-only updates and failure handling."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import update_image_pins as updater


class PinTests(unittest.TestCase):
    """Keep source pins and independently configured build images intact."""

    def test_independent_base_and_builder(self):
        """Refresh both tagged references without changing source metadata."""
        config = {
            "plugin": [{"version": "0.16.0", "commit": "keep", "sha256": "keep"}],
            "python": [{"version": "3.15.2", "image": "python"}],
            "distributions": {"alma": {"base": "runtime", "build_base": "builder"}},
        }
        with patch.object(
            updater, "current_base_digest", side_effect=lambda ref: ref + "-new"
        ) as resolve:
            self.assertEqual(len(updater.update_base_images(config)), 3)
        self.assertEqual(
            [c.args[0] for c in resolve.call_args_list], ["runtime", "builder", "python"]
        )
        self.assertEqual(
            config["plugin"][0],
            {"version": "0.16.0", "commit": "keep", "sha256": "keep"},
        )

    def test_invalid_registry_digest(self):
        """Reject truncated registry digest responses."""
        with patch.object(
            updater,
            "fetch_response",
            return_value=("{}", {"docker-content-digest": "sha256:aa"}),
        ):
            with self.assertRaises(RuntimeError):
                updater.current_base_digest("docker.io/almalinux:10@sha256:" + "a" * 64)

    def test_check_and_failure_never_write(self):
        """Leave the manifest intact in check mode and after a failed lookup."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "images.json"
            original = json.dumps(
                {
                    "distributions": {
                        "alma": {"base": "runtime", "build_base": "builder"}
                    }
                }
            )
            path.write_text(original)
            with patch(
                "sys.argv", ["updater", "--config", str(path), "--check"]
            ), patch.object(updater, "current_base_digest", return_value="new"):
                self.assertEqual(updater.main(), 1)
            self.assertEqual(path.read_text(), original)
            with patch("sys.argv", ["updater", "--config", str(path)]), patch.object(
                updater,
                "current_base_digest",
                side_effect=["new", RuntimeError("unavailable")],
            ):
                with self.assertRaises(RuntimeError):
                    updater.main()
            self.assertEqual(path.read_text(), original)


PIN = "@sha256:" + "a" * 64
TAGS = [
    "3.15-tumbleweed",
    "3.15.2-tumbleweed",
    "3.15.3-tumbleweed",
    "3.15.10-alma",
    "3.15.4-tumbleweed-sha-abc1234",
    "3.14.9-tumbleweed",
    "3.14.11-tumbleweed",
    "3.13.18-tumbleweed",
    "3.155.1-tumbleweed",
]


def python_entry(version: str, series: str) -> dict:
    """Build a Python entry in the shape images.json uses."""
    return {
        "version": version,
        "series": series,
        "image": f"docker.io/pcm0/python:{version}-tumbleweed{PIN}",
    }


class PythonPatchTests(unittest.TestCase):
    """Pick up new patch releases of each configured Python series."""

    def test_newest_patch_in_series_and_os(self):
        """Ignore other series, other OS suffixes and rolling sha tags."""
        self.assertEqual(
            updater.newest_python_patch(python_entry("3.15.2", "3.15"), TAGS), "3.15.3"
        )
        self.assertEqual(
            updater.newest_python_patch(python_entry("3.14.10", "3.14"), TAGS), "3.14.11"
        )

    def test_current_or_newer_is_left_alone(self):
        """Never downgrade, and report nothing when already current."""
        self.assertIsNone(
            updater.newest_python_patch(python_entry("3.13.18", "3.13"), TAGS)
        )
        self.assertIsNone(
            updater.newest_python_patch(python_entry("3.14.12", "3.14"), TAGS)
        )

    def test_numeric_not_lexical_ordering(self):
        """Treat 3.15.10 as newer than 3.15.9."""
        tags = ["3.15.9-tumbleweed", "3.15.10-tumbleweed"]
        self.assertEqual(
            updater.newest_python_patch(python_entry("3.15.9", "3.15"), tags), "3.15.10"
        )

    def test_bump_rewrites_tag_then_digest_is_refreshed(self):
        """Bump version and tag, list tags once per repository, then re-pin."""
        config = {
            "distributions": {},
            "python": [python_entry("3.15.2", "3.15"), python_entry("3.13.18", "3.13")],
        }
        with patch.object(updater, "list_tags", return_value=TAGS) as list_tags:
            changes = updater.bump_python_versions(config)
        self.assertEqual(list_tags.call_count, 1)
        self.assertEqual(changes, ["python 3.15: 3.15.2 -> 3.15.3"])
        self.assertEqual(config["python"][0]["version"], "3.15.3")
        self.assertEqual(
            config["python"][0]["image"], f"docker.io/pcm0/python:3.15.3-tumbleweed{PIN}"
        )
        with patch.object(
            updater, "current_base_digest", side_effect=lambda ref: ref + "-new"
        ) as resolve:
            updater.update_base_images(config)
        self.assertEqual(
            resolve.call_args_list[0].args[0],
            f"docker.io/pcm0/python:3.15.3-tumbleweed{PIN}",
        )

    def test_list_tags_follows_pagination(self):
        """Follow registry Link headers until the last page."""
        pages = [
            (
                json.dumps({"tags": ["a"]}),
                {"link": '</v2/pcm0/python/tags/list?n=1&last=a>; rel="next"'},
            ),
            (json.dumps({"tags": ["b"]}), {}),
        ]
        with patch.object(updater, "registry_get", side_effect=pages) as get:
            self.assertEqual(
                updater.list_tags(f"docker.io/pcm0/python:3.15.2-tumbleweed{PIN}"),
                ["a", "b"],
            )
        self.assertEqual(
            get.call_args_list[1].args[0],
            "https://registry-1.docker.io/v2/pcm0/python/tags/list?n=1&last=a",
        )

    def test_check_mode_reports_version_bump(self):
        """Check mode fails on a pending bump and leaves the file untouched."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "images.json"
            original = json.dumps(
                {"distributions": {}, "python": [python_entry("3.15.2", "3.15")]}
            )
            path.write_text(original)
            with patch(
                "sys.argv", ["updater", "--config", str(path), "--check"]
            ), patch.object(updater, "list_tags", return_value=TAGS), patch.object(
                updater, "current_base_digest", side_effect=lambda ref: ref
            ):
                self.assertEqual(updater.main(), 1)
            self.assertEqual(path.read_text(), original)


if __name__ == "__main__":
    unittest.main()
