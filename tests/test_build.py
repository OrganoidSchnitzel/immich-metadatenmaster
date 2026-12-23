"""Which build is running, shown on the Settings page."""

import re

import pytest
from fastapi.testclient import TestClient

from immich_metadatenmaster import __version__
from immich_metadatenmaster.build import current
from immich_metadatenmaster.web.app import create_app

COMMIT = "4e2c13ce5ff0cfab6222121dff783ea9d9193546"


def line(guesser) -> str:
    with TestClient(create_app(guesser)) as c:
        return " ".join(re.search(r'<p id="build".*?</p>', c.get("/settings").text, re.S)[0].split())


def test_docker_image(guesser, monkeypatch):
    monkeypatch.setenv("BUILD_COMMIT", COMMIT)
    monkeypatch.setenv("BUILD_DATE", "2026-12-22T11:24:05Z")
    text = line(guesser)
    # The build time in the time zone of the settings (Berlin).
    assert f"Immich Metadatenmaster {__version__} · built 2026-12-22 12:24 · <a href=" in text
    assert f"/commit/{COMMIT}" in text and ">4e2c13c</a>" in text


def test_other_installations(guesser, monkeypatch):
    monkeypatch.delenv("BUILD_COMMIT", raising=False)
    monkeypatch.setenv("BUILD_DATE", "")
    assert f"{__version__} · not an official Docker image</p>" in line(guesser)


@pytest.mark.parametrize("commit", ["", "main", "x/../../evil", "4e2c"])
def test_only_a_commit_is_linked(commit):
    assert current({"BUILD_COMMIT": commit}).url == ""
