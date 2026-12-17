def test_version():
    import tomllib
    from pathlib import Path

    import trader

    root = Path(__file__).resolve().parents[1]
    assert (
        tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
        == trader.__version__
    )
    packages = tomllib.loads((root / "uv.lock").read_text())["package"]
    assert next(p for p in packages if p["name"] == "trader")["version"] == trader.__version__

    assert trader.__version__ == "0.3.18"


def test_project_fixture_sets_home(project, monkeypatch):
    import os

    assert os.environ["TRADER_HOME"] == str(project)
    assert (project / "pyproject.toml").exists()
