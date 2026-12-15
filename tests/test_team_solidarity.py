"""
Team features for solidarity: the activity feed with reactions, team
notifications (four switches, mute, weekly summary), the leaderboard's
"This month" / "All time", Alumni, the suggestion settings and the challenge
of the week.
"""

import asyncio
from datetime import datetime, timedelta

import pytest

from tests.v2_helpers import add_profile, as_user, join_team, make_client, make_team, new_db, new_user_id, reset_auth

import server  # noqa: E402,F401  (after the helpers, which set JWT_SECRET)
import block_system
import notification_system
import points_ledger
import team_feed
import team_system


@pytest.fixture(autouse=True)
def _reset():
    yield
    reset_auth()


@pytest.fixture
def world(monkeypatch):
    db = new_db()
    people = {role: new_user_id(role) for role in ("owner", "admin", "mia", "ben", "out")}
    for role, uid in people.items():
        add_profile(db, uid, role.capitalize())
    team_id = make_team(db, people["owner"], "Kapr")
    join_team(db, team_id, people["admin"], role="admin")
    join_team(db, team_id, people["mia"])
    join_team(db, team_id, people["ben"])
    client = make_client(monkeypatch, db, people["mia"])
    pushes = []

    async def record_push(_db, user_id, title, body, data=None):
        pushes.append((user_id, title, body, data))

    monkeypatch.setattr(notification_system, "send_push_notification", record_push)
    return {"db": db, "client": client, "team": team_id, "pushes": pushes, **people}


def call(world, who, method, path, **kwargs):
    as_user(world[who])
    return getattr(world["client"], method)(f"/api{path}", **kwargs)


def team_challenge(world, title="Walk to U Lidušky", points=5, who="admin"):
    response = call(world, who, "post", f"/teams/{world['team']}/challenges",
                    json={"title": title, "description": "Together.", "category": "physical", "points": points})
    assert response.status_code == 201, response.json()
    return response.json()["challenge"]["id"]


def complete(world, who, challenge_id):
    added = call(world, who, "post", f"/challenges/{challenge_id}/add")
    assert added.status_code == 200, added.json()
    instance_id = added.json()["instance"]["id"]
    done = call(world, who, "post", f"/me/challenges/{instance_id}/complete", json={})
    assert done.status_code == 200, done.json()
    return done.json()


def feed(world, who="ben", **params):
    response = call(world, who, "get", f"/teams/{world['team']}/feed", params=params)
    assert response.status_code == 200, response.json()
    return response.json()


def items(world, who="ben", kind=None):
    return [i for i in feed(world, who, limit=50)["items"] if kind is None or i["type"] == kind]


# ======================== FEED ========================

def test_a_completed_team_challenge_shows_in_the_feed(world):
    cid = team_challenge(world)
    complete(world, "mia", cid)
    done = items(world, "ben", "challenge_completed")
    assert len(done) == 1
    assert (done[0]["actorName"], done[0]["title"], done[0]["points"]) == ("Mia", "Walk to U Lidušky", 5)
    assert done[0]["isMine"] is False
    assert items(world, "mia", "challenge_completed")[0]["isMine"] is True


def test_my_own_private_challenge_never_shows(world):
    own = call(world, "mia", "post", "/challenges",
               json={"title": "See my therapist", "description": "Private.", "category": "physical", "points": 5})
    instance = call(world, "mia", "get", "/me/challenges").json()["challenges"]
    instance_id = [i for i in instance if i["challengeId"] == own.json()["challenge"]["id"]][0]["id"]
    assert call(world, "mia", "post", f"/me/challenges/{instance_id}/complete", json={}).status_code == 200
    assert items(world, "ben", "challenge_completed") == []


def test_new_team_challenges_bulk_is_one_item(world):
    team_challenge(world, "Plant a tree")
    body = {"challenges": [{"title": f"Bulk {i}", "description": "File.", "category": "physical", "points": 2}
                           for i in range(3)]}
    assert call(world, "admin", "post", f"/teams/{world['team']}/challenges/bulk", json=body).status_code == 200
    added = items(world, "mia", "team_challenge_added")
    assert [(i["title"], i["count"]) for i in added] == [("Bulk 0", 3), ("Plant a tree", 1)]
    assert added[0]["actorName"] == "Admin"


