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
    # 31 -> 24：DRC 违规与连接性问题按板聚合（同类 N 处合成 1 条），不再一条一处
    assert len(facts["candidates"]) == 24
    counts = facts["summary"]["by_severity"]
    assert counts == {"high": 1, "medium": 12, "low": 11}


def test_drc_violations_are_grouped_per_rule() -> None:
    from lrlib.analyze import drc_candidates

    leaf = {
        "errorType": "Connection Error",
        "errorObjType": "SMD Pad",
        "ruleName": "Connection Error",
        "objs": ["e1", "e2"],
        "pos": {"x": 1, "y": 2},
        "explanation": {"param": {"width": "0.254"}},
    }
    out = drc_candidates("板A", [leaf, dict(leaf, objs=["e3"]), dict(leaf, objs=["e4"])], "PCB")
    assert len(out) == 1, "同类违规必须聚合成一条"
    assert out[0]["evidence"]["count"] == 3
    assert len(out[0]["evidence"]["samples"]) == 3
    assert "× 3" in out[0]["title"]
    assert set(out[0]["refs"]) == {"e1", "e2", "e3", "e4"}

    other = dict(leaf, errorType="Clearance Error")
    assert len(drc_candidates("板A", [leaf, other], "PCB")) == 2, "不同类型不能合并"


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
    assert len(data) == 24
    assert data[0]["evidence"]["board"] in {"遥控器", "双H桥驱动一体接收器"}