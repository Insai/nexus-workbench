"""The update command keeps what is installed."""

from __future__ import annotations

from nexus_workbench import install


def test_the_update_command_keeps_the_yasa_add_on() -> None:
    assert install.upgrade_command(has_yasa=False) == "uv tool install nexus-workbench@latest"
    assert install.upgrade_command(has_yasa=True) == install.INSTALL_YASA
    assert "nexus-workbench[yasa]@latest" in install.INSTALL_YASA


def test_the_docs_give_the_same_command() -> None:
    from pathlib import Path  # noqa: PLC0415

    root = Path(__file__).resolve().parents[1]
    for name in ("README.md", "CHANGELOG.md"):
        assert install.INSTALL_YASA in (root / name).read_text(encoding="utf-8"), name
