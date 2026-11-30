"""A scoped vault filesystem, never an operating-system shell.

Managed record bodies use their existing application operations. Ordinary Markdown
notes use journaled file mutations; their captured source events remain searchable
through session summaries and the vault tools. They are not silently promoted into
accepted decisions or preferences.
"""
from pathlib import Path, PurePosixPath
import json
import re

from .access import require_scope
from .errors import MemoryServiceError
from .frontmatter import content_hash, parse_markdown, render_markdown
from .ids import utc_now_iso, new_id
from .index import scope_permitted
from .journal import FileMutationOp


def fail(message, code="validation_failed"):
    raise MemoryServiceError(code, message)


class VaultTerminal:
    def __init__(self, core, client, ctx):
        self.core, self.client, self.ctx = core, client, ctx
        self.root = core.config.vault_dir.resolve()
        self.areas = core.areas.list_areas()
        self.folders = {v["folder"]: k for k, v in self.areas.items()}
        self.records = {Path(r["file_path"]).resolve(): r for r in core.index.list_records(include_archived=True)}

    def path(self, value):
        if not isinstance(value, str) or len(value) > 2048 or "\\" in value or "\x00" in value:
            fail("Use a vault path with forward slashes")
        parts = []
        for part in PurePosixPath("/" + value.lstrip("/")).parts[1:]:
            if part == "..":
                if not parts:
                    fail("Path escapes the vault")
                parts.pop()
            elif part != ".":
                if not re.fullmatch(r"[\w .()-]{1,180}", part) or part in {".", ".."}:
                    fail("Unsupported vault filename")
                parts.append(part)
        candidate = self.root.joinpath(*parts)
        for parent in [candidate, *candidate.parents]:
            if parent == self.root:
                break
            if parent.is_symlink():
                fail("Symbolic links are unavailable", "not_found_or_unavailable")
        if not candidate.resolve().is_relative_to(self.root):
            fail("Path escapes the vault")
        return candidate

    def relative(self, path):
        relative = path.relative_to(self.root)
        return "/" if relative == Path(".") else "/" + relative.as_posix()

    def scope(self, path):
        parts = path.relative_to(self.root).parts
        if not parts:
            return None
        if parts[0] in self.folders:
            area = self.folders[parts[0]]
            # Unmanaged directories have area-level ownership. Narrow tokens never
            # obtain a broader file browser by inheriting an area name.
            require_scope(area, self.ctx["allowed_scopes"], hide_existence=True)
            record = self.records.get(path.resolve())
            scope = record["scope_id"] if record else area
            if not record and path.is_file() and path.suffix == ".md":
                if path.stat().st_size > self.core.config.max_body_chars * 4:
                    fail("File too large for the scoped text browser")
                try:
                    meta, _ = parse_markdown(path.read_text(encoding="utf8"))
                except (MemoryServiceError, UnicodeDecodeError):
                    fail("Path not found or unavailable", "not_found_or_unavailable")
                raw_scope = meta.get("scope_id")
                if raw_scope is not None:
                    if not isinstance(raw_scope, str) or not raw_scope.strip():
                        fail("Path not found or unavailable", "not_found_or_unavailable")
                    scope = raw_scope.strip()
            require_scope(scope, self.ctx["allowed_scopes"], hide_existence=True)
            return scope
        if path.name == "PROFILE.md" and len(parts) == 1 and path.is_file():
            try:
                meta, _ = parse_markdown(path.read_text(encoding="utf8"))
                raw_scope = meta.get("scope_id")
                scope = raw_scope.strip() if isinstance(raw_scope, str) and raw_scope.strip() else "personal"
            except (MemoryServiceError, UnicodeDecodeError):
                scope = "personal"
            require_scope(scope, self.ctx["allowed_scopes"], hide_existence=True)
            return scope
        if "*" not in self.ctx["allowed_scopes"]:
            fail("Path not found or unavailable", "not_found_or_unavailable")
        return "shared"

    def writable(self, path):
        parts = path.relative_to(self.root).parts
        if not parts or parts[0] == "System" or path.name in {"INDEX.md", "TASKS.md", "TODAY.md", "SUMMARY.md", "START-HERE.md"}:
            fail("Generated and policy files are read-only")
        if len(parts) == 1 and path.name != "PROFILE.md":
            fail("Create files inside a registered area")
        if len(parts) > 1 and parts[0] not in self.folders:
            fail("Register an area before writing files inside it")
        if path.suffix != ".md":
            fail("Use lowercase .md for text edits and copies")
        return self.scope(path)

    def listing(self, value="/", recursive=False, archived=False):
        path = self.path(value)
        self.scope(path)
        if not path.is_dir():
            fail("Directory not found", "not_found_or_unavailable")
        entries, truncated = [], False
        def walk(directory):
            nonlocal truncated
            for child in sorted(directory.iterdir(), key=lambda p: (not p.is_dir(), p.name.casefold())):
                if len(entries) >= 1500:
                    truncated = True
                    return
                if child.is_symlink() or (child.name.startswith(".") and not archived):
                    continue
                try:
                    scope = self.scope(child)
                except MemoryServiceError:
                    continue
                record = self.records.get(child.resolve())
                if record and record.get("archived") and not archived:
                    continue
                entries.append({"path": self.relative(child), "name": child.name,
                                "directory": child.is_dir(), "scope_id": scope,
                                "kind": "directory" if child.is_dir() else record["kind"] if record else "note",
                                "record_id": record["id"] if record else None,
                                "archived": bool(record and record.get("archived")),
                                "bytes": child.stat().st_size if child.is_file() else 0})
                if recursive and child.is_dir():
                    walk(child)
        walk(path)
        return {"path": self.relative(path), "entries": entries, "truncated": truncated}

    def read(self, value):
        path = self.path(value)
        scope = self.scope(path)
        if not path.is_file():
            fail("File not found", "not_found_or_unavailable")
        if path.stat().st_size > self.core.config.max_body_chars * 4:
            fail("File too large for the text reader")
        try:
            raw = path.read_text(encoding="utf8")
        except UnicodeDecodeError:
            fail("Binary document: use document extraction rather than cat")
        record = self.records.get(path.resolve())
        meta, body = parse_markdown(raw)
        editable = True
        try:
            self.writable(path)
        except MemoryServiceError:
            editable = False
        if record:
            page = self.core.read_page(client=self.client, ctx=self.ctx, payload={"record_id": record["id"], "max_chars": self.core.config.max_body_chars}, warnings=[])
            meta, body = page["metadata"], page["body"]
            editable = editable and record["kind"] in {"memory", "task"} and not record.get("archived")
        elif meta and path.name != "PROFILE.md":
            editable = False
        return {"path": self.relative(path), "scope_id": scope, "text": body,
                "sha256": content_hash(raw), "metadata": meta if record else {},
                "record_id": record["id"] if record else None, "editable": editable,
                "kind": record["kind"] if record else "profile" if path.name == "PROFILE.md" else "note"}

    def commit(self, operation, ops, result, idem):
        entry = self.core.journal.execute(operation=operation, ops=ops,
            metadata=result, client_id=idem.get("client_id"), idempotency_key=idem.get("idempotency_key"), request_hash=idem.get("request_hash"))
        self.core.journal.mark_projecting(entry["mutation_id"])
        self.core.index.reconcile_vault(self.root)
        self.core.refresh_derived_views()
        self.core.journal.mark_completed(entry["mutation_id"])
        return dict(result, mutation_id=entry["mutation_id"])

    def write(self, payload, idem):
        path = self.path(payload.get("path", ""))
        scope = self.writable(path)
        text = payload.get("text")
        if not isinstance(text, str) or len(text) > self.core.config.max_body_chars:
            fail("Invalid or oversized text")
        if self.records.get(path.resolve()):
            fail("Use update_memory/update_task for managed record bodies")
        if not path.parent.is_dir():
            fail("Parent directory does not exist; use mkdir first")
        expected = payload.get("expected_hash")
        if path.exists() and expected != content_hash(path.read_text(encoding="utf8")):
            fail("File changed since it was opened; your draft was preserved", "revision_conflict")
        if not path.exists() and expected is not None:
            fail("File was removed since it was opened", "revision_conflict")
        source = payload.get("source_event_id")
        self.core._validate_sources([{"record_id": source, "quote": text}], caller_scopes=self.ctx["allowed_scopes"], target_scope=scope, origin="explicit_user_statement")
        event = self.core.index.get_event(source)
        if not event or event.get("speaker") != "user":
            fail("Text edits require a captured user source event")
        supplied_meta, _ = parse_markdown(text)
        if supplied_meta:
            fail("Edit the Markdown body only; frontmatter is managed separately")
        rendered = text
        if path.name == "PROFILE.md":
            meta, _ = parse_markdown(path.read_text(encoding="utf8"))
            meta["revision"] = int(meta.get("revision", 0)) + 1
            rendered = render_markdown(meta, text)
        return self.commit("vault_write", [FileMutationOp(path=path, action="write", after_content=rendered, expected_before_hash=expected)],
                           {"path": self.relative(path), "scope_id": scope, "sha256": content_hash(rendered)}, idem)

    def mkdir(self, payload):
        path = self.path(payload.get("path", ""))
        parts = path.relative_to(self.root).parts
        if not parts or parts[0] in {"System"}:
            fail("Invalid directory")
        if path.exists() and not path.is_dir():
            fail("A file already exists at this path", "source_conflict")
        if parts[0] in self.folders:
            slug = self.folders[parts[0]]
            self.scope(path)
            subfolders = ["/".join(parts[1:])] if len(parts) > 1 else []
        elif len(parts) == 1:
            slug = re.sub(r"[^a-z0-9_-]+", "-", parts[0].lower()).strip("-")
            subfolders = []
        else:
            fail("Create the top-level area first")
        result = self.core.register_area(client=self.client, ctx=self.ctx,
            payload={"slug": slug, "folder": parts[0], "subfolders": subfolders,
                     "has_tasks_dashboard": self.areas.get(slug, {}).get("has_tasks_dashboard", True)}, warnings=[])
        return {"path": self.relative(path), "scope_id": slug}

    def move(self, payload, idem, copy=False):
        src, dst = self.path(payload.get("path", "")), self.path(payload.get("destination", ""))
        source_scope = self.scope(src)
        target_scope = self.scope(dst)
        if not src.exists() or dst.exists():
            fail("Source missing or destination already exists", "source_conflict")
        src_parts, dst_parts = src.relative_to(self.root).parts, dst.relative_to(self.root).parts
        if len(src_parts) < 2 or len(dst_parts) < 2 or src_parts[0] != dst_parts[0] or dst.is_relative_to(src):
            fail("Move/copy stays inside the same area; area roots are protected")
        if copy and src.is_dir():
            fail("cp currently copies individual Markdown files")
        if src.is_dir() and len(src_parts) == 2 and src.name in {"Memories", "Sessions", "Tasks", "Projects", "Documents"}:
            fail("System record folders are protected; move files or custom folders instead")
        files = sorted(src.rglob("*")) if src.is_dir() else [src]
        ops, projections = [], []
        for old in files:
            if old.is_symlink():
                fail("Symbolic links are unavailable")
            if old.is_dir():
                continue
            self.writable(old)
            self.scope(old)
            new = dst / old.relative_to(src) if src.is_dir() else dst
            self.writable(new)
            raw = old.read_text(encoding="utf8")
            # Copying a managed record's identity would corrupt the index.
            if copy:
                if self.records.get(old.resolve()):
                    fail("cp of managed records is disabled; create a sourced new record instead")
                meta, _ = parse_markdown(raw)
                if meta:
                    fail("cp supports ordinary Markdown notes")
            ops.append(FileMutationOp(path=new, action="write", after_content=raw))
            if not copy:
                ops.append(FileMutationOp(path=old, action="delete", expected_before_hash=content_hash(raw)))
        if len(ops) > 400:
            fail("Move too large; split it into smaller batches")
        if src.is_dir():
            # Rename registered subfolder paths as part of the same file transaction.
            config_path = self.core.config.areas_path
            raw_config = config_path.read_text(encoding="utf8")
            config = json.loads(raw_config)
            entry = config["areas"][self.folders[src_parts[0]]]
            before, after = "/".join(src_parts[1:]), "/".join(dst_parts[1:])
            entry["subfolders"] = [after + p[len(before):] if p == before or p.startswith(before + "/") else p for p in entry.get("subfolders", [])]
            ops.append(FileMutationOp(path=config_path, action="write", after_content=json.dumps(config, indent=2)+"\n", expected_before_hash=content_hash(raw_config)))
            dst.mkdir(parents=True, exist_ok=True)
        result = self.commit("vault_copy" if copy else "vault_move", ops,
                             {"path": self.relative(dst), "scope_id": source_scope}, idem)
        if src.is_dir() and not copy:
            for directory in sorted([p for p in src.rglob("*") if p.is_dir()], key=lambda p: len(p.parts), reverse=True):
                try:
                    directory.rmdir()
                except OSError:
                    pass
            try:
                src.rmdir()
            except OSError:
                pass
        return result

    def remove(self, payload, idem):
        path = self.path(payload.get("path", ""))
        scope = self.writable(path)
        if not path.is_file():
            fail("rm requires a file; use rmdir for empty folders")
        record = self.records.get(path.resolve())
        if record:
            if record["kind"] not in {"memory", "task"}:
                fail("This generated record is read-only in the terminal")
            result = self.core.archive_record(client=self.client, ctx=self.ctx,
                payload={"record_id": record["id"], "expected_revision": record["revision"], "reason": "Archived by vault terminal"}, warnings=[], idempotency_meta=idem)
            return dict(result, path=self.relative(path), scope_id=scope, archived=True)
        destination = "/" + path.relative_to(self.root).parts[0] + "/Trash/" + path.stem + "--" + new_id("trash") + ".md"
        return self.move({"path": self.relative(path), "destination": destination}, idem)

    def rmdir(self, payload):
        path = self.path(payload.get("path", ""))
        scope = self.scope(path)
        parts = path.relative_to(self.root).parts
        if len(parts) < 2 or parts[0] == "System":
            fail("Area roots and policy folders are protected")
        if not path.is_dir():
            fail("Directory not found", "not_found_or_unavailable")
        if any(path.iterdir()):
            fail("Directory is not empty; no files were removed")
        # Remove the OS directory first so a failed rmdir never leaves config/areas.json out of sync.
        path.rmdir()
        raw = self.core.config.areas_path.read_text(encoding="utf8")
        config = json.loads(raw)
        entry = config["areas"][self.folders[parts[0]]]
        relative = "/".join(parts[1:])
        entry["subfolders"] = [p for p in entry.get("subfolders", []) if p != relative]
        from .storage import atomic_write_json
        atomic_write_json(self.core.config.areas_path, config)
        return {"path": self.relative(path), "scope_id": scope}


def execute(core, client, ctx, payload, warnings, action, idempotency_meta=None):
    core.index.reconcile_vault(core.config.vault_dir)
    fs = VaultTerminal(core, client, ctx)
    if action == "list":
        return fs.listing(payload.get("path", "/"), bool(payload.get("recursive")), bool(payload.get("archived")))
    if action == "read":
        return fs.read(payload.get("path", ""))
    if action == "write":
        return fs.write(payload, idempotency_meta or {})
    if action == "mkdir":
        return fs.mkdir(payload)
    if action in {"move", "copy"}:
        return fs.move(payload, idempotency_meta or {}, copy=action == "copy")
    if action == "remove":
        return fs.remove(payload, idempotency_meta or {})
    if action == "rmdir":
        return fs.rmdir(payload)
    fail("Unknown vault action")


def handler(action):
    def call(core, **kwargs):
        try:
            return execute(core, action=action, **kwargs)
        except MemoryServiceError:
            raise
        except (FileNotFoundError, NotADirectoryError):
            fail("Path not found or unavailable", "not_found_or_unavailable")
        except OSError:
            raise MemoryServiceError("temporarily_unavailable", "Vault filesystem operation could not finish; no draft was discarded", retryable=True)
    return call
