"""Declarative regression checks. Entry names and legacy text are data only."""

from fractions import Fraction
from typing import Annotated, Literal, Protocol, Self

from pydantic import (
    BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, model_validator,
)
from pydantic_core import PydanticCustomError

from .config import omit_schema_docstring


class _StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


def _number(value: JsonValue) -> bool:
    return type(value) in (int, float)


class Assertion(_StrictModel):
    """Describe one check against a path in a JSON observation."""
    model_config = ConfigDict(json_schema_extra=omit_schema_docstring)

    path: list[str | Annotated[int, Field(ge=0)]] = Field(default_factory=list)
    op: Literal["eq", "ne", "contains", "exists", "approx", "manual_review"]
    expected: JsonValue = None
    abs_tol: float = Field(default=1e-9, ge=0)
    rel_tol: float = Field(default=1e-9, ge=0)
    description: str | None = None

    @model_validator(mode="after")
    def _validate_expected(self) -> Self:
        if "expected" not in self.model_fields_set:
            if self.op != "exists":
                raise ValueError("expected is required; use explicit null to check for null")
            self.expected = True
        if self.op == "exists" and type(self.expected) is not bool:
            raise ValueError("exists requires a boolean")
        if self.op == "approx" and not _number(self.expected):
            raise ValueError("approx requires a number")
        return self


class ObservationContrast(_StrictModel):
    """Two modeled observations for the same planned inputs, never test results."""
    expected_observation: JsonValue
    predicted_observation: JsonValue


class TestSpec(_StrictModel):
    """Describe a regression test with setup, inputs, and assertions."""
    model_config = ConfigDict(json_schema_extra=omit_schema_docstring)

    spec_id: str = Field(pattern=r"\S")
    entry: str = Field(pattern=r"\S")
    setup: dict[str, JsonValue] = Field(default_factory=dict)
    inputs: dict[str, JsonValue]
    assertions: list[Assertion] = Field(min_length=1)
    description: str | None = None
    legacy: dict[str, JsonValue] | None = None
    contrast: ObservationContrast | None = None

    @property
    def manual_review(self) -> bool:
        """Return whether the specification requires human review."""
        return self.legacy is not None or any(a.op == "manual_review" for a in self.assertions)

    @model_validator(mode="after")
    def _validate_contrast(self) -> Self:
        if self.contrast is not None:
            expected = evaluate(self, self.contrast.expected_observation)
            predicted = evaluate(self, self.contrast.predicted_observation)
            if expected['status'] != 'PASSED':
                raise PydanticCustomError('contrast_expected_not_passed', '同一组断言必须对正确行为通过、对预测错误行为失败')
            if predicted['status'] != 'FAILED':
                raise PydanticCustomError('contrast_prediction_not_failed', '同一组断言必须对正确行为通过、对预测错误行为失败')
            if any(not item['found'] and item['op'] != 'exists' for item in predicted['assertions']):
                raise PydanticCustomError('contrast_prediction_missing_path', '预测缺少断言所需的值；若缺字段本身是缺陷，请使用 exists 断言')
        return self


class Adapter(Protocol):
    """Define the interface for running a test fixture."""

    def run(self, spec: TestSpec) -> JsonValue:
        """Run a specification and return the observed JSON value."""
        ...


_JSON = TypeAdapter(JsonValue, config=ConfigDict(strict=True, allow_inf_nan=False))
_MISSING = object()


def _lookup(value: JsonValue, path: list[str | int]):
    for part in path:
        if isinstance(value, dict) and isinstance(part, str) and part in value:
            value = value[part]
        elif isinstance(value, list) and type(part) is int and 0 <= part < len(value):
            value = value[part]
        else:
            return _MISSING
    return value


def _equal(left: JsonValue, right: JsonValue) -> bool:
    # Python's built-in container equality would also equate nested True and 1.
    if type(left) is not type(right):
        return _number(left) and _number(right) and left == right
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_equal(x, y) for x, y in zip(left, right))
    return left == right


def _matches(check: Assertion, value) -> bool:
    expected = check.expected
    if check.op == "exists":
        return (value is not _MISSING) is expected
    if value is _MISSING:
        return False  # Even ne requires an observed value.
    if check.op == "eq":
        return _equal(value, expected)
    if check.op == "ne":
        return not _equal(value, expected)
    if check.op == "contains":
        if isinstance(value, list):
            return any(_equal(item, expected) for item in value)
        return isinstance(value, (str, dict)) and isinstance(expected, str) and expected in value
    if check.op == "approx":
        if not _number(value):
            return False
        # Keep JSON integers exact even beyond the precision/range of a float.
        left, right = Fraction(value), Fraction(expected)
        scale = max(abs(left), abs(right))
        return abs(left - right) <= max(check.abs_tol, Fraction(check.rel_tol) * scale)
    raise ValueError("manual checks cannot be executed")


def _not_run(spec: TestSpec, *, actual=_MISSING, error: Exception | None = None) -> dict:
    status = "ERROR" if error is not None else "PLANNED"
    report = {
        "spec_id": spec.spec_id,
        "status": status,
        "has_actual": actual is not _MISSING,
        "actual": None if actual is _MISSING else actual,
        "assertions": [
            {**a.model_dump(), "status": "PLANNED", "found": None, "actual": None}
            for a in spec.assertions
        ],
    }
    if error is not None:
        report["error"] = f"{type(error).__name__}: {error}"
    else:
        report["reason"] = "manual_review" if spec.manual_review else "no_adapter"
    return report


def evaluate(spec: TestSpec, actual: JsonValue) -> dict:
    """Compare an external observation, including an explicit JSON null."""
    try:
        actual = _JSON.validate_python(actual)
    except ValueError as exc:
        return _not_run(spec, error=exc)
    if spec.manual_review:
        return _not_run(spec, actual=actual)

    details = []
    for check in spec.assertions:
        value = _lookup(actual, check.path)
        found = value is not _MISSING
        passed = _matches(check, value)
        details.append({
            **check.model_dump(),
            "status": "PASSED" if passed else "FAILED",
            "found": found,
            "actual": value if found else None,
        })
    return {
        "spec_id": spec.spec_id,
        "status": "PASSED" if all(d["status"] == "PASSED" for d in details) else "FAILED",
        "has_actual": True,
        "actual": actual,
        "assertions": details,
    }


def execute(spec: TestSpec, adapter: Adapter | None = None) -> dict:
    """Only an explicitly supplied adapter can produce an observation."""
    if adapter is None or spec.manual_review:
        return _not_run(spec)
    try:
        actual = adapter.run(spec.model_copy(deep=True))
    except Exception as exc:
        return _not_run(spec, error=exc)
    return evaluate(spec, actual)


def from_legacy(row: dict) -> TestSpec:
    """Preserve the source row without interpreting free text as an oracle or result."""
    entry = f"{row['entry_class']}.{row['entry_method']}"
    return TestSpec(
        spec_id=str(row.get("spec_id", row.get("id", entry))),
        entry=entry,
        inputs={"setup_and_inputs": row["setup_and_inputs"]},
        assertions=[Assertion(op="manual_review", expected=row["expected_oracle"])],
        legacy=row,
    )
