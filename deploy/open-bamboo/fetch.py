"""Download only the pinned ARM64 release at image build time."""
import hashlib
import io
import tarfile
import urllib.request
from pathlib import Path

URL = "https://github.com/persano/bamboo-network/releases/download/v0.2.78/obn-linux-aarch64.tar.gz"
SHA256 = "4898107feb9f9482d45a4f94bda597132f080f7564d847433a4eb0506a7f6ad9"
MEMBER = "obn-linux-aarch64/lib/v02.09.02/libbambu_networking.so"


with urllib.request.urlopen(URL, timeout=90) as response:
    archive = response.read(6_000_000)
if hashlib.sha256(archive).hexdigest() != SHA256:
    raise ValueError("Archive SHA256 mismatch")
with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
    binary = bundle.extractfile(MEMBER).read()
if binary[:6] != b"\x7fELF\x02\x01" or int.from_bytes(binary[18:20], "little") != 183:
    raise ValueError("Expected an AArch64 ELF library")
Path("libbambu_networking.so").write_bytes(binary)
