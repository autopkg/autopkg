#!/usr/local/autopkg/python

import datetime
import http.server
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from importlib import import_module
from unittest.mock import patch

from autopkglib import ProcessorError, is_linux
from autopkglib.certchain import missing_certificates, roots_path
from autopkglib.URLGetter import URLGetter

try:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
    )
    from cryptography.x509.oid import (
        AuthorityInformationAccessOID,
        ExtendedKeyUsageOID,
        NameOID,
    )

    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False

urlgetter_module = import_module("autopkglib.URLGetter")
CURL = shutil.which("curl")


def curl_can_show_certificates():
    if not CURL or not is_linux():
        return False
    shown = subprocess.run([CURL, "--version"], capture_output=True, text=True).stdout
    version = re.match(r"curl (\d+)\.(\d+)", shown)
    return bool(version) and (int(version[1]), int(version[2])) >= (7, 88)


class Authority:
    """A certificate, and how to make others with it."""

    def __init__(self, name, issuer=None, address=None, host=None, days=30):
        now = datetime.datetime.now(datetime.timezone.utc)
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        issuer = issuer or self
        public = self.key.public_key()
        builder = (
            x509.CertificateBuilder()
            .subject_name(self.name)
            .issuer_name(issuer.name)
            .public_key(public)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=60))
            .not_valid_after(now + datetime.timedelta(days=days))
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    issuer.key.public_key()
                ),
                False,
            )
            .add_extension(x509.BasicConstraints(host is None, None), True)
        )
        if host is None:
            usage = {
                name: name in ("key_cert_sign", "crl_sign")
                for name in (
                    "digital_signature",
                    "content_commitment",
                    "key_encipherment",
                    "data_encipherment",
                    "key_agreement",
                    "key_cert_sign",
                    "crl_sign",
                    "encipher_only",
                    "decipher_only",
                )
            }
            builder = builder.add_extension(
                x509.SubjectKeyIdentifier.from_public_key(public), False
            ).add_extension(x509.KeyUsage(**usage), True)
        else:
            builder = builder.add_extension(
                x509.SubjectAlternativeName([x509.DNSName(host)]), False
            ).add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False
            )
        if address:
            access = x509.AccessDescription(
                AuthorityInformationAccessOID.CA_ISSUERS,
                x509.UniformResourceIdentifier(address),
            )
            builder = builder.add_extension(
                x509.AuthorityInformationAccess([access]), False
            )
        self.cert = builder.sign(issuer.key, hashes.SHA256())
        self.pem = self.cert.public_bytes(Encoding.PEM)
        self.der = self.cert.public_bytes(Encoding.DER)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, dict(self.headers)))
        answer = self.server.answers.get(self.path)
        if isinstance(answer, str):
            self.send_response(302)
            self.send_header("Location", answer)
            answer = b""
        else:
            self.send_response(404 if answer is None else 200)
        self.send_header("Content-Length", str(len(answer or b"")))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(answer or b"")

    do_HEAD = do_GET

    def log_message(self, *_):
        pass


