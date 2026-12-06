import re
from unittest import mock

import pytest
import requests

from mopidy_spotify import utils


def test_time_logger(caplog: pytest.LogCaptureFixture):
    with utils.time_logger("task"):
        pass

    assert re.match(r".*task took \d+ms.*", caplog.text)


def test_group_by_type():
    mocks = [mock.Mock(type=i % 3) for i in range(10)]

    types = []
    groups = []
    for mock_type, mock_group in utils.group_by_type(mocks):
        types.append(mock_type)
        groups.append(list(mock_group))

    assert types == [0, 1, 2]
    assert groups == [
        [mocks[0], mocks[3], mocks[6], mocks[9]],
        [mocks[1], mocks[4], mocks[7]],
        [mocks[2], mocks[5], mocks[8]],
    ]


def test_group_by_type_sorts():
    mocks = [
        mock.Mock(type="foo"),
        mock.Mock(type="bar"),
        None,
        mock.Mock(type="foo"),
        mock.Mock(type="baz"),
    ]

    types = []
    groups = []
    for mock_type, mock_group in utils.group_by_type(mocks):
        types.append(mock_type)
        groups.append(list(mock_group))

    assert types == ["bar", "baz", "foo"]
    assert groups == [
        [mocks[1]],
        [mocks[4]],
        [mocks[0], mocks[3]],
    ]


def test_get_requests_session_uses_configured_proxy():
    session = utils.get_requests_session(
        {"scheme": "http", "hostname": "proxy.example.com", "port": 8080}
    )

    assert session.proxies == {
        "http": "http://proxy.example.com:8080",
        "https": "http://proxy.example.com:8080",
    }


def test_get_requests_session_uses_proxy_env_without_proxy_config(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy.example.com:3128")
    session = utils.get_requests_session(None)
    request = session.prepare_request(
        requests.Request("GET", "https://api.spotify.com/")
    )

    proxies = requests.utils.resolve_proxies(
        request, session.proxies, trust_env=session.trust_env
    )

    assert proxies["https"] == "http://env-proxy.example.com:3128"
