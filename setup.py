"""Keep setuptools from reusing retired modules and skills on local rebuilds."""

from __future__ import annotations

import sys
from tempfile import TemporaryDirectory

from setuptools import setup


if __name__ == "__main__":
    # Setuptools copies the whole staging tree into the wheel, including
    # files removed from the checkout since a previous in-place build.
    if "bdist_wheel" in sys.argv[1:]:
        with TemporaryDirectory(prefix="basaltw-build-") as staging:
            setup(options={"build": {"build_base": staging}})
    else:
        setup()
