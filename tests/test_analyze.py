from __future__ import annotations

import json
import shutil
from pathlib import Path

from lrlib.analyze import analyze


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "review-esp"


def _mini_workdir(tmp_path: Path) -> Path:
    wd = tmp_path / "review"
    (wd / "raw" / "netlists").mkdir(parents=True)
    shutil.copy2(FIXTURE / "raw" / "tree.json", wd / "raw" / "tree.json")
    shutil.copy2(FIXTURE / "manifest.json", wd / "manifest.json")
    for name in ("遥控器.json", "双H桥驱动一体接收器.json", "index.json"):
        shutil.copy2(FIXTURE / "raw" / "netlists" / name, wd / "raw" / "netlists" / name)
    return wd


def test_real_project_has_expected_candidates(tmp_path: Path) -> None:
    facts = analyze(str(_mini_workdir(tmp_path)))
    assert facts["summary"]["boards"] == 2
    assert facts["summary"]["components"] == 178
    assert len(facts["candidates"]) == 31
    counts = facts["summary"]["by_severity"]
    assert counts == {"high": 1, "medium": 19, "low": 11}


def test_every_candidate_is_actionable(tmp_path: Path) -> None:
    facts = analyze(str(_mini_workdir(tmp_path)))
    ids = set()
    for c in facts["candidates"]:
        assert c["id"] not in ids, "duplicate candidate id"
        ids.add(c["id"])
        assert c["severity_hint"] in {"high", "medium", "low"}
        assert c["title"] and c["detail"]
        assert c["evidence"].get("board")
        assert c["suggested_fix"]
        assert c["verification"]
        assert c["confidence"] in {"high", "medium", "low"}
        assert isinstance(c["refs"], list)


def test_known_false_positive_absent(tmp_path: Path) -> None:
    facts = analyze(str(_mini_workdir(tmp_path)))
    titles = " ".join(c["title"] for c in facts["candidates"])
    assert "CC" not in titles
    assert "ALRT" not in titles
    assert "PROG" not in titles


def test_candidates_json_roundtrip(tmp_path: Path) -> None:
    wd = _mini_workdir(tmp_path)
    analyze(str(wd))
    data = json.loads((wd / "candidates.json").read_text(encoding="utf-8"))
    assert len(data) == 31
    assert data[0]["evidence"]["board"] in {"遥控器", "双H桥驱动一体接收器"}