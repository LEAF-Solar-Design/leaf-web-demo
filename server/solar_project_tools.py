"""Canonical graph tool membership, safe to import without database drivers."""

SUPPORTED_TOOLS = frozenset((
    "solar-settings",
    "solar-import-branch-design",
    "solar-design-presets",
    "solar-trackers-to-panel-groups",
    "solar-panels-from-drawing",
    "solar-size-strings",
    "solar-combiners",
    "solar-feeders",
    "solar-homeruns",
    "solar-schedule",
    "solar-string-add",
    "solar-assign-equipment",
    "solar-string-multi-add",
    "solar-string-conductors",
    "solar-panel-groups",
    "solar-correct-string",
    "solar-solve-proposal",
    "solar-commit-solve",
    "solar-solaredge-accept",
    "solar-add-all-inverters",
))
