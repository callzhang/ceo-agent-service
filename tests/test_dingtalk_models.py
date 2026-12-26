from app.dingtalk_models import DingTalkMessage


def message(*, content="", raw_payload=None):
    return DingTalkMessage(
        open_conversation_id="conversation", open_message_id="message",
        conversation_title="群", single_chat=False, sender_name="sender",
        create_time="2026-12-16 12:06:24", content=content,
        raw_payload=raw_payload or {},
    )


def test_provider_recalled_message_text_is_recalled():
    assert message(content="消息已撤回").is_recalled()
    assert message(content="  该消息已撤回  ").is_recalled()


def test_normal_message_is_not_recalled():
    assert not message(content="请看一下").is_recalled()
