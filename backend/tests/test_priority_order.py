"""Regression tests for the ordering of libraries, downloaders, and URL rules."""

import asyncio

import pytest

from app.core.exceptions import BadRequestException, ErrorCode
from app.models.download import Downloader
from app.models.media import MediaLib
from app.models.network import URLRule
from app.services.download import DownloaderService
from app.services.media import MediaLibService
from app.services.network import URLRuleService
from tests.helpers import memory_db


async def seed(model, fields):
    """Create two records with known IDs and occupied priorities.

    Args:
        model: Model whose ordering is under test.
        fields: Factory for the remaining fields of each record.
    """
    for priority, item_id in enumerate((11, 22), start=1):
        await model.create(id=item_id, priority=priority, **fields(item_id))


@pytest.mark.parametrize(
    ("model", "service", "fields"),
    [
        pytest.param(
            MediaLib,
            MediaLibService,
            lambda i: {
                "name": f"Library {i}",
                "dir": f"/library/{i}",
                "lib_type": "movie",
            },
            id="libraries",
        ),
        pytest.param(
            Downloader,
            DownloaderService,
            lambda i: {"name": f"Client {i}", "config": ""},
            id="downloaders",
        ),
        pytest.param(
            URLRule, URLRuleService, lambda i: {"pattern": f"/{i}"}, id="rules"
        ),
    ],
)
class TestPriorityOrder:
    def test_swap(self, model, service, fields):
        async def run():
            async with memory_db():
                await seed(model, fields)

                await service.update_priorities([22, 11])
                assert await model.all().values_list("id", "priority") == [
                    (22, 3),
                    (11, 4),
                ]

                await service.update_priorities([11, 22])
                assert await model.all().values_list("id", "priority") == [
                    (11, 1),
                    (22, 2),
                ]

        asyncio.run(run())

    @pytest.mark.parametrize(
        "ids",
        [[11, 11, 22], [11, 11], [22], [11, 99], ["11", 22], []],
        ids=["extra-duplicate", "duplicate", "missing", "unknown", "string", "empty"],
    )
    def test_invalid(self, model, service, fields, ids):
        async def run():
            async with memory_db():
                await seed(model, fields)

                with pytest.raises(BadRequestException) as error:
                    await service.update_priorities(ids)

                assert error.value.message == ErrorCode.BAD_REQUEST
                assert await model.all().values_list("id", "priority") == [
                    (11, 1),
                    (22, 2),
                ]

        asyncio.run(run())
