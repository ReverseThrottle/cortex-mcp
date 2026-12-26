"""Shared ``id`` filter coercion for Cortex search tools."""

from pkg.util import create_response


def coerce_id(value: object) -> int:
    """Coerce an id filter value to int. Booleans and fractional numbers are rejected."""
    if isinstance(value, bool):
        raise TypeError("boolean is not an integer id")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("fractional id")
        return int(value)
    if isinstance(value, str):
        return int(value)
    raise TypeError(f"unsupported id type: {type(value).__name__}")


def coerce_id_filters(filters: list[dict]) -> tuple[list[dict], str | None]:
    """Copy filters and coerce ``id`` values to ints.

    Returns the copied filters and, when an ``id`` value is invalid, the JSON
    error envelope to return instead of calling the API. Filters for other
    fields pass through unchanged, and the caller's filters are never mutated.
    """
    coerced = [dict(f) for f in filters]
    for f in coerced:
        if f.get("field") != "id":
            continue
        raw_value = f.get("value")
        values = raw_value if isinstance(raw_value, list) else [raw_value]
        try:
            f["value"] = [coerce_id(v) for v in values]
        except (TypeError, ValueError) as e:
            return coerced, create_response(
                data={
                    "error": (
                        f"Invalid 'id' filter value {raw_value!r}: " f"must be an integer or list of integers ({e})"
                    )
                },
                is_error=True,
            )
    return coerced, None
