from execution_analysis import (
    analyze_execution,
    effective_run_status,
    finalize_email_markdown,
    render_status_markdown,
    summarize_run_issues,
    transaction_was_promoted,
)


def test_normal_and_fallback_emails_include_unidentified_and_unavailable_singles_profiles():
    from generate_run_report import render_email_markdown

    players = [
        {"name": "Unknown Player", "tournament_name": "WTA 125 Example", "draw": "QS",
         "reason": "ITF profile not identified: no unambiguous ITF player ID"},
        {"name": "Known Player", "tournament_name": "WTA 125 Example", "draw": "MDS",
         "profile_url": "https://www.itftennis.com/en/players/known-player/8001/esp/wt/s/overview/",
         "reason": "Fresh singles WTN unavailable: profile lookup was blocked"},
    ]
    issue = {"component": "itf-wtn", "operation": "refresh active singles draw WTNs",
             "message": "Fresh WTN unavailable for 2 singles draw players", "severity": "partial",
             "context": {"players": players}}
    state = completed_state("partial", issues=[issue, issue])
    for markdown in (render_status_markdown(state), render_email_markdown({"run_status": state})):
        assert "## Singles Players Missing Current WTN" in markdown
        assert "WTA 125 Example (qualifying draw)" in markdown
        assert "Unknown Player: ITF profile not identified" in markdown
        assert "WTA 125 Example (main draw)" in markdown
        assert "[Known Player](https://www.itftennis.com/" in markdown
        assert "profile lookup was blocked" in markdown
        assert markdown.count("Unknown Player: ITF profile not identified") == 1


def test_wtn_alerts_consolidate_gm_and_refresh_failures_in_normal_and_fallback_email():
    from generate_run_report import render_email_markdown

    player = {"name": "Alice", "draw": "MDS", "tournament_name": "W35 Example",
              "reason": "ITF profiles blocked: HTTP 403"}
    issues = [{"component": component, "severity": "degraded", "context": {"players": [player]}}
              for component in ("itf-wtn", "main-draw-wtn")]
    state = completed_state("degraded", issues=issues)
    report = {"run_status": state, "main_draw_players_missing_wtn": [{
        "tournament_name": "W35 Example", "tournament_key": "one", "players": [player]
    }]}
    for markdown in (render_email_markdown(report), render_status_markdown(state)):
        assert markdown.count("## Singles Players Missing Current WTN") == 1
        assert markdown.count("Alice: ITF profiles blocked") == 1


def test_wtn_budget_deferrals_are_reported_as_a_successful_update():
    from generate_run_report import render_email_markdown

    reason = "Deferred by 40-profile run limit"
    player = {"itf_id": "8001", "name": "Alice", "draw": "entry", "tournament": "one",
              "reason": reason}
    state = completed_state("success")
    state["notices"] = [{"component": "itf-wtn", "severity": "notice", "context": {"players": [
        player, {**player, "tournament": "two"},
    ]}}]
    entry_list = {"tournament_key": "one", "tournament_name": "Example Cup", "players": [{"name": "Alice"}]}
    report = {"run_status": state, "wta_players_missing_wtn": [entry_list]}

    for markdown in (render_status_markdown(state), render_email_markdown(report)):
        assert "Update completed successfully" in markdown
        assert "WTN updates deferred:** 1 singles player across 2 tournaments." in markdown
        assert "next eligible WTN refresh" in markdown
        assert "What went wrong" not in markdown
        assert "Singles Players Missing Current WTN" not in markdown


def completed_state(status, *, issues=None, error=None):
    state = {
        "run_id": "run-123",
        "status": status,
        "finished_at": "2026-08-04T12:00:00Z",
        "issues": issues or [],
    }
    if status in {"success", "degraded"}:
        state["promotion"] = {"deploy_site_promoted": True}
    elif status == "partial":
        state["promotion"] = "blocked"
    if error:
        state["error"] = error
    return state


