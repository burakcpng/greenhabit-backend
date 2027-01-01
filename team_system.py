# Team System
# Backend logic for team creation, invitations, task sharing, and stats
# Each user can only belong to ONE team at a time
# RBAC: creator → admin → moderator → member

from datetime import datetime
from typing import Dict, List, Optional
from bson import ObjectId
import uuid
from fastapi import HTTPException



# ======================== RBAC ROLE HIERARCHY ========================

ROLE_HIERARCHY = {
    "creator": 4,
    "admin": 3,
    "moderator": 2,
    "member": 1,
}

VALID_ROLES = set(ROLE_HIERARCHY.keys())

DEFAULT_TEAM_SETTINGS = {
    "whoCanInvite": "moderator",       # minimum role to invite members
    "whoCanShareTasks": "moderator",   # minimum role to share challenges with the team
    "whoCanRemoveMembers": "admin",    # minimum role to kick members
    "whoCanChangeSettings": "admin",   # minimum role to modify these settings
    "whoCanManageChallenges": "admin", # minimum role to create/edit/hide/reorder team challenges
    "whoCanManageJoinCode": "admin",   # minimum role to see/regenerate/disable the join code
    "allowSuggestions": True,          # members may suggest their own challenges to the team
    "suggestionDailyLimit": 2,         # suggestions per member per UTC day (1-5)
}
SUGGESTION_LIMIT_RANGE = (1, 5)
ROLE_SETTING_KEYS = {k for k, v in DEFAULT_TEAM_SETTINGS.items() if isinstance(v, str)}

# Maps setting keys to human-readable action names
PERMISSION_ACTIONS = {
    "invite": "whoCanInvite",
    "share_tasks": "whoCanShareTasks",
    "edit_tasks": "whoCanEditTasks",
    "remove_members": "whoCanRemoveMembers",
    "change_settings": "whoCanChangeSettings",
    "manage_challenges": "whoCanManageChallenges",
    "manage_join_code": "whoCanManageJoinCode",
}


# ======================== PERMISSION MANAGER ========================

class PermissionManager:
    """Centralized RBAC permission gate for all team actions."""

    @staticmethod
    def get_role_level(role: str) -> int:
        """Get numeric hierarchy level for a role. Unknown roles get 0."""
        return ROLE_HIERARCHY.get(role, 0)

    @staticmethod
    def has_minimum_role(user_role: str, required_role: str) -> bool:
        """Check if user_role meets or exceeds the required_role level."""
        return PermissionManager.get_role_level(user_role) >= PermissionManager.get_role_level(required_role)

    @staticmethod
    def get_member_role(db, team_id: str, user_id: str) -> Optional[str]:
        """Look up a user's role in a team. Returns None if not a member."""
        member = db.team_members.find_one({"teamId": team_id, "userId": user_id})
        return member.get("role", "member") if member else None

    @staticmethod
    def get_team_settings(db, team_id: str) -> Dict:
        """
        Get team settings with lazy migration.
        If no settings document exists, create one with defaults.
        """
        settings = db.team_settings.find_one({"teamId": team_id})
        if settings:
            # Merge with defaults for forward-compat (new settings keys)
            merged = dict(DEFAULT_TEAM_SETTINGS)
            for key in DEFAULT_TEAM_SETTINGS:
                if key in settings:
                    merged[key] = settings[key]
            return merged

        # Lazy migration: create default settings for existing teams
        settings_doc = {
            "teamId": team_id,
            **DEFAULT_TEAM_SETTINGS,
            "createdAt": datetime.utcnow(),
            "updatedAt": datetime.utcnow(),
        }
        db.team_settings.insert_one(settings_doc)
        return dict(DEFAULT_TEAM_SETTINGS)

    @staticmethod
    def can_perform(db, team_id: str, user_id: str, action: str) -> bool:
        """
        Check if a user can perform an action on a team.
        action: one of 'invite', 'share_tasks', 'edit_tasks', 'remove_members', 'change_settings'
        """
        user_role = PermissionManager.get_member_role(db, team_id, user_id)
        if not user_role:
            return False

        # Creator can always do everything
        if user_role == "creator":
            return True

        settings_key = PERMISSION_ACTIONS.get(action)
        if not settings_key:
            return False

        settings = PermissionManager.get_team_settings(db, team_id)
        required_role = settings.get(settings_key, "admin")

        return PermissionManager.has_minimum_role(user_role, required_role)

    @staticmethod
    def check_permission(db, team_id: str, user_id: str, action: str) -> None:
        """
        Assert that a user can perform an action. Raises HTTPException(403) on failure.
        Use this in route handlers for clean error propagation.
        """
        if not PermissionManager.can_perform(db, team_id, user_id, action):
            raise HTTPException(
                status_code=403,
                detail=f"You don't have permission to {action.replace('_', ' ')}"
            )


# ======================== TEAM CRUD ========================

