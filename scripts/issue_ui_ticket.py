"""Called over trusted SSH; stdout is captured by the browser launcher, never logged."""
import argparse
import json
from pathlib import Path
import urllib.request

parser = argparse.ArgumentParser()
parser.add_argument("--profile", choices=["owner", "work", "personal"], default="owner")
args = parser.parse_args()
token = (Path.home() / ".config/ai-memory/clients" / (args.profile + ".token")).read_text().strip()
request = urllib.request.Request("http://127.0.0.1:8765/v1/ui/ticket", data=b"{}",
    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
with urllib.request.urlopen(request, timeout=15) as response:
    print(response.read().decode())
