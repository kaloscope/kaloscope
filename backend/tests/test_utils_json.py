"""Unit tests for the JSON codec and its memory safety."""

import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

import meteorjson
import orjson
import pytest
from curl_cffi.requests import models as curl_models
from tortoise.fields import JSONField, data

from app.services import media_changes
from app.services.flow import FlowRunService
from app.utils.json import (
    dumps,
    json_digest,
    loads,
    pretty,
    try_loads,
)

BACKEND = Path(__file__).parents[1]

# strings followed by numbers, and nested arrays, overflow the buffer of `orjson` 3.13.0
CRASH = """
import json
import random

import orjson
from tortoise.fields import JSONField

from app.utils.json import dumps

column = JSONField()
encode = {
    "compact": dumps,
    "sorted": lambda value: dumps(value, option=orjson.OPT_SORT_KEYS),
    "column": lambda value: column.to_db_value(value, None),
}[MODE]
rng = random.Random(3)


def strings(most):
    return [chr(1) * rng.randint(0, 400) for _ in range(rng.randint(1, most))]


for _ in range(200):
    numbers = [
        rng.uniform(-1, 1) * 10.0 ** rng.randint(-300, 300)
        for _ in range(rng.randint(1, 80))
    ]
    nested = strings(1)
    for _ in range(rng.randint(1, 240)):
        nested = [nested]
    for value in (strings(60) + numbers, [*strings(20), nested]):
        assert json.loads(encode(value)) == value
print("done")
"""


class Kind(Enum):
    SHOW = "tv"


class Level(IntEnum):
    HIGH = 3


class State(StrEnum):
    READY = "就绪"


@dataclass
class Row:
    name: str
    _hidden: int
    kind: Kind


@dataclass(slots=True)
class SlotRow:
    name: str
    _hidden: int


def test_patched_codec():
    # `meteorjson[orjson]` redirects the import, also for the libraries that bind it
    assert orjson is meteorjson
    assert data.orjson is meteorjson
    assert loads is data.JSON_LOADS is curl_models.loads is meteorjson.loads


@pytest.mark.parametrize("mode", ["compact", "sorted", "column"])
def test_overflow(mode):
    result = subprocess.run(
        [sys.executable, "-c", f"MODE = {mode!r}\n{CRASH}"],
        cwd=BACKEND,
        env={"PYTHONPATH": str(BACKEND)},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert (result.returncode, result.stdout.strip()) == (0, "done"), result.stderr


def read_response(document):
    """Parse a document as the body of an indexer response.

    Args:
        document: Encoded JSON.

    Returns:
        Parsed body.
    """
    response = curl_models.Response()
    response.content = document
    return response.json()


@pytest.mark.parametrize(
    "parse",
    [loads, JSONField().to_python_value, read_response],
    ids=["loads", "column", "response"],
)
def test_key_collision(parse):
    parse(b'{"admin":false}')

    # both keys have the same 64-bit hash in `orjson`
    key = "group:tkim2bobgfja6gmln7n"
    assert parse(b'{"%s":true}' % key.encode()) == {key: True}


def test_released_view():
    buffer = bytearray(b"[1]")
    view = memoryview(buffer)
    assert loads(view) == [1]
    view.release()

    with pytest.raises(json.JSONDecodeError):
        loads(view)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (datetime(2026, 1, 2, 3, 4, 5), '"2026-01-02T03:04:05"'),
        (
            datetime(2026, 1, 2, 3, 4, 5, 60, tzinfo=UTC),
            '"2026-01-02T03:04:05.000060+00:00"',
        ),
        (
            datetime(2026, 1, 2, tzinfo=ZoneInfo("Asia/Shanghai")),
            '"2026-01-02T00:00:00+08:00"',
        ),
        # an offset of +08:05:43 is rounded to whole minutes
        (
            datetime(1900, 1, 2, tzinfo=ZoneInfo("Asia/Shanghai")),
            '"1900-01-02T00:00:00+08:06"',
        ),
        (
            datetime(2026, 1, 2, tzinfo=timezone(-timedelta(hours=3, minutes=30))),
            '"2026-01-02T00:00:00-03:30"',
        ),
        (date(2026, 1, 2), '"2026-01-02"'),
        (time(1, 2, 3, 4), '"01:02:03.000004"'),
        (UUID(int=7), '"00000000-0000-0000-0000-000000000007"'),
        ([Kind.SHOW, Level.HIGH, State.READY], '["tv",3,"就绪"]'),
        (Row("a", 1, Kind.SHOW), '{"name":"a","kind":"tv"}'),
        (SlotRow("a", 1), '{"name":"a"}'),
        (Decimal("1.10"), '"1.10"'),
        ({5}, "[5]"),
        ((1, "a"), '[1,"a"]'),
        (Path("/"), '"/"'),
        ([b"x", timedelta(1), object()], "[null,null,null]"),
        ([float("nan"), float("inf"), -float("inf")], "[null,null,null]"),
        ([2**64 - 1, -(2**63)], "[18446744073709551615,-9223372036854775808]"),
        ([1.0, -0.0, 0.1, 1e15, 1e16], "[1.0,-0.0,0.1,1000000000000000.0,1e+16]"),
        ([1e-4, 1e-5, -1.25e-5, 1e-6], "[0.0001,0.00001,-0.0000125,1e-6]"),
        ([1.5e-9, 1e-10, 5e-324], "[1.5e-9,1e-10,5e-324]"),
        (
            '"\\/\b\f\n\r\t\x00\x1f\x7f\u2028é',
            '"\\"\\\\/\\b\\f\\n\\r\\t\\u0000\\u001f\x7f\u2028é"',
        ),
    ],
)
def test_dumps(value, expected):
    assert dumps(value).decode() == expected
    assert dumps({"v": value}).decode() == f'{{"v":{expected}}}'


