"""What an operator does in the console, in a real browser. Run with ``make test-console``."""

from __future__ import annotations

import json
import re

import pytest

PAGES = {
    "/home": "text=Azure OpenAI endpoint",
    "/models": "main table",
    "/models/gpt-demo": "dl.kv",
    "/models/gpt-demo/playground": ".transcript",
    "/models/gpt-demo/monitor": "main table",
    "/guardrails": "main table",
    "/operations": "svg.chart",
    "/quota": ".meter",
    "/cache": "main table",
    "/faults": "main table",
    "/reset": "text=What reset does",
}
SCROLLED = "[...document.querySelectorAll('.table-wrap')].find((e) => e.scrollHeight > e.clientHeight + 5)"
FOCUSED_REQUEST = "document.activeElement.closest('tr')?.children[1].textContent"


def button(scope, name):
    return scope.get_by_role("button", name=name, exact=True)


def card(page, title):
    return page.locator("section.card").filter(has=page.get_by_role("heading", name=title, exact=True))


def row(page, cell):
    return page.locator("tr").filter(has=page.get_by_role("cell", name=cell, exact=True))


def confirm(scope, label, confirmation):
    """Both clicks of a destructive button."""
    button(scope, label).click()
    button(scope, confirmation).click()


# ===== Auto-refresh =====


def test_a_refresh_shows_new_requests_and_keeps_the_scroll_and_focus(open_console, simulator):
    for number in range(40):
        simulator.chat(f"question {number}")
    console = open_console()
    page = console.open("/operations", "svg.chart")
    page.evaluate(f"{SCROLLED}.scrollTop = 200")
    page.evaluate(f"{SCROLLED}.querySelectorAll('tbody tr')[12].querySelector('a').focus({{preventScroll: true}})")
    focused = page.evaluate(FOCUSED_REQUEST)
    assert focused == "28"

    simulator.chat("one more")
    simulator.chat("and another", "gpt-demo")
    console.auto_refresh()

    shown = page.evaluate(f"[...{SCROLLED}.querySelectorAll('tbody tr')].map((r) => Number(r.children[1].textContent))")
    assert shown == list(range(42, 0, -1))
    assert page.evaluate(FOCUSED_REQUEST) == focused
    assert page.evaluate(f"{SCROLLED}.scrollTop") >= 200


def test_a_refresh_updates_numbers_in_place(open_console, simulator):
    simulator.chat("first")
    console = open_console()
    page = console.open("/operations", "svg.chart")
    cells = card(page, "By deployment").locator("tbody tr").first.locator("td")
    assert cells.nth(1).inner_text() == "1"
    simulator.chat("second")
    console.auto_refresh()
    assert cells.nth(1).inner_text() == "2"
    assert page.locator(".tile").first.locator(".tile-value").inner_text() == "2"


def test_a_refresh_keeps_selected_text(open_console):
    console = open_console()
    page = console.open("/models/gpt-demo", "dl.kv")
    page.evaluate("getSelection().selectAllChildren(document.querySelector('main code'))")
    selected = page.evaluate("getSelection().toString()")
    assert selected.startswith("http://127.0.0.1")
    console.auto_refresh()
    assert page.evaluate("getSelection().toString()") == selected


def test_a_refresh_waits_for_a_delete_that_is_half_confirmed(open_console, simulator):
    simulator.manage("PUT", "/blocklists/words", {})
    console = open_console()
    page = console.open("/guardrails", "main table")
    button(card(page, "words"), "Delete blocklist").click()
    page.clock.run_for(4000)
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")  # a refresh that lands while it is armed
    console.settle()
    button(card(page, "words"), "Confirm delete").click()
    card(page, "words").wait_for(state="detached")
    assert "words" not in simulator.manage("GET", "/status")["blocklists"]


def test_a_button_belongs_to_the_row_that_took_anothers_place(open_console, simulator):
    """Reusing the old row, and so its button, for the new one would remove the wrong rule."""
    second = {"name": "second", "latency_ms": 1}
    simulator.manage("PUT", "/faults", {"rules": [{"name": "first", "latency_ms": 1}, second]})
    console = open_console()
    page = console.open("/faults", "main table")
    simulator.manage("PUT", "/faults", {"rules": [{"name": "third", "latency_ms": 1}, second]})
    console.auto_refresh()
    confirm(row(page, "third"), "Remove", "Confirm")
    row(page, "third").wait_for(state="detached")
    assert [rule["name"] for rule in simulator.manage("GET", "/faults")["rules"]] == ["second"]


