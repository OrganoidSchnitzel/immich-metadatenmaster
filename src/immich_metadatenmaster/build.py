"""Which build of the tool is running. The Docker image gets its commit and build time as environment
variables (see Dockerfile and ci.yml); other installations only know the version number."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Mapping

from . import __version__

REPOSITORY = "https://github.com/OrganoidSchnitzel/immich-metadatenmaster"


@dataclass(frozen=True)
class Build:
    version: str
    commit: str = ""
    built_at: str = ""  # ISO 8601, UTC

    @property
    def short_commit(self) -> str:
        return self.commit[:7]

    @property
    def url(self) -> str:
        """The commit on GitHub: what this build contains."""
        return f"{REPOSITORY}/commit/{self.commit}" if self.commit else ""


def current(env: Mapping[str, str] | None = None) -> Build:
    e = os.environ if env is None else env
    commit = e.get("BUILD_COMMIT", "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        commit = ""
    return Build(__version__, commit, e.get("BUILD_DATE", "").strip())
