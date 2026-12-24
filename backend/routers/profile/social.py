from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import func
from typing import Optional
from db import get_db
from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user_or_api_key
from models.users import User
from models.profile import UserProfileData, PrivacyLevel
from models.events import WatchEvent
from models.collection import Collection
from models.media import Media
from models.ratings import Rating
from models.show import Show as ShowModel
from models.follows import Follow
from core.config import settings

from .common import _check_profile_access


router = APIRouter()


# ─────────────────────────────────────────────────────────────────────────────

@router.get("/avatar/{user_id}")
async def get_avatar(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user_or_api_key),
):
    await _check_profile_access(user_id, current_user, db)

    result = await db.execute(select(UserProfileData).where(UserProfileData.user_id == user_id))
    profile = result.scalar_one_or_none()
    if not profile or not profile.avatar_path:
        raise HTTPException(status_code=404, detail="No avatar")

    path = settings.data_dir / "avatars" / profile.avatar_path
    if not path.exists():
        raise HTTPException(status_code=404, detail="Avatar file not found")

    ext = path.suffix.lstrip(".")
    media_type = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(ext, "image/jpeg")
    return FileResponse(str(path), media_type=media_type, headers={"Cache-Control": "public, max-age=3600"})


async def _directory_cards(db: AsyncSession, rows, current_user: Optional[User]) -> list[dict]:
    """Directory cards (identity plus watched, collected, rated and follower
    counts, and whether the viewer follows each person) for (User, profile)
    rows. Shared by user search and the following/followers lists so they
    return the same shape."""
    user_ids = [u.id for u, _ in rows]

    # Batch stats
    movies_q = await db.execute(
        select(WatchEvent.user_id, func.count(func.distinct(WatchEvent.media_id)))
        .join(Media, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id.in_(user_ids), WatchEvent.completed == True, Media.media_type == "movie")
        .group_by(WatchEvent.user_id)
    )
    movies_map = dict(movies_q.all())

    shows_q = await db.execute(
        select(WatchEvent.user_id, func.count(func.distinct(ShowModel.id)))
        .join(Media, WatchEvent.media_id == Media.id)
        .join(ShowModel, Media.show_id == ShowModel.id)
        .where(WatchEvent.user_id.in_(user_ids), WatchEvent.completed == True)
        .group_by(WatchEvent.user_id)
    )
    shows_map = dict(shows_q.all())

    collected_q = await db.execute(
        select(Collection.user_id, func.count(func.distinct(Collection.media_id)))
        .where(Collection.user_id.in_(user_ids))
        .group_by(Collection.user_id)
    )
    collected_map = dict(collected_q.all())

    rated_q = await db.execute(
        select(Rating.user_id, func.count(Rating.id))
        .where(Rating.user_id.in_(user_ids), Rating.rating.isnot(None))
        .group_by(Rating.user_id)
    )
    rated_map = dict(rated_q.all())

    followers_q = await db.execute(
        select(Follow.following_id, func.count(Follow.id))
        .where(Follow.following_id.in_(user_ids))
        .group_by(Follow.following_id)
    )
    followers_map = dict(followers_q.all())

    # Which of these users does the viewer follow, and which follow the viewer?
    following_set: set[int] = set()
    follower_set: set[int] = set()
    if current_user:
        fol_q = await db.execute(
            select(Follow.following_id)
            .where(Follow.follower_id == current_user.id, Follow.following_id.in_(user_ids))
        )
        following_set = {row[0] for row in fol_q.all()}
        back_q = await db.execute(
            select(Follow.follower_id)
            .where(Follow.following_id == current_user.id, Follow.follower_id.in_(user_ids))
        )
        follower_set = {row[0] for row in back_q.all()}

    results = []
    for u, p in rows:
        display_name = p.display_name if p and p.display_name else u.username
        results.append({
            "id": u.id,
            "username": u.username,
            "display_name": display_name,
            "avatar_url": f"/profile/avatar/{u.id}" if (p and p.avatar_path) else None,
            "country": p.country if p else None,
            "movies_watched": movies_map.get(u.id, 0),
            "shows_watched": shows_map.get(u.id, 0),
            "total_collected": collected_map.get(u.id, 0),
            "total_rated": rated_map.get(u.id, 0),
            "follower_count": followers_map.get(u.id, 0),
            "is_following": u.id in following_set,
            "is_follower": u.id in follower_set,
            "is_self": current_user is not None and current_user.id == u.id,
        })

    return results


