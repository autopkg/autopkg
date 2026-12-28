#!/usr/local/autopkg/python
"""Find the certificates that a web server should have sent, but did not.

A server has to send every certificate between its own and a root that clients trust.
Some leave those out, which nobody notices on a Mac or in a browser.
Those get the missing ones from the address that is in each certificate for this.
curl on Linux does not, and refuses the server.
"""

import os
import re
import subprocess
import warnings
from urllib.parse import urlsplit

# Where Linux distributions keep the roots that curl trusts.
_ROOTS = (
    "/etc/ssl/certs/ca-certificates.crt",  # Debian, Ubuntu, Arch
    "/etc/pki/tls/certs/ca-bundle.crt",  # Fedora, Red Hat
    "/etc/ssl/ca-bundle.pem",  # SUSE
    "/etc/ssl/cert.pem",  # Alpine
)
# Real chains have one or two certificates between the server's and the root.
_MAX_MISSING = 4
_MAX_SIZE = 65536
_TIMEOUT = "20"
_PEM = re.compile(
    rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----\n?", re.DOTALL
)


def roots_path() -> str | None:
    """Return the file with the roots that curl trusts."""
    for name in ("CURL_CA_BUNDLE", "SSL_CERT_FILE"):
        if os.environ.get(name):
            return os.environ[name]
    return next((path for path in _ROOTS if os.path.isfile(path)), None)


def missing_certificates(curl: str, url: str, roots: str) -> list[bytes]:
    """Return the certificates that url's server left out, as PEM.

    The list is empty unless they lead from the server's certificate to one of roots.
    That certificate also has to be valid now, and for the server's name.
    """
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import Encoding
        from cryptography.x509.verification import (
            PolicyBuilder,
            Store,
            VerificationError,
        )
    except ImportError:
        return []
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        return []
    try:
        with open(roots, "rb") as f:
            trusted = _load(f.read())
        sent = _load(_sent_certificates(curl, parts.netloc.rpartition("@")[2]))
        if not trusted or not sent:
            return []
        verifier = (
            PolicyBuilder()
            .store(Store(trusted))
            .build_server_verifier(x509.DNSName(parts.hostname))
        )
        fetched: list[x509.Certificate] = []
        last = sent[0]
        while len(fetched) < _MAX_MISSING:
            issuer = _fetch_issuer(curl, last)
            if issuer is None:
                return []
            fetched.append(issuer)
            try:
                chain = verifier.verify(sent[0], [*sent[1:], *fetched])
            except VerificationError:
                last = issuer
                continue
            return [
                cert.public_bytes(Encoding.PEM) for cert in chain if cert in fetched
            ]
    except (OSError, ValueError, x509.UnsupportedGeneralNameType):
        # A certificate or a name that this cannot read. curl's own error says more.
        pass
    return []


def _load(data: bytes) -> list:
    """Read PEM certificates, without the ones that cannot be read."""
    from cryptography import x509

    certs = []
    with warnings.catch_warnings():
        # Some old roots have a serial number that is not allowed anymore.
        warnings.simplefilter("ignore")
        for block in _PEM.findall(data):
            try:
                certs.append(x509.load_pem_x509_certificate(block))
            except ValueError:
                pass
    return certs


def _sent_certificates(curl: str, server: str) -> bytes:
    """Return the certificates that a server sends, before trusting it.

    The recipe's headers and options can have a password, so this leaves them out.
    """
    return _run(
        [curl, "--insecure", "--head", "--output", os.devnull]
        + ["--write-out", "%{certs}", f"https://{server}/"]
    )


def _fetch_issuer(curl: str, cert):
    """Download the certificate that cert says it was signed with."""
    from cryptography import x509
    from cryptography.x509.oid import AuthorityInformationAccessOID

    try:
        access = cert.extensions.get_extension_for_class(
            x509.AuthorityInformationAccess
        ).value
    except x509.ExtensionNotFound:
        return None
    for one in access:
        address = one.access_location.value
        # It is always http. The signature shows if it is the right one.
        if (
            one.access_method != AuthorityInformationAccessOID.CA_ISSUERS
            or not isinstance(address, str)
            or not address.lower().startswith("http://")
        ):
            continue
        data = _run(
            [curl, "--fail", "--location", "--max-redirs", "3", "--proto", "=http"]
            + ["--max-filesize", str(_MAX_SIZE), "--globoff", "--url", address]
        )
        try:
            issuer = (
                x509.load_pem_x509_certificate(data)
                if data.startswith(b"-----")
                else x509.load_der_x509_certificate(data)
            )
        except ValueError:
            continue
        if issuer.subject == cert.issuer:
            return issuer
    return None


def _run(command: list[str]) -> bytes:
    command = [*command, "--silent", "--max-time", _TIMEOUT]
    return subprocess.run(command, capture_output=True, check=False).stdout
