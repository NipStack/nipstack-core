"""Build the immutable offline admission snapshot from 30C and 50E."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import Literal

from nipstack_core.connectors._capabilities import (
    CapabilitySnapshot,
    HTTPForm,
    HTTPOption,
    HTTPStrategy,
    SSHDriver,
    SSHOperation,
)
from nipstack_core.contracts.errors import NipStackCoreUsageError
from nipstack_core.contracts.identities import _validate_text
from nipstack_core.execution._feature_pipeline import PreparedFeature, prepare_feature
from nipstack_core.parsers._contracts import ParserError, ParserErrorCode
from nipstack_core.parsers._registry import ParserRegistry
from nipstack_core.validation._errors import ObservationSchemaError

from ._load_types import LoadedProfile, LoadLimits
from .actions import ActionDefinition, CLIActionDefinition, HTTPActionDefinition
from .profile import FingerprintDefinition, ProfileDefinition
from .registry import PreparedProfileSet
from .validation import PreparationIssue

AdmissionCode = Literal[
    "NO_FEATURES",
    "STRUCTURAL_LIMIT",
    "ACQUISITION_INCOMPATIBLE",
    "FINGERPRINT_INVALID",
    "PARSER_DECLARATION_INVALID",
    "TEMPLATE_INVALID",
    "SCHEMA_INVALID",
    "PARSER_RESOURCE_LIMIT",
    "SCHEMA_RESOURCE_LIMIT",
    "CONNECTOR_UNAVAILABLE",
    "DRIVER_UNAVAILABLE",
    "AUTH_STRATEGY_UNAVAILABLE",
    "PARSER_UNAVAILABLE",
]
_Limit = Literal[
    "max_actions", "max_features", "max_resource_files", "max_resource_bytes", "max_total_bytes"
]
_AcquisitionRequirement = SSHOperation | HTTPForm | HTTPOption | Literal["source_text"]
_LookupStatus = Literal["ADMITTED", "INVALID", "UNAVAILABLE", "CONFLICT", "UNKNOWN"]

_MESSAGES: Mapping[AdmissionCode, str] = {
    "NO_FEATURES": "The Profile declares no Features.",
    "STRUCTURAL_LIMIT": "The Profile exceeds a structural admission limit.",
    "ACQUISITION_INCOMPATIBLE": "The registered acquisition capabilities do not cover the Profile.",
    "FINGERPRINT_INVALID": "The Profile fingerprint criteria are invalid.",
    "PARSER_DECLARATION_INVALID": "The Feature parser declaration is invalid.",
    "TEMPLATE_INVALID": "The Feature parser template is invalid.",
    "SCHEMA_INVALID": "The Feature Observation Schema is invalid or unsupported.",
    "PARSER_RESOURCE_LIMIT": "The Feature exceeds a parser preparation limit.",
    "SCHEMA_RESOURCE_LIMIT": "The Feature exceeds a Schema preparation limit.",
    "CONNECTOR_UNAVAILABLE": "The declared Connector is unavailable.",
    "DRIVER_UNAVAILABLE": "The required SSH driver is unavailable.",
    "AUTH_STRATEGY_UNAVAILABLE": "The required HTTP authentication strategy is unavailable.",
    "PARSER_UNAVAILABLE": "The declared parser engine is unavailable.",
}
_UNAVAILABLE: frozenset[AdmissionCode] = frozenset(
    {
        "CONNECTOR_UNAVAILABLE",
        "DRIVER_UNAVAILABLE",
        "AUTH_STRATEGY_UNAVAILABLE",
        "PARSER_UNAVAILABLE",
    }
)
_PARSER_REJECTIONS: Mapping[ParserErrorCode, AdmissionCode] = {
    "INVALID_ARGUMENT": "PARSER_DECLARATION_INVALID",
    "INVALID_TEMPLATE": "TEMPLATE_INVALID",
    "ENGINE_UNAVAILABLE": "PARSER_UNAVAILABLE",
    "RESOURCE_LIMIT": "PARSER_RESOURCE_LIMIT",
}


@dataclass(frozen=True, slots=True, kw_only=True)
class AdmissionIssue:
    """Fixed diagnostic data, with a zero-based lexical Action or Feature ordinal."""

    code: AdmissionCode
    profile_id: str = field(repr=False)
    action_ordinal: int | None = None
    feature_ordinal: int | None = None
    detail: _Limit | _AcquisitionRequirement | None = None

    @property
    def message(self) -> str:
        return _MESSAGES[self.code]


_Issue = PreparationIssue | AdmissionIssue


@dataclass(frozen=True, slots=True)
class AcquisitionBinding:
    """Static identity of a resolved variant, not proof of runtime adapter identity."""

    family: Literal["ssh", "http"]
    provider_id: str = field(repr=False)
    selector: str = field(repr=False)


@dataclass(frozen=True, slots=True, eq=False)
class ValidatedProfile:
    loaded: LoadedProfile = field(repr=False)
    features: Mapping[str, PreparedFeature] = field(repr=False)
    binding: AcquisitionBinding

    def __post_init__(self) -> None:
        object.__setattr__(self, "features", MappingProxyType(dict(self.features)))


@dataclass(frozen=True, slots=True, kw_only=True, eq=False)
class ProfileLookup:
    status: _LookupStatus
    profile: ValidatedProfile | None = field(default=None, repr=False)
    issues: tuple[_Issue, ...] = ()


@dataclass(frozen=True, slots=True, init=False, eq=False)
class ProfileRegistry:
    """Admit complete Profiles offline within one explicit capability composition."""

    profiles: Mapping[str, ValidatedProfile] = field(repr=False)
    issues: tuple[_Issue, ...] = field(repr=False)
    _rejected: Mapping[str, ProfileLookup] = field(repr=False)

    def __init__(
        self,
        *,
        prepared: PreparedProfileSet,
        parser_registry: ParserRegistry,
        capabilities: CapabilitySnapshot,
        limits: LoadLimits,
    ) -> None:
        _validate_configuration(prepared, parser_registry, capabilities, limits)
        admitted: dict[str, ValidatedProfile] = {}
        rejected: dict[str, ProfileLookup] = {}
        issues: list[_Issue] = list(prepared.issues)
        for issue in prepared.issues:
            profile_id = issue.profile_id
            if profile_id is None or profile_id in rejected:
                continue
            lookup = prepared.lookup(profile_id)
            if lookup.status not in ("INVALID", "CONFLICT"):
                raise RuntimeError("A rejected preparation issue has no rejected lookup.")
            rejected[profile_id] = ProfileLookup(status=lookup.status, issues=lookup.issues)

        for profile_id, loaded in prepared.profiles.items():
            result = _admit(loaded, parser_registry, capabilities, limits)
            if isinstance(result, AdmissionIssue):
                issues.append(result)
                rejected[profile_id] = ProfileLookup(
                    status="UNAVAILABLE" if result.code in _UNAVAILABLE else "INVALID",
                    issues=(result,),
                )
            else:
                admitted[profile_id] = result
        object.__setattr__(self, "profiles", MappingProxyType(admitted))
        object.__setattr__(self, "issues", tuple(issues))
        object.__setattr__(self, "_rejected", MappingProxyType(rejected))

    def lookup(self, profile_id: str) -> ProfileLookup:
        """Look up an exact opaque ID within this snapshot only."""
        _validate_text(profile_id, "profile_id")
        profile = self.profiles.get(profile_id)
        if profile is not None:
            return ProfileLookup(status="ADMITTED", profile=profile)
        rejected = self._rejected.get(profile_id)
        if rejected is not None:
            return rejected
        return ProfileLookup(status="UNKNOWN")


def _validate_configuration(
    prepared: PreparedProfileSet,
    parser_registry: ParserRegistry,
    capabilities: CapabilitySnapshot,
    limits: LoadLimits,
) -> None:
    if not isinstance(prepared, PreparedProfileSet):
        raise NipStackCoreUsageError("Profile admission requires a PreparedProfileSet.")
    if type(capabilities) is not CapabilitySnapshot:
        raise NipStackCoreUsageError("Profile admission requires a CapabilitySnapshot.")
    capabilities._validate()
    if type(limits) is not LoadLimits:
        raise NipStackCoreUsageError("Profile admission requires LoadLimits.")
    for policy in fields(LoadLimits):
        value = getattr(limits, policy.name, None)
        if type(value) is not int or value <= 0:
            raise NipStackCoreUsageError("Profile admission limits must be positive integers.")
    if not isinstance(parser_registry, ParserRegistry):
        raise NipStackCoreUsageError("Profile admission requires a ParserRegistry.")
    try:
        parser_registry._validate_registrations()
    except ParserError as error:
        if error.code != "INVALID_ARGUMENT":
            raise
    else:
        return
    raise NipStackCoreUsageError("Parser registry configuration is invalid.")


def _admit(
    loaded: LoadedProfile,
    parsers: ParserRegistry,
    capabilities: CapabilitySnapshot,
    limits: LoadLimits,
) -> ValidatedProfile | AdmissionIssue:
    profile = loaded.definition
    profile_id = profile.profile_id
    if not profile.features:
        return AdmissionIssue(code="NO_FEATURES", profile_id=profile_id)
    exceeded = _exceeded_limit(loaded, limits)
    if exceeded is not None:
        return AdmissionIssue(code="STRUCTURAL_LIMIT", profile_id=profile_id, detail=exceeded)
    if profile.fingerprint is not None and not _valid_fingerprint(profile.fingerprint):
        return AdmissionIssue(code="FINGERPRINT_INVALID", profile_id=profile_id)
    binding = _check_acquisition(profile, capabilities)
    if isinstance(binding, AdmissionIssue):
        return binding

    features: dict[str, PreparedFeature] = {}
    for ordinal, feature_id in enumerate(sorted(profile.features)):
        if type(feature_id) is not str:
            return AdmissionIssue(
                code="PARSER_DECLARATION_INVALID", profile_id=profile_id, feature_ordinal=ordinal
            )
        try:
            feature = prepare_feature(
                loaded,
                feature_id=feature_id,
                parser_registry=parsers,
                max_template_resource_bytes=limits.max_resource_bytes,
            )
        except ParserError as error:
            parser_code = _PARSER_REJECTIONS.get(error.code)
            if parser_code is None:
                raise
            code: AdmissionCode = parser_code
        except ObservationSchemaError as error:
            if error.code == "INVALID_SCHEMA":
                code = "SCHEMA_INVALID"
            elif error.code == "RESOURCE_LIMIT":
                code = "SCHEMA_RESOURCE_LIMIT"
            else:
                raise
        else:
            features[feature_id] = feature
            continue
        return AdmissionIssue(code=code, profile_id=profile_id, feature_ordinal=ordinal)
    return ValidatedProfile(loaded, features, binding)


def _exceeded_limit(loaded: LoadedProfile, limits: LoadLimits) -> _Limit | None:
    if len(loaded.definition.actions) > limits.max_actions:
        return "max_actions"
    if len(loaded.definition.features) > limits.max_features:
        return "max_features"
    if len(loaded.resources) > limits.max_resource_files:
        return "max_resource_files"
    total = 0
    for resource in loaded.resources.values():
        size = len(resource)
        if size > limits.max_resource_bytes:
            return "max_resource_bytes"
        total += size
    if total > limits.max_total_bytes:
        return "max_total_bytes"
    return None


def _valid_fingerprint(fingerprint: FingerprintDefinition) -> bool:
    include, exclude = fingerprint.include, fingerprint.exclude
    if not include or len(include) + len(exclude) > 32:
        return False
    for criteria in (include, exclude):
        if not _valid_criteria(criteria):
            return False
    return not any(excluded in included for included in include for excluded in exclude)


def _valid_criteria(criteria: Sequence[str]) -> bool:
    for criterion in criteria:
        if not isinstance(criterion, str) or len(criterion) > 256:
            return False
        try:
            _validate_text(criterion, "fingerprint criterion")
        except NipStackCoreUsageError:
            return False
        if len(criterion.encode("utf-8", errors="strict")) > 256:
            return False
    return len(set(criteria)) == len(criteria)


def _check_acquisition(
    profile: ProfileDefinition, capabilities: CapabilitySnapshot
) -> AcquisitionBinding | AdmissionIssue:
    connection = profile.connection
    profile_id = profile.profile_id
    variant: SSHDriver | HTTPStrategy | None
    family = connection.connector
    if family == "ssh":
        provider = capabilities.ssh
        if provider is None:
            return AdmissionIssue(code="CONNECTOR_UNAVAILABLE", profile_id=profile_id)
        provider_id = provider.provider_id
        selector = connection.driver if connection.driver is not None else provider.default_driver
        variant = provider.drivers.get(selector) if selector is not None else None
        if variant is None or selector is None:
            return AdmissionIssue(code="DRIVER_UNAVAILABLE", profile_id=profile_id)
        if connection.session_setup and "session_setup" not in variant.operations:
            return AdmissionIssue(
                code="ACQUISITION_INCOMPATIBLE", profile_id=profile_id, detail="session_setup"
            )
    elif family == "http":
        http = capabilities.http
        if http is None:
            return AdmissionIssue(code="CONNECTOR_UNAVAILABLE", profile_id=profile_id)
        provider_id = http.provider_id
        selector = (
            connection.authentication
            if connection.authentication is not None
            else http.default_strategy
        )
        variant = http.strategies.get(selector) if selector is not None else None
        if variant is None or selector is None:
            return AdmissionIssue(code="AUTH_STRATEGY_UNAVAILABLE", profile_id=profile_id)
    else:
        raise RuntimeError("A prepared Profile has an unsupported Connector family.")

    for ordinal, action_id in enumerate(sorted(profile.actions)):
        requirement = _unsupported_action(profile.actions[action_id], variant)
        if requirement is not None:
            return AdmissionIssue(
                code="ACQUISITION_INCOMPATIBLE",
                profile_id=profile_id,
                action_ordinal=ordinal,
                detail=requirement,
            )
    # Every admitted Profile has a Feature with at least one source-text input.
    if not variant.source_text:
        return AdmissionIssue(
            code="ACQUISITION_INCOMPATIBLE", profile_id=profile_id, detail="source_text"
        )
    return AcquisitionBinding(family, provider_id, selector)


def _unsupported_action(
    action: ActionDefinition, variant: SSHDriver | HTTPStrategy
) -> _AcquisitionRequirement | None:
    if isinstance(variant, SSHDriver) and isinstance(action, CLIActionDefinition):
        if action.context is not None:
            if action.context.enter and "context_enter" not in variant.operations:
                return "context_enter"
            if action.context.exit and "context_exit" not in variant.operations:
                return "context_exit"
        return None
    if not isinstance(variant, HTTPStrategy) or not isinstance(action, HTTPActionDefinition):
        raise RuntimeError("The declared Action does not match the resolved Connector family.")

    request = action.request
    form: HTTPForm
    if request.method == "GET":
        form = "get"
    elif request.method == "POST":
        form = "post_without_body" if request.body is None else "post_with_json_body"
    else:
        raise RuntimeError("A prepared HTTP Action has an unsupported method.")
    options = variant.request_forms.get(form)
    if options is None:
        return form
    if request.query and "query" not in options:
        return "query"
    headers = {name.lower() for name in request.headers or ()}
    for name, option in _HTTP_HEADER_OPTIONS:
        if name in headers and option not in options:
            return option
    return None


_HTTP_HEADER_OPTIONS: tuple[tuple[str, HTTPOption], ...] = (
    ("accept", "accept"),
    ("content-type", "content_type"),
)
