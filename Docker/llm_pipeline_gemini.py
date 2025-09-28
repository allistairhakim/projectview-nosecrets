#!/usr/bin/env python3
"""
LLM Pipeline – Gemini Codebase Evaluator
----------------------------------------

Given:
  - a list of requirements (lines in a text file, or CLI list)
  - a path to a codebase directory

This script:
  1) Walks the repository and builds a compact "project digest"
     (file paths + signatures + top matter + docstrings + truncated bodies).
  2) Uses Google Gemini to score each requirement from 0–100 with justification.
  3) Stays within a strict max-LLM-request budget (default 10).
  4) Automatically chunk-summarizes when the digest is large; merges results locally.
  5) Outputs JSON and CSV reports.

Install one of:
  pip install google-genai            # new Google AI Python SDK
  # or (legacy)
  pip install google-generativeai

Env:
  export GOOGLE_API_KEY="your-key"

Usage:
  python llm_pipeline_gemini.py \
      --project-dir /path/to/repo \
      --requirements-file requirements.txt \
      --model gemini-1.5-flash \
      --max-requests 10 \
      --out-prefix report_out

You can also pass requirements directly:
  --requirement "Has CI with tests" --requirement "Uses Dockerfile"
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import fnmatch
import json
import math
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ---------- Gemini API Adapter (supports new and legacy clients) ----------
class GeminiClient:
    """
    Thin adapter that tries `google-genai` first, then falls back to
    `google-generativeai`. Provides a unified `generate()` call.
    """
    def __init__(self, model: str, api_key: Optional[str] = None, timeout: int = 60, temperature: float = 0.2):
        self.model_name = model
        self.timeout = timeout
        self.temperature = temperature
        self._client_type = None
        self._client = None
        api_key = api_key or os.getenv("GOOGLE_API_KEY")
        if not api_key:
            raise RuntimeError("GOOGLE_API_KEY environment variable is not set.")

        # Try new SDK first
        try:
            import google.genai as gg  # type: ignore
            from google.genai.types import (  # type: ignore
                GenerationConfig,
            )
            self._client_type = "genai"
            self._gg = gg
            self._gg_types = (GenerationConfig,)
            self._client = gg.Client(api_key=api_key)
            self._gen_config = gg.types.GenerationConfig(
                temperature=self.temperature,
            )
            return
        except Exception:
            pass

        # Fall back to legacy
        try:
            import google.generativeai as genai  # type: ignore
            genai.configure(api_key=api_key)
            self._client_type = "generativeai"
            self._genai = genai
            self._model = genai.GenerativeModel(self.model_name)
            return
        except Exception as e:
            raise RuntimeError(
                "Could not import google-genai or google-generativeai. "
                "Install one of them:\n"
                "  pip install google-genai\n"
                "  # or\n"
                "  pip install google-generativeai\n"
                f"Original error: {e}"
            ) from e

    def generate(self, prompt: str) -> str:
        """
        Deterministic text generation with conservative settings and a hard timeout.
        Returns plaintext string.
        """
        # Basic retry with backoff
        deadline = time.time() + self.timeout
        backoff = 1.0
        last_err = None

        while time.time() < deadline:
            try:
                if self._client_type == "genai":
                    # new SDK
                    resp = self._client.models.generate_content(
                        model=self.model_name,
                        contents=prompt,
                        config=self._gg.types.GenerationConfig(
                            temperature=self.temperature,
                            top_p=0.9,
                            top_k=40,
                        ),
                    )
                    # The new SDK typically returns resp.text
                    return getattr(resp, "text", "").strip()

                else:
                    # legacy SDK
                    resp = self._model.generate_content(
                        prompt,
                        generation_config={
                            "temperature": self.temperature,
                            "top_p": 0.9,
                            "top_k": 40,
                        },
                    )
                    # Legacy SDK: unify to text
                    if hasattr(resp, "text") and resp.text:
                        return resp.text.strip()
                    # Fallback: concatenate parts
                    if hasattr(resp, "candidates") and resp.candidates:
                        chunks = []
                        for c in resp.candidates:
                            if getattr(c, "content", None) and getattr(c.content, "parts", None):
                                for p in c.content.parts:
                                    t = getattr(p, "text", "")
                                    if t:
                                        chunks.append(t)
                        return "\n".join(chunks).strip()

                    return ""

            except Exception as e:
                last_err = e
                time.sleep(backoff)
                backoff = min(backoff * 1.7, 8.0)

        raise RuntimeError(f"Gemini call failed after retries: {last_err}")


# ---------- Data structures ----------
@dataclasses.dataclass
class RequirementScore:
    requirement: str
    score: int
    rationale: str
    evidence_files: List[str]


# ---------- Filesystem digestion ----------
DEFAULT_INCLUDE_PATTERNS = [
    "*.py", "*.js", "*.ts", "*.tsx", "*.jsx",
    "*.go", "*.java", "*.kt", "*.kts", "*.rb",
    "*.rs", "*.php", "*.cpp", "*.c", "*.h", "*.hpp",
    "*.css", "*.scss", "*.html", "*.md", "Dockerfile", "dockerfile",
    "Makefile", "makefile", "requirements.txt", "pyproject.toml",
    "package.json", "pnpm-lock.yaml", "yarn.lock", "pom.xml",
    "build.gradle", "settings.gradle", "Cargo.toml", "Cargo.lock",
    "go.mod", "go.sum", ".github/workflows/*.yml", ".github/workflows/*.yaml",
    "compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml",
    "Jenkinsfile", "Bitbucket-Pipelines.yml", ".gitlab-ci.yml",
]

DEFAULT_EXCLUDE_DIRS = {
    ".git", ".hg", ".svn", ".idea", ".vscode", "__pycache__", "node_modules",
    "dist", "build", "out", "coverage", ".venv", "venv", ".mypy_cache",
    "target", ".next", ".nuxt", ".terraform", ".gradle", ".pytest_cache",
}

SIGNATURE_REGEXES = [
    # Python defs/classes
    re.compile(r"^\s*(def|class)\s+[a-zA-Z_][\w]*\s*\(?.*?\)?:", re.MULTILINE),
    # JS/TS exports/functions/classes
    re.compile(r"^\s*(export\s+)?(async\s+)?function\s+[a-zA-Z_]\w*\s*\(.*?\)\s*{", re.MULTILINE),
    re.compile(r"^\s*(export\s+)?class\s+[A-Z][\w]*\s*{", re.MULTILINE),
    # Go funcs
    re.compile(r"^\s*func\s+\(?.*?\)\s+[A-Z]?\w+\s*\(.*?\)\s*{", re.MULTILINE),
    # Java methods/classes (very rough)
    re.compile(r"^\s*(public|private|protected)?\s*(class|interface)\s+[A-Z]\w*", re.MULTILINE),
]

def path_matches_any(path: str, patterns: List[str]) -> bool:
    for pat in patterns:
        if fnmatch.fnmatch(path, pat):
            return True
        # allow matching suffix-only patterns on basename
        if fnmatch.fnmatch(os.path.basename(path), pat):
            return True
    return False

def iter_code_files(root: Path, include_patterns: List[str]) -> List[Path]:
    files: List[Path] = []
    for p in root.rglob("*"):
        if p.is_dir():
            if p.name in DEFAULT_EXCLUDE_DIRS:
                # skip subtree quickly
                # rglob doesn't support pruning; filter later by path check
                pass
            continue
        rel = p.relative_to(root).as_posix()
        if any(seg in rel.split("/") for seg in DEFAULT_EXCLUDE_DIRS):
            continue
        if path_matches_any(rel, include_patterns):
            files.append(p)
    return files

def extract_signatures(text: str, max_chars: int = 4000) -> str:
    sigs = []
    for rx in SIGNATURE_REGEXES:
        sigs.extend(rx.findall(text))
    # The above yields tuples for groups; we actually want matched strings
    matched = []
    for rx in SIGNATURE_REGEXES:
        matched.extend(m.group(0) for m in rx.finditer(text))
    snippet = "\n".join(matched)
    if len(snippet) > max_chars:
        return snippet[:max_chars] + "\n... [truncated signatures]"
    return snippet

def read_file_safely(path: Path, max_bytes: int = 300_000) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            data = f.read(max_bytes + 1)
            if len(data) > max_bytes:
                data = data[:max_bytes] + "\n... [truncated file]"
            return data
    except Exception:
        return ""

def build_project_digest(
    root: Path,
    include_patterns: List[str],
    per_file_head: int = 2000,
    per_file_tail: int = 800,
    max_total_chars: int = 120_000,
) -> Tuple[str, List[str]]:
    """
    Build a compact digest with per-file headers, signatures, top/tail.
    Enforces an overall character cap.
    """
    files = iter_code_files(root, include_patterns)
    files_sorted = sorted(files, key=lambda p: p.as_posix())
    chunks: List[str] = []
    included_paths: List[str] = []
    total = 0

    for p in files_sorted:
        text = read_file_safely(p)
        if not text.strip():
            continue

        header = f"\n=== FILE: {p.relative_to(root).as_posix()} ===\n"
        sigs = extract_signatures(text, max_chars=2000)
        head = text[:per_file_head]
        tail = text[-per_file_tail:] if len(text) > (per_file_head + per_file_tail) else ""

        piece = header
        if sigs.strip():
            piece += "[Signatures]\n" + sigs.strip() + "\n"
        piece += "[Head]\n" + head
        if tail:
            piece += "\n[Tail]\n" + tail

        if total + len(piece) > max_total_chars:
            # stop when we hit the budget
            break

        chunks.append(piece)
        included_paths.append(p.relative_to(root).as_posix())
        total += len(piece)

    digest = "\n".join(chunks)
    return digest, included_paths


# ---------- LLM prompts ----------
SYSTEM_RUBRIC = """You are a meticulous software auditor.
Score how well a codebase satisfies each requirement from 0 to 100.
- 100 = fully and convincingly satisfied
- 70–90 = mostly satisfied with minor gaps
- 40–69 = partial / uneven evidence
- 1–39 = weak evidence
- 0 = not satisfied at all

