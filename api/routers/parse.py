from __future__ import annotations

import hashlib
import json
import structlog
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy import insert, select

from api.middleware.auth import api_key_auth
from api.routers.legacy import STORE, _extract_resume_data
from api.utils.zipper import extract_resumes_from_zip
from core.database import Candidate, NormalizedProfileModel, ParsedResumeModel, MatchResultModel, Job, AsyncSessionLocal
from core.job_queue import JobQueue


logger = structlog.get_logger(__name__)


router = APIRouter()
queue = JobQueue()


@router.post("/parse")
async def parse_resume(request: Request, file: UploadFile = File(...), job_id: str = Form(None), _: str = Depends(api_key_auth)):
    raw = await file.read()
    logger.debug("resume_received", filename=file.filename, raw_text=raw.decode("utf-8", errors="ignore")[:2000])
    # Fetch job description for ranking if job_id provided
    job_description = None
    if job_id:
        # 1. Try SQL
        try:
            async with AsyncSessionLocal() as session:
                from core.database import Job
                res = await session.execute(select(Job).where(Job.id == job_id))
                job_row = res.scalar_one_or_none()
                if job_row:
                    from api.models.resume import JobDescription
                    job_description = JobDescription(description=job_row.description)
        except Exception:
            pass
        
        # 2. Try STORE Fallback
        if not job_description:
            try:
                data = STORE.load()
                job_data = data.get("jobs", {}).get(job_id)
                if job_data:
                    from api.models.resume import JobDescription
                    job_description = JobDescription(description=job_data.get("content", ""))
            except Exception:
                pass

    orchestrator = request.app.state.orchestrator
    state = await orchestrator.run(
        raw_file=raw, 
        file_type=(file.filename or "txt").split(".")[-1],
        job_description=job_description,
        job_id=job_id
    )
    parsed = state.get("parsed_resume")
    profile = state.get("normalized_profile")

    if not parsed:
        raise HTTPException(status_code=400, detail={"error": "parse_failed", "detail": "Could not parse resume", "field": "file"})

    file_hash = hashlib.sha256(raw).hexdigest()
    async with AsyncSessionLocal() as session:
        await session.execute(insert(Candidate).values(id=parsed.candidate_id, name=parsed.name, email=parsed.email, raw_text=parsed.raw_text, file_hash=file_hash))
        await session.execute(insert(ParsedResumeModel).values(candidate_id=parsed.candidate_id, parsed_json=parsed.model_dump()))
        if profile:
            await session.execute(
                insert(NormalizedProfileModel).values(
                    candidate_id=parsed.candidate_id,
                    skills_json=profile.model_dump(),
                    implied_skills_json={"implied": profile.implied_skills},
                )
            )
        await session.commit()
    # Persist to shared local store as a fallback for no-DB mode.
    legacy = STORE.load()
    legacy["resumes"][parsed.candidate_id] = {
        "resume_id": parsed.candidate_id,
        "filename": file.filename,
        "is_master": False if legacy["resumes"] else True,
        "parent_id": None,
        "processing_status": "ready",
        "created_at": parsed.model_dump().get("candidate_id", ""),
        "updated_at": parsed.model_dump().get("candidate_id", ""),
        "raw_text": parsed.raw_text,
        "processed_resume": _extract_resume_data(parsed.model_dump()),
        "title": parsed.name or None,
        "cover_letter": None,
        "outreach_message": None,
        "job_id": job_id,
    }
    # Use real timestamps
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    legacy["resumes"][parsed.candidate_id]["created_at"] = now
    legacy["resumes"][parsed.candidate_id]["updated_at"] = now
    STORE.save(legacy)

    return {
        "request_id": request.state.request_id,
        "parsed_resume": parsed.model_dump(),
        "normalized_profile": profile.model_dump() if profile else None,
        "errors": state.get("errors", []),
        "agent_traces": [t.model_dump() for t in state.get("agent_traces", [])],
    }


@router.post("/parse/batch")
async def parse_batch(request: Request, files: list[UploadFile] = File(...), _: str = Depends(api_key_auth)):
    serialized = []
    for f in files:
        raw = await f.read()
        serialized.append({"filename": f.filename, "bytes": raw.hex(), "file_type": (f.filename or "txt").split(".")[-1]})

    job_id = await queue.enqueue({"items": serialized})
    return {"request_id": request.state.request_id, "job_id": job_id, "status": "queued"}


@router.post("/batch-zip")
async def parse_zip(request: Request, file: UploadFile = File(...), job_id: str = Form(None), _: str = Depends(api_key_auth)):
    zip_bytes = await file.read()
    extracted = extract_resumes_from_zip(zip_bytes)
    
    if not extracted:
        raise HTTPException(status_code=400, detail={"error": "empty_zip", "detail": "No valid resumes found in ZIP", "field": "file"})
    
    orchestrator = request.app.state.orchestrator
    matcher = request.app.state.matcher
    results = []
    
    # Optional Job Description for ranking
    job_description = None
    if job_id:
        # 1. Try SQL
        try:
            async with AsyncSessionLocal() as session:
                from core.database import Job
                res = await session.execute(select(Job).where(Job.id == job_id))
                job_row = res.scalar_one_or_none()
                if job_row:
                    from api.models.resume import JobDescription
                    job_description = JobDescription(description=job_row.description)
        except Exception:
            pass
        
        # 2. Try STORE Fallback
        if not job_description:
            try:
                data = STORE.load()
                job_data = data.get("jobs", {}).get(job_id)
                if job_data:
                    from api.models.resume import JobDescription
                    job_description = JobDescription(description=job_data.get("content", ""))
            except Exception:
                pass

    for filename, raw_bytes in extracted:
        try:
            # The orchestrator now handles ALL persistence (Candidate, Resume, Profile, STORE, and Job link)
            state = await orchestrator.run(
                raw_file=raw_bytes, 
                file_type=filename.split(".")[-1],
                job_description=job_description,
                job_id=job_id
            )
            parsed = state.get("parsed_resume")
            match = state.get("match_result")

            if parsed:
                results.append({
                    "filename": filename,
                    "candidate_id": parsed.candidate_id,
                    "name": parsed.name,
                    "score": match.score if match else 0.0
                })
        except Exception as e:
            import structlog
            structlog.get_logger(__name__).warning("batch_zip_item_failed", filename=filename, error=str(e))

    # Rank by score
    results.sort(key=lambda x: x["score"], reverse=True)
    
    return {
        "request_id": request.state.request_id,
        "processed_count": len(results),
        "results": results
    }
