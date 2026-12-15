"""Plan a MOLT Fetch load for a PostgreSQL declaratively partitioned table.

Pure planning: nothing here touches a database, a process, or the filesystem.
The planner turns a few facts about the partitioned table and the worker into a
load strategy, sizing guidance, a transformations file, ready-to-run commands,
and the SQL checks to run before starting.

The memory constant comes from production calibration runs (roughly 1.1 GiB per
export shard at 128 MiB files). Treat it as a starting estimate and confirm it
with a short export-only calibration run on the real worker.
"""

import json
import math
import re

from molt_ui.core.models import PartitionPlan, PlanCheck, PlanCommand

GIB = 1024**3
MIB = 1024**2
DEFAULT_IMPORT_BATCH_FILES = 1000
SHARD_BASE_GIB = 0.6
SHARD_PER_FLUSH_GIB = 4.0
MEMORY_TARGET = 0.5
STRING_TYPES = {"text", "character varying", "varchar", "character", "char", "bpchar", "name", "citext"}


def plan_partitions(
    *,
    schema: str,
    parent: str,
    partition_count: int,
    partition_names: list[str],
    total_size_gib: float,
    largest_partition_gib: float,
    first_pk_type: str,
    parent_has_stats: bool,
    worker_vcpus: int,
    worker_memory_gib: float,
    flush_size_mib: int,
    table_concurrency: int | None,
    export_concurrency: int | None,
    bucket_path: str,
    transforms_file: str,
    completed_partitions: list[str],
) -> PartitionPlan:
    names = sorted(partition_names or [f"{parent}_p{i}" for i in range(partition_count)], key=_natural_key)
    count = len(names)
    flush = flush_size_mib * MIB
    avg_gib = total_size_gib / count if count else 0.0
    largest_gib = largest_partition_gib or avg_gib
    string_pk = first_pk_type.strip().lower() in STRING_TYPES
    per_partition = avg_gib >= 5 or total_size_gib >= 1024
    strategy = "per-partition" if per_partition and count <= 1000 else "flatten"

    reasons, requirements = _strategy_text(strategy, count, avg_gib, total_size_gib, flush, string_pk, first_pk_type, parent_has_stats)

    per_shard = SHARD_BASE_GIB + SHARD_PER_FLUSH_GIB * flush / GIB
    tc, ec = _concurrency(count, worker_vcpus, worker_memory_gib, per_shard, table_concurrency, export_concurrency)
    shards = tc * ec
    memory_gib = shards * per_shard
    files = max(1, math.ceil(largest_gib * GIB / flush))

    checks = [
        _memory_check(memory_gib, worker_memory_gib),
        PlanCheck(
            key="cpu",
            status="warn" if shards > worker_vcpus else "pass",
            title="Export shards vs worker vCPU",
            detail=(
                f"{shards} shards on {worker_vcpus} vCPU. The export is CPU-bound (CSV encoding), so shards beyond the "
                "vCPU count add memory but little throughput; add vCPU instead."
                if shards > worker_vcpus
                else f"{shards} shards on {worker_vcpus} vCPU."
            ),
        ),
        PlanCheck(
            key="one_import",
            status="pass" if files <= DEFAULT_IMPORT_BATCH_FILES else "fail",
            title="Largest partition fits in one IMPORT job",
            detail=(
                f"About {files} files of {flush_size_mib} MiB for the largest partition "
                f"(limit {DEFAULT_IMPORT_BATCH_FILES} per IMPORT job, assuming CSV is about the size of the table). "
                + ("A failed IMPORT rolls back cleanly." if files <= DEFAULT_IMPORT_BATCH_FILES
                   else "It would span several IMPORT jobs; use a larger --flush-size or raise --import-batch-size.")
            ),
        ),
    ]
    if string_pk and strategy == "flatten" and not parent_has_stats:
        checks.append(PlanCheck(
            key="parent_stats", status="fail", title="Parent statistics for flatten mode",
            detail=(f"The first primary-key column is {first_pk_type}. Without statistics on the partitioned parent, "
                    f"flatten mode exports on a single shard. Run ANALYZE ONLY {schema}.{parent}; before starting."),
        ))

    table_filter = _partition_filter(parent, names)
    transforms = json.dumps({"transforms": [{
        "id": 1,
        "resource_specifier": {"schema": f"^{re.escape(schema)}$", "table": table_filter},
        "table_rename_opts": {"value": parent},
    }]}, indent=2)

    common = {"tc": tc, "ec": ec, "flush": flush, "bucket": bucket_path.rstrip("/"), "transforms": transforms_file}
    if strategy == "per-partition":
        commands = [
            PlanCommand(kind="calibration", title="Calibration (export-only, first 8 partitions)",
                        command=_command(schema, _alternation(names[:8]), "export-only", "-calibration", [], common)),
            PlanCommand(kind="full", title="Full load (new run)",
                        command=_command(schema, table_filter, "data-load", "",
                                         ["--require-empty-target", "--fail-on-no-tables"], common)),
        ]
        done = set(completed_partitions)
        remaining = [name for name in names if name not in done]
        if done and remaining:
            finished = [name for name in names if name in done]
            # Name whichever set is shorter: the unfinished partitions, or the finished ones to exclude.
            if len(finished) < len(remaining):
                recovery = _command(schema, table_filter, "data-load", "-recovery",
                                    [f"--table-exclusion-filter '{_alternation(finished)}'", "--fail-on-no-tables"], common)
            else:
                recovery = _command(schema, _alternation(remaining), "data-load", "-recovery", ["--fail-on-no-tables"], common)
            commands.append(PlanCommand(
                kind="recovery", title=f"Recovery: new run over the {len(remaining)} unfinished partitions",
                command=recovery,
            ))
        options = {"table-filter": table_filter, "transformations-file": transforms_file}
    else:
        # Flatten hides partitions from --table-filter, so select the parent and skip partial calibration.
        commands = [PlanCommand(kind="full", title="Full load with flatten (new run)",
                                command=_command(schema, f"^{re.escape(parent)}$", "data-load", "",
                                                 ["--flatten-partitioned-tables", "--require-empty-target", "--fail-on-no-tables"],
                                                 common, transforms=False))]
        options = {"table-filter": f"^{re.escape(parent)}$", "flatten-partitioned-tables": True}
    options.update({
        "mode": "data-load",
        "schema-filter": f"^{schema}$",
        "table-handling": "none",
        "table-concurrency": str(tc),
        "export-concurrency": str(ec),
        "flush-size": str(flush),
        "require-empty-target": True,
        "fail-on-no-tables": True,
    })

    return PartitionPlan(
        strategy=strategy,
        partitions=count,
        reasons=tuple(reasons),
        requirements=tuple(requirements),
        table_concurrency=tc,
        export_concurrency=ec,
        estimated_memory_gib=round(memory_gib, 1),
        checks=tuple(checks),
        table_filter=table_filter,
        transformations=transforms,
        commands=tuple(commands),
        precheck_sql=_precheck_sql(schema, parent, table_filter),
        wizard_options=options,
    )