def create_team(db, creator_id: str, team_name: str, description: str = "", icon: str = "person.3.fill", invited_user_ids: List[str] = None) -> Dict:
    """Create a new team. Creator becomes the team owner."""
    
    # Check if user already in a team
    existing = db.team_members.find_one({"userId": creator_id})
    if existing:
        return {"success": False, "message": "You are already in a team"}
    
    # Validate team name
    if not team_name or len(team_name.strip()) < 2:
        return {"success": False, "message": "Team name must be at least 2 characters"}
    
    if len(team_name) > 50:
        return {"success": False, "message": "Team name cannot exceed 50 characters"}
    
    # Get creator profile
    creator_profile = db.user_profiles.find_one({"userId": creator_id})
    creator_name = creator_profile.get("displayName", "Anonymous") if creator_profile else "Anonymous"
    
    # Create team
    team_id = str(uuid.uuid4())
    team_doc = {
        "id": team_id,
        "name": team_name.strip(),
        "description": description.strip() if description else "",
        "icon": icon or "person.3.fill",
        "creatorId": creator_id,
        "creatorName": creator_name,
        "memberCount": 1,
        "createdAt": datetime.utcnow(),
        "updatedAt": datetime.utcnow()
    }
    
    db.teams.insert_one(team_doc)
    
    # Create default team settings
    settings_doc = {
        "teamId": team_id,
        **DEFAULT_TEAM_SETTINGS,
        "createdAt": datetime.utcnow(),
        "updatedAt": datetime.utcnow(),
    }
    db.team_settings.insert_one(settings_doc)
    
    # Add creator as team member
    member_doc = {
        "teamId": team_id,
        "userId": creator_id,
        "role": "creator",
        "joinedAt": datetime.utcnow()
    }
    db.team_members.insert_one(member_doc)
    import badge_system
    badge_system.safe_check(db, creator_id)                    # "Team Player"

    # Send invitations to selected friends
    invited = []
    if invited_user_ids:
        for user_id in invited_user_ids:
            if user_id != creator_id:
                result = invite_to_team(db, team_id, creator_id, user_id)
                if result["success"]:
                    invited.append(user_id.strip())
    
    return {
        "success": True,
        "message": "Team created successfully",
        "teamId": team_id,
        "invitationsSent": len(invited),
        "invitedUserIds": invited
    }


INVITE_PUSH_EVERY_SECONDS = 86400


def notify_invited(db, team_id: str, inviter_id: str, invitee_ids: List[str]):
    """
    An async callable for BackgroundTasks: tells each person just invited. At most once a day per
    person and team (declined and invited again), and never between people who blocked each other.
    """
    import notification_prefs
    import notification_system

    async def send():
        try:
            from block_system import get_all_blocked_ids
            team = db.teams.find_one({"id": team_id}, {"name": 1}) or {}
            inviter = db.user_profiles.find_one({"userId": inviter_id}, {"displayName": 1}) or {}
            blocked = set(get_all_blocked_ids(db, inviter_id))
        except Exception as error:             # the invitation itself is already saved
            print(f"⚠️ Push (teamInvitations) failed: {type(error).__name__}")
            return
        body = f"{inviter.get('displayName') or 'Someone'} invited you to join {team.get('name') or 'their team'}."
        for invitee_id in invitee_ids:
            if invitee_id in blocked:
                notification_system.log_push(f"🔕 Push not sent (teamInvitations) to {invitee_id}: blocked")
                continue
            await notification_prefs.push(
                db, invitee_id, "teamInvitations", "Team invitation", body,
                {"type": "team_invitation", "teamId": team_id},
                throttle_key=f"team_invitation:{team_id}:{invitee_id}", throttle_seconds=INVITE_PUSH_EVERY_SECONDS,
                team_id=team_id)
    return send


def without_join_code(team: Dict) -> Dict:
    """The team for someone who may not manage the join code: no code, and not when it changed."""
    return {key: value for key, value in team.items() if not key.startswith("joinCode")}


def get_team(db, team_id: str, viewer_id: str) -> Optional[Dict]:
    """The team as this member may see it (the join code only with manage_join_code)."""
    team = db.teams.find_one({"id": team_id})
    if not team:
        return None
    team = sanitize_team_doc(team)
    if not PermissionManager.can_perform(db, team_id, viewer_id, "manage_join_code"):
        team = without_join_code(team)
    return team


def get_my_team(db, user_id: str) -> Optional[Dict]:
    """Get user's current team with role and settings"""
    membership = db.team_members.find_one({"userId": user_id})
    if not membership:
        return None
    
    team = db.teams.find_one({"id": membership["teamId"]})
    if not team:
        return None
    
    # ✅ FIX: Fetch creator's current displayName (not cached value)
    creator_profile = db.user_profiles.find_one({"userId": team["creatorId"]})
    if creator_profile:
        team["creatorName"] = creator_profile.get("displayName", "Anonymous")
    
    team = sanitize_team_doc(team)
    if not PermissionManager.can_perform(db, team["id"], user_id, "manage_join_code"):
        team = without_join_code(team)
    team["myRole"] = membership["role"]
    
    # Include team settings for client-side permission gating
    team["settings"] = PermissionManager.get_team_settings(db, team["id"])

    # The challenge of the week (Home and the top of the team list) and my mute
    from challenge_system import challenge_of_the_week
    team["challengeOfTheWeek"] = challenge_of_the_week(db, team["id"], user_id)
    import notification_prefs
    team["isMuted"] = notification_prefs.is_muted(db, user_id, team["id"])

    return team


def delete_team(db, team_id: str, user_id: str) -> Dict:
    """Delete team (creator only)"""
    team = db.teams.find_one({"id": team_id})
    if not team:
        return {"success": False, "message": "Team not found"}
    
    # Only creator can delete team
    user_role = PermissionManager.get_member_role(db, team_id, user_id)
    if user_role != "creator":
        return {"success": False, "message": "Only the team creator can delete the team"}
    
    # Remove all members
    db.team_members.delete_many({"teamId": team_id})
    
    # Remove team settings
    db.team_settings.delete_many({"teamId": team_id})
    
    # Remove all pending invitations
    db.team_invitations.delete_many({"teamId": team_id})
    
    # Remove all pending team tasks
    db.team_task_shares.delete_many({"teamId": team_id})

    # v2: the team's challenges and everyone's uncompleted instances of them
    from challenge_system import delete_team_challenges
    delete_team_challenges(db, team_id)
    forget_team_extras(db, team_id)

    # Delete team
    db.teams.delete_one({"id": team_id})
    
    return {"success": True, "message": "Team deleted successfully"}


