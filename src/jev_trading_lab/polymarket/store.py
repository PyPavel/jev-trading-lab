"""Exact blob freeze and append-only journals for Polymarket observations."""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import os
import re
import secrets
import stat
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self, cast

from pydantic import (
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

from jev_trading_lab.core.ids import canonical_json_bytes
from jev_trading_lab.persistence.blobs import (
    BlobError,
    BlobRef,
    BlobSecurityError,
    BlobStore,
    _open_or_create_root,
    is_credential_name,
)
from jev_trading_lab.polymarket.ai import (
    JEV_ENDPOINT,
    JEV_MODEL_ID,
    OPENAI_ENDPOINT,
    OPENAI_MODEL_ID,
    AdapterCostOverflow,
    AdapterFailure,
    FailureCode,
    build_jev_request,
    build_openai_request,
    has_canonical_failure_response,
    is_bounded_openai_request,
    is_canonical_failure_message,
    is_cost_overflow_consistent,
    validate_bounded_openai_response,
)
from jev_trading_lab.polymarket.client import (
    CLOB_ENDPOINT,
    CLOB_HOST,
    CLOB_PATH,
    GAMMA_ENDPOINT,
    MAX_CLOB_TOKEN_ID_CHARS,
    MAX_PUBLIC_BYTES,
    PrecheckTransportReason,
    _book_snapshot,
    _reason,
    _sanitize_public_prose,
    contains_public_credential_semantics,
    derive_precheck_rejection,
    derive_precheck_transport_reason,
    gamma_clob_identity,
    gamma_eligibility_reason,
    normalize_gamma_identity,
    normalize_gamma_utc,
    precheck_eligibility_reason,
    reconstruct_book_snapshot,
    sanitized_gamma_identity,
)
from jev_trading_lab.polymarket.models import (
    INT64_MAX,
    BookSnapshot,
    CausalHistoryPoint,
    EvidencePacket,
    FixtureIdentity,
    JevDecision,
    JevResponse,
    NonEmptyStr,
    ObservationResult,
    OpenAIResponse,
    ResearchBrief,
    Sha256,
    StrictModel,
    UtcModel,
    _observation_id,
    jev_response_decision,
    load_strict_json,
    openai_response_brief,
)
from jev_trading_lab.polymarket.operations import (
    JournalKind,
    JournalRecovery,
    OperationCorruptError,
    OperationEvent,
    _parse_events,
    _verify_blobs,
    append_operation,
    recovery_event,
)
from jev_trading_lab.polymarket.paper import POLICY_VERSION

_LABEL_RE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_MAX_LINE_BYTES = 1024 * 1024
_MAX_JOURNAL_BYTES = 64 * 1024 * 1024
_SECRET_PATTERN = re.compile(
    r"(?i)(?:sk-[a-z0-9_-]{8,}|openai_api_key|typesafe_api_key|"
    r"basic\s+\S{4,}|(?:authorization|proxy-authorization|"
    r"cookie|set-cookie|x-api-key|api[-_]?key)\s*[:=]\s*\S{4,})"
)
_CREDENTIAL_KEYS = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "xapikey",
        "apikey",
        "openaiapikey",
        "typesafeapikey",
        "authtoken",
    }
)


class ArtifactKind(StrEnum):
    RUNTIME_CONFIG = "runtime_config"
    RAW_GAMMA = "raw_gamma"
    SANITIZED_EVIDENCE = "sanitized_evidence"
    PRECHECK_BOOK_RAW = "precheck_book_raw"
    PRECHECK_BOOK_HTTP = "precheck_book_http"
    PRECHECK_BOOK = "precheck_book"
    PRECHECK_BOOK_FAILURE = "precheck_book_failure"
    CAUSAL_HISTORY = "causal_history"
    OPENAI_REQUEST = "openai_request"
    OPENAI_RESPONSE_SUCCESS = "openai_response_success"
    OPENAI_SUCCESS_METADATA = "openai_success_metadata"
    OPENAI_FAILURE = "openai_failure"
    OPENAI_COST_OVERFLOW = "openai_cost_overflow"
    RESEARCH_BRIEF = "research_brief"
    JEV_REQUEST = "jev_request"
    JEV_RESPONSE_SUCCESS = "jev_response_success"
    JEV_SUCCESS_METADATA = "jev_success_metadata"
    JEV_FAILURE = "jev_failure"
    JEV_COST_OVERFLOW = "jev_cost_overflow"
    JEV_DECISION = "jev_decision"
    DECISION_FROZEN = "decision_frozen"
    BOOK_UNAVAILABLE = "book_unavailable"
    ELIGIBILITY_REJECTION = "eligibility_rejection"
    EXECUTION_BOOK = "execution_book"


class DecisionFrozenArtifact(UtcModel):
    """Canonical terminal model state durably frozen before book economics."""

    opportunity_id: Sha256
    observation_id: Sha256
    terminal_model_state: Literal[
        "OPENAI_FAILURE", "JEV_FAILURE", "JEV_SUCCESS", "COST_OVERFLOW"
    ]
    failure_code: FailureCode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    openai_request_sha256: Sha256
    openai_response_sha256: Sha256 | None
    jev_request_sha256: Sha256 | None
    jev_response_sha256: Sha256 | None
    jev_decision_sha256: Sha256 | None
    openai_cost_microdollars: (
        Annotated[int, Field(strict=True, ge=0, le=INT64_MAX)] | None
    )
    jev_cost_microdollars: Annotated[int, Field(strict=True, ge=0, le=INT64_MAX)] | None
    frozen_at: datetime

    @model_validator(mode="after")
    def require_state_fields(self) -> Self:
        openai_cost = self.openai_cost_microdollars
        jev_cost = self.jev_cost_microdollars
        unknown_cost_failure = self.failure_code in {
            "PARSE_ERROR",
            "MODEL_MISMATCH",
            "CITATION_ERROR",
            "CREDENTIAL_REFLECTION",
            "HTTP_ERROR",
            "PROVIDER_ERROR",
            "TIMEOUT",
            "UNKNOWN_IN_FLIGHT",
        } and (
            (
                self.terminal_model_state == "OPENAI_FAILURE"
                and openai_cost is None
                and jev_cost == 0
            )
            or (
                self.terminal_model_state == "JEV_FAILURE"
                and openai_cost is not None
                and jev_cost is None
            )
        )
        if (
            self.terminal_model_state != "COST_OVERFLOW"
            and not unknown_cost_failure
            and (openai_cost is None or jev_cost is None)
        ):
            raise ValueError("only unknown provider cost permits unavailable cost")
        if self.terminal_model_state == "OPENAI_FAILURE":
            if (
                self.failure_code is None
                or any(
                    value is not None
                    for value in (
                        self.jev_request_sha256,
                        self.jev_response_sha256,
                        self.jev_decision_sha256,
                    )
                )
                or jev_cost != 0
            ):
                raise ValueError("OpenAI failure barrier fields are inconsistent")
        elif self.terminal_model_state == "JEV_FAILURE":
            if (
                self.failure_code is None
                or self.openai_response_sha256 is None
                or self.jev_request_sha256 is None
                or self.jev_decision_sha256 is not None
            ):
                raise ValueError("Jev failure barrier fields are inconsistent")
        elif self.terminal_model_state == "COST_OVERFLOW":
            if openai_cost is None and jev_cost is None:
                raise ValueError("cost overflow barrier fields are inconsistent")
            if openai_cost is None:
                consistent = (
                    self.failure_code is None
                    and self.openai_response_sha256 is not None
                    and self.jev_request_sha256 is None
                    and self.jev_response_sha256 is None
                    and self.jev_decision_sha256 is None
                    and jev_cost == 0
                )
            elif jev_cost is None:
                consistent = (
                    self.failure_code is None
                    and self.openai_response_sha256 is not None
                    and self.jev_request_sha256 is not None
                    and self.jev_response_sha256 is not None
                    and self.jev_decision_sha256 is None
                )
            else:
                consistent = (
                    self.openai_response_sha256 is not None
                    and self.jev_request_sha256 is not None
                    and self.jev_response_sha256 is not None
                    and openai_cost + jev_cost > INT64_MAX
                    and (self.failure_code is None)
                    == (self.jev_decision_sha256 is not None)
                )
            if not consistent:
                raise ValueError("cost overflow barrier fields are inconsistent")
        elif self.failure_code is not None or any(
            value is None
            for value in (
                self.openai_response_sha256,
                self.jev_request_sha256,
                self.jev_response_sha256,
                self.jev_decision_sha256,
            )
        ):
            raise ValueError("Jev success barrier fields are inconsistent")
        return self


_LEGACY_SUCCESS_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.OPENAI_REQUEST,
    ArtifactKind.OPENAI_RESPONSE_SUCCESS,
    ArtifactKind.OPENAI_SUCCESS_METADATA,
    ArtifactKind.RESEARCH_BRIEF,
    ArtifactKind.JEV_REQUEST,
    ArtifactKind.JEV_RESPONSE_SUCCESS,
    ArtifactKind.JEV_SUCCESS_METADATA,
    ArtifactKind.JEV_DECISION,
)
_LEGACY_OPENAI_FAILURE_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.OPENAI_REQUEST,
    ArtifactKind.OPENAI_FAILURE,
)
_LEGACY_JEV_FAILURE_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.OPENAI_REQUEST,
    ArtifactKind.OPENAI_RESPONSE_SUCCESS,
    ArtifactKind.OPENAI_SUCCESS_METADATA,
    ArtifactKind.RESEARCH_BRIEF,
    ArtifactKind.JEV_REQUEST,
    ArtifactKind.JEV_FAILURE,
)
_SUCCESS_PATH = (*_LEGACY_SUCCESS_PATH, ArtifactKind.DECISION_FROZEN)
_OPENAI_FAILURE_PATH = (*_LEGACY_OPENAI_FAILURE_PATH, ArtifactKind.DECISION_FROZEN)
_OPENAI_INPUT_FAILURE_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.OPENAI_FAILURE,
    ArtifactKind.DECISION_FROZEN,
)
_JEV_FAILURE_PATH = (*_LEGACY_JEV_FAILURE_PATH, ArtifactKind.DECISION_FROZEN)
_JEV_INPUT_FAILURE_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.OPENAI_REQUEST,
    ArtifactKind.OPENAI_RESPONSE_SUCCESS,
    ArtifactKind.OPENAI_SUCCESS_METADATA,
    ArtifactKind.RESEARCH_BRIEF,
    ArtifactKind.JEV_FAILURE,
    ArtifactKind.DECISION_FROZEN,
)
_LEGACY_UNIT6_PREFIX = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.PRECHECK_BOOK,
    ArtifactKind.CAUSAL_HISTORY,
)
_UNIT6_PREFIX = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.PRECHECK_BOOK_RAW,
    ArtifactKind.PRECHECK_BOOK,
    ArtifactKind.CAUSAL_HISTORY,
)


def _unit6_base_paths(
    prefix: tuple[ArtifactKind, ...],
) -> tuple[tuple[ArtifactKind, ...], ...]:
    return (
        (*prefix, *_LEGACY_SUCCESS_PATH[2:], ArtifactKind.DECISION_FROZEN),
        (*prefix, *_LEGACY_OPENAI_FAILURE_PATH[2:], ArtifactKind.DECISION_FROZEN),
        (*prefix, ArtifactKind.OPENAI_FAILURE, ArtifactKind.DECISION_FROZEN),
        (*prefix, *_LEGACY_JEV_FAILURE_PATH[2:], ArtifactKind.DECISION_FROZEN),
        (
            *prefix,
            ArtifactKind.OPENAI_REQUEST,
            ArtifactKind.OPENAI_RESPONSE_SUCCESS,
            ArtifactKind.OPENAI_SUCCESS_METADATA,
            ArtifactKind.RESEARCH_BRIEF,
            ArtifactKind.JEV_FAILURE,
            ArtifactKind.DECISION_FROZEN,
        ),
    )


_UNIT6_BASE_PATHS = _unit6_base_paths(_UNIT6_PREFIX)
_LEGACY_UNIT6_BASE_PATHS = _unit6_base_paths(_LEGACY_UNIT6_PREFIX)
_UNIT6_SUCCESS_BASE = _UNIT6_BASE_PATHS[0]
_UNIT6_OPENAI_FAILURE_BASE = _UNIT6_BASE_PATHS[1]
_UNIT6_OPENAI_INPUT_FAILURE_BASE = _UNIT6_BASE_PATHS[2]
_UNIT6_JEV_FAILURE_BASE = _UNIT6_BASE_PATHS[3]
_UNIT6_JEV_INPUT_FAILURE_BASE = _UNIT6_BASE_PATHS[4]
_UNIT6_EXECUTION_PATHS = tuple(
    (*path, ArtifactKind.EXECUTION_BOOK) for path in _UNIT6_BASE_PATHS
)
_UNIT6_LATE_PATHS = tuple(
    (*path, ArtifactKind.BOOK_UNAVAILABLE) for path in _UNIT6_BASE_PATHS
)
_LEGACY_UNIT6_EXECUTION_PATHS = tuple(
    (*path, ArtifactKind.EXECUTION_BOOK) for path in _LEGACY_UNIT6_BASE_PATHS
)
_LEGACY_UNIT6_LATE_PATHS = tuple(
    (*path, ArtifactKind.BOOK_UNAVAILABLE) for path in _LEGACY_UNIT6_BASE_PATHS
)
_UNIT6_SUCCESS_PATH = _UNIT6_EXECUTION_PATHS[0]
# Final Unit 6 variants: a frozen runtime configuration opens every chain, each CLOB
# precheck persists strict HTTP metadata beside its exact bytes, and a provider whose
# priced usage overflows int64 terminalizes through a sanitized overflow artifact.
_UNIT6_V3_PREFIX = (
    ArtifactKind.RUNTIME_CONFIG,
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.PRECHECK_BOOK_RAW,
    ArtifactKind.PRECHECK_BOOK_HTTP,
    ArtifactKind.PRECHECK_BOOK,
    ArtifactKind.CAUSAL_HISTORY,
)
_OPENAI_OVERFLOW_SHAPE = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.OPENAI_REQUEST,
    ArtifactKind.OPENAI_COST_OVERFLOW,
    ArtifactKind.DECISION_FROZEN,
)
_JEV_OVERFLOW_SHAPE = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.OPENAI_REQUEST,
    ArtifactKind.OPENAI_RESPONSE_SUCCESS,
    ArtifactKind.OPENAI_SUCCESS_METADATA,
    ArtifactKind.RESEARCH_BRIEF,
    ArtifactKind.JEV_REQUEST,
    ArtifactKind.JEV_COST_OVERFLOW,
    ArtifactKind.DECISION_FROZEN,
)
_V3_PROVIDER_BASE_PATHS = _unit6_base_paths(_UNIT6_V3_PREFIX)
_V3_OVERFLOW_BASE_PATHS = (
    (*_UNIT6_V3_PREFIX, *_OPENAI_OVERFLOW_SHAPE[2:]),
    (*_UNIT6_V3_PREFIX, *_JEV_OVERFLOW_SHAPE[2:]),
)
_V3_BASE_PATHS = (*_V3_PROVIDER_BASE_PATHS, *_V3_OVERFLOW_BASE_PATHS)
_V3_EXECUTION_PATHS = tuple(
    (*path, ArtifactKind.EXECUTION_BOOK) for path in _V3_PROVIDER_BASE_PATHS
)
_V3_LATE_PATHS = tuple(
    (*path, ArtifactKind.BOOK_UNAVAILABLE) for path in _V3_BASE_PATHS
)
_V3_ELIGIBILITY_REJECTION_PATH = (
    ArtifactKind.RUNTIME_CONFIG,
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.ELIGIBILITY_REJECTION,
)
_V3_PRECHECK_REJECTION_PATH = (
    *_UNIT6_V3_PREFIX[:-1],
    ArtifactKind.ELIGIBILITY_REJECTION,
)
_V3_PRECHECK_FAILURE_REJECTION_PATH = (
    *_UNIT6_V3_PREFIX[:-2],
    ArtifactKind.PRECHECK_BOOK_FAILURE,
    ArtifactKind.ELIGIBILITY_REJECTION,
)
_V3_REJECTION_PATHS = {
    _V3_ELIGIBILITY_REJECTION_PATH,
    _V3_PRECHECK_REJECTION_PATH,
    _V3_PRECHECK_FAILURE_REJECTION_PATH,
}
_COST_OVERFLOW_BASE_PATHS = (*_UNIT6_BASE_PATHS, *_V3_BASE_PATHS)
_ELIGIBILITY_REJECTION_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.ELIGIBILITY_REJECTION,
)
_PRECHECK_REJECTION_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.PRECHECK_BOOK_RAW,
    ArtifactKind.PRECHECK_BOOK,
    ArtifactKind.ELIGIBILITY_REJECTION,
)
_PRECHECK_FAILURE_REJECTION_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.PRECHECK_BOOK_RAW,
    ArtifactKind.PRECHECK_BOOK_FAILURE,
    ArtifactKind.ELIGIBILITY_REJECTION,
)
_LEGACY_PRECHECK_REJECTION_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.PRECHECK_BOOK,
    ArtifactKind.ELIGIBILITY_REJECTION,
)
_LEGACY_PRECHECK_FAILURE_REJECTION_PATH = (
    ArtifactKind.RAW_GAMMA,
    ArtifactKind.SANITIZED_EVIDENCE,
    ArtifactKind.PRECHECK_BOOK_FAILURE,
    ArtifactKind.ELIGIBILITY_REJECTION,
)
_REJECTION_PATHS = {
    _ELIGIBILITY_REJECTION_PATH,
    _PRECHECK_REJECTION_PATH,
    _PRECHECK_FAILURE_REJECTION_PATH,
    *_V3_REJECTION_PATHS,
}
_LEGACY_UNIT6_REJECTION_PATHS = {
    _LEGACY_PRECHECK_REJECTION_PATH,
    _LEGACY_PRECHECK_FAILURE_REJECTION_PATH,
}
_WRITE_BASE_PATHS = (
    _SUCCESS_PATH,
    _OPENAI_FAILURE_PATH,
    _OPENAI_INPUT_FAILURE_PATH,
    _JEV_FAILURE_PATH,
    _JEV_INPUT_FAILURE_PATH,
    *_REJECTION_PATHS,
    *_LEGACY_UNIT6_REJECTION_PATHS,
    *_UNIT6_BASE_PATHS,
    *_LEGACY_UNIT6_BASE_PATHS,
    *_V3_BASE_PATHS,
    *_UNIT6_EXECUTION_PATHS,
    *_LEGACY_UNIT6_EXECUTION_PATHS,
    *_V3_EXECUTION_PATHS,
)
_LATE_PATHS = (
    (*_SUCCESS_PATH, ArtifactKind.BOOK_UNAVAILABLE),
    *(
        (*path, ArtifactKind.BOOK_UNAVAILABLE)
        for path in (
            _OPENAI_FAILURE_PATH,
            _OPENAI_INPUT_FAILURE_PATH,
            _JEV_FAILURE_PATH,
            _JEV_INPUT_FAILURE_PATH,
        )
    ),
    *_UNIT6_LATE_PATHS,
    *_LEGACY_UNIT6_LATE_PATHS,
    *_V3_LATE_PATHS,
)
_WRITE_STAGE_PATHS = (*_WRITE_BASE_PATHS, *_LATE_PATHS)
_LEGACY_STAGE_PATHS = (
    _LEGACY_SUCCESS_PATH,
    _LEGACY_OPENAI_FAILURE_PATH,
    _LEGACY_JEV_FAILURE_PATH,
)
_REPLAY_STAGE_PATHS = (
    *_WRITE_STAGE_PATHS,
    *_LEGACY_STAGE_PATHS,
)
_WRITE_FAILURE_PATHS = frozenset(
    {
        _OPENAI_FAILURE_PATH,
        _OPENAI_INPUT_FAILURE_PATH,
        _JEV_FAILURE_PATH,
        _JEV_INPUT_FAILURE_PATH,
    }
)
_FAILURE_PATHS = _WRITE_FAILURE_PATHS | frozenset(
    {_LEGACY_OPENAI_FAILURE_PATH, _LEGACY_JEV_FAILURE_PATH}
)
_LATE_FAILURE_PATHS = frozenset(
    (*path, ArtifactKind.BOOK_UNAVAILABLE) for path in _WRITE_FAILURE_PATHS
)
_RESULT_HASH_KINDS = {
    ArtifactKind.RAW_GAMMA: "evidence_sha256",
    ArtifactKind.RESEARCH_BRIEF: "research_brief_sha256",
    ArtifactKind.JEV_DECISION: "jev_decision_sha256",
    ArtifactKind.EXECUTION_BOOK: "execution_book_sha256",
}
Label = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
ByteSize = Annotated[int, Field(strict=True, ge=0, le=INT64_MAX)]
TypedArtifact = (
    StrictModel | Mapping[str, object] | list[CausalHistoryPoint] | bytes | None
)


