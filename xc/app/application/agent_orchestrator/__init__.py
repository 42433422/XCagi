"""Public orchestration records and services, loaded on demand.

A tool subprocess must not initialize the orchestration and approval runtimes
just to import its bounded executor. Concrete submodules remain the owners."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.application import _package_api

if TYPE_CHECKING:
    from app.application.agent_orchestrator.orchestrator import (
        AgentOrchestrator as AgentOrchestrator,
    )
    from app.application.agent_orchestrator.run_models import (
        AgentArtifact as AgentArtifact,
        AgentRun as AgentRun,
        AgentStep as AgentStep,
        AgentStepStatus as AgentStepStatus,
        LLMCall as LLMCall,
        LLMCallStatus as LLMCallStatus,
        MemoryReference as MemoryReference,
        MemoryReferenceStatus as MemoryReferenceStatus,
        RetrievalCall as RetrievalCall,
        RetrievalCallStatus as RetrievalCallStatus,
        RunEvent as RunEvent,
        RunStatus as RunStatus,
        ToolCall as ToolCall,
        ToolCallStatus as ToolCallStatus,
    )
    from app.application.agent_orchestrator.run_repository import (
        AgentRunRepository as AgentRunRepository,
        InMemoryAgentRunRepository as InMemoryAgentRunRepository,
        SQLAlchemyAgentRunRepository as SQLAlchemyAgentRunRepository,
        get_agent_run_repository as get_agent_run_repository,
        get_agent_run_repository_status as get_agent_run_repository_status,
        set_agent_run_repository_for_tests as set_agent_run_repository_for_tests,
    )
    from app.application.agent_orchestrator.task_models import (
        AgentTask as AgentTask,
        TaskControlCommand as TaskControlCommand,
    )
    from app.application.agent_orchestrator.tool_spec import (
        ToolActionSpecV2 as ToolActionSpecV2,
        ToolValidationResult as ToolValidationResult,
        build_tool_specs_v2 as build_tool_specs_v2,
        get_tool_action_spec as get_tool_action_spec,
        validate_tool_call as validate_tool_call,
    )


__getattr__, __dir__ = _package_api(globals())
