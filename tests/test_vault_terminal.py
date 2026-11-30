import json
from pathlib import Path
import threading
import urllib.request
import urllib.error

import pytest

from ai_memory.errors import MemoryServiceError
from ai_memory.http_server import make_http_server
from ai_memory.ui_auth import BrowserAuth
from ai_memory.storage import atomic_write_json
from test_contracts import setup, call, event, memory


def raw_note(core, owner, ctx, path="/Personal/notes.md", text="My actual note."):
    source = event(core, owner, ctx, content=text or "Create an empty note.")
    result = call(core, owner, ctx, "vault_write", {"path": path, "text": text, "source_event_id": source})
    assert result["ok"], result
    return result["data"]


def test_notes_save_source_hash_idempotency_and_external_conflict(setup):
    core, owner, _, ctx = setup
    first = raw_note(core, owner, ctx)
    read = call(core, owner, ctx, "vault_read", {"path": first["path"]})["data"]
    assert read["text"] == "My actual note."
    note = core.config.vault_dir / "Personal/notes.md"
    note.write_text("Manual Obsidian edit.", encoding="utf8")
    source = event(core, owner, ctx, content="My second note.")
    request = {"path": first["path"], "text": "My second note.", "expected_hash": read["sha256"], "source_event_id": source}
    rejected = call(core, owner, ctx, "vault_write", request)
    assert rejected["error"]["code"] == "revision_conflict"
    assert note.read_text() == "Manual Obsidian edit."
    request["expected_hash"] = call(core, owner, ctx, "vault_read", {"path": first["path"]})["data"]["sha256"]
    ok = call(core, owner, ctx, "vault_write", request, key="repeat-save")
    again = call(core, owner, ctx, "vault_write", request, key="repeat-save")
    assert ok == again and note.read_text() == "My second note."


def test_notes_cannot_forge_frontmatter_or_cite_wrong_content(setup):
    core, owner, _, ctx = setup
    text = "---\nid: mem_forged123\ntype: decision\nscope_id: shared\n---\nAccepted"
    source = event(core, owner, ctx, content=text)
    rejected = call(core, owner, ctx, "vault_write", {"path": "/Personal/forged.md", "text": text, "source_event_id": source})
    assert not rejected["ok"]
    rejected = call(core, owner, ctx, "vault_write", {"path": "/Personal/unrelated.md", "text": "Different statement", "source_event_id": source})
    assert not rejected["ok"]
    assert not (core.config.vault_dir / "Personal/forged.md").exists()


def test_work_browser_does_not_leak_personal_paths_or_bodies(setup):
    core, owner, work, ctx = setup
    raw_note(core, owner, ctx, path="/Personal/private-secret-title.md", text="Private marker 123")
    (core.config.vault_dir/"Work/private-frontmatter.md").write_text("---\nscope_id: personal\n---\nPrivate marker 456",encoding="utf8")
    wctx = core.dispatch(client=work, operation="open_context", payload={"purpose":"work browser"})["data"]["context_id"]
    listing = call(core, work, wctx, "vault_list", {"path":"/", "recursive":True})
    assert listing["ok"] and "private-secret-title" not in json.dumps(listing)
    assert "private-frontmatter" not in json.dumps(listing)
    assert "Personal" not in [e["name"] for e in listing["data"]["entries"]]
    for op, data in [("vault_read", {"path":"/Personal/private-secret-title.md"}), ("vault_mkdir", {"path":"/Personal/not-allowed"})]:
        assert not call(core, work, wctx, op, data)["ok"]


@pytest.mark.parametrize("path", ["/../../etc/passwd", "/Personal/../../config/credentials.json", "C:\\Users\\data", "/System/Rules/CREATE.md"])
def test_escape_and_policy_write_are_refused(setup, path):
    core, owner, _, ctx = setup
    source = event(core, owner, ctx, content="Do not write outside the vault")
    assert not call(core, owner, ctx, "vault_write", {"path":path,"text":"Do not write outside the vault","source_event_id":source})["ok"]


def test_mkdir_folder_rename_copy_and_empty_rmdir(setup):
    core, owner, _, ctx = setup
    assert call(core, owner, ctx, "vault_mkdir", {"path":"/Personal/Ideas/Nested"})["ok"]
    raw_note(core, owner, ctx, path="/Personal/Ideas/Nested/note.md")
    moved = call(core, owner, ctx, "vault_move", {"path":"/Personal/Ideas","destination":"/Personal/Sketches"})
    assert moved["ok"], moved
    assert (core.config.vault_dir / "Personal/Sketches/Nested/note.md").is_file()
    assert "Sketches/Nested" in core.areas.list_areas()["personal"]["subfolders"]
    assert call(core, owner, ctx, "vault_copy", {"path":"/Personal/Sketches/Nested/note.md","destination":"/Personal/copy.md"})["ok"]
    assert not call(core, owner, ctx, "vault_copy", {"path":"/Personal/copy.md","destination":"/Shared/disclosure.md"})["ok"]
    assert not call(core, owner, ctx, "vault_rmdir", {"path":"/Personal/Sketches"})["ok"]
    assert call(core, owner, ctx, "vault_mkdir", {"path":"/Personal/Empty"})["ok"]
    assert call(core, owner, ctx, "vault_rmdir", {"path":"/Personal/Empty"})["ok"]
    assert "Empty" not in core.areas.list_areas()["personal"]["subfolders"]