class SuccessArtifact(UtcModel):
    """Canonical non-secret billing metadata for one successful provider reply."""

    provider: Literal["openai", "jev"]
    request_sha256: Sha256
    response_sha256: Sha256
    retrieved_at: datetime
    billed_cost_microdollars: ByteSize


class BookUnavailableArtifact(UtcModel):
    """Price-free explanation for refusing a planned execution book."""

    reason: Literal[
        "STALE_BOOK",
        "CROSSED_BOOK",
        "TOKEN_DRIFT",
        "MARKET_DRIFT",
        "BOOK_UNAVAILABLE",
        "STALE_PRECHECK",
        "COST_OVERFLOW",
        "MODEL_FAILURE",
        "UNKNOWN_IN_FLIGHT",
    ]
    planned_retrieved_at: datetime
    planned_source_sha256: Sha256
    terminal_model_at: datetime


class EligibilityRejectionArtifact(UtcModel):
    """Canonical reason an exact raw Gamma market was not model-eligible."""

    market_id: NonEmptyStr
    reason: NonEmptyStr
    raw_gamma_sha256: Sha256
    precheck_book_sha256: Sha256 | None = None
    rejected_at: datetime


class PublicPollFailureArtifact(StrictModel):
    """Sanitized bounded evidence for one terminal Gamma polling failure."""

    reason: Literal["PUBLIC_DATA_TIMEOUT", "MALFORMED_PUBLIC_DATA"]
    raw_response_b64: str

    @model_validator(mode="after")
    def require_bounded_raw_response(self) -> Self:
        try:
            raw = base64.b64decode(self.raw_response_b64, validate=True)
        except ValueError as error:
            raise ValueError("public poll failure bytes are invalid") from error
        if len(raw) > MAX_PUBLIC_BYTES:
            raise ValueError("public poll failure bytes exceed the public bound")
        if self.reason == "PUBLIC_DATA_TIMEOUT" and raw:
            raise ValueError("public timeout cannot contain response bytes")
        return self


class PublicPollFailureEnvelope(StrictModel):
    """Distinct raw-Gamma shape reserved for failures before market rows exist."""

    public_poll_failure: PublicPollFailureArtifact


class PrecheckBookFailureArtifact(UtcModel):
    """Metadata for rejected precheck bytes or a pre-response failure."""

    market_id: NonEmptyStr
    token_id: NonEmptyStr
    request_market_id: NonEmptyStr | None = None
    request_condition_id: NonEmptyStr | None = None
    request_token_id: NonEmptyStr | None = None
    reason: NonEmptyStr
    raw_book_sha256: Sha256
    raw_book_byte_length: ByteSize | None = None
    transport_failure: bool = False
    retrieved_at: datetime
    http_sha256: Sha256 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


_MEDIA_TYPE_PATTERN = (
    r"^(?:[a-z0-9!#$%&'*+.^_`|~-]{1,64}/[a-z0-9!#$%&'*+.^_`|~-]{1,64}|invalid)$"
)
_PRE_RESPONSE_REASONS = frozenset({"TIMEOUT", "TRANSPORT_ERROR"})


class CausalHistoryArtifact(UtcModel):
    """Two exact pre-cutoff CLOB snapshots and their derived midpoint points."""

    points: Annotated[list[CausalHistoryPoint], Field(min_length=2, max_length=2)]
    raw_books_b64: Annotated[list[str], Field(min_length=2, max_length=2)]
    response_retrieved_at: Annotated[list[datetime], Field(min_length=2, max_length=2)]

    @model_validator(mode="after")
    def require_strict_history(self) -> Self:
        times = [point.observed_at for point in self.points]
        if times != self.response_retrieved_at or times[0] >= times[1]:
            raise ValueError("causal history snapshots must be strictly ordered")
        try:
            raw = [
                base64.b64decode(value, validate=True) for value in self.raw_books_b64
            ]
        except ValueError as error:
            raise ValueError("causal history raw books are invalid") from error
        if any(not value for value in raw):
            raise ValueError("causal history raw books must be nonempty")
        return self


class PrecheckHttpArtifact(UtcModel):
    """Strict bounded metadata for one CLOB precheck response or failure."""

    request_host: str
    request_path: str
    request_token_id: Annotated[
        str, StringConstraints(min_length=1, max_length=MAX_CLOB_TOKEN_ID_CHARS)
    ]
    attempted_at: datetime
    retrieved_at: datetime | None
    status_code: Annotated[int, Field(strict=True, ge=100, le=599)] | None
    content_type: Annotated[str, StringConstraints(pattern=_MEDIA_TYPE_PATTERN)] | None
    response_sha256: Sha256
    response_byte_length: ByteSize
    response_truncated: bool
    transport_reason: PrecheckTransportReason

    @model_validator(mode="after")
    def require_consistent_attempt(self) -> Self:
        if self.request_host != CLOB_HOST or self.request_path != CLOB_PATH:
            raise ValueError("precheck request must name the exact CLOB book route")
        pre_response = self.transport_reason in _PRE_RESPONSE_REASONS
        if (
            pre_response != (self.status_code is None)
            or pre_response != (self.retrieved_at is None)
            or not has_canonical_failure_response(
                self.response_sha256, self.response_byte_length
            )
        ):
            raise ValueError("precheck HTTP metadata is inconsistent")
        if pre_response and (
            self.content_type is not None
            or self.response_truncated
            or self.response_byte_length != 0
        ):
            raise ValueError("pre-response precheck failure cannot carry response data")
        return self


_RATE_ENVIRONMENT_NAMES = (
    "OPENAI_CACHED_INPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
    "OPENAI_INPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
    "OPENAI_OUTPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
    "TYPESAFE_INPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
    "TYPESAFE_OUTPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
)
_PROVIDER_RATE_NAMES: dict[str, tuple[str, str | None, str]] = {
    "openai": (
        "OPENAI_INPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
        "OPENAI_CACHED_INPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
        "OPENAI_OUTPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
    ),
    "jev": (
        "TYPESAFE_INPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
        None,
        "TYPESAFE_OUTPUT_COST_MICRODOLLARS_PER_MILLION_TOKENS",
    ),
}
_RATE_MAXIMUM = 1_000_000_000_000
RateValue = Annotated[int, Field(strict=True, ge=0, le=_RATE_MAXIMUM)]


class RuntimeEndpoints(StrictModel):
    """The only public and provider routes a run may name."""

    clob: str
    gamma: str
    jev: str
    openai: str

    @model_validator(mode="after")
    def require_exact_routes(self) -> Self:
        if (self.clob, self.gamma, self.jev, self.openai) != (
            CLOB_ENDPOINT,
            GAMMA_ENDPOINT,
            JEV_ENDPOINT,
            OPENAI_ENDPOINT,
        ):
            raise ValueError("runtime endpoints differ from the approved routes")
        return self


class RuntimeModels(StrictModel):
    """The approved immutable model snapshots."""

    jev: str
    openai: str

    @model_validator(mode="after")
    def require_approved_models(self) -> Self:
        if (self.jev, self.openai) != (JEV_MODEL_ID, OPENAI_MODEL_ID):
            raise ValueError("runtime models differ from the approved snapshots")
        return self


class RuntimeConfigArtifact(StrictModel):
    """Non-secret endpoints, models, policy, and normalized billing rates for a run."""

    endpoints: RuntimeEndpoints
    models: RuntimeModels
    policy_version: str
    gamma_contract: Literal["separate-rules-v1", "description-rules-v1"] = (
        "separate-rules-v1"
    )
    jev_confidence: Literal["provider-v1", "distribution-v2"] = "provider-v1"
    rates_microdollars_per_million_tokens: dict[str, RateValue | None]

    @model_validator(mode="after")
    def require_exact_configuration(self) -> Self:
        if self.policy_version != POLICY_VERSION:
            raise ValueError("runtime policy differs from the approved policy")
        if set(self.rates_microdollars_per_million_tokens) != set(
            _RATE_ENVIRONMENT_NAMES
        ):
            raise ValueError("runtime billing rates must name the exact rate set")
        return self

    def provider_rates(
        self, provider: str
    ) -> tuple[int | None, int | None, int | None]:
        names = _PROVIDER_RATE_NAMES[provider]
        rates = self.rates_microdollars_per_million_tokens
        return (
            rates[names[0]],
            rates[names[1]] if names[1] is not None else None,
            rates[names[2]],
        )


TokenCount = Annotated[str, StringConstraints(pattern=r"^(?:0|[1-9][0-9]{0,4299})$")]


class CostUsage(StrictModel):
    """Exact provider token usage behind an unrepresentable cost.

    Counts are canonical decimal strings: a provider can report any integer the JSON
    parser accepts, and canonical artifact JSON integers are limited to signed int64.
    """

    input_tokens: TokenCount
    cached_input_tokens: TokenCount | None
    output_tokens: TokenCount


class CostRates(StrictModel):
    """Exact configured per-million-token rates behind an unrepresentable cost."""

    input_microdollars_per_million_tokens: RateValue
    cached_input_microdollars_per_million_tokens: RateValue | None
    output_microdollars_per_million_tokens: RateValue


class CostOverflowArtifact(UtcModel):
    """Sanitized exact usage and rates for a provider cost beyond signed int64."""

    provider: Literal["openai", "jev"]
    request_sha256: Sha256
    response_sha256: Sha256
    response_byte_length: ByteSize
    retrieved_at: datetime
    status_code: Annotated[int, Field(strict=True, ge=100, le=599)]
    usage: CostUsage
    rates: CostRates

    @model_validator(mode="after")
    def require_true_overflow(self) -> Self:
        if not has_canonical_failure_response(
            self.response_sha256, self.response_byte_length
        ) or not is_cost_overflow_consistent(
            self.provider,
            input_tokens=int(self.usage.input_tokens),
            cached_input_tokens=(
                None
                if self.usage.cached_input_tokens is None
                else int(self.usage.cached_input_tokens)
            ),
            output_tokens=int(self.usage.output_tokens),
            input_rate=self.rates.input_microdollars_per_million_tokens,
            cached_input_rate=self.rates.cached_input_microdollars_per_million_tokens,
            output_rate=self.rates.output_microdollars_per_million_tokens,
        ):
            raise ValueError("cost overflow metadata does not prove an int64 overflow")
        return self


class FailureArtifact(UtcModel):
    """Canonical sanitized adapter failure metadata; raw bodies are never retained."""

    provider: Literal["openai", "jev"]
    code: Literal[
        "INPUT_ERROR",
        "INPUT_CHANGED",
        "CONFIG_FAILURE",
        "UNKNOWN_IN_FLIGHT",
        "PROVIDER_ERROR",
        "TIMEOUT",
        "HTTP_ERROR",
        "PARSE_ERROR",
        "MODEL_MISMATCH",
        "CITATION_ERROR",
        "CREDENTIAL_REFLECTION",
    ]
    message: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    request_sha256: Sha256
    response_sha256: Sha256 | None
    response_byte_length: ByteSize
    retrieved_at: datetime | None
    billed_cost_microdollars: ByteSize | None
    cost_status: Literal["KNOWN", "UNKNOWN"] = "KNOWN"
    status_code: Annotated[int, Field(strict=True, ge=100, le=599)] | None

    @model_validator(mode="after")
    def require_canonical_metadata(self) -> Self:
        if not is_canonical_failure_message(
            self.provider, self.code, self.message, self.status_code
        ) or (self.cost_status == "UNKNOWN") != (self.billed_cost_microdollars is None):
            raise ValueError("failure message or cost status is not canonical metadata")
        has_response = self.response_sha256 is not None
        if not has_canonical_failure_response(
            self.response_sha256, self.response_byte_length
        ):
            raise ValueError("failure response hash and length are inconsistent")
        if self.code == "HTTP_ERROR":
            if (
                self.status_code is None
                or 200 <= self.status_code < 300
                or not has_response
                or self.retrieved_at is None
            ):
                raise ValueError("HTTP failure metadata is inconsistent")
        elif self.code in {
            "PARSE_ERROR",
            "MODEL_MISMATCH",
            "CITATION_ERROR",
        }:
            if (
                self.status_code is None
                or not 200 <= self.status_code < 300
                or not has_response
                or self.retrieved_at is None
            ):
                raise ValueError("post-response failure metadata is inconsistent")
        elif self.code == "CREDENTIAL_REFLECTION" and (
            self.status_code is None or not has_response or self.retrieved_at is None
        ):
            raise ValueError("credential-reflection metadata is inconsistent")
        elif self.code in {
            "INPUT_ERROR",
            "INPUT_CHANGED",
            "CONFIG_FAILURE",
            "PROVIDER_ERROR",
            "TIMEOUT",
        }:
            allowed_cost = (
                {0, None}
                if self.code in {"PROVIDER_ERROR", "TIMEOUT"}
                else {self.billed_cost_microdollars}
                if self.code == "INPUT_CHANGED"
                else {0}
            )
            if (
                self.status_code is not None
                or has_response
                or self.retrieved_at is not None
                or self.billed_cost_microdollars not in allowed_cost
            ):
                raise ValueError("pre-response failure contains response metadata")
        elif self.code == "UNKNOWN_IN_FLIGHT" and (
            self.status_code is not None
            or has_response
            or self.retrieved_at is not None
            or self.billed_cost_microdollars is not None
        ):
            raise ValueError("unknown in-flight failure must retain unknown cost")
        return self


def _stage_path(kinds: tuple[str, ...]) -> tuple[ArtifactKind, ...]:
    for path in _WRITE_STAGE_PATHS:
        if kinds == tuple(kind.value for kind in path):
            return path
    raise ValueError("artifact stage order must match one reviewed path")


def _stage_path_prefix(kinds: tuple[str, ...]) -> tuple[ArtifactKind, ...]:
    matches = [
        path
        for path in _WRITE_STAGE_PATHS
        if kinds == tuple(kind.value for kind in path[: len(kinds)])
    ]
    if not matches:
        raise ValueError("artifact stages must form one reviewed path prefix")
    return matches[0]


def _stage_path_for_result(
    result: ObservationResult, kinds: tuple[str, ...]
) -> tuple[ArtifactKind, ...]:
    path = _stage_path(kinds)
    if path in _REJECTION_PATHS | _LEGACY_UNIT6_REJECTION_PATHS:
        if any(
            arm.disposition != "INELIGIBLE" for arm in (result.ai, result.deterministic)
        ):
            raise ValueError("eligibility path requires terminal INELIGIBLE arms")
        return path
    late = path in _LATE_PATHS
    provider_path = _provider_shape(path)
    failure_path = provider_path in _FAILURE_PATHS
    if late:
        if result.ai.disposition not in {
            "BOOK_FAILURE",
            "MODEL_FAILURE",
            "COST_OVERFLOW",
            "UNKNOWN_IN_FLIGHT",
        }:
            raise ValueError(
                "late provider path requires terminal BOOK_FAILURE or COST_OVERFLOW"
            )
    elif path in (
        *_UNIT6_EXECUTION_PATHS,
        *_LEGACY_UNIT6_EXECUTION_PATHS,
        *_V3_EXECUTION_PATHS,
    ):
        if result.execution_book_sha256 is None:
            raise ValueError("execution-book path requires an observed execution book")
        if result.ai.disposition == "COST_OVERFLOW":
            raise ValueError("cost overflow must terminalize without an execution book")
        if (result.ai.disposition == "MODEL_FAILURE") != failure_path:
            raise ValueError(
                "terminal AI disposition does not match provider outcome path"
            )
    elif result.ai.disposition == "COST_OVERFLOW":
        if path not in _FAILURE_PATHS | {_SUCCESS_PATH}:
            raise ValueError("cost overflow does not match provider outcome path")
    elif (
        result.ai.disposition in {"MODEL_FAILURE", "UNKNOWN_IN_FLIGHT"}
    ) != failure_path:
        raise ValueError("terminal AI disposition does not match provider outcome path")
    return path


def _stage_path_from_envelopes(
    result: ObservationResult, selected: list[ArtifactEnvelope]
) -> tuple[ArtifactKind, ...]:
    kinds = tuple(item.kind for item in selected)
    for path in _REPLAY_STAGE_PATHS:
        if kinds != tuple(kind.value for kind in path):
            continue
        if path in _LEGACY_STAGE_PATHS:
            failed = result.ai.disposition in {
                "MODEL_FAILURE",
                "UNKNOWN_IN_FLIGHT",
            }
            if failed != (path in _FAILURE_PATHS):
                break
            return path
        try:
            return _stage_path_for_result(result, kinds)
        except ValueError:
            break
    raise StoreCorruptError("artifact stage order is incomplete or invalid")


def _normalized_key(value: str) -> str:
    return "".join(
        character
        for character in unicodedata.normalize("NFKC", value).casefold()
        if character.isalnum()
    )


def _contains_credentials(
    value: object, sentinels: tuple[str, ...], *, patterns: bool = True
) -> bool:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            if type(key) is str and (
                _normalized_key(key) in _CREDENTIAL_KEYS or is_credential_name(key)
            ):
                return True
            if _contains_credentials(nested, sentinels, patterns=patterns):
                return True
        return False
    if isinstance(value, list | tuple):
        return any(
            _contains_credentials(item, sentinels, patterns=patterns) for item in value
        )
    if isinstance(value, str):
        normalized = unicodedata.normalize("NFKC", value).casefold()
        return (patterns and contains_public_credential_semantics(value)) or any(
            sentinel in normalized for sentinel in sentinels
        )
    return False


def _contains_strict_provider_credentials(
    value: object, sentinels: tuple[bytes, ...]
) -> bool:
    """Reuse the adapter screen without broadening public artifact policy."""

    from jev_trading_lab.polymarket.ai import _contains_credentials as contains

    return contains(value, sentinels)


def failure_artifact_from_adapter(failure: AdapterFailure) -> FailureArtifact:
    """Convert only typed adapter metadata; failed response bodies stay discarded."""

    if type(failure) is not AdapterFailure:
        raise TypeError("failure must be an AdapterFailure")
    return FailureArtifact(
        provider=failure.provider,
        code=failure.code,
        message=failure.message,
        request_sha256=hashlib.sha256(failure.request_bytes).hexdigest(),
        response_sha256=failure.response_sha256,
        response_byte_length=failure.response_byte_length,
        retrieved_at=failure.retrieved_at,
        billed_cost_microdollars=failure.billed_cost_microdollars,
        cost_status=failure.cost_status,
        status_code=failure.status_code,
    )


