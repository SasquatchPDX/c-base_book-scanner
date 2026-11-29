from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from redis import Redis

from ebook_server.core.provider_runtime import RedisProviderStateStore

pytestmark = [
    pytest.mark.infrastructure,
    pytest.mark.skipif(
        os.environ.get("BOOK_SCANNER_RUN_INFRASTRUCTURE_TESTS") != "true",
        reason="requires the pinned Docker Compose integration environment",
    ),
]


def test_quota_admission_and_block_are_shared_across_redis_clients() -> None:
    url = os.environ["BOOK_SCANNER_REDIS_URL"]
    provider_id = f"quota-test-{uuid4()}"
    now = time.time()
    reset = int(now) + 20
    with Redis.from_url(url) as first_client, Redis.from_url(url) as second_client:
        stores = [RedisProviderStateStore(first_client), RedisProviderStateStore(second_client)]

        def bulk_request(index: int) -> bool:
            count, blocked = stores[index % 2].request_budget(provider_id, now, reset, 8, True)
            assert blocked == 0
            return count < 8

        try:
            with ThreadPoolExecutor(max_workers=12) as executor:
                assert sum(executor.map(bulk_request, range(40))) == 8
            assert stores[1].request_budget(provider_id, now, reset, 10, True) == (8, 0)
            assert stores[0].request_budget(provider_id, now, reset, 10, False) == (9, 0)

            block_until = reset + 30
            assert stores[1].block_budget(provider_id, block_until) == block_until
            assert stores[0].block_budget(provider_id, reset) == block_until
            assert stores[0].request_budget(provider_id, now, reset, 10, True) == (9, block_until)

            ttl = first_client.ttl(
                f"ebook-server:metadata-provider:budget-count:{provider_id}:{reset}"
            )
            assert isinstance(ttl, int) and 0 < ttl <= 20
        finally:
            stores[0].delete(f"budget-count:{provider_id}:{reset}")
            stores[0].delete(f"budget-block:{provider_id}")
