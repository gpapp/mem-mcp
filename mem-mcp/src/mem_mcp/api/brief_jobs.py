"""brief_jobs.py – the brief as a background job: registry, SSE, audio gate.

The brief itself is built in ``domain/brief_manager.py``, which stays pure and
knows nothing about tasks, locks or the event bus. This module owns the parts
that are about *running* it:

- an in-memory registry keyed by ``(user_id, kind, scope_id)`` so a second
  request joins the job already running for that engagement instead of
  starting a second model pass over the same material;
- announcements on the existing ``/api/events`` stream (``brief_job``), so the
  dashboard follows the phases without polling;
- the audio-priority wrapper: nothing runs while a recording is open, and a
  recording that starts mid-call cancels the call, which is redone once the
  recording ends. A recording must never degrade or fail a brief.

``brief_manager``, ``common`` and ``live_manager`` are imported inside the
functions that need them. That is what lets the dependency-light test suite
import this module on a box with no web framework, no graph driver and no
Ollama.
"""

import asyncio
import logging
import threading
import uuid
from datetime import datetime, timezone

logger = logging.getLogger("memory-vault")

# One job per engagement: a second POST joins instead of starting a second
# model pass over the same material.
_BRIEF_JOBS: dict = {}
_BRIEF_LOCK = threading.Lock()
# Terminal jobs are kept so a GET can resync a browser that reconnects just
# after the finish; the cap bounds a long-lived process. Whole job payloads
# are small -- the result is a Markdown page -- but they are not free.
_BRIEF_JOBS_MAX = 64
_ACTIVE_STATUSES = ("queued", "running")
_TERMINAL_STATUSES = ("done", "error")
# The audio gate is polled in short sleeps; named so a test can zero it.
_WAIT_SECONDS = 0.25


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _gate():
    """The process-wide audio-priority gate, resolved at call time.

    Imported here rather than at module import: ``live_manager`` pulls the
    web/DB stack, and this module has to stay importable by focused tests.
    """
    from live_manager import LIVE_GATE

    return LIVE_GATE


def _set(job: dict, **changes) -> dict:
    job.update(changes)
    job["updatedAt"] = _now()
    return job


def brief_job_public(job: dict) -> dict:
    """The job as events and 202 responses carry it: no task, no owner."""
    payload = {
        "jobId": job.get("jobId"),
        "kind": job.get("kind"),
        "clientId": job.get("clientId"),
        "contextId": job.get("contextId") or "",
        "scopeId": job.get("scopeId"),
        "status": job.get("status"),
        "phase": job.get("phase") or "",
        "detail": job.get("detail") or "",
        "rounds": int(job.get("rounds") or 0),
        "degraded": bool(job.get("degraded")),
        "error": job.get("error") or "",
        "startedAt": job.get("startedAt") or "",
        "updatedAt": job.get("updatedAt") or "",
        "finishedAt": job.get("finishedAt") or "",
    }
    result = job.get("result")
    if job.get("status") == "done" and result:
        payload["result"] = {
            "markdown": result.get("markdown") or "",
            "degraded": bool(result.get("degraded")),
            "scope": result.get("scope"),
            "name": result.get("name"),
            "cached": False,
        }
    return payload


async def _publish(job: dict) -> None:
    """Put one job snapshot on the event bus, never at the job's expense."""
    from common import publish_db_event

    try:
        await publish_db_event(job.get("userId") or "", "brief_job",
                               brief_job_public(job))
    except Exception as exc:  # noqa: BLE001 -- a bus failure is not a job failure
        logger.warning("brief: could not announce a job event: %s", exc)


