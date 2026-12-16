import json
import re
from pathlib import Path

import yaml

PROJECT_DIR = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = PROJECT_DIR / ".github" / "workflows"


def test_lock_file_uses_sha256_hashes_for_every_requirement():
    lock = (PROJECT_DIR / "requirements.lock").read_text(encoding="utf-8")
    requirement_lines = [
        line for line in lock.splitlines()
        if line and not line.startswith(("#", " ", "-", "\\"))
    ]
    assert requirement_lines
    assert "--generate-hashes" in lock
    assert all("==" in line for line in requirement_lines)
    assert lock.count("--hash=sha256:") >= len(requirement_lines)


def test_all_github_actions_are_pinned_to_full_commit_shas():
    uses_pattern = re.compile(r"^\s*-?\s*uses:\s*[^\s@]+@([^\s#]+)", re.MULTILINE)
    violations = []
    for workflow in WORKFLOW_DIR.glob("*.yml"):
        for ref in uses_pattern.findall(workflow.read_text(encoding="utf-8")):
            if not re.fullmatch(r"[0-9a-f]{40}", ref):
                violations.append(f"{workflow.name}: {ref}")
    assert violations == []


def test_ci_uses_hash_locked_installs_and_lock_based_pip_cache():
    workflows = "\n".join(
        path.read_text(encoding="utf-8") for path in WORKFLOW_DIR.glob("*.yml")
    )
    assert "--require-hashes -r requirements.lock" in workflows
    assert "cache: pip" in workflows
    assert "cache-dependency-path: requirements.lock" in workflows


def test_ci_installs_browser_and_driver_as_a_compatible_v2_pair():
    workflows = [path.read_text(encoding="utf-8") for path in WORKFLOW_DIR.glob("*.yml")]
    compatible_action = (
        "browser-actions/setup-chrome@"
        "2e1d749697dd1612b833dba4a722266286fbefcd # v2.1.2"
    )
    browser_workflows = [source for source in workflows if "browser-actions/setup-chrome@" in source]
    assert browser_workflows
    for source in browser_workflows:
        count = source.count("browser-actions/setup-chrome@")
        assert count == source.count(compatible_action) == source.count("install-chromedriver: true")


def test_website_is_the_only_workflow_that_publishes_to_github_pages():
    workflows = {
        path.name: path.read_text(encoding="utf-8")
        for path in WORKFLOW_DIR.glob("*.yml")
    }
    publishers = {
        name for name, text in workflows.items()
        if "actions/upload-pages-artifact@" in text or "actions/deploy-pages@" in text
    }
    assert publishers == {"cloudflare-website.yml"}
    website_source = workflows["cloudflare-website.yml"]
    assert website_source.count("actions/upload-pages-artifact@") == 1
    assert website_source.count("actions/deploy-pages@") == 1
    assert "path: .site" in website_source

    website = yaml.safe_load(website_source)
    collector = yaml.safe_load(workflows["cloudflare-collector.yml"])
    assert website["concurrency"] == collector["concurrency"]
    cloudflare_gate = (
        "vars.WTARG_CLOUDFLARE_ENABLED == 'true' && "
        "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    )
    assert website["jobs"]["build"]["if"] == cloudflare_gate
    assert website["jobs"]["deploy"]["if"] == cloudflare_gate
    assert website["jobs"]["deploy"]["needs"] == "build"


def test_order_of_play_collection_runs_on_the_worker():
    worker = json.loads((PROJECT_DIR / "cloudflare/worker/wrangler.json").read_text(encoding="utf-8"))
    assert "19 */2 * * *" in worker["triggers"]["crons"]
    assert not any(
        "publish_order_of_play.py" in path.read_text(encoding="utf-8") for path in WORKFLOW_DIR.glob("*.yml")
    )


def test_deployment_does_not_rebase_main_or_require_removed_secrets():
    workflows = "\n".join(
        path.read_text(encoding="utf-8") for path in WORKFLOW_DIR.glob("*.yml")
    )
    main_source = (PROJECT_DIR / "main.py").read_text(encoding="utf-8")

    assert "PAGES_PUSH_TOKEN" not in workflows
    assert "IMAGEKIT_PRIVATE_KEY" not in workflows
    assert "IMAGEKIT_API_URL" not in workflows
    assert "git rebase" not in workflows
    assert "HEAD:main" not in workflows
    assert "_build_deploy_site" not in main_source
