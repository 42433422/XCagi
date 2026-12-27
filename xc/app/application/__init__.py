"""Public application services, loaded only when the caller requests that domain.

Tool workers import a small application submodule under a deadline. Importing
this package must not preload unrelated document, spreadsheet, desktop, or
customer services. Explicit lazy exports preserve the existing public API and
module attributes used by pytest and framework dependency overrides.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .ai_chat_app_service import (
        AIChatApplicationService as AIChatApplicationService,
        get_ai_chat_app_service as get_ai_chat_app_service,
    )
    from .auth_app_service import (
        AuthApplicationService as AuthApplicationService,
        get_auth_app_service as get_auth_app_service,
    )
    from .conversation_app_service import (
        ConversationApplicationService as ConversationApplicationService,
        get_conversation_app_service as get_conversation_app_service,
    )
    from .customer_app_service import (
        CustomerApplicationService as CustomerApplicationService,
        get_customer_app_service as get_customer_app_service,
    )
    from .excel_vector_app_service import (
        ExcelVectorIngestApplicationService as ExcelVectorIngestApplicationService,
        ExcelVectorSearchApplicationService as ExcelVectorSearchApplicationService,
        get_excel_vector_ingest_app_service as get_excel_vector_ingest_app_service,
        get_excel_vector_search_app_service as get_excel_vector_search_app_service,
    )
    from .extract_log_app_service import (
        ExtractLogApplicationService as ExtractLogApplicationService,
        get_extract_log_app_service as get_extract_log_app_service,
    )
    from .file_analysis_app_service import (
        FileAnalysisService as FileAnalysisService,
        get_file_analysis_app_service as get_file_analysis_app_service,
    )
    from .material_app_service import (
        MaterialApplicationService as MaterialApplicationService,
        get_material_app_service as get_material_app_service,
        get_material_application_service as get_material_application_service,
    )
    from .ocr_app_service import (
        OCRApplicationService as OCRApplicationService,
        get_ocr_application_service as get_ocr_application_service,
    )
    from .print_app_service import (
        PrintApplicationService as PrintApplicationService,
        get_print_application_service as get_print_application_service,
    )
    from .product_app_service import (
        ProductApplicationService as ProductApplicationService,
        get_product_app_service as get_product_app_service,
        get_product_application_service as get_product_application_service,
    )
    from .product_import_app_service import (
        ProductImportApplicationService as ProductImportApplicationService,
        get_product_import_application_service as get_product_import_application_service,
    )
    from .shipment_app_service import (
        ShipmentApplicationService as ShipmentApplicationService,
        get_shipment_application_service as get_shipment_application_service,
    )
    from .template_app_service import (
        TemplateApplicationService as TemplateApplicationService,
        get_template_app_service as get_template_app_service,
    )
    from .unit_products_import_app_service import (
        UnitProductsImportService as UnitProductsImportService,
        get_unit_products_import_app_service as get_unit_products_import_app_service,
    )
    from .user_app_service import (
        UserApplicationService as UserApplicationService,
        get_user_app_service as get_user_app_service,
    )
    from .user_memory_vector_app_service import (
        UserMemoryRagApplicationService as UserMemoryRagApplicationService,
        UserMemoryVectorIngestApplicationService as UserMemoryVectorIngestApplicationService,
        get_user_memory_rag_app_service as get_user_memory_rag_app_service,
        get_user_memory_vector_ingest_app_service as get_user_memory_vector_ingest_app_service,
    )
    from .user_preference_app_service import (
        UserPreferenceApplicationService as UserPreferenceApplicationService,
        get_user_preference_app_service as get_user_preference_app_service,
    )
    from . import (
        ai_chat_helpers,
        employee_pack_runner,
        excel_template_http_app_service,
        facades,
        ocr_app_service,
        print_app_service,
        session_account_meta,
        xcmax_sync_app,
    )


def _package_api(namespace: dict[str, Any], extra=(), *, relocated=False):
    """Keep the worker bootstrap lazy, including the native export catalog."""
    package = namespace["__name__"]

    def exports():
        if "_SERVICE_EXPORTS" not in namespace:
            from xcagi_core import package_exports

            services = package_exports(package)
            namespace.update(
                __all__=list(services),
                _MODULE_EXPORTS=frozenset(services.values()).union(extra),
                _SERVICE_EXPORTS=services,
            )
        return namespace["_SERVICE_EXPORTS"]

    def resolve(name: str) -> Any:
        module = exports().get(name)
        if name in {"__all__", "_SERVICE_EXPORTS", "_MODULE_EXPORTS"}:
            return namespace[name]
        if module is not None:
            return getattr(import_module(f"{package}.{module}"), name)
        if name in namespace["_MODULE_EXPORTS"]:
            value = import_module(f"{package}.{name}")
            namespace[name] = value
            return value
        if relocated:
            import sys

            for prefix in ("app.domain.app_pure", "app.domain.shared_services"):
                try:
                    value = import_module(f"{prefix}.{name}")
                except ModuleNotFoundError:
                    continue
                sys.modules[f"{package}.{name}"] = namespace[name] = value
                return value
        raise AttributeError(f"module {package!r} has no attribute {name!r}")

    def names():
        exports()
        return sorted(namespace.keys() | namespace["_SERVICE_EXPORTS"].keys() | namespace["_MODULE_EXPORTS"])

    return resolve, names


__getattr__, __dir__ = _package_api(
    globals(),
    (
        "ai_chat_helpers",
        "chat_business_safety",
        "employee_pack_runner",
        "excel_template_http_app_service",
        "facades",
        "session_account_meta",
        "xcmax_sync_app",
    ),
    relocated=True,
)