def leave_team(db, team_id: str, user_id: str) -> Dict:
    """Leave a team (members only, creator must transfer ownership first)"""
    team = db.teams.find_one({"id": team_id})
    if not team:
        return {"success": False, "message": "Team not found"}
    
    user_role = PermissionManager.get_member_role(db, team_id, user_id)
    if user_role == "creator":
        return {"success": False, "message": "Creator cannot leave the team. Transfer ownership or delete it instead."}
    
    membership = db.team_members.find_one({"teamId": team_id, "userId": user_id})
    if not membership:
        return {"success": False, "message": "You are not a member of this team"}
    
    record_alumnus(db, membership, "left")

    # Remove member
    db.team_members.delete_one({"teamId": team_id, "userId": user_id})

    # v2: their uncompleted instances of this team's challenges go; points stay
    from challenge_system import remove_team_instances
    remove_team_instances(db, team_id, user_id)
    
    # Update member count
    db.teams.update_one(
        {"id": team_id},
        {
            "$inc": {"memberCount": -1},
            "$set": {"updatedAt": datetime.utcnow()}
        }
    )
    
    return {"success": True, "message": "You have left the team"}


# ======================== ALUMNI (HALL OF FAME) ========================
#
# A member who leaves or is removed drops off the leaderboard and is kept in
# team_alumni: points and challenges completed while on the team, and the
# dates. Someone who rejoins is not listed while they are a member; leaving
# again adds the new period to the same entry. A deleted account is removed
# (handle_user_deletion_teams); a deleted team takes its alumni with it.
#
# team_alumni: teamId, userId, points, challengesCompleted, firstJoinedAt,
#              lastJoinedAt, leftAt, reason ("left" | "removed"), periods

def ensure_alumni_indexes(db) -> None:
    db.team_alumni.create_index([("teamId", 1), ("userId", 1)], unique=True, name="alumni_team_user")
    db.team_alumni.create_index([("userId", 1)], name="alumni_user")


def record_alumnus(db, membership: Dict, reason: str, now: Optional[datetime] = None) -> None:
    """Never raises: leaving a team must work even if this fails."""
    try:
        moment = now or datetime.utcnow()
        activity = member_activity_since_joining(db, membership)
        joined = membership.get("joinedAt") or moment
        db.team_alumni.update_one(
            {"teamId": membership["teamId"], "userId": membership["userId"]},
            {"$inc": {"points": activity["pointsSinceJoining"],
                      "challengesCompleted": activity["challengesCompletedSinceJoining"], "periods": 1},
             "$min": {"firstJoinedAt": joined},
             "$set": {"lastJoinedAt": joined, "leftAt": moment, "reason": reason}},
            upsert=True)
    except Exception as error:
        print(f"⚠️ Alumni record failed: {type(error).__name__}")


def list_alumni(db, team_id: str, viewer_id: str) -> List[Dict]:
    """Members only. Current members, blocked (either way) and banned people are left out;
    someone who hides their stats is shown without numbers. Most points first."""
    import team_feed
    audience = team_feed.Audience(db, viewer_id)
    current = {m["userId"] for m in db.team_members.find({"teamId": team_id}, {"userId": 1})}
    out = []
    for doc in db.team_alumni.find({"teamId": team_id}):
        uid = doc["userId"]
        if uid in current or audience.hidden(uid):
            continue
        if not db.users.find_one({"userId": uid}, {"_id": 1}):
            continue                     # account gone (cleanup missed): never show it
        shows = audience.shows_stats(uid)
        out.append({
            "userId": uid, "displayName": audience.name(uid),
            "points": int(doc.get("points") or 0) if shows else None,
            "challengesCompleted": int(doc.get("challengesCompleted") or 0) if shows else None,
            "joinedAt": doc.get("firstJoinedAt"), "leftAt": doc.get("leftAt"),
        })
    out.sort(key=lambda a: (-(a["points"] or 0), a["displayName"].lower()))
    return out


def forget_team_extras(db, team_id: str) -> None:
    """A deleted team: alumni, feed, reactions, summaries and mutes go with it."""
    import notification_prefs
    import team_feed
    db.team_alumni.delete_many({"teamId": team_id})
    team_feed.delete_team(db, team_id)
    notification_prefs.forget_team(db, team_id)


# ======================== TEAM MEMBERS ========================

def member_activity_since_joining(db, membership: Dict) -> Dict:
    """
    v2: a member's points (ledger entries) and completed challenges since they
    joined this team. Used by the member list, team stats and the leaderboard.
    """
    from challenge_system import count_completed
    from points_ledger import total_points
    since = membership.get("joinedAt")
    user_id = membership["userId"]
    return {
        "pointsSinceJoining": total_points(db, user_id, since=since),
        "challengesCompletedSinceJoining": count_completed(db, user_id, since=since),
    }


