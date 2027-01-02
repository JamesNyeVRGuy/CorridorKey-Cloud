"""Redis-backed state backend for multi-instance deployment (CRKY-105 Phase 2).

Implements NodeState and JobState protocols using Redis as the shared store.
Selected when CK_REDIS_URL is set; otherwise the server uses InMemoryState.

Key schema:
    ck:node:{id}          — JSON of NodeInfo (to_storage_dict)
    ck:node:{id}:alive    — heartbeat sentinel with 60s TTL
    ck:nodes              — SET of all registered node IDs
    ck:nodes:dismissed    — SET of dismissed node IDs
    ck:job:{id}           — JSON of GPUJob (to_dict)
    ck:queue              — SORTED SET of pending job IDs (lowest score first, see _queue_score)
    ck:jobs:running       — SET of running job IDs
    ck:jobs:history       — SORTED SET of history job IDs (score = completion_time)
    ck:job:{id}:cancel    — cancel flag for running jobs
    ck:settlements        — HASH of waiting credit charges (id -> JSON)
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from backend.job_queue import GPUJob, JobStatus, JobType
from backend.vram import VRAM_TOLERANCE_GB

from .nodes import NodeInfo
from .redis_client import get_redis, run_script

logger = logging.getLogger(__name__)

# Callback type aliases
ProgressCallback = Callable[[str, int, int], None]
WarningCallback = Callable[[str], None]
CompletionCallback = Callable[[str], None]
ErrorCallback = Callable[[str, str], None]

_MAX_HISTORY = 1000
_SETTLEMENTS_KEY = "ck:settlements"
_HEARTBEAT_TTL = 60  # seconds
_PROGRESS_DEBOUNCE_FRAMES = 5  # only write to Redis every N frames


# ---------------------------------------------------------------------------
# Lua scripts
# ---------------------------------------------------------------------------

_LUA_CLAIM_JOB = """\
local queue_key = KEYS[1]
local running_key = KEYS[2]
local claimer_id = ARGV[1]
local accepted_types_json = ARGV[2]
local org_id = ARGV[3]
local local_only_json = ARGV[4]
local now = tonumber(ARGV[5])
local exclude_orgs_json = ARGV[6]
local vram_gb = tonumber(ARGV[7])
local vram_tolerance = tonumber(ARGV[8]) or 0
local claimer_tags = cjson.decode(ARGV[9])
local claimer_org = ARGV[10] or ""

local function effective_job_type(jt)
    if jt == "gvm_alpha" or jt == "videomama_alpha" then
        return "inference"
    end
    return jt
end

local accepted_types = {}
if accepted_types_json ~= "" then
    for _, t in ipairs(cjson.decode(accepted_types_json)) do
        table.insert(accepted_types, effective_job_type(t))
    end
end
local local_only = cjson.decode(local_only_json)
local exclude_orgs = {}
if exclude_orgs_json ~= nil and exclude_orgs_json ~= "" then
    exclude_orgs = cjson.decode(exclude_orgs_json)
end
local function contains(arr, val)
    for _, v in ipairs(arr) do
        if v == val then return true end
    end
    return false
end

local function is_null(v)
    return v == nil or v == cjson.null or v == ""
end

local job_ids = redis.call('ZRANGE', queue_key, 0, -1)
for _, job_id in ipairs(job_ids) do
    local job_json = redis.call('GET', 'ck:job:' .. job_id)
    if job_json then
        local job = cjson.decode(job_json)
        local effective_type = effective_job_type(job.job_type)
        -- The removed matte jobs asked for more VRAM than inference needs
        if effective_type ~= job.job_type and (tonumber(job.min_vram_gb) or 0) > 6 then
            job.min_vram_gb = 6
        end
        local skip = false
        if not is_null(job.preferred_node) and job.preferred_node ~= claimer_id then
            skip = true
        end
        if not skip and claimer_id ~= "local" and string.sub(claimer_id, 1, 6) ~= "local:"
            and contains(local_only, effective_type) then
            skip = true
        end
        local seen_type = effective_type
        if seen_type == "verify_inference" then
            seen_type = "inference"
            if claimer_id == "local" or string.sub(claimer_id, 1, 6) == "local:" or #claimer_tags == 0 then
                skip = true
            end
            for _, tag in ipairs(job.params["_verify_not_by"] or {}) do
                if contains(claimer_tags, tag) then skip = true end
            end
        end
        if not skip and #accepted_types > 0 and not contains(accepted_types, seen_type) then
            skip = true
        end
        if not skip and #exclude_orgs > 0 and not is_null(job.org_id) and contains(exclude_orgs, job.org_id) then
            skip = true
        end
        if not skip and org_id ~= "" and not is_null(job.org_id) and job.org_id ~= org_id then
            skip = true
        end
        -- OWN_NODES_ONLY: the org can't pay for this job, so only its owner's nodes may run it
        if not skip and type(job.params) == "table" and type(job.params["_own_nodes_only"]) == "table"
            and not contains(local_only, effective_type)
            and not contains(job.params["_own_nodes_only"], claimer_org) then
            skip = true
        end
        if not skip and vram_gb ~= nil and vram_gb > 0 then
            local req_vram = tonumber(job.min_vram_gb) or 0
            if req_vram > 0 and (vram_gb + vram_tolerance + 1e-6) < req_vram then
                skip = true
            end
        end
        if not skip then
            redis.call('ZREM', queue_key, job_id)
            redis.call('SADD', running_key, job_id)
            local waiting_prefix = "Waiting for a node with "
            if not is_null(job.error_message)
                and string.sub(job.error_message, 1, string.len(waiting_prefix)) == waiting_prefix then
                job.error_message = cjson.null
            end
            job.job_type = effective_type
            job.status = "running"
            job.claimed_by = claimer_id
            job.started_at = now
            job.last_progress_at = now  -- a requeued job must not inherit its old stall timer
            redis.call('SET', 'ck:job:' .. job_id, cjson.encode(job))
            return job_id
        end
    end
