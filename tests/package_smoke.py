"""Install a release ZIP through the AstrBot dashboard and read a signed test diary."""

import argparse
import asyncio
import os
import secrets
import sys
import tempfile
from pathlib import Path
from urllib.parse import urljoin

import httpx


def checked_json(response):
    response.raise_for_status()
    result = response.json()
    if result.get("status") == "error":
        raise RuntimeError(result.get("message"))
    return result


async def smoke(archive):
    # Import after chdir and ASTRBOT_ROOT are set: AstrBot initializes its config on import.
    from astrbot.core import LogBroker, astrbot_config, db_helper
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
    from astrbot.dashboard.password_state import set_dashboard_password_hashes
    from astrbot.dashboard.server import AstrBotDashboard

    username = "diary-ci"
    password = secrets.token_urlsafe(32)
    astrbot_config["dashboard"]["username"] = username
    set_dashboard_password_hashes(astrbot_config, password)
    astrbot_config.save_config()

    core = AstrBotCoreLifecycle(LogBroker(), db_helper)
    await core.initialize()
    try:
        dashboard = AstrBotDashboard(core, db_helper, asyncio.Event())
        transport = httpx.ASGITransport(app=dashboard.asgi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://astrbot.test") as web:
            credentials = {"username": username, "password": password}
            login = checked_json(await web.post("/api/auth/login", json=credentials))
            web.headers["Authorization"] = f"Bearer {login['data']['token']}"
            with archive.open("rb") as package:
                files = {"file": (archive.name, package, "application/zip")}
                installed = checked_json(await web.post("/api/plugin/install-upload", files=files))
            name = installed["data"]["name"]
            plugin = core.star_context.get_registered_star(name)
            assert plugin and plugin.activated and plugin.star_cls, "Plugin failed to initialize"
            assert archive.name == f"{name}_{plugin.version}.zip", "Installed version differs from release ZIP"

            sample = "今天翻了那本绿色的书。"
            plugin.star_cls._save_diary("428001", sample, "测试读者", origin="private")
            view = {"name": name, "page": "diary-book"}
            entry = checked_json(await web.get("/api/plugin/page/entry", params=view))
            entry_url = entry["data"]["content_path"]
            page = await web.get(entry_url)
            page.raise_for_status()
            assert "/api/plugin/page/bridge-sdk.js" in page.text, "Dashboard bridge missing"
            for resource in ("app.js", "style.css", "share-layout.js", "share-editor.js", "share.css"):
                assert resource in page.text
                asset = await web.get(urljoin(entry_url, resource))
                asset.raise_for_status()
                assert asset.content
            prefix = f"/api/plug/{name}"
            capabilities = checked_json(await web.get(f"{prefix}/share/capabilities"))
            assert capabilities["local_save"] is True and capabilities["max_pdf_bytes"] > 0
            users = checked_json(await web.get(f"{prefix}/users"))["users"]
            assert len(users) == 1 and users[0]["owner"] == "428001"
            file_key = users[0]["file_key"]
            days = checked_json(await web.get(f"{prefix}/days/{file_key}"))["days"]
            assert len(days) == 1
            day = days[0]["day"]
            result = checked_json(await web.get(f"{prefix}/day/{file_key}/{day}"))
            assert result["tampered"] is False and sample in result["content"]
    finally:
        await core.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    archive = parser.parse_args().archive.resolve(strict=True)
    if os.environ.get("ASTRBOT_CORE"):
        sys.path.insert(0, str(Path(os.environ["ASTRBOT_CORE"]).resolve()))
    original_cwd = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="diary-astrbot-smoke-") as temp:
        os.environ.update(ASTRBOT_ROOT=temp, ASTRBOT_DISABLE_METRICS="1")
        os.chdir(temp)
        sys.path.insert(0, temp)
        for directory in ("data/config", "data/plugins", "data/temp"):
            Path(directory).mkdir(parents=True)
        try:
            asyncio.run(smoke(archive))
        finally:
            os.chdir(original_cwd)
    print("PASS: release ZIP installed, dashboard view opened and signed diary read")
