"""Durable message identifiers prevent duplicate turns after a lost response."""
import asyncio

import pytest

from ancor.config import load_config
from ancor.web.chat_relay import ChatRelay
from ancor.web.chat_store import ChatStore


def test_message_ids_survive_restart_and_reject_different_content(tmp_path):
    path = tmp_path / 'chat.db'
    chats = ChatStore(path)
    chats.create_thread(thread_id='existing')
    chats.add_message('existing', role='user', content='Old history')
    first = chats.add_message('existing', role='user', content='New message', client_message_id='client-1')
    assert chats.add_message('existing', role='user', content='New message', client_message_id='client-1')['id'] == first['id']
    assert [m['content'] for m in chats.list_messages('existing')] == ['Old history', 'New message']
    with pytest.raises(ValueError):
        chats.add_message('existing', role='user', content='Different content', client_message_id='client-1')
    reopened = ChatStore(path)
    assert reopened.find_client_message('existing', 'client-1')['id'] == first['id']


@pytest.mark.parametrize('save_before_pause', [False, True])
def test_concurrent_retry_subscribes_to_existing_turn(tmp_path, save_before_pause):
    config = tmp_path / 'config.yaml'
    config.write_text('{}\n')
    cfg = load_config(config, store_path_override=tmp_path / 'requests.db')
    chats = ChatStore(tmp_path / 'chat.db')
    thread = chats.create_thread()
    relay = ChatRelay(cfg, chats)

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        launches = []
        async def fake_turn(buf, thread, text, *, preset_id, client_message_id):
            launches.append(client_message_id)
            def save():
                message = chats.add_message(thread['id'], role='user', content=text, client_message_id=client_message_id)
                buf.publish({'type': 'user_message', 'message': message})
            if save_before_pause:
                save()
            started.set()
            await release.wait()
            if not save_before_pause:
                save()
            buf.publish({'type': 'done'})
            relay.session_pool.end_live_turn(thread['id'], buf)
        relay._run_turn_into_buffer = fake_turn
        async def collect():
            return [event async for event in relay.stream_turn(thread['id'], 'One message', client_message_id='same-id')]
        first = asyncio.create_task(collect())
        await started.wait()
        retry = asyncio.create_task(collect())
        await asyncio.sleep(0)
        release.set()
        results = await asyncio.gather(first, retry)
        assert launches == ['same-id']
        assert all(any(event['type'] == 'user_message' for event in events) for events in results)
        assert len(chats.list_messages(thread['id'])) == 1
    asyncio.run(scenario())
