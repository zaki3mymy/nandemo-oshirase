import pytest

from nandemo_oshirase.lambda_function import LineMessage, split_into_batches


class TestSplitIntoBatches:
    @pytest.mark.parametrize(
        ("count", "sizes"),
        [(0, []), (3, [3]), (5, [5]), (6, [5, 1]), (10, [5, 5]), (11, [5, 5, 1])],
    )
    def test_splits_in_order(self, count, sizes):
        messages: list[LineMessage] = [{"type": "text", "text": f"msg{i}"} for i in range(count)]

        batches = split_into_batches(messages)

        assert [len(batch) for batch in batches] == sizes
        assert [message for batch in batches for message in batch] == messages

    def test_custom_size(self):
        messages: list[LineMessage] = [{"type": "text", "text": f"msg{i}"} for i in range(7)]

        batches = split_into_batches(messages, batch_size=3)

        assert batches == [messages[:3], messages[3:6], messages[6:]]
