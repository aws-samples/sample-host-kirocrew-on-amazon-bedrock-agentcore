from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import signal
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, cast

import boto3  # type: ignore[import-untyped]
from aiohttp import ClientSession, web
from botocore.config import Config as BotocoreConfig  # type: ignore[import-untyped]
from cryptography.exceptions import InvalidSignature
from kirocrew_agentcore_adapter.identity import (
    KiroAuthState,
    KiroIdentityConfig,
    KiroIdentityManager,
    LocalKiroCommandRunner,
    OrganizationLogin,
)
from kirocrew_agentcore_adapter.loopback import LoopbackKiroCrewBackend
from kirocrew_agentcore_adapter.transport import (
    AdapterConfig,
    AdapterRequestError,
    AgentCoreAdapter,
    BindingClaims,
    KmsBindingVerifier,
    LeaseAuthorizationError,
    RuntimeReadiness,
    SessionInitializationError,
    TransientBackendError,
)
from kirocrew_agentcore_persistence.checkpoint import (
    CheckpointEngine,
    CheckpointReceipt,
    SystemFlusher,
)
from kirocrew_agentcore_persistence.durability import (
    BrokeredCheckpointStore,
    BrokerRefusalError,
)
from kirocrew_agentcore_persistence.journal import DirtyJournal
from kirocrew_agentcore_persistence.manifest import ManifestBuilder, workspace_fingerprint
from kirocrew_agentcore_persistence.remote import (
    LambdaBrokerClient,
    LambdaPersistenceBroker,
    invoke_broker,
)
from kirocrew_agentcore_persistence.restore import (
    RestoreEngine,
    RestoreError,
    RestoreProgress,
    RestoreReport,
)

from kirocrew_agentcore_runtime import snapshot
from kirocrew_agentcore_runtime.cloudwatch_logs import CloudWatchLogHandler
from kirocrew_agentcore_runtime.forkserver import ForkServer
from kirocrew_agentcore_runtime.image_runtime import ImageMetadata
from kirocrew_agentcore_runtime.loop_health import LoopStallWatchdog, offload_stream_handlers
from kirocrew_agentcore_runtime.supervisor import (
    GatewayError,
    GatewayExitedError,
    KiroCrewSupervisor,
    ProcessFactory,
    RuntimeMetadata,
    WorkspaceLayout,
    start_gateway_process,
    tool_token_file,
)
from kirocrew_agentcore_runtime.team_context import (
    refresh_seconds as team_context_refresh_seconds,
)
from kirocrew_agentcore_runtime.warmup import WarmupHook, install_warmup_route

_LOGGER = logging.getLogger(__name__)
# When this container process started; restore timing is measured from here.
_PROCESS_STARTED = time.monotonic()
# Same shape the broker accepts for nextDueJob; anything else is published empty.
_CRON_JOB_ID = re.compile(r"^[A-Za-z0-9_.:-]{0,128}$")


class AwsKmsSignatureVerifier:
    def __init__(self, client: Any, key_arn: str) -> None:
        if not key_arn:
            raise ValueError("BINDING_KEY_ARN is required.")
        self._client = client
        self._key_arn = key_arn

    def verify(self, message: bytes, signature: bytes) -> None:
        response = self._client.verify(
            KeyId=self._key_arn,
            Message=message,
            MessageType="RAW",
            Signature=signature,
            SigningAlgorithm="RSASSA_PSS_SHA_256",
        )
        if response.get("SignatureValid") is not True:
            raise InvalidSignature


