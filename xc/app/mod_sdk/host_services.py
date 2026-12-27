"""Lazy host SDK exports for bundled Mods; avoid initializing unrelated services."""

from __future__ import annotations

from importlib import import_module
from types import MappingProxyType
from typing import Any

# Only these explicit names are public. Never enumerate the target modules.
_SERVICES = {
    "app.application.lan_app_service": ("list_lan_facade_registry",),
    "app.application.market_account": (
        "_authorization_from_request",
        "_proxy_json",
        "session_id_from_request",
    ),
    "app.application.modstore_conversation_app": ("complete_mod_json",),
    "app.application.office_plaintext_generate": (
        "resolve_pdf_document_spec",
        "resolve_presentation_spec",
        "resolve_table_spec",
        "resolve_word_document_spec",
    ),
    "app.application.tabular_document": ("read_document_facts_page",),
    "app.application.tabular_workbook": ("read_workbook_facts",),
    "app.application.user_cs_demand_intake_bridge": (
        "mark_demand_intake_sent",
        "normalize_demand_intake_result",
    ),
    "app.bootstrap": ("get_shipment_application_service_core",),
    "app.db": ("SessionLocal",),
    "app.db.models.product": ("Product",),
    "app.db.session": ("get_db",),
    "app.domain.employee.events": ("TRIGGER_KEY_EVENT_MAP",),
    "app.domain.neuro.processors.coordinator": ("get_processor_coordinator",),
    "app.domain.shared_services.kitten_ai_document.pickup": ("store_document_pickup",),
    "app.domain.shared_services.service_contract_fill": (
        "build_contract_wechat_hint",
        "build_merged_fields",
        "contract_assets_dir",
        "generate_contract_docx",
        "generated_contracts_dir",
        "list_field_schema",
        "load_field_overrides",
        "save_field_overrides",
    ),
    "app.domain.shared_services.user_cs_change_request": (
        "build_change_request_wechat_message",
        "build_ops_dispatch_task_description",
        "create_change_request",
        "list_change_requests",
        "mark_change_request_ops_dispatched",
        "mark_change_request_wechat_notified",
        "update_change_request_status",
    ),
    "app.domain.shared_services.user_cs_connected_welcome": ("maybe_send_connected_welcome",),
    "app.domain.shared_services.user_cs_crm_store": (
        "CrmSyncError",
        "get_crm_bundle_for_market_user",
        "pull_external_crm_for_market_user",
        "push_external_crm_for_market_user",
        "sync_crm_from_pipeline_doc",
    ),
    "app.domain.shared_services.user_cs_delivery": (
        "apply_contract_snapshot_to_doc",
        "build_delivery_progress_message",
        "ensure_delivery_on_doc",
        "try_confirm_payment_and_invoice",
        "update_delivery_plan",
    ),
    "app.domain.shared_services.user_cs_delivery_signoff": (
        "confirm_signoff",
        "create_signoff_request",
    ),
    "app.domain.shared_services.user_cs_demand_form": (
        "apply_landing_submission_to_pipeline",
        "build_intake_form_url",
        "fetch_submission_by_audit_code",
        "redeem_submission_by_audit_code",
        "sync_intake_from_market_if_newer",
        "verify_webhook_secret",
    ),
    "app.domain.shared_services.user_cs_employee_runner": ("run_user_cs_employee",),
    "app.domain.shared_services.user_cs_enterprise_credentials": (
        "get_enterprise_credentials",
        "issue_enterprise_credentials",
    ),
    "app.domain.shared_services.user_cs_intake_finalize": ("finalize_intake_submission",),
    "app.domain.shared_services.user_cs_intake_notice": (
        "_primary_contact_name",
        "build_intake_form_notice_message",
        "maybe_send_intake_form_notice",
    ),
    "app.domain.shared_services.user_cs_landing_crm": ("apply_landing_submission_to_funnel",),
    "app.domain.shared_services.user_cs_pipeline": (
        "PIPELINE_STAGES",
        "PipelineCrmGateError",
        "analyze_customer_pipeline",
        "apply_pipeline_stage",
        "auto_advance_pipeline_if_ready",
        "build_pipeline_funnel_summary",
        "list_pipeline_client_summaries",
        "load_pipeline",
        "mutate_pipeline",
        "repair_all_pipelines",
        "repair_pipeline_crm",
        "save_pipeline",
        "set_pipeline_stage",
        "update_pipeline_progress",
    ),
    "app.domain.shared_services.user_cs_software_delivery": ("notify_software_delivery",),
    "app.fastapi_routes.ai_assistant": ("compat_purchase_units_by_name",),
    "app.fastapi_routes.domains.agent.route_support": ("request_runtime_context",),
    "app.fastapi_routes.domains.customer.customer_routes": (
        "customers_create",
        "customers_delete",
        "customers_get_one",
        "customers_update",
    ),
    "app.fastapi_routes.domains.product.catalog_routes": (
        "products_add",
        "products_batch_delete",
        "products_delete",
        "products_export_docx",
        "products_get_by_id",
        "products_update",
        "purchase_units_list",
        "shipment_records_units",
    ),
    "app.fastapi_routes.domains.product.product_routes": (
        "products_batch",
        "products_export_xlsx",
        "products_product_names",
        "products_product_names_search",
    ),
    "app.fastapi_routes.domains.shipment.shipment_orders": (
        "orders_next_number_under_api",
        "shipment_download",
    ),
    "app.fastapi_routes.lan_admin_routes": (
        "AccessRequestReview",
        "IssueKeyRequest",
        "approve_access_request_endpoint",
        "issue_key_endpoint",
        "kick_session_endpoint",
        "list_access_requests_endpoint",
        "list_allowlist_endpoint",
        "list_audit_endpoint",
        "list_keys_endpoint",
        "list_sessions_endpoint",
        "reject_access_request_endpoint",
        "require_admin",
        "revoke_allowlist_endpoint",
        "revoke_key_endpoint",
        "whoami",
    ),
    "app.fastapi_routes.lan_routes": (
        "AccessRequestPayload",
        "ActivateRequest",
        "activate",
        "host_info",
        "logout",
        "my_access_request",
        "request_access",
        "status",
    ),
    "app.fastapi_routes.lan_settings_routes": (
        "LanSettingsUpdate",
        "get_settings",
        "update_settings",
    ),
    "app.fastapi_routes.model_payment": (
        "alipay_trade_notify",
        "checkout",
        "close_trade",
        "diagnostics",
        "entitlements",
        "get_plans",
        "query_trade",
        "refund_query",
        "refund_trade",
    ),
    "app.infrastructure.auth.agent_mod_scope": ("AgentModAuthorizationError",),
    "app.infrastructure.auth.db_token": ("verify_db_read_token_header",),
    "app.infrastructure.auth.dependencies": ("resolve_session_user",),
    "app.infrastructure.document_parsing.native": ("read_native_document",),
    "app.infrastructure.excel.workbook_parts": ("printer_settings_facts",),
    "app.infrastructure.llm.client": ("get_llm_client", "resolve_chat_model"),
    "app.infrastructure.mods.mod_manager": ("import_mod_backend_py",),
    "app.infrastructure.mods.registry": ("get_mod_registry",),
    "app.infrastructure.persistence.compat_db.product_queries": ("_load_products_list_impl_pg",),
    "app.infrastructure.persistence.compat_db.queries": (
        "_customer_row_matches_keyword",
        "_customers_schema_hint_if_empty",
        "_load_customers_rows",
    ),
    "app.infrastructure.repositories.product_repository_impl": ("SQLAlchemyProductRepository",),
    "app.infrastructure.repositories.shipment_repository_impl": ("SQLAlchemyShipmentRepository",),
    "app.infrastructure.workspace": ("workspace_root",),
    "app.mod_sdk.neuro_bus_runtime": ("publish_host_neuro_event",),
    "app.neuro_bus.application_neuro_bridge": ("publish_neuro_event",),
    "app.neuro_bus.bus": ("get_neuro_bus",),
    "app.neuro_bus.bus_setup": ("get_neuro_bus_manager", "setup_neuro_bus", "teardown_neuro_bus"),
    "app.neuro_bus.domains.domains_base": ("get_domain_registry",),
    "app.neuro_bus.events.events_base": ("EventPriority", "NeuroEvent"),
    "app.neuro_bus.integrations.fastapi_integration": ("get_neurobus_health",),
}
_ALIASES = {
    "_shared_resolve_table_spec": (
        "app.application.office_plaintext_generate",
        "resolve_table_spec",
    ),
    "approval_workspace_app_service": ("app.application.approval_workspace_app_service", ""),
    "get_desktop_automation_service": (
        "app.domain.shared_services.wechat_delivery",
        "get_wechat_sender",
    ),
    "get_settings_view": ("app.fastapi_routes.lan_settings_routes", "get_settings"),
    "store_office_document_result": (
        "app.application.tools.workflow_tools.documents",
        "_store_result",
    ),
    "svc": ("app.application.approval_workspace_app_service", ""),
    "tabular_column_keys": ("app.infrastructure.document_parsing.delimited", "column_keys"),
    "update_settings_view": ("app.fastapi_routes.lan_settings_routes", "update_settings"),
}
_EXPORTS = MappingProxyType(
    {name: (module, name) for module, names in _SERVICES.items() for name in names} | _ALIASES
)
del _SERVICES, _ALIASES, MappingProxyType

__all__: list[str] = sorted(_EXPORTS)


def __getattr__(name: str) -> Any:
    try:
        module_name, attribute = _EXPORTS[name]
    except KeyError as exc:
        raise AttributeError(name) from exc
    module = import_module(module_name)
    return getattr(module, attribute) if attribute else module


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
