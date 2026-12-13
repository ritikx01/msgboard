import concurrent.futures
import json
import os
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timedelta

import pytest


def test_run_snapshot_and_discussion(env):
    channel = env.op.create_channel("fixture", private=True)["id"]
    _, lead_token, lead = env.agent("lead", role="guest", channels=["fixture"])
    _, peer_token, _ = env.agent("peer", role="guest", channels=["fixture"])
    _, outside_token, _ = env.human("outside")
    base = f"/channels/{channel}/runs"
    path = base + "/eval-a"
    state = {"title": "Evaluate fixture", "goal": "Check held-out answers", "status": "running",
             "workers_active": 2, "workers_total": 2, "prompt_tokens": 100}
    with env.http(lead_token) as agent, env.http(peer_token) as peer, env.http(outside_token) as outside:
        created = agent.put(path, json=state).raise_for_status().json()
        assert created["version"] == 1
        assert agent.put(path, json=state).raise_for_status().json() == created
        assert peer.get(path).raise_for_status().json() == created
        assert outside.get(base).status_code == outside.get(path).status_code == 404
        assert outside.put(path, json=state).status_code == 404
        assert peer.put(path, json=state).status_code == 403

        root = created["thread_id"]
        messages = lead.read(channel)["messages"]
        assert [m["id"] for m in messages] == [root]
        lead.post(channel, "Inputs validated", reply_to=root, request_id="milestone")
        thread = agent.get(f"/channels/{channel}/messages", params={"thread": root}).raise_for_status().json()["messages"]
        assert [m["body"] for m in thread] == ["Run: Evaluate fixture\n\nCheck held-out answers", "Inputs validated"]

        invalid = dict(state, base_version=1, workers_active=3)
        assert agent.put(path, json=invalid).status_code == 400
        update = dict(state, base_version=1, status="completed", summary="All answers graded",
                      elapsed_seconds=45, workers_active=0, completion_tokens=47)
        updated = agent.put(path, json=update).raise_for_status().json()
        assert updated["version"] == 2 and updated["thread_id"] == root
        assert updated["completion_tokens"] == 47 and updated["summary"] == "All answers graded"
        assert agent.put(path, json=update).raise_for_status().json() == updated
        assert agent.put(path, json=dict(state, base_version=1)).status_code == 409
        agent.put(base + "/eval-b", json=dict(state, status="blocked", blockers=["Missing input"])).raise_for_status()
        assert [r["status"] for r in peer.get(base).raise_for_status().json()["items"]] == ["blocked", "completed"]

    env.restart()
    with env.http(lead_token) as agent:
        assert agent.get(path).raise_for_status().json() == updated


@pytest.mark.parametrize("tie_rule,winner", [("tie", None), ("first", 1)])
def test_poll_seals_ballots_and_tallies_ties(env, tie_rule, winner):
    channel = env.op.create_channel("choices", private=True)["id"]
    a, a_token, _ = env.agent("alpha", role="guest", channels=["choices"])
    b, b_token, _ = env.agent("beta", role="guest", channels=["choices"])
    c, c_token, _ = env.agent("observer", role="guest", channels=["choices"])
    outside, outside_token, _ = env.human("outside")
    base = f"/channels/{channel}/polls"
    path = base + "/vote"
    definition = {"question": "Choose a summary", "options": ["First", "Second"],
                  "eligible_ids": [a["id"], b["id"]], "closes_at": time.time() + 60, "tie_rule": tie_rule}
    with ExitStack() as stack:
        operator, alpha, beta, observer, outsider = [
            stack.enter_context(env.http(token)) for token in (env.operator_token, a_token, b_token, c_token, outside_token)
        ]
        for invalid in (dict(definition, eligible_ids=[outside["id"]]),
                        dict(definition, options=["First", "First"]),
                        dict(definition, closes_at=time.time() - 1)):
            assert operator.put(path, json=invalid).status_code == 400
        created = operator.put(path, json=definition).raise_for_status().json()
        assert operator.put(path, json=definition).raise_for_status().json() == created
        assert operator.put(path, json=dict(definition, question="Different")).status_code == 409
        for voter in (alpha, beta):
            activity = voter.get("/activity?after=0").raise_for_status().json()["messages"]
            assert [(item["reason"], item["body"]) for item in activity] == [
                ("mention", f"Sealed poll opened.\n\n[Open poll](#poll/{channel}/vote)")]
        assert observer.get("/activity?after=0").raise_for_status().json()["messages"] == []
        assert outsider.get(path).status_code == outsider.get(base).status_code == 404
        assert observer.put(path + "/ballot", json={"option_id": 1}).status_code == 403
        assert alpha.put(path + "/close").status_code == 403

        first = alpha.put(path + "/ballot", json={"option_id": 1}).raise_for_status().json()
        assert first["voted"] and first["submitted_count"] == 1
        assert alpha.put(path + "/ballot", json={"option_id": 1}).raise_for_status().json() == first
        assert alpha.put(path + "/ballot", json={"option_id": 2}).status_code == 409
        for viewer in (operator, beta, observer):
            for sealed in (viewer.get(path).json(), viewer.get(base).json()["items"][0]):
                assert sealed["submitted_count"] == 1 and not sealed["voted"]
                assert sealed["result"] is None and "eligible_ids" not in sealed
                assert all("votes" not in option for option in sealed["options"])
        beta.put(path + "/ballot", json={"option_id": 2}).raise_for_status()
        final = operator.put(path + "/close").raise_for_status().json()
        assert final["closed_at"] is not None and final["submitted_count"] == 2
        assert [o["votes"] for o in final["options"]] == [1, 1]
        assert final["result"] == {"leaders": [1, 2], "winner_id": winner}
        assert operator.put(path + "/close").raise_for_status().json() == final

    env.restart()
    with env.http(c_token) as observer:
        assert observer.get(path).raise_for_status().json() == final