def cost_overflow_artifact_from_adapter(
    overflow: AdapterCostOverflow,
) -> CostOverflowArtifact:
    """Convert typed overflow metadata; the overflowing response body is never kept."""

    if type(overflow) is not AdapterCostOverflow:
        raise TypeError("overflow must be an AdapterCostOverflow")
    evidence = overflow.evidence
    return CostOverflowArtifact(
        provider=overflow.provider,
        request_sha256=hashlib.sha256(overflow.request_bytes).hexdigest(),
        response_sha256=overflow.response_sha256,
        response_byte_length=overflow.response_byte_length,
        retrieved_at=overflow.retrieved_at,
        status_code=overflow.status_code,
        usage=CostUsage(
            input_tokens=str(evidence.input_tokens),
            cached_input_tokens=(
                None
                if evidence.cached_input_tokens is None
                else str(evidence.cached_input_tokens)
            ),
            output_tokens=str(evidence.output_tokens),
        ),
        rates=CostRates(
            input_microdollars_per_million_tokens=evidence.input_rate,
            cached_input_microdollars_per_million_tokens=evidence.cached_input_rate,
            output_microdollars_per_million_tokens=evidence.output_rate,
        ),
    )


def _success_artifact(
    payload: bytes, provider: Literal["openai", "jev"]
) -> SuccessArtifact:
    success = SuccessArtifact.model_validate_json(payload)
    if success.provider != provider:
        raise ValueError("success artifact provider does not match stage")
    return success


def _failure_artifact(
    payload: bytes, provider: Literal["openai", "jev"]
) -> FailureArtifact:
    failure = FailureArtifact.model_validate_json(payload)
    if failure.provider != provider:
        raise ValueError("failure artifact provider does not match stage")
    return failure


def _validate_success_provenance(
    typed: dict[str, TypedArtifact],
    envelopes: list[ArtifactEnvelope],
    *,
    fail: Callable[[str], None],
) -> None:
    envelope_by_kind = {item.kind: item for item in envelopes}
    for provider, request_kind, response_kind, metadata_kind in (
        (
            "OpenAI",
            ArtifactKind.OPENAI_REQUEST,
            ArtifactKind.OPENAI_RESPONSE_SUCCESS,
            ArtifactKind.OPENAI_SUCCESS_METADATA,
        ),
        (
            "Jev",
            ArtifactKind.JEV_REQUEST,
            ArtifactKind.JEV_RESPONSE_SUCCESS,
            ArtifactKind.JEV_SUCCESS_METADATA,
        ),
    ):
        metadata = typed.get(metadata_kind)
        if metadata is None:
            continue
        assert isinstance(metadata, SuccessArtifact)
        if metadata.request_sha256 != envelope_by_kind[request_kind].sha256:
            fail(f"{provider} success request hash does not match frozen request")
        response = envelope_by_kind[response_kind]
        if metadata.response_sha256 != response.sha256:
            fail(f"{provider} success response hash does not match frozen response")
        metadata_envelope = envelope_by_kind[metadata_kind]
        if (
            metadata.retrieved_at != response.retrieved_at
            or metadata.retrieved_at != metadata_envelope.retrieved_at
        ):
            fail(f"{provider} success retrieval time does not match frozen response")


def _base_path(path: tuple[ArtifactKind, ...]) -> tuple[ArtifactKind, ...]:
    if path in _LATE_PATHS or path in (
        *_UNIT6_EXECUTION_PATHS,
        *_LEGACY_UNIT6_EXECUTION_PATHS,
        *_V3_EXECUTION_PATHS,
    ):
        return path[:-1]
    return path


def _provider_shape(path: tuple[ArtifactKind, ...]) -> tuple[ArtifactKind, ...]:
    base = _base_path(path)
    if base in _V3_BASE_PATHS:
        return (
            ArtifactKind.RAW_GAMMA,
            ArtifactKind.SANITIZED_EVIDENCE,
            *base[len(_UNIT6_V3_PREFIX) :],
        )
    if base in _UNIT6_BASE_PATHS:
        return (ArtifactKind.RAW_GAMMA, ArtifactKind.SANITIZED_EVIDENCE, *base[5:])
    if base in _LEGACY_UNIT6_BASE_PATHS:
        return (ArtifactKind.RAW_GAMMA, ArtifactKind.SANITIZED_EVIDENCE, *base[4:])
    return base


def _validate_failure_provenance(
    path: tuple[ArtifactKind, ...],
    typed: dict[str, TypedArtifact],
    *,
    fail: Callable[[str], None],
) -> None:
    base = _provider_shape(path)
    if base in {
        _OPENAI_FAILURE_PATH,
        _OPENAI_INPUT_FAILURE_PATH,
        _LEGACY_OPENAI_FAILURE_PATH,
    }:
        failure_kind = ArtifactKind.OPENAI_FAILURE
        request_kind = ArtifactKind.OPENAI_REQUEST
        label = "OpenAI"
    elif base in {
        _JEV_FAILURE_PATH,
        _JEV_INPUT_FAILURE_PATH,
        _LEGACY_JEV_FAILURE_PATH,
    }:
        failure_kind = ArtifactKind.JEV_FAILURE
        request_kind = ArtifactKind.JEV_REQUEST
        label = "Jev"
    else:
        return
    failure = typed[failure_kind]
    assert isinstance(failure, FailureArtifact)
    request = typed.get(request_kind)
    if request is None:
        if (
            failure.code != "INPUT_ERROR"
            or failure.request_sha256 != hashlib.sha256(b"").hexdigest()
        ):
            fail(f"{label} missing request is allowed only for canonical INPUT_ERROR")
        return
    if failure.code == "INPUT_ERROR":
        fail(f"{label} INPUT_ERROR cannot include a request artifact")
    if (
        failure.request_sha256
        != hashlib.sha256(canonical_json_bytes(request)).hexdigest()
    ):
        fail(f"{label} failure request hash does not match frozen request")


def _add_model_costs(left: int, right: int) -> int:
    total = left + right
    if total > INT64_MAX:
        raise ValueError("cumulative model cost exceeds signed 64-bit range")
    return total


def _unit6_model_cost(left: int, right: int) -> int | None:
    total = left + right
    return None if total > INT64_MAX else total


def _expected_model_cost(
    path: tuple[ArtifactKind, ...], typed: dict[str, TypedArtifact]
) -> int | None:
    base = _provider_shape(path)
    if base in {_OPENAI_OVERFLOW_SHAPE, _JEV_OVERFLOW_SHAPE}:
        return None
    if base in {
        _OPENAI_FAILURE_PATH,
        _OPENAI_INPUT_FAILURE_PATH,
        _LEGACY_OPENAI_FAILURE_PATH,
    }:
        failure = typed[ArtifactKind.OPENAI_FAILURE]
        assert isinstance(failure, FailureArtifact)
        return failure.billed_cost_microdollars
    openai = typed[ArtifactKind.OPENAI_SUCCESS_METADATA]
    assert isinstance(openai, SuccessArtifact)
    if base in {
        _JEV_FAILURE_PATH,
        _JEV_INPUT_FAILURE_PATH,
        _LEGACY_JEV_FAILURE_PATH,
    }:
        failure = typed[ArtifactKind.JEV_FAILURE]
        assert isinstance(failure, FailureArtifact)
        if failure.billed_cost_microdollars is None:
            return None
        return _add_model_costs(
            openai.billed_cost_microdollars, failure.billed_cost_microdollars
        )
    jev = typed[ArtifactKind.JEV_SUCCESS_METADATA]
    assert isinstance(jev, SuccessArtifact)
    if _base_path(path) in _COST_OVERFLOW_BASE_PATHS:
        return _unit6_model_cost(
            openai.billed_cost_microdollars, jev.billed_cost_microdollars
        )
    return _add_model_costs(
        openai.billed_cost_microdollars, jev.billed_cost_microdollars
    )


def _validate_success_terminal(
    result: ObservationResult,
    path: tuple[ArtifactKind, ...],
    typed: dict[str, TypedArtifact],
    *,
    fail: Callable[[str], None],
) -> None:
    if path not in {
        _SUCCESS_PATH,
        _LEGACY_SUCCESS_PATH,
        *_UNIT6_EXECUTION_PATHS,
        *_V3_EXECUTION_PATHS,
    }:
        return
    if result.deterministic.model_cost_microdollars != 0:
        fail("deterministic arm model cost must be zero")
    expected = _expected_model_cost(path, typed)
    if expected is None:
        if (
            result.ai.disposition != "COST_OVERFLOW"
            or result.ai.model_cost_microdollars is not None
            or result.ai.economic_pnl_microdollars is not None
        ):
            fail("terminal AI arm must disclose cumulative cost overflow")
        return
    if result.ai.model_cost_microdollars != expected:
        fail("terminal AI model cost does not match provider success metadata")


def _validate_failure_terminal(
    result: ObservationResult,
    path: tuple[ArtifactKind, ...],
    typed: dict[str, TypedArtifact],
    *,
    fail: Callable[[str], None],
) -> None:
    ai = result.ai
    if path not in _FAILURE_PATHS:
        return
    try:
        expected: int | None = _expected_model_cost(path, typed)
    except ValueError:
        if ai.disposition != "COST_OVERFLOW":
            raise
        expected = None
    if expected is None:
        failure_kind = (
            ArtifactKind.OPENAI_FAILURE
            if ArtifactKind.OPENAI_FAILURE in typed
            else ArtifactKind.JEV_FAILURE
        )
        failure = typed[failure_kind]
        assert isinstance(failure, FailureArtifact)
        expected_disposition = (
            "UNKNOWN_IN_FLIGHT"
            if failure.code in {"TIMEOUT", "PROVIDER_ERROR", "UNKNOWN_IN_FLIGHT"}
            else "MODEL_FAILURE"
        )
        if (
            ai.disposition != expected_disposition
            or ai.model_cost_microdollars is not None
            or ai.economic_pnl_microdollars is not None
        ):
            fail("terminal AI arm must preserve unavailable provider cost")
        return
    if (
        ai.disposition != "MODEL_FAILURE"
        or ai.signal_probability_micros is not None
        or ai.signal_action is not None
        or ai.forecast_probability_micros is not None
        or ai.quantity != 0
        or ai.trading_pnl_microdollars != 0
        or ai.model_cost_microdollars != expected
        or ai.economic_pnl_microdollars != -expected
    ):
        fail("terminal AI arm does not match provider failure outcome")


def _validate_late_terminal(
    result: ObservationResult,
    path: tuple[ArtifactKind, ...],
    typed: dict[str, TypedArtifact],
    *,
    fail: Callable[[str], None],
) -> None:
    if path not in _LATE_PATHS:
        return
    unavailable = typed.get(ArtifactKind.BOOK_UNAVAILABLE)
    frozen = typed.get(ArtifactKind.DECISION_FROZEN)
    if not isinstance(unavailable, BookUnavailableArtifact) or not isinstance(
        frozen, DecisionFrozenArtifact
    ):
        fail("late path requires typed book-unavailable and decision barriers")
        return
    try:
        expected_cost: int | None = _expected_model_cost(path, typed)
    except ValueError:
        if result.ai.disposition != "COST_OVERFLOW":
            raise
        expected_cost = None
    expected_disposition = (
        "UNKNOWN_IN_FLIGHT"
        if unavailable.reason == "UNKNOWN_IN_FLIGHT"
        else "MODEL_FAILURE"
        if unavailable.reason == "MODEL_FAILURE"
        else "COST_OVERFLOW"
        if expected_cost is None
        else "BOOK_FAILURE"
    )
    if (
        unavailable.terminal_model_at != frozen.frozen_at
        or (
            unavailable.reason == "STALE_PRECHECK"
            and unavailable.terminal_model_at < unavailable.planned_retrieved_at
        )
        or (
            unavailable.reason
            not in {
                "STALE_PRECHECK",
                "COST_OVERFLOW",
                "MODEL_FAILURE",
                "UNKNOWN_IN_FLIGHT",
            }
            and unavailable.terminal_model_at >= unavailable.planned_retrieved_at
        )
        or result.execution_book_sha256 is not None
        or result.planned_execution_book_sha256 != unavailable.planned_source_sha256
        or result.baseline_probability_micros is not None
        or result.baseline_brier_micros is not None
        or result.ai.disposition != expected_disposition
        or result.deterministic.disposition != "BOOK_FAILURE"
        or any(
            arm.quantity != 0 or arm.trading_pnl_microdollars != 0
            for arm in (result.ai, result.deterministic)
        )
        or result.deterministic.model_cost_microdollars != 0
        or result.deterministic.economic_pnl_microdollars != 0
    ):
        fail("terminal arms do not match unavailable execution book")
    expected_economic = -expected_cost if expected_cost is not None else None
    if (
        result.ai.model_cost_microdollars != expected_cost
        or result.ai.economic_pnl_microdollars != expected_economic
    ):
        fail("late terminal AI arm does not match incurred provider costs")
    decision = typed.get(ArtifactKind.JEV_DECISION)
    expected_signal = (
        (decision.p_yes_micros, decision.action)
        if isinstance(decision, JevDecision)
        else (None, None)
    )
    if result.ai.disposition not in {
        "MODEL_FAILURE",
        "COST_OVERFLOW",
        "UNKNOWN_IN_FLIGHT",
    } and (
        (
            result.ai.signal_probability_micros,
            result.ai.signal_action,
        )
        != expected_signal
        or result.ai.forecast_probability_micros != expected_signal[0]
    ):
        fail("late terminal forecast does not match available model decision")
    if any(
        value is not None
        for value in (
            result.deterministic.signal_probability_micros,
            result.deterministic.signal_action,
            result.deterministic.forecast_probability_micros,
        )
    ):
        fail("late deterministic arm cannot infer a forecast without a book")


class StoreError(Exception):
    """Base class for observation-store failures."""


class StoreSecurityError(StoreError):
    """The output root or a journal violates the private-file boundary."""


class StoreCorruptError(StoreError):
    """Persisted journal or artifact state cannot be replayed safely."""


class StoreBusyError(StoreError):
    """Another pass held the exclusive observe lock for the whole bounded wait."""


class StoreConflictError(StoreError):
    """An immutable identity already names different canonical bytes."""


class ArtifactEnvelope(UtcModel):
    """Canonical reference to one exact, verified artifact blob."""

    kind: Label
    sha256: Sha256
    byte_size: ByteSize
    storage_relpath: str
    source_uri_label: Label
    retrieved_at: datetime
    opportunity_id: Sha256
    observation_id: Sha256
    predecessor_stage_sha256: Sha256 | None

    @field_validator("retrieved_at", mode="after")
    @classmethod
    def require_utc_exactly(cls, value: datetime) -> datetime:
        if value.utcoffset() != timedelta(0):
            raise ValueError("retrieval timestamp must use UTC")
        return value

    @model_validator(mode="after")
    def bind_storage_path(self) -> Self:
        expected = f"{self.sha256[:2]}/{self.sha256[2:4]}/{self.sha256}"
        if self.storage_relpath != expected:
            raise ValueError("storage path must be the canonical blob path")
        return self

    def blob_ref(self) -> BlobRef:
        return BlobRef(self.sha256, self.byte_size, self.storage_relpath)


@dataclass(frozen=True, slots=True)
class ArtifactToFreeze:
    """Exact bytes and non-secret provenance needed to freeze one stage."""

    kind: str
    payload: bytes
    source_uri_label: str
    retrieved_at: datetime
    predecessor_stage_sha256: str | None

    def __post_init__(self) -> None:
        if type(self.kind) is not str or _LABEL_RE.fullmatch(self.kind) is None:
            raise ValueError("artifact kind must be a safe label")
        if type(self.payload) is not bytes:
            raise TypeError("artifact payload must be exact bytes")
        if (
            type(self.source_uri_label) is not str
            or _LABEL_RE.fullmatch(self.source_uri_label) is None
        ):
            raise ValueError("source URI label must be a safe non-URL label")
        if type(self.retrieved_at) is not datetime or (
            self.retrieved_at.tzinfo is None
            or self.retrieved_at.utcoffset() != timedelta(0)
        ):
            raise ValueError("artifact retrieval timestamp must be UTC")
        predecessor = self.predecessor_stage_sha256
        if predecessor is not None and (
            type(predecessor) is not str
            or re.fullmatch(r"[0-9a-f]{64}", predecessor) is None
        ):
            raise ValueError("predecessor stage SHA-256 is invalid")


@dataclass(frozen=True, slots=True)
class ObservationReplay:
    result: ObservationResult
    envelopes: dict[str, ArtifactEnvelope]
    artifacts: dict[str, bytes]
    typed_artifacts: dict[str, TypedArtifact]


def _open_output(output_dir: Path, *, lock_operation: int = fcntl.LOCK_SH) -> int:
    path = output_dir.absolute()
    try:
        descriptor = _open_or_create_root(path)
    except BlobSecurityError as error:
        raise StoreSecurityError("output ancestor or directory is not safe") from error
    try:
        _lock(descriptor, lock_operation)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _open_journal(root_fd: int, name: str, *, label: str = "journal") -> int:
    flags = (
        os.O_RDWR
        | os.O_APPEND
        | os.O_CREAT
        | os.O_CLOEXEC
        | os.O_NOFOLLOW
        | os.O_NONBLOCK
    )
    try:
        descriptor = os.open(name, flags, 0o600, dir_fd=root_fd)
    except OSError as error:
        raise StoreSecurityError(f"{label} cannot be opened safely") from error
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_nlink != 1
    ):
        os.close(descriptor)
        raise StoreSecurityError(f"{label} must be a private owner-only regular file")
    return descriptor


def _lock_with_deadline(descriptor: int, *, timeout_seconds: float) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except InterruptedError:
            continue
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise StoreBusyError("observe lock is held by another pass") from None
            time.sleep(0.02)


@dataclass(slots=True)
class _PassScreening:
    screened: set[tuple[ArtifactKind, str]] | None


_pass_screened: ContextVar[_PassScreening | None] = ContextVar(
    "polymarket_pass_screened", default=None
)


@contextmanager
def observation_lock(
    output_dir: str | os.PathLike[str], *, timeout_seconds: float = 3600.0
) -> Iterator[None]:
    """Hold one exclusive descriptor-bound lock for an entire observe pass.

    The lock file lives in the validated private output root, so a symlinked ancestor,
    symlinked or FIFO lock file, foreign owner, extra link, or weak mode fails closed
    before any public or provider request. Waiting for another pass is bounded; closing
    the descriptor releases the lock.
    """

    root_fd = _open_output(Path(output_dir))
    try:
        lock_fd = _open_journal(root_fd, "observe.lock", label="observe lock")
        try:
            _lock_with_deadline(lock_fd, timeout_seconds=timeout_seconds)
            screening = _PassScreening(set())
            token = _pass_screened.set(screening)
            try:
                yield
            finally:
                # Copied contexts share the object, not the reset operation.
                screening.screened = None
                _pass_screened.reset(token)
        finally:
            os.close(lock_fd)
    finally:
        os.close(root_fd)


def _lock(descriptor: int, operation: int) -> None:
    while True:
        try:
            fcntl.flock(descriptor, operation)
            return
        except InterruptedError:
            continue


def _read_journal_bytes(descriptor: int, *, label: str) -> bytes:
    metadata = os.fstat(descriptor)
    if metadata.st_size > _MAX_JOURNAL_BYTES:
        raise StoreCorruptError(f"{label} exceeds maximum size")
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = metadata.st_size
    while remaining:
        try:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
        except InterruptedError:
            continue
        if not chunk:
            raise StoreCorruptError(f"{label} changed while locked")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _journal_lines(raw: bytes, *, label: str) -> list[bytes]:
    if raw and not raw.endswith(b"\n"):
        raise StoreCorruptError(f"{label} has a truncated tail")
    lines = raw.split(b"\n")
    if lines:
        lines.pop()
    if any(
        not line or b"\r" in line or len(line) + 1 > _MAX_LINE_BYTES for line in lines
    ):
        raise StoreCorruptError(f"{label} contains an invalid line")
    return lines


def _read_journal(descriptor: int, *, label: str) -> list[bytes]:
    return _journal_lines(_read_journal_bytes(descriptor, label=label), label=label)


def _complete_prefix(raw: bytes, *, label: str) -> tuple[bytes, int]:
    if not raw or raw.endswith(b"\n"):
        return raw, 0
    boundary = raw.rfind(b"\n") + 1
    complete = raw[:boundary]
    _journal_lines(complete, label=label)
    return complete, len(raw) - boundary