def get_team_members(db, team_id: str) -> List[Dict]:
    """Get all members of a team (hides banned users)"""
    members_cursor = db.team_members.find({"teamId": team_id}).sort("joinedAt", 1)
    
    # Get banned user IDs to hide from member list
    from social_system import get_banned_user_ids
    banned_users = set(get_banned_user_ids(db))
    
    members_list = list(members_cursor)
    import accounts                         # a deleted account's leftover membership is never listed
    gone = accounts.gone_ids(db, [m["userId"] for m in members_list])
    members = []
    for m in members_list:
        # Skip banned users
        if m["userId"] in banned_users or m["userId"] in gone:
            continue
        
        user_profile = db.user_profiles.find_one({"userId": m["userId"]})
        
        from points_ledger import level_for, total_points
        activity = member_activity_since_joining(db, m)

        member = {
            "userId": m["userId"],
            "displayName": user_profile.get("displayName", "Anonymous") if user_profile else "Anonymous",
            "role": m["role"],
            "canShareTasks": m.get("canShareTasks", False),
            "joinedAt": m["joinedAt"].isoformat() + "Z" if m.get("joinedAt") else None,
            **activity,                                                   # since joining this team
            "level": level_for(total_points(db, m["userId"]))             # lifetime level
        }
        members.append(member)
    
    return members


def remove_member(db, team_id: str, actor_id: str, target_user_id: str) -> Dict:
    """Remove a member from team (requires remove_members permission + higher role)"""
    team = db.teams.find_one({"id": team_id})
    if not team:
        return {"success": False, "message": "Team not found"}
    
    # RBAC: Check remove_members permission
    actor_role = PermissionManager.get_member_role(db, team_id, actor_id)
    if not actor_role:
        return {"success": False, "message": "You are not a member of this team"}
    
    if not PermissionManager.can_perform(db, team_id, actor_id, "remove_members"):
        return {"success": False, "message": "You don't have permission to remove members"}
    
    if target_user_id == actor_id:
        return {"success": False, "message": "Cannot remove yourself. Leave the team instead."}
    
    membership = db.team_members.find_one({"teamId": team_id, "userId": target_user_id})
    if not membership:
        return {"success": False, "message": "User is not a member of this team"}
    
    # RBAC: Cannot remove someone of equal or higher role
    target_role = membership.get("role", "member")
    if not PermissionManager.has_minimum_role(actor_role, target_role) or \
       PermissionManager.get_role_level(actor_role) <= PermissionManager.get_role_level(target_role):
        return {"success": False, "message": "Cannot remove a member with equal or higher role"}
    
    record_alumnus(db, membership, "removed")

    # Remove member
    db.team_members.delete_one({"teamId": team_id, "userId": target_user_id})

    # v2: same as leaving: uncompleted team-challenge instances go, points stay
    from challenge_system import remove_team_instances
    remove_team_instances(db, team_id, target_user_id)
    
    # Update member count
    db.teams.update_one(
        {"id": team_id},
        {
            "$inc": {"memberCount": -1},
            "$set": {"updatedAt": datetime.utcnow()}
        }
    )
    
    return {"success": True, "message": "Member removed from team"}


def update_member_permissions(db, team_id: str, actor_id: str, target_user_id: str, can_share_tasks: bool) -> Dict:
    """Update member's legacy canShareTasks permission (requires change_settings permission)"""
    team = db.teams.find_one({"id": team_id})
    if not team:
        return {"success": False, "message": "Team not found"}
    
    if not PermissionManager.can_perform(db, team_id, actor_id, "change_settings"):
        return {"success": False, "message": "You don't have permission to update settings"}
    
    if target_user_id == actor_id:
        return {"success": False, "message": "Cannot modify your own permissions"}
    
    membership = db.team_members.find_one({"teamId": team_id, "userId": target_user_id})
    if not membership:
        return {"success": False, "message": "User is not a member of this team"}
    
    # Update member's canShareTasks permission
    result = db.team_members.update_one(
        {"teamId": team_id, "userId": target_user_id},
        {"$set": {"canShareTasks": can_share_tasks, "updatedAt": datetime.utcnow()}}
    )
    
    if result.modified_count > 0:
        return {"success": True, "message": "Permissions updated"}
    return {"success": True, "message": "No changes made"}


# ======================== TEAM INVITATIONS ========================

def invite_to_team(db, team_id: str, inviter_id: str, invitee_id: str) -> Dict:
    """Send team invitation (requires invite permission)"""
    invitee_id = invitee_id.strip()  # ✅ FIX: Sanitize input
    team = db.teams.find_one({"id": team_id})
    if not team:
        return {"success": False, "message": "Team not found"}
    
    # RBAC: Check invite permission via PermissionManager
    if not PermissionManager.can_perform(db, team_id, inviter_id, "invite"):
        return {"success": False, "message": "You don't have permission to invite members"}
    
    # ✅ SECURITY: Daily invitation limit (10/day) to prevent spam
    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    daily_invites = db.team_invitations.count_documents({
        "inviterId": inviter_id,
        "createdAt": {"$gte": today_start}
    })
    
    if daily_invites >= 10:
        return {
            "success": False, 
            "message": "Daily invitation limit reached (10 per day). Please try again tomorrow."
        }
    
    # Check if invitee already in a team
    existing = db.team_members.find_one({"userId": invitee_id})
    if existing:
        return {"success": False, "message": "User is already in a team"}
    
    # Check for pending invitation
    pending = db.team_invitations.find_one({
        "teamId": team_id,
        "inviteeId": invitee_id,
        "status": "pending"
    })
    if pending:
        return {"success": False, "message": "Invitation already pending"}
    
    # Get inviter name
    inviter_profile = db.user_profiles.find_one({"userId": inviter_id})
    inviter_name = inviter_profile.get("displayName", "Anonymous") if inviter_profile else "Anonymous"
    
    # Validate invitee exists
    invitee_profile = db.user_profiles.find_one({"userId": invitee_id})
    if not invitee_profile:
        return {"success": False, "message": "User not found to invite"}
    
    invitation_id = str(uuid.uuid4())
    invitation_doc = {
        "id": invitation_id,
        "teamId": team_id,
        "teamName": team["name"],
        "inviterId": inviter_id,
        "inviterName": inviter_name,
        "inviteeId": invitee_id,
        "status": "pending",
        "createdAt": datetime.utcnow(),
        "updatedAt": datetime.utcnow()
    }
    
    db.team_invitations.insert_one(invitation_doc)
    
    return {
        "success": True,
        "message": "Invitation sent",
        "invitationId": invitation_id
    }


