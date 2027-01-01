"""Streaming MBOX conversion through the existing EML pipeline."""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from email.parser import BytesParser
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from dead_letter.core._paths import resolve_path
from dead_letter.core._pipeline import (
    _build_rendered_markdown,
    _collision_safe_bundle_dir,
    _convert_error_metadata,
    _open_collision_safe_output,
    _write_attachment_parts,
)
from dead_letter.core._unicode_hidden import clean_header_value
from dead_letter.core.charset_labels import MAIL_POLICY
from dead_letter.core.mbox import (
    MboxFormatError, MboxLimits, MboxRecord, UnescapeMode, _open_bound_source,
    _raise_if_cancelled, iter_mbox,
)
from dead_letter.core.mime import (
    _clean_header_text, _normalize_header_value, _stdlib_fast_path_allowed, read_with_mailparser,
)
from dead_letter.core.render import serialize_markdown
from dead_letter.core.types import ConvertOptions

if TYPE_CHECKING:
    from dead_letter.core.apple_mail import PinnedBundle, StoreOutput
    from dead_letter.core.mbox_isolation import WorkerBudgets, _BatchItem, _WorkerRunResult


def __getattr__(name: str) -> Any:
    """Load the parent-side isolation module only when needed, never in a worker."""
    if name not in {"MboxBudgetError", "WorkerBudgets"}:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from dead_letter.core import mbox_isolation

    return getattr(mbox_isolation, name)


_TAKEOUT_HEADER_FIELDS = (
    ("x-gmail-labels", "gmail_labels"),
    ("message-id", "message_id"),
    ("x-gm-thrid", "gmail_thread_id"),
)
_TAKEOUT_HEADER_NAMES = frozenset(header for header, _field in _TAKEOUT_HEADER_FIELDS)


# Every place a Takeout header name could start a header line for the parser:
# any letter case, whitespace before the colon, anywhere in the block (also
# after a bare CR, or inside another value). Over-counting only costs a parse.
_TAKEOUT_HEADER_NAME_RE = re.compile(
    rb"(x-gmail-labels|message-id|x-gm-thrid)\s*:", re.IGNORECASE
)
_HEADER_LINE_BREAK_RE = re.compile(rb"\r\n|\r|\n")
_HEADER_READ_CHUNK_BYTES = 8192


def _header_block(path: Path) -> bytes:
    """Bytes of ``path`` up to its first empty physical line (CR, LF, or CRLF);
    the parser's header section always ends at or before that line."""
    parts: list[bytes] = []
    carry = b""
    line_has_content = False
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_HEADER_READ_CHUNK_BYTES)
            if not chunk:
                if carry and line_has_content:
                    parts.append(carry)
                break
            buf = carry + chunk
            carry = b""
            if buf.endswith(b"\r"):
                carry = b"\r"
                buf = buf[:-1]
            pos = 0
            for match in _HEADER_LINE_BREAK_RE.finditer(buf):
                if match.start() == pos and not line_has_content:
                    parts.append(buf[:pos])
                    return b"".join(parts)
                pos = match.end()
                line_has_content = False
            if pos < len(buf):
                line_has_content = True
            parts.append(buf)
    return b"".join(parts)


def _takeout_header_counts(block: bytes) -> Counter[bytes]:
    """Upper bound on how often the parser can see each Takeout header in ``block``."""
    return Counter(match.group(1).lower() for match in _TAKEOUT_HEADER_NAME_RE.finditer(block))


def _takeout_header_values(
    path: Path, headers: dict[str, str], *, strip_hidden_text: bool
) -> dict[str, str]:
    """Decoded value of the first occurrence of each Takeout header in ``path``.

    Takeout writes Gmail's own headers before the message's, so a sender's
    later copy must not be joined into Gmail's value. ``headers`` are the
    message's parsed headers, where a repeated header's copies are joined.
    When the header block holds at most one possible copy of each Takeout
    header present, those values are already first values and are used as
    they are; otherwise only the header block is parsed again.
    """
    present = {
        key.lower(): value
        for key, value in headers.items()
        if key.lower() in _TAKEOUT_HEADER_NAMES
    }
    if not present:
        return {}
    block = _header_block(path)
    counts = _takeout_header_counts(block)
    if any(counts[name.encode("ascii")] != 1 for name in present):
        return _first_header_values(block, strip_hidden_text=strip_hidden_text)
    return {
        field: clean_header_value(header, present[header]) if strip_hidden_text else present[header]
        for header, field in _TAKEOUT_HEADER_FIELDS
        if header in present
    }


