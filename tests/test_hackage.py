import hashlib
import json

import pytest

from hackage_conda.hackage import Hackage

BASE = "https://hackage.haskell.org"


def _fake(routes):
    calls = []

    def fetch(url, accept=None):
        calls.append((url, accept))
        return routes[url]

    return fetch, calls


def test_latest_version_picks_highest_normal_version():
    body = json.dumps({"normal-version": ["0.2.9.0", "0.2.21.1", "0.2.10.0"]}).encode()
    fetch, calls = _fake({f"{BASE}/package/foo/preferred": body})
    assert Hackage(fetch).latest_version("foo") == "0.2.21.1"
    assert calls[0][1] == "application/json"


def test_latest_version_empty_raises():
    fetch, _ = _fake({f"{BASE}/package/foo/preferred": b'{"normal-version": []}'})
    with pytest.raises(ValueError, match="no versions found"):
        Hackage(fetch).latest_version("foo")


def test_tarball_sha256_uses_tarball_url():
    data = b"tarball bytes"
    url = f"{BASE}/package/foo-1.0/foo-1.0.tar.gz"
    fetch, _ = _fake({url: data})
    assert Hackage(fetch).tarball_sha256("foo", "1.0") == hashlib.sha256(data).hexdigest()


def test_latest_revision_list_of_dicts():
    url = f"{BASE}/package/foo-1.0/revisions/"
    body = json.dumps([{"number": 0}, {"number": 1}, {"number": 5}]).encode()
    fetch, _ = _fake({url: body})
    assert Hackage(fetch).latest_revision("foo", "1.0") == 5


def test_latest_revision_never_revised_is_zero():
    url = f"{BASE}/package/foo-1.0/revisions/"
    fetch, _ = _fake({url: json.dumps([{"number": 0}]).encode()})
    assert Hackage(fetch).latest_revision("foo", "1.0") == 0
    fetch, _ = _fake({url: b"[]"})
    assert Hackage(fetch).latest_revision("foo", "1.0") == 0


def test_latest_cabal_sha256_uses_latest_revision_url():
    data = b"revised cabal"
    url = f"{BASE}/package/foo-1.0/foo.cabal"
    fetch, _ = _fake({url: data})
    assert Hackage(fetch).latest_cabal_sha256("foo", "1.0") == hashlib.sha256(data).hexdigest()


def test_cabal_text_url():
    url = f"{BASE}/package/foo-1.0/foo.cabal"
    fetch, _ = _fake({url: b"name: foo\n"})
    assert Hackage(fetch).cabal_text("foo", "1.0") == "name: foo\n"
