"""Bind an agent-owned layout to one completed JSON tool observation."""

from __future__ import annotations

import json
import logging
import math
import os
import stat
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Label = Annotated[str, Field(min_length=1, max_length=100)]
Key = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,39}$")]
DataPath = Annotated[str, Field(pattern=r"^/[^\s]{1,199}$")]
Scalar = str | int | float | bool


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, frozen=True)


class Metric(_Spec):
    label: Label
    path: DataPath
    digits: int | None = Field(default=None, ge=0, le=8)


class Metrics(_Spec):
    type: Literal["metrics"] = "metrics"
    items: list[Metric] = Field(min_length=1, max_length=4)


class LineChart(_Spec):
    type: Literal["line"] = "line"
    label: Label
    x: Key
    y: Key
    band: tuple[Key, Key] | None = None
    band_label: Label | None = None


class Column(_Spec):
    field: Key
    label: Label
    digits: int | None = Field(default=None, ge=0, le=8)


class Table(_Spec):
    type: Literal["table"] = "table"
    label: Label
    columns: list[Column] = Field(min_length=1, max_length=12)
    selectable: bool = False


class Ask(_Spec):
    label: Label
    prompt: str = Field(min_length=1, max_length=600)
    min_selected: int = Field(default=0, ge=0, le=12)


class Actions(_Spec):
    type: Literal["actions"] = "actions"
    items: list[Ask] = Field(min_length=1, max_length=4)


Block = Annotated[Metrics | LineChart | Table | Actions, Field(discriminator="type")]


def _read(data: Any, path: str):
    # Object keys are literal (including decimal quantile keys). No expressions.
    for key in path[1:].split("/"):
        if isinstance(data, dict):
            data = data.get(key)
        elif isinstance(data, list) and (key == "-1" or key.isdecimal()):
            index = int(key)
            data = data[index] if data and index < len(data) else None
        else:
            return None
    return data


def _cell(value: Any) -> str | int | float:
    if isinstance(value, str) and 0 < len(value) <= 240:
        return value
    if type(value) in (int, float) and math.isfinite(value):
        return value
    raise ValueError("Missing or invalid workspace value")


class ResultWorkspace(_Spec):
    """A declarative recipe. Only the resolved snapshot travels to the client."""

    version: Literal[1] = 1
    title: Label
    subtitle: DataPath | None = None
    reference: DataPath | None = None
    tools: list[Label] = Field(min_length=1, max_length=16)
    match: dict[DataPath, Scalar] = Field(default_factory=dict, max_length=12)
    rows: DataPath
    fields: dict[Key, DataPath | list[DataPath]] = Field(min_length=1, max_length=12)
    blocks: list[Block] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def _bindings(self) -> ResultWorkspace:
        if any(not path for path in self.fields.values()):
            raise ValueError("Empty workspace field binding")
        selectable = any(isinstance(b, Table) and b.selectable for b in self.blocks)
        for block in self.blocks:
            if isinstance(block, LineChart):
                keys = [block.x, block.y, *(block.band or ())]
            elif isinstance(block, Table):
                keys = [col.field for col in block.columns]
            else:
                if (
                    isinstance(block, Actions)
                    and not selectable
                    and any(item.min_selected for item in block.items)
                ):
                    raise ValueError("Selection requires a selectable table")
                continue
            if not set(keys) <= self.fields.keys() or len(set(keys)) != len(keys):
                raise ValueError("Invalid or repeated workspace field")
        return self

    def bind(self, tool: str, result: Any) -> dict | None:
        """Incomplete, unrelated and oversized results stay ordinary tool calls."""
        if tool not in self.tools:
            return None
        try:
            data = json.loads(result) if isinstance(result, str) else result
            if not isinstance(data, dict) or data.get("error"):
                return None
            for path, expected in self.match.items():
                actual = _read(data, path)
                # JSON booleans are distinct from the numbers 0 and 1.
                if actual != expected or isinstance(actual, bool) != isinstance(
                    expected, bool
                ):
                    return None
            records = _read(data, self.rows)
            if not isinstance(records, list) or not 1 <= len(records) <= 1024:
                return None
            rows = []
            for record in records:
                row = {}
                for key, paths in self.fields.items():
                    for path in [paths] if isinstance(paths, str) else paths:
                        value = _read(record, path)
                        if value is not None:
                            break
                    row[key] = _cell(value)
                rows.append(row)
            blocks = []
            for block in self.blocks:
                spec = block.model_dump(mode="json", exclude_none=True)
                if isinstance(block, Metrics):
                    for item in spec["items"]:
                        item["value"] = _cell(_read(data, item.pop("path")))
                if isinstance(block, LineChart):
                    for row in rows:
                        if any(
                            isinstance(row[k], str)
                            for k in [block.y, *(block.band or ())]
                        ):
                            return None
                        if block.band and row[block.band[0]] > row[block.band[1]]:
                            return None
                blocks.append(spec)
            snapshot = {
                "version": 1,
                "title": self.title,
                "rows": rows,
                "blocks": blocks,
            }
            if self.reference and (ref := _read(data, self.reference)):
                snapshot["reference"] = _cell(ref)
            subtitle = self.subtitle and _read(data, self.subtitle)
            if subtitle:
                snapshot["subtitle"] = _cell(subtitle)
            if len(json.dumps(snapshot, ensure_ascii=False).encode()) <= 131072:
                return snapshot
        except (ValueError, TypeError, OverflowError, RecursionError):
            return None
        return None


def load_result_workspaces(root: Path) -> list[ResultWorkspace]:
    """Discover data files in the agent checkout, even with out-of-tree config."""
    directory = root / "workspaces"
    if os.name != "posix":
        return []
    templates = []
    # The checkout may be writable by a sandbox. Never import agent code,
    # follow links or interpolate environment variables into display data.
    try:
        folder = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return []
    try:
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".json"):
                continue
            try:
                if not stat.S_ISREG(
                    os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode
                ):
                    continue
                fd = os.open(
                    name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder
                )
                with os.fdopen(fd, "rb") as file:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        continue
                    data = file.read(65537)
                    if len(data) > 65536:
                        raise ValueError("Template too large")
                    templates.append(ResultWorkspace.model_validate_json(data))
            except (ValueError, OSError):
                logging.getLogger(__name__).warning(
                    "Skipping invalid workspace %r", name
                )
            if len(templates) == 16:
                break
    except OSError:
        logging.getLogger(__name__).warning("Cannot list workspace templates")
    finally:
        os.close(folder)
    return templates
