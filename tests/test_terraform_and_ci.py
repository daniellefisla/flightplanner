"""Static validation tests for Terraform IaC and CI/CD workflow definitions."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TERRAFORM_DIR = PROJECT_ROOT / "terraform"


def _read_all_tf_files() -> dict[str, str]:
    return {
        p.name: p.read_text(encoding="utf-8")
        for p in sorted(TERRAFORM_DIR.glob("*.tf"))
    }


def _strip_hcl_comments(text: str) -> str:
    """Remove full-line and trailing `#` / `//` comments outside double quotes."""
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        in_str = False
        escaped = False
        out: list[str] = []
        i = 0
        while i < len(line):
            ch = line[i]
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\" and in_str:
                out.append(ch)
                escaped = True
            elif ch == '"':
                in_str = not in_str
                out.append(ch)
            elif not in_str and (ch == "#" or (ch == "/" and i + 1 < len(line) and line[i + 1] == "/")):
                break
            else:
                out.append(ch)
            i += 1
        cleaned_lines.append("".join(out))
    return "\n".join(cleaned_lines)


def test_required_terraform_files_exist():
    expected = {
        "versions.tf",
        "variables.tf",
        "apis.tf",
        "iam.tf",
        "storage.tf",
        "secrets.tf",
        "cloud_run.tf",
        "outputs.tf",
    }
    actual = set(_read_all_tf_files().keys())
    assert expected.issubset(actual)
    assert (TERRAFORM_DIR / "terraform.tfvars.example").exists()
    assert (TERRAFORM_DIR / "backend.hcl.example").exists()
    assert (TERRAFORM_DIR / "README.md").exists()


def test_terraform_hcl_delimiters_are_balanced():
    for filename, raw in _read_all_tf_files().items():
        code = _strip_hcl_comments(raw)
        # Check balanced braces, brackets, and parentheses outside quoted strings
        stack: list[str] = []
        pairs = {"}": "{", "]": "[", ")": "("}
        in_str = False
        escaped = False
        for ch in code:
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_str:
                escaped = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch in "{[(":
                stack.append(ch)
            elif ch in "}])":
                assert stack and stack[-1] == pairs[ch], f"Unbalanced '{ch}' in {filename}"
                stack.pop()
        assert not in_str, f"Unclosed string literal in {filename}"
        assert not stack, f"Unclosed delimiter(s) {stack} in {filename}"


def test_every_terraform_var_and_local_reference_is_declared():
    tf_files = _read_all_tf_files()
    all_code = "\n".join(_strip_hcl_comments(c) for c in tf_files.values())

    declared_vars = set(re.findall(r'variable\s+"([a-zA-Z0-9_]+)"', all_code))
    used_vars = set(re.findall(r"\bvar\.([a-zA-Z0-9_]+)\b", all_code))
    assert used_vars.issubset(declared_vars), (
        f"Undeclared Terraform variable(s): {used_vars - declared_vars}"
    )

    # Extract top-level keys inside `locals { ... }` blocks
    declared_locals: set[str] = set()
    for match in re.finditer(r"\blocals\s*\{", all_code):
        idx = match.end()
        depth = 1
        start = idx
        while idx < len(all_code) and depth > 0:
            if all_code[idx] == "{":
                depth += 1
            elif all_code[idx] == "}":
                depth -= 1
            idx += 1
        block_body = all_code[start : idx - 1]
        for line in block_body.splitlines():
            m = re.match(r"^\s{2}([a-zA-Z0-9_]+)\s*=", line)
            if m:
                declared_locals.add(m.group(1))

    used_locals = set(re.findall(r"\blocal\.([a-zA-Z0-9_]+)\b", all_code))
    assert used_locals.issubset(declared_locals), (
        f"Undeclared Terraform local(s): {used_locals - declared_locals}"
    )


def test_terraform_security_and_cloud_run_invariants():
    tf_files = _read_all_tf_files()
    all_code = "\n".join(_strip_hcl_comments(c) for c in tf_files.values())

    # Never store plaintext secret values in Terraform state
    assert "google_secret_manager_secret_version" not in all_code
    # Never hardcode public unauthenticated access
    assert "allUsers" not in all_code
    assert "allAuthenticatedUsers" not in all_code

    # Core GCP security & reliability controls
    assert 'uniform_bucket_level_access = true' in tf_files["storage.tf"]
    assert 'public_access_prevention    = "enforced"' in tf_files["storage.tf"]
    assert 'resource "google_service_account" "runtime"' in tf_files["iam.tf"]
    assert 'resource "google_secret_manager_secret" "gemini_api_key"' in tf_files["secrets.tf"]
    assert "secret_key_ref" in tf_files["cloud_run.tf"]
    assert "session_affinity" in tf_files["cloud_run.tf"]
    assert "startup_probe" in tf_files["cloud_run.tf"]
    assert "liveness_probe" in tf_files["cloud_run.tf"]
    assert 'path = "/list-apps"' in tf_files["cloud_run.tf"]

    # State & tfvars must remain gitignored
    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in (".terraform/", "*.tfstate", "*.tfvars"):
        assert pattern in gitignore


def test_github_actions_and_cloud_build_pipelines_are_valid_yaml():
    gh_workflow = yaml.safe_load(
        (PROJECT_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    assert "jobs" in gh_workflow
    for job in ("test", "docker-build", "terraform-validate", "deploy-cloud-run"):
        assert job in gh_workflow["jobs"]

    cb_config = yaml.safe_load(
        (PROJECT_ROOT / "cloudbuild.yaml").read_text(encoding="utf-8")
    )
    step_ids = [s["id"] for s in cb_config["steps"]]
    assert step_ids == ["test", "docker-build", "docker-push", "terraform-apply"]