def _clean_first_values(block: bytes) -> dict[str, str] | None:
    """First value of each Takeout header in a header block without defects, as mail-parser decodes it.

    ``None`` when the block must be read by mail-parser itself.
    """
    message = BytesParser(policy=MAIL_POLICY).parsebytes(block, headersonly=True)
    if message.defects:
        return None
    values: dict[str, str] = {}
    for name, value in message.raw_items():
        if type(value) is not str:
            return None  # A value shortened to the limits.
        header = name.lower()
        if header not in _TAKEOUT_HEADER_NAMES or header in values:
            continue
        text = _clean_header_text(header, value)
        if text is None:
            return None
        values[header] = text
    return values


def _first_header_values(block: bytes, *, strip_hidden_text: bool) -> dict[str, str]:
    """Parse ``block`` with the same mail-parser decoding as the message itself
    and return the first occurrence of each Takeout header in it.

    With ``strip_hidden_text``, invisible characters are removed as from every
    other header value; ``message-id`` gets the identifier rules of the
    message's own Message-ID header, so both clean to the same key.
    """
    first = _clean_first_values(block) if _stdlib_fast_path_allowed() else None
    if first is not None:
        return {
            field: clean_header_value(header, first[header]) if strip_hidden_text else first[header]
            for header, field in _TAKEOUT_HEADER_FIELDS
            if header in first
        }
    parsed = read_with_mailparser(block, BytesParser(policy=MAIL_POLICY).parsebytes(block))
    headers = {key.lower(): value for key, value in (parsed.headers or {}).items()}
    values: dict[str, str] = {}
    for header, field in _TAKEOUT_HEADER_FIELDS:
        if header in headers:
            value = headers[header]
            # mail-parser lists every occurrence of a repeated header in order.
            if isinstance(value, list) and value:
                value = value[0]
            value = _normalize_header_value(value)
            values[field] = clean_header_value(header, value) if strip_hidden_text else value
    return values


@dataclass(slots=True)
class MboxConversion:
    """Detached result: never retains MIME payloads or temporary paths."""

    source: str
    output: Path | None
    success: bool
    mbox: dict[str, Any] | None = None
    diagnostics: dict[str, Any] | None = None
    error: dict[str, str] | None = None
    recovery: dict[str, Any] | None = None


