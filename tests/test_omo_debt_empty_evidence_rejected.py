"""写动词拒绝空/纯空白的证据文本。

债 OMO-DEBT-BROKER-WRITE-VERBS-ACCEPT-EMPTY-EVIDENCE-TEXT: `--title` / `--description`
曾是 `required=True` —— 那只挡「缺参数」, 挡不住 `--title ""`, 于是写动词以 rc=0
静默把审计正文覆盖成空 (含 6353→0 一手事故)。
"""

from __future__ import annotations

import pytest

from omo.omo_debt_cli import main


def test_register_rejects_empty_title(tmp_path) -> None:
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "register",
                "--omo-dir",
                str(tmp_path),
                "--id",
                "T-1",
                "--title",
                "",
                "--dimension",
                "governance",
                "--subdimension",
                "tooling",
                "--severity",
                "low",
                "--owner",
                "o",
            ]
        )
    assert exc.value.code == 2


def test_register_rejects_whitespace_title(tmp_path) -> None:
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "register",
                "--omo-dir",
                str(tmp_path),
                "--id",
                "T-1",
                "--title",
                "   ",
                "--dimension",
                "governance",
                "--subdimension",
                "tooling",
                "--severity",
                "low",
                "--owner",
                "o",
            ]
        )
    assert exc.value.code == 2


def test_desc_rejects_empty_description(tmp_path) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["desc", "--omo-dir", str(tmp_path), "--id", "T-1", "--description", ""])
    assert exc.value.code == 2


def test_register_accepts_nonempty_title(tmp_path) -> None:
    rc = main(
        [
            "register",
            "--omo-dir",
            str(tmp_path),
            "--id",
            "T-1",
            "--title",
            "real title",
            "--dimension",
            "governance",
            "--subdimension",
            "tooling",
            "--severity",
            "low",
            "--owner",
            "o",
        ]
    )
    assert rc == 0
