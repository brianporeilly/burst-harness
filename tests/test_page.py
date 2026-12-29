"""Checks on the orchestrator's page (orchestrator/static/index.html) that need no browser."""

import re
from pathlib import Path

from harness.config import HarnessConfig

PAGE = Path(__file__).resolve().parent.parent / "orchestrator" / "static" / "index.html"


def own_arguments(text: str, start: int) -> str:
    """The text of the call's own arguments from the "(" at start, leaving out nested calls and strings."""
    depth, quote, kept = 0, None, []
    for i in range(start, len(text)):
        ch = text[i]
        if quote:
            if ch == "\\":
                continue
            if ch == quote and text[i - 1] != "\\":
                quote = None
            continue
        if ch in "\"'`":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                return "".join(kept)
        elif depth == 1:
            kept.append(ch)
    raise AssertionError(f"unclosed call at {start}")


def null_children(text: str) -> list[int]:
    """Lines where replaceChildren is handed a `... : null` child, which the DOM shows as the text "null"."""
    found = []
    for match in re.finditer(r"\.replaceChildren\(", text):
        if re.search(r":\s*null\b", own_arguments(text, match.end() - 1)):
            found.append(text.count("\n", 0, match.start()) + 1)
    return found


def test_the_page_hands_replace_children_no_nulls():
    assert null_children(PAGE.read_text()) == []


def test_the_check_finds_a_null_child_and_lets_nested_ones_by():
    shown = 'box.replaceChildren(\n  el("p", {}, "a"),\n  t.sandbox ? el("p", {}, "kept") : null);'
    nested = 'box.replaceChildren(el("p", {}, t.pr ? el("a", {}, ")") : null));'
    assert null_children(shown) == [1]
    assert null_children(nested) == []


def test_a_false_boolean_attribute_is_left_out():
    """el() set every attribute, and a checkbox drawn with checked: false showed ticked (checked="false" is
    checked): a task's auto-continue and Slack boxes looked on whatever they were."""
    text = PAGE.read_text()
    helper = text[text.index("const el = (tag"):text.index("for (const child of children.flat())")]
    assert "value === false || value == null) continue" in helper and 'value === true ? "" : value' in helper


def test_what_is_hidden_stays_hidden_and_the_slack_box_is_asked_about_afresh():
    """label.inline's display: flex beat the hidden attribute, so the New task form's Slack box showed while the
    page took Slack as off (it was checked before Slack connected), and a tick in it was sent as no."""
    text = PAGE.read_text()
    assert "[hidden] { display: none !important; }" in text
    form = text[text.index("async function openTaskForm(spec)"):text.index("if (spec) fillTaskForm(spec);")]
    assert form.index("taskForm.reset()") < form.index("await loadInfo()") < form.index("taskForm.notify.checked =")


def test_each_forge_token_is_a_chip_of_its_own():
    """The credentials the page is given include the forges besides GitHub as {name: set?}, which showed as one
    chip reading "undefined"."""
    text = PAGE.read_text()
    chips = text[text.index('const creds = document.getElementById("creds")'):text.index("if (info.user) creds.append")]
    assert "const { forges = {}, ...held } = info.credentials" in chips and "`${name} token`" in chips
    assert "label[key] || key" in chips  # a credential the page has no name for shows as its key, not "undefined"


def test_a_bursts_metrics_open_from_its_row_and_the_tasks_from_its_total():
    """Each burst's line in a task's Bursts table opens on its metrics (harness/metrics.py), and the task's total on
    all its bursts' summed. Every field metricsList names is one the harness reports."""
    text = PAGE.read_text()
    shown = text[text.index("function metricsList(m)"):text.index("async function renderTask()")]
    from harness import metrics

    named = set(re.findall(r"\bm\.(\w+)", shown))
    documented = set(re.findall(r"^  (\w+)", metrics.__doc__, flags=re.M)) | {"plan", "context_window", "tool_errors",
                                                                               "lost_server", "handoffs"}
    assert named <= documented, named - documented
    assert 'el("summary", {}, line || "Metrics"), metricsList(b.metrics)' in text
    assert "metricsList(sumMetrics(t.bursts))" in text
    # el() flattens its children one level: each name-value pair nested in a list was appended as text
    # ("[object HTMLElement],[object HTMLElement]").
    assert 'rows.flatMap(([name, value]) => [el("dt"' in shown