def _convert_record(
    record: MboxRecord,
    source: Path,
    root: Path,
    options: ConvertOptions,
    *,
    bundles: bool,
    unescape: UnescapeMode,
    archive: dict[str, Any] | None = None,
    package: str | None = None,
    reraise: tuple[type[BaseException], ...] = (),
    pinned_output: StoreOutput | None = None,
) -> MboxConversion:
    # With pinned_output, root is that directory or one below it, and every
    # file is created through it.
    locator = f"{source.name}#message-{record.index:08d}"
    provenance = {**record.provenance(source), "unescape": unescape}
    if archive is not None:
        provenance["archive"] = archive["container_basename"]
        provenance["container"] = dict(archive)
    if package is not None:
        provenance["package"] = package
    if record.path is None:
        return MboxConversion(
            locator, None, False, provenance,
            error={"code": record.error_code or "mbox_invalid_message",
                   "message": "Stored message is empty or exceeds configured resource limits",
                   "stage": "mbox"},
        )
    stem = f"{record.index:08d}-{record.sha256[:16]}"
    created: Path | None = None
    bundle: Path | None = None
    try:
        _result, parsed, rendered, diagnostics = _build_rendered_markdown(
            record.path, options, include_attachment_payloads=bundles,
        )
        # Source provenance describes the archive, never our ephemeral EML path.
        rendered.front_matter["source"] = "source.eml" if bundles else locator
        rendered.front_matter["source_mbox"] = provenance
        # Preserve the entire decoded value of the first occurrence, not a
        # lossy comma split; later copies of the header are dropped.
        rendered.front_matter.update(
            _takeout_header_values(
                record.path, parsed.headers, strip_hidden_text=options.strip_hidden_text,
            )
        )
        if options.dry_run:
            return MboxConversion(locator, None, True, provenance, diagnostics)
        if pinned_output is not None:
            if bundles:
                stored = record.path

                def fill(pinned: PinnedBundle) -> None:
                    names = pinned.write_attachments(parsed.attachment_parts)
                    if names:
                        rendered.front_matter["attachment_files"] = names
                    pinned.copy(stored, "source.eml")
                    pinned.write("message.md", serialize_markdown(rendered).encode("utf-8"))

                output = pinned_output.publish_bundle(stem, fill, directory=root) / "message.md"
            else:
                output = pinned_output.publish_note(
                    f"{stem}.md", lambda handle: handle.write(serialize_markdown(rendered)), directory=root,
                )
            return MboxConversion(locator, output, True, provenance, diagnostics)
        if bundles:
            bundle = _collision_safe_bundle_dir(root / stem)
            attachments = _write_attachment_parts(parsed.attachment_parts, bundle / "attachments")
            if attachments:
                rendered.front_matter["attachment_files"] = [
                    path.relative_to(bundle).as_posix() for path in attachments
                ]
            shutil.copyfile(record.path, bundle / "source.eml")
            created = bundle / "message.md"
            created.write_text(serialize_markdown(rendered), encoding="utf-8", newline="\n")
        else:
            handle, created = _open_collision_safe_output(root / f"{stem}.md")
            with handle:
                handle.write(serialize_markdown(rendered))
        return MboxConversion(locator, created.resolve(), True, provenance, diagnostics)
    except BaseException as exc:
        # Fault isolation at the record boundary. KeyboardInterrupt/SystemExit
        # deliberately propagate. Never include raw email or temp paths in errors.
        if bundle is not None:
            shutil.rmtree(bundle, ignore_errors=True)
        elif created is not None:
            try:
                created.unlink(missing_ok=True)
            except OSError:
                pass
        if (
            not isinstance(exc, Exception)
            or isinstance(exc, reraise)
            or (ImportError in reraise and isinstance(exc, OSError) and exc.errno == errno.ENOMEM)
        ):
            raise
        code, _fallback, _repair = _convert_error_metadata(exc)
        if isinstance(exc, OSError) and exc.errno in (
            errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC),
        ):
            # Preserve an actionable storage failure through the worker receipt.
            # Exception text can contain mail or paths and is never inspected.
            code = "mbox_storage_error"
        return MboxConversion(
            locator, None, False, provenance,
            error={"code": code or "conversion_error", "stage": "core",
                   "message": f"Message conversion failed ({type(exc).__name__})"},
        )


def convert_mbox(
    path: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
    limits: MboxLimits | None = None,
    unescape: UnescapeMode = "preserve",
    bundles: bool = False,
    timeout_seconds: float | None = None,
    memory_limit_mib: int | None = None,
    cpu_seconds: int | None = None,
    max_output_mib: int | None = None,
    workers: int | Literal["auto"] = 1,
    resume: bool = False,
    cancel_requested: Callable[[], bool] | None = None,
) -> Generator[MboxConversion, None, None]:
    """Lazily convert an immutable exported mailbox; never delete the archive.

    A result with ``mbox is None`` is a fatal archive-level failure, not another
    message. Otherwise failures are isolated to that record. Consume results as
    an iterator, not ``list(convert_mbox(...))``, to keep memory bounded. Close
    the iterator with ``contextlib.closing`` when cancelling/ending early.

    ``path`` may also be an Apple Mail ``.mbox`` export package, a directory
    whose mail is an inner file named ``mbox``. Records are then attributed to
    the package, and output inside it is refused. Either the given path or the
    directory it resolves to must be named ``*.mbox``. A directory of ``.emlx``
    files is refused; use ``convert_dir`` with an output outside it.

    A positive ``timeout_seconds`` opts into a fresh subprocess per admitted
    message, including dry runs. This is a worker wall-time budget, not a memory
    limit, security sandbox, or deadline for framing/final output publication.

    ``memory_limit_mib``, ``cpu_seconds`` and ``max_output_mib`` opt into
    per-worker resource limits and require ``timeout_seconds``. A budget this
    platform cannot enforce raises ``MboxBudgetError`` before any conversion.
    They are resource limits, not filesystem or network isolation.

    ``workers`` runs up to that many fresh workers at once (1 to 32, or
    ``"auto"`` for at most 4) and requires ``timeout_seconds`` unless it is 1.
    Results keep archive order and no worker runs while you hold one, but each
    timeout, resource limit and temporary copy applies per worker, so totals
    grow with the count. It may differ between resumed runs.

    ``resume=True`` opts into a source/options-bound journal for Markdown or
    bundles. Reuse verifies every output hash; conflicts stop without overwriting.
    Flat publication needs hard links; bundles need exclusive directory rename.
    Dry runs are unsupported. Results include ``recovery``.
    See docs/reference/mbox-resume.md for filesystem and durability limits.

    ``cancel_requested`` accepts a thread-safe callback such as
    ``threading.Event.is_set``. Cancellation raises ``core.mbox.MboxCancelled``,
    not a failed message or archive result. The framer checks between bounded
    reads; timed workers are polled every 100 ms and killed/reaped before
    cancellation returns. Already yielded results stay valid; with resume, the
    record in progress is retried by the next run. Direct MIME conversion and
    filesystem calls are not preempted; use worker mode for cancellable parsing.
    """
    yield from _convert_mbox(
        path, output=output, options=options, limits=limits, unescape=unescape,
        bundles=bundles, timeout_seconds=timeout_seconds,
        memory_limit_mib=memory_limit_mib, cpu_seconds=cpu_seconds, max_output_mib=max_output_mib,
        workers=workers, resume=resume, cancel_requested=cancel_requested,
    )