def get_pending_invitations(db, user_id: str) -> List[Dict]:
    """Get pending team invitations for a user"""
    invitations = list(db.team_invitations.find({
        "inviteeId": user_id,
        "status": "pending"
    }).sort("createdAt", -1))
    
    result = []
    for inv in invitations:
        # ✅ FIX: Fetch latest inviter profile
        inviter_profile = db.user_profiles.find_one({"userId": inv["inviterId"]})
        inviter_name = inviter_profile.get("displayName", "Anonymous") if inviter_profile else "Anonymous"
        
        result.append({
            "id": inv["id"],
            "teamId": inv["teamId"],
            "teamName": inv["teamName"],
            "inviterId": inv["inviterId"],
            "inviteeId": inv["inviteeId"], # ✅ FIX: Required by Swift
            "inviterName": inviter_name, # ✅ Use live data
            "status": inv["status"],
            "createdAt": inv["createdAt"].isoformat() + "Z" if inv.get("createdAt") else None
        })
    
    return result


def get_sent_invitations(db, user_id: str) -> List[Dict]:
    """Get team invitations sent by this user (outgoing)"""
    invitations = list(db.team_invitations.find({
        "inviterId": user_id
    }).sort("createdAt", -1))
    
    result = []
    for inv in invitations:
        # ✅ FIX: Fetch latest invitee profile to avoid "Unknown User"
        invitee_profile = db.user_profiles.find_one({"userId": inv["inviteeId"]})
        invitee_name = invitee_profile.get("displayName") if invitee_profile else None
        
        result.append({
            "id": inv["id"],
            "teamId": inv["teamId"],
            "teamName": inv["teamName"],
            "inviteeId": inv["inviteeId"],
            "inviteeName": invitee_name or "Unknown User", # ✅ Display live name
            "status": inv["status"],
            "createdAt": inv["createdAt"].isoformat() + "Z" if inv.get("createdAt") else None
        })
    
    return result


def accept_invitation(db, invitation_id: str, user_id: str) -> Dict:
    """Accept team invitation"""
    invitation = db.team_invitations.find_one({"id": invitation_id})
    if not invitation:
        return {"success": False, "message": "Invitation not found"}
    
    if invitation["inviteeId"] != user_id:
        return {"success": False, "message": "Not authorized"}
    
    if invitation["status"] != "pending":
        return {"success": False, "message": f"Invitation already {invitation['status']}"}
    
    # Check if user already in a team
    existing = db.team_members.find_one({"userId": user_id})
    if existing:
        return {"success": False, "message": "You are already in a team"}
    
    # Check if team still exists
    team = db.teams.find_one({"id": invitation["teamId"]})
    if not team:
        db.team_invitations.update_one(
            {"id": invitation_id},
            {"$set": {"status": "rejected", "updatedAt": datetime.utcnow()}}
        )
        return {"success": False, "message": "Team no longer exists"}
    
    # Add user to team
    member_doc = {
        "teamId": invitation["teamId"],
        "userId": user_id,
        "role": "member",
        "joinedAt": datetime.utcnow()
    }
    db.team_members.insert_one(member_doc)
    import badge_system
    badge_system.safe_check(db, user_id)                       # "Team Player"

    # Update member count
    db.teams.update_one(
        {"id": invitation["teamId"]},
        {
            "$inc": {"memberCount": 1},
            "$set": {"updatedAt": datetime.utcnow()}
        }
    )
    
    # Update invitation status
    db.team_invitations.update_one(
        {"id": invitation_id},
        {"$set": {"status": "accepted", "updatedAt": datetime.utcnow()}}
    )
    
    return {
        "success": True,
        "message": "You have joined the team",
        "teamId": invitation["teamId"]
    }


def reject_invitation(db, invitation_id: str, user_id: str) -> Dict:
    """Reject team invitation"""
    invitation = db.team_invitations.find_one({"id": invitation_id})
    if not invitation:
        return {"success": False, "message": "Invitation not found"}
    
    if invitation["inviteeId"] != user_id:
        return {"success": False, "message": "Not authorized"}
    
    if invitation["status"] != "pending":
        return {"success": False, "message": f"Invitation already {invitation['status']}"}
    
    db.team_invitations.update_one(
        {"id": invitation_id},
        {"$set": {"status": "rejected", "updatedAt": datetime.utcnow()}}
    )
    
    return {"success": True, "message": "Invitation rejected"}


# ======================== TEAM STATS & LEADERBOARD ========================

def get_team_stats(db, team_id: str) -> Dict:
    """
    Team totals (v2): the sum of each member's ledger points and completed
    challenges since they joined this team. Points earned before joining, or
    by people who left, don't count.
    """
    team = db.teams.find_one({"id": team_id})
    if not team:
        return {}

    total_points = 0
    challenges_completed = 0
    for membership in db.team_members.find({"teamId": team_id}):
        activity = member_activity_since_joining(db, membership)
        total_points += activity["pointsSinceJoining"]
        challenges_completed += activity["challengesCompletedSinceJoining"]

    return {
        "teamId": team_id,
        "teamName": team["name"],
        "memberCount": team["memberCount"],
        "totalPoints": total_points,
        "challengesCompleted": challenges_completed,
    }


