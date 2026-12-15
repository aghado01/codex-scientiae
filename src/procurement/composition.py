"""Default procurement application composition."""

from __future__ import annotations

import os
from pathlib import Path

from jsonl_engine.paths import find_repository_root
from procurement.application import ProcurementApplication
from procurement.configuration import DiscoverySettings, RuntimeSecrets, load_settings
from procurement.errors import ConfigurationError
from procurement.operations.acquisition import AcquisitionService
from procurement.operations.catalogs import ArticleCatalogService
from procurement.operations.discovery import DiscoveryService
from procurement.operations.enrich import ArticleEnrichmentService
from procurement.operations.inspect import ArticleInspectionService
from procurement.operations.local_import import LocalImportService
from procurement.operations.materialization import SourceMaterializationService
from procurement.operations.metadata import MetadataService
from procurement.operations.pdf_catalog import PdfShelfService
from procurement.operations.procure import ProcureService
from procurement.providers import (
    ProviderFactoryCatalog,
    get_builtin_provider_factory_catalog,
)
from procurement.providers.base import Capability, ProviderRole
from procurement.source.contracts import ArchiveLimits
from procurement.storage.acquisitions import AcquisitionStore
from procurement.storage.catalogs import ArticleCatalogRoots
from procurement.storage.roots import (
    ConfiguredRootError,
    ConfiguredRootKind,
    ProcurementRootCatalog,
)
from procurement.storage.source_deposits import SourceDepositStore
from procurement.transport.http import (
    HttpClient,
    RateLimiter,
    RequestPolicy,
    default_rate_clock_path,
)


