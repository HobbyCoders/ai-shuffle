"""A request the owner repeats in another chat is a habit the learner is told of."""
import json
import time

import pytest
from fluid.codemode import SkillStore, echoes

from tests.unit.test_reflection import Scripted, chat, learner, reflections

pytestmark = pytest.mark.memory_reflection
SAID = "Do the work yourself no subagents"
RULE = ('<rule applies_to="all" quote="do thje work yourself, no subagents">'
        "When given a task: do the work yourself, no subagents.</rule>")


def asks(text):
    return [("user", text), ("assistant", "On it.")]


async def close(store, provider, session, text):
    chat(store, session, asks(text))
    await learner(store, provider, session).drain()


async def test_a_habit_said_plainly_twice_is_learned(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted(RULE)
    await close(store, provider, "ses_1", f"Why does the box cover the page? {SAID}.")
    assert provider.prompts == []  # one chat alone is one task's choice
    await close(store, provider, "ses_2", "Fix the red build. do thje work yourself, no subagents")
    (prompt,) = provider.prompts
    assert "said before" in prompt.splitlines()[0]
    assert "also in 1 earlier chat:" in prompt and "subag" in prompt
    assert [m.text for m in store.memories()] == ["When given a task: do the work yourself, no subagents."]


OTHER = ("Explain what the parser returns for empty input", "The export button sits too low on the phone",
         "Check why the upload stops at half", "Add a search field to the billing table",
         "What does the nightly publish", "Move the account menu to the left corner",
         "Speed up opening a long chat", "Write a migration for the invoice column",
         "Which worker ran the last backup", "Make the sidebar colours follow the theme")


async def test_a_habit_repeated_inside_two_different_tasks_is_noticed(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted(RULE)
    await close(store, provider, "ses_1", "Tidy the changelog. Do it yourself, no subagents.")
    for n, text in enumerate(OTHER):
        await close(store, provider, f"ses_other{n}", text)
    assert provider.prompts == []
    await close(store, provider, "ses_2", "Rename the logo file. Do it yourself, no subagents please.")
    (prompt,) = provider.prompts
    assert "also in 1 earlier chat: subagent, yourself" in prompt


async def test_no_message_leaves_its_chat_or_is_kept(tmp_path):
    """Another chat may run on another provider: it is told words, not text."""
    store, provider = SkillStore(tmp_path), Scripted()
    await close(store, provider, "ses_1", f"The patient is called Rosalind. {SAID}, sk-proj-{'a1B2' * 12}")
    await close(store, provider, "ses_2", f"Fix the build. {SAID}")
    (prompt,) = provider.prompts
    assert "patient" not in prompt.casefold() and "rosalind" not in prompt.casefold()
    kept = (store.root / echoes.FILE).read_text()
    assert SAID not in kept and "a1b2" not in kept.casefold()
    assert all(w == w.casefold() and " " not in w for r in json.loads(kept)["said"] for w in r["words"])


async def test_the_same_chat_and_other_writers_are_no_repeat(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted()
    for _ in range(2):
        await close(store, provider, "ses_1", SAID)
    store.journal_context(session_id="ses_2")
    store.journal_append({"kind": "prompt", "text": SAID})
    store.journal_append({"kind": "user", "text": SAID})  # not stamped as the owner's
    await learner(store, provider, "ses_2").drain()
    assert provider.prompts == []


async def test_forget_clears_what_was_said_before_it(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted()
    fact = store.save_memory("The garden is watered on Mondays.", provenance="user", durable=True)
    await close(store, provider, "ses_1", SAID)
    assert json.loads((store.root / echoes.FILE).read_text())["said"]
    store.delete_memory(fact.id, explicit=True)
    assert json.loads((store.root / echoes.FILE).read_text())["said"] == []
    await close(store, provider, "ses_2", SAID)
    assert provider.prompts == []


async def test_a_note_that_waited_for_a_forget_keeps_nothing_it_covers(tmp_path):
    store = SkillStore(tmp_path)
    line = {"kind": "user", "by": "owner", "text": SAID, "ts": time.time() - 5}
    fact = store.save_memory("The garden is watered on Mondays.", provenance="user", durable=True)
    store.delete_memory(fact.id, explicit=True)
    echoes.note(store, "ses_1", [line])
    assert echoes.find(store, "ses_2", [{**line, "ts": time.time()}]) == []


async def test_a_line_that_opens_every_chat_is_not_paid_for_each_time(tmp_path):
    store, provider = SkillStore(tmp_path), Scripted()
    for n in range(20):
        await close(store, provider, f"ses_{n}", "Review the newest pull request")
    assert len(provider.prompts) == 5  # the 1st, 2nd, 4th, 8th and 16th repeat
    assert reflections(store)[-1]["outcome"] == "skipped"


def test_old_lines_leave_and_the_list_stays_bounded(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    monkeypatch.setattr(echoes, "MAX_MESSAGES", 3)
    line = {"kind": "user", "by": "owner", "text": SAID}
    echoes.note(store, "old", [{**line, "ts": time.time() - echoes.KEEP_SECONDS - 1}])
    for n in range(5):
        echoes.note(store, f"ses_{n}", [{**line, "ts": time.time()}])
    assert [r["session"] for r in json.loads((store.root / echoes.FILE).read_text())["said"]] == ["ses_2", "ses_3", "ses_4"]


def test_cleanup_drops_old_lines_when_nothing_new_is_said(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    line = {"kind": "user", "by": "owner", "text": SAID, "ts": time.time()}
    echoes.note(store, "ses_1", [line])
    assert "owner_words" not in store.reap() and echoes.find(store, "ses_2", [line])
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + echoes.KEEP_SECONDS + 60)
    assert store.reap()["owner_words"] == 1
    assert json.loads((store.root / echoes.FILE).read_text())["said"] == []


def owner(text, ago=0.0):
    return {"kind": "user", "by": "owner", "text": text, "ts": time.time() - ago}


@pytest.mark.parametrize("text", [
    "password: summerorchidgarden for the door panel", "my password is summerorchid on the door panel",
    "PASSWD=summerorchid opens the door panel", "door panel api_key: 'summerorchid'",
    "Use password summerorchid to open the door panel", "The password for the door panel is the word summerorchid",
    "summerorchid is the door panel password", "The password:\n\nsummerorchid\n\nfor the door panel",
    "DOOR_PIN summerorchid", "doorApiKey summerorchid on the panel",
    "The signingKey is summerorchid for the door panel", "door panel passkey summerorchid",
    "password2 summerorchid, door panel", "door panel, \"token\": \"summerorchid\"", "door panel key sk-proj-summerorchid" + "a1B2" * 12])
def test_no_password_or_key_is_kept(tmp_path, text):
    store = SkillStore(tmp_path)
    echoes.note(store, "ses_1", [owner(text), owner(SAID)])
    kept = (store.root / echoes.FILE).read_text()
    assert len(json.loads(kept)["said"]) == 1 and "subag" in kept and "orchid" not in kept


@pytest.mark.parametrize("code", ["`client.login(username, password=token)`", "`password: client.login(username)`",
                                  "```client.login(username, password=token)```", "``client.login(`username`, password)``",
                                  "~~~python\nclient.login(username, password=token)\n~~~",
                                  "~~~python\nclient.login(username, password=token)",
                                  "````md\n```\nclient.login(username)\n```\npassword\n````"])
def test_code_that_names_a_password_is_no_repeat(tmp_path, code):
    store = SkillStore(tmp_path)
    echoes.note(store, "ses_1", [owner(code), owner(f"{SAID}, as in {code}")])
    (row,) = json.loads((store.root / echoes.FILE).read_text())["said"]
    assert "subagent" in row["words"] and not {"client", "login", "usernam", "username"} & set(row["words"])
    assert echoes.find(store, "ses_2", [owner(code)]) == []


@pytest.mark.parametrize("end", ["\n```", ""])
def test_pasted_code_past_the_cut_is_no_repeat(tmp_path, end):
    store = SkillStore(tmp_path)
    line = owner("```python\n" + "total = invoice_sum(customer, ledger)\n" * 30 + end)
    echoes.note(store, "ses_1", [line, owner("```sh\nmake\n```\n" + SAID)])
    (row,) = json.loads((store.root / echoes.FILE).read_text())["said"]
    assert "subagent" in row["words"] and "invoic" not in row["words"]
    assert echoes.find(store, "ses_2", [line]) == []


def test_a_fence_closes_only_on_a_line_of_its_own():
    for fence in ("~~~", "```"):
        pasted = f"{fence}text\n    return rows[0]\n           ~~~~^^^\nIndexError: see ``` in the list\n{fence}\n"
        assert echoes.words_of(f"{pasted}{SAID}\n{pasted}") == echoes.words_of(SAID)


def test_what_is_past_90_days_does_not_count_before_the_next_cleanup(tmp_path, monkeypatch):
    store = SkillStore(tmp_path)
    echoes.note(store, "ses_1", [owner(SAID)])
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + echoes.KEEP_SECONDS + 60)
    assert echoes.find(store, "ses_2", [owner(SAID)]) == []


def test_routine_lines_do_not_push_a_first_repeat_off_the_list(tmp_path):
    store = SkillStore(tmp_path)
    for n in range(3):
        echoes.note(store, f"ses_{n}", [owner("Run the tests quickly")])
    echoes.note(store, "ses_3", [owner(SAID)])
    found = echoes.find(store, "ses_4", [*[owner("Run the tests quickly")] * echoes.MAX_SHOWN, owner(SAID)])
    assert found[0].text == SAID and len(found) == echoes.MAX_SHOWN and echoes.worth_a_call(found)


def test_a_forget_waits_for_a_note_that_fills_an_empty_list(tmp_path, monkeypatch):
    import threading

    from fluid.codemode import reflection
    store, write, forgot = SkillStore(tmp_path), reflection._write_json, []
    gone = threading.Thread(target=lambda: forgot.append(echoes.forget(store.root, time.time() + 60)))

    def slow(path, doc):
        if doc["said"]:  # the note is past its cutoff check and about to write
            gone.start()
            gone.join(0.3)
        write(path, doc)
    monkeypatch.setattr(reflection, "_write_json", slow)
    echoes.note(store, "ses_1", [owner(SAID)])
    gone.join(10)
    assert forgot == [1] and json.loads((store.root / echoes.FILE).read_text())["said"] == []


def test_an_unreadable_list_is_an_empty_one(tmp_path):
    store = SkillStore(tmp_path)
    line = {"kind": "user", "by": "owner", "text": SAID, "ts": time.time()}
    for broken in ("", "{", "[]", '{"said": 3}', '{"said": [1, {"words": 2}]}'):
        (store.root / echoes.FILE).write_text(broken)
        assert echoes.find(store, "ses_2", [line]) == []
        echoes.note(store, "ses_1", [line])
        assert echoes.find(store, "ses_2", [line])[0].chats == 1


async def test_deleting_one_lesson_keeps_the_list_and_forgetting_clears_it(tmp_path):
    """Deleting a rule is no request to forget the chats behind it (``purge_evidence``)."""
    store, provider = SkillStore(tmp_path), Scripted()
    await close(store, provider, "ses_1", SAID)
    for purge, left in ((False, 1), (True, 0)):
        fact = store.save_memory(f"The garden is watered on Mondays ({purge}).", provenance="user", durable=True)
        store.delete_memory(fact.id, explicit=True, purge_evidence=purge)
        store.purge_forgotten_evidence()
        assert len(json.loads((store.root / echoes.FILE).read_text())["said"]) == left
