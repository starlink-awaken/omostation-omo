from pathlib import Path

from omo import omo_validate


def test_validate_references_accepts_canonical_runtime_health(monkeypatch, tmp_path: Path):
    (tmp_path / "state" / "runtime").mkdir(parents=True)
    (tmp_path / "state" / "runtime" / "health.yaml").write_text("health_score: 100\n")
    for rel in (
        "state/system.yaml",
        "goals/current.yaml",
        "_truth/INDEX.md",
        "_truth/registry/mof-capabilities.yaml",
        "standards/omo-governance-surfaces.md",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
    monkeypatch.setattr(omo_validate, "OMO_ROOT", tmp_path)
    monkeypatch.setattr(omo_validate, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(omo_validate, "STATE_ROOT", tmp_path, raising=False)
    monkeypatch.setattr(omo_validate, "projection_path", lambda name: tmp_path / "state" / "runtime" / f"{name}.yaml")
    assert omo_validate.validate_references() == []