def _strategy_text(strategy, count, avg_gib, total_gib, flush, string_pk, pk_type, parent_has_stats):
    if strategy == "per-partition":
        reasons = [
            f"{count} partitions averaging {avg_gib:.1f} GiB ({total_gib:.0f} GiB total). Few, large partitions favor per-partition mode.",
            "Each partition starts its IMPORT as soon as it finishes exporting, so export and import overlap. Flatten exports the whole table before the first IMPORT.",
            "Each partition uses its own statistics, which autovacuum keeps current, so it gets stats-based shards.",
            "IMPORT jobs into one table run one at a time, so a failure is limited to one partition.",
        ]
        requirements = [
            "A transformations file mapping every partition to the single target table (generated below).",
            "Statistics on the first primary-key column for every partition.",
            "On CockroachDB, 26.3.3 or later with bulkio.import.row_count_validation.mode off, so each IMPORT skips the pre-import row count.",
        ]
    else:
        jobs = max(1, math.ceil(total_gib * GIB / (DEFAULT_IMPORT_BATCH_FILES * flush)))
        reasons = [
            f"{count} partitions averaging {avg_gib:.1f} GiB. Many small partitions would mean many one-at-a-time IMPORT jobs; flatten loads them in about {jobs} batched IMPORT jobs.",
            "No transformations file needed.",
        ]
        requirements = ["Run ANALYZE ONLY on the partitioned parent before starting; autovacuum does not analyze partitioned parents."]
    if string_pk:
        reasons.append(f"The first primary-key column is {pk_type}, so statistics are required for a parallel export in either mode.")
    return reasons, requirements


