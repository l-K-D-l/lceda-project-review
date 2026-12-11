from __future__ import annotations

import json
import shutil
from pathlib import Path

from lrlib.compare import build_compare
from lrlib.dashboard import build_report


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "review-esp"


def _copy_fixture(tmp_path: Path, name: str) -> Path:
    dest = tmp_path / name
    shutil.copytree(FIXTURE, dest)
    return dest


def test_report_is_self_contained_and_checkable(tmp_path: Path) -> None:
    # 注意：这里用的是 fixture 里**固化的** candidates.json（早期一轮 31 项的快照），
    # 只验证报告渲染与勾选逻辑；规则引擎当前对同一份网表会输出 24 项（见 test_analyze）。
    wd = _copy_fixture(tmp_path, "before")
    result = build_report(str(wd), serve=False)
    html = Path(result["report"]).read_text(encoding="utf-8")
    assert "cand-007" in html
    assert "全选" in html and "只看严重" in html
    assert result["counts"] == {"high": 1, "medium": 19, "low": 11}


def test_compare_marks_resolved(tmp_path: Path) -> None:
    before = _copy_fixture(tmp_path, "before")
    after = _copy_fixture(tmp_path, "after")
    items = json.loads((after / "candidates.json").read_text(encoding="utf-8"))
    removed = items.pop(0)["id"]
    (after / "candidates.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")

    result = build_compare(str(before), str(after), str(after / "compare"), title="t")
    assert result["stats"]["resolved"] == 1
    assert result["stats"]["introduced"] == 0
    assert result["stats"]["remaining"] == 30
    diff = json.loads((after / "compare" / "diff.json").read_text(encoding="utf-8"))
    assert diff["resolved"][0]["candidate"]["id"] == removed
    assert (after / "compare" / "index.html").exists()