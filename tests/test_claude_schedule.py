"""The Claude scheduled-search button."""
from app.prompts import schedule_search_prompt
from tests.conftest import login_admin


def test_prompt_names_the_connector_and_tools():
    prompt = schedule_search_prompt("my-squire")
    for needle in ('"my-squire"', "get_search_targets", "add_jobs", "Indeed", "ZipRecruiter",
                   "scheduled task"):
        assert needle in prompt


def test_settings_offers_the_button_when_mcp_has_a_public_url(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_MCP_URL", "https://mcp.example.test")
    login_admin(client)
    page = client.get("/settings").get_data(as_text=True)
    assert "Set up daily search in Claude" in page