LEADERBOARD_PERIODS = ("all", "month")


def month_start(now: Optional[datetime] = None) -> datetime:
    moment = now or datetime.utcnow()
    return datetime(moment.year, moment.month, 1)


def get_team_leaderboard(db, team_id: str, period: str = "all", now: Optional[datetime] = None) -> List[Dict]:
    """
    Team leaderboard (v2): current members ranked by points.
      "all"    points since they joined this team (as before; no season reset)
      "month"  points this calendar month (UTC), counted from when they joined
               if that was later
    `points` / `challengesCompleted` are for the period; pointsSinceJoining and
    challengesCompletedSinceJoining are always all time. Banned users are hidden.
    """
    from challenge_system import count_completed
    from points_ledger import total_points, last_entry_at
    from social_system import get_banned_user_ids
    if period not in LEADERBOARD_PERIODS:
        raise ValueError(period)
    banned_users = set(get_banned_user_ids(db))
    start = month_start(now)

    leaderboard = []
    for m in db.team_members.find({"teamId": team_id}):
        if m["userId"] in banned_users:
            continue
        user_profile = db.user_profiles.find_one({"userId": m["userId"]})
        activity = member_activity_since_joining(db, m)
        if period == "month":
            joined = m.get("joinedAt")
            since = max(joined, start) if joined else start
            points = total_points(db, m["userId"], since=since)
            completed = count_completed(db, m["userId"], since=since)
        else:
            since = m.get("joinedAt")
            points = activity["pointsSinceJoining"]
            completed = activity["challengesCompletedSinceJoining"]
        reached = last_entry_at(db, m["userId"], since=since) if points else None
        leaderboard.append({
            "userId": m["userId"],
            "displayName": user_profile.get("displayName", "Anonymous") if user_profile else "Anonymous",
            "role": m["role"],
            **activity,
            "points": points,
            "challengesCompleted": completed,
            "_reached": reached,
        })

    # Equal points share a rank (#2, #2, then #4); among them, whoever reached
    # the points first is listed first.
    far = datetime.max.replace(tzinfo=None)
    def reached_key(entry):
        when = entry["_reached"]
        return when.replace(tzinfo=None) if when else far
    leaderboard.sort(key=lambda x: (-x["points"], reached_key(x), x["displayName"].lower()))
    for i, entry in enumerate(leaderboard):
        previous = leaderboard[i - 1] if i else None
        entry["rank"] = previous["rank"] if previous and previous["points"] == entry["points"] else i + 1
    for entry in leaderboard:
        when = entry.pop("_reached")
        entry["reachedAt"] = when.isoformat() if when else None
    return leaderboard


# ======================== TEAM SETTINGS & ROLE MANAGEMENT ========================

def get_team_settings_data(db, team_id: str, user_id: str) -> Dict:
    """Get team settings (any member can view)"""
    member = db.team_members.find_one({"teamId": team_id, "userId": user_id})
    if not member:
        return {"success": False, "message": "You are not a member of this team"}
    
    settings = PermissionManager.get_team_settings(db, team_id)
    settings["teamId"] = team_id
    return {"success": True, "settings": settings}


def update_team_settings(db, team_id: str, user_id: str, settings_data: Dict) -> Dict:
    """
    Update team permission policies (requires change_settings permission).
    settings_data: partial dict of {whoCanInvite, whoCanShareTasks, ...} → role strings
    """
    if not PermissionManager.can_perform(db, team_id, user_id, "change_settings"):
        return {"success": False, "message": "You don't have permission to change settings"}
    
    # Validate all values are valid roles
    valid_setting_keys = set(DEFAULT_TEAM_SETTINGS.keys())
    update_fields = {}
    
    for key, value in settings_data.items():
        if key not in valid_setting_keys:
            continue  # Ignore unknown keys
        if key == "allowSuggestions":
            if not isinstance(value, bool):
                return {"success": False, "message": "allowSuggestions is true or false"}
        elif key == "suggestionDailyLimit":
            low, high = SUGGESTION_LIMIT_RANGE
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                return {"success": False, "message": f"The daily suggestion limit is {low} to {high}"}
        elif value not in VALID_ROLES:
            return {"success": False, "message": f"Invalid role '{value}' for {key}"}
        update_fields[key] = value
    
    if not update_fields:
        return {"success": False, "message": "No valid settings to update"}
    
    update_fields["updatedAt"] = datetime.utcnow()
    
    db.team_settings.update_one(
        {"teamId": team_id},
        {"$set": update_fields},
        upsert=True
    )
    
    # Return updated settings
    new_settings = PermissionManager.get_team_settings(db, team_id)
    return {"success": True, "message": "Settings updated", "settings": new_settings}


def update_team_info(db, team_id: str, user_id: str, name: str = None, description: str = None, icon: str = None) -> Dict:
    """Update team name, description, icon (requires change_settings permission)"""
    if not PermissionManager.can_perform(db, team_id, user_id, "change_settings"):
        return {"success": False, "message": "You don't have permission to change team info"}
    
    team = db.teams.find_one({"id": team_id})
    if not team:
        return {"success": False, "message": "Team not found"}
    
    update_fields = {"updatedAt": datetime.utcnow()}
    
    if name is not None:
        name = name.strip()
        if len(name) < 2:
            return {"success": False, "message": "Team name must be at least 2 characters"}
        if len(name) > 50:
            return {"success": False, "message": "Team name cannot exceed 50 characters"}
        update_fields["name"] = name
    
    if description is not None:
        if len(description) > 200:
            return {"success": False, "message": "Description cannot exceed 200 characters"}
        update_fields["description"] = description.strip()
    
    if icon is not None:
        update_fields["icon"] = icon
    
    db.teams.update_one({"id": team_id}, {"$set": update_fields})
    
    return {"success": True, "message": "Team info updated"}


