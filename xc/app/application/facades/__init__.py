"""Domain facade exports, loaded only for the requested capability.

Tool dispatch must not initialize unrelated reporting, desktop, printing, or
spreadsheet facades. Existing names and dotted dependency overrides remain valid."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.application import _package_api

if TYPE_CHECKING:
    from app.application.facades.ai_conversation_facade import (
        AIConversationService as AIConversationService,
    )
    from app.application.facades.conversation_facade import (
        get_conversation_service as get_conversation_service,
        get_data_analysis_service as get_data_analysis_service,
        get_user_preference_service as get_user_preference_service,
    )
    from app.application.facades.excel_facade import (
        get_ai_product_parser as get_ai_product_parser,
        get_product_import_service as get_product_import_service,
    )
    from app.application.facades.intent_facade import (
        BertIntentClassifier as BertIntentClassifier,
    )
    from app.application.facades.inventory_facade import (
        InventoryService as InventoryService,
        PurchaseService as PurchaseService,
        ReportService as ReportService,
    )
    from app.application.facades.kitten_facade import (
        FinancialReportPlugin as FinancialReportPlugin,
        InventoryValuationPlugin as InventoryValuationPlugin,
        KittenReportExportService as KittenReportExportService,
        analysis_save_service as analysis_save_service,
        build_kitten_business_snapshot as build_kitten_business_snapshot,
        build_kitten_docx as build_kitten_docx,
        chart_service as chart_service,
        generate_office_file as generate_office_file,
        pop_document_pickup as pop_document_pickup,
    )
    from app.application.facades.mobile_relay_facade import (
        MobileRelayService as MobileRelayService,
        register_desktop_relay as register_desktop_relay,
    )
    from app.application.facades.ocr_facade import get_ocr_service as get_ocr_service
    from app.application.facades.print_facade import printer_service as printer_service
    from app.application.facades.query_facade import (
        find_product as find_product,
        find_purchase_unit as find_purchase_unit,
        get_product_names as get_product_names,
        get_purchase_units as get_purchase_units,
        query_service as query_service,
    )
    from app.application.facades.session_facade import (
        get_auth_service as get_auth_service,
        get_database_service as get_database_service,
        get_session_service as get_session_service,
        get_system_service as get_system_service,
    )
    from app.application.facades.shipment_event_primary import (
        ShipmentApplicationServiceEventPrimary as ShipmentApplicationServiceEventPrimary,
    )
    from app.application.facades.template_facade import (
        _extract_structured_excel_preview as _extract_structured_excel_preview,
        document_templates_service as document_templates_service,
    )
    from app.application.facades.tools_facade import (
        _parse_order_text as _parse_order_text,
        execute_registered_workflow_tool as execute_registered_workflow_tool,
        get_workflow_tool_registry as get_workflow_tool_registry,
    )
    from app.application.facades.tts_facade import (
        synthesize_to_data_uri as synthesize_to_data_uri,
        trigger_common_tts_warmup as trigger_common_tts_warmup,
    )
    from app.application.facades.user_cs_employee_facade import (
        EMPLOYEE_MOD_ID as EMPLOYEE_MOD_ID,
        run_user_cs_employee as run_user_cs_employee,
    )


__getattr__, __dir__ = _package_api(globals())