def test_the_default_label_skips_a_provider_list_not_filled_yet():
    """The profile form's provider list is empty until Settings is shown: labelling its first option threw, and
    loadInfo stopped before giving the task form every provider (gemini among them), until Settings was opened."""
    text = PAGE.read_text()
    assert '<select name="provider"></select>' in text  # the profile form's, filled later
    loop = re.search(r"for \(const select of document\.querySelectorAll\('select\[name=\"provider\"\]'\)\)(.*?);",
                     text, re.S)
    assert loop and "if (select.options.length)" in loop.group(1)


def test_model_fields_are_suggested_from_the_provider_and_still_typed():
    """The model fields get the provider's models (POST /api/models) as a datalist: suggestions, any id still typed;
    no list of model ids is written into the page to go out of date."""
    text = PAGE.read_text()
    assert 'api("/api/models", { method: "POST"' in text and 'el("datalist"' in text
    for field in ("taskForm.model", "profileForm.model_id", "switchTo",
                  'document.getElementById("fallback-model")'):
        assert f"suggestModels({field}" in text, field
    assert '"claude-sonnet-5-6", "claude-haiku-5-5"]' not in text


def test_every_reviewer_choice_offers_the_profiles_and_the_loop_says_its_own():
    """The new task form's review loop offered Claude's models alone, while a task's Review offered the profiles too;
    and a task's loop checkbox said Opus whatever it was set to, and turned on with Opus always. All three are the
    one choice now, a task's loop showing its own reviewer and fixes."""
    text = PAGE.read_text()
    assert '<select name="auto_review_by"></select>' in text
    assert "reviewerChoice(taskForm.auto_review_by, spec.auto_review || LOOP_REVIEWER)" in text
    assert 'reviewerChoice(el("select"), null)' in text  # the Review button's
    toggle = text[text.index("function reviewLoopToggle(t)"):text.index("// Where a task's review loop stands.")]
    assert "reviewerChoice(" in toggle and "on.max_cycles" in toggle and "Opus" not in toggle
    assert "Review each PR (Opus" not in text


def test_claude_code_reviews_with_opus_sonnet_or_fable_and_the_loop_starts_on_opus():
    text = PAGE.read_text()
    reviewers = text[text.index("const REVIEWERS = "):text.index("const reviewable = ")]
    for model, label in (("claude-opus-5-6", "Opus 5.6"), ("claude-sonnet-5-6", "Sonnet 5.6"),
                         ("claude-fable-5-2", "Fable 5.2")):
        assert f'["{model}", "Claude Code: {label}"]' in reviewers
    assert 'const LOOP_REVIEWER = { model: "claude-opus-5-6" };' in text
    assert f'"default ({HarnessConfig().model_id})"' in text  # what the task form says is used is what is used


def test_every_reviewer_choice_offers_codex():
    text = PAGE.read_text()
    choice = text[text.index("function reviewerChoice("):text.index("function reviewForm(t)")]
    assert '{ value: "codex:" }, "Codex (its default model)"' in choice and 'engine: "codex"' in choice
    assert 'kind === "codex" ? { engine: "codex", model: name }' in choice


def test_a_new_task_can_be_led_by_a_profile():
    text = PAGE.read_text()
    assert '<select name="profile"><option value="">' in text
    fields = text[text.index("function taskModelFields()"):text.index("function taskModelFields()") + 800]
    assert 'taskForm.engine.value = "strands"' in fields and "taskForm.engine.disabled = !!profile" in fields
    submit = text[text.index("taskForm.onsubmit = async"):]
    assert "if (data.profile) {" in submit


def test_settings_refresh_leaves_a_codex_sign_in_on_screen():
    """Settings refreshes every few seconds, and refreshCodex rebuilt the Codex box each time: the sign-in's link
    and one-time code showed for a moment, then were gone. While a sign-in is waited for, the box is left alone,
    and every way the wait ends lets the refresh back in."""
    text = PAGE.read_text()
    assert "setInterval(() => views[tab](), 3000)" in text  # what made it disappear
    refresh = text[text.index("async function refreshCodex()"):text.index("async function startCodexLogin(")]
    assert refresh.index("if (codexSigningIn) return;") < refresh.index("box.replaceChildren(")
    login = text[text.index("async function startCodexLogin("):text.index("// --- MCP servers")]
    assert login.index("codexSigningIn = true;") < login.index('api("/api/settings/codex/login", { method: "POST" })')
    assert "const stop = (message) => { codexSigningIn = false;" in login
    assert 'if (found.state === "complete") { codexSigningIn = false; await refreshCodex();' in login
    # Each early return after the wait starts goes through stop() (or the completion above).
    for line in login.splitlines():
        if "return;" in line and "codexSigningIn" not in line:
            assert "stop(" in line, line
