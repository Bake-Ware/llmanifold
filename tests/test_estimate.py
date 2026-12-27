from llmanifold.proxy import IMAGE_TOKENS, estimate_tokens

BIG = "A" * 3_000_000          # a large picture's base64


def test_anthropic_picture_counts_as_a_picture_not_its_base64():
    body = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is this?"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": BIG}}]}]}
    est = estimate_tokens(body)
    assert IMAGE_TOKENS <= est < IMAGE_TOKENS + 200


def test_openai_and_tool_result_pictures_count_too():
    body = {"messages": [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + BIG}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": BIG}}]}]}]}
    est = estimate_tokens(body)
    assert 2 * IMAGE_TOKENS <= est < 2 * IMAGE_TOKENS + 200


def test_text_is_still_counted():
    assert estimate_tokens({"messages": [{"role": "user", "content": "x" * 35_000}]}) >= 10_000


def test_speech_counts_as_speech_not_its_base64():
    body = {"messages": [{"role": "user", "content": [
        {"type": "input_audio", "input_audio": {"format": "wav", "data": BIG}}]}]}
    assert IMAGE_TOKENS <= estimate_tokens(body) < IMAGE_TOKENS + 200
