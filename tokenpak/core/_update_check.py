# SPDX-License-Identifier: Apache-2.0
"""Privacy-bounded retrieval of TokenPak's public PyPI version metadata."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

PYPI_VERSION_METADATA_URL = "https://pypi.org/pypi/tokenpak/json"
_MAX_RESPONSE_BYTES = 1024 * 1024


class LatestVersion(str):
    """The newest version for this Python, and what is known of a newer one.

    ``newer`` is the newest release of all, if it needs another Python, and
    ``needs`` is the Python that PyPI names for it. Both are empty if there is none.
    """

    newer: str = ""
    needs: str = ""

    @property
    def notice(self) -> str:
        """One line for the user about the release that this Python cannot install."""
        if not self.newer:
            return ""
        return _needs_another_python(self.newer, self.needs)


def _needs_another_python(version: str, needs: str) -> str:
    python = ".".join(str(part) for part in sys.version_info[:3])
    return f"TokenPak {version} exists, but it needs Python {needs}. This is Python {python}."


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    """Keep the constitutionally permitted request on its exact endpoint."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "PyPI update metadata redirected outside the exact request contract",
            headers,
            fp,
        )


def _runs_on_this_python(requires: object) -> bool:
    """Tell if *requires*, the ``Requires-Python`` of a release, allows this Python."""
    if not isinstance(requires, str):
        return True
    python = ".".join(str(part) for part in sys.version_info[:3])  # As pip compares it.
    try:
        return SpecifierSet(requires).contains(python)
    except InvalidSpecifier:
        return True


def _latest_for_this_python(payload: dict[str, Any]) -> str | None:
    """Return the version that pip keeps when the newest release needs another Python."""
    releases = payload.get("releases")
    found: list[Version] = []
    for text, files in releases.items() if isinstance(releases, dict) else ():
        try:
            version = Version(text)
        except InvalidVersion:
            continue
        if version.is_prerelease or not isinstance(files, list):
            continue
        if any(
            isinstance(file, dict)
            and not file.get("yanked")
            and _runs_on_this_python(file.get("requires_python"))
            for file in files
        ):
            found.append(version)
    return str(max(found)) if found else None


def fetch_latest_pypi_version(timeout: float = 5.0) -> LatestVersion:
    """Fetch and validate the latest public TokenPak version for this Python from PyPI.

    The request is a bodyless HTTPS GET to one exact URL. Redirects are
    rejected, the response is bounded, and the returned version must be valid
    PEP 440. Callers own consent, caching, and failure presentation.
    """

    request = urllib.request.Request(
        PYPI_VERSION_METADATA_URL,
        data=None,
        headers={"Accept": "application/json"},
        method="GET",
    )
    opener = urllib.request.build_opener(_RejectRedirects())
    with opener.open(request, timeout=timeout) as response:
        if response.geturl() != PYPI_VERSION_METADATA_URL:
            raise ValueError("PyPI update metadata response URL changed")
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("PyPI update metadata response is too large")

    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("PyPI update metadata is not an object")
    info = payload.get("info")
    if not isinstance(info, dict):
        raise ValueError("PyPI update metadata has no info object")
    value = info.get("version")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("PyPI update metadata has no version")
    try:
        newest = str(Version(value.strip()))
    except InvalidVersion as exc:
        raise ValueError("PyPI update metadata has an invalid version") from exc
    requires = info.get("requires_python")
    if _runs_on_this_python(requires):
        return LatestVersion(newest)
    needs = str(SpecifierSet(requires))
    installable = _latest_for_this_python(payload)
    if installable is None:
        raise ValueError(_needs_another_python(newest, needs))
    latest = LatestVersion(installable)
    latest.newer, latest.needs = newest, needs
    return latest
