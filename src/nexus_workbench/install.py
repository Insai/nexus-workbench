"""The commands that install and update this package, in one place."""

from __future__ import annotations

import importlib.util

#: Installs the YASA add-on. It names a Python because on 3.10 the extra installs nothing.
INSTALL_YASA = 'uv tool install --python 3.12 "nexus-workbench[yasa]@latest"'


def upgrade_command(has_yasa: bool | None = None) -> str:
    """The update command for this copy. The plain one would remove the YASA add-on.

    Not ``uv tool upgrade``: setup installs an exact version, and uv keeps that pin on upgrade.
    """
    if has_yasa is None:
        has_yasa = importlib.util.find_spec("yasa") is not None
    return INSTALL_YASA if has_yasa else "uv tool install nexus-workbench@latest"


UPGRADE = upgrade_command()
