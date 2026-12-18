# SPDX-License-Identifier: Apache-2.0
"""Build both public pricing paths from the canonical catalog.

The telemetry name is a Git symlink. Some archives and Windows clones
contain its literal target instead of a file that can be opened as JSON.
"""

from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist

_ALIAS = Path("tokenpak/telemetry/data/pricing_catalog.json")
_SOURCE = Path("tokenpak/models/data/seed_catalog.json")


class _CatalogFiles:
    def copy_file(self, infile, outfile, *args, **kwargs):
        if Path(infile).absolute() != _ALIAS.absolute():
            return super().copy_file(infile, outfile, *args, **kwargs)

        # Refresh even when the build directory contains a newer copy
        # of the link text from a previous build. Leave the source alone.
        previous = self.force
        self.force = True
        try:
            return super().copy_file(str(_SOURCE), outfile, *args, **kwargs)
        finally:
            self.force = previous


class _BuildPy(_CatalogFiles, build_py):
    pass


class _Sdist(_CatalogFiles, sdist):
    pass


setup(cmdclass={"build_py": _BuildPy, "sdist": _Sdist})
