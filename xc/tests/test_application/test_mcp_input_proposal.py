from app.infrastructure.mcp.config import _server_config, x_docs_input_proposal


def test_reviewed_docs_proposal_is_exact_no_credentials_or_implicit_enablement():
    proposal = x_docs_input_proposal()
    assert proposal["status"] == "proposal_only"
    assert proposal["requires_owner_binding"] is True
    assert proposal["account_access"] is proposal["paid_calls"] is False
    config = _server_config(proposal["id"], proposal["config"])
    assert config.url == "https://docs.x.com/mcp"
    assert config.transport == "http" and config.session_mode == "stateless"
    assert config.allowed_tools == config.read_only_tools == (
        "search_x", "query_docs_filesystem_x",
    )
    assert not config.headers and not config.auth and not config.command and not config.env
    proposal["config"]["url"] = "https://example.invalid"
    assert x_docs_input_proposal()["config"]["url"] == "https://docs.x.com/mcp"
