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


def test_published_accuracy_names_its_data_version_and_command() -> None:
    from pathlib import Path  # noqa: PLC0415

    root = Path(__file__).resolve().parents[1]
    text = (root / "docs" / "tools.md").read_text(encoding="utf-8")
    start = text.index("**How well it agrees with people.**")
    part = text[start : text.index("Arguments:", start)]
    for needed in ("Sleep-EDF", "nexus-workbench 0.", "YASA 0.", "scripts/staging_accuracy.py"):
        assert needed in part, needed
    assert (root / "scripts" / "staging_accuracy.py").is_file()