def _worker_budgets(
    timeout_seconds: float | None, memory_limit_mib: int | None,
    cpu_seconds: int | None, max_output_mib: int | None,
) -> WorkerBudgets | None:
    """Validate worker-mode options before any conversion; ``None`` means in-process."""
    budget_values = (memory_limit_mib, cpu_seconds, max_output_mib)
    if timeout_seconds is None and all(value is None for value in budget_values):
        return None
    from dead_letter.core.mbox_isolation import WorkerBudgets, validate_budgets, validate_timeout
    validate_timeout(timeout_seconds)
    budgets = WorkerBudgets(*budget_values)
    validate_budgets(budgets, worker_mode=timeout_seconds is not None)
    return budgets


def _worker_settings(
    timeout_seconds: float | None, memory_limit_mib: int | None,
    cpu_seconds: int | None, max_output_mib: int | None, workers: int | str,
) -> tuple[WorkerBudgets | None, int]:
    """``_worker_budgets`` plus the validated number of workers to run at once."""
    from dead_letter.core.mbox_isolation import resolve_workers

    budgets = _worker_budgets(timeout_seconds, memory_limit_mib, cpu_seconds, max_output_mib)
    return budgets, resolve_workers(workers, worker_mode=timeout_seconds is not None)


def _convert_parallel(
    source: Path, label: Path, root: Path, options: ConvertOptions, *, limits: MboxLimits | None,
    unescape: UnescapeMode, bundles: bool, timeout: float, budgets: WorkerBudgets | None,
    workers: int, archive: dict[str, Any] | None, cancel_requested: Callable[[], bool] | None,
    package: str | None = None, expected_signature: tuple[int, int, int, int] | None = None,
    pinned_output: StoreOutput | None = None,
) -> Generator[MboxConversion, None, None]:
    """The non-resume import loop for more than one worker."""
    import stat
    from dead_letter.core.mbox import _check_source, _frame_mbox
    from dead_letter.core.mbox_isolation import (
        _BatchItem, _WorkerJob, _convert_in_batches, _private_workspace, _publish_worker_result,
    )

    if expected_signature is None and not source.is_file():
        raise ValueError(f"Expected a regular exported MBOX file: {source}")

    def plan(record: MboxRecord, _materialize: Any, _first: bool, fits: bool) -> _BatchItem | None:
        if record.path is None:
            return _BatchItem(lambda _run: _convert_record(
                record, label, root, options, bundles=bundles, unescape=unescape, archive=archive,
                package=package,
            ))
        if not fits:
            return None

        def finish(run: _WorkerRunResult | None) -> MboxConversion:
            assert run is not None
            return _publish_worker_result(run, root, cancel_requested=cancel_requested, pinned_output=pinned_output)

        return _BatchItem(finish, _WorkerJob(
            record, label, options, bundles, unescape, timeout, budgets, archive, package,
        ))

    # Keep the source descriptor bound across publication so source mutations
    # are still caught even after the framer exhausts the last short batch.
    with (
        source.open("rb") if expected_signature is None else _open_bound_source(source, expected_signature)
    ) as monitor:
        fd = monitor.fileno()
        initial = os.fstat(fd)
        initial_path = source.stat()
        if not stat.S_ISREG(initial.st_mode):
            raise MboxFormatError("Expected a regular exported MBOX file")
        _check_source(fd, source, initial, initial_path)
        expected_signature = (initial.st_dev, initial.st_ino, initial.st_size, initial.st_mtime_ns)

        # Outlives the framer: queued records still need their staged files after
        # the end of the archive, or after a framing error behind them.
        with _private_workspace("dead-letter-mbox-") as staging, closing(_frame_mbox(
            source, limits=limits, unescape=unescape, cancel_requested=cancel_requested,
            expected_signature=expected_signature, unique_staging=True, staging_dir=Path(staging),
        )) as frames, closing(_convert_in_batches(
            frames, plan, workers=workers, cancel_requested=cancel_requested,
            check_source=lambda: _check_source(fd, source, initial, initial_path),
        )) as results:
            yield from results


