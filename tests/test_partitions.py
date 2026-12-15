import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from molt_ui.api.models import PartitionPlanRequest
from molt_ui.core.partitions import plan_partitions
from molt_ui.core.service import MoltService


def plan(**overrides):
    values = dict(
        schema="public", parent="events", partition_count=256, partition_names=[], total_size_gib=8000,
        largest_partition_gib=40, first_pk_type="character varying", parent_has_stats=False, worker_vcpus=32,
        worker_memory_gib=56, flush_size_mib=128, table_concurrency=None, export_concurrency=None,
        bucket_path="s3://bucket/events/", transforms_file="transforms.json", completed_partitions=[],
    )
    values.update(overrides)
    return plan_partitions(**values)


def test_few_large_partitions_use_per_partition_mode_with_a_single_rule_transform():
    result = plan()
    assert result.strategy == "per-partition"
    assert result.table_filter == "^events_p[0-9]+$"
    rule = json.loads(result.transformations)["transforms"][0]
    assert rule["resource_specifier"] == {"schema": "^public$", "table": "^events_p[0-9]+$"}
    assert rule["table_rename_opts"] == {"value": "events"}
    assert [command.kind for command in result.commands] == ["calibration", "full"]
    full = result.commands[1].command
    assert "--require-empty-target" in full and "--transformations-file transforms.json" in full
    assert "--flatten-partitioned-tables" not in full


def test_many_small_partitions_use_flatten_and_flag_missing_parent_statistics():
    result = plan(partition_count=2000, total_size_gib=200, largest_partition_gib=0.2)
    assert result.strategy == "flatten"
    assert result.wizard_options["flatten-partitioned-tables"] is True
    assert result.wizard_options["table-filter"] == "^events$"
    assert "transformations-file" not in result.wizard_options
    assert any(check.key == "parent_stats" and check.status == "fail" for check in result.checks)
    assert [command.kind for command in result.commands] == ["full"]


def test_concurrency_stays_within_cpu_and_half_the_worker_memory():
    result = plan(worker_vcpus=32, worker_memory_gib=56)
    shards = result.table_concurrency * result.export_concurrency
    assert shards <= 32
    assert result.estimated_memory_gib <= 56 * 0.5
    memory = next(check for check in result.checks if check.key == "memory")
    assert memory.status == "pass"


def test_explicit_concurrency_that_exceeds_memory_fails_the_memory_check():
    result = plan(table_concurrency=8, export_concurrency=8, worker_memory_gib=56)
    memory = next(check for check in result.checks if check.key == "memory")
    assert memory.status == "fail"


def test_partition_larger_than_one_import_job_fails_the_check():
    result = plan(largest_partition_gib=200, flush_size_mib=128)
    check = next(check for check in result.checks if check.key == "one_import")
    assert check.status == "fail"


def test_recovery_excludes_the_shorter_set_of_partitions():
    few_done = plan(completed_partitions=["events_p0", "events_p1"]).commands[-1].command
    assert "--table-exclusion-filter '^(events_p0|events_p1)$'" in few_done
    assert "--require-empty-target" not in few_done
    most_done = plan(completed_partitions=[f"events_p{i}" for i in range(254)]).commands[-1].command
    assert "--table-filter '^(events_p254|events_p255)$'" in most_done
    assert "table-exclusion-filter" not in most_done


def test_custom_partition_names_get_an_exact_filter():
    result = plan(partition_names=["events_2026_01", "events_2026_02"], partition_count=0)
    assert result.table_filter == "^(events_2026_01|events_2026_02)$"


def test_request_requires_partitions_and_plain_identifiers():
    with pytest.raises(ValidationError):
        PartitionPlanRequest(parent="events")
    with pytest.raises(ValidationError):
        PartitionPlanRequest(parent="events; drop table x", partition_count=4)
    with pytest.raises(ValidationError):
        PartitionPlanRequest(parent="events", partition_names=["events_p0'--"])


def test_partition_plan_api(api_client):
    with api_client(Mock(spec=MoltService)) as client:
        response = client.post("/api/partition-plan", json={
            "parent": "events", "partition_count": 256, "total_size_gib": 8000,
            "largest_partition_gib": 40, "worker_vcpus": 32, "worker_memory_gib": 56,
        })
        assert response.status_code == 200
        body = response.json()
        assert body["strategy"] == "per-partition"
        assert body["wizard_options"]["table-filter"] == "^events_p[0-9]+$"
        assert client.post("/api/partition-plan", json={"parent": "events"}).status_code == 422