def test_a_button_belongs_to_its_row_when_the_rows_move_up(open_console, simulator):
    simulator.manage("PUT", "/blocklists/words", {})
    for name in ("one", "two", "three", "four"):
        simulator.manage("PUT", f"/blocklists/words/items/{name}", {"text": name})
    console = open_console()
    page = console.open("/guardrails", "main table")
    simulator.manage("DELETE", "/blocklists/words/items/one")  # every later row moves up
    console.auto_refresh()
    assert card(page, "words").locator("tbody tr").count() == 3
    confirm(row(page, "three").first, "Delete", "Confirm")
    row(page, "three").first.wait_for(state="detached")
    assert sorted(simulator.blocklist_items("words")) == ["four", "two"]


# ===== Playground =====


def test_the_playground_asks_for_a_key_until_it_has_one_that_works(open_console):
    page = open_console(api_key=False).open("/models/gpt-demo/playground", ".transcript")
    prompt = page.get_by_role("form", name="API key")
    assert prompt.is_visible()
    assert prompt.bounding_box()["y"] < page.locator(".transcript").bounding_box()["y"]

    prompt.locator("input").fill("not-a-key")
    button(prompt, "Use key").click()
    assert prompt.is_hidden()
    button(page, "Plain question").click()
    page.locator(".msg.failed", has_text="401").wait_for()
    assert prompt.is_visible()

    prompt.locator("input").fill("local-foundry-key-alpha")
    button(prompt, "Use key").click()
    button(page, "Plain question").click()
    page.locator(".msg.assistant:not(.failed)", has_text="capital of France").wait_for()
    assert prompt.is_hidden()


def test_the_playground_streams(open_console, simulator):
    page = open_console().open("/models/gpt-demo/playground", ".transcript")
    page.get_by_label("Stream", exact=True).check()
    page.get_by_label("Message", exact=True).fill("Tell me about lighthouses")
    button(page, "Send").click()
    answer = page.locator(".msg.assistant", has=page.locator(".msg-meta"))
    answer.wait_for()
    assert "Tell me about lighthouses" in answer.inner_text()
    assert re.search(r"200 · .* · stop$", answer.inner_text())
    assert page.locator(".msg.assistant").count() == 1, "the partial answer was left behind"
    assert re.search(r"[1-9]\d* prompt · [1-9]\d* completion", card(page, "Last response").inner_text())
    assert simulator.manage("GET", "/requests?limit=1")["requests"][0]["stream"] is True


# ===== Forms =====


def test_creating_a_deployment(open_console, simulator):
    console = open_console()
    page = console.open("/models", "main table")
    before = simulator.manage("GET", "/deployments/gpt-demo")
    button(page, "Create deployment").click()
    form = page.get_by_role("form", name="Create deployment")
    form.get_by_label("Deployment name").fill("gpt-demo")
    form.get_by_label("Model name").fill("gpt-4o")
    console.auto_refresh()
    assert form.get_by_label("Model name").input_value() == "gpt-4o", "a refresh emptied the form"

    button(form, "Create").click()
    form.get_by_text("already exists").wait_for()
    assert simulator.manage("GET", "/deployments/gpt-demo") == before

    form.get_by_label("Deployment name").fill("made-here")
    button(form, "Create").click()
    page.wait_for_url("**/#/models/made-here")
    simulator.manage("PUT", "/deployments/by-the-api", {"model": "gpt-4o"})
    made, by_the_api = (simulator.manage("GET", f"/deployments/{name}") for name in ("made-here", "by-the-api"))
    assert made == {**by_the_api, "name": "made-here"}


def test_editing_a_deployment_keeps_a_field_the_form_does_not_know(open_console):
    """A PUT replaces the whole deployment, so a field left out of the body would be reset."""
    console = open_console()
    page = console.page
    sent = []

    def deployment(route):
        if route.request.method == "PUT":
            sent.append(route.request.post_data_json)
            route.fulfill(json={"name": "gpt-demo", **sent[-1]})
        else:
            answer = route.fetch()
            route.fulfill(response=answer, json={**answer.json(), "added_later": "kept"})

    page.route("**/foundry/management/deployments/gpt-demo", deployment)
    console.open("/models/gpt-demo", "dl.kv")
    button(page, "Edit").click()
    page.get_by_label("Simulated latency (ms)").fill("7")
    button(page, "Save").click()
    page.locator("dl.kv").first.wait_for()
    assert sent[0]["latency_ms"] == 7
    assert sent[0]["added_later"] == "kept"
    assert "name" not in sent[0]


