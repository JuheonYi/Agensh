"""Azure-only egress: transparent inference forwarding with refreshing Entra auth."""

import http.server
import json
import os
from pathlib import Path
import shutil
import tempfile
import urllib.error
import urllib.request

from .providers import SCOPE, azure_url


def serve(worker, port=4180):
    from azure.core.exceptions import ClientAuthenticationError
    from azure.identity import DefaultAzureCredential, get_bearer_token_provider

    # Never write the host login cache or expose it to workers / trajectory archives.
    with tempfile.TemporaryDirectory(prefix="agensh-azure-") as directory:
        for name in ("azureProfile.json", "msal_token_cache.json", "clouds.config"):
            source = Path("/auth") / name
            if source.is_file():
                shutil.copyfile(source, Path(directory) / name)
        os.environ["AZURE_CONFIG_DIR"] = directory
        credential = DefaultAzureCredential(exclude_managed_identity_credential=True)
        try:
            token_provider = get_bearer_token_provider(credential, SCOPE)
            token_provider()

            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_GET(self):
                    if self.path != "/healthz":
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"ok\n")

                def do_POST(self):
                    sent_headers = False
                    try:
                        url = azure_url(worker, self.path)
                        length = int(self.headers.get("Content-Length", "0"))
                        if length <= 0 or self.headers.get("Transfer-Encoding"):
                            raise ValueError("Expected fixed-length JSON request")
                        body = self.rfile.read(length)
                        payload = json.loads(body)
                        if not isinstance(payload, dict):
                            raise ValueError("Expected a JSON request object")
                        if payload.get("model", worker["wire_model"]) != worker["wire_model"]:
                            raise ValueError("Request model differs from configured deployment")
                        token = token_provider()
                        request = urllib.request.Request(url, data=body, headers={
                            "Content-Type": "application/json", "Authorization": f"Bearer {token}",
                        })
                        try:
                            response = urllib.request.urlopen(request, timeout=600)
                        except urllib.error.HTTPError as error:
                            response = error
                        with response:
                            self.send_response(response.code)
                            for key in ("Content-Type", "Retry-After", "x-request-id"):
                                if response.headers.get(key):
                                    self.send_header(key, response.headers[key])
                            self.end_headers()
                            sent_headers = True
                            while block := response.read(65536):
                                self.wfile.write(block)
                                self.wfile.flush()
                    except ClientAuthenticationError as error:
                        print(f"Azure authentication failed: {type(error).__name__}", flush=True)
                        self.send_error(502, "Azure credential acquisition failed")
                    except (ValueError, OSError) as error:
                        print(f"Azure egress failed: {type(error).__name__}: {error}", flush=True)
                        if sent_headers:
                            self.close_connection = True
                        else:
                            self.send_error(502, "Azure request rejected or upstream unavailable")

            with http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler) as server:
                print(f"Azure egress ready: {worker['model']} / {worker['endpoint']}", flush=True)
                server.serve_forever()
        finally:
            credential.close()


if __name__ == "__main__":
    serve(json.loads(os.environ["LLM_PROVIDER"]))