Always justify with concrete evidence (file paths, functions, config), and be conservative if unclear.
Return ONLY valid JSON matching the exact schema requested.
"""

def make_chunk_prompt(requirements: List[str], digest_chunk: str) -> str:
    # Ask for JSON only; model-friendly, deterministic
    req_json = json.dumps(requirements, ensure_ascii=False)
    return f"""{SYSTEM_RUBRIC}

Evaluate the following DIGEST CHUNK of a project against ALL requirements:

REQUIREMENTS_JSON = {req_json}

DIGEST_CHUNK:
\"\"\"
/// BEGIN CHUNK
{digest_chunk}
/// END CHUNK
\"\"\"

Respond with STRICT JSON:
{{
  "per_requirement": [
    {{
      "requirement": "<verbatim requirement>",
      "score": <integer 0..100>,
      "rationale": "<1-3 sentence justification citing evidence>",
      "evidence_files": ["path/one", "path/two"]
    }}
  ]
}}
"""

def make_full_prompt(requirements: List[str], project_digest: str) -> str:
    req_json = json.dumps(requirements, ensure_ascii=False)
    return f"""{SYSTEM_RUBRIC}

Evaluate the following PROJECT DIGEST against ALL requirements:

REQUIREMENTS_JSON = {req_json}

PROJECT DIGEST:
\"\"\"
/// BEGIN DIGEST
{project_digest}
/// END DIGEST
\"\"\"