_DIRECTORY_PAGE_SIZE = 24


@router.get("/search")
async def search_users(
    q: str = "",
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Directory-style enumeration of every public/friends_only user (plus the
    caller), optionally filtered by a username or display-name pattern. With no
    `q` it pages through everyone visible, so a people directory needs no
    search term first. It stays behind real authentication regardless of the
    enable_logged_out_navigation toggle: there is no anonymous "browse all
    users" use case to support."""
    visible = (
        UserProfileData.privacy_level.in_([PrivacyLevel.public, PrivacyLevel.friends_only])
    ) | (User.id == current_user.id)

    base_q = select(User, UserProfileData).outerjoin(UserProfileData, UserProfileData.user_id == User.id)
    stripped = q.strip()
    if stripped:
        pattern = f"%{stripped}%"
        base_q = base_q.where(
            (User.username.ilike(pattern)) | (UserProfileData.display_name.ilike(pattern)), visible
        )
    else:
        base_q = base_q.where(visible)

    total = (await db.execute(select(func.count()).select_from(base_q.subquery()))).scalar_one()
    rows = (
        await db.execute(
            base_q.order_by(User.username)
            .offset((page - 1) * _DIRECTORY_PAGE_SIZE)
            .limit(_DIRECTORY_PAGE_SIZE)
        )
    ).all()
    return {
        "results": await _directory_cards(db, rows, current_user) if rows else [],
        "page": page,
        "total_pages": max(1, -(-total // _DIRECTORY_PAGE_SIZE)),
        "total_results": total,
    }


async def _follow_list(
    db: AsyncSession, user_id: int, page: int, current_user: Optional[User], *, followers: bool
) -> dict:
    """One page of a profile's followers (or following), newest first, as
    directory cards."""
    await _check_profile_access(user_id, current_user, db)

    if followers:
        join_on, filter_on = Follow.follower_id == User.id, Follow.following_id == user_id
    else:
        join_on, filter_on = Follow.following_id == User.id, Follow.follower_id == user_id
    base_q = (
        select(User, UserProfileData)
        .join(Follow, join_on)
        .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .where(filter_on)
    )
    total = (await db.execute(select(func.count()).select_from(base_q.subquery()))).scalar_one()
    rows = (
        await db.execute(
            base_q.order_by(Follow.created_at.desc(), User.id)
            .offset((page - 1) * _DIRECTORY_PAGE_SIZE)
            .limit(_DIRECTORY_PAGE_SIZE)
        )
    ).all()
    return {
        "results": await _directory_cards(db, rows, current_user) if rows else [],
        "page": page,
        "total_pages": max(1, -(-total // _DIRECTORY_PAGE_SIZE)),
        "total_results": total,
    }


@router.get("/{user_id}/following-list")
async def get_following_list(
    user_id: int,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user_or_api_key),
):
    """Everyone this profile follows, paginated. The profile response only
    carries a short preview. Same privacy rules as the rest of the profile."""
    return await _follow_list(db, user_id, page, current_user, followers=False)


@router.get("/{user_id}/followers-list")
async def get_followers_list(
    user_id: int,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_user_or_api_key),
):
    """Everyone who follows this profile, paginated; see following-list."""
    return await _follow_list(db, user_id, page, current_user, followers=True)


@router.post("/{user_id}/follow")
async def follow_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="You cannot follow yourself.")
    target = await db.execute(select(User).where(User.id == user_id))
    if not target.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="User not found.")
    existing = await db.execute(
        select(Follow).where(Follow.follower_id == current_user.id, Follow.following_id == user_id)
    )
    if not existing.scalar_one_or_none():
        db.add(Follow(follower_id=current_user.id, following_id=user_id))
        await db.commit()
    return {"status": "following"}


@router.delete("/{user_id}/follow")
async def unfollow_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import delete as sa_delete
    await db.execute(
        sa_delete(Follow).where(Follow.follower_id == current_user.id, Follow.following_id == user_id)
    )
    await db.commit()
    return {"status": "unfollowed"}