def update_member_role(db, team_id: str, actor_id: str, target_user_id: str, new_role: str) -> Dict:
    """
    Change a member's role — OWNER (creator) ONLY.
    Admins cannot promote/demote; only the owner can.
    Cannot promote to 'creator' — use transfer_ownership for that.
    Max promotion target is 'admin'.
    """
    if new_role not in VALID_ROLES:
        return {"success": False, "message": f"Invalid role: {new_role}"}

    if new_role == "creator":
        return {"success": False, "message": "Cannot promote to creator. Use transfer ownership instead."}

    # Verify actor is a member
    actor_role = PermissionManager.get_member_role(db, team_id, actor_id)
    if not actor_role:
        return {"success": False, "message": "You are not a member of this team"}

    # ONLY the team owner (creator) can promote or demote members
    if actor_role != "creator":
        return {"success": False, "message": "Only the team owner can change member roles"}

    if actor_id == target_user_id:
        return {"success": False, "message": "Cannot change your own role"}

    # Verify target is a member
    target_member = db.team_members.find_one({"teamId": team_id, "userId": target_user_id})
    if not target_member:
        return {"success": False, "message": "User is not a member of this team"}

    target_current_role = target_member.get("role", "member")

    # Cannot change the role of another creator (use transfer_ownership instead)
    if target_current_role == "creator":
        return {"success": False, "message": "Cannot change the team owner's role. Use transfer ownership."}

    db.team_members.update_one(
        {"teamId": team_id, "userId": target_user_id},
        {"$set": {"role": new_role, "updatedAt": datetime.utcnow()}}
    )

    return {"success": True, "message": f"Role updated to {new_role}"}


def transfer_ownership(db, team_id: str, creator_id: str, new_owner_id: str) -> Dict:
    """
    Transfer team ownership from current creator to another member.
    Old creator is demoted to admin. New owner becomes creator.
    """
    # Verify caller is the creator
    actor_role = PermissionManager.get_member_role(db, team_id, creator_id)
    if actor_role != "creator":
        return {"success": False, "message": "Only the team creator can transfer ownership"}
    
    if creator_id == new_owner_id:
        return {"success": False, "message": "You are already the owner"}
    
    # Verify target is a member
    target_member = db.team_members.find_one({"teamId": team_id, "userId": new_owner_id})
    if not target_member:
        return {"success": False, "message": "User is not a member of this team"}
    
    # Atomic swap: demote old creator to admin, promote new owner to creator
    db.team_members.update_one(
        {"teamId": team_id, "userId": creator_id},
        {"$set": {"role": "admin", "updatedAt": datetime.utcnow()}}
    )
    
    db.team_members.update_one(
        {"teamId": team_id, "userId": new_owner_id},
        {"$set": {"role": "creator", "updatedAt": datetime.utcnow()}}
    )
    
    # Update team's creatorId field
    new_owner_profile = db.user_profiles.find_one({"userId": new_owner_id})
    new_owner_name = new_owner_profile.get("displayName", "Anonymous") if new_owner_profile else "Anonymous"
    
    db.teams.update_one(
        {"id": team_id},
        {"$set": {
            "creatorId": new_owner_id,
            "creatorName": new_owner_name,
            "updatedAt": datetime.utcnow()
        }}
    )
    
    return {"success": True, "message": f"Ownership transferred to {new_owner_name}"}


# ======================== HELPERS ========================

def sanitize_team_doc(doc: Dict) -> Dict:
    """Remove MongoDB _id and format dates"""
    if "_id" in doc:
        del doc["_id"]
    
    date_fields = ["createdAt", "updatedAt"]
    for field in date_fields:
        if field in doc and doc[field] is not None:
            if isinstance(doc[field], datetime):
                doc[field] = doc[field].isoformat() + "Z"
    
    return doc


def ensure_team_indexes(db):
    """Create indexes for team collections"""
    try:
        # Teams collection
        db.teams.create_index([("id", 1)], unique=True)
        db.teams.create_index([("creatorId", 1)])
        # v2 join codes: unique among teams that have one
        db.teams.create_index([("joinCode", 1)], unique=True,
                              partialFilterExpression={"joinCode": {"$type": "string"}},
                              name="team_join_code_unique")
        
        # Team members collection
        db.team_members.create_index([("teamId", 1)])
        db.team_members.create_index([("userId", 1)], unique=True)  # One team per user
        db.team_members.create_index([("teamId", 1), ("userId", 1)])
        
        # Team settings collection
        db.team_settings.create_index([("teamId", 1)], unique=True)
        
        # Team invitations collection
        db.team_invitations.create_index([("id", 1)], unique=True)
        db.team_invitations.create_index([("inviteeId", 1), ("status", 1)])
        db.team_invitations.create_index([("teamId", 1)])
        
        print("✅ Team system indexes created")
    except Exception as e:
        print(f"⚠️ Team index creation warning: {e}")


# ======================== USER DELETION CLEANUP ========================

# ======================== JOIN CODES (v2) ========================
# A team can have one join code. Anyone with the code can join without an
# invitation; the one-team-per-user rule still applies. Users allowed by
# whoCanManageJoinCode (default admin and above; the owner always) can see,
# regenerate and disable it.