def build_application(
    settings: DiscoverySettings | None = None,
    secrets: RuntimeSecrets | None = None,
    http: HttpClient | None = None,
    workspace_root: str | Path | None = None,
    provider_factories: ProviderFactoryCatalog | None = None,
) -> ProcurementApplication:
    """Construct the configured provider catalog and application services."""

    factories = (
        get_builtin_provider_factory_catalog()
        if provider_factories is None
        else provider_factories
    )
    if settings is None:
        root = _resolve_workspace_root(workspace_root)
        settings = load_settings(workspace_root=root)
        _validate_composition_settings(settings, factories)
    else:
        _validate_composition_settings(settings, factories)
        root = _resolve_workspace_root(workspace_root)
    staging_root = _resolve_configured_directory(
        root,
        settings.acquisition.staging_root,
        label="acquisition staging root",
        create=True,
    )
    catalog_roots = {
        catalog.name: str(
            _resolve_configured_directory(
                root,
                catalog.path,
                label=f"catalog {catalog.name!r}",
            )
        )
        for catalog in settings.acquisition.catalogs
    }
    local_inbox_roots = {
        inbox.name: str(
            _resolve_configured_directory(
                root,
                inbox.path,
                label=f"local inbox {inbox.name!r}",
                create=True,
            )
        )
        for inbox in settings.acquisition.local_inboxes
    }
    roots = ProcurementRootCatalog(
        staging_root,
        article_catalogs=catalog_roots,
        local_inboxes=local_inbox_roots,
    )
    try:
        roots.open()
    except (ConfiguredRootError, OSError, ValueError) as exc:
        raise ConfigurationError(
            f"configured procurement roots could not be pinned: {exc}"
        ) from exc

    secrets = secrets or RuntimeSecrets.from_environment()
    if http is None:
        rate_clock = _resolve_rate_clock_path(root, settings.acquisition.rate_clock_path)
        http = HttpClient(
            rate_limiter=RateLimiter(
                state_path=rate_clock,
                lock_timeout=settings.acquisition.lock_timeout_seconds,
            ),
        )
    try:
        provider_catalog = factories.build(
            settings.providers,
            http=http,
            secrets=secrets,
            artifact_limits=settings.acquisition.limits,
        )
        metadata = MetadataService(provider_catalog, settings.metadata_fallback_sources)
        policies = {}
        html_asset_policies = {}
        for binding in provider_catalog.bindings(capability=Capability.PLAN_ARTIFACT):
            provider_settings = settings.providers.get(binding.name)
            if provider_settings is not None:
                policies[binding.name] = RequestPolicy(
                    min_interval_seconds=provider_settings.min_interval_seconds,
                    jitter_seconds=provider_settings.jitter_seconds,
                    timeout_seconds=provider_settings.timeout_seconds,
                    max_attempts=provider_settings.max_attempts,
                    retry_rate_limits=provider_settings.retry_rate_limits,
                )
                if (
                    provider_settings.html_asset_min_interval_seconds is not None
                    or provider_settings.html_asset_jitter_seconds is not None
                ):
                    html_asset_policies[binding.name] = RequestPolicy(
                        min_interval_seconds=(
                            provider_settings.html_asset_min_interval_seconds
                            if provider_settings.html_asset_min_interval_seconds is not None
                            else provider_settings.min_interval_seconds
                        ),
                        jitter_seconds=(
                            provider_settings.html_asset_jitter_seconds
                            if provider_settings.html_asset_jitter_seconds is not None
                            else provider_settings.jitter_seconds
                        ),
                        timeout_seconds=provider_settings.timeout_seconds,
                        max_attempts=provider_settings.max_attempts,
                        retry_rate_limits=provider_settings.retry_rate_limits,
                    )
        article_catalog_roots = ArticleCatalogRoots(roots, workspace_root=root)
        catalog_service = ArticleCatalogService(article_catalog_roots)
        acquisition_store = AcquisitionStore(
            roots.staging,
            lock_timeout=settings.acquisition.lock_timeout_seconds,
        )
        acquisition_service = AcquisitionService(
            provider_catalog,
            http,
            acquisition_store,
            catalogs=article_catalog_roots,
            provider_policies=policies,
            html_asset_policies=html_asset_policies,
            maximum_expanded_source_bytes=settings.acquisition.limits.expanded_source_bytes,
        )
        local_import_service = LocalImportService(
            roots.descriptors(ConfiguredRootKind.LOCAL_INBOX),
            acquisition_store,
            settings.acquisition.limits,
            catalogs=article_catalog_roots,
        )
        source_store = SourceDepositStore(
            article_catalog_roots,
            lock_timeout=settings.acquisition.lock_timeout_seconds,
        )
        archive_limits = ArchiveLimits(
            max_archive_bytes=settings.acquisition.limits.source_bytes,
            max_gzip_payload_bytes=settings.acquisition.limits.expanded_source_bytes,
            max_extracted_bytes=settings.acquisition.limits.expanded_source_bytes,
            max_member_bytes=settings.acquisition.limits.expanded_source_bytes,
            max_entries=settings.acquisition.limits.archive_entries,
        )
        materialization_service = SourceMaterializationService(
            metadata,
            source_store,
            archive_limits=archive_limits,
            lock_timeout=settings.acquisition.lock_timeout_seconds,
            pdf_bytes=settings.acquisition.limits.pdf_bytes,
        )
        procure_service = ProcureService(acquisition_service, materialization_service)
        inspection_service = ArticleInspectionService(
            article_catalog_roots,
            archive_limits=archive_limits,
        )
        enrichment_service = ArticleEnrichmentService(metadata, source_store)
        pdf_shelf_service = PdfShelfService(article_catalog_roots, metadata=metadata)
        roots.assert_current()
        return ProcurementApplication(
            providers=provider_catalog,
            discovery=DiscoveryService(provider_catalog, settings.default_sources),
            metadata=metadata,
            http=http,
            roots=roots,
            acquisition=acquisition_service,
            local_import=local_import_service,
            catalogs=catalog_service,
            materialization=materialization_service,
            procure=procure_service,
            inspection=inspection_service,
            enrichment=enrichment_service,
            pdf_shelves=pdf_shelf_service,
        )
    except BaseException:
        roots.close()
        raise