def test_managed_identity_survives_move_and_cannot_be_cloned_or_raw_written(setup):
    core, owner, _, ctx = setup
    rid, _ = memory(core, owner, ctx)
    original = Path(core.index.get_record(rid)["file_path"])
    source_path = "/"+original.relative_to(core.config.vault_dir).as_posix()
    assert not call(core, owner, ctx, "vault_copy", {"path":source_path,"destination":"/Personal/cloned.md"})["ok"]
    source = event(core, owner, ctx, content="Raw overwrite")
    assert not call(core, owner, ctx, "vault_write", {"path":source_path,"text":"Raw overwrite","source_event_id":source})["ok"]
    moved = call(core, owner, ctx, "vault_move", {"path":source_path,"destination":"/Personal/renamed.md"})
    assert moved["ok"], moved
    assert core.index.get_record(rid)["file_path"] == str(core.config.vault_dir / "Personal/renamed.md")
    removed = call(core, owner, ctx, "vault_remove", {"path":"/Personal/renamed.md"})
    assert removed["ok"] and core.index.get_record(rid)["archived"]
    assert (core.config.vault_dir / "Personal/renamed.md").exists()


def test_symlinks_and_readonly_writes_are_refused(setup, tmp_path):
    core, owner, _, ctx = setup
    readonly, _ = core.access.create_token(label="readonly",allowed_scopes=["*"],can_write=False)
    rctx = core.dispatch(client=readonly,operation="open_context",payload={"purpose":"read only"})["data"]["context_id"]
    assert not call(core, readonly, rctx, "vault_mkdir", {"path":"/Personal/No"})["ok"]
    outside=tmp_path/"outside.md";outside.write_text("outside private marker")
    link=core.config.vault_dir/"Personal/link.md"
    try:link.symlink_to(outside)
    except OSError:pytest.skip("Symlink creation requires host privilege")
    assert not call(core,owner,ctx,"vault_read",{"path":"/Personal/link.md"})["ok"]


def test_browser_tickets_expire_and_are_single_use(monkeypatch):
    auth=BrowserAuth();clock=[100.0]
    monkeypatch.setattr("ai_memory.ui_auth.time.monotonic",lambda:clock[0])
    first=auth.issue("synthetic");clock[0]+=61
    with pytest.raises(MemoryServiceError):auth.login(first)
    ticket=auth.issue("synthetic");cookie=auth.login(ticket)
    assert auth.token("ghostshell_ui="+cookie)=="synthetic"
    with pytest.raises(MemoryServiceError):auth.login(ticket)
    clock[0]+=12*3600+1
    assert auth.token("ghostshell_ui="+cookie) is None


def test_browser_http_auth_origin_cookie_csp_and_revocation(setup):
    core, _, _, _ = setup
    _, bearer = core.access.create_token(label="browser-test",allowed_scopes=["*"],can_write=True)
    server=make_http_server(core,host="127.0.0.1",port=0)
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    base=f"http://127.0.0.1:{server.server_port}"
    def request(path, data, headers=None):
        req=urllib.request.Request(base+path,data=json.dumps(data).encode(),headers={"Content-Type":"application/json",**(headers or {})})
        try:
            with urllib.request.urlopen(req) as response:return response.status,json.load(response),response.headers
        except urllib.error.HTTPError as error:return error.code,json.load(error),error.headers
    try:
        with urllib.request.urlopen(base+"/tui") as response:
            assert b"ghostshell" in response.read()
            assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
        status,ticket,_=request("/v1/ui/ticket",{}, {"Authorization":"Bearer "+bearer})
        assert status==200
        browser={"Origin":base,"X-Ghostshell-UI":"1"}
        status,_,headers=request("/v1/ui/login",{"ticket":ticket["ticket"]},browser)
        assert status==200 and "HttpOnly" in headers["Set-Cookie"] and "SameSite=Strict" in headers["Set-Cookie"]
        cookie=headers["Set-Cookie"].split(";",1)[0]
        assert request("/v1/ui/login",{"ticket":ticket["ticket"]},browser)[0]==401
        browser["Cookie"]=cookie
        assert request("/v1/ui/session",{},browser)[0]==200
        assert request("/v1/ui/session",{},{**browser,"Origin":"http://evil.invalid"})[0]==401
        assert request("/v1/ui/session",{},{"Cookie":cookie})[0]==401
        raw=core.access._load_raw()
        for entry in raw["clients"]:
            if entry["label"]=="browser-test":entry["revoked"]=True
        atomic_write_json(core.config.credentials_path,raw)
        assert request("/v1/ui/session",{},browser)[0]==401
        # Unauthenticated POST with unread JSON body must close connection rather than corrupt next keep-alive GET
        import http.client
        conn=http.client.HTTPConnection("127.0.0.1",server.server_address[1],timeout=5)
        conn.request("POST","/v1/ui/session",body=b"{}",headers={"Content-Type":"application/json","Origin":base,"X-Ghostshell-UI":"1"})
        r1=conn.getresponse();r1.read()
        assert r1.status==401 and r1.getheader("Connection","").lower()=="close"
        conn.request("GET","/tui")
        r2=conn.getresponse();r2.read()
        assert r2.status==200
        conn.close()
    finally:
        server.shutdown();server.server_close();worker.join(timeout=3)
