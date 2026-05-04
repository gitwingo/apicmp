#!/usr/bin/env python3
"""
req-diff — structurally diff two JSON responses or files.

Usage:
    python req_diff.py https://api.example.com/v1 https://api.example.com/v2
    python req_diff.py response_a.json response_b.json
    python req_diff.py response_a.json https://api.example.com/endpoint
    curl https://api.example.com/v1 | python req_diff.py - https://api.example.com/v2
    python req_diff.py a.json b.json --threshold 0.1  # flag >10% value drift
    python req_diff.py a.json b.json --output diff.md

No API key needed. Zero auth. Pure structural analysis.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich import box
from rich.text import Text

app = typer.Typer(help="Structurally diff two JSON responses or files.")
console = Console()


# ── Data model ──────────────────────────────────────────────────────────────

@dataclass
class DiffResult:
    added: list[str] = field(default_factory=list)        # paths only in B
    removed: list[str] = field(default_factory=list)      # paths only in A
    type_changed: list[tuple[str, str, str]] = field(default_factory=list)   # path, typeA, typeB
    value_changed: list[tuple[str, Any, Any]] = field(default_factory=list)  # path, valA, valB
    value_drifted: list[tuple[str, float, float, float]] = field(default_factory=list)  # path, a, b, pct

    @property
    def has_changes(self) -> bool:
        return any([self.added, self.removed, self.type_changed,
                    self.value_changed, self.value_drifted])


# ── Loading ─────────────────────────────────────────────────────────────────

def is_url(s: str) -> bool:
    try:
        p = urlparse(s)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def load_source(source: str, label: str, headers: dict[str, str], timeout: float) -> Any:
    """Load JSON from a URL, file path, or stdin ('-')."""
    if source == "-":
        text = sys.stdin.read()
        return _parse_json(text, "<stdin>")

    if is_url(source):
        with console.status(f"Fetching [bold]{label}[/bold]…"):
            try:
                resp = httpx.get(
                    source,
                    headers={"Accept": "application/json", **headers},
                    timeout=timeout,
                    follow_redirects=True,
                )
                resp.raise_for_status()
            except httpx.HTTPStatusError as e:
                console.print(f"[red]HTTP {e.response.status_code}[/red] for {source}")
                raise typer.Exit(1)
            except httpx.RequestError as e:
                console.print(f"[red]Request failed:[/red] {e}")
                raise typer.Exit(1)
        return _parse_json(resp.text, source)

    path = Path(source)
    if not path.exists():
        console.print(f"[red]Error:[/red] File not found: {source}")
        raise typer.Exit(1)
    return _parse_json(path.read_text(encoding="utf-8", errors="replace"), source)


def _parse_json(text: str, source: str) -> Any:
    try:
        return json.loads(text.strip())
    except json.JSONDecodeError as e:
        console.print(f"[red]JSON parse error in {source}:[/red] {e}")
        raise typer.Exit(1)


# ── Flattening ───────────────────────────────────────────────────────────────

def flatten(obj: Any, prefix: str = "", max_depth: int = 20) -> dict[str, Any]:
    """Flatten a nested JSON structure into dot-notation paths."""
    result: dict[str, Any] = {}

    if max_depth <= 0:
        result[prefix] = obj
        return result

    if isinstance(obj, dict):
        for k, v in obj.items():
            # Sanitise key for path readability
            safe_k = str(k).replace(".", "·")
            full_key = f"{prefix}.{safe_k}" if prefix else safe_k
            result.update(flatten(v, full_key, max_depth - 1))
    elif isinstance(obj, list):
        # For arrays: diff by index up to a reasonable cap, and note length
        cap = min(len(obj), 20)
        result[f"{prefix}[].__len__"] = len(obj)
        for i, item in enumerate(obj[:cap]):
            result.update(flatten(item, f"{prefix}[{i}]", max_depth - 1))
    else:
        result[prefix] = obj

    return result


def type_name(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


# ── Diff engine ──────────────────────────────────────────────────────────────

def diff(a: Any, b: Any, drift_threshold: float) -> DiffResult:
    flat_a = flatten(a)
    flat_b = flatten(b)

    keys_a = set(flat_a)
    keys_b = set(flat_b)

    result = DiffResult()
    result.added = sorted(keys_b - keys_a)
    result.removed = sorted(keys_a - keys_b)

    for key in sorted(keys_a & keys_b):
        va, vb = flat_a[key], flat_b[key]
        ta, tb = type_name(va), type_name(vb)

        if ta != tb:
            result.type_changed.append((key, ta, tb))
            continue

        # Numeric drift
        if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
            if va == vb:
                continue
            if va != 0:
                pct = abs((vb - va) / va) * 100
                if pct >= drift_threshold * 100:
                    result.value_drifted.append((key, float(va), float(vb), pct))
            else:
                result.value_changed.append((key, va, vb))
            continue

        if va != vb:
            result.value_changed.append((key, va, vb))

    return result


# ── Rendering ────────────────────────────────────────────────────────────────

def _truncate(v: Any, n: int = 60) -> str:
    s = json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + "…"


def render_rich(result: DiffResult, label_a: str, label_b: str) -> None:
    if not result.has_changes:
        console.print(Panel("[green]No structural differences found.[/green]", border_style="green"))
        return

    def make_table(title: str, color: str) -> Table:
        t = Table(title=title, box=box.ROUNDED, show_lines=False, title_style=f"bold {color}")
        return t

    if result.added:
        t = make_table(f"Added in {label_b} ({len(result.added)})", "green")
        t.add_column("Path", style="green")
        for p in result.added:
            t.add_row(p)
        console.print(t)

    if result.removed:
        t = make_table(f"Removed from {label_a} ({len(result.removed)})", "red")
        t.add_column("Path", style="red")
        for p in result.removed:
            t.add_row(p)
        console.print(t)

    if result.type_changed:
        t = make_table(f"Type changes ({len(result.type_changed)})", "yellow")
        t.add_column("Path", style="bold")
        t.add_column(f"Type in {label_a}", style="red")
        t.add_column(f"Type in {label_b}", style="green")
        for path, ta, tb in result.type_changed:
            t.add_row(path, ta, tb)
        console.print(t)

    if result.value_changed:
        t = make_table(f"Value changes ({len(result.value_changed)})", "cyan")
        t.add_column("Path", style="bold")
        t.add_column(f"Value in {label_a}", style="red")
        t.add_column(f"Value in {label_b}", style="green")
        for path, va, vb in result.value_changed:
            t.add_row(path, _truncate(va), _truncate(vb))
        console.print(t)

    if result.value_drifted:
        t = make_table(f"Numeric drift ({len(result.value_drifted)})", "magenta")
        t.add_column("Path", style="bold")
        t.add_column(f"Value in {label_a}", justify="right")
        t.add_column(f"Value in {label_b}", justify="right")
        t.add_column("Δ %", justify="right", style="magenta")
        for path, va, vb, pct in result.value_drifted:
            t.add_row(path, str(va), str(vb), f"{pct:.1f}%")
        console.print(t)


def render_markdown(result: DiffResult, label_a: str, label_b: str) -> str:
    lines = [f"# req-diff: `{label_a}` vs `{label_b}`\n"]

    def section(title: str, rows: list[str]) -> None:
        if rows:
            lines.append(f"## {title}\n")
            for r in rows:
                lines.append(f"- {r}")
            lines.append("")

    section(
        f"Added in {label_b}",
        [f"`{p}`" for p in result.added],
    )
    section(
        f"Removed from {label_a}",
        [f"`{p}`" for p in result.removed],
    )
    section(
        "Type changes",
        [f"`{p}`: `{ta}` → `{tb}`" for p, ta, tb in result.type_changed],
    )
    section(
        "Value changes",
        [f"`{p}`: `{_truncate(va)}` → `{_truncate(vb)}`" for p, va, vb in result.value_changed],
    )
    section(
        "Numeric drift",
        [f"`{p}`: {va} → {vb} ({pct:.1f}% change)" for p, va, vb, pct in result.value_drifted],
    )

    if not result.has_changes:
        lines.append("_No structural differences found._\n")

    return "\n".join(lines)


# ── CLI ──────────────────────────────────────────────────────────────────────

@app.command()
def main(
    source_a: str = typer.Argument(..., help="First JSON source (URL, file, or '-' for stdin)."),
    source_b: str = typer.Argument(..., help="Second JSON source (URL or file)."),
    drift_threshold: float = typer.Option(
        0.05,
        "--threshold", "-t",
        help="Flag numeric values that differ by more than this fraction (default 0.05 = 5%).",
        min=0.0, max=1.0,
    ),
    header: list[str] = typer.Option(
        [], "--header", "-H",
        help="Extra HTTP headers (format: 'Name: Value'). Can be repeated.",
    ),
    timeout: float = typer.Option(
        15.0, "--timeout",
        help="HTTP request timeout in seconds (default 15).",
        min=1.0,
    ),
    output: str = typer.Option(
        None, "--output", "-o",
        help="Write Markdown diff to this file.",
    ),
    format: str = typer.Option(
        "table", "--format", "-f",
        help="Output format: table | markdown | json",
    ),
) -> None:
    """
    Structurally diff two JSON responses.
    Sources can be URLs, file paths, or '-' (stdin) for the first argument.
    """

    # Parse extra headers
    extra_headers: dict[str, str] = {}
    for h in header:
        if ":" not in h:
            console.print(f"[red]Invalid header:[/red] {h!r} (expected 'Name: Value')")
            raise typer.Exit(1)
        k, _, v = h.partition(":")
        extra_headers[k.strip()] = v.strip()

    # Load both sources
    data_a = load_source(source_a, "A", extra_headers, timeout)
    data_b = load_source(source_b, "B", extra_headers, timeout)

    label_a = source_a[:40] if len(source_a) <= 40 else "…" + source_a[-37:]
    label_b = source_b[:40] if len(source_b) <= 40 else "…" + source_b[-37:]

    with console.status("Diffing…"):
        result = diff(data_a, data_b, drift_threshold)

    total = (len(result.added) + len(result.removed) +
             len(result.type_changed) + len(result.value_changed) +
             len(result.value_drifted))

    console.print(
        f"\n[bold]req-diff[/bold]  [dim]{label_a}[/dim] vs [dim]{label_b}[/dim]"
        f"  —  [bold]{total}[/bold] difference(s)\n"
    )

    if format == "json":
        import dataclasses
        print(json.dumps(dataclasses.asdict(result), indent=2))
    elif format == "markdown" or output:
        md = render_markdown(result, label_a, label_b)
        if output:
            Path(output).write_text(md, encoding="utf-8")
            console.print(f"[green]✓[/green] Written to [bold]{output}[/bold]")
        else:
            print(md)
    else:
        render_rich(result, label_a, label_b)


if __name__ == "__main__":
    app()