@unittest.skipUnless(HAVE_CRYPTO, "cryptography is not installed")
@unittest.skipUnless(curl_can_show_certificates(), "needs Linux and curl 7.88")
class TestMissingCertificates(unittest.TestCase):
    """Use curl with real servers on this computer."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.addCleanup(urlgetter_module._missing.clear)
        self.authorities = self.serve()
        self.root = Authority("Root")
        self.roots = self.write("roots.pem", self.root.pem)
        self.outer = Authority("Outer", self.root, self.offer("outer", b""))
        self.offer("outer", self.outer.der)
        env = {"CURL_CA_BUNDLE": self.roots, "no_proxy": "*"}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.getter = URLGetter()
        self.lines = []
        self.getter.output = lambda text, *_, **__: self.lines.append(text)

    def write(self, name, content):
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as f:
            f.write(content)
        return path

    def serve(self, *chain, answers=None):
        """Start a server. With certificates, the first one is its own."""
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # Refused connections would print a traceback.
        server.handle_error = lambda *_: None
        server.answers, server.seen = answers or {}, []
        if chain:
            key = chain[0].key.private_bytes(
                Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
            )
            name = f"server{server.server_port}.pem"
            content = key + b"".join(one.pem for one in chain)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.write(name, content))
            server.socket = context.wrap_socket(
                server.socket, server_side=True, do_handshake_on_connect=False
            )
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        scheme = "https" if chain else "http"
        server.url = f"{scheme}://localhost:{server.server_port}"
        return server

    def offer(self, name, content):
        """Offer a certificate for download, and return its address."""
        self.authorities.answers[f"/{name}"] = content
        return f"{self.authorities.url}/{name}"

    def leaf(self, issuer=None, name="outer", host="localhost", **kwargs):
        address = f"{self.authorities.url}/{name}"
        return Authority(host, issuer or self.outer, address, host, **kwargs)

    def get(self, url, *options):
        command = [CURL, "--silent", "--show-error", "--location", *options, url]
        return self.getter.execute_curl(command)[0]

    def refused(self, url, *options):
        with self.assertRaisesRegex(ProcessorError, r"\(60\)") as caught:
            self.get(url, *options)
        self.assertNotIn(url, str(caught.exception))

    def test_server_without_the_certificate_between(self):
        server = self.serve(self.leaf(), answers={"/a": b"content"})
        found = missing_certificates(CURL, server.url, self.roots)
        self.assertEqual(found, [self.outer.pem])
        for _ in range(2):
            self.assertEqual(self.get(f"{server.url}/a"), "content")
        # It is only looked for once in a run, and only said once.
        self.assertEqual(len(self.authorities.seen), 2)
        self.assertEqual(len(self.lines), 1)
        self.assertIn(f"localhost:{server.server_port} left out", self.lines[0])

    def test_two_missing_certificates(self):
        inner = Authority("Inner", self.outer, f"{self.authorities.url}/outer")
        self.offer("inner", inner.pem)
        server = self.serve(self.leaf(inner, "inner"), answers={"/a": b"content"})
        self.assertEqual(self.get(f"{server.url}/a"), "content")

    def test_redirect_between_two_such_servers(self):
        inner = Authority("Inner", self.root)
        self.offer("inner", inner.der)
        second = self.serve(self.leaf(inner, "inner"), answers={"/b": b"content"})
        first = self.serve(self.leaf(), answers={"/a": f"{second.url}/b"})
        self.assertEqual(self.get(f"{first.url}/a"), "content")
        self.assertEqual(len(self.lines), 2)

    def test_complete_chain_is_left_alone(self):
        server = self.serve(self.leaf(), self.outer, answers={"/a": b"content"})
        self.assertEqual(self.get(f"{server.url}/a"), "content")
        self.assertEqual((self.lines, self.authorities.seen), ([], []))

    def test_other_problems_are_still_refused(self):
        other = Authority("Root")
        stranger = Authority("Outer", other, None)
        self.offer("stranger", stranger.der)
        self.offer("junk", b"junk")
        for problem, leaf in {
            "root that is not trusted": self.leaf(stranger, "stranger"),
            "certificate of somebody else": self.leaf(stranger, "outer"),
            "wrong name": self.leaf(host="example.com"),
            "expired": self.leaf(days=-1),
            "nothing to download": self.leaf(name="nothing"),
            "junk": self.leaf(name="junk"),
            "no address": Authority("localhost", self.outer, None, "localhost"),
            "signed by itself": Authority("localhost", None, None, "localhost"),
        }.items():
            with self.subTest(problem=problem):
                server = self.serve(leaf, answers={"/a": b"content"})
                found = missing_certificates(CURL, server.url, self.roots)
                self.assertEqual(found, [])
                self.refused(f"{server.url}/a")
                self.assertNotIn("/a", [path for path, _ in server.seen])

    def test_a_server_cannot_vouch_for_another_one(self):
        """What is trusted for one server does not make a wrong one pass."""
        good = self.serve(self.leaf(), answers={"/a": b"content"})
        bad = self.serve(self.leaf(host="example.com"), answers={"/b": b"content"})
        good.answers["/c"] = f"{bad.url}/b"
        self.assertEqual(self.get(f"{good.url}/a"), "content")
        self.refused(f"{good.url}/c")

    def test_recipe_that_says_what_to_trust(self):
        server = self.serve(self.leaf(), answers={"/a": b"content"})
        self.refused(f"{server.url}/a", "--cacert", self.roots)
        self.refused(f"{server.url}/a", "--config", os.devnull)
        with patch.dict(os.environ, {"SSL_CERT_DIR": "/missing"}):
            self.refused(f"{server.url}/a")
        self.assertEqual(self.authorities.seen, [])

    def test_headers_are_not_sent_to_a_server_that_is_not_trusted(self):
        server = self.serve(self.leaf(), answers={"/a": b"content"})
        self.get(f"{server.url}/a", "--header", "Authorization: secret")
        sent = [headers.get("Authorization") for _, headers in server.seen]
        self.assertEqual(sent, [None, "secret"])

    def test_error_after_the_chain_is_complete(self):
        server = self.serve(self.leaf())
        with self.assertRaisesRegex(ProcessorError, r"\(22\).*404") as caught:
            self.get(f"{server.url}/a", "--fail")
        self.assertNotIn(server.url, str(caught.exception))

    def test_recipe_that_writes_something_itself(self):
        server = self.serve(self.leaf(), answers={"/a": b"content"})
        text = self.get(f"{server.url}/a", "--write-out", " %{http_code}")
        self.assertEqual(text, "content 200")

    def test_curl_that_cannot_say_which_server_it_was(self):
        """curl before 7.75 does not know the variable for that."""
        failed = subprocess.CalledProcessError(60, ["curl"], stderr="curl: (60) no")
        with (
            patch.object(self.getter, "_run_curl", side_effect=failed),
            self.assertRaisesRegex(ProcessorError, r"^curl: \(60\) no$"),
        ):
            self.getter.execute_curl([CURL, "https://localhost/a"])

    def test_binary_output(self):
        server = self.serve(self.leaf(), answers={"/a": b"\xff\0"})
        command = [CURL, "--silent", "--show-error", f"{server.url}/a"]
        self.assertEqual(self.getter.execute_curl(command, text=False)[0], b"\xff\0")


class TestWithoutLinux(unittest.TestCase):
    def test_other_systems_do_not_look_for_certificates(self):
        error = subprocess.CalledProcessError(60, ["curl"], stderr="curl: (60) no")
        with (
            patch("subprocess.run", side_effect=error) as run,
            patch.object(urlgetter_module, "is_linux", return_value=False),
            self.assertRaisesRegex(ProcessorError, "60"),
        ):
            getter = URLGetter()
            getter.output = lambda *_, **__: None
            getter.execute_curl(["curl", "https://example.invalid"])
        self.assertEqual(run.call_count, 1)

    def test_roots(self):
        with patch.dict(os.environ, {"SSL_CERT_FILE": "/a", "CURL_CA_BUNDLE": "/b"}):
            self.assertEqual(roots_path(), "/b")
        with (
            patch.dict(os.environ, {"SSL_CERT_FILE": "", "CURL_CA_BUNDLE": ""}),
            patch("os.path.isfile", side_effect=lambda path: path.endswith("cert.pem")),
        ):
            self.assertEqual(roots_path(), "/etc/ssl/cert.pem")


if __name__ == "__main__":
    unittest.main()
