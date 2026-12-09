import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
import yaml
from fastmcp import Client

from wavix_mcp import server
from wavix_mcp.spec import spec_text


@pytest.fixture
def no_spec_fetch(monkeypatch):
    original_get = httpx.get
    original_async_get = httpx.AsyncClient.get

    def get(url, *args, **kwargs):
        if "wavix.github.io" in str(url):
            raise AssertionError("spec over network")
        return original_get(url, *args, **kwargs)

    async def async_get(self, url, *args, **kwargs):
        if "wavix.github.io" in str(url):
            raise AssertionError("spec over network")
        return await original_async_get(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(httpx.AsyncClient, "get", async_get)


def test_load_spec_reads_package_file(no_spec_fetch):
    assert server.load_spec()["info"]["version"] == yaml.safe_load(spec_text())["info"]["version"]


@pytest.mark.anyio
async def test_spec_resource_serves_package_file(no_spec_fetch, monkeypatch):
    monkeypatch.setattr(server, "register_docs", lambda *_: 0)
    async with Client(server.build_server()) as client:
        contents = await client.read_resource("wavix://api/openapi.yaml")
    assert contents[0].text == spec_text()


def test_spec_is_package_data(tmp_path):
    source = Path(__file__).resolve().parent.parent
    project = tmp_path / "project"
    shutil.copytree(
        source,
        project,
        ignore=shutil.ignore_patterns("build", "*.egg-info", ".cache", "__pycache__"),
    )
    wheels = tmp_path / "wheels"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "-q",
            "-w",
            str(wheels),
            str(project),
        ],
        check=True,
    )
    (wheel,) = wheels.glob("*.whl")
    assert "wavix_mcp/spec/wavix-api.yaml" in zipfile.ZipFile(wheel).namelist()