def _concurrency(count, vcpus, memory_gib, per_shard, table_concurrency, export_concurrency):
    tc = table_concurrency or max(1, min(4, count))
    if export_concurrency:
        return tc, export_concurrency
    shard_budget = max(1, min(vcpus, math.floor(memory_gib * MEMORY_TARGET / per_shard)))
    return tc, max(1, shard_budget // tc)


def _memory_check(memory_gib, pod_gib):
    fraction = memory_gib / pod_gib
    if fraction >= 0.75:
        status, note = "fail", "Above 75% of the worker's memory. Lower export concurrency or the flush size."
    elif fraction >= MEMORY_TARGET:
        status, note = "warn", "Between 50% and 75% of the worker's memory. Watch it during calibration."
    else:
        status, note = "pass", "Under 50% of the worker's memory."
    return PlanCheck(key="memory", status=status, title="Estimated worker memory",
                     detail=f"About {memory_gib:.1f} GiB of {pod_gib:g} GiB. {note} Confirm with a calibration run.")


def _command(schema, table_filter, mode, bucket_suffix, extra, common, transforms=True):
    lines = [
        "molt fetch", '--source "$SOURCE"', '--target "$TARGET"', f"--mode {mode}",
        f"--schema-filter '^{schema}$'", f"--table-filter '{table_filter}'",
        *([f"--transformations-file {common['transforms']}"] if transforms else []), "--table-handling none", *extra,
        f'--bucket-path "{common["bucket"]}{bucket_suffix}/"',
        f"--table-concurrency {common['tc']}", f"--export-concurrency {common['ec']}", f"--flush-size {common['flush']}",
    ]
    return " \\\n  ".join(lines)


def _precheck_sql(schema, parent, table_filter):
    regclass = f"'{schema}.{parent}'::regclass"
    return {
        "postgres": "\n\n".join([
            "-- Partitions without statistics on the first primary-key column (replace <first_pk_column>)\n"
            "SELECT count(*) AS partitions,\n"
            "       count(*) FILTER (WHERE s.attname IS NULL) AS partitions_without_stats\n"
            "FROM pg_inherits i\n"
            "JOIN pg_class c ON c.oid = i.inhrelid\n"
            "LEFT JOIN pg_stats s ON s.schemaname = c.relnamespace::regnamespace::text\n"
            "  AND s.tablename = c.relname AND s.attname = '<first_pk_column>' AND NOT s.inherited\n"
            f"WHERE i.inhparent = {regclass};",
            "-- Parent statistics (needed only for flatten mode)\n"
            "SELECT attname, inherited, histogram_bounds IS NOT NULL AS has_histogram\n"
            f"FROM pg_stats WHERE schemaname = '{schema}' AND tablename = '{parent}';",
            "-- Partitions the generated table filter matches\n"
            "SELECT count(*) AS partitions_matched\n"
            "FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid\n"
            f"WHERE i.inhparent = {regclass} AND c.relname ~ '{table_filter}';",
            "-- Largest partitions\n"
            "SELECT c.relname, pg_size_pretty(pg_table_size(c.oid)) AS size\n"
            "FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid\n"
            f"WHERE i.inhparent = {regclass}\n"
            "ORDER BY pg_table_size(c.oid) DESC LIMIT 5;",
        ]),
        "cockroachdb": "\n\n".join([
            "SELECT version();  -- 26.3.3 or later",
            "SHOW CLUSTER SETTING bulkio.import.row_count_validation.mode;  -- expect off",
            f"SELECT count(*) FROM (SELECT 1 FROM {schema}.{parent} LIMIT 1);  -- expect 0 before a new run",
            "SELECT job_id, status, created FROM [SHOW JOBS]\n"
            "WHERE job_type = 'IMPORT' AND status NOT IN ('succeeded', 'failed', 'canceled');  -- expect none",
        ]),
    }


def _partition_filter(parent, names):
    pattern = re.compile(r"^" + re.escape(parent) + r"_p\d+$")
    if names and all(pattern.match(name) for name in names):
        return f"^{re.escape(parent)}_p[0-9]+$"
    return _alternation(names)


def _alternation(names):
    return "^(" + "|".join(re.escape(name) for name in names) + ")$"


def _natural_key(name):
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]
