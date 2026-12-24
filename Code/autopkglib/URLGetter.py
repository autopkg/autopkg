#!/usr/local/autopkg/python
#
# Copyright 2018 Michal Moravec
# Based on code from Greg Neagle, Timothy Sutton and Per Olofsson
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""See docstring for URLGetter class"""

import os.path
import subprocess
import tempfile
from collections.abc import Sequence
from typing import NoReturn
from urllib.parse import urlsplit

from autopkglib import Processor, ProcessorError, find_binary, is_linux, is_windows

__all__ = ["URLGetter"]

# curl's exit code for a certificate that does not lead to a trusted root.
_UNTRUSTED = 60
# With one of these, the recipe says itself what to trust, or may do so in a file.
_TRUST_OPTIONS = (
    "--cacert",
    "--capath",
    "--ca-native",
    "--pinnedpubkey",
    "--config",
    "-K",
)
_MAX_INCOMPLETE_SERVERS = 5
# The certificates that servers left out, so that a run only looks for them once.
_missing: dict[str, list[bytes]] = {}


class URLGetter(Processor):
    """Handles curl HTTP operations. Serves only as superclass. Not for direct use."""

    description = __doc__

    def __init__(self, env=None, infile=None, outfile=None):
        super().__init__(env, infile, outfile)
        if not self.env:
            self.env = {}

    def curl_binary(self) -> str:
        """Return a path to a curl binary, priority in the order below.
        Return None if none found.
        1. env['CURL_PATH']
        2. app pref 'CURL_PATH'
        3. a 'curl' binary that can be found in the PATH environment variable
        4. '/usr/bin/curl' (POSIX-y platforms only)
        """

        curlbin = find_binary("curl", self.env)
        if curlbin is not None:
            return curlbin

        raise ProcessorError("Unable to locate or execute any curl binary")

    def prepare_curl_cmd(self) -> list[str]:
        """Assemble basic curl command and return it."""
        if is_windows() and "windows\\system32" in self.curl_binary().lower():
            # if using windows default curl, --compressed is not supported
            return [self.curl_binary(), "--location"]
        return [self.curl_binary(), "--compressed", "--location"]

    def add_curl_headers(self, curl_cmd, headers) -> None:
        """Add headers to curl_cmd."""
        if headers:
            for header, value in headers.items():
                curl_cmd.extend(["--header", f"{header}: {value}"])

    def add_curl_common_opts(self, curl_cmd) -> None:
        """Add request_headers and curl_opts to curl_cmd."""
        self.add_curl_headers(curl_cmd, self.env.get("request_headers"))

        for item in self.env.get("curl_opts", []):
            curl_cmd.extend([item])

    def produce_etag_headers(self) -> NoReturn:
        """Removed — now lives on URLDownloader."""
        raise ProcessorError(
            "produce_etag_headers() has moved to URLDownloader. "
            "Subclasses of URLGetter that need this method should subclass URLDownloader instead."
        )

    def clear_header(self, header) -> None:
        """Clear header dictionary."""
        # Save redirect URL before clear
        http_redirected = header.get("http_redirected", None)
        header.clear()
        header["http_result_code"] = "000"
        header["http_result_description"] = ""
        # Restore redirect URL
        header["http_redirected"] = http_redirected

    def parse_http_protocol(self, line, header) -> None:
        """Parse first HTTP header line."""
        try:
            header["http_result_code"] = line.split(None, 2)[1]
            header["http_result_description"] = line.split(None, 2)[2]
        except IndexError:
            pass

    def parse_http_header(self, line, header) -> None:
        """Parse single HTTP header line."""
        part = line.split(None, 1)
        fieldname = part[0].rstrip(":").lower()
        try:
            header[fieldname] = part[1]
        except IndexError:
            header[fieldname] = ""

    def parse_curl_error(self, proc_stderr) -> str:
        """Report curl failure."""
        curl_err = ""
        try:
            curl_err = proc_stderr.rstrip("\n")
            curl_err = curl_err.split(None, 2)[2]
        except IndexError:
            pass

        return curl_err

    def _curl_stderr_text(self, proc_stderr) -> str:
        """Return curl stderr as text for error reporting."""
        if isinstance(proc_stderr, bytes):
            return proc_stderr.decode("utf-8", errors="replace")
        if proc_stderr is None:
            return "curl failed without diagnostic output"
        return str(proc_stderr)

    def parse_ftp_header(self, line, header) -> None:
        """Parse single FTP header line."""
        part = line.split(None, 1)
        responsecode = part[0]
        if responsecode == "213":
            # This is the reply to curl's SIZE command on the file
            # We can map it to the HTTP content-length header
            try:
                header["content-length"] = part[1]
            except IndexError:
                pass
        elif responsecode.startswith("55"):
            header["http_result_code"] = "404"
            header["http_result_description"] = line
        elif responsecode == "150" or responsecode == "125":
            header["http_result_code"] = "200"
            header["http_result_description"] = line

    def parse_headers(self, raw_headers: str) -> dict[str, str | None]:
        """Parse headers from curl."""
        header: dict[str, str | None] = {}
        self.clear_header(header)
        for line in raw_headers.splitlines():
            if line.startswith("HTTP/"):
                self.parse_http_protocol(line, header)
            elif ": " in line:
                self.parse_http_header(line, header)
            elif self.env.get("url", "").startswith("ftp://"):
                self.parse_ftp_header(line, header)
            elif line == "":
                # we got an empty line; end of headers (or curl exited)
                if header.get("http_result_code") in [
                    "301",
                    "302",
                    "303",
                    "307",
                    "308",
                ]:
                    # redirect, so more headers are coming.
                    # Throw away the headers we've received so far
                    header["http_redirected"] = header.get("location", None)
                    self.clear_header(header)
        return header

    def execute_curl(self, curl_cmd, text=True) -> tuple[str, str, int]:
        """Execute curl command. Return stdout, stderr and return code."""
        try:
            try:
                result = self._run_curl(curl_cmd, text)
            except subprocess.CalledProcessError as e:
                if e.returncode != _UNTRUSTED or not is_linux():
                    raise
                result = self._run_curl_with_missing_certificates(curl_cmd, text, e)
        except subprocess.CalledProcessError as e:
            stderr = self._curl_stderr_text(e.stderr)
            self.output(f"ERROR: {stderr.removeprefix('curl: ')}")
            raise ProcessorError(stderr) from e
        return result.stdout, result.stderr, result.returncode

    def _run_curl(self, curl_cmd: Sequence[str], text: bool):
        return subprocess.run(
            curl_cmd,
            shell=False,
            capture_output=True,
            check=True,
            text=text,
            errors="ignore" if text else None,
        )

    def _run_curl_with_missing_certificates(
        self,
        curl_cmd: Sequence[str],
        text: bool,
        error: subprocess.CalledProcessError,
    ):
        """Run curl again with the certificates that servers left out.

        macOS gets those by itself. Raises error if that is not what was wrong.
        """
        # Only Linux has the package that this needs.
        from autopkglib.certchain import missing_certificates, roots_path

        roots = roots_path()
        if (
            roots is None
            or os.environ.get("SSL_CERT_DIR")
            or any(str(arg).startswith(_TRUST_OPTIONS) for arg in curl_cmd)
        ):
            raise error
        # A redirect can lead to another server, so curl has to say which one it was.
        report = ["--write-out", "%{onerror}%{stderr}\n%{url_effective}"]
        trust: list[str] = []
        servers: set[str] = set()
        with tempfile.NamedTemporaryFile(suffix=".pem") as bundle:
            with open(roots, "rb") as f:
                bundle.write(f.read() + b"\n")
            while len(servers) < _MAX_INCOMPLETE_SERVERS:
                try:
                    self._run_curl([*curl_cmd, *trust, *report], text)
                except subprocess.CalledProcessError as e:
                    url = self._curl_stderr_text(e.stderr).rpartition("\n")[2]
                else:
                    raise error
                server = urlsplit(url).netloc.rpartition("@")[2]
                if server in servers:
                    raise error
                servers.add(server)
                if server not in _missing:
                    _missing[server] = missing_certificates(curl_cmd[0], url, roots)
                    if _missing[server]:
                        self.output(
                            f"{server} left out part of its certificate chain, so "
                            "AutoPkg downloaded and verified the missing part"
                        )
                if not _missing[server]:
                    raise error
                bundle.write(b"".join(_missing[server]))
                bundle.flush()
                trust = ["--cacert", bundle.name]
                try:
                    return self._run_curl([*curl_cmd, *trust], text)
                except subprocess.CalledProcessError as e:
                    if e.returncode != _UNTRUSTED:
                        raise
        raise error

    def download_with_curl(self, curl_cmd, text=True) -> str:
        """Launch curl, return its output, and handle failures."""
        # execute_curl runs curl with check=True, so a nonzero exit already
        # raises ProcessorError there and never reaches us.
        proc_stdout, _, _ = self.execute_curl(curl_cmd, text)
        self.output(f"Curl command: {curl_cmd}", verbose_level=4)
        return proc_stdout

    def download(self, url, headers=None, text=False) -> str:
        """Download content with default curl options."""
        curl_cmd = self.prepare_curl_cmd()
        self.add_curl_headers(curl_cmd, headers)
        curl_cmd.append(url)
        output = self.download_with_curl(curl_cmd, text)
        return output

    def download_to_file(self, url, filename, headers=None) -> str:
        """Download content to a file with default curl options."""
        curl_cmd = self.prepare_curl_cmd()
        self.add_curl_headers(curl_cmd, headers)
        curl_cmd.append(url)
        curl_cmd.extend(["-o", filename])
        self.download_with_curl(curl_cmd, text=False)
        if os.path.exists(filename):
            return filename
        raise ProcessorError(f"{filename} was not written!")

    def main(self) -> None:
        pass


if __name__ == "__main__":
    PROCESSOR = URLGetter()
    PROCESSOR.execute_shell()
