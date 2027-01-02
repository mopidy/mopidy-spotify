from __future__ import annotations

import contextlib
import itertools
import logging
import operator
import time
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING

import httpx
from mopidy import httpclient

from mopidy_spotify import Extension

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

    from mopidy.config import ProxyConfig

    from mopidy_spotify.web import LinkType, WebLink

logger = logging.getLogger(__name__)
TRACE = logging.getLevelNamesMapping()["TRACE"]


def get_httpx_client(proxy_config: ProxyConfig | None) -> httpx.Client:
    try:
        ext_version = version(Extension.dist_name)
    except PackageNotFoundError:
        ext_version = "0.0.0+local"
    user_agent = f"{Extension.dist_name}/{ext_version}"
    return httpx.Client(
        proxy=httpclient.format_proxy(proxy_config) if proxy_config else None,
        headers={"user-agent": httpclient.format_user_agent(user_agent)},
        follow_redirects=True,
    )


@contextlib.contextmanager
def time_logger(name: str, level: int = TRACE) -> Generator[None]:
    start = time.time()
    yield
    end = time.time() - start
    logger.log(level, f"{name} took {int(end * 1000)}ms")


def flatten[T](list_of_lists: Iterable[Iterable[T]]) -> list[T]:
    return [item for sublist in list_of_lists for item in sublist]


def group_by_type(
    links: Iterable[WebLink | None],
) -> Generator[tuple[LinkType, Iterable[WebLink]]]:
    link_type_getter = operator.attrgetter("type")
    filtered: list[WebLink] = [u for u in links if u is not None]
    yield from itertools.groupby(
        sorted(filtered, key=link_type_getter), link_type_getter
    )
