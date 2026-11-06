from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from nexus.modules.conversation.infrastructure.recall import SqlEpisodicRecall


async def test_failed_forgetting_does_not_log_sql_parameters() -> None:
    secret = "private-forgotten-content"
    session = AsyncMock(spec=AsyncSession)
    session.__aenter__.return_value = session
    session.execute.side_effect = RuntimeError(secret)
    factory = Mock(spec=async_sessionmaker, return_value=session)
    recall = SqlEpisodicRecall(factory)

    with (
        patch("nexus.modules.conversation.infrastructure.recall.LOGGER.warning") as warning,
        pytest.raises(RuntimeError, match=secret),
    ):
        await recall.purge_containing_text(tenant_id="tenant", fragments=[secret])

    assert secret not in repr(warning.call_args_list)
    assert warning.call_args.kwargs["error_type"] == "RuntimeError"
