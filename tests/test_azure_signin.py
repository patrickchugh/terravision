"""The stand-in Azure sign-in service used for planning (issue #307)."""

import json
import ssl
import urllib.error
import urllib.request

import pytest

from modules import azure_signin


@pytest.fixture
def service(tmp_path):
    with azure_signin.SignInServer(str(tmp_path)) as running:
        yield running


def _call(service, path, data=None):
    context = ssl.create_default_context(cafile=service.trust_file)
    request = urllib.request.Request(f"https://{service.host}{path}", data=data)
    with urllib.request.urlopen(request, context=context, timeout=5) as response:
        return json.load(response)


def test_it_names_itself_as_the_sign_in_service(service):
    cloud = _call(service, "/metadata/endpoints?api-version=2022-09-01")
    url = f"https://{service.host}/"
    assert cloud["authentication"]["loginEndpoint"] == url
    assert cloud["resourceManager"] == url
    assert cloud["suffixes"]["storage"] == "core.windows.net"


def test_its_token_names_only_the_placeholder_identity(service):
    reply = _call(service, f"/{azure_signin.TENANT}/oauth2/v2.0/token", b"grant=x")
    header, claims, signature = reply["access_token"].split(".")
    assert header == azure_signin._segment({"alg": "none", "typ": "JWT"})
    assert signature == "mock"


def test_only_the_placeholder_subscription_can_be_looked_up(service):
    found = _call(service, f"/subscriptions/{azure_signin.SUBSCRIPTION}?api-version=1")
    assert found["displayName"] == "placeholder"
    with pytest.raises(urllib.error.HTTPError) as error:
        _call(service, f"/subscriptions/{azure_signin.SUBSCRIPTION}/resourceGroups/rg")
    assert error.value.code == 404


def test_it_listens_on_this_machine_only_and_keeps_no_key(service, tmp_path):
    assert service.host.startswith("127.0.0.1:")
    assert not (tmp_path / "azure_signin_key.pem").exists()


def test_it_stops_when_the_plan_is_done(tmp_path):
    with azure_signin.SignInServer(str(tmp_path)) as service:
        pass
    with pytest.raises(urllib.error.URLError):
        _call(service, "/metadata/endpoints")


@pytest.mark.parametrize("system", ["darwin", "win32"])
def test_terraform_cannot_be_told_to_trust_it_elsewhere(monkeypatch, system):
    monkeypatch.setattr(azure_signin.sys, "platform", system)
    assert not azure_signin.is_supported()