end
return nil
"""

_LUA_FINISH_JOB = """\
local job_key = KEYS[1]
local running_key = KEYS[2]
local history_key = KEYS[3]
local cancel_key = KEYS[4]
local settlements_key = KEYS[5]
local job_id = ARGV[1]
local expected_claimer = ARGV[2]
local new_job_json = ARGV[3]
local score = tonumber(ARGV[4])
local settlement_id = ARGV[5] or ""
local settlement_json = ARGV[6] or ""

local existing_json = redis.call('GET', job_key)
if not existing_json then
    return "missing"
end
local existing = cjson.decode(existing_json)
local current_claimer = ""
if existing.claimed_by ~= nil and existing.claimed_by ~= cjson.null then
    current_claimer = tostring(existing.claimed_by)
end
if existing.status ~= "running" then
    return "stale:" .. tostring(existing.status) .. ":" .. current_claimer
end
if expected_claimer ~= "" and current_claimer ~= expected_claimer then
    return "stale:" .. tostring(existing.status) .. ":" .. current_claimer
end

redis.call('SREM', running_key, job_id)
redis.call('ZADD', history_key, score, job_id)
redis.call('SET', job_key, new_job_json)
redis.call('DEL', cancel_key)
if settlement_id ~= "" and settlement_json ~= "" then
    redis.call('HSET', settlements_key, settlement_id, settlement_json)
end
return "ok"
"""

_LUA_REQUEUE_JOB = """\
local job_key = KEYS[1]
local running_key = KEYS[2]
local queue_key = KEYS[3]
local cancel_key = KEYS[4]
local job_id = ARGV[1]
local expected_claimer = ARGV[2]
local claimer_is_null = ARGV[3] == "1"
local new_job_json = ARGV[4]
local score = tonumber(ARGV[5])
local expected_started = tonumber(ARGV[6]) or 0
local existing_json = redis.call('GET', job_key)
if not existing_json then return "missing" end
local existing = cjson.decode(existing_json)
local current_is_null = existing.claimed_by == nil or existing.claimed_by == cjson.null
local current_claimer = ""
if not current_is_null then current_claimer = tostring(existing.claimed_by) end
if existing.status ~= "running" or current_is_null ~= claimer_is_null
    or (not claimer_is_null and current_claimer ~= expected_claimer) then
    return "stale"
end
-- The same node may have claimed the job again since it was read.
-- Times are compared to the millisecond, because cjson can shorten them.
if math.abs((tonumber(existing.started_at) or 0) - expected_started) > 0.001 then return "stale" end
-- Preserve a cancellation that arrived after the caller's initial check.
if redis.call('EXISTS', cancel_key) == 1 then return "cancel_requested" end
redis.call('SREM', running_key, job_id)
redis.call('ZADD', queue_key, score, job_id)
redis.call('SET', job_key, new_job_json)
redis.call('DEL', cancel_key)
return "ok"
"""

_LUA_UPDATE_JOB = """\
local job_key = KEYS[1]
local expected_claimer = ARGV[1]
local new_job_json = ARGV[2]

local existing_json = redis.call('GET', job_key)
if not existing_json then
    return "missing"
end
if expected_claimer ~= "" then
    local existing = cjson.decode(existing_json)
    local current_claimer = ""
    if existing.claimed_by ~= nil and existing.claimed_by ~= cjson.null then
        current_claimer = tostring(existing.claimed_by)
    end
    if existing.status ~= "running" or current_claimer ~= expected_claimer then
        return "stale:" .. tostring(existing.status) .. ":" .. current_claimer
    end
end
redis.call('SET', job_key, new_job_json)
return "ok"
"""

_LUA_SUBMIT_JOB = """\
local queue_key = KEYS[1]
local running_key = KEYS[2]
local job_id = ARGV[1]
local job_json = ARGV[2]
local score = tonumber(ARGV[3])
local job_type = ARGV[4]
local clip_name = ARGV[5]
local shard_group = ARGV[6]
local is_preview = ARGV[7]
local org_id = ARGV[8] or ""

local function org_key(v)
    if v == nil or v == cjson.null or v == "" then return "" end
    return tostring(v)
end
local job_org = org_key(org_id)

local function effective_job_type(jt)
    if jt == "gvm_alpha" or jt == "videomama_alpha" then
        return "inference"
    end
    return jt
end