def _bound_records(
    source: Path, expected_signature: tuple[int, int, int, int], **options: Any,
) -> Generator[MboxRecord, None, None]:
    """``iter_mbox`` for a source whose admitted file identity must still match."""
    from dead_letter.core.mbox import _frame_mbox

    with closing(_frame_mbox(source, expected_signature=expected_signature, **options)) as frames:
        for record, _materialize in frames:
            yield record


def _convert_mbox(
    path: str | Path,
    *,
    output: str | Path | None = None,
    options: ConvertOptions | None = None,
    limits: MboxLimits | None = None,
    unescape: UnescapeMode = "preserve",
    bundles: bool = False,
    timeout_seconds: float | None = None,
    memory_limit_mib: int | None = None,
    cpu_seconds: int | None = None,
    max_output_mib: int | None = None,
    workers: int | Literal["auto"] = 1,
    archive: dict[str, Any] | None = None,
    resume: bool = False,
    cancel_requested: Callable[[], bool] | None = None,
    container: Path | None = None,
    staged: Any = None,
    _label: Path | None = None,
    _default_root: Path | None = None,
    _package: str | None = None,
    _expected_signature: tuple[int, int, int, int] | None = None,
    _package_root: Path | None = None,
    _allow_apple_mail_package: bool = True,
    _root_identity: tuple[int, int] | None = None,
    _pinned_output: StoreOutput | None = None,
) -> Generator[MboxConversion, None, None]:
    # Both public importers use this pipeline; only the provenance differs.
    # staged is archive staging's internal StagedDigest, used only by resume.
    # The underscored parameters describe an Apple Mail package: source is then
    # its inner mbox, but names, default output and provenance use the package.
    # A caller that admitted the source itself passes its _expected_signature
    # with a resolved path, and every open must then find that same file.
    # A package's output goes through one StoreOutput, the caller's or our own.
    from dead_letter.core.mbox_isolation import MboxBudgetError

    if cancel_requested is not None and not callable(cancel_requested):
        raise ValueError("MBOX cancel_requested must be callable")
    _raise_if_cancelled(cancel_requested)
    budgets, worker_count = _worker_settings(
        timeout_seconds, memory_limit_mib, cpu_seconds, max_output_mib, workers,
    )
    if budgets is not None:
        from dead_letter.core.mbox_isolation import convert_record_isolated
    supplied = Path(path).expanduser()
    # Resolving an admitted path again would follow a link that replaced it.
    source = resolve_path(supplied) if _expected_signature is None else supplied
    if (
        archive is None and _package is None
        and ".mbox" in (supplied.suffix.lower(), source.suffix.lower()) and os.path.isdir(source)
    ):
        if not _allow_apple_mail_package:
            raise ValueError("Expected a regular exported MBOX file, not a directory")
        from dead_letter.core.apple_mail import AppleMailMboxError, classify_apple_mail_mbox
        found = classify_apple_mail_mbox(supplied)
        if found.kind == "ambiguous":
            raise AppleMailMboxError(
                "apple_mail_ambiguous",
                "Directory contains both an inner mbox file and .emlx files; pass the desired inner path explicitly",
            )
        if found.kind == "mail_store":
            raise ValueError(
                "Apple Mail .mbox directory contains .emlx files, not an exported mbox stream; "
                "use convert_dir(..., output=...) with an output directory outside the store"
            )
        if found.inner_mbox is None:
            raise ValueError(f"Expected a regular exported MBOX file or Apple Mail .mbox export package: {source}")
        source, _label, _default_root = found.inner_mbox, found.label, found.default_output
        _package, _expected_signature, _package_root = "apple_mail", found.inner_signature, found.package_root
        _root_identity = found.root_identity
    opts = options or ConvertOptions()
    if opts.delete_eml:
        raise ValueError("--delete-eml is not supported for MBOX; the archive is always preserved")
    if unescape not in {"preserve", "mboxrd", "mboxo", "mboxcl", "mboxcl2"}:
        raise ValueError(f"Unsupported MBOX unescape mode: {unescape}")
    if output is not None:
        root = resolve_path(Path(output).expanduser())
    else:
        root = _default_root or source.with_suffix(".markdown")
    if _pinned_output is not None:
        root = _pinned_output.root  # Resolving again would follow a link that replaced it.
    elif _package_root is not None:
        from dead_letter.core.apple_mail import ensure_output_outside_package
        root = ensure_output_outside_package(_package_root, root)
    if root == source or root.suffix.lower() == ".md" or (root.exists() and not root.is_dir()):
        raise ValueError("MBOX output must be a directory distinct from the source")
    label = _label or (Path(archive["member_name"]) if archive is not None else source)
    provenance_options: dict[str, Any] = {"archive": archive} if archive is not None else {}
    if _package is not None:
        provenance_options["package"] = _package
    opts = replace(opts, delete_eml=False)
    if type(resume) is not bool:
        raise ValueError("MBOX resume must be a boolean")
    if resume:
        if type(bundles) is not bool:
            raise ValueError("MBOX resume bundles must be a boolean")
        if opts.dry_run:
            raise ValueError("MBOX resume does not support dry runs")
        # A package's inner file was admitted already; resume reports a replaced one.
        if _package != "apple_mail" and (source.suffix.lower() != ".mbox" or not source.is_file()):
            raise ValueError("MBOX resume requires an existing flat .mbox file")
    pinned_context: Any = nullcontext(_pinned_output)
    if _pinned_output is None and _package_root is not None:
        from dead_letter.core.apple_mail import package_output
        pinned_context = package_output(_package_root, root, expected_identity=_root_identity)
    with pinned_context as pinned:
        pinned_options: dict[str, Any] = {} if pinned is None else {"pinned_output": pinned}
        if resume:
            from dead_letter.core.mbox_resume import convert_mbox_resumable
            yield from convert_mbox_resumable(
                source, root, opts, limits or MboxLimits(), unescape=unescape,
                timeout_seconds=timeout_seconds, budgets=budgets, bundles=bundles, workers=worker_count,
                archive=archive, container=container, cancel_requested=cancel_requested, staged=staged,
                label=_label, package=_package, expected_signature=_expected_signature, **pinned_options,
            )
            return
        try:
            if timeout_seconds is not None and worker_count > 1:
                yield from _convert_parallel(
                    source, label, root, opts, limits=limits, unescape=unescape, bundles=bundles,
                    timeout=timeout_seconds, budgets=budgets, workers=worker_count, archive=archive,
                    cancel_requested=cancel_requested, package=_package, expected_signature=_expected_signature,
                    **pinned_options,
                )
                return
            cancel_options: dict[str, Any] = {"cancel_requested": cancel_requested} if cancel_requested is not None else {}
            with closing(
                iter_mbox(source, limits=limits, unescape=unescape, **cancel_options)
                if _expected_signature is None
                else _bound_records(source, _expected_signature, limits=limits, unescape=unescape, **cancel_options)
            ) as records:
                for record in records:
                    _raise_if_cancelled(cancel_requested)
                    if timeout_seconds is not None and record.path is not None:
                        yield convert_record_isolated(  # pyright: ignore[reportPossiblyUnboundVariable]  # A timeout implies worker budgets.
                            record, label, root, opts, bundles=bundles,
                            unescape=unescape, timeout=timeout_seconds, budgets=budgets,
                            **provenance_options, **cancel_options, **pinned_options,
                        )
                    else:
                        yield _convert_record(
                            record, label, root, opts, bundles=bundles, unescape=unescape,
                            **provenance_options, **pinned_options,
                        )
        except MboxBudgetError as exc:
            # A worker could not apply a requested budget: abort the whole import.
            yield MboxConversion(
                label.name, None, False,
                error={"code": exc.code, "stage": "worker", "message": exc.message},
            )
        except (MboxFormatError, OSError, ValueError) as exc:
            message = str(exc).replace(str(source), label.name)
            if archive is not None:
                message = json.dumps(message[:512], ensure_ascii=True)
            yield MboxConversion(
                label.name, None, False,
                error={"code": "mbox_archive_error", "stage": "mbox",
                       "message": message},
            )
