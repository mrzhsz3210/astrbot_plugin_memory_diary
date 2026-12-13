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


async def upload_plugin(web, path):
    with path.open("rb") as package:
        files = {"file": (path.name, package, "application/zip")}
        result = checked_json(await web.post("/api/plugin/install-upload", files=files))
    return result["data"]["name"]


async def smoke(archive, previous=None):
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
            if previous:
                from smoke_qq_binding import QQ, OPEN, check_upgrade
                old_name = await upload_plugin(web, previous)
                old = core.star_context.get_registered_star(old_name)
                assert old.activated and old.star_cls
                old.star_cls._save_diary(QQ, "桃花", origin="private", entry_name_hint="20261022", mode="full")
                old.star_cls._save_diary(OPEN, "木棉花", origin="private", entry_name_hint="20261023", mode="full")
                originals = [old.star_cls._diary_path(user).read_bytes() for user in (QQ, OPEN)]
            name = await upload_plugin(web, archive)
            plugin = core.star_context.get_registered_star(name)
            assert plugin and plugin.activated and plugin.star_cls, "Plugin failed to initialize"
            assert archive.name == f"{name}_{plugin.version}.zip", "Installed version differs from release ZIP"
            if previous:
                assert name == old_name

                async def reload_plugin():
                    checked_json(await web.post("/api/plugin/reload", json={"name": name}))
                    return core.star_context.get_registered_star(name).star_cls

                await check_upgrade(plugin.star_cls, originals, reload_plugin)
                plugin = core.star_context.get_registered_star(name)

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
            assert len(users) == (3 if previous else 1)
            file_key, = [item["file_key"] for item in users if item["owner"] == "428001"]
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
    parser.add_argument("--upgrade-from", type=Path, help="Install a previous plugin ZIP and seed two books first")
    args = parser.parse_args()
    archive = args.archive.resolve(strict=True)
    previous = args.upgrade_from.resolve(strict=True) if args.upgrade_from else None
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
            asyncio.run(smoke(archive, previous))
        finally:
            os.chdir(original_cwd)
    print("PASS: release ZIP installed, dashboard view opened and signed diary read")