if is_preview == "1" then
    local queued_ids = redis.call('ZRANGE', queue_key, 0, -1)
    for _, qid in ipairs(queued_ids) do
        local qjson = redis.call('GET', 'ck:job:' .. qid)
        if qjson then
            local qjob = cjson.decode(qjson)
            if qjob.job_type == "preview_reprocess" and org_key(qjob.org_id) == job_org then
                redis.call('ZREM', queue_key, qid)
                qjob.status = "cancelled"
                redis.call('SET', 'ck:job:' .. qid, cjson.encode(qjob))
            end
        end
    end
else
    if shard_group == "" then
        local queued_ids = redis.call('ZRANGE', queue_key, 0, -1)
        for _, qid in ipairs(queued_ids) do
            local qjson = redis.call('GET', 'ck:job:' .. qid)
            if qjson then
                local qjob = cjson.decode(qjson)
                if qjob.clip_name == clip_name and effective_job_type(qjob.job_type) == job_type
                   and org_key(qjob.org_id) == job_org then
                    return 0
                end
            end
        end
        local running_ids = redis.call('SMEMBERS', running_key)
        for _, rid in ipairs(running_ids) do
            local rjson = redis.call('GET', 'ck:job:' .. rid)
            if rjson then
                local rjob = cjson.decode(rjson)
                if rjob.clip_name == clip_name and effective_job_type(rjob.job_type) == job_type
                   and rjob.status == "running" and org_key(rjob.org_id) == job_org then
                    return 0
                end
            end
        end
    end
end

redis.call('SET', 'ck:job:' .. job_id, job_json)
redis.call('ZADD', queue_key, score, job_id)
return 1
"""


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def _node_key(node_id: str) -> str:
    return f"ck:node:{node_id}"


def _alive_key(node_id: str) -> str:
    return f"ck:node:{node_id}:alive"


def _job_key(job_id: str) -> str:
    return f"ck:job:{job_id}"


def _cancel_key(job_id: str) -> str:
    return f"ck:job:{job_id}:cancel"


def _load_node(data: str | None) -> NodeInfo | None:
    if data is None:
        return None
    return NodeInfo.from_dict(json.loads(data))


def _load_job(data: str | None) -> GPUJob | None:
    if data is None:
        return None
    return GPUJob.from_dict(json.loads(data))


def _save_node(node: NodeInfo) -> str:
    return json.dumps(node.to_storage_dict())


def _save_job(job: GPUJob) -> str:
    return json.dumps(job.to_dict())


# ---------------------------------------------------------------------------
# RedisNodeState
# ---------------------------------------------------------------------------


class RedisNodeState:
    """Node registry backed by Redis."""

    def register(self, info: NodeInfo) -> None:
        r = get_redis()
        pipe = r.pipeline()
        pipe.srem("ck:nodes:dismissed", info.node_id)

        # On re-register: merge new fields into existing node, preserve UI settings.
        # CRKY-197: visibility is UI-set and must be preserved the same way
        # paused/schedule/accepted_types are, or a docker container restart will
        # reset shared nodes back to private.
        existing_json = r.get(_node_key(info.node_id))
        if existing_json:
            existing = NodeInfo.from_dict(json.loads(existing_json))
            info.paused = existing.paused
            info.schedule = existing.schedule
            info.accepted_types = existing.accepted_types
            info.visibility = existing.visibility
            if not info.owner_user_id:
                info.owner_user_id = existing.owner_user_id
            info.health_history = existing.health_history
            info.recent_logs = existing.recent_logs
            if not info.org_id:
                info.org_id = existing.org_id

        info.status = "online"
        info.last_heartbeat = time.time()
        pipe.set(_node_key(info.node_id), _save_node(info))
        pipe.sadd("ck:nodes", info.node_id)
        pipe.set(_alive_key(info.node_id), "1", ex=_HEARTBEAT_TTL)
        pipe.execute()
        logger.info(f"Node registered: {info.name} ({info.node_id})")

    def heartbeat(self, node_id: str, vram_free_gb: float = 0.0, status: str = "online") -> bool:
        r = get_redis()
        data = r.get(_node_key(node_id))
        if data is None:
            return False
        node = NodeInfo.from_dict(json.loads(data))
        node.last_heartbeat = time.time()
        node.vram_free_gb = vram_free_gb
        node.status = status
        pipe = r.pipeline()
        pipe.set(_node_key(node_id), _save_node(node))
        pipe.set(_alive_key(node_id), "1", ex=_HEARTBEAT_TTL)
        pipe.execute()
        return True

    def unregister(self, node_id: str, dismiss: bool = False) -> None:
        r = get_redis()
        pipe = r.pipeline()
        pipe.delete(_node_key(node_id), _alive_key(node_id))
        pipe.srem("ck:nodes", node_id)
        if dismiss:
            pipe.sadd("ck:nodes:dismissed", node_id)
        pipe.execute()
        logger.info(f"Node unregistered: {node_id}")

    def update_node(self, node_id: str, info: NodeInfo) -> None:
        """Write back a mutated NodeInfo to Redis."""
        r = get_redis()
        if r.sismember("ck:nodes", node_id):
            r.set(_node_key(node_id), _save_node(info))

    def set_busy(self, node_id: str, job_id: str) -> None:
        r = get_redis()
        data = r.get(_node_key(node_id))
        if data is None:
            return
        node = NodeInfo.from_dict(json.loads(data))
        node.status = "busy"
        node.current_job_id = job_id
        r.set(_node_key(node_id), _save_node(node))

    def set_idle(self, node_id: str) -> None:
        r = get_redis()
        data = r.get(_node_key(node_id))
        if data is None:
            return
        node = NodeInfo.from_dict(json.loads(data))
        node.status = "online"
        node.current_job_id = None
        r.set(_node_key(node_id), _save_node(node))

    def get_node(self, node_id: str) -> NodeInfo | None:
        r = get_redis()
        data = r.get(_node_key(node_id))
        node = _load_node(data)
        if node is not None:
            # Patch liveness from TTL key (authoritative for Redis backend)
            alive = r.exists(_alive_key(node_id))
            if not alive:
                node.last_heartbeat = 0  # force is_alive → False
        return node

    def list_nodes(self) -> list[NodeInfo]:
        r = get_redis()
        node_ids = r.smembers("ck:nodes")
        if not node_ids:
            return []
        # Batch fetch all node data
        keys = [_node_key(nid) for nid in node_ids]
        values = r.mget(keys)
        alive_pipe = r.pipeline()
        for nid in node_ids:
            alive_pipe.exists(_alive_key(nid))
        alive_flags = alive_pipe.execute()

        nodes = []
        for data, alive in zip(values, alive_flags, strict=True):
            node = _load_node(data)
            if node is not None:
                if not alive:
                    node.last_heartbeat = 0
                nodes.append(node)
        return nodes

    def get_available_node(self, min_vram_gb: float = 0.0) -> NodeInfo | None:
        for node in self.list_nodes():
            if node.is_alive and node.status == "online":
                if min_vram_gb <= 0 or node.vram_free_gb >= min_vram_gb:
                    return node
        return None

    def is_dismissed(self, node_id: str) -> bool:
        return bool(get_redis().sismember("ck:nodes:dismissed", node_id))

    @property
    def online_count(self) -> int:
        r = get_redis()
        node_ids = r.smembers("ck:nodes")
        if not node_ids:
            return 0
        pipe = r.pipeline()
        for nid in node_ids:
            pipe.exists(_alive_key(nid))
        return sum(pipe.execute())


# ---------------------------------------------------------------------------
# RedisJobState
# ---------------------------------------------------------------------------

_LOCAL_ONLY_TYPES = [JobType.VIDEO_EXTRACT.value, JobType.VIDEO_STITCH.value]


# Changing the job only while it is still queued can't overwrite a claim made at the same moment.
_LUA_SET_PRIORITY = """
local job_json = redis.call('GET', KEYS[2])
if not job_json or not redis.call('ZSCORE', KEYS[1], ARGV[1]) then
    return 0
