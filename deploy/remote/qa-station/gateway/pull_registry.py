"""Loopback-only, read-only OCI fixture, populated from a cached QA gateway image."""
import hashlib
import io
import json
import subprocess
import tarfile
import tempfile


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def serve_image(local, kube, namespace, node, token, workload):
    # A unique reference and Always pull policy require a registry lookup on
    # each rollout, even when another trial already cached the layer content.
    port = 20000 + int(token[:8], 16) % 10000
    reference = f"127.0.0.1:{port}/qa/catalogue:{token}"
    with tempfile.TemporaryFile() as saved, tempfile.TemporaryFile() as files:
        subprocess.run(["docker", "image", "save", "nginx:stable-alpine"], stdout=saved, check=True, timeout=90)
        saved.seek(0)
        with tarfile.open(fileobj=saved) as source, tarfile.open(fileobj=files, mode="w") as target:
            def add(name, data):
                item = tarfile.TarInfo(name)
                item.size = len(data)
                target.addfile(item, io.BytesIO(data))

            descriptor, = json.load(source.extractfile("manifest.json"))
            def blob(name, media):
                data = source.extractfile(name).read()
                if media.endswith(".tar") and data.startswith(b"\x1f\x8b"):
                    media += "+gzip"
                identifier = digest(data)
                add("v2/qa/catalogue/blobs/" + identifier, data)
                return {"mediaType":media, "digest":identifier, "size":len(data)}

            manifest_type = "application/vnd.oci.image.manifest.v1+json"
            manifest = json.dumps({"schemaVersion":2, "mediaType":manifest_type,
                "config":blob(descriptor["Config"], "application/vnd.oci.image.config.v1+json"),
                "layers":[blob(p, "application/vnd.oci.image.layer.v1.tar") for p in descriptor["Layers"]]}).encode()
            identifier = digest(manifest)
            for suffix in (identifier, token):
                add("v2/qa/catalogue/manifests/" + suffix, manifest)
        config = f"""pid /tmp/nginx.pid;
error_log stderr;
events {{}}
http {{
    access_log /dev/stdout;
    client_body_temp_path /tmp/client;
    proxy_temp_path /tmp/proxy;
    fastcgi_temp_path /tmp/fastcgi;
    uwsgi_temp_path /tmp/uwsgi;
    scgi_temp_path /tmp/scgi;
    server {{
        listen 8080;
        root /tmp;
        location = /v2/ {{ return 200 '{{}}'; }}
        location /v2/qa/catalogue/manifests/ {{
            if (!-f /tmp/available) {{ return 404; }}
            add_header Docker-Content-Digest "{identifier}";
            default_type {manifest_type};
        }}
        location /v2/qa/catalogue/blobs/ {{ default_type application/octet-stream; }}
    }}
}}
"""
        local("create", "-f", "-", body={"apiVersion":"v1", "kind":"ConfigMap",
              "metadata":{"name":"pull-registry"}, "data":{"registry.conf":config}})
        spec = workload("registry", node)["spec"]["template"]["spec"]
        spec["volumes"][0]["configMap"]["name"] = "pull-registry"
        spec["containers"][0]["ports"] = [{"containerPort":8080, "hostIP":"127.0.0.1", "hostPort":port}]
        local("create", "-f", "-", body={"apiVersion":"v1", "kind":"Pod", "metadata":{"name":"pull-registry"}, "spec":spec})
        local("wait", "--for=condition=Ready", "pod/pull-registry", "--timeout=60s", timeout=70)
        files.seek(0)
        subprocess.run([*kube, "-n", namespace, "exec", "-i", "pod/pull-registry", "--",
                        "tar", "-xf", "-", "-C", "/tmp"], stdin=files, check=True, timeout=90)
    return reference, identifier
