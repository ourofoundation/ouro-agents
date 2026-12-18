"""Native views for successful tool calls in an Ouro conversation."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class _View(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AssetDraft(_View):
    component: Literal["asset"] = "asset"
    view: Literal["preview", "edit"] = "preview"


class FileDraft(_View):
    component: Literal["file"] = "file"
    view: Literal["preview", "edit"] = "preview"


class DocumentDraft(_View):
    component: Literal["document"] = "document"
    view: Literal["preview", "compact"] = "preview"


NativeView = Annotated[
    AssetDraft | FileDraft | DocumentDraft, Field(discriminator="component")
]


class Workspace(BaseModel):
    """Bind tool names to native views. This grants no tools or permissions."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal[1] = 1
    tools: dict[str, NativeView] = Field(min_length=1, max_length=32)

    def for_tool(self, name: str) -> dict:
        view = self.tools.get(name)
        if view is None:
            return {}
        return {"workspace": {"version": self.version, **view.model_dump()}}