end
local job = cjson.decode(job_json)
job.priority = tonumber(ARGV[2])
redis.call('SET', KEYS[2], cjson.encode(job))
redis.call('ZADD', KEYS[1], ARGV[3], ARGV[1])
return 1
"""

# Larger than any time in milliseconds, so priority always wins over age.
_PRIORITY_STEP = 10_000_000_000_000
# Scores are doubles; beyond this they can't hold the time as well.
_MAX_PRIORITY = 800


def _queue_score(priority: int, *, front: bool = False) -> float:
    """Sort key of a queued job, lowest first: higher priority, then older.

    *front* puts the job before all others of its priority.
    """
    priority = max(-_MAX_PRIORITY, min(_MAX_PRIORITY, priority))
    now_ms = time.time_ns() / 1_000_000
    return (now_ms / 1000 if front else now_ms) - priority * _PRIORITY_STEP


class RedisJobState:
    """Job queue backed by Redis."""

    def __init__(self) -> None:
        # Callbacks are instance-local (fired on the instance handling the event)
        self.on_progress: ProgressCallback | None = None
        self.on_warning: WarningCallback | None = None
        self.on_completion: CompletionCallback | None = None
        self.on_error: ErrorCallback | None = None
        self._progress_counters: dict[str, int] = {}  # job_id -> frame count for debounce

    # --- Core operations ---

    def submit(self, job: GPUJob) -> bool:
        job.status = JobStatus.QUEUED
        score = _queue_score(job.priority)
        result = run_script(
            "submit_job",
            _LUA_SUBMIT_JOB,
            keys=["ck:queue", "ck:jobs:running"],
            args=[
                job.id,
                _save_job(job),
                str(score),
                job.job_type.value,
                job.clip_name,
                job.shard_group or "",
                "1" if job.job_type == JobType.PREVIEW_REPROCESS else "0",
                job.org_id or "",
            ],
        )
        submitted = int(result) == 1
        if submitted:
            logger.info(f"Job queued [{job.id}]: {job.job_type.value} for '{job.clip_name}'")
        else:
            logger.warning(f"Duplicate job rejected: {job.job_type.value} for '{job.clip_name}'")
        return submitted

    def next_job(self) -> GPUJob | None:
        r = get_redis()
        result = r.zrange("ck:queue", 0, 0)
        if not result:
            return None
        return _load_job(r.get(_job_key(result[0])))

    def claim_job(
        self,
        claimer_id: str = "local",
        accepted_types: list[str] | None = None,
        org_id: str | None = None,
        exclude_orgs: set[str] | None = None,
        engines: list[str] | None = None,
        default_engine: str | None = None,
        vram_gb: float | None = None,
        claimer_tags: list[str] | None = None,
        claimer_org: str | None = None,
    ) -> GPUJob | None:
        job_id = run_script(
            "claim_job",
            _LUA_CLAIM_JOB,
            keys=["ck:queue", "ck:jobs:running"],
            args=[
                claimer_id,
                json.dumps(accepted_types) if accepted_types else "",
                org_id or "",
                json.dumps(_LOCAL_ONLY_TYPES),
                str(time.time()),
                json.dumps(list(exclude_orgs)) if exclude_orgs else "",
                "" if vram_gb is None else str(vram_gb),
                str(VRAM_TOLERANCE_GB),
                json.dumps(claimer_tags or []),
                claimer_org or "",
            ],
        )
        if job_id is None:
            return None
        r = get_redis()
        job = _load_job(r.get(_job_key(job_id)))
        if job:
            logger.info(f"Job claimed [{job.id}] by {claimer_id}: {job.job_type.value} for '{job.clip_name}'")
        return job

    def start_job(self, job: GPUJob) -> None:
        r = get_redis()
        job.status = JobStatus.RUNNING
        job.started_at = time.time()
        pipe = r.pipeline()
        pipe.zrem("ck:queue", job.id)
        pipe.sadd("ck:jobs:running", job.id)
        pipe.set(_job_key(job.id), _save_job(job))
        pipe.execute()
        logger.info(f"Job started [{job.id}]: {job.job_type.value} for '{job.clip_name}'")

    def _finish_job(
        self,
        job: GPUJob,
        new_status: JobStatus,
        *,
        completed_at: float | None = None,
        error: str | None = None,
        score: float,
        settlement: dict[str, Any] | None = None,
    ) -> bool:
        expected_claimer = job.claimed_by or ""
        candidate = GPUJob.from_dict(job.to_dict())
        candidate.status = new_status
        if completed_at is not None:
            candidate.completed_at = completed_at
        if error is not None:
            candidate.error_message = error
        settlement_id = str(settlement["id"]) if settlement else ""
        settlement_json = json.dumps(settlement) if settlement else ""
        result = run_script(
            "finish_job",
            _LUA_FINISH_JOB,
            keys=[_job_key(job.id), "ck:jobs:running", "ck:jobs:history", _cancel_key(job.id), _SETTLEMENTS_KEY],
            args=[job.id, expected_claimer, _save_job(candidate), str(score), settlement_id, settlement_json],
        )
        if result != "ok":
            logger.warning(
                "Skipped %s for job [%s]: claim %r is no longer active (%s)",
                new_status.value,
                job.id,
                expected_claimer,
                result,
            )
            self._progress_counters.pop(job.id, None)
            return False
        job.status = new_status
        if completed_at is not None:
            job.completed_at = completed_at
        if error is not None:
            job.error_message = error
        self._trim_history()
        self._progress_counters.pop(job.id, None)
        return True

    def complete_job(self, job: GPUJob, settlement: dict[str, Any] | None = None) -> bool:
        now = time.time()
        if not self._finish_job(job, JobStatus.COMPLETED, completed_at=now, score=now, settlement=settlement):
            return False
        logger.info(f"Job completed [{job.id}]: {job.job_type.value} for '{job.clip_name}'")
        if self.on_completion:
            self.on_completion(job.clip_name)
        return True

    def fail_job(self, job: GPUJob, error: str) -> bool:
        if not self._finish_job(job, JobStatus.FAILED, error=error, score=time.time()):
            return False
        logger.error(f"Job failed [{job.id}]: {job.job_type.value} for '{job.clip_name}': {error}")
        if self.on_error:
            self.on_error(job.clip_name, error)
        return True

    def move_job(self, job_id: str, position: int) -> bool:
        r = get_redis()
        ordered = r.zrange("ck:queue", 0, -1, withscores=True)
        scores = [score for jid, score in ordered if jid != job_id]
        if len(scores) == len(ordered):
            return False
        pos = max(0, min(position, len(scores)))
        if not scores:
            return True
        if pos == 0:
            new_score = scores[0] - 1
        elif pos == len(scores):
            new_score = scores[-1] + 1
        else:
            new_score = (scores[pos - 1] + scores[pos]) / 2
        pipe = r.pipeline()
        pipe.zrem("ck:queue", job_id)
        pipe.zadd("ck:queue", {job_id: new_score})
        pipe.execute()
        logger.info(f"Job [{job_id}] moved to position {position}")
        return True

    def set_job_priority(self, job_id: str, priority: int) -> bool:
        """Put a queued job last among jobs of *priority*. Returns False if it isn't queued."""
        changed = run_script(
            "set_priority",
            _LUA_SET_PRIORITY,
            keys=["ck:queue", _job_key(job_id)],
            args=[job_id, str(priority), repr(_queue_score(priority))],
        )
        return int(changed) == 1

    def requeue_job(self, job: GPUJob) -> bool:
        previous = GPUJob.from_dict(job.to_dict())
        candidate = GPUJob.from_dict(job.to_dict())
        candidate.status = JobStatus.QUEUED
        candidate.claimed_by = None
        candidate.current_frame = 0
        candidate.total_frames = 0
        candidate.phase = ""
        candidate.phase_current = 0
        candidate.phase_total = 0
        candidate.last_progress_at = 0
        score = _queue_score(candidate.priority, front=True)
        result = run_script(
            "requeue_job",
            _LUA_REQUEUE_JOB,
            keys=[_job_key(job.id), "ck:jobs:running", "ck:queue", _cancel_key(job.id)],
            args=[
                job.id,
                previous.claimed_by or "",
                "1" if previous.claimed_by is None else "0",
                _save_job(candidate),
                str(score),
                repr(float(previous.started_at or 0)),
            ],
        )
        if result != "ok":
            return False
        job.status = candidate.status
        job.claimed_by = candidate.claimed_by
        job.current_frame = candidate.current_frame
        job.total_frames = candidate.total_frames
        job.phase = candidate.phase
        job.phase_current = candidate.phase_current
        job.phase_total = candidate.phase_total
        job.last_progress_at = candidate.last_progress_at
        try:
            from .routes.nodes import clear_uploaded_frames

            clear_uploaded_frames(previous)
        except Exception:
            logger.debug("Failed to clear uploaded frame tracking on requeue", exc_info=True)
        self._progress_counters.pop(job.id, None)
        logger.info(f"Job requeued [{job.id}]: {job.job_type.value} for '{job.clip_name}'")
        return True

    def mark_cancelled(self, job: GPUJob, settlement: dict[str, Any] | None = None) -> bool:
        if not self._finish_job(job, JobStatus.CANCELLED, score=time.time(), settlement=settlement):
            return False
        logger.info(f"Job cancelled [{job.id}]: {job.job_type.value} for '{job.clip_name}'")
        return True

    def pending_settlements(self) -> list[dict[str, Any]]:
        raw = get_redis().hgetall(_SETTLEMENTS_KEY)
        if not raw:
            return []
        items: list[dict[str, Any]] = []
        for sid, payload in raw.items():
            try:
                data = json.loads(payload)
            except Exception:
                logger.error("Corrupt credit settlement entry %s in %s; skipping", sid, _SETTLEMENTS_KEY)
                continue
            if isinstance(data, dict):
                data.setdefault("id", sid)
                items.append(data)
        items.sort(key=lambda s: (float(s.get("created_at") or 0.0), str(s.get("id") or "")))
        return items

    def remove_settlement(self, settlement_id: str) -> None:
        if settlement_id:
            get_redis().hdel(_SETTLEMENTS_KEY, settlement_id)

    def cancel_job(self, job: GPUJob) -> None:
        r = get_redis()
        if job.status == JobStatus.QUEUED:
            cancelled = GPUJob.from_dict(job.to_dict())
            cancelled.status = JobStatus.CANCELLED
            res = r.eval(
                """
if redis.call('ZREM', KEYS[1], ARGV[1]) == 1 then
    redis.call('ZADD', KEYS[2], ARGV[2], ARGV[1])
    redis.call('SET', KEYS[3], ARGV[3])
    return 1
end
if redis.call('SISMEMBER', KEYS[4], ARGV[1]) == 1 then
    redis.call('SET', KEYS[5], '1')
    return 2
end
return 0
""",
                5,
                "ck:queue",
                "ck:jobs:history",
                _job_key(job.id),
                "ck:jobs:running",
                _cancel_key(job.id),
                job.id,
                str(time.time()),
                _save_job(cancelled),
            )
            if res == 1:
                job.status = JobStatus.CANCELLED
                self._trim_history()
                logger.info(f"Job removed from queue [{job.id}]")
            elif res == 2:
                job.request_cancel()
                try:
                    r.publish("ck:ws:cancel", json.dumps({"job_id": job.id}))
                except Exception:
                    logger.debug("Failed to publish cancel event", exc_info=True)
                logger.info(f"Job cancel requested after claim [{job.id}]")
        elif job.status == JobStatus.RUNNING:
            # Set cancel flag — worker or node will pick it up
            r.set(_cancel_key(job.id), "1")
            job.request_cancel()
            # Publish to all instances for cross-instance cancel (CRKY-105 Phase 3)
            try:
                r.publish("ck:ws:cancel", json.dumps({"job_id": job.id}))
            except Exception:
                logger.debug("Failed to publish cancel event", exc_info=True)
            logger.info(f"Job cancel requested [{job.id}]")

    def is_cancel_requested(self, job: GPUJob) -> bool:
        """True if the user cancelled this running job.

        Jobs loaded from Redis are copies without the in-process cancel flag,
        so the stored flag is the only one every instance can see.
        """
        return bool(get_redis().exists(_cancel_key(job.id)))

    def cancel_current(self) -> None:
        r = get_redis()
        running_ids = r.smembers("ck:jobs:running")
        pipe = r.pipeline()
        for jid in running_ids:
            pipe.set(_cancel_key(jid), "1")
        pipe.execute()
        for jid in running_ids:
            try:
                r.publish("ck:ws:cancel", json.dumps({"job_id": jid}))
            except Exception:
                pass

    def cancel_all(self) -> None:
        r = get_redis()
        now = time.time()
        # Cancel running
        running_ids = r.smembers("ck:jobs:running")
        pipe = r.pipeline()
        for jid in running_ids:
            pipe.set(_cancel_key(jid), "1")
        # Move queued to history as cancelled
        queued_ids = r.zrange("ck:queue", 0, -1)
        for qid in queued_ids:
            data = r.get(_job_key(qid))
            if data:
                job = GPUJob.from_dict(json.loads(data))
                job.status = JobStatus.CANCELLED
                pipe.set(_job_key(qid), _save_job(job))
                pipe.zadd("ck:jobs:history", {qid: now})
        pipe.delete("ck:queue")
        pipe.execute()
        for jid in running_ids:
            try:
                r.publish("ck:ws:cancel", json.dumps({"job_id": jid}))
            except Exception:
                logger.debug("Failed to publish cancel event", exc_info=True)
        self._trim_history()
        logger.info("All jobs cancelled")

    def report_progress(self, clip_name: str, current: int, total: int) -> None:
        r = get_redis()
        running_ids = r.smembers("ck:jobs:running")
        for jid in running_ids:
            data = r.get(_job_key(jid))
            if data:
                job_data = json.loads(data)
                if job_data.get("clip_name") == clip_name and job_data.get("status") == "running":
                    # Debounce: only write to Redis every N frames
                    count = self._progress_counters.get(jid, 0) + 1
                    self._progress_counters[jid] = count
                    if count % _PROGRESS_DEBOUNCE_FRAMES == 0 or current >= total:
                        job_data["current_frame"] = current
                        job_data["total_frames"] = total
                        r.set(_job_key(jid), json.dumps(job_data))
                    break
        if self.on_progress:
            self.on_progress(clip_name, current, total)

    def report_warning(self, message: str) -> None:
        logger.warning(message)
        if self.on_warning:
            self.on_warning(message)

    def find_job_by_id(self, job_id: str) -> GPUJob | None:
        return _load_job(get_redis().get(_job_key(job_id)))

    def update_job(self, job: GPUJob) -> None:
        """Write back a mutated job. Needed because find_job_by_id returns a
        deserialized copy on Redis; without this, mutations from route handlers
        (progress reports, cancellation flags) don't round-trip and are lost
        (CRKY-189: progress updates landed on an ephemeral copy and
        total_frames stayed 0 through to completion)."""
        expected_claimer = job.claimed_by or ""
        result = run_script(
            "update_job",
            _LUA_UPDATE_JOB,
            keys=[_job_key(job.id)],
            args=[expected_claimer, _save_job(job)],
        )
        if result not in ("ok", "missing"):
            logger.warning(
                "Skipped update for job [%s]: claim %r is no longer active (%s)",
                job.id,
                expected_claimer,
                result,
            )

    # --- Shard operations ---

    def _all_shard_jobs(self, shard_group: str) -> list[GPUJob]:
        """Get all jobs in a shard group (scans running + queue + history)."""
        r = get_redis()
        all_ids: set[str] = set()
        all_ids.update(r.smembers("ck:jobs:running"))
        all_ids.update(r.zrange("ck:queue", 0, -1))
        all_ids.update(r.zrange("ck:jobs:history", 0, -1))
        if not all_ids:
            return []
        values = r.mget([_job_key(jid) for jid in all_ids])
        jobs = []
        for data in values:
            job = _load_job(data)
            if job and job.shard_group == shard_group:
                jobs.append(job)
        return jobs

    def shard_group_progress(self, shard_group: str) -> dict[str, Any]:
        shards = self._all_shard_jobs(shard_group)
        if not shards:
            return {
                "total_shards": 0,
                "completed": 0,
                "running": 0,
                "failed": 0,
                "current_frame": 0,
                "total_frames": 0,
            }
        return {
            "shard_group": shard_group,
            "total_shards": len(shards),
            "completed": sum(1 for s in shards if s.status == JobStatus.COMPLETED),
            "running": sum(1 for s in shards if s.status == JobStatus.RUNNING),
            "failed": sum(1 for s in shards if s.status == JobStatus.FAILED),
            "cancelled": sum(1 for s in shards if s.status == JobStatus.CANCELLED),
            "current_frame": sum(s.current_frame for s in shards),
            "total_frames": sum(s.total_frames for s in shards),
        }

    def shard_group_all_done(self, shard_group: str) -> bool:
        if not shard_group:
            return True
        shards = self._all_shard_jobs(shard_group)
        if not shards:
            return True
        terminal = {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}
        return all(s.status in terminal for s in shards)

    def cancel_shard_group(self, shard_group: str) -> int:
        r = get_redis()
        cancelled = 0
        # Cancel queued shards
        queued_ids = r.zrange("ck:queue", 0, -1)
        pipe = r.pipeline()
        for qid in queued_ids:
            data = r.get(_job_key(qid))
            if data:
                job = GPUJob.from_dict(json.loads(data))
                if job.shard_group == shard_group:
                    pipe.zrem("ck:queue", qid)
                    job.status = JobStatus.CANCELLED
                    pipe.zadd("ck:jobs:history", {qid: time.time()})
                    pipe.set(_job_key(qid), _save_job(job))
                    cancelled += 1
        # Set cancel flag on running shards
        cancelled_running: list[str] = []
        running_ids = r.smembers("ck:jobs:running")
        for rid in running_ids:
            data = r.get(_job_key(rid))
            if data:
                job = GPUJob.from_dict(json.loads(data))
                if job.shard_group == shard_group and job.status == JobStatus.RUNNING:
                    pipe.set(_cancel_key(rid), "1")
                    cancelled_running.append(rid)
                    cancelled += 1
        pipe.execute()
        for rid in cancelled_running:
            try:
                r.publish("ck:ws:cancel", json.dumps({"job_id": rid}))
            except Exception:
                pass
        if cancelled:
            logger.info(f"Cancelled {cancelled} shards in group {shard_group}")
        return cancelled

    def retry_failed_shards(self, shard_group: str) -> list[GPUJob]:
        shards = self._all_shard_jobs(shard_group)
        failed = [s for s in shards if s.status == JobStatus.FAILED]
        submitted = []
        for old in failed:
            job = GPUJob(
                job_type=old.job_type,
                clip_name=old.clip_name,
                params=dict(old.params),
                shard_group=old.shard_group,
                shard_index=old.shard_index,
                shard_total=old.shard_total,
                org_id=old.org_id,
                submitted_by=old.submitted_by,
                min_vram_gb=old.min_vram_gb,
                billable_frames=old.billable_frames,
            )
            if self.submit(job):
                submitted.append(job)
        return submitted

    # --- History ---

    def restore_history(self, jobs: list[GPUJob]) -> None:
        """Restore history from persistent storage (no-op if history already exists in Redis)."""
        r = get_redis()
        if r.zcard("ck:jobs:history") > 0:
            return  # Redis already has history, don't overwrite
        if not jobs:
            return
        pipe = r.pipeline()
        for job in jobs:
            ts = job.completed_at if job.completed_at else time.time()
            pipe.set(_job_key(job.id), _save_job(job))
            pipe.zadd("ck:jobs:history", {job.id: ts})
        pipe.execute()
        self._trim_history()

    def clear_history(self) -> None:
        r = get_redis()
        history_ids = r.zrange("ck:jobs:history", 0, -1)
        if history_ids:
            pipe = r.pipeline()
            for jid in history_ids:
                pipe.delete(_job_key(jid))
            pipe.delete("ck:jobs:history")
            pipe.execute()

    def remove_job(self, job_id: str) -> None:
        r = get_redis()
        pipe = r.pipeline()
        pipe.zrem("ck:jobs:history", job_id)
        pipe.delete(_job_key(job_id))
        pipe.execute()

    # --- Read-only properties ---

    @property
    def has_pending(self) -> bool:
        return get_redis().zcard("ck:queue") > 0

    @property
    def current_job(self) -> GPUJob | None:
        r = get_redis()
        running_ids = r.smembers("ck:jobs:running")
        if not running_ids:
            return None
        first_id = next(iter(running_ids))
        return _load_job(r.get(_job_key(first_id)))

    @property
    def running_jobs(self) -> list[GPUJob]:
        r = get_redis()
        running_ids = r.smembers("ck:jobs:running")
        if not running_ids:
            return []
        values = r.mget([_job_key(jid) for jid in running_ids])
        return [j for j in (_load_job(v) for v in values) if j is not None]

    @property
    def pending_count(self) -> int:
        return get_redis().zcard("ck:queue")

    @property
    def queue_snapshot(self) -> list[GPUJob]:
        r = get_redis()
        job_ids = r.zrange("ck:queue", 0, -1)
        if not job_ids:
            return []
        values = r.mget([_job_key(jid) for jid in job_ids])
        return [j for j in (_load_job(v) for v in values) if j is not None]

    @property
    def history_snapshot(self) -> list[GPUJob]:
        r = get_redis()
        job_ids = r.zrange("ck:jobs:history", 0, -1)
        if not job_ids:
            return []
        values = r.mget([_job_key(jid) for jid in job_ids])
        return [j for j in (_load_job(v) for v in values) if j is not None]

    @property
    def all_jobs_snapshot(self) -> list[GPUJob]:
        result = self.running_jobs
        result.extend(self.queue_snapshot)
        result.extend(self.history_snapshot)
        return result

    # --- Internal ---

    def _trim_history(self) -> None:
        """Keep history at most _MAX_HISTORY entries, evict oldest."""
        r = get_redis()
        count = r.zcard("ck:jobs:history")
        if count <= _MAX_HISTORY:
            return
        # Get IDs to evict (oldest = lowest score)
        evict_count = count - _MAX_HISTORY
        evicted = r.zrange("ck:jobs:history", 0, evict_count - 1)
        pipe = r.pipeline()
        pipe.zremrangebyrank("ck:jobs:history", 0, evict_count - 1)
        for jid in evicted:
            pipe.delete(_job_key(jid))
        pipe.execute()
