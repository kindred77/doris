"""Optional supplemental run. Apply the same explicit CAST types to both engines."""

import re

NAMES = {
    "int2": "smallint",
    "int4": "integer",
    "int8": "bigint",
    "float4": "float",
    "float8": "double",
    "numeric": "decimal",
}
CAST = re.compile(r"\bas\s+(int[248]|float[48]|numeric(?=\s*\())\b", re.IGNORECASE)


def standard(sql):
    return CAST.sub(lambda m: "as " + NAMES[m[1].lower()], sql)
