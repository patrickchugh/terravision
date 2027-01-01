"""A stand-in Azure sign-in service for planning without a login (issue #307).

The azurerm and azuread providers fetch a sign-in token while they start, with
no setting to skip it. They do have ``metadata_host``, made for private Azure
clouds, which says where the cloud's sign-in service is. For the length of one
plan, TerraVision answers there itself, on this machine only: it names itself
as the sign-in service and hands out a token that is worth nothing. No request
reaches Azure.

It also describes the placeholder subscription, which much code looks up
(``data "azurerm_subscription"``). Every other lookup gets "not found", so the
plan stops and names the data source, as it does on AWS and Google Cloud.

The providers only speak HTTPS, so the server has a certificate made for the
run, which Terraform is told to trust through ``SSL_CERT_FILE``. Go programs
read that variable on Linux, but not on macOS or Windows.
"""

import base64
import json
import os
import shutil
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple

TENANT = "00000000-0000-0000-0000-000000000001"
SUBSCRIPTION = "00000000-0000-0000-0000-000000000002"
CLIENT = "00000000-0000-0000-0000-000000000003"
PRINCIPAL = "00000000-0000-0000-0000-000000000004"
LOCALHOST = "127.0.0.1"


def is_supported() -> bool:
    """Whether Terraform on this machine can be told to trust the server."""
    return sys.platform.startswith("linux") and shutil.which("openssl") is not None


def _segment(content: Dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(content).encode()).decode().rstrip("=")


def _token() -> str:
    """An unsigned token naming the placeholder identity, valid for a day."""
    claims = {
        "tid": TENANT,
        "oid": PRINCIPAL,
        "appid": CLIENT,
        "exp": int(time.time()) + 86400,
    }
    return f"{_segment({'alg': 'none', 'typ': 'JWT'})}.{_segment(claims)}.mock"


def _metadata(url: str) -> Dict[str, Any]:
    """Azure's description of a cloud, with this server as its services."""
    return {
        "name": "AzureCloud",
        "portal": url,
        "authentication": {
            "loginEndpoint": url,
            "audiences": [url],
            "tenant": "common",
            "identityProvider": "AAD",
        },
        "resourceManager": url,
        "microsoftGraphResourceId": url,
        "graph": url,
        "batch": url,
        "media": url,
        # Public names, so addresses the provider builds read as usual
        "suffixes": {
            "storage": "core.windows.net",
            "keyVaultDns": "vault.azure.net",
            "sqlServerHostname": "database.windows.net",
            "acrLoginServer": "azurecr.io",
            "mysqlServerEndpoint": "mysql.database.azure.com",
            "postgresqlServerEndpoint": "postgres.database.azure.com",
        },
    }


def answer(method: str, path: str, url: str) -> Tuple[int, Dict[str, Any]]:
    """The status and body for one request to the stand-in service."""
    path = path.split("?")[0].rstrip("/")
    if path == "/metadata/endpoints":
        return 200, _metadata(url)
    if method == "POST" and path.endswith("/token"):
        return 200, {
            "token_type": "Bearer",
            "expires_in": 86400,
            "access_token": _token(),
        }
    if path == f"/subscriptions/{SUBSCRIPTION}":
        return 200, {
            "id": path,
            "subscriptionId": SUBSCRIPTION,
            "displayName": "placeholder",
            "state": "Enabled",
            "tenantId": TENANT,
        }
    if path == f"/subscriptions/{SUBSCRIPTION}/providers":
        # azurerm 3 and 4 list the registered services while they start
        return 200, {"value": []}
    return 404, {
        "error": {
            "code": "ResourceNotFound",
            "message": "Planned with placeholder credentials: nothing can be looked up",
        }
    }


class _Handler(BaseHTTPRequestHandler):
    timeout = 30

    def _reply(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        url = f"https://{LOCALHOST}:{self.server.server_address[1]}/"
        status, content = answer(self.command, self.path, url)
        body = json.dumps(content).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = _reply

    def log_message(self, format: str, *args: Any) -> None:
        """Keep requests out of TerraVision's output."""


def _make_certificate(folder: str) -> Tuple[str, str]:
    """Write a certificate and key for this machine, good for two days."""
    cert = os.path.join(folder, "azure_signin_cert.pem")
    key = os.path.join(folder, "azure_signin_key.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-nodes", "-days", "2"]
        + ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1"]
        + ["-subj", "/CN=TerraVision placeholder sign-in"]
        + ["-addext", f"subjectAltName=IP:{LOCALHOST}"]
        + ["-keyout", key, "-out", cert],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    return cert, key


def _trust_file(folder: str, cert: str) -> str:
    """The certificates this machine already trusts, plus the server's own."""
    usual = os.environ.get("SSL_CERT_FILE") or ssl.get_default_verify_paths().cafile
    path = os.path.join(folder, "azure_signin_trust.pem")
    with open(path, "w", encoding="utf-8") as trust:
        for source in (usual, cert):
            if source and os.path.exists(source):
                with open(source, encoding="utf-8") as handle:
                    trust.write(handle.read() + "\n")
    return path


class SignInServer:
    """The stand-in service, running for the length of a ``with`` block."""

    def __init__(self, folder: str):
        self.folder = folder
        self.host = ""
        self.trust_file = ""
        self._server: Optional[ThreadingHTTPServer] = None

    def __enter__(self) -> "SignInServer":
        cert, key = _make_certificate(self.folder)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        os.remove(key)
        # Port 0: any free port, so runs side by side do not collide
        self._server = ThreadingHTTPServer((LOCALHOST, 0), _Handler)
        self._server.daemon_threads = True
        self._server.socket = context.wrap_socket(
            self._server.socket, server_side=True, do_handshake_on_connect=False
        )
        self.host = f"{LOCALHOST}:{self._server.server_address[1]}"
        self.trust_file = _trust_file(self.folder, cert)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_: Any) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