def test_the_content_filter_form(open_console, simulator):
    simulator.manage("PUT", "/content-filters/mine", {"blocklists": ["demo-blocklist"]})
    page = open_console().open("/guardrails", "main table")
    assert button(card(page, "default"), "Delete").count() == 0, "the built-in filter cannot be deleted"
    mine = card(page, "mine")
    assert button(mine, "Delete").count() == 1

    def stored():
        return simulator.manage("GET", "/content-filters/mine")

    def save():
        button(mine, "Save").click()
        mine.locator("dl.kv").wait_for()

    before = stored()
    button(mine, "Edit").click()
    save()
    assert stored() == before, "saving an unchanged form changed the filter"

    simulator.manage("PUT", "/content-filters/mine", {"blocklists": ["demo-blocklist"], "output_filter": False})
    button(mine, "Edit").click()
    mine.get_by_label("Hate: completions").select_option("high")
    mine.get_by_label("Prompt shield").select_option("annotate")
    mine.get_by_label("demo-blocklist: block completions").check()
    save()
    assert stored() == {
        **before,
        "output_filter": False,  # changed elsewhere after the page was drawn
        "output_categories": {"hate": "high"},
        "prompt_shield_blocking": False,
        "output_blocklists": ["demo-blocklist"],
    }


def test_a_refresh_that_lands_while_a_filter_loads_does_not_lose_the_edit(open_console, simulator):
    simulator.manage("PUT", "/content-filters/mine", {})
    console = open_console()
    page = console.open("/guardrails", "main table")
    held = []
    page.route("**/foundry/management/content-filters/mine", lambda route: held.append(route))

    def wait_for_held(count):
        while len(held) < count:
            page.wait_for_timeout(5)

    page.clock.run_for(5000)  # the refresh asks for the filter first
    wait_for_held(1)
    button(card(page, "mine"), "Edit").click()
    wait_for_held(2)
    simulator.manage("PUT", "/content-filters/mine", {"output_filter": False})  # so the refresh redraws the card
    with page.expect_response("**/content-filters/mine"):
        held[0].continue_()
    page.wait_for_timeout(50)
    held[1].continue_()
    card(page, "mine").get_by_label("Prompt shield").wait_for()


def test_adding_and_removing_a_fault_rule(open_console, simulator):
    simulator.manage("PUT", "/faults", {"seed": 3, "rules": [{"name": "slow", "latency_ms": 5}]})
    page = open_console().open("/faults", "main table")
    form = page.get_by_role("form", name="Add a fault rule")
    form.get_by_label("Rule name").fill("busy")
    form.get_by_label("Times").fill("2")
    button(form, "Add rule").click()
    row(page, "busy").wait_for()
    confirm(row(page, "slow"), "Remove", "Confirm")
    row(page, "slow").wait_for(state="detached")
    rules = simulator.manage("GET", "/faults")
    assert rules["seed"] == 3
    assert [(rule["name"], rule["times"], rule["fault"]) for rule in rules["rules"]] == [
        ("busy", 2, {"type": "rate_limit", "retry_after_seconds": 5})
    ]

    editor = page.get_by_label("Fault rule set as JSON")
    assert json.loads(editor.input_value())["rules"][0]["name"] == "busy"
    editor.fill('{"rules": []}')
    form.get_by_label("Rule name").fill("another")
    button(form, "Add rule").click()
    form.get_by_text("unsaved edits").wait_for()
    assert editor.input_value() == '{"rules": []}'
    assert len(simulator.manage("GET", "/faults")["rules"]) == 1


# ===== Every page =====


@pytest.mark.parametrize("width", [1280, 375])
def test_every_page_opens_refreshes_and_fits(open_console, simulator, width):
    simulator.manage(
        "PUT",
        "/deployments/gpt-demo",
        {
            "model": "gpt-4o-mini",
            "requests_per_minute": 10,
            "semantic_cache": {"enabled": True, "embeddings_deployment": "text-embedding-demo"},
        },
    )
    simulator.manage("PUT", "/faults", {"rules": [{"name": "slow", "latency_ms": 1}]})
    simulator.chat("hello", "gpt-demo")
    console = open_console(width=width)
    for route, ready in PAGES.items():
        page = console.open(route, ready)
        console.auto_refresh()
        assert page.locator("main .state.error").count() == 0, route
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), f"{route} overflows"
