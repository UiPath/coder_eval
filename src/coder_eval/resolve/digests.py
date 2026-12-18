"""Content digests over what a plan offers: the template sources.

`digest_tree` itself lives in `kernel/digests.py`, because `env` digests a tree too and
cannot import this layer. `template_digest` calls it — a use, not a re-export."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path

from coder_eval.kernel.digests import digest_tree
from coder_eval.schema.inputs.templates import RepoSource, StarterFilesSource, TemplateDirSource, TemplateSource


def template_digest(sources: Sequence[TemplateSource] | None) -> str | None:
    """sha256 over the ordered template sources, or ``None`` when there are none.

    A directory contributes its path and a digest of its contents; inline files contribute each
    path and content; a repository contributes its url and commit. Order matters, because the
    sources are applied in order.
    """
    if not sources:
        return None
    digest = hashlib.sha256()
    for source in sources:
        digest.update(source.type.encode("utf-8"))
        digest.update(b"\0")
        match source:
            case TemplateDirSource():
                digest.update(source.path.encode("utf-8"))
                digest.update(b"\0")
                digest.update(digest_tree(Path(source.path)).encode("utf-8"))
            case StarterFilesSource():
                for f in source.files:
                    digest.update(f.path.encode("utf-8"))
                    digest.update(b"\0")
                    digest.update(f.content.encode("utf-8"))
                    digest.update(b"\0")
            case RepoSource():
                digest.update(source.url.encode("utf-8"))
                digest.update(b"\0")
                digest.update((source.commit or "").encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()
