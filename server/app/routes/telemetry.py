import logging

from fastapi import APIRouter, Depends, Request

from ..config import Settings, get_settings
from ..errors import ProblemException
from ..schemas import LogBatchRequest, LogBatchResponse
from ..security import Principal, current_device

log = logging.getLogger(__name__)
router = APIRouter(prefix="/telemetry", tags=["Telemetry"])


@router.post("/log", response_model=LogBatchResponse, status_code=202)
async def ingest_logs(
    request: Request,
    body: LogBatchRequest,
    principal: Principal = Depends(current_device),
    settings: Settings = Depends(get_settings),
) -> LogBatchResponse:
    if len(body.entries) > settings.max_log_batch_entries:
        raise ProblemException(
            413,
            "Batch too large",
            f"At most {settings.max_log_batch_entries} entries per request.",
        )

    db = request.app.state.db

    rows = [
        (
            principal.tenant_id,
            principal.subject_id,
            e.task_id,
            e.run_id,
            e.level,
            e.message,
            e.payload,
            e.client_seq,
            e.observed_at,
        )
        for e in body.entries
    ]

    # Delivery is at-least-once, so a client replaying a batch after a network
    # failure must not duplicate rows. ON CONFLICT targets the partial unique
    # index on (device_id, client_seq, observed_at).
    async with db.acquire() as conn:
        inserted = await conn.fetch(
            """
            INSERT INTO execution_logs
                (tenant_id, device_id, task_id, run_id, level, message,
                 payload, client_seq, observed_at)
            SELECT * FROM unnest(
                $1::uuid[], $2::uuid[], $3::uuid[], $4::uuid[], $5::log_level[],
                $6::text[], $7::jsonb[], $8::bigint[], $9::timestamptz[])
            ON CONFLICT DO NOTHING
            RETURNING 1
            """,
            [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows],
            [r[3] for r in rows], [r[4] for r in rows], [r[5] for r in rows],
            [r[6] for r in rows], [r[7] for r in rows], [r[8] for r in rows],
        )

    accepted = len(inserted)
    return LogBatchResponse(accepted=accepted, duplicates=len(rows) - accepted)
