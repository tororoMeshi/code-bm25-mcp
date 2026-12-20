"""Deterministic search inputs and filesystem transitions."""

import os


def write(root, path, content):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))


def synthetic(root):
    root.mkdir()
    sources = {
        ".gitignore": "ignored.txt\n",
        "src/auth/session.rs": "認証トークンを更新する\nrefreshToken refresh_token\nsession validation\n",
        "src/auth/retention.rs": "保存期間を設定する\nretention policy\n",
        "src/auth/expired.rs": "session expired token\n",
        "src/search/index.rs": "検索索引を作成する\nsearchIndex search_index\nrefresh index\n",
        "src-extra/auth.rs": "認証の画面例\nrefreshToken example\n",
        "notes/glossary.md": "有効期限 用語下書き\nsearch index refresh token glossary\n",
        "notes/token/token.txt": "glossary preview\n",
        "src/punctuation.rs": "fn lookup() { response(); }\n",
        "boundary/segments.txt": "padding\n" * 19 + "boundaryleft\nboundaryright\n",
        "ties/a.txt": "evenmatch\n",
        "ties/b.txt": "evenmatch\n",
        "ties/c.txt": "evenmatch\n",
        "large/long.txt": "longpad " * 16384 + "tailneedle\n",
        "docs/日本語.md": "unicodepathneedle\n",
        "ignored.txt": "ignoredneedle\n",
        "binary.dat": b"binaryneedle\0\n",
        "invalid.txt": b"invalidneedle\xff\n",
        "empty.txt": "",
        "changes/modified.rs": "oldrevision\n",
        "changes/deleted.rs": "deletionneedle\n",
        "changes/oldpath.rs": "renameneedle\n",
    }
    for path, content in sources.items():
        write(root, path, content)
    # Each chunk has a common term. Vary frequency and length and place rare terms far apart.
    chunks = []
    for chunk in range(72):
        terms = ["commonterm"] * (1 + chunk % 5)
        if chunk in (1, 67):
            terms.append("rareterm")
        if chunk == 67:
            terms.append("uniqueterm")
        padding = "densitypad " * (20 + chunk % 7)
        chunks.append(" ".join(terms) + "\n" + (padding + "\n") * 19)
    write(root, "density/collection.txt", "".join(chunks))


# The last number of each tuple is the requested K. None exercises the MCP default.
SYNTHETIC_CASES = {
    "japanese": ("認証", None, 8),
    "english": ("session validation", None, 8),
    "mixed": ("認証 refreshToken", None, 8),
    "camel_case": ("refreshToken", None, 8),
    "snake_case": ("refresh_token", None, 8),
    "duplicate_terms": ("refresh refresh token", None, 8),
    "known_unknown": ("refresh qzxvvunknown", None, 8),
    "unknown": ("qzxvvunknown", None, 8),
    "whitespace": (" \t\n", None, 8),
    "file_scope": ("refresh token", "src/auth/session.rs", 8),
    "directory_scope": ("refresh token", "src", 8),
    "missing_scope": ("refresh token", "src/aut", 8),
    "chunk_boundary": ("boundaryleft boundaryright", None, 8),
    "tie_k1": ("evenmatch", None, 1),
    "tie_k2": ("evenmatch", None, 2),
    "tie_k50": ("evenmatch", None, 50),
    "dense_default": ("commonterm", None, None),
    "dense_k1": ("commonterm", None, 1),
    "dense_k50": ("commonterm", None, 50),
    "dense_file_scope": ("commonterm", "density/collection.txt", 50),
    "sparse": ("rareterm", None, 50),
    "single_candidate": ("uniqueterm", None, 50),
    "long_line": ("tailneedle", None, 50),
    "excluded_files": ("ignoredneedle binaryneedle invalidneedle", None, 50),
}


LIFECYCLE_QUERIES = {
    "added": ("additionneedle", None),
    "old_content": ("oldrevision", None),
    "new_content": ("newrevision", None),
    "deleted": ("deletionneedle", None),
    "renamed_content": ("renameneedle", None),
    "old_path": ("oldpath", None),
    "new_path": ("newpath", None),
    "old_scope": ("renameneedle", "changes/oldpath.rs"),
    "new_scope": ("renameneedle", "changes/newpath.rs"),
}

LIFECYCLE_STAGES = ("initial", "add", "modify", "delete", "rename", "restart")


def transition(root, stage, git):
    if stage == "add":
        write(root, "changes/added.rs", "additionneedle\n")  # Untracked and not ignored.
    elif stage == "modify":
        path = root / "changes/modified.rs"
        before = path.stat()
        write(root, "changes/modified.rs", "newrevision\n")
        # An unchanged size and mtime must not conceal a content change.
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif stage == "delete":
        (root / "changes/deleted.rs").unlink()  # Still tracked in Git's staging area.
    elif stage == "rename":
        git("mv", "changes/oldpath.rs", "changes/newpath.rs", cwd=root)


def expected_lifecycle(stage):
    step = LIFECYCLE_STAGES.index(stage)
    moved = "changes/newpath.rs" if step >= 4 else "changes/oldpath.rs"
    return {
        "added": "changes/added.rs" if step >= 1 else None,
        "old_content": "changes/modified.rs" if step < 2 else None,
        "new_content": "changes/modified.rs" if step >= 2 else None,
        "deleted": "changes/deleted.rs" if step < 3 else None,
        "renamed_content": moved,
        "old_path": moved if step < 4 else None,
        "new_path": moved if step >= 4 else None,
        "old_scope": moved if step < 4 else None,
        "new_scope": moved if step >= 4 else None,
    }
