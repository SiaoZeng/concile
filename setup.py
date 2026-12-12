"""Bundle the single committed UI resource inside the installed Python package."""

from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithUI(build_py):
    def run(self):
        super().run()
        target = Path(self.build_lib) / "concile" / "concile.html"
        self.copy_file("ui/dist/concile.html", str(target))


setup(cmdclass={"build_py": BuildWithUI})