Respond with STRICT JSON:
{{
  "per_requirement": [
    {{
      "requirement": "<verbatim requirement>",
      "score": <integer 0..100>,
      "rationale": "<1-3 sentence justification citing evidence>",
      "evidence_files": ["path/one", "path/two"]
    }}
  ]
}}
"""


# ---------- Scoring logic with request budgeting ----------
def safe_json_parse(s: str) -> Dict[str, Any]:
    try:
        return json.loads(s)
    except Exception:
        # attempt to extract the last JSON block
        m = re.search(r"(\{(?:.|\n)*\})", s)
        if m:
            try:
                return json.loads(m.group(1))
            except Exception:
                pass
        raise

def clamp_score(n: Any) -> int:
    try:
        x = int(round(float(n)))
    except Exception:
        return 0
    return max(0, min(100, x))

def merge_chunk_results(
    requirements: List[str],
    chunk_results: List[Dict[str, RequirementScore]],
) -> List[RequirementScore]:
    # Average scores; concatenate short rationales; gather evidence file union
    merged: Dict[str, List[RequirementScore]] = defaultdict(list)
    for result in chunk_results:
        for req, rs in result.items():
            merged[req].append(rs)

    final: List[RequirementScore] = []
    for req in requirements:
        items = merged.get(req, [])
        if not items:
            final.append(RequirementScore(req, 0, "No evidence found in scanned chunks.", []))
            continue
        avg = sum(it.score for it in items) / len(items)
        rationale = " | ".join(it.rationale.strip() for it in items if it.rationale.strip())
        if len(rationale) > 800:
            rationale = rationale[:800] + " ... (truncated)"
        files = sorted(set(fp for it in items for fp in it.evidence_files))[:25]
        final.append(RequirementScore(req, int(round(avg)), rationale, files))
    return final


def evaluate_with_budget(
    client: GeminiClient,
    requirements: List[str],
    project_digest: str,
    max_requests: int,
    max_chars_per_prompt: int,
) -> List[RequirementScore]:
    """
    If the digest fits, do a single-call evaluation.
    If not, split into chunks and evaluate each chunk separately; then merge locally.
    """
    if max_requests < 1:
        raise ValueError("max_requests must be at least 1")

    # Single-shot path
    if len(project_digest) <= max_chars_per_prompt:
        prompt = make_full_prompt(requirements, project_digest)
        raw = client.generate(prompt)
        data = safe_json_parse(raw)
        return [
            RequirementScore(
                requirement=item["requirement"],
                score=clamp_score(item["score"]),
                rationale=item.get("rationale", "").strip(),
                evidence_files=item.get("evidence_files", []) or [],
            )
            for item in data.get("per_requirement", [])
        ]

    # Chunked map-only path (no reduce LLM call; reduce locally)
    chunks = []
    text = project_digest
    # Leave some headroom for instructions and JSON schema
    budget = max_chars_per_prompt
    start = 0
    while start < len(text):
        end = min(len(text), start + budget)
        chunks.append(text[start:end])
        start = end
        # Respect request budget
        if len(chunks) >= max_requests:
            break

    per_chunk_results: List[Dict[str, RequirementScore]] = []
    for idx, chunk in enumerate(chunks):
        if idx >= max_requests:
            break
        prompt = make_chunk_prompt(requirements, chunk)
        raw = client.generate(prompt)
        data = safe_json_parse(raw)
        # Map into dict by requirement
        by_req: Dict[str, RequirementScore] = {}
        for item in data.get("per_requirement", []):
            req = item["requirement"]
            by_req[req] = RequirementScore(
                requirement=req,
                score=clamp_score(item["score"]),
                rationale=item.get("rationale", "").strip(),
                evidence_files=item.get("evidence_files", []) or [],
            )
        per_chunk_results.append(by_req)

    return merge_chunk_results(requirements, per_chunk_results)


# ---------- Reports ----------
def save_json(report_path: Path, results: List[RequirementScore], meta: Dict[str, Any]) -> None:
    out = {
        "metadata": meta,
        "results": [
            dataclasses.asdict(r) for r in results
        ],
    }
    report_path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")

def save_csv(csv_path: Path, results: List[RequirementScore]) -> None:
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["requirement", "score", "rationale", "evidence_files"])
        for r in results:
            w.writerow([r.requirement, r.score, r.rationale, "; ".join(r.evidence_files)])


# ---------- CLI ----------
def parse_args(argv: List[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Evaluate a codebase against requirements using Gemini.")
    p.add_argument("--project-dir", required=True, help="Path to the repository root.")
    p.add_argument("--requirements-file", help="Path to a UTF-8 text file (one requirement per line).")
    p.add_argument("--requirement", action="append", default=[], help="Provide a requirement directly (repeatable).")
    p.add_argument("--model", default="gemini-1.5-flash", help="Gemini model name.")
    p.add_argument("--max-requests", type=int, default=10, help="Max LLM requests for this project (hard cap).")
    p.add_argument("--timeout", type=int, default=90, help="Per-request timeout seconds.")
    p.add_argument("--temperature", type=float, default=0.2, help="Generation temperature.")
    p.add_argument("--max-prompt-chars", type=int, default=40_000,
                   help="Max characters sent per request (keeps room for instructions/schema).")
    p.add_argument("--digest-max-total", type=int, default=120_000,
                   help="Cap for total digest characters (pre-chunk).")
    p.add_argument("--out-prefix", default="llm_eval_report",
                   help="Prefix for output files (JSON and CSV).")
    p.add_argument("--include", action="append", default=[], help="Glob patterns to include (repeatable).")
    return p.parse_args(argv)

def load_requirements(args: argparse.Namespace) -> List[str]:
    reqs: List[str] = []
    if args.requirements_file:
        txt = Path(args.requirements_file).read_text(encoding="utf-8")
        for line in txt.splitlines():
            s = line.strip()
            if s:
                reqs.append(s)
    if args.requirement:
        reqs.extend([s for s in args.requirement if s.strip()])
    # De-duplicate preserving order
    seen = set()
    uniq = []
    for r in reqs:
        if r not in seen:
            seen.add(r)
            uniq.append(r)
    if not uniq:
        raise SystemExit("No requirements provided. Use --requirements-file and/or --requirement.")
    return uniq

def main(argv: List[str]) -> None:
    args = parse_args(argv)
    project_dir = Path(args.project_dir).resolve()
    if not project_dir.exists():
        raise SystemExit(f"Project dir not found: {project_dir}")

    include_patterns = args.include or DEFAULT_INCLUDE_PATTERNS

    # Build digest (local, no LLM cost)
    digest, included_files = build_project_digest(
        project_dir,
        include_patterns=include_patterns,
        per_file_head=2000,
        per_file_tail=800,
        max_total_chars=args.digest_max_total,
    )

    if not digest.strip():
        raise SystemExit("Digest is empty. Check your include patterns or repository contents.")

    requirements = load_requirements(args)

    # Init client
    client = GeminiClient(
        model=args.model,
        timeout=args.timeout,
        temperature=args.temperature,
    )

    # Evaluate with strict request budget
    results = evaluate_with_budget(
        client=client,
        requirements=requirements,
        project_digest=digest,
        max_requests=args.max_requests,
        max_chars_per_prompt=args.max_prompt_chars,
    )

    # Outputs
    meta = {
        "model": args.model,
        "project_dir": str(project_dir),
        "max_requests": args.max_requests,
        "max_prompt_chars": args.max_prompt_chars,
        "digest_char_count": len(digest),
        "files_in_digest": included_files,
        "timestamp": int(time.time()),
    }

    out_json = Path(f"{args.out_prefix}.json")
    out_csv = Path(f"{args.out_prefix}.csv")
    save_json(out_json, results, meta)
    save_csv(out_csv, results)

    # Console summary
    print(f"\nEvaluation complete. Topline:")
    for r in results:
        print(f" - [{r.score:3d}] {r.requirement}")
    print(f"\nWrote: {out_json} and {out_csv}")

if __name__ == "__main__":
    main(sys.argv[1:])
