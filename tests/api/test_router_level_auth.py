"""Routers whose auth dependency sits on the APIRouter still refuse a caller with no credentials.

One route per router, with the status the route returned when every route declared
its own ``token: str = Depends(...)`` parameter: 401 behind ``require_auth``, 403
"Owner access required" behind ``require_admin``. A write sends a same-origin request
with an invalid body, so a body that fails validation still loses to the missing
credential (never 422).
"""

import pytest

SAME_ORIGIN = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
OWNER_ONLY = (403, "Owner access required")
SIGNED_IN = (401, None)

CASES = [
    ("GET", "/api/v1/settings/integrations/model-params", OWNER_ONLY),  # settings_media
    ("GET", "/api/v1/settings/claude-auth/accounts", OWNER_ONLY),  # settings_claude_accounts
    ("POST", "/api/settings/import/preview", OWNER_ONLY),  # settings_import
    ("GET", "/api/v1/notes", SIGNED_IN),
    ("GET", "/api/v1/projects/p1/plugins/installed", SIGNED_IN),  # project_plugins
    ("GET", "/api/v1/analytics/summary", SIGNED_IN),
    ("GET", "/api/v1/projects/p1/agents", SIGNED_IN),  # project_agents
    ("POST", "/api/v1/tags", SIGNED_IN),
    ("POST", "/api/v1/generate/profile", SIGNED_IN),
    ("GET", "/api/v1/catalog/models", SIGNED_IN),
    ("GET", "/api/v1/templates", SIGNED_IN),
]


@pytest.mark.parametrize("method,path,expected", CASES)
def test_unauthenticated_request_is_refused(client, method, path, expected):
    if method == "GET":
        response = client.get(path)
    else:
        response = client.request(method, path, json={"unexpected": 1}, headers=SAME_ORIGIN)
    status, detail = expected
    assert response.status_code == status, response.text
    if detail is not None:
        assert response.json()["detail"] == detail