class BrokeredLeaseAuthorizer:
    """Per-invocation lease check delegated to the persistence broker.

    The microVM holds no DynamoDB access of its own: everything running in it,
    including the user's shell, shares the execution role, so the sandbox table
    is reachable only through the broker Lambda, which verifies the caller's
    binding token before it looks at the record. Positive answers are cached
    briefly for the one session this process serves so a chatty page does not
    pay one Lambda round trip per request; refusals are never cached. Only a
    refusal is a lease failure; any other broker failure propagates unchanged,
    exactly as a table error did when the check ran in the microVM.
    """

    def __init__(
        self,
        lambda_client: Any,
        function_arn: str,
        *,
        cache_seconds: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not function_arn or cache_seconds < 0:
            raise ValueError("PERSISTENCE_BROKER_ARN is required.")
        self._client = lambda_client
        self._function_arn = function_arn
        self._ttl = cache_seconds
        self._clock = clock
        self._cached: tuple[tuple[str, str, str], float] | None = None

    def authorize(
        self,
        cognito_subject: str,
        sandbox_id: str,
        runtime_session_id: str,
        binding_token: str,
    ) -> None:
        del cognito_subject  # The signed binding already binds the Cognito subject hash.
        key = (sandbox_id, runtime_session_id, binding_token)
        now = self._clock()
        if self._cached is not None and self._cached[0] == key and self._cached[1] > now:
            return
        try:
            invoke_broker(
                self._client,
                self._function_arn,
                "lease",
                token=binding_token,
                sandbox_id=sandbox_id,
                runtime_session_id=runtime_session_id,
            )
        except BrokerRefusalError as error:
            raise LeaseAuthorizationError("Sandbox lease is unavailable.") from error
        self._cached = (key, now + self._ttl)


class StagedStateFlusher:
    """Writes staged gateway state into the captured workspace, then flushes to disk.

    ``CheckpointEngine`` calls this after quiescing the gateway and before building the
    manifest, which is exactly the window where the staged SQLite working set can be copied
    back consistently. Encrypted checkpoints therefore stay the authoritative record even
    though the live databases run on a lock-capable local filesystem.
    """

    def __init__(
        self,
        supervisor: KiroCrewSupervisor,
        *,
        inner: SystemFlusher | None = None,
    ) -> None:
        self._supervisor = supervisor
        self._inner = inner or SystemFlusher()

    def flush(self, workspace: Path) -> None:
        self._supervisor.synchronize_state()
        self._inner.flush(workspace)


@dataclass(frozen=True, slots=True)
class SandboxPersistenceMetadata:
    runtime_session_id: str
    state: str
    last_checkpoint_generation: int | None


class InitOwnershipError(Exception):
    """Another live container owns this sandbox initialization."""


class SandboxRecordConflictError(Exception):
    """The broker's server-side condition rejected this sandbox-record update."""


class BrokeredSandboxStateStore:
    """Sandbox lifecycle-record operations executed by the persistence broker.

    Each method maps to one server-defined broker operation; the runtime never
    sends table expressions, only the few values the broker validates. The
    browser's binding token authorizes the first calls of an initialization;
    once this container wins ``acquireInit`` the broker issues a runtime-session
    token bound to the same sandbox and session, and every later lifecycle or
    persistence call uses that instead, so heartbeats and checkpoints outlive
    the browser's 30-minute binding token.
    """

    def __init__(self, lambda_client: Any, function_arn: str) -> None:
        if not function_arn:
            raise ValueError("PERSISTENCE_BROKER_ARN is required.")
        self._client = lambda_client
        self._function_arn = function_arn
        self.binding_token: str | None = None
        self.session_token: str | None = None

    def _call(
        self, operation: str, sandbox_id: str, runtime_session_id: str, **values: object
    ) -> dict[str, object]:
        token = self.session_token or self.binding_token
        if token is None:
            raise SessionInitializationError("Sandbox binding is unavailable.")
        return invoke_broker(
            self._client,
            self._function_arn,
            operation,
            token=token,
            sandbox_id=sandbox_id,
            runtime_session_id=runtime_session_id,
            **values,
        )

    def _apply(
        self, operation: str, sandbox_id: str, runtime_session_id: str, **values: object
    ) -> dict[str, object]:
        result = self._call(operation, sandbox_id, runtime_session_id, **values)
        if result.get("applied") is not True:
            # The broker names the clause that rejected the write when it can;
            # a flattened message sends whoever debugs this after the wrong
            # cause (a live competing owner rather than, say, a state the
            # record cannot be claimed from).
            reason = result.get("reason")
            raise SandboxRecordConflictError(
                reason if isinstance(reason, str) and reason else operation
            )
        return result

    def read(self, sandbox_id: str, runtime_session_id: str) -> SandboxPersistenceMetadata:
        value = self._call("readRecord", sandbox_id, runtime_session_id)
        stored_session = value.get("runtimeSessionId")
        state = value.get("state")
        generation = value.get("lastCheckpointGeneration")
        if not isinstance(stored_session, str) or not stored_session:
            raise SessionInitializationError("Sandbox persistence metadata is unavailable.")
        if not isinstance(state, str) or not state:
            raise SessionInitializationError("Sandbox persistence metadata is unavailable.")
        if generation is not None and (type(generation) is not int or generation <= 0):
            raise SessionInitializationError("Sandbox checkpoint generation is invalid.")
        return SandboxPersistenceMetadata(stored_session, state, generation)

    def acquire_init(self, sandbox_id: str, runtime_session_id: str, init_owner: str) -> str:
        """Claim exclusive initialization ownership and adopt the session token.

        Cold-start initialization is a long transaction (restore plus gateway
        startup). The claim is a heartbeat-extended lease so a replacement
        container can take over only once the previous owner is provably
        dead, and nothing else may reset the record underneath a live owner.
        The broker also lets a replacement claim a record left READY by a
        container that is gone, which is what keeps an idle-reclaimed sandbox
        from self-locking; it reports why a claim was refused, so the reason
        is carried through instead of flattened.
        """
        try:
            result = self._apply(
                "acquireInit", sandbox_id, runtime_session_id, initOwner=init_owner
            )
        except SandboxRecordConflictError as error:
            raise InitOwnershipError(str(error)) from error
        token = result.get("runtimeSessionToken")
        if not isinstance(token, str) or not token:
            raise SessionInitializationError("Runtime session token is unavailable.")
        self.session_token = token
        return token

    def heartbeat_init(
        self,
        sandbox_id: str,
        runtime_session_id: str,
        init_owner: str,
        progress: Mapping[str, int] | None = None,
    ) -> None:
        values: dict[str, object] = {"initOwner": init_owner}
        if progress is not None:
            values["restoreProgress"] = dict(progress)
        self._apply("heartbeatInit", sandbox_id, runtime_session_id, **values)

    def heartbeat_lease(
        self,
        sandbox_id: str,
        runtime_session_id: str,
        init_owner: str | None = None,
        served_at: int | None = None,
    ) -> None:
        """Extend the start lease for as long as this session is alive.

        A live lease is the signal that lets the control plane renew
        binding tokens WITHOUT rotating the runtime session id: rotation
        under a healthy session kills every open browser connection. The
        lease owner is this session's own id, so the condition fails - and
        the heartbeat stops mattering - the moment a newer start takes over.
        The instance id narrows that to THIS microVM, because the platform
        can run two under one session; ``served_at`` (epoch seconds of the
        last invocation this process handled) is what lets a reachable
        container take over from one the platform no longer routes to.
        """
        values: dict[str, object] = {}
        if init_owner is not None:
            values["initOwner"] = init_owner
        if served_at is not None:
            values["servedAt"] = served_at
        self._apply("heartbeatLease", sandbox_id, runtime_session_id, **values)

    def heal_ready(self, sandbox_id: str, runtime_session_id: str) -> None:
        """Flip a reconnect-induced STARTING back to READY.

        The control plane marks the record STARTING whenever the lease is
        (re)acquired, but a warm runtime session short-circuits
        initialization and nothing else would ever publish READY again -
        leaving the browser stuck on the starting view forever.
        """
        self._apply("healReady", sandbox_id, runtime_session_id)

    def mark_ready(
        self,
        sandbox_id: str,
        runtime_session_id: str,
        report: RestoreReport,
        init_owner: str,
    ) -> None:
        self._apply(
            "markReady",
            sandbox_id,
            runtime_session_id,
            initOwner=init_owner,
            restoreOutcome=report.outcome,
        )

    def mark_error(
        self,
        sandbox_id: str,
        runtime_session_id: str,
        failure_type: str = "UNKNOWN",
        failure_detail: str = "UNKNOWN",
        upstream_exception: str = "UNKNOWN",
        init_owner: str | None = None,
    ) -> None:
        values: dict[str, object] = {
            "failureDetail": failure_detail,
            "failureType": failure_type,
            "upstreamException": upstream_exception,
        }
        if init_owner is not None:
            values["initOwner"] = init_owner
        self._apply("markError", sandbox_id, runtime_session_id, **values)

    def tool_token(self, sandbox_id: str, runtime_session_id: str) -> tuple[str, int]:
        """A bearer token for the tool Gateway, naming this sandbox's owner."""
        value = self._call("toolToken", sandbox_id, runtime_session_id)
        token = value.get("accessToken")
        expires_in = value.get("expiresIn")
        if not isinstance(token, str) or not token or type(expires_in) is not int:
            raise SessionInitializationError("Tool token response is invalid.")
        return token, expires_in


def write_tool_token(path: Path, token: str) -> None:
    """Replace the token file atomically, readable only by this user."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{os.getpid()}")
    descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(token)
    staged.replace(path)


#: Refresh this long before expiry; Cognito's tool tokens live 15 minutes.
_TOOL_TOKEN_MARGIN_SECONDS: Final = 300
_TOOL_TOKEN_RETRY_SECONDS: Final = 60
_TOOL_TOKEN_REFUSED_RETRY_SECONDS: Final = 600


def _organization_login(payload: Mapping[str, object]) -> OrganizationLogin | None:
    method = payload.get("method", "builder-id")
    if method in {"builder-id", None}:
        return None
    if method != "sso":
        raise AdapterRequestError(
            400,
            "INVALID_MESSAGE",
            "KIRO_AUTH",
            "The Kiro login method must be builder-id or sso.",
        )
    start_url = payload.get("startUrl")
    region = payload.get("region")
    if not isinstance(start_url, str) or not isinstance(region, str):
        raise AdapterRequestError(
            400,
            "INVALID_MESSAGE",
            "KIRO_AUTH",
            "SSO login requires startUrl and region.",
        )
    try:
        return OrganizationLogin(start_url, region)
    except ValueError as error:
        raise AdapterRequestError(
            400,
            "INVALID_MESSAGE",
            "KIRO_AUTH",
            str(error),
        ) from error


class GatewayController(Protocol):
    """The slice of the supervisor the backend needs to keep the gateway alive."""

    @property
    def ready(self) -> bool: ...

    def start(self, *, timeout_seconds: float = 60.0) -> object: ...


class ProductionRuntimeBackend:
    def __init__(
        self,
        loopback: LoopbackKiroCrewBackend,
        readiness: RuntimeReadiness,
        identity: KiroIdentityManager | None = None,
        *,
        gateway: GatewayController | None = None,
        gateway_start_timeout_seconds: float = 60.0,
        gateway_restart_backoff_seconds: float = 30.0,
        busy_probe_ttl_seconds: float = 10.0,
        busy_max_seconds: float = 14400.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if gateway_start_timeout_seconds <= 0 or gateway_restart_backoff_seconds < 0:
            raise ValueError("Gateway restart timing must be positive.")
        self._loopback = loopback
        self._readiness = readiness
        self._identity = identity
        # Gateway liveness: the upstream process can die between invocations
        # (its loop-stall watchdog hard-exits after a long freeze). Without a
        # restart path every call would fail while /ping and the lease keep
        # reporting a healthy, READY sandbox.
        self._gateway = gateway
        self._gateway_start_timeout = gateway_start_timeout_seconds
        self._gateway_restart_backoff = gateway_restart_backoff_seconds
        self._gateway_lock = asyncio.Lock()
        self._gateway_retry_at: float | None = None
        self._gateway_restarts = 0
        self._gateway_task: asyncio.Task[bool] | None = None
        # Set once this process has lost the sandbox and is exiting; the
        # gateway it just stopped must stay stopped.
        self._retiring = False
        self._checkpoint_engine: CheckpointEngine | None = None
        self._store: BrokeredCheckpointStore | None = None
        self._broker_client: LambdaBrokerClient | None = None
        self._checkpoint_lock = asyncio.Lock()
        # Only a FINAL checkpoint holds the sandbox busy. A periodic one runs
        # every few minutes on any workspace KiroCrew itself keeps touching, so
        # treating it as busy reset the platform idle clock forever and an
        # unused sandbox ran until MaxLifetime (8 h) instead of ~15 minutes.
        self._final_checkpoints_in_flight = 0
        self._durability_tasks: set[asyncio.Task[bool]] = set()
        # Background-activity keepalive: /ping reports HealthyBusy while
        # unattended work (task runner, subagents, workflows) is running,
        # which is what keeps AgentCore from idle-reclaiming a working
        # sandbox whose browser has disconnected.
        self._busy_probe_ttl = busy_probe_ttl_seconds
        self._busy_max = busy_max_seconds
        self._monotonic = monotonic
        self._busy_cache: tuple[float, bool] | None = None
        self._busy_since: float | None = None
        self._was_busy = False
        self._fuse_logged = False

    def configure(
        self,
        checkpoint_engine: CheckpointEngine,
        store: BrokeredCheckpointStore,
        broker_client: LambdaBrokerClient,
    ) -> None:
        if self._checkpoint_engine is not None:
            raise SessionInitializationError("Runtime checkpoint backend is already configured.")
        self._checkpoint_engine = checkpoint_engine
        self._store = store
        self._broker_client = broker_client

    async def execute(
        self,
        operation: str,
        request_id: str,
        payload: Mapping[str, object],
    ) -> AsyncIterator[tuple[str, Mapping[str, object]]]:
        if operation in {"kiro.login.start", "kiro.status", "kiro.logout"}:
            if self._identity is None:
                raise AdapterRequestError(
                    501,
                    "FEATURE_UNAVAILABLE_IN_AGENTCORE",
                    "KIRO_AUTH",
                    "Interactive Kiro authentication is not configured.",
                )
            del request_id
            if operation == "kiro.status":
                status = await asyncio.to_thread(self._identity.status)
                yield "kiro.auth_status", status.payload()
                return
            if operation == "kiro.logout":
                status = await self._identity.logout()
                # The sign-out mutated the credential store; persist it so a
                # restored sandbox does not resurrect the abandoned sign-in.
                self._schedule_durability_checkpoint("kiro.logout")
                yield "kiro.auth_status", status.payload()
                return
            organization = _organization_login(payload)
            status = await asyncio.to_thread(self._identity.status)
            if status.state is KiroAuthState.AUTHENTICATED:
                yield "kiro.authenticated", status.payload()
                return
            # A new explicit login supersedes any stalled or abandoned flow.
            await self._identity.cancel_device_flow()
            authenticated = False
            async for event in self._identity.device_flow_events(organization):
                if event[0] == "kiro.authenticated":
                    authenticated = True
                yield event
            if authenticated:
                # Persist the fresh sign-in immediately: without this, a
                # sandbox reclaimed before the next Stop safely would restore
                # to a generation that predates the login.
                self._schedule_durability_checkpoint("kiro.login")
            return
        if operation != "sandbox.prepare_stop":
            if not await self.ensure_gateway():
                raise TransientBackendError("The upstream KiroCrew gateway is restarting.")
            try:
                async for event in self._loopback.execute(operation, request_id, payload):
                    yield event
            except GatewayError as error:
                # The gateway died under this request. Typed and retryable:
                # the next attempt goes through ensure_gateway's restart.
                raise TransientBackendError(
                    "The upstream KiroCrew gateway is not running."
                ) from error
            return
        del request_id, payload
        try:
            receipt, checkpoint_receipt = await self._commit_checkpoint(final=True)
        except Exception as error:
            # The only record of why Stop safely failed: the browser gets a
            # generic CHECKPOINT_FAILED.
            _LOGGER.error("Final checkpoint for Stop safely failed.", exc_info=True)
            # Only an authoritative loss of durability turns the sandbox
            # read-only: a broker refusal (another holder owns the sandbox)
            # or an engine that breached its recovery-point objective. A
            # transient failure -- one broker call timing out -- used to land
            # here too, and read-only is never cleared: every later request
            # was answered 503 and periodic checkpoints stopped, so the user
            # could neither work nor retry Stop until idle reclaim. The last
            # committed generation is intact and the engine left nothing
            # half-applied, so the sandbox keeps serving and Stop can retry.
            engine = self._checkpoint_engine
            if _caused_by_refusal(error) or bool(getattr(engine, "read_only", False)):
                self._readiness.read_only = True
            raise AdapterRequestError(
                503,
                "CHECKPOINT_FAILED",
                "PERSISTENCE",
                "The final checkpoint could not be committed.",
                retryable=True,
            ) from error
        yield (
            "checkpoint.committed",
            {
                "checkpointReceipt": checkpoint_receipt,
                "generation": receipt.generation,
                "manifestDigest": receipt.manifest_digest,
            },
        )
        yield "request.completed", {"checkpointCommitted": True}

    async def _commit_checkpoint(self, *, final: bool) -> tuple[CheckpointReceipt, str]:
        if not final:
            return await self._commit_checkpoint_locked(final=False)
        # Counted before taking the lock so the wait behind a periodic
        # checkpoint is also held busy.
        self._final_checkpoints_in_flight += 1
        try:
            return await self._commit_checkpoint_locked(final=True)
        finally:
            self._final_checkpoints_in_flight -= 1

    async def _commit_checkpoint_locked(self, *, final: bool) -> tuple[CheckpointReceipt, str]:
        async with self._checkpoint_lock:
            engine, store, broker_client = self._checkpoint_context()
            await self._publish_next_due(broker_client)
            # Broker round trips: never on the event loop, which must keep
            # answering /ping and the browser while a checkpoint runs.
            generation = await asyncio.to_thread(store.next_generation)
            receipt = await asyncio.to_thread(engine.checkpoint, generation, final=final)
            checkpoint_receipt = await asyncio.to_thread(
                broker_client.checkpoint_receipt,
                receipt.generation,
                receipt.manifest_digest,
                final=final,
            )
            return receipt, checkpoint_receipt

    async def _publish_next_due(self, broker_client: Any) -> None:
        """Tell the receipt when this sandbox next needs to be awake.

        The earliest of: every enabled cron job's ``next_run_ts``, and every
        active auto-nudge loop's ``next_due_ts`` (an app crew such as Issue
        Radar works in cycles driven by such a loop, so the gap between two
        cycles is a wake the scheduler has to plan for too). 0 means nothing is
        scheduled, which tells the scheduler outside not to wake at all.

        A failed read leaves the previous value alone rather than publishing
        "nothing scheduled": wrongly silencing a job is worse than one wake that
        finds nothing to do.
        """
        candidates: list[tuple[float, str]] = []
        # A due time already in the past is not a wake to plan: the scheduler
        # either runs it now, while this container is up, or it is a stale
        # value a job never advanced. Publishing it made the earliest
        # candidate a moment that had already gone, so the waker saw "already
        # handled" and slept through the real job that came after it.
        now = time.time()
        try:
            crons = await asyncio.wait_for(self._loopback.fetch_json("/api/crons"), 5)
            loops = await asyncio.wait_for(self._loopback.fetch_json("/api/autonudge"), 5)
        except Exception:
            _LOGGER.warning("Could not read the schedule; keeping the published wake time.")
            return
        jobs = crons.get("jobs") if isinstance(crons, Mapping) else None
        for job in jobs if isinstance(jobs, list) else []:
            if not isinstance(job, Mapping) or not job.get("enabled"):
                continue
            due = job.get("next_run_ts")
            if isinstance(due, int | float) and due > now:
                job_id = job.get("id")
                candidates.append((float(due), job_id if isinstance(job_id, str) else ""))
        armed = loops.get("loops") if isinstance(loops, Mapping) else None
        for loop in armed if isinstance(armed, list) else []:
            if not isinstance(loop, Mapping) or not loop.get("active"):
                continue
            due = loop.get("next_due_ts")
            if isinstance(due, int | float) and due > now:
                candidates.append((float(due), ""))
        if candidates:
            due_at, job_id = min(candidates)
            broker_client.next_due_at = int(due_at)
            broker_client.next_due_job = job_id if _CRON_JOB_ID.fullmatch(job_id) else ""
        else:
            broker_client.next_due_at = 0
            broker_client.next_due_job = ""

    def _schedule_durability_checkpoint(self, reason: str) -> None:
        if self._checkpoint_engine is None:
            # Not configured (initialization still in flight); the state
            # remains journaled for the next committed generation.
            return
        task = asyncio.get_running_loop().create_task(self._durability_checkpoint(reason))
        self._durability_tasks.add(task)
        task.add_done_callback(self._durability_tasks.discard)

    async def _durability_checkpoint(self, reason: str) -> bool:
        try:
            receipt, _ = await self._commit_checkpoint(final=False)
        except Exception:
            # Best effort: the session keeps working and the sign-in stays
            # usable; the next checkpoint attempt captures the same state.
            _LOGGER.warning("Durability checkpoint after %s failed.", reason, exc_info=True)
            return False
        _LOGGER.info(
            "Durability checkpoint after %s committed generation %d.",
            reason,
            receipt.generation,
        )
        return True

    @property
    def gateway_restarts(self) -> int:
        """How many times this process has restarted the upstream gateway."""
        return self._gateway_restarts

    def retire(self) -> None:
        """Never restart the gateway again: this process is exiting.

        Without this the /ping probe saw the gateway it had just stopped as
        dead and started it again, so a container that had lost its lease
        kept a live KiroCrew running and attempted (refused) checkpoints
        every few minutes until the platform reclaimed it.
        """
        self._retiring = True

    async def ensure_gateway(self) -> bool:
        """Restart a dead upstream gateway; ``True`` when it is serving.

        Concurrent callers wait for the one restart in flight instead of
        racing it. A failed restart is not retried before the backoff
        elapses, and it flips ``loopback_ready`` off so the transport
        answers a typed 503 instead of tunnelling into a corpse.
        """
        if self._retiring:
            return False
        gateway = self._gateway
        if gateway is None or self._checkpoint_engine is None or _gateway_ready(gateway):
            # Until the session is initialized the initializer owns the gateway:
            # starting it early would run it on top of the restore (its socket
            # and databases then break the restore's backup step).
            return True
        async with self._gateway_lock:
            if _gateway_ready(gateway):
                return True
            now = self._monotonic()
            if self._gateway_retry_at is not None and now < self._gateway_retry_at:
                return False
            self._gateway_restarts += 1
            _LOGGER.warning(
                "Upstream KiroCrew gateway is not running; restarting it (attempt %d).",
                self._gateway_restarts,
            )
            try:
                await asyncio.to_thread(gateway.start, timeout_seconds=self._gateway_start_timeout)
            except Exception:
                self._gateway_retry_at = now + self._gateway_restart_backoff
                self._readiness.loopback_ready = False
                _LOGGER.error("Upstream KiroCrew gateway restart failed.", exc_info=True)
                return False
            self._gateway_retry_at = None
            self._readiness.loopback_ready = True
            _LOGGER.info("Upstream KiroCrew gateway restarted.")
            return True

    def _schedule_gateway_restart(self) -> None:
        """Kick off a restart without blocking the caller (the /ping path)."""
        if self._retiring:
            return
        gateway = self._gateway
        if gateway is None or self._checkpoint_engine is None or _gateway_ready(gateway):
            return
        if self._gateway_task is not None and not self._gateway_task.done():
            return
        self._gateway_task = asyncio.get_running_loop().create_task(self.ensure_gateway())

    async def background_busy(self) -> bool:
        """Report whether unattended work is still running in the sandbox.

        Drives the /ping status: HealthyBusy keeps AgentCore from
        idle-reclaiming a sandbox whose task runner, subagents, or
        workflows are still working after the browser disconnected.
        Probe failures count as idle: a broken gateway must be reclaimable,
        never immortal.
        """
        # A checkpoint in flight is work the platform must not cut off. The
        # platform's idle clock runs from the START of the last invocation, so a
        # terminal checkpoint of a large workspace (sandbox.prepare_stop) that
        # outlasts the machine endpoint's idle timeout was reclaimed mid-upload:
        # the commit never landed, the record was left READY, and everything the
        # wake's jobs produced was lost. Checked before the probe-TTL switch so
        # it holds even when background probing is disabled. Periodic
        # checkpoints do not count: they would keep an idle sandbox alive.
        if self._final_checkpoints_in_flight > 0:
            return True
        if self._busy_probe_ttl <= 0:
            return False
        # The platform polls /ping even when no browser is connected, which
        # makes it the heartbeat that notices a dead gateway first.
        self._schedule_gateway_restart()
        now = self._monotonic()
        if self._busy_cache is not None and now - self._busy_cache[0] < self._busy_probe_ttl:
            busy = self._busy_cache[1]
        else:
            try:
                busy = await asyncio.wait_for(self._probe_background_activity(), 2.5)
            except Exception:
                busy = False
            self._busy_cache = (now, busy)
        if busy:
            if self._busy_since is None:
                self._busy_since = now
            elif self._busy_max > 0 and now - self._busy_since > self._busy_max:
                # Fuse: a task stuck busy forever must not pin the microVM
                # until MaxLifetime. Report idle so the platform reclaims it;
                # the idle-transition checkpoint below preserves the state.
                if not self._fuse_logged:
                    _LOGGER.warning(
                        "Background work busy for over %.0f seconds; reporting idle.",
                        self._busy_max,
                    )
                    self._fuse_logged = True
                busy = False
        else:
            self._busy_since = None
            self._fuse_logged = False
        if self._was_busy and not busy:
            # The sandbox just went quiet. Commit now instead of waiting for
            # the periodic interval: the platform may reclaim the session at
            # any point after this answer.
            self._schedule_durability_checkpoint("background-idle")
        self._was_busy = busy
        return busy

    async def _probe_background_activity(self) -> bool:
        with contextlib.suppress(Exception):
            data = await self._loopback.fetch_json("/api/taskrunner")
            if isinstance(data, Mapping):
                runs = data.get("runs")
                if isinstance(runs, list) and any(
                    isinstance(run, Mapping) and run.get("running") for run in runs
                ):
                    return True
        with contextlib.suppress(Exception):
            status = await self._loopback.fetch_json("/api/status")
            if isinstance(status, Mapping):
                subagents = status.get("subagents")
                if isinstance(subagents, int) and subagents > 0:
                    return True
        with contextlib.suppress(Exception):
            # A chat turn in flight: an app crew's cycle (Issue Radar drives a
            # session from an auto-nudge loop), a cron job's agent turn, or a
            # conversation the user left running. None of these is a task
            # runner, subagent or workflow, so without this the sandbox
            # reported idle mid-turn and was reclaimed with the work half done.
            health = await self._loopback.fetch_json("/api/sessions/health")
            if isinstance(health, Mapping):
                counts = health.get("counts")
                running = counts.get("running") if isinstance(counts, Mapping) else None
                if isinstance(running, int) and running > 0:
                    return True
        with contextlib.suppress(Exception):
            workflows = await self._loopback.fetch_json("/api/workflows/runs")
            if isinstance(workflows, Mapping):
                runs = workflows.get("runs")
                if isinstance(runs, list) and any(
                    isinstance(run, Mapping) and run.get("status") == "running" for run in runs
                ):
                    return True
        return False

    async def run_periodic_checkpoints(
        self,
        interval_seconds: float,
        *,
        fingerprint: Callable[[], str] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Commit a durability checkpoint whenever the workspace changed.

        Losses from a reclaimed session are bounded by *interval_seconds*.
        The optional *fingerprint* callable lets idle intervals skip the
        checkpoint entirely, so a quiet sandbox never pauses its gateway.
        """
        if interval_seconds <= 0:
            raise ValueError("Checkpoint interval must be positive.")
        last_committed: str | None = None
        while True:
            await sleep(interval_seconds)
            if self._checkpoint_engine is None or self._readiness.read_only:
                continue
            current = None
            if fingerprint is not None:
                current = await asyncio.to_thread(fingerprint)
                if current == last_committed:
                    continue
            if await self._durability_checkpoint("periodic-interval"):
                last_committed = current

    async def run_lifetime_checkpoint(
        self,
        max_lifetime_seconds: float,
        margin_seconds: float,
        *,
        elapsed: Callable[[], float],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> bool:
        """Commit one checkpoint shortly before the platform's max lifetime.

        AgentCore ends a microVM at its max lifetime (8 h by default) and
        provisions a new one for the session. The SIGTERM it sends leaves only
        a ~15 s window, too short for a large workspace, so whatever changed
        since the last periodic checkpoint could be lost. This commits a
        checkpoint *margin_seconds* before the deadline, busy or not: the new
        microVM then restores everything up to that moment.
        """
        if max_lifetime_seconds <= 0 or not 0 < margin_seconds < max_lifetime_seconds:
            return False
        await sleep(max(0.0, max_lifetime_seconds - margin_seconds - elapsed()))
        if self._checkpoint_engine is None or self._readiness.read_only or self._retiring:
            return False
        _LOGGER.warning(
            "Max lifetime reached in about %d s; committing a checkpoint so the "
            "next microVM restores this state.",
            max(0, int(max_lifetime_seconds - elapsed())),
        )
        return await self._durability_checkpoint("before-max-lifetime")

    async def checkpoint_on_shutdown(self, *, timeout_seconds: float = 15.0) -> None:
        """Best-effort final checkpoint when the runtime is being reclaimed.

        A graceful SIGTERM is the only notice an idle-reclaimed session gets;
        anything committed here survives the loss of managed session storage.
        """
        if self._checkpoint_engine is None:
            return
        try:
            receipt, _ = await asyncio.wait_for(
                self._commit_checkpoint(final=True), timeout_seconds
            )
        except Exception as error:
            if _caused_by_refusal(error):
                # Stop safely commits its own checkpoint and then revokes the
                # binding; a superseded container has lost it to the new holder.
                # Either way the broker is right to refuse, and the generation
                # already committed is the authoritative one -- not a failure.
                _LOGGER.info(
                    "Shutdown checkpoint skipped: the binding was revoked (sandbox stopped "
                    "or taken over); the last committed generation stands."
                )
                return
            _LOGGER.warning("Final checkpoint on shutdown did not commit.", exc_info=True)
            return
        _LOGGER.info("Shutdown checkpoint committed generation %d.", receipt.generation)

    async def cancel(self, request_id: str) -> bool:
        return await self._loopback.cancel(request_id)

    def _checkpoint_context(
        self,
    ) -> tuple[CheckpointEngine, BrokeredCheckpointStore, LambdaBrokerClient]:
        if self._checkpoint_engine is None or self._store is None or self._broker_client is None:
            raise SessionInitializationError("Runtime checkpoint backend is not initialized.")
        return self._checkpoint_engine, self._store, self._broker_client


class AwsSessionInitializer:
    def __init__(
        self,
        lambda_client: Any,
        broker_function_arn: str,
        state_store: BrokeredSandboxStateStore,
        workspace: Path,
        metadata: RuntimeMetadata,
        supervisor: KiroCrewSupervisor,
        backend: ProductionRuntimeBackend,
        readiness: RuntimeReadiness,
        *,
        startup_timeout_seconds: float = 60.0,
    ) -> None:
        if not broker_function_arn or startup_timeout_seconds <= 0:
            raise ValueError("Persistence broker ARN and positive startup timeout are required.")
        self._lambda_client = lambda_client
        self._broker_function_arn = broker_function_arn
        self._state_store = state_store
        self._workspace = workspace
        self._metadata = metadata
        self._supervisor = supervisor
        self._backend = backend
        self._readiness = readiness
        self._startup_timeout = startup_timeout_seconds
        self._lock = asyncio.Lock()
        self._initialized_session: tuple[str, str, str] | None = None
        self._lease_heartbeat_task: asyncio.Task[None] | None = None
        self._tool_token_task: asyncio.Task[None] | None = None
        self._team_context_task: asyncio.Task[None] | None = None
        # Drawn on first use, which is always inside a request: a value drawn
        # at construction would be captured by a Runtime V2 snapshot and
        # shared by every restored microVM, so two instances would hold the
        # init lease and the broker's holder fencing as the same owner.
        self._init_owner_value: str | None = None
        # The running restore's progress, published on each init heartbeat.
        self._restore_progress = RestoreProgress()
        self._last_served = 0
        self._broker_client: LambdaBrokerClient | None = None

    @property
    def initialized(self) -> bool:
        """Whether this process has bound and restored a session."""
        return self._initialized_session is not None

    @property
    def _init_owner(self) -> str:
        if self._init_owner_value is None:
            self._init_owner_value = str(uuid.uuid4())
        return self._init_owner_value

    async def initialize(
        self,
        cognito_subject: str,
        binding_token: str,
        claims: BindingClaims,
    ) -> None:
        identity = (cognito_subject, claims.sandbox_id, claims.runtime_session_id)
        # Every invocation passes through here; the lease beat reports this so
        # a container the platform routes this session to can tell whether the
        # holder is still serving anyone.
        self._last_served = int(time.time())
        async with self._lock:
            # The browser's binding token authorizes record access until this
            # container wins initialization; afterwards the store prefers the
            # broker-issued runtime-session token it adopted.
            self._state_store.binding_token = binding_token
            if self._initialized_session is not None:
                if self._initialized_session != identity or self._broker_client is None:
                    _LOGGER.warning(
                        "Rejecting invocation bound to %s; this process serves %s.",
                        identity,
                        self._initialized_session,
                    )
                    await self._exit_if_superseded(identity)
                    raise SessionInitializationError(
                        "Runtime process is already bound to another sandbox session."
                    )
                if self._readiness.healthy:
                    # A lease reclaim flipped the record to STARTING; this warm
                    # session is the only party that can publish READY again.
                    with contextlib.suppress(SandboxRecordConflictError):
                        await asyncio.to_thread(
                            self._state_store.heal_ready,
                            claims.sandbox_id,
                            claims.runtime_session_id,
                        )
                return
            # First invocation of this session: on Runtime V2 this process was
            # just restored from the snapshot every session shares.
            snapshot.reseed()
            self._readiness.restore_complete = False
            self._readiness.loopback_ready = False
            self._readiness.read_only = True
            self._readiness.initializing = True
            heartbeat = asyncio.create_task(
                self._init_heartbeat(claims.sandbox_id, claims.runtime_session_id)
            )
            try:
                broker_client, report, store, engine = await asyncio.to_thread(
                    self._initialize_sync,
                    binding_token,
                    claims,
                )
                broker_client.holder_instance = self._init_owner
                self._backend.configure(
                    engine,
                    store,
                    broker_client,
                )
                self._broker_client = broker_client
                self._initialized_session = identity
                self._readiness.restore_complete = True
                self._readiness.loopback_ready = self._supervisor.ready
                self._readiness.read_only = False
                if not self._readiness.healthy or report.outcome == "failed":
                    raise SessionInitializationError("Sandbox did not become ready.")
                # Keep the start lease alive for this session's whole life:
                # a live lease lets the control plane renew binding tokens
                # without rotating the session id (rotation kills every open
                # browser connection), and its expiry 90s after this process
                # dies is the authoritative liveness signal.
                self._lease_heartbeat_task = asyncio.create_task(
                    self._lease_heartbeat(claims.sandbox_id, claims.runtime_session_id)
                )
                if os.environ.get("TOOL_GATEWAY_URL", "").strip():
                    self._tool_token_task = asyncio.create_task(
                        self._tool_token_refresh(claims.sandbox_id, claims.runtime_session_id)
                    )
                if os.environ.get("TEAM_CONTEXT_REPO_URL", "").strip():
                    self._team_context_task = asyncio.create_task(self._team_context_refresh())
            except InitOwnershipError as error:
                # A live owner is initializing elsewhere, or the record is not
                # claimable yet. Walk away without touching the record and
                # pass the specific reason through: a flattened message sends
                # the reader after the wrong cause.
                self._readiness.read_only = True
                raise SessionInitializationError(str(error)) from error
            except Exception as error:
                _LOGGER.error(
                    "Sandbox initialization failed (%s): %s",
                    type(error).__name__,
                    error,
                )
                self._readiness.read_only = True
                try:
                    await asyncio.to_thread(
                        self._state_store.mark_error,
                        claims.sandbox_id,
                        claims.runtime_session_id,
                        type(error).__name__,
                        (
                            error.diagnostic_code
                            if isinstance(error, GatewayExitedError)
                            else "UNKNOWN"
                        ),
                        (
                            error.exception_type
                            if isinstance(error, GatewayExitedError)
                            else "UNKNOWN"
                        ),
                        self._init_owner,
                    )
                except Exception as state_error:
                    error.add_note(
                        f"Sandbox ERROR lifecycle update failed: {type(state_error).__name__}"
                    )
                await asyncio.to_thread(self._supervisor.terminate)
                if isinstance(error, SessionInitializationError):
                    raise
                raise SessionInitializationError(
                    "Authoritative sandbox restore or gateway startup failed."
                ) from error
            finally:
                self._readiness.initializing = False
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat

    async def _exit_if_superseded(self, identity: tuple[str, str, str]) -> None:
        """Exit gracefully when a newer session owns this sandbox.

        AgentCore can route a rotated session's first invocations to the
        still-warm container bound to the previous session, which turns
        every request into a 503 until idle reclaim finally kills the
        container. The sandbox record is the authority: if it names a
        different session id than the one this process serves, this
        process is superseded - commit what it can and exit so the
        platform schedules a fresh container for the live session. If the
        record still names this process's session, the caller is a stale
        page and this process stays put.
        """
        bound = self._initialized_session
        if bound is None or identity[0] != bound[0] or identity[1] != bound[1]:
            # A different owner or sandbox is a binding violation, never a
            # reason to exit: the single-tenant boundary stays closed.
            return
        try:
            metadata = await asyncio.to_thread(self._state_store.read, bound[1], bound[2])
        except Exception:
            _LOGGER.warning("Supersession check failed.", exc_info=True)
            return
        if metadata.runtime_session_id == bound[2]:
            return
        _LOGGER.warning(
            "Session %s superseded by %s; exiting so the platform reschedules.",
            bound[2],
            metadata.runtime_session_id,
        )
        await self._backend.checkpoint_on_shutdown()
        self._backend.retire()
        await asyncio.to_thread(self._supervisor.terminate)
        os.kill(os.getpid(), signal.SIGTERM)

    async def _lease_heartbeat(self, sandbox_id: str, runtime_session_id: str) -> None:
        """Extend the start lease every 30s until the process dies.

        A rejected condition, or a broker that refuses this session's token,
        means a newer start - or another microVM of this same session - owns
        the lease. This process is then fenced: its checkpoints are refused
        and serving would hand out a working copy nobody can save, so it exits
        and the platform routes the session to the holder or a fresh container.
        Any other broker failure is transient and the next beat retries.
        """
        while True:
            await asyncio.sleep(30)
            try:
                await asyncio.to_thread(
                    self._state_store.heartbeat_lease,
                    sandbox_id,
                    runtime_session_id,
                    self._init_owner,
                    self._last_served,
                )
            except asyncio.CancelledError:
                raise
            except (SandboxRecordConflictError, BrokerRefusalError):
                _LOGGER.warning(
                    "Lease superseded by another start or instance; exiting so the "
                    "platform routes this session to the current holder."
                )
                self._backend.retire()
                await asyncio.to_thread(self._supervisor.terminate)
                os.kill(os.getpid(), signal.SIGTERM)
                return
            except Exception:
                _LOGGER.warning("Lease heartbeat failed.", exc_info=True)

    async def _tool_token_refresh(self, sandbox_id: str, runtime_session_id: str) -> None:
        """Keep a current tool-Gateway token in the container-local token file.

        The broker refuses when the owner has no sealed subject yet (they have
        not started the sandbox since multi-owner wake was turned on) or is no
        longer active; that is retried slowly rather than treated as fatal,
        because the rest of the sandbox works without tools.
        """
        path = Path(tool_token_file(os.environ))
        while True:
            try:
                token, expires_in = await asyncio.to_thread(
                    self._state_store.tool_token, sandbox_id, runtime_session_id
                )
                await asyncio.to_thread(write_tool_token, path, token)
                delay = max(_TOOL_TOKEN_RETRY_SECONDS, expires_in - _TOOL_TOKEN_MARGIN_SECONDS)
            except BrokerRefusalError:
                _LOGGER.warning("Tool token refused for this sandbox's owner; retrying later.")
                delay = _TOOL_TOKEN_REFUSED_RETRY_SECONDS
            except Exception:
                _LOGGER.warning("Tool token refresh failed.", exc_info=True)
                delay = _TOOL_TOKEN_RETRY_SECONDS
            await asyncio.sleep(delay)

    async def _team_context_refresh(self) -> None:
        """Re-sync the team steering repository on a slow timer.

        The gateway synced once before it started; this keeps a long-lived
        sandbox current. Steering is read per session, so a change merged in
        the team repository reaches the next new session after a refresh.
        """
        interval = team_context_refresh_seconds(os.environ)
        while True:
            await asyncio.sleep(interval)
            await asyncio.to_thread(self._supervisor.sync_team_context)

    async def _init_heartbeat(self, sandbox_id: str, runtime_session_id: str) -> None:
        """Extend the initialization lease while restore and startup run.

        Every 10 s, not 20: each beat also carries the restore's progress, and
        the page shows it, so a slower beat would make the bar visibly lag.
        """
        while True:
            await asyncio.sleep(10)
            try:
                await asyncio.to_thread(
                    self._state_store.heartbeat_init,
                    sandbox_id,
                    runtime_session_id,
                    self._init_owner,
                    self._restore_progress.snapshot(),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                # Losing one beat is survivable; the lease lasts 90 seconds.
                _LOGGER.warning("Initialization heartbeat failed.", exc_info=True)

    def _evict_legacy_model_cache(self) -> None:
        """Delete the in-workspace embedding-model copy older checkpoints carry.

        The model ships in the image now (KIROCREW_EMBED_MODEL_PATH), so a
        restored ~/.kiro/crew/models directory is ~640MB of dead weight
        inside the 1GB session-storage quota - enough to break kiro-cli
        sign-in with ENOSPC. New checkpoints already exclude the directory;
        this reclaims the space for sandboxes restored from older ones.
        """
        legacy = self._workspace / "home" / ".kiro" / "crew" / "models"
        if not legacy.is_dir() or legacy.is_symlink():
            return
        shutil.rmtree(legacy, ignore_errors=True)
        _LOGGER.info("Evicted the legacy in-workspace embedding model cache.")

    def _initialize_sync(
        self,
        binding_token: str,
        claims: BindingClaims,
    ) -> tuple[
        LambdaBrokerClient,
        RestoreReport,
        BrokeredCheckpointStore,
        CheckpointEngine,
    ]:
        del binding_token  # Record access already runs on the store's current token.
        metadata = self._state_store.read(claims.sandbox_id, claims.runtime_session_id)
        if metadata.runtime_session_id != claims.runtime_session_id:
            raise SessionInitializationError("Sandbox runtime session changed.")
        session_token = self._state_store.acquire_init(
            claims.sandbox_id, claims.runtime_session_id, self._init_owner
        )
        # Persistence runs on the broker-issued runtime-session token so
        # background checkpoints keep committing after the browser's
        # binding token expires or the page goes away.
        client = LambdaBrokerClient(
            self._lambda_client,
            self._broker_function_arn,
            claims.sandbox_id,
            claims.runtime_session_id,
            session_token,
        )
        broker = LambdaPersistenceBroker(client, claims.sandbox_id)
        store = BrokeredCheckpointStore(broker, claims.sandbox_id, index_chunks=True)
        cipher = broker.cipher(claims.sandbox_id)
        committed = store.committed_generations(latest=1)
        expected = metadata.last_checkpoint_generation
        # The durable store may be AHEAD of the recorded pointer: a background
        # checkpoint can commit its generation to S3 and die before the
        # receipt lands in DynamoDB. Restoring the newer committed generation
        # is safe; only a store BEHIND the pointer indicates data loss.
        if expected is not None and (not committed or committed[-1].generation < expected):
            raise RestoreError("PERSISTENCE_RESTORE_FAILED")
        self._restore_progress = RestoreProgress()
        report = RestoreEngine(
            self._workspace,
            claims.sandbox_id,
            self._metadata.kirocrew_version,
            store,
            cipher,
            progress=self._restore_progress,
        ).restore(existing_sandbox=expected is not None)
        _LOGGER.info(
            "Restore outcome=%s generation=%s fallback=%s attempts=%s reasons=%s",
            report.outcome,
            report.generation,
            report.fallback_used,
            list(report.attempted_generations),
            list(report.reasons),
        )
        # Receipts from here on must descend from what was just restored, so
        # the broker refuses a commit if another container moved the chain.
        # A fallback restore inspected newer generations and rejected them as
        # unrestorable; it supersedes those on purpose, so it descends from the
        # newest one it saw. Basing it on the older generation it restored
        # instead would make every later receipt look like a fork and refuse
        # them all -- the sandbox could then never checkpoint or stop safely.
        client.base_generation = max([report.generation or 0, *report.attempted_generations])
        self._evict_legacy_model_cache()
        self._supervisor.start(timeout_seconds=self._startup_timeout)
        if not self._supervisor.ready:
            raise SessionInitializationError("Loopback gateway did not become ready.")
        # Container start to gateway ready: the cold-start cost a scheduled wake
        # has to absorb before a job can fire. Measured here and published on
        # every receipt, so the waker can wake a big workspace earlier than an
        # empty one without anybody configuring it per user.
        client.restore_seconds = max(0, int(time.monotonic() - _PROCESS_STARTED))
        checkpoint_engine = CheckpointEngine(
            self._workspace,
            claims.sandbox_id,
            DirtyJournal(self._workspace),
            ManifestBuilder(self._workspace),
            cipher,
            store,
            self._supervisor,
            StagedStateFlusher(self._supervisor),
            runtime_version=self._metadata.kirocrew_version,
        )
        self._state_store.mark_ready(
            claims.sandbox_id,
            claims.runtime_session_id,
            report,
            self._init_owner,
        )
        return client, report, store, checkpoint_engine


def _caused_by_refusal(error: BaseException) -> bool:
    """Whether a broker refusal is anywhere in the exception's cause chain."""
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, BrokerRefusalError):
            return True
        current = current.__cause__ or current.__context__
    return False


def _gateway_ready(gateway: GatewayController) -> bool:
    """Read the live readiness flag (a property that changes under our feet)."""
    return gateway.ready


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name, "")
    if not value:
        raise ValueError(f"{name} is required.")
    return value


