from pathlib import Path

from scripts.scaling_demo import MAX_WORKERS, TARGET_WAITING, desired_workers, run

TERRAFORM = Path(__file__).resolve().parents[2] / "deployment" / "terraform"


def test_scaling_rule_grows_with_the_queue_and_respects_the_limit() -> None:
    assert desired_workers(1, 0, 3) == 1
    assert desired_workers(1, 2, 3) == 1
    assert desired_workers(1, 3, 3) == 2
    assert desired_workers(1, 50, 3) == 3
    assert desired_workers(3, 0, 3) == 3


def test_demo_uses_the_same_limits_as_aws() -> None:
    variable = (TERRAFORM / "variables.tf").read_text(encoding="utf-8").split('variable "worker_max_tasks"')[1].split("}")[0]
    assert f"= {MAX_WORKERS}\n" in variable
    assert f"target_value       = {TARGET_WAITING} " in (TERRAFORM / "services.tf").read_text(encoding="utf-8")


def test_workers_share_the_queue_and_run_every_job_once(tmp_path: Path) -> None:
    result = run(jobs=9, maximum=3, job_seconds=0.5, folder=tmp_path)
    assert sum(result.jobs_by_worker.values()) == 9
    assert len(result.jobs_by_worker) > 1
