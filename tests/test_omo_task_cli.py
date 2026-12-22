from pathlib import Path

from omo.omo_task import main


def test_task_list_uses_explicit_omo_dir(tmp_path: Path, capsys) -> None:
    omo_dir = tmp_path / ".omo"
    done_dir = omo_dir / "tasks" / "done"
    done_dir.mkdir(parents=True)
    (done_dir / "TASK-EXPLICIT.yaml").write_text(
        "id: TASK-EXPLICIT\ntitle: explicit root task\nstatus: done\n",
        encoding="utf-8",
    )

    rc = main(
        [
            "list",
            "--status",
            "done",
            "--omo-dir",
            str(omo_dir),
        ]
    )

    assert rc == 0
    output = capsys.readouterr().out
    assert "TASK-EXPLICIT" in output
    assert "Total: 1 tasks" in output