def _validate_composition_settings(
    settings: DiscoverySettings,
    factories: ProviderFactoryCatalog,
) -> None:
    """Fail before runtime allocation when composition data cannot form the application."""

    configured = set(settings.providers)
    noncanonical = sorted(
        name for name in configured if not name or name != name.casefold()
    )
    if noncanonical:
        raise ConfigurationError(
            "provider configuration keys must be canonical lowercase names: "
            + ", ".join(noncanonical)
        )
    try:
        factories.validate_settings(settings.providers)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc

    declared = {definition.name: definition for definition in factories.definitions()}

    defaults = _canonical_provider_sequence(settings.default_sources, label="default_sources")
    if not defaults:
        raise ConfigurationError("default_sources must not be empty")
    if len(defaults) != len(set(defaults)):
        raise ConfigurationError("default_sources must not contain duplicates")
    unknown_defaults = set(defaults).difference(declared)
    if unknown_defaults:
        raise ConfigurationError(
            "default_sources contain unknown providers: "
            + ", ".join(sorted(unknown_defaults))
        )
    invalid_defaults = {
        name
        for name in defaults
        if Capability.SEARCH not in declared[name].capabilities
    }
    if invalid_defaults:
        raise ConfigurationError(
            "default_sources contain non-search providers: "
            + ", ".join(sorted(invalid_defaults))
        )

    fallbacks = _canonical_provider_sequence(
        settings.metadata_fallback_sources,
        label="metadata_fallback_sources",
    )
    if not fallbacks:
        raise ConfigurationError("metadata_fallback_sources must not be empty")
    if len(fallbacks) != len(set(fallbacks)):
        raise ConfigurationError("metadata_fallback_sources must not contain duplicates")
    unknown_fallbacks = set(fallbacks).difference(declared)
    if unknown_fallbacks:
        raise ConfigurationError(
            "metadata_fallback_sources contain unknown providers: "
            + ", ".join(sorted(unknown_fallbacks))
        )
    invalid_fallbacks = {
        name
        for name in fallbacks
        if ProviderRole.METADATA_AGGREGATOR not in declared[name].roles
    }
    if invalid_fallbacks:
        raise ConfigurationError(
            "metadata fallbacks must be metadata aggregators: "
            + ", ".join(sorted(invalid_fallbacks))
        )

    catalogs = [catalog.name.casefold() for catalog in settings.acquisition.catalogs]
    if not catalogs:
        raise ConfigurationError("acquisition settings require at least one catalog")
    if len(catalogs) != len(set(catalogs)):
        raise ConfigurationError("acquisition catalog names must be unique")

    inboxes = [inbox.name.casefold() for inbox in settings.acquisition.local_inboxes]
    if len(inboxes) != len(set(inboxes)):
        raise ConfigurationError("acquisition local inbox names must be unique")


def _canonical_provider_sequence(values: tuple[str, ...], *, label: str) -> tuple[str, ...]:
    """Validate ordered provider names without silently normalizing configuration."""

    invalid = [name for name in values if not name or name != name.casefold()]
    if invalid:
        raise ConfigurationError(
            f"{label} must contain canonical lowercase provider names: "
            + ", ".join(repr(name) for name in invalid)
        )
    return values


def _resolve_workspace_root(value: str | Path | None) -> Path:
    """Resolve one physical workspace root before allocating runtime dependencies."""

    configured = value if value is not None else os.environ.get("CDXSCI_ROOT")
    requested = Path(configured) if configured is not None else Path(find_repository_root())
    requested = requested.absolute()
    if not requested.is_dir():
        raise ConfigurationError(f"procurement workspace root is not a directory: '{requested}'")
    resolved = requested.resolve(strict=True)
    if os.path.normcase(str(requested)) != os.path.normcase(str(resolved)):
        raise ConfigurationError(
            f"procurement workspace root must not traverse a link: '{requested}'"
        )
    return resolved


def _resolve_rate_clock_path(root: Path, configured: str | None) -> Path:
    """Resolve the HTTP rate-clock file with env override, config setting, then workspace default."""

    if os.environ.get("CDXSCI_PROCUREMENT_RATE_CLOCK", "").strip():
        return default_rate_clock_path(root)
    if configured is None:
        return default_rate_clock_path(root)
    relative = Path(configured)
    if relative.is_absolute() or "\\" in configured or not configured.strip():
        raise ConfigurationError(
            f"rate_clock_path must be a non-empty relative path: {configured!r}"
        )
    lexical = (root / relative).absolute()
    try:
        lexical.relative_to(root)
    except ValueError as exc:
        raise ConfigurationError(
            f"rate_clock_path escapes the workspace: {configured!r}"
        ) from exc
    return lexical


def _resolve_configured_directory(
    root: Path, value: str, *, label: str, create: bool = False
) -> Path:
    """Resolve one configured relative directory and confine it to the workspace."""

    relative = Path(value)
    if relative.is_absolute() or "\\" in value or not value.strip():
        raise ConfigurationError(f"{label} must be a non-empty relative path: {value!r}")
    lexical = (root / relative).absolute()
    if create:
        try:
            lexical.relative_to(root)
        except ValueError as exc:
            raise ConfigurationError(
                f"{label} escapes the workspace: {value!r}"
            ) from exc
        lexical.mkdir(parents=True, exist_ok=True)
    try:
        resolved = lexical.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise ConfigurationError(f"{label} escapes or is missing from the workspace: {value!r}") from exc
    if not resolved.is_dir() or os.path.normcase(str(lexical)) != os.path.normcase(str(resolved)):
        raise ConfigurationError(f"{label} must be a physical workspace directory: {value!r}")
    info = resolved.lstat()
    if getattr(info, "st_file_attributes", 0) & 0x400:
        raise ConfigurationError(f"{label} must not be a reparse point: {value!r}")
    return resolved
