from uuid import uuid4

import pytest


@pytest.mark.parametrize('action', ['d:s', 'd:f', 'p:0', 'p:1', 'm:c', 'm:a', 'm:d',
                                    't:r', 't:R', 't:y', 't:n', 't:x'])
def test_callback_round_trip(action):
    from lostfound.telegram.buttons import callback_data, parse_callback

    ident = uuid4()
    version = 3 if action.startswith(('d:', 'p:')) else None
    data = callback_data(action, ident, version)
    assert ident.hex in data and len(data.encode()) <= 64
    assert parse_callback(data) == (action, ident, version)


@pytest.mark.parametrize('data', [
    '', 'm:c:invalid', 'm:v:' + '0' * 32, 'm:c:' + '0' * 32 + ':1',
    'd:s:' + '0' * 32 + ':0', 'p:2:' + '0' * 32 + ':1', 'd:f:' + '0' * 32,
    'd:s:' + '0' * 32 + ':' + '9' * 40,
])
def test_rejects_invalid_callback(data):
    from lostfound.telegram.buttons import parse_callback

    assert parse_callback(data) is None


@pytest.mark.parametrize('prefix', ['c', 'f', 'm'])
def test_accepts_deep_link(prefix):
    from lostfound.telegram.buttons import parse_deep_link

    ident = uuid4()
    assert parse_deep_link(f'{prefix}_{ident.hex}') == (prefix, ident)


def test_rejects_invalid_deep_link():
    from lostfound.telegram.buttons import parse_deep_link

    assert parse_deep_link('x_' + uuid4().hex) is None
    assert parse_deep_link('c_' + str(uuid4())) is None