def _announce(job: dict) -> None:
    """Tell open tabs this job changed state, fire and forget.

    Same shape as the live-notes announce: ``publish_db_event`` awaits a put
    per subscriber, and a browser that stopped reading must not hold the
    coroutine that owns the brief.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # no loop: a sync caller or a unit test
        return
    loop.create_task(_publish(job))


def _running_job_for(user_id: str, kind: str, scope_id: str):
    """The active job for one scope, or None. A finished job is not joined."""
    with _BRIEF_LOCK:
        job = _BRIEF_JOBS.get((user_id, kind, scope_id))
        if job and job.get("status") in _ACTIVE_STATUSES:
            return job
        return None


def _prune() -> None:
    """Drop the oldest finished jobs until a new one fits.

    Only terminal jobs are dropped: a running job is somebody's open request.
    With nothing but running jobs the registry sits at the cap -- it cannot
    grow further without a finish -- which is the bounded state we want.
    """
    with _BRIEF_LOCK:
        if len(_BRIEF_JOBS) < _BRIEF_JOBS_MAX:
            return
        finished = sorted(
            ((str(job.get("finishedAt") or job.get("startedAt") or ""), key)
             for key, job in _BRIEF_JOBS.items()
             if job.get("status") in _TERMINAL_STATUSES),
            key=lambda item: item[0],
        )
        for _, key in finished:
            if len(_BRIEF_JOBS) < _BRIEF_JOBS_MAX:
                break
            _BRIEF_JOBS.pop(key, None)


def _new_job(client_id: str, user_id: str, kind: str, context_id: str,
             scope_id: str) -> dict:
    return {
        "jobId": uuid.uuid4().hex,
        "userId": user_id,
        "kind": kind,
        "clientId": client_id,
        "contextId": context_id or "",
        "scopeId": scope_id,
        "status": "queued",
        "phase": "",
        "detail": "",
        "rounds": 0,
        "degraded": False,
        "error": "",
        "startedAt": "",
        "updatedAt": _now(),
        "finishedAt": "",
        "task": None,
        "result": None,
    }


def _on_phase(job: dict, phase: str, detail: str = "") -> None:
    """Record and announce one phase; 'continuing' closes a tool round."""
    changes = {"phase": phase, "detail": detail or ""}
    if phase == "continuing":
        changes["rounds"] = int(job.get("rounds") or 0) + 1
    _set(job, **changes)
    _announce(job)


async def _show_waiting(job: dict, gate, user_id: str) -> None:
    """Show ``waiting``, block until no recording is open, restore the phase.

    The saved phase is what a reader should see again once audio stops:
    ``waiting`` is a state, not a step, and leaving it up after the recording
    ends would make the job look stuck.
    """
    saved = (job.get("phase") or "", job.get("detail") or "")
    if saved[0] != "waiting":
        _set(job, phase="waiting", detail="")
        _announce(job)
    while gate.blocks_work(user_id):
        await asyncio.sleep(_WAIT_SECONDS)
    _set(job, phase=saved[0], detail=saved[1])
    _announce(job)


async def _guarded(job: dict, fn):
    """Run ``fn()`` under audio priority, redoing a call a recording cancelled.

    ``fn`` is a zero-arg callable returning an awaitable -- for the brief job,
    the whole build. Three rules, all from the one invariant that a recording
    must never degrade or fail a brief:

    - while a recording is open nothing runs: the job shows ``waiting`` and
      sleeps until the gate releases;
    - exactly one hook is registered per call and the whole awaited work runs
      inside it (the brief does not register a second hook for its model or
      tool calls): a recording that starts mid-call cancels the task; the
      cancellation is swallowed, the job shows ``waiting``, and the same step
      runs again afterwards;
    - a CancelledError no recording caused (the process shutting down) is
      re-raised. The hook is always cleared by the object that registered it:
      ``clear_llm_cancel`` matches by identity, so a fresh bound method would
      leave the registration behind.
    """
    user_id = job.get("userId") or ""
    gate = _gate()
    while True:
        if gate.blocks_work(user_id):
            await _show_waiting(job, gate, user_id)
        paused = {"hit": False}
        holder = {}

        def cancel():
            paused["hit"] = True
            task = holder.get("task")
            if task is not None:
                task.cancel()

        if not gate.register_llm_cancel(user_id, cancel):
            # Audio started between the wait and the registration: go round
            # and wait it out; nothing has run.
            continue
        task = asyncio.ensure_future(fn())
        holder["task"] = task
        if paused["hit"]:  # the recording began before the task existed
            task.cancel()
        try:
            return await task
        except asyncio.CancelledError:
            if not paused["hit"]:
                raise
        finally:
            gate.clear_llm_cancel(user_id, cancel)
        # A recording cancelled this call: show waiting, then redo the step.
        await _show_waiting(job, gate, user_id)


async def _run_brief_job(job: dict) -> None:
    """Build one brief under the gate and record how it ended.

    The whole build is one guarded unit: one gate registration covers the model
    call and every tool call inside it. Registering again per nested call would
    let the inner guard swallow a recording's cancellation, leaving the outer
    hook consumed -- a second recording would then not pause the build, and the
    build could continue with a half-mutated LLM conversation. A pause instead
    cancels the whole build, which is redone from fresh state and re-announces
    its phases as it goes.

    A model failure inside ``db_build_brief`` degrades normally -- it returns
    the plain brief, which is cached and the job finishes ``done`` degraded.
    Only an unexpected error reaches the handler here: the job ends ``error``
    with its message, announces it and caches nothing.
    """
    from brief_manager import db_build_brief

    _set(job, status="running", startedAt=_now())
    _announce(job)
    try:
        result = await _guarded(job, lambda: db_build_brief(
            job["clientId"], job["userId"], job.get("contextId") or None,
            force=True,
            on_phase=lambda phase, detail="": _on_phase(job, phase, detail),
            gate_hook=None,
        ))
    except Exception as exc:  # noqa: BLE001 - the job reports, it does not crash
        logger.warning("brief: job %s failed: %s", job.get("jobId"), exc)
        _set(job, status="error", error=str(exc), finishedAt=_now())
        _announce(job)
        return
    _set(job, status="done", phase="done", detail="",
         degraded=bool((result or {}).get("degraded")), result=result,
         finishedAt=_now())
    _announce(job)


async def start_brief_job(client_id: str, user_id: str, context_id: str = None,
                          refresh: bool = False) -> tuple:
    """Start the brief for a scope, or join the one already running.

    Returns ``("result", cached)`` when a fresh brief is cached and ``refresh``
    is not set -- no job is started for an answer that already exists -- else
    ``("job", payload)``. ``refresh`` skips the cache read but still joins a
    running job: asking twice must never run two model passes.
    """
    kind = "context" if context_id else "client"
    scope_id = context_id or client_id
    if not refresh:
        from brief_manager import cached_brief

        cached = await cached_brief(client_id, user_id, context_id)
        if cached:
            return ("result", cached)
    running = _running_job_for(user_id, kind, scope_id)
    if running:
        return ("job", brief_job_public(running))
    _prune()
    job = _new_job(client_id, user_id, kind, context_id, scope_id)
    with _BRIEF_LOCK:
        # Two requests may have raced past _running_job_for; only one job wins
        # the slot, and there is no await between the check and the insert.
        existing = _BRIEF_JOBS.get((user_id, kind, scope_id))
        if existing and existing.get("status") in _ACTIVE_STATUSES:
            return ("job", brief_job_public(existing))
        _BRIEF_JOBS[(user_id, kind, scope_id)] = job
    _announce(job)
    job["task"] = asyncio.create_task(_run_brief_job(job))
    return ("job", brief_job_public(job))


async def brief_resync(client_id: str, user_id: str,
                       context_id: str = None) -> tuple:
    """The state of a scope's brief, without ever starting work.

    A running job wins (``("job", payload)``), then a fresh cached brief
    (``("result", cached)``), else ``("none", None)``. This is what GET answers
    and what a reconnecting browser calls: the read that must be safe to
    repeat.
    """
    kind = "context" if context_id else "client"
    scope_id = context_id or client_id
    running = _running_job_for(user_id, kind, scope_id)
    if running:
        return ("job", brief_job_public(running))
    from brief_manager import cached_brief

    cached = await cached_brief(client_id, user_id, context_id)
    if cached:
        return ("result", cached)
    return ("none", None)
