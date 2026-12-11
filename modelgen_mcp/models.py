"""Strict data contracts for safe Blender modelling operations."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


CubeName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,47}$")]
CubeSize = Annotated[float, Field(gt=0.0, le=10.0)]
Coordinate = Annotated[float, Field(ge=-1000.0, le=1000.0)]
CubeLocation = Annotated[list[Coordinate], Field(min_length=3, max_length=3)]
CubePromptText = Annotated[str, Field(min_length=3, max_length=2000)]
ModelName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,47}$")]
PartName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,39}$")]
ModelDimension = Annotated[float, Field(ge=0.1, le=4.0, allow_inf_nan=False)]
ModelCoordinate = Annotated[float, Field(ge=-10.0, le=10.0, allow_inf_nan=False)]
ModelRotation = Annotated[float, Field(ge=-180.0, le=180.0, allow_inf_nan=False)]
ModelDimensions = Annotated[list[ModelDimension], Field(min_length=3, max_length=3)]
ModelPosition = Annotated[list[ModelCoordinate], Field(min_length=3, max_length=3)]
ModelRotationDegrees = Annotated[list[ModelRotation], Field(min_length=3, max_length=3)]
OperationIdText = Annotated[
    str,
    Field(
        pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89aAbB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
    ),
]


class CubePrompt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    prompt: CubePromptText


class CubeToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    prompt: CubePromptText
    operation_id: OperationIdText


class CubePlan(BaseModel):
    """Versioned declarative plan; it can describe only one bounded cube."""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["1.0"]
    operation: Literal["create_cube"]
    name: CubeName
    size: CubeSize
    location: CubeLocation


class ModelPart(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: PartName
    shape: Literal["cube", "uv_sphere", "cylinder", "cone"]
    dimensions: ModelDimensions
    position: ModelPosition
    rotation_degrees: ModelRotationDegrees
    material_ref: str | None = None

    @field_validator("material_ref")
    @classmethod
    def reject_unsupported_material_reference(cls, value: str | None) -> str | None:
        if value is not None:
            raise ValueError("Material references are not supported in model plan version 1.0.")
        return value


class ModelPlan(BaseModel):
    """Versioned, bounded plan for one model composed of primitive mesh parts."""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["1.0"]
    operation: Literal["create_model"]
    name: ModelName
    parts: Annotated[list[ModelPart], Field(min_length=2, max_length=16)]

    @model_validator(mode="after")
    def require_unique_part_names(self) -> "ModelPlan":
        names = [part.name.casefold() for part in self.parts]
        if len(names) != len(set(names)):
            raise ValueError("Model part names must be unique.")
        return self


class ModelToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    prompt: CubePromptText
    operation_id: OperationIdText