#!/bin/sh
# Standalone CLI from the upstream @openai/codex Linux npm package.
set -eu
version=0.172.0
case "$(uname -m)" in
    x86_64) arch=x64; triple=x86_64-unknown-linux-musl
        digest='YJq6Wz3PFXV5LZ0OQc3/o+gpM3pLmQ/8n8uM2zF/m0O/8zED+uSPT8Ln1KGRrqR8Q6eon9YdWlhueAunVTZ+eg==' ;;
    aarch64) arch=arm64; triple=aarch64-unknown-linux-musl
        digest='qLH5VdeTkPlknWgKkU11IlGMyyxKXp9vcj65libT3Zp4P3Kt7gEbK4YDXlDBqWtA09+fGnIUpWERs6BaNo86DA==' ;;
    *) echo "Unsupported Codex platform" >&2; exit 1 ;;
esac
if [ "$#" -eq 1 ]; then
    archive="$1"
else
    archive="$(mktemp)"
    trap 'rm -f "$archive"' EXIT
    curl -fsSL --retry 4 --retry-all-errors "https://registry.npmjs.org/@openai/codex/-/codex-${version}-linux-${arch}.tgz" -o "$archive"
fi
python -c 'import base64,hashlib,sys
with open(sys.argv[1], "rb") as src:
    digest = hashlib.file_digest(src, "sha512").digest()
if digest != base64.b64decode(sys.argv[2]): raise SystemExit("Codex package checksum mismatch")' "$archive" "$digest"
mkdir -p /opt/agenticsre-codex
tar -xzf "$archive" --strip-components=3 -C /opt/agenticsre-codex "package/vendor/$triple"
ln -s /opt/agenticsre-codex/bin/codex /usr/local/bin/codex
codex --version
