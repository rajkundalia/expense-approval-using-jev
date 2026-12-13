"""Static serving stays narrow, same-origin and provider-independent."""

from fastapi.testclient import TestClient

from expense_approval.api import create_app


def test_ui_assets_and_api_survive_other_launch_directory(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Read-only UI must not construct a provider.")

    monkeypatch.setattr("expense_approval.semantic_provider.TypeSafeClient", forbidden)
    monkeypatch.setattr("expense_approval.semantic_runtime.JevProvider", forbidden)
    monkeypatch.setattr("expense_approval.diagnostic_runtime.JevProvider", forbidden)
    monkeypatch.chdir(tmp_path)
    app = create_app(database_path=tmp_path / "ui.sqlite3", environment={})
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "text/html" in root.headers["content-type"]
        assert 'id="employee-form"' in root.text
        assert 'id="invoice-date"' in root.text
        for asset, content_type in (
            ("app.js", "javascript"),
            ("api.js", "javascript"),
            ("commands.js", "javascript"),
            ("command-ui.js", "javascript"),
            ("history.js", "javascript"),
            ("styles.css", "text/css"),
        ):
            response = client.get(f"/static/{asset}")
            assert response.status_code == 200
            assert content_type in response.headers["content-type"]
        assert client.get("/static/api.py").status_code == 404
        assert client.get("/static/%2e%2e/api.py").status_code == 404
        assert client.get("/static/missing.js").status_code == 404
        assert client.get("/docs").status_code == 200
        paths = client.get("/openapi.json").json()["paths"]
        assert len(paths) == 9  # Ten endpoints; /api/claims supports GET and POST.
        assert sum(len(methods) for methods in paths.values()) == 10
        assert "/" not in paths
        assert (
            client.get("/api/claims", params={"employee_id": "emp"}).json()["items"]
            == []
        )
        allowances = client.get(
            "/api/allowances",
            params={"employee_id": "emp", "invoice_date": "2026-12-13"},
        ).json()
        assert len(allowances["items"]) == 6
        assert app.state.runtime.settings.openrouter_api_key is None
