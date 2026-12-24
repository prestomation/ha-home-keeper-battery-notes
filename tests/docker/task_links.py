"""Read the consumable links of a Home Keeper task, for the Docker tier."""

from __future__ import annotations


def part_links(task: dict | None) -> list[dict]:
    """The consumable links of a task.

    A list since Home Keeper 0.35.0, and 1 link in ``source["part"]`` before.
    """
    source = (task or {}).get("source") or {}
    if "parts" in source:
        return source["parts"]
    return [source["part"]] if source.get("part") else []