def test_an_accepted_suggestion_names_the_suggester(world):
    own = call(world, "mia", "post", "/challenges",
               json={"title": "Fix a bike", "description": "Bring tools.", "category": "physical", "points": 3})
    cid = own.json()["challenge"]["id"]
    assert call(world, "mia", "post", f"/challenges/{cid}/suggest").status_code == 201
    sid = call(world, "admin", "get", f"/teams/{world['team']}/suggestions").json()["suggestions"][0]["id"]
    assert call(world, "admin", "post", f"/teams/{world['team']}/suggestions/{sid}/accept").status_code == 200
    accepted = items(world, "ben", "suggestion_accepted")
    assert [(i["suggesterName"], i["title"]) for i in accepted] == [("Mia", "Fix a bike")]
    assert items(world, "ben", "team_challenge_added") == [], "one item for an accepted suggestion"


def test_badges_unlocked_by_members_show(world):
    complete(world, "mia", team_challenge(world))
    badges = {i["badgeId"] for i in items(world, "ben", "badge_unlocked")}
    assert "first_challenge" in badges


def test_blocked_people_are_left_out_both_ways(world):
    cid = team_challenge(world)
    complete(world, "mia", cid)
    block_system.block_user(world["db"], world["ben"], world["mia"])
    assert items(world, "ben", "challenge_completed") == []
    item_id = items(world, "admin", "challenge_completed")[0]["id"]
    assert call(world, "ben", "put", f"/teams/{world['team']}/feed/{item_id}/reaction",
                json={"emoji": "👏"}).status_code == 404
    # Mia doesn't see Ben's reaction either (blocked the other way round).
    call(world, "admin", "put", f"/teams/{world['team']}/feed/{item_id}/reaction", json={"emoji": "👏"})
    assert items(world, "mia", "challenge_completed")[0]["reactions"] == [{"emoji": "👏", "count": 1}]


def test_hidden_stats_mean_no_points_for_others(world):
    world["db"].user_privacy.update_one({"userId": world["mia"]}, {"$set": {"showStats": False}})
    complete(world, "mia", team_challenge(world))
    assert items(world, "ben", "challenge_completed")[0]["points"] is None
    assert items(world, "mia", "challenge_completed")[0]["points"] == 5, "I still see my own"


def test_reactions_one_tap_toggle_and_switch(world):
    complete(world, "mia", team_challenge(world))
    item_id = items(world, "ben", "challenge_completed")[0]["id"]
    path = f"/teams/{world['team']}/feed/{item_id}/reaction"
    item = call(world, "ben", "put", path, json={"emoji": "👏"}).json()["item"]
    assert (item["reactions"], item["myReaction"]) == ([{"emoji": "👏", "count": 1}], "👏")
    call(world, "admin", "put", path, json={"emoji": "👏"})
    item = call(world, "ben", "put", path, json={"emoji": "🎉"}).json()["item"]
    assert item["reactions"] == [{"emoji": "👏", "count": 1}, {"emoji": "🎉", "count": 1}]
    item = call(world, "ben", "put", path, json={"emoji": "🎉"}).json()["item"]
    assert (item["reactions"], item["myReaction"]) == ([{"emoji": "👏", "count": 1}], None), "same again = take back"
    assert call(world, "ben", "put", path, json={"emoji": "💩"}).status_code == 422


