import logging

from fastapi import APIRouter, Depends, Request, Response

from ..errors import ProblemException
from ..schemas import NetworkProfile, TaskLease, TaskResultRequest
from ..security import Principal, current_device

log = logging.getLogger(__name__)
router = APIRouter(prefix="/tasks", tags=["Tasks"])

# Leases one task and opens its run row atomically. SKIP LOCKED means concurrent
# pollers never contend for the same row, so N devices scale without a queue
# broker. The joins resolve the scenario the client must execute — the server
# never supplies raw interaction steps.
_LEASE = """
WITH leased AS (
    UPDATE automation_tasks t
       SET state               = 'leased',
           leased_by_device_id = $1,
           lease_expires_at    = now() + make_interval(secs => t.timeout_seconds),
           attempt_count       = t.attempt_count + 1
     WHERE t.id = (
            SELECT c.id
              FROM automation_tasks c
             WHERE c.tenant_id = $2
               AND c.state = 'queued'
               AND (c.scheduled_for IS NULL OR c.scheduled_for <= now())
               AND (c.target_device_id IS NULL OR c.target_device_id = $1)
               AND c.attempt_count < c.max_attempts
             ORDER BY c.priority DESC, c.created_at
             FOR UPDATE SKIP LOCKED
             LIMIT 1
     )
     RETURNING t.id, t.tenant_id, t.name, t.target_package, t.spec,
               t.scenario_id, t.attempt_count, t.timeout_seconds, t.lease_expires_at
),
run AS (
    INSERT INTO task_runs (tenant_id, task_id, device_id, attempt)
    SELECT l.tenant_id, l.id, $1, l.attempt_count FROM leased l
    RETURNING id, task_id, attempt
)
SELECT run.id AS run_id, run.task_id, run.attempt,
       l.name, l.target_package, l.spec, l.timeout_seconds, l.lease_expires_at,
       s.key           AS scenario_key,
       s.junit_target,
       b.test_package, b.runner_class, b.artifact_uri, b.artifact_sha256,
       np.name AS np_name, np.purpose AS np_purpose,
       np.proxy_host, np.proxy_port, np.egress_country
  FROM run
  JOIN leased l  ON l.id  = run.task_id
  JOIN scenarios s     ON s.id = l.scenario_id
  JOIN test_bundles b  ON b.id = s.bundle_id
  LEFT JOIN devices d  ON d.id = $1
  LEFT JOIN network_profiles np
         ON np.id = d.network_profile_id AND np.is_enabled;
"""


@router.post("/next", response_model=TaskLease, responses={204: {"description": "No work"}})
async def next_task(
    request: Request,
    response: Response,
    principal: Principal = Depends(current_device),
):
    db = request.app.state.db

    seat = await db.fetchrow(
        "SELECT 1 FROM licensing_seats WHERE device_id = $1 AND state = 'active'",
        principal.subject_id,
    )
    if seat is None:
        raise ProblemException(
            402, "No active seat", "This device holds no active licensing seat."
        )

    async with db.transaction() as conn:
        row = await conn.fetchrow(_LEASE, principal.subject_id, principal.tenant_id)

    if row is None:
        response.status_code = 204
        return response

    profile = None
    if row["np_name"] is not None:
        profile = NetworkProfile(
            name=row["np_name"],
            purpose=row["np_purpose"],
            proxy_host=row["proxy_host"],
            proxy_port=row["proxy_port"],
            egress_country=row["egress_country"],
        )

    log.info("task %s leased by device %s", row["task_id"], principal.subject_id)
    return TaskLease(
        task_id=row["task_id"],
        run_id=row["run_id"],
        attempt=row["attempt"],
        name=row["name"],
        target_package=row["target_package"],
        scenario_key=row["scenario_key"],
        junit_target=row["junit_target"],
        test_package=row["test_package"],
        runner_class=row["runner_class"],
        artifact_uri=row["artifact_uri"],
        artifact_sha256=row["artifact_sha256"].hex(),
        parameters=(row["spec"] or {}).get("parameters", {}),
        network_profile=profile,
        lease_expires_at=row["lease_expires_at"],
        timeout_seconds=row["timeout_seconds"],
    )


@router.post("/{task_id}/result")
async def report_result(
    request: Request,
    task_id: str,
    body: TaskResultRequest,
    principal: Principal = Depends(current_device),
) -> dict[str, str]:
    db = request.app.state.db

    async with db.transaction() as conn:
        # The lease check is the authorisation: a device that lost its lease to
        # the reaper must not be able to overwrite the retry's result.
        task = await conn.fetchrow(
            """
            SELECT id FROM automation_tasks
             WHERE id = $1 AND tenant_id = $2
               AND leased_by_device_id = $3
               AND state = 'leased'
               AND lease_expires_at > now()
             FOR UPDATE
            """,
            task_id, principal.tenant_id, principal.subject_id,
        )
        if task is None:
            raise ProblemException(
                409, "Lease not held", "Lease expired or is held by another device."
            )

        updated = await conn.execute(
            """
            UPDATE task_runs
               SET outcome = $3::run_outcome, finished_at = now(),
                   assertions_passed = $4, assertions_failed = $5, summary = $6
             WHERE id = $1 AND task_id = $2 AND finished_at IS NULL
            """,
            body.run_id, task_id, body.outcome,
            body.assertions_passed, body.assertions_failed, body.summary,
        )
        if updated.endswith(" 0"):
            raise ProblemException(409, "Unknown run", "Run is unknown or already closed.")

        new_state = "succeeded" if body.outcome == "succeeded" else "failed"
        final = await conn.fetchrow(
            """
            UPDATE automation_tasks
               SET state = CASE
                     WHEN $2 = 'succeeded' THEN 'succeeded'::task_state
                     WHEN attempt_count >= max_attempts THEN 'failed'::task_state
                     ELSE 'queued'::task_state END,
                   leased_by_device_id = NULL,
                   lease_expires_at = NULL
             WHERE id = $1
             RETURNING state::text
            """,
            task_id, new_state,
        )

    return {"task_id": task_id, "state": final["state"]}
