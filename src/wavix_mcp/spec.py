from importlib import resources

SPEC_RESOURCE = "spec/wavix-api.yaml"


def spec_text() -> str:
    return resources.files("wavix_mcp").joinpath(SPEC_RESOURCE).read_text(encoding="utf-8")