def test_pages_without_gaps_or_repeats(world):
    start = datetime(2030, 1, 1)
    for n in range(25):
        team_feed.record(world["db"], world["team"], "team_challenge_added", world["admin"],
                         {"title": f"C{n}", "count": 1}, now=start + timedelta(minutes=n // 2))   # ties on purpose
    seen, cursor, pages = [], None, 0
    while True:
        params = {"limit": 10, **({"before": cursor} if cursor else {})}
        page = feed(world, "mia", **params)
        seen += [i["title"] for i in page["items"] if i["type"] == "team_challenge_added"]
        pages += 1
        cursor = page["nextCursor"]
        if not cursor:
            break
    assert pages == 3 and len(seen) == 25 and len(set(seen)) == 25, seen
    assert seen[0] == "C24" or seen[0] == "C23"
    assert call(world, "mia", "get", f"/teams/{world['team']}/feed", params={"before": "nope"}).status_code == 422


def test_only_members_see_or_react(world):
    complete(world, "mia", team_challenge(world))
    item_id = items(world, "ben")[0]["id"]
    assert call(world, "out", "get", f"/teams/{world['team']}/feed").status_code == 404
    assert call(world, "out", "put", f"/teams/{world['team']}/feed/{item_id}/reaction",
                json={"emoji": "👏"}).status_code == 404


def test_account_and_team_deletion_clean_up(world):
    complete(world, "mia", team_challenge(world))
    item_id = items(world, "ben", "challenge_completed")[0]["id"]
    call(world, "ben", "put", f"/teams/{world['team']}/feed/{item_id}/reaction", json={"emoji": "👏"})
    team_system.handle_user_deletion_teams(world["db"], world["mia"])
    assert world["db"].team_feed.count_documents({"actorId": world["mia"]}) == 0
    assert world["db"].team_feed_reactions.count_documents({"itemId": item_id}) == 0
    team_system.delete_team(world["db"], world["team"], world["owner"])
    assert world["db"].team_feed.count_documents({}) == 0


# ======================== NOTIFICATIONS ========================

def completion_pushes(world):
    return [p for p in world["pushes"] if p[1].endswith("completed a challenge 🎉")]


def test_teammates_hear_of_a_completion_once_an_hour(world):
    first, second = team_challenge(world, "One"), team_challenge(world, "Two")
    world["pushes"].clear()
    complete(world, "mia", first)
    pushes = completion_pushes(world)
    assert {p[0] for p in pushes} == {world["owner"], world["admin"], world["ben"]}
    assert pushes[0][1:3] == ("Mia completed a challenge 🎉", "One")
    world["pushes"].clear()
    complete(world, "mia", second)
    assert completion_pushes(world) == [], "throttled: one an hour per person and team"


def test_completion_push_respects_switch_blocks_and_mute(world):
    cid = team_challenge(world)
    call(world, "ben", "patch", "/me/notification-settings", json={"teamCompletions": False})
    block_system.block_user(world["db"], world["admin"], world["mia"])
    assert call(world, "owner", "put", f"/teams/{world['team']}/mute", json={"muted": True}).json() == {"muted": True}
    world["pushes"].clear()
    complete(world, "mia", cid)
    assert completion_pushes(world) == []


def test_mute_silences_every_team_push_but_nothing_else(world):
    assert call(world, "mia", "get", "/teams/my").json()["team"]["isMuted"] is False
    call(world, "mia", "put", f"/teams/{world['team']}/mute", json={"muted": True})
    assert call(world, "mia", "get", "/teams/my").json()["team"]["isMuted"] is True
    world["pushes"].clear()
    team_challenge(world, "Muted")
    assert world["mia"] not in {p[0] for p in world["pushes"]}
    assert world["ben"] in {p[0] for p in world["pushes"]}
    call(world, "ben", "post", f"/users/{world['mia']}/follow")
    assert world["mia"] in {p[0] for p in world["pushes"]}, "New Followers isn't a team push"
    call(world, "mia", "put", f"/teams/{world['team']}/mute", json={"muted": False})
    assert call(world, "mia", "get", "/teams/my").json()["team"]["isMuted"] is False
    assert call(world, "out", "put", f"/teams/{world['team']}/mute", json={"muted": True}).status_code == 404


def test_weekly_summary_once_with_the_numbers(world):
    db, monday = world["db"], datetime(2030, 1, 14, 8)          # a Monday
    last_week = monday - timedelta(days=3)
    for who, pts in (("mia", 5), ("mia", 3), ("ben", 4)):
        team_feed.record(db, world["team"], "challenge_completed", world[who], {"title": "x", "points": pts}, last_week)
    team_feed.record(db, world["team"], "team_challenge_added", world["admin"], {"count": 2}, last_week)
    team_feed.record(db, world["team"], "challenge_completed", world["ben"], {"points": 50}, monday)   # this week
    call(world, "ben", "patch", "/me/notification-settings", json={"teamWeeklySummary": False})
    world["pushes"].clear()
    assert asyncio.run(team_feed.send_weekly_summary(db, world["team"], monday)) is True
    summaries = [p for p in world["pushes"] if p[1] == "Your team's week"]
    assert {p[0] for p in summaries} == {world["owner"], world["admin"], world["mia"]}
    assert summaries[0][2] == "Kapr last week: 2 people completed 3 challenges (12 points), 2 new team challenges."
    assert asyncio.run(team_feed.send_weekly_summary(db, world["team"], monday + timedelta(hours=5))) is False


def test_a_quiet_week_sends_nothing_and_the_script_dry_run_writes_nothing(world):
    from scripts import send_weekly_team_summaries as job
    db, monday = world["db"], datetime(2030, 1, 14, 8)
    assert job.main([], db=db, now=monday) == 0
    assert db.team_weekly_summaries.count_documents({}) == 0
    team_feed.record(db, world["team"], "challenge_completed", world["mia"], {"points": 1}, monday - timedelta(days=2))
    assert job.main([], db=db, now=monday) == 0
    assert db.team_weekly_summaries.count_documents({}) == 0, "dry run"
    world["pushes"].clear()
    assert job.main(["--confirm"], db=db, now=monday) == 0
    assert len([p for p in world["pushes"] if p[1] == "Your team's week"]) == 4


# ======================== LEADERBOARD ========================

def ledger(world, who, amount, when, key):
    points_ledger.record_entry(world["db"], user_id=world[who], amount=amount,
                               reason=points_ledger.REASON_ADJUSTMENT, idempotency_key=key, created_at=when)


def test_this_month_and_all_time(world):
    db = world["db"]
    now = datetime.utcnow()
    month = datetime(now.year, now.month, 1)
    db.team_members.update_many({"teamId": world["team"]}, {"$set": {"joinedAt": month - timedelta(days=60)}})
    ledger(world, "mia", 100, month - timedelta(days=5), "a")       # last month
    ledger(world, "ben", 10, month + timedelta(hours=1), "b")       # this month
    all_time = call(world, "mia", "get", f"/teams/{world['team']}/leaderboard").json()
    assert all_time["period"] == "all"
    assert [(e["displayName"], e["points"]) for e in all_time["leaderboard"][:2]] == [("Mia", 100), ("Ben", 10)]
    month_board = call(world, "mia", "get", f"/teams/{world['team']}/leaderboard?period=month").json()
    assert [(e["displayName"], e["points"]) for e in month_board["leaderboard"][:1]] == [("Ben", 10)]
    mia = [e for e in month_board["leaderboard"] if e["displayName"] == "Mia"][0]
    assert (mia["points"], mia["pointsSinceJoining"]) == (0, 100), "all-time stays on the entry"
    assert call(world, "mia", "get", f"/teams/{world['team']}/leaderboard?period=year").status_code == 422


def test_this_month_counts_from_joining(world):
    now = datetime.utcnow()
    month = datetime(now.year, now.month, 1)
    world["db"].team_members.update_one({"userId": world["ben"]}, {"$set": {"joinedAt": month + timedelta(seconds=30)}})
    ledger(world, "ben", 7, month + timedelta(seconds=10), "before-joining")
    entry = [e for e in team_system.get_team_leaderboard(world["db"], world["team"], "month")
             if e["userId"] == world["ben"]][0]
    assert entry["points"] == 0


def test_equal_points_share_a_rank_first_to_reach_them_first(world):
    db = world["db"]
    db.team_members.update_many({"teamId": world["team"]}, {"$set": {"joinedAt": datetime(2020, 1, 1)}})
    ledger(world, "mia", 9, datetime(2029, 1, 1), "m")
    ledger(world, "ben", 4, datetime(2029, 1, 3), "b")           # reached 4 later
    ledger(world, "admin", 1, datetime(2029, 1, 1), "a1")
    ledger(world, "admin", 3, datetime(2029, 1, 2), "a2")        # reached 4 first
    board = call(world, "mia", "get", f"/teams/{world['team']}/leaderboard").json()["leaderboard"]
    ranks = [(e["userId"], e["rank"], e["points"]) for e in board]
    assert ranks[:3] == [(world["mia"], 1, 9), (world["admin"], 2, 4), (world["ben"], 2, 4)]
    assert [e["rank"] for e in board[3:]] == [4] * (len(board) - 3), "nobody else has points: all #4"
    assert board[1]["reachedAt"].startswith("2029-01-02")
    assert board[3]["reachedAt"] is None


# ======================== ALUMNI ========================

def alumni(world, who="admin"):
    response = call(world, who, "get", f"/teams/{world['team']}/alumni")
    assert response.status_code == 200, response.json()
    return response.json()["alumni"]


def test_leaving_moves_you_to_alumni(world):
    complete(world, "mia", team_challenge(world))
    assert call(world, "mia", "post", f"/teams/{world['team']}/leave").status_code == 200
    board = call(world, "admin", "get", f"/teams/{world['team']}/leaderboard").json()["leaderboard"]
    assert world["mia"] not in {e["userId"] for e in board}
    [mia] = alumni(world)
    assert (mia["displayName"], mia["points"], mia["challengesCompleted"]) == ("Mia", 5, 1)
    assert mia["joinedAt"] and mia["leftAt"]


def test_removed_members_and_rejoining(world):
    db = world["db"]
    assert call(world, "admin", "delete", f"/teams/{world['team']}/members/{world['ben']}").status_code == 200
    assert [a["displayName"] for a in alumni(world)] == ["Ben"]
    assert db.team_alumni.find_one({"userId": world["ben"]})["reason"] == "removed"
    join_team(db, world["team"], world["ben"])
    assert alumni(world) == [], "not listed while a member again"
    ledger(world, "ben", 9, datetime.utcnow() + timedelta(seconds=1), "second-period")
    assert call(world, "ben", "post", f"/teams/{world['team']}/leave").status_code == 200
    [ben] = alumni(world)
    assert ben["points"] == 9 and db.team_alumni.find_one({"userId": world["ben"]})["periods"] == 2


def test_alumni_privacy_blocks_and_account_deletion(world):
    db = world["db"]
    call(world, "mia", "post", f"/teams/{world['team']}/leave")
    call(world, "ben", "post", f"/teams/{world['team']}/leave")
    db.user_privacy.update_one({"userId": world["ben"]}, {"$set": {"showStats": False}})
    ben = [a for a in alumni(world) if a["displayName"] == "Ben"][0]
    assert ben["points"] is None and ben["challengesCompleted"] is None
    block_system.block_user(db, world["admin"], world["mia"])
    assert [a["displayName"] for a in alumni(world)] == ["Ben"]
    team_system.handle_user_deletion_teams(db, world["ben"])
    assert [a["displayName"] for a in alumni(world, "owner")] == ["Mia"]
    assert call(world, "out", "get", f"/teams/{world['team']}/alumni").status_code == 404


# ======================== SUGGESTION SETTINGS ========================

def own_challenge(world, title):
    response = call(world, "mia", "post", "/challenges",
                    json={"title": title, "description": "Mine.", "category": "physical", "points": 2})
    return response.json()["challenge"]["id"]


def test_suggestions_off(world):
    cid = own_challenge(world, "Bake bread")
    response = call(world, "admin", "patch", f"/teams/{world['team']}/settings", json={"allowSuggestions": False})
    assert response.status_code == 200 and response.json()["settings"]["allowSuggestions"] is False
    assert call(world, "mia", "get", f"/challenges/{cid}/suggestion").json()["status"] == "off"
    response = call(world, "mia", "post", f"/challenges/{cid}/suggest")
    assert response.status_code == 403 and "isn't taking suggestions" in response.json()["detail"]


def test_daily_limit_per_member(world):
    assert call(world, "admin", "patch", f"/teams/{world['team']}/settings",
                json={"suggestionDailyLimit": 1}).status_code == 200
    assert call(world, "mia", "post", f"/challenges/{own_challenge(world, 'One')}/suggest").status_code == 201
    response = call(world, "mia", "post", f"/challenges/{own_challenge(world, 'Two')}/suggest")
    assert response.status_code == 429 and "1 challenge a day" in response.json()["detail"]


@pytest.mark.parametrize("body", [{"suggestionDailyLimit": 0}, {"suggestionDailyLimit": 6},
                                  {"suggestionDailyLimit": "3"}, {"allowSuggestions": "no"}])
def test_settings_are_checked(world, body):
    assert call(world, "admin", "patch", f"/teams/{world['team']}/settings", json=body).status_code in (403, 422)
    settings = call(world, "mia", "get", f"/teams/{world['team']}/settings").json()
    assert (settings["allowSuggestions"], settings["suggestionDailyLimit"]) == (True, 2)


def test_members_cannot_change_them(world):
    assert call(world, "mia", "patch", f"/teams/{world['team']}/settings",
                json={"allowSuggestions": False}).status_code == 403


# ======================== CHALLENGE OF THE WEEK ========================

def pin(world, challenge_id, who="admin"):
    return call(world, who, "put", f"/teams/{world['team']}/challenge-of-the-week", json={"challengeId": challenge_id})


def test_pinning_puts_it_first_and_on_home(world):
    first, second = team_challenge(world, "First"), team_challenge(world, "Second")
    response = pin(world, second)
    assert response.status_code == 200 and response.json()["challengeOfTheWeek"]["id"] == second
    listed = call(world, "mia", "get", f"/teams/{world['team']}/challenges").json()["challenges"]
    assert [(c["title"], c["isPinned"]) for c in listed] == [("Second", True), ("First", False)]
    week = call(world, "mia", "get", "/teams/my").json()["team"]["challengeOfTheWeek"]
    assert (week["title"], week["isAdded"]) == ("Second", False)
    assert [i["title"] for i in items(world, "mia", "challenge_pinned")] == ["Second"]
    pin(world, first)                                                   # replaced
    assert call(world, "mia", "get", "/teams/my").json()["team"]["challengeOfTheWeek"]["id"] == first
    assert pin(world, None).json()["challengeOfTheWeek"] is None        # unpinned
    assert call(world, "mia", "get", "/teams/my").json()["team"]["challengeOfTheWeek"] is None


def test_pin_rules(world):
    cid = team_challenge(world)
    assert pin(world, cid, who="mia").status_code == 403
    assert pin(world, "not-a-team-challenge").status_code == 404
    pin(world, cid)
    call(world, "admin", "patch", f"/teams/{world['team']}/challenges/{cid}", json={"hidden": True})
    assert call(world, "mia", "get", "/teams/my").json()["team"]["challengeOfTheWeek"] is None, "hidden = not shown"
    assert world["db"].teams.find_one({"id": world["team"]})["pinnedChallengeId"] is None
    assert pin(world, cid).status_code == 409


# ======================== WEEKLY SUMMARY ENDPOINT (scheduled caller) ========================

SECRET = "s" * 40


def test_the_cron_endpoint_is_off_without_a_secret(world, monkeypatch):
    monkeypatch.delenv("CRON_SECRET", raising=False)
    assert world["client"].post("/api/internal/weekly-team-summaries",
                                headers={"X-Cron-Secret": SECRET}).status_code == 404
    monkeypatch.setenv("CRON_SECRET", "too-short")
    assert world["client"].post("/api/internal/weekly-team-summaries",
                                headers={"X-Cron-Secret": "too-short"}).status_code == 404, "under 32 counts as unset"


def test_the_cron_endpoint_needs_the_secret_and_sends_once(world, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", SECRET)
    db = world["db"]
    _, start, _ = team_feed.last_week(datetime.utcnow())
    team_feed.record(db, world["team"], "challenge_completed", world["mia"], {"points": 3}, start + timedelta(hours=2))
    client = world["client"]
    assert client.post("/api/internal/weekly-team-summaries").status_code == 403
    assert client.post("/api/internal/weekly-team-summaries", headers={"X-Cron-Secret": "x" * 40}).status_code == 403
    assert db.team_weekly_summaries.count_documents({}) == 0
    world["pushes"].clear()
    response = client.post("/api/internal/weekly-team-summaries", headers={"X-Cron-Secret": SECRET})
    assert response.status_code == 202 and response.json()["started"] is True
    sent = [p for p in world["pushes"] if p[1] == "Your team's week"]
    assert len(sent) == 4
    assert client.post("/api/internal/weekly-team-summaries", headers={"X-Cron-Secret": SECRET}).status_code == 202
    assert len([p for p in world["pushes"] if p[1] == "Your team's week"]) == 4, "once per team and week"