JOIN_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"   # no I, L, O, 0, 1
JOIN_CODE_LENGTH = 8


def _new_join_code() -> str:
    import secrets
    return "".join(secrets.choice(JOIN_CODE_ALPHABET) for _ in range(JOIN_CODE_LENGTH))


def normalize_join_code(raw) -> Optional[str]:
    """Upper-case, spaces and dashes removed. None when it can't be a valid code."""
    if not isinstance(raw, str):
        return None
    code = raw.strip().upper().replace(" ", "").replace("-", "")
    if len(code) != JOIN_CODE_LENGTH or any(ch not in JOIN_CODE_ALPHABET for ch in code):
        return None
    return code


def _require_join_code_manager(db, team_id: str, user_id: str) -> Dict:
    team = db.teams.find_one({"id": team_id})
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")
    if not PermissionManager.get_member_role(db, team_id, user_id):
        raise HTTPException(status_code=404, detail="Team not found")   # non-members can't probe ids
    if not PermissionManager.can_perform(db, team_id, user_id, "manage_join_code"):
        raise HTTPException(status_code=403, detail="You don't have permission to manage the join code")
    return team


def get_join_code(db, team_id: str, user_id: str) -> Optional[str]:
    return _require_join_code_manager(db, team_id, user_id).get("joinCode")


def regenerate_join_code(db, team_id: str, user_id: str) -> str:
    """A new random code replaces the old one (the old one stops working at once)."""
    from pymongo.errors import DuplicateKeyError
    _require_join_code_manager(db, team_id, user_id)
    for _ in range(10):
        code = _new_join_code()
        try:
            db.teams.update_one({"id": team_id}, {"$set": {"joinCode": code, "joinCodeUpdatedAt": datetime.utcnow(),
                                                           "updatedAt": datetime.utcnow()}})
            return code
        except DuplicateKeyError:          # astronomically unlikely; try another
            continue
    raise HTTPException(status_code=503, detail="Could not create a join code, please try again")


def disable_join_code(db, team_id: str, user_id: str) -> None:
    _require_join_code_manager(db, team_id, user_id)
    db.teams.update_one({"id": team_id}, {"$set": {"joinCode": None, "joinCodeUpdatedAt": datetime.utcnow(),
                                                   "updatedAt": datetime.utcnow()}})


def join_team_with_code(db, user_id: str, raw_code) -> Dict:
    """Join by code as a member. Unknown/disabled codes all get the same 404."""
    from pymongo.errors import DuplicateKeyError
    code = normalize_join_code(raw_code)
    team = db.teams.find_one({"joinCode": code}) if code else None
    if not team:
        raise HTTPException(status_code=404, detail="Invalid or expired join code")
    if db.team_members.find_one({"userId": user_id}):
        raise HTTPException(status_code=409, detail="You are already in a team")
    try:
        db.team_members.insert_one({"teamId": team["id"], "userId": user_id, "role": "member",
                                    "joinedAt": datetime.utcnow(), "joinedVia": "code"})
    except DuplicateKeyError:              # joined another team concurrently
        raise HTTPException(status_code=409, detail="You are already in a team")
    db.teams.update_one({"id": team["id"]}, {"$inc": {"memberCount": 1}, "$set": {"updatedAt": datetime.utcnow()}})
    import badge_system
    badge_system.safe_check(db, user_id)                       # "Team Player"
    # A pending invitation to this team is now moot.
    db.team_invitations.update_many({"teamId": team["id"], "inviteeId": user_id, "status": "pending"},
                                    {"$set": {"status": "accepted", "updatedAt": datetime.utcnow()}})
    return {"success": True, "message": "You have joined the team", "teamId": team["id"], "teamName": team["name"]}


def handle_user_deletion_teams(db, user_id: str) -> Dict:
    """
    Handle team cleanup when user deletes account.
    
    Rules:
    1. If user is a team creator → Disband team (delete team + remove all members)
    2. If user is a member → Remove from team
    3. Delete all pending invitations (sent + received)
    """
    try:
        # Find teams where user is creator
        creator_teams = list(db.teams.find({"creatorId": user_id}))
        
        # Delete teams created by this user
        for team in creator_teams:
            team_id = team.get("id") or str(team["_id"])
            # This will also remove all members and settings
            db.teams.delete_one({"_id": team["_id"]})
            db.team_members.delete_many({"teamId": team_id})
            db.team_settings.delete_many({"teamId": team_id})
            from challenge_system import delete_team_challenges
            delete_team_challenges(db, team_id)
            forget_team_extras(db, team_id)
            print(f"   - Disbanded team: {team.get('name', 'Unknown')}")
        
        # Remove user from teams where they are a member (not creator). No alumni
        # entry: a deleted account also leaves every team's Alumni.
        db.team_members.delete_many({"userId": user_id})
        db.team_alumni.delete_many({"userId": user_id})
        import team_feed
        team_feed.delete_user(db, user_id)
        
        # Delete pending invitations (sent + received)
        invitations_result = db.team_invitations.delete_many({
            "$or": [
                {"inviterId": user_id},
                {"inviteeId": user_id}
            ]
        })
        
        # Delete pending team tasks (shared by user or pending for user)
        tasks_result = db.team_task_shares.delete_many({
            "$or": [
                {"senderId": user_id},
                {"recipientId": user_id}
            ]
        })
        
        return {
            "teams_disbanded": len(creator_teams),
            "invitations_deleted": invitations_result.deleted_count,
            "shared_tasks_deleted": tasks_result.deleted_count
        }
        
    except Exception as e:
        print(f"❌ Team cleanup failed: {e}")
        return {"error": str(e)}