def test_each_transaction_status_explains_whether_publication_is_allowed():
    success = analyze_execution(completed_state("success"))
    degraded = analyze_execution(completed_state("degraded"))
    partial = analyze_execution(completed_state("partial"))
    failed = analyze_execution(completed_state("failed"))

    assert success["outcome"] == "Update completed successfully"
    assert success["website"].startswith("Ready to publish")
    assert degraded["outcome"] == "Update completed with warnings"
    assert "older or missing" in degraded["publishing"]
    assert partial["outcome"] == "Website not updated — required information was incomplete"
    assert "intentionally blocked" in partial["publishing"]
    assert failed["outcome"] == "Website not updated — the update process failed"
    assert "previous version remains online" in failed["website"]


def test_deployment_result_is_separate_from_refresh_result():
    state = completed_state("success")

    deployed = analyze_execution(state, deployment_status="success")
    publishing_failed = analyze_execution(state, deployment_status="failure")

    assert deployed["outcome"] == "Website updated successfully"
    assert deployed["website"] == "Updated. The new version is now live."
    assert publishing_failed["outcome"] == "Website not updated — publishing failed"
    assert "previous version remains online" in publishing_failed["website"]
    assert "published again" in publishing_failed["next_step"]


def test_repeated_technical_errors_are_grouped_and_explained():
    issue = {
        "component": "itf-loader",
        "operation": "fetch drawsheet",
        "message": "using stale draw after HTTP block",
        "severity": "degraded",
    }

    summaries = summarize_run_issues(completed_state("degraded", issues=[issue, issue, issue]))

    assert len(summaries) == 1
    assert summaries[0]["count"] == 3
    assert summaries[0]["reason"] == (
        "Fresh tournament draws could not be downloaded, so previously saved information was used."
    )
    assert summaries[0]["impact"] == "The affected information may be out of date."
    assert summaries[0]["technical"][0]["count"] == 3


def test_optional_player_profile_failure_is_an_email_warning_not_a_rejection():
    issue = {
        "component": "itf-player-profile",
        "operation": "fetch player profile",
        "message": "ITF request failed after 1 attempts",
        "severity": "degraded",
    }
    state = completed_state("degraded", issues=[issue])

    markdown = render_status_markdown(state)

    assert "Update completed with warnings" in markdown
    assert "Player information could not be downloaded from the provider." in markdown
    assert "The affected information could not be refreshed." in markdown
    assert "update was rejected" not in markdown


def test_duplicate_entry_players_are_explained_as_removed_in_the_email():
    issue = {
        "component": "entry-list",
        "operation": "remove duplicate players",
        "message": "Duplicate players removed from Sao Luis: Example Player (QUAL / ALT)",
        "severity": "degraded",
    }

    markdown = render_status_markdown(completed_state("degraded", issues=[issue]))

    assert "The provider listed players more than once in an Entry List." in markdown
    assert "The duplicates were removed before publishing." in markdown
    assert "Example Player (QUAL / ALT)" in markdown


def test_unfinished_final_status_is_not_trusted_or_promoted():
    state = {
        "status": "degraded",
        "finished_at": None,
        "promotion": {"deploy_site_promoted": True},
        "issues": [],
    }

    assert effective_run_status(state) == "failed"
    assert transaction_was_promoted(state) is False
    assert analyze_execution(state)["outcome"] == "Website not updated — the update did not finish"


def test_terminal_error_without_a_message_gets_a_plain_explanation():
    state = completed_state(
        "failed",
        error={"type": "ChildProcessError", "returncode": 120},
    )

    markdown = render_status_markdown(state)

    assert "The update process stopped unexpectedly" in markdown
    assert "## Technical details" in markdown
    assert "exit code 120" in markdown


def test_finalizer_replaces_pending_website_result_after_deployment():
    pending = render_status_markdown(completed_state("degraded"))

    final = finalize_email_markdown(pending, "degraded", "success")

    assert "Website updated with warnings" in final
    assert "Updated. The new version is now live." in final
    assert "Publishing completed successfully. Some information may be older or missing." in final
    assert "Ready to publish" not in final


def test_finalizer_preserves_blocked_partial_result_when_deployment_is_skipped():
    pending = render_status_markdown(completed_state("partial"))

    final = finalize_email_markdown(pending, "partial", "skipped")

    assert "Website not updated — required information was incomplete" in final
    assert "Publishing was intentionally blocked" in final
