"""What a migration is, and how a directory of them is read."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

#: ``001_create_users.sql`` or ``20240115_1200_add_index.sql``.
_FILENAME = re.compile(r"^(?P<version>[0-9][0-9_]*)[_-](?P<name>[A-Za-z0-9_.-]+)\.sql$")

#: Marks the two halves of a reversible migration file.
_UP_MARKER = re.compile(r"^\s*--\s*\+?\s*(?:up|migrate\s+up)\s*$", re.IGNORECASE | re.MULTILINE)
_DOWN_MARKER = re.compile(
    r"^\s*--\s*\+?\s*(?:down|migrate\s+down)\s*$", re.IGNORECASE | re.MULTILINE
)

#: Statements that cannot run inside a transaction on most engines.
_NON_TRANSACTIONAL = re.compile(
    r"\b(?:create|drop)\s+(?:unique\s+)?index\s+concurrently\b|\bvacuum\b|\balter\s+type\b.*\badd\s+value\b",
    re.IGNORECASE,
)

#: Statements that destroy data. Used to warn, never to block.
_DESTRUCTIVE = re.compile(
    r"\bdrop\s+(?:table|column|database|schema)\b|\btruncate\b|\bdelete\s+from\b",
    re.IGNORECASE,
)


class MigrationError(RuntimeError):
    """A problem with the migrations themselves, not with running them."""


def split_statements(sql: str) -> list[str]:
    """Split SQL into statements on semicolons outside strings and comments.

    Splitting on a bare ``;`` breaks any migration containing a semicolon in a
    string literal, a comment, or a function body — which is most of the
    interesting ones.
    """
    statements: list[str] = []
    current: list[str] = []
    index = 0
    length = len(sql)
    dollar_tag: str | None = None

    while index < length:
        character = sql[index]

        if dollar_tag is not None:
            current.append(character)
            if sql.startswith(dollar_tag, index):
                current.extend(sql[index + 1 : index + len(dollar_tag)])
                index += len(dollar_tag)
                dollar_tag = None
                continue
            index += 1
            continue

        if character == "$":
            match = re.match(r"\$[A-Za-z_0-9]*\$", sql[index:])
            if match:
                dollar_tag = match.group()
                current.append(dollar_tag)
                index += len(dollar_tag)
                continue

        if character == "-" and sql.startswith("--", index):
            end = sql.find("\n", index)
            end = length if end == -1 else end
            current.append(sql[index:end])
            index = end
            continue

        if character == "/" and sql.startswith("/*", index):
            end = sql.find("*/", index)
            end = length if end == -1 else end + 2
            current.append(sql[index:end])
            index = end
            continue

        if character in ("'", '"'):
            quote = character
            current.append(character)
            index += 1
            while index < length:
                current.append(sql[index])
                if sql[index] == quote:
                    # A doubled quote is an escaped quote, not the end.
                    if index + 1 < length and sql[index + 1] == quote:
                        current.append(sql[index + 1])
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue

        if character == ";":
            statements.append("".join(current))
            current = []
            index += 1
            continue

        current.append(character)
        index += 1

    statements.append("".join(current))
    return [s.strip() for s in statements if s.strip() and not _is_only_comment(s)]


def _is_only_comment(sql: str) -> bool:
    stripped = re.sub(r"--[^\n]*", "", sql)
    stripped = re.sub(r"/\*.*?\*/", "", stripped, flags=re.DOTALL)
    return not stripped.strip()


@dataclass(frozen=True)
class Migration:
    """One versioned change, with the SQL to apply and to undo it."""

    version: str
    name: str
    up: str
    down: str = ""
    path: Path | None = None

    def __post_init__(self) -> None:
        if not self.version:
            raise MigrationError("a migration must have a version")
        if not self.up.strip():
            raise MigrationError(f"{self.version}: the up section is empty")

    @property
    def identifier(self) -> str:
        return f"{self.version}_{self.name}"

    @property
    def reversible(self) -> bool:
        return bool(self.down.strip())

    @property
    def checksum(self) -> str:
        """A hash of the up SQL, insensitive to whitespace and case.

        Comparing exact bytes would flag a reformatted file as tampered with,
        and comparing nothing at all lets an applied migration be edited
        silently — which is how two environments end up with different schemas
        under the same version number.
        """
        normalised = " ".join(self.up.split()).lower()
        return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:16]

    @property
    def transactional(self) -> bool:
        """Whether the up SQL can run inside a transaction."""
        return not _NON_TRANSACTIONAL.search(self.up)

    @property
    def destructive(self) -> bool:
        return bool(_DESTRUCTIVE.search(self.up))

    def up_statements(self) -> list[str]:
        return split_statements(self.up)

    def down_statements(self) -> list[str]:
        return split_statements(self.down)

    def describe(self) -> str:
        marks = []
        if not self.reversible:
            marks.append("irreversible")
        if not self.transactional:
            marks.append("non-transactional")
        if self.destructive:
            marks.append("destructive")
        suffix = f"  [{', '.join(marks)}]" if marks else ""
        return f"{self.identifier}{suffix}"


def parse_migration(content: str, *, version: str, name: str, path: Path | None = None) -> Migration:
    """Split a file into its up and down sections.

    A file with no markers is all up and irreversible, which is the common
    case for a one-way data fix.
    """
    up_marker = _UP_MARKER.search(content)
    down_marker = _DOWN_MARKER.search(content)

    if down_marker is None:
        body = content[up_marker.end() :] if up_marker else content
        return Migration(version=version, name=name, up=body.strip(), path=path)

    start = up_marker.end() if up_marker else 0
    if up_marker is not None and up_marker.start() > down_marker.start():
        raise MigrationError(f"{version}_{name}: the down section precedes the up section")

    up = content[start : down_marker.start()]
    down = content[down_marker.end() :]
    return Migration(version=version, name=name, up=up.strip(), down=down.strip(), path=path)


def load_migrations(directory: str | Path) -> list[Migration]:
    """Read and sort every migration in ``directory``.

    Versions sort as strings of digits, so ``2`` must be written ``002`` to sit
    before ``010``. A duplicate version is refused rather than resolved, since
    guessing which one was meant is how a deployment applies the wrong change.
    """
    folder = Path(directory)
    if not folder.is_dir():
        raise MigrationError(f"not a directory: {folder}")

    migrations: list[Migration] = []
    seen: dict[str, str] = {}

    for path in sorted(folder.glob("*.sql")):
        match = _FILENAME.match(path.name)
        if not match:
            raise MigrationError(
                f"{path.name}: expected a name like '001_create_users.sql'"
            )
        version = match.group("version")
        if version in seen:
            raise MigrationError(
                f"duplicate version {version}: {seen[version]} and {path.name}"
            )
        seen[version] = path.name
        migrations.append(
            parse_migration(
                path.read_text(encoding="utf-8"),
                version=version,
                name=match.group("name"),
                path=path,
            )
        )

    return sorted(migrations, key=lambda m: m.version)


def next_version(migrations: Sequence[Migration], *, width: int = 3) -> str:
    """The version a new migration should take."""
    if not migrations:
        return "1".zfill(width)
    highest = max(int(m.version.replace("_", "")) for m in migrations)
    return str(highest + 1).zfill(width)