def accepts_scheduler_tokens(environment: Mapping[str, str]) -> bool:
    """Whether this runtime is the machine front door that may accept scheduler tokens.

    Both runtimes run the same image, so only configuration can tell them apart:
    terraform sets INBOUND_AUTH=iam on the machine runtime alone. A browser-facing
    runtime that accepted scheduler tokens would let a caller there skip the Cognito
    subject cross-check, so anything other than an explicit "iam" keeps it off.
    """
    return environment.get("INBOUND_AUTH", "").strip().lower() == "iam"


async def build_runtime_application(
    environment: Mapping[str, str] = os.environ,
) -> web.Application:
    image = ImageMetadata.from_environment(environment)
    metadata = RuntimeMetadata(
        image.kirocrew_version,
        image.kirocrew_artifact_sha256,
        image.protocol_version,
    )
    workspace = Path(environment.get("WORKSPACE_ROOT", "/mnt/workspace"))
    # Imports the gateway's modules now, while the workspace restores, so the
    # gateway itself starts as a fork in ~2 s instead of ~10 s. On V2 the server
    # is running when the snapshot is taken (see warmup.py).
    fork_server = ForkServer(environment, fallback=start_gateway_process)
    fork_server.launch()
    supervisor = KiroCrewSupervisor(
        WorkspaceLayout(workspace),
        metadata,
        process_factory=cast(ProcessFactory, fork_server.start_gateway),
    )

    region = _required(environment, "AWS_REGION")
    session = boto3.Session(region_name=region)
    kms = session.client("kms")
    # Restore asks the broker for a presigned URL per chunk from 16 threads at
    # once; botocore's default pool of 10 connections made the rest wait and
    # discard connections ("Connection pool is full") on every cold start.
    lambda_client = session.client("lambda", config=BotocoreConfig(max_pool_connections=32))
    binding_verifier = KmsBindingVerifier(
        AwsKmsSignatureVerifier(kms, _required(environment, "BINDING_KEY_ARN")),
        _required(environment, "BINDING_AUDIENCE"),
        _required(environment, "COGNITO_ISSUER"),
        accepts_scheduler=accepts_scheduler_tokens(environment),
    )
    # The microVM never touches the sandbox table: every record operation goes
    # through the persistence broker, which verifies the caller's token first.
    broker_function_arn = _required(environment, "PERSISTENCE_BROKER_ARN")
    lease_authorizer = BrokeredLeaseAuthorizer(lambda_client, broker_function_arn)
    state_store = BrokeredSandboxStateStore(lambda_client, broker_function_arn)
    loopback_session = ClientSession()
    loopback = LoopbackKiroCrewBackend(loopback_session, supervisor)
    readiness = RuntimeReadiness()
    layout = WorkspaceLayout(workspace)
    identity_manager = KiroIdentityManager(
        KiroIdentityConfig(
            mode="device_flow",
            home=layout.home,
            api_key_home=layout.home / ".kiro-api-key-home",
        ),
        LocalKiroCommandRunner(),
    )
    # KiroCrew boot is measured from after the restore. On a restored
    # workspace of ~20,000 project files the gateway was serving but too busy
    # to answer the token CLI within 60 s, so every start failed and the
    # sandbox could not be opened at all. 180 s leaves room for that boot; the
    # environment variable still overrides it.
    startup_timeout = float(environment.get("KIROCREW_START_TIMEOUT", "180"))
    backend = ProductionRuntimeBackend(
        loopback,
        readiness,
        identity=identity_manager,
        gateway=supervisor,
        gateway_start_timeout_seconds=startup_timeout,
        # 0 disables the probe; the fuse bounds a stuck-busy task so it cannot
        # pin the microVM until MaxLifetime.
        busy_probe_ttl_seconds=float(environment.get("KIROCREW_BUSY_PROBE_TTL_SECONDS", "10")),
        busy_max_seconds=float(environment.get("KIROCREW_BUSY_MAX_SECONDS", "14400")),
    )
    initializer = AwsSessionInitializer(
        lambda_client,
        broker_function_arn,
        state_store,
        workspace,
        metadata,
        supervisor,
        backend,
        readiness,
        startup_timeout_seconds=startup_timeout,
    )
    adapter = AgentCoreAdapter(
        AdapterConfig(
            _required(environment, "BINDING_AUDIENCE"),
            _required(environment, "COGNITO_ISSUER"),
        ),
        binding_verifier,
        lease_authorizer,
        backend,
        readiness,
        session_initializer=initializer,
    )

    async def cleanup(_application: web.Application) -> None:
        await loopback_session.close()
        # Up to a 10 s grace period: never on the event loop.
        await asyncio.to_thread(supervisor.terminate)

    # Interval-bounded durability (0 disables): a session reclaimed without a
    # graceful stop loses at most this many seconds of workspace mutations.
    checkpoint_interval = float(environment.get("KIROCREW_CHECKPOINT_INTERVAL_SECONDS", "300"))
    # The runtime's MaxLifetime (Terraform passes it through); 0 disables the
    # checkpoint taken shortly before it.
    max_lifetime = float(environment.get("RUNTIME_MAX_LIFETIME_SECONDS", "0"))
    lifetime_margin = float(environment.get("KIROCREW_LIFETIME_CHECKPOINT_MARGIN_SECONDS", "600"))
    periodic_checkpoints: list[asyncio.Task[Any]] = []

    async def start_periodic_checkpoints(_application: web.Application) -> None:
        if max_lifetime > 0:
            periodic_checkpoints.append(
                asyncio.get_running_loop().create_task(
                    backend.run_lifetime_checkpoint(
                        max_lifetime,
                        lifetime_margin,
                        elapsed=lambda: time.monotonic() - _PROCESS_STARTED,
                    )
                )
            )
        if checkpoint_interval > 0:
            periodic_checkpoints.append(
                asyncio.get_running_loop().create_task(
                    backend.run_periodic_checkpoints(
                        checkpoint_interval,
                        fingerprint=lambda: workspace_fingerprint(workspace),
                    )
                )
            )

    async def shutdown(_application: web.Application) -> None:
        for background in (
            initializer._lease_heartbeat_task,
            initializer._tool_token_task,
            initializer._team_context_task,
        ):
            if background is not None:
                background.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await background
        for task in periodic_checkpoints:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await backend.checkpoint_on_shutdown()

    # V2 build warmup hook (configured only on V2 runtimes; a V1 runtime never
    # calls it). Once a session is initializing or served, the call is ignored.
    install_warmup_route(
        adapter.application,
        WarmupHook(
            environment=environment,
            starter=fork_server.start_gateway,  # type: ignore[arg-type]
            prepare_memory=lambda budget: fork_server.wait_ready(timeout=budget),
            in_service=lambda: readiness.initializing or initializer.initialized,
        ),
    )
    adapter.application.on_startup.append(start_periodic_checkpoints)
    adapter.application.on_shutdown.append(shutdown)
    adapter.application.on_cleanup.append(cleanup)
    return adapter.application