def test_layout():
    value = {"b": 1, "a": [{}, [], {"z": None, "é": 1e-7}], "Z": True}

    assert dumps(value, option=orjson.OPT_SORT_KEYS) == (
        '{"Z":true,"a":[{},[],{"z":null,"é":1e-7}],"b":1}'.encode()
    )
    assert pretty({"b": [1, {}], "a": 1e-7}) == (
        '{\n  "b": [\n    1,\n    {}\n  ],\n  "a": 1e-7\n}'
    )


@pytest.mark.parametrize(
    "value",
    [2**64, -(2**63) - 1, 10**5000, "\ud800", time(1, tzinfo=UTC)],
    ids=["high", "low", "digits", "surrogate", "aware-time"],
)
def test_rejected_value(value):
    with pytest.raises(TypeError):
        dumps([value])


def test_circular():
    value = []
    value.append(value)

    with pytest.raises(TypeError):
        dumps(value)


@pytest.mark.parametrize("value", [{5}, Path("/"), Decimal("1"), b"x", object()])
def test_strict(value):
    with pytest.raises(TypeError):
        dumps(value, default=None)
    with pytest.raises(TypeError):
        JSONField().to_db_value([value], None)


def test_column():
    column = JSONField()
    value = {"title": "指环王", "at": datetime(2026, 1, 2, tzinfo=UTC), "n": 1e-7}

    stored = column.to_db_value(value, None)

    # SQL searches match the unescaped text
    assert stored == '{"title":"指环王","at":"2026-01-02T00:00:00+00:00","n":1e-7}'
    assert column.to_python_value(stored)["title"] == "指环王"


def test_digests():
    value = {
        "title": '指环王 "Ⅰ"\n',
        "id": UUID(int=7),
        "at": datetime(2026, 1, 2, 3, 4, 5, 600, tzinfo=UTC),
        "local": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=8))),
        "day": date(2026, 1, 2),
        "kind": Kind.SHOW,
        "size": 2**64 - 1,
        "low": -(2**63),
        "score": [1e-5, 1.25e-7, 1e16, 0.1, float("nan")],
        "price": Decimal("1.10"),
        "tags": {"4k"},
        "path": Path("/"),
        "é": None,
        "Z": True,
    }

    # recorded with `orjson` 3.13.0; stored reviews and receipts hold such digests
    digest = "ac3ebf6105dc4909bad5a051259ccc2af68f0e824756e93ca2ceb6b9e3351b44"
    run_digest = "fd99d4fbd6f97cbdb61e560a9fba7b037bb52dd705913f4744d49ef0af3d9035"
    assert json_digest(value) == digest
    assert FlowRunService.digest(value, "search_start", {"page": 1}) == run_digest
    assert media_changes._digest(value) == digest[:16]
    assert (
        media_changes.candidate_key({"site": "tmdb", "id": 120, "title": "x"})
        == "1fb36a7034ce"
    )
    assert (
        media_changes.candidate_key({"title": "指环王", "score": 1e-7})
        == "241da59acd6a"
    )


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        (b' {"a": [1, -0, 1.5, 1E5, null]}\n', {"a": [1, 0, 1.5, 100000.0, None]}),
        (bytearray('"指环王"'.encode()), "指环王"),
        ('"\\ud83d\\ude00\\\\ud800"', "😀\\ud800"),
        ('{"a":1,"b":2,"a":3}', {"a": 3, "b": 2}),
        ("18446744073709551615", 2**64 - 1),
        ("-9223372036854775808", -(2**63)),
        ("18446744073709551616", 2.0**64),
        ("-9223372036854775809", -(2.0**63)),
        ("9" * 300, 1e300),
    ],
)
def test_loads(document, expected):
    result = loads(document)

    assert result == expected
    assert type(result) is type(expected)
    # every parsed value can be written again
    assert loads(dumps(result)) == expected


@pytest.mark.parametrize(
    "document",
    [
        "",
        "NaN",
        "[-Infinity]",
        "1e999",
        "9" * 5000,
        "01",
        "[1,]",
        "1 2",
        "\ufeff1",
        b"\xef\xbb\xbf1",
        b'"\xff"',
        b"\xff\xfe1\x00",
        '"\x01"',
        '"\\ud800"',
        '["\\udc00\\ud800"]',
        '"\ud800"',
        "[" * 200_000,
        None,
        5,
    ],
)
def test_rejected_document(document):
    with pytest.raises(json.JSONDecodeError):
        loads(document)
    if isinstance(document, str):
        assert try_loads(document) is None