def _truncate_durable(
    descriptor: int, root_fd: int, *, complete: bytes, original: bytes
) -> None:
    try:
        os.ftruncate(descriptor, len(complete))
        os.fsync(descriptor)
        os.fsync(root_fd)
    except BaseException:
        try:
            os.ftruncate(descriptor, len(complete))
            os.lseek(descriptor, 0, os.SEEK_END)
            _append_raw(descriptor, original[len(complete) :])
            os.fsync(descriptor)
            os.fsync(root_fd)
        except BaseException:
            pass
        raise


def _append_raw(descriptor: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        try:
            written = os.write(descriptor, view)
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError(errno.EIO, "journal write made no progress")
        view = view[written:]


def _append_lines(descriptor: int, lines: list[bytes], *, label: str) -> None:
    for line in lines:
        framed = line + b"\n"
        if len(framed) > _MAX_LINE_BYTES:
            raise ValueError(f"{label} line exceeds maximum size")
        view = memoryview(framed)
        while view:
            try:
                written = os.write(descriptor, view)
            except InterruptedError:
                continue
            if written <= 0:
                raise OSError(errno.EIO, "journal write made no progress")
            view = view[written:]
    os.fsync(descriptor)


def _parse_results(
    lines: Iterable[bytes],
) -> dict[str, tuple[ObservationResult, bytes]]:
    parsed: dict[str, tuple[ObservationResult, bytes]] = {}
    for line in lines:
        try:
            result = ObservationResult.model_validate_json(line)
        except (ValueError, TypeError) as error:
            raise StoreCorruptError(
                "result journal contains invalid strict JSON"
            ) from error
        if result.observation_id in parsed:
            raise StoreCorruptError("result journal contains duplicate observation IDs")
        canonical = canonical_json_bytes(result.model_dump(mode="json"))
        if line != canonical:
            raise StoreCorruptError("result journal contains noncanonical JSON")
        _validate_identity(result, corruption=True)
        parsed[result.observation_id] = (result, line)
    return parsed


def _parse_envelopes(lines: Iterable[bytes]) -> list[ArtifactEnvelope]:
    parsed: list[ArtifactEnvelope] = []
    identities: set[tuple[str, str]] = set()
    for line in lines:
        try:
            envelope = ArtifactEnvelope.model_validate_json(line)
        except (ValueError, TypeError) as error:
            raise StoreCorruptError(
                "artifact journal contains invalid strict JSON"
            ) from error
        if line != canonical_json_bytes(envelope.model_dump(mode="json")):
            raise StoreCorruptError("artifact journal contains noncanonical JSON")
        try:
            ArtifactKind(envelope.kind)
        except ValueError as error:
            raise StoreCorruptError(
                "artifact journal contains an unknown stage"
            ) from error
        identity = (envelope.observation_id, envelope.kind)
        if identity in identities:
            raise StoreCorruptError(
                "artifact journal contains duplicate stage identities"
            )
        identities.add(identity)
        parsed.append(envelope)
    return parsed


def _validate_identity(result: ObservationResult, *, corruption: bool) -> None:
    slot = result.model_dump(mode="json")["slot_at"]
    opportunity = hashlib.sha256(
        canonical_json_bytes(
            {
                "policy_version": result.policy_version,
                "market_id": result.market_id,
                "slot_at": slot,
            }
        )
    ).hexdigest()
    observation_identity = {
        "opportunity_id": result.opportunity_id,
        "evidence_sha256": result.evidence_sha256,
        "execution_book_sha256": (
            result.execution_book_sha256 or result.planned_execution_book_sha256
        ),
        "policy_version": result.policy_version,
    }
    observation = hashlib.sha256(canonical_json_bytes(observation_identity)).hexdigest()
    if opportunity != result.opportunity_id or observation != result.observation_id:
        error = "persisted observation identity is invalid"
        if corruption:
            raise StoreCorruptError(error)
        raise ValueError(error)


def _verified_identity(result: ObservationResult) -> tuple[ObservationResult, bytes]:
    canonical = canonical_json_bytes(result.model_dump(mode="json"))
    verified = ObservationResult.model_validate_json(canonical)
    _validate_identity(verified, corruption=False)
    return verified, canonical


def _screen_payload(
    payload: bytes,
    forbidden_secret_values: tuple[bytes, ...],
    *,
    strict_json: bool = False,
    patterns: bool = True,
    provider_output: bool = False,
) -> None:
    sentinels: list[str] = []
    for value in forbidden_secret_values:
        if type(value) is not bytes or not value:
            raise ValueError("forbidden secret values must be nonempty bytes")
        try:
            sentinels.append(
                unicodedata.normalize("NFKC", value.decode("utf-8")).casefold()
            )
        except UnicodeDecodeError:
            if value in payload:
                raise StoreSecurityError("artifact contains a forbidden secret value")
    try:
        text = unicodedata.normalize("NFKC", payload.decode("utf-8")).casefold()
    except UnicodeDecodeError:
        if strict_json:
            raise StoreSecurityError("structured artifact is not UTF-8") from None
        return
    if (
        patterns
        and (
            _SECRET_PATTERN.search(text)
            or not strict_json
            and _sanitize_public_prose(text) != text
        )
        or any(sentinel in text for sentinel in sentinels)
    ):
        raise StoreSecurityError("artifact contains credential-like data")
    if strict_json:
        try:
            decoded = load_strict_json(payload)
        except (TypeError, ValueError):
            return
        strict_credentials = False
        if provider_output:
            try:
                strict_credentials = _contains_strict_provider_credentials(
                    decoded, forbidden_secret_values
                )
            except (TypeError, ValueError, RecursionError):
                strict_credentials = True
        if (
            _contains_credentials(decoded, tuple(sentinels), patterns=patterns)
            or strict_credentials
            or patterns
            and contains_public_credential_semantics(decoded)
        ):
            raise StoreSecurityError("artifact contains credential-like data")


_PROVIDER_OUTPUT_KINDS = frozenset(
    {
        ArtifactKind.OPENAI_RESPONSE_SUCCESS,
        ArtifactKind.JEV_RESPONSE_SUCCESS,
    }
)
_PUBLIC_RESPONSE_KINDS = frozenset(
    {
        ArtifactKind.PRECHECK_BOOK_RAW,
        ArtifactKind.PRECHECK_BOOK,
        ArtifactKind.EXECUTION_BOOK,
    }
)


def _screen_artifact(
    kind: str,
    payload: bytes,
    forbidden_secret_values: tuple[bytes, ...],
) -> None:
    """Screen one stage before it is durable.

    Exact bytes from unauthenticated public Gamma and CLOB routes are arbitrary public
    data: no credential of ours is ever sent to those hosts, so generic credential
    patterns (which also match benign text) must not let a hostile or unlucky response
    abort a pass before its terminal record. Gamma JSON still rejects structural
    credential fields. Explicit forbidden sentinel values remain enforced, and every
    provider/model stage keeps the full screen.
    """

    public = kind in _PUBLIC_RESPONSE_KINDS
    public_gamma = kind == ArtifactKind.RAW_GAMMA
    _screen_payload(
        payload,
        forbidden_secret_values,
        strict_json=public_gamma or not public,
        patterns=not (public or public_gamma),
        provider_output=kind in _PROVIDER_OUTPUT_KINDS,
    )


def _canonical_stage_hash(envelope: ArtifactEnvelope) -> str:
    return hashlib.sha256(
        canonical_json_bytes(envelope.model_dump(mode="json"))
    ).hexdigest()


def _canonical_model[ModelT: StrictModel](model: ModelT, payload: bytes) -> ModelT:
    if payload != canonical_json_bytes(model.model_dump(mode="json")):
        raise ValueError("artifact must use canonical JSON")
    return model


def _reconstruct_orphan(kind: ArtifactKind, payload: bytes) -> TypedArtifact:
    if kind is ArtifactKind.RUNTIME_CONFIG:
        config = RuntimeConfigArtifact.model_validate_json(payload)
        if payload != canonical_json_bytes(
            config.model_dump(mode="json", exclude_unset=True)
        ):
            raise ValueError("artifact must use canonical JSON")
        return config
    if kind is ArtifactKind.PRECHECK_BOOK_HTTP:
        return _canonical_model(
            PrecheckHttpArtifact.model_validate_json(payload), payload
        )
    if kind in {ArtifactKind.OPENAI_COST_OVERFLOW, ArtifactKind.JEV_COST_OVERFLOW}:
        overflow = _canonical_model(
            CostOverflowArtifact.model_validate_json(payload), payload
        )
        if overflow.provider != (
            "openai" if kind is ArtifactKind.OPENAI_COST_OVERFLOW else "jev"
        ):
            raise ValueError("cost overflow artifact provider does not match stage")
        return overflow
    if kind is ArtifactKind.RAW_GAMMA:
        value = load_strict_json(payload)
        if not isinstance(value, Mapping):
            raise ValueError("Gamma artifact must be a JSON object")
        if "public_poll_failure" in value:
            return _canonical_model(
                PublicPollFailureEnvelope.model_validate_json(payload), payload
            )
        return value
    if kind is ArtifactKind.SANITIZED_EVIDENCE:
        return EvidencePacket.model_validate_json(payload)
    if kind is ArtifactKind.PRECHECK_BOOK_RAW:
        return payload
    if kind is ArtifactKind.CAUSAL_HISTORY:
        try:
            return _canonical_model(
                CausalHistoryArtifact.model_validate_json(payload), payload
            )
        except ValueError:
            return TypeAdapter(list[CausalHistoryPoint]).validate_json(payload)
    if kind is ArtifactKind.PRECHECK_BOOK:
        raise ValueError("precheck book reconstruction requires observation identity")
    if kind is ArtifactKind.RESEARCH_BRIEF:
        return ResearchBrief.model_validate_json(payload)
    if kind is ArtifactKind.JEV_DECISION:
        return JevDecision.model_validate_json(payload)
    if kind is ArtifactKind.DECISION_FROZEN:
        return DecisionFrozenArtifact.model_validate_json(payload)
    if kind is ArtifactKind.BOOK_UNAVAILABLE:
        return BookUnavailableArtifact.model_validate_json(payload)
    if kind is ArtifactKind.ELIGIBILITY_REJECTION:
        return EligibilityRejectionArtifact.model_validate_json(payload)
    if kind is ArtifactKind.PRECHECK_BOOK_FAILURE:
        return PrecheckBookFailureArtifact.model_validate_json(payload)
    if kind is ArtifactKind.EXECUTION_BOOK:
        raise ValueError("execution book reconstruction requires observation identity")
    if kind is ArtifactKind.OPENAI_RESPONSE_SUCCESS:
        response = OpenAIResponse.model_validate_json(payload)
        if (
            response.status != "completed"
            or response.usage is None
            or response.error is not None
            or response.incomplete_details is not None
        ):
            raise ValueError("OpenAI response is not a completed success")
        return response
    if kind is ArtifactKind.OPENAI_SUCCESS_METADATA:
        return _success_artifact(payload, "openai")
    if kind is ArtifactKind.JEV_RESPONSE_SUCCESS:
        return JevResponse.model_validate_json(payload)
    if kind is ArtifactKind.JEV_SUCCESS_METADATA:
        return _success_artifact(payload, "jev")
    if kind is ArtifactKind.OPENAI_FAILURE:
        return _failure_artifact(payload, "openai")
    if kind is ArtifactKind.JEV_FAILURE:
        return _failure_artifact(payload, "jev")
    value = load_strict_json(payload)
    if not isinstance(value, Mapping):
        raise ValueError("request artifact must be a JSON object")
    return value


def _reconstruct_frozen_book(
    kind: ArtifactKind,
    payload: bytes,
    typed: dict[str, TypedArtifact],
    *,
    market_id: str,
    retrieved_at: datetime,
) -> BookSnapshot:
    if kind is ArtifactKind.EXECUTION_BOOK:
        gamma = typed.get(ArtifactKind.RAW_GAMMA)
        if not isinstance(gamma, Mapping):
            raise ValueError("execution book lacks frozen Gamma identity")
        gamma_market, condition_id, yes_token_id, _ = gamma_clob_identity(gamma)
        if gamma_market != market_id:
            raise ValueError(
                "execution book does not belong to the frozen Gamma market"
            )
        book = load_strict_json(payload)
        if (
            not isinstance(book, Mapping)
            or book.get("market") not in (condition_id, market_id)
            or book.get("asset_id") != yes_token_id
        ):
            raise ValueError(
                "execution book does not belong to the frozen Gamma market"
            )
    return reconstruct_book_snapshot(
        payload, market_id=market_id, response_retrieved_at=retrieved_at
    )


def _reconstruct(
    kind: ArtifactKind,
    payload: bytes,
    result: ObservationResult | FixtureIdentity,
    typed: dict[str, TypedArtifact],
    *,
    retrieved_at: datetime,
) -> TypedArtifact:
    try:
        if kind in {ArtifactKind.PRECHECK_BOOK, ArtifactKind.EXECUTION_BOOK}:
            return _reconstruct_frozen_book(
                kind,
                payload,
                typed,
                market_id=result.market_id,
                retrieved_at=retrieved_at,
            )
        return _reconstruct_orphan(kind, payload)
    except (TypeError, ValueError) as error:
        label = "Gamma" if kind is ArtifactKind.RAW_GAMMA else kind.value
        raise ValueError(f"{label} artifact violates its strict contract") from error


def _validate_precheck_http(
    typed: dict[str, TypedArtifact],
    envelope_by_kind: dict[str, ArtifactEnvelope],
    *,
    fail: Callable[[str], None],
) -> None:
    """Recompute one precheck outcome from frozen metadata, exact bytes, and Gamma."""

    http = typed[ArtifactKind.PRECHECK_BOOK_HTTP]
    raw = typed.get(ArtifactKind.PRECHECK_BOOK_RAW)
    evidence = typed.get(ArtifactKind.SANITIZED_EVIDENCE)
    raw_gamma = typed.get(ArtifactKind.RAW_GAMMA)
    http_envelope = envelope_by_kind[ArtifactKind.PRECHECK_BOOK_HTTP]
    if (
        not isinstance(http, PrecheckHttpArtifact)
        or not isinstance(raw, bytes)
        or not isinstance(evidence, EvidencePacket)
        or not isinstance(raw_gamma, Mapping)
    ):
        fail("precheck HTTP metadata lacks its frozen inputs")
        return
    try:
        market_id, condition_id, token_id, _no_token = gamma_clob_identity(raw_gamma)
    except ValueError:
        fail("raw Gamma identity cannot name a CLOB book")
        return
    if (
        evidence.market_id != market_id
        or http.request_token_id != token_id
        or http.attempted_at > evidence.cutoff_at
        or http.response_sha256 != hashlib.sha256(raw).hexdigest()
        or http.response_byte_length != len(raw)
        or http_envelope.retrieved_at != (http.retrieved_at or http.attempted_at)
    ):
        fail("precheck HTTP metadata does not bind the frozen request and bytes")
        return
    if http.status_code is not None and http.transport_reason != (
        derive_precheck_transport_reason(
            status_code=http.status_code,
            content_type=http.content_type,
            truncated=http.response_truncated,
            body=raw,
        )
    ):
        fail("precheck transport reason does not match the frozen response")
        return
    reason, book = derive_precheck_rejection(
        transport_reason=http.transport_reason,
        body=raw,
        market_id=market_id,
        condition_id=condition_id,
        token_id=token_id,
        now=http.retrieved_at or http.attempted_at,
    )
    rejection = typed.get(ArtifactKind.ELIGIBILITY_REJECTION)
    failure = typed.get(ArtifactKind.PRECHECK_BOOK_FAILURE)
    normalized = typed.get(ArtifactKind.PRECHECK_BOOK)
    rejected_reason = (
        rejection.reason
        if isinstance(rejection, EligibilityRejectionArtifact)
        else None
    )
    if failure is not None:
        if (
            not isinstance(failure, PrecheckBookFailureArtifact)
            or reason is None
            or reason in {"WIDE_SPREAD", "LOW_DEPTH"}
            or failure.reason != reason
            or (rejection is not None and rejected_reason != reason)
            or failure.http_sha256 != http_envelope.sha256
            or failure.transport_failure != (http.status_code is None)
            or failure.raw_book_sha256 != http.response_sha256
            or failure.raw_book_byte_length != http.response_byte_length
            or failure.market_id != market_id
            or failure.token_id != token_id
            or failure.request_market_id != market_id
            or failure.request_condition_id != condition_id
            or failure.request_token_id != token_id
            or failure.retrieved_at != (http.retrieved_at or http.attempted_at)
        ):
            fail("precheck failure does not match the recomputed response outcome")
    elif normalized is not None:
        if (
            not isinstance(normalized, BookSnapshot)
            or book is None
            or book != normalized
            or reason not in {None, "WIDE_SPREAD", "LOW_DEPTH"}
            or (rejection is not None and rejected_reason != reason)
            or (rejection is None and reason is not None)
        ):
            fail("precheck book does not match the recomputed response outcome")


def _validate_cost_overflow(
    typed: dict[str, TypedArtifact],
    envelope_by_kind: dict[str, ArtifactEnvelope],
    *,
    fail: Callable[[str], None],
) -> None:
    """Bind each overflow artifact to its request and the frozen configured rates."""

    config = typed.get(ArtifactKind.RUNTIME_CONFIG)
    for provider, kind, request_kind in (
        ("openai", ArtifactKind.OPENAI_COST_OVERFLOW, ArtifactKind.OPENAI_REQUEST),
        ("jev", ArtifactKind.JEV_COST_OVERFLOW, ArtifactKind.JEV_REQUEST),
    ):
        overflow = typed.get(kind)
        if overflow is None:
            continue
        request = envelope_by_kind.get(request_kind)
        if (
            not isinstance(overflow, CostOverflowArtifact)
            or overflow.provider != provider
            or request is None
            or overflow.request_sha256 != request.sha256
            or overflow.retrieved_at != envelope_by_kind[kind].retrieved_at
            or not isinstance(config, RuntimeConfigArtifact)
            or config.provider_rates(provider)
            != (
                overflow.rates.input_microdollars_per_million_tokens,
                overflow.rates.cached_input_microdollars_per_million_tokens,
                overflow.rates.output_microdollars_per_million_tokens,
            )
        ):
            fail(f"{provider} cost overflow does not bind its request and frozen rates")


def _validate_reconstructed_path(
    result: ObservationResult | None,
    typed: dict[str, TypedArtifact],
    path: tuple[ArtifactKind, ...],
    envelopes: list[ArtifactEnvelope],
    *,
    corruption: bool,
    allow_cost_overflow_prefix: bool = False,
) -> None:
    """Validate every semantic binding available in one reviewed path prefix."""

    def fail(message: str) -> None:
        if corruption:
            raise StoreCorruptError(message)
        raise ValueError(message)

    envelope_by_kind = {item.kind: item for item in envelopes}
    config = typed.get(ArtifactKind.RUNTIME_CONFIG)
    legacy_gamma = not isinstance(config, RuntimeConfigArtifact) or (
        config.gamma_contract == "separate-rules-v1"
    )
    evidence = typed.get(ArtifactKind.SANITIZED_EVIDENCE)
    if evidence is not None and not isinstance(evidence, EvidencePacket):
        fail("sanitized evidence artifact type is invalid")
        return
    if isinstance(evidence, EvidencePacket):
        raw = envelope_by_kind.get(ArtifactKind.RAW_GAMMA)
        if raw is not None and evidence.source_sha256 != raw.sha256:
            fail("sanitized evidence does not match frozen source")
        raw_gamma = typed.get(ArtifactKind.RAW_GAMMA)
        if isinstance(raw_gamma, Mapping):
            evidence_value = evidence.model_dump(mode="json")
            try:
                raw_bindings = sanitized_gamma_identity(raw_gamma, legacy=legacy_gamma)
            except ValueError:
                fail("raw Gamma identity cannot be normalized")
                return
            if any(
                evidence_value[field] != value for field, value in raw_bindings.items()
            ):
                fail("sanitized evidence does not match raw Gamma identity")
        if result is not None and (
            evidence.market_id != result.market_id
            or evidence.cutoff_at != result.cutoff_at
            or evidence.source_sha256 != result.evidence_sha256
            or result.slot_at.second
            or result.slot_at.microsecond
        ):
            fail("sanitized evidence does not match observation")

    if config is not None and (
        not isinstance(config, RuntimeConfigArtifact)
        or (result is not None and config.policy_version != result.policy_version)
    ):
        fail("runtime configuration does not match the observation policy")
        return

    if result is not None:
        for kind, field in _RESULT_HASH_KINDS.items():
            envelope = envelope_by_kind.get(kind)
            if envelope is not None and envelope.sha256 != getattr(result, field):
                fail(f"{kind.value} artifact does not match observation hash")
        expected_opportunity_id = hashlib.sha256(
            canonical_json_bytes(
                {
                    "policy_version": result.policy_version,
                    "market_id": result.market_id,
                    "slot_at": result.slot_at.isoformat().replace("+00:00", "Z"),
                }
            )
        ).hexdigest()
        observation_identity = {
            "opportunity_id": result.opportunity_id,
            "evidence_sha256": result.evidence_sha256,
            "execution_book_sha256": (
                result.execution_book_sha256 or result.planned_execution_book_sha256
            ),
            "policy_version": result.policy_version,
        }
        expected_observation_id = hashlib.sha256(
            canonical_json_bytes(observation_identity)
        ).hexdigest()
        if result.opportunity_id != expected_opportunity_id:
            fail("opportunity ID does not match observation identity")
        if result.observation_id != expected_observation_id:
            fail("observation ID does not match frozen evidence and execution book")

    rejection = typed.get(ArtifactKind.ELIGIBILITY_REJECTION)
    if rejection is not None:
        if not isinstance(rejection, EligibilityRejectionArtifact):
            fail("eligibility rejection artifact type is invalid")
            return
        envelope = envelope_by_kind[ArtifactKind.ELIGIBILITY_REJECTION]
        if envelope.retrieved_at != rejection.rejected_at:
            fail("eligibility rejection timestamp does not match artifact receipt")
        raw = envelope_by_kind.get(ArtifactKind.RAW_GAMMA)
        if raw is None or rejection.raw_gamma_sha256 != raw.sha256:
            fail("eligibility rejection does not bind raw Gamma bytes")
            return
        raw_gamma = typed.get(ArtifactKind.RAW_GAMMA)
        if result is not None and rejection.precheck_book_sha256 is None:
            if isinstance(raw_gamma, PublicPollFailureEnvelope):
                if (
                    rejection.market_id != "PUBLIC_DATA"
                    or rejection.reason != raw_gamma.public_poll_failure.reason
                ):
                    fail("public polling failure does not match frozen evidence")
                return
            duplicate_rows: list[Mapping[str, object]] | None = None
            encoded_rows = (
                raw_gamma.get("duplicate_market_data")
                if isinstance(raw_gamma, Mapping)
                else None
            )
            if (
                rejection.reason == "DUPLICATE_MARKET_DATA"
                and isinstance(raw_gamma, Mapping)
                and set(raw_gamma) == {"duplicate_market_data", "market_id"}
                and raw_gamma.get("market_id") == rejection.market_id
                and isinstance(encoded_rows, list)
            ):
                try:
                    decoded = [
                        load_strict_json(base64.b64decode(value, validate=True))
                        for value in encoded_rows
                    ]
                    if all(isinstance(value, Mapping) for value in decoded):
                        duplicate_rows = decoded
                except (TypeError, ValueError):
                    duplicate_rows = None
            if duplicate_rows is not None:
                try:
                    identities = [
                        gamma_clob_identity(value) for value in duplicate_rows
                    ]
                    semantics = [
                        canonical_json_bytes(
                            {
                                "condition_id": identity[1],
                                "evidence": normalize_gamma_identity(
                                    value, legacy=legacy_gamma
                                ),
                                "market_id": identity[0],
                                "no_token_id": identity[3],
                                "yes_token_id": identity[2],
                            }
                        )
                        for value, identity in zip(
                            duplicate_rows, identities, strict=True
                        )
                    ]
                except (TypeError, ValueError):
                    fail("duplicate Gamma rejection rows are invalid")
                    return
                if (
                    len(duplicate_rows) < 2
                    or len({identity[0] for identity in identities}) != 1
                    or identities[0][0] != rejection.market_id
                    or len(set(semantics)) < 2
                ):
                    fail("duplicate Gamma rejection rows do not conflict")
                normalized = normalize_gamma_identity(
                    duplicate_rows[0], legacy=legacy_gamma
                )
                computed_reason: str | None = "DUPLICATE_MARKET_DATA"
            else:
                if not isinstance(raw_gamma, Mapping):
                    fail("frozen Gamma rejection input is invalid")
                    return
                try:
                    normalized = normalize_gamma_identity(
                        raw_gamma, legacy=legacy_gamma
                    )
                    expected_reason = gamma_eligibility_reason(
                        raw_gamma, cutoff=result.cutoff_at, legacy=legacy_gamma
                    )
                except (TypeError, ValueError):
                    if rejection.reason != "MALFORMED_MARKET":
                        fail("eligibility rejection reason does not match frozen Gamma")
                        return
                else:
                    computed_reason = expected_reason
                    if expected_reason is None:
                        try:
                            sanitized = sanitized_gamma_identity(
                                raw_gamma, legacy=legacy_gamma
                            )
                            if contains_public_credential_semantics(sanitized):
                                raise ValueError("residual credential semantics")
                            tags = sanitized["tags"]
                            if not isinstance(tags, list):
                                raise ValueError("sanitized Gamma tags are invalid")
                            EvidencePacket(
                                market_id=str(sanitized["market_id"]),
                                question=str(sanitized["question"]),
                                description=str(sanitized["description"]),
                                rules=str(sanitized["rules"]),
                                category=str(sanitized["category"]),
                                tags=[str(tag) for tag in tags],
                                resolution_source_text=str(
                                    sanitized["resolution_source_text"]
                                ),
                                closes_at=normalize_gamma_utc(raw_gamma.get("endDate")),
                                retrieved_at=min(raw.retrieved_at, result.cutoff_at),
                                cutoff_at=result.cutoff_at,
                                source_sha256=raw.sha256,
                            )
                        except (TypeError, ValueError):
                            computed_reason = "MALFORMED_MARKET"
                    if (
                        normalized["market_id"] != rejection.market_id
                        or computed_reason != rejection.reason
                    ):
                        fail("eligibility rejection reason does not match frozen Gamma")
            if duplicate_rows is not None and computed_reason != rejection.reason:
                fail("eligibility rejection reason does not match frozen Gamma")
        precheck_raw = typed.get(ArtifactKind.PRECHECK_BOOK_RAW)
        precheck_raw_envelope = envelope_by_kind.get(ArtifactKind.PRECHECK_BOOK_RAW)
        precheck_rejection = typed.get(ArtifactKind.PRECHECK_BOOK)
        precheck_failure = typed.get(ArtifactKind.PRECHECK_BOOK_FAILURE)
        precheck_envelope = envelope_by_kind.get(ArtifactKind.PRECHECK_BOOK)
        if precheck_raw is not None and not isinstance(precheck_raw, bytes):
            fail("precheck raw artifact type is invalid")
            return
        if precheck_raw_envelope is not None and (
            not isinstance(precheck_raw, bytes)
            or precheck_raw_envelope.sha256 != hashlib.sha256(precheck_raw).hexdigest()
            or precheck_raw_envelope.byte_size != len(precheck_raw)
        ):
            fail("precheck raw artifact metadata is invalid")
        if (
            precheck_envelope is not None
            and precheck_raw_envelope is not None
            and (
                precheck_envelope.sha256 != precheck_raw_envelope.sha256
                or precheck_envelope.byte_size != precheck_raw_envelope.byte_size
            )
        ):
            fail("normalized precheck book does not bind exact raw bytes")
        frozen_precheck_sha = (
            precheck_raw_envelope.sha256
            if precheck_raw_envelope is not None
            else precheck_envelope.sha256
            if precheck_envelope is not None
            else precheck_failure.raw_book_sha256
            if isinstance(precheck_failure, PrecheckBookFailureArtifact)
            else None
        )
        if rejection.precheck_book_sha256 != frozen_precheck_sha:
            fail("eligibility rejection does not bind its precheck book")
        if precheck_failure is not None and (
            not isinstance(precheck_failure, PrecheckBookFailureArtifact)
            or precheck_failure.market_id != rejection.market_id
            or precheck_failure.raw_book_sha256 != rejection.precheck_book_sha256
            or (
                precheck_failure.request_market_id is not None
                and precheck_failure.request_market_id != rejection.market_id
            )
            or (
                precheck_failure.request_token_id is not None
                and precheck_failure.request_token_id != precheck_failure.token_id
            )
            or (
                precheck_raw_envelope is not None
                and (
                    precheck_failure.raw_book_sha256 != precheck_raw_envelope.sha256
                    or precheck_failure.raw_book_byte_length
                    != precheck_raw_envelope.byte_size
                )
            )
        ):
            fail("precheck failure metadata does not bind rejection")
        if (
            isinstance(precheck_failure, PrecheckBookFailureArtifact)
            and isinstance(precheck_raw, bytes)
            and ArtifactKind.PRECHECK_BOOK_HTTP not in typed
        ):
            if precheck_failure.transport_failure:
                if precheck_raw or precheck_failure.reason not in {
                    "PRECHECK_TIMEOUT",
                    "BOOK_UNAVAILABLE",
                }:
                    fail("transport precheck failure is not canonical")
            else:
                try:
                    raw_value = load_strict_json(precheck_raw)
                    _book_snapshot(
                        precheck_raw,
                        raw_value,
                        expected_market_id=precheck_failure.request_market_id
                        or precheck_failure.market_id,
                        expected_condition_id=precheck_failure.request_condition_id
                        or precheck_failure.request_market_id
                        or precheck_failure.market_id,
                        expected_token_id=precheck_failure.request_token_id
                        or precheck_failure.token_id,
                        now=precheck_failure.retrieved_at,
                    )
                except (TypeError, ValueError) as error:
                    replay_reason = _reason(error)
                else:
                    replay_reason = "VALID_BOOK"
                if replay_reason != precheck_failure.reason:
                    fail("precheck failure reason does not match exact raw bytes")
        if precheck_rejection is not None and not isinstance(
            precheck_rejection, BookSnapshot
        ):
            fail("eligibility precheck book is invalid")
        if (
            isinstance(precheck_rejection, BookSnapshot)
            and precheck_eligibility_reason(precheck_rejection) != rejection.reason
        ):
            fail("eligibility rejection reason does not match the precheck book")
        if result is not None and (
            result.market_id != rejection.market_id
            or result.evidence_sha256 != rejection.raw_gamma_sha256
            or result.observed_at < rejection.rejected_at
            or any(
                arm.disposition != "INELIGIBLE"
                or arm.quantity != 0
                or arm.trading_pnl_microdollars != 0
                or arm.economic_pnl_microdollars != 0
                or arm.model_cost_microdollars != 0
                or arm.initial_cash_microdollars != arm.final_cash_microdollars
                or arm.forecast_status != "UNAVAILABLE"
                for arm in (result.ai, result.deterministic)
            )
        ):
            fail("terminal result does not match eligibility rejection")

    if ArtifactKind.PRECHECK_BOOK_HTTP in typed:
        _validate_precheck_http(typed, envelope_by_kind, fail=fail)
    precheck_book = typed.get(ArtifactKind.PRECHECK_BOOK)
    causal_history = typed.get(ArtifactKind.CAUSAL_HISTORY)
    if precheck_book is not None or causal_history is not None:
        precheck_envelope = envelope_by_kind.get(ArtifactKind.PRECHECK_BOOK)
        valid_history = path in (_REJECTION_PATHS | _LEGACY_UNIT6_REJECTION_PATHS)
        if (
            isinstance(causal_history, CausalHistoryArtifact)
            and isinstance(evidence, EvidencePacket)
            and isinstance(precheck_book, BookSnapshot)
        ):
            try:
                raw_books = [
                    base64.b64decode(value, validate=True)
                    for value in causal_history.raw_books_b64
                ]
                history_books = [
                    reconstruct_book_snapshot(
                        raw,
                        market_id=evidence.market_id,
                        response_retrieved_at=retrieved_at,
                    )
                    for raw, retrieved_at in zip(
                        raw_books, causal_history.response_retrieved_at, strict=True
                    )
                ]
            except (TypeError, ValueError):
                history_books = []
            valid_history = (
                isinstance(evidence, EvidencePacket)
                and len(history_books) == 2
                and all(
                    book.token_id == precheck_book.token_id for book in history_books
                )
                and history_books[0] == precheck_book
                and all(
                    point.observed_at < evidence.cutoff_at
                    and point.midpoint_micros
                    == (book.bids[0].price_micros + book.asks[0].price_micros) // 2
                    for point, book in zip(
                        causal_history.points, history_books, strict=True
                    )
                )
            )
        elif isinstance(causal_history, list):
            valid_history = (
                all(isinstance(item, CausalHistoryPoint) for item in causal_history)
                and isinstance(precheck_book, BookSnapshot)
                and isinstance(evidence, EvidencePacket)
                and causal_history
                == (
                    [
                        CausalHistoryPoint(
                            midpoint_micros=(
                                precheck_book.bids[0].price_micros
                                + precheck_book.asks[0].price_micros
                            )
                            // 2,
                            observed_at=precheck_book.retrieved_at,
                        )
                    ]
                    if precheck_book.retrieved_at < evidence.cutoff_at
                    else []
                )
            )
        if (
            not isinstance(precheck_book, BookSnapshot)
            or precheck_envelope is None
            or precheck_book.source_sha256 != precheck_envelope.sha256
            or (precheck_book.response_retrieved_at or precheck_book.retrieved_at)
            != precheck_envelope.retrieved_at
            or (
                isinstance(evidence, EvidencePacket)
                and (
                    precheck_book.market_id != evidence.market_id
                    or precheck_book.retrieved_at > evidence.cutoff_at
                )
            )
            or not valid_history
        ):
            fail("precheck book and causal history are not exactly bound")
        if (
            rejection is None
            and isinstance(precheck_book, BookSnapshot)
            and precheck_eligibility_reason(precheck_book) is not None
        ):
            fail("precheck book is not eligible for model access")

    execution_book = typed.get(ArtifactKind.EXECUTION_BOOK)
    if execution_book is not None:
        if not isinstance(execution_book, BookSnapshot):
            fail("execution book artifact type is invalid")
            return
        envelope = envelope_by_kind.get(ArtifactKind.EXECUTION_BOOK)
        frozen = typed.get(ArtifactKind.DECISION_FROZEN)
        if (
            envelope is None
            or not isinstance(frozen, DecisionFrozenArtifact)
            or execution_book.source_sha256 != envelope.sha256
            or (execution_book.response_retrieved_at or execution_book.retrieved_at)
            != envelope.retrieved_at
            or (execution_book.response_retrieved_at or execution_book.retrieved_at)
            <= frozen.frozen_at
            or (
                result is not None
                and (
                    execution_book.market_id != result.market_id
                    or result.execution_book_sha256 != envelope.sha256
                    or result.observed_at
                    < (
                        execution_book.response_retrieved_at
                        or execution_book.retrieved_at
                    )
                )
            )
        ):
            fail("execution book does not bind result identity and chronology")

    openai_request = typed.get(ArtifactKind.OPENAI_REQUEST)
    changed_input_failure = any(
        isinstance(value, FailureArtifact)
        and value.code in {"INPUT_ERROR", "INPUT_CHANGED", "UNKNOWN_IN_FLIGHT"}
        for value in (
            typed.get(ArtifactKind.OPENAI_FAILURE),
            typed.get(ArtifactKind.JEV_FAILURE),
        )
    )
    if (
        isinstance(evidence, EvidencePacket)
        and openai_request is not None
        and not changed_input_failure
        and all(
            openai_request
            != load_strict_json(
                build_openai_request(evidence, OPENAI_MODEL_ID, bounded_live=mode)
            )
            for mode in (False, True)
        )
    ):
        fail("OpenAI request does not match evidence")

    _validate_success_provenance(typed, envelopes, fail=fail)

    base_path = _provider_shape(path)
    if (
        base_path
        in {
            _OPENAI_FAILURE_PATH,
            _OPENAI_INPUT_FAILURE_PATH,
            _LEGACY_OPENAI_FAILURE_PATH,
        }
        and ArtifactKind.OPENAI_FAILURE in typed
    ):
        _validate_failure_provenance(path, typed, fail=fail)
        if result is not None and path not in _LATE_PATHS:
            _validate_failure_terminal(result, base_path, typed, fail=fail)

    brief = typed.get(ArtifactKind.RESEARCH_BRIEF)
    openai_response = typed.get(ArtifactKind.OPENAI_RESPONSE_SUCCESS)
    if brief is not None and not isinstance(brief, ResearchBrief):
        fail("research brief artifact type is invalid")
        return
    if openai_response is not None and not isinstance(openai_response, OpenAIResponse):
        fail("OpenAI success artifact type is invalid")
        return
    if isinstance(openai_response, OpenAIResponse) and is_bounded_openai_request(
        openai_request
    ):
        try:
            validate_bounded_openai_response(openai_response)
        except ValueError as error:
            fail(str(error))
    if isinstance(brief, ResearchBrief):
        if (
            isinstance(evidence, EvidencePacket)
            and not changed_input_failure
            and brief.evidence_sha256 != evidence.source_sha256
        ):
            fail("research brief does not match frozen evidence")
        if (
            result is not None
            and not changed_input_failure
            and brief.evidence_sha256 != result.evidence_sha256
        ):
            fail("research brief does not match observation evidence")
        if (
            isinstance(openai_response, OpenAIResponse)
            and openai_response_brief(openai_response) != brief
        ):
            fail("OpenAI response does not match research brief")

    jev_request = typed.get(ArtifactKind.JEV_REQUEST)
    if (
        isinstance(brief, ResearchBrief)
        and isinstance(evidence, EvidencePacket)
        and jev_request is not None
        and not changed_input_failure
        and jev_request
        != load_strict_json(build_jev_request(brief, evidence, JEV_MODEL_ID))
    ):
        fail("Jev request does not match evidence and brief")

    if (
        base_path
        in {
            _JEV_FAILURE_PATH,
            _JEV_INPUT_FAILURE_PATH,
            _LEGACY_JEV_FAILURE_PATH,
        }
        and ArtifactKind.JEV_FAILURE in typed
    ):
        _validate_failure_provenance(path, typed, fail=fail)
        try:
            _expected_model_cost(path, typed)
        except ValueError as error:
            frozen_overflow = typed.get(ArtifactKind.DECISION_FROZEN)
            terminal_overflow = (
                result is not None and result.ai.disposition == "COST_OVERFLOW"
            ) or (
                isinstance(frozen_overflow, DecisionFrozenArtifact)
                and frozen_overflow.terminal_model_state == "COST_OVERFLOW"
            )
            if not (terminal_overflow or allow_cost_overflow_prefix):
                fail(str(error))
        if result is not None and path not in _LATE_PATHS:
            _validate_failure_terminal(result, base_path, typed, fail=fail)

    decision = typed.get(ArtifactKind.JEV_DECISION)
    jev_response = typed.get(ArtifactKind.JEV_RESPONSE_SUCCESS)
    if decision is not None and not isinstance(decision, JevDecision):
        fail("Jev decision artifact type is invalid")
        return
    if jev_response is not None and not isinstance(jev_response, JevResponse):
        fail("Jev success artifact type is invalid")
        return
    if isinstance(decision, JevDecision) and isinstance(jev_response, JevResponse):
        try:
            mapped = jev_response_decision(
                jev_response,
                normalize_confidence=isinstance(config, RuntimeConfigArtifact)
                and config.jev_confidence == "distribution-v2",
            )
        except ValueError:
            fail("Jev response does not match decision")
            return
        if mapped != decision:
            fail("Jev response does not match decision")
        if result is not None and (
            result.ai.disposition != "COST_OVERFLOW"
            and (
                result.ai.signal_probability_micros != decision.p_yes_micros
                or result.ai.forecast_probability_micros != decision.p_yes_micros
                or result.ai.signal_action != decision.action
            )
        ):
            fail("terminal AI signal does not match frozen Jev decision")

    _validate_cost_overflow(typed, envelope_by_kind, fail=fail)
    frozen = typed.get(ArtifactKind.DECISION_FROZEN)
    if frozen is not None:
        if not isinstance(frozen, DecisionFrozenArtifact):
            fail("decision frozen artifact type is invalid")
            return
        if (
            frozen.opportunity_id != envelopes[0].opportunity_id
            or frozen.observation_id != envelopes[0].observation_id
        ):
            fail("decision frozen artifact identity is inconsistent")
        frozen_envelope = envelope_by_kind.get(ArtifactKind.DECISION_FROZEN)
        terminal_envelope = envelope_by_kind.get(ArtifactKind.DECISION_FROZEN)
        prior_terminal_envelope = envelopes[
            path.index(ArtifactKind.DECISION_FROZEN) - 1
        ]
        if (
            frozen_envelope is None
            or frozen.frozen_at != frozen_envelope.retrieved_at
            or frozen_envelope is not terminal_envelope
            or frozen.frozen_at < prior_terminal_envelope.retrieved_at
        ):
            fail("decision frozen timestamp is inconsistent")
        request_envelope = envelope_by_kind.get(ArtifactKind.OPENAI_REQUEST)
        expected_openai_request = (
            request_envelope.sha256
            if request_envelope is not None
            else hashlib.sha256(b"").hexdigest()
        )
        if frozen.openai_request_sha256 != expected_openai_request:
            fail("decision frozen artifact does not bind OpenAI request")
        openai_response_envelope = envelope_by_kind.get(
            ArtifactKind.OPENAI_RESPONSE_SUCCESS
        )
        openai_overflow = typed.get(ArtifactKind.OPENAI_COST_OVERFLOW)
        jev_overflow = typed.get(ArtifactKind.JEV_COST_OVERFLOW)
        openai_failure_response = (
            openai_failure.response_sha256
            if isinstance(
                openai_failure := typed.get(ArtifactKind.OPENAI_FAILURE),
                FailureArtifact,
            )
            else openai_overflow.response_sha256
            if isinstance(openai_overflow, CostOverflowArtifact)
            else None
        )
        expected_openai_response = (
            openai_response_envelope.sha256
            if openai_response_envelope
            else openai_failure_response
        )
        if frozen.openai_response_sha256 != expected_openai_response:
            fail("decision frozen artifact does not bind OpenAI response")
        jev_request_envelope = envelope_by_kind.get(ArtifactKind.JEV_REQUEST)
        jev_failure_artifact = typed.get(ArtifactKind.JEV_FAILURE)
        expected_jev_request = (
            jev_request_envelope.sha256
            if jev_request_envelope is not None
            else hashlib.sha256(b"").hexdigest()
            if isinstance(jev_failure_artifact, FailureArtifact)
            and jev_failure_artifact.code == "INPUT_ERROR"
            else None
        )
        if frozen.jev_request_sha256 != expected_jev_request:
            fail("decision frozen artifact does not bind Jev request")
        jev_response_envelope = envelope_by_kind.get(ArtifactKind.JEV_RESPONSE_SUCCESS)
        jev_failure_response = (
            jev_failure.response_sha256
            if isinstance(
                jev_failure := typed.get(ArtifactKind.JEV_FAILURE), FailureArtifact
            )
            else jev_overflow.response_sha256
            if isinstance(jev_overflow, CostOverflowArtifact)
            else None
        )
        expected_jev_response = (
            jev_response_envelope.sha256
            if jev_response_envelope
            else jev_failure_response
        )
        if frozen.jev_response_sha256 != expected_jev_response:
            fail("decision frozen artifact does not bind Jev response")
        decision_envelope = envelope_by_kind.get(ArtifactKind.JEV_DECISION)
        if frozen.jev_decision_sha256 != (
            decision_envelope.sha256 if decision_envelope else None
        ):
            fail("decision frozen artifact does not bind the Jev decision")
        openai_metadata = typed.get(ArtifactKind.OPENAI_SUCCESS_METADATA)
        openai_failure = typed.get(ArtifactKind.OPENAI_FAILURE)
        openai_cost: int | None = (
            None
            if openai_overflow is not None
            else openai_metadata.billed_cost_microdollars
            if isinstance(openai_metadata, SuccessArtifact)
            else openai_failure.billed_cost_microdollars
            if isinstance(openai_failure, FailureArtifact)
            else 0
        )
        jev_metadata = typed.get(ArtifactKind.JEV_SUCCESS_METADATA)
        jev_failure = typed.get(ArtifactKind.JEV_FAILURE)
        jev_cost: int | None = (
            None
            if jev_overflow is not None
            else jev_metadata.billed_cost_microdollars
            if isinstance(jev_metadata, SuccessArtifact)
            else jev_failure.billed_cost_microdollars
            if isinstance(jev_failure, FailureArtifact)
            else 0
        )
        total_cost = (
            openai_cost + jev_cost
            if openai_cost is not None and jev_cost is not None
            else None
        )
        cost_overflow = (
            openai_overflow is not None
            or jev_overflow is not None
            or total_cost is None
            and (
                isinstance(openai_failure, FailureArtifact)
                and openai_failure.billed_cost_microdollars is not None
                or isinstance(jev_failure, FailureArtifact)
                and jev_failure.billed_cost_microdollars is not None
            )
            or total_cost is not None
            and total_cost > INT64_MAX
            and _base_path(path) in _COST_OVERFLOW_BASE_PATHS
        )
        expected_state = (
            "COST_OVERFLOW"
            if cost_overflow
            else "OPENAI_FAILURE"
            if ArtifactKind.OPENAI_FAILURE in typed
            else "JEV_FAILURE"
            if ArtifactKind.JEV_FAILURE in typed
            else "JEV_SUCCESS"
        )
        expected_failure_code = (
            openai_failure.code
            if isinstance(openai_failure, FailureArtifact)
            else jev_failure.code
            if isinstance(jev_failure, FailureArtifact)
            else None
        )
        if (
            frozen.terminal_model_state != expected_state
            or frozen.failure_code != expected_failure_code
            or frozen.openai_cost_microdollars != openai_cost
            or frozen.jev_cost_microdollars != jev_cost
        ):
            fail(
                "decision frozen artifact terminal state, failure code, or costs "
                "are inconsistent"
            )

    success_metadata_complete = all(
        kind in typed
        for kind in (
            ArtifactKind.OPENAI_SUCCESS_METADATA,
            ArtifactKind.JEV_SUCCESS_METADATA,
        )
    )
    if success_metadata_complete:
        try:
            _expected_model_cost(_SUCCESS_PATH, typed)
        except ValueError as error:
            frozen_overflow = typed.get(ArtifactKind.DECISION_FROZEN)
            terminal_overflow = (
                result is not None
                and result.ai.disposition == "COST_OVERFLOW"
                and path in _LATE_PATHS
            ) or (
                isinstance(frozen_overflow, DecisionFrozenArtifact)
                and frozen_overflow.terminal_model_state == "COST_OVERFLOW"
            )
            if not (terminal_overflow or allow_cost_overflow_prefix):
                fail(str(error))
    if (
        path
        in {
            _SUCCESS_PATH,
            _LEGACY_SUCCESS_PATH,
            *_UNIT6_EXECUTION_PATHS,
            *_V3_EXECUTION_PATHS,
        }
        and result is not None
    ):
        _validate_success_terminal(result, path, typed, fail=fail)
    if result is not None:
        _validate_late_terminal(result, path, typed, fail=fail)


def _prepare(
    result: ObservationResult,
    artifact_refs: Iterable[ArtifactToFreeze],
    forbidden_secret_values: tuple[bytes, ...],
) -> tuple[list[ArtifactToFreeze], list[ArtifactEnvelope], dict[str, TypedArtifact]]:
    artifacts = list(artifact_refs)
    if any(type(item) is not ArtifactToFreeze for item in artifacts):
        raise TypeError("artifact references must be ArtifactToFreeze values")
    path = _stage_path_for_result(result, tuple(item.kind for item in artifacts))
    envelopes: list[ArtifactEnvelope] = []
    typed: dict[str, TypedArtifact] = {}
    predecessor: str | None = None
    for artifact, kind in zip(artifacts, path, strict=True):
        _screen_artifact(kind, artifact.payload, forbidden_secret_values)
        payload_hash = hashlib.sha256(artifact.payload).hexdigest()
        envelope = ArtifactEnvelope(
            kind=kind.value,
            sha256=payload_hash,
            byte_size=len(artifact.payload),
            storage_relpath=f"{payload_hash[:2]}/{payload_hash[2:4]}/{payload_hash}",
            source_uri_label=artifact.source_uri_label,
            retrieved_at=artifact.retrieved_at,
            opportunity_id=result.opportunity_id,
            observation_id=result.observation_id,
            predecessor_stage_sha256=artifact.predecessor_stage_sha256,
        )
        if envelope.predecessor_stage_sha256 != predecessor:
            raise ValueError("artifact predecessor chain is invalid")
        typed[kind.value] = _reconstruct(
            kind, artifact.payload, result, typed, retrieved_at=envelope.retrieved_at
        )
        envelopes.append(envelope)
        predecessor = _canonical_stage_hash(envelope)
    for kind, field in _RESULT_HASH_KINDS.items():
        if kind not in path:
            continue
        envelope = envelopes[path.index(kind)]
        if envelope.sha256 != getattr(result, field):
            raise ValueError(f"{kind.value} artifact does not match observation hash")
    _validate_reconstructed_path(result, typed, path, envelopes, corruption=False)
    return artifacts, envelopes, typed


def _publish(
    store: BlobStore,
    artifacts: list[ArtifactToFreeze],
    envelopes: list[ArtifactEnvelope],
) -> list[tuple[ArtifactEnvelope, bytes]]:
    frozen: list[tuple[ArtifactEnvelope, bytes]] = []
    for artifact, envelope in zip(artifacts, envelopes, strict=True):
        ref = store.publish(artifact.payload)
        verified = store.read_verified(ref)
        if (
            verified != artifact.payload
            or ref.sha256 != envelope.sha256
            or ref.byte_length != envelope.byte_size
            or ref.relative_path != envelope.storage_relpath
        ):
            raise StoreCorruptError("published artifact failed exact verification")
        frozen.append((envelope, verified))
    return frozen


def _validate_journals_locked(
    store: BlobStore,
    results: dict[str, tuple[ObservationResult, bytes]],
    envelopes: list[ArtifactEnvelope],
    forbidden_secret_values: tuple[bytes, ...] = (),
) -> dict[str, ObservationReplay]:
    grouped: dict[str, list[ArtifactEnvelope]] = {}
    for envelope in envelopes:
        grouped.setdefault(envelope.observation_id, []).append(envelope)

    # Only memoize a pure check of already verified bytes. Nonempty forbidden
    # values get a fresh set; files and semantic bindings are checked every cut.
    screening = _pass_screened.get() if not forbidden_secret_values else None
    per_cut: set[tuple[ArtifactKind, str]] = set()

    def read_screened(envelope: ArtifactEnvelope, kind: ArtifactKind) -> bytes:
        payload = store.read_verified(envelope.blob_ref())
        screened = screening.screened if screening is not None else None
        if screened is None:
            screened = per_cut
        key = (kind, envelope.sha256)
        if key not in screened:
            _screen_artifact(kind, payload, forbidden_secret_values)
            screened.add(key)
        return payload

    replays: dict[str, ObservationReplay] = {}
    for observation_id, selected in grouped.items():
        kinds = tuple(item.kind for item in selected)
        matching_paths = [
            path
            for path in _REPLAY_STAGE_PATHS
            if kinds == tuple(kind.value for kind in path[: len(kinds)])
        ]
        if not matching_paths:
            raise StoreCorruptError(
                "artifact stages do not form a reviewed path prefix"
            )
        found = results.get(observation_id)
        if found is not None:
            replays[observation_id] = _verify_replay_locked(
                found[0], selected, read_screened
            )
            continue
        if any(
            kinds == tuple(kind.value for kind in path) for path in _LEGACY_STAGE_PATHS
        ) and kinds != tuple(kind.value for kind in _SUCCESS_PATH):
            raise StoreCorruptError("legacy artifact path requires a terminal result")

        typed: dict[str, TypedArtifact] = {}
        opportunity_id = selected[0].opportunity_id
        predecessor: str | None = None
        for envelope, kind in zip(selected, matching_paths[0], strict=False):
            if envelope.opportunity_id != opportunity_id:
                raise StoreCorruptError(
                    "artifact envelope observation references mismatch"
                )
            if envelope.predecessor_stage_sha256 != predecessor:
                raise StoreCorruptError("artifact predecessor chain is invalid")
            predecessor = _canonical_stage_hash(envelope)
            try:
                payload = read_screened(envelope, kind)
                if kind in {ArtifactKind.PRECHECK_BOOK, ArtifactKind.EXECUTION_BOOK}:
                    evidence = typed.get(ArtifactKind.SANITIZED_EVIDENCE)
                    if not isinstance(evidence, EvidencePacket):
                        raise ValueError("book reconstruction requires frozen evidence")
                    typed[kind.value] = _reconstruct_frozen_book(
                        kind,
                        payload,
                        typed,
                        market_id=evidence.market_id,
                        retrieved_at=envelope.retrieved_at,
                    )
                else:
                    typed[kind.value] = _reconstruct_orphan(kind, payload)
            except StoreSecurityError:
                raise
            except (BlobError, TypeError, ValueError) as error:
                raise StoreCorruptError(
                    "artifact blob is missing or corrupt"
                ) from error
        closed_path = next(
            (path for path in matching_paths if len(selected) == len(path)), None
        )
        validation_path = closed_path or matching_paths[0]
        _validate_reconstructed_path(
            None,
            typed,
            validation_path,
            selected,
            corruption=True,
        )

    missing = results.keys() - grouped.keys()
    if missing:
        raise StoreCorruptError("terminal result has an incomplete artifact path")
    return replays


def _verify_replay_locked(
    result: ObservationResult,
    selected: list[ArtifactEnvelope],
    read_screened: Callable[[ArtifactEnvelope, ArtifactKind], bytes],
) -> ObservationReplay:
    path = _stage_path_from_envelopes(result, selected)
    by_kind = {item.kind: item for item in selected}
    artifacts: dict[str, bytes] = {}
    typed: dict[str, TypedArtifact] = {}
    predecessor: str | None = None
    for envelope, kind in zip(selected, path, strict=True):
        if (
            envelope.opportunity_id != result.opportunity_id
            or envelope.observation_id != result.observation_id
        ):
            raise StoreCorruptError("artifact envelope observation references mismatch")
        if envelope.predecessor_stage_sha256 != predecessor:
            raise StoreCorruptError("artifact predecessor chain is invalid")
        field = _RESULT_HASH_KINDS.get(kind)
        if field is not None and envelope.sha256 != getattr(result, field):
            raise StoreCorruptError("artifact envelope does not match observation hash")
        try:
            payload = read_screened(envelope, kind)
            typed[kind.value] = _reconstruct(
                kind, payload, result, typed, retrieved_at=envelope.retrieved_at
            )
        except StoreSecurityError:
            raise
        except (BlobError, TypeError, ValueError) as error:
            raise StoreCorruptError("artifact blob is missing or corrupt") from error
        artifacts[kind.value] = payload
        predecessor = _canonical_stage_hash(envelope)
    _validate_reconstructed_path(result, typed, path, selected, corruption=True)
    return ObservationReplay(
        result=result,
        envelopes=by_kind,
        artifacts=artifacts,
        typed_artifacts=typed,
    )


def _is_legacy_replay(replay: ObservationReplay) -> bool:
    return tuple(replay.artifacts) in {
        tuple(kind.value for kind in path) for path in _LEGACY_STAGE_PATHS
    }


def freeze_observation_artifacts(
    output_dir: str | os.PathLike[str],
    identity: ObservationResult | FixtureIdentity,
    artifact_refs: Iterable[ArtifactToFreeze],
    *,
    forbidden_secret_values: tuple[bytes, ...] = (),
) -> tuple[ArtifactEnvelope, ...]:
    """Publish and journal a validated reviewed-path prefix without its result."""

    if type(identity) is ObservationResult:
        verified_identity: ObservationResult | FixtureIdentity = _verified_identity(
            identity
        )[0]
    elif type(identity) is FixtureIdentity:
        verified_identity = FixtureIdentity.model_validate_json(
            canonical_json_bytes(identity.model_dump(mode="json"))
        )
    else:
        raise TypeError("identity must be an ObservationResult or FixtureIdentity")
    artifacts = list(artifact_refs)
    path = _stage_path_prefix(tuple(item.kind for item in artifacts))
    envelopes: list[ArtifactEnvelope] = []
    typed: dict[str, TypedArtifact] = {}
    predecessor: str | None = None
    for artifact, kind in zip(artifacts, path, strict=False):
        _screen_artifact(kind, artifact.payload, forbidden_secret_values)
        payload_hash = hashlib.sha256(artifact.payload).hexdigest()
        envelope = ArtifactEnvelope(
            kind=kind.value,
            sha256=payload_hash,
            byte_size=len(artifact.payload),
            storage_relpath=f"{payload_hash[:2]}/{payload_hash[2:4]}/{payload_hash}",
            source_uri_label=artifact.source_uri_label,
            retrieved_at=artifact.retrieved_at,
            opportunity_id=verified_identity.opportunity_id,
            observation_id=verified_identity.observation_id,
            predecessor_stage_sha256=artifact.predecessor_stage_sha256,
        )
        if envelope.predecessor_stage_sha256 != predecessor:
            raise ValueError("artifact predecessor chain is invalid")
        typed[kind.value] = _reconstruct(
            kind,
            artifact.payload,
            verified_identity,
            typed,
            retrieved_at=envelope.retrieved_at,
        )
        envelopes.append(envelope)
        predecessor = _canonical_stage_hash(envelope)
    _validate_reconstructed_path(
        None,
        typed,
        path,
        envelopes,
        corruption=False,
        allow_cost_overflow_prefix=True,
    )
    envelope_lines = [
        canonical_json_bytes(envelope.model_dump(mode="json")) for envelope in envelopes
    ]
    output = Path(output_dir)
    root_fd = _open_output(output)
    try:
        with BlobStore(output.absolute() / "blobs") as store:
            results_fd = _open_journal(root_fd, "results.jsonl")
            try:
                _lock(results_fd, fcntl.LOCK_EX)
                existing_results = _parse_results(
                    _read_journal(results_fd, label="result journal")
                )
                artifacts_fd = _open_journal(root_fd, "artifacts.jsonl")
                try:
                    _lock(artifacts_fd, fcntl.LOCK_EX)
                    existing_envelopes = _parse_envelopes(
                        _read_journal(artifacts_fd, label="artifact journal")
                    )
                    replays = _validate_journals_locked(
                        store,
                        existing_results,
                        existing_envelopes,
                        forbidden_secret_values,
                    )
                    existing_replay = replays.get(verified_identity.observation_id)
                    if existing_replay is not None and _is_legacy_replay(
                        existing_replay
                    ):
                        raise StoreConflictError(
                            "completed legacy observation is replay-only"
                        )
                    _publish(store, artifacts, envelopes)
                    prior = [
                        item
                        for item in existing_envelopes
                        if item.observation_id == verified_identity.observation_id
                    ]
                    common = min(len(prior), len(envelopes))
                    if prior[:common] != envelopes[:common]:
                        raise StoreConflictError(
                            "artifact stage identity already has different bytes"
                        )
                    missing = envelope_lines[len(prior) :]
                    if missing:
                        _append_lines(artifacts_fd, missing, label="artifact journal")
                    else:
                        os.fsync(artifacts_fd)
                    return tuple(envelopes)
                finally:
                    os.close(artifacts_fd)
            finally:
                os.close(results_fd)
    finally:
        os.close(root_fd)


def record_observation(
    output_dir: str | os.PathLike[str],
    result: ObservationResult,
    artifact_refs: Iterable[ArtifactToFreeze],
    *,
    forbidden_secret_values: tuple[bytes, ...] = (),
) -> ObservationResult:
    """Validate all stages, publish blobs, then append envelopes and terminal result."""

    if type(result) is not ObservationResult:
        raise TypeError("result must be an ObservationResult")
    verified_identity, result_line = _verified_identity(result)
    _screen_payload(result_line, forbidden_secret_values)
    artifacts, envelopes, _typed = _prepare(
        verified_identity, artifact_refs, forbidden_secret_values
    )
    envelope_lines = [
        canonical_json_bytes(envelope.model_dump(mode="json")) for envelope in envelopes
    ]
    for line in envelope_lines:
        _screen_payload(line, forbidden_secret_values)
    output = Path(output_dir)
    root_fd = _open_output(output)
    try:
        with BlobStore(output.absolute() / "blobs") as store:
            results_fd = _open_journal(root_fd, "results.jsonl")
            try:
                _lock(results_fd, fcntl.LOCK_EX)
                existing_results = _parse_results(
                    _read_journal(results_fd, label="result journal")
                )
                existing = existing_results.get(verified_identity.observation_id)
                artifacts_fd = _open_journal(root_fd, "artifacts.jsonl")
                try:
                    _lock(artifacts_fd, fcntl.LOCK_EX)
                    existing_envelopes = _parse_envelopes(
                        _read_journal(artifacts_fd, label="artifact journal")
                    )
                    replays = _validate_journals_locked(
                        store,
                        existing_results,
                        existing_envelopes,
                        forbidden_secret_values,
                    )
                    existing_replay = replays.get(verified_identity.observation_id)
                    if existing_replay is not None and _is_legacy_replay(
                        existing_replay
                    ):
                        raise StoreConflictError(
                            "completed legacy observation is replay-only"
                        )
                    _publish(store, artifacts, envelopes)
                    prior_artifacts = [
                        item
                        for item in existing_envelopes
                        if item.observation_id == verified_identity.observation_id
                    ]
                    if prior_artifacts != envelopes[: len(prior_artifacts)]:
                        raise StoreConflictError(
                            "artifact stage identity already has different bytes"
                        )
                    if len(prior_artifacts) > len(envelopes):
                        raise StoreConflictError("artifact journal has extra stages")
                    if existing is not None:
                        if existing[1] != result_line:
                            raise StoreConflictError(
                                "observation identity already has different "
                                "canonical bytes"
                            )
                        if prior_artifacts != envelopes:
                            raise StoreCorruptError(
                                "terminal result has an incomplete artifact path"
                            )
                        # The cut already verified these envelopes; _publish
                        # then verified the exact bytes against the input.
                        os.fsync(artifacts_fd)
                        os.fsync(results_fd)
                        return existing[0]
                    missing_lines = envelope_lines[len(prior_artifacts) :]
                    if missing_lines:
                        _append_lines(
                            artifacts_fd, missing_lines, label="artifact journal"
                        )
                    else:
                        os.fsync(artifacts_fd)
                    _append_lines(results_fd, [result_line], label="result journal")
                    return verified_identity
                finally:
                    os.close(artifacts_fd)
            finally:
                os.close(results_fd)
    finally:
        os.close(root_fd)


def load_existing_terminal(
    output_dir: str | os.PathLike[str],
    observation_id: str,
    *,
    forbidden_secret_values: tuple[bytes, ...] = (),
) -> ObservationReplay | None:
    """Return a verified current or legacy terminal observation, if present."""

    if (
        type(observation_id) is not str
        or re.fullmatch(r"[0-9a-f]{64}", observation_id) is None
    ):
        raise ValueError("observation ID must be a lowercase SHA-256")
    output = Path(output_dir)
    root_fd = _open_output(output)
    try:
        with _terminal_replays(output, root_fd, forbidden_secret_values) as replays:
            return replays.get(observation_id)
    finally:
        os.close(root_fd)


@contextmanager
def _terminal_replays(
    output: Path,
    root_fd: int,
    forbidden_secret_values: tuple[bytes, ...] = (),
) -> Iterator[dict[str, ObservationReplay]]:
    with BlobStore(output.absolute() / "blobs") as store:
        results_fd = _open_journal(root_fd, "results.jsonl")
        try:
            _lock(results_fd, fcntl.LOCK_SH)
            results = _parse_results(_read_journal(results_fd, label="result journal"))
            artifacts_fd = _open_journal(root_fd, "artifacts.jsonl")
            try:
                _lock(artifacts_fd, fcntl.LOCK_SH)
                envelopes = _parse_envelopes(
                    _read_journal(artifacts_fd, label="artifact journal")
                )
                yield _validate_journals_locked(
                    store, results, envelopes, forbidden_secret_values
                )
            finally:
                os.close(artifacts_fd)
        finally:
            os.close(results_fd)


def _matches_execution_prefix(
    store: BlobStore,
    provisional: list[ArtifactEnvelope],
    final: list[ArtifactEnvelope],
) -> bool:
    if len(final) != len(provisional) + 1:
        return False
    for earlier, later in zip(provisional, final[:-1], strict=True):
        if (earlier.kind, earlier.source_uri_label, earlier.retrieved_at) != (
            later.kind,
            later.source_uri_label,
            later.retrieved_at,
        ):
            return False
        if earlier.kind == ArtifactKind.DECISION_FROZEN:
            first = DecisionFrozenArtifact.model_validate_json(
                store.read_verified(earlier.blob_ref())
            )
            second = DecisionFrozenArtifact.model_validate_json(
                store.read_verified(later.blob_ref())
            )
            if (
                first.model_copy(update={"observation_id": second.observation_id})
                != second
            ):
                return False
        elif earlier.sha256 != later.sha256:
            return False
    return True


def load_frozen_artifacts_for_opportunity(
    output_dir: str | os.PathLike[str], opportunity_id: str
) -> dict[str, ArtifactToFreeze] | None:
    """Return the validated prefix or its already-frozen final execution chain."""
    if (
        type(opportunity_id) is not str
        or re.fullmatch(r"[0-9a-f]{64}", opportunity_id) is None
    ):
        raise ValueError("opportunity ID must be a lowercase SHA-256")
    return _load_frozen_chains(output_dir, {opportunity_id}).get(opportunity_id)


def load_prior_frozen_executions(
    output_dir: str | os.PathLike[str], opportunity_ids: set[str]
) -> dict[str, dict[str, ArtifactToFreeze]]:
    """Find complete unjournaled execution chains for the requested opportunities."""
    return _load_frozen_chains(output_dir, opportunity_ids, execution_only=True)


def _select_frozen_chain(
    store: BlobStore, grouped: dict[str, list[ArtifactEnvelope]]
) -> list[ArtifactEnvelope]:
    if len(grouped) == 1:
        return next(iter(grouped.values()))
    final = [
        chain
        for chain in grouped.values()
        if chain[-1].kind == ArtifactKind.EXECUTION_BOOK
    ]
    provisional = [
        chain
        for chain in grouped.values()
        if chain[-1].kind == ArtifactKind.DECISION_FROZEN
    ]
    if (
        len(grouped) == 2
        and len(final) == 1
        and len(provisional) == 1
        and _matches_execution_prefix(store, provisional[0], final[0])
    ):
        return final[0]
    raise StoreCorruptError("opportunity has conflicting incomplete observations")


def _load_frozen_chains(
    output_dir: str | os.PathLike[str],
    wanted: set[str],
    *,
    execution_only: bool = False,
) -> dict[str, dict[str, ArtifactToFreeze]]:
    output = Path(output_dir)
    if not wanted or not output.exists():
        return {}
    root_fd = _open_output(output)
    try:
        with BlobStore(output.absolute() / "blobs") as store:
            results_fd = _open_journal(root_fd, "results.jsonl")
            try:
                _lock(results_fd, fcntl.LOCK_SH)
                results = _parse_results(
                    _read_journal(results_fd, label="result journal")
                )
                artifacts_fd = _open_journal(root_fd, "artifacts.jsonl")
                try:
                    _lock(artifacts_fd, fcntl.LOCK_SH)
                    envelopes = _parse_envelopes(
                        _read_journal(artifacts_fd, label="artifact journal")
                    )
                    if execution_only:
                        wanted = {
                            item.opportunity_id
                            for item in envelopes
                            if item.kind == ArtifactKind.EXECUTION_BOOK
                            and item.opportunity_id in wanted
                            and item.observation_id not in results
                        }
                        if not wanted:
                            return {}
                    _validate_journals_locked(store, results, envelopes)
                    chains: dict[str, dict[str, list[ArtifactEnvelope]]] = {}
                    for item in envelopes:
                        if (
                            item.opportunity_id in wanted
                            and item.observation_id not in results
                        ):
                            chains.setdefault(item.opportunity_id, {}).setdefault(
                                item.observation_id, []
                            ).append(item)
                    return {
                        key: {
                            item.kind: ArtifactToFreeze(
                                item.kind,
                                store.read_verified(item.blob_ref()),
                                item.source_uri_label,
                                item.retrieved_at,
                                item.predecessor_stage_sha256,
                            )
                            for item in _select_frozen_chain(store, grouped)
                        }
                        for key, grouped in chains.items()
                    }
                finally:
                    os.close(artifacts_fd)
            finally:
                os.close(results_fd)
    finally:
        os.close(root_fd)


def load_existing_terminal_for_opportunity(
    output_dir: str | os.PathLike[str],
    *,
    opportunity_id: str,
    forbidden_secret_values: tuple[bytes, ...] = (),
) -> ObservationReplay | None:
    """Return the verified terminal for the market and slot, ignoring public refreshes.

    The caller holds the observation lock. A newer public snapshot does not start a
    second billed observation in the same opportunity.
    """

    if (
        type(opportunity_id) is not str
        or re.fullmatch(r"[0-9a-f]{64}", opportunity_id) is None
    ):
        raise ValueError("opportunity ID must be a lowercase SHA-256")
    output = Path(output_dir)
    root_fd = _open_output(output)
    try:
        with BlobStore(output.absolute() / "blobs") as store:
            results_fd = _open_journal(root_fd, "results.jsonl")
            try:
                _lock(results_fd, fcntl.LOCK_SH)
                results = _parse_results(
                    _read_journal(results_fd, label="result journal")
                )
                artifacts_fd = _open_journal(root_fd, "artifacts.jsonl")
                try:
                    _lock(artifacts_fd, fcntl.LOCK_SH)
                    envelopes = _parse_envelopes(
                        _read_journal(artifacts_fd, label="artifact journal")
                    )
                    replays = _validate_journals_locked(
                        store, results, envelopes, forbidden_secret_values
                    )
                    return next(
                        (
                            replay
                            for replay in replays.values()
                            if replay.result.opportunity_id == opportunity_id
                            and replay.result.ai.disposition != "INELIGIBLE"
                        ),
                        None,
                    )
                finally:
                    os.close(artifacts_fd)
            finally:
                os.close(results_fd)
    finally:
        os.close(root_fd)


def load_observation(
    output_dir: str | os.PathLike[str],
    observation_id: str,
    *,
    forbidden_secret_values: tuple[bytes, ...] = (),
) -> ObservationReplay:
    """Replay one observation only from strict journals and verified exact blobs."""

    if (
        type(observation_id) is not str
        or re.fullmatch(r"[0-9a-f]{64}", observation_id) is None
    ):
        raise ValueError("observation ID must be a lowercase SHA-256")
    output = Path(output_dir)
    root_fd = _open_output(output)
    try:
        return _load_observations_on_cut(
            output, root_fd, [observation_id], forbidden_secret_values
        )[0]
    finally:
        os.close(root_fd)


def _load_observations_on_cut(
    output: Path,
    root_fd: int,
    observation_ids: list[str],
    forbidden_secret_values: tuple[bytes, ...] = (),
) -> tuple[ObservationReplay, ...]:
    if not observation_ids:
        return ()
    from jev_trading_lab.polymarket.call_journal import ProviderCallJournal

    # Keep result/artifact locks held while verifying provider calls. The common
    # root lock excludes tail recovery, so these journals describe one cut.
    with _terminal_replays(output, root_fd, forbidden_secret_values) as replays:
        try:
            selected = tuple(replays[value] for value in observation_ids)
        except KeyError as error:
            raise StoreCorruptError("observation result is missing") from error
        try:
            matched = ProviderCallJournal(output)._validated_opportunity_ids(root_fd)
            if any(
                "openai_request" in replay.artifacts
                and "runtime_config" in replay.artifacts
                and replay.result.opportunity_id not in matched
                for replay in selected
            ):
                raise ValueError("provider call opportunity binding is missing")
        except ValueError as error:
            raise StoreCorruptError("provider call journal is corrupt") from error
        return selected


def load_rejections_for_recovery(
    output_dir: str | os.PathLike[str], *, slot: datetime, policy_version: str
) -> tuple[
    tuple[ObservationReplay, ...],
    dict[str, tuple[ArtifactEnvelope, dict[str, ArtifactToFreeze]]],
]:
    """Find same-slot terminals and complete, unjournaled rejection chains."""
    output = Path(output_dir)
    root_fd = _open_output(output)
    try:
        results_fd = _open_journal(root_fd, "results.jsonl")
        try:
            _lock(results_fd, fcntl.LOCK_SH)
            results = _parse_results(_read_journal(results_fd, label="result journal"))
            artifacts_fd = _open_journal(root_fd, "artifacts.jsonl")
            try:
                _lock(artifacts_fd, fcntl.LOCK_SH)
                envelopes = _parse_envelopes(
                    _read_journal(artifacts_fd, label="artifact journal")
                )
                wanted = {
                    key
                    for key, (result, _) in results.items()
                    if result.slot_at == slot
                    and result.policy_version == policy_version
                    and result.ai.disposition == "INELIGIBLE"
                }
                incomplete: dict[str, dict[str, ArtifactEnvelope]] = {}
                for item in envelopes:
                    if item.observation_id not in results:
                        incomplete.setdefault(item.observation_id, {})[item.kind] = item
                rejected = [
                    chain
                    for chain in incomplete.values()
                    if tuple(chain) in _V3_REJECTION_PATHS
                    and chain[ArtifactKind.RAW_GAMMA].retrieved_at <= slot
                ]
                by_opportunity: dict[str, int] = {}
                for chain in incomplete.values():
                    first = next(iter(chain.values()))
                    kinds = tuple(chain)
                    # A validated public-only prefix can coexist with a later
                    # rejection. Keep it for recovery if a provider intent exists.
                    if kinds != _UNIT6_V3_PREFIX[: len(kinds)]:
                        by_opportunity[first.opportunity_id] = (
                            by_opportunity.get(first.opportunity_id, 0) + 1
                        )
                    if (
                        kinds == (ArtifactKind.RUNTIME_CONFIG,)
                        and first.retrieved_at == slot
                    ):
                        # A rejection can tear before its Gamma identity is written.
                        raise StoreCorruptError("incomplete frozen rejection chain")
                    raw = chain.get(ArtifactKind.RAW_GAMMA)
                    if (
                        raw is not None
                        and raw.retrieved_at == slot
                        and ArtifactKind.ELIGIBILITY_REJECTION not in chain
                        and raw.observation_id
                        == _observation_id(
                            opportunity_id=raw.opportunity_id,
                            evidence_sha256=raw.sha256,
                            execution_book_sha256=None,
                            policy_version=policy_version,
                        )
                    ):
                        raise StoreCorruptError("incomplete frozen rejection chain")
                if not wanted and not rejected:
                    return (), {}
                with BlobStore(output.absolute() / "blobs") as store:
                    replays = _validate_journals_locked(store, results, envelopes)
                    frozen = {}
                    for chain in rejected:
                        raw = chain[ArtifactKind.RAW_GAMMA]
                        if by_opportunity[raw.opportunity_id] > 1:
                            raise StoreCorruptError(
                                "opportunity has conflicting incomplete observations"
                            )
                        frozen[raw.opportunity_id] = (
                            raw,
                            {
                                kind: ArtifactToFreeze(
                                    kind,
                                    store.read_verified(item.blob_ref()),
                                    item.source_uri_label,
                                    item.retrieved_at,
                                    item.predecessor_stage_sha256,
                                )
                                for kind, item in chain.items()
                            },
                        )
                    return tuple(
                        replay for key, replay in replays.items() if key in wanted
                    ), frozen
            finally:
                os.close(artifacts_fd)
        finally:
            os.close(results_fd)
    finally:
        os.close(root_fd)


def _parse_completed_slots(lines: Iterable[bytes]) -> list[dict[str, object]]:
    parsed: list[dict[str, object]] = []
    identities: dict[tuple[str, str, int], list[str]] = {}
    for line in lines:
        try:
            raw = load_strict_json(line)
        except ValueError as error:
            raise StoreCorruptError("completed slot journal is corrupt") from error
        if (
            not isinstance(raw, dict)
            or canonical_json_bytes(raw) != line
            or set(raw) != {"cutoff_at", "limit", "observation_ids", "policy_version"}
        ):
            raise StoreCorruptError("completed slot journal is corrupt")
        value = dict(raw)
        ids = value["observation_ids"]
        if (
            type(value["cutoff_at"]) is not str
            or type(value["policy_version"]) is not str
            or type(value["limit"]) is not int
            or not 1 <= value["limit"] <= 20
            or not isinstance(ids, list)
            or len(ids) != len(set(ids))
            or any(
                type(item) is not str or re.fullmatch(r"[0-9a-f]{64}", item) is None
                for item in ids
            )
        ):
            raise StoreCorruptError("completed slot journal is corrupt")
        key = (value["cutoff_at"], value["policy_version"], value["limit"])
        prior = identities.get(key)
        if prior is not None and ids[: len(prior)] != prior:
            raise StoreCorruptError("completed slot has conflicting records")
        identities[key] = ids
        parsed.append(value)
    return parsed


def load_completed_slot(
    output_dir: str | os.PathLike[str],
    *,
    cutoff: datetime,
    policy_version: str,
    limit: int,
) -> tuple[ObservationReplay, ...] | None:
    """Return a fully validated completed polling slot, if one exists."""

    output = Path(output_dir)
    if not output.exists():
        return None
    root_fd = _open_output(output)
    try:
        journal_fd = _open_journal(root_fd, "completed_slots.jsonl")
        try:
            _lock(journal_fd, fcntl.LOCK_SH)
            lines = _read_journal(journal_fd, label="completed slot journal")
            wanted = cutoff.isoformat().replace("+00:00", "Z")
            selected = next(
                (
                    value
                    for value in reversed(_parse_completed_slots(lines))
                    if value["cutoff_at"] == wanted
                    and value["policy_version"] == policy_version
                    and value["limit"] == limit
                ),
                None,
            )
            if selected is None:
                return None
            ids = selected["observation_ids"]
            assert isinstance(ids, list)
            replays = _load_observations_on_cut(output, root_fd, ids)
        finally:
            os.close(journal_fd)
    finally:
        os.close(root_fd)
    _check_completed_slot_binding(replays, cutoff, policy_version)
    return replays


def _check_completed_slot_binding(
    replays: tuple[ObservationReplay, ...], cutoff: datetime, policy_version: str
) -> None:
    if any(
        replay.result.slot_at != cutoff
        or replay.result.policy_version != policy_version
        for replay in replays
    ):
        raise StoreCorruptError("completed slot observation binding is invalid")


_RECOVERY_JOURNALS: tuple[tuple[str, JournalKind, str], ...] = (
    ("operations.jsonl", "operations", "operation journal"),
    ("results.jsonl", "results", "result journal"),
    ("artifacts.jsonl", "artifacts", "artifact journal"),
    ("provider_calls.jsonl", "provider_calls", "provider call journal"),
    ("completed_slots.jsonl", "completed_slots", "completed slot journal"),
)
_RECOVERY_MARKER_MAX_BYTES = 16 * 1024


@dataclass(frozen=True, slots=True)
class _RecoveryCandidate:
    name: str
    kind: JournalKind
    device: int
    inode: int
    raw_size: int
    raw_sha256: str
    prefix_size: int
    prefix_sha256: str
    discarded_bytes: int
    event: OperationEvent

    @property
    def recovery(self) -> JournalRecovery:
        return JournalRecovery(self.kind, self.discarded_bytes)


def _recovery_failpoint(_name: str) -> None:
    """Test-only crash boundary hook; production never changes recovery behavior."""


def _marker_name(kind: JournalKind) -> str:
    return f".recovery-{kind}.json"


def _candidate(
    name: str, kind: JournalKind, raw: bytes, metadata: os.stat_result
) -> _RecoveryCandidate | None:
    boundary = len(raw) if not raw or raw.endswith(b"\n") else raw.rfind(b"\n") + 1
    discarded = len(raw) - boundary
    if not discarded:
        return None
    recovery = JournalRecovery(kind, discarded)
    event = recovery_event(recovery)
    prefix = raw[:boundary]
    return _RecoveryCandidate(
        name=name,
        kind=kind,
        device=metadata.st_dev,
        inode=metadata.st_ino,
        raw_size=len(raw),
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        prefix_size=len(prefix),
        prefix_sha256=hashlib.sha256(prefix).hexdigest(),
        discarded_bytes=discarded,
        event=event,
    )


def _candidate_document(candidate: _RecoveryCandidate) -> dict[str, object]:
    return {
        "device": candidate.device,
        "discarded_bytes": candidate.discarded_bytes,
        "event": candidate.event.model_dump(mode="json"),
        "inode": candidate.inode,
        "journal_kind": candidate.kind,
        "journal_name": candidate.name,
        "prefix_sha256": candidate.prefix_sha256,
        "prefix_size": candidate.prefix_size,
        "raw_sha256": candidate.raw_sha256,
        "raw_size": candidate.raw_size,
        "schema_version": 1,
    }


def _candidate_from_document(document: object) -> _RecoveryCandidate:
    expected_keys = {
        "device",
        "discarded_bytes",
        "event",
        "inode",
        "journal_kind",
        "journal_name",
        "prefix_sha256",
        "prefix_size",
        "raw_sha256",
        "raw_size",
        "schema_version",
    }
    try:
        if type(document) is not dict or set(document) != expected_keys:
            raise ValueError
        values = cast(dict[str, object], document)
        kind = cast(JournalKind, values["journal_kind"])
        mapping = {item_kind: name for name, item_kind, _label in _RECOVERY_JOURNALS}
        if (
            values["schema_version"] != 1
            or type(kind) is not str
            or kind not in mapping
            or values["journal_name"] != mapping[kind]
            or any(
                type(values[key]) is not int
                for key in (
                    "device",
                    "discarded_bytes",
                    "inode",
                    "prefix_size",
                    "raw_size",
                )
            )
            or any(
                type(values[key]) is not str
                or re.fullmatch(r"[0-9a-f]{64}", cast(str, values[key])) is None
                for key in ("prefix_sha256", "raw_sha256")
            )
        ):
            raise ValueError
        event = OperationEvent.model_validate_json(
            canonical_json_bytes(values["event"])
        )
        candidate = _RecoveryCandidate(
            name=cast(str, values["journal_name"]),
            kind=kind,
            device=cast(int, values["device"]),
            inode=cast(int, values["inode"]),
            raw_size=cast(int, values["raw_size"]),
            raw_sha256=cast(str, values["raw_sha256"]),
            prefix_size=cast(int, values["prefix_size"]),
            prefix_sha256=cast(str, values["prefix_sha256"]),
            discarded_bytes=cast(int, values["discarded_bytes"]),
            event=event,
        )
        if (
            candidate.device < 0
            or candidate.inode <= 0
            or candidate.prefix_size < 0
            or candidate.raw_size != candidate.prefix_size + candidate.discarded_bytes
            or candidate.event
            != recovery_event(
                candidate.recovery, occurred_at=candidate.event.occurred_at
            )
        ):
            raise ValueError
        return candidate
    except (KeyError, TypeError, ValueError):
        raise StoreCorruptError("recovery intent is invalid") from None


def _open_existing_recovery_journals(
    root_fd: int,
) -> dict[JournalKind, tuple[int, str]]:
    opened: dict[JournalKind, tuple[int, str]] = {}
    try:
        for name, kind, label in _RECOVERY_JOURNALS:
            try:
                os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            descriptor = _open_journal(root_fd, name, label=label)
            _lock(descriptor, fcntl.LOCK_EX)
            opened[kind] = (descriptor, label)
        return opened
    except BaseException:
        for descriptor, _label in opened.values():
            os.close(descriptor)
        raise


def _read_recovery_journals(
    opened: dict[JournalKind, tuple[int, str]],
) -> dict[JournalKind, bytes]:
    return {
        kind: _read_journal_bytes(descriptor, label=label)
        for kind, (descriptor, label) in opened.items()
    }


def _accepted_prefixes(raws: Mapping[JournalKind, bytes]) -> dict[JournalKind, bytes]:
    prefixes: dict[JournalKind, bytes] = {}
    labels = {kind: label for _name, kind, label in _RECOVERY_JOURNALS}
    for kind, raw in raws.items():
        prefixes[kind] = _complete_prefix(raw, label=labels[kind])[0]
    return prefixes


def _validate_recovery_cut(output: Path, prefixes: Mapping[JournalKind, bytes]) -> None:
    operation_events = _parse_events(prefixes.get("operations", b""))
    _verify_blobs(output, operation_events)
    results = _parse_results(
        _journal_lines(prefixes.get("results", b""), label="result journal")
    )
    envelopes = _parse_envelopes(
        _journal_lines(prefixes.get("artifacts", b""), label="artifact journal")
    )
    if results or envelopes:
        with BlobStore(output / "blobs") as blob_store:
            _validate_journals_locked(blob_store, results, envelopes)
    slots = _parse_completed_slots(
        _journal_lines(
            prefixes.get("completed_slots", b""), label="completed slot journal"
        )
    )
    for slot in slots:
        ids = slot["observation_ids"]
        assert isinstance(ids, list)
        for observation_id in ids:
            found = results.get(observation_id)
            if found is None:
                raise StoreCorruptError("completed slot observation binding is invalid")
            result = found[0]
            if (
                result.slot_at.isoformat().replace("+00:00", "Z") != slot["cutoff_at"]
                or result.policy_version != slot["policy_version"]
            ):
                raise StoreCorruptError("completed slot observation binding is invalid")
    provider_raw = prefixes.get("provider_calls", b"")
    if provider_raw:
        from jev_trading_lab.polymarket.call_journal import ProviderCallJournal

        provider = ProviderCallJournal(output)
        provider._states(provider._parse_entries(provider_raw))


def _write_recovery_marker(root_fd: int, candidate: _RecoveryCandidate) -> None:
    name = _marker_name(candidate.kind)
    payload = canonical_json_bytes(_candidate_document(candidate))
    if len(payload) > _RECOVERY_MARKER_MAX_BYTES:
        raise StoreCorruptError("recovery intent exceeds maximum size")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
    descriptor = os.open(name, flags, 0o600, dir_fd=root_fd)
    try:
        _append_raw(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.fsync(root_fd)
    _recovery_failpoint("marker_create")


def _read_recovery_marker(
    root_fd: int, kind: JournalKind
) -> tuple[_RecoveryCandidate, tuple[int, int, str]]:
    name = _marker_name(kind)
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(name, flags, dir_fd=root_fd)
    except OSError:
        raise StoreCorruptError("recovery intent cannot be opened safely") from None
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_nlink != 1
            or metadata.st_size <= 0
            or metadata.st_size > _RECOVERY_MARKER_MAX_BYTES
        ):
            raise StoreCorruptError("recovery intent must be a private regular file")
        raw = os.read(descriptor, _RECOVERY_MARKER_MAX_BYTES + 1)
        if len(raw) != metadata.st_size:
            raise StoreCorruptError("recovery intent changed while locked")
        document = load_strict_json(raw)
        if canonical_json_bytes(document) != raw:
            raise StoreCorruptError("recovery intent is noncanonical")
        candidate = _candidate_from_document(document)
        if candidate.kind != kind:
            raise StoreCorruptError("recovery intent identity is invalid")
        return candidate, (
            metadata.st_dev,
            metadata.st_ino,
            hashlib.sha256(raw).hexdigest(),
        )
    except (TypeError, ValueError):
        raise StoreCorruptError("recovery intent is invalid") from None
    finally:
        os.close(descriptor)


def _existing_marker_kinds(root_fd: int) -> list[JournalKind]:
    kinds: list[JournalKind] = []
    for _name, kind, _label in _RECOVERY_JOURNALS:
        try:
            os.stat(_marker_name(kind), dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError:
            raise StoreCorruptError(
                "recovery intent cannot be inspected safely"
            ) from None
        kinds.append(kind)
    return kinds


def _recover_store_journal(
    root_fd: int,
    opened: dict[JournalKind, tuple[int, str]],
    expected: _RecoveryCandidate,
    output: Path,
) -> tuple[JournalRecovery, tuple[int, int, str]]:
    selected = opened.get(expected.kind)
    if selected is None:
        raise StoreCorruptError("recovery journal identity changed")
    descriptor, label = selected
    metadata = os.fstat(descriptor)
    try:
        path_metadata = os.stat(expected.name, dir_fd=root_fd, follow_symlinks=False)
    except OSError:
        raise StoreCorruptError(f"{label} identity changed during recovery") from None
    raw = _read_journal_bytes(descriptor, label=label)
    if (
        (path_metadata.st_dev, path_metadata.st_ino)
        != (metadata.st_dev, metadata.st_ino)
        or (metadata.st_dev, metadata.st_ino) != (expected.device, expected.inode)
        or len(raw) != expected.raw_size
        or hashlib.sha256(raw).hexdigest() != expected.raw_sha256
    ):
        raise StoreCorruptError(f"{label} changed during recovery")
    prefix = raw[: expected.prefix_size]
    if hashlib.sha256(prefix).hexdigest() != expected.prefix_sha256:
        raise StoreCorruptError(f"{label} prefix changed during recovery")
    prefixes = _accepted_prefixes(_read_recovery_journals(opened))
    if prefixes[expected.kind] != prefix:
        raise StoreCorruptError(f"{label} accepted prefix changed during recovery")
    _validate_recovery_cut(output, prefixes)
    _write_recovery_marker(root_fd, expected)
    marker_name = _marker_name(expected.kind)
    marker_metadata = os.stat(marker_name, dir_fd=root_fd, follow_symlinks=False)
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    marker_descriptor = os.open(marker_name, flags, dir_fd=root_fd)
    try:
        marker_raw = os.read(marker_descriptor, _RECOVERY_MARKER_MAX_BYTES + 1)
    finally:
        os.close(marker_descriptor)
    marker_identity = (
        marker_metadata.st_dev,
        marker_metadata.st_ino,
        hashlib.sha256(marker_raw).hexdigest(),
    )
    os.ftruncate(descriptor, expected.prefix_size)
    _recovery_failpoint("truncate")
    os.fsync(descriptor)
    _recovery_failpoint("journal_fsync")
    os.fsync(root_fd)
    _recovery_failpoint("parent_fsync")
    return expected.recovery, marker_identity


def _reconcile_recovery_marker(
    root_fd: int,
    opened: dict[JournalKind, tuple[int, str]],
    output: Path,
    candidate: _RecoveryCandidate,
) -> JournalRecovery:
    selected = opened.get(candidate.kind)
    if selected is None:
        raise StoreCorruptError("recovery journal identity changed")
    descriptor, label = selected
    metadata = os.fstat(descriptor)
    try:
        path_metadata = os.stat(candidate.name, dir_fd=root_fd, follow_symlinks=False)
    except OSError:
        raise StoreCorruptError("recovery journal identity changed") from None
    if (path_metadata.st_dev, path_metadata.st_ino) != (
        metadata.st_dev,
        metadata.st_ino,
    ) or (metadata.st_dev, metadata.st_ino) != (candidate.device, candidate.inode):
        raise StoreCorruptError("recovery journal identity changed")
    raw = _read_journal_bytes(descriptor, label=label)
    raw_digest = hashlib.sha256(raw).hexdigest()
    original = len(raw) == candidate.raw_size and raw_digest == candidate.raw_sha256
    prefix = len(raw) == candidate.prefix_size and raw_digest == candidate.prefix_sha256
    audit_present = False
    if (
        candidate.kind == "operations"
        and len(raw) >= candidate.prefix_size
        and hashlib.sha256(raw[: candidate.prefix_size]).hexdigest()
        == candidate.prefix_sha256
    ):
        try:
            events = _parse_events(raw)
            audit_present = any(
                event.event_id == candidate.event.event_id for event in events
            )
        except (OperationCorruptError, ValueError):
            audit_present = False
    if not (original or prefix or audit_present):
        raise StoreCorruptError("recovery journal conflicts with durable intent")
    prefixes = _accepted_prefixes(_read_recovery_journals(opened))
    prefixes[candidate.kind] = raw[: candidate.prefix_size]
    _validate_recovery_cut(output, prefixes)
    if original:
        os.ftruncate(descriptor, candidate.prefix_size)
        _recovery_failpoint("truncate")
    os.fsync(descriptor)
    _recovery_failpoint("journal_fsync")
    os.fsync(root_fd)
    _recovery_failpoint("parent_fsync")
    return candidate.recovery


def _finish_recovery_audit(
    root_fd: int,
    output: Path,
    candidate: _RecoveryCandidate,
    marker_identity: tuple[int, int, str],
) -> None:
    append_operation(output, candidate.event, _locked_root_fd=root_fd)
    _recovery_failpoint("audit_append")
    _recovery_failpoint("audit_fsync")
    try:
        metadata = os.stat(
            _marker_name(candidate.kind), dir_fd=root_fd, follow_symlinks=False
        )
    except OSError:
        raise StoreCorruptError("recovery intent identity changed") from None
    expected_device, expected_inode, expected_sha256 = marker_identity
    if (metadata.st_dev, metadata.st_ino) != (expected_device, expected_inode):
        raise StoreCorruptError("recovery intent identity changed")
    canonical = _marker_name(candidate.kind)
    quarantine = f".recovery-owned-{candidate.kind}-{secrets.token_hex(16)}"
    os.rename(canonical, quarantine, src_dir_fd=root_fd, dst_dir_fd=root_fd)
    try:
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            descriptor = os.open(quarantine, flags, dir_fd=root_fd)
        except OSError:
            raise StoreCorruptError("recovery intent identity changed") from None
        try:
            owned = os.fstat(descriptor)
            raw = os.read(descriptor, _RECOVERY_MARKER_MAX_BYTES + 1)
        finally:
            os.close(descriptor)
        if (owned.st_dev, owned.st_ino) != (
            expected_device,
            expected_inode,
        ) or hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise StoreCorruptError("recovery intent identity changed")
        _recovery_failpoint("marker_quarantine")
        try:
            os.stat(canonical, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise StoreCorruptError("recovery intent pathname was replaced")
        # Keep the completed intent under its random quarantine name: unlinking a
        # pathname cannot prove it still names the inode checked above.
        _recovery_failpoint("marker_unlink")
        os.fsync(root_fd)
    except BaseException:
        try:
            os.stat(canonical, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            try:
                os.rename(quarantine, canonical, src_dir_fd=root_fd, dst_dir_fd=root_fd)
            except OSError:
                pass
        except OSError:
            pass
        raise


def recover_store_tails(
    output_dir: Path, *, _only_kind: JournalKind | None = None
) -> tuple[JournalRecovery, ...]:
    """Recover exact validated tails through durable, restartable audit intents."""

    if not isinstance(output_dir, Path):
        raise TypeError("output_dir must be a Path")
    output = output_dir if output_dir.is_absolute() else output_dir.absolute()
    root_fd = _open_output(output, lock_operation=fcntl.LOCK_EX)
    recovered: list[JournalRecovery] = []
    try:
        marker_kinds = _existing_marker_kinds(root_fd)
        if _only_kind is not None and any(kind != _only_kind for kind in marker_kinds):
            raise StoreCorruptError("another journal recovery intent is pending")
        for kind in marker_kinds:
            candidate, marker_identity = _read_recovery_marker(root_fd, kind)
            opened = _open_existing_recovery_journals(root_fd)
            try:
                recovered.append(
                    _reconcile_recovery_marker(root_fd, opened, output, candidate)
                )
            finally:
                for descriptor, _label in opened.values():
                    os.close(descriptor)
            _finish_recovery_audit(root_fd, output, candidate, marker_identity)
        opened = _open_existing_recovery_journals(root_fd)
        try:
            raws = _read_recovery_journals(opened)
            prefixes = _accepted_prefixes(raws)
            _validate_recovery_cut(output, prefixes)
            candidates: list[_RecoveryCandidate] = []
            names = {kind: name for name, kind, _label in _RECOVERY_JOURNALS}
            for kind, raw in raws.items():
                if _only_kind is not None and kind != _only_kind:
                    continue
                descriptor, _label = opened[kind]
                item = _candidate(names[kind], kind, raw, os.fstat(descriptor))
                if item is not None:
                    candidates.append(item)
            order = {
                kind: index
                for index, (_name, kind, _label) in enumerate(_RECOVERY_JOURNALS)
            }
            candidates.sort(key=lambda item: order[item.kind])
            created: list[tuple[_RecoveryCandidate, tuple[int, int, str]]] = []
            for candidate in candidates:
                recovery, marker_identity = _recover_store_journal(
                    root_fd, opened, candidate, output
                )
                recovered.append(recovery)
                created.append((candidate, marker_identity))
        finally:
            for descriptor, _label in opened.values():
                os.close(descriptor)
        for candidate, marker_identity in created:
            _finish_recovery_audit(root_fd, output, candidate, marker_identity)
    finally:
        os.close(root_fd)
    order = {
        kind: index for index, (_name, kind, _label) in enumerate(_RECOVERY_JOURNALS)
    }
    return tuple(sorted(recovered, key=lambda item: order[item.journal_kind]))


def record_completed_slot(
    output_dir: str | os.PathLike[str],
    *,
    cutoff: datetime,
    policy_version: str,
    limit: int,
    observation_ids: list[str],
) -> None:
    """Durably mark a polling slot complete after all terminal observations exist."""

    if any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in observation_ids):
        raise ValueError("completed slot observation ID is invalid")
    line = canonical_json_bytes(
        {
            "cutoff_at": cutoff.isoformat().replace("+00:00", "Z"),
            "limit": limit,
            "observation_ids": observation_ids,
            "policy_version": policy_version,
        }
    )
    output = Path(output_dir)
    root_fd = _open_output(output)
    try:
        journal_fd = _open_journal(root_fd, "completed_slots.jsonl")
        try:
            # Both slot paths acquire completed_slots before results/artifacts;
            # recovery takes the exclusive root lock before any journal lock.
            _lock(journal_fd, fcntl.LOCK_EX)
            replays = _load_observations_on_cut(output, root_fd, observation_ids)
            _check_completed_slot_binding(replays, cutoff, policy_version)
            lines = _read_journal(journal_fd, label="completed slot journal")
            if line not in lines:
                _append_lines(journal_fd, [line], label="completed slot journal")
            else:
                os.fsync(journal_fd)
        finally:
            os.close(journal_fd)
    finally:
        os.close(root_fd)