def _report_workspace_disk(workspace: Path) -> None:
    """Log the workspace filesystem capacity at startup.

    The workspace lives on the microVM's container disk and durability is
    S3-only, so this line is the operational record of how much scratch
    space a sandbox actually has (managed session storage capped it at 1GB
    and caused repeated incidents before it was dropped).
    """
    try:
        usage = shutil.disk_usage(workspace)
    except OSError as error:
        _LOGGER.warning("Workspace disk usage unavailable: %s", error)
        return
    _LOGGER.info(
        "Workspace disk at %s: total %.1f GiB, free %.1f GiB",
        workspace,
        usage.total / 2**30,
        usage.free / 2**30,
    )


def _attach_cloudwatch_logging(environment: Mapping[str, str]) -> None:
    """Ship the runtime's records straight to CloudWatch when configured.

    The platform's stdout pipeline has gone silent twice in production;
    this is the observability channel we control. Best-effort: a broken
    logging setup must never prevent the sandbox from serving.
    """
    group = environment.get("KIROCREW_LOG_GROUP", "")
    if not group:
        return
    try:
        client = boto3.client("logs", region_name=environment.get("AWS_REGION"))
        handler = CloudWatchLogHandler(client, group)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(handler)
        _LOGGER.info("Shipping runtime logs to %s/%s", group, handler.stream_name)
    except Exception:
        _LOGGER.warning("CloudWatch log shipping unavailable.", exc_info=True)


async def _with_loop_watchdog(
    application: Awaitable[web.Application],
) -> web.Application:
    """Watch the serving loop for stalls from the moment it starts."""
    watchdog = LoopStallWatchdog(asyncio.get_running_loop())
    watchdog.start()
    built = await application

    async def stop_watchdog(_application: web.Application) -> None:
        watchdog.stop()

    built.on_cleanup.append(stop_watchdog)
    return built


def serve_runtime(environment: Mapping[str, str] = os.environ) -> None:
    # Python logging drops INFO records without a configured handler; the
    # runtime's own log lines must reach stdout to appear in the AgentCore
    # application log group.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    # A stalled stdout pipe must block a background thread, never the loop.
    offload_stream_handlers()
    _attach_cloudwatch_logging(environment)
    _report_workspace_disk(Path(environment.get("WORKSPACE_ROOT", "/mnt/workspace")))
    web.run_app(
        _with_loop_watchdog(build_runtime_application(environment)),
        host="0.0.0.0",  # noqa: S104  # nosec B104 - AgentCore ingress port.
        port=8080,
    )
