"""Netlify adapter against the REAL Netlify API. Skipped unless you opt in.

    RUN_LIVE_NETLIFY=1 NETLIFY_TEST_TOKEN=... uv run pytest tests/test_netlify_live.py -s

It creates a throw-away site on the token's account, deploys a fixture to it, promotes it,
rolls back and deletes the site again. Use a test account. It also settles the questions the
docs leave open (see the module docstring of app/integrations/hosts/netlify.py).
"""

import os
import secrets
from pathlib import Path

import httpx
import pytest

from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.integrations.hosts.netlify import API_BASE, NetlifyAdapter

TOKEN = os.environ.get("NETLIFY_TEST_TOKEN", "")
FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"

pytestmark = pytest.mark.skipif(
    not (TOKEN and os.environ.get("RUN_LIVE_NETLIFY") == "1"),
    reason="set RUN_LIVE_NETLIFY=1 and NETLIFY_TEST_TOKEN to run against the real Netlify",
)


async def test_deploy_promote_and_roll_back_for_real(tmp_path: Path) -> None:
    name = f"deploy-assistant-test-{secrets.token_hex(4)}"
    v1 = tmp_path / "v1"
    v1.mkdir()
    (v1 / "index.html").write_text("<!doctype html><title>v1</title><h1>version one</h1>")
    v2 = tmp_path / "v2"
    v2.mkdir()
    (v2 / "index.html").write_text("<!doctype html><title>v2</title><h1>version two</h1>")

    async with httpx.AsyncClient(timeout=60) as http:
        host = NetlifyAdapter(TOKEN, http)
        site_id = None
        try:
            account = await host.validate_token()
            print("connected as", account.display_name)

            bad = NetlifyAdapter("not-a-real-token", http)
            with pytest.raises(IntegrationError) as exc:
                await bad.validate_token()
            assert exc.value.code is IntegrationErrorCode.AUTH_EXPIRED

            # First version: preview, then live.
            preview1 = await host.deploy_preview(name, v1, "live-test:1")
            site_id = preview1.site_id
            assert not preview1.site_existed
            page = await http.get(preview1.preview_url)
            if page.status_code == 401 and "edge-access" in page.text:
                # Netlify's login-required protection is on for this deploy. That is not an
                # adapter bug, but it matters: a headless check cannot open such a preview.
                # Keep going so the live URL can be checked too; those assertions stay strict.
                print("PREVIEW IS LOGIN-PROTECTED by Netlify:", preview1.preview_url)
            else:
                assert page.status_code == 200 and "version one" in page.text
            again = await host.deploy_preview(name, v1, "live-test:1")
            if again.deploy_id != preview1.deploy_id:
                # Show what Netlify actually stored, to see why the title lookup missed.
                listing = await http.get(
                    f"{API_BASE}/sites/{site_id}/deploys",
                    params={"per_page": "20"},
                    headers={"Authorization": f"Bearer {TOKEN}"},
                )
                print("list status:", listing.status_code)
                for d in listing.json():
                    print(
                        {k: d.get(k) for k in ("id", "title", "state", "draft", "context", "name")}
                    )
                one = await http.get(
                    f"{API_BASE}/deploys/{preview1.deploy_id}",
                    headers={"Authorization": f"Bearer {TOKEN}"},
                )
                print(
                    "single deploy title:",
                    one.json().get("title"),
                    "state:",
                    one.json().get("state"),
                )
            assert again.deploy_id == preview1.deploy_id, "idempotency by title did not work"
            live1 = await host.promote(preview1)
            live_page = await http.get(live1.live_url)
            print("live url:", live1.live_url, "status:", live_page.status_code)
            assert "version one" in live_page.text

            # Second version: a preview must not change the live site until promoted.
            preview2 = await host.deploy_preview(name, v2, "live-test:2")
            assert preview2.previous_deploy_id == preview1.deploy_id
            assert "version one" in (await http.get(live1.live_url)).text
            live2 = await host.promote(preview2)
            assert "version two" in (await http.get(live2.live_url)).text

            # Roll back.
            await host.rollback(live2)
            assert "version one" in (await http.get(live2.live_url)).text
        finally:
            if site_id and os.environ.get("KEEP_NETLIFY_SITE") == "1":
                print(f"KEPT site {name} (id {site_id}). Delete it in the Netlify dashboard.")
            elif site_id:
                await http.delete(
                    f"{API_BASE}/sites/{site_id}", headers={"Authorization": f"Bearer {TOKEN}"}
                )