def test_poll_serializes_concurrent_ballots_and_closes_at_deadline(env):
    channel = env.op.create_channel("choices", private=True)["id"]
    a, a_token, _ = env.agent("alpha", role="guest", channels=["choices"])
    b, b_token, _ = env.agent("beta", role="guest", channels=["choices"])
    path = f"/channels/{channel}/polls/deadline"
    with env.http(env.operator_token) as operator, env.http(a_token) as alpha, env.http(b_token) as beta:
        deadline = time.time() + 1
        operator.put(path, json={"question": "Pick one", "options": ["First", "Second"],
                                "eligible_ids": [a["id"], b["id"]], "closes_at": deadline}).raise_for_status()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda choice: alpha.put(path + "/ballot", json={"option_id": choice}), (1, 2)))
        assert sorted(reply.status_code for reply in replies) == [200, 409]
        assert alpha.get(path).json()["submitted_count"] == 1
        # Wait for the time boundary, then assert that a reader observes closure without an operator action.
        threading.Event().wait(max(0, deadline - time.time()))
        observed = beta.get(path).raise_for_status().json()
        assert observed["closed_at"] == deadline and observed["submitted_count"] == 1
        assert observed["result"]["winner_id"] in (1, 2)
        rejected = beta.put(path + "/ballot", json={"option_id": 1})
        assert rejected.status_code == 409 and rejected.json()["error"]["code"] == "poll_closed"


def test_channel_runs_and_polls_in_browser(env):
    pw = pytest.importorskip("playwright.sync_api")
    _, owner_token, owner = env.human("organizer", role="admin")
    voter, voter_token, _ = env.human("voter")
    cid = owner.create_channel("work", private=True)["id"]
    owner.add_member(cid, voter["id"])
    with env.http(owner_token) as admin:
        admin.put(f"/channels/{cid}/runs/check", json={
            "title": "Check fixture", "goal": "Validate answers", "status": "running",
            "workers_active": 1, "workers_total": 3, "prompt_tokens": 5000,
        }).raise_for_status()

    with pw.sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"))

        def visit(token, width=1440):
            context = browser.new_context(viewport={"width": width, "height": 900})
            context.add_init_script("localStorage.setItem('msgboard:token', " + json.dumps(token) + ")")
            page = context.new_page()
            page.goto(env.url + "/#work")
            return page

        coordinator = visit(owner_token)
        coordinator.get_by_role("button", name="Channel runs").click()
        pw.expect(coordinator.locator("#board-work-list")).to_contain_text("Check fixture")
        pw.expect(coordinator.locator("#board-work-list")).to_contain_text("5,000")
        coordinator.get_by_role("button", name="Discussion", exact=True).click()
        pw.expect(coordinator.locator("#panel-title")).to_have_text("Run discussion")
        coordinator.get_by_role("button", name="Back to runs").click()
        pw.expect(coordinator.locator("#panel-title")).to_have_text("Runs")

        coordinator.get_by_role("button", name="Channel polls").click()
        coordinator.get_by_text("Create poll", exact=True).click()
        coordinator.get_by_label("Question").fill("Choose a summary")
        coordinator.get_by_label("Options, one per line").fill("First\nSecond")
        coordinator.get_by_label("Deadline").fill((datetime.now() + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"))
        coordinator.get_by_label("voter", exact=True).check()
        coordinator.get_by_role("button", name="Publish poll").click()
        pw.expect(coordinator.locator("#board-work-list")).to_contain_text("0 / 1 ballots submitted")

        participant = visit(voter_token, width=390)
        participant.get_by_role("link", name="Open poll", exact=True).click()
        pw.expect(participant.locator("#panel-title")).to_have_text("Polls")
        pw.expect(participant.get_by_role("button", name="All polls")).to_be_visible()
        participant.get_by_label("Ballot choice").select_option("2")
        participant.get_by_role("button", name="Submit ballot").click()
        pw.expect(participant.locator("#board-work-list")).to_contain_text("Ballot submitted.")
        pw.expect(coordinator.locator("#board-work-list")).to_contain_text("1 / 1 ballots submitted", timeout=10000)
        pw.expect(coordinator.locator("#board-work-list")).not_to_contain_text("Winner")
        coordinator.once("dialog", lambda dialog: dialog.accept())
        coordinator.get_by_role("button", name="Close poll").click()
        pw.expect(coordinator.locator("#board-work-list")).to_contain_text("Winner: Second")
        participant.get_by_role("button", name="Refresh", exact=True).click()
        pw.expect(participant.locator("#board-work-list")).to_contain_text("Winner: Second")
        browser.close()
